"""
Chicano Cruise API: Django settings.

Architecture (what this project is and is not):

    React Native Expo apps (4)  ──HTTP/JSON──►  Django REST Framework (/api/v1/)  ──►  PostgreSQL
    Staff in a browser          ──HTML──────►  Django templates      (/dashboard/)  ──►  (same database)

* For the mobile apps Django is a *standalone REST API*: JSON only, no mobile UI.
* The Super Admin web dashboard (apps.dashboard) is plain server-rendered Django:
  templates + HTML/CSS + a little vanilla JavaScript, session login for staff.
* Developer tooling:
    - /api/docs/     Swagger UI   (interactive API docs)
    - /api/redoc/    ReDoc        (readable API reference)
    - /django-admin/ Django's built-in admin (engineering use only, never for ops staff)
* One combined database holds users (customers), drivers (cars) and riders (bikes).
  A single `accounts.User` row can be a customer, a provider, staff, or several at once.

All configuration comes from environment variables so the same code runs locally,
in Docker and in production. See `.env.example` for every variable.
"""
from datetime import timedelta
from pathlib import Path
import os
from dotenv import load_dotenv
import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
# Off Render, backend/.env wins over old values left in the terminal or in Windows.
load_dotenv(BASE_DIR / ".env", override=not os.environ.get("RENDER"))

def env_bool(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable ("1", "true", "yes" count as True)."""
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    """Read a comma-separated environment variable into a list."""
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


# --------------------------------------------------------------------------- core
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-key-change-me-in-production")
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,0.0.0.0,10.0.2.2")

# Render sets RENDER=true and RENDER_EXTERNAL_HOSTNAME=<service>.onrender.com on every deploy,
# so the Render address is always allowed without editing DJANGO_ALLOWED_HOSTS.
ON_RENDER = bool(os.environ.get("RENDER"))
if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
    ALLOWED_HOSTS.append(os.environ["RENDER_EXTERNAL_HOSTNAME"])

# Origins allowed to submit POST requests to the dashboard (must include the scheme).
# Both variable names are accepted; the Render address is added automatically.
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", "https://chicano-backend.onrender.com") + env_list("CSRF_TRUSTED_ORIGINS", "")
if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
    CSRF_TRUSTED_ORIGINS.append(f"https://{os.environ['RENDER_EXTERNAL_HOSTNAME']}")
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(CSRF_TRUSTED_ORIGINS))   # no duplicates
# Render terminates HTTPS at its proxy; tell Django to trust that header
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    # Django
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",  # lets /auth/logout/ revoke refresh tokens
    "drf_spectacular",                            # OpenAPI 3 schema + Swagger UI + ReDoc
    "django_filters",
    "corsheaders",
    # Chicano Cruise apps (one Django app per business domain)
    "apps.core",       # shared base models, error format, permissions, audit log
    "apps.accounts",   # User (combined for everyone), OTP login, devices, staff roles
    "apps.customers",  # customer profile, saved places, emergency contacts
    "apps.providers",  # drivers (cars) + riders (bikes): profile, vehicles, documents, location
    "apps.pricing",    # ride types, fare rules, service zones, fare quotes
    "apps.rides",      # rides, stops, offers (dispatch), events, ratings
    "apps.payments",   # payment methods, wallet, promos, provider earnings + payouts
    "apps.support",    # tickets, lost items, SOS alerts, notifications
    "apps.calls",      # in-app calls (LiveKit), recorded for quality and safety
    "apps.staff",      # Super Admin business actions + optional JSON API (no models of its own)
    "apps.dashboard",  # Super Admin web dashboard: Django templates, HTML/CSS/JS (no models)
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",  # must be high up so preflight requests work
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # serves the dashboard's CSS/JS in production
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        # Used by the Super Admin dashboard (apps/dashboard/templates), Django admin and Swagger/ReDoc.
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.dashboard.context_processors.dashboard",   # menu for the staff role, service switch, SOS count
            ],
        },
    },
]

# --------------------------------------------------------------------------- database
# PostgreSQL is the production database. DATABASE_URL format:
#   postgres://USER:PASSWORD@HOST:5432/DBNAME
# (For a quick throwaway run you may set DATABASE_URL=sqlite:///db.sqlite3.)
DATABASE_URL = os.environ.get("DATABASE_URL", "postgres://chicano:chicano@localhost:5432/chicano").strip()
if DATABASE_URL.count("://") != 1:
    # The value is deliberately not printed: it contains the password.
    raise ImproperlyConfigured(
        "DATABASE_URL must be exactly one address. Check backend/.env (or Render's Environment tab) "
        "for two addresses joined on one line."
    )
DATABASES = {"default": dj_database_url.parse(DATABASE_URL, conn_max_age=60)}
if DATABASES["default"]["ENGINE"].endswith("postgresql"):
    # Give up after 10 s with a clear error instead of hanging forever when the database can't be reached.
    DATABASES["default"].setdefault("OPTIONS", {}).setdefault(
        "connect_timeout", int(os.environ.get("DATABASE_CONNECT_TIMEOUT", "10")))

AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "dashboard:login"            # staff dashboard sign-in (mobile apps use OTP + JWT instead)
SESSION_COOKIE_AGE = 60 * 60 * 12        # dashboard sessions last one working day
SESSION_COOKIE_SECURE = not DEBUG        # HTTPS-only cookies in production (plain http works locally)
CSRF_COOKIE_SECURE = not DEBUG
# (CSRF_TRUSTED_ORIGINS is set once, near the top.)
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]

# --------------------------------------------------------------------------- i18n / time
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True  # all datetimes in the API are ISO 8601 with offset

# --------------------------------------------------------------------------- files
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"     # `collectstatic` target; WhiteNoise serves it in production
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"  # only used when MEDIA_STORAGE=filesystem
# Largest photo or document the apps may upload (the apps shrink photos to well under 1 MB first).
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "15")) * 1024 * 1024


# Uploaded files (profile photos, licences, support attachments).
#   database   (default) kept in Postgres via apps.core.storage.DatabaseStorage: survives Render restarts and
#              deploys, needs no extra service. Images are shrunk to <=1600 px JPEG on the way in.
#   filesystem MEDIA_ROOT on local disk. Only for local experiments: Render's disk is wiped on every restart.
MEDIA_STORAGE = os.environ.get("MEDIA_STORAGE", "database").strip().lower()
STORAGES = {
    "default": {"BACKEND": "apps.core.storage.DatabaseStorage" if MEDIA_STORAGE == "database"
                else "django.core.files.storage.FileSystemStorage"},
    # Compressed (gzip/brotli) files with a content hash in the name, so browsers can cache CSS/JS
    # forever and still get the new version after every deploy.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
WHITENOISE_MAX_AGE = 60 * 60 * 24 * 365 if not DEBUG else 0


# --------------------------------------------------------------------------- CORS
# The Expo app on a phone does not need CORS (it is not a browser), but Expo Web and
# the Super Admin web app do. List their origins here.
CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS", "http://localhost:8081,http://localhost:19006")
# The public website (its live chat calls /api/v1/chat/). Comma-separated, e.g.
#   WEBSITE_ORIGINS=https://chicanocruise.com,https://www.chicanocruise.com
WEBSITE_ORIGINS = env_list("WEBSITE_ORIGINS", "http://localhost:5173,http://localhost:4173")
CORS_ALLOWED_ORIGINS = [*CORS_ALLOWED_ORIGINS, *[o for o in WEBSITE_ORIGINS if o not in CORS_ALLOWED_ORIGINS]]
# The apps send an Idempotency-Key header on bookings and money actions (so a retry can't charge twice).
# Browsers refuse custom headers unless the server lists them, so add it to the default list.
from corsheaders.defaults import default_headers  # noqa: E402
CORS_ALLOW_HEADERS = (*default_headers, "idempotency-key", "x-chat-token")

# --------------------------------------------------------------------------- DRF
REST_FRAMEWORK = {
    # Every endpoint requires a JWT unless the view says otherwise (e.g. OTP request).
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework_simplejwt.authentication.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    # JSON in, JSON out. Multipart is allowed for document/photo uploads.
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
    ],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.StandardPagination",
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    # One error shape for the whole API. See apps/core/exceptions.py.
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Basic abuse protection; OTP endpoints add their own stricter scope.
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {
        "otp": "5/min", "location": "120/min", "bank_account": "5/min",
        # Website live chat, per visitor IP: new chats, messages, and the page checking for replies (every 4 s while open).
        "webchat_start": os.environ.get("WEBCHAT_START_RATE", "8/hour"),
        "webchat_send": os.environ.get("WEBCHAT_SEND_RATE", "30/min"),
        "webchat_poll": os.environ.get("WEBCHAT_POLL_RATE", "40/min"),
        "calls": "12/min",
        "negotiation": "20/min",
        "trip_messages": "30/min",
        "account_deletion": "5/hour",   # website "delete my account" form, per IP
    },
    # Behind a proxy (Render: 1) rate limits must use the real client IP, not a spoofable
    # X-Forwarded-For header, or the 5-per-minute OTP limit can be bypassed.
    "NUM_PROXIES": int(os.environ["NUM_PROXIES"]) if os.environ.get("NUM_PROXIES") else (1 if ON_RENDER else None),
}

# --------------------------------------------------------------------------- JWT
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=int(os.environ.get("JWT_ACCESS_MINUTES", "30"))),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=int(os.environ.get("JWT_REFRESH_DAYS", "30"))),
    "ROTATE_REFRESH_TOKENS": True,        # each refresh returns a new refresh token
    "BLACKLIST_AFTER_ROTATION": True,     # the old one stops working
    "AUTH_HEADER_TYPES": ("Bearer",),     # header: Authorization: Bearer <access>
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
}

# --------------------------------------------------------------------------- OpenAPI docs
SPECTACULAR_SETTINGS = {
    "TITLE": "Chicano Cruise API",
    "DESCRIPTION": (
        "REST API for the four Chicano Cruise mobile apps (User app · Cars, Driver app · Cars, "
        "User app · Bikes, Rider app · Bikes) and the Super Admin web app.\n\n"
        "**Auth:** send `Authorization: Bearer <access_token>`. Get tokens from "
        "`POST /api/v1/auth/otp/verify/` (mobile) or `POST /api/v1/staff/auth/login/` (admin).\n\n"
        "**Money:** every amount is an integer in **kobo** (₦1 = 100 kobo).\n\n"
        "**Errors:** every error uses the same envelope: "
        "`{\"error\": {\"code\": \"...\", \"message\": \"...\", \"details\": {...}}}`."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,  # separate request/response schemas (better for codegen)
    "SCHEMA_PATH_PREFIX": r"/api/v1",
    "TAGS": [
        {"name": "Auth", "description": "Phone OTP login, tokens, current user, push devices. Used by all four apps."},
        {"name": "Customer", "description": "User apps (cars + bikes): profile, saved places, emergency contacts."},
        {"name": "Booking", "description": "User apps: ride types, fare estimates, requesting and tracking rides."},
        {"name": "Wallet & payments", "description": "User apps: wallet, payment methods, promo codes."},
        {"name": "Provider", "description": "Driver app (cars) + Rider app (bikes): onboarding, vehicle, documents, availability."},
        {"name": "Provider trips", "description": "Driver/Rider apps: offers, accept/decline, trip lifecycle."},
        {"name": "Provider earnings", "description": "Driver/Rider apps: earnings, payouts, incentives."},
        {"name": "Support & safety", "description": "Tickets, lost items, SOS, notifications, trip sharing."},
        {"name": "Staff", "description": "Super Admin web app only. Requires a staff account."},
    ],
    # Clear enum names in Swagger / generated TypeScript types instead of Status345Enum etc.
    "ENUM_NAME_OVERRIDES": {
        "ServiceEnum": "apps.core.models.Service",
        "UserStatusEnum": "apps.accounts.models.UserStatus",
        "AppKindEnum": "apps.accounts.models.AppKind",
        "DevicePlatformEnum": [("ios", "iOS"), ("android", "Android")],
        "WalletTxKindEnum": "apps.payments.models.WalletTxKind",
        "LedgerKindEnum": "apps.payments.models.LedgerKind",
        "PaymentPurposeEnum": "apps.payments.models.PaymentPurpose",
        "PaymentRecordStatusEnum": [("succeeded", "Succeeded"), ("failed", "Failed")],
        "DiscountTypeEnum": "apps.payments.models.DiscountType",
        "PayoutStatusEnum": "apps.payments.models.PayoutStatus",
        "PayoutMethodEnum": [("scheduled", "Weekly"), ("instant", "Instant")],
        "ProviderStatusEnum": "apps.providers.models.ProviderStatus",
        "VehicleStatusEnum": "apps.providers.models.VehicleStatus",
        "DocumentTypeEnum": "apps.providers.models.DocumentType",
        "DocumentStatusEnum": "apps.providers.models.DocumentStatus",
        "RideStatusEnum": "apps.rides.models.RideStatus",
        "PaymentMethodKindEnum": "apps.rides.models.PaymentMethodKind",
        "RidePaymentStatusEnum": "apps.rides.models.PaymentStatus",
        "CancelledByEnum": "apps.rides.models.CancelledBy",
        "OfferStatusEnum": "apps.rides.models.OfferStatus",
        "TicketStatusEnum": "apps.support.models.TicketStatus",
        "TicketCategoryEnum": "apps.support.models.TicketCategory",
        "TicketPriorityEnum": [("low", "Low"), ("normal", "Normal"), ("high", "High"), ("urgent", "Urgent")],
        "LostItemStatusEnum": "apps.support.models.LostItemStatus",
        "LostItemCategoryEnum": [("phone", "Phone"), ("bag", "Bag"), ("wallet_id", "Wallet / ID"), ("other", "Other")],
        "SOSStatusEnum": "apps.support.models.SOSStatus",
        "StaffRoleEnum": "apps.accounts.models.StaffRole",
    },
}

# --------------------------------------------------------------------------- business settings
CURRENCY = "NGN"
DEFAULT_CITY = os.environ.get("DEFAULT_CITY", "Lagos")
OTP_LENGTH = 6
OTP_TTL_SECONDS = 300
OTP_MAX_ATTEMPTS = 5
# DEV ONLY: when true, /auth/otp/request/ returns the code in the response so the
# Expo developer can log in without real SMS. Must be false in production.
OTP_DEBUG_RETURN_CODE = env_bool("OTP_DEBUG_RETURN_CODE", DEBUG)
SMS_BACKEND = os.environ.get("SMS_BACKEND", "console")          # console (dev: code printed in the log) | termii | twilio
TERMII_API_KEY = os.environ.get("TERMII_API_KEY", "")
TERMII_SENDER_ID = os.environ.get("TERMII_SENDER_ID", "")        # your approved sender ID, e.g. "Chicano"
TERMII_BASE_URL = os.environ.get("TERMII_BASE_URL", "https://v3.api.termii.com")   # use the base URL shown on your Termii dashboard
TERMII_CHANNEL = os.environ.get("TERMII_CHANNEL", "dnd")         # dnd (recommended for codes) | generic
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.environ.get("TWILIO_FROM", "")
TWILIO_MESSAGING_SERVICE_SID = os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "")
PUSH_BACKEND = os.environ.get("PUSH_BACKEND", "console")        # console | expo (Expo push service) | fcm
PAYMENT_GATEWAY = os.environ.get("PAYMENT_GATEWAY", "dummy")    # dummy | paystack | fake (DEBUG only: test the apps without Paystack)

# --- Paystack (spec section 11). Secrets only in the server environment (Render), never in the apps or Git.
PAYSTACK_SECRET_KEY = os.environ.get("PAYSTACK_SECRET_KEY", "")                 # sk_test_... / sk_live_...
PAYSTACK_WEBHOOK_SECRET = os.environ.get("PAYSTACK_WEBHOOK_SECRET", "")         # whsec_... (Paystack-Signature header)
PAYSTACK_ACCEPT_LEGACY_SIGNATURE = env_bool("PAYSTACK_ACCEPT_LEGACY_SIGNATURE", True)   # X-Paystack-Signature, until v1 is on
PAYSTACK_WEBHOOK_TOLERANCE_SECONDS = 300
PAYSTACK_CHECK_WEBHOOK_IP = env_bool("PAYSTACK_CHECK_WEBHOOK_IP", False)        # extra layer; needs NUM_PROXIES set right on Render
PAYSTACK_BASE_URL = os.environ.get("PAYSTACK_BASE_URL", "https://api.paystack.co")
# Test mode is automatic: a test key (sk_test_...) switches on Paystack's test bank, and no payout hold.
PAYSTACK_TEST_MODE = PAYSTACK_SECRET_KEY.startswith("sk_test_")
PAYSTACK_DVA_BANK = os.environ.get("PAYSTACK_DVA_BANK", "test-bank" if PAYSTACK_TEST_MODE else "titan-paystack")
PAYSTACK_ESCROW_MINUTES = max(15, int(os.environ.get("PAYSTACK_ESCROW_MINUTES", "15")))   # Paystack's minimum is 15
PAYSTACK_TRANSFER_APPROVAL_TOKEN = os.environ.get("PAYSTACK_TRANSFER_APPROVAL_TOKEN", "")
PAYSTACK_MIN_BALANCE_ALERT = int(os.environ.get("PAYSTACK_MIN_BALANCE_ALERT", "50000000"))   # kobo (₦500,000)
PAYSTACK_CUSTOMER_EMAIL_DOMAIN = os.environ.get("PAYSTACK_CUSTOMER_EMAIL_DOMAIN", "pay.chicanocruise.com")
FINANCE_ALERT_EMAILS = env_list("FINANCE_ALERT_EMAILS", "")
# No payouts for this long after a payout-account change (anti-fraud). Off in test mode: Paystack's test
# accounts never match the driver's name, which would otherwise hold every test payout for 2 days.
PAYOUT_HOLD_HOURS = int(os.environ.get("PAYOUT_HOLD_HOURS", "0" if PAYSTACK_TEST_MODE else "48"))

from apps.payments.constants import DEBT_LIMIT_DEFAULT, DEBT_LIMIT_MAX, DEBT_LIMIT_MIN  # noqa: E402
PROVIDER_DEBT_LIMIT_AMOUNT = int(os.environ.get("PROVIDER_DEBT_LIMIT_AMOUNT", str(DEBT_LIMIT_DEFAULT)))   # kobo
DISPATCH_OFFER_SECONDS = int(os.environ.get("DISPATCH_OFFER_SECONDS", "15"))
DISPATCH_RADIUS_KM = float(os.environ.get("DISPATCH_RADIUS_KM", "5"))
# Trucks and buses are fewer and travel further to a job, so haulage searches a wider area.
DISPATCH_RADIUS_KM_HAUL = float(os.environ.get("DISPATCH_RADIUS_KM_HAUL", "30"))
# Scheduled trips start looking for a driver this long before pickup (trucks need more notice).
SCHEDULED_DISPATCH_LEAD_MINUTES = 15
SCHEDULED_DISPATCH_LEAD_MINUTES_HAUL = 60
# Chicano Haulage: price of each loader the customer asks for (kobo, default ₦5,000).
HAUL_HELPER_FEE_AMOUNT = int(os.environ.get("HAUL_HELPER_FEE_AMOUNT", "500000"))

# --------------------------------------------------------------------------- in-app calls (LiveKit) + recordings
# LiveKit Cloud project (Settings > Keys). Empty = calling switched off; the apps hide the Call buttons.
LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "")                 # wss://<project>.livekit.cloud
LIVEKIT_API_KEY = os.environ.get("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.environ.get("LIVEKIT_API_SECRET", "")
# Private bucket for recordings (Cloudflare R2 recommended). Without it calls still work but aren't recorded.
RECORDING_S3_ENDPOINT = os.environ.get("RECORDING_S3_ENDPOINT", "")    # https://<account id>.r2.cloudflarestorage.com
RECORDING_S3_BUCKET = os.environ.get("RECORDING_S3_BUCKET", "")
RECORDING_S3_ACCESS_KEY = os.environ.get("RECORDING_S3_ACCESS_KEY", "")
RECORDING_S3_SECRET_KEY = os.environ.get("RECORDING_S3_SECRET_KEY", "")
RECORDING_S3_REGION = os.environ.get("RECORDING_S3_REGION", "auto")
CALL_RECORDING_ENABLED = os.environ.get("CALL_RECORDING_ENABLED", "true").lower() == "true"
CALL_RECORDING_RETENTION_DAYS = int(os.environ.get("CALL_RECORDING_RETENTION_DAYS", "180"))
# Customer and driver can still call each other this long after the trip (lost items).
CALL_AFTER_TRIP_MINUTES = int(os.environ.get("CALL_AFTER_TRIP_MINUTES", "30"))

# --------------------------------------------------------------------------- Name your price (open negotiation)
# On by default; offers 70%–130% of the fixed fare (apps/payments/constants.py), in ₦50 steps.
NEGOTIATION_ENABLED = os.environ.get("NEGOTIATION_ENABLED", "true").lower() == "true"
NEGOTIATION_WINDOW_SECONDS = int(os.environ.get("NEGOTIATION_WINDOW_SECONDS", "180"))   # the whole request
NEGOTIATION_OFFER_SECONDS = int(os.environ.get("NEGOTIATION_OFFER_SECONDS", "45"))      # each driver's time to answer
NEGOTIATION_COUNTER_SECONDS = int(os.environ.get("NEGOTIATION_COUNTER_SECONDS", "90"))  # customer's time to agree a counter
NEGOTIATION_FANOUT = int(os.environ.get("NEGOTIATION_FANOUT", "5"))                     # drivers asked at the same time
NEGOTIATION_MAX_ROUNDS = 3                                                               # the customer's offers in all
DISPATCH_MAX_OFFERS = int(os.environ.get("DISPATCH_MAX_OFFERS", "3"))
PROVIDER_LOCATION_FRESH_SECONDS = 120
FARE_QUOTE_TTL_SECONDS = 600
SHARE_BASE_URL = os.environ.get("SHARE_BASE_URL", "https://chicanocruise.com/t/")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}

# --------------------------------------------------------------------------- safety checks
# Refuse to start with settings that would be dangerous on a public server.
if ON_RENDER and DEBUG:
    raise ImproperlyConfigured("Set DJANGO_DEBUG=false on Render (DEBUG exposes error pages and login codes).")
if not DEBUG and OTP_DEBUG_RETURN_CODE:
    raise ImproperlyConfigured("OTP_DEBUG_RETURN_CODE must be false when DEBUG is off: it would let anyone log in as any user.")
if not DEBUG and SECRET_KEY.startswith("dev-only"):
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY to a long random value in production.")
if SMS_BACKEND == "termii" and not (TERMII_API_KEY and TERMII_SENDER_ID):
    raise ImproperlyConfigured("SMS_BACKEND=termii needs TERMII_API_KEY and TERMII_SENDER_ID.")
if SMS_BACKEND == "twilio" and not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and (TWILIO_FROM or TWILIO_MESSAGING_SERVICE_SID)):
    raise ImproperlyConfigured("SMS_BACKEND=twilio needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM or TWILIO_MESSAGING_SERVICE_SID.")

if PAYMENT_GATEWAY not in ("dummy", "paystack", "fake"):
    raise ImproperlyConfigured("PAYMENT_GATEWAY must be dummy, paystack or fake.")
if PAYMENT_GATEWAY == "fake" and not DEBUG:
    raise ImproperlyConfigured("PAYMENT_GATEWAY=fake is for development only: it makes up account numbers.")
if PAYMENT_GATEWAY == "paystack" and "PASTE" in PAYSTACK_SECRET_KEY.upper():
    raise ImproperlyConfigured("Paste your Paystack secret key into PAYSTACK_SECRET_KEY (Paystack Dashboard > Settings > API Keys & Webhooks).")
if PAYMENT_GATEWAY == "paystack" and not (PAYSTACK_SECRET_KEY and (PAYSTACK_WEBHOOK_SECRET or PAYSTACK_ACCEPT_LEGACY_SIGNATURE)):
    raise ImproperlyConfigured("PAYMENT_GATEWAY=paystack needs PAYSTACK_SECRET_KEY (and PAYSTACK_WEBHOOK_SECRET once Paystack-Signature is on).")
if PAYMENT_GATEWAY == "paystack" and not DEBUG and PAYSTACK_SECRET_KEY.startswith("sk_test_") and env_bool("PAYSTACK_REQUIRE_LIVE_KEY", False):
    raise ImproperlyConfigured("PAYSTACK_REQUIRE_LIVE_KEY is on but PAYSTACK_SECRET_KEY is a test key.")
if PAYMENT_GATEWAY == "paystack" and not DEBUG and not PAYSTACK_TEST_MODE and not PAYSTACK_TRANSFER_APPROVAL_TOKEN:
    raise ImproperlyConfigured("Set PAYSTACK_TRANSFER_APPROVAL_TOKEN (a long random string) so only Paystack can call the transfer approval URL.")
if not (DEBT_LIMIT_MIN <= PROVIDER_DEBT_LIMIT_AMOUNT <= DEBT_LIMIT_MAX):
    raise ImproperlyConfigured("PROVIDER_DEBT_LIMIT_AMOUNT must be between 0 and 2000000 kobo (₦0 to ₦20,000).")
if ON_RENDER and not DEBUG and SMS_BACKEND == "console":
    import logging as _logging
    _logging.getLogger("chicano.settings").error("SMS_BACKEND=console in production: no SMS (login or bank codes) will be sent.")

if not DEBUG:
    # Production hardening. Terminate TLS at the load balancer and forward the header.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True