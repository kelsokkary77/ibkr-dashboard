# Live (delayed) prices Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the dashboard's top card update itself every few minutes from ~15-minute-delayed Yahoo quotes, without ever contradicting the Flex statement behind it.

**Architecture:** A new `backend/live_prices.py` turns the stored snapshot's positions into validated quotes (venue suffix, currency, ±40% sanity band), revalues them anchored to Flex's own residual, and returns a complete dashboard payload plus a small `live` metadata block. `DashboardService.live()` caches that for `IBKR_LIVE_REFRESH_SECONDS` and drops the cache on sync. `GET /api/live` is inert for the demo provider. The frontend polls it while visible, replaces `state.data`, and repaints everything derived from positions while leaving history alone.

**Tech Stack:** Python 3.13, FastAPI, httpx (already a dependency), SQLite via `SnapshotStore`, vanilla ES modules in `frontend/`.

**Spec:** `docs/superpowers/specs/2026-11-10-live-prices-design.md`

## Global Constraints

- No new dependencies: `httpx` and the existing `_HEADERS` in `backend/providers/prices.py` are what you get.
- Nothing live is ever written to SQLite — no NAV rows, no price history, no `price_symbol_map` writes from this path.
- `/api/live` must never raise into the response: a broken quote is data (`missing`), a dead feed is `enabled: false`-adjacent state, never a 500.
- Base currency is USD; the account's base is `snapshot.summary.base_currency or settings.base_currency`.
- Copy rules: "Delayed ~15 min", "Market closed", "Prices unavailable"; every "since last close" names its date.
- Existing suite stays green (218 tests at the time of writing) and no existing endpoint changes shape.
- Config keys are `IBKR_LIVE_PRICES` (default `True`) and `IBKR_LIVE_REFRESH_SECONDS` (default `300`).

## Review Focus

1. **Weekend / market holiday:** all quotes are from the last session. The page must say "Market closed · last prices 6 Nov", not an alarm — and "since last close" must name that date.
2. **One dead ticker:** a holding whose quote fails keeps its last synced market value and is named in `missing`; it must never silently become `$0` or vanish from the weights.
3. **The SMH trap:** a London-listed ETF must never be valued from its US namesake (`SMH.L` $90.16 vs `SMH` $479.71; `SEMI.L` £12.44 vs `SEMI` $34.49).
4. **A tab left open for hours, or after the laptop sleeps:** the overlay must never describe an older book than the dashboard on screen, and must not turn into a request storm on wake.
5. **Yahoo down or blocking:** `/api/dashboard` and sync keep working; the chip reads "Prices unavailable · last 14:20"; the timer backs off and retries next tick.

---

### Task 1: Quote resolution and validation

**Files:**
- Create: `backend/live_prices.py`
- Test: `tests/test_live_prices.py`

**Interfaces:**
- Consumes: `backend.models.Position` (fields `symbol`, `exchange`, `currency`, `mark_price`, `quantity`, `multiplier`), `backend.providers.prices.candidate_tickers(symbol, exchange, currency)`, `EXCHANGE_SUFFIX`.
- Produces:
  - `@dataclass Quote(symbol: str, ticker: str, price: float, currency: str, quote_time: str, stale: bool)`
  - `class QuoteError(Exception)`
  - `PLAUSIBLE_BAND = 0.40`, `MAX_QUOTE_AGE_MINUTES = 45`, `US_VENUES: set[str]`
  - `quote_candidates(position: Position) -> list[str]`
  - `parse_quote(symbol: str, payload: dict) -> Quote`
  - `check_quote(position: Position, quote: Quote) -> str` — `""` when usable, otherwise the reason shown in `missing`
  - `fetch_quote(position: Position, get_json: Callable[[str], dict]) -> Quote`

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_live_prices.py
import pytest
from backend.live_prices import (Quote, QuoteError, check_quote,
                                 parse_quote, quote_candidates)
from backend.models import Position

SMH = Position(symbol="SMH", exchange="LSEETF", currency="USD",
               quantity=90, mark_price=88.96, market_value=8006.40)
SEMI = Position(symbol="SEMI", exchange="LSEETF", currency="GBP",
                quantity=374, mark_price=12.254, market_value=6160.47)
MU = Position(symbol="MU", exchange="NASDAQ", currency="USD",
              quantity=100, mark_price=95.31, market_value=9531.0)


def _payload(price, currency, ts=1794324782):
    return {"chart": {"result": [{"meta": {"currency": currency,
                                           "regularMarketPrice": price,
                                           "regularMarketTime": ts}}]}}


def test_lse_listing_never_falls_back_to_the_us_namesake():
    assert quote_candidates(SMH) == ["SMH.L"]


def test_us_listing_uses_the_bare_ticker():
    assert quote_candidates(MU) == ["MU"]


def test_currency_mismatch_is_rejected():
    quote = parse_quote("SEMI", _payload(34.49, "USD"))
    assert "currency" in check_quote(SEMI, quote)


def test_implausible_price_is_rejected():
    quote = parse_quote("SMH", _payload(479.71, "USD"))
    assert "off" in check_quote(SMH, quote)


def test_matching_quote_passes():
    assert check_quote(SMH, parse_quote("SMH", _payload(90.16, "USD"))) == ""


def test_pence_is_normalised_to_pounds():
    quote = parse_quote("SEMI", _payload(1244.0, "GBp"))
    assert quote.currency == "GBP" and quote.price == pytest.approx(12.44)


def test_payload_without_a_price_is_an_error():
    with pytest.raises(QuoteError):
        parse_quote("MU", {"chart": {"result": []}})
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./.venv/bin/python -m pytest tests/test_live_prices.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'backend.live_prices'`

- [ ] **Step 3: Implement the module**

`quote_candidates` returns only suffix-qualified tickers when `EXCHANGE_SUFFIX` maps the position's exchange, and the bare symbol for `US_VENUES` (NASDAQ, NYSE, AMEX, PINK, ARCA, BATS, OTC, SMART). `parse_quote` reads `chart.result[0].meta` (`currency`, `regularMarketPrice`, `regularMarketTime`), uppercases the currency, divides by 100 and maps to `GBP` when the currency is `GBP`/`GBX`/`GBp`, and raises `QuoteError` on an empty result or a non-positive price. `check_quote` compares the position currency and returns `"quote currency USD does not match position currency GBP"`-style reasons for a mismatch, and `"quote 479.71 is 439% off the last synced price 88.96"` for a band breach. `fetch_quote` calls `get_json(LIVE_QUOTE_URL.format(symbol=ticker))` for each candidate in order, returning the first that parses and `check_quote`s clean, and raising `QuoteError` with the last reason when none do. Set `stale` from `MAX_QUOTE_AGE_MINUTES` against the quote timestamp.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/bin/python -m pytest tests/test_live_prices.py -v`
Expected: PASS (7 tests)

- [ ] **Step 5: Commit**

```bash
git add backend/live_prices.py tests/test_live_prices.py
git commit -m "feat: validate live quotes per venue, currency and price band"
```

---

### Task 2: Anchored revaluation

**Files:**
- Modify: `backend/live_prices.py`
- Test: `tests/test_live_prices.py`

**Interfaces:**
- Consumes: Task 1's `Quote`, plus `PortfolioSnapshot`, `Position`, `CashBalance`, `NavPoint`.
- Produces:
  - `@dataclass LiveValuation(nav: float, securities: float, cash: float, positions: list[dict], missing: list[dict], market: str, change_since_last_close: float)`
  - `revalue(snapshot: PortfolioSnapshot, quotes: dict[str, Quote], fx: dict[str, float], last_close: NavPoint | None, now: datetime) -> LiveValuation`
  - `market_state(quotes: dict[str, Quote], now: datetime) -> str` — `"open"` | `"closed"` | `"failed"`

- [ ] **Step 1: Write the failing tests**

Add module-level helpers used by every test in this task: `_pos(symbol, qty, mv, cur="USD")`, `_snapshot(positions, cash, net_liquidation)`, `_q(price, cur="USD", ts=None)`, `_now()` and `_dt(...)` — all built from `backend.models` types, no network.

```python
def test_revaluation_preserves_the_flex_residual():
    snap = _snapshot(positions=[_pos("A", qty=10, mv=1000.0),
                                _pos("B", qty=10, mv=500.0)],
                     cash=[CashBalance(currency="USD", amount=70.0,
                                       amount_base=70.0)],
                     net_liquidation=1672.23)   # 102.23 above parts
    live = revalue(snap, {"A": _q(110.0), "B": _q(50.0)}, {}, None, _now())
    assert live.securities == pytest.approx(1600.0)
    assert live.nav == pytest.approx(1672.23 + 100.0)   # residual carried


def test_eur_holding_is_converted_with_the_fx_rate():
    snap = _snapshot(positions=[_pos("OR", qty=10, mv=1000.0, cur="EUR")],
                     cash=[], net_liquidation=1000.0)
    live = revalue(snap, {"OR": _q(120.0, cur="EUR")}, {"EUR": 1.1}, None, _now())
    assert live.positions[0]["market_value"] == pytest.approx(1320.0)


def test_a_missing_quote_keeps_its_synced_value_and_is_reported():
    snap = _snapshot(positions=[_pos("A", qty=10, mv=1000.0),
                                _pos("Z", qty=1, mv=250.0)], cash=[],
                     net_liquidation=1250.0)
    live = revalue(snap, {"A": _q(90.0)}, {}, None, _now())
    assert live.positions[1]["market_value"] == 250.0
    assert [m["symbol"] for m in live.missing] == ["Z"]


def test_market_state_is_closed_when_every_quote_is_from_an_earlier_day():
    friday = _q(90.0, ts=_dt(2026, 11, 6, 20, 0))
    assert market_state({"A": friday}, _dt(2026, 11, 8, 12, 0)) == "closed"
    assert market_state({}, _dt(2026, 11, 8, 12, 0)) == "failed"
    fresh = _q(90.0, ts=_dt(2026, 11, 10, 15, 55))
    assert market_state({"A": fresh}, _dt(2026, 11, 10, 16, 0)) == "open"


def test_change_since_last_close_is_measured_from_the_named_close():
    snap = _snapshot(positions=[_pos("A", qty=10, mv=1000.0)], cash=[],
                     net_liquidation=1000.0)
    close = NavPoint(as_of="2026-11-09", nav=1000.0)
    live = revalue(snap, {"A": _q(101.0)}, {}, close, _now())
    assert live.change_since_last_close == pytest.approx(10.0)
```

- [ ] **Step 2: Run to verify they fail**

Run: `./.venv/bin/python -m pytest tests/test_live_prices.py -k "residual or eur or missing or market_state or last_close" -v`
Expected: FAIL — `ImportError: cannot import name 'revalue'`

- [ ] **Step 3: Implement `revalue` and `market_state`**

The formula, exactly: `synced_secs = Σ position.market_value`, `synced_cash = Σ cash.amount_base`, `residual = snapshot.summary.net_liquidation − synced_secs − synced_cash`, `live_value = quantity × multiplier × quote.price × fx_rate(quote.currency)` (`fx_rate` is 1.0 for the base currency, `fx[cur]` otherwise, and a missing rate means "no usable quote" → keep the synced value and report it), `nav = residual + Σ live_value + synced_cash`. `securities = Σ live_value`. `change_since_last_close = nav − last_close.nav` when `last_close` is not None, else `0.0`.

`market_state` returns `"failed"` for an empty `quotes`, `"closed"` when every quote's UTC date is before `now`'s UTC date, otherwise `"open"`.

- [ ] **Step 4: Run the file**

Run: `./.venv/bin/python -m pytest tests/test_live_prices.py -v`
Expected: PASS (12 tests)

- [ ] **Step 5: Commit**

```bash
git add backend/live_prices.py tests/test_live_prices.py
git commit -m "feat: revalue the book anchored to the Flex residual"
```

---

### Task 3: Service cache, endpoint and sync invalidation

**Files:**
- Modify: `backend/config.py` (two Settings fields, wired in `from_env`)
- Modify: `backend/service.py` (new `live()` + cache clear in `sync()`)
- Modify: `backend/main.py` (`GET /api/live`)
- Test: `tests/test_service_live.py`, `tests/test_api.py`

**Interfaces:**
- Consumes: Tasks 1–2 (`fetch_quote`, `fetch_fx`, `revalue`, `market_state`), `DashboardService.current_snapshot`, `analytics.build_dashboard`, `self.store.nav_series`.
- Produces:
  - `Settings.live_prices: bool = True`, `Settings.live_refresh_seconds: int = 300` (env `IBKR_LIVE_PRICES`, `IBKR_LIVE_REFRESH_SECONDS`).
  - `DashboardService.live(self, fetch_json: Callable[[str], dict] | None = None) -> dict` returning `{"enabled": bool, "live": {...}, "dashboard": {...} | None}`.
  - `DashboardService.invalidate_live(self) -> None`.
  - `GET /api/live` → the same dict, `tags=["live"]`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_service_live.py
def test_live_is_disabled_for_the_demo_provider(settings, store):
    service = DashboardService(settings, store)          # settings.provider == "demo"
    assert service.live(fetch_json=_boom)["enabled"] is False


def test_second_call_inside_the_ttl_makes_no_request(settings, store):
    calls = []
    def get_json(url): calls.append(url); return _quote_payload(90.16)
    service = _service_with_snapshot(settings, store)    # provider="flex"
    first, second = service.live(fetch_json=get_json), service.live(fetch_json=get_json)
    assert len(calls) == len(first["live"]["quotes"]) + 1   # N quotes + FX
    assert second["live"]["as_of"] == first["live"]["as_of"]


def test_a_sync_drops_the_cached_live_payload(settings, store):
    service = _service_with_snapshot(settings, store)
    first = service.live(fetch_json=_fixed_quote)
    service.invalidate_live()
    second = service.live(fetch_json=_fixed_quote)
    assert second["live"]["as_of"] != first["live"]["as_of"]


def test_live_reports_a_missing_quote_without_raising(settings, store):
    service = _service_with_snapshot(settings, store)
    payload = service.live(fetch_json=_fail_for_one_symbol)
    assert payload["enabled"] is True
    assert payload["live"]["missing"]
    assert payload["dashboard"]["summary"]["net_liquidation"] > 0
```

```python
# tests/test_api.py — added to the existing module
def test_api_live_shape(client):
    body = client.get("/api/live").json()
    assert body["enabled"] in (True, False)
    if body["enabled"]:
        assert set(body["live"]) >= {"as_of", "market", "refresh_seconds",
                                     "snapshot", "totals", "last_close",
                                     "quotes", "positions", "missing", "fx"}
        assert body["live"]["snapshot"]["fetched_at"]
        assert set(body["dashboard"]) >= {"summary", "positions", "allocation"}
```

- [ ] **Step 2: Run to verify they fail**

Run: `./.venv/bin/python -m pytest tests/test_service_live.py -v`
Expected: FAIL — `AttributeError: 'DashboardService' object has no attribute 'live'`

- [ ] **Step 3: Implement**

In `service.py`: `_live_lock` + `self._live_cache: tuple[datetime, dict] | None`. `live()` returns `{"enabled": False, "live": None, "dashboard": None}` when `not settings.live_prices` or `settings.provider == "demo"`; otherwise serves the cache when younger than `live_refresh_seconds` **and** built from the same `snapshot.fetched_at`, else builds: `snapshot = self.current_snapshot()`, resolve `fetch_json` (default: `httpx.Client(headers=_HEADERS, timeout=10.0)` GET returning `.json()`), fetch quotes with a `ThreadPoolExecutor(max_workers=6)` (same pattern as `allocation_series` at service.py:227), fetch FX for the distinct non-USD quote currencies, `revalue(...)` against `last_close = max(nav_series, key=as_of)`, then `dashboard = analytics.build_dashboard(_revalued_snapshot(...), nav_points=stored)`; any per-quote `QuoteError` becomes a `missing` entry, never an exception. Cache the dict and return it. `sync()` calls `self.invalidate_live()` after `store.save_snapshot`. In `main.py`, register `@app.get("/api/live", tags=["live"])` next to `/api/benchmarks`.

`_revalued_snapshot` returns a `copy.deepcopy(snapshot)` whose positions carry the live `market_value`/`mark_price`/`unrealized_pnl` and whose `summary.net_liquidation`/`securities_gross_value` are the live totals — that is what lets `build_dashboard` produce a whole consistent payload.

- [ ] **Step 4: Run the suite**

Run: `./.venv/bin/python -m pytest -q`
Expected: PASS (218 existing + new)

- [ ] **Step 5: Commit**

```bash
git add backend/config.py backend/service.py backend/main.py tests/test_service_live.py tests/test_api.py
git commit -m "feat: add cached /api/live endpoint with sync invalidation"
```

---

### Task 4: The page updates itself

**Files:**
- Modify: `frontend/index.html` (chip markup near the NAV header)
- Modify: `frontend/styles.css` (chip states)
- Modify: `frontend/app.js` (poll, merge, repaint, chip)

**Interfaces:**
- Consumes: `GET /api/live` from Task 3; existing `state`, `renderHero`, `renderAllocation`, `renderHoldings`, `renderPositionWeight`, `renderSectorAllocation`, `renderPnl`, `renderCostBasisVsValue`, `renderPositionsTable`, `renderCashTable`, `renderHeader`, `renderFooter`, `fmt`.
- Produces: `LIVE_POLL_MS = 60_000`, `async function refreshLive()`, `function renderLiveChip(live)`, `function applyLivePayload(body)`.

- [ ] **Step 1: Add the chip and its styles**

`<button id="chip-live" class="chip live-chip" hidden>` in the NAV card header, next to `#nav-sub`; `.live-chip.ok`, `.live-chip.closed` (neutral), `.live-chip.failed` (grey) variants in `frontend/styles.css`.

- [ ] **Step 2: Implement the poll and merge**

`refreshLive()` fetches `/api/live` with `cache: "no-store"`; returns early when `body.enabled` is false or `document.visibilityState === "hidden"`; discards the payload when `body.live.snapshot.fetched_at` is older than `state.data.fetched_at`; otherwise sets `state.data = body.dashboard`, calls the repaint subset (**not** `renderNav`, which is history and would flicker), and `renderLiveChip(body.live)`. A thrown fetch leaves the page untouched and schedules the next tick; no retries inside one tick. Start with `refreshLive()` after the first `render()` and then `setInterval(refreshLive, LIVE_POLL_MS)`, and call it from the existing `visibilitychange` handler instead of waiting for the interval.

- [ ] **Step 3: Implement the chip copy**

`open` → `Delayed ~15 min · updated HH:MM`; `closed` → `Market closed · last prices 6 Nov`; `failed` → `Prices unavailable · last HH:MM`; hidden when the endpoint is disabled. Times come from `live.as_of` via the existing `fmt` helper. The hero's change line keeps its shape but names the reference date — `▲ $6,627 (+4.04%) since 9 Nov` — so a live number is never compared against an unnamed "prior close".

- [ ] **Step 4: Verify in a real browser**

Run a throwaway instance with a stubbed feed (`IBKR_DB_PATH=/tmp/live-check.sqlite3`, a `sitecustomize`-free monkeypatched fetch is overkill — instead assert against the live server once the real one is running):

```
curl -s -u "$U:$P" 127.0.0.1:8787/api/live | python3 -m json.tool | head -40
```
Then with Playwright (`/opt/homebrew/lib/node_modules/@playwright/mcp/node_modules/playwright-core`): the chip reads `Delayed ~15 min · updated …`; the NAV tile equals `live.totals.nav` to the cent; after 65 s the "updated" time advances and the page did not reload; no console errors. Also start one instance with `IBKR_LIVE_PRICES=false` and confirm the chip stays hidden and the page is byte-for-byte today's behaviour (Review Focus #5).

- [ ] **Step 5: Commit**

```bash
git add frontend/index.html frontend/styles.css frontend/app.js
git commit -m "feat: poll live prices and repaint the hero without a reload"
```

---

### Task 5: Document it and prove the whole thing

**Files:**
- Modify: `README.md`, `.env.example`

**Interfaces:** none.

- [ ] **Step 1: Document the two settings** in `.env.example` and the README, including that live prices are Yahoo's ~15-minute delayed quotes, that Flex remains the official record, and that demo mode ignores the feature.

- [ ] **Step 2: Full verification**

```bash
./.venv/bin/python -m pytest -q          # all green
node --check frontend/app.js             # ES module syntax (copy to .mjs if needed)
curl -s -u "$U:$P" 127.0.0.1:8787/api/dashboard | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['nav']['points'][-1]['as_of'])"
```

- [ ] **Step 3: Restart the dashboard** (the running process holds the old code — `backend/` changes need it) and confirm in the browser that the chip appears and the number ticks.

- [ ] **Step 4: Commit**

```bash
git add README.md .env.example
git commit -m "docs: document live delayed prices"
```
