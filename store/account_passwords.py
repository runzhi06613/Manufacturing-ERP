from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model, password_validation, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .access import CUSTOMER_GROUP, is_customer, is_factory, is_finance
from .audit import record, snapshot
from .models import CustomerBillingProfile, TemporaryPassword
from .workspace_sessions import workspace_prefix, workspace_reverse


@transaction.atomic
def create_portal_account(actor, group_name, *, username, password, display_name="", email="", billing_address=""):
    group, _created = Group.objects.select_for_update().get_or_create(name=group_name)
    users = get_user_model().objects
    if users.filter(username__iexact=username).exists():
        raise IntegrityError
    account = users.create_user(username=username, password=password, first_name=display_name, email=email)
    account.groups.add(group)
    TemporaryPassword.objects.create(user=account)
    after = snapshot(account, ("username", "first_name", "is_active"))
    if group_name == CUSTOMER_GROUP and billing_address:
        CustomerBillingProfile.objects.create(customer=account, address=billing_address)
        after["billing_address"] = billing_address
    record(actor, "create", account, {}, after)
    return account


@transaction.atomic
def reset_portal_password(actor, user_id, password):
    account = get_user_model().objects.select_for_update().get(pk=user_id)
    account.set_password(password)
    account.save(update_fields=["password"])
    TemporaryPassword.objects.get_or_create(user=account)
    record(actor, "password_reset", account, {}, {"username": account.username})


def validated_password(password, user):
    try:
        password_validation.validate_password(password, user)
    except ValidationError as exc:
        errors = {
            "password_too_short": _("使用至少 10 个字符的密码。"),
            "password_too_common": _("密码过于常见，请选择更难猜的密码。"),
            "password_entirely_numeric": _("密码不能只包含数字。"),
            "password_too_similar": _("密码与账号资料过于相似。"),
        }
        raise ValidationError([errors.get(error.code, error) for error in exc.error_list]) from None
    return password


class ConfirmPasswordForm(forms.Form):
    password = forms.CharField(label=_("新密码"), max_length=256, strip=False,
                               widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    password_confirm = forms.CharField(label=_("确认密码"), max_length=256, strip=False,
                                       widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))

    def __init__(self, *args, customer=None, **kwargs):
        self.customer = customer
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        password = data.get("password")
        if password:
            if data.get("password_confirm") and data["password_confirm"] != password:
                self.add_error("password_confirm", _("两次输入的密码不一致。"))
            user = self.customer or get_user_model()(username=data.get("username", ""))
            try:
                validated_password(password, user)
            except ValidationError as exc:
                self.add_error("password", exc)
        return data


class ChangePasswordForm(ConfirmPasswordForm):
    old_password = forms.CharField(label=_("当前密码"), max_length=256, strip=False,
                                   widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))
    field_order = ("old_password", "password", "password_confirm")

    def clean_old_password(self):
        password = self.cleaned_data["old_password"]
        if not self.customer.check_password(password):
            raise ValidationError(_("当前密码不正确。"))
        return password

    def clean(self):
        data = super().clean()
        if data.get("password") and data["password"] == data.get("old_password"):
            self.add_error("password", _("新密码必须与当前密码不同。"))
        return data


class PrivateSessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated:
            prefix = workspace_prefix(request.path_info)
            password_path = workspace_reverse("change_password", prefix)
            permitted = {password_path, workspace_reverse("logout", prefix),
                         workspace_reverse("set_language", prefix), reverse("health")}
            if (request.path_info not in permitted and (is_customer(user) or is_finance(user))
                    and TemporaryPassword.objects.filter(user=user).exists()):
                response = redirect(password_path)
            else:
                response = self.get_response(request)
            patch_cache_control(response, private=True, no_store=True)
            return response
        return self.get_response(request)


@sensitive_post_parameters()
@login_required
@require_http_methods(["GET", "POST"])
def change_password(request):
    if is_factory(request.user):
        base, destination = "factory/base.html", "factory:dashboard"
    elif is_finance(request.user):
        base, destination = "finance/base.html", "finance:dashboard"
    elif is_customer(request.user):
        base, destination = "shop/base.html", "shop:catalog"
    else:
        return redirect("home")
    if request.method == "POST":
        with transaction.atomic():
            user = get_user_model().objects.select_for_update().get(pk=request.user.pk)
            form = ChangePasswordForm(request.POST, customer=user)
            if form.is_valid():
                user.set_password(form.cleaned_data["password"])
                user.save(update_fields=["password"])
                TemporaryPassword.objects.filter(user=user).delete()
                update_session_auth_hash(request, user)
                messages.success(request, _("密码已修改。"))
                return redirect(destination)
    else:
        form = ChangePasswordForm(customer=request.user)
    return render(request, "store/change_password.html", {
        "password_base": base,
        "form": form, "temporary": TemporaryPassword.objects.filter(user=request.user).exists(),
    })
