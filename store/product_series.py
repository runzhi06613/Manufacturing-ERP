"""Factory-side management of storefront families, independent of physical inventory."""
from os.path import commonprefix
from unicodedata import normalize
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core import signing
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .access import factory_required
from .audit import record
from .models import Product, ProductDisplayRule, ProductGroup
from .product_lifecycle import _batch_selection, _inventory_location
from .shop_series import catalog_families, series_part


SALT = "store.factory.product-series.v1"


def _active_groups():
    return ProductGroup.objects.filter(
        Exists(Product.objects.filter(group_id=OuterRef("pk"))), deleted_at__isnull=True,
    )


def describe_families(groups):
    """Attach whole-family actions even if only one member is on this page."""
    families = {pk: ids for ids in catalog_families(_active_groups()) if len(ids) > 1 for pk in ids}
    for group in groups:
        group.family_ids = families.get(group.pk, [])
        rule = getattr(group, "display_rule", None)
        part = series_part(group.name) if rule is None else None
        if not (part or (rule and rule.family)):
            group.family_ids = []
        if group.family_ids:
            group.family_title, group.family_axis, group.family_value = (
                (rule.title, rule.get_axis_display(), rule.value) if rule else part
            )
            group.family_manual = bool(rule)
        elif rule:
            group.separate = True


def _snapshot(group):
    rule = getattr(group, "display_rule", None)
    if not rule:
        return {"mode": "auto"}
    if not rule.family:
        return {"mode": "separate"}
    return {"mode": "manual", "family": str(rule.family), "title": rule.title,
            "axis": rule.axis, "value": rule.value}


def _identity(groups):
    # Bind confirmations to identities and display decisions, not fluctuating stock.
    return [[g.pk, g.name, g.asin, g.category_id, g.option_names, g.family_ids,
             str(getattr(getattr(g, "display_rule", None), "revision", ""))] for g in groups]


class SeriesForm(forms.Form):
    title = forms.CharField(label=_("同款名称"), max_length=160, strip=True)
    axis = forms.ChoiceField(label=_("区分方式"), widget=forms.RadioSelect,
                             choices=ProductDisplayRule._meta.get_field("axis").choices)

    def __init__(self, groups, data=None):
        super().__init__(data)
        titles, axes = [], []
        self.groups = groups
        for group in groups:
            part = series_part(group.name)
            value = ""
            if getattr(group, "family_manual", False):
                titles.append(group.family_title)
                axes.append(group.display_rule.axis)
                value = group.family_value
            elif part and part[1] in ("尺寸", "型号"):
                titles.append(part[0])
                axes.append("size" if part[1] == "尺寸" else "model")
                value = part[2]
            self.fields[f"value_{group.pk}"] = forms.CharField(
                label=group.name, max_length=80, initial=value,
                error_messages={"required": _("请填写这款商品的规格值。")},
            )
            group.value_field = self[f"value_{group.pk}"]
        prefix = commonprefix([g.name for g in groups]).strip(" \t-/·#（(")
        self.initial["title"] = (titles[0] if len(titles) == len(groups) and len(set(titles)) == 1
                                 else prefix if len(prefix) > 1 else "")
        self.initial["axis"] = "model" if "model" in axes else "size"
        self.fields["title"].widget.attrs["placeholder"] = _("例如：陶瓷餐盘")

    def clean(self):
        cleaned = super().clean()
        seen = set()
        for group in self.groups:
            key = f"value_{group.pk}"
            if key not in cleaned:
                continue
            cleaned[key] = " ".join(cleaned[key].split())
            normalized = normalize("NFKC", cleaned[key]).casefold()
            if normalized in seen:
                self.add_error(key, _("规格值重复，请为每款商品填写不同的值。"))
            seen.add(normalized)
        return cleaned


def _save(actor, groups, form):
    family = uuid4() if form else None
    data = form.cleaned_data if form else {}
    for group in groups:
        before = _snapshot(group)
        # The product-group rows were locked in PK order before reading the rule.
        rule, _created = ProductDisplayRule.objects.update_or_create(
            group=group, defaults=dict(family=family, title=data.get("title", ""), axis=data.get("axis", ""),
                                       value=data.get(f"value_{group.pk}", ""), revision=uuid4()),
        )
        group.display_rule = rule
        record(actor, "update", group, {"display": before}, {"display": _snapshot(group)})


@factory_required
@never_cache
@require_POST
@transaction.atomic
def product_series(request):
    data = request.POST
    back = _inventory_location(data.get("return_to", ""))
    confirmed = "confirmation" in data
    if confirmed:
        if data.get("confirm") != "yes":
            return HttpResponseBadRequest(_("请先确认此操作。"))
        try:
            user_id, action, expected, back = signing.loads(data["confirmation"], salt=SALT, max_age=1800)
        except signing.BadSignature:
            messages.error(request, _("确认已失效，请重新勾选商品。"))
            return redirect(back)
        if user_id != request.user.pk or "selected" in data or data.get("action", action) != action:
            return HttpResponseBadRequest(_("勾选的商品无效，请重新选择。"))
        ids = {row[0] for row in expected}
    else:
        if "confirm" in data:
            return HttpResponseBadRequest(_("请先确认此操作。"))
        action = data.get("action")
        try:
            ids = _batch_selection(request)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(back)
    if action not in ("merge", "split"):
        return HttpResponseBadRequest()
    if action == "merge" and len(ids) < 2:
        messages.error(request, _("请至少勾选两款商品再合并。"))
        return redirect(back)

    selected = _active_groups().filter(pk__in=ids).order_by("pk")
    if confirmed:
        # Acquire the lock before joining nullable rules so concurrent confirmations
        # see the committed revision, including previously absent rules.
        list(selected.select_for_update(of=("self",)).values_list("pk", flat=True))
    groups = list(selected.select_related("display_rule", "category").prefetch_related("variants"))
    describe_families(groups)
    if len(groups) != len(ids) or (confirmed and _identity(groups) != expected):
        messages.error(request, _("商品或同款设置已变动，请重新勾选后核对。"))
        return redirect(back)
    if action == "split" and not any(g.family_ids for g in groups):
        messages.error(request, _("勾选的商品已单独展示，无需拆开。"))
        return redirect(back)
    form = SeriesForm(groups, data if confirmed else None) if action == "merge" else None
    if confirmed and (form is None or form.is_valid()):
        changed = groups if form else [g for g in groups if g.family_ids]
        _save(request.user, changed, form)
        if form:
            messages.success(request, _("已将 %(count)d 款商品合并为「%(title)s」。") %
                             {"count": len(groups), "title": form.cleaned_data["title"]})
        else:
            messages.success(request, _("已拆开 %(count)d 款商品，后续将单独展示。") % {"count": len(changed)})
        return redirect(_inventory_location(back, batch_done=True))

    confirmation = (data["confirmation"] if confirmed else signing.dumps(
        [request.user.pk, action, _identity(groups), back], salt=SALT, compress=True,
    ))
    return render(request, "factory/product_series.html", {
        "groups": groups, "form": form, "action": action, "cancel_url": back,
        "confirmation": confirmation,
        "partial": any(set(g.family_ids) - ids for g in groups),
    })
