import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP
from store.ai_assistant import answer_question
from store.ai_queries import run_tool
from store.models import CartItem, Order, Product, ProductGroup


@override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="test-only", ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class AICatalogSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = get_user_model().objects.create_user("catalog-search-buyer")
        cls.buyer.groups.add(Group.objects.create(name=CUSTOMER_GROUP))
        cls.coke = cls.product("0糖可樂 5 Gal 紙皮箱", "QA-COLA-ZERO", 1)
        cls.product("Coca-Cola 5 Gal 紙皮箱", "QA-COLA", 20, units_per_case=4)
        cls.product("Fanta Orange 5 Gal 紙皮箱", "QA-FANTA", 19)
        cls.product("Chocolate drink 5 Gal 紙皮箱", "QA-CHOCOLATE", 25)
        cls.product("未上架可樂", "QA-HIDDEN-COLA", 500, is_listed=False)
        cls.product("归档可乐", "QA-ARCHIVED-COLA", 500, archived=True)
        cls.product("#200 船形紙碗 1000只", "QA-PAPER-TRAY", 105)

    @staticmethod
    def product(name, sku, stock, *, archived=False, **fields):
        group = ProductGroup.objects.create(name=name, deleted_at=timezone.now() if archived else None)
        listed = fields.pop("is_listed", True)
        return Product.objects.create(group=group, name=name, sku=sku, price=130, stock=stock, is_listed=listed, **fields)

    def test_purchase_sentence_uses_verified_candidates_and_keeps_box_units(self):
        with patch("store.ai_assistant._complete", side_effect=AssertionError("catalog lookup should be local")):
            result = answer_question(self.buyer, "我想去买100箱可乐", language="zh-hans")
        text = result["answer"]
        self.assertIn("100 箱", text)
        self.assertIn(self.coke.name, text)
        self.assertNotIn("QA-COLA", json.dumps((text, result["sources"])))
        self.assertIn("可以购买", text)
        self.assertNotIn("可下单 1 件", text)
        self.assertNotIn("5 箱", text)
        self.assertNotIn("Fanta", text)
        self.assertNotIn("未找到", text)
        self.assertEqual(result["query_context"]["arguments"], {"q": "可乐", "quantity": 100, "unit": "case"})
        self.assertIn(reverse("shop:product_detail", args=[self.coke.group_id], query={"variant": self.coke.pk}),
                      [link["url"] for link in result["sources"]])
        self.assertFalse(CartItem.objects.filter(customer=self.buyer).exists())
        self.assertFalse(Order.objects.filter(customer=self.buyer).exists())

    def test_script_synonyms_spelling_and_exact_codes(self):
        for term in ("可乐", "可樂", "Cola"):
            result, _ = run_tool(self.buyer, "catalog_lookup", {"q": term})
            self.assertEqual({row["product"] for row in result["rows"]}, {"Coca-Cola 5 Gal 紙皮箱", self.coke.name})
        result, _ = run_tool(self.buyer, "catalog_lookup", {"q": "船纸碗"})
        self.assertEqual([row["product"] for row in result["rows"]], ["#200 船形紙碗 1000只"])
        result, _ = run_tool(self.buyer, "catalog_lookup", {"q": "QA-COLA"})
        self.assertEqual([row["product"] for row in result["rows"]], ["Coca-Cola 5 Gal 紙皮箱"])

    def test_tool_retries_keep_relevant_results_and_drop_unfiltered_stock(self):
        calls = [{
            "id": f"call-{index}", "type": "function",
            "function": {"name": "catalog_lookup", "arguments": json.dumps(args)},
        } for index, args in enumerate([{"q": "不存在的搜索关键词"}, {}, {"q": "可乐"}])]
        responses = [{"tool_calls": calls}, {"content": "匹配完成"}]
        with patch("store.ai_assistant._complete", side_effect=responses):
            result = answer_question(self.buyer, "你们有可乐吗", language="zh-hans")
        self.assertIn(self.coke.name, result["answer"])
        self.assertNotIn("Fanta", result["answer"])
        self.assertNotIn("未找到", result["answer"])
