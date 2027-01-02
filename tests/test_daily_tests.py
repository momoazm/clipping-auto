"""Guards for the 2026-12-28 daily-tests batch (@mrbeasteg).

Calendar Dec 29-Jan 4, champion control slot pattern, kill-switch
precedence, Day 1/4/6 card plans, hooks-only days, voiceover flagged off,
ASS card rendering, caption prompt override/kills. Everything offline.
"""
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import build_captions  # noqa: E402
import clip_variants as cv  # noqa: E402
import daily_tests as dt  # noqa: E402


def assign(date, slot=0, env=None, source="vid123", start=120.0):
    return dt.resolve_assignment(slot, source, start, env=env or {},
                                 date_iso=date)


def plan_for(date, hook="", evidence="", title="", duration=35.0, env=None,
             slot=0):
    t = assign(date, slot=slot, env=env)
    return t, dt.build_plan(t, hook=hook, evidence=evidence,
                            source_title=title, duration=duration,
                            env=env or {})


class CalendarTest(unittest.TestCase):
    def test_calendar_dec29_jan4(self):
        expected = {
            "2026-12-29": ("country_bracket", "mrbeast_1229_country_bracket", "tue"),
            "2026-12-30": ("rps_odds", "mrbeast_1230_rps_odds", "wed"),
            "2026-12-31": ("blind_rank", "mrbeast_1231_blind_rank", "thu"),
            "2027-01-01": ("send_dilemma", "mrbeast_0101_send_dilemma", "fri"),
            "2027-01-02": ("voiceover_verdict", "mrbeast_0102_voiceover_verdict", "sat"),
            "2027-01-03": ("guess_amount", "mrbeast_0103_guess_amount", "sun"),
            "2027-01-04": ("blind_rank", "mrbeast_0104_blind_rank", "mon"),
        }
        for date, (feature, variant, weekday) in expected.items():
            t = assign(date)
            self.assertEqual(t["feature_id"], feature, date)
            self.assertEqual(t["variant"], variant, date)
            self.assertEqual(t["weekday"], weekday, date)
            self.assertEqual(t["champion_id"], "champion-2026-12-27")
            self.assertEqual(t["experiment_date"], date)

    def test_outside_calendar_is_champion_only(self):
        t = assign("2027-01-05")
        self.assertIsNone(t["feature_id"])
        self.assertIsNone(t["variant"])
        self.assertEqual(t["arm"], "champion")

    def test_registry_mirror_matches_calendar(self):
        cfg = json.loads((REPO / "config" / "experiments.json").read_text())
        self.assertEqual(cfg["calendar"], dt.CALENDAR)
        self.assertEqual({f["feature_id"] for f in cfg["features"]},
                         set(dt.FEATURES))
        for f in cfg["features"]:
            self.assertEqual(f["implemented"],
                             dt.FEATURES[f["feature_id"]]["implemented"])


class AssignmentTest(unittest.TestCase):
    def test_slot_pattern_test_champion_interleaved(self):
        arms = [assign("2026-12-29", slot=i)["arm"] for i in range(6)]
        self.assertEqual(arms, ["test", "champion"] * 3)
        # Prefix property: fewer clips still start with a test slot and
        # interleave (never all-test then all-champion).
        self.assertEqual([assign("2026-12-29", slot=i)["arm"]
                          for i in range(3)],
                         ["test", "champion", "test"])

    def test_deterministic_same_inputs_same_assignment(self):
        self.assertEqual(assign("2027-01-01", slot=2),
                         assign("2027-01-01", slot=2))

    def test_master_kill_all_champion_still_tagged(self):
        t = assign("2026-12-29", slot=0, env={"DAILY_TESTS_ENABLED": "0"})
        self.assertEqual(t["arm"], "champion")
        self.assertIsNone(t["feature_id"])
        self.assertEqual(t["kill_switch"], "DAILY_TESTS_ENABLED")
        self.assertEqual(t["experiment_date"], "2026-12-29")

    def test_disabled_list_beats_override(self):
        env = {"DAILY_TEST_FEATURE": "guess_amount",
               "DAILY_TEST_DISABLED_FEATURES": "country_bracket,guess_amount"}
        t = assign("2026-12-29", slot=0, env=env)
        self.assertEqual(t["feature_id"], "guess_amount")
        self.assertEqual(t["arm"], "champion")
        self.assertEqual(t["kill_switch"], "DAILY_TEST_DISABLED_FEATURES")

    def test_feature_override_for_manual_audition(self):
        t = assign("2026-12-29", slot=0,
                   env={"DAILY_TEST_FEATURE": "send_dilemma"})
        self.assertEqual(t["feature_id"], "send_dilemma")
        self.assertEqual(t["variant"], "mrbeast_1229_send_dilemma")
        self.assertEqual(t["assignment"], "override")
        self.assertEqual(t["arm"], "test")

    def test_arm_pct_override_and_control_missing(self):
        t = assign("2026-12-29", slot=1, env={"DAILY_TEST_ARM_PCT": "100"})
        self.assertEqual(t["arm"], "test")
        self.assertTrue(t["control_missing"])
        t = assign("2026-12-29", slot=0, env={"DAILY_TEST_ARM_PCT": "0"})
        self.assertEqual(t["arm"], "champion")
        self.assertFalse(t["control_missing"])

    def test_voiceover_flagged_off_by_default(self):
        # voiceover_verdict was gated OFF on its 2027-01-02 calendar slot
        # (hook-only, renders champion) and is unscheduled after that.
        self.assertEqual(dt.CALENDAR["2027-01-02"], "voiceover_verdict")
        ov = {"DAILY_TEST_FEATURE": "voiceover_verdict"}
        t = assign("2027-01-02", slot=0, env=ov)
        self.assertEqual(t["feature_id"], "voiceover_verdict")
        self.assertEqual(t["arm"], "champion")
        self.assertEqual(t["kill_switch"], "DAILY_TEST_VOICEOVER_ENABLED")
        self.assertEqual(t["feature_status"], "flagged_off")
        # One opt-in alone is not enough (AI-label ack also required).
        t = assign("2027-01-02", slot=0,
                   env={**ov, "DAILY_TEST_VOICEOVER_ENABLED": "1"})
        self.assertEqual(t["arm"], "champion")
        # Both opt-ins: reaches test slot but is still hook-only this batch.
        env = {**ov, "DAILY_TEST_VOICEOVER_ENABLED": "1",
               "DAILY_TEST_AI_LABEL_ACK": "1"}
        t, plan = plan_for("2027-01-02", hook="Smartest move", env=env)
        self.assertEqual(t["arm"], "test")
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "hook_only_not_implemented")

    def test_experiment_date_cairo_and_pin(self):
        import datetime
        # 22:30 UTC Dec 28 = 00:30 Cairo Dec 29.
        now = datetime.datetime(2026, 12, 28, 22, 30,
                                tzinfo=datetime.timezone.utc)
        self.assertEqual(dt.experiment_date({}, now=now), "2026-12-29")
        self.assertEqual(
            dt.experiment_date({"DAILY_TEST_DATE": "2027-01-03"}, now=now),
            "2027-01-03")
        # Bad pin falls through instead of breaking the run.
        self.assertEqual(
            dt.experiment_date({"DAILY_TEST_DATE": "junk"}, now=now),
            "2026-12-29")


class Day1CountryBracketTest(unittest.TestCase):
    def test_applies_on_beast_games_evidence(self):
        _, plan = plan_for(
            "2026-12-29", hook="He got eliminated",
            evidence="beast games elimination", title="Beast Games Ep 5")
        self.assertTrue(plan["applied"])
        self.assertEqual(plan["caption_prompt_id"], "country_bracket_flag")
        self.assertIn("flag", plan["caption_prompt"].lower())
        lines = " ".join(plan["cards"][0]["lines"])
        self.assertIn("EGYPT OUT", lines)       # honest: Egypt is out
        self.assertIn("PALESTINE", lines)
        self.assertEqual(plan["cards"][0]["start"], 0)  # whole-Reel bracket
        # No flag emoji in burned text (Anton tofu guard).
        self.assertTrue(all(ord(c) < 0x2500
                            for card in plan["cards"]
                            for line in card["lines"] for c in line))

    def test_ineligible_generic_clip_renders_champion(self):
        _, plan = plan_for("2026-12-29", hook="Crazy stunt",
                           evidence="he jumped", title="MrBeast stunt")
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "ineligible_source_not_beast_games")

    def test_bracket_lines_env_override_no_push(self):
        env = {"DAILY_TEST_BRACKET_LINES": "ARAB WATCH|UAE STILL IN"}
        _, plan = plan_for("2026-12-29", title="Beast Games", env=env)
        self.assertEqual(plan["cards"][0]["lines"],
                         ["ARAB WATCH", "UAE STILL IN"])
        self.assertEqual(plan["payload"]["bracket_source"], "env_override")


class Day4SendDilemmaTest(unittest.TestCase):
    def test_ab_card_with_stakes_and_send_prompt(self):
        _, plan = plan_for(
            "2027-01-01", hook="$500K to betray your team",
            evidence="take 500 thousand dollars or keep going")
        self.assertTrue(plan["applied"])
        lines = " ".join(plan["cards"][0]["lines"])
        self.assertIn("A) TAKE $500K", lines)
        self.assertIn("B) KEEP GOING", lines)
        self.assertIn("SEND THIS TO THE FRIEND", lines)
        self.assertIn("A or B", plan["caption_prompt"])
        self.assertFalse(plan["payload"]["freeze_applied"])  # ASS-only batch
        card = plan["cards"][0]
        self.assertAlmostEqual(card["end"] - card["start"], 3.0)

    def test_ineligible_without_dilemma_evidence(self):
        _, plan = plan_for("2027-01-01", hook="Funny moment",
                           evidence="he laughed", title="Bloopers")
        self.assertFalse(plan["applied"])


class Day6GuessAmountTest(unittest.TestCase):
    def test_options_countdown_reveal_and_masked_hook(self):
        _, plan = plan_for(
            "2027-01-03", hook="He just lost $100,000",
            evidence="lost one hundred thousand")
        self.assertTrue(plan["applied"])
        self.assertTrue(plan["mask_stakes"])
        self.assertNotIn("100", plan["overlay_hook_override"])
        self.assertIn("$???", plan["overlay_hook_override"])
        self.assertEqual(sorted(plan["payload"]["options"]),
                         ["$100K", "$200K", "$50K"])
        self.assertEqual(plan["payload"]["answer_label"], "$100K")
        self.assertEqual(len(plan["cards"]), 5)  # 4 countdown + reveal
        self.assertIn("GUESS IN 4", " ".join(plan["cards"][0]["lines"]))
        self.assertIn("ANSWER: $100K", " ".join(plan["cards"][-1]["lines"]))
        self.assertFalse(plan["payload"]["blur_applied"])  # tagged honestly

    def test_no_amount_no_invented_number(self):
        _, plan = plan_for("2027-01-03", hook="He lost everything",
                           evidence="no numbers here", title="Sad moment")
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "ineligible_no_amount_evidence")


class HookOnlyDaysTest(unittest.TestCase):
    def test_rps_beast_math_render_champion(self):
        # blind_rank is implemented (single-moment card, 2027-01-04);
        # see tests/test_blind_rank.py.
        # beast_math_save is hook-only and unscheduled (2027-01-04 is
        # blind_rank); reach it via override only.
        for date, env in (("2026-12-30", None),
                          ("2027-01-04", {"DAILY_TEST_FEATURE": "beast_math_save"})):
            t, plan = plan_for(date, hook="$5M Beast Games",
                               evidence="beast games $5,000,000",
                               title="Beast Games", env=env)
            self.assertEqual(t["arm"], "test", date)
            self.assertFalse(t["implemented"], date)
            self.assertFalse(plan["applied"], date)
            self.assertEqual(plan["reason"], "hook_only_not_implemented")

    def test_champion_arm_never_applies(self):
        _, plan = plan_for("2026-12-29", title="Beast Games", slot=1)
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "champion_arm")


class CaptionAndKillSwitchTest(unittest.TestCase):
    def test_prompt_override_and_no_variant_tag_in_caption(self):
        caption = cv.build_caption(
            "Hook line", ["beastgames"], "vid", 10.0,
            prompt_override="A or B? Send this to the friend who'd take A 👇")
        self.assertIn("A or B?", caption)
        self.assertNotIn("mrbeast_0101", caption)
        self.assertEqual(caption.count("#"), 3)

    def test_caption_v2_kill_drops_prompt(self):
        caption = cv.build_caption(
            "Hook line", ["beastgames"], "vid", 10.0,
            prompt_override="A or B?",
            env={"CLIP_CAPTION_V2_ENABLED": "0"})
        self.assertNotIn("A or B?", caption)
        self.assertIn("#beastgames", caption)

    def test_cliffhanger_kill_switch_and_assigned_tagging(self):
        off = {"CLIP_CLIFFHANGER_ENABLED": "0"}
        self.assertTrue(all(
            not cv.clip_variant("vid", float(i * 37), env=off)
            ["cliffhanger_assigned"] for i in range(100)))
        on = [cv.clip_variant("vid", float(i * 37)) for i in range(100)]
        self.assertTrue(any(v["cliffhanger_assigned"] for v in on))
        for v in on:  # legacy name stays in sync with assigned
            self.assertEqual(v["cliffhanger_cut"], v["cliffhanger_assigned"])


class AssCardTest(unittest.TestCase):
    STYLE = {"primary_color": "#FFFFFF", "highlight_color": "#FFE100",
             "outline_color": "#000000", "font": "Anton", "font_size": 120,
             "bold": True, "uppercase": True, "words_per_screen": 3,
             "margin_v_px": 360, "hook_mode": "persistent",
             "hook_font_size": 118, "hook_margin_v_px": 300}

    def test_cards_render_as_boxed_events(self):
        words = [{"w": f"w{i}", "start": i * 0.4, "end": i * 0.4 + 0.36}
                 for i in range(50)]
        _, plan = plan_for("2027-01-03", hook="He lost $100,000",
                           duration=20.0)
        ass, _ = build_captions.build_ass(
            words, dict(self.STYLE), True, hook="HE LOST $???",
            total=20.0, cta_secs=2.2, cards=plan["cards"])
        self.assertIn("Style: Card,", ass)
        self.assertEqual(ass.count(",Card,,"), 5)
        self.assertIn("HOW MUCH IS AT STAKE?", ass)
        self.assertIn("ANSWER: $100K", ass)

    def test_bad_cards_skipped_not_fatal(self):
        words = [{"w": "hi", "start": 0.0, "end": 0.4}]
        ass, _ = build_captions.build_ass(
            words, dict(self.STYLE), True, hook="HOOK", total=5.0,
            cards=[{"lines": [], "start": 0, "end": 2},
                   {"lines": ["OK"], "start": 9, "end": 3},
                   "junk", None])
        self.assertNotIn(",Card,,", ass)
        self.assertIn("HOOK", ass)


class SourceHashTest(unittest.TestCase):
    def test_segment_hash_stable_and_distinct(self):
        a = dt.source_segment_hash("vid", 10, 45)
        self.assertEqual(a, dt.source_segment_hash("vid", 10.0, 45.0))
        self.assertNotEqual(a, dt.source_segment_hash("vid", 46, 80))
        self.assertNotEqual(a, dt.source_segment_hash("other", 10, 45))


if __name__ == "__main__":
    unittest.main()
