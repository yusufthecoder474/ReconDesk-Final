from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        # Registers the post_save handlers that publish Kafka events
        # on invoice/payment creation (core/signals.py).
        from . import signals  # noqa: F401
