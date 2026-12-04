# Database design

## OLTP (existing)

Customer 1:N Invoice; Customer 1:N Payment. Invoice N:M Payment through PaymentAllocation with a unique invoice/payment pair. ReconciliationRun 1:N ReconciliationSuggestion. AuditEvent captures confirmed allocations. All money is DECIMAL(14,2). Customer and invoice foreign keys use PROTECT. Payment reference is indexed, intentionally not unique because duplicates are business exceptions. Service-level InnoDB locks guard aggregate allocation amounts.

## Warehouse (Item 2, star schema)

A separate analytical store in the `warehouse` Django app. It is built
from the OLTP tables by `python manage.py build_warehouse` (pandas
transform, idempotent upsert) and is never written back to. The OLTP
tables and their business logic are untouched. See
`docs/WAREHOUSE_BENCHMARK.md` for the measured query performance.

### Star-schema diagram

```
                    warehouse_dim_customer
                    - id (surrogate PK)
                    - customer_id (source Customer PK, UNIQUE)
                    - name, email
                            |
                            | 1:N (customer_key)
                            |
warehouse_dim_date          v
- date_key (YYYYMMDD, PK)   warehouse_fact_invoice_payment
- date (UNIQUE)             - id (surrogate PK)
- year, quarter, month,     - natural_key (UNIQUE, ETL idempotency key)
  month_name, day,          - event_type (ALLOCATION / INVOICE_ONLY /
  weekday, weekday_name,      PAYMENT_ONLY)
  day_of_year,              - invoice_id, payment_id, allocation_id
  week_of_year,               (source PKs, plain integers for traceability)
  is_weekend,               - customer_key -> dim_customer.id
  is_month_start,           - invoice_date_key -> dim_date.date_key
  is_month_end,             - payment_date_key -> dim_date.date_key
  day_number                 (toordinal; day diffs are integer subtraction)
                            - allocation_date_key -> dim_date.date_key
                            - invoice_number, payment_reference
                            - invoice_amount, payment_amount,
                              allocation_amount (DECIMAL(14,2))
                            - invoice_finalized
```

Relationships: one customer has many fact rows; one date appears as an
invoice date, a payment date and/or an allocation date on many fact
rows. The fact's source identifiers (`invoice_id`, `payment_id`,
`allocation_id`) are plain integers, not foreign keys into `core` —
the warehouse must not couple its schema to the OLTP tables, and the
ids are the traceability link back to the source record.

### Fact-table grain (the critical decision)

**Grain: one row per allocation (one invoice-payment pair), plus one
row per invoice with no allocation and one row per payment with no
allocation.** `event_type` names the row kind:

| event_type | Meaning | invoice fields | payment fields | allocation_amount |
|---|---|---|---|---|
| `ALLOCATION` | one allocation | populated | populated | the allocated amount |
| `INVOICE_ONLY` | invoice, no allocation yet | populated | NULL | 0 |
| `PAYMENT_ONLY` | payment, no allocation yet | NULL | populated | 0 |

This grain represents every case the business has:

- **Invoice with no payments** — one `INVOICE_ONLY` row.
- **Payment with no allocations** — one `PAYMENT_ONLY` row.
- **One invoice paid through multiple payments** — one `ALLOCATION`
  row per payment (the invoice appears on several rows).
- **One payment allocated across multiple invoices** — one
  `ALLOCATION` row per invoice (the payment appears on several rows).
- **Partial allocations** — an `ALLOCATION` row whose amount is less
  than the invoice (or payment) amount; the remainder is the
  outstanding / unallocated balance.
- **Fully reconciled invoices** — the invoice's `ALLOCATION` rows sum
  to its full amount (outstanding = 0).

**The double-counting problem and how this design avoids it.**
A single fact table cannot make invoice and payment amounts additive:
an invoice paid by two payments appears on two rows, each carrying the
full invoice amount, so a naive `SUM(invoice_amount)` counts it twice.
The design handles this by making the additivity explicit instead of
pretending it does not exist:

- `allocation_amount` is the **only fully additive measure**. `SUM`
  over any slice is the total allocated amount. It is correct because
  each allocation exists on exactly one row.
- `invoice_amount` and `payment_amount` are **reference measures, NOT
  additive** across rows. Analytical queries must deduplicate to one
  row per source invoice/payment (e.g. `MAX(invoice_amount)` grouped
  by `invoice_id`) before summing them. The five queries in `sql/`
  all do this; see their header comments.
- `natural_key` (`alloc:{invoice_id}:{payment_id}`,
  `inv:{invoice_id}`, `pay:{payment_id}`) is the unique idempotency
  key, so a re-run of the ETL upserts the same rows instead of
  duplicating them.

The alternative — three separate fact tables (one per invoice, one per
payment, one per allocation) — would make every measure additive in its
own table, but it triples the ETL and the query surface for a
read-only analytical copy whose consumers are five fixed queries. The
single allocation-grain fact with documented non-additivity is the
safer choice here because the trap (double-counting) is named in the
schema, in the model docstrings and in every query, and the tests
assert the exact deduplicated totals.

### ETL (`python manage.py build_warehouse`)

1. **Extract** — one Django ORM query per OLTP table
   (`Customer`, `Invoice`, `Payment`, `PaymentAllocation`), using
   `.values()` so no per-row queries are issued (no N+1).
2. **Transform (pandas)** — normalise dates, drop duplicate source
   rows, validate required fields (customer, dates and a positive
   amount must be present), build the `dim_date` rows for every
   referenced date, and construct the fact rows at the grain above.
   Rows that fail validation are skipped and counted in the summary,
   not loaded.
3. **Load** — chunked `bulk_create` with `update_conflicts=True`,
   keyed on the unique natural key (`customer_id`, `date_key`,
   `natural_key`). Each chunk loads in its own transaction, so a
   failed chunk rolls back cleanly and the rest still load; the
   command exits non-zero if any chunk failed. Re-running the command
   upserts the same rows, so the warehouse is unchanged (verified by
   `tests/test_warehouse.py::test_etl_idempotent_second_run_changes_nothing`).

The command never writes to the OLTP tables. It does not rewrite the
connector sync pipeline.

### Analytical queries (`sql/`)

Five queries, all using CTEs and window functions where appropriate,
all running against the warehouse tables. Date differences use
`dim_date.day_number` (an integer), so the arithmetic is portable
across MySQL 8.4 and SQLite.

| File | Question | Key technique |
|---|---|---|
| `01_monthly_revenue.sql` | Monthly invoice revenue + MoM change | Dedup to one row per invoice, `LAG()` |
| `02_customer_lifetime_value.sql` | Cumulative customer revenue, ranked | Dedup, `RANK()`, running `SUM() OVER` |
| `03_average_payment_lag.sql` | Avg days from invoice issue to payment | Lag per allocation (one observation per invoice-payment pair), integer day difference |
| `04_reconciliation_rate.sql` | % of invoices fully reconciled | Reconciled = allocated = amount (the actual `allocate()` rule); `finalized` is NOT the test |
| `05_unmatched_payment_aging.sql` | Payments with an unallocated balance, by age | Unallocated = payment − allocated; age = reference date − paid_on; buckets 0-30 / 31-60 / 61-90 / 90+ days |

`05` ages against a reference date given as a day ordinal
(`date.toordinal()`) in a `params` CTE; set it to the ordinal of the
date you are aging against (the file defaults to 2026-12-04).

### Warehouse indexes

Base indexes (migration `0001`): the unique natural keys, the foreign
keys, and two composite indexes on `(event_type, invoice_id)` and
`(event_type, payment_id)`. Covering indexes added in migration
`0002` after EXPLAIN evidence (see `docs/WAREHOUSE_BENCHMARK.md`):

- `fact_customer_invoice_idx` `(customer_key, invoice_id, invoice_amount)` — Q2.
- `fact_invoice_alloc_idx` `(invoice_id, allocation_amount, invoice_amount)` — Q4.
- `fact_payment_alloc_idx` `(payment_id, allocation_amount, payment_amount, payment_date_key)` — Q5.
- `fact_invoice_date_idx` `(invoice_date_key, invoice_id, invoice_amount)` — Q1.
