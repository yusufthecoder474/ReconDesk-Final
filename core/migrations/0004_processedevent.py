# Generated for Step 3 (Kafka event deduplication).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0003_invoice_external_id_invoice_source_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProcessedEvent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "event_id",
                    models.CharField(db_index=True, max_length=64, unique=True),
                ),
                ("topic", models.CharField(max_length=80)),
                ("event_type", models.CharField(max_length=80)),
                ("entity_id", models.IntegerField(blank=True, null=True)),
                ("processed_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
