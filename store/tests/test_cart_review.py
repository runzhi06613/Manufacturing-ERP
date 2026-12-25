from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import signing
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from store.access import CUSTOMER_GROUP
from store.cart_batch import DRAFT_AGE
from store.cart_instructions import parse_instructions
from store.models import CartBatchDraft, CartItem, Order, Product, ProductGroup, StockMovement


def make_product(sku, asin, **options):
    group = options.pop("group", None) or ProductGroup.objects.create(name=sku, asin=asin)
    defaults = {"stock": 12, "price": "4.25", "is_listed": True}
    return Product.objects.create(sku=sku, group=group, name=group.name, **{**defaults, **options})


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"], ERP_AI_ENABLED=False)
class CartReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user("cart-review-buyer")
        cls.other = users.create_user("cart-review-other")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer, cls.other)
        cls.admin = users.create_superuser("cart-review-admin")
        cls.single = make_product("CART-SINGLE", "CART000001")
        cls.second = make_product("CART-SECOND", "CART000002")
        group = ProductGroup.objects.create(name="饼干", asin="CART000003", option_names=["口味"])
        cls.vanilla = make_product("CART-VANILLA", "", group=group, option_values=["原味"])
        cls.chocolate = make_product("CART-CHOCO", "", group=group, option_values=["巧克力"])
        cls.unlisted = make_product("CART-HIDDEN", "CART000004", is_listed=False)
        CartItem.objects.create(customer=cls.other, product=cls.single, quantity=5)

    def setUp(self):
        self.client.force_login(self.buyer)
        self.batch = reverse("shop:cart_batch")
        self.apply = reverse("shop:cart_batch_confirm")
        self.review = reverse("shop:checkout")
        self.confirm = reverse("shop:checkout_confirm")

    def draft(self, text, *, source="catalog"):
        return self.client.post(self.batch, {"source": source, "batch_text": text})

    def cart_quantities(self):
        return dict(CartItem.objects.filter(customer=self.buyer).values_list("product__sku", "quantity"))

    def add(self, product, quantity):
        CartItem.objects.create(customer=self.buyer, product=product, quantity=quantity)

    def test_checkout_draft_scoped_to_customer_and_exact_cart_rows(self):
        self.add(self.single, 2)
        self.add(self.second, 1)
        live = reverse("shop:live_cart")
        version = self.client.get(live).json()["revision"]
        self.assertEqual(version, self.client.get(reverse("shop:cart")).context["cart_revision"])
        review = {"selected": [self.single.pk], "cart_revision": version, "delivery_note": "QA 备注"}
        self.assertNotContains(self.client.post(self.review, review), "QA 备注")
        CartItem.objects.filter(customer=self.buyer, product=self.second).delete()
        self.add(self.second, 1)
        self.assertNotEqual(version, self.client.get(live).json()["revision"])
        stale = self.client.post(self.review, review)
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(stale.context["has_checked"])
        self.assertNotContains(stale, "QA 备注", status_code=409)
        self.client.force_login(self.other)
        for method in (self.client.get, self.client.post):
            result = method(live, {"product": self.single.pk, "delta": "1"},
                            HTTP_X_CART_CUSTOMER=str(self.buyer.pk), HTTP_IDEMPOTENCY_KEY=str(uuid4()))
            self.assertEqual(result.status_code, 409)
            self.assertTrue(result.json()["accountChanged"])
            self.assertNotIn("lines", result.json())
        self.assertEqual(CartItem.objects.get(customer=self.other).quantity, 5)
        self.assertEqual(self.client.post(self.review, review).status_code, 409)
        self.assertFalse(Order.objects.exists())

    def test_adjustments_do_not_inherit_an_action_on_the_next_line(self):
        self.add(self.single, 4)
        self.add(self.second, 5)
        for text in ("移除 SKU CART-SINGLE\nSKU CART-SECOND", "SKU CART-SINGLE -1\nSKU CART-SECOND 2",
                     "加 SKU CART-SINGLE 1\nSKU CART-SECOND 2"):
            with self.subTest(text=text), patch("store.cart_batch._completion") as provider:
                for response in (self.draft(text, source="assistant"),
                                 self.client.post(self.batch, {"source": "assistant", "batch_text": text, "recognizer": "ai"}),
                                 self.client.post(reverse("shop:assistant"), {"question": text})):
                    self.assertContains(response, "第 2 行", status_code=400)
                    self.assertIsNone(response.context["draft"])
                provider.assert_not_called()
        self.assertFalse(CartBatchDraft.objects.exists())
        self.assertEqual(self.cart_quantities(), {self.single.sku: 4, self.second.sku: 5})
        good = self.draft("移除 SKU CART-SINGLE\nSKU CART-SECOND +2", source="assistant")
        self.assertEqual([row["after"] for row in good.context["rows"]], [0, 7])

    @override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="mock-only")
    def test_ai_cannot_change_explicit_adjustments_or_omit_a_line(self):
        raw = "SKU CART-SINGLE -2\nSKU CART-SECOND +2"
        for answer in ('"SKU CART-SINGLE +2","SKU CART-SECOND -2"', '"SKU CART-SINGLE -2"'):
            with patch("store.cart_batch._completion", return_value={"content": '{"lines":[' + answer + ']}'}):
                response = self.client.post(self.batch, {"recognizer": "ai", "source": "assistant", "batch_text": raw})
                self.assertEqual(response.status_code, 400)
                self.assertIsNone(response.context["draft"])
        self.assertEqual(self.cart_quantities(), {})

    def test_recognizes_pasted_table_headers_and_preserves_all_data_rows(self):
        for text in ("\ufeffSKU\t数量\r\nCART-SINGLE\t2", "asin,Quantity\nCART000001,2",
                     '"SKU","Qty"\n"CART-SINGLE",2', "商品編碼 件數\nCART-SINGLE 2"):
            with self.subTest(text=text):
                preview = self.draft(text)
                self.assertEqual(preview.status_code, 200)
                self.assertEqual([row["after"] for row in preview.context["rows"]], [2])
        for invalid in ("SKU\t数量", "SKU\t???\nCART-SINGLE\t2", "CART-SINGLE\t2\nSKU\t数量",
                        "ASIN\tQty\nCART-SINGLE\t2", "SKU\tQuantity\nCART000001\t2"):
            self.assertIsNone(self.draft(invalid).context["draft"])
        self.assertEqual(self.cart_quantities(), {})

    def test_spaced_product_names_match_in_full_only(self):
        item = make_product("QA-G-SHALLOW", "", group=ProductGroup.objects.create(name="A01 青瓷浅碗"))
        for text in ('"A01 青瓷浅碗" +1', "A01 青瓷浅碗 +1", "A01 青瓷浅碗 增加1件"):
            with self.subTest(text=text):
                preview = self.draft(text, source="assistant")
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.context["rows"][0]["product"], item)
        self.assertIsNone(self.draft("A01 青瓷 +1", source="assistant").context["draft"])
        self.assertIsNone(self.draft("SKU A01 青瓷浅碗 +1", source="assistant").context["draft"])
        self.assertEqual(self.cart_quantities(), {})

    def test_catalog_pastes_mixed_codes_shows_exact_plan_and_applies_once(self):
        self.assertContains(self.client.get(reverse("shop:catalog")), "AI 批量添加商品")
        self.add(self.vanilla, 4)
        review = self.draft(f"SKU {self.single.sku}\t2\nASIN {self.second.asin}, 3\n{self.single.sku} 1")
        self.assertContains(review, "购物车变更清单")
        self.assertEqual(self.cart_quantities(), {self.vanilla.sku: 4})
        self.assertFalse(Order.objects.exists())
        draft = review.context["draft"]
        for _ in range(2):
            self.assertRedirects(self.client.post(self.apply, {"draft": draft.pk}), reverse("shop:cart"))
        self.assertEqual(self.cart_quantities(), {self.vanilla.sku: 4, self.single.sku: 3, self.second.sku: 3})
        CartItem.objects.filter(customer=self.buyer, product__in=[self.single, self.second]).delete()
        self.assertEqual(self.client.post(self.apply, {"draft": draft.pk}).status_code, 302)
        self.assertEqual(self.cart_quantities(), {self.vanilla.sku: 4})
        self.assertEqual(CartItem.objects.get(customer=self.other).quantity, 5)
        self.assertFalse(StockMovement.objects.exists())

    def test_assistant_handles_add_subtract_and_remove_from_own_cart(self):
        self.add(self.single, 4)
        self.add(self.unlisted, 2)
        assistant = reverse("shop:assistant")
        self.assertContains(self.client.get(assistant), "批量加减购物车")
        question = (f"把购物车里的 SKU {self.single.sku} 减2件，"
                    f"ASIN {self.second.asin} 加 3 件，移除 SKU {self.unlisted.sku}")
        with patch("store.ai_views.answer_question") as provider:
            preview = self.client.post(assistant, {"question": question})
            provider.assert_not_called()
        self.assertContains(preview, "确认更新购物车")
        self.assertEqual(self.cart_quantities(), {self.single.sku: 4, self.unlisted.sku: 2})
        response = self.client.post(self.apply, {"draft": preview.context["draft"].pk, "source": "assistant"})
        self.assertRedirects(response, reverse("shop:cart"))
        self.assertEqual(self.cart_quantities(), {self.single.sku: 2, self.second.sku: 3})
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Product.objects.filter(reserved__gt=0).exists())

    @override_settings(ERP_AI_ENABLED=True)
    def test_assistant_cart_uses_exact_visible_name_and_writes_only_after_confirmation(self):
        milk_group = ProductGroup.objects.create(name="牛奶")
        milk = make_product("MILK-NOT-DISPLAYED", "", group=milk_group)
        make_product("MILK-INVISIBLE", "", group=milk_group, is_listed=False, option_values=["另一个包装"])
        make_product("SWEET-MILK", "", group=ProductGroup.objects.create(name="甜牛奶"))
        assistant = reverse("shop:assistant")
        short = self.client.post(assistant, {"question": "把牛 2 盒加入购物车"})
        self.assertEqual(short.status_code, 400)
        self.assertIsNone(short.context["draft"])
        preview = self.client.post(assistant, {"question": "把牛奶 2 盒加入购物车"})
        self.assertContains(preview, "确认更新购物车")
        self.assertNotContains(preview, milk.sku)
        self.assertEqual([row["product"] for row in preview.context["rows"]], [milk])
        self.assertEqual(self.cart_quantities(), {})
        self.assertRedirects(self.client.post(self.apply, {"draft": preview.context["draft"].pk, "source": "assistant"}), reverse("shop:cart"))
        self.assertEqual(self.cart_quantities(), {milk.sku: 2})

    def test_assistant_cart_rejects_case_and_piece_unit_mismatch_and_requests_specific_variant(self):
        group = ProductGroup.objects.create(name="饮料整箱")
        product = make_product("CASE-01", "", group=group, sold_by_case=True, units_per_case=12)
        for text, notice in (("饮料整箱 +2 件", "按箱下单"), ("SKU CART-SINGLE +2 箱", "按件下单"),
                             ("饼干 +2 箱", "请选择要操作的规格")):
            preview = self.draft(text, source="assistant")
            self.assertContains(preview, notice, status_code=400)
            self.assertIsNone(preview.context["draft"])
        preview = self.draft("饮料整箱 +2 箱", source="assistant")
        self.assertEqual(preview.context["rows"][0]["product"], product)
        self.assertContains(preview, "2 箱")
        self.assertEqual(self.cart_quantities(), {})

    def test_multi_variant_asin_requires_sku_and_mismatch_blocks_entire_batch(self):
        preview = self.draft(f"ASIN {self.vanilla.asin} 3\nSKU {self.single.sku} 2")
        self.assertContains(preview, "此编码匹配多个规格", status_code=400)
        self.assertContains(preview, self.vanilla.variant_label, status_code=400)
        self.assertNotContains(preview, self.vanilla.sku, status_code=400)
        self.assertContains(preview, self.chocolate.variant_label, status_code=400)
        self.assertNotContains(preview, self.chocolate.sku, status_code=400)
        self.assertIsNone(preview.context["draft"])
        mismatch = self.draft(f"ASIN {self.single.asin} SKU {self.vanilla.sku} 3")
        self.assertContains(mismatch, "不属于同一商品", status_code=400)
        exact = self.draft(f"ASIN {self.vanilla.asin} SKU {self.vanilla.sku} 3")
        self.assertEqual(exact.status_code, 200)
        self.assertEqual(self.client.post(self.apply, {"draft": exact.context["draft"].pk}).status_code, 302)
        self.assertEqual(self.cart_quantities(), {self.vanilla.sku: 3})

    def test_invalid_missing_unlisted_and_insufficient_lines_block_whole_batch(self):
        self.add(self.single, 2)
        for bad in ("SKU NO-SUCH-CODE +1", f"SKU {self.unlisted.sku} +1", f"SKU {self.second.sku} +99",
                    f"SKU {self.single.sku} -3", f"SKU {self.second.sku} -1",
                    f"SKU {self.single.sku} +2\nSKU {self.single.sku} -1"):
            with self.subTest(bad=bad):
                review = self.draft(f"SKU {self.second.sku} +1\n{bad}", source="assistant")
                self.assertEqual(review.status_code, 400)
                self.assertIsNone(review.context["draft"])
        self.assertEqual(self.cart_quantities(), {self.single.sku: 2})

    def test_batch_rejects_stale_stock_cart_price_account_or_expiration(self):
        self.add(self.single, 1)
        preview = self.draft(f"SKU {self.single.sku} 2\nSKU {self.second.sku} 2")
        draft = preview.context["draft"]
        other = Client()
        other.force_login(self.other)
        self.assertEqual(other.post(self.apply, {"draft": draft.pk}).status_code, 409)
        for change, original in (("quantity", 1), ("stock", 12), ("price", "4.25")):
            with self.subTest(change=change):
                if change == "quantity":
                    query = CartItem.objects.filter(customer=self.buyer, product=self.single)
                else:
                    query = Product.objects.filter(pk=self.second.pk)
                query.update(**{change: 0 if change == "stock" else 2})
                self.assertEqual(self.client.post(self.apply, {"draft": draft.pk}).status_code, 409)
                self.assertFalse(CartItem.objects.filter(customer=self.buyer, product=self.second).exists())
                query.update(**{change: original})
        CartBatchDraft.objects.filter(pk=draft.pk).update(created_at=timezone.now() - 2 * DRAFT_AGE)
        self.assertEqual(self.client.post(self.apply, {"draft": draft.pk}).status_code, 409)
        self.assertEqual(self.cart_quantities(), {self.single.sku: 1})

    @override_settings(ERP_AI_ENABLED=True, DEEPSEEK_API_KEY="mock-only")
    def test_optional_ai_only_suggests_reviewable_text(self):
        raw = f"请给这个编码准备三件，编号 {self.single.sku}，数量 3"
        with patch("store.cart_batch._completion", return_value={
            "content": '{"lines": ["SKU CART-SINGLE +3"]}',
        }) as provider:
            response = self.client.post(self.batch, {"recognizer": "ai", "source": "catalog", "batch_text": raw})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "AI 已整理清单")
        self.assertEqual(response.context["batch_text"], "SKU CART-SINGLE +3")
        self.assertIsNone(response.context["draft"])
        self.assertEqual(provider.call_args.args[0]["messages"][-1]["content"], raw)
        self.assertEqual(self.cart_quantities(), {})
        with patch("store.cart_batch._completion", return_value={
            "content": '{"lines": ["SKU CART-ALL-MADE-UP +3"]}',
        }):
            response = self.client.post(self.batch, {"recognizer": "ai", "batch_text": raw})
        self.assertEqual(response.status_code, 400)

    def test_checkout_review_back_confirmation_and_repeat_are_exact(self):
        self.add(self.single, 3)
        self.add(self.second, 4)
        page = self.client.get(reverse("shop:cart"))
        self.assertContains(page, "核对订单")
        self.assertNotContains(page, self.confirm)
        selection = {"selected": [self.single.pk], "delivery_note": "送至一楼"}
        review = self.client.post(self.review, {**selection, f"quantity_{self.single.pk}": 1})
        for value in ("待下单商品", self.single.name, "12.75"):
            self.assertContains(review, value)
        self.assertNotContains(review, self.single.asin)
        self.assertNotContains(review, self.second.name)
        self.assertIn("no-store", review.headers["Cache-Control"])
        self.assertFalse(Order.objects.exists())
        quote = review.context["quote"]
        back = self.client.post(self.review, {"edit_quote": quote})
        self.assertEqual([row["checked"] for row in back.context["rows"]], [True, False])
        self.assertEqual(back.context["delivery_note"], "")
        purchase = {"quote": quote, "selected": [self.second.pk], "delivery_note": "忽略未核对的备注"}
        response = self.client.post(self.confirm, purchase)
        order = Order.objects.get(customer=self.buyer)
        self.assertRedirects(response, reverse("shop:order_detail", args=[order.pk]))
        self.assertRedirects(self.client.post(self.confirm, purchase), response.url)
        self.assertEqual((order.lines.get().sku, order.total, order.delivery_note),
                         (self.single.sku, Decimal("12.75"), ""))
        self.assertEqual(self.cart_quantities(), {self.second.sku: 4})

    def test_checkout_requires_valid_account_bound_quote_and_csrf(self):
        enforced = Client(enforce_csrf_checks=True)
        enforced.force_login(self.buyer)
        enforced.get(reverse("shop:cart"))
        csrf = {"HTTP_X_CSRFTOKEN": enforced.cookies[settings.CSRF_COOKIE_NAME].value}
        selection = {"selected": [self.single.pk], "token": uuid4()}
        self.add(self.single, 2)
        self.assertEqual(enforced.post(self.review, selection).status_code, 403)
        self.assertEqual(enforced.post(self.apply, {"draft": uuid4()}).status_code, 403)
        approved = enforced.post(self.review, selection, **csrf).context["quote"]
        self.assertEqual(enforced.post(self.confirm, {"quote": approved}).status_code, 403)
        self.assertEqual(enforced.post(self.confirm, selection, **csrf).status_code, 400)
        self.assertEqual(enforced.post(self.confirm, {"quote": approved + "changed"}, **csrf).status_code, 400)
        other = Client()
        other.force_login(self.other)
        self.assertEqual(other.post(self.confirm, {"quote": approved}).status_code, 400)
        with patch.object(signing.TimestampSigner, "timestamp", return_value="0"):
            expired = enforced.post(self.review, selection, **csrf).context["quote"]
        self.assertEqual(enforced.post(self.confirm, {"quote": expired}, **csrf).status_code, 400)
        enforced.force_login(self.admin)
        self.assertEqual(enforced.get(self.batch).status_code, 403)
        self.assertFalse(Order.objects.exists())

    def test_changed_cart_stock_and_identity_require_returning_to_cart(self):
        self.add(self.single, 2)
        quote = self.client.post(self.review, {"selected": [self.single.pk]}).context["quote"]
        for model, changes, original in (
            (CartItem.objects.filter(customer=self.buyer), {"quantity": 1}, {"quantity": 2}),
            (Product.objects.filter(pk=self.single.pk), {"stock": 0}, {"stock": 12}),
            (Product.objects.filter(pk=self.single.pk), {"name": "不同商品名"}, {"name": self.single.name}),
        ):
            with self.subTest(changes=changes):
                model.update(**changes)
                response = self.client.post(self.confirm, {"quote": quote})
                self.assertContains(response, "购物车", status_code=409)
                self.assertNotIn("quote", response.context)
                self.assertFalse(Order.objects.exists())
                model.update(**original)

    def test_parser_supports_paste_signs_and_real_word_order(self):
        cases = [
            ("add", 'SKU "编码 ABC" x4', [("编码 ABC", "add", 4)]),
            ("add", "SKU QA-1\nASIN CART000002,2", [("QA-1", "add", 1), ("CART000002", "add", 2)]),
            ("adjust", "請把購物車裡的 SKU QA-1 減２件、移除 SKU QA-2", [("QA-1", "subtract", 2), ("QA-2", "remove", 0)]),
            ("adjust", "please add 2 units of SKU QA-1 to my cart", [("QA-1", "add", 2)]),
            ("adjust", "把 SKU QA-1 2 件、ASIN CART000002 3 件加入购物车", [("QA-1", "add", 2), ("CART000002", "add", 3)]),
        ]
        for mode, text, expected in cases:
            with self.subTest(text=text):
                rows, errors = parse_instructions(text, mode)
                self.assertEqual(errors, [])
                self.assertEqual([(row.code, row.operation, row.quantity) for row in rows], expected)

    def test_conversational_cart_commands_resolve_without_guessing_a_variant(self):
        for text in ("把SKU CART-SINGLE 加2件", "CART-SINGLE +2", "SKU CART-SINGLE加入购物车2件",
                     "将 SKU CART-SINGLE 2件和ASIN CART000002 1件加入购物车"):
            with self.subTest(text=text):
                preview = self.client.post(reverse("shop:assistant"), {"question": text})
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.context["rows"][0]["after"], 2)
        text = "ASIN CART000003 2"
        choice = self.draft(text).context["errors"][0][2]
        for chosen in (self.single.pk, self.vanilla.pk):
            response = self.client.post(self.batch, {"batch_text": text, choice["field"]: chosen})
            if chosen == self.single.pk:
                self.assertIsNone(response.context["draft"])
            else:
                self.assertEqual(response.context["rows"][0]["product"], self.vanilla)
        edit = self.client.post(self.batch, {"batch_text": text, "edit": "1", "draft": response.context["draft"].pk})
        self.assertIsNone(edit.context["draft"])
        self.assertFalse(self.cart_quantities())

    def test_cart_order_requires_rechecking_a_renamed_product(self):
        self.add(self.single, 1)
        review = self.client.post(self.review, {"selected": [self.single.pk]})
        Product.objects.filter(pk=self.single.pk).update(name="其他商品名称")
        confirm = self.client.post(self.confirm, {"quote": review.context["quote"]})
        self.assertEqual(confirm.status_code, 409)
        self.assertFalse(Order.objects.exists())


class CartBatchRaceTests(TransactionTestCase):
    def test_concurrent_confirmation_applies_each_quantity_once(self):
        buyer = get_user_model().objects.create_user("cart-batch-race")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(buyer)
        product = make_product("CART-RACE", "CART000005")
        self.client.force_login(buyer)
        review = self.client.post(reverse("shop:cart_batch"), {"batch_text": "SKU CART-RACE 2"})
        draft = review.context["draft"]
        start = Barrier(2)

        def confirm():
            close_old_connections()
            try:
                browser = Client()
                browser.force_login(buyer)
                start.wait(timeout=10)
                return browser.post(reverse("shop:cart_batch_confirm"), {"draft": draft.pk}).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = [pool.submit(confirm) for _ in range(2)]
            self.assertEqual([reply.result(timeout=15) for reply in replies], [302, 302])
        self.assertEqual(CartItem.objects.get(customer=buyer, product=product).quantity, 2)
