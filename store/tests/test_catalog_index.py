import io
import os
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from store import search_engine as engine
from store.access import CUSTOMER_GROUP
from store.ai_product_search import product_lookup_query, search_products
from store.ai_queries import run_tool
from store.catalog_index import product_hits, matching_ids
from store.customer_catalog import customer_catalog
from store.models import CustomerCategoryRestriction, InventoryCategory, Product, ProductCustomerOffer, ProductGroup


class LiteralSearchTests(SimpleTestCase):
    def test_terms_and_unicode(self):
        self.assertEqual(engine.query_terms('紙碗　ＳＰＥＣ：“藍色 １２” 紙碗 12"'),
                         ["纸碗", "spec:蓝色 12", '12"'])
        self.assertEqual(engine.query_terms('“hot    cup” RED'), ["hot cup", "red"])
        self.assertEqual(engine.matching_indices(["a.b", "axb", "a.b\nc"], ["a.b"]), {0, 2})
        self.assertEqual(engine.matching_indices(["包\n装", "包 装"], ["包 装"]), {1})

    def test_inch_marks_are_literal_on_both_sides_with_or_without_worker(self):
        docs = ['12” Plate', '12" Plate', '12″ Plate', '12＂ Plate', '120 Plate', '12 Plate']
        for mark in ('“', '”', '"', '″', '＂'):
            terms = engine.query_terms(f'12{mark} Plate')
            self.assertEqual(terms, ['12"', 'plate'])
            self.assertEqual(engine.matching_indices(docs, terms), {0, 1, 2, 3})
            with patch.dict(os.environ, ERP_ZOEKT_BIN=""):
                self.assertEqual(engine.matching_indices(docs, terms), {0, 1, 2, 3})

    def test_uninstalled_and_busy_return_identical_results(self):
        docs = ["烤盤\nS-０２", "烤盘\nS-01", "S-02"]
        with patch.dict(os.environ, ERP_ZOEKT_BIN=""):
            self.assertEqual(engine.matching_indices(docs, ["烤盘", "S-02"]), {0})
        with engine._worker.lock:
            self.assertEqual(engine.matching_indices(docs, ["烤盘", "S-02"]), {0})

    def test_invalid_reply_drops_worker_and_never_uses_foreign_ids(self):
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b'{"hits":[-1,2]}\n'))
        proc.poll.return_value = None
        isolated = engine._Pipe()
        with patch.object(engine, "_worker", isolated), patch.object(engine, "_executable", return_value=engine.Path(__file__)), \
             patch.object(isolated, "_start", return_value=proc) as start, self.assertLogs(engine.__name__, "WARNING"):
            self.assertEqual(engine.matching_indices(["red", "pink"], ["RED"]), {0})
            self.assertEqual(engine.matching_indices(["blue", "red"], ["RED"]), {1})
            start.assert_called_once()
        proc.kill.assert_called_once()
        self.assertIsNone(isolated.child)

    def test_real_worker_matches_and_invalidates_same_size_data(self):
        path = engine._executable()
        if not path or not path.is_file():
            self.skipTest("Build searchengine or set ERP_ZOEKT_BIN to run the worker test")
        before = engine.search_stats()
        for docs, want in ((["纸碗", "杯"], {0}), (["杯", "紙碗"], {1}), (["杯", "匙"], set())):
            self.assertEqual(engine.matching_indices(docs, ["纸"]), want)
        self.assertEqual(engine.matching_indices(["12” Plate", "12 Plate"], ['12"']), {0})
        self.assertEqual(engine.search_stats()["zoekt"], before["zoekt"] + 4)


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class CatalogIndexTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = get_user_model().objects.create_user("search-buyer")
        Group.objects.get_or_create(name=CUSTOMER_GROUP)[0].user_set.add(cls.customer)
        cls.cat = InventoryCategory.objects.create(name="包装")
        cls.group = ProductGroup.objects.create(name="船形紙碗 Food Tray", asin="Z000000023",
                                                option_names=["型号", "颜色"], category=cls.cat)
        cls.red, cls.blue = [
            Product.objects.create(group=cls.group, name=cls.group.name, sku=f"PK-{i}",
                                   option_values=[i, color], is_listed=True, stock=37, price=22)
            for i, color in (("200", "紅"), ("300", "藍"))
        ]

    def hits(self, q):
        return product_hits(customer_catalog(self.customer), q)

    def test_factory_and_shop_find_curly_inch_names_without_widening_visibility(self):
        name = "圆盤 12”"
        group = ProductGroup.objects.create(name=name)
        item = Product.objects.create(group=group, name=name, sku="INCH-12", price=2, stock=5, is_listed=True)
        self.client.force_login(self.customer)
        for query in ('圆盤 12”', '圆盘 12"', 'name:12″'):
            self.assertEqual(self.hits(query).ids, {item.pk})
            shop = self.client.get(reverse("shop:catalog"), {"q": query})
            self.assertEqual([row["variant"].pk for row in shop.context["rows"]], [item.pk])
        ProductCustomerOffer.objects.create(customer=self.customer, product=item, visibility="hidden")
        self.assertFalse(self.client.get(reverse("shop:catalog"), {"q": name}).context["rows"])
        self.client.force_login(get_user_model().objects.create_superuser("search-admin"))
        for query in ('圆盤 12”', '圆盘 12"', 'name:12″'):
            factory = self.client.get(reverse("factory:products"), {"q": query})
            self.assertContains(factory, item.sku)
            self.assertNotContains(factory, self.red.sku)

    def test_field_combinations_must_match_one_variant(self):
        self.assertEqual(self.hits('name:"Food Tray" 纸碗 spec:蓝 sku:ｐｋ－３').ids, {self.blue.pk})
        self.assertEqual(self.hits("红 300").ids, set())
        self.assertEqual(self.hits("name:PK").ids, set())
        self.assertEqual(self.hits("asin:Z000000023").exact, {self.red.pk, self.blue.pk})
        self.assertEqual(self.hits("PK-200").exact, {self.red.pk})
        self.assertFalse(self.hits('"Food 200"').ids)

    def test_restrictions_apply_before_indexing_and_after_matching(self):
        prior = self.hits("PK-200")
        ProductCustomerOffer.objects.create(customer=self.customer, product=self.red, visibility="hidden")
        with patch("store.catalog_index.matching_indices", wraps=engine.matching_indices) as run:
            self.assertFalse(self.hits("PK-200").ids)
            docs, _ = run.call_args.args
            self.assertEqual(len(docs), 1)
            self.assertNotIn("PK-200", docs[0])
            self.assertIn("PK-300", docs[0])
        self.assertFalse(prior.groups(ProductGroup.objects.all(), customer_catalog(self.customer)).exists())
        CustomerCategoryRestriction.objects.create(customer=self.customer, category=self.cat)
        self.assertFalse(self.hits("纸碗").ids)
        self.assertEqual(product_hits(Product.objects.all(), "纸碗").ids, {self.red.pk, self.blue.pk})

    def test_quoted_ai_and_full_code_lookup(self):
        query = product_lookup_query(self.customer, '搜索商品 "Food Tray" spec:红')
        self.assertEqual(query["arguments"]["q"], '"Food Tray" spec:红')
        qs = customer_catalog(self.customer)
        self.assertEqual(list(search_products(qs, query["arguments"]["q"])), [self.red])
        self.assertFalse(search_products(qs, "sku:PK-20").exists())
        self.assertEqual(list(search_products(qs, "sku:PK-200")), [self.red])

    def test_buyer_ai_links_omit_qualified_and_combined_codes(self):
        from urllib.parse import unquote
        for query in ("sku:PK-200", "纸碗 PK-200", "ＰＫ－２００", "asin:Z000000023"):
            result, links = run_tool(self.customer, "product_search", {"q": query})
            self.assertTrue(result["rows"])
            text = engine.normalize_text(unquote(str((result, links))))
            self.assertNotIn("pk-200", text)
            self.assertNotIn("z000000023", text)

    def test_empty_search_and_default_variant(self):
        self.client.force_login(self.customer)
        def rows(q):
            response = self.client.get(reverse("shop:catalog"), {"q": q})
            self.assertEqual(response.status_code, 200)
            return response.context["rows"]
        self.assertEqual(rows("never-matches-1090"), [])
        self.assertEqual(rows("纸碗 300")[0]["variant"], self.blue)
        Product.objects.filter(pk=self.blue.pk).update(is_listed=False)
        self.assertEqual(rows("纸碗 300"), [])
        self.assertEqual(rows("纸碗")[0]["variant"], self.red)

    def test_shared_asin_and_prefix_must_not_change_the_selected_sku(self):
        Product.objects.filter(pk=self.red.pk).update(sku="PK-3", stock=0)
        self.client.force_login(self.customer)
        q = "sku:PK-3 asin:Z000000023"
        self.assertEqual(self.hits(q).exact, {self.red.pk})
        page = self.client.get(reverse("shop:catalog"), {"q": q})
        self.assertEqual(page.context["rows"][0]["variant"].pk, self.red.pk)
        Product.objects.filter(pk=self.red.pk).update(sku="SPACE 400")
        self.assertEqual(list(search_products(customer_catalog(self.customer), "space 400")), [self.red])

    def test_large_result_set_retains_original_queryset(self):
        qs = Product.objects.filter(pk=self.red.pk)
        ids = set(range(12001)) | {self.red.pk, self.blue.pk}
        self.assertEqual(list(qs.filter(pk__in=matching_ids(qs, ids))), [self.red])
