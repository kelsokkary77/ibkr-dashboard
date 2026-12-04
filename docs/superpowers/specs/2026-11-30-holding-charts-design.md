# Holding Charts Tab — Design

Date: 2026-11-30
Status: approved

## Intent and why

The owner wants a dedicated place in the IBKR Portfolio Dashboard to check the price chart of any stock or ETF in their portfolio (currently 38 holdings across USD, EUR, and GBP). When opening a chart, they want to see:
1. Where their **average bought price** sits relative to current and historical price action.
2. **How long** they have held the position (and when they bought/sold).
3. Enough technical context on the chart to judge whether it is a good time to **add or sell**.

Today the app has two tabs (`Portfolio` and `Zakat`). Clicking a holding in `Portfolio → Open positions` opens a summary popup with position numbers and Stock Scorecard data, but no price chart.

## Approaches considered

1. **Dedicated `Charts` tab + one-click jump from Portfolio (chosen).** Full-width workspace for candlesticks, volume, RSI, and fast switching across holdings, while staying one click away from Open Positions. Trade-off: adds a third tab to the top nav.
2. **Expanded holding detail popup (no new tab).** Keeps nav to two tabs, but cramped vertically for candlesticks + volume + RSI + trade history and clunkier for scanning many holdings sequentially.
3. **Inline collapsible chart card on Portfolio tab.** Avoids tab switching, but adds heavy vertical weight to an already long Portfolio page and separates the chart from the positions table while scrolling.

The owner chose Approach 1.

## Goals & user experience

- **Navigation:** Dedicated **Charts** tab (`Portfolio` | `Charts` | `Zakat`, URL hash `#charts` / `#charts/<SYMBOL>`, persisted in `ibkr.activeTab`) with a searchable, sortable holding sidebar so the owner can browse all holdings quickly (mouse click or `ArrowUp`/`ArrowDown` keyboard navigation).
- **One-click jump from Portfolio:**
  - A prominent **"View chart →"** button inside the existing holding detail popup (`openHoldingDrilldown`).
  - A subtle chart icon button on each row in **Open positions** that jumps straight to that holding in the **Charts** tab (while keeping clicking the ticker symbol itself opening the existing holding popup so the Scorecard inspection workflow stays intact).
- **Full-width interactive candlestick chart** (with quick toggle to **Line** chart), rendered natively using HiDPI Canvas 2D with zero CDN / external libraries, honoring the dashboard's `auto`/`light`/`dark` CSS tokens.
- **Position overlays directly on the price scale:**
  - **Average buy price line:** Horizontal dashed line at IBKR `cost_basis_price` (in the security's trading currency) with a right-axis badge (`Avg $715.54`). When `cost_basis_price` is far outside the visible candle/SMA range (> 15% beyond span), keep the candles un-squished and pin an off-range edge pill (`↓ Avg <price> (<signedPct>)` or `↑ Avg <price> (<signedPct>)`) at the bottom/top edge.
  - **Buy / Sell trade markers:** Plotted on trade dates from synced IBKR trades (`▲` below candle low for BUY, `▼` above candle high for SELL), split-adjusted to align with Yahoo trading candles, aggregated per `(date, side)` with total quantity and weighted-average fill price, shown in the crosshair readout.
- **Position context header** above the chart:
  - Symbol, description, exchange & currency badge, current price (using live delayed price when warm, else synced `mark_price`), and selected-range `%` return.
  - Avg buy price & `%` distance, **Held since / duration** (honest about Flex window limits and handling close-and-rebuy), Shares, Market value, Unrealized P&L (in base currency), and Stock Scorecard verdict chip (when available).
- **Technical indicators & controls:**
  - Timeframes: `1M`, `3M`, `6M` (default), `YTD`, `1Y`, `2Y`, `5Y`.
  - Chart mode: `Candles` (default) | `Line`.
  - Toggleable overlays/sub-panes (persisted in `localStorage`): `Volume` (on by default), `SMA 50` (on by default), `SMA 200` (on by default), `RSI 14` (off by default, renders a dedicated sub-pane with 30/70 reference lines).
  - Moving averages and RSI are computed across the full ~5Y daily history *before* slicing to the visible timeframe, so there is no warm-up gap at the left edge of `6M` or `1Y`.
  - On `5Y` in candlestick mode, daily bars auto-aggregate into weekly OHLCV candles (labeled `Weekly`); `1M`–`2Y` stay daily.
  - Interactive crosshair with OHLCV + indicator readout bar, plus mousewheel zoom and drag pan (with a `Reset zoom` button when zoomed/panned).
- **Trade history table** below the chart listing synced IBKR fills for that holding (Date, Side, Qty, Fill price — with split-adjusted price noted when applicable — Proceeds, Commission, Realized P&L), with a calm empty note when all shares predate the Flex window.

## Non-goals & anti-goals

- **Non-goals:** Tickers outside current IBKR holdings; intraday (1m/5m/15m/1h) candles; manual drawing tools or order placement; third-party embeds (TradingView) or CDN libraries; changing Portfolio or Zakat calculations.
- **Anti-goals:**
  - **The SMH / currency trap:** Plotting a US listing (`SMH` ~$480) against a London ETF (`SMH.L` ~$90) or pence (`GBp`) bars against `GBP` cost basis.
  - **Dividend-adjusted mismatch:** Plotting `adjclose` instead of split-adjusted trading OHLC, which would misalign historical candles with IBKR `cost_basis_price` and trade fill prices.
  - **False holding duration:** Reporting a pre-window holding as newly opened just because shares were added in-window, or misclassifying a close-and-rebuy (`TSM`) as pre-window.
  - **Slowing down Portfolio load:** Chart OHLCV loads lazily only when the Charts tab is opened, one selected holding at a time.
  - **Stale ES module caching in Safari:** Every new JS module participates in `backend/main.py`'s `?v={{ASSET_VERSION}}` import rewriting.

## Decisions made

- **Stock splits (`KXIAY`, `SNDK`):** Fetch `events=splits` alongside daily OHLCV. Adjust chart markers and holding-period running quantities using cumulative split ratios after each trade date, while keeping raw broker fills visible in the trade table.
- **Y-axis scaling:** Fit visible candles and active SMAs; expand to include `avgCost` only when within 15% of the visible span, otherwise pin an edge pill so deep winners/losers keep legible candles.
- **Close-and-rebuy (`TSM`):** Reconstruct implied pre-window opening balance (`opening_qty = position.quantity - net_adj_qty`) after splits; if running balance hits `<= eps` and later buys re-open it, report `exact: true` with the re-entry date.
- **Canvas 2D engine:** Build `frontend/stock_chart.js` cleanly with HiDPI Canvas 2D and zero external dependencies.

## Backend & Data Contract

### 1. OHLCV & Splits Provider (`backend/providers/ohlcv.py`)
- Uses Yahoo Finance `https://query1.finance.yahoo.com/v8/finance/chart/{symbol}` with `interval=1d`, `events=splits`, and ~1,900 calendar days (~5Y + 200-trading-day warm-up buffer).
- Reuses strict venue-suffix resolution (`EXCHANGE_SUFFIX`, `US_EXCHANGES`, `_letter_variants`) so foreign venues never fall back to US bare tickers.
- Reads `indicators.quote[0]` (`open`, `high`, `low`, `close`, `volume`) — split-adjusted trading OHLC — and `events.splits`.
- Normalizes `GBp`/`GBX` → `GBP` (dividing OHLC by `100.0`).
- Validates currency agreement and ±50% price plausibility against `mark_price`.
- In `demo` mode, generates deterministic synthetic daily OHLCV bars anchored to `mark_price`.

### 2. SQLite Cache (`backend/store.py`)
- `ohlcv_history`, `ohlcv_splits`, and `ohlcv_symbol_map` tables (kept separate from `price_symbol_map`).
- 20-hour freshness TTL (`PRICE_REFRESH_HOURS`), `?refresh=true` bypass, and stale-cache fallback on network error.

### 3. Holding Period & Trade Summary (`backend/analytics.py`)
- Pure `holding_trade_summary(symbol, quantity, all_trades, splits=None, today=None)` computing split-adjusted `markers`, enriched `trades` (newest-first), and `holding_period` (`held_since`, `exact`, `held_days`, `earliest_window_date`, `last_buy_date`, `buy_count`, `sell_count`).

### 4. API Endpoint (`backend/main.py`, `backend/service.py`)
- `GET /api/holdings/{symbol}/chart?refresh=false`
- Returns `404` for unknown symbols; returns `200` with `bars: []` and `warning` on Yahoo failure so position stats and trades still render.
- Rewrites `./charts_tab.js` and `./stock_chart.js` imports with `?v=<version>` in `backend/main.py`.
