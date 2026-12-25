from decimal import Decimal
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.factory_forms import MAX_VARIANTS
from store.models import Currency, IncomingStock, Product, ProductGroup, StockMovement


class IncomingVariantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("variant-registration-warehouse")
        cls.worker.groups.add(Group.objects.create(name=WAREHOUSE_GROUP))
        cls.customer = users.create_user("variant-registration-customer")
        cls.customer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        cls.group = ProductGroup.objects.create(name="收货变体测试", asin="B000VR0001", option_names=["包装", "重量"])
        cls.existing = Product.objects.create(
            group=cls.group, name=cls.group.name, option_values=["BOX", "1 kg"],
            sku="EXISTING-BOX", asin="B000VR0001", price=9, stock=7, is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.worker)
        self.url = reverse("factory:incoming_variant_new")
        self.fragment = f"{self.url}?fragment=1"

    def variant_fields(self, **overrides):
        return {
            "group": self.group.pk, "option_value_1": "袋装", "option_value_2": "2 kg",
            "sku": "variant-bag", "price": "12.30", **overrides,
        }

    def test_warehouse_can_create_variant_and_select_it_for_registration(self):
        picker = self.client.get(self.fragment)
        self.assertTemplateUsed(picker, "factory/incoming_variant_fields.html")
        self.assertContains(picker, self.group.name)
        selected = self.client.get(self.url, {"fragment": 1, "group": self.group.pk})
        self.assertEqual(list(selected.context["form"].fields), [
            "asin", "option_value_1", "option_value_2", "sku", "price", "currency",
        ])
        self.assertTrue(selected.context["form"].fields["asin"].disabled)
        self.assertContains(selected, "包装")
        self.assertContains(selected, "重量")
        self.assertIn("no-store", selected["Cache-Control"])

        response = self.client.post(
            self.fragment, self.variant_fields(initial_stock=500, is_listed="on", currency=Currency.USD),
        )
        product = self.group.variants.get(sku="VARIANT-BAG")
        self.assertEqual(response.json(), {
            "id": str(product.pk), "label": f"{self.group.name} · 包装: 袋装 · 重量: 2 kg · VARIANT-BAG",
        })
        self.assertEqual(product.asin, self.group.asin)
        self.assertEqual(product.option_values, ["袋装", "2 kg"])
        self.assertEqual(product.price, Decimal("12.30"))
        self.assertEqual(product.currency, Currency.USD)
        self.assertEqual(product.stock, 0)
        self.assertFalse(product.is_listed)
        self.assertFalse(IncomingStock.objects.exists())
        self.assertFalse(StockMovement.objects.exists())
        registration = self.client.get(reverse("factory:incoming_new"))
        self.assertIn(product, registration.context["form"].fields["product"].queryset)

    def test_separate_page_fallback_can_create_a_variant(self):
        page = self.client.get(self.url, {"group": self.group.pk})
        self.assertTemplateUsed(page, "factory/incoming_variant.html")
        response = self.client.post(self.url, self.variant_fields())
        self.assertContains(response, "规格已保存")
        self.assertContains(response, "VARIANT-BAG")
        self.assertContains(response, reverse("factory:incoming_new"))
        self.assertEqual(self.group.variants.count(), 2)

    def test_typing_existing_product_name_opens_its_variant_fields(self):
        name = "手工 Rice & Sesame"
        self.group.name = name
        self.group.save(update_fields=["name"])
        lookup_url = f"{self.url}?product_name={quote(name, safe='')}"
        picker = self.client.get(self.fragment)
        self.assertContains(picker, 'name="product_name"')
        self.assertNotContains(picker, "<datalist")
        self.assertContains(picker, "data-incoming-variant-choices")
        self.assertContains(picker, f'href="{lookup_url}"')
        self.assertContains(picker, "手工 Rice &amp; Sesame")

        standalone = self.client.get(lookup_url)
        self.assertTemplateUsed(standalone, "factory/incoming_variant.html")
        self.assertContains(standalone, 'name="option_value_1"')
        selected = self.client.get(self.fragment, {"product_name": f"  {name}  "})
        self.assertEqual(list(selected.context["form"].fields)[1:3], ["option_value_1", "option_value_2"])
        self.assertContains(selected, "包装")
        self.assertContains(selected, "重量")
        self.assertEqual(ProductGroup.objects.count(), 1)
        self.assertEqual(self.group.variants.count(), 1)

    def test_typing_new_product_creates_unlisted_variant_and_selectable_product(self):
        name = "手动填写的商品"
        draft = self.client.get(self.fragment, {"product_name": name})
        for field in ("option_value_1", "sku", "asin", "price"):
            self.assertContains(draft, f'name="{field}"')
        self.assertNotContains(draft, 'name="option_value_2"')
        self.assertFalse(ProductGroup.objects.filter(name=name).exists())

        response = self.client.post(self.fragment, {
            "product_name": name, "option_value_1": "500 克", "sku": "manual-entry",
            "asin": "b000vr0004", "price": "6.50", "initial_stock": "50", "is_listed": "on",
        })
        product = Product.objects.get(sku="MANUAL-ENTRY")
        self.assertEqual(response.json()["id"], str(product.pk))
        self.assertIn(name, response.json()["label"])
        self.assertEqual(product.group.name, name)
        self.assertEqual(len(product.group.option_names), 1)
        self.assertEqual(product.option_values, ["500 克"])
        self.assertEqual(product.asin, "B000VR0004")
        self.assertEqual(product.price, Decimal("6.50"))
        self.assertEqual(product.stock, 0)
        self.assertFalse(product.is_listed)
        self.assertFalse(IncomingStock.objects.exists())
        self.assertFalse(StockMovement.objects.exists())
        registration = self.client.get(reverse("factory:incoming_new"))
        self.assertIn(product, registration.context["form"].fields["product"].queryset)

    def test_rejected_new_variant_never_leaves_an_empty_product_group(self):
        name = "重复编码的试录商品"
        response = self.client.post(self.fragment, {
            "product_name": name, "option_value_1": "袋装", "sku": self.existing.sku,
            "asin": "B000VR0005", "price": "9.00",
        })
        self.assertContains(response, "已被使用")
        self.assertContains(response, name)
        self.assertFalse(ProductGroup.objects.filter(name=name).exists())
        self.assertEqual(Product.objects.count(), 1)

    def test_typing_an_ambiguous_name_requires_a_specific_product(self):
        duplicate = ProductGroup.objects.create(name=self.group.name, option_names=["颜色"])
        response = self.client.get(self.fragment, {"product_name": self.group.name})
        self.assertContains(response, 'name="group"')
        self.assertContains(response, f'<option value="{self.group.pk}"')
        self.assertContains(response, f'<option value="{duplicate.pk}"')
        self.assertNotContains(response, 'name="sku"')
        self.assertEqual(Product.objects.count(), 1)

    def test_new_product_submission_is_rejected_if_the_name_has_appeared(self):
        name = "Fresh Test Product"
        draft = self.client.get(self.fragment, {"product_name": name})
        self.assertContains(draft, 'name="sku"')
        existing = ProductGroup.objects.create(name=name.lower(), option_names=["颜色"])
        response = self.client.post(self.fragment, {
            "product_name": name, "option_value_1": "袋装", "sku": "stale-name",
            "asin": "B000VR0005", "price": "9.00",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ProductGroup.objects.filter(name__iexact=name).count(), 1)
        self.assertFalse(existing.variants.exists())
        self.assertEqual(Product.objects.count(), 1)

    def test_existing_single_variant_group_requires_specification_names(self):
        single = ProductGroup.objects.create(name="单规格商品")
        Product.objects.create(group=single, name=single.name, sku="SINGLE", asin="B000VR0003", price=9)
        response = self.client.get(self.url, {"fragment": 1, "group": single.pk})
        self.assertContains(response, "请先在管理变体中为单规格商品设置规格名称")
        self.assertNotContains(response, 'name="sku"')
        forged = self.client.post(self.fragment, self.variant_fields(group=single.pk))
        self.assertEqual(forged.status_code, 200)
        self.assertEqual(single.variants.count(), 1)

    def test_duplicate_codes_and_normalized_combination_do_not_create_variant(self):
        conflicts = (
            {"sku": self.existing.sku.lower()},
            {"option_value_1": "ｂｏｘ", "option_value_2": "1 KG"},
        )
        for fields in conflicts:
            with self.subTest(fields=fields):
                response = self.client.post(self.fragment, self.variant_fields(**fields))
                self.assertContains(response, "已被使用")
                self.assertTrue(response.context["form"].errors)
                self.assertEqual(self.group.variants.count(), 1)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.stock, 7)
        self.assertFalse(StockMovement.objects.exists())

    def test_group_variant_limit_matches_catalog_guard(self):
        Product.objects.bulk_create([
            Product(group=self.group, name=self.group.name, option_values=[f"BOX {index}", "1 kg"],
                    sku=f"CAPPED-{index}", asin=f"B000MX{index:04d}", price=10)
            for index in range(MAX_VARIANTS - 1)
        ])
        response = self.client.post(self.fragment, self.variant_fields())
        self.assertContains(response, "生成的变体超出本商品可添加的数量")
        self.assertEqual(self.group.variants.count(), MAX_VARIANTS)

    def test_customers_and_anonymous_users_cannot_create_variants(self):
        buyer = Client()
        buyer.force_login(self.customer)
        self.assertEqual(buyer.get(self.fragment).status_code, 403)
        self.assertEqual(buyer.post(self.fragment, self.variant_fields()).status_code, 403)
        anonymous = Client().post(self.fragment, self.variant_fields())
        self.assertEqual(anonymous.status_code, 302)
        self.assertTrue(anonymous["Location"].startswith(reverse("factory_login")))
        self.assertEqual(self.group.variants.count(), 1)
