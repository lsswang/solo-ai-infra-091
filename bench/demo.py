"""端到端业务演示：加密清洁点漏报问题 -> 分层加权核算 -> 立项台联动批复。

运行: python bench/demo.py
"""

from decimal import Decimal as D
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from soil_metal import (
    ApprovalDecision,
    ApprovalDesk,
    SampleRecord,
    TreapEngine,
    equal_weight_q90,
)


def main():
    eng = TreapEngine()
    desk = ApprovalDesk()
    desk.configure_quota("county-A", 2026, total=3)

    # ---- 背景复现：外围清洁缓冲区加密 160 个小面积代表点 ----------------
    for i in range(160):
        eng.apply(SampleRecord(
            f"B{i:03d}", 1, "BUF", D(f"{3 + i % 6}.{i % 10:01d}"), D("0.2")
        ))
    # 矿尾污染片区 P：地形受限，仅 6 个大面积代表点，浓度全部重度超标
    for i in range(6):
        eng.apply(SampleRecord(
            f"P{i}", 1, "MINE", D(f"{84 + i}.0"), D("25")
        ))
    # 隔壁另一个超标分区 N（用于对照：未落锁、有名额时照常立项）
    for i in range(5):
        eng.apply(SampleRecord(
            f"N{i}", 1, "NEIGHBOR", D(f"{81 + i}.0"), D("18")
        ))

    print("=" * 68)
    print("一、旧等权口径 vs 新分层加权口径（矿尾片区 MINE）")
    print("=" * 68)
    mine_states = [s for s in eng._samples.values() if s.zone_id == "MINE"]
    naive = equal_weight_q90([s.value for s in mine_states])
    weighted = eng.estimate("MINE").q90
    print(f"  矿尾片区仅 {len(mine_states)} 个大权重代表点，加权九十分位: {weighted} mg/kg")
    print(f"  若退回旧脚本把清洁缓冲区 {160} 个加密点与污染点混在一起等权排序:")
    mixed = equal_weight_q90([s.value for s in eng._samples.values()])
    verdict = "漏报（清洁点把九十分位压到安全线以下）" if mixed < D("80") else "仍越线"
    print(f"    旧口径九十分位被压到 {mixed} mg/kg，{verdict}")
    print(f"  分层后缓冲区 BUF 估值: {eng.estimate('BUF').q90} mg/kg（独立核算不受污染区影响）")
    print(f"  矿尾 MINE 估值:       {weighted} mg/kg >= 80 -> 正确识别重度超标")

    print()
    print("=" * 68)
    print("二、立项台联动：常规监测 -> 复测越线 -> 修复立项")
    print("=" * 68)
    # MINE 当前已越线；先演示一个未越线分区的常规监测与更正切换
    eng.apply(SampleRecord("Q0", 1, "FARM-Q", D("60"), D("10")))
    snap = eng.snapshot("FARM-Q")
    r = desk.approve(snap, "county-A", 2026)
    print(f"  FARM-Q 初测 q90={snap.q90}: {r.decision.value}（剩余名额 {desk.remaining_quota('county-A', 2026)}）")

    # 红线锁场景：先锁 MINE
    desk.set_redline_lock("MINE", True)
    snap_mine = eng.snapshot("MINE")
    r = desk.approve(snap_mine, "county-A", 2026)
    print(f"  MINE 越线但红线锁锁定: {r.decision.value}")

    # 隔壁 N 分区未落锁有名额，照常立项
    r_n = desk.approve(eng.snapshot("NEIGHBOR"), "county-A", 2026)
    print(f"  NEIGHBOR 越线、未落锁、有名额: {r_n.decision.value}，立项单 {r_n.order_no}")

    # 名额耗尽场景：再立两个把名额用光
    eng.apply(SampleRecord("Q1", 1, "FARM-R", D("90"), D("5")))
    eng.apply(SampleRecord("Q2", 1, "FARM-S", D("95"), D("5")))
    desk.approve(eng.snapshot("FARM-R"), "county-A", 2026)
    desk.approve(eng.snapshot("FARM-S"), "county-A", 2026)
    print(f"  名额剩余: {desk.remaining_quota('county-A', 2026)}")

    # MINE 解锁，但名额已光 -> 名额不足暂缓
    desk.set_redline_lock("MINE", False)
    r = desk.approve(eng.snapshot("MINE"), "county-A", 2026)
    print(f"  MINE 解锁后报批但名额耗尽: {r.decision.value}")

    # 下一年度名额下达 -> 立即立项
    desk.configure_quota("county-A", 2027, total=5)
    r = desk.approve(eng.snapshot("MINE"), "county-A", 2027)
    print(f"  2027 年度名额下达后 MINE: {r.decision.value}，立项单 {r.order_no}")

    # FARM-Q 复测更正顶过 80
    eng.apply(SampleRecord("Q0", 2, "FARM-Q", D("88.8"), D("10")))
    fresh = eng.snapshot("FARM-Q")
    r = desk.approve(fresh, "county-A", 2027)
    print(f"  FARM-Q 复测更正 q90={fresh.q90} 越过 80: {r.decision.value}，立项单 {r.order_no}")

    print()
    print("=" * 68)
    print("三、旧序次隔离与立项单防篡改")
    print("=" * 68)
    # 显式构造：NEIGHBOR 已在序次 v 上处理过，拿一个更早版本的快照迟到报批
    processed_version = desk._seen_version["NEIGHBOR"]
    stale_snapshot = eng.snapshot("NEIGHBOR")
    # 用 dataclasses 替换出一个落后序次的不可变快照，模拟链路里滞留的旧报文
    from dataclasses import replace
    stale_snapshot = replace(stale_snapshot, data_version=processed_version - 1)
    r = desk.approve(stale_snapshot, "county-A", 2027)
    print(f"  NEIGHBOR 已处理序次 {processed_version}，"
          f"持序次 {stale_snapshot.data_version} 旧快照迟到报批: {r.decision.value}")
    order_no = r_n.order_no
    order = desk.get_order(order_no)
    print(f"  立项单 {order_no} 按号回读: 分区={order.zone_id} q90={order.q90} "
          f"序次={order.data_version} 年度={order.year}")
    try:
        order.q90 = D("1")  # type: ignore[misc]
        print("  立项单被改写（不应发生）")
    except Exception:
        print("  立项单不可变，篡改被拒绝；历史批复永久留存")

    print()
    print("全部批复流转:", [d.value for d in ApprovalDecision])


if __name__ == "__main__":
    main()
