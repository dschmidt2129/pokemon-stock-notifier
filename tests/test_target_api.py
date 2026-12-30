from unittest.mock import MagicMock, patch

import pytest
import requests

import target_api
from checker import StockStatus
from config import ConfigError, validate_config
from stores import is_target_url, tcin_from_url
from target_api import (
    TargetApiChecker,
    TargetApiError,
    TargetBlockedError,
    classify_fulfillment,
)

URL = "https://www.target.com/p/pok-233-mon-booster-bundle/-/A-94300067"


def _payload(shipping="OUT_OF_STOCK", pickup="UNAVAILABLE", in_store="OUT_OF_STOCK",
             same_day="UNAVAILABLE", sold_out=False):
    """A product_fulfillment_v1 answer shaped like Target's (trimmed to what is read)."""
    return {"data": {"product": {"tcin": "94300067", "fulfillment": {
        "sold_out": sold_out,
        "shipping_options": {"availability_status": shipping},
        "store_options": [{
            "location_id": "1972",
            "store": {"location_name": "Whitehall"},
            "order_pickup": {"availability_status": pickup},
            "in_store_only": {"availability_status": in_store},
        }],
        "scheduled_delivery": {"availability_status": same_day},
    }}}}


# --- URLs ---------------------------------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    (URL, "94300067"),
    ("https://www.target.com/p/x/-/A-1011209279#lnk=sametab", "1011209279"),
    ("https://www.target.com/p/x/-/A-94300067?preselect=1", "94300067"),
    ("https://www.target.com/p/x", None),
    ("https://www.target.com/p/x/-/A-12ab", None),
])
def test_tcin_from_url(url, expected):
    assert tcin_from_url(url) == expected


def test_is_target_url():
    assert is_target_url(URL)
    assert is_target_url("https://target.com/p/x/-/A-1")
    assert not is_target_url("https://www.walmart.com/ip/x/1")
    assert not is_target_url("https://nottarget.com/p/x/-/A-1")


# --- Reading the answer -------------------------------------------------------------

def test_everything_out_of_stock_is_out_of_stock_with_a_summary():
    result = classify_fulfillment(_payload(sold_out=True))
    assert result.status is StockStatus.OUT_OF_STOCK
    assert "shipping: out of stock" in result.details
    assert "pickup at Whitehall: unavailable" in result.details
    assert "sold out" in result.details


@pytest.mark.parametrize("kwargs, channel", [
    ({"shipping": "IN_STOCK"}, "shipping"),
    ({"shipping": "LIMITED_STOCK"}, "shipping"),
    ({"shipping": "PRE_ORDER_SELLABLE"}, "shipping"),
    ({"pickup": "IN_STOCK"}, "pickup at Whitehall"),
    ({"same_day": "IN_STOCK"}, "same-day delivery"),
])
def test_any_online_channel_in_stock_is_in_stock(kwargs, channel):
    result = classify_fulfillment(_payload(**kwargs))
    assert result.status is StockStatus.IN_STOCK
    assert f"Available to order ({channel})" in result.details


def test_shelf_only_stock_is_not_in_stock_but_is_reported():
    # Can't be ordered online.
    result = classify_fulfillment(_payload(in_store="IN_STOCK"))
    assert result.status is StockStatus.OUT_OF_STOCK
    assert "in store at Whitehall: in stock" in result.details


def test_answer_without_stock_data_is_unknown_and_shows_targets_message():
    result = classify_fulfillment({"errors": [{"message": "No product found with tcin 1"}]})
    assert result.status is StockStatus.UNKNOWN
    assert "No product found with tcin 1" in result.details


def test_answer_without_any_online_status_is_unknown():
    payload = _payload()
    fulfillment = payload["data"]["product"]["fulfillment"]
    fulfillment["shipping_options"] = {}
    fulfillment["scheduled_delivery"] = None
    fulfillment["store_options"][0]["order_pickup"] = {}
    result = classify_fulfillment(payload)
    assert result.status is StockStatus.UNKNOWN
    assert "in store at Whitehall: out of stock" in result.details


# --- The request --------------------------------------------------------------------

def _response(status=200, text="{}", json_value=None):
    resp = MagicMock(status_code=status, text=text)
    if json_value is not None:
        resp.json.return_value = json_value
    else:
        resp.json.side_effect = ValueError("no json")
    return resp


def _checker(resp=None, error=None):
    session = MagicMock()
    if error is not None:
        session.get.side_effect = error
    else:
        session.get.return_value = resp
    return TargetApiChecker(1972, user_agent="UA", session=session), session


def test_fetch_sends_the_product_and_store():
    checker, session = _checker(_response(json_value={"ok": 1}))
    assert checker.fetch("94300067") == {"ok": 1}
    params = session.get.call_args.kwargs["params"]
    assert params["tcin"] == "94300067"
    assert params["store_id"] == "1972"
    assert params["key"] == target_api.TARGET_WEB_API_KEY
    assert session.get.call_args.kwargs["headers"]["User-Agent"] == "UA"


@pytest.mark.parametrize("status, text", [
    (435, '{"appId":"PXGWPp4wUS","blockScript":"https://captcha.px-cdn.net/x"}'),
    (403, "Forbidden"),
    (429, "Too many requests"),
    (200, '<meta name="description" content="px-captcha"><title>Access denied</title>'),
])
def test_fetch_recognises_a_block(status, text):
    checker, _ = _checker(_response(status, text))
    with pytest.raises(TargetBlockedError):
        checker.fetch("1")


@pytest.mark.parametrize("resp, error", [
    (_response(500, "oops"), None),
    (_response(200, "not json"), None),
    (None, requests.ConnectionError("down")),
])
def test_fetch_reports_other_failures_as_errors(resp, error):
    checker, _ = _checker(resp, error)
    with pytest.raises(TargetApiError):
        checker.fetch("1")


async def test_check_returns_the_classified_answer():
    checker, _ = _checker(_response(json_value=_payload(shipping="IN_STOCK")))
    result = await checker.check(URL)
    assert result.status is StockStatus.IN_STOCK


async def test_check_without_product_number_is_unknown_without_a_request():
    checker, session = _checker()
    result = await checker.check("https://www.target.com/p/x")
    assert result.status is StockStatus.UNKNOWN
    session.get.assert_not_called()


async def test_check_retries_a_block_and_reports_blocked_when_it_persists():
    checker, _ = _checker()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with patch.object(checker, "fetch", side_effect=TargetBlockedError("HTTP 435")), \
         patch("target_api.asyncio.sleep", side_effect=fake_sleep):
        result = await checker.check(URL, max_attempts=3, retry_delay=1, blocked_retry_delay=20)
    assert result.status is StockStatus.BLOCKED
    assert sleeps == [20, 20]


async def test_check_recovers_when_a_retry_gets_through():
    checker, _ = _checker()

    async def fake_sleep(seconds):
        pass

    outcomes = [TargetBlockedError("HTTP 435"), TargetApiError("HTTP 500"), _payload()]
    with patch.object(checker, "fetch", side_effect=outcomes), \
         patch("target_api.asyncio.sleep", side_effect=fake_sleep):
        result = await checker.check(URL, max_attempts=3)
    assert result.status is StockStatus.OUT_OF_STOCK


async def test_check_reports_unknown_after_repeated_errors():
    checker, _ = _checker()

    async def fake_sleep(seconds):
        pass

    with patch.object(checker, "fetch", side_effect=TargetApiError("HTTP 502")), \
         patch("target_api.asyncio.sleep", side_effect=fake_sleep):
        result = await checker.check(URL, max_attempts=2)
    assert result.status is StockStatus.UNKNOWN
    assert "HTTP 502" in result.details


# --- Config -------------------------------------------------------------------------

def test_target_products_need_a_store_id():
    with pytest.raises(ConfigError, match="target_store_id is missing"):
        validate_config({}, [{"name": "T", "url": URL}])
    validate_config({"target_store_id": 1972}, [{"name": "T", "url": URL}])
    validate_config({"target_store_id": "1972"}, [{"name": "T", "url": URL}])


@pytest.mark.parametrize("url", ["https://www.walmart.com/ip/x/123", "https://nottarget.com/p/x/-/A-1"])
def test_products_on_other_stores_are_rejected(url):
    with pytest.raises(ConfigError, match="only Target products"):
        validate_config({"target_store_id": 1972}, [{"name": "W", "url": url}])


@pytest.mark.parametrize("store_id", [0, -5, "Whitehall", "", True, 19.72])
def test_bad_store_id_is_rejected(store_id):
    with pytest.raises(ConfigError, match="target_store_id must be"):
        validate_config({"target_store_id": store_id}, [{"name": "T", "url": URL}])


def test_target_url_without_product_number_is_rejected():
    with pytest.raises(ConfigError, match="without the product number"):
        validate_config({"target_store_id": 1972}, [{"name": "T", "url": "https://www.target.com/p/x"}])


async def test_run_attempts_needs_at_least_one_attempt():
    from checker import run_attempts

    async def attempt():
        return "never called"

    with pytest.raises(ValueError, match="at least 1"):
        await run_attempts(attempt, URL, max_attempts=0, retry_delay=0, blocked_retry_delay=0)
