"""Plain data types shared by every module. All timestamps are integer UTC epoch seconds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction

MIN_BILLED_SECONDS = 60
HOUR = 3600

RESUME = "RESUME"
SUSPEND = "SUSPEND"


@dataclass(frozen=True, slots=True)
class Warehouse:
    name: str
    credits_per_hour: int
    auto_suspend_seconds: int
    max_clusters: int

    @property
    def rate(self) -> Fraction:
        """Credits per cluster-second."""
        return Fraction(self.credits_per_hour, HOUR)


@dataclass(frozen=True, slots=True)
class Query:
    query_id: int
    team: str
    warehouse: str
    cluster: int
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Event:
    warehouse: str
    cluster: int
    kind: str
    ts: int


@dataclass(frozen=True, slots=True)
class MeterRow:
    warehouse: str
    hour: int
    billed_seconds: int
    credits: float


@dataclass(frozen=True, slots=True)
class Session:
    """One resume-to-suspend run of a single cluster, billed per second with a minimum."""

    warehouse: str
    cluster: int
    start: int
    end: int
    inferred: bool = False

    @property
    def billed_seconds(self) -> int:
        return max(self.end - self.start, MIN_BILLED_SECONDS)

    @property
    def billed_end(self) -> int:
        return self.start + self.billed_seconds

    @property
    def pad_seconds(self) -> int:
        return self.billed_seconds - (self.end - self.start)


def iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S")


def epoch(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp())


PRICE_PER_CREDIT = Fraction(3)
