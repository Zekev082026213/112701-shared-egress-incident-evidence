# 共用出口异常流量的归属与缓解复核

计数是合成观察值。`interval` 为相对分钟，按半开区间 `[start, end)` 处理；
`sampling: [p, q]` 表示计数覆盖比例 `p/q`，归一化全量为 `count ÷ (p/q)`。
资料均为本地合成记录，服务全程离线、仅用 Python 3.11 标准库，无第三方依赖。

## 一分钟运行

```sh
python3 -m unittest -v        # 全部 57 个单元/集成/Web 测试（含原有 records_view 测试）
python3 scenario.py           # 跑完整值班场景，26 项业务核对，并生成 out/report.json、out/state.json
python3 main.py check         # 同上测试的统一入口；main.py demo / main.py web / main.py cli ...
./start.sh                    # 先跑场景再启动 Web（PORT/HOST 环境变量可选）
python3 records_view.py       # 原有资料入口：列来源/标识/条数，支持 --source/--offset/--limit
python3 triage.py             # 直接输出完整研判 JSON
python3 webapp.py             # 可视化工作台 http://127.0.0.1:8000 （首次自动载入标准场景）
```

命令行工作台（状态落在 JSON 文件，可多次调用、可拷贝归档）：

```sh
python3 service.py --state out/state.json overview
python3 service.py --state out/state.json show --view incidents
python3 service.py --state out/state.json closure-check case-c --at 90
python3 service.py --state wb.json bootstrap --records records
python3 service.py --state wb.json call simulate_receipt \
  --kwargs '{"mitigation_id":"mitigate-1","at":56}'
```

也可在任意目录用绝对路径运行，`python3 -I /workspace/scenario.py` 同样可用。

## 合成资料在说什么

| 记录 | 含义与研判结论 |
| --- | --- |
| `flows/sample-a` | collector a，west，[30,40] 计数 620，sampling [1,2] → 归一化 **1240** |
| `flows/sample-b` | collector b，shared，[30,40] 计数 310，sampling [1,4] → 归一化 **1240**；与 a 同 trace、同区间、同估计，属**重叠观测，不得相加**（错误总和 2480） |
| `flows/rate-change` | collector a 在 t=40 把采样改为 [1,5] |
| `flows/sample-c` | collector a，**scope=unknown**，[40,50] 计数 400，sampling [1,5] → 归一化 **2000**；与变更前 1240 相比 **+61.3%**。原始计数 620→400 看似下降、套旧比例会得到错误的 800，都是“同一口径”陷阱 |
| `schedule/mapping-1` | west → wildlife-monitoring 设备归属映射，effective=20 |
| `schedule/authorized-job` | shared 的 daily-sync 计划回传窗口 [33,43]，与 a/b 的 [30,40] 重叠 [33,40]：**已核实正常回传，单独说明并作为受保护通道** |
| `schedule/confirmed-origin` | 独立证据确认 trace segment-E → west（received_at=53） |
| `response/case-e` | segment-E 既有事故，决定 `partial_review`（部分复核，未整单结案） |
| `response/mitigate-1` | 人工核准：仅 **west** 缓解至 t=75，保护 **daily-sync**，approval=recorded |
| `response/restore-1` | t=77 恢复报告只查了 collector-a，**漏掉受保护通道 daily-sync → `pending_evidence`（保留待证）** |

标准场景（`scenario.py`）还会演示：生成模拟回执、把 sample-c 归入 case-e、
提补证、验证“一个来源已限制 + 另一个在核查 → 不能整单结案”、把 sample-c
拆成独立事故 case-c、拒绝凭旧事故续延过期缓解、补查 daily-sync 后恢复报告
转 verified、登记新的恢复观察、case-e 结案而 case-c 继续保留待查。

## 需求 → 实现/核对位置

| 值班要求 | 实现 | 测试/产物 |
| --- | --- | --- |
| 缺来源依据保留待查 | `service.OfflineService.closure_check`（`under_review` / `awaiting_evidence`）、`request_evidence` | `test_service.ClosureRuleTests`；场景末尾 case-c 仍 open |
| 不凭一个总计数限制整个出口 | `record_mitigation` 对 `shared/exit/all/*` 执行 `BroadExitLimitRejected`，须显式整面核准 + 已归属依据 | `MitigationGuardTests.test_total_only_broad_exit_rejected` |
| 采样比例/区间/设备映射 | `triage.estimated_total`、`interval_overlap`、`active_mappings` | `test_triage.Sampling/Interval/Attribution` |
| 各地分别提交窗口与独立来源 | `submit_business_window` / `submit_device_mapping` / `submit_origin_confirmation` / `submit_evidence(independent=True)` | `EvidenceTests.test_locality_submissions_feed_triage` |
| 重叠观测不能简单相加 | `find_overlap_groups` + `reconcile_overlap_group`（印证取峰值/分歧给区间，绝不求和） | `OverlapGroupTests` |
| 采样变化前后不同口径 | `RateCalendar`、`compare_across_rate_change`（各自比例归一化，并给出两种错误口径） | `RateChangeTests` |
| 归属不清可提补证 | `request_evidence` / `submit_evidence` | `EvidenceTests` |
| 已核实正常回传单独说明 | `explain_normal_backhaul`、`classify_source("normal")` | `AttributionTests.test_normal_backhaul_window` |
| 多观测归同一事故 / 拆成两个来源 | `create_incident` / `group_observations` / `split_incident` | `ObservationAndIncidentTests` |
| 原始观察、已发通知永久可查 | 观察账本与通知列表只追加、无改写/删除接口；分配历史留痕 | `test_group_split_preserves_observations_and_notifications` |
| 人工核准范围/时限/正常通道 | `record_mitigation(scope, until, protected, approval)` | `MitigationGuardTests` |
| 执行结果由模拟回执提供 | `simulate_receipt` / `ingest_receipt`；是否 enforced 只看回执 | `ReceiptTests` |
| 一来源已限制、另一在核查不得整单结案 | `closure_check` blockers `source_under_review`；`close_incident` 抛 `ClosureBlocked` | `ClosureRuleTests.test_restricted_plus_under_review_blocks_whole_closure` |
| 过期缓解不得按旧警告续延 | `renewal_check` / `renew_mitigation` → `StaleBasisRejected`；新令为 `renewal_of` 新单，旧令不动 | `RenewalTests` |
| 恢复报告漏受保护通道 → 保留待证 | `submit_restore` 计算 missing/gaps，状态 `pending_evidence`；`supplement_restore` 可继续核查至 `verified`/`check_failed` | `RestoreVerificationTests`；种子 restore-1 |
| 继续核查实际恢复与新观察 | `supplement_restore`、`add_observation`、`group_observations`、`reopen_incident` | 场景步骤 11–13 |

## 代码结构

- `records_view.py`：只读资料入口（既有，保持兼容）。
- `triage.py`：纯函数研判层——采样换算、重叠分组、采样率日历、归属/窗口核对。
- `service.py`：有状态工作台 `OfflineService`（别名 `Service` /
  `IncidentService` / `ReviewService`），含 JSON 持久化与 `service.py` CLI。
- `scenario.py`：合成资料上的标准值班流程，自带 26 项断言，生成
  `out/report.json`（完整结论）与 `out/state.json`（可继续操作的工作台）。
- `webapp.py`：标准库 `http.server` 实现的可视化工作台 + JSON API
  （`GET /api/overview`、`/api/triage`、`POST /api/call/<method>` 等）。
- `test_*.py`：57 个 unittest 用例，覆盖上述全部规则与 Web 链路。

## Python API 速览

```python
from service import OfflineService
from service import ClosureBlocked, StaleBasisRejected, BroadExitLimitRejected

svc = OfflineService.bootstrap("records")      # 导入 case-e / mitigate-1 / restore-1
print(svc.triage_report())                      # 归一化、重叠、口径对比、归属、正常窗口

svc.simulate_receipt("mitigate-1", at=56)       # 模拟执行回执
svc.group_observations("case-e", ["sample-c"])  # 归并
svc.request_evidence("sample-c")                # 提补证
svc.closure_check("case-e", at=62)              # -> closable=False + blockers
svc.split_incident("case-e", ["sample-c"], new_incident_id="case-c")

try:
    svc.close_incident("case-c", at=90)
except ClosureBlocked as exc:
    print(exc.blockers)                         # source_under_review ...

svc.renewal_check("mitigate-1", 78, basis=["case-e"])["allowed"]  # False
svc.supplement_restore("restore-1", ["daily-sync"], at=79)       # -> verified
svc.save("wb.json")
OfflineService.load("wb.json")
```

## 设计约定

- **只追加**：原始观察、通知、缓解令、回执、恢复报告均无编辑/删除接口；
  拆分、续延都以新记录承载并保留前后引用（`split_from`、`renewal_of`）。
- **时间**：整数相对分钟；`at > until` 视为过期；结案核对按 `at` 过滤
  尚未到点的回执/报告（不传 `at` 则取当前全部记录）。
- **错误码稳定**：`not_found`、`validation_rejected`、`approval_required`、
  `broad_exit_limit_rejected`、`stale_basis_rejected`、`closure_blocked`，
  CLI 以退出码 2/3 区分，Web API 返回 400/409。
- 资料目录可用 `--records` 指向同结构的其他目录；状态文件路径可用
  `--state` 任意指定。
