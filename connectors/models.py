"""Sync bookkeeping for external connectors.

Three tables, three jobs:

* ``ConnectorSyncState`` — one row per connector, holding the incremental
  sync cursor (``last_synced_at`` / ``last_external_id``). The row is
  locked with ``SELECT ... FOR UPDATE`` when the cursor is advanced, so
  two transactions cannot advance it to different values.
* ``ConnectorSyncRun`` — one row per sync attempt, including runs that
  were refused because another run was active. The ``active_key`` column
  is the lease: it is set to the connector name while a run is in
  progress and cleared (NULL) when the run finishes. It is UNIQUE and
  NULLable, so MySQL and SQLite both allow many finished runs (NULL)
  but at most one live run per connector. A second starter that hits
  the unique constraint gets an ``already_running`` run instead of
  writing data — that is the "one clean winner" rule, enforced by the
  database, not by an in-process flag.
* ``RejectedRecord`` — one row per distinct rejected source record
  (the quarantine). A rejected record is identified by a deterministic
  fingerprint (source + resource + external id + canonical payload +
  rejection reason), so re-ingesting the same bad record increments
  its occurrence count instead of creating a duplicate row. See
  ``connectors.quarantine`` and ``docs/DATA_QUALITY.md``.
"""

from django.db import models


class ConnectorSyncState(models.Model):
    connector_name = models.CharField(max_length=80, unique=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_external_id = models.CharField(max_length=80, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.connector_name} @ {self.last_synced_at or 'never'}"


class ConnectorSyncRun(models.Model):
    STATUS_RUNNING = "running"
    STATUS_SUCCEEDED = "succeeded"
    STATUS_FAILED = "failed"
    STATUS_ALREADY_RUNNING = "already_running"
    STATUS_CHOICES = [
        (STATUS_RUNNING, "Running"),
        (STATUS_SUCCEEDED, "Succeeded"),
        (STATUS_FAILED, "Failed"),
        (STATUS_ALREADY_RUNNING, "Already running"),
    ]

    # Reconciliation: whether every fetched record was accounted for.
    # See ``connectors.sync_service.reconcile_counts`` and
    # ``docs/DATA_QUALITY.md`` for the invariant.
    RECONCILIATION_NOT_RECONCILED = "not_reconciled"
    RECONCILIATION_PASSED = "passed"
    RECONCILIATION_FAILED = "failed"
    RECONCILIATION_CHOICES = [
        (RECONCILIATION_NOT_RECONCILED, "Not reconciled"),
        (RECONCILIATION_PASSED, "Passed"),
        (RECONCILIATION_FAILED, "Failed"),
    ]

    connector_name = models.CharField(max_length=80, db_index=True)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_RUNNING
    )
    # Lease: connector name while live, NULL once finished. Unique, so
    # at most one live run per connector can exist in the database.
    active_key = models.CharField(
        max_length=80, unique=True, null=True, blank=True
    )
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    # Data-quality counters. The accounting invariant (see
    # docs/DATA_QUALITY.md) is:
    #   records_fetched == records_accepted + mapping_errors
    #   records_accepted == records_created + records_updated
    #                       + records_skipped
    # ``mapping_errors`` is the rejected-rows count (every record that
    # failed mapping); ``records_accepted`` is every record that passed
    # mapping and reached the upsert step. ``quarantine_failures``
    # counts rejected records that could not be durably persisted to
    # RejectedRecord — a run with any is marked failed and its
    # watermark is not advanced.
    records_fetched = models.PositiveIntegerField(default=0)
    records_accepted = models.PositiveIntegerField(default=0)
    records_created = models.PositiveIntegerField(default=0)
    records_updated = models.PositiveIntegerField(default=0)
    records_skipped = models.PositiveIntegerField(default=0)
    mapping_errors = models.PositiveIntegerField(default=0)
    quarantine_failures = models.PositiveIntegerField(default=0)
    reconciliation_status = models.CharField(
        max_length=20,
        choices=RECONCILIATION_CHOICES,
        default=RECONCILIATION_NOT_RECONCILED,
    )
    error = models.TextField(blank=True, default="")
    # Free-form detail: aggregated rejection summary (counts by reason
    # code — never the raw payloads, and never a capped sample list),
    # reconciliation result, customer creations, cursor before/after.
    # Never contains secrets.
    details = models.JSONField(default=dict)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.connector_name} #{self.pk} {self.status}"


class RejectedRecord(models.Model):
    """One quarantined source record that failed mapping.

    Identity is the deterministic ``fingerprint`` (SHA-256 of source +
    resource + external id + canonical payload + rejection field +
    reason code). Re-ingesting the same bad record updates the
    existing row (``last_seen``, ``occurrence_count``, ``sync_run``)
    instead of creating a duplicate; the original ``first_seen``,
    ``payload`` and rejection reason are preserved. A record with no
    external id is fingerprinted from its canonical payload, so two
    different payloads without ids still get distinct rows.

    ``payload`` is the original rejected record, sanitised (see
    ``connectors.quarantine.sanitize_payload``): keys that look like
    credentials or tokens are dropped before storage, so no secret
    ever lands in the quarantine.
    """

    source_name = models.CharField(max_length=80, db_index=True)
    # Resource/entity type, e.g. "invoices" or "payments".
    resource = models.CharField(max_length=40, db_index=True)
    # External source identifier when available; "" when missing.
    external_id = models.CharField(max_length=80, blank=True, default="", db_index=True)
    # Original rejected payload (sanitised JSON).
    payload = models.JSONField()
    # The field that failed validation, e.g. "amount".
    field = models.CharField(max_length=80)
    # Stable machine-readable reason, e.g. "invalid_amount".
    reason_code = models.CharField(max_length=40, db_index=True)
    # Human-readable reason, e.g. "Invalid amount".
    reason = models.TextField()
    # Latest sync run that saw this rejection. SET_NULL so the
    # quarantine survives if the run row is ever removed.
    sync_run = models.ForeignKey(
        ConnectorSyncRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rejected_records",
    )
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    occurrence_count = models.PositiveIntegerField(default=1)
    # Deterministic deduplication key; see connectors.quarantine.
    fingerprint = models.CharField(max_length=64, unique=True, db_index=True)

    class Meta:
        ordering = ["-last_seen"]
        indexes = [
            models.Index(
                fields=["source_name", "resource"],
                name="rejected_source_resource_idx",
            ),
        ]

    def __str__(self):
        return (
            f"{self.source_name}/{self.resource} "
            f"{self.external_id or '<no id>'}: "
            f"{self.reason_code} x{self.occurrence_count}"
        )
