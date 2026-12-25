from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings

from store.access import CUSTOMER_GROUP
from store.models import AuditEvent, CartItem, InventoryCategory, Order, Product, ProductGroup, StockMovement


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ProductVariantsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.admin = users.objects.create_superuser("variant-factory")
        cls.customer = users.objects.create_user("variant-customer")
        cls.customer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))

    def setUp(self):
        self.factory = Client()
        self.factory.force_login(self.admin)
        self.shop = Client()
        self.shop.force_login(self.customer)

    def variant_form(self, *, codes=("PORK", "CHIVE"), options=("猪肉", "韭菜"), initial_forms=0, ids=()):
        data = {
            "name": "测试饺子",
            "asin": "B00000VA01",
            "option_name_1": "口味",
            "option_name_2": "包装",
            "variants-TOTAL_FORMS": len(codes),
            "variants-INITIAL_FORMS": initial_forms,
        }
        for index, (code, option) in enumerate(zip(codes, options, strict=True)):
            base = f"variants-{index}-"
            data.update({base + key: value for key, value in {
                "variant_id": str(ids[index]) if index < len(ids) else "",
                "option_value_1": option, "option_value_2": "20个",
                "sku": f"TEST-{code}",
                "price": "16.00" if index == 0 else "12.00",
                "initial_stock": 4 if index == 0 else 0,
                "is_listed": "on",
            }.items()})
        return data

    def test_grouped_listing_and_variant_checkout(self):
        response = self.factory.post("/factory/products/new/", self.variant_form())
        self.assertEqual(response.status_code, 302)
        group = ProductGroup.objects.get()
        self.assertRedirects(response, f"/factory/product-groups/{group.pk}/edit/")
        self.assertEqual(group.option_names, ["口味", "包装"])
        pork = group.variants.get(sku="TEST-PORK")
        chive = group.variants.get(sku="TEST-CHIVE")
        self.assertEqual((group.asin, pork.asin, chive.asin), ("B00000VA01",) * 3)
        self.assertEqual((pork.stock, chive.stock), (4, 0))
        self.assertEqual(StockMovement.objects.get(product=pork).balance_after, 4)

        catalog = self.shop.get("/shop/")
        self.assertEqual(len(catalog.context["page"].object_list), 1)
        self.assertContains(catalog, f"/shop/products/{group.pk}/")
        self.assertContains(catalog, "加入购物车")
        self.assertEqual(len(self.shop.get(f"/shop/?q={pork.asin}").context["page"].object_list), 1)
        pork_page = self.shop.get(f"/shop/products/{group.pk}/?variant={pork.pk}")
        self.assertContains(pork_page, "16.00")
        self.assertContains(pork_page, f'action="/shop/cart/{pork.pk}/add/"')
        chive_page = self.shop.get(f"/shop/products/{group.pk}/?option_0=韭菜&option_1=20个")
        self.assertContains(chive_page, "暂不可下单")
        self.assertContains(chive_page, "12.00")
        self.shop.post(f"/shop/cart/{chive.pk}/add/", {"quantity": 1})
        self.assertFalse(CartItem.objects.filter(customer=self.customer).exists())

        self.shop.post(f"/shop/cart/{pork.pk}/add/", {"quantity": 2})
        cart = self.shop.get("/shop/cart/")
        self.assertContains(cart, "猪肉")
        self.assertContains(cart, "20个")
        review = self.shop.post("/shop/checkout/", {"selected": pork.pk})
        response = self.shop.post("/shop/checkout/confirm/", {"quote": review.context["quote"]})
        order = Order.objects.get()
        self.assertRedirects(response, f"/shop/orders/{order.pk}/")
        line = order.lines.get()
        self.assertEqual((line.product_id, line.sku, order.total), (pork.pk, pork.sku, Decimal("32.00")))
        self.assertIn("猪肉", line.variant_label)
        self.assertIn("包装", line.variant_label)
        rename = self.variant_form(options=("白菜", "韭菜"), initial_forms=2, ids=(pork.pk, chive.pk))
        blocked = self.factory.post(f"/factory/product-groups/{group.pk}/edit/", rename)
        self.assertContains(blocked, "已有订单的变体不能更换规格组合")
        pork.refresh_from_db()
        chive.refresh_from_db()
        self.assertEqual(pork.option_values, ["猪肉", "20个"])
        self.assertEqual((pork.stock, pork.reserved, chive.stock, chive.reserved), (4, 2, 0, 0))

        for action in ("transit", "close"):
            self.assertEqual(self.factory.post(f"/factory/orders/{order.pk}/{action}/", {}).status_code, 302)
        report = self.factory.get("/factory/sales/?days=1&sort=desc")
        self.assertContains(report, "sales-list")
        self.assertContains(report, "猪肉")
        self.assertContains(report, "韭菜")
        self.assertEqual([(row["sku"], row["units"]) for row in report.context["page"].object_list], [(pork.sku, 2), (chive.sku, 0)])

    def test_duplicate_combination_is_rejected_and_variants_can_be_appended(self):
        invalid = self.variant_form(options=("同一口味", "同一口味"))
        self.assertEqual(self.factory.post("/factory/products/new/", invalid).status_code, 200)
        self.assertFalse(ProductGroup.objects.exists())
        self.assertFalse(Product.objects.exists())

        self.factory.post("/factory/products/new/", self.variant_form())
        group = ProductGroup.objects.get()
        pork = group.variants.get(sku="TEST-PORK")
        chive = group.variants.get(sku="TEST-CHIVE")
        change = self.variant_form(
            codes=("PORK", "CHIVE", "SHRIMP"), options=("猪肉", "韭菜", "虾仁"),
            initial_forms=2, ids=(pork.pk, chive.pk),
        )
        change["variants-0-initial_stock"] = 80
        change["variants-2-initial_stock"] = 3
        response = self.factory.post(f"/factory/product-groups/{group.pk}/edit/", change)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(group.variants.count(), 3)
        self.assertEqual(group.variants.get(sku="TEST-SHRIMP").stock, 3)
        pork.refresh_from_db()
        self.assertEqual(pork.stock, 4)

    def test_sales_tax_settings_can_set_or_clear_each_variant_without_changing_stock(self):
        path = "/factory/products/new/"
        new = self.factory.get(path)
        self.assertNotContains(new, 'name="variants-0-taxable"')
        self.assertContains(new, "期初库存")
        self.assertEqual(self.factory.post(path, self.variant_form()).status_code, 302)
        group = ProductGroup.objects.get()
        pork, chive = group.variants.order_by("pk")
        tax_url = "/factory/settings/sales-tax/"
        self.assertContains(self.factory.get("/factory/settings/"), tax_url)
        self.assertNotContains(self.shop.get("/shop/settings/"), tax_url)
        self.assertEqual(self.shop.get(tax_url).status_code, 403)

        edit_url = f"/factory/product-groups/{group.pk}/edit/"
        self.assertContains(self.factory.get(edit_url), f"{tax_url}?group={group.pk}")
        self.assertNotContains(self.factory.get(edit_url), 'name="variants-0-taxable"')
        settings = self.factory.get(tax_url, {"group": group.pk, "q": pork.sku})
        self.assertContains(settings, pork.sku)
        self.assertNotContains(settings, chive.sku)
        self.assertContains(settings, "设为应税")

        action = f"{tax_url}{pork.pk}/?group={group.pk}"
        self.assertEqual(self.shop.post(action, {"taxable": "1"}).status_code, 403)
        self.assertEqual(self.factory.post(action, {"taxable": "999"}).status_code, 404)
        self.assertRedirects(self.factory.post(action, {"taxable": "1"}), f"{tax_url}?group={group.pk}")
        self.assertEqual(self.factory.post(action, {"taxable": "1"}).status_code, 302)
        editing = self.variant_form(initial_forms=2, ids=(pork.pk, chive.pk))
        editing["variants-0-taxable_present"] = "1"
        self.assertEqual(self.factory.post(edit_url, editing).status_code, 302)
        pork.refresh_from_db()
        self.assertTrue(pork.taxable)
        self.assertContains(self.factory.get(tax_url, {"status": "taxable"}), pork.sku)
        self.assertNotContains(self.factory.get(tax_url, {"status": "taxable"}), chive.sku)

        self.assertEqual(self.factory.post(action, {"taxable": "0"}).status_code, 302)
        pork.refresh_from_db()
        chive.refresh_from_db()
        self.assertEqual((pork.taxable, chive.taxable), (False, False))
        self.assertEqual((pork.stock, pork.reserved, pork.price), (4, 0, Decimal("16.00")))
        self.assertEqual(StockMovement.objects.filter(product=pork).count(), 1)
        tax_changes = [
            (event.before, event.after)
            for event in AuditEvent.objects.filter(target_type="product", target_id=pork.pk).order_by("pk")
            if set(event.after) == {"taxable"}
        ]
        self.assertEqual(tax_changes, [
            ({"taxable": False}, {"taxable": True}), ({"taxable": True}, {"taxable": False}),
        ])

    def test_factory_cost_is_optional_private_and_preserved_on_old_requests(self):
        path = "/factory/products/new/"
        payload = self.variant_form()
        payload["variants-0-cost_price"] = "7.35"
        payload["variants-1-cost_price"] = ""
        listing = self.factory.get(path).content
        self.assertLess(listing.index(b'id="id_variants-0-initial_stock"'), listing.index(b'id="id_variants-0-cost_price"'))
        self.assertEqual(self.factory.post(path, payload).status_code, 302)
        group = ProductGroup.objects.get()
        pork, chive = group.variants.order_by("pk")
        self.assertEqual((pork.cost_price, chive.cost_price), (Decimal("7.35"), None))

        group_edit = f"/factory/product-groups/{group.pk}/edit/"
        variant_edit = f"/factory/products/{pork.pk}/edit/"
        self.assertContains(self.factory.get(group_edit), 'value="7.35"')
        self.assertContains(self.factory.get(variant_edit), 'value="7.35"')
        self.assertEqual(self.shop.get(variant_edit).status_code, 403)
        for url in ("/shop/", f"/shop/products/{group.pk}/?variant={pork.pk}"):
            response = self.shop.get(url)
            self.assertNotContains(response, "7.35")
            self.assertNotContains(response, "cost_price")
        editing = self.variant_form(initial_forms=2, ids=(pork.pk, chive.pk))
        self.assertEqual(self.factory.post(group_edit, editing).status_code, 302)
        self.assertEqual(self.factory.post(variant_edit, {
            "sku": pork.sku, "price": "16.00", "currency": "USD", "is_listed": "on",
        }).status_code, 302)
        pork.refresh_from_db()
        self.assertEqual(pork.cost_price, Decimal("7.35"))

        editing.update({"variants-0-cost_price": "-1", "variants-0-currency": "USD"})
        invalid_cost = self.factory.post(group_edit, editing).context["formset"].forms[0].errors.as_data()["cost_price"]
        self.assertEqual(invalid_cost[0].code, "min_value")
        pork.refresh_from_db()
        self.assertEqual(pork.cost_price, Decimal("7.35"))
        editing.update({"variants-0-cost_price": "7.35", "variants-0-currency": "CNY"})
        self.assertIn("currency", self.factory.post(group_edit, editing).context["formset"].forms[0].errors)
        editing.update({"variants-0-cost_price": "1.05", "variants-0-currency": "USD"})
        self.assertEqual(self.factory.post(group_edit, editing).status_code, 302)
        pork.refresh_from_db()
        self.assertEqual((pork.currency, pork.cost_price), ("USD", Decimal("1.05")))

        standalone = {"sku": pork.sku, "price": "16.00", "currency": "USD", "is_listed": "on", "cost_price": "1.05",
                      "sold_by_case": "on"}
        self.assertContains(self.factory.post(variant_edit, standalone), "更改计价单位时")
        standalone["cost_price"] = ""
        self.assertEqual(self.factory.post(variant_edit, standalone).status_code, 302)
        pork.refresh_from_db()
        self.assertIsNone(pork.cost_price)
        self.assertEqual((pork.stock, pork.reserved), (4, 0))
        self.assertEqual(StockMovement.objects.filter(product=pork).count(), 1)

    def test_listing_form_accepts_all_one_hundred_variant_rows(self):
        codes = tuple(f"BATCH-{index:03}" for index in range(100))
        options = tuple(f"组合{index:03}" for index in range(100))
        data = self.variant_form(codes=codes, options=options)
        data["listing_mode"] = "multiple"
        for index in range(100):
            data.update({
                f"variants-{index}-currency": "USD",
                f"variants-{index}-option_value_3": "",
                f"variants-{index}-units_per_case": "1",
                f"variants-{index}-cost_price": "6.50" if index % 2 == 0 else "",
            })
        self.assertGreater(len(data), 1_000)
        response = self.factory.post("/factory/products/new/", data)
        self.assertEqual(response.status_code, 302)
        group = ProductGroup.objects.get(asin=data["asin"])
        self.assertEqual(group.variants.filter(is_listed=True).count(), 100)
        self.assertEqual(group.variants.filter(cost_price=Decimal("6.50")).count(), 50)
        self.assertEqual(group.variants.get(sku="TEST-BATCH-099").option_values[0], options[-1])

    def test_single_listing_can_be_saved_directly_and_multiple_requires_a_theme(self):
        path = "/factory/products/new/"
        self.assertContains(self.factory.get(path), 'data-variant-mode="single"')
        data = self.variant_form(codes=("SIMPLE",), options=("",))
        data.pop("option_name_1")
        data.pop("option_name_2")
        data.pop("variants-0-option_value_2")
        data["listing_mode"] = "multiple"
        blocked = self.factory.post(path, data)
        self.assertContains(blocked, 'data-variant-mode="multiple"')
        self.assertContains(blocked, "请至少填写一个规格主题。")
        self.assertContains(blocked, "TEST-SIMPLE")
        self.assertFalse(ProductGroup.objects.exists())

        data["listing_mode"] = "single"
        self.assertEqual(self.factory.post(path, data).status_code, 302)
        group = ProductGroup.objects.get()
        self.assertEqual(group.option_names, [])
        self.assertEqual(group.variants.get().stock, 4)

    def test_listing_offer_errors_preserve_variants_and_unlisted_rows_stay_private(self):
        path = "/factory/products/new/"
        data = self.variant_form()
        data["listing_mode"] = "multiple"
        data.pop("variants-1-is_listed")
        data["asin"] = "invalid"
        blocked = self.factory.post(path, data)
        self.assertContains(blocked, 'data-variant-mode="multiple"')
        self.assertContains(blocked, "TEST-PORK")
        self.assertContains(blocked, "TEST-CHIVE")
        self.assertFalse(StockMovement.objects.exists())

        data["asin"] = "B00000VA01"
        self.assertEqual(self.factory.post(path, data).status_code, 302)
        customer = self.shop.get("/shop/")
        self.assertCountEqual(Product.objects.filter(is_listed=True).values_list("sku", flat=True), ["TEST-PORK"])
        self.assertNotContains(customer, "TEST-CHIVE")

    def test_shop_catalog_filters_by_factory_category_and_sku(self):
        breakfast = InventoryCategory.objects.create(name="早餐分类")
        side = InventoryCategory.objects.create(name="配菜分类")
        hidden = InventoryCategory.objects.create(name="隐藏分类", is_active=False)
        empty = InventoryCategory.objects.create(name="未上架分类")
        for name, category, sku, listed in (
            ("包子", breakfast, "BZ-TEST", True), ("饺子", side, "JZ-TEST", True),
            ("馒头", hidden, "MT-TEST", True), ("米饭", None, "MF-TEST", True),
            ("测试草稿", empty, "DRAFT-TEST", False),
        ):
            group = ProductGroup.objects.create(name=name, category=category)
            Product.objects.create(group=group, name=name, sku=sku, asin=f"A{group.pk:09d}",
                                   price=3, stock=5, is_listed=listed)

        all_products = self.shop.get("/shop/")
        for category in (breakfast, side):
            self.assertContains(all_products, category.name)
        for category in (hidden, empty):
            self.assertNotContains(all_products, category.name)

        only_breakfast = self.shop.get("/shop/", {"category": breakfast.pk, "q": "BZ-TEST"})
        self.assertEqual([row["group"].name for row in only_breakfast.context["rows"]], ["包子"])
        self.assertContains(only_breakfast, f'name="category" value="{breakfast.pk}"')
        wrong_category = self.shop.get("/shop/", {"category": side.pk, "q": "BZ-TEST"})
        self.assertEqual(wrong_category.context["rows"], [])
        uncategorized = self.shop.get("/shop/", {"category": "uncategorized"})
        self.assertCountEqual([row["group"].name for row in uncategorized.context["rows"]], ["馒头", "米饭"])

        product = Product.objects.get(sku="BZ-TEST")
        detail_url = f"/shop/products/{product.group_id}/?variant={product.pk}"
        self.assertContains(only_breakfast, f'href="{detail_url}"')
        self.assertContains(only_breakfast, 'action="/shop/cart/add/"')
        response = self.shop.post("/shop/cart/add/", {
            "source": "catalog", "catalog_category": str(breakfast.pk), "catalog_q": "BZ-TEST",
            "quantity": 1, "product": product.pk,
        })
        self.assertRedirects(response, f"/shop/?q=BZ-TEST&category={breakfast.pk}")
        self.assertEqual(CartItem.objects.get(customer=self.customer, product=product).quantity, 1)

        self.factory.post(f"/factory/categories/{breakfast.pk}/status/", {"active": "0"})
        uncategorized = self.shop.get("/shop/", {"category": "uncategorized"})
        self.assertCountEqual([row["group"].name for row in uncategorized.context["rows"]], ["包子", "馒头", "米饭"])

    def test_sold_out_single_spec_can_still_open_its_detail(self):
        group = ProductGroup.objects.create(name="缺货单品")
        product = Product.objects.create(group=group, name=group.name, sku="SOLD-OUT", price=3, is_listed=True)
        catalog = self.shop.get("/shop/")
        path = f"/shop/products/{group.pk}/"
        self.assertContains(catalog, f'href="{path}"')
        self.assertContains(catalog, "暂不可下单")
        detail = self.shop.get(path)
        self.assertEqual(detail.context["selected"], product)
        self.assertContains(detail, "暂不可下单")
        self.assertFalse(CartItem.objects.filter(customer=self.customer).exists())

    def test_sales_period_preset_uses_same_form_and_retains_sort_and_search(self):
        initial = self.factory.get("/factory/sales/")
        self.assertContains(initial, 'name="sort"')
        self.assertContains(initial, 'name="preset_days" value="14"')
        query = urlencode([("days", "7"), ("sort", "asc"), ("q", "TEST-"), ("days", "14")])
        response = self.factory.get(f"/factory/sales/?{query}")
        self.assertEqual(response.context["days"], 14)
        self.assertEqual(response.context["sort"], "asc")
        self.assertEqual(response.context["q"], "TEST-")
        self.assertContains(response, 'value="asc" selected')
