from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import FINANCE_GROUP, admin_required
from .account_passwords import create_portal_account, reset_portal_password
from .audit import record, snapshot
from .factory_forms import CustomerForm, ResetCustomerPasswordForm


def _accounts():
    return get_user_model().objects.filter(
        groups__name=FINANCE_GROUP, is_superuser=False, is_staff=False,
    ).order_by("username")


@admin_required
@require_GET
def accounts(request):
    page = Paginator(_accounts(), 24).get_page(request.GET.get("page"))
    return render(request, "factory/finance_accounts.html", {"page": page})


@admin_required
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def new_account(request):
    form = CustomerForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            create_portal_account(request.user, FINANCE_GROUP, username=form.cleaned_data["username"],
                                  password=form.cleaned_data["password"])
        except IntegrityError:
            form.add_error("username", _("该账号已存在。"))
        else:
            messages.success(request, _("财务账号已开通。"))
            return redirect("factory:customer_finance_accounts")
    return render(request, "factory/customer_form.html", {
        "form": form, "page_title": _("开通财务账号"), "back_url": reverse("factory:customer_finance_accounts"),
    })


@admin_required
@require_POST
@transaction.atomic
def status(request, pk):
    account = get_object_or_404(_accounts().select_for_update(of=("self",)), pk=pk)
    change = request.POST.get("active")
    if change not in ("0", "1"):
        raise Http404
    active = change == "1"
    if account.is_active != active:
        previous = snapshot(account, ("username", "is_active"))
        account.is_active = active
        account.save(update_fields=["is_active"])
        record(request.user, "update", account, previous, snapshot(account, ("username", "is_active")))
    messages.success(request, _("财务账号已启用。") if active else _("财务账号已停用。"))
    return redirect("factory:customer_finance_accounts")


@admin_required
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def password(request, pk):
    account = get_object_or_404(_accounts(), pk=pk)
    form = ResetCustomerPasswordForm(request.POST if request.method == "POST" else None, customer=account)
    if form.is_valid():
        reset_portal_password(request.user, account.pk, form.cleaned_data["password"])
        messages.success(request, _("财务密码已重设。"))
        return redirect("factory:customer_finance_accounts")
    return render(request, "factory/customer_form.html", {
        "form": form, "page_title": _("重设财务密码"), "customer": account,
        "back_url": reverse("factory:customer_finance_accounts"),
    })
