import argparse
import asyncio
import logging
import math
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler

from backends import (
    allow_webhook_retry_waits,
    build_webhook_payload,
    install_log_redaction,
    notify_desktop,
    notify_email,
    notify_webhook,
    stop_webhook_retry_waits,
)
from checker import (
    DEFAULT_ATTEMPT_TIMEOUT,
    DEFAULT_BLOCKED_RETRY_DELAY,
    BrowserUnavailableError,
    Checker,
    StockStatus,
)
from config import (
    DEFAULT_LOG_FILE,
    DEFAULT_STATE_FILE,
    ConfigError,
    build_product_list,
    load_config,
    resolve_path,
    validate_config,
)
from state import StateLock, StateLockedError, load_state, save_state
from stores import is_target_url
from target_api import DEFAULT_REQUEST_TIMEOUT, TargetApiChecker

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_FILE_MAX_BYTES = 1_000_000
LOG_FILE_BACKUPS = 3
DEFAULT_JITTER_PERCENT = 15


class SafeRotatingFileHandler(RotatingFileHandler):
    """A RotatingFileHandler that keeps working when rotation is refused.

    On Windows the log file can't be renamed while another program has it open (e.g.
    `Get-Content notifier.log -Wait`, or a `--test-alert` run). The standard handler
    then reports a "--- Logging error ---" traceback on the console for every message.
    This one keeps writing to the current file and tries rotating again a minute later.
    """

    ROTATION_RETRY_SECONDS = 60

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._rotation_blocked_until = 0.0
        self._rotation_failure_noted = False

    def shouldRollover(self, record):
        if time.monotonic() < self._rotation_blocked_until:
            return False
        return super().shouldRollover(record)

    def doRollover(self):
        try:
            super().doRollover()
        except OSError as exc:
            self._rotation_blocked_until = time.monotonic() + self.ROTATION_RETRY_SECONDS
            if self.stream is None:
                self.stream = self._open()  # the failed rollover closed it
            if not self._rotation_failure_noted:
                self._rotation_failure_noted = True
                # Written directly: logging from inside a handler could recurse.
                self.stream.write(
                    f"--- log rotation postponed ({exc.strerror or exc}); is "
                    f"{os.path.basename(self.baseFilename)} open in another program? "
                    f"Retrying every {self.ROTATION_RETRY_SECONDS}s ---\n"
                )
        else:
            self._rotation_failure_noted = False


class _StartupBuffer(logging.Handler):
    """Holds WARNING+ records logged before the log file is set up (config warnings
    such as an unknown setting), so apply_logging_config can write them to the file."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record)


_startup_buffer = None


def configure_logging(level=logging.INFO):
    """Set up console logging. Called by the entry point only, so importing this module
    (e.g. from tests or another script) never changes the importer's logging setup."""
    global _startup_buffer
    logging.basicConfig(level=level, format=LOG_FORMAT)
    _startup_buffer = _StartupBuffer()
    logging.getLogger().addHandler(_startup_buffer)


def _take_startup_records():
    """Stop buffering startup records and return them."""
    global _startup_buffer
    if _startup_buffer is None:
        return []
    logging.getLogger().removeHandler(_startup_buffer)
    records, _startup_buffer = _startup_buffer.records, None
    return records


def apply_logging_config(cfg):
    """Apply the log_level and log_file settings once the config is loaded.

    log_level applies to this project's own loggers. Other libraries stay at INFO (or
    the chosen level, if higher), so DEBUG shows the checker's step-by-step detail
    without burying it under urllib3/asyncio internals.

    The log file rotates at about 1 MB, keeping 3 old files, so a notifier left running
    for weeks keeps a history of alerts and errors without filling the disk. Webhook
    URLs are masked in it like everywhere else (install_log_redaction works per record).
    """
    level = getattr(logging, str(cfg.get("log_level") or "INFO").upper())
    root = logging.getLogger()
    root.setLevel(max(level, logging.INFO))
    for name in PROJECT_LOGGERS:
        logging.getLogger(name).setLevel(level)
    startup_records = _take_startup_records()
    log_file = cfg.get("log_file", DEFAULT_LOG_FILE)
    if not log_file:
        return
    path = os.path.abspath(resolve_path(log_file))
    if any(getattr(handler, "baseFilename", None) == path for handler in root.handlers):
        return  # already logging there
    # The handler opens the file only at the first message, and if that fails it prints
    # a "--- Logging error ---" traceback for every message after it. Check it now.
    try:
        with open(path, "a", encoding="utf-8"):
            pass
    except OSError as exc:
        raise ConfigError(
            f"Can't write the log file {path} ({exc.strerror or exc}). Check that its "
            'folder exists and is writable, or set log_file to "" to log to the console only'
        ) from None
    handler = SafeRotatingFileHandler(
        path, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUPS, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    # Warnings from loading the config (unknown settings, store warnings) were logged
    # before this file existed; write them to it too, so the file has the whole story.
    for record in startup_records:
        handler.handle(record)
    root.addHandler(handler)


BLOCKED_PAUSE_BASE_SECONDS = 5 * 60
BLOCKED_PAUSE_MAX_SECONDS = 60 * 60
# Lock file used when no state file is configured (one notifier per project folder).
INSTANCE_LOCK_NAME = "notifier"
# Loggers of this project: log_level applies to these only (see apply_logging_config).
PROJECT_LOGGERS = ("notifier", "__main__", "checker", "backends", "config", "state")


def _monotonic():
    """time.monotonic, behind a name tests can patch without touching asyncio's clock."""
    return time.monotonic()


def blocked_pause_seconds(blocked_rounds):
    """How long to stop checking a product the retailer blocked ``blocked_rounds`` rounds
    in a row: 5 minutes, doubling each time, capped at 1 hour. Loading the page again
    and again from a client already flagged as a bot tends to make the block last."""
    if blocked_rounds <= 0:
        return 0
    return min(BLOCKED_PAUSE_BASE_SECONDS * 2 ** (blocked_rounds - 1), BLOCKED_PAUSE_MAX_SECONDS)


def jittered_interval(interval, percent, rng=None):
    """``interval`` varied randomly by up to ±``percent``%, so rounds don't start at
    perfectly regular times (an easy automation signal for the retailer). ``rng``
    returns a float in [0, 1); random.random by default."""
    if not percent:
        return interval
    spread = interval * percent / 100
    return interval - spread + 2 * spread * (rng or random.random)()


class _KeepUnknownPlaceholders(dict):
    """format_map mapping that leaves unknown {placeholders} in the text as-is."""

    def __missing__(self, key):
        return "{" + key + "}"


def render_email_body(template, product_name, url):
    """Fill {product_name} and {url} in the EMAIL_BODY template.

    Unknown placeholders are left untouched, and a malformed template (stray braces,
    positional fields, attribute access) is sent as-is instead of raising.
    """
    if not template:
        return ""
    try:
        return template.format_map(
            _KeepUnknownPlaceholders(product_name=product_name, url=url)
        )
    except (ValueError, IndexError, AttributeError, KeyError, TypeError) as exc:
        logger.warning("EMAIL_BODY template could not be formatted (%s); sending it unformatted", exc)
        return template


async def send_alerts(
    *,
    name,
    url,
    details,
    desktop=False,
    webhook_url="",
    webhook_format="discord",
    email_cfg=None,
    email_enabled=False,
    webhook_lock=None,
):
    """Send the in-stock alert for one product.

    ``webhook_lock`` (an asyncio.Lock shared by every alert of a run) makes webhook
    posts go out one at a time while desktop and email stay concurrent. Discord accepts
    only a few messages per webhook every couple of seconds: posted all at once, a burst
    of restocks gets rate-limited, every request waits the same retry delay and they
    collide again until they give up. One at a time, each one waits its turn instead.

    The webhook (Discord by default) is the primary remote channel; email is the
    fallback, sent only if the webhook fails, or if no webhook is configured.

    The desktop notification is started in the background and *not* awaited: plyer
    holds its thread for the notification's 10-second display time, and waiting for it
    would delay every following product's Discord/email alert by 10 seconds.

    Returns True if the alert was delivered. When a webhook or email is configured,
    that means one of them succeeded (the desktop popup alone doesn't count, since
    you may not be at the computer). With neither configured, the desktop popup is
    the only channel, so the alert counts as delivered. A False result tells the
    caller to try again on the next round.
    """
    title = f"{name} In Stock"
    message = f"{details} -- {url}"
    if desktop:
        _show_desktop_popup(title, message)

    if not webhook_url and not email_enabled:
        return True

    if webhook_url:
        payload = build_webhook_payload(webhook_format, title, details, url, name)
        if webhook_lock is None:
            sent = await asyncio.to_thread(notify_webhook, webhook_url, payload)
        else:
            async with webhook_lock:
                sent = await asyncio.to_thread(notify_webhook, webhook_url, payload)
        if sent:
            return True
        if not email_enabled:
            logger.error(
                "Webhook failed for %s and no email is configured; the remote alert was not delivered",
                name,
            )
            return False
        logger.warning("Webhook failed for %s; sending the alert by email instead", name)

    body = render_email_body((email_cfg or {}).get("body", ""), name, url)
    if await asyncio.to_thread(notify_email, email_cfg, title, message, body):
        return True
    logger.error("The alert for %s could not be delivered by webhook or email", name)
    return False


# Desktop notifications get their own small thread pool. plyer holds a thread for the
# notification's 10-second display time; on the shared default pool (which webhook and
# email sends also use, via asyncio.to_thread) a burst of restocks could occupy every
# thread and delay the Discord/email alerts. Here, extra popups just queue up.
# Created on first use and discarded at shutdown, so a later run gets a fresh pool.
_desktop_executor = None


def _get_desktop_executor():
    global _desktop_executor
    if _desktop_executor is None:
        _desktop_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="desktop-notify")
    return _desktop_executor

# Strong references to fire-and-forget tasks: the event loop only keeps weak ones, so an
# unreferenced task could be garbage-collected before it finishes.
_background_tasks = set()


def _start_background(awaitable):
    task = asyncio.ensure_future(awaitable)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _show_desktop_popup(title, message):
    """Show a desktop notification in the background (never awaited; see send_alerts)."""
    _start_background(
        asyncio.get_running_loop().run_in_executor(
            _get_desktop_executor(), notify_desktop, title, message
        )
    )


def desktop_summary(alerts):
    """Title and message for one desktop popup covering a round's ``alerts``, a list of
    ``(name, url, details)``. One product gets the usual single-product popup."""
    if len(alerts) == 1:
        name, url, details = alerts[0]
        return f"{name} In Stock", f"{details} -- {url}"
    names = ", ".join(name for name, _, _ in alerts)
    return f"{len(alerts)} products in stock", names


def _shutdown_desktop_notifications():
    """Drop queued desktop popups so they can't hold up exit (one in progress finishes)."""
    global _desktop_executor
    if _desktop_executor is not None:
        _desktop_executor.shutdown(wait=False, cancel_futures=True)
        _desktop_executor = None


def should_alert(status, was_in_stock, last_alert_time, now, cooldown_seconds):
    """Decide whether a check result should trigger an alert.

    Alert when a product becomes in stock, and again while it stays in stock once the
    cooldown has passed. A cooldown of 0 means alert only on the change to in stock.
    """
    if status is not StockStatus.IN_STOCK:
        return False
    if not was_in_stock:
        return True
    return bool(cooldown_seconds) and now - last_alert_time >= cooldown_seconds


def next_stock_state(status, was_in_stock):
    """Remembered in-stock state after a result: unknown/blocked results keep the old state."""
    if status in (StockStatus.IN_STOCK, StockStatus.OUT_OF_STOCK):
        return status is StockStatus.IN_STOCK
    return was_in_stock


ALERT_RETRY_BASE_SECONDS = 60
ALERT_RETRY_MAX_SECONDS = 30 * 60


def alert_retry_delay(failures):
    """Seconds to wait before retrying an alert that has failed ``failures`` times in a row.

    Doubles from 1 minute per failure, capped at 30 minutes, so a permanently broken
    channel (e.g. a deleted webhook) isn't hammered, and doesn't log an error and show
    a popup, every round.
    """
    if failures <= 0:
        return 0
    return min(ALERT_RETRY_BASE_SECONDS * 2 ** (failures - 1), ALERT_RETRY_MAX_SECONDS)


def rotated(items, round_number):
    """``items`` rotated to start at ``round_number``, so a different item goes first each round.

    The semaphore admits checks in creation order, so without rotation the same tail
    products would be the ones cancelled every time a round runs out of time.
    """
    if not items:
        return []
    offset = round_number % len(items)
    return items[offset:] + items[:offset]


async def run_round(products, check_one, timeout):
    """Run ``check_one(product)`` for every product concurrently, capped at ``timeout`` seconds.

    Returns the results of the checks that finished, in ``products`` order. Checks still
    running at the timeout are cancelled and logged by product name. ``check_one`` must
    not raise (wrap failures into its return value).
    """
    tasks = [asyncio.create_task(check_one(product)) for product in products]
    try:
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            names = [product["name"] for product, task in zip(products, tasks) if task in pending]
            logger.warning(
                "Round timed out after %ss; cancelling %d unfinished check(s): %s",
                timeout,
                len(names),
                ", ".join(names),
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        return [task.result() for task in tasks if task in done]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()


def alert_channels(cfg):
    """The alert settings from a loaded config: which channels are on, and their settings."""
    email_cfg = cfg.get("email") or {}
    return {
        "desktop": cfg.get("notify_desktop", True),
        "webhook_url": cfg.get("webhook_url") or "",
        "webhook_format": cfg.get("webhook_format") or "discord",
        "email_cfg": email_cfg,
        "email_enabled": bool(
            email_cfg and any(email_cfg.get(k) for k in ("smtp_server", "from", "to"))
        ),
    }


TEST_ALERT_NAME = "Pokemon Stock Notifier"
TEST_ALERT_TITLE = "TEST ALERT (not a restock)"
TEST_ALERT_DETAILS = (
    "This is only a test of your stock alerts: nothing has come into stock. "
    "If you can read this, alerts reach you."
)


async def send_test_alert(cfg):
    """Send one test alert through *each* configured channel and report the results.

    Unlike a real alert, the webhook and email are both tried (not email only as a
    fallback), so each can be checked. The message says plainly that it is a test and
    links no product, and the EMAIL_BODY template (which says "back in stock") is not
    used, so nobody receiving it can mistake it for a real restock.
    Returns True if every configured channel (desktop, webhook, email) succeeded.
    """
    channels = alert_channels(cfg)
    title = TEST_ALERT_TITLE
    message = TEST_ALERT_DETAILS
    all_ok = True

    desktop_task = None
    if channels["desktop"]:
        # Runs alongside the others: plyer can hold its thread while the popup shows.
        desktop_task = asyncio.create_task(asyncio.to_thread(notify_desktop, title, message))

    if channels["webhook_url"]:
        payload = build_webhook_payload(
            channels["webhook_format"], title, TEST_ALERT_DETAILS, "", TEST_ALERT_NAME
        )
        if await asyncio.to_thread(notify_webhook, channels["webhook_url"], payload):
            logger.info("Test alert: webhook (%s) OK", channels["webhook_format"])
        else:
            all_ok = False
            logger.error("Test alert: webhook FAILED (see the error above)")
    else:
        logger.info("Test alert: webhook not configured (set WEBHOOK_URL in .env)")

    if channels["email_enabled"]:
        email_cfg = channels["email_cfg"]
        if await asyncio.to_thread(notify_email, email_cfg, title, message):
            logger.info("Test alert: email OK (check the inbox, and the spam folder)")
        else:
            all_ok = False
            logger.error("Test alert: email FAILED (see the error above)")
    else:
        logger.info("Test alert: email not configured (set SMTP_SERVER etc. in .env)")

    if desktop_task is not None:
        if await desktop_task:
            logger.info("Test alert: desktop notification shown (check your screen)")
        else:
            all_ok = False
            logger.error(
                "Test alert: desktop notification FAILED; the alert was printed to the "
                "console instead (see the error above)"
            )
    else:
        logger.info("Test alert: desktop notifications are off (notify_desktop: false)")

    if not channels["webhook_url"] and not channels["email_enabled"]:
        logger.warning(
            "Test alert: no webhook or email is configured, so alerts only reach this computer"
        )
    return all_ok


async def run_test_alert():
    """Load and validate the config like main(), then send a test alert. Returns True on success."""
    cfg = load_config()
    products = build_product_list(cfg)
    validate_config(cfg, products)
    apply_logging_config(cfg)
    install_log_redaction([cfg.get("webhook_url")])
    allow_webhook_retry_waits()
    try:
        return await send_test_alert(cfg)
    finally:
        stop_webhook_retry_waits()  # Ctrl+C during a rate-limit wait exits at once


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Watch product pages and send an alert when an item comes into stock."
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="send one test alert through every configured channel (desktop, webhook, "
        "email), report which ones worked, and exit",
    )
    return parser.parse_args(argv)


async def main():
    cfg = load_config()
    products = build_product_list(cfg)
    validate_config(cfg, products)
    apply_logging_config(cfg)
    interval = cfg.get("interval_seconds", 30)
    jitter_percent = cfg.get("interval_jitter_percent", DEFAULT_JITTER_PERCENT)
    channels = alert_channels(cfg)
    # Mask the webhook URL in every log line from here on, including third-party
    # library logs (urllib3 logs request paths at DEBUG level) and tracebacks.
    install_log_redaction([channels["webhook_url"]])
    webhook = channels["webhook_url"]
    webhook_format = channels["webhook_format"]
    desktop = channels["desktop"]
    email_cfg = channels["email_cfg"]
    email_enabled = channels["email_enabled"]

    cooldown_minutes = cfg.get("stock_notification_cooldown_minutes", 5)
    cooldown_seconds = cooldown_minutes * 60
    checker_attempt_timeout = cfg.get("checker_attempt_timeout_seconds", DEFAULT_ATTEMPT_TIMEOUT)
    browser_concurrency = cfg.get("browser_concurrency", 2)
    checker = Checker(
        user_agent=cfg.get("user_agent"),
        attempt_timeout_seconds=checker_attempt_timeout,
    )
    # Target products are checked through Target's stock API rather than the browser;
    # the browser is only used (and started) for the other stores.
    on_target = [is_target_url(product["url"]) for product in products]
    needs_browser = not all(on_target)
    target_checker = (
        TargetApiChecker(cfg["target_store_id"], user_agent=cfg.get("user_agent"))
        if any(on_target)
        else None
    )
    # Restore what was in stock and when it was last alerted, so a restart doesn't
    # re-alert everything that is in stock (an empty state_file disables this).
    state_file = cfg.get("state_file", DEFAULT_STATE_FILE)
    if state_file:
        state_file = str(resolve_path(state_file))
    urls = [product["url"] for product in products]
    # Back-off for alerts that couldn't be delivered: consecutive failures per URL and
    # the earliest time the next attempt may be made. Kept in memory only, so a restart
    # retries straight away.
    alert_failures = dict.fromkeys(urls, 0)
    alert_retry_at = dict.fromkeys(urls, 0.0)

    logger.info("Starting notifier for %s products (every %ss)", len(products), interval)
    for product in products:
        logger.info(" - %s: %s", product["name"], product["url"])
    if target_checker is not None:
        logger.info(
            "Target products are checked through Target's stock API (pickup store %s)",
            target_checker.store_id,
        )

    max_concurrent = min(len(products), browser_concurrency)
    semaphore = asyncio.Semaphore(max_concurrent)

    # Size the round cap from the worst case: every product exhausting all retries
    # (each attempt is already hard-capped: a browser check by checker_attempt_timeout,
    # a Target stock API request by its request timeout), run in batches of
    # max_concurrent, plus a little slack for context setup/teardown.
    max_attempts = cfg.get("checker_max_attempts", 3)
    retry_delay = cfg.get("checker_retry_delay_seconds", 3)
    blocked_retry_delay = cfg.get(
        "checker_blocked_retry_delay_seconds", DEFAULT_BLOCKED_RETRY_DELAY
    )
    attempt_cap = max(
        checker_attempt_timeout if needs_browser else 0,
        DEFAULT_REQUEST_TIMEOUT if target_checker is not None else 0,
    )
    worst_case_per_check = (
        max_attempts * attempt_cap
        + (max_attempts - 1) * max(retry_delay, blocked_retry_delay)
    )
    batches = math.ceil(len(products) / max_concurrent)
    per_round_timeout = batches * worst_case_per_check + 30
    round_number = 0

    async def _check(product):
        async with semaphore:
            try:
                product_checker = (
                    target_checker if is_target_url(product["url"]) else checker
                )
                result = await product_checker.check(
                    product["url"],
                    max_attempts=max_attempts,
                    retry_delay=retry_delay,
                    blocked_retry_delay=blocked_retry_delay,
                )
                return product, result, None
            except Exception as exc:  # noqa: BLE001 - isolate failures per product
                return product, None, exc

    webhook_lock = asyncio.Lock()

    async def _deliver(product, result):
        """send_alerts for one product; False (never an exception) if it failed."""
        try:
            return await send_alerts(
                name=product["name"],
                url=product["url"],
                details=result.details,
                desktop=False,  # one combined popup per round instead (see the loop)
                webhook_url=webhook,
                webhook_format=webhook_format,
                email_cfg=email_cfg,
                email_enabled=email_enabled,
                webhook_lock=webhook_lock,
            )
        except Exception:  # one failed alert must not stop the loop
            logger.exception("Sending notifications failed for %s", product["name"])
            return False

    # Products the retailer keeps blocking are paused for a while (see
    # blocked_pause_seconds): consecutive blocked rounds and when checks may resume.
    # Uses the monotonic clock: in memory only, and immune to clock changes.
    blocked_rounds = dict.fromkeys(urls, 0)
    paused_until = dict.fromkeys(urls, 0.0)

    # Only one notifier may run at a time per state file (two would overwrite each
    # other's state); without a state file, one per project folder. Either way two
    # copies would send every alert twice.
    lock_target = state_file or str(resolve_path(INSTANCE_LOCK_NAME))
    state_lock = StateLock(lock_target).acquire()
    allow_webhook_retry_waits()
    try:
        # Fail now, with instructions, if Chromium can't start (e.g. not installed),
        # instead of reporting every product as "unknown" every round.
        if needs_browser:
            await checker.start()
        last_in_stock, last_notification_time = load_state(state_file, urls)
        saved_state = (dict(last_in_stock), dict(last_notification_time))

        while True:
            # Cap each round so a hung check cannot block the loop forever, and rotate
            # the order so the same products aren't always the ones cut off.
            due = [
                product
                for product in rotated(products, round_number)
                if _monotonic() >= paused_until[product["url"]]
            ]
            results = await run_round(due, _check, per_round_timeout) if due else []
            round_number += 1

            pending_alerts = []  # (product, result, now) to send once all are processed
            for product, result, exc in results:
                url = product["url"]
                name = product["name"]

                if exc is not None:
                    logger.error("Error checking %s: %s", name, exc, exc_info=exc)
                    continue

                if result.status is StockStatus.BLOCKED:
                    blocked_rounds[url] += 1
                    pause = blocked_pause_seconds(blocked_rounds[url])
                    paused_until[url] = _monotonic() + pause
                    logger.warning(
                        "%s was blocked by the retailer %d round(s) in a row; pausing its "
                        "checks for %d min so the block can clear",
                        name,
                        blocked_rounds[url],
                        pause // 60,
                    )
                elif blocked_rounds[url]:
                    logger.info("%s is no longer blocked; checking it every round again", name)
                    blocked_rounds[url] = 0

                logger.info(
                    "checking stock for item: %s url=%s - status=%s, details=%s",
                    name,
                    url,
                    result.status.value,
                    result.details,
                )
                now = time.time()

                if result.status is StockStatus.OUT_OF_STOCK:
                    # The restock is over; a pending alert retry no longer applies.
                    alert_failures[url] = 0
                    alert_retry_at[url] = 0.0

                wants_alert = should_alert(
                    result.status, last_in_stock[url], last_notification_time[url], now, cooldown_seconds
                )
                if wants_alert and now < alert_retry_at[url]:
                    # An earlier attempt failed and its back-off hasn't passed yet. Keep the
                    # state unchanged so the alert is still pending for a later round.
                    logger.info(
                        "Alert for %s still pending after a failed delivery; next attempt in %ds",
                        name,
                        math.ceil(alert_retry_at[url] - now),
                    )
                    continue
                if wants_alert:
                    logger.info("In stock! %s", name)
                    # The state is updated once delivery is known (below).
                    pending_alerts.append((product, result, now))
                    continue
                last_in_stock[url] = next_stock_state(result.status, last_in_stock[url])

            # One desktop popup for the whole round. Popups each hold a thread while on
            # screen (about 10s), so one per product would trickle in for minutes during
            # a big restock and stack up on screen.
            if desktop and pending_alerts:
                _show_desktop_popup(*desktop_summary([
                    (product["name"], product["url"], result.details)
                    for product, result, _ in pending_alerts
                ]))

            # Send this round's alerts at the same time, so one slow delivery (a slow mail
            # server, say) doesn't hold up the others; webhook posts still go out one at
            # a time (see send_alerts' webhook_lock).
            deliveries = await asyncio.gather(
                *(_deliver(product, result) for product, result, _ in pending_alerts)
            )
            for (product, result, now), delivered in zip(pending_alerts, deliveries):
                url = product["url"]
                if delivered:
                    last_notification_time[url] = now
                    last_in_stock[url] = next_stock_state(result.status, last_in_stock[url])
                    alert_failures[url] = 0
                    alert_retry_at[url] = 0.0
                else:
                    # Don't record it as alerted: leave the remembered state and alert
                    # time unchanged so should_alert() fires again later, even with a
                    # cooldown of 0 (otherwise this restock would be missed). Retry
                    # after a growing delay rather than every round.
                    alert_failures[url] += 1
                    delay = alert_retry_delay(alert_failures[url])
                    alert_retry_at[url] = now + delay
                    logger.warning(
                        "Alert for %s not delivered (attempt %d); retrying in %ds",
                        product["name"],
                        alert_failures[url],
                        delay,
                    )

            current_state = (last_in_stock, last_notification_time)
            if current_state != saved_state and save_state(state_file, *current_state):
                saved_state = (dict(last_in_stock), dict(last_notification_time))

            await asyncio.sleep(jittered_interval(interval, jitter_percent))
    finally:
        # A webhook send waiting out a rate limit would otherwise delay exit by up to
        # a minute (Python waits for its worker thread).
        stop_webhook_retry_waits()
        _shutdown_desktop_notifications()
        await checker.aclose()
        if target_checker is not None:
            target_checker.close()
        if state_lock is not None:
            state_lock.release()


def cli(argv=None):
    """Command-line entry point. Returns the process exit code.

    Problems the user has to fix (config errors, a second running copy) are shown as
    one clear line rather than a traceback, and Ctrl+C stops quietly. Anything else is
    an unexpected failure and keeps its traceback.
    """
    args = parse_args(argv)
    configure_logging()
    try:
        if args.test_alert:
            return 0 if asyncio.run(run_test_alert()) else 1
        asyncio.run(main())
        return 0
    except (ConfigError, StateLockedError, BrowserUnavailableError) as exc:
        logger.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        logger.info("Stopped")
        return 130


if __name__ == "__main__":
    sys.exit(cli())
