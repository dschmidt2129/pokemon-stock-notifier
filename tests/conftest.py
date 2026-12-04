import os
import sys
from unittest.mock import MagicMock

# Ensure project root is on sys.path so tests can import top-level modules
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Stub out playwright so tests can import checker.py without the package installed.
# All Playwright interactions in tests are mocked at the get_target_cart_button level,
# so the real playwright library is never needed during the test run.
if "playwright" not in sys.modules:
    _pw = MagicMock()
    # checker.py lists playwright.async_api.Error in `except (...)` clauses. A MagicMock
    # there makes Python raise TypeError ("catching classes that do not inherit from
    # BaseException is not allowed") whenever an exception reaches the clause, so the
    # stub must provide a real exception class for error paths to be testable.
    _pw.Error = type("Error", (Exception,), {"__module__": "playwright.async_api"})
    sys.modules["playwright"] = _pw
    sys.modules["playwright.sync_api"] = _pw
    sys.modules["playwright.async_api"] = _pw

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
