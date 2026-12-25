import logging
import os
from pathlib import Path
from time import sleep

from django.core.management.base import BaseCommand
from django.db import InterfaceError, OperationalError, close_old_connections, connections
from django.db.models import F, OuterRef, Subquery
from django.utils import timezone

from store.models import Order, OrderEvent
from store.services import FULFILLMENT_CLOSE_WINDOW


def close_due_shipments(now):
    # Only repair legacy rows with a recorded shipment. Never infer a dispatch
    # from creation time or treat fulfillment as a financial settlement.
    latest = OrderEvent.objects.filter(
        order_id=OuterRef("pk"), kind=OrderEvent.Kind.TRANSIT,
    ).order_by("-pk").values("created_at")[:1]
    Order.objects.filter(
        status=Order.Status.TRANSIT, fulfillment_closed_at__isnull=True,
        fulfillment_close_due_at__isnull=True,
    ).alias(shipped=Subquery(latest)).filter(shipped__isnull=False).update(
        fulfillment_close_due_at=F("shipped") + FULFILLMENT_CLOSE_WINDOW,
    )
    return Order.objects.filter(
        status=Order.Status.TRANSIT, fulfillment_closed_at__isnull=True,
        fulfillment_close_due_at__lte=now,
    ).update(fulfillment_closed_at=F("fulfillment_close_due_at"))


class Command(BaseCommand):
    help = "Close shipped orders whose fulfillment deadline has elapsed, keeping accounts receivable open."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        delay = 1
        heartbeat = os.environ.get("ERP_CLOSE_BEAT")
        while True:
            close_old_connections()
            try:
                # The live blue/green installer enables writes only after verification.
                gated = options["watch"] and os.environ.get("ERP_OPS_STATE")
                ready = Path(__file__).resolve().parents[3] / "backfill-ready.flag"
                count = 0 if gated and not ready.exists() else close_due_shipments(timezone.now())
            except (OperationalError, InterfaceError):
                connections.close_all()
                if not options["watch"]:
                    raise
                logging.getLogger(__name__).warning("Database connection lost, retry in %ss", delay)
                sleep(delay)
                delay = min(30, delay * 2)
                continue
            delay = 1
            if heartbeat and options["watch"]:
                Path(heartbeat).touch()
            if count or not options["watch"]:
                self.stdout.write(f"Orders automatically closed: {count}")
            if not options["watch"]:
                break
            sleep(30)
