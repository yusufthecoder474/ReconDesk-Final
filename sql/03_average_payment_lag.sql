-- 03_average_payment_lag.sql
-- Average payment lag: the time between invoice issuance and payment.
--
-- Definition of payment lag: for each allocation (one invoice-payment
-- pair) lag = payment.paid_on - invoice.issued_on, in days. The
-- average is taken over allocation rows. This handles multiple
-- allocations without duplicating invoice or payment measures: each
-- allocation is a distinct invoice-payment event, so an invoice paid
-- by two payments contributes two lag observations (one per payment),
-- and a payment split across two invoices contributes two lag
-- observations (one per invoice). No invoice or payment amount is
-- summed here, so there is no double-counting risk.
--
-- Date arithmetic: the difference is computed from dim_date.day_number
-- (Python date.toordinal()), a plain integer, so it is a simple
-- integer subtraction. That keeps the query portable — MySQL and
-- SQLite have different date functions, but both subtract integers.
-- A negative lag means the payment date precedes the invoice issue
-- date (possible when a payment is recorded before its invoice).
--
-- Compatibility: CTEs are supported by MySQL 8.4 and SQLite. No
-- window function is needed here; the overall average is a separate
-- CTE cross-joined to the monthly breakdown.
-- Run against the warehouse tables after `python manage.py build_warehouse`.

WITH allocation_lag AS (
    SELECT
        f.invoice_id,
        f.payment_id,
        d_inv.year AS invoice_year,
        d_inv.month AS invoice_month,
        d_pay.day_number - d_inv.day_number AS lag_days
    FROM warehouse_fact_invoice_payment f
    JOIN warehouse_dim_date d_inv
        ON d_inv.date_key = f.invoice_date_key
    JOIN warehouse_dim_date d_pay
        ON d_pay.date_key = f.payment_date_key
    WHERE f.event_type = 'ALLOCATION'
),
monthly AS (
    SELECT
        invoice_year,
        invoice_month,
        COUNT(*) AS allocations,
        ROUND(AVG(lag_days), 2) AS avg_lag_days,
        MIN(lag_days) AS min_lag_days,
        MAX(lag_days) AS max_lag_days
    FROM allocation_lag
    GROUP BY invoice_year, invoice_month
),
overall AS (
    SELECT ROUND(AVG(lag_days), 2) AS overall_avg_lag_days
    FROM allocation_lag
)
SELECT
    m.invoice_year,
    m.invoice_month,
    m.allocations,
    m.avg_lag_days,
    m.min_lag_days,
    m.max_lag_days,
    o.overall_avg_lag_days
FROM monthly m
CROSS JOIN overall o
ORDER BY m.invoice_year, m.invoice_month;
