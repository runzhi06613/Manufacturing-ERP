import json
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings

from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP
from store.ai_assistant import answer_question
from store.ai_product_search import product_lookup_query
from store.ai_queries import run_tool
from store.models import Order, OrderLine, Product, ProductCustomerOffer, ProductGroup


class ProductSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("contains-buyer")
        cls.other = users.create_user("contains-other-buyer")
        cls.warehouse = users.create_user("contains-warehouse")
        cls.finance = users.create_user("contains-finance")
        for role, accounts in (
            (CUSTOMER_GROUP, (cls.buyer, cls.other)),
            (WAREHOUSE_GROUP, (cls.warehouse,)),
            (FINANCE_GROUP, (cls.finance,)),
        ):
            group = Group.objects.create(name=role)
            group.user_set.add(*accounts)
        for index, name in enumerate(("牛肉", "牛肉醬", "牛奶", "牛油果", "牛肉丸")):
            group = ProductGroup.objects.create(name=name)
            item = Product.objects.create(
                name=name, group=group, sku=f"INTERNAL-{index}", is_listed=index != 3,
                price=Decimal("30.25"), cost_price=Decimal("19.86"), stock=8,
            )
            if index == 3:
                continue
            if index == 4:
                ProductCustomerOffer.objects.create(
                    customer=cls.buyer, product=item, visibility=ProductCustomerOffer.Visibility.HIDDEN,
                )
            order = Order.objects.create(
                customer=cls.other, status=Order.Status.PENDING if index == 4 else Order.Status.TRANSIT,
                checkout_token=uuid4(), total=item.price,
            )
            OrderLine.objects.create(order=order, product=item, sku=item.sku, name=item.name, quantity=1,
                                     unit_price=item.price)

    def test_single_character_is_broad_and_complete_phrase_is_narrow_for_every_role(self):
        for user in (self.buyer, self.warehouse, self.finance):
            with self.subTest(user=user):
                broad, _ = run_tool(user, "product_search", {"q": "牛"})
                narrow, _ = run_tool(user, "product_search", {"q": "牛肉"})
                self.assertTrue({"牛肉", "牛肉醬", "牛奶"} <= {row["product"] for row in broad["rows"]})
                expected = {"牛肉", "牛肉醬", "牛肉丸"} if user == self.warehouse else {"牛肉", "牛肉醬"}
                self.assertEqual({row["product"] for row in narrow["rows"]}, expected)
                normalized, _ = run_tool(user, "product_search", {"q": "牛肉酱"})
                self.assertEqual([row["product"] for row in normalized["rows"]], ["牛肉醬"])

    def test_customer_results_preserve_visibility_and_never_leak_internal_codes(self):
        result, sources = run_tool(self.buyer, "product_search", {"q": "牛", "limit": 2})
        self.assertTrue(result["has_more"])
        result, sources = run_tool(self.buyer, "product_search", {"q": "牛"})
        self.assertEqual({row["product"] for row in result["rows"]}, {"牛肉", "牛肉醬", "牛奶"})
        payload = json.dumps((result, sources), ensure_ascii=False)
        self.assertNotIn("INTERNAL-", payload)
        self.assertNotIn("19.86", payload)
        self.assertNotIn("on_hand", payload)
        self.assertNotIn("reserved", payload)
        self.assertTrue(all(link["url"].startswith("/shop/") for link in sources))
        finance_result, finance_sources = run_tool(self.finance, "product_search", {"q": "牛肉"})
        self.assertNotIn("牛肉丸", json.dumps(finance_result, ensure_ascii=False))
        self.assertTrue(all(link["url"].startswith("/finance/orders/") for link in finance_sources))

    def test_non_product_conversation_is_not_forced_into_product_search(self):
        self.assertIsNone(product_lookup_query(self.buyer, "你好"))
        self.assertIsNone(product_lookup_query(self.warehouse, "查一下今天发了多少"))
        self.assertIsNone(product_lookup_query(self.finance, "哪些订单的货款到期"))
        self.assertEqual(product_lookup_query(self.finance, "搜索商品：牛肉")["arguments"], {"q": "牛肉"})

    def test_scanned_product_codes_resolve_only_visible_products(self):
        group = ProductGroup.objects.get(name="牛肉")
        group.asin = "B0SCANBEEF"
        group.save(update_fields=["asin"])
        for code in ("internal-0", "B0SCANBEEF"):
            with self.subTest(code=code):
                lookup = product_lookup_query(self.buyer, code)
                result, sources = run_tool(self.buyer, lookup["name"], lookup["arguments"])
                self.assertEqual([row["product"] for row in result["rows"]], ["牛肉"])
                self.assertNotIn(code.casefold(), json.dumps((result, sources), ensure_ascii=False).casefold())
        self.assertIsNone(product_lookup_query(self.buyer, "INTERNAL-4"))
        self.assertEqual(product_lookup_query(self.warehouse, "INTERNAL-4")["arguments"], {"q": "INTERNAL-4"})

    @override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="placeholder")
    def test_plain_and_explicit_search_render_locally(self):
        with patch("store.ai_assistant._complete", side_effect=AssertionError("product search should be local")):
            for user in (self.buyer, self.warehouse, self.finance):
                with self.subTest(user=user):
                    broad = answer_question(user, "牛", language="zh-hans")["answer"]
                    narrow = answer_question(user, "搜索牛肉", language="zh-hans")["answer"]
                    self.assertIn("牛奶", broad)
                    self.assertIn("牛肉醬", narrow)
                    self.assertNotIn("牛奶", narrow)
