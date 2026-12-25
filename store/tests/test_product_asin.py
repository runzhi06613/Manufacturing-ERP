from datetime import timedelta
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.ai_queries import run_tool
from store.models import Order, OrderLine, ProductGroup
from store.receipt_catalog import match_receipt_products


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ProductAsinTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("product-asin-operator")
        cls.buyer = get_user_model().objects.create_user("product-asin-buyer")
        cls.group = ProductGroup.objects.create(name="样品水饺", asin="TESTASIN01", option_names=["口味"])
        cls.pork = cls.group.variants.create(
            name=cls.group.name, sku="ASIN-PORK", option_values=["猪肉"], price=12, stock=5,
            legacy_asin="HISTORY001", is_listed=True,
        )
        cls.chive = cls.group.variants.create(
            name=cls.group.name, sku="ASIN-CHIVE", option_values=["韭菜"], price=13, stock=8, is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.admin)

    def test_sales_search_curves_excel_and_ai_include_all_skus_for_one_asin(self):
        other = ProductGroup.objects.create(name="其他商品", asin="TESTASIN02").variants.create(
            name="其他商品", sku="OTHER-SKU", price=11,
        )
        before = timezone.now() - timedelta(hours=1)
        for product, asin, quantity in (
            (self.pork, "HISTORY001", 3), (self.pork, self.group.asin, 4),
            (self.chive, self.group.asin, 2), (other, other.asin, 50),
        ):
            order = Order.objects.create(customer=self.buyer, status=Order.Status.CLOSED, closed_at=before,
                                         total=quantity * 12, checkout_token=uuid4())
            OrderLine.objects.create(order=order, product=product, name=product.name, sku=product.sku,
                                     asin=asin, quantity=quantity, unit_price=12)

        path = reverse("factory:sales")
        response = self.client.get(path, {"q": self.group.asin.lower()})
        rows = list(response.context["page"])
        self.assertEqual([(row["sku"], row["asin"], row["units"]) for row in rows], [
            (self.pork.sku, self.group.asin, 7), (self.chive.sku, self.group.asin, 2),
        ])
        self.assertEqual((response.context["result_count"], response.context["sku_count"]), (1, 2))
        self.assertEqual([sum(point["units"] for point in curve) for curve in response.context["sales_series"]], [7, 2])
        variant_only = self.client.get(path, {"q": self.chive.sku.lower()})
        self.assertEqual([(row["sku"], row["units"]) for row in variant_only.context["page"]], [(self.chive.sku, 2)])

        export = self.client.get(path, {"q": self.group.asin, "export": "xlsx"})
        workbook = load_workbook(BytesIO(b"".join(export.streaming_content)), read_only=True)
        self.addCleanup(workbook.close)
        daily_rows = list(workbook.active.values)[1:]
        self.assertEqual({row[3] for row in daily_rows}, {self.pork.sku, self.chive.sku})
        self.assertEqual({row[4] for row in daily_rows}, {self.group.asin})
        self.assertEqual(sum(row[5] for row in daily_rows), 9)

        ranking, _ = run_tool(self.admin, "sales_ranking", {"q": self.group.asin})
        self.assertEqual([(row["sku"], row["units"]) for row in ranking["rows"]], [(self.pork.sku, 7), (self.chive.sku, 2)])
        curve, _ = run_tool(self.admin, "product_sales_curve", {"q": self.group.asin})
        self.assertEqual((curve["asin"], curve["sku"], curve["total_units"]), (self.group.asin, None, 9))
        one_sku, _ = run_tool(self.admin, "product_sales_curve", {"q": self.chive.sku})
        self.assertEqual((one_sku["asin"], one_sku["sku"], one_sku["total_units"]),
                         (self.group.asin, self.chive.sku, 2))
        stock, _ = run_tool(self.admin, "inventory_lookup", {"q": self.group.asin})
        self.assertEqual((stock["totals"]["variants"], stock["totals"]["on_hand"]), (2, 13))
        self.assertTrue(OrderLine.objects.filter(asin="HISTORY001").exists())

    def test_receipt_requires_sku_when_the_asin_matches_multiple_variants(self):
        rows = [
            {"name": "", "sku": "", "asin": self.group.asin},
            {"name": "", "sku": self.chive.sku, "asin": self.group.asin},
            {"name": "", "sku": self.chive.sku, "asin": "HISTORY001"},
            {"name": "", "sku": self.pork.sku, "asin": "HISTORY001"},
        ]
        self.assertEqual(list(match_receipt_products(rows)), [None, self.chive, None, self.pork])

    def test_stock_save_can_return_to_an_erp_page_and_refuses_external_redirect(self):
        path = reverse("factory:product_stock", args=[self.chive.pk])
        self.assertContains(self.client.get(path), "保存编辑")
        sales = reverse("factory:sales")
        token = self.client.get(path).context["form"]["token"].value()
        saved = self.client.post(path, {"kind": "receipt", "quantity": 2, "token": token,
                                        "return_to": f"{sales}?days=14"})
        self.assertRedirects(saved, f"{sales}?days=14")
        self.chive.refresh_from_db()
        self.assertEqual(self.chive.stock, 10)
        token = self.client.get(path).context["form"]["token"].value()
        malicious = self.client.post(path, {"kind": "receipt", "quantity": 1, "token": token,
                                            "return_to": "//example.invalid"})
        self.assertRedirects(malicious, reverse("factory:product_detail", args=[self.chive.pk]))

    def test_one_asin_per_product_and_existing_legacy_codes_cannot_be_claimed(self):
        path = reverse("factory:product_new")
        self.assertContains(self.client.get(path), 'name="asin"', count=1)
        for asin in (self.group.asin.lower(), self.pork.legacy_asin.lower()):
            form = self.client.post(path, {"name": "重码商品", "asin": asin, "sku": "OTHER-NEW", "price": "1"})
            self.assertContains(form, "该 ASIN 已被其他商品使用。")
        self.assertEqual(ProductGroup.objects.count(), 1)
