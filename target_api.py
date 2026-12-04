"""Stock checks for Target products through Target's own stock API.

A Target product page loads its stock information separately, from the same API this
module asks directly (``product_fulfillment_v1``). Asking it directly needs one small
request per product instead of a whole page load (dozens of requests, a browser and an
add-to-cart button to recognise), and its answer is unambiguous JSON.

Target protects the API with PerimeterX bot protection, which refuses some requests
(HTTP 435 with a "px-captcha" page), more of them the more often you ask. A refused
request is reported as ``blocked``, never as a stock result, so the notifier's retry and
pause logic deals with it.
"""

import asyncio
import logging

import requests

from checker import (
    RetailerBlockedError,
    StockResult,
    StockStatus,
    default_user_agent,
    run_attempts,
)
from stores import tcin_from_url

logger = logging.getLogger(__name__)

# The key Target's own web pages send with every API request (it is public: it is in
# every product page). Not tied to an account.
TARGET_WEB_API_KEY = "9f36aeafbe60771e321a7cc95a78140772ab3e96"
FULFILLMENT_URL = (
    "https://redsky.target.com/redsky_aggregations/v1/web/product_fulfillment_v1"
)
SOURCE = "target_api"
DEFAULT_REQUEST_TIMEOUT = 15

# 435 is what PerimeterX answers with; 403/429 are the usual "denied" / "rate limited".
_BLOCKED_HTTP_STATUSES = (403, 429, 435)
_BLOCK_PAGE_MARKERS = ("px-captcha", "perimeterx", "blockscript")

# Availability statuses that mean the item can be ordered through that channel now.
_ORDERABLE_STATUSES = {"IN_STOCK", "LIMITED_STOCK", "PRE_ORDER_SELLABLE"}


class TargetBlockedError(RetailerBlockedError):
    """Target's bot protection refused the request."""


class TargetApiError(Exception):
    """The request failed for a reason that may be temporary (network, server error)."""


def _status(mapping):
    value = (mapping or {}).get("availability_status") if isinstance(mapping, dict) else None
    return str(value).upper() if value else None


def classify_fulfillment(payload):
    """Turn a product_fulfillment_v1 JSON answer into a StockResult.

    In stock means the item can be ordered online now: shipped, picked up at the store
    or delivered the same day. Stock only on the store's shelf is listed in the details
    but, like the browser check's add-to-cart button, doesn't count as in stock.
    """
    product = ((payload or {}).get("data") or {}).get("product") or {}
    fulfillment = product.get("fulfillment")
    if not isinstance(fulfillment, dict):
        errors = (payload or {}).get("errors") or []
        message = "; ".join(
            str(err.get("message")) for err in errors if isinstance(err, dict) and err.get("message")
        )
        return StockResult(
            StockStatus.UNKNOWN,
            "Target returned no stock data for this product"
            + (f": {message}" if message else " (is the product number in the url right?)"),
            source=SOURCE,
        )

    online = [("shipping", _status(fulfillment.get("shipping_options")))]
    shelf = []
    for store in fulfillment.get("store_options") or []:
        if not isinstance(store, dict):
            continue
        store_name = (store.get("store") or {}).get("location_name") or store.get("location_id") or "store"
        online.append((f"pickup at {store_name}", _status(store.get("order_pickup"))))
        shelf.append((f"in store at {store_name}", _status(store.get("in_store_only"))))
    online.append(("same-day delivery", _status(fulfillment.get("scheduled_delivery"))))

    known = [(label, status) for label, status in online + shelf if status]
    summary = ", ".join(f"{label}: {status.lower().replace('_', ' ')}" for label, status in known)

    orderable = [label for label, status in online if status in _ORDERABLE_STATUSES]
    if orderable:
        return StockResult(
            StockStatus.IN_STOCK,
            f"Available to order ({', '.join(orderable)}). {summary}",
            source=SOURCE,
        )
    if not any(status for _, status in online):
        return StockResult(
            StockStatus.UNKNOWN,
            "Target's stock data had no availability for shipping, pickup or delivery"
            + (f" ({summary})" if summary else ""),
            source=SOURCE,
        )
    sold_out = " Target lists it as sold out." if fulfillment.get("sold_out") else ""
    return StockResult(StockStatus.OUT_OF_STOCK, f"{summary}.{sold_out}", source=SOURCE)


class TargetApiChecker:
    """Checks Target products with one API request each (see the module docstring).

    ``store_id`` is the Target store whose pickup stock is checked (and which the API
    requires for every request).
    """

    def __init__(self, store_id, user_agent=None, request_timeout=DEFAULT_REQUEST_TIMEOUT, session=None):
        self.store_id = str(store_id)
        self.user_agent = user_agent or default_user_agent()
        self.request_timeout = request_timeout
        self._session = session or requests.Session()

    def close(self):
        self._session.close()

    def fetch(self, tcin):
        """One API request (blocking). Returns the parsed JSON.

        Raises TargetBlockedError when the bot protection refuses the request, and
        TargetApiError for anything else that went wrong.
        """
        params = {
            "key": TARGET_WEB_API_KEY,
            "tcin": tcin,
            "store_id": self.store_id,
            "required_store_id": self.store_id,
            "has_required_store_id": "true",
        }
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://www.target.com",
            "Referer": "https://www.target.com/",
        }
        try:
            resp = self._session.get(
                FULFILLMENT_URL, params=params, headers=headers, timeout=self.request_timeout
            )
        except requests.RequestException as exc:
            raise TargetApiError(f"request failed: {type(exc).__name__}: {exc}") from exc

        head = (resp.text or "")[:2000].lower()
        if resp.status_code in _BLOCKED_HTTP_STATUSES or any(m in head for m in _BLOCK_PAGE_MARKERS):
            raise TargetBlockedError(f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise TargetApiError(f"HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:  # includes requests' JSONDecodeError
            raise TargetApiError("the answer was not valid JSON") from exc

    async def check(self, url, max_attempts=3, retry_delay=3, blocked_retry_delay=15):
        """Return a StockResult for the Target product at ``url``.

        Same contract as Checker.check: ``max_attempts`` requests at most, with
        ``retry_delay`` seconds between them after an error and ``blocked_retry_delay``
        seconds after a block.
        """
        tcin = tcin_from_url(url)
        if not tcin:
            return StockResult(
                StockStatus.UNKNOWN,
                "The url has no Target product number (the A-12345678 part at the end)",
                source=SOURCE,
            )
        payload, failed = await run_attempts(
            lambda: asyncio.to_thread(self.fetch, tcin),
            url,
            max_attempts=max_attempts,
            retry_delay=retry_delay,
            blocked_retry_delay=blocked_retry_delay,
            source=SOURCE,
        )
        return failed if failed is not None else classify_fulfillment(payload)
