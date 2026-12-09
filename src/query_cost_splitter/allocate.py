"""Sweep-line allocation of billed cluster-seconds to queries, teams and a platform line.

Per session, query and session boundaries cut time into segments with a constant set of running
queries. An active segment is split equally among the queries running in it. Idle segments
(gaps and the auto-suspend tail) and the minimum-billing pad are assigned by policy. All
arithmetic is exact (`fractions.Fraction`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from math import floor

from query_cost_splitter.model import PRICE_PER_CREDIT, Query, Session, Warehouse
from query_cost_splitter.store import Dataset
from query_cost_splitter.timeline import assign_queries, rebuild_sessions

CAUSER_PAYS = "causer-pays"
PROPORTIONAL = "proportional"
PLATFORM_POLICY = "platform"
POLICIES = (CAUSER_PAYS, PROPORTIONAL, PLATFORM_POLICY)
PLATFORM = "platform"

ZERO = Fraction(0)


@dataclass(slots=True)
class Charge:
    active: Fraction = ZERO
    idle: Fraction = ZERO
    pad: Fraction = ZERO

    @property
    def total(self) -> Fraction:
        return self.active + self.idle + self.pad

    def add(self, other: Charge, scale: Fraction = Fraction(1)) -> None:
        self.active += other.active * scale
        self.idle += other.idle * scale
        self.pad += other.pad * scale


@dataclass(frozen=True, slots=True)
class Segment:
    kind: str  # active | idle | pad
    start: int
    end: int
    running: int  # concurrent queries (active segments only)
    owners: tuple[int, ...]  # causer-pays owners of an idle segment

    @property
    def seconds(self) -> int:
        return self.end - self.start


@dataclass(slots=True)
class Sweep:
    segments: list[Segment]
    active: dict[int, Fraction]  # active seconds per query


@dataclass(slots=True)
class Allocation:
    """Credits per query and for the platform line under one policy."""

    policy: str
    per_query: dict[int, Charge] = field(default_factory=dict)
    platform: Charge = field(default_factory=Charge)
    billed_credits: Fraction = ZERO
    queries: dict[int, Query] = field(default_factory=dict)

    def by_team(
        self, warehouse: str | None = None, cluster: int | None = None
    ) -> dict[str, Charge]:
        """Credits per team; the platform line is included when no filter is given."""
        out: dict[str, Charge] = defaultdict(Charge)
        for qid, charge in self.per_query.items():
            q = self.queries[qid]
            if warehouse is not None and q.warehouse != warehouse:
                continue
            if cluster is not None and q.cluster != cluster:
                continue
            out[q.team].add(charge)
        if warehouse is None and cluster is None and self.platform.total:
            out[PLATFORM].add(self.platform)
        return dict(out)

    @property
    def assigned_credits(self) -> Fraction:
        return sum((c.total for c in self.per_query.values()), ZERO) + self.platform.total


def sweep_session(session: Session, queries: Sequence[Query]) -> Sweep:
    """Segment one session. Active seconds per query come from a running prefix sum of
    1/k over the segments, so the cost is O(n log n) in the number of queries."""
    pad = session.pad_seconds
    segments: list[Segment] = []
    if not queries:
        segments.append(Segment("idle", session.start, session.end, 0, ()))
        if pad:
            segments.append(Segment("pad", session.end, session.billed_end, 0, ()))
        return Sweep(segments, {})
    delta: dict[int, int] = defaultdict(int)
    starts_at: dict[int, list[int]] = defaultdict(list)
    ends_at: dict[int, list[int]] = defaultdict(list)
    for q in queries:
        delta[q.start] += 1
        delta[q.end] -= 1
        starts_at[q.start].append(q.query_id)
        ends_at[q.end].append(q.query_id)
    points = sorted(delta)
    if points[0] > session.start:
        owners = tuple(sorted(starts_at[points[0]]))
        segments.append(Segment("idle", session.start, points[0], 0, owners))
    cum: dict[int, Fraction] = {}
    total = ZERO
    running = 0
    for i, p in enumerate(points):
        cum[p] = total
        running += delta[p]
        nxt = points[i + 1] if i + 1 < len(points) else None
        if running > 0 and nxt is not None:
            segments.append(Segment("active", p, nxt, running, ()))
            total += Fraction(nxt - p, running)
        elif running == 0:
            stop = nxt if nxt is not None else session.end
            if stop > p:
                segments.append(Segment("idle", p, stop, 0, tuple(sorted(ends_at[p]))))
    if pad:
        segments.append(Segment("pad", session.end, session.billed_end, 0, ()))
    return Sweep(segments, {q.query_id: cum[q.end] - cum[q.start] for q in queries})


def _route(policy: str, seg: Segment, active_total: Fraction) -> str:
    """Where an idle or pad segment goes: `platform`, its causer `owners`, or by active `share`."""
    if policy == PLATFORM_POLICY:
        return "platform"
    if seg.kind == "idle" and policy == CAUSER_PAYS and seg.owners:
        return "owners"
    return "platform" if active_total == 0 else "share"


def split_segment(
    policy: str, seg: Segment, active: dict[int, Fraction], active_total: Fraction
) -> tuple[dict[int, Fraction], Fraction]:
    """Seconds of one idle or pad segment charged to each query, and to the platform line.

    A per-segment view for `explain`; `allocate_session` does the same routing in bulk.
    """
    length = Fraction(seg.seconds)
    route = _route(policy, seg, active_total)
    if route == "platform":
        return {}, length
    if route == "owners":
        return {qid: length / len(seg.owners) for qid in seg.owners}, ZERO
    return {qid: length * a / active_total for qid, a in active.items() if a}, ZERO


def allocate_session(
    session: Session, queries: Sequence[Query], policy: str
) -> tuple[dict[int, Charge], Charge]:
    """Charges in cluster-seconds per query and for the platform line.

    Idle and pad seconds that are shared by active share are summed per session and spread over
    the queries once, so the cost is the sweep plus one pass over the queries, not one pass per
    idle segment.
    """
    if policy not in POLICIES:
        raise ValueError(f"unknown policy {policy!r}; choose from {', '.join(POLICIES)}")
    sw = sweep_session(session, queries)
    charges = {q.query_id: Charge(active=sw.active[q.query_id]) for q in queries}
    platform = Charge()
    active_total = sum(sw.active.values(), ZERO)
    shared = Charge()
    for seg in sw.segments:
        if seg.kind == "active":
            continue
        length = Fraction(seg.seconds)
        route = _route(policy, seg, active_total)
        if route == "owners":
            share = length / len(seg.owners)
            for qid in seg.owners:
                charges[qid].idle += share
            continue
        target = platform if route == "platform" else shared
        if seg.kind == "idle":
            target.idle += length
        else:
            target.pad += length
    if shared.idle or shared.pad:
        for qid, a in sw.active.items():
            if a:
                weight = a / active_total
                charges[qid].idle += shared.idle * weight
                charges[qid].pad += shared.pad * weight
    return charges, platform


def allocate_sessions(
    sessions: Sequence[Session],
    mapping: dict[int, list[Query]],
    warehouses: Iterable[Warehouse],
    policy: str,
) -> Allocation:
    """Allocate `sessions`; `mapping` gives each session's queries by its position."""
    rate = {w.name: w.rate for w in warehouses}
    alloc = Allocation(policy)
    for idx, s in enumerate(sessions):
        qs = mapping.get(idx, [])
        charges, platform = allocate_session(s, qs, policy)
        r = rate[s.warehouse]
        alloc.billed_credits += s.billed_seconds * r
        alloc.platform.add(platform, r)
        for q in qs:
            alloc.per_query[q.query_id] = Charge()
            alloc.per_query[q.query_id].add(charges[q.query_id], r)
            alloc.queries[q.query_id] = q
    return alloc


def allocate(ds: Dataset, policy: str, infer: bool = True) -> Allocation:
    """Rebuild sessions from the event log and allocate every billed second."""
    sessions, _ = rebuild_sessions(ds.events, ds.warehouses, ds.queries, infer=infer)
    mapping, issues = assign_queries(sessions, ds.queries)
    if issues:
        raise ValueError(f"{len(issues)} queries lie outside every session of their cluster")
    return allocate_sessions(sessions, mapping, ds.warehouses, policy)


def invoice_credits(ds: Dataset) -> Fraction:
    """Credits the metering export bills for the month."""
    rate = {w.name: w.rate for w in ds.warehouses}
    return sum((m.billed_seconds * rate[m.warehouse] for m in ds.metering), ZERO)


def invoice_cents(credits: Fraction, price: Fraction = PRICE_PER_CREDIT) -> int:
    """Dollars to whole cents, halves rounded up."""
    return floor(credits * price * 100 + Fraction(1, 2))


def largest_remainder(amounts: dict[str, Fraction], total: int) -> dict[str, int]:
    """Round amounts (in cents) to integers that sum to `total`: floors first, then one cent
    each to the largest fractional remainders, ties by name."""
    out = {k: floor(v) for k, v in amounts.items()}
    missing = total - sum(out.values())
    if not 0 <= missing <= len(amounts):
        raise ValueError("amounts do not add up to the invoice")
    order = sorted(amounts, key=lambda k: (-(amounts[k] - out[k]), k))
    for k in order[:missing]:
        out[k] += 1
    return out


def team_cents(
    teams: dict[str, Charge], invoice_credits_: Fraction, price: Fraction = PRICE_PER_CREDIT
) -> dict[str, int]:
    """Team bills in cents that sum to the invoice."""
    if sum((c.total for c in teams.values()), ZERO) != invoice_credits_:
        raise ValueError("team credits do not equal the invoiced credits")
    amounts = {t: c.total * price * 100 for t, c in teams.items()}
    return largest_remainder(amounts, invoice_cents(invoice_credits_, price))


@dataclass(frozen=True, slots=True)
class ExplainRow:
    kind: str
    start: int
    end: int
    detail: str
    seconds: Fraction
    credits: Fraction


def explain_query(
    ds: Dataset, query_id: int, policy: str, infer: bool = True
) -> tuple[Query, Session, list[ExplainRow]]:
    """The segments of the query's session and what each contributes to its charge."""
    sessions, _ = rebuild_sessions(ds.events, ds.warehouses, ds.queries, infer=infer)
    mapping, _ = assign_queries(sessions, ds.queries)
    for idx, qs in mapping.items():
        for q in qs:
            if q.query_id != query_id:
                continue
            session = sessions[idx]
            rate = ds.warehouse(session.warehouse).rate
            sw = sweep_session(session, qs)
            active_total = sum(sw.active.values(), ZERO)
            rows: list[ExplainRow] = []
            for seg in sw.segments:
                if seg.kind == "active":
                    if q.start <= seg.start and seg.end <= q.end:
                        secs = Fraction(seg.seconds, seg.running)
                        rows.append(
                            ExplainRow(
                                "active",
                                seg.start,
                                seg.end,
                                f"{seg.running} running",
                                secs,
                                secs * rate,
                            )
                        )
                    continue
                shares, _ = split_segment(policy, seg, sw.active, active_total)
                secs = shares.get(query_id, ZERO)
                if secs:
                    detail = "after-query wait" if seg.kind == "idle" else "60-second minimum"
                    rows.append(ExplainRow(seg.kind, seg.start, seg.end, detail, secs, secs * rate))
            return q, session, rows
    raise KeyError(f"query {query_id} is not in the query log or lies outside every session")
