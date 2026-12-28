"""Deterministic per-clip variant logic (2026-12-27 growth batch).

Pure functions only -- no I/O, no LLM -- so the daily agent-free run stays
agent-free and every decision is reproducible from (source_id, clip start):
re-running the same clip always lands in the same cohort, which is what makes
the A/B read honest.

Variants:
  * cliffhanger cut: 1-in-3 clips end abruptly BEFORE the payoff (word-boundary
    cut ~2.5-6s early, never on a sentence end) to drive comments/loops.
  * Arabic hook overlay: a small deterministic cohort (env
    CLIP_ARABIC_OVERLAY_PCT, default 25; 0 disables) gets an Arabic hook
    banner + Arabic caption prompt for the Egypt audience. Spoken captions
    stay English (they are transcript-derived); only the hook banner swaps.
  * stakes hook: if the hook carries no number but the clip/source names a
    money stake, prefix it ("$5M AT STAKE: ...") -- specific numbers are the
    proven winner pattern on this account.
  * caption: question prompt + exactly 3 niche hashtags, no #shorts block,
    no "IB:" template line (that sameness reads as duplicate content).
"""
import hashlib
import os
import re

# Generic/template tags that must never occupy one of the 3 caption slots.
GENERIC_TAGS = {
    "shorts", "youtubeshorts", "shortsfeed", "shortsvideo", "mrbeastshorts",
    "beast", "funny", "entertainment", "viral", "fyp", "foryou", "trending",
    "challenge", "money", "reels", "instagram", "explore",
}

# Deterministic niche fillers, keyed by what the clip is actually about. Only
# used when the LLM tag list has fewer than 3 specific tags left.
_NICHE_FILLERS = [
    (r"beast\s*games", ["beastgames", "mrbeast", "elimination"]),
    (r"eliminat|last (?:one|person|to)|surviv", ["lasttoleave", "elimination", "mrbeast"]),
    (r"\$\s?\d|million|prize|win(?:s|ner)?\b", ["moneychallenge", "mrbeast", "bigprize"]),
    (r"gaming|game\b|minecraft|fortnite", ["mrbeastgaming", "gamingclips", "mrbeast"]),
]
_DEFAULT_FILLERS = ["mrbeast", "beastgames", "moneychallenge"]

_MONEY_RE = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion|thousand|m|k)?\b", re.IGNORECASE)
_SPOKEN_MONEY_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(million|billion)\s+dollars?\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d")


def _bucket(salt, source_id, start):
    """Stable 0-99 bucket for one clip under one experiment salt."""
    key = f"{salt}|{source_id or ''}|{float(start or 0):.1f}"
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) % 100


def arabic_overlay_pct(env=None):
    """Cohort size (%) for the Arabic-overlay A/B. Default small (25).

    CLIP_ARABIC_OVERLAY_PCT=0 is the kill switch if the manual round shows
    tofu boxes / broken RTL on the runner's fonts.
    """
    raw = (env if env is not None else os.environ).get("CLIP_ARABIC_OVERLAY_PCT", "25")
    try:
        return max(0, min(100, int(raw)))
    except (TypeError, ValueError):
        return 25


def cliffhanger_enabled(env=None):
    """CLIP_CLIFFHANGER_ENABLED=0 kills the 1-in-3 cliffhanger cohort
    (it previously had no kill switch). Default on."""
    raw = str((env if env is not None else os.environ).get(
        "CLIP_CLIFFHANGER_ENABLED", "")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def caption_v2_enabled(env=None):
    """CLIP_CAPTION_V2_ENABLED=0 kills the question-prompt caption back to
    hook + hashtags. Default on."""
    raw = str((env if env is not None else os.environ).get(
        "CLIP_CAPTION_V2_ENABLED", "")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def clip_variant(source_id, start, env=None):
    """The deterministic variant assignment for one clip (logged per post).

    cliffhanger_assigned = cohort AND kill switch on; the caller logs
    cliffhanger_applied separately (assigned-but-too-short clips must not
    silently join the control arm in the read).
    """
    cliff_bucket = _bucket("cliffhanger", source_id, start)
    arabic_bucket = _bucket("arabic-overlay", source_id, start)
    assigned = cliff_bucket % 3 == 0 and cliffhanger_enabled(env)
    return {
        "cliffhanger_cut": assigned,   # legacy name, = assigned
        "cliffhanger_assigned": assigned,
        "cliffhanger_bucket": cliff_bucket,
        "overlay_lang": "ar" if arabic_bucket < arabic_overlay_pct(env) else "en",
        "arabic_bucket": arabic_bucket,
    }


def extract_stakes(*texts):
    """Largest money stake named in the texts, normalised ("$5M", "$500K").

    Returns None when no money figure is present -- never invent a number.
    """
    best = None  # (dollars, label)
    for text in texts:
        for match in _MONEY_RE.finditer(str(text or "")):
            amount = float(match.group(1).replace(",", ""))
            unit = (match.group(2) or "").lower()
            mult = {"billion": 1e9, "million": 1e6, "m": 1e6,
                    "thousand": 1e3, "k": 1e3}.get(unit, 1)
            dollars = amount * mult
            if best is None or dollars > best[0]:
                best = (dollars, _money_label(dollars))
        for match in _SPOKEN_MONEY_RE.finditer(str(text or "")):
            dollars = float(match.group(1)) * (1e9 if match.group(2).lower() == "billion" else 1e6)
            if best is None or dollars > best[0]:
                best = (dollars, _money_label(dollars))
    return best[1] if best and best[0] >= 1000 else None


def _money_label(dollars):
    if dollars >= 1e6:
        value = dollars / 1e6
        return f"${value:g}M"
    return f"${dollars / 1e3:g}K"


def stakes_hook(hook, *evidence_texts, max_len=80):
    """Prefix the stakes number when the hook itself carries no number."""
    hook = " ".join(str(hook or "").split())
    if not hook or _NUMBER_RE.search(hook):
        return hook
    stakes = extract_stakes(hook, *evidence_texts)
    if not stakes:
        return hook
    prefix = f"{stakes} AT STAKE: "
    if len(prefix) + len(hook) <= max_len:
        return prefix + hook
    # Trim the hook on a word boundary so the stakes prefix always fits whole.
    room = max_len - len(prefix)
    trimmed = hook[:room].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return prefix + trimmed if trimmed else hook


def cliffhanger_end(start, end, words, min_duration=18.0):
    """Abrupt pre-payoff end for the cliffhanger cohort, or None to keep `end`.

    Cuts at a word boundary 2.5-6s before the chosen end, preferring a word
    that does NOT end a sentence (the payoff sentence never completes), and
    never below `min_duration` so the clip still reads as a full moment.
    `words` are transcript dicts with start/end/w in source time.
    """
    start, end = float(start), float(end)
    if end - start < min_duration + 4:
        return None
    window = [w for w in (words or [])
              if start + min_duration <= float(w.get("end", 0)) <= end - 2.5
              and float(w.get("end", 0)) >= end - 6.0]
    if not window:
        return None
    non_sentence = [w for w in window
                    if not str(w.get("w", "")).rstrip().endswith((".", "!", "?", "…"))]
    chosen = (non_sentence or window)[-1]
    new_end = round(float(chosen["end"]), 3)
    return new_end if start + min_duration <= new_end < end else None


# Arabic hook banners: template hooks keyed by clip evidence, NOT a literal
# translation of the English title (no MT in the daily path, no invented
# claims). The stakes number carries over; the question drives comments.
_AR_HOOKS = [
    (r"eliminat|last (?:one|person|to)|surviv", "آخر واحد يفضل… يكسب كل حاجة؟"),
    (r"quit|leave|walk(?:s|ed)? away", "هيكمل ولا هيستسلم؟"),
    (r"win(?:s|ner)?\b|prize", "مين هيكسب في الآخر؟"),
]
_AR_DEFAULT = "شوف اللي حصل في الآخر…"


def arabic_hook(hook, *evidence_texts):
    evidence = " ".join(str(t or "") for t in (hook, *evidence_texts))
    stakes = extract_stakes(evidence)
    for pattern, template in _AR_HOOKS:
        if re.search(pattern, evidence, re.IGNORECASE):
            return f"{stakes} على المحك! {template}" if stakes else template
    return f"{stakes} على المحك! {_AR_DEFAULT}" if stakes else _AR_DEFAULT


_QUESTION_PROMPTS = [
    "Would you take the money or keep going? 👇",
    "Be honest — could you survive this? 👇",
    "What would YOU do here? 👇",
    "Did he make the right call? 👇",
]
_AR_QUESTION_PROMPTS = [
    "لو مكانك… هتكمل ولا هتاخد الفلوس؟ 👇",
    "تقدر تستحمل لحد الآخر؟ 👇",
    "إنت كنت هتعمل إيه؟ 👇",
]


def question_prompt(source_id, start, overlay_lang="en", hook="", evidence=""):
    """Deterministic arguable prompt (varies per clip, no template sameness)."""
    prompts = _AR_QUESTION_PROMPTS if overlay_lang == "ar" else _QUESTION_PROMPTS
    if overlay_lang != "ar" and re.search(r"eliminat|last (?:one|person|to)",
                                          f"{hook} {evidence}", re.IGNORECASE):
        return "Who's getting eliminated next? 👇"
    return prompts[_bucket("question", source_id, start) % len(prompts)]


def niche_hashtags(tag_list, hook="", evidence="", count=3):
    """Exactly `count` niche hashtags: LLM-specific first, generic block cut."""
    picked, seen = [], set()
    for raw in tag_list or []:
        tag = re.sub(r"[^A-Za-z0-9]", "", str(raw)).lower()
        if tag and tag not in seen and tag not in GENERIC_TAGS:
            seen.add(tag)
            picked.append(tag)
        if len(picked) >= count:
            return picked[:count]
    haystack = f"{hook} {evidence}"
    fillers = _DEFAULT_FILLERS
    for pattern, tags in _NICHE_FILLERS:
        if re.search(pattern, haystack, re.IGNORECASE):
            fillers = tags
            break
    for tag in fillers + _DEFAULT_FILLERS:
        if tag not in seen:
            seen.add(tag)
            picked.append(tag)
        if len(picked) >= count:
            break
    return picked[:count]


def build_caption(hook, tag_list, source_id, start, overlay_lang="en",
                  evidence="", prompt_override=None, env=None):
    """IG/TikTok caption: hook + question prompt + 3 niche hashtags.

    No #shorts block, no "IB:" line -- both made every post read as the same
    template. Source credit stays in the YouTube description (run_daily).
    prompt_override is the daily-test mechanic prompt (flag/A-B/score);
    CLIP_CAPTION_V2_ENABLED=0 drops the prompt line entirely (kill switch).
    The variant tag itself never goes in the public caption.
    """
    tags = " ".join(f"#{t}" for t in niche_hashtags(tag_list, hook, evidence))
    if not caption_v2_enabled(env):
        return f"{hook}\n\n{tags}"
    prompt = prompt_override or question_prompt(
        source_id, start, overlay_lang, hook, evidence)
    return f"{hook}\n\n{prompt}\n\n{tags}"
