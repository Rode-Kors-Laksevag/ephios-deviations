import os
from contextlib import contextmanager

import pytest
from django.test import TestCase, override_settings
from django.utils import translation
from dynamic_preferences.registries import global_preferences_registry

# Ensure stock ephios.settings can boot cleanly under pytest even when run directly.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ephios.settings")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("LANGUAGE_CODE", "en")
os.environ.setdefault("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
os.environ.setdefault("SITE_URL", "http://localhost:8000")
os.environ.setdefault("ADMINS", "Admin <admin@example.com>")
os.environ.setdefault("EMAIL_URL", "locmem://")
os.environ.setdefault("DEFAULT_FROM_EMAIL", "noreply@example.com")
os.environ.setdefault("SERVER_EMAIL", "server@example.com")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

PLUGIN_MODULE = "ephios_deviations"


@contextmanager
def only_plugins(*modules):
    preferences = global_preferences_registry.manager()
    before = preferences["general__enabled_plugins"]
    preferences["general__enabled_plugins"] = list(modules)
    try:
        yield
    finally:
        preferences["general__enabled_plugins"] = before


def enable_deviations_plugin():
    preferences = global_preferences_registry.manager()
    before = list(preferences["general__enabled_plugins"])
    if PLUGIN_MODULE not in before:
        preferences["general__enabled_plugins"] = [*before, PLUGIN_MODULE]
    return before


@pytest.fixture(autouse=True)
def _enable_plugin_for_db_tests(request):
    if "db" in request.fixturenames or "transactional_db" in request.fixturenames:
        preferences = global_preferences_registry.manager()
        before = enable_deviations_plugin()
        yield
        preferences["general__enabled_plugins"] = before
    else:
        yield


@override_settings(
    SECURE_SSL_REDIRECT=False,
    ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    LANGUAGE_CODE="en",
    COMPRESS_ENABLED=False,
    COMPRESS_PRECOMPILERS=(),
)
class DeviationTestCase(TestCase):
    def setUp(self):
        super().setUp()
        lang = translation.override("en")
        lang.__enter__()
        self.addCleanup(lang.__exit__, None, None, None)
        preferences = global_preferences_registry.manager()
        before = enable_deviations_plugin()
        self.addCleanup(preferences.__setitem__, "general__enabled_plugins", before)
