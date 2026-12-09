"""Re-simulate one warehouse under other auto-suspend values.

Query start, end and cluster stay fixed: the model assumes a query runs as long as it did,
whether or not the cluster was suspended just before it (no cache-warmth effect on duration).
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from query_cost_splitter.allocate import ZERO, Charge, allocate_sessions
from query_cost_splitter.store import Dataset
from query_cost_splitter.timeline import assign_queries, simulate_sessions


@dataclass(frozen=True, slots=True)
class WhatIfRow:
    auto_suspend: int
    sessions: int
    billed_credits: Fraction
    teams: dict[str, Charge]

    @property
    def total(self) -> Fraction:
        return sum((c.total for c in self.teams.values()), ZERO)


def whatif(ds: Dataset, warehouse: str, settings: list[int], policy: str) -> list[WhatIfRow]:
    wh = ds.warehouse(warehouse)
    queries = [q for q in ds.queries if q.warehouse == warehouse]
    rows: list[WhatIfRow] = []
    for value in settings:
        if value < 0:
            raise ValueError("auto-suspend must be zero or more seconds")
        sessions = simulate_sessions(queries, warehouse, value)
        mapping, issues = assign_queries(sessions, queries)
        if issues:
            raise ValueError("simulated sessions do not cover every query")
        alloc = allocate_sessions(sessions, mapping, [wh], policy)
        rows.append(WhatIfRow(value, len(sessions), alloc.billed_credits, alloc.by_team()))
    return rows
