# Holding Charts Tab Implementation Plan

**Goal:** Add a dedicated **Charts** tab (plus one-click jump links from **Portfolio**) to inspect any portfolio holding's candlestick/line chart with volume, SMA 50/200, RSI 14, IBKR average buy price overlay, split-adjusted buy/sell markers, holding duration, and trade history.

**Spec:** [2026-11-30-holding-charts-design.md](../specs/2026-11-30-holding-charts-design.md)

## Tasks
- [x] Save design spec and plan docs (`docs/superpowers/specs/2026-11-30-holding-charts-design.md`, `docs/superpowers/plans/2026-11-30-holding-charts.md`)
- [x] Implement OHLCV & splits provider (`backend/providers/ohlcv.py`) and unit tests (`tests/test_ohlcv.py`)
- [x] Add SQLite OHLCV, splits, and symbol-map storage (`backend/store.py`) and tests (`tests/test_store.py`)
- [x] Implement split-adjusted `holding_trade_summary` (`backend/analytics.py`) and tests (`tests/test_analytics.py`)
- [x] Add `DashboardService.holding_chart`, `GET /api/holdings/{symbol}/chart`, and Safari `?v=` module rewriting (`backend/service.py`, `backend/main.py`, `tests/test_api.py`)
- [x] Build HiDPI Canvas 2D candlestick/indicator chart renderer (`frontend/stock_chart.js`)
- [x] Build Charts tab controller (`frontend/charts_tab.js`), integrate HTML/navigation/Portfolio jump buttons (`frontend/index.html`, `frontend/app.js`), and add styling (`frontend/styles.css`)
- [x] Run full verification (`pytest`, `node --check`, read-only DB copy sanity check)
