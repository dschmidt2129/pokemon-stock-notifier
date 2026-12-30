# Pokemon Stock Notifier

Python app that watches Target products and notifies you when an item comes into stock:
desktop notification, webhook, and/or email.

Products are checked through Target's own stock API (the one its product pages load their
stock from): one small request per product, with a clear answer for shipping, pickup at your
store and same-day delivery. Other stores aren't supported.

Developed and tested with Python 3.14.

## Setup

1. Create and activate a virtual environment. **Activate it in every new terminal** before
   running the commands below, so `python` means the project's Python and not another one
   installed on your machine:

   ```bash
   # Create it (once)
   python -m venv .venv

   # Activate it: Git Bash
   source .venv/Scripts/activate
   # Activate it: PowerShell
   .\.venv\Scripts\Activate.ps1
   # Activate it: macOS / Linux
   source .venv/bin/activate
   ```

   Your prompt shows `(.venv)` while it is active. If PowerShell refuses to run
   `Activate.ps1` ("running scripts is disabled"), run
   `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then activate again.

2. Install the Python dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

   On a headless machine (no desktop), also set `notify_desktop: false` in `config.yml`
   and use a [webhook](#webhook-notifications) or [email](#email-notifications).

3. Edit `config.yml` and list the products to watch, each with a `name` and `url`. Also
   set `target_store_id`, the store whose pickup stock is checked:
   on target.com use **Find Stores**, open your store's page, and take the number at the
   end of its address (for example `.../whitehall/1972` is `1972`):

   ```yaml
   products:
     - name: "Target Destined Rivals Booster Bundle"
       url: "https://www.target.com/p/.../-/A-94300067"
   target_store_id: 1972
   interval_seconds: 60
   ```

   Each `url` must keep the product number at its end (`/-/A-94300067`); that is what
   the stock API is asked about.

4. (Optional) Set up a [Discord webhook](#webhook-notifications) and/or [email](#email-notifications),
   then [send a test alert](#testing-your-alerts) to check them.

5. Run the notifier (with the venv active):

   ```bash
   python notifier.py
   ```

The config is validated at startup; a missing or unreadable `config.yml`, a missing product
`url`, a product that isn't on target.com, a malformed product entry, an invalid number, a quoted `true`/`false`, or an
incomplete or invalid email setting (such as a non-numeric `SMTP_PORT` or a misspelled
`EMAIL_USE_TLS`) stops the program with a one-line error explaining what to fix, instead of
failing later when an alert is sent. A setting left empty (`interval_seconds:`) uses its
default. A setting name `config.yml` doesn't recognise (most
likely a typo, such as `notify_dekstop`) is ignored with a startup warning that suggests
the closest valid name.

### Running

- Stop the notifier with **Ctrl+C**; it exits quietly.
- Only one copy can run per `state_file` (or, with `state_file: ""`, per project folder).
  A second copy exits straight away with an error (two copies would overwrite each other's
  state and send every alert twice). The lock is released when the process ends, even
  after a crash.
- A product the retailer blocks (`blocked` on every attempt) is paused for 5 minutes, then
  10, 20, 40, up to 60 minutes while the blocks continue, since asking again from a
  client already flagged as a bot tends to extend the block. It is checked every round
  again as soon as a check gets through. Other products are unaffected.
- Exit codes: `0` normal end, `1` a [test alert](#testing-your-alerts) failed, `2` a config
  problem or a second copy, `130` stopped with Ctrl+C.

## Configuration (`config.yml`)

| Option | Default | Description |
| --- | --- | --- |
| `products` | (required) | List of products, each a mapping with `name` and `url`. Each `url` must be unique and the full address copied from the browser (starting with `https://`); it must be on target.com and end in the product number (`/-/A-12345678`). |
| `target_store_id` | (required) | The Target store whose pickup stock is checked, e.g. `1972` (see [Setup](#setup) for finding it). Target's stock API needs a store for every request. |
| `interval_seconds` | `30` | Seconds to wait between rounds. A round checks every product, so the real time between checks of one product is this plus the round's duration. Very low values make blocking by the retailer more likely. |
| `interval_jitter_percent` | `15` | Vary each wait randomly by up to this percentage (0–50), so checks don't arrive at perfectly regular times, an easy automation signal. `0` turns it off. |
| `stock_notification_cooldown_minutes` | `5` | While a product stays in stock, re-send the alert after this many minutes. `0` means alert only once, when the product changes to in stock. |
| `checker_max_attempts` | `3` | Attempts per product per round before giving up (a timeout, error or bot-check block triggers another attempt). Each request has a 15-second limit. |
| `checker_retry_delay_seconds` | `3` | Pause between those attempts after an error. |
| `checker_blocked_retry_delay_seconds` | `15` | Pause before another attempt after a bot-check block (a challenge page, or a request Target's bot protection refused); retrying within seconds is usually blocked again. |
| `browser_concurrency` | `2` | How many products are checked at the same time (the name dates from an older, browser-based checker). More requests at once makes blocking more likely. |
| `notify_desktop` | `true` | Show a desktop notification. If that fails (e.g. no desktop session), the alert is printed to the console instead. |
| `webhook_url` | `""` | Leave empty and set `WEBHOOK_URL` in `.env` instead, to keep it private. See [Webhook notifications](#webhook-notifications). |
| `webhook_format` | `discord` | Payload format for `webhook_url`: `discord`, `slack`, or `json` (generic). Not case-sensitive. |
| `user_agent` | `""` | User-Agent for the stock API requests. Empty uses a desktop Chrome User-Agent for your OS, with a fixed Chrome version (`_CHROME_MAJOR` in `checker.py`). |
| `state_file` | `stock_state.json` | Where stock status and alert times are saved so a restart doesn't re-alert (see [Stock results](#stock-results)). `""` disables saving. The file is git-ignored. Only one running notifier can use a state file at a time (see [Running](#running)). |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. At `INFO` each check is one line; `DEBUG` adds detail such as retry waits. It applies to the notifier's own messages; other libraries stay at `INFO` so their internals don't bury that detail. |
| `log_file` | `notifier.log` | Also write the log to this file, rotated at about 1 MB with 3 old copies kept (`notifier.log.1` …). `""` logs to the console only. A file that can't be written (e.g. its folder doesn't exist) is reported at startup. Git-ignored; webhook URLs are masked in it too. On Windows the file can't be rotated while another program has it open (e.g. `Get-Content notifier.log -Wait`); rotation is then postponed, with a note in the file, and retried every minute. |

`config.yml`, `.env` and a relative `state_file` are always looked up in the project folder
(next to `notifier.py`), so the notifier can be started from any folder, a scheduled task
or a shortcut.

`check_delay_seconds` and `checker_attempt_timeout_seconds`, from older versions, no longer
have any effect; if one is still in your `config.yml`, a warning at startup says it can be
deleted.

## Stock results

Each check produces one of four results:

- `in_stock`: the stock API says the item can be ordered now by shipping, pickup at your
  store or same-day delivery (stock only on the store's shelf doesn't count, but is listed
  in the details). This triggers an alert.
- `out_of_stock`: none of those can be ordered (the details list each one's status).
  Products sold only through a drawing ("Enter the drawing") show as out of stock.
- `unknown`: the result could not be determined (the API had no stock data for the product,
  or every attempt errored).
- `blocked`: the retailer showed a bot-check / challenge page, or refused the request (HTTP
  403 access denied, 429 too many requests, or Target's 435 bot-protection block), on every
  attempt.

`unknown` and `blocked` do not change the remembered stock state, so they never cause an
alert or suppress the next one.

Stock state survives restarts: after every round that changes it, each product's last known
stock status and last alert time are saved to `state_file`. On restart, a product still in
stock is only alerted again once its cooldown has passed, while one that restocked while the
notifier was down is alerted straight away. Products added to `config.yml` start fresh;
removed ones are dropped from the file. If the file is unreadable, the notifier logs a
warning and starts fresh. Delete it to reset everything.

## Email notifications

Put your SMTP settings in a `.env` file next to `notifier.py` (it is git-ignored, which keeps
credentials out of `config.yml`):

```env
SMTP_SERVER=smtp.example.com
SMTP_PORT=587
EMAIL_USERNAME=user@example.com
EMAIL_PASSWORD=supersecret
EMAIL_FROM=notifier@example.com
EMAIL_TO=you@example.com,other@example.com
EMAIL_SUBJECT_PREFIX=[Stock Alert]
EMAIL_BODY=The {product_name} is back in stock! Check it out here: {url}
EMAIL_USE_TLS=true
EMAIL_USE_SSL=false
```

- `SMTP_PORT` defaults to `587` (STARTTLS when `EMAIL_USE_TLS` is true, the default). Port
  `465` always uses an SSL connection, whatever `EMAIL_USE_SSL` says.
- The mail server's certificate and host name are verified, so the connection fails rather
  than sending your password to an impostor. Public providers (Gmail, Outlook, etc.) work
  as-is. For a server with a **self-signed** or private-CA certificate, save that
  certificate (or its CA's) as a PEM file and set `EMAIL_CA_FILE=path/to/cert.pem` (a
  relative path is relative to the project folder). Only that file is then trusted, and
  the certificate must still match `SMTP_SERVER`'s host name. An **expired** certificate
  has to be renewed on the server; there is deliberately no switch to skip verification.
- The notifier won't send `EMAIL_PASSWORD` over an unencrypted connection: with a username
  and password set, `EMAIL_USE_TLS=false` on a port other than `465` is refused at startup.
- `EMAIL_TO` accepts a comma-separated list and must contain at least one address.
- `EMAIL_BODY` may use `{product_name}` and `{url}`. Other `{placeholders}` are left as
  written; a template that cannot be filled in is sent as-is. Without `EMAIL_BODY` the email
  contains the checker's result and the product URL.
- The same keys can be set as environment variables instead. If a key is in both, the
  environment variable wins, so you can override a `.env` value from the shell.
- `.env` and `config.yml` are read as UTF-8; the invisible byte-order mark some Windows
  editors add at the start of the file is handled. A file saved in another encoding is
  reported at startup with a message saying to re-save it as UTF-8.
- Keep `EMAIL_PASSWORD` in `.env`: a `password` under `email:` in `config.yml` (which git
  tracks) works but gets a startup warning.
- `.env` lines are `KEY=value`, optionally prefixed with `export`. Values may be wrapped in
  single or double quotes. A `#` starts a comment only at the start of a line or after a
  space on an unquoted value, so `PASSWORD=pa#ss` keeps the `#`; quote a value whose
  text includes ` #`.
- When a webhook is configured, email is the **fallback**: it is sent only if the webhook
  fails. Without a webhook, every alert is emailed.

## Webhook notifications

Discord is the default. Create a webhook in Discord (channel **Settings → Integrations →
Webhooks → New Webhook → Copy Webhook URL**) and put it in your git-ignored `.env` file:

```env
WEBHOOK_URL="https://discord.com/api/webhooks/..."
```

**Keep the webhook URL private.** Anyone who has it can post to your channel, so it goes in
`.env` (or a `WEBHOOK_URL` environment variable), not in `config.yml`, which is committed
to git. If you put it in `config.yml` anyway it still works, but a warning is logged at
startup, and a `.env` value takes precedence. The URL is checked at startup (it must be the
complete address starting with `https://`, with no spaces); the error never shows the URL. Failed webhook calls are logged with the URL
masked. If the URL is ever exposed, delete the webhook in Discord and create a new one.

Each alert is posted as a message with the product name, the checker's result and the
product link. Mentions in the text never ping anyone.

To use another service, set `webhook_format` in `config.yml` (or `WEBHOOK_FORMAT` in `.env`):

| `webhook_format` | Sends |
| --- | --- |
| `discord` (default) | `{"content": "**<name> In Stock**\n<details>\n<url>"}` |
| `slack` | `{"text": "*<name> In Stock*\n<details>\n<url>"}` for a Slack incoming webhook |
| `json` | `{"title", "message", "url", "product"}` for your own endpoint or an automation service |

If Discord rate-limits the webhook (HTTP 429, e.g. several restocks at once), the notifier
waits as long as Discord asks and retries, up to 3 times; a requested wait over 15 seconds
counts as a failure. Stopping the notifier (Ctrl+C) cuts such a wait short. If the webhook fails (network error, error response, or a rate limit
that doesn't clear), the alert is sent by [email](#email-notifications) instead, when email
is configured.
Otherwise the failure is logged as an error; the notifier keeps running either way.

An alert that reaches neither the webhook nor email isn't counted as sent: it is retried
(also after a restart) until it gets through, even with a cooldown of `0`. Retries back
off so a permanently broken channel (for example a deleted webhook) isn't hammered: the
first retry is 1 minute after the failure, then 2, 4, 8 and 16 minutes, then every 30
minutes. Each attempt logs an error and, if enabled, shows the desktop popup again; rounds
in between log that the alert is still pending and when the next attempt is. If the
product goes out of stock in the meantime, the pending retry is dropped; a later restock
is alerted straight away.

When several products restock in the same round, their alerts are sent at the same time,
so one slow delivery (a slow mail server, say) doesn't delay the others. Webhook posts are
the exception: they go out one at a time, because Discord rate-limits a burst of messages
to one webhook, and posts sent all at once would keep colliding until they gave up. The
desktop shows one popup per round: the usual one for a single product, or "3 products in
stock: A, B, C" when several restock together, instead of a popup per product trickling
in over a minute or more.

## Testing your alerts

Check your Discord webhook, email and desktop notifications without waiting for a restock:

```bash
python notifier.py --test-alert
```

This loads and validates the config as usual, sends one message through **each** configured
channel (both the webhook and email, not email only as a fallback), logs which ones worked
(including whether the desktop popup could be shown), and exits. The message is titled "TEST ALERT (not a restock)", says nothing has come into
stock and links no product; your `EMAIL_BODY` template isn't used for it. So anyone else on
`EMAIL_TO` or in the Discord channel can't mistake it for a real restock. The exit code is `0` if every configured channel (desktop,
webhook, email) succeeded and `1` otherwise. Nothing is checked or saved to the state file.

## Running the tests

With the venv active:

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
```

`requirements-dev.txt` adds `pytest`, `pytest-asyncio` (needed for the async tests)
and `pytest-cov` (`setup.cfg` turns on a coverage report for every run).

## Known limitations

- **Target's bot protection** (PerimeterX) refuses some stock API requests with HTTP 435,
  more of them the more often you check: in testing, a burst of a few dozen requests in a
  few minutes got every request blocked for a while. Blocked checks are retried after
  `checker_blocked_retry_delay_seconds`, and a product blocked every attempt is paused (see
  [Running](#running)). If many checks come back `blocked`, raise `interval_seconds`.
