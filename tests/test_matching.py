"""核心算法测试：DP 计数对拍暴力枚举，等概率抽样的统计检验。"""

from __future__ import annotations

import itertools
import random

from app.matching import count_matchings, weighted_draw


def brute_force_count(allowed: list[int]) -> int:
    """暴力枚举所有排列，统计完备匹配数（场次数 <= 辩题数）。"""
    n = len(allowed)
    k = max((row.bit_length() for row in allowed), default=0)
    total = 0
    for perm in itertools.permutations(range(k), n):
        if all(allowed[i] & (1 << t) for i, t in enumerate(perm)):
            total += 1
    return total


def brute_force_matchings(allowed: list[int]) -> list[tuple[int, ...]]:
    n = len(allowed)
    k = max((row.bit_length() for row in allowed), default=0)
    out = []
    for perm in itertools.permutations(range(k), n):
        if all(allowed[i] & (1 << t) for i, t in enumerate(perm)):
            out.append(perm)
    return out


def test_count_matches_brute_force_random_instances():
    rng = random.Random(20261204)
    for n in range(1, 6):
        for k in range(n, 7):
            for _ in range(40):
                allowed = [
                    sum(1 << t for t in range(k) if rng.random() < 0.6) for _ in range(n)
                ]
                assert count_matchings(allowed) == brute_force_count(allowed)


def test_count_hand_computed_example():
    # 2 场 3 题：M0 允许 {0,1,2}，M1 允许 {0,1}
    allowed = [0b111, 0b011]
    # 完备匹配共 4 套：(0,1)(1,0)(2,0)(2,1)
    assert count_matchings(allowed) == 4
    # M0 抽各题的边际权重 = 固定后剩余完备匹配数：题0→1，题1→1，题2→2
    topic, weights = weighted_draw(allowed, 0, random.Random(1))
    assert weights == [1, 1, 2]
    assert topic in (0, 1, 2)
    # M1 只能在 {0,1}，权重各为 2
    _, weights1 = weighted_draw(allowed, 1, random.Random(1))
    assert weights1 == [2, 2, 0]


def test_weighted_draw_marginals_follow_weights():
    # 权重不同的实例：[1, 1, 2]，理论概率 1/4, 1/4, 1/2
    allowed = [0b111, 0b011]
    rng = random.Random(42)
    n = 40000
    counts = [0, 0, 0]
    for _ in range(n):
        t, _ = weighted_draw(allowed, 0, rng)
        counts[t] += 1
    expected = [n / 4, n / 4, n / 2]
    for got, exp in zip(counts, expected):
        # 4 个标准差以内（二项分布标准差上界 sqrt(n/4)=100）
        assert abs(got - exp) < 4 * (n ** 0.5) / 2
    # 题2 应当明显更热门
    assert counts[2] > counts[0] + counts[1] * 0.7


def test_full_sequence_is_uniform_over_complete_assignments():
    """连续抽完所有场次，联合分布必须在所有完备匹配上均匀。"""
    allowed = [0b111, 0b011]  # 4 套完备匹配
    matchings = brute_force_matchings(allowed)
    assert len(matchings) == 4
    rng = random.Random(7)
    n = 60000
    freq: dict[tuple[int, ...], int] = {m: 0 for m in matchings}
    for _ in range(n):
        remaining = list(allowed)
        assignment = []
        for pos in range(len(allowed)):
            t, _ = weighted_draw(remaining, 0, rng)
            assignment.append(t)
            # 移除该场与已用题
            remaining = [row & ~(1 << t) for row in remaining[1:]]
        freq[tuple(assignment)] += 1
    expected = n / len(matchings)
    for m, c in freq.items():
        # 4 个标准差以内
        assert abs(c - expected) < 4 * (n * (1 / len(matchings)) *
                                        (1 - 1 / len(matchings))) ** 0.5, m


def test_infeasible_graph_raises():
    # M0、M1 都只剩同一道题 → 无完备匹配
    allowed = [0b001, 0b001]
    assert count_matchings(allowed) == 0
    try:
        weighted_draw(allowed, 0, random.Random(0))
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


def test_rectangular_more_topics_than_matches():
    # 1 场 3 题，全部允许 → 3 套
    assert count_matchings([0b111]) == 3
    t, weights = weighted_draw([0b111], 0, random.Random(3))
    assert weights == [1, 1, 1]
    assert 0 <= t <= 2
