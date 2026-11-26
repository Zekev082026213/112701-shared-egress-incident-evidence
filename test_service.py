"""服务层规则测试：事故归并/拆分、补证、缓解守卫、回执、结案、续延、恢复待证。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from service import (
    ApprovalRequiredError,
    BroadExitLimitRejected,
    ClosureBlocked,
    NotFoundError,
    OfflineService,
    StaleBasisRejected,
    ValidationRejected,
)

RECORDS = Path(__file__).with_name("records")


def make_service_with_two_sources():
    """west 已缓解 + unknown 观察仍在核查的最小工作台。"""
    svc = OfflineService()
    svc.add_observation({
        "id": "obs-west", "collector": "a", "scope": "west",
        "interval": [30, 40], "count": 620, "sampling": [1, 2], "trace": "E",
    })
    svc.add_observation({
        "id": "obs-unknown", "collector": "a", "scope": "unknown",
        "interval": [40, 50], "count": 400, "sampling": [1, 5],
    })
    svc.create_incident("segment-E", ["obs-west", "obs-unknown"], incident_id="case-1")
    svc.record_mitigation(
        "west", 75, protected=["daily-sync"], approval="recorded",
        basis=["obs-west"], at=55, mitigation_id="mit-1", incident_id="case-1",
    )
    return svc


class BootstrapSeedTests(unittest.TestCase):
    def setUp(self):
        self.svc = OfflineService.bootstrap(RECORDS)

    def test_seed_incident_members(self):
        incident = self.svc.get_incident("case-e")
        self.assertEqual(incident["status"], "partial_review")
        self.assertEqual(incident["observation_ids"], ["sample-a", "sample-b"])

    def test_seed_restore_is_pending_evidence(self):
        report = self.svc.state["restore_reports"]["restore-1"]
        self.assertEqual(report["status"], "pending_evidence")
        self.assertEqual(report["missing"], ["daily-sync"])

    def test_seed_mitigation_requires_receipt_before_enforced(self):
        view = self.svc.get_mitigation("mitigate-1")
        self.assertEqual(view["scope"], "west")
        self.assertEqual(view["receipts"], [])
        check = self.svc.closure_check("case-e")
        # 没有 sample-c 入案时，west 仅是“已核准未见回执”的警告，不是未决来源。
        self.assertNotIn("source_under_review", [b["code"] for b in check["blockers"]])

    def test_generated_ids_skip_explicit_seed_ids(self):
        # 种子里已有 mitigate-1；不显式给 id 再登记时不能碰撞。
        second = self.svc.record_mitigation("east", 90, approval="recorded")
        self.assertNotEqual(second["id"], "mitigate-1")
        receipt = self.svc.simulate_receipt("mitigate-1", at=56)
        self.assertEqual(receipt["id"], "receipt-1")
        note = self.svc.send_notification("case-e", "x", at=56)
        self.assertEqual(note["id"], "note-1")


class ObservationAndIncidentTests(unittest.TestCase):
    def test_duplicate_observation_registration_keeps_original(self):
        svc = OfflineService()
        raw = {"id": "o1", "count": 1, "sampling": [1, 1], "interval": [0, 1]}
        svc.add_observation(raw)
        svc.add_observation({**raw, "count": 999})
        self.assertEqual(svc.get_observation("o1")["raw"]["count"], 1)

    def test_group_split_preserves_observations_and_notifications(self):
        svc = make_service_with_two_sources()
        svc.send_notification("case-1", "first warning", at=56, notification_id="n1")
        svc.split_incident("case-1", ["obs-unknown"], new_incident_id="case-2", at=70)

        self.assertEqual(svc.get_incident("case-1")["observation_ids"], ["obs-west"])
        self.assertEqual(svc.get_incident("case-2")["observation_ids"], ["obs-unknown"])
        # 原始观察仍可查且未被改写。
        self.assertEqual(svc.get_observation("obs-unknown")["raw"]["count"], 400)
        # 分配历史同时保留归并与拆分。
        actions = [a["action"] for a in svc.get_observation("obs-unknown")["assignments"]]
        self.assertIn("grouped", actions)
        self.assertIn("split_to", actions)
        # 已发通知留在原事故且全局可查。
        self.assertEqual([n["id"] for n in svc.notifications("case-1")], ["n1"])
        self.assertEqual(svc.notifications("case-2"), [])
        self.assertTrue(any(n["id"] == "n1" for n in svc.notifications()))

    def test_split_unknown_observation_rejected(self):
        svc = make_service_with_two_sources()
        # 根本未登记的 id -> NotFound。
        with self.assertRaises(NotFoundError):
            svc.split_incident("case-1", ["not-registered"], new_incident_id="case-3")
        # 已登记但不属于该事故 -> ValidationRejected。
        svc.add_observation({"id": "obs-other", "scope": "east", "count": 1,
                             "sampling": [1, 1], "interval": [0, 1]})
        with self.assertRaises(ValidationRejected):
            svc.split_incident("case-1", ["obs-other"], new_incident_id="case-3")

    def test_not_found(self):
        svc = OfflineService()
        with self.assertRaises(NotFoundError):
            svc.get_incident("nope")
        with self.assertRaises(NotFoundError):
            svc.send_notification("nope", "x")


class EvidenceTests(unittest.TestCase):
    def test_request_and_fulfill_attributes_observation(self):
        svc = make_service_with_two_sources()
        request = svc.request_evidence("obs-unknown", at=60, request_id="er1")
        self.assertEqual(request["status"], "open")
        check = svc.closure_check("case-1")
        self.assertIn("awaiting_evidence", check["source_states"].values())

        result = svc.submit_evidence(
            request_id="er1", scope="east", role="research-station",
            source="locality-b-upload", at=64,
        )
        self.assertEqual(result["attribution"]["scope"], "east")
        self.assertEqual(svc.attribution_of("obs-unknown")["status"], "attributed")
        self.assertEqual(svc.state["evidence_requests"]["er1"]["status"], "fulfilled")

    def test_classify_source_normal_clears_review(self):
        svc = make_service_with_two_sources()
        svc.classify_source("obs-unknown", "normal",
                            explanation="核对为已报备的科研站校准回传", at=61)
        check = svc.closure_check("case-1")
        self.assertNotIn("source_under_review", [b["code"] for b in check["blockers"]])

    def test_locality_submissions_feed_triage(self):
        svc = OfflineService.bootstrap(RECORDS)
        job = svc.submit_business_window(
            "firmware-push", [60, 70], scope="east", locality="research-station-3")
        mapping = svc.submit_device_mapping("east", "research-station", effective=10)
        origin = svc.submit_origin_confirmation("segment-X", "east", received_at=55)
        report = svc.triage_report()
        roles = {j["role"] for j in report["normal_backhaul"]}
        self.assertIn("firmware-push", roles)
        self.assertTrue(job["id"] and mapping["id"] and origin["id"])
        with self.assertRaises(ValidationRejected):
            svc.submit_business_window("x", [1], window_id=job["id"])


class MitigationGuardTests(unittest.TestCase):
    def test_approval_required(self):
        svc = OfflineService()
        with self.assertRaises(ApprovalRequiredError):
            svc.record_mitigation("west", 75, approval=None)
        with self.assertRaises(ApprovalRequiredError):
            svc.record_mitigation("west", 75, approval="pending")

    def test_scope_and_until_required(self):
        svc = OfflineService()
        with self.assertRaises(ValidationRejected):
            svc.record_mitigation("", 75, approval="recorded")
        with self.assertRaises(ValidationRejected):
            svc.record_mitigation("west", "soon", approval="recorded")

    def test_total_only_broad_exit_rejected(self):
        svc = OfflineService()
        for broad in ("shared", "exit", "all", "*"):
            with self.subTest(scope=broad):
                with self.assertRaises(BroadExitLimitRejected):
                    svc.record_mitigation(
                        broad, 90, approval="recorded",
                        basis=[{"total_estimated": 2480}],
                    )

    def test_broad_exit_with_explicit_approval_and_attributed_basis_allowed(self):
        svc = OfflineService()
        svc.add_observation({"id": "o1", "scope": "west", "count": 1,
                             "sampling": [1, 1], "interval": [0, 1]})
        order = svc.record_mitigation(
            "shared", 90, approval={"by": "commander-li", "at": 10},
            basis=["o1"], whole_exit_approved=True,
        )
        self.assertEqual(order["scope"], "shared")
        self.assertTrue(order["whole_exit_approved"])

    def test_concrete_scope_accepted(self):
        svc = OfflineService()
        order = svc.record_mitigation(
            "west", 75, protected=["daily-sync"], approval="recorded")
        self.assertEqual(order["protected"], ["daily-sync"])

    def test_limit_proposal_check_non_throwing(self):
        svc = OfflineService()
        rejected = svc.limit_proposal_check("shared", [{"total": 2480}])
        self.assertFalse(rejected["allowed"])
        self.assertEqual(rejected["code"], "broad_exit_limit_rejected")
        self.assertTrue(svc.limit_proposal_check("west", ["obs-a"])["allowed"])


class ReceiptTests(unittest.TestCase):
    def test_simulated_receipt_marks_channels_open(self):
        svc = make_service_with_two_sources()
        receipt = svc.simulate_receipt("mit-1", at=56)
        self.assertEqual(receipt["result"], "applied")
        self.assertEqual(receipt["kept_open"], ["daily-sync"])
        view = svc.get_mitigation("mit-1")
        self.assertEqual(view["receipts"][0]["id"], receipt["id"])

    def test_external_receipt_ingest_and_failure_blocks_closure(self):
        svc = make_service_with_two_sources()
        svc.split_incident("case-1", ["obs-unknown"], new_incident_id="case-2")
        svc.ingest_receipt({"id": "rcpt-x", "for": "mit-1", "at": 56,
                            "result": "failed", "scope": "west"})
        check = svc.closure_check("case-1", at=60)
        self.assertIn("mitigation_execution_failed",
                      [b["code"] for b in check["blockers"]])

    def test_receipt_requires_known_mitigation(self):
        svc = OfflineService()
        with self.assertRaises(NotFoundError):
            svc.ingest_receipt({"for": "ghost", "result": "applied"})


class ClosureRuleTests(unittest.TestCase):
    def test_restricted_plus_under_review_blocks_whole_closure(self):
        svc = make_service_with_two_sources()
        svc.simulate_receipt("mit-1", at=56)
        check = svc.closure_check("case-1", at=62)
        self.assertFalse(check["closable"])
        self.assertEqual(check["source_states"]["scope:west"], "restricted")
        self.assertEqual(check["source_states"]["unattributed:obs-unknown"],
                         "under_review")
        with self.assertRaises(ClosureBlocked) as ctx:
            svc.close_incident("case-1", at=62)
        self.assertTrue(any(b["code"] == "source_under_review"
                            for b in ctx.exception.blockers))

    def test_split_allows_scoped_closure_after_restore_verified(self):
        svc = make_service_with_two_sources()
        svc.simulate_receipt("mit-1", at=56)
        svc.split_incident("case-1", ["obs-unknown"], new_incident_id="case-2")
        svc.submit_restore({"id": "rst1", "for": "mit-1", "at": 70,
                           "checked": ["daily-sync"]})
        closed = svc.close_incident("case-1", at=71)
        self.assertEqual(closed["status"], "closed")
        # 另一事故仍开着。
        self.assertFalse(svc.closure_check("case-2")["closable"])

    def test_explicit_under_review_classification_blocks_closure(self):
        svc = make_service_with_two_sources()
        svc.simulate_receipt("mit-1", at=56)
        # 把 unknown 观察补证归属到 east 后，显式标记 east 来源仍在核查。
        svc.submit_evidence(target="obs-unknown", scope="east", at=60)
        svc.classify_source("scope:east", "investigating",
                            explanation="两个来源疑似，等待属地二次确认", at=61)
        check = svc.closure_check("case-1", at=62)
        self.assertFalse(check["closable"])
        self.assertTrue(any(b["code"] == "source_under_review" for b in check["blockers"]))

    def test_time_filter_ignores_future_restore_report(self):
        svc = make_service_with_two_sources()
        svc.simulate_receipt("mit-1", at=56)
        svc.split_incident("case-1", ["obs-unknown"], new_incident_id="case-2")
        svc.submit_restore({"id": "rst1", "for": "mit-1", "at": 80,
                            "checked": ["collector-a"]})  # 漏 daily-sync
        self.assertTrue(svc.closure_check("case-1", at=70)["closable"])
        check_80 = svc.closure_check("case-1", at=80)
        self.assertFalse(check_80["closable"])
        self.assertEqual(check_80["blockers"][0]["code"], "restore_pending_evidence")


class RenewalTests(unittest.TestCase):
    def test_expired_renew_on_old_warning_rejected(self):
        svc = make_service_with_two_sources()
        verdict = svc.renewal_check("mit-1", 78, basis=["case-1"])
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["reason"], "stale_basis")
        with self.assertRaises(StaleBasisRejected):
            svc.renew_mitigation("mit-1", 95, at=78, basis=["case-1"],
                                 approval="recorded")
        self.assertEqual(svc.get_mitigation("mit-1")["until"], 75)

    def test_expired_renew_needs_approval_even_with_new_basis(self):
        svc = make_service_with_two_sources()
        svc.add_observation({"id": "obs-new", "scope": "west", "count": 700,
                             "sampling": [1, 5], "interval": [76, 86]})
        with self.assertRaises(ApprovalRequiredError):
            svc.renew_mitigation("mit-1", 110, at=86, basis=["obs-new"])

    def test_expired_renew_with_new_basis_and_approval_creates_new_order(self):
        svc = make_service_with_two_sources()
        svc.add_observation({"id": "obs-new", "scope": "west", "count": 700,
                             "sampling": [1, 5], "interval": [76, 86]})
        new = svc.renew_mitigation(
            "mit-1", 110, at=86, basis=["obs-new"], approval="recorded",
            mitigation_id_new="mit-2",
        )
        self.assertEqual(new["renewal_of"], "mit-1")
        self.assertEqual(new["until"], 110)
        self.assertEqual(new["protected"], ["daily-sync"])
        # 旧令原样保留。
        self.assertEqual(svc.get_mitigation("mit-1")["until"], 75)

    def test_active_renewal_still_requires_approval(self):
        svc = make_service_with_two_sources()
        verdict = svc.renewal_check("mit-1", 70, basis=["case-1"])
        self.assertTrue(verdict["allowed"])
        with self.assertRaises(ApprovalRequiredError):
            svc.renew_mitigation("mit-1", 90, at=70, basis=["case-1"])


class RestoreVerificationTests(unittest.TestCase):
    def test_missing_each_protected_channel_keeps_pending(self):
        svc = OfflineService()
        svc.record_mitigation("west", 75, protected=["daily-sync", "patrol-sync"],
                              approval="recorded", mitigation_id="m")
        report = svc.submit_restore({"id": "r", "for": "m", "at": 77,
                                     "checked": ["collector-a", "daily-sync"]})
        self.assertEqual(report["status"], "pending_evidence")
        self.assertEqual(report["missing"], ["patrol-sync"])

    def test_supplement_with_failed_check_stays_open(self):
        svc = OfflineService()
        svc.record_mitigation("west", 75, protected=["daily-sync"],
                              approval="recorded", mitigation_id="m")
        svc.submit_restore({"id": "r", "for": "m", "at": 77,
                            "checked": ["collector-a"]})
        updated = svc.supplement_restore(
            "r", [{"channel": "daily-sync", "ok": False}], at=78)
        self.assertEqual(updated["status"], "check_failed")

    def test_supplement_positive_check_verifies(self):
        svc = OfflineService()
        svc.record_mitigation("west", 75, protected=["daily-sync"],
                              approval="recorded", mitigation_id="m")
        svc.submit_restore({"id": "r", "for": "m", "at": 77,
                            "checked": ["collector-a"]})
        updated = svc.supplement_restore("r", ["daily-sync"], at=79)
        self.assertEqual(updated["status"], "verified")
        self.assertEqual(updated["missing"], [])
        # 原始报告内容仍在。
        self.assertEqual(updated["original_checked"], ["collector-a"])


class PersistenceTests(unittest.TestCase):
    def test_save_load_roundtrip(self):
        svc = make_service_with_two_sources()
        svc.simulate_receipt("mit-1", at=56)
        svc.send_notification("case-1", "n", at=56)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            svc.save(path)
            reloaded = OfflineService.load(path)
            self.assertEqual(reloaded.overview(), svc.overview())
            self.assertEqual(
                reloaded.get_incident("case-1")["observation_ids"],
                ["obs-west", "obs-unknown"],
            )

    def test_bootstrap_then_save_to_new_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "nested" / "state.json"
            svc = OfflineService.bootstrap(RECORDS, state_path=state_path)
            self.assertTrue(state_path.exists())
            reloaded = OfflineService.load(state_path)
            self.assertEqual(reloaded.overview(), svc.overview())


if __name__ == "__main__":
    unittest.main()
