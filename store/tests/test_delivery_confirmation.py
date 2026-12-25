from datetime import datetime, timezone as utc_zone
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, FINANCE_GROUP
from store.delivery_reconciliation import reconcile_delivery
from store.finance_reporting import receivables
from store.models import CartItem, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.services import cancel_order_shipment, checkout, checkout_direct, ship_order_part, transition_order


class DeliveryConfirmationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_superuser("delivery-confirm-manager")
        cls.buyer = users.create_user("delivery-confirm-buyer")
        cls.other = users.create_user("delivery-confirm-other")
        cls.finance = users.create_user("delivery-confirm-finance", password="Delivery-QA-Finance-2026!")
        customers = Group.objects.create(name=CUSTOMER_GROUP)
        customers.user_set.add(cls.buyer, cls.other)
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.finance)
        group = ProductGroup.objects.create(name="送达可乐", asin="DELQA00001")
        cls.cola = Product.objects.create(
            group=group, name=group.name, sku="DEL-QA-COLA", stock=20,
            price=Decimal("4.50"), currency="USD", sold_by_case=True, is_listed=True,
        )
        meat_group = ProductGroup.objects.create(name="送达冻肉", asin="DELQA00002")
        cls.meat = Product.objects.create(
            group=meat_group, name=meat_group.name, sku="DEL-QA-MEAT", stock=20,
            price=Decimal("6.25"), currency="USD", price_per_pound=True, sold_by_case=True,
            weight_lb=Decimal("4.000"), is_listed=True,
        )
        StockMovement.objects.bulk_create([
            StockMovement(product=product, actor=cls.staff, kind=StockMovement.Kind.RECEIPT,
                          quantity_delta=20, balance_after=20)
            for product in (cls.cola, cls.meat)
        ])

    def _order(self, product=None, quantity=4, *, customer=None):
        product = product or self.cola
        return checkout_direct(
            customer or self.buyer, product.pk, quantity, product.price, uuid4(), currency=product.currency,
            sku=product.sku, asin=product.asin, variant_label=product.variant_label,
        )

    def _dispatch(self, order):
        transition_order(self.staff, order.pk, "transit")
        order.refresh_from_db()
        return order.events.get(kind=OrderEvent.Kind.TRANSIT)

    def _verify(self, order, shipment, *, quantities, returned=None, received_boxes=None, note="", cancel=False):
        return reconcile_delivery(
            self.staff, order.pk, shipment_id=shipment.pk, revision=order.warehouse_revision,
            quantities=quantities, returned=returned or {}, received_boxes=received_boxes or {},
            cancel=cancel, note=note,
        )

    def _inventory(self, product, stock, reserved=0):
        product.refresh_from_db()
        self.assertEqual((product.stock, product.reserved), (stock, reserved))
        self.assertEqual(sum(product.stock_movements.values_list("quantity_delta", flat=True)), stock)

    def test_partial_delivery_records_loss_and_only_restocked_units_return_to_stock(self):
        order = self._order()
        shipment = self._dispatch(order)
        row = order.lines.get()
        self._inventory(self.cola, 16)
        self.assertEqual(receivables(timezone.now()).get(pk=order.pk).total, Decimal("18.00"))
        entry = self._verify(order, shipment, quantities={row.pk: 2}, returned={row.pk: 1}, note="一箱退回，一箱洒出")
        order.refresh_from_db()
        self.assertEqual(order.lines.get().quantity, 2)
        self.assertEqual(order.total, Decimal("9.00"))
        self.assertEqual(receivables(timezone.now()).get(pk=order.pk).total, Decimal("9.00"))
        self.assertEqual((entry.original_total, entry.final_total), (Decimal("18.00"), Decimal("9.00")))
        self.assertEqual((entry.lines[0]["shipped_quantity"], entry.lines[0]["received_quantity"],
                          entry.lines[0]["returned_quantity"], entry.lines[0]["lost_quantity"]), (4, 2, 1, 1))
        self._inventory(self.cola, 17)
        self.assertEqual(order.stock_movements.filter(kind=StockMovement.Kind.SHIPMENT).get().quantity_delta, -4)
        self.assertEqual(order.stock_movements.filter(kind=StockMovement.Kind.RECEIPT).get().quantity_delta, 1)
        with self.assertRaises(ValidationError):
            cancel_order_shipment(self.staff, order.pk, shipment.pk)
        transition_order(self.staff, order.pk, "close")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CLOSED)
        self.assertEqual(order.total, Decimal("9.00"))

    def test_whole_spill_cancellation_retains_dispatch_history_and_never_restocks_loss(self):
        order = self._order()
        shipment = self._dispatch(order)
        line = order.lines.get()
        entry = self._verify(order, shipment, quantities={line.pk: 0}, cancel=True, note="整箱可乐在送达时洒出")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(entry.final_total, Decimal("0.00"))
        self.assertEqual(entry.lines[0]["lost_quantity"], 4)
        self.assertTrue(order.events.filter(kind=OrderEvent.Kind.CANCELLED).exists())
        self.assertFalse(receivables(timezone.now()).filter(pk=order.pk).exists())
        self._inventory(self.cola, 16)
        self.client.force_login(self.buyer)
        detail = self.client.get(reverse("shop:order_detail", args=[order.pk]))
        self.assertContains(detail, "整箱可乐在送达时洒出")
        self.assertContains(detail, "US$0.00")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("shop:order_detail", args=[order.pk])).status_code, 404)

    def test_unauthorized_stale_excessive_return_and_paid_edit_are_rejected(self):
        order = self._order()
        shipment = self._dispatch(order)
        line = order.lines.get()
        with self.assertRaises(PermissionDenied):
            reconcile_delivery(self.buyer, order.pk, shipment_id=shipment.pk, revision=order.warehouse_revision,
                               quantities={line.pk: 1}, returned={}, received_boxes={}, note="Unauthorized")
        with self.assertRaises(ValidationError):
            reconcile_delivery(self.staff, order.pk, shipment_id=shipment.pk, revision=order.warehouse_revision + 1,
                               quantities={line.pk: 1}, returned={}, received_boxes={}, note="stale")
        with self.assertRaises(ValidationError):
            self._verify(order, shipment, quantities={line.pk: 3}, returned={line.pk: 2}, note="Too many returns")
        self._inventory(self.cola, 16)
        transition_order(self.staff, order.pk, "close")
        order.refresh_from_db()
        with self.assertRaises(ValidationError):
            self._verify(order, shipment, quantities={line.pk: 3}, note="Already settled")
        self._inventory(self.cola, 16)

    def test_weighted_reconciliation_uses_received_box_weights_and_prorates_discount(self):
        order = self._order(self.meat, quantity=3)
        row = order.lines.get()
        row.case_weights = ["4.100", "6.000", "5.900"]
        row.weighed_subtotal = row.weighted_amount(row.case_weights, row.quantity)
        row.save(update_fields=("case_weights", "weighed_subtotal"))
        order.discount_amount = Decimal("10.00")
        order.total = row.subtotal - order.discount_amount
        order.save(update_fields=("total", "discount_amount"))
        shipment = self._dispatch(order)
        entry = self._verify(
            order, shipment, quantities={row.pk: 1}, returned={row.pk: 1},
            received_boxes={row.pk: (1,)}, note="按送达的第二箱重量结算",
        )
        order.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(row.case_weights, ["6.000"])
        self.assertEqual(row.weighed_subtotal, Decimal("37.50"))
        self.assertEqual((entry.final_discount, order.total), (Decimal("3.75"), Decimal("33.75")))
        self._inventory(self.meat, 18)

    def test_reconciling_split_shipment_does_not_modify_remaining_order(self):
        CartItem.objects.create(customer=self.buyer, product=self.cola, quantity=4)
        original = checkout(self.buyer, {self.cola.pk: (4, self.cola.price, "USD")}, uuid4())
        child = ship_order_part(
            self.staff, original.pk, {original.lines.get().pk: 2}, uuid4(), revision=original.warehouse_revision,
        )
        shipment = child.events.get(kind=OrderEvent.Kind.TRANSIT)
        entry = self._verify(child, shipment, quantities={child.lines.get().pk: 1}, note="一箱破损")
        original.refresh_from_db()
        self.assertEqual((original.status, original.lines.get().quantity, original.total),
                         (Order.Status.PENDING, 2, Decimal("9.00")))
        self.assertEqual(entry.final_total, Decimal("4.50"))
        self._inventory(self.cola, 18, 2)

    def test_warehouse_flow_and_pacific_time_display_at_date_boundary(self):
        order = self._order()
        shipment = self._dispatch(order)
        line = order.lines.get()
        path = reverse("factory:order_delivery_receipt", args=[order.pk])
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(path).status_code, 200)
        response = self.client.post(path, {
            "shipment_id": shipment.pk, "revision": order.warehouse_revision, "outcome": "confirmed",
            f"quantity_{line.pk}": 3, f"returned_{line.pk}": 0, "note": "少到一箱", "acknowledged": "on",
        })
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        receipt = order.delivery_receipt
        los_angeles = ZoneInfo("America/Los_Angeles")
        for instant, rendered in (
            (datetime(2026, 12, 17, 7, 30, tzinfo=utc_zone.utc), "2026-12-16 23:30"),
            (datetime(2026, 7, 17, 7, 30, tzinfo=utc_zone.utc), "2026-07-17 00:30"),
        ):
            self.assertEqual(instant.astimezone(los_angeles).strftime("%Y-%m-%d %H:%M"), rendered)
            type(receipt).objects.filter(pk=receipt.pk).update(created_at=instant)
            self.assertContains(self.client.get(reverse("factory:order_detail", args=[order.pk])), rendered)
            customer = Client()
            customer.force_login(self.buyer)
            self.assertContains(customer.get(reverse("shop:order_detail", args=[order.pk])), rendered)
