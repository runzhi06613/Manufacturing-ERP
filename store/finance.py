from datetime import timedelta

from django.core.paginator import Paginator
from django.db.models import Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import finance_required
from .finance_exports import EXPORT_CONTENT, EXPORT_FORMATS, export_ledger
from .finance_reporting import closed_orders, detail_orders, receivables
from .models import Currency, Order
from .report_dates import REPORT_PERIODS, ReportDateRangeForm, report_window
from .settlements import order_settlement


@finance_required
@require_GET
def dashboard(request):
    now = timezone.now()
    due_only = request.GET.get("due") == "1"
    currency = Currency.USD
    awaiting = receivables(now, due_only=due_only, currency=currency).select_related("customer")
    receivable_page = Paginator(awaiting, 20).get_page(request.GET.get("due_page"))
    for order in receivable_page:
        order.settlement = order_settlement(order.shipped_at, now)

    flow, context = _flow_query(request, currency)
    return render(request, "finance/dashboard.html", {
        "receivable_page": receivable_page, "due_only": due_only,
        **context, **_flow_page(request, flow),
    })


def _flow_query(request, currency):
    period = request.GET.get("period", "30d")
    if period not in REPORT_PERIODS or period == "all":
        period = "30d"
    date_form = ReportDateRangeForm(request.GET)
    custom_window = date_form.window
    start, end = custom_window or report_window(period)
    flow = closed_orders(start, end, currency=currency)
    return flow, {
        "period": period, "date_form": date_form, "custom_window": custom_window,
        "flow_start": start.date(), "flow_end": end.date() - timedelta(days=1),
        "periods": [(key, REPORT_PERIODS[key][0]) for key in ("7d", "30d")],
        "currency": currency,
    }


def _flow_page(request, flow):
    totals = flow.order_by().values("currency").annotate(amount=Sum("total")).order_by("currency")
    page = Paginator(flow.select_related("customer"), 20).get_page(request.GET.get("flow_page"))
    return {"flow_page": page, "flow_totals": totals}


@finance_required
@require_GET
@never_cache
def ledger(request):
    invalid_currency = request.GET.get("currency") not in (None, "", Currency.USD)
    flow, context = _flow_query(request, Currency.USD)
    invalid_period = request.GET.get("period", "30d") not in REPORT_PERIODS.keys() - {"all"}
    invalid = invalid_currency or invalid_period or bool(context["date_form"].errors)

    if "export" in request.GET:
        format_name = request.GET["export"]
        content = request.GET.get("detail", "summary")
        if format_name not in EXPORT_FORMATS or content not in EXPORT_CONTENT:
            raise Http404
        if not invalid:
            return export_ledger(
                flow, format_name=format_name, content=content,
                start=context["flow_start"], end=context["flow_end"],
            )

    return render(request, "finance/ledger.html", {
        **context, **_flow_page(request, flow.none() if invalid else flow),
        "ledger_view": True, "invalid_filters": invalid,
        "currency_error": _("仅支持美元（USD）。") if invalid_currency else "",
        "period_error": _("请选择有效的时间范围。") if invalid_period else "",
    }, status=400 if invalid else 200)



@finance_required
@require_GET
@never_cache
def detail(request, pk):
    orders = detail_orders(include_delivery_cancelled=True).select_related("customer", "delivery_receipt")
    order = get_object_or_404(orders, pk=pk)
    settlement = None if order.status == Order.Status.CANCELLED else order_settlement(order.shipped_at, timezone.now())
    filters = request.GET.copy()
    section = "flow" if order.status == Order.Status.CLOSED else "receivables"
    route = "finance:ledger" if filters.get("origin") == "ledger" and section == "flow" else "finance:dashboard"
    filters.pop("origin", None)
    return render(request, "finance/order_detail.html", {
        "order": order, "settlement": settlement, "delivery_receipt": getattr(order, "delivery_receipt", None),
        "back_url": reverse(route, query=filters, fragment=section),
        "back_to_ledger": route == "finance:ledger",
    })
