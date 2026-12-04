"""FastAPI app: JSON API plus the static dashboard."""

from __future__ import annotations

import base64
import binascii
import hmac
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from .config import REPO_ROOT, load_settings
from .providers import ProviderError, describe_providers
from .providers.flex import describe_setup as flex_setup
from .scorecard import ScorecardService
from .service import DashboardService
from .zakat_service import ZakatService

FRONTEND_DIR = REPO_ROOT / "frontend"

settings = load_settings()
service = DashboardService(settings)
# Read-only side panel: verdicts for our own holdings, pulled from the sibling
# stock-scorecard app. It keeps its own disk cache and background worker, so a
# slow or missing scorecard app never slows a dashboard request down.
scorecard = ScorecardService(
    settings, positions=lambda: service.dashboard()["positions"]
)
zakat_service = ZakatService(
    settings,
    service.store,
    service,
    scorecard_items=lambda: scorecard.snapshot().get("items", {}),
)

app = FastAPI(
    title="IBKR Portfolio Dashboard",
    version="1.0.0",
    description=(
        "Syncs an Interactive Brokers account into tables and charts. "
        "Data sources: built-in demo, Flex Web Service, or the Client Portal Gateway."
    ),
)


class BasicAuthMiddleware(BaseHTTPMiddleware):
    """Gates every request behind IBKR_AUTH_USERNAME / IBKR_AUTH_PASSWORD.

    A no-op when either is unset -- this server has no login screen of its
    own, so once it is reachable from anywhere but the machine it runs on
    (a Tailscale tunnel, a shared Wi-Fi network), this is what stands
    between whoever finds the URL and the account behind it.
    """

    async def dispatch(self, request: Request, call_next):
        if not settings.auth_enabled:
            return await call_next(request)

        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                decoded = ""
            user, _, password = decoded.partition(":")
            if hmac.compare_digest(user, settings.auth_username) and hmac.compare_digest(
                password, settings.auth_password
            ):
                return await call_next(request)

        return Response(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="IBKR Dashboard"'},
        )


app.add_middleware(BasicAuthMiddleware)


def _fail(exc: ProviderError, status_code: int = 502) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": str(exc), "provider": settings.provider},
    )


# --------------------------------------------------------------------- routes


@app.get("/api/health", tags=["meta"])
def health() -> dict[str, Any]:
    return {"status": "ok", "version": app.version, **service.status()}


@app.get("/api/providers", tags=["meta"])
def providers() -> dict[str, Any]:
    return {
        "selected": settings.provider,
        "providers": describe_providers(settings),
        "flex_setup": list(flex_setup()),
        "cpapi_base_url": settings.cpapi_base_url,
    }


@app.post("/api/sync", tags=["data"])
def sync(
    provider: str | None = Query(
        default=None,
        description="Override the configured provider for this sync only.",
    )
) -> Any:
    try:
        snapshot = service.sync(provider)
    except ProviderError as exc:
        return _fail(exc)
    return {
        "ok": True,
        "provider": snapshot.provider,
        "fetched_at": snapshot.fetched_at,
        "positions": len(snapshot.positions),
        "nav_points": len(snapshot.nav_history),
        "trades": len(snapshot.trades),
        "warnings": snapshot.warnings,
    }


@app.get("/api/dashboard", tags=["data"])
def dashboard(
    refresh: bool = Query(
        default=False, description="Pull from IBKR before rendering."
    )
) -> Any:
    try:
        if refresh:
            service.sync()
        return service.dashboard()
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/positions", tags=["data"])
def positions() -> Any:
    try:
        return {"positions": service.dashboard(allow_sync=True)["positions"]}
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/nav", tags=["data"])
def nav() -> Any:
    try:
        return service.dashboard(allow_sync=True)["nav"]
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/allocation", tags=["data"])
def allocation() -> Any:
    try:
        return service.dashboard(allow_sync=True)["allocation"]
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/allocation/series", tags=["data"])
def allocation_series(
    dim: str = Query(
        description="Allocation dimension, e.g. by_sector, by_currency."
    ),
    key: str = Query(description="The group to reprice, e.g. 'Technology' or 'EUR'."),
    days: int = Query(
        default=183, ge=5, le=3650, description="Window length in calendar days."
    ),
) -> Any:
    try:
        return service.allocation_series(dim, key, days=days)
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/trades", tags=["data"])
def trades(limit: int = Query(default=200, ge=1, le=5000)) -> Any:
    try:
        data = service.dashboard(allow_sync=True)
        return {"trades": data["trades"][:limit], "activity": data["activity"]}
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/holdings/technicals", tags=["data"])
def holdings_technicals(
    refresh: bool = Query(
        default=False,
        description="Bypass SQLite cache and re-fetch OHLCV history.",
    ),
) -> Any:
    try:
        return service.holdings_technicals(refresh=refresh)
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/holdings/{symbol}/chart", tags=["data"])
def holding_chart(
    symbol: str,
    refresh: bool = Query(
        default=False,
        description="Bypass SQLite cache and re-fetch OHLCV history.",
    ),
) -> Any:
    try:
        return service.holding_chart(symbol, refresh=refresh)
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail=f"Holding {symbol!r} not found."
        ) from exc
    except ProviderError as exc:
        return _fail(exc)


@app.get("/api/benchmarks", tags=["data"])
def benchmarks(
    symbols: str = Query(
        default="SPY,QQQ", description="Comma-separated benchmark symbols."
    ),
    refresh: bool = Query(
        default=False, description="Re-fetch even if cached data isn't stale."
    ),
) -> Any:
    wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    return service.benchmarks(wanted, force=refresh)


@app.get("/api/live", tags=["data"])
def live() -> Any:
    """The book at delayed prices, for the page to poll between syncs.

    Never raises: a dead quote feed is a state the page renders ("Prices
    unavailable"), not an error that breaks the dashboard.
    """
    try:
        return service.live()
    except Exception as exc:  # noqa: BLE001 - never 500 the poller
        return {"enabled": False, "live": None, "dashboard": None,
                "warning": str(exc)}


@app.get("/api/scorecard", tags=["scorecard"])
def scorecard_report() -> Any:
    """Per-holding scorecard verdicts, cached on disk and refreshed in the back.

    Returns the frontend contract document. Missing or stale holdings are
    queued for the background worker before returning, so repeated polls fill
    the chips in without ever waiting on the scorecard app.
    """
    try:
        return scorecard.snapshot()
    except ProviderError as exc:
        return _fail(exc)
    except Exception as exc:  # noqa: BLE001 - a side panel must never 500 the page
        return JSONResponse(status_code=502, content={"error": str(exc)})


@app.post("/api/scorecard/refresh", tags=["scorecard"])
def scorecard_refresh() -> Any:
    """Mark every holding stale and start refetching; returns immediately."""
    try:
        return scorecard.refresh()
    except ProviderError as exc:
        return _fail(exc)
    except Exception as exc:  # noqa: BLE001 - see scorecard_report
        return JSONResponse(status_code=502, content={"error": str(exc)})


@app.get("/api/zakat", tags=["zakat"])
def zakat_report(
    method: str | None = Query(
        default=None,
        description="Optional methodology override for previewing (aaoifi_net, cri_gross, proxy, market_value).",
    )
) -> Any:
    """Per-holding and portfolio Zakat calculation using cached balance sheets."""
    try:
        return zakat_service.report(method_override=method)
    except ProviderError as exc:
        return _fail(exc)


@app.post("/api/zakat/refresh", tags=["zakat"])
def zakat_refresh() -> Any:
    """Mark cached balance sheets and Nisab prices stale and re-fetch in background."""
    try:
        return zakat_service.refresh()
    except ProviderError as exc:
        return _fail(exc)


@app.put("/api/zakat/settings", tags=["zakat"])
def zakat_update_settings(payload: dict[str, Any] = Body(...)) -> Any:
    """Persist global Zakat calculation settings and return the updated report."""
    try:
        return zakat_service.update_settings(payload)
    except ProviderError as exc:
        return _fail(exc)


@app.put("/api/zakat/overrides/{symbol}", tags=["zakat"])
def zakat_upsert_override(symbol: str, payload: dict[str, Any] = Body(...)) -> Any:
    """Persist per-holding intent or custom zakatable ratio override."""
    try:
        return zakat_service.upsert_override(symbol, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ProviderError as exc:
        return _fail(exc)


@app.delete("/api/zakat/overrides/{symbol}", tags=["zakat"])
def zakat_delete_override(symbol: str) -> Any:
    """Reset a holding back to automatic Zakat classification."""
    try:
        return zakat_service.delete_override(symbol)
    except ProviderError as exc:
        return _fail(exc)


# ------------------------------------------------------------------- frontend

# The page and its modules are edited on disk between runs, so a browser must
# never serve a remembered copy of them: "no-cache" still lets it keep the
# bytes, it just revalidates (ETag/Last-Modified) on every use.
NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        response.headers.update(NO_CACHE)
        return response


def _asset_version() -> str:
    """A stamp that changes whenever any frontend file is edited."""
    try:
        newest = max(f.stat().st_mtime for f in FRONTEND_DIR.iterdir() if f.is_file())
    except (OSError, ValueError):  # pragma: no cover - empty/missing dir
        newest = 0.0
    return str(int(newest))


@app.get("/api/asset-version", tags=["meta"])
def asset_version() -> dict[str, str]:
    """The frontend build the server currently has on disk.

    The page compares this with the stamp baked into its own HTML: if they
    differ, the browser is running a remembered copy and the page reloads
    itself onto the current build.
    """
    return {"version": _asset_version()}


@app.get("/static/app.js", include_in_schema=False)
def app_module() -> Response:
    """app.js's imports of ./charts.js and ./zakat.js carry no query string.

    That made the files cache independently: the page could pick up a new
    app.js while the browser kept serving a months-old charts.js or zakat.js
    from its store, which is why freshly shipped changes never appeared.
    Re-stamp the imports on the way out so the modules always load together.
    """
    source = FRONTEND_DIR / "app.js"
    if not source.is_file():
        raise HTTPException(status_code=404, detail="frontend/app.js is missing")
    version = _asset_version()
    text = (
        source.read_text(encoding="utf-8")
        .replace('"./charts.js"', f'"./charts.js?v={version}"')
        .replace('"./zakat.js"', f'"./zakat.js?v={version}"')
        .replace('"./charts_tab.js"', f'"./charts_tab.js?v={version}"')
    )
    return Response(text, media_type="text/javascript", headers=NO_CACHE)


@app.get("/static/zakat.js", include_in_schema=False)
def zakat_module() -> Response:
    """Keep zakat.js's ./charts.js import aligned with the current asset stamp."""
    source = FRONTEND_DIR / "zakat.js"
    if not source.is_file():
        raise HTTPException(status_code=404, detail="frontend/zakat.js is missing")
    text = source.read_text(encoding="utf-8").replace(
        '"./charts.js"', f'"./charts.js?v={_asset_version()}"'
    )
    return Response(text, media_type="text/javascript", headers=NO_CACHE)


@app.get("/static/charts_tab.js", include_in_schema=False)
def charts_tab_module() -> Response:
    """Keep charts_tab.js imports aligned with the current asset stamp."""
    source = FRONTEND_DIR / "charts_tab.js"
    if not source.is_file():
        raise HTTPException(status_code=404, detail="frontend/charts_tab.js is missing")
    version = _asset_version()
    text = (
        source.read_text(encoding="utf-8")
        .replace('"./charts.js"', f'"./charts.js?v={version}"')
        .replace('"./stock_chart.js"', f'"./stock_chart.js?v={version}"')
    )
    return Response(text, media_type="text/javascript", headers=NO_CACHE)


@app.get("/static/stock_chart.js", include_in_schema=False)
def stock_chart_module() -> Response:
    """Keep stock_chart.js imports aligned with the current asset stamp."""
    source = FRONTEND_DIR / "stock_chart.js"
    if not source.is_file():
        raise HTTPException(status_code=404, detail="frontend/stock_chart.js is missing")
    text = source.read_text(encoding="utf-8").replace(
        '"./charts.js"', f'"./charts.js?v={_asset_version()}"'
    )
    return Response(text, media_type="text/javascript", headers=NO_CACHE)


@app.get("/", include_in_schema=False)
def index() -> HTMLResponse:
    page = FRONTEND_DIR / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=500, detail="frontend/index.html is missing")
    # Fill in the ?v= stamp the HTML asks for. Browsers -- Safari above all --
    # will otherwise keep serving a remembered copy of app.js/styles.css long
    # after the file on disk changed, so the page runs last week's code.
    html = page.read_text(encoding="utf-8").replace("{{ASSET_VERSION}}", _asset_version())
    return HTMLResponse(html, headers=NO_CACHE)


if FRONTEND_DIR.is_dir():
    app.mount(
        "/static", NoCacheStaticFiles(directory=str(FRONTEND_DIR)), name="static"
    )


def run() -> None:  # pragma: no cover - entry point
    import uvicorn

    uvicorn.run(
        "backend.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":  # pragma: no cover
    run()
