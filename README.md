# Pokemon Stock Notifier

Python app that watches products and notifies you when an item comes into stock: desktop
notification, webhook, and/or email.

Target is the supported store. Target products are checked through Target's own stock API
(the one its product pages load their stock from): one small request per product, with a
clear answer for shipping, pickup at your store and same-day delivery. Other stores are
checked by loading the product page in a headless Chromium browser (via Playwright) and
testing its add-to-cart button. Walmart handling exists in the code but is **not currently
working reliably** (see [Known limitations](#known-limitations)).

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

2. Install the Python dependencies. If you watch products on stores other than Target
   (e.g. Walmart), install the browser checker too:

   ```bash
   python -m pip install -r requirements-browser.txt
   ```

   If you only watch Target products, the lighter set is enough. Use this on machines
   Playwright doesn't support, such as a Raspberry Pi Zero W (32-bit ARM), and skip step 3:

   ```bash
   python -m pip install -r requirements.txt
   ```

   On a headless machine (no desktop), also set `notify_desktop: false` in `config.yml`
   and use a [webhook](#webhook-notifications) or [email](#email-notifications).

3. Download the Chromium browser that Playwright drives. It is only used for products on
   stores other than Target, but the notifier won't start such a product without it. This
   is a separate step from `pip install`; without it every browser check fails with
   "Executable doesn't exist" and no alert is ever sent:

   ```bash
   python -m playwright install chromium
   ```

   Each Playwright version needs its own Chromium build, so run this with the venv
   active. If it runs under a different Python, it installs a build this project's
   Playwright won't use. Run it again after upgrading `playwright`.

4. Edit `config.yml` and list the products to watch, each with a `name` and `url`. For
   Target products, also set `target_store_id`, the store whose pickup stock is checked:
   on target.com use **Find Stores**, open your store's page, and take the number at the
   end of its address (for example `.../whitehall/1972` is `1972`):

   ```yaml
   products:
     - name: "Target Destined Rivals Booster Bundle"
       url: "https://www.target.com/p/.../-/A-94300067"
   target_store_id: 1972
   interval_seconds: 60
   ```

   A Target `url` must keep the product number at its end (`/-/A-94300067`); that is what
   the stock API is asked about.

5. (Optional) Set up a [Discord webhook](#webhook-notifications) and/or [email](#email-notifications),
   then [send a test alert](#testing-your-alerts) to check them.

6. Run the notifier (with the venv active):

   ```bash
   python notifier.py
   ```

The config is validated at startup; a missing or unreadable `config.yml`, a missing product
`url`, a malformed product entry, an invalid number, a quoted `true`/`false`, or an
incomplete or invalid email setting (such as a non-numeric `SMTP_PORT` or a misspelled
`EMAIL_USE_TLS`) stops the program with a one-line error explaining what to fix, instead of
failing later when an alert is sent. A setting name `config.yml` doesn't recognise (most
likely a typo, such as `notify_dekstop`) is ignored with a startup warning that suggests
the closest valid name.

### Running

- Stop the notifier with **Ctrl+C**; it closes the browser and exits quietly.
- Only one copy can run per `state_file` (or, with `state_file: ""`, per project folder).
  A second copy exits straight away with an error (two copies would overwrite each other's
  state and send every alert twice). The lock is released when the process ends, even
  after a crash.
- Chromium is started once at startup, when any product is on a store other than Target.
  If it can't start (most often because it isn't
  installed for the current Playwright version), the notifier exits straight away and
  says to run `python -m playwright install chromium`, instead of reporting every product
  as `unknown`. If Playwright itself isn't installed (only `requirements.txt` was), it
  says to install `requirements-browser.txt`.
- The shared Chromium browser is replaced with a fresh one every 4 hours, so a notifier
  left running for days doesn't slowly grow in memory. Checks in progress finish on the
  old browser first.
- A product the retailer blocks (`blocked` on every attempt) is paused for 5 minutes, then
  10, 20, 40, up to 60 minutes while the blocks continue, since reloading the page from a
  client already flagged as a bot tends to extend the block. It is checked every round
  again as soon as a check gets through. Other products are unaffected.
- Exit codes: `0` normal end, `1` a [test alert](#testing-your-alerts) failed, `2` a config
  problem, a second copy, or Chromium can't start, `130` stopped with Ctrl+C.

## Configuration (`config.yml`)

| Option | Default | Description |
| --- | --- | --- |
| `products` | (required) | List of products, each a mapping with `name` and `url`. Each `url` must be unique and the full address copied from the browser (starting with `https://`); a Target `url` must end in the product number (`/-/A-12345678`). A product on a store other than Target or Walmart gets a startup warning, since its add-to-cart button won't be recognised. |
| `target_store_id` | (required with Target products) | The Target store whose pickup stock is checked, e.g. `1972` (see [Setup](#setup) for finding it). Target's stock API needs a store for every request. |
| `interval_seconds` | `30` | Seconds to wait between rounds. A round checks every product, so the real time between checks of one product is this plus the round's duration. Very low values make blocking by the retailer more likely. |
| `interval_jitter_percent` | `15` | Vary each wait randomly by up to this percentage (0–50), so checks don't arrive at perfectly regular times, an easy automation signal. `0` turns it off. |
| `stock_notification_cooldown_minutes` | `5` | While a product stays in stock, re-send the alert after this many minutes. `0` means alert only once, when the product changes to in stock. |
| `checker_attempt_timeout_seconds` | `75` | Hard limit for one browser check of one product (stores other than Target). The check's own waits (page load, button, click test) add up to about 46 seconds at most; with a lower value they are shortened to fit, so a slow page may come back `unknown` more often. A Target stock API request has its own 15-second limit. |
| `checker_max_attempts` | `3` | Attempts per product per round before giving up (a crash, timeout, error or bot-check block triggers another attempt). Applies to Target stock API requests too. |
| `checker_retry_delay_seconds` | `3` | Pause between those attempts after an error. |
| `checker_blocked_retry_delay_seconds` | `15` | Pause before another attempt after a bot-check block (a challenge page, or a request Target's bot protection refused); retrying within seconds is usually blocked again. |
| `browser_concurrency` | `2` | How many products are checked at the same time, Target stock API requests included. Each browser check opens its own browser context and renderer processes, so raise it only after measuring memory use; for Target, more requests at once makes blocking more likely. |
| `notify_desktop` | `true` | Show a desktop notification. If that fails (e.g. no desktop session), the alert is printed to the console instead. |
| `webhook_url` | `""` | Leave empty and set `WEBHOOK_URL` in `.env` instead, to keep it private. See [Webhook notifications](#webhook-notifications). |
| `webhook_format` | `discord` | Payload format for `webhook_url`: `discord`, `slack`, or `json` (generic). Not case-sensitive. |
| `user_agent` | `""` | User-Agent for the browser and for Target stock API requests. Empty uses a desktop Chrome User-Agent claiming the Chromium version this Playwright installs (the running browser's, for browser checks), so it matches what the browser reports elsewhere and stays current as Playwright is upgraded. A custom value should claim the same Chrome version, or it is an easy bot signal. |
| `state_file` | `stock_state.json` | Where stock status and alert times are saved so a restart doesn't re-alert (see [Stock results](#stock-results)). `""` disables saving. The file is git-ignored. Only one running notifier can use a state file at a time (see [Running](#running)). |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. At `INFO` each check is one line; `DEBUG` adds the checker's step-by-step detail (buttons found, click test, timings) for diagnosing detection problems. It applies to the notifier's own messages; other libraries stay at `INFO` so their internals don't bury that detail. |
| `log_file` | `notifier.log` | Also write the log to this file, rotated at about 1 MB with 3 old copies kept (`notifier.log.1` …). `""` logs to the console only. A file that can't be written (e.g. its folder doesn't exist) is reported at startup. Git-ignored; webhook URLs are masked in it too. On Windows the file can't be rotated while another program has it open (e.g. `Get-Content notifier.log -Wait`); rotation is then postponed, with a note in the file, and retried every minute. |

`config.yml`, `.env` and a relative `state_file` are always looked up in the project folder
(next to `notifier.py`), so the notifier can be started from any folder, a scheduled task
or a shortcut.

`check_delay_seconds`, from older versions, never had any effect and has been removed; if
it's still in your `config.yml`, a warning at startup says it can be deleted.

Old-style configs without a `products` list still work: every top-level key ending in `_url`
(for example `walmart_pokemon151_bb_url`), except `webhook_url`, is treated as a product
named after the key.

## Stock results

Each check produces one of four results:

- `in_stock`: for Target, the stock API says the item can be ordered now by shipping,
  pickup at your store or same-day delivery (stock only on the store's shelf doesn't count,
  but is listed in the details). For other stores, an add-to-cart button was found and is
  usable. This triggers an alert.
- `out_of_stock`: for Target, none of those can be ordered (the details list each one's
  status). For other stores, the button is disabled, hidden or labelled as out of stock, or
  the page has no add-to-cart button and says "out of stock" / "sold out". Target products
  sold only through a drawing ("Enter the drawing") show as out of stock.
- `unknown`: the result could not be determined (no button and no clear message, the click
  test failed for an unrelated reason, or every attempt errored).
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

`requirements-dev.txt` adds `pytest`, `pytest-asyncio` (needed for the async checker tests)
and `pytest-cov` (`setup.cfg` turns on a coverage report for every run).

## Known limitations

- **Target's bot protection** (PerimeterX) refuses some stock API requests with HTTP 435,
  more of them the more often you check: in testing, a burst of a few dozen requests in a
  few minutes got every request blocked for a while. Blocked checks are retried after
  `checker_blocked_retry_delay_seconds`, and a product blocked every attempt is paused (see
  [Running](#running)). If many checks come back `blocked`, raise `interval_seconds`.
  Loading Target pages in the browser doesn't avoid this: the page's stock section comes
  from the same API and stays empty when it is blocked.
- **Walmart** URLs are not currently detected reliably because of how Walmart loads its
  pages; their entries in `config.yml` are commented out until that is fixed. A Walmart
  product that is enabled gets a warning at startup.
- For stores other than Target, detection relies on heuristics: known add-to-cart button
  selectors (Walmart's own, then generic "add to cart" matches) and out-of-stock phrases in
  `checker.py`. Retailers change their pages, so these may need updating; the checker logs
  the buttons' identifiers it finds when no known selector matches (as a warning the first
  time for each product, then at DEBUG level until the button is found again, so a product
  page that never shows the button doesn't warn every round).
- To decide whether an add-to-cart button is usable, the browser check runs a **trial click**:
  every check a real click makes (visible, enabled, not covered by an overlay) without
  actually clicking, so nothing is ever added to a cart.
- The browser check reduces obvious automation signals (it uses `playwright-stealth`, hides the
  `navigator.webdriver` flag, sends a User-Agent matching the real browser version and your
  OS, and varies the time between rounds) but does not solve CAPTCHAs or other challenges.
  When a challenge page such as "Robot or human?" is detected, the result is `blocked`. A
  "protected by reCAPTCHA" notice on a normal page doesn't count.
