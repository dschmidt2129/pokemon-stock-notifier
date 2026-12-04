import asyncio
import logging
import math
import time

from backends import notify_desktop, notify_email, notify_webhook
from checker import Checker, StockStatus
from config import build_product_list, load_config, validate_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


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


async def main():
    cfg = load_config()
    products = build_product_list(cfg)
    validate_config(cfg, products)
    interval = cfg.get("interval_seconds", 30)
    webhook = cfg.get("webhook_url")
    desktop = cfg.get("notify_desktop", True)
    email_cfg = cfg.get("email") or {}
    email_enabled = bool(email_cfg and any(email_cfg.get(k) for k in ("smtp_server", "from", "to")))

    cooldown_minutes = cfg.get("stock_notification_cooldown_minutes", 5)
    cooldown_seconds = cooldown_minutes * 60
    check_delay = cfg.get("check_delay_seconds", 5)
    checker_attempt_timeout = cfg.get("checker_attempt_timeout_seconds", 45)
    browser_concurrency = cfg.get("browser_concurrency", 2)
    checker = Checker(
        user_agent=cfg.get("user_agent"),
        load_wait=check_delay,
        attempt_timeout_seconds=checker_attempt_timeout,
        browser_concurrency=browser_concurrency,
    )
    last_in_stock = {product["url"]: False for product in products}
    last_notification_time = {product["url"]: 0.0 for product in products}

    logger.info("Starting notifier for %s products (every %ss)", len(products), interval)
    for product in products:
        logger.info(" - %s: %s", product["name"], product["url"])

    max_concurrent = min(len(products), browser_concurrency)
    semaphore = asyncio.Semaphore(max_concurrent)

    # Size the round cap from the worst case: every product exhausting all retries
    # (each attempt is already hard-capped by checker_attempt_timeout), run in
    # batches of max_concurrent, plus a little slack for context setup/teardown.
    max_retries = 3
    retry_delay = 3
    worst_case_per_check = max_retries * checker_attempt_timeout + (max_retries - 1) * retry_delay
    batches = math.ceil(len(products) / max_concurrent)
    per_round_timeout = batches * worst_case_per_check + 30
    round_number = 0

    async def _check(product):
        async with semaphore:
            try:
                result = await checker.check(
                    product["url"], max_retries=max_retries, retry_delay=retry_delay
                )
                return product, result, None
            except Exception as exc:  # noqa: BLE001 - isolate failures per product
                return product, None, exc

    try:
        while True:
            # Cap each round so a hung check cannot block the loop forever. Unlike threads,
            # asyncio tasks can be cancelled cleanly at their next await point on timeout.
            # Rotate the start position each round: the semaphore admits tasks in creation
            # order, so without rotation the same tail products would be the ones cancelled
            # every time a round runs long.
            offset = round_number % len(products)
            round_number += 1
            ordered = products[offset:] + products[:offset]
            tasks = [asyncio.create_task(_check(p)) for p in ordered]
            try:
                done, pending = await asyncio.wait(tasks, timeout=per_round_timeout)
                if pending:
                    logger.warning(
                        "Round timed out after %ss — %s product check(s) still running; cancelling them",
                        per_round_timeout,
                        len(pending),
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

                for task in done:
                    product, result, exc = task.result()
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

                    should_notify = False
                    if result.status is StockStatus.IN_STOCK and (
                        not last_in_stock[url]
                        or cooldown_seconds
                        and now - last_notification_time[url] >= cooldown_seconds
                    ):
                        should_notify = True

                    if should_notify:
                        title = f"{name} In Stock"
                        message = f"{result.details} -- {url}"
                        logger.info("In stock! %s", title)
                        try:
                            if desktop:
                                await asyncio.to_thread(notify_desktop, title, message)
                            if webhook:
                                await asyncio.to_thread(
                                    notify_webhook,
                                    webhook,
                                    {"title": title, "message": message, "url": url, "product": name},
                                )
                            if email_enabled:
                                body = render_email_body(email_cfg.get("body", ""), name, url)
                                await asyncio.to_thread(notify_email, email_cfg, title, message, body)
                        except Exception:  # noqa: BLE001 - one failed alert must not stop the loop
                            logger.exception("Sending notifications failed for %s", name)
                        last_notification_time[url] = now

                    if result.status in (StockStatus.IN_STOCK, StockStatus.OUT_OF_STOCK):
                        last_in_stock[url] = result.status is StockStatus.IN_STOCK
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()

            await asyncio.sleep(interval)
    finally:
        await checker.aclose()


if __name__ == "__main__":
    asyncio.run(main())
