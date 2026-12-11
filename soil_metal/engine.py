"""分层不等概率核算引擎（两种实现，同一契约）。

共同职责
--------
* 去重 + 序次仲裁：同一样点只保留最新修订序次；重复投递（同序次）、
  落后序次一律拒收，且不改变任何分区数据与数据序次。
* 按分区折算**加权**九十分位（依据各自代表权重，而非等权排序）。
* 每次被采纳的修订都会推进全局数据序次 ``data_version``，供立项台隔离旧序次。

两种思路
--------
:class:`TreapEngine`  每分区常驻按浓度排序的加权 Treap，单点修订 O(log n)，
                      查询 O(log n)，常驻空间与结构维护成本更高（默认方案）。
:class:`ScanEngine`   只存去重后的最新 (浓度, 权重) 对，修订时抽出命中分区
                      重排扫描，内存更轻省，单区重算延迟随分区样点数线性增长。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal

from .models import ApplyResult, SampleRecord, ZoneEstimate
from .treap import ZoneTreap


@dataclass(slots=True)
class _SampleState:
    """样点当前被采纳的版本。"""

    revision: int
    zone_id: str
    value: Decimal
    weight: Decimal


class _BaseEngine:
    name = "base"

    def __init__(self) -> None:
        # sample_id -> 当前最新状态
        self._samples: dict[str, _SampleState] = {}
        # 分区 -> 该分区当前最大修订序次
        self._zone_revision: dict[str, int] = {}
        # 全局数据序次：仅在采纳修订时递增
        self._data_version = 0

    # ---- 流水摄入 -------------------------------------------------------

    def apply(self, record: SampleRecord) -> ApplyResult:
        """喂入一笔化验流水，返回处置回执。"""
        current = self._samples.get(record.sample_id)
        if current is not None:
            if record.revision < current.revision:
                return ApplyResult(
                    record.sample_id, False, "stale_revision",
                    record.revision, record.zone_id, self._data_version,
                )
            if record.revision == current.revision:
                # 同序次重复投递（含乱序重发）：幂等忽略
                return ApplyResult(
                    record.sample_id, False, "duplicate",
                    record.revision, record.zone_id, self._data_version,
                )
            # 更新序次：先摘掉旧贡献，再挂上新版
            self._remove_contribution(current)

        self._add_contribution(record)
        self._samples[record.sample_id] = _SampleState(
            record.revision, record.zone_id, record.value, record.weight
        )
        self._zone_revision[record.zone_id] = max(
            self._zone_revision.get(record.zone_id, -1), record.revision
        )
        self._data_version += 1
        return ApplyResult(
            record.sample_id, True, "applied",
            record.revision, record.zone_id, self._data_version,
        )

    def apply_batch(self, records):
        """切批喂入：返回回执列表，乱序/分批结果与一次性喂入完全一致。"""
        return [self.apply(r) for r in records]

    # 由子类实现的贡献挂载/摘除
    def _add_contribution(self, record: SampleRecord) -> None:  # pragma: no cover
        raise NotImplementedError

    def _remove_contribution(self, state: _SampleState) -> None:  # pragma: no cover
        raise NotImplementedError

    # ---- 发布估值 -------------------------------------------------------

    def data_version(self) -> int:
        return self._data_version

    def zone_ids(self):
        return tuple(sorted(self._zone_revision))

    def estimate(self, zone_id: str) -> ZoneEstimate | None:
        raise NotImplementedError  # pragma: no cover

    def publish_all(self) -> dict[str, ZoneEstimate]:
        return {z: self.estimate(z) for z in self.zone_ids()}

    def snapshot(self, zone_id: str) -> ZoneEstimate | None:
        """立项台取数入口，等价于 :meth:`estimate`。"""
        return self.estimate(zone_id)


class TreapEngine(_BaseEngine):
    """思路一：分区增量 Treap，修订 O(log n)、查询 O(log n)。"""

    name = "treap"

    def __init__(self, seed: int = 20261211) -> None:
        super().__init__()
        self._rng = random.Random(seed)
        self._zones: dict[str, ZoneTreap] = {}

    def _zone(self, zone_id: str) -> ZoneTreap:
        z = self._zones.get(zone_id)
        if z is None:
            z = ZoneTreap(self._rng)
            self._zones[zone_id] = z
        return z

    def _add_contribution(self, record: SampleRecord) -> None:
        self._zone(record.zone_id).add_weight(record.value, record.weight)

    def _remove_contribution(self, state: _SampleState) -> None:
        self._zones[state.zone_id].remove_weight(state.value, state.weight)

    def estimate(self, zone_id: str) -> ZoneEstimate | None:
        treap = self._zones.get(zone_id)
        if treap is None or treap.root is None:
            return None
        return ZoneEstimate(
            zone_id=zone_id,
            q90=treap.weighted_quantile(),
            total_weight=treap.total_weight,
            sample_count=treap.sample_count,
            latest_revision=self._zone_revision[zone_id],
            data_version=self._data_version,
        )


class ScanEngine(_BaseEngine):
    """思路二：只存最新 (浓度, 权重) 对，命中分区重排扫描。

    单区结构为 ``{浓度: 该浓度累计权重}`` 加样点明细；修订时只重算命中分区，
    排序成本 O(k log k)（k 为该分区去重后的浓度键数）。
    """

    name = "scan"

    def __init__(self) -> None:
        super().__init__()
        # zone -> {value: 累计权重}
        self._zone_weights: dict[str, dict[Decimal, Decimal]] = {}
        self._zone_counts: dict[str, int] = {}

    def _add_contribution(self, record: SampleRecord) -> None:
        bucket = self._zone_weights.setdefault(record.zone_id, {})
        bucket[record.value] = bucket.get(record.value, Decimal(0)) + record.weight
        self._zone_counts[record.zone_id] = (
            self._zone_counts.get(record.zone_id, 0) + 1
        )

    def _remove_contribution(self, state: _SampleState) -> None:
        bucket = self._zone_weights[state.zone_id]
        remaining = bucket[state.value] - state.weight
        if remaining == 0:
            del bucket[state.value]
        else:
            bucket[state.value] = remaining
        self._zone_counts[state.zone_id] -= 1

    def estimate(self, zone_id: str) -> ZoneEstimate | None:
        bucket = self._zone_weights.get(zone_id)
        if not bucket:
            return None
        total_weight = sum(bucket.values(), Decimal(0))
        target = total_weight * Decimal("0.9")
        cumulative = Decimal(0)
        q90 = None
        for value in sorted(bucket):
            cumulative += bucket[value]
            if cumulative >= target:
                q90 = value
                break
        return ZoneEstimate(
            zone_id=zone_id,
            q90=q90,  # type: ignore[arg-type]
            total_weight=total_weight,
            sample_count=self._zone_counts[zone_id],
            latest_revision=self._zone_revision[zone_id],
            data_version=self._data_version,
        )
