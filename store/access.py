from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.urls import reverse

CUSTOMER_GROUP = "store-customer"
WAREHOUSE_GROUP = "store-warehouse"
FINANCE_GROUP = "store-finance"


def is_admin(user):
    return user.is_authenticated and user.is_active and user.is_superuser


def _groups(user):
    if not hasattr(user, "_store_groups"):
        user._store_groups = set(user.groups.values_list("name", flat=True))
    return user._store_groups


def is_finance(user):
    return (
        user.is_authenticated and user.is_active and not user.is_superuser
        and FINANCE_GROUP in _groups(user)
    )


def is_factory(user):
    return is_admin(user) or (
        user.is_authenticated and user.is_active and not is_finance(user) and WAREHOUSE_GROUP in _groups(user)
    )


def is_customer(user):
    return (
        user.is_authenticated and user.is_active and not is_factory(user)
        and not is_finance(user) and CUSTOMER_GROUP in _groups(user)
    )


def workspace_context(request):
    user = request.user
    if is_finance(user):
        kind = "finance"
        home = "finance:dashboard"
        settings_route = "finance_settings"
    elif is_factory(user):
        kind = "factory"
        home = "factory:dashboard"
        settings_route = "factory_settings"
    elif is_customer(user):
        kind = "customer"
        home = "shop:catalog"
        settings_route = "shop_settings"
    else:
        kind = ""
        home = "home"
        settings_route = ""
    return {
        "workspace_kind": kind,
        "workspace_home": home,
        "workspace_settings_route": settings_route,
        "factory_admin": is_admin(user),
    }


def _requires(check, login_name):
    def decorator(view):
        @wraps(view)
        def guarded(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path(), reverse(login_name))
            if not check(request.user):
                raise PermissionDenied
            if login_name == "factory_login":
                from .factory_live import watch_page
                watch_page(request)
            return view(request, *args, **kwargs)
        return guarded
    return decorator


factory_required = _requires(is_factory, "factory_login")
admin_required = _requires(is_admin, "factory_login")
customer_required = _requires(is_customer, "shop_login")
finance_required = _requires(is_finance, "finance_login")
