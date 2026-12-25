"""Read-only with respect to live data. Run via scripts/order_qa.py scripts.fulfillment_audit."""
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.access import FINANCE_GROUP, WAREHOUSE_GROUP
from store.customer_statements import _balance_rows
from store.delivery_reconciliation import can_reconcile_delivery, reconcile_delivery
from store.management.commands.close_shipped_orders import close_due_shipments
from store.models import Order, Product, ProductGroup, StockMovement
from store.report_dates import BEIJING
from store.services import change_stock, cancel_order_shipment, transition_order, ship_order_part
from store.settlements import unsettled_orders
from store.tests.test_order_races_qa import User, _OrderFixture

DELTA = timedelta(hours=48)
SECOND = timedelta(seconds=1)

class FulfillmentAudit(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(10)
        self.order = self.place(self.buyer, 3)

    def ship_at(self, when):
        self.order.refresh_from_db()
        with patch("django.utils.timezone.now",return_value=when):
            return transition_order(self.admin,self.order.pk,"transit",revision=self.order.warehouse_revision)

    def test_full_shipment_48h_not_from_checkout_paid_separately(self):
        # Use an artificial gap between order creation and real dispatch.
        order = self.ship_at(timezone.now()+timedelta(days=3))
        event = order.events.latest("pk")
        due = event.created_at + DELTA
        self.assertEqual(order.fulfillment_close_due_at,due)
        self.assertEqual(close_due_shipments(due-SECOND),0)
        order.refresh_from_db()
        self.assertIsNone(order.fulfillment_closed_at)
        with patch("django.utils.timezone.now",return_value=due):
            with self.assertRaisesMessage(ValidationError,"该订单已自动关单"):
                cancel_order_shipment(self.admin,order.pk,event.pk)
            log = StringIO()
            call_command('close_shipped_orders',stdout=log)
            self.assertIn('closed: 1',log.getvalue())
        self.assertEqual(close_due_shipments(due+timedelta(days=7)),0)
        order.refresh_from_db()
        self.assertEqual(order.fulfillment_closed_at,due)
        self.assertEqual(order.status,Order.Status.TRANSIT)
        self.assertEqual(str(order.status_label),"已关单 · 待收款")
        self.assertIsNone(order.closed_at)
        self.assertTrue(unsettled_orders().filter(pk=order.pk).exists())
        self.assertFalse(can_reconcile_delivery(order))
        for workspace,user in [('shop',self.buyer),('factory',self.admin)]:
            res=self.login(user).get(reverse(workspace+':order_detail',args=[order.pk]))
            self.assertContains(res,'出货满 48 小时已自动关单')
            self.assertContains(res,'已关单 · 待收款')
        self.assert_stock(7,0,10,-3)
        month=timezone.localdate(due,timezone=BEIJING).replace(day=1)
        balance=_balance_rows(self.buyer,order.currency,month)
        self.assertEqual((balance['payments'],balance['closing']),(0,order.total))
        with patch("django.utils.timezone.now",return_value=due):
            transition_order(self.admin,order.pk,"close")
        balance=_balance_rows(self.buyer,order.currency,month)
        self.assertEqual((balance['payments'],balance['closing']),(order.total,0))
        self.assert_stock(7,0,10,-3)

    def test_split_ships_independently_remaining_pending(self):
        line=self.order.lines.get()
        child=ship_order_part(self.admin,self.order.pk,{line.pk:1},uuid4(),revision=0)
        deadline=child.events.latest('pk').created_at + DELTA
        self.assertEqual(child.fulfillment_close_due_at,deadline)
        self.assertEqual(close_due_shipments(deadline-SECOND),0)
        self.assertEqual(close_due_shipments(deadline),1)
        child.refresh_from_db()
        self.assertEqual(child.fulfillment_closed_at,deadline)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status,Order.Status.PENDING)
        self.assertIsNone(self.order.fulfillment_close_due_at)
        self.assertIsNone(self.order.fulfillment_closed_at)
        self.assert_stock(9,2,10,-1)
        remaining=self.ship_at(deadline+SECOND)
        self.assertEqual(close_due_shipments(deadline+DELTA),0)
        self.assertEqual(close_due_shipments(deadline+DELTA+SECOND),1)
        self.assert_stock(7,0,10,-1,-2)

    def test_withdraw_resets_clock_and_reship_restarts(self):
        first=self.ship_at(timezone.now())
        earliest=first.fulfillment_close_due_at
        with patch("django.utils.timezone.now",return_value=earliest-SECOND):
            withdrawn=cancel_order_shipment(self.admin,first.pk,first.events.latest('pk').pk)
        self.assertIsNone(withdrawn.fulfillment_close_due_at)
        self.assert_stock(10,3,10,-3,3)
        new=self.ship_at(earliest)
        self.assertEqual(new.fulfillment_close_due_at,earliest+DELTA)
        self.assertEqual(close_due_shipments(earliest),0)
        self.assertEqual(close_due_shipments(earliest+DELTA),1)
        self.assert_stock(7,0,10,-3,3,-3)

    def test_pending_never_ships_itself_and_cancelled_excluded(self):
        future=timezone.now()+timedelta(days=31)
        self.assertEqual(close_due_shipments(future),0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status,Order.Status.PENDING)
        self.assert_stock(10,3,10)
        self.cancel(self.order)()
        self.assertEqual(close_due_shipments(future),0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status,Order.Status.CANCELLED)
        self.assertIsNone(self.order.fulfillment_closed_at)
        self.assert_stock(10,0,10)

    def test_early_manual_payment_not_reprocessed(self):
        sent=self.ship_at(timezone.now())
        paid=transition_order(self.admin,sent.pk,"close")
        self.assertEqual(close_due_shipments(sent.fulfillment_close_due_at),0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status,Order.Status.CLOSED)
        self.assertEqual(self.order.closed_at,paid.closed_at)
        self.assertIsNone(self.order.fulfillment_closed_at)
        self.assert_stock(7,0,10,-3)

    def test_legacy_deadline_recovered_from_actual_shipment(self):
        sent=self.ship_at(timezone.now())
        Order.objects.filter(pk=sent.pk).update(fulfillment_close_due_at=None)
        self.assertEqual(close_due_shipments(sent.fulfillment_close_due_at-SECOND),0)
        self.assertEqual(close_due_shipments(sent.fulfillment_close_due_at),1)
        sent.refresh_from_db()
        self.assertEqual(sent.fulfillment_closed_at, sent.events.latest('pk').created_at + DELTA)
        self.assertTrue(unsettled_orders().filter(pk=sent.pk).exists())
        self.assert_stock(7,0,10,-3)

    def test_no_legacy_event_no_guess(self):
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.TRANSIT)
        self.assertEqual(close_due_shipments(timezone.now()+DELTA), 0)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.fulfillment_close_due_at)

    def test_reconciliation_closes_at_deadline_even_before_scheduler(self):
        sent = self.ship_at(timezone.now())
        with patch("django.utils.timezone.now", return_value=sent.fulfillment_close_due_at):
            self.assertFalse(can_reconcile_delivery(sent))
            with self.assertRaisesMessage(ValidationError, "该订单已自动关单"):
                reconcile_delivery(self.admin, sent.pk, shipment_id=sent.events.latest("pk").pk,
                    revision=sent.warehouse_revision, quantities={}, returned={}, received_boxes={}, cancel=True, note="QA")
        self.assert_stock(7,0,10,-3)
