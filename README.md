# IBKR Portfolio Dashboard

[![IBKR dashboard](https://github.com/kelsokkary77/Dr.khaled-Elsokkary/actions/workflows/ibkr-dashboard.yml/badge.svg)](https://github.com/kelsokkary77/Dr.khaled-Elsokkary/actions/workflows/ibkr-dashboard.yml)

A local web dashboard that syncs an Interactive Brokers account and renders it
as tables and charts. It runs on your own machine, stores nothing in the cloud,
and never places orders — every IBKR call it makes is read-only.

![Dashboard](docs/screenshot-light.png)

---

## What you get

| Section | Shows |
|---|---|
| **Hero + tiles** | Net liquidation value, day change, cash, securities, unrealized and realized P&L, top-5 weight, max drawdown |
| **NAV chart** | Net liquidation over time, with crosshair, tooltip, 1W/1M/3M/6M/YTD/1Y/2Y/All ranges, and an optional overlay comparing your % return against the S&P 500 (SPY) and Nasdaq-100 (QQQ) over the same range |
| **Allocation** | Market value by asset class, sector, security type, currency or country — click a bar to see the holdings behind it and how they performed |
| **Holdings by market value** | Every open position as a column, largest first — scrolls sideways rather than shrinking bars once there are too many to stay legible |
| **Position weight** | Donut of every holding's share of the book — no top-N, no "Other" bucket |
| **Sector allocation** | Donut of market value by real sector (Technology, Healthcare, ...), covering every position — click a slice or legend entry to see the holdings in it |
| **P&L by position** | Diverging columns — gains up, losses down, on one shared scale — every position |
| **Cost basis vs. market value** | Two columns per holding — what was paid next to what it's worth now — every position |
| **Open positions** | Sortable table: quantity, mark, average cost, market value, weight, P&L, return, plus the Stock Scorecard verdict for each holding |
| **Scorecard review** | How much of the book the Stock Scorecard app covers, what it would avoid, what trades above its own value, and your US-situs exposure against the $60,000 estate-tax threshold |
| **Cash balances** | Per-currency balance, base-currency equivalent, share of cash |
| **Recent trades** | Date, side, quantity, price, proceeds, commission, realized P&L |

Every chart has a **Table** toggle, so no number is reachable only through color.

---

## Stock Scorecard verdicts (optional)

If the Stock Scorecard app (`https://stock-scorecard.mooo.com` by default, configurable via `SCORECARD_URL` / `SCORECARD_TOKEN`) is reachable, the
dashboard also shows what that app makes of each stock you hold: its verdict
(Attractive, Fair, Hold, Stretched, Overpriced, Avoid...), how far the price sits
from the app's own estimate of value, a quality score, the Sharia screen, whether
the company is US-domiciled for estate-tax purposes, the next earnings date, and
recent insider buying and selling. Click a holding in **Open positions** for the
details, or "Open the full report" to jump to the scorecard page for that stock.

Nothing changes if the scorecard is not running: the dashboard shows a quiet
"scorecard app is not running" note in the review card and leaves everything else
as it was. Verdicts are cached for 20 hours and refreshed in the background, one
stock at a time, so the first load after a refresh shows "checking..." chips
that fill in over a few minutes.

Only S&P 500 names carry a verdict, because that is what the scorecard app scores;
non-US listings and non-USD positions show "not scored" and no verdict, while
still showing price, earnings date and insider activity when available.

---

## Running it

### 1. Check you have Python 3.11 or newer

```bash
python3 --version
```

macOS still ships Python 3.9, which is too old. If yours is below 3.11:

| | |
|---|---|
| macOS | `brew install python@3.13`, or download from [python.org](https://www.python.org/downloads/) |
| Ubuntu | `sudo apt install python3.13 python3.13-venv` |
| Windows | [python.org](https://www.python.org/downloads/) — tick **"Add python.exe to PATH"** |

`run.sh` checks this for you and says exactly what to install if the version is
too old, rather than failing later with a confusing error.

### 2. Get the code

```bash
git clone https://github.com/kelsokkary77/Dr.khaled-Elsokkary.git
cd Dr.khaled-Elsokkary/ibkr_dashboard
```

No git? Download the repository as a ZIP from GitHub (**Code → Download ZIP**),
unzip it, and open the `ibkr_dashboard` folder in a terminal.

### 3. Start it

**Mac, no terminal needed:** double-click **`Start Dashboard.command`** in the
`ibkr_dashboard` folder. It opens a Terminal window, starts the server, and
opens your browser to the dashboard automatically. The first time, macOS may
warn that it's from an unidentified developer — right-click the file, choose
**Open**, then confirm. To stop the dashboard, close that Terminal window.

**Everyone else, or from the command line:**

```bash
./run.sh
```

Then open **<http://127.0.0.1:8787>**. Press **Ctrl+C** in the terminal to stop.

The first run takes about half a minute: it creates a virtualenv and installs
three dependencies. After that it starts in a couple of seconds.

### Getting updates (Mac, no terminal needed)

Double-click **`Update.command`** in the `ibkr_dashboard` folder any time to
pull the latest version — it runs `git pull` for you and tells you plainly
whether it worked, there was nothing new, or something needs your attention,
then waits for a key press so the window doesn't vanish before you've read it.

**Windows**, which has no bash, run these three lines instead:

```bat
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m uvicorn backend.main:app --host 127.0.0.1 --port 8787
```

### What you'll see first

The dashboard opens on the **built-in sample portfolio** — no IBKR credentials
needed, nothing connected. That is deliberate: you get to see exactly what it
does before handing it anything real. A banner at the top says so.

To connect your own account, pick one of the two options below.

### Using a different Python or port

```bash
PYTHON=/usr/local/bin/python3.13 ./run.sh   # a specific interpreter
IBKR_PORT=9000 ./run.sh                     # a different port
```

If a run fails partway through, delete the `.venv` folder and run `./run.sh`
again — it rebuilds from scratch.

---

## Using it on your phone

By default this only answers on your Mac (`127.0.0.1`) — nothing else on
your network can reach it, and there's no login screen. To open it from
your phone, you need both: a password, and a way for your phone to reach
your Mac.

### 1. Set a password

In `.env`, set:

```ini
IBKR_AUTH_USERNAME=pick_a_username
IBKR_AUTH_PASSWORD=pick_a_strong_password
```

Restart the dashboard. Every page and API call now asks for that
username and password — your browser (and your phone's) remembers it
after the first time, the same way any site login does.

### 2. Let your phone reach your Mac, via Tailscale

[Tailscale](https://tailscale.com) creates a private network between only
your own devices — not a public URL anyone could stumble onto. It's free
for personal use.

1. Install Tailscale on your Mac from <https://tailscale.com/download> and
   sign in.
2. Install the Tailscale app on your iPhone (App Store) and sign in with
   the **same account**.
3. In `.env`, add:

   ```ini
   IBKR_HOST=0.0.0.0
   ```

   (Without this, the server only listens on `127.0.0.1` and Tailscale has
   nothing to forward to.)
4. Restart the dashboard on your Mac.
5. On your Mac, click the Tailscale icon in the menu bar and note its
   address — something like `100.x.x.x`.
6. On your phone, open Safari or Chrome and go to
   `http://100.x.x.x:8787` (your Mac's actual address). Enter the
   username and password from step 1.

Your phone needs the Tailscale app installed and signed in for that
address to resolve — it isn't reachable from a phone without it.

**Optional:** in Safari on your phone, tap **Share → Add to Home
Screen** to get an app-like icon that opens straight to the dashboard.

---

## Choosing a data source

| | **Flex Web Service** | **Client Portal Web API** |
|---|---|---|
| Setup | A token and a query ID | Download and run IBKR's gateway |
| Software running | None | A Java process, logged in |
| Data freshness | Statement data, refreshed about daily | Live |
| NAV history | Comes with the query | Built up one sync at a time |
| Trades | Yes | Not read by this dashboard |
| Best for | A daily picture you can leave unattended | Watching the book move today |

**Most people want Flex.** It needs nothing running, it gives you real NAV
history from day one, and a token cannot place trades.

### Prices between statements

A Flex statement is yesterday's photograph of the book, so on its own the
dashboard would sit still until the next statement. To keep the top of the
page current, the dashboard also asks Yahoo Finance for each holding's price
**once a minute** and marks the book again at those prices. Yahoo's prices
run roughly **15 minutes behind** the market, so the page moves as often as
Yahoo's quote does — about every minute during the session, and not at all
when the market is shut. The page re-reads the server's latest prices a few
times per minute, so a refresh lands on screen within seconds of being
fetched.

Two rules keep this honest:

- **The statement is still the record.** Live prices never enter the NAV
  history: the chart, the returns, the cost figures and the scorecard keep
  using the statement. Only the figures derived from today's prices move —
  the top figure, each holding's value and weight, and the allocation.
- **The page says how old the prices are.** A small chip next to the figure
  reads *Delayed ~15 min · updated 14:32* while the market runs,
  *Market closed · last prices 6 Nov* at weekends and overnight, and
  *Prices unavailable · last 14:20* if Yahoo cannot be reached — in which case
  the statement's numbers stay on screen rather than blanks.

The difference between a held position and its live price is the only place
these numbers come from, so a spelling or listing mix-up is checked before a
price is used: a London listing is never priced with its American namesake,
the currency must match, and a price more than 40% away from the statement's
mark is refused.

Turn it off with `IBKR_LIVE_PRICES=false` in `.env` if you would rather the
page only ever show settled statement data.

---

## Option A — Flex Web Service

### 1. Create the Flex query

In Client Portal: **Performance & Reports → Flex Queries → Activity Flex Query → +**

- Format: **XML**
- Period: **Last 365 Calendar Days** (this is what fills the NAV chart)
- Include these sections:

| Section | Feeds |
|---|---|
| Account Information | Account ID, alias, base currency |
| Open Positions | Positions table, allocation, P&L charts |
| Cash Report | Cash balances table, currency allocation |
| Net Asset Value (NAV) in Base | The NAV chart and drawdown |
| Trades | Recent trades table, realized P&L |

Save it and note the **Query ID** shown in the list.

### 2. Generate the token

**Settings → Flex Web Service → Generate token.** Copy it — tokens expire one
year after creation.

### 3. Configure

```bash
cp .env.example .env
```

```ini
IBKR_PROVIDER=flex
IBKR_FLEX_TOKEN=your_token_here
IBKR_FLEX_QUERY_IDS=1234567
```

Restart, then press **Sync now**. You can list several query IDs separated by
commas; overlapping rows are de-duplicated.

### Combining a second linked account

If you have more than one account under the same IBKR login (a joint or
family-linked account, for example), you can show both as one combined
dashboard — total net worth, holdings, cash and NAV history added together.

**Easiest: one query scoped to both accounts.** When creating the Activity
Flex Query, IBKR lets you include more than one linked account in the same
query — do that, and a single Query ID in `IBKR_FLEX_QUERY_IDS` is all you
need. Nothing else changes.

**Or: two separate queries, one per account.** If your account structure
only lets you scope a query to one account at a time, create a second
Activity Flex Query the same way as above (picking the other account when
IBKR asks), then list both Query IDs:

```ini
IBKR_FLEX_QUERY_IDS=1234567,7654321
```

You don't need a second token either way — one Flex Web Service token
covers every account under your login.

Either setup produces the same result: the same stock held in both accounts
is added into one row (not two, and never silently dropped), cash balances
are summed per currency, and NAV history is summed per day. Trades from each
account are always kept separate, even if both accounts happened to buy the
same thing on the same day.

If instead you want to see each account **on its own**, without combining
them, run a second, separate copy of this dashboard (a second folder, its
own `.env` with just that account's query ID, and a different `IBKR_PORT`)
rather than listing both query IDs here.

---

## Option B — Client Portal Web API (live)

1. Download the **Client Portal Gateway** from IBKR and unzip it.
2. Start it: `bin/run.sh root/conf.yaml` (Windows: `bin\run.bat root\conf.yaml`).
3. Open <https://localhost:5000> and log in. Accept the self-signed certificate
   warning — the gateway generates that certificate locally.
4. Configure:

```ini
IBKR_PROVIDER=cpapi
IBKR_CPAPI_ACCOUNT_ID=U1234567   # optional; blank uses the first account
```

The dashboard calls `/tickle` on every sync to keep the session alive. IBKR
still logs the gateway out periodically, so expect to log in again now and then;
when that happens the dashboard says so instead of showing stale numbers.

**On the certificate:** TLS verification is skipped only for `localhost`,
`127.0.0.1` and `[::1]`. If you point `IBKR_CPAPI_BASE_URL` at any other host,
the certificate is verified regardless of `IBKR_CPAPI_VERIFY_SSL`.

---

## How NAV history works

This matters for reading the chart correctly.

- **Flex** returns a dated NAV series, so the chart is populated on the first sync.
- **Client Portal** returns only *right now*. Each sync writes one dated row to
  local SQLite, so the series grows as you keep using the dashboard. One sync
  gives one point.

Either way, rows land in `data/ibkr.sqlite3` and are keyed on
`(account, date)` — syncing twice in a day overwrites that day rather than
adding a duplicate.

**The return figure is money-weighted.** Deposits and withdrawals move the NAV
line and are not stripped out, so a deposit reads as a gain. For a
time-weighted return, use IBKR's own PortfolioAnalyst report.

### Comparing to the market

Click **Compare to S&P 500 / Nasdaq** above the chart to overlay your
portfolio's % change against the S&P 500 (via the SPY ETF) and the
Nasdaq-100 (via the QQQ ETF), all normalized to the same starting point over
whichever time range is selected. ETFs are used rather than the raw indexes
because they're what you could have actually bought instead — an index
itself isn't a security.

Daily closes come from Yahoo Finance's public chart data, which needs no
account or API key, and are cached in the same local `ibkr.sqlite3` so
they're refetched at most once a day. If that source is unreachable, the
portfolio line still renders on its own and a short note explains why the
comparison lines are missing.

---

## Sector vs. security type

These are two different classifications, both shown in the Allocation card
and used elsewhere in the dashboard:

| | Examples | Where it comes from |
|---|---|---|
| **Sector** | Technology, Healthcare, Financials, Energy | A built-in lookup table (`backend/sector_map.py`), keyed by ticker. On **Client Portal**, IBKR's own live sector is used instead when present, since that's real data straight from the broker. |
| **Security type** | Common Stock, ETF, ADR, Preferred | **Flex**: IBKR's own `subCategory` field. **Client Portal**: falls back to asset class, since the gateway doesn't distinguish ETF from Common Stock the way Flex does. |

**Neither the Flex Web Service nor the Client Portal Flex export includes a
real sector field at all** — this was checked against IBKR's own Flex XML
schema, not assumed. That's why Sector needs a lookup table for Flex users:
it's the only way to show "Technology" instead of "Common Stock" without
running a second, live connection to IBKR just for classification.

The table covers a broad set of common US large-caps and popular ETFs, not
every ticker that exists — anything it doesn't recognize shows as
**Unclassified** rather than a guess. To add a missing one, open
`backend/sector_map.py` and add a line; it's a plain Python dictionary, no
build step needed. Ticker punctuation is normalized, so `"BRK.B"`,
`"BRK-B"` and `"BRK B"` all match one entry.

Click any sector (or any other Allocation group — currency, country, asset
class) to see the holdings inside it, with each one's share of that group
and of the whole book. The same panel draws how that group's holdings moved
over time (1M to 2Y), from daily closes fetched once a day and cached in
SQLite — repriced from today's quantities, so it answers "how did the names I
own now behave", not "what was my account worth then".

---

## API

The frontend is just a client of these. Everything returns JSON.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Provider, cache state, last sync result |
| `GET` | `/api/providers` | All three providers, readiness, setup steps |
| `POST` | `/api/sync` | Pull from IBKR. `?provider=` overrides for one call |
| `GET` | `/api/dashboard` | The full payload the UI renders |
| `GET` | `/api/positions` | Positions with portfolio weights |
| `GET` | `/api/nav` | NAV series plus return, volatility, drawdown |
| `GET` | `/api/allocation` | Asset class, sector, currency, country |
| `GET` | `/api/allocation/series` | One group's holdings repriced over time. `?dim=`, `?key=`, `?days=` |
| `GET` | `/api/trades` | Trades and monthly activity. `?limit=` |
| `GET` | `/api/benchmarks` | S&P 500 / Nasdaq daily closes for the NAV comparison overlay. `?symbols=`, `?refresh=` |

Interactive docs are at `/docs`.

```bash
curl -s localhost:8787/api/health | python3 -m json.tool
curl -s -X POST localhost:8787/api/sync
```

---

## Layout

```
ibkr_dashboard/
├── backend/
│   ├── config.py        Settings from .env, with working defaults
│   ├── models.py        Normalized Position / Cash / Trade / NavPoint
│   ├── providers/
│   │   ├── demo.py      Offline sample portfolio
│   │   ├── flex.py      Flex Web Service (XML, two-step polling)
│   │   ├── cpapi.py     Client Portal Web API (local gateway)
│   │   ├── benchmarks.py  S&P 500 / Nasdaq daily closes (Yahoo Finance, no key)
│   │   └── prices.py    Daily closes for held securities (Yahoo Finance, no key)
│   ├── analytics.py     Allocation, concentration, drawdown, activity
│   ├── sector_map.py    Built-in ticker -> sector lookup (see below)
│   ├── store.py         SQLite cache: snapshots, NAV history, price history
│   ├── service.py       Sync orchestration
│   └── main.py          FastAPI routes
├── frontend/            index.html, app.js, charts.js, styles.css
├── Start Dashboard.command  Double-click launcher for macOS (no terminal)
├── Update.command       Double-click `git pull` for macOS (no terminal)
└── tests/
```

Providers all return the same `PortfolioSnapshot`, so analytics and the UI never
know which source they are looking at. Adding a source means writing one class.

The frontend has **no dependencies and loads nothing from a CDN** — the charts
are hand-built SVG (line, horizontal bar, vertical bar, diverging bar,
grouped bar, donut). A dashboard that reads a brokerage account should not
ship third-party JavaScript, and it works with the network off.

Every position-level chart and table shows **every open position** — nothing
is capped at a "top 10" or a "top 5." Labels are free text from the broker
(a sector name, a ticker), so colors are assigned by identity for whatever is
actually on screen rather than matched against a fixed list of expected
names — that's what keeps two differently named categories from ever landing
on the same color by accident. Past 8 distinct entries, colors repeat (never
between two *adjacent* slices in a ring, which is the one guarantee that
form actually needs); the legend and the **Table** toggle carry the exact
figure for every entry regardless, so a repeated hue costs a glance, not a
number. With a large book, expect the two donuts (Position weight, Sector
allocation) to show many thin slices for the smaller holdings — that is
the trade-off of showing everything rather than summarizing the tail into
an "Other" bucket.

---

## Tests

```bash
pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
```

132 tests, none of which touch the network: Flex parsing runs against
representative statement XML, benchmark fetching monkeypatches `httpx.get`
with representative Yahoo Finance chart responses, and the API tests run the demo
provider through FastAPI's `TestClient`.

The sector-colored and part-to-whole charts were additionally stress-tested
against a real 41-holding, 9-sector portfolio export (not the 12-holding demo
data) by intercepting `/api/dashboard` in the browser — confirming every
holding and every sector renders correctly at that scale, every sector gets
its own distinct color, and the layout holds at both desktop and phone
width. No real portfolio data or screenshot of it is included in this repo.

### Continuous integration

`.github/workflows/ibkr-dashboard.yml` runs on every pull request that touches
this directory, and on pushes to `main`:

| Job | What it proves |
|---|---|
| **Tests** | The suite passes on Python 3.11, 3.12 and 3.13 |
| **Server smoke test** | The app boots, binds a port, syncs, and returns a payload with positive NAV and weights summing to 100% — none of which `TestClient` can show |
| **Frontend syntax** | Both ES modules parse, and nothing pulls in a remote script, stylesheet or font |

That last check is a guard, not a formality: this page reads a brokerage
account, so a CDN reference should fail the build rather than ship.

---

## Security notes

- `.env` is gitignored. Treat a Flex token like a password — it can read your
  full account history.
- The server binds to `127.0.0.1` by default and has no login screen. Do not
  set `IBKR_HOST=0.0.0.0` or expose it on a shared network **without** also
  setting `IBKR_AUTH_USERNAME` / `IBKR_AUTH_PASSWORD` (see "Using it on your
  phone" above) — without that, anyone who can reach the address sees
  everything, no login required.
- Nothing leaves your machine except the calls to IBKR (and, if you set one
  up, your own Tailscale tunnel to your own devices).
- Both providers are read-only. Neither the Flex token nor the endpoints this
  dashboard calls can place, modify or cancel an order.

---

## Troubleshooting

| Message | What to do |
|---|---|
| `Token has expired` (1012) | Generate a new Flex token; they last one year |
| `Statement generation in progress` | Normal for big queries — it polls automatically. Raise `IBKR_FLEX_POLL_ATTEMPTS` if it still times out |
| `returned no positions and no NAV rows` | The Flex query is missing sections — add the five listed above |
| `Gateway is not authenticated` | Open <https://localhost:5000> and log in again |
| `Another session is competing` | Log out of TWS / Client Portal elsewhere |
| HTTP 403 from Flex | Wrong token, or the query ID belongs to another user |
| NAV chart says "Not enough history" | Expected on `cpapi` after one sync — it needs at least two |
