"""Guards for the 2026-12-27 growth batch (cliffhanger / Arabic overlay /
stakes hook / question caption / source freshness). Everything offline."""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import build_captions  # noqa: E402
import clip_variants as cv  # noqa: E402
import find_source_video  # noqa: E402


def words(n=100, step=0.4):
    return [{"w": f"w{i}", "start": i * step, "end": i * step + step * 0.9}
            for i in range(n)]


class CohortTest(unittest.TestCase):
    def test_deterministic_same_clip_same_cohort(self):
        a = cv.clip_variant("vid123", 120.0)
        b = cv.clip_variant("vid123", 120.0)
        self.assertEqual(a, b)

    def test_cliffhanger_is_one_in_three(self):
        hits = sum(cv.clip_variant("vid", float(i * 37))["cliffhanger_cut"]
                   for i in range(300))
        self.assertTrue(70 <= hits <= 130, hits)  # ~33%, hash-spread

    def test_arabic_cohort_small_and_kill_switch(self):
        hits = sum(cv.clip_variant("vid", float(i * 37))["overlay_lang"] == "ar"
                   for i in range(300))
        self.assertTrue(30 <= hits <= 120, hits)  # ~25% default
        off = {"CLIP_ARABIC_OVERLAY_PCT": "0"}
        self.assertTrue(all(cv.clip_variant("vid", float(i), env=off)["overlay_lang"] == "en"
                            for i in range(50)))
        full = {"CLIP_ARABIC_OVERLAY_PCT": "100"}
        self.assertEqual(cv.clip_variant("vid", 1.0, env=full)["overlay_lang"], "ar")
        self.assertEqual(cv.arabic_overlay_pct({"CLIP_ARABIC_OVERLAY_PCT": "junk"}), 25)


class StakesHookTest(unittest.TestCase):
    def test_prefixes_money_stake_when_hook_has_no_number(self):
        hook = cv.stakes_hook("He Refused To Quit", "the prize is $5,000,000 today")
        self.assertEqual(hook, "$5M AT STAKE: He Refused To Quit")

    def test_spoken_money_and_no_invention(self):
        self.assertEqual(cv.extract_stakes("win 5 million dollars"), "$5M")
        self.assertIsNone(cv.extract_stakes("no money mentioned here"))
        self.assertEqual(cv.stakes_hook("He Refused To Quit", "nothing"),
                         "He Refused To Quit")

    def test_hook_with_number_untouched_and_length_capped(self):
        self.assertEqual(cv.stakes_hook("He Lost $1,000,000", "$5,000,000"),
                         "He Lost $1,000,000")
        long_hook = " ".join(["word"] * 30)
        self.assertLessEqual(len(cv.stakes_hook(long_hook, "$500,000")), 80)


class CliffhangerTest(unittest.TestCase):
    def test_cuts_before_payoff_on_word_boundary(self):
        ws = words()
        end = ws[-1]["end"]  # ~40s
        new_end = cv.cliffhanger_end(0.0, end, ws)
        self.assertIsNotNone(new_end)
        self.assertTrue(end - 6.0 <= new_end <= end - 2.5)
        self.assertGreaterEqual(new_end, 18.0)

    def test_prefers_non_sentence_end(self):
        ws = words()
        for w in ws[-15:]:
            w["w"] += "."
        ws[-10]["w"] = "wait"  # only non-sentence word in the cut window
        new_end = cv.cliffhanger_end(0.0, ws[-1]["end"], ws)
        self.assertEqual(new_end, round(ws[-10]["end"], 3))

    def test_short_clip_never_cut(self):
        self.assertIsNone(cv.cliffhanger_end(0.0, 20.0, words(50)))


class CaptionTest(unittest.TestCase):
    def test_question_prompt_and_exactly_three_niche_tags(self):
        caption = cv.build_caption(
            "He Refused To Quit",
            ["shorts", "youtubeshorts", "beastgames", "elimination", "mrbeast", "extra"],
            "vid", 10.0, evidence="beast games elimination")
        self.assertIn("?", caption)
        self.assertNotIn("#shorts", caption)
        self.assertNotIn("IB:", caption)
        tags = [t for t in caption.split() if t.startswith("#")]
        self.assertEqual(tags, ["#beastgames", "#elimination", "#mrbeast"])

    def test_fallback_fillers_still_three(self):
        tags = cv.niche_hashtags([], "He Won The Prize", "$5,000,000 prize")
        self.assertEqual(len(tags), 3)
        self.assertNotIn("shorts", tags)

    def test_arabic_caption_prompt(self):
        caption = cv.build_caption("He Refused", ["beastgames"], "vid", 3.0,
                                   overlay_lang="ar")
        self.assertTrue(build_captions.is_arabic(caption))


class ArabicOverlayTest(unittest.TestCase):
    def test_arabic_hook_carries_stakes(self):
        hook = cv.arabic_hook("Last One Standing Wins", "$5,000,000 prize")
        self.assertIn("$5M", hook)
        self.assertTrue(build_captions.is_arabic(hook))

    def test_ass_arabic_hook_plain_and_font_overridden(self):
        _, style = build_captions.load_style("competitor")
        ass, _ = build_captions.build_ass(
            words(20), style, True, hook=cv.arabic_hook("He Won", "$5,000,000"),
            total=20.0, hook_font="Noto Sans Arabic")
        hook_style = [l for l in ass.splitlines() if l.startswith("Style: Hook")][0]
        self.assertIn("Noto Sans Arabic", hook_style)
        hook_event = [l for l in ass.splitlines() if ",Hook," in l][0]
        self.assertNotIn("\\c&H", hook_event)  # no bidi-breaking colour tags
        self.assertTrue(build_captions.is_arabic(hook_event))


class FreshnessTest(unittest.TestCase):
    KW = find_source_video.DEFAULT_FRESHNESS_KEYWORDS

    def test_trending_title_outranks_channel_rank(self):
        cands = [(0, 0, {"title": "I Built 100 Wells"}),
                 (2, 0, {"title": "Beast Games: $5,000,000 Finale"})]
        ranked = find_source_video.rank_fresh_candidates(cands, self.KW)
        self.assertEqual(ranked[0][0], 2)

    def test_no_hits_keeps_old_order_and_deep_backlog_never_boosts(self):
        cands = [(1, 0, {"title": "Gaming Video"}), (0, 0, {"title": "Main Video"})]
        self.assertEqual(find_source_video.rank_fresh_candidates(cands, self.KW)[0][0], 0)
        deep = [(0, 0, {"title": "Main Video"}),
                (0, 50, {"title": "Beast Games Old Episode"})]
        self.assertEqual(find_source_video.rank_fresh_candidates(deep, self.KW)[0][1], 0)

    def test_empty_keywords_disable(self):
        self.assertEqual(find_source_video.freshness_score("Beast Games", []), 0)


if __name__ == "__main__":
    unittest.main()
