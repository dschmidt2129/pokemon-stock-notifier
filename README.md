# Pokemon Stock Notifier

Python app that polls product pages with a headless Chromium browser (via Playwright) and
notifies you when an item comes into stock: desktop notification, webhook, and/or email.

Target product pages are the supported provider. Walmart handling exists in the code but is
**not currently working reliably** (see [Known limitations](#known-limitations)).

Developed and tested with Python 3.14.

## Setup

1. Install the Python dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

2. Download the Chromium browser that Playwright drives. This is a separate step from
   `pip install`; without it every check fails with "Executable doesn't exist" and no
   alert is ever sent:

   ```bash
   python -m playwright install chromium
   ```

3. Edit `config.yml` and list the products to watch, each with a `name` and `url`:

   ```yaml
   products:
     - name: "Target Destined Rivals Booster Bundle"
       url: "https://www.target.com/p/.../-/A-94300067"
   interval_seconds: 60
   ```

4. (Optional) Set up [email](#email-notifications) and/or a [webhook](#webhook-notifications).

5. Run the notifier:

   ```bash
   python notifier.py
   ```

The config is validated at startup; a missing product `url`, a malformed product entry, an
invalid number or an incomplete email section stops the program with an error explaining
what to fix.

## Configuration (`config.yml`)

| Option | Default | Description |
| --- | --- | --- |
| `products` | (required) | List of products, each a mapping with `name` and `url`. |
| `interval_seconds` | `30` | Seconds to wait between rounds. A round checks every product, so the real time between checks of one product is this plus the round's duration. Very low values make blocking by the retailer more likely. |
| `stock_notification_cooldown_minutes` | `5` | While a product stays in stock, re-send the alert after this many minutes. `0` means alert only once, when the product changes to in stock. |
| `checker_attempt_timeout_seconds` | `45` | Hard limit for one browser check of one product. Each product gets up to 3 attempts per round. |
| `browser_concurrency` | `2` | How many products are checked at the same time. Each one opens its own browser context and renderer processes, so raise it only after measuring memory use. |
| `notify_desktop` | `true` | Show a desktop notification. If that fails (e.g. no desktop session), the alert is printed to the console instead. |
| `webhook_url` | `""` | URL to POST a JSON alert to. Empty disables it. See [Webhook notifications](#webhook-notifications). |
| `user_agent` | `""` | User-Agent for the browser and for the fallback HTTP request. Empty uses a built-in desktop Chrome User-Agent. |
| `check_delay_seconds` | `5` | Accepted for compatibility but currently has **no effect**. |

Old-style configs without a `products` list still work: every top-level key ending in `_url`
(for example `walmart_pokemon151_bb_url`), except `webhook_url`, is treated as a product
named after the key.

## Stock results

Each check produces one of four results:

- `in_stock`: an add-to-cart button was found and is usable. This triggers an alert.
- `out_of_stock`: the button is disabled, hidden or labelled as out of stock, or the page has
  no add-to-cart button and says "out of stock" / "sold out".
- `unknown`: the result could not be determined (no button and no clear message, the click
  test failed for an unrelated reason, or every attempt errored).
- `blocked`: the retailer showed a bot-check / challenge page on every attempt.

`unknown` and `blocked` do not change the remembered stock state, so they never cause an
alert or suppress the next one. Stock state is kept in memory only; restarting the notifier
forgets it, so anything in stock at startup is alerted again.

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
- `EMAIL_TO` accepts a comma-separated list.
- `EMAIL_BODY` may use `{product_name}` and `{url}`. Other `{placeholders}` are left as
  written; a template that cannot be filled in is sent as-is. Without `EMAIL_BODY` the email
  contains the checker's result and the product URL.
- The same keys can be set as environment variables instead. If a key is in both, the
  `.env` value wins.
- `.env` lines are plain `KEY=value`: inline `# comments` and `export` prefixes are not
  supported. Values may be wrapped in single or double quotes.

## Webhook notifications

When an item is in stock the notifier POSTs this JSON to `webhook_url`:

```json
{"title": "<name> In Stock", "message": "<details> -- <url>", "url": "<url>", "product": "<name>"}
```

Use a receiver that accepts arbitrary JSON, such as your own endpoint or a "catch hook" in
an automation service. **Discord and Slack incoming webhooks reject this payload** (they
require their own `content` / `text` formats), so pointing `webhook_url` straight at them
does not work. A failed webhook is logged and does not stop the notifier.

## Running the tests

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
```

`requirements-dev.txt` adds `pytest`, `pytest-asyncio` (needed for the async checker tests)
and `pytest-cov` (`setup.cfg` turns on a coverage report for every run).

## Known limitations

- **Walmart** URLs are not currently detected reliably because of how Walmart loads its
  pages; `config.yml` keeps its Walmart entries for when that is fixed.
- Detection relies on heuristics: known add-to-cart button selectors and out-of-stock phrases
  in `checker.py`. Retailers change their pages, so these may need updating; the checker logs
  the button attributes it finds when no known selector matches.
- To decide whether the add-to-cart button is usable, the checker **clicks it** in a
  throwaway browser session.
- The checker reduces obvious automation signals (it uses `playwright-stealth` and hides the
  `navigator.webdriver` flag) but does not solve CAPTCHAs or other challenges. When a
  challenge page such as "Robot or human?" is detected, the result is `blocked`.
