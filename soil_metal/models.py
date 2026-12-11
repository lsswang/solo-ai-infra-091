"""分层不等概率土壤重金属核算 —— 数据模型与公共契约。

一条化验流水 :class:`SampleRecord` 载明:
    sample_id  土样 ID（同一样点的多次修订共用一个 ID）
    revision   修订序次（单调递增的整数，落后序次须被丢弃）
    zone_id    农田分区号
    value      重金属浓度值（精确十进制，mg/kg）
    weight     代表权重（正数，代表面积等不等概率含义）
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

# 九十分位阈值：累计权重占比首次达到/超过该比例处的浓度
Q90_RATIO = Decimal("0.9")

# 修复立项警戒线（mg/kg），达到或超过即触发修复立项
REMEDIATION_THRESHOLD = Decimal("80")


def to_decimal(x: Any) -> Decimal:
    """把字符串/int/Decimal 统一转成精确十进制，float 一律拒绝。

    化验读数与权重要求十进制精确对齐，二进制浮点会引入不可复现的尾差，
    因此对 float 显式报错，调用方应传字符串或 Decimal。
    """
    if isinstance(x, Decimal):
        return x
    if isinstance(x, float):
        raise TypeError("浓度/权重必须以字符串或 Decimal 提供，拒绝二进制浮点")
    return Decimal(str(x))


@dataclass(frozen=True, slots=True)
class SampleRecord:
    """单笔采样/修订记录（不可变值对象）。"""

    sample_id: str
    revision: int
    zone_id: str
    value: Decimal
    weight: Decimal

    @classmethod
    def from_mapping(cls, m: Mapping[str, Any]) -> "SampleRecord":
        return cls(
            sample_id=str(m["sample_id"]),
            revision=int(m["revision"]),
            zone_id=str(m["zone_id"]),
            value=to_decimal(m["value"]),
            weight=to_decimal(m["weight"]),
        )

    def __post_init__(self) -> None:
        if self.revision < 0:
            raise ValueError(f"修订序次不能为负: {self.revision}")
        if self.weight <= 0:
            raise ValueError(f"代表权重必须为正数: {self.weight}")
        if self.value < 0:
            raise ValueError(f"重金属浓度不能为负: {self.value}")


@dataclass(frozen=True, slots=True)
class ZoneEstimate:
    """某分区发布的加权高浓度估值快照（不可变）。"""

    zone_id: str
    q90: Decimal
    total_weight: Decimal
    sample_count: int
    # 该分区当前采纳的最新修订序次
    latest_revision: int
    # 发布时刻核算模块的全局数据序次（单调递增），立项台据此隔离旧序次
    data_version: int


@dataclass(frozen=True, slots=True)
class ApplyResult:
    """一笔流水喂入后的处置回执。"""

    sample_id: str
    accepted: bool
    reason: str  # applied / duplicate / stale_revision
    revision: int
    zone_id: str
    data_version: int
