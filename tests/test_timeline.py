from __future__ import annotations

from helpers import q, session, t
from query_cost_splitter.model import HOUR, RESUME, SUSPEND, Event, MeterRow, Warehouse, epoch
from query_cost_splitter.timeline import (
    assign_queries,
    hourly_seconds,
    rebuild_sessions,
    reconcile,
    reconcile_credits,
    simulate_sessions,
)

WH = [Warehouse("WH", 1, 60, 1)]


def ev(kind: str, ts: int, cluster: int = 1) -> Event:
    return Event("WH", cluster, kind, ts)


def test_events_pair_into_sessions_per_cluster():
    events = [
        ev(RESUME, t(9)),
        ev(SUSPEND, t(9, 5)),
        ev(RESUME, t(10)),
        ev(SUSPEND, t(10, 2)),
        ev(RESUME, t(9, 1), cluster=2),
        ev(SUSPEND, t(9, 3), cluster=2),
    ]
    sessions, issues = rebuild_sessions(events, WH, [])
    assert issues == []
    assert [(s.cluster, s.start, s.end) for s in sessions] == [
        (1, t(9), t(9, 5)),
        (1, t(10), t(10, 2)),
        (2, t(9, 1), t(9, 3)),
    ]


def test_sessions_under_a_minute_are_billed_a_minute():
    short = session(t(9), t(9, 0, 34))
    assert (short.billed_seconds, short.billed_end, short.pad_seconds) == (60, t(9, 1), 26)
    long = session(t(9), t(9, 10))
    assert (long.billed_seconds, long.pad_seconds) == (600, 0)


def test_missing_suspend_is_inferred_from_auto_suspend_and_flagged():
    queries = [q(1, "risk", t(9), t(9, 0, 30)), q(2, "risk", t(9, 0, 50), t(9, 1, 20))]
    events = [ev(RESUME, t(9)), ev(RESUME, t(11)), ev(SUSPEND, t(11, 3))]
    sessions, issues = rebuild_sessions(events, WH, queries)
    assert (sessions[0].start, sessions[0].end, sessions[0].inferred) == (t(9), t(9, 2, 20), True)
    assert [i.kind for i in issues] == ["inferred_suspend"]
    assert issues[0].ts == t(9, 2, 20)


def test_inferred_suspend_never_passes_the_next_resume():
    queries = [q(1, "risk", t(9), t(9, 0, 30))]
    events = [ev(RESUME, t(9)), ev(RESUME, t(9, 1))]
    sessions, _ = rebuild_sessions(events, WH, queries)
    assert sessions[0].end == t(9, 1)


def test_without_inference_a_session_runs_to_the_next_resume():
    queries = [q(1, "risk", t(9), t(9, 0, 30))]
    events = [ev(RESUME, t(9)), ev(RESUME, t(11)), ev(SUSPEND, t(11, 3))]
    sessions, issues = rebuild_sessions(events, WH, queries, infer=False)
    assert (sessions[0].start, sessions[0].end) == (t(9), t(11))
    assert [i.kind for i in issues] == ["missing_suspend"]


def test_suspend_without_resume_is_reported():
    sessions, issues = rebuild_sessions([ev(SUSPEND, t(9))], WH, [])
    assert sessions == []
    assert [i.kind for i in issues] == ["orphan_suspend"]


def test_queries_map_to_the_session_of_their_cluster_and_strays_are_listed():
    sessions = [session(t(9), t(9, 5)), session(t(9, 1), t(9, 3), cluster=2)]
    inside = q(1, "risk", t(9, 1), t(9, 2), cluster=2)
    overrun = q(2, "risk", t(9, 4), t(9, 6))
    other = q(3, "risk", t(8), t(8, 1))
    mapping, issues = assign_queries(sessions, [inside, overrun, other])
    assert [x.query_id for x in mapping[1]] == [1]
    assert sorted(i.detail for i in issues) == [
        "query 2 is not inside any session of its cluster",
        "query 3 is not inside any session of its cluster",
    ]


def test_a_query_starting_at_the_suspend_second_belongs_to_the_next_session():
    first = [q(1, "risk", t(9), t(9, 0, 10))]
    both = first + [q(2, "risk", t(9, 1, 10), t(9, 1, 20))]
    sessions = simulate_sessions(both, "WH", 60)
    assert [(s.start, s.end) for s in sessions] == [(t(9), t(9, 1, 10)), (t(9, 1, 10), t(9, 2, 20))]
    mapping, issues = assign_queries(sessions, both)
    assert not issues and [x.query_id for x in mapping[1]] == [2]


def test_hourly_seconds_split_a_session_across_the_hour_and_include_the_pad():
    h = epoch(2026, 9, 1, 10)
    spanning = session(h - 100, h + 50)
    assert hourly_seconds([spanning]) == {("WH", h - HOUR): 100, ("WH", h): 50}
    short = session(h + 3600 - 5, h + 3600 - 1)  # 4 s billed as 60: 5 s before the hour, 55 after
    assert hourly_seconds([short]) == {("WH", h): 5, ("WH", h + HOUR): 55}


def test_reconcile_lists_every_break_including_one_sided_hours():
    h = epoch(2026, 9, 1, 10)
    sessions = [session(h, h + 100), session(h + 2 * HOUR, h + 2 * HOUR + 60)]
    metering = [
        MeterRow("WH", h, 100, 0.0),
        MeterRow("WH", h + 2 * HOUR, 90, 0.0),
        MeterRow("WH", h + 5 * HOUR, 30, 0.0),
    ]
    breaks = reconcile(sessions, metering)
    assert [(b.hour, b.metered_seconds, b.rebuilt_seconds, b.delta) for b in breaks] == [
        (h + 2 * HOUR, 90, 60, -30),
        (h + 5 * HOUR, 30, 0, -30),
    ]


def test_reconcile_is_empty_when_the_export_matches():
    h = epoch(2026, 9, 1, 10)
    assert reconcile([session(h, h + 100)], [MeterRow("WH", h, 100, 0.0)]) == []


def test_reconcile_credits_flags_a_row_whose_credits_disagree_with_its_seconds():
    h = epoch(2026, 9, 1, 10)
    wh = [Warehouse("WH", 4, 60, 1)]
    good = MeterRow("WH", h, 900, 1.0)
    rounded = MeterRow("WH", h + HOUR, 100, round(100 * 4 / 3600, 6))
    bad = MeterRow("WH", h + 2 * HOUR, 900, 1.5)
    assert reconcile_credits([good, rounded], wh) == []
    breaks = reconcile_credits([bad, good], wh)
    assert [(b.hour, b.metered_credits, b.expected_credits) for b in breaks] == [
        (h + 2 * HOUR, 1.5, 1.0)
    ]
