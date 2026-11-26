"""合成资料上的标准值班流程：可直接运行，也是验收级集成脚本。

运行::

    python3 scenario.py

会在 ``out/`` 下写出完整研判/核对报告与工作台状态，并在关键规则被违反时
以非零状态退出。脚本内对“应当被拒绝”的操作做了捕获和留痕。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from service import (  # noqa: E402
    BroadExitLimitRejected,
    ClosureBlocked,
    OfflineService,
    StaleBasisRejected,
)

ROOT = Path(__file__).parent
DEFAULT_RECORDS = ROOT / "records"
DEFAULT_OUT = ROOT / "out"


def run(
    records_dir: str | Path = DEFAULT_RECORDS,
    out_dir: str | Path = DEFAULT_OUT,
) -> dict[str, Any]:
    svc = OfflineService.bootstrap(records_dir)
    findings: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = None) -> None:
        findings.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"标准场景核对失败: {name} :: {detail}")

    triage_report = svc.triage_report()
    est = {o["id"]: o["estimated_total"] for o in triage_report["observations"]}

    # 1) 采样口径：1/2 -> 1240，1/4 -> 1240，1/5 -> 2000。
    check("sampling_normalization",
          est == {"sample-a": 1240, "sample-b": 1240, "sample-c": 2000}, est)

    # 2) 重叠观测 a/b 被识别，且核对值不是相加的 2480。
    group = triage_report["overlap_groups"][0]
    check("overlap_not_added",
          group["ids"] == ["sample-a", "sample-b"]
          and group["reconciled"] == 1240
          and group["naive_sum_if_added"] == 2480
          and group["corroborated"] is True, group)

    # 3) 采样率变更前后按各自口径比较：归一化后增长 61.3%，原始计数反而看似下降。
    cmp_ = triage_report["caliber_comparisons"][0]
    check("rate_change_caliber",
          cmp_["changed_at"] == 40 and cmp_["anomaly_growth"] is True
          and cmp_["raw_count_apparent_direction"] == "down"
          and cmp_["wrong_apply_before_ratio_to_after"] == 800, cmp_)

    # 4) 归属：a/b 经 mapping-1 + confirmed-origin 归 west；c 归属不清。
    attribution = triage_report["attribution"]
    check("attribution_split",
          attribution["sample-a"]["scope"] == "west"
          and attribution["sample-b"]["scope"] == "west"
          and attribution["sample-c"]["status"] == "unattributed",
          {k: v["status"] for k, v in attribution.items()})

    # 5) 计划回传 daily-sync 被单独说明，并量化重叠段 [33,40]。
    job = triage_report["normal_backhaul"][0]
    check("normal_backhaul_explained",
          job["role"] == "daily-sync" and job["overlaps"][0]["overlap"] == [33, 40], job)

    # 6) 模拟回执：mitigate-1 已在 west 执行，daily-sync 保持 open。
    receipt = svc.simulate_receipt("mitigate-1", at=56)
    check("simulated_receipt",
          receipt["result"] == "applied" and receipt["kept_open"] == ["daily-sync"]
          and receipt["channels"][0]["state"] == "open", receipt)
    note = svc.send_notification(
        "case-e",
        "segment-E 仅在 west 范围缓解至 t=75；daily-sync 等正常通道保持放行。",
        kind="mitigation_notice", channel="duty-board", recipient="west/wildlife-monitoring",
        at=56, notification_id="note-west-1",
    )

    # 7) 值班员把 sample-c 也归到 case-e，并对归属不清提出补证。
    svc.group_observations("case-e", ["sample-c"], at=60, note="同一增长段的新口径观测")
    evidence_request = svc.request_evidence(
        "sample-c", "sample-c 的 scope=unknown，请属地确认采集端与归属 scope。",
        at=60, request_id="er-c-1",
    )
    check("evidence_request_open", evidence_request["status"] == "open", evidence_request)

    # 8) 一个来源已限制(west)、另一个(sample-c)仍在核查 -> 不能整单结案。
    early = svc.closure_check("case-e", at=62)
    codes = {b["code"] for b in early["blockers"]}
    check("closure_blocked_while_source_in_review",
          early["closable"] is False and "source_under_review" in codes
          and any(k.startswith("unattributed:sample-c") for k in early["source_states"])
          and early["source_states"].get("scope:west") == "restricted",
          early)
    try:
        svc.close_incident("case-e", at=62)
        raise AssertionError("应当拒绝结案")
    except ClosureBlocked as error:
        check("close_raises_with_blockers",
              any(b["code"] == "source_under_review" for b in error.blockers))

    # 9) 发现是两个来源：把 sample-c 拆成独立事故；原始观察与已发通知仍可查。
    split = svc.split_incident(
        "case-e", ["sample-c"], new_incident_id="case-c",
        title="sample-c 归属待查（采样率变更后口径）", at=70,
    )
    check("split_members",
          split["original"]["observation_ids"] == ["sample-a", "sample-b"]
          and split["new_incident"]["observation_ids"] == ["sample-c"],
          split)
    check("original_observation_intact",
          svc.get_observation("sample-c")["raw"]["count"] == 400)
    case_e_notes = svc.notifications("case-e")
    all_notes = svc.notifications()
    check("notifications_preserved",
          [n["id"] for n in case_e_notes] == ["note-west-1"]
          and any(n["id"] == "note-west-1" for n in all_notes)
          and svc.get_incident("case-c")["notifications"] == [],
          {"case-e": case_e_notes})

    # 拆分后 case-e 不再含待查来源；但 restore-1（at=77）漏掉受保护通道。
    after_split = svc.closure_check("case-e", at=76)
    check("split_removes_review_source",
          not any(b["code"] == "source_under_review" for b in after_split["blockers"]),
          after_split)

    restore = svc.restore_reports()[0]
    check("restore_kept_pending_evidence",
          restore["id"] == "restore-1" and restore["status"] == "pending_evidence"
          and restore["missing"] == ["daily-sync"]
          and restore["reported_after_expiry"] is True
          and restore["gaps"][0]["reason"] == "protected_channel_not_checked", restore)
    at_78 = svc.closure_check("case-e", at=78)
    check("closure_blocked_by_pending_restore",
          any(b["code"] == "restore_pending_evidence" for b in at_78["blockers"])
          and at_78["source_states"].get("scope:west") == "pending_evidence", at_78)

    # 10) 过期缓解不得按旧警告续延。
    renewal_check = svc.renewal_check("mitigate-1", 78, basis=["case-e"])
    check("renewal_check_rejects_stale",
          renewal_check["allowed"] is False and renewal_check["reason"] == "stale_basis",
          renewal_check)
    try:
        svc.renew_mitigation("mitigate-1", 95, at=78, basis=["case-e"],
                             approval="recorded")
        raise AssertionError("应当拒绝凭旧事故续延")
    except StaleBasisRejected:
        check("renew_raises_stale_basis", True)
    check("old_mitigation_unchanged",
          svc.get_mitigation("mitigate-1")["until"] == 75)

    # 11) 值班员继续核查：补查受保护的 daily-sync 通道后，恢复报告转为 verified。
    updated = svc.supplement_restore(
        "restore-1",
        [{"channel": "daily-sync", "ok": True, "at": 79,
          "evidence": "synthetic-channel-probe", "receipt": "rcpt-channel-1"}],
        at=79, note="属地补传回执：daily-sync 窗口正常",
    )
    check("restore_verified_after_supplement",
          updated["status"] == "verified" and updated["missing"] == [], updated)
    check("original_restore_content_preserved",
          svc.state["restore_reports"]["restore-1"]["original_checked"] == ["collector-a"])

    # 12) 新的恢复观察（80-90，归一化 620，回落）可继续登记并归入 case-e。
    recovery_obs = svc.add_observation({
        "id": "recovery-west-1", "collector": "a", "scope": "west",
        "interval": [80, 90], "count": 310, "sampling": [1, 2],
        "trace": "segment-E",
    }, at=85)
    check("new_observation_estimated",
          recovery_obs["raw"]["id"] == "recovery-west-1")
    svc.group_observations("case-e", ["recovery-west-1"], at=85)

    # 13) case-e 可以结案；case-c 仍保留待查，不能结案。
    final_e = svc.closure_check("case-e", at=90)
    check("case_e_closable", final_e["closable"] is True
          and final_e["source_states"].get("scope:west") == "restored_verified", final_e)
    closed = svc.close_incident("case-e", at=90, note="west 已限制并核实恢复，正常通道无损")
    check("case_e_closed", closed["status"] == "closed" and closed["closed_at"] == 90)

    final_c = svc.closure_check("case-c", at=90)
    check("case_c_remains_pending",
          final_c["closable"] is False
          and any(b["code"] == "source_under_review" for b in final_c["blockers"]), final_c)

    # 14) 不能凭总计数对整个 shared 出口限流。
    try:
        svc.record_mitigation(
            "shared", 120, protected=["daily-sync"], approval="recorded",
            basis=[{"total_estimated": 2480}], at=60,
        )
        raise AssertionError("应当拒绝整个出口的无归属缓解")
    except BroadExitLimitRejected as error:
        check("broad_exit_rejected", error.code == "broad_exit_limit_rejected",
              error.to_dict())

    # 15) 落盘/读取往返。
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / "state.json"
    svc.save(state_path)
    reloaded = OfflineService.load(state_path)
    check("persistence_roundtrip",
          reloaded.overview() == svc.overview()
          and len(reloaded.notifications()) == len(svc.notifications()))

    report = {
        "triage": triage_report,
        "overview": svc.overview(),
        "incidents": svc.incidents(),
        "notifications": svc.notifications(),
        "restore_reports": svc.restore_reports(),
        "closure_case_e_at_90": final_e,
        "closure_case_c_at_90": final_c,
        "checks": findings,
        "all_checks_passed": all(item["ok"] for item in findings),
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> int:
    report = run()
    print("=== 离线研判与处置核对：合成资料标准场景 ===")
    for item in report["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"[{mark}] {item['name']}")
    print("\n--- 总览 ---")
    print(json.dumps(report["overview"], ensure_ascii=False, indent=2))
    print(f"\n全部 {len(report['checks'])} 项核对通过。")
    print(f"详细报告: {DEFAULT_OUT / 'report.json'}")
    print(f"工作台状态: {DEFAULT_OUT / 'state.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
