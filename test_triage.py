"""研判口径的单元测试：采样换算、重叠、采样率变更、归属与正常窗口。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from records_view import load_sources
import triage


RECORDS = Path(__file__).with_name("records")


def obs(identifier, **overrides):
    row = {
        "id": identifier, "collector": "a", "scope": "west",
        "interval": [0, 10], "count": 100, "sampling": [1, 2],
    }
    row.update(overrides)
    return row


class SamplingTests(unittest.TestCase):
    def test_estimated_total_uses_own_ratio(self):
        self.assertEqual(triage.estimated_total(obs("x", count=620, sampling=[1, 2])), 1240)
        self.assertEqual(triage.estimated_total(obs("x", count=310, sampling=[1, 4])), 1240)
        self.assertEqual(triage.estimated_total(obs("x", count=400, sampling=[1, 5])), 2000)

    def test_bad_sampling_rejected(self):
        with self.assertRaises(ValueError):
            triage.coverage_of(obs("x", sampling=[1, 0]))
        with self.assertRaises(ValueError):
            triage.coverage_of(obs("x", sampling=None))


class IntervalTests(unittest.TestCase):
    def test_overlap_half_open(self):
        self.assertEqual(triage.overlap_span([30, 40], [33, 43]), (33, 40))
        self.assertEqual(triage.overlap_length([30, 40], [33, 43]), 7)

    def test_touching_endpoints_do_not_overlap(self):
        self.assertIsNone(triage.overlap_span([30, 40], [40, 50]))

    def test_disjoint(self):
        self.assertIsNone(triage.overlap_span([0, 10], [20, 30]))


class OverlapGroupTests(unittest.TestCase):
    def test_same_trace_equal_estimates_corroborate_not_sum(self):
        a = obs("a", count=620, sampling=[1, 2], interval=[30, 40], trace="E")
        b = obs("b", collector="b", scope="shared", count=310, sampling=[1, 4],
                interval=[30, 40], trace="E")
        groups = triage.find_overlap_groups([a, b])
        self.assertEqual(groups, [["a", "b"]])
        reconciled = triage.reconcile_overlap_group([a, b])
        self.assertEqual(reconciled["reconciled"], 1240)
        self.assertEqual(reconciled["naive_sum_if_added"], 2480)
        self.assertTrue(reconciled["corroborated"])

    def test_divergent_overlap_does_not_invent_total(self):
        a = obs("a", count=100, sampling=[1, 2])   # 200
        b = obs("b", count=100, sampling=[1, 4])   # 400, same interval/collector
        result = triage.reconcile_overlap_group([a, b])
        self.assertFalse(result["corroborated"])
        self.assertIsNone(result["reconciled"])
        self.assertEqual(result["estimate_range"], [200, 400])

    def test_touching_intervals_same_collector_not_grouped(self):
        a = obs("a", interval=[30, 40])
        c = obs("c", interval=[40, 50], sampling=[1, 5], count=400)
        self.assertEqual(triage.find_overlap_groups([a, c]), [])


class RateChangeTests(unittest.TestCase):
    def test_comparison_requires_per_record_caliber(self):
        before = obs("sample-a", count=620, sampling=[1, 2], interval=[30, 40])
        after = obs("sample-c", count=400, sampling=[1, 5], interval=[40, 50])
        change = {"collector": "a", "at": 40, "sampling": [1, 5]}
        result = triage.compare_across_rate_change(before, after, change)
        self.assertEqual(result["before_estimated"], 1240)
        self.assertEqual(result["after_estimated"], 2000)
        self.assertTrue(result["anomaly_growth"])
        # 原始计数 620 -> 400 看似下降；套旧比例会得到错误的 800。
        self.assertEqual(result["raw_count_apparent_direction"], "down")
        self.assertEqual(result["wrong_apply_before_ratio_to_after"], 800)
        self.assertTrue(result["caliber_changed"])

    def test_rate_calendar(self):
        sources = load_sources(RECORDS)
        calendar = triage.RateCalendar.from_sources(sources)
        # 40 之前没有变更事件（基线比例由观测记录自身携带），40 起为 1/5。
        self.assertIsNone(calendar.ratio_at("a", 39))
        self.assertEqual(triage.fraction_number(calendar.ratio_at("a", 40)), 0.2)
        self.assertIsNone(calendar.ratio_at("b", 40))


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.sources = load_sources(RECORDS)
        self.report = triage.analyze(self.sources)

    def test_seeded_attribution(self):
        attribution = self.report["attribution"]
        self.assertEqual(attribution["sample-a"]["status"], "attributed")
        self.assertEqual(attribution["sample-a"]["scope"], "west")
        self.assertEqual(attribution["sample-a"]["role"], "wildlife-monitoring")
        self.assertEqual(attribution["sample-b"]["scope"], "west")
        self.assertEqual(attribution["sample-c"]["status"], "unattributed")
        self.assertEqual(
            attribution["sample-c"]["action"], "request_supplementary_evidence"
        )

    def test_normal_backhaul_window(self):
        explanations = self.report["normal_backhaul"]
        self.assertEqual(len(explanations), 1)
        job = explanations[0]
        self.assertEqual(job["role"], "daily-sync")
        self.assertTrue(job["verified_normal"])
        overlap_by_obs = {item["observation"]: item for item in job["overlaps"]}
        self.assertEqual(overlap_by_obs["sample-b"]["overlap"], [33, 40])
        self.assertEqual(overlap_by_obs["sample-a"]["overlap"], [33, 40])
        self.assertEqual(overlap_by_obs["sample-b"]["fraction_of_observation"], 0.7)

    def test_full_seeded_report_values(self):
        by_id = {o["id"]: o for o in self.report["observations"]}
        self.assertEqual(by_id["sample-a"]["estimated_total"], 1240)
        self.assertEqual(by_id["sample-b"]["estimated_total"], 1240)
        self.assertEqual(by_id["sample-c"]["estimated_total"], 2000)
        self.assertTrue(by_id["sample-a"]["caliber_matches_regime"])
        self.assertTrue(by_id["sample-c"]["caliber_matches_regime"])
        self.assertIsNotNone(self.report["broad_exit_guard"])


if __name__ == "__main__":
    unittest.main()
