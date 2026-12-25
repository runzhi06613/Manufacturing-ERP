from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.cart_batch import _batch_products
from store.catalog_import import HEADERS
from store.customer_catalog import customer_catalog
from store.models import (CartItem, CustomerCategoryRestriction, CustomerDiscount, InventoryCategory,
                          Order, Product, ProductCustomerOffer, ProductDisplayRule, ProductGroup)
from store.services import checkout


def book(*rows, headers=HEADERS):
    workbook = Workbook()
    workbook.active.append(headers)
    for row in rows:
        workbook.active.append(row)
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    return SimpleUploadedFile("products.xlsx", stream.getvalue())


FIXED = ("Spring Mix", "沙拉生菜", "食品", "Food Item", 9.99, "Y", 0.5, "N")
WEIGHED = ("IWB Round Beef", "美國和牛 IWB", "凍貨", "Frozen", 5.7, "N", "VAR", "Y")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class CatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("catalog-admin")
        cls.worker = users.create_user("catalog-worker")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.worker)
        cls.a = users.create_user("catalog-a")
        cls.b = users.create_user("catalog-b")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.a, cls.b)
        cls.first = InventoryCategory.objects.create(name="冰鲜")
        cls.second = InventoryCategory.objects.create(name="海鲜")
        cls.group = ProductGroup.objects.create(name="鲜虾", english_name="White Shrimp", category=cls.first, asin="SHRIMP0001")
        cls.item = Product.objects.create(name=cls.group.name, sku="SHRIMP-1", price=Decimal("10.05"),
                                          group=cls.group, stock=50, is_listed=True)

    def setUp(self):
        self.client.force_login(self.admin)
        self.shop = Client()
        self.shop.force_login(self.a)
        self.upload = reverse("factory:import_products")

    def test_link_categories_retains_sku_stock_and_supports_bilingual_search(self):
        url = reverse("factory:product_group_edit", args=[self.group.pk])
        form = {
            "name": self.group.name, "asin": self.group.asin, "category": self.first.pk,
            "extra_categories": [self.first.pk, self.second.pk], "edit_sections": "1",
            "variants-TOTAL_FORMS": 1, "variants-INITIAL_FORMS": 1,
            "variants-0-variant_id": self.item.pk, "variants-0-sku": self.item.sku, "variants-0-price": self.item.price,
            "variants-0-is_listed": "on",
        }
        self.assertEqual(self.client.post(url, form).status_code, 302)
        self.assertEqual(list(self.group.extra_categories.all()), [self.second])
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.sku, self.item.reserved), (50, "SHRIMP-1", 0))
        for category in ("", self.first.pk, self.second.pk):
            page = self.shop.get(reverse("shop:catalog"), {"category": category, "q": "Shrimp"})
            self.assertEqual(len(page.context["rows"]), 1)
            self.assertEqual(page.context["category_key"], str(category))
            self.assertContains(page, self.item.name)
        self.assertContains(self.client.get(reverse("factory:products"), {"category": self.second.pk}), self.item.sku)
        self.shop.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.assertContains(self.shop.get(reverse("shop:catalog")), "White Shrimp")
        self.assertEqual(self.client.post(url, {k: v for k, v in form.items() if k != "extra_categories"}).status_code, 302)
        self.assertFalse(self.group.extra_categories.exists())

    def test_card_uses_selected_section_without_changing_the_product_or_cart(self):
        self.group.extra_categories.add(self.second)
        self.second.english_name = "Seafood"
        self.second.save(update_fields=["english_name"])
        for section, expected, amount in (
            (self.first.pk, "冰鲜", 1), (self.second.pk, "海鲜", 2),
            (self.first.pk, "冰鲜", 0), ("", "冰鲜", 0), ("bad", "冰鲜", 0),
        ):
            with self.subTest(section=section, amount=amount):
                response = self.shop.get(reverse("shop:catalog"), {"category": section, "q": "Shrimp"})
                self.assertContains(response, f'<p class="shop-product-category">{expected}</p>', count=1)
                self.assertEqual(response.context["rows"][0]["variant"].pk, self.item.pk)
                if amount:
                    response = self.shop.post(reverse("shop:live_cart"), {"product": self.item.pk, "delta": amount},
                                              HTTP_IDEMPOTENCY_KEY=str(uuid4()))
                    self.assertEqual(response.status_code, 200)
        self.assertEqual(CartItem.objects.get(customer=self.a, product=self.item).quantity, 3)
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved, self.item.group.category_id), (50, 0, self.first.pk))
        self.shop.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        for section, expected in ((self.first.pk, "冰鲜"), (self.second.pk, "Seafood")):
            page = self.shop.get(reverse("shop:catalog"), {"category": section})
            self.assertContains(page, f'<p class="shop-product-category">{expected}</p>', count=1)

    def test_uncategorized_and_disabled_filters_use_safe_labels(self):
        self.first.is_active = False
        self.first.save(update_fields=["is_active"])
        self.group.extra_categories.add(self.second)
        for section, expected in (("uncategorized", "未分类"), (self.second.pk, "海鲜")):
            page = self.shop.get(reverse("shop:catalog"), {"category": section})
            self.assertContains(page, f'<p class="shop-product-category">{expected}</p>', count=1)
        page = self.shop.get(reverse("shop:catalog"), {"category": self.first.pk})
        self.assertNotContains(page, 'class="shop-product-category"')
        self.assertNotContains(page, self.first.name)

    def test_manual_family_shows_selected_section_even_with_different_primary_categories(self):
        family = uuid4()
        sibling = ProductGroup.objects.create(name="白虾", category=self.second)
        Product.objects.create(name=sibling.name, group=sibling, sku="SHRIMP-2", stock=5,
                               price=Decimal("3.00"), is_listed=True)
        self.group.extra_categories.add(self.second)
        for group, size in ((self.group, "L"), (sibling, "S")):
            ProductDisplayRule.objects.create(group=group, family=family, title="虾", axis="size", value=size)
        page = self.shop.get(reverse("shop:catalog"), {"category": self.second.pk})
        self.assertEqual(len(page.context["rows"]), 1)
        self.assertContains(page, '<p class="shop-product-category">海鲜</p>', count=1)
        self.assertNotContains(self.shop.get(reverse("shop:catalog")), 'class="shop-product-category"')

    def test_hidden_extra_blocks_all_categories_explicit_grants_and_cart_lookup(self):
        self.group.extra_categories.add(self.second)
        ProductCustomerOffer.objects.create(customer=self.a, product=self.item, price=Decimal("2.00"))
        CustomerCategoryRestriction.objects.create(customer=self.a, category=self.second)
        self.assertFalse(customer_catalog(self.a).exists())
        self.assertTrue(customer_catalog(self.b).exists())
        self.assertNotContains(self.shop.get(reverse("shop:catalog"), {"category": self.first.pk}), self.item.name)
        self.assertEqual(self.shop.get(reverse("shop:product_detail", args=[self.group.pk])).status_code, 404)
        edit = reverse("factory:category_edit", args=[self.second.pk])
        self.client.post(edit, {"name": self.second.name, "is_internal": "on"})
        self.assertFalse(customer_catalog(self.b).exists())
        self.assertEqual(self.client.post(edit, {"name": self.second.name}).status_code, 409)
        self.assertFalse(customer_catalog(self.b).exists())
        self.item.is_listed = False
        self.item.save()
        self.assertFalse(_batch_products(self.b, [self.item.pk]).exists())
        self.item.is_listed = True
        self.item.save()
        self.assertEqual(self.client.post(edit, {"name": self.second.name, "internal_before": "1"}).status_code, 302)
        self.assertTrue(customer_catalog(self.b).exists())
        self.assertFalse(customer_catalog(self.a).exists())

    def test_import_price_header_keeps_the_original_dollar_template(self):
        self.assertEqual(HEADERS[4], "價格 (USD)")
        for header in ("價格 ($)", "价格 (USD)", "價格 (CNY)"):
            headers = (*HEADERS[:4], header, *HEADERS[5:])
            preview = self.client.post(self.upload, {"sheet": book(FIXED, headers=headers)})
            if header == "價格 (CNY)":
                self.assertContains(preview, "表头与商品模板不一致")
            else:
                self.assertIn("preview", preview.context)
        self.assertEqual(Product.objects.count(), 1)

    def test_import_preview_bilingual_hidden_var_and_duplicate_rows(self):
        template = self.client.get(reverse("factory:import_template"))
        workbook = load_workbook(BytesIO(b"".join(template.streaming_content)))
        self.assertEqual(tuple(c.value for c in workbook.active[1])[:8], HEADERS)
        workbook.close()
        preview = self.client.post(self.upload, {"sheet": book(
            FIXED, WEIGHED, ("Special Purchase", "買貨", "後台操作", "Backend (隱藏)"),
            ("", "", "飲料", "Drinks"), (*FIXED[:2], "飲料", "Drinks", *FIXED[4:]),
        )})
        self.assertContains(preview, "VAR")
        self.assertContains(preview, "Special Purchase")
        self.assertEqual(Product.objects.count(), 1)
        self.assertFalse(InventoryCategory.objects.filter(name="食品").exists())
        token = preview.context["preview"]
        self.assertContains(self.client.post(self.upload, {"preview": token}), "每箱预估磅数")
        self.assertEqual(Product.objects.count(), 1)
        payload = {"preview": token, "weight_3": "22.75"}
        self.assertEqual(self.client.post(self.upload, payload).status_code, 302)
        self.assertEqual(Product.objects.count(), 3)
        self.assertTrue(InventoryCategory.objects.get(name="後台操作").is_internal)
        item = Product.objects.get(name=WEIGHED[1])
        self.assertTrue(item.sold_by_case and item.price_per_pound)
        self.assertEqual(item.weight_lb, Decimal("22.750"))
        self.assertFalse(item.taxable or item.is_listed or item.stock or item.reserved)
        self.assertEqual(item.currency, "USD")
        greens = Product.objects.get(name=FIXED[1])
        self.assertEqual(greens.group.extra_categories.get().name, "飲料")
        self.assertTrue(greens.taxable)
        self.assertFalse(greens.price_per_pound)
        self.assertEqual(greens.group.english_name, FIXED[0])
        self.assertContains(self.client.post(self.upload, payload), "重复")
        self.assertEqual(Product.objects.count(), 3)
        self.item.refresh_from_db()
        self.assertEqual((self.item.currency, self.item.stock), ("USD", 50))

    def test_import_invalid_stale_rollback_permission_and_tampering(self):
        for row in ((*FIXED[:4], "=1+1", *FIXED[5:]), (*FIXED[:5], "foo", *FIXED[6:]),
                    (*FIXED[:6], "VAR", "N"), (*FIXED[:4], -1, *FIXED[5:]),
                    ("Test", self.item.name, *FIXED[2:])):
            response = self.client.post(self.upload, {"sheet": book(WEIGHED, row)})
            self.assertTrue(response.context["error"])
            self.assertNotIn("preview", response.context)
        self.assertEqual(self.shop.get(self.upload).status_code, 403)
        self.assertEqual(self.shop.get(reverse("factory:import_template")).status_code, 403)
        response = self.client.post(self.upload, {"sheet": book(FIXED)})
        token = response.context["preview"]
        self.assertContains(self.client.post(self.upload, {"preview": token + "x"}), "预览已过期")
        with patch("store.catalog_import.Product.objects.create", side_effect=IntegrityError()):
            self.assertContains(self.client.post(self.upload, {"preview": token}), "预览已过期")
        self.assertFalse(InventoryCategory.objects.filter(name="食品").exists())
        InventoryCategory.objects.create(name="食品", is_internal=True)
        self.assertContains(self.client.post(self.upload, {"preview": token}), "冲突")
        self.assertEqual(Product.objects.count(), 1)
        self.assertEqual(ProductGroup.objects.count(), 1)

    def product_ticket(self):
        return self.client.get(reverse("factory:product_detail", args=[self.item.pk])).context["discount_ticket"]

    def item_discount(self, rate, ticket=None):
        return self.client.post(reverse("factory:product_discount", args=[self.item.pk]), {
            "ticket": ticket or self.product_ticket(), "rate": rate,
        })

    def customer_discount(self, customer, value):
        page = self.client.get(reverse("factory:customer_detail", args=[customer.pk]))
        return self.client.post(reverse("factory:customer_discount", args=[customer.pk]), {
            "ticket": page.context["discount_ticket"], "rate": value,
        })

    def price(self, account):
        return customer_catalog(account).get(pk=self.item.pk).customer_price

    def test_customer_discount_does_not_stack_and_checkout_rechecks_prices(self):
        self.assertEqual(self.item_discount("8").status_code, 302)
        self.assertEqual(self.price(self.a), Decimal("8.04"))
        self.assertContains(self.shop.get(reverse("shop:catalog")), "单品折扣")
        self.assertEqual(self.customer_discount(self.a, "9").status_code, 302)
        self.customer_discount(self.b, "7.5")
        self.assertEqual(self.price(self.a), Decimal("9.05"))
        self.assertEqual(self.price(self.b), Decimal("7.54"))
        self.assertContains(self.shop.get(reverse("shop:catalog")), "专属折扣")
        CartItem.objects.create(customer=self.a, product=self.item, quantity=2)
        self.assertContains(self.shop.get(reverse("shop:cart")), "9.05")
        with self.assertRaises(ValidationError):
            checkout(self.a, {self.item.pk: (2, Decimal("8.04"))}, uuid4())
        self.assertFalse(Order.objects.exists())
        order = checkout(self.a, {self.item.pk: (2, Decimal("9.05"))}, uuid4())
        self.assertEqual(order.total, Decimal("18.10"))
        offer = ProductCustomerOffer.objects.create(customer=self.a, product=self.item, price=Decimal("7.00"))
        self.assertEqual(self.price(self.a), Decimal("7.00"))
        self.assertEqual(self.price(self.b), Decimal("7.54"))
        self.customer_discount(self.b, 10)
        self.assertEqual(self.price(self.b), Decimal("8.04"))
        self.assertEqual(order.lines.get().unit_price, Decimal("9.05"))
        preview = self.client.post(reverse("factory:order_transfer", args=[order.pk]), {
            "revision": order.warehouse_revision, "target": self.b.pk,
        })
        self.assertEqual(preview.context["new_order"].total, Decimal("16.08"))
        self.assertEqual(self.item_discount("5").status_code, 302)
        self.assertEqual(self.price(self.b), Decimal("5.03"))
        self.assertEqual(self.price(self.a), offer.price)
        review = self.client.get(reverse("factory:customer_price_review"), {"product": self.item.pk})
        self.assertEqual({r["customer"].pk: r["customer_price"] for r in review.context["rows"]},
                         {self.a.pk: Decimal("7.00"), self.b.pk: Decimal("5.03")})
        self.item.refresh_from_db()
        self.assertEqual((self.item.price, self.item.stock, self.item.reserved), (Decimal("10.05"), 50, 2))
        self.item_discount("10")
        self.assertEqual(self.price(self.b), Decimal("10.05"))

    def test_discount_ticket_stale_below_cost_and_invalid_values(self):
        self.item.cost_price = Decimal("8.00")
        self.item.save()
        ticket = self.product_ticket()
        for rate in ("-0.001", "abc", "10.001", "9.1234", "5", ""):
            self.item_discount(rate, ticket=ticket)
            self.customer_discount(self.a, rate)
        self.client.post(reverse("factory:product_discount", args=[self.item.pk]), {
            "ticket": ticket, "discount_kind": "amount", "discount_value": "1", "rate": "9"
        })
        self.assertFalse(CustomerDiscount.objects.exists())
        self.assertEqual(self.price(self.a), Decimal("10.05"))
        self.item_discount("9", ticket=ticket)
        self.item_discount("8", ticket=ticket)
        self.assertEqual(self.price(self.a), Decimal("9.05"))
        self.client.force_login(self.worker)
        self.assertEqual(self.item_discount(10, ticket=ticket).status_code, 403)
        self.assertEqual(self.client.post(reverse("factory:customer_discount", args=[self.a.pk])).status_code, 403)

    def test_edit_list_price_below_existing_discount_is_blocked_in_both_editors(self):
        Product.objects.filter(pk=self.item.pk).update(discount_kind="amount", discount_value="2.00")
        detail = self.client.get(reverse("factory:product_detail", args=[self.item.pk]))
        self.assertContains(detail, "已保留历史固定减免")
        self.assertNotContains(detail, 'name="discount_kind"')
        self.assertEqual(detail.context["discount_rate"], "")
        response = self.client.post(reverse("factory:product_edit", args=[self.item.pk]), {
            "sku": self.item.sku, "name": self.item.name, "currency": self.item.currency, "price": "1",
        })
        self.assertContains(response, "折扣金额不能超过")
        group_response = self.client.post(reverse("factory:product_group_edit", args=[self.group.pk]), {
            "name": self.group.name, "asin": self.group.asin, "category": self.first.pk,
            "variants-TOTAL_FORMS": 1, "variants-INITIAL_FORMS": 1, "variants-0-variant_id": self.item.pk,
            "variants-0-sku": self.item.sku, "variants-0-price": "1", "variants-0-is_listed": "on",
        })
        self.assertContains(group_response, "折扣金额不能超过")
        self.item.refresh_from_db()
        self.assertEqual(self.item.price, Decimal("10.05"))
        self.assertEqual(self.price(self.a), Decimal("8.05"))

    def test_discount_by_weight_uses_per_pound_rate_and_preserves_cart_unit(self):
        self.item.price_per_pound = self.item.sold_by_case = True
        self.item.weight_lb = Decimal("2.5")
        self.item.save()
        self.item_discount("9")
        self.customer_discount(self.a, "8")
        self.assertEqual(self.price(self.a), Decimal("8.04"))
        self.assertEqual(self.price(self.b), Decimal("9.05"))
        CartItem.objects.create(customer=self.a, product=self.item, quantity=2)
        line = checkout(self.a, {self.item.pk: (2, Decimal("8.04"))}, uuid4()).lines.get()
        self.assertEqual((line.unit_price, line.quantity, line.subtotal), (Decimal("8.04"), 2, Decimal("40.20")))
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (50, 2))

    def test_preview_rates_admin_review_and_no_discount(self):
        details = reverse("factory:product_detail", args=[self.item.pk])
        account = reverse("factory:customer_detail", args=[self.a.pk])
        review = reverse("factory:customer_price_review")
        def rows():
            return {r["customer"].pk: r for r in self.client.get(review, {"product": self.item.pk}).context["rows"]}
        for url in (details, account):
            page = self.client.get(url)
            self.assertEqual(page.context["discount_rate"], "10")
            self.assertContains(page, 'name="rate"')
            self.assertContains(page, 'step="0.001" min="0" max="10"')
            self.assertNotContains(page, 'name="discount_value"')
        original = rows()
        self.assertEqual(original[self.a.pk]["customer_price"], Decimal("10.05"))
        self.assertIsNone(original[self.b.pk]["discount_value"])
        self.item_discount("8.5")
        self.customer_discount(self.a, "9.125")
        self.assertEqual(self.client.get(details).context["discount_rate"], "8.5")
        self.assertEqual(self.client.get(account).context["discount_rate"], "9.125")
        self.assertEqual(CustomerDiscount.objects.get(customer=self.a).percent, Decimal("8.75"))
        active = rows()
        for key, value, price in ((self.a, "9.125", "9.17"), (self.b, "8.5", "8.54")):
            row = active[key.pk]
            self.assertEqual(row["discount_value"], Decimal(value))
            self.assertEqual(row["customer_price"], Decimal(price))
            self.assertEqual(row["customer_price"], self.price(key))
        self.customer_discount(self.a, "0")
        self.assertEqual(self.price(self.a), Decimal(0))
        self.customer_discount(self.a, "10")
        self.assertEqual(self.price(self.a), Decimal("8.54"))
        self.item_discount("0")
        self.assertEqual(self.price(self.b), Decimal(0))
        self.item_discount("10")
        self.assertEqual(self.price(self.a), Decimal("10.05"))
