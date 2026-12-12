"""Regression checks against release data and observed failure modes."""
import unittest
from pathlib import Path

from main import Archive, Planner, csv_rows, latest, shared_cap


class PlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parent.parent / "dataset"
        if not root.exists():
            root = Path("dataset")
        cls.archive = Archive(root)
        cls.scored = {r["case_id"]: r for r in csv_rows(root / "marketing_requests.csv")}
        cls.samples = {r["case_id"]: r for r in csv_rows(root / "sample_marketing_requests.csv")}

    def plan(self, case_id):
        request = self.scored.get(case_id) or self.samples[case_id]
        return Planner(self.archive, request).plan()

    def test_latest_visible_revision_and_confirmed_zero(self):
        reports = [{"reported_on": "2026-06-01", "count": None},
                   {"reported_on": "2026-06-02", "count": 0},
                   {"reported_on": "2026-06-03", "count": 16}]
        self.assertEqual(latest(reports, "2026-06-02")["count"], 0)
        self.assertIsNone(latest(reports, "2026-06-01")["count"])

    def test_signed_block_maximizes_whole_volume(self):
        plan = self.plan("case_54")
        self.assertEqual([a["allocation_usd"] for a in plan["allocations_json"]], [150])
        self.assertEqual(plan["unallocated_budget_usd"], 10)

    def test_shared_cap_uses_effective_cutoff_and_combines_scopes(self):
        r = self.scored["case_82"]
        self.assertEqual(shared_cap(r["question"], "2026-10-01")[2], 133)
        self.assertEqual(sum(a["allocation_usd"] for a in self.plan("case_82")["allocations_json"]), 110)

    def test_cut_length_and_same_asset_variants(self):
        short = self.plan("case_249")
        full = self.plan("case_394")
        self.assertEqual([a["ad_variant_id"] for a in short["allocations_json"]], ["ad_192"])
        self.assertEqual([a["ad_variant_id"] for a in full["allocations_json"]], ["ad_193"])

    def test_locked_artwork_cannot_use_approved_crop(self):
        self.assertTrue(self.plan("case_638")["allocations_json"])
        self.assertEqual(self.plan("case_639")["allocations_json"], [])

    def test_shared_visual_with_different_caption_languages(self):
        for case, cta_changes in (("case_640", False), ("case_641", True)):
            test = next(t for t in self.plan(case)["comparisons_json"] if t["status"] == "analyzed")
            self.assertEqual({c["audience_language"] for c in test["contexts"]}, {"te-IN"})
            self.assertEqual(len({c["cta"] for c in test["contexts"]}) > 1, cta_changes)

    def test_pending_guardrail_worst_case_can_authorize_at_limit(self):
        for case, ad, worst in (("case_642", "ad_191", 2), ("case_643", "ad_107", 3)):
            plan = self.plan(case)
            self.assertEqual([a["ad_variant_id"] for a in plan["allocations_json"]], [ad])
            spanish = next(m for m in plan["decision_metrics_json"] if "secondary_bounds" in m)
            self.assertEqual(spanish["secondary"]["status"], "pending")
            self.assertEqual(spanish["secondary_bounds"]["worst_case_pct"], worst)

    def test_multiarm_refill_overlap_retains_delivery_audit(self):
        for case in ("case_52", "case_596"):
            findings = [t for t in self.plan(case)["comparisons_json"] if t["status"] == "analyzed"]
            self.assertTrue(any("Assignment audit raises dependence" in t["finding"] for t in findings))
            self.assertTrue(any(arm.get("descriptive_totals_only") for t in findings
                                for arm in t["arm_results"].values()))

    def test_test_price_and_delivery_plus_review_deadline(self):
        case = self.plan("case_50")
        test = next(t for t in case["comparisons_json"] if t["status"] == "proposed")
        self.assertEqual(test["estimated_cost_usd"], 50)
        self.assertEqual(test["estimated_result_date"], "2026-01-31")
        self.assertTrue(test["fits_deadline"])

    def test_test_is_separate_from_rollout_and_detects_shortfall(self):
        case = self.plan("case_637")
        test = next(t for t in case["comparisons_json"] if t["status"] == "proposed")
        self.assertEqual(case["unallocated_budget_usd"], 30)
        self.assertEqual(test["estimated_cost_usd"], 50)
        self.assertFalse(test["fits_budget"])


if __name__ == "__main__":
    unittest.main()
