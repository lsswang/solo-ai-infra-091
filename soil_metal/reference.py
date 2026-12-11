"""朴素高精度参考解（oracle）。

完全不依赖树结构：取去重后的最新样点，按浓度排序后线性累计权重，
Decimal 精确比较求九十分位。测试中作为十进制对照基准，与两套引擎逐分区对齐。
另提供一个等权九十分位函数，用来坐实旧脚本被加密清洁点压低估值的问题。
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from .models import Q90_RATIO
from .engine import _BaseEngine, _SampleState  # 复用序次仲裁契约

if TYPE_CHECKING:
    from .models import SampleRecord
from .models import SampleRecord  # 仅用于类型注解


def dedupe_latest(records):
    """乱序流水中抽取每个样点的最新一版（返回 sample_id -> state）。"""
    latest: dict[str, _SampleState] = {}
    for r in records:
        cur = latest.get(r.sample_id)
        if cur is None or r.revision > cur.revision:
            latest[r.sample_id] = _SampleState(
                r.revision, r.zone_id, r.value, r.weight
            )
    return latest


def weighted_q90(pairs) -> Decimal | None:
    """pairs: 可迭代的 (浓度, 权重)。升序累计，首个累计占比 >= 0.9 处的浓度。"""
    bucket: dict[Decimal, Decimal] = {}
    for value, weight in pairs:
        bucket[value] = bucket.get(value, Decimal(0)) + weight
    if not bucket:
        return None
    total = sum(bucket.values(), Decimal(0))
    target = total * Q90_RATIO
    cumulative = Decimal(0)
    for value in sorted(bucket):
        cumulative += bucket[value]
        if cumulative >= target:
            return value
    return None  # pragma: no cover


def equal_weight_q90(values) -> Decimal | None:
    """旧脚本口径：所有样点等权排序取九十分位（最近秩定义）。"""
    vals = sorted(values)
    if not vals:
        return None
    # 与加权口径保持同一“首个累计占比 >= 0.9”语义，每点权重 1
    k = len(vals)
    target = Decimal(k) * Q90_RATIO
    cumulative = 0
    for i, v in enumerate(vals, start=1):
        cumulative = Decimal(i)
        if cumulative >= target:
            return v
    return vals[-1]  # pragma: no cover


def reference_estimates(records) -> dict[str, Decimal]:
    """全量参考解：分区 -> 加权九十分位。"""
    latest = dedupe_latest(records)
    zones: dict[str, list[tuple[Decimal, Decimal]]] = {}
    for state in latest.values():
        zones.setdefault(state.zone_id, []).append((state.value, state.weight))
    return {z: weighted_q90(pairs) for z, pairs in zones.items()}  # type: ignore[return-value]


class OracleEngine(_BaseEngine):
    """与引擎同接口的 oracle：每次发布全量朴素重算，专供交叉核验。"""

    name = "oracle"

    def _add_contribution(self, record: SampleRecord) -> None:
        return None

    def _remove_contribution(self, state: _SampleState) -> None:
        return None

    def estimate(self, zone_id: str) -> "object | None":
        from .models import ZoneEstimate

        pairs = [
            (s.value, s.weight)
            for s in self._samples.values()
            if s.zone_id == zone_id
        ]
        if not pairs:
            return None
        q90 = weighted_q90(pairs)
        total = sum(w for _, w in pairs)
        return ZoneEstimate(
            zone_id=zone_id,
            q90=q90,  # type: ignore[arg-type]
            total_weight=total,
            sample_count=len(pairs),
            latest_revision=self._zone_revision[zone_id],
            data_version=self._data_version,
        )
