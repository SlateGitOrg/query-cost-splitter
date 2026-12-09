"""Seeded synthetic month of warehouse activity: query log, events, config and metering.

Every day is generated from its own random stream (`seed` + date), so a slice of the month
holds exactly the days it covers. All data is synthetic.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import date, timedelta

from query_cost_splitter.model import (
    RESUME,
    SUSPEND,
    Event,
    MeterRow,
    Query,
    Session,
    Warehouse,
    epoch,
)
from query_cost_splitter.store import Dataset
from query_cost_splitter.timeline import hourly_seconds, simulate_sessions

TEAMS = ("risk", "finance", "growth", "bi-dashboards", "data-science", "ingestion")
WAREHOUSES = (
    Warehouse("BI_XS", 1, 600, 1),
    Warehouse("ETL_M", 4, 60, 1),
    Warehouse("DS_L", 8, 300, 2),
)
DEFAULT_START = date(2026, 9, 1)
DEFAULT_DAYS = 30
DROPPED_SUSPEND_DAY = date(2026, 9, 17)
SCALE_OUT_RUNNING = 4  # a query starting while this many run on DS_L goes to cluster 2

# team -> (median seconds, sigma) of the lognormal duration of its ad hoc queries
_DURATION = {
    "risk": (40.0, 0.8),
    "finance": (25.0, 0.7),
    "growth": (12.0, 0.9),
    "data-science": (150.0, 0.7),
}
_ETL_TEAMS = ("risk", "finance", "growth")
_ETL_WEIGHTS = (0.35, 0.30, 0.35)
_DAY_LIMIT = 23 * 3600 + 50 * 60  # no ETL_M query runs past 23:50, so no session crosses midnight


@dataclass(frozen=True, slots=True)
class _Raw:
    team: str
    warehouse: str
    start: int
    end: int


def _duration(rng: random.Random, team: str, lo: int = 1, hi: int = 1500) -> int:
    median, sigma = _DURATION[team]
    return max(lo, min(hi, round(rng.lognormvariate(math.log(median), sigma))))


def _bi_dashboards(rng: random.Random, base: int, weekday: bool) -> list[_Raw]:
    out: list[_Raw] = []
    if weekday:
        for slot in range(7 * 4, 19 * 4 + 1):  # every 15 minutes, 07:00-19:00
            start = base + slot * 900 + rng.randint(0, 20)
            out.append(_Raw("bi-dashboards", "BI_XS", start, start + rng.randint(3, 6)))
    n_adhoc = rng.randint(0, 2) if weekday else rng.randint(0, 1)
    for _ in range(n_adhoc):
        team = rng.choice(_ETL_TEAMS)
        start = base + 7 * 3600 + int(rng.random() * 12 * 3600)
        out.append(_Raw(team, "BI_XS", start, start + _duration(rng, team, 1, 120)))
    return out


def _etl_daytime(rng: random.Random, base: int, weekday: bool) -> list[_Raw]:
    out: list[_Raw] = []
    n = int((450 if weekday else 200) * rng.uniform(0.9, 1.1))
    for _ in range(n):
        team = rng.choices(_ETL_TEAMS, _ETL_WEIGHTS)[0]
        t0 = 5 * 3600 + int(rng.random() * (18.5 * 3600))
        group = 1 + (rng.randint(1, 3) if rng.random() < 0.3 else 0)
        for i in range(group):
            offset = t0 + (rng.randint(0, 15) if i else 0)
            dur = min(_duration(rng, team, 1, 900), _DAY_LIMIT - offset)
            out.append(_Raw(team, "ETL_M", base + offset, base + offset + max(dur, 1)))
    return out


def _ingestion_night(rng: random.Random, base: int) -> list[_Raw]:
    """Back-to-back loads from 01:00 until 03:00."""
    out: list[_Raw] = []
    t = base + 3600 + rng.randint(0, 30)
    while t < base + 3 * 3600:
        dur = max(120, min(900, round(rng.lognormvariate(math.log(300), 0.4))))
        out.append(_Raw("ingestion", "ETL_M", t, t + dur))
        t += dur + rng.randint(2, 12)
    return out


def _data_science(rng: random.Random, base: int, weekday: bool) -> list[_Raw]:
    out: list[_Raw] = []
    if weekday:
        for _ in range(rng.randint(4, 8)):
            start = base + 9 * 3600 + int(rng.random() * 9 * 3600)
            out.append(_Raw("data-science", "DS_L", start, start + _duration(rng, "data-science")))
        for _ in range(rng.randint(1, 3)):
            team = rng.choice(("growth", "risk"))
            start = base + 9 * 3600 + int(rng.random() * 9 * 3600)
            out.append(_Raw(team, "DS_L", start, start + _duration(rng, team, 5, 900)))
    # nightly job: four feature builds are still running at 23:00, so the 40-minute training
    # query starts as the fifth concurrent query and lands on the second cluster
    for i in range(4):
        start = base + 22 * 3600 + 58 * 60 + i * 15
        out.append(_Raw("data-science", "DS_L", start, start + rng.randint(180, 300)))
    start = base + 23 * 3600
    out.append(_Raw("data-science", "DS_L", start, start + 2400 + rng.randint(-120, 120)))
    return out


def _assign_clusters(raws: list[_Raw]) -> list[tuple[_Raw, int]]:
    """Cluster 1 unless SCALE_OUT_RUNNING queries already run on the warehouse."""
    out: list[tuple[_Raw, int]] = []
    running: list[int] = []
    for r in sorted(raws, key=lambda r: (r.start, r.end, r.team)):
        running = [e for e in running if e > r.start]
        cluster = 2 if r.warehouse == "DS_L" and len(running) >= SCALE_OUT_RUNNING else 1
        running.append(r.end)
        out.append((r, cluster))
    return out


def _dropped_suspend(sessions: list[Session]) -> Session | None:
    """The first ETL_M session on the dropped day after noon whose billing is plain."""
    noon = epoch(DROPPED_SUSPEND_DAY.year, DROPPED_SUSPEND_DAY.month, DROPPED_SUSPEND_DAY.day, 12)
    midnight = noon + 12 * 3600
    ordered = sorted((s for s in sessions if s.warehouse == "ETL_M"), key=lambda s: s.start)
    for i, s in enumerate(ordered[:-1]):
        if noon <= s.start < midnight - 3600 and s.pad_seconds == 0:
            if ordered[i + 1].start >= s.end:
                return s
    return None


def generate_dataset(
    seed: int = 7, start: date = DEFAULT_START, days: int = DEFAULT_DAYS
) -> Dataset:
    raws: list[_Raw] = []
    for i in range(days):
        day = start + timedelta(days=i)
        rng = random.Random(f"query-cost-splitter:{seed}:{day.isoformat()}")
        base = epoch(day.year, day.month, day.day)
        weekday = day.weekday() < 5
        raws += _bi_dashboards(rng, base, weekday)
        raws += _etl_daytime(rng, base, weekday)
        raws += _ingestion_night(rng, base)
        raws += _data_science(rng, base, weekday)

    placed = sorted(
        _assign_clusters(raws),
        key=lambda rc: (rc[0].start, rc[0].end, rc[0].warehouse, rc[0].team, rc[1]),
    )
    queries = [
        Query(i, r.team, r.warehouse, cluster, r.start, r.end)
        for i, (r, cluster) in enumerate(placed, start=1)
    ]

    sessions: list[Session] = []
    for w in WAREHOUSES:
        sessions += simulate_sessions(queries, w.name, w.auto_suspend_seconds)
    sessions.sort(key=lambda s: (s.warehouse, s.cluster, s.start))

    dropped = _dropped_suspend(sessions)
    events: list[Event] = []
    for s in sessions:
        events.append(Event(s.warehouse, s.cluster, RESUME, s.start))
        if dropped is None or s != dropped:
            events.append(Event(s.warehouse, s.cluster, SUSPEND, s.end))
    events.sort(key=lambda e: (e.ts, e.warehouse, e.cluster, e.kind))

    rate = {w.name: w.credits_per_hour for w in WAREHOUSES}
    metering = [
        MeterRow(w, h, secs, round(secs * rate[w] / 3600, 6))
        for (w, h), secs in sorted(
            hourly_seconds(sessions).items(), key=lambda kv: (kv[0][1], kv[0][0])
        )
    ]
    return Dataset(list(WAREHOUSES), queries, events, metering)
