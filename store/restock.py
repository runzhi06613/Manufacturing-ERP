from functools import wraps
from json import dumps
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import BigIntegerField, F, OuterRef, Prefetch, Q, Subquery, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import admin_required, customer_required
from .customer_catalog import customer_catalog
from .direct_checkout import QUOTE_MAX_AGE
from .models import MAX_QUANTITY, Order, RestockOffer, RestockRequest
from .report_dates import US_PACIFIC
from .services import checkout_direct, purchase_identity
from .support_inbox import mark_read, most_recent_unread, notify_restock, thread_counts

OFFER_SALT = "store.restock.review"


def _customer_restock_enabled(view):
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not settings.ERP_CUSTOMER_RESTOCK_ENABLED:
            return redirect("shop:catalog")
        return view(request, *args, **kwargs)
    return guarded


def _offer_summary(demand, offer):
    terms = (
        purchase_identity(demand.product), offer.quantity, str(offer.unit_price), offer.currency,
        str(offer.dispatch_date), str(offer.balance_dispatch_date),
    )
    fingerprint = salted_hmac(OFFER_SALT + ".terms", dumps(terms), algorithm="sha256").hexdigest()
    return [demand.customer_id, demand.pk, offer.pk, fingerprint]


class RestockOfferForm(forms.ModelForm):
    quantity = forms.IntegerField(
        label=_("本批可安排数量"), min_value=1, max_value=MAX_QUANTITY, required=False,
        help_text=_("交期未定时，可先只填写回复。"),
    )
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    class Meta:
        model = RestockOffer
        fields = ("quantity", "dispatch_date", "balance_dispatch_date", "note")
        widgets = {
            name: forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
            for name in ("dispatch_date", "balance_dispatch_date")
        }

    def __init__(self, *args, demand, remaining, **kwargs):
        super().__init__(*args, **kwargs)
        product = demand.product
        self.demand = demand
        self.remaining = remaining
        self.fields["quantity"].widget.attrs["max"] = min(remaining, product.max_order_quantity or remaining) or 1
        self.available = product.available_stock
        self.order_limit = product.max_order_quantity

    def clean(self):
        data = super().clean()
        quantity = data.get("quantity")
        if quantity is None:
            if "quantity" not in self.errors:
                data["quantity"] = 0
                if not data.get("note") and "note" not in self.errors:
                    self.add_error("note", _("请填写给客户的回复。"))
                for name in ("dispatch_date", "balance_dispatch_date"):
                    if data.get(name):
                        self.add_error(name, _("填写发货日期时，请同时填写本批数量。"))
            return data
        today = timezone.localdate(timezone=US_PACIFIC)
        dispatch_date = data.get("dispatch_date")
        balance_date = data.get("balance_dispatch_date")
        if quantity > self.remaining:
            self.add_error("quantity", _("本批数量不能超过剩余需求。"))
        elif self.order_limit and quantity > self.order_limit:
            self.add_error("quantity", _("本批数量不能超过该商品的每单限购数量。"))
        elif quantity < self.remaining and not self.demand.allow_split:
            self.add_error("quantity", _("客户要求一次发齐时，本批数量须等于剩余需求。"))
        if dispatch_date and dispatch_date < today:
            self.add_error("dispatch_date", _("预计发货日不能早于今天。"))
        elif quantity > self.available and not dispatch_date:
            self.add_error("dispatch_date", _("可用库存不足，请填写本批预计发货日。"))
        if balance_date and (quantity == self.remaining or balance_date < (dispatch_date or today)):
            self.add_error("balance_dispatch_date", _("有余量时才填写，日期不能早于本批预计发货日。"))
        return data


def _demands():
    return RestockRequest.objects.select_related("product__group", "customer").annotate(
        committed=Sum(
            "offers__quantity", filter=Q(offers__order__isnull=False) & ~Q(offers__order__status=Order.Status.CANCELLED),
            default=0, output_field=BigIntegerField(),
        ),
    )


def _variant_matches(demand):
    product = demand.product
    return (product.sku, product.asin, product.variant_label) == (demand.sku, demand.asin, demand.variant_label)


def factory_followups(demands=None):
    if demands is None:
        demands = _demands()
    latest = RestockOffer.objects.filter(demand_id=OuterRef("pk")).order_by("-pk")
    return demands.filter(resolution="", quantity__gt=F("committed")).alias(
        proposed_quantity=Subquery(latest.values("quantity")[:1]),
        converted_order=Subquery(latest.values("order_id")[:1]),
    ).filter(Q(proposed_quantity__isnull=True) | Q(proposed_quantity=0) | Q(converted_order__isnull=False))


def _board(request, *, factory):
    demands = _demands()
    followups_only = factory and request.GET.get("followup") == "1"
    if followups_only:
        demands = factory_followups(demands)
    if not factory:
        demands = demands.filter(customer=request.user)
    unread_order, latest_unread = most_recent_unread(request.user, "restock_id")
    demands = demands.alias(latest_unread=latest_unread).prefetch_related(Prefetch(
        "offers", queryset=RestockOffer.objects.select_related("order")[:1], to_attr="latest_offers",
    )).order_by(unread_order, "-created_at", "-pk")
    page = Paginator(demands, 24).get_page(request.GET.get("page"))
    unread = thread_counts(request.user, "restock_id", [demand.pk for demand in page])
    rows = []
    today = timezone.localdate(timezone=US_PACIFIC)
    for demand in page:
        remaining = demand.quantity - demand.committed
        offer = demand.latest_offers[0] if demand.latest_offers else None
        rows.append({
            "demand": demand, "remaining": remaining, "status_label": _status(demand, offer, remaining),
            "unread_count": unread.get(demand.pk, 0),
            "overdue": bool(remaining and not demand.resolution and demand.desired_date and demand.desired_date < today),
        })
    return render(request, "store/restock_list.html", {
        "workspace_base": "factory/base.html" if factory else "shop/base.html",
        "detail_route": "factory:restock_detail" if factory else "shop:restock_detail",
        "factory": factory, "rows": rows, "page": page, "followups_only": followups_only,
    })


def _status(demand, latest, remaining):
    if demand.resolution:
        return demand.get_resolution_display()
    if not remaining:
        return _("已转订单")
    if latest and latest.order_id is None:
        if not latest.quantity:
            return _("等待补货安排")
        if demand.product.max_order_quantity and latest.quantity > demand.product.max_order_quantity:
            return _("待工厂更新方案")
        if latest.quantity > demand.product.available_stock:
            return _("等待到货")
        return _("待客户确认")
    if demand.committed:
        return _("部分已转订单")
    return _("待工厂审核")


@admin_required
@never_cache
@require_GET
def factory_board(request):
    return _board(request, factory=True)


@customer_required
@never_cache
@require_GET
@_customer_restock_enabled
def customer_board(request):
    return _board(request, factory=False)


def _render_detail(request, demand, *, factory, form=None):
    if request.method == "GET":
        mark_read(request.user, restock=demand)
    offers = list(demand.offers.select_related("author", "order").prefetch_related("order__lines"))
    latest = offers[0] if offers else None
    active_offer = latest if latest and latest.order_id is None and not demand.resolution else None
    remaining = demand.quantity - demand.committed
    product = customer_catalog(demand.customer).filter(pk=demand.product_id).first()
    valid_product = product is not None and _variant_matches(demand)
    for offer in offers:
        if offer.order_id:
            offer.display_total = offer.order.total
            offer.priced_by_weight = any(line.price_per_pound for line in offer.order.lines.all())
        elif valid_product:
            offer.display_total = product.estimated_subtotal(offer.unit_price, offer.quantity)
            offer.priced_by_weight = product.price_per_pound
        else:
            offer.display_total = None
    can_confirm = active_offer is not None and (
        valid_product and 0 < active_offer.quantity <= min(remaining, product.purchase_quantity)
        and (demand.allow_split or active_offer.quantity == remaining)
        and (active_offer.unit_price, active_offer.currency) == (product.customer_price, product.currency)
    )
    if factory and remaining and valid_product and not demand.resolution and form is None:
        form = RestockOfferForm(
            demand=demand, remaining=remaining,
            initial={"revision": latest.pk if latest else 0},
        )
    return render(request, "store/restock_detail.html", {
        "workspace_base": "factory/base.html" if factory else "shop/base.html",
        "factory": factory, "demand": demand, "offers": offers, "active_offer": active_offer,
        "remaining": remaining, "valid_product": valid_product, "can_confirm": can_confirm,
        "remaining_after_offer": max(remaining - active_offer.quantity, 0) if active_offer else 0,
        "offer_quote": signing.dumps(_offer_summary(demand, active_offer), salt=OFFER_SALT)
        if can_confirm and not factory else None,
        "status_label": _status(demand, latest, remaining), "form": form,
        "can_resolve": bool(remaining and not demand.resolution and (factory or not offers)),
        "overdue": bool(remaining and not demand.resolution and demand.desired_date
                        and demand.desired_date < timezone.localdate(timezone=US_PACIFIC)),
    })


@customer_required
@never_cache
@require_GET
@_customer_restock_enabled
def customer_detail(request, pk):
    demand = get_object_or_404(_demands(), pk=pk, customer=request.user)
    return _render_detail(request, demand, factory=False)


@admin_required
@never_cache
@require_http_methods(["GET", "POST"])
def factory_detail(request, pk):
    if request.method == "GET":
        return _render_detail(request, get_object_or_404(_demands(), pk=pk), factory=True)
    with transaction.atomic():
        get_object_or_404(RestockRequest.objects.select_for_update(), pk=pk)
        demand = _demands().get(pk=pk)
        remaining = demand.quantity - demand.committed
        latest = demand.offers.only("pk").first()
        product = customer_catalog(demand.customer).filter(pk=demand.product_id).first()
        if demand.resolution or not remaining or product is None or not _variant_matches(demand):
            messages.error(request, _("此需求当前无法回复，请核对剩余数量及商品规格。"))
            return redirect("factory:restock_detail", pk=pk)
        form = RestockOfferForm(request.POST, demand=demand, remaining=remaining)
        if form.is_valid():
            if form.cleaned_data["revision"] != (latest.pk if latest else 0):
                messages.error(request, _("客服回复已更新，请重新核对。"))
                return redirect("factory:restock_detail", pk=pk)
            offer = form.save(commit=False)
            offer.demand = demand
            offer.author = request.user
            offer.unit_price = product.customer_price
            offer.currency = product.currency
            offer.save()
            notify_restock(demand, request.user, to_customer=True)
            messages.success(request, _("已发送配送方案。") if offer.quantity else _("已回复客户。"))
            return redirect("factory:restock_detail", pk=pk)
    return _render_detail(request, demand, factory=True, form=form)


@customer_required
@never_cache
@require_POST
@_customer_restock_enabled
def customer_confirm(request, pk, offer_pk):
    with transaction.atomic():
        get_object_or_404(RestockRequest.objects.select_for_update(), pk=pk, customer=request.user)
        demand = _demands().get(pk=pk)
        offer = get_object_or_404(demand.offers, pk=offer_pk)
        if offer.order_id:
            return redirect("shop:order_detail", pk=offer.order_id)
        try:
            reviewed = signing.loads(request.POST.get("quote", ""), salt=OFFER_SALT, max_age=QUOTE_MAX_AGE)
        except signing.BadSignature:
            reviewed = None
        if reviewed != _offer_summary(demand, offer):
            messages.error(request, _("方案已更新，请按最新回复确认。"))
            return redirect("shop:restock_detail", pk=pk)
        remaining = demand.quantity - demand.committed
        if demand.resolution or not offer.quantity or offer.pk != demand.offers.values_list("pk", flat=True).first() or (
            offer.quantity > remaining or (offer.quantity < remaining and not demand.allow_split)
        ):
            messages.error(request, _("方案已更新，请按最新回复确认。"))
            return redirect("shop:restock_detail", pk=pk)
        try:
            order = checkout_direct(
                request.user, demand.product_id, offer.quantity, offer.unit_price, uuid4(),
                sku=demand.sku, asin=demand.asin, variant_label=demand.variant_label, currency=offer.currency,
                reviewed_identity=purchase_identity(demand.product),
            )
        except ValidationError as error:
            messages.error(request, error.messages[0])
            return redirect("shop:restock_detail", pk=pk)
        offer.order = order
        offer.save(update_fields=("order",))
        notify_restock(demand, request.user, to_customer=False)
    messages.success(request, _("订单已提交。"))
    return redirect("shop:order_detail", pk=order.pk)


class RestockResolutionForm(forms.Form):
    note = forms.CharField(max_length=500)


def _resolve(request, pk, *, factory):
    route = "factory:restock_detail" if factory else "shop:restock_detail"
    with transaction.atomic():
        demands = RestockRequest.objects.select_for_update()
        if not factory:
            demands = demands.filter(customer=request.user)
        demand = get_object_or_404(demands, pk=pk)
        remaining = demand.quantity - _demands().get(pk=pk).committed
        if demand.resolution or not remaining or (not factory and demand.offers.exists()):
            messages.error(request, _("需求已更新，当前无法关闭或撤回。"))
        else:
            form = RestockResolutionForm(request.POST)
            if factory and not form.is_valid():
                messages.error(request, _("请填写关闭原因，最多 500 字。"))
                return redirect(route, pk=pk)
            demand.resolution = RestockRequest.Resolution.CLOSED if factory else RestockRequest.Resolution.WITHDRAWN
            demand.resolution_note = form.cleaned_data["note"] if factory else ""
            demand.resolved_at = timezone.now()
            demand.resolved_by = request.user
            demand.save(update_fields=("resolution", "resolution_note", "resolved_at", "resolved_by"))
            notify_restock(demand, request.user, to_customer=factory)
            messages.success(request, demand.get_resolution_display())
    return redirect(route, pk=pk)


@admin_required
@require_POST
def factory_close(request, pk):
    return _resolve(request, pk, factory=True)


@customer_required
@require_POST
@_customer_restock_enabled
def customer_withdraw(request, pk):
    return _resolve(request, pk, factory=False)
