"""Integrated regressions: independent sales terms on a single physical ledger."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connections
from django.urls import reverse

from store.delivery_reconciliation import reconcile_delivery
from store.models import CartItem, Order, OrderEvent, Product, ProductGroup
from store.order_edits import ORDER_FIELDS, update_pending
from store.services import cancel_customer_order, cancel_order_shipment, checkout, ship_order_part, transition_order
from store.shared_stock import configure_stock_source
from .test_order_races_qa import _OrderFixture


class SharedStockTaxIntegration(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(5)
        self.product.taxable = True
        self.product.sales_tax_rate = Decimal("5.000")
        self.product.save(update_fields=["taxable", "sales_tax_rate"])
        self.link = Product.objects.create(
            group=ProductGroup.objects.create(name="独立售价", asin="QAALT00001"),
            name="独立售价", sku="SKU-ALTERNATE", price=Decimal("5.50"), is_listed=True,
            taxable=True, sales_tax_rate=Decimal("10.000"),
        )
        configure_stock_source(self.admin, self.link.pk, self.product.pk, expected=None)
        self.link.refresh_from_db()

    def test_ai_cart_uses_physical_source_without_showing_it(self):
        from store.ai_queries import _cart_status
        entry = CartItem.objects.create(customer=self.buyer, product=self.link, quantity=4)
        status, _ = _cart_status(self.buyer, {})
        self.assertEqual(status["eligible_lines"], 1)
        self.assertEqual(status["rows"][0]["status"], "available")
        self.assertNotIn(self.product.sku, str(status))
        self.assertNotIn("source_available", str(status))
        entry.quantity = 6
        entry.save()
        status, _ = _cart_status(self.buyer, {})
        self.assertEqual(status["eligible_lines"], 0)
        self.assertEqual(status["rows"][0]["status"], "unavailable")

    def ledger(self, on_hand, reserved, deltas):
        self.product.refresh_from_db()
        self.link.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (on_hand, reserved))
        self.assertEqual((self.link.stock, self.link.reserved), (0, 0))
        self.assertFalse(self.link.stock_movements.exists())
        self.assertEqual(self.link.available_stock, on_hand - reserved)
        entries = self.product.stock_movements.order_by("pk").values_list("quantity_delta", "balance_after")
        self.assertEqual(list(entries), [(n, sum(deltas[:i + 1])) for i, n in enumerate(deltas)])
        self.assertEqual(sum(deltas), on_hand)

    def mixed_checkout(self, buyer, base, alt, token=None):
        selected = {}
        for sku, count in ((self.product, base), (self.link, alt)):
            if count:
                CartItem.objects.create(customer=buyer, product=sku, quantity=count)
                selected[sku.pk] = (count, sku.price)
        return checkout(buyer, selected, token or uuid4())

    def edit(self, order, base, alt, *, discount="0.00"):
        header = {name: getattr(order, name) for name in ORDER_FIELDS}
        header.update(revision=order.warehouse_revision, discount_amount=Decimal(discount))
        rows = [{"sku": p.sku, "quantity": n, "unit_price": None, "warehouse_note": "", "case_weights": []}
                for p, n in ((self.product, base), (self.link, alt)) if n]
        return update_pending(self.admin, order.pk, header, rows)

    def test_taxed_links_and_duplicate_order_preserve_single_reservation(self):
        key = uuid4()
        order = self.mixed_checkout(self.buyer, 2, 3, key)
        self.assertEqual((order.tax_amount, order.total), (Decimal("1.90"), Decimal("23.40")))
        self.assertEqual(order.lines.get(product=self.link).stock_source_id, self.product.pk)
        self.assertEqual(order.lines.get(product=self.link).tax_amount, Decimal("1.65"))
        self.assertEqual(order.lines.get(product=self.product).tax_amount, Decimal("0.25"))
        repeated = checkout(self.buyer, {self.product.pk: (2, self.product.price),
                                         self.link.pk: (3, self.link.price)}, key)
        self.assertEqual(repeated.pk, order.pk)
        self.ledger(5, 5, [5])
        cancel_customer_order(self.buyer, order.pk)
        cancel_customer_order(self.buyer, order.pk)
        self.ledger(5, 0, [5])

    def test_taxed_link_edits_use_snapshot_and_roll_back_overallocation(self):
        order = self.mixed_checkout(self.buyer, 5, 0)
        Product.objects.filter(pk=self.product.pk).update(sales_tax_rate=Decimal("19.000"))
        updated = self.edit(order, 2, 3, discount="2.15")
        self.assertEqual(updated.lines.get(product=self.product).tax_rate, Decimal("5.000"))
        self.assertEqual(updated.lines.get(product=self.link).tax_rate, Decimal("10.000"))
        self.assertEqual((updated.tax_amount, updated.total), (Decimal("1.72"), Decimal("21.07")))
        with self.assertRaises(ValidationError):
            self.edit(updated, 2, 4)
        updated.refresh_from_db()
        self.assertEqual((updated.tax_amount, updated.total), (Decimal("1.72"), Decimal("21.07")))
        self.assertEqual(updated.lines.get(product=self.link).quantity, 3)
        self.ledger(5, 5, [5])
        reduced = self.edit(updated, 0, 2)
        self.assertEqual((reduced.tax_amount, reduced.total), (Decimal("1.10"), Decimal("12.10")))
        self.ledger(5, 2, [5])

    def test_partial_shipment_tax_conservation_idempotent_withdrawal_and_delivery(self):
        original = self.mixed_checkout(self.buyer, 2, 3)
        order = self.edit(original, 2, 3, discount="2.15")
        token = uuid4()
        selected = {row.pk: 1 for row in order.lines.all()}
        part = ship_order_part(self.admin, order.pk, selected, token, revision=order.warehouse_revision)
        repeated = ship_order_part(self.admin, order.pk, selected, token, revision=order.warehouse_revision)
        self.assertEqual(repeated.pk, part.pk)
        order.refresh_from_db()
        self.assertEqual(order.tax_amount + part.tax_amount, Decimal("1.72"))
        self.assertEqual(order.total + part.total, Decimal("21.07"))
        self.assertEqual(order.discount_amount + part.discount_amount, Decimal("2.15"))
        self.assertEqual(part.lines.get(product=self.link).stock_source_id, self.product.pk)
        self.ledger(3, 3, [5, -2])
        movement = part.events.get(kind=OrderEvent.Kind.TRANSIT)
        for _ in range(2):
            cancel_order_shipment(self.admin, part.pk, movement.pk)
        self.ledger(5, 5, [5, -2, 2])
        cancel_customer_order(self.buyer, part.pk)
        transition_order(self.admin, order.pk, "transit", revision=order.warehouse_revision)
        self.ledger(2, 0, [5, -2, 2, -3])
        rows = list(order.lines.all())
        shipment = order.events.get(kind=OrderEvent.Kind.TRANSIT)
        for _ in range(2):
            reconcile_delivery(self.admin, order.pk, shipment_id=shipment.pk, revision=order.warehouse_revision,
                               quantities={r.pk: r.quantity - 1 for r in rows},
                               returned={r.pk: 1 for r in rows}, received_boxes={}, note="核对两行各退回一件")
        order.refresh_from_db()
        line = order.lines.get()
        self.assertEqual(line.product_id, self.link.pk)
        self.assertEqual(line.tax_rate, Decimal("10.000"))
        self.assertEqual(order.tax_amount, line.tax_amount)
        self.assertEqual(order.total, line.subtotal - order.discount_amount + line.tax_amount)
        self.ledger(4, 0, [5, -2, 2, -3, 2])

    def test_five_concurrent_taxed_carts_share_one_last_fulfillable_order(self):
        buyers = [self.customer("qa-mixed-" + str(i)) for i in range(5)]
        barrier = Barrier(5, timeout=12)
        def purchase(buyer):
            try:
                CartItem.objects.create(customer=buyer, product=self.product, quantity=1)
                CartItem.objects.create(customer=buyer, product=self.link, quantity=2)
                barrier.wait()
                return checkout(buyer, {self.product.pk: (1, self.product.price),
                                        self.link.pk: (2, self.link.price)}, uuid4()).pk
            except ValidationError:
                return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=5) as pool:
            winners = [pk for pk in pool.map(purchase, buyers) if pk]
        order = Order.objects.get()
        self.assertEqual(winners, [order.pk])
        self.assertEqual((order.tax_amount, order.total), (Decimal("1.23"), Decimal("14.73")))
        self.assertEqual(CartItem.objects.count(), 8)
        self.ledger(5, 3, [5])

    def test_hidden_source_public_cart_bounds_and_catalog_do_not_reveal_balance(self):
        self.product.is_listed = False
        self.product.save(update_fields=["is_listed"])
        shopper = self.login(self.buyer)
        response = shopper.post(reverse("shop:live_cart"), {"product": self.link.pk, "delta": 2},
                                headers={"Idempotency-Key": str(uuid4())})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.product.sku.encode(), response.content)
        data = response.json()
        self.assertNotEqual(data.get("bounds", {}).get(str(self.link.pk)), 5)
        self.assertNotEqual(data["lines"][0].get("maxQuantity"), 5)
        for route, args in (("shop:catalog", []), ("shop:product_detail", [self.link.group_id]), ("shop:cart", [])):
            page = shopper.get(reverse(route, args=args))
            self.assertContains(page, self.link.name)
            self.assertNotContains(page, self.product.sku)
            for attr in ('max="5"', 'data-max-quantity="5"', 'data-limit-quantity="5"', '最多 5 件'):
                self.assertNotContains(page, attr)
