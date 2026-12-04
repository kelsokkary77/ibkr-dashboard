// The server rewrites these specifiers to ?v=<build> on the way out,
// so the modules can never be served from an older cache than this file.
import { fmt, lineChart, multiLineChart, barsH, barsV, divergingBarsV, donutChart, groupedBarsV, teardown } from "./charts.js";
import { initZakat, onZakatTabHidden, onZakatTabShown, refreshZakatIfLoaded } from "./zakat.js";
import {
  initChartsTab,
  onChartsTabHidden,
  onChartsTabShown,
  openHoldingChart,
  refreshChartsIfLoaded,
  syncChartsData,
} from "./charts_tab.js";

const state = {
  data: null,
  currency: "USD",
  navRange: "6M",
  navCompare: false,
  benchmarks: null, // market closes; refreshed on sync and when the tab returns
  benchmarksFetchedAt: 0, // when that copy was pulled, so a stale tab can refresh
  // The last successful /api/live reply: delayed prices between syncs, plus
  // the "since <date>" reference they are measured against.
  live: null,
  allocationDim: "by_asset_class",
  positionSort: { key: "market_value", dir: "desc" },
  views: {}, // chartId -> "chart" | "table"
  // Which subcategory's drill-down is open, if any, and how far back its
  // performance line is drawn. Null whenever the overlay is closed.
  drilldown: null,
  // The ticker whose holdings overlay is open, so the scorecard block at the
  // top of that overlay can look its item up. Null for group drill-downs.
  drilldownTicker: null,
  perfRequest: 0, // increments per fetch, so a slow reply can be ignored
  // Stock Scorecard integration: its last reply, a poll timer while a scan is
  // running, and a guard so two requests never overlap.
  scorecard: null,
  scorecardPoll: null,
  scorecardFetching: false,
  scorecardRequest: 0,
  scorecardBusy: false,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

/* ------------------------------------------------------------------ theme */

/* localStorage can throw (private mode, blocked site data) and can come back
   empty, so every access is guarded and the page renders fine without it. */
function readStored(key, fallback) {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* per-viewer convenience only -- never required for correctness */
  }
}

function applyTheme(theme) {
  if (theme === "auto") {
    document.documentElement.removeAttribute("data-theme");
  } else {
    document.documentElement.setAttribute("data-theme", theme);
  }
  $("#theme-toggle").textContent =
    theme === "dark" ? "Dark" : theme === "light" ? "Light" : "Auto";
  document.dispatchEvent(new Event("themechange"));
}

function initTheme() {
  let theme = readStored("ibkr.theme", "auto");
  applyTheme(theme);
  $("#theme-toggle").addEventListener("click", () => {
    theme = theme === "auto" ? "light" : theme === "light" ? "dark" : "auto";
    writeStored("ibkr.theme", theme);
    applyTheme(theme);
  });
}

/* ------------------------------------------------------------------- data */

async function loadDashboard({ refresh = false } = {}) {
  setBusy(true);
  try {
    if (refresh) {
      const syncRes = await fetch("/api/sync", { method: "POST" });
      const syncBody = await syncRes.json();
      if (!syncRes.ok || syncBody.error) {
        showError(syncBody.error || `Sync failed (HTTP ${syncRes.status})`);
        return;
      }
      // A sync moves the portfolio forward, and the market closes move with
      // it. Re-pull the benchmark copy here, otherwise the SPY/QQQ returns,
      // the beta and the Compare overlay stay frozen on the day this page
      // was opened while the NAV line keeps advancing.
      await ensureBenchmarksLoaded({ force: true });
    }
    const res = await fetch("/api/dashboard");
    const body = await res.json();
    if (!res.ok || body.error) {
      showError(body.error || `Could not load data (HTTP ${res.status})`);
      return;
    }
    state.data = body;
    state.currency = body.base_currency || "USD";
    // A new statement owns the page: the old live overlay (and its "since"
    // date) would otherwise label settled numbers with yesterday's prices.
    state.live = null;
    liveGoodAt = null;
    clearError();
    render();
    syncChartsData(state.data, state.scorecard);
    startLivePolling();
    if (!$("#panel-zakat")?.hidden) {
      onZakatTabShown();
    } else if (refresh) {
      refreshZakatIfLoaded();
    }
    if (refresh) {
      refreshChartsIfLoaded();
    }
  } catch (err) {
    showError(`Could not reach the dashboard server: ${err.message}`);
  } finally {
    setBusy(false);
  }
}

/* ------------------------------------------------------- delayed prices
 * Flex statements are the official record but only move on a sync, so between
 * syncs the page marks the same book at Yahoo's ~15-minute-delayed quotes.
 * The server does the arithmetic and hands back a whole dashboard payload, so
 * everything derived from positions (weights, winners, the donut) is
 * recomputed from the same live book instead of two vintages of the account.
 * History stays settled: the chart, the returns and the scorecard are not
 * redrawn from this payload.
 */
// The server names how often it fetches new prices; the page checks a few
// times per cycle so a fresh build lands on screen within seconds, not one
// whole cycle later. Cache hits cost nothing.
const LIVE_CHECK_MAX_MS = 20 * 1000;
let livePollMs = 10 * 1000;
let liveTimer = null;
let liveInFlight = false;
let liveGoodAt = null; // last time prices actually arrived, for the failed chip

function startLivePolling() {
  refreshLive();
  if (!liveTimer) liveTimer = setInterval(refreshLive, livePollMs);
}

function scheduleLivePoll() {
  if (liveTimer) clearInterval(liveTimer);
  liveTimer = setInterval(refreshLive, livePollMs);
}

async function refreshLive() {
  // One request at a time: a slow build must not pile up behind itself.
  if (liveInFlight || document.visibilityState === "hidden" || !state.data) return;
  liveInFlight = true;
  try {
    await pullLive();
  } finally {
    liveInFlight = false;
  }
}

async function pullLive() {
  let res;
  let body;
  try {
    res = await fetch("/api/live", { cache: "no-store" });
    body = await res.json();
  } catch {
    // A dead feed is a state, not a page failure: keep the numbers on screen.
    renderLiveChip({ market: "failed", as_of: liveGoodAt });
    return;
  }
  if (!res.ok || !body.enabled || !body.live || !body.dashboard) {
    renderLiveChip(null);
    return;
  }
  // A sync landed after this revaluation was built: the page on screen is
  // newer than the prices, and must not be walked backwards.
  const revaluedAt = Date.parse(body.live.snapshot?.fetched_at || 0);
  const shownAt = Date.parse(state.data.fetched_at || 0);
  if (revaluedAt && shownAt && revaluedAt < shownAt) return;
  if (revaluedAt && shownAt && revaluedAt > shownAt) {
    // The statement moved under us: the chart and the scorecard on screen
    // belong to the old snapshot, so repaint the whole page, not just prices.
    state.live = null;
    await loadDashboard();
    return;
  }

  state.live = body.live;
  state.data = body.dashboard;
  state.currency = body.dashboard.base_currency || state.currency;
  // Only a build that actually priced something may move "last good"; a
  // failed build's as_of is the moment it gave up.
  if (body.live.market !== "failed") liveGoodAt = body.live.as_of || liveGoodAt;
  const cadence = Number(body.live.refresh_seconds) * 1000;
  const check = cadence > 0 ? Math.min(cadence, LIVE_CHECK_MAX_MS) : LIVE_CHECK_MAX_MS;
  const next = Math.max(5000, check);
  if (next !== livePollMs) {
    livePollMs = next;
    scheduleLivePoll();
  }
  repaintLive();
  renderLiveChip(body.live);
  syncChartsData(state.data, state.scorecard);
}

/* Everything that reads positions, and nothing that reads history. */
function repaintLive() {
  const d = state.data;
  renderHeader(d);
  renderHero(d);
  renderAllocation(d);
  renderHoldings(d);
  renderPositionWeight(d);
  renderSectorAllocation(d);
  renderPnl(d);
  renderCostBasisVsValue(d);
  renderPositionsTable(d);
  renderCashTable(d);
  renderFooter(d);
}

function renderLiveChip(live) {
  const chip = $("#chip-live");
  if (!chip) return;
  if (!live) {
    chip.hidden = true;
    return;
  }
  chip.hidden = false;
  const txt = chip.querySelector(".txt");
  const kind = live.market;
  chip.className = `chip live-chip ${kind}`;
  const missing = (live.missing || []).map((row) => row.symbol);
  chip.title = missing.length
    ? `No live price for ${missing.join(", ")} — those rows still show the statement value`
    : "";
  const clock = (iso) => {
    const at = iso ? new Date(iso) : null;
    return at && !Number.isNaN(at.getTime())
      ? at.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })
      : "";
  };
  if (kind === "closed") {
    // The newest quote is the session that actually priced this book; the
    // statement date would point at the previous close and read as fresher.
    const newest = (live.quotes || []).reduce(
      (best, q) => (!best || (q.quote_time || "") > best ? q.quote_time || best : best),
      null
    );
    const day = newest || live.last_close?.as_of;
    txt.textContent = day
      ? `Market closed · last prices ${fmt.date(day, { month: "short", day: "numeric" })}`
      : "Market closed";
    return;
  }
  if (kind === "failed") {
    // `live.as_of` on a failed build is the moment we tried, not the moment
    // prices were last good. Name the last good time, or nothing at all.
    const last = clock(liveGoodAt);
    txt.textContent = last ? `Prices unavailable · last ${last}` : "Prices unavailable";
    return;
  }
  const at = clock(live.as_of);
  txt.textContent = at ? `Delayed ~15 min · updated ${at}` : "Delayed ~15 min";
}

function setBusy(busy) {
  const btn = $("#sync");
  btn.disabled = busy;
  btn.textContent = busy ? "Syncing..." : "Sync now";
}

function showError(message) {
  const box = $("#error");
  box.innerHTML = `<span class="icon">&#9888;</span><div><strong>Sync problem.</strong> ${escapeHtml(message)}</div>`;
  box.hidden = false;
}

function clearError() {
  $("#error").hidden = true;
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]),
  );
}

/* ----------------------------------------------------------------- render */

function render() {
  const d = state.data;
  if (!d) return;
  renderHeader(d);
  renderWarnings(d);
  renderHero(d);
  renderNav(d);
  renderAllocation(d);
  renderHoldings(d);
  renderPositionWeight(d);
  renderSectorAllocation(d);
  renderPnl(d);
  renderCostBasisVsValue(d);
  renderPositionsTable(d);
  renderScorecard();
  renderCashTable(d);
  renderTradesTable(d);
  renderFooter(d);

  // The Beta tile needs SPY history that the "Compare" toggle otherwise
  // only fetches on demand; kick it off here so the tile fills in shortly
  // after load without the user having to click anything. Cached after the
  // first call, so this is a no-op on every render after the first.
  ensureBenchmarksLoaded().then(() => renderHero(state.data));
}

function renderHeader(d) {
  const account = d.summary.account_id
    ? `${d.summary.account_id}${d.summary.account_alias ? ` · ${d.summary.account_alias}` : ""}`
    : "No account";
  $("#chip-account").textContent = account;

  const live = d.provider !== "demo";
  const dot = $("#chip-provider .dot");
  dot.className = `dot ${live ? "live" : "demo"}`;
  $("#chip-provider .txt").textContent =
    d.provider === "demo"
      ? "Sample data"
      : d.provider === "flex"
        ? "Flex Web Service"
        : "Client Portal (live)";

  const fetched = d.fetched_at ? new Date(d.fetched_at) : null;
  $("#chip-sync").textContent = fetched
    ? `Synced ${fetched.toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}`
    : "Never synced";
}

function renderWarnings(d) {
  const box = $("#warnings");
  const items = d.warnings || [];
  if (!items.length) {
    box.hidden = true;
    return;
  }
  box.innerHTML =
    `<span class="icon">&#9432;</span><div>${items.map(escapeHtml).join("<br>")}</div>`;
  box.hidden = false;
}

function renderHero(d) {
  const s = d.summary;
  const c = state.currency;
  $("#hero-nav").textContent = fmt.currency(s.net_liquidation, c);

  // Which trading day this number is actually from -- the IBKR app's own
  // "current balance" view sits frozen at the last close until the next
  // session opens, which reads as a mismatch if you don't know which day
  // you're looking at. Falls back to the last point on hand if there's too
  // little history yet for nav_metrics to have set end_date.
  const asOfDate = d.nav.end_date || (d.nav.points && d.nav.points.length
    ? d.nav.points[d.nav.points.length - 1].as_of
    : null);
  const liveClose = state.live?.last_close?.as_of || null;
  $("#hero-asof").textContent = asOfDate
    ? liveClose
      ? `Flex close ${fmt.date(liveClose, { month: "short", day: "numeric", year: "numeric" })}`
      : `as of ${fmt.date(asOfDate, { month: "short", day: "numeric", year: "numeric" })}`
    : "";

  const delta = $("#hero-delta");
  const up = s.day_change >= 0;
  delta.className = `delta ${up ? "up" : "down"}`;
  delta.textContent = s.day_change
    ? `${up ? "▲" : "▼"} ${fmt.currency(Math.abs(s.day_change), c)} (${fmt.signedPct(s.day_change_pct)}) ${
        state.live?.last_close?.as_of
          ? `since ${fmt.date(state.live.last_close.as_of, { month: "short", day: "numeric" })}`
          : "vs prior close"
      }`
    : "";

  const pnlUp = s.unrealized_pnl >= 0;

  const losingPositions = d.positions.filter((p) => p.unrealized_pnl < 0);
  const totalLosses = losingPositions.reduce((sum, p) => sum + p.unrealized_pnl, 0);
  const winningPositions = d.positions.filter((p) => p.unrealized_pnl > 0);
  const totalProfits = winningPositions.reduce((sum, p) => sum + p.unrealized_pnl, 0);

  // Max/min over whatever window the NAV chart's own range buttons currently
  // show -- not the full history -- so this tile always answers "for the
  // period I'm looking at", same as the chart above it.
  const rangePoints = navPointsForRange(d);
  const navValues = rangePoints.map((p) => p.nav).filter((v) => v !== null && v !== undefined);
  const maxNavPoint = navValues.length
    ? rangePoints.find((p) => p.nav === Math.max(...navValues))
    : null;
  const minNavPoint = navValues.length
    ? rangePoints.find((p) => p.nav === Math.min(...navValues))
    : null;

  const positionCount = d.concentration.position_count;

  // Each position's own share of NLV, plus the mean of those exact numbers
  // -- so "average position size" and the above/below split below can never
  // quietly disagree with each other over rounding or which total they used.
  const positionsWithNlvShare = d.positions.map((p) => ({
    ...p,
    pct_of_nlv: s.net_liquidation ? (Math.abs(p.market_value) / s.net_liquidation) * 100 : 0,
  }));
  const avgPositionPct = positionsWithNlvShare.length
    ? positionsWithNlvShare.reduce((sum, p) => sum + p.pct_of_nlv, 0) / positionsWithNlvShare.length
    : 0;
  const abovePositions = positionsWithNlvShare
    .filter((p) => p.pct_of_nlv > avgPositionPct)
    .sort((a, b) => b.pct_of_nlv - a.pct_of_nlv);
  const belowPositions = positionsWithNlvShare
    .filter((p) => p.pct_of_nlv <= avgPositionPct)
    .sort((a, b) => b.pct_of_nlv - a.pct_of_nlv);

  const totalCostBasis = d.positions.reduce((sum, p) => sum + (p.cost_basis || 0), 0);
  const costBasisGainPct = totalCostBasis ? (s.unrealized_pnl / totalCostBasis) * 100 : 0;

  const winners = winningPositions.length;
  const winRatePct = d.positions.length ? (winners / d.positions.length) * 100 : 0;

  // Same range as the Max/Min NLV tiles above -- start and end of whatever
  // window the NAV chart is currently showing, not the full history.
  const periodStartNav = rangePoints.length ? rangePoints[0].nav : null;
  const periodEndNav = rangePoints.length ? rangePoints[rangePoints.length - 1].nav : null;
  const periodChange = periodStartNav && periodEndNav ? periodEndNav - periodStartNav : null;
  const periodChangePct = periodStartNav ? ((periodEndNav / periodStartNav) - 1) * 100 : null;

  // SPY/QQQ over that exact same window -- "how did the market do while my
  // NAV did what it did" -- using whatever benchmark history render()'s
  // eager ensureBenchmarksLoaded() call has fetched by now.
  const spyPeriodReturnPct = computeBenchmarkPeriodReturnPct("SPY", rangePoints);
  const qqqPeriodReturnPct = computeBenchmarkPeriodReturnPct("QQQ", rangePoints);

  // US estate-tax situs: IBKR's own issuerCountryCode already tells us the
  // issuer's country of incorporation (not the listing exchange or trading
  // currency), which is exactly the test IRC 2104/2105 uses -- stock of a
  // US-incorporated company or a US-domiciled fund is US-situs; a foreign
  // company's stock or ADR, and an Irish/Luxembourg UCITS ETF, is not, no
  // matter where or in what currency it trades. This is a best-effort read
  // of that one field, not tax advice -- a redomiciled issuer or a data gap
  // could still throw it off, so treat it as a tracking aid, not a verdict.
  const usSitusValue = d.positions
    .filter((p) => (p.country || "").toUpperCase() === "US")
    .reduce((sum, p) => sum + p.market_value, 0);
  const usSitusExemption = 60000;

  const beta = computePortfolioBeta(d);

  // Entered by hand in .env (IBKR_TOTAL_DEPOSITED), never in source code --
  // see config.py for why this can't be fetched reliably from IBKR itself.
  const totalDeposited = d.total_deposited || 0;
  const depositReturnPct = totalDeposited
    ? ((s.net_liquidation - totalDeposited) / totalDeposited) * 100
    : null;
  const betaNote = beta !== null
    ? "Empirical, from daily NAV vs. SPY"
    : state.benchmarks
      ? "Benchmark data unavailable right now"
      : "Loading benchmark history...";

  const tiles = [
    // --- Size & composition ---
    { label: "Securities", value: fmt.currency(s.securities_gross_value, c),
      note: `${d.concentration.position_count} positions` },
    { label: "Cash", value: fmt.currency(s.total_cash, c),
      note: `${d.cash.length} ${d.cash.length === 1 ? "currency" : "currencies"}` },
    { label: "Top 5 weight", value: fmt.pct(d.concentration.top5_pct, 1),
      note: `Behaves like ${fmt.number(d.concentration.effective_holdings, 1)} equal positions` },
    { label: "Avg. position size", value: fmt.pct(avgPositionPct, 2),
      note: `${positionCount} holdings · share of NLV` },
    { label: "Above avg. position", value: `${abovePositions.length}`,
      note: `of ${positionCount} · click to see which`,
      onClick: () => openPositionListDrilldown(
        "Above-average position size",
        `${abovePositions.length} of ${positionCount} positions, each over ${fmt.pct(avgPositionPct, 2)} of NLV`,
        abovePositions,
      ) },
    { label: "Below avg. position", value: `${belowPositions.length}`,
      note: `of ${positionCount} · click to see which`,
      onClick: () => openPositionListDrilldown(
        "Below-average position size",
        `${belowPositions.length} of ${positionCount} positions, each at or under ${fmt.pct(avgPositionPct, 2)} of NLV`,
        belowPositions,
      ) },
    // --- Performance ---
    { label: "Unrealized P&L", value: fmt.currency(s.unrealized_pnl, c),
      note: `${pnlUp ? "Gain" : "Loss"} on open positions`, cls: pnlUp ? "up" : "down" },
    { label: "Realized P&L", value: fmt.currency(s.realized_pnl, c),
      note: "From closed trades", cls: s.realized_pnl >= 0 ? "up" : "down" },
    { label: "Total profits", value: fmt.currency(totalProfits, c),
      note: `${winningPositions.length} ${winningPositions.length === 1 ? "position" : "positions"} in the green`,
      cls: "up" },
    { label: "Total losses", value: fmt.currency(totalLosses, c),
      note: `${losingPositions.length} ${losingPositions.length === 1 ? "position" : "positions"} in the red`,
      cls: "down" },
    { label: "Win rate", value: fmt.pct(winRatePct, 1),
      note: `${winners} of ${d.positions.length} positions profitable` },
    { label: "Total cost basis", value: fmt.currency(totalCostBasis, c),
      note: `${fmt.signedPct(costBasisGainPct)} vs. cost basis`, cls: costBasisGainPct >= 0 ? "up" : "down" },
    { label: "Return on deposits", value: depositReturnPct === null ? "--" : fmt.signedPct(depositReturnPct, 1),
      note: totalDeposited
        ? `vs. ${fmt.currency(totalDeposited, c)} deposited`
        : "Set IBKR_TOTAL_DEPOSITED in .env",
      cls: depositReturnPct === null ? "" : depositReturnPct >= 0 ? "up" : "down" },
    // --- Over time ---
    { label: "Max NLV", value: fmt.currency(maxNavPoint ? maxNavPoint.nav : null, c),
      note: maxNavPoint ? `${state.navRange} range · ${fmt.date(maxNavPoint.as_of)}` : "No data for this range" },
    { label: "Min NLV", value: fmt.currency(minNavPoint ? minNavPoint.nav : null, c),
      note: minNavPoint ? `${state.navRange} range · ${fmt.date(minNavPoint.as_of)}` : "No data for this range" },
    { label: "Period return", value: periodChangePct === null ? "--" : fmt.signedPct(periodChangePct, 1),
      note: periodChange === null
        ? `${state.navRange} range`
        : `${periodChange >= 0 ? "+" : ""}${fmt.currency(periodChange, c)} · ${state.navRange} range`,
      cls: periodChange === null ? "" : periodChange >= 0 ? "up" : "down" },
    { label: "SPY period return", value: spyPeriodReturnPct === null ? "--" : fmt.signedPct(spyPeriodReturnPct, 1),
      note: spyPeriodReturnPct === null
        ? (state.benchmarks ? "No SPY data for this range" : "Loading benchmark history...")
        : benchmarkAsOfNote("SPY", rangePoints, "S&P 500"),
      cls: spyPeriodReturnPct === null ? "" : spyPeriodReturnPct >= 0 ? "up" : "down" },
    { label: "QQQ period return", value: qqqPeriodReturnPct === null ? "--" : fmt.signedPct(qqqPeriodReturnPct, 1),
      note: qqqPeriodReturnPct === null
        ? (state.benchmarks ? "No QQQ data for this range" : "Loading benchmark history...")
        : benchmarkAsOfNote("QQQ", rangePoints, "Nasdaq-100"),
      cls: qqqPeriodReturnPct === null ? "" : qqqPeriodReturnPct >= 0 ? "up" : "down" },
    { label: "Max drawdown", value: fmt.pct(d.nav.max_drawdown_pct, 1),
      note: d.nav.max_drawdown_date ? `Trough ${fmt.date(d.nav.max_drawdown_date)}` : "",
      cls: "down" },
    // --- Risk & tax ---
    { label: "Beta (vs S&P 500)", value: beta === null ? "--" : fmt.number(beta, 2),
      note: betaNote },
    { label: "US-situs value", value: fmt.currency(usSitusValue, c),
      note: `${fmt.pct((usSitusValue / usSitusExemption) * 100, 0)} of $60,000 estate-tax exemption`,
      cls: usSitusValue >= usSitusExemption ? "down" : "" },
  ];

  $("#tiles").innerHTML = tiles
    .map(
      (t, i) => `<div class="tile${t.onClick ? " clickable" : ""}"${t.onClick ? ` data-tile-index="${i}" role="button" tabindex="0"` : ""}>
        <div class="label">${t.label}</div>
        <div class="value ${t.cls || ""}">${t.value}</div>
        <div class="delta">${t.note || ""}</div>
      </div>`,
    )
    .join("");

  $$("#tiles .tile.clickable").forEach((el) => {
    const t = tiles[Number(el.dataset.tileIndex)];
    el.addEventListener("click", t.onClick);
    el.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        t.onClick();
      }
    });
  });
}

/* -------------------------------------------------------------- NAV chart */

const RANGE_DAYS = { "1W": 7, "1M": 30, "3M": 91, "6M": 182, "1Y": 365, "2Y": 730, ALL: Infinity };

function rangeCutoff(range) {
  const now = new Date();
  if (range === "YTD") return new Date(now.getFullYear(), 0, 1);
  if (range === "MTD") return new Date(now.getFullYear(), now.getMonth(), 1);
  if (range === "QTD") return new Date(now.getFullYear(), Math.floor(now.getMonth() / 3) * 3, 1);
  const days = RANGE_DAYS[range] ?? Infinity;
  if (!Number.isFinite(days)) return null;
  const cutoff = new Date();
  cutoff.setDate(cutoff.getDate() - days);
  return cutoff;
}

function navPointsForRange(d) {
  const points = d.nav.points || [];
  const cutoff = rangeCutoff(state.navRange);
  if (!cutoff || !points.length) return points;
  const filtered = points.filter((p) => new Date(`${p.as_of.slice(0, 10)}T00:00:00`) >= cutoff);
  // Never render a one-point line; fall back to the full series.
  return filtered.length >= 2 ? filtered : points;
}

const BENCHMARK_META = {
  SPY: { label: "S&P 500 (SPY)", color: "--series-2" },
  QQQ: { label: "Nasdaq-100 (QQQ)", color: "--series-3" },
};

/** The market's closes, fetched once and then kept in state for the life of
 * the page. force=true re-pulls them (and asks the server to bypass its own
 * one-a-day cache), which is what "Sync now" needs: the portfolio's NAV line
 * moves to today on every sync, and a benchmark copy left over from the day
 * the page was opened would leave the SPY/QQQ lines frozen behind it. */
async function ensureBenchmarksLoaded({ force = false } = {}) {
  if (state.benchmarks && !force) return state.benchmarks;
  try {
    const res = await fetch(force ? "/api/benchmarks?refresh=1" : "/api/benchmarks", {
      cache: "no-store",
    });
    const body = await res.json();
    if (res.ok) {
      state.benchmarks = body;
      state.benchmarksFetchedAt = Date.now();
    } else {
      state.benchmarks = {
        series: {},
        warnings: [body.error || `Could not load benchmark data (HTTP ${res.status}).`],
      };
    }
  } catch (err) {
    state.benchmarks = { series: {}, warnings: [`Could not reach the dashboard server: ${err.message}`] };
  }
  return state.benchmarks;
}

/* A dashboard tab is often left open for days. The browser keeps that copy of
 * the market data in memory for as long as the tab lives, so coming back to a
 * page opened last week would still show last week's SPY/QQQ closes even
 * though the server has newer ones. Returning to a tab whose copy is more than
 * half an hour old silently re-pulls the market data and redraws. */
const BENCHMARK_MAX_AGE_MS = 30 * 60 * 1000;

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || !state.data) return;
  ensureCurrentBuild();
  refreshLive();
  if (Date.now() - (state.benchmarksFetchedAt || 0) < BENCHMARK_MAX_AGE_MS) return;
  ensureBenchmarksLoaded({ force: true }).then(() => render());
});

/* Being looked at is the one moment a remembered page has to be brought up to
 * date. Safari will happily keep serving a cached copy of this page -- and of
 * the scripts it loads -- for days, so the page asks the server which build it
 * currently has and moves itself onto that build when the answer differs. */
async function ensureCurrentBuild() {
  const here = document.documentElement.dataset.build;
  if (!here) return;
  let latest;
  try {
    const response = await fetch("/api/asset-version", { cache: "no-store" });
    if (!response.ok) return;
    latest = (await response.json()).version;
  } catch {
    return; // offline or mid-restart; the page still works with what it has
  }
  if (!latest || latest === here) return;
  // One attempt per build, so a server that cannot serve the new URL never
  // turns into a reload loop.
  const guard = `build-reload:${latest}`;
  if (sessionStorage.getItem(guard)) return;
  sessionStorage.setItem(guard, "1");
  location.replace(`/?v=${encodeURIComponent(latest)}`);
}

/**
 * Empirical beta against SPY: the slope of the portfolio's own daily NAV
 * moves against the S&P 500's, over whatever history the two series share.
 * This is a statistical read of how the book has actually behaved, not a
 * lookup of published per-stock betas -- and like every metric built on the
 * NAV series (see nav_metrics' own caveat), it is money-weighted, so a
 * large deposit or withdrawal day would show up as a return and skew it.
 * Returns null until benchmark history has loaded, or if the two series
 * don't share enough overlapping days for the estimate to mean anything.
 */
function computePortfolioBeta(d) {
  const benchPoints = state.benchmarks?.series?.SPY;
  if (!benchPoints || !benchPoints.length) return null;

  const benchByDate = new Map(benchPoints.map((p) => [p.as_of, p.close]));
  const aligned = (d.nav.points || [])
    .filter((p) => p.nav && benchByDate.has(p.as_of))
    .map((p) => ({ nav: p.nav, bench: benchByDate.get(p.as_of) }));

  const navReturns = [];
  const benchReturns = [];
  for (let i = 1; i < aligned.length; i++) {
    const prevNav = aligned[i - 1].nav;
    const prevBench = aligned[i - 1].bench;
    if (prevNav && prevBench) {
      navReturns.push(aligned[i].nav / prevNav - 1);
      benchReturns.push(aligned[i].bench / prevBench - 1);
    }
  }
  if (navReturns.length < 10) return null; // too little overlap for a meaningful estimate

  const mean = (arr) => arr.reduce((a, b) => a + b, 0) / arr.length;
  const meanNav = mean(navReturns);
  const meanBench = mean(benchReturns);
  let cov = 0;
  let varBench = 0;
  for (let i = 0; i < navReturns.length; i++) {
    cov += (navReturns[i] - meanNav) * (benchReturns[i] - meanBench);
    varBench += (benchReturns[i] - meanBench) ** 2;
  }
  return varBench ? cov / varBench : null;
}

/** A benchmark's closes inside the same window as the NAV chart's current
 * range -- not its own full history. Empty until benchmark data has loaded,
 * or if that symbol has no closes inside the window (e.g. a partly failed
 * benchmark fetch). */
function benchmarkWindow(symbol, rangePoints) {
  const benchPoints = state.benchmarks?.series?.[symbol];
  if (!benchPoints || !benchPoints.length || rangePoints.length < 2) return [];
  const start = rangePoints[0].as_of;
  const end = rangePoints[rangePoints.length - 1].as_of;
  return benchPoints.filter((p) => p.as_of >= start && p.as_of <= end);
}

/** How a benchmark moved over the exact same window as the NAV chart's
 * current range. Returns null until benchmark data has loaded, or if that
 * symbol has no closes inside the window. */
function computeBenchmarkPeriodReturnPct(symbol, rangePoints) {
  const windowed = benchmarkWindow(symbol, rangePoints);
  if (windowed.length < 2) return null;

  const first = windowed[0].close;
  const last = windowed[windowed.length - 1].close;
  return first ? ((last / first) - 1) * 100 : null;
}

/** Note under the SPY/QQQ tiles: which trading day the market leg of the
 * comparison actually ends on, so a range whose benchmark history stops
 * early reads as "to Oct 28" instead of silently looking like a full-range
 * number. */
function benchmarkAsOfNote(symbol, rangePoints, label) {
  const windowed = benchmarkWindow(symbol, rangePoints);
  if (windowed.length < 2) return `No ${symbol} data for this range`;
  const last = windowed[windowed.length - 1].as_of;
  return `${label} · ${state.navRange} range · to ${fmt.date(last)}`;
}

/** [{as_of, <valueKey>}] -> [{as_of, y}] of % change from the first point. */
function normalizeToPctChange(points, valueKey) {
  const base = Number(points[0][valueKey]) || 0;
  return points.map((p) => ({
    as_of: p.as_of,
    y: base ? (Number(p[valueKey]) / base - 1) * 100 : 0,
  }));
}

function renderNav(d) {
  const points = navPointsForRange(d);
  const n = d.nav;

  // End with the date the plotted line actually reaches, so "how current is
  // this chart?" is answered by reading the card instead of hovering.
  const through = points.length ? ` · through ${fmt.date(points[points.length - 1].as_of)}` : "";
  $("#nav-sub").textContent = n.observations
    ? `${n.observations} observations · ${fmt.signedPct(n.total_return_pct)} total · ${fmt.pct(n.volatility_annualized_pct, 1)} annualized volatility${through}`
    : "";
  $("#nav-legend").hidden = !state.navCompare;

  if (state.views.nav === "table") {
    renderTableView("#nav-chart", ["Date", "NAV", "Cash", "Securities"],
      points.slice().reverse().map((p) => [
        fmt.date(p.as_of, { year: "numeric", month: "short", day: "numeric" }),
        fmt.currency(p.nav, state.currency),
        fmt.currency(p.cash, state.currency),
        fmt.currency(p.securities, state.currency),
      ]));
    return;
  }

  if (state.navCompare) {
    renderNavCompare(points);
    return;
  }

  lineChart(showChartView("#nav-chart"), {
    points,
    height: 300,
    currency: state.currency,
    valueLabel: "Net liquidation",
  });
}

async function renderNavCompare(points) {
  const container = showChartView("#nav-chart");
  const seriesList = [
    { label: "Your portfolio", color: "--series-1", points: normalizeToPctChange(points, "nav") },
  ];

  if (points.length >= 2) {
    const bench = await ensureBenchmarksLoaded();
    const start = points[0].as_of;
    const end = points[points.length - 1].as_of;
    for (const [symbol, meta] of Object.entries(BENCHMARK_META)) {
      const raw = (bench.series && bench.series[symbol]) || [];
      const windowed = raw.filter((p) => p.as_of >= start && p.as_of <= end);
      if (windowed.length >= 2) {
        seriesList.push({ label: meta.label, color: meta.color, points: normalizeToPctChange(windowed, "close") });
      }
    }
    // #nav-sub is rebuilt from scratch at the top of every renderNav() call,
    // so this never needs (or must not have) a "already showed it" guard --
    // one used to sit here and silently hid a real, still-true warning on
    // every render after the first (e.g. the next time a range button was
    // clicked), even though the underlying fetch was still failing.
    if (bench.warnings && bench.warnings.length) {
      $("#nav-sub").textContent += ` · ${bench.warnings[0]}`;
    }
  }

  // A stale chart from a previous render (e.g. still fetching benchmarks)
  // must not linger under the new one once this resolves.
  if (state.navCompare && state.views.nav !== "table") {
    multiLineChart(container, { series: seriesList, xKey: "as_of", height: 300 });
  }
}

/* -------------------------------------------------------- category color */

/**
 * Assign each distinct label its own categorical slot, in the order given
 * -- typically "largest first", so the biggest slice reads as slot 1.
 * Labels are free text (a sector name spelled however a broker statement
 * spells it, a ticker symbol), so this maps by identity rather than
 * matching against a fixed list of expected names: two different labels
 * never end up sharing a color just because neither was anticipated.
 *
 * Every distinct label gets a real slot -- nothing is folded into a mute
 * "Other" bucket here, because the caller means to show every one of them,
 * not to summarize a long tail. Past the 8 physically distinguishable
 * hues, slots repeat (slot 9 reuses slot 1's color); since these charts
 * always carry a legend and a table view, identity is never resting on
 * hue alone, so a repeated color past the eighth entry costs legibility
 * at a glance, not correctness. Adjacent entries in the caller's own
 * order never repeat, since consecutive indices are never in the same
 * mod-8 class -- the one guarantee a ring or an ordered bar list needs.
 */
function assignCategoryColors(labelsInOrder) {
  const colors = new Map();
  labelsInOrder.forEach((label, i) => {
    colors.set(label, `--series-${(i % 8) + 1}`);
  });
  return colors;
}

/* ------------------------------------------------------------- allocation */

const DIM_LABEL = {
  by_asset_class: "asset class",
  by_sector: "sector",
  by_security_type: "security type",
  by_currency: "currency",
  by_country: "country",
};

/* Which Position field each allocation dimension groups by -- used to find
   the holdings behind a group when it's clicked. */
const DIM_FIELD = {
  by_asset_class: "asset_class",
  by_sector: "sector",
  by_security_type: "security_type",
  by_currency: "currency",
  by_country: "country",
};

function renderAllocation(d) {
  const rows = d.allocation[state.allocationDim] || [];
  $("#alloc-sub").textContent = `${rows.length} ${DIM_LABEL[state.allocationDim]} groups`;
  $("#alloc-performance-dim").textContent = DIM_LABEL[state.allocationDim];
  const field = DIM_FIELD[state.allocationDim];
  const performanceRows = rows.map((row) => {
    const positions = d.positions.filter((p) => (p[field] || "Unclassified") === row.key);
    const costBasis = positions.reduce((sum, p) => sum + p.market_value - p.unrealized_pnl, 0);
    const pnl = row.unrealized_pnl || 0;
    return {
      label: row.label,
      unrealized_pnl: pnl,
      unrealized_pnl_pct: costBasis ? (pnl / costBasis) * 100 : 0,
    };
  });
  const gainCount = performanceRows.filter((r) => r.unrealized_pnl >= 0).length;
  $("#alloc-performance-sub").textContent =
    `${gainCount} in profit · ${performanceRows.length - gainCount} in loss · unrealized P&L`;
  divergingBarsV(showChartView("#alloc-performance-chart"), {
    rows: performanceRows,
    labelKey: "label",
    currency: state.currency,
    ariaLabel: `Unrealized performance by ${DIM_LABEL[state.allocationDim]}`,
  });

  if (state.views.alloc === "table") {
    renderTableView("#alloc-chart", ["Group", "Value", "Weight", "Holdings"],
      rows.map((r) => [
        r.label,
        fmt.currency(r.value, state.currency),
        fmt.pct(r.weight_pct, 1),
        String(r.count),
      ]));
    return;
  }

  // Each bar is a different named group (a sector, a currency, ...), same as
  // the Sector allocation donut -- giving every one its own color instead of
  // one flat hue makes them distinguishable at a glance, and a group's color
  // stays put across a sync (assigned by label, not by row position).
  const colors = assignCategoryColors(rows.map((r) => r.label));

  barsH(showChartView("#alloc-chart"), {
    rows,
    currency: state.currency,
    ariaLabel: `Allocation by ${DIM_LABEL[state.allocationDim]}`,
    secondary: (row) => `${fmt.pct(row.weight_pct, 1)} of book`,
    colorFor: (row) => colors.get(row.label),
    legend: rows.map((r) => ({ label: r.label, color: colors.get(r.label) })),
    onRowClick: (row) => openGroupDrilldown(state.allocationDim, row),
  });
}

function renderHoldings(d) {
  const rows = d.positions.map((p) => ({
    label: p.symbol,
    value: p.market_value,
    weight_pct: p.weight_pct,
    count: 1,
  }));
  $("#holdings-sub").textContent = `All ${rows.length} positions`;

  if (state.views.holdings === "table") {
    renderTableView("#holdings-chart", ["Symbol", "Market value", "Weight"],
      rows.map((r) => [r.label, fmt.currency(r.value, state.currency), fmt.pct(r.weight_pct, 1)]));
    return;
  }

  barsV(showChartView("#holdings-chart"), {
    rows,
    currency: state.currency,
    ariaLabel: "Holdings by market value",
    secondary: (row) => `${fmt.pct(row.weight_pct, 1)} of book`,
  });
}

function renderPnl(d) {
  const rows = sortByPositionSort(d.positions);

  const gains = rows.filter((r) => r.unrealized_pnl >= 0).length;
  $("#pnl-sub").textContent = `${gains} in profit · ${rows.length - gains} in loss`;

  if (state.views.pnl === "table") {
    renderTableView("#pnl-chart", ["Symbol", "Unrealized P&L", "Return", "Market value"],
      rows.map((r) => [
        r.symbol,
        fmt.currency(r.unrealized_pnl, state.currency),
        fmt.signedPct(r.unrealized_pnl_pct),
        fmt.currency(r.market_value, state.currency),
      ]));
    return;
  }

  divergingBarsV(showChartView("#pnl-chart"), { rows, currency: state.currency });
}

/** Part-to-whole: every open position's share of the book. Every holding
 * gets its own slice -- nothing is folded into an "Other" bucket -- so a
 * large book means many thin slices; the legend and the Table toggle carry
 * the exact figures regardless of how thin a slice gets. */
function renderPositionWeight(d) {
  const sorted = d.positions.slice().sort((a, b) => b.market_value - a.market_value);
  const colors = assignCategoryColors(sorted.map((p) => p.symbol));
  const rows = sorted.map((p) => ({ label: p.symbol, value: p.market_value, color: colors.get(p.symbol) }));

  $("#weight-sub").textContent = `All ${rows.length} positions`;

  if (state.views.weight === "table") {
    const total = rows.reduce((sum, r) => sum + r.value, 0) || 1;
    renderTableView("#weight-chart", ["Holding", "Market value", "Weight"],
      rows.map((r) => [r.label, fmt.currency(r.value, state.currency), fmt.pct((r.value / total) * 100, 1)]));
    return;
  }

  donutChart(showChartView("#weight-chart"), {
    rows,
    currency: state.currency,
    ariaLabel: "Portfolio weight by holding",
  });
}

/** Part-to-whole by sector: every position's market value, grouped into its
 * sector -- so this represents the entire book even though the ring only
 * ever has a handful of slices. Sourced from the same allocation totals as
 * the Allocation card's own sector view, not re-derived from a top-N list. */
function renderSectorAllocation(d) {
  const sectorRows = d.allocation.by_sector || [];
  const colors = assignCategoryColors(sectorRows.map((r) => r.label));
  const rows = sectorRows.map((r) => ({ label: r.label, value: r.value, color: colors.get(r.label) }));

  $("#sectorpie-sub").textContent = `${rows.length} ${rows.length === 1 ? "sector" : "sectors"} · ${d.positions.length} positions`;

  if (state.views.sectorpie === "table") {
    renderTableView("#sectorpie-chart", ["Sector", "Market value", "Weight", "Holdings"],
      sectorRows.map((r) => [r.label, fmt.currency(r.value, state.currency), fmt.pct(r.weight_pct, 1), String(r.count)]));
    return;
  }

  donutChart(showChartView("#sectorpie-chart"), {
    rows,
    currency: state.currency,
    ariaLabel: "Portfolio market value by sector",
    onSliceClick: (row) => openGroupDrilldown("by_sector", { key: row.label, label: row.label, value: row.value }),
  });
}

/* -------------------------------------------------------------- drilldown */

/** Every position belonging to one allocation group, with its share of that
 * group's total value attached (distinct from weight_pct, which is its
 * share of the whole book). */
function positionsForGroup(dim, key) {
  const field = DIM_FIELD[dim];
  const matches = state.data.positions.filter((p) => (p[field] || "Unclassified") === key);
  const groupTotal = matches.reduce((sum, p) => sum + Math.abs(p.market_value), 0) || 1;
  return matches
    .map((p) => ({ ...p, group_weight_pct: (Math.abs(p.market_value) / groupTotal) * 100 }))
    .sort((a, b) => Math.abs(b.market_value) - Math.abs(a.market_value));
}

/** Clicking a sector, currency, etc. shows the holdings behind it, without
 * leaving the dashboard. Groups with no positions (e.g. a pure cash slice
 * in the asset-class view) say so plainly rather than showing an empty table. */
function openGroupDrilldown(dim, row) {
  const key = row.key ?? row.label;
  const rows = positionsForGroup(dim, key);
  const overlay = $("#drilldown-overlay");
  $("#drilldown-title").textContent = row.label;
  // A group is not one stock, so the scorecard block has nothing to show.
  state.drilldownTicker = null;
  const chartBtn = $("#drilldown-open-chart");
  if (chartBtn) chartBtn.hidden = true;
  renderDrilldownScorecard(null);

  // The performance line is tied to a real allocation group; a cash-only
  // slice has no holdings to reprice, so it gets no chart at all.
  state.drilldown = DIM_FIELD[dim] ? { dim, key, label: row.label, days: 183 } : null;

  if (!rows.length) {
    state.drilldown = null; // a cash slice has no holdings to reprice
    $("#drilldown-sub").textContent = `${fmt.currency(row.value, state.currency)} · not tied to individual holdings.`;
    $("#drilldown-table").innerHTML = `<p class="empty">No open positions in this group -- likely a cash balance.</p>`;
    renderGroupPerformance();
    overlay.hidden = false;
    return;
  }

  $("#drilldown-sub").textContent =
    `${rows.length} ${rows.length === 1 ? "holding" : "holdings"} · ${fmt.currency(row.value, state.currency)} · ${fmt.pct(row.weight_pct ?? (rows.reduce((s, p) => s + p.weight_pct, 0)), 1)} of book`;

  $("#drilldown-table").innerHTML = `<table>
    <thead><tr><th>Symbol</th><th>Name</th><th>Market value</th><th>Share of group</th><th>Share of book</th></tr></thead>
    <tbody>${rows
      .map(
        (p) => `<tr>
          <td class="sym">${escapeHtml(p.symbol)}</td>
          <td class="desc" title="${escapeHtml(p.description)}">${escapeHtml(p.description)}</td>
          <td>${fmt.currency(p.market_value, state.currency)}</td>
          <td>${fmt.pct(p.group_weight_pct, 1)}</td>
          <td>${fmt.pct(p.weight_pct, 1)}</td>
        </tr>`,
      )
      .join("")}</tbody>
  </table>`;
  overlay.hidden = false;
  renderGroupPerformance();
}

/* ------------------------------------------- subcategory performance line */

const PERF_RANGE_LABELS = {
  31: "1M",
  92: "3M",
  183: "6M",
  366: "1Y",
  731: "2Y",
};

/** How this subcategory's holdings moved over the chosen window.
 *
 * The prices are daily closes cached server-side, so the first look at a
 * group waits on the network and every range switch after that does not. The
 * fetch is stamped with a request id: opening another group (or closing the
 * overlay) while one is in flight must not let the old reply draw itself over
 * the new one.
 */
async function renderGroupPerformance() {
  const box = $("#drilldown-perf");
  const container = $("#drilldown-perf-chart");
  const note = $("#drilldown-perf-note");
  const dd = state.drilldown;

  if (!dd) {
    box.hidden = true;
    teardown(container);
    container.innerHTML = "";
    return;
  }

  box.hidden = false;
  $("#drilldown-perf-sub").textContent = `Loading ${PERF_RANGE_LABELS[dd.days] || ""} price history...`;
  note.textContent = "";
  teardown(container);
  container.innerHTML = `<p class="empty">Loading price history...</p>`;

  const token = ++state.perfRequest;
  const params = new URLSearchParams({ dim: dd.dim, key: dd.key, days: String(dd.days) });
  let body;
  try {
    const res = await fetch(`/api/allocation/series?${params}`);
    body = await res.json();
  } catch (err) {
    if (token !== state.perfRequest) return;
    container.innerHTML = `<p class="empty">Could not load price history.</p>`;
    $("#drilldown-perf-sub").textContent = "";
    note.textContent = String(err.message || err);
    return;
  }
  if (token !== state.perfRequest) return; // a newer request took over

  if (body.error) {
    container.innerHTML = `<p class="empty">${escapeHtml(body.error)}</p>`;
    $("#drilldown-perf-sub").textContent = "";
    return;
  }

  if (!body.points || body.points.length < 2) {
    container.innerHTML = `<p class="empty">No price history for this group yet.</p>`;
    $("#drilldown-perf-sub").textContent =
      body.total ? `${body.covered} of ${body.total} holdings priced` : "";
    note.textContent = body.caveat || "";
    return;
  }

  const range = PERF_RANGE_LABELS[dd.days] || `${dd.days} days`;
  const covered = body.covered === body.total ? "" : ` · ${body.covered} of ${body.total} holdings priced`;
  $("#drilldown-perf-sub").textContent =
    `${fmt.currency(body.end_value, state.currency)} now · ${fmt.signedPct(body.return_pct)} over ${range}${covered}`;
  note.textContent = body.caveat || "";

  container.innerHTML = "";
  lineChart(container, {
    points: body.points,
    xKey: "as_of",
    yKey: "value",
    height: 200,
    currency: state.currency,
    valueLabel: `${dd.label} value`,
  });
}

function closeGroupDrilldown() {
  $("#drilldown-overlay").hidden = true;
  // Drop the group and silence any reply still in flight, so reopening a
  // different group never gets painted with the previous one's line.
  state.drilldown = null;
  state.drilldownTicker = null;
  state.perfRequest += 1;
  const chartBtn = $("#drilldown-open-chart");
  if (chartBtn) chartBtn.hidden = true;
  renderGroupPerformance();
  renderDrilldownScorecard(null);
}

/** Same overlay as openGroupDrilldown, for a tile whose "group" is an
 * arbitrary filter over the whole book (e.g. above/below average position
 * size) rather than one allocation dimension's value -- so there's no single
 * shared "group total" for a percent-of-group column, only each position's
 * own share of NLV. */
function openPositionListDrilldown(title, subtitle, rows) {
  const overlay = $("#drilldown-overlay");
  $("#drilldown-title").textContent = title;
  $("#drilldown-sub").textContent = subtitle;
  // Not an allocation group: there is nothing to reprice, so no chart.
  state.drilldown = null;
  state.drilldownTicker = null;
  const chartBtn = $("#drilldown-open-chart");
  if (chartBtn) chartBtn.hidden = true;
  renderGroupPerformance();
  renderDrilldownScorecard(null);

  if (!rows.length) {
    $("#drilldown-table").innerHTML = `<p class="empty">No positions to show.</p>`;
    overlay.hidden = false;
    return;
  }

  $("#drilldown-table").innerHTML = `<table>
    <thead><tr><th>Symbol</th><th>Name</th><th>Market value</th><th>Share of NLV</th></tr></thead>
    <tbody>${rows
      .map(
        (p) => `<tr>
          <td class="sym">${escapeHtml(p.symbol)}</td>
          <td class="desc" title="${escapeHtml(p.description)}">${escapeHtml(p.description)}</td>
          <td>${fmt.currency(p.market_value, state.currency)}</td>
          <td>${fmt.pct(p.pct_of_nlv, 2)}</td>
        </tr>`,
      )
      .join("")}</tbody>
  </table>`;
  overlay.hidden = false;
}

/** One holding's drill-down: the scorecard block sits at the top, above the
 * position's own numbers, and simply stays hidden when the scorecard has not
 * covered this ticker yet. */
function openHoldingDrilldown(symbol) {
  const pos = (state.data && state.data.positions ? state.data.positions : []).find(
    (p) => p.symbol === symbol,
  );
  if (!pos) return;

  const overlay = $("#drilldown-overlay");
  state.drilldown = null; // a single holding has no group performance line
  state.drilldownTicker = symbol;
  renderGroupPerformance();

  $("#drilldown-title").textContent = symbol;
  $("#drilldown-sub").textContent =
    `${pos.description || "Open position"} · ${fmt.currency(pos.market_value, state.currency)} · ${fmt.pct(pos.weight_pct, 1)} of book`;

  $("#drilldown-table").innerHTML = `<div class="table-scroll">
    <table>
      <thead><tr><th>Quantity</th><th>Last price</th><th>Market value</th><th>Weight</th><th>Cost basis</th><th>Unrealized</th><th>Return</th></tr></thead>
      <tbody><tr>
        <td>${fmt.number(pos.quantity, 2)}</td>
        <td>${fmt.number(pos.mark_price, 2)}</td>
        <td>${fmt.currency(pos.market_value, state.currency)}</td>
        <td>${fmt.pct(pos.weight_pct, 1)}</td>
        <td>${fmt.number(pos.cost_basis_price, 2)}</td>
        <td class="${pos.unrealized_pnl >= 0 ? "up" : "down"}">${fmt.currency(pos.unrealized_pnl, state.currency)}</td>
        <td class="${pos.unrealized_pnl_pct >= 0 ? "up" : "down"}">${fmt.signedPct(pos.unrealized_pnl_pct)}</td>
      </tr></tbody>
    </table>
  </div>`;

  renderDrilldownScorecard(symbol);
  const chartBtn = $("#drilldown-open-chart");
  if (chartBtn) chartBtn.hidden = false;
  overlay.hidden = false;
}

/** Two magnitudes per holding, side by side rather than netted -- what was
 * paid next to what it is worth now. The diverging P&L chart already shows
 * the *difference*; this shows the two numbers that difference comes from. */
function renderCostBasisVsValue(d) {
  const rows = sortByPositionSort(d.positions).map((p) => ({
    label: p.symbol,
    description: p.description,
    cost_basis: p.cost_basis,
    market_value: p.market_value,
  }));

  $("#costval-sub").textContent = `All ${rows.length} positions`;

  if (state.views.costval === "table") {
    renderTableView("#costval-chart", ["Symbol", "Cost basis", "Market value", "Change"],
      rows.map((r) => [
        r.label,
        fmt.currency(r.cost_basis, state.currency),
        fmt.currency(r.market_value, state.currency),
        fmt.signedPct(r.cost_basis ? (r.market_value / r.cost_basis - 1) * 100 : 0),
      ]));
    return;
  }

  groupedBarsV(showChartView("#costval-chart"), {
    rows,
    currency: state.currency,
    ariaLabel: "Cost basis compared with market value",
    series: [
      { key: "cost_basis", label: "Cost basis", color: "--series-1" },
      { key: "market_value", label: "Market value", color: "--series-2" },
    ],
  });
}

/**
 * Hand a chart container back to the chart.
 *
 * A chart and its table view both own the same container, and the chart
 * renderers only clear a stale <svg>. Without this, toggling back from the
 * table left the table in place and the chart was drawn above it.
 */
function showChartView(selector) {
  const container = $(selector);
  container.querySelector(".table-scroll")?.remove();
  return container;
}

/** The table view every chart falls back to -- identity is never color-only. */
function renderTableView(selector, headers, rows) {
  const container = $(selector);
  // Detach the chart before replacing the contents -- see teardown() in
  // charts.js for why an attached chart would redraw itself over this.
  teardown(container);
  container.querySelector("svg")?.remove();
  container.querySelector(".tooltip")?.remove();
  container.innerHTML = `<div class="table-scroll"><table>
      <thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead>
      <tbody>${rows
        .map((r) => `<tr>${r.map((c) => `<td>${escapeHtml(c)}</td>`).join("")}</tr>`)
        .join("")}</tbody>
    </table></div>`;
}

/* ----------------------------------------------------------------- tables */

const POSITION_COLUMNS = [
  { key: "symbol", label: "Symbol", type: "text" },
  { key: "description", label: "Name", type: "text", cls: "desc" },
  { key: "asset_class", label: "Class", type: "badge" },
  { key: "currency", label: "Ccy", type: "text" },
  { key: "quantity", label: "Qty", type: "number", digits: 0 },
  { key: "mark_price", label: "Mark", type: "price" },
  { key: "cost_basis_price", label: "Avg cost", type: "price" },
  { key: "market_value", label: "Market value", type: "money" },
  { key: "weight_pct", label: "Weight", type: "pct" },
  { key: "unrealized_pnl", label: "Unrealized P&L", type: "money", signed: true },
  { key: "unrealized_pnl_pct", label: "Return", type: "pct", signed: true },
  {
    key: "scorecard",
    label: "Scorecard",
    type: "scorecard",
    sortable: false,
    title: "Verdict from the Stock Scorecard app. The second line compares the last price with the app's own fair-value estimate.",
  },
];

/** Sorts positions by whatever column the Open positions table is currently
 * sorted on -- shared with the Cost basis chart so the two stay in lockstep
 * instead of the chart quietly keeping its own, different order. */
function sortByPositionSort(positions) {
  const { key, dir } = state.positionSort;
  return positions.slice().sort((a, b) => {
    const av = a[key];
    const bv = b[key];
    const cmp = typeof av === "string" ? av.localeCompare(bv) : (av ?? 0) - (bv ?? 0);
    return dir === "asc" ? cmp : -cmp;
  });
}

function renderPositionsTable(d) {
  const { key, dir } = state.positionSort;
  const rows = sortByPositionSort(d.positions);

  $("#positions-sub").textContent =
    `${rows.length} open positions · click a column to sort`;

  const head = POSITION_COLUMNS.map((c) => {
    // The scorecard column is a read-only verdict, not a sort key.
    if (c.sortable === false) {
      return `<th class="scorecard-head" title="${escapeHtml(c.title || "")}">${c.label}</th>`;
    }
    const active = c.key === key;
    const sortAttr = active ? ` aria-sort="${dir === "asc" ? "ascending" : "descending"}"` : "";
    const arrow = active ? (dir === "asc" ? "▲" : "▼") : "▾";
    return `<th class="sortable" data-key="${c.key}"${sortAttr}>${c.label}<span class="arrow">${arrow}</span></th>`;
  }).join("");

  // Rows without a live quote keep the statement value; say so on the row
  // itself, not only in the chip's tooltip.
  const stale = new Set((state.live?.missing || []).map((row) => row.symbol));
  const body = rows
    .map((r) => {
      const tag = stale.has(r.symbol)
        ? ' class="no-live" title="No live price — showing the statement value"'
        : "";
      return `<tr${tag}>${POSITION_COLUMNS.map((c) => cell(r, c)).join("")}</tr>`;
    })
    .join("");

  $("#positions-table").innerHTML =
    `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;

  $$("#positions-table th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const nextKey = th.dataset.key;
      state.positionSort =
        state.positionSort.key === nextKey
          ? { key: nextKey, dir: state.positionSort.dir === "asc" ? "desc" : "asc" }
          : { key: nextKey, dir: "desc" };
      renderPositionsTable(state.data);
      renderCostBasisVsValue(state.data);
      renderPnl(state.data);
    });
  });

  // Opening a single holding reuses the drill-down overlay; its scorecard
  // block reads the item for this ticker when one exists.
  $$("#positions-table .holding-link").forEach((btn) => {
    btn.addEventListener("click", () => openHoldingDrilldown(btn.dataset.symbol));
  });
  $$("#positions-table .holding-chart-btn").forEach((btn) => {
    btn.addEventListener("click", () => openHoldingChart(btn.dataset.chartSymbol));
  });
}

const CHART_ICON_SVG = `<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M4 3v10M4 5.5v5"/><rect x="2.5" y="5.5" width="3" height="5" fill="currentColor" stroke="none"/><path d="M11.5 2.5v11"/><rect x="10" y="4.5" width="3" height="5.5" fill="currentColor" stroke="none"/></svg>`;

function cell(row, col) {
  const value = row[col.key];
  const c = state.currency;
  switch (col.type) {
    case "badge":
      return `<td><span class="badge">${escapeHtml(value ?? "")}</span></td>`;
    case "money": {
      const cls = col.signed ? (value >= 0 ? "up" : "down") : "";
      return `<td class="${cls}">${fmt.currency(value, c)}</td>`;
    }
    case "price":
      return `<td>${fmt.number(value, 2)}</td>`;
    case "number":
      return `<td>${fmt.number(value, col.digits ?? 0)}</td>`;
    case "pct": {
      const cls = col.signed ? (value >= 0 ? "up" : "down") : "";
      const text = col.signed ? fmt.signedPct(value, 1) : fmt.pct(value, 1);
      return `<td class="${cls}">${text}</td>`;
    }
    case "scorecard":
      return scorecardCell(row);
    default: {
      if (col.key === "symbol") {
        const sym = escapeHtml(value ?? "");
        return `<td class="sym"><span class="sym-cell"><button type="button" class="holding-link" data-symbol="${sym}" title="Open ${sym}">${sym}</button><button type="button" class="holding-chart-btn" data-chart-symbol="${sym}" title="Open chart for ${sym}" aria-label="Open chart for ${sym}">${CHART_ICON_SVG}</button></span></td>`;
      }
      const cls = col.cls || "";
      return `<td class="${cls}" title="${escapeHtml(value ?? "")}">${escapeHtml(value ?? "")}</td>`;
    }
  }
}

/* ------------------------------------------------------------- scorecard */

/* The Stock Scorecard runs as a separate local app and exposes a cached read
   API. Everything below is an optional layer: a missing reply, an offline
   app or an empty items map must leave the rest of the dashboard untouched. */

const SCORECARD_DEFAULT_URL = "https://stock-scorecard.mooo.com";
const SCORECARD_POLL_MS = 3000;

function scorecardUrl(value) {
  const url = String(value || "");
  return /^https?:\/\//i.test(url) ? url : "";
}

function scorecardItemFor(ticker) {
  if (!ticker) return null;
  const items = (state.scorecard && state.scorecard.items) || {};
  const wanted = String(ticker).toUpperCase();
  if (items[ticker]) return items[ticker];
  const key = Object.keys(items).find((k) => k.toUpperCase() === wanted);
  return key ? items[key] : null;
}

function scorecardCheckedLabel(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return `checked ${date.toLocaleString("en-US", {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  })}`;
}

/** One chip, colour-coded by verdict_kind, with the verdict itself always
 * spelled out so the meaning never rests on colour alone. */
function verdictChipHtml(item) {
  if (!item) return `<span class="verdict-chip muted">—</span>`;
  if (item.state === "pending") {
    return `<span class="verdict-chip muted">checking…</span>`;
  }
  if (item.state === "error" || item.state === "unsupported") {
    const why = item.error || "No scorecard data for this holding.";
    return `<span class="verdict-chip muted" title="${escapeHtml(why)}">—</span>`;
  }
  if (!item.verdict) return `<span class="verdict-chip muted">—</span>`;
  const kind = ["good", "neutral", "warn", "bad"].includes(item.verdict_kind)
    ? item.verdict_kind
    : "neutral";
  const title = item.stale ? ` title="Scorecard data may be stale."` : "";
  return `<span class="verdict-chip ${kind}"${title}>${escapeHtml(item.verdict)}</span>`;
}

/** Last column of the Open positions table. Never colour-only: a verdict
 * chip and a "vs value" line are both text. */
function scorecardCell(row) {
  const item = scorecardItemFor(row.symbol);
  if (!item) return `<td class="scorecard-cell">—</td>`;
  if (item.state === "pending") {
    return `<td class="scorecard-cell"><span class="verdict-chip muted">checking…</span></td>`;
  }
  if (item.state === "error" || item.state === "unsupported") {
    const why = item.error || "No scorecard data for this holding.";
    return `<td class="scorecard-cell" title="${escapeHtml(why)}">—</td>`;
  }
  const line = typeof item.dev_pct === "number"
    ? `${fmt.signedPct(item.dev_pct, 0)} vs value`
    : "not scored";
  // A holding outside the scorecard's S&P 500 screen gets price data but no
  // verdict; say so in the tooltip rather than leaving a bare dash.
  const why = item.verdict
    ? ""
    : "Not in the scorecard's S&P 500 screen, so there is no verdict for it.";
  const notes = [item.stale ? "Scorecard data may be stale." : "", why].filter(Boolean);
  const title = notes.length ? ` title="${escapeHtml(notes.join(" "))}"` : "";
  return `<td class="scorecard-cell"${title}>
    ${verdictChipHtml(item)}
    <span class="dev-line">${escapeHtml(line)}</span>
  </td>`;
}

/** Repaint only the verdict cells after a poll, so the table keeps its sort,
 * hover state and listeners instead of being rebuilt under the pointer. */
function refreshScorecardCells() {
  $$("#positions-table tbody tr").forEach((tr) => {
    const link = tr.querySelector(".holding-link");
    const cell = tr.lastElementChild;
    if (!link || !cell || !cell.classList.contains("scorecard-cell")) return;
    cell.outerHTML = scorecardCell({ symbol: link.dataset.symbol });
  });
}

function scorecardNeedsAttention(item) {
  if (!item || item.state !== "ok") return false;
  if (item.verdict_kind === "bad" || item.verdict_kind === "warn") return true;
  if (item.sharia === "fail") return true;
  if (typeof item.dev_pct === "number" && item.dev_pct >= 15) return true;
  if (typeof item.quality === "number" && item.quality < 50) return true;
  return false;
}

/** Worst deviation first (furthest above the scorecard's own value), then
 * the weakest quality score, then non-halal names. */
function scorecardAttentionItems(items) {
  return Object.values(items || {})
    .filter(scorecardNeedsAttention)
    .sort((a, b) => {
      const aDev = typeof a.dev_pct === "number" ? a.dev_pct : -1e9;
      const bDev = typeof b.dev_pct === "number" ? b.dev_pct : -1e9;
      if (bDev !== aDev) return bDev - aDev;
      const aQuality = typeof a.quality === "number" ? a.quality : 1e9;
      const bQuality = typeof b.quality === "number" ? b.quality : 1e9;
      if (aQuality !== bQuality) return aQuality - bQuality;
      const aFail = a.sharia === "fail" ? 0 : 1;
      const bFail = b.sharia === "fail" ? 0 : 1;
      if (aFail !== bFail) return aFail - bFail;
      return String(a.ticker || "").localeCompare(String(b.ticker || ""));
    });
}

function scorecardTiles(summary) {
  const c = state.currency;
  const s = summary || {};
  const total = Number(s.total_value) || 0;
  const covered = Number(s.covered_value) || 0;
  const avoid = Number(s.avoid_value) || 0;
  const expensive = Number(s.expensive_value) || 0;
  const threshold = Number(s.us_situs_threshold) || 60000;
  const usValue = Number(s.us_situs_value) || 0;
  const coveredPct = typeof s.covered_pct === "number"
    ? s.covered_pct
    : (total ? (covered / total) * 100 : 0);

  const groups = Array.isArray(s.avoid_breakdown) ? s.avoid_breakdown : [];
  const namedGroup = (group) => {
    const tickers = Array.isArray(group.tickers) ? group.tickers : [];
    if (!tickers.length) return group.verdict;
    const shown = tickers.slice(0, 3).join(", ");
    const extra = tickers.length > 3 ? ` +${tickers.length - 3}` : "";
    return `${group.verdict}: ${shown}${extra}`;
  };
  const avoidNote = groups.length
    ? groups.map(namedGroup).join(" · ")
    : avoid > 0
      ? "Flagged bad by the scorecard"
      : "Nothing flagged to avoid";

  return [
    {
      label: "Book covered",
      value: fmt.pct(coveredPct, 1),
      note: `${fmt.currency(covered, c)} of ${fmt.currency(total, c)}`,
    },
    {
      label: "Value to avoid",
      value: fmt.currency(avoid, c),
      // The scorecard's "bad" band is Avoid, Speculative *and* Overpriced, so
      // name whichever ones actually produced this number.
      note: avoidNote,
      cls: avoid > 0 ? "down" : "",
    },
    {
      label: "Priced ≥15% above value",
      value: fmt.currency(expensive, c),
      note: expensive > 0 ? "Above the scorecard's own value" : "Nothing that expensive",
      cls: expensive > 0 ? "down" : "",
    },
    {
      label: "US-situs value",
      value: fmt.currency(usValue, c),
      note: `${fmt.pct(usValue / threshold * 100, 0)} of ${fmt.currency(threshold, c)} threshold`,
      cls: usValue >= threshold ? "down" : "",
    },
  ];
}

function scorecardTilesHtml(summary) {
  return `<div class="tiles scorecard-tiles">${scorecardTiles(summary)
    .map(
      (t) => `<div class="tile">
        <div class="label">${escapeHtml(t.label)}</div>
        <div class="value ${t.cls || ""}">${escapeHtml(t.value)}</div>
        <div class="delta">${escapeHtml(t.note || "")}</div>
      </div>`,
    )
    .join("")}</div>`;
}

function scorecardAttentionHtml(items) {
  const rows = scorecardAttentionItems(items);
  if (!rows.length) {
    return `<p class="empty scorecard-empty">No names need attention right now.</p>`;
  }

  const body = rows
    .map((item) => {
      const ticker = item.ticker || "—";
      const url = scorecardUrl(item.report_url);
      const name = url
        ? `<a class="scorecard-name" href="${escapeHtml(url)}" target="_blank" rel="noopener" title="Open the full Stock Scorecard report for ${escapeHtml(ticker)}">${escapeHtml(ticker)}<span aria-hidden="true"> ↗</span></a>`
        : escapeHtml(ticker);
      const dev = typeof item.dev_pct === "number" ? item.dev_pct : null;
      const devText = dev === null ? "—" : fmt.signedPct(dev, 0);
      const devCls = dev === null ? "" : dev >= 15 ? "down" : dev <= -15 ? "up" : "";
      const quality = typeof item.quality === "number" ? `${item.quality}` : "—";
      const sharia = item.sharia === "pass"
        ? "Pass"
        : item.sharia === "fail"
          ? "Fail"
          : item.sharia === "unclear"
            ? "Unclear"
            : "—";
      const shariaCls = item.sharia === "fail" ? "down" : item.sharia === "pass" ? "up" : "";
      return `<tr>
        <td class="sym">${name}</td>
        <td>${verdictChipHtml(item)}</td>
        <td class="${devCls}">${devText}</td>
        <td>${quality}</td>
        <td class="${shariaCls}">${sharia}</td>
      </tr>`;
    })
    .join("");

  return `<div class="table-scroll scorecard-table-wrap">
    <table class="scorecard-table">
      <thead><tr><th>Holding</th><th>Verdict</th><th>vs value</th><th>Quality</th><th>Sharia</th></tr></thead>
      <tbody>${body}</tbody>
    </table>
  </div>`;
}

function renderScorecard() {
  const sub = $("#scorecard-sub");
  const box = $("#scorecard-body");
  if (!sub || !box) return;

  const sc = state.scorecard;
  if (!sc) {
    sub.textContent = "Checking...";
    box.innerHTML = `<p class="empty scorecard-empty">Checking the Stock Scorecard app...</p>`;
    return;
  }

  const appUrl = scorecardUrl(sc.app_url) || SCORECARD_DEFAULT_URL;
  const status = sc.status || "running";
  setScorecardRefreshBusy(status === "running");

  if (status === "backend-stale") {
    sub.textContent = "";
    box.innerHTML = `<div class="scorecard-notice">
      <span class="scorecard-notice-text">This page is newer than the running dashboard server, which has no scorecard endpoint yet. Restart the dashboard (quit it, then start it again) and reload this page.</span>
    </div>`;
    return;
  }

  if (status === "offline") {
    sub.textContent = "";
    box.innerHTML = `<div class="scorecard-notice">
      <span class="scorecard-notice-text">Stock Scorecard app is offline at <code>${escapeHtml(appUrl)}</code>.</span>
      <button type="button" data-scorecard-refresh data-label="Re-check">Re-check</button>
    </div>`;
    return;
  }

  const progress = sc.progress || {};
  const done = Number(progress.done) || 0;
  const total = Number(progress.total) || 0;
  const checked = scorecardCheckedLabel(sc.checked_at);

  if (status === "ok") {
    sub.textContent = checked || "Checked";
  } else {
    sub.textContent = total ? `checking ${done} of ${total}` : "checking...";
  }

  let html = "";
  if (status !== "ok") {
    const pct = total ? Math.round((done / total) * 100) : 0;
    html += `<div class="scorecard-progress">
      <span>checking ${done} of ${total || "?"}</span>
      <span class="track" role="progressbar" aria-valuemin="0" aria-valuemax="${total || 0}" aria-valuenow="${done}">
        <span class="fill" style="width:${pct}%"></span>
      </span>
    </div>`;
  } else {
    html += scorecardTilesHtml(sc.summary);
  }

  // While a scan runs, show any verdicts already in hand; on the finished
  // pass, say so plainly when nothing needs attention.
  const attention = scorecardAttentionItems(sc.items);
  if (status === "ok" || attention.length) {
    html += scorecardAttentionHtml(sc.items);
  }
  box.innerHTML = html;
}

/** The block at the top of a single holding's drill-down. Group drill-downs
 * have no single ticker, so it stays hidden for those. */
function renderDrilldownScorecard(ticker) {
  const box = $("#drilldown-scorecard");
  if (!box) return;
  const item = scorecardItemFor(ticker);
  if (!item || item.state !== "ok") {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }

  const fact = (label, value, cls = "") =>
    `<div class="scorecard-fact"><span class="label">${escapeHtml(label)}</span><span class="val ${cls}">${value}</span></div>`;
  const sharia = item.sharia === "pass"
    ? "Pass"
    : item.sharia === "fail"
      ? "Fail"
      : item.sharia === "unclear"
        ? "Unclear"
        : "—";
  const shariaCls = item.sharia === "fail" ? "down" : item.sharia === "pass" ? "up" : "";
  const situs = item.situs === "US" ? "US-situs" : item.situs === "foreign" ? "Foreign" : "—";
  const insider = item.insider || {};
  const buys = Number(insider.buys) || 0;
  const sells = Number(insider.sells) || 0;
  const nextEarnings = item.next_earnings
    ? fmt.date(item.next_earnings, { year: "numeric", month: "short", day: "numeric" })
    : "—";
  const flags = Array.isArray(item.flags) ? item.flags.filter(Boolean) : [];
  const url = scorecardUrl(item.report_url);
  const checked = scorecardCheckedLabel(item.fetched_at);

  box.innerHTML = `
    <div class="scorecard-panel-head">
      <h4>Stock Scorecard</h4>
      ${verdictChipHtml(item)}
      ${item.stale ? `<span class="scorecard-stale">stale</span>` : ""}
      <span class="spacer"></span>
      ${checked ? `<span class="scorecard-checked">${escapeHtml(checked)}</span>` : ""}
    </div>
    <div class="scorecard-facts">
      ${fact("Price vs base value", `${fmt.number(item.price, 2)} vs ${fmt.number(item.base, 2)} (${fmt.signedPct(item.dev_pct, 1)})`)}
      ${fact("Quality", item.quality === null || item.quality === undefined ? "—" : `${fmt.number(item.quality, 0)} / 100`)}
      ${fact("Business", item.business === null || item.business === undefined ? "—" : `${fmt.number(item.business, 0)} / 100`)}
      ${fact("Sharia", escapeHtml(sharia), shariaCls)}
      ${fact("US situs", escapeHtml(situs))}
      ${fact("Next earnings", escapeHtml(nextEarnings))}
      ${fact("Insider, 6 months", `${buys} ${buys === 1 ? "buy" : "buys"} · ${sells} ${sells === 1 ? "sell" : "sells"}`)}
    </div>
    <div class="scorecard-flags-wrap">
      <span class="label">Flags</span>
      ${flags.length
        ? `<ul class="scorecard-flags">${flags.map((f) => `<li>${escapeHtml(f)}</li>`).join("")}</ul>`
        : `<span class="scorecard-flags-none">None flagged.</span>`}
    </div>
    ${url ? `<a class="scorecard-report" href="${escapeHtml(url)}" target="_blank" rel="noopener">Open the full report ↗</a>` : ""}
  `;
  box.hidden = false;
}

/* ------------------------------------------------- scorecard data & polling */

async function loadScorecard() {
  if (state.scorecardFetching) return;
  state.scorecardFetching = true;
  const token = ++state.scorecardRequest;
  try {
    const res = await fetch("/api/scorecard", { cache: "no-store" });
    // A 404 means this browser is talking to an older dashboard server that
    // predates the scorecard endpoint -- a different problem from the
    // scorecard app being down, and fixed by restarting the dashboard.
    if (res.status === 404) {
      if (token !== state.scorecardRequest) return;
      markScorecardBackendStale();
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = await res.json();
    if (token !== state.scorecardRequest) return;
    if (!body || typeof body !== "object") throw new Error("Unexpected scorecard reply");
    state.scorecard = body;
  } catch (err) {
    if (token !== state.scorecardRequest) return;
    markScorecardOffline(err);
  } finally {
    if (token === state.scorecardRequest) {
      state.scorecardFetching = false;
      // The positions table is usually painted before this fetch lands, so
      // refresh its verdict cells once the data exists.
      refreshScorecardCells();
      renderScorecard();
      renderDrilldownScorecard(state.drilldownTicker);
      syncScorecardPoll();
      refreshZakatIfLoaded();
      syncChartsData(state.data, state.scorecard);
    }
  }
}

/** The dashboard treats "no reply" exactly like the app's own offline state:
 * a quiet notice in one card, never the global error banner. */
function markScorecardOffline() {
  const previous = state.scorecard || {};
  state.scorecard = {
    status: "offline",
    checked_at: previous.checked_at || null,
    progress: previous.progress || { done: 0, total: 0 },
    app_url: previous.app_url || SCORECARD_DEFAULT_URL,
    summary: previous.summary || {},
    items: previous.items || {},
  };
}

/** The server predates the scorecard endpoint (a page reload after updating the
 * code but before restarting the backend). Say so, because "app offline" would
 * send the reader off to restart the wrong thing. */
function markScorecardBackendStale() {
  state.scorecard = {
    status: "backend-stale",
    checked_at: null,
    progress: { done: 0, total: 0 },
    app_url: SCORECARD_DEFAULT_URL,
    summary: {},
    items: {},
  };
}

function stopScorecardPoll() {
  if (state.scorecardPoll) {
    clearInterval(state.scorecardPoll);
    state.scorecardPoll = null;
  }
}

function syncScorecardPoll() {
  stopScorecardPoll();
  if (state.scorecard && state.scorecard.status === "running") {
    state.scorecardPoll = setInterval(loadScorecard, SCORECARD_POLL_MS);
  }
}

function setScorecardRefreshBusy(busy) {
  $$("[data-scorecard-refresh]").forEach((btn) => {
    btn.disabled = busy;
    btn.textContent = busy ? "Checking…" : btn.dataset.label || "Re-check";
  });
}

async function refreshScorecard() {
  if (state.scorecardBusy) return;
  state.scorecardBusy = true;
  setScorecardRefreshBusy(true);
  try {
    await fetch("/api/scorecard/refresh", { method: "POST" });
  } catch {
    /* The GET below is the source of truth; an unreachable app is shown as
       the calm offline notice rather than an error. */
  }
  state.scorecardBusy = false;
  // The POST only queues the scan, so assume "running" and let the next GET
  // correct us: that guarantees polling resumes even if the previous view was
  // offline or still the already-finished snapshot.
  state.scorecard = state.scorecard
    ? { ...state.scorecard, status: "running" }
    : {
        status: "running",
        checked_at: null,
        progress: { done: 0, total: 0 },
        app_url: SCORECARD_DEFAULT_URL,
        summary: {},
        items: {},
      };
  renderScorecard();
  syncScorecardPoll();
  await loadScorecard();
}

function renderCashTable(d) {
  const c = state.currency;
  const total = d.cash.reduce((sum, r) => sum + r.amount_base, 0);
  if (!d.cash.length) {
    $("#cash-table").innerHTML = `<p class="empty">No cash balances reported.</p>`;
    return;
  }
  $("#cash-table").innerHTML = `<table>
    <thead><tr><th>Currency</th><th>Balance</th><th>In ${escapeHtml(c)}</th><th>Share</th></tr></thead>
    <tbody>${d.cash
      .slice()
      .sort((a, b) => b.amount_base - a.amount_base)
      .map(
        (r) => `<tr>
          <td class="sym">${escapeHtml(r.currency)}</td>
          <td>${fmt.number(r.amount, 2)}</td>
          <td>${fmt.currency(r.amount_base, c)}</td>
          <td>${fmt.pct(total ? (r.amount_base / total) * 100 : 0, 1)}</td>
        </tr>`,
      )
      .join("")}</tbody></table>`;
}

function renderTradesTable(d) {
  const trades = (d.trades || []).slice(0, 40);
  if (!trades.length) {
    $("#trades-table").innerHTML =
      `<p class="empty">No trades in the synced period. Add the Trades section to your Flex query to see them here.</p>`;
    $("#trades-sub").textContent = "";
    return;
  }
  $("#trades-sub").textContent = `Most recent ${trades.length} of ${d.trades.length}`;
  $("#trades-table").innerHTML = `<table>
    <thead><tr>
      <th>Date</th><th>Symbol</th><th>Side</th><th>Qty</th>
      <th>Price</th><th>Proceeds</th><th>Commission</th><th>Realized P&L</th>
    </tr></thead>
    <tbody>${trades
      .map(
        (t) => `<tr>
          <td>${fmt.date(t.trade_date, { year: "numeric", month: "short", day: "numeric" })}</td>
          <td class="sym">${escapeHtml(t.symbol)}</td>
          <td><span class="badge">${escapeHtml(t.side)}</span></td>
          <td>${fmt.number(Math.abs(t.quantity), 0)}</td>
          <td>${fmt.number(t.price, 2)}</td>
          <td>${fmt.currency(t.proceeds, t.currency)}</td>
          <td>${fmt.currency(t.commission, t.currency)}</td>
          <td class="${t.realized_pnl >= 0 ? "up" : "down"}">${t.realized_pnl ? fmt.currency(t.realized_pnl, t.currency) : "--"}</td>
        </tr>`,
      )
      .join("")}</tbody></table>`;
}

function renderFooter(d) {
  const parts = [];
  if (d.nav.caveat) parts.push(d.nav.caveat);
  if (d.storage) {
    parts.push(
      `${d.storage.nav_points} NAV rows and ${d.storage.snapshots} snapshots cached locally.`,
    );
  }
  parts.push("Values are shown in the account's base currency as reported by IBKR.");
  // Which copy of the page code is running. A browser that served a remembered
  // app.js keeps showing the old stamp, so "is my page current?" is answerable
  // by looking at the footer instead of guessing.
  const build = document.documentElement.dataset.build;
  if (build) parts.push(`Page build ${build}.`);
  $("#foot").textContent = parts.join(" ");
}

/* ---------------------------------------------------------------- wiring */

function initControls() {
  $("#sync").addEventListener("click", () => loadDashboard({ refresh: true }));

  $("#drilldown-close").addEventListener("click", closeGroupDrilldown);
  $("#drilldown-open-chart")?.addEventListener("click", () => {
    const sym = state.drilldownTicker;
    closeGroupDrilldown();
    if (sym) openHoldingChart(sym);
  });
  $("#drilldown-overlay").addEventListener("click", (event) => {
    if (event.target.id === "drilldown-overlay") closeGroupDrilldown();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("#drilldown-overlay").hidden) closeGroupDrilldown();
  });

  $("#nav-compare").addEventListener("click", () => {
    state.navCompare = !state.navCompare;
    const btn = $("#nav-compare");
    btn.setAttribute("aria-pressed", String(state.navCompare));
    btn.textContent = state.navCompare ? "Hide comparison" : "Compare to S&P 500 / Nasdaq";
    renderNav(state.data);
  });

  $$("[data-range]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.navRange = btn.dataset.range;
      $$("[data-range]").forEach((b) =>
        b.setAttribute("aria-pressed", String(b === btn)),
      );
      renderNav(state.data);
      renderHero(state.data); // Max/Min NLV tiles track the same range
    });
  });

  $$("[data-dim]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.allocationDim = btn.dataset.dim;
      $$("[data-dim]").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
      renderAllocation(state.data);
    });
  });

  // The drill-down's performance window: same idea as the NAV chart's range
  // buttons, but a separate group so the two never fight over aria-pressed.
  $$("[data-perf-days]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!state.drilldown) return;
      state.drilldown.days = Number(btn.dataset.perfDays);
      $$("[data-perf-days]").forEach((b) =>
        b.setAttribute("aria-pressed", String(b === btn)),
      );
      renderGroupPerformance();
    });
  });

  $$("[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const chart = btn.dataset.view;
      const next = state.views[chart] === "table" ? "chart" : "table";
      state.views[chart] = next;
      btn.setAttribute("aria-pressed", String(next === "table"));
      btn.textContent = next === "table" ? "Chart" : "Table";
      ({
        nav: renderNav,
        alloc: renderAllocation,
        holdings: renderHoldings,
        weight: renderPositionWeight,
        sectorpie: renderSectorAllocation,
        pnl: renderPnl,
        costval: renderCostBasisVsValue,
      }[chart])(state.data);
    });
  });
  $("#scorecard-refresh").addEventListener("click", refreshScorecard);
  // The offline notice builds its own Re-check button on every render, so one
  // listener on the card body survives those replacements.
  $("#scorecard-body").addEventListener("click", (event) => {
    if (event.target.closest("[data-scorecard-refresh]")) refreshScorecard();
  });

  initTabs();
}

function parseHash() {
  const hash = window.location.hash || "";
  if (hash === "#zakat") return { tab: "zakat", symbol: "" };
  if (hash === "#charts" || hash.startsWith("#charts/")) {
    const rawSym = hash.startsWith("#charts/") ? hash.slice(8) : "";
    try {
      return { tab: "charts", symbol: decodeURIComponent(rawSym) };
    } catch {
      return { tab: "charts", symbol: rawSym };
    }
  }
  return { tab: "portfolio", symbol: "" };
}

function setActiveTab(tab, { pushHash = true, load = true, chartSymbol = "" } = {}) {
  const target = tab === "zakat" ? "zakat" : tab === "charts" ? "charts" : "portfolio";
  $$("[data-tab]").forEach((btn) => {
    const active = btn.dataset.tab === target;
    btn.setAttribute("aria-selected", String(active));
    btn.tabIndex = active ? 0 : -1;
  });
  $("#panel-portfolio").hidden = target !== "portfolio";
  $("#panel-charts").hidden = target !== "charts";
  $("#panel-zakat").hidden = target !== "zakat";
  writeStored("ibkr.activeTab", target);

  if (pushHash) {
    const nextHash =
      target === "zakat"
        ? "#zakat"
        : target === "charts"
          ? chartSymbol
            ? `#charts/${encodeURIComponent(chartSymbol)}`
            : "#charts"
          : "";
    if (window.location.hash !== nextHash) {
      history.replaceState(null, "", nextHash || window.location.pathname + window.location.search);
    }
  }

  if (target === "zakat") {
    onChartsTabHidden();
    if (load) onZakatTabShown();
  } else if (target === "charts") {
    onZakatTabHidden();
    onChartsTabShown(chartSymbol);
  } else {
    onZakatTabHidden();
    onChartsTabHidden();
    if (state.data) render();
  }
}

function initTabs() {
  const tabs = $$("[data-tab]");
  tabs.forEach((btn, idx) => {
    btn.addEventListener("click", () => setActiveTab(btn.dataset.tab));
    btn.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const next = tabs[(idx + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
      next.focus();
      setActiveTab(next.dataset.tab);
    });
  });

  window.addEventListener("hashchange", () => {
    const parsed = parseHash();
    setActiveTab(parsed.tab, { pushHash: false, chartSymbol: parsed.symbol });
  });

  const parsedHash = parseHash();
  const initialTab = window.location.hash
    ? parsedHash.tab
    : readStored("ibkr.activeTab", "portfolio");
  setActiveTab(initialTab, {
    pushHash: false,
    load: false,
    chartSymbol: parsedHash.symbol,
  });
}

initTheme();
initZakat();
initChartsTab({
  scorecardItemFor,
  verdictChipHtml,
  scorecardUrl,
  activateChartsTab: (symbol) => setActiveTab("charts", { chartSymbol: symbol }),
});
initControls();
loadScorecard();
loadDashboard();
ensureCurrentBuild();
