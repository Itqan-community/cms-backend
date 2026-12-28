"""
Itqan CMS - Production Settings
"""

from decouple import config
from django.conf import settings

from .base import *  # noqa: F401, F403

# ============================================================
# General
# ============================================================

DEBUG = False

ALLOWED_HOSTS = [
    "api.fanar.itqan.dev",  # Production API domain (Fanar)
    "staging.api.fanar.itqan.dev",  # Staging environment (Fanar)
    "api.cms.itqan.dev",  # Production API domain (legacy, kept during migration)
    "staging.api.cms.itqan.dev",  # Staging environment
    "localhost",  # For local Docker development
]

# ============================================================
# Security
# ============================================================

SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 31536000  # 1 year
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_BROWSER_XSS_FILTER = True
X_FRAME_OPTIONS = "DENY"

# ============================================================
# CORS
# ============================================================

CORS_ALLOWED_ORIGINS = [
    "https://fanar.itqan.dev",
    "https://cms.itqan.dev",  # legacy, kept during migration
    "https://docs.cms.itqan.dev",  # Docs site "Try it" API calls
    "https://saudi-recitation-center.netlify.app",
    # Local frontend development
    "http://localhost:4200",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

# ============================================================
# Database
# ============================================================

settings.DATABASES["default"].update(
    {
        "ENGINE": "django.db.backends.postgresql",
        "CONN_MAX_AGE": 0,
        "DISABLE_SERVER_SIDE_CURSORS": True,
        "OPTIONS": {
            "sslmode": "require",
            "connect_timeout": 10,
        },
    }
)

settings.DATABASES["audit"].update(
    {
        "ENGINE": "django.db.backends.postgresql",
        "CONN_MAX_AGE": 0,
        "DISABLE_SERVER_SIDE_CURSORS": True,
        "OPTIONS": {
            "sslmode": "require",
            "connect_timeout": 10,
        },
    }
)

# ============================================================
# Cache
# ============================================================

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": config("REDIS_URL", default="redis://localhost:6379/1"),
    }
}

# ============================================================
# Celery (uses RabbitMQ broker + Redis result backend)
# ============================================================

CELERY_TASK_ALWAYS_EAGER = False


# ============================================================
# CSRF
# ============================================================

CSRF_TRUSTED_ORIGINS = [
    "https://api.fanar.itqan.dev",
    "https://fanar.itqan.dev",
    "https://api.cms.itqan.dev",
    "https://cms.itqan.dev",  # legacy, kept during migration
    "https://docs.cms.itqan.dev",  # Docs site "Try it" API calls
    "https://saudi-recitation-center.netlify.app",
    "http://localhost:4200",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https"
SESSION_COOKIE_DOMAIN = ".itqan.dev"
CSRF_COOKIE_DOMAIN = ".itqan.dev"

# Passkeys belong to cms.itqan.dev (WEBAUTHN_RP_ID); this lets them work on the Fanar host too.
WEBAUTHN_RELATED_ORIGINS = ["https://fanar.itqan.dev"]

# ============================================================
# Logging
# ============================================================

settings.LOGGING["handlers"]["console"]["level"] = "INFO"
settings.LOGGING["root"]["level"] = "INFO"
