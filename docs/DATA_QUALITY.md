# Data Quality and Rejected-Record Quarantine (Item 3)

Every record a connector fetches is either accepted (mapped and
upserted) or rejected (failed mapping and quarantined). Nothing is
silently dropped: a rejection is persisted in full, counted on the
sync run, and reconciled against what was fetched.

## 1. Ingestion validation flow

The flow is unchanged from before Item 3, except that a mapping
failure is now persisted instead of sampled:

1. `connectors.sync_service.run_sync` fetches one page at a time
   (cursor pagination) for each resource (`invoices`, then
   `payments`).
2. Each raw record goes through `connector.map_to_internal`, which
   calls the pure mapping functions in `connectors.mapping`
   (`map_invoice` / `map_payment`). Mapping never touches the
   database.
3. Mapping validates, in order: the record is a JSON object; the
   required `id`; the customer (a name or an email, and a valid email
   when one is given); the required text fields; the dates (ISO
   `YYYY-MM-DD`); the datetimes (ISO 8601); the amount (via
   `core.logic.money` — positive, at most two decimals, exactly the
   same validation ReconDesk's own money gets).
4. A record that fails raises `MappingError` (record id, field,
   human-readable reason, stable reason code). The sync catches it,
   counts it, persists it to the quarantine, and continues with the
   next record. One bad record never crashes the run.
5. Records that map successfully are upserted in bulk by
   `persist_batch` (created / updated / skipped — see
   `docs/CONNECTORS.md` for the skip rules).

The mapping rules themselves are unchanged. Only the handling of a
failure changed: before Item 3 the failure was counted and only the
first 50 samples were kept in the run's JSON `details`; now every
failure is persisted in `RejectedRecord` and the run details hold
only an aggregated summary.

## 2. RejectedRecord schema

`connectors.models.RejectedRecord` (`connectors` migration `0002`).
One row per *distinct* rejected record (see §4 for what "distinct"
means).

| Field | Type | Meaning |
|---|---|---|
| `source_name` | CharField(80), indexed | Connector/source, e.g. `mock`. |
| `resource` | CharField(40), indexed | Entity type, e.g. `invoices` / `payments`. |
| `external_id` | CharField(80), indexed, blank | External source id when available; `""` when the record has none. |
| `payload` | JSONField | Original rejected record, sanitised (see §3). |
| `field` | CharField(80) | The field that failed validation, e.g. `amount`. |
| `reason_code` | CharField(40), indexed | Stable machine-readable reason, e.g. `invalid_amount`. |
| `reason` | TextField | Human-readable reason, e.g. `Invalid amount`. |
| `sync_run` | FK → `ConnectorSyncRun`, nullable, `SET_NULL` | Latest sync run that saw this rejection. The quarantine survives if the run row is ever removed. |
| `first_seen` | DateTimeField | When this rejection was first recorded. Never changes on repeat. |
| `last_seen` | DateTimeField | When this rejection was most recently seen. |
| `occurrence_count` | PositiveIntegerField | How many times this exact rejection has been seen. Starts at 1. |
| `fingerprint` | CharField(64), unique, indexed | Deterministic deduplication key (SHA-256). See §4. |

Composite index on (`source_name`, `resource`) for the common
"show me this connector's rejections" query. Rows are ordered by
`-last_seen` (most recently seen first).

## 3. Rejection reason taxonomy

`MappingError.code` is always one of these. The code is stable (safe
to aggregate and alert on); `reason` carries the human-readable
detail, which may include the offending value.

| Code | Meaning | Raised by |
|---|---|---|
| `missing_field` | A required field is missing or empty. | `_require`, `_text` |
| `invalid_date` | A date field is not a valid ISO date. | `_parse_date` |
| `invalid_datetime` | A datetime field is not a valid ISO datetime. | `_parse_datetime` |
| `invalid_amount` | An amount is not a positive number with at most two decimals. | `_parse_amount` (`core.logic.money`) |
| `invalid_email` | A customer email has no `@`. | `_customer` |
| `missing_customer` | Neither a customer name nor an email was supplied. | `_customer` |
| `invalid_record` | The record is not a JSON object. | `map_invoice`, `map_payment` |
| `mapping_error` | Fallback when a caller does not supply a code. | `MappingError` default |

### Payload safety

The stored `payload` is the original record with secret-looking
keys removed (`connectors.quarantine.sanitize_payload`): any key
whose lowercased name contains `token`, `password`, `passwd`,
`secret`, `api_key`, `apikey`, `authorization` or `credential` is
dropped before storage. The bare word `auth` is deliberately not in
the list (it would also drop legitimate fields such as `author`).
Connector payloads are business records (ids, numbers, amounts,
dates, names, emails) and should never contain credentials; the
sanitiser is a defence-in-depth measure, and no secret is ever
written to the run details either.

## 4. Quarantine deduplication strategy

**Fingerprint.** `connectors.quarantine.compute_fingerprint` builds
a SHA-256 hex digest (64 chars) over a canonical JSON object:

```json
{
  "source": "<source_name>",
  "resource": "<resource>",
  "external_id": "<external id or \"\">",
  "payload": "<canonical JSON of the sanitised payload, sorted keys>",
  "field": "<rejection field>",
  "reason_code": "<reason code>"
}
```

Canonical JSON means sorted keys and compact separators
(`DjangoJSONEncoder`, so datetimes and decimals serialise
deterministically). The fingerprint is a `UNIQUE` database
constraint, so deduplication is enforced by the database, not by
application memory.

**What counts as "the same" rejection.** The same source record,
re-ingested with the same payload and failing for the same reason,
produces the same fingerprint. A different payload (e.g. the amount
changed from `"bad"` to `"also-bad"`) or a different reason produces
a different fingerprint and therefore a different quarantine row —
it is a different rejected record.

**Missing external ids.** When a record has no usable id,
`external_id` is `""` and the canonical payload carries the
identity. Two different payloads without ids get different
fingerprints; the same payload without an id is deduplicated. (The
mock session paginates by record id, so a no-id record cannot be a
cursor; the quarantine itself does not need the id.)

**Repeat behaviour (upsert).** `quarantine_rejection` first tries
an atomic `UPDATE` on the fingerprint (`last_seen = now`,
`occurrence_count = F("occurrence_count") + 1`,
`sync_run = latest run`). If no row exists it `CREATE`s one with
`occurrence_count = 1` and `first_seen = last_seen = now`. If the
`CREATE` hits the unique constraint (another writer created the row
in between), it falls back to the same atomic increment. On a repeat
the original `first_seen`, `payload`, `field`, `reason_code` and
`reason` are preserved; only `last_seen`, `occurrence_count` and
`sync_run` move.

**What is NOT deduplicated.** The run's rejection *counters* count
every occurrence, including repeats. A bad record seen twice counts
as two mapping errors (it was rejected twice) but occupies one
quarantine row with `occurrence_count = 2`. Repeats are never
silently discarded from the counters.

## 5. Data-quality counters

`ConnectorSyncRun` (migration `0002` adds the new fields):

| Field | Meaning |
|---|---|
| `records_fetched` | Raw records fetched from the source, across all pages and resources. |
| `records_accepted` | Records that passed mapping and reached the upsert step. *(new)* |
| `mapping_errors` | Records that failed mapping — i.e. rows rejected. This is the rejected-rows count; the name is kept for backward compatibility. |
| `records_created` | Accepted records inserted as new rows. |
| `records_updated` | Accepted records whose stored values changed. |
| `records_skipped` | Accepted records not written: unchanged rows, protected rows (finalised invoice / allocated payment) whose external values differ, and invoice-number collisions. |
| `quarantine_failures` | Rejected records that could **not** be durably persisted to the quarantine. *(new)* A run with any is marked failed and its watermark is not advanced. |
| `reconciliation_status` | `not_reconciled` / `passed` / `failed`. *(new)* See §6. |
| `details` | Aggregated summaries only: `rejection_summary` (`total`, counts by `reason_code` and by `resource`), `reconciliation` (status + discrepancies), `customers_created`, `full`, `use_bulk`, and (capped at 20) `skipped_reasons`. No raw payloads, no capped sample list. |

### The accounting invariant

Every fetched record has exactly one of two fates, and every
accepted record has exactly one upsert outcome:

```
records_fetched  == records_accepted + mapping_errors
records_accepted == records_created + records_updated + records_skipped
```

Combined: `fetched == created + updated + skipped + rejected`.
`persist_batch` guarantees the second equation (it partitions every
mapped record into exactly one of created / updated / skipped), and
the sync loop guarantees the first (each raw record either maps or
raises `MappingError`). `connectors.sync_service.reconcile_counts`
checks both equations and returns the status plus a list of
human-readable discrepancies (empty when the run reconciles).

## 6. Source-target reconciliation

Reconciliation is the accounting invariant in §5, evaluated per sync
run at the end of `run_sync` (for both the success path and the
failure path) and stored as `reconciliation_status` plus
`details["reconciliation"] = {"status": ..., "discrepancies": [...]}`.

- `passed` — both equations hold: every fetched record is accounted
  for (accepted or rejected) and every accepted record has an
  outcome (created, updated or skipped).
- `failed` — at least one equation is violated; `discrepancies`
  names each violated equation with the actual counts (e.g.
  `fetched (7) != accepted (4) + rejected (2)`).
- `not_reconciled` — the run never processed records (e.g. an
  `already_running` run that was refused by the lease).

**What reconciliation is NOT.** It never compares the total
source-table count with the total target-table count. Incremental
ingestion, historical records and source-side filtering make that
equality meaningless: a sync that fetches 2 changed records out of
10,000 in the source is correct, and the target legitimately holds
rows the source no longer returns. Reconciliation is per-run, over
the records *this run* fetched and what happened to each of them.

## 7. Example rejected-record entry

A payment whose amount is not a number, as stored in
`RejectedRecord` (from `tests/test_data_quality.py`):

```json
{
  "source_name": "mock",
  "resource": "payments",
  "external_id": "pay_00099",
  "payload": {
    "id": "pay_00099",
    "reference": "PAY-00099",
    "invoice_number": "MOCK-00000",
    "customer_name": "Customer 1",
    "customer_email": "customer1@example.test",
    "amount": "not-a-number",
    "paid_on": "2026-01-02",
    "updated_at": "2026-01-01T09:00:00+00:00"
  },
  "field": "amount",
  "reason_code": "invalid_amount",
  "reason": "Invalid amount",
  "first_seen": "2026-12-04T15:00:00+00:00",
  "last_seen": "2026-12-04T15:00:00+00:00",
  "occurrence_count": 1
}
```

The corresponding run shows `mapping_errors = 1`,
`rejection_summary = {"total": 1, "by_reason_code":
{"invalid_amount": 1}, "by_resource": {"payments": 1}}` and
`reconciliation_status = "passed"`.

## 8. Recovery and investigation workflow

**Investigate a rejection.** In the Django admin
(`RejectedRecord`, read-only) or the shell:

```python
from connectors.models import RejectedRecord
# Most recent rejections for a connector:
RejectedRecord.objects.filter(source_name="mock").order_by("-last_seen")[:10]
# All rejections of one kind:
RejectedRecord.objects.filter(reason_code="invalid_amount")
# One record, full payload:
RejectedRecord.objects.get(external_id="pay_00099").payload
```

**Fix the source and re-sync.** Correct the bad record in the
source system (or fix the mapping if the source is right and the
mapping is wrong), then run the sync again. A full sync re-fetches
the record; if it now maps, it is upserted normally and the
quarantine row simply stops growing (its `occurrence_count` and
`last_seen` freeze at the last failure). Quarantine rows are never
deleted automatically — they are the audit trail of what was
rejected and when. Deleting one is an explicit operator action in
the admin.

**A run failed with quarantine failures.** `run.status == "failed"`,
`run.quarantine_failures > 0`, and `run.error` names the first
failure. The watermark was **not** advanced, so the next sync
re-fetches from the previous cursor: the failed records are retried
(and, once the quarantine store is healthy, persisted), while the
records that did land are upserted idempotently (skipped as
unchanged). Check the database / quarantine store, then re-run the
sync; no manual cursor repair is needed.

**A run failed reconciliation.** `reconciliation_status == "failed"`
and `details["reconciliation"]["discrepancies"]` names the violated
equation with counts. This means records were lost or
double-counted inside the run (e.g. an exception mid-batch). Inspect
the run's counters against the invariant in §5, and check the run's
`error` for the underlying exception.

## 9. Tests performed

`tests/test_data_quality.py` — 22 tests, all passing on SQLite and
on MySQL 8.4.13 (see the final report for the full-suite counts).
Small deterministic fixtures (the mocked-HTTP `FakeSession` from
`tests/test_connectors.py`); every assertion is on database
contents, counts and statuses.

Covered: valid records ingest and reconcile; required-field,
invalid-date and invalid-amount failures persisted with clear
reasons and stable codes; missing identifiers (payload fingerprint,
two distinct no-id payloads, repeat dedup); original payload
preserved exactly (including extra/nested fields); secret keys
stripped from stored payloads; repeated bad records do not
duplicate (occurrence count increments, `first_seen` preserved,
latest run associated); fingerprint determinism; atomic upsert /
replay safety; multiple rejection reasons with a correct aggregate
summary; 60 rejections in one run all retained (no 50 cap);
data-quality counters and the invariant; reconciliation pass (real
sync) and deliberate mismatch (direct `reconcile_counts` checks);
watermark not advancing when quarantine persistence fails (and the
retry succeeding once the store is healthy); sync idempotency
unchanged; a refused (already-running) sync writes no quarantine
rows.

Existing connector, warehouse, Kafka, sync and concurrency tests
continue to pass (full suites: SQLite and MySQL — see the final
report). One pre-existing test was updated, not weakened:
`test_sync_logs_mapping_error_and_continues` now asserts on the
quarantine row (and the aggregate summary) instead of on the
removed 50-sample list in `details`.
