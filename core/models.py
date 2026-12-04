from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


def positive_amount(value):
    if value is None or value <= 0:
        raise ValidationError("Amount must be positive")


class Customer(models.Model):
    # Indexed (Item 1): the sync batch resolution looks customers up by
    # email and by name (connectors/sync_service.py:_fetch_customer_maps).
    # EXPLAIN showed a full table scan for both before these indexes.
    name = models.CharField(max_length=160, db_index=True)
    email = models.EmailField(blank=True, db_index=True)

    def __str__(self):
        return self.name


class Invoice(models.Model):
    number = models.CharField(max_length=50, unique=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    issued_on = models.DateField()
    due_on = models.DateField()
    amount = models.DecimalField(
        # Indexed (Item 1): the dashboard sums all invoice amounts
        # (core/api.py:74, core/views.py:27). EXPLAIN showed a full
        # table scan; a covering index on amount lets MySQL sum from
        # the index alone.
        max_digits=14,
        decimal_places=2,
        validators=[positive_amount],
        db_index=True,
    )
    finalized = models.BooleanField(default=False)
    # Connector origin. NULL/NULL means "entered manually in ReconDesk".
    # A (source, external_id) pair is unique when both are set, so a
    # re-run of a sync can upsert instead of duplicating the row.
    # MySQL and SQLite both treat NULLs as distinct in a unique index,
    # so manual rows (both NULL) are unaffected.
    source = models.CharField(max_length=40, null=True, blank=True, db_index=True)
    external_id = models.CharField(max_length=80, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "external_id"],
                name="unique_source_external_invoice",
            )
        ]

    def clean(self):
        if self.due_on and self.issued_on and self.due_on < self.issued_on:
            raise ValidationError("Due date precedes issue date")

    def save(self, *args, **kwargs):
        if self.pk:
            old = (
                type(self)
                .objects.filter(pk=self.pk)
                .values(
                    "number",
                    "customer_id",
                    "issued_on",
                    "due_on",
                    "amount",
                    "finalized",
                )
                .first()
            )
            if (
                old
                and old["finalized"]
                and any(
                    old[f] != getattr(self, f)
                    for f in ("number", "customer_id", "issued_on", "due_on", "amount")
                )
            ):
                raise ValidationError("Finalized invoice cannot be modified")
            if old and old["finalized"] and not self.finalized:
                raise ValidationError("Finalized invoice cannot be reopened")
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.number

    @property
    def allocated(self):
        return sum((a.amount for a in self.allocations.all()), Decimal("0.00"))

    @property
    def outstanding(self):
        return self.amount - self.allocated


class Payment(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    reference = models.CharField(max_length=80, db_index=True)
    invoice_hint = models.CharField(max_length=50, blank=True)
    paid_on = models.DateField()
    amount = models.DecimalField(
        # Indexed (Item 1): the dashboard sums all payment amounts
        # (core/api.py:75, core/views.py:28). EXPLAIN showed a full
        # table scan; a covering index on amount lets MySQL sum from
        # the index alone.
        max_digits=14,
        decimal_places=2,
        validators=[positive_amount],
        db_index=True,
    )
    # Connector origin; see Invoice.source / external_id.
    source = models.CharField(max_length=40, null=True, blank=True, db_index=True)
    external_id = models.CharField(max_length=80, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "external_id"],
                name="unique_source_external_payment",
            )
        ]

    def save(self, *args, **kwargs):
        if self.pk and PaymentAllocation.objects.filter(payment_id=self.pk).exists():
            old = (
                type(self)
                .objects.filter(pk=self.pk)
                .values("customer_id", "reference", "invoice_hint", "paid_on", "amount")
                .first()
            )
            if old and any(
                old[f] != getattr(self, f)
                for f in (
                    "customer_id",
                    "reference",
                    "invoice_hint",
                    "paid_on",
                    "amount",
                )
            ):
                raise ValidationError("Allocated payment cannot be modified")
        self.full_clean()
        return super().save(*args, **kwargs)

    @property
    def unallocated(self):
        return self.amount - sum(
            (a.amount for a in self.allocations.all()), Decimal("0.00")
        )


class PaymentAllocation(models.Model):
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name="allocations"
    )
    payment = models.ForeignKey(
        Payment, on_delete=models.PROTECT, related_name="allocations"
    )
    amount = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[positive_amount]
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invoice", "payment"], name="unique_invoice_payment_allocation"
            )
        ]


class ReconciliationRun(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default="complete")


class ReconciliationSuggestion(models.Model):
    run = models.ForeignKey(
        ReconciliationRun, on_delete=models.CASCADE, related_name="suggestions"
    )
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT)
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, null=True, blank=True
    )
    reason = models.CharField(max_length=80)
    status = models.CharField(max_length=30, default="review")
    suggested_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)


class AuditEvent(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    action = models.CharField(max_length=80)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class ProcessedEvent(models.Model):
    """One row per Kafka event the consumer has handled (Step 3).

    ``event_id`` is the deduplication key: it is unique, so a replayed
    event cannot be processed twice even if two consumer processes race
    (the loser's insert fails on the unique constraint). A row is written
    in the same database transaction as the event's side effects, so the
    record and its effects commit or roll back together.
    """

    event_id = models.CharField(max_length=64, unique=True, db_index=True)
    topic = models.CharField(max_length=80)
    event_type = models.CharField(max_length=80)
    entity_id = models.IntegerField(null=True, blank=True)
    processed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.event_type}:{self.event_id}"
