"""离线流量研判：采样换算、重叠观测、采样率变更、归属与正常窗口核对。

所有函数只处理本地合成记录，不访问网络。
时间为相对分钟，区间按半开区间 ``[start, end)`` 处理，因此端点相接
（例如 [30,40] 与 [40,50]）不算重叠。
"""
from __future__ import annotations

from fractions import Fraction
from typing import Any, Iterable, Mapping, Sequence

# 视为“整个出口 / 汇聚共享面”的范围标识。仅凭总计数不得对这些范围做整面限制。
BROAD_EXIT_SCOPES = frozenset({"shared", "exit", "all", "*", "region", "whole-exit"})

# 重叠观测归一化估计值的相对容差；在容差内视为相互印证。
DEFAULT_CORROBORATION_TOLERANCE = Fraction(1, 10)

# 默认异常增长研判线（归一化口径）。仅用于给出标签，原始数值始终保留。
DEFAULT_GROWTH_THRESHOLD = Fraction(1, 2)


# ---------------------------------------------------------------------------
# 基础换算
# ---------------------------------------------------------------------------

def as_fraction_pair(value: Sequence[int] | None) -> Fraction | None:
    """把 ``[分子, 分母]`` 的采样比例转成 Fraction。"""
    if not value or len(value) != 2:
        return None
    numerator, denominator = value
    if not isinstance(numerator, int) or not isinstance(denominator, int):
        return None
    if denominator == 0 or numerator <= 0:
        raise ValueError(f"采样比例无效: {value!r}")
    return Fraction(numerator, denominator)


def coverage_of(sample: Mapping[str, Any]) -> Fraction:
    """单条观测的计数覆盖比例，例如 sampling=[1,4] -> 1/4。"""
    coverage = as_fraction_pair(sample.get("sampling"))
    if coverage is None:
        raise ValueError(f"记录 {sample.get('id')!r} 缺少 sampling 比例")
    return coverage


def estimated_total(sample: Mapping[str, Any]) -> Fraction:
    """按该记录自己的采样口径反推全量：count / coverage。"""
    count = sample.get("count")
    if not isinstance(count, (int, float)) or isinstance(count, bool):
        raise ValueError(f"记录 {sample.get('id')!r} 缺少 count")
    return Fraction(count) / coverage_of(sample)


def fraction_number(value: Fraction) -> int | float:
    """Fraction 转 JSON 友好数字：整数就给 int，否则给 float。"""
    return value.numerator // value.denominator if value.denominator == 1 else float(value)


def interval_of(record: Mapping[str, Any], key: str = "interval") -> tuple[int, int] | None:
    interval = record.get(key)
    if not interval or len(interval) != 2:
        return None
    return int(interval[0]), int(interval[1])


def overlap_span(
    left: Sequence[int] | None, right: Sequence[int] | None
) -> tuple[int, int] | None:
    """两个半开区间的重叠段；不重叠（含仅端点相接）返回 None。"""
    if not left or not right:
        return None
    start = max(left[0], right[0])
    end = min(left[1], right[1])
    return (start, end) if start < end else None


def overlap_length(
    left: Sequence[int] | None, right: Sequence[int] | None
) -> int:
    span = overlap_span(left, right)
    return 0 if span is None else span[1] - span[0]


# ---------------------------------------------------------------------------
# 观测抽取
# ---------------------------------------------------------------------------

def is_flow_observation(record: Mapping[str, Any]) -> bool:
    """flows 材料中带 count/sampling/interval 的才是流量观测。"""
    return all(key in record for key in ("count", "sampling", "interval"))


def flow_observations(sources: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    rows = list(sources.get("flows", ()))
    return [dict(row) for row in rows if is_flow_observation(row)]


def rate_changes(sources: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    rows = list(sources.get("flows", ()))
    changes = [dict(row) for row in rows if "at" in row and "sampling" in row and "count" not in row]
    return sorted(changes, key=lambda row: (row.get("collector", ""), row["at"]))


# ---------------------------------------------------------------------------
# 采样率变更日历
# ---------------------------------------------------------------------------

class RateCalendar:
    """记录各采集端采样率变更，回答某时刻生效的口径。"""

    def __init__(self, changes: Iterable[Mapping[str, Any]] = ()):
        self._changes: dict[str, list[dict[str, Any]]] = {}
        for change in changes:
            collector = change["collector"]
            self._changes.setdefault(collector, []).append(dict(change))
        for rows in self._changes.values():
            rows.sort(key=lambda row: row["at"])

    @classmethod
    def from_sources(cls, sources: Mapping[str, Sequence[Mapping[str, Any]]]) -> "RateCalendar":
        return cls(rate_changes(sources))

    def ratio_at(self, collector: str, at: int) -> Fraction | None:
        """at 时刻（含变更点之后）生效的采样比例。"""
        result = None
        for change in self._changes.get(collector, ()):  # 已按 at 排序
            if change["at"] <= at:
                result = as_fraction_pair(change["sampling"])
            else:
                break
        return result

    def changes_for(self, collector: str) -> list[dict[str, Any]]:
        return list(self._changes.get(collector, ()))

    def crossing_change(
        self, collector: str, before: Sequence[int], after: Sequence[int]
    ) -> dict[str, Any] | None:
        """找到分隔前后两个区间的采样率变更点（端点落在两区间之间）。"""
        for change in self._changes.get(collector, ()):
            at = change["at"]
            if before[1] <= at <= after[0] or before[0] <= at <= after[1]:
                return dict(change)
        return None


# ---------------------------------------------------------------------------
# 重叠观测分组：不允许简单相加
# ---------------------------------------------------------------------------

def observations_related(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """两条观测是否描述同一出口/区段现象，需要做重叠核对。

    判定依据（满足其一）：
    * 带相同 trace；
    * 同一 collector 且时间区间重叠。
    仅相同 scope 但时间不重叠不算重叠观测。
    """
    if left.get("trace") and left.get("trace") == right.get("trace"):
        return overlap_span(left.get("interval"), right.get("interval")) is not None or \
            left.get("interval") == right.get("interval")
    if left.get("collector") == right.get("collector"):
        return overlap_span(left.get("interval"), right.get("interval")) is not None
    return False


def find_overlap_groups(
    observations: Sequence[Mapping[str, Any]],
) -> list[list[str]]:
    """用并查集把相互重叠/同 trace 的观测归成重叠组。"""
    ids = [obs["id"] for obs in observations]
    index = {obs["id"]: pos for pos, obs in enumerate(observations)}
    parent = list(range(len(observations)))

    def find(pos: int) -> int:
        while parent[pos] != pos:
            parent[pos] = parent[parent[pos]]
            pos = parent[pos]
        return pos

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i, left in enumerate(observations):
        for right in observations[i + 1:]:
            if observations_related(left, right):
                union(i, index[right["id"]])

    groups: dict[int, list[str]] = {}
    for pos, identifier in enumerate(ids):
        groups.setdefault(find(pos), []).append(identifier)
    # 单元素且没有任何重叠边的不叫“重叠组”，但同 trace 组即使...这里组大小>=2才返回。
    return [members for members in groups.values() if len(members) >= 2]


def reconcile_overlap_group(
    members: Sequence[Mapping[str, Any]],
    tolerance: Fraction = DEFAULT_CORROBORATION_TOLERANCE,
) -> dict[str, Any]:
    """对一组重叠观测做非加和核对。

    重叠观测是对同一现象的不同采样视角，naive_sum 只用于展示“错误口径”；
    归一化估计一致（容差内）时按相互印证取峰值，否则给出区间而不制造单一总数。
    """
    estimates = {obs["id"]: estimated_total(obs) for obs in members}
    naive_sum = sum(estimates.values(), Fraction(0))
    low = min(estimates.values())
    high = max(estimates.values())
    spread = (high - low) / low if low else Fraction(0)
    corroborated = spread <= tolerance
    reconciled = high if corroborated else None
    intervals = [interval_of(obs) for obs in members]
    return {
        "ids": [obs["id"] for obs in members],
        "naive_sum_if_added": fraction_number(naive_sum),
        "forbidden": "overlapping_observations_must_not_be_added",
        "estimates": {key: fraction_number(value) for key, value in estimates.items()},
        "estimate_range": [fraction_number(low), fraction_number(high)],
        "corroborated": corroborated,
        "reconciled": fraction_number(reconciled) if reconciled is not None else None,
        "method": "corroborated_peak" if corroborated else "divergent_range_no_total",
        "intervals": intervals,
    }


# ---------------------------------------------------------------------------
# 采样率变更前后的异常对比
# ---------------------------------------------------------------------------

def compare_across_rate_change(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    change: Mapping[str, Any] | None = None,
    threshold: Fraction = DEFAULT_GROWTH_THRESHOLD,
) -> dict[str, Any]:
    """按各自采样口径归一化后比较，并明确标记口径切换。

    同时给出两个常见错误口径的结果，供值班员识别陷阱：
    * 直接比原始 count（620 -> 400 会误判为下降）；
    * 用变更前比例套变更后记录（会得到错误的 800）。
    """
    before_est = estimated_total(before)
    after_est = estimated_total(after)
    growth = (after_est - before_est) / before_est if before_est else None
    old_ratio = coverage_of(before)
    wrong_old_caliber_after = Fraction(after.get("count", 0)) / old_ratio

    raw_before = Fraction(before.get("count", 0))
    raw_after = Fraction(after.get("count", 0))
    raw_ratio = raw_after / raw_before if raw_before else None

    return {
        "before_id": before["id"],
        "after_id": after["id"],
        "collector": after.get("collector", before.get("collector")),
        "changed_at": None if change is None else change.get("at"),
        "before_sampling": list(before.get("sampling", [])),
        "after_sampling": list(after.get("sampling", [])),
        "before_estimated": fraction_number(before_est),
        "after_estimated": fraction_number(after_est),
        "growth": fraction_number(growth) if growth is not None else None,
        "anomaly_growth": bool(growth is not None and growth >= threshold),
        "threshold": fraction_number(threshold),
        "caliber_changed": coverage_of(before) != coverage_of(after),
        "rule": "each_record_uses_its_own_sampling; no_single_caliber_across_change",
        "raw_count_ratio_misleading": fraction_number(raw_ratio) if raw_ratio is not None else None,
        "raw_count_apparent_direction": (
            "down" if raw_ratio is not None and raw_ratio < 1 else "up"
        ),
        "wrong_apply_before_ratio_to_after": fraction_number(wrong_old_caliber_after),
    }


# ---------------------------------------------------------------------------
# 归属与业务窗口核对
# ---------------------------------------------------------------------------

def active_mappings(
    sources: Mapping[str, Sequence[Mapping[str, Any]]], scope: str, at: int | None = None
) -> list[dict[str, Any]]:
    """某 scope 在 at（默认取生效最晚且已生效）有效的设备归属映射。"""
    schedule = sources.get("schedule", ())
    result = []
    for row in schedule:
        # 设备归属映射带 effective；带 period+role 的是业务窗口，不是映射。
        if row.get("scope") != scope or "role" not in row or "effective" not in row:
            continue
        effective = row.get("effective")
        if at is None or effective is None or effective <= at:
            result.append(dict(row))
    return result


def independent_origins_for_trace(
    sources: Mapping[str, Sequence[Mapping[str,Any]]], trace: str
) -> list[dict[str, Any]]:
    """有独立证据支持的 trace -> scope 来源确认（如 confirmed-origin）。"""
    return [
        dict(row)
        for row in sources.get("schedule", ())
        if row.get("trace") == trace and row.get("scope") and "received_at" in row
    ]


def business_windows(
    sources: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """各地按计划提交的业务窗口（schedule 中带 period 与 role 的记录）。"""
    return [dict(row) for row in sources.get("schedule", ()) if "period" in row and "role" in row]


def explain_normal_backhaul(
    observations: Sequence[Mapping[str, Any]],
    sources: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """把按计划执行的批次回传单独说明，并量化与观测区间的重叠。"""
    explanations = []
    for job in business_windows(sources):
        window = job["period"]
        overlaps = []
        for obs in observations:
            span = overlap_span(obs.get("interval"), window)
            if span is not None:
                obs_len = max(1, obs["interval"][1] - obs["interval"][0])
                overlaps.append({
                    "observation": obs["id"],
                    "observation_interval": list(obs["interval"]),
                    "overlap": list(span),
                    "fraction_of_observation": fraction_number(
                        Fraction(span[1] - span[0], obs_len)
                    ),
                })
        explanations.append({
            "job": job["id"],
            "scope": job.get("scope"),
            "role": job.get("role"),
            "window": list(window),
            "verified_normal": True,
            "overlaps": overlaps,
            "statement": (
                f"{job.get('role')} 为已核实的计划回传窗口 {list(window)}，"
                "与重叠观测分别列示，不并入异常总量，且处置时应保持该通道。"
            ),
        })
    return explanations


def attribute_observation(
    obs: Mapping[str, Any],
    sources: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    """汇总 scope 自报、设备映射、独立 trace 来源，给出归属结论。"""
    basis: list[dict[str, Any]] = []
    reported_scope = obs.get("scope")
    scope = reported_scope
    trace = obs.get("trace")
    attributed_scope: str | None = None
    role: str | None = None

    if scope and scope != "unknown":
        attributed_scope = scope
        basis.append({"kind": "observation_scope", "id": obs.get("id"), "scope": scope})
        interval = interval_of(obs)
        at = interval[0] if interval else None
        for mapping in active_mappings(sources, scope, at):
            role = mapping.get("role")
            basis.append({"kind": "device_mapping", "id": mapping["id"], "role": role})

    confirmed_scope: str | None = None
    if trace:
        for origin in independent_origins_for_trace(sources, trace):
            basis.append({
                "kind": "independent_origin",
                "id": origin["id"],
                "scope": origin["scope"],
                "received_at": origin.get("received_at"),
            })
            # 独立证据优先级最高：trace 来源确认可以校正观测自报 scope。
            confirmed_scope = origin["scope"]
            attributed_scope = origin["scope"]
            for mapping in active_mappings(sources, origin["scope"]):
                role = mapping.get("role", role)
                basis.append({"kind": "device_mapping", "id": mapping["id"], "role": role})

    has_independent_origin = confirmed_scope is not None
    if has_independent_origin:
        # 独立 trace 来源优先级最高，attributed_scope 已在上面设置。
        status = "attributed"
    elif scope and scope != "unknown":
        status = "attributed"
    else:
        status = "unattributed"
        attributed_scope = None

    return {
        "observation": obs["id"],
        "status": status,
        "scope": attributed_scope if status == "attributed" else None,
        "reported_scope": reported_scope,
        "confirmed_scope": confirmed_scope,
        "role": role,
        "evidence": basis,
        "action": None if status == "attributed" else "request_supplementary_evidence",
    }


# ---------------------------------------------------------------------------
# 总研判入口
# ---------------------------------------------------------------------------

def analyze(
    sources: Mapping[str, Sequence[Mapping[str, Any]]],
    growth_threshold: Fraction = DEFAULT_GROWTH_THRESHOLD,
) -> dict[str, Any]:
    """对三份本地材料执行完整离线研判，返回 JSON 友好的结构化结论。"""
    observations = flow_observations(sources)
    obs_by_id = {obs["id"]: obs for obs in observations}
    calendar = RateCalendar.from_sources(sources)

    annotated: list[dict[str, Any]] = []
    for obs in observations:
        item: dict[str, Any] = {
            "id": obs["id"],
            "collector": obs.get("collector"),
            "scope": obs.get("scope"),
            "trace": obs.get("trace"),
            "interval": list(obs["interval"]),
            "count": obs["count"],
            "sampling": list(obs["sampling"]),
            "coverage": f"{coverage_of(obs).numerator}/{coverage_of(obs).denominator}",
            "estimated_total": fraction_number(estimated_total(obs)),
        }
        # 区间为半开 [lo, hi)，口径应取区间开始时生效的比例：
        # 变更点恰在 hi（如 [30,40) 与 at=40）不属于区间内部。
        ratio_at_start = calendar.ratio_at(obs["collector"], obs["interval"][0])
        straddled = [
            dict(change) for change in calendar.changes_for(obs["collector"])
            if obs["interval"][0] < change["at"] < obs["interval"][1]
        ]
        item["regime_sampling_at_start"] = (
            [ratio_at_start.numerator, ratio_at_start.denominator]
            if ratio_at_start else None
        )
        item["caliber_matches_regime"] = (
            ratio_at_start is None or ratio_at_start == coverage_of(obs)
        )
        item["straddles_rate_change"] = straddled
        annotated.append(item)

    group_ids = find_overlap_groups(observations)
    overlap_groups = [
        reconcile_overlap_group([obs_by_id[i] for i in members]) for members in group_ids
    ]
    overlap_index: dict[str, list[str]] = {}
    for group in overlap_groups:
        for identifier in group["ids"]:
            overlap_index[identifier] = [x for x in group["ids"] if x != identifier]
    for item in annotated:
        item["overlaps"] = overlap_index.get(item["id"], [])

    # 采样率变更前后的成对比较：同一 collector、被变更点分开的相邻区间。
    comparisons = []
    changes = rate_changes(sources)
    for change in changes:
        collector = change["collector"]
        at = change["at"]
        before_candidates = [
            obs for obs in observations
            if obs.get("collector") == collector and obs["interval"][1] <= at
        ]
        after_candidates = [
            obs for obs in observations
            if obs.get("collector") == collector and obs["interval"][0] >= at
        ]
        for before in before_candidates:
            for after in after_candidates:
                comparisons.append(
                    compare_across_rate_change(before, after, change, growth_threshold)
                )

    attribution = {
        obs["id"]: attribute_observation(obs, sources) for obs in observations
    }
    backhaul = explain_normal_backhaul(observations, sources)

    broad_total_warning = None
    if overlap_groups:
        broad_total_warning = (
            "同一出口存在重叠观测与计划回传；禁止把归一化总数相加后对整个共享出口限流，"
            "应按独立来源与归属 scope 分别处置。"
        )

    return {
        "observations": annotated,
        "overlap_groups": overlap_groups,
        "rate_changes": changes,
        "caliber_comparisons": comparisons,
        "attribution": attribution,
        "normal_backhaul": backhaul,
        "broad_exit_guard": broad_total_warning,
    }


def _main() -> int:
    import argparse
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from records_view import load_sources

    parser = argparse.ArgumentParser(description="输出本地合成材料的离线研判 JSON")
    parser.add_argument("--records", default=str(Path(__file__).with_name("records")))
    args = parser.parse_args()
    print(json.dumps(analyze(load_sources(Path(args.records))),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
