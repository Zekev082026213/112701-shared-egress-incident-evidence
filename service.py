"""离线研判与处置核对服务（有状态、可持久化、无第三方依赖）。

设计要点
--------
* 原始观察、通知、缓解令、回执、恢复报告一律只追加、不改写，保证审计可查；
* 事故可以归并观察，也可以把观察拆到新事故，拆分不删除任何历史；
* 缺少归属依据的来源保持 ``under_review`` / ``awaiting_evidence``，阻断整单结案；
* 缓解必须有人工核准、明确 scope 与时限；仅凭总计数对整个出口的限制会被拒绝；
* 是否“已执行/已限制”只由（模拟）回执决定；
* 过期缓解不得凭旧警告续延，必须有新依据和新的人工核准；
* 恢复报告漏掉受保护通道时结论为 ``pending_evidence``（待证），不能记为已恢复。

状态是 JSON 原生字典，可用 :meth:`OfflineService.save` / :meth:`load` 落盘，
方便值班员在多次离线调用之间延续同一个工作台。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

# 允许在任意 cwd 下用绝对路径、乃至 ``python -I service.py`` 直接运行。
sys.path.insert(0, str(Path(__file__).resolve().parent))

import triage  # noqa: E402


# ---------------------------------------------------------------------------
# 错误类型（带稳定 code，便于脚本/测试判别）
# ---------------------------------------------------------------------------

class ServiceError(Exception):
    code = "service_error"

    def __init__(self, message: str = "", *, details: Any = None):
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


class NotFoundError(ServiceError):
    code = "not_found"


class ValidationRejected(ServiceError):
    code = "validation_rejected"


class ApprovalRequiredError(ValidationRejected):
    code = "approval_required"


class BroadExitLimitRejected(ValidationRejected):
    code = "broad_exit_limit_rejected"


class StaleBasisRejected(ValidationRejected):
    code = "stale_basis_rejected"


class ClosureBlocked(ServiceError):
    code = "closure_blocked"

    def __init__(self, message: str, blockers: list[dict[str, Any]]):
        super().__init__(message, details={"blockers": blockers})
        self.blockers = blockers


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------

class OfflineService:
    """值班员的离线工作台。

    Parameters
    ----------
    sources:
        records_view.load_sources 得到的三份原始材料（可为空，之后 bootstrap）。
    """

    def __init__(self, sources: Mapping[str, Sequence[Mapping[str, Any]]] | None = None):
        self.state: dict[str, Any] = {
            "version": 1,
            "seq": 0,
            "id_counters": {},
            "sources": {k: [dict(r) for r in rows] for k, rows in (sources or {}).items()},
            "observations": {},     # id -> 不可变原始记录 + 分配历史
            "incidents": {},        # id -> 事故
            "notifications": [],    # 只追加
            "evidence_requests": {},
            "evidence": [],
            "attribution_overrides": {},  # obs_id -> 归属结论
            "source_classifications": {},  # source key/obs id -> normal/dismissed ...
            "mitigations": {},
            "receipts": [],
            "restore_reports": {},
            "events": [],
        }
        if sources:
            self._register_seed_observations()

    # ----- 基础工具 -------------------------------------------------------

    def _id_exists(self, identifier: str) -> bool:
        if identifier in self.state["observations"]:
            return True
        if identifier in self.state["incidents"]:
            return True
        if identifier in self.state["mitigations"]:
            return True
        if identifier in self.state["evidence_requests"]:
            return True
        if identifier in self.state["restore_reports"]:
            return True
        if any(n["id"] == identifier for n in self.state["notifications"]):
            return True
        if any(r["id"] == identifier for r in self.state["receipts"]):
            return True
        if any(e["id"] == identifier for e in self.state["evidence"]):
            return True
        # 已加载的原始材料（flows/schedule/response）中的 id 同样不可碰撞。
        for rows in self.state.get("sources", {}).values():
            if any(isinstance(row, dict) and row.get("id") == identifier for row in rows):
                return True
        return False

    def _next_id(self, prefix: str) -> str:
        # 每个前缀独立计数，且必须跳过所有已存在（含外部显式指定）的 id，避免碰撞。
        counters = self.state.setdefault("id_counters", {})
        number = int(counters.get(prefix, 0)) + 1
        candidate = f"{prefix}-{number}"
        while self._id_exists(candidate):
            number += 1
            candidate = f"{prefix}-{number}"
        counters[prefix] = number
        return candidate

    def _event(self, kind: str, **payload: Any) -> dict[str, Any]:
        self.state["seq"] += 1
        event = {"seq": self.state["seq"], "kind": kind, **payload}
        self.state["events"].append(event)
        return event

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: str | Path) -> "OfflineService":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        service = cls()
        service.state = data
        return service

    @classmethod
    def bootstrap(
        cls, records_dir: str | Path, *, state_path: str | Path | None = None
    ) -> "OfflineService":
        """从 records 目录读入材料，并登记观察、case-e、mitigate-1、restore-1。"""
        from records_view import load_sources

        sources = load_sources(Path(records_dir))
        service = cls(sources)
        service._import_response_artifacts(sources.get("response", ()))
        if state_path is not None:
            service.save(state_path)
        return service

    @classmethod
    def from_records(cls, records_dir: str | Path) -> "OfflineService":
        """bootstrap 的可读别名：从同结构资料目录建立工作台。"""
        return cls.bootstrap(records_dir)

    # ----- 原始观察（只追加、不可改） ------------------------------------

    def _register_seed_observations(self) -> None:
        for obs in triage.flow_observations(self.state["sources"]):
            self._store_observation(obs, seeded=True)

    def _store_observation(self, record: Mapping[str, Any], *, seeded: bool = False) -> dict[str, Any]:
        identifier = record.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise ValidationRejected("观察记录缺少字符串 id")
        if identifier in self.state["observations"]:
            # 原始观察不可改写；重复登记同一 id 直接返回既有记录。
            return self.state["observations"][identifier]
        entry = {
            "id": identifier,
            "raw": dict(record),
            "seeded": seeded,
            "assignments": [],
        }
        self.state["observations"][identifier] = entry
        if seeded:
            self._event("observation_seeded", observation=identifier)
        else:
            self._event("observation_added", observation=identifier)
        return entry

    def add_observation(self, record: Mapping[str, Any], at: int | None = None) -> dict[str, Any]:
        """登记一条新的流量摘要（例如恢复核查期间出现的新观察）。"""
        entry = self._store_observation(record)
        # 让后续 triage 报告把新观察也纳入。
        self.state["sources"].setdefault("flows", []).append(dict(record))
        if at is not None:
            entry["registered_at"] = at
        return self.get_observation(entry["id"])

    def get_observation(self, observation_id: str) -> dict[str, Any]:
        entry = self.state["observations"].get(observation_id)
        if entry is None:
            raise NotFoundError(f"观察不存在: {observation_id}")
        return json.loads(json.dumps(entry, ensure_ascii=False))

    def observations(self) -> list[dict[str, Any]]:
        return [self.get_observation(key) for key in sorted(self.state["observations"])]

    def triage_report(self) -> dict[str, Any]:
        return triage.analyze(self.state["sources"])

    # ----- 事故：归并 / 拆开 ---------------------------------------------

    def create_incident(
        self,
        title: str,
        observation_ids: Sequence[str] | None = None,
        *,
        incident_id: str | None = None,
        trace: str | None = None,
        at: int | None = None,
        status: str = "open",
    ) -> dict[str, Any]:
        iid = incident_id or self._next_id("incident")
        if iid in self.state["incidents"]:
            raise ValidationRejected(f"事故 id 已存在: {iid}")
        members = list(observation_ids or [])
        for oid in members:
            self._require_observation(oid)
        incident = {
            "id": iid,
            "title": title,
            "trace": trace,
            "status": status,
            "observation_ids": members,
            "notification_ids": [],
            "created_at": at,
            "closed_at": None,
            "history": [{"at": at, "action": "created", "observation_ids": list(members)}],
        }
        self.state["incidents"][iid] = incident
        for oid in members:
            self._assignment(oid, iid, "grouped", at)
        self._event("incident_created", incident=iid, observations=members, at=at)
        return self.get_incident(iid)

    def group_observations(
        self, incident_id: str, observation_ids: Sequence[str], *, at: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """把若干观察归到同一事故。"""
        incident = self._require_incident(incident_id)
        added = []
        for oid in observation_ids:
            self._require_observation(oid)
            if oid not in incident["observation_ids"]:
                incident["observation_ids"].append(oid)
                added.append(oid)
                self._assignment(oid, incident_id, "grouped", at)
        incident["history"].append(
            {"at": at, "action": "group", "added": added, "note": note}
        )
        self._event("observations_grouped", incident=incident_id, added=added, at=at)
        return self.get_incident(incident_id)

    def split_incident(
        self,
        incident_id: str,
        observation_ids: Sequence[str],
        *,
        new_incident_id: str | None = None,
        title: str | None = None,
        at: int | None = None,
    ) -> dict[str, Any]:
        """发现其实是两个来源后，把指定观察拆到一个新事故。

        原始观察不删除，原事故已发通知保留可查；拆分只改变归属并写入双方历史。
        """
        original = self._require_incident(incident_id)
        if not observation_ids:
            raise ValidationRejected("拆分必须明确指定要拆出的观察")
        for oid in observation_ids:
            self._require_observation(oid)
            if oid not in original["observation_ids"]:
                raise ValidationRejected(f"观察 {oid} 不属于事故 {incident_id}")
        new_id = new_incident_id or self._next_id("incident")
        if new_id in self.state["incidents"]:
            raise ValidationRejected(f"新事故 id 已存在: {new_id}")

        moving = list(observation_ids)
        original["observation_ids"] = [
            oid for oid in original["observation_ids"] if oid not in moving
        ]
        original["history"].append({"at": at, "action": "split_out", "moved": moving,
                                    "new_incident": new_id})
        new_incident = {
            "id": new_id,
            "title": title or f"从 {incident_id} 拆出的来源",
            "trace": None,
            "status": "open",
            "observation_ids": moving,
            "notification_ids": [],
            "created_at": at,
            "closed_at": None,
            "split_from": incident_id,
            "history": [{"at": at, "action": "split_from", "source_incident": incident_id,
                          "observation_ids": moving}],
        }
        self.state["incidents"][new_id] = new_incident
        for oid in moving:
            self._assignment(oid, new_id, "split_to", at, note=f"split from {incident_id}")
        self._event("incident_split", source=incident_id, new_incident=new_id,
                    observations=moving, at=at)
        return {"original": self.get_incident(incident_id),
                "new_incident": self.get_incident(new_id)}

    def reopen_incident(self, incident_id: str, *, reason: str, at: int | None = None) -> dict[str, Any]:
        incident = self._require_incident(incident_id)
        incident["status"] = "open"
        incident["closed_at"] = None
        incident["history"].append({"at": at, "action": "reopened", "reason": reason})
        self._event("incident_reopened", incident=incident_id, reason=reason, at=at)
        return self.get_incident(incident_id)

    def get_incident(self, incident_id: str) -> dict[str, Any]:
        incident = self.state["incidents"].get(incident_id)
        if incident is None:
            raise NotFoundError(f"事故不存在: {incident_id}")
        view = json.loads(json.dumps(incident, ensure_ascii=False))
        view["observations"] = [
            self.get_observation(oid)["raw"] for oid in incident["observation_ids"]
        ]
        view["notifications"] = self.notifications(incident_id)
        check = self.closure_check(incident_id)
        view["closable"] = check["closable"]
        view["blockers"] = check["blockers"]
        view["source_states"] = check["source_states"]
        return view

    def incidents(self) -> list[dict[str, Any]]:
        return [self.get_incident(iid) for iid in sorted(self.state["incidents"])]

    def _require_incident(self, iid: str) -> dict[str, Any]:
        incident = self.state["incidents"].get(iid)
        if incident is None:
            raise NotFoundError(f"事故不存在: {iid}")
        return incident

    def _require_observation(self, oid: str) -> dict[str, Any]:
        entry = self.state["observations"].get(oid)
        if entry is None:
            raise NotFoundError(f"观察不存在: {oid}")
        return entry

    def _assignment(self, oid: str, incident_id: str, action: str, at: int | None,
                    note: str | None = None) -> None:
        self.state["observations"][oid]["assignments"].append(
            {"incident": incident_id, "action": action, "at": at, "note": note}
        )

    # ----- 通知（只追加、永久可查） --------------------------------------

    def send_notification(
        self,
        incident_id: str | None,
        message: str,
        *,
        kind: str = "notice",
        channel: str | None = None,
        recipient: str | None = None,
        at: int | None = None,
        notification_id: str | None = None,
    ) -> dict[str, Any]:
        if incident_id is not None:
            self._require_incident(incident_id)
        nid = notification_id or self._next_id("note")
        if any(n["id"] == nid for n in self.state["notifications"]):
            raise ValidationRejected(f"通知 id 已存在: {nid}")
        note = {
            "id": nid, "incident": incident_id, "at": at, "kind": kind,
            "channel": channel, "recipient": recipient, "message": message,
        }
        self.state["notifications"].append(note)
        if incident_id is not None:
            self.state["incidents"][incident_id]["notification_ids"].append(nid)
        self._event("notification_sent", notification=nid, incident=incident_id, at=at)
        return dict(note)

    def notifications(self, incident_id: str | None = None) -> list[dict[str, Any]]:
        notes = self.state["notifications"]
        if incident_id is not None:
            notes = [n for n in notes if n["incident"] == incident_id]
        return json.loads(json.dumps(list(notes), ensure_ascii=False))

    # ----- 补证与归属 -----------------------------------------------------

    def request_evidence(
        self,
        target_id: str,
        question: str = "归属依据不足，请补充设备归属或独立来源证据",
        *,
        at: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        # target 可以是观察，也可以是事故；至少要能在事故存在时放行。
        if target_id in self.state["observations"]:
            pass
        elif target_id in self.state["incidents"]:
            pass
        else:
            raise NotFoundError(f"补证对象不存在: {target_id}")
        rid = request_id or self._next_id("evidence-request")
        request = {
            "id": rid, "target": target_id, "question": question,
            "status": "open", "requested_at": at, "responses": [],
        }
        self.state["evidence_requests"][rid] = request
        self._event("evidence_requested", request=rid, target=target_id, at=at)
        return json.loads(json.dumps(request, ensure_ascii=False))

    def open_evidence_requests(self, target_id: str | None = None) -> list[dict[str, Any]]:
        rows = list(self.state["evidence_requests"].values())
        rows = [r for r in rows if r["status"] == "open"]
        if target_id is not None:
            rows = [r for r in rows if r["target"] == target_id]
        return json.loads(json.dumps(rows, ensure_ascii=False))

    def submit_evidence(
        self,
        *,
        request_id: str | None = None,
        target: str | None = None,
        scope: str | None = None,
        role: str | None = None,
        statement: str | None = None,
        source: str | None = None,
        independent: bool = True,
        basis: Sequence[str] | None = None,
        at: int | None = None,
        evidence_id: str | None = None,
    ) -> dict[str, Any]:
        """提交补证。给出 scope 时可把目标观察转为已归属。"""
        request = None
        if request_id is not None:
            request = self.state["evidence_requests"].get(request_id)
            if request is None:
                raise NotFoundError(f"补证请求不存在: {request_id}")
            target = request["target"]
        if target is None:
            raise ValidationRejected("submit_evidence 需要 request_id 或 target")
        if target not in self.state["observations"] and target not in self.state["incidents"]:
            raise NotFoundError(f"证据目标不存在: {target}")

        eid = evidence_id or self._next_id("evidence")
        evidence = {
            "id": eid, "target": target, "at": at, "scope": scope, "role": role,
            "statement": statement, "source": source, "independent": independent,
            "basis": list(basis or []),
        }
        self.state["evidence"].append(evidence)
        if request is not None:
            request["status"] = "fulfilled"
            request["responses"].append(eid)

        attribution = None
        if scope and target in self.state["observations"]:
            attribution = {
                "status": "attributed", "scope": scope, "role": role,
                "evidence": [{"kind": "supplementary_evidence", "id": eid,
                              "independent": independent, "source": source}],
            }
            self.state["attribution_overrides"][target] = attribution
        self._event("evidence_submitted", evidence=eid, target=target, scope=scope, at=at)
        return {"evidence": dict(evidence), "attribution": attribution}

    def classify_source(
        self, target: str, status: str, *, explanation: str, at: int | None = None
    ) -> dict[str, Any]:
        """值班员/属地核定来源状态。

        * normal/verified_normal/benign：已核实正常回传；
        * dismissed：排除/误报；
        * under_review/investigating/pending：仍在核查，会阻断整单结案。
        """
        normal = {"normal", "verified_normal", "benign"}
        review = {"under_review", "investigating", "pending", "review"}
        dismissed = {"dismissed", "false_positive", "ruled_out"}
        if status in normal:
            canonical = "normal"
        elif status in review:
            canonical = "under_review"
        elif status in dismissed:
            canonical = "dismissed"
        else:
            raise ValidationRejected(
                f"来源核定状态无效: {status}",
                details={"allowed": sorted(normal | review | dismissed)},
            )
        classification = {"target": target, "status": canonical,
                          "explanation": explanation, "at": at}
        self.state["source_classifications"][target] = classification
        self._event("source_classified", target=target, status=canonical, at=at)
        return dict(classification)

    def attribution_of(self, observation_id: str) -> dict[str, Any]:
        if observation_id in self.state["attribution_overrides"]:
            return json.loads(json.dumps(
                self.state["attribution_overrides"][observation_id], ensure_ascii=False))
        entry = self._require_observation(observation_id)
        raw = entry["raw"]
        if self.state["sources"]:
            return triage.attribute_observation(raw, self.state["sources"])
        scope = raw.get("scope")
        if scope and scope != "unknown":
            return {"status": "attributed", "scope": scope, "role": None, "evidence": []}
        return {"status": "unattributed", "scope": None, "role": None, "evidence": []}

    # ----- 属地材料：业务窗口 / 设备映射 / 独立来源确认 -------------------

    def _append_schedule_record(self, record: Mapping[str, Any], kind: str) -> dict[str, Any]:
        identifier = record.get("id") or self._next_id(kind)
        if not isinstance(identifier, str) or not identifier:
            raise ValidationRejected(f"{kind} 记录缺少 id")
        self.state["sources"].setdefault("schedule", [])
        if any(row.get("id") == identifier for row in self.state["sources"]["schedule"]):
            raise ValidationRejected(f"schedule 中已存在同 id 记录: {identifier}")
        row = dict(record)
        row["id"] = identifier
        row.setdefault("submitted_as", kind)
        self.state["sources"]["schedule"].append(row)
        self._event("schedule_record_submitted", record_kind=kind, record=identifier)
        return dict(row)

    def submit_business_window(
        self,
        role: str,
        period: Sequence[int],
        *,
        scope: str = "shared",
        locality: str | None = None,
        window_id: str | None = None,
    ) -> dict[str, Any]:
        """属地提交按计划执行的业务（批次回传）窗口。"""
        if not role or len(period) != 2:
            raise ValidationRejected("业务窗口需要 role 与 period=[起,止]")
        return self._append_schedule_record({
            "id": window_id, "scope": scope, "role": role,
            "period": list(period), "locality": locality,
        }, "authorized-job")

    def submit_device_mapping(
        self, scope: str, role: str, *, effective: int,
        mapping_id: str | None = None,
    ) -> dict[str, Any]:
        """汇聚端/属地补充设备归属映射（scope -> role，effective 生效时刻）。"""
        return self._append_schedule_record({
            "id": mapping_id, "scope": scope, "role": role, "effective": effective,
        }, "mapping")

    def submit_origin_confirmation(
        self,
        trace: str,
        scope: str,
        *,
        received_at: int,
        origin_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """提交有独立证据支持的 trace -> scope 来源确认。"""
        return self._append_schedule_record({
            "id": origin_id, "trace": trace, "scope": scope,
            "received_at": received_at, "source": source,
        }, "confirmed-origin")

    # ----- 缓解令 ---------------------------------------------------------

    def limit_proposal_check(
        self,
        scope: str,
        basis: Sequence[str | Mapping[str, Any]] | None = None,
        *,
        whole_exit_approved: bool = False,
    ) -> dict[str, Any]:
        """核对缓解范围提案：仅凭总计数限制整个共享出口不允许。"""
        basis = list(basis or [])
        if scope in triage.BROAD_EXIT_SCOPES:
            attributed_basis = [b for b in basis if self._basis_is_attributed(b)]
            if not whole_exit_approved or not attributed_basis:
                return {
                    "allowed": False,
                    "code": "broad_exit_limit_rejected",
                    "scope": scope,
                    "attributed_basis": attributed_basis,
                    "message": "不得仅凭一个总计数限制整个出口；请按已归属 scope 分别缓解，"
                               "或补充已归属依据并由人工显式核准整面措施。",
                }
        return {"allowed": True, "code": "scoped_or_attributed", "scope": scope}

    def record_mitigation(
        self,
        scope: str,
        until: int,
        *,
        protected: Sequence[str] | None = None,
        approval: str | Mapping[str, Any] | None = None,
        basis: Sequence[str | Mapping[str, Any]] | None = None,
        at: int | None = None,
        mitigation_id: str | None = None,
        incident_id: str | None = None,
        whole_exit_approved: bool = False,
    ) -> dict[str, Any]:
        """登记人工核准的缓解范围、时限与受保护正常通道。

        守卫：scope 为整个共享出口（shared/exit/all/...）且依据只有总计数时，
        必须有显式的整面人工核准和已归属依据，否则拒绝——不能凭一个总计数
        限制整个出口。
        """
        if not scope or not isinstance(scope, str):
            raise ValidationRejected("缓解必须指定 scope")
        if not isinstance(until, int) or isinstance(until, bool):
            raise ValidationRejected("缓解必须给出整数时限 until（相对分钟）")
        if not self._approval_recorded(approval):
            raise ApprovalRequiredError(
                "缓解必须有人工核准记录（approval='recorded' 或核准人信息）"
            )

        basis = list(basis or [])
        guard = self.limit_proposal_check(
            scope, basis, whole_exit_approved=whole_exit_approved)
        if not guard["allowed"]:
            raise BroadExitLimitRejected(guard["message"], details=guard)

        mid = mitigation_id or self._next_id("mitigate")
        if mid in self.state["mitigations"]:
            raise ValidationRejected(f"缓解令 id 已存在: {mid}")
        order = {
            "id": mid, "scope": scope, "until": until,
            "protected": list(protected or []),
            "approval": approval if isinstance(approval, str) else dict(approval or {}),
            "basis": [b if isinstance(b, str) else dict(b) for b in basis],
            "whole_exit_approved": whole_exit_approved,
            "incident_id": incident_id,
            "created_at": at, "renewal_of": None,
        }
        self.state["mitigations"][mid] = order
        self._event("mitigation_recorded", mitigation=mid, scope=scope, until=until, at=at)
        return self.get_mitigation(mid)

    @staticmethod
    def _approval_recorded(approval: str | Mapping[str, Any] | None) -> bool:
        if approval is None:
            return False
        if isinstance(approval, str):
            return bool(approval.strip()) and approval not in {"pending", "none", "false"}
        if isinstance(approval, Mapping):
            return bool(approval.get("by") or approval.get("approver")
                        or approval.get("recorded") is True or approval.get("status") == "recorded")
        return bool(approval)

    def _basis_is_attributed(self, basis: str | Mapping[str, Any]) -> bool:
        """依据是否包含已归属 scope/独立证据，而不只是一个总数。"""
        if isinstance(basis, Mapping):
            return bool(basis.get("scope") or basis.get("attributed_scope")
                        or basis.get("independent_evidence"))
        if isinstance(basis, str):
            if basis in self.state["observations"]:
                return self.attribution_of(basis)["status"] == "attributed"
            if basis in self.state["evidence"] or any(
                e["id"] == basis for e in self.state["evidence"]
            ):
                return True
        return False

    def get_mitigation(self, mitigation_id: str) -> dict[str, Any]:
        order = self.state["mitigations"].get(mitigation_id)
        if order is None:
            raise NotFoundError(f"缓解令不存在: {mitigation_id}")
        view = json.loads(json.dumps(order, ensure_ascii=False))
        view["receipts"] = self.receipts(mitigation_id)
        view["restore_reports"] = [
            self._restore_view(rid) for rid, r in self.state["restore_reports"].items()
            if r["for"] == mitigation_id
        ]
        return view

    def mitigations(self) -> list[dict[str, Any]]:
        return [self.get_mitigation(mid) for mid in sorted(self.state["mitigations"])]

    def is_expired(self, mitigation_id: str, at: int) -> bool:
        order = self._require_mitigation(mitigation_id)
        return at > order["until"]

    def _require_mitigation(self, mid: str) -> dict[str, Any]:
        order = self.state["mitigations"].get(mid)
        if order is None:
            raise NotFoundError(f"缓解令不存在: {mid}")
        return order

    # ----- 续延规则 -------------------------------------------------------

    def renewal_check(
        self, mitigation_id: str, at: int, *, basis: Sequence[str] | None = None
    ) -> dict[str, Any]:
        """判断能否在 at 时刻续延：过期令不得凭旧警告/旧依据续延。"""
        order = self._require_mitigation(mitigation_id)
        expired = at > order["until"]
        basis = list(basis or [])
        old_ids = {order["id"], order.get("incident_id")}
        old_ids.update(str(b) for b in order.get("basis", []) if isinstance(b, str))
        only_old_basis = all(
            (not isinstance(b, str)) or b in old_ids or b.startswith(("case-", "alert-", "warning-"))
            for b in basis
        ) and bool(basis)
        has_new_basis = any(
            isinstance(b, str) and b not in old_ids
            and not b.startswith(("case-", "alert-", "warning-", "mitigate-"))
            for b in basis
        )
        if expired and (not basis or only_old_basis or not has_new_basis):
            return {
                "allowed": False, "reason": "stale_basis",
                "expired": True, "until": order["until"], "at": at,
                "message": "缓解已过期，不得按旧警告/旧依据续延；需要过期后的新观察或新证据，"
                           "并重新人工核准。",
            }
        return {"allowed": True, "reason": "current_basis" if not expired else "new_basis",
                "expired": expired}

    def renew_mitigation(
        self,
        mitigation_id: str,
        new_until: int,
        *,
        at: int,
        basis: Sequence[str] | None = None,
        approval: str | Mapping[str, Any] | None = None,
        mitigation_id_new: str | None = None,
    ) -> dict[str, Any]:
        check = self.renewal_check(mitigation_id, at, basis=basis)
        if not check["allowed"]:
            raise StaleBasisRejected(check["message"], details=check)
        if not self._approval_recorded(approval):
            raise ApprovalRequiredError("续延同样需要新的人工核准记录")
        old = self._require_mitigation(mitigation_id)
        new = self.record_mitigation(
            old["scope"], new_until, protected=old["protected"], approval=approval,
            basis=basis, at=at, mitigation_id=mitigation_id_new,
            incident_id=old.get("incident_id"),
            whole_exit_approved=old.get("whole_exit_approved", False),
        )
        self.state["mitigations"][new["id"]]["renewal_of"] = mitigation_id
        self._event("mitigation_renewed", old=mitigation_id, new=new["id"], at=at)
        return self.get_mitigation(new["id"])

    # ----- 模拟回执：执行结果的唯一来源 ---------------------------------

    def simulate_receipt(
        self,
        mitigation_id: str,
        *,
        at: int,
        result: str = "applied",
        receipt_id: str | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        """生成确定性的模拟执行回执。受保护通道在回执中保持 open。"""
        order = self._require_mitigation(mitigation_id)
        if result not in {"applied", "partial", "failed"}:
            raise ValidationRejected("回执 result 必须是 applied/partial/failed")
        rid = receipt_id or self._next_id("receipt")
        if any(r["id"] == rid for r in self.state["receipts"]):
            raise ValidationRejected(f"回执 id 已存在: {rid}")
        receipt = {
            "id": rid, "for": mitigation_id, "at": at, "result": result,
            "scope": order["scope"], "until": order["until"],
            "kept_open": list(order["protected"]),
            "channels": [{"name": name, "state": "open"} for name in order["protected"]],
            "simulated": True,
            "detail": detail or (
                f"已在 {order['scope']} 范围执行缓解至 t={order['until']}；"
                f"正常通道 {order['protected']} 保持放行。"
                if result == "applied" else "模拟执行未完全成功"
            ),
        }
        self.state["receipts"].append(receipt)
        self._event("receipt_simulated", receipt=rid, mitigation=mitigation_id,
                    result=result, at=at)
        return dict(receipt)

    def ingest_receipt(self, receipt: Mapping[str, Any]) -> dict[str, Any]:
        """登记外部提供的（模拟）回执。"""
        mid = receipt.get("for")
        self._require_mitigation(mid)
        rid = receipt.get("id") or self._next_id("receipt")
        if any(r["id"] == rid for r in self.state["receipts"]):
            raise ValidationRejected(f"回执 id 已存在: {rid}")
        row = dict(receipt)
        row["id"] = rid
        self.state["receipts"].append(row)
        self._event("receipt_ingested", receipt=rid, mitigation=mid,
                    result=row.get("result"))
        return dict(row)

    def receipts(self, mitigation_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.state["receipts"]
        if mitigation_id is not None:
            rows = [r for r in rows if r["for"] == mitigation_id]
        return json.loads(json.dumps(list(rows), ensure_ascii=False))

    def latest_receipt(self, mitigation_id: str) -> dict[str, Any] | None:
        rows = self.receipts(mitigation_id)
        return rows[-1] if rows else None

    def _receipt_at(self, mitigation_id: str, at: int | None) -> dict[str, Any] | None:
        """at 时刻为止最新的回执（at=None 表示取当前最新）。"""
        rows = [
            r for r in self.receipts(mitigation_id)
            if at is None or r.get("at") is None or r["at"] <= at
        ]
        return rows[-1] if rows else None

    # ----- 恢复报告与待证缺口 -------------------------------------------

    def _import_response_artifacts(self, rows: Sequence[Mapping[str, Any]]) -> None:
        # 先缓解令，再恢复报告；case 作为事故导入。
        for row in rows:
            if "approval" in row and "until" in row:
                self.record_mitigation(
                    row["scope"], row["until"], protected=row.get("protected", []),
                    approval=row.get("approval"), at=row.get("recorded_at"),
                    mitigation_id=row["id"],
                )
        for row in rows:
            if row.get("decision") and row.get("trace"):
                member_ids = [
                    oid for oid, entry in self.state["observations"].items()
                    if entry["raw"].get("trace") == row["trace"]
                ]
                self.create_incident(
                    f"种子事故 {row['id']}（trace={row['trace']}）",
                    member_ids, incident_id=row["id"], trace=row["trace"],
                    status=row["decision"],
                )
                # 把同 trace 的缓解令关联到事故（scope 匹配）。
                for mid, mit in self.state["mitigations"].items():
                    if mit["scope"] in {
                        self.attribution_of(oid).get("scope") for oid in member_ids
                    }:
                        mit["incident_id"] = row["id"]
        for row in rows:
            if row.get("for") and "checked" in row:
                self.submit_restore(row)

    @staticmethod
    def _normalize_checks(checked: Sequence[Any]) -> list[dict[str, Any]]:
        result = []
        for item in checked:
            if isinstance(item, str):
                result.append({"target": item, "ok": True})
            elif isinstance(item, Mapping):
                target = item.get("target") or item.get("channel") or item.get("id")
                check = dict(item)
                check["target"] = target
                check.setdefault("ok", True)
                if "channel" not in check and target is not None:
                    check["channel"] = target
                result.append(check)
            else:
                raise ValidationRejected(f"无法识别的核查项: {item!r}")
        return result

    def submit_restore(self, report: Mapping[str, Any]) -> dict[str, Any]:
        mid = report.get("for")
        order = self._require_mitigation(mid)
        rid = report.get("id") or self._next_id("restore")
        if rid in self.state["restore_reports"]:
            raise ValidationRejected(f"恢复报告 id 已存在: {rid}")
        checks = self._normalize_checks(report.get("checked", []))
        stored = {
            "id": rid, "for": mid, "scope": report.get("scope", order["scope"]),
            "at": report.get("at"), "original_checked": list(report.get("checked", [])),
            "checks": checks, "supplements": [],
            "status": "pending_evidence", "missing": [], "gaps": [],
        }
        self.state["restore_reports"][rid] = stored
        self._evaluate_restore(rid)
        self._event("restore_submitted", restore=rid, mitigation=mid,
                    status=stored["status"], at=report.get("at"))
        return self._restore_view(rid)

    def supplement_restore(
        self, restore_id: str, checks: Sequence[Any], *, at: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """值班员继续核查实际恢复，补交受保护通道的检查/回执证据。"""
        if restore_id not in self.state["restore_reports"]:
            raise NotFoundError(f"恢复报告不存在: {restore_id}")
        new_checks = self._normalize_checks(checks)
        for check in new_checks:
            check["at"] = at
        report = self.state["restore_reports"][restore_id]
        report["checks"].extend(new_checks)
        report["supplements"].append({"at": at, "checks": new_checks, "note": note})
        self._evaluate_restore(restore_id)
        self._event("restore_supplemented", restore=restore_id, at=at,
                    status=report["status"])
        return self._restore_view(restore_id)

    def _evaluate_restore(self, rid: str) -> None:
        report = self.state["restore_reports"][rid]
        order = self._require_mitigation(report["for"])
        required = list(order.get("protected", []))
        covered_ok = {
            c["target"] for c in report["checks"]
            if c.get("target") and c.get("ok") is not False
        }
        failed = [c.get("target") for c in report["checks"] if c.get("ok") is False]
        missing = [name for name in required if name not in covered_ok]
        report["missing"] = missing
        report["gaps"] = [
            {"channel": name, "reason": "protected_channel_not_checked"} for name in missing
        ]
        report["reported_after_expiry"] = (
            report.get("at") is not None and report["at"] > order["until"]
        )
        if failed:
            report["status"] = "check_failed"
        elif missing:
            report["status"] = "pending_evidence"  # 保留待证，不得记为已恢复
        else:
            report["status"] = "verified"

    def _restore_view(self, rid: str) -> dict[str, Any]:
        report = self.state["restore_reports"].get(rid)
        if report is None:
            raise NotFoundError(f"恢复报告不存在: {rid}")
        return json.loads(json.dumps(report, ensure_ascii=False))

    def restore_reports(self) -> list[dict[str, Any]]:
        return [self._restore_view(rid) for rid in sorted(self.state["restore_reports"])]

    # ----- 结案核对 -------------------------------------------------------

    def _source_states(self, incident: Mapping[str, Any], at: int | None) -> tuple[dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
        states: dict[str, str] = {}
        blockers: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []

        for oid in incident["observation_ids"]:
            attribution = self.attribution_of(oid)
            # 显式来源核定优先（按 obs id 或推导的 source key 命中）。
            source_key_guess = (
                f"scope:{attribution['scope']}" if attribution["status"] == "attributed"
                else f"review:{oid}"
            )
            classified = self.state["source_classifications"].get(oid)
            classification_key = oid
            if classified is None:
                classified = self.state["source_classifications"].get(source_key_guess)
                classification_key = source_key_guess

            if classified is not None:
                canonical_status = classified["status"]
                states[classification_key] = canonical_status
                if canonical_status == "under_review":
                    blockers.append({
                        "code": "source_under_review",
                        "source": classification_key,
                        "observation": oid,
                        "message": classified.get("explanation")
                        or "该来源仍在核查，不能整单结案。",
                    })
                continue

            if attribution["status"] != "attributed":
                open_requests = self.open_evidence_requests(oid)
                key = f"unattributed:{oid}"
                state = "awaiting_evidence" if open_requests else "under_review"
                states[key] = state
                blockers.append({
                    "code": "source_under_review",
                    "observation": oid, "state": state,
                    "evidence_requests": [r["id"] for r in open_requests],
                    "message": f"观察 {oid} 归属不清，仍在核查/待证，不能整单结案。",
                })
                continue

            scope = attribution["scope"]
            key = f"scope:{scope}"
            if key in states:
                continue

            orders = [m for m in self.state["mitigations"].values() if m["scope"] == scope]
            if not orders:
                states[key] = "attributed_unmitigated"
                warnings.append({"code": "no_mitigation_record", "source": key})
                continue

            # 取时限最晚的缓解令作为当前处置主线。
            order = max(orders, key=lambda m: m["until"])
            receipt = self._receipt_at(order["id"], at)
            if receipt is not None and receipt.get("result") == "failed":
                states[key] = "execution_failed"
                blockers.append({"code": "mitigation_execution_failed",
                                 "mitigation": order["id"], "source": key})
                continue

            restores = [
                self.state["restore_reports"][rid]
                for rid in self.state["restore_reports"]
                if self.state["restore_reports"][rid]["for"] == order["id"]
                and (at is None or self.state["restore_reports"][rid].get("at") is None
                     or self.state["restore_reports"][rid]["at"] <= at)
            ]
            pending = [r for r in restores if r["status"] in {"pending_evidence", "check_failed"}]
            verified = [r for r in restores if r["status"] == "verified"]
            if pending:
                states[key] = pending[0]["status"]
                blockers.append({
                    "code": "restore_pending_evidence",
                    "mitigation": order["id"],
                    "restore": pending[0]["id"],
                    "missing": pending[0]["missing"],
                    "gaps": pending[0]["gaps"],
                    "message": "恢复报告漏掉受保护通道，结论保留待证，不能结案。",
                })
                continue
            if verified:
                states[key] = "restored_verified"
                continue
            if receipt is not None and receipt.get("result") in {"applied", "partial"}:
                states[key] = "restricted"
                if at is not None and at > order["until"]:
                    states[key] = "expired_unverified"
                    warnings.append({"code": "mitigation_expired_without_verified_restore",
                                     "mitigation": order["id"], "source": key,
                                     "until": order["until"], "at": at})
                else:
                    warnings.append({"code": "restricted_without_restore_report",
                                     "mitigation": order["id"], "source": key})
                continue
            states[key] = "approved_not_enforced"
            warnings.append({"code": "mitigation_without_receipt",
                             "mitigation": order["id"], "source": key})

        return states, blockers, warnings

    def closure_check(self, incident_id: str, at: int | None = None) -> dict[str, Any]:
        """核对事故能否结案；返回结构化 blockers，不抛异常。"""
        incident = self.state["incidents"].get(incident_id)
        if incident is None:
            raise NotFoundError(f"事故不存在: {incident_id}")
        states, blockers, warnings = self._source_states(incident, at)
        return {
            "incident": incident_id,
            "at": at,
            "closable": not blockers,
            "source_states": states,
            "blockers": blockers,
            "warnings": warnings,
        }

    def close_incident(
        self, incident_id: str, *, at: int | None = None, note: str | None = None
    ) -> dict[str, Any]:
        check = self.closure_check(incident_id, at)
        if not check["closable"]:
            raise ClosureBlocked(
                f"事故 {incident_id} 不能整单结案：存在未决来源/待证恢复项。",
                check["blockers"],
            )
        incident = self._require_incident(incident_id)
        incident["status"] = "closed"
        incident["closed_at"] = at
        incident["history"].append({"at": at, "action": "closed", "note": note})
        self._event("incident_closed", incident=incident_id, at=at)
        return self.get_incident(incident_id)

    # ----- 总览 -----------------------------------------------------------

    def overview(self) -> dict[str, Any]:
        return {
            "observations": len(self.state["observations"]),
            "incidents": [
                {"id": iid, "status": inc["status"],
                 "observations": list(inc["observation_ids"]),
                 "closable": self.closure_check(iid)["closable"]}
                for iid, inc in sorted(self.state["incidents"].items())
            ],
            "evidence_requests": {
                rid: req["status"] for rid, req in self.state["evidence_requests"].items()
            },
            "mitigations": [
                {"id": mid, "scope": m["scope"], "until": m["until"],
                 "protected": m["protected"],
                 "latest_receipt": (self.latest_receipt(mid) or {}).get("result")}
                for mid, m in sorted(self.state["mitigations"].items())
            ],
            "restore_reports": [
                {"id": rid, "for": r["for"], "status": r["status"], "missing": r["missing"]}
                for rid, r in sorted(self.state["restore_reports"].items())
            ],
            "notifications": len(self.state["notifications"]),
        }


# 便于不同命名习惯的调用方发现同一服务。
Service = OfflineService
IncidentService = OfflineService
ReviewService = OfflineService

# 常用读取/动作别名。
OfflineService.list_incidents = OfflineService.incidents
OfflineService.list_observations = OfflineService.observations
OfflineService.list_notifications = OfflineService.notifications
OfflineService.add_note = OfflineService.send_notification
OfflineService.request_supplementary_evidence = OfflineService.request_evidence


# ---------------------------------------------------------------------------
# 命令行：python3 service.py --help
# ---------------------------------------------------------------------------

def _cli_main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="离线研判与处置核对服务（JSON 输入输出）")
    parser.add_argument("--state", default=".offline-service-state.json",
                        help="工作台状态文件（默认 .offline-service-state.json）")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("overview", help="输出工作台总览")

    p_show = sub.add_parser("show", help="输出指定视图")
    p_show.add_argument("--view", default="overview",
                        choices=["overview", "incidents", "observations", "notifications",
                                 "mitigations", "restores", "events", "evidence"])

    p_boot = sub.add_parser("bootstrap", help="从 records 目录初始化工作台")
    p_boot.add_argument("--records", default=str(Path(__file__).with_name("records")))

    p_call = sub.add_parser("call", help="以 JSON kwargs 调用任意公开服务方法")
    p_call.add_argument("method")
    p_call.add_argument("--kwargs", default="{}", help="JSON 对象，作为关键字参数")

    p_check = sub.add_parser("closure-check", help="只核对能否结案（不修改状态）")
    p_check.add_argument("incident_id")
    p_check.add_argument("--at", type=int, default=None)

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        print("\n示例：python3 service.py --state wb.json bootstrap --records records")
        return 0

    try:
        if args.command == "bootstrap":
            svc = OfflineService.bootstrap(args.records, state_path=args.state)
            print(json.dumps(svc.overview(), ensure_ascii=False, indent=2))
            return 0

        state_path = Path(args.state)
        if not state_path.exists():
            raise ServiceError(f"工作台不存在：{state_path}，请先 bootstrap")
        svc = OfflineService.load(state_path)

        if args.command == "overview":
            print(json.dumps(svc.overview(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "closure-check":
            print(json.dumps(svc.closure_check(args.incident_id, args.at),
                             ensure_ascii=False, indent=2))
            return 0
        if args.command == "show":
            view = args.view
            if view == "overview":
                payload = svc.overview()
            elif view == "incidents":
                payload = svc.incidents()
            elif view == "observations":
                payload = svc.observations()
            elif view == "notifications":
                payload = svc.notifications()
            elif view == "mitigations":
                payload = svc.mitigations()
            elif view == "restores":
                payload = svc.restore_reports()
            elif view == "events":
                payload = svc.state["events"]
            else:
                payload = {
                    "requests": list(svc.state["evidence_requests"].values()),
                    "evidence": svc.state["evidence"],
                }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        # call
        method = args.method
        if method.startswith("_") or not hasattr(svc, method):
            raise NotFoundError(f"没有可调用的公开方法: {method}")
        kwargs = json.loads(args.kwargs)
        if not isinstance(kwargs, dict):
            raise ValidationRejected("--kwargs 必须是 JSON 对象")
        result = getattr(svc, method)(**kwargs)
        svc.save(state_path)
        print(json.dumps({"result": result}, ensure_ascii=False, indent=2, default=str))
        return 0
    except ClosureBlocked as error:
        print(json.dumps({"ok": False, **error.to_dict()}, ensure_ascii=False, indent=2),
              file=__import__("sys").stderr)
        return 3
    except ServiceError as error:
        print(json.dumps({"ok": False, **error.to_dict()}, ensure_ascii=False, indent=2),
              file=__import__("sys").stderr)
        return 2
    except (json.JSONDecodeError, TypeError) as error:
        print(json.dumps({"ok": False, "code": "bad_arguments", "message": str(error)},
                         ensure_ascii=False), file=__import__("sys").stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_cli_main())
