import { fmt, lineChart, multiLineChart, barsH, barsV, divergingBarsV, donutChart, groupedBarsV, teardown } from "./charts.js";

const state = {
  data: null,
  currency: "USD",
  navRange: "6M",
  navCompare: false,
  benchmarks: null, // lazily loaded on first "Compare" click, then cached
  allocationDim: "by_asset_class",
  positionSort: { key: "market_value", dir: "desc" },
  views: {}, // chartId -> "chart" | "table"
  // Which subcategory's drill-down is open, if any, and how far back its
  // performance line is drawn. Null whenever the overlay is closed.
  drilldown: null,
  perfRequest: 0, // increments per fetch, so a slow reply can be ignored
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
    }
    const res = await fetch("/api/dashboard");
    const body = await res.json();
    if (!res.ok || body.error) {
      showError(body.error || `Could not load data (HTTP ${res.status})`);
      return;
    }
    state.data = body;
    state.currency = body.base_currency || "USD";
    clearError();
    render();
  } catch (err) {
    showError(`Could not reach the dashboard server: ${err.message}`);
  } finally {
    setBusy(false);
  }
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
  $("#hero-asof").textContent = asOfDate ? `as of ${fmt.date(asOfDate, { month: "short", day: "numeric", year: "numeric" })}` : "";

  const delta = $("#hero-delta");
  const up = s.day_change >= 0;
  delta.className = `delta ${up ? "up" : "down"}`;
  delta.textContent = s.day_change
    ? `${up ? "▲" : "▼"} ${fmt.currency(Math.abs(s.day_change), c)} (${fmt.signedPct(s.day_change_pct)}) vs prior close`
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
        : `S&P 500 · ${state.navRange} range`,
      cls: spyPeriodReturnPct === null ? "" : spyPeriodReturnPct >= 0 ? "up" : "down" },
    { label: "QQQ period return", value: qqqPeriodReturnPct === null ? "--" : fmt.signedPct(qqqPeriodReturnPct, 1),
      note: qqqPeriodReturnPct === null
        ? (state.benchmarks ? "No QQQ data for this range" : "Loading benchmark history...")
        : `Nasdaq-100 · ${state.navRange} range`,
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

async function ensureBenchmarksLoaded() {
  if (state.benchmarks) return state.benchmarks;
  try {
    const res = await fetch("/api/benchmarks");
    const body = await res.json();
    state.benchmarks = res.ok
      ? body
      : { series: {}, warnings: [body.error || `Could not load benchmark data (HTTP ${res.status}).`] };
  } catch (err) {
    state.benchmarks = { series: {}, warnings: [`Could not reach the dashboard server: ${err.message}`] };
  }
  return state.benchmarks;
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

/** How a benchmark moved over the exact same window as the NAV chart's
 * current range -- the first and last close *within that window*, not the
 * benchmark's own full history. Returns null until benchmark data has
 * loaded, or if that symbol has no closes inside the window (e.g. the
 * benchmark fetch partly failed). */
function computeBenchmarkPeriodReturnPct(symbol, rangePoints) {
  const benchPoints = state.benchmarks?.series?.[symbol];
  if (!benchPoints || !benchPoints.length || rangePoints.length < 2) return null;

  const start = rangePoints[0].as_of;
  const end = rangePoints[rangePoints.length - 1].as_of;
  const windowed = benchPoints.filter((p) => p.as_of >= start && p.as_of <= end);
  if (windowed.length < 2) return null;

  const first = windowed[0].close;
  const last = windowed[windowed.length - 1].close;
  return first ? ((last / first) - 1) * 100 : null;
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

  $("#nav-sub").textContent = n.observations
    ? `${n.observations} observations · ${fmt.signedPct(n.total_return_pct)} total · ${fmt.pct(n.volatility_annualized_pct, 1)} annualized volatility`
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
  state.perfRequest += 1;
  renderGroupPerformance();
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
  renderGroupPerformance();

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
    const active = c.key === key;
    const sortAttr = active ? ` aria-sort="${dir === "asc" ? "ascending" : "descending"}"` : "";
    const arrow = active ? (dir === "asc" ? "▲" : "▼") : "▾";
    return `<th class="sortable" data-key="${c.key}"${sortAttr}>${c.label}<span class="arrow">${arrow}</span></th>`;
  }).join("");

  const body = rows
    .map((r) => `<tr>${POSITION_COLUMNS.map((c) => cell(r, c)).join("")}</tr>`)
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
}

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
    default: {
      const cls = col.cls || (col.key === "symbol" ? "sym" : "");
      return `<td class="${cls}" title="${escapeHtml(value ?? "")}">${escapeHtml(value ?? "")}</td>`;
    }
  }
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
  $("#foot").textContent = parts.join(" ");
}

/* ---------------------------------------------------------------- wiring */

function initControls() {
  $("#sync").addEventListener("click", () => loadDashboard({ refresh: true }));

  $("#drilldown-close").addEventListener("click", closeGroupDrilldown);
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
}

initTheme();
initControls();
loadDashboard();
