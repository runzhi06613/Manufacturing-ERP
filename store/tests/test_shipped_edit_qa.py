"""Post-dispatch changes through real Django views and PostgreSQL transactions."""
from datetime import timedelta
from decimal import Decimal
from functools import partial
from uuid import uuid4

from django.contrib.auth.models import Group
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import FINANCE_GROUP
from store.delivery_reconciliation import reconcile_delivery
from store.models import AuditEvent, Order, OrderEvent, Product, ProductGroup
from store.services import ship_order_part, transition_order
from store.shared_stock import configure_stock_source
from . import test_order_races_qa as qa


class ShippedEditTests(qa._OrderFixture):
    race = qa.OrderRaceTests.race

    def setUp(self):
        super().setUp()
        self.receive(10)
        self.product.refresh_from_db()
        self.factory = self.login(self.admin)

    def ship_fixture(self, *, weighed=False):
        if weighed:
            self.product.sold_by_case = self.product.price_per_pound = True
            self.product.weight_lb = Decimal("3.0")
            self.product.save()
        order = self.place(self.buyer, 2)
        if weighed:
            self.factory.post(reverse("factory:order_restock_weights", args=[order.pk]), {
                "revision": 0, f"weights_{order.lines.get().pk}": "2.5 3.25",
            })
            order.refresh_from_db()
        transition_order(self.admin, order.pk, "transit", revision=order.warehouse_revision)
        order.refresh_from_db()
        self.order = order
        self.shipment = order.events.get(kind=OrderEvent.Kind.TRANSIT)
        self.url = reverse("factory:order_edit_shipped", args=[order.pk])
        self.detail = reverse("factory:order_detail", args=[order.pk])
        self.pending = reverse("factory:order_edit", args=[order.pk])
        self.audit = AuditEvent.objects.filter(target_type="order", target_id=order.pk)
        self.due = order.fulfillment_close_due_at
        self.payload = {
            "revision": order.warehouse_revision, "shipment_id": self.shipment.pk, "reason": "客户电话更正",
            "acknowledged": "on", "discount_amount": "0.00", "delivery_address": "新地址",
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 1,
            "lines-0-sku": self.product.sku, "lines-0-quantity": 2, "lines-0-unit_price": "2.50",
        }

    def post(self, **changes):
        return self.factory.post(self.url, {**self.payload, **changes})

    def check(self, status, revision, stock, reserved, *movement):
        self.order.refresh_from_db()
        self.assertEqual((self.order.status, self.order.warehouse_revision), (status, revision))
        self.assert_stock(stock, reserved, 10, -2, *movement)

    def test_reprice_in_place_keeps_deadline_stock_and_tax_snapshot(self):
        self.product.taxable = True
        self.product.sales_tax_rate = Decimal("10.000")
        self.product.save()
        self.ship_fixture()
        Product.objects.filter(pk=self.product.pk).update(sales_tax_rate=Decimal("25.000"))
        self.assertContains(self.factory.get(self.detail), self.url)
        page = self.factory.get(self.url)
        self.assertContains(page, f'name="shipment_id" value="{self.shipment.pk}"')
        for field in ("reason", "acknowledged", "returned_to_stock"):
            self.assertContains(page, f'name="{field}"')
        data = {"lines-0-unit_price": "10", "discount_amount": "1.50", "lines-0-warehouse_note": "放顶层"}
        self.assertContains(self.post(**data), "请在订单详情的打折入口")
        self.check(qa.Status.TRANSIT, 0, 8, 0)
        data["discount_amount"] = "0"
        self.assertRedirects(self.post(**data), self.detail, fetch_redirect_response=False)
        self.assertContains(self.post(**data), "订单状态或内容已经变化")
        self.check(qa.Status.TRANSIT, 1, 8, 0)
        line = self.order.lines.get()
        self.assertEqual((line.tax_rate, self.order.tax_amount, self.order.total), (10, Decimal("2.00"), Decimal("22.00")))
        self.assertEqual((self.order.delivery_address, line.warehouse_note), ("新地址", "放顶层"))
        self.assertEqual(self.order.fulfillment_close_due_at, self.due)
        self.assertEqual(self.order.events.count(), 2)
        audit = self.audit.get()
        self.assertEqual(audit.after["reason"], self.payload["reason"])
        self.assertEqual(audit.after["shipment_id"], self.shipment.pk)
        self.assertEqual((audit.before["total"], audit.after["total"]), ("5.50", "22.00"))
        self.assertContains(self.login(self.buyer).get(reverse("shop:order_detail_updates", args=[self.order.pk])),
                            "22.00")

    def test_unconfirmed_wrong_shipment_csrf_and_unauthorized_denied(self):
        self.ship_fixture()
        for fields in [{"reason": " "}, {"acknowledged": ""}, {"shipment_id": self.shipment.pk + 1},
                       {"revision": ""}, {"returned_to_stock": "on"}, {"lines-0-quantity": 1}]:
            self.assertEqual(self.post(**fields).status_code, 200)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.url, self.payload).status_code, 403)
        finance = qa.User.objects.create_user("qa-finance")
        finance.groups.add(Group.objects.get_or_create(name=FINANCE_GROUP)[0])
        with override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False):
            for user in (self.buyer, finance):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self.client.post(self.url, self.payload).status_code, 403)
        self.check(qa.Status.TRANSIT, 0, 8, 0)
        self.assertFalse(self.audit.exists())

    def test_full_return_rollback_retry_reship_stale_form(self):
        self.ship_fixture()
        for fields in [{"lines-0-quantity": 11}, {"lines-0-quantity": 1, "discount_amount": 9},
                       {"lines-0-sku": "MISSING"}]:
            self.assertEqual(self.post(returned_to_stock="on", **fields).status_code, 200)
            self.check(qa.Status.TRANSIT, 0, 8, 0)
            self.assertEqual(self.order.fulfillment_close_due_at, self.due)
            self.assertFalse(self.order.events.filter(kind=qa.Event.UNSHIP).exists())
            self.assertFalse(self.audit.exists())
        changes = {"lines-0-quantity": 5, "returned_to_stock": "on"}
        for _ in range(5):
            self.assertRedirects(self.post(**changes), self.detail, fetch_redirect_response=False)
        self.check(qa.Status.PENDING, 2, 10, 5, 2)
        self.assertIsNone(self.order.fulfillment_close_due_at)
        self.assertEqual(self.order.lines.get().quantity, 5)
        self.assertEqual(self.audit.count(), 1)
        self.assertTrue(self.audit.get().after["returned_to_stock"])
        pending = self.factory.get(self.pending)
        self.assertEqual(pending.status_code, 200)
        transfer = reverse("factory:order_transfer", args=[self.order.pk])
        self.assertNotContains(pending, transfer)
        self.assertNotContains(self.factory.get(self.detail), transfer)
        self.assertEqual(self.factory.post(self.pending, {**self.payload, "revision": 2}).status_code, 302)
        self.check(qa.Status.PENDING, 3, 10, 2, 2)
        transition_order(self.admin, self.order.pk, "transit", revision=3)
        self.assertContains(self.post(revision=3, **changes), "发货记录已变化")
        self.check(qa.Status.TRANSIT, 3, 8, 0, 2, -2)
        self.assertGreater(self.order.fulfillment_close_due_at, self.due)

    def test_old_customer_cancel_page_cannot_cancel_revised_parcel(self):
        self.ship_fixture()
        url = reverse("shop:order_cancel", args=[self.order.pk])
        customer = self.login(self.buyer)
        self.assertEqual(self.post(**{"lines-0-quantity": 5, "returned_to_stock": "on"}).status_code, 302)
        for data in ({}, {"revision": 0}, {"revision": 1}, {"revision": ""}):
            self.assertEqual(customer.post(url, data).status_code, 302)
            self.check(qa.Status.PENDING, 2, 10, 5, 2)
        self.assertContains(customer.get(url), 'name="revision" value="2"')
        self.assertEqual(customer.post(url, {"revision": 2}).status_code, 302)
        self.check(qa.Status.CANCELLED, 2, 10, 0, 2)

    def test_stale_factory_actions_after_in_place_edit(self):
        self.ship_fixture()
        self.assertEqual(self.post(**{"lines-0-unit_price": "3.00"}).status_code, 302)
        cancel = reverse("factory:order_cancel_shipment", args=[self.order.pk])
        close = reverse("factory:order_action", args=[self.order.pk, "close"])
        self.factory.post(cancel, {"revision": 0, "shipment_event": self.shipment.pk, "note": "旧表单"})
        self.assertEqual(self.factory.post(close, {"revision": 0}).status_code, 200)
        self.check(qa.Status.TRANSIT, 1, 8, 0)
        self.assertEqual(self.order.total, Decimal("6.00"))

    def test_replacement_shared_source_is_reserved_once(self):
        self.ship_fixture()
        linked = Product.objects.create(group=ProductGroup.objects.create(name="新链接", asin="QASHIP0002"),
                                        name="新链接", sku="QA-ALT", price=Decimal("6.00"), is_listed=True)
        configure_stock_source(self.admin, linked.pk, self.product.pk, expected=None)
        fields = {"lines-0-sku": linked.sku, "lines-0-quantity": 5, "lines-0-unit_price": ""}
        self.assertContains(self.post(**fields), "须确认本单商品已全部在仓")
        self.assertEqual(self.post(**fields, returned_to_stock="on").status_code, 302)
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        linked.refresh_from_db()
        line = self.order.lines.get()
        self.assertEqual((line.product_id, line.stock_source_id, self.order.total), (linked.pk, self.product.pk, 30))
        self.assertEqual((self.product.stock, self.product.reserved, linked.stock, linked.reserved), (10, 5, 0, 0))
        transition_order(self.admin, self.order.pk, "transit", revision=self.order.warehouse_revision)
        self.product.refresh_from_db()
        self.assertEqual((self.product.stock, self.product.reserved), (5, 0))
        self.assertEqual(list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [10, -2, 2, -5])

    def test_weight_price_and_box_order(self):
        self.ship_fixture(weighed=True)
        fields = {"lines-0-unit_price": "4.00", "lines-0-case_weights": "2.500 3.25"}
        self.assertEqual(self.post(**fields).status_code, 302)
        self.check(qa.Status.TRANSIT, 2, 8, 0)
        self.assertEqual(self.order.total, 23)
        fields.update({"revision": 2, "lines-0-case_weights": "3.25 2.5"})
        self.assertContains(self.post(**fields), "须确认本单商品已全部在仓")
        self.assertEqual(self.post(**fields, returned_to_stock="on").status_code, 302)
        self.check(qa.Status.PENDING, 4, 10, 2, 2)
        self.assertEqual(self.order.lines.get().case_weights, ["3.25", "2.5"])

    def test_receipt_due_closed_and_split_child_protected(self):
        self.ship_fixture()
        for fields in ({"fulfillment_close_due_at": timezone.now() - timedelta(seconds=1)},
                       {"fulfillment_closed_at": timezone.now()}):
            Order.objects.filter(pk=self.order.pk).update(**fields)
            self.assertNotContains(self.factory.get(self.detail), self.url)
            self.assertEqual(self.post().status_code, 302)
            self.check(qa.Status.TRANSIT, 0, 8, 0)
            Order.objects.filter(pk=self.order.pk).update(fulfillment_close_due_at=self.due, fulfillment_closed_at=None)
        reconcile_delivery(self.admin, self.order.pk, shipment_id=self.shipment.pk, revision=0,
                           quantities={self.order.lines.get().pk: 2}, returned={}, received_boxes={})
        self.assertNotContains(self.factory.get(self.detail), self.url)
        self.assertEqual(self.post().status_code, 302)
        self.check(qa.Status.TRANSIT, 1, 8, 0)
        second = self.place(self.customer("qa-split"), 3)
        child = ship_order_part(self.admin, second.pk, {second.lines.get().pk: 1}, uuid4(), revision=0)
        path = reverse("factory:order_edit_shipped", args=[child.pk])
        self.assertContains(self.factory.get(reverse("factory:order_detail", args=[child.pk])), path)
        self.assertNotContains(self.factory.get(path), "data-add-line")
        child_data = {**self.payload, "revision": child.warehouse_revision,
                      "shipment_id": child.events.get(kind=qa.Event.TRANSIT).pk, "lines-0-unit_price": "4.50"}
        self.assertEqual(self.factory.post(path, {**child_data, "returned_to_stock": "on"}).status_code, 200)
        self.assertEqual(self.factory.post(path, {**child_data, "lines-0-quantity": 1}).status_code, 302)
        child.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((child.total, child.status, second.total), (Decimal("4.50"), qa.Status.TRANSIT, 5))
        self.assert_stock(7, 2, 10, -2, -1)

    def test_two_operators_compete_on_same_shipment(self):
        self.ship_fixture()
        second = qa.User.objects.create_superuser("qa-second", password=self.password)
        results = self.race(Order, *[
            partial(self.login(user).post, self.url, {**self.payload, "lines-0-quantity": count,
                                                       "returned_to_stock": "on"})
            for user, count in ((self.admin, 1), (second, 4))
        ])
        self.assertCountEqual([r.status_code for r in results], [200, 302])
        winner = [r.status_code for r in results].index(302)
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual((self.order.status, self.order.warehouse_revision), (qa.Status.PENDING, 2))
        self.assertEqual((self.product.stock, self.product.reserved), (10, (1, 4)[winner]))
        self.assertEqual(self.order.lines.get().quantity, self.product.reserved)
        actor = (self.admin, second)[winner]
        self.assertEqual(self.audit.get().actor_id, actor.pk)
        self.assertEqual(self.order.events.get(kind=qa.Event.UNSHIP).actor_id, actor.pk)
        self.assertEqual(list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [10, -2, 2])

    def test_operator_reprice_vs_another_operator_cancel(self):
        self.ship_fixture()
        second = qa.User.objects.create_superuser("qa-second", password=self.password)
        cancel_url = reverse("factory:order_cancel_shipped", args=[self.order.pk])
        cancel_data = {
            "shipment_id": self.shipment.pk, "revision": 0, "outcome": "cancelled",
            f"returned_{self.order.lines.get().pk}": 2, "note": "整单退仓", "acknowledged": "on",
        }
        edit, cancel = self.race(
            Order,
            partial(self.factory.post, self.url, {**self.payload, "lines-0-unit_price": "4.00"}),
            partial(self.login(second).post, cancel_url, cancel_data),
        )
        self.assertCountEqual([edit.status_code, cancel.status_code], [200, 302])
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.order.warehouse_revision, 1)
        if edit.status_code == 302:
            self.assertEqual(self.audit.get().actor_id, self.admin.pk)
            self.assertEqual((self.order.status, self.order.total), (qa.Status.TRANSIT, 8))
            self.assertFalse(hasattr(self.order, "delivery_receipt"))
            self.assert_stock(8, 0, 10, -2)
        else:
            self.assertEqual(self.audit.get().actor_id, second.pk)
            self.assertEqual((self.order.status, self.order.total), (qa.Status.CANCELLED, 5))
            self.assertEqual(self.order.delivery_receipt.final_total, 0)
            self.assertEqual((self.product.stock, self.product.reserved), (10, 0))
            self.assertEqual(list(self.product.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                             [10, -2, 2])

    def test_return_and_reallocate_vs_new_customer_claiming_last_stock(self):
        self.ship_fixture()
        other = self.customer("qa-new-buyer")
        fields = {**self.payload, "lines-0-quantity": 10, "returned_to_stock": "on"}
        edit, checkout = self.race(
            Product, partial(self.factory.post, self.url, fields), self.confirm(other, self.review(other, 8)),
        )
        if edit.status_code == 302:
            self.assertEqual(checkout.status_code, 409)
            self.check(qa.Status.PENDING, 2, 10, 10, 2)
            self.assertEqual(self.order.lines.get().quantity, 10)
            self.assertEqual(self.audit.count(), 1)
            self.assertFalse(Order.objects.filter(customer=other).exists())
        else:
            self.assertContains(edit, "没有足够的库存")
            self.assertEqual(checkout.status_code, 200)
            self.check(qa.Status.TRANSIT, 0, 8, 8)
            self.assertEqual(self.order.lines.get().quantity, 2)
            self.assertEqual(Order.objects.get(customer=other, status=qa.Status.PENDING).lines.get().quantity, 8)
            self.assertFalse(self.audit.exists())
            self.assertFalse(self.order.events.filter(kind=qa.Event.UNSHIP).exists())
