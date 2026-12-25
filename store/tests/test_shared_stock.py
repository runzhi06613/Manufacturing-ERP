"""Shared SKU regression tests on the isolated PostgreSQL test database."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connections, transaction
from django.urls import reverse

from store.customer_catalog import customer_catalog
from store.delivery_reconciliation import reconcile_delivery
from store.inventory_report import _stock_rows
from store.models import CartItem, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.order_edits import ORDER_FIELDS, update_pending
from store.services import (cancel_customer_order, cancel_order_shipment, change_stock, checkout, checkout_direct,
                            ship_order_part, transition_order)
from store.shared_stock import configure_stock_source
from .test_order_races_qa import _OrderFixture


class SharedStockTests(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(5)
        self.alt = self.new_link("B")
        self.bind(self.alt)

    def new_link(self, letter):
        group = ProductGroup.objects.create(name="独立销售链接 " + letter, asin="QASHARED0" + letter)
        return Product.objects.create(group=group, name=group.name, sku="ALIAS-" + letter,
                                      price=Decimal("5.50"), is_listed=True)

    def bind(self, link):
        configure_stock_source(self.admin, link.pk, self.product.pk, expected=None)
        link.refresh_from_db()

    def detach(self):
        configure_stock_source(self.admin, self.alt.pk, None, expected=self.product.pk)

    def balances(self, stock, reserved):
        self.product.refresh_from_db()
        self.alt.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (stock, reserved))
        self.assertEqual(sum(self.product.stock_movements.values_list("quantity_delta", flat=True)), stock)
        self.assertEqual((self.alt.stock, self.alt.reserved), (0, 0))
        self.assertFalse(self.alt.stock_movements.exists())
        self.assertEqual(self.alt.available_stock, max(0, stock - reserved))

    def order(self, base, alt):
        rows = {}
        for product, n in ((self.product, base), (self.alt, alt)):
            if n:
                rows[product.pk] = (n, product.price)
                CartItem.objects.update_or_create(customer=self.buyer, product=product, defaults={"quantity": n})
        return checkout(self.buyer, rows, uuid4())

    def test_factory_picker_confirmation_permissions_and_client_prices(self):
        browser = self.login(self.admin)
        self.detach()
        url = reverse("factory:shared_stock", args=[self.alt.pk])
        self.assertContains(browser.get(reverse("factory:products")), url)
        self.assertContains(browser.get(url, {"q": self.product.sku}), self.product.sku)
        self.assertEqual(browser.post(url, {"source": self.product.pk}).status_code, 200)
        self.assertIsNone(Product.objects.get(pk=self.alt.pk).stock_source_id)
        self.assertRedirects(browser.post(url, {"source": self.product.pk, "confirm": "on"}),
                             reverse("factory:product_detail", args=[self.alt.pk]))
        self.assertContains(browser.get(url), self.product.sku)
        with self.assertRaises(PermissionDenied):
            configure_stock_source(self.buyer, self.alt.pk, None, expected=self.product.pk)
        self.assertNotEqual(self.login(self.buyer).get(url).status_code, 200)
        hidden = self.product
        hidden.is_listed = False
        hidden.save(update_fields=["is_listed"])
        offer = customer_catalog(self.buyer).get()
        self.assertEqual((offer.pk, offer.customer_price, offer.available_stock), (self.alt.pk, self.alt.price, 5))
        response = self.login(self.buyer).post(reverse("shop:live_cart"),
            {"product": self.alt.pk, "delta": 1}, headers={"Idempotency-Key": str(uuid4())})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(hidden.sku.encode(), response.content)

    def test_aggregate_reservation_rejects_overflow_and_cancellation_is_once(self):
        with self.assertRaises(ValidationError):
            self.order(3, 3)
        self.assertEqual(Order.objects.count(), 0)
        self.balances(5, 0)
        order = self.order(2, 3)
        self.assertEqual(order.total, Decimal("21.50"))
        self.balances(5, 5)
        with self.assertRaises(ValidationError):
            self.detach()
        cancel_customer_order(self.buyer, order.pk)
        cancel_customer_order(self.buyer, order.pk)
        self.balances(5, 0)

    def test_invalid_cycles_links_and_physical_writes_fail(self):
        fresh = self.new_link("C")
        with self.assertRaises(ValidationError):
            configure_stock_source(self.admin, fresh.pk, self.alt.pk, expected=None)
        with self.assertRaises(ValidationError):
            configure_stock_source(self.admin, self.product.pk, self.alt.pk, expected=None)
        with self.assertRaises(ValidationError):
            configure_stock_source(self.admin, fresh.pk, fresh.pk, expected=None)
        fresh.sold_by_case = True
        fresh.save()
        with self.assertRaises(ValidationError):
            self.bind(fresh)
        with self.assertRaises(ValidationError):
            change_stock(self.admin, self.alt.pk, StockMovement.Kind.RECEIPT, 2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Product.objects.filter(pk=self.alt.pk).update(stock=1)
        self.balances(5, 0)

    def test_pending_edit_transfers_units_and_rejects_overflow(self):
        order = self.order(5, 0)
        header = {name: getattr(order, name) for name in ORDER_FIELDS}
        header["revision"] = 0
        rows = [{"sku": p.sku, "quantity": n, "unit_price": None, "warehouse_note": "", "case_weights": []}
                for p, n in ((self.product, 2), (self.alt, 3))]
        update_pending(self.admin, order.pk, header, rows)
        self.balances(5, 5)
        header["revision"] = 1
        rows[1]["quantity"] = 4
        with self.assertRaises(ValidationError):
            update_pending(self.admin, order.pk, header, rows)
        self.balances(5, 5)

    def test_split_ship_unship_and_return_keep_one_ledger(self):
        order = self.order(2, 3)
        lines = list(order.lines.all())
        part = ship_order_part(self.admin, order.pk, {row.pk: 1 for row in lines}, uuid4(), revision=0)
        self.balances(3, 3)
        self.assertEqual(part.stock_movements.get().quantity_delta, -2)
        event = part.events.get(kind=OrderEvent.Kind.TRANSIT)
        cancel_order_shipment(self.admin, part.pk, event.pk)
        self.balances(5, 5)
        cancel_customer_order(self.buyer, part.pk)
        self.balances(5, 3)
        transition_order(self.admin, order.pk, "transit", revision=1)
        self.balances(2, 0)
        with self.assertRaises(ValidationError):
            self.detach()
        owner = _stock_rows({"q": "", "category": "", "listing": ""}).get()
        self.assertEqual(owner.dispatched_quantity, 3)
        rows = list(order.lines.all())
        reconcile_delivery(self.admin, order.pk, shipment_id=order.events.get(kind=OrderEvent.Kind.TRANSIT).pk,
                           revision=1, quantities={r.pk: r.quantity - 1 for r in rows},
                           returned={r.pk: 1 for r in rows}, received_boxes={}, note="错发退回")
        self.balances(4, 0)
        self.assertEqual(order.stock_movements.count(), 2)
        transition_order(self.admin, order.pk, "close")
        self.detach()
        self.assertEqual(_stock_rows({"q": "", "category": "", "listing": ""}).get(pk=self.product.pk).completed_quantity, 1)

    def test_fifo_shortage_prioritizes_earlier_customer_across_links(self):
        first = self.order(0, 3)
        second = self.order(2, 0)
        change_stock(self.admin, self.product.pk, StockMovement.Kind.COUNT, 3)
        self.assertTrue(second.has_shortage)
        self.assertFalse(first.has_shortage)
        with self.assertRaises(ValidationError):
            transition_order(self.admin, second.pk, "transit")
        transition_order(self.admin, first.pk, "transit")
        self.balances(0, 2)

    def test_five_buyers_racing_across_two_links(self):
        users = [self.customer("race-shared-" + str(i)) for i in range(5)]
        gate = Barrier(5, timeout=10)

        def place(i):
            try:
                product = self.product if i % 2 else self.alt
                gate.wait()
                checkout_direct(users[i], product.pk, 3, product.price, uuid4(), currency=product.currency,
                                sku=product.sku, asin=product.asin, variant_label=product.variant_label)
                return 1
            except ValidationError:
                return 0
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(place, range(5))), 1)
        self.assertEqual(Order.objects.count(), 1)
        self.balances(5, 3)
