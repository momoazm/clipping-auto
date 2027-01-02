"""Guards for blind_rank single-moment card (@mrbeasteg, audition 2027-01-04).

2026-12-31 was tagged blind_rank but live code was hook-only, so the
card never shipped; 2027-01-04 (ex-beast_math_save slot, hook-only; Jan-2 audition never landed)
is the first real audition.

Pure-logic only: imports tools/daily_tests.py (and tools/content_types.py
when present, for the PRICE_LADDER precedence contract run_daily uses).
No network, no render, no posting. English only, genre unchanged
(BEAST_MOMENT tagging lives in content_types; this feature never
touches it), champion arm untouched, kill switches preserved.
"""
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import daily_tests as dt  # noqa: E402

try:
    import content_types as ct  # noqa: E402
except ImportError:  # pragma: no cover - staged-copy runs may omit it
    ct = None

DATE = "2027-01-04"


def assign(slot=0, env=None, date=DATE):
    return dt.resolve_assignment(slot, "vid123", 120.0,
                                 env=env or {}, date_iso=date)


def plan_for(slot=0, env=None, hook="He gave away a car",
             evidence="the winner reacts", title="MrBeast moment",
             duration=35.0):
    t = assign(slot=slot, env=env)
    return t, dt.build_plan(t, hook=hook, evidence=evidence,
                            source_title=title, duration=duration,
                            env=env or {})


class BlindRankAssignmentTest(unittest.TestCase):
    def test_calendar_day_implemented_and_variant(self):
        t = assign()
        self.assertEqual(t["feature_id"], "blind_rank")
        self.assertEqual(t["variant"], "mrbeast_0104_blind_rank")
        self.assertTrue(t["implemented"])
        self.assertEqual(t["arm"], "test")          # slot 0 of T C T C T C
        self.assertIsNone(t["kill_switch"])

    def test_slot_pattern_cap_six_unchanged(self):
        arms = [assign(slot=i)["arm"] for i in range(6)]
        self.assertEqual(arms, ["test", "champion"] * 3)
        self.assertEqual(len(dt.SLOT_PATTERN), 6)   # cap 6/day pattern

    def test_champion_arm_unchanged_no_card_no_prompt(self):
        t, plan = plan_for(slot=1)
        self.assertEqual(t["arm"], "champion")
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "champion_arm")
        self.assertEqual(plan["cards"], [])
        self.assertIsNone(plan["caption_prompt"])

    def test_master_kill_still_tagged_renders_champion(self):
        t, plan = plan_for(env={"DAILY_TESTS_ENABLED": "0"})
        self.assertEqual(t["arm"], "champion")
        self.assertEqual(t["kill_switch"], "DAILY_TESTS_ENABLED")
        self.assertEqual(t["experiment_date"], DATE)
        self.assertFalse(plan["applied"])

    def test_per_feature_kill(self):
        env = {"DAILY_TEST_DISABLED_FEATURES": "blind_rank"}
        t, plan = plan_for(env=env)
        self.assertEqual(t["feature_id"], "blind_rank")
        self.assertEqual(t["arm"], "champion")
        self.assertEqual(t["kill_switch"], "DAILY_TEST_DISABLED_FEATURES")
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["cards"], [])


class BlindRankPlanTest(unittest.TestCase):
    def test_applies_with_slots_regret_and_caption(self):
        _, plan = plan_for()
        self.assertTrue(plan["applied"])
        self.assertIsNone(plan["reason"])
        self.assertEqual(plan["caption_prompt_id"],
                         "blind_rank_lock_number")
        self.assertIn("Blind rank this moment 1-5", plan["caption_prompt"])
        self.assertIn("Lock your number", plan["caption_prompt"])
        lines = [" ".join(c["lines"]) for c in plan["cards"]]
        self.assertIn("BLIND RANK THIS MOMENT", lines[0])
        self.assertIn("[1]", lines[0])
        self.assertIn("[5]", lines[0])
        self.assertIn("LOCK YOUR NUMBER NOW", lines[0])
        self.assertTrue(any("STILL HAPPY WITH" in l for l in lines))
        self.assertTrue(any("COMMENT YOUR RANK 1-5" in l for l in lines))
        payload = plan["payload"]
        self.assertEqual(payload["slots"], [1, 2, 3, 4, 5])
        self.assertTrue(payload["single_moment"])
        self.assertFalse(payload["compilation_applied"])
        self.assertFalse(payload["other_moments_claimed"])
        # No hook masking / stakes interference: champion hook untouched.
        self.assertFalse(plan["mask_stakes"])
        self.assertIsNone(plan["overlay_hook_override"])

    def test_no_fabricated_other_moments_anywhere(self):
        _, plan = plan_for()
        blob = json.dumps(plan).lower()
        for banned in ("other moment", "next moment", "previous",
                       "top 5 moments", "ranked #", "compilation of"):
            self.assertNotIn(banned, blob)

    def test_english_ascii_only_burned_text(self):
        _, plan = plan_for()
        for card in plan["cards"]:
            for line in card["lines"]:
                # ASCII only: no emoji tofu in Anton, no Arabic overlay.
                self.assertTrue(all(ord(c) < 128 for c in line), line)
                self.assertLessEqual(len(line), 36, line)

    def test_card_timeline_invariants_across_durations(self):
        for dur in (12.0, 13.0, 16.0, 20.0, 35.0, 60.0):
            _, plan = plan_for(duration=dur)
            self.assertTrue(plan["applied"], dur)
            cards = plan["cards"]
            self.assertEqual(cards[0]["start"], 0)
            self.assertEqual(cards[0]["end"], 4.0)
            for prev, cur in zip(cards, cards[1:]):
                self.assertGreaterEqual(cur["start"], prev["end"],
                                        (dur, cards))
            for card in cards:
                self.assertGreaterEqual(card["start"], 0)
                self.assertLessEqual(card["end"], dur)
                self.assertGreater(card["end"], card["start"])
                self.assertIn(card["margin_v"], (720, 1080))

    def test_short_clip_fallback_tagged_not_forced(self):
        _, plan = plan_for(duration=8.0)
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "ineligible_short_clip")
        self.assertEqual(plan["cards"], [])

    def test_no_moment_evidence_fallback_tagged(self):
        _, plan = plan_for(hook="", evidence="", title="")
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["reason"], "ineligible_no_moment_evidence")

    def test_missing_duration_defaults_and_bad_duration_safe(self):
        _, plan = plan_for(duration=None)
        self.assertTrue(plan["applied"])
        _, plan = plan_for(duration="junk")
        self.assertTrue(plan["applied"])

    def test_deterministic(self):
        self.assertEqual(plan_for()[1], plan_for()[1])


class RegistryAndPrecedenceTest(unittest.TestCase):
    def test_experiments_registry_mirror(self):
        cfg_path = REPO / "config" / "experiments.json"
        if not cfg_path.exists():
            self.skipTest("experiments.json not staged beside tests")
        cfg = json.loads(cfg_path.read_text())
        self.assertEqual(cfg["calendar"][DATE], "blind_rank")
        entry = [f for f in cfg["features"]
                 if f["feature_id"] == "blind_rank"][0]
        self.assertTrue(entry["implemented"])
        self.assertEqual(entry["variant"], "mrbeast_0104_blind_rank")
        self.assertEqual(cfg["content_tagging"]["cap_per_day"], 6)
        self.assertEqual(cfg["content_tagging"]["content_type"],
                         "BEAST_MOMENT")

    @unittest.skipIf(ct is None, "content_types not available")
    def test_price_ladder_precedence_contract(self):
        # Mirror run_daily.py: price_plan applied -> effective_plan is the
        # price plan and daily_test_suppressed_by="price_ladder"; the
        # blind_rank plan itself still applied/tagged, just suppressed.
        hook = "This island costs $500,000"
        _, plan = plan_for(hook=hook, evidence="bought for 500k")
        resolved = ct.resolve_content_type(
            0, hook=hook, evidence="bought it", source_title="Island")
        self.assertEqual(resolved["content_type"], "BEAST_MOMENT")
        price_plan = ct.build_price_ladder_plan(
            resolved, hook=hook, evidence="bought it",
            source_title="Island", duration=35.0)
        self.assertTrue(plan["applied"])
        self.assertTrue(price_plan["applied"])
        effective = price_plan if price_plan.get("applied") else plan
        suppressed_by = ("price_ladder" if price_plan.get("applied")
                         and plan.get("applied") else None)
        self.assertIs(effective, price_plan)
        self.assertEqual(suppressed_by, "price_ladder")
        # Variant tag joins to price_ladder, genre prefix unchanged.
        self.assertEqual(
            ct.variant_tag("BEAST_MOMENT", "blind_rank",
                           price_ladder_applied=True),
            "beast_moment_price_ladder_v1")
        self.assertEqual(
            ct.variant_tag("BEAST_MOMENT", "blind_rank",
                           price_ladder_applied=False),
            "beast_moment_blind_rank_v1")

    @unittest.skipIf(ct is None, "content_types not available")
    def test_anti_duplicate_claim_key_unchanged_by_feature(self):
        # Claim identity is (account, segment, BEAST_MOMENT) only: adding
        # blind_rank must not change it, or duplicates could slip through.
        key = ct.claim_key("vid123", 120.0, 155.0, "BEAST_MOMENT")
        self.assertEqual(key, ct.claim_key("vid123", 120, 155))
        self.assertNotEqual(key, ct.claim_key("vid123", 156.0, 190.0))


if __name__ == "__main__":
    unittest.main()
