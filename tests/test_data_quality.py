"""Data-quality and quarantine tests (Item 3).

Covers the RejectedRecord quarantine, the data-quality counters, the
accounting invariant / reconciliation, and the watermark rule that a
run must not advance the cursor past a batch whose rejections were
not durably persisted. Fixtures reuse the mocked-HTTP helpers from
``tests.test_connectors`` (FakeSession + record builders); the sync
exercises the real ``run_sync`` path, so every assertion is on
database contents, counts and statuses — not on whether code ran.
"""

import pytest

from connectors.config import ConnectorConfig
from connectors.http_client import RetryingHttpClient
from connectors.mapping import map_invoice, map_payment
from connectors.errors import MappingError
from connectors.models import (
    ConnectorSyncRun,
    ConnectorSyncState,
    RejectedRecord,
)
from connectors.mock_connector import MockConnector
from connectors.quarantine import (
    compute_fingerprint,
    quarantine_rejection,
    sanitize_payload,
)
from connectors.sync_service import reconcile_counts
from core.models import Invoice, Payment
from tests.test_connectors import FakeSession, invoice_record, payment_record


@pytest.fixture
def dataset():
    return {
        "invoices": [invoice_record(i) for i in range(3)],
        "payments": [payment_record(i) for i in range(2)],
    }


@pytest.fixture
def connector(dataset):
    session = FakeSession(dataset)
    config = ConnectorConfig(
        name="mock",
        base_url="http://mock.test",
        api_token="test-token",
        page_size=2,  # force multi-page fetches, as in test_connectors
    )
    client = RetryingHttpClient(session=session, sleep=lambda s: None)
    return MockConnector(config=config, client=client)


def _bad_payment(i, **overrides):
    record = payment_record(i)
    record.update(overrides)
    return record


def _bad_invoice(i, **overrides):
    record = invoice_record(i)
    record.update(overrides)
    return record


# -- 1. valid records --------------------------------------------------


@pytest.mark.django_db
def test_valid_records_ingest_and_reconcile(connector):
    run = connector.sync(full=True)
    assert run.status == "succeeded"
    assert run.records_fetched == 5
    assert run.records_accepted == 5
    assert run.records_created == 5
    assert run.records_updated == 0
    assert run.records_skipped == 0
    assert run.mapping_errors == 0
    assert run.quarantine_failures == 0
    assert run.reconciliation_status == ConnectorSyncRun.RECONCILIATION_PASSED
    assert RejectedRecord.objects.count() == 0
    assert Invoice.objects.count() == 3
    assert Payment.objects.count() == 2


# -- 2-4. mapping failures persisted with clear reasons ---------------


@pytest.mark.django_db
def test_required_field_failure_is_persisted(connector, dataset):
    bad = _bad_invoice(99)
    del bad["number"]  # required field
    dataset["invoices"].append(bad)
    run = connector.sync(full=True)
    assert run.status == "succeeded"
    assert run.mapping_errors == 1
    rejected = RejectedRecord.objects.get()
    assert rejected.resource == "invoices"
    assert rejected.external_id == "inv_00099"
    assert rejected.field == "number"
    assert rejected.reason_code == "missing_field"
    assert "missing" in rejected.reason.lower()
    assert rejected.payload["id"] == "inv_00099"
    assert "number" not in rejected.payload
    assert Invoice.objects.count() == 3  # the bad row never landed


@pytest.mark.django_db
def test_invalid_date_is_persisted_with_clear_reason(connector, dataset):
    bad = _bad_invoice(99, issued_on="31/01/2026")
    dataset["invoices"].append(bad)
    run = connector.sync(full=True)
    assert run.mapping_errors == 1
    rejected = RejectedRecord.objects.get()
    assert rejected.field == "issued_on"
    assert rejected.reason_code == "invalid_date"
    assert "not a date" in rejected.reason
    assert rejected.payload["issued_on"] == "31/01/2026"


@pytest.mark.django_db
def test_invalid_amount_is_persisted_with_clear_reason(connector, dataset):
    bad_text = _bad_payment(99, amount="not-a-number")
    bad_negative = _bad_payment(98, amount="-5.00")
    dataset["payments"].extend([bad_text, bad_negative])
    run = connector.sync(full=True)
    assert run.mapping_errors == 2
    by_id = {r.external_id: r for r in RejectedRecord.objects.all()}
    assert by_id["pay_00099"].reason_code == "invalid_amount"
    assert by_id["pay_00099"].field == "amount"
    assert by_id["pay_00098"].reason_code == "invalid_amount"
    assert by_id["pay_00098"].payload["amount"] == "-5.00"
    assert Payment.objects.count() == 2


def test_mapping_error_codes_are_stable():
    with pytest.raises(MappingError) as excinfo:
        map_invoice(_bad_invoice(0, issued_on="31/01/2026"))
    assert excinfo.value.code == "invalid_date"
    with pytest.raises(MappingError) as excinfo:
        map_payment(_bad_payment(0, amount="abc"))
    assert excinfo.value.code == "invalid_amount"
    raw = _bad_invoice(0)
    del raw["amount"]
    with pytest.raises(MappingError) as excinfo:
        map_invoice(raw)
    assert excinfo.value.code == "missing_field"
    with pytest.raises(MappingError) as excinfo:
        map_invoice("not a dict")
    assert excinfo.value.code == "invalid_record"


# -- 5. missing identifiers --------------------------------------------


def test_missing_identifier_mapping_error():
    """A record with no id fails mapping with record_id None."""
    raw = _bad_invoice(0)
    del raw["id"]
    with pytest.raises(MappingError) as excinfo:
        map_invoice(raw)
    assert excinfo.value.record_id is None
    assert excinfo.value.field == "id"
    assert excinfo.value.code == "missing_field"


@pytest.mark.django_db
def test_missing_identifier_quarantine_uses_payload_fingerprint():
    """Direct quarantine: no-id records dedup by canonical payload."""
    run = ConnectorSyncRun.objects.create(connector_name="mock")
    first = _bad_invoice(90, amount="not-a-number")
    del first["id"]
    first["number"] = "MOCK-00090"
    second = _bad_invoice(91, amount="also-bad")
    del second["id"]
    second["number"] = "MOCK-00091"
    error = MappingError(None, "id", "missing or empty", code="missing_field")
    record, created = quarantine_rejection("mock", "invoices", first, error, run)
    assert created is True
    assert record.external_id == ""
    record2, created2 = quarantine_rejection("mock", "invoices", second, error, run)
    assert created2 is True  # different payload -> different row
    assert record2.pk != record.pk
    assert RejectedRecord.objects.count() == 2
    # Same no-id payload again: one row, occurrence count 2.
    record3, created3 = quarantine_rejection("mock", "invoices", first, error, run)
    assert created3 is False
    assert record3.pk == record.pk
    assert record3.occurrence_count == 2
    assert RejectedRecord.objects.count() == 2


@pytest.mark.django_db
def test_missing_identifier_end_to_end_via_sync():
    """Two no-id records sync to two quarantine rows (payload identity).

    Uses a large page size so the whole set fits on one page: the
    mock session paginates by record id, and a record without an id
    cannot be a cursor. That is a fixture limitation, not a product
    one — the quarantine itself keys on the canonical payload.
    """
    first = _bad_invoice(90, amount="not-a-number")
    del first["id"]
    first["number"] = "MOCK-00090"
    second = _bad_invoice(91, amount="also-bad")
    del second["id"]
    second["number"] = "MOCK-00091"
    dataset = {"invoices": [first, second], "payments": []}
    session = FakeSession(dataset, page_size=10)
    config = ConnectorConfig(
        name="mock",
        base_url="http://mock.test",
        api_token="test-token",
        page_size=10,
    )
    client = RetryingHttpClient(session=session, sleep=lambda s: None)
    connector = MockConnector(config=config, client=client)
    run = connector.sync(full=True)
    assert run.status == "succeeded"
    assert run.mapping_errors == 2
    rejected = list(RejectedRecord.objects.all())
    assert len(rejected) == 2
    assert all(r.external_id == "" for r in rejected)
    assert len({r.fingerprint for r in rejected}) == 2
    # Re-sync the first record: no new row, occurrence count 2.
    session.dataset["invoices"] = [first]
    second_run = connector.sync(full=True)
    assert second_run.mapping_errors == 1
    assert RejectedRecord.objects.count() == 2
    row = RejectedRecord.objects.get(payload__number="MOCK-00090")
    assert row.occurrence_count == 2


# -- 6. original payload preserved --------------------------------------


@pytest.mark.django_db
def test_original_payload_preserved_exactly(connector, dataset):
    bad = _bad_payment(99, amount="not-a-number")
    bad["extra_field"] = "kept as-is"
    bad["nested"] = {"a": 1}
    dataset["payments"].append(bad)
    connector.sync(full=True)
    rejected = RejectedRecord.objects.get()
    assert rejected.payload == bad
    assert rejected.payload["extra_field"] == "kept as-is"
    assert rejected.payload["nested"] == {"a": 1}


def test_payload_sanitisation_drops_secrets():
    payload = {
        "id": "x",
        "amount": "1.00",
        "api_token": "should-not-be-stored",
        "Authorization": "Bearer should-not-be-stored",
        "password": "should-not-be-stored",
        "author": "kept",  # contains "auth" but is not a secret key
    }
    clean = sanitize_payload(payload)
    assert "api_token" not in clean
    assert "Authorization" not in clean
    assert "password" not in clean
    assert clean["author"] == "kept"
    assert clean["amount"] == "1.00"


@pytest.mark.django_db
def test_secret_keys_never_land_in_quarantine(connector, dataset):
    bad = _bad_payment(99, amount="not-a-number")
    bad["api_token"] = "tok-secret"
    dataset["payments"].append(bad)
    connector.sync(full=True)
    rejected = RejectedRecord.objects.get()
    assert "api_token" not in rejected.payload


# -- 7-8. idempotency, occurrence counts, timestamps --------------------


@pytest.mark.django_db
def test_repeated_bad_record_does_not_duplicate(connector, dataset):
    bad = _bad_payment(99, amount="not-a-number")
    dataset["payments"].append(bad)
    first = connector.sync(full=True)
    assert first.mapping_errors == 1
    assert RejectedRecord.objects.count() == 1
    row = RejectedRecord.objects.get()
    first_seen = row.first_seen
    assert row.occurrence_count == 1
    assert row.payload["amount"] == "not-a-number"

    second = connector.sync(full=True)
    assert second.mapping_errors == 1
    assert RejectedRecord.objects.count() == 1  # still one row
    row.refresh_from_db()
    assert row.occurrence_count == 2
    assert row.first_seen == first_seen  # original first-seen preserved
    assert row.last_seen >= first_seen
    assert row.payload["amount"] == "not-a-number"  # payload preserved
    assert row.sync_run_id == second.pk  # latest run associated


def test_fingerprint_is_deterministic():
    payload = invoice_record(0, amount="not-a-number")
    a = compute_fingerprint(
        "mock", "invoices", "inv_00000", payload, "amount", "invalid_amount"
    )
    b = compute_fingerprint(
        "mock", "invoices", "inv_00000", payload, "amount", "invalid_amount"
    )
    assert a == b
    assert len(a) == 64
    # A different reason or a different payload changes the key.
    c = compute_fingerprint(
        "mock", "invoices", "inv_00000", payload, "amount", "missing_field"
    )
    assert c != a
    other = dict(payload, amount="also-bad")
    d = compute_fingerprint(
        "mock", "invoices", "inv_00000", other, "amount", "invalid_amount"
    )
    assert d != a


@pytest.mark.django_db
def test_quarantine_upsert_is_atomic_and_replay_safe(connector, dataset):
    """Direct upsert: repeat calls increment, never duplicate."""
    run = connector.sync(full=True)
    error = MappingError("pay_00099", "amount", "Invalid amount", code="invalid_amount")
    raw = _bad_payment(99, amount="not-a-number")
    record, created = quarantine_rejection("mock", "payments", raw, error, run)
    assert created is True
    assert record.occurrence_count == 1
    first_seen = record.first_seen
    record2, created2 = quarantine_rejection("mock", "payments", raw, error, run)
    assert created2 is False
    assert record2.pk == record.pk
    assert record2.occurrence_count == 2
    assert record2.first_seen == first_seen
    assert RejectedRecord.objects.count() == 1


# -- 9. multiple rejection reasons --------------------------------------


@pytest.mark.django_db
def test_multiple_rejection_reasons(connector, dataset):
    dataset["invoices"].append(_bad_invoice(90, issued_on="31/01/2026"))
    missing = _bad_invoice(91)
    del missing["number"]
    dataset["invoices"].append(missing)
    dataset["payments"].append(_bad_payment(90, amount="bad"))
    no_customer = _bad_payment(91)
    no_customer["customer_name"] = ""
    no_customer["customer_email"] = ""
    dataset["payments"].append(no_customer)
    run = connector.sync(full=True)
    assert run.mapping_errors == 4
    assert RejectedRecord.objects.count() == 4
    codes = sorted(RejectedRecord.objects.values_list("reason_code", flat=True))
    assert codes == [
        "invalid_amount",
        "invalid_date",
        "missing_customer",
        "missing_field",
    ]
    summary = run.details["rejection_summary"]
    assert summary["total"] == 4
    assert summary["by_reason_code"] == {
        "invalid_date": 1,
        "missing_field": 1,
        "invalid_amount": 1,
        "missing_customer": 1,
    }
    assert summary["by_resource"] == {"invoices": 2, "payments": 2}


# -- 10. more than 50 rejections ----------------------------------------


@pytest.mark.django_db
def test_more_than_fifty_rejections_all_retained(connector, dataset):
    dataset["payments"] = [
        _bad_payment(i, amount="not-a-number") for i in range(60)
    ]
    run = connector.sync(full=True)
    assert run.mapping_errors == 60
    assert RejectedRecord.objects.count() == 60
    assert run.records_created == 3  # the 3 good invoices still land
    # No capped sample list in the run details any more.
    assert "mapping_errors" not in run.details
    summary = run.details["rejection_summary"]
    assert summary["total"] == 60
    assert summary["by_reason_code"] == {"invalid_amount": 60}


# -- 11-12. counters and reconciliation ---------------------------------


@pytest.mark.django_db
def test_data_quality_counters_are_correct(connector, dataset):
    dataset["payments"].append(_bad_payment(90, amount="bad"))
    dataset["payments"].append(_bad_payment(91, amount="also-bad"))
    run = connector.sync(full=True)
    # 3 invoices + 4 payments fetched; 2 payments rejected.
    assert run.records_fetched == 7
    assert run.records_accepted == 5
    assert run.mapping_errors == 2
    assert run.records_created == 5
    assert run.records_updated == 0
    assert run.records_skipped == 0
    assert run.quarantine_failures == 0
    # The invariant, asserted from the stored counters.
    assert run.records_fetched == run.records_accepted + run.mapping_errors
    assert (
        run.records_accepted
        == run.records_created + run.records_updated + run.records_skipped
    )
    assert run.reconciliation_status == ConnectorSyncRun.RECONCILIATION_PASSED
    assert run.details["reconciliation"]["status"] == "passed"
    assert run.details["reconciliation"]["discrepancies"] == []


def test_reconcile_counts_passes_for_valid_accounting():
    status, discrepancies = reconcile_counts(7, 5, 5, 0, 0, 2)
    assert status == ConnectorSyncRun.RECONCILIATION_PASSED
    assert discrepancies == []


def test_reconcile_counts_detects_deliberate_mismatch():
    # Fetched does not equal accepted + rejected.
    status, discrepancies = reconcile_counts(7, 4, 4, 0, 0, 2)
    assert status == ConnectorSyncRun.RECONCILIATION_FAILED
    assert any("fetched (7)" in d for d in discrepancies)
    # Accepted does not equal created + updated + skipped.
    status, discrepancies = reconcile_counts(7, 5, 3, 0, 0, 2)
    assert status == ConnectorSyncRun.RECONCILIATION_FAILED
    assert any("accepted (5)" in d for d in discrepancies)
    # Both equations broken at once: two discrepancies reported.
    status, discrepancies = reconcile_counts(9, 5, 3, 0, 0, 2)
    assert status == ConnectorSyncRun.RECONCILIATION_FAILED
    assert len(discrepancies) == 2


# -- 14. watermark does not advance past unpersisted failures -----------


@pytest.mark.django_db
def test_watermark_does_not_advance_when_quarantine_fails(
    connector, dataset, monkeypatch
):
    dataset["payments"].append(_bad_payment(99, amount="not-a-number"))

    def _boom(*args, **kwargs):
        raise RuntimeError("quarantine store unavailable")

    monkeypatch.setattr(
        "connectors.sync_service.quarantine_rejection", _boom
    )
    run = connector.sync(full=True)
    # The run is failed, the rejection was counted but NOT persisted.
    assert run.status == ConnectorSyncRun.STATUS_FAILED
    assert run.mapping_errors == 1
    assert run.quarantine_failures == 1
    assert RejectedRecord.objects.count() == 0
    assert "Quarantine persistence failed" in run.error
    # The good records still landed, but the cursor did not move.
    assert Invoice.objects.count() == 3
    assert Payment.objects.count() == 2
    state = ConnectorSyncState.objects.get(connector_name="mock")
    assert state.last_synced_at is None
    # The next run retries from the old cursor and succeeds. Restore
    # the real quarantine function first (the patch is still active).
    monkeypatch.undo()
    run2 = connector.sync(full=True)
    assert run2.status == "succeeded"
    assert run2.mapping_errors == 1
    assert RejectedRecord.objects.count() == 1
    state.refresh_from_db()
    assert state.last_synced_at is not None


# -- 15. existing idempotency -------------------------------------------


@pytest.mark.django_db
def test_sync_idempotency_unchanged_with_quarantine(connector, dataset):
    dataset["payments"].append(_bad_payment(99, amount="not-a-number"))
    first = connector.sync(full=True)
    assert first.status == "succeeded"
    assert (first.records_created, first.records_fetched) == (5, 6)
    assert Invoice.objects.count() == 3
    assert Payment.objects.count() == 2

    second = connector.sync(full=True)
    assert second.status == "succeeded"
    assert second.records_created == 0
    assert second.records_skipped == 5
    assert second.mapping_errors == 1
    assert Invoice.objects.count() == 3
    assert Payment.objects.count() == 2
    # The bad record is still one quarantine row, now seen twice.
    assert RejectedRecord.objects.count() == 1
    assert RejectedRecord.objects.get().occurrence_count == 2


# -- 16. concurrency: refused run writes nothing ------------------------


@pytest.mark.django_db
def test_refused_run_writes_no_quarantine_rows(connector, dataset):
    dataset["payments"].append(_bad_payment(99, amount="not-a-number"))
    ConnectorSyncRun.objects.create(
        connector_name="mock",
        active_key="mock",
        status=ConnectorSyncRun.STATUS_RUNNING,
    )
    run = connector.sync(full=True)
    assert run.status == ConnectorSyncRun.STATUS_ALREADY_RUNNING
    assert Invoice.objects.count() == 0
    assert Payment.objects.count() == 0
    assert RejectedRecord.objects.count() == 0
    assert run.reconciliation_status == (
        ConnectorSyncRun.RECONCILIATION_NOT_RECONCILED
    )
