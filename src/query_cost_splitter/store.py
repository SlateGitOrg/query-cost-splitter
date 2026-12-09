"""Parquet persistence for the four input tables."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from query_cost_splitter.model import Event, MeterRow, Query, Warehouse

QUERIES = "queries.parquet"
EVENTS = "events.parquet"
WAREHOUSES = "warehouses.parquet"
METERING = "metering.parquet"


@dataclass(slots=True)
class Dataset:
    warehouses: list[Warehouse] = field(default_factory=list)
    queries: list[Query] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    metering: list[MeterRow] = field(default_factory=list)

    def warehouse(self, name: str) -> Warehouse:
        for w in self.warehouses:
            if w.name == name:
                return w
        raise KeyError(f"unknown warehouse {name!r}")


def write_dataset(ds: Dataset, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "query_id": [q.query_id for q in ds.queries],
            "team": [q.team for q in ds.queries],
            "warehouse": [q.warehouse for q in ds.queries],
            "cluster_number": [q.cluster for q in ds.queries],
            "start": [q.start for q in ds.queries],
            "end": [q.end for q in ds.queries],
        },
        schema={
            "query_id": pl.Int64,
            "team": pl.String,
            "warehouse": pl.String,
            "cluster_number": pl.Int64,
            "start": pl.Int64,
            "end": pl.Int64,
        },
    ).write_parquet(directory / QUERIES)
    pl.DataFrame(
        {
            "warehouse": [e.warehouse for e in ds.events],
            "cluster_number": [e.cluster for e in ds.events],
            "event": [e.kind for e in ds.events],
            "ts": [e.ts for e in ds.events],
        },
        schema={
            "warehouse": pl.String,
            "cluster_number": pl.Int64,
            "event": pl.String,
            "ts": pl.Int64,
        },
    ).write_parquet(directory / EVENTS)
    pl.DataFrame(
        {
            "warehouse": [w.name for w in ds.warehouses],
            "credits_per_hour": [w.credits_per_hour for w in ds.warehouses],
            "auto_suspend_seconds": [w.auto_suspend_seconds for w in ds.warehouses],
            "max_clusters": [w.max_clusters for w in ds.warehouses],
        },
        schema={
            "warehouse": pl.String,
            "credits_per_hour": pl.Int64,
            "auto_suspend_seconds": pl.Int64,
            "max_clusters": pl.Int64,
        },
    ).write_parquet(directory / WAREHOUSES)
    pl.DataFrame(
        {
            "warehouse": [m.warehouse for m in ds.metering],
            "hour": [m.hour for m in ds.metering],
            "billed_seconds": [m.billed_seconds for m in ds.metering],
            "credits": [m.credits for m in ds.metering],
        },
        schema={
            "warehouse": pl.String,
            "hour": pl.Int64,
            "billed_seconds": pl.Int64,
            "credits": pl.Float64,
        },
    ).write_parquet(directory / METERING)


def load_dataset(directory: Path) -> Dataset:
    for name in (QUERIES, EVENTS, WAREHOUSES, METERING):
        if not (directory / name).exists():
            raise FileNotFoundError(
                f"{directory / name} not found; run `query-cost-splitter generate` first"
            )
    ds = Dataset(
        warehouses=[
            Warehouse(
                r["warehouse"], r["credits_per_hour"], r["auto_suspend_seconds"], r["max_clusters"]
            )
            for r in pl.read_parquet(directory / WAREHOUSES).iter_rows(named=True)
        ],
        queries=[
            Query(
                r["query_id"], r["team"], r["warehouse"], r["cluster_number"], r["start"], r["end"]
            )
            for r in pl.read_parquet(directory / QUERIES).iter_rows(named=True)
        ],
        events=[
            Event(r["warehouse"], r["cluster_number"], r["event"], r["ts"])
            for r in pl.read_parquet(directory / EVENTS).iter_rows(named=True)
        ],
        metering=[
            MeterRow(r["warehouse"], r["hour"], r["billed_seconds"], r["credits"])
            for r in pl.read_parquet(directory / METERING).iter_rows(named=True)
        ],
    )
    ids = [q.query_id for q in ds.queries]
    if len(set(ids)) != len(ids):
        dup = sorted(i for i, n in Counter(ids).items() if n > 1)[:5]
        raise ValueError(
            f"query_id must be unique in {directory / QUERIES}; duplicated ids include {dup}"
        )
    return ds
