from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Currency, Product, ProductCustomerOffer, ProductGroup


class CustomerPriceReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("audit-admin")
        cls.alpha = users.create_user("account-alpha", first_name="Alpha Bakery")
        cls.beta = users.create_user("account-beta", first_name="Beta Market")
        cls.disabled = users.create_user("account-disabled", is_active=False)
        cls.customers = Group.objects.create(name=CUSTOMER_GROUP)
        cls.customers.user_set.add(cls.alpha, cls.beta, cls.disabled)
        cls.warehouse = users.create_user("audit-warehouse")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        cls.group = ProductGroup.objects.create(name="冻肉卷", asin="AUDITPRC01", option_names=["规格"])
        cls.case = Product.objects.create(
            name=cls.group.name, group=cls.group, sku="PRC-CASE", option_values=["整箱"],
            price=Decimal("21.00"), cost_price=Decimal("12.00"), stock=70, is_listed=True,
            sold_by_case=True, currency=Currency.USD,
        )
        cls.lb = Product.objects.create(
            name=cls.group.name, group=cls.group, sku="PRC-LB", option_values=["按磅"],
            price=Decimal("8.00"), stock=5, is_listed=True, sold_by_case=True,
            price_per_pound=True, weight_lb=Decimal("5.00"), customers_only=True,
        )
        ProductCustomerOffer.objects.create(
            product=cls.case, customer=cls.alpha, calculation_base=Decimal("20.00"),
            price_adjustment=Decimal("5.00"), discount_kind=ProductCustomerOffer.DiscountKind.PERCENT,
            discount_value=Decimal("20.00"), price=Decimal("20.00"),
            visibility=ProductCustomerOffer.Visibility.DEFAULT,
        )
        ProductCustomerOffer.objects.create(
            product=cls.case, customer=cls.beta, price=Decimal("11.00"),
            visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        ProductCustomerOffer.objects.create(product=cls.lb, customer=cls.disabled, price=Decimal("6.10"))

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse("factory:customer_price_review")

    def _workbook_rows(self, **filters):
        response = self.client.get(self.url, {"export": "xlsx", **filters})
        self.assertEqual(response.status_code, 200)
        self.assertIn("customer-price-review.xlsx", response["Content-Disposition"])
        workbook = load_workbook(BytesIO(b"".join(response.streaming_content)), read_only=True)
        try:
            headings, *values = workbook.active.iter_rows(values_only=True)
        finally:
            workbook.close()
        return [dict(zip(headings, row)) for row in values]

    def test_detail_shows_each_customer_and_links_to_correct_sku_editor(self):
        detail = reverse("factory:product_detail", args=[self.case.pk])
        response = self.client.get(detail)
        editor = reverse("factory:customer_terms", args=[self.alpha.pk])
        self.assertContains(response, f"{editor}?q=PRC-CASE")
        self.assertContains(response, "Alpha Bakery")
        self.assertContains(response, "Beta Market")
        self.assertContains(response, "account-disabled")
        self.assertContains(response, "8 折")
        self.assertContains(response, "低于成本")
        self.assertContains(response, "统一售价已变")
        self.assertContains(response, "US$12.00")
        self.assertNotContains(response, "q=PRC-LB")
        group_response = self.client.get(reverse("factory:product_group_detail", args=[self.group.pk]))
        self.assertContains(group_response, f"{editor}?q=PRC-LB")
        self.assertContains(group_response, "每磅")
        self.assertContains(group_response, "缺少成本价")

    def test_xlsx_preserves_numeric_values_and_filters_accounts_variants_and_risk(self):
        rows = self._workbook_rows(q="auditprc01", group=self.group.pk)
        self.assertEqual(len(rows), 4)
        alpha_case = next(row for row in rows if row["SKU"] == self.case.sku and row["客户账号"] == self.alpha.username)
        self.assertEqual((alpha_case["币种"], alpha_case["计价单位"], alpha_case["可见性"]), ("USD", "每箱", "可见"))
        self.assertEqual(
            [alpha_case[key] for key in ("统一售价", "计算时统一售价", "加减价", "折扣方式", "折扣值", "客户价", "成本价", "单价减成本", "统一售价已变")],
            [21, 21, 5, "折数", 8, 20.8, 12, 8.8, "是"],
        )
        beta_case, = self._workbook_rows(product=self.case.pk, risk="below")
        self.assertEqual((beta_case["客户账号"], beta_case["可见性"], beta_case["与统一售价差额"]), (self.beta.username, "不可见", -10))
        disabled_lb, = self._workbook_rows(q=self.lb.sku, customer=self.disabled.pk, risk="missing")
        self.assertEqual((disabled_lb["账号状态"], disabled_lb["可见性"], disabled_lb["客户价"]), ("已停用", "不可见", 6.1))
        self.assertEqual(len(self._workbook_rows(group=self.group.pk, account_scope="all")), 6)
        self.assertEqual(self.client.get(self.url, {"product": self.case.pk, "group": self.group.pk}).status_code, 400)

    def test_export_includes_all_matching_rows_across_pages(self):
        users = get_user_model().objects
        batch = users.bulk_create([users.model(username=f"batch-bakery-{index:02}") for index in range(34)])
        self.customers.user_set.add(*batch)
        response = self.client.get(self.url, {"product": self.case.pk})
        self.assertContains(response, "下一页")
        self.assertEqual(len(response.context["rows"]), 30)
        second_page = self.client.get(self.url, {"product": self.case.pk, "page": 2})
        self.assertEqual(len(second_page.context["rows"]), 6)
        self.assertEqual(len(self._workbook_rows(product=self.case.pk, page=2)), 36)

    def test_cost_and_other_accounts_are_restricted_to_factory_admin(self):
        product_url = reverse("factory:product_detail", args=[self.case.pk])
        for user in (self.warehouse, self.alpha):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.url, {"export": "xlsx"}).status_code, 403)
                if user == self.warehouse:
                    self.assertNotContains(self.client.get(product_url), "Alpha Bakery")
                else:
                    storefront = self.client.get(reverse("shop:product_detail", args=[self.group.pk]))
                    self.assertNotContains(storefront, "US$12.00")
                    self.assertNotContains(storefront, "Beta Market")
