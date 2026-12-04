# Query Optimization (Item 1)

EXPLAIN-driven index optimization for the ReconDesk hot queries. Every
index below was added only after EXPLAIN showed a full table scan and the
benchmark measured a real latency improvement. One candidate (the
allocation `amount` index) was tried, measured, and **removed** because it
did not help — see "Queries that did not benefit".

## Queries analyzed

| # | Query | Source | Before (EXPLAIN) |
|---|---|---|---|
| Q1 | `SUM(amount)` over all invoices | `core/api.py:74`, `core/views.py:27` | `type=ALL`, key None, ~99,522 rows — full table scan |
| Q2 | `SUM(amount)` over all payments | `core/api.py:75`, `core/views.py:28` | `type=ALL`, key None, ~97,042 rows — full table scan |
| Q3 | `SUM(amount)` over all allocations | `core/api.py:76`, `core/views.py:29` | `type=ALL`, key None, ~49,970 rows — full table scan |
| Q4 | Batched customer lookup by email (500 in one query) | `connectors/sync_service.py:_fetch_customer_maps` | `type=ALL`, key None, ~10,246 rows — full table scan |
| Q5 | Batched customer lookup by name (500 in one query) | `connectors/sync_service.py:_fetch_customer_maps` | `type=ALL`, key None, ~10,246 rows — full table scan |
| Q6 | Batched invoice upsert lookup by `(source, external_id)` (500) | `connectors/sync_service.py:persist_batch` | `type=range`, key `unique_source_external_invoice` — already indexed |
| Q7 | Batched payment upsert lookup by `(source, external_id)` (500) | `connectors/sync_service.py:persist_batch` | `type=range`, key `unique_source_external_payment` — already indexed |
| Q8 | Batched invoice lookup by `number` (500) | `connectors/sync_service.py:persist_batch` | `type=range`, key `number` (unique) — already indexed |
| Q9 | Allocated-payment check by `payment_id` (500) | `connectors/sync_service.py:persist_batch` | `type=range`, key payment FK — already indexed |
| Q10 | Allocations for one invoice (summed in Python) | `core/services.py:30`, `core/models.py:Invoice.allocated` | `type=ref`, key `unique_invoice_payment_allocation`, 1 row — already indexed |
| Q11 | Allocations for one payment (summed in Python) | `core/services.py:34`, `core/models.py:Payment.unallocated` | `type=ref`, key payment FK, 1 row — already indexed |

The single-row `resolve_customer` fallback
(`connectors/sync_service.py:resolve_customer`, `email__iexact` /
`name__iexact`) is not a hot path: the batched `_fetch_customer_maps`
does the lookups for a whole sync page, and `resolve_customer` only runs
as a defensive fallback when the batch re-fetch misses. It was not
benchmarked separately. Note: `__iexact` generates `UPPER(col)`, which a
plain B-tree index cannot serve; the batched path uses exact `__in`
lookups, which the new indexes do serve.

## Indexes added

Migration `core/migrations/0005_query_optimization_indexes.py`
(`db_index=True` on the model fields, following the existing convention
from `0003`, which used `db_index=True` for `source`/`reference`).

| Index | Column | Justification (EXPLAIN evidence) |
|---|---|---|
| `core_customer_email_bfa7e28a` | `Customer.email` | Q4 was a full table scan (`ALL`, 10,246 rows). After: `range` on this index. |
| `core_customer_name_6a91951d` | `Customer.name` | Q5 was a full table scan (`ALL`, 10,246 rows). After: `range` on this index. |
| `core_invoice_amount_251c8d55` | `Invoice.amount` | Q1 was a full table scan. After: `index` (covering index scan, `Using index`). |
| `core_payment_amount_c6d97d87` | `Payment.amount` | Q2 was a full table scan. After: `index` (covering index scan, `Using index`). |

No other application logic was changed. No query was rewritten.

## Before-and-after execution plans

### Q1 — invoice `SUM(amount)` (EXPLAIN ANALYZE)

Before — table scan, ~27.9 ms in the scan step:

```
-> Aggregate: sum(core_invoice.amount)  (actual time=42.4..42.4 rows=1)
    -> Table scan on core_invoice  (actual time=0.122..27.9 rows=100000)
```

After — covering index scan on the new amount index, ~22.4 ms:

```
-> Aggregate: sum(core_invoice.amount)  (actual time=42.1..42.1 rows=1)
    -> Covering index scan on core_invoice using core_invoice_amount_251c8d55
       (actual time=0.11..22.4 rows=100000)
```

### Q4 — batched customer lookup by email (EXPLAIN ANALYZE)

Before — filter over a full table scan, ~20.7 ms:

```
-> Filter: (core_customer.email in (...500 emails...))
   (actual time=0.129..20.7 rows=500)
    -> Table scan on core_customer  (actual time=0.0502..3.08 rows=10000)
```

After — index range scan, ~5.4 ms:

```
-> Index range scan on core_customer using core_customer_email_bfa7e28a
   over (email = ... OR 498 more), with index condition
   (actual time=0.0585..5.41 rows=500)
```

### Q3 — allocation `SUM(amount)` (EXPLAIN ANALYZE, no index added)

Before and after are the same — still a table scan, because no index
was added for this query (see "Queries that did not benefit"):

```
-> Aggregate: sum(core_paymentallocation.amount)  (actual time=16.7..16.7 rows=1)
    -> Table scan on core_paymentallocation  (actual time=0.603..10.7 rows=50000)
```

## Benchmark methodology

- **Script:** `scripts/benchmark_queries.py` (reproduces everything below).
  It creates an isolated database, applies migrations, seeds deterministic
  data, captures EXPLAIN and EXPLAIN ANALYZE, then benchmarks each query.
- **Database:** isolated MySQL database `recondesk_bench` — never the
  application database (`recondesk`) and never existing user data.
- **Dataset (fixed seed 42):** 10,000 customers, 100,000 invoices,
  100,000 payments, 50,000 payment allocations. All seeded invoices and
  payments have `source="mock"` and an `external_id`, so the sync upsert
  lookups hit real rows. Seeding took 33.77 s.
- **Runs:** 5 warm-up executions per query (excluded), then 30 measured
  executions per query. Same seeded data, same database configuration,
  same machine for before and after. The "before" run used the schema
  without migration 0005; the "after" run used the same data after
  applying migration 0005.
- **MySQL:** 8.4.13. `innodb_buffer_pool_size` 128 MB (default),
  `innodb_flush_log_at_trx_commit` 1 (default). No other tuning.
- **Machine:** Linux 7.0.0-44-generic x86_64, 4 CPUs, 7.7 GiB RAM
  (shared VM cell). Timings are end-to-end through the Django ORM
  (query + Python/ORM overhead), measured with `time.perf_counter()`.
- **Files:** `scripts/benchmark_queries_before.json` and
  `scripts/benchmark_queries_after.json` hold the full EXPLAIN output,
  EXPLAIN ANALYZE text, and per-query mean / p95 / min / max for all
  11 queries.

## Before-and-after results

Mean and p95 latency in milliseconds, 30 measured runs each (5 warm-up
excluded). "Change" is the after mean relative to the before mean.

| Query | Before mean | After mean | Change | Before p95 | After p95 |
|---|---|---|---|---|---|
| Q1 invoice `SUM` | 31.165 | 28.383 | **-8.9%** | 32.353 | 29.555 |
| Q2 payment `SUM` | 32.215 | 30.310 | **-5.9%** | 35.693 | 37.930 |
| Q3 allocation `SUM` | 14.433 | 14.802 | +2.6% (no change) | 14.582 | 15.161 |
| Q4 customer by email (batch 500) | 26.123 | 13.503 | **-48.3%** | 28.028 | 14.504 |
| Q5 customer by name (batch 500) | 26.946 | 13.091 | **-51.4%** | 28.113 | 13.634 |
| Q6 invoice upsert lookup | 21.210 | 20.454 | -3.6% (no change) | 23.210 | 22.111 |
| Q7 payment upsert lookup | 20.363 | 20.384 | +0.1% (no change) | 23.539 | 26.479 |
| Q8 invoice number lookup | 17.532 | 18.495 | +5.5% (no change) | 18.740 | 19.584 |
| Q9 allocated-payment check | 6.216 | 5.427 | -12.7% (no change) | 7.690 | 5.761 |
| Q10 allocations for one invoice | 0.785 | 0.817 | +4.1% (no change) | 0.816 | 1.007 |
| Q11 allocations for one payment | 0.976 | 0.770 | -21.1% (no change) | 1.106 | 0.949 |

The "no change" rows are queries whose plan did not change (they were
already indexed); their small differences are run-to-run variance, not
an effect of this change. The two SUM improvements (Q1, Q2) are modest
but consistent: all three after-runs for Q1 (27.6, 27.2, 28.4 ms) and Q2
(28.9, 27.4, 30.3 ms) came in below their before means (31.2, 32.2 ms),
and the plan changed from a full table scan to a covering index scan.

**What the numbers mean in practice:** the batched customer lookups
(Q4, Q5) run once per sync page (500 records). A 100,000-record sync is
200 pages, so ~400 customer lookups; halving each one from ~26 ms to
~13 ms saves roughly 5 seconds per full sync at this dataset size. The
dashboard SUMs (Q1, Q2) run on every dashboard / summary load; the
saving there is ~3 ms per query.

## Queries that did not benefit from indexing

- **Q3 — allocation `SUM(amount)`.** A `PaymentAllocation.amount` index
  was tried first: EXPLAIN changed to a covering index scan, but mean
  latency was unchanged across repeated runs (before 14.433 ms; after
  14.323 ms and 13.563 ms in two runs with the index, versus 14.802 ms
  without it — all within run-to-run variance). At 50,000 rows the table
  is small enough that the scan is already cheap, so the index was
  **removed** and is not in migration 0005. The query still does a full
  table scan; that is the correct call at this dataset size.
- **Q6–Q11 — upsert lookups, number lookup, allocated-payment check,
  per-row allocation sums.** These were already served by indexes before
  this change (the `(source, external_id)` unique constraints, the
  unique `number` index, and the allocation foreign-key indexes). Their
  EXPLAIN plans did not change and their latencies did not change. No
  index was added for them, and none is needed.
- **`resolve_customer` (`email__iexact` / `name__iexact`).** Not
  benchmarked: it is only a defensive fallback (the batched path does
  the real lookups), and a plain B-tree index cannot serve `UPPER(col)`
  in any case. Left unchanged.

## Reproducing

MySQL 8.4 must be running and the `recondesk` user must exist (see the
CI MySQL job for the same setup). Then, from the repo root:

```bash
# Seed the isolated benchmark database (creates it if needed)
MYSQL_DATABASE=recondesk_bench MYSQL_USER=recondesk \
  MYSQL_PASSWORD=test_password \
  python scripts/benchmark_queries.py --seed

# Capture EXPLAIN plans and benchmark the current schema
MYSQL_DATABASE=recondesk_bench MYSQL_USER=recondesk \
  MYSQL_PASSWORD=test_password \
  python scripts/benchmark_queries.py --benchmark \
  --output scripts/benchmark_queries_after.json
```

Re-running `--seed` drops and re-creates the same deterministic data
(fixed seed 42). To get a "before" comparison, check out the schema
without migration 0005, seed, and benchmark; then apply 0005 and
benchmark again on the same data.
