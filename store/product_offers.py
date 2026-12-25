from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import admin_required
from .access_review import check_access_review
from .catalog_pricing import with_offer_price
from .customer_catalog import default_sale_price
from .customer_identity import CustomerChoice
from .factory import _customer_accounts
from .models import Currency, Product, ProductCustomerOffer
from .offer_rules import set_customer_offer


class OfferForm(forms.Form):
    customer = CustomerChoice(label=_("客户"), queryset=get_user_model().objects.none())
    visibility = forms.ChoiceField(
        label=_("商品可见性"), choices=ProductCustomerOffer.Visibility.choices, required=False,
        initial=ProductCustomerOffer.Visibility.VISIBLE,
    )
    price = forms.DecimalField(label=_("客户专属价格"), required=False, min_value=0,
                               max_digits=12, decimal_places=2,
                               help_text=_("留空时沿用默认价。"))
    expected_currency = forms.ChoiceField(choices=Currency.choices, required=False, widget=forms.HiddenInput)

    def __init__(self, data=None, *, product):
        super().__init__(data, initial={"expected_currency": product.currency})
        self.fields["customer"].queryset = _customer_accounts()


@admin_required
@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def product_offers(request, pk):
    product = get_object_or_404(Product.objects.filter(group__deleted_at__isnull=True), pk=pk)
    form = OfferForm(request.POST if request.method == "POST" else None, product=product)
    if form.is_valid():
        data = form.cleaned_data
        removing = request.POST.get("action") == "remove"
        try:
            if request.POST.get("action", "") not in ("", "remove"):
                raise ValidationError(_("请重新选择客户并核对登录账号。"))
            review = check_access_review(request, data["customer"], sku_id=product.pk, removing=removing)
            if review is not None:
                return review
            set_customer_offer(
                request.user, data["customer"].pk, product.pk,
                price=None if removing else data["price"],
                visibility=ProductCustomerOffer.Visibility.DEFAULT if removing else (data["visibility"] or None),
                expected_currency=None if removing else (data["expected_currency"] or None),
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, _("客户可见范围和专属价格已更新。"))
            return redirect("factory:product_offers", pk=pk)
    offers = with_offer_price(product.customer_offers.select_related("customer"), F("product__price"))
    offers = offers.alias(account_percentage=F("customer__customerdiscount__percent")).annotate(
        effective_price=Coalesce(F("active_price"), default_sale_price("product__")),
    )
    return render(request, "factory/product_offers.html", {
        "product": product, "form": form, "offers": offers.order_by("customer__username"),
    }, status=400 if form.is_bound else 200)
