import argparse
import asyncio
import logging
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from backends import (
    build_webhook_payload,
    install_log_redaction,
    notify_desktop,
    notify_email,
    notify_webhook,
)
from checker import Checker, StockStatus
from config import (
    DEFAULT_STATE_FILE,
    build_product_list,
    load_config,
    resolve_path,
    validate_config,
)
from state import load_state, save_state

logger = logging.getLogger(__name__)


def configure_logging(level=logging.INFO):
    """Set up console logging. Called by the entry point only, so importing this module
    (e.g. from tests or another script) never changes the importer's logging setup."""
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(message)s")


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
):
    """Send the in-stock alert for one product.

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
        _start_background(
            asyncio.get_running_loop().run_in_executor(
                _get_desktop_executor(), notify_desktop, title, message
            )
        )

    if not webhook_url and not email_enabled:
        return True

    if webhook_url:
        payload = build_webhook_payload(webhook_format, title, details, url, name)
        if await asyncio.to_thread(notify_webhook, webhook_url, payload):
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
    Returns True if every configured webhook/email channel succeeded.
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
        await desktop_task
        logger.info("Test alert: desktop notification sent (check your screen)")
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
    install_log_redaction([cfg.get("webhook_url")])
    return await send_test_alert(cfg)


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
    interval = cfg.get("interval_seconds", 30)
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
    checker_attempt_timeout = cfg.get("checker_attempt_timeout_seconds", 45)
    browser_concurrency = cfg.get("browser_concurrency", 2)
    checker = Checker(
        user_agent=cfg.get("user_agent"),
        attempt_timeout_seconds=checker_attempt_timeout,
    )
    # Restore what was in stock and when it was last alerted, so a restart doesn't
    # re-alert everything that is in stock (an empty state_file disables this).
    state_file = cfg.get("state_file", DEFAULT_STATE_FILE)
    if state_file:
        state_file = str(resolve_path(state_file))
    urls = [product["url"] for product in products]
    last_in_stock, last_notification_time = load_state(state_file, urls)
    saved_state = (dict(last_in_stock), dict(last_notification_time))
    # Back-off for alerts that couldn't be delivered: consecutive failures per URL and
    # the earliest time the next attempt may be made. Kept in memory only, so a restart
    # retries straight away.
    alert_failures = dict.fromkeys(urls, 0)
    alert_retry_at = dict.fromkeys(urls, 0.0)

    logger.info("Starting notifier for %s products (every %ss)", len(products), interval)
    for product in products:
        logger.info(" - %s: %s", product["name"], product["url"])

    max_concurrent = min(len(products), browser_concurrency)
    semaphore = asyncio.Semaphore(max_concurrent)

    # Size the round cap from the worst case: every product exhausting all retries
    # (each attempt is already hard-capped by checker_attempt_timeout), run in
    # batches of max_concurrent, plus a little slack for context setup/teardown.
    max_attempts = cfg.get("checker_max_attempts", 3)
    retry_delay = cfg.get("checker_retry_delay_seconds", 3)
    worst_case_per_check = max_attempts * checker_attempt_timeout + (max_attempts - 1) * retry_delay
    batches = math.ceil(len(products) / max_concurrent)
    per_round_timeout = batches * worst_case_per_check + 30
    round_number = 0

    async def _check(product):
        async with semaphore:
            try:
                result = await checker.check(
                    product["url"], max_attempts=max_attempts, retry_delay=retry_delay
                )
                return product, result, None
            except Exception as exc:  # noqa: BLE001 - isolate failures per product
                return product, None, exc

    try:
        while True:
            # Cap each round so a hung check cannot block the loop forever, and rotate
            # the order so the same products aren't always the ones cut off.
            results = await run_round(
                rotated(products, round_number), _check, per_round_timeout
            )
            round_number += 1

            for product, result, exc in results:
                url = product["url"]
                name = product["name"]

                if exc is not None:
                    logger.error("Error checking %s: %s", name, exc, exc_info=exc)
                    continue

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

                alert_undelivered = False
                wants_alert = should_alert(
                    result.status, last_in_stock[url], last_notification_time[url], now, cooldown_seconds
                )
                if wants_alert and now < alert_retry_at[url]:
                    # An earlier attempt failed and its back-off hasn't passed yet. Keep the
                    # state unchanged so the alert is still pending for a later round.
                    alert_undelivered = True
                elif wants_alert:
                    logger.info("In stock! %s", name)
                    delivered = False
                    try:
                        delivered = await send_alerts(
                            name=name,
                            url=url,
                            details=result.details,
                            desktop=desktop,
                            webhook_url=webhook,
                            webhook_format=webhook_format,
                            email_cfg=email_cfg,
                            email_enabled=email_enabled,
                        )
                    except Exception:  # one failed alert must not stop the loop
                        logger.exception("Sending notifications failed for %s", name)
                    if delivered:
                        last_notification_time[url] = now
                        alert_failures[url] = 0
                        alert_retry_at[url] = 0.0
                    else:
                        # Don't record it as alerted: leave the remembered state and alert
                        # time unchanged so should_alert() fires again later, even with a
                        # cooldown of 0 (otherwise this restock would be missed). Retry
                        # after a growing delay rather than every round.
                        alert_undelivered = True
                        alert_failures[url] += 1
                        delay = alert_retry_delay(alert_failures[url])
                        alert_retry_at[url] = now + delay
                        logger.warning(
                            "Alert for %s not delivered (attempt %d); retrying in %ds",
                            name,
                            alert_failures[url],
                            delay,
                        )

                if not alert_undelivered:
                    last_in_stock[url] = next_stock_state(result.status, last_in_stock[url])

            current_state = (last_in_stock, last_notification_time)
            if current_state != saved_state and save_state(state_file, *current_state):
                saved_state = (dict(last_in_stock), dict(last_notification_time))

            await asyncio.sleep(interval)
    finally:
        _shutdown_desktop_notifications()
        await checker.aclose()


if __name__ == "__main__":
    args = parse_args()
    configure_logging()
    if args.test_alert:
        sys.exit(0 if asyncio.run(run_test_alert()) else 1)
    asyncio.run(main())
