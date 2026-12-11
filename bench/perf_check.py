"""十五万笔化验流水性能验收。

验收线（题目要求）:
  * 全量 150,000 条（含重发/更正）算完 <= 2500 ms
  * 单点更正刷新 <= 2 ms
  * 进程常驻内存 <= 128 MB
另对 Treap / Scan 两套引擎做结果交叉核验，并与朴素 oracle 逐分区十进制对齐。
"""

from __future__ import annotations

import argparse
import random
import resource
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from soil_metal import (
    OracleEngine,
    SampleRecord,
    ScanEngine,
    TreapEngine,
)

TOTAL_RECORDS = 150_000
UNIQUE_SAMPLES = 90_000
ZONE_COUNT = 60
DEADLINE_FULL_MS = 2500.0
DEADLINE_UPDATE_MS = 2.0
LIMIT_RSS_MB = 128.0


def generate_stream(seed: int = 20261211):
    """模拟县域普查流水：缓冲区加密清洁点 + 矿尾少量大权重污染点，含重发更正。"""
    rng = random.Random(seed)
    stream: list[SampleRecord] = []
    # 记住每个样点的首版记录，用于制造内容一致的同序次重发
    first_records: dict[str, SampleRecord] = {}

    for sid in range(UNIQUE_SAMPLES):
        zone = f"Z{sid % ZONE_COUNT:03d}"
        # 分区 50-59 模拟矿尾污染片区：少量样点、大代表面积权重、高浓度
        polluted = int(zone[1:]) >= 50
        if polluted and sid % 7 != 0:
            value = f"{rng.randint(55, 160)}.{rng.randint(0, 99):02d}"
            weight = f"{rng.randint(80, 300)}.{rng.randint(0, 99):02d}"
        else:
            value = f"{rng.randint(1, 45)}.{rng.randint(0, 99):02d}"
            weight = f"{rng.randint(1, 30)}.{rng.randint(0, 99):02d}"
        rec = SampleRecord(f"S{sid}", 1, zone, Decimal(value), Decimal(weight))
        stream.append(rec)
        first_records[f"S{sid}"] = rec

    # 重发与更正：约 6 万笔；25% 为同序次重复投递，其余为序次 2-6 的更正
    for _ in range(TOTAL_RECORDS - UNIQUE_SAMPLES):
        sid = f"S{rng.randrange(UNIQUE_SAMPLES)}"
        first = first_records[sid]
        if rng.random() < 0.25:
            stream.append(first)  # 内容完全一致的重发 -> duplicate
            continue
        rev = rng.randint(2, 6)
        value = f"{rng.randint(1, 200)}.{rng.randint(0, 99):02d}"
        weight = f"{rng.randint(1, 300)}.{rng.randint(0, 99):02d}"
        stream.append(SampleRecord(sid, rev, first.zone_id, Decimal(value), Decimal(weight)))

    rng.shuffle(stream)
    return stream


def _peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def bench_engine(engine_cls, stream, oracle_pub, label):
    engine = engine_cls()
    t0 = time.perf_counter()
    accepted = 0
    for r in stream:
        if engine.apply(r).accepted:
            accepted += 1
    t1 = time.perf_counter()
    ingest_ms = (t1 - t0) * 1000

    t0 = time.perf_counter()
    pub = engine.publish_all()
    publish_ms = (time.perf_counter() - t0) * 1000

    # 与 oracle 十进制逐分区对齐
    mismatches = [
        z for z in oracle_pub
        if pub[z].q90 != oracle_pub[z].q90
        or pub[z].total_weight != oracle_pub[z].total_weight
    ]
    assert not mismatches, f"{label} 与 oracle 不一致: {mismatches[:3]}"

    # 单点更正刷新延迟：在最大分区上随机挑样点连续更正
    zone_sizes = {z: pub[z].sample_count for z in pub}
    big_zone = max(zone_sizes, key=zone_sizes.get)
    sample_ids = [sid for sid, st in engine._samples.items() if st.zone_id == big_zone]
    rng = random.Random(7)
    latencies = []
    revision_base = max(s.revision for s in engine._samples.values()) + 1
    # 同步一份 oracle 承接同样的更正，验证更正后仍逐笔十进制对齐
    live_oracle = OracleEngine()
    for r in stream:
        live_oracle.apply(r)
    correction_records = []
    for i in range(500):
        sid = rng.choice(sample_ids)
        new_value = Decimal(f"{rng.randint(10, 220)}.{rng.randint(0, 99):02d}")
        new_weight = Decimal(f"{rng.randint(1, 300)}.{rng.randint(0, 99):02d}")
        rec = SampleRecord(sid, revision_base + i, big_zone, new_value, new_weight)
        correction_records.append(rec)
        t0 = time.perf_counter()
        engine.apply(rec)
        engine.estimate(big_zone)
        latencies.append((time.perf_counter() - t0) * 1000)
    for rec in correction_records:
        live_oracle.apply(rec)
    after = engine.estimate(big_zone)
    oracle_after = live_oracle.estimate(big_zone)
    assert after.q90 == oracle_after.q90, (
        f"{label} 更正后 q90 偏离 oracle: {after.q90} != {oracle_after.q90}"
    )
    assert after.total_weight == oracle_after.total_weight
    latencies.sort()

    return {
        "label": label,
        "accepted": accepted,
        "ingest_ms": ingest_ms,
        "publish_ms": publish_ms,
        "update_p50": latencies[len(latencies) // 2],
        "update_p99": latencies[int(len(latencies) * 0.99)],
        "update_max": latencies[-1],
        "big_zone": big_zone,
        "big_zone_size": zone_sizes[big_zone],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="同时跑轻量扫描引擎对照")
    args = ap.parse_args()

    print(f"生成 {TOTAL_RECORDS} 笔流水（{UNIQUE_SAMPLES} 去重样点 / {ZONE_COUNT} 分区）...")
    stream = generate_stream()

    # oracle 基线（不计入性能时限）
    t0 = time.perf_counter()
    oracle = OracleEngine()
    for r in stream:
        oracle.apply(r)
    oracle_pub = oracle.publish_all()
    print(f"oracle 基线计算: {(time.perf_counter() - t0) * 1000:.0f} ms")

    results = [bench_engine(TreapEngine, stream, oracle_pub, "Treap 增量树（思路一）")]
    if args.scan:
        results.append(bench_engine(ScanEngine, stream, oracle_pub, "Scan 重排扫描（思路二）"))

    rss = _peak_rss_mb()
    print("\n================ 性能验收 ================")
    for r in results:
        print(f"\n[{r['label']}]  最大分区 {r['big_zone']} 含 {r['big_zone_size']} 样点")
        print(f"  采纳修订 {r['accepted']} / 投递 {TOTAL_RECORDS}（其余为重发/落后序次）")
        print(f"  全量摄入: {r['ingest_ms']:.1f} ms  (限 {DEADLINE_FULL_MS} ms) "
              f"{'PASS' if r['ingest_ms'] <= DEADLINE_FULL_MS else 'FAIL'}")
        print(f"  全分区发布: {r['publish_ms']:.2f} ms")
        print(f"  单点更正 p50={r['update_p50']:.4f} p99={r['update_p99']:.4f} "
              f"max={r['update_max']:.4f} ms (限 {DEADLINE_UPDATE_MS} ms) "
              f"{'PASS' if r['update_max'] <= DEADLINE_UPDATE_MS else 'FAIL'}")
        # 更正后与 oracle 已在不同数据集；这里仅验证更正期间引擎自洽
    print(f"\n进程常驻峰值 RSS: {rss:.1f} MB (限 {LIMIT_RSS_MB} MB) "
          f"{'PASS' if rss <= LIMIT_RSS_MB else 'FAIL'}")

    ok = all(r["ingest_ms"] <= DEADLINE_FULL_MS and r["update_max"] <= DEADLINE_UPDATE_MS
             for r in results) and rss <= LIMIT_RSS_MB
    print("\n总判定:", "ALL PASS" if ok else "FAIL")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
