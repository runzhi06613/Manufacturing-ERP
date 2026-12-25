from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from store.tests.account_review import reviewed_post
from store.access import CUSTOMER_GROUP, WAREHOUSE_GROUP
from store.customer_catalog import customer_catalog
from store.customer_terms import PAGE_SIZE
from store.models import CartItem, Currency, Product, ProductCustomerOffer, ProductGroup, StockMovement


class CustomerTermsScreenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("terms-admin")
        cls.first = users.create_user("terms-first")
        cls.second = users.create_user("terms-second")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.first, cls.second)
        cls.warehouse = users.create_user("terms-warehouse")
        Group.objects.create(name=WAREHOUSE_GROUP).user_set.add(cls.warehouse)
        group = ProductGroup.objects.create(name="冻货肉丸", asin="TERMSSKU01")
        cls.item = Product.objects.create(
            name=group.name, sku="TERMS-BEEF", group=group, price=Decimal("21.50"),
            cost_price=Decimal("16.27"), stock=50, reserved=2, is_listed=True,
            sold_by_case=True, currency=Currency.USD,
        )
        group = ProductGroup.objects.create(name="客户指定商品", asin="TERMSSKU02")
        cls.restricted = Product.objects.create(
            name=group.name, sku="TERMS-CUSTOM", group=group, price=30, stock=5,
            is_listed=True, customers_only=True,
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.screen = reverse("factory:customer_terms", args=[self.first.pk])

    def _save(self, client, account, product, visibility, price="", *, currency=None, **pricing):
        return reviewed_post(client, account, reverse("factory:customer_terms", args=[account.pk]), {
            "product": product.pk,
            "visibility": visibility,
            "price": price,
            "expected_currency": currency if currency is not None else product.currency,
            **pricing,
        })

    def test_links_search_cost_and_filters_follow_customer_catalog(self):
        self.assertContains(self.client.get(reverse("factory:customer_detail", args=[self.first.pk])), self.screen)
        self.assertContains(self.client.get(reverse("factory:customers")), self.screen)

        ProductCustomerOffer.objects.create(
            customer=self.first, product=self.item, price=Decimal("14.50"),
            visibility=ProductCustomerOffer.Visibility.HIDDEN,
        )
        response = self.client.get(self.screen, {"q": "TERMSSKU01", "scope": "configured"})
        self.assertContains(response, "冻货肉丸")
        self.assertContains(response, "US$16.27")
        self.assertContains(response, "US$14.50")
        self.assertContains(response, "每箱")
        self.assertTrue(response.context["rows"][0]["below_cost"])
        self.assertFalse(response.context["rows"][0]["product"].account_can_see)
        self.assertNotContains(response, self.restricted.sku)
        hidden = self.client.get(self.screen, {"scope": "hidden"})
        visible = self.client.get(self.screen, {"scope": "visible"})
        self.assertSetEqual(
            {row["product"].pk for row in hidden.context["rows"]},
            {self.item.pk, self.restricted.pk},
        )
        self.assertEqual(list(visible.context["rows"]), [])

    def test_disabled_account_has_no_currently_visible_products(self):
        self.first.is_active = False
        self.first.save(update_fields=["is_active"])

        visible = self.client.get(self.screen, {"scope": "visible"})
        self.assertEqual(visible.context["rows"], [])
        hidden = self.client.get(self.screen, {"scope": "hidden"})
        self.assertSetEqual({row["product"].pk for row in hidden.context["rows"]}, {self.item.pk, self.restricted.pk})
        self.assertFalse(any(row["product"].account_can_see for row in hidden.context["rows"]))

    def test_update_is_independent_for_each_customer_and_keeps_shared_stock(self):
        CartItem.objects.create(customer=self.first, product=self.item, quantity=1)
        for account, price in ((self.first, "17.60"), (self.second, "19.30")):
            response = self._save(self.client, account, self.item, "default", price)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.endswith(f"#terms-{self.item.pk}"))
            self.assertEqual(customer_catalog(account).get(pk=self.item.pk).customer_price, Decimal(price))
        self.assertEqual(self._save(self.client, self.first, self.item, "hidden").status_code, 302)
        self.assertFalse(customer_catalog(self.first).filter(pk=self.item.pk).exists())
        self.assertEqual(customer_catalog(self.second).get(pk=self.item.pk).customer_price, Decimal("19.30"))

        self.assertEqual(self._save(self.client, self.second, self.restricted, "visible").status_code, 302)
        self.assertEqual(customer_catalog(self.second).get(pk=self.restricted.pk).customer_price, Decimal("30.00"))
        self.assertFalse(customer_catalog(self.first).filter(pk=self.restricted.pk).exists())

        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (50, 2))
        self.assertEqual(CartItem.objects.get(customer=self.first, product=self.item).quantity, 1)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_adjustment_and_discount_compare_cost_without_changing_shared_inventory(self):
        formula = dict(pricing_mode="formula", expected_base_price="21.50")
        for account, adjustment, rate, final in (
            (self.first, "2.50", "9", "21.60"),
            (self.second, "-2.00", "8.5", "16.58"),
        ):
            response = self._save(
                self.client, account, self.item, "default", adjustment=adjustment,
                rate=rate, **formula,
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(customer_catalog(account).get(pk=self.item.pk).customer_price, Decimal(final))

        response = self.client.get(self.screen, {"q": self.item.sku})
        self.assertContains(response, "US$5.33")
        self.assertContains(response, "data-terms-margin")
        row = response.context["rows"][0]
        self.assertEqual(row["form"]["pricing_mode"].value(), "formula")
        self.assertEqual(row["form"]["adjustment"].value(), Decimal("2.50"))
        self.assertEqual(row["form"]["rate"].value(), Decimal("9.00"))
        self.assertNotContains(response, 'name="discount_kind"')
        self.assertNotContains(response, 'name="discount_value"')
        self.assertContains(response, 'step="0.001"')

        response = self._save(
            self.client, self.first, self.item, "hidden", adjustment="-10.00",
            rate="9", **formula,
        )
        self.assertContains(response, "折后客户价低于成本价", status_code=400)
        self.assertEqual(customer_catalog(self.first).get(pk=self.item.pk).customer_price, Decimal("21.60"))
        self.item.refresh_from_db()
        self.assertEqual((self.item.stock, self.item.reserved), (50, 2))
        self.assertFalse(StockMovement.objects.exists())

    def test_rate_validation_zero_max_precision_and_default_fallback(self):
        params = dict(pricing_mode="formula", expected_base_price="30.00")
        for invalid in ({"rate": "-0.001"}, {"rate": "10.001"}, {"rate": "8.0001"},
                        {"rate": "8", "discount_kind": "amount", "discount_value": "1.00"},
                        {"discount_kind": "percent", "discount_value": "5"}):
            self.assertEqual(self._save(self.client, self.first, self.restricted, "visible",
                                        **params, **invalid).status_code, 400)
        self.assertFalse(ProductCustomerOffer.objects.exists())
        Product.objects.filter(pk=self.restricted.pk).update(discount_kind="percent", discount_value="20.00")
        for rate, expected, reduction in (("8.315", "24.95", "16.85"), ("0", "0.00", "100.00"),
                                          ("10", "30.00", "0.00"), ("", "24.00", "0.00")):
            result = self._save(self.client, self.first, self.restricted, "visible", rate=rate, **params)
            self.assertEqual(result.status_code, 302)
            product = customer_catalog(self.first).get(pk=self.restricted.pk)
            self.assertEqual(product.customer_price, Decimal(expected))
            saved = ProductCustomerOffer.objects.get(product=product, customer=self.first)
            self.assertEqual(saved.discount_value, Decimal(reduction))
            self.assertEqual(saved.calculation_base is not None, rate != "")

    def test_historical_fixed_reduction_kept_until_new_rate_is_chosen(self):
        saved = ProductCustomerOffer.objects.create(
            customer=self.first, product=self.item, price="18.00", calculation_base="21.50",
            price_adjustment="-2.00", discount_kind="amount", discount_value="1.50",
        )
        response = self.client.get(self.screen, {"q": self.item.sku})
        self.assertContains(response, "历史折后价")
        self.assertEqual(response.context["rows"][0]["form"]["pricing_mode"].value(), "fixed")
        self.assertEqual(self._save(self.client, self.first, self.item, "hidden", "18.00",
                                    pricing_mode="fixed").status_code, 302)
        saved.refresh_from_db()
        self.assertEqual((saved.discount_kind, saved.discount_value, saved.price_adjustment, saved.visibility),
                         ("amount", Decimal("1.50"), Decimal("-2.00"), "hidden"))
        self.assertEqual(self._save(self.client, self.first, self.item, "visible", pricing_mode="formula",
                                    expected_base_price="21.50", rate="8.5").status_code, 302)
        saved.refresh_from_db()
        self.assertEqual((saved.price, saved.discount_kind, saved.discount_value),
                         (Decimal("18.28"), "percent", Decimal("15.00")))

    def test_unchanged_formula_tracks_current_base_without_manual_recalculation(self):
        formula = dict(pricing_mode="formula", adjustment="2.50", rate="9")
        response = self._save(self.client, self.first, self.item, "default", expected_base_price="21.50", **formula)
        self.assertEqual(response.status_code, 302)
        Product.objects.filter(pk=self.item.pk).update(price=Decimal("28.00"))

        response = self.client.get(self.screen, {"q": self.item.sku})
        self.assertNotContains(response, "用当前统一售价重新计算")
        self.assertEqual(response.context["rows"][0]["preview_price"], Decimal("27.45"))
        response = self._save(self.client, self.first, self.item, "visible", expected_base_price="28.00", **formula)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(customer_catalog(self.first).get(pk=self.item.pk).customer_price, Decimal("27.45"))

        response = self._save(
            self.client, self.first, self.item, "visible", expected_base_price="28.00", recalculate="on", **formula,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(customer_catalog(self.first).get(pk=self.item.pk).customer_price, Decimal("27.45"))

    def test_factory_only_and_invalid_input_does_not_change_settings(self):
        for actor in (self.first, self.warehouse):
            visitor = Client()
            visitor.force_login(actor)
            self.assertEqual(visitor.get(self.screen).status_code, 403)
            self.assertEqual(self._save(visitor, self.first, self.item, "hidden", "1").status_code, 403)
        self.assertEqual(self.client.get(reverse("factory:customer_terms", args=[self.warehouse.pk])).status_code, 404)

        for price, visibility, currency in (("-1", "default", "USD"), ("20", "forged", "USD"), ("18", "default", "CNY")):
            response = self._save(self.client, self.first, self.item, visibility, price, currency=currency)
            self.assertEqual(response.status_code, 400)
        self.assertFalse(ProductCustomerOffer.objects.exists())

        customer = Client()
        customer.force_login(self.first)
        for route in ("shop:catalog", "shop:product_detail"):
            path = reverse(route, args=[self.item.group_id] if route == "shop:product_detail" else None)
            self.assertNotContains(customer.get(path), "16.27")

    def test_pagination_excludes_archived_groups_and_searches_past_first_page(self):
        groups = ProductGroup.objects.bulk_create([
            ProductGroup(name=f"Range {index:03d}") for index in range(PAGE_SIZE + 1)
        ])
        Product.objects.bulk_create([
            Product(group=group, name=group.name, sku=f"TERMS-RANGE-{index:03d}", price=12, is_listed=True)
            for index, group in enumerate(groups)
        ])
        archived = ProductGroup.objects.create(name="Archived", deleted_at=timezone.now())
        item = Product.objects.create(group=archived, name=archived.name, sku="TERMS-ARCHIVED", price=12)
        first = self.client.get(self.screen, {"q": "TERMS-RANGE"})
        self.assertEqual(len(first.context["rows"]), PAGE_SIZE)
        self.assertContains(first, "q=TERMS-RANGE&amp;page=2")
        second = self.client.get(self.screen, {"q": "TERMS-RANGE", "page": 2})
        self.assertEqual(len(second.context["rows"]), 1)
        self.assertContains(second, f"TERMS-RANGE-{PAGE_SIZE:03d}")
        self.assertNotContains(self.client.get(self.screen, {"q": "Archived"}), "TERMS-ARCHIVED")
        self.assertEqual(self._save(self.client, self.first, item, "visible").status_code, 404)
