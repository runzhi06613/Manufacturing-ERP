from django.contrib.auth.views import LogoutView
from django.urls import include, path
from django.views.i18n import set_language

from store import readiness, account_passwords, views, workspace_settings
from store.access import customer_required, factory_required, finance_required

urlpatterns = [
    path("", views.home, name="home"),
    path("health/status/", readiness.status, name="ops_status"),
    path("health/", views.health, name="health"),
    path("login/", views.WorkspaceLogin.as_view(), name="login"),
    path("factory/login/", views.WorkspaceLogin.as_view(workspace="factory"), name="factory_login"),
    path("shop/login/", views.WorkspaceLogin.as_view(workspace="customer"), name="shop_login"),
    path("finance/login/", views.WorkspaceLogin.as_view(workspace="finance"), name="finance_login"),
    path("account/password/", account_passwords.change_password, name="change_password"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("language/", set_language, name="set_language"),
    path("media/products/<int:pk>/", views.product_image, name="product_image"),
    path("media/product-groups/<int:pk>/", views.product_group_image, name="product_group_image"),
]
for prefix, permission in (("factory", factory_required), ("shop", customer_required), ("finance", finance_required)):
    urlpatterns.extend([
        path(f"{prefix}/account/password/", permission(account_passwords.change_password), name=f"{prefix}_change_password"),
        path(f"{prefix}/settings/", permission(workspace_settings.page), name=f"{prefix}_settings"),
        path(f"{prefix}/settings/features/", permission(workspace_settings.page), {"show_features": True}, name=f"{prefix}_features"),
        path(f"{prefix}/logout/", LogoutView.as_view(next_page=f"/{prefix}/login/"), name=f"{prefix}_logout"),
        path(f"{prefix}/language/", set_language, name=f"{prefix}_set_language"),
    ])
    if prefix != "finance":
        urlpatterns.extend([
            path(f"{prefix}/media/products/<int:pk>/", permission(views.product_image), name=f"{prefix}_product_image"),
            path(f"{prefix}/media/product-groups/<int:pk>/", permission(views.product_group_image), name=f"{prefix}_product_group_image"),
        ])
urlpatterns.extend([
    path("factory/", include("store.factory_urls")),
    path("shop/", include("store.shop_urls")),
    path("finance/", include("store.finance_urls")),
])
