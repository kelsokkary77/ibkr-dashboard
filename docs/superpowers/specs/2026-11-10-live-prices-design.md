# Live (delayed) prices for the portfolio — design

Date: 2026-11-10
Status: draft — awaiting owner approval

## Intent and why

Everything on the dashboard is currently frozen between Flex syncs: IBKR Flex
files are statements, prepared after the fact, so the NAV figure and the
holdings only move when the owner presses **Sync now** and IBKR has a new
statement. The owner asked for the app to keep itself current, "reading prices
directly, even with a 15 minute delay".

The book is 38 positions, all stocks and ETFs (no options, and the owner says
there never will be). Every one of them resolves on Yahoo Finance today,
verified against the live account:

- 32 US listings, unsuffixed (`MU`, `NVDA`, `ANET`, `KXIAY`, …)
- London-listed ETFs, `.L` — `SMH`, `IGDA`, `ISDE`, `SEMI`, `MWIM`, `SPWI`,
  `HIEM`, `IGLN`
- Euronext Paris `.PA` (`OR`, `DSY`, `RMS`), Amsterdam `.AS` (`ASM`), Brussels
  `.BR` (`ARGX`)

Five positions quote in EUR and one in GBP; the rest in USD. All 38 quote in the
same currency IBKR reports for them — verified, so no pence conversion is needed
for this book (see decision 4).

## Goals

- The net liquidation value, the securities value and each holding's market value
  move on their own, without a sync, at a cadence of a few minutes — and every
  figure derived from positions moves with them, so the page never contradicts
  itself.
- Delay is stated plainly on the page ("delayed ~15 min · updated 14:32"), never
  implied to be live.
- The official record stays the official record: history, returns and the NAV
  chart still come from Flex statements. Nothing live is written into history.

## Non-goals

- Tick/real-time data, order entry, or IBKR market-data subscriptions.
- Options, futures, or FX-position pricing (the owner holds none).
- Replacing the Flex provider, or changing how a sync works.
- Live-updating the NAV history chart's last point; the chart keeps its settled
  daily closes, and the intraday number lives in the hero.
- Recomputing cost basis, realized P&L or returns from live prices — those stay
  as the statement reported them.

## Approaches considered

1. **Yahoo quotes + auto-refresh (chosen).** Revalue the latest synced positions
   with delayed quotes, add cash, redraw. Free, no extra software, no daily
   login, ~15 min delay — exactly the tolerance the owner stated. Trade-off: the
   number is our arithmetic, not IBKR's, so it will not tie out to the statement
   to the cent.
2. **IBKR Client Portal Gateway** (already implemented as the `cpapi` provider).
   Authoritative IBKR positions and balances, delayed without a data
   subscription. Trade-off: a Java gateway must stay running, the session needs
   a login roughly daily, and it is a second source of truth to reconcile.
3. **Auto-refresh the page only.** Cheapest, but the numbers still only move when
   Flex provides a new statement, so it does not answer the request.

The owner picked (1) after seeing this comparison.

## How it works

**Source of positions and cash.** The most recent snapshot already stored by the
last sync (`positions`: symbol, exchange, quantity, multiplier, currency,
market_value; `cash`: per-currency amount and `amount_base`). Prices change
intraday; quantities and cash do not.

**Quote fetch.** A new module `backend/live_prices.py`:

- turns each position into candidate Yahoo tickers, reusing
  `backend/providers/prices.py::candidate_tickers` (venue-suffix mapping already
  covers AEB/ENEXT.BE/SBF/LSEETF) — subject to the resolution rules below,
- requests the intraday chart (`range=1d&interval=5m`) and takes the last trade
  price, the quote's own timestamp and its currency,
- fetches `EURUSD=X` and `GBPUSD=X` once per refresh for conversion,
- normalises the quote currency before converting (GBp/GBX → GBP ÷ 100; this
  book needs no such case, the branch exists so a pence line can never be
  mistaken for pounds),
- caches the whole result for `IBKR_LIVE_REFRESH_SECONDS` (default 300) so a
  busy tab cannot hammer the source; concurrent callers share one in-flight
  fetch. The cache entry records which snapshot it was built from and is dropped
  when a sync writes a new one.

**Revaluation — anchored, not rebuilt.** Flex's `net_liquidation` is not exactly
`securities + cash` (today it is $102.23, 0.06%, above), and the stored 2026-11-09
NAV row's cash differs from the snapshot's `total_cash`. Rebuilding the NAV from
parts would therefore make the hero step down ~$102 the first time live data
landed. Instead the live figure carries Flex's own residual:

```
residual   = synced_nav − Σ synced market_value − Σ synced cash
live_value = qty × multiplier × price × fx(currency)      (per holding)
nav_live   = residual + Σ live_value + Σ synced cash
```

A holding with no usable quote contributes its synced `market_value`, so it can
never quietly drop to zero, and it is named in `missing` with the reason.

### Ticker resolution and sanity checks (the SMH trap)

The owner raised this specifically: a London-listed ETF must never be valued at
its US namesake's price. Measured on 2026-11-10:

| Position | Correct ticker | Price | Bare ticker would give |
|---|---|---|---|
| SMH (LSEETF, USD) | `SMH.L` | $90.16 | `SMH` = $479.71 (US fund) |
| SEMI (LSEETF, GBP) | `SEMI.L` | £12.44 | `SEMI` = $34.49 (US fund) |

`candidate_tickers` already puts the venue-suffixed spelling first, but it also
keeps the bare ticker as a fallback — here that fallback is a 5× error. So the
live feed adds three rules the daily-chart path does not have:

1. **Venue decides.** If the position's exchange maps to a suffix, only
   suffixed candidates are tried; the bare ticker is allowed only for US venues
   (NASDAQ/NYSE/PINK/…). A London ETF never resolves to a US line.
2. **Currency must agree.** A quote whose (normalised) currency differs from the
   position's currency is rejected — this catches `SEMI` → USD vs GBP.
3. **Price must be plausible.** The quote has to land within ±40% of the last
   synced `mark_price`; outside that it is unusable and the holding keeps its
   synced value. This is what catches `SMH` → $479 vs an $88.96 mark, even
   though both report USD.

A rejected quote is reported in `missing` with the reason, never silently used.
Existing stored history is already correct (`price_symbol_map` maps SMH →
`SMH.L`, and `price_history` for SMH.L runs 31.09–124.80 over two years), so this
guard concerns the new path only.

**Endpoint.** `GET /api/live` returns:

```
{ "as_of": "...", "delayed": true, "refresh_seconds": 300,
  "snapshot": {"fetched_at": "...", "as_of": "2026-11-09", "provider": "flex"},
  "market": "open" | "closed",
  "quotes": [{"symbol","ticker","price","currency","quote_time","stale"}],
  "positions": [{"symbol","market_value","price","stale"}],
  "fx": {"EUR": 1.08, "GBP": 1.27},
  "totals": {"securities", "cash", "nav", "change_since_last_close"},
  "last_close": {"as_of": "2026-11-09", "nav": 170652.0},
  "missing": [{"symbol","reason"}], "warnings": ["..."] }
```

It never writes to the database. `change_since_last_close` is measured against
`last_close`, and the UI always names that date — so on a Saturday it reads
"since Fri 6 Nov", not "since last close" with an implied today.

**Frontend.** In `frontend/app.js`:

- on load, and then on a timer while the tab is visible, fetch `/api/live` and
  merge `positions[].market_value` and `quotes[]` into `state.data`, then
  re-render the hero from the merged book. This keeps NAV, unrealized P&L, top-5
  weights, US-situs %, winners/losers and the allocation donut mutually
  consistent instead of live-on-top-of-yesterday. The NAV chart, returns and the
  scorecard are left alone (they are history).
- a payload whose `snapshot.fetched_at` predates the dashboard on screen is
  discarded, so a post-sync page never gets overwritten by a stale revaluation.
- chip beside the NAV with three states: `Delayed ~15 min · updated 14:32`
  (normal), `Market closed · last prices 6 Nov` (no trade since the last session;
  never alarm-coloured), `Prices unavailable · last 14:20` (grey, feed failing).
- the "Synced …" header keeps meaning the Flex statement time, so the two are
  never confused.
- refresh stops when `document.visibilityState` is hidden and resumes on return
  (the existing visibility handler).

**Config.** `IBKR_LIVE_PRICES` (default on), `IBKR_LIVE_REFRESH_SECONDS`
(default 300). The endpoint is inert for the `demo` provider and for any
`IBKR_LIVE_PRICES=false` setup: it answers `{"enabled": false}` and the page
behaves exactly as today. Nothing in the suite or the sample page can reach the
network through it.

**Failure behaviour.** Quotes failing is not an error state: the page keeps the
last synced values, shows the grey chip, and tries again next tick. A Yahoo
outage must never block `/api/dashboard` or a sync.

## Decisions taken at the builder check

1. **Reach: the whole hero, not three numbers.** `/api/live` returns per-position
   market values so the frontend re-renders every position-derived tile from one
   consistent book. History-derived figures are explicitly out of scope.
2. **Anchored revaluation** (formula above) so the hero is continuous with Flex
   and `change_since_last_close` opens at 0, not −$102.
3. **Demo is gated off**, so the fixture never mixes fake holdings with real
   quotes and no test can make a live request.
4. **Currency comes from the quote, not the venue.** All 38 symbols already
   report the position's currency; the GBp branch is a guard, not a daily path.
5. **Sync invalidates the live cache**, and the payload names the snapshot it
   revalued, so quantities and cash can never be one sync behind the page.
6. **Three chip states, and "since last close" always carries its date.**

## Tests

- Anchored revaluation: hand-computed NAV for a USD, a EUR and a GBP holding,
  asserting the Flex residual is preserved and the total moves by exactly the
  price change.
- Ticker rules: `SMH` on LSEETF resolves only to `SMH.L`; a bare-ticker quote is
  refused; a currency mismatch is refused; a ±40% outlier falls back to the
  synced value and lands in `missing` with its reason.
- Missing FX rate: the holding stays at its synced value rather than assuming
  1.0.
- Warm cache: a second call inside the TTL makes no network request (counting
  fake fetch); a sync clears it.
- `/api/live` shape, the `demo` gating, and `change_since_last_close` against a
  named `last_close` date.
- Existing 218 tests stay green.

## What is left to the builder

- Exact market-hours rules for pausing the timer and for choosing "closed" (a
  weekday/hours check plus "no quote newer than the last session" is enough;
  nothing here needs an exchange calendar).
- Number formatting of the chip and whether the holdings table also shows the
  live price per row (the totals are the requirement; rows are a bonus).
- Whether the allocation donut re-renders on each tick or only on the first live
  payload (either is consistent; the latter is cheaper).
