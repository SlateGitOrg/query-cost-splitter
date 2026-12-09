from __future__ import annotations

import random
from dataclasses import replace
from fractions import Fraction

from query_cost_splitter.allocate import (
    CAUSER_PAYS,
    PLATFORM,
    PLATFORM_POLICY,
    POLICIES,
    PROPORTIONAL,
    allocate,
    invoice_cents,
    invoice_credits,
    team_cents,
)
from query_cost_splitter.timeline import rebuild_sessions


def reconstructed_credits(ds):
    sessions, _ = rebuild_sessions(ds.events, ds.warehouses, ds.queries)
    rate = {w.name: w.rate for w in ds.warehouses}
    return sum((s.billed_seconds * rate[s.warehouse] for s in sessions), Fraction(0))


def test_team_credits_equal_reconstructed_and_metered_credits_exactly(month_ds):
    expected = reconstructed_credits(month_ds)
    assert expected == invoice_credits(month_ds)
    for policy in POLICIES:
        teams = allocate(month_ds, policy).by_team()
        assert sum((c.total for c in teams.values()), Fraction(0)) == expected


def test_team_dollars_sum_to_the_invoice_to_the_cent(month_ds):
    invoice = invoice_credits(month_ds)
    for policy in POLICIES:
        cents = team_cents(allocate(month_ds, policy).by_team(), invoice)
        assert sum(cents.values()) == invoice_cents(invoice)
        assert all(c >= 0 for c in cents.values())


def test_policies_disagree_about_the_same_invoice(slice_ds):
    invoice = invoice_credits(slice_ds)
    bills = {p: team_cents(allocate(slice_ds, p).by_team(), invoice) for p in POLICIES}
    assert bills[CAUSER_PAYS] != bills[PROPORTIONAL]
    assert bills[PLATFORM_POLICY][PLATFORM] > sum(bills[CAUSER_PAYS].values()) // 3
    assert PLATFORM not in bills[CAUSER_PAYS]


def test_shuffling_the_logs_changes_no_charge(slice_ds):
    rng = random.Random(3)
    queries, events = list(slice_ds.queries), list(slice_ds.events)
    rng.shuffle(queries)
    rng.shuffle(events)
    shuffled = replace(slice_ds, queries=queries, events=events)
    for policy in POLICIES:
        assert allocate(shuffled, policy).by_team() == allocate(slice_ds, policy).by_team()
        assert allocate(shuffled, policy).per_query == allocate(slice_ds, policy).per_query


def test_identical_queries_receive_identical_charges(slice_ds):
    twin = replace(slice_ds.queries[10], query_id=10**6)
    ds = replace(slice_ds, queries=[*slice_ds.queries, twin])
    # a duplicate of a query inside an existing session adds a second runner but no new session
    for policy in POLICIES:
        alloc = allocate(ds, policy)
        assert alloc.per_query[twin.query_id] == alloc.per_query[slice_ds.queries[10].query_id]


def test_bi_dashboards_receive_nearly_all_bi_xs_idle_credits(month_ds):
    teams = allocate(month_ds, CAUSER_PAYS).by_team(warehouse="BI_XS")
    idle = sum((c.idle for c in teams.values()), Fraction(0))
    assert teams["bi-dashboards"].idle / idle >= Fraction(9, 10)


def test_data_science_receives_most_second_cluster_credits(month_ds):
    teams = allocate(month_ds, CAUSER_PAYS).by_team(warehouse="DS_L", cluster=2)
    total = sum((c.total for c in teams.values()), Fraction(0))
    assert total > 0
    assert teams["data-science"].total / total >= Fraction(8, 10)


def test_ingestion_idle_share_on_etl_m_is_small(month_ds):
    ingestion = allocate(month_ds, CAUSER_PAYS).by_team(warehouse="ETL_M")["ingestion"]
    assert ingestion.idle / ingestion.total < Fraction(1, 10)


def test_charging_by_execution_time_alone_would_miss_most_of_the_dashboard_bill(month_ds):
    alloc = allocate(month_ds, CAUSER_PAYS)
    bi = alloc.by_team(warehouse="BI_XS")["bi-dashboards"]
    assert bi.active / bi.total < Fraction(1, 50)
