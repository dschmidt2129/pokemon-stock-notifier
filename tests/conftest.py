import os
import sys

# Ensure project root is on sys.path so tests can import top-level modules
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from config import EMAIL_ENV_KEYS, WEBHOOK_ENV_KEYS  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_from_real_settings_env(monkeypatch):
    """Hide the developer's real SMTP/webhook environment variables from every test.

    Real environment variables override .env values (by design), so without this a
    machine with e.g. SMTP_SERVER exported would leak into config-loading tests.
    Tests that need one set it explicitly with monkeypatch.setenv.
    """
    for key in EMAIL_ENV_KEYS + WEBHOOK_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _webhook_retry_waits_allowed():
    """main() stops webhook retry waits when it ends; start every test with them allowed."""
    from backends import allow_webhook_retry_waits

    allow_webhook_retry_waits()
    yield
    allow_webhook_retry_waits()
