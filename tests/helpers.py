from __future__ import annotations

from query_cost_splitter.model import Query, Session, epoch


def t(h: int, m: int = 0, s: int = 0) -> int:
    """A time on 2026-09-01 UTC."""
    return epoch(2026, 9, 1, h, m, s)


def q(qid: int, team: str, start: int, end: int, cluster: int = 1, wh: str = "WH") -> Query:
    return Query(qid, team, wh, cluster, start, end)


def session(start: int, end: int, cluster: int = 1, wh: str = "WH") -> Session:
    return Session(wh, cluster, start, end)
