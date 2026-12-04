"""Read-only scorecard data layer.

The "scorecard" is the Stock Scorecard app (hosted at
``https://stock-scorecard.mooo.com`` by default) which rates US-listed
stocks. This module pulls one verdict per dashboard holding out of it, caches
the result on disk, and reduces it to the small stable document the dashboard
frontend renders. Nothing here ever writes to the scorecard app.

What the scorecard app actually returns
---------------------------------------
``GET /api/analyze?symbol=NVDA`` answers with a ~92-key report dict: ``price``,
``name``, ``exchange``, ``currency``, ``sector``, ``nextEarnings`` (a list of
epoch seconds), ``insiders`` (``{trades: [{code: "P"|"S", ...}], ...}``),
``warnings``, ``alerts``, ``targets``, ``recKey``, ``marketCap``, and so on.

That payload has **no** verdict, quality score, fair value, Sharia call, or
situs: the scorecard app derives them in its own browser code
(``static/analysis.js``, ``static/calc.js``). The scored numbers are served by
``GET /api/screen``, which returns one row per S&P 500 member with
``verdict, verdictKind, q, qBiz, base, dev, sharia, situs``. Each holding here
is therefore assembled from both endpoints: the verdict fields from its screen
row (when it has one), the live/report fields from analyze. A holding outside
the screen's universe (most non-S&P 500 names) keeps ``null`` verdict fields —
we do not invent them.

Field mapping (scorecard -> contract item)
------------------------------------------
=================================  ==========================================
contract field                     source
=================================  ==========================================
price                              analyze.price, fallback screen.price
base                               screen.base (fair value)
dev_pct                            screen.dev * 100 (signed; positive = the
                                   price is above fair value, i.e. expensive)
quality                            screen.q * 10  (0-10 -> 0-100)
business                           screen.qBiz * 10
verdict                            screen.verdict ("Fair", "Hold", ...)
verdict_kind                       screen.verdictKind, see below
sharia                             screen.sharia ("Likely compliant" ->
                                   "pass", "Not compliant" -> "fail",
                                   "Review" -> "unclear")
situs                              screen.situs ("US situs" -> "US",
                                   "Non-US" -> "foreign",
                                   "Not in SEC record" -> null)
next_earnings                      analyze.nextEarnings[0], epoch seconds
                                   rendered as the New York calendar date
insider.buys / insider.sells       analyze.insiders.trades counted by code
                                   "P" / "S"
flags                              analyze.warnings + analyze.alerts, first
                                   six, whitespace-collapsed
report_url                         f"{scorecard app url}/#{ticker}"
=================================  ==========================================

Verdict-kind mapping
--------------------
The scorecard app's own vocabulary (``static/calc.js``, ``verdict()``) labels
each verdict with a kind: ``Attractive``/"Fair" are ``good``, ``Hold`` is
``warn``, ``Speculative``/"Stretched"/"Watch" are ``warn``, ``Avoid`` and
``Overpriced`` are ``crit``, and ``Incomplete``/"Not rated" are ``neutral``.
This layer renames its ``crit`` to the contract's ``bad`` and passes the rest
through, so ``verdict_kind`` means:

    good     the app's buy/top verdicts (Attractive, Fair)
    neutral  the app has no opinion yet (Incomplete, Not rated)
    warn     the middles (Hold, Watch, Stretched, Speculative)
    bad      the app's avoid/sell verdicts (Avoid, Overpriced)

When a row carries a verdict kind it wins; otherwise the label table above is
the fallback. Unknown labels stay ``null``.

Universe and eligibility
------------------------
The universe is the dashboard's own stock positions (``asset_class`` "STK"),
uppercased, deduped and sorted. The scorecard app only covers US listings: a
ticker with a foreign exchange suffix (``SAP.DE``, ``7203.T``) or a position
quoted in a currency other than USD is reported as ``unsupported`` without a
network call, and a 404 from the app (its "No data found for X" answer, which
is what a foreign instrument without a suffix gets) is recorded the same way
for the rest of the day.

Polling model
-------------
``snapshot()`` never blocks on the network. It assembles the document from the
disk cache, queues whatever is missing or stale, and starts one background
worker thread (lazily, on the first GET) which drains that queue. Repeated
polling therefore fills the chips in as the worker progresses, and a slow or
dead scorecard app only slows the background worker down.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import REPO_ROOT, Settings

CACHE_FILENAME = "scorecard_cache.json"
# The scorecard app answers 503 when its own upstream is busy; two retries.
BUSY_BACKOFF_SECONDS = (5.0, 15.0)
# After a connection failure, do not hammer the port: at most one attempt a
# minute, and none until the next poll enqueues again.
OFFLINE_BACKOFF_SECONDS = 60.0
# A failed ticker (timeout, garbage JSON) is retried after this long rather
# than waiting a full day.
ERROR_RETRY_SECONDS = 300.0
# Total "US situs" market value the dashboard flags as an estate-tax exposure.
US_SITUS_THRESHOLD = 60000.0
# Dot suffixes that are US share classes (BRK.A/BRK.B) rather than exchanges.
_US_CLASS_SUFFIXES = {"A", "B", "C"}
_USER_AGENT = "ibkr-dashboard-scorecard/1.0"


class ScorecardError(Exception):
    """Base class for scorecard fetch failures."""


class SourceBusy(ScorecardError):
    """The scorecard app answered 503: its own upstream is busy."""


class Unsupported(ScorecardError):
    """The scorecard app does not cover this ticker."""


class Offline(ScorecardError):
    """The scorecard app could not be reached at all."""


class FetchFailed(ScorecardError):
    """The scorecard app answered, but not with a usable report."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------- http


def _read_json_response(response: Any) -> dict[str, Any]:
    body = response.read()
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise FetchFailed("the scorecard app answered with invalid JSON") from exc
    if not isinstance(payload, dict):
        raise FetchFailed("the scorecard app answered with an unexpected payload")
    return payload


def _handle_http_error(exc: urllib.error.HTTPError) -> None:
    status = int(getattr(exc, "code", 0) or 0)
    if status == 401:
        raise FetchFailed(
            _http_error_detail(exc)
            or "authentication required (set SCORECARD_TOKEN in .env)",
            status=401,
        )
    if status == 404:
        raise Unsupported(_http_error_detail(exc) or "no data for this ticker")
    if status == 503:
        raise SourceBusy(_http_error_detail(exc) or "the scorecard app is busy")
    raise FetchFailed(
        _http_error_detail(exc) or f"the scorecard app answered HTTP {status}",
        status=status,
    )


def _ssl_context() -> ssl.SSLContext:
    """Use certifi's CA bundle when available (needed on macOS Python.org builds)."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:  # pragma: no cover
        return ssl.create_default_context()


def http_get_json(url: str, timeout: float) -> dict[str, Any]:
    """GET ``url`` and decode a JSON object, raising the errors above."""
    request = urllib.request.Request(
        url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(
            request, timeout=timeout, context=_ssl_context()
        ) as response:
            return _read_json_response(response)
    except urllib.error.HTTPError as exc:
        _handle_http_error(exc)
        raise  # pragma: no cover - _handle_http_error always raises
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise Offline(str(reason) or "the scorecard app is unreachable")


def make_token_fetcher(
    endpoint: str, token: str
) -> Callable[[str, float], dict[str, Any]]:
    """Return a fetcher that authenticates with Bearer + ``/api/login`` cookie."""
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_ssl_context()),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )
    auth_lock = threading.Lock()
    login_url = f"{endpoint.rstrip('/')}/api/login"

    def _login(timeout: float) -> None:
        body = json.dumps({"token": token}).encode("utf-8")
        req = urllib.request.Request(
            login_url,
            data=body,
            method="POST",
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            _handle_http_error(exc)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise Offline(str(reason) or "the scorecard app is unreachable")

    def _get(url: str, timeout: float) -> dict[str, Any]:
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            try:
                with opener.open(req, timeout=timeout) as response:
                    return _read_json_response(response)
            except urllib.error.HTTPError as exc:
                if int(getattr(exc, "code", 0) or 0) == 401 and attempt == 0:
                    with auth_lock:
                        _login(timeout)
                    continue
                _handle_http_error(exc)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", None) or exc
                raise Offline(str(reason) or "the scorecard app is unreachable")
        raise FetchFailed("authentication failed", status=401)  # pragma: no cover

    return _get


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    """Best-effort ``{"error": ...}`` message from an HTTP error body."""
    try:
        raw = exc.read()
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, OSError):
        return ""
    if isinstance(data, dict):
        detail = data.get("error") or data.get("detail")
        if isinstance(detail, str):
            return detail.strip()
    return ""


def display_url(url: str) -> str:
    """Show loopback URLs as ``localhost`` (what a browser-friendly link needs)."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return url
    if host not in {"127.0.0.1", "::1"}:
        return url
    netloc = "localhost" if port is None else f"localhost:{port}"
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
    )


# ------------------------------------------------------------- value mapping


def _number(value: Any) -> float | None:
    """A finite float, or None. Booleans and garbage are not numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _money(value: Any, digits: int = 2) -> float | None:
    number = _number(value)
    return None if number is None else round(number, digits)


def _ratio_to_pct(value: Any) -> float | None:
    """The scorecard reports ``dev`` as a fraction; the contract wants percent."""
    number = _number(value)
    return None if number is None else round(number * 100.0, 1)


def _score_to_pct(value: Any) -> int | None:
    """``q``/``qBiz`` are 0-10; the contract's quality/business are 0-100."""
    number = _number(value)
    if number is None:
        return None
    return int(round(max(0.0, min(10.0, number)) * 10.0))


def _parse_stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _earnings_date(value: Any) -> str | None:
    """``nextEarnings`` is a list of epoch seconds; render the US trading date."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, str):
        text = value.strip()
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            return text[:10]
        value = _number(text)
    number = _number(value)
    if number is None:
        return None
    try:
        moment = datetime.fromtimestamp(number, tz=_new_york())
    except (OverflowError, OSError, ValueError):
        return None
    return moment.date().isoformat()


def _new_york() -> timezone | Any:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/New_York")
    except Exception:  # pragma: no cover - only on machines without tzdata
        return timezone.utc


_KIND_BY_VERDICT = {
    "attractive": "good",
    "fair": "good",
    "hold": "warn",
    "speculative": "warn",
    "stretched": "warn",
    "watch": "warn",
    "avoid": "bad",
    "overpriced": "bad",
    "incomplete": "neutral",
    "not rated": "neutral",
}
_KIND_ALIASES = {
    "good": "good",
    "neutral": "neutral",
    "warn": "warn",
    "warning": "warn",
    "crit": "bad",
    "critical": "bad",
    "bad": "bad",
}
_SHARIA_STATES = {
    "likely compliant": "pass",
    "compliant": "pass",
    "pass": "pass",
    "not compliant": "fail",
    "non-compliant": "fail",
    "fail": "fail",
    "review": "unclear",
    "unclear": "unclear",
}


def verdict_kind(label: Any, kind: Any = None) -> str | None:
    """Map the scorecard app's verdict vocabulary onto the contract's kinds.

    See the module docstring for the full table. The app's own ``verdictKind``
    wins when present ("crit" becomes "bad"); otherwise the verdict label is
    looked up, and anything unrecognised stays None.
    """
    if isinstance(kind, str):
        mapped = _KIND_ALIASES.get(kind.strip().lower())
        if mapped:
            return mapped
    if isinstance(label, str):
        text = " ".join(label.strip().lower().split())
        if text in _KIND_BY_VERDICT:
            return _KIND_BY_VERDICT[text]
        for prefix, mapped in _KIND_BY_VERDICT.items():
            if text.startswith(prefix):
                return mapped
    return None


def sharia_state(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.strip().lower().split())
    if text in _SHARIA_STATES:
        return _SHARIA_STATES[text]
    if "compliant" in text:
        return "fail" if "not" in text.split() else "pass"
    if "review" in text:
        return "unclear"
    return None


def situs_state(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.strip().lower().split())
    if text in {"us", "united states"} or text.startswith("us situs"):
        return "US"
    if text.startswith("non-us") or text.startswith("non us"):
        return "foreign"
    return None


def _flags(report: dict[str, Any], limit: int = 6) -> list[str]:
    """Human-readable warnings from the report, deduped and trimmed."""
    flags: list[str] = []
    for key in ("warnings", "alerts"):
        messages = report.get(key)
        if not isinstance(messages, (list, tuple)):
            continue
        for message in messages:
            if not isinstance(message, str):
                continue
            text = " ".join(message.split())
            if not text or text in flags:
                continue
            flags.append(text[:240])
            if len(flags) >= limit:
                return flags
    return flags


def _insider_counts(report: dict[str, Any]) -> dict[str, int | None]:
    insiders = report.get("insiders")
    if not isinstance(insiders, dict):
        return {"buys": None, "sells": None}
    trades = insiders.get("trades")
    if not isinstance(trades, list):
        return {"buys": None, "sells": None}
    buys = sells = 0
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        code = str(trade.get("code") or "").strip().upper()
        if code == "P":
            buys += 1
        elif code == "S":
            sells += 1
    return {"buys": buys, "sells": sells}


def blank_item(ticker: str, app_url: str) -> dict[str, Any]:
    """The contract item with every derived field unset."""
    return {
        "ticker": ticker,
        "state": "pending",
        "error": None,
        "fetched_at": None,
        "stale": True,
        "verdict": None,
        "verdict_kind": None,
        "price": None,
        "base": None,
        "dev_pct": None,
        "quality": None,
        "business": None,
        "sharia": None,
        "situs": None,
        "next_earnings": None,
        "insider": {"buys": None, "sells": None},
        "flags": [],
        "report_url": f"{app_url}/#{ticker}",
    }


def build_item(
    ticker: str,
    report: dict[str, Any] | None,
    screen_row: dict[str, Any] | None = None,
    *,
    app_url: str,
    fetched_at: str,
) -> dict[str, Any]:
    """Reduce one analyze report (+ its screen row) to a contract item."""
    report = report if isinstance(report, dict) else {}
    row = screen_row if isinstance(screen_row, dict) else {}

    price = _number(report.get("price"))
    if price is None:
        price = _number(row.get("price"))

    base = _number(row.get("base"))
    if base is None:
        base = _number(report.get("base"))

    dev_pct = _ratio_to_pct(row.get("dev"))
    if dev_pct is None:
        dev_pct = _ratio_to_pct(report.get("dev"))

    quality = _score_to_pct(row.get("q"))
    if quality is None:
        quality = _score_to_pct(report.get("quality"))
    business = _score_to_pct(row.get("qBiz"))
    if business is None:
        business = _score_to_pct(report.get("qBiz"))

    label = row.get("verdict") or report.get("verdict")
    kind = row.get("verdictKind") or report.get("verdictKind")

    item = blank_item(ticker, app_url)
    item.update(
        state="ok",
        fetched_at=fetched_at,
        stale=False,
        verdict=label if isinstance(label, str) and label.strip() else None,
        verdict_kind=verdict_kind(label, kind),
        price=_money(price),
        base=_money(base),
        dev_pct=dev_pct,
        quality=quality,
        business=business,
        sharia=sharia_state(row.get("sharia") or report.get("sharia")),
        situs=situs_state(row.get("situs") or report.get("situs")),
        next_earnings=_earnings_date(report.get("nextEarnings") or row.get("next")),
        insider=_insider_counts(report),
        flags=_flags(report),
    )
    return item


# ---------------------------------------------------------------- disk cache


def load_cache(path: str | Path) -> dict[str, dict[str, Any]]:
    """Read the cache, tolerating a missing, unreadable, or corrupt file."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    cache: dict[str, dict[str, Any]] = {}
    for ticker, entry in data.items():
        if not isinstance(ticker, str) or not isinstance(entry, dict):
            continue
        item = entry.get("item")
        fetched_at = entry.get("fetched_at")
        if not isinstance(item, dict) or not isinstance(fetched_at, str):
            continue
        cache[ticker.strip().upper()] = {"fetched_at": fetched_at, "item": dict(item)}
    return cache


def save_cache(path: str | Path, cache: dict[str, dict[str, Any]]) -> None:
    """Write the cache atomically (tmp file in the same directory + replace)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    payload = json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True)
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)


# ------------------------------------------------------------------- service


class ScorecardService:
    """Caches one scorecard verdict per holding and refreshes it in the back.

    ``positions`` is a zero-argument callable returning the dashboard's
    position dicts (in production ``lambda: service.dashboard()["positions"]``).
    The remaining keyword arguments exist so tests can pin the clock, skip the
    real sleep, and stub the HTTP call.
    """

    def __init__(
        self,
        settings: Settings,
        positions: Callable[[], list[dict[str, Any]]] | None = None,
        *,
        cache_path: str | Path | None = None,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        fetch: Callable[[str, float], dict[str, Any]] = http_get_json,
    ) -> None:
        self.settings = settings
        self._positions = positions or (lambda: [])
        self.cache_path = (
            Path(cache_path)
            if cache_path is not None
            else REPO_ROOT / "data" / CACHE_FILENAME
        )
        self._endpoint = str(settings.scorecard_url).rstrip("/")
        self.app_url = display_url(self._endpoint)
        self._timeout = max(1.0, float(settings.scorecard_timeout_seconds))
        self._ttl = timedelta(hours=max(0.0, float(settings.scorecard_ttl_hours)))
        self._now = now
        self._sleep = sleep
        token = str(getattr(settings, "scorecard_token", "") or "").strip()
        if fetch is http_get_json and token:
            self._fetch = make_token_fetcher(self._endpoint, token)
        else:
            self._fetch = fetch

        self._lock = threading.RLock()
        self._cache: dict[str, dict[str, Any]] = load_cache(self.cache_path)
        self._checked_at: str | None = None
        newest = None
        for entry in self._cache.values():
            stamp = _parse_stamp(entry.get("fetched_at"))
            if stamp is not None and (newest is None or stamp > newest):
                newest, self._checked_at = stamp, entry["fetched_at"]
        self._queue: deque[str] = deque()
        self._queued: set[str] = set()
        self._forced: set[str] = set()
        self._thread: threading.Thread | None = None
        self._busy = False
        self._offline = False
        self._offline_until = 0.0
        self._screen_rows: dict[str, dict[str, Any]] = {}
        self._screen_at: str | None = None
        self._screen_attempt = 0.0

    # -- public ------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """The contract document; starts the worker and never waits for it."""
        positions = list(self._positions() or [])
        totals, currencies = self.universe(positions)
        now = self._now()

        items: dict[str, dict[str, Any]] = {}
        due: list[str] = []
        with self._lock:
            for ticker in totals:
                reason = self._unsupported_reason(ticker, currencies.get(ticker))
                if reason:
                    item = blank_item(ticker, self.app_url)
                    item.update(
                        state="unsupported",
                        error=reason,
                        fetched_at=self._iso(now),
                        stale=False,
                    )
                    items[ticker] = item
                    continue
                entry = self._cache.get(ticker)
                if entry is None:
                    items[ticker] = blank_item(ticker, self.app_url)
                    due.append(ticker)
                    continue
                item = dict(entry["item"])
                item["ticker"] = ticker
                item["report_url"] = f"{self.app_url}/#{ticker}"
                item["stale"] = ticker in self._forced or self._is_stale(entry, now)
                items[ticker] = item
                if self._is_due(ticker, entry, item, now):
                    due.append(ticker)

            self._enqueue_locked(due)
            self._start_worker_locked()
            status = self._status_locked(items)
            queued_snapshot = set(self._queued)

        total_value = round(sum(totals.values()), 2)
        covered_value = self._sum_values(totals, items, lambda item: _is(item, "ok"))
        covered_pct = (
            round(covered_value / total_value * 100.0, 1) if total_value else 0.0
        )
        # "Value to avoid" covers every verdict the scorecard treats as bad --
        # Avoid, Speculative and Overpriced -- so the card should say which of
        # them produced the number instead of implying a single "Avoid" label.
        bad_groups: dict[str, dict[str, Any]] = {}
        for ticker, item in items.items():
            if not _is(item, "ok") or item.get("verdict_kind") != "bad":
                continue
            label = item.get("verdict") or "Flagged bad"
            group = bad_groups.setdefault(
                label, {"verdict": label, "value": 0.0, "tickers": []}
            )
            group["value"] += totals.get(ticker, 0.0)
            group["tickers"].append(ticker)
        avoid_breakdown = [
            {
                "verdict": group["verdict"],
                "value": round(group["value"], 2),
                "tickers": sorted(group["tickers"]),
            }
            for group in sorted(bad_groups.values(), key=lambda g: -g["value"])
        ]
        summary = {
            "total_value": total_value,
            "covered_value": covered_value,
            "covered_pct": covered_pct,
            "avoid_value": self._sum_values(
                totals,
                items,
                lambda item: _is(item, "ok") and item.get("verdict_kind") == "bad",
            ),
            "avoid_breakdown": avoid_breakdown,
            "expensive_value": self._sum_values(
                totals,
                items,
                lambda item: _is(item, "ok")
                and item.get("dev_pct") is not None
                and item["dev_pct"] >= 15.0,
            ),
            "cheap_value": self._sum_values(
                totals,
                items,
                lambda item: _is(item, "ok")
                and item.get("dev_pct") is not None
                and item["dev_pct"] <= -15.0,
            ),
            "non_halal_value": self._sum_values(
                totals,
                items,
                lambda item: _is(item, "ok") and item.get("sharia") == "fail",
            ),
            "us_situs_value": self._sum_values(
                totals,
                items,
                lambda item: _is(item, "ok") and item.get("situs") == "US",
            ),
            "us_situs_threshold": US_SITUS_THRESHOLD,
        }

        done = sum(
            1
            for ticker, item in items.items()
            if item.get("state") != "pending"
            and not (
                status == "running"
                and (item.get("stale") or ticker in queued_snapshot)
            )
        )
        return {
            "status": status,
            "checked_at": self._checked_at,
            "progress": {"done": done, "total": len(items)},
            "app_url": self.app_url,
            "summary": summary,
            "items": items,
        }

    def refresh(self) -> dict[str, bool]:
        """Force every holding stale and start fetching; returns immediately."""
        positions = list(self._positions() or [])
        totals, _ = self.universe(positions)
        with self._lock:
            self._forced.update(totals)
            # An explicit refresh is an explicit retry: forget the backoff.
            self._offline = False
            self._offline_until = 0.0
            self._enqueue_locked(list(totals))
            self._start_worker_locked()
        return {"started": True}

    def universe(
        self, positions: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, float], dict[str, str]]:
        """Stock tickers -> market value, plus each ticker's quoted currency."""
        totals: dict[str, float] = {}
        currencies: dict[str, str] = {}
        for position in positions if positions is not None else self._positions():
            if not isinstance(position, dict):
                continue
            if str(position.get("asset_class") or "").strip().upper() != "STK":
                continue
            ticker = str(position.get("symbol") or "").strip().upper()
            if not ticker:
                continue
            totals[ticker] = totals.get(ticker, 0.0) + (
                _number(position.get("market_value")) or 0.0
            )
            currency = str(position.get("currency") or "").strip().upper()
            if currency:
                currencies.setdefault(ticker, currency)
        return dict(sorted(totals.items())), currencies

    def run_pending(self) -> None:
        """Drain the queue synchronously (the worker thread does this)."""
        with self._lock:
            if self._busy:
                return
            self._busy = True
        self._drain()

    # -- worker ------------------------------------------------------------

    def _start_worker_locked(self) -> None:
        if self._busy:
            return
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        if self._offline and self._now() < self._offline_until:
            return
        # The worker also loads the index, so it is needed even with an empty
        # queue: cached analyses fetched before a rebuild finished carry no
        # verdict and are only refetched once their row is known.
        if not self._queue and not self._screen_due_locked(self._now()):
            return
        self._busy = True
        worker = threading.Thread(
            target=self._worker_main, name="scorecard-worker", daemon=True
        )
        self._thread = worker
        try:
            worker.start()
        except RuntimeError:  # pragma: no cover - thread table exhausted
            # Leave the queue alone; the next poll tries again.
            self._busy = False

    def _worker_main(self) -> None:
        self._drain()

    def _drain(self) -> None:
        try:
            self._load_screen()
            while True:
                with self._lock:
                    if not self._queue:
                        break
                    if self._offline and self._now() < self._offline_until:
                        self._queue.clear()
                        self._queued.clear()
                        break
                    ticker = self._queue.popleft()
                    self._queued.discard(ticker)
                self._fetch_one(ticker)
        finally:
            with self._lock:
                self._busy = False

    def _screen_due_locked(self, now: float) -> bool:
        """True when the index needs a (re)load and its retry gate allows one."""
        if self._screen_at and not self._is_stale(
            {"fetched_at": self._screen_at}, now
        ):
            return False
        return now - self._screen_attempt >= ERROR_RETRY_SECONDS

    def _load_screen(self) -> None:
        """Refresh the app's own score rows, which carry the verdict fields."""
        now = self._now()
        with self._lock:
            if not self._screen_due_locked(now):
                return
            if self._offline and now < self._offline_until:
                return
            self._screen_attempt = now
        try:
            payload = self._fetch(f"{self._endpoint}/api/screen", self._timeout)
        except Offline:
            self._go_offline()
            return
        except (Unsupported, SourceBusy, FetchFailed):
            return
        rows: dict[str, dict[str, Any]] = {}
        raw_rows = payload.get("rows")
        if isinstance(raw_rows, list):
            for row in raw_rows:
                if isinstance(row, dict) and isinstance(row.get("symbol"), str):
                    symbol = row["symbol"].strip().upper()
                    if symbol:
                        rows[symbol] = row
        with self._lock:
            if rows:
                self._screen_rows = rows
                self._screen_at = self._iso(self._now())
                # An analysis fetched while the index was still building has
                # no verdict and is not stale for 20h; queue it now that its
                # row exists, rather than showing "not scored" until then.
                self._enqueue_locked(self._verdictless_with_rows_locked())
            self._offline = False
            self._offline_until = 0.0

    def _verdictless_with_rows_locked(self) -> list[str]:
        """Cached holdings whose row now carries a verdict they do not have."""
        out: list[str] = []
        for ticker, entry in self._cache.items():
            item = entry.get("item") if isinstance(entry, dict) else None
            if not isinstance(item, dict) or item.get("state") != "ok":
                continue
            if item.get("verdict"):
                continue
            row = self._screen_rows.get(ticker)
            if isinstance(row, dict) and row.get("verdict"):
                out.append(ticker)
        return sorted(out)

    def _fetch_one(self, ticker: str) -> None:
        url = f"{self._endpoint}/api/analyze?" + urllib.parse.urlencode(
            {"symbol": ticker}
        )
        attempt = 0
        while True:
            try:
                payload = self._fetch(url, self._timeout)
            except Unsupported as exc:
                item = blank_item(ticker, self.app_url)
                item.update(
                    state="unsupported",
                    error=str(exc) or None,
                    fetched_at=self._iso(self._now()),
                    stale=False,
                )
                self._record(ticker, item)
                return
            except SourceBusy:
                if attempt >= len(BUSY_BACKOFF_SECONDS):
                    item = blank_item(ticker, self.app_url)
                    item.update(
                        state="error",
                        error="the scorecard app stayed busy (HTTP 503) after 3 tries",
                        fetched_at=self._iso(self._now()),
                        stale=False,
                    )
                    self._record(ticker, item)
                    return
                self._sleep(BUSY_BACKOFF_SECONDS[attempt])
                attempt += 1
                continue
            except Offline:
                # Leave any cached item in place; the status says "offline".
                self._go_offline()
                return
            except FetchFailed as exc:
                item = blank_item(ticker, self.app_url)
                item.update(
                    state="error",
                    error=str(exc) or "the scorecard app did not return a report",
                    fetched_at=self._iso(self._now()),
                    stale=False,
                )
                self._record(ticker, item)
                return

            fetched_at = self._iso(self._now())
            with self._lock:
                row = self._screen_rows.get(ticker)
            item = build_item(
                ticker, payload, row, app_url=self.app_url, fetched_at=fetched_at
            )
            self._record(ticker, item)
            return

    def _record(self, ticker: str, item: dict[str, Any]) -> None:
        with self._lock:
            fetched_at = item.get("fetched_at") or self._iso(self._now())
            self._cache[ticker] = {"fetched_at": fetched_at, "item": item}
            self._forced.discard(ticker)
            self._offline = False
            self._offline_until = 0.0
            self._checked_at = fetched_at
            cache = dict(self._cache)
        try:
            save_cache(self.cache_path, cache)
        except OSError:
            # A read-only data dir must not break the dashboard.
            pass

    def _go_offline(self) -> None:
        with self._lock:
            self._offline = True
            self._offline_until = self._now() + OFFLINE_BACKOFF_SECONDS

    # -- helpers -----------------------------------------------------------

    def _enqueue_locked(self, tickers: list[str]) -> None:
        if self._offline and self._now() < self._offline_until:
            return
        for ticker in tickers:
            if ticker in self._queued:
                continue
            self._queue.append(ticker)
            self._queued.add(ticker)

    def _status_locked(self, items: dict[str, dict[str, Any]]) -> str:
        if self._busy or self._queue:
            return "running"
        if self._offline:
            return "offline"
        return "ok"

    def _is_stale(self, entry: dict[str, Any], now: float) -> bool:
        stamp = _parse_stamp(entry.get("fetched_at"))
        if stamp is None:
            return True
        moment = datetime.fromtimestamp(now, timezone.utc)
        try:
            return (moment - stamp) > self._ttl
        except TypeError:  # pragma: no cover - naive stamp from hand-edited cache
            return True

    def _is_due(
        self,
        ticker: str,
        entry: dict[str, Any],
        item: dict[str, Any],
        now: float,
    ) -> bool:
        if ticker in self._forced:
            return True
        state = item.get("state")
        if state == "unsupported":
            return self._is_stale(entry, now)
        if state == "error":
            return self._age(entry, now) >= ERROR_RETRY_SECONDS
        # The screen index carries the verdict fields and rebuilds for hours.
        # An analysis fetched while it was rebuilding has no verdict but is
        # not due for another 20h, which reads as "not scored" all day. Once
        # the row is there, re-analyze instead of waiting out the TTL.
        if not item.get("verdict"):
            row = self._screen_rows.get(ticker)
            if isinstance(row, dict) and row.get("verdict"):
                return True
        return self._is_stale(entry, now)

    def _age(self, entry: dict[str, Any], now: float) -> float:
        stamp = _parse_stamp(entry.get("fetched_at"))
        if stamp is None:
            return float("inf")
        return (datetime.fromtimestamp(now, timezone.utc) - stamp).total_seconds()

    def _unsupported_reason(self, ticker: str, currency: str | None) -> str | None:
        if currency and currency != "USD":
            return (
                f"quoted in {currency} — the scorecard app covers US listings only"
            )
        if "." in ticker:
            suffix = ticker.rsplit(".", 1)[1].upper()
            if suffix not in _US_CLASS_SUFFIXES:
                return (
                    f"not a US listing ({suffix}) — the scorecard app needs a "
                    "foreign exchange suffix"
                )
        return None

    def _sum_values(
        self,
        totals: dict[str, float],
        items: dict[str, dict[str, Any]],
        predicate: Callable[[dict[str, Any]], bool],
    ) -> float:
        return round(
            sum(value for ticker, value in totals.items() if predicate(items[ticker])),
            2,
        )

    def _iso(self, stamp: float) -> str:
        return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


def _is(item: dict[str, Any], state: str) -> bool:
    return item.get("state") == state
