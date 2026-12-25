"""A manual storefront family must never replace factory products or their history."""
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.models import (
    CartItem, InventoryCategory, Order, OrderEvent, OrderLine, Product, ProductCustomerOffer,
    ProductDisplayRule, ProductGroup, StockMovement,
)
from store.services import checkout


class ManualSeriesTests(TestCase):
    title = "商用分餐盒"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.worker = users.create_user("series-worker")
        cls.colleague = users.create_user("other-worker")
        cls.customer = users.create_user("series-buyer")
        Group.objects.get_or_create(name=WAREHOUSE_GROUP)[0].user_set.add(cls.worker, cls.colleague)
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.customer)
        cls.category = InventoryCategory.objects.create(name="餐盒")
        cls.a = cls.product(1, "A 款轻便盒")
        cls.b = cls.product(2, "B 款加厚盒")
        cls.c = cls.product(3, "C 款定制盒")

    @classmethod
    def product(cls, n, name, options=()):
        group = ProductGroup.objects.create(
            name=name, asin=f"M{n:09d}", category=cls.category,
            option_names=["颜色"] if options else [],
        )
        return Product.objects.create(
            group=group, name=name, sku=f"ORIG-{n}", option_values=list(options),
            price=Decimal("12.34"), stock=20, is_listed=True,
        )

    def setUp(self):
        self.client.force_login(self.worker)
        self.buyer = Client()
        self.buyer.force_login(self.customer)
        self.url = reverse("factory:product_series")
        self.inventory = reverse("factory:products")
        self.catalog = reverse("shop:catalog")

    def preview(self, action, *products):
        page = self.client.post(self.url, {
            "action": action, "selected": [p.group_id for p in products], "return_to": self.inventory,
        })
        self.assertEqual(page.status_code, 200)
        for product in products:
            self.assertContains(page, product.name)
        return {"confirmation": page.context["confirmation"], "confirm": "yes"}

    def merge_fields(self, *products, axis="model"):
        fields = self.preview("merge", *products)
        fields.update(title=self.title, axis=axis)
        fields.update({f"value_{p.group_id}": f"V-{n}" for n, p in enumerate(products, 1)})
        return fields

    def submit(self, fields):
        self.assertEqual(self.client.post(self.url, fields).status_code, 302)

    def cards(self, **query):
        page = self.buyer.get(self.catalog, query)
        self.assertEqual(page.status_code, 200)
        return [{choice["product"].pk for choice in row["choices"]} for row in page.context["rows"]]

    @staticmethod
    def snapshot(*tables):
        return {table.__name__: list(table.objects.order_by("pk").values()) for table in tables}

    def test_preview_merge_split_preserve_every_field_in_original_business_records(self):
        item = self.a
        StockMovement.objects.create(product=item, actor=self.worker, kind=StockMovement.Kind.RECEIPT,
                                     quantity_delta=item.stock, balance_after=item.stock)
        CartItem.objects.create(customer=self.customer, product=item, quantity=3)
        order = checkout(self.customer, {item.pk: (3, item.price)}, uuid4())
        item.refresh_from_db()
        self.assertEqual(item.reserved, 3)
        CartItem.objects.create(customer=self.customer, product=self.b, quantity=4)
        tables = (ProductGroup, Product, CartItem, StockMovement, Order, OrderEvent, OrderLine)
        before = self.snapshot(*tables)
        fields = self.merge_fields(item, self.b)
        self.assertFalse(ProductDisplayRule.objects.exists())
        self.assertEqual(self.snapshot(*tables), before)
        self.submit(fields)
        self.assertEqual(self.snapshot(*tables), before)
        rules = ProductDisplayRule.objects.order_by("group_id")
        self.assertEqual(list(rules.values_list("group_id", flat=True)), [item.group_id, self.b.group_id])
        self.assertIsNotNone(rules[0].family)
        self.assertEqual(rules[0].family, rules[1].family)
        self.assertCountEqual(self.cards(), [{item.pk, self.b.pk}, {self.c.pk}])
        split = self.preview("split", item, self.b)
        self.assertCountEqual(self.cards(), [{item.pk, self.b.pk}, {self.c.pk}])
        self.submit(split)
        self.assertCountEqual(self.cards(), [{item.pk}, {self.b.pk}, {self.c.pk}])
        self.assertEqual(self.snapshot(*tables), before)
        self.assertContains(self.buyer.get(reverse("shop:order_detail", args=[order.pk])), item.name)

    def test_visible_options_preserve_prices_and_default_to_a_purchasable_sku(self):
        Product.objects.filter(pk=self.a.pk).update(reserved=self.a.stock)
        ProductCustomerOffer.objects.create(
            product=self.c, customer=self.customer, visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        ProductCustomerOffer.objects.create(product=self.b, customer=self.customer, price="7.89")
        self.submit(self.merge_fields(self.a, self.b, self.c, axis="size"))
        page = self.buyer.get(self.catalog, {"q": self.title})
        self.assertContains(page, self.title)
        self.assertEqual(len(page.context["rows"]), 1)
        row = page.context["rows"][0]
        self.assertEqual(row["cart_variant_id"], self.b.pk)
        self.assertEqual({choice["product"].pk for choice in row["choices"]}, {self.a.pk, self.b.pk})
        detail = self.buyer.get(row["url"])
        self.assertEqual(detail.context["selected"].pk, self.b.pk)
        for response in (page, detail):
            for label in ("V-1", "V-2", "7.89"):
                self.assertContains(response, label)
            for hidden in ("V-3", self.c.name, self.c.sku, self.c.asin):
                self.assertNotContains(response, hidden)
        self.assertEqual(self.cards(q=self.c.sku), [])
        exact = self.buyer.get(self.catalog, {"q": self.a.sku})
        self.assertEqual(exact.context["rows"][0]["cart_variant_id"], self.a.pk)
        self.assertTrue(exact.context["rows"][0]["current_unavailable"])

    def test_existing_variant_matrix_and_checkout_use_original_variant_identity(self):
        first = self.product(4, "双层带盖盒", ["红"])
        sibling = Product.objects.create(
            group=first.group, name=first.name, sku="SECOND-COLOR", price="13.00",
            option_values=["白"], stock=7, is_listed=True,
        )
        other = self.product(5, "保温盒", ["红"])
        self.submit(self.merge_fields(first, other))
        self.assertEqual(self.cards(q=self.title), [{first.pk, sibling.pk, other.pk}])
        for product in (first, sibling, other):
            url = reverse("shop:product_detail", args=[product.group_id], query={"variant": product.pk})
            detail = self.buyer.get(url)
            self.assertEqual(detail.context["selected"].pk, product.pk)
            self.assertEqual(len({tuple(v["values"]) for v in detail.context["variant_data"]["variants"]}), 3)
        for product in (sibling, other):
            added = self.buyer.post(reverse("shop:live_cart"), {"product": product.pk, "delta": 2},
                                    headers={"Idempotency-Key": str(uuid4())})
            self.assertEqual(added.status_code, 200)
        review = self.buyer.post(reverse("shop:checkout"), {"selected": [sibling.pk, other.pk]})
        self.buyer.post(reverse("shop:checkout_confirm"), {"quote": review.context["quote"]})
        self.assertCountEqual(
            OrderLine.objects.values_list("product_id", "sku", "asin", "variant_label", "quantity"),
            [(p.pk, p.sku, p.asin, p.variant_label, 2) for p in (sibling, other)],
        )
        self.assertEqual(Product.objects.get(pk=first.pk).reserved, 0)

    def test_split_only_selected_member_and_keep_the_rest_together(self):
        self.submit(self.merge_fields(self.a, self.b, self.c))
        self.submit(self.preview("split", self.b))
        self.assertCountEqual(self.cards(), [{self.a.pk, self.c.pk}, {self.b.pk}])
        self.assertContains(self.buyer.get(self.catalog), self.b.name)

    def test_split_overrides_automatic_matching_on_both_list_and_detail(self):
        small = self.product(6, "#200 船形纸碗 1000只")
        large = self.product(7, "#300 船形纸碗 500只")
        self.assertEqual(self.cards(q="船形纸碗"), [{small.pk, large.pk}])
        self.submit(self.preview("split", small, large))
        self.assertCountEqual(self.cards(q="船形纸碗"), [{small.pk}, {large.pk}])
        for item in (small, large):
            detail = self.buyer.get(reverse("shop:product_detail", args=[item.group_id]))
            self.assertEqual([int(v["id"]) for v in detail.context["variant_data"]["variants"]], [item.pk])
        self.submit(self.merge_fields(small, large))
        self.assertEqual(self.cards(q=self.title), [{small.pk, large.pk}])

    def test_invalid_selection_or_values_cannot_partially_merge(self):
        a, b = self.a.group_id, self.b.group_id
        for selection in ([], [a], [a, a], [a, -1], [a, b, "bad"], [a, b, 999999]):
            with self.subTest(selection=selection):
                self.client.post(self.url, {"action": "merge", "selected": selection, "confirm": "yes"})
                self.assertFalse(ProductDisplayRule.objects.exists())
        for changes in (
            {"confirm": ""}, {"axis": "unrecognized"}, {f"value_{b}": "   "},
            {f"value_{b}": " V-1 "}, {f"value_{b}": "v-1"}, {f"value_{b}": "X" * 81},
            {"title": "X" * 161}, {"confirmation": "not-a-signed-preview"},
        ):
            with self.subTest(changes=changes):
                fields = self.merge_fields(self.a, self.b)
                self.client.post(self.url, {**fields, **changes})
                self.assertFalse(ProductDisplayRule.objects.exists())

    def test_confirmation_cannot_expand_selection_or_be_used_by_another_user(self):
        fields = self.merge_fields(self.a, self.b)
        before = self.snapshot(ProductGroup, Product)
        self.buyer.post(self.url, fields)
        self.client.force_login(self.colleague)
        self.client.post(self.url, fields)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.worker)
        strict.post(self.url, fields)
        self.assertFalse(ProductDisplayRule.objects.exists())
        self.client.force_login(self.worker)
        self.client.post(self.url, {
            **fields, "selected": [self.a.group_id, self.c.group_id], f"value_{self.c.group_id}": "V-3",
        })
        changed = set(ProductDisplayRule.objects.values_list("group_id", flat=True))
        self.assertIn(changed, [set(), {self.a.group_id, self.b.group_id}])
        self.assertEqual(self.snapshot(ProductGroup, Product), before)

    def test_stale_preview_after_deletion_or_another_merge_never_overwrites_newer_rules(self):
        stale = self.merge_fields(self.a, self.b)
        ProductGroup.objects.filter(pk=self.b.group_id).update(deleted_at=timezone.now())
        self.client.post(self.url, stale)
        self.assertFalse(ProductDisplayRule.objects.exists())
        fields = self.merge_fields(self.a, self.c)
        self.submit(fields)
        before = self.snapshot(ProductDisplayRule)
        self.client.post(self.url, fields)
        self.client.post(self.url, {**fields, "title": "旧页面重复提交"})
        self.assertEqual(self.snapshot(ProductDisplayRule), before)
        split = self.preview("split", self.a, self.c)
        self.submit(split)
        after = self.snapshot(ProductDisplayRule)
        self.client.post(self.url, fields)
        self.assertEqual(self.snapshot(ProductDisplayRule), after)

    def test_filtered_and_single_visible_model_keeps_its_own_manual_label(self):
        self.submit(self.merge_fields(self.a, self.b, axis="model"))
        ProductCustomerOffer.objects.create(
            product=self.b, customer=self.customer, visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        for q in (self.a.sku, self.title, "V-1"):
            response = self.buyer.get(self.catalog, {"q": q})
            self.assertContains(response, "型号: V-1")
            self.assertNotContains(response, "V-2")
            self.assertNotContains(response, self.b.name)
        self.assertEqual(self.cards(q="V-2"), [])
        detail = self.buyer.get(reverse("shop:product_detail", args=[self.a.group_id]))
        self.assertContains(detail, "V-1")
        self.assertNotContains(detail, "V-2")
        self.submit(self.preview("split", self.a))
        self.assertNotContains(self.client.get(self.inventory, {"q": self.title}), self.b.name)
        self.assertEqual(self.cards(q=self.title), [])

    def test_mixed_original_options_and_single_product_can_be_grouped(self):
        box = self.product(9, "无盖盒", ["红色"])
        self.submit(self.merge_fields(self.a, box, axis="size"))
        data = self.buyer.get(reverse("shop:product_detail", args=[self.a.group_id])).context["variant_data"]
        values = {v["id"]: v["values"] for v in data["variants"]}
        self.assertEqual(values[str(box.pk)], ["V-2", "颜色: 红色"])
        self.assertEqual(values[str(self.a.pk)], ["V-1", "标准"])
        response = self.buyer.post(reverse("shop:live_cart"), {"product": box.pk, "delta": 1},
                                   headers={"Idempotency-Key": str(uuid4())})
        self.assertEqual(response.json()["lines"][0]["variant"], "尺寸: V-2 · 颜色: 红色")
        review = self.buyer.post(reverse("shop:checkout"), {"selected": [box.pk]})
        self.assertContains(review, "尺寸: V-2 · 颜色: 红色")

    def test_changed_family_between_reads_falls_back_to_separate_cards(self):
        from unittest.mock import patch
        self.submit(self.merge_fields(self.a, self.b))
        self.submit(self.preview("split", self.b))
        with patch("store.shop.catalog_families", return_value=[[self.a.group_id, self.b.group_id]]):
            self.assertCountEqual(self.cards(), [{self.a.pk}, {self.b.pk}])

    def test_series_help_stays_in_the_factory(self):
        from store.ai_guides import workflow_guide
        query = "怎么合并同款和拆开同款？"
        text, sources = workflow_guide(self.worker, query)
        self.assertIn("确认合并", text)
        self.assertIn("拆开同款", text)
        self.assertEqual(sources[0]["url"], self.inventory)
        self.assertIsNone(workflow_guide(self.customer, query))
