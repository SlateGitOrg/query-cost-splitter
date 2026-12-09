"""Command line interface: generate, reconcile, allocate, compare, whatif, explain."""

from __future__ import annotations

import csv
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import Annotated

import typer
from rich import box
from rich.console import Console
from rich.table import Table

from query_cost_splitter.allocate import (
    CAUSER_PAYS,
    PLATFORM,
    POLICIES,
    Charge,
    allocate,
    explain_query,
    invoice_cents,
    invoice_credits,
    team_cents,
)
from query_cost_splitter.generate import DEFAULT_DAYS, DEFAULT_START, generate_dataset
from query_cost_splitter.model import PRICE_PER_CREDIT, iso
from query_cost_splitter.store import Dataset, load_dataset, write_dataset
from query_cost_splitter.timeline import (
    assign_queries,
    rebuild_sessions,
    reconcile,
    reconcile_credits,
)
from query_cost_splitter.whatif import whatif

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)

DataOpt = Annotated[Path, typer.Option("--data", help="Directory with the Parquet inputs.")]
OutOpt = Annotated[Path, typer.Option("--out", help="Directory for the CSV tables.")]
PolicyOpt = Annotated[str, typer.Option("--policy", help="causer-pays | proportional | platform")]


def _table(*headers: str) -> Table:
    t = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    for i, h in enumerate(headers):
        t.add_column(h, justify="left" if i == 0 else "right", no_wrap=True)
    return t


def _credits(x: Fraction) -> str:
    return f"{float(x):,.2f}"


def _dollars(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def _load(data: Path) -> Dataset:
    try:
        return load_dataset(data)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc


@contextmanager
def _input_errors() -> Iterator[None]:
    """Turn a ValueError about the input data into an error line and exit code 2."""
    try:
        yield
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc


def _policy(policy: str) -> str:
    if policy not in POLICIES:
        typer.echo(f"error: unknown policy {policy!r}; choose from {', '.join(POLICIES)}", err=True)
        raise typer.Exit(2)
    return policy


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _ordered(teams: dict[str, Charge]) -> list[str]:
    return sorted(t for t in teams if t != PLATFORM) + ([PLATFORM] if PLATFORM in teams else [])


def _trusted(ds: Dataset, console: Console) -> None:
    """Refuse to allocate until the rebuilt sessions reconcile with the metering export."""
    sessions, _ = rebuild_sessions(ds.events, ds.warehouses, ds.queries)
    breaks = reconcile(sessions, ds.metering)
    credit_breaks = reconcile_credits(ds.metering, ds.warehouses)
    if breaks or credit_breaks:
        console.print(
            f"[bold]{len(breaks) + len(credit_breaks)} warehouse-hours do not reconcile; "
            "run `query-cost-splitter reconcile`."
        )
        raise typer.Exit(1)


@app.command()
def generate(
    out: Annotated[Path, typer.Option("--out", help="Target directory.")] = Path(".tmp/data"),
    seed: Annotated[int, typer.Option(help="Random seed.")] = 7,
    start: Annotated[
        str, typer.Option(help="First day, YYYY-MM-DD (UTC).")
    ] = DEFAULT_START.isoformat(),
    days: Annotated[int, typer.Option(help="Number of days.")] = DEFAULT_DAYS,
) -> None:
    """Write a synthetic month of warehouse activity as Parquet."""
    ds = generate_dataset(seed, date.fromisoformat(start), days)
    write_dataset(ds, out)
    Console().print(
        f"wrote {len(ds.queries):,} queries, {len(ds.events):,} events and "
        f"{len(ds.metering):,} metered warehouse-hours to {out}"
    )


@app.command("reconcile")
def reconcile_cmd(
    data: DataOpt = Path(".tmp/data"),
    out: OutOpt = Path(".tmp/out"),
    infer: Annotated[bool, typer.Option(help="Infer missing SUSPEND events.")] = True,
    limit: Annotated[int, typer.Option(help="Most breaks to print (the CSV lists all).")] = 20,
) -> None:
    """Rebuild billed sessions and compare them with the hourly metering export."""
    console = Console(highlight=False)
    ds = _load(data)
    with _input_errors():
        sessions, issues = rebuild_sessions(ds.events, ds.warehouses, ds.queries, infer=infer)
        _, outside = assign_queries(sessions, ds.queries)
        breaks = reconcile(sessions, ds.metering)
        credit_breaks = reconcile_credits(ds.metering, ds.warehouses)
    _write_csv(
        out / "reconcile_breaks.csv",
        ["warehouse", "hour_utc", "metered_seconds", "rebuilt_seconds", "delta_seconds"],
        [
            [
                b.warehouse,
                iso(b.hour),
                str(b.metered_seconds),
                str(b.rebuilt_seconds),
                f"{b.delta:+d}",
            ]
            for b in breaks
        ],
    )
    console.print(f"{len(sessions):,} sessions rebuilt from {len(ds.events):,} events")
    for issue in issues + outside:
        console.print(
            f"{issue.kind}: {issue.warehouse} cluster {issue.cluster} "
            f"at {iso(issue.ts)}: {issue.detail}"
        )
    for c in credit_breaks[:limit]:
        console.print(
            f"credits_mismatch: {c.warehouse} at {iso(c.hour)}: export says "
            f"{c.metered_credits} credits for {c.billed_seconds} s, "
            f"the warehouse rate gives {c.expected_credits}"
        )
    if not breaks and not credit_breaks:
        console.print("every warehouse-hour matches the metering export, seconds and credits")
        return
    if not breaks:
        console.print(f"{len(credit_breaks)} metering rows have credits that do not match")
        raise typer.Exit(1)
    table = _table("Warehouse", "Hour (UTC)", "Metered s", "Rebuilt s", "Delta s")
    for b in breaks[:limit]:
        table.add_row(
            b.warehouse,
            iso(b.hour),
            str(b.metered_seconds),
            str(b.rebuilt_seconds),
            f"{b.delta:+d}",
        )
    console.print(table)
    console.print(f"{len(breaks)} warehouse-hours do not match")
    raise typer.Exit(1)


@app.command("allocate")
def allocate_cmd(
    policy: PolicyOpt = CAUSER_PAYS,
    data: DataOpt = Path(".tmp/data"),
    out: OutOpt = Path(".tmp/out"),
) -> None:
    """Charge every billed second to teams under one policy; the total row is the invoice."""
    console = Console(highlight=False)
    policy = _policy(policy)
    ds = _load(data)
    with _input_errors():
        _trusted(ds, console)
        alloc = allocate(ds, policy)
        teams = alloc.by_team()
        invoice = invoice_credits(ds)
        cents = team_cents(teams, invoice)
    table = _table("Team", "Active", "Idle", "Min pad", "Credits", "Dollars")
    rows: list[list[str]] = []
    for team in _ordered(teams):
        c = teams[team]
        row = [
            team,
            _credits(c.active),
            _credits(c.idle),
            _credits(c.pad),
            _credits(c.total),
            _dollars(cents[team]),
        ]
        table.add_row(*row)
        rows.append(row)
    total = Charge()
    for c in teams.values():
        total.add(c)
    total_row = [
        "total", _credits(total.active), _credits(total.idle), _credits(total.pad),
        _credits(total.total), _dollars(invoice_cents(invoice)),
    ]  # fmt: skip
    table.add_section()
    table.add_row(*total_row)
    rows.append(total_row)
    console.print(f"policy: {policy}  price: ${float(PRICE_PER_CREDIT):.2f} per credit")
    console.print(table)
    _write_csv(
        out / f"allocate_{policy}.csv",
        ["team", "active_credits", "idle_credits", "pad_credits", "credits", "dollars"],
        rows,
    )


@app.command()
def compare(data: DataOpt = Path(".tmp/data"), out: OutOpt = Path(".tmp/out")) -> None:
    """The same month under all three policies, in dollars per team."""
    console = Console(highlight=False)
    ds = _load(data)
    per_policy = {}
    with _input_errors():
        _trusted(ds, console)
        invoice = invoice_credits(ds)
        for p in POLICIES:
            per_policy[p] = team_cents(allocate(ds, p).by_team(), invoice)
    names = sorted({t for cents in per_policy.values() for t in cents if t != PLATFORM})
    if any(PLATFORM in cents for cents in per_policy.values()):
        names.append(PLATFORM)
    table = _table("Team", *POLICIES)
    rows = []
    for team in names:
        row = [team] + [_dollars(per_policy[p].get(team, 0)) for p in POLICIES]
        table.add_row(*row)
        rows.append(row)
    total_row = ["total"] + [_dollars(sum(per_policy[p].values())) for p in POLICIES]
    table.add_section()
    table.add_row(*total_row)
    rows.append(total_row)
    console.print(table)
    _write_csv(out / "compare.csv", ["team", *POLICIES], rows)


@app.command("whatif")
def whatif_cmd(
    warehouse: Annotated[str, typer.Option(help="Warehouse to re-simulate.")],
    auto_suspend: Annotated[str, typer.Option(help="Comma-separated seconds, e.g. 60,120,300.")],
    policy: PolicyOpt = CAUSER_PAYS,
    data: DataOpt = Path(".tmp/data"),
    out: OutOpt = Path(".tmp/out"),
) -> None:
    """Credits per team if the warehouse used other auto-suspend settings."""
    console = Console(highlight=False)
    policy = _policy(policy)
    ds = _load(data)
    try:
        settings = [int(x) for x in auto_suspend.split(",") if x.strip()]
        rows = whatif(ds, warehouse, settings, policy)
    except (KeyError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    names = sorted({t for r in rows for t in r.teams if t != PLATFORM})
    if any(PLATFORM in r.teams for r in rows):
        names.append(PLATFORM)
    table = _table("Team", *[f"{r.auto_suspend}s" for r in rows])
    csv_rows = []
    for team in names:
        cells = [_credits(r.teams[team].total) if team in r.teams else "0.00" for r in rows]
        table.add_row(team, *cells)
        csv_rows.append([team, *cells])
    totals = [_credits(r.total) for r in rows]
    table.add_section()
    table.add_row("total", *totals)
    table.add_row("sessions", *[f"{r.sessions:,}" for r in rows])
    csv_rows.append(["total", *totals])
    console.print(f"{warehouse}: credits per team by auto-suspend ({policy})")
    console.print(table)
    _write_csv(
        out / f"whatif_{warehouse}.csv", ["team", *[f"{r.auto_suspend}s" for r in rows]], csv_rows
    )


@app.command()
def explain(
    query_id: Annotated[int, typer.Option(help="Query to explain.")],
    policy: PolicyOpt = CAUSER_PAYS,
    data: DataOpt = Path(".tmp/data"),
    out: OutOpt = Path(".tmp/out"),
) -> None:
    """The segments of the session that make up one query's charge."""
    console = Console(highlight=False)
    policy = _policy(policy)
    ds = _load(data)
    try:
        q, session, rows = explain_query(ds, query_id, policy)
    except (KeyError, ValueError) as exc:
        typer.echo(f"error: {exc.args[0]}", err=True)
        raise typer.Exit(2) from exc
    console.print(
        f"query {q.query_id} ({q.team}) on {q.warehouse} cluster {q.cluster}, "
        f"{iso(q.start)} to {iso(q.end)}"
    )
    console.print(
        f"session {iso(session.start)} to {iso(session.end)}, billed {session.billed_seconds}s "
        f"({session.pad_seconds}s minimum pad), policy {policy}"
    )
    table = _table("Kind", "From", "To", "Why", "Seconds", "Credits")
    csv_rows = []
    for r in rows:
        cells = [
            r.kind,
            iso(r.start)[11:],
            iso(r.end)[11:],
            r.detail,
            f"{float(r.seconds):.2f}",
            f"{float(r.credits):.5f}",
        ]
        table.add_row(*cells)
        csv_rows.append(cells)
    total_s = sum((r.seconds for r in rows), Fraction(0))
    total_c = sum((r.credits for r in rows), Fraction(0))
    total_row = ["total", "", "", "", f"{float(total_s):.2f}", f"{float(total_c):.5f}"]
    table.add_section()
    table.add_row(*total_row)
    csv_rows.append(total_row)
    console.print(table)
    _write_csv(
        out / f"explain_{query_id}_{policy}.csv",
        ["kind", "from", "to", "why", "seconds", "credits"],
        csv_rows,
    )


if __name__ == "__main__":
    app()
