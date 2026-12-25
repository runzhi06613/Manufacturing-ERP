from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.models import AuditEvent, Currency, CustomerBillingProfile, Order, OrderEvent, OrderLine, PickZone, Product, ProductGroup


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class PickingRegressionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("picking-admin")
        cls.worker = users.create_user("picking-worker")
        cls.buyer = users.create_user("picking-buyer", first_name="样品采购")
        cls.finance = users.create_user("picking-finance")
        for actor, role in ((cls.worker, WAREHOUSE_GROUP), (cls.buyer, CUSTOMER_GROUP), (cls.finance, FINANCE_GROUP)):
            Group.objects.create(name=role).user_set.add(actor)
        cls.order = Order.objects.create(customer=cls.buyer, total=112, checkout_token=uuid4(),
                                         delivery_note="后门卸货", delivery_contact="模拟收货人",
                                         delivery_phone="001122", delivery_address="库房东门",
                                         warehouse_note="核对封条", finance_note="不应导出")
        for sku, price, quantity, by_case in (("QA-FROZEN", 10, 2, True), ("QA-DRY", 4, 3, False)):
            group = ProductGroup.objects.create(name=sku)
            product = Product.objects.create(group=group, name=sku, sku=sku, price=price, stock=20,
                                             reserved=quantity, sold_by_case=by_case, is_listed=True)
            OrderLine.objects.create(order=cls.order, product=product, sku=sku, name=sku,
                                     unit_price=price, quantity=quantity, sold_by_case=by_case,
                                     weight_lb=5 if by_case else None, price_per_pound=by_case,
                                     warehouse_note="小心搬运")

    def setUp(self):
        self.client.force_login(self.worker)
        self.picking = reverse("factory:order_picking", args=[self.order.pk])
        self.workbench = reverse("factory:warehouse_workbench")
        self.orders = reverse("factory:orders")

    def test_mixed_inventory_and_outbound_units_match_picking(self):
        page = self.client.get(self.workbench)
        self.assertContains(page, "2 箱 · 3 件")
        self.assertContains(self.client.get(self.orders), "2 箱 · 3 件")
        self.assertEqual(page.context["stock_cases"], dict(on_hand=20, reserved=2, available=18))
        self.assertEqual(page.context["stock_totals"]["reserved"], 3)
        pick = self.client.get(self.picking)
        self.assertContains(pick, '<td>2</td>', html=True)
        self.assertContains(pick, '<td>3</td>', html=True)
        self.assertNotContains(pick, '<strong>5</strong>', html=True)
        self.assertContains(pick, '总箱数 <b>2</b> · 散件数 <b>3</b>')
        for hidden in ("整箱数量", "未折算件数", "112.00", "财务跟进备注", "不应导出"):
            self.assertNotContains(pick, hidden)
        self.assertContains(self.client.get(self.picking), "后门卸货")
        self.assertNotContains(page, "5 件")

    def test_case_conversion_uses_order_lines_not_changed_catalog(self):
        self.order.lines.filter(sku="QA-DRY").update(units_per_case=2)
        Product.objects.filter(sku="QA-DRY").update(units_per_case=6)
        self.order.lines.filter(sku="QA-FROZEN").update(units_per_case=10)
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.DISPATCHED)
        self.assertContains(self.client.get(self.workbench), "3 箱 · 1 件")
        # Only the subtotals use case conversion. Keep raw numeric quantities on each line.
        pick = self.client.get(self.picking)
        self.assertContains(pick, '<td>2</td>', html=True)
        self.assertContains(pick, '<td>3</td>', html=True)
        self.assertNotContains(pick, '<strong>5</strong>', html=True)
        self.assertContains(pick, '总箱数 <b>3</b> · 散件数 <b>1</b>')

    def test_batch_does_not_pool_loose_units_across_orders_or_mix_invoices(self):
        dry = self.order.lines.get(sku="QA-DRY")
        dry.units_per_case = 2
        dry.save(update_fields=["units_per_case"])
        other = Order.objects.create(customer=self.buyer, total=12, checkout_token=uuid4())
        OrderLine.objects.create(order=other, product=dry.product, sku=dry.sku, name=dry.name,
                                 unit_price=dry.unit_price, quantity=3, units_per_case=2)
        url = reverse("factory:picking")
        selected = [self.order.pk, other.pk, self.order.pk]
        pick = self.client.get(url, {"selected": selected, "document": "both"})
        self.assertContains(pick, "订单合计", count=2)
        self.assertContains(pick, "批次总计", count=1)
        self.assertContains(pick, "总箱数 <b>4</b> · 散件数 <b>2</b>", count=1)
        invoice = self.client.get(url, {"selected": selected, "document": "invoice"})
        self.assertNotContains(invoice, "总箱数")
        response = self.client.get(url, {"selected": selected, "format": "xlsx"})
        book = load_workbook(BytesIO(b"".join(response.streaming_content)))
        self.addCleanup(book.close)
        self.assertEqual([(r[4], r[6]) for r in list(book.active.values)[-2:]],
                         [("总箱数", 4), ("散件数", 2)])

    def test_xlsx_contact_notes_preserve_text_and_scope(self):
        Order.objects.filter(pk=self.order.pk).update(delivery_note="=1+2", delivery_contact="@QA",
                                                       delivery_address="+A11", warehouse_note="-2+9")
        other = Order.objects.create(customer=self.buyer, total=0, checkout_token=uuid4(), delivery_note="他单备注")
        for url in (self.picking, reverse("factory:picking")):
            response = self.client.get(url, {"selected": [self.order.pk], "format": "xlsx"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            book = load_workbook(BytesIO(b"".join(response.streaming_content)))
            sheet = book.active
            self.assertEqual([c.value for c in sheet[1]][6:], [
                "下单数量", "标称重量（磅）", "商品备注", "仓库备注",
                "收货联系人", "收货联系电话", "收货地址", "收货备注", "客户账号",
            ])
            self.assertEqual([row[6].value for row in (sheet[2], sheet[3])], [3, 2])
            for row in (sheet[2], sheet[3]):
                self.assertEqual([c.value for c in row[8:15]], [
                    "小心搬运", "-2+9", "@QA", "001122", "+A11", "=1+2", "picking-buyer",
                ])
                self.assertTrue(all(c.data_type == "s" for c in row[8:15]))
            self.assertEqual([(r[2], r[4], r[6]) for r in list(sheet.values)[3:]], [
                ("订单合计", "总箱数", 2), ("订单合计", "散件数", 3),
                ("批次总计", "总箱数", 2), ("批次总计", "散件数", 3),
            ])
            for value in ("他单备注", "不应导出", other.number):
                self.assertNotIn(value, str(list(sheet.values)))
            book.close()
            for account in (self.buyer, self.finance):
                self.client.force_login(account)
                response = self.client.get(url, {"selected": [self.order.pk], "format": "xlsx"})
                self.assertEqual(response.status_code, 403)
                self.assertNotContains(response, "001122", status_code=403)
            self.client.force_login(self.worker)

    def test_edited_order_audit_handles_nested_items_and_html_safely(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("factory:order_edit", args=[self.order.pk]), {
            "revision": 0, "discount_amount": 0, "warehouse_note": "审核<test>",
            "lines-TOTAL_FORMS": 2, "lines-INITIAL_FORMS": 2,
            "lines-0-sku": "QA-FROZEN", "lines-0-quantity": 2, "lines-0-case_weights": "4 8",
            "lines-1-sku": "QA-DRY", "lines-1-quantity": 3,
        })
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total, Decimal("132.00"))
        event = AuditEvent.objects.get(target_type="order", target_id=self.order.pk)
        self.assertEqual(len(event.after["items"]), 2)
        for filters in [{}, {"target_type": "order", "target_id": self.order.pk}]:
            log = self.client.get(reverse("factory:audit_log"), filters)
            self.assertContains(log, "<dt>items</dt>", count=2)
            for text in ("QA-FROZEN", "QA-DRY", "132.00", "审核&lt;test&gt;"):
                self.assertContains(log, text)
            self.assertNotContains(log, "审核<test>")

    def test_polling_exposes_stable_identity_and_cancellation_is_not_pickable(self):
        page = self.client.get(self.orders)
        self.assertContains(page, 'data-picked-count')
        self.assertContains(page, 'data-pick-removed')
        fragment = self.client.get(self.orders, HTTP_X_ERP_FRAGMENT="orders")
        self.assertContains(fragment, f'data-order-number="{self.order.number}"')
        self.assertContains(fragment, 'data-order-version="pending-0"')
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.CANCELLED)
        fragment = self.client.get(self.orders, HTTP_X_ERP_FRAGMENT="orders")
        self.assertNotContains(fragment, 'name="selected"')
        self.assertEqual(self.client.get(reverse("factory:picking"), {"selected": self.order.pk}).status_code, 302)

    @override_settings(ERP_STATEMENT_REMIT_TO="Test Distribution")
    def test_pick_invoice_and_combined_use_original_totals_and_keep_internal_data_private(self):
        self.order.lines.filter(sku="QA-DRY").update(pick_zone=PickZone.DRY)
        self.order.lines.filter(sku="QA-FROZEN").update(
            pick_zone=PickZone.FROZEN, case_weights=["3.750", "6.250"], weighed_subtotal=100,
        )
        ProductGroup.objects.filter(name="QA-FROZEN").update(english_name="Cold meat")
        Product.objects.filter(sku="QA-FROZEN").update(name="Renamed", price=300)
        CustomerBillingProfile.objects.create(customer=self.buyer, address="Test billing address")
        Order.objects.filter(pk=self.order.pk).update(
            currency=Currency.USD, total=111, discount_amount=2, tax_amount=1,
            status=Order.Status.TRANSIT, fulfillment_closed_at=timezone.now(),
        )
        pick = self.client.get(self.picking)
        self.assertContains(pick, 'Cold meat (QA-FROZEN)')
        self.assertContains(pick, '客户签字')
        self.assertContains(pick, '小心搬运')
        self.assertContains(pick, '核对封条')
        self.assertNotContains(pick, 'Test billing address')
        self.assertNotContains(pick, 'Test Distribution')
        self.assertNotContains(pick, "US$")
        self.assertLess(pick.content.index("冻货".encode()), pick.content.index("干货".encode()))
        invoice = self.client.get(self.picking, {"document": "invoice"})
        self.assertIn("no-store", invoice.headers["Cache-Control"])
        for expected in ("Test billing address", "Test Distribution", "Cold meat", "10 lb",
                         "US$112.00", "US$100.00", "−US$2.00", "US$1.00", "应收余额"):
            self.assertContains(invoice, expected)
        self.assertContains(invoice, "US$111.00", count=2)
        for hidden in ("不应导出", "核对封条", "小心搬运", "Renamed", "US$300.00", "后门卸货"):
            self.assertNotContains(invoice, hidden)
        Order.objects.filter(pk=self.order.pk).update(status=Order.Status.CLOSED, closed_at=timezone.now())
        both = self.client.get(self.picking, {"document": "both"})
        self.assertContains(both, "US$0.00")
        self.assertContains(both, "US$111.00", count=1)
        self.assertContains(both, "已确认收款")
        self.assertContains(both, "print-invoice", count=1)
        self.assertContains(both, "print-pick", count=1)

    def test_settlement_discount_only_on_closed_invoice_and_not_counted_twice(self):
        rows = Order.objects.filter(pk=self.order.pk)
        rows.update(currency=Currency.USD, status=Order.Status.TRANSIT,
                    settlement_payable=112, settlement_paid=90, settlement_revision=0)
        preview = self.client.get(self.picking, {"document": "invoice"})
        self.assertNotContains(preview, "结算折扣")
        self.assertNotContains(preview, "US$90.00")
        rows.update(status=Order.Status.CLOSED, closed_at=timezone.now(), total=90, tax_amount=2, discount_amount=24)
        invoice = self.client.get(self.picking, {"document": "invoice"})
        self.assertContains(invoice, "结算折扣")
        self.assertContains(invoice, "折后销售税")
        self.assertContains(invoice, "折后商品金额（不含税）")
        self.assertContains(invoice, "US$88.00", count=1)
        self.assertContains(invoice, "US$112.00", count=2)
        self.assertContains(invoice, "−US$22.00", count=1)
        self.assertContains(invoice, "US$90.00", count=1)
        self.assertContains(invoice, "US$0.00", count=1)
        self.assertNotContains(invoice, "US$24.00")
        rows.update(total=0, settlement_paid=0, tax_amount=0, discount_amount=112)
        free = self.client.get(self.picking, {"document": "invoice"})
        self.assertContains(free, "−US$112.00")
        self.assertContains(free, "实收金额")

    def test_settlement_rate_displays_without_trailing_zeroes_or_a_second_discount(self):
        OrderEvent.objects.create(order=self.order, kind=OrderEvent.Kind.TRANSIT, actor=self.worker)
        rows = Order.objects.filter(pk=self.order.pk)
        rows.update(currency=Currency.USD, status=Order.Status.CLOSED, closed_at=timezone.now(),
                    settlement_payable=112, settlement_rate=Decimal("8.500"), settlement_paid=Decimal("95.20"),
                    total=Decimal("95.20"), tax_amount=0, discount_amount=Decimal("16.80"))
        for actor, path in ((self.worker, self.picking),
                            (self.buyer, reverse("shop:invoice", args=[self.order.pk])),
                            (self.finance, reverse("finance:invoice", args=[self.order.pk]))):
            if actor == self.finance:
                password = uuid4().hex
                actor.set_password(password)
                actor.save(update_fields=["password"])
                self.client.post(reverse("finance_login"), {"username": actor.username, "password": password})
            else:
                self.client.force_login(actor)
            invoice = self.client.get(path, {"document": "invoice"})
            for expected in ("8.5折", "US$112.00", "US$95.20", "应付金额", "实收金额"):
                self.assertContains(invoice, expected)
            for hidden in ("8.500", "US$16.80", "订单折扣金额"):
                self.assertNotContains(invoice, hidden)
        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(self.picking), "8.5折")
        for rate, paid in (("0", "0.00"), ("8", "89.60"), ("8.555", "95.82"), ("10", "112.00")):
            rows.update(settlement_rate=Decimal(rate), settlement_paid=Decimal(paid),
                        total=Decimal(paid), discount_amount=112 - Decimal(paid))
            invoice = self.client.get(self.picking, {"document": "invoice"})
            self.assertContains(invoice, f">{rate}折<")
            self.assertContains(invoice, f"US${paid}")
            self.assertNotContains(invoice, "−US$")

    def test_batch_deduplicates_pairs_and_never_prints_invalid_selection(self):
        another = Order.objects.create(customer=self.buyer, total=0, checkout_token=uuid4())
        extra = Order.objects.create(customer=self.buyer, total=7, checkout_token=uuid4())
        selection = [another.pk, self.order.pk, another.pk]
        url = reverse("factory:picking")
        batch = self.client.get(url, {"selected": selection, "document": "both"})
        self.assertContains(batch, "print-pick", count=2)
        self.assertContains(batch, "print-invoice", count=2)
        self.assertContains(batch, "发货前预览", count=2)
        self.assertNotContains(batch, "应收余额")
        self.assertNotContains(batch, extra.number)
        self.assertEqual(self.client.get(url, {"selected": selection, "document": "bad"}).status_code, 400)
        Order.objects.filter(pk=another.pk).update(status=Order.Status.CANCELLED)
        for invalid in ([], ["x"], [self.order.pk] * 101, [self.order.pk, extra.pk + 99999], selection):
            response = self.client.get(url, {"selected": invalid, "document": "both"})
            self.assertRedirects(response, self.orders, fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("factory:order_picking", args=[another.pk]),
                                         {"document": "invoice"}).status_code, 404)

    def test_customer_and_finance_cannot_print_factory_documents(self):
        for account in self.buyer, self.finance:
            self.client.force_login(account)
            for kind in "invoice", "both", "pick":
                for path in self.picking, reverse("factory:picking"):
                    response = self.client.get(path, {"selected": self.order.pk, "document": kind})
                    self.assertNotContains(response, "核对封条", status_code=403)
