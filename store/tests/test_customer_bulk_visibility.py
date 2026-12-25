from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.tests.account_review import reviewed_post
from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.ai_queries import run_tool
from store.customer_catalog import customer_catalog
from store.customer_terms import PAGE_SIZE
from store.models import CartItem, InventoryCategory, Order, Product, ProductCustomerOffer, ProductGroup, StockMovement
from store.offer_rules import set_customer_offer


Visibility = ProductCustomerOffer.Visibility
DiscountKind = ProductCustomerOffer.DiscountKind


class CustomerBulkVisibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("bulk-visibility-admin")
        cls.first = users.create_user("bulk-visibility-first")
        cls.second = users.create_user("bulk-visibility-second")
        cls.warehouse = users.create_user("bulk-visibility-warehouse")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.first, cls.second)
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        cls.dry = InventoryCategory.objects.create(name="干货样例")
        cls.frozen = InventoryCategory.objects.create(name="冻货样例")

        snack = ProductGroup.objects.create(name="点心样例", category=cls.dry, option_names=["包装"])
        cls.snack_a = Product.objects.create(
            group=snack, name=snack.name, sku="HIDE-SNACK-A", option_values=["方盒"], is_listed=True,
            stock=10, price=Decimal("30.00"), cost_price=Decimal("10.00"),
        )
        cls.snack_b = Product.objects.create(
            group=snack, name=snack.name, sku="HIDE-SNACK-B", option_values=["圆盒"], is_listed=True,
            stock=12, price=Decimal("32.00"),
        )
        cls.snack_unlisted = Product.objects.create(
            group=snack, name=snack.name, sku="HIDE-SNACK-C", option_values=["袋装"], price=Decimal("20.00"),
        )
        cls.rice = cls.make_product("米袋样例", "HIDE-RICE", cls.dry)
        cls.dumpling = cls.make_product("水饺样例", "HIDE-DUMPLING", cls.frozen)
        cls.tea = cls.make_product("茶叶样例", "HIDE-TEA")
        cls.archived = cls.make_product("旧商品", "HIDE-ARCHIVED", cls.dry, archived=True)

    @classmethod
    def make_product(cls, name, sku, category=None, *, archived=False):
        group = ProductGroup.objects.create(name=name, category=category, deleted_at=timezone.now() if archived else None)
        return Product.objects.create(group=group, name=name, sku=sku, price=Decimal("25.00"), stock=10, is_listed=True)

    def setUp(self):
        self.client.force_login(self.admin)
        self.screen = reverse("factory:customer_terms", args=[self.first.pk])
        self.buyer = Client()
        self.buyer.force_login(self.first)
        self.other = Client()
        self.other.force_login(self.second)

    def selected_groups(self, *products, path=None, client=None, **extra):
        return reviewed_post(client or self.client, self.first, path or self.screen, {
            "bulk_action": "hide_products",
            "groups": [product.group_id for product in products],
            **extra,
        })

    def hide_category(self, key, path=None):
        return reviewed_post(self.client, self.first, path or self.screen, {"bulk_action": "hide_category", "category": key})

    def hidden_ids(self):
        return set(ProductCustomerOffer.objects.filter(customer=self.first, visibility=Visibility.HIDDEN)
                   .values_list("product_id", flat=True))

    def test_category_hides_all_current_groups_and_variants_beyond_the_current_page(self):
        groups = ProductGroup.objects.bulk_create([
            ProductGroup(name=f"干货额外商品 {index:02d}", category=self.dry) for index in range(PAGE_SIZE + 2)
        ])
        beyond_page = Product.objects.bulk_create([
            Product(group=group, name=group.name, sku=f"HIDE-EXTRA-{index:02d}", price=15, stock=3, is_listed=True)
            for index, group in enumerate(groups)
        ])
        scoped = reverse("factory:customer_terms", args=[self.first.pk], query={
            "q": self.rice.sku, "scope": "visible", "category": self.dry.pk,
        })
        response = self.hide_category(self.dry.pk, scoped)
        self.assertEqual(response.status_code, 302)
        expected = {self.rice.pk, self.snack_a.pk, self.snack_b.pk, self.snack_unlisted.pk}
        expected.update(product.pk for product in beyond_page)
        self.assertSetEqual(self.hidden_ids(), expected)
        self.assertFalse(customer_catalog(self.first).filter(group__category=self.dry).exists())
        self.assertTrue(customer_catalog(self.first).filter(pk=self.dumpling.pk).exists())
        self.assertEqual(customer_catalog(self.second).filter(group__category=self.dry).count(), len(expected) - 1)

        with self.subTest("a variant listed after the hide remains hidden for this customer"):
            Product.objects.filter(pk=self.snack_unlisted.pk).update(is_listed=True)
            self.assertFalse(customer_catalog(self.first).filter(pk=self.snack_unlisted.pk).exists())
            self.assertTrue(customer_catalog(self.second).filter(pk=self.snack_unlisted.pk).exists())
        self.assertFalse(ProductCustomerOffer.objects.filter(product=self.archived).exists())

    def test_manual_selection_spans_categories_and_preserves_pricing_inventory_and_other_accounts(self):
        offer = set_customer_offer(
            self.admin, self.first.pk, self.snack_a.pk, pricing_mode="formula",
            adjustment=Decimal("2.00"), discount_kind=DiscountKind.PERCENT, discount_value=Decimal("10.00"),
            visibility=Visibility.VISIBLE,
        )
        set_customer_offer(self.admin, self.second.pk, self.snack_a.pk, price=Decimal("26.00"))
        StockMovement.objects.create(
            product=self.snack_a, actor=self.admin, kind=StockMovement.Kind.RECEIPT, quantity_delta=10, balance_after=10,
        )
        for _ in range(2):
            self.assertEqual(self.selected_groups(self.snack_a, self.dumpling).status_code, 302)
        self.assertSetEqual(self.hidden_ids(), {
            self.snack_a.pk, self.snack_b.pk, self.snack_unlisted.pk, self.dumpling.pk,
        })
        offer.refresh_from_db()
        self.assertEqual((
            offer.price, offer.calculation_base, offer.price_adjustment, offer.discount_kind, offer.discount_value,
        ), (Decimal("28.80"), Decimal("30.00"), Decimal("2.00"), DiscountKind.PERCENT, Decimal("10.00")))
        self.snack_a.refresh_from_db()
        self.assertEqual((self.snack_a.stock, self.snack_a.reserved), (10, 0))
        self.assertEqual(list(StockMovement.objects.values_list("quantity_delta", "balance_after")), [(10, 10)])
        self.assertTrue(customer_catalog(self.first).filter(pk=self.rice.pk).exists())
        self.assertEqual(customer_catalog(self.second).get(pk=self.snack_a.pk).customer_price, Decimal("26.00"))
        self.assertTrue(customer_catalog(self.second).filter(pk=self.dumpling.pk).exists())

        restored = reviewed_post(self.client, self.first, self.screen, {
            "product": self.snack_a.pk, "visibility": Visibility.DEFAULT, "expected_currency": self.snack_a.currency,
            "expected_base_price": "30.00", "pricing_mode": "formula", "adjustment": "2.00",
            "rate": "9",
        })
        self.assertEqual(restored.status_code, 302)
        self.assertEqual(customer_catalog(self.first).get(pk=self.snack_a.pk).customer_price, Decimal("28.80"))
        self.assertFalse(customer_catalog(self.first).filter(pk=self.snack_b.pk).exists())

    def test_hidden_product_cannot_be_seen_added_or_checked_out_with_an_earlier_quote(self):
        detail = reverse("shop:product_detail", args=[self.rice.group_id])
        add = reverse("shop:cart_add", args=[self.rice.pk])
        checkout = reverse("shop:checkout")
        self.assertContains(self.buyer.get(detail), self.rice.name)
        self.assertEqual(self.buyer.post(add, {"quantity": 2}).status_code, 302)
        pending_quote = self.buyer.post(checkout, {"selected": self.rice.pk})
        self.assertEqual(pending_quote.status_code, 200)

        self.assertEqual(self.selected_groups(self.rice).status_code, 302)
        self.assertEqual(self.buyer.get(detail).status_code, 404)
        self.assertEqual(self.buyer.post(add, {"quantity": 1}).status_code, 404)
        self.assertNotContains(self.buyer.get(reverse("shop:catalog"), {"q": self.rice.name}), detail)
        results, _ = run_tool(self.first, "catalog_lookup", {"q": self.rice.name})
        self.assertEqual(results["rows"], [])
        cart = self.buyer.get(reverse("shop:cart"))
        self.assertNotContains(cart, self.rice.name)
        self.assertFalse(cart.context["has_checked"])
        self.assertEqual(self.buyer.post(checkout, {"selected": self.rice.pk}).status_code, 400)
        confirmed = self.buyer.post(reverse("shop:checkout_confirm"), {"quote": pending_quote.context["quote"]})
        self.assertEqual(confirmed.status_code, 409)
        self.assertEqual(CartItem.objects.get(customer=self.first, product=self.rice).quantity, 2)
        self.assertFalse(Order.objects.exists())
        self.rice.refresh_from_db()
        self.assertEqual((self.rice.stock, self.rice.reserved), (10, 0))
        self.assertContains(self.other.get(detail), self.rice.name)
        self.assertEqual(self.other.post(add, {"quantity": 1}).status_code, 302)

    def test_uncategorized_option_leaves_categorized_products_visible(self):
        inactive = InventoryCategory.objects.create(name="停用分类样例", is_active=False)
        supplement = self.make_product("补货样例", "HIDE-SUPPLEMENT", inactive)
        filtered = self.client.get(self.screen, {"category": "uncategorized"})
        self.assertEqual([row["product"].pk for row in filtered.context["rows"]], [self.tea.pk])
        self.assertEqual(self.hide_category("uncategorized").status_code, 302)
        self.assertSetEqual(self.hidden_ids(), {self.tea.pk})
        self.assertTrue(customer_catalog(self.first).filter(pk=self.rice.pk).exists())
        self.assertTrue(customer_catalog(self.first).filter(pk=supplement.pk).exists())
        self.assertTrue(customer_catalog(self.second).filter(pk=self.tea.pk).exists())

    def test_invalid_selection_is_atomic_and_customer_or_warehouse_cannot_submit(self):
        for response in (
            self.selected_groups(),
            self.selected_groups(self.rice, self.archived),
            self.hide_category("invalid"),
            self.hide_category(2**63 - 1),
            self.client.post(self.screen, {"bulk_action": "unknown", "groups": [self.rice.group_id]}),
        ):
            self.assertEqual(response.status_code, 400)
        self.assertFalse(ProductCustomerOffer.objects.exists())

        for actor in (self.first, self.warehouse):
            browser = Client()
            browser.force_login(actor)
            self.assertEqual(self.selected_groups(self.rice, client=browser).status_code, 403)
        nonexistent_customer = reverse("factory:customer_terms", args=[self.warehouse.pk])
        self.assertEqual(self.selected_groups(self.rice, path=nonexistent_customer).status_code, 404)
        self.assertFalse(ProductCustomerOffer.objects.exists())
