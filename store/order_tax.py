"""Order-time rates, cent-exact discount allocation and additive sales tax."""
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .models import SalesTaxSettings

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
CATEGORIES = (False, True, None)


def snapshot_rates(lines):
    """Capture only new lines. A missing default must never invent a charge."""
    default = None
    if any(line.taxable and line.product.sales_tax_rate is None for line in lines):
        default = SalesTaxSettings.objects.filter(pk=1).values_list("default_rate", flat=True).first()
    for line in lines:
        if line.taxable:
            rate = line.product.sales_tax_rate
            line.tax_rate = default if rate is None else rate


def _allocate(discount, amounts):
    remaining = sum(amounts, ZERO)
    for amount in amounts:
        share = (discount * amount / remaining).quantize(CENT, rounding=ROUND_HALF_UP) if remaining else ZERO
        yield share
        remaining -= amount
        discount -= share


def calculate_tax(lines, discount=ZERO):
    """Match finance's category order, then allocate within a category in stable SKU order."""
    with localcontext() as context:
        context.prec = 60
        groups = [sorted((line for line in lines if line.taxable is key), key=lambda line: line.product_id)
                  for key in CATEGORIES]
        gross = [sum((line.subtotal for line in group), ZERO) for group in groups]
        for group, portion in zip(groups, _allocate(discount, gross)):
            for line, share in zip(group, _allocate(portion, [line.subtotal for line in group])):
                line.discount_share = share
                line.tax_amount = ((line.subtotal - share) * (line.tax_rate or ZERO) / 100).quantize(
                    CENT, rounding=ROUND_HALF_UP,
                )
        return sum((line.tax_amount for line in lines), ZERO)


def quote_taxes(lines):
    """Signed alongside product identities and prices, including sub-cent rate changes."""
    return {str(line.product_id): [line.taxable, str(line.tax_rate), str(line.tax_amount)] for line in lines}
