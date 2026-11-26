"""离线研判工作台的标准库 Web 界面与 JSON API（无第三方依赖）。

启动::

    python3 webapp.py                 # http://127.0.0.1:8000
    python3 webapp.py --port 8123 --state /tmp/wb.json

首次启动若状态文件不存在，会直接运行 ``scenario.run`` 生成完整标准场景，
因此打开页面即可看到：case-e 已结案、case-c 保留待查、restore-1 待证后补证、
各类通知与审计事件。所有按钮都调用同一个 :class:`service.OfflineService`。

JSON API：

* GET  /api/overview
* GET  /api/triage
* POST /api/call/<method>   请求体为 JSON 对象（关键字参数）
"""
from __future__ import annotations

import html
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from service import ClosureBlocked, NotFoundError, OfflineService, ServiceError  # noqa: E402

ROOT = Path(__file__).parent
DEFAULT_RECORDS = ROOT / "records"
DEFAULT_STATE = ROOT / "out" / "web-state.json"


class Workbench:
    """带锁的状态宿主。"""

    def __init__(self, state_path: str | Path = DEFAULT_STATE,
                 records_dir: str | Path = DEFAULT_RECORDS,
                 *, load_demo: bool = True):
        self.lock = threading.RLock()
        self.state_path = Path(state_path)
        self.records_dir = Path(records_dir)
        if self.state_path.exists():
            self.svc = OfflineService.load(self.state_path)
        elif load_demo:
            self.load_canonical_demo()
        else:
            self.svc = OfflineService.bootstrap(
                self.records_dir, state_path=self.state_path)

    def _persist(self) -> None:
        self.svc.save(self.state_path)

    def reset_seed(self) -> None:
        with self.lock:
            self.svc = OfflineService.bootstrap(
                self.records_dir, state_path=self.state_path)

    def load_canonical_demo(self) -> None:
        with self.lock:
            import scenario
            out_dir = self.state_path.parent
            scenario.run(records_dir=self.records_dir, out_dir=out_dir)
            demo_state = out_dir / "state.json"
            self.svc = OfflineService.load(demo_state)
            if self.state_path != demo_state:
                self._persist()

    def call(self, method: str, kwargs: dict[str, Any]) -> Any:
        with self.lock:
            if method.startswith("_") or not hasattr(self.svc, method):
                raise NotFoundError(f"没有可调用的公开方法: {method}")
            result = getattr(self.svc, method)(**kwargs)
            self._persist()
            return result


# ---------------------------------------------------------------------------
# 表单适配：每个 action 显式解析，避免裸反射写入
# ---------------------------------------------------------------------------

def _first(form: dict[str, list[str]], key: str, default: str = "") -> str:
    return form.get(key, [default])[0].strip()


def _int(form: dict[str, list[str]], key: str) -> int | None:
    value = _first(form, key)
    return int(value) if value else None


def _list(form: dict[str, list[str]], key: str) -> list[str]:
    raw = _first(form, key)
    return [part.strip() for part in raw.replace("，", ",").split(",") if part.strip()]


def perform_form_action(wb: Workbench, action: str,
                        form: dict[str, list[str]]) -> str:
    """执行 HTML 表单动作，返回给值班员看的成功提示。异常向上抛。"""
    with wb.lock:
        svc = wb.svc
        if action == "create-incident":
            result = svc.create_incident(
                _first(form, "title") or "未命名事故",
                _list(form, "observation_ids"),
                incident_id=_first(form, "incident_id") or None,
                at=_int(form, "at"),
            )
            msg = f"已创建事故 {result['id']}"
        elif action == "group":
            iid = _first(form, "incident_id")
            svc.group_observations(iid, _list(form, "observation_ids"), at=_int(form, "at"))
            msg = f"已归入 {iid}"
        elif action == "split":
            split = svc.split_incident(
                _first(form, "incident_id"), _list(form, "observation_ids"),
                new_incident_id=_first(form, "new_incident_id") or None,
                title=_first(form, "title") or None, at=_int(form, "at"),
            )
            msg = f"已拆出新事故 {split['new_incident']['id']}"
        elif action == "close":
            iid = _first(form, "incident_id")
            svc.close_incident(iid, at=_int(form, "at"),
                               note=_first(form, "note") or None)
            msg = f"事故 {iid} 已结案"
        elif action == "reopen":
            iid = _first(form, "incident_id")
            svc.reopen_incident(iid, reason=_first(form, "reason") or "新观察",
                                at=_int(form, "at"))
            msg = f"事故 {iid} 已重开"
        elif action == "notify":
            svc.send_notification(
                _first(form, "incident_id") or None, _first(form, "message"),
                kind=_first(form, "kind") or "notice",
                recipient=_first(form, "recipient") or None, at=_int(form, "at"),
            )
            msg = "通知已发出并留档"
        elif action == "request-evidence":
            req = svc.request_evidence(
                _first(form, "target"), _first(form, "question") or
                "归属依据不足，请补证", at=_int(form, "at"),
            )
            msg = f"已提出补证 {req['id']}"
        elif action == "submit-evidence":
            svc.submit_evidence(
                request_id=_first(form, "request_id") or None,
                target=_first(form, "target") or None,
                scope=_first(form, "scope") or None,
                role=_first(form, "role") or None,
                statement=_first(form, "statement") or None,
                source=_first(form, "source") or None,
                at=_int(form, "at"),
            )
            msg = "补证已提交"
        elif action == "classify":
            svc.classify_source(
                _first(form, "target"), _first(form, "status"),
                explanation=_first(form, "explanation"), at=_int(form, "at"),
            )
            msg = "来源核定已记录"
        elif action == "mitigate":
            svc.record_mitigation(
                _first(form, "scope"), _int(form, "until"),
                protected=_list(form, "protected"),
                approval=_first(form, "approval") or None,
                basis=_list(form, "basis"), at=_int(form, "at"),
                mitigation_id=_first(form, "mitigation_id") or None,
                whole_exit_approved="whole_exit_approved" in form,
            )
            msg = "缓解令已登记"
        elif action == "receipt":
            rcpt = svc.simulate_receipt(
                _first(form, "mitigation_id"), at=_int(form, "at"),
                result=_first(form, "result") or "applied",
            )
            msg = f"已生成模拟回执 {rcpt['id']}（{rcpt['result']}）"
        elif action == "renew":
            new = svc.renew_mitigation(
                _first(form, "mitigation_id"), _int(form, "new_until"),
                at=_int(form, "at"), basis=_list(form, "basis"),
                approval=_first(form, "approval") or None,
            )
            msg = f"已续延为新缓解令 {new['id']}"
        elif action == "restore":
            report = svc.submit_restore({
                "id": _first(form, "restore_id") or None,
                "for": _first(form, "mitigation_id"),
                "at": _int(form, "at"),
                "checked": _list(form, "checked"),
            })
            msg = f"恢复报告 {report['id']} 结论：{report['status']}"
        elif action == "supplement":
            report = svc.supplement_restore(
                _first(form, "restore_id"), _list(form, "checks"),
                at=_int(form, "at"), note=_first(form, "note") or None,
            )
            msg = f"补查后结论：{report['status']}"
        elif action == "add-observation":
            record = {
                "id": _first(form, "obs_id"),
                "collector": _first(form, "collector"),
                "scope": _first(form, "scope") or "unknown",
                "interval": [_int(form, "lo"), _int(form, "hi")],
                "count": _int(form, "count"),
                "sampling": [_int(form, "num") or 1, _int(form, "den") or 1],
            }
            trace = _first(form, "trace")
            if trace:
                record["trace"] = trace
            svc.add_observation(record, at=_int(form, "at"))
            msg = f"新观察 {record['id']} 已登记（原始记录不可改写）"
        elif action == "submit-schedule":
            kind = _first(form, "kind")
            at = _int(form, "effective_or_received")
            if kind == "business_window":
                svc.submit_business_window(
                    _first(form, "role"),
                    [_int(form, "lo"), _int(form, "hi")],
                    scope=_first(form, "scope") or "shared",
                    locality=_first(form, "source") or None,
                )
            elif kind == "device_mapping":
                svc.submit_device_mapping(
                    _first(form, "scope"), _first(form, "role"),
                    effective=at if at is not None else 0,
                )
            else:
                svc.submit_origin_confirmation(
                    _first(form, "trace"), _first(form, "scope"),
                    received_at=at if at is not None else 0,
                    source=_first(form, "source") or None,
                )
            msg = f"属地材料（{kind}）已分别提交并纳入研判"
        elif action == "reset-seed":
            wb.reset_seed()
            return "已重置为 records/ 种子资料"
        elif action == "load-demo":
            wb.load_canonical_demo()
            return "已载入完整标准场景"
        else:
            raise ServiceError(f"未知动作: {action}")
        wb._persist()
        return msg


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------

def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def options(items: list[str], selected: str | None = None) -> str:
    return "".join(
        f'<option value="{esc(x)}"{" selected" if x == selected else ""}>{esc(x)}</option>'
        for x in items
    )


def render_dashboard(wb: Workbench, banner: str = "", error: str = "") -> str:
    with wb.lock:
        svc = wb.svc
        overview = svc.overview()
        triage = svc.triage_report()
        incidents = svc.incidents()
        mits = svc.mitigations()
        restores = svc.restore_reports()
        notes = svc.notifications()
        requests_ = list(svc.state["evidence_requests"].values())
        obs_ids = list(svc.state["observations"].keys())

    obs_rows = "".join(
        "<tr>"
        f"<td>{esc(o['id'])}</td><td>{esc(o.get('collector'))}</td>"
        f"<td>{esc(o.get('scope'))}</td><td>{esc(o.get('trace') or '—')}</td>"
        f"<td>{esc(o['interval'])}</td><td>{esc(o['count'])}</td>"
        f"<td>{esc(o['sampling'])}</td><td><b>{esc(o['estimated_total'])}</b></td>"
        f"<td>{esc(','.join(o['overlaps']) or '—')}</td>"
        "</tr>"
        for o in triage["observations"]
    )

    overlap_rows = "".join(
        "<tr>"
        f"<td>{esc(' + '.join(g['ids']))}</td>"
        f"<td>{esc(g['naive_sum_if_added'])}（禁止相加）</td>"
        f"<td>{esc(g['reconciled'])}</td><td>{esc(g['method'])}</td>"
        "</tr>"
        for g in triage["overlap_groups"]
    ) or '<tr><td colspan="4">无</td></tr>'

    compare_rows = "".join(
        "<tr>"
        f"<td>{esc(c['before_id'])} → {esc(c['after_id'])}</td>"
        f"<td>{esc(c['before_estimated'])} → {esc(c['after_estimated'])}</td>"
        f"<td>{esc(round(c['growth'] * 100, 1))}%</td>"
        f"<td>原始计数看似{ '下降' if c['raw_count_apparent_direction']=='down' else '上升' }"
        f"（错误旧口径={esc(c['wrong_apply_before_ratio_to_after'])}）</td>"
        "</tr>"
        for c in triage["caliber_comparisons"]
    ) or '<tr><td colspan="4">无</td></tr>'

    attr_rows = "".join(
        "<tr>"
        f"<td>{esc(oid)}</td><td>{esc(a['status'])}</td>"
        f"<td>{esc(a.get('scope') or '—')}</td><td>{esc(a.get('role') or '—')}</td>"
        f"<td>{esc('；'.join(b.get('id', b['kind']) for b in a['evidence']))}</td>"
        "</tr>"
        for oid, a in triage["attribution"].items()
    )

    backhaul = "".join(
        "<li>"
        f"<b>{esc(j['role'])}</b>（{esc(j['job'])}，窗口 {esc(j['window'])}，"
        f"scope={esc(j['scope'])}）—— {esc(j['statement'])}"
        "</li>"
        for j in triage["normal_backhaul"]
    )

    incident_cards = []
    for inc in incidents:
        blocker_html = "".join(
            f"<li class='bad'>[{esc(b['code'])}] {esc(b.get('message', ''))} "
            f"<code>{esc({k: v for k, v in b.items() if k not in {'code','message'}})}</code></li>"
            for b in inc["blockers"]
        ) or "<li class='good'>无阻断项，可结案</li>"
        member_checks = "".join(
            f'<label class="chip"><input type="checkbox" name="observation_ids" '
            f'value="{esc(oid)}"> {esc(oid)}</label>'
            for oid in inc["observation_ids"]
        )
        incident_cards.append(f"""
        <section class="card {'closed' if inc['status']=='closed' else ''}">
          <h3>{esc(inc['id'])} · {esc(inc['title'])}
            <span class="badge {esc(inc['status'])}">{esc(inc['status'])}</span>
            <span class="badge {'ok' if inc['closable'] else 'blocked'}">
              {'可结案' if inc['closable'] else '不可整单结案'}</span>
          </h3>
          <p>成员观察：{esc(inc['observation_ids']) or '（空）'}</p>
          <p>来源状态：<code>{esc(inc['source_states'])}</code></p>
          <ul class="blockers">{blocker_html}</ul>
          <details><summary>归并 / 拆分 / 结案 / 通知</summary>
            <form method="post" action="/action/group">
              <input type="hidden" name="incident_id" value="{esc(inc['id'])}">
              <div>{''.join(f'<label class="chip"><input type="checkbox" name="observation_ids" value="{esc(o)}"> {esc(o)}</label>' for o in obs_ids if o not in inc['observation_ids']) or '无未归并观察'}</div>
              <input name="at" placeholder="时间 t" size="6">
              <button>归并选中观察</button>
            </form>
            <form method="post" action="/action/split">
              <input type="hidden" name="incident_id" value="{esc(inc['id'])}">
              <div>{member_checks or '无成员'}</div>
              <input name="new_incident_id" placeholder="新事故 id（可空）">
              <input name="at" placeholder="t" size="5">
              <button class="warn">拆到新事故</button>
            </form>
            <form method="post" action="/action/close">
              <input type="hidden" name="incident_id" value="{esc(inc['id'])}">
              <input name="at" placeholder="结案时间 t" size="8">
              <input name="note" placeholder="结案说明" size="30">
              <button class="good">核对并结案</button>
            </form>
            <form method="post" action="/action/reopen">
              <input type="hidden" name="incident_id" value="{esc(inc['id'])}">
              <input name="reason" placeholder="重开原因（新观察等）" size="28">
              <input name="at" placeholder="t" size="5">
              <button>重开</button>
            </form>
            <form method="post" action="/action/notify">
              <input type="hidden" name="incident_id" value="{esc(inc['id'])}">
              <input name="message" placeholder="通知内容（发出后不可删改）" size="42" required>
              <input name="recipient" placeholder="接收方" size="16">
              <input name="at" placeholder="t" size="5">
              <button>发通知</button>
            </form>
          </details>
        </section>""")

    mitigation_rows = "".join(
        "<tr>"
        f"<td>{esc(m['id'])}</td><td>{esc(m['scope'])}</td><td>{esc(m['until'])}</td>"
        f"<td>{esc(m['protected'])}</td>"
        f"<td>{esc((m['receipts'] or [{}])[-1].get('result', '无回执'))}</td>"
        f"<td>{esc(m.get('renewal_of') or '—')}</td>"
        "</tr>"
        for m in mits
    )

    restore_rows = "".join(
        "<tr>"
        f"<td>{esc(r['id'])}</td><td>{esc(r['for'])}</td>"
        f"<td class='{ 'good' if r['status']=='verified' else 'bad'}'>{esc(r['status'])}</td>"
        f"<td>{esc(r['missing'])}</td><td>{esc(r['original_checked'])}</td>"
        "</tr>"
        for r in restores
    ) or '<tr><td colspan="5">无</td></tr>'

    evidence_rows = "".join(
        "<tr>"
        f"<td>{esc(r['id'])}</td><td>{esc(r['target'])}</td>"
        f"<td>{esc(r['status'])}</td><td>{esc(r['question'])}</td>"
        f"<td>{esc(r['responses'])}</td>"
        "</tr>"
        for r in requests_
    ) or '<tr><td colspan="5">无</td></tr>'

    note_rows = "".join(
        f"<tr><td>{esc(n['id'])}</td><td>{esc(n['incident'] or '—')}</td>"
        f"<td>{esc(n['at'])}</td><td>{esc(n['kind'])}</td>"
        f"<td>{esc(n['message'])}</td></tr>"
        for n in notes
    ) or '<tr><td colspan="5">无</td></tr>'

    all_incident_ids = [i["id"] for i in svc.incidents()]
    all_mit_ids = [m["id"] for m in mits]
    all_restore_ids = [r["id"] for r in restores]
    all_targets = obs_ids + all_incident_ids

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>离线研判与处置核对工作台</title>
<style>
:root {{ color-scheme: light; }}
body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
       margin: 0; background: #f4f6f8; color: #1c2733; }}
header {{ background: #10324f; color: #fff; padding: 16px 24px; }}
header h1 {{ margin: 0 0 4px; font-size: 20px; }}
header p {{ margin: 0; opacity: .8; font-size: 13px; }}
nav {{ padding: 8px 24px; background: #0b2538; position: sticky; top: 0; }}
nav a {{ color: #9fd0ff; margin-right: 14px; font-size: 13px; text-decoration: none; }}
main {{ padding: 18px 24px; max-width: 1180px; margin: 0 auto; }}
.grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
.card {{ background: #fff; border: 1px solid #dde3ea; border-radius: 10px;
        padding: 14px 16px; margin-bottom: 16px; }}
.card.closed {{ opacity: .78; }}
h2 {{ font-size: 17px; border-left: 4px solid #1f6feb; padding-left: 8px; }}
h3 {{ font-size: 15px; margin: 0 0 8px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; background:#fff; }}
th, td {{ border: 1px solid #e2e7ee; padding: 5px 8px; text-align: left; vertical-align: top; }}
th {{ background: #eef3f8; }}
.badge {{ font-size: 12px; padding: 1px 8px; border-radius: 999px; background: #e7edf3; margin-left: 6px; }}
.badge.open, .badge.partial_review {{ background: #fff1d6; color: #8a5a00; }}
.badge.closed {{ background: #d8f5e0; color: #146c2e; }}
.badge.ok {{ background: #d8f5e0; color: #146c2e; }}
.badge.blocked {{ background: #fde0e0; color: #a11; }}
.good {{ color: #146c2e; }} .bad {{ color: #b42318; font-weight: 600; }}
.banner {{ padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; }}
.banner.ok {{ background: #d8f5e0; border: 1px solid #86d89e; }}
.banner.err {{ background: #fde0e0; border: 1px solid #f0a3a3; }}
form {{ margin: 8px 0; padding: 8px; background: #f8fafc; border-radius: 8px; }}
input, select {{ padding: 4px 8px; margin: 3px 4px 3px 0; border: 1px solid #c6cfda;
                border-radius: 6px; font-size: 13px; }}
button {{ padding: 5px 12px; border: 0; border-radius: 6px; background: #1f6feb;
         color: #fff; font-size: 13px; cursor: pointer; margin-top: 4px; }}
button.warn {{ background: #b54708; color: #fff; }}
button.good {{ background: #146c2e; color: #fff; }}
button.gray {{ background: #475467; color: #fff; }}
.chip {{ display: inline-block; margin: 2px 8px 2px 0; font-size: 13px; }}
details summary {{ cursor: pointer; color: #1f6feb; font-size: 13px; margin: 6px 0; }}
.blockers {{ font-size: 13px; margin: 4px 0; padding-left: 18px; }}
code {{ background: #eef2f6; padding: 1px 5px; border-radius: 4px; font-size: 12px; }}
.toolbar form {{ display: inline; }}
.small {{ font-size: 12px; color: #5b6b7c; }}
</style></head>
<body>
<header>
  <h1>山地巡护 / 科研站共用出口 · 离线研判与处置核对</h1>
  <p>输入仅为合成流量摘要、归属/窗口材料与模拟回执；原始观察与通知只追加、可追溯。
     状态文件：<code>{esc(wb.state_path)}</code></p>
</header>
<nav>
  <a href="#triage">流量研判</a><a href="#incidents">事故归并/拆分</a>
  <a href="#evidence">补证归属</a><a href="#mitigation">缓解与回执</a>
  <a href="#restore">恢复核对</a><a href="#notifications">通知审计</a>
  <a href="/api/overview">JSON overview</a><a href="/api/triage">JSON triage</a>
</nav>
<main>
  {f'<div class="banner ok">{esc(banner)}</div>' if banner else ''}
  {f'<div class="banner err"><b>操作被拒绝：</b>{esc(error)}</div>' if error else ''}

  <div class="toolbar card">
    <form method="post" action="/action/load-demo">
      <button class="good">重新载入完整标准场景</button></form>
    <form method="post" action="/action/reset-seed">
      <button class="gray">重置为 records/ 种子资料</button></form>
    <span class="small">命令行/API：<code>python3 scenario.py</code> 或
      <code>POST /api/call/&lt;method&gt;</code></span>
  </div>

  <h2 id="triage">一、流量研判（采样换算 · 重叠 · 口径变更 · 归属）</h2>
  <div class="card"><table>
    <tr><th>观察</th><th>collector</th><th>scope</th><th>trace</th><th>区间</th>
        <th>count</th><th>sampling</th><th>归一化全量</th><th>重叠</th></tr>
    {obs_rows}
  </table>
  <p class="small">半开区间；sampling=[p,q] 表示覆盖比例 p/q，全量=count÷(p/q)。
     端点 40 相接的 [30,40] 与 [40,50] 不重叠。</p></div>

  <div class="grid">
    <div class="card"><h3>重叠观测核对（不得相加）</h3><table>
      <tr><th>组</th><th>简单相加(错误)</th><th>核对值</th><th>方法</th></tr>
      {overlap_rows}</table></div>
    <div class="card"><h3>采样率变更前后对比（各自口径）</h3><table>
      <tr><th>前后</th><th>归一化</th><th>增长</th><th>口径陷阱</th></tr>
      {compare_rows}</table></div>
  </div>

  <div class="card"><h3>归属与独立证据</h3><table>
    <tr><th>观察</th><th>状态</th><th>scope</th><th>角色</th><th>依据</th></tr>
    {attr_rows}</table></div>
  <div class="card"><h3>已核实的正常回传（单独说明 / 受保护通道）</h3><ul>{backhaul}</ul></div>

  <h2 id="incidents">二、事故：归并多个观察，或拆成两个来源</h2>
  {''.join(incident_cards)}
  <div class="card">
    <h3>新建事故</h3>
    <form method="post" action="/action/create-incident">
      <input name="incident_id" placeholder="事故 id（可空）">
      <input name="title" placeholder="标题" size="30">
      <input name="at" placeholder="t" size="5">
      <div>{''.join(f'<label class="chip"><input type="checkbox" name="observation_ids" value="{esc(o)}"> {esc(o)}</label>' for o in obs_ids)}</div>
      <button>创建</button>
    </form>
    <h3>登记新的流量观察</h3>
    <form method="post" action="/action/add-observation">
      <input name="obs_id" placeholder="id" required>
      <input name="collector" placeholder="collector">
      <input name="scope" placeholder="scope（不明填 unknown）">
      <input name="trace" placeholder="trace（可空）">
      <input name="lo" placeholder="区间起" size="6"><input name="hi" placeholder="区间止" size="6">
      <input name="count" placeholder="count" size="7">
      <input name="num" placeholder="采样分子" size="4" value="1">
      <input name="den" placeholder="分母" size="4" value="2">
      <input name="at" placeholder="登记 t" size="6">
      <button>登记观察</button>
    </form>
  </div>

  <h2 id="evidence">三、归属不清 → 提补证 / 交证据 / 核定正常来源</h2>
  <div class="card"><table>
    <tr><th>请求</th><th>对象</th><th>状态</th><th>问题</th><th>回应证据</th></tr>
    {evidence_rows}</table>
    <form method="post" action="/action/request-evidence">
      <input name="target" placeholder="观察或事故 id" list="targets" required>
      <input name="question" placeholder="补证问题" size="40">
      <input name="at" placeholder="t" size="5"><button>提出补证</button>
    </form>
    <form method="post" action="/action/submit-evidence">
      <input name="request_id" placeholder="补证请求 id（可空）">
      <input name="target" placeholder="或直接给目标 id" list="targets">
      <input name="scope" placeholder="证明的 scope">
      <input name="role" placeholder="角色">
      <input name="source" placeholder="证据来源/属地">
      <input name="statement" placeholder="说明" size="28">
      <input name="at" placeholder="t" size="5"><button>提交补证</button>
    </form>
    <form method="post" action="/action/classify">
      <input name="target" placeholder="观察 id 或 scope:west" list="targets">
      <select name="status"><option value="normal">normal（已核实正常）</option>
        <option value="dismissed">dismissed（排除）</option></select>
      <input name="explanation" placeholder="核定说明" size="40">
      <input name="at" placeholder="t" size="5"><button>核定来源</button>
    </form>
    <details><summary>各地分别提交：业务窗口 / 设备映射 / 独立来源确认</summary>
    <form method="post" action="/action/submit-schedule">
      <select name="kind">
        <option value="business_window">业务窗口 period</option>
        <option value="device_mapping">设备归属映射 effective</option>
        <option value="origin">独立 trace 来源 received_at</option>
      </select>
      <input name="role" placeholder="role（如 daily-sync / 物种监测）" size="24">
      <input name="scope" placeholder="scope" size="10">
      <input name="trace" placeholder="trace（来源确认用）" size="12">
      <input name="lo" placeholder="窗口起" size="6"><input name="hi" placeholder="窗口止" size="6">
      <input name="effective_or_received" placeholder="effective/received_at" size="14">
      <input name="source" placeholder="属地/证据来源" size="16">
      <button>分别提交</button>
    </form></details>
    <datalist id="targets">{options(all_targets)}</datalist>
  </div>

  <h2 id="mitigation">四、人工核准的缓解范围 / 时限 / 正常通道 + 模拟回执</h2>
  <div class="card"><table>
    <tr><th>缓解令</th><th>scope</th><th>until</th><th>protected</th>
        <th>最新回执</th><th>续延自</th></tr>{mitigation_rows}</table>
    <form method="post" action="/action/mitigate">
      <input name="mitigation_id" placeholder="缓解令 id（可空）">
      <input name="scope" placeholder="具体 scope，如 west" required>
      <input name="until" placeholder="时限 until" size="8" required>
      <input name="protected" placeholder="受保护通道，逗号分隔，如 daily-sync" size="30">
      <input name="basis" placeholder="依据 id，逗号分隔" size="24">
      <input name="approval" placeholder="approval=recorded 或核准人" size="18" required>
      <input name="at" placeholder="核准 t" size="6">
      <label class="chip"><input type="checkbox" name="whole_exit_approved">
        人工显式核准整个 shared 出口（仍需已归属依据）</label>
      <button>登记缓解令</button>
      <p class="small">scope 取 shared/exit/all 且依据只有总计数时会被拒绝：
        不能凭一个总计数限制整个出口。</p>
    </form>
    <form method="post" action="/action/receipt">
      <select name="mitigation_id">{options(all_mit_ids)}</select>
      <input name="at" placeholder="回执 t" size="6">
      <select name="result"><option value="applied">applied</option>
        <option value="partial">partial</option><option value="failed">failed</option></select>
      <button>生成模拟执行回执</button>
    </form>
    <form method="post" action="/action/renew">
      <select name="mitigation_id">{options(all_mit_ids)}</select>
      <input name="new_until" placeholder="新 until" size="7">
      <input name="basis" placeholder="依据 id（过期后必须是新观察/新证据）" size="34">
      <input name="approval" placeholder="重新核准" size="14" required>
      <input name="at" placeholder="当前 t" size="6">
      <button class="warn">续延（旧警告会被拒绝）</button>
    </form>
  </div>

  <h2 id="restore">五、恢复报告核对：漏掉受保护通道即保留待证</h2>
  <div class="card"><table>
    <tr><th>报告</th><th>针对缓解令</th><th>结论</th><th>缺失通道</th>
        <th>原始 checked</th></tr>{restore_rows}</table>
    <form method="post" action="/action/restore">
      <input name="restore_id" placeholder="报告 id（可空）">
      <select name="mitigation_id">{options(all_mit_ids)}</select>
      <input name="at" placeholder="at" size="5">
      <input name="checked" placeholder="已核查项，逗号分隔，如 collector-a" size="34">
      <button>提交恢复报告</button>
    </form>
    <form method="post" action="/action/supplement">
      <select name="restore_id">{options(all_restore_ids)}</select>
      <input name="checks" placeholder="补查通道，逗号分隔，如 daily-sync" size="34">
      <input name="at" placeholder="t" size="5">
      <input name="note" placeholder="备注" size="24">
      <button class="good">补交核查 / 继续核实实际恢复</button>
    </form>
  </div>

  <h2 id="notifications">六、已发通知与审计（拆分/结案后仍可查）</h2>
  <div class="card"><table>
    <tr><th>id</th><th>事故</th><th>t</th><th>类型</th><th>内容</th></tr>
    {note_rows}</table></div>
  <p class="small">审计事件数：{len(svc.state['events'])}；
     可用 <code>python3 service.py --state {esc(wb.state_path)} show --view events</code> 查看。</p>
</main></body></html>"""


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "OfflineTriage/1.0"

    @property
    def wb(self) -> Workbench:
        return self.server.workbench  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默默认访问日志
        pass

    def _send_html(self, text: str, status: int = 200) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/" or path == "/index.html":
                query = parse_qs(parsed.query)
                banner = query.get("msg", [""])[0]
                error = query.get("err", [""])[0]
                self._send_html(render_dashboard(self.wb, banner=banner, error=error))
            elif path == "/api/overview":
                self._send_json(self.wb.svc.overview())
            elif path == "/api/triage":
                self._send_json(self.wb.svc.triage_report())
            elif path == "/api/incidents":
                self._send_json(self.wb.svc.incidents())
            elif path == "/api/notifications":
                self._send_json(self.wb.svc.notifications())
            elif path == "/api/state":
                self._send_json(self.wb.svc.state)
            else:
                self._send_json({"error": "not_found", "path": path}, status=404)
        except Exception as error:  # noqa: BLE001
            self._send_json({"error": type(error).__name__, "message": str(error)}, 500)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        ctype = self.headers.get("Content-Type", "")

        if parsed.path.startswith("/api/call/"):
            method = parsed.path.rsplit("/", 1)[-1]
            try:
                kwargs = json.loads(raw or "{}")
                if not isinstance(kwargs, dict):
                    raise ServiceError("请求体必须是 JSON 对象")
                result = self.wb.call(method, kwargs)
                self._send_json({"ok": True, "result": result})
            except ClosureBlocked as error:
                self._send_json({"ok": False, **error.to_dict()}, status=409)
            except ServiceError as error:
                self._send_json({"ok": False, **error.to_dict()}, status=400)
            except (json.JSONDecodeError, TypeError) as error:
                self._send_json({"ok": False, "code": "bad_json", "message": str(error)}, 400)
            return

        if parsed.path.startswith("/action/"):
            action = parsed.path.rsplit("/", 1)[-1]
            form = parse_qs(raw) if "form-urlencoded" in ctype else {}
            try:
                message = perform_form_action(self.wb, action, form)
                self.send_response(303)
                self.send_header("Location", "/?msg=" + _quote(message))
                self.end_headers()
            except ClosureBlocked as error:
                self.send_response(303)
                self.send_header("Location", "/?err=" + _quote(
                    f"{error.message} blockers={error.blockers}"))
                self.end_headers()
            except ServiceError as error:
                self.send_response(303)
                self.send_header("Location", "/?err=" + _quote(error.message))
                self.end_headers()
            except (ValueError, TypeError) as error:
                self.send_response(303)
                self.send_header("Location", "/?err=" + _quote(f"参数无效：{error}"))
                self.end_headers()
            return

        self._send_json({"error": "not_found"}, status=404)


def _quote(text: str) -> str:
    from urllib.parse import quote
    return quote(text, safe="")


def build_server(host: str = "127.0.0.1", port: int = 8000,
                 state_path: str | Path = DEFAULT_STATE,
                 records_dir: str | Path = DEFAULT_RECORDS,
                 *, load_demo: bool = True) -> ThreadingHTTPServer:
    workbench = Workbench(state_path, records_dir, load_demo=load_demo)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.workbench = workbench  # type: ignore[attr-defined]
    return httpd


def main() -> int:
    import argparse
    import os
    parser = argparse.ArgumentParser(description="离线研判工作台 Web 服务")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    parser.add_argument("--records", default=str(DEFAULT_RECORDS))
    parser.add_argument("--seed-only", action="store_true",
                        help="使用种子资料而非完整标准场景初始化")
    args = parser.parse_args()

    httpd = build_server(args.host, args.port, args.state, args.records,
                         load_demo=not args.seed_only)
    print(f"离线研判工作台: http://{args.host}:{args.port}  (Ctrl+C 停止)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
