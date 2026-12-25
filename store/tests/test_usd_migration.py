from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils.timezone import now


class CurrencyMigrationTests(TransactionTestCase):
    """Exercise the actual forward, reverse and repeat migration on isolated data."""

    def migrate(self, name):
        target = [("store", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def test_labels_only_rollback_and_reapply(self):
        old, latest = "0047_shipment_corrections", "0048_usd_only"
        apps = self.migrate(old)
        try:
            user = apps.get_model("auth", "User").objects.create(username="usd-test")
            get = lambda name: apps.get_model("store", name).objects
            for code in ("CNY", "USD"):
                product = get("Product").create(
                    group=get("ProductGroup").create(name=code), name=code, sku=code,
                    price=Decimal("30.07"), cost_price=Decimal("9.33"), stock=77, reserved=2, currency=code,
                )
                order = get("Order").create(
                    customer=user, total=Decimal("60.15"), currency=code, tax_amount=Decimal("2.01"),
                    discount_amount=Decimal("2.00"), checkout_token=uuid4(),
                    status="closed" if code == "CNY" else "transit", closed_at=now() if code == "CNY" else None,
                )
                get("OrderLine").create(
                    product=product, order=order, sku=code, name=code, quantity=2, unit_price=product.price,
                )
                demand = get("RestockRequest").create(
                    customer=user, product=product, sku=code, asin=code, quantity=1, submission_token=uuid4(),
                )
                get("RestockOffer").create(
                    demand=demand, author=user, quantity=1, unit_price=Decimal("19.89"), currency=code,
                )
            get("StatementDispatch").create(
                token=uuid4(), actor=user, customer=user, recipient="qa@example.org", start_date=date.today(),
                end_date=date.today(), status="sent", currency="CNY",
            )
            kinds = ("Product", "Order", "RestockOffer")
            def snapshot():
                return {name: list(get(name).order_by("pk").values()) for name in
                        (*kinds, "OrderLine", "RestockRequest", "StatementDispatch")}

            original = snapshot()
            expected = snapshot()
            for name in kinds:
                for row in expected[name]:
                    row["currency"] = "USD"
            apps = self.migrate(latest)
            self.assertEqual(snapshot(), expected)
            self.assertEqual(get("OriginalPriceCurrency").count(), 3)
            for name in kinds:
                self.assertEqual(get(name).model._meta.get_field("currency").get_default(), "USD")
                with self.assertRaises(IntegrityError), transaction.atomic():
                    get(name).update(currency="CNY")
            apps = self.migrate(old)
            self.assertEqual(snapshot(), original)
            apps = self.migrate(latest)
            self.assertEqual(snapshot(), expected)
        finally:
            self.migrate(latest)
