"""Sync orchestration: provider -> store -> dashboard payload."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from . import analytics
from . import live_prices as live_provider
from .config import Settings
from .models import PortfolioSnapshot, Position, utcnow_iso
from .providers import ProviderError, get_provider
from .providers import benchmarks as benchmarks_provider
from .providers import ohlcv as ohlcv_provider
from .providers import prices as prices_provider
from .store import SnapshotStore

# Daily-close data doesn't change intraday -- refetching more than once a day
# would just be hammering a free, keyless source for the same numbers.
BENCHMARK_REFRESH_HOURS = 20
PRICE_REFRESH_HOURS = 20

# One fetch covers every range the drill-down offers (its longest is 2Y), so
# switching range re-reads SQLite instead of hitting the network again.
PRICE_HISTORY_DAYS = 800

# ~5Y of daily bars plus a 200-trading-day warm-up buffer for SMA 200.
OHLCV_HISTORY_DAYS = 1900

# A group can hold dozens of names; fetching them one at a time would make the
# chart take half a minute to appear. The source is a plain GET, so a small
# pool is enough to turn that into a second or two without hammering it.
PRICE_FETCH_WORKERS = 6

# Quotes are small, independent GETs; the same small pool that keeps the price
# history quick is more than enough for 38 tickers.
LIVE_FETCH_WORKERS = 6
# Yahoo usually answers in a few hundred milliseconds. These bounds exist so a
# wedged feed costs seconds, never the two minutes that 38 tickers at a 15 s
# timeout would: the page would rather show the statement's numbers.
LIVE_QUOTE_TIMEOUT = 6.0
LIVE_BUILD_DEADLINE_SECONDS = 25.0
# How long a second tab waits for the first tab's revaluation before it builds
# its own, so two callers never fetch the same 38 quotes side by side.
LIVE_BUILD_WAIT_SECONDS = 25.0


def _yahoo_get(url: str) -> dict[str, Any]:
    """One GET against Yahoo's public chart endpoint."""
    response = httpx.get(
        url,
        headers=prices_provider._HEADERS,
        timeout=httpx.Timeout(LIVE_QUOTE_TIMEOUT, connect=4.0),
        follow_redirects=True,
    )
    response.raise_for_status()
    return response.json()


class DashboardService:
    def __init__(self, settings: Settings, store: SnapshotStore | None = None) -> None:
        self.settings = settings
        self.store = store or SnapshotStore(settings.db_path)
        # One sync at a time: IBKR rate-limits, and concurrent syncs would race
        # on the same NAV rows.
        self._sync_lock = threading.Lock()
        # The revaluation is expensive (one request per holding) and several
        # tabs poll it, so the result is shared until it goes stale.
        self._live_lock = threading.Lock()
        self._live_cache: dict[str, Any] | None = None
        # Set while a revaluation is being built, so concurrent pollers share
        # one build instead of each paying for 38 quotes.
        self._live_building: threading.Event | None = None
        self._live_cache_at: datetime | None = None
        self._live_cache_stamp: str | None = None

    # ------------------------------------------------------------------- sync

    def sync(self, provider_name: str | None = None) -> PortfolioSnapshot:
        if not self._sync_lock.acquire(blocking=False):
            raise ProviderError("A sync is already running. Try again in a moment.")
        try:
            provider = get_provider(self.settings, provider_name)
            try:
                snapshot = provider.fetch()
            except ProviderError as exc:
                self.store.log_sync(provider.name, ok=False, message=str(exc))
                raise
            except Exception as exc:  # noqa: BLE001 - surface anything as a clean error
                message = f"Unexpected error while syncing: {exc!r}"
                self.store.log_sync(provider.name, ok=False, message=message)
                raise ProviderError(message) from exc

            self.store.save_snapshot(snapshot)
            # New quantities and cash must never be shown against old prices.
            self.invalidate_live()
            self.store.prune()
            self.store.log_sync(
                provider.name,
                ok=True,
                message=(
                    f"{len(snapshot.positions)} positions, "
                    f"{len(snapshot.nav_history)} NAV rows"
                ),
            )
            return snapshot
        finally:
            self._sync_lock.release()

    # ------------------------------------------------------------------ reads

    def current_snapshot(self, allow_sync: bool = True) -> PortfolioSnapshot:
        snapshot = self.store.latest_snapshot()
        if snapshot is None and allow_sync:
            snapshot = self.sync()
        if snapshot is None:
            raise ProviderError("No data cached yet. Run a sync first.")
        return snapshot

    def dashboard(self, allow_sync: bool = True) -> dict[str, Any]:
        snapshot = self.current_snapshot(allow_sync=allow_sync)
        return self._decorate(
            analytics.build_dashboard(snapshot, nav_points=self._nav_points(snapshot)),
            snapshot,
        )

    def latest_dashboard(self, allow_sync: bool = True) -> dict[str, Any]:
        """Return the live-revalued dashboard when warm, else the settled one."""
        snapshot = self.current_snapshot(allow_sync=allow_sync)
        with self._live_lock:
            cached = self._live_cache
            if (
                cached is not None
                and cached.get("enabled")
                and isinstance(cached.get("dashboard"), dict)
                and self._live_cache_stamp == snapshot.fetched_at
            ):
                return cached["dashboard"]
        return self._decorate(
            analytics.build_dashboard(snapshot, nav_points=self._nav_points(snapshot)),
            snapshot,
        )

    def _nav_points(self, snapshot: PortfolioSnapshot) -> list[Any]:
        """The accumulated series, which spans more than one sync."""
        account_id = snapshot.summary.account_id or ""
        stored = self.store.nav_series(account_id=account_id)
        if len(stored) < len(snapshot.nav_history):
            stored = snapshot.nav_history
        return stored

    def _decorate(
        self, payload: dict[str, Any], snapshot: PortfolioSnapshot
    ) -> dict[str, Any]:
        """The extras every dashboard-shaped payload carries."""
        payload["base_currency"] = (
            snapshot.summary.base_currency or self.settings.base_currency
        )
        payload["total_deposited"] = self.settings.total_deposited
        payload["last_sync"] = self.store.last_sync()
        payload["storage"] = self.store.counts()
        return payload

    # ------------------------------------------------------------ live prices

    def invalidate_live(self) -> None:
        """Forget the cached revaluation; the next poll rebuilds it."""
        with self._live_lock:
            self._live_cache = None
            self._live_cache_at = None
            self._live_cache_stamp = None

    def live(self, fetch_json: Callable[[str], dict] | None = None) -> dict[str, Any]:
        """Mark the synced book at delayed prices, for the page to poll.

        Disabled for the demo provider (and when switched off), so the sample
        page never mixes invented holdings with real quotes.
        """
        disabled: dict[str, Any] = {
            "enabled": False,
            "live": None,
            "dashboard": None,
        }
        if not self.settings.live_prices or self.settings.provider == "demo":
            return disabled
        snapshot = self.store.latest_snapshot()
        if snapshot is None or snapshot.provider == "demo":
            return disabled

        now = datetime.now(timezone.utc)
        ttl = max(15, int(self.settings.live_refresh_seconds))
        for _ in range(2):
            with self._live_lock:
                cached = self._live_cache
                if (
                    cached is not None
                    and self._live_cache_stamp == snapshot.fetched_at
                    and self._live_cache_at is not None
                    and (now - self._live_cache_at).total_seconds() < ttl
                ):
                    return cached
                owner = self._live_building is None
                building = self._live_building
                if owner:
                    building = threading.Event()
                    self._live_building = building
            if owner:
                break
            # Another tab is already paying for this. Wait for its answer, then
            # take the cache (or build here if that attempt failed).
            assert building is not None
            building.wait(timeout=LIVE_BUILD_WAIT_SECONDS)

        try:
            # Built outside the lock: a slow feed must never stall a sync or a
            # second poller behind a held mutex.
            payload = self._build_live(snapshot, fetch_json, now)
        except Exception as exc:  # noqa: BLE001 - the poller must not 500
            assert building is not None
            with self._live_lock:
                self._live_building = None
            building.set()
            return {
                "enabled": False,
                "live": None,
                "dashboard": None,
                "warning": str(exc),
            }

        with self._live_lock:
            self._live_cache = payload
            self._live_cache_at = now
            self._live_cache_stamp = snapshot.fetched_at
            self._live_building = None
        building.set()
        return payload

    def _build_live(
        self,
        snapshot: PortfolioSnapshot,
        fetch_json: Callable[[str], dict] | None,
        now: datetime,
    ) -> dict[str, Any]:
        get_json = fetch_json or _yahoo_get
        base = str(
            snapshot.summary.base_currency or self.settings.base_currency or "USD"
        ).upper()

        quotes: dict[str, live_provider.Quote] = {}
        failures: list[dict] = []
        deadline = time.monotonic() + LIVE_BUILD_DEADLINE_SECONDS
        if snapshot.positions:
            workers = max(1, min(LIVE_FETCH_WORKERS, len(snapshot.positions)))

            def quote_one(position: Position) -> live_provider.Quote:
                if time.monotonic() > deadline:
                    raise live_provider.QuoteError("timed out")
                return live_provider.fetch_quote(position, get_json)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(quote_one, position): position
                    for position in snapshot.positions
                }
                for future in as_completed(futures):
                    position = futures[future]
                    try:
                        quotes[position.symbol] = future.result()
                    except Exception as exc:  # noqa: BLE001 - one bad ticker
                        failures.append(
                            {"symbol": position.symbol, "reason": str(exc)}
                        )

        currencies = {quote.currency for quote in quotes.values()}
        fx = (
            live_provider.fetch_fx(currencies, base, get_json) if currencies else {}
        )
        points = self._nav_points(snapshot)
        last_close = points[-1] if points else None
        valuation = live_provider.revalue(
            snapshot, quotes, fx, last_close, now, base=base
        )

        revalued = self._revalued_snapshot(snapshot, valuation)
        # The hero's change line is "since the last close", so it moves with
        # the live NAV instead of repeating the statement's own day change.
        revalued.summary.day_change = valuation.change_since_last_close
        revalued.summary.day_change_pct = (
            valuation.change_since_last_close / abs(last_close.nav) * 100.0
            if last_close and last_close.nav
            else 0.0
        )
        payload = self._decorate(
            analytics.build_dashboard(revalued, nav_points=points), snapshot
        )

        # Revalue reports every position it could not price; the fetch loop's
        # version of the reason is the more useful one (it names the ticker).
        missing = {row["symbol"]: row for row in valuation.missing}
        for failure in failures:
            missing[failure["symbol"]] = failure

        return {
            "enabled": True,
            "live": {
                "as_of": now.isoformat(timespec="seconds"),
                "delayed": True,
                "refresh_seconds": int(self.settings.live_refresh_seconds),
                "market": valuation.market,
                "snapshot": {
                    "fetched_at": snapshot.fetched_at,
                    "as_of": last_close.as_of if last_close else None,
                    "provider": snapshot.provider,
                },
                "fx": fx,
                "totals": {
                    "securities": valuation.securities,
                    "cash": valuation.cash,
                    "nav": valuation.nav,
                    "change_since_last_close": valuation.change_since_last_close,
                },
                "last_close": (
                    {"as_of": last_close.as_of, "nav": last_close.nav}
                    if last_close
                    else None
                ),
                "quotes": [
                    {
                        "symbol": quote.symbol,
                        "ticker": quote.ticker,
                        "price": quote.price,
                        "currency": quote.currency,
                        "quote_time": quote.quote_time,
                        "stale": quote.stale,
                    }
                    for quote in quotes.values()
                ],
                "positions": valuation.positions,
                "missing": list(missing.values()),
                "warnings": [],
            },
            "dashboard": payload,
        }

    def _revalued_snapshot(
        self, snapshot: PortfolioSnapshot, valuation: live_provider.LiveValuation
    ) -> PortfolioSnapshot:
        """A copy of the book with live values, for ``build_dashboard``.

        Everything the page derives from positions (weights, winners, the
        allocation donut) is then computed from the same live book the hero
        shows, instead of two vintages of the same account.
        """
        live = deepcopy(snapshot)
        values = {row["symbol"]: row for row in valuation.positions}
        for position in live.positions:
            row = values.get(position.symbol)
            if not row:
                continue
            position.market_value = float(row["market_value"])
            position.mark_price = float(row["price"])
            position.unrealized_pnl = position.market_value - position.cost_basis
        live.summary.net_liquidation = valuation.nav
        live.summary.securities_gross_value = valuation.securities
        live.summary.total_cash = valuation.cash
        # The hero prints this next to live weights and a live positions table,
        # so it has to be the live sum of the rows, not the statement's.
        live.summary.unrealized_pnl = sum(
            float(p.unrealized_pnl or 0.0) for p in live.positions
        )
        return live

    # --------------------------------------------------------------- benchmarks

    def benchmarks(
        self,
        symbols: list[str] | None = None,
        force: bool = False,
        fetch_fn: Callable[[str, int], list[dict]] | None = None,
    ) -> dict[str, Any]:
        """S&P 500 / Nasdaq daily closes for the NAV chart's comparison
        overlay, cached in SQLite and refetched at most once a day (or when
        the cached history doesn't reach back far enough for what's asked).

        fetch_fn defaults to the real network fetch, looked up on the module
        rather than bound as a default argument, so tests can monkeypatch
        backend.providers.benchmarks.fetch_benchmark_series and have it take
        effect on every call site, not just ones that pass fetch_fn directly.
        """
        fetch = fetch_fn or benchmarks_provider.fetch_benchmark_series
        wanted = [s for s in (symbols or benchmarks_provider.BENCHMARKS) if s in benchmarks_provider.BENCHMARKS]
        days_needed = self._benchmark_days_needed()

        series: dict[str, list[dict]] = {}
        warnings: list[str] = []
        for symbol in wanted:
            if force or self._benchmark_needs_refresh(symbol, days_needed):
                try:
                    points = fetch(symbol, days_needed)
                    self.store.save_benchmark_series(symbol, points)
                except ProviderError as exc:
                    warnings.append(str(exc))
            series[symbol] = self.store.benchmark_series(symbol)

        return {"series": series, "warnings": warnings}

    def _benchmark_days_needed(self) -> int:
        """At least enough to cover every NAV point on record, so the "All"
        time range has something to compare against too."""
        nav_points = self.store.nav_series()
        if not nav_points:
            return 800
        earliest = min(p.as_of for p in nav_points)
        try:
            span = (date.today() - date.fromisoformat(earliest)).days + 5
        except ValueError:
            return 800
        return max(span, 30)

    def _benchmark_needs_refresh(self, symbol: str, days_needed: int) -> bool:
        last_fetched = self.store.benchmark_last_fetched(symbol)
        if not last_fetched:
            return True
        try:
            fetched_at = datetime.fromisoformat(last_fetched)
        except ValueError:
            return True
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - fetched_at > timedelta(hours=BENCHMARK_REFRESH_HOURS):
            return True

        earliest = self.store.benchmark_earliest(symbol)
        if not earliest:
            return True
        needed_from = (date.today() - timedelta(days=days_needed)).isoformat()
        return earliest > needed_from

    # ---------------------------------------------------- group performance

    def allocation_series(
        self,
        dim: str,
        key: str,
        days: int = 183,
        fetch_fn: Callable[[str, int], list[dict]] | None = None,
    ) -> dict[str, Any]:
        """How one allocation group's holdings moved over time.

        Prices are cached per Yahoo ticker and refetched at most once a day, so
        the first click on a subcategory pays for the network and every later
        range switch, and every later visit, reads SQLite. ``fetch_fn`` is
        looked up on the module rather than bound as a default argument so
        tests can monkeypatch the real network call out of the way.
        """
        if dim not in analytics.ALLOCATION_FIELDS:
            raise ProviderError(f"Unknown allocation dimension {dim!r}.")

        snapshot = self.current_snapshot(allow_sync=True)
        group = analytics.positions_in_group(snapshot.positions, dim, key)
        fetch = fetch_fn or prices_provider.fetch_daily_closes
        days_needed = max(days, PRICE_HISTORY_DAYS)

        series_by_symbol: dict[str, list[dict]] = {p.symbol: [] for p in group}
        failures: dict[str, str] = {}

        # One plan per distinct symbol: two accounts holding the same name must
        # not both pay for a fetch of it.
        plans: dict[str, list[str]] = {}
        prior: dict[str, str] = {}
        for position in group:
            if position.symbol in plans:
                continue
            mapping = self.store.price_symbol(position.symbol)
            cached = (mapping or {}).get("ticker") or ""
            prior[position.symbol] = cached
            if cached and not self._price_needs_refresh(cached, days_needed):
                series_by_symbol[position.symbol] = self.store.price_series(cached)
                continue
            if mapping and not mapping["ok"] and self._recent(
                mapping["fetched_at"], PRICE_REFRESH_HOURS
            ):
                # Nothing resolved here recently -- don't re-guess on every
                # open, that is how one slow chart becomes a slow chart daily.
                failures[position.symbol] = mapping["message"] or (
                    f"No price history found for {position.symbol}."
                )
                continue

            candidates: list[str] = []
            if cached:
                candidates.append(cached)
            for ticker in prices_provider.candidate_tickers(
                position.symbol, position.exchange, position.currency
            ):
                if ticker not in candidates:
                    candidates.append(ticker)
            plans[position.symbol] = candidates

        if plans:
            with ThreadPoolExecutor(
                max_workers=min(PRICE_FETCH_WORKERS, len(plans))
            ) as pool:
                fetched = list(
                    pool.map(
                        lambda item: self._fetch_one(item, fetch, days_needed),
                        plans.items(),
                    )
                )
            for symbol, ticker, points, error in fetched:
                if ticker and points:
                    self.store.save_price_series(ticker, points)
                    self.store.save_price_symbol(symbol, ticker, ok=True)
                    series_by_symbol[symbol] = points
                    failures.pop(symbol, None)
                else:
                    message = error or f"No price history found for {symbol}."
                    self.store.save_price_symbol(symbol, "", ok=False, message=message)
                    failures[symbol] = message
                    # A stale cache still beats no line at all.
                    stale = self.store.price_series(prior.get(symbol, ""))
                    if stale:
                        series_by_symbol[symbol] = stale

        result = analytics.value_series_for_positions(group, series_by_symbol, days=days)
        result["dim"] = dim
        result["key"] = key
        result["days"] = days
        result["caveat"] = (
            f"{result['covered']} of {result['total']} holdings have price history; "
            "the line covers those."
            if result["covered"] < result["total"]
            else "Repriced from today's holdings -- quantities are held fixed, "
            "so cash balances and later buys or sells are left out."
        )
        if failures:
            result["warnings"] = [
                f"{symbol}: {message}"
                for symbol, message in sorted(failures.items())
                if symbol not in series_by_symbol or not series_by_symbol[symbol]
            ]
        else:
            result["warnings"] = []
        return result

    @staticmethod
    def _fetch_one(
        item: tuple[str, list[str]],
        fetch: Callable[[str, int], list[dict]],
        days_needed: int,
    ) -> tuple[str, str, list[dict], str]:
        """Try each candidate ticker for one symbol; first one with data wins."""
        symbol, candidates = item
        last_error = ""
        for ticker in candidates:
            try:
                points = fetch(ticker, days_needed)
            except ProviderError as exc:
                last_error = str(exc)
                continue
            if points:
                return symbol, ticker, points, ""
        return (symbol, "", [], last_error or f"No price history found for {symbol}.")

    def _price_needs_refresh(self, ticker: str, days_needed: int) -> bool:
        last_fetched = self.store.price_last_fetched(ticker)
        if not last_fetched:
            return True
        if not self._recent(last_fetched, PRICE_REFRESH_HOURS):
            return True
        earliest = self.store.price_earliest(ticker)
        if not earliest:
            return True
        # A week of slack: the series starts on a *trading* day, so asking for
        # 800 calendar days back legitimately returns a first row a few days
        # later. Without this, every request would look one day short and
        # refetch forever.
        needed_from = (
            date.today() - timedelta(days=days_needed) + timedelta(days=7)
        ).isoformat()
        return earliest > needed_from

    # -------------------------------------------------------- holding chart

    def _ohlcv_needs_refresh(self, ticker: str) -> bool:
        last_fetched = self.store.ohlcv_last_fetched(ticker)
        if not last_fetched or not self._recent(last_fetched, PRICE_REFRESH_HOURS):
            return True
        return not self.store.ohlcv_earliest(ticker)

    def holding_chart(
        self,
        symbol: str,
        *,
        refresh: bool = False,
        fetch_fn: Callable[[Position, int], ohlcv_provider.OHLCVResult] | None = None,
    ) -> dict[str, Any]:
        """OHLCV candles, split-adjusted trade markers, and holding duration."""
        wanted = str(symbol or "").strip().upper()
        dash = self.latest_dashboard(allow_sync=True)
        snapshot = self.current_snapshot(allow_sync=True)

        matches = [
            p
            for p in (dash.get("positions") or [])
            if str(p.get("symbol") or "").strip().upper() == wanted
        ]
        if not matches:
            raise KeyError(wanted)

        first = matches[0]
        agg_qty = sum(float(m.get("quantity") or 0.0) for m in matches)
        agg_mv = sum(float(m.get("market_value") or 0.0) for m in matches)
        agg_cost = sum(float(m.get("cost_basis") or 0.0) for m in matches)
        agg_pnl = sum(float(m.get("unrealized_pnl") or 0.0) for m in matches)
        agg_weight = sum(float(m.get("weight_pct") or 0.0) for m in matches)
        mark_price = float(first.get("mark_price") or 0.0)

        if len(matches) == 1:
            cost_basis_price = float(first.get("cost_basis_price") or 0.0)
        else:
            denom = sum(abs(float(m.get("quantity") or 0.0)) for m in matches)
            cost_basis_price = (
                sum(
                    abs(float(m.get("quantity") or 0.0))
                    * float(m.get("cost_basis_price") or 0.0)
                    for m in matches
                )
                / denom
                if denom > 0
                else float(first.get("cost_basis_price") or 0.0)
            )

        pnl_pct = (
            (agg_pnl / abs(agg_cost) * 100.0)
            if agg_cost
            else float(first.get("unrealized_pnl_pct") or 0.0)
        )
        vs_avg_pct = (
            round((mark_price / cost_basis_price - 1.0) * 100.0, 4)
            if cost_basis_price > 0 and mark_price > 0
            else None
        )

        pos = Position(
            symbol=str(first.get("symbol") or wanted),
            description=str(first.get("description") or ""),
            asset_class=str(first.get("asset_class") or "STK"),
            currency=str(first.get("currency") or "USD"),
            exchange=str(first.get("exchange") or ""),
            sector=str(first.get("sector") or "Unclassified"),
            security_type=str(first.get("security_type") or "Unclassified"),
            country=str(first.get("country") or ""),
            conid=str(first.get("conid") or ""),
            quantity=agg_qty,
            multiplier=float(first.get("multiplier") or 1.0),
            mark_price=mark_price,
            cost_basis_price=cost_basis_price,
            market_value=agg_mv,
            cost_basis=agg_cost,
            unrealized_pnl=agg_pnl,
            fx_rate_to_base=float(first.get("fx_rate_to_base") or 1.0),
        )

        bars: list[dict] = []
        splits: list[dict] = []
        yahoo_ticker = ""
        fetched_at = ""
        stale = False
        warning = ""

        if snapshot.provider == "demo" and fetch_fn is None:
            res = ohlcv_provider.demo_ohlcv(pos, days=OHLCV_HISTORY_DAYS)
            bars = res.bars
            splits = res.splits
            yahoo_ticker = res.ticker
            fetched_at = utcnow_iso()
        else:
            mapping = self.store.ohlcv_symbol(pos.symbol)
            cached_ticker = (mapping or {}).get("ticker") or ""
            if (
                not refresh
                and cached_ticker
                and not self._ohlcv_needs_refresh(cached_ticker)
            ):
                bars = self.store.ohlcv_series(cached_ticker)
                splits = self.store.ohlcv_splits(cached_ticker)
                yahoo_ticker = cached_ticker
                fetched_at = (
                    self.store.ohlcv_last_fetched(cached_ticker)
                    or str((mapping or {}).get("fetched_at") or "")
                )
            elif (
                not refresh
                and mapping
                and not mapping["ok"]
                and self._recent(mapping.get("fetched_at"), PRICE_REFRESH_HOURS)
            ):
                warning = mapping.get("message") or f"No OHLCV data for {pos.symbol}."
            else:
                fetch = fetch_fn or ohlcv_provider.fetch_ohlcv
                try:
                    res = fetch(pos, OHLCV_HISTORY_DAYS)
                    self.store.save_ohlcv_series(
                        res.ticker, res.bars, currency=res.currency
                    )
                    self.store.save_ohlcv_splits(res.ticker, res.splits)
                    self.store.save_ohlcv_symbol(
                        pos.symbol, res.ticker, currency=res.currency, ok=True
                    )
                    bars = res.bars
                    splits = res.splits
                    yahoo_ticker = res.ticker
                    fetched_at = (
                        self.store.ohlcv_last_fetched(res.ticker) or utcnow_iso()
                    )
                except ProviderError as exc:
                    warning = str(exc)
                    if cached_ticker:
                        stale_bars = self.store.ohlcv_series(cached_ticker)
                        if stale_bars:
                            bars = stale_bars
                            splits = self.store.ohlcv_splits(cached_ticker)
                            yahoo_ticker = cached_ticker
                            stale = True
                            fetched_at = (
                                self.store.ohlcv_last_fetched(cached_ticker) or ""
                            )
                    if not stale:
                        self.store.save_ohlcv_symbol(
                            pos.symbol,
                            cached_ticker,
                            currency=pos.currency,
                            ok=False,
                            message=warning,
                        )

        trade_summary = analytics.holding_trade_summary(
            pos.symbol, agg_qty, snapshot.trades, splits=splits
        )

        return {
            "symbol": pos.symbol,
            "description": pos.description,
            "exchange": pos.exchange,
            "currency": pos.currency,
            "yahoo_ticker": yahoo_ticker,
            "position": {
                "quantity": round(agg_qty, 4),
                "mark_price": round(mark_price, 4),
                "cost_basis_price": round(cost_basis_price, 4),
                "vs_avg_pct": vs_avg_pct,
                "market_value": round(agg_mv, 2),
                "cost_basis": round(agg_cost, 2),
                "unrealized_pnl": round(agg_pnl, 2),
                "unrealized_pnl_pct": round(pnl_pct, 4),
                "weight_pct": round(agg_weight, 4),
                "sector": pos.sector,
                "base_currency": str(dash.get("base_currency") or "USD"),
                "fx_rate_to_base": pos.fx_rate_to_base,
            },
            "holding_period": trade_summary["holding_period"],
            "bars": bars,
            "splits": splits,
            "markers": trade_summary["markers"],
            "trades": trade_summary["trades"],
            "fetched_at": fetched_at,
            "stale": stale,
            "warning": warning,
        }

    def holdings_technicals(
        self,
        *,
        refresh: bool = False,
        fetch_fn: Callable[[Position, int], ohlcv_provider.OHLCVResult] | None = None,
    ) -> dict[str, Any]:
        """50/200-day moving average status across all open portfolio holdings."""
        dash = self.latest_dashboard(allow_sync=True)
        snapshot = self.current_snapshot(allow_sync=True)

        unique_positions: list[Position] = []
        seen: set[str] = set()
        for row in dash.get("positions") or []:
            sym = str(row.get("symbol") or "").strip()
            key = sym.upper()
            if not key or key in seen:
                continue
            seen.add(key)
            unique_positions.append(
                Position(
                    symbol=sym,
                    description=str(row.get("description") or ""),
                    asset_class=str(row.get("asset_class") or "STK"),
                    currency=str(row.get("currency") or "USD"),
                    exchange=str(row.get("exchange") or ""),
                    quantity=float(row.get("quantity") or 0.0),
                    mark_price=float(row.get("mark_price") or 0.0),
                    cost_basis_price=float(row.get("cost_basis_price") or 0.0),
                )
            )

        bars_by_symbol: dict[str, list[dict]] = {}
        warnings: list[str] = []

        if snapshot.provider == "demo" and fetch_fn is None:
            for pos in unique_positions:
                bars_by_symbol[pos.symbol] = ohlcv_provider.demo_ohlcv(
                    pos, days=OHLCV_HISTORY_DAYS
                ).bars
        else:
            plans: list[tuple[Position, str]] = []
            for pos in unique_positions:
                mapping = self.store.ohlcv_symbol(pos.symbol)
                cached_ticker = (mapping or {}).get("ticker") or ""
                if (
                    not refresh
                    and cached_ticker
                    and not self._ohlcv_needs_refresh(cached_ticker)
                ):
                    bars_by_symbol[pos.symbol] = self.store.ohlcv_series(cached_ticker)
                elif (
                    not refresh
                    and mapping
                    and not mapping["ok"]
                    and self._recent(mapping.get("fetched_at"), PRICE_REFRESH_HOURS)
                ):
                    msg = mapping.get("message") or f"No OHLCV data for {pos.symbol}."
                    warnings.append(f"{pos.symbol}: {msg}")
                    bars_by_symbol[pos.symbol] = []
                else:
                    plans.append((pos, cached_ticker))

            if plans:
                fetch = fetch_fn or ohlcv_provider.fetch_ohlcv

                def _worker(
                    item: tuple[Position, str],
                ) -> tuple[Position, str, ohlcv_provider.OHLCVResult | None, str]:
                    pos, cached_ticker = item
                    try:
                        return pos, cached_ticker, fetch(pos, OHLCV_HISTORY_DAYS), ""
                    except ProviderError as exc:
                        return pos, cached_ticker, None, str(exc)

                with ThreadPoolExecutor(
                    max_workers=max(1, min(PRICE_FETCH_WORKERS, len(plans)))
                ) as pool:
                    fetched = list(pool.map(_worker, plans))

                for pos, cached_ticker, res, err in fetched:
                    if res is not None:
                        self.store.save_ohlcv_series(
                            res.ticker, res.bars, currency=res.currency
                        )
                        self.store.save_ohlcv_splits(res.ticker, res.splits)
                        self.store.save_ohlcv_symbol(
                            pos.symbol, res.ticker, currency=res.currency, ok=True
                        )
                        bars_by_symbol[pos.symbol] = res.bars
                    else:
                        stale_bars = (
                            self.store.ohlcv_series(cached_ticker)
                            if cached_ticker
                            else []
                        )
                        if stale_bars:
                            bars_by_symbol[pos.symbol] = stale_bars
                        else:
                            self.store.save_ohlcv_symbol(
                                pos.symbol,
                                cached_ticker,
                                currency=pos.currency,
                                ok=False,
                                message=err,
                            )
                            bars_by_symbol[pos.symbol] = []
                        warnings.append(f"{pos.symbol}: {err}")

        items: dict[str, dict[str, Any]] = {}
        covered = 0
        for pos in unique_positions:
            bars = bars_by_symbol.get(pos.symbol) or []
            if bars:
                covered += 1
            items[pos.symbol] = analytics.compute_ma_status(
                bars, current_price=pos.mark_price
            )

        return {
            "items": items,
            "covered": covered,
            "total": len(unique_positions),
            "warnings": warnings,
        }

    @staticmethod
    def _recent(iso_timestamp: str | None, hours: float) -> bool:
        if not iso_timestamp:
            return False
        try:
            stamp = datetime.fromisoformat(iso_timestamp)
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - stamp <= timedelta(hours=hours)

    def status(self) -> dict[str, Any]:
        snapshot = self.store.latest_snapshot()
        return {
            "provider": self.settings.provider,
            "has_data": snapshot is not None,
            "fetched_at": snapshot.fetched_at if snapshot else None,
            "account_id": snapshot.summary.account_id if snapshot else None,
            "last_sync": self.store.last_sync(),
            "storage": self.store.counts(),
            "db_path": str(self.settings.db_path),
        }
