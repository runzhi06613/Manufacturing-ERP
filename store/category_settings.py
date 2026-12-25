from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Value
from django.db.models.functions import Lower
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import admin_required
from .audit import record, snapshot
from .models import InventoryCategory


def _categories_named(name):
    return InventoryCategory.objects.alias(folded_name=Lower("name")).filter(folded_name=Lower(Value(name)))


class InventoryCategoryForm(forms.ModelForm):
    is_meat = forms.BooleanField(
        label=_("肉类分类"), required=False,
        help_text=_("选择该分类编辑商品时，可填写每箱标称重量和每磅售价。已保存商品以原设置继续销售，直到单独编辑。"),
    )

    class Meta:
        model = InventoryCategory
        fields = ("name", "english_name", "is_meat", "is_internal")

    def clean_name(self):
        name = self.cleaned_data["name"]
        if _categories_named(name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError(_("分类名称已存在。"), code="duplicate")
        return name


@admin_required
@require_GET
def category_settings(request):
    categories = InventoryCategory.objects.annotate(
        product_group_count=Count("product_groups", distinct=True) + Count("extra_groups", distinct=True)
    ).order_by("name", "pk")
    page = Paginator(categories, 24).get_page(request.GET.get("page"))
    return render(request, "factory/category_settings.html", {"page": page})


def _category_form(request, category=None):
    editing = category is not None
    inline = not editing and request.method == "POST" and request.headers.get("Accept") == "application/json"
    form = InventoryCategoryForm(request.POST if request.method == "POST" else None, instance=category)
    if form.is_valid():
        try:
            with transaction.atomic():
                if editing:
                    previous = InventoryCategory.objects.select_for_update().get(pk=category.pk)
                    fields = tuple(form.Meta.fields)
                    before = snapshot(previous, fields)
                    updated = form.save(commit=False)
                    if "english_name" not in request.POST:
                        updated.english_name = previous.english_name
                    if previous.is_internal and not updated.is_internal:
                        if request.POST.get("internal_before") != "1":
                            form.add_error(None, _("请重新打开分类后再取消仅后台可见。"))
                            return render(request, "factory/category_form.html", {
                                "form": form, "page_title": _("编辑分类"),
                            }, status=409)
                    updated.save(update_fields=fields)
                    record(request.user, "update", updated, before, snapshot(updated, fields))
                else:
                    created = form.save()
                    record(request.user, "create", created, {}, snapshot(created, (*form.Meta.fields, "is_active")))
        except IntegrityError:
            form.add_error("name", forms.ValidationError(_("分类名称已存在。"), code="duplicate"))
        else:
            if inline:
                return _inline_category_response(created, status=201)
            messages.success(request, _("分类已更新。") if editing else _("分类已创建。"))
            return redirect("factory:category_settings")
    if inline:
        if form.has_error("name", "duplicate"):
            existing = _categories_named(request.POST.get("name", "").strip()).filter(is_active=True).first()
            if existing:
                return _inline_category_response(existing)
        errors = form.errors.get("name") or form.non_field_errors()
        return JsonResponse({"error": str(errors[0])}, status=400)
    return render(request, "factory/category_form.html", {
        "form": form,
        "page_title": _("编辑分类") if editing else _("新增分类"),
    })


def _inline_category_response(category, *, status=200):
    data = {"id": category.pk, "name": category.name}
    if category.is_meat:
        data["is_meat"] = True
    return JsonResponse(data, status=status)


@admin_required
@require_http_methods(["GET", "POST"])
def category_new(request):
    return _category_form(request)


@admin_required
@require_http_methods(["GET", "POST"])
def category_edit(request, pk):
    return _category_form(request, get_object_or_404(InventoryCategory, pk=pk))


@admin_required
@require_POST
@transaction.atomic
def category_status(request, pk):
    active = request.POST.get("active")
    if active not in ("0", "1"):
        raise Http404
    category = get_object_or_404(InventoryCategory.objects.select_for_update(), pk=pk)
    state = active == "1"
    if category.is_active != state:
        before = snapshot(category, ("name", "is_active"))
        category.is_active = state
        category.save(update_fields=["is_active"])
        record(request.user, "update", category, before, snapshot(category, ("name", "is_active")))
    messages.success(request, _("分类已启用。") if state else _("分类已停用。"))
    return redirect("factory:category_settings")
