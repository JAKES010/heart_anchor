"""
Django settings for HeartAnchor.

Configuration is environment-driven: every deployable value is read from the
process environment, with a `.env` file loaded for local development. Nothing
security-sensitive is hardcoded, and the defaults are the *safe* ones - the
development conveniences have to be opted into explicitly.
"""

from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Paths and environment loading
# ---------------------------------------------------------------------------

# src/heart_anchor/settings.py -> src/heart_anchor -> src -> repository root
BASE_DIR = Path(__file__).resolve().parents[2]

# Load .env before any environment lookups below. Real environment variables
# always win: load_dotenv() does not overwrite what is already set.
load_dotenv(BASE_DIR / ".env")


def env(name: str, default: str | None = None, *, required: bool = False) -> str | None:
    """Read a string from the environment, treating blank as unset."""
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        if required:
            raise ImproperlyConfigured(
                f"Required environment variable {name!r} is missing or empty. "
                f"See .env.example for the full list."
            )
        return default
    return value


def env_bool(name: str, default: bool = False) -> bool:
    raw = env(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int = 0) -> int:
    raw = env(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name!r} must be an integer, got {raw!r}.") from exc


def env_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = env(name)
    if raw is None:
        return list(default or [])
    return [item.strip() for item in raw.split(",") if item.strip()]


def env_decimal(name: str, default: str) -> Decimal:
    raw = env(name, default=default)
    try:
        return Decimal(raw)
    except (InvalidOperation, TypeError) as exc:
        raise ImproperlyConfigured(f"{name!r} must be a decimal number, got {raw!r}.") from exc


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------

# Secure by default: production behaviour unless DEBUG is explicitly enabled.
DEBUG = env_bool("DJANGO_DEBUG", default=False)

SECRET_KEY = env("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set when DEBUG is off. Generate one with:\n"
            "  python -c \"from django.core.management.utils import "
            'get_random_secret_key as k; print(k())"'
        )
    # Development-only fallback so a fresh clone runs before .env exists.
    SECRET_KEY = "django-insecure-development-only-do-not-deploy"

if not DEBUG and SECRET_KEY.startswith("django-insecure-"):
    raise ImproperlyConfigured(
        "Refusing to start with an insecure DJANGO_SECRET_KEY while DEBUG is off."
    )

ALLOWED_HOSTS = env_list(
    "DJANGO_ALLOWED_HOSTS",
    default=["localhost", "127.0.0.1", "[::1]", "testserver"] if DEBUG else [],
)
if not DEBUG and not ALLOWED_HOSTS:
    raise ImproperlyConfigured("DJANGO_ALLOWED_HOSTS must be set when DEBUG is off.")

CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

ROOT_URLCONF = "heart_anchor.urls"
WSGI_APPLICATION = "heart_anchor.wsgi.application"
ASGI_APPLICATION = "heart_anchor.asgi.application"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Discover from src/, or the bare `manage.py test` finds no tests at all.
TEST_RUNNER = "heart_anchor.test_runner.HeartAnchorTestRunner"

# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",  # intcomma/naturaltime in the templates
    # Local apps
    "accounts",
    "aid",
    "notifications",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",  # must stay first
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]

# Not "admin:login": the role mixins call redirect_to_login(), and an anonymous
# donor sent to the admin login lands on /admin/ afterwards, where a non-staff
# user is refused. Point at the real login instead.
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "home"

# Argon2id first; PBKDF2 retained so existing hashes stay verifiable.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Password-reset and signed-token links expire in one hour.
PASSWORD_RESET_TIMEOUT = 3600

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

if env("DJANGO_DB_ENGINE", default="") == "postgresql":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("DJANGO_DB_NAME", required=True),
            "USER": env("DJANGO_DB_USER", required=True),
            "PASSWORD": env("DJANGO_DB_PASSWORD", required=True),
            "HOST": env("DJANGO_DB_HOST", default="127.0.0.1"),
            "PORT": env("DJANGO_DB_PORT", default="5432"),
            "CONN_MAX_AGE": env_int("DJANGO_DB_CONN_MAX_AGE", 60),
            "OPTIONS": {"sslmode": env("DJANGO_DB_SSLMODE", default="require")},
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# ---------------------------------------------------------------------------
# Templates / i18n
# ---------------------------------------------------------------------------

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("DJANGO_TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# Static and media files
# ---------------------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Always registered, not conditional on the directory existing: a missing
# static/ should be a 404 for one file, not a silently unconfigured finder.
STATICFILES_DIRS = [BASE_DIR / "static"]

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# ---------------------------------------------------------------------------
# Session hardening
# ---------------------------------------------------------------------------

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_NAME = "ha_sessionid"
# JavaScript can never read the session identifier.
SESSION_COOKIE_HTTPONLY = True
# Never sent over plain HTTP.
SESSION_COOKIE_SECURE = env_bool("DJANGO_SESSION_COOKIE_SECURE", default=not DEBUG)
# Not attached to cross-site requests, which blunts CSRF and session-fixation
# attacks. Note: "Strict" also suppresses the session cookie on inbound links
# from other sites, so a logged-in user following an external link looks
# anonymous on that first request. Use "Lax" if you add OAuth/SSO redirects.
SESSION_COOKIE_SAMESITE = "Strict"
SESSION_COOKIE_AGE = env_int("DJANGO_SESSION_COOKIE_AGE", 60 * 60 * 8)  # 8 hours
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
# Sliding expiry: each request re-issues the cookie, so active users are not
# logged out mid-session while idle sessions still lapse.
SESSION_SAVE_EVERY_REQUEST = True

# ---------------------------------------------------------------------------
# CSRF hardening
# ---------------------------------------------------------------------------

CSRF_COOKIE_NAME = "ha_csrftoken"
# Safe to keep True for server-rendered forms: `{% csrf_token %}` renders the
# token into the DOM, so no JavaScript needs to read the cookie. Set to False
# only if a JS framework (React/Vue/Axios) reads `document.cookie` directly.
CSRF_COOKIE_HTTPONLY = env_bool("DJANGO_CSRF_COOKIE_HTTPONLY", default=True)
CSRF_COOKIE_SECURE = env_bool("DJANGO_CSRF_COOKIE_SECURE", default=not DEBUG)
CSRF_COOKIE_SAMESITE = "Strict"
CSRF_USE_SESSIONS = False  # set True to keep tokens server-side only
CSRF_FAILURE_VIEW = "django.views.csrf.csrf_failure"

# ---------------------------------------------------------------------------
# Transport and browser hardening
# ---------------------------------------------------------------------------

SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", default=not DEBUG)
SECURE_HSTS_SECONDS = env_int(
    "DJANGO_SECURE_HSTS_SECONDS", default=0 if DEBUG else 60 * 60 * 24 * 365
)
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG
# Only enable behind a proxy that sets X-Forwarded-Proto itself - otherwise a
# client can spoof the header and defeat SECURE_SSL_REDIRECT.
SECURE_PROXY_SSL_HEADER = (
    ("HTTP_X_FORWARDED_PROTO", "https")
    if env_bool("DJANGO_USE_PROXY_SSL_HEADER", default=False)
    else None
)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# Bound request sizes to limit memory-exhaustion uploads.
DATA_UPLOAD_MAX_MEMORY_SIZE = env_int("DJANGO_DATA_UPLOAD_MAX_MEMORY_SIZE", 2_621_440)  # 2.5 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = env_int("DJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE", 2_621_440)

# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

EMAIL_BACKEND = env(
    "DJANGO_EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend"
)
DEFAULT_FROM_EMAIL = env("DJANGO_DEFAULT_FROM_EMAIL", default="noreply@localhost")
ADMINS = [(addr, addr) for addr in env_list("DJANGO_ADMINS")]

# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------

PAYMENT_PROVIDER = env("PAYMENT_PROVIDER", default="stripe")
# Signs inbound webhooks. Verified by aid.payments.StripeCheckout.construct_event,
# and checked before use: an unset secret means "refuse to process", never
# "skip verification". Left unset by default so the project still boots.
PAYMENT_WEBHOOK_SECRET = env("PAYMENT_WEBHOOK_SECRET")

# Read by aid.payments.StripeCheckout. The secret key is a bearer credential
# for the whole Stripe account: it is read from the environment only, is never
# logged, and must never be committed. Left unset so the project boots and the
# test suite runs without payment credentials; opening a session fails loudly
# at call time instead.
STRIPE_SECRET_KEY = env("STRIPE_SECRET_KEY")
# Publishable, so it is safe in a template - but this flow is a hosted
# redirect and does not need it. Kept for when an embedded element is added.
STRIPE_PUBLISHABLE_KEY = env("STRIPE_PUBLISHABLE_KEY")
# Seconds before a Stripe API call is abandoned, so a hung request cannot pin
# a worker for the SDK's default per-call timeout.
STRIPE_TIMEOUT_SECONDS = env_int("STRIPE_TIMEOUT_SECONDS", 15)

# Amount bounds enforced by DonationIntentForm. The ceiling is not a business
# rule so much as a guard against a fat-fingered 10000000 becoming a real
# authorization request against someone's card.
DONATION_MIN_AMOUNT = env_decimal("DONATION_MIN_AMOUNT", default="0.50")
DONATION_MAX_AMOUNT = env_decimal("DONATION_MAX_AMOUNT", default="50000.00")
# An allowlist, not free text: currency decides how a stored amount is read,
# and a client must not be able to invent an ISO code.
SUPPORTED_CURRENCIES = env_list("SUPPORTED_CURRENCIES", default=["USD", "EUR", "GBP"])

# Cap on simultaneously-open requests per recipient. Every CRITICAL request
# fans out SMS to every volunteer in range, so an unbounded account is an
# amplification vector. A real deployment wants a rate limit at the edge too.
MAX_OPEN_REQUESTS = env_int("MAX_OPEN_REQUESTS", 10)

# ---------------------------------------------------------------------------
# Notifications (Twilio)
# ---------------------------------------------------------------------------
# Read by notifications.services.TwilioNotifier. Left unset by default so the
# project boots without messaging credentials; sending fails loudly at call
# time rather than silently doing nothing.
#
# The auth token is a bearer credential for the whole Twilio account. It is
# read from the environment only, is never logged, and must never be committed.

TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN")
TWILIO_NUMBER = env("TWILIO_NUMBER")
# WhatsApp senders are provisioned separately from SMS senders; fall back to
# the SMS number when they happen to be the same.
TWILIO_WHATSAPP_NUMBER = env("TWILIO_WHATSAPP_NUMBER", default=TWILIO_NUMBER)

# Seconds before a Twilio API call is abandoned. Keeps a hung request from
# pinning a Celery worker for the SDK's default half-minute per message.
TWILIO_TIMEOUT_SECONDS = env_int("TWILIO_TIMEOUT_SECONDS", 15)

# How far from a request a volunteer still counts as "nearby".
ALERT_RADIUS_KM = env_int("ALERT_RADIUS_KM", 25)
# Urgencies that trigger an immediate dispatch. Anything lower stays in-app.
ALERT_ON_URGENCIES = env_list("ALERT_ON_URGENCIES", default=["HIGH", "CRITICAL"])

# ---------------------------------------------------------------------------
# Celery
# ---------------------------------------------------------------------------
# Broker URLs routinely embed a password, so they come from the environment.
# Redis has no auth by default - bind it to a private interface and set
# `requirepass`, or use a managed broker.

CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="")
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
# Refuse anything that is not plain JSON. The pickle serializer can execute
# arbitrary code from a compromised broker.
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True

# Redeliver a task if a worker dies mid-send instead of losing it. Sends are
# safe to repeat because NotificationDelivery guards against double-sending.
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1

# Run tasks inline instead of queueing them. Convenient in development and in
# tests; must be False in production or alerts are sent inside the request.
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", default=DEBUG)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{asctime} {levelname} {name} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "verbose"},
    },
    "loggers": {
        # Authentication and request-rejection events are security-relevant:
        # keep them visible rather than buried under DEBUG noise.
        "django.security": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
        # Delivery outcomes are an audit trail: keep them readable at INFO.
        "notifications": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
    "root": {"handlers": ["console"], "level": "INFO" if not DEBUG else "DEBUG"},
}
