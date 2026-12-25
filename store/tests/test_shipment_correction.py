from datetime import timedelta
from functools import partial
from io import BytesIO
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.customer_statements import _balance_rows
from store.delivery_reconciliation import reconcile_delivery
from store.finance_reporting import receivables
from store.models import AuditEvent, Order, OrderEvent, Product, ProductGroup, StockMovement
from store.order_settlement import save_payment
from store.report_dates import BEIJING
from store.services import cancel_order_shipment, checkout_direct, snapshot_item, transition_order
from . import test_order_races_qa as qa


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class CorrectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_user("ship-worker")
        cls.buyer = users.create_user("ship-buyer")
        cls.finance_password = str(uuid4())
        cls.finance = users.create_user("ship-finance", password=cls.finance_password)
        for user, role in ((cls.buyer, CUSTOMER_GROUP), (cls.finance, FINANCE_GROUP), (cls.staff, WAREHOUSE_GROUP)):
            Group.objects.create(name=role).user_set.add(user)
        cls.goods = Product.objects.create(
            group=ProductGroup.objects.create(name="示例商品"), name="商品甲", sku="ITEM-ONE", stock=12,
            price=Decimal("5.00"), sold_by_case=True, is_listed=True, currency="USD",
        )
        StockMovement.objects.create(product=cls.goods, actor=cls.staff, kind=StockMovement.Kind.RECEIPT,
                                     quantity_delta=12, balance_after=12)

    def create_order(self, weight=False, extra=False):
        p = self.goods
        if weight:
            p.price_per_pound, p.weight_lb = True, Decimal("3.00")
            p.save()
        self.order = checkout_direct(self.buyer, p.pk, 4, p.price, uuid4(), currency=p.currency,
                                     sku=p.sku, asin=p.asin, variant_label=p.variant_label)
        if weight:
            row = self.order.lines.get()
            row.case_weights = ["2", "3", "3", "4"]
            row.save()
        if extra:
            alias = Product.objects.create(
                group=ProductGroup.objects.create(name="同库存"), sku="ITEM-TWO", name="商品乙",
                price=7, sold_by_case=True, stock_source=p, is_listed=True, currency="USD",
            )
            snapshot = snapshot_item(alias, quantity=2, price=7)
            snapshot.order = self.order
            snapshot.taxable = True
            snapshot.tax_rate = Decimal("10.000")
            snapshot.tax_amount = Decimal("1.40")
            snapshot.save()
            self.order.total += Decimal("15.40")
            self.order.tax_amount = Decimal("1.40")
            self.order.save()
            Product.objects.filter(pk=p.pk).update(reserved=6)
            self.extra = alias
        self.order = transition_order(self.staff, self.order.pk, "transit")
        self.ship = self.order.events.get(kind=OrderEvent.Kind.TRANSIT)
        self.url = reverse("factory:shipment_correction", args=[self.order.pk])
        self.client.force_login(self.staff)

    def stock(self, quantity):
        self.goods.refresh_from_db()
        self.assertEqual(self.goods.stock, quantity)
        total = 0
        for movement in self.goods.stock_movements.order_by("pk"):
            total += movement.quantity_delta
            self.assertEqual(total, movement.balance_after)
        self.assertEqual(total, quantity)

    def payload(self, **kwargs):
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        data = {**page.context["form"].initial, "reason": "修正实物差异", "acknowledged": "on"}
        for row in page.context["rows"]:
            data.update({row.add_prefix(k): v for k, v in row.initial.items() if k in row.fields})
        data.update({f"item-{self.goods.pk}-{key}": value for key, value in kwargs.items()})
        return data

    def post(self, data, code=302):
        response = self.client.post(self.url, data)
        self.order.refresh_from_db()
        self.assertEqual(response.status_code, code, response.content[:200])
        return response

    def receive(self, received=2, returned=1, boxes=None, second=False):
        row = self.order.lines.get(product=self.goods)
        counts = {row.pk: received}
        if second:
            counts[self.order.lines.get(product=self.extra).pk] = 0
        reconcile_delivery(self.staff, self.order.pk, shipment_id=self.ship.pk, revision=self.order.warehouse_revision,
                           quantities=counts, returned={row.pk: returned}, received_boxes={row.pk: boxes or []},
                           note="送达时核对")
        self.order.refresh_from_db()

    def finance_login(self):
        client = Client()
        self.assertRedirects(client.post(reverse("finance_login"), {
            "username": self.finance.username, "password": self.finance_password,
        }), reverse("finance:dashboard"))
        return client

    def return_payload(self, total):
        self.url = reverse("factory:return_delivery", args=[self.order.pk])
        page = self.client.get(self.url)
        self.assertContains(page, "确认整单退货")
        return {**page.context["form"].initial, "reason": "送达后全部退货", "confirm_return": "on",
                f"item-{self.goods.pk}-returned": total}

    def test_full_return_after_partial_receipt_once_reconciles_all_views(self):
        self.create_order()
        order = self.order
        link = reverse("factory:return_delivery", args=[order.pk])
        detail = reverse("factory:order_detail", args=[order.pk])
        self.assertNotContains(self.client.get(detail), link)
        self.assertEqual(self.client.get(link).status_code, 302)
        self.stock(8)
        self.receive(received=2, returned=2)
        self.stock(10)
        self.assertContains(self.client.get(detail), link)
        zero = self.post(self.payload(received=0, returned=4), 200)
        self.assertContains(zero, link)
        self.assertContains(zero, "实收为零时，请选择整单退货。")
        month = timezone.localdate(timezone=BEIJING).replace(day=1)
        self.assertEqual(_balance_rows(self.buyer, "USD", month)["closing"], 10)
        self.assertTrue(receivables(timezone.now()).filter(pk=order.pk).exists())
        save_payment(self.staff, order.pk, revision=order.warehouse_revision, state="transit",
                     due=Decimal("10.00"), rate=Decimal("8.5"))
        before = order.delivery_receipt.lines
        data = self.return_payload(4)
        for _ in range(5):
            self.post(data)
        self.stock(12)
        self.assertEqual((order.status, order.settlement_paid, order.settlement_rate, order.fulfillment_close_due_at),
                         (Order.Status.CANCELLED, None, None, None))
        self.assertEqual(order.lines.get().quantity, 2)  # Historical merchandise, no longer billable.
        self.assertEqual(order.events.filter(kind=OrderEvent.Kind.CANCELLED).count(), 1)
        self.assertEqual(order.events.get(kind=OrderEvent.Kind.DELIVERY).note, "送达时核对")
        self.assertEqual(list(order.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [-4, 2, 2])
        receipt = order.delivery_receipt
        self.assertEqual((receipt.outcome, receipt.original_total, receipt.final_total, receipt.final_discount),
                         ("cancelled", 20, 0, 0))
        row = receipt.lines[0]
        self.assertEqual((row["received_quantity"], row["returned_quantity"], row["lost_quantity"]), (0, 4, 0))
        self.assertTrue(AuditEvent.objects.filter(target_id=order.pk, before__receipt=before,
                                                 after__receipt=receipt.lines).exists())
        with self.assertRaises(ValidationError):
            self.receive(received=2, returned=2)
        self.assertFalse(receivables(timezone.now()).filter(pk=order.pk).exists())
        statement = _balance_rows(self.buyer, "USD", month)
        self.assertEqual((statement["sales"], statement["closing"], statement["rows"]), (0, 0, []))
        self.assertNotContains(self.client.get(detail), link)
        self.assertContains(self.client.get(reverse("factory:orders")), "US$0.00")
        for actor, workspace in ((self.staff, "factory"), (self.buyer, "shop"), (self.finance, "finance")):
            if workspace == "finance":
                client = self.finance_login()
            else:
                client = self.client
                client.force_login(actor)
            response = client.get(reverse(f"{workspace}:order_detail", args=[order.pk]))
            self.assertContains(response, "US$0.00")
            self.assertContains(response, data["reason"])
            self.assertNotContains(response, "US$8.50")
            if workspace != "factory":
                invoice = client.get(reverse(f"{workspace}:invoice", args=[order.pk]))
                self.assertEqual(invoice.status_code, 404)
            if workspace != "finance":
                report = client.get(reverse(f"{workspace}:orders"), {"export": "xlsx"})
                book = load_workbook(BytesIO(b"".join(report.streaming_content)), read_only=True)
                try:
                    self.assertEqual(list(book.active.values)[1][-3:-1], (0, 0))
                finally:
                    book.close()

    def test_return_after_weighted_receipt_one_stock_owner_and_missing_boxes(self):
        self.create_order(weight=True, extra=True)
        self.receive(received=2, returned=1, boxes=[0, 2], second=True)
        self.stock(7)
        # The second item has no invoice line. Its original dispatch still counts.
        self.assertEqual(self.order.lines.count(), 1)
        data = self.return_payload(3)
        self.post(data, code=200)
        self.stock(7)
        data[f"item-{self.extra.pk}-returned"] = 2
        self.post(data)
        self.stock(11)
        rows = {row["product_id"]: row for row in self.order.delivery_receipt.lines}
        self.assertEqual((rows[self.goods.pk]["lost_quantity"], rows[self.goods.pk]["received_case_weights"],
                          rows[self.extra.pk]["returned_quantity"]), (1, [], 2))
        self.assertEqual(rows[self.goods.pk]["shipped_case_weights"], ["2", "3", "3", "4"])
        self.assertEqual(list(self.order.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [-6, 1, 4])

    def test_return_after_taxable_receipt_clears_tax_and_never_credits_missing_goods(self):
        self.create_order(extra=True)
        lines = {row.product_id: row.pk for row in self.order.lines.all()}
        reconcile_delivery(self.staff, self.order.pk, shipment_id=self.ship.pk, revision=0,
                           quantities={lines[self.goods.pk]: 1, lines[self.extra.pk]: 1},
                           returned={}, received_boxes={}, note="部分签收")
        self.order.refresh_from_db()
        self.assertEqual(self.order.tax_amount, Decimal("0.70"))
        self.post({**self.return_payload(0), f"item-{self.extra.pk}-returned": 0})
        self.stock(6)
        receipt = self.order.delivery_receipt
        self.assertEqual((receipt.final_total, sum(Decimal(r["received_tax"]) for r in receipt.lines)), (0, 0))
        self.assertEqual(sum(r["lost_quantity"] for r in receipt.lines), 6)
        response = self.finance_login().get(reverse("finance:order_detail", args=[self.order.pk]))
        self.assertNotContains(response, "US$0.70")
        self.assertContains(response, "US$0.00")

    def test_return_authorization_expiry_revision_and_quantity_guards(self):
        self.create_order()
        self.receive(received=2, returned=2)
        data = self.return_payload(4)
        for user in self.buyer, self.finance:
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.post(data, 403)
        self.client.force_login(self.staff)
        key = f"item-{self.goods.pk}-returned"
        for invalid in ({"revision": 0}, {"shipment_id": self.ship.pk + 1}, {"reason": " "},
                        {"confirm_return": "", "acknowledged": "on"}, {key: 1}, {key: 5}, {key: ""}):
            self.post({**data, **invalid}, 200)
        self.stock(10)
        Product.objects.filter(pk=self.goods.pk).update(sold_by_case=False)
        self.post(data, 200)
        self.assertFalse(self.order.events.filter(kind=OrderEvent.Kind.CANCELLED).exists())
        Product.objects.filter(pk=self.goods.pk).update(sold_by_case=True)
        Order.objects.filter(pk=self.order.pk).update(fulfillment_close_due_at=timezone.now() - timedelta(seconds=1))
        self.post(data)
        self.assertEqual(self.order.status, Order.Status.TRANSIT)
        transition_order(self.staff, self.order.pk, "close")
        self.post(data)
        self.stock(10)
        self.assertEqual(self.order.status, Order.Status.CLOSED)
        self.assertEqual(self.order.delivery_receipt.final_total, 10)

    def test_return_uses_latest_corrected_shipment_and_rejects_stale_form(self):
        self.create_order()
        self.receive(received=2, returned=1)
        correction_url = self.url
        old = self.return_payload(4)
        return_url = self.url
        self.url = correction_url
        self.post(self.payload(shipped=6, received=3, returned=2, price="4.25"))
        self.stock(8)
        self.url = return_url
        self.post(old, 200)
        self.assertEqual(self.order.delivery_receipt.final_total, Decimal("12.75"))
        self.stock(8)
        self.post(self.return_payload(6))
        self.stock(12)
        self.assertEqual(self.order.delivery_receipt.final_total, 0)
        self.assertEqual(self.order.delivery_receipt.lines[0]["shipped_quantity"], 6)

    def test_repeated_delivery_edits_and_reversal_keep_original_due_date(self):
        self.create_order()
        end = self.order.fulfillment_close_due_at
        self.stock(8)
        form = self.payload(shipped=6, price="7.50")
        for i in range(5):
            self.post(form, 302 if i == 0 else 200)
        self.stock(6)
        self.assertEqual((self.order.total, self.order.warehouse_revision), (45, 1))
        self.post(self.payload(shipped=5))
        self.stock(7)
        self.assertEqual(self.order.fulfillment_close_due_at, end)
        self.assertEqual(self.order.stock_movements.count(), 3)
        cancel_order_shipment(self.staff, self.order.pk, self.ship.pk, "撤回", revision=2)
        self.stock(12)
        self.assertEqual(self.goods.reserved, 5)
        self.order = transition_order(self.staff, self.order.pk, "transit", revision=3)
        self.ship = self.order.events.filter(kind=OrderEvent.Kind.TRANSIT).latest("pk")
        self.receive(3, 1)
        self.stock(8)

    def test_receipt_correction_only_counts_physical_returns_and_keeps_history(self):
        self.create_order()
        self.post(self.payload(shipped=5))
        self.receive(received=3, returned=1)
        self.stock(8)
        receipt = self.order.delivery_receipt
        initial = receipt.lines
        save_payment(self.staff, self.order.pk, revision=2, state="transit", due=Decimal(15), rate=Decimal("8.5"))
        self.post(self.payload(received=2, price="6"))
        self.assertEqual(self.order.total, 12)
        self.assertFalse(self.order.active_settlement)
        self.assertEqual(self.order.settlement_paid, Decimal("10.20"))
        self.stock(8)
        self.post(self.payload(received=2, returned=2))
        self.stock(9)
        self.post(self.payload(received=3, returned=1, shipped=6))
        self.stock(7)
        self.assertEqual(self.order.total, 18)
        updated = self.order.delivery_receipt
        self.assertEqual((updated.final_total, updated.original_total), (18, 25))
        row = updated.lines[0]
        self.assertEqual((row["shipped_quantity"], row["received_quantity"], row["returned_quantity"], row["lost_quantity"]),
                         (6, 3, 1, 2))
        self.assertTrue(AuditEvent.objects.filter(before__receipt=initial, target_id=self.order.pk).exists())
        self.assertEqual(self.order.settlement_paid, Decimal("15.30"))
        for actor, page in ((self.staff, "factory:order_picking"), (self.buyer, "shop:invoice")):
            self.client.force_login(actor)
            invoice = self.client.get(reverse(page, args=[self.order.pk]), {"document": "invoice"})
            self.assertContains(invoice, "8.5折")
            self.assertContains(invoice, "预计折后应付")
            self.assertContains(invoice, "US$15.30")
            self.assertNotContains(invoice, "已确认收款")
            self.assertNotContains(invoice, "US$10.20")
        self.client.force_login(self.buyer)
        detail = self.client.get(reverse("shop:order_detail", args=[self.order.pk]))
        self.assertContains(detail, "US$18.00")
        self.assertNotContains(detail, "修正实物差异")

    def test_correction_updates_every_document_and_order_export(self):
        self.create_order(weight=True)
        self.receive(received=2, returned=1, boxes=[0, 1])
        self.post(self.payload(price="4.50", weights="2, 3, 4, 5", received=3, boxes="1 3 4"))
        self.assertEqual(self.order.total, Decimal("49.50"))
        self.stock(9)

        def rows(url, **params):
            book = load_workbook(BytesIO(b"".join(self.client.get(url, params).streaming_content)))
            try:
                return list(book.active.values)[1:]
            finally:
                book.close()

        url = reverse("factory:order_picking", args=[self.order.pk])
        doc = self.client.get(url, {"document": "both"})
        self.assertContains(doc, "<td>3</td>", count=2, html=True)
        self.assertContains(doc, "11 lb × US$4.50 / lb")
        self.assertContains(doc, "US$49.50")
        self.assertEqual([row[6] for row in rows(url, format="xlsx")], [3, 3, 0, 3, 0])
        url = reverse("factory:orders")
        self.assertEqual(rows(url, export="xlsx")[0][-3:-1], (3, 49.5))
        self.assertEqual(rows(url, export="xlsx", detail="lines")[0][-4:-1], (3, 4.5, 49.5))

    def test_preview_keeps_snapshots_and_quotes_only_current_eligible_items(self):
        self.create_order(weight=True)
        lookup = reverse("factory:order_sku_label")
        self.goods.price = 500
        self.goods.save()
        page = self.client.get(reverse("factory:order_edit_shipped", args=[self.order.pk]))
        self.assertContains(page, 'data-price="5.00"')
        self.assertContains(page, 'data-weighted="1"')
        self.assertContains(page, 'data-order-preview')
        self.assertContains(self.client.get(self.url), 'data-order-preview')
        params = {"order": self.order.pk, "revision": 0, "sku": self.goods.sku.lower()}
        quote = self.client.get(lookup, params).json()["quote"]
        self.assertEqual((quote["price"], quote["weighted"], quote["weight"]), ("5.00", "1", "3.000"))
        other = Product.objects.create(
            group=ProductGroup.objects.create(name="新品"), sku="NEW-PRODUCT", name="新品",
            price=9, stock=10, is_listed=True, currency="USD", taxable=True, sales_tax_rate="7.250",
        )
        params["sku"] = other.sku
        quote = self.client.get(lookup, params).json()["quote"]
        self.assertEqual((quote["price"], quote["taxRate"]), ("9.00", "7.250"))
        self.assertNotIn("quote", self.client.get(lookup, dict(params, revision=1)).json())
        Product.objects.filter(pk=other.pk).update(customers_only=True)
        self.assertNotIn("quote", self.client.get(lookup, params).json())
        self.assertNotIn("quote", self.client.get(lookup, {"sku": self.goods.sku}).json())
        for user in (self.buyer, self.finance):
            self.client.force_login(user)
            self.assertEqual(self.client.get(lookup, params).status_code, 403)

    def test_old_receipt_and_stock_only_change_preserve_split_rounding(self):
        self.create_order()
        self.receive()
        receipt = self.order.delivery_receipt
        receipt.lines[0].pop("shipped_tax")
        receipt.final_total = Decimal("10.01")
        receipt.save()
        self.order.tax_amount = Decimal("0.01")
        self.order.total = Decimal("10.01")
        self.order.save()
        self.order.lines.update(tax_amount=Decimal("0.01"))
        self.post(self.payload(returned=2))
        self.stock(10)
        self.assertEqual(self.order.total, Decimal("10.01"))
        self.assertEqual(self.order.lines.get().tax_amount, Decimal("0.01"))

    def test_case_selection_and_prices_recalculate_from_each_signed_weight(self):
        self.create_order(weight=True)
        self.receive(2, 1, [0, 2])
        self.stock(9)
        for values in ({"boxes":"1,1"}, {"boxes":"2,5"}, {"boxes":"0,2"}, {"weights":"1 2 3"},
                       {"weights":"1 -2 3 4"}, {"received":4, "returned":1}):
            self.post(self.payload(**values), 200)
        self.assertEqual(self.order.total, 25)
        self.post(self.payload(price="4.50", weights="2 4 3 5", boxes="2,4"))
        self.assertEqual(self.order.total, Decimal("40.50"))
        self.assertEqual(self.order.lines.get().case_weights, ["4", "5"])
        self.stock(9)

    def test_shared_stock_and_restore_zero_signed_line_with_original_rate(self):
        self.create_order(extra=True)
        self.receive(3, 1, second=True)
        self.stock(7)
        self.assertEqual(self.order.lines.count(), 1)
        data = self.payload()
        data[f"item-{self.extra.pk}-received"] = 2
        self.post(data)
        self.stock(7)
        self.assertEqual(self.order.lines.count(), 2)
        self.assertEqual(self.order.total, Decimal("30.40"))
        self.assertEqual(self.order.tax_amount, Decimal("1.40"))
        data = self.payload(shipped=5)
        data[f"item-{self.extra.pk}-shipped"] = 4
        self.post(data)
        self.stock(4)

    def test_permissions_expired_closed_stale_and_stock_shortage(self):
        self.create_order()
        self.post(self.payload(), 200)
        data = self.payload(shipped=7)
        for user in self.buyer, self.finance:
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.post(data, 403)
        self.client.force_login(self.staff)
        Product.objects.filter(pk=self.goods.pk).update(reserved=6)
        for invalid in ({"revision": 9}, {"shipment_id": 88}, {"reason":""}, {"acknowledged":""}, {}):
            self.post({**data, **invalid}, 200)
        self.stock(8)
        self.assertEqual(self.order.warehouse_revision, 0)
        Order.objects.filter(pk=self.order.pk).update(fulfillment_close_due_at=timezone.now() - timedelta(minutes=1))
        self.post(data)
        transition_order(self.staff, self.order.pk, "close")
        self.post(data)
        self.stock(8)
        self.assertEqual(self.order.status, Order.Status.CLOSED)


class ConcurrentCorrectionTests(qa._OrderFixture):
    race = qa.OrderRaceTests.race

    def partial_receipt(self):
        self.receive(10)
        order = self.place(self.buyer, 4)
        transition_order(self.admin, order.pk, "transit", revision=0)
        shipment = order.events.get(kind=OrderEvent.Kind.TRANSIT)
        line = order.lines.get()
        reconcile_delivery(self.admin, order.pk, shipment_id=shipment.pk, revision=0,
                           quantities={line.pk: 2}, returned={line.pk: 2}, received_boxes={}, note="部分签收")
        url = reverse("factory:return_delivery", args=[order.pk])
        return order, url, {
            "revision": 1, "shipment_id": shipment.pk, "reason": "拒收退回", "confirm_return": "on",
            f"item-{self.product.pk}-returned": 4,
        }

    def test_five_parallel_returns_credit_only_two_remaining_boxes(self):
        order, url, data = self.partial_receipt()
        posts = [partial(self.login(self.admin).post, url, data) for _ in range(5)]
        responses = self.race(Order, *posts)
        self.assertEqual([r.status_code for r in responses], [302] * 5)
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual((order.warehouse_revision, order.status, order.delivery_receipt.final_total),
                         (2, Order.Status.CANCELLED, 0))
        self.assertEqual((self.product.stock, self.product.reserved), (10, 0))
        self.assertEqual(list(order.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [-4, 2, 2])

    def test_return_races_payment_only_one_terminal_status(self):
        order, url, data = self.partial_receipt()
        other = get_user_model().objects.create_superuser("returns-manager", password=self.password)
        close = reverse("factory:order_action", args=[order.pk, "close"])
        self.race(Order, partial(self.login(other).post, close, {"revision": 1}),
                  partial(self.login(self.admin).post, url, data))
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertIn(order.status, (Order.Status.CANCELLED, Order.Status.CLOSED))
        returned = order.status == Order.Status.CANCELLED
        self.assertEqual(order.closed_at is None, returned)
        self.assertEqual(order.delivery_receipt.outcome, "cancelled" if returned else "confirmed")
        self.assertEqual(order.delivery_receipt.final_total, 0 if returned else self.product.price * 2)
        self.assertEqual(self.product.stock, 10 if returned else 8)
        self.assertEqual(order.events.filter(kind__in=(OrderEvent.Kind.CANCELLED, OrderEvent.Kind.CLOSED)).count(), 1)

    def test_two_managers_race_to_change_same_dispatch(self):
        self.receive(10)
        order = self.place(self.buyer, 2)
        transition_order(self.admin, order.pk, "transit", revision=0)
        shipment = order.events.get(kind=OrderEvent.Kind.TRANSIT)
        url = reverse("factory:shipment_correction", args=[order.pk])
        other = get_user_model().objects.create_superuser("ship-manager-2", password=self.password)
        posts = [partial(self.login(actor).post, url, {
            "revision": 0, "shipment_id": shipment.pk, "reason": "按离仓数量修正", "acknowledged": "on",
            f"item-{self.product.pk}-shipped": count, f"item-{self.product.pk}-price": "3",
        }) for actor, count in ((self.admin, 4), (other, 5))]
        responses = self.race(Order, *posts)
        self.assertCountEqual([r.status_code for r in responses], [200, 302])
        order.refresh_from_db()
        self.product.refresh_from_db()
        won = 4 if responses[0].status_code == 302 else 5
        self.assertEqual((order.warehouse_revision, order.lines.get().quantity, order.total), (1, won, won * 3))
        self.assertEqual((self.product.stock, self.product.reserved), (10-won, 0))
        self.assertEqual(list(order.stock_movements.order_by("pk").values_list("quantity_delta", flat=True)),
                         [-2, 2-won])
