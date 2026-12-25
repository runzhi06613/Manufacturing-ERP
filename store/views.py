from datetime import timedelta
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView, redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef
from django.db import OperationalError, connection, transaction
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext_lazy as _
from django.views.csrf import csrf_failure as default_csrf_failure
from django.views.decorators.http import require_GET

from .access import is_customer, is_factory, is_finance
from .customer_catalog import customer_catalog
from .images import product_thumbnail
from .models import LoginThrottle, Product, ProductGroup, TemporaryPassword
from .workspace_sessions import workspace_reverse

LOGIN_WINDOW = timedelta(minutes=10)
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


class WorkspaceAuthenticationForm(AuthenticationForm):
    required_workspace = ""

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        checks = {"factory": is_factory, "customer": is_customer, "finance": is_finance}
        check = checks.get(self.required_workspace)
        allowed = check(user) if check else (is_factory(user) or is_customer(user))
        if not allowed:
            raise self.get_invalid_login_error()


class WorkspaceLogin(LoginView):
    template_name = "store/login.html"
    authentication_form = WorkspaceAuthenticationForm
    redirect_authenticated_user = True
    workspace = ""

    def dispatch(self, request, *args, **kwargs):
        if settings.ERP_SEPARATE_WORKSPACE_SESSIONS and not self.workspace:
            return redirect("home")
        return super().dispatch(request, *args, **kwargs)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.required_workspace = self.workspace
        return form

    def get_context_data(self, **kwargs):
        if self.request.method == "GET" and self.request.GET.get("expired") == "1":
            kwargs["login_error"] = _("这项操作已失效，请重新发起。")
        return super().get_context_data(login_workspace=self.workspace, **kwargs)

    def get_success_url(self):
        user = self.request.user
        destination = self.get_redirect_url()
        path = urlsplit(destination).path
        if is_factory(user):
            if path.startswith("/factory/") and path != reverse("factory_login"):
                return destination
            return reverse("factory:dashboard")
        if is_finance(user):
            if TemporaryPassword.objects.filter(user=user).exists():
                return workspace_reverse("change_password", "finance")
            if path.startswith("/finance/") and path != reverse("finance_login"):
                return destination
            return reverse("finance:dashboard")
        if is_customer(user):
            if TemporaryPassword.objects.filter(user=user).exists():
                return workspace_reverse("change_password", "shop")
            if path.startswith("/shop/") and path != reverse("shop_login"):
                return destination
            return reverse("shop:catalog")
        raise PermissionDenied

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        address = request.META.get("REMOTE_ADDR", "")
        if request.is_secure():
            address = request.META.get("HTTP_X_REAL_IP", address)
        username = request.POST.get("username", "").strip().casefold()[:150]
        address_key = _login_key("address", address)
        account_key = _login_key("account", address + "|" + username)
        now = timezone.now()

        buckets = []
        for key, limit in sorted(((address_key, 80), (account_key, 12))):
            item, _created = LoginThrottle.objects.select_for_update().get_or_create(
                key=key, defaults={"started_at": now},
            )
            if item.started_at <= now - LOGIN_WINDOW:
                item.started_at, item.attempts = now, 0
            if item.attempts >= limit:
                response = self.render_to_response(self.get_context_data(
                    form=self.get_form(),
                    login_error=_("登录尝试次数过多，请稍后再试。"),
                ), status=429)
                response["Retry-After"] = str(max(1, int((item.started_at + LOGIN_WINDOW - now).total_seconds())))
                return response
            buckets.append(item)

        response = super().post(request, *args, **kwargs)
        for item in buckets:
            if response.status_code != 302:
                item.attempts += 1
            elif item.key == account_key:
                item.attempts = 0
            item.save(update_fields=["started_at", "attempts"])
        return response


def csrf_failure(request, reason=""):
    # Django 5.2 checks origin/referer and token format before this mismatch.
    # Never process or replay the rejected POST. Fail closed on unknown reasons.
    if request.method == "POST" and reason == "CSRF token from POST incorrect.":
        for prefix, allowed, landing in (
            ("factory", is_factory, "factory:dashboard"),
            ("shop", is_customer, "shop:catalog"),
            ("finance", is_finance, "finance:dashboard"),
        ):
            login = f"{prefix}_login"
            if request.path_info != reverse(login):
                continue
            if allowed(request.user):
                return redirect(landing)
            if request.user.is_authenticated:
                # Shared-session installations must not switch identities.
                return redirect("home")
            query = {"expired": "1"}
            target = request.GET.get("next", "")
            if target.startswith(f"/{prefix}/") and "\\" not in target:
                query["next"] = target
            response = redirect(reverse(login, query=query))
            response.status_code = 303
            return response
    return default_csrf_failure(request, reason=reason)


def _login_key(scope, value):
    return salted_hmac("factory-commerce-login-" + scope, value, algorithm="sha256").hexdigest()


@require_GET
def home(request):
    if is_factory(request.user):
        return redirect("factory:dashboard")
    if is_customer(request.user):
        return redirect("shop:catalog")
    return render(request, "store/home.html")


@require_GET
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except OperationalError:
        return HttpResponse("unavailable\n", status=503, content_type="text/plain")
    return HttpResponse("ok\n", content_type="text/plain")


def _render_image(image_field, *, thumbnail=False):
    suffix = PurePosixPath(image_field.name).suffix.lower()
    if suffix not in IMAGE_TYPES:
        raise Http404
    if thumbnail:
        response = _thumbnail_response(image_field)
    else:
        try:
            image = image_field.open("rb")
        except FileNotFoundError as error:
            raise Http404 from error
        response = FileResponse(image, content_type=IMAGE_TYPES[suffix])
    response["Cache-Control"] = "private, no-store"
    return response


def _thumbnail_response(image_field):
    data = product_thumbnail(image_field)
    if data:
        return HttpResponse(data, content_type="image/webp")
    # Authorized record with a missing or unreadable file. Never fall back to a large download.
    return HttpResponse(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" fill="none" stroke="#8a9eb9" '
        'stroke-width="1.5"><rect x="12" y="14" width="24" height="20" rx="3"/>'
        '<circle cx="20" cy="21" r="2"/><path d="m12 30 6-4 4 3 6-7 8 8"/></svg>',
        content_type="image/svg+xml",
    )


@require_GET
def product_image(request, pk):
    user = request.user
    if not user.is_authenticated:
        return redirect_to_login(request.get_full_path(), reverse("shop_login"))
    if not (is_factory(user) or is_customer(user)):
        raise PermissionDenied
    products = Product.objects.exclude(image="")
    if not is_factory(user):
        products = customer_catalog(user, products=products)
    return _render_image(get_object_or_404(products, pk=pk).image, thumbnail=request.GET.get("thumb") == "1")


@require_GET
def product_group_image(request, pk):
    user = request.user
    if not user.is_authenticated:
        return redirect_to_login(request.get_full_path(), reverse("shop_login"))
    if not (is_factory(user) or is_customer(user)):
        raise PermissionDenied
    groups = ProductGroup.objects.exclude(image="")
    if not is_factory(user):
        groups = groups.filter(Exists(customer_catalog(user).filter(group_id=OuterRef("pk"))))
    return _render_image(get_object_or_404(groups, pk=pk).image, thumbnail=request.GET.get("thumb") == "1")
