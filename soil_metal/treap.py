"""按浓度维护的加权 Treap（增量树状结构，思路一）。

每个分区一棵 Treap：
  * 键   —— 该分区内出现过的浓度值（Decimal，天然有序、精确比较）
  * 节点附带子树权重和 subweight，支持 O(log n) 的加权九十分位定位
  * 同分区内多笔样点浓度相同（同键）时，权重在键上累加，不重复建节点

单点修订沿树高做插入/删除/权重重算，典型耗时几十微秒；
常驻空间为每键一个节点加最新值索引，高于纯列表方案但省下单区重排。
"""

from __future__ import annotations

import random
from decimal import Decimal

from .models import Q90_RATIO


class _Node:
    __slots__ = ("key", "weight", "subweight", "priority", "left", "right")

    def __init__(self, key: Decimal, weight: Decimal, priority: int) -> None:
        self.key = key
        # 落在该浓度键上的全部样点权重之和
        self.weight = weight
        self.subweight = weight
        self.priority = priority
        self.left: "_Node | None" = None
        self.right: "_Node | None" = None


class ZoneTreap:
    """单分区的浓度有序加权 Treap。"""

    __slots__ = ("root", "total_weight", "sample_count", "_rng")

    def __init__(self, rng: random.Random) -> None:
        self.root: _Node | None = None
        self.total_weight = Decimal(0)
        # 样点笔数（同键多笔各自计数），区别于浓度键数
        self.sample_count = 0
        self._rng = rng

    # ---- 基础维护 -------------------------------------------------------

    @staticmethod
    def _pull(t: _Node) -> None:
        s = t.weight
        if t.left is not None:
            s += t.left.subweight
        if t.right is not None:
            s += t.right.subweight
        t.subweight = s

    def _rotate_right(self, t: _Node) -> _Node:
        l = t.left  # type: ignore[assignment]
        t.left = l.right
        l.right = t
        self._pull(t)
        self._pull(l)
        return l

    def _rotate_left(self, t: _Node) -> _Node:
        r = t.right  # type: ignore[assignment]
        t.right = r.left
        r.left = t
        self._pull(t)
        self._pull(r)
        return r

    def _insert(self, t: _Node | None, key: Decimal, weight: Decimal) -> _Node:
        if t is None:
            return _Node(key, weight, self._rng.getrandbits(64))
        if key == t.key:  # 防御：upsert 已保证键不重复
            t.weight += weight
            self._pull(t)
            return t
        if key < t.key:
            t.left = self._insert(t.left, key, weight)
            if t.left.priority < t.priority:
                t = self._rotate_right(t)
            else:
                self._pull(t)
        else:
            t.right = self._insert(t.right, key, weight)
            if t.right.priority < t.priority:
                t = self._rotate_left(t)
            else:
                self._pull(t)
        return t

    def _erase(self, t: _Node | None, key: Decimal) -> _Node | None:
        if t is None:
            return None
        if key < t.key:
            t.left = self._erase(t.left, key)
        elif key > t.key:
            t.right = self._erase(t.right, key)
        else:
            left, right = t.left, t.right
            if left is None:
                return right
            if right is None:
                return left
            if left.priority < right.priority:
                t = self._rotate_right(t)
                t.right = self._erase(t.right, key)
            else:
                t = self._rotate_left(t)
                t.left = self._erase(t.left, key)
        self._pull(t)
        return t

    def _path_pull(self, t: _Node | None, key: Decimal) -> None:
        """沿 key 的搜索路径**自底向上**重算子树和（同键改权重时用）。

        子树和依赖孩子的最新值，必须先重算孩子再重算自己；
        自顶向下会让父节点拿到尚未更新的孩子旧值。
        """
        if t is None:
            return
        if key < t.key:
            self._path_pull(t.left, key)
        elif key > t.key:
            self._path_pull(t.right, key)
        self._pull(t)

    def _find(self, key: Decimal) -> _Node | None:
        t = self.root
        while t is not None:
            if key < t.key:
                t = t.left
            elif key > t.key:
                t = t.right
            else:
                return t
        return None

    # ---- 对外的三类原子变更 ---------------------------------------------

    def add_weight(self, key: Decimal, weight: Decimal) -> None:
        """新浓度键或既有浓度键上的权重增加。"""
        node = self._find(key)
        if node is None:
            # 全新键：_insert 的旋转与 _pull 自行维护全部子树和，
            # 不能在插入后再按键重走路径——旋转会改变祖先链，导致漏算。
            self.total_weight += weight
            self.sample_count += 1
            self.root = self._insert(self.root, key, weight)
        else:
            # 既有键：树结构不变，原地改权重后沿当前搜索路径自底向上重算
            node.weight += weight
            self.total_weight += weight
            self.sample_count += 1
            self._path_pull(self.root, key)

    def remove_weight(self, key: Decimal, weight: Decimal) -> None:
        """从既有浓度键上扣减权重；归零则删节点。"""
        node = self._find(key)
        if node is None:  # pragma: no cover - 由上层保证键存在
            raise KeyError(f"浓度键不存在: {key}")
        self.total_weight -= weight
        self.sample_count -= 1
        if node.weight == weight:
            self.root = self._erase(self.root, key)
        else:
            node.weight -= weight
            self._path_pull(self.root, key)

    # ---- 加权九十分位 ---------------------------------------------------

    def weighted_quantile(self, ratio: Decimal = Q90_RATIO) -> Decimal | None:
        """累计权重占比首次达到 ratio 时对应的浓度键。

        与朴素参考实现同一语义：升序累计，第一个满足
        ``累计权重 >= 总权重 * ratio`` 的浓度即估值。
        全程 Decimal 精确比较，避免浮点阈值造成的边界跳动。
        """
        if self.root is None:
            return None
        target = self.total_weight * ratio
        t = self.root
        accumulated = Decimal(0)
        while True:
            left_weight = t.left.subweight if t.left is not None else Decimal(0)
            if accumulated + left_weight >= target:
                t = t.left  # type: ignore[assignment]
                continue
            if accumulated + left_weight + t.weight >= target:
                return t.key
            accumulated += left_weight + t.weight
            t = t.right  # type: ignore[assignment]
