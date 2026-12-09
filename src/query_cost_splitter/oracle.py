"""Per-second brute-force allocator. Slow and obvious; used only by tests to check the sweep."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from fractions import Fraction

from query_cost_splitter.allocate import CAUSER_PAYS, PLATFORM_POLICY, PROPORTIONAL, Charge
from query_cost_splitter.model import Query, Session


def sessions_per_second(
    queries: Sequence[Query], warehouse: str, auto_suspend: int
) -> list[Session]:
    """Walk every second of each cluster: awake while a query runs or for `auto_suspend`
    seconds after the last busy second."""
    by_cluster: dict[int, list[Query]] = defaultdict(list)
    for q in queries:
        if q.warehouse == warehouse:
            by_cluster[q.cluster].append(q)
    out: list[Session] = []
    for cluster in sorted(by_cluster):
        qs = by_cluster[cluster]
        lo = min(q.start for q in qs)
        hi = max(q.end for q in qs) + auto_suspend + 1
        cover = [0] * (hi - lo + 1)
        for q in qs:
            for t in range(q.start, q.end):
                cover[t - lo] += 1
        awake, start, busy_end = False, 0, 0
        for t in range(lo, hi + 1):
            if awake and t >= busy_end + auto_suspend:
                out.append(Session(warehouse, cluster, start, busy_end + auto_suspend))
                awake = False
            if cover[t - lo] > 0:
                if not awake:
                    awake, start = True, t
                busy_end = t + 1
    return out


def allocate_per_second(
    session: Session, queries: Sequence[Query], policy: str
) -> tuple[dict[int, Charge], Charge]:
    """Charges in cluster-seconds, one second at a time."""
    if policy not in (CAUSER_PAYS, PROPORTIONAL, PLATFORM_POLICY):
        raise ValueError(policy)
    charges = {q.query_id: Charge() for q in queries}
    platform = Charge()
    idle_owners: dict[int, tuple[int, ...]] = {}
    for t in range(session.start, session.end):
        running = [q.query_id for q in queries if q.start <= t < q.end]
        if running:
            for qid in running:
                charges[qid].active += Fraction(1, len(running))
    active_total = sum((c.active for c in charges.values()), Fraction(0))

    def spread(kind: str, owners: tuple[int, ...]) -> None:
        if policy == PLATFORM_POLICY:
            _credit(platform, kind, Fraction(1))
        elif kind == "idle" and policy == CAUSER_PAYS and owners:
            for qid in owners:
                _credit(charges[qid], kind, Fraction(1, len(owners)))
        elif active_total == 0:
            _credit(platform, kind, Fraction(1))
        else:
            for c in charges.values():
                if c.active:
                    _credit(c, kind, c.active / active_total)

    for t in range(session.start, session.billed_end):
        if t >= session.end:
            spread("pad", ())
            continue
        if any(q.start <= t < q.end for q in queries):
            continue
        if t not in idle_owners:
            ended = [q.end for q in queries if q.end <= t]
            if ended:
                last = max(ended)
                idle_owners[t] = tuple(sorted(q.query_id for q in queries if q.end == last))
            else:
                first = min(q.start for q in queries) if queries else None
                idle_owners[t] = tuple(sorted(q.query_id for q in queries if q.start == first))
        spread("idle", idle_owners[t])
    return charges, platform


def _credit(charge: Charge, kind: str, amount: Fraction) -> None:
    if kind == "idle":
        charge.idle += amount
    else:
        charge.pad += amount
