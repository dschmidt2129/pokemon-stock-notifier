from unittest.mock import MagicMock, patch

import pytest
import requests

from backends import (
    allow_webhook_retry_waits,
    build_webhook_payload,
    install_log_redaction,
    notify_desktop,
    notify_email,
    notify_webhook,
    parse_recipients,
    redact_secrets,
    stop_webhook_retry_waits,
    uninstall_log_redaction,
)


def test_discord_payload_is_default_shape_and_blocks_mentions():
    payload = build_webhook_payload("discord", "ETB In Stock", "Found button", "https://t.co/x", "ETB")
    assert payload["content"] == "**ETB In Stock**\nFound button\nhttps://t.co/x"
    assert payload["allowed_mentions"] == {"parse": []}


def test_discord_payload_respects_2000_char_limit():
    payload = build_webhook_payload("discord", "T", "x" * 5000, "u", "p")
    assert len(payload["content"]) == 2000


def test_slack_and_json_payloads():
    assert "text" in build_webhook_payload("slack", "T", "d", "u", "p")
    assert build_webhook_payload("json", "T", "d", "u", "p") == {
        "title": "T", "message": "d -- u", "url": "u", "product": "p",
    }


@pytest.mark.parametrize("fmt, key", [("discord", "content"), ("slack", "text"), ("json", "message")])
def test_payload_without_url_has_no_empty_link(fmt, key):
    text = build_webhook_payload(fmt, "Title", "Details", "", "P")[key]
    assert not text.endswith(("\n", "-- "))
    assert "Details" in text


def test_unknown_webhook_format_raises():
    with pytest.raises(ValueError, match="Unknown webhook format"):
        build_webhook_payload("teams", "T", "d", "u", "p")


def test_notify_webhook_reports_success_and_failure():
    with patch("backends.requests.post") as post:
        assert notify_webhook("https://hook", {"content": "x"}) is True
        post.return_value.raise_for_status.side_effect = requests.HTTPError("400")
        assert notify_webhook("https://hook", {"content": "x"}) is False


def _response(status, retry_after_body=None, retry_after_header=None):
    resp = MagicMock(status_code=status)
    if retry_after_body is None:
        resp.json.side_effect = ValueError("no json")
    else:
        resp.json.return_value = {"retry_after": retry_after_body}
    resp.headers = {} if retry_after_header is None else {"Retry-After": retry_after_header}
    return resp


def test_notify_webhook_waits_and_retries_on_rate_limit():
    responses = [_response(429, retry_after_body=0.5), _response(204)]
    with patch("backends.requests.post", side_effect=responses) as post, \
         patch("backends._wait_before_retry", return_value=False) as sleep:
        assert notify_webhook("https://hook", {"content": "x"}) is True
    assert post.call_count == 2
    sleep.assert_called_once_with(0.5)


def test_notify_webhook_uses_retry_after_header_when_no_json():
    responses = [_response(429, retry_after_header="1.5"), _response(204)]
    with patch("backends.requests.post", side_effect=responses), \
         patch("backends._wait_before_retry", return_value=False) as sleep:
        assert notify_webhook("https://hook", {"content": "x"}) is True
    sleep.assert_called_once_with(1.5)


def test_notify_webhook_gives_up_after_max_rate_limit_retries():
    with patch("backends.requests.post", return_value=_response(429, retry_after_body=0.1)) as post, \
         patch("backends._wait_before_retry", return_value=False) as sleep:
        assert notify_webhook("https://hook", {"content": "x"}) is False
    assert post.call_count == 4  # first try + 3 retries
    assert sleep.call_count == 3


def test_notify_webhook_does_not_wait_for_long_rate_limits():
    with patch("backends.requests.post", return_value=_response(429, retry_after_body=60)) as post, \
         patch("backends._wait_before_retry", return_value=False) as sleep:
        assert notify_webhook("https://hook", {"content": "x"}) is False
    assert post.call_count == 1
    sleep.assert_not_called()


def test_rate_limit_wait_is_cut_short_at_shutdown():
    stop_webhook_retry_waits()
    try:
        with patch("backends.requests.post", return_value=_response(429, retry_after_body=10)) as post:
            # Returns at once (no 10s wait) and gives up instead of retrying.
            assert notify_webhook("https://hook", {"content": "x"}) is False
        assert post.call_count == 1
    finally:
        allow_webhook_retry_waits()


def test_rate_limit_wait_runs_normally_after_retries_are_allowed_again():
    stop_webhook_retry_waits()
    allow_webhook_retry_waits()
    responses = [_response(429, retry_after_body=0.01), _response(204)]
    with patch("backends.requests.post", side_effect=responses) as post:
        assert notify_webhook("https://hook", {"content": "x"}) is True
    assert post.call_count == 2


def test_failed_webhook_log_never_contains_the_url(caplog):
    url = "https://discord.com/api/webhooks/123/SECRET-TOKEN"
    errors = [
        requests.HTTPError(f"400 Client Error: Bad Request for url: {url}"),
        requests.ConnectionError(
            "HTTPSConnectionPool(host='discord.com', port=443): Max retries exceeded "
            "with url: /api/webhooks/123/SECRET-TOKEN"
        ),
    ]
    for error in errors:
        with patch("backends.requests.post", side_effect=error), caplog.at_level("ERROR"):
            assert notify_webhook(url, {"content": "x"}) is False
    assert "SECRET-TOKEN" not in caplog.text
    assert "<webhook" in caplog.text


@pytest.fixture
def redaction():
    """install_log_redaction, undone after the test."""
    yield install_log_redaction
    uninstall_log_redaction()


def _capturing_logger(name):
    """A logger writing to a StringIO."""
    import io
    import logging

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger(name)
    logger.handlers = [handler]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger, stream


def test_redaction_masks_urllib3_style_debug_line(redaction):
    redaction()
    # urllib3.connectionpool logs request lines like this at DEBUG level.
    logger, stream = _capturing_logger("test.urllib3.connectionpool")
    logger.debug('%s://%s:%s "%s %s %s" %s %s', "https", "discord.com", 443, "POST",
                 "/api/webhooks/123456/SECRET-TOKEN", "HTTP/1.1", 429, 52)
    output = stream.getvalue()
    assert "SECRET-TOKEN" not in output
    assert "/api/webhooks/<redacted>" in output
    assert "discord.com:443" in output  # the rest of the line is kept


def test_redaction_masks_configured_url_and_tracebacks(redaction):
    secret = "https://example.com/my-private-hook/abc123"
    redaction([secret])
    logger, stream = _capturing_logger("test.redaction.traceback")
    try:
        raise RuntimeError(f"failed posting to {secret}")
    except RuntimeError:
        logger.exception("Webhook call failed for %s", secret)
    output = stream.getvalue()
    assert "abc123" not in output
    assert "RuntimeError" in output  # traceback still present


def test_installed_redaction_works_without_any_handler_filter(monkeypatch, capsys):
    # With no logging configured at all, warnings go to logging.lastResort (stderr).
    # install_log_redaction must mask them even though no handler has a filter.
    import logging

    secret = "https://example.com/my-private-hook/abc123"
    logger = logging.getLogger("test.redaction.unconfigured")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", False)  # skip pytest's root handlers
    install_log_redaction([secret])
    try:
        try:
            raise RuntimeError(f"failed posting to {secret}")
        except RuntimeError:
            logger.exception("Webhook call failed for %s", secret)
    finally:
        uninstall_log_redaction()
    err = capsys.readouterr().err
    assert "abc123" not in err
    assert "my-private-hook" not in err
    assert "Webhook call failed for <webhook URL>" in err
    assert "RuntimeError" in err  # traceback still present


def test_install_log_redaction_is_idempotent_and_reversible():
    import logging

    original = logging.getLogRecordFactory()
    install_log_redaction(["https://example.com/one"])
    install_log_redaction(["https://example.com/two"])
    try:
        record = logging.getLogger("x").makeRecord(
            "x", logging.INFO, __file__, 1, "%s %s",
            ("https://example.com/one", "https://example.com/two"), None,
        )
        assert record.getMessage() == "<webhook URL> <webhook URL>"
    finally:
        uninstall_log_redaction()
    assert logging.getLogRecordFactory() is original


def test_redact_secrets_masks_slack_webhook():
    text = "POST https://hooks.slack.com/services/T000/B000/XXXXSECRET failed"
    assert "XXXXSECRET" not in redact_secrets(text)


def test_desktop_failure_logs_traceback_only_once(monkeypatch, caplog, capsys):
    import backends

    monkeypatch.setitem(backends._desktop_failure_state, "logged", False)
    broken = MagicMock()
    broken.notify.side_effect = RuntimeError("no desktop session")
    with patch.dict("sys.modules", {"plyer": MagicMock(notification=broken)}), caplog.at_level("WARNING"):
        for _ in range(3):
            notify_desktop("ETB In Stock", "details")

    with_traceback = [r for r in caplog.records if r.exc_info]
    assert len(with_traceback) == 1
    assert len(caplog.records) == 3  # still one log line per failure
    assert capsys.readouterr().out.count("NOTIFICATION: ETB In Stock") == 3  # console fallback each time


def test_notify_desktop_truncates_to_windows_limits():
    fake_notification = MagicMock()
    with patch.dict("sys.modules", {"plyer": MagicMock(notification=fake_notification)}):
        notify_desktop("T" * 100, "M" * 500)
    kwargs = fake_notification.notify.call_args.kwargs
    assert len(kwargs["title"]) == 63
    assert len(kwargs["message"]) == 255


def test_notify_email_skips_incomplete_config():
    cfg = {"smtp_server": "", "from": "", "to": ""}
    with patch("backends.smtplib.SMTP") as smtp_cls:
        notify_email(cfg, "Title", "Message")
        smtp_cls.assert_not_called()


def test_notify_email_uses_tls_and_sends_message():
    cfg = {
        "smtp_server": "smtp.example.com",
        "smtp_port": 587,
        "username": "user",
        "password": "pass",
        "from": "sender@example.com",
        "to": "recipient@example.com",
        "use_tls": True,
        "use_ssl": False,
    }

    mock_smtp = MagicMock()
    mock_context = MagicMock(__enter__=MagicMock(return_value=mock_smtp), __exit__=MagicMock(return_value=None))

    with patch("backends.smtplib.SMTP", return_value=mock_context) as smtp_cls, patch("backends.smtplib.SMTP_SSL") as ssl_cls:
        notify_email(cfg, "Stock Alert", "Item is in stock")

    smtp_cls.assert_called_once_with("smtp.example.com", 587, timeout=10)
    ssl_cls.assert_not_called()
    mock_smtp.starttls.assert_called_once()
    _assert_verifying_context(mock_smtp.starttls.call_args.kwargs["context"])
    mock_smtp.login.assert_called_once_with("user", "pass")
    mock_smtp.send_message.assert_called_once()


def test_notify_email_treats_empty_settings_as_defaults():
    # `smtp_port:`, `use_tls:` and `subject_prefix:` with no value in config.yml read as
    # None; that must mean the defaults (port 587, STARTTLS on, no prefix).
    cfg = {
        "smtp_server": "smtp.example.com", "smtp_port": None, "from": "a@example.com",
        "to": "b@example.com", "use_tls": None, "use_ssl": None, "subject_prefix": None,
    }
    mock_smtp = MagicMock()
    mock_context = MagicMock(__enter__=MagicMock(return_value=mock_smtp), __exit__=MagicMock(return_value=None))
    with patch("backends.smtplib.SMTP", return_value=mock_context) as smtp_cls:
        assert notify_email(cfg, "Stock Alert", "Item is in stock") is True
    smtp_cls.assert_called_once_with("smtp.example.com", 587, timeout=10)
    mock_smtp.starttls.assert_called_once()
    sent = mock_smtp.send_message.call_args.args[0]
    assert sent["Subject"] == "Stock Alert"


def test_empty_use_tls_counts_as_encrypted():
    from backends import email_is_encrypted

    assert email_is_encrypted({"use_tls": None, "smtp_port": None}) is True
    assert email_is_encrypted({"use_tls": False, "smtp_port": ""}) is False


def _assert_verifying_context(context):
    import ssl

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_notify_email_trusts_configured_ca_file():
    import ssl

    import certifi

    cfg = {
        "smtp_server": "smtp.example.com", "smtp_port": 587, "from": "a@example.com",
        "to": "b@example.com", "ca_file": certifi.where(),
    }
    mock_smtp = MagicMock()
    mock_context = MagicMock(__enter__=MagicMock(return_value=mock_smtp), __exit__=MagicMock(return_value=None))
    with patch("backends.smtplib.SMTP", return_value=mock_context), \
         patch("backends.ssl.create_default_context", wraps=ssl.create_default_context) as make_ctx:
        assert notify_email(cfg, "T", "M") is True
    make_ctx.assert_called_once_with(cafile=certifi.where())
    _assert_verifying_context(mock_smtp.starttls.call_args.kwargs["context"])


def test_notify_email_refuses_password_over_plaintext():
    cfg = {
        "smtp_server": "smtp.example.com", "smtp_port": 25, "username": "user",
        "password": "pass", "from": "a@example.com", "to": "b@example.com",
        "use_tls": False, "use_ssl": False,
    }
    with patch("backends.smtplib.SMTP") as smtp_cls:
        assert notify_email(cfg, "T", "M") is False
    smtp_cls.assert_not_called()


def test_notify_email_skips_recipient_list_with_no_addresses():
    cfg = {"smtp_server": "smtp.example.com", "from": "a@example.com", "to": " , ,"}
    with patch("backends.smtplib.SMTP") as smtp_cls:
        assert notify_email(cfg, "T", "M") is False
    smtp_cls.assert_not_called()


def test_parse_recipients():
    assert parse_recipients("a@x.com, b@x.com,,") == ["a@x.com", "b@x.com"]
    assert parse_recipients(["a@x.com", " "]) == ["a@x.com"]
    assert parse_recipients(None) == []


def test_notify_email_uses_ssl_when_requested():
    cfg = {
        "smtp_server": "smtp.example.com",
        "smtp_port": 465,
        "from": "sender@example.com",
        "to": "recipient@example.com",
        "use_tls": False,
        "use_ssl": True,
    }

    mock_smtp = MagicMock()
    mock_context = MagicMock(__enter__=MagicMock(return_value=mock_smtp), __exit__=MagicMock(return_value=None))

    with patch("backends.smtplib.SMTP_SSL", return_value=mock_context) as ssl_cls:
        notify_email(cfg, "Stock Alert", "Item is in stock")

    ssl_cls.assert_called_once()
    assert ssl_cls.call_args.args == ("smtp.example.com", 465)
    _assert_verifying_context(ssl_cls.call_args.kwargs["context"])
    mock_smtp.send_message.assert_called_once()


def test_notify_email_port_465_with_default_tls_skips_starttls():
    # Defaults (use_tls=True, use_ssl unset) on port 465 must not STARTTLS an SSL socket.
    cfg = {
        "smtp_server": "smtp.example.com",
        "smtp_port": "465",
        "from": "sender@example.com",
        "to": "recipient@example.com",
    }

    mock_smtp = MagicMock()
    mock_context = MagicMock(__enter__=MagicMock(return_value=mock_smtp), __exit__=MagicMock(return_value=None))

    with patch("backends.smtplib.SMTP_SSL", return_value=mock_context) as ssl_cls, patch("backends.smtplib.SMTP") as smtp_cls:
        notify_email(cfg, "Stock Alert", "Item is in stock")

    assert ssl_cls.call_args.args == ("smtp.example.com", 465)
    smtp_cls.assert_not_called()
    mock_smtp.starttls.assert_not_called()
    mock_smtp.send_message.assert_called_once()
