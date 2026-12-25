"""请假设用户会手抖连点 5 次、会在弱网下狂刷页面、两个管理员会同时改同一张单，站在搞破坏的角度给我出用例。

Run with python scripts/order_qa.py store.tests.test_order_destruction_qa.
Authenticated requests go to Django's test handler only. No production HTTP target.
"""
from copy import deepcopy
from functools import partial

from django.test import Client
from django.urls import reverse

from store.models import AuditEvent, CartItem, Order, OrderEvent
from . import test_order_races_qa as rq


Status = Order.Status
Event = OrderEvent.Kind


class OrderDestructionTests(rq._OrderFixture):
    race = rq.OrderRaceTests.race

    def five_clicks(self, model, request):
        """Separate thread-safe clients carrying the same session, CSRF and POST."""
        browser = request.func.__self__
        requests = []
        for _ in range(5):
            tab = Client(enforce_csrf_checks=True, **browser.defaults)
            tab.cookies = deepcopy(browser.cookies)
            requests.append(partial(tab.post, *request.args, **request.keywords))
        return self.race(model, *requests)

    def test_five_clicks_on_checkout(self):
        self.receive(8)
        review = self.review(self.buyer, 3)
        responses = self.five_clicks(rq.User, self.confirm(self.buyer, review))
        order = Order.objects.get()
        receipt = reverse("shop:receipt", args=[order.pk])
        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"order": order.number, "url": receipt})
        self.assertEqual(str(order.checkout_token), review[1])
        self.assertFalse(CartItem.objects.exists())
        self.assert_order(order, Status.PENDING, 3, Event.SUBMITTED)
        self.assert_stock(8, 3, 8)

    def test_five_clicks_on_cancel_preserve_second_buyer(self):
        self.receive(8)
        first = self.place(self.buyer, 3)
        second = self.place(self.customer("qa-second-store"), 5)
        self.assert_stock(8, 8, 8)
        for response in self.five_clicks(Order, self.cancel(first)):
            self.assertRedirects(response, reverse("shop:order_detail", args=[first.pk]),
                                 fetch_redirect_response=False)
        self.assert_order(first, Status.CANCELLED, 3, Event.SUBMITTED, Event.CANCELLED)
        self.assert_order(second, Status.PENDING, 5, Event.SUBMITTED)
        self.assert_stock(8, 5, 8)

    def test_five_clicks_on_ship_then_five_on_undo(self):
        self.receive(8)
        order = self.place(self.buyer, 3)
        detail = reverse("factory:order_detail", args=[order.pk])
        for response in self.five_clicks(Order, self.ship(order)):
            self.assertRedirects(response, detail, fetch_redirect_response=False)
        self.assert_order(order, Status.TRANSIT, 3, Event.SUBMITTED, Event.TRANSIT)
        self.assert_stock(5, 0, 8, -3)
        shipment = order.events.get(kind=Event.TRANSIT)
        for response in self.five_clicks(Order, self.undo(order, shipment)):
            self.assertRedirects(response, detail, fetch_redirect_response=False)
        self.assert_order(order, Status.PENDING, 3, Event.SUBMITTED, Event.TRANSIT, Event.UNSHIP)
        self.assert_stock(8, 3, 8, -3, 3)

    def test_reply_lost_after_commit_then_reload_and_resubmit(self):
        self.receive(8)
        review = self.review(self.buyer, 3)
        confirm = self.confirm(self.buyer, review)
        confirm()  # Simulate a dropped response. The browser gets neither an order ID nor a receipt URL.
        order = Order.objects.get()
        buyer = self.login(self.buyer)
        factory = self.login(self.admin)
        receipt = reverse("shop:receipt", args=[order.pk])
        for attempt in range(5):
            with self.subTest(retry=attempt + 1):
                # GET on the POST target must not repeat a mutation. Resend the exact signed quote.
                self.assertEqual(buyer.get(reverse("shop:checkout_confirm")).status_code, 405)
                response = confirm()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"order": order.number, "url": receipt})
                self.assertContains(buyer.get(receipt), order.number)
                self.assertContains(buyer.get(reverse("shop:order_detail", args=[order.pk])), order.number)
                self.assertContains(factory.get(reverse("factory:order_detail", args=[order.pk])), order.number)
                self.assertEqual(Order.objects.count(), 1)
                self.assertFalse(CartItem.objects.exists())
                self.assert_order(order, Status.PENDING, 3, Event.SUBMITTED)
                self.assert_stock(8, 3, 8)

    def test_two_admins_edit_same_revision(self):
        self.receive(8)
        order = self.place(self.buyer, 3)
        revision = order.warehouse_revision
        edit = reverse("factory:order_edit", args=[order.pk])
        second = rq.User.objects.create_superuser("qa-second-manager", password=self.password)
        changes = [(self.admin, 1), (second, 6)]
        requests = []
        for actor, quantity in changes:
            browser = self.login(actor)
            page = browser.get(edit)
            self.assertEqual(page.status_code, 200)
            seen = page.context["form"]["revision"].value()
            self.assertEqual(seen, revision)
            requests.append(partial(browser.post, edit, {
                "revision": seen, "discount_amount": "0.00", "warehouse_note": actor.username,
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "1",
                "lines-0-sku": self.product.sku, "lines-0-quantity": quantity,
                "lines-0-unit_price": str(self.product.price),
            }))

        results = self.race(Order, *requests)
        codes = [result.status_code for result in results]
        self.assertCountEqual(codes, [302, 200])
        winner = codes.index(302)
        self.assertRedirects(results[winner], reverse("factory:order_detail", args=[order.pk]),
                             fetch_redirect_response=False)
        self.assertContains(results[1 - winner], "订单状态或内容已经变化")
        actor, quantity = changes[winner]
        self.assert_order(order, Status.PENDING, quantity, Event.SUBMITTED)
        self.assertEqual((order.warehouse_revision, order.warehouse_note), (revision + 1, actor.username))
        self.assert_stock(8, quantity, 8)
        audit = AuditEvent.objects.get(target_type="order", target_id=order.pk, action="update")
        self.assertEqual(audit.actor_id, actor.pk)
        self.assertEqual(audit.before["items"][0]["quantity"], "3")
        self.assertEqual(audit.after["items"][0]["quantity"], str(quantity))
        self.assertEqual(audit.after["warehouse_note"], actor.username)
