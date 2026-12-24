#!/usr/bin/env python3
"""Publish a finished Short to Instagram as a Reel via Buffer.

Route: GitHub Actions renders -> tools/host_public.py puts the mp4 on a public
host -> this script uploads that URL into Buffer (uploads.buffer.com), then
Buffer GraphQL createPost(mode=shareNow, schedulingType=automatic,
metadata.instagram.type=reel) publishes to the connected professional
Instagram channel. No Meta Graph token, no Zernio, no agent in the loop.

Env: BUFFER_API_KEY (personal key, assets+posts scopes), BUFFER_CHANNEL_ID
(this repo's channel only). Optional BUFFER_EXPECTED_USERNAME overrides the
built-in expected handle assertion.

SAFETY GATE: refuses to publish without --confirm (dry-run preview otherwise).
--check is read-only: resolves the Buffer channel and asserts it is the
expected professional Instagram account. It never creates a draft/post.

Prints JSON: preview -> {"status":"preview",...}; check ->
{"status":"verified",...}; real -> {"status":"uploaded","post_id",
"media_id","permalink",...}. Failures print {"error":..., "account_level":
bool, "ambiguous": bool} and exit 1. account_level=true means every remaining
item would fail the same way (bad key, wrong/disconnected channel, rate
limit) -- callers must stop the batch. ambiguous=true means a createPost may
have landed: NEVER blind-retry (duplicate Reel risk); this script first
searches recent Buffer posts for the channel+caption and adopts a match.
"""
import argparse
import base64
import json
import os
import time

import httpx

from _common import load_env, emit, fail

API = "https://api.buffer.com"
UPLOADS = "https://uploads.buffer.com"
EXPECTED_USERNAME = "mrbeasteg"
CAPTION_LIMIT = 2200  # UTF-16 units; line breaks count 2 in Buffer's count


class BufferError(Exception):
    def __init__(self, message, *, account_level=False, ambiguous=False,
                 rate_limited=False):
        super().__init__(message)
        self.account_level = account_level
        self.ambiguous = ambiguous
        self.rate_limited = rate_limited


def _key():
    key = os.environ.get("BUFFER_API_KEY", "").strip()
    if not key:
        raise BufferError("BUFFER_API_KEY not configured", account_level=True)
    return key


def _channel_id():
    cid = os.environ.get("BUFFER_CHANNEL_ID", "").strip()
    if not cid:
        raise BufferError("BUFFER_CHANNEL_ID not configured", account_level=True)
    return cid


def gql(query, variables=None, timeout=60):
    try:
        r = httpx.post(API, timeout=timeout, headers={
            "Authorization": f"Bearer {_key()}",
            "Content-Type": "application/json"},
            json={"query": query, "variables": variables or {}})
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise BufferError(f"Buffer GraphQL transport error: {exc}") from exc
    if r.status_code == 429:
        raise BufferError(
            f"Buffer rate limited; retry after {r.headers.get('Retry-After', '?')}s",
            account_level=True, rate_limited=True)
    if r.status_code in (401, 403):
        raise BufferError(f"Buffer HTTP {r.status_code}: key rejected/forbidden",
                          account_level=True)
    if r.status_code >= 400:
        raise BufferError(f"Buffer HTTP {r.status_code}: {r.text[:300]}")
    body = r.json()
    if body.get("errors"):
        e = body["errors"][0]
        code = (e.get("extensions") or {}).get("code", "")
        raise BufferError(
            f"Buffer {code}: {e.get('message', '')}"[:400],
            account_level=code in ("UNAUTHORIZED", "FORBIDDEN",
                                   "RATE_LIMIT_EXCEEDED"),
            rate_limited=code == "RATE_LIMIT_EXCEEDED")
    return body.get("data") or {}


CHANNEL_Q = """
query GetChannel($id: ChannelId!) {
  channel(input: { id: $id }) {
    id name displayName service type externalLink isDisconnected isLocked
    isQueuePaused organizationId
    metadata { ... on InstagramMetadata { defaultToReminders } }
  }
}"""


def resolve_channel(expected_username=None):
    ch = gql(CHANNEL_Q, {"id": _channel_id()}).get("channel")
    if not ch:
        raise BufferError("Buffer channel not found for BUFFER_CHANNEL_ID",
                          account_level=True)
    if ch.get("service") != "instagram":
        raise BufferError(f"Buffer channel is {ch.get('service')}, not instagram",
                          account_level=True)
    if ch.get("type") == "profile":
        raise BufferError("Instagram personal-profile channel: automatic "
                          "publishing impossible (notification only); reconnect "
                          "as Professional", account_level=True)
    if ch.get("isDisconnected") or ch.get("isLocked"):
        raise BufferError("Buffer channel disconnected/locked; reconnect it in Buffer",
                          account_level=True)
    want = (expected_username or os.environ.get("BUFFER_EXPECTED_USERNAME")
            or EXPECTED_USERNAME).lstrip("@").lower()
    got = {(ch.get("name") or "").lstrip("@").lower(),
           (ch.get("externalLink") or "").rstrip("/").split("/")[-1].lower()}
    if want and want not in got:
        raise BufferError(f"Buffer channel is {sorted(g for g in got if g)}, "
                          f"expected @{want}; refusing to post to wrong account",
                          account_level=True)
    ch["_expected_username"] = want
    return ch


def check_account(expected_username=None):
    ch = resolve_channel(expected_username)
    return {"username": ch["_expected_username"], "channel_id": ch["id"],
            "organization_id": ch.get("organizationId"),
            "channel_type": ch.get("type"),
            "is_queue_paused": bool(ch.get("isQueuePaused"))}


def upload_from_url(org_id, video_url, filename="reel.mp4"):
    """Upload-from-URL into Buffer; safe to retry (no post created yet)."""
    last = None
    for attempt in range(3):
        try:
            r = httpx.post(f"{UPLOADS}/uploads/url", timeout=90, headers={
                "Authorization": f"Bearer {_key()}",
                "Content-Type": "application/json", "Prefer": "wait=30"},
                json={"url": video_url, "metadata": {
                    "filename": filename, "organizationId": org_id}})
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last = BufferError(f"Buffer URL upload transport error: {exc}")
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 429:
            raise BufferError("Buffer upload rate limited",
                              account_level=True, rate_limited=True)
        if r.status_code >= 400:
            # 422 usually = Buffer fetcher could not read the public host URL.
            raise BufferError(
                f"Buffer URL upload HTTP {r.status_code}: {r.text[:300]}")
        asset = r.json()
        wait, deadline = 5, time.time() + 180
        while asset.get("status") == "processing":
            if time.time() > deadline:
                raise BufferError("Buffer asset still processing after 180s")
            time.sleep(wait)
            wait = min(wait * 2, 30)
            data = gql(
                """query GetAssets($org: OrganizationId!, $ids: [AssetId!]!) {
                     assets(input: { organizationId: $org, ids: $ids }) {
                       edges { node { id status type } } } }""",
                {"org": org_id, "ids": [asset["id"]]})
            nodes = [e["node"] for e in (data.get("assets") or {}).get("edges", [])]
            if not nodes:
                raise BufferError("Buffer asset vanished during processing")
            asset = nodes[0]
        if asset.get("status") != "ready":
            raise BufferError(f"Buffer asset not ready: {asset.get('status')}")
        return asset["id"]
    raise last or BufferError("Buffer URL upload failed")


def upload_file(org_id, path):
    """Direct tus upload of local bytes to Buffer (phase 2).

    Bypasses free public hosts entirely (catbox 412 etc. killed delivery
    2026-12-24 run #755). Single request, <=100MB; safe to retry (no post
    created yet). Asset may return processing -> poll like upload_from_url.
    """
    if not os.path.isfile(path):
        raise BufferError(f"--video-file not found: {path}")
    size = os.path.getsize(path)
    if size <= 0:
        raise BufferError(f"--video-file is empty: {path}")
    if size > 100 * 1024 * 1024:
        raise BufferError(
            f"video {size/1048576:.1f}MB >100MB single-request tus limit; "
            "re-encode smaller or use --video-url fallback")
    meta = (f"filename {base64.b64encode(os.path.basename(path).encode()).decode()},"
            f"organizationId {base64.b64encode(str(org_id).encode()).decode()}")
    last = None
    for attempt in range(3):
        try:
            with open(path, "rb") as fh:
                r = httpx.post(f"{UPLOADS}/uploads", timeout=300, headers={
                    "Authorization": f"Bearer {_key()}",
                    "Tus-Resumable": "1.0.0",
                    "Content-Type": "application/offset+octet-stream",
                    "Upload-Length": str(size),
                    "Upload-Metadata": meta},
                    content=fh.read())
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last = BufferError(f"Buffer file upload transport error: {exc}")
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 429:
            raise BufferError("Buffer upload rate limited",
                              account_level=True, rate_limited=True)
        if r.status_code >= 400:
            raise BufferError(
                f"Buffer file upload HTTP {r.status_code}: {r.text[:300]}")
        try:
            asset = r.json()
        except ValueError:
            raise BufferError(
                f"Buffer file upload non-JSON reply: {r.text[:300]}")
        wait, deadline = 5, time.time() + 180
        while asset.get("status") == "processing":
            if time.time() > deadline:
                raise BufferError("Buffer asset still processing after 180s")
            time.sleep(wait)
            wait = min(wait * 2, 30)
            data = gql(
                """query GetAssets($org: OrganizationId!, $ids: [AssetId!]!) {
                     assets(input: { organizationId: $org, ids: $ids }) {
                       edges { node { id status type } } } }""",
                {"org": org_id, "ids": [asset["id"]]})
            nodes = [e["node"] for e in (data.get("assets") or {}).get("edges", [])]
            if not nodes:
                raise BufferError("Buffer asset vanished during processing")
            asset = nodes[0]
        if asset.get("status") != "ready":
            raise BufferError(f"Buffer asset not ready: {asset.get('status')}")
        return asset["id"]
    raise last or BufferError("Buffer file upload failed")


CREATE = """
mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id status dueAt channelId } }
    ... on MutationError { message }
  }
}"""

POST_Q = """
query GetPost($id: PostId!) {
  post(input: { id: $id }) {
    id status dueAt sentAt externalLink channelId text
    error { message supportUrl }
  }
}"""

RECENT_Q = """
query RecentPosts($org: OrganizationId!, $channelIds: [ChannelId!]!) {
  posts(first: 20, input: { organizationId: $org,
        filter: { channelIds: $channelIds } }) {
    edges { node { id status externalLink channelId text createdAt } }
  }
}"""


def _caption_units(text):
    return len(text.encode("utf-16-le")) // 2 + text.count("\n")


def truncate_caption(text, limit=CAPTION_LIMIT):
    text = text or ""
    while _caption_units(text) > limit:
        text = text[: max(0, len(text) - 16)].rstrip()
    return text


def find_recent_match(channel, caption):
    """Adopt-or-stop helper after an ambiguous create: same channel, same
    caption prefix, created recently. Returns post dict or None."""
    try:
        data = gql(RECENT_Q, {"org": channel.get("organizationId"),
                              "channelIds": [channel["id"]]})
    except BufferError:
        return None
    prefix = (caption or "")[:80]
    for edge in (data.get("posts") or {}).get("edges", []):
        node = edge.get("node") or {}
        if (node.get("text") or "")[:80] == prefix and \
                node.get("status") in ("sent", "scheduled", "sending"):
            return node
    return None


def publish(channel, asset_id, caption, *, content_type="reel",
            share_to_feed=True, first_comment=None, thumb_offset_ms=None,
            poll_timeout=420):
    video = {"id": asset_id}
    if thumb_offset_ms is not None:
        video["metadata"] = {"thumbnailOffset": int(thumb_offset_ms)}
    ig_meta = {"type": content_type, "shouldShareToFeed": bool(share_to_feed)}
    if first_comment and content_type == "reel":
        # NOTE: Buffer roadmap bug report says IG firstComment via API may be
        # silently dropped. Best-effort only; verify on the test Reel. Do NOT
        # also append it to the caption (duplicate hashtags if it does land).
        ig_meta["firstComment"] = truncate_caption(first_comment)
    payload = {"input": {
        "text": truncate_caption(caption), "channelId": channel["id"],
        "schedulingType": "automatic", "mode": "shareNow",
        "assets": [{"video": video}],
        "metadata": {"instagram": ig_meta}}}
    try:
        result = gql(CREATE, payload).get("createPost") or {}
    except BufferError as exc:
        if "transport error" in str(exc):
            match = find_recent_match(channel, caption)
            if match:
                return match["id"], match.get("externalLink"), asset_id, True
            raise BufferError(f"Buffer createPost ambiguous (may have landed; "
                              f"no matching recent post found, do not blind-retry): {exc}",
                              ambiguous=True) from exc
        raise
    if result.get("__typename") != "PostActionSuccess":
        raise BufferError(f"Buffer createPost rejected: {result.get('message')}")
    post_id = result["post"]["id"]
    deadline = time.time() + poll_timeout
    while True:
        cur = gql(POST_Q, {"id": post_id}).get("post") or {}
        status = cur.get("status")
        if status == "sent":
            return post_id, cur.get("externalLink"), asset_id, False
        if status == "error":
            err = (cur.get("error") or {}).get("message", "unknown")
            raise BufferError(f"Buffer publish error: {err} (post {post_id})")
        if time.time() > deadline:
            raise BufferError(f"Buffer post still {status} after {poll_timeout}s "
                              f"(post {post_id}); check Buffer/Instagram before "
                              f"any retry", ambiguous=True)
        time.sleep(10)


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("--video-url", default="",
                        help="PUBLIC https url to the mp4 (fallback; host_public.py)")
    parser.add_argument("--video-file", default="",
                        help="Local mp4 path: direct tus upload to Buffer, "
                             "no public host needed (preferred, <=100MB)")
    parser.add_argument("--caption", default="", help="Caption incl. hashtags")
    parser.add_argument("--confirm", action="store_true",
                        help="Required to actually publish.")
    parser.add_argument("--check", action="store_true",
                        help="Non-posting probe: verify Buffer key/channel and exit.")
    parser.add_argument("--poll-timeout", type=int, default=420,
                        help="Seconds to wait for Buffer to publish.")
    parser.add_argument("--expected-username", default=None,
                        help="Assert Buffer channel handle (default: built-in).")

    return parser


def main():
    args = build_parser().parse_args()
    load_env()
    if not args.check and (args.video_url or args.video_file) and not args.confirm:
        emit({"status": "preview", "would_upload": True, "platform": "instagram",
              "via": "buffer", "video_url": args.video_url,
              "video_file": args.video_file, "caption": args.caption,
              "note": "DRY RUN. Re-run with --confirm to publish."})
        return

    if args.check:
        try:
            info = check_account(args.expected_username)
        except BufferError as exc:
            fail(str(exc), platform="instagram", via="buffer",
                 account_level=exc.account_level, ambiguous=exc.ambiguous,
                 rate_limited=exc.rate_limited)
            return
        emit({"status": "verified", "platform": "instagram", "via": "buffer",
              **info})
        return
    if not args.video_url and not args.video_file:
        fail("--video-file or --video-url is required to publish",
             platform="instagram", via="buffer")
        return
    if not args.confirm:
        emit({"status": "preview", "would_upload": True, "platform": "instagram",
              "via": "buffer", "video_url": args.video_url,
              "video_file": args.video_file, "caption": args.caption,
              "note": "DRY RUN. Re-run with --confirm to publish."})
        return
    try:
        channel = resolve_channel(args.expected_username)
        asset_id = (upload_file(channel.get("organizationId"), args.video_file)
                    if args.video_file else
                    upload_from_url(channel.get("organizationId"), args.video_url))
        post_id, permalink, container_id, adopted = publish(
            channel, asset_id, args.caption, poll_timeout=args.poll_timeout)
    except BufferError as exc:
        fail(str(exc), platform="instagram", via="buffer",
             account_level=exc.account_level, ambiguous=exc.ambiguous,
             rate_limited=exc.rate_limited)
        return
    emit({"status": "uploaded", "platform": "instagram", "via": "buffer",
          "post_id": post_id, "media_id": post_id, "container_id": container_id,
          "media_url": permalink, "permalink": permalink, "adopted": adopted})


if __name__ == "__main__":
    main()
