-- 05_unmatched_payment_aging.sql
-- Unmatched payment aging: payments with an unallocated balance,
-- grouped into aging buckets by how long the balance has been open.
--
-- Definitions (from core/models.py Payment.unallocated):
-- - A payment's unallocated balance = payment.amount -
--   SUM(allocation_amount for the payment). A payment is UNMATCHED
--   (has an open balance) when unallocated > 0. A payment whose
--   allocations sum to its full amount is fully allocated and does
--   not appear here.
-- - Age (days) = reference date - payment.paid_on. The reference date
--   is the `as_of_day` parameter below (a day ordinal, i.e. Python
--   date.toordinal()). Set it to the ordinal of the date you are
--   aging against (normally today). The default literal is the ordinal
--   of 2026-12-04; replace it before running against a live warehouse.
--   Age is computed from dim_date.day_number (an integer), so the
--   arithmetic is a plain integer subtraction and the query is
--   portable across MySQL 8.4 and SQLite.
-- - Aging buckets: 0-30 days, 31-60 days, 61-90 days, 90+ days.
--
-- The fact table's allocation_amount is additive, so
-- SUM(allocation_amount) grouped by payment is the allocated total
-- with no double-counting. payment_amount is deduplicated with MAX
-- (one row per payment).
--
-- Compatibility: CTEs are supported by MySQL 8.4 and SQLite. No
-- window function is needed here.
-- Run against the warehouse tables after `python manage.py build_warehouse`.

WITH params AS (
    -- Reference date for aging, as a day ordinal (Python
    -- date.toordinal()). Replace the literal with the ordinal of the
    -- date you are aging against. Default: 2026-12-04.
    SELECT 739954 AS as_of_day
),
payment_allocation AS (
    SELECT
        f.payment_id,
        MAX(f.payment_amount) AS payment_amount,
        SUM(f.allocation_amount) AS allocated_amount,
        MAX(f.payment_date_key) AS payment_date_key
    FROM warehouse_fact_invoice_payment f
    WHERE f.payment_id IS NOT NULL
    GROUP BY f.payment_id
),
unmatched AS (
    SELECT
        p.payment_id,
        p.payment_amount - p.allocated_amount AS unallocated_amount,
        (SELECT as_of_day FROM params) - d.day_number AS age_days
    FROM payment_allocation p
    JOIN warehouse_dim_date d
        ON d.date_key = p.payment_date_key
    WHERE p.payment_amount - p.allocated_amount > 0
),
bucketed AS (
    SELECT
        unallocated_amount,
        age_days,
        CASE
            WHEN age_days <= 30 THEN '0-30 days'
            WHEN age_days <= 60 THEN '31-60 days'
            WHEN age_days <= 90 THEN '61-90 days'
            ELSE '90+ days'
        END AS age_bucket,
        CASE
            WHEN age_days <= 30 THEN 1
            WHEN age_days <= 60 THEN 2
            WHEN age_days <= 90 THEN 3
            ELSE 4
        END AS bucket_order
    FROM unmatched
)
SELECT
    age_bucket,
    COUNT(*) AS payment_count,
    ROUND(SUM(unallocated_amount), 2) AS total_unallocated,
    ROUND(AVG(unallocated_amount), 2) AS avg_unallocated,
    ROUND(AVG(age_days), 1) AS avg_age_days
FROM bucketed
GROUP BY age_bucket, bucket_order
ORDER BY bucket_order;
