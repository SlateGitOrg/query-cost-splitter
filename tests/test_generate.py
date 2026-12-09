from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime

from query_cost_splitter.generate import DROPPED_SUSPEND_DAY, TEAMS, WAREHOUSES, generate_dataset
from query_cost_splitter.model import HOUR, RESUME, SUSPEND, epoch
from query_cost_splitter.store import load_dataset, write_dataset
from query_cost_splitter.timeline import assign_queries, hourly_seconds, rebuild_sessions, reconcile


def test_generation_is_deterministic_and_seed_dependent():
    a = generate_dataset(7, date(2026, 9, 16), 1)
    assert a == generate_dataset(7, date(2026, 9, 16), 1)
    assert a != generate_dataset(8, date(2026, 9, 16), 1)


def test_month_has_about_twenty_thousand_queries_over_six_teams(month_ds):
    assert 19_000 <= len(month_ds.queries) <= 22_000
    assert {q.team for q in month_ds.queries} == set(TEAMS)
    assert {
        w.name: (w.credits_per_hour, w.auto_suspend_seconds, w.max_clusters)
        for w in month_ds.warehouses
    } == {
        "BI_XS": (1, 600, 1),
        "ETL_M": (4, 60, 1),
        "DS_L": (8, 300, 2),
    }
    assert [w.name for w in month_ds.warehouses] == [w.name for w in WAREHOUSES]
    first, last = min(q.start for q in month_ds.queries), max(q.end for q in month_ds.queries)
    assert datetime.fromtimestamp(first, UTC).date() == date(2026, 9, 1)
    assert datetime.fromtimestamp(last, UTC).date() == date(2026, 9, 30)


def test_a_slice_holds_exactly_the_same_days_as_the_month(month_ds, slice_ds):
    lo, hi = epoch(2026, 9, 16), epoch(2026, 9, 19)

    def key(ds, lo, hi):
        return sorted(
            (q.team, q.warehouse, q.cluster, q.start, q.end)
            for q in ds.queries
            if lo <= q.start < hi
        )

    assert key(slice_ds, 0, 10**12) == key(month_ds, lo, hi)


def test_every_query_lies_inside_a_session_of_its_cluster(slice_ds):
    sessions, _ = rebuild_sessions(slice_ds.events, slice_ds.warehouses, slice_ds.queries)
    _, issues = assign_queries(sessions, slice_ds.queries)
    assert issues == []
    assert all(q.end > q.start for q in slice_ds.queries)


def test_weekdays_carry_the_dashboard_refresh_on_bi_xs(slice_ds):
    refresh = [q for q in slice_ds.queries if q.team == "bi-dashboards"]
    assert len(refresh) == 3 * 49
    assert all(q.warehouse == "BI_XS" and 3 <= q.end - q.start <= 6 for q in refresh)


def test_second_cluster_runs_only_on_ds_l_and_carries_the_nightly_job(slice_ds):
    by_wh = Counter(q.warehouse for q in slice_ds.queries if q.cluster == 2)
    assert set(by_wh) == {"DS_L"}
    nightly = [q for q in slice_ds.queries if q.cluster == 2 and q.end - q.start >= 2000]
    assert len(nightly) == 3 and all(q.team == "data-science" for q in nightly)


def test_ingestion_runs_back_to_back_between_one_and_three(slice_ds):
    jobs = sorted((q for q in slice_ds.queries if q.team == "ingestion"), key=lambda q: q.start)
    assert {q.warehouse for q in jobs} == {"ETL_M"}
    for a, b in zip(jobs, jobs[1:], strict=False):
        if b.start - a.end < 3600:
            assert 2 <= b.start - a.end <= 12


def test_events_and_metering_describe_the_same_billing_except_one_dropped_suspend(slice_ds):
    kinds = Counter(e.kind for e in slice_ds.events)
    assert kinds[RESUME] == kinds[SUSPEND] + 1
    sessions, issues = rebuild_sessions(slice_ds.events, slice_ds.warehouses, slice_ds.queries)
    assert [i.kind for i in issues] == ["inferred_suspend"]
    assert hourly_seconds(sessions) == {
        (m.warehouse, m.hour): m.billed_seconds for m in slice_ds.metering
    }


def test_dropped_suspend_is_one_inferred_event_and_inference_closes_every_hour(slice_ds):
    sessions, issues = rebuild_sessions(slice_ds.events, slice_ds.warehouses, slice_ds.queries)
    assert len(issues) == 1
    issue = issues[0]
    day = epoch(DROPPED_SUSPEND_DAY.year, DROPPED_SUSPEND_DAY.month, DROPPED_SUSPEND_DAY.day)
    assert issue.warehouse == "ETL_M" and day <= issue.ts < day + 24 * HOUR
    assert reconcile(sessions, slice_ds.metering) == []


def test_without_inference_breaks_stay_between_the_dropped_suspend_and_the_next_resume(slice_ds):
    _, issues = rebuild_sessions(slice_ds.events, slice_ds.warehouses, slice_ds.queries)
    suspend_ts = issues[0].ts
    next_resume = min(
        e.ts
        for e in slice_ds.events
        if e.warehouse == "ETL_M" and e.kind == RESUME and e.ts > suspend_ts
    )
    naive, naive_issues = rebuild_sessions(
        slice_ds.events, slice_ds.warehouses, slice_ds.queries, infer=False
    )
    assert [i.kind for i in naive_issues] == ["missing_suspend"]
    breaks = reconcile(naive, slice_ds.metering)
    assert breaks
    first_hour, last_hour = suspend_ts - suspend_ts % HOUR, next_resume - next_resume % HOUR
    assert all(b.warehouse == "ETL_M" and first_hour <= b.hour <= last_hour for b in breaks)
    assert all(b.delta > 0 for b in breaks)


def test_parquet_round_trip_keeps_every_table(slice_ds, slice_dir):
    assert load_dataset(slice_dir) == slice_ds
    assert sorted(p.name for p in slice_dir.iterdir()) == [
        "events.parquet",
        "metering.parquet",
        "queries.parquet",
        "warehouses.parquet",
    ]


def test_write_dataset_creates_missing_directories(tmp_path, slice_ds):
    target = tmp_path / "a" / "b"
    write_dataset(slice_ds, target)
    assert (target / "queries.parquet").exists()


def test_generated_metering_credits_match_billed_seconds(slice_ds):
    from query_cost_splitter.timeline import reconcile_credits

    assert reconcile_credits(slice_ds.metering, slice_ds.warehouses) == []
