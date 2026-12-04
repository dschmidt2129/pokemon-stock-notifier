"""Which store a product URL belongs to. No third-party imports, so config.py can use it
without loading the browser or HTTP libraries."""

import re
from urllib.parse import urlparse

# Target product URLs end in "/-/A-<TCIN>", the product's number (e.g. A-94300067).
_TCIN_RE = re.compile(r"/A-(\d+)(?:[/?#]|$)")


def hostname(url):
    """The URL's host name in lower case ("" if it has none)."""
    return (urlparse(str(url or "")).hostname or "").lower()


def host_matches(host, domain):
    """True if ``host`` is ``domain`` or one of its subdomains (www.target.com, target.com)."""
    return host == domain or host.endswith("." + domain)


def is_target_url(url):
    return host_matches(hostname(url), "target.com")


def tcin_from_url(url):
    """The product number (TCIN) in a Target product URL, or None if it has none."""
    match = _TCIN_RE.search(urlparse(str(url or "")).path + "/")
    return match.group(1) if match else None
