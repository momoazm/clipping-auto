"""Pick the most clip-worthy moments from a transcript using an LLM.

Pipeline role: turns the timestamped transcript from transcribe_video.py into a
short list of candidate Shorts. The LLM scores moments the way top clipping
accounts choose them: a strong hook in the first ~3 seconds, a self-contained
idea, emotional/surprising/controversial/actionable payload, and a length that
fits a Short.

The model only proposes approximate spans; we then SNAP each span to real word
boundaries from the transcript and clamp it to < 60 s so the cut lands cleanly.

LLM providers are tried best-first, exactly like extract_article.py. Only providers
with a configured key are called; each call has a bounded timeout, and a malformed or
too-short response falls through to the next configured provider. A whole-chain failure
surfaces instead of hanging the daily workflow until its job timeout.

Usage:
    python tools/select_clips.py [--transcript .tmp/transcript.json] [--count 3] \
        [--target-secs 35] [--max-secs 60] [--out .tmp/clips.json]

Prints JSON: {"provider","count","clips":[{...}]}  and writes the same clips to --out.
"""
import argparse
import json
import os
import re

from _common import load_env, emit, fail, tmp_path

SYSTEM = (
    "You are a world-class viral short-form editor who turns long videos into YouTube "
    "Shorts / TikToks. You think in terms of retention: the first 2 seconds decide whether "
    "the viewer swipes away, and completion rate is the #1 algorithm signal, so every clip "
    "must open on the single most scroll-stopping instant and never sag."
)

PROMPT_TMPL = """From the transcript below, choose the {count} BEST standalone clips for vertical Shorts.

The hook is the most important factor for virality. For each clip:
- MID-ACTION COLD OPEN: it MUST open mid-action / mid-reaction in the FIRST ~1.5 seconds —
  no setup, no slow intro, no "so basically", no host explaining the rules. Start ON the
  payoff/tension (a scream, an elimination, money changing hands), not the run-up to it.
  If the moment needs context, the title carries it, not the first seconds.
- The strongest hooks here are: a curiosity gap (a question the viewer needs answered), high
  stakes or a big number ("$1,000,000", "last person to leave"), a shocking/surprising turn,
  visible conflict or competition, or a raw emotional peak. Pick the moment with the most of these.
- PROVEN winners from our own accounts' performance data (2026-09-04 review):
  "15 Sea Bombs Surrounding His Yacht - What?" (500 views, 3.5x median, 57%
  retention), "80% of Kids Had Parasitic Worms—Until This Happened" (YT winner),
  "HOW DID MADA WIN THIS?!!!?" (545 views, 68x median, 57% retention). Hooks with
  a SPECIFIC number or stat, an open curiosity gap left hanging ("- What?",
  "...until this happened"), a shock/conflict verb (CRASHES/WIN/SCREAMS), and
  high-spectacle action that holds watch time. Prefer moments matching those
  patterns when scores are close.
- It must be a self-contained thought that makes sense with NO prior context.
- For comedy/MrBeast moments, include only enough setup to understand the joke (usually 0.75-1.5
  seconds), then keep the full reaction/punchline. Do not cut away at the first laugh or reveal.
- Cut cleanly: don't start mid-word. Normally end on a punchline/resolution; but flag
  "cliffhanger_candidate": true when the moment has a clear payoff beat that could be
  withheld (a reveal, elimination, or win/lose result in the final seconds) -- roughly
  1 in 3 clips will be cut abruptly just before that payoff to drive comments. Still
  return the FULL span including the payoff; the trim happens downstream.
- Target length about {target} seconds; HARD MAX {maxs} seconds. Shorter, tighter clips finish
  more often — prefer the tightest cut that still delivers the full moment; never exceed the max.
- Performance rule from the account's strongest Instagram posts: prefer a complete 28-45 second
  story when the payoff fits; use 50-60 seconds only when cutting it would remove the actual
  reveal. A specific action + consequence beats a generic reaction-only moment.
- Clips must not overlap each other.

For each clip also write:
- "hook": the verbatim opening line(s) the clip starts on.
- "suggested_title": a curiosity-driven title (<=80 chars) that makes the click feel mandatory —
  tease the payoff, don't spoil it. Put the main keyword (person, challenge, or prize) within
  the FIRST 40 characters so the title classifies with the spoken hook. STAKES NUMBER: if a
  money amount, player count, or time limit is spoken in the clip, that exact number MUST
  appear in the title (e.g. "$5,000,000", "100 players") -- never invent one.
- "emphasis_words": the 2-4 highest-impact words/numbers in the clip (drive caption pop + zoom).
- Titles must be factually grounded in the words actually spoken. Never reverse who acts or
  who benefits; if someone drops and the remaining players' odds improve, do not say quitting
  wins the prize.
- Also return "focus_mode": "action" when the payoff depends on someone moving, leaving,
  being eliminated, grabbing/building something, or a wider physical event; otherwise use
  "speaker".

The transcript is timestamped lines as [start-end] text (seconds):
{body}

Return ONLY a JSON object, no prose, no markdown fences, in exactly this shape:
{{"clips": [
  {{"start": <sec>, "end": <sec>, "hook": "<the opening line, verbatim-ish>",
    "reason": "<one short sentence why it'll perform>", "virality_score": <0-100 int>,
    "suggested_title": "<punchy factual <=80 char title>", "focus_mode": "action|speaker",
    "cliffhanger_candidate": true|false, "emphasis_words": ["word1","word2"]}}
]}}
Order the clips best-first by virality_score."""


def build_body(transcript, char_budget=24000):
    """Compact timestamped lines; prefer segments, fall back to grouping words."""
    segments = transcript.get("segments") or []
    if not segments and transcript.get("words"):
        # Group words into ~8s pseudo-segments so the model still gets timestamps.
        words, cur, seg_start = transcript["words"], [], None
        for w in words:
            if seg_start is None:
                seg_start = w["start"]
            cur.append(w["w"])
            if w["end"] - seg_start >= 8:
                segments.append({"start": seg_start, "end": w["end"], "text": " ".join(cur)})
                cur, seg_start = [], None
        if cur:
            segments.append({"start": seg_start, "end": words[-1]["end"], "text": " ".join(cur)})

    all_lines = [f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments]
    full = "\n".join(all_lines)
    if len(full) <= char_budget or len(all_lines) <= 1:
        return full
    # Too long: keep evenly-spaced segments so the model still sees the WHOLE
    # video (not just the first chunk) and can pick clips from anywhere.
    avg = len(full) / len(all_lines)
    keep = max(1, int(char_budget / avg))
    stride = max(1, len(all_lines) // keep)
    sampled = all_lines[::stride]
    return "\n".join(sampled)


def _strip_fences(text):
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.endswith("```"):
            t = t[: t.rfind("```")]
    # Grab the outermost JSON object if the model added stray prose.
    i, j = t.find("{"), t.rfind("}")
    return t[i : j + 1] if i != -1 and j != -1 else t


def _load_exclude_windows(path):
    """Load source-time spans that have already been published for this video."""
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if isinstance(raw, dict):
        raw = raw.get("windows", [])
    windows = []
    for item in raw if isinstance(raw, list) else []:
        try:
            start = float(item.get("start")) if isinstance(item, dict) else float(item[0])
            end = float(item.get("end")) if isinstance(item, dict) else float(item[1])
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if end > start:
            windows.append({"start": start, "end": end})
    return windows


def _overlaps_excluded(start, end, windows, padding=1.0):
    """Treat a one-second safety buffer around a published span as already used."""
    return any(start < w["end"] + padding and end > w["start"] - padding for w in windows)


ACTION_TERMS = re.compile(
    r"\b(?:drop(?:s|ped|ping)?|leave(?:s|d|aving)?|exit(?:s|ed|ing)?|"
    r"step(?:s|ped|ping)?|eliminat(?:e|ed|ion|ing)|officially\s+(?:out|off)|"
    r"fall(?:s|en|ing)?|run(?:s|ning)?|grab(?:s|bed|bing)?|build(?:s|ing)?|"
    r"retrieve(?:s|d|ing)?|rescue|remote|alarm|handcuff(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
ACTION_ANCHOR_TERMS = re.compile(
    r"\b(?:dropped|drops?|leav(?:e|es|ing|t)|exit(?:s|ed|ing)?|"
    r"step(?:s|ped|ping)?|eliminat(?:e|ed|ion|ing)|disqualif(?:y|ied|ication)|"
    r"removed?|officially|grab(?:s|bed|bing)?|retrieve(?:s|d|ing)?|"
    r"rescue(?:s|d|ing)?|remote|alarm(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)

HOOK_CONCRETE_TERMS = re.compile(
    r"\b(?:called\s+out|roast(?:ed|s|ing)?|cringe|rigged|caught|busted|exposed|"
    r"meltdown|rage|eliminat(?:ed|ion)|quit(?:s|ting)?|mansion|million|\$\s?\d+|"
    r"alarm|remote|handcuff(?:ed|s)?|rescue|last\s+one|wins?|los(?:es|t)|"
    r"step(?:ped)?\s+out|drops?|breaks?|falls?|fails?)\b",
    re.IGNORECASE,
)
GENERIC_HOOK_TERMS = re.compile(
    r"\b(?:wild|crazy|insane|epic|funny)\s+(?:moment|moments|reaction|reactions|clip|clips)|"
    r"top\s+moments?|best\s+moments?|see\s+what\s+happens?\b",
    re.IGNORECASE,
)


def hook_signal_score(title, hook, reason, clip_text, duration=None):
    """Return a deterministic quality signal for a concrete, self-contained hook."""
    evidence = " ".join(str(value or "") for value in (title, hook, reason, clip_text))
    score = 35
    score += min(30, len(HOOK_CONCRETE_TERMS.findall(evidence)) * 8)
    if re.search(r"\$\s?\d|\b(?:one|two|three|million|thousand)\b", evidence, re.IGNORECASE):
        score += 8
    if _infer_focus_mode(evidence) == "action":
        score += 10
    score -= min(24, len(GENERIC_HOOK_TERMS.findall(evidence)) * 8)
    try:
        seconds = float(duration)
        if 28 <= seconds <= 45:
            score += 7
        elif seconds > 50:
            score -= 6
    except (TypeError, ValueError):
        pass
    return max(0, min(100, int(score)))


def _clip_words_text(words, start, end):
    return " ".join(
        str(w.get("w", "")).strip()
        for w in words
        if w.get("end", 0) > start and w.get("start", 0) < end and w.get("w")
    ).strip()


def _infer_focus_mode(text):
    """Classify whether the visual payoff needs the physical event kept in frame."""
    return "action" if ACTION_TERMS.search(text or "") else "speaker"


def _find_action_anchor(words, start, end):
    """Return the last strong physical-event timestamp inside a selected span."""
    inside = [
        w for w in words
        if w.get("end", 0) > start and w.get("start", 0) < end and w.get("w")
    ]
    anchor = None
    for i, word in enumerate(inside):
        token = re.sub(r"[^a-z]", "", str(word.get("w", "")).lower())
        next_token = ""
        if i + 1 < len(inside):
            next_token = re.sub(r"[^a-z]", "", str(inside[i + 1].get("w", "")).lower())
        if ACTION_ANCHOR_TERMS.search(token) or (
            token == "officially" and next_token in {"out", "off"}
        ):
            anchor = float(word.get("start", start))
    return round(anchor, 3) if anchor is not None else None


# Titles that get the post itself removed: proven 2026-09-20 on the streamer channel
# (YouTube pulled the upload within minutes and Instagram refused processing when the
# title framed real-person violence). This is a mirror of run_daily.UNSAFE_TITLE_RE --
# keep the two patterns identical: run_daily hard-blocks a flagged clip from ever being
# published, and _safe_title below rewrites a flagged title BEFORE it can reach the
# metadata/hook card, so a rejected title never becomes the reason a good clip is dropped.
# Narrow by design: gaming hyperbole (kill feed, "I'm dead", knife/gun props) is NOT here.
UNSAFE_TITLE_RE = re.compile(
    r"\b(?:assault(?:s|ed|ing)?|murder(?:s|ed|ing)?|rape[sd]?|kidnap(?:s|ped|ping)?|"
    r"tortur(?:e|ed|ing)|suicid(?:e|al)|behead(?:s|ed|ing)?|strangl(?:e|es|ed|ing)?|"
    r"molest(?:s|ed|ing)?|stab(?:b)?(?:s|ed|ing)?|lynch(?:es|ed|ing)?|massacre[sd]?|"
    r"abduct(?:s|ed|ing)?|porn|hentai|nude|naked|erotic|bestiality|sex\s*tape)\b",
    re.IGNORECASE,
)


def _safe_title(raw_title, hook, clip_text):
    """FILTER the model title; only rewrite it when a screen actually rejects it.

    The selector sees transcript text, not video pixels. Two screens run here:
      1. the unsafe-title screen (UNSAFE_TITLE_RE, the 2026-09-20 removal incident) plus the
         reversed-agent claim the old sanitizer was built for ("who drops" evidence sold as
         "quitting wins");
      2. nothing else -- a title that clears both keeps the model's curiosity gap intact.

    The pre-2026-10-12 version rewrote EVERY title whose transcript mentioned an
    elimination, which is how a specific LLM title became the generic hook
    "Someone Is Officially Out!". The rewrite below is now the fallback path only.
    The spoken captions remain transcript-derived; this only controls the hook card and
    post metadata, and every path returns a non-empty string.
    """
    title = " ".join(str(raw_title or "").split()).strip()
    evidence = " ".join(str(v or "") for v in (hook, clip_text))
    low = evidence.lower()
    drop_odds = bool(re.search(r"\b(?:everyone\s+)?who\s+drops\b", low) and "odds" in low)
    reversed_agent = bool(
        drop_odds and re.search(r"\bquit(?:s|ting)?\b.*\bwin(?:s|ning)?\b", title.lower())
    )

    # Passes both screens -> keep the model's title (truncated at a WORD boundary, never a
    # blind character slice).
    if title and not UNSAFE_TITLE_RE.search(title) and not reversed_agent:
        if not title_quality_problem(title):
            return word_cut(title, 80)
        # The model returned a fragment ("the two. And even though the workouts..."): rebuild
        # from the words actually spoken inside the clip instead of shipping it.
        rebuilt = title_from_transcript(clip_text)
        if not title_quality_problem(rebuilt):
            return rebuilt

    # Rejected (or the model returned nothing): build the deterministic replacement from
    # the transcript evidence, the way the old always-on rewrite did.
    if drop_odds:
        title = "Someone Dropped - Now the Mansion Odds Improve!"
    elif re.search(r"\b(?:officially\s+)?(?:out|off|eliminated)\b", low):
        # Preserve an explicit survivor count when the transcript actually says one.
        count = re.search(
            r"\b(?:only\s+)?(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\s+people\b",
            low,
        )
        title = "Someone Is Officially Out!"
        if count:
            title = f"Someone Is Officially Out - Only {count.group(1)} People Remain!"

    # Never let the reversed-agent phrasing survive if the evidence says the odds improve
    # for everyone still competing.
    if drop_odds and re.search(r"\bquit(?:s|ting)?\b.*\bwin(?:s|ning)?\b", title.lower()):
        title = "Someone Dropped - Now the Mansion Odds Improve!"
    title = word_cut(title, 80)
    # Last line of defence: if the fallback itself still trips the unsafe screen, fall all
    # the way back to the neutral string rather than shipping an unsafe title.
    if UNSAFE_TITLE_RE.search(title) or title_quality_problem(title):
        rebuilt = title_from_transcript(clip_text)
        title = rebuilt if not title_quality_problem(rebuilt) else NEUTRAL_TITLE
    return title


# --- Title quality -------------------------------------------------------------
# The 2026-10-20 uploads shipped raw ASR fragments as the post title:
#   "the two. And even though the workouts were still grueling, they were startin"
#   "watching him be so consistent and work so I hard, have like a whole new vers"
# Both came from `deterministic_fallback`: hook = first 16 words, title = hook[:76]. A blind
# character slice cut the last word in half, and nothing between the selector and the upload
# ever checked that a title was a sentence. Everything below is deterministic and offline.

TERMINAL = (".", "!", "?", "…")
# Lowercase discourse markers that only make sense mid-story. `_LEADING_FILLER` is
# case-SENSITIVE on purpose: "But He Never Expected This." is a fine curiosity title, while
# "but he never expected this" is the middle of somebody's sentence. Cleaning the transcript
# (`_LEADING_FILLER_ANY`) strips them whatever the case.
_LEADING_FILLER = re.compile(
    r"^(?:and|but|so|then|also|plus|well|okay|ok|yeah|like|you know|i mean|basically|"
    r"actually|literally|right|now)\b[\s,:-]*")
_LEADING_FILLER_ANY = re.compile(_LEADING_FILLER.pattern, re.IGNORECASE)
_TRAILING_JUNK = re.compile(r"[\s,;:–—-]+$")
# A clause that opens on a subordinate conjunction reads as a continuation, not a title.
_SUBORDINATE_OPENER = re.compile(r"^(?:even\s+though|even\s+if|although|though|whereas)\b", re.I)
_HANGING_TAIL = re.compile(
    r"\s+(?:and|but|or|so|that|which|with|from|for|of|to|in|on|at|by|as|if|the|a|an|is|"
    r"was|were|have|has|had|will|would|can|could|you|your|we|they)\s*$", re.I)
_PART_LABEL = re.compile(r"\(\s*part\s*\d+\s*/\s*\d+\s*\)|\bpart\s*\d+\s*/\s*\d+\b", re.I)
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
    "ninety": 90,
}
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF]")
NEUTRAL_TITLE = "MrBeast Challenge Moment"


def _clean_text(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _punch_numbers(text):
    """'ten percent' -> '10%', 'one hundred and fifty thousand dollars' -> '$150,000'.

    Competitor clip titles lead with a concrete number; ASR writes it out in words."""
    def percent(match):
        word = match.group(1).lower()
        return f"{_NUMBER_WORDS.get(word, word)}%"

    text = re.sub(
        r"\b(" + "|".join(_NUMBER_WORDS) + r"|\d+)\s+percent\b", percent, text,
        flags=re.IGNORECASE)

    def words_to_number(phrase):
        total, current = 0, 0
        for token in phrase.lower().replace("-", " ").split():
            if token in _NUMBER_WORDS:
                current += _NUMBER_WORDS[token]
            elif token == "hundred":
                current = (current or 1) * 100
            elif token in {"thousand", "million", "billion"}:
                total += (current or 1) * {"thousand": 1_000, "million": 1_000_000,
                                           "billion": 1_000_000_000}[token]
                current = 0
            elif token == "and":
                continue
            else:
                return None
        return total + current

    def money(match):
        value = words_to_number(match.group(1))
        return f"${value:,}" if value else match.group(0)

    number_words = "|".join(_NUMBER_WORDS)
    return re.sub(
        r"\b((?:(?:" + number_words + r"|hundred|and|thousand|million|billion)\s+){1,7})"
        r"dollars?\b", money, text, flags=re.IGNORECASE)


def word_cut(text, max_len=70, finish=False):
    """Hard cap at a WORD boundary -- never `[:76]` mid-word.

    `finish=True` closes the clause with terminal punctuation (used when building a title);
    the default leaves an already-complete title exactly as the model wrote it.
    """
    text = _clean_text(text)
    if len(text) <= max_len:
        if finish and text and text[-1] not in TERMINAL:
            return text + "."
        return text
    cut = text[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    if not cut:
        return NEUTRAL_TITLE
    if finish and cut[-1] not in TERMINAL:
        return cut + "."
    return cut


def sentence_candidates(text):
    """Split a transcript blob into standalone, capitalised, punctuated sentences."""
    blob = _clean_text(text).replace("’", "'").replace("“", '"').replace("”", '"')
    out = []
    for part in re.split(r"(?<=[.!?])\s+", blob):
        sentence = _clean_text(part)
        for _ in range(3):
            stripped = _LEADING_FILLER_ANY.sub("", sentence)
            if stripped == sentence:
                break
            sentence = stripped
        sentence = _HANGING_TAIL.sub("", _TRAILING_JUNK.sub("", sentence)).strip(" \"'")
        if len(sentence) < 16 or _SUBORDINATE_OPENER.match(sentence):
            continue
        sentence = _punch_numbers(sentence)
        match = re.search(r"[A-Za-z]", sentence)
        if match:                       # capitalise without touching names/acronyms
            index = match.start()
            sentence = sentence[:index] + sentence[index].upper() + sentence[index + 1:]
        if sentence[-1] not in TERMINAL:
            sentence += "."
        if len(sentence) > 84:
            # Long ASR sentences are usually several clauses; keep the strongest clause that
            # actually fits instead of dropping real evidence (the money is often mid-sentence).
            clauses = [_clean_text(c) for c in
                       re.split(r"\s+(?:and|but|because|so|which|that|then)\s+", sentence,
                                flags=re.IGNORECASE)]
            clauses = [c for c in clauses if len(c) >= 16]
            if not clauses:
                continue
            best = max(clauses, key=lambda c: (bool(re.search(r"[$%]|\d", c)),
                                               _title_score(c)))
            sentence = best if best[-1] in TERMINAL else best + "."
        out.append(sentence)
    return out


def _title_score(title):
    score = 0
    score += min(30, len(HOOK_CONCRETE_TERMS.findall(title)) * 8)
    if re.search(r"\$\s?\d|\b\d{1,3}%", title):
        score += 8
    if 28 <= len(title) <= 70:
        score += 10
    elif len(title) <= 80:
        score += 4
    if title.endswith("?"):
        score += 3
    if re.match(r"^(?:he|she|they|this|that|the|why|how|what)\b", title, re.I):
        score += 2
    # A clause that opens on a subordinate/prepositional phrase reads as a continuation.
    if re.match(r"^(?:and|but|so|because|although|though|when|if|while|with|for|from|"
                r"after|before|as|that|which)\b", title, re.I):
        score -= 6
    return score


def _finish_clause(text, max_len=70):
    """One raw clause -> a capitalised, punctuated, word-boundary-safe title (or '')."""
    clause = _clean_text(text).strip(" ,;:-")
    if not clause:
        return ""
    if re.search(r"[.!?]\s+\S", clause):
        # Still two sentences: keep the last one, which is the clause that lands the point.
        clause = _clean_text(re.split(r"(?<=[.!?])\s+", clause)[-1])
    clause = word_cut(clause, max_len)
    # Trim AFTER the cut too: a cut can leave a hanging connector ("...it was easy but").
    clause = _HANGING_TAIL.sub("", clause).strip(" ,;:-")
    if not clause:
        return ""
    match = re.search(r"[A-Za-z]", clause)
    if match:                       # capitalise without touching names/acronyms
        index = match.start()
        clause = clause[:index] + clause[index].upper() + clause[index + 1:]
    if clause[-1] not in TERMINAL:
        clause += "."
    if len(clause) < 16 or _SUBORDINATE_OPENER.match(clause):
        return ""
    return clause


def title_from_transcript(text, max_len=70):
    """A complete, standalone post title built from the clip's own words.

    Never cuts mid-word, never returns a lowercase ASR fragment, never invents a claim."""
    prepared = [_finish_clause(c, max_len) for c in sentence_candidates(text)]
    prepared = [c for c in prepared if c]
    if prepared:
        return max(prepared, key=_title_score)
    # No sentence boundary at all (a reaction clip): keep the strongest clause that fits and
    # finish it, which still reads as a sentence.
    blob = _clean_text(text)
    if not blob:
        return NEUTRAL_TITLE
    for _ in range(3):
        stripped = _LEADING_FILLER_ANY.sub("", blob)
        if stripped == blob:
            break
        blob = stripped
    blob = _punch_numbers(blob)
    clauses = [c for c in re.split(
        r"\s+(?:and|but|because|so|which|that|then)\s+", blob, flags=re.IGNORECASE) if c]
    for clause in sorted(clauses or [blob], key=len, reverse=True):
        finished = _finish_clause(clause, max_len)
        if finished:
            return finished
    return NEUTRAL_TITLE


def title_quality_problem(title):
    """Return a reason string if `title` would ship as an ASR fragment, else None."""
    text = _clean_text(title)
    if not text:
        return "empty"
    if len(text) < 16:
        return "too short"
    if len(text) > 84:
        return "too long"
    if "#" in text or _EMOJI.search(text):
        return "hashtag or emoji"
    if _PART_LABEL.search(text):
        return "part label"
    if len(text.split()) > 16:
        return "too many words for one title"
    if _LEADING_FILLER.match(text):
        return "starts with a filler word"
    if text[0].islower():
        # The exact shipped bug: the title starts mid-sentence because the slice began there.
        return "starts lowercase (mid-sentence fragment)"
    if _SUBORDINATE_OPENER.match(text):
        return "starts with a subordinate clause (fragment)"
    if text[-1] not in TERMINAL and _HANGING_TAIL.search(text):
        # The other shipped bug: a blind character slice left "...wanted fifty thousand for".
        return "ends on a hanging connector (truncated)"
    if re.search(r"[.!?]\s+\S", text):
        return "multiple sentences"
    return None


# --- provider chain (OpenAI-compatible + Gemini + Groq SDK) ----------------

def _provider_timeout():
    """Return a bounded per-provider timeout so one dead API cannot stall the chain."""
    try:
        return max(15.0, min(90.0, float(os.environ.get("CLIP_PROVIDER_TIMEOUT_SEC", "45"))))
    except (TypeError, ValueError):
        return 45.0


def _provider_configured(name):
    """Avoid spending timeout budget on providers whose secrets are not present in CI."""
    if name.startswith("openrouter-"):
        return bool(os.environ.get("OPENROUTER_API_KEY"))
    if name == "zhipu":
        return bool(os.environ.get("ZHIPU_API_KEY"))
    if name == "groq":
        return bool(os.environ.get("GROQ_API_KEY"))
    if name == "cerebras":
        return bool(os.environ.get("CEREBRAS_API_KEY"))
    if name == "gemini":
        return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    if name == "mistral":
        return bool(os.environ.get("MISTRAL_API_KEY"))
    return True

def _chat_groq(prompt):
    from groq import Groq
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    client = Groq(api_key=key, timeout=_provider_timeout(), max_retries=0)
    try:
        max_tokens = max(1200, min(4000, int(os.environ.get("CLIP_MAX_OUTPUT_TOKENS", "1600"))))
    except (TypeError, ValueError):
        max_tokens = 1600
    r = client.chat.completions.create(
        model=os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        temperature=0.5,
        response_format={"type": "json_object"},
        max_tokens=max_tokens,
    )
    return r.choices[0].message.content


def _chat_openai_compatible(prompt, base_url, key_env, default_model, model_env, extra_headers=None):
    import httpx
    key = os.environ.get(key_env)
    if not key:
        raise RuntimeError(f"{key_env} not set")
    headers = {"Authorization": f"Bearer {key}"}
    if extra_headers:
        headers.update(extra_headers)
    resp = httpx.post(
        f"{base_url}/chat/completions",
        headers=headers,
        json={
            "model": os.environ.get(model_env, default_model),
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            "temperature": 0.5,
        },
        timeout=_provider_timeout(),
    )
    resp.raise_for_status()
    out = (resp.json()["choices"][0]["message"]["content"] or "").strip()
    if not out:
        raise RuntimeError(f"{key_env} returned empty content")
    return out


def _chat_gemini(prompt):
    import httpx
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    model = os.environ.get("GEMINI_TEXT_MODEL", "gemini-2.5-flash")
    resp = httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        params={"key": key},
        json={"contents": [{"parts": [{"text": SYSTEM + "\n\n" + prompt}]}]},
        timeout=_provider_timeout(),
    )
    resp.raise_for_status()
    parts = resp.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
    out = "".join(p.get("text", "") for p in parts).strip()
    if not out:
        raise RuntimeError("Gemini returned no text")
    return out


def _chat_cerebras(prompt):
    return _chat_openai_compatible(prompt, "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", "gpt-oss-120b", "CEREBRAS_MODEL")


def _chat_mistral(prompt):
    return _chat_openai_compatible(prompt, "https://api.mistral.ai/v1", "MISTRAL_API_KEY", "mistral-small-latest", "MISTRAL_MODEL")


def _chat_openrouter_nemotron(prompt):
    return _chat_openai_compatible(prompt, "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "nvidia/nemotron-3-ultra-550b-a55b:free", "OPENROUTER_MODEL")


def _chat_openrouter_qwen_coder(prompt):
    return _chat_openai_compatible(prompt, "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "qwen/qwen3-coder:free", "OPENROUTER_MODEL_2")


def _chat_zhipu(prompt):
    base = os.environ.get("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
    return _chat_openai_compatible(prompt, base, "ZHIPU_API_KEY", "glm-4.7-flash", "ZHIPU_MODEL")


# Accuracy-first order (Artificial Analysis index, 2026-07-10): Nemotron 3 Ultra (38,
# best model with a live :free route — Kimi/DeepSeek :free are gone) -> Qwen3 Coder ->
# GLM-4.7-Flash (Zhipu, permanently free; skipped until ZHIPU_API_KEY exists) ->
# gpt-oss-120b on Groq/Cerebras (fast, big quotas) -> tail.
# OpenRouter :free = 50 req/day (1000/day after a one-time $10 top-up); when the cap
# trips the first two links fail fast and Groq takes over.
# Try providers with the best observed reliability first. Every provider is optional and
# bounded; deterministic_fallback keeps a run usable when all configured models are down.
CHAIN = (
    ("cerebras", _chat_cerebras),
    ("groq", _chat_groq),
    ("openrouter-nemotron", _chat_openrouter_nemotron),
    ("openrouter-qwen-coder", _chat_openrouter_qwen_coder),
    ("zhipu", _chat_zhipu),
    ("gemini", _chat_gemini),
    ("mistral", _chat_mistral),
)


def snap_to_words(words, start, end, target_secs, max_secs, min_secs=20):
    """Snap a span to clean word/sentence boundaries and clamp to the Short limit.

    LLMs often return only the timestamp of a hook even when the transcript shows a longer
    payoff. The old expansion picked an arbitrary word near ``target_secs``, which could cut a
    MrBeast reveal mid-sentence. When expansion is needed, prefer the nearest spoken sentence
    boundary; otherwise use the nearest word as a safe fallback.
    """
    if not words:
        return start, end
    start_w = min(words, key=lambda w: abs(w["start"] - start))
    # Mid-action cold open (2026-12-27): only a breath of lead-in (0.3s, was 0.85s) so the
    # clip starts ON the action/reaction, not on the setup before it. Still prevents a
    # hard cut clipping the first word's attack.
    s = max(0.0, start_w["start"] - 0.3)

    desired = end - s
    if desired < min_secs:        # model gave a degenerate/near-zero span
        desired = target_secs
    desired = min(desired, max_secs)
    target_end = s + desired

    end_candidates = [w for w in words if w["end"] > s]
    sentence_candidates = [
        w for w in end_candidates
        if w["end"] >= s + min_secs
        and w["end"] <= s + max_secs
        and str(w.get("w", "")).rstrip().endswith((".", "!", "?", "…"))
    ]
    # Only use a sentence boundary for the synthetic expansion. If the model supplied a
    # meaningful longer end, preserving that chosen payoff is more important than re-cutting it.
    if (end - s) < min_secs and sentence_candidates:
        end_w = min(sentence_candidates, key=lambda w: abs(w["end"] - target_end))
    else:
        end_w = min(end_candidates or words, key=lambda w: abs(w["end"] - target_end))
    e = end_w["end"]

    if e - s > max_secs:          # hard cap: trim to last word that fits
        fit = [w for w in words if w["start"] >= s and w["end"] <= s + max_secs]
        e = fit[-1]["end"] if fit else s + max_secs
    if e - s < min_secs:          # never emit a sub-second "clip"
        # Preserve a chosen sentence boundary that already lands after the target; the old
        # `min(...)` could move it backwards and cut the final punctuation off again.
        e = max(e, min(s + target_secs, words[-1]["end"]))
    return round(s, 3), round(e, 3)


def deterministic_fallback(words, count, target_secs, max_secs, excluded_windows):
    """Choose evenly distributed transcript windows when every LLM is unavailable.

    This is deliberately a last-resort quality floor, not a replacement for the provider
    chain. It keeps a run from failing solely because an external model timed out, while
    still enforcing the same source-window and clip-overlap exclusions as LLM selections.
    """
    if not words or count <= 0:
        return []
    total_end = max(float(words[-1].get("end", 0) or 0), float(target_secs))
    ideal_anchors = [total_end * (i + 1) / (count + 1) for i in range(count)]
    offsets = [0.0, -90.0, 90.0, -180.0, 180.0, -270.0, 270.0, -360.0, 360.0]

    def make_candidate(anchor):
        start, end = snap_to_words(
            words, anchor - target_secs / 2, anchor + target_secs / 2,
            target_secs, max_secs,
        )
        if _overlaps_excluded(start, end, excluded_windows):
            return None
        return start, end

    selected = []
    for ideal in ideal_anchors:
        for offset in offsets:
            candidate = make_candidate(max(0.0, min(total_end, ideal + offset)))
            if not candidate:
                continue
            start, end = candidate
            if any(start < other["end"] and end > other["start"] for other in selected):
                continue
            selected.append({"start": start, "end": end})
            break

    # If an exclusion window consumed an ideal slot, scan the remainder of the source for
    # another clean window rather than returning fewer than the requested clips.
    if len(selected) < count:
        step = max(8.0, target_secs * 0.75)
        anchor = target_secs / 2
        while anchor <= total_end and len(selected) < count:
            candidate = make_candidate(anchor)
            if candidate:
                start, end = candidate
                if not any(start < other["end"] and end > other["start"] for other in selected):
                    selected.append({"start": start, "end": end})
            anchor += step

    selected.sort(key=lambda item: item["start"])
    result = []
    for item in selected[:count]:
        text = " ".join(
            str(word.get("w", "")).strip()
            for word in words
            if word.get("start", 0) >= item["start"] and word.get("end", 0) <= item["end"]
        ).strip()
        hook = " ".join(text.split()[:16])
        # The title is NOT the hook: the hook is the first words spoken (a fragment by
        # definition), the title must read as a complete sentence. `_safe_title` runs the
        # quality screen on both, so a fragment can never reach the uploader.
        candidate_title = title_from_transcript(text)
        if title_quality_problem(candidate_title):
            candidate_title = hook
        result.append({
            "start": item["start"],
            "end": item["end"],
            "duration": round(item["end"] - item["start"], 3),
            "hook": hook,
            "reason": "Evenly distributed transcript fallback after LLM provider timeouts.",
            "virality_score": 0,
            "suggested_title": _safe_title(candidate_title, hook, text),
            "focus_mode": _infer_focus_mode(text),
            "action_anchor": _find_action_anchor(words, item["start"], item["end"]),
            "hook_signal_score": hook_signal_score(hook, hook, "", text,
                                                    item["end"] - item["start"]),
            "emphasis_words": [],
        })
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--transcript", default=None)
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--candidate-count", type=int, default=None,
                        help="Keep this many text candidates for the later visual ranker")
    parser.add_argument("--target-secs", type=int, default=35)
    parser.add_argument("--max-secs", type=int, default=60)
    parser.add_argument("--exclude-windows", default=None,
                        help="JSON file containing previously published source spans")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    load_env()
    tpath = args.transcript or tmp_path("transcript.json")
    out_path = args.out or tmp_path("clips.json")

    if not os.path.isfile(tpath):
        fail(f"Transcript not found: {tpath}. Run transcribe_video.py first.")
        return
    with open(tpath, "r", encoding="utf-8") as f:
        transcript = json.load(f)

    words = transcript.get("words") or []
    excluded_windows = _load_exclude_windows(args.exclude_windows)
    try:
        text_budget = max(8000, min(24000, int(os.environ.get("CLIP_TEXT_CHAR_BUDGET", "12000"))))
    except (TypeError, ValueError):
        text_budget = 12000
    body = build_body(transcript, char_budget=text_budget)
    if not body.strip():
        fail("Transcript has no usable text/timestamps.", transcript=tpath)
        return

    candidate_target = max(args.count, args.candidate_count or args.count)
    # Ask for a small buffer of candidates. The best six can overlap in a long transcript;
    # collecting extra ranked options lets the non-overlap pass fill the requested six slots
    # without accepting weaker moments or cutting a winner in half.
    # Ask for extra candidates when old spans must be removed after the provider responds.
    # Keep the request inside Groq's rolling token budget even when a continuation run has
    # many old spans to exclude. Extra candidates are useful, but a huge candidate list makes
    # the JSON response itself exceed the provider TPM limit before selection can begin.
    candidate_request_count = max(
        candidate_target,
        args.count + min(max(3, args.count // 2) + len(excluded_windows), 3),
    )
    prompt = PROMPT_TMPL.format(
        count=candidate_request_count, target=args.target_secs, maxs=args.max_secs, body=body)
    if excluded_windows:
        spans = ", ".join(f"{w['start']:.1f}-{w['end']:.1f}s" for w in excluded_windows)
        prompt += (
            "\n\nPreviously published source spans (seconds): " + spans +
            "\nDo not select or overlap any of these spans; choose genuinely different moments "
            "elsewhere in the source."
        )

    configured_chain = tuple((name, fn) for name, fn in CHAIN if _provider_configured(name))
    if not configured_chain:
        fail("No LLM provider is configured for clip selection.",
             expected_keys=["GROQ_API_KEY", "GEMINI_API_KEY"])
        return

    # MrBeast runs require multiple clips. If a provider returns malformed JSON or fewer than
    # two candidates, try the next configured provider rather than letting run_daily spend the
    # remaining source-attempt budget on an unusable response.
    minimum_candidates = min(args.count, 2)
    candidates, provider, errors = None, None, {}
    for name, fn in configured_chain:
        try:
            raw = fn(prompt)
            data = json.loads(_strip_fences(raw))
            parsed = data["clips"] if isinstance(data, dict) else data
            if not isinstance(parsed, list) or len(parsed) < minimum_candidates:
                raise RuntimeError(
                    f"provider returned {len(parsed) if isinstance(parsed, list) else 0} usable "
                    f"candidates; need at least {minimum_candidates}"
                )
            candidates, provider = parsed, name
            break
        except Exception as e:
            errors[name] = str(e)
            continue
    if candidates is None:
        fallback = deterministic_fallback(
            words, candidate_target, args.target_secs, args.max_secs, excluded_windows,
        )
        if len(fallback) < args.count:
            fail("All configured LLM providers failed and the transcript fallback could not fill "
                 f"{args.count} non-overlapping clips.", provider_errors=errors,
                 fallback_count=len(fallback))
            return
        payload = {"provider": "deterministic-fallback", "count": len(fallback),
                   "target_count": args.count, "candidate_target": candidate_target,
                   "candidates_requested": candidate_request_count,
                   "clips": fallback, "provider_errors": errors,
                   "note": "LLM providers unavailable; evenly distributed transcript windows used."}
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        emit(payload)
        return

    clips = []
    for c in candidates:
        try:
            s, e = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            continue
        s, e = snap_to_words(words, s, e, args.target_secs, args.max_secs)
        if _overlaps_excluded(s, e, excluded_windows):
            continue
        clip_text = _clip_words_text(words, s, e)
        hook = c.get("hook", "")
        reason = c.get("reason", "")
        title = _safe_title(c.get("suggested_title", ""), hook, clip_text)
        focus_text = " ".join(str(v or "") for v in (hook, reason, clip_text, title))
        requested_focus = str(c.get("focus_mode", "")).strip().lower()
        focus_mode = requested_focus if requested_focus in {"action", "speaker"} else "speaker"
        # Transcript evidence wins over an LLM's missing/incorrect visual label. A physical
        # event needs the action-aware crop even if the model forgot to return focus_mode.
        if _infer_focus_mode(focus_text) == "action":
            focus_mode = "action"
        action_anchor = _find_action_anchor(words, s, e) if focus_mode == "action" else None
        signal_score = hook_signal_score(title, hook, reason, clip_text, e - s)
        clips.append({
            "start": s,
            "end": e,
            "duration": round(e - s, 3),
            "hook": hook,
            "reason": reason,
            "virality_score": c.get("virality_score"),
            "hook_signal_score": signal_score,
            "suggested_title": title,
            "focus_mode": focus_mode,
            "action_anchor": action_anchor,
            "emphasis_words": c.get("emphasis_words", []),
            "cliffhanger_candidate": bool(c.get("cliffhanger_candidate")),
        })

    # Drop overlaps (keep higher score / earlier), sort best-first.
    def selection_key(item):
        try:
            model_score = float(item.get("virality_score") or 0)
        except (TypeError, ValueError):
            model_score = 0.0
        # Preserve the model's judgement while preventing a generic high score from hiding a
        # concrete action/consequence hook. The deterministic signal is deliberately a tie-break-
        # sized component, not a replacement for the provider.
        combined = model_score * 0.75 + float(item.get("hook_signal_score") or 0) * 0.25
        return (-combined, item["start"])

    clips.sort(key=selection_key)
    kept = []
    for c in clips:
        if all(c["end"] <= k["start"] or c["start"] >= k["end"] for k in kept):
            kept.append(c)
    kept = kept[: candidate_target]

    payload = {"provider": provider, "count": len(kept),
               "target_count": args.count, "candidate_target": candidate_target,
               "candidates_requested": candidate_request_count,
               "clips": kept}
    if provider != "groq":
        payload["note"] = f"Primary failed; used {provider}."
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    emit(payload)


if __name__ == "__main__":
    main()
