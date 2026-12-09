"""Session reconstruction, query containment checks and metering reconciliation."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import duckdb

from query_cost_splitter.model import (
    HOUR,
    RESUME,
    SUSPEND,
    Event,
    MeterRow,
    Query,
    Session,
    Warehouse,
    iso,
)


@dataclass(frozen=True, slots=True)
class Issue:
    kind: str  # inferred_suspend | missing_suspend | orphan_suspend | query_outside_session
    warehouse: str
    cluster: int
    ts: int
    detail: str


@dataclass(frozen=True, slots=True)
class Break:
    warehouse: str
    hour: int
    metered_seconds: int
    rebuilt_seconds: int

    @property
    def delta(self) -> int:
        return self.rebuilt_seconds - self.metered_seconds


@dataclass(frozen=True, slots=True)
class CreditBreak:
    """A metering row whose `credits` column disagrees with its own billed seconds."""

    warehouse: str
    hour: int
    billed_seconds: int
    metered_credits: float
    expected_credits: float


def simulate_sessions(queries: Iterable[Query], warehouse: str, auto_suspend: int) -> list[Session]:
    """Sessions a warehouse would have run for fixed queries under an auto-suspend setting.

    A cluster resumes when a query starts while it is suspended and suspends `auto_suspend`
    seconds after its last running query ended. Query start, end and cluster are held fixed.
    """
    by_cluster: dict[int, list[Query]] = defaultdict(list)
    for q in queries:
        if q.warehouse == warehouse:
            by_cluster[q.cluster].append(q)
    out: list[Session] = []
    for cluster in sorted(by_cluster):
        qs = sorted(by_cluster[cluster], key=lambda q: (q.start, q.end, q.query_id))
        start, last_end = qs[0].start, qs[0].end
        for q in qs[1:]:
            if q.start >= last_end + auto_suspend:
                out.append(Session(warehouse, cluster, start, last_end + auto_suspend))
                start, last_end = q.start, q.end
            else:
                last_end = max(last_end, q.end)
        out.append(Session(warehouse, cluster, start, last_end + auto_suspend))
    return out


def rebuild_sessions(
    events: Sequence[Event],
    warehouses: Sequence[Warehouse],
    queries: Sequence[Query],
    infer: bool = True,
) -> tuple[list[Session], list[Issue]]:
    """Pair RESUME and SUSPEND events per cluster into sessions.

    A RESUME that arrives while a session is open (or an open session at the end of the log)
    means its SUSPEND is missing. With `infer`, the SUSPEND is placed `auto_suspend` seconds
    after the last query that started in the session, and the event is flagged. Without it,
    the session is read naively as running until the next RESUME.
    """
    wh = {w.name: w for w in warehouses}
    qstarts: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
    for q in queries:
        qstarts[(q.warehouse, q.cluster)].append((q.start, q.end))
    for key in qstarts:
        qstarts[key].sort()
    starts_only = {k: [s for s, _ in v] for k, v in qstarts.items()}

    grouped: dict[tuple[str, int], list[Event]] = defaultdict(list)
    for e in events:
        grouped[(e.warehouse, e.cluster)].append(e)

    sessions: list[Session] = []
    issues: list[Issue] = []

    def close_missing(key: tuple[str, int], opened: int, next_resume: int | None) -> None:
        w = wh[key[0]]
        lo = bisect_left(starts_only.get(key, []), opened)
        hi = (
            bisect_left(starts_only.get(key, []), next_resume)
            if next_resume is not None
            else len(starts_only.get(key, []))
        )
        ends = [e for _, e in qstarts.get(key, [])[lo:hi]]
        last_end = max(ends) if ends else opened
        if infer:
            end = last_end + w.auto_suspend_seconds
            if next_resume is not None:
                end = min(end, next_resume)
            sessions.append(Session(key[0], key[1], opened, end, inferred=True))
            issues.append(
                Issue(
                    "inferred_suspend",
                    key[0],
                    key[1],
                    end,
                    f"no SUSPEND for the session resumed at {iso(opened)}; inferred from "
                    f"auto-suspend {w.auto_suspend_seconds}s after the last query",
                )
            )
        else:
            end = next_resume if next_resume is not None else last_end
            sessions.append(Session(key[0], key[1], opened, end))
            issues.append(
                Issue(
                    "missing_suspend",
                    key[0],
                    key[1],
                    opened,
                    "session has no SUSPEND; read as running until the next RESUME",
                )
            )

    for key in sorted(grouped):
        evs = sorted(grouped[key], key=lambda e: (e.ts, 0 if e.kind == SUSPEND else 1))
        opened: int | None = None
        for e in evs:
            if e.kind == RESUME:
                if opened is not None:
                    close_missing(key, opened, e.ts)
                opened = e.ts
            elif e.kind == SUSPEND:
                if opened is None:
                    issues.append(
                        Issue("orphan_suspend", key[0], key[1], e.ts, "SUSPEND without a RESUME")
                    )
                    continue
                sessions.append(Session(key[0], key[1], opened, e.ts))
                opened = None
        if opened is not None:
            close_missing(key, opened, None)
    sessions.sort(key=lambda s: (s.warehouse, s.cluster, s.start))
    return sessions, issues


def assign_queries(
    sessions: Sequence[Session], queries: Sequence[Query]
) -> tuple[dict[int, list[Query]], list[Issue]]:
    """Map each query to the session of its cluster that contains it; report the rest."""
    by_cluster: dict[tuple[str, int], list[int]] = defaultdict(list)
    for i, s in enumerate(sessions):
        by_cluster[(s.warehouse, s.cluster)].append(i)
    for key in by_cluster:
        by_cluster[key].sort(key=lambda i: sessions[i].start)
    starts = {k: [sessions[i].start for i in v] for k, v in by_cluster.items()}

    mapping: dict[int, list[Query]] = defaultdict(list)
    issues: list[Issue] = []
    for q in sorted(queries, key=lambda q: (q.start, q.end, q.query_id)):
        key = (q.warehouse, q.cluster)
        pos = bisect_right(starts.get(key, []), q.start) - 1
        if pos >= 0:
            idx = by_cluster[key][pos]
            if q.end <= sessions[idx].end:
                mapping[idx].append(q)
                continue
        issues.append(
            Issue(
                "query_outside_session",
                q.warehouse,
                q.cluster,
                q.start,
                f"query {q.query_id} is not inside any session of its cluster",
            )
        )
    return mapping, issues


def hourly_seconds(sessions: Iterable[Session]) -> dict[tuple[str, int], int]:
    """Billed cluster-seconds per (warehouse, hour start), minimums included."""
    out: dict[tuple[str, int], int] = defaultdict(int)
    for s in sessions:
        t, stop = s.start, s.billed_end
        while t < stop:
            hour = t - t % HOUR
            nxt = min(stop, hour + HOUR)
            out[(s.warehouse, hour)] += nxt - t
            t = nxt
    return dict(out)


def reconcile(sessions: Iterable[Session], metering: Iterable[MeterRow]) -> list[Break]:
    """Compare rebuilt warehouse-hours with the metering export; list every difference."""
    rebuilt = [(w, h, s) for (w, h), s in sorted(hourly_seconds(sessions).items())]
    metered = [(m.warehouse, m.hour, m.billed_seconds) for m in metering]
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE rebuilt(warehouse VARCHAR, hour BIGINT, seconds BIGINT)")
        con.execute("CREATE TABLE metered(warehouse VARCHAR, hour BIGINT, seconds BIGINT)")
        if rebuilt:
            con.executemany("INSERT INTO rebuilt VALUES (?, ?, ?)", rebuilt)
        if metered:
            con.executemany("INSERT INTO metered VALUES (?, ?, ?)", metered)
        rows = con.execute(
            """
            SELECT coalesce(m.warehouse, r.warehouse) AS warehouse,
                   coalesce(m.hour, r.hour) AS hour,
                   coalesce(m.seconds, 0) AS metered,
                   coalesce(r.seconds, 0) AS rebuilt
            FROM metered m
            FULL OUTER JOIN rebuilt r ON m.warehouse = r.warehouse AND m.hour = r.hour
            WHERE coalesce(m.seconds, 0) <> coalesce(r.seconds, 0)
            ORDER BY hour, warehouse
            """
        ).fetchall()
    finally:
        con.close()
    return [Break(w, int(h), int(m), int(r)) for w, h, m, r in rows]


CREDIT_TOLERANCE = 1e-6  # the export rounds credits to 6 places


def reconcile_credits(
    metering: Iterable[MeterRow], warehouses: Iterable[Warehouse]
) -> list[CreditBreak]:
    """Rows whose credits differ from billed_seconds * the warehouse's credits per hour / 3600."""
    rate = {w.name: w.credits_per_hour for w in warehouses}
    out: list[CreditBreak] = []
    for m in sorted(metering, key=lambda m: (m.hour, m.warehouse)):
        expected = round(m.billed_seconds * rate[m.warehouse] / 3600, 6)
        if abs(m.credits - expected) > CREDIT_TOLERANCE:
            out.append(CreditBreak(m.warehouse, m.hour, m.billed_seconds, m.credits, expected))
    return out
