"""
Django settings for the Community Voting & Polling App.

This project demonstrates Django Templates + HTMX patterns:
  * HTMX live polling for vote counts
  * select_for_update() for race-free vote increments
  * Django signing framework for tamper-proof anonymous tokens
  * django-autoslug for slug auto-generation
  * Custom template tags for percentage bars
  * Content Security Policy middleware
"""

import os
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# --- Security -------------------------------------------------------------
# SECURITY WARNING: don't run with debug turned on in production!
# DEBUG defaults to False so a deploy that forgets DJANGO_DEBUG fails SAFE
# (no debug pages, Secure cookies, HTTPS redirect) instead of failing open.
# For local development export DJANGO_DEBUG=True (see README "Installation").
DEBUG = os.environ.get("DJANGO_DEBUG", "False").lower() in ("true", "1", "yes")

# The committed dev fallback key is used ONLY while DEBUG is on. Password-reset
# tokens and anonymous voter tokens are signed with SECRET_KEY, so production
# (DEBUG off) refuses to start without a real DJANGO_SECRET_KEY in the
# environment — a publicly committed fallback would let anyone forge them.
#
# A test run ("manage.py test") instead gets an ephemeral signing key and must
# not inherit the production transport-security block below — the test client
# speaks plain HTTP and every request would otherwise 301 to https://. The same
# IS_TEST_RUN flag exempts the production configuration guard (database /
# cache / email) near the bottom of this file, so ``manage.py test`` keeps
# running on the zero-config SQLite/LocMem dev setup.
IS_TEST_RUN = "test" in sys.argv

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "django-insecure-ffn#q=45rh&tw%7e6wpwru)ac1&9gf3qlvs4_q3_wbl7!z$ahg"
    elif IS_TEST_RUN:
        SECRET_KEY = "django-insecure-test-only-ephemeral-signing-key"
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set in the environment when DEBUG is off. "
            "For local development, export DJANGO_DEBUG=True instead."
        )

# In production set DJANGO_ALLOWED_HOSTS to the real hostnames (comma-separated).
# Avoid "*" — it disables Django's Host header validation.
ALLOWED_HOSTS = os.environ.get(
    "DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,0.0.0.0"
).split(",")

# Production-only transport security. These only take effect when DEBUG=False
# (and never during a test run — see IS_TEST_RUN above), so local dev over
# plain HTTP keeps working when DJANGO_DEBUG=True, while a deploy with
# DJANGO_DEBUG unset (failsafe default False) automatically gets HSTS, HTTPS
# redirect and Secure cookies.
if not DEBUG and not IS_TEST_RUN:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 30  # 30 days
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


def _env_int(name: str, default: int) -> int:
    """
    Read an integer environment variable, or ``default`` when it is unset or
    empty. A non-numeric value raises ``ImproperlyConfigured`` naming the
    variable, so a typo like ``DJANGO_EMAIL_PORT=58O`` fails with an
    actionable message instead of a bare ``ValueError`` traceback buried in
    settings import.
    """
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ImproperlyConfigured(
            "%s must be an integer, got %r." % (name, raw)
        ) from None


# --- Reverse proxy / client IP resolution ---------------------------------
# How many trusted reverse proxies (nginx, Caddy, a cloud load balancer) sit
# in front of Django. 0 = direct connections (the dev-server default):
# polls.throttling.client_ip() then uses REMOTE_ADDR, which the client cannot
# spoof. Behind proxies REMOTE_ADDR is the proxy's address, so without this
# every visitor shares one IP and the per-IP vote throttle / anonymous-ballot
# cap would lump them all together — or trip for an entire office NAT.
#
#   DJANGO_TRUSTED_PROXY_DEPTH  — number of trusted proxies in the chain.
#   DJANGO_TRUSTED_PROXY_HEADER — META key carrying the client chain. Default
#                                 HTTP_X_FORWARDED_FOR (the de-facto standard,
#                                 appended one entry per hop). A single-address
#                                 header such as HTTP_X_REAL_IP (nginx) also
#                                 works, with depth=1.
#
# Anti-spoofing: the client address is read from the entry `depth` places from
# the RIGHT of the chain — the position the outermost trusted proxy appended —
# never from the left, where a client can inject anything. Missing/malformed
# values fail closed to REMOTE_ADDR. Count ONLY proxies you control: setting
# the depth higher than the real chain would shift the selection into the
# client-chosen part of the header. Mirrors the trust model of
# SECURE_PROXY_SSL_HEADER above.
TRUSTED_PROXY_DEPTH = _env_int("DJANGO_TRUSTED_PROXY_DEPTH", 0)
TRUSTED_PROXY_HEADER = os.environ.get(
    "DJANGO_TRUSTED_PROXY_HEADER", "HTTP_X_FORWARDED_FOR"
)


# --- Applications ---------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "autoslug",
    # Local
    "polls",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Local: Content Security Policy header injection
    "polls.middleware.ContentSecurityPolicyMiddleware",
]

ROOT_URLCONF = "config.urls"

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
                "polls.context_processors.poll_settings",
                "polls.context_processors.csp_nonce",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


# --- Database -------------------------------------------------------------
# SQLite for local dev (zero config). For production set the DJANGO_DB_*
# variables to point at PostgreSQL (psycopg required):
#   DJANGO_DB_ENGINE=django.db.backends.postgresql
#   DJANGO_DB_NAME=polls  DJANGO_DB_USER=polls  DJANGO_DB_PASSWORD=...
#   DJANGO_DB_HOST=...  DJANGO_DB_PORT=5432
# PostgreSQL is the only production backend whose migrations, partial unique
# constraints, and select_for_update() row locks have been designed for (MySQL
# is NOT verified — see README).
if os.environ.get("DJANGO_DB_ENGINE"):
    DATABASES = {
        "default": {
            "ENGINE": os.environ["DJANGO_DB_ENGINE"],
            "NAME": os.environ.get("DJANGO_DB_NAME", ""),
            "USER": os.environ.get("DJANGO_DB_USER", ""),
            "PASSWORD": os.environ.get("DJANGO_DB_PASSWORD", ""),
            "HOST": os.environ.get("DJANGO_DB_HOST", ""),
            "PORT": os.environ.get("DJANGO_DB_PORT", ""),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }


# --- Email ----------------------------------------------------------------
# Used by django.contrib.auth's password-reset flow. Dev logs to the console;
# production should point DJANGO_EMAIL_BACKEND at SMTP via the variables below.
EMAIL_BACKEND = os.environ.get(
    "DJANGO_EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend",
)
EMAIL_HOST = os.environ.get("DJANGO_EMAIL_HOST", "")
EMAIL_PORT = _env_int("DJANGO_EMAIL_PORT", 587)
EMAIL_HOST_USER = os.environ.get("DJANGO_EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("DJANGO_EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("DJANGO_EMAIL_USE_TLS", "true").lower() in ("true", "1", "yes")
DEFAULT_FROM_EMAIL = os.environ.get("DJANGO_DEFAULT_FROM_EMAIL", "noreply@localhost")


# --- Cache ----------------------------------------------------------------
# Used by the vote-attempt throttle (see polls/throttling.py). In production
# set DJANGO_CACHE_BACKEND to a shared backend (memcached or Redis) and
# DJANGO_CACHE_LOCATION to its address, so the throttle counter is consistent
# across workers. LocMemCache (the default) is per-process and dev-only — the
# production configuration guard below refuses to start with it when DEBUG is
# off, because each gunicorn/uwsgi worker would keep a separate counter and
# the per-IP brake would silently under-count.
CACHES = {
    "default": {
        "BACKEND": os.environ.get(
            "DJANGO_CACHE_BACKEND",
            "django.core.cache.backends.locmem.LocMemCache",
        ),
        "LOCATION": os.environ.get("DJANGO_CACHE_LOCATION", "polls-throttle-v1"),
    }
}


def _production_config_problems(*, db_engine, cache_backend, email_backend_set):
    """
    Return the reasons this deployment is not production-safe, one human-
    readable string each; an empty list means every component that would
    otherwise *silently* degrade (database, throttle cache, password-reset
    mail) has been configured explicitly. A pure function of its arguments so
    tests can exercise each branch without reloading this module.

    Philosophy: DEBUG already defaults to False so a deploy that forgets
    DJANGO_DEBUG fails SAFE. The same fail-loud standard applies here — a
    deployment that looks healthy must not be quietly running on SQLite,
    per-worker caches, or a console-email backend.
    """
    problems = []

    if "postgresql" not in db_engine:
        problems.append(
            "DATABASE: %s. Production requires PostgreSQL — the only backend "
            "whose migrations, partial unique constraints and "
            "select_for_update() row locks the app is designed and tested "
            "against (see README). Set DJANGO_DB_ENGINE=django.db.backends.postgresql "
            "plus DJANGO_DB_NAME, DJANGO_DB_USER, DJANGO_DB_PASSWORD, "
            "DJANGO_DB_HOST and DJANGO_DB_PORT." % (
                "DJANGO_DB_ENGINE is unset, so the app would silently fall "
                "back to the local SQLite file db.sqlite3 — data is lost on "
                "container restart (ephemeral filesystems) and concurrent "
                "writes serialize or fail"
                if "sqlite" in db_engine
                else "'%s' is not a supported production backend" % db_engine
            )
        )

    if "locmem" in cache_backend or "dummy" in cache_backend:
        problems.append(
            "CACHE: %s is process-local. With multiple workers each worker "
            "keeps its own vote-attempt counter and the per-IP throttle "
            "under-counts by a factor of the worker count. Set "
            "DJANGO_CACHE_BACKEND to a shared backend, e.g. "
            "django_redis.cache.RedisCache with DJANGO_CACHE_LOCATION=redis://... "
            "or django.core.cache.backends.memcached.PyMemcacheCache with "
            "DJANGO_CACHE_LOCATION=host:11211." % cache_backend
        )

    if not email_backend_set:
        problems.append(
            "EMAIL: DJANGO_EMAIL_BACKEND is unset, so password-reset mail "
            "would silently be written to the server console and never "
            "delivered. Set DJANGO_EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend "
            "plus DJANGO_EMAIL_HOST/PORT/USER/PASSWORD/USE_TLS — or, to "
            "acknowledge a mail-less deployment on purpose, set "
            "DJANGO_EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend "
            "explicitly."
        )

    return problems


# Fail startup in production rather than degrading silently: a deployment with
# DEBUG off (the failsafe default) must not come up on SQLite, on a per-worker
# cache, or without an explicit email decision. Test runs and local dev
# (DJANGO_DEBUG=True) are exempt.
if not DEBUG and not IS_TEST_RUN:
    _PRODUCTION_PROBLEMS = _production_config_problems(
        db_engine=DATABASES["default"]["ENGINE"],
        cache_backend=CACHES["default"]["BACKEND"],
        email_backend_set=bool(os.environ.get("DJANGO_EMAIL_BACKEND")),
    )
    if _PRODUCTION_PROBLEMS:
        raise ImproperlyConfigured(
            "Refusing to start: production configuration is incomplete "
            "(DEBUG is off). Fix the following — or run local development "
            "with DJANGO_DEBUG=True:\n  - "
            + "\n  - ".join(_PRODUCTION_PROBLEMS)
        )


# --- Password validation --------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# --- Internationalization -------------------------------------------------
LANGUAGE_CODE = "en-us"
# The create-poll form's datetime-local field is interpreted in this zone, so
# a user typing 17:00 gets a poll that closes at 17:00 local time (PKT, UTC+5)
# — not at 17:00 UTC, which would close it five hours later than intended.
TIME_ZONE = "Asia/Karachi"
USE_I18N = True
USE_TZ = True


# --- Static & media files -------------------------------------------------
# Both URLs MUST be server-absolute (leading slash). With a relative value,
# ``{% static 'css/premium3d.css' %}`` emits ``static/css/premium3d.css``,
# which the browser resolves against the CURRENT page URL — on /<slug:slug>/
# that becomes /<slug>/static/css/... and every stylesheet/script on a poll
# page 404s. The leading slash pins them to /static/ (and /media/) whatever
# the route depth.
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"


# --- Default primary key field --------------------------------------------
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# --- Auth redirects -------------------------------------------------------
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "polls:home"
LOGOUT_REDIRECT_URL = "polls:home"


# --- Clickjacking ---------------------------------------------------------
# Allow the widget view to be embedded in iframes. We override this per-view
# via the CSP middleware (frame-ancestors) for everything except the widget.
X_FRAME_OPTIONS = "DENY"


# --- Content Security Policy ----------------------------------------------
# A strict baseline CSP. The widget view relaxes frame-ancestors so the poll
# can be embedded on other sites; everything else denies being framed.
#
# Everything loads from this origin: Tailwind is compiled locally
# (static/css/tailwind.min.css — see tailwind.config.js) and HTMX is vendored
# (static/vendor/htmx.min.js), so script-src needs no third-party hosts. There
# are no inline styles anywhere (bar widths use the generated .pct-N utilities
# in premium3d.css), so style-src needs no 'unsafe-inline' and keeps only the
# Google Fonts stylesheet host. img-src keeps only 'self' + data: (the select
# arrow's SVG data-URI) — every rendered <img> is the app's own QR endpoint,
# so no blanket https: host is needed. font-src only needs fonts.gstatic.com,
# which serves the actual .woff2 files; the fonts.googleapis.com stylesheet
# itself is covered by style-src. script-src keeps the documented dev-
# convenience 'unsafe-inline' — the middleware strips it from the emitted
# header whenever DEBUG is off, so production inline scripts are governed by
# the per-request nonce alone.
CSP_DEFAULT_SRC = ("'self'",)
CSP_SCRIPT_SRC = (
    "'self'",
    "'unsafe-inline'",               # dev convenience; stripped in production
)
CSP_STYLE_SRC = (
    "'self'",
    "https://fonts.googleapis.com",  # Google Fonts CSS stylesheet
)
CSP_IMG_SRC = (
    "'self'",
    "data:",  # the select-arrow SVG background-image in premium3d.css
)
CSP_FONT_SRC = ("'self'", "https://fonts.gstatic.com")
CSP_CONNECT_SRC = ("'self'",)
CSP_FRAME_ANCESTORS = ("'none'",)   # default: nobody may frame us
CSP_BASE_URI = ("'none'",)
CSP_FORM_ACTION = ("'self'",)


# --- Poll app settings ----------------------------------------------------
POLL_SETTINGS = {
    # Live-update polling interval for the HTMX results partial (seconds).
    "HTMX_POLL_INTERVAL_SECONDS": 3,
    # Token max age for anonymous voting signatures (seconds; 7 days). The
    # signature is timestamped: after this window it no longer verifies, the
    # voter cookie (capped at the same lifetime below) has expired with it,
    # and a returning visitor is treated as a brand-new browser — meaning they
    # CAN vote again on a long-running poll. That is the intended model:
    # anonymous voting is time-limited browser identity, not proof of
    # personhood (documented in polls/signing.py, the create-poll help text,
    # the on-page notice and the README). For a strict one-vote-per-person
    # guarantee, use the authenticated voting mode.
    "ANON_TOKEN_MAX_AGE": 60 * 60 * 24 * 7,
    # Random ID length embedded in the anonymous token.
    "ANON_TOKEN_ID_LENGTH": 16,
    # Anonymous voter cookie lifetime (seconds). MUST be <= ANON_TOKEN_MAX_AGE
    # so the cookie expires no later than the signed token inside it. If the
    # cookie outlived the token, a visitor whose token had expired (but whose
    # cookie had not) would be minted a fresh token and could vote again
    # within the cookie's life — defeating one-vote-per-browser.
    "ANON_COOKIE_MAX_AGE": 60 * 60 * 24 * 7,
    # Lightweight vote-attempt throttle (per IP + poll). This is an abuse brake
    # only; the real one-vote-per-token guarantee comes from the signed token
    # plus the unique_ballot_per_token database constraint. Production should
    # configure a shared cache backend (memcached/Redis) so the counter is
    # consistent across workers; LocMemCache (the dev default) is per-process.
    "VOTE_THROTTLE_WINDOW_SECONDS": 60,
    "VOTE_THROTTLE_MAX_ATTEMPTS": 10,
    # Cap on *successful* anonymous ballots from one IP on one poll per
    # rolling 24h window (enforced in Poll.cast_vote). Closes the cookie-less
    # bypass where each request mints a fresh token and records a ballot.
    "ANON_IP_BALLOT_LIMIT_PER_DAY": 3,
}
