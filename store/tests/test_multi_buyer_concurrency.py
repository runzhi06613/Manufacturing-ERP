"""Run with python scripts/order_qa.py --runs 3 store.tests.test_multi_buyer_concurrency.

Use the real cart/checkout views, signed reviews, CSRF, sessions and PostgreSQL
row locks. Only Django test clients are used. Set QA_LOCK_RECORDS=1 to emit
non-sensitive, per-race results on stdout.
"""
import json
import os
from collections import Counter
from copy import deepcopy
from decimal import Decimal
from functools import partial
from uuid import uuid4

from django.test import Client
from django.urls import reverse

from store.models import CartItem, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.services import change_stock
from store.shared_stock import configure_stock_source
from . import test_order_races_qa as qa


class MultiBuyerConcurrencyTests(qa._OrderFixture):
    # Checks a distinct PostgreSQL backend PID per POST, a real atomic block
    # and arrival of every participant just before its first target row lock.
    race = qa.OrderRaceTests.race

    def _other_product(self):
        group = ProductGroup.objects.create(name="并发测试纸碗", asin="QARACE0002")
        return Product.objects.create(group=group, name=group.name, sku="QA-RACE-B",
                                      price=Decimal("4.75"), is_listed=True)

    def _review(self, client, basket, *, add=True):
        if add:
            for product, quantity in basket:
                response = client.post(reverse("shop:live_cart"), {"product": product.pk, "delta": quantity},
                                       headers={"Idempotency-Key": str(uuid4())})
                self.assertEqual(response.status_code, 200)
        cart = client.get(reverse("shop:live_cart")).json()
        self.assertCountEqual([(line["id"], line["quantity"]) for line in cart["lines"]],
                              [(str(product.pk), quantity) for product, quantity in basket])
        response = client.post(reverse("shop:checkout"), {
            "selected": [product.pk for product, _ in basket], "cart_revision": cart["revision"],
        })
        self.assertEqual(response.status_code, 200)
        return response.context["quote"], response.context["token"]

    @staticmethod
    def _submit(client, review):
        # Each concurrent click has its own thread-safe client but shares
        # the original purchaser's cookie, CSRF token and signed review.
        tab = Client(enforce_csrf_checks=True, **client.defaults)
        tab.cookies = deepcopy(client.cookies)
        return partial(tab.post, reverse("shop:checkout_confirm"), {"quote": review[0]},
                       headers={"Idempotency-Key": review[1], "Accept": "application/json"})

    def _compete(self, baskets, stock, winners, clicks=1):
        people = [self.buyer] + [self.customer(f"qa-store-{i}") for i in range(1, len(baskets))]
        clients = [self.login(person) for person in people]
        reviews = [self._review(client, basket) for client, basket in zip(clients, baskets)]
        self.assertEqual(len({token for _, token in reviews}), len(people))
        # All buyers had a valid quote before any order was placed.
        self.assertFalse(Order.objects.exists())
        for product, units in stock.items():
            product.refresh_from_db()
            self.assertEqual((product.stock, product.reserved), (units, 0))

        posts = [self._submit(client, review) for client, review in zip(clients, reviews) for _ in range(clicks)]
        # Simultaneous duplicate clicks on one account queue on the customer
        # row before reaching the product row. Synchronise at that earlier lock.
        responses = self.race(qa.User if clicks > 1 else Product, *posts)
        statuses = Counter(result.status_code for result in responses)
        self.assertEqual(statuses, Counter([200] * (winners * clicks) + [409] * ((len(people) - winners) * clicks)))
        self.assertEqual(Order.objects.count(), winners)
        self.assertEqual(OrderEvent.objects.count(), winners)
        self.assertEqual(StockMovement.objects.count(), len(stock))
        survivors, declined = [], []
        expected_cart, reserved = [], Counter()
        for i, (person, basket, review) in enumerate(zip(people, baskets, reviews)):
            replies = responses[i * clicks:(i + 1) * clicks]
            self.assertEqual(len({result.status_code for result in replies}), 1)
            if replies[0].status_code == 409:
                for reply in replies:
                    self.assertContains(reply, "当前无法按所选数量下单", status_code=409)
                self.assertFalse(Order.objects.filter(customer=person).exists())
                expected_cart.extend((person.pk, p.pk, n) for p, n in basket)
                declined.append((clients[i], review, person))
                continue
            order = Order.objects.get(customer=person)
            self.assertEqual(order.status, qa.Status.PENDING)
            self.assertEqual(str(order.checkout_token), review[1])
            self.assertEqual(order.total, sum(p.price * n for p, n in basket))
            self.assertCountEqual(order.lines.values_list("product_id", "quantity", "unit_price", "stock_source_id"),
                                  [(p.pk, n, p.price, p.stock_source_id) for p, n in basket])
            event = order.events.get()
            self.assertEqual((event.kind, event.actor_id), (qa.Event.SUBMITTED, person.pk))
            for reply in replies:
                self.assertEqual(reply.json(), {"order": order.number, "url": reverse("shop:receipt", args=[order.pk])})
            for product, quantity in basket:
                reserved[product.stock_source_id or product.pk] += quantity
            survivors.append(order)

        self.assertEqual(len(survivors), winners)
        self.assertCountEqual(CartItem.objects.values_list("customer_id", "product_id", "quantity"), expected_cart)
        balances = {}
        for product, original in stock.items():
            product.refresh_from_db()
            self.assertEqual((product.stock, product.reserved), (original, reserved[product.pk]))
            self.assertGreaterEqual(product.stock - product.reserved, 0)
            movement = product.stock_movements.get()
            self.assertEqual((movement.kind, movement.quantity_delta, movement.balance_after),
                             (qa.Move.RECEIPT, original, original))
            balances[product.sku] = [product.stock, product.reserved, product.available_stock]
        if os.getenv("QA_LOCK_RECORDS") == "1":
            print("LOCK_QA " + json.dumps({
                "case": self._testMethodName, "buyers": len(people), "connections": len(posts),
                "lock": "customer" if clicks > 1 else "product", "http_200": statuses[200],
                "http_409": statuses[409], "orders": len(survivors), "retained_cart_rows": len(expected_cart),
                "stock_reserved_available": balances,
            }), flush=True)
        return survivors, declined

    def test_five_buyers_last_one_then_cancel_and_reorder(self):
        self.receive(1)
        basket = [(self.product, 1)]
        (first,), declined = self._compete([basket] * 5, {self.product: 1}, 1)
        self.assert_stock(1, 1, 1)
        client, stale, second = declined[0]
        # Pressing confirm again while sold out must not create a second order.
        self.assertContains(self._submit(client, stale)(), "暂不可下单", status_code=409)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(self.cancel(first)().status_code, 302)
        self.assert_order(first, qa.Status.CANCELLED, 1, qa.Event.SUBMITTED, qa.Event.CANCELLED)
        self.assert_stock(1, 0, 1)
        fresh = self._review(client, basket, add=False)
        self.assertNotEqual(stale[1], fresh[1])
        self.assertEqual(self._submit(client, fresh)().status_code, 200)
        # A late retry of the original cancellation must not release the new reservation.
        self.assertEqual(self.cancel(first)().status_code, 302)
        self.assert_order(Order.objects.get(customer=second), qa.Status.PENDING, 1, qa.Event.SUBMITTED)
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(first.events.count(), 2)
        self.assertEqual(CartItem.objects.count(), 3)
        self.assert_stock(1, 1, 1)

    def test_ten_buyers_insufficient_for_whole_quantity(self):
        self.receive(7)
        self._compete([[(self.product, 3)]] * 10, {self.product: 7}, 2)
        self.assert_stock(7, 6, 7)

    def test_ten_buyers_enough_for_everyone(self):
        self.receive(10)
        self._compete([[(self.product, 1)]] * 10, {self.product: 10}, 10)
        self.assert_stock(10, 10, 10)

    def test_ten_buyers_shared_stock_two_prices(self):
        self.receive(3)
        link = self._other_product()
        configure_stock_source(self.admin, link.pk, self.product.pk, expected=None)
        link.refresh_from_db()
        baskets = [[(link if i % 2 else self.product, 1)] for i in range(10)]
        self._compete(baskets, {self.product: 3}, 3)
        link.refresh_from_db()
        self.assertEqual((link.stock, link.reserved, link.available_stock), (0, 0, 0))
        self.assertFalse(link.stock_movements.exists())

    def test_ten_buyers_multiline_rollback_in_opposite_cart_orders(self):
        self.receive(20)
        other = self._other_product()
        change_stock(self.admin, other.pk, qa.Move.RECEIPT, 1, token=uuid4())
        basket = [(self.product, 2), (other, 1)]
        self._compete([basket, basket[::-1]] * 5, {self.product: 20, other: 1}, 1)
        self.assert_stock(20, 2, 20)

    def test_five_buyers_five_clicks_each(self):
        self.receive(2)
        self._compete([[(self.product, 1)]] * 5, {self.product: 2}, 2, clicks=5)
        self.assert_stock(2, 2, 2)
