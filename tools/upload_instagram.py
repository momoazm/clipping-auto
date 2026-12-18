"""Publish a finished Short to Instagram as a Reel via Meta's Graph API directly.

Route: Instagram API with Facebook Login (Meta Business). The Instagram professional
account is linked to a Facebook Page in Moemen's business portfolio; IG_ACCESS_TOKEN is
that Page's access token (derived from a long-lived user token, so it has no fixed
expiry and needs no daily refresh), and IG_USER_ID is the Instagram professional
account id linked to the Page. No Zernio, no agent in the loop: GitHub Actions runs
this on schedule.

Flow (Meta content publishing): check publishing quota -> create a REELS media
container from a PUBLIC video_url (host_public.py) -> poll status_code until
FINISHED -> media_publish. Containers expire after 24h unpublished.

SAFETY GATE: refuses to publish without --confirm (dry-run preview otherwise).

Usage:
    python tools/upload_instagram.py --video-url https://... --caption "..." [--confirm]
    python tools/upload_instagram.py --check        # non-posting account/quota probe

Prints JSON: preview -> {"status":"preview",...}; check -> {"status":"verified",...};
real -> {"status":"uploaded","post_id","media_id","permalink",...}.
Failures print {"error": <full Meta detail>, "account_level": bool, ...} and exit 1.
account_level=true means every remaining item would fail the same way (bad/expired
token, missing permission, publishing quota) -- callers must stop the batch.
"""
import argparse
import json
import os
import time

from _common import load_env, emit, fail

GRAPH = "https://graph.facebook.com"
DEFAULT_VERSION = "v25.0"

# Meta error codes that will fail identically for every remaining item in a batch:
# 190 token invalid/expired/revoked, 10/200 permission, 9/2207042 publishing limit,
# 4/17/32/613 rate limits, 100 with account/permission wording handled by text below.
ACCOUNT_LEVEL_CODES = {190, 10, 200, 9, 4, 17, 32, 613}
ACCOUNT_LEVEL_MARKERS = (
    "access token", "session has expired", "permission", "not authorized",
    "publishing limit", "rate limit", "too many calls", "account is not",
    "instagram_business_account", "does not have permission",
)


class MetaError(Exception):
    def __init__(self, message, *, status_code=None, code=None, subcode=None,
                 account_level=False, ambiguous=False):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.subcode = subcode
        self.account_level = account_level
        self.ambiguous = ambiguous


def _version():
    return (os.environ.get("IG_GRAPH_VERSION") or DEFAULT_VERSION).strip().strip("/")


def _is_account_level(code, subcode, message):
    if code in ACCOUNT_LEVEL_CODES or subcode == 2207042:
        return True
    low = str(message or "").lower()
    return code in (100, 190) and any(m in low for m in ACCOUNT_LEVEL_MARKERS)


def _request(method, path, token, *, params=None, data=None, timeout=60):
    """One Graph call. Raises MetaError with Meta's full error detail preserved."""
    import httpx
    url = f"{GRAPH}/{_version()}/{path.lstrip('/')}"
    try:
        response = httpx.request(
            method, url, params=params or {}, data=data or {},
            headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    except Exception as exc:
        raise MetaError(f"Meta Graph request failed ({method} {path}): {exc}",
                        ambiguous=True) from exc
    try:
        body = response.json()
    except Exception:
        body = {}
    if response.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        err = (body or {}).get("error") or {}
        message = err.get("message") or response.text[:400] or "request rejected"
        code, subcode = err.get("code"), err.get("error_subcode")
        detail = f"Meta Graph HTTP {response.status_code} code={code} subcode={subcode}: {message}"
        if err.get("error_user_msg"):
            detail += f" | {err['error_user_msg']}"
        raise MetaError(detail, status_code=response.status_code, code=code,
                        subcode=subcode,
                        account_level=_is_account_level(code, subcode, message))
    return body if isinstance(body, dict) else {}


def check_account(token, ig_user_id):
    """Non-posting probe: token reaches the expected account + quota headroom."""
    me = _request("GET", ig_user_id, token, params={"fields": "id,username"})
    quota = {}
    try:
        raw = _request("GET", f"{ig_user_id}/content_publishing_limit", token,
                       params={"fields": "quota_usage,config"})
        rows = raw.get("data") or []
        if rows and isinstance(rows[0], dict):
            quota = {"quota_usage": rows[0].get("quota_usage"),
                     "quota_total": (rows[0].get("config") or {}).get("quota_total")}
    except MetaError:
        quota = {"quota_usage": None, "quota_total": None}
    return {"username": me.get("username"), **quota}


def publish_reel(token, ig_user_id, video_url, caption, poll_timeout):
    quota = check_account(token, ig_user_id)
    usage, total = quota.get("quota_usage"), quota.get("quota_total")
    if isinstance(usage, int) and isinstance(total, int) and total and usage >= total:
        raise MetaError(
            f"Instagram publishing quota exhausted ({usage}/{total} in rolling 24h); "
            "wait for the window to roll", code=9, subcode=2207042, account_level=True)

    container = _request("POST", f"{ig_user_id}/media", token, data={
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption or "",
        "share_to_feed": "true",
    })
    container_id = container.get("id")
    if not container_id:
        raise MetaError(f"Meta container create returned no id: {str(container)[:300]}",
                        ambiguous=True)

    # Poll transcode. 420s default: Instagram's first transcode can fail and
    # self-retry for minutes; a 180s ceiling declared real posts dead (2026-09/10).
    deadline = time.time() + max(30, int(poll_timeout))
    status, status_detail = None, None
    while time.time() < deadline:
        info = _request("GET", container_id, token,
                        params={"fields": "status_code,status"}, timeout=30)
        status, status_detail = info.get("status_code"), info.get("status")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise MetaError(
                f"Instagram container {status.lower()}: {status_detail or 'no detail'} "
                f"(container_id={container_id})")
        time.sleep(10)
    else:
        raise MetaError(
            f"Instagram container still {status or 'unknown'} after {poll_timeout}s "
            f"(container_id={container_id}; detail={status_detail})", ambiguous=True)

    published = _request("POST", f"{ig_user_id}/media_publish", token,
                         data={"creation_id": container_id})
    media_id = published.get("id")
    if not media_id:
        raise MetaError(f"Meta media_publish returned no id: {str(published)[:300]}",
                        ambiguous=True)
    permalink = None
    try:
        info = _request("GET", media_id, token, params={"fields": "permalink"}, timeout=30)
        permalink = info.get("permalink")
    except MetaError:
        pass
    return media_id, permalink, container_id


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("--video-url", default="", help="PUBLIC https url to the mp4 (host_public.py)")
    parser.add_argument("--caption", default="", help="Caption incl. hashtags")
    parser.add_argument("--confirm", action="store_true", help="Required to actually publish.")
    parser.add_argument("--check", action="store_true",
                        help="Non-posting probe: verify token/account/quota and exit.")
    parser.add_argument("--poll-timeout", type=int, default=420,
                        help="Seconds to wait for Instagram transcode (420 = learned ceiling).")
    return parser


def main():
    args = build_parser().parse_args()
    load_env()
    if not args.check and args.video_url and not args.confirm:
        emit({"status": "preview", "would_upload": True, "platform": "instagram",
              "via": "meta_graph", "video_url": args.video_url, "caption": args.caption,
              "note": "DRY RUN. Re-run with --confirm to publish."})
        return
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    if not token or not ig_user_id:
        fail("IG_ACCESS_TOKEN/IG_USER_ID not configured (Meta Business Page token + "
             "Instagram professional account id; see INSTAGRAM-DIRECT-SETUP.md)",
             platform="instagram", account_level=True)
        return

    if args.check:
        try:
            info = check_account(token, ig_user_id)
        except MetaError as exc:
            fail(str(exc), platform="instagram", account_level=exc.account_level,
                 error_code=exc.code, error_subcode=exc.subcode)
            return
        emit({"status": "verified", "platform": "instagram", "via": "meta_graph",
              "username": info.get("username"), "quota_usage": info.get("quota_usage"),
              "quota_total": info.get("quota_total")})
        return

    if not args.video_url:
        fail("--video-url is required to publish", platform="instagram")
        return
    if not args.confirm:
        emit({"status": "preview", "would_upload": True, "platform": "instagram",
              "via": "meta_graph", "video_url": args.video_url, "caption": args.caption,
              "note": "DRY RUN. Re-run with --confirm to publish."})
        return

    try:
        media_id, permalink, container_id = publish_reel(
            token, ig_user_id, args.video_url, args.caption, args.poll_timeout)
    except MetaError as exc:
        fail(str(exc), platform="instagram", account_level=exc.account_level,
             error_code=exc.code, error_subcode=exc.subcode, ambiguous=exc.ambiguous,
             rate_limited=exc.subcode == 2207042 or exc.code in (4, 17, 32, 613))
        return
    emit({"status": "uploaded", "platform": "instagram", "via": "meta_graph",
          "post_id": media_id, "media_id": media_id, "container_id": container_id,
          "media_url": permalink, "permalink": permalink})


if __name__ == "__main__":
    main()
