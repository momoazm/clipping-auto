"""Content tagging + PRICE_LADDER feature for @mrbeasteg (clipping-auto).

Owner rule 2026-12-30 (supersedes the earlier 3-type rotation plan):
@mrbeasteg keeps its existing genre/format as is. Only new FEATURES are
added daily; there is no genre rotation and no slot pattern changing the
genre mix. So every clip stays content_type=BEAST_MOMENT (the existing
champion render, now labelled), and PRICE_LADDER is an additive feature
applied on eligible Beast clips only.

PRICE_LADDER: cheap-vs-expensive / guess-the-price quiz. Eligible only
when a real price amount is named in hook/evidence/title WITH price
context (cheap/expensive/cost/worth/bought/sold/paid/valuation/equity/
deal/offer/ask...). A bare prize/stakes amount ("$5M at stake") is NOT a
price and is ineligible (that mechanic is daily_tests.guess_amount). A
price is never fabricated: ladder rungs are multipliers of the amount
actually named in the clip, ascending cheap -> expensive, with the
answer rung rotating deterministically so it is not always B.

Pure functions only -- no I/O, no LLM, env passed in -- mirroring
tools/clip_variants.py and tools/daily_tests.py so the daily agent-free
run stays agent-free and every assignment is reproducible from
(source_id, start, end, evidence).

Volume is untouched: cap stays 6/day (config/channels.json
clips_per_day=6, max_platform_posts_per_24h=6; run_daily budget guards
unchanged). English only in every string this module emits.

Kill switch (env; workflow wires it from repo Variables):
  PRICE_LADDER_ENABLED=0   feature off; clips render as before, still
                           tagged BEAST_MOMENT + claimed.
Tagging and the anti-duplicate claim run either way.
"""
import hashlib
import os
import re

ACCOUNT = "@mrbeasteg"
CONTENT_TYPE = "BEAST_MOMENT"
CONTENT_TYPES = (CONTENT_TYPE,)
FEATURE_PRICE_LADDER = "price_ladder"
CONTENT_TYPE_VERSION = 1

# Price context: words that make a named amount a PRICE (what something
# costs / is worth / was bought or sold for), not a prize or stake.
_PRICE_CONTEXT_RE = re.compile(
    r"\b(?:price|cost|costs|cheap|cheaper|expensive|worth|bought|buy|"
    r"sold|sell|paid|pay|spent|spend|valuation|equity|deal|offer|"
    r"asking|ask)\b",
    re.IGNORECASE)
_MONEY_RE = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion|thousand|m|k)?\b",
    re.IGNORECASE)
_SPOKEN_MONEY_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(million|billion)\s+dollars?\b", re.IGNORECASE)


def _env(env):
    return os.environ if env is None else env


def env_flag(env, name, default=True):
    raw = str(_env(env).get(name, "")).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def claim_key(source_id, start, end, content_type=CONTENT_TYPE):
    """Anti-duplicate claim identity for one source segment.

    run_daily persists this key (state/content_claims.jsonl) BEFORE
    rendering/creating the clip and skips the clip if the key already
    exists. Per-segment layer under the existing source-level
    reservation (--reserve-source before download).
    """
    raw = (f"{ACCOUNT}|{source_id or ''}|{float(start or 0):.1f}|"
           f"{float(end or 0):.1f}|{content_type or CONTENT_TYPE}")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _amounts_dollars(*texts):
    """All money amounts named in the texts, in dollars, de-duplicated."""
    found = []
    for text in texts:
        for m in _MONEY_RE.finditer(str(text or "")):
            mult = {"billion": 1e9, "million": 1e6, "m": 1e6,
                    "thousand": 1e3, "k": 1e3}.get(
                        (m.group(2) or "").lower(), 1)
            found.append(float(m.group(1).replace(",", "")) * mult)
        for m in _SPOKEN_MONEY_RE.finditer(str(text or "")):
            mult = 1e9 if m.group(2).lower() == "billion" else 1e6
            found.append(float(m.group(1)) * mult)
    return sorted({a for a in found if a >= 100})


def extract_price_dollars(hook="", evidence="", source_title=""):
    """The clip's real price amount in dollars, or None if ineligible.

    Never invent a number. An amount only qualifies with price-context
    language alongside it; a bare prize/stakes amount returns None.
    With several qualifying amounts the largest is the ladder answer
    (the headline price); all amounts ride in the payload for audit.
    """
    haystack = f"{hook} {evidence} {source_title}"
    amounts = _amounts_dollars(hook, evidence, source_title)
    if not amounts or not _PRICE_CONTEXT_RE.search(haystack):
        return None
    return amounts[-1]


def price_amounts_dollars(hook="", evidence="", source_title=""):
    return _amounts_dollars(hook, evidence, source_title)


def money_label(dollars):
    """Compact price label, max ~7 chars: $500, $25K, $1.25M.

    Rounded to 3 significant figures so a rung like $1,234,567 renders
    as $1.23M instead of overflowing the burned card width.
    """
    dollars = float(dollars)
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if dollars >= div:
            return f"${dollars / div:.3g}{suffix}"
    return f"${dollars:.3g}"


def mask_amounts(hook):
    """Hide money figures in the burned hook so the guess is not spoiled.

    The spoken amount / on-screen source graphics can still reveal it
    (no OCR blur) -- tagged in the payload, not hidden.
    """
    masked = _MONEY_RE.sub("$???", str(hook or ""))
    masked = _SPOKEN_MONEY_RE.sub("$???", masked)
    return " ".join(masked.split())


def resolve_content_type(slot_index, hook="", evidence="",
                         source_title="", env=None):
    """Tag one clip. Genre never changes; only the feature may apply.

    Returns content_type/intended_content_type (always BEAST_MOMENT),
    content_type_reason, feature ("price_ladder" or None),
    feature_reason, price_ladder_eligible, slot_index (tagged for the
    weekly read; it does not select a genre), kill_switch.
    """
    env = _env(env)
    slot = max(0, int(slot_index or 0))
    base = {"content_type": CONTENT_TYPE,
            "intended_content_type": CONTENT_TYPE,
            "content_type_reason": "genre_unchanged",
            "slot_index": slot,
            "content_type_version": CONTENT_TYPE_VERSION,
            "feature": None, "kill_switch": None}
    if not env_flag(env, "PRICE_LADDER_ENABLED", default=True):
        return {**base, "feature_reason": "price_ladder_kill_switch",
                "price_ladder_eligible": False,
                "kill_switch": "PRICE_LADDER_ENABLED"}
    if extract_price_dollars(hook, evidence, source_title) is None:
        return {**base, "feature_reason": "no_price_evidence",
                "price_ladder_eligible": False}
    return {**base, "feature": FEATURE_PRICE_LADDER,
            "feature_reason": "eligible_price_evidence",
            "price_ladder_eligible": True}


def variant_tag(content_type, daily_feature_id=None,
                price_ladder_applied=False):
    """Combined per-post variant: content type x applied feature.

    e.g. "beast_moment_price_ladder_v1", "beast_moment_champion_v1".
    The daily_tests treatment.variant is tagged separately and unchanged.
    """
    if price_ladder_applied:
        feature = FEATURE_PRICE_LADDER
    else:
        feature = (daily_feature_id or "champion").strip().lower()
    return (f"{str(content_type or CONTENT_TYPE).lower()}_{feature}"
            f"_v{CONTENT_TYPE_VERSION}")


def _card(lines, start, end, margin_v=680, font_size=54):
    # Same ASS card shape build_captions.py burns via --card-json (see
    # daily_tests._card). Lines are kept short (<=18 chars) and the
    # 5-line ladder card uses font 54 so it fits the 700-1150 band
    # without overflowing width or colliding with lower captions.
    # No emoji in burned text (Anton has no emoji glyphs -> tofu).
    return {"lines": list(lines), "start": round(float(start), 2),
            "end": round(float(end), 2), "margin_v": int(margin_v),
            "font_size": int(font_size)}


def build_price_ladder_plan(resolved, hook="", evidence="",
                            source_title="", duration=None, env=None):
    """PRICE_LADDER feature plan, or applied=False with a logged reason.

    Shape mirrors daily_tests.build_plan: cards for build_captions
    --card-json, caption_prompt (+id), overlay_hook_override +
    mask_stakes (hook amount masked so the guess is not spoiled),
    payload for the ledger. Timeline: guess ladder + countdown 0-4s,
    reveal card marking the correct rung, closing score prompt.
    Footage keeps playing under the cards (ASS-only, no freeze-frame).
    """
    base = {"applied": False, "reason": None, "cards": [],
            "caption_prompt": None, "caption_prompt_id": None,
            "overlay_hook_override": None, "mask_stakes": False,
            "payload": {}}
    if not resolved or resolved.get("feature") != FEATURE_PRICE_LADDER:
        base["reason"] = (resolved or {}).get("feature_reason") \
            or "not_price_ladder"
        return base
    price = extract_price_dollars(hook, evidence, source_title)
    if price is None:
        # resolve_content_type already gates this; re-check so a stale
        # resolved dict can never fabricate a ladder without a price.
        base["reason"] = "no_price_evidence"
        return base
    # Rungs ascend cheap -> expensive; the real price is not always the
    # middle rung (pattern rotates deterministically per clip).
    patterns = [(0.5, 1.0, 2.0), (1.0, 2.0, 4.0), (0.25, 0.5, 1.0)]
    seed = hashlib.sha256(f"{hook}|{price:g}".encode("utf-8")).hexdigest()
    pattern = patterns[int(seed[:8], 16) % len(patterns)]
    labels = [money_label(price * m) for m in pattern]
    letters = ("A", "B", "C")
    answer_idx = pattern.index(1.0)
    dur = max(10.0, float(duration or 30))
    reveal_at = min(4.0, max(2.5, dur * 0.55)) if dur < 12 else 4.0
    guess_lines = ["GUESS THE PRICE",
                   f"C) {labels[2]}",
                   f"B) {labels[1]}",
                   f"A) {labels[0]}"]
    cards = []
    steps = 4
    for i in range(steps):
        cards.append(_card(
            guess_lines + [f"COMMENT A/B/C - {steps - i}"],
            reveal_at * i / steps, reveal_at * (i + 1) / steps))
    rung_lines = [f"{letters[i]}) {labels[i]}" for i in (2, 1, 0)]
    rung_lines[2 - answer_idx] = f">> {rung_lines[2 - answer_idx]} <<"
    cards.append(_card(["THE PRICE WAS:"] + rung_lines + ["DID YOU GET IT?"],
                       reveal_at, min(dur, reveal_at + 3.5)))
    if dur >= reveal_at + 7:
        cards.append(_card(["SCORE /1?",
                            "CHEAP OR EXPENSIVE?"],
                           dur - 3.5, dur, margin_v=1080, font_size=56))
    return {
        **base,
        "applied": True,
        "cards": cards,
        "caption_prompt": "Comment A, B or C before the reveal!",
        "caption_prompt_id": "price_ladder_guess",
        "overlay_hook_override": mask_amounts(hook),
        "mask_stakes": True,
        "payload": {
            "price_dollars": price,
            "price_label": money_label(price),
            "ladder_rungs": labels,
            "answer_letter": letters[answer_idx],
            "all_amounts_dollars": price_amounts_dollars(
                hook, evidence, source_title),
            "reveal_at_sec": round(reveal_at, 2),
            "hook_masked": True,
            "blur_applied": False,
        },
    }
