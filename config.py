import difflib
import logging
import os
import re
import ssl
from pathlib import Path
from urllib.parse import urlparse

import yaml

from backends import WEBHOOK_FORMATS, email_is_encrypted, parse_recipients
from stores import host_matches, hostname, is_target_url, tcin_from_url

EMAIL_ENV_KEYS = (
    "SMTP_SERVER",
    "SMTP_PORT",
    "EMAIL_USERNAME",
    "EMAIL_PASSWORD",
    "EMAIL_FROM",
    "EMAIL_TO",
    "EMAIL_SUBJECT_PREFIX",
    "EMAIL_BODY",
    "EMAIL_USE_TLS",
    "EMAIL_USE_SSL",
    "EMAIL_CA_FILE",
)
WEBHOOK_ENV_KEYS = ("WEBHOOK_URL", "WEBHOOK_FORMAT")
# The project folder: relative paths for config.yml, .env and the state file are
# resolved against this, not the current working directory.
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_FILE = "stock_state.json"
# Stores the notifier knows how to check: Target through its stock API (target_api.py),
# Walmart through its add-to-cart button (checker.py).
SUPPORTED_STORE_DOMAINS = ("target.com", "walmart.com")
# Supported stores whose detection is known not to work reliably yet, with the reason.
UNRELIABLE_STORE_DOMAINS = {
    "walmart.com": (
        "Walmart detection isn't working reliably yet (because of how Walmart loads its "
        "pages), so this product will usually come back 'unknown' and may never be "
        "reported in stock"
    ),
}

# Every setting config.yml may contain, for the "unknown setting" warning.
KNOWN_SETTINGS = (
    "products",
    "interval_seconds",
    "interval_jitter_percent",
    "stock_notification_cooldown_minutes",
    "checker_attempt_timeout_seconds",
    "checker_max_attempts",
    "checker_retry_delay_seconds",
    "checker_blocked_retry_delay_seconds",
    "browser_concurrency",
    "notify_desktop",
    "webhook_url",
    "webhook_format",
    "user_agent",
    "target_store_id",
    "state_file",
    "log_level",
    "log_file",
    "email",
)
KNOWN_EMAIL_SETTINGS = (
    "smtp_server",
    "smtp_port",
    "username",
    "password",
    "from",
    "to",
    "subject_prefix",
    "body",
    "use_tls",
    "use_ssl",
    "ca_file",
)
KNOWN_PRODUCT_SETTINGS = ("name", "url")
# Settings that used to exist but never did anything; warned about, otherwise ignored.
_REMOVED_KEYS = ("check_delay_seconds",)

logger = logging.getLogger(__name__)

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
DEFAULT_LOG_FILE = "notifier.log"


class ConfigError(ValueError):
    """A problem with config.yml or .env that the user has to fix. The message says what
    to change; the entry point shows it as one line instead of a traceback."""


def parse_env_bool(value):
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    return None


_INLINE_COMMENT = re.compile(r"\s#")


def parse_dotenv_line(line):
    """Parse one .env line into ``(key, value)``, or return None for blanks/comments.

    Supports an optional ``export`` prefix, single- or double-quoted values (anything
    after the closing quote, such as a comment, is ignored), and inline comments on
    unquoted values. An inline comment must be preceded by whitespace, so a ``#``
    inside a value (e.g. a password like ``pa#ss``) is kept.
    """
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith(("export ", "export\t")):
        line = line[len("export"):].lstrip()
    if "=" not in line:
        return None
    key, value = line.split("=", 1)
    key = key.strip()
    value = value.strip()
    if not key:
        return None

    if value[:1] in ('"', "'"):
        closing = value.find(value[0], 1)
        if closing != -1:
            return key, value[1:closing]
        return key, value  # unbalanced quote: keep the raw value

    comment = _INLINE_COMMENT.search(value)
    if comment:
        value = value[: comment.start()].rstrip()
    return key, value


def load_dotenv(path=".env"):
    env_path = Path(path)
    if not env_path.is_file():
        return {}

    env = {}
    # utf-8-sig drops the byte-order mark some Windows editors (older Notepad,
    # PowerShell 5's Set-Content/Out-File -Encoding utf8) put at the start of the file.
    # Read as plain utf-8, the mark sticks to the first key ("﻿WEBHOOK_URL"), and
    # that setting is silently ignored.
    try:
        with env_path.open("r", encoding="utf-8-sig") as f:
            lines = f.readlines()
    except UnicodeDecodeError:
        # The message names the file only: the decoder's text could quote a secret.
        raise ConfigError(
            f"{env_path} is not saved as UTF-8 text. Open it in a text editor and save "
            "it with UTF-8 encoding"
        ) from None
    except OSError as exc:
        raise ConfigError(f"Could not read {env_path}: {exc.strerror or exc}") from None
    for line in lines:
        parsed = parse_dotenv_line(line)
        if parsed is not None:
            key, value = parsed
            env[key] = value
    return env


def _env_with_overrides(path, keys, dotenv=None):
    """The .env values (read from ``path`` unless ``dotenv`` is given), with any of
    ``keys`` set in the real environment taking precedence, matching the usual dotenv
    convention so a value can be overridden from the shell."""
    env = dict(load_dotenv(path) if dotenv is None else dotenv)
    for key in keys:
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def load_email_env_config(path=".env", dotenv=None):
    env = _env_with_overrides(path, EMAIL_ENV_KEYS, dotenv)

    if not env:
        return {}

    email_cfg = {
        "smtp_server": env.get("SMTP_SERVER"),
        "smtp_port": env.get("SMTP_PORT"),
        "username": env.get("EMAIL_USERNAME"),
        "password": env.get("EMAIL_PASSWORD"),
        "from": env.get("EMAIL_FROM"),
        "to": env.get("EMAIL_TO"),
        "subject_prefix": env.get("EMAIL_SUBJECT_PREFIX"),
        "body": env.get("EMAIL_BODY"),
        "use_tls": _env_bool_setting(env.get("EMAIL_USE_TLS")),
        "use_ssl": _env_bool_setting(env.get("EMAIL_USE_SSL")),
        "ca_file": env.get("EMAIL_CA_FILE"),
    }

    if any(email_cfg.get(key) for key in ("smtp_server", "username", "password", "from", "to")):
        # An empty value (e.g. "SMTP_PORT=") means "not set", so the default applies.
        return {"email": {k: v for k, v in email_cfg.items() if v not in (None, "")}}
    return {}


def _env_bool_setting(value):
    """A .env true/false setting: the parsed bool, None if unset or empty, or the raw
    text if it isn't a recognised boolean, so validate_config can report the typo
    instead of the default being used silently."""
    if value is None or not str(value).strip():
        return None
    parsed = parse_env_bool(value)
    return value if parsed is None else parsed


def load_webhook_env_config(path=".env", dotenv=None):
    """Return webhook settings from .env / the environment (environment wins).

    The webhook URL works like a password (anyone holding it can post to the channel),
    so it belongs in the git-ignored .env file rather than in config.yml.
    """
    env = _env_with_overrides(path, WEBHOOK_ENV_KEYS, dotenv)

    webhook_cfg = {}
    if env.get("WEBHOOK_URL"):
        webhook_cfg["webhook_url"] = env["WEBHOOK_URL"]
    if env.get("WEBHOOK_FORMAT"):
        webhook_cfg["webhook_format"] = env["WEBHOOK_FORMAT"].strip().lower()
    return webhook_cfg


def resolve_path(path):
    """Return ``path`` as an absolute path, treating a relative one as relative to the
    project folder (where notifier.py lives) rather than the current working directory.

    This lets the notifier be started from anywhere (another folder, a scheduled task,
    a shortcut) and still find its config.yml, .env and state file.
    """
    path = Path(path)
    return path if path.is_absolute() else PROJECT_DIR / path


def load_config(path="config.yml", env_path=".env"):
    path = resolve_path(path)
    env_path = resolve_path(env_path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise ConfigError(
            f"{path} not found. Create it (see the README's Setup section) and list "
            "the products to watch"
        ) from None
    except UnicodeDecodeError:
        raise ConfigError(
            f"{path} is not saved as UTF-8 text. Open it in a text editor and save it "
            "with UTF-8 encoding"
        ) from None
    except OSError as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from None
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"{path} must contain settings (`name: value` lines, such as `products:`), "
            f"not a {type(cfg).__name__}"
        )

    for key in _REMOVED_KEYS:
        if key in cfg:
            logger.warning("%s in %s no longer has any effect; it can be removed", key, path)
    warn_unknown_settings(cfg, path)
    if cfg.get("webhook_url"):
        logger.warning(
            "webhook_url is set in %s, which is tracked by git; move it to WEBHOOK_URL in "
            "the .env file to keep it private",
            path,
        )
    if isinstance(cfg.get("email"), dict) and cfg["email"].get("password"):
        logger.warning(
            "The email password is set in %s, which is tracked by git; move it to "
            "EMAIL_PASSWORD in the .env file to keep it private",
            path,
        )
    # Accept "Discord", " slack " etc. in config.yml, as .env's WEBHOOK_FORMAT already does.
    if isinstance(cfg.get("webhook_format"), str):
        cfg["webhook_format"] = cfg["webhook_format"].strip().lower()
    # Read .env once and share it. .env / environment values take precedence over config.yml.
    dotenv = load_dotenv(env_path)
    cfg.update(load_webhook_env_config(env_path, dotenv))

    email_env = load_email_env_config(env_path, dotenv)
    if email_env:
        # `email:` with no value in YAML yields None; treat it as an empty mapping.
        # A non-mapping value is left for validate_config to report.
        base_email = cfg.get("email") or {}
        if isinstance(base_email, dict):
            cfg["email"] = {**base_email, **email_env["email"]}

    # Like the other files, a relative EMAIL_CA_FILE is relative to the project folder.
    email_cfg = cfg.get("email")
    if isinstance(email_cfg, dict) and isinstance(email_cfg.get("ca_file"), str) and email_cfg["ca_file"]:
        email_cfg["ca_file"] = str(resolve_path(email_cfg["ca_file"]))

    return cfg


def _did_you_mean(key, known):
    match = difflib.get_close_matches(str(key), known, n=1, cutoff=0.6)
    return f"; did you mean {match[0]!r}?" if match else ""


def warn_unknown_settings(cfg, path="config.yml"):
    """Warn about setting names config.yml doesn't use (most likely typos).

    Without this, ``notify_dekstop: false`` or ``interval_second: 120`` would silently
    do nothing and the default would apply. Checked: top-level settings, the ``email``
    section and each product entry. Legacy product keys (``*_url``, used only when
    there is no ``products`` list) are allowed.
    """
    has_product_list = bool(cfg.get("products"))
    for key in cfg:
        if key in KNOWN_SETTINGS or key in _REMOVED_KEYS:
            continue
        if not has_product_list and str(key).endswith("_url"):
            continue  # an old-style product entry (see build_product_list)
        hint = _did_you_mean(key, KNOWN_SETTINGS)
        if not hint and str(key).endswith("_url"):
            hint = "; old-style *_url products are ignored when a products list is present"
        logger.warning("Unknown setting %r in %s is ignored%s", key, path, hint)

    email_cfg = cfg.get("email")
    if isinstance(email_cfg, dict):
        for key in email_cfg:
            if key not in KNOWN_EMAIL_SETTINGS:
                logger.warning(
                    "Unknown email setting %r in %s is ignored%s",
                    key,
                    path,
                    _did_you_mean(key, KNOWN_EMAIL_SETTINGS),
                )

    products = cfg.get("products")
    if isinstance(products, list):
        for index, product in enumerate(products, start=1):
            if not isinstance(product, dict):
                continue  # reported by build_product_list
            for key in product:
                if key not in KNOWN_PRODUCT_SETTINGS:
                    logger.warning(
                        "Unknown setting %r in product entry #%d is ignored%s",
                        key,
                        index,
                        _did_you_mean(key, KNOWN_PRODUCT_SETTINGS),
                    )


# Top-level keys ending in "_url" that are settings, not legacy product URLs.
_NON_PRODUCT_URL_KEYS = {"webhook_url"}


def build_product_list(cfg):
    products = cfg.get("products")
    if products:
        if not isinstance(products, list):
            raise ConfigError("The 'products' config section must be a list")
        product_list = []
        for index, product in enumerate(products, start=1):
            if not isinstance(product, dict):
                raise ConfigError(
                    f"Product entry #{index} must be a mapping with 'name' and 'url': {product!r}"
                )
            # Keep entries without a URL so validate_config can report them
            # instead of silently dropping a misconfigured product.
            # Always text: YAML reads `name: 151` (a Pokémon set) as a number, which
            # would break joining the names for the combined desktop popup.
            name = product.get("name") or product.get("url") or f"product #{index}"
            product_list.append({"name": str(name), "url": product.get("url")})
        return product_list

    fallback = []
    for key, value in cfg.items():
        if (
            isinstance(key, str)
            and key.endswith("_url")
            and key not in _NON_PRODUCT_URL_KEYS
            and isinstance(value, str)
            and value.strip()
        ):
            fallback.append({"name": key, "url": value})

    return fallback


def _is_web_url(value):
    """True if ``value`` is a complete http(s) address with a host and no whitespace."""
    if not isinstance(value, str) or value != value.strip() or any(c.isspace() for c in value):
        return False
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _is_int(value):
    # bool is a subclass of int in Python, so `true` in YAML would otherwise pass.
    return isinstance(value, int) and not isinstance(value, bool)


def validate_config(cfg, products):
    if not products:
        raise ConfigError("No products configured in config.yml")

    seen_urls = {}
    for product in products:
        if not product.get("url"):
            raise ConfigError(f"Product entry missing 'url': {product}")
        url = product["url"]
        if not _is_web_url(url):
            raise ConfigError(
                f"Product {product.get('name')!r} has an invalid url {url!r}: use the full "
                "address from the browser, starting with https://"
            )
        host = hostname(url)
        unreliable = next(
            (reason for domain, reason in UNRELIABLE_STORE_DOMAINS.items()
             if host_matches(host, domain)),
            None,
        )
        if unreliable:
            logger.warning("Product %r: %s", product.get("name"), unreliable)
        elif not any(host_matches(host, domain) for domain in SUPPORTED_STORE_DOMAINS):
            logger.warning(
                "Product %r is on %s, which isn't a supported store (%s); its add-to-cart "
                "button probably won't be recognised, so it may never be reported in stock",
                product.get("name"),
                host,
                ", ".join(SUPPORTED_STORE_DOMAINS),
            )
        # Stock state is tracked per URL, so two entries with the same URL would
        # silently share it (one alert for both). Make the mistake visible instead.
        if url in seen_urls:
            raise ConfigError(
                f"Products {seen_urls[url]!r} and {product.get('name')!r} have the same url; "
                "each product needs a unique url"
            )
        seen_urls[url] = product.get("name")
        if is_target_url(url) and not tcin_from_url(url):
            raise ConfigError(
                f"Product {product.get('name')!r} has a Target url without the product "
                "number (the /-/A-12345678 part at the end); copy the full address from "
                "the product page"
            )

    store_id = cfg.get("target_store_id")
    if store_id is not None and not (
        (_is_int(store_id) and store_id > 0) or (isinstance(store_id, str) and store_id.isdigit())
    ):
        raise ConfigError("target_store_id must be a Target store number, such as 1972")
    if store_id is None and any(is_target_url(product["url"]) for product in products):
        raise ConfigError(
            "target_store_id is missing: Target products are checked through Target's stock "
            "API, which needs the store whose pickup stock to check. Find your store on "
            "target.com (Find Stores); the number at the end of its page address goes in "
            "config.yml, e.g. target_store_id: 1972"
        )

    max_attempts = cfg.get("checker_max_attempts")
    if max_attempts is not None and (not _is_int(max_attempts) or max_attempts <= 0):
        raise ConfigError("checker_max_attempts must be a positive integer")

    for key in ("checker_retry_delay_seconds", "checker_blocked_retry_delay_seconds"):
        delay = cfg.get(key)
        if delay is not None and (not _is_int(delay) or delay < 0):
            raise ConfigError(f"{key} must be a non-negative integer")

    jitter = cfg.get("interval_jitter_percent")
    if jitter is not None and (not _is_int(jitter) or not 0 <= jitter <= 50):
        raise ConfigError("interval_jitter_percent must be a whole number from 0 to 50")

    log_level = cfg.get("log_level")
    if log_level is not None and (
        not isinstance(log_level, str) or log_level.upper() not in LOG_LEVELS
    ):
        raise ConfigError("log_level must be one of: " + ", ".join(LOG_LEVELS))

    log_file = cfg.get("log_file")
    if log_file is not None and not isinstance(log_file, str):
        raise ConfigError('log_file must be a file path (or "" to log to the console only)')

    interval = cfg.get("interval_seconds")
    if interval is not None and (not _is_int(interval) or interval <= 0):
        raise ConfigError("interval_seconds must be a positive integer")

    if cfg.get("stock_notification_cooldown_minutes") is not None:
        cooldown = cfg["stock_notification_cooldown_minutes"]
        if not _is_int(cooldown) or cooldown < 0:
            raise ConfigError(
                "stock_notification_cooldown_minutes must be a non-negative integer"
            )

    if cfg.get("checker_attempt_timeout_seconds") is not None:
        attempt_timeout = cfg["checker_attempt_timeout_seconds"]
        if not _is_int(attempt_timeout) or attempt_timeout <= 0:
            raise ConfigError("checker_attempt_timeout_seconds must be a positive integer")

    if cfg.get("browser_concurrency") is not None:
        browser_concurrency = cfg["browser_concurrency"]
        if not _is_int(browser_concurrency) or browser_concurrency <= 0:
            raise ConfigError("browser_concurrency must be a positive integer")

    state_file = cfg.get("state_file")
    if state_file is not None and not isinstance(state_file, str):
        raise ConfigError(
            "state_file must be a file path (or \"\" to disable saving stock state)"
        )

    notify_desktop = cfg.get("notify_desktop")
    if notify_desktop is not None and not isinstance(notify_desktop, bool):
        # A quoted "false" is a non-empty string, which would turn popups *on*.
        raise ConfigError("notify_desktop must be true or false (without quotes)")

    for key in ("webhook_url", "user_agent"):
        # The value itself is never put in the message: webhook_url is a secret.
        if cfg.get(key) is not None and not isinstance(cfg[key], str):
            raise ConfigError(f"{key} must be text")

    if cfg.get("webhook_url") and not _is_web_url(cfg["webhook_url"]):
        # Again without the value: even a mistyped webhook URL may contain the token.
        raise ConfigError(
            "The webhook URL (WEBHOOK_URL in .env, or webhook_url) is not a valid web "
            "address: it must be the full URL starting with https://, with no spaces"
        )

    webhook_format = cfg.get("webhook_format")
    if webhook_format is not None and webhook_format not in WEBHOOK_FORMATS:
        raise ConfigError(
            "webhook_format must be one of: " + ", ".join(WEBHOOK_FORMATS)
        )

    email_cfg = cfg.get("email")
    if email_cfg is None:
        return

    if not isinstance(email_cfg, dict):
        raise ConfigError(
            "The 'email' config section must be a mapping"
        )

    enabled_keys = ("smtp_server", "username", "password", "from", "to")
    enabled = any(bool(email_cfg.get(k)) for k in enabled_keys)
    if not enabled:
        return

    missing = [field for field in ("smtp_server", "from", "to") if not email_cfg.get(field)]
    if missing:
        raise ConfigError(
            "Email config is incomplete. Add the following fields: " + ", ".join(missing)
        )

    # config.yml can give these as numbers (`password: 1234`), which smtplib rejects only
    # when the first alert is emailed. The value is never shown: it may be the password.
    for key in ("smtp_server", "username", "password", "from", "subject_prefix", "body", "ca_file"):
        value = email_cfg.get(key)
        if value is not None and not isinstance(value, str):
            raise ConfigError(
                f"Email setting {key!r} must be text; put quotes around it in config.yml"
            )
    to_value = email_cfg.get("to")
    if not isinstance(to_value, (str, list)):
        raise ConfigError("Email setting 'to' must be an address, or a list of addresses")

    # Checked now rather than when the first alert is emailed, which may be exactly when
    # the webhook has failed and email is the only way left to reach you.
    port = email_cfg.get("smtp_port")
    if port not in (None, "") and _parse_port(port) is None:
        raise ConfigError(
            f"SMTP_PORT must be a whole number from 1 to 65535 (got {port!r})"
        )
    for key, env_key in (("use_tls", "EMAIL_USE_TLS"), ("use_ssl", "EMAIL_USE_SSL")):
        value = email_cfg.get(key)
        if value is not None and not isinstance(value, bool):
            raise ConfigError(
                f"{env_key} must be true or false (also accepted: yes/no, on/off, 1/0); "
                f"got {value!r}"
            )

    ca_file = email_cfg.get("ca_file")
    if ca_file not in (None, ""):
        # Load it now, so a wrong path or a file that isn't a certificate is reported at
        # startup rather than when the first alert email is sent.
        try:
            ssl.create_default_context(cafile=str(ca_file))
        except (OSError, ssl.SSLError, TypeError) as exc:
            raise ConfigError(
                f"EMAIL_CA_FILE could not be loaded as a certificate file ({ca_file}): {exc}"
            ) from exc

    if not parse_recipients(email_cfg.get("to")):
        raise ConfigError("EMAIL_TO must contain at least one email address")

    if email_cfg.get("username") and email_cfg.get("password") and not email_is_encrypted(email_cfg):
        raise ConfigError(
            "EMAIL_USE_TLS is off and the port isn't 465, so the SMTP password would be "
            "sent unencrypted. Set EMAIL_USE_TLS=true (port 587) or use port 465 with "
            "EMAIL_USE_SSL=true"
        )


def _parse_port(value):
    """The port number in ``value`` (an int, or text from .env), or None if invalid."""
    if isinstance(value, bool):
        return None
    try:
        port = int(str(value).strip())
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None
