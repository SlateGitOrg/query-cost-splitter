from __future__ import annotations

import random
from fractions import Fraction

import pytest

from query_cost_splitter.allocate import (
    CAUSER_PAYS,
    PLATFORM_POLICY,
    PROPORTIONAL,
    allocate_session,
)
from query_cost_splitter.model import Query
from query_cost_splitter.oracle import allocate_per_second, sessions_per_second
from query_cost_splitter.timeline import assign_queries, simulate_sessions

TIMELINES = 200


def random_timeline(seed: int) -> tuple[list[Query], int]:
    rng = random.Random(seed)
    clusters = rng.randint(1, 3)
    queries = []
    for i in range(rng.randint(1, 15)):
        start = rng.randint(0, 400)
        queries.append(
            Query(
                i + 1,
                f"team{rng.randint(1, 4)}",
                "WH",
                rng.randint(1, clusters),
                start,
                start + rng.randint(1, 90),
            )
        )
    return queries, rng.choice([1, 5, 20, 45, 90, 150])


def test_per_second_state_machine_agrees_with_simulated_sessions():
    for seed in range(TIMELINES):
        queries, auto_suspend = random_timeline(seed)
        expected = sorted(
            simulate_sessions(queries, "WH", auto_suspend), key=lambda s: (s.cluster, s.start)
        )
        got = sorted(
            sessions_per_second(queries, "WH", auto_suspend), key=lambda s: (s.cluster, s.start)
        )
        assert got == expected, seed


@pytest.mark.parametrize("policy", [CAUSER_PAYS, PROPORTIONAL, PLATFORM_POLICY])
def test_sweep_line_equals_per_second_oracle_on_random_timelines(policy):
    seen_pad = seen_multi_cluster = False
    for seed in range(TIMELINES):
        queries, auto_suspend = random_timeline(seed)
        sessions = simulate_sessions(queries, "WH", auto_suspend)
        mapping, issues = assign_queries(sessions, queries)
        assert not issues
        seen_pad |= any(s.pad_seconds for s in sessions)
        seen_multi_cluster |= len({s.cluster for s in sessions}) > 1
        for idx, s in enumerate(sessions):
            qs = mapping[idx]
            fast, fast_platform = allocate_session(s, qs, policy)
            slow, slow_platform = allocate_per_second(s, qs, policy)
            assert fast == slow, (seed, idx)
            assert fast_platform == slow_platform, (seed, idx)
            total = sum((c.total for c in fast.values()), Fraction(0)) + fast_platform.total
            assert total == s.billed_seconds
    assert seen_pad and seen_multi_cluster
