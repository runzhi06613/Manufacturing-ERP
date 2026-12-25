from collections import Counter
from urllib.parse import urlsplit

from django.contrib import messages
from django.core import signing
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest, HttpResponseNotAllowed, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods, require_POST

from .access import factory_required
from .audit import record
from .models import InventoryCategory, Product, ProductGroup


CONFIRM_ACTIONS = {"unlist", "delete"}
SUCCESS = {
    "list": _("商品已上架。"),
    "unlist": _("商品已下架。"),
    "delete": _("商品已移至「已删除」。"),
    "restore": _("商品已恢复，可重新上架。"),
}
BATCH_SUCCESS = {
    "list": _("已批量上架 %(count)d 款商品。"),
    "unlist": _("已批量下架 %(count)d 款商品。"),
    "delete": _("已将 %(count)d 款商品移至「已删除」。"),
}
BATCH_CONFIRM_SALT = "factory.inventory.batch"
MISSING_MEAT_TERMS = _("请先在管理商品变体中填写肉类商品的每箱标称重量和每磅售价，再上架。")


def _inventory_location(source, group_id=None, *, batch_done=False):
    path = reverse("factory:products")
    try:
        ref = urlsplit(source)
    except ValueError:
        return path
    filters = QueryDict(ref.query) if not (ref.scheme or ref.netloc) and ref.path == path else QueryDict()
    query = {key: filters[key] for key in ("q", "category", "listing", "page") if key in filters}
    if batch_done:
        query["batch_done"] = "1"
    if group_id is not None:
        query["open"] = group_id
    fragment = f"inventory-group-{group_id}" if group_id is not None else None
    return reverse("factory:products", query=query, fragment=fragment)


@factory_required
@require_http_methods(["GET", "POST"])
def group_status(request, pk, action):
    if action not in SUCCESS:
        raise Http404
    params = request.POST if request.method == "POST" else request.GET
    back = _inventory_location(params.get("return_to", ""), pk)
    if request.method == "GET":
        if action not in CONFIRM_ACTIONS:
            return HttpResponseNotAllowed(["POST"])
        group = get_object_or_404(ProductGroup, pk=pk, deleted_at__isnull=True)
        return render(request, "factory/product_group_confirm.html", {
            "group": group, "action": action, "cancel_url": back,
            "return_to": params.get("return_to", ""), "variants": group.variants.count(),
        })
    if action in CONFIRM_ACTIONS and params.get("confirm") != "yes":
        return HttpResponseBadRequest(_("请先确认此操作。"))

    with transaction.atomic():
        group = get_object_or_404(ProductGroup.objects.select_for_update(), pk=pk)
        if group.deleted_at and action in ("list", "unlist"):
            messages.error(request, _("商品已删除，请先恢复。"))
            return redirect(back)
        if action == "list" and _has_unconfigured_meat([group]):
            messages.error(request, MISSING_MEAT_TERMS)
            return redirect(back)
        if action == "delete" and _has_stock_links([group]):
            messages.error(request, _("删除商品前，请先解除共享库存。"))
            return redirect(back)
        _apply_status(request.user, [group], action)

    messages.success(request, SUCCESS[action])
    if action in ("delete", "restore"):
        back = _inventory_location(params.get("return_to", ""))
    return redirect(back)


def _batch_selection(request):
    values = request.POST.getlist("selected")
    if not values:
        raise ValueError(_("请先勾选商品。"))
    if any(len(value) > 19 or not value.isascii() or not value.isdecimal() for value in values):
        raise ValueError(_("勾选的商品无效，请重新选择。"))
    ids = {int(value) for value in values}
    if min(ids) < 1 or max(ids) > 2**63 - 1:
        raise ValueError(_("勾选的商品无效，请重新选择。"))
    return ids


def _batch_identity(groups):
    return [[group.pk, group.name, group.asin] for group in groups]


@factory_required
@require_POST
def batch_status(request):
    back = _inventory_location(request.POST.get("return_to", ""))
    confirmation = request.POST.get("confirmation")
    expected = None
    if confirmation is not None:
        if request.POST.get("confirm") != "yes":
            return HttpResponseBadRequest(_("请先确认此操作。"))
        try:
            user_id, action, expected, back = signing.loads(confirmation, salt=BATCH_CONFIRM_SALT, max_age=1800)
        except signing.BadSignature:
            messages.error(request, _("批量确认已失效，请重新勾选商品。"))
            return redirect(back)
        if request.user.pk != user_id or action not in CONFIRM_ACTIONS:
            return HttpResponseBadRequest(_("批量确认已失效，请重新勾选商品。"))
        ids = {item[0] for item in expected}
    else:
        action = request.POST.get("action")
        if action not in BATCH_SUCCESS:
            return HttpResponseBadRequest(_("请选择批量操作。"))
        try:
            ids = _batch_selection(request)
        except ValueError as error:
            messages.error(request, error.args[0])
            return redirect(back)

    active = ProductGroup.objects.filter(pk__in=ids, deleted_at__isnull=True).order_by("pk")
    if action in CONFIRM_ACTIONS and expected is None:
        groups = list(active)
        if len(groups) != len(ids):
            messages.error(request, _("有商品已删除或不可用，请重新勾选。"))
            return redirect(back)
        return render(request, "factory/product_batch_confirm.html", {
            "action": action,
            "groups": groups,
            "cancel_url": back,
            "confirmation": signing.dumps(
                [request.user.pk, action, _batch_identity(groups), back], salt=BATCH_CONFIRM_SALT, compress=True,
            ),
        })

    with transaction.atomic():
        groups = list(active.select_for_update())
        if len(groups) != len(ids) or (expected is not None and _batch_identity(groups) != expected):
            messages.error(request, _("所选商品已变更，请重新勾选后再操作。"))
            return redirect(back)
        if action == "list" and _has_unconfigured_meat(groups):
            messages.error(request, MISSING_MEAT_TERMS)
            return redirect(back)
        if action == "delete" and _has_stock_links(groups):
            messages.error(request, _("删除商品前，请先解除共享库存。"))
            return redirect(back)
        _apply_status(request.user, groups, action)

    messages.success(request, BATCH_SUCCESS[action] % {"count": len(groups)})
    return redirect(_inventory_location(back, batch_done=True))


def _status_snapshot(group, listed_count):
    return {"listed_variants": listed_count, "deleted_at": group.deleted_at.isoformat() if group.deleted_at else None}


def _has_stock_links(groups):
    items = Product.objects.filter(group_id__in=[group.pk for group in groups])
    return items.filter(stock_source__isnull=False).exists() or items.filter(stock_aliases__isnull=False).exists()


def _has_unconfigured_meat(groups):
    category_ids = {group.category_id for group in groups if group.category_id}
    meat_ids = set(
        InventoryCategory.objects.filter(pk__in=category_ids, is_meat=True)
        .select_for_update().order_by("pk").values_list("pk", flat=True)
    )
    return Product.objects.filter(
        group_id__in=[group.pk for group in groups if group.category_id in meat_ids],
        price_per_pound=False,
    ).exists()


def _apply_status(user, groups, action):
    variants = Product.objects.filter(group_id__in=[group.pk for group in groups])
    counts, listed_counts = Counter(), Counter()
    for group_id, is_listed in variants.select_for_update().order_by("pk").values_list("group_id", "is_listed"):
        counts[group_id] += 1
        if is_listed:
            listed_counts[group_id] += 1

    if action != "restore":
        listed = action == "list"
        variants.filter(is_listed=not listed).update(is_listed=listed)
    updated = []
    deleted_at = timezone.now() if action == "delete" else None
    for group in groups:
        before = _status_snapshot(group, listed_counts[group.pk])
        if action == "delete" and group.deleted_at is None:
            group.deleted_at = deleted_at
            updated.append(group)
        elif action == "restore" and group.deleted_at is not None:
            group.deleted_at = None
            updated.append(group)
        if action == "restore":
            listed_count = listed_counts[group.pk]
        else:
            listed_count = counts[group.pk] if listed else 0
        record(user, "update", group, before, _status_snapshot(group, listed_count))
    if updated:
        ProductGroup.objects.bulk_update(updated, ("deleted_at",))
