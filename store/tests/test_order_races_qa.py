"""PostgreSQL order races through authenticated Django views, on the Django test DB.

Run with manage.py test store.tests.test_order_races_qa. There is no external HTTP
target. Every participant logs in before the race and has a separate client.
"""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from functools import partial
from threading import Barrier
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, connections
from django.db.models import Sum
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import MAX_QUANTITY, CartItem, Order, OrderEvent, OrderLine, Product, ProductGroup, StockMovement
from store.services import change_stock


User = get_user_model()
Event = OrderEvent.Kind
Move = StockMovement.Kind
Status = Order.Status


@override_settings(
    ERP_SEPARATE_WORKSPACE_SESSIONS=True,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class _OrderFixture(TransactionTestCase):
    def setUp(self):
        self.assertEqual(connection.vendor, "postgresql", "These tests require PostgreSQL row locks")
        self.password = uuid4().hex
        self.admin = User.objects.create_superuser("qa-stock-manager", password=self.password)
        self.customers, _ = Group.objects.get_or_create(name=CUSTOMER_GROUP)
        self.buyer = self.customer("qa-shop")
        self.product = Product.objects.create(
            group=ProductGroup.objects.create(name="并发测试纸杯", asin="QARACE0001"),
            name="并发测试纸杯", sku="QA-RACE-A", price=Decimal("2.50"), is_listed=True,
        )

    def customer(self, name):
        user = User.objects.create_user(name, password=self.password)
        user.groups.add(self.customers)
        return user

    def login(self, user):
        portal = "factory" if user.is_superuser else "shop"
        client = Client(enforce_csrf_checks=True)
        path = reverse(portal + "_login")
        cookie = f"{settings.CSRF_COOKIE_NAME}_{portal}"
        self.assertEqual(client.get(path).status_code, 200)
        response = client.post(path, {
            "username": user.username, "password": self.password,
            "csrfmiddlewaretoken": client.cookies[cookie].value,
        })
        self.assertEqual(response.status_code, 302)
        client.defaults["HTTP_X_CSRFTOKEN"] = client.cookies[cookie].value
        return client

    def receive(self, quantity):
        # Start at zero, with a real opening receipt in the physical inventory ledger.
        change_stock(self.admin, self.product.pk, Move.RECEIPT, quantity, token=uuid4())

    def review(self, user, quantity):
        browser = self.login(user)
        added = browser.post(reverse("shop:live_cart"), {"product": self.product.pk, "delta": quantity},
                             headers={"Idempotency-Key": str(uuid4())})
        self.assertEqual(added.status_code, 200)
        page = browser.post(reverse("shop:checkout"), {
            "selected": [self.product.pk], "cart_revision": added.json()["revision"],
        })
        self.assertEqual(page.status_code, 200)
        return page.context["quote"], page.context["token"]

    def confirm(self, user, review):
        quote, token = review
        return partial(self.login(user).post, reverse("shop:checkout_confirm"), {"quote": quote},
                       headers={"Idempotency-Key": token, "Accept": "application/json"})

    def place(self, user, quantity):
        review = self.review(user, quantity)
        result = self.confirm(user, review)()
        self.assertEqual(result.status_code, 200)
        order = Order.objects.get(customer=user, checkout_token=review[1])
        self.assertEqual(result.json()["order"], order.number)
        return order

    def cancel(self, order):
        browser = self.login(order.customer)
        url = reverse("shop:order_cancel", args=[order.pk])
        return partial(browser.post, url, {"note": "客户取消", "revision": order.warehouse_revision})

    def ship(self, order):
        url = reverse("factory:order_action", args=[order.pk, "transit"])
        return partial(self.login(self.admin).post, url, {"note": "整单发货"})

    def undo(self, order, event):
        return partial(self.login(self.admin).post, reverse("factory:order_cancel_shipment", args=[order.pk]),
                       {"shipment_event": event.pk, "note": "撤回发货"})

    def assert_stock(self, stock, reserved, *deltas):
        product = self.product
        product.refresh_from_db()
        self.assertEqual((product.stock, product.reserved), (stock, reserved))
        # available_stock clamps at zero, so verify the raw delta as well.
        self.assertGreaterEqual(product.stock - product.reserved, 0)
        self.assertEqual(product.available_stock, stock - reserved)
        pending = OrderLine.objects.filter(product=product, order__status=Status.PENDING)
        self.assertEqual(pending.aggregate(units=Sum("quantity"))["units"] or 0, reserved)
        rows = list(product.stock_movements.select_related("shipment_event").order_by("pk"))
        self.assertEqual([r.quantity_delta for r in rows], list(deltas))
        balance = 0
        for i, row in enumerate(rows):
            balance += row.quantity_delta
            self.assertGreaterEqual(balance, 0)
            self.assertEqual(row.balance_after, balance)
            self.assertEqual(row.actor_id, self.admin.pk)
            if i == 0:
                self.assertEqual(row.kind, Move.RECEIPT)
                self.assertIsNone(row.order_id)
            else:
                kind, event = (Move.SHIPMENT, Event.TRANSIT) if row.quantity_delta < 0 else (Move.UNSHIP, Event.UNSHIP)
                self.assertEqual(row.kind, kind)
                self.assertIsNotNone(row.shipment_event_id)
                if row.order.status == Status.DISPATCHED and kind == Move.SHIPMENT:
                    event = Event.DISPATCHED
                self.assertEqual((row.shipment_event.order_id, row.shipment_event.kind), (row.order_id, event))
        self.assertEqual(balance, product.stock)
        client = self.login(self.buyer)
        bounds = client.get(reverse("shop:live_cart"), {"bounds": self.product.pk}).json()["bounds"]
        self.assertEqual(bounds[str(self.product.pk)], MAX_QUANTITY if stock > reserved else 0)

    def assert_order(self, order, status, units, *events):
        order.refresh_from_db()
        self.assertEqual(order.status, status)
        self.assertEqual(order.total, self.product.price * units)
        self.assertEqual(order.lines.get().quantity, units)
        self.assertEqual(list(order.events.order_by("pk").values_list("kind", "actor_id")), [
            (kind, order.customer_id if kind in (Event.SUBMITTED, Event.CANCELLED) else self.admin.pk)
            for kind in events
        ])
        for actor, route in ((order.customer, "shop:order_detail_updates"), (self.admin, "factory:order_detail")):
            page = self.login(actor).get(reverse(route, args=[order.pk]))
            self.assertContains(page, order.number)
            shown = page.context["order"]
            self.assertEqual((shown.status, shown.total), (status, order.total))
            if route.startswith("shop:"):
                link = reverse("shop:order_cancel", args=[order.pk])
                self.assertEqual(f'href="{link}"'.encode() in page.content, status == Status.PENDING)


class OrderRaceTests(_OrderFixture):
    def race(self, model, *posts):
        """Release HTTP requests immediately before they contend on the same table.

        A barrier at the start of the test could leave the SQL completely serial.
        Here the real SQL, row locks and transaction boundaries stay in place.
        """
        gate = Barrier(len(posts), timeout=12)

        def send(post):
            db = connections["default"]
            table = db.ops.quote_name(model._meta.db_table)
            pid = None

            def align(execute, sql, params, many, context):
                nonlocal pid
                if pid is None and "FOR UPDATE" in sql and f"FROM {table} " in sql:
                    self.assertTrue(db.in_atomic_block)
                    with db.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '8s'")
                        cursor.execute("SET LOCAL statement_timeout = '15s'")
                        cursor.execute("SELECT pg_backend_pid()")
                        pid = cursor.fetchone()[0]
                    gate.wait()
                return execute(sql, params, many, context)

            try:
                with db.execute_wrapper(align):
                    response = post()
                self.assertIsNotNone(pid, f"Missing FOR UPDATE on {table}, status {response.status_code}")
                return pid, response
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(posts)) as pool:
            results = list(pool.map(send, posts, timeout=40))
        self.assertEqual(len({pid for pid, _ in results}), len(posts))
        return [response for _, response in results]

    def test_four_buyers_one_unit(self):
        self.receive(1)
        buyers = [self.buyer, *(self.customer(f"qa-store-{i}") for i in range(3))]
        posts = [self.confirm(buyer, self.review(buyer, 1)) for buyer in buyers]
        results = self.race(Product, *posts)
        self.assertCountEqual([r.status_code for r in results], [200, 409, 409, 409])
        order = Order.objects.get()
        winner = next(i for i, r in enumerate(results) if r.status_code == 200)
        self.assertEqual(order.customer_id, buyers[winner].pk)
        self.assertEqual(results[winner].json()["order"], order.number)
        self.assertCountEqual(list(CartItem.objects.values_list("customer_id", "quantity")),
                              [(u.pk, 1) for u in buyers if u.pk != order.customer_id])
        self.assert_order(order, Status.PENDING, 1, Event.SUBMITTED)
        self.assert_stock(1, 1, 1)

    def test_same_checkout_key_and_lost_reply_replay(self):
        self.receive(8)
        review = self.review(self.buyer, 2)
        results = self.race(User, *(self.confirm(self.buyer, review) for _ in range(4)))
        # Simulate a response lost after commit, using a fresh client and the original quote.
        results.append(self.confirm(self.buyer, review)())
        order = Order.objects.get()
        for response in results:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"order": order.number, "url": reverse("shop:receipt", args=[order.pk])})
        self.assertEqual(str(order.checkout_token), review[1])
        self.assertFalse(CartItem.objects.exists())
        self.assert_order(order, Status.PENDING, 2, Event.SUBMITTED)
        self.assert_stock(8, 2, 8)

    def test_duplicate_cancel_keeps_other_reservations(self):
        self.receive(10)
        order = self.place(self.buyer, 3)
        other = self.place(self.customer("qa-other"), 4)
        self.assert_stock(10, 7, 10)
        results = self.race(Order, *(self.cancel(order) for _ in range(3)))
        for response in results:
            self.assertRedirects(response, reverse("shop:order_detail", args=[order.pk]), fetch_redirect_response=False)
        self.assert_order(order, Status.CANCELLED, 3, Event.SUBMITTED, Event.CANCELLED)
        self.assert_order(other, Status.PENDING, 4, Event.SUBMITTED)
        self.assert_stock(10, 4, 10)

    def test_customer_cancel_versus_factory_ship(self):
        self.receive(8)
        order = self.place(self.buyer, 3)
        cancel, ship = self.race(Order, self.cancel(order), self.ship(order))
        self.assertRedirects(cancel, reverse("shop:order_detail", args=[order.pk]), fetch_redirect_response=False)
        order.refresh_from_db()
        self.assertEqual(Order.objects.count(), 1)
        if order.status == Status.CANCELLED:
            self.assertEqual(ship.status_code, 200)
            self.assertTrue(ship.context["form"].non_field_errors())
            self.assert_order(order, Status.CANCELLED, 3, Event.SUBMITTED, Event.CANCELLED)
            self.assert_stock(8, 0, 8)
        else:
            self.assertRedirects(ship, reverse("factory:order_detail", args=[order.pk]), fetch_redirect_response=False)
            self.assert_order(order, Status.TRANSIT, 3, Event.SUBMITTED, Event.TRANSIT)
            self.assertEqual(order.stock_movements.get().quantity_delta, -3)
            self.assert_stock(5, 0, 8, -3)

    def test_same_partial_shipment_and_cancel_remainder(self):
        self.receive(10)
        order = self.place(self.buyer, 7)
        url = reverse("factory:order_ship_part", args=[order.pk])
        data = {"token": str(uuid4()), "revision": order.warehouse_revision,
                f"ship_qty_{order.lines.get().pk}": 3, "note": "第一批"}
        results = self.race(Order, *(partial(self.login(self.admin).post, url, data) for _ in range(2)))
        self.assertEqual(Order.objects.count(), 2)
        child = order.shipment_splits.get().shipped_order
        for response in results:
            self.assertRedirects(response, reverse("factory:order_detail", args=[child.pk]), fetch_redirect_response=False)
        self.assert_order(child, Status.TRANSIT, 3, Event.TRANSIT)
        self.assert_order(order, Status.PENDING, 4, Event.SUBMITTED)
        self.assertEqual(child.stock_movements.get().quantity_delta, -3)
        self.assert_stock(7, 4, 10, -3)
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assert_order(order, Status.CANCELLED, 4, Event.SUBMITTED, Event.CANCELLED)
        self.assert_order(child, Status.TRANSIT, 3, Event.TRANSIT)
        self.assert_stock(7, 0, 10, -3)

    def test_duplicate_whole_ship_and_duplicate_reversal(self):
        self.receive(8)
        order = self.place(self.buyer, 3)
        results = self.race(Order, self.ship(order), self.ship(order))
        self.assertEqual([r.status_code for r in results], [302, 302])
        self.assert_order(order, Status.TRANSIT, 3, Event.SUBMITTED, Event.TRANSIT)
        self.assert_stock(5, 0, 8, -3)
        event = order.events.get(kind=Event.TRANSIT)
        results = self.race(Order, self.undo(order, event), self.undo(order, event))
        self.assertEqual([r.status_code for r in results], [302, 302])
        self.assert_order(order, Status.PENDING, 3, Event.SUBMITTED, Event.TRANSIT, Event.UNSHIP)
        self.assert_stock(8, 3, 8, -3, 3)
        self.assertEqual(self.cancel(order)().status_code, 302)
        self.assert_order(order, Status.CANCELLED, 3, Event.SUBMITTED, Event.TRANSIT, Event.UNSHIP, Event.CANCELLED)
        self.assert_stock(8, 0, 8, -3, 3)


class ShipmentReplayRegression(_OrderFixture):
    def test_stale_whole_shipment_after_reversal(self):
        """An old network retry must not re-ship an explicitly reversed order."""
        self.receive(8)
        order = self.place(self.buyer, 3)
        old_request = self.ship(order)
        self.assertEqual(old_request().status_code, 302)
        event = order.events.get(kind=Event.TRANSIT)
        self.assertEqual(self.undo(order, event)().status_code, 302)
        self.assert_stock(8, 3, 8, -3, 3)
        replay = old_request()
        self.assertIn(replay.status_code, (200, 302, 409))
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(
            (order.status, self.product.stock, self.product.reserved,
             list(order.stock_movements.order_by("pk").values_list("quantity_delta", flat=True))),
            (Status.PENDING, 8, 3, [-3, 3]),
            "A stale whole-order shipment POST was replayed after the warehouse reversed it.",
        )
        self.assert_order(order, Status.PENDING, 3, Event.SUBMITTED, Event.TRANSIT, Event.UNSHIP)
        self.assert_stock(8, 3, 8, -3, 3)
