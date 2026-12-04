import asyncio
import logging
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlparse

import requests
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from playwright_stealth import Stealth


class StockStatus(str, Enum):
    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class StockResult:
    status: StockStatus
    details: str
    source: str = "browser"

# Candidate selectors in priority order.
# Target occasionally renames these; extend the list if a new attribute is discovered.
_CART_BUTTON_DATA_TESTS = [
    "shippingButton",
    "addToCartButton",
    "orderPickupButton",
    "fulfillmentAddToCartButton",
]
_CART_BUTTON_SELECTORS = [f'button[data-test="{dt}"]' for dt in _CART_BUTTON_DATA_TESTS]
_CART_BUTTON_COMBINED = ", ".join(_CART_BUTTON_SELECTORS)
_WALMART_CART_BUTTON_SELECTORS = [
    'button[data-automation-id="add-to-cart"]',
    'button[data-automation-id="atc-button"]',
    'button[data-automation-id="shippingButton"]',
    'button[data-testid*="add-to-cart" i]',
    'button[aria-label*="add to cart" i]',
]

_OUT_OF_STOCK_TERMS = [
    "alternative",
    "alternatives",
    "sold out",
    "out of stock",
    "check stores",
    "check nearby stores",
    "notify me",
    "see similar",
    "currently out of stock",
    "unavailable",
]
# Page-level phrases strong enough to call an item out of stock, used *only* when no
# add-to-cart control exists at all. Deliberately narrower than _OUT_OF_STOCK_TERMS.
_PAGE_OUT_OF_STOCK_TERMS = [
    "currently out of stock",
    "out of stock",
    "sold out",
]
_BOT_CHECK_TERMS = [
    "robot or human",
    "verify you are human",
    "verify you're human",
    "are you a robot",
    "captcha",
]

# Resource types that never affect add-to-cart button state/visibility but make up the
# bulk of page weight; blocking them cuts CPU, RAM and load time per check considerably.
_BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
_BLOCKED_DOMAINS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "facebook.net",
    "connect.facebook.net",
    "criteo.com",
    "adsrvr.org",
    "scorecardresearch.com",
    "quantserve.com",
    "hotjar.com",
    "clarity.ms",
    "bat.bing.com",
    "analytics.tiktok.com",
    "newrelic.com",
    "nr-data.net",
)

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

logger = logging.getLogger(__name__)
stealth = Stealth()


def _should_block_request(request):
    if request.resource_type in _BLOCKED_RESOURCE_TYPES:
        return True
    return any(domain in request.url for domain in _BLOCKED_DOMAINS)


async def _route_handler(route):
    if _should_block_request(route.request):
        await route.abort()
    else:
        await route.continue_()


class Checker:
    """Async Playwright-backed stock checker.

    A single Chromium browser is launched lazily and shared across every check
    (only a fresh, isolated BrowserContext is created/closed per check) instead
    of launching/closing a whole browser process per product per round.
    """

    # buffer wait is not working when checking the page contents.  need to find different solution
    def __init__(
        self,
        user_agent=None,
        timeout=10,
        load_wait=0,
        buffer_wait=0,
        attempt_timeout_seconds=45,
        browser_concurrency=2,
    ):
        self.user_agent = user_agent or _DEFAULT_USER_AGENT
        self.timeout = timeout
        self.load_wait = load_wait
        self.buffer_wait = buffer_wait
        self.attempt_timeout_seconds = attempt_timeout_seconds
        self.browser_concurrency = browser_concurrency
        self._playwright = None
        self._browser = None
        self._browser_lock = asyncio.Lock()
        # Number of checks currently using the shared browser, and whether a restart
        # (requested after a timeout) is waiting for them to finish.
        self._active_checks = 0
        self._restart_pending = False

    async def _ensure_browser(self):
        async with self._browser_lock:
            if self._browser is None or not self._browser.is_connected():
                # Tear down any stale browser *and* its Playwright driver so restarts
                # don't leak a driver process each time.
                await self._close_browser_and_playwright()
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--disable-dev-shm-usage",
                        "--no-sandbox",
                        # Headless Chromium still spins up GPU/audio/background timer work by
                        # default; disabling it lowers idle CPU and RAM for the shared instance.
                        "--disable-gpu",
                        "--mute-audio",
                        "--disable-background-timer-throttling",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-renderer-backgrounding",
                        "--disable-extensions",
                    ],
                )
        return self._browser

    async def _close_browser_and_playwright(self):
        """Close the current browser and stop its Playwright driver. Caller holds the lock."""
        browser, self._browser = self._browser, None
        playwright, self._playwright = self._playwright, None
        if browser is not None:
            try:
                await browser.close()
            except (PlaywrightError, RuntimeError, OSError) as exc:
                logger.warning("Failed to close browser during reset: %s", exc)
        if playwright is not None:
            try:
                await playwright.stop()
            except (PlaywrightError, RuntimeError, OSError) as exc:
                logger.debug("Failed to stop Playwright during reset: %s", exc)

    async def _reset_browser(self, expected_browser=None):
        """Discard a crashed browser so the next retry creates a clean instance.

        When ``expected_browser`` is given, the reset only happens if that browser is
        still the shared one. This stops a check from tearing down a browser that a
        concurrent check has already replaced, and avoids repeated resets.
        """
        async with self._browser_lock:
            if expected_browser is not None and self._browser is not expected_browser:
                return
            await self._close_browser_and_playwright()

    async def aclose(self):
        """Tear down the shared browser/Playwright instance. Call on process shutdown."""
        await self._reset_browser()

    def _button_is_visible(self, button):
        logger.info("Checking button visibility")
        if button.get("hidden"):
            logger.info("Button is hidden due to 'hidden' attribute")
            return False
        logger.info("Button does not have 'hidden' attribute, assuming it is visible")
        return True

    def _find_out_of_stock_term(self, *parts):
        combined = " ".join(str(part or "").strip().lower() for part in parts)
        for term in _OUT_OF_STOCK_TERMS:
            if term in combined:
                return term
        return None

    def _button_indicates_out_of_stock(self, button):
        # Only the button's own text/attributes are considered. Page-wide text is far
        # too noisy ("Pickup unavailable", "See similar items" carousels, etc.) and
        # would mark purchasable items as out of stock.
        if not button:
            return False
        matched_term = self._find_out_of_stock_term(
            button.get("text"),
            button.get("aria_label") or button.get("aria-label"),
            button.get("data_test") or button.get("data-test"),
        )
        return matched_term is not None

    async def _handle_indicates_out_of_stock(self, handle):
        if not handle:
            return False
        try:
            text = await handle.inner_text()
            aria_label = await handle.get_attribute("aria-label")
            data_test = await handle.get_attribute("data-test")
            matched_term = self._find_out_of_stock_term(text, aria_label, data_test)
            return matched_term is not None
        except (AttributeError, PlaywrightError, RuntimeError):
            return False

    async def _get_page_out_of_stock_term(self, page):
        """Return a strong out-of-stock phrase from the page text, if any.

        Only consulted when no add-to-cart control exists, so it uses the narrow
        _PAGE_OUT_OF_STOCK_TERMS list rather than the button term list.
        """
        try:
            page_text = await page.evaluate(
                "() => document.body ? document.body.innerText : ''"
            )
        except (AttributeError, PlaywrightError, RuntimeError):
            return None

        lowered = str(page_text or "").lower()
        matched_term = next((term for term in _PAGE_OUT_OF_STOCK_TERMS if term in lowered), None)
        if matched_term:
            logger.info("Page text indicates out of stock: %s", matched_term)
        return matched_term

    async def _get_bot_check_signal(self, page):
        try:
            title = await page.title()
            body_text = await page.evaluate(
                "() => document.body ? document.body.innerText : ''"
            )
        except (AttributeError, PlaywrightError, RuntimeError):
            return None

        combined_text = f"{title} {body_text}".lower()
        return next((term for term in _BOT_CHECK_TERMS if term in combined_text), None)

    async def _handle_is_visible(self, handle):
        if not handle:
            return False
        try:
            return await handle.is_visible()
        except (AttributeError, PlaywrightError, RuntimeError):
            return False

    async def _handle_is_enabled(self, handle):
        if not handle:
            return False
        try:
            return await handle.is_enabled()
        except (AttributeError, PlaywrightError, RuntimeError):
            return False

    async def _select_cart_button_handle(self, page, selectors=None):
        selectors = selectors or _CART_BUTTON_SELECTORS
        fallback_selector = None
        fallback_handle = None
        fallback_visible = False

        for sel in selectors:
            for handle in await page.query_selector_all(sel):
                is_visible = await self._handle_is_visible(handle)
                is_enabled = await self._handle_is_enabled(handle)
                is_out_of_stock = await self._handle_indicates_out_of_stock(handle)

                if is_visible and is_enabled and not is_out_of_stock:
                    logger.info("Resolved active buy add-to-cart selector: %s", sel)
                    return sel, handle

                if is_visible and (fallback_handle is None or not fallback_visible):
                    fallback_selector = sel
                    fallback_handle = handle
                    fallback_visible = True
                    logger.info(
                        "Found visible cart candidate with fallback state: selector=%s enabled=%s out_of_stock=%s",
                        sel,
                        is_enabled,
                        is_out_of_stock,
                    )

                if fallback_handle is None:
                    fallback_selector = sel
                    fallback_handle = handle

        if fallback_handle:
            logger.info(
                "No active buy button found; using fallback cart button selector: %s",
                fallback_selector,
            )

        return fallback_selector, fallback_handle

    def _selectors_for_url(self, url):
        hostname = (urlparse(url).hostname or "").lower()
        if hostname == "walmart.com" or hostname.endswith(".walmart.com"):
            return _WALMART_CART_BUTTON_SELECTORS
        return _CART_BUTTON_SELECTORS

    def fetch(self, url):
        headers = {"User-Agent": self.user_agent}
        resp = requests.get(url, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        return resp.text

    async def get_target_cart_button(self, url):
        """Run one browser check, tracking it so a pending restart never kills it."""
        self._active_checks += 1
        try:
            return await self._run_cart_button_check(url)
        finally:
            self._active_checks -= 1
            await self._maybe_run_pending_restart()

    async def _maybe_run_pending_restart(self):
        """Restart the shared browser if one was requested and no check is using it."""
        if self._restart_pending and self._active_checks == 0:
            self._restart_pending = False
            logger.info("Restarting the shared browser now that no checks are running")
            await self._reset_browser()

    async def _run_cart_button_check(self, url):
        browser = await self._ensure_browser()
        cart_selectors = self._selectors_for_url(url)
        cart_selector_combined = ", ".join(cart_selectors)
        btn_info = None
        click_ok = False
        context = await browser.new_context(
            user_agent=self.user_agent,
            viewport={"width": 1280, "height": 720},
        )
        try:
            # Remove the navigator.webdriver flag that headless Chrome exposes
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
            )
            # Skip images/fonts/media and known tracker domains — they don't affect
            # button state but account for most of a retail page's load time/CPU/RAM.
            await context.route("**/*", _route_handler)

            page = await context.new_page()
            await stealth.apply_stealth_async(page)
            print(f"Navigating to: {url}")
            # Explicit 30-second navigation timeout so a stalled connection cannot
            # block the task indefinitely.
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)

            bot_check_signal = await self._get_bot_check_signal(page)
            if bot_check_signal:
                logger.warning(
                    "Bot-check page detected (%s); treating result as blocked: %s",
                    bot_check_signal,
                    url,
                )
                return None, None

            # Target's Add to Cart button relies on data attributes.
            # We wait until any known candidate selector renders.
            # Target also applies dynamic content loading, so we wait for the button to appear and is clickable
            try:
                await page.wait_for_selector(cart_selector_combined, timeout=10000)
                logger.info("Add to cart button selector found on the page.")
            except PlaywrightError:
                print("Timeout waiting for the add to cart button element.")

            # Target shows a bot-detection challenge ("Loading screen / Almost there...")
            # inside a floating UI portal overlay before revealing the real page state.
            # On fast machines this overlay is still active when the click is attempted,
            # causing false results.  Wait for it to clear before proceeding.
            try:
                portal_text = await page.evaluate("""
                    () => Array.from(document.querySelectorAll('[data-floating-ui-portal]'))
                              .map(p => p.textContent.trim().toLowerCase()).join(' ')
                """)
                bot_check_signals = ["loading screen", "almost there", "thank you for your patience", "loading content"]
                if any(s in portal_text for s in bot_check_signals):
                    logger.info("Target bot-check overlay detected; waiting for it to clear")
                    try:
                        await page.wait_for_selector(".styles_overlay__AJMdo", state="hidden", timeout=8000)
                        logger.info("Bot-check overlay cleared")
                        # After the challenge clears, Target re-renders the page and makes stock
                        # API calls.  Wait for network idle so the button reaches its final state.
                        try:
                            await page.wait_for_load_state("networkidle", timeout=5000)
                            logger.info("Network idle reached after bot-check — stock state is final")
                        except (PlaywrightError, RuntimeError, asyncio.TimeoutError):
                            logger.info("Network idle timeout after bot-check; proceeding")
                        # Re-wait for the shipping button in its final post-render state
                        try:
                            await page.wait_for_selector(cart_selector_combined, timeout=8000)
                            logger.info("Shipping button confirmed present after bot-check re-render")
                        except (PlaywrightError, RuntimeError, asyncio.TimeoutError):
                            logger.info("Shipping button not found after bot-check re-render; using current state")
                    except (PlaywrightError, RuntimeError, asyncio.TimeoutError) as overlay_e:
                        logger.warning("Bot-check overlay did not clear (bot likely blocked request): %s", overlay_e)
                        return None, None
            except (PlaywrightError, RuntimeError, asyncio.TimeoutError) as bot_e:
                logger.info("Bot-check overlay evaluation error: %s", bot_e)

            # Resolve whichever known selector is present on the page.
            _, element_handle = await self._select_cart_button_handle(
                page, cart_selectors
            )
            click_inconclusive = False

            if not element_handle:
                # With no cart control at all, a strong page-level phrase is the only
                # remaining stock signal. Report it so the caller can classify the
                # product as out of stock rather than unknown.
                page_stock_term = await self._get_page_out_of_stock_term(page)
                if page_stock_term:
                    btn_info = {"found": False, "page_stock_term": page_stock_term}
                # Dump all button data-test attributes to help diagnose selector changes
                try:
                    all_dt = await page.evaluate(
                        "() => Array.from(document.querySelectorAll('button[data-test]'))"
                        ".map(b => b.getAttribute('data-test'))"
                    )
                    logger.warning(
                        "No known add-to-cart selector matched. "
                        "Button data-test values on page: %s",
                        all_dt,
                    )
                except (PlaywrightError, RuntimeError) as diag_e:
                    logger.warning("Could not read button data-test values: %s", diag_e)
                logger.info("Playwright could not find button element for clicking")
            else:
                try:
                    if await self._handle_indicates_out_of_stock(element_handle):
                        logger.info("Button text indicates out-of-stock or alternative; skipping click test")
                        click_ok = False
                    elif not await self._handle_is_visible(element_handle):
                        logger.info("Button is not visible; skipping click test")
                        click_ok = False
                    elif not await self._handle_is_enabled(element_handle):
                        logger.info("Button is not enabled; skipping click test")
                        click_ok = False
                    else:
                        await element_handle.click(timeout=3000)
                        logger.info("Normal Playwright click succeeded — button appears enabled")
                        click_ok = True
                except (PlaywrightError, RuntimeError, asyncio.TimeoutError) as e:
                    err_text = str(e)
                    logger.info("Normal Playwright click failed: %s", err_text)
                    if "intercepts pointer events" in err_text or "intercepting pointer events" in err_text:
                        # The floating UI portal overlay is Target's mechanism for blocking
                        # the button (e.g. item sold out, not available for shipping).
                        # The button itself has no HTML `disabled` attribute regardless of
                        # stock state, so bypassing the overlay always produces a false
                        # positive.  Log the portal content for diagnostics, then treat
                        # a persistent overlay as "button unavailable".
                        portal_info = await page.evaluate("""
                            () => Array.from(document.querySelectorAll('[data-floating-ui-portal]'))
                                      .map(p => ({ id: p.id, text: p.textContent.trim().substring(0, 300) }))
                        """)
                        logger.info("Floating UI portal(s) blocking button: %s", portal_info)
                        logger.info("Overlay persistently intercepts button after page load — treating button as unavailable")
                    else:
                        # e.g. a click timeout or a detached element: this says nothing
                        # about stock, so the result must not be reported as out of stock.
                        click_inconclusive = True
                        logger.info("Click failed for a reason other than overlay interception; result is inconclusive")

            logger.info("Button Click Check Result: %s", "Enabled" if click_ok else "Disabled or Not Found")

            # Extract button attributes directly from the Playwright handle —
            # avoids serialising the full page HTML and parsing it with BeautifulSoup.
            if element_handle:
                try:
                    # Re-evaluate the active cart control after any page re-render.
                    _, fresh_handle = await self._select_cart_button_handle(
                        page, cart_selectors
                    )
                    if fresh_handle:
                        element_handle = fresh_handle
                    btn_info = {
                        "hidden": (await element_handle.get_attribute("hidden")) is not None,
                        "text": ((await element_handle.inner_text()) or "").strip().lower(),
                        "aria_label": ((await element_handle.get_attribute("aria-label")) or "").strip(),
                        "class": ((await element_handle.get_attribute("class")) or ""),
                        "id": ((await element_handle.get_attribute("id")) or ""),
                        "data_test": ((await element_handle.get_attribute("data-test")) or ""),
                        "click_inconclusive": click_inconclusive,
                    }
                    logger.info("Button attributes extracted: data-test=%r", btn_info["data_test"])
                except (AttributeError, PlaywrightError, RuntimeError) as attr_e:
                    logger.warning("Could not read button attributes from handle: %s", attr_e)
        except Exception:
            if not browser.is_connected():
                logger.warning("Shared Chromium browser disconnected; scheduling restart")
                await self._reset_browser(expected_browser=browser)
            raise
        finally:
            try:
                await context.close()
            except Exception:
                logger.debug("Browser context was already closed during cleanup", exc_info=True)
        return btn_info, click_ok

    async def _get_target_cart_button_with_timeout(self, url, attempt_timeout_seconds):
        """Run a single Playwright check with a hard timeout, cancelling it if exceeded."""
        try:
            return await asyncio.wait_for(
                self.get_target_cart_button(url), timeout=attempt_timeout_seconds
            )
        except asyncio.TimeoutError:
            # The browser may be hung, so restart it, but never underneath other checks
            # that are still using it: defer until the last active check finishes.
            self._restart_pending = True
            if self._active_checks == 0:
                logger.warning("Stock check timed out; restarting the shared browser")
            else:
                logger.warning(
                    "Stock check timed out; browser restart deferred until %d running check(s) finish",
                    self._active_checks,
                )
            await self._maybe_run_pending_restart()
            raise TimeoutError(
                f"get_target_cart_button exceeded {attempt_timeout_seconds}s for {url}"
            )

    async def is_in_stock(self, url, max_retries=3, retry_delay=3, attempt_timeout_seconds=None):
        """Legacy API: return ``(in_stock, details)``."""
        result = await self.check(
            url,
            max_retries=max_retries,
            retry_delay=retry_delay,
            attempt_timeout_seconds=attempt_timeout_seconds,
        )
        return result.status is StockStatus.IN_STOCK, result.details

    async def check(self, url, max_retries=3, retry_delay=3, attempt_timeout_seconds=None):
        """Return a four-state StockResult for ``url``.

        The status is decided directly from the check's outcome, never inferred from
        the wording of the details message.
        """
        # Retry on transient Playwright errors (e.g. "Target crashed", "Target page closed")
        # or a stalled attempt; each retry opens a fresh context on the shared browser.
        if attempt_timeout_seconds is None:
            attempt_timeout_seconds = self.attempt_timeout_seconds

        add_button, click_ok = None, False
        for attempt in range(1, max_retries + 1):
            try:
                add_button, click_ok = await self._get_target_cart_button_with_timeout(
                    url, attempt_timeout_seconds
                )
                if add_button is None and click_ok is None:
                    # Bot-check overlay was never cleared; retry after a delay
                    logger.warning(
                        "Bot-check blocked attempt %d/%d for %s; retrying in %ss…",
                        attempt, max_retries, url, retry_delay,
                    )
                    if attempt < max_retries:
                        await asyncio.sleep(retry_delay)
                        continue
                    else:
                        logger.error("All %d attempts blocked by bot-check for %s", max_retries, url)
                        return StockResult(
                            StockStatus.BLOCKED, "Bot-check overlay blocked all attempts"
                        )
                break
            except Exception as exc:  # noqa: BLE001 - retry all transient checker failures
                logger.warning(
                    "get_target_cart_button attempt %d/%d failed for %s: %s",
                    attempt, max_retries, url, exc,
                )
                if attempt < max_retries:
                    logger.info("Retrying in %ss…", retry_delay)
                    await asyncio.sleep(retry_delay)
                else:
                    logger.error("All %d attempts failed for %s", max_retries, url)
                    return StockResult(
                        StockStatus.UNKNOWN,
                        f"Checker failed after {max_retries} attempts: {exc}",
                    )

        if add_button is not None and add_button.get("found") is False:
            term = add_button.get("page_stock_term") or "out of stock"
            logger.info("No add-to-cart control and page says %r: out of stock", term)
            return StockResult(
                StockStatus.OUT_OF_STOCK,
                f"No add-to-cart button found and the page says: {term}",
            )

        if add_button is not None:
            logger.info("Add-to-cart button found, checking visibility and enabled state")
            is_visible = self._button_is_visible(add_button)
            btn_text = add_button["text"]
            aria_label = add_button["aria_label"]
            logger.info(
                "Found add-to-cart button: class=%s, id=%r, data-test=%r, disabled=%s, hidden=%s",
                add_button["class"],
                add_button["id"],
                add_button["data_test"],
                not click_ok,
                not is_visible,
            )
            if self._button_indicates_out_of_stock(add_button):
                logger.info("Add-to-cart button indicates out of stock or alternative: %r / %r", btn_text, aria_label)
                stock_signal = btn_text or aria_label or "out of stock"
                return StockResult(
                    StockStatus.OUT_OF_STOCK,
                    f"Found button, but it indicates item is out of stock or alternative: {stock_signal}",
                )
            if not click_ok and add_button.get("click_inconclusive"):
                logger.info("Add-to-cart click failed for a non-stock reason; result unknown")
                return StockResult(
                    StockStatus.UNKNOWN,
                    "Found add-to-cart button, but the click test was inconclusive",
                )
            if not click_ok:
                logger.info("Add-to-cart button is disabled")
                return StockResult(
                    StockStatus.OUT_OF_STOCK, "Found add-to-cart button, but it is disabled"
                )
            if not is_visible:
                logger.info("Add-to-cart button is hidden")
                return StockResult(
                    StockStatus.OUT_OF_STOCK, "Found add-to-cart button, but it is not visible"
                )

            logger.info("Playwright click indicated the button is enabled: ITEM IS IN STOCK")
            return StockResult(
                StockStatus.IN_STOCK,
                f"Found enabled add-to-cart button (click succeeded): {btn_text or aria_label}",
            )

        logger.info("No add-to-cart button found")
        try:
            # requests is blocking; run it in a worker thread so it doesn't stall
            # the other concurrent checks on the event loop.
            snippet = (await asyncio.to_thread(self.fetch, url))[:200]
        except requests.RequestException:
            snippet = ""
        return StockResult(StockStatus.UNKNOWN, f"No clear stock indicators. Snippet: {snippet}")
