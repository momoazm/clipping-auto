"""Fail-closed destination-account checks for the MrBeast clipping workflow.

The platform account IDs live in GitHub secrets, so a workflow can otherwise publish to a
different connected account without the repository making that visible. This check resolves
the configured Meta Instagram account and the TikTok creator identity before any media upload begins.
It prints usernames only; credentials and opaque account IDs are never logged.
"""
import argparse
import json
import os
from pathlib import Path
import sys


GRAPH = "https://graph.facebook.com"
TIKTOK_TOKEN = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_CREATOR = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"


def normalize(value):
    return str(value or "").strip().lstrip("@").lower()


def stop(message):
    print(json.dumps({"error": message}, ensure_ascii=True), file=sys.stderr)
    raise SystemExit(1)


def verify_instagram(expected, require_ready=False):
    """Direct Meta Graph check (Facebook Login route): the Page token in
    IG_ACCESS_TOKEN must resolve IG_USER_ID to the expected professional account.
    Fail-closed: a wrong/missing/expired token stops the run before any upload."""
    import httpx
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    if not token or not ig_user_id:
        stop("Instagram account check: IG_ACCESS_TOKEN/IG_USER_ID not configured "
             "(Meta Business Page token + Instagram professional account id)")
    version = (os.environ.get("IG_GRAPH_VERSION") or "v25.0").strip().strip("/")
    try:
        response = httpx.get(f"{GRAPH}/{version}/{ig_user_id}",
                             params={"fields": "id,username"},
                             headers={"Authorization": f"Bearer {token}"}, timeout=30)
        body = response.json() if response.headers.get(
            "content-type", "").startswith("application/json") else {}
    except Exception as exc:
        stop(f"Instagram account check failed: {type(exc).__name__}")
    if response.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        err = (body or {}).get("error") or {}
        stop(f"Instagram account check failed: Meta Graph HTTP {response.status_code} "
             f"code={err.get('code')} subcode={err.get('error_subcode')}: "
             f"{err.get('message') or 'request rejected'}")
    actual = normalize(body.get("username"))
    if not actual:
        stop("Instagram account check: Meta returned no username for IG_USER_ID")
    if expected and actual != normalize(expected):
        stop(f"Instagram account check: IG_USER_ID is @{actual}, "
             f"expected @{normalize(expected)}")
    return actual, {"state": "ready", "detail": "meta_graph token resolves expected account"}


def persist_tiktok_tokens(token, refresh=None):
    """Keep a refreshed token available to the later upload step on this runner."""
    env_path = Path("API.env")
    if not env_path.is_file():
        return
    values = {"TIKTOK_ACCESS_TOKEN": token}
    if refresh:
        values["TIKTOK_REFRESH_TOKEN"] = refresh
    lines = []
    seen = set()
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, separator, _ = line.partition("=")
        if separator and key in values:
            if key not in seen:
                lines.append(f"{key}={values[key]}")
                seen.add(key)
        else:
            lines.append(line)
    for key, value in values.items():
        if key not in seen:
            lines.append(f"{key}={value}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def refresh_access_token():
    import httpx

    refresh = os.environ.get("TIKTOK_REFRESH_TOKEN", "").strip()
    key = os.environ.get("TIKTOK_CLIENT_KEY", "").strip()
    secret = os.environ.get("TIKTOK_CLIENT_SECRET", "").strip()
    if not (refresh and key and secret):
        return None
    try:
        response = httpx.post(
            TIKTOK_TOKEN,
            data={"client_key": key, "client_secret": secret,
                  "grant_type": "refresh_token", "refresh_token": refresh},
            headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30,
        )
        response.raise_for_status()
        payload = response.json() or {}
        token = str(payload.get("access_token") or "").strip()
        if not token:
            return None
        new_refresh = str(payload.get("refresh_token") or "").strip() or refresh
        os.environ["TIKTOK_ACCESS_TOKEN"] = token
        os.environ["TIKTOK_REFRESH_TOKEN"] = new_refresh
        persist_tiktok_tokens(token, new_refresh)
        return token
    except Exception:
        return None


def access_token():
    token = os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip()
    if token:
        return token
    if not any(os.environ.get(key, "").strip() for key in
               ("TIKTOK_REFRESH_TOKEN", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET")):
        return None
    token = refresh_access_token()
    if not token:
        stop("TikTok account check: no access token or usable refresh credentials")
    return token


def creator_info(token):
    import httpx

    try:
        response = httpx.post(
            TIKTOK_CREATOR,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=30,
        )
        try:
            body = response.json()
        except Exception:
            body = None
        return response, body
    except Exception:
        return None, None


def verify_tiktok(expected):
    token = access_token()
    if not token:
        return None
    response, body = creator_info(token)
    error = body.get("error") if isinstance(body, dict) else None
    failed = (response is None or response.status_code >= 400 or
              (isinstance(error, dict) and error.get("code") not in (None, "", "ok", 0)))
    if failed:
        refreshed = refresh_access_token()
        if refreshed and refreshed != token:
            response, body = creator_info(refreshed)
            error = body.get("error") if isinstance(body, dict) else None
            token = refreshed
        error_code = error.get("code") if isinstance(error, dict) else None
        if (response is None or response.status_code >= 400 or
                error_code not in (None, "", "ok", 0)):
            stop("TikTok creator check failed or returned an API error")
    creator = (body.get("data") or {}) if isinstance(body, dict) else {}
    actual = normalize(creator.get("creator_username"))
    if not actual:
        stop("TikTok creator check returned no creator username")
    if expected and actual != normalize(expected):
        stop(f"TikTok creator is @{actual}, expected @{normalize(expected)}")
    return actual


def channel_liveness(username):
    """Best-effort PUBLIC probe of the channel page (no API key needed).

    A suspended channel can still look configured, so the only cheap way to notice that
    uploads are guaranteed to fail is the public URL: YouTube answers 404 for a suspended or
    terminated channel (that is exactly what @itsmomoclips did on 2026-10-21). Anything
    other than 200/404 is treated as unknown -- datacenter IPs get consent walls and 429s,
    and a false alarm here would be worse than no alarm.
    """
    import httpx

    handle = normalize(username)
    if not handle:
        return {"reachable": None, "detail": "no username configured"}
    url = f"https://www.youtube.com/@{handle}"
    try:
        response = httpx.get(url, timeout=25, follow_redirects=True,
                             headers={"User-Agent": "Mozilla/5.0 (compatible; account-check)"})
    except Exception as exc:
        return {"url": url, "reachable": None, "detail": type(exc).__name__}
    if response.status_code == 200:
        return {"url": url, "reachable": True, "status": 200}
    if response.status_code == 404:
        return {"url": url, "reachable": False, "status": 404,
                "detail": "channel page not found -- suspended or terminated"}
    return {"url": url, "reachable": None, "status": response.status_code,
            "detail": "probe inconclusive"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--instagram", default=None, help="Expected Instagram username")
    parser.add_argument("--youtube", default=None, help="Expected YouTube username")
    parser.add_argument("--tiktok", default=os.environ.get("TIKTOK_EXPECTED_USERNAME"),
                        help="Expected TikTok username")
    parser.add_argument("--require-ready", action="store_true",
                        help="Fail closed when the Instagram token/account check fails")
    args = parser.parse_args()

    try:
        from _common import load_env
        load_env()
    except Exception:
        pass

    verified = {}
    readiness = {}
    if args.instagram:
        actual, info = verify_instagram(args.instagram, args.require_ready)
        verified["instagram"] = "@" + actual
        readiness["instagram"] = info
    if args.youtube:
        # YouTube publishing is suspended/deferred and no longer checked via Zernio.
        # Probe the public channel page only; never block the Instagram publish.
        live = channel_liveness(args.youtube)
        verified["youtube"] = "@" + normalize(args.youtube)
        if live.get("reachable") is False:
            print(f"::warning::YouTube channel @{normalize(args.youtube)} is not reachable "
                  f"(HTTP {live.get('status')}) -- suspended or removed.",
                  flush=True)
        readiness["youtube"] = {"state": "advisory", "channel": live}
    if args.tiktok:
        actual = verify_tiktok(args.tiktok)
        verified["tiktok"] = ("@" + actual) if actual else "skipped: credentials not configured"
    print(json.dumps({"status": "verified", "accounts": verified, "readiness": readiness}, ensure_ascii=True))


if __name__ == "__main__":
    main()
