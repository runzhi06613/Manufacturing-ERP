from datetime import datetime
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from openpyxl import load_workbook

from store.delivery_reconciliation import reconcile_delivery
from store.models import AuditEvent, Order, OrderEvent, Product, ProductGroup, SalesTaxSettings, StockMovement
from store.order_edits import update_pending
from store.order_weighing import _save_weights
from store.report_dates import BEIJING
from store.services import checkout_direct, ship_order_part, transition_order


class CustomSalesTaxTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("tax-rates-administrator")
        cls.warehouse = users.create_user("tax-rates-warehouse")
        cls.customer = users.create_user("tax-rates-customer")
        cls.finance = users.create_user("tax-rates-finance")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.finance)

        group = ProductGroup.objects.create(name="包装用品", asin="TAXPKG", option_names=["包装"])
        another_group = ProductGroup.objects.create(name="冷冻商品", asin="TAXFRZ")
        archived = ProductGroup.objects.create(name="旧商品", deleted_at=timezone.now())
        cls.taxable = cls.make_product(group, "TAX-BOWL", taxable=True, options=["碗"])
        cls.standard = cls.make_product(group, "TAX-TRAY", options=["盘"])
        cls.outside_group = cls.make_product(another_group, "TAX-BAG", taxable=True)
        cls.archived = cls.make_product(archived, "TAX-OLD", taxable=True)
        StockMovement.objects.create(
            product=cls.taxable, actor=cls.admin, kind=StockMovement.Kind.RECEIPT, quantity_delta=18, balance_after=18,
        )

    @staticmethod
    def make_product(group, sku, *, taxable=False, options=()):
        return Product.objects.create(
            group=group, name=group.name, sku=sku, is_listed=True, taxable=taxable, option_values=list(options),
            price=Decimal("10.00"), stock=18,
        )

    def setUp(self):
        self.client.force_login(self.warehouse)
        self.page = reverse("factory:sales_tax_settings")
        self.default_path = reverse("factory:sales_tax_default_update")

    def save_default(self, value):
        return self.client.post(self.default_path, {"default_rate": value})

    def save_rate(self, product, value, **filters):
        path = reverse("factory:sales_tax_update", args=[product.pk], query=filters)
        return self.client.post(path, {"sales_tax_rate": value})

    def change_taxable(self, product, value):
        return self.client.post(reverse("factory:sales_tax_update", args=[product.pk]), {"taxable": value})

    def test_empty_setting_valid_decimal_and_explicit_zero_have_distinct_meanings(self):
        response = self.client.get(self.page)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["default_rate"])
        self.assertContains(response, "未配置税率")
        self.assertFalse(SalesTaxSettings.objects.exists())
        self.assertRedirects(self.save_default(""), self.page)
        self.assertFalse(SalesTaxSettings.objects.exists())

        self.assertRedirects(self.save_default("8.875"), self.page)
        self.assertEqual(SalesTaxSettings.objects.get().default_rate, Decimal("8.875"))
        self.assertRedirects(self.save_rate(self.taxable, "0"), self.page)
        current = Product.objects.get(pk=self.taxable.pk)
        self.assertEqual(current.sales_tax_rate, Decimal("0.000"))
        self.assertIsNone(Product.objects.get(pk=self.standard.pk).sales_tax_rate)

        view = self.client.get(self.page, {"q": self.taxable.sku})
        self.assertContains(view, self.taxable.sku)
        self.assertNotContains(view, self.standard.sku)
        self.assertEqual(view.context["default_rate"], Decimal("8.875"))
        self.assertEqual(view.context["page"][0].sales_tax_rate, Decimal("0.000"))
        self.assertContains(view, "<strong>0%</strong>", html=True)
        self.assertContains(view, "SKU 专属税率")

        self.assertRedirects(self.save_rate(self.taxable, ""), self.page)
        self.assertIsNone(Product.objects.get(pk=self.taxable.pk).sales_tax_rate)
        inherited = self.client.get(self.page, {"q": self.taxable.sku})
        self.assertContains(inherited, "<strong>8.875%</strong>", html=True)
        self.assertContains(inherited, "使用默认税率")
        self.assertRedirects(self.save_default("0"), self.page)
        self.assertEqual(SalesTaxSettings.objects.get().default_rate, Decimal("0.000"))
        self.assertRedirects(self.save_default(""), self.page)
        self.assertIsNone(SalesTaxSettings.objects.get().default_rate)

    def test_rates_and_marker_toggles_are_separate_and_have_precise_audit(self):
        for value in ("9.125", "9.125", ""):
            self.assertEqual(self.save_default(value).status_code, 302)
        for value in ("8.875", "8.875"):
            self.assertEqual(self.save_rate(self.standard, value).status_code, 302)
        self.standard.refresh_from_db()
        self.assertFalse(self.standard.taxable)
        self.assertEqual(self.standard.sales_tax_rate, Decimal("8.875"))
        self.assertContains(self.client.get(self.page, {"q": self.standard.sku}), "已保存专属税率")

        for value in ("1", "1", "0", "1"):
            self.assertEqual(self.change_taxable(self.standard, value).status_code, 302)
            self.standard.refresh_from_db()
            self.assertEqual(self.standard.taxable, value == "1")
            self.assertEqual(self.standard.sales_tax_rate, Decimal("8.875"))
        self.assertEqual(self.save_rate(self.standard, "").status_code, 302)
        self.standard.refresh_from_db()
        self.assertTrue(self.standard.taxable)
        self.assertIsNone(self.standard.sales_tax_rate)

        sku_events = AuditEvent.objects.filter(
            actor=self.warehouse, target_type="product", target_id=self.standard.pk,
        ).order_by("pk").values_list("before", "after")
        self.assertEqual(list(sku_events), [
            ({"sales_tax_rate": None}, {"sales_tax_rate": "8.875"}),
            ({"taxable": False}, {"taxable": True}),
            ({"taxable": True}, {"taxable": False}),
            ({"taxable": False}, {"taxable": True}),
            ({"sales_tax_rate": "8.875"}, {"sales_tax_rate": None}),
        ])
        default_events = AuditEvent.objects.filter(actor=self.warehouse, target_type="salestaxsettings")
        self.assertEqual(list(default_events.order_by("pk").values_list("before", "after")), [
            ({"default_rate": None}, {"default_rate": "9.125"}),
            ({"default_rate": "9.125"}, {"default_rate": None}),
        ])

    def test_invalid_values_permissions_and_cross_group_attempts_leave_rates_untouched(self):
        self.assertEqual(self.save_default("100").status_code, 302)
        self.assertEqual(self.save_rate(self.taxable, "7.25").status_code, 302)
        audit_count = AuditEvent.objects.count()
        for invalid in ("-0.001", "100.001", "8.8751", "8.875%", "NaN", "Infinity"):
            with self.subTest(rate=invalid):
                default_response = self.save_default(invalid)
                self.assertEqual(default_response.status_code, 400)
                self.assertIn("default_rate", default_response.context["default_rate_form"].errors)
                variant_response = self.save_rate(self.taxable, invalid)
                self.assertEqual(variant_response.status_code, 400)
                self.assertEqual(variant_response.context["rate_error_product_id"], self.taxable.pk)
                self.assertIn("sales_tax_rate", variant_response.context["rate_error_form"].errors)

        product_path = reverse("factory:sales_tax_update", args=[self.taxable.pk])
        self.assertEqual(self.client.post(product_path, {"taxable": "0", "sales_tax_rate": "4"}).status_code, 404)
        self.assertEqual(self.save_rate(self.outside_group, "3", group=self.taxable.group_id).status_code, 404)
        self.assertEqual(self.save_rate(self.archived, "3").status_code, 404)
        for account in (self.customer, self.finance):
            client = Client()
            client.force_login(account)
            self.assertEqual(client.get(self.page).status_code, 403)
            self.assertEqual(client.post(self.default_path, {"default_rate": "5"}).status_code, 403)
            self.assertEqual(client.post(product_path, {"sales_tax_rate": "5"}).status_code, 403)

        self.taxable.refresh_from_db()
        self.assertTrue(self.taxable.taxable)
        self.assertEqual(self.taxable.sales_tax_rate, Decimal("7.250"))
        self.assertEqual(SalesTaxSettings.objects.get().default_rate, Decimal("100.000"))
        self.assertEqual(AuditEvent.objects.count(), audit_count)

    def test_settings_preserve_purchase_amounts_confirmed_order_and_stock_ledger(self):
        buyer = Client()
        buyer.force_login(self.customer)

        def quote():
            add = buyer.post(reverse("shop:cart_add", args=[self.taxable.pk]), {"quantity": 2})
            self.assertEqual(add.status_code, 302)
            result = buyer.post(reverse("shop:checkout"), {"selected": self.taxable.pk})
            self.assertContains(result, "20.00")
            return result.context["quote"]

        def confirm(quoted):
            self.assertEqual(buyer.post(reverse("shop:checkout_confirm"), {"quote": quoted}).status_code, 302)
            return Order.objects.filter(customer=self.customer).order_by("-pk").first()

        first = confirm(quote())
        already_quoted = quote()
        state = Product.objects.values_list("price", "stock", "reserved").get(pk=self.taxable.pk)
        ledger = list(StockMovement.objects.filter(product=self.taxable).values_list("quantity_delta", "balance_after"))
        self.assertEqual(self.save_default("9.125").status_code, 302)
        self.assertEqual(self.save_rate(self.taxable, "8.875").status_code, 302)
        self.assertEqual(Product.objects.values_list("price", "stock", "reserved").get(pk=self.taxable.pk), state)
        first.refresh_from_db()
        self.assertEqual(first.total, Decimal("20.00"))
        self.assertEqual(first.lines.get().unit_price, Decimal("10.00"))
        self.assertEqual(list(StockMovement.objects.filter(product=self.taxable)
                              .values_list("quantity_delta", "balance_after")), ledger)

        path = reverse("shop:checkout_confirm")
        self.assertEqual(buyer.post(path, {"quote": already_quoted}).status_code, 409)
        review = buyer.post(path, {"quote": already_quoted, "repeat_order": "1"})
        self.assertContains(review, "21.78", status_code=409)
        self.assertContains(review, "8.875%", status_code=409)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Product.objects.get(pk=self.taxable.pk).reserved, 2)
        payload = {"quote": review.context["quote"], "repeat_order": "1"}
        self.assertEqual(buyer.post(path, payload).status_code, 302)
        self.assertEqual(buyer.post(path, payload).status_code, 302)
        self.assertEqual(Order.objects.count(), 2)
        second = Order.objects.latest("pk")
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(second.total, Decimal("21.78"))
        self.assertEqual(second.tax_amount, Decimal("1.78"))
        self.assertEqual(second.lines.get().tax_rate, Decimal("8.875"))
        self.assertEqual(second.lines.get().unit_price, Decimal("10.00"))
        self.assertTrue(second.lines.get().taxable)
        self.taxable.refresh_from_db()
        self.assertEqual((self.taxable.price, self.taxable.stock, self.taxable.reserved), (Decimal("10.00"), 18, 4))

    def test_database_enforces_tax_range_and_single_default_even_outside_the_form(self):
        for invalid in (Decimal("-0.001"), Decimal("100.001")):
            with self.assertRaises(IntegrityError), transaction.atomic():
                SalesTaxSettings.objects.create(default_rate=invalid)
            with self.assertRaises(IntegrityError), transaction.atomic():
                Product.objects.filter(pk=self.taxable.pk).update(sales_tax_rate=invalid)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SalesTaxSettings.objects.create(pk=2, default_rate=Decimal("8.875"))

    def _checkout(self, product, quantity=2):
        return checkout_direct(self.customer, product.pk, quantity, product.price, uuid4(),
                               sku=product.sku, asin=product.asin, variant_label=product.variant_label)

    def _finance(self):
        browser = Client()
        password = uuid4().hex
        self.finance.set_password(password)
        self.finance.save()
        self.assertEqual(browser.post(reverse("finance_login"), {
            "username": self.finance.username, "password": password,
        }).status_code, 302)
        return browser

    def test_tax_defaults_zero_override_and_exempt_even_with_saved_rate(self):
        self.save_default("8.875")
        self.assertEqual(self._checkout(self.taxable).tax_amount, Decimal("1.78"))
        self.save_rate(self.taxable, "0")
        zero = self._checkout(self.taxable)
        self.assertEqual((zero.lines.get().tax_rate, zero.total), (Decimal("0.000"), Decimal("20.00")))
        Product.objects.filter(pk=self.standard.pk).update(sales_tax_rate="12.500")
        exempt = self._checkout(self.standard)
        self.assertEqual((exempt.lines.get().tax_rate, exempt.total), (None, Decimal("20.00")))

    def test_discount_edit_split_return_and_rate_snapshot(self):
        self.save_default("8.875")
        order = self._checkout(self.taxable, 3)
        self.save_default("10.000")
        order = update_pending(self.admin, order.pk, {
            "revision": order.warehouse_revision, "discount_amount": Decimal("5.00"), "warehouse_note": "",
            "delivery_contact": "", "delivery_phone": "", "delivery_address": "", "delivery_note": "",
        }, [
            {"sku": product.sku, "unit_price": Decimal(price), "quantity": count, "warehouse_note": "", "case_weights": []}
            for product, price, count in ((self.taxable, "12.00", 3), (self.standard, "4.00", 1),
                                         (self.outside_group, "10.00", 1))
        ])
        # 32.40 * 8.875% + 9.00 * 10%, rounding each line to cents.
        self.assertEqual((order.tax_amount, order.total), (Decimal("3.78"), Decimal("48.78")))
        line = order.lines.get(product=self.taxable)
        self.assertEqual(line.discount_share, Decimal("3.60"))
        shipment = ship_order_part(self.admin, order.pk, {line.pk: 2}, uuid4(), revision=order.warehouse_revision)
        order.refresh_from_db()
        self.assertEqual((shipment.tax_amount, shipment.total), (Decimal("1.92"), Decimal("23.52")))
        self.assertEqual((order.tax_amount, order.total), (Decimal("1.86"), Decimal("25.26")))
        shipped = shipment.lines.get()
        self.assertEqual(shipped.tax_rate, Decimal("8.875"))
        entry = reconcile_delivery(
            self.admin, shipment.pk, shipment_id=shipment.events.get(kind=OrderEvent.Kind.TRANSIT).pk,
            revision=shipment.warehouse_revision, quantities={shipped.pk: 1}, returned={shipped.pk: 1},
            received_boxes={}, note="一箱退回",
        )
        shipment.refresh_from_db()
        self.assertEqual((shipment.tax_amount, shipment.total), (Decimal("0.96"), Decimal("11.76")))
        self.assertEqual((entry.lines[0]["shipped_tax"], entry.lines[0]["received_tax"]), ("1.92", "0.96"))
        self.taxable.refresh_from_db()
        self.assertEqual((self.taxable.stock, self.taxable.reserved), (17, 1))

    def test_weighing_uses_original_rate_and_keeps_stock_in_boxes(self):
        self.save_default("8.875")
        meat = self.outside_group
        meat.weight_lb = Decimal("4.000")
        meat.price_per_pound = meat.sold_by_case = True
        meat.save()
        order = self._checkout(meat)
        self.assertEqual(order.total, Decimal("87.10"))
        self.save_default("20")
        _save_weights(self.admin, order.pk, {
            "revision": order.warehouse_revision, "weights": {order.lines.get().pk: ["5.500", "5.000"]},
        })
        order.refresh_from_db()
        meat.refresh_from_db()
        self.assertEqual((order.merchandise_total, order.tax_amount, order.total),
                         (Decimal("105.00"), Decimal("9.32"), Decimal("114.32")))
        self.assertEqual((meat.stock, meat.reserved), (18, 2))

    def test_shipment_month_fulfillment_and_payment_month_are_separate_in_web_and_excel(self):
        self.save_default("8.875")
        order = self._checkout(self.taxable)
        transition_order(self.admin, order.pk, "transit")
        order.events.filter(kind=OrderEvent.Kind.TRANSIT).update(created_at=datetime(2023, 1, 31, 23, 30, tzinfo=BEIJING))
        Order.objects.filter(pk=order.pk).update(fulfillment_closed_at=datetime(2023, 2, 2, 23, 30, tzinfo=BEIJING))
        finance = self._finance()
        report = reverse("finance:sales_report")
        shipped = finance.get(report, {"month": "2023-01"})
        self.assertContains(shipped, "US$1.78")
        self.assertNotContains(shipped, 'name="currency"')
        self.assertEqual(shipped.context["totals"]["USD"]["paid_tax"], 0)
        self.assertEqual(finance.get(report, {"month": "2023-02"}).context["groups"], [])
        invoice = finance.get(reverse("finance:invoice", args=[order.pk]))
        self.assertContains(invoice, "1.78")
        self.assertContains(invoice, "21.78")
        transition_order(self.admin, order.pk, "close")
        Order.objects.filter(pk=order.pk).update(closed_at=datetime(2023, 2, 4, 10, 0, tzinfo=BEIJING))
        january = finance.get(report, {"month": "2023-01"}).context["totals"]["USD"]
        self.assertEqual((january["amounts"], january["tax"], january["total"], january["paid_tax"]),
                         ([0, 20, 0], Decimal("1.78"), Decimal("21.78"), 0))
        february = finance.get(report, {"month": "2023-02"}).context["totals"]["USD"]
        self.assertEqual((february["total"], february["paid"], february["paid_tax"]),
                         (0, Decimal("21.78"), Decimal("1.78")))
        monthly = reverse("finance:monthly_statements")
        summary = finance.get(monthly, {"month": "2023-02"})
        self.assertContains(summary, "1.78")
        self.assertEqual(summary.context["summaries"][0]["merchandise"], 20)
        for url in (report, monthly):
            invalid = finance.get(url, {"month": "2023-02", "currency": "CNY", "export": "xlsx"})
            self.assertNotIn("Content-Disposition", invalid)
            self.assertContains(invalid, "仅支持美元（USD）。")
            export = finance.get(url, {"month": "2023-02", "export": "xlsx"})
            book = load_workbook(BytesIO(b"".join(export.streaming_content)), data_only=True)
            for sheet in book.worksheets:
                self.assertTrue(all(name.endswith("(USD)") for name in next(sheet.values)[-2:]))
            self.assertEqual(tuple(book.worksheets[0].values)[1][-2:], (21.78, 1.78))
            self.assertEqual(tuple(book.worksheets[-1].values)[1][-2:], (21.78, 1.78))
            book.close()
