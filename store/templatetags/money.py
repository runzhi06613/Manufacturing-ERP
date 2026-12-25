from django import template
from django.utils.formats import number_format

from ..models import Currency


register = template.Library()


@register.filter
def currency_symbol(currency):
    return Currency(currency).symbol


@register.filter
def money(amount, currency):
    return currency_symbol(currency) + number_format(amount, decimal_pos=2, force_grouping=True)
