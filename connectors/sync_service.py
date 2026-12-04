"""Sync orchestration: leasing, customer resolution, upserts, cursor.

This is the only module that writes ReconDesk rows for a sync. The
connector itself only fetches and maps; this service decides what
lands in the database, so the concurrency and idempotency rules are
in one place and every connector inherits them.

Customer resolution (approved default): match by email first, then
by name; otherwise create the customer from the external name/email
and count the creation in the run details. No customer is ever
created silently without that count.
"""

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from core.models import Customer, Invoice, Payment, PaymentAllocation

from .errors import MappingError
from .models import ConnectorSyncRun, ConnectorSyncState
from .quarantine import quarantine_rejection

BATCH_SIZE = 500

_MODEL = {"invoices": Invoice, "payments": Payment}
_UPDATE_FIELDS = {
    "invoices": ["customer", "number", "issued_on", "due_on", "amount"],
    "payments": ["customer", "reference", "invoice_hint", "paid_on", "amount"],
}


# -- leasing ----------------------------------------------------------


def acquire_run(connector_name):
    """Try to start a run. Returns ``(run, is_winner)``.

    The winner holds the lease (``active_key=connector_name`` on its
    run row). A loser gets an ``already_running`` run row and writes
    nothing. The lease is a unique database constraint, so this holds
    across processes — not just threads in one process.
    """
    try:
        with transaction.atomic():
            ConnectorSyncState.objects.select_for_update().get_or_create(
                connector_name=connector_name
            )
            run = ConnectorSyncRun.objects.create(
                connector_name=connector_name,
                active_key=connector_name,
                status=ConnectorSyncRun.STATUS_RUNNING,
            )
        return run, True
    except IntegrityError:
        run = ConnectorSyncRun.objects.create(
            connector_name=connector_name,
            status=ConnectorSyncRun.STATUS_ALREADY_RUNNING,
            finished_at=timezone.now(),
            details={"reason": "another sync run is already active"},
        )
        return run, False


def finish_run(run, status, error="", details=None):
    run.status = status
    run.finished_at = timezone.now()
    run.active_key = None
    run.error = error or ""
    if details:
        merged = dict(run.details or {})
        merged.update(details)
        run.details = merged
    run.save(
        update_fields=[
            "status",
            "finished_at",
            "active_key",
            "error",
            "details",
            "records_fetched",
            "records_accepted",
            "records_created",
            "records_updated",
            "records_skipped",
            "mapping_errors",
            "quarantine_failures",
            "reconciliation_status",
        ]
    )
    return run


def reconcile_counts(fetched, accepted, created, updated, skipped, rejected):
    """Check the run accounting invariant.

    The invariant (see ``docs/DATA_QUALITY.md``) is::

        fetched == accepted + rejected
        accepted == created + updated + skipped

    Every fetched record is either accepted (passed mapping) or
    rejected (failed mapping), and every accepted record has exactly
    one upsert outcome. Returns ``(status, discrepancies)`` where
    ``status`` is ``"passed"`` or ``"failed"`` and ``discrepancies``
    is a list of human-readable descriptions of each violated
    equation (empty when the run reconciles).
    """
    discrepancies = []
    if fetched != accepted + rejected:
        discrepancies.append(
            f"fetched ({fetched}) != accepted ({accepted}) "
            f"+ rejected ({rejected})"
        )
    if accepted != created + updated + skipped:
        discrepancies.append(
            f"accepted ({accepted}) != created ({created}) "
            f"+ updated ({updated}) + skipped ({skipped})"
        )
    status = (
        ConnectorSyncRun.RECONCILIATION_PASSED
        if not discrepancies
        else ConnectorSyncRun.RECONCILIATION_FAILED
    )
    return status, discrepancies


def clear_stale_lease(connector_name, force=False, max_age_minutes=60):
    """Clear a lease left behind by a crashed run.

    ``force=True`` clears any live run (operator action, e.g. the
    ``--force`` flag). Otherwise only runs older than
    ``max_age_minutes`` are cleared. Returns the number cleared.
    """
    live = ConnectorSyncRun.objects.filter(
        connector_name=connector_name,
        status=ConnectorSyncRun.STATUS_RUNNING,
    )
    if not force:
        cutoff = timezone.now() - timedelta(minutes=max_age_minutes)
        live = live.filter(started_at__lt=cutoff)
    count = 0
    for run in live:
        finish_run(
            run,
            ConnectorSyncRun.STATUS_FAILED,
            error="Lease cleared: previous run did not finish",
        )
        count += 1
    return count


# -- customers --------------------------------------------------------


def resolve_customer(name, email):
    """Match by email, then name, else create. Returns (customer, created)."""
    if email:
        existing = Customer.objects.filter(email__iexact=email).first()
        if existing:
            return existing, False
    if name:
        existing = Customer.objects.filter(name__iexact=name).first()
        if existing:
            return existing, False
    customer = Customer.objects.create(name=name or email, email=email or "")
    return customer, True


def _fetch_customer_maps(emails, names):
    """Fetch saved customers keyed by lower-cased email and name."""
    by_email = {
        c.email.lower(): c
        for c in Customer.objects.filter(email__in=emails)
        if c.email
    }
    by_name = {
        c.name.lower(): c for c in Customer.objects.filter(name__in=names)
    }
    return by_email, by_name


def _lookup_customer(by_email, by_name, name, email):
    """Email first, then name — the same rule as resolve_customer."""
    customer = by_email.get(email.lower()) if email else None
    if customer is None and name:
        customer = by_name.get(name.lower())
    return customer


def _resolve_customers_batch(mapped_records):
    """Resolve every customer for a batch in a constant few queries.

    One lookup by email, one by name, one ``bulk_create`` for the
    missing ones — instead of one or two queries per record. This was
    the largest remaining query cost in the bulk path (see the
    benchmark in scripts/benchmark_sync.py). Matching is the same
    rule as :func:`resolve_customer`: email first, then name.
    Returns ``(customers, created_count)`` aligned with the input.

    MySQL safety: MySQL does not return primary keys from
    ``bulk_create``, so the objects it returns still have
    ``pk=None`` (SQLite fills them in, which hid this bug until
    MySQL CI failed). Those objects must never be used as the
    ``customer`` of an Invoice/Payment row — Django raises
    ``ValueError: bulk_create() prohibited ... unsaved related
    object 'customer'``. So after ``bulk_create`` this re-queries
    the saved rows by email (and by name for email-less rows) and
    rebuilds the resolved list from the re-fetched, saved objects.
    No primary key is ever trusted from a ``bulk_create`` return
    value, and no ``ignore_conflicts`` result is used for PKs
    either (there is no ``ignore_conflicts`` call in this repo).
    """
    pairs = [
        (m["customer_name"], m["customer_email"]) for m in mapped_records
    ]
    emails = [email for _, email in pairs if email]
    names = [name for name, _ in pairs if name]
    by_email, by_name = _fetch_customer_maps(emails, names)
    to_create = {}
    for name, email in pairs:
        if _lookup_customer(by_email, by_name, name, email) is None:
            key = (name or "", email or "")
            if key not in to_create:
                to_create[key] = Customer(name=name or email, email=email or "")
    created = list(to_create.values())
    if created:
        Customer.objects.bulk_create(created)
        # Re-fetch the saved rows; see the MySQL note above. The
        # objects in ``created`` cannot be trusted for PKs.
        by_email, by_name = _fetch_customer_maps(emails, names)
    resolved = []
    for name, email in pairs:
        customer = _lookup_customer(by_email, by_name, name, email)
        if customer is None:
            # Defensive fallback (e.g. a case-folding mismatch in the
            # re-fetch): single-row create returns a saved object.
            customer, _ = resolve_customer(name, email)
        resolved.append(customer)
    return resolved, len(created)


# -- upserts ----------------------------------------------------------


def _fields_differ(obj, values):
    """True if any resolved field value differs from the stored row.

    ``values`` is the already-resolved dict (customer is a Customer
    instance, not the external name/email), so the comparison is
    apples-to-apples with the model fields.
    """
    for field, value in values.items():
        if field == "customer":
            if obj.customer_id != value.pk:
                return True
        elif getattr(obj, field) != value:
            return True
    return False


def _is_protected(resource, obj, allocated_payment_ids=frozenset()):
    """True if the row must not be changed by a sync.

    Finalized invoices and allocated payments are immutable in
    ReconDesk (``core.models`` enforces this in ``save()``); a sync
    that tried to change them would be a data-integrity bug, so the
    record is skipped and logged instead. Allocated ids are passed
    in as a pre-fetched set (one query per batch), not queried per row.
    """
    if resource == "invoices":
        return obj.finalized
    return obj.pk in allocated_payment_ids


def persist_batch(resource, mapped_records, *, source, use_bulk=True):
    """Upsert one page of mapped records. Returns a counts dict.

    Partition first (create / update / skip), then write in bulk.
    Skips are: unchanged rows, protected rows (finalized/allocated)
    whose external values differ, and invoice-number collisions with
    a different external id. Nothing here raises for a single bad
    row — the caller already filtered mapping errors.
    """
    model = _MODEL[resource]
    fields = _UPDATE_FIELDS[resource]
    counts = {"created": 0, "updated": 0, "skipped": 0}
    skipped_reasons = []

    external_ids = [m["external_id"] for m in mapped_records]
    existing = {
        obj.external_id: obj
        for obj in model.objects.filter(source=source, external_id__in=external_ids)
    }
    by_number = {}
    if resource == "invoices":
        numbers = [m["number"] for m in mapped_records]
        by_number = {
            obj.number: obj
            for obj in Invoice.objects.filter(number__in=numbers)
        }
    allocated_payment_ids = frozenset()
    if resource == "payments" and existing:
        allocated_payment_ids = frozenset(
            PaymentAllocation.objects.filter(
                payment_id__in=[obj.pk for obj in existing.values()]
            ).values_list("payment_id", flat=True)
        )
    customers, customers_created = _resolve_customers_batch(mapped_records)
    counts["customers_created"] = customers_created

    creates, updates = [], []
    for mapped, customer in zip(mapped_records, customers):
        obj = existing.get(mapped["external_id"])
        values = {f: mapped[f] for f in fields if f != "customer"}
        values["customer"] = customer
        if obj is None:
            if resource == "invoices":
                clash = by_number.get(mapped["number"])
                if clash is not None:
                    counts["skipped"] += 1
                    skipped_reasons.append(
                        f"{mapped['external_id']}: number "
                        f"{mapped['number']} belongs to another invoice"
                    )
                    continue
            creates.append(model(source=source, external_id=mapped["external_id"], **values))
            continue
        if resource == "invoices":
            clash = by_number.get(mapped["number"])
            if clash is not None and clash.pk != obj.pk:
                counts["skipped"] += 1
                skipped_reasons.append(
                    f"{mapped['external_id']}: number "
                    f"{mapped['number']} belongs to another invoice"
                )
                continue
        if _is_protected(resource, obj, allocated_payment_ids):
            if _fields_differ(obj, values):
                counts["skipped"] += 1
                skipped_reasons.append(
                    f"{mapped['external_id']}: protected row "
                    "(finalized invoice / allocated payment) differs; not changed"
                )
            else:
                counts["skipped"] += 1
            continue
        if _fields_differ(obj, values):
            for field, value in values.items():
                setattr(obj, field, value)
            updates.append(obj)
        else:
            counts["skipped"] += 1

    if creates:
        if use_bulk:
            # MySQL safety: the PKs on the objects returned by this
            # bulk_create are not used anywhere afterwards — only
            # len(creates) is counted — so MySQL not returning them
            # is harmless here. (The customer bulk_create above is
            # the only one whose objects are reused, and it is
            # re-fetched; see _resolve_customers_batch.)
            try:
                model.objects.bulk_create(creates, batch_size=BATCH_SIZE)
            except IntegrityError:
                # Defensive fallback (e.g. a concurrent writer outside
                # the lease): fall back to per-row upserts for this batch.
                for obj in creates:
                    model.objects.update_or_create(
                        source=source,
                        external_id=obj.external_id,
                        defaults={f: getattr(obj, f) for f in fields}
                        | {"customer": obj.customer},
                    )
        else:
            for obj in creates:
                obj.save()
        counts["created"] += len(creates)
    if updates:
        if use_bulk:
            model.objects.bulk_update(updates, fields, batch_size=BATCH_SIZE)
        else:
            for obj in updates:
                obj.save()
        counts["updated"] += len(updates)
    counts["skipped_reasons"] = skipped_reasons
    return counts


# -- orchestration ----------------------------------------------------


def run_sync(connector, full=False, use_bulk=True):
    """Drive one connector to exhaustion and return its SyncRun.

    Every record that fails mapping is persisted to the
    :class:`RejectedRecord` quarantine (see
    ``connectors.quarantine``) — there is no cap on how many
    rejections are retained. The run's ``details`` holds only an
    aggregated rejection summary (counts by reason code and by
    resource), never the raw payloads and never a capped sample list.

    If a rejection cannot be durably persisted to the quarantine,
    the record is NOT reported as safely processed: the run is
    marked failed and the incremental watermark is not advanced, so
    the next run re-fetches from the previous cursor and the failed
    record is retried. The watermark only ever advances from
    successfully-mapped records.
    """
    run, is_winner = acquire_run(connector.name)
    if not is_winner:
        return run
    rejection_summary = {"total": 0, "by_reason_code": {}, "by_resource": {}}
    quarantine_errors = []
    quarantine_failed = False
    customers_created = 0
    max_updated_at = None
    max_external_id = ""
    try:
        connector.authenticate()
        state = ConnectorSyncState.objects.filter(
            connector_name=connector.name
        ).first()
        updated_since = None
        if not full and state is not None:
            updated_since = state.last_synced_at
        for resource in connector.resources:
            cursor = None
            while True:
                page = connector.fetch_page(
                    resource, cursor=cursor, updated_since=updated_since
                )
                records = connector.extract(page)
                run.records_fetched += len(records)
                mapped_records = []
                for raw in records:
                    try:
                        mapped = connector.map_to_internal(resource, raw)
                    except MappingError as exc:
                        run.mapping_errors += 1
                        rejection_summary["total"] += 1
                        by_code = rejection_summary["by_reason_code"]
                        by_code[exc.code] = by_code.get(exc.code, 0) + 1
                        by_resource = rejection_summary["by_resource"]
                        by_resource[resource] = by_resource.get(resource, 0) + 1
                        try:
                            quarantine_rejection(
                                connector.name, resource, raw, exc, run
                            )
                        except Exception as qexc:  # noqa: BLE001 - counted, not lost
                            # Not durably persisted: count it and flag
                            # the run. The watermark must not advance
                            # past this batch (handled below).
                            run.quarantine_failures += 1
                            quarantine_failed = True
                            quarantine_errors.append(
                                f"{type(qexc).__name__}: {qexc}"
                            )
                        continue
                    run.records_accepted += 1
                    mapped_records.append(mapped)
                    updated_at = mapped.get("updated_at")
                    if updated_at is not None and (
                        max_updated_at is None
                        or (updated_at, mapped["external_id"])
                        > (max_updated_at, max_external_id)
                    ):
                        max_updated_at = updated_at
                        max_external_id = mapped["external_id"]
                if mapped_records:
                    counts = persist_batch(
                        resource,
                        mapped_records,
                        source=connector.name,
                        use_bulk=use_bulk,
                    )
                    run.records_created += counts["created"]
                    run.records_updated += counts["updated"]
                    run.records_skipped += counts["skipped"]
                    customers_created += counts.get("customers_created", 0)
                    if counts.get("skipped_reasons"):
                        details = dict(run.details or {})
                        reasons = details.setdefault("skipped_reasons", [])
                        reasons.extend(counts["skipped_reasons"][:20])
                        run.details = details
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
        reconciliation_status, discrepancies = reconcile_counts(
            run.records_fetched,
            run.records_accepted,
            run.records_created,
            run.records_updated,
            run.records_skipped,
            run.mapping_errors,
        )
        run.reconciliation_status = reconciliation_status
        reconciliation = {
            "status": reconciliation_status,
            "discrepancies": discrepancies,
        }
        if (
            quarantine_failed
            or reconciliation_status
            == ConnectorSyncRun.RECONCILIATION_FAILED
        ):
            # A rejection was not durably persisted, or the run's own
            # counters do not reconcile: do not advance the watermark,
            # so the next incremental run re-fetches from the previous
            # cursor and the affected records are retried.
            errors = []
            if quarantine_failed:
                errors.append(
                    "Quarantine persistence failed for "
                    f"{run.quarantine_failures} rejected record(s); "
                    "watermark not advanced. First failure: "
                    f"{quarantine_errors[0] if quarantine_errors else 'unknown'}"
                )
            if (
                reconciliation_status
                == ConnectorSyncRun.RECONCILIATION_FAILED
            ):
                errors.append(
                    "Reconciliation failed: "
                    + "; ".join(discrepancies)
                    + "; watermark not advanced"
                )
            finish_run(
                run,
                ConnectorSyncRun.STATUS_FAILED,
                error="; ".join(errors),
                details={
                    "rejection_summary": rejection_summary,
                    "reconciliation": reconciliation,
                    "quarantine_errors": quarantine_errors[:10],
                    "customers_created": customers_created,
                    "full": full,
                    "use_bulk": use_bulk,
                },
            )
            return run
        if max_updated_at is not None:
            with transaction.atomic():
                state = (
                    ConnectorSyncState.objects.select_for_update()
                    .filter(connector_name=connector.name)
                    .first()
                )
                if state is None:
                    ConnectorSyncState.objects.create(
                        connector_name=connector.name,
                        last_synced_at=max_updated_at,
                        last_external_id=max_external_id,
                    )
                elif (
                    state.last_synced_at is None
                    or max_updated_at > state.last_synced_at
                ):
                    state.last_synced_at = max_updated_at
                    state.last_external_id = max_external_id
                    state.save(update_fields=["last_synced_at", "last_external_id"])
        finish_run(
            run,
            ConnectorSyncRun.STATUS_SUCCEEDED,
            details={
                "rejection_summary": rejection_summary,
                "reconciliation": reconciliation,
                "customers_created": customers_created,
                "full": full,
                "use_bulk": use_bulk,
            },
        )
    except Exception as exc:  # noqa: BLE001 - run must be marked failed
        reconciliation_status, discrepancies = reconcile_counts(
            run.records_fetched,
            run.records_accepted,
            run.records_created,
            run.records_updated,
            run.records_skipped,
            run.mapping_errors,
        )
        run.reconciliation_status = reconciliation_status
        finish_run(
            run,
            ConnectorSyncRun.STATUS_FAILED,
            error=f"{type(exc).__name__}: {exc}",
            details={
                "rejection_summary": rejection_summary,
                "reconciliation": {
                    "status": reconciliation_status,
                    "discrepancies": discrepancies,
                },
                "quarantine_errors": quarantine_errors[:10],
                "customers_created": customers_created,
                "full": full,
                "use_bulk": use_bulk,
            },
        )
        raise
    return run
