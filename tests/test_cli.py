from __future__ import annotations

import csv

import pytest
from typer.testing import CliRunner

from conftest import clean
from query_cost_splitter.allocate import invoice_cents, invoice_credits
from query_cost_splitter.cli import app
from query_cost_splitter.generate import TEAMS

runner = CliRunner(env={"COLUMNS": "80"})


def run(*args: str):
    return runner.invoke(app, list(args))


def test_generate_writes_the_four_parquet_tables(tmp_path):
    result = run("generate", "--out", str(tmp_path / "d"), "--days", "2", "--start", "2026-09-02")
    assert result.exit_code == 0, result.output
    assert "queries" in clean(result.output)
    assert len(list((tmp_path / "d").glob("*.parquet"))) == 4


def test_allocate_lists_all_teams_and_a_total_equal_to_the_invoice(slice_ds, slice_dir, tmp_path):
    result = run(
        "allocate", "--policy", "causer-pays", "--data", str(slice_dir), "--out", str(tmp_path)
    )
    assert result.exit_code == 0, result.output
    text = clean(result.output)
    for team in TEAMS:
        assert team in text
    cents = invoice_cents(invoice_credits(slice_ds))
    assert "total " in text and f"${cents // 100:,}.{cents % 100:02d}" in text
    with (tmp_path / "allocate_causer-pays.csv").open() as fh:
        rows = list(csv.reader(fh))
    assert rows[0][0] == "team" and rows[-1][0] == "total"
    dollars = [int(r[-1].replace("$", "").replace(",", "").replace(".", "")) for r in rows[1:-1]]
    assert sum(dollars) == cents


@pytest.mark.parametrize("policy", ["proportional", "platform"])
def test_allocate_other_policies_also_total_the_invoice(slice_ds, slice_dir, tmp_path, policy):
    result = run("allocate", "--policy", policy, "--data", str(slice_dir), "--out", str(tmp_path))
    assert result.exit_code == 0, result.output
    cents = invoice_cents(invoice_credits(slice_ds))
    assert f"${cents // 100:,}.{cents % 100:02d}" in clean(result.output)


def test_compare_shows_the_three_policies_side_by_side(slice_dir, tmp_path):
    result = run("compare", "--data", str(slice_dir), "--out", str(tmp_path))
    assert result.exit_code == 0, result.output
    text = clean(result.output)
    assert "causer-pays proportional platform" in text
    assert "platform $" in text
    assert (tmp_path / "compare.csv").exists()


def test_reconcile_passes_with_inference_and_fails_without(slice_dir):
    ok = run("reconcile", "--data", str(slice_dir))
    assert ok.exit_code == 0
    assert "inferred_suspend" in clean(ok.output)
    assert "every warehouse-hour matches" in clean(ok.output)
    bad = run("reconcile", "--data", str(slice_dir), "--no-infer")
    assert bad.exit_code == 1
    assert "do not match" in clean(bad.output)


def test_allocate_refuses_data_that_does_not_reconcile(slice_ds, tmp_path):
    from dataclasses import replace

    from query_cost_splitter.model import MeterRow
    from query_cost_splitter.store import write_dataset

    first = slice_ds.metering[0]
    broken = [MeterRow(first.warehouse, first.hour, first.billed_seconds + 1, first.credits)]
    write_dataset(replace(slice_ds, metering=broken + slice_ds.metering[1:]), tmp_path)
    result = run("allocate", "--data", str(tmp_path), "--out", str(tmp_path / "o"))
    assert result.exit_code == 1
    assert "do not reconcile" in clean(result.output)


def test_credits_that_disagree_with_billed_seconds_fail_reconcile_and_allocate(slice_ds, tmp_path):
    from dataclasses import replace

    from query_cost_splitter.model import MeterRow
    from query_cost_splitter.store import write_dataset

    first = slice_ds.metering[0]
    broken = [MeterRow(first.warehouse, first.hour, first.billed_seconds, first.credits + 1.0)]
    write_dataset(replace(slice_ds, metering=broken + slice_ds.metering[1:]), tmp_path)
    rec = run("reconcile", "--data", str(tmp_path))
    assert rec.exit_code == 1
    assert "credits_mismatch" in clean(rec.output)
    result = run("allocate", "--data", str(tmp_path), "--out", str(tmp_path / "o"))
    assert result.exit_code == 1
    assert "do not reconcile" in clean(result.output)


def test_whatif_prints_credits_per_team_per_setting(slice_dir, tmp_path):
    result = run(
        "whatif", "--warehouse", "BI_XS", "--auto-suspend", "60,120,300,600",
        "--data", str(slice_dir), "--out", str(tmp_path),
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    text = clean(result.output)
    assert "Team 60s 120s 300s 600s" in text
    assert "bi-dashboards" in text and "sessions" in text
    assert (tmp_path / "whatif_BI_XS.csv").exists()


def test_explain_lists_the_segments_of_one_query(slice_ds, slice_dir):
    query = next(q for q in slice_ds.queries if q.team == "bi-dashboards")
    result = run("explain", "--query-id", str(query.query_id), "--data", str(slice_dir))
    assert result.exit_code == 0, result.output
    text = clean(result.output)
    assert f"query {query.query_id} (bi-dashboards) on BI_XS" in text
    assert "active" in text and "idle" in text and "total" in text


@pytest.mark.parametrize(
    "args",
    [
        ["allocate", "--policy", "fair"],
        ["whatif", "--warehouse", "NOPE", "--auto-suspend", "60"],
        ["whatif", "--warehouse", "BI_XS", "--auto-suspend", "sixty"],
        ["explain", "--query-id", "-5"],
    ],
)
def test_bad_input_exits_with_code_two(slice_dir, args):
    result = run(*args, "--data", str(slice_dir))
    assert result.exit_code == 2


def test_missing_data_directory_points_at_generate(tmp_path):
    result = run("allocate", "--data", str(tmp_path / "none"))
    assert result.exit_code == 2
    assert "query-cost-splitter generate" in clean(result.output)


def test_reconcile_and_explain_also_write_csv(slice_ds, slice_dir, tmp_path):
    rec = run("reconcile", "--data", str(slice_dir), "--no-infer", "--out", str(tmp_path))
    assert rec.exit_code == 1
    with (tmp_path / "reconcile_breaks.csv").open() as fh:
        rows = list(csv.reader(fh))
    assert rows[0][0] == "warehouse" and len(rows) == 2 and rows[1][0] == "ETL_M"
    query = next(q for q in slice_ds.queries if q.team == "bi-dashboards")
    exp = run(
        "explain",
        "--query-id",
        str(query.query_id),
        "--data",
        str(slice_dir),
        "--out",
        str(tmp_path),
    )
    assert exp.exit_code == 0, exp.output
    with (tmp_path / f"explain_{query.query_id}_causer-pays.csv").open() as fh:
        rows = list(csv.reader(fh))
    assert rows[0][0] == "kind" and rows[-1][0] == "total"


def test_queries_outside_every_session_exit_with_code_two_not_a_traceback(slice_ds, tmp_path):
    from dataclasses import replace

    from query_cost_splitter.store import write_dataset

    first = slice_ds.queries[0]
    moved = replace(first, start=first.start - 10_000_000, end=first.end - 10_000_000)
    write_dataset(replace(slice_ds, queries=[moved, *slice_ds.queries[1:]]), tmp_path)
    for cmd in ("allocate", "compare"):
        result = run(cmd, "--data", str(tmp_path), "--out", str(tmp_path / "o"))
        assert result.exit_code == 2, result.output
        assert "lie outside every session" in clean(result.output)
        assert not isinstance(result.exception, ValueError)


def test_duplicate_query_ids_are_rejected_when_loading(slice_ds, tmp_path):
    from dataclasses import replace

    from query_cost_splitter.store import write_dataset

    dup = replace(slice_ds.queries[1], query_id=slice_ds.queries[0].query_id)
    write_dataset(
        replace(slice_ds, queries=[slice_ds.queries[0], dup, *slice_ds.queries[2:]]), tmp_path
    )
    result = run("allocate", "--data", str(tmp_path), "--out", str(tmp_path / "o"))
    assert result.exit_code == 2
    assert "query_id must be unique" in clean(result.output)
