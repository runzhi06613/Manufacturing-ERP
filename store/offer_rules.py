from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _

from .access import is_admin
from .audit import record
from .catalog_pricing import is_formula, offer_basis, offer_price
from .customer_catalog import account_percent, customer_catalog, hidden_section, in_section
from .factory import _customer_accounts
from .models import AuditEvent, CustomerCategoryRestriction, InventoryCategory, Product, ProductCustomerOffer, ProductGroup


ZERO = Decimal("0.00")
CENT = Decimal("0.01")
HUNDRED = Decimal("100")
PRICE_FIELDS = ("price", "calculation_base", "price_adjustment", "discount_kind", "discount_value")


def _money_field(name, value):
    return ProductCustomerOffer._meta.get_field(name).clean(value, None)


def _factors(adjustment, discount_kind, discount_value):
    kinds = ProductCustomerOffer.DiscountKind
    adjustment = _money_field("price_adjustment", adjustment if adjustment not in (None, "") else ZERO)
    discount_kind = discount_kind or kinds.NONE
    discount_value = _money_field("discount_value", discount_value if discount_value not in (None, "") else ZERO)
    if discount_kind not in kinds.values or (discount_kind == kinds.NONE and discount_value):
        raise ValidationError(_("请选择有效的折扣方式。"))
    if discount_value < ZERO:
        raise ValidationError(_("折扣不能小于零。"))
    if discount_kind == kinds.PERCENT and discount_value > HUNDRED:
        raise ValidationError(_("百分比折扣不能超过 100%。"))
    return adjustment, discount_kind if discount_value else kinds.NONE, discount_value


def _calculate(base_price, adjustment, discount_kind, discount_value):
    kinds = ProductCustomerOffer.DiscountKind
    base_price = _money_field("price", base_price)
    if base_price is None:
        raise ValidationError(_("计算专属价需要统一售价。"))
    adjusted = base_price + adjustment
    if adjusted < ZERO:
        raise ValidationError(_("加减价后的价格不能小于零。"))
    adjusted = _money_field("price", adjusted)
    if discount_kind == kinds.AMOUNT:
        if discount_value > adjusted:
            raise ValidationError(_("折扣金额不能超过加减价后的价格。"))
        final = adjusted - discount_value
    elif discount_kind == kinds.PERCENT:
        final = adjusted * (HUNDRED - discount_value) / HUNDRED
    else:
        final = adjusted
    return _money_field("price", final.quantize(CENT, rounding=ROUND_HALF_UP))


def calculate_offer_price(base_price, adjustment=None, discount_kind=None, discount_value=None):
    """Apply the discount to the adjusted unit price and round the result to cents."""
    return _calculate(base_price, *_factors(adjustment, discount_kind, discount_value))


def _fixed_price(price):
    return dict(price=price, calculation_base=None, price_adjustment=ZERO,
                discount_kind=ProductCustomerOffer.DiscountKind.NONE, discount_value=ZERO)


def _offer_price_fields(offer):
    return {name: getattr(offer, name) for name in PRICE_FIELDS} if offer else _fixed_price(None)


def _price_settings(product, existing, *, price, pricing_mode, adjustment, discount_kind,
                    discount_value, expected_base_price, explicit_rate):
    if pricing_mode != "formula":
        price = _money_field("price", price)
        # Older editors send only the final price. A matching value is not a request
        # to discard the saved adjustment and discount.
        # Legacy fixed reductions are shown as their negotiated final price.
        # A visibility-only edit must not discard the old formula.
        if ((pricing_mode is None or existing["discount_kind"] == "amount")
                and existing["calculation_base"] is not None and existing["price"] == price):
            return existing
        return _fixed_price(price)

    adjustment, discount_kind, discount_value = _factors(adjustment, discount_kind, discount_value)
    inherit = not (adjustment or discount_value or explicit_rate)
    if discount_kind == ProductCustomerOffer.DiscountKind.AMOUNT:
        raise ValidationError(_("旧版折扣表单已失效，请刷新后填写折数。"))
    if expected_base_price is not None and _money_field("price", expected_base_price) != product.price:
        raise ValidationError(_("统一售价已变更，请刷新后重新核对折扣。"))
    if inherit:
        return _fixed_price(None)
    final = _calculate(product.price, adjustment, discount_kind, discount_value)
    return dict(price=final, calculation_base=product.price, price_adjustment=adjustment,
                discount_kind=discount_kind, discount_value=discount_value)


def _effective_price(product, price):
    return product.discounted_price if price is None else price


def _check_cost(product, current_visibility, visibility, existing, settings):
    if product.cost_price is None:
        return
    proposed = _effective_price(product, settings["price"])
    if proposed >= product.cost_price or (existing == settings and current_visibility == visibility):
        return
    # Allow a pre-existing below-cost price to be hidden immediately.
    if visibility == ProductCustomerOffer.Visibility.HIDDEN and proposed == _effective_price(product, existing["price"]):
        return
    raise ValidationError(_("折后客户价低于成本价，无法保存。请调整加减价或折扣。"))


def _offer_audit_identity(customer):
    return {"customer": customer.username, "customer_id": customer.pk}


def _audit_values(customer, offer):
    if offer is None:
        return {**_offer_audit_identity(customer), "visibility": ProductCustomerOffer.Visibility.DEFAULT}
    return {
        **_offer_audit_identity(customer),
        "visibility": offer.visibility,
        **{name: str(value) if isinstance(value, Decimal) else value
           for name, value in _offer_price_fields(offer).items()},
    }


@transaction.atomic
def set_customer_offer(actor, customer_id, product_id, *, price=None, visibility=None, expected_currency=None,
                       pricing_mode=None, adjustment=None, discount_kind=None, discount_value=None,
                       expected_base_price=None, recalculate=False, explicit_rate=False):
    """Save one customer's purchasing terms without changing their cart or the shared inventory."""
    if not is_admin(actor):
        raise PermissionDenied
    if visibility is not None and visibility not in ProductCustomerOffer.Visibility.values:
        raise ValidationError(_("请选择有效的商品可见范围。"))
    if pricing_mode not in (None, "fixed", "formula"):
        raise ValidationError(_("请选择有效的客户定价方式。"))

    # Match the customer lock used by checkout, then take the group/product locks
    # in the same order as the product editors.
    customer = get_object_or_404(_customer_accounts().select_for_update(of=("self",)), pk=customer_id)
    product_group_id = get_object_or_404(Product.objects.values_list("group_id", flat=True), pk=product_id)
    group = get_object_or_404(ProductGroup.objects.select_for_update(), pk=product_group_id, deleted_at__isnull=True)
    product = get_object_or_404(group.variants.annotate(account_percentage=account_percent(customer)).select_for_update(), pk=product_id)
    if expected_currency is not None and expected_currency != product.currency:
        raise ValidationError(_("商品币种已变更，请刷新后重新设置专属价格。"))

    current = ProductCustomerOffer.objects.filter(customer=customer, product=product).first()
    current_visibility = current.visibility if current else ProductCustomerOffer.Visibility.DEFAULT
    if visibility is None:
        # The original product editor granted access when adding a customer.
        visibility = current.visibility if current else ProductCustomerOffer.Visibility.VISIBLE

    existing = _offer_price_fields(current)
    live = existing
    if is_formula(current):
        live = {**existing, "price": offer_price(current, product), "calculation_base": offer_basis(current, product)}
        if pricing_mode is None and price == current.price:
            price = live["price"]
    settings = _price_settings(
        product, live, price=price, pricing_mode=pricing_mode, adjustment=adjustment,
        discount_kind=discount_kind, discount_value=discount_value,
        expected_base_price=expected_base_price, explicit_rate=explicit_rate,
    )
    _check_cost(product, current_visibility, visibility, live, settings)
    before = _audit_values(customer, current)
    if visibility == ProductCustomerOffer.Visibility.DEFAULT and settings["price"] is None:
        if current:
            current.delete()
        saved = None
    elif current is None:
        saved = ProductCustomerOffer.objects.create(
            customer=customer, product=product, visibility=visibility, **settings,
        )
    else:
        saved = current
        if (current_visibility, existing) != (visibility, settings):
            saved.visibility = visibility
            for name, value in settings.items():
                setattr(saved, name, value)
            saved.save(update_fields=("visibility", *PRICE_FIELDS))
    record(actor, "update", product, before, _audit_values(customer, saved))
    return saved


def _lock_managed_customer(actor, customer_id):
    if not is_admin(actor):
        raise PermissionDenied
    # Both checkout and price/visibility changes serialize on this account row.
    return get_object_or_404(_customer_accounts().select_for_update(of=("self",)), pk=customer_id)


def _locked_product_scope(group_ids, category_id):
    groups = ProductGroup.objects.select_for_update().filter(deleted_at__isnull=True)
    if group_ids is not None:
        group_ids = set(group_ids)
        groups = groups.filter(pk__in=group_ids)
    else:
        groups = groups.filter(in_section(category_id, group=True))
    matched_groups = list(groups.order_by("pk").values_list("pk", flat=True))
    if group_ids is not None and len(matched_groups) != len(group_ids):
        raise ValidationError(_("部分所选商品已不存在，请刷新后重新选择。"))
    return Product.objects.select_for_update(of=("self",)).filter(group_id__in=matched_groups).order_by("pk")


def _visibility_event(actor, product_id, before, after):
    return AuditEvent(
        actor=actor, action=AuditEvent.Action.UPDATE, target_type=AuditEvent.Target.PRODUCT,
        target_id=product_id, before=before, after=after,
    )


@transaction.atomic
def hide_customer_products(actor, customer_id, *, group_ids=None, category_id=None):
    """Hide the current variants of selected products for one customer."""
    customer = _lock_managed_customer(actor, customer_id)
    product_ids = list(_locked_product_scope(group_ids, category_id).values_list("pk", flat=True))
    if not product_ids:
        raise ValidationError(_("所选范围内没有可隐藏的商品。"))
    offers = {
        offer.product_id: offer
        for offer in ProductCustomerOffer.objects.filter(customer=customer, product_id__in=product_ids)
        .only("product_id", "visibility")
    }
    visibility = ProductCustomerOffer.Visibility
    identity = _offer_audit_identity(customer)
    created, updated, events = [], [], []
    for product_id in product_ids:
        offer = offers.get(product_id)
        if offer is not None and offer.visibility == visibility.HIDDEN:
            continue
        if offer is None:
            created.append(ProductCustomerOffer(customer=customer, product_id=product_id, visibility=visibility.HIDDEN))
            before = visibility.DEFAULT
        else:
            before = offer.visibility
            offer.visibility = visibility.HIDDEN
            updated.append(offer)
        events.append(_visibility_event(
            actor, product_id, {**identity, "visibility": before}, {**identity, "visibility": visibility.HIDDEN},
        ))
    ProductCustomerOffer.objects.bulk_create(created, batch_size=300)
    ProductCustomerOffer.objects.bulk_update(updated, ("visibility",), batch_size=300)
    AuditEvent.objects.bulk_create(events, batch_size=300)
    return len(events)


def _prior_hidden_visibility(customer, product_ids):
    visibility = ProductCustomerOffer.Visibility
    account = (
        Q(before__customer_id=customer.pk) | Q(after__customer_id=customer.pk)
        | Q(~Q(before__has_key="customer_id"), before__customer=customer.username)
        | Q(~Q(after__has_key="customer_id"), after__customer=customer.username)
    )
    history = AuditEvent.objects.filter(
        account, target_type=AuditEvent.Target.PRODUCT, target_id__in=product_ids, created_at__gte=customer.date_joined,
    ).order_by("-pk").values_list("target_id", "before", "after")
    prior = {}
    for product_id, before, after in history.iterator(chunk_size=500):
        if product_id in prior:
            continue
        previous = before.get("visibility", visibility.DEFAULT)
        current = after.get("visibility", visibility.DEFAULT)
        if previous == current:
            continue
        # An older explicit grant only applies when this was the transition into the current hide.
        prior[product_id] = (
            visibility.VISIBLE if current == visibility.HIDDEN and previous == visibility.VISIBLE else visibility.DEFAULT
        )
    return prior


@transaction.atomic
def restore_customer_products(actor, customer_id, *, group_ids=None, category_id=None):
    """Restore individual rules while leaving all category restrictions in place."""
    customer = _lock_managed_customer(actor, customer_id)
    visibility = ProductCustomerOffer.Visibility
    hidden = ProductCustomerOffer.objects.filter(customer=customer, visibility=visibility.HIDDEN)
    products = {
        product.pk: product
        for product in _locked_product_scope(group_ids, category_id).filter(pk__in=hidden.values("product_id"))
        .annotate(category_locked=hidden_section(customer), account_percentage=account_percent(customer))
    }
    offers = list(hidden.filter(product_id__in=products))
    if not offers:
        return 0
    previous = _prior_hidden_visibility(customer, products)
    identity = _offer_audit_identity(customer)
    changed, deleted, events = [], [], []
    for offer in offers:
        product = products[offer.product_id]
        restored = previous.get(product.pk, visibility.DEFAULT)
        if (customer.is_active and product.is_listed and not product.category_locked
                and (restored == visibility.VISIBLE or not product.customers_only)):
            pricing = {**_offer_price_fields(offer), "price": offer_price(offer, product)}
            _check_cost(product, visibility.HIDDEN, restored, pricing, pricing)
        if restored == visibility.DEFAULT and offer.price is None:
            deleted.append(offer.pk)
        else:
            offer.visibility = restored
            changed.append(offer)
        events.append(_visibility_event(
            actor, product.pk, {**identity, "visibility": visibility.HIDDEN}, {**identity, "visibility": restored},
        ))
    ProductCustomerOffer.objects.filter(pk__in=deleted).delete()
    ProductCustomerOffer.objects.bulk_update(changed, ("visibility",), batch_size=300)
    AuditEvent.objects.bulk_create(events, batch_size=300)
    return len(events)


@transaction.atomic
def set_customer_category_hidden(actor, customer_id, category_id, *, hidden):
    """Toggle a live category restriction without altering any saved variant rule."""
    customer = _lock_managed_customer(actor, customer_id)
    if category_id is not None and not InventoryCategory.objects.select_for_update().filter(pk=category_id).exists():
        raise ValidationError(_("所选分类已不存在，请刷新后重新选择。"))

    restrictions = CustomerCategoryRestriction.objects.filter(customer=customer, category_id=category_id)
    if restrictions.exists() == hidden:
        return False
    if hidden:
        CustomerCategoryRestriction.objects.create(customer=customer, category_id=category_id)
    else:
        restrictions.delete()  # Rolled back with the transaction if the new price is unsafe.
        if customer.is_active:
            # Group editors may already hold a group lock before taking the category lock.
            # Lock the relevant variants only, avoiding the reverse group/category lock order.
            products = Product.objects.select_for_update(of=("self",)).filter(
                in_section(category_id), group__deleted_at__isnull=True, is_listed=True,
            ).order_by("pk")
            ids = list(products.values_list("pk", flat=True))
            priced = customer_catalog(customer).filter(in_section(category_id), pk__in=ids)
            if priced.filter(customer_price__lt=F("cost_price")).exists():
                raise ValidationError(_("该分类仍有售价低于成本的商品，请先调整对应售价，再解锁。"))
    identity = {**_offer_audit_identity(customer), "category_id": category_id}
    AuditEvent.objects.create(
        actor=actor, action=AuditEvent.Action.UPDATE,
        target_type=AuditEvent.Target.CATEGORY if category_id is not None else AuditEvent.Target.USER,
        target_id=category_id if category_id is not None else customer_id,
        before={**identity, "category_hidden": not hidden},
        after={**identity, "category_hidden": hidden},
    )
    return True
