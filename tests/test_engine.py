"""核算模块测试：去重序次、权重不变性、定值还原、平移缩放、乱序切批、十进制对齐。"""

from decimal import Decimal

import pytest

from soil_metal import (
    OracleEngine,
    SampleRecord,
    ScanEngine,
    TreapEngine,
    equal_weight_q90,
    reference_estimates,
    weighted_q90,
)

ENGINES = [TreapEngine, ScanEngine, OracleEngine]
D = Decimal


def rec(sid, rev, zone, value, weight="1"):
    return SampleRecord(str(sid), rev, str(zone), D(str(value)), D(str(weight)))


@pytest.fixture(params=ENGINES)
def engine(request):
    return request.param()


# ----------------------------------------------------------------------
# 1. 重复投递与落后序次仲裁
# ----------------------------------------------------------------------

def test_duplicate_same_revision_is_idempotent(engine):
    r1 = rec("S1", 1, "Z", "12.5", "3")
    r1_dup = rec("S1", 1, "Z", "12.5", "3")
    a1 = engine.apply(r1)
    a2 = engine.apply(r1_dup)
    assert a1.accepted and a1.reason == "applied"
    assert not a2.accepted and a2.reason == "duplicate"
    assert engine.data_version() == 1
    est = engine.estimate("Z")
    assert est.q90 == D("12.5") and est.sample_count == 1


def test_stale_revision_rejected_and_state_unchanged(engine):
    engine.apply(rec("S1", 3, "Z", "50", "2"))
    stale = engine.apply(rec("S1", 2, "Z", "999", "2"))
    assert not stale.accepted and stale.reason == "stale_revision"
    assert engine.data_version() == 1
    assert engine.estimate("Z").q90 == D("50")


def test_new_revision_replaces_old_contribution(engine):
    engine.apply(rec("S1", 1, "Z", "10", "1"))
    engine.apply(rec("S1", 2, "Z", "90", "1"))
    est = engine.estimate("Z")
    assert est.sample_count == 1
    assert est.q90 == D("90")
    assert est.latest_revision == 2


def test_sample_can_move_zone_on_revision(engine):
    engine.apply(rec("S1", 1, "A", "10", "1"))
    engine.apply(rec("S2", 1, "B", "20", "1"))
    engine.apply(rec("S1", 2, "B", "30", "1"))
    assert engine.estimate("A") is None  # 旧分区贡献已随修订摘除
    assert engine.estimate("B").sample_count == 2


# ----------------------------------------------------------------------
# 2. 权重等比放缩不变性
# ----------------------------------------------------------------------

@pytest.mark.parametrize("factor", ["37", "1000", "0.0001", "0.00001", "12.5"])
def test_weight_scaling_invariance(engine, factor):
    base = [
        rec("a", 1, "Z", "5", "1"),
        rec("b", 1, "Z", "15", "2"),
        rec("c", 1, "Z", "25", "3"),
        rec("d", 1, "Z", "35", "4"),
        rec("e", 1, "Z", "95", "0.5"),
    ]
    for r in base:
        engine.apply(r)
    q0 = engine.estimate("Z").q90

    scaled = type(engine)()
    f = D(factor)
    for r in base:
        scaled.apply(
            SampleRecord(r.sample_id, r.revision, r.zone_id, r.value, r.weight * f)
        )
    assert scaled.estimate("Z").q90 == q0


def test_extreme_weight_disparity_same_constant(engine):
    # 全分区同一常量，权重再悬殊也必须原样还出该定值
    weights = ["0.00001", "1", "999999", "0.0000001", "1234567.89"]
    for i, w in enumerate(weights):
        engine.apply(rec(f"c{i}", 1, "Z", "42.00", w))
    est = engine.estimate("Z")
    assert est.q90 == D("42.00")


# ----------------------------------------------------------------------
# 3. 读数平移与正比例放大缩小（等变响应）
# ----------------------------------------------------------------------

def test_value_shift_equivariance(engine):
    base = [rec(i, 1, "Z", v, w) for i, (v, w) in enumerate(
        [("3", "1"), ("7", "2"), ("11", "1"), ("19", "3"), ("23", "2")]
    )]
    for r in base:
        engine.apply(r)
    q0 = engine.estimate("Z").q90
    shifted = type(engine)()
    for r in base:
        shifted.apply(SampleRecord(
            r.sample_id, r.revision, r.zone_id, r.value + D("6.25"), r.weight
        ))
    assert shifted.estimate("Z").q90 == q0 + D("6.25")


@pytest.mark.parametrize("k", ["3", "0.25", "100"])
def test_value_scale_equivariance(engine, k):
    k = D(k)
    base = [rec(i, 1, "Z", v, w) for i, (v, w) in enumerate(
        [("3.2", "1"), ("7.7", "2"), ("11.1", "1"), ("19.9", "3"), ("23.5", "2")]
    )]
    for r in base:
        engine.apply(r)
    q0 = engine.estimate("Z").q90
    scaled = type(engine)()
    for r in base:
        scaled.apply(SampleRecord(
            r.sample_id, r.revision, r.zone_id, r.value * k, r.weight
        ))
    assert scaled.estimate("Z").q90 == q0 * k


# ----------------------------------------------------------------------
# 4. 乱序、切批、去重零误差 + 十进制高精度对齐 oracle
# ----------------------------------------------------------------------

def _make_stream(seed=11):
    import random
    rng = random.Random(seed)
    stream = []
    for sid in range(120):
        zone = f"Z{sid % 6}"
        nrev = rng.randint(1, 5)
        for rev in range(1, nrev + 1):
            val = f"{rng.randint(1, 400)}.{rng.randint(0, 99):02d}"
            w = f"{rng.randint(1, 500)}.{rng.randint(0, 99):02d}"
            stream.append(rec(f"S{sid}", rev, zone, val, w))
    rng.shuffle(stream)
    return stream


def test_shuffled_and_batched_equals_one_shot(engine):
    stream = _make_stream()
    one_shot = type(engine)()
    one_shot.apply_batch(stream)

    # 切成大小不均的多批，且再次洗牌
    import random
    rng = random.Random(99)
    shuffled = stream[:]
    rng.shuffle(shuffled)
    batched = type(engine)()
    cuts = [0, 7, 80, 83, 200, 410, len(shuffled)]
    for a, b in zip(cuts, cuts[1:]):
        batched.apply_batch(shuffled[a:b])

    ref = reference_estimates(stream)
    for zone in ref:
        e1 = one_shot.estimate(zone)
        e2 = batched.estimate(zone)
        assert e1.q90 == e2.q90 == ref[zone]
        assert e1.total_weight == e2.total_weight
        assert e1.sample_count == e2.sample_count
        assert e1.latest_revision == e2.latest_revision


def test_decimal_alignment_with_oracle_on_awkward_values(engine):
    # 刻意选取二进制浮点不友好、且累计占比压在 0.9 边界附近的数据
    rows = [
        ("S1", "Z", "0.1", "0.3"),
        ("S2", "Z", "0.2", "0.7"),
        ("S3", "Z", "1.005", "1.1"),
        ("S4", "Z", "2.0005", "2.3"),
        ("S5", "Z", "3.7", "0.9"),
        ("S6", "Z", "80.00", "4.0"),
        ("S7", "Z", "80.01", "0.0001"),
        ("S8", "Z", "120.300", "0.0099"),
    ]
    for sid, zone, val, w in rows:
        engine.apply(rec(sid, 1, zone, val, w))
    oracle_q90 = weighted_q90([(D(v), D(w)) for _, _, v, w in rows])
    assert engine.estimate("Z").q90 == oracle_q90
    # 必须是精确十进制值，不允许出现浮点尾差
    assert str(engine.estimate("Z").q90) == str(oracle_q90)


def test_publish_carries_monotonic_data_version(engine):
    engine.apply(rec("a", 1, "Z", "1", "1"))
    v1 = engine.estimate("Z").data_version
    engine.apply(rec("a", 2, "Z", "2", "1"))
    v2 = engine.estimate("Z").data_version
    assert v2 == v1 + 1
    # 拒收不推进序次
    engine.apply(rec("a", 1, "Z", "9", "1"))
    assert engine.estimate("Z").data_version == v2


# ----------------------------------------------------------------------
# 5. 坐实旧口径缺陷：等权排序被加密清洁点压低
# ----------------------------------------------------------------------

def test_equal_weight_naive_masks_pollution_but_weighted_reveals_it():
    # 污染片区 P：矿尾侧 8 个高浓度大权重代表点；
    # 外围清洁缓冲区被加密成 92 个低浓度小面积代表点（同片混算的旧口径）
    polluted = [(D("85") + D(i) / 10, D("10")) for i in range(8)]   # 大权重
    clean = [(D("5") + D(i) / 100, D("0.1")) for i in range(92)]     # 海量清洁点
    all_pairs = polluted + clean

    naive = equal_weight_q90([v for v, _ in all_pairs])
    weighted = weighted_q90(all_pairs)

    # 旧等权口径：90 分位被压在清洁区，漏报
    assert naive < D("80")
    # 新加权口径：代表面积把估值顶回污染区
    assert weighted >= D("80")


def test_stratified_zones_keep_polluted_zone_independent():
    # 分区核算后，清洁缓冲区再怎么加密也污染不了隔壁污染片区的估值
    eng = TreapEngine()
    for i in range(120):  # 缓冲区 B：上百个加密清洁点
        eng.apply(rec(f"B{i}", 1, "B", f"{2 + i % 5}.{i % 10:02d}", "0.2"))
    for i in range(6):    # 污染片区 P：少量大面积代表点
        eng.apply(rec(f"P{i}", 1, "P", f"{82 + i}.5", "20"))
    assert eng.estimate("B").q90 < D("10")
    assert eng.estimate("P").q90 >= D("80")
