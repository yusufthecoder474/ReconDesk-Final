"""Run the standalone Kafka consumer (Step 3).

Separate process from the Django web app::

    python manage.py consume_kafka_events
    python manage.py consume_kafka_events --max-messages 5  # verify, then exit

Requires the broker named by KAFKA_BOOTSTRAP_SERVERS and the
ProcessedEvent table (run ``migrate`` first; in Docker, the ``web``
service is the only migrator — the consumer retries transient
database errors until the tables exist). Runs until stopped with
Ctrl-C; uncommitted events are redelivered on the next run and
deduplicated.
"""

from django.core.management.base import BaseCommand

from core.kafka_consumer import DEFAULT_TOPICS, run_consumer


class Command(BaseCommand):
    help = "Consume invoice/payment events from Kafka (standalone process)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--bootstrap-servers",
            default=None,
            help="Kafka bootstrap servers (default: KAFKA_BOOTSTRAP_SERVERS)",
        )
        parser.add_argument(
            "--topics",
            nargs="+",
            default=None,
            help=f"Topics to consume (default: {' '.join(DEFAULT_TOPICS)})",
        )
        parser.add_argument(
            "--group-id",
            default=None,
            help="Consumer group id (default: KAFKA_CONSUMER_GROUP_ID)",
        )
        parser.add_argument(
            "--max-messages",
            type=int,
            default=None,
            help="Stop after N messages (for verification runs)",
        )
        parser.add_argument(
            "--max-retries",
            type=int,
            default=None,
            help="Max retries of one transiently failing message "
            "(default: retry forever; the message is never committed "
            "while it keeps failing)",
        )

    def handle(self, *args, **options):
        self.stdout.write(
            f"Consuming topics: {' '.join(options['topics'] or DEFAULT_TOPICS)}"
        )
        try:
            count = run_consumer(
                bootstrap_servers=options["bootstrap_servers"],
                topics=options["topics"],
                group_id=options["group_id"],
                max_messages=options["max_messages"],
                max_retries=options["max_retries"],
            )
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING("Consumer stopped"))
            return
        self.stdout.write(self.style.SUCCESS(f"Consumer processed {count} message(s)"))
