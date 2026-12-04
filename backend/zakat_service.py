"""Orchestrates Zakat calculation, SQLite caching, and background Yahoo fetches."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import zakat
from .config import Settings
from .models import Position
from .providers import fundamentals as fundamentals_provider
from .providers.base import ProviderError
from .service import DashboardService
from .store import SnapshotStore

FUNDAMENTALS_TTL = timedelta(days=7)
FUNDAMENTALS_ERROR_TTL = timedelta(hours=12)
NISAB_TTL = timedelta(hours=6)


def _parse_iso(stamp: str | None) -> datetime | None:
    if not stamp or not isinstance(stamp, str):
        return None
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class ZakatService:
    """Computes portfolio Zakat using cached balance sheets + Nisab prices."""

    def __init__(
        self,
        settings: Settings,
        store: SnapshotStore,
        dashboard_service: DashboardService,
        scorecard_items: Callable[[], dict[str, dict[str, Any]]] | None = None,
        *,
        fetch_fundamentals: Callable[..., dict[str, Any]] | None = None,
        fetch_nisab: Callable[..., dict[str, Any]] | None = None,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.store = store
        self.dashboard_service = dashboard_service
        self._scorecard_items = scorecard_items or (lambda: {})
        self._fetch_fundamentals = (
            fetch_fundamentals or fundamentals_provider.fetch_balance_sheet_for_position
        )
        self._fetch_nisab = fetch_nisab or fundamentals_provider.fetch_nisab_prices
        self._now = now
        self._sleep = sleep

        self._lock = threading.RLock()
        self._queue: deque[tuple[str, Position, str]] = deque()
        self._queued_symbols: set[str] = set()
        self._forced_symbols: set[str] = set()
        self._nisab_due = False
        self._nisab_forced = False
        self._nisab_base = "USD"
        self._busy = False
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ public

    def report(self, *, method_override: str | None = None) -> dict[str, Any]:
        """Return the full Zakat report immediately, queuing stale fetches."""
        dash = self.dashboard_service.latest_dashboard(allow_sync=True)
        stored_settings = self.store.get_zakat_settings()
        cfg = zakat.normalize_settings(stored_settings)
        if method_override and method_override.strip().lower() in zakat.VALID_METHODS:
            cfg["method"] = method_override.strip().lower()

        overrides = self.store.get_zakat_overrides()
        provider = str(dash.get("provider") or self.settings.provider or "").lower()
        base_ccy = str(dash.get("base_currency") or self.settings.base_currency or "USD").upper()
        positions = zakat.aggregate_positions(dash.get("positions") or [])

        if provider == "demo":
            fundamentals = {
                sym: {
                    "symbol": sym,
                    "ticker": data.get("ticker", sym),
                    "status": "ok",
                    "period_end": data.get("period_end", ""),
                    "currency": data.get("currency", "USD"),
                    "data": data,
                    "error": "",
                    "fetched_at": dash.get("fetched_at"),
                }
                for sym, data in fundamentals_provider.DEMO_FUNDAMENTALS.items()
            }
            nisab = dict(fundamentals_provider.DEMO_NISAB)
            needed_total = sum(
                1 for p in positions if zakat.requires_fundamentals(p, overrides.get(p["symbol"]))
            )
            worker_status = {"status": "idle", "done": needed_total, "total": needed_total}
        else:
            fundamentals = self.store.get_zakat_fundamentals()
            nisab = self.store.get_zakat_nisab(base_ccy)
            worker_status = self._schedule_missing(
                positions=positions,
                overrides=overrides,
                fundamentals=fundamentals,
                nisab=nisab,
                base_currency=base_ccy,
            )

        try:
            sc_items = self._scorecard_items() or {}
        except Exception:  # noqa: BLE001 - never let optional scorecard break zakat
            sc_items = {}

        return zakat.build_zakat_report(
            dash,
            settings=cfg,
            fundamentals=fundamentals,
            overrides=overrides,
            nisab=nisab,
            scorecard_items=sc_items,
            worker_status=worker_status,
        )

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.store.get_zakat_settings() or {}
        merged = {**current, **(payload or {})}
        normalized = zakat.normalize_settings(merged)
        self.store.save_zakat_settings(normalized)
        return self.report()

    def upsert_override(self, symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if not sym:
            raise ValueError("Symbol is required.")
        normalized = zakat.normalize_override(payload)
        if normalized["intent"] == "auto" and normalized["custom_ratio_pct"] is None and not normalized["notes"]:
            self.store.delete_zakat_override(sym)
        else:
            self.store.save_zakat_override(
                sym,
                intent=normalized["intent"],
                custom_ratio_pct=normalized["custom_ratio_pct"],
                notes=normalized["notes"],
            )
        return self.report()

    def delete_override(self, symbol: str) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if sym:
            self.store.delete_zakat_override(sym)
        return self.report()

    def refresh(self) -> dict[str, Any]:
        """Mark cached fundamentals and Nisab stale and start refreshing."""
        dash = self.dashboard_service.latest_dashboard(allow_sync=True)
        provider = str(dash.get("provider") or self.settings.provider or "").lower()
        if provider == "demo":
            return {"started": True, "demo": True}
        positions = zakat.aggregate_positions(dash.get("positions") or [])
        overrides = self.store.get_zakat_overrides()
        with self._lock:
            for pos in positions:
                if zakat.requires_fundamentals(pos, overrides.get(pos["symbol"])):
                    self._forced_symbols.add(pos["symbol"])
            self._nisab_forced = True
        self.report()
        return {"started": True}

    def run_pending(self) -> None:
        """Drain queued fetches synchronously (also called by worker thread)."""
        with self._lock:
            if self._busy:
                return
            self._busy = True
        self._drain()

    # --------------------------------------------------------------- worker

    def _is_fundamental_fresh(self, entry: dict[str, Any] | None, now_dt: datetime) -> bool:
        if not entry:
            return False
        stamp = _parse_iso(entry.get("fetched_at"))
        if stamp is None:
            return False
        ttl = FUNDAMENTALS_TTL if entry.get("status") == "ok" else FUNDAMENTALS_ERROR_TTL
        return (now_dt - stamp) < ttl

    def _is_nisab_fresh(self, nisab: dict[str, Any] | None, now_dt: datetime) -> bool:
        if not nisab:
            return False
        stamp = _parse_iso(nisab.get("fetched_at"))
        if stamp is None:
            return False
        return (now_dt - stamp) < NISAB_TTL

    def _schedule_missing(
        self,
        *,
        positions: list[dict[str, Any]],
        overrides: dict[str, dict[str, Any]],
        fundamentals: dict[str, dict[str, Any]],
        nisab: dict[str, Any] | None,
        base_currency: str,
    ) -> dict[str, Any]:
        now_dt = datetime.fromtimestamp(self._now(), tz=timezone.utc)
        needed = [
            p for p in positions if zakat.requires_fundamentals(p, overrides.get(p["symbol"]))
        ]
        done_count = 0
        with self._lock:
            for pos in needed:
                sym = pos["symbol"]
                entry = fundamentals.get(sym)
                forced = sym in self._forced_symbols
                # Also re-fetch if base currency changed since cached.
                ccy_mismatch = (
                    entry is not None
                    and entry.get("status") == "ok"
                    and (entry.get("data") or {}).get("base_currency") not in (None, "", base_currency)
                )
                if not forced and not ccy_mismatch and self._is_fundamental_fresh(entry, now_dt):
                    done_count += 1
                    continue
                if sym not in self._queued_symbols:
                    model_pos = Position(
                        symbol=sym,
                        description=pos.get("description", ""),
                        asset_class=pos.get("asset_class", "STK"),
                        currency=pos.get("currency", "USD"),
                        exchange=pos.get("exchange", ""),
                        security_type=pos.get("security_type", "Unclassified"),
                        quantity=pos.get("quantity", 0.0),
                        mark_price=pos.get("mark_price", 0.0),
                        market_value=pos.get("market_value", 0.0),
                    )
                    self._queue.append((sym, model_pos, base_currency))
                    self._queued_symbols.add(sym)

            if self._nisab_forced or not self._is_nisab_fresh(nisab, now_dt):
                self._nisab_due = True
                self._nisab_base = base_currency

            has_work = bool(self._queue or self._nisab_due)
            if has_work:
                self._start_worker_locked()
            status = "running" if (self._busy or has_work) else "idle"
            return {
                "status": status,
                "done": done_count,
                "total": len(needed),
            }

    def _start_worker_locked(self) -> None:
        if self._busy:
            return
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        self._busy = True
        worker = threading.Thread(
            target=self._drain, name="zakat-worker", daemon=True
        )
        self._thread = worker
        try:
            worker.start()
        except RuntimeError:  # pragma: no cover
            self._busy = False

    def _drain(self) -> None:
        try:
            with self._lock:
                do_nisab = self._nisab_due
                nisab_base = self._nisab_base
                self._nisab_due = False
                self._nisab_forced = False

            if do_nisab:
                self._fetch_and_save_nisab(nisab_base)

            first = True
            while True:
                with self._lock:
                    if not self._queue:
                        break
                    sym, pos, base_ccy = self._queue.popleft()
                    self._queued_symbols.discard(sym)
                    self._forced_symbols.discard(sym)
                if not first:
                    self._sleep(0.25)
                first = False
                self._fetch_and_save_fundamental(sym, pos, base_ccy)
        finally:
            with self._lock:
                self._busy = False

    def _iso_now(self) -> str:
        return (
            datetime.fromtimestamp(self._now(), tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
        )

    def _fetch_and_save_nisab(self, base_currency: str) -> None:
        try:
            data = self._fetch_nisab(base_currency=base_currency)
            self.store.save_zakat_nisab(
                base_currency,
                gold_oz_usd=data["gold_oz_usd"],
                silver_oz_usd=data["silver_oz_usd"],
                usd_to_base=data["usd_to_base"],
                gold_nisab=data["gold_nisab"],
                silver_nisab=data["silver_nisab"],
                fetched_at=self._iso_now(),
            )
        except Exception:  # noqa: BLE001 - Nisab unavailable is non-fatal
            pass

    def _fetch_and_save_fundamental(
        self, symbol: str, pos: Position, base_currency: str
    ) -> None:
        stamp = self._iso_now()
        try:
            data = self._fetch_fundamentals(pos, base_currency=base_currency)
            self.store.save_zakat_fundamental(
                symbol,
                ticker=str(data.get("ticker") or symbol),
                status="ok",
                period_end=str(data.get("period_end") or ""),
                currency=str(data.get("currency") or ""),
                payload=data,
                error="",
                fetched_at=stamp,
            )
        except ProviderError as exc:
            self.store.save_zakat_fundamental(
                symbol,
                ticker="",
                status="error",
                period_end="",
                currency="",
                payload={},
                error=str(exc),
                fetched_at=stamp,
            )
        except Exception as exc:  # noqa: BLE001
            self.store.save_zakat_fundamental(
                symbol,
                ticker="",
                status="error",
                period_end="",
                currency="",
                payload={},
                error=str(exc),
                fetched_at=stamp,
            )
