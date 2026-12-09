from __future__ import annotations

from fractions import Fraction

import pytest

from helpers import q, session, t
from query_cost_splitter.allocate import (
    CAUSER_PAYS,
    PLATFORM_POLICY,
    PROPORTIONAL,
    Charge,
    allocate,
    allocate_session,
    allocate_sessions,
    explain_query,
    invoice_cents,
    largest_remainder,
    sweep_session,
    team_cents,
)
from query_cost_splitter.model import Warehouse


def hand_fixture():
    """1 credit/h, auto-suspend 300 s: A 10:00:00-10:00:40, B 10:00:20-10:01:30."""
    a = q(1, "risk", t(10), t(10, 0, 40))
    b = q(2, "finance", t(10, 0, 20), t(10, 1, 30))
    return session(t(10), t(10, 6, 30)), [a, b]


def test_hand_fixture_session_is_billed_390_seconds():
    s, _ = hand_fixture()
    assert s.billed_seconds == 390
    assert s.pad_seconds == 0


def test_hand_fixture_causer_pays():
    s, qs = hand_fixture()
    charges, platform = allocate_session(s, qs, CAUSER_PAYS)
    assert charges[1] == Charge(Fraction(30), Fraction(0), Fraction(0))
    assert charges[2] == Charge(Fraction(60), Fraction(300), Fraction(0))
    assert platform == Charge()
    assert charges[1].total == 30 and charges[2].total == 360


def test_hand_fixture_proportional():
    s, qs = hand_fixture()
    charges, platform = allocate_session(s, qs, PROPORTIONAL)
    assert charges[1].total == 130
    assert charges[2].total == 260
    assert charges[1].idle == 100 and charges[2].idle == 200
    assert platform.total == 0


def test_hand_fixture_platform():
    s, qs = hand_fixture()
    charges, platform = allocate_session(s, qs, PLATFORM_POLICY)
    assert (charges[1].total, charges[2].total) == (30, 60)
    assert platform.idle == 300 and platform.pad == 0


def test_hand_fixture_credits_are_seconds_over_3600():
    s, qs = hand_fixture()
    wh = Warehouse("WH", 1, 300, 1)
    alloc = allocate_sessions([s], {0: qs}, [wh], CAUSER_PAYS)
    assert alloc.per_query[1].total == Fraction(30, 3600)
    assert alloc.per_query[2].total == Fraction(360, 3600)
    assert alloc.billed_credits == Fraction(390, 3600)
    assert alloc.assigned_credits == alloc.billed_credits


def test_active_segment_splits_equally_between_running_queries():
    s, qs = hand_fixture()
    sw = sweep_session(s, qs)
    active = [
        (g.start - t(10), g.end - t(10), g.running) for g in sw.segments if g.kind == "active"
    ]
    assert active == [(0, 20, 1), (20, 40, 2), (40, 90, 1)]
    assert sw.active == {1: Fraction(30), 2: Fraction(60)}


def test_minimum_fixture_splits_active_idle_and_pad():
    """A 4 s query with auto-suspend 30 s: 34 s session billed 60 s."""
    s = session(t(9), t(9, 0, 34))
    assert (s.billed_seconds, s.pad_seconds) == (60, 26)
    charges, platform = allocate_session(s, [q(1, "risk", t(9), t(9, 0, 4))], CAUSER_PAYS)
    assert charges[1] == Charge(Fraction(4), Fraction(30), Fraction(26))
    assert platform == Charge()


def test_minimum_pad_goes_to_platform_under_platform_policy():
    s = session(t(9), t(9, 0, 34))
    charges, platform = allocate_session(s, [q(1, "risk", t(9), t(9, 0, 4))], PLATFORM_POLICY)
    assert charges[1] == Charge(Fraction(4))
    assert platform == Charge(Fraction(0), Fraction(30), Fraction(26))


def test_pad_follows_active_share_under_causer_pays():
    s = session(t(9), t(9, 0, 20))  # 20 s session, 40 s pad
    qs = [q(1, "risk", t(9), t(9, 0, 3)), q(2, "finance", t(9, 0, 3), t(9, 0, 4))]
    charges, _ = allocate_session(s, qs, CAUSER_PAYS)
    assert charges[1].pad == 30 and charges[2].pad == 10


def test_idle_gap_inside_a_session_goes_to_the_query_that_just_ended():
    s = session(t(9), t(9, 3))
    qs = [q(1, "risk", t(9), t(9, 0, 10)), q(2, "finance", t(9, 1), t(9, 1, 10))]
    charges, _ = allocate_session(s, qs, CAUSER_PAYS)
    assert charges[1].idle == 50  # 09:00:10-09:01:00
    assert charges[2].idle == 110  # 09:01:10-09:03:00 tail


def test_ties_split_idle_equally_and_identical_queries_match():
    s = session(t(9), t(9, 5))
    qs = [q(1, "risk", t(9), t(9, 0, 20)), q(2, "risk", t(9), t(9, 0, 20))]
    for policy in (CAUSER_PAYS, PROPORTIONAL):
        charges, _ = allocate_session(s, qs, policy)
        assert charges[1] == charges[2]
        assert charges[1].total == 150
    charges, _ = allocate_session(s, qs, CAUSER_PAYS)
    assert charges[1].active == 10 and charges[1].idle == 140


def test_idle_before_the_first_query_goes_to_the_query_that_woke_the_cluster():
    s = session(t(9), t(9, 2))
    charges, _ = allocate_session(s, [q(1, "risk", t(9, 0, 30), t(9, 1))], CAUSER_PAYS)
    assert charges[1] == Charge(Fraction(30), Fraction(90), Fraction(0))


def test_session_without_queries_is_platform():
    s = session(t(9), t(9, 0, 30))
    charges, platform = allocate_session(s, [], PROPORTIONAL)
    assert charges == {}
    assert platform == Charge(Fraction(0), Fraction(30), Fraction(30))


def test_unknown_policy_is_rejected():
    s, qs = hand_fixture()
    with pytest.raises(ValueError, match="unknown policy"):
        allocate_session(s, qs, "fair")


def test_each_policy_assigns_every_billed_second_once(slice_ds):
    for policy in (CAUSER_PAYS, PROPORTIONAL, PLATFORM_POLICY):
        alloc = allocate(slice_ds, policy)
        assert alloc.assigned_credits == alloc.billed_credits


def test_largest_remainder_sums_to_total_and_breaks_ties_by_name():
    out = largest_remainder({"b": Fraction(1, 3), "a": Fraction(1, 3), "c": Fraction(1, 3)}, 1)
    assert out == {"a": 1, "b": 0, "c": 0}
    out = largest_remainder({"x": Fraction(105, 10), "y": Fraction(95, 10)}, 20)
    assert sum(out.values()) == 20


def test_largest_remainder_rejects_amounts_far_from_the_total():
    with pytest.raises(ValueError, match="invoice"):
        largest_remainder({"a": Fraction(5)}, 9)


def test_invoice_cents_round_half_up():
    assert invoice_cents(Fraction(1, 6)) == 50  # $0.50 exactly
    assert invoice_cents(Fraction(1, 600) + Fraction(1, 2)) == 151  # 150.5 cents rounds up
    assert invoice_cents(Fraction(1, 1000)) == 0


def test_team_cents_requires_conserved_credits():
    teams = {"a": Charge(Fraction(1)), "b": Charge(Fraction(2))}
    assert team_cents(teams, Fraction(3)) == {"a": 300, "b": 600}
    with pytest.raises(ValueError, match="invoiced"):
        team_cents(teams, Fraction(4))


def test_explain_adds_up_to_the_allocated_charge(slice_ds):
    for policy in (CAUSER_PAYS, PROPORTIONAL, PLATFORM_POLICY):
        alloc = allocate(slice_ds, policy)
        for query in slice_ds.queries[:: len(slice_ds.queries) // 25]:
            _, _, rows = explain_query(slice_ds, query.query_id, policy)
            assert (
                sum((r.credits for r in rows), Fraction(0)) == alloc.per_query[query.query_id].total
            )


def test_explain_unknown_query_raises(slice_ds):
    with pytest.raises(KeyError):
        explain_query(slice_ds, -1, CAUSER_PAYS)
