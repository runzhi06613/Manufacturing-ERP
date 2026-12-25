"""Full-order cancellation is distinct from undoing dispatch and partial delivery."""
from functools import partial

from django.urls import reverse
from django.utils import timezone

from . import test_order_races_qa as qa


class ShippedCancellationTests(qa._OrderFixture):
    race = qa.OrderRaceTests.race

    def setUp(self):
        super().setUp()
        self.receive(8)
        self.order = self.place(self.buyer, 3)
        self.assertEqual(self.ship(self.order)().status_code, 302)
        self.order.refresh_from_db()
        self.actor = self.login(self.admin)
        self.event = self.order.events.get(kind=qa.Event.TRANSIT)
        self.url = reverse("factory:order_cancel_shipped", args=[self.order.pk])
        self.detail = reverse("factory:order_detail", args=[self.order.pk])
        self.line = self.order.lines.get()
        self.field = f"returned_{self.line.pk}"
        self.payload = {
            "outcome": "cancelled", "revision": self.order.warehouse_revision, "shipment_id": self.event.pk,
            "note": "整单未签收，已复核入仓", "acknowledged": "on", self.field: 2,
        }

    def check_cancelled(self, returned):
        order = qa.Order.objects.get(pk=self.order.pk)
        self.assertEqual((order.status, order.warehouse_revision), (qa.Status.CANCELLED, 1))
        self.assertEqual((order.lines.get().quantity, order.total), (3, self.order.total))
        self.assertIsNone(order.fulfillment_close_due_at)
        receipt = order.delivery_receipt
        self.assertEqual((receipt.outcome, receipt.original_total, receipt.final_total), ("cancelled", order.total, 0))
        row = receipt.lines[0]
        self.assertEqual((row["received_quantity"], row["returned_quantity"], row["lost_quantity"]), (0, returned, 3-returned))
        self.assertEqual(order.events.filter(kind=qa.Event.CANCELLED).count(), 1)
        self.assertEqual(order.events.filter(kind=qa.Event.DELIVERY).count(), 1)
        product = self.product
        product.refresh_from_db()
        self.assertEqual((product.stock, product.reserved), (5+returned, 0))
        movements = list(product.stock_movements.order_by("pk").values_list("quantity_delta", "balance_after"))
        self.assertEqual(movements, [(8, 8), (-3, 5)] + ([(returned, 5+returned)] if returned else []))
        self.assertEqual(sum(delta for delta, _ in movements), product.stock)
        self.assertNotContains(self.actor.get(self.detail), self.url)
        live = self.login(self.buyer).get(reverse("shop:order_detail_updates", args=[order.pk]))
        self.assertEqual(live.context["order"].status, qa.Status.CANCELLED)

    def test_confirmation_is_read_only_and_rejects_bad_data(self):
        self.assertContains(self.actor.get(self.detail), self.url)
        page = self.actor.get(self.url)
        self.assertContains(page, 'name="outcome" value="cancelled"')
        self.assertTrue(page.context["form"].fields[self.field].required)
        self.assertIsNone(page.context["form"][self.field].value())
        self.assertEqual(self.login(self.buyer).post(self.url, self.payload).status_code, 403)
        for key in self.payload:
            data = self.payload.copy()
            del data[key]
            self.assertEqual(self.actor.post(self.url, data).status_code, 200, key)
        for change in ({"note": " "}, {"revision": 1}, {"shipment_id": self.event.pk+1},
                       {"outcome": "confirmed"}, {self.field: 4}, {self.field: -1}, {self.field: "1.5"},
                       {f"quantity_{self.line.pk}": [1, 0]}):
            self.assertEqual(self.actor.post(self.url, self.payload | change).status_code, 200, change)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, qa.Status.TRANSIT)
        self.assertFalse(hasattr(self.order, "delivery_receipt"))
        self.assert_stock(5, 0, 8, -3)

    def test_no_physical_returns_do_not_increase_available_stock(self):
        for _ in range(5):
            self.assertEqual(self.actor.post(self.url, self.payload | {self.field: 0}).status_code, 302)
        self.check_cancelled(0)

    def test_duplicate_cancellation_five_connections_restock_once(self):
        posts = [partial(self.login(self.admin).post, self.url, self.payload | {self.field: 3}) for _ in range(5)]
        self.assertEqual([r.status_code for r in self.race(qa.Order, *posts)], [302]*5)
        self.check_cancelled(3)

    def test_two_managers_declaring_different_returns_only_one_wins(self):
        second = qa.User.objects.create_superuser("other-warehouse", password=self.password)
        replies = self.race(qa.Order, partial(self.actor.post, self.url, self.payload),
                            partial(self.login(second).post, self.url, self.payload | {self.field: 1}))
        self.assertCountEqual([r.status_code for r in replies], [302, 200])
        self.check_cancelled(2 if replies[0].status_code == 302 else 1)

    def test_partial_return_then_replay_with_other_quantity(self):
        self.actor.post(self.url, self.payload)
        self.actor.post(self.url, self.payload | {self.field: 3})
        self.check_cancelled(2)

    def test_deadline_locks_even_if_close_worker_has_not_run_yet(self):
        qa.Order.objects.filter(pk=self.order.pk).update(fulfillment_close_due_at=timezone.now())
        self.assertNotContains(self.actor.get(self.detail), self.url)
        self.assertEqual(self.actor.post(self.url, self.payload).status_code, 302)
        self.assertFalse(self.order.events.filter(kind=qa.Event.CANCELLED).exists())
        self.assert_stock(5, 0, 8, -3)

    def test_physical_stock_source_changed_after_shipment(self):
        group = qa.ProductGroup.objects.create(name="单独库存", asin="QARACE0002")
        other = qa.Product.objects.create(group=group, sku="OTHER-OWNER", name="新库存来源",
                                          price=self.product.price, stock=9, is_listed=True)
        # Simulate an exceptional mapping change outside normal product administration.
        qa.Product.objects.filter(pk=self.product.pk).update(stock=0, stock_source=other)
        self.assertContains(self.actor.post(self.url, self.payload), "库存来源已变化")
        self.assertFalse(self.order.events.filter(kind=qa.Event.DELIVERY).exists())
        self.order.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((self.order.status, other.stock), (qa.Status.TRANSIT, 9))
        self.assertFalse(other.stock_movements.exists())

    def test_case_size_changed_after_shipment(self):
        qa.Product.objects.filter(pk=self.product.pk).update(sold_by_case=True, units_per_case=12)
        order = self.place(self.customer("cases"), 2)
        self.ship(order)()
        payload = {"revision": 0, "shipment_id": order.events.get(kind=qa.Event.TRANSIT).pk,
                   "outcome": "cancelled", "acknowledged": "on", "note": "未签收",
                   f"returned_{order.lines.get().pk}": 2}
        url = reverse("factory:order_cancel_shipped", args=[order.pk])
        qa.Product.objects.filter(pk=self.product.pk).update(units_per_case=24)
        self.assertContains(self.actor.post(url, payload), "库存单位已变化")
        self.assertFalse(order.events.filter(kind=qa.Event.DELIVERY).exists())
        self.assert_stock(3, 0, 8, -3, -2)
        qa.Product.objects.filter(pk=self.product.pk).update(units_per_case=12)
        self.assertEqual(self.actor.post(url, payload).status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)

    def test_shipment_help_routes_to_factory_workflow(self):
        from store.ai_guides import workflow_guide
        guide, _ = workflow_guide(self.admin, "货已发出，发货后如何修改或取消订单？")
        for text in ("修改订单", "取消订单", "退仓"):
            self.assertIn(text, guide)
