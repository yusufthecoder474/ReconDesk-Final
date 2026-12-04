-- 04_reconciliation_rate.sql
-- Reconciliation rate: the percentage of invoices fully reconciled.
--
-- Definitions (from the actual business rules in core/models.py and
-- core/services.py):
-- - An invoice is RECONCILED when it is fully allocated, i.e.
--   SUM(allocation_amount for the invoice) = invoice.amount, so its
--   outstanding balance (Invoice.outstanding = amount - allocated) is 0.
--   allocate() prevents over-allocation, so allocated never exceeds
--   the invoice amount; `>=` is used below to be robust to any
--   rounding, and is equivalent to `=` on exact DECIMAL arithmetic.
-- - PARTIALLY ALLOCATED: 0 < allocated < amount.
-- - UNRECONCILED: allocated = 0 (no allocation at all).
-- - The `finalized` flag is NOT the reconciliation test: allocate()
--   sets finalized=True on the first allocation, so a partially paid
--   invoice is finalized but not reconciled.
-- - Numerator: count of fully reconciled invoices.
--   Denominator: count of all invoices.
--
-- The fact table's allocation_amount is the additive measure, so
-- SUM(allocation_amount) grouped by invoice is the allocated total
-- with no double-counting. invoice_amount is deduplicated with MAX
-- (one row per invoice) before the comparison.
--
-- Compatibility: CTEs are supported by MySQL 8.4 and SQLite. No
-- window function is needed here.
-- Run against the warehouse tables after `python manage.py build_warehouse`.

WITH invoice_allocation AS (
    SELECT
        f.invoice_id,
        MAX(f.invoice_amount) AS invoice_amount,
        SUM(f.allocation_amount) AS allocated_amount
    FROM warehouse_fact_invoice_payment f
    WHERE f.invoice_id IS NOT NULL
    GROUP BY f.invoice_id
),
invoice_status AS (
    SELECT
        invoice_id,
        invoice_amount,
        allocated_amount,
        CASE
            WHEN allocated_amount >= invoice_amount THEN 1
            ELSE 0
        END AS is_reconciled,
        CASE
            WHEN allocated_amount = 0 THEN 'unreconciled'
            WHEN allocated_amount >= invoice_amount THEN 'fully_reconciled'
            ELSE 'partially_allocated'
        END AS status
    FROM invoice_allocation
)
SELECT
    COUNT(*) AS total_invoices,
    SUM(is_reconciled) AS reconciled_invoices,
    SUM(CASE WHEN status = 'partially_allocated' THEN 1 ELSE 0 END)
        AS partially_allocated_invoices,
    SUM(CASE WHEN status = 'unreconciled' THEN 1 ELSE 0 END)
        AS unreconciled_invoices,
    ROUND(100.0 * SUM(is_reconciled) / COUNT(*), 2)
        AS reconciliation_rate_pct
FROM invoice_status;
