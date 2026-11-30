"""Standalone Django settings. Community accounts never share the operator database."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from django.core.management.utils import get_random_secret_key
from filelock import FileLock

from deepheart.bots.community_package import origin


STATE = Path(os.environ.get("DEEPHEART_COMMUNITY_STATE", Path.home() / ".local/state/deepheart-community"))
STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
with FileLock(str(STATE / "key.lock")):
    key_file = STATE / "secret.key"
    if not key_file.exists():
        with open(os.open(key_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(get_random_secret_key())
    SECRET_KEY = key_file.read_text().strip()

PUBLIC_ORIGIN = origin()
ALLOWED_HOSTS = [urlsplit(PUBLIC_ORIGIN).hostname]
SECURE_SSL_REDIRECT = PUBLIC_ORIGIN.startswith("https://")
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = SECURE_SSL_REDIRECT
SESSION_COOKIE_NAME = "dh_community_session"
CSRF_COOKIE_NAME = "dh_community_csrf"
SECURE_REFERRER_POLICY = "same-origin"
ROOT_URLCONF = "deepheart.entrypoints.community.urls"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
INSTALLED_APPS = ["django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions", "deepheart.entrypoints.community"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware", "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": STATE / "community.sqlite3",
                         "OPTIONS": {"timeout": 10, "transaction_mode": "IMMEDIATE"}}}
TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
              "OPTIONS": {"context_processors": ["django.template.context_processors.request",
                                                 "django.contrib.auth.context_processors.auth"]}}]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/mine/"
LOGOUT_REDIRECT_URL = "/"
LANGUAGE_CODE = "zh-hans"
USE_TZ = True
DATA_UPLOAD_MAX_MEMORY_SIZE = 4 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 12
DATA_UPLOAD_MAX_NUMBER_FILES = 1
