"""等概率完整分题的核心算法。

把“场次 → 辩题”看成二部图：每个场次只能在 *允许* 的辩题中选一个，
每个辩题全场次最多使用一次。一套“完整分题”就是该二部图的一个完美匹配。

题目要求：在当前禁题与已揭晓结果前提下，剩余各套可行的完整分题
**等概率**参与抽签。实现方式为按完美匹配数加权的顺序抽样：

* ``count_matchings`` 用位掩码 DP 精确计算二部图完美匹配（完备匹配）的数量；
* ``weighted_draw`` 抽某一场时，对每个候选辩题 t，计算“把该场固定给 t”
  后剩余图的完美匹配数，作为 t 的权重做离散加权抽样。

数学上，若所有完美匹配等概率，则某场抽到 t 的条件概率正比于“固定 t 后
剩余图的完美匹配数”，因此该顺序条件抽样的联合分布在所有完美匹配上均匀。
"""

from __future__ import annotations

import random
from typing import Sequence


def count_matchings(allowed: Sequence[int]) -> int:
    """计算二部图中“每个场次各占一个不同辩题”的完备匹配数量。

    :param allowed: ``allowed[i]`` 是第 i 个场次允许辩题集合的位掩码
                    （第 k 位为 1 表示允许辩题 k）。
    :return: 完备匹配（场次数 <= 辩题数时每个场次都拿到一个不同辩题）的数量。
    """
    n = len(allowed)
    if n == 0:
        return 1
    # dp[mask]：处理前 popcount(mask) 个场次、且已占用辩题集合为 mask 的方案数
    dp = [0] * (1 << max(n, max(allowed).bit_length() if allowed else 0))
    dp[0] = 1
    for i in range(n):
        next_dp = [0] * len(dp)
        opts = allowed[i]
        for mask, ways in enumerate(dp):
            if ways == 0:
                continue
            avail = opts & ~mask
            while avail:
                bit = avail & -avail
                next_dp[mask | bit] += ways
                avail -= bit
        dp = next_dp
    # 场次可能少于辩题：任意用到 n 个辩题的掩码都算一套完整分题
    return sum(w for w in dp if w != 0)


def completions_if_fixed(allowed: Sequence[int], match_idx: int, topic_idx: int) -> int:
    """把 ``match_idx`` 固定分配给 ``topic_idx`` 后，剩余图的完备匹配数。

    若该场次不允许该辩题，返回 0。
    """
    if not (allowed[match_idx] & (1 << topic_idx)):
        return 0
    remaining = [
        row & ~(1 << topic_idx)
        for i, row in enumerate(allowed)
        if i != match_idx
    ]
    return count_matchings(remaining)


def weighted_draw(
    allowed: Sequence[int],
    match_idx: int,
    rng: random.Random | None = None,
    topic_count: int | None = None,
) -> tuple[int, list[int]]:
    """按等概率完整分题的边际权重，为指定场次抽一道题。

    :param allowed: 全部场次的允许辩题掩码。
    :param match_idx: 本次要抽的场次下标。
    :param rng: 可选随机源（测试可传入固定种子的 ``random.Random``）。
    :param topic_count: 本轮辩题总数；给出时权重列表覆盖全部辩题下标
                        （不可行的辩题显式记为 0），便于调用方原样回显。
    :return: ``(抽中的辩题下标, 每个候选辩题的权重列表)``，
             权重即“固定该辩题后剩余完备匹配数”，不可行的候选权重为 0。
    :raises ValueError: 不存在任何完整分题，或该场次无可抽辩题。
    """
    if rng is None:
        rng = random
    if topic_count is None:
        topic_count = max((row.bit_length() for row in allowed), default=0)
    opts = allowed[match_idx]
    weights: list[int] = [0] * topic_count
    total = 0
    for t in range(topic_count):
        if opts & (1 << t):
            w = completions_if_fixed(allowed, match_idx, t)
        else:
            w = 0
        weights[t] = w
        total += w
    if total == 0:
        raise ValueError("no feasible complete assignment remains")
    pick = rng.randrange(total)
    for t, w in enumerate(weights):
        pick -= w
        if pick < 0:
            return t, weights
    # 理论上不可达
    raise RuntimeError("weighted draw failed")
