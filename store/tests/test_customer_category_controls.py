from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.test import Client, TestCase
from django.urls import reverse
from openpyxl import load_workbook

from store.tests.account_review import reviewed_post
from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.ai_queries import run_tool
from store.cart_batch import _batch_products
from store.customer_catalog import customer_catalog
from store.models import (
    AuditEvent, CartItem, CustomerCategoryRestriction, InventoryCategory, Order, Product,
    ProductCustomerOffer, ProductGroup, StockMovement,
)
from store.offer_rules import set_customer_offer


Visibility = ProductCustomerOffer.Visibility


class CustomerCategoryControlsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("category-admin")
        cls.a = users.create_user("category-first")
        cls.b = users.create_user("category-second")
        cls.warehouse = users.create_user("category-warehouse")
        cls.finance = users.create_user("category-finance")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.a, cls.b)
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        Group.objects.create(name=FINANCE_GROUP).user_set.add(cls.finance)
        cls.dry = InventoryCategory.objects.create(name="餐饮干货")
        cls.frozen = InventoryCategory.objects.create(name="冻品")
        cls.box = cls.make_product("方形纸盒", "CATEGORY-BOX", cls.dry)
        cls.restricted = cls.make_product("客户专供竹签", "CATEGORY-PRIVATE", cls.dry, restricted=True)
        cls.private_only = cls.make_product("内部专供吸管", "CATEGORY-PRIVATE-INTERNAL", cls.dry, restricted=True)
        cls.dumplings = cls.make_product("冷冻饺子", "CATEGORY-DUMPLINGS", cls.frozen)
        cls.tea = cls.make_product("未分类茶叶", "CATEGORY-TEA", None)
        set_customer_offer(
            cls.admin, cls.a.pk, cls.restricted.pk, pricing_mode="formula", adjustment=Decimal("2.00"),
            discount_kind="percent", discount_value=Decimal("10.00"), visibility=Visibility.VISIBLE,
        )
        StockMovement.objects.create(
            product=cls.box, actor=cls.admin, kind=StockMovement.Kind.RECEIPT, quantity_delta=20, balance_after=20
        )

    @classmethod
    def make_product(cls, name, sku, category, *, restricted=False, group=None, option_values=None):
        group = group or ProductGroup.objects.create(name=name, category=category)
        return Product.objects.create(
            group=group, name=name, sku=sku, price=Decimal("30.00"), cost_price=Decimal("15.00"),
            stock=20, is_listed=True, customers_only=restricted, option_values=option_values or [],
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.screen = reverse("factory:customer_terms", args=[self.a.pk])
        self.buyer = Client()
        self.buyer.force_login(self.a)
        self.other = Client()
        self.other.force_login(self.b)

    def category_action(self, action, category, client=None, follow=False):
        return reviewed_post(client or self.client, self.a, self.screen, {
            "bulk_action": action, "category": category.pk if category else "uncategorized",
        }, follow=follow)

    def product_action(self, action, *products, follow=False):
        return reviewed_post(self.client, self.a, self.screen, {
            "bulk_action": action, "groups": [product.group_id for product in products],
        }, follow=follow)

    def can_see(self, product):
        return customer_catalog(self.a).filter(pk=product.pk).exists()

    def test_new_and_reclassified_products_follow_current_category_and_unlock_keeps_manual_hide(self):
        self.assertEqual(self.product_action("hide_products", self.box).status_code, 302)
        self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
        self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
        self.assertEqual(CustomerCategoryRestriction.objects.filter(customer=self.a, category=self.dry).count(), 1)
        self.assertFalse(self.can_see(self.restricted))
        self.assertTrue(self.can_see(self.dumplings))
        self.assertTrue(customer_catalog(self.b).filter(pk=self.box.pk).exists())

        future = self.make_product("后来上架的纸碟", "CATEGORY-FUTURE", self.dry)
        self.assertFalse(self.can_see(future))
        self.dumplings.group.category = self.dry
        self.dumplings.group.save(update_fields=["category"])
        self.assertFalse(self.can_see(self.dumplings))
        future.group.category = self.frozen
        future.group.save(update_fields=["category"])
        self.assertTrue(self.can_see(future))

        self.assertEqual(self.category_action("unlock_category", self.dry).status_code, 302)
        self.assertEqual(self.category_action("unlock_category", self.dry).status_code, 302)
        self.assertFalse(CustomerCategoryRestriction.objects.exists())
        self.assertFalse(self.can_see(self.box))
        self.assertFalse(self.can_see(self.private_only))
        self.assertTrue(self.can_see(self.dumplings))
        self.assertEqual(customer_catalog(self.a).get(pk=self.restricted.pk).customer_price, Decimal("28.80"))
        self.box.refresh_from_db()
        self.assertEqual((self.box.stock, self.box.reserved), (20, 0))
        self.assertListEqual(list(StockMovement.objects.values_list("quantity_delta", "balance_after")), [(20, 20)])

    def test_explicit_restoration_replays_prior_allowed_policy_and_older_batch_is_reviewable(self):
        # This old-form POST uses the same one-shot category flow already used before this release.
        self.assertEqual(self.category_action("hide_category", self.dry).status_code, 302)
        page = self.client.get(self.screen)
        self.assertContains(page, self.dry.name)
        self.assertContains(page, 'value="restore_category_products"')
        self.assertFalse(CustomerCategoryRestriction.objects.exists())
        self.assertFalse(self.can_see(self.restricted))
        self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
        self.assertEqual(self.category_action("restore_category_products", self.dry).status_code, 302)
        self.assertFalse(self.can_see(self.restricted))

        offer = ProductCustomerOffer.objects.get(customer=self.a, product=self.restricted)
        self.assertEqual((offer.visibility, offer.price, offer.calculation_base, offer.discount_kind, offer.discount_value),
                         (Visibility.VISIBLE, Decimal("28.80"), Decimal("30.00"), "percent", Decimal("10.00")))
        self.assertEqual(self.category_action("unlock_category", self.dry).status_code, 302)
        self.assertTrue(self.can_see(self.box))
        self.assertTrue(self.can_see(self.restricted))
        self.assertFalse(self.can_see(self.private_only))

        # A legacy restriction without trustworthy audit history can only return to product defaults.
        ProductCustomerOffer.objects.create(customer=self.a, product=self.private_only, visibility=Visibility.HIDDEN)
        self.assertEqual(self.product_action("restore_products", self.private_only).status_code, 302)
        self.assertFalse(self.can_see(self.private_only))

    def test_category_scope_blocks_catalog_media_stale_checkout_and_unlisted_ai_cart_fallback(self):
        detail = reverse("shop:product_detail", args=[self.box.group_id])
        add = reverse("shop:cart_add", args=[self.box.pk])
        image = reverse("shop_product_image", args=[self.box.pk])
        group_image = reverse("shop_product_group_image", args=[self.box.group_id])
        with TemporaryDirectory() as storage, self.settings(MEDIA_ROOT=storage):
            self.box.image.save("cover.png", ContentFile(b"category permission test"))
            self.box.group.image.save("group.png", ContentFile(b"category permission test"))
            for path in (detail, image, group_image):
                response = self.buyer.get(path)
                self.assertEqual(response.status_code, 200)
                if response.streaming:
                    self.assertTrue(b"".join(response.streaming_content))

            self.assertEqual(self.buyer.post(add, {"quantity": 2}).status_code, 302)
            quoted = self.buyer.post(reverse("shop:checkout"), {"selected": self.box.pk})
            self.assertEqual(quoted.status_code, 200)
            self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
            for path in (detail, image, group_image):
                response = self.buyer.get(path)
                self.assertEqual(response.status_code, 404)
                if response.streaming:
                    self.assertTrue(b"".join(response.streaming_content))
                response = self.other.get(path)
                self.assertEqual(response.status_code, 200)
                if response.streaming:
                    self.assertTrue(b"".join(response.streaming_content))

        matches, _ = run_tool(self.a, "catalog_lookup", {"q": self.box.name})
        self.assertEqual(matches["rows"], [])
        self.assertNotContains(self.buyer.get(reverse("shop:cart")), self.box.name)
        self.assertEqual(self.buyer.post(add, {"quantity": 1}).status_code, 404)
        self.assertEqual(self.buyer.post(
            reverse("shop:checkout_confirm"), {"quote": quoted.context["quote"]},
        ).status_code, 409)
        self.assertFalse(Order.objects.exists())
        self.assertEqual(CartItem.objects.get(customer=self.a, product=self.box).quantity, 2)

        Product.objects.filter(pk=self.box.pk).update(is_listed=False)
        self.assertFalse(_batch_products(self.a, [self.box.pk]).filter(pk=self.box.pk).exists())

    def test_admin_report_and_excel_indicate_category_lock_for_only_the_target_account(self):
        self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
        page = self.client.get(reverse("factory:product_detail", args=[self.box.pk]))
        self.assertContains(page, "整类已隐藏")
        response = self.client.get(reverse("factory:customer_price_review"), {"product": self.box.pk, "export": "xlsx"})
        self.assertEqual(response.status_code, 200)
        with BytesIO(b"".join(response.streaming_content)) as content:
            workbook = load_workbook(content)
            headers, *rows = workbook.active.values
        states = {row[0]: (row[headers.index("可见性")], row[headers.index("分类可见规则")]) for row in rows}
        self.assertEqual(states[self.a.username], ("不可见", "整类已隐藏"))
        self.assertEqual(states[self.b.username], ("可见", None))

    def test_unlock_cost_guard_preserves_rule_until_the_visible_price_is_corrected(self):
        self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
        Product.objects.filter(pk=self.box.pk).update(cost_price=Decimal("31.00"))
        response = self.category_action("unlock_category", self.dry)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "售价低于成本", status_code=400)
        self.assertFalse(self.can_see(self.box))
        self.assertTrue(CustomerCategoryRestriction.objects.filter(customer=self.a, category=self.dry).exists())
        set_customer_offer(self.admin, self.a.pk, self.box.pk, price=Decimal("32.00"), visibility=Visibility.DEFAULT)
        self.assertEqual(self.category_action("unlock_category", self.dry).status_code, 302)
        self.assertEqual(customer_catalog(self.a).get(pk=self.box.pk).customer_price, Decimal("32.00"))

    def test_existing_order_keeps_its_lines_price_and_reservation_until_customer_cancels(self):
        self.assertEqual(self.buyer.post(reverse("shop:cart_add", args=[self.box.pk]), {"quantity": 2}).status_code, 302)
        quote = self.buyer.post(reverse("shop:checkout"), {"selected": self.box.pk})
        placed = self.buyer.post(reverse("shop:checkout_confirm"), {"quote": quote.context["quote"]})
        self.assertEqual(placed.status_code, 302)
        original = Order.objects.get(customer=self.a)
        self.assertEqual(original.total, Decimal("60.00"))
        self.assertEqual(self.category_action("lock_category", self.dry).status_code, 302)
        existing = self.buyer.get(reverse("shop:order_detail", args=[original.pk]))
        self.assertContains(existing, self.box.name)
        self.assertEqual(original.lines.get().quantity, 2)
        self.box.refresh_from_db()
        self.assertEqual((self.box.stock, self.box.reserved), (20, 2))
        self.assertEqual(self.buyer.post(reverse("shop:order_cancel", args=[original.pk])).status_code, 302)
        self.box.refresh_from_db()
        original.refresh_from_db()
        self.assertEqual(original.status, Order.Status.CANCELLED)
        self.assertEqual((self.box.stock, self.box.reserved), (20, 0))

    def test_uncategorized_and_access_boundaries(self):
        for actor in (self.a, self.warehouse, self.finance):
            other = Client()
            other.force_login(actor)
            self.assertEqual(self.category_action("lock_category", self.dry, client=other).status_code, 403)
        invalid = self.client.post(self.screen, {"bulk_action": "lock_category", "category": "123456789"})
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(CustomerCategoryRestriction.objects.exists())
        self.assertEqual(self.category_action("lock_category", None).status_code, 302)
        self.assertFalse(self.can_see(self.tea))
        self.assertTrue(self.can_see(self.box))
        self.assertTrue(customer_catalog(self.b).filter(pk=self.tea.pk).exists())
        self.assertEqual(self.category_action("unlock_category", None).status_code, 302)
        self.assertTrue(self.can_see(self.tea))
        self.assertGreaterEqual(AuditEvent.objects.count(), 3)
