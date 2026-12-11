"""立项台测试：越线切换、旧序次隔离、红线锁、名额用尽、立项单防改。"""

from decimal import Decimal

import pytest

from soil_metal import (
    ApprovalDecision,
    ApprovalDesk,
    REMEDIATION_THRESHOLD,
    SampleRecord,
    TreapEngine,
)

D = Decimal


def _engine_with_zone(zone="P1", values_weights=None, rev=1):
    eng = TreapEngine()
    values_weights = values_weights or [("70", "10"), ("75", "5")]
    for i, (v, w) in enumerate(values_weights):
        eng.apply(SampleRecord(f"{zone}-{i}", rev, zone, D(v), D(w)))
    return eng


@pytest.fixture()
def desk():
    d = ApprovalDesk()
    d.configure_quota("county-A", 2026, total=2)
    return d


# ----------------------------------------------------------------------
# 越线前常规监测；复测更正顶过 80 后立即转修复立项
# ----------------------------------------------------------------------

def test_correction_crossing_threshold_switches_to_project(desk):
    eng = _engine_with_zone()
    snap = eng.snapshot("P1")
    r1 = desk.approve(snap, "county-A", 2026)
    assert r1.decision is ApprovalDecision.ROUTINE_MONITORING
    assert r1.order_no is None

    # 复测更正：把一个样点修订到高浓度，加权九十分位被顶上 80
    eng.apply(SampleRecord("P1-0", 2, "P1", D("92.5"), D("10")))
    snap2 = eng.snapshot("P1")
    assert snap2.data_version > snap.data_version
    r2 = desk.approve(snap2, "county-A", 2026)
    assert r2.decision is ApprovalDecision.PROJECT_APPROVED
    assert r2.order_no is not None
    assert desk.remaining_quota("county-A", 2026) == 1


def test_threshold_boundary_is_inclusive(desk):
    eng = _engine_with_zone("P9", [("80", "9"), ("10", "1")])
    res = desk.approve(eng.snapshot("P9"), "county-A", 2026)
    assert res.decision is ApprovalDecision.PROJECT_APPROVED


# ----------------------------------------------------------------------
# 高浓度读数未动：单开红线锁 -> 红线冻结；名额耗光 -> 名额不足暂缓
# ----------------------------------------------------------------------

def test_redline_lock_freezes_over_limit_zone(desk):
    eng = _engine_with_zone("L1", [("85", "10"), ("90", "5")])
    desk.set_redline_lock("L1", True)
    res = desk.approve(eng.snapshot("L1"), "county-A", 2026)
    assert res.decision is ApprovalDecision.REDLINE_FROZEN
    assert desk.remaining_quota("county-A", 2026) == 2  # 冻结不占名额

    # 解锁后再报批，正常立项
    desk.set_redline_lock("L1", False)
    res2 = desk.approve(eng.snapshot("L1"), "county-A", 2026)
    assert res2.decision is ApprovalDecision.PROJECT_APPROVED


def test_quota_exhaustion_suspends_while_neighbor_still_approved(desk):
    over = [("88", "10"), ("91", "5")]
    z1 = _engine_with_zone("Q1", over)
    z2 = _engine_with_zone("Q2", over)
    z3 = _engine_with_zone("Q3", over)

    r1 = desk.approve(z1.snapshot("Q1"), "county-A", 2026)
    r2 = desk.approve(z2.snapshot("Q2"), "county-A", 2026)
    assert r1.decision is r2.decision is ApprovalDecision.PROJECT_APPROVED
    assert desk.remaining_quota("county-A", 2026) == 0

    r3 = desk.approve(z3.snapshot("Q3"), "county-A", 2026)
    assert r3.decision is ApprovalDecision.QUOTA_EXHAUSTED
    assert r3.order_no is None


def test_redline_takes_priority_over_quota(desk):
    eng = _engine_with_zone("X1", [("99", "1")])
    desk.set_redline_lock("X1", True)
    # 名额同时耗光
    other = _engine_with_zone("X2", [("99", "1")])
    desk.approve(other.snapshot("X2"), "county-A", 2026)
    desk.approve(_engine_with_zone("X3", [("99", "1")]).snapshot("X3"),
                 "county-A", 2026)
    assert desk.remaining_quota("county-A", 2026) == 0
    res = desk.approve(eng.snapshot("X1"), "county-A", 2026)
    assert res.decision is ApprovalDecision.REDLINE_FROZEN


def test_lock_and_quota_irrelevant_when_below_threshold(desk):
    eng = _engine_with_zone("S1", [("10", "1"), ("20", "1")])
    desk.set_redline_lock("S1", True)
    res = desk.approve(eng.snapshot("S1"), "county-A", 2026)
    assert res.decision is ApprovalDecision.ROUTINE_MONITORING


# ----------------------------------------------------------------------
# 旧序次隔离：未刷新序次的更正不能触发新批复
# ----------------------------------------------------------------------

def test_stale_snapshot_is_isolated(desk):
    # 序次 1：越线数据已报批并立项，名额占用 1
    eng = _engine_with_zone("V1", [("82", "10")])
    snap_v1 = eng.snapshot("V1")
    first = desk.approve(snap_v1, "county-A", 2026)
    assert first.decision is ApprovalDecision.PROJECT_APPROVED

    # 序次 2：复测更正后刷新，立项台已处理过更新序次
    eng.apply(SampleRecord("V1-0", 2, "V1", D("95"), D("10")))
    snap_v2 = eng.snapshot("V1")
    desk.approve(snap_v2, "county-A", 2026)
    quota_now = desk.remaining_quota("county-A", 2026)

    # 序次 1 的旧快照迟到/重发：落后于已处理序次，隔离，不产生任何副作用
    res = desk.approve(snap_v1, "county-A", 2026)
    assert res.decision is ApprovalDecision.STALE_ISOLATED
    assert desk.remaining_quota("county-A", 2026) == quota_now
    assert desk.is_stale(snap_v1) and not desk.is_stale(snap_v2)


def test_duplicate_same_version_is_reprocessed_not_stale(desk):
    # 同一快照重发：序次相等不算旧序次（落后才隔离）
    eng = _engine_with_zone("V2", [("70", "10")])
    snap = eng.snapshot("V2")
    r1 = desk.approve(snap, "county-A", 2026)
    r2 = desk.approve(snap, "county-A", 2026)
    assert r1.decision is r2.decision is ApprovalDecision.ROUTINE_MONITORING


# ----------------------------------------------------------------------
# 立项单按号回读、永久防改
# ----------------------------------------------------------------------

def test_order_immutable_and_readback_stable(desk):
    eng = _engine_with_zone("O1", [("86", "10"), ("92", "3")])
    res = desk.approve(eng.snapshot("O1"), "county-A", 2026)
    order_no = res.order_no
    order = desk.get_order(order_no)
    assert order.q90 == eng.snapshot("O1").q90
    assert order.threshold == REMEDIATION_THRESHOLD

    # 后续再怎么更正分区数据，历史立项单内容不变
    eng.apply(SampleRecord("O1-0", 2, "O1", D("150"), D("10")))
    again = desk.approve(eng.snapshot("O1"), "county-A", 2026)
    assert again.decision is ApprovalDecision.PROJECT_APPROVED
    assert again.order_no == order_no  # 不重复占用名额
    same = desk.get_order(order_no)
    assert same == order
    assert same.q90 == order.q90
    assert desk.remaining_quota("county-A", 2026) == 1

    # 冻结 dataclass 防写
    with pytest.raises(Exception):
        order.q90 = D("1")  # type: ignore[misc]


def test_unknown_zone_handling(desk):
    res = desk.approve(None, "county-A", 2026)
    assert res.decision is ApprovalDecision.UNKNOWN_ZONE
