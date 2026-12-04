import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from checker import (
    BrowserUnavailableError,
    Checker,
    PlaywrightError,
    StockStatus,
    _should_block_request,
    default_user_agent,
)

URL = "https://www.target.com/p/some-product/-/A-12345"


def _button(text="add to cart", aria_label="", hidden=False, page_stock_term=""):
    return {
        "hidden": hidden,
        "text": text.strip().lower(),
        "aria_label": aria_label.strip(),
        "class": "",
        "id": "",
        "data_test": "shippingButton",
        "page_stock_term": page_stock_term,
    }


def _handle(text, *, visible=True, enabled=True, aria_label=""):
    handle = MagicMock()
    handle.inner_text = AsyncMock(return_value=text)
    attributes = {"aria-label": aria_label, "data-test": "shippingButton"}
    handle.get_attribute = AsyncMock(side_effect=lambda name: attributes.get(name, ""))
    handle.is_visible = AsyncMock(return_value=visible)
    handle.is_enabled = AsyncMock(return_value=enabled)
    return handle


class TestCheckerInit:
    def test_defaults(self):
        checker = Checker()
        assert checker.user_agent is None  # chosen per check from the browser version
        # Room for the check's own waits (about 67s at most) to run out first.
        assert checker.attempt_timeout_seconds == 75

    def test_default_user_agent_matches_browser_major_version(self):
        ua = default_user_agent("143.0.7499.4")
        assert "Chrome/143.0.0.0 " in ua
        assert "Headless" not in ua

    @pytest.mark.parametrize(
        "platform, expected",
        [
            ("win32", "Windows NT 10.0"),
            ("darwin", "Macintosh"),
            ("linux", "X11; Linux"),
            ("freebsd14", "X11; Linux"),  # unknown OS: a common desktop value
        ],
    )
    def test_default_user_agent_matches_the_os(self, platform, expected):
        assert expected in default_user_agent("143.0.1.2", platform=platform)

    async def test_trial_click_never_really_clicks(self):
        handle = _clickable_handle()
        (_, click_ok), _ = await _run_page_check(_fake_page([handle]))
        assert click_ok is True
        assert handle.click.await_args.kwargs["trial"] is True

    async def test_recaptcha_notice_on_a_product_page_is_not_a_bot_check(self):
        page = MagicMock()
        page.title = AsyncMock(return_value="Pokemon Booster Bundle : Target")
        page.evaluate = AsyncMock(return_value="Add to cart. This site is protected by reCAPTCHA.")
        assert await Checker()._get_bot_check_signal(page) is None

    async def test_captcha_in_the_page_title_is_a_bot_check(self):
        page = MagicMock()
        page.title = AsyncMock(return_value="CAPTCHA required")
        page.evaluate = AsyncMock(return_value="")
        assert await Checker()._get_bot_check_signal(page) == "captcha"

    @pytest.mark.parametrize("version", [None, "", "garbage", MagicMock()])
    def test_default_user_agent_falls_back_for_unreadable_version(self, version):
        assert "Chrome/" in default_user_agent(version)

    def test_custom_values(self):
        checker = Checker(user_agent="TestAgent/2", attempt_timeout_seconds=12)
        assert checker.user_agent == "TestAgent/2"
        assert checker.attempt_timeout_seconds == 12


class TestButtonSignals:
    def test_visibility(self):
        checker = Checker()
        assert checker._button_is_visible(_button()) is True
        assert checker._button_is_visible(_button(hidden=True)) is False

    @pytest.mark.parametrize("text", ["Find Alternative", "Sold out", "Check stores"])
    def test_out_of_stock_button_text(self, text):
        assert Checker()._button_indicates_out_of_stock(_button(text=text)) is True

    def test_out_of_stock_button_metadata(self):
        checker = Checker()
        assert checker._button_indicates_out_of_stock(_button(aria_label="Sold out online")) is True
        assert checker._button_indicates_out_of_stock(_button(text="Ship it")) is False

    def test_page_text_does_not_mark_buy_button_out_of_stock(self):
        # "Pickup unavailable" / "see similar" elsewhere on the page must not override
        # a working add-to-cart button.
        button = _button(page_stock_term="unavailable")
        assert Checker()._button_indicates_out_of_stock(button) is False

    async def test_handle_indicates_out_of_stock(self):
        checker = Checker()
        assert await checker._handle_indicates_out_of_stock(_handle("Find Alternative")) is True
        assert await checker._handle_indicates_out_of_stock(_handle("Add to cart")) is False


class TestSelectCartButtonHandle:
    async def test_prefers_visible_enabled_buy_button(self):
        alternative, buy = _handle("Find Alternative"), _handle("Add to cart")
        page = MagicMock()
        page.query_selector_all = AsyncMock(
            side_effect=lambda selector: [alternative, buy]
            if selector == 'button[data-test="shippingButton"]'
            else []
        )

        selector, handle = await Checker()._select_cart_button_handle(page)

        assert selector == 'button[data-test="shippingButton"]'
        assert handle is buy

    async def test_uses_visible_fallback_when_no_buy_button_exists(self):
        alternative = _handle("Find Alternative")
        page = MagicMock()
        page.query_selector_all = AsyncMock(
            side_effect=lambda selector: [alternative]
            if selector == 'button[data-test="shippingButton"]'
            else []
        )

        selector, handle = await Checker()._select_cart_button_handle(page)

        assert selector == 'button[data-test="shippingButton"]'
        assert handle is alternative


class TestWalmartSupport:
    def test_walmart_urls_use_walmart_selectors(self):
        selectors = Checker()._selectors_for_url("https://www.walmart.com/ip/example/123")
        assert 'button[data-automation-id="add-to-cart"]' in selectors

    def test_non_walmart_urls_keep_target_selectors(self):
        selectors = Checker()._selectors_for_url("https://www.target.com/p/example/-/A-123")
        assert selectors[0] == 'button[data-test="shippingButton"]'

    async def test_selects_walmart_add_to_cart_selector(self):
        buy = _handle("Add to cart")
        selector = 'button[data-automation-id="add-to-cart"]'
        page = MagicMock()
        page.query_selector_all = AsyncMock(
            side_effect=lambda current_selector: [buy]
            if current_selector == selector
            else []
        )

        selected_selector, handle = await Checker()._select_cart_button_handle(
            page, [selector]
        )

        assert selected_selector == selector
        assert handle is buy

    async def test_robot_or_human_page_is_detected_as_bot_check(self):
        page = MagicMock()
        page.title = AsyncMock(return_value="Robot or human?")
        page.evaluate = AsyncMock(return_value="Please verify you are human")

        assert await Checker()._get_bot_check_signal(page) == "robot or human"

    async def test_page_text_read_once_is_shared_between_checks(self):
        page = MagicMock()
        page.title = AsyncMock(return_value="Product")
        page.evaluate = AsyncMock(return_value="This item is sold out")
        checker = Checker()

        page_text = await checker._read_page_text(page)
        assert await checker._get_bot_check_signal(page, page_text) is None
        assert await checker._get_page_out_of_stock_term(page, page_text) == "sold out"

        page.evaluate.assert_awaited_once()


TARGET_SHIPPING = 'button[data-test="shippingButton"]'


def _clickable_handle(text="Add to cart", click_error=None, attribute_error=None):
    handle = _handle(text)
    handle.click = AsyncMock(side_effect=click_error)
    if attribute_error is not None:
        handle.get_attribute = AsyncMock(side_effect=attribute_error)
    return handle


def _fake_page(handles=(), page_texts=("Product page",), title="Product"):
    """A fake Playwright page. ``page_texts`` are returned by successive innerText reads
    (the last one repeats), so a page can 'change' between the first and later reads."""
    page = MagicMock()
    page.goto = AsyncMock()
    page.title = AsyncMock(return_value=title)
    texts = list(page_texts)

    def evaluate(script):
        if "innerText" in script:
            return texts.pop(0) if len(texts) > 1 else texts[0]
        if "data-floating-ui-portal" in script and "join" in script:
            return ""  # no Target bot-check overlay
        return []  # diagnostics: portal info / button data-test dump

    page.evaluate = AsyncMock(side_effect=evaluate)
    page.wait_for_selector = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.query_selector_all = AsyncMock(
        side_effect=lambda selector: list(handles) if selector == TARGET_SHIPPING else []
    )
    return page


def _fake_context(page):
    return MagicMock(
        add_init_script=AsyncMock(),
        route=AsyncMock(),
        unroute_all=AsyncMock(),
        new_page=AsyncMock(return_value=page),
        close=AsyncMock(),
    )


async def _run_page_check(page, checker=None, deadline=None, url=URL):
    """Run the real browser-check flow against ``page``; return (result, context)."""
    context = _fake_context(page)
    browser = MagicMock(new_context=AsyncMock(return_value=context))
    with patch("checker.stealth", MagicMock(apply_stealth_async=AsyncMock())):
        result = await (checker or Checker())._run_cart_button_check(
            url, browser, deadline=deadline
        )
    return result, context


class TestPageCheckFlow:
    async def test_clickable_button_is_reported_with_click_ok(self):
        (btn_info, click_ok), context = await _run_page_check(_fake_page([_clickable_handle()]))
        assert click_ok is True
        assert btn_info["text"] == "add to cart"
        assert btn_info["click_inconclusive"] is False
        context.close.assert_awaited_once()

    async def test_overlay_intercepting_click_means_unavailable(self):
        error = PlaywrightError("<div data-floating-ui-portal> intercepts pointer events")
        (btn_info, click_ok), _ = await _run_page_check(_fake_page([_clickable_handle(click_error=error)]))
        assert click_ok is False
        assert btn_info["click_inconclusive"] is False

    async def test_unrelated_click_failure_is_inconclusive(self):
        error = PlaywrightError("Timeout 3000ms exceeded")
        (btn_info, click_ok), _ = await _run_page_check(_fake_page([_clickable_handle(click_error=error)]))
        assert click_ok is False
        assert btn_info["click_inconclusive"] is True

    async def test_attribute_read_failure_is_caught_not_retried(self):
        handle = _clickable_handle(attribute_error=PlaywrightError("Element is not attached to the DOM"))
        (btn_info, click_ok), context = await _run_page_check(_fake_page([handle]))
        assert btn_info is None
        assert click_ok is True
        context.close.assert_awaited_once()

    async def test_successful_click_is_not_overridden_by_rerendered_page(self):
        # Clicking Add to Cart re-renders the page: the shipping button disappears and
        # only a "Check nearby stores" button is left. The click already proved the
        # item is in stock, so the result must describe the button that was clicked.
        handles = [_clickable_handle("Add to cart")]
        replacement = _handle("Check nearby stores")

        async def rerender(**kwargs):
            handles[:] = [replacement]

        handles[0].click = AsyncMock(side_effect=rerender)
        page = _fake_page()
        page.query_selector_all = AsyncMock(
            side_effect=lambda selector: list(handles) if selector == TARGET_SHIPPING else []
        )
        (btn_info, click_ok), _ = await _run_page_check(page)
        assert click_ok is True
        assert btn_info["text"] == "add to cart"

    async def test_button_enabled_after_settling_is_clicked_again(self):
        # On the first look the button is still disabled (page settling); by the time it
        # is re-checked it is enabled. It must be clicked then, not reported as disabled.
        handle = _clickable_handle()
        handle.is_enabled = AsyncMock(side_effect=[True, False, True, True, True, True])
        # Calls: selection (enabled), click test (disabled), re-selection (enabled),
        # re-test (enabled)...
        (btn_info, click_ok), _ = await _run_page_check(_fake_page([handle]))
        assert click_ok is True
        handle.click.assert_awaited_once()
        assert btn_info["click_inconclusive"] is False

    async def test_overlay_blocked_button_is_not_clicked_again(self):
        error = PlaywrightError("<div data-floating-ui-portal> intercepts pointer events")
        handle = _clickable_handle(click_error=error)
        (_, click_ok), _ = await _run_page_check(_fake_page([handle]))
        assert click_ok is False
        handle.click.assert_awaited_once()  # an overlay is a real answer, not retried

    @staticmethod
    def _page_with_loading_overlay(handles):
        page = _fake_page(handles)
        base_evaluate = page.evaluate.side_effect

        def evaluate(script):
            if "data-floating-ui-portal" in script and "join" in script:
                return "almost there... thank you for your patience"
            return base_evaluate(script)

        page.evaluate = AsyncMock(side_effect=evaluate)
        page.wait_for_function = AsyncMock()
        return page

    async def test_loading_overlay_is_waited_out_by_its_text_not_a_css_class(self):
        page = self._page_with_loading_overlay([_clickable_handle()])
        (_, click_ok), _ = await _run_page_check(page)
        assert click_ok is True
        page.wait_for_function.assert_awaited_once()
        kwargs = page.wait_for_function.await_args.kwargs
        assert "almost there" in kwargs["arg"]
        waited_selectors = [c.args[0] for c in page.wait_for_selector.await_args_list]
        assert not any("styles_" in selector for selector in waited_selectors)

    async def test_loading_overlay_that_never_clears_is_blocked(self):
        page = self._page_with_loading_overlay([_clickable_handle()])
        page.wait_for_function = AsyncMock(side_effect=PlaywrightError("Timeout 8000ms exceeded"))
        result, _ = await _run_page_check(page)
        assert result == (None, None)

    async def test_overlay_wait_cut_short_by_the_deadline_is_not_a_block(self):
        # Out of time is a slow page, not a block: the attempt fails (and is retried)
        # instead of being reported as blocked, which would pause the product.
        from checker import AttemptOutOfTimeError

        page = self._page_with_loading_overlay([_clickable_handle()])
        page.wait_for_function = AsyncMock(side_effect=PlaywrightError("Timeout 2000ms exceeded"))
        deadline = asyncio.get_running_loop().time() + 2
        context = _fake_context(page)
        browser = MagicMock(new_context=AsyncMock(return_value=context))
        with patch("checker.stealth", MagicMock(apply_stealth_async=AsyncMock())):
            with pytest.raises(AttemptOutOfTimeError):
                await Checker()._run_cart_button_check(URL, browser, deadline=deadline)
        assert page.wait_for_function.await_args.kwargs["timeout"] < 8000
        context.close.assert_awaited_once()

    async def test_user_agent_follows_browser_version(self):
        context = _fake_context(_fake_page([_clickable_handle()]))
        browser = MagicMock(new_context=AsyncMock(return_value=context), version="143.0.7499.4")
        with patch("checker.stealth", MagicMock(apply_stealth_async=AsyncMock())):
            await Checker()._run_cart_button_check(URL, browser)
        assert "Chrome/143.0.0.0" in browser.new_context.await_args.kwargs["user_agent"]

    async def test_challenge_rendered_after_load_is_blocked(self):
        page = _fake_page([], page_texts=["Loading...", "Robot or human? Please verify you are human"])
        page.wait_for_selector = AsyncMock(side_effect=PlaywrightError("Timeout 10000ms exceeded"))
        result, _ = await _run_page_check(page)
        assert result == (None, None)

    async def test_no_button_and_sold_out_text_reports_page_term(self):
        page = _fake_page([], page_texts=["Loading...", "Sorry, this item is sold out"])
        page.wait_for_selector = AsyncMock(side_effect=PlaywrightError("Timeout 10000ms exceeded"))
        (btn_info, click_ok), _ = await _run_page_check(page)
        assert btn_info["found"] is False
        assert btn_info["page_stock_term"] == "sold out"
        assert click_ok is False

    async def test_no_button_and_no_stock_text_reports_page_excerpt(self):
        page = _fake_page([], page_texts=["Loading...", "Product   details\n\nPrice $49.99"])
        page.wait_for_selector = AsyncMock(side_effect=PlaywrightError("Timeout 10000ms exceeded"))
        with patch("checker.requests", create=True) as http:
            (btn_info, _), _ = await _run_page_check(page)
        assert btn_info["page_stock_term"] is None
        assert btn_info["page_snippet"] == "Product details Price $49.99"  # whitespace collapsed
        http.get.assert_not_called()  # no separate HTTP request any more

    async def test_context_closed_even_when_navigation_fails(self):
        page = _fake_page()
        page.goto = AsyncMock(side_effect=PlaywrightError("net::ERR_NAME_NOT_RESOLVED"))
        with pytest.raises(PlaywrightError):
            await _run_page_check(page)


class TestCheckRobustness:
    async def test_request_filter_removed_before_context_closes(self):
        _, context = await _run_page_check(_fake_page([_clickable_handle()]))
        context.unroute_all.assert_awaited_once_with(behavior="ignoreErrors")
        context.close.assert_awaited_once()

    async def test_context_still_closed_when_removing_the_filter_fails(self):
        page = _fake_page([_clickable_handle()])
        context = _fake_context(page)
        context.unroute_all = AsyncMock(side_effect=PlaywrightError("Target closed"))
        browser = MagicMock(new_context=AsyncMock(return_value=context))
        with patch("checker.stealth", MagicMock(apply_stealth_async=AsyncMock())):
            await Checker()._run_cart_button_check(URL, browser)
        context.close.assert_awaited_once()

    @pytest.mark.parametrize("blocked", [True, False])
    async def test_route_handler_ignores_errors_after_context_closed(self, blocked):
        from checker import _route_handler

        url = "https://www.google-analytics.com/x" if blocked else "https://www.target.com/p"
        route = MagicMock(
            request=MagicMock(url=url, resource_type="script"),
            abort=AsyncMock(side_effect=PlaywrightError("Target page, context or browser has been closed")),
            continue_=AsyncMock(side_effect=PlaywrightError("Target page, context or browser has been closed")),
        )
        await _route_handler(route)  # must not raise

    @pytest.mark.parametrize("status", [403, 429])
    async def test_access_denied_response_is_blocked(self, status):
        page = _fake_page([_clickable_handle()])
        page.goto = AsyncMock(return_value=MagicMock(status=status))
        result, context = await _run_page_check(page)
        assert result == (None, None)
        context.close.assert_awaited_once()

    async def test_normal_response_is_checked(self):
        page = _fake_page([_clickable_handle()])
        page.goto = AsyncMock(return_value=MagicMock(status=200))
        (_, click_ok), _ = await _run_page_check(page)
        assert click_ok is True

    async def test_waits_are_shortened_to_fit_the_deadline(self):
        handle = _clickable_handle()
        page = _fake_page([handle])
        deadline = asyncio.get_running_loop().time() + 4  # 4s left
        await _run_page_check(page, deadline=deadline)
        assert 0 < page.goto.await_args.kwargs["timeout"] <= 4000  # not the usual 30000
        assert 0 < page.wait_for_selector.await_args.kwargs["timeout"] <= 4000  # not 10000
        assert handle.click.await_args.kwargs["timeout"] == 3000  # its cap fits: unchanged

    async def test_waits_never_become_unlimited_after_the_deadline(self):
        # Playwright treats timeout=0 as "no limit", so a passed deadline must give 1 ms.
        handle = _clickable_handle()
        page = _fake_page([handle])
        deadline = asyncio.get_running_loop().time() - 10
        await _run_page_check(page, deadline=deadline)
        assert page.goto.await_args.kwargs["timeout"] == 1
        assert handle.click.await_args.kwargs["timeout"] == 1

    async def test_without_deadline_waits_keep_their_usual_length(self):
        handle = _clickable_handle()
        page = _fake_page([handle])
        await _run_page_check(page)
        assert page.goto.await_args.kwargs["timeout"] == 30000
        assert handle.click.await_args.kwargs["timeout"] == 3000

    async def test_attempt_gets_a_deadline_before_its_hard_timeout(self):
        checker = Checker()
        checker.get_target_cart_button = AsyncMock(return_value=(_button(), True))
        before = asyncio.get_running_loop().time()
        await checker._get_target_cart_button_with_timeout(URL, 75)
        deadline = checker.get_target_cart_button.await_args.kwargs["deadline"]
        assert before + 69 <= deadline <= before + 71  # 75s minus the 5s cleanup reserve

    async def test_missing_button_warning_is_logged_once_per_url(self, caplog):
        checker = Checker()

        def page():
            p = _fake_page([], page_texts=["Product details"])
            p.wait_for_selector = AsyncMock(side_effect=PlaywrightError("Timeout"))
            return p

        with caplog.at_level("DEBUG", logger="checker"):
            await _run_page_check(page(), checker=checker)
            await _run_page_check(page(), checker=checker)
        messages = [r for r in caplog.records if "No known add-to-cart selector" in r.getMessage()]
        assert [r.levelname for r in messages] == ["WARNING", "DEBUG"]

    async def test_missing_button_warns_again_after_the_button_came_back(self, caplog):
        checker = Checker()

        def missing():
            p = _fake_page([], page_texts=["Product details"])
            p.wait_for_selector = AsyncMock(side_effect=PlaywrightError("Timeout"))
            return p

        with caplog.at_level("WARNING", logger="checker"):
            await _run_page_check(missing(), checker=checker)
            await _run_page_check(_fake_page([_clickable_handle()]), checker=checker)
            await _run_page_check(missing(), checker=checker)
        warnings = [r for r in caplog.records if "No known add-to-cart selector" in r.getMessage()]
        assert len(warnings) == 2

    async def test_all_blocked_result_does_not_blame_only_the_overlay(self):
        checker = Checker()
        checker._get_target_cart_button_with_timeout = AsyncMock(return_value=(None, None))
        with patch("checker.asyncio.sleep", new_callable=AsyncMock):
            result = await checker.check(URL, max_attempts=2)
        assert result.status is StockStatus.BLOCKED
        assert "blocked all 2 attempts" in result.details


class TestBrowserMaxAge:
    async def test_old_browser_is_replaced_and_closed(self):
        checker, launched = _checker_with_fake_launches()
        checker.browser_max_age_seconds = 100
        with patch("checker._monotonic", return_value=1000.0):
            first = await checker._acquire_browser()
            await checker._release_browser(first)
        with patch("checker._monotonic", return_value=1100.0):
            second = await checker._acquire_browser()
        assert second is not first
        assert len(launched) == 2
        first.close.assert_awaited_once()

    async def test_old_browser_in_use_is_closed_after_its_last_check(self):
        checker, launched = _checker_with_fake_launches()
        checker.browser_max_age_seconds = 100
        with patch("checker._monotonic", return_value=1000.0):
            first = await checker._acquire_browser()  # still in use below
        with patch("checker._monotonic", return_value=1100.0):
            second = await checker._acquire_browser()
        assert second is not first
        first.close.assert_not_awaited()  # a running check is never cut off
        await checker._release_browser(first)
        first.close.assert_awaited_once()

    async def test_young_browser_is_kept(self):
        checker, launched = _checker_with_fake_launches()
        checker.browser_max_age_seconds = 100
        with patch("checker._monotonic", return_value=1000.0):
            first = await checker._acquire_browser()
            await checker._release_browser(first)
        with patch("checker._monotonic", return_value=1099.0):
            assert await checker._acquire_browser() is first
        assert len(launched) == 1

    async def test_max_age_zero_disables_restarts(self):
        checker, launched = _checker_with_fake_launches()
        checker.browser_max_age_seconds = 0
        with patch("checker._monotonic", return_value=1000.0):
            first = await checker._acquire_browser()
            await checker._release_browser(first)
        with patch("checker._monotonic", return_value=10**9):
            assert await checker._acquire_browser() is first


class TestErrorPathHelpers:
    async def test_handle_helpers_return_false_on_playwright_errors(self):
        handle = MagicMock()
        handle.is_visible = AsyncMock(side_effect=PlaywrightError("detached"))
        handle.is_enabled = AsyncMock(side_effect=PlaywrightError("detached"))
        handle.inner_text = AsyncMock(side_effect=PlaywrightError("detached"))
        checker = Checker()
        assert await checker._handle_is_visible(handle) is False
        assert await checker._handle_is_enabled(handle) is False
        assert await checker._handle_indicates_out_of_stock(handle) is False

    async def test_page_text_and_bot_check_return_none_on_playwright_errors(self):
        page = MagicMock()
        page.evaluate = AsyncMock(side_effect=PlaywrightError("Target page closed"))
        page.title = AsyncMock(side_effect=PlaywrightError("Target page closed"))
        checker = Checker()
        assert await checker._read_page_text(page) is None
        assert await checker._get_page_out_of_stock_term(page) is None
        assert await checker._get_bot_check_signal(page) is None


class TestRequestBlocking:
    @staticmethod
    def _request(url, resource_type="document"):
        return MagicMock(url=url, resource_type=resource_type)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.google-analytics.com/collect?v=1",
            "https://connect.facebook.net/en_US/fbevents.js",
            "https://bam.nr-data.net/1/abc",
        ],
    )
    def test_blocks_tracker_hosts(self, url):
        assert _should_block_request(self._request(url, "script")) is True

    def test_does_not_block_page_whose_query_mentions_tracker_domain(self):
        url = "https://www.target.com/p/item/-/A-123?ref=newrelic.com&src=clarity.ms"
        assert _should_block_request(self._request(url)) is False

    def test_does_not_block_lookalike_host(self):
        assert _should_block_request(self._request("https://notclarity.ms/x", "script")) is False

    def test_blocks_heavy_resource_types(self):
        assert _should_block_request(self._request("https://www.target.com/a.png", "image")) is True


class TestCheckResults:
    def _checker(self, result):
        checker = Checker()
        checker._get_target_cart_button_with_timeout = AsyncMock(return_value=result)
        return checker

    async def test_in_stock_when_click_succeeds(self):
        result = await self._checker((_button(), True)).check(URL)
        assert result.status is StockStatus.IN_STOCK
        assert result.details == "Add-to-cart button is usable: add to cart"
        assert "click" not in result.details  # nothing is clicked (trial click only)

    async def test_in_stock_when_click_succeeds_but_details_unreadable(self):
        result = await self._checker((None, True)).check(URL)
        assert result.status is StockStatus.IN_STOCK
        assert "button is usable" in result.details
        assert "click" not in result.details

    @pytest.mark.parametrize(
        "outcome, expected",
        [
            ((_button(), False), "disabled"),
            ((_button(hidden=True), True), "not visible"),
            ((_button(text="Find Alternative"), True), "out of stock or alternative"),
            ((None, False), "No clear stock indicators"),
        ],
    )
    async def test_non_buy_states(self, outcome, expected):
        result = await self._checker(outcome).check(URL)
        assert result.status is not StockStatus.IN_STOCK
        assert expected in result.details

    async def test_retries_bot_checks_after_the_longer_blocked_delay(self):
        checker = Checker()
        checker._get_target_cart_button_with_timeout = AsyncMock(
            side_effect=[(None, None), (None, None), (_button(), True)]
        )
        with patch("checker.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await checker.check(URL, retry_delay=7, blocked_retry_delay=20)
        assert result.status is StockStatus.IN_STOCK
        assert checker._get_target_cart_button_with_timeout.await_count == 3
        assert sleep.await_count == 2
        sleep.assert_awaited_with(20)  # not the 7s used after an ordinary error

    async def test_blocked_retry_delay_defaults_to_15_seconds(self):
        checker = Checker()
        checker._get_target_cart_button_with_timeout = AsyncMock(
            side_effect=[(None, None), (_button(), True)]
        )
        with patch("checker.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await checker.check(URL)
        sleep.assert_awaited_once_with(15)

    async def test_returns_error_after_retry_exhaustion(self):
        checker = Checker()
        checker._get_target_cart_button_with_timeout = AsyncMock(
            side_effect=TimeoutError("timed out")
        )
        with patch("checker.asyncio.sleep", new_callable=AsyncMock):
            result = await checker.check(URL, max_attempts=2, retry_delay=0)
        assert result.status is StockStatus.UNKNOWN
        assert "2 attempts" in result.details
        assert "timed out" in result.details

    async def test_uses_instance_timeout_default(self):
        checker = Checker(attempt_timeout_seconds=17)
        checker._get_target_cart_button_with_timeout = AsyncMock(return_value=(_button(), True))
        await checker.check(URL, max_attempts=1)
        assert checker._get_target_cart_button_with_timeout.await_args.args[1] == 17


class TestCheck:
    async def _check(self, *results, **kwargs):
        checker = Checker()
        checker._get_target_cart_button_with_timeout = AsyncMock(side_effect=list(results))
        with patch("checker.asyncio.sleep", new_callable=AsyncMock):
            return await checker.check(URL, **kwargs)

    async def test_click_success_is_in_stock(self):
        result = await self._check((_button(), True))
        assert result.status is StockStatus.IN_STOCK

    async def test_all_bot_checks_is_blocked(self):
        result = await self._check((None, None), (None, None), (None, None))
        assert result.status is StockStatus.BLOCKED

    async def test_disabled_button_is_out_of_stock(self):
        result = await self._check((_button(), False))
        assert result.status is StockStatus.OUT_OF_STOCK

    async def test_out_of_stock_button_text_is_out_of_stock(self):
        result = await self._check((_button(text="Sold out"), False))
        assert result.status is StockStatus.OUT_OF_STOCK

    async def test_inconclusive_click_is_unknown(self):
        button = {**_button(), "click_inconclusive": True}
        result = await self._check((button, False))
        assert result.status is StockStatus.UNKNOWN

    async def test_no_button_with_page_phrase_is_out_of_stock(self):
        result = await self._check(({"found": False, "page_stock_term": "sold out"}, False))
        assert result.status is StockStatus.OUT_OF_STOCK

    async def test_no_button_without_stock_phrase_is_unknown_with_page_excerpt(self):
        info = {"found": False, "page_stock_term": None, "page_snippet": "Product details blocked"}
        result = await self._check((info, False))
        assert result.status is StockStatus.UNKNOWN  # the word "blocked" in the text doesn't matter
        assert "Page text: Product details blocked" in result.details

    async def test_unreadable_page_is_unknown(self):
        result = await self._check((None, False))
        assert result.status is StockStatus.UNKNOWN
        assert "could not be read" in result.details

    async def test_exhausted_errors_are_unknown_even_if_message_says_blocked(self):
        result = await self._check(
            RuntimeError("request blocked"), RuntimeError("request blocked"), max_attempts=2
        )
        assert result.status is StockStatus.UNKNOWN


def _fake_browser(connected=True):
    browser = MagicMock()
    browser.is_connected = MagicMock(return_value=connected)
    browser.close = AsyncMock()
    return browser


def _checker_with_fake_launches():
    """A Checker whose _launch_browser hands out fresh fake browsers; returns (checker, launched)."""
    checker = Checker()
    launched = []

    async def launch():
        browser = _fake_browser()
        playwright = MagicMock(stop=AsyncMock())
        checker._browser, checker._playwright = browser, playwright
        launched.append(browser)

    checker._launch_browser = launch
    return checker, launched


class TestBrowserRecovery:
    async def test_timeout_raises_builtin_timeout_error(self):
        checker = Checker()
        checker.get_target_cart_button = AsyncMock(side_effect=asyncio.TimeoutError)
        with pytest.raises(TimeoutError, match="exceeded 1s"):
            await checker._get_target_cart_button_with_timeout(URL, 1)

    async def test_hung_check_retires_browser_without_killing_sibling(self):
        checker, launched = _checker_with_fake_launches()
        sibling_may_finish = asyncio.Event()

        async def run(url, browser, deadline=None):
            if url == "hang":
                await asyncio.Event().wait()  # never completes
            await sibling_may_finish.wait()
            return _button(), True

        checker._run_cart_button_check = run

        sibling = asyncio.create_task(checker.get_target_cart_button("sibling"))
        await asyncio.sleep(0)
        with pytest.raises(TimeoutError):
            await checker._get_target_cart_button_with_timeout("hang", 0.05)

        hung_browser = launched[0]
        # Retired, but not closed while the sibling is still using it.
        assert checker._browser is None
        hung_browser.close.assert_not_awaited()

        # A new check gets a fresh browser immediately, without waiting for the sibling.
        sibling_may_finish.set()
        await checker.get_target_cart_button("next")
        assert len(launched) == 2

        # The sibling completes normally, then the retired browser is closed.
        assert await sibling == (_button(), True)
        hung_browser.close.assert_awaited_once()
        launched[1].close.assert_not_awaited()
        assert checker._retired_browsers == {}

    async def test_unused_disconnected_browser_is_replaced_and_closed(self):
        checker, launched = _checker_with_fake_launches()
        checker._run_cart_button_check = AsyncMock(return_value=(_button(), True))
        await checker.get_target_cart_button(URL)
        launched[0].is_connected.return_value = False

        await checker.get_target_cart_button(URL)

        assert len(launched) == 2
        launched[0].close.assert_awaited_once()

    @pytest.mark.parametrize("launch_error", [RuntimeError("Executable doesn't exist"), asyncio.CancelledError()])
    async def test_failed_launch_stops_the_playwright_driver(self, launch_error):
        driver = MagicMock(stop=AsyncMock())
        driver.chromium.launch = AsyncMock(side_effect=launch_error)
        starter = MagicMock(start=AsyncMock(return_value=driver))
        checker = Checker()

        with patch("checker.async_playwright", return_value=starter):
            with pytest.raises(type(launch_error)):
                await checker._acquire_browser()

        driver.stop.assert_awaited_once()
        assert checker._playwright is None and checker._browser is None

    async def test_repeated_failed_launches_leave_no_driver_running(self):
        drivers = []

        async def start():
            driver = MagicMock(stop=AsyncMock())
            driver.chromium.launch = AsyncMock(side_effect=RuntimeError("Executable doesn't exist"))
            drivers.append(driver)
            return driver

        checker = Checker()
        with patch("checker.async_playwright", return_value=MagicMock(start=start)):
            for _ in range(3):
                with pytest.raises(RuntimeError):
                    await checker._acquire_browser()

        assert len(drivers) == 3
        for driver in drivers:
            driver.stop.assert_awaited_once()

    async def test_start_reports_missing_chromium_with_install_instructions(self):
        driver = MagicMock(stop=AsyncMock())
        driver.chromium.launch = AsyncMock(
            side_effect=PlaywrightError("BrowserType.launch: Executable doesn't exist at C:\\x\\chrome.exe")
        )
        checker = Checker()
        with patch("checker.async_playwright", return_value=MagicMock(start=AsyncMock(return_value=driver))):
            with pytest.raises(BrowserUnavailableError, match="playwright install chromium"):
                await checker.start()
        driver.stop.assert_awaited_once()

    async def test_start_reports_other_launch_failures(self):
        driver = MagicMock(stop=AsyncMock())
        driver.chromium.launch = AsyncMock(side_effect=PlaywrightError("spawn EACCES\nmore detail"))
        checker = Checker()
        with patch("checker.async_playwright", return_value=MagicMock(start=AsyncMock(return_value=driver))):
            with pytest.raises(BrowserUnavailableError, match="Could not start Chromium: .*spawn EACCES$"):
                await checker.start()

    async def test_start_leaves_the_browser_running_and_unused(self):
        checker, launched = _checker_with_fake_launches()
        await checker.start()
        assert len(launched) == 1
        assert checker._browser is launched[0]
        assert checker._browser_users == {}  # released: not counted as in use

    async def test_aclose_closes_current_and_retired_browsers(self):
        checker = Checker()
        current, retired = _fake_browser(), _fake_browser()
        checker._browser, checker._playwright = current, MagicMock(stop=AsyncMock())
        checker._retired_browsers = {retired: MagicMock(stop=AsyncMock())}

        await checker.aclose()

        current.close.assert_awaited_once()
        retired.close.assert_awaited_once()
        assert checker._browser is None and checker._retired_browsers == {}

    async def test_aclose_resets_shared_browser(self):
        checker = Checker()
        checker._reset_browser = AsyncMock()
        await checker.aclose()
        checker._reset_browser.assert_awaited_once()