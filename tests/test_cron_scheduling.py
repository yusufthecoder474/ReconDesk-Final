"""Cron-ready scheduling tests for ``sync_connector`` (Item 4).

Exit-code contract under test (see the command docstring and
``docs/CRON_SCHEDULING.md``):

- 0: success (run ``succeeded`` and reconciliation passed), or a
  safe skip when another sync already holds the lease.
- 1: failure (sync failed, quarantine failure, reconciliation
  failure, invalid configuration, unexpected exception).

How the exit code is tested
----------------------------
Django's ``BaseCommand.run_from_argv`` is the exact code path that
sets the process exit code: it catches ``CommandError`` and calls
``sys.exit(e.returncode)`` (1 by default), and a normal return
means exit code 0. The tests below run the command through
``call_command`` and map a raised ``CommandError`` to exit code 1
and a normal return to exit code 0 — the same mapping
``run_from_argv`` applies. ``test_exit_code_mapping_via_run_from_argv``
proves that mapping directly through ``run_from_argv`` (SQLite
only, because ``run_from_argv`` closes all DB connections on exit,
which breaks the MySQL test transaction). A real subprocess smoke
test is covered by the manual run-book check
(``docs/CRON_SCHEDULING.md`` §5).
"""

import os

import pytest

from connectors.management.commands.sync_connector import Command
from connectors.models import (
    ConnectorSyncRun,
    ConnectorSyncState,
    RejectedRecord,
)
from connectors.sync_service import acquire_run
from core.models import Invoice, Payment
from tests.mock_server_helper import MockServer


def run_sync_command(connector="mock", **options):
    """Run ``sync_connector`` and return its process exit code.

    Uses ``call_command``, which raises ``CommandError`` for failures
    and returns normally for success. Django's ``run_from_argv`` (the
    real ``manage.py`` entry point) converts a ``CommandError`` to
    ``sys.exit(1)`` and a normal return to exit code 0, so this maps
    exactly onto the process exit code. ``call_command`` is used
    instead of ``run_from_argv`` because the latter closes all DB
    connections on exit, which breaks the MySQL test transaction
    (``MySQL server has gone away``); see
    ``test_exit_code_mapping_via_run_from_argv`` for the direct
    ``run_from_argv`` proof on SQLite.
    """
    from django.core.management import CommandError, call_command

    try:
        call_command("sync_connector", connector, **options)
    except CommandError:
        return 1
    return 0


def _small_dataset():
    """3 invoices (1 bad) + 3 payments (1 bad).

    Expected full-sync counters: fetched=6, accepted=4, rejected=2,
    created=4, updated=0, skipped=0, quarantine_failures=0,
    reconciliation=passed.
    """
    invoices = [
        {
            "id": "inv_00000",
            "number": "MOCK-00000",
            "customer_name": "Acme",
            "customer_email": "acme@example.test",
            "amount": "100.00",
            "currency": "INR",
            "issued_on": "2026-01-01",
            "due_on": "2026-01-31",
            "status": "open",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
        {
            "id": "inv_00001",
            "number": "MOCK-00001",
            "customer_name": "Acme",
            "customer_email": "acme@example.test",
            "amount": "200.00",
            "currency": "INR",
            "issued_on": "2026-01-02",
            "due_on": "2026-02-01",
            "status": "open",
            "updated_at": "2026-01-01T00:01:00+00:00",
        },
        {
            # Bad: amount is not a number -> invalid_amount.
            "id": "inv_00002",
            "number": "MOCK-00002",
            "customer_name": "Acme",
            "customer_email": "acme@example.test",
            "amount": "not-a-number",
            "currency": "INR",
            "issued_on": "2026-01-03",
            "due_on": "2026-02-02",
            "status": "open",
            "updated_at": "2026-01-01T00:02:00+00:00",
        },
    ]
    payments = [
        {
            "id": "pay_00000",
            "reference": "PAY-00000",
            "invoice_number": "MOCK-00000",
            "customer_name": "Acme",
            "customer_email": "acme@example.test",
            "amount": "50.00",
            "currency": "INR",
            "paid_on": "2026-01-02",
            "status": "received",
            "updated_at": "2026-01-01T00:03:00+00:00",
        },
        {
            "id": "pay_00001",
            "reference": "PAY-00001",
            "invoice_number": "MOCK-00001",
            "customer_name": "Acme",
            "customer_email": "acme@example.test",
            "amount": "60.00",
            "currency": "INR",
            "paid_on": "2026-01-03",
            "status": "received",
            "updated_at": "2026-01-01T00:04:00+00:00",
        },
        {
            # Bad: amount is not a number -> invalid_amount.
            "id": "pay_00002",
            "reference": "PAY-00002",
            "invoice_number": "MOCK-00001",
            "customer_name": "Acme",
            "customer_email": "acme@example.test",
            "amount": "bad",
            "currency": "INR",
            "paid_on": "2026-01-04",
            "status": "received",
            "updated_at": "2026-01-01T00:05:00+00:00",
        },
    ]
    return {"invoices": invoices, "payments": payments}


def _point_env_at(server):
    os.environ["MOCK_CONNECTOR_BASE_URL"] = server.base_url
    os.environ["MOCK_CONNECTOR_API_TOKEN"] = "mock-test-token"


@pytest.mark.django_db
def test_full_sync_exits_zero():
    with MockServer() as server:
        _point_env_at(server)
        code = run_sync_command(full=True)
    assert code == 0
    assert Invoice.objects.count() == 100
    assert Payment.objects.count() == 100
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.status == ConnectorSyncRun.STATUS_SUCCEEDED
    assert run.reconciliation_status == ConnectorSyncRun.RECONCILIATION_PASSED


@pytest.mark.django_db
def test_exit_code_mapping_via_run_from_argv():
    """Prove the CommandError -> exit 1 mapping through run_from_argv.

    SQLite only: run_from_argv closes all DB connections on exit,
    which breaks the MySQL test transaction ("MySQL server has gone
    away"). On SQLite the connection reopens transparently.
    """
    from django.db import connection

    if connection.vendor == "mysql":
        pytest.skip("run_from_argv closes the MySQL test connection")
    with MockServer() as server:
        _point_env_at(server)
        cmd = Command()
        # Success: normal return -> exit 0.
        try:
            cmd.run_from_argv(
                ["manage.py", "sync_connector", "mock", "--full"]
            )
            code = 0
        except SystemExit as exc:
            code = exc.code
        assert code == 0
        # Failure: an invalid config raises CommandError in handle(),
        # which run_from_argv converts to SystemExit(1).
        os.environ["MOCK_CONNECTOR_BASE_URL"] = ""
        os.environ["MOCK_CONNECTOR_API_TOKEN"] = ""
        with pytest.raises(SystemExit) as excinfo:
            cmd.run_from_argv(
                ["manage.py", "sync_connector", "mock", "--full"]
            )
        assert excinfo.value.code == 1


@pytest.mark.django_db
def test_incremental_sync_exits_zero():
    with MockServer() as server:
        _point_env_at(server)
        assert run_sync_command(full=True) == 0
        # Nothing changed since the first run: incremental fetches 0.
        code = run_sync_command()
    assert code == 0
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.status == ConnectorSyncRun.STATUS_SUCCEEDED
    assert run.records_fetched == 0


@pytest.mark.django_db
def test_config_failure_exits_nonzero(monkeypatch):
    # No base URL and no token: validate() fails in authenticate().
    monkeypatch.setenv("MOCK_CONNECTOR_BASE_URL", "")
    monkeypatch.setenv("MOCK_CONNECTOR_API_TOKEN", "")
    code = run_sync_command(full=True)
    assert code == 1
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.status == ConnectorSyncRun.STATUS_FAILED
    assert "not configured" in run.error or "API token" in run.error


@pytest.mark.django_db
def test_sync_service_failure_exits_nonzero(monkeypatch):
    from connectors.errors import ConnectorError

    def _boom(*args, **kwargs):
        raise ConnectorError("upstream unavailable")

    # BaseConnector.sync lazily imports run_sync at call time, so
    # patching the module attribute is picked up.
    monkeypatch.setattr("connectors.sync_service.run_sync", _boom)
    code = run_sync_command(full=True)
    assert code == 1


@pytest.mark.django_db
def test_unexpected_exception_does_not_return_success(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr("connectors.sync_service.run_sync", _boom)
    code = run_sync_command(full=True)
    assert code == 1


@pytest.mark.django_db
def test_already_running_is_a_safe_skip_with_exit_zero(capsys):
    with MockServer() as server:
        _point_env_at(server)
        # Hold the lease: a live "running" run for this connector.
        live_run, is_winner = acquire_run("mock")
        assert is_winner is True
        code = run_sync_command(full=True)
    assert code == 0
    out = capsys.readouterr().out
    assert "skipped" in out
    assert "already running" in out
    # The skipped invocation wrote nothing.
    assert Invoice.objects.count() == 0
    assert Payment.objects.count() == 0
    assert ConnectorSyncRun.objects.count() == 2
    skipped = ConnectorSyncRun.objects.latest("pk")
    assert skipped.status == ConnectorSyncRun.STATUS_ALREADY_RUNNING
    # The live run is untouched (still running, not failed).
    live_run.refresh_from_db()
    assert live_run.status == ConnectorSyncRun.STATUS_RUNNING


@pytest.mark.django_db
def test_quarantine_failure_exits_nonzero_and_watermark_held(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("quarantine store down")

    monkeypatch.setattr(
        "connectors.sync_service.quarantine_rejection", _boom
    )
    with MockServer(dataset=_small_dataset()) as server:
        _point_env_at(server)
        code = run_sync_command(full=True)
    assert code == 1
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.status == ConnectorSyncRun.STATUS_FAILED
    assert run.quarantine_failures == 2
    assert RejectedRecord.objects.count() == 0
    # Watermark not advanced: no sync state was written.
    state = ConnectorSyncState.objects.filter(
        connector_name="mock"
    ).first()
    assert state is None or state.last_synced_at is None


@pytest.mark.django_db
def test_reconciliation_failure_is_reported_and_exits_nonzero(monkeypatch):
    monkeypatch.setattr(
        "connectors.sync_service.reconcile_counts",
        lambda *args: (
            ConnectorSyncRun.RECONCILIATION_FAILED,
            ["fetched (6) != accepted (4) + rejected (1)"],
        ),
    )
    with MockServer(dataset=_small_dataset()) as server:
        _point_env_at(server)
        code = run_sync_command(full=True)
    assert code == 1
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.status == ConnectorSyncRun.STATUS_FAILED
    assert run.reconciliation_status == ConnectorSyncRun.RECONCILIATION_FAILED
    assert "Reconciliation failed" in run.error


@pytest.mark.django_db
def test_summary_includes_correct_counters(capsys):
    with MockServer(dataset=_small_dataset()) as server:
        _point_env_at(server)
        code = run_sync_command(full=True)
    assert code == 0
    out = capsys.readouterr().out
    assert "fetched=6" in out
    assert "accepted=4" in out
    assert "rejected=2" in out
    assert "created=4" in out
    assert "updated=0" in out
    assert "skipped=0" in out
    assert "quarantine_failures=0" in out
    assert "reconciliation=passed" in out
    assert "duration=" in out
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.records_fetched == 6
    assert run.records_accepted == 4
    assert run.mapping_errors == 2
    assert run.records_created == 4


@pytest.mark.django_db
def test_idempotency_intact_through_command():
    with MockServer() as server:
        _point_env_at(server)
        assert run_sync_command(full=True) == 0
        assert run_sync_command(full=True) == 0
    assert Invoice.objects.count() == 100
    assert Payment.objects.count() == 100
    second = ConnectorSyncRun.objects.latest("pk")
    assert second.status == ConnectorSyncRun.STATUS_SUCCEEDED
    assert second.records_created == 0


@pytest.mark.django_db
def test_lease_is_released_after_success():
    with MockServer() as server:
        _point_env_at(server)
        assert run_sync_command(full=True) == 0
        # No leftover lease: the next run is not "already running".
        assert run_sync_command(full=True) == 0
    runs = list(ConnectorSyncRun.objects.order_by("pk"))
    assert len(runs) == 2
    assert all(
        r.status == ConnectorSyncRun.STATUS_SUCCEEDED for r in runs
    )


@pytest.mark.django_db
def test_quarantine_behaviour_intact_through_command():
    with MockServer(dataset=_small_dataset()) as server:
        _point_env_at(server)
        code = run_sync_command(full=True)
    assert code == 0
    assert RejectedRecord.objects.count() == 2
    codes = sorted(
        RejectedRecord.objects.values_list("reason_code", flat=True)
    )
    assert codes == ["invalid_amount", "invalid_amount"]
    run = ConnectorSyncRun.objects.latest("pk")
    assert run.mapping_errors == 2
    assert run.records_accepted == 4
    assert run.reconciliation_status == ConnectorSyncRun.RECONCILIATION_PASSED
    # Re-running re-fetches the same bad records: no duplicates.
    with MockServer(dataset=_small_dataset()) as server:
        _point_env_at(server)
        assert run_sync_command(full=True) == 0
    assert RejectedRecord.objects.count() == 2
    assert sorted(
        RejectedRecord.objects.values_list(
            "occurrence_count", flat=True
        )
    ) == [2, 2]
