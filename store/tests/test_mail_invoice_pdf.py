import os
import re
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.utils import translation

from store.access import CUSTOMER_GROUP
from store.delivery_reconciliation import reconcile_delivery
from store.mail_invoice_pdf import _Invoice, invoice_pdf
from store.models import CustomerBillingProfile, Order, OrderEvent, OrderLine, Product, ProductGroup
from store.order_settlement import save_payment
from store.services import checkout_direct, transition_order
from store.settlements import with_shipped_at


@override_settings(ERP_STATEMENT_REMIT_TO="示例仓库 / Warehouse")
class CustomerInvoicePDFTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_superuser("factory-internal")
        cls.buyer = users.create_user("buyer-demo", first_name="示例餐厅")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer)
        group = ProductGroup.objects.create(name="纸箱可乐", asin="INVTEST001")
        cls.item = Product.objects.create(
            group=group, name=group.name, sku="INTERNAL-SKU", price=Decimal("4.50"),
            currency="USD", sold_by_case=True, stock=20, is_listed=True,
        )

    def setUp(self):
        self.enterContext(translation.override("zh-hans"))
        self.order = checkout_direct(self.buyer, self.item.pk, 4, self.item.price, uuid4(),
                                     sku=self.item.sku, asin=self.item.asin, currency=self.item.currency,
                                     variant_label=self.item.variant_label)
        transition_order(self.worker, self.order.pk, "transit")
        self.refresh()

    def refresh(self):
        self.order = with_shipped_at(Order.objects.select_related("customer__customerbillingprofile", "delivery_receipt")
                                     .prefetch_related("lines")).get(pk=self.order.pk)

    def render(self):
        # Check the actual customer-visible strings passed to the rasterizer.
        rendered = []
        draw = _Invoice.text

        def record(instance, x, y, text, *args, **kwargs):
            rendered.append(text)
            return draw(instance, x, y, text, *args, **kwargs)

        with patch.object(_Invoice, "text", record), self.assertNumQueries(0):
            pdf = invoice_pdf(self.order)
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        self.assertIn(self.order.number, "\n".join(rendered))
        return pdf, "\n".join(rendered)

    def test_billing_lines_are_localized_and_separate_from_delivery(self):
        Order.objects.filter(pk=self.order.pk).update(delivery_address="Private delivery location")
        self.refresh()
        _, text = self.render()
        self.assertNotIn("账单地址", text)
        self.assertNotIn("Private delivery location", text)
        profile = CustomerBillingProfile.objects.create(customer=self.buyer, address=" \n\t ")
        self.refresh()
        self.assertNotIn("账单地址", self.render()[1])
        profile.address = "88 Example Street\r\n\n华盛顿中心 2 楼\nSeattle WA 98101"
        profile.save()
        self.refresh()
        for language, label in (("zh-hans", "账单地址"), ("zh-hant", "帳單地址"), ("en", "Billing address")):
            with translation.override(language):
                _, text = self.render()
                self.assertIn(label + " 88 Example Street\n华盛顿中心 2 楼\nSeattle WA 98101", text)
                self.assertNotIn("Private delivery location", text)
                self.assertIn("US$18.00", text)

    def test_max_length_billing_address_is_not_truncated(self):
        CustomerBillingProfile.objects.create(customer=self.buyer, address="东" * 495 + "98101")
        self.refresh()
        _, text = self.render()
        self.assertIn("东" * 495 + "98101", text.replace("\n", ""))
        self.assertIn("纸箱可乐", text)
        self.assertIn("US$18.00", text)

    def test_shipped_and_received_use_current_snapshots_without_warehouse_data(self):
        Order.objects.filter(pk=self.order.pk).update(warehouse_note="SECRET1", finance_note="SECRET2")
        self.order.lines.update(warehouse_note="SECRET3")
        Product.objects.filter(pk=self.item.pk).update(name="SECRET4", price=1000)
        self.refresh()
        _, text = self.render()
        for value in ("示例餐厅", "纸箱可乐", "USD", "US$18.00", "US$4.50", "4 箱", "暂按出货数量"):
            self.assertIn(value, text)
        for hidden in ("SECRET", self.item.sku, self.item.asin, self.worker.username):
            self.assertNotIn(hidden, text)
        reconcile_delivery(
            self.worker, self.order.pk, shipment_id=self.order.events.get(kind=OrderEvent.Kind.TRANSIT).pk,
            revision=self.order.warehouse_revision, quantities={self.order.lines.get().pk: 2},
            returned={}, received_boxes={}, note="少送两箱",
        )
        self.refresh()
        _, text = self.render()
        for value in ("实收数量", "4 箱", "2 箱", "US$9.00"):
            self.assertIn(value, text)
        for hidden in ("SECRET", "US$18.00", "暂按出货数量"):
            self.assertNotIn(hidden, text)

    def test_preview_is_not_collection_and_only_posted_receipts_clear_the_balance(self):
        for close in (False, True):
            save_payment(self.worker, self.order.pk, revision=self.order.warehouse_revision,
                         state=self.order.status, due=self.order.total, rate=Decimal("8.5"), close=close)
            self.refresh()
            _, text = self.render()
            self.assertIn("8.5折", text)
            self.assertIn("US$15.30", text)
            if close:
                self.assertIn("应收余额\nUS$0.00", text)
                self.assertIn("实收金额", text)
            else:
                self.assertIn("应收余额\nUS$18.00", text)
                self.assertIn("预计折后应付", text)
                self.assertNotIn("已确认收款", text)

    def test_tax_pounds_and_multipage_portrait_have_repeated_headers(self):
        CustomerBillingProfile.objects.create(customer=self.buyer, address="88 Example Street\nSuite 902")
        self.order.lines.update(price_per_pound=True, case_weights=["2", "3", "4", "5"], weighed_subtotal="63",
                                tax_rate="7.250", tax_amount="4.57")
        for i in range(29):
            group = ProductGroup.objects.create(name=f"圆盘 {i}″")
            product = Product.objects.create(group=group, name=group.name, sku=f"INTERNAL-{i}", price=2)
            OrderLine.objects.create(order=self.order, product=product, sku=product.sku, name=product.name,
                                     quantity=1, unit_price=2, variant_label="青花瓷 · 餐盘")
        Order.objects.filter(pk=self.order.pk).update(total="125.57", tax_amount="4.57")
        self.refresh()
        for language in ("zh-hans", "zh-hant", "en"):
            with translation.override(language):
                pdf, text = self.render()
                pages = len(re.findall(rb"/Type\s*/Page\b", pdf))
                self.assertGreater(pages, 1)
                self.assertEqual(text.count("88 Example Street\nSuite 902"), 1)
                self.assertEqual(text.count("Sales Invoice"), pages)
                self.assertIn(f"{pages} / {pages}", text)
                for amount in ("14.000 lb", "US$63.00", "US$4.57", "US$125.57", "圆盘 28″"):
                    self.assertIn(amount, text)
                self.assertNotIn("INTERNAL-", text)

    def test_cancelled_unshipped_and_missing_fonts_cannot_produce_a_bill(self):
        with patch.dict(os.environ, ERP_INVOICE_FONT="no-such-font-file.ttf"):
            with self.assertRaisesRegex(ValueError, "ERP_INVOICE_FONT"):
                invoice_pdf(self.order)
        for state in (Order.Status.PENDING, Order.Status.DISPATCHED, Order.Status.CANCELLED):
            self.order.status = state
            with self.assertRaises(ValueError):
                invoice_pdf(self.order)
