"""SQLite-backed snapshot cache.

Two jobs:

1. Serve the dashboard instantly from the last sync instead of re-hitting IBKR
   on every page load (the Flex service is rate-limited, and the Client Portal
   gateway throttles ``/portfolio/accounts`` to 1 request / 5s).
2. Accumulate a NAV time series. Flex "Activity" queries give you history for
   free, but a live Client Portal pull is a point-in-time reading -- storing
   one row per day is what turns it into a chart.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

from .models import NavPoint, PortfolioSnapshot, utcnow_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider    TEXT    NOT NULL,
    account_id  TEXT    NOT NULL DEFAULT '',
    fetched_at  TEXT    NOT NULL,
    payload     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_fetched
    ON snapshots (fetched_at DESC);

CREATE TABLE IF NOT EXISTS nav_history (
    account_id  TEXT    NOT NULL DEFAULT '',
    as_of       TEXT    NOT NULL,
    nav         REAL    NOT NULL,
    cash        REAL    NOT NULL DEFAULT 0,
    securities  REAL    NOT NULL DEFAULT 0,
    source      TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, as_of)
);

CREATE TABLE IF NOT EXISTS sync_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT    NOT NULL,
    provider    TEXT    NOT NULL,
    ok          INTEGER NOT NULL,
    message     TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS benchmark_history (
    symbol      TEXT    NOT NULL,
    as_of       TEXT    NOT NULL,
    close       REAL    NOT NULL,
    fetched_at  TEXT    NOT NULL,
    PRIMARY KEY (symbol, as_of)
);

-- Daily closes for the securities actually held, keyed by the Yahoo ticker
-- they were fetched under (IBKR reports a conid, not a Yahoo ticker).
CREATE TABLE IF NOT EXISTS price_history (
    ticker      TEXT    NOT NULL,
    as_of       TEXT    NOT NULL,
    close       REAL    NOT NULL,
    fetched_at  TEXT    NOT NULL,
    PRIMARY KEY (ticker, as_of)
);

-- Which Yahoo ticker an IBKR symbol resolved to, including the times nothing
-- resolved -- without this, a delisted or unmapped holding would be re-guessed
-- on every drill-down, turning one slow chart into a slow chart every time.
CREATE TABLE IF NOT EXISTS price_symbol_map (
    symbol      TEXT    PRIMARY KEY,
    ticker      TEXT    NOT NULL DEFAULT '',
    ok          INTEGER NOT NULL DEFAULT 1,
    message     TEXT    NOT NULL DEFAULT '',
    fetched_at  TEXT    NOT NULL
);

-- Cached corporate balance sheets for Zakat look-through calculations.
CREATE TABLE IF NOT EXISTS zakat_fundamentals (
    symbol      TEXT    PRIMARY KEY,
    ticker      TEXT    NOT NULL DEFAULT '',
    status      TEXT    NOT NULL DEFAULT 'ok',
    period_end  TEXT    NOT NULL DEFAULT '',
    currency    TEXT    NOT NULL DEFAULT '',
    payload     TEXT    NOT NULL DEFAULT '{}',
    error       TEXT    NOT NULL DEFAULT '',
    fetched_at  TEXT    NOT NULL
);

-- Cached live Gold / Silver Nisab thresholds in the account's base currency.
CREATE TABLE IF NOT EXISTS zakat_nisab (
    base_currency  TEXT    PRIMARY KEY,
    gold_oz_usd    REAL    NOT NULL DEFAULT 0,
    silver_oz_usd  REAL    NOT NULL DEFAULT 0,
    usd_to_base    REAL    NOT NULL DEFAULT 1,
    gold_nisab     REAL    NOT NULL DEFAULT 0,
    silver_nisab   REAL    NOT NULL DEFAULT 0,
    fetched_at     TEXT    NOT NULL
);

-- Single-row global Zakat preferences.
CREATE TABLE IF NOT EXISTS zakat_settings (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    payload     TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

-- Per-symbol intent / custom ratio overrides.
CREATE TABLE IF NOT EXISTS zakat_overrides (
    symbol            TEXT    PRIMARY KEY,
    intent            TEXT    NOT NULL DEFAULT 'auto',
    custom_ratio_pct  REAL,
    notes             TEXT    NOT NULL DEFAULT '',
    updated_at        TEXT    NOT NULL
);

-- Daily split-adjusted OHLCV bars for portfolio holding charts.
CREATE TABLE IF NOT EXISTS ohlcv_history (
    ticker      TEXT    NOT NULL,
    as_of       TEXT    NOT NULL,
    open        REAL    NOT NULL,
    high        REAL    NOT NULL,
    low         REAL    NOT NULL,
    close       REAL    NOT NULL,
    volume      REAL    NOT NULL DEFAULT 0,
    currency    TEXT    NOT NULL DEFAULT '',
    fetched_at  TEXT    NOT NULL,
    PRIMARY KEY (ticker, as_of)
);

-- Split events returned by Yahoo Finance for aligning raw IBKR trades.
CREATE TABLE IF NOT EXISTS ohlcv_splits (
    ticker       TEXT    NOT NULL,
    as_of        TEXT    NOT NULL,
    numerator    REAL    NOT NULL,
    denominator  REAL    NOT NULL,
    ratio        REAL    NOT NULL,
    fetched_at   TEXT    NOT NULL,
    PRIMARY KEY (ticker, as_of)
);

-- Strict Yahoo ticker mapping for holding OHLCV charts (separate from
-- price_symbol_map so bare-ticker guesses never leak into holding charts).
CREATE TABLE IF NOT EXISTS ohlcv_symbol_map (
    symbol      TEXT    PRIMARY KEY,
    ticker      TEXT    NOT NULL DEFAULT '',
    currency    TEXT    NOT NULL DEFAULT '',
    ok          INTEGER NOT NULL DEFAULT 1,
    message     TEXT    NOT NULL DEFAULT '',
    fetched_at  TEXT    NOT NULL
);
"""


class SnapshotStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------------ writes

    def save_snapshot(self, snapshot: PortfolioSnapshot) -> int:
        payload = json.dumps(snapshot.to_dict(), separators=(",", ":"))
        account_id = snapshot.summary.account_id or ""
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO snapshots (provider, account_id, fetched_at, payload)"
                " VALUES (?, ?, ?, ?)",
                (snapshot.provider, account_id, snapshot.fetched_at, payload),
            )
            snapshot_id = int(cur.lastrowid or 0)

        points = list(snapshot.nav_history)
        if not points and snapshot.summary.net_liquidation:
            # A live provider has no history of its own -- record today's value.
            points = [
                NavPoint(
                    as_of=snapshot.fetched_at,
                    nav=snapshot.summary.net_liquidation,
                    cash=snapshot.summary.total_cash,
                    securities=snapshot.summary.securities_gross_value,
                )
            ]
        self.record_nav(points, account_id=account_id, source=snapshot.provider)
        return snapshot_id

    def record_nav(
        self, points: list[NavPoint], account_id: str = "", source: str = ""
    ) -> int:
        if not points:
            return 0
        rows = [
            (account_id, p.as_of, p.nav, p.cash, p.securities, source)
            for p in points
            if p.nav
        ]
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO nav_history (account_id, as_of, nav, cash, securities, source)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(account_id, as_of) DO UPDATE SET"
                "   nav=excluded.nav, cash=excluded.cash,"
                "   securities=excluded.securities, source=excluded.source",
                rows,
            )
        return len(rows)

    def save_benchmark_series(self, symbol: str, points: list[dict]) -> int:
        if not points:
            return 0
        fetched_at = utcnow_iso()
        rows = [(symbol, p["as_of"], p["close"], fetched_at) for p in points]
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO benchmark_history (symbol, as_of, close, fetched_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(symbol, as_of) DO UPDATE SET"
                "   close=excluded.close, fetched_at=excluded.fetched_at",
                rows,
            )
        return len(rows)

    def save_price_series(self, ticker: str, points: list[dict]) -> int:
        if not points:
            return 0
        fetched_at = utcnow_iso()
        rows = [(ticker, p["as_of"], p["close"], fetched_at) for p in points]
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO price_history (ticker, as_of, close, fetched_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(ticker, as_of) DO UPDATE SET"
                "   close=excluded.close, fetched_at=excluded.fetched_at",
                rows,
            )
        return len(rows)

    def save_price_symbol(
        self, symbol: str, ticker: str = "", ok: bool = True, message: str = ""
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO price_symbol_map (symbol, ticker, ok, message, fetched_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(symbol) DO UPDATE SET"
                "   ticker=excluded.ticker, ok=excluded.ok,"
                "   message=excluded.message, fetched_at=excluded.fetched_at",
                (symbol, ticker, 1 if ok else 0, message[:500], utcnow_iso()),
            )

    def log_sync(self, provider: str, ok: bool, message: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sync_log (started_at, provider, ok, message)"
                " VALUES (?, ?, ?, ?)",
                (utcnow_iso(), provider, 1 if ok else 0, message[:2000]),
            )

    def prune(self, keep: int = 200) -> int:
        """Keep only the most recent ``keep`` snapshots; NAV history is kept."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM snapshots WHERE id NOT IN"
                " (SELECT id FROM snapshots ORDER BY id DESC LIMIT ?)",
                (keep,),
            )
            return cur.rowcount or 0

    # ------------------------------------------------------------------- reads

    def latest_snapshot(self) -> PortfolioSnapshot | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT payload FROM snapshots ORDER BY id DESC LIMIT 1"
            )
        ) as cur:
            row = cur.fetchone()
        if not row:
            return None
        return PortfolioSnapshot.from_dict(json.loads(row["payload"]))

    def nav_series(self, account_id: str | None = None) -> list[NavPoint]:
        sql = "SELECT as_of, nav, cash, securities FROM nav_history"
        params: tuple[Any, ...] = ()
        if account_id is not None:
            sql += " WHERE account_id = ?"
            params = (account_id,)
        sql += " ORDER BY as_of ASC"
        with self._connect() as conn, closing(conn.execute(sql, params)) as cur:
            return [
                NavPoint(
                    as_of=r["as_of"],
                    nav=r["nav"],
                    cash=r["cash"],
                    securities=r["securities"],
                )
                for r in cur.fetchall()
            ]

    def benchmark_series(self, symbol: str) -> list[dict]:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT as_of, close FROM benchmark_history"
                " WHERE symbol = ? ORDER BY as_of ASC",
                (symbol,),
            )
        ) as cur:
            return [{"as_of": r["as_of"], "close": r["close"]} for r in cur.fetchall()]

    def benchmark_earliest(self, symbol: str) -> str | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT MIN(as_of) AS earliest FROM benchmark_history WHERE symbol = ?",
                (symbol,),
            )
        ) as cur:
            row = cur.fetchone()
        return row["earliest"] if row and row["earliest"] else None

    def benchmark_last_fetched(self, symbol: str) -> str | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT MAX(fetched_at) AS latest FROM benchmark_history WHERE symbol = ?",
                (symbol,),
            )
        ) as cur:
            row = cur.fetchone()
        return row["latest"] if row and row["latest"] else None

    def price_series(self, ticker: str) -> list[dict]:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT as_of, close FROM price_history"
                " WHERE ticker = ? ORDER BY as_of ASC",
                (ticker,),
            )
        ) as cur:
            return [{"as_of": r["as_of"], "close": r["close"]} for r in cur.fetchall()]

    def price_earliest(self, ticker: str) -> str | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT MIN(as_of) AS earliest FROM price_history WHERE ticker = ?",
                (ticker,),
            )
        ) as cur:
            row = cur.fetchone()
        return row["earliest"] if row and row["earliest"] else None

    def price_last_fetched(self, ticker: str) -> str | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT MAX(fetched_at) AS latest FROM price_history WHERE ticker = ?",
                (ticker,),
            )
        ) as cur:
            row = cur.fetchone()
        return row["latest"] if row and row["latest"] else None

    def price_symbol(self, symbol: str) -> dict[str, Any] | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT symbol, ticker, ok, message, fetched_at FROM price_symbol_map"
                " WHERE symbol = ?",
                (symbol,),
            )
        ) as cur:
            row = cur.fetchone()
        return dict(row) if row else None

    def last_sync(self) -> dict[str, Any] | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT started_at, provider, ok, message FROM sync_log"
                " ORDER BY id DESC LIMIT 1"
            )
        ) as cur:
            row = cur.fetchone()
        return dict(row) if row else None

    def counts(self) -> dict[str, int]:
        with self._connect() as conn:
            return {
                "snapshots": conn.execute(
                    "SELECT COUNT(*) FROM snapshots"
                ).fetchone()[0],
                "nav_points": conn.execute(
                    "SELECT COUNT(*) FROM nav_history"
                ).fetchone()[0],
            }

    # ------------------------------------------------------------------- zakat

    def save_zakat_fundamental(
        self,
        symbol: str,
        *,
        ticker: str = "",
        status: str = "ok",
        period_end: str = "",
        currency: str = "",
        payload: dict[str, Any] | None = None,
        error: str = "",
        fetched_at: str | None = None,
    ) -> None:
        sym = symbol.strip().upper()
        stamp = fetched_at or utcnow_iso()
        encoded = json.dumps(payload or {}, separators=(",", ":"))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO zakat_fundamentals"
                " (symbol, ticker, status, period_end, currency, payload, error, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(symbol) DO UPDATE SET"
                "   ticker=excluded.ticker, status=excluded.status,"
                "   period_end=excluded.period_end, currency=excluded.currency,"
                "   payload=excluded.payload, error=excluded.error,"
                "   fetched_at=excluded.fetched_at",
                (
                    sym,
                    ticker,
                    status,
                    period_end,
                    currency,
                    encoded,
                    error[:500],
                    stamp,
                ),
            )

    def get_zakat_fundamentals(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT symbol, ticker, status, period_end, currency, payload, error, fetched_at"
                " FROM zakat_fundamentals"
            )
        ) as cur:
            rows = cur.fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                data = json.loads(row["payload"]) if row["payload"] else {}
            except ValueError:
                data = {}
            out[row["symbol"]] = {
                "symbol": row["symbol"],
                "ticker": row["ticker"],
                "status": row["status"],
                "period_end": row["period_end"],
                "currency": row["currency"],
                "data": data if isinstance(data, dict) else {},
                "error": row["error"],
                "fetched_at": row["fetched_at"],
            }
        return out

    def clear_zakat_fundamentals(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM zakat_fundamentals")

    def save_zakat_nisab(
        self,
        base_currency: str,
        *,
        gold_oz_usd: float,
        silver_oz_usd: float,
        usd_to_base: float,
        gold_nisab: float,
        silver_nisab: float,
        fetched_at: str | None = None,
    ) -> None:
        ccy = base_currency.strip().upper() or "USD"
        stamp = fetched_at or utcnow_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO zakat_nisab"
                " (base_currency, gold_oz_usd, silver_oz_usd, usd_to_base, gold_nisab, silver_nisab, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(base_currency) DO UPDATE SET"
                "   gold_oz_usd=excluded.gold_oz_usd,"
                "   silver_oz_usd=excluded.silver_oz_usd,"
                "   usd_to_base=excluded.usd_to_base,"
                "   gold_nisab=excluded.gold_nisab,"
                "   silver_nisab=excluded.silver_nisab,"
                "   fetched_at=excluded.fetched_at",
                (
                    ccy,
                    float(gold_oz_usd),
                    float(silver_oz_usd),
                    float(usd_to_base),
                    float(gold_nisab),
                    float(silver_nisab),
                    stamp,
                ),
            )

    def get_zakat_nisab(self, base_currency: str) -> dict[str, Any] | None:
        ccy = base_currency.strip().upper() or "USD"
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT base_currency, gold_oz_usd, silver_oz_usd, usd_to_base,"
                " gold_nisab, silver_nisab, fetched_at"
                " FROM zakat_nisab WHERE base_currency = ?",
                (ccy,),
            )
        ) as cur:
            row = cur.fetchone()
        return dict(row) if row else None

    def get_zakat_settings(self) -> dict[str, Any] | None:
        with self._connect() as conn, closing(
            conn.execute("SELECT payload FROM zakat_settings WHERE id = 1")
        ) as cur:
            row = cur.fetchone()
        if not row or not row["payload"]:
            return None
        try:
            data = json.loads(row["payload"])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def save_zakat_settings(self, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, separators=(",", ":"))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO zakat_settings (id, payload, updated_at)"
                " VALUES (1, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET"
                "   payload=excluded.payload, updated_at=excluded.updated_at",
                (encoded, utcnow_iso()),
            )

    def get_zakat_overrides(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT symbol, intent, custom_ratio_pct, notes, updated_at"
                " FROM zakat_overrides"
            )
        ) as cur:
            rows = cur.fetchall()
        return {
            row["symbol"]: {
                "symbol": row["symbol"],
                "intent": row["intent"],
                "custom_ratio_pct": row["custom_ratio_pct"],
                "notes": row["notes"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        }

    def save_zakat_override(
        self,
        symbol: str,
        *,
        intent: str,
        custom_ratio_pct: float | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        stamp = utcnow_iso()
        clean_notes = notes.strip()[:500]
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO zakat_overrides"
                " (symbol, intent, custom_ratio_pct, notes, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(symbol) DO UPDATE SET"
                "   intent=excluded.intent,"
                "   custom_ratio_pct=excluded.custom_ratio_pct,"
                "   notes=excluded.notes,"
                "   updated_at=excluded.updated_at",
                (sym, intent, custom_ratio_pct, clean_notes, stamp),
            )
        return {
            "symbol": sym,
            "intent": intent,
            "custom_ratio_pct": custom_ratio_pct,
            "notes": clean_notes,
            "updated_at": stamp,
        }

    def delete_zakat_override(self, symbol: str) -> None:
        sym = symbol.strip().upper()
        with self._connect() as conn:
            conn.execute("DELETE FROM zakat_overrides WHERE symbol = ?", (sym,))

    # ----------------------------------------------------------------- ohlcv

    def save_ohlcv_series(
        self,
        ticker: str,
        bars: list[dict],
        currency: str = "",
        fetched_at: str | None = None,
    ) -> int:
        if not bars:
            return 0
        stamp = fetched_at or utcnow_iso()
        ccy = currency.strip().upper()
        rows = [
            (
                ticker,
                b["as_of"],
                float(b["open"]),
                float(b["high"]),
                float(b["low"]),
                float(b["close"]),
                float(b.get("volume") or 0.0),
                ccy,
                stamp,
            )
            for b in bars
        ]
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO ohlcv_history"
                " (ticker, as_of, open, high, low, close, volume, currency, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(ticker, as_of) DO UPDATE SET"
                "   open=excluded.open, high=excluded.high, low=excluded.low,"
                "   close=excluded.close, volume=excluded.volume,"
                "   currency=excluded.currency, fetched_at=excluded.fetched_at",
                rows,
            )
        return len(rows)

    def ohlcv_series(self, ticker: str) -> list[dict]:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT as_of, open, high, low, close, volume FROM ohlcv_history"
                " WHERE ticker = ? ORDER BY as_of ASC",
                (ticker,),
            )
        ) as cur:
            return [
                {
                    "as_of": r["as_of"],
                    "open": r["open"],
                    "high": r["high"],
                    "low": r["low"],
                    "close": r["close"],
                    "volume": r["volume"],
                }
                for r in cur.fetchall()
            ]

    def ohlcv_earliest(self, ticker: str) -> str | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT MIN(as_of) AS earliest FROM ohlcv_history WHERE ticker = ?",
                (ticker,),
            )
        ) as cur:
            row = cur.fetchone()
        return row["earliest"] if row and row["earliest"] else None

    def ohlcv_last_fetched(self, ticker: str) -> str | None:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT MAX(fetched_at) AS latest FROM ohlcv_history WHERE ticker = ?",
                (ticker,),
            )
        ) as cur:
            row = cur.fetchone()
        return row["latest"] if row and row["latest"] else None

    def save_ohlcv_splits(
        self,
        ticker: str,
        splits: list[dict],
        fetched_at: str | None = None,
    ) -> None:
        stamp = fetched_at or utcnow_iso()
        rows = [
            (
                ticker,
                s["as_of"],
                float(s["numerator"]),
                float(s["denominator"]),
                float(s["ratio"]),
                stamp,
            )
            for s in splits
        ]
        with self._connect() as conn:
            conn.execute("DELETE FROM ohlcv_splits WHERE ticker = ?", (ticker,))
            if rows:
                conn.executemany(
                    "INSERT INTO ohlcv_splits"
                    " (ticker, as_of, numerator, denominator, ratio, fetched_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )

    def ohlcv_splits(self, ticker: str) -> list[dict]:
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT as_of, numerator, denominator, ratio FROM ohlcv_splits"
                " WHERE ticker = ? ORDER BY as_of ASC",
                (ticker,),
            )
        ) as cur:
            return [
                {
                    "as_of": r["as_of"],
                    "numerator": r["numerator"],
                    "denominator": r["denominator"],
                    "ratio": r["ratio"],
                }
                for r in cur.fetchall()
            ]

    def save_ohlcv_symbol(
        self,
        symbol: str,
        ticker: str = "",
        *,
        currency: str = "",
        ok: bool = True,
        message: str = "",
        fetched_at: str | None = None,
    ) -> None:
        sym = symbol.strip().upper()
        stamp = fetched_at or utcnow_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO ohlcv_symbol_map"
                " (symbol, ticker, currency, ok, message, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(symbol) DO UPDATE SET"
                "   ticker=excluded.ticker, currency=excluded.currency,"
                "   ok=excluded.ok, message=excluded.message,"
                "   fetched_at=excluded.fetched_at",
                (
                    sym,
                    ticker,
                    currency.strip().upper(),
                    1 if ok else 0,
                    message[:500],
                    stamp,
                ),
            )

    def ohlcv_symbol(self, symbol: str) -> dict[str, Any] | None:
        sym = symbol.strip().upper()
        with self._connect() as conn, closing(
            conn.execute(
                "SELECT symbol, ticker, currency, ok, message, fetched_at"
                " FROM ohlcv_symbol_map WHERE symbol = ?",
                (sym,),
            )
        ) as cur:
            row = cur.fetchone()
        return dict(row) if row else None
