from django.contrib import admin

from .models import DimCustomer, DimDate, FactInvoicePayment


@admin.register(DimCustomer)
class DimCustomerAdmin(admin.ModelAdmin):
    list_display = ("customer_id", "name", "email")
    search_fields = ("name", "email")


@admin.register(DimDate)
class DimDateAdmin(admin.ModelAdmin):
    list_display = ("date_key", "date", "year", "month", "weekday_name")
    list_filter = ("year", "month")


@admin.register(FactInvoicePayment)
class FactInvoicePaymentAdmin(admin.ModelAdmin):
    list_display = (
        "natural_key",
        "event_type",
        "invoice_number",
        "payment_reference",
        "invoice_amount",
        "payment_amount",
        "allocation_amount",
    )
    list_filter = ("event_type",)
