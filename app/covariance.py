"""差图协方差计算(精确十进制)。

同一网格上的每张差图由两个图号给定,取"前图减后图":对曝光 e,
差图权重 d_e = w_front(e) - w_back(e)。各曝光噪声独立,
因此两差图的协方差为::

    Cov(D1, D2) = Σ_e d1_e · d2_e · σ²_e

其中 σ²_e 为该曝光的噪声方差。两差图相同时即为该差图的方差
``Σ_e d_e² · σ²_e``。

"曝光净权重"指差图在某曝光上的系数。仅当同一曝光在两张差图的净权重
都不为零时才对该协方差有贡献;任一侧净权重为零即跳过,也就不需要该
曝光的方差。缺失方差只把受影响项标为未知,其余项照常给出精确值。
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from .noise import format_decimal


@dataclass(frozen=True)
class DifferenceImage:
    net_weights: dict[int, int]  # 曝光ID -> 前图减后图的净权重(仅非零项)


def build_difference_image(
    front_weights: dict[int, int],
    back_weights: dict[int, int],
) -> DifferenceImage:
    """由两图权重构造差图(前图减后图),仅保留非零净权重。"""
    net = dict(front_weights)
    for exposure_id, weight in back_weights.items():
        net[exposure_id] = net.get(exposure_id, 0) - weight
    net = {eid: w for eid, w in net.items() if w != 0}
    return DifferenceImage(net_weights=net)


@dataclass(frozen=True)
class ItemResult:
    known: bool
    value: Fraction | None
    contributing: list[int] | None  # 参与计算的曝光ID,未知时为 None
    missing: list[int]  # 本项缺失方差的曝光ID


def covariance(
    first: DifferenceImage,
    second: DifferenceImage,
    variances: dict[int, Fraction],
) -> ItemResult:
    """计算两差图的协方差;缺方差时已知标志为 False。"""
    # net_weights 只保留非零项,故交集即“两侧净权重都非零”的曝光
    shared = sorted(set(first.net_weights) & set(second.net_weights))
    missing = [eid for eid in shared if eid not in variances]
    if missing:
        return ItemResult(known=False, value=None, contributing=None, missing=missing)
    total = sum(
        (
            Fraction(first.net_weights[eid])
            * Fraction(second.net_weights[eid])
            * variances[eid]
        )
        for eid in shared
    ) or Fraction(0)
    return ItemResult(known=True, value=total, contributing=shared, missing=[])


def exact_decimal(value: Fraction) -> str:
    """把协方差值渲染为精确十进制字符串(不得使用浮点)。"""
    return format_decimal(value)
