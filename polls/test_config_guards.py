"""
Regression tests for the production configuration guard and static asset URLs.

* ``config.settings._production_config_problems()`` — with ``DEBUG`` off the
  app must refuse to boot into a deployment that would degrade silently:
  SQLite standing in for PostgreSQL (data lost on restart, broken under
  concurrent writes), a process-local throttle cache (per-worker counters),
  or console-only password-reset mail that never reaches users.
* ``config.settings._env_int()`` — integer environment variables
  (``DJANGO_EMAIL_PORT``, ``DJANGO_TRUSTED_PROXY_DEPTH``) must fail with an
  actionable ``ImproperlyConfigured`` naming the variable when a deploy sets
  a non-numeric value, instead of a bare ``ValueError`` traceback from deep
  inside settings import.
* ``STATIC_URL`` / ``MEDIA_URL`` must be server-absolute. A relative
  ``"static/"`` made ``{% static %}`` emit page-relative URLs, so on
  ``/<slug:slug>/`` the browser requested ``/<slug>/static/css/...`` and every
  asset on a poll page 404ed.

The guard itself runs at settings-import time (skipped for test runs and
``DJANGO_DEBUG=True``); these tests exercise its decision functions directly.
"""

import os
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from config.settings import _env_int, _production_config_problems

from .tests import make_poll


class EnvIntTests(TestCase):
    """_env_int(): integer env vars fail loudly and clearly on bad values."""

    PROBE = "PROBE_ENV_INT_NOT_A_REAL_SETTING"

    def test_unset_and_empty_fall_back_to_default(self):
        self.assertEqual(_env_int(self.PROBE, 7), 7)
        with patch.dict(os.environ, {self.PROBE: ""}):
            self.assertEqual(_env_int(self.PROBE, 7), 7)

    def test_numeric_values_parse(self):
        with patch.dict(os.environ, {self.PROBE: "12"}):
            self.assertEqual(_env_int(self.PROBE, 7), 12)
        with patch.dict(os.environ, {self.PROBE: "-3"}):
            self.assertEqual(_env_int(self.PROBE, 7), -3)

    def test_non_numeric_value_raises_improperly_configured_naming_the_var(self):
        with patch.dict(os.environ, {self.PROBE: "58O"}):  # letter O, not zero
            with self.assertRaises(ImproperlyConfigured) as ctx:
                _env_int(self.PROBE, 7)
        self.assertIn(self.PROBE, str(ctx.exception))
        self.assertIn("58O", str(ctx.exception))


class ProductionConfigGuardTests(TestCase):
    """Each branch of the fail-fast production guard, called directly."""

    GOOD = dict(
        db_engine="django.db.backends.postgresql",
        cache_backend="django_redis.cache.RedisCache",
        email_backend_set=True,
    )

    def test_fully_configured_production_passes(self):
        self.assertEqual(_production_config_problems(**self.GOOD), [])

    def test_unset_db_engine_reports_sqlite_fallback(self):
        problems = _production_config_problems(
            **{**self.GOOD, "db_engine": "django.db.backends.sqlite3"}
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("DJANGO_DB_ENGINE", problems[0])
        self.assertIn("sqlite", problems[0].lower())
        self.assertIn("PostgreSQL", problems[0])

    def test_unsupported_backend_reports_postgresql_requirement(self):
        problems = _production_config_problems(
            **{**self.GOOD, "db_engine": "django.db.backends.mysql"}
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("PostgreSQL", problems[0])
        self.assertIn("not a supported production backend", problems[0])

    def test_postgresql_engine_reports_no_database_problem(self):
        problems = _production_config_problems(**self.GOOD)
        self.assertTrue(all("DATABASE" not in p for p in problems))

    def test_process_local_cache_backends_reported(self):
        for backend in (
            "django.core.cache.backends.locmem.LocMemCache",
            "django.core.cache.backends.dummy.DummyCache",
        ):
            problems = _production_config_problems(
                **{**self.GOOD, "cache_backend": backend}
            )
            self.assertEqual(len(problems), 1, backend)
            self.assertIn("DJANGO_CACHE_BACKEND", problems[0])

    def test_shared_cache_backend_reports_no_cache_problem(self):
        problems = _production_config_problems(
            **{
                **self.GOOD,
                "cache_backend": (
                    "django.core.cache.backends.memcached.PyMemcacheCache"
                ),
            }
        )
        self.assertTrue(all("CACHE" not in p for p in problems))

    def test_unset_email_backend_reported(self):
        problems = _production_config_problems(
            **{**self.GOOD, "email_backend_set": False}
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("DJANGO_EMAIL_BACKEND", problems[0])

    def test_worst_case_lists_every_problem(self):
        problems = _production_config_problems(
            db_engine="django.db.backends.sqlite3",
            cache_backend="django.core.cache.backends.locmem.LocMemCache",
            email_backend_set=False,
        )
        self.assertEqual(len(problems), 3)
        self.assertIn("DATABASE:", problems[0])
        self.assertIn("CACHE:", problems[1])
        self.assertIn("EMAIL:", problems[2])


class StaticAssetUrlTests(TestCase):
    """
    ``{% static %}`` must emit server-absolute asset URLs on every route depth:
    home, poll detail and widget pages reference the stylesheets/scripts, and a
    page-relative ``static/...`` would 404 them on nested routes.
    """

    def _assert_absolute_assets(self, url, expected_fragment):
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn(expected_fragment, html)
        self.assertNotRegex(html, r'(?:href|src)="static/')

    def test_static_url_is_server_absolute(self):
        self.assertEqual(settings.STATIC_URL, "/static/")

    def test_media_url_is_server_absolute(self):
        self.assertEqual(settings.MEDIA_URL, "/media/")

    def test_home_page_assets_are_server_absolute(self):
        self._assert_absolute_assets("/", "/static/vendor/three.min.js")

    def test_detail_page_assets_are_server_absolute_on_nested_route(self):
        poll = make_poll(title="Asset probe", n_choices=2)
        self._assert_absolute_assets(
            f"/{poll.slug}/", "/static/css/premium3d.css"
        )

    def test_widget_page_assets_are_server_absolute_on_nested_route(self):
        poll = make_poll(title="Widget asset probe", n_choices=2)
        self._assert_absolute_assets(
            f"/{poll.slug}/widget/", "/static/css/premium3d.css"
        )
