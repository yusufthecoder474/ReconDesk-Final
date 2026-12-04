# Warehouse benchmark (Item 2)

Measured evidence for the five analytical queries in `sql/`, on the
warehouse built by `python manage.py build_warehouse`. No numbers here
are estimated; every figure comes from a run of
`scripts/benchmark_warehouse.py`.

## Methodology

- **Database:** isolated MySQL 8.4.13 database `recondesk_bench_wh`
  (never the application database `recondesk`, never the Item 1
  benchmark database `recondesk_bench`, never a test database).
- **Dataset (fixed random seed 42):** 10,000 customers, 100,000
  invoices, 100,000 payments, 50,000 payment allocations. Allocations
  pair invoices and payments that share a customer (the OLTP
  `allocate()` rule); the pairs are a deterministic sample spread
  across customers. The warehouse built from it has 150,000 fact rows
  (50,000 `ALLOCATION` + 50,000 `INVOICE_ONLY` + 50,000
  `PAYMENT_ONLY`), 10,000 `dim_customer` rows and 366 `dim_date` rows.
- **Runs:** 5 warm-up executions excluded, then 30 measured executions
  per query, same data, same database configuration, same machine.
  Timing is end-to-end through the database cursor with
  `time.perf_counter()`.
- **Machine:** Linux x86_64, 4 CPUs, 7.7 GiB RAM, shared VM cell;
  `innodb_buffer_pool_size` 128 MB (default),
  `innodb_flush_log_at_trx_commit` 1 (default).
- **Q5 reference date:** 2026-01-01 (a fixed date after all seeded
  2025 data, so every unmatched payment has a positive age).
- **Reproducer:** `scripts/benchmark_warehouse.py`
  (`--seed` to create + seed + build the warehouse,
  `--benchmark --output <file>` to capture EXPLAIN / EXPLAIN ANALYZE
  and benchmark). The full before/after JSON reports are
  `scripts/benchmark_warehouse_before.json` (no covering indexes) and
  `scripts/benchmark_warehouse_after.json` (with migration `0002`).

## Results (mean / p95, 30 runs each)

| Query | Before (ms) | After (ms) | Change | Before p95 | After p95 |
|---|---|---|---|---|---|
| 01 monthly_revenue | 1022.115 | 755.342 | **-26.1%** | 1099.196 | 833.147 |
| 02 customer_lifetime_value | 783.539 | 438.277 | **-44.1%** | 862.195 | 466.439 |
| 03 average_payment_lag | 600.756 | 615.519 | +2.5% (no change) | 616.301 | 668.513 |
| 04 reconciliation_rate | 476.264 | 197.865 | **-58.5%** | 496.665 | 206.011 |
| 05 unmatched_payment_aging | 790.641 | 479.454 | **-39.4%** | 886.792 | 515.956 |

Result row counts are identical before and after (12, 10000, 12, 1, 4):
the indexes changed speed, not results.

## EXPLAIN evidence

Before the covering indexes, the fact table was accessed by full
table scan (`type: ALL`, ~149k rows, `Using where; Using temporary`)
for Q1 and Q2, and by a full index scan on the single-column
`invoice_id` / `payment_id` index for Q4 and Q5 — which still had to
look every measure up in the table (clustered index) for each row.
EXPLAIN ANALYZE showed the cost concentrated in the `GROUP BY`
aggregation using a temporary table (Q1: ~887 ms of its 1105 ms;
Q4: the index scan itself ~312 ms of its 518 ms).

After migration `0002`, the fact access is a covering index scan
(`Using index`, no table lookups) for all four affected queries:

- Q4 now uses `fact_invoice_alloc_idx` with `type: range` and
  `Using where; Using index` (was `type: index` on the plain
  `invoice_id` index, with table lookups).
- Q2 now uses `fact_customer_invoice_idx` with `type: index` and
  `Using where; Using index` (was `type: ALL`, a full table scan).
- Q1 and Q5 likewise use their covering indexes (`Using index`).

## Indexes added (migration `0002`) and justification

All four are composite **covering** indexes: the GROUP BY key first,
then the measures the query reads, so the query is an index-only scan
and (where the grouping matches the index order) the grouping streams
without a temporary table.

| Index | Columns | Serves | Evidence |
|---|---|---|---|
| `fact_customer_invoice_idx` | `(customer_key, invoice_id, invoice_amount)` | Q2 | Q2 fact access was a full table scan; now a covering index scan; mean -44.1% |
| `fact_invoice_alloc_idx` | `(invoice_id, allocation_amount, invoice_amount)` | Q4 | Q4 fact access was an index scan with table lookups; now a covering range scan; mean -58.5% |
| `fact_payment_alloc_idx` | `(payment_id, allocation_amount, payment_amount, payment_date_key)` | Q5 | Q5 fact access was an index scan with table lookups; now a covering index scan; mean -39.4% |
| `fact_invoice_date_idx` | `(invoice_date_key, invoice_id, invoice_amount)` | Q1 | Q1 fact access was a full table scan; now a covering index scan; mean -26.1% |

## What did NOT improve

**Q3 average_payment_lag is unchanged (+2.5%, within run-to-run
noise).** No index was added for it: it already uses the
`event_type` index (`type: ref`, `event_type = 'ALLOCATION'`) and its
cost is the `GROUP BY` over the 50,000 allocation rows plus two
`dim_date` lookups per row. None of the four covering indexes above
matches its access pattern (filter on `event_type`, then join on two
date keys), so no index was added for Q3 and no improvement is
claimed for it.

## ETL build time (for context, not a query benchmark)

Seeding the 100k/100k/50k OLTP dataset took 53.67 s. Building the
warehouse from it (`build_warehouse`, 150,000 fact rows) took
**62.36 s before the covering indexes** (migration `0001` only) and
**73.96 s after them** (migration `0002` applied — a full rebuild from
empty warehouse tables on the same machine and dataset, re-measured
4 December 2026). The +11.6 s (+18.6%) is the expected write cost of
maintaining four more indexes on every bulk insert; it is a one-off
load cost, traded against the 26–58% read speedups above. These are
one-off load times, not query latencies.
