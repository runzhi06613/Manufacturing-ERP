import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils.html import strip_tags

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import Order, Product, ProductGroup


HELP_DETAILS = re.compile(r"<details\b[^>]*\bdata-dashboard-help\b[^>]*>(.*?)</details>", re.S)
HELP_SUMMARY = re.compile(r'<summary\b[^>]*\baria-label="([^"]+)"[^>]*>.*?</summary>', re.S)


class DashboardHelpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.worker = get_user_model().objects.create_user("dashboard-help-operator")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        cls.customer = get_user_model().objects.create_user("dashboard-help-customer")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.customer)

    def test_each_dashboard_section_has_localized_help_separate_from_links(self):
        group = ProductGroup.objects.create(name="包子")
        Product.objects.create(group=group, name=group.name, sku="HELP-TEST", asin="HELP000001", price=8, is_listed=True)
        self.client.force_login(self.worker)

        languages = (
            ("zh-hans", ("已上架商品", "待出库订单", "已完成订单", "已发货订单", "在途商品", "营收表", "最近订单", "最近库存流水"),
             r"[\u4e00-\u9fff]{2}"),
            ("en", ("Listed products", "Orders awaiting dispatch", "Completed orders", "Shipped orders", "Incoming shipments",
                    "Revenue table", "Recent orders", "Recent stock movements"), r"[A-Za-z]{4}"),
        )
        for language, titles, text_pattern in languages:
            with self.subTest(language=language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                response = self.client.get(reverse("factory:dashboard"))
                self.assertEqual(response.status_code, 200)
                details = HELP_DETAILS.findall(response.text)
                self.assertEqual(len(details), len(titles))
                for title, markup in zip(titles, details, strict=True):
                    summary = HELP_SUMMARY.search(markup)
                    self.assertIsNotNone(summary, title)
                    self.assertIn(title.casefold(), summary.group(1).casefold())
                    description = strip_tags(markup[summary.end():])
                    self.assertRegex(description, text_pattern)
                    if language == "en":
                        self.assertNotRegex(description, r"[\u4e00-\u9fff]")
                self.assertNotRegex(response.text, r"(?s)<a\b[^>]*>(?:(?!</a>).)*?<details\b[^>]*\bdata-dashboard-help\b")
                self.assertRegex(response.text, r"/static/store/dashboard-help(?:\.[0-9a-f]+)?\.js")
                for status in (Order.Status.PENDING, Order.Status.CLOSED, Order.Status.TRANSIT):
                    self.assertContains(response, f'href="{reverse("factory:orders")}?status={status}"')
                self.assertContains(response, f'href="{reverse("factory:incoming_list")}?status=in_transit"')
                self.assertContains(response, f'href="{reverse("factory:incoming_new")}"')

    def test_empty_catalog_includes_onboarding_help(self):
        self.client.force_login(self.worker)
        response = self.client.get(reverse("factory:dashboard"))
        self.assertEqual(response.status_code, 200)
        details = HELP_DETAILS.findall(response.text)
        self.assertEqual(len(details), 9)
        self.assertTrue(any("开始营业" in HELP_SUMMARY.search(markup).group(1) for markup in details))

    def test_customer_cannot_access_dashboard_help(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse("factory:dashboard"))
        self.assertNotContains(response, "data-dashboard-help", status_code=403)
