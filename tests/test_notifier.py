import asyncio
import os
import threading
import time as time_module
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import notifier
from checker import BrowserUnavailableError, StockResult, StockStatus
from config import (
    ConfigError,
    build_product_list,
    load_config,
    parse_dotenv_line,
    validate_config,
)
from notifier import (
    alert_retry_delay,
    apply_logging_config,
    blocked_pause_seconds,
    cli,
    desktop_summary,
    jittered_interval,
    main,
    next_stock_state,
    parse_args,
    render_email_body,
    rotated,
    run_round,
    send_alerts,
    send_test_alert,
    should_alert,
)
from state import StateLock, StateLockedError

IN, OUT, UNKNOWN, BLOCKED = (
    StockStatus.IN_STOCK, StockStatus.OUT_OF_STOCK, StockStatus.UNKNOWN, StockStatus.BLOCKED,
)


# --- alert decision -------------------------------------------------------------------

@pytest.mark.parametrize(
    "status, was_in_stock, last_alert, now, cooldown, expected",
    [
        (IN, False, 0, 100, 300, True),       # change to in stock: alert immediately
        (IN, False, 90, 100, 300, True),      # ...even inside the cooldown
        (IN, True, 0, 100, 300, False),       # still in stock, cooldown not over
        (IN, True, 0, 300, 300, True),        # still in stock, cooldown over: repeat
        (IN, True, 0, 10_000, 0, False),      # cooldown 0: never repeat
        (OUT, False, 0, 100, 300, False),
        (UNKNOWN, False, 0, 100, 300, False),
        (BLOCKED, False, 0, 100, 300, False),
    ],
)
def test_should_alert(status, was_in_stock, last_alert, now, cooldown, expected):
    assert should_alert(status, was_in_stock, last_alert, now, cooldown) is expected


@pytest.mark.parametrize(
    "status, was_in_stock, expected",
    [
        (IN, False, True),
        (OUT, True, False),
        (UNKNOWN, True, True),   # unknown keeps the remembered state
        (BLOCKED, False, False),
    ],
)
def test_next_stock_state(status, was_in_stock, expected):
    assert next_stock_state(status, was_in_stock) is expected


def test_rotated_starts_at_a_different_product_each_round():
    items = ["a", "b", "c"]
    assert [rotated(items, n)[0] for n in range(4)] == ["a", "b", "c", "a"]
    assert sorted(rotated(items, 5)) == items
    assert rotated([], 3) == []


# --- round execution -------------------------------------------------------------------

async def test_run_round_cancels_and_names_unfinished_checks(caplog):
    products = [{"name": "Fast", "url": "f"}, {"name": "Hung", "url": "h"}]
    cancelled = []

    async def check_one(product):
        if product["name"] == "Hung":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(product["name"])
                raise
        return product, "ok", None

    with caplog.at_level("WARNING"):
        results = await run_round(products, check_one, timeout=0.05)

    assert results == [(products[0], "ok", None)]
    assert cancelled == ["Hung"]
    assert "Hung" in caplog.text and "Fast" not in caplog.text


async def test_send_alerts_does_not_wait_for_desktop_notification():
    release_desktop = threading.Event()

    def slow_desktop(title, message):  # plyer blocks for the notification's display time
        release_desktop.wait(5)

    with patch("notifier.notify_desktop", side_effect=slow_desktop), \
         patch("notifier.notify_webhook", MagicMock(return_value=True)) as webhook:
        await asyncio.wait_for(
            send_alerts(name="ETB", url="u", details="d", desktop=True, webhook_url="https://hook"),
            timeout=2,
        )
    webhook.assert_called_once()  # Discord went out without waiting for the desktop popup
    release_desktop.set()


async def test_desktop_notifications_run_on_their_own_thread_pool():
    thread_names = []
    with patch("notifier.notify_desktop", side_effect=lambda t, m: thread_names.append(threading.current_thread().name)):
        await send_alerts(name="ETB", url="u", details="d", desktop=True)
        await asyncio.gather(*notifier._background_tasks)
    assert thread_names and thread_names[0].startswith("desktop-notify")


async def test_burst_of_slow_desktop_popups_does_not_delay_webhooks():
    release = threading.Event()
    with patch("notifier.notify_desktop", side_effect=lambda t, m: release.wait(5)), \
         patch("notifier.notify_webhook", MagicMock(return_value=True)) as webhook:
        # More simultaneous popups than the shared default pool usually has threads.
        burst = 40
        for i in range(burst):
            await asyncio.wait_for(
                send_alerts(name=f"P{i}", url="u", details="d", desktop=True, webhook_url="https://hook"),
                timeout=2,
            )
        assert webhook.call_count == burst
        release.set()
    notifier._shutdown_desktop_notifications()


async def test_shutdown_drops_queued_popups_and_allows_a_fresh_pool():
    started = []
    release = threading.Event()

    def popup(title, message):
        started.append(title)
        release.wait(5)

    with patch("notifier.notify_desktop", side_effect=popup):
        for i in range(5):
            await send_alerts(name=f"P{i}", url="u", details="d", desktop=True)
        await asyncio.sleep(0.1)
        notifier._shutdown_desktop_notifications()
        release.set()
        await asyncio.gather(*notifier._background_tasks, return_exceptions=True)

    assert len(started) == 2  # the 2 in progress finished; the 3 queued were dropped
    assert notifier._get_desktop_executor() is not None  # a later run gets a new pool
    notifier._shutdown_desktop_notifications()


# --- main loop ---------------------------------------------------------------------------

class _StopLoop(Exception):
    pass


def _temp_instance_lock(lock_name=None):
    """Point the no-state-file instance lock at ``lock_name`` or a fresh temp folder,
    never the project folder (so the tests run even while a real notifier is running)."""
    import tempfile

    return patch(
        "notifier.INSTANCE_LOCK_NAME", lock_name or os.path.join(tempfile.mkdtemp(), "notifier")
    )


async def _run_main(
    cfg, statuses, times, rounds, alert_error=None, alert_results=None, lock_name=None,
    seconds_per_round=0,
):
    """Run notifier.main() for ``rounds`` rounds with a fake checker.

    ``statuses`` maps product URL to the list of results per round (a StockStatus, or an
    Exception instance to raise). Returns (send_alerts mock, fake checker).
    """
    per_url = {_url(key): iter(items) for key, items in statuses.items()}

    async def check(url, **kwargs):
        outcome = next(per_url[url])
        if isinstance(outcome, Exception):
            raise outcome
        return StockResult(outcome, f"{outcome.value} details")

    checker = MagicMock(check=AsyncMock(side_effect=check), aclose=AsyncMock(), start=AsyncMock())
    rounds_done = 0

    # time.time is one function shared by every module (notifier, state, ...), so the
    # fake clock hands out ``times`` in order and then keeps returning the last one.
    remaining_times = list(times)

    def clock():
        return remaining_times.pop(0) if len(remaining_times) > 1 else remaining_times[0]

    async def fake_sleep(seconds):
        nonlocal rounds_done
        rounds_done += 1
        if rounds_done >= rounds:
            raise _StopLoop

    with patch("notifier.load_config", return_value=cfg), \
         patch("notifier.Checker", return_value=checker), \
         patch("notifier.install_log_redaction"), \
         patch("notifier.apply_logging_config"), \
         _temp_instance_lock(lock_name), \
         patch(
             "notifier.send_alerts",
             AsyncMock(side_effect=alert_error or (list(alert_results) if alert_results else None),
                       return_value=True),
         ) as alerts, \
         patch("notifier.time.time", side_effect=clock), \
         patch("notifier._monotonic", side_effect=lambda: rounds_done * seconds_per_round), \
         patch("notifier.asyncio.sleep", side_effect=fake_sleep):
        with pytest.raises(_StopLoop):
            await main()
    return alerts, checker


def _url(key):
    """A valid product URL for the short test key ``key`` ("a", "good", ...).

    Not a Target URL: Target products go to the stock API checker, and these tests
    drive the main loop through the (faked) browser checker.
    """
    return f"https://shop.example.com/p/{key}"


# A Target product URL that passes validation, and a config with the store id that
# Target products need.
TARGET_URL = "https://www.target.com/p/x/-/A-1"


def _with_store(cfg):
    return {"target_store_id": 1972, **cfg}


def _cfg(*keys, cooldown_minutes=1, state_file=""):
    return {
        "products": [{"name": f"P-{key}", "url": _url(key)} for key in keys],
        "stock_notification_cooldown_minutes": cooldown_minutes,
        "notify_desktop": False,
        "state_file": state_file,  # "" = don't persist (never write into the repo)
    }


async def test_main_restart_does_not_realert_within_cooldown(tmp_path):
    state_file = str(tmp_path / "stock_state.json")
    cfg = _cfg("a", cooldown_minutes=5, state_file=state_file)

    # First run: product comes into stock -> one alert, state saved.
    alerts, _ = await _run_main(cfg, {"a": [IN]}, [1000], rounds=1)
    assert alerts.await_count == 1

    # Restart 2 minutes later, still in stock: inside the cooldown, so no new alert.
    alerts, _ = await _run_main(cfg, {"a": [IN]}, [1120], rounds=1)
    assert alerts.await_count == 0

    # Restart after the cooldown, still in stock: the normal repeat alert.
    alerts, _ = await _run_main(cfg, {"a": [IN]}, [1400], rounds=1)
    assert alerts.await_count == 1


async def test_main_restart_alerts_when_product_was_out_of_stock(tmp_path):
    state_file = str(tmp_path / "stock_state.json")
    cfg = _cfg("a", cooldown_minutes=5, state_file=state_file)
    await _run_main(cfg, {"a": [IN, OUT]}, [1000, 1010], rounds=2)

    # Restocked while the notifier was down: alert straight away.
    alerts, _ = await _run_main(cfg, {"a": [IN]}, [1050], rounds=1)
    assert alerts.await_count == 1


async def test_main_alerts_on_change_cooldown_and_restock():
    # round:  1    2    3    4    5        6    7    8
    statuses = [OUT, IN, IN, IN, UNKNOWN, IN, OUT, IN]
    times = [0, 100, 130, 200, 210, 215, 220, 225]
    alerts, checker = await _run_main(_cfg("a"), {"a": statuses}, times, rounds=8)

    # r2: became in stock; r3: inside the 60s cooldown; r4: cooldown over (repeat);
    # r5: unknown keeps "in stock"; r6: still inside cooldown; r8: restock after
    # out-of-stock alerts immediately even within the cooldown.
    assert alerts.await_count == 3
    checker.aclose.assert_awaited_once()


async def test_main_cooldown_zero_alerts_only_once_per_restock():
    alerts, _ = await _run_main(
        _cfg("a", cooldown_minutes=0), {"a": [IN, IN, IN]}, [0, 1000, 2000], rounds=3
    )
    assert alerts.await_count == 1


async def test_main_one_failing_product_does_not_stop_others():
    alerts, _ = await _run_main(
        _cfg("bad", "good"),
        {"bad": [RuntimeError("boom")], "good": [IN]},
        [0],
        rounds=1,
    )
    alerts.assert_awaited_once()
    assert alerts.await_args.kwargs["name"] == "P-good"


async def test_main_retries_undelivered_alert_even_with_cooldown_zero():
    # Round 1: delivery fails (e.g. network down). Round 2: retried and delivered.
    # Round 3: still in stock with cooldown 0, so no further alert.
    cfg = _cfg("a", cooldown_minutes=0)
    alerts, _ = await _run_main(
        cfg, {"a": [IN, IN, IN]}, [0, 60, 120], rounds=3, alert_results=[False, True]
    )
    assert alerts.await_count == 2


async def test_main_undelivered_alert_is_not_saved_as_alerted(tmp_path):
    state_file = str(tmp_path / "stock_state.json")
    cfg = _cfg("a", cooldown_minutes=0, state_file=state_file)
    await _run_main(cfg, {"a": [IN]}, [100], rounds=1, alert_results=[False])

    # After a restart, the never-delivered alert is sent.
    alerts, _ = await _run_main(cfg, {"a": [IN]}, [200], rounds=1)
    assert alerts.await_count == 1


async def test_main_failed_alert_does_not_stop_the_loop():
    # Every alert raises; the loop must keep going and alert again on the next restock.
    alerts, _ = await _run_main(
        _cfg("a"), {"a": [IN, OUT, IN]}, [0, 1, 2], rounds=3,
        alert_error=RuntimeError("smtp down"),
    )
    assert alerts.await_count == 2


def test_alert_retry_delay_doubles_and_is_capped():
    assert alert_retry_delay(0) == 0
    assert [alert_retry_delay(n) for n in range(1, 7)] == [60, 120, 240, 480, 960, 1800]
    assert alert_retry_delay(50) == 1800


async def test_main_backs_off_retries_of_a_broken_alert_channel():
    # Every delivery fails. Attempt 1 at t=0 (next try 60s later), skipped at t=30,
    # attempt 2 at t=60 (next try 120s later, t=180), skipped at t=90, attempt 3 at t=180.
    alerts, _ = await _run_main(
        _cfg("a", cooldown_minutes=0), {"a": [IN] * 5}, [0, 30, 60, 90, 180], rounds=5,
        alert_results=[False, False, False],
    )
    assert alerts.await_count == 3


async def test_main_out_of_stock_resets_alert_back_off():
    # The failed alert at t=0 sets a 60s back-off, but the product goes out of stock and
    # restocks at t=20: that's a new restock, alerted straight away.
    alerts, _ = await _run_main(
        _cfg("a", cooldown_minutes=0), {"a": [IN, OUT, IN]}, [0, 10, 20], rounds=3,
        alert_results=[False, True],
    )
    assert alerts.await_count == 2

EMAIL_CFG ={"smtp_server": "smtp.example.com", "from": "a@x.com", "to": "b@x.com"}


async def _send(webhook_ok, *, webhook_url="https://discord.example/hook", email_enabled=True):
    with patch("notifier.notify_webhook", MagicMock(return_value=webhook_ok)) as webhook, \
         patch("notifier.notify_email", MagicMock(return_value=True)) as email, \
         patch("notifier.notify_desktop", MagicMock()):
        await send_alerts(
            name="ETB", url="https://t.co/x", details="Found button",
            webhook_url=webhook_url, email_cfg=EMAIL_CFG, email_enabled=email_enabled,
        )
    return webhook, email


async def test_send_alerts_uses_discord_by_default_and_skips_email_on_success():
    webhook, email = await _send(webhook_ok=True)
    payload = webhook.call_args.args[1]
    assert "content" in payload  # Discord format
    email.assert_not_called()


async def test_send_alerts_falls_back_to_email_when_webhook_fails():
    webhook, email = await _send(webhook_ok=False)
    webhook.assert_called_once()
    email.assert_called_once()


async def test_send_alerts_emails_when_no_webhook_configured():
    webhook, email = await _send(webhook_ok=None, webhook_url="")
    webhook.assert_not_called()
    email.assert_called_once()


async def test_send_alerts_webhook_failure_without_email_does_not_raise():
    webhook, email = await _send(webhook_ok=False, email_enabled=False)
    email.assert_not_called()


async def _delivered(*, webhook_ok=None, email_ok=None, webhook_url="https://hook", email_enabled=True):
    with patch("notifier.notify_webhook", MagicMock(return_value=webhook_ok)), \
         patch("notifier.notify_email", MagicMock(return_value=email_ok)):
        return await send_alerts(
            name="ETB", url="u", details="d",
            webhook_url=webhook_url, email_cfg=EMAIL_CFG, email_enabled=email_enabled,
        )


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"webhook_ok": True}, True),
        ({"webhook_ok": False, "email_ok": True}, True),
        ({"webhook_ok": False, "email_ok": False}, False),
        ({"webhook_ok": False, "email_enabled": False}, False),
        ({"webhook_url": "", "email_ok": True}, True),
        ({"webhook_url": "", "email_ok": False}, False),
        ({"webhook_url": "", "email_enabled": False}, True),  # desktop-only setup
    ],
)
async def test_send_alerts_reports_delivery(kwargs, expected):
    assert await _delivered(**kwargs) is expected


@pytest.mark.parametrize(
    "line, expected",
    [
        ("KEY=value", ("KEY", "value")),
        ("export KEY=value", ("KEY", "value")),
        ("EMAIL_TO=a@x.com  # me", ("EMAIL_TO", "a@x.com")),
        ("PASSWORD=pa#ss", ("PASSWORD", "pa#ss")),
        ('BODY="hi # there" # comment', ("BODY", "hi # there")),
        ("QUOTED='single'", ("QUOTED", "single")),
        ("# full comment", None),
        ("", None),
        ("no_equals_sign", None),
    ],
)
def test_parse_dotenv_line(line, expected):
    assert parse_dotenv_line(line) == expected


def _write_config(tmp_path, config_extra="", env_text=""):
    config_file = tmp_path / "config.yml"
    env_file = tmp_path / ".env"
    config_file.write_text(
        "products:\n  - name: E\n    url: https://e.com\n" + config_extra, encoding="utf-8"
    )
    env_file.write_text(env_text, encoding="utf-8")
    return str(config_file), str(env_file)


def test_webhook_url_and_format_load_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    monkeypatch.delenv("WEBHOOK_FORMAT", raising=False)
    config_file, env_file = _write_config(
        tmp_path, 'webhook_url: ""\n', 'WEBHOOK_URL="https://discord.com/api/webhooks/1/abc"\nWEBHOOK_FORMAT=Slack\n'
    )
    cfg = load_config(config_file, env_file)
    assert cfg["webhook_url"] == "https://discord.com/api/webhooks/1/abc"
    assert cfg["webhook_format"] == "slack"


def test_dotenv_webhook_overrides_config_yml_and_warns(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    config_file, env_file = _write_config(
        tmp_path, 'webhook_url: "https://old.example/hook"\n', "WEBHOOK_URL=https://new.example/hook\n"
    )
    with caplog.at_level("WARNING"):
        cfg = load_config(config_file, env_file)
    assert cfg["webhook_url"] == "https://new.example/hook"
    assert "move it to WEBHOOK_URL" in caplog.text
    assert "old.example" not in caplog.text  # the warning never echoes the URL


def test_environment_variable_overrides_dotenv_webhook(tmp_path, monkeypatch):
    config_file, env_file = _write_config(tmp_path, env_text="WEBHOOK_URL=https://dotenv.example/hook\n")
    monkeypatch.setenv("WEBHOOK_URL", "https://environment.example/hook")
    assert load_config(config_file, env_file)["webhook_url"] == "https://environment.example/hook"


def test_environment_variables_override_dotenv(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yml"
    env_file = tmp_path / ".env"
    config_file.write_text("products:\n  - name: E\n    url: https://e.com\n", encoding="utf-8")
    env_file.write_text("SMTP_SERVER=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("SMTP_SERVER", "from-environment")

    cfg = load_config(str(config_file), str(env_file))

    assert cfg["email"]["smtp_server"] == "from-environment"


@pytest.mark.parametrize(
    "key", ["interval_seconds", "browser_concurrency", "checker_attempt_timeout_seconds"]
)
def test_validate_config_rejects_boolean_numbers(key):
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match=key):
        validate_config({key: True}, products)


def test_resolve_path_uses_project_folder_not_working_directory(tmp_path, monkeypatch):
    import config

    monkeypatch.chdir(tmp_path)
    assert config.resolve_path("config.yml") == config.PROJECT_DIR / "config.yml"
    assert config.resolve_path(str(tmp_path / "x.json")) == tmp_path / "x.json"  # absolute kept


def test_load_config_works_when_started_from_another_folder(tmp_path, monkeypatch):
    import config

    project = tmp_path / "project"
    project.mkdir()
    (project / "config.yml").write_text("products:\n  - name: E\n    url: https://e.com\n", encoding="utf-8")
    (project / ".env").write_text("WEBHOOK_URL=https://hook.example/x\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(config, "PROJECT_DIR", project)

    cfg = load_config()  # default relative paths

    assert cfg["products"][0]["url"] == "https://e.com"
    assert cfg["webhook_url"] == "https://hook.example/x"  # .env found too


def test_removed_setting_is_warned_about_not_rejected(tmp_path, caplog):
    config_file, env_file = _write_config(tmp_path, "check_delay_seconds: 0\n")
    with caplog.at_level("WARNING"):
        cfg = load_config(config_file, env_file)
    validate_config(cfg, build_product_list(cfg))  # still a valid config
    assert "check_delay_seconds" in caplog.text and "no longer has any effect" in caplog.text


def test_validate_config_rejects_duplicate_product_urls():
    products = [{"name": "A", "url": "https://t.com/x"}, {"name": "B", "url": "https://t.com/x"}]
    with pytest.raises(ValueError, match="'A' and 'B' have the same url"):
        validate_config({}, products)


@pytest.mark.parametrize(
    "cfg, message",
    [
        ({"checker_max_attempts": 0}, "checker_max_attempts must be a positive integer"),
        ({"checker_max_attempts": True}, "checker_max_attempts must be a positive integer"),
        ({"checker_retry_delay_seconds": -1}, "checker_retry_delay_seconds must be a non-negative"),
    ],
)
def test_validate_config_rejects_bad_retry_settings(cfg, message):
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match=message):
        validate_config(cfg, products)


def test_dotenv_is_read_once_per_load(tmp_path):
    import config

    config_file, env_file = _write_config(tmp_path, env_text="WEBHOOK_URL=https://h/x\nSMTP_SERVER=s\n")
    with patch("config.load_dotenv", wraps=config.load_dotenv) as reader:
        cfg = load_config(config_file, env_file)
    assert reader.call_count == 1
    assert cfg["webhook_url"] == "https://h/x" and cfg["email"]["smtp_server"] == "s"


def test_importing_notifier_does_not_configure_logging():
    import importlib

    with patch("logging.basicConfig") as basic_config:
        importlib.reload(notifier)
    basic_config.assert_not_called()


async def test_main_passes_configured_retry_settings_to_checker():
    cfg = {**_cfg("a"), "checker_max_attempts": 5, "checker_retry_delay_seconds": 1}
    _, checker = await _run_main(cfg, {"a": [OUT]}, [0], rounds=1)
    kwargs = checker.check.await_args.kwargs
    assert kwargs["max_attempts"] == 5 and kwargs["retry_delay"] == 1


async def test_main_default_attempt_timeout_fits_the_checks_own_waits():
    # Stops at the lock, right after the Checker is created.
    with patch("notifier.Checker", return_value=MagicMock()) as checker_class, \
         patch("notifier.load_config", return_value=_cfg("a")), \
         patch("notifier.apply_logging_config"), \
         patch("notifier.install_log_redaction"), \
         patch("notifier.StateLock", side_effect=_StopLoop), pytest.raises(_StopLoop):
        await main()
    assert checker_class.call_args.kwargs["attempt_timeout_seconds"] == 75


async def test_main_cuts_short_webhook_retry_waits_when_it_stops():
    import backends

    await _run_main(_cfg("a"), {"a": [OUT]}, [0], rounds=1)
    assert backends._stop_retry_waits.is_set()


def test_validate_config_rejects_non_string_state_file():
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="state_file"):
        validate_config({"state_file": 5}, products)


def test_validate_config_rejects_unknown_webhook_format():
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="webhook_format"):
        validate_config({"webhook_format": "teams"}, products)


def test_load_config_accepts_webhook_format_in_any_case(tmp_path):
    config_file = tmp_path / "config.yml"
    config_file.write_text(
        "products:\n  - name: Example\n    url: https://example.com\nwebhook_format: \" Slack \"\n",
        encoding="utf-8",
    )
    cfg = load_config(str(config_file), str(tmp_path / ".env"))
    assert cfg["webhook_format"] == "slack"
    validate_config(cfg, build_product_list(cfg))


@pytest.mark.parametrize(
    "cfg, message",
    [
        ({"notify_desktop": "false"}, "notify_desktop"),
        ({"webhook_url": 123}, "webhook_url"),
        ({"user_agent": ["x"]}, "user_agent"),
    ],
)
def test_validate_config_rejects_wrong_setting_types(cfg, message):
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match=message):
        validate_config(cfg, products)


def test_validate_config_never_echoes_the_webhook_url():
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError) as excinfo:
        validate_config({"webhook_url": {"secret": "TOKEN"}}, products)
    assert "TOKEN" not in str(excinfo.value)


def _email_env(tmp_path, extra):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SMTP_SERVER=smtp.example.com\nEMAIL_FROM=a@example.com\nEMAIL_TO=b@example.com\n" + extra,
        encoding="utf-8",
    )
    config_file = tmp_path / "config.yml"
    config_file.write_text("products:\n  - name: E\n    url: https://example.com\n", encoding="utf-8")
    cfg = load_config(str(config_file), str(env_file))
    return cfg, build_product_list(cfg)


@pytest.mark.parametrize(
    "extra, message",
    [
        ("SMTP_PORT=587a\n", "SMTP_PORT"),
        ("SMTP_PORT=70000\n", "SMTP_PORT"),
        ("EMAIL_USE_TLS=ture\n", "EMAIL_USE_TLS"),
        ("EMAIL_USE_SSL=maybe\n", "EMAIL_USE_SSL"),
        ("EMAIL_TO=, ,\n", "EMAIL_TO"),
        (
            "SMTP_PORT=25\nEMAIL_USE_TLS=false\nEMAIL_USERNAME=u\nEMAIL_PASSWORD=p\n",
            "unencrypted",
        ),
    ],
)
def test_validate_config_rejects_bad_email_settings_at_startup(tmp_path, extra, message):
    cfg, products = _email_env(tmp_path, extra)
    with pytest.raises(ValueError, match=message):
        validate_config(cfg, products)


@pytest.mark.parametrize(
    "extra",
    [
        "SMTP_PORT=465\n",
        "SMTP_PORT=\n",
        "EMAIL_USE_TLS=no\nEMAIL_USE_SSL=\n",  # no password, so nothing secret to expose
        "SMTP_PORT=465\nEMAIL_USE_TLS=false\nEMAIL_USERNAME=u\nEMAIL_PASSWORD=p\n",
        "",
    ],
)
def test_validate_config_accepts_good_or_empty_email_settings(tmp_path, extra):
    cfg, products = _email_env(tmp_path, extra)
    validate_config(cfg, products)
    assert cfg["email"].get("smtp_port") != ""  # empty means "use the default"


def test_email_ca_file_is_resolved_and_validated(tmp_path):
    import certifi

    cfg, products = _email_env(tmp_path, f"EMAIL_CA_FILE={certifi.where()}\n")
    validate_config(cfg, products)  # a real certificate bundle loads fine

    cfg, products = _email_env(tmp_path, "EMAIL_CA_FILE=missing-cert.pem\n")
    assert cfg["email"]["ca_file"].endswith("missing-cert.pem")
    assert os.path.isabs(cfg["email"]["ca_file"])  # relative to the project folder
    with pytest.raises(ValueError, match="EMAIL_CA_FILE"):
        validate_config(cfg, products)

    not_a_cert = tmp_path / "not-a-cert.pem"
    not_a_cert.write_text("hello", encoding="utf-8")
    cfg, products = _email_env(tmp_path, f"EMAIL_CA_FILE={not_a_cert}\n")
    with pytest.raises(ValueError, match="EMAIL_CA_FILE"):
        validate_config(cfg, products)


TEST_CFG = {
    "webhook_url": "https://discord.example/hook",
    "email": {"smtp_server": "smtp.example.com", "from": "a@x.com", "to": "b@x.com"},
    "notify_desktop": True,
}


async def _test_alert(cfg, webhook_ok=True, email_ok=True):
    with patch("notifier.notify_webhook", MagicMock(return_value=webhook_ok)) as webhook, \
         patch("notifier.notify_email", MagicMock(return_value=email_ok)) as email, \
         patch("notifier.notify_desktop", MagicMock()) as desktop:
        ok = await send_test_alert(cfg)
    return ok, webhook, email, desktop


async def test_test_alert_tries_every_channel_even_when_webhook_works():
    ok, webhook, email, desktop = await _test_alert(TEST_CFG)
    assert ok is True
    webhook.assert_called_once()
    email.assert_called_once()  # not just a fallback: each channel is checked
    desktop.assert_called_once()
    assert "TEST ALERT" in webhook.call_args.args[1]["content"]


async def test_test_alert_cannot_be_mistaken_for_a_restock():
    cfg = {
        **TEST_CFG,
        "email": {**TEST_CFG["email"], "body": "The {product_name} is back in stock! {url}"},
    }
    _, webhook, email, desktop = await _test_alert(cfg)
    content = webhook.call_args.args[1]["content"]
    _, title, message, *body = email.call_args.args
    for text in (content, title, message, *body, *desktop.call_args.args):
        assert "back in stock" not in text.lower()
        assert "In Stock" not in text
        assert "https://" not in text  # no product link
    assert "nothing has come into stock" in message
    assert body in ([], [""])  # the EMAIL_BODY template isn't used


@pytest.mark.parametrize("webhook_ok, email_ok", [(False, True), (True, False)])
async def test_test_alert_reports_any_failed_channel(webhook_ok, email_ok):
    ok, _, _, _ = await _test_alert(TEST_CFG, webhook_ok=webhook_ok, email_ok=email_ok)
    assert ok is False


async def test_test_alert_skips_unconfigured_channels(caplog):
    caplog.set_level("INFO")
    ok, webhook, email, desktop = await _test_alert({"notify_desktop": False})
    assert ok is True
    webhook.assert_not_called()
    email.assert_not_called()
    desktop.assert_not_called()
    assert "no webhook or email is configured" in caplog.text


@pytest.mark.parametrize(
    "url",
    ["target.com/p/item/-/A-1", "www.target.com/p/x", "ftp://target.com/x", "https://", " https://www.target.com/p/x"],
)
def test_validate_config_rejects_incomplete_product_url(url):
    with pytest.raises(ValueError, match="invalid url"):
        validate_config({}, [{"name": "Example", "url": url}])


def test_validate_config_warns_about_unsupported_store(caplog):
    validate_config({}, [{"name": "Shop", "url": "https://www.bestbuy.com/site/x"}])
    assert "isn't a supported store" in caplog.text
    caplog.clear()
    validate_config(_with_store({}), [{"name": "T", "url": TARGET_URL}])
    assert caplog.text == ""


@pytest.mark.parametrize(
    "webhook_url",
    ["discord.com/api/webhooks/1/SECRET", "https://", "https://discord.com/api/webhooks/1/SEC RET",
     "htps://discord.com/api/webhooks/1/SECRET"],
)
def test_validate_config_rejects_bad_webhook_url_without_echoing_it(webhook_url):
    products = [{"name": "Example", "url": TARGET_URL}]
    with pytest.raises(ValueError, match="webhook URL") as excinfo:
        validate_config(_with_store({"webhook_url": webhook_url}), products)
    assert "SECRET" not in str(excinfo.value)
    assert "SEC" not in str(excinfo.value)


async def test_test_alert_reports_failed_desktop_notification():
    with patch("notifier.notify_webhook", MagicMock(return_value=True)), \
         patch("notifier.notify_email", MagicMock(return_value=True)), \
         patch("notifier.notify_desktop", MagicMock(return_value=False)):
        assert await send_test_alert(TEST_CFG) is False


async def test_main_sends_a_rounds_alerts_concurrently():
    # Two products restock in the same round. Each delivery waits until both have
    # started, which only completes if they run at the same time (one after the other
    # would wait forever, so the test times out instead).
    started = 0
    both_started = asyncio.Event()

    async def slow_send(**kwargs):
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await both_started.wait()
        return True

    alerts, _ = await asyncio.wait_for(
        _run_main(_cfg("a", "b"), {"a": [IN], "b": [IN]}, [0], rounds=1, alert_error=slow_send),
        timeout=5,
    )
    assert alerts.await_count == 2


async def test_main_logs_while_an_alert_waits_to_be_retried(caplog):
    caplog.set_level("INFO", logger="notifier")
    await _run_main(
        _cfg("a", cooldown_minutes=0), {"a": [IN, IN]}, [0, 30], rounds=2, alert_results=[False]
    )
    assert "Alert for P-a still pending" in caplog.text
    assert "next attempt in 30s" in caplog.text


async def test_main_sleep_between_rounds_is_jittered():
    with patch("notifier.random.random", return_value=1.0):
        cfg = {**_cfg("a"), "interval_seconds": 100, "interval_jitter_percent": 10}
        sleeps = []

        async def record_sleep(seconds):
            sleeps.append(seconds)
            raise _StopLoop

        checker = MagicMock(
            check=AsyncMock(return_value=StockResult(OUT, "x")), aclose=AsyncMock(), start=AsyncMock()
        )
        with patch("notifier.load_config", return_value=cfg), \
             patch("notifier.Checker", return_value=checker), \
             patch("notifier.install_log_redaction"), \
             patch("notifier.apply_logging_config"), \
             _temp_instance_lock(), \
             patch("notifier.asyncio.sleep", side_effect=record_sleep):
            with pytest.raises(_StopLoop):
                await main()
    assert sleeps == [pytest.approx(110)]


async def test_webhook_posts_go_out_one_at_a_time_while_alerts_run_concurrently():
    # Three alerts sent at once share one webhook lock: their webhook posts must never
    # overlap (a burst would be rate-limited by Discord), but all are delivered.
    import threading as _threading

    active = 0
    peak = 0
    guard = _threading.Lock()

    def slow_webhook(url, payload):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time_module.sleep(0.05)
        with guard:
            active -= 1
        return True

    lock = asyncio.Lock()
    with patch("notifier.notify_webhook", side_effect=slow_webhook):
        results = await asyncio.gather(*(
            send_alerts(name=f"P{i}", url="https://t.co/x", details="d",
                        webhook_url="https://discord.example/hook", webhook_lock=lock)
            for i in range(3)
        ))
    assert results == [True, True, True]
    assert peak == 1


def test_desktop_summary_for_one_and_several_products():
    assert desktop_summary([("ETB", "https://t.co/x", "usable")]) == (
        "ETB In Stock", "usable -- https://t.co/x"
    )
    title, message = desktop_summary([("A", "u1", "d"), ("B", "u2", "d"), ("C", "u3", "d")])
    assert title == "3 products in stock"
    assert message == "A, B, C"


async def test_main_shows_one_desktop_popup_per_round():
    cfg = {**_cfg("a", "b", "c"), "notify_desktop": True}
    with patch("notifier._show_desktop_popup") as popup:
        alerts, _ = await _run_main(cfg, {"a": [IN], "b": [IN], "c": [OUT]}, [0], rounds=1)
    assert alerts.await_count == 2
    popup.assert_called_once()
    assert popup.call_args.args[0] == "2 products in stock"
    # send_alerts must not show its own popup on top of the combined one.
    assert all(call.kwargs["desktop"] is False for call in alerts.await_args_list)


def test_log_rotation_refused_by_windows_keeps_logging_quietly(tmp_path):
    import logging

    path = tmp_path / "notifier.log"
    handler = notifier.SafeRotatingFileHandler(
        str(path), maxBytes=200, backupCount=2, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.handleError = MagicMock()  # the standard "--- Logging error ---" path
    rotate_attempts = []

    def refuse(source, dest):
        rotate_attempts.append(dest)
        raise PermissionError(13, "The process cannot access the file")

    handler.rotate = refuse
    logger = logging.getLogger("test.safe_rotation")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        for i in range(30):
            logger.warning("message %02d %s", i, "x" * 20)
    finally:
        logger.removeHandler(handler)
        handler.close()
    text = path.read_text(encoding="utf-8")
    handler.handleError.assert_not_called()
    assert "message 00" in text and "message 29" in text  # nothing lost
    assert text.count("log rotation postponed") == 1
    assert len(rotate_attempts) == 1  # not retried on every message


def test_blocked_pause_doubles_and_is_capped():
    assert blocked_pause_seconds(0) == 0
    assert [blocked_pause_seconds(n) for n in range(1, 6)] == [300, 600, 1200, 2400, 3600]
    assert blocked_pause_seconds(20) == 3600


async def test_main_pauses_a_blocked_product_then_resumes():
    # 200s pass per round. Round 1 (t=0): 'a' blocked -> paused until 300. Round 2
    # (t=200): still paused, not checked. Round 3 (t=400): checked again.
    alerts, checker = await _run_main(
        _cfg("a", "b"), {"a": [BLOCKED, IN], "b": [OUT, OUT, OUT]}, [0, 1, 2, 3, 4, 5],
        rounds=3, seconds_per_round=200,
    )
    checked = [call.args[0] for call in checker.check.await_args_list]
    assert checked.count(_url("a")) == 2
    assert checked.count(_url("b")) == 3  # other products are unaffected
    assert alerts.await_count == 1  # 'a' was in stock once it was checked again


async def test_main_checks_the_browser_before_the_first_round():
    alerts, checker = await _run_main(_cfg("a"), {"a": [IN]}, [0], rounds=1)
    checker.start.assert_awaited_once()


async def _run_main_with_target(products, **extra_cfg):
    """One round of main() with fake browser and Target API checkers. Returns both."""
    def fake(name):
        async def check(url, **kwargs):
            return StockResult(StockStatus.OUT_OF_STOCK, f"{name} checked")
        return MagicMock(
            check=AsyncMock(side_effect=check), aclose=AsyncMock(), start=AsyncMock(),
            close=MagicMock(), store_id="1972",
        )

    browser, target = fake("browser"), fake("api")
    cfg = {**_cfg(), "products": products, "target_store_id": 1972, **extra_cfg}

    async def stop(seconds):
        raise _StopLoop

    with patch("notifier.load_config", return_value=cfg), \
         patch("notifier.Checker", return_value=browser), \
         patch("notifier.TargetApiChecker", return_value=target) as target_cls, \
         patch("notifier.install_log_redaction"), \
         patch("notifier.apply_logging_config"), \
         _temp_instance_lock(), \
         patch("notifier.asyncio.sleep", side_effect=stop), pytest.raises(_StopLoop):
        await main()
    target_cls.assert_called_once_with(1972, user_agent=None)
    return browser, target


async def test_main_checks_target_products_through_the_api():
    browser, target = await _run_main_with_target(
        [{"name": "T", "url": TARGET_URL}, {"name": "S", "url": _url("s")}]
    )
    target.check.assert_awaited_once()
    assert target.check.await_args.args == (TARGET_URL,)
    browser.check.assert_awaited_once()
    assert browser.check.await_args.args == (_url("s"),)
    browser.start.assert_awaited_once()  # another store still needs the browser
    target.close.assert_called_once()


async def test_main_round_limit_covers_target_requests_with_a_short_browser_timeout():
    # A Target request may take its full request timeout, even when the browser's
    # attempt timeout is set lower: the round must not be cut off before that.
    from target_api import DEFAULT_REQUEST_TIMEOUT

    real_run_round = notifier.run_round
    timeouts = []

    async def capture(products, check_one, timeout):
        timeouts.append(timeout)
        return await real_run_round(products, check_one, timeout)

    with patch("notifier.run_round", side_effect=capture):
        await _run_main_with_target(
            [{"name": "T", "url": TARGET_URL}],
            checker_attempt_timeout_seconds=5,
            checker_max_attempts=1,
        )
    assert timeouts and timeouts[0] >= DEFAULT_REQUEST_TIMEOUT


async def test_main_does_not_start_the_browser_when_every_product_is_on_target():
    browser, target = await _run_main_with_target([{"name": "T", "url": TARGET_URL}])
    browser.start.assert_not_awaited()
    browser.check.assert_not_awaited()
    target.check.assert_awaited_once()


async def test_main_without_state_file_still_allows_only_one_copy(tmp_path):
    lock_name = str(tmp_path / "notifier")
    with StateLock(lock_name), pytest.raises(StateLockedError):
        await _run_main(_cfg("a"), {"a": [IN]}, [0], rounds=1, lock_name=lock_name)


def test_jittered_interval_stays_within_range():
    assert jittered_interval(100, 0) == 100
    assert jittered_interval(100, 15, rng=lambda: 0.0) == pytest.approx(85)
    assert jittered_interval(100, 15, rng=lambda: 1.0) == pytest.approx(115)


async def test_main_refuses_a_state_file_already_in_use(tmp_path):
    state_file = str(tmp_path / "stock_state.json")
    with StateLock(state_file), pytest.raises(StateLockedError):
        await _run_main(_cfg("a", state_file=state_file), {"a": [IN]}, [0], rounds=1)
    # Released by the other holder: runs normally (and releases it again on exit).
    alerts, _ = await _run_main(_cfg("a", state_file=state_file), {"a": [IN]}, [0], rounds=1)
    assert alerts.await_count == 1
    with StateLock(state_file):
        pass


@pytest.mark.parametrize(
    "error",
    [
        ConfigError("SMTP_PORT must be a whole number"),
        StateLockedError("Another copy"),
        BrowserUnavailableError("run: python -m playwright install chromium"),
    ],
)
def test_cli_shows_user_errors_as_one_line(error, caplog):
    with patch("notifier.configure_logging"), \
         patch("notifier.main", new=MagicMock(side_effect=error)), \
         patch("notifier.asyncio.run", side_effect=error):
        assert cli([]) == 2
    assert str(error) in caplog.text
    assert "Traceback" not in caplog.text


def test_cli_ctrl_c_stops_quietly(caplog):
    caplog.set_level("INFO")
    with patch("notifier.configure_logging"), \
         patch("notifier.main", new=MagicMock()), \
         patch("notifier.asyncio.run", side_effect=KeyboardInterrupt):
        assert cli([]) == 130
    assert "Stopped" in caplog.text


def test_cli_test_alert_exit_codes():
    for ok, code in ((True, 0), (False, 1)):
        with patch("notifier.configure_logging"), \
             patch("notifier.run_test_alert", new=MagicMock()), \
             patch("notifier.asyncio.run", return_value=ok):
            assert cli(["--test-alert"]) == code


@pytest.mark.parametrize(
    "content, message",
    [
        (None, "not found"),
        ("- just\n- a list\n", "must contain settings"),
        ("products: [unclosed\n", "not valid YAML"),
    ],
)
def test_load_config_reports_unusable_files_as_config_errors(tmp_path, content, message):
    config_file = tmp_path / "config.yml"
    if content is not None:
        config_file.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(str(config_file), str(tmp_path / ".env"))


def test_apply_logging_config_sets_level_and_rotating_file(tmp_path):
    import logging
    from logging.handlers import RotatingFileHandler

    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    log_file = tmp_path / "notifier.log"
    try:
        apply_logging_config({"log_level": "debug", "log_file": str(log_file)})
        apply_logging_config({"log_level": "debug", "log_file": str(log_file)})  # no duplicate
        added = [h for h in root.handlers if h not in old_handlers]
        # DEBUG for this project's loggers only; other libraries stay at INFO.
        assert logging.getLogger("checker").level == logging.DEBUG
        assert root.level == logging.INFO
        assert len(added) == 1 and isinstance(added[0], RotatingFileHandler)
        logging.getLogger("notifier").warning("hello file")
        added[0].flush()
        assert "hello file" in log_file.read_text(encoding="utf-8")
    finally:
        for handler in root.handlers[:]:
            if handler not in old_handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(old_level)
        for name in notifier.PROJECT_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)


def test_startup_warnings_are_written_to_the_log_file(tmp_path):
    import logging

    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    log_file = tmp_path / "notifier.log"
    try:
        notifier.configure_logging()
        logging.getLogger("config").warning("Unknown setting 'notify_dekstop' is ignored")
        logging.getLogger("config").info("not a warning: not buffered")
        apply_logging_config({"log_file": str(log_file)})
        for handler in root.handlers:
            handler.flush()
        text = log_file.read_text(encoding="utf-8")
        assert "Unknown setting 'notify_dekstop'" in text
        assert "not buffered" not in text
        assert notifier._startup_buffer is None  # buffering stops once the file exists
    finally:
        notifier._take_startup_records()
        for handler in root.handlers[:]:
            if handler not in old_handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(old_level)
        for name in notifier.PROJECT_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)


def test_apply_logging_config_empty_log_file_adds_no_handler():
    import logging

    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    try:
        apply_logging_config({"log_file": ""})
        assert root.handlers == old_handlers
    finally:
        root.setLevel(old_level)
        for name in notifier.PROJECT_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)


@pytest.mark.parametrize(
    "cfg, message",
    [
        ({"interval_jitter_percent": 80}, "interval_jitter_percent"),
        ({"checker_blocked_retry_delay_seconds": -1}, "checker_blocked_retry_delay_seconds"),
        ({"log_level": "LOUD"}, "log_level"),
        ({"log_file": 5}, "log_file"),
    ],
)
def test_validate_config_rejects_bad_new_settings(cfg, message):
    with pytest.raises(ConfigError, match=message):
        validate_config(_with_store(cfg), [{"name": "E", "url": TARGET_URL}])


def test_dotenv_with_byte_order_mark_keeps_first_setting(tmp_path):
    # Older Notepad / PowerShell 5 write UTF-8 files starting with a byte-order mark.
    env_file = tmp_path / ".env"
    env_file.write_text(
        "WEBHOOK_URL=https://discord.com/api/webhooks/1/abc\nWEBHOOK_FORMAT=slack\n",
        encoding="utf-8-sig",
    )
    config_file = tmp_path / "config.yml"
    config_file.write_text("products:\n  - name: E\n    url: https://www.target.com/p/x\n", encoding="utf-8")
    cfg = load_config(str(config_file), str(env_file))
    assert cfg["webhook_url"] == "https://discord.com/api/webhooks/1/abc"
    assert cfg["webhook_format"] == "slack"


def test_config_yml_not_saved_as_utf8_is_a_config_error(tmp_path):
    config_file = tmp_path / "config.yml"
    # "Pokémon" saved by an editor using the Windows-1252 code page.
    config_file.write_bytes("products:\n  - name: Pok\xe9mon\n".encode("cp1252"))
    with pytest.raises(ConfigError, match="not saved as UTF-8"):
        load_config(str(config_file), str(tmp_path / ".env"))


def test_dotenv_not_saved_as_utf8_is_a_config_error_without_its_contents(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_bytes("EMAIL_PASSWORD=s\xe9cret\n".encode("cp1252"))
    config_file = tmp_path / "config.yml"
    config_file.write_text("products:\n  - name: E\n    url: https://www.target.com/p/x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="not saved as UTF-8") as excinfo:
        load_config(str(config_file), str(env_file))
    assert "cret" not in str(excinfo.value)


def test_email_password_in_config_yml_is_warned_about(tmp_path, caplog):
    text = (
        "products:\n  - name: E\n    url: https://www.target.com/p/x\n"
        "email:\n  password: hunter2\n"
    )
    with caplog.at_level("WARNING", logger="config"):
        _load_yaml_config(tmp_path, text)
    assert "EMAIL_PASSWORD in the .env file" in caplog.text
    assert "hunter2" not in caplog.text


def test_non_text_top_level_key_does_not_crash_without_products_list(tmp_path):
    cfg = _load_yaml_config(tmp_path, "1: x\nold_url: https://www.target.com/p/x\n")
    assert build_product_list(cfg) == [{"name": "old_url", "url": "https://www.target.com/p/x"}]


def test_numeric_product_name_becomes_text(tmp_path):
    cfg = _load_yaml_config(
        tmp_path,
        "products:\n  - name: 151\n    url: https://www.target.com/p/a\n"
        "  - name: ETB\n    url: https://www.target.com/p/b\n",
    )
    products = build_product_list(cfg)
    assert products[0]["name"] == "151"
    # The combined popup joins the names; a number there used to raise TypeError.
    alerts = [(p["name"], p["url"], "d") for p in products]
    assert desktop_summary(alerts) == ("2 products in stock", "151, ETB")


@pytest.mark.parametrize("key", ["password", "smtp_server", "from", "username", "body"])
def test_numeric_email_setting_is_rejected_without_showing_it(key):
    email = {"smtp_server": "smtp.example.com", "from": "a@example.com", "to": "b@example.com"}
    email[key] = 98765
    with pytest.raises(ConfigError, match=f"'{key}' must be text") as excinfo:
        validate_config(_with_store({"email": email}), [{"name": "E", "url": TARGET_URL}])
    assert "98765" not in str(excinfo.value)


def test_numeric_email_to_is_rejected():
    email = {"smtp_server": "smtp.example.com", "from": "a@example.com", "to": 5}
    with pytest.raises(ConfigError, match="'to' must be"):
        validate_config(_with_store({"email": email}), [{"name": "E", "url": TARGET_URL}])


def test_unwritable_log_file_is_a_config_error(tmp_path):
    import logging

    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    try:
        with pytest.raises(ConfigError, match="Can't write the log file"):
            apply_logging_config({"log_file": str(tmp_path / "no-such-folder" / "notifier.log")})
        assert root.handlers == old_handlers  # no handler left printing errors
    finally:
        root.setLevel(old_level)
        for name in notifier.PROJECT_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)


def _load_yaml_config(tmp_path, text):
    config_file = tmp_path / "config.yml"
    config_file.write_text(text, encoding="utf-8")
    return load_config(str(config_file), str(tmp_path / ".env"))


def test_unknown_settings_are_warned_about_with_suggestions(tmp_path, caplog):
    with caplog.at_level("WARNING"):
        _load_yaml_config(
            tmp_path,
            "products:\n  - name: E\n    url: https://www.target.com/p/x\n    nmae: typo\n"
            "notify_dekstop: false\ninterval_second: 120\nsomething_else: 1\n"
            "email:\n  smtp_sever: smtp.example.com\n",
        )
    text = caplog.text
    assert "'notify_dekstop'" in text and "did you mean 'notify_desktop'" in text
    assert "'interval_second'" in text and "did you mean 'interval_seconds'" in text
    assert "'something_else'" in text
    assert "'smtp_sever'" in text and "did you mean 'smtp_server'" in text
    assert "'nmae' in product entry #1" in text and "did you mean 'name'" in text


def test_known_settings_and_legacy_product_keys_are_not_warned_about(tmp_path, caplog):
    import config as config_module

    with caplog.at_level("WARNING"):
        # Every known setting, without a products list, plus an old-style *_url product.
        _load_yaml_config(
            tmp_path,
            "".join(f"{key}: null\n" for key in config_module.KNOWN_SETTINGS if key != "products")
            + "walmart_pokemon151_bb_url: https://www.target.com/p/x\n",
        )
    assert "Unknown setting" not in caplog.text


def test_project_config_yml_has_no_unknown_settings(caplog):
    with caplog.at_level("WARNING"):
        load_config()  # the real config.yml in the project folder
    assert "Unknown setting" not in caplog.text


def test_legacy_url_key_next_to_a_products_list_is_flagged(tmp_path, caplog):
    with caplog.at_level("WARNING"):
        _load_yaml_config(
            tmp_path,
            "products:\n  - name: E\n    url: https://www.target.com/p/x\n"
            "old_item_url: https://www.target.com/p/y\n",
        )
    assert "'old_item_url'" in caplog.text and "ignored when a products list" in caplog.text


def test_walmart_product_gets_a_reliability_warning(caplog):
    with caplog.at_level("WARNING"):
        validate_config({}, [{"name": "W", "url": "https://www.walmart.com/ip/x/123"}])
    assert "Walmart detection isn't working reliably" in caplog.text
    assert "isn't a supported store" not in caplog.text


def test_parse_args():
    assert parse_args(["--test-alert"]).test_alert is True
    assert parse_args([]).test_alert is False


def test_render_email_body_fills_known_placeholders():
    body = render_email_body("{product_name} is back: {url}", "ETB", "https://x.example")
    assert body == "ETB is back: https://x.example"


@pytest.mark.parametrize(
    "template",
    ["Hi {name}, {product_name}", "Stray { brace", "{0} positional", "{product_name.upper}"],
)
def test_render_email_body_never_raises(template):
    body = render_email_body(template, "ETB", "https://x.example")
    assert isinstance(body, str)


def test_render_email_body_keeps_unknown_placeholder():
    assert render_email_body("{title}: {product_name}", "ETB", "u") == "{title}: ETB"


def test_build_product_list_from_products():
    cfg = {"products": [{"name": "Example", "url": "https://example.com"}]}
    assert build_product_list(cfg) == [{"name": "Example", "url": "https://example.com"}]


def test_build_product_list_fallback_url_keys():
    cfg = {"first_url": "https://a.example.com", "second_url": "https://b.example.com"}
    assert build_product_list(cfg) == [
        {"name": "first_url", "url": "https://a.example.com"},
        {"name": "second_url", "url": "https://b.example.com"},
    ]


def test_build_product_list_missing_url_is_rejected_by_validation():
    cfg = {"products": [{"name": "Missing URL"}, {"name": "Valid", "url": "https://example.com"}]}
    products = build_product_list(cfg)
    assert products == [
        {"name": "Missing URL", "url": None},
        {"name": "Valid", "url": "https://example.com"},
    ]
    with pytest.raises(ValueError, match="Product entry missing 'url'"):
        validate_config(cfg, products)


def test_build_product_list_rejects_non_mapping_entry():
    cfg = {"products": ["https://example.com"]}
    with pytest.raises(ValueError, match="must be a mapping"):
        build_product_list(cfg)


def test_build_product_list_fallback_ignores_webhook_url():
    cfg = {"webhook_url": "https://hooks.example.com", "first_url": "https://a.example.com"}
    assert build_product_list(cfg) == [{"name": "first_url", "url": "https://a.example.com"}]


def test_load_config_handles_null_email_section(tmp_path):
    config_file = tmp_path / "config.yml"
    env_file = tmp_path / ".env"
    config_file.write_text(
        "products:\n  - name: Example\n    url: https://example.com\nemail:\n",
        encoding="utf-8",
    )
    env_file.write_text("SMTP_SERVER=smtp.example.com\n", encoding="utf-8")
    cfg = load_config(str(config_file), str(env_file))
    assert cfg["email"]["smtp_server"] == "smtp.example.com"


def test_validate_config_rejects_missing_products():
    with pytest.raises(ValueError, match="No products configured"):
        validate_config({}, [])


def test_validate_config_rejects_missing_product_url():
    with pytest.raises(ValueError, match="Product entry missing 'url'"):
        validate_config({}, [{"name": "Broken"}])


def test_validate_config_rejects_nonpositive_interval():
    cfg = {"interval_seconds": 0}
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="interval_seconds must be a positive integer"):
        validate_config(cfg, products)


def test_validate_config_rejects_negative_cooldown():
    cfg = {"stock_notification_cooldown_minutes": -1}
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="stock_notification_cooldown_minutes must be a non-negative integer"):
        validate_config(cfg, products)


def test_validate_config_rejects_nonpositive_checker_attempt_timeout():
    cfg = {"checker_attempt_timeout_seconds": 0}
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="checker_attempt_timeout_seconds must be a positive integer"):
        validate_config(cfg, products)


def test_validate_config_rejects_nonpositive_browser_concurrency():
    cfg = {"browser_concurrency": 0}
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="browser_concurrency must be a positive integer"):
        validate_config(cfg, products)


def test_validate_config_rejects_email_mapping_type():
    cfg = {"email": "not-a-map"}
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="The 'email' config section must be a mapping"):
        validate_config(cfg, products)


def test_validate_config_rejects_partial_email_settings():
    cfg = {"email": {"smtp_server": "smtp.example.com", "from": "from@example.com", "to": ""}}
    products = [{"name": "Example", "url": "https://example.com"}]
    with pytest.raises(ValueError, match="Email config is incomplete"):
        validate_config(cfg, products)


def test_load_config(tmp_path):
    config_file = tmp_path / "config.yml"
    config_file.write_text(
        "products:\n  - name: Example\n    url: https://example.com\n",
        encoding="utf-8",
    )
    cfg = load_config(str(config_file))
    assert cfg["products"][0]["url"] == "https://example.com"


def test_load_config_merges_env_settings(tmp_path):
    config_file = tmp_path / "config.yml"
    env_file = tmp_path / ".env"

    config_file.write_text(
        "products:\n  - name: Example\n    url: https://example.com\n",
        encoding="utf-8",
    )
    env_file.write_text(
        "SMTP_SERVER=smtp.example.com\nEMAIL_USERNAME=user@example.com\nEMAIL_PASSWORD=pass\nEMAIL_FROM=sender@example.com\nEMAIL_TO=recipient@example.com\nEMAIL_USE_TLS=true\n",
        encoding="utf-8",
    )

    cfg = load_config(str(config_file), str(env_file))
    assert cfg["email"]["smtp_server"] == "smtp.example.com"
    assert cfg["email"]["username"] == "user@example.com"
    assert cfg["email"]["use_tls"] is True
