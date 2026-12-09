from __future__ import annotations

from fractions import Fraction

import pytest

from query_cost_splitter.allocate import CAUSER_PAYS, POLICIES, Charge, allocate
from query_cost_splitter.oracle import allocate_per_second, sessions_per_second
from query_cost_splitter.timeline import assign_queries
from query_cost_splitter.whatif import whatif


def test_sixty_second_auto_suspend_cuts_bi_xs_credits_by_seventy_percent(slice_ds):
    rows = whatif(slice_ds, "BI_XS", [60, 600], CAUSER_PAYS)
    cut = 1 - rows[0].billed_credits / rows[1].billed_credits
    assert cut >= Fraction(7, 10)


def test_whatif_equals_a_per_second_resimulation_exactly(slice_ds):
    queries = [q for q in slice_ds.queries if q.warehouse == "BI_XS"]
    rate = slice_ds.warehouse("BI_XS").rate
    for policy in POLICIES:
        row = whatif(slice_ds, "BI_XS", [60], policy)[0]
        sessions = sessions_per_second(queries, "BI_XS", 60)
        mapping, _ = assign_queries(sessions, queries)
        expected: dict[str, Charge] = {}
        for idx, s in enumerate(sessions):
            charges, platform = allocate_per_second(s, mapping[idx], policy)
            for q in mapping[idx]:
                expected.setdefault(q.team, Charge()).add(charges[q.query_id], rate)
            if platform.total:
                expected.setdefault("platform", Charge()).add(platform, rate)
        assert row.teams == expected
        assert row.billed_credits == sum((s.billed_seconds * rate for s in sessions), Fraction(0))


def test_whatif_at_the_configured_setting_reproduces_the_baseline(slice_ds):
    for name in ("BI_XS", "ETL_M", "DS_L"):
        configured = slice_ds.warehouse(name).auto_suspend_seconds
        row = whatif(slice_ds, name, [configured], CAUSER_PAYS)[0]
        assert row.teams == allocate(slice_ds, CAUSER_PAYS).by_team(warehouse=name)


def test_credits_never_fall_when_auto_suspend_grows(slice_ds):
    rows = whatif(slice_ds, "BI_XS", [30, 60, 120, 300, 600, 1200], CAUSER_PAYS)
    totals = [r.total for r in rows]
    assert totals == sorted(totals)
    assert all(r.total == r.billed_credits for r in rows)


def test_a_tiny_auto_suspend_makes_minimum_pads_visible(slice_ds):
    row = whatif(slice_ds, "ETL_M", [5], CAUSER_PAYS)[0]
    assert sum((c.pad for c in row.teams.values()), Fraction(0)) > 0
    assert row.total == row.billed_credits


def test_unknown_warehouse_and_negative_setting_are_rejected(slice_ds):
    with pytest.raises(KeyError):
        whatif(slice_ds, "NOPE", [60], CAUSER_PAYS)
    with pytest.raises(ValueError, match="zero or more"):
        whatif(slice_ds, "BI_XS", [-1], CAUSER_PAYS)
