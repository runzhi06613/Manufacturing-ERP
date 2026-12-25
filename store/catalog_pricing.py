"""Customer × SKU rates apply to the current list price. Fixed agreements retain their stored amount."""
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db.models import Case, DecimalField, ExpressionWrapper, F, Q, Value, When
from django.db.models.functions import Round
from django.utils.translation import gettext as _

from .models import AuditEvent, ProductCustomerOffer

MAX_PRICE = Decimal("9999999999.99")
HUNDRED = Decimal("100.00")
CENT = Decimal("0.01")
FORMULA = Q(calculation_base__isnull=False, discount_kind__in=("", "percent"))


def with_offer_price(offers, base):
    """Annotate current prices without per-product lookups. Mirror the Decimal rounding below."""
    money = DecimalField(max_digits=12, decimal_places=2)
    adjusted = ExpressionWrapper(base + F("price_adjustment"), output_field=money)
    hundred = Value(HUNDRED)
    return offers.alias(adjusted=adjusted).annotate(
        active_price=Case(
            When(FORMULA, adjusted__gte=0, adjusted__lte=MAX_PRICE,
                 then=Round(F("adjusted") * (hundred - F("discount_value")) / hundred, 2)),
            default=F("price"), output_field=money,
        )
    )


def is_formula(offer):
    return offer is not None and offer.calculation_base is not None and offer.discount_kind in ("", "percent")


def offer_basis(offer, product):
    if is_formula(offer) and 0 <= product.price + offer.price_adjustment <= MAX_PRICE:
        return product.price
    return offer.calculation_base if offer else None


def _rate_price(adjusted, discount_value):
    return (adjusted * (HUNDRED - discount_value) / HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP)


def offer_price(offer, product):
    if not is_formula(offer):
        return offer.price if offer else None
    adjusted = product.price + offer.price_adjustment
    if not 0 <= adjusted <= MAX_PRICE:
        # An older import may have left a non-representable formula. Keep its last valid
        # quote until corrected. Both list-price editors reject such changes below.
        return offer.price
    return _rate_price(adjusted, offer.discount_value)


def prepare_repricing(product, price, cost):
    """Called after locking the product, before saving either the SKU or its group."""
    if not product or not product.pk or product.price == price:
        return []
    pending = []
    for offer in product.customer_offers.filter(FORMULA).order_by("pk"):
        adjusted = price + offer.price_adjustment
        if not 0 <= adjusted <= MAX_PRICE:
            raise ValidationError(_("调整后的客户价超出范围，请先检查该商品的客户加减价。"))
        updated = _rate_price(adjusted, offer.discount_value)
        if cost is not None and updated < cost and updated < offer_price(offer, product):
            raise ValidationError(_("调整后有客户折后价低于成本，请先核对客户折扣。"))
        if (offer.calculation_base, offer.price) != (price, updated):
            pending.append((offer, price, updated))
    return pending


def save_repricing(form, actor):
    """Persist formula projections only within the original list-price write transaction."""
    pending = getattr(form, "pending_repricing", ())
    if not pending:
        return
    changed, logs = [], []
    for offer, base, updated in pending:
        logs.append(AuditEvent(
            actor=actor, action=AuditEvent.Action.UPDATE, target_type=AuditEvent.Target.PRODUCT,
            target_id=offer.product_id,
            before={"customer_id": offer.customer_id, "price": str(offer.price),
                    "calculation_base": str(offer.calculation_base)},
            after={"customer_id": offer.customer_id, "price": str(updated), "calculation_base": str(base)},
        ))
        offer.calculation_base, offer.price = base, updated
        changed.append(offer)
    ProductCustomerOffer.objects.bulk_update(changed, ("calculation_base", "price"), batch_size=300)
    AuditEvent.objects.bulk_create(logs, batch_size=300)
