from datetime import date
from pathlib import Path
import sys
from typing import Any

from decouple import Csv, config

from apps.core.permissions import PermissionChoice
from apps.mcp.constants import MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.oauth import oauth_issuer_settings, token_expires_in
from config.helpers.env import renamed_bool
from config.helpers.sentry import enable_sentry

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent
APPS_DIR = BASE_DIR / "apps"

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config("SECRET_KEY", default="django-insecure-dev-key-change-in-production")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config("DEBUG", default=True, cast=bool)

ALLOWED_HOSTS: list[str] = []

# Feature flags
ENABLE_OAUTH2 = config("ENABLE_OAUTH2", cast=bool, default=False)
ENABLE_API_KEY_AUTH = config("ENABLE_API_KEY_AUTH", cast=bool, default=True)
# Opens the public API to every caller without an API key. For local development; keep it off on servers.
ENABLE_ANONYMOUS_TRAFFIC = config("ENABLE_ANONYMOUS_TRAFFIC", cast=bool, default=False)
# Last day (UTC, included) on which the known applications in apps.core.ninja_utils.api_key_grace may call
# the public API without an API key.
API_KEY_GRACE_LAST_DAY = config("API_KEY_GRACE_LAST_DAY", cast=date.fromisoformat, default="2027-02-28")
ENFORCE_ASSET_ACCESS_ON_PUBLIC_API = config("ENFORCE_ASSET_ACCESS_ON_PUBLIC_API", cast=bool, default=True)

# Application definition
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",  # Required for allauth
    "django.contrib.humanize",
]

THIRD_PARTY_APPS = [
    "modeltranslation",  # Must be before Django apps that use translations
    "rest_framework",
    "corsheaders",
    "django_filters",
    "allauth",
    "allauth.account",
    "allauth.headless",
    "allauth.mfa",
    "allauth.usersessions",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "allauth.socialaccount.providers.github",
    "storages",
    "oauth2_provider",
    "django_celery_beat",
    "django_countries",
    "django_extended_makemessages",
    *(["django_watchfiles"] if DEBUG else []),
    "plain_permissions",
    "ninja_keys",
    "simple_history",
]

COUNTRIES_OVERRIDE = {"IL": None}

LOCAL_APPS = [
    "apps.core",
    "apps.content",
    "apps.users",
    "apps.publishers",
    "apps.quran",
    "apps.package_manager",
    "apps.dependabot",
    "apps.mcp",
]


MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Early, so the client identity is on the Sentry scope and the log context before
    # any downstream middleware or view can fail.
    "apps.core.middlewares.client_version.ClientVersionMiddleware",
    "ninja.compatibility.files.fix_request_files_middleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    # Outside AppTagging, so the ETag covers the app-tagged body.
    "apps.core.middlewares.public_list_cache.PublicListCacheMiddleware",
    "apps.usage_tracking.middlewares.app_tagging.AppTaggingMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "apps.publishers.middlewares.publisher_middleware.PublisherMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "simple_history.middleware.HistoryRequestMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "oauth2_provider.middleware.OAuth2TokenMiddleware",
]

CORS_ALLOW_ALL_ORIGINS = True

ROOT_URLCONF = "config.urls"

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

WSGI_APPLICATION = "config.wsgi.application"

# Database
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": config("DB_NAME", default="itqan_cms"),
        "USER": config("DB_USER", default="itqan_user"),
        "PASSWORD": config("DB_PASSWORD", default="itqan_password"),
        "HOST": config("DB_HOST", default="localhost"),
        "PORT": config("DB_PORT", default="5432"),
        "OPTIONS": {
            "connect_timeout": 60,
        },
    },
    # Note: "audit" is backed up independently from "default".
    # Retention is handled in #434.
    "audit": {
        "ENGINE": config("AUDIT_DB_ENGINE", default="django.db.backends.postgresql"),
        "NAME": config("AUDIT_DB_NAME", default="itqan_audit"),
        "USER": config("AUDIT_DB_USER", default=config("DB_USER", default="postgres")),
        "PASSWORD": config("AUDIT_DB_PASSWORD", default=config("DB_PASSWORD", default="postgres")),
        "HOST": config("AUDIT_DB_HOST", default="localhost"),
        "PORT": config("AUDIT_DB_PORT", default="5432"),
        "OPTIONS": {
            "connect_timeout": 60,
        },
    },
}

DATABASE_ROUTERS = ["apps.core.db_routers.AuditRouter"]

MIGRATION_MODULES = {
    "simple_history": "apps.core.audit_migrations",
}


# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Internationalization
LANGUAGE_CODE = "en"
TIME_ZONE = "Asia/Riyadh"
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ("en", "English"),
    ("ar", "Arabic"),
]
MODELTRANSLATION_DEFAULT_LANGUAGE = "en"
MODELTRANSLATION_FALLBACK_LANGUAGES = ("en", "ar")

LOCALE_PATHS = [BASE_DIR / "locale"]

# Static files (CSS, JavaScript, Images)
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Media files
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Max size of a single in-memory upload; larger files go to TemporaryUploadedFile
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB

# Total request size limit (body) before Django complains
DATA_UPLOAD_MAX_MEMORY_SIZE = 500 * 1024 * 1024  # 500 MB
# Cloudflare R2 credentials and settings
CLOUDFLARE_R2_BUCKET = config("CLOUDFLARE_R2_BUCKET", default="")
CLOUDFLARE_R2_ENDPOINT = config("CLOUDFLARE_R2_ENDPOINT", default="")
CLOUDFLARE_R2_ACCESS_KEY_ID = config("CLOUDFLARE_R2_ACCESS_KEY_ID", default="")
CLOUDFLARE_R2_SECRET_ACCESS_KEY = config("CLOUDFLARE_R2_SECRET_ACCESS_KEY", default="")
CLOUDFLARE_R2_PUBLIC_BASE_URL = config("CLOUDFLARE_R2_PUBLIC_BASE_URL", default="")
# Purging the storage edge cache after a served file is rewritten in place (B40: the
# recitations JSON export). Zone of CLOUDFLARE_R2_PUBLIC_BASE_URL; token needs Cache Purge.
# Both empty: no purge (the edge keeps the old file until its cache TTL ends).
CLOUDFLARE_ZONE_ID = config("CLOUDFLARE_ZONE_ID", default="")
CLOUDFLARE_CACHE_PURGE_TOKEN = config("CLOUDFLARE_CACHE_PURGE_TOKEN", default="")

# Read-only ayah-slicing sizing inputs for the estimate_ayah_slicing_size management
# command (issue #412 storage-sizing criterion). All optional: a value of 0 disables
# the corresponding section of the report instead of inventing numbers.
# Cost rates (R2_STORAGE_COST_PER_GB_MONTH / R2_EGRESS_COST_PER_GB) are per decimal
# GB: 1 GB = 1,000,000,000 bytes, matching the estimator's cost calculations.
AYAH_SLICING_ESTIMATED_OUTPUT_BITRATE = config("AYAH_SLICING_ESTIMATED_OUTPUT_BITRATE", cast=int, default=0)
AYAH_SLICING_WARN_OBJECT_COUNT = config("AYAH_SLICING_WARN_OBJECT_COUNT", cast=int, default=0)
AYAH_SLICING_WARN_ESTIMATED_BYTES = config("AYAH_SLICING_WARN_ESTIMATED_BYTES", cast=int, default=0)
R2_STORAGE_COST_PER_GB_MONTH = config("R2_STORAGE_COST_PER_GB_MONTH", cast=float, default=0)
R2_EGRESS_COST_PER_GB = config("R2_EGRESS_COST_PER_GB", cast=float, default=0)

# Use R2 if configured, otherwise fall back to local storage
if CLOUDFLARE_R2_ENDPOINT:
    CLOUDFLARE_R2_CONFIG_OPTIONS = {
        "bucket_name": CLOUDFLARE_R2_BUCKET,
        "endpoint_url": CLOUDFLARE_R2_ENDPOINT,
        "access_key": CLOUDFLARE_R2_ACCESS_KEY_ID,
        "secret_key": CLOUDFLARE_R2_SECRET_ACCESS_KEY,
        "region_name": "auto",
        "signature_version": "s3v4",
    }
    STORAGES = {
        "default": {
            "BACKEND": "config.helpers.cloudflare.storages.MediaFileStorage",
            "OPTIONS": CLOUDFLARE_R2_CONFIG_OPTIONS,
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
            # "OPTIONS": CLOUDFLARE_R2_CONFIG_OPTIONS,
        },
    }
else:
    # Local storage for development without R2 credentials
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }

# Default primary key field type
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
        "rest_framework.authentication.TokenAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "100/hour",
        "user": "1000/hour",
    },
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_VERSIONING_CLASS": "rest_framework.versioning.URLPathVersioning",
    "DEFAULT_VERSION": "v1",
    "ALLOWED_VERSIONS": ["v1"],
    "VERSION_PARAM": "version",
}

# CORS Settings
CORS_ALLOWED_ORIGINS = [
    "http://localhost:4200",
    "http://127.0.0.1:4200",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

CORS_ALLOW_CREDENTIALS = True

CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "baggage",
    "content-type",
    "dnt",
    "origin",
    "sentry-trace",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "x-tenant",
    "x-session-token",
    "x-email-verification-key",
    "x-password-reset-key",
    "x-api-key",
    # Optional, self-reported by public API consumers; see apps.core.middlewares.client_version.
    "x-client-name",
    "x-client-version",
]

# Browser clients cannot read a non-simple response header unless it is exposed, and the
# advisory about a malformed X-Client-* header is useless if the developer cannot see it.
# Deprecation, Sunset and Link carry the deprecation policy (docs-website api-design guide).
# X-Itqan-* are the deprecated names of the X-Fanar-* headers, still sent for existing clients.
CORS_EXPOSE_HEADERS = [
    "X-Fanar-Warning",
    "X-Itqan-Warning",
    "X-Fanar-App",
    "X-Itqan-App",
    "ETag",
    "Deprecation",
    "Sunset",
    "Link",
]

# Custom user model
AUTH_USER_MODEL = "users.User"

AUTHENTICATION_BACKENDS = [
    "allauth.account.auth_backends.AuthenticationBackend",
    "django.contrib.auth.backends.ModelBackend",
    "apps.core.auth_backends.FanarOAuth2Backend",
]


# Celery Configuration
CELERY_BROKER_URL = config("CELERY_BROKER_URL", default="amqp://guest:guest@localhost:5672//")
CELERY_RESULT_BACKEND = config("CELERY_RESULT_BACKEND", default="redis://localhost:6379/0")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ALWAYS_EAGER = config("CELERY_TASK_ALWAYS_EAGER", default=False, cast=bool)
CELERY_TASK_TIME_LIMIT = 5 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 60
CELERY_WORKER_SEND_TASK_EVENTS = True
CELERY_TASK_SEND_SENT_EVENT = True
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
# One waiting message per worker process. With the default (4) the worker held 8 messages it was not running
# behind two long tasks (ayah slicing); RabbitMQ's acknowledgement timeout (30 min by default) then closed the
# channel, which Celery treats as unrecoverable: the worker stayed up but stopped consuming (Sentry BACKEND-3Z).
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# Queues by importance, each with its own worker service, so a busy lower one never takes the
# slots of a higher one:
# - default ("celery", celery-worker): emails, notifications, usage events and every beat task.
#   Short jobs that people or cron monitors wait on.
# - media (celery-media-worker): waveform peaks and ayah slicing. ffmpeg over whole surahs,
#   minutes each and queued by the hundred after a khatmah upload; they used to fill the
#   default worker until its beat tasks missed their check-ins (Sentry 169601078).
# - transcode (celery-transcode-worker): lower-bitrate copies, the lowest priority; they are
#   drafts, served only after the next publish.
RECITATION_MEDIA_QUEUE = "media"
RECITATION_TRANSCODE_QUEUE = "transcode"
CELERY_TASK_ROUTES = {
    "apps.content.tasks.compute_track_waveform_peaks_task": {"queue": RECITATION_MEDIA_QUEUE},
    "apps.content.tasks.slice_recitation_track_task": {"queue": RECITATION_MEDIA_QUEUE},
    "apps.content.tasks.generate_track_qualities_task": {"queue": RECITATION_TRANSCODE_QUEUE},
}

PENDING_ACCESS_REQUEST_NOTIFICATION_HOUR = config("PENDING_ACCESS_REQUEST_NOTIFICATION_HOUR", default=9, cast=int)

# Site ID (required for allauth)
SITE_ID = 1

DJANGO_ADMIN_FORCE_ALLAUTH = config("DJANGO_ADMIN_FORCE_ALLAUTH", default=False, cast=bool)

ACCOUNT_EMAIL_CONFIRMATION_HMAC = False
ACCOUNT_EMAIL_CONFIRMATION_EXPIRE_DAYS = 1

ACCOUNT_ALLOW_REGISTRATION = config("DJANGO_ACCOUNT_ALLOW_REGISTRATION", True, cast=bool)
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_ADAPTER = "apps.users.adapters.AccountAdapter"
ACCOUNT_FORMS = {"signup": "apps.users.forms.UserSignupForm"}
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED = True
ACCOUNT_USER_MODEL_EMAIL_FIELD = "email"
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = False
ACCOUNT_LOGOUT_ON_GET = False
ACCOUNT_SESSION_REMEMBER = True
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_LOGIN_BY_CODE_ENABLED = True
ACCOUNT_PASSWORD_RESET_BY_CODE_ENABLED = True

SOCIALACCOUNT_EMAIL_VERIFICATION = "mandatory"
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_QUERY_EMAIL = True
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_ADAPTER = "apps.users.adapters.SocialAccountAdapter"
SOCIALACCOUNT_FORMS = {"signup": "apps.users.forms.UserSocialSignupForm"}
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True

# HEADLESS_ONLY = True
FRONTEND_BASE_URL = config("FRONTEND_BASE_URL", default="http://localhost:4200")
HEADLESS_FRONTEND_URLS = {
    "account_confirm_email": FRONTEND_BASE_URL + "/accounts/confirm-email/{key}/",
    "account_reset_password": FRONTEND_BASE_URL + "/account/password/reset",
    "account_reset_password_from_key": FRONTEND_BASE_URL + "/account/password/reset/key/{key}",
    "account_signup": FRONTEND_BASE_URL + "/account/signup",
    "socialaccount_login_error": FRONTEND_BASE_URL + "/account/provider/callback",
}
HEADLESS_CLIENTS = ["app", "browser"]
HEADLESS_SERVE_SPECIFICATION = True
HEADLESS_SPECIFICATION_TEMPLATE_NAME = None  # disable html docs
HEADLESS_TOKEN_STRATEGY = "allauth.headless.tokens.strategies.sessions.SessionTokenStrategy"


def read_file(file_name: str) -> str:
    private_key = config(file_name, default="").replace("\\n", "\n")
    if private_key == "":
        return ""
    if len(private_key) < 250 and Path(private_key).exists():
        with open(config(file_name)) as key_file:
            private_key = key_file.read()
    return private_key


HEADLESS_JWT_PRIVATE_KEY = read_file("ALLAUTH_JWT_PRIVATE_KEY")
# Create Private key from here https://docs.allauth.org/en/latest/headless/token-strategies/jwt-tokens.html

MFA_SUPPORTED_TYPES = ["totp", "recovery_codes", "webauthn"]
MFA_PASSKEY_LOGIN_ENABLED = True
MFA_PASSKEY_SIGNUP_ENABLED = True
MFA_WEBAUTHN_ALLOW_INSECURE_ORIGIN = DEBUG
MFA_ADAPTER = "apps.users.adapters.MFAAdapter"
MFA_RECOVERY_CODES_SHOW_ONCE = True
# Name of the entry an authenticator app adds when it scans the 2FA QR code, and of
# the site in the browser's passkey prompt. Unset, allauth falls back to the Site name.
MFA_TOTP_ISSUER = "Fanar"

# WebAuthn Configuration
WEBAUTHN_RP_ID = config("WEBAUTHN_RP_ID", default="localhost")
# Web origins outside the RP ID's domain that may use its passkeys (see apps/users/webauthn.py). Keep in step
# with the frontend's public/.well-known/webauthn, which browsers read from https://<WEBAUTHN_RP_ID>.
WEBAUTHN_RELATED_ORIGINS: list[str] = []

SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APP": {
            "client_id": config("GOOGLE_CLIENT_ID", default=""),
            "secret": config("GOOGLE_CLIENT_SECRET", default=""),
            "verified_email": True,
        },
        "EMAIL_AUTHENTICATION": True,
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
        "OAUTH_PKCE_ENABLED": True,
    },
    "github": {
        "APP": {
            "client_id": config("GITHUB_CLIENT_ID", default=""),
            "secret": config("GITHUB_CLIENT_SECRET", default=""),
            "verified_email": True,
        },
        "EMAIL_AUTHENTICATION": True,
        "SCOPE": ["user:email"],
    },
}

# ========================
# Fanar admin MCP server (C8)
# ========================
MCP_ENABLED = config("MCP_ENABLED", cast=bool, default=False)
# RFC 8707 resource identifier of the MCP endpoint, exactly as clients send it (no trailing slash).
# When set it also pins the OAuth issuer (see oauth_issuer_settings); it is required while MCP_ENABLED is on
# (system check mcp.E001). Unset, the localhost default only serves local MCP development.
_MCP_RESOURCE_URI_ENV = config("MCP_RESOURCE_URI", default=None)
MCP_RESOURCE_URI_CONFIGURED = bool(_MCP_RESOURCE_URI_ENV)
MCP_RESOURCE_URI = _MCP_RESOURCE_URI_ENV or "http://localhost:8000/mcp"
# Browser origins allowed to call /mcp/. Claude's servers send no Origin header, so empty is the default.
MCP_ALLOWED_ORIGINS = config("MCP_ALLOWED_ORIGINS", cast=Csv(), default="")
MCP_CONSENT_URL = config("MCP_CONSENT_URL", default=f"{FRONTEND_BASE_URL}/oauth/authorize")
# Hosts whose Client ID Metadata Document URLs may register as OAuth clients (ALLOWED_HOSTS syntax).
# claude.ai serves the documents for both claude.ai and Claude Code.
CIMD_ALLOWED_HOSTS = config("CIMD_ALLOWED_HOSTS", cast=Csv(), default="claude.ai")
# The exact Client ID Metadata Document URLs that may register (comma-separated); checked as well as the host.
# claude.ai's covers claude.ai, Claude Desktop and mobile; Claude Code has its own.
CIMD_ALLOWED_CLIENT_IDS = config(
    "CIMD_ALLOWED_CLIENT_IDS",
    cast=Csv(),
    default="https://claude.ai/oauth/mcp-oauth-client-metadata,https://claude.ai/oauth/claude-code-client-metadata",
)

# Django Oauth2 Toolkit: OAuth2 Provider Configuration
# Swappable model names (DOT's defaults); migrations name them when they write FKs to these models.
OAUTH2_PROVIDER_APPLICATION_MODEL = "oauth2_provider.Application"
OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL = "oauth2_provider.AccessToken"
OAUTH2_PROVIDER_GRANT_MODEL = "oauth2_provider.Grant"
OAUTH2_PROVIDER: dict[str, Any] = {
    # oauthlib calls this per token: 1 h for MCP tokens (resource = MCP_RESOURCE_URI), 24 h otherwise.
    "ACCESS_TOKEN_EXPIRE_SECONDS": token_expires_in,
    # DOT's validator, plus binding consent's code and each MCP token to their McpConnection.
    "OAUTH2_VALIDATOR_CLASS": "apps.mcp.oauth_validator.McpOAuth2Validator",
    "OIDC_ENABLED": True,
    "SCOPES": {
        "read": "Reading scope",
        "write": "Writing scope",
        MCP_SCOPE_READ: "Read your publisher's content through Claude (Fanar MCP)",
        MCP_SCOPE_WRITE: "Change your publisher's content through Claude (Fanar MCP)",
    },
    # Tokens requested without a scope get "read" only, never the MCP scopes.
    "DEFAULT_SCOPES": ["read"],
    # RFC 9700: PKCE with S256 only, and `iss` in the authorization response (RFC 9207).
    "PKCE_REQUIRED": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    "COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS": True,
    # RFC 9700: no implicit grant and no password grant, even for an application registered for them.
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    # Claude Code registers http://localhost/callback and calls back on a random port. RFC 8252 lets
    # loopback redirects use any port; DOT applies that to "localhost" only with this switch.
    "ALLOW_LOCALHOST_LOOPBACK": True,
    # Refresh tokens rotate; replaying a used one revokes its whole family.
    "ROTATE_REFRESH_TOKEN": True,
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    # No open client registration. Claude clients register through their Client ID Metadata
    # Document, from allowlisted hosts and client_id URLs only; other clients are created by staff.
    "DCR_ENABLED": False,
    "CIMD_ENABLED": True,
    "CIMD_REGISTRATION_PERMISSION_CLASSES": (
        "oauth2_provider.cimd.HostAllowlistCIMDPermission",
        "apps.mcp.cimd.ClientIdAllowlistCIMDPermission",
    ),
    "CIMD_ALLOWED_HOSTS": CIMD_ALLOWED_HOSTS,
    "CIMD_METADATA_FETCHER": "apps.mcp.cimd.IssuedGrantsMetadataFetcher",
    # CIMD clients are public: no secret at the token endpoint. Without "none" in the metadata,
    # claude.ai assumes it cannot use CIMD and falls back to dynamic registration, which is off.
    # (Fanar's metadata view leaves "none" out for introspection, which always needs client credentials.)
    "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": ["client_secret_post", "client_secret_basic", "none"],
    # The same for the OIDC discovery document (/o/.well-known/openid-configuration).
    "OIDC_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": ["client_secret_post", "client_secret_basic", "none"],
    # RFC 9728 protected-resource metadata for /mcp.
    "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": MCP_RESOURCE_URI,
    "OAUTH2_PROTECTED_RESOURCE_NAME": "Fanar",
    # OIDC_ISS_ENDPOINT and the protected resource's authorization_servers: pinned to MCP_RESOURCE_URI's API
    # host when it is set, else derived from the request host as before.
    **oauth_issuer_settings(_MCP_RESOURCE_URI_ENV),
}
OAUTH2_PROVIDER["OIDC_RSA_PRIVATE_KEY"] = HEADLESS_JWT_PRIVATE_KEY

# ========================
# Fanar Dependabot updater — GitHub App (#426)
# ========================
# Gated off by default until the fetch/registry path is proven. The private
# key is loaded with read_file() (inline PEM or a path to a PEM file) and is
# never validated or used at import time — misconfiguration surfaces lazily
# as ItqanError when the installation-token service is actually invoked.
# ENABLE_ITQAN_DEPENDABOT is the old name, read when ENABLE_FANAR_DEPENDABOT is unset.
ENABLE_FANAR_DEPENDABOT = renamed_bool("ENABLE_FANAR_DEPENDABOT", "ENABLE_ITQAN_DEPENDABOT")
GITHUB_APP_ID = config("GITHUB_APP_ID", cast=int, default=0)
GITHUB_APP_PRIVATE_KEY = read_file("GITHUB_APP_PRIVATE_KEY")
GITHUB_API_BASE_URL = config("GITHUB_API_BASE_URL", default="https://api.github.com")
GITHUB_HTTP_TIMEOUT_SECONDS = config("GITHUB_HTTP_TIMEOUT_SECONDS", cast=float, default=10)
GITHUB_TOKEN_CACHE_SKEW_SECONDS = config("GITHUB_TOKEN_CACHE_SKEW_SECONDS", cast=int, default=60)
GITHUB_WEBHOOK_SECRET = config("GITHUB_WEBHOOK_SECRET", default="")

# ========================
# Gemini (admin AI helpers: translation + asset slugs)
# ========================
# Free tier only: never link a billing account to this key's project. With no key,
# slugs keep the category template with the slugified name and AI translate returns 503.
GEMINI_API_KEY = config("GEMINI_API_KEY", default="")
GEMINI_FAST_MODEL = config("GEMINI_FAST_MODEL", default="gemini-3.5-flash-lite")
# Free-tier latency varies (4-11s observed); only Translate clicks wait on it, never asset creation.
GEMINI_TIMEOUT_SECONDS = config("GEMINI_TIMEOUT_SECONDS", cast=float, default=20.0)

# Email Configuration
EMAIL_BACKEND = config("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = config("EMAIL_HOST", default="")
EMAIL_PORT = config("EMAIL_PORT", cast=int, default=587)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = config("EMAIL_USE_TLS", cast=bool, default=True)
EMAIL_USE_SSL = config("EMAIL_USE_SSL", cast=bool, default=False)
# Seconds before a stalled SMTP connect/send gives up. Without it a hung mail server holds a
# Celery task until the hard time limit kills it, so its Sentry cron check-in never closes.
EMAIL_TIMEOUT = config("EMAIL_TIMEOUT", cast=int, default=20)
_EMAIL_SENDER_NAME = config("EMAIL_SENDER_NAME", default="Fanar")
_EMAIL_SENDER_EMAIL = config("EMAIL_SENDER_EMAIL", default="noreply@itqan.dev")
DEFAULT_FROM_EMAIL = f"{_EMAIL_SENDER_NAME} <{_EMAIL_SENDER_EMAIL}>" if _EMAIL_SENDER_NAME else _EMAIL_SENDER_EMAIL
# Where the landing page's "contact us to join" form is delivered.
PUBLISHER_INQUIRY_EMAIL = config("PUBLISHER_INQUIRY_EMAIL", default="connect@itqan.dev")

# Cache Configuration
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": config("REDIS_URL", default="redis://localhost:6379/1"),
    }
}

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_CACHE_ALIAS = "default"
SESSION_COOKIE_HTTPONLY = False  # not very secure, if FE moved to browser mode, remove this

SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_BROWSER_XSS_FILTER = True
X_FRAME_OPTIONS = "DENY"

# Logging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    # ``client`` is supplied by ClientContextFilter and is empty unless the caller sent
    # X-Client-Name / X-Client-Version, so ordinary log lines are unchanged.
    "filters": {
        "client_context": {"()": "apps.core.logging_filters.ClientContextFilter"},
    },
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}{client}",
            "style": "{",
        },
        "simple": {"format": "{levelname} {message}{client}", "style": "{"},
    },
    "handlers": {
        "console": {
            "level": "INFO",
            "class": "logging.StreamHandler",
            "formatter": "simple",
            "filters": ["client_context"],
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": config("LOGGING_LEVEL", default="INFO"),
            "propagate": False,
        },
        "apps": {
            "handlers": ["console"],
            "level": config("LOGGING_LEVEL", default="INFO"),
            "propagate": False,
        },
        "botocore": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "boto3": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "s3transfer": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}

USER_PATH_THROTTLE_RATE = config("USER_PATH_THROTTLE_RATE", default="10/sec")

# Public API (developers_api) global per-client throttling rates.
# Authenticated clients (OAuth app / API key / user) get the higher budget;
# anonymous (per-IP) traffic gets a stricter one. Rate format: "<count>/<period>"
# where period is one of s/sec, m/min, h/hour, d/day.
PUBLIC_API_USER_THROTTLE_RATE = config("PUBLIC_API_USER_THROTTLE_RATE", default="10000/min")
PUBLIC_API_ANON_THROTTLE_RATE = config("PUBLIC_API_ANON_THROTTLE_RATE", default="100/min")
# Per-IP budget for the public "contact us to join" form (cms-api publisher-inquiries/).
PUBLISHER_INQUIRY_THROTTLE_RATE = config("PUBLISHER_INQUIRY_THROTTLE_RATE", default="5/hour")
# Issue reports apps send through the public API: per app (API key), and per end user of an app.
PUBLIC_ISSUE_REPORT_APP_THROTTLE_RATE = config("PUBLIC_ISSUE_REPORT_APP_THROTTLE_RATE", default="300/hour")
PUBLIC_ISSUE_REPORT_END_USER_THROTTLE_RATE = config("PUBLIC_ISSUE_REPORT_END_USER_THROTTLE_RATE", default="10/hour")

# Ninja configs
NINJA_PAGINATION_CLASS = "apps.core.ninja_utils.paginations.NinjaPagination"
NINJA_SEARCHING_CLASS = "apps.core.ninja_utils.searching.Searching"
NINJA_ORDERING_CLASS = "apps.core.ninja_utils.ordering.Ordering"

RUNNING_TESTS = False
if (len(sys.argv) >= 2 and sys.argv[0].endswith("manage.py") and sys.argv[1] == "test") or ("pytest" in sys.argv[0]):
    RUNNING_TESTS = True

try:
    import sentry_sdk
except ImportError:
    sentry_sdk = None
SENTRY_ENABLED = config("SENTRY_ENABLED", cast=bool, default=False)

if SENTRY_ENABLED and sentry_sdk:
    try:
        enable_sentry()
    except Exception as e:
        import logging

        logging.getLogger(__name__).warning("Failed to initialize Sentry: %s", e)

# Allow large admin bulk actions - used for bulk updating/deleting mushaf recitations timestamps objects data
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000

# Allow uploading many files in one request - used for bulk uploading mushaf recitations timestamps .json files:
# a whole khatmah is 114 surah files plus its khatmah_manifest.json (Sentry 161471188).
DATA_UPLOAD_MAX_NUMBER_FILES = 115

LOGOUT_REDIRECT_URL = "/accounts/login"

# Always installed: holds the asset download statistics and usage report tables.
LOCAL_APPS.append("apps.usage_tracking")

# Cloudflare API token: the fallback for USAGE_ANALYTICS_API_TOKEN below.
CF_API_TOKEN = config("CF_API_TOKEN", default="")
# Requests for the same file from the same listener within this gap count as one play/download.
ASSET_DOWNLOAD_PLAY_WINDOW_MINUTES = config("ASSET_DOWNLOAD_PLAY_WINDOW_MINUTES", default=5, cast=int)

# Usage reports: Cloudflare Logpush import (every edge request) and R2 read reconciliation.
# All optional; both jobs are off until enabled.
ENABLE_USAGE_LOGPUSH_IMPORT = config("ENABLE_USAGE_LOGPUSH_IMPORT", default=False, cast=bool)
USAGE_LOGS_BUCKET = config("USAGE_LOGS_BUCKET", default="itqan-usage-logs")
USAGE_LOGS_PREFIX = config("USAGE_LOGS_PREFIX", default="http/production/")
USAGE_LOGS_ACCESS_KEY_ID = config("USAGE_LOGS_ACCESS_KEY_ID", default="")
USAGE_LOGS_SECRET_ACCESS_KEY = config("USAGE_LOGS_SECRET_ACCESS_KEY", default="")
USAGE_LOGPUSH_MAX_FILES_PER_RUN = config("USAGE_LOGPUSH_MAX_FILES_PER_RUN", default=500, cast=int)
ENABLE_USAGE_R2_RECONCILIATION = config("ENABLE_USAGE_R2_RECONCILIATION", default=False, cast=bool)
CF_ACCOUNT_ID = config("CF_ACCOUNT_ID", default="")
# Needs Account Analytics Read; falls back to CF_API_TOKEN.
USAGE_ANALYTICS_API_TOKEN = config("USAGE_ANALYTICS_API_TOKEN", default="") or CF_API_TOKEN
# Never rotate: listener/install/end-user ids are HMACs under this key. Empty derives from SECRET_KEY.
USAGE_IDENTITY_KEY = config("USAGE_IDENTITY_KEY", default="")
USAGE_EVENT_RETENTION_MONTHS = config("USAGE_EVENT_RETENTION_MONTHS", default=25, cast=int)
# How long a usage report response is cached per scope, language and parameter set (0 disables).
USAGE_REPORTS_CACHE_SECONDS = config("USAGE_REPORTS_CACHE_SECONDS", default=600, cast=int)
# Show all-time plays/downloads/apps on gallery asset pages; the endpoint returns 404 while off.
PUBLIC_USAGE_COUNTS_ENABLED = config("PUBLIC_USAGE_COUNTS_ENABLED", default=False, cast=bool)
# Open-access gallery downloads go through the storage custom domain (`?download=`), so the
# edge counts them. Needs the Cloudflare Content-Disposition transform rule first.
GALLERY_DOWNLOADS_VIA_CDN = config("GALLERY_DOWNLOADS_VIA_CDN", default=False, cast=bool)


# plain_permissions settings
PERMISSIONS_SETTINGS = {
    "PERMISSIONS": PermissionChoice.choices,
    "MONKEYPATCH_USER": True,
    "OVERRIDE_GROUP_ADMIN": False,
}

NINJA_KEYS_API_KEY_MODEL = "users.APIKey"
INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

PUBLISHER_MEMBER_INVITATION_EXPIRY_DAYS = 7
