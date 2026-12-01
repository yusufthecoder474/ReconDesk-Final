"""Publish Kafka events when invoices/payments are created (Step 3).

Wired up by ``CoreConfig.ready()``. Only creations publish (``created``
is True); edits, finalization and allocations do not. The publish is
scheduled with ``transaction.on_commit`` so it runs only after the
creating transaction commits -- a rolled-back create publishes nothing.

Deliberately not covered here: ``connectors/sync_service.py`` creates
rows with ``bulk_create``, which bypasses ``post_save`` entirely, so
connector-synced records do not publish events in this step. That bulk
path already has its own idempotent upsert; publishing its (up to
10,000-row) batches is a later step, not a silent side effect added here.
"""

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .kafka_events import publish_invoice_created, publish_payment_created
from .models import Invoice, Payment


@receiver(post_save, sender=Invoice)
def publish_invoice_on_create(sender, instance, created, **kwargs):
    if not created:
        return
    transaction.on_commit(lambda: publish_invoice_created(instance))


@receiver(post_save, sender=Payment)
def publish_payment_on_create(sender, instance, created, **kwargs):
    if not created:
        return
    transaction.on_commit(lambda: publish_payment_created(instance))
