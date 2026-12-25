"""Lost acknowledgements, refreshed checkout and explicit repeat orders.

Run with python scripts/order_qa.py store.tests.test_checkout_recovery.
"""
from datetime import timedelta
from decimal import Decimal
from functools import partial
from time import time
from unittest.mock import patch
from uuid import uuid4

from django.core import signing
from django.urls import reverse
from django.utils import timezone

from store.cart_checkout import QUOTE_SALT
from store.models import CartItem, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.services import change_stock, checkout_direct, ship_order_part
from . import test_order_races_qa as qa


class CheckoutRecoveryTests(qa._OrderFixture):
    race = qa.OrderRaceTests.race

    def setUp(self):
        super().setUp()
        self.receive(24)
        self.shop = self.login(self.buyer)
        self.live = reverse("shop:live_cart")
        self.submit = reverse("shop:checkout_confirm")

    def add(self, quantity, product=None):
        result = self.shop.post(self.live, {"product": (product or self.product).pk, "delta": quantity},
                                headers={"Idempotency-Key": str(uuid4())})
        self.assertEqual(result.status_code, 200)

    def another_product(self):
        product = Product.objects.create(group=ProductGroup.objects.create(name="另一组"), name="另一款纸杯",
                                         sku="QA-RACE-B", price=self.product.price, is_listed=True)
        change_stock(self.admin, product.pk, StockMovement.Kind.RECEIPT, 24, token=uuid4())
        return product

    def preview(self, *products, note=""):
        page = self.shop.post(reverse("shop:checkout"), {
            "selected": [p.pk for p in products] or [self.product.pk],
            "cart_revision": self.shop.get(self.live).json()["revision"],
            "delivery_note": note,
        })
        self.assertEqual(page.status_code, 200)
        return page

    def assert_review(self, page, previous=None, status=200):
        self.assertEqual(page.status_code, status)
        self.assertEqual(page.context["repeat_order"], previous)
        quote = page.context["quote"]
        payload = signing.loads(quote, salt=QUOTE_SALT)
        self.assertEqual(payload.get("repeat_of"), previous.pk if previous else None)
        if previous:
            self.assertContains(page, previous.number, status_code=status)
            self.assertContains(page, reverse("shop:order_detail", args=[previous.pk]), status_code=status)
            self.assertContains(page, 'name="repeat_order"', status_code=status)
        else:
            self.assertNotContains(page, 'name="repeat_order"', status_code=status)
        return quote, page.context["token"]

    def repeat_post(self, claim):
        quote, token = claim
        return partial(self.login(self.buyer).post, self.submit, {"quote": quote, "repeat_order": "1"},
                       headers={"Idempotency-Key": token, "Accept": "application/json"})

    def check_lookup(self, client, key, order=None):
        result = client.get(self.live, headers={"X-Checkout-Token": str(key)})
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.json()["checkout"], {
            "order": order.number, "url": reverse("shop:order_detail", args=[order.pk]),
        } if order else None)

    def test_lookup_is_opt_in_read_only_and_owner_scoped(self):
        claim = self.review(self.buyer, 3)
        self.check_lookup(self.shop, claim[1])
        self.assertFalse(Order.objects.exists())
        self.confirm(self.buyer, claim)()  # Discard the response, as on a lost acknowledgement.
        order = Order.objects.get()
        self.assertNotIn("checkout", self.shop.get(self.live).json())
        self.check_lookup(self.login(self.buyer), claim[1], order)
        for bad in ("", "not-a-uuid", uuid4()):
            with self.subTest(key=bad):
                self.check_lookup(self.shop, bad)
        other = self.customer("other-store")
        self.check_lookup(self.login(other), claim[1])
        self.assertEqual(self.confirm(other, claim)().status_code, 400)
        self.assertEqual(Order.objects.count(), 1)
        self.assertFalse(CartItem.objects.exists())
        self.assert_stock(24, 3, 24)
        # The same basket is independent for another store.
        self.place(other, 3)
        self.assert_stock(24, 6, 24)

    def test_lost_before_commit_recheck_and_delayed_original_cannot_both_win(self):
        original = self.review(self.buyer, 3)
        self.check_lookup(self.shop, original[1])
        fresh = self.assert_review(self.preview())
        self.assertNotEqual(original[1], fresh[1])
        results = self.race(qa.User, self.confirm(self.buyer, original), self.confirm(self.buyer, fresh))
        self.assertCountEqual([r.status_code for r in results], [200, 409])
        order = Order.objects.get()
        for request, result in zip((original, fresh), results):
            self.check_lookup(self.shop, request[1], order if result.status_code == 200 else None)
        self.assertFalse(CartItem.objects.exists())
        self.assert_stock(24, 3, 24)

    def test_readd_after_commit_requires_explicit_repeat_and_five_clicks_create_one_more(self):
        original = self.review(self.buyer, 3)
        first = self.confirm(self.buyer, original)()
        self.assertEqual(first.status_code, 200)
        order = Order.objects.get()
        self.add(3)
        row_id = CartItem.objects.get().pk
        repeat = self.assert_review(self.preview(note="改送二楼"), order)
        self.assertNotEqual(original[1], repeat[1])
        self.assertEqual(self.confirm(self.buyer, original)().json(), first.json())
        self.check_lookup(self.shop, original[1], order)
        for flag in ({}, {"repeat_order": "0"}, {"repeat_order": "yes"}):
            refused = self.shop.post(self.submit, {"quote": repeat[0], **flag})
            self.assert_review(refused, order, 409)
        self.assertEqual(CartItem.objects.get().pk, row_id)
        self.assertEqual(Order.objects.count(), 1)
        self.assert_stock(24, 3, 24)
        responses = self.race(qa.User, *(self.repeat_post(repeat) for _ in range(5)))
        extra = Order.objects.exclude(pk=order.pk).get()
        self.assertEqual(extra.delivery_note, "")
        self.assertEqual(str(extra.checkout_token), repeat[1])
        for response in [*responses, self.repeat_post(repeat)()]:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"order": extra.number, "url": reverse("shop:receipt", args=[extra.pk])})
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(OrderEvent.objects.filter(kind=OrderEvent.Kind.SUBMITTED).count(), 2)
        self.assertFalse(CartItem.objects.exists())
        self.assert_stock(24, 6, 24)

    def test_ordinary_and_legacy_quotes_cannot_force_a_repeat_after_an_intervening_order(self):
        self.add(3)
        ordinary, key = self.assert_review(self.preview())
        payload = signing.loads(ordinary, salt=QUOTE_SALT)
        payload.pop("repeat_of", None)
        legacy = signing.dumps(payload, salt=QUOTE_SALT)
        # A restock offer can commit while this cart is being reviewed without
        # consuming its rows. The repeat check must also run at confirmation.
        order = checkout_direct(self.buyer, self.product.pk, 3, self.product.price, uuid4(),
                                sku=self.product.sku, asin=self.product.asin, variant_label=self.product.variant_label)
        for quote in (ordinary, legacy):
            refused = self.shop.post(self.submit, {
                "quote": quote, "repeat_order": "1", "repeat_of": order.pk,
            }, headers={"Idempotency-Key": key})
            self.assert_review(refused, order, 409)
        self.assertEqual(CartItem.objects.get().quantity, 3)
        self.assertEqual(Order.objects.count(), 1)
        self.assert_stock(24, 3, 24)

    def test_consent_for_an_older_order_cannot_acknowledge_a_newer_one(self):
        first = self.place(self.buyer, 3)
        self.add(3)
        older = self.assert_review(self.preview(), first)
        latest = checkout_direct(self.buyer, self.product.pk, 3, self.product.price, uuid4(),
                                 sku=self.product.sku, asin=self.product.asin, variant_label=self.product.variant_label)
        refreshed = self.assert_review(self.repeat_post(older)(), latest, 409)
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(CartItem.objects.get().quantity, 3)
        self.assert_stock(24, 6, 24)
        # A normal non-JS form post also needs consent on the updated review.
        result = self.shop.post(self.submit, {"quote": refreshed[0], "repeat_order": "1"})
        self.assertEqual(result.status_code, 302)
        self.assertEqual(Order.objects.count(), 3)
        self.assert_stock(24, 9, 24)

    def test_price_and_note_changes_do_not_hide_repeat_or_bypass_price_review(self):
        first = self.place(self.buyer, 3)
        Product.objects.filter(pk=self.product.pk).update(price=Decimal("3.00"))
        self.add(3)
        repeat = self.assert_review(self.preview(note="改地址"), first)
        Product.objects.filter(pk=self.product.pk).update(price=Decimal("4.00"))
        fresh = self.assert_review(self.repeat_post(repeat)(), first, 409)
        self.assert_review(self.confirm(self.buyer, fresh)(), first, 409)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(self.repeat_post(fresh)().status_code, 200)
        self.assertEqual(Order.objects.exclude(pk=first.pk).get().total, Decimal("12.00"))
        self.assert_stock(24, 6, 24)

    def test_expired_quote_does_not_hide_receipt_and_repeat_window_is_fifteen_minutes(self):
        original = self.review(self.buyer, 3)
        self.assertEqual(self.confirm(self.buyer, original)().status_code, 200)
        order = Order.objects.get()
        with patch("django.core.signing.time.time", return_value=time() + 901):
            self.assertEqual(self.confirm(self.buyer, original)().status_code, 400)
        self.check_lookup(self.shop, original[1], order)
        self.add(3)
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(minutes=14, seconds=40))
        self.assert_review(self.preview(), order)
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(minutes=15, seconds=1))
        regular = self.assert_review(self.preview())
        self.assertEqual(self.confirm(self.buyer, regular)().status_code, 200)
        self.assert_stock(24, 6, 24)

    def test_cancelled_order_is_recoverable_but_does_not_block_a_new_purchase(self):
        first = self.place(self.buyer, 3)
        self.assertEqual(self.cancel(first)().status_code, 302)
        self.check_lookup(self.shop, first.checkout_token, first)
        self.add(3)
        regular = self.assert_review(self.preview())
        self.assertEqual(self.confirm(self.buyer, regular)().status_code, 200)
        self.assertEqual(Order.objects.count(), 2)
        self.assert_stock(24, 3, 24)

    def test_compare_exact_selection_not_total_quantity_or_whole_cart(self):
        other = self.another_product()
        self.add(2)
        self.add(3, other)
        original = self.assert_review(self.preview(self.product, other))
        self.assertEqual(self.confirm(self.buyer, original)().status_code, 200)
        order = Order.objects.get()
        self.add(3, other)
        self.add(2)
        self.assert_review(self.preview(other, self.product), order)
        self.assert_review(self.preview(self.product))
        self.add(1)
        self.add(-1, other)
        self.assert_review(self.preview(other, self.product))
        self.assertEqual(Order.objects.count(), 1)
        self.assert_stock(24, 2, 24)

    def test_two_repeat_tabs_with_distinct_keys_keep_unselected_rows(self):
        first = self.place(self.buyer, 3)
        self.add(3)
        other = self.another_product()
        self.add(2, other)
        kept = CartItem.objects.get(product=other)
        left = self.assert_review(self.preview(), first)
        right = self.assert_review(self.preview(), first)
        self.assertNotEqual(left[1], right[1])
        responses = self.race(qa.User, self.repeat_post(left), self.repeat_post(right))
        self.assertCountEqual([r.status_code for r in responses], [200, 409])
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(list(CartItem.objects.values_list("pk", "product_id", "quantity")),
                         [(kept.pk, other.pk, 2)])
        other.refresh_from_db()
        self.assertEqual((other.stock, other.reserved), (24, 0))
        self.assert_stock(24, 6, 24)

    def test_partial_shipment_compares_original_quantities_and_names_the_parent(self):
        order = self.place(self.buyer, 7)
        ship_order_part(self.admin, order.pk, {order.lines.get().pk: 3}, uuid4(), revision=order.warehouse_revision)
        self.add(3)
        self.assert_review(self.preview())
        self.add(1)
        self.assert_review(self.preview())
        self.add(3)
        self.assert_review(self.preview(), order)
        self.check_lookup(self.shop, order.checkout_token, order)
        self.assert_stock(21, 4, 24, -3)
