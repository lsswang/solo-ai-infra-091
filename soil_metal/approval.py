"""农田修复立项台。

输入侧
------
* 核算模块发布的 :class:`ZoneEstimate`（加权九十分位 + 数据序次 data_version）
* 本侧管理的基本农田红线锁（按分区）
* 片区年度修复立项名额（按片区/年度的配额账本）

批复规则（按优先级）
--------------------
1. 旧序次隔离：凭落后于已处理序次的快照来报批，直接拒绝（STALE_ISOLATED），
   既不消耗名额也不改任何状态——复测更正未刷新前，审批维持原结论。
2. 红线冻结：估值达到/越过警戒线但红线锁处于锁定，转红线冻结。
3. 名额暂缓：越线且未落锁，但年度名额已耗光，转名额不足暂缓。
4. 准予立项：越线、未落锁、有名额，原子占用一个名额并生成不可变立项单。
5. 常规监测：估值未越线，无论锁与名额状态如何，维持常规监测。

已批复立项单按号回读，永远返回当初落库的内容（防篡改）。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from .models import REMEDIATION_THRESHOLD, ZoneEstimate


class ApprovalDecision(str, Enum):
    PROJECT_APPROVED = "project_approved"        # 启动修复立项
    ROUTINE_MONITORING = "routine_monitoring"    # 常规监测
    REDLINE_FROZEN = "redline_frozen"            # 红线冻结
    QUOTA_EXHAUSTED = "quota_exhausted"          # 名额不足暂缓
    STALE_ISOLATED = "stale_isolated"            # 旧序次隔离
    UNKNOWN_ZONE = "unknown_zone"                # 核算侧尚无该分区数据


@dataclass(frozen=True, slots=True)
class ProjectOrder:
    """不可变立项单，按号回读永远是这一份。"""

    order_no: str
    zone_id: str
    q90: Decimal
    threshold: Decimal
    data_version: int
    quota_bucket: str
    year: int


@dataclass(frozen=True, slots=True)
class ApprovalResult:
    decision: ApprovalDecision
    zone_id: str
    q90: Decimal | None
    data_version: int
    order_no: str | None
    reason: str


@dataclass(slots=True)
class _Quota:
    total: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return self.total - self.used


class ApprovalDesk:
    """立项台：红线锁 + 年度名额 + 序次隔离的联合审批。"""

    def __init__(self, threshold: Decimal = REMEDIATION_THRESHOLD) -> None:
        self._threshold = threshold
        # 分区 -> 红线锁（True 表示锁定/冻结）
        self._redline_locked: dict[str, bool] = {}
        # 名额账本键 (quota_bucket, year) -> 配额
        self._quotas: dict[tuple[str, int], _Quota] = {}
        # 分区 -> 已处理过的最大数据序次
        self._seen_version: dict[str, int] = {}
        # 立项单号 -> 不可变立项单
        self._orders: dict[str, ProjectOrder] = {}
        # 分区 -> 当前有效立项单号（一个分区同一轮只立一次，重复报批幂等）
        self._zone_order: dict[str, str] = {}
        self._order_seq = 0

    # ---- 本侧管理动作 ---------------------------------------------------

    def set_redline_lock(self, zone_id: str, locked: bool) -> None:
        self._redline_locked[zone_id] = locked

    def is_redline_locked(self, zone_id: str) -> bool:
        return self._redline_locked.get(zone_id, False)

    def configure_quota(self, quota_bucket: str, year: int, total: int) -> None:
        if total < 0:
            raise ValueError("年度名额不能为负")
        self._quotas[(quota_bucket, year)] = _Quota(total=total)

    def remaining_quota(self, quota_bucket: str, year: int) -> int:
        q = self._quotas.get((quota_bucket, year))
        return q.remaining if q is not None else 0

    # ---- 序次隔离 -------------------------------------------------------

    def is_stale(self, estimate: ZoneEstimate) -> bool:
        """落后于本台已处理序次即视为旧序次。"""
        seen = self._seen_version.get(estimate.zone_id)
        return seen is not None and estimate.data_version < seen

    # ---- 审批 -----------------------------------------------------------

    def approve(
        self,
        estimate: ZoneEstimate | None,
        quota_bucket: str,
        year: int,
    ) -> ApprovalResult:
        if estimate is None:
            return ApprovalResult(
                ApprovalDecision.UNKNOWN_ZONE, "", None, -1, None,
                "核算模块尚无该分区数据",
            )

        zone_id = estimate.zone_id
        # 1) 旧序次隔离：未刷新序次的更正/重发不产生新批复
        if self.is_stale(estimate):
            return ApprovalResult(
                ApprovalDecision.STALE_ISOLATED, zone_id, estimate.q90,
                estimate.data_version, None,
                f"数据序次 {estimate.data_version} 落后于已处理序次 "
                f"{self._seen_version[zone_id]}，隔离不批",
            )
        self._seen_version[zone_id] = estimate.data_version

        # 5) 未越线：高浓度读数未动，维持常规监测（锁/名额均不影响）
        if estimate.q90 < self._threshold:
            return ApprovalResult(
                ApprovalDecision.ROUTINE_MONITORING, zone_id, estimate.q90,
                estimate.data_version, None,
                f"加权九十分位 {estimate.q90} 未达警戒线 {self._threshold}",
            )

        # 已立过项的分区凭新序次再次报批：立项单永久有效，幂等回读
        existing = self._zone_order.get(zone_id)
        if existing is not None:
            order = self._orders[existing]
            return ApprovalResult(
                ApprovalDecision.PROJECT_APPROVED, zone_id, estimate.q90,
                estimate.data_version, order.order_no,
                "该分区已批复立项，立项单按号永久留存",
            )

        # 2) 红线冻结优先于名额判断
        if self.is_redline_locked(zone_id):
            return ApprovalResult(
                ApprovalDecision.REDLINE_FROZEN, zone_id, estimate.q90,
                estimate.data_version, None,
                "估值越线但基本农田红线锁锁定，转入红线冻结",
            )

        # 3) 名额不足暂缓
        quota = self._quotas.get((quota_bucket, year))
        if quota is None or quota.remaining <= 0:
            return ApprovalResult(
                ApprovalDecision.QUOTA_EXHAUSTED, zone_id, estimate.q90,
                estimate.data_version, None,
                f"{year} 年度片区 {quota_bucket} 修复立项名额已耗光，暂缓",
            )

        # 4) 准予立项：原子占名额、落不可变立项单
        quota.used += 1
        self._order_seq += 1
        order_no = f"XM-{year}-{self._order_seq:06d}"
        order = ProjectOrder(
            order_no=order_no,
            zone_id=zone_id,
            q90=estimate.q90,
            threshold=self._threshold,
            data_version=estimate.data_version,
            quota_bucket=quota_bucket,
            year=year,
        )
        self._orders[order_no] = order
        self._zone_order[zone_id] = order_no
        return ApprovalResult(
            ApprovalDecision.PROJECT_APPROVED, zone_id, estimate.q90,
            estimate.data_version, order_no,
            f"加权九十分位 {estimate.q90} 越过警戒线 {self._threshold}，启动修复立项",
        )

    # ---- 立项单回读（防篡改）-------------------------------------------

    def get_order(self, order_no: str) -> ProjectOrder:
        return self._orders[order_no]

    def has_order(self, order_no: str) -> bool:
        return order_no in self._orders

    def zone_order_no(self, zone_id: str) -> str | None:
        return self._zone_order.get(zone_id)

    def all_orders(self) -> tuple[ProjectOrder, ...]:
        return tuple(self._orders.values())
