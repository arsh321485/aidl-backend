"""
Django settings for Backend-AIDL-Project.
Python 3.13 + Django 6 + MongoDB
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.getenv(
    "DJANGO_SECRET_KEY",
    "django-insecure-dev-only-change-me-in-production",
)

DEBUG = os.getenv("DEBUG", "True").lower() in ("1", "true", "yes")

# Production hosts: api.aidrivinglicence.ai (custom domain) and aidl-backend.onrender.com
# (the same Render service; Microsoft / Slack / Teams settings still point at it).
_DEFAULT_ALLOWED_HOSTS = (
    "127.0.0.1,localhost,api.aidrivinglicence.ai,aidl-backend.onrender.com,vaptbackend.secureitlab.com"
)
# ngrok and Render terminate TLS and forward X-Forwarded-Proto: https —
# trust it so request.build_absolute_uri() (e.g. Slack card links) is https.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv("ALLOWED_HOSTS", _DEFAULT_ALLOWED_HOSTS).split(",")
    if host.strip()
]

FRONTEND_URL = os.getenv("FRONTEND_URL", "https://www.aidrivinglicence.ai")
# This backend's public address — Slack downloads licence images from it.
BACKEND_URL = os.getenv("BACKEND_URL", "https://aidl-backend.onrender.com").rstrip("/")
# After Teams login, browser lands on frontend with tokens
AUTH_SUCCESS_REDIRECT = os.getenv(
    "AUTH_SUCCESS_REDIRECT",
    "https://www.aidrivinglicence.ai/auth/callback",
)

# Microsoft / Teams OAuth (Azure Entra ID)
# Supports both MS_* and MICROSOFT_* env names.
# Sign in with Slack (OpenID Connect). Slack only accepts https redirect
# URLs, so local testing needs a tunnel (ngrok) — set SLACK_REDIRECT_URI to it.
SLACK_CLIENT_ID = os.getenv("SLACK_CLIENT_ID", "")
SLACK_CLIENT_SECRET = os.getenv("SLACK_CLIENT_SECRET", "")
SLACK_REDIRECT_URI = os.getenv(
    "SLACK_REDIRECT_URI",
    "https://aidl-backend.onrender.com/api/auth/slack/callback/",
)
SLACK_SCOPES = os.getenv("SLACK_SCOPES", "openid,email,profile")
# Bot scopes for the organization "Add to Slack" install (guide section 7):
# create/reuse #aidl, invite admins, post the Admin cards.
SLACK_BOT_SCOPES = os.getenv(
    "SLACK_BOT_SCOPES",
    "channels:manage,channels:join,channels:read,groups:read,groups:write,chat:write,users:read,users:read.email,"
    "im:write,im:history,files:write,files:read",
)
# #aidl is private: only people AIDL (or a member) invites can join.
# groups:read / groups:write let the bot see, invite to and remove from it.
SLACK_CHANNEL_PRIVATE = os.getenv("SLACK_CHANNEL_PRIVATE", "True").lower() == "true"
# Slack channel names must be lowercase with no spaces ("AIDL Driving License"
# → "aidl-driving-license").
SLACK_CHANNEL_NAME = "-".join(os.getenv("SLACK_CHANNEL_NAME", "aidl").strip().lower().split())
# Basic Information → Signing Secret; verifies button clicks sent to
# /api/slack/interactions/.
SLACK_SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET", "")
# Local-network workaround: when the network's IPv6 DNS server doesn't answer,
# every outbound lookup (Slack, Microsoft) waits ~11s before falling back to
# IPv4 — longer than Slack's 3-second limit for opening a modal. True = only
# look up IPv4 addresses. Leave unset on Render.
FORCE_IPV4_OUTBOUND = os.getenv("FORCE_IPV4_OUTBOUND", "False").lower() in ("1", "true", "yes")
# Tests set this so ephemeral replies are sent inline instead of in a thread.
SLACK_REPLY_SYNC = False
# Draw card / licence images ahead of time so Slack gets them at once
# (image_cache.py). Off while the test suite runs.
CARD_IMAGE_PREDRAW = os.getenv("CARD_IMAGE_PREDRAW", "True").lower() == "true" and "test" not in sys.argv[1:2]
# Remember the master admin for a few seconds (slack_onboarding.primary_admin). Off in tests.
PRIMARY_ADMIN_CACHE = "test" not in sys.argv[1:2]
# Add an "AIDL" tab to the Teams channel; the home card's Open AIDL button opens it
# (teams_channel.ensure_tab). Off in tests (no Graph calls).
TEAMS_CHANNEL_TAB = os.getenv("TEAMS_CHANNEL_TAB", "True").lower() == "true" and "test" not in sys.argv[1:2]

# Default = production Render callback (override with localhost in local .env).
_DEFAULT_MS_REDIRECT_URI = (
    "https://aidl-backend.onrender.com/api/auth/teams/callback/"
)
MS_TENANT_ID = os.getenv("MS_TENANT_ID") or os.getenv("MICROSOFT_TENANT_ID") or "common"
MS_CLIENT_ID = os.getenv("MS_CLIENT_ID") or os.getenv("MICROSOFT_CLIENT_ID") or ""
# The AIDL Teams app's id (teams/manifest.json "id"; it is the Azure app's client id).
TEAMS_APP_ID = os.getenv("TEAMS_APP_ID") or MS_CLIENT_ID
MS_CLIENT_SECRET = os.getenv("MS_CLIENT_SECRET") or os.getenv("MICROSOFT_CLIENT_SECRET") or ""
MS_REDIRECT_URI = (
    os.getenv("MS_REDIRECT_URI")
    or os.getenv("MICROSOFT_REDIRECT_URI")
    or _DEFAULT_MS_REDIRECT_URI
)
_DEFAULT_MS_SCOPES = (
    "User.Read,"
    "Team.ReadBasic.All,"
    "Team.Create,"
    "Channel.ReadBasic.All,"
    "Channel.Create,"
    "ChannelMessage.Send,"
    "TeamsTab.Create,"
    "TeamsTab.ReadWrite.All,"
    "Group.ReadWrite.All,"
    "TeamMember.Read.All,"
    "User.ReadBasic.All,"
    "Mail.Send,"
    "offline_access"
)
# MSAL adds openid, profile and offline_access itself and refuses them in this list.
MS_SCOPES = [
    s.strip()
    for s in os.getenv("MS_SCOPES", _DEFAULT_MS_SCOPES).split(",")
    if s.strip() and s.strip().lower() not in ("openid", "profile", "offline_access")
]
# Install the AIDL Teams app (teams/aidl-app-package.zip) in each organisation's AIDL team
# and add its channel tab after an admin signs in (api/teams_app_install.py). Turn on only
# after these delegated permissions are added in Entra and admin consent is granted: sign-in
# then asks for them too. Normal Graph calls keep using MS_SCOPES.
TEAMS_AUTO_INSTALL = os.getenv("TEAMS_AUTO_INSTALL", "False").lower() in ("1", "true", "yes")
TEAMS_INSTALL_SCOPES = [
    "AppCatalog.ReadWrite.All",               # publish to the company's app catalog (Teams / Global admins only)
    "AppCatalog.Submit",                      # anyone else: submit it for their Teams admin to approve
    "TeamsAppInstallation.ReadWriteForTeam",  # install it in the AIDL team
    "TeamsTab.Create",                        # add its tab to the aidl dashboard channel
]

# AIDL Microsoft Team + channel (auto-created on login when possible)
# Optional override: set MS_AIDL_TEAM_ID to use an existing Team instead of creating "AIDL"
MS_AIDL_TEAM_ID = (
    os.getenv("MS_AIDL_TEAM_ID") or os.getenv("MICROSOFT_AIDL_TEAM_ID") or ""
).strip()
MS_AIDL_TEAM_NAME = (
    os.getenv("MS_AIDL_TEAM_NAME") or os.getenv("MICROSOFT_AIDL_TEAM_NAME") or "AIDL"
).strip() or "AIDL"
MS_AIDL_CHANNEL_NAME = (
    os.getenv("MS_AIDL_CHANNEL_NAME")
    or os.getenv("MICROSOFT_AIDL_CHANNEL_NAME")
    or "aidl dashboard"
).strip() or "aidl dashboard"
MS_AIDL_AUTO_CREATE_TEAM = os.getenv("MS_AIDL_AUTO_CREATE_TEAM", "True").lower() in (
    "1",
    "true",
    "yes",
)

# AIDL Teams app content (Adaptive Cards + tab pages)
MS_TEAMS_APP_BASE_URL = (
    os.getenv("MS_TEAMS_APP_BASE_URL") or "https://aidl-backend.onrender.com/api/teams"
).strip().rstrip("/")
MS_SEND_WELCOME_CARD = os.getenv("MS_SEND_WELCOME_CARD", "True").lower() in (
    "1",
    "true",
    "yes",
)
MS_AIDL_INSTALL_CHANNEL_TABS = os.getenv("MS_AIDL_INSTALL_CHANNEL_TABS", "False").lower() in (
    "1",
    "true",
    "yes",
)
# Prefer landing on channel Posts (Adaptive Card UI) instead of website tab / browser.
MS_AIDL_LAND_ON_POSTS = os.getenv("MS_AIDL_LAND_ON_POSTS", "True").lower() in (
    "1",
    "true",
    "yes",
)
MS_SEND_ADMIN_CARD_EVERY_LOGIN = os.getenv(
    "MS_SEND_ADMIN_CARD_EVERY_LOGIN", "True"
).lower() in ("1", "true", "yes")
# Teams runs without a bot (teams_channel.py, teams_portal.py). The older Teams
# endpoints trust an email in the request and the bot endpoint checks no
# signature, so they stay off unless this is set.
MS_TEAMS_LEGACY_ENABLED = os.getenv("MS_TEAMS_LEGACY_ENABLED", "False").lower() in ("1", "true", "yes")
# Sent as "Authorization: Bearer ..." to POST /api/teams/app/dispatch/ (hourly job).
TEAMS_CRON_SECRET = os.getenv("TEAMS_CRON_SECRET", "")
# Card times for a company whose admin hasn't opened the Admin Center yet (minutes from UTC).
TEAMS_DEFAULT_TZ_OFFSET_MINUTES = int(os.getenv("TEAMS_DEFAULT_TZ_OFFSET_MINUTES", "0") or 0)
MS_BOT_APP_ID = (os.getenv("MS_BOT_APP_ID") or os.getenv("MS_CLIENT_ID") or "").strip()
MS_BOT_APP_PASSWORD = (
    os.getenv("MS_BOT_APP_PASSWORD") or os.getenv("MS_CLIENT_SECRET") or ""
).strip()
MS_BOT_MESSAGING_ENDPOINT = (
    os.getenv("MS_BOT_MESSAGING_ENDPOINT")
    or "https://aidl-backend.onrender.com/api/teams/bot/messages/"
).strip()
# Questions a new organization's AI policy is written from: "final" (13 points for a company), "ai" (14 AI policy
# topics) or "classic". Hospitals always get the "hospital" points and schools keep "ai". Organizations that already
# approved cards keep the questions they started with.
POLICY_QUESTION_SET = os.getenv("POLICY_QUESTION_SET", "final").strip().lower()
# A valid licence goes on hold while its owner has a new or changed card to agree to, only for cards approved on or
# after this day (YYYY-MM-DD), so nobody already licensed is put on hold by the release.
LICENCE_HOLD_FROM = os.getenv("LICENCE_HOLD_FROM", "2026-12-29").strip()
# Nuggets (nuggets.py): short follow-up cards after someone acknowledges a card. OFF by default.
# NUGGETS_ON_TRIAL: also on the 7-day Trial (the manager is deciding); NUGGETS_PER_DAY: the most one person gets a day.
NUGGETS_ENABLED = os.getenv("NUGGETS_ENABLED", "False").lower() in ("1", "true", "yes")
NUGGETS_ON_TRIAL = os.getenv("NUGGETS_ON_TRIAL", "False").lower() in ("1", "true", "yes")
NUGGETS_PER_DAY = max(1, int(os.getenv("NUGGETS_PER_DAY", "2") or 2))
# Private Teams messages from the AIDL bot (teams_bot.py). OFF by default. These do NOT fall
# back to MS_CLIENT_ID / MS_CLIENT_SECRET: the bot is its own single-tenant Azure Bot app.
TEAMS_BOT_ENABLED = os.getenv("TEAMS_BOT_ENABLED", "False").lower() in ("1", "true", "yes")
TEAMS_BOT_APP_ID = os.getenv("TEAMS_BOT_APP_ID", "").strip()
TEAMS_BOT_APP_PASSWORD = os.getenv("TEAMS_BOT_APP_PASSWORD", "").strip()
TEAMS_BOT_TENANT_ID = os.getenv("TEAMS_BOT_TENANT_ID", "").strip()  # the bot app's own tenant
# Only organizations from these Microsoft tenants get private messages (comma separated tenant ids).
# Empty = nobody. This keeps a shared database's real customers out of a development test.
TEAMS_BOT_ALLOWED_TENANTS = [t.strip().lower() for t in os.getenv("TEAMS_BOT_ALLOWED_TENANTS", "").split(",") if t.strip()]
AIDL_ORG_DISPLAY_NAME = (
    os.getenv("AIDL_ORG_DISPLAY_NAME") or "Northwind Logistics"
).strip() or "Northwind Logistics"
AIDL_POLICY_URL = (
    os.getenv("AIDL_POLICY_URL") or "https://www.spinifexit.com/acceptable-use-policy"
).strip()
AIDL_LOGO_URL = (
    os.getenv("AIDL_LOGO_URL")
    or "https://aidl-backend.onrender.com/static/aidl/logo.png"
).strip()
_default_policy_entities = (
    "SpinifexIT Global Pty Ltd,"
    "SpinifexIT North America Inc.,"
    "SpinifexIT Solutions UK Limited,"
    "SpinifexIT Philippines Inc.,"
    "SpinifexIT Singapore Pte. Ltd.,"
    "SpinifexIT Deutschland GmbH"
)
AIDL_POLICY_ENTITIES = [
    item.strip()
    for item in os.getenv("AIDL_POLICY_ENTITIES", _default_policy_entities).split(",")
    if item.strip()
]

# JWT for API auth
JWT_SECRET = os.getenv("JWT_SECRET", SECRET_KEY)
JWT_ACCESS_MINUTES = int(os.getenv("JWT_ACCESS_MINUTES", "60"))
JWT_REFRESH_DAYS = int(os.getenv("JWT_REFRESH_DAYS", "7"))

# Outbound email (user invites). Gmail: smtp.gmail.com / 587 / an App
# Password (not the account password). Office365: smtp.office365.com / 587.
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() in ("1", "true", "yes")
# Port 465 servers (e.g. Namecheap mail for aidrivinglicence.ai) use SSL instead of
# STARTTLS — set EMAIL_USE_SSL=True and EMAIL_USE_TLS=False.
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "False").lower() in ("1", "true", "yes")
if EMAIL_USE_SSL:
    EMAIL_USE_TLS = False
# Don't let a slow mail server hang a sign-up request.
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "15"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER or "no-reply@aidl.app")
# Until SMTP creds are set, fall back to logging emails to the console/log
# instead of a hard crash on every invite.
if not EMAIL_HOST_USER or not EMAIL_HOST_PASSWORD:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
# SendGrid (HTTPS API) — preferred for the sign-up / sign-in codes; wins over
# SMTP when the key is set. The From address must be a verified sender.
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY", "")
if SENDGRID_API_KEY:
    EMAIL_BACKEND = "api.sendgrid_backend.SendGridBackend"
    DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "AIDL <info@aidrivinglicence.ai>")

AIDL_INVITE_EXPIRY_DAYS = int(os.getenv("AIDL_INVITE_EXPIRY_DAYS", "14"))
# Website sign-up / sign-in checks (auth_verification.py): picture captcha on
# sign-in, emailed 6-digit code on sign-up and sign-in. The code email needs
# the EMAIL_* settings above on Render.
# Plan upgrades (billing.py). BILLING_PROVIDER = "" until a payment provider
# (stripe / razorpay) is connected; BILLING_TEST_MODE=True lets admins
# activate an upgrade without paying (testing only — never on a live site
# with real customers). Prices are display text until the provider is set.
# Stripe: hosted Checkout (subscription per user) + webhook
# /api/billing/stripe/webhook/. STRIPE_PRICE_<PLAN> = the plan's recurring
# Price id from the Stripe dashboard (price_...), billed per user.
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_PUBLISHABLE_KEY = os.getenv("STRIPE_PUBLISHABLE_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICES = {"basic": os.getenv("STRIPE_PRICE_BASIC", ""), "enterprise": os.getenv("STRIPE_PRICE_ENTERPRISE", "")}
BILLING_PROVIDER = os.getenv("BILLING_PROVIDER", "stripe" if STRIPE_SECRET_KEY else "").strip().lower()
# Upgrade requests without online payment go here.
BILLING_SALES_EMAIL = os.getenv("BILLING_SALES_EMAIL", "")
# Admins (emails, comma-separated) who can upgrade without paying.
BILLING_UNLIMITED_ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("BILLING_UNLIMITED_ADMIN_EMAILS", "").split(",")
                                  if e.strip()}
# Internal testing access: only these Slack workspaces (ours) may use the internal promo code (billing.redeem)
# and be switched between Trial and Advanced in Django Admin.
INTERNAL_SLACK_TEAMS = {t.strip() for t in os.getenv("INTERNAL_SLACK_TEAMS", "T0BS9K6MT6G").split(",") if t.strip()}
# Our own Microsoft tenant(s): the only Teams organizations `reset_teams_org` will reset (Secureitlab).
INTERNAL_MS_TENANTS = {t.strip().lower() for t in os.getenv(
    "INTERNAL_MS_TENANTS", "d8d3c1d1-f608-4781-9aa2-3d85c0b3c24b").split(",") if t.strip()}
# The one internal promo code: no database entry. On the plans page, for an admin who may manage the plan, of an
# organization on Trial in one of INTERNAL_SLACK_TEAMS. INTERNAL_PROMO_ENABLED=False (or an empty code) switches it off.
INTERNAL_PROMO_ENABLED = os.getenv("INTERNAL_PROMO_ENABLED", "True").lower() in ("1", "true", "yes")
INTERNAL_PROMO_CODE = os.getenv("INTERNAL_PROMO_CODE", "AIDL_INTERNAL_QA").strip().upper()
BILLING_TEST_MODE = os.getenv("BILLING_TEST_MODE", "False").lower() in ("1", "true", "yes")
# The Trial lasts this many days from the day the programme starts (trial.py); a licence is valid for as long as the
# organization's plan entitles it to: until the Trial ends, or PAID_LICENCE_DAYS from issue (and from each upgrade).
TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "7"))
PAID_LICENCE_DAYS = int(os.getenv("PAID_LICENCE_DAYS", "365"))
ORG_LICENCE_DAYS = int(os.getenv("ORG_LICENCE_DAYS", "90"))
PLAN_PRICES = {
    "trial": os.getenv("PLAN_PRICE_TRIAL", "Free"),
    "basic": os.getenv("PLAN_PRICE_BASIC", "$6 per user / year"),
    "enterprise": os.getenv("PLAN_PRICE_ENTERPRISE", "$12 per user / year"),
    "school": os.getenv("PLAN_PRICE_SCHOOL", "$2 per student or teacher / year"),
}
AUTH_CAPTCHA = os.getenv("AUTH_CAPTCHA", "True").lower() in ("1", "true", "yes")
AUTH_EMAIL_OTP = os.getenv("AUTH_EMAIL_OTP", "True").lower() in ("1", "true", "yes")

INSTALLED_APPS = [
    "django_mongodb_backend",
    "config.apps.MongoAdminConfig",
    "config.apps.MongoAuthConfig",
    "config.apps.MongoContentTypesConfig",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "corsheaders",
    "api",
    "google_chat",
    "integrations.lti_core",
    "integrations.moodle",
    "integrations.google_classroom",
    "integrations.google_workspace",
]

MIGRATION_MODULES = {
    "admin": "mongo_migrations.admin",
    "auth": "mongo_migrations.auth",
    "contenttypes": "mongo_migrations.contenttypes",
}

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # serves /static/ (the Django Admin's styles) on Render
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "api.teams_frame.TeamsCookieMiddleware",  # before Csrf: it marks the Teams tab's cookies, the CSRF one too
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "api.teams_frame.TeamsFrameMiddleware",  # /api/teams/app/ may be shown in a Teams channel tab
]

# Inside a Teams tab AIDL's pages are a frame on another site, so the browser only sends
# their cookies (sign-in, CSRF) when they are SameSite=None; Secure.
CSRF_COOKIE_SAMESITE = "Lax" if DEBUG else "None"
CSRF_COOKIE_SECURE = not DEBUG

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# MongoDB (official Django MongoDB Backend)
MONGO_URI = os.getenv("MONGO_URI", "mongodb://127.0.0.1:27017/?directConnection=true")
DB_NAME = os.getenv("DB_NAME", os.getenv("MONGO_DB_NAME", "aidl"))
MONGO_DB_NAME = DB_NAME

DATABASES = {
    "default": {
        "ENGINE": "django_mongodb_backend",
        "HOST": MONGO_URI,
        "NAME": DB_NAME,
    }
}

DATABASE_ROUTERS = ["django_mongodb_backend.routers.MongoRouter"]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.getenv("TIME_ZONE", "Asia/Kolkata")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Django doesn't serve static files when DEBUG is off. WhiteNoise does, and with USE_FINDERS it reads the admin's
# files straight from the installed packages, so the deploy needs no collectstatic step.
WHITENOISE_USE_FINDERS = True

DEFAULT_AUTO_FIELD = "django_mongodb_backend.fields.ObjectIdAutoField"

CORS_ALLOW_ALL_ORIGINS = DEBUG
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ALLOWED_ORIGINS",
        (
            "http://127.0.0.1:8000,"
            "http://localhost:8000,"
            "http://localhost:3000,"
            "http://localhost:5173,"
            "http://localhost:5184"
        ),
    ).split(",")
    if origin.strip()
]
# AIDL's own website is always allowed, whatever CORS_ALLOWED_ORIGINS says: the new domain,
# the old Vercel address (still serves the same site) and wherever FRONTEND_URL /
# AUTH_SUCCESS_REDIRECT point.
SITE_ORIGINS = [
    "https://www.aidrivinglicence.ai",
    "https://aidrivinglicence.ai",
    "https://aidl-frontend-8owk.vercel.app",
]
for _url in (*SITE_ORIGINS, FRONTEND_URL, AUTH_SUCCESS_REDIRECT):
    _origin = "/".join(_url.split("/")[:3]) if "://" in _url else ""
    if _origin and _origin not in CORS_ALLOWED_ORIGINS:
        CORS_ALLOWED_ORIGINS.append(_origin)

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.AllowAny",
    ],
    "DEFAULT_SCHEMA_CLASS": "api.schema.AIDLAutoSchema",
}

# Swagger / OpenAPI — /api/docs/ (Swagger UI), /api/redoc/, /api/schema/
SPECTACULAR_SETTINGS = {
    "TITLE": "AIDL API",
    "DESCRIPTION": (
        "AIDL backend — website signup/login, signup-form locations, "
        "Microsoft Teams auth and the Teams admin app.\n\n"
        "Protected endpoints take `Authorization: Bearer <access_token>` "
        "from `/api/auth/signup/` or `/api/auth/signin/` — click **Authorize**."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SWAGGER_UI_SETTINGS": {"persistAuthorization": True},
}
# Each new website waitlist sign-up is emailed here (empty = BILLING_SALES_EMAIL; both empty = no email).
WAITLIST_NOTIFY_EMAIL = os.getenv("WAITLIST_NOTIFY_EMAIL", "")
# Each "Build my AI policy" request from the website is emailed here (policy_request_views.py).
POLICY_REQUEST_NOTIFY_EMAIL = os.getenv("POLICY_REQUEST_NOTIFY_EMAIL", "info@aidrivinglicence.ai")

# OpenAI (openai_ai.py), the company's paid API account: turns an uploaded AUP into the point
# cards (aup_upload.py). API data isn't used by OpenAI to train its models.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_TIMEOUT = int(os.getenv("OPENAI_TIMEOUT", "600"))  # seconds for one generation, retries included
OPENAI_MAX_TOKENS = int(os.getenv("OPENAI_MAX_TOKENS", "16000"))
# Empty: the model's default. Reasoning models (o-series, gpt-5) accept no other value.
OPENAI_TEMPERATURE = float(os.environ["OPENAI_TEMPERATURE"]) if os.getenv("OPENAI_TEMPERATURE") else None
# Uploaded AUPs: plans that may upload (comma-separated), file size, and how much text goes to the model.
AUP_UPLOAD_PLANS = {p.strip() for p in os.getenv("AUP_UPLOAD_PLANS", "basic,enterprise").split(",") if p.strip()}
AUP_UPLOAD_MAX_BYTES = int(os.getenv("AUP_UPLOAD_MAX_BYTES", str(10 * 1024 * 1024)))
AUP_UPLOAD_MAX_PAGES = int(os.getenv("AUP_UPLOAD_MAX_PAGES", "10"))
AUP_UPLOAD_MAX_CHARS = int(os.getenv("AUP_UPLOAD_MAX_CHARS", "120000"))
# Regulator card (regulators.py): show regulator entries that haven't been through AIDL's compliance review yet,
# marked DRAFT. For AIDL's own test workspaces only — leave off for customers.
REGULATORS_PREVIEW = os.getenv("REGULATORS_PREVIEW", "False").lower() in ("1", "true", "yes")

# Google Chat organization install. Individual sign-in uses openid, email and profile only.
GOOGLE_CHAT_CLIENT_ID = os.getenv("GOOGLE_CHAT_CLIENT_ID", "")
GOOGLE_CHAT_CLIENT_SECRET = os.getenv("GOOGLE_CHAT_CLIENT_SECRET", "")
GOOGLE_CHAT_REDIRECT_URI = os.getenv(
    "GOOGLE_CHAT_REDIRECT_URI",
    "https://aidl-backend.onrender.com/api/google-chat/auth/callback/",
)
GOOGLE_CHAT_SCOPES = os.getenv(
    "GOOGLE_CHAT_SCOPES",
    "openid email profile "
    "https://www.googleapis.com/auth/chat.spaces.readonly "
    "https://www.googleapis.com/auth/chat.spaces.create "
    "https://www.googleapis.com/auth/chat.messages.create",
)
GOOGLE_CHAT_SPACE_NAME = os.getenv("GOOGLE_CHAT_SPACE_NAME", "AIDL").strip() or "AIDL"
# Optional. When set, the Admin Center card is posted as the Chat app; otherwise as the admin.
GOOGLE_CHAT_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_CHAT_SERVICE_ACCOUNT_JSON", "")
GOOGLE_CHAT_SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_CHAT_SERVICE_ACCOUNT_FILE", "")
GOOGLE_CHAT_BOT_USER = os.getenv("GOOGLE_CHAT_BOT_USER", "")
