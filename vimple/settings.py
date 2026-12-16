"""Django settings for the Vimple backend."""

import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")


def env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default):
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-insecure-key")
DEBUG = env_bool("DEBUG", default=False)

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1,.onrender.com")
_CSRF_ORIGINS = (
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "https://vimple-backend.onrender.com",
)
CSRF_TRUSTED_ORIGINS = list(
    dict.fromkeys([*env_list("CSRF_TRUSTED_ORIGINS", ""), *_CSRF_ORIGINS])
)

TASKS_API_TOKEN = os.environ.get("TASKS_API_TOKEN", "")

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
MELI_CLIENT_ID = os.environ.get("MELI_CLIENT_ID", "")
MELI_CLIENT_SECRET = os.environ.get("MELI_CLIENT_SECRET", "")
MELI_AUTH_URL = os.environ.get(
    "MELI_AUTH_URL",
    "https://auth.mercadolibre.com.ar/authorization",
)
MELI_TOKEN_URL = "https://api.mercadolibre.com/oauth/token"
MELI_WEBHOOK_SECRET = os.environ.get("MELI_WEBHOOK_SECRET", "")
# Mercado Pago (mercadopago app): its own OAuth application, created at Mercado Pago Developers.
MERCADOPAGO_CLIENT_ID = os.environ.get("MERCADOPAGO_CLIENT_ID", "").strip()
MERCADOPAGO_CLIENT_SECRET = os.environ.get("MERCADOPAGO_CLIENT_SECRET", "").strip()
MERCADOPAGO_AUTH_URL = os.environ.get("MERCADOPAGO_AUTH_URL", "https://auth.mercadopago.com/authorization")
MERCADOPAGO_API_URL = "https://api.mercadopago.com"
# Mistral writes suggestions the user reviews (vimple/ai.py). Empty hides the AI buttons; tests never call it.
MISTRAL_API_KEY = "" if sys.argv[1:2] == ["test"] else os.environ.get("MISTRAL_API_KEY", "").strip()
MISTRAL_MODEL = os.environ.get("MISTRAL_MODEL", "").strip() or "mistral-small-latest"
# Google Picker for choosing receipt folders. Empty hides the Drive buttons.
GOOGLE_PICKER_API_KEY = os.environ.get("GOOGLE_PICKER_API_KEY", "")
GOOGLE_CLOUD_PROJECT_NUMBER = os.environ.get("GOOGLE_CLOUD_PROJECT_NUMBER", "")

SITE_ID = 1

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# Google verifies the address, so there is no confirmation mail and no password form.
ACCOUNT_EMAIL_VERIFICATION = "none"
SOCIALACCOUNT_EMAIL_VERIFICATION = "none"
SOCIALACCOUNT_ONLY = True
# Keeps Google tokens so an admin who connects Drive can pick receipt folders.
SOCIALACCOUNT_STORE_TOKENS = True
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*"]
LOGIN_URL = "google_login"
LOGIN_REDIRECT_URL = "profile"
ACCOUNT_LOGOUT_REDIRECT_URL = "home"

SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APPS": [
            {
                "client_id": GOOGLE_CLIENT_ID,
                "secret": GOOGLE_CLIENT_SECRET,
                "key": "",
            }
        ],
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online", "include_granted_scopes": "true"},
        "EMAIL_AUTHENTICATION": True,
    }
}

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "accounts",
    "tasks",
    "notifications",
    "inbox",
    "meli",
    "catalog",
    "purchasing",
    "inventory",
    "support",
    "mercadopago",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "accounts.middleware.OrganizationRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "vimple.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context_processors.nav",
                "accounts.context_processors.flash",
            ],
            "builtins": ["vimple.regions"],
        },
    },
]

WSGI_APPLICATION = "vimple.wsgi.application"


def database_from_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured("DATABASE_URL must start with postgresql://")
    name = unquote(parsed.path.lstrip("/"))
    if not name:
        raise ImproperlyConfigured("DATABASE_URL is missing the database name")
    options = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
    options.setdefault("sslmode", "require")
    # Reuse connections across requests and threads; a new connection to the remote server costs a TLS handshake.
    options["pool"] = {"min_size": 1, "max_size": 8, "timeout": 10}
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": name,
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "",
        "PORT": str(parsed.port or ""),
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": True,
        "DISABLE_SERVER_SIDE_CURSORS": True,
        "OPTIONS": options,
    }


_COMMAND = sys.argv[1] if len(sys.argv) > 1 else ""
_DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

if _DATABASE_URL:
    DATABASES = {"default": database_from_url(_DATABASE_URL)}
elif _COMMAND in {"test", "collectstatic"}:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:" if _COMMAND == "test" else BASE_DIR / "db.sqlite3",
        }
    }
else:
    raise ImproperlyConfigured(
        "Set DATABASE_URL in .env to the Postgres connection string."
    )

# Upstash connection string. Empty means post-sale sync runs inside the request.
REDIS_URL = "" if _COMMAND == "test" else os.environ.get("REDIS_URL", "").strip()


def redis_prefix(raw):
    """The start of every Redis key. Local and Render share Upstash, so each needs its own."""
    prefix = (raw or "vimple").strip()
    if not re.fullmatch(r"[a-z0-9-]{1,32}", prefix):
        raise ImproperlyConfigured(
            "REDIS_PREFIX must be 1-32 lowercase letters, digits or dashes."
        )
    return prefix


# Render uses vimple. A laptop sharing the same Upstash uses vimple-dev.
REDIS_PREFIX = redis_prefix(os.environ.get("REDIS_PREFIX"))

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True

# Logs go to stdout, where Render (and its log streams) pick them up. Our apps log at
# LOG_LEVEL (default INFO); Django and libraries only warnings. Tests stay at WARNING.
LOG_LEVEL = "WARNING" if _COMMAND == "test" else os.environ.get("LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "%(levelname)s %(name)s [%(threadName)s] %(message)s"},
    },
    "handlers": {
        "stdout": {"class": "logging.StreamHandler", "stream": "ext://sys.stdout", "formatter": "plain"},
    },
    "root": {"handlers": ["stdout"], "level": "WARNING"},
    "loggers": {
        "django": {"level": "WARNING"},
        **{
            name: {"level": LOG_LEVEL}
            for name in (
                "accounts", "catalog", "inbox", "inventory", "meli", "notifications",
                "purchasing", "support", "tasks", "vimple",
            )
        },
    },
}
