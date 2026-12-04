-- 01_monthly_revenue.sql
-- Monthly invoice revenue with month-over-month change.
--
-- Business rule: revenue is the SUM of invoice amounts for invoices
-- issued in the month (core/api.py summary: invoiced = SUM of all
-- Invoice.amount). The fact table carries the full invoice amount on
-- every row for that invoice, so an invoice paid by N payments appears
-- on N rows — the CTE below deduplicates to one row per invoice
-- (MAX amount, grouped by invoice_id) before summing, so no invoice
-- is double-counted.
--
-- Window function: LAG() gives the previous month's revenue for the
-- month-over-month change and percentage change.
--
-- Compatibility: CTEs and window functions are supported by MySQL 8.4
-- and SQLite. Month grouping uses the integer year/month columns of
-- dim_date (no engine-specific date formatting). ROUND(x, 2) and the
-- 100.0 float literal behave the same on both engines.
-- Run against the warehouse tables after `python manage.py build_warehouse`.

WITH invoice_monthly AS (
    -- One row per source invoice: dedupe the fact rows so an invoice
    -- with several allocations contributes its amount exactly once.
    SELECT
        d.year,
        d.month,
        d.month_name,
        f.invoice_id,
        MAX(f.invoice_amount) AS invoice_amount
    FROM warehouse_fact_invoice_payment f
    JOIN warehouse_dim_date d
        ON d.date_key = f.invoice_date_key
    WHERE f.invoice_id IS NOT NULL
    GROUP BY d.year, d.month, d.month_name, f.invoice_id
),
monthly AS (
    SELECT
        year,
        month,
        month_name,
        SUM(invoice_amount) AS revenue
    FROM invoice_monthly
    GROUP BY year, month, month_name
),
with_lag AS (
    SELECT
        year,
        month,
        month_name,
        revenue,
        LAG(revenue) OVER (ORDER BY year, month) AS prev_month_revenue
    FROM monthly
)
SELECT
    year,
    month,
    month_name,
    revenue,
    prev_month_revenue,
    revenue - prev_month_revenue AS mom_change,
    CASE
        WHEN prev_month_revenue IS NULL OR prev_month_revenue = 0 THEN NULL
        ELSE ROUND(
            100.0 * (revenue - prev_month_revenue) / prev_month_revenue, 2
        )
    END AS mom_change_pct
FROM with_lag
ORDER BY year, month;
