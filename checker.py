"""What a stock check returns, and the retry logic around it (see target_api.py)."""

import asyncio
import logging
import sys
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)


class StockStatus(str, Enum):
    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


class RetailerBlockedError(Exception):
    """The retailer refused a check: a bot-check page, access denied or rate limited."""


@dataclass(frozen=True)
class StockResult:
    status: StockStatus
    details: str


# Seconds to wait before retrying after a block (config:
# checker_blocked_retry_delay_seconds).
DEFAULT_BLOCKED_RETRY_DELAY = 15

# shortcut: fixed Chrome version, raise it when blocks increase (or set user_agent).
_CHROME_MAJOR = "159"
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


def default_user_agent(platform=None):
    """A desktop Chrome User-Agent for this OS."""
    ua_platform = _UA_PLATFORMS.get(platform or sys.platform, _UA_PLATFORMS["linux"])
    return _USER_AGENT_TEMPLATE.format(platform=ua_platform, major=_CHROME_MAJOR)


async def run_attempts(attempt, url, *, max_attempts, retry_delay, blocked_retry_delay):
    """Await ``attempt()`` until one call returns, making at most ``max_attempts`` calls.

    Returns ``(value, None)`` with the first value returned, or ``(None, result)`` when
    the last attempt also failed: a BLOCKED StockResult if it raised RetailerBlockedError,
    otherwise an UNKNOWN one. Waits ``blocked_retry_delay`` seconds after a block
    (retrying a bot check within seconds is usually blocked again) and ``retry_delay``
    seconds after any other error.
    """
    for number in range(1, max_attempts + 1):
        last = number == max_attempts
        try:
            return await attempt(), None
        except RetailerBlockedError as exc:
            if last:
                logger.error("All %d attempts blocked by the retailer for %s", max_attempts, url)
                return None, StockResult(
                    StockStatus.BLOCKED,
                    f"The retailer blocked all {max_attempts} attempts ({exc})",
                )
            logger.warning(
                "Retailer blocked attempt %d/%d for %s (%s); retrying in %ss…",
                number, max_attempts, url, exc, blocked_retry_delay,
            )
            await asyncio.sleep(blocked_retry_delay)
        except Exception as exc:  # noqa: BLE001 - retry all transient checker failures
            logger.warning("Check attempt %d/%d failed for %s: %s", number, max_attempts, url, exc)
            if last:
                logger.error("All %d attempts failed for %s", max_attempts, url)
                return None, StockResult(
                    StockStatus.UNKNOWN,
                    f"Checker failed after {max_attempts} attempts: {exc}",
                )
            logger.debug("Retrying in %ss…", retry_delay)
            await asyncio.sleep(retry_delay)
    raise ValueError("max_attempts must be at least 1")
