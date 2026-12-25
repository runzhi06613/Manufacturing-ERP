from decimal import Decimal

from django.db.models import BigIntegerField, Case, DecimalField, Exists, F, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, Round

from .catalog_pricing import with_offer_price
from .models import CustomerDiscount, CustomerCategoryRestriction, Product, ProductCustomerOffer, ProductGroup, InventoryCategory

Membership = ProductGroup.extra_categories.through


def in_section(category_id, *, group=False):
    """Primary classification still governs inventory units. Extras are storefront links."""
    prefix = "" if group else "group__"
    primary = Q(**{prefix + "category_id": category_id})
    if category_id is None:
        return primary
    matched = Membership.objects.filter(inventorycategory_id=category_id)
    return primary | Q(**{("pk" if group else "group_id") + "__in": matched.values("productgroup_id")})


def hidden_section(customer):
    # The strictest visibility wins, including for an explicit SKU grant or disabled section.
    restrictions = CustomerCategoryRestriction.objects.filter(customer=customer)
    extras = Membership.objects.filter(productgroup_id=OuterRef("group_id")).filter(
        Q(inventorycategory__is_internal=True) | Q(inventorycategory_id__in=restrictions.values("category_id"))
    )
    internal = InventoryCategory.objects.filter(pk=OuterRef("group__category_id"), is_internal=True)
    return (Exists(internal) | Exists(extras)
            | Exists(category_restrictions(customer, OuterRef("group__category_id"))))


def category_restrictions(customer, category_ref):
    """Correlate a product's category, including the uncategorized bucket."""
    return CustomerCategoryRestriction.objects.filter(customer=customer).alias(
        category_key=Coalesce("category_id", Value(0), output_field=BigIntegerField()),
    ).filter(category_key=Coalesce(category_ref, Value(0), output_field=BigIntegerField()))


def account_percent(customer):
    return Subquery(CustomerDiscount.objects.filter(customer=customer).values("percent")[:1])


def default_sale_price(prefix=""):
    # SQL equivalent of Product.discounted_price, calculated once per SKU before quantity/weight.
    hundred = Value(Decimal("100.00"))
    price, discount = F(prefix + "price"), F(prefix + "discount_value")
    return Case(
        When(account_percentage__gt=0, then=Round(price * (hundred - F("account_percentage")) / hundred, 2)),
        When(**{prefix + "discount_kind": "amount"}, then=price - discount),
        When(**{prefix + "discount_kind": "percent"}, then=Round(price * (hundred - discount) / hundred, 2)),
        default=price, output_field=DecimalField(max_digits=12, decimal_places=2),
    )


def _products_allowed_by_sku(customer, products):
    if products is None:
        products = Product.objects.all()
    offers = ProductCustomerOffer.objects.filter(customer=customer, product_id=OuterRef("pk"))
    current = with_offer_price(offers, OuterRef("price"))
    return (
        products.filter(is_listed=True, group__deleted_at__isnull=True)
        .alias(
            allowed=Exists(offers.filter(visibility=ProductCustomerOffer.Visibility.VISIBLE)),
            hidden=Exists(offers.filter(visibility=ProductCustomerOffer.Visibility.HIDDEN)),
        )
        .filter(Q(customers_only=False) | Q(allowed=True), hidden=False)
        .annotate(source_balance=Coalesce(F("stock_source__stock") - F("stock_source__reserved"),
                                           F("stock") - F("reserved")))
        .annotate(account_rate=Subquery(current.values("active_price")[:1]), account_percentage=account_percent(customer))
        .annotate(customer_price=Coalesce(F("account_rate"), default_sale_price()))
    )


def customer_catalog(customer, *, products=None):
    return _products_allowed_by_sku(customer, products).alias(
        hidden_category=hidden_section(customer),
    ).filter(hidden_category=False)
