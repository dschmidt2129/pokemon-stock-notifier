import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from playwright_stealth import Stealth


class StockStatus(str, Enum):
    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


class BrowserUnavailableError(RuntimeError):
    """Chromium could not be started (most often: not installed for this Playwright)."""


class AttemptOutOfTimeError(Exception):
    """A check ran out of its time budget part-way. Deliberately not a TimeoutError or
    RuntimeError, so the page check's own ``except`` clauses don't swallow it; check()
    retries the attempt like any other failure."""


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
    "complete the captcha",
    "solve the captcha",
    "captcha challenge",
]
# A bare "captcha" counts only in the page *title*: in the body it also appears in
# ordinary notices such as "This site is protected by reCAPTCHA", which would otherwise
# mark a normal product page as blocked forever.
_BOT_CHECK_TITLE_TERMS = [*_BOT_CHECK_TERMS, "captcha"]

# Target's interim "please wait" overlay (shown in a floating-UI portal while its bot
# check runs) is recognised by its text, which is stabler than its generated CSS classes.
_OVERLAY_LOADING_SIGNALS = (
    "loading screen",
    "almost there",
    "thank you for your patience",
    "loading content",
)
_PORTAL_TEXT_JS = """
    () => Array.from(document.querySelectorAll('[data-floating-ui-portal]'))
              .map(p => p.textContent.trim().toLowerCase()).join(' ')
"""
# True once no portal shows any of the loading signals (passed in as the argument).
_OVERLAY_CLEARED_JS = """
    (signals) => {
        const text = Array.from(document.querySelectorAll('[data-floating-ui-portal]'))
            .map(p => p.textContent.trim().toLowerCase()).join(' ');
        return !signals.some(s => text.includes(s));
    }
"""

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

_USER_AGENT_TEMPLATE = (
    "Mozilla/5.0 ({platform}) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
)
# The platform part of a desktop Chrome User-Agent, per OS (Chrome reports these frozen
# values on every version of each OS).
_UA_PLATFORMS = {
    "win32": "Windows NT 10.0; Win64; x64",
    "darwin": "Macintosh; Intel Mac OS X 10_15_7",
    "linux": "X11; Linux x86_64",
}
# Only used if the browser's version can't be read.
_FALLBACK_CHROME_MAJOR = "131"


def default_user_agent(browser_version=None, platform=None):
    """A desktop Chrome User-Agent matching the running Chromium's version and OS.

    Headless Chromium's own User-Agent says "HeadlessChrome", so it is replaced. The
    replacement must claim the *real* version and OS: Chromium still reports both in
    other places (the Sec-CH-UA request headers, navigator.platform and
    navigator.userAgentData), and a mismatch there is an easy bot signal. Chrome itself
    reports minor versions as 0.0.0.
    """
    major = ""
    if isinstance(browser_version, str):
        major = browser_version.split(".", 1)[0]
    if not major.isdigit():
        major = _FALLBACK_CHROME_MAJOR
    platform = platform or sys.platform
    ua_platform = next(
        (value for prefix, value in _UA_PLATFORMS.items() if platform.startswith(prefix)),
        _UA_PLATFORMS["linux"],
    )
    return _USER_AGENT_TEMPLATE.format(platform=ua_platform, major=major)

logger = logging.getLogger(__name__)
stealth = Stealth()


_SNIPPET_LENGTH = 200
# Seconds to wait before retrying after a bot-check page (config:
# checker_blocked_retry_delay_seconds).
DEFAULT_BLOCKED_RETRY_DELAY = 15
# Hard limit for one browser check (config: checker_attempt_timeout_seconds). The
# check's own waits add up to about 67s at most (page load 30s, button 10s, Target's
# loading overlay 8+5+8s, two 3s click tests), so this leaves them room to finish.
DEFAULT_ATTEMPT_TIMEOUT = 75
# Seconds of each attempt's time limit kept back for closing the browser context, so the
# check's own waits run out first and the attempt ends cleanly instead of being cut off.
_ATTEMPT_CLEANUP_RESERVE = 5
# The shared browser is replaced after this long: a Chromium process left running for
# days slowly grows in memory, and a fresh one also starts with a clean slate.
DEFAULT_BROWSER_MAX_AGE_SECONDS = 4 * 60 * 60
# HTTP statuses that mean the retailer refused the request (access denied, rate limited).
_BLOCKED_HTTP_STATUSES = (403, 429)
# Click-test outcomes that may only mean the page was still settling, so the click test
# is repeated once on the button's current state. (An out-of-stock label or a blocking
# overlay is a real answer and is not retried.)
_RETESTABLE_CLICK_OUTCOMES = ("hidden", "disabled", "inconclusive")


def _monotonic():
    """time.monotonic, behind a name tests can patch without touching asyncio's clock."""
    return time.monotonic()


def _snippet(text, length=_SNIPPET_LENGTH):
    """First ``length`` characters of ``text`` with whitespace collapsed, for log details."""
    collapsed = " ".join(str(text or "").split())
    return collapsed if len(collapsed) <= length else collapsed[: length - 1] + "…"


def _host_matches(hostname, domain):
    return hostname == domain or hostname.endswith("." + domain)


def _should_block_request(request):
    if request.resource_type in _BLOCKED_RESOURCE_TYPES:
        return True
    # Match on the request's host only. A substring test on the whole URL would also
    # match a tracker domain inside a query string and abort the product page itself.
    hostname = (urlparse(request.url).hostname or "").lower()
    return any(_host_matches(hostname, domain) for domain in _BLOCKED_DOMAINS)


async def _route_handler(route):
    # Requests still in flight when the check ends are routed after the context has
    # closed; Playwright then raises here, in a task nobody awaits ("Future exception
    # was never retrieved"). Nothing is left to do for such a request, so ignore it.
    try:
        if _should_block_request(route.request):
            await route.abort()
        else:
            await route.continue_()
    except PlaywrightError:
        pass


class Checker:
    """Async Playwright-backed stock checker.

    A single Chromium browser is launched lazily and shared across every check
    (only a fresh, isolated BrowserContext is created/closed per check) instead
    of launching/closing a whole browser process per product per round.
    """

    def __init__(
        self,
        user_agent=None,
        attempt_timeout_seconds=DEFAULT_ATTEMPT_TIMEOUT,
        browser_max_age_seconds=DEFAULT_BROWSER_MAX_AGE_SECONDS,
    ):
        # How many checks run at once is limited by the caller (see notifier.py's
        # browser_concurrency semaphore), not by the Checker.
        # None means "a desktop Chrome User-Agent for the running browser's version",
        # decided per check (see default_user_agent).
        self.user_agent = user_agent or None
        self.attempt_timeout_seconds = attempt_timeout_seconds
        self.browser_max_age_seconds = browser_max_age_seconds
        self._playwright = None
        self._browser = None
        self._browser_started_at = 0.0  # _monotonic() when the shared browser started
        self._browser_lock = asyncio.Lock()
        # URLs whose "no known add-to-cart selector" warning was already logged; repeats
        # go to DEBUG so a product page without a cart button doesn't warn every round.
        self._missing_button_warned = set()
        # Browser lifecycle: each browser counts the checks using it. A browser that hangs
        # or crashes is *retired*: new checks immediately get a fresh browser, and the
        # retired one is closed when its last check finishes. A restart therefore never
        # kills a healthy check, and never leaves new checks queued on a hung browser.
        self._browser_users = {}  # browser -> number of checks using it
        self._retired_browsers = {}  # retired browser -> its Playwright driver

    async def _launch_browser(self):
        """Start a Playwright driver and Chromium as the shared browser. Caller holds the lock.

        Both are stored only once Chromium is running. If the launch fails or is
        cancelled (e.g. Chromium not installed, crash on start, attempt timeout), the
        driver just started is stopped, so a failed start never leaves a process behind.
        """
        playwright = await async_playwright().start()
        try:
            browser = await self._start_chromium(playwright)
        except BaseException:
            await self._close_browser(None, playwright)
            raise
        self._playwright = playwright
        self._browser = browser

    @staticmethod
    async def _start_chromium(playwright):
        return await playwright.chromium.launch(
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

    async def _acquire_browser(self):
        """Return the shared browser (launching one if needed) and count this check as a user."""
        async with self._browser_lock:
            if self._browser is not None and self._browser_is_too_old():
                logger.info(
                    "Restarting the shared browser after %.0f hour(s) of use",
                    (_monotonic() - self._browser_started_at) / 3600,
                )
                # Checks still using it finish on it; it is closed after the last one.
                await self._retire_current_browser()
            if self._browser is None or not self._browser.is_connected():
                if self._browser is not None:
                    await self._retire_current_browser()
                await self._launch_browser()
                self._browser_started_at = _monotonic()
            browser = self._browser
            self._browser_users[browser] = self._browser_users.get(browser, 0) + 1
            return browser

    def _browser_is_too_old(self):
        max_age = self.browser_max_age_seconds
        return bool(max_age) and _monotonic() - self._browser_started_at >= max_age

    async def _release_browser(self, browser):
        """Stop counting one check as a user; close the browser if it is retired and now unused."""
        async with self._browser_lock:
            remaining = self._browser_users.get(browser, 0) - 1
            if remaining > 0:
                self._browser_users[browser] = remaining
                return
            self._browser_users.pop(browser, None)
            if browser in self._retired_browsers:
                playwright = self._retired_browsers.pop(browser)
                logger.debug("Closing retired browser now that its last check has finished")
                await self._close_browser(browser, playwright)

    async def _retire_current_browser(self):
        """Take the shared browser out of service. Caller holds the lock."""
        browser, playwright = self._browser, self._playwright
        self._browser = None
        self._playwright = None
        if browser is None:
            return
        if self._browser_users.get(browser, 0) > 0:
            # Still in use: close it when its last check releases it.
            self._retired_browsers[browser] = playwright
        else:
            await self._close_browser(browser, playwright)

    async def _retire_browser(self, browser):
        """Retire ``browser`` if it is still the shared one (no-op if already replaced)."""
        async with self._browser_lock:
            if self._browser is browser:
                logger.warning(
                    "Taking the shared browser out of service; new checks will use a fresh one"
                )
                await self._retire_current_browser()

    @staticmethod
    async def _close_browser(browser, playwright, timeout=10):
        """Close a browser and stop its Playwright driver, never hanging or raising."""
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=timeout)
            except (PlaywrightError, RuntimeError, OSError, asyncio.TimeoutError) as exc:
                logger.warning("Failed to close browser: %s", exc)
        if playwright is not None:
            try:
                await asyncio.wait_for(playwright.stop(), timeout=timeout)
            except (PlaywrightError, RuntimeError, OSError, asyncio.TimeoutError) as exc:
                logger.debug("Failed to stop Playwright: %s", exc)

    async def _reset_browser(self):
        """Close the shared browser and every retired one, whatever is using them."""
        async with self._browser_lock:
            targets = list(self._retired_browsers.items())
            if self._browser is not None:
                targets.append((self._browser, self._playwright))
            self._browser = None
            self._playwright = None
            self._retired_browsers.clear()
            self._browser_users.clear()
        for browser, playwright in targets:
            await self._close_browser(browser, playwright)

    async def aclose(self):
        """Tear down every browser/Playwright instance. Call on process shutdown."""
        await self._reset_browser()

    async def start(self, timeout=60):
        """Launch the shared browser now, so a browser that can't start is reported at
        startup instead of as an 'unknown' result for every product, every round.

        Raises BrowserUnavailableError with instructions. The browser stays running
        for the first round.
        """
        try:
            browser = await asyncio.wait_for(self._acquire_browser(), timeout=timeout)
        except Exception as exc:  # every launch failure gets the same advice
            text = str(exc)
            if "Executable doesn't exist" in text or "playwright install" in text:
                raise BrowserUnavailableError(
                    "Chromium for Playwright isn't installed (or doesn't match this "
                    "Playwright version). With the venv active, run: "
                    "python -m playwright install chromium"
                ) from None
            raise BrowserUnavailableError(
                f"Could not start Chromium: {type(exc).__name__}: {text.splitlines()[0] if text else ''}"
            ) from exc
        await self._release_browser(browser)

    def _button_is_visible(self, button):
        logger.debug("Checking button visibility")
        if button.get("hidden"):
            logger.debug("Button is hidden due to 'hidden' attribute")
            return False
        logger.debug("Button does not have 'hidden' attribute, assuming it is visible")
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

    async def _read_page_text(self, page):
        """Return the page's visible text (``innerText``), or None if it can't be read."""
        try:
            return await page.evaluate(
                "() => document.body ? document.body.innerText : ''"
            )
        except (AttributeError, PlaywrightError, RuntimeError):
            return None

    async def _get_page_out_of_stock_term(self, page, page_text=None):
        """Return a strong out-of-stock phrase from the page text, if any.

        Only consulted when no add-to-cart control exists, so it uses the narrow
        _PAGE_OUT_OF_STOCK_TERMS list rather than the button term list. Pass
        ``page_text`` when it has already been read, to avoid reading it again.
        """
        if page_text is None:
            page_text = await self._read_page_text(page)
            if page_text is None:
                return None

        lowered = str(page_text or "").lower()
        matched_term = next((term for term in _PAGE_OUT_OF_STOCK_TERMS if term in lowered), None)
        if matched_term:
            logger.debug("Page text indicates out of stock: %s", matched_term)
        return matched_term

    async def _get_bot_check_signal(self, page, page_text=None):
        """Return the bot-check phrase found in the page title/text, if any.

        Pass ``page_text`` when it has already been read, to avoid reading it again.
        """
        try:
            title = await page.title()
        except (AttributeError, PlaywrightError, RuntimeError):
            return None
        if page_text is None:
            page_text = await self._read_page_text(page)
            if page_text is None:
                return None

        title = str(title or "").lower()
        body = str(page_text or "").lower()
        return next(
            (term for term in _BOT_CHECK_TITLE_TERMS if term in title),
            next((term for term in _BOT_CHECK_TERMS if term in body), None),
        )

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
                    logger.debug("Resolved active buy add-to-cart selector: %s", sel)
                    return sel, handle

                if is_visible and (fallback_handle is None or not fallback_visible):
                    fallback_selector = sel
                    fallback_handle = handle
                    fallback_visible = True
                    logger.debug(
                        "Found visible cart candidate with fallback state: selector=%s enabled=%s out_of_stock=%s",
                        sel,
                        is_enabled,
                        is_out_of_stock,
                    )

                if fallback_handle is None:
                    fallback_selector = sel
                    fallback_handle = handle

        if fallback_handle:
            logger.debug(
                "No active buy button found; using fallback cart button selector: %s",
                fallback_selector,
            )

        return fallback_selector, fallback_handle

    def _selectors_for_url(self, url):
        hostname = (urlparse(url).hostname or "").lower()
        if hostname == "walmart.com" or hostname.endswith(".walmart.com"):
            return _WALMART_CART_BUTTON_SELECTORS
        return _CART_BUTTON_SELECTORS

    async def get_target_cart_button(self, url, deadline=None):
        """Run one browser check on the shared browser, retiring it if it hangs or crashes.

        ``deadline`` (event-loop time) shortens the check's waits so it finishes by then.
        """
        browser = await self._acquire_browser()
        try:
            return await self._run_cart_button_check(url, browser, deadline=deadline)
        except asyncio.CancelledError:
            # Cancelled by the per-attempt or per-round timeout: the browser may be hung.
            await self._retire_browser(browser)
            raise
        except Exception:
            if not browser.is_connected():
                logger.warning("Shared Chromium browser disconnected")
                await self._retire_browser(browser)
            raise
        finally:
            await self._release_browser(browser)

    async def _run_cart_button_check(self, url, browser, deadline=None):
        """One browser check of ``url``. Returns ``(btn_info, click_ok)``, or
        ``(None, None)`` when the retailer blocked it.

        Each wait is capped at its usual length or at the time left before ``deadline``
        (event-loop time), whichever is shorter, so the attempt runs out of its own
        accord rather than being cancelled part-way by the attempt time limit.
        """
        loop = asyncio.get_running_loop()

        def wait_ms(cap_ms):
            if deadline is None:
                return cap_ms
            # At least 1 ms: Playwright treats a timeout of 0 as "wait forever".
            return max(1, min(cap_ms, int((deadline - loop.time()) * 1000)))

        cart_selectors = self._selectors_for_url(url)
        cart_selector_combined = ", ".join(cart_selectors)
        btn_info = None
        click_ok = False
        context = await browser.new_context(
            user_agent=self.user_agent or default_user_agent(getattr(browser, "version", None)),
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
            logger.debug("Navigating to: %s", url)
            # Explicit 30-second navigation timeout so a stalled connection cannot
            # block the task indefinitely.
            response = await page.goto(url, wait_until="domcontentloaded", timeout=wait_ms(30000))
            status = getattr(response, "status", None)
            if isinstance(status, int) and status in _BLOCKED_HTTP_STATUSES:
                # Access denied / rate limited: the page has no stock information, and
                # treating it as "no cart button" would hide that the retailer is
                # refusing the checks.
                logger.warning(
                    "The retailer refused the request (HTTP %d); treating result as blocked: %s",
                    status,
                    url,
                )
                return None, None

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
                await page.wait_for_selector(cart_selector_combined, timeout=wait_ms(10000))
                logger.debug("Add to cart button selector found on the page.")
            except PlaywrightError:
                logger.debug("Timed out waiting for the add-to-cart button to appear")

            # Target shows a bot-detection challenge ("Loading screen / Almost there...")
            # inside a floating UI portal overlay before revealing the real page state.
            # On fast machines this overlay is still active when the click is attempted,
            # causing false results.  Wait for it to clear before proceeding.
            try:
                portal_text = await page.evaluate(_PORTAL_TEXT_JS)
                if any(s in portal_text for s in _OVERLAY_LOADING_SIGNALS):
                    logger.debug("Target bot-check overlay detected; waiting for it to clear")
                    overlay_wait_ms = wait_ms(8000)
                    try:
                        # Wait until the overlay's loading text is gone: the same test that
                        # detected it. (Not a CSS class name: Target's are generated, e.g.
                        # "styles_overlay__AJMdo", change with every site build, and a
                        # selector that no longer matches counts as "hidden" immediately.)
                        await page.wait_for_function(
                            _OVERLAY_CLEARED_JS,
                            arg=list(_OVERLAY_LOADING_SIGNALS),
                            timeout=overlay_wait_ms,
                        )
                        logger.debug("Bot-check overlay cleared")
                        # After the challenge clears, Target re-renders the page and makes stock
                        # API calls.  Wait for network idle so the button reaches its final state.
                        try:
                            await page.wait_for_load_state("networkidle", timeout=wait_ms(5000))
                            logger.debug("Network idle reached after bot-check — stock state is final")
                        except (PlaywrightError, RuntimeError, asyncio.TimeoutError):
                            logger.debug("Network idle timeout after bot-check; proceeding")
                        # Re-wait for the shipping button in its final post-render state
                        try:
                            await page.wait_for_selector(
                                cart_selector_combined, timeout=wait_ms(8000)
                            )
                            logger.debug("Shipping button confirmed present after bot-check re-render")
                        except (PlaywrightError, RuntimeError, asyncio.TimeoutError):
                            logger.debug("Shipping button not found after bot-check re-render; using current state")
                    except (PlaywrightError, RuntimeError, asyncio.TimeoutError) as overlay_e:
                        if overlay_wait_ms < 8000:
                            # The wait was shortened because the attempt was running out
                            # of time: that is a slow page, not evidence of a block, so
                            # fail the attempt (retried, then "unknown") instead of
                            # reporting "blocked" and pausing the product.
                            raise AttemptOutOfTimeError(
                                "Ran out of time waiting for Target's loading overlay to clear"
                            ) from overlay_e
                        logger.warning("Bot-check overlay did not clear (bot likely blocked request): %s", overlay_e)
                        return None, None
            except (PlaywrightError, RuntimeError, asyncio.TimeoutError) as bot_e:
                logger.debug("Bot-check overlay evaluation error: %s", bot_e)

            # Resolve whichever known selector is present on the page.
            _, element_handle = await self._select_cart_button_handle(
                page, cart_selectors
            )
            click_inconclusive = False

            if not element_handle:
                # The first bot-check runs right after DOMContentLoaded, before a
                # JavaScript-rendered challenge ("Robot or human?") has appeared. By now
                # the page has had time to render, so check again: a challenge page
                # must be reported as blocked, not as a page with no cart button.
                # Read the page text once and share it with the out-of-stock check below.
                page_text = await self._read_page_text(page)
                bot_check_signal = await self._get_bot_check_signal(page, page_text)
                if bot_check_signal:
                    logger.warning(
                        "Bot-check page detected after render (%s); treating result as blocked: %s",
                        bot_check_signal,
                        url,
                    )
                    return None, None
                # With no cart control at all, a strong page-level phrase is the only
                # remaining stock signal. Report it so the caller can classify the
                # product as out of stock rather than unknown.
                page_stock_term = await self._get_page_out_of_stock_term(page, page_text)
                # Include a short excerpt of the text the browser already read, for the
                # "unknown" result's details (no separate HTTP request needed).
                btn_info = {
                    "found": False,
                    "page_stock_term": page_stock_term,
                    "page_snippet": _snippet(page_text),
                }
                # Dump all button data-test attributes to help diagnose selector changes
                # (Warned once per URL; a page that never has the button, e.g. while
                # the item is sold out, would otherwise warn every round.)
                first_miss = url not in self._missing_button_warned
                self._missing_button_warned.add(url)
                level = logging.WARNING if first_miss else logging.DEBUG
                try:
                    all_dt = await page.evaluate(
                        "() => Array.from(document.querySelectorAll('button[data-test]'))"
                        ".map(b => b.getAttribute('data-test'))"
                    )
                    logger.log(
                        level,
                        "No known add-to-cart selector matched for %s%s. "
                        "Button data-test values on page: %s",
                        url,
                        " (repeats of this message are logged at DEBUG level)" if first_miss else "",
                        all_dt,
                    )
                except (PlaywrightError, RuntimeError) as diag_e:
                    logger.log(level, "Could not read button data-test values: %s", diag_e)
                logger.debug("Playwright could not find button element for clicking")
            else:
                # The button is back: warn again if it goes missing later.
                self._missing_button_warned.discard(url)
                # Read the button's details *before* the click test: a successful click
                # can re-render the page (an "Added" state, a cart dialog), after which
                # the button may be gone or replaced by a different one.
                btn_info = await self._read_button_info(element_handle)
                click_ok, click_outcome = await self._click_test(
                    page, element_handle, timeout_ms=wait_ms(3000)
                )

                if not click_ok:
                    # The click didn't succeed, so the page may still have been settling:
                    # re-evaluate the cart control in its current state. Skipped after a
                    # successful click, which is final; re-reading then could only lose
                    # it or describe a different button.
                    try:
                        _, fresh_handle = await self._select_cart_button_handle(
                            page, cart_selectors
                        )
                    except (AttributeError, PlaywrightError, RuntimeError) as select_e:
                        logger.debug("Could not re-evaluate the cart button: %s", select_e)
                        fresh_handle = None
                    if fresh_handle:
                        btn_info = await self._read_button_info(fresh_handle) or btn_info
                        if click_outcome in _RETESTABLE_CLICK_OUTCOMES:
                            # Hidden, disabled or an inconclusive click can be the page
                            # still settling; the button may be usable now, so test the
                            # button as it is now rather than report the stale result.
                            logger.debug(
                                "Button was %s on the first try; re-running the click test",
                                click_outcome,
                            )
                            click_ok, click_outcome = await self._click_test(
                                page, fresh_handle, timeout_ms=wait_ms(3000)
                            )
                click_inconclusive = click_outcome == "inconclusive"

            logger.debug("Button Click Check Result: %s", "Enabled" if click_ok else "Disabled or Not Found")

            if element_handle and btn_info is not None:
                btn_info["click_inconclusive"] = click_inconclusive
        finally:
            try:
                # Stop routing first, so requests still in flight aren't handed to
                # _route_handler while the context closes.
                await context.unroute_all(behavior="ignoreErrors")
            except Exception:  # cleanup must go on to close the context
                logger.debug("Could not remove the request filter during cleanup", exc_info=True)
            try:
                await context.close()
            except Exception:
                logger.debug("Browser context was already closed during cleanup", exc_info=True)
        return btn_info, click_ok

    async def _click_test(self, page, handle, timeout_ms=3000):
        """Try clicking the add-to-cart button. Returns ``(click_ok, outcome)``.

        ``outcome`` is one of "clicked", "out_of_stock_text", "hidden", "disabled",
        "overlay" (an overlay intercepts the click: Target's way of blocking the button)
        or "inconclusive" (the click failed for a reason that says nothing about stock).
        """
        try:
            if await self._handle_indicates_out_of_stock(handle):
                logger.debug("Button text indicates out-of-stock or alternative; skipping click test")
                return False, "out_of_stock_text"
            if not await self._handle_is_visible(handle):
                logger.debug("Button is not visible; skipping click test")
                return False, "hidden"
            if not await self._handle_is_enabled(handle):
                logger.debug("Button is not enabled; skipping click test")
                return False, "disabled"
            # trial=True runs every check a real click would (attached, visible, stable,
            # enabled, and not covered by an overlay that would take the click) but
            # never clicks, so nothing is ever added to a cart.
            await handle.click(timeout=timeout_ms, trial=True)
            logger.debug("Trial click succeeded — button is usable")
            return True, "clicked"
        except (PlaywrightError, RuntimeError, asyncio.TimeoutError) as e:
            err_text = str(e)
            logger.debug("Normal Playwright click failed: %s", err_text)
            if "intercepts pointer events" in err_text or "intercepting pointer events" in err_text:
                # The floating UI portal overlay is Target's mechanism for blocking the
                # button (e.g. item sold out, not available for shipping). The button
                # itself has no HTML `disabled` attribute regardless of stock state, so
                # bypassing the overlay always produces a false positive. Log the portal
                # content for diagnostics, then treat the button as unavailable.
                try:
                    portal_info = await page.evaluate("""
                        () => Array.from(document.querySelectorAll('[data-floating-ui-portal]'))
                                  .map(p => ({ id: p.id, text: p.textContent.trim().substring(0, 300) }))
                    """)
                    logger.debug("Floating UI portal(s) blocking button: %s", portal_info)
                except (PlaywrightError, RuntimeError) as portal_e:
                    logger.debug("Could not read the blocking overlay: %s", portal_e)
                logger.debug("Overlay persistently intercepts button after page load — treating button as unavailable")
                return False, "overlay"
            # e.g. a click timeout or a detached element: this says nothing about
            # stock, so the result must not be reported as out of stock.
            logger.debug("Click failed for a reason other than overlay interception; result is inconclusive")
            return False, "inconclusive"

    async def _read_button_info(self, handle):
        """Read the button's attributes from its Playwright handle, or None if that fails.

        Reading from the handle avoids serialising and parsing the whole page HTML.
        """
        try:
            info = {
                "hidden": (await handle.get_attribute("hidden")) is not None,
                "text": ((await handle.inner_text()) or "").strip().lower(),
                "aria_label": ((await handle.get_attribute("aria-label")) or "").strip(),
                "class": ((await handle.get_attribute("class")) or ""),
                "id": ((await handle.get_attribute("id")) or ""),
                "data_test": ((await handle.get_attribute("data-test")) or ""),
                "click_inconclusive": False,
            }
        except (AttributeError, PlaywrightError, RuntimeError) as attr_e:
            logger.warning("Could not read button attributes from handle: %s", attr_e)
            return None
        logger.debug("Button attributes extracted: data-test=%r", info["data_test"])
        return info

    async def _get_target_cart_button_with_timeout(self, url, attempt_timeout_seconds):
        """Run a single Playwright check with a hard timeout, cancelling it if exceeded.

        The check is also given a deadline a little earlier than the timeout, so its own
        waits normally run out first; the hard timeout is then only reached by a check
        that is truly stuck (a hung browser).
        """
        reserve = min(_ATTEMPT_CLEANUP_RESERVE, attempt_timeout_seconds * 0.2)
        deadline = asyncio.get_running_loop().time() + attempt_timeout_seconds - reserve
        try:
            return await asyncio.wait_for(
                self.get_target_cart_button(url, deadline=deadline),
                timeout=attempt_timeout_seconds,
            )
        except asyncio.TimeoutError:
            # The cancelled check has already retired its browser (see
            # get_target_cart_button), so any further check starts on a fresh one.
            logger.warning(
                "Stock check timed out after %ss for %s; its browser is being replaced",
                attempt_timeout_seconds,
                url,
            )
            raise TimeoutError(
                f"get_target_cart_button exceeded {attempt_timeout_seconds}s for {url}"
            )

    async def check(
        self,
        url,
        max_attempts=3,
        retry_delay=3,
        attempt_timeout_seconds=None,
        blocked_retry_delay=DEFAULT_BLOCKED_RETRY_DELAY,
    ):
        """Return a four-state StockResult for ``url``.

        The status is decided directly from the check's outcome, never inferred from
        the wording of the details message. ``max_attempts`` is the total number of
        browser attempts (not retries after the first), with ``retry_delay`` seconds
        between them after an error, or ``blocked_retry_delay`` seconds after a
        bot-check page (retrying a challenge within seconds is usually blocked again).
        """
        # Retry on transient Playwright errors (e.g. "Target crashed", "Target page closed")
        # or a stalled attempt; each retry opens a fresh context on the shared browser.
        if attempt_timeout_seconds is None:
            attempt_timeout_seconds = self.attempt_timeout_seconds

        add_button, click_ok = None, False
        for attempt in range(1, max_attempts + 1):
            try:
                add_button, click_ok = await self._get_target_cart_button_with_timeout(
                    url, attempt_timeout_seconds
                )
                if add_button is None and click_ok is None:
                    # Blocked (bot-check page or overlay, or HTTP 403/429); retry after a delay
                    if attempt < max_attempts:
                        logger.warning(
                            "Retailer blocked attempt %d/%d for %s; retrying in %ss…",
                            attempt, max_attempts, url, blocked_retry_delay,
                        )
                        await asyncio.sleep(blocked_retry_delay)
                        continue
                    else:
                        logger.error("All %d attempts blocked by the retailer for %s", max_attempts, url)
                        return StockResult(
                            StockStatus.BLOCKED,
                            f"The retailer blocked all {max_attempts} attempts "
                            "(bot check or access denied)",
                        )
                break
            except Exception as exc:  # noqa: BLE001 - retry all transient checker failures
                logger.warning(
                    "get_target_cart_button attempt %d/%d failed for %s: %s",
                    attempt, max_attempts, url, exc,
                )
                if attempt < max_attempts:
                    logger.debug("Retrying in %ss…", retry_delay)
                    await asyncio.sleep(retry_delay)
                else:
                    logger.error("All %d attempts failed for %s", max_attempts, url)
                    return StockResult(
                        StockStatus.UNKNOWN,
                        f"Checker failed after {max_attempts} attempts: {exc}",
                    )

        if add_button is not None and add_button.get("found") is False:
            term = add_button.get("page_stock_term")
            if term:
                logger.debug("No add-to-cart control and page says %r: out of stock", term)
                return StockResult(
                    StockStatus.OUT_OF_STOCK,
                    f"No add-to-cart button found and the page says: {term}",
                )
            logger.debug("No add-to-cart button and no clear out-of-stock message")
            return StockResult(
                StockStatus.UNKNOWN,
                f"No clear stock indicators. Page text: {add_button.get('page_snippet') or '(empty)'}",
            )

        if add_button is not None:
            logger.debug("Add-to-cart button found, checking visibility and enabled state")
            is_visible = self._button_is_visible(add_button)
            btn_text = add_button["text"]
            aria_label = add_button["aria_label"]
            logger.debug(
                "Found add-to-cart button: class=%s, id=%r, data-test=%r, disabled=%s, hidden=%s",
                add_button["class"],
                add_button["id"],
                add_button["data_test"],
                not click_ok,
                not is_visible,
            )
            if self._button_indicates_out_of_stock(add_button):
                logger.debug("Add-to-cart button indicates out of stock or alternative: %r / %r", btn_text, aria_label)
                stock_signal = btn_text or aria_label or "out of stock"
                return StockResult(
                    StockStatus.OUT_OF_STOCK,
                    f"Found button, but it indicates item is out of stock or alternative: {stock_signal}",
                )
            if not click_ok and add_button.get("click_inconclusive"):
                logger.debug("Add-to-cart click failed for a non-stock reason; result unknown")
                return StockResult(
                    StockStatus.UNKNOWN,
                    "Found add-to-cart button, but the click test was inconclusive",
                )
            if not click_ok:
                logger.debug("Add-to-cart button is disabled")
                return StockResult(
                    StockStatus.OUT_OF_STOCK, "Found add-to-cart button, but it is disabled"
                )
            if not is_visible:
                logger.debug("Add-to-cart button is hidden")
                return StockResult(
                    StockStatus.OUT_OF_STOCK, "Found add-to-cart button, but it is not visible"
                )

            logger.debug("Playwright click indicated the button is enabled: ITEM IS IN STOCK")
            return StockResult(
                StockStatus.IN_STOCK,
                f"Add-to-cart button is usable: {btn_text or aria_label}",
            )

        if click_ok is True:
            # The button's details couldn't be read, but the click on it succeeded:
            # that is the in-stock signal, so don't throw it away.
            logger.debug("Trial click succeeded (button details unreadable): ITEM IS IN STOCK")
            return StockResult(
                StockStatus.IN_STOCK,
                "Add-to-cart button is usable (its label could not be read)",
            )

        logger.debug("No add-to-cart button found")
        return StockResult(
            StockStatus.UNKNOWN, "No clear stock indicators (the page could not be read)"
        )
