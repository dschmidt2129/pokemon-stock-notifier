import logging
import re
import smtplib
import ssl
import threading
from email.message import EmailMessage
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)


# Windows notification buffers (plyer's NOTIFYICONDATAW) hold 64 title and 256 message
# characters including the terminating NUL; longer strings raise instead of truncating.
_DESKTOP_TITLE_MAX = 63
_DESKTOP_MESSAGE_MAX = 255

WEBHOOK_FORMATS = ("discord", "slack", "json")
_DISCORD_CONTENT_MAX = 2000


def _truncate(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Desktop notifications run on worker threads, so guard the "already logged" flag.
_desktop_failure_lock = threading.Lock()
_desktop_failure_state = {"logged": False}


def notify_desktop(title, message):
    """Show a desktop notification. Returns True if it was shown, False if it failed
    and the alert was printed to the console instead."""
    try:
        from plyer import notification

        notification.notify(
            title=_truncate(title, _DESKTOP_TITLE_MAX),
            message=_truncate(message, _DESKTOP_MESSAGE_MAX),
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001 - any plyer/OS failure falls back to console
        # Log the full traceback only the first time; after that, one line per failure,
        # so a machine without desktop notifications doesn't fill the log.
        with _desktop_failure_lock:
            first_failure = not _desktop_failure_state["logged"]
            _desktop_failure_state["logged"] = True
        if first_failure:
            logger.exception(
                "Desktop notification failed, falling back to console (further "
                "failures are logged without the traceback)"
            )
        else:
            logger.warning("Desktop notification failed (%s: %s)", type(exc).__name__, exc)
        # Intentional console output: this *is* the notification when the desktop one fails.
        print(f"NOTIFICATION: {title} - {message}")
        return False
    return True


def build_webhook_payload(fmt, title, details, url, product):
    """Build the JSON body for a webhook in the given format. An empty ``url`` is left out."""

    def lines(*parts):
        return "\n".join(part for part in parts if part)

    if fmt == "discord":
        return {
            "content": _truncate(lines(f"**{title}**", details, url), _DISCORD_CONTENT_MAX),
            # Never let product text trigger @everyone / @here / role pings.
            "allowed_mentions": {"parse": []},
        }
    if fmt == "slack":
        return {"text": lines(f"*{title}*", details, url)}
    if fmt == "json":
        message = f"{details} -- {url}" if url else details
        return {"title": title, "message": message, "url": url, "product": product}
    raise ValueError(f"Unknown webhook format {fmt!r}; expected one of {WEBHOOK_FORMATS}")


# Rate-limit handling: Discord allows only a few messages per webhook every couple of
# seconds, so a burst of restocks hits HTTP 429. Wait as told and retry, within limits.
_WEBHOOK_MAX_RATE_LIMIT_RETRIES = 3
_WEBHOOK_MAX_RETRY_WAIT_SECONDS = 15.0
_WEBHOOK_DEFAULT_RETRY_WAIT_SECONDS = 2.0

# Set while the notifier shuts down: a webhook send waiting out a rate limit gives up
# at once instead of holding up exit (Python waits for worker threads before exiting).
_stop_retry_waits = threading.Event()


def stop_webhook_retry_waits():
    """Make any webhook send that is waiting to retry give up now (call at shutdown)."""
    _stop_retry_waits.set()


def allow_webhook_retry_waits():
    """Undo stop_webhook_retry_waits (call when a run starts)."""
    _stop_retry_waits.clear()


def _wait_before_retry(seconds):
    """Wait ``seconds`` before a rate-limit retry. True if the wait was cut short by
    stop_webhook_retry_waits (the send should give up)."""
    return _stop_retry_waits.wait(seconds)


def _retry_after_seconds(resp):
    """Seconds to wait before retrying a 429, from Discord's JSON body or the Retry-After header."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            return max(0.0, float(body["retry_after"]))
    except (ValueError, TypeError):
        pass
    try:
        return max(0.0, float(resp.headers.get("Retry-After")))
    except (TypeError, ValueError):
        return _WEBHOOK_DEFAULT_RETRY_WAIT_SECONDS


def notify_webhook(url, payload):
    """POST ``payload`` as JSON to ``url``. Return True on success, False on any failure.

    HTTP 429 (rate limited) is retried after the wait the server asks for, up to
    _WEBHOOK_MAX_RATE_LIMIT_RETRIES times. A wait longer than
    _WEBHOOK_MAX_RETRY_WAIT_SECONDS is not worth blocking alerts for, so it counts as a
    failure (and the caller falls back to email).
    """
    try:
        for attempt in range(_WEBHOOK_MAX_RATE_LIMIT_RETRIES + 1):
            resp = requests.post(url, json=payload, timeout=10)
            if resp.status_code != 429:
                resp.raise_for_status()
                return True

            wait = _retry_after_seconds(resp)
            if attempt == _WEBHOOK_MAX_RATE_LIMIT_RETRIES or wait > _WEBHOOK_MAX_RETRY_WAIT_SECONDS:
                logger.warning(
                    "Webhook still rate limited after %d attempt(s) (server asked to wait %.1fs); giving up",
                    attempt + 1,
                    wait,
                )
                return False
            logger.info(
                "Webhook rate limited; retrying in %.1fs (attempt %d/%d)",
                wait,
                attempt + 1,
                _WEBHOOK_MAX_RATE_LIMIT_RETRIES,
            )
            if _wait_before_retry(wait):
                logger.warning("Webhook retry abandoned because the notifier is stopping")
                return False
    except Exception as exc:  # noqa: BLE001 - any failure falls back to email
        # Deliberately no traceback: requests puts the full URL (including the
        # webhook's secret token) into its error messages, so log only a redacted one.
        logger.error(
            "Webhook notification failed: %s: %s",
            type(exc).__name__,
            _redact_webhook_url(str(exc), url),
        )
        return False
    return False


def _redact_webhook_url(text, url):
    """Remove the webhook URL, and its path (which carries the token), from ``text``."""
    return redact_secrets(text, [url])


# Well-known webhook URL shapes whose path carries the secret token. These are redacted
# even when the exact configured URL isn't known (e.g. in third-party library logs).
_WEBHOOK_TOKEN_PATTERNS = (
    # Discord: /api/webhooks/<id>/<token>
    (re.compile(r"(/api/webhooks/)[^\s\"'/?]+/[^\s\"'?]+"), r"\1<redacted>"),
    # Slack: hooks.slack.com/services/<T…>/<B…>/<token>
    (re.compile(r"(hooks\.slack\.com/services/)[^\s\"'?]+"), r"\1<redacted>"),
)


def redact_secrets(text, secrets=()):
    """Mask each secret URL (and its path) plus any known webhook token pattern in ``text``."""
    for secret in secrets:
        if not secret:
            continue
        text = text.replace(secret, "<webhook URL>")
        path = urlparse(secret).path
        if path and path != "/":
            text = text.replace(path, "<webhook path>")
    for pattern, replacement in _WEBHOOK_TOKEN_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


_traceback_formatter = logging.Formatter()


def _redact_record(record, secrets):
    """Mask secrets in a LogRecord's message and traceback, in place."""
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a bad log call must not break logging
        return
    redacted = redact_secrets(message, secrets)
    if redacted != message:
        record.msg = redacted
        record.args = None
    if record.exc_info and not record.exc_text:
        # Pre-render the traceback so its exception text is redacted too; formatters
        # use exc_text as-is when it is already set.
        record.exc_text = redact_secrets(
            _traceback_formatter.formatException(record.exc_info), secrets
        )


class SecretRedactingFilter(logging.Filter):
    """Logging filter that masks webhook URLs in messages and tracebacks.

    For attaching to a specific handler. The notifier itself uses
    install_log_redaction, which covers every handler, including ones added later.
    """

    def __init__(self, secrets=()):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record):
        _redact_record(record, self.secrets)
        return True


# Secrets masked by the installed record factory, and the factory it wraps.
_redacted_secrets = []
_wrapped_record_factory = None


def _redacting_record_factory(*args, **kwargs):
    record = _wrapped_record_factory(*args, **kwargs)
    _redact_record(record, _redacted_secrets)
    return record


def install_log_redaction(secrets=()):
    """Mask ``secrets`` (and known webhook token patterns) in every log record.

    Redaction happens when the record is created, so it applies no matter how logging
    is set up: handlers added later, Python's last-resort stderr output when no logging
    is configured, and third-party loggers such as urllib3 (which logs request paths at
    DEBUG level). Calling it again adds more secrets; the factory is installed once.
    """
    global _wrapped_record_factory
    for secret in secrets:
        if secret and secret not in _redacted_secrets:
            _redacted_secrets.append(secret)
    if _wrapped_record_factory is None:
        _wrapped_record_factory = logging.getLogRecordFactory()
        logging.setLogRecordFactory(_redacting_record_factory)


def uninstall_log_redaction():
    """Undo install_log_redaction (restore the previous factory and forget the secrets)."""
    global _wrapped_record_factory
    if _wrapped_record_factory is not None:
        logging.setLogRecordFactory(_wrapped_record_factory)
        _wrapped_record_factory = None
    _redacted_secrets.clear()


def parse_recipients(to_addrs):
    """EMAIL_TO as a list of addresses: a comma-separated string or a list, blanks dropped."""
    if not to_addrs:
        return []
    if isinstance(to_addrs, str):
        to_addrs = to_addrs.split(",")
    return [str(addr).strip() for addr in to_addrs if str(addr).strip()]


def _email_setting(email_cfg, key, default):
    """An email setting, with ``default`` also for an empty one (``smtp_port:`` with no
    value in config.yml reads as None, and must mean "not set", not "off" or "None")."""
    value = email_cfg.get(key)
    return default if value is None or value == "" else value


def _smtp_port(email_cfg):
    return int(_email_setting(email_cfg, "smtp_port", 587))


def email_is_encrypted(email_cfg):
    """True if the SMTP connection will be encrypted (SSL, port 465, or STARTTLS)."""
    try:
        port = _smtp_port(email_cfg)
    except (TypeError, ValueError):
        port = 587
    return (
        bool(_email_setting(email_cfg, "use_ssl", False))
        or port == 465
        or bool(_email_setting(email_cfg, "use_tls", True))
    )


def notify_email(email_cfg, title, message, body=""):
    """Send the alert email. Return True if it was sent, False otherwise."""
    try:
        smtp_server = email_cfg.get("smtp_server")
        smtp_port = _smtp_port(email_cfg)
        username = email_cfg.get("username")
        password = email_cfg.get("password")
        from_addr = email_cfg.get("from")
        to_addrs = parse_recipients(email_cfg.get("to"))
        subject_prefix = _email_setting(email_cfg, "subject_prefix", "")
        use_tls = _email_setting(email_cfg, "use_tls", True)
        use_ssl = _email_setting(email_cfg, "use_ssl", False)

        if not smtp_server or not from_addr or not to_addrs:
            logger.warning("Email notification skipped because email config is incomplete")
            return False

        if username and password and not email_is_encrypted(email_cfg):
            # validate_config refuses this at startup; this guards direct callers too.
            logger.error(
                "Email notification skipped: refusing to send the SMTP password over an "
                "unencrypted connection (enable EMAIL_USE_TLS or use port 465)"
            )
            return False

        email_message = EmailMessage()
        email_message["Subject"] = f"{subject_prefix} {title}".strip()
        email_message["From"] = from_addr
        email_message["To"] = ", ".join(to_addrs)
        # Use the provided body template if available, otherwise fall back to message
        email_message.set_content(body or message)

        # Port 465 is implicit TLS. Decide once, so STARTTLS is never attempted on a
        # connection that is already encrypted.
        use_ssl = bool(use_ssl) or smtp_port == 465
        # Without an explicit context, smtplib encrypts but does NOT check the server's
        # certificate or host name, so anyone able to intercept the connection could
        # pose as the mail server and read the password. Verify both. EMAIL_CA_FILE
        # (ca_file) trusts a self-signed or private-CA certificate instead of the
        # system's list; the host name is still checked.
        tls_context = ssl.create_default_context(cafile=email_cfg.get("ca_file") or None)
        if use_ssl:
            smtp = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=10, context=tls_context)
        else:
            smtp = smtplib.SMTP(smtp_server, smtp_port, timeout=10)

        with smtp as server:
            if not use_ssl and use_tls:
                server.starttls(context=tls_context)
            if username and password:
                server.login(username, password)
            server.send_message(email_message)

        logger.info("Email notification sent to %s", to_addrs)
    except Exception:
        logger.exception("Email notification failed")
        return False
    return True
