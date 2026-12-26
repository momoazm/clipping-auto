"""Download a source video from a URL (YouTube, etc.) for the clipping pipeline.

Pipeline role: the front door when the user gives a link instead of a local file.
Fetches the best <=1440p MP4 into .tmp/ (higher res = a sharper 9:16 vertical crop) so
probe_video.py and the rest of the pipeline can treat it like any local source.

Uses yt-dlp's Python API and points it at our ffmpeg (for stream merging) via
_common.ffmpeg_bin(), so it works even when ffmpeg isn't on PATH.

Usage:
    python tools/download_video.py --url "https://youtu.be/..." \
        [--out .tmp/source.mp4] [--max-height 2160]

Prints JSON: {"path","title","duration","width","height","url","id"}
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

from _common import load_env, emit, fail, ffmpeg_bin, tmp_path, FFmpegMissing, REPO_ROOT

# The whole route chain must finish inside this budget: run_daily gives this tool 300s and
# the source-attempt loop wants the verdict well before the 60-minute Actions job timeout.
DOWNLOAD_DEADLINE_SEC = 330.0  # run_daily tool timeout 360s; Invidious 1080p ~190s at measured 1.6MiB/s
# Per-route budget. 25s killed a HEALTHY download mid-transfer (every scheduled run
# 2026-10-04..10-11 logged "yt-dlp route timed out after 25s" and never got a source),
# so each route now gets ~100s. The route list below was cut from 8 to 3 to match, and
# every attempt is clamped to whatever is left of DOWNLOAD_DEADLINE_SEC, so the whole
# chain still ends by 240s even if every route stalls for its full budget.
DOWNLOAD_ATTEMPT_TIMEOUT_SEC = 100.0


def _download_attempt(url, out_base, clients, use_proxy, fmt, ffmpeg_dir, cookie_file,
                      timeout=None):
    """Run one route in a killable yt-dlp child and return its metadata plus output path."""
    timeout = DOWNLOAD_ATTEMPT_TIMEOUT_SEC if timeout is None else timeout
    cmd = [sys.executable, "-m", "yt_dlp", "--format", fmt,
           "--format-sort", "res,vcodec:h264,acodec:m4a", "--merge-output-format", "mp4",
           "--output", out_base + ".%(ext)s", "--no-playlist", "--quiet", "--no-warnings",
           "--no-progress", "--force-overwrites", "--print-json", "--ffmpeg-location", ffmpeg_dir,
           "--force-ipv4",
           "--socket-timeout", "15", "--retries", "0", "--fragment-retries", "0",
           "--extractor-retries", "0", "--file-access-retries", "0", "--concurrent-fragments", "4"]
    if clients:
        cmd += ["--extractor-args", "youtube:player_client=" + ",".join(clients)]
    if cookie_file and os.path.isfile(cookie_file):
        cmd += ["--cookies", cookie_file]
    proxy = os.environ.get("YTDLP_PROXY")
    if proxy and use_proxy:
        cmd += ["--proxy", proxy]
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"yt-dlp route timed out after {timeout:.0f}s") from e
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise RuntimeError(tail or f"yt-dlp exited {proc.returncode}")
    info = None
    for line in reversed((proc.stdout or "").splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and (candidate.get("id") or candidate.get("title")):
            info = candidate
            break
    path = next((p for p in (out_base + ".mp4", out_base + ".mkv", out_base + ".webm")
                 if os.path.isfile(p)), None)
    if not path:
        raise RuntimeError("yt-dlp reported success but produced no media file")
    return info or {}, path


# --- Invidious companion-proxy route (ported from ranking-shorts, 2026-12-26) ---
# Manual #368: all 5 sources bot-walled ("Sign in to confirm you're not a bot")
# on every yt-dlp route incl. web_safari via WARP proxy + PO token. Ranking-shorts
# solved the identical wall: a public Invidious instance mints metadata from its
# own clean egress, and media is fetched through its companion proxy
# ({instance}/latest_version?id=&itag=&local=true) with parallel ranged chunks --
# direct googlevideo ranges 403/drop after a few MB from a foreign IP, companion
# ranges all return 206 (measured 2026-12-26: 1.45-1.74 MiB/s, 4-8 workers).
# avc1 tops out at 1080p, which meets the --min-height 1080 floor exactly.
# Disable with INVIDIOUS_DISABLED=1; override instances with INVIDIOUS_INSTANCES.
_INVIDIOUS_FALLBACKS = (
    "https://yt.chocolatemoo53.com",
    "https://invidious.f5.si",
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://iv.ggtyler.dev",
)
_ITAG_HEIGHT = {160:144,597:144,605:144,278:144,394:144,133:360,598:360,606:360,
                243:360,396:360,134:480,135:480,244:480,397:480,136:720,599:720,
                607:720,247:720,398:720,137:1080,602:1080,608:1080,248:1080,
                399:1080,266:2160,313:2160,401:2160}


_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_PROXY_CACHE = {"done": False, "value": None}

def _invidious_proxy():
    """Proxy for Invidious egress. #370: every instance 403s metadata from
    the GitHub runner IP directly. The workflow already runs WARP SOCKS at
    127.0.0.1:40000 for yt-dlp; routing Invidious through it changes egress.
    Env: INVIDIOUS_PROXY / YTDLP_PROXY win; INVIDIOUS_PROXY=off disables;
    in CI, auto-detect the WARP listener."""
    if _PROXY_CACHE["done"]:
        return _PROXY_CACHE["value"]
    _PROXY_CACHE["done"] = True
    for name in ("INVIDIOUS_PROXY", "YTDLP_PROXY"):
        v = (os.environ.get(name) or "").strip()
        if v:
            _PROXY_CACHE["value"] = None if v.lower() in ("off", "none", "direct") else v
            return _PROXY_CACHE["value"]
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true" or os.environ.get("CI"):
        import socket
        try:
            with socket.create_connection(("127.0.0.1", 40000), timeout=2):
                _PROXY_CACHE["value"] = "socks5h://127.0.0.1:40000"
        except OSError:
            pass
    return _PROXY_CACHE["value"]

def _http_fetch(url, timeout, range_header=None):
    """GET bytes; via curl when a proxy is set (urllib has no SOCKS),
    else urllib. Raises RuntimeError with HTTP status on >=400."""
    proxy = _invidious_proxy()
    headers = {"User-Agent": _BROWSER_UA,
               "Accept": "application/json,text/html,*/*;q=0.8",
               "Accept-Language": "en-US,en;q=0.9"}
    if range_header:
        headers["Range"] = range_header
    if proxy:
        cmd = ["curl", "-sS", "-L", "--fail-with-body",
               "--max-time", str(max(5, int(timeout))),
               "--proxy", proxy]
        for k, v in headers.items():
            cmd += ["-H", f"{k}: {v}"]
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
        if proc.returncode != 0:
            raise RuntimeError(f"curl rc={proc.returncode} "
                               f"{proc.stderr.decode('utf-8','replace')[:120]} "
                               f"body={proc.stdout[:80]!r}")
        return proc.stdout
    import urllib.request
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _invidious_enabled():
    return (os.environ.get("INVIDIOUS_DISABLED", "").strip().lower()
            not in ("1", "true", "yes"))


def _youtube_video_id(url):
    m = re.search(r"(?:[?&]v=|/shorts/|/embed/|/live/|/v/|youtu\.be/)([0-9A-Za-z_-]{11})", url or "")
    return m.group(1) if m else None


def _invidious_instances():
    override = (os.environ.get("INVIDIOUS_INSTANCES") or "").strip()
    if override:
        return [u.strip().rstrip("/") for u in override.split(",") if u.strip()]
    instances = list(_INVIDIOUS_FALLBACKS)
    try:
        discovered = json.loads(_http_fetch(
            "https://api.invidious.io/instances.json", 10).decode("utf-8", "replace"))
        for _name, info in discovered:
            uri = str((info or {}).get("uri") or "").rstrip("/")
            if (info or {}).get("api") and uri.startswith("https://") and uri not in instances:
                instances.append(uri)
    except Exception:
        pass
    return instances


def _stream_to(path, url, deadline, expected_size=0, chunk_size=2 * 1024 * 1024):
    """Parallel ranged fetch through the companion proxy; deadline-checked."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    total = int(expected_size or 0)
    if total <= 0:
        # No clen: 1-byte ranged probe; curl -I via proxy is unreliable for
        # Content-Range, so accept any non-empty body as liveness and let
        # caller expected_size normally supply total.
        _http_fetch(url, 20, "bytes=0-0")
    if total <= 0:
        raise RuntimeError("companion proxy reported no size")
    ranges = [(st, min(st + chunk_size, total) - 1) for st in range(0, total, chunk_size)]
    with open(path, "wb") as handle:
        handle.truncate(total)

    def _fetch(rng):
        st, en = rng
        last = None
        for attempt in range(5):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"download deadline reached at chunk {st}")
            try:
                data = _http_fetch(url, 60, f"bytes={st}-{en}")
                if len(data) != en - st + 1:
                    raise RuntimeError(f"short read {len(data)} of {en - st + 1}")
                with open(path, "r+b") as handle:
                    handle.seek(st)
                    handle.write(data)
                return len(data)
            except Exception as exc:
                last = exc
                if "deadline reached" in str(exc):
                    raise
                time.sleep(min(8.0, 1.5 * (attempt + 1)))
        raise RuntimeError(f"chunk {st}-{en} failed after 5 tries: {last}")

    written = 0
    with ThreadPoolExecutor(max_workers=8) as pool:  # measured 2.25MiB/s vs 1.45-1.74 at 4 workers
        futures = [pool.submit(_fetch, rng) for rng in ranges]
        for fut in as_completed(futures):
            written += fut.result()
    return written


def _download_via_invidious(url, out_base, ffmpeg_dir, min_height, max_height, deadline):
    """Returns (info, path). Raises with ALL instance errors aggregated."""
    vid = _youtube_video_id(url)
    if not vid:
        raise RuntimeError("not a YouTube URL")
    cap = min(max_height, 1080)  # avc1 ladder tops out at 1080
    errors = []
    instances = _invidious_instances()
    for idx, instance in enumerate(instances):
        left = deadline - time.monotonic()
        if left <= 20:
            errors.append(f"{instance}: no budget left ({left:.0f}s)")
            break
        # First instance gets the bulk (it is the known-working one); backups
        # get a bounded slice so a dead host cannot drain the yt-dlp fallback.
        slice_sec = left * 0.92 if idx == 0 else min(90.0, left / max(1, len(instances) - idx))
        inst_deadline = time.monotonic() + max(20.0, slice_sec)
        t0 = time.monotonic()
        print(f"[download] invidious {instance} start (floor {min_height} cap {cap} "
              f"proxy={'set' if _invidious_proxy() else 'direct'})",
              file=sys.stderr, flush=True)
        try:
            entry = json.loads(_http_fetch(
                f"{instance}/api/v1/videos/{vid}", 15).decode("utf-8", "replace"))
        except Exception as exc:
            err = f"{instance}: metadata {type(exc).__name__}: {str(exc)[:100]}"
            errors.append(err)
            print(f"[download] invidious {err}", file=sys.stderr, flush=True)
            continue
        video = audio = None
        for fmt in entry.get("adaptiveFormats") or []:
            mime = str(fmt.get("type") or "")
            if not fmt.get("url"):
                continue
            if mime.startswith("video/") and "avc1" in mime:
                digits = re.sub(r"\D", "", str(fmt.get("qualityLabel") or ""))
                height = int(digits) if digits else _ITAG_HEIGHT.get(int(fmt.get("itag") or 0), 0)
                if min_height <= height <= cap and (video is None or height > video[0]):
                    video = (height, fmt.get("itag"), int(fmt.get("clen") or 0))
            elif mime.startswith("audio/"):
                score = (2 if "mp4a" in mime else 1, int(fmt.get("clen") or 0))  # best m4a, not first
                if audio is None or score > audio[0]:
                    audio = (score, fmt.get("itag"), int(fmt.get("clen") or 0))
        if not video:
            errors.append(f"{instance}: no avc1 format in [{min_height},{cap}]")
            continue
        if not audio:
            errors.append(f"{instance}: no audio format")
            continue
        video_tmp, audio_tmp = out_base + ".iv.video", out_base + ".iv.audio"
        try:
            vurl = f"{instance}/latest_version?id={vid}&itag={video[1]}&local=true"
            aurl = f"{instance}/latest_version?id={vid}&itag={audio[1]}&local=true"
            if _stream_to(video_tmp, vurl, inst_deadline, video[2]) <= 0:
                raise RuntimeError("empty video stream")
            if _stream_to(audio_tmp, aurl, inst_deadline, audio[2]) <= 0:
                raise RuntimeError("empty audio stream")
            out = out_base + ".mp4"
            ffmpeg = os.path.join(ffmpeg_dir, "ffmpeg") if ffmpeg_dir else "ffmpeg"
            print(f"[download] invidious streams video={os.path.getsize(video_tmp)} "
                  f"audio={os.path.getsize(audio_tmp)} merging", file=sys.stderr, flush=True)
            proc = subprocess.run([ffmpeg, "-y", "-i", video_tmp, "-i", audio_tmp,
                                   "-c", "copy", "-movflags", "+faststart", out],
                                  capture_output=True, text=True, timeout=120)
            if proc.returncode != 0:
                raise RuntimeError("ffmpeg merge failed: " + (proc.stderr or "")[-400:])
            print(f"[download] invidious {instance} OK in {time.monotonic()-t0:.0f}s "
                  f"({video[0]}p)", file=sys.stderr, flush=True)
            info = {"title": entry.get("title"),
                    "duration": entry.get("lengthSeconds"),
                    "width": int(video[0] * 16 / 9), "height": video[0],
                    "id": vid, "route": "invidious"}
            return info, out
        except Exception as exc:
            err = f"{instance}: {type(exc).__name__}: {str(exc)[:160]}"
            errors.append(err)
            print(f"[download] invidious failed in {time.monotonic()-t0:.0f}s: {err}",
                  file=sys.stderr, flush=True)
            continue
        finally:
            for tmp in (video_tmp, audio_tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    raise RuntimeError("Invidious fallback failed: " + " ; ".join(errors or ["no instances"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", default=None, help="Output path (default .tmp/source.mp4)")
    parser.add_argument("--max-height", type=int, default=2160,
                        help="Highest source height to fetch before the 1080x1920 vertical render")
    parser.add_argument("--min-height", type=int, default=1080,
                        help="Refuse to download below this. A soft-bot-detected YouTube response "
                             "withholds the HD ladder and offers only <=360p -- better NO clip "
                             "(loud failure, surfaces the PO-token problem) than a soft low-res one.")
    args = parser.parse_args()

    load_env()
    out_path = args.out or tmp_path("source.mp4")
    out_base = os.path.splitext(out_path)[0]  # yt-dlp appends the real ext

    try:
        ffmpeg_dir = os.path.dirname(ffmpeg_bin())
    except FFmpegMissing as e:
        fail(str(e))
        return

    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        fail("yt-dlp not installed. Run: .venv/Scripts/python -m pip install yt-dlp")
        return

    h, lo = args.max_height, args.min_height
    base_opts = {
        # BEST QUALITY between `lo` (default 1080) and `h` (default 2160): the source
        # is 16:9 but the Short is a 9:16 vertical CROP of it, so a higher-res source = a sharper
        # crop (a 1080p source crops to a ~600px column -> upscaled -> soft; 2160p gives a much
        # sharper vertical crop when MrBeast's wide challenge footage is available at that size).
        # `format_sort` picks the HIGHEST resolution first, then H.264 (avc1) ONLY as a same-res
        # tie-break: avc1 tops out at 1080, so <=1080 stays light avc1 while 1440 comes as VP9/AV1
        # (fine on the cloud runner's RAM). The [height>={lo}] FLOOR is the fix for the real bug:
        # when the PO token/client auth doesn't engage, YouTube serves a degraded ladder (only
        # <=360p) and the old selector silently grabbed 360p -> a soft Short. Requiring >=1080
        # makes that case raise "Requested format is not available" so the attempt fails loudly
        # and the next client/route gets a shot. m4a audio avoids Opus-in-mp4.
        # (the "format" selector itself is set per-pass inside try_chain -- the floor varies)
        "format_sort": ["res", "vcodec:h264", "acodec:m4a"],
        "merge_output_format": "mp4",
        "outtmpl": out_base + ".%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ffmpeg_location": ffmpeg_dir,
        "overwrites": True,
        # A blocked source must move on to the next candidate instead of holding a scheduled
        # run through every yt-dlp retry/fragment retry. The route chain already provides the
        # fallback diversity; retries here only turn a fast failure into a long stall.
        "socket_timeout": 15,
        "retries": 0,
        "fragment_retries": 0,
        "extractor_retries": 0,
        "file_access_retries": 0,
        "concurrent_fragment_downloads": 4,
    }

    # On cloud/datacenter IPs (e.g. GitHub Actions) YouTube demands "confirm you're not
    # a bot". Authenticated cookies fix it: drop a Netscape cookies.txt at the project
    # root (or point YT_COOKIES_FILE at one). Absent locally -> normal residential use.
    cookie_file = os.environ.get("YT_COOKIES_FILE") or str(REPO_ROOT / "cookies.txt")
    if os.path.isfile(cookie_file):
        base_opts["cookiefile"] = cookie_file

    proxy = os.environ.get("YTDLP_PROXY")

    # Client/route chain, tried in order until one serves a >= lo ladder (2026-08-10).
    # Reduced 8 -> 3 routes when the per-route budget went 25s -> 100s (2026-10-12): with
    # ~100s per attempt the whole chain shares one 240s DOWNLOAD_DEADLINE_SEC (each attempt
    # is clamped to the time left), so a longer list would only mean fewer routes ever get
    # a full attempt instead of more fallback diversity.
    # The legs kept are the two that historically decide the run: yt-dlp's own client mix
    # direct (residential IP -> full 1080p ladder) and the same mix through WARP
    # (datacenter IP -> cleaner egress), plus one forced POT-capable client through WARP
    # for when YouTube still walls the default handshake. On a residential IP the default
    # mix wins first and the forced legs cost nothing; on a bot-walled datacenter IP the
    # default fails and the POT-covered legs still get their shot.
    # Android-only legs are intentionally omitted: they cannot use BgUtils POTs and the
    # recent failed runs ended on their repeated "sign in to confirm" responses.
    attempts = [
        # DEFAULT FIRST (2026-07-10): on a residential IP, yt-dlp's own client mix gets the
        # full 1080p ladder while FORCED clients fail (`tv` alone returns no formats at all
        # here, `android` caps at 360p) -- the hybrid laptop job died on exactly that. On a
        # bot-walled datacenter IP the default fails fast and the POT-covered chain below
        # still gets its shot, so this costs the cloud path nothing.
        (None, False),
        (None, True),
        (["web_safari"], True),
    ]

    deadline = time.monotonic() + DOWNLOAD_DEADLINE_SEC

    def try_chain(floor, chain_deadline=None):
        """Run the whole client/route chain demanding >= floor. Returns
        (info, path, degraded, last_err) -- degraded means at least one route
        answered but only with a ladder below the floor. Each attempt is clamped
        to the time left of DOWNLOAD_DEADLINE_SEC so the chain ends by it."""
        info, final_path, degraded, last_err = None, None, False, None
        for clients, use_proxy in attempts:
            remaining = (chain_deadline or deadline) - time.monotonic()
            if remaining <= 0:
                break
            opts = dict(base_opts)
            opts["format"] = (f"bv*[height<={h}][height>={floor}]+ba/b[height<={h}][height>={floor}]/"
                              f"bv*[height>={floor}]+ba/b[height>={floor}]")
            if clients:
                opts["extractor_args"] = {"youtube": {"player_client": clients}}
            if proxy and use_proxy:
                # Routing yt-dlp -- and only yt-dlp -- through WARP's local SOCKS (probed
                # 2026-07-03). Native downloader only: ffmpeg can't speak SOCKS.
                opts["proxy"] = proxy
            route = f"{'+'.join(clients) if clients else 'default'}{' via proxy' if (proxy and use_proxy) else ' direct'}"
            try:
                inf, path = _download_attempt(args.url, out_base, clients, use_proxy,
                                              opts["format"], ffmpeg_dir, cookie_file,
                                              timeout=min(DOWNLOAD_ATTEMPT_TIMEOUT_SEC, remaining))
            except Exception as e:
                msg = str(e)
                if "Requested format is not available" in msg:
                    degraded = True     # nothing >= floor offered on this route -> bot-degraded ladder
                last_err = f"[{route}] {msg}"
                print(f"[download] yt-dlp [{route}] failed: {msg[:200]}",
                      file=sys.stderr, flush=True)
                continue
            # Belt-and-suspenders floor check (a muxed fallback could still slip a low one through).
            got_h = inf.get("height") or 0
            if got_h and got_h < floor:
                degraded = True
                last_err = f"[{route}] served only {got_h}p"
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            info, final_path = inf, path
            break
        return info, final_path, degraded, last_err

    # Route order: in GitHub Actions yt-dlp is bot-walled at metadata on every
    # route (#368: 5/5 sources; #369 again, no Invidious attempt logged), so
    # Invidious goes FIRST and yt-dlp is the fallback. Do NOT gate this on
    # YTDLP_PROXY alone (#369: proxy env apparently absent/differently named in
    # the run step, so the gate never fired) -- GITHUB_ACTIONS/CI are set by
    # the runner itself and cannot be forgotten in workflow env. Locally
    # (residential, no CI/proxy) yt-dlp wins the sharper 1440/2160 ladder
    # first, capped so Invidious still gets budget. INVIDIOUS_FIRST=1 forces
    # Invidious first anywhere; INVIDIOUS_FIRST=0 forces yt-dlp first.
    _inv_first_env = os.environ.get("INVIDIOUS_FIRST", "").strip().lower()
    _in_ci = (os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
              or os.environ.get("CI", "").strip().lower() in ("1", "true", "yes"))
    if _inv_first_env in ("1", "true", "yes"):
        invidious_first = True
    elif _inv_first_env in ("0", "false", "no"):
        invidious_first = False
    else:
        invidious_first = _in_ci or bool(proxy)
    print(f"[download] route order={'invidious-first' if invidious_first else 'yt-dlp-first'} "
          f"ci={_in_ci} proxy_set={bool(proxy)} "
          f"invidious_enabled={_invidious_enabled()}",
          file=sys.stderr, flush=True)
    info = final_path = None
    degraded, last_err = False, None

    def try_invidious(floor):
        if not (_invidious_enabled() and _youtube_video_id(args.url)):
            return None, None, "invidious disabled or non-YouTube URL"
        try:
            return (*_download_via_invidious(args.url, out_base, ffmpeg_dir,
                                             floor, h, deadline), None)
        except Exception as e:
            return None, None, f"[invidious] {e}"

    if invidious_first:
        info, final_path, last_err = try_invidious(lo)
        if info is None:
            info, final_path, degraded, err2 = try_chain(lo)
            last_err = " ; ".join(e for e in (last_err, err2) if e)
    else:
        yt_deadline = min(deadline, time.monotonic() + 150.0)
        info, final_path, degraded, last_err = try_chain(lo, yt_deadline)
        if info is None:
            info, final_path, err2 = try_invidious(lo)
            last_err = " ; ".join(e for e in (last_err, err2) if e)

    # Cloud runners since 2026-07-09: YouTube can wall EVERY datacenter route down to a
    # <=360p ladder. YTDLP_DEGRADED_MIN=<height> opts in to a SECOND pass that accepts the
    # best available >= that height instead of failing the run -- a soft Short beats a
    # silent channel, and format_sort still grabs the highest ladder on healthy days.
    took_degraded = False
    degraded_min = int(os.environ.get("YTDLP_DEGRADED_MIN", "0") or 0)
    if info is None and degraded and 0 < degraded_min < lo:
        info, final_path, _, last_err2 = try_chain(degraded_min)
        if info is not None:
            took_degraded = True
        else:
            last_err = last_err2 or last_err

    if info is None:
        if degraded:
            fail(f"no format >= {lo}p offered on ANY client/route -- YouTube served a "
                 f"degraded/bot-limited ladder; refusing to download a soft low-res source "
                 f"(last: {last_err})", url=args.url, degraded=True)
        else:
            fail(f"yt-dlp download failed: {last_err}", url=args.url)
        return

    if not os.path.isfile(final_path):
        fail("Download reported success but no output file was found.", url=args.url)
        return

    emit({
        "path": final_path,
        "title": info.get("title"),
        "duration": info.get("duration"),
        "width": info.get("width"),
        "height": info.get("height"),
        "url": args.url,
        "id": info.get("id"),
        "degraded": took_degraded,
    })


if __name__ == "__main__":
    main()
