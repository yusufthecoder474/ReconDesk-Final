-- 02_customer_lifetime_value.sql
-- Customer lifetime value (LTV): total invoiced per customer, ranked.
--
-- Business rule: a customer's lifetime value is the SUM of their
-- invoices' amounts. As in 01_monthly_revenue, the fact table carries
-- the full invoice amount on every row for that invoice, so the CTE
-- deduplicates to one row per (customer, invoice) before summing —
-- an invoice paid by several payments is counted once.
--
-- Window functions: RANK() orders customers by lifetime value, and
-- SUM() OVER (ORDER BY lifetime_value DESC) is the running cumulative
-- revenue across the ranking (so the concentration of revenue in the
-- top customers is visible). The share column is each customer's
-- fraction of total invoiced revenue.
--
-- Compatibility: CTEs and window functions are supported by MySQL 8.4
-- and SQLite. The explicit ROWS frame is supported by both engines.
-- Run against the warehouse tables after `python manage.py build_warehouse`.

WITH invoice_per_customer AS (
    -- One row per (customer, invoice): dedupe the fact rows.
    SELECT
        f.customer_key,
        f.invoice_id,
        MAX(f.invoice_amount) AS invoice_amount
    FROM warehouse_fact_invoice_payment f
    WHERE f.invoice_id IS NOT NULL
    GROUP BY f.customer_key, f.invoice_id
),
customer_ltv AS (
    SELECT
        c.customer_id,
        c.name,
        c.email,
        SUM(i.invoice_amount) AS lifetime_value,
        COUNT(*) AS invoice_count
    FROM invoice_per_customer i
    JOIN warehouse_dim_customer c
        ON c.id = i.customer_key
    GROUP BY c.customer_id, c.name, c.email
)
SELECT
    customer_id,
    name,
    email,
    lifetime_value,
    invoice_count,
    RANK() OVER (ORDER BY lifetime_value DESC) AS ltv_rank,
    SUM(lifetime_value) OVER (
        ORDER BY lifetime_value DESC
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    ) AS cumulative_revenue,
    ROUND(
        100.0 * lifetime_value / SUM(lifetime_value) OVER (), 2
    ) AS share_pct
FROM customer_ltv
ORDER BY lifetime_value DESC;
