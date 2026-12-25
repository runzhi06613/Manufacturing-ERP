import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def flag(name, default="0"):
    return os.getenv(name, default).lower() in {"1", "true", "yes"}


def entries(name, default=""):
    return [value.strip() for value in os.getenv(name, default).split(",") if value.strip()]


DEBUG = flag("DJANGO_DEBUG")
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if DEBUG and not SECRET_KEY:
    SECRET_KEY = "django-insecure-local-factory-erp-only"
if not DEBUG and len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("DJANGO_SECRET_KEY must contain at least 50 characters.")
ALLOWED_HOSTS = entries("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
CSRF_TRUSTED_ORIGINS = entries("DJANGO_CSRF_TRUSTED_ORIGINS")
CSRF_FAILURE_VIEW = "store.views.csrf_failure"
ERP_STATEMENT_REMIT_TO = os.getenv("ERP_STATEMENT_REMIT_TO", "").replace(r"\n", "\n").strip()
SHOP_CANCELLATION_PHONE = os.getenv("ERP_SHOP_CANCELLATION_PHONE", "").strip()
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
ERP_AI_ENABLED = flag("ERP_AI_ENABLED", "1")
ERP_AI_PER_HOUR = int(os.getenv("ERP_AI_PER_HOUR", "60"))
ERP_AI_PER_DAY = int(os.getenv("ERP_AI_PER_DAY", "100"))
ERP_AI_DAILY_TOKEN_ALERT = int(os.getenv("ERP_AI_DAILY_TOKEN_ALERT", "100000"))
ERP_RECEIPT_CLOUD_AI = flag("ERP_RECEIPT_CLOUD_AI")
ERP_SEPARATE_WORKSPACE_SESSIONS = flag("ERP_SEPARATE_WORKSPACE_SESSIONS")
ERP_CUSTOMER_RESTOCK_ENABLED = flag("ERP_CUSTOMER_RESTOCK_ENABLED")


INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "store.apps.StoreConfig",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "store.workspace_sessions.WorkspaceCookieMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "store.account_passwords.PrivateSessionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "store.access.workspace_context",
        "store.support_inbox.inbox_context",
        "store.receipt_catalog.receipt_inventory_context",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": os.getenv("POSTGRES_DB", "factory_erp"),
    "USER": os.getenv("POSTGRES_USER", "factory_erp"),
    "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
    "HOST": os.getenv("POSTGRES_HOST", "127.0.0.1"),
    "PORT": os.getenv("POSTGRES_PORT", "5432"),
    "CONN_HEALTH_CHECKS": True,
    "OPTIONS": {"connect_timeout": 5, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3},
}}
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "zh-hans"
LANGUAGES = [("zh-hans", "简体中文"), ("zh-hant", "繁體中文"), ("en", "English")]
LOCALE_PATHS = [BASE_DIR / "locale"]
LANGUAGE_COOKIE_SAMESITE = "Lax"
LANGUAGE_COOKIE_AGE = 365 * 24 * 60 * 60
LANGUAGE_COOKIE_HTTPONLY = True
TIME_ZONE = os.getenv("DJANGO_TIME_ZONE", "Asia/Shanghai")
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_NAME = "factory_commerce_session"
CSRF_COOKIE_NAME = "factory_commerce_csrf"
LANGUAGE_COOKIE_NAME = "factory_commerce_language"
SESSION_COOKIE_AGE = 12 * 60 * 60
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"
if flag("DJANGO_SECURE_HTTPS"):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^health/$"]
    SECURE_HSTS_SECONDS = 31536000
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    LANGUAGE_COOKIE_SECURE = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT", str(BASE_DIR / "media")))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": (
        "django.contrib.staticfiles.storage.StaticFilesStorage" if DEBUG
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )},
}
FILE_UPLOAD_MAX_MEMORY_SIZE = 1_048_576
DATA_UPLOAD_MAX_MEMORY_SIZE = 2_097_152
# One listing can submit 100 variant rows and the shared product fields.
DATA_UPLOAD_MAX_NUMBER_FIELDS = 1_400
DATA_UPLOAD_MAX_NUMBER_FILES = 101

# Company statement mail is opt-in and independent from operations alerts.
ERP_STATEMENT_SMTP = {
    "host": os.getenv("ERP_STATEMENT_SMTP_HOST", "").strip(),
    "port": os.getenv("ERP_STATEMENT_SMTP_PORT", "").strip(),
    "username": os.getenv("ERP_STATEMENT_SMTP_USER", "").strip(),
    "password": os.getenv("ERP_STATEMENT_SMTP_PASSWORD", ""),
    "use_ssl": flag("ERP_STATEMENT_SMTP_SSL"),
    "sender": os.getenv("ERP_STATEMENT_SMTP_FROM", "").strip(),
}
