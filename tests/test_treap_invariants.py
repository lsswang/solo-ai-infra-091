"""Treap 结构不变量与多随机种子差分测试。

保障本次修复的核心：任意随机插入/同键加权/删除/更正序列后，
Treap 的 BST 序、最小堆序、子树权重和、键唯一性始终成立，
且加权九十分位与朴素 oracle 完全一致。
"""

import random
from decimal import Decimal

from soil_metal import OracleEngine, SampleRecord, TreapEngine
from soil_metal.treap import ZoneTreap


def _check_invariants(tp: ZoneTreap):
    keys = []

    def walk(node, parent_priority=None):
        if node is None:
            return
        # 子树权重和 = 自身权重 + 左右子树和
        expect = node.weight
        if node.left is not None:
            expect += node.left.subweight
        if node.right is not None:
            expect += node.right.subweight
        assert node.subweight == expect, f"子树和错误 @ {node.key}"
        # 最小堆性质（随机优先级）
        if parent_priority is not None:
            assert node.priority >= parent_priority, "堆性质破坏"
        # BST 序
        if node.left is not None:
            assert node.left.key < node.key, "BST 左序破坏"
        if node.right is not None:
            assert node.right.key > node.key, "BST 右序破坏"
        keys.append(node.key)
        walk(node.left, node.priority)
        walk(node.right, node.priority)

    walk(tp.root)
    assert len(keys) == len(set(keys)), "出现重复浓度键"
    # 根节点子树和即总权重
    if tp.root is not None:
        assert tp.root.subweight == tp.total_weight
        assert len(keys) == len(tp.weights) if hasattr(tp, "weights") else True


def _zone_treap_direct():
    rng = random.Random(0)
    tp = ZoneTreap(rng)
    # 直接对 Treap 做混合操作：新键、同键加权、归零删除
    live: dict[Decimal, Decimal] = {}
    for _ in range(3000):
        key = Decimal(rng.randint(1, 80))  # 键空间小，强制大量同键合并
        w = Decimal(rng.randint(1, 20)) / Decimal(10)
        if key in live and rng.random() < 0.4:
            cur = live[key]
            if rng.random() < 0.5 and cur >= w:
                tp.remove_weight(key, w)
                live[key] = cur - w
                if live[key] == 0:
                    del live[key]
            else:
                tp.add_weight(key, w)
                live[key] = cur + w
        else:
            tp.add_weight(key, w)
            live[key] = live.get(key, Decimal(0)) + w
        _check_invariants(tp)

    total = sum(live.values(), Decimal(0))
    assert tp.total_weight == total
    # 与朴素累计口径对齐
    target = total * Decimal("0.9")
    cum = Decimal(0)
    expect_q90 = None
    for key in sorted(live):
        cum += live[key]
        if cum >= target:
            expect_q90 = key
            break
    assert tp.weighted_quantile() == expect_q90


def test_treap_invariants_under_random_mutations():
    _zone_treap_direct()


def test_engine_matches_oracle_across_seeds():
    for seed in range(8):
        rng = random.Random(seed)
        treap = TreapEngine(seed=seed * 1009 + 1)
        oracle = OracleEngine()
        sample_rev: dict[str, int] = {}
        for i in range(2500):
            sid = f"S{rng.randrange(180)}"
            zone = f"Z{rng.randrange(5)}"
            prev = sample_rev.get(sid, 0)
            # 30% 概率制造落后/同序次报文，其余推进序次
            if prev and rng.random() < 0.3:
                rev = rng.choice([prev, max(1, prev - 1)])
            else:
                rev = prev + 1
            sample_rev[sid] = max(sample_rev.get(sid, 0), rev)
            rec = SampleRecord(
                sid, rev, zone,
                Decimal(f"{rng.randint(1, 250)}.{rng.randint(0, 99):02d}"),
                Decimal(f"{rng.randint(1, 120)}.{rng.randint(0, 99):02d}"),
            )
            treap.apply(rec)
            oracle.apply(rec)
            if i % 250 == 0:
                for z in oracle.zone_ids():
                    a, b = treap.estimate(z), oracle.estimate(z)
                    assert a.q90 == b.q90 and a.total_weight == b.total_weight
        for z in oracle.zone_ids():
            a, b = treap.estimate(z), oracle.estimate(z)
            assert a.q90 == b.q90
            assert a.total_weight == b.total_weight
            assert a.sample_count == b.sample_count
        for tp in treap._zones.values():
            _check_invariants(tp)
