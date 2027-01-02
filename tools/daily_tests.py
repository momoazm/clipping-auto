"""Daily feature tests for @mrbeasteg (clipping-auto), batch 2026-12-29..2027-01-04.

Pure functions only -- no I/O, no LLM, env passed in -- mirroring
tools/clip_variants.py so the daily agent-free run stays agent-free and every
assignment is reproducible from (experiment_date, slot_index, source_id, start).

Design (framework.md 2026-12-28 + research-mrbeast.md):
  * One tested mechanic per day; same-day champion control posts every day.
    Clipping budget is <=6/day, split by slot pattern T C T C T C (prefix if
    fewer clips render), so arms interleave instead of test-am/champion-pm.
  * The 2026-12-27 shipped features (cold open, stakes hook, 1-in-3
    cliffhanger, Arabic overlay 25%, question caption + 3 tags, freshness)
    are the champion baseline and are held CONSTANT across both arms in this
    batch; only the day's mechanic differs. They are tagged per post so a
    later fold-in can be measured. (Deviation from framework section 4's
    cohort fold-in, deliberate for batch 1: research says keep shipped
    features constant so the day's mechanic is the only change.)
  * Experiment date is the Africa/Cairo calendar date (audience timezone).
  * Kill switches change rendering only, never tagging: a killed/ineligible/
    unimplemented test slot renders as champion and logs why.

Implemented in this batch (ASS card overlays via build_captions --card-json,
plus caption-prompt override; no render_clip.py change):
  Day 1 country_bracket, blind_rank (single-moment card; first real
  audition 2027-01-04 -- its 2026-12-31 slot was tagged hook-only in
  live code, card never shipped, and its 2027-01-02 audition never
  landed because the push approval kept restarting), Day 4 send_dilemma,
  Day 6 guess_amount.
Hooks only (calendar + tagging + plan stub, renders champion):
  Day 2 rps_odds. beast_math_save is hook-only and UNSCHEDULED
  (its 2027-01-04 slot goes to the blind_rank audition).
  voiceover_verdict is flagged OFF and UNSCHEDULED (its 2027-01-02
  calendar slot stayed gated; no card shipped that day:
  realistic AI voiceover unlabelled = not recommended; needs TTS pipeline +
  AI-label decision first; no calendar date until both gates pass).

Kill switches (env; workflow wires them from repo Variables):
  DAILY_TESTS_ENABLED=0            master kill -> all champion, still tagged
  DAILY_TEST_FEATURE=<feature_id>  override today's calendar feature
  DAILY_TEST_DISABLED_FEATURES=a,b per-feature kill
  DAILY_TEST_ARM_PCT=0..100        test-arm share override (bucket-based);
                                   100 = audition, control_missing=True
  DAILY_TEST_DATE=YYYY-MM-DD       pin experiment date (manual audition/QA)
  DAILY_TEST_BRACKET_LINES=a|b|c   Day-1 bracket lines (fact updates, no push)
  DAILY_TEST_VOICEOVER_ENABLED=1 + DAILY_TEST_AI_LABEL_ACK=1
                                   both required before voiceover can even
                                   be considered; still hook-only this batch
Precedence: master kill > disabled list > feature override > calendar.
"""
import datetime
import hashlib
import os
import re

CHAMPION_ID = "champion-2026-12-27"
ACCOUNT = "@mrbeasteg"
SLOT_PATTERN = ("test", "champion", "test", "champion", "test", "champion")

# feature_id -> metadata. `variant` is the research tag for its calendar day;
# an override on another date re-derives the tag from that date (see _variant).
FEATURES = {
    "country_bracket": {
        "version": 1, "implemented": True, "status": "candidate",
        "hypothesis": "Country-bracket graphic + flag comment converts "
                      "0-comment viewers (national-pride commenting).",
        "kill_rule": "Cohort ER <0.58% AND 0 comments -> drop; any "
                     "factual-status error -> pull until source verified.",
    },
    "rps_odds": {
        "version": 1, "implemented": False, "status": "candidate",
        "hypothesis": "RPS guess game + odds overlay + streak score "
                      "produces repeatable comments/sends.",
        "kill_rule": "Cohort ER <0.58% despite freshness views -> redesign "
                     "before repeating.",
        "hook_note": "Needs freeze-frame + countdown-ring render support; "
                     "highest identical-copy risk (official Short footage).",
    },
    "blind_rank": {
        "version": 1, "implemented": True, "status": "candidate",
        "hypothesis": "Blind-rank THIS single moment 1-5 (lock a number "
                      "before the payoff, regret check mid-clip) gives an "
                      "arguable number to comment and holds watch time.",
        "kill_rule": "ER <0.58% or median views <90 -> drop; any card "
                     "claiming unseen/other moments -> pull (honesty).",
        "implemented_note": "Single-moment ASS card only; audition "
                            "2027-01-04 (2026-12-31 slot tagged "
                            "hook-only, card never shipped): "
                            "no 3-segment compilation, no facts about "
                            "other moments; genre stays BEAST_MOMENT.",
    },
    "send_dilemma": {
        "version": 1, "implemented": True, "status": "candidate",
        "hypothesis": "A/B dilemma card naming a send-target friend drives "
                      "sends-per-reach + binary A/B comments.",
        "kill_rule": "0 comments across cohort -> not converting; retry once "
                     "only if median views >=180.",
    },
    "voiceover_verdict": {
        "version": 1, "implemented": False, "status": "flagged_off",
        "hypothesis": "Own voiceover verdict is the strongest material edit "
                      "and a disagreeable verdict drives comments.",
        "kill_rule": "ER <0.58% AND median views <138 -> voice not adding.",
        "hook_note": "FLAGGED OFF: realistic AI audio unlabelled is not "
                     "recommended (since 2026-12-02); needs TTS/ducking "
                     "pipeline + explicit AI-label decision. Do not enable "
                     "by calendar alone. Its 2027-01-02 slot stayed gated "
                     "(hook-only, renders champion); unscheduled after that.",
    },
    "guess_amount": {
        "version": 1, "implemented": True, "status": "candidate",
        "hypothesis": "Guess-the-amount quiz (3 options, countdown, reveal) "
                      "splits votes in comments; transforms catalogue clips.",
        "kill_rule": "0 comments -> adjust option spread once, then kill.",
    },
    "beast_math_save": {
        "version": 1, "implemented": False, "status": "candidate",
        "hypothesis": "Save-worthy Beast Math infographic (new information) "
                      "earns saves/sends; numbers travel.",
        "kill_rule": "ER <0.58% -> revisit only after Insights linked.",
        "hook_note": "Hook-only, unscheduled (2027-01-04 slot goes to "
                     "blind_rank audition). Needs verified figures/FX "
                     "at render, date-stamped "
                     "on-card; saves invisible until account linked.",
    },
}

# Calendar: experiment_date (Africa/Cairo) -> feature_id. Weekdays verified:
# 2026-12-29 Tue ... 2027-01-04 Mon.
CALENDAR = {
    "2026-12-29": "country_bracket",    # Day 1, Ep.6-7 eve
    "2026-12-30": "rps_odds",           # Day 2, Ep.6-7 day (hook only)
    "2026-12-31": "blind_rank",         # Day 3 (tagged; card not shipped)
    "2027-01-01": "send_dilemma",       # Day 4
    "2027-01-02": "voiceover_verdict",  # Day 5 (gated OFF, hook only;
                                        #  blind_rank audition never landed)
    "2027-01-03": "guess_amount",       # Day 6
    "2027-01-04": "blind_rank",         # Day 7: first card audition
                                        # (beast_math_save hook-only,
                                        #  unscheduled -- see FEATURES)
}


def _env(env):
    return os.environ if env is None else env


def env_flag(env, name, default=True):
    raw = str(_env(env).get(name, "")).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def experiment_date(env=None, now=None):
    """Africa/Cairo calendar date (ISO). DAILY_TEST_DATE pins it for auditions."""
    pinned = str(_env(env).get("DAILY_TEST_DATE", "")).strip()
    if pinned:
        try:
            return datetime.date.fromisoformat(pinned).isoformat()
        except ValueError:
            pass  # bad pin must not break the daily run; fall through
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return now.astimezone(ZoneInfo("Africa/Cairo")).date().isoformat()
    except Exception:
        # Cairo is UTC+2 in winter (this batch); a fixed offset is a safe
        # fallback if tzdata is missing on the runner.
        return (now + datetime.timedelta(hours=2)).date().isoformat()


def _bucket(experiment_id, source_id, start):
    key = f"{experiment_id}|{ACCOUNT}|{source_id or ''}|{float(start or 0):.1f}"
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) % 100


def source_segment_hash(source_id, start, end):
    """Ledger identity for one source segment (duplicate-copy guard/audit)."""
    key = f"{source_id or ''}|{float(start or 0):.1f}|{float(end or 0):.1f}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _variant(feature_id, date_iso):
    if not feature_id:
        return None
    return f"mrbeast_{date_iso[5:7]}{date_iso[8:10]}_{feature_id}"


def resolve_assignment(slot_index, source_id, start, env=None, date_iso=None):
    """Treatment block for one clip slot. Pure; same inputs -> same arm.

    `slot_index` is 0-based publish order within the run/day (plan order for
    clips that pass the safety/title gates). Returns the shared treatment
    fields (framework section 2) plus kill/implementation state. Rendering
    decisions that depend on clip content live in build_plan().
    """
    env = _env(env)
    date_iso = date_iso or experiment_date(env)
    day = datetime.date.fromisoformat(date_iso)
    iso = day.isocalendar()
    slot_index = max(0, int(slot_index or 0))

    kill_switch = None
    assignment = "slot-pattern"
    if not env_flag(env, "DAILY_TESTS_ENABLED", default=True):
        feature_id, kill_switch = None, "DAILY_TESTS_ENABLED"
    else:
        override = str(env.get("DAILY_TEST_FEATURE", "")).strip()
        feature_id = override if override in FEATURES else CALENDAR.get(date_iso)
        if override:
            assignment = "override"
        disabled = {s.strip() for s in
                    str(env.get("DAILY_TEST_DISABLED_FEATURES", "")).split(",")
                    if s.strip()}
        if feature_id and feature_id in disabled:
            kill_switch = "DAILY_TEST_DISABLED_FEATURES"
        elif feature_id == "voiceover_verdict" and not (
                env_flag(env, "DAILY_TEST_VOICEOVER_ENABLED", default=False)
                and env_flag(env, "DAILY_TEST_AI_LABEL_ACK", default=False)):
            # Flagged off by default: AI-label risk. Both explicit opt-ins
            # are required before this feature can reach a test slot, and it
            # is still hook-only in this batch (build_plan renders champion).
            kill_switch = "DAILY_TEST_VOICEOVER_ENABLED"

    experiment_id = (f"{date_iso}-mrbeast-{feature_id}" if feature_id else None)
    bucket = _bucket(experiment_id or date_iso, source_id, start)

    arm = "champion"
    control_missing = False
    if feature_id and not kill_switch:
        raw_pct = str(env.get("DAILY_TEST_ARM_PCT", "")).strip()
        if raw_pct:
            try:
                pct = max(0, min(100, int(raw_pct)))
            except ValueError:
                pct = None
            if pct is not None:
                assignment = "arm-pct"
                arm = "test" if bucket < pct else "champion"
                control_missing = pct >= 100
        if assignment != "arm-pct":
            arm = SLOT_PATTERN[slot_index % len(SLOT_PATTERN)]

    meta = FEATURES.get(feature_id) or {}
    return {
        "experiment_id": experiment_id,
        "feature_id": feature_id,
        "feature_version": meta.get("version"),
        "variant": _variant(feature_id, date_iso),
        "arm": arm,
        "champion_id": CHAMPION_ID,
        "experiment_date": date_iso,
        "week_id": f"{iso[0]}-W{iso[1]:02d}",
        "weekday": day.strftime("%a").lower(),
        "slot_index": slot_index,
        "assignment": assignment,
        "bucket": bucket,
        "kill_switch": kill_switch,
        "implemented": bool(meta.get("implemented")),
        "feature_status": meta.get("status"),
        "control_missing": control_missing,
    }


# --- Day 1 / 3 / 4 / 6 card plans -------------------------------------------------
# Cards are ASS events burned by build_captions.py (--card-json): text lines,
# clip-relative start/end seconds, top margin (px in 1080x1920 PlayRes) and
# font size. Hook banner sits at margin ~300 (persistent), captions lower
# third, CTA at bottom; cards live in the 700-1150 band so nothing collides.
# No emoji in burned text (Anton has no flag glyphs -> tofu); emoji belong in
# the caption prompt only.

_BRACKET_DEFAULT_LINES = [
    "BEAST GAMES - ARAB WATCH",
    "PALESTINE / SYRIA / UAE: STILL IN",
    "EGYPT OUT - HASSAN FELL EP.1",
    "(AS OF DEC 28)",
]
_BRACKET_RE = re.compile(
    r"beast\s*games|\$\s?5[,.]?000[,.]?000|5\s*million", re.IGNORECASE)
_DILEMMA_RE = re.compile(
    r"\$\s?\d|million|quit|leave|walk(?:s|ed)? away|eliminat|surviv|"
    r"prize|win(?:s|ner)?\b|challenge|last (?:one|person|to)", re.IGNORECASE)
_MONEY_RE = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion|thousand|m|k)?\b",
    re.IGNORECASE)
_SPOKEN_MONEY_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(million|billion)\s+dollars?\b", re.IGNORECASE)


def extract_amount_dollars(*texts):
    """Largest money amount named in the texts, in dollars, or None.

    Same evidence rule as clip_variants.extract_stakes: never invent a
    number. Kept local so this module stays importable standalone.
    """
    best = None
    for text in texts:
        for m in _MONEY_RE.finditer(str(text or "")):
            mult = {"billion": 1e9, "million": 1e6, "m": 1e6,
                    "thousand": 1e3, "k": 1e3}.get((m.group(2) or "").lower(), 1)
            best = max(best or 0, float(m.group(1).replace(",", "")) * mult)
        for m in _SPOKEN_MONEY_RE.finditer(str(text or "")):
            mult = 1e9 if m.group(2).lower() == "billion" else 1e6
            best = max(best or 0, float(m.group(1)) * mult)
    return best if best and best >= 1000 else None


def money_label(dollars):
    if dollars >= 1e6:
        return f"${dollars / 1e6:g}M"
    return f"${dollars / 1e3:g}K"


def mask_amounts(hook):
    """Hide money figures in the burned hook so the guess is not spoiled."""
    masked = _MONEY_RE.sub("$???", str(hook or ""))
    masked = _SPOKEN_MONEY_RE.sub("$???", masked)
    return " ".join(masked.split())


def _card(lines, start, end, margin_v=720, font_size=58):
    return {"lines": list(lines), "start": round(float(start), 2),
            "end": round(float(end), 2), "margin_v": int(margin_v),
            "font_size": int(font_size)}


def _plan_country_bracket(treatment, hook, evidence, source_title, duration, env):
    haystack = f"{hook} {evidence} {source_title}"
    if not _BRACKET_RE.search(haystack):
        return {"applied": False, "reason": "ineligible_source_not_beast_games"}
    raw = str(_env(env).get("DAILY_TEST_BRACKET_LINES", "")).strip()
    lines = ([s.strip() for s in raw.split("|") if s.strip()]
             if raw else list(_BRACKET_DEFAULT_LINES))
    dur = max(6.0, float(duration or 30))
    cards = [_card(lines, 0, dur, margin_v=720, font_size=54)]
    if dur >= 12:
        cards.append(_card(["DROP YOUR FLAG:", "WHO SURVIVES EP.6?"],
                           dur - 3.5, dur, margin_v=1080, font_size=64))
    return {
        "applied": True, "reason": None, "cards": cards,
        "caption_prompt": "Drop your flag — who survives Ep.6 tomorrow? 👇",
        "caption_prompt_id": "country_bracket_flag",
        "payload": {"bracket_lines": lines,
                    "bracket_source": "env_override" if raw else "research_2026-12-28"},
    }


def _plan_send_dilemma(treatment, hook, evidence, source_title, duration, env):
    haystack = f"{hook} {evidence} {source_title}"
    if not _DILEMMA_RE.search(haystack):
        return {"applied": False, "reason": "ineligible_no_dilemma_evidence"}
    amount = extract_amount_dollars(hook, evidence, source_title)
    take = f"A) TAKE {money_label(amount)}" if amount else "A) TAKE THE MONEY"
    dur = max(8.0, float(duration or 30))
    at = min(max(2.0, dur * 0.45), dur - 4.0)
    cards = [_card(["YOU DECIDE:", take, "B) KEEP GOING",
                    "SEND THIS TO THE FRIEND WHO'D TAKE A"],
                   at, at + 3.0, margin_v=720, font_size=60)]
    return {
        "applied": True, "reason": None, "cards": cards,
        "caption_prompt": "A or B? Send this to the friend who'd take A 👇",
        "caption_prompt_id": "send_dilemma_ab",
        # ASS-only batch: no true freeze-frame (that needs render_clip.py).
        # The card holds 3s over playing footage at the decision-ish point.
        "payload": {"dilemma_take": take, "card_at_sec": round(at, 2),
                    "freeze_applied": False},
    }


def _plan_guess_amount(treatment, hook, evidence, source_title, duration, env):
    amount = extract_amount_dollars(hook, evidence, source_title)
    if not amount:
        return {"applied": False, "reason": "ineligible_no_amount_evidence"}
    options = [amount * 0.5, amount, amount * 2]
    # Rotate so the correct answer is not always in the same slot; the
    # treatment bucket makes the rotation deterministic per clip.
    rot = treatment.get("bucket", 0) % 3
    options = options[rot:] + options[:rot]
    labels = [money_label(v) for v in options]
    dur = max(10.0, float(duration or 30))
    cards = []
    for i, n in enumerate((4, 3, 2, 1)):
        cards.append(_card(
            ["HOW MUCH IS AT STAKE?",
             f"1) {labels[0]}   2) {labels[1]}   3) {labels[2]}",
             f"GUESS IN {n}..."],
            float(i), float(i + 1), margin_v=720, font_size=60))
    cards.append(_card([f"ANSWER: {money_label(amount)}",
                        "COMMENT YOUR SCORE /1"],
                       4.0, min(7.0, dur), margin_v=720, font_size=64))
    return {
        "applied": True, "reason": None, "cards": cards,
        "caption_prompt": "Did you guess it before the reveal? Score /1 👇",
        "caption_prompt_id": "guess_amount_score",
        # Hook amount masked so the banner does not spoil the guess; the
        # spoken amount / on-screen source graphics can still reveal it
        # (no OCR blur in this batch) -- tagged, not hidden.
        "overlay_hook_override": mask_amounts(hook),
        "mask_stakes": True,
        "payload": {"amount_dollars": amount, "options": labels,
                    "answer_label": money_label(amount),
                    "blur_applied": False, "hook_masked": True},
    }


def _plan_blind_rank(treatment, hook, evidence, source_title, duration, env):
    """Blind-rank THIS moment 1-5; honest single-clip version (2027-01-04).

    The classic blind-ranking format ranks items sight-unseen across a
    sequence. A single clip cannot do that without fabricating other
    moments, so the commitment is reframed truthfully: lock a 1-5 rank
    for THIS moment before the payoff/end, then a mid-clip regret check
    ("still happy with your number?") and a closing comment prompt.
    No other moments, scores, or rankings are claimed anywhere on card,
    caption, or payload. Genre stays BEAST_MOMENT; this is only an
    additive card + caption prompt on the test arm.
    """
    if not str(hook or "").strip() and not str(evidence or "").strip() \
            and not str(source_title or "").strip():
        return {"applied": False, "reason": "ineligible_no_moment_evidence"}
    try:
        dur = float(duration) if duration is not None else 30.0
    except (TypeError, ValueError):
        dur = 30.0
    if dur < 12.0:
        # Too short to lock a rank, sit with it, and still comment:
        # render champion, tagged with this reason (never force the card).
        return {"applied": False, "reason": "ineligible_short_clip"}
    # Timeline (clip-relative, non-overlapping, inside the clip):
    #   opening lock-in 0-4s, regret check ~55%, closing prompt last 3.5s
    #   (closing only when it cannot collide with the regret card).
    regret_at = min(max(4.5, dur * 0.55), dur - 3.0)
    regret_end = min(regret_at + 3.0, dur)
    cards = [
        _card(["BLIND RANK THIS MOMENT",
               "1 = BEST    5 = WORST",
               "[1]  [2]  [3]  [4]  [5]",
               "LOCK YOUR NUMBER NOW"],
              0, 4.0, margin_v=720, font_size=58),
        _card(["STILL HAPPY WITH",
               "YOUR NUMBER?",
               "NO CHANGING IT NOW"],
              regret_at, regret_end, margin_v=720, font_size=60),
    ]
    closing_at = dur - 3.5
    if closing_at >= regret_end + 0.5:
        cards.append(_card(["COMMENT YOUR RANK 1-5",
                            "DID YOU REGRET IT?"],
                           closing_at, dur, margin_v=1080, font_size=60))
    return {
        "applied": True, "reason": None, "cards": cards,
        "caption_prompt": "Blind rank this moment 1-5 (1 = best). "
                          "Lock your number before the end - "
                          "no changing it 👇",
        "caption_prompt_id": "blind_rank_lock_number",
        "payload": {"rank_scale": [1, 5], "rank_1_is": "best",
                    "slots": [1, 2, 3, 4, 5],
                    "single_moment": True,
                    "compilation_applied": False,
                    "other_moments_claimed": False,
                    "lock_before_payoff": True,
                    "regret_check_at_sec": round(regret_at, 2),
                    "card_count": len(cards)},
    }


_PLANNERS = {
    "country_bracket": _plan_country_bracket,
    "blind_rank": _plan_blind_rank,
    "send_dilemma": _plan_send_dilemma,
    "guess_amount": _plan_guess_amount,
}


def build_plan(treatment, hook="", evidence="", source_title="",
               duration=None, env=None):
    """Render plan for one clip. Champion/killed/hook-only/ineligible slots
    all return applied=False with a logged reason and render as champion."""
    base = {"applied": False, "reason": None, "cards": [],
            "caption_prompt": None, "caption_prompt_id": None,
            "overlay_hook_override": None, "mask_stakes": False, "payload": {}}
    if not treatment or treatment.get("arm") != "test":
        base["reason"] = ("kill_switch" if treatment and treatment.get("kill_switch")
                          else "champion_arm")
        return base
    planner = _PLANNERS.get(treatment.get("feature_id"))
    if planner is None:
        base["reason"] = "hook_only_not_implemented"
        return base
    plan = planner(treatment, hook, evidence, source_title, duration, env)
    base.update(plan)
    return base
