# query-cost-splitter

[![CI](https://github.com/SlateGitOrg/query-cost-splitter/actions/workflows/ci.yml/badge.svg)](https://github.com/SlateGitOrg/query-cost-splitter/actions/workflows/ci.yml)

![query-cost-splitter](assets/hero.png)

query-cost-splitter charges the compute of a shared cloud data warehouse back to the teams that use it. It rebuilds billed cluster sessions from the warehouse event log, reconciles them hour by hour with the metering export, and then splits every billed cluster-second (per-second credits, the 60-second minimum on each resume, and the auto-suspend idle tail) across the queries that caused it. Team credits add up to metered credits with exact `Fraction` equality, and team bills are rounded to cents so they add up to the invoice. All data in this repository is synthetic.

## The problem

A shared warehouse has several virtual warehouses: clusters billed per second while running, with a 60-second minimum each time a cluster resumes and an auto-suspend timeout after the last query. The data platform team charges the compute back to six consuming teams every month. Charging by query execution time leaves a large gap unexplained: idle tails, minimum-billing pads and multi-cluster scale-out. That gap is either absorbed by the platform budget or spread as an "overhead %", and the team whose 4-second dashboard refresh keeps a warehouse awake all day never sees what it costs.

In the generated month below, `bi-dashboards` runs about 1,000 refreshes of 3-6 seconds on `BI_XS`. Execution time is under 1% of what that team is billed under `causer-pays`; the rest is auto-suspend tail that those refreshes caused.

## How it works

```mermaid
flowchart LR
    Q[Query log<br/>team, warehouse, cluster, start, end] --> S[Session reconstruction<br/>RESUME/SUSPEND pairs, 60 s minimum]
    E[Warehouse events<br/>RESUME / SUSPEND] --> S
    S --> R{Reconcile per warehouse-hour<br/>against the metering export}
    M[Hourly metering export] --> R
    R --> A[Sweep-line allocator<br/>active, idle and minimum pad]
    A --> P[Policy<br/>causer-pays / proportional / platform]
    P --> C[Largest-remainder rounding<br/>team bills sum to the invoice]
    S --> W[Auto-suspend what-if simulator]
    W --> A
```

1. `query_cost_splitter.generate` writes four Parquet tables: the query log, the event log, the warehouse configuration and the hourly metering export. Timestamps (`start`, `end`, event `ts`, metering `hour`) are stored as `Int64` UTC epoch seconds, not Parquet timestamp types. `query_id` must be unique; loading rejects a log with duplicates.
2. `query_cost_splitter.timeline` pairs RESUME and SUSPEND events into sessions per cluster and bills each at least 60 seconds. A missing SUSPEND is inferred from the auto-suspend setting and reported. Rebuilt seconds are compared with the metering export for every warehouse-hour (a DuckDB full outer join), and every difference is listed. The export's `credits` column is checked too: each row must equal its billed seconds times the warehouse rate, rounded to 6 places, and a disagreeing row is reported as `credits_mismatch`. Allocation itself derives credits from seconds and the configured rate. `allocate` refuses to run while any hour does not reconcile.
3. `query_cost_splitter.allocate` cuts each session at query and session boundaries into segments with a constant set of running queries. An active segment is split equally among the queries running in it. Idle segments (gaps inside a session and the auto-suspend tail) and the minimum-billing pad are assigned by policy:
   - `causer-pays`: each idle segment goes to the query or queries that ended most recently before it (ties split equally); the pad goes to the session's queries by active share.
   - `proportional`: all idle time and pad in a session go to its queries by active share.
   - `platform`: idle time and pad go to a `platform` overhead line.
4. Team credits are exact `Fraction` values. Dollars are `credits * $3.00`, rounded to cents per team by the largest-remainder method, so the bills sum to the invoice to the cent.
5. `query_cost_splitter.whatif` re-simulates one warehouse under other auto-suspend values. It holds each query's start, end and cluster fixed, which assumes no cache-warmth effect on duration: a query that would have hit a cold cache is not made slower.
6. `query_cost_splitter.oracle` is a per-second brute-force allocator used only by the tests.

The allocator computes each query's active seconds from a running prefix sum of `1/k` over the segments, so the sweep of a session with `n` queries costs `O(n log n)`. Idle and pad seconds that are shared by active share are summed per session and spread over the queries once, and `causer-pays` idle segments touch only their owners, so the allocation adds one pass over the session's queries plus the owners listed for its idle segments (each query is the owner of at most one segment). Idle time before the first query of a session (the generator never produces it) is charged to the queries that start first under `causer-pays`; a session with no queries goes to the platform line.

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

query-cost-splitter generate                      # synthetic month into .tmp/data (seed 7)
query-cost-splitter reconcile                     # rebuilt sessions vs the metering export
query-cost-splitter allocate --policy causer-pays # also: proportional, platform
query-cost-splitter compare                       # the three policies side by side
query-cost-splitter whatif --warehouse BI_XS --auto-suspend 60,120,300,600
query-cost-splitter explain --query-id 5          # segments behind one query's charge
```

Tables are printed with rich and written as CSV to `.tmp/out` (`allocate_<policy>.csv`, `compare.csv`, `whatif_<warehouse>.csv`, `explain_<id>_<policy>.csv`, and `reconcile_breaks.csv`, which lists every break, header only when there are none). `--data` and `--out` change the directories.

## Example output

The month is 2026-09-01 to 2026-09-30 UTC with seed 7: 20,496 queries (the exact count can differ by platform: the generator draws lognormal durations and rounds them with the C library's math functions, so other systems may land a few queries away) on three warehouses (`BI_XS` 1 credit/h with 600 s auto-suspend, `ETL_M` 4 credits/h with 60 s, `DS_L` 8 credits/h with 300 s and up to two clusters). One `ETL_M` SUSPEND on 2026-09-17 is dropped from the event log while the metering export stays complete.

`query-cost-splitter reconcile` infers it and every warehouse-hour then matches:

```text
7,446 sessions rebuilt from 14,891 events
inferred_suspend: ETL_M cluster 1 at 2026-09-17 12:08:56: no SUSPEND for the
session resumed at 2026-09-17 12:07:18; inferred from auto-suspend 60s after the
last query
every warehouse-hour matches the metering export, seconds and credits
```

`query-cost-splitter reconcile --no-infer` reads the session as running until the next RESUME and shows the break, confined to that one hour:

```text
7,446 sessions rebuilt from 14,891 events
missing_suspend: ETL_M cluster 1 at 2026-09-17 12:07:18: session has no SUSPEND;
read as running until the next RESUME

 Warehouse            Hour (UTC)   Metered s   Rebuilt s   Delta s
 ─────────────────────────────────────────────────────────────────
 ETL_M       2026-09-17 12:00:00        1567        1772      +205

1 warehouse-hours do not match
```

`query-cost-splitter allocate --policy causer-pays`:

```text
policy: causer-pays  price: $3.00 per credit

 Team            Active     Idle   Min pad    Credits     Dollars
 ────────────────────────────────────────────────────────────────
 bi-dashboards     1.34   178.17      0.00     179.51     $538.55
 data-science    226.55   116.72      0.00     343.26   $1,029.79
 finance         135.24   147.09      0.00     282.32     $846.97
 growth           92.41   187.09      0.00     279.49     $838.48
 ingestion       240.92     6.93      0.00     247.85     $743.55
 risk            271.40   187.10      0.00     458.50   $1,375.51

 total           967.86   823.09      0.00   1,790.95   $5,372.85
```

The total row is the invoice (1,790.95 credits at $3.00). With this configuration no session is shorter than 60 seconds, so the minimum-pad column is zero. A short auto-suspend makes pads appear: the `whatif` run for `ETL_M` after the `BI_XS` table below re-simulates it at 5 s, where sessions shorter than 60 s are billed up to the minimum (the tests assert a non-zero pad there; the `whatif` table prints team totals, not the pad column). `query-cost-splitter compare` shows the same month under all three policies:

```text

 Team            causer-pays   proportional    platform
 ──────────────────────────────────────────────────────
 bi-dashboards       $538.55        $531.46       $4.03
 data-science      $1,029.79      $1,032.61     $679.64
 finance             $846.97        $853.74     $405.72
 growth              $838.48        $776.67     $277.22
 ingestion           $743.55        $743.55     $722.77
 risk              $1,375.51      $1,434.82     $814.20
 platform              $0.00          $0.00   $2,469.27

 total             $5,372.85      $5,372.85   $5,372.85
```

`query-cost-splitter whatif --warehouse BI_XS --auto-suspend 60,120,300,600` (credits per team, `causer-pays`):

```text
BI_XS: credits per team by auto-suspend (causer-pays)

 Team              60s    120s    300s     600s
 ──────────────────────────────────────────────
 bi-dashboards   19.25   37.14   90.71   179.51
 finance          0.17    0.27    0.55     0.88
 growth           0.28    0.50    1.05     1.63
 risk             0.39    0.57    0.99     1.61

 total           20.10   38.47   93.30   183.64
 sessions        1,104   1,101   1,092    1,075
```

`query-cost-splitter whatif --warehouse ETL_M --auto-suspend 5,30,60`:

```text
ETL_M: credits per team by auto-suspend (causer-pays)

 Team            5s        30s        60s
 ────────────────────────────────────────
 finance     205.75     225.81     281.44
 growth      217.57     213.39     264.85
 ingestion   244.22     246.85     247.85
 risk        324.16     368.03     438.59

 total       991.71   1,054.08   1,232.74
 sessions     9,098      7,328      6,158
```

## Design decisions

- **Exact arithmetic.** Credits are `fractions.Fraction` throughout and only the final dollar amounts are integers. A float allocator would make "team credits equal metered credits" a tolerance check; with `Fraction` it is an equality, and the tests assert it.
- **Reconcile before allocating.** Rebuilt warehouse-hours must equal the metering export, otherwise `allocate` exits with an error. The cost is that dirty logs block a bill until the break is explained; the benefit is that no policy argument is ever really an argument about missing events.
- **Policy is an explicit input.** `causer-pays` is the sharpest signal for owners of idle time but is order-sensitive: the last query before a gap pays for it. `proportional` is steadier but taxes teams for idle time they did not cause. `platform` is simplest and hides the cost. `compare` prints all three so the disagreement is visible rather than chosen silently.
- **Sweep line with a per-second oracle.** The sweep-line allocator is the product; the per-second allocator is slow, obvious and kept in `query_cost_splitter.oracle` so the tests can check the sweep on 200 random timelines per policy.
- **Inferred SUSPEND events are flagged, not silent.** The inferred time is the last query end in the session plus the auto-suspend setting, capped at the next RESUME. This is exact when the warehouse really suspended on its timeout, and the reconcile step proves whether it did.

## Testing

```bash
GITHUB_ACTIONS=true CI=true COLUMNS=80 pytest -q
ruff check . && ruff format --check .
```

83 tests cover the hand fixtures (390-second session under three policies, the 4-second query with a 60-second minimum), the sweep against the per-second oracle, conservation under each policy on the full generated month, shuffle invariance, the dropped SUSPEND, the planted patterns (`bi-dashboards` receives at least 90% of `BI_XS` idle credits, `data-science` at least 80% of `DS_L` cluster 2, `ingestion` idle share on `ETL_M` below 10%), the what-if against a per-second re-simulation, and the CLI output.

## Project layout

```text
src/query_cost_splitter/
  model.py      timestamps, Session, billing minimum
  generate.py   seeded synthetic month
  store.py      Parquet read and write
  timeline.py   sessions, containment, reconciliation, session simulation
  allocate.py   sweep-line allocator, policies, cent rounding, explain
  whatif.py     auto-suspend re-simulation
  oracle.py     per-second brute force (tests only)
  cli.py        typer commands
tests/          pytest suite
```

## License

MIT
