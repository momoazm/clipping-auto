"""Headless daily orchestrator for the clipping automation."""
import argparse
import datetime
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE / "tools"
TMP = HERE / ".tmp"
CONFIG = HERE / "config" / "channels.json"
HISTORY = HERE / "state" / "clipped_history.json"
DELIVERY_COOLDOWNS = HERE / "state" / "delivery_cooldowns.json"
IG_POST_LOG = HERE / "state" / "ig_post_log.json"

sys.path.insert(0, str(TOOLS))
from _common import log_experiment_ledger, log_ig_post  # noqa: E402
import build_captions  # noqa: E402  (default caption preset resolution)
import clip_variants  # noqa: E402  (deterministic cohort/hook/caption logic)
import daily_tests  # noqa: E402  (daily feature tests vs champion control)
import content_types  # noqa: E402  (BEAST_MOMENT tagging + PRICE_LADDER feature)
import select_clips  # noqa: E402  (title QA helpers, shared with the selector)
# Crash-safe local ledger: written the instant a source is picked, BEFORE any heavy
# download/transcribe/render/upload. Untracked + gitignored for local runs, while the
# GitHub workflow makes a tracked reservation commit before processing starts. Both ledgers
# are permanent: once a source is selected, the same long-form video is never re-clipped.
LEDGER = HERE / "state" / "attempted_local.json"
# Per-segment anti-duplicate claims (2026-12-30): one JSONL row per claimed
# (source_id, start, end), written BEFORE the clip is rendered/created.
# Layer under the source-level reservation above.
CONTENT_CLAIMS = HERE / "state" / "content_claims.jsonl"
_CLAIMED_THIS_RUN = set()

try:
    from dotenv import load_dotenv
    load_dotenv(HERE / "API.env")
except ImportError:
    pass

# Manual dispatches keep finished Shorts in the Actions artifact so the actual
# encoded files can be reviewed. Scheduled runs still clean up after delivery.
KEEP_RENDERED_CLIPS = os.environ.get("KEEP_RENDERED_CLIPS") == "1"

# Hashtags improve discovery but are not a delivery prerequisite. Keep a deterministic
# fallback so a slow or unavailable LLM provider cannot discard an otherwise-rendered clip.
# Same no-filler rule as generate_hashtags.BASE (2026 Shorts/Reels research).
# Niche floor only (2026-12-27): no #shorts block -- see clip_variants.
FALLBACK_HASHTAGS = ["mrbeast", "beastgames", "moneychallenge"]

# Titles that get the post itself removed: proven 2026-09-20 on the streamer channel
# (YouTube pulled the upload within minutes and Instagram refused processing when the
# title framed real-person violence). Screened per clip BEFORE render/upload spend; a
# flagged clip is skipped, never published. Narrow by design: gaming hyperbole (kill
# feed, "I'm dead", knife/gun props) is NOT here.
UNSAFE_TITLE_RE = re.compile(
    r"\b(?:assault(?:s|ed|ing)?|murder(?:s|ed|ing)?|rape[sd]?|kidnap(?:s|ped|ping)?|"
    r"tortur(?:e|ed|ing)|suicid(?:e|al)|behead(?:s|ed|ing)?|strangl(?:e|es|ed|ing)?|"
    r"molest(?:s|ed|ing)?|stab(?:b)?(?:s|ed|ing)?|lynch(?:es|ed|ing)?|massacre[sd]?|"
    r"abduct(?:s|ed|ing)?|porn|hentai|nude|naked|erotic|bestiality|sex\s*tape)\b",
    re.IGNORECASE,
)

# --- Meta Graph secret keys (passed as env vars by the workflow; in API.env locally) ---
IG_ENABLED = bool(os.environ.get("BUFFER_API_KEY")) and bool(os.environ.get("BUFFER_CHANNEL_ID"))
TIKTOK_ENABLED = (
    bool(os.environ.get("TIKTOK_ACCESS_TOKEN")) or
    all(bool(os.environ.get(key)) for key in
        ("TIKTOK_REFRESH_TOKEN", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"))
)

def log(*a):
    print("[run_daily]", *a, file=sys.stderr, flush=True)

def _gh_warning(message):
    """Surface a condition as a yellow Actions annotation (also visible in plain logs)."""
    print(f"::warning::{message}", flush=True)

def platform_account_suspended(exc):
    """True when a platform says the connected ACCOUNT is suspended (not the upload).

    Two shapes arrive in practice: YouTube's raw upload-session 403
    (`reason: authenticatedUserAccountSuspended`) and Zernio's normalised wording
    ("Your YouTube account or channel is suspended"). A suspended channel can never be
    retried into success, so the run must stop trying instead of failing every clip.
    """
    text = str(exc or "").lower()
    markers = (
        "authenticateduseraccountsuspended",
        "account of the authenticated user is suspended",
        "account or channel is suspended",
        "channel is suspended",
    )
    return any(marker in text for marker in markers)

def purge_files(*paths):
    """Delete temp files once they're finally used (best-effort; never fails the run)."""
    for p in paths:
        if not p:
            continue
        try:
            os.remove(p)
        except OSError:
            pass

def _extract_json(text):
    """Best-effort JSON from tool stdout: plain, fenced, or embedded in log noise.

    Transcript/ranker tools occasionally emit markdown fences, preamble lines, or a
    top-level array; a parse miss must degrade to fallback, never crash the run.
    """
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                value, _ = decoder.raw_decode(text[i:])
                return value
            except Exception:
                continue
    return None


class ToolError(RuntimeError):
    """A child tool returned a structured JSON error."""

    def __init__(self, script, data):
        self.script = script
        self.data = data if isinstance(data, dict) else {}
        super().__init__(f"{script}: {self.data.get('error') or 'tool failed'}")


def _error_data(exc):
    return exc.data if isinstance(exc, ToolError) else {}


def _parse_utc(value):
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)

def run_tool(script, *args):
    cmd = [sys.executable, str(TOOLS / script), *map(str, args)]
    log("->", script, *[a for a in args])
    # A blocked source must not consume the whole daily slot. Keep transcription/rendering
    # generous, but bound each network/media child so the source-attempt loop can advance.
    tool_timeouts = {
        "find_source_video.py": 120,
        "download_video.py": 360,  # Invidious 1080p companion fetch ~190s + fallback headroom
        "transcribe_video.py": 600,
        # The selector may try the configured Gemini/Groq fallbacks, but each provider call is
        # bounded inside select_clips.py. Leave enough room for the whole configured chain while
        # still returning to the source-attempt loop well before the 60-minute Actions timeout.
        "select_clips.py": 360,
        # One bounded storyboard request plus local frame sampling. The tool itself falls back
        # to the transcript candidates when Gemini vision is unavailable.
        "rank_visual_clips.py": 360,
        "reframe_crop.py": 300,
        "plan_effects.py": 120,
        "build_captions.py": 120,
        "render_clip.py": 300,
        "prepare_upload_media.py": 240,
        "generate_hashtags.py": 120,
        "build_sfx.py": 120,
        "host_public.py": 90,
        "upload_youtube.py": 180,
        # Must outlive upload_instagram's 420s Meta transcode poll + quota/permalink calls.
        "upload_instagram.py": 780,
        "upload_tiktok.py": 300,
        # C6 no-source alert: one small CallMeBot GET, well under a minute.
        "send_whatsapp.py": 60,
    }
    timeout = tool_timeouts.get(script, 900)
    # Own process group: subprocess.run(timeout=) kills only the direct child, then
    # waits for pipe EOF -- a grandchild (curl/ffmpeg/host uploader) inheriting
    # stdout keeps the pipe open and communicate() hangs forever (run #366: 1h53m
    # at host_public.py despite its 240s timeout). Kill the whole group instead.
    proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        raise RuntimeError(f"{script}: timed out after {timeout}s (process group killed)")
    proc.stdout_text, proc.stderr_text = stdout, stderr
    # Surface child [download] route logs: stderr is captured, so without this
    # the Actions log shows no route evidence at all (#369: Invidious attempt
    # invisible, only final yt-dlp bot-wall error). Filtered to [download]
    # lines only -- no secret-bearing output is echoed.
    for _line in (stderr or "").splitlines():
        if "[download]" in _line:
            log(" ", _line.strip()[:300])
    data = _extract_json(proc.stdout_text)
    if data is None:
        raise RuntimeError(f"{script}: no JSON output (exit {proc.returncode}). stderr: {(proc.stderr_text or '')[-400:]}")
    if isinstance(data, dict) and data.get("error"):
        raise ToolError(script, data)
    return data


def _visual_candidate_count(count):
    """Keep a quality buffer without allowing the storyboard/API payload to grow unbounded."""
    return min(8, max(count + 2, count * 2))


def rank_visual_clips(source_path, count, selected):
    """Attach visual payoff/subject metadata, preserving a text-only fallback."""
    try:
        result = run_tool(
            "rank_visual_clips.py", "--video", source_path,
            "--transcript", TMP / "transcript.json",
            "--clips", TMP / "clips.json", "--count", count,
            "--out", TMP / "clips_visual.json",
        )
    except Exception as exc:
        # Vision is a quality enhancement, never a source-attempt prerequisite. A
        # runner/network/provider stall must leave the already-valid transcript set
        # available for rendering and delivery.
        log("visual ranker failed; using text-selected clips:", exc)
        return selected, {"provider": "orchestrator-fallback", "visual_fallback": True,
                          "visual_error": str(exc), "candidate_count": len(selected)}
    if result.get("visual_fallback"):
        log("visual ranker used transcript fallback:", result.get("visual_error"))
    return result.get("clips") or selected, result

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def source_history_record(history, source_id):
    """Return the first durable record for a source video, if one exists."""
    records = history.get("clipped", []) if isinstance(history, dict) else []
    for record in records or []:
        if isinstance(record, dict) and record.get("source_id") == source_id:
            return record
    return None


def source_clip_windows(record):
    """Normalize previously published source spans for overlap-safe continuation runs."""
    windows = []
    raw = record.get("clip_windows", []) if isinstance(record, dict) else []
    for item in raw or []:
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except (AttributeError, TypeError, ValueError):
            continue
        if end > start:
            window = {"start": start, "end": end}
            if isinstance(item, dict) and item.get("video_id"):
                window["video_id"] = item["video_id"]
            windows.append(window)
    return windows


def duration_target_count(duration, cfg):
    """Return the total desired clips for a source under the configured duration rule."""
    mode = str(cfg.get("clip_count_mode", "fixed")).strip().lower()
    if mode != "duration":
        return int(cfg.get("clips_per_day", 6))
    try:
        interval = max(1.0, float(cfg.get("clip_every_secs", 300)))
        seconds = max(1.0, float(duration or 0))
    except (TypeError, ValueError):
        return int(cfg.get("clips_per_day", 6))
    minimum = max(1, int(cfg.get("min_clips_per_run", 2)))
    return max(minimum, int(math.ceil(seconds / interval)))


def min_clips_required(min_clips_per_run, continuing):
    """Min-2 is a FRESH-source quality bar; a continuation run may finish with one clip.

    `continuing` means the source already has at least one published window (or the run
    explicitly asked for extra clips), so `desired_count` legitimately came out as 1 and
    refusing it would strand the last clip of a duration plan forever.
    """
    if continuing:
        return 1
    return max(1, int(min_clips_per_run))


def delivery_capacity(required_platforms, cfg, now=None):
    """Return the number of posts still safe for every required platform in this window."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    history = load_json(HISTORY, {"clipped": []})
    counts = recent_delivery_counts(history, now=now, post_times=load_ig_post_times())
    limit = max(1, int(cfg.get("max_platform_posts_per_24h", 6)))
    capacities = []
    for platform in sorted(required_platforms):
        if active_delivery_cooldown(platform, now=now):
            return 0
        capacities.append(max(0, limit - counts.get(platform, 0)))
    return min(capacities) if capacities else limit


def _atomic_write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_delivery_cooldowns():
    data = load_json(DELIVERY_COOLDOWNS, {})
    return data if isinstance(data, dict) else {}


def save_delivery_cooldown(platform, metadata):
    """Remember a provider account cooldown so the next run does not retry blindly."""
    now = datetime.datetime.now(datetime.timezone.utc)
    blocked_until = _parse_utc(metadata.get("rate_limited_until"))
    if blocked_until is None:
        # A 429 without a provider timestamp is still unsafe to hammer. Keep a
        # conservative one-day local cooldown until the provider is checked again.
        blocked_until = now + datetime.timedelta(hours=24)
    state = load_delivery_cooldowns()
    state[platform] = {
        "blocked_until": blocked_until.isoformat(),
        "reason": str(metadata.get("error") or "provider rate limit")[:240],
        "recorded_at": now.isoformat(),
    }
    _atomic_write_json(DELIVERY_COOLDOWNS, state)


def active_delivery_cooldown(platform, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    record = load_delivery_cooldowns().get(platform)
    if not isinstance(record, dict):
        return None
    until = _parse_utc(record.get("blocked_until"))
    if until and until > now:
        return record
    return None


def note_rate_limit(summary_dict, platform, exc):
    """Persist and expose a structured provider account cooldown."""
    metadata = _error_data(exc)
    if not metadata.get("rate_limited"):
        return
    blocked_until = metadata.get("rate_limited_until")
    summary_dict.setdefault("rate_limited_platforms", {})[platform] = {
        "blocked_until": blocked_until,
        "status_code": metadata.get("status_code"),
        "reason": str(metadata.get("error") or str(exc))[:240],
    }
    save_delivery_cooldown(platform, metadata)


def load_ig_post_times():
    """post_id -> posted_at from state/ig_post_log.json (per-post truth).

    History records are per SOURCE: a continuation run merges new post ids
    into the source record and overwrites its published_at, which made the
    rolling-24h guard re-count days-old posts as fresh (2026-12-31: two
    Dec-29 posts re-counted at Dec-30 19:12Z filled the 6/6 budget and the
    scheduled run quota-guarded to 0 despite only 4 real posts in window).
    """
    data = load_json(IG_POST_LOG, {})
    posts = data.get("posts", []) if isinstance(data, dict) else []
    times = {}
    for post in posts or []:
        if isinstance(post, dict) and post.get("post_id") and post.get("posted_at"):
            times[str(post["post_id"])] = post["posted_at"]
    return times


def recent_delivery_counts(history, now=None, post_times=None):
    """Count known platform posts from the last rolling 24 hours.

    Each post id counts once, at the EARLIEST time known for it:
    record["platform_posted_at"][id] (written at publish, never
    overwritten), the ig_post_log posted_at, then the record published_at.
    Legacy date-only records stay conservatively recent (today/yesterday).
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(hours=24)
    post_times = post_times or {}
    # platform -> {post_id: earliest known time or None for date-only recent}
    seen = {"youtube": {}, "instagram": {}, "tiktok": {}}
    records = history.get("clipped", []) if isinstance(history, dict) else []
    for record in records:
        if not isinstance(record, dict):
            continue
        published_at = _parse_utc(record.get("published_at"))
        date_only_recent = False
        if published_at is None:
            try:
                record_date = datetime.date.fromisoformat(str(record.get("date", "")))
            except ValueError:
                continue
            if record_date < (now.date() - datetime.timedelta(days=1)):
                continue
            date_only_recent = True
        per_post = record.get("platform_posted_at") or {}
        youtube_ids = record.get("youtube_post_ids")
        if youtube_ids is None:
            youtube_ids = record.get("clip_video_ids", [])
        instagram_ids = record.get("instagram_post_ids")
        if instagram_ids is None:
            instagram_ids = record.get("platform_post_ids", [])
        platform_ids = {
            "youtube": youtube_ids,
            "instagram": instagram_ids,
            "tiktok": record.get("tiktok_post_ids", []),
        }
        for platform, ids in platform_ids.items():
            for post_id in ids or []:
                if not post_id:
                    continue
                candidates = [t for t in (
                    _parse_utc(per_post.get(str(post_id))),
                    _parse_utc(post_times.get(str(post_id))),
                    published_at,
                ) if t is not None]
                known = min(candidates) if candidates else None
                previous = seen[platform].get(str(post_id), "absent")
                if previous == "absent":
                    seen[platform][str(post_id)] = known
                elif known is not None and (previous is None or known < previous):
                    seen[platform][str(post_id)] = known
                # date_only_recent with no timestamp: known stays None = recent
    return {
        platform: sum(1 for t in ids.values() if t is None or t >= cutoff)
        for platform, ids in seen.items()
    }


def delivery_budget_guard(required_platforms, requested, cfg, now=None):
    """Reserve a full run before rendering so a quota cannot create partial uploads."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    history = load_json(HISTORY, {"clipped": []})
    counts = recent_delivery_counts(history, now=now, post_times=load_ig_post_times())
    limit = max(1, int(cfg.get("max_platform_posts_per_24h", 6)))
    blocked = {}
    for platform in sorted(required_platforms):
        cooldown = active_delivery_cooldown(platform, now=now)
        if cooldown:
            blocked[platform] = {
                "reason": "active_provider_cooldown",
                "blocked_until": cooldown.get("blocked_until"),
            }
        elif counts.get(platform, 0) + requested > limit:
            blocked[platform] = {
                "reason": "rolling_24h_post_budget",
                "blocked_until": None,
            }
    return {
        "max_posts_per_24h": limit,
        "requested": requested,
        "recent_posts": {platform: counts.get(platform, 0) for platform in sorted(required_platforms)},
        "blocked": blocked,
    }

def load_ledger_ids():
    """Source ids picked by any prior local run.

    A local reservation is permanent, matching the tracked history used by Actions. This is
    intentional: retrying a broken source later is how duplicate Shorts re-enter the feed.
    """
    data = load_json(LEDGER, {"attempted": []})
    records = (data.get("attempted") if isinstance(data, dict) else data) or []
    ids = set()
    for r in records:
        sid = r.get("source_id") if isinstance(r, dict) else r
        if not sid:
            continue
        ids.add(sid)
    return ids


def mark_ledger(sid):
    """Persist a just-picked source id to the crash-safe local ledger IMMEDIATELY,
    before any heavy processing. Atomic write (fsync + os.replace) so a power cut can't
    leave the file half-written."""
    if not sid:
        return
    data = load_json(LEDGER, {"attempted": []})
    if isinstance(data, list):
        data = {"attempted": data}
    seen = {r.get("source_id") if isinstance(r, dict) else r for r in data.get("attempted", [])}
    if sid in seen:
        return
    data.setdefault("attempted", []).append(
        {"source_id": sid, "date": datetime.date.today().isoformat()})
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_name(LEDGER.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, LEDGER)  # atomic on the same filesystem
    log(f"ledger: recorded picked source {sid} (crash-safe, pre-processing)")


def record_attempts(attempted_ids, dry_run):
    """Persist every source id picked this run (success OR fail) as a permanent reservation.

    The workflow commits this file even when processing fails. Dry runs deliberately do not
    change the reservation history.
    """
    if dry_run or not attempted_ids:
        return
    hist = load_json(HISTORY, {"clipped": []})
    if isinstance(hist, list):
        hist = {"clipped": hist}
    seen = set()
    for key in ("clipped", "attempted"):
        for record in hist.get(key, []) or []:
            sid = record.get("source_id") if isinstance(record, dict) else record
            if sid:
                seen.add(sid)
    today = datetime.date.today().isoformat()
    changed = False
    for sid in attempted_ids:
        if sid and sid not in seen:
            hist.setdefault("attempted", []).append({"source_id": sid, "date": today})
            seen.add(sid)
            changed = True
    if changed:
        _atomic_write_json(HISTORY, hist)
        log(f"recorded {len(attempted_ids)} attempted source(s) to no-repeat memory")


def load_content_claim_keys():
    """Claim keys persisted by prior runs (state/content_claims.jsonl)."""
    keys = set()
    try:
        with open(CONTENT_CLAIMS, encoding="utf-8") as f:
            for line in f:
                try:
                    key = json.loads(line).get("claim_key")
                except (ValueError, AttributeError):
                    continue
                if key:
                    keys.add(key)
    except OSError:
        pass
    return keys


def claim_content_segment(key, metadata, persist=True):
    """Claim one source segment BEFORE creating/rendering it.

    Returns False if already claimed (prior run or earlier this run) --
    caller must skip the clip, never re-create it. Claimed stays claimed
    even if render/upload later fails, matching record_attempts()
    permanence. Dry runs check + remember in-memory, never persist.
    """
    if key in _CLAIMED_THIS_RUN or key in load_content_claim_keys():
        return False
    _CLAIMED_THIS_RUN.add(key)
    if persist:
        CONTENT_CLAIMS.parent.mkdir(parents=True, exist_ok=True)
        row = {"claim_key": key,
               "claimed_at": datetime.datetime.now(
                   datetime.timezone.utc).isoformat(),
               **(metadata or {})}
        with open(CONTENT_CLAIMS, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return True


# C6: persistent no-source streak. The workflow's commit steps only `git add` an explicit
# whitelist of state files, so state/no_source_streak.json is listed there too -- without
# it this counter would be reset on every checkout and a multi-day drought could never
# be detected.
NO_SOURCE_STREAK = HERE / "state" / "no_source_streak.json"
# Alert once the streak reaches this many consecutive no-source DAYS (one count per day,
# see counted_on below), then stay quiet for the cooldown so a drought cannot spam WhatsApp.
NO_SOURCE_ALERT_AFTER = 3
NO_SOURCE_ALERT_COOLDOWN_HOURS = 24


def note_no_source(detail, dry_run):
    """Count one more run that ended with no source; WhatsApp Moemen at the threshold.

    Never raises: an alert failure (missing CallMeBot keys, network) is only logged, so the
    pipeline keeps its own exit behaviour. Dry runs count nothing (they are tests, not
    droughts). The streak is counted at most once per calendar day even though one run can
    hit several no_source sites (reservation preflight, finder, per-attempt loop, final
    empty-selection exit), so `counted_on` is the de-duplication key.
    """
    today = datetime.date.today().isoformat()
    excerpt = " ".join(str(detail or "").split())[:200]
    if dry_run:
        log(f"no_source streak: dry run, not counted (detail: {excerpt})")
        return
    try:
        state = load_json(NO_SOURCE_STREAK, {})
        if not isinstance(state, dict):
            state = {}
        count = state.get("count", 0)
        if state.get("counted_on") != today:
            count = int(count) + 1
        state.update({
            "count": count,
            "counted_on": today,
            "last_detail": excerpt,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        _atomic_write_json(NO_SOURCE_STREAK, state)
        log(f"no_source streak: {count} day(s) without a source (threshold {NO_SOURCE_ALERT_AFTER})")
        # Green-but-empty runs hid a three-day drought in October 2026. NO_SOURCE_OK keeps the
        # job green on purpose, so the annotation is what makes it visible in the Actions UI.
        _gh_warning(f"no_source streak: {count} day(s) without a source "
                    f"(alert at {NO_SOURCE_ALERT_AFTER}) -- {excerpt}")
        if count < NO_SOURCE_ALERT_AFTER:
            return
        last_alert = _parse_utc(state.get("last_alert_at"))
        now = datetime.datetime.now(datetime.timezone.utc)
        if last_alert and (now - last_alert).total_seconds() < NO_SOURCE_ALERT_COOLDOWN_HOURS * 3600:
            log("no_source streak: alert suppressed inside the cooldown")
            return
        msg = (f"Clipping pipeline: {count} consecutive day(s) with no source video. "
               f"Last: {excerpt or 'no detail'}")
        run_tool("send_whatsapp.py", "--text", msg)
        state["last_alert_at"] = now.isoformat()
        _atomic_write_json(NO_SOURCE_STREAK, state)
    except Exception as e:
        log("no_source streak tracking failed (ignored):", e)


def reset_no_source_streak():
    """Clear the counter once a run actually selected clips (keep the alert cooldown)."""
    try:
        state = load_json(NO_SOURCE_STREAK, None)
        if not isinstance(state, dict) or not state.get("count"):
            return
        state.update({
            "count": 0,
            "counted_on": None,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        _atomic_write_json(NO_SOURCE_STREAK, state)
        log("no_source streak: reset after a successful selection")
    except Exception as e:
        log("no_source streak reset failed (ignored):", e)


def ensure_sfx():
    sfx_dir = HERE / "config" / "sfx"
    if not list(sfx_dir.glob("*.wav")):
        try:
            run_tool("build_sfx.py")
        except Exception as e:
            log("build_sfx failed:", e)


def hook_variant(clip, hook):
    """Stable label for measuring which opening promise wins without guessing later."""
    focus = clip.get("focus_mode")
    if focus == "action":
        return "action_payoff"
    if focus == "wide":
        return "wide_context"
    if "?" in hook:
        return "question"
    return "specific_claim"


def clip_transcript_snippet(clip, limit=200):
    """Spoken text inside the clip window, as the hashtag prompt's `--snippet`.

    generate_hashtags' PROMPT has two separate fields -- "Clip hook line: {hook}" and
    "Transcript snippet: {snippet}". The old caller passed the hook as BOTH, so the model
    saw the hook twice and never any real speech, which is why the tag list came out
    generic. This returns the words actually spoken inside the clip window instead (from
    .tmp/transcript.json, the same file every other tool reads); it never raises, so a
    missing/odd transcript degrades to the hook rather than failing the upload loop.
    """
    transcript = load_json(TMP / "transcript.json", {})
    if not isinstance(transcript, dict):
        return ""
    try:
        start = float(clip.get("start"))
        end = float(clip.get("end"))
    except (TypeError, ValueError):
        return ""
    parts = []
    words = transcript.get("words") or []
    for w in words:
        try:
            if float(w.get("start")) >= start and float(w.get("end")) <= end and str(w.get("w", "")).strip():
                parts.append(str(w["w"]).strip())
        except (TypeError, ValueError, AttributeError):
            continue
    text = " ".join(parts)
    if not text:
        # No word fell fully inside the window (snapping can produce a tight span, or the
        # transcript only carries segments): fall back to the nearest segments so the field
        # is never empty for no reason.
        segs = transcript.get("segments") or []
        for s in segs:
            try:
                if float(s.get("end")) > start and float(s.get("start")) < end:
                    text += (" " + str(s.get("text", "")).strip())
            except (TypeError, ValueError, AttributeError):
                continue
        text = " ".join(text.split())
    return text[:limit].strip()


def attempt_instagram_upload(short_path, caption, clip_num, summary_dict, entry_dict,
                              public_url=None, style=None, experiment=False):
    """Publish to the pinned Instagram account and return whether it was confirmed uploaded."""
    if not IG_ENABLED:
        detail = "BUFFER_API_KEY/BUFFER_CHANNEL_ID not configured"
        log(f"clip {clip_num}: Instagram upload skipped ({detail})")
        entry_dict["instagram_error"] = detail
        summary_dict.setdefault("instagram_errors", []).append({"clip": clip_num, "error": detail})
        return False

    def publish(path):
        # Direct local-bytes upload to Buffer; no public host in IG path.
        return run_tool("upload_instagram.py", "--video-file", path,
                        "--caption", caption, "--confirm")

    def _err_text(exc):
        text = str(exc).lower()
        metadata = _error_data(exc)
        if metadata:
            text += " " + json.dumps(metadata, ensure_ascii=True).lower()
        return text

    def is_media_format_reject(exc):
        return any(marker in _err_text(exc)
                   for marker in ("re-export", "h.264", "aac audio", "user_content"))

    def is_transcode_failure(exc):
        # Meta rejected the hosted URL/container processing, not the pixels:
        # re-hosting the same mp4 elsewhere is the fix (ranking-shorts lesson).
        return any(marker in _err_text(exc) for marker in (
            "progressive_video_not_ready", "mediainfoextraction",
            "media info extraction", "could not be processed",
            "container error", "transcod"))

    try:
        # Instagram via Buffer direct file upload: public hosting is only
        # needed for YouTube now, so host failures cannot block IG.
        reencoded = None
        try:
            ig = publish(short_path)
        except Exception as first_err:
            if is_transcode_failure(first_err) and not is_media_format_reject(first_err):
                log(f"clip {clip_num}: IG/Buffer transcode reject; "
                    f"one retry with fresh asset: {first_err}")
                ig = publish(short_path)
                entry_dict["instagram_direct_retry"] = True
            elif not is_media_format_reject(first_err):
                raise
            else:
                log(f"clip {clip_num}: IG rejected media format; re-encode + "
                    f"one retry: {first_err}")
                reencoded = str(TMP / f"short_{clip_num}_ig_reupload.mp4")
                run_tool("prepare_upload_media.py", "--input", short_path, "--output", reencoded)
                ig = publish(reencoded)
                entry_dict["instagram_format_retry"] = True
        finally:
            if reencoded and not KEEP_RENDERED_CLIPS:
                purge_files(reencoded)
        media_id = ig.get("post_id") or ig.get("media_id")
        entry_dict["instagram_media_id"] = media_id
        # Split ids, never conflated (framework gap 0.3.2): whichever ids the
        # Buffer result actually returns, the rest stay None.
        entry_dict["buffer_post_id"] = ig.get("post_id")
        entry_dict["ig_media_id"] = ig.get("media_id")
        entry_dict["ig_shortcode"] = ig.get("shortcode") or ig.get("ig_shortcode")
        entry_dict["ig_permalink"] = ig.get("permalink") or ig.get("ig_permalink")
        if ig.get("duplicate"):
            entry_dict["instagram_duplicate"] = True
        log(f"clip {clip_num}: Instagram -> {media_id}")
        if media_id:
            # Only NOW claim the weekly experiment slot -- the clip already rendered with
            # this style, but a failed IG post shouldn't burn the week's only experiment.
            if experiment:
                try:
                    claim = run_tool("pick_weekly_style.py", "--consume")
                    experiment = bool(claim.get("consumed"))
                except Exception as e:
                    log("pick_weekly_style --consume failed:", e)
                    experiment = False
            # Variant/layout/source tagging (daily-tests batch): the full
            # treatment + co-treatments ride in the IG log context AND the
            # append-only experiment ledger, so the weekly read can join
            # variant -> post -> metrics without archaeology.
            treatment = entry_dict.get("daily_test") or {}
            context = {"clip": clip_num, "hook": caption.split("\n", 1)[0][:120],
                       "hook_signal_score": entry_dict.get("hook_signal_score"),
                       "duration_sec": entry_dict.get("duration_sec"),
                       "focus_mode": entry_dict.get("focus_mode"),
                       "hook_variant": entry_dict.get("hook_variant"),
                       "overlay_lang": entry_dict.get("overlay_lang"),
                       "cliffhanger_cut": entry_dict.get("cliffhanger_cut"),
                       "audio": entry_dict.get("audio"),
                       "variant": treatment.get("variant"),
                       "content_type": entry_dict.get("content_type"),
                       "intended_content_type":
                           entry_dict.get("intended_content_type"),
                       "content_type_reason":
                           entry_dict.get("content_type_reason"),
                       "content_type_version":
                           entry_dict.get("content_type_version"),
                       "feature": entry_dict.get("feature"),
                       "feature_reason": entry_dict.get("feature_reason"),
                       "combined_variant": entry_dict.get("variant"),
                       "price_ladder_applied":
                           entry_dict.get("price_ladder_applied"),
                       "price_ladder_payload":
                           entry_dict.get("price_ladder_payload"),
                       "daily_test_suppressed_by":
                           entry_dict.get("daily_test_suppressed_by"),
                       "content_claim_key":
                           entry_dict.get("content_claim_key"),
                       "feature_id": treatment.get("feature_id"),
                       "feature_version": treatment.get("feature_version"),
                       "arm": treatment.get("arm"),
                       "champion_id": treatment.get("champion_id"),
                       "experiment_id": treatment.get("experiment_id"),
                       "experiment_date": treatment.get("experiment_date"),
                       "week_id": treatment.get("week_id"),
                       "weekday": treatment.get("weekday"),
                       "slot_index": treatment.get("slot_index"),
                       "assignment": treatment.get("assignment"),
                       "bucket": treatment.get("bucket"),
                       "kill_switch": treatment.get("kill_switch"),
                       "control_missing": treatment.get("control_missing"),
                       "daily_test_applied": entry_dict.get("daily_test_applied"),
                       "daily_test_reason": entry_dict.get("daily_test_reason"),
                       "daily_test_payload": entry_dict.get("daily_test_payload"),
                       "layout": entry_dict.get("layout"),
                       "layout_reason": entry_dict.get("layout_reason"),
                       "caption_style": entry_dict.get("caption_style"),
                       "source_id": entry_dict.get("source_id"),
                       "source_title": entry_dict.get("source_title"),
                       "source_start": entry_dict.get("source_start"),
                       "source_end": entry_dict.get("source_end"),
                       "render_end": entry_dict.get("render_end"),
                       "source_segment_hash": entry_dict.get("source_segment_hash"),
                       "caption_prompt": entry_dict.get("caption_prompt"),
                       "caption_prompt_id": entry_dict.get("caption_prompt_id"),
                       "hashtag_set": entry_dict.get("hashtag_set"),
                       "stakes_hook_applied": entry_dict.get("stakes_hook_applied"),
                       "cliffhanger_assigned": entry_dict.get("cliffhanger_assigned"),
                       "cliffhanger_applied": entry_dict.get("cliffhanger_applied"),
                       "cliffhanger_bucket": entry_dict.get("cliffhanger_bucket"),
                       "arabic_bucket": entry_dict.get("arabic_bucket"),
                       "buffer_post_id": entry_dict.get("buffer_post_id"),
                       "ig_media_id": entry_dict.get("ig_media_id"),
                       "ig_shortcode": entry_dict.get("ig_shortcode"),
                       "ig_permalink": entry_dict.get("ig_permalink")}
            log_ig_post(media_id, style=style, experiment=experiment,
                        context=context)
            try:
                log_experiment_ledger({
                    "buffer_post_id": entry_dict.get("buffer_post_id"),
                    "ig_media_id": entry_dict.get("ig_media_id"),
                    "ig_shortcode": entry_dict.get("ig_shortcode"),
                    "ig_permalink": entry_dict.get("ig_permalink"),
                    "delivery_status": "published",
                    "platforms": ["instagram"],
                    "source_id": entry_dict.get("source_id"),
                    "source_title": entry_dict.get("source_title"),
                    "clip_start_sec": entry_dict.get("source_start"),
                    "clip_end_sec": entry_dict.get("source_end"),
                    "render_end_sec": entry_dict.get("render_end"),
                    "source_segment_hash": entry_dict.get("source_segment_hash"),
                    "duration_sec": entry_dict.get("duration_sec"),
                    "treatment": treatment,
                    "content_type": entry_dict.get("content_type"),
                    "intended_content_type":
                        entry_dict.get("intended_content_type"),
                    "content_type_reason":
                        entry_dict.get("content_type_reason"),
                    "content_type_version":
                        entry_dict.get("content_type_version"),
                    "feature": entry_dict.get("feature"),
                    "feature_reason": entry_dict.get("feature_reason"),
                    "variant": entry_dict.get("variant"),
                    "price_ladder_applied":
                        entry_dict.get("price_ladder_applied"),
                    "price_ladder_payload":
                        entry_dict.get("price_ladder_payload"),
                    "daily_test_suppressed_by":
                        entry_dict.get("daily_test_suppressed_by"),
                    "content_claim_key":
                        entry_dict.get("content_claim_key"),
                    "daily_test_applied": entry_dict.get("daily_test_applied"),
                    "daily_test_reason": entry_dict.get("daily_test_reason"),
                    "daily_test_payload": entry_dict.get("daily_test_payload"),
                    "layout": entry_dict.get("layout"),
                    "layout_reason": entry_dict.get("layout_reason"),
                    "hook_variant": entry_dict.get("hook_variant"),
                    "overlay_lang": entry_dict.get("overlay_lang"),
                    "cliffhanger_assigned": entry_dict.get("cliffhanger_assigned"),
                    "cliffhanger_applied": entry_dict.get("cliffhanger_applied"),
                    "caption_prompt": entry_dict.get("caption_prompt"),
                    "caption_prompt_id": entry_dict.get("caption_prompt_id"),
                    "hashtag_set": entry_dict.get("hashtag_set"),
                    "caption_style": entry_dict.get("caption_style"),
                    "stakes_hook_applied": entry_dict.get("stakes_hook_applied"),
                    "banner_hook": caption.split("\n", 1)[0][:120],
                    "hook_signal_score": entry_dict.get("hook_signal_score"),
                })
            except Exception as e:
                # Tagging must never turn a confirmed publish into a failure;
                # the IG log context above still carries the treatment.
                log(f"clip {clip_num}: experiment ledger write failed: {e}")
        return bool(media_id)
    except Exception as e:
        log(f"clip {clip_num}: Instagram FAILED: {e}")
        note_rate_limit(summary_dict, "instagram", e)
        entry_dict["instagram_error"] = str(e)
        metadata = _error_data(e)
        if metadata:
            entry_dict["instagram_delivery_diagnostics"] = {
                key: metadata.get(key) for key in
                ("post_id", "retry_attempted", "ambiguous", "platform_status", "poll_error")
                if metadata.get(key) not in (None, "", {})
            }
        summary_dict.setdefault("instagram_errors", []).append({"clip": clip_num, "error": str(e)})
        if metadata.get("account_level"):
            # Token/permission/quota failure: every remaining clip fails identically.
            summary_dict["instagram_account_blocked"] = str(e)[:300]
        return False


def attempt_tiktok_upload(short_path, caption, clip_num, summary_dict, entry_dict, privacy):
    """Publish the same finished MP4 directly to TikTok when the Content Posting credentials exist."""
    if not TIKTOK_ENABLED:
        entry_dict["tiktok_status"] = "not_configured"
        log(f"clip {clip_num}: TikTok upload skipped (credentials not configured)")
        return False
    try:
        tt = run_tool("upload_tiktok.py", "--video", short_path, "--title", caption,
                      "--privacy", privacy, "--confirm")
        entry_dict["tiktok_publish_id"] = tt.get("publish_id")
        log(f"clip {clip_num}: TikTok -> {tt.get('publish_id')}")
        return tt.get("status") == "uploaded"
    except Exception as e:
        log(f"clip {clip_num}: TikTok FAILED: {e}")
        summary_dict.setdefault("tiktok_errors", []).append({"clip": clip_num, "error": str(e)})
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--privacy", default="public", choices=["public", "unlisted", "private"])
    # Hybrid mode (2026-07-10): YouTube bot-walls datacenter IPs, so the DOWNLOAD half
    # runs on the self-hosted laptop runner (residential IP) with --download-only, and
    # the cloud job resumes from the artifact with --source/--source-meta.
    ap.add_argument("--download-only", action="store_true",
                    help="Find + download the source, write .tmp/source_meta.json, then stop")
    ap.add_argument("--reserve-source", action="store_true",
                    help="Reserve one unused source in tracked history before processing")
    ap.add_argument("--source", default=None,
                    help="Process this pre-downloaded source file (skips find+download)")
    ap.add_argument("--source-id", default=None,
                    help="Process this exact YouTube source id, even if it has prior clips")
    ap.add_argument("--extra-clips", action="store_true",
                    help="For --source-id, select only new non-overlapping spans")
    ap.add_argument("--source-meta", default=None,
                    help="Manifest written by --download-only (source info + attempted ids)")
    ap.add_argument("--source-reservation", default=None,
                    help="Process the source selected by --reserve-source")
    ap.add_argument("--required-platforms",
                    default=os.environ.get("REQUIRED_PLATFORMS", "youtube,instagram"),
                    help="Comma-separated destinations that must publish for a zero exit.")
    args = ap.parse_args()
    # Scheduled quality-gated runs and explicit dry-run diagnostics may have no usable source on
    # a bot-limited YouTube day. That is an intentional no-post outcome. Real publishing runs
    # remain strict so an operator cannot mistake a missing source for a successful delivery.
    no_source_ok = os.environ.get("NO_SOURCE_OK") == "1"

    if args.reserve_source and (args.dry_run or args.source or args.source_id or args.source_reservation):
        raise RuntimeError("--reserve-source cannot be combined with --dry-run, --source, or --source-reservation")
    if args.source and (args.source_id or args.source_reservation):
        raise RuntimeError("--source, --source-id, and --source-reservation are mutually exclusive")
    if args.source_id and args.source_reservation:
        raise RuntimeError("--source-id and --source-reservation are mutually exclusive")
    if args.extra_clips and not (args.source_id or args.source):
        raise RuntimeError("--extra-clips requires --source-id or --source")

    required_platforms = {p.strip().lower() for p in args.required_platforms.split(",") if p.strip()}

    TMP.mkdir(parents=True, exist_ok=True)
    cfg = load_json(CONFIG, {})
    clips_per_day = int(cfg.get("clips_per_day", 6))
    duration_mode = str(cfg.get("clip_count_mode", "fixed")).strip().lower() == "duration"
    min_clips_per_run = int(cfg.get("min_clips_per_run", 2))
    if min_clips_per_run < 2:
        raise RuntimeError("config min_clips_per_run must be at least 2")
    # Fresh sources must clear the configured minimum; a continuation run (source already
    # has published windows) drops to 1 so the last clip of a plan is not stranded.
    min_required = min_clips_per_run
    if args.limit is not None:
        if args.limit < min_clips_per_run:
            raise RuntimeError(
                f"--limit {args.limit} would violate the minimum of {min_clips_per_run} clips per run"
            )
        clips_per_day = min(clips_per_day, args.limit)
    if clips_per_day < min_clips_per_run:
        raise RuntimeError(
            f"config clips_per_day ({clips_per_day}) is below the minimum of {min_clips_per_run} clips per run"
        )
    target = int(cfg.get("target_secs", 35))
    maxs = int(cfg.get("max_secs", 60))
    max_video_attempts = int(cfg.get("max_video_attempts", 5))
    # Space out publishes instead of burst-dumping every clip within minutes -- the
    # 2026-08-24 analytics review showed clips pushed back-to-back cluster at the
    # bottom of each day's reach (bulk dumps from a small account look spammy).
    stagger_secs = int(cfg.get("upload_stagger_secs", 300))
    history = load_json(HISTORY, {"clipped": []})
    requested_record = source_history_record(history, args.source_id) if args.source_id else None
    requested_windows = source_clip_windows(requested_record)
    if args.source_id and requested_record and not args.extra_clips:
        raise RuntimeError("--source-id already exists in history; add --extra-clips to avoid duplicate spans")
    if args.source_id and args.extra_clips and requested_record:
        known_target = requested_record.get("target_clip_count")
        if known_target is not None and len(requested_windows) >= int(known_target):
            summary = {"date": datetime.date.today().isoformat(), "dry_run": args.dry_run,
                       "status": "already_complete", "source_id": args.source_id,
                       "target_clip_count": int(known_target),
                       "existing_clip_count": len(requested_windows), "uploaded": [],
                       "errors": [], "warnings": []}
            print(json.dumps(summary, indent=2))
            return

    summary = {"date": datetime.date.today().isoformat(), "dry_run": args.dry_run,
               "clips_requested": clips_per_day,
               "target_clips_per_source_video": clips_per_day,
               "clip_count_mode": "duration" if duration_mode else "fixed",
               "clip_every_secs": int(cfg.get("clip_every_secs", 300)) if duration_mode else None,
               "minimum_clips_required": min_clips_per_run,
               "uploaded": [], "errors": [], "warnings": [],
               "required_platforms": sorted(required_platforms)}
    summary["delivery_budget"] = delivery_budget_guard(required_platforms, clips_per_day, cfg)
    # Duration-based runs do not know the exact source length until download metadata arrives.
    # Defer the strict guard in that mode; the post-download guard below uses the real target
    # and caps a long source to the remaining safe platform capacity.
    defer_budget_guard = duration_mode and args.limit is None
    if not args.dry_run and summary["delivery_budget"]["blocked"] and not defer_budget_guard:
        summary["status"] = "quota_guarded"
        summary["required_delivery_failures"] = sorted(summary["delivery_budget"]["blocked"])
        log("delivery budget guard stopped this run before rendering:",
            json.dumps(summary["delivery_budget"], sort_keys=True))
        print(json.dumps(summary, indent=2))
        # A full rolling quota is an intentional no-op, not a failed upload. Returning a
        # successful process status keeps scheduled Actions green while preserving the
        # structured reason in the log and summary above.
        return
    if args.dry_run and summary["delivery_budget"]["blocked"]:
        summary["delivery_budget"]["guard_bypassed"] = True
    # Crash-safe skip list: sources a prior interrupted run already picked on this machine.
    ledger_ids = load_ledger_ids()
    if ledger_ids:
        log(f"ledger: skipping {len(ledger_ids)} source(s) picked by earlier run(s)")

    # Actions reserves the source in a separate step and commits it before any expensive or
    # cancellable work starts. The reservation is then consumed here explicitly instead of
    # asking the finder again (which would see the reservation as already used).
    reserved_src = None
    reserved_attempts = []
    if args.source_reservation:
        reservation = load_json(args.source_reservation, {})
        if isinstance(reservation, dict) and reservation.get("skipped"):
            # The reserving step found the rolling delivery budget already full and
            # deliberately left the source alone -- a clean no-op, exactly like the guard
            # below stops a run that would have posted nothing.
            print(json.dumps({
                "date": datetime.date.today().isoformat(),
                "dry_run": args.dry_run,
                "status": "quota_guarded",
                "detail": "Delivery budget was already full before processing; "
                          "no source was reserved and nothing was published.",
                "delivery_budget": reservation.get("delivery_budget") or {},
                "attempted_sources": list(reservation.get("attempted") or []),
                "errors": [], "warnings": [],
            }, indent=2))
            return
        reserved_src = reservation.get("src") if isinstance(reservation, dict) else None
        reserved_attempts = list(reservation.get("attempted") or []) if isinstance(reservation, dict) else []
        if not isinstance(reserved_src, dict) or not reserved_src.get("video_id") or not reserved_src.get("url"):
            if no_source_ok:
                payload = {"status": "no_source",
                           "detail": "No source reservation was created; no video was published.",
                           "quality_floor": "1080p", "attempted_sources": reserved_attempts}
                note_no_source(payload["detail"], args.dry_run)
                print(json.dumps(payload, indent=2))
                return
            raise RuntimeError(f"invalid or missing source reservation: {args.source_reservation}")
        if reserved_src["video_id"] not in reserved_attempts:
            reserved_attempts.append(reserved_src["video_id"])

    if args.source_id:
        reserved_src = {
            "video_id": args.source_id,
            "url": f"https://www.youtube.com/watch?v={args.source_id}",
            "title": (requested_record or {}).get("source_title", ""),
            "channel": (requested_record or {}).get("channel", "MrBeast"),
            "reason": "explicit source id",
        }
        reserved_attempts = [args.source_id]

    if args.reserve_source:
        # Never burn a permanent reservation for a run that cannot publish: delivery_budget_guard
        # counts the rolling 24h platform posts, and a blocked budget is a clean no-op. Before
        # 2026-10-21 the reservation happened first, so every run after the account hit its cap
        # silently consumed one source (clipped_history.json is never rewritten) and posted nothing.
        early_budget = delivery_budget_guard(required_platforms, clips_per_day, cfg)
        # Duration mode caps the real target to remaining capacity after the
        # source length is known (see defer_budget_guard above), so reserving
        # only needs enough room for a minimum run -- requiring the full
        # clips_per_day here would skip days that could still post, e.g.
        # 3 recent posts + capacity 3 against a requested 6.
        if duration_mode and args.limit is None and early_budget.get("blocked"):
            capacity = delivery_capacity(required_platforms, cfg)
            early_budget["capacity"] = capacity
            if capacity >= min_clips_per_run:
                early_budget["blocked"] = {}
                early_budget["capped_to_capacity"] = True
        if early_budget.get("blocked"):
            payload = {"status": "quota_guarded",
                       "detail": "Delivery budget already full; no source was reserved.",
                       "delivery_budget": early_budget, "attempted_sources": reserved_attempts}
            _atomic_write_json(TMP / "source_reservation.json", {
                "src": None, "skipped": "delivery_budget",
                "delivery_budget": early_budget, "attempted": reserved_attempts,
                "skipped_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            })
            print(json.dumps(payload, indent=2))
            return
        exclude = ",".join(sorted(ledger_ids))
        try:
            reserved_src = run_tool("find_source_video.py", "--exclude", exclude)
        except Exception as e:
            log("no source video to reserve:", e)
            payload = {"status": "no_source", "detail": str(e),
                       "quality_floor": "1080p", "attempted_sources": reserved_attempts}
            note_no_source(payload["detail"], args.dry_run)
            print(json.dumps(payload, indent=2))
            if no_source_ok:
                return
            sys.exit(1)
        reserved_attempts = [reserved_src["video_id"]]
        mark_ledger(reserved_src["video_id"])
        # This write is the payload committed by the workflow's reservation step. If the
        # later render/upload job is cancelled, the source is still permanently skipped.
        record_attempts(reserved_attempts, dry_run=False)
        reservation_path = TMP / "source_reservation.json"
        _atomic_write_json(reservation_path, {
            "src": reserved_src,
            "attempted": reserved_attempts,
            "reserved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        print(json.dumps({"status": "reserved", "video_id": reserved_src["video_id"],
                          "title": reserved_src.get("title"),
                          "reservation": str(reservation_path)}, indent=2))
        return

    video_attempts, attempted_videos = 0, list(reserved_attempts)
    clips = []
    src_path = ""
    src_title = ""
    src = {}
    active_source_record = requested_record
    active_existing_windows = list(requested_windows)
    source_duration = None
    existing_windows_path = None

    if args.source:
        # Hybrid cloud half: the laptop job already downloaded the source on a
        # residential IP -- resume from transcription. No retry loop here: if this
        # source can't be processed, the attempt is recorded below and the run ends.
        manifest = load_json(args.source_meta, {}) if args.source_meta else {}
        src = manifest.get("src") or {}
        attempted_videos = list(manifest.get("attempted") or [])
        if src.get("video_id") and src["video_id"] not in attempted_videos:
            attempted_videos.append(src["video_id"])
        clipped_history = load_json(HISTORY, {"clipped": []})
        clipped_records = clipped_history.get("clipped", []) if isinstance(clipped_history, dict) else []
        clipped_ids = {
            record.get("source_id") if isinstance(record, dict) else record
            for record in clipped_records or []
        }
        if src.get("video_id") in clipped_ids and not args.extra_clips:
            raise RuntimeError(
                f"refusing to process already-clipped source {src['video_id']} without --extra-clips"
            )
        src_path = args.source
        src_title = src.get("title") or "Video"
        source_duration = manifest.get("source_duration") or manifest.get("duration")
        active_source_record = source_history_record(history, src.get("video_id"))
        active_existing_windows = source_clip_windows(active_source_record)
        existing_windows_path = None
        if active_existing_windows:
            existing_windows_path = TMP / "existing_clip_windows.json"
            _atomic_write_json(existing_windows_path, {"windows": active_existing_windows})
        min_required = min_clips_required(
            min_clips_per_run, bool(active_existing_windows) or bool(args.extra_clips))
        try:
            ensure_sfx()
            run_tool("transcribe_video.py", "--in", src_path)
            selection_args = ["--count", clips_per_day, "--target-secs", target, "--max-secs", maxs]
            if duration_mode and source_duration:
                target_total = duration_target_count(source_duration, cfg)
                continuing = bool(active_existing_windows) or bool(args.extra_clips)
                desired_count = max(0, target_total - len(active_existing_windows)) if continuing else target_total
                if args.limit is not None:
                    desired_count = min(desired_count, args.limit)
                summary.update({"source_duration_secs": source_duration,
                                "duration_target_clips": target_total,
                                "existing_clip_count": len(active_existing_windows),
                                "remaining_target_clips": desired_count})
                if desired_count <= 0:
                    summary.update({"status": "already_complete", "source_id": src.get("video_id"),
                                    "uploaded": [], "errors": [], "warnings": []})
                    print(json.dumps(summary, indent=2))
                    return
                if not args.dry_run:
                    capacity = delivery_capacity(required_platforms, cfg)
                    if capacity < min_clips_per_run:
                        raise RuntimeError("duration-based source has fewer than the minimum safe platform slots")
                    clips_per_day = min(desired_count, capacity)
                else:
                    clips_per_day = desired_count
                summary["clips_requested"] = clips_per_day
                summary["target_clips_per_source_video"] = target_total
                selection_args[1] = clips_per_day
            selection_args += ["--candidate-count", _visual_candidate_count(clips_per_day)]
            if existing_windows_path:
                selection_args += ["--exclude-windows", existing_windows_path]
            sel = run_tool("select_clips.py", *selection_args)
            clips = sel.get("clips", [])
            clips, visual_result = rank_visual_clips(src_path, clips_per_day, clips)
            summary["visual_ranker"] = {
                "provider": visual_result.get("provider"),
                "fallback": bool(visual_result.get("visual_fallback")),
                "candidate_count": visual_result.get("candidate_count", len(clips)),
            }
            if len(clips) < min_required:
                raise RuntimeError(
                    f"clip selector returned {len(clips)} clip(s); need at least {min_required}"
                )
        except Exception as e:
            log(f"pre-downloaded source {src.get('video_id')} failed:", e)

    while not args.source and video_attempts < max_video_attempts:
        video_attempts += 1
        try:
            if reserved_src is not None:
                # The source was already reserved and pushed by the workflow preflight.
                src = reserved_src
                reserved_src = None
            else:
                # Tell the finder which sources to skip: ones we already tried this run PLUS
                # the crash-safe ledger (sources an earlier interrupted run already picked),
                # so it advances to the next video/channel instead of handing back a repeat.
                exclude = ",".join(attempted_videos + sorted(ledger_ids - set(attempted_videos)))
                src = run_tool("find_source_video.py", "--exclude", exclude)
        except Exception as e:
            log("no source video to clip today:", e)
            record_attempts(attempted_videos, args.dry_run)
            note_no_source(str(e), args.dry_run)
            print(json.dumps({"status": "no_source", "detail": str(e),
                              "quality_floor": "1080p",
                              "attempted_sources": attempted_videos}, indent=2))
            return

        if src["video_id"] not in attempted_videos:
            attempted_videos.append(src["video_id"])
        # Flush to the crash-safe ledger NOW, before any download/render/upload. If the
        # local runner dies at any point below, this source is already recorded on disk and
        # the next run skips it -> no repeated video/clips. Dry runs are tests, so skip.
        if not args.dry_run:
            mark_ledger(src["video_id"])

        try:
            src_path = str(TMP / "source.mp4")
            # Preserve the highest useful source detail before the 1080x1920 crop. MrBeast's
            # wide challenge videos often expose a 1440p/2160p ladder; silently capping at 1080p
            # makes the vertical crop visibly soft.
            dl = run_tool("download_video.py", "--url", src["url"], "--out", src_path,
                          "--max-height", "2160", "--min-height", "1080")
            src_path = dl.get("path", src_path)
            log(f"downloaded source at {dl.get('width')}x{dl.get('height')}")  # visible res check
            src_title = src.get("title") or "Video"
            source_duration = dl.get("duration")
            active_source_record = source_history_record(history, src.get("video_id"))
            active_existing_windows = source_clip_windows(active_source_record)
            min_required = min_clips_required(
                min_clips_per_run, bool(active_existing_windows) or bool(args.extra_clips))
            existing_windows_path = None
            if active_existing_windows:
                existing_windows_path = TMP / "existing_clip_windows.json"
                _atomic_write_json(existing_windows_path, {"windows": active_existing_windows})

            if duration_mode:
                target_total = duration_target_count(source_duration, cfg)
                continuing = bool(active_existing_windows) or bool(args.extra_clips)
                desired_count = max(0, target_total - len(active_existing_windows)) if continuing else target_total
                if args.limit is not None:
                    desired_count = min(desired_count, args.limit)
                summary.update({"source_duration_secs": source_duration,
                                "duration_target_clips": target_total,
                                "existing_clip_count": len(active_existing_windows),
                                "remaining_target_clips": desired_count})
                if desired_count <= 0:
                    summary.update({"status": "already_complete", "source_id": src.get("video_id"),
                                    "uploaded": [], "errors": [], "warnings": []})
                    print(json.dumps(summary, indent=2))
                    return
                if not args.dry_run:
                    capacity = delivery_capacity(required_platforms, cfg)
                    summary["delivery_budget"]["duration_target"] = target_total
                    summary["delivery_budget"]["existing_clip_count"] = len(active_existing_windows)
                    summary["delivery_budget"]["available_capacity"] = capacity
                    if capacity < min_clips_per_run:
                        summary["status"] = "quota_guarded"
                        summary["required_delivery_failures"] = sorted(required_platforms)
                        log("duration-based run stopped by provider budget/cooldown:",
                            json.dumps(summary["delivery_budget"], sort_keys=True))
                        print(json.dumps(summary, indent=2))
                        return
                    clips_per_day = min(desired_count, capacity)
                    summary["delivery_budget"]["capped_by_platform_budget"] = clips_per_day < desired_count
                else:
                    clips_per_day = desired_count
                summary["clips_requested"] = clips_per_day
                summary["target_clips_per_source_video"] = target_total
            selection_args = ["--count", clips_per_day, "--target-secs", target, "--max-secs", maxs]
            selection_args += ["--candidate-count", _visual_candidate_count(clips_per_day)]
            if existing_windows_path:
                selection_args += ["--exclude-windows", existing_windows_path]
            if args.download_only:
                # Hybrid laptop half: hand the source + everything the cloud job needs
                # to resume (src info, this run's failed picks) to the artifact and stop.
                manifest = {"src": src, "path": os.path.basename(src_path),
                            "width": dl.get("width"), "height": dl.get("height"),
                            "attempted": attempted_videos}
                with open(TMP / "source_meta.json", "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                record_attempts(attempted_videos, args.dry_run)
                print(json.dumps({"status": "downloaded", "video_id": src["video_id"],
                                  "title": src_title, "path": src_path,
                                  "width": dl.get("width"), "height": dl.get("height"),
                                  "attempts": video_attempts}, indent=2))
                return
            ensure_sfx()
            run_tool("transcribe_video.py", "--in", src_path)
            sel = run_tool("select_clips.py", *selection_args)
            clips = sel.get("clips", [])
            clips, visual_result = rank_visual_clips(src_path, clips_per_day, clips)
            summary["visual_ranker"] = {
                "provider": visual_result.get("provider"),
                "fallback": bool(visual_result.get("visual_fallback")),
                "candidate_count": visual_result.get("candidate_count", len(clips)),
            }
            if len(clips) < min_required:
                raise RuntimeError(
                    f"clip selector returned {len(clips)} clip(s); need at least {min_required}"
                )
            break
        except Exception as e:
            log(f"source {src.get('video_id')} failed (attempt {video_attempts}/{max_video_attempts}):", e)
            if args.source_id:
                break
            continue

    if not clips:
        detail = ("No source produced the required high-resolution clips; no video was published."
                  if attempted_videos else "No source was available; no video was published.")
        log(detail)
        record_attempts(attempted_videos, args.dry_run)
        note_no_source(detail, args.dry_run)
        summary.update({"status": "no_source", "detail": detail,
                        "quality_floor": "1080p", "attempted_sources": attempted_videos})
        print(json.dumps(summary, indent=2))
        if no_source_ok:
            return
        sys.exit(1)
    summary["clips_selected"] = len(clips)
    reset_no_source_streak()
    if len(clips) < clips_per_day:
        log(f"clip selector returned {len(clips)} of target {clips_per_day}; "
            f"continuing only because the minimum is {min_required}")

    uploaded_ids = []
    daily_slot = 0  # daily-test slot = publish order among gate-passing clips
    for idx, clip in enumerate(clips, start=1):
        n = f"{idx:02d}"
        hook = clip.get("suggested_title") or clip.get("hook") or "Clip"
        flag = UNSAFE_TITLE_RE.search(hook)
        if flag:
            log(f"clip {n} SKIPPED by title safety screen ({flag.group(0).lower()})")
            summary["warnings"].append({"clip": n, "stage": "safety",
                                        "error": f"title flags safety screen ({flag.group(0).lower()})"})
            continue
        # Title QA, again, at the last gate before the render: the selector's screen and this
        # one are independent so a stale .tmp/clips.json (or a future selector path) can never
        # ship a fragment. `suggested_title` is the post title AND the burned hook card.
        title_problem = select_clips.title_quality_problem(hook)
        if title_problem:
            rebuilt = select_clips.title_from_transcript(clip_transcript_snippet(clip, 1200))
            if not select_clips.title_quality_problem(rebuilt):
                log(f"clip {n} title rewritten ({title_problem}) -> {rebuilt!r}")
                summary["warnings"].append({"clip": n, "stage": "title_qa",
                                            "error": title_problem, "title": rebuilt})
                hook = rebuilt
            else:
                log(f"clip {n} SKIPPED: unusable title ({title_problem})")
                summary["warnings"].append({"clip": n, "stage": "title_qa",
                                            "error": f"unusable title: {title_problem}"})
                continue
        # Deterministic growth variants (2026-12-27, tools/clip_variants.py):
        # 1-in-3 cliffhanger cut, small Arabic-overlay cohort, stakes-number
        # hook prefix. Same clip -> same cohort on every re-run; logged below.
        variant = clip_variants.clip_variant(src.get("video_id"), clip.get("start"))
        evidence = clip_transcript_snippet(clip, 1200)
        # Daily feature test (2026-12-28 batch, tools/daily_tests.py): one
        # mechanic per Cairo day vs same-day champion control (T C T C T C).
        # Dec-27 co-treatments below run identically on both arms.
        treatment = daily_tests.resolve_assignment(
            daily_slot, src.get("video_id"), clip.get("start"))
        # Genre stays BEAST_MOMENT as-is (owner rule 2026-12-30: only new
        # features daily, no genre rotation). PRICE_LADDER is an additive
        # feature on eligible Beast clips (real price evidence only).
        resolved_type = content_types.resolve_content_type(
            daily_slot, hook=hook, evidence=evidence, source_title=src_title)
        seg_claim_key = content_types.claim_key(
            src.get("video_id"), clip.get("start"), clip.get("end"),
            resolved_type["content_type"])
        # Anti-duplicate claim BEFORE creating anything for this clip
        # (source already reserved before download by --reserve-source).
        # Duplicate -> skip, slot NOT burned.
        if not claim_content_segment(seg_claim_key, {
                "source_id": src.get("video_id"),
                "source_start": clip.get("start"),
                "source_end": clip.get("end"),
                "content_type": resolved_type["content_type"],
                "feature": resolved_type.get("feature"),
                "slot_index": daily_slot},
                persist=not args.dry_run):
            log(f"clip {n} SKIPPED: segment already claimed "
                f"(key {seg_claim_key})")
            summary["warnings"].append(
                {"clip": n, "stage": "content_claim",
                 "error": "duplicate_segment_claim",
                 "claim_key": seg_claim_key})
            continue
        daily_slot += 1
        render_end = clip["end"]
        if variant["cliffhanger_cut"]:
            transcript = load_json(TMP / "transcript.json", {})
            words = transcript.get("words") if isinstance(transcript, dict) else []
            trimmed = clip_variants.cliffhanger_end(clip["start"], clip["end"], words)
            if trimmed:
                render_end = trimmed
                log(f"clip {n}: cliffhanger cohort -> end {clip['end']}s cut to {render_end}s "
                    "(payoff withheld)")
        variant["cliffhanger_applied"] = render_end != clip["end"]
        plan = daily_tests.build_plan(
            treatment, hook=hook, evidence=evidence, source_title=src_title,
            duration=max(0.0, float(render_end) - float(clip["start"])))
        # PRICE_LADDER feature cards take precedence over a daily-test card
        # (same ASS band; stacking would collide). Daily-test arm/variant
        # still tagged, daily_test_suppressed_by="price_ladder" when this
        # fires, so the daily-test read can exclude suppressed posts.
        price_plan = content_types.build_price_ladder_plan(
            resolved_type, hook=hook, evidence=evidence,
            source_title=src_title,
            duration=max(0.0, float(render_end) - float(clip["start"])))
        effective_plan = price_plan if price_plan.get("applied") else plan
        daily_test_suppressed_by = (
            "price_ladder" if price_plan.get("applied")
            and plan.get("applied") else None)
        stakes_hook_applied = False
        if effective_plan.get("mask_stakes") and effective_plan.get(
                "overlay_hook_override"):
            # Guess mechanic: masked hook, no stakes prefix (would spoil).
            hook = effective_plan["overlay_hook_override"]
        else:
            staked = clip_variants.stakes_hook(hook, evidence, src_title)
            if select_clips.title_quality_problem(staked):
                staked = clip.get("suggested_title") or clip.get("hook") or staked
            stakes_hook_applied = staked != hook
            hook = staked
        overlay_hook = hook
        if variant["overlay_lang"] == "ar" and not effective_plan.get("mask_stakes"):
            # Arabic banner carries the stakes number, so it is suppressed
            # only for guess_amount (spoil guard); tagged via overlay_lang.
            overlay_hook = clip_variants.arabic_hook(hook, evidence, src_title)
        log(f"clip {n}: variant overlay={variant['overlay_lang']} "
            f"cliffhanger={variant['cliffhanger_applied']} hook={hook!r}")
        log(f"clip {n}: daily_test {treatment.get('variant')} "
            f"arm={treatment.get('arm')} slot={treatment.get('slot_index')} "
            f"applied={plan.get('applied')} reason={plan.get('reason')} "
            f"kill={treatment.get('kill_switch')}")
        summary.setdefault("daily_tests", []).append(
            {**treatment, "clip": n, "applied": plan.get("applied"),
             "reason": plan.get("reason")})
        log(f"clip {n}: content_type {resolved_type['content_type']} "
            f"feature={resolved_type.get('feature')} "
            f"reason={resolved_type.get('feature_reason')} "
            f"price_ladder_applied={price_plan.get('applied')}")
        summary.setdefault("content_types", []).append(
            {**resolved_type, "clip": n,
             "variant": content_types.variant_tag(
                 resolved_type["content_type"],
                 treatment.get("feature_id"),
                 price_ladder_applied=bool(price_plan.get("applied"))),
             "price_ladder_applied": bool(price_plan.get("applied")),
             "claim_key": seg_claim_key})
        short = str(TMP / f"short_{n}.mp4")

        # Weekly style experiment (2026-07-12): the FIRST clip of whichever daily run
        # happens first in a new ISO week TRIES that week's rotated caption style; the
        # slot is only actually claimed (see attempt_instagram_upload below) once that
        # clip's Instagram post succeeds, so a failed upload doesn't burn the week's
        # only experiment. Every other clip stays on the normal default, which since
        # 2026-10-21 is the competitor format (config/caption_styles.json default_style,
        # overridable with CLIP_CAPTION_STYLE). See tools/pick_weekly_style.py.
        clip_style, is_experiment = build_captions.default_style_name(), False
        # Daily tests own the experiment slot on calendar days: the legacy
        # 1-post/week style experiment would collide/confound the read.
        daily_test_day = bool(treatment.get("feature_id")
                              and not treatment.get("kill_switch"))
        if idx == 1 and not args.dry_run and not daily_test_day:
            try:
                weekly = run_tool("pick_weekly_style.py")  # peek only, don't claim yet
                if weekly.get("style") and not weekly.get("used"):
                    clip_style, is_experiment = weekly["style"], True
                    log(f"clip {n}: trying weekly style experiment -> {clip_style}")
            except Exception as e:
                log(f"pick_weekly_style failed (keeping the default {clip_style}):", e)
        # Record the resolved style per clip so run_summary.json (and the Actions log)
        # prove which caption format a run actually rendered -- the ship check for the
        # competitor-format rollout reads this field.
        summary.setdefault("caption_styles", []).append(
            {"clip": n, "style": clip_style, "experiment": is_experiment})
        log(f"clip {n}: caption style -> {clip_style}"
            + (" (weekly experiment)" if is_experiment else ""))

        # 1. Process the video (if this fails, skip to next clip)
        render_meta = {}
        try:
            reframed = str(TMP/f"reframed_{n}.mp4")
            cues = str(TMP/f"cues_{n}.json")
            caps = str(TMP/f"caps_{n}.ass")

            layout, layout_reason = "crop", "tracked_crop"
            reframe_args = ["reframe_crop.py", "--in", src_path, "--start", clip["start"],
                            "--end", render_end, "--out", reframed]
            # Transcript-backed physical events (leaving, elimination, grabbing, alarms,
            # rescues, etc.) need the action in frame. The default active-speaker tracker can
            # otherwise follow a nearby reaction face at the exact moment of the payoff.
            if clip.get("focus_mode") == "action":
                layout, layout_reason = "crop", "action_mode"
                reframe_args += ["--mode", "action"]
                if clip.get("action_anchor") is not None:
                    reframe_args += ["--action-anchor", clip["action_anchor"]]
                if clip.get("subject_x") is not None:
                    reframe_args += ["--subject-x", clip["subject_x"]]
            elif clip.get("focus_mode") == "wide":
                # Hybrid layout (2026-12-25): wide scenes get designed bands
                # (whole scene, text space above/below) + bands caption preset.
                # Tracked crop stays default for every non-wide clip.
                reframe_args += ["--mode", "bands"]
                clip_style = "bands"
                layout, layout_reason = "bands", "wide_flag"
                if summary.get("caption_styles"):
                    summary["caption_styles"][-1]["style"] = "bands"
                    summary["caption_styles"][-1]["layout"] = "bands"
            if clip_style == "bands" and clip.get("focus_mode") != "wide":
                # Weekly style-experiment A/B: the one experiment clip that week
                # renders in bands layout so it can be judged vs tracked crop.
                if "--mode" not in reframe_args:
                    reframe_args += ["--mode", "bands"]
                    layout, layout_reason = "bands", "weekly_style"
                else:  # action clip: bands captions would misplace on tracked crop
                    clip_style = build_captions.default_style_name()
            run_tool(*reframe_args)
            run_tool("plan_effects.py", "--start", clip["start"], "--end", render_end, "--emphasis", ",".join(clip.get("emphasis_words", [])), "--out", cues)
            caption_args = ["build_captions.py", "--start", clip["start"], "--end", render_end,
                            "--style", clip_style, "--hook", overlay_hook, "--out", caps]
            if variant["overlay_lang"] == "ar" and not effective_plan.get("mask_stakes"):
                # Anton has no Arabic glyphs; libass needs a real Arabic face.
                caption_args += ["--hook-font",
                                 os.environ.get("CLIP_ARABIC_FONT", "Noto Sans Arabic")]
            if effective_plan.get("applied") and effective_plan.get("cards"):
                caption_args += ["--card-json",
                                 json.dumps(effective_plan["cards"])]
            run_tool(*caption_args)
            render_meta = run_tool(
                "render_clip.py", "--in", reframed, "--captions", caps, "--cues", cues,
                "--out", short, "--max-secs", maxs, "--music", "auto", "--adaptive-music",
            )
            # Instagram rejected recent uploads with a codec/container processing error even
            # though render_clip completed. Re-encode the exact upload artifact in place and
            # refuse delivery unless the strict H.264/AAC/faststart contract passes.
            media = run_tool("prepare_upload_media.py", "--input", short, "--output", short)
        except Exception as e:
            log(f"clip {n} RENDER FAILED:", e)
            summary["errors"].append({"clip": n, "stage": "render", "error": str(e)})
            continue
            
        try:
            # --snippet is the TRANSCRIPT, not a second copy of the hook: the prompt feeds
            # both fields to the model, so passing the hook twice (2026-10-12) starved it
            # of real speech and produced generic tags. Hook is still --hook below.
            snippet = clip_transcript_snippet(clip) or hook
            tags = run_tool("generate_hashtags.py", "--title", src_title, "--hook", hook, "--snippet", snippet)
        except Exception as e:
            # Hashtag generation is deliberately best-effort. The provider chain can spend
            # its full timeout budget when free LLM routes are degraded; the rendered MP4 is
            # still valid and should continue through the configured delivery paths.
            log(f"clip {n} HASHTAG GENERATION FAILED (using fallback tags):", e)
            summary["warnings"].append({"clip": n, "stage": "hashtags",
                                         "error": str(e), "fallback": "base"})
            tags = {"hashtags": FALLBACK_HASHTAGS, "provider": None,
                    "note": "LLM hashtags unavailable; used base tags."}
        entry = {"clip": n, "source_start": clip["start"], "source_end": clip["end"]}
        entry["media_contract"] = media.get("contract") if isinstance(media, dict) else None
        entry["duration_sec"] = clip.get("duration")
        entry["hook_signal_score"] = clip.get("hook_signal_score")
        entry["focus_mode"] = clip.get("focus_mode")
        entry["hook_variant"] = hook_variant(clip, hook)
        # Variant read-back: which cohort this post belongs to (A/B metric join).
        entry["overlay_lang"] = variant["overlay_lang"]
        entry["cliffhanger_cut"] = variant["cliffhanger_applied"]
        entry["cliffhanger_assigned"] = variant.get("cliffhanger_assigned")
        entry["cliffhanger_applied"] = variant["cliffhanger_applied"]
        entry["cliffhanger_bucket"] = variant.get("cliffhanger_bucket")
        entry["arabic_bucket"] = variant.get("arabic_bucket")
        entry["render_end"] = render_end
        entry["layout"] = layout
        entry["layout_reason"] = layout_reason
        entry["caption_style"] = clip_style
        entry["source_id"] = src.get("video_id")
        entry["source_title"] = src_title
        entry["source_segment_hash"] = daily_tests.source_segment_hash(
            src.get("video_id"), clip["start"], clip["end"])
        entry["stakes_hook_applied"] = stakes_hook_applied
        entry["daily_test"] = treatment
        entry["daily_test_applied"] = bool(
            plan.get("applied") and not daily_test_suppressed_by)
        entry["daily_test_reason"] = plan.get("reason")
        entry["daily_test_payload"] = plan.get("payload") or {}
        entry["daily_test_suppressed_by"] = daily_test_suppressed_by
        # Content tagging joined to the post by media_id in
        # attempt_instagram_upload. layout/layout_reason set above;
        # variant = content_type x applied feature.
        entry["content_type"] = resolved_type["content_type"]
        entry["intended_content_type"] = \
            resolved_type["intended_content_type"]
        entry["content_type_reason"] = resolved_type["content_type_reason"]
        entry["content_type_version"] = \
            resolved_type["content_type_version"]
        entry["feature"] = resolved_type.get("feature")
        entry["feature_reason"] = resolved_type.get("feature_reason")
        entry["variant"] = content_types.variant_tag(
            resolved_type["content_type"], treatment.get("feature_id"),
            price_ladder_applied=bool(price_plan.get("applied")))
        entry["price_ladder_applied"] = bool(price_plan.get("applied"))
        entry["price_ladder_payload"] = price_plan.get("payload") or {}
        entry["content_claim_key"] = seg_claim_key
        entry["audio"] = {
            key: render_meta.get(key)
            for key in ("music", "music_mode", "source_mean_volume_db", "music_volume", "effects")
            if isinstance(render_meta, dict) and key in render_meta
        }
        if tags.get("provider") is None:
            entry["hashtags_fallback"] = True

        # Caption (2026-12-27): hook + arguable question prompt + exactly 3 niche
        # hashtags. The old "#Shorts" title suffix, 5-tag block and "IB: <creator>"
        # line made every post read as one template (duplicate-content risk, zero
        # comments). Source credit stays in the YouTube description only.
        tag_list = tags.get("hashtags", [])
        yt_title = hook[:100]
        niche = clip_variants.niche_hashtags(tag_list, hook, snippet)
        hashtag_line = " ".join(f"#{t}" for t in niche)
        src_channel = (src.get("channel") or "MrBeast").strip() or "MrBeast"
        src_url = (src.get("url") or "").strip()
        credit_block = f"Credit: {src_channel}"
        if src_url:
            credit_block += f"\nSource: {src_url}"
        description = f"{hook}\n\n{hashtag_line}\n\n{credit_block}"

        # 2. Instagram FIRST: direct Buffer file upload needs no public hosting,
        # so a hung/failing YouTube host leg can never delay or block IG delivery
        # (run #366 hung 1h53m in host_public.py before IG was even attempted).
        if not clip_variants.caption_v2_enabled():
            entry["caption_prompt"] = None
            entry["caption_prompt_id"] = "caption_v2_killed"
        elif effective_plan.get("applied") and effective_plan.get(
                "caption_prompt"):
            entry["caption_prompt"] = effective_plan["caption_prompt"]
            entry["caption_prompt_id"] = effective_plan.get(
                "caption_prompt_id")
        else:
            entry["caption_prompt"] = clip_variants.question_prompt(
                src.get("video_id"), clip.get("start"),
                variant["overlay_lang"], hook, snippet)
            entry["caption_prompt_id"] = "question_prompt"
        entry["hashtag_set"] = niche
        caption = clip_variants.build_caption(
            hook, tag_list, src.get("video_id"), clip.get("start"),
            overlay_lang=variant["overlay_lang"], evidence=snippet,
            prompt_override=effective_plan.get("caption_prompt")
            if effective_plan.get("applied") else None)
        ig_ok = False
        if args.dry_run:
            pass  # preview only; recorded below after the YouTube preview leg
        elif "instagram" in summary.get("rate_limited_platforms", {}):
            entry["instagram_error"] = "skipped after Zernio account rate limit"
        else:
            ig_ok = attempt_instagram_upload(short, caption, n, summary, entry,
                                              public_url=None,
                                              style=clip_style, experiment=is_experiment)
        entry["instagram_uploaded"] = ig_ok

        # 3. YouTube second, best-effort: needs a PUBLIC url via host_public.py.
        # Circuit breakers: suspended channel, or one host failure this run, skips
        # hosting for remaining clips instead of re-burning the host budget per clip.
        yt_ok = False
        public_url = None
        if "youtube" in summary.get("rate_limited_platforms", {}):
            entry["youtube_error"] = "skipped after Zernio account rate limit"
        elif summary.get("youtube_unavailable") or os.environ.get("YOUTUBE_UNAVAILABLE") == "1":
            entry["youtube_error"] = "skipped: YouTube account suspended/unavailable"
        elif summary.get("host_public_failed"):
            entry["youtube_error"] = "skipped: public hosting already failed this run"
        else:
            try:
                host = run_tool("host_public.py", "--video", short)
                public_url = host.get("url")
                if not public_url:
                    raise RuntimeError("host_public.py returned no url")
                up_args = ["upload_youtube.py", "--video-url", public_url, "--title", yt_title,
                           "--description", description,
                           "--privacy", args.privacy]
                if not args.dry_run:
                    up_args.append("--confirm")
                up = run_tool(*up_args)
                if not args.dry_run:
                    yt_id = up.get("post_id")
                    uploaded_ids.append(yt_id)
                    entry["video_id"] = yt_id
                    yt_ok = bool(yt_id)
            except Exception as e:
                log(f"clip {n} YOUTUBE FAILED:", e)
                note_rate_limit(summary, "youtube", e)
                entry["youtube_error"] = str(e)
                if "host_public" in str(e):
                    summary["host_public_failed"] = str(e)[:300]
                    _gh_warning("Public hosting failed -- skipping YouTube hosting for "
                                "remaining clips this run (Instagram already delivered).")
                if platform_account_suspended(e):
                    summary["youtube_unavailable"] = {
                        "reason": "authenticatedUserAccountSuspended",
                        "detail": "YouTube reports the connected channel as suspended; "
                                  "Instagram delivery continues.",
                    }
                    _gh_warning("YouTube account suspended -- skipping YouTube for the "
                                "remaining clips this run (Instagram still publishes).")
        entry["youtube_uploaded"] = yt_ok

        if args.dry_run:
            summary["uploaded"].append({"clip": n, "preview": True})
            continue

        tiktok_ok = attempt_tiktok_upload(short, caption, n, summary, entry,
                                           os.environ.get("TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE"))
        entry["tiktok_uploaded"] = tiktok_ok

        summary["uploaded"].append(entry)

        # 4. This clip is finally used (uploaded/hosted) -> delete its intermediates so .tmp/
        # doesn't accumulate across runs (2026-07-09, Moemen's request). Dry runs keep them for
        # inspection. The shared source.mp4 is removed once, after the whole clip loop.
        if not args.dry_run and not KEEP_RENDERED_CLIPS:
            purge_files(short, reframed, caps, cues)

        # Stagger publishes: sleep before the NEXT clip so posts don't land minutes
        # apart. Skipped after the final clip and in dry runs.
        if not args.dry_run and idx < len(clips) and stagger_secs > 0:
            log(f"stagger: sleeping {stagger_secs}s before publishing the next clip")
            time.sleep(stagger_secs)

    successful_entries = [e for e in summary["uploaded"]
                          if e.get("video_id") or e.get("instagram_media_id") or e.get("tiktok_publish_id")]
    summary["clips_with_any_upload"] = len(successful_entries)
    if not args.dry_run and successful_entries:
        hist = load_json(HISTORY, {"clipped": []})
        if isinstance(hist, list):
            hist = {"clipped": hist}
        source_id = src.get("video_id", "unknown")
        record = source_history_record(hist, source_id)
        if record is None:
            record = {"source_id": source_id, "clip_video_ids": [],
                      "youtube_post_ids": [], "instagram_post_ids": [],
                      "tiktok_post_ids": [], "platform_post_ids": [], "clip_windows": []}
            hist.setdefault("clipped", []).append(record)

        def extend_unique(field, values):
            current = list(record.get(field) or [])
            for value in values:
                if value and value not in current:
                    current.append(value)
            record[field] = current

        extend_unique("clip_video_ids", [e.get("video_id") for e in successful_entries])
        extend_unique("youtube_post_ids", [e.get("video_id") for e in successful_entries])
        extend_unique("instagram_post_ids", [e.get("instagram_media_id") for e in successful_entries])
        extend_unique("tiktok_post_ids", [e.get("tiktok_publish_id") for e in successful_entries])
        # Preserve the original combined field for older reporting scripts.
        extend_unique("platform_post_ids", [x for e in successful_entries
                                             for x in (e.get("instagram_media_id"),
                                                       e.get("tiktok_publish_id")) if x])

        known_windows = source_clip_windows(record)
        for entry in successful_entries:
            try:
                start, end = float(entry["source_start"]), float(entry["source_end"])
            except (KeyError, TypeError, ValueError):
                continue
            if not any(abs(w["start"] - start) < 0.01 and abs(w["end"] - end) < 0.01
                       for w in known_windows):
                known_windows.append({"start": start, "end": end,
                                      "video_id": entry.get("video_id")})

        # Per-post publish times for the rolling-24h guard: set once, never
        # overwritten by a later continuation run (see load_ig_post_times).
        per_post_times = dict(record.get("platform_posted_at") or {})
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for entry in successful_entries:
            for post_id in (entry.get("video_id"),
                            entry.get("instagram_media_id"),
                            entry.get("tiktok_publish_id")):
                if post_id:
                    per_post_times.setdefault(str(post_id), stamp)
        record["platform_posted_at"] = per_post_times
        record.update({
            "source_title": src_title,
            "channel": src.get("channel") or record.get("channel") or "MrBeast",
            "date": summary["date"],
            "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "clip_windows": known_windows,
        })
        if source_duration:
            record["source_duration"] = source_duration
        target_count = summary.get("duration_target_clips") or record.get("target_clip_count")
        if target_count is not None:
            record["target_clip_count"] = int(target_count)
            record["remaining_clips"] = max(0, int(target_count) - len(known_windows))
        with open(HISTORY, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=2)
        log(f"history updated: source posted on {len(successful_entries)} clip(s)")

    # Remember every source we touched this run (incl. any earlier failed attempts)
    # so none of them come back next run.
    record_attempts(attempted_videos, args.dry_run)

    # The source video + transcript are now finally used (all clips built) -> delete them, plus
    # any stray intermediates from clips that failed mid-render (2026-07-09, Moemen's request).
    if not args.dry_run:
        purge_files(src_path, str(TMP / "transcript.json"))
        patterns = ("reframed_*.mp4", "caps_*.ass", "cues_*.json", "existing_clip_windows.json")
        if not KEEP_RENDERED_CLIPS:
            patterns += ("short_*.mp4",)
        for pat in patterns:
            for p in TMP.glob(pat):
                purge_files(str(p))

    required_failures = []
    if not args.dry_run:
        posted_entries = summary["uploaded"]
        if "youtube" in required_platforms and (
                len(posted_entries) < len(clips) or
                any(e.get("youtube_uploaded") is not True for e in posted_entries)):
            required_failures.append("youtube")
        if "instagram" in required_platforms and (
                len(posted_entries) < len(clips) or
                any(e.get("instagram_uploaded") is not True for e in posted_entries)):
            required_failures.append("instagram")
        if summary["errors"] and "render" not in required_failures:
            required_failures.append("pipeline")
        if required_failures:
            summary["required_delivery_failures"] = required_failures
            summary["status"] = "delivery_failed"
        elif successful_entries:
            summary["status"] = "uploaded"
        else:
            summary["status"] = "built_no_delivery"

    # Persist a compact, artifact-safe contract beside the rendered clips.  It lets a manual run
    # prove source routing, duration-based count, delivery outcomes, and the media floor without
    # reopening the full Actions log.  It contains no credentials or public host URLs.
    summary["quality_contract"] = {
        "source_policy": "MrBeast channel family",
        "clip_count_rule": "one clip per five minutes, bounded by platform budget",
        "vertical": "1080x1920",
        "max_duration_sec": 59,
        "audio_required": True,
        "video_codec": "h264",
        "audio_codec": "aac",
        "pixel_format": "yuv420p",
        "faststart": True,
        "no_low_resolution_fallback": True,
    }
    _atomic_write_json(TMP / "run_summary.json", summary)
    _atomic_write_json(TMP / "delivery_manifest.json", {
        "status": summary.get("status", "built"),
        "source_id": src.get("video_id"),
        "source_title": src_title,
        "source_duration_secs": source_duration,
        "clips_requested": summary.get("clips_requested"),
        "clips_selected": summary.get("clips_selected"),
        "uploaded": summary.get("uploaded", []),
        "required_platforms": sorted(required_platforms),
        "required_delivery_failures": summary.get("required_delivery_failures", []),
        "quality_contract": summary["quality_contract"],
    })

    # Refresh the "most successful video per platform" store (state/best_videos.json)
    # with the latest analytics -- best effort, never fails the run (2026-08-24).
    if not args.dry_run:
        try:
            update = run_tool("update_best_videos.py")
            log("best-videos store refreshed:", json.dumps(update))
        except Exception as e:
            log("update_best_videos failed (non-fatal):", e)

    # Stage every state change this run made. The workflow's history-commit step only
    # whitelists some files, and on 08-25 one unstaged extra (state/best_videos.json)
    # made its final `git pull --rebase` abort -- losing the whole history push, so the
    # next run nearly re-clipped the same source. Staging here keeps the tree clean no
    # matter which state file a tool writes (2026-08-26). Best effort either way.
    if not args.dry_run:
        try:
            subprocess.run(["git", "add", "-A", "--", "state/"], cwd=str(HERE),
                           check=True, capture_output=True, timeout=60)
        except Exception as e:
            log("git add state/ failed (non-fatal):", e)

    print(json.dumps(summary, indent=2))
    if required_failures:
        sys.exit(1)

if __name__ == "__main__":
    main()
