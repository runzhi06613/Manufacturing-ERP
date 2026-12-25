from datetime import datetime, time, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.urls import reverse

from store.models import AuditEvent, CartItem, Order, OrderWindow, ProductCustomerOffer
from store.order_window import current_window, window_status
from store.services import checkout_direct, ship_order_part, transition_order
from store.tests.test_order_races_qa import _OrderFixture


class WindowTests(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(10)
        self.url = reverse("factory:order_window")
        self.staff = self.login(self.admin)
        self.payload = {"enabled": "on", "zone": "America/Los_Angeles", "opens": "08:00", "cutoff": "17:00", "revision": 0}

    def test_admin_only_with_revision_and_valid_hours(self):
        self.assertContains(self.staff.get(self.url), "当前全天接单")
        self.assertNotEqual(self.login(self.buyer).post(self.url, self.payload).status_code, 302)
        self.assertFalse(current_window().enabled)
        for changes in ({"cutoff": "08:00"}, {"zone": "not_a_zone"}, {"opens": "26:00"}):
            self.assertEqual(self.staff.post(self.url, {**self.payload, **changes}).status_code, 400)
        self.assertRedirects(self.staff.post(self.url, self.payload), self.url)
        self.assertEqual(self.staff.post(self.url, {**self.payload, "opens": "10:00"}).status_code, 409)
        self.assertEqual(current_window().opens, time(8))
        self.assertEqual(AuditEvent.objects.filter(target_type="orderwindow").count(), 1)
        self.assertContains(self.login(self.buyer).get(reverse("shop:catalog")), "17:00")
        self.assertRedirects(self.staff.post(self.url, {**self.payload, "enabled": "", "revision": 1}), self.url)
        self.assertFalse(current_window().enabled)

    def test_daylight_saving_and_overnight(self):
        window = OrderWindow(enabled=True, opens=time(8), cutoff=time(17))
        for month, shift in ((1,8), (7,7)):
            for hr, expected in ((7,False),(8,True),(16,True),(17,False)):
                now = datetime(2026, month, 1, (hr+shift)%24, tzinfo=timezone.utc)
                self.assertEqual(window_status(window, now)[0], expected)
        window.opens, window.cutoff = time(22), time(4)
        for hr, expected in ((21,False),(22,True),(1,True),(4,False)):
            now = datetime(2026, 1, 1, (hr+8)%24, tzinfo=timezone.utc)
            self.assertEqual(window_status(window, now)[0], expected)

    def test_cutoff_blocks_new_orders_not_replay_or_cart(self):
        one = self.review(self.buyer, 1)
        done = self.confirm(self.buyer, one)
        next_cart = self.review(self.customer("another-shop"), 2)
        new_customer = self.customers.user_set.get(username="another-shop")
        submit = self.confirm(new_customer, next_cart)
        self.staff.post(self.url, self.payload)
        import store.order_window as window
        cutoff = datetime(2026, 7, 8, 0, tzinfo=timezone.utc)
        with patch.object(window, "window_status", side_effect=lambda w: window_status(w, cutoff.replace(hour=23, minute=59, second=59))):
            self.assertEqual(done().status_code, 200)
        with patch.object(window, "window_status", side_effect=lambda w: window_status(w, cutoff)):
            self.assertEqual(done().status_code, 200)
            self.assertContains(submit(), "当前暂停接单", status_code=409)
            with self.assertRaisesMessage(ValidationError, "当前暂停接单"):
                checkout_direct(new_customer, self.product.pk, 1, self.product.price, uuid4(), sku=self.product.sku,
                                asin=self.product.asin, variant_label=self.product.variant_label)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(CartItem.objects.get().quantity, 2)
        self.assert_stock(10,1,10)


class TransferTests(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.product.taxable = True
        self.product.sales_tax_rate = Decimal("8.250")
        self.product.save()
        self.receive(10)
        self.other = self.customer("second-store")
        for user in [self.buyer, self.other]:
            user.first_name = "同名门店"
            user.save(update_fields=["first_name"])
        self.offer = ProductCustomerOffer.objects.create(customer=self.other, product=self.product, price="3.00")
        self.reviewed = self.review(self.buyer, 2)
        self.assertEqual(self.confirm(self.buyer, self.reviewed)().status_code, 200)
        self.order = Order.objects.get()
        self.url = reverse("factory:order_transfer", args=[self.order.pk])
        self.staff = self.login(self.admin)
        self.data = {"target": self.other.pk, "revision": self.order.warehouse_revision}

    def preview(self):
        response = self.staff.post(self.url, self.data)
        self.assertContains(response, "second-store")
        self.assertContains(response, "同名门店")
        return {**self.data, "quote": response.context["quote"], "login": self.other.username, "confirm": "1"}

    def test_signed_transfer_price_visibility_tax_and_replay(self):
        Order.objects.update(warehouse_note="A", delivery_note="B", delivery_phone="C", delivery_address="D", finance_note="E")
        self.order.lines.update(warehouse_note="internal")
        self.assertContains(self.staff.get(reverse("factory:order_detail", args=[self.order.pk])), self.url)
        self.assertContains(self.staff.get(self.url), "second-store")
        data = self.preview()
        for changes in [{"login": self.buyer.username}, {"quote": "stale"}]:
            self.assertEqual(self.staff.post(self.url, {**data, **changes}).status_code, 409)
        self.assertEqual(Order.objects.get().customer, self.buyer)
        self.assertEqual(self.staff.post(self.url, data).status_code, 302)
        self.assertEqual(self.staff.post(self.url, data).status_code, 409)
        self.order.refresh_from_db()
        self.assertEqual(self.order.customer, self.other)
        self.assertEqual((self.order.total, self.order.tax_amount), (Decimal("6.50"), Decimal("0.50")))
        self.assertEqual(self.order.lines.get().warehouse_note, "")
        for key in ("warehouse_note","delivery_note","delivery_phone","delivery_address","finance_note"):
            self.assertEqual(getattr(self.order,key), "")
        detail = reverse("shop:order_detail",args=[self.order.pk])
        self.assertEqual(self.login(self.buyer).get(detail).status_code, 404)
        self.assertContains(self.login(self.other).get(detail), "6.50")
        self.assertEqual(self.confirm(self.buyer, self.reviewed)().status_code,409)
        with self.assertRaisesMessage(ValidationError, "结算已处理"):
            checkout_direct(self.buyer,self.product.pk,2,self.product.price,self.reviewed[1],sku=self.product.sku,
                            asin=self.product.asin,variant_label=self.product.variant_label)
        self.assertEqual(Order.objects.count(),1)
        self.assertEqual(AuditEvent.objects.filter(target_type="order").count(),1)
        self.assert_stock(10,2,10)

    def test_permission_price_and_shipping_conflict(self):
        data = self.preview()
        self.assertNotEqual(self.login(self.buyer).post(self.url, data).status_code, 200)
        ProductCustomerOffer.objects.update(price="4.00")
        self.assertEqual(self.staff.post(self.url, data).status_code,409)
        ProductCustomerOffer.objects.update(visibility="hidden")
        self.assertEqual(self.staff.post(self.url, self.data).status_code,409)
        ProductCustomerOffer.objects.update(visibility="visible")
        data = self.preview()
        transition_order(self.admin,self.order.pk,"transit",revision=0)
        self.assertEqual(self.staff.post(self.url, data).status_code,409)
        self.assertEqual(Order.objects.get().customer,self.buyer)
        self.assert_stock(8,0,10,-2)

    def test_split_prevents_cross_customer_order_history(self):
        ship_order_part(self.admin,self.order.pk,{self.order.lines.get().pk:1},uuid4(),revision=0)
        self.order.refresh_from_db()
        self.data["revision"] = self.order.warehouse_revision
        self.assertEqual(self.staff.post(self.url,self.data).status_code,409)
        self.assertFalse(Order.objects.exclude(customer=self.buyer).exists())
        self.assert_stock(9,1,10,-1)
