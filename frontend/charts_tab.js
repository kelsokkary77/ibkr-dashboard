import { fmt } from "./charts.js";
import { createStockChart, sliceRangeIndices } from "./stock_chart.js";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]),
  );
}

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
    /* per-viewer convenience only */
  }
}

function loadIndicators() {
  const raw = readStored("ibkr.charts.indicators", "");
  if (!raw) return { volume: true, sma50: true, sma200: true, rsi: false };
  try {
    const parsed = JSON.parse(raw);
    return {
      volume: parsed.volume !== false,
      sma50: parsed.sma50 !== false,
      sma200: parsed.sma200 !== false,
      rsi: Boolean(parsed.rsi),
    };
  } catch {
    return { volume: true, sma50: true, sma200: true, rsi: false };
  }
}

const MA_SORTS = new Set(["below_sma50", "below_sma200", "below_both_ma"]);

const cState = {
  dashboard: null,
  scorecard: null,
  active: false,
  initialized: false,
  selectedSymbol: readStored("ibkr.charts.symbol", ""),
  search: "",
  sort: readStored("ibkr.charts.sort", "weight_pct"),
  range: readStored("ibkr.charts.range", "6M"),
  mode: readStored("ibkr.charts.mode", "candles"),
  indicators: loadIndicators(),
  payload: null, // last /api/holdings/{sym}/chart response
  loading: false,
  requestToken: 0,
  technicals: null,
  technicalsLoading: false,
  technicalsError: "",
  technicalsToken: 0,
  chart: null,
  deps: {},
};

/* ----------------------------------------------------------- formatting */

function formatDuration(hp) {
  if (!hp || !hp.held_since) return { primary: "—", sub: "No trade window" };
  const days = Number(hp.held_days);
  let span = "";
  if (Number.isFinite(days)) {
    if (days >= 365) {
      const yrs = Math.floor(days / 365);
      const mos = Math.floor((days % 365) / 30);
      span = mos > 0 ? `${yrs}y ${mos}m` : `${yrs}y`;
    } else if (days >= 30) {
      const mos = Math.floor(days / 30);
      span = `${mos}m`;
    } else {
      span = `${days}d`;
    }
  }
  const dateLabel = fmt.date(hp.held_since, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
  const lastAdd = hp.last_buy_date
    ? `Last added ${fmt.date(hp.last_buy_date, { month: "short", day: "numeric" })}`
    : "";

  if (hp.exact) {
    return {
      primary: `Held ${span || "—"}`,
      sub: `since ${dateLabel}${lastAdd && hp.last_buy_date !== hp.held_since ? ` · ${lastAdd}` : ""}`,
    };
  }
  return {
    primary: span ? `Held ${span}+` : "Pre-window",
    sub: `before ${dateLabel}${lastAdd ? ` · ${lastAdd}` : ""}`,
  };
}

function getPositions() {
  return Array.isArray(cState.dashboard?.positions) ? cState.dashboard.positions : [];
}

function technicalItemFor(symbol) {
  const items = cState.technicals?.items;
  if (!items || !symbol) return null;
  if (items[symbol]) return items[symbol];
  const wanted = String(symbol).toUpperCase();
  const key = Object.keys(items).find((k) => k.toUpperCase() === wanted);
  return key ? items[key] : null;
}

function maMetricsFor(pos) {
  const item = technicalItemFor(pos.symbol);
  if (!item) return null;
  const price =
    Number(pos.mark_price) > 0
      ? Number(pos.mark_price)
      : Number(item.price) > 0
        ? Number(item.price)
        : null;
  const sma50 = item.sma50 !== null && item.sma50 !== undefined ? Number(item.sma50) : null;
  const sma200 = item.sma200 !== null && item.sma200 !== undefined ? Number(item.sma200) : null;
  const vs50 = price && sma50 ? ((price / sma50) - 1) * 100 : item.vs_sma50_pct;
  const vs200 = price && sma200 ? ((price / sma200) - 1) * 100 : item.vs_sma200_pct;
  const below50 = price && sma50 ? price < sma50 : item.below_sma50;
  const below200 = price && sma200 ? price < sma200 : item.below_sma200;
  return { sma50, sma200, vs50, vs200, below50, below200 };
}

function getFilteredSortedPositions() {
  const q = cState.search.trim().toLowerCase();
  let rows = getPositions();
  if (q) {
    rows = rows.filter(
      (p) =>
        String(p.symbol || "").toLowerCase().includes(q) ||
        String(p.description || "").toLowerCase().includes(q),
    );
  }
  const key = cState.sort || "weight_pct";
  if (MA_SORTS.has(key)) {
    if (!cState.technicals) return [];
    const filtered = rows.filter((p) => {
      const ma = maMetricsFor(p);
      if (!ma) return false;
      if (key === "below_sma50") return ma.below50 === true;
      if (key === "below_sma200") return ma.below200 === true;
      return ma.below50 === true && ma.below200 === true;
    });
    const distKey = key === "below_sma50" ? "vs50" : "vs200";
    return filtered.sort((a, b) => {
      const av = maMetricsFor(a)?.[distKey] ?? 0;
      const bv = maMetricsFor(b)?.[distKey] ?? 0;
      return av - bv;
    });
  }
  return rows.slice().sort((a, b) => {
    if (key === "symbol") {
      return String(a.symbol || "").localeCompare(String(b.symbol || ""));
    }
    return (Number(b[key]) || 0) - (Number(a[key]) || 0);
  });
}

function ensureValidSelection() {
  const positions = getPositions();
  if (!positions.length) {
    cState.selectedSymbol = "";
    return "";
  }
  const wanted = cState.selectedSymbol.toUpperCase();
  const match = positions.find((p) => String(p.symbol).toUpperCase() === wanted);
  if (match) {
    cState.selectedSymbol = match.symbol;
    return match.symbol;
  }
  const fallback = positions[0].symbol;
  cState.selectedSymbol = fallback;
  return fallback;
}

/* ----------------------------------------------------------- sidebar */

function renderSidebar() {
  const listEl = $("#charts-holding-list");
  const mobileSelect = $("#charts-mobile-select");
  const noteEl = $("#charts-filter-note");
  if (!listEl) return;

  const isMaMode = MA_SORTS.has(cState.sort);
  const rows = getFilteredSortedPositions();
  const allRows = getPositions().slice().sort((a, b) => (b.weight_pct || 0) - (a.weight_pct || 0));
  const mobileRows = isMaMode && rows.length ? rows : allRows;

  if (mobileSelect) {
    mobileSelect.innerHTML = mobileRows
      .map((p) => {
        let metric = fmt.signedPct(p.unrealized_pnl_pct, 1);
        if (isMaMode) {
          const ma = maMetricsFor(p);
          const v = cState.sort === "below_sma50" ? ma?.vs50 : ma?.vs200;
          const tag = cState.sort === "below_sma50" ? "50MA" : "200MA";
          if (v !== null && v !== undefined) metric = `${fmt.signedPct(v, 1)} vs ${tag}`;
        }
        return `<option value="${escapeHtml(p.symbol)}"${
          p.symbol === cState.selectedSymbol ? " selected" : ""
        }>${escapeHtml(p.symbol)} — ${escapeHtml(p.description || "")} (${metric})</option>`;
      })
      .join("");
  }

  if (noteEl) {
    if (!isMaMode) {
      noteEl.hidden = true;
      noteEl.textContent = "";
    } else if (cState.technicalsLoading && !cState.technicals) {
      noteEl.hidden = false;
      noteEl.textContent = "Scanning 50 & 200 MA…";
    } else if (cState.technicalsError) {
      noteEl.hidden = false;
      noteEl.textContent = cState.technicalsError;
    } else {
      const total = getPositions().length;
      const maLabel =
        cState.sort === "below_sma50"
          ? "below 50 MA"
          : cState.sort === "below_sma200"
            ? "below 200 MA"
            : "below 50 & 200 MA";
      noteEl.hidden = false;
      noteEl.textContent = `${rows.length} of ${total} ${maLabel}`;
    }
  }

  if (isMaMode && cState.technicalsLoading && !cState.technicals) {
    listEl.innerHTML = `<p class="empty">Scanning 50 &amp; 200 MA across holdings…</p>`;
    return;
  }

  if (!rows.length) {
    const emptyMsg = isMaMode
      ? cState.sort === "below_sma50"
        ? "No holdings are currently below their 50-day MA."
        : cState.sort === "below_sma200"
          ? "No holdings are currently below their 200-day MA."
          : "No holdings are currently below both 50 &amp; 200-day MAs."
      : "No matching holdings.";
    listEl.innerHTML = `<p class="empty">${emptyMsg}</p>`;
    return;
  }

  listEl.innerHTML = rows
    .map((p) => {
      const active = p.symbol === cState.selectedSymbol;
      let retText = fmt.signedPct(p.unrealized_pnl_pct, 1);
      let retCls = p.unrealized_pnl_pct >= 0 ? "up" : "down";
      if (isMaMode) {
        const ma = maMetricsFor(p);
        const val = cState.sort === "below_sma50" ? ma?.vs50 : ma?.vs200;
        const tag = cState.sort === "below_sma50" ? "50MA" : "200MA";
        retText = val !== null && val !== undefined ? `${fmt.signedPct(val, 1)} vs ${tag}` : "—";
        retCls = "down";
      }
      return `<button type="button" class="charts-holding-item${active ? " active" : ""}" data-chart-pick="${escapeHtml(
        p.symbol,
      )}" aria-current="${active ? "true" : "false"}">
        <div class="row-top">
          <span class="sym">${escapeHtml(p.symbol)}</span>
          <span class="price">${fmt.number(p.mark_price, 2)} <small>${escapeHtml(p.currency || "")}</small></span>
        </div>
        <div class="row-bot">
          <span class="desc" title="${escapeHtml(p.description || "")}">${escapeHtml(p.description || "")}</span>
          <span class="ret ${retCls}">${retText}</span>
        </div>
      </button>`;
    })
    .join("");
}

/* ----------------------------------------------------------- chart workspace */

function currentPositionLive(symbol) {
  return getPositions().find(
    (p) => String(p.symbol).toUpperCase() === String(symbol || "").toUpperCase(),
  );
}

function renderReadout(info) {
  const box = $("#charts-readout");
  if (!box) return;
  if (!info || !info.bar) {
    box.innerHTML = `<span class="muted">Hover over the chart to inspect OHLCV, moving averages, RSI, and trade fills.</span>`;
    return;
  }
  const { bar, changePct, sma50, sma200, rsi, markersOnBar, isWeekly } = info;
  const cls = changePct >= 0 ? "up" : "down";
  const dateStr = fmt.date(bar.as_of, { year: "numeric", month: "short", day: "numeric" });
  const prefix = isWeekly ? "Wk " : "";
  const parts = [
    `<span class="ro-date">${prefix}${escapeHtml(dateStr)}</span>`,
    `<span>O <strong>${fmt.number(bar.open, 2)}</strong></span>`,
    `<span>H <strong>${fmt.number(bar.high, 2)}</strong></span>`,
    `<span>L <strong>${fmt.number(bar.low, 2)}</strong></span>`,
    `<span>C <strong class="${cls}">${fmt.number(bar.close, 2)}</strong> <span class="${cls}">(${fmt.signedPct(changePct, 2)})</span></span>`,
    `<span>Vol <strong>${fmt.number(bar.volume, 0)}</strong></span>`,
  ];
  if (cState.indicators.sma50 && sma50 !== null && sma50 !== undefined) {
    parts.push(`<span class="ro-sma50">SMA50 <strong>${fmt.number(sma50, 2)}</strong></span>`);
  }
  if (cState.indicators.sma200 && sma200 !== null && sma200 !== undefined) {
    parts.push(`<span class="ro-sma200">SMA200 <strong>${fmt.number(sma200, 2)}</strong></span>`);
  }
  if (cState.indicators.rsi && rsi !== null && rsi !== undefined) {
    parts.push(`<span class="ro-rsi">RSI(14) <strong>${fmt.number(rsi, 1)}</strong></span>`);
  }
  if (markersOnBar && markersOnBar.length) {
    const mTags = markersOnBar
      .map((m) => {
        const isBuy = m.side === "BUY";
        const mCls = isBuy ? "up" : "down";
        const arrow = isBuy ? "▲" : "▼";
        const fillTxt = m.split_adjusted
          ? `${fmt.number(m.avg_price, 2)} (raw ${fmt.number(m.raw_avg_price, 2)})`
          : fmt.number(m.avg_price, 2);
        return `<span class="ro-trade ${mCls}">${arrow} ${escapeHtml(m.side)} ${fmt.number(
          m.quantity,
          2,
        )} @ ${fillTxt}</span>`;
      })
      .join("");
    parts.push(mTags);
  }
  box.innerHTML = parts.join("");
}

function renderWorkspaceHeader(payload) {
  const titleEl = $("#charts-title");
  const subEl = $("#charts-sub");
  const scSlot = $("#charts-scorecard-slot");
  const kpisEl = $("#charts-kpis");
  const intervalSub = $("#charts-interval-sub");
  const warnEl = $("#charts-warning");
  if (!titleEl || !kpisEl) return;

  if (!payload) {
    titleEl.textContent = cState.selectedSymbol || "Select a holding";
    subEl.textContent = cState.loading ? "Loading chart data…" : "";
    if (scSlot) scSlot.innerHTML = "";
    kpisEl.innerHTML = "";
    if (warnEl) warnEl.hidden = true;
    return;
  }

  // Merge fresher live quote if pullLive updated dashboard since chart fetch.
  const livePos = currentPositionLive(payload.symbol);
  const pos = { ...payload.position };
  if (livePos) {
    pos.mark_price = livePos.mark_price;
    pos.market_value = livePos.market_value;
    pos.unrealized_pnl = livePos.unrealized_pnl;
    pos.unrealized_pnl_pct = livePos.unrealized_pnl_pct;
    pos.weight_pct = livePos.weight_pct;
    if (pos.cost_basis_price > 0 && pos.mark_price > 0) {
      pos.vs_avg_pct = ((pos.mark_price / pos.cost_basis_price) - 1) * 100;
    }
  }

  const ccy = payload.currency || "USD";
  const baseCcy = pos.base_currency || "USD";
  titleEl.textContent = payload.symbol;
  subEl.textContent = [
    payload.description,
    payload.exchange ? `${payload.exchange} · ${ccy}` : ccy,
    payload.yahoo_ticker ? `Yahoo: ${payload.yahoo_ticker}` : "",
  ]
    .filter(Boolean)
    .join(" · ");

  if (scSlot) {
    const item = cState.deps.scorecardItemFor?.(payload.symbol);
    const chip = cState.deps.verdictChipHtml?.(item) || "";
    const url = cState.deps.scorecardUrl?.(item?.report_url);
    scSlot.innerHTML = url && item?.state === "ok"
      ? `${chip} <a class="charts-sc-link" href="${escapeHtml(url)}" target="_blank" rel="noopener">Scorecard ↗</a>`
      : chip;
  }

  // Period return across currently selected timeframe.
  const bars = payload.bars || [];
  let rangeRet = null;
  if (bars.length >= 2) {
    const { startIdx, endIdx } = sliceRangeIndices(bars, cState.range);
    const sClose = bars[startIdx]?.close;
    const eClose = pos.mark_price > 0 ? pos.mark_price : bars[endIdx]?.close;
    if (sClose > 0 && eClose > 0) {
      rangeRet = ((eClose / sClose) - 1) * 100;
    }
  }

  const dur = formatDuration(payload.holding_period);
  const avgDiff = pos.vs_avg_pct;
  const avgCls = avgDiff === null || avgDiff === undefined ? "" : avgDiff >= 0 ? "up" : "down";
  const pnlCls = pos.unrealized_pnl >= 0 ? "up" : "down";
  const retCls = rangeRet === null ? "" : rangeRet >= 0 ? "up" : "down";

  kpisEl.innerHTML = `
    <div class="charts-kpi">
      <span class="label">Price (${escapeHtml(ccy)})</span>
      <span class="val">${fmt.number(pos.mark_price, 2)}</span>
      <span class="sub ${retCls}">${
        rangeRet === null ? "—" : `${fmt.signedPct(rangeRet, 1)} (${escapeHtml(cState.range)})`
      }</span>
    </div>
    <div class="charts-kpi">
      <span class="label">Avg buy price</span>
      <span class="val">${pos.cost_basis_price > 0 ? fmt.number(pos.cost_basis_price, 2) : "—"}</span>
      <span class="sub ${avgCls}">${
        avgDiff === null || avgDiff === undefined ? "—" : `${fmt.signedPct(avgDiff, 1)} vs avg`
      }</span>
    </div>
    <div class="charts-kpi">
      <span class="label">Holding period</span>
      <span class="val">${escapeHtml(dur.primary)}</span>
      <span class="sub">${escapeHtml(dur.sub)}</span>
    </div>
    <div class="charts-kpi">
      <span class="label">Position</span>
      <span class="val">${fmt.currency(pos.market_value, baseCcy)}</span>
      <span class="sub">${fmt.number(pos.quantity, 2)} sh · ${fmt.pct(pos.weight_pct, 1)} of book</span>
    </div>
    <div class="charts-kpi">
      <span class="label">Unrealized P&amp;L</span>
      <span class="val ${pnlCls}">${fmt.currency(pos.unrealized_pnl, baseCcy)}</span>
      <span class="sub ${pnlCls}">${fmt.signedPct(pos.unrealized_pnl_pct, 1)}</span>
    </div>
  `;

  if (intervalSub) {
    const cadence = cState.range === "5Y" && cState.mode === "candles" ? "Weekly candles" : "Daily bars";
    const fetched = payload.fetched_at
      ? ` · updated ${new Date(payload.fetched_at).toLocaleString("en-US", {
          month: "short",
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
        })}`
      : "";
    intervalSub.textContent = `${cadence}${payload.stale ? " (cached)" : ""}${fetched}`;
  }

  if (warnEl) {
    if (payload.warning) {
      warnEl.innerHTML = `<span class="icon">⚠</span><span>${escapeHtml(payload.warning)}</span>`;
      warnEl.hidden = false;
    } else {
      warnEl.hidden = true;
    }
  }
}

function renderChartCanvas(payload) {
  const host = $("#charts-canvas-host");
  if (!host) return;

  if (!payload) {
    if (cState.chart) {
      cState.chart.destroy();
      cState.chart = null;
    }
    host.innerHTML = `<p class="empty">${
      cState.loading ? "Loading price history…" : "Select a holding to view its chart."
    }</p>`;
    renderReadout(null);
    return;
  }

  const livePos = currentPositionLive(payload.symbol);
  const currentPrice = livePos ? livePos.mark_price : payload.position?.mark_price;
  const avgCost = payload.position?.cost_basis_price || 0;

  const chartOptions = {
    bars: payload.bars || [],
    markers: payload.markers || [],
    currency: payload.currency || "USD",
    avgCost,
    currentPrice,
    range: cState.range,
    mode: cState.mode,
    indicators: { ...cState.indicators },
    onHover: renderReadout,
    onZoomChange(zoomed) {
      const btn = $("#charts-reset-zoom");
      if (btn) btn.hidden = !zoomed;
    },
  };

  if (!cState.chart || !host.querySelector("canvas")) {
    cState.chart = createStockChart(host, chartOptions);
  } else {
    cState.chart.render(chartOptions);
  }
}

function renderTradesTable(payload) {
  const box = $("#charts-trades-table");
  const sub = $("#charts-trades-sub");
  if (!box) return;

  if (!payload) {
    box.innerHTML = "";
    if (sub) sub.textContent = "";
    return;
  }

  const trades = Array.isArray(payload.trades) ? payload.trades : [];
  const hp = payload.holding_period || {};
  if (!trades.length) {
    const sinceTxt = hp.earliest_window_date
      ? ` since ${fmt.date(hp.earliest_window_date, { year: "numeric", month: "short", day: "numeric" })}`
      : "";
    if (sub) sub.textContent = "0 fills in synced window";
    box.innerHTML = `<p class="empty">No synced IBKR trades for ${escapeHtml(
      payload.symbol,
    )}${sinceTxt}. This position was opened prior to your synced trade window.</p>`;
    return;
  }

  const hasSplits = trades.some((t) => Math.abs((Number(t.split_factor) || 1) - 1) > 1e-6);
  if (sub) {
    sub.textContent = `${trades.length} fill${trades.length === 1 ? "" : "s"} in synced window${
      hasSplits ? " · raw fills with split-adjusted chart prices" : ""
    } · click a row to jump on chart`;
  }

  box.innerHTML = `<table>
    <thead><tr>
      <th>Date</th><th>Side</th><th>Qty</th><th>Fill price</th>
      <th>Proceeds</th><th>Commission</th><th>Realized P&amp;L</th>
    </tr></thead>
    <tbody>${trades
      .map((t) => {
        const splitNote =
          Math.abs((Number(t.split_factor) || 1) - 1) > 1e-6
            ? ` <span class="charts-split-note" title="Split-adjusted price plotted on chart">(adj ${fmt.number(
                t.adj_price,
                2,
              )})</span>`
            : "";
        const sideCls = t.side === "BUY" ? "up" : "down";
        return `<tr class="charts-trade-row" data-trade-date="${escapeHtml(
          t.trade_date,
        )}" tabindex="0" title="Jump to ${escapeHtml(t.trade_date)} on chart">
          <td>${fmt.date(t.trade_date, { year: "numeric", month: "short", day: "numeric" })}</td>
          <td><span class="badge ${sideCls}">${escapeHtml(t.side)}</span></td>
          <td>${fmt.number(Math.abs(t.quantity), 2)}</td>
          <td>${fmt.number(t.price, 2)}${splitNote}</td>
          <td>${fmt.currency(t.proceeds, t.currency)}</td>
          <td>${fmt.currency(t.commission, t.currency)}</td>
          <td class="${t.realized_pnl >= 0 ? "up" : "down"}">${
          t.realized_pnl ? fmt.currency(t.realized_pnl, t.currency) : "--"
        }</td>
        </tr>`;
      })
      .join("")}</tbody></table>`;
}

function syncToolbarState() {
  $$("[data-chart-range]").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.chartRange === cState.range)),
  );
  $$("[data-chart-mode]").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.chartMode === cState.mode)),
  );
  $$("[data-chart-ind]").forEach((b) =>
    b.setAttribute("aria-pressed", String(Boolean(cState.indicators[b.dataset.chartInd]))),
  );
  const sortSel = $("#charts-sort");
  if (sortSel && sortSel.value !== cState.sort) sortSel.value = cState.sort;
}

/* ----------------------------------------------------------- data loading */

async function ensureTechnicalsLoaded({ refresh = false } = {}) {
  if (!refresh && (cState.technicals || cState.technicalsLoading)) return;
  const token = ++cState.technicalsToken;
  cState.technicalsLoading = true;
  cState.technicalsError = "";
  if (cState.active) renderSidebar();
  try {
    const url = `/api/holdings/technicals${refresh ? "?refresh=true" : ""}`;
    const res = await fetch(url, { cache: "no-store" });
    const body = await res.json();
    if (token !== cState.technicalsToken) return;
    if (!res.ok || body.error) {
      throw new Error(body.detail || body.error || `HTTP ${res.status}`);
    }
    cState.technicals = body;
  } catch (err) {
    if (token !== cState.technicalsToken) return;
    cState.technicalsError = err.message || "Could not scan moving averages.";
  } finally {
    if (token === cState.technicalsToken) {
      cState.technicalsLoading = false;
      if (cState.active) renderSidebar();
    }
  }
}

async function loadHoldingChart(symbol, { refresh = false } = {}) {
  if (!symbol) return;
  cState.selectedSymbol = symbol;
  writeStored("ibkr.charts.symbol", symbol);
  renderSidebar();

  const token = ++cState.requestToken;
  cState.loading = true;
  const refreshBtn = $("#charts-refresh");
  if (refreshBtn) refreshBtn.disabled = true;

  if (!cState.payload || cState.payload.symbol !== symbol) {
    cState.payload = null;
    renderWorkspaceHeader(null);
    renderChartCanvas(null);
    renderTradesTable(null);
  }

  try {
    const url = `/api/holdings/${encodeURIComponent(symbol)}/chart${refresh ? "?refresh=true" : ""}`;
    const res = await fetch(url, { cache: "no-store" });
    const body = await res.json();
    if (token !== cState.requestToken) return;
    if (!res.ok || body.error) {
      throw new Error(body.detail || body.error || `HTTP ${res.status}`);
    }
    cState.payload = body;
    renderWorkspaceHeader(body);
    renderChartCanvas(body);
    renderTradesTable(body);
  } catch (err) {
    if (token !== cState.requestToken) return;
    const warnEl = $("#charts-warning");
    if (warnEl) {
      warnEl.innerHTML = `<span class="icon">⚠</span><span>Could not load chart for ${escapeHtml(
        symbol,
      )}: ${escapeHtml(err.message || String(err))}</span>`;
      warnEl.hidden = false;
    }
    renderChartCanvas(null);
  } finally {
    if (token === cState.requestToken) {
      cState.loading = false;
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }
}

function selectHolding(symbol) {
  if (!symbol) return;
  const wanted = String(symbol).toUpperCase();
  const match = getPositions().find((p) => String(p.symbol).toUpperCase() === wanted);
  const canonical = match ? match.symbol : symbol;
  if (cState.active) {
    const hash = `#charts/${encodeURIComponent(canonical)}`;
    if (window.location.hash !== hash) {
      history.replaceState(null, "", hash);
    }
  }
  loadHoldingChart(canonical);
}

function stepSelection(delta) {
  const rows = getFilteredSortedPositions();
  if (!rows.length) return;
  const idx = rows.findIndex((p) => p.symbol === cState.selectedSymbol);
  const nextIdx = idx < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, idx + delta));
  if (rows[nextIdx] && rows[nextIdx].symbol !== cState.selectedSymbol) {
    selectHolding(rows[nextIdx].symbol);
    const activeBtn = $("#charts-holding-list")?.querySelector(
      `[data-chart-pick="${CSS.escape(rows[nextIdx].symbol)}"]`,
    );
    activeBtn?.scrollIntoView({ block: "nearest" });
  }
}

/* ----------------------------------------------------------- public API */

export function initChartsTab(deps = {}) {
  if (cState.initialized) return;
  cState.initialized = true;
  cState.deps = deps;

  syncToolbarState();

  $("#charts-search")?.addEventListener("input", (e) => {
    cState.search = e.target.value || "";
    renderSidebar();
  });

  $("#charts-search")?.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      stepSelection(1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      stepSelection(-1);
    }
  });

  $("#charts-sort")?.addEventListener("change", (e) => {
    cState.sort = e.target.value || "weight_pct";
    writeStored("ibkr.charts.sort", cState.sort);
    if (MA_SORTS.has(cState.sort)) {
      ensureTechnicalsLoaded();
    }
    renderSidebar();
  });

  $("#charts-mobile-select")?.addEventListener("change", (e) => {
    selectHolding(e.target.value);
  });

  $("#charts-holding-list")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-chart-pick]");
    if (btn) selectHolding(btn.dataset.chartPick);
  });

  $("#charts-holding-list")?.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      stepSelection(1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      stepSelection(-1);
    }
  });

  $$("[data-chart-range]").forEach((btn) => {
    btn.addEventListener("click", () => {
      cState.range = btn.dataset.chartRange;
      writeStored("ibkr.charts.range", cState.range);
      syncToolbarState();
      if (cState.payload) {
        renderWorkspaceHeader(cState.payload);
        renderChartCanvas(cState.payload);
      }
    });
  });

  $$("[data-chart-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      cState.mode = btn.dataset.chartMode;
      writeStored("ibkr.charts.mode", cState.mode);
      syncToolbarState();
      if (cState.payload) {
        renderWorkspaceHeader(cState.payload);
        renderChartCanvas(cState.payload);
      }
    });
  });

  $$("[data-chart-ind]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.chartInd;
      cState.indicators[key] = !cState.indicators[key];
      writeStored("ibkr.charts.indicators", JSON.stringify(cState.indicators));
      syncToolbarState();
      if (cState.payload) {
        renderChartCanvas(cState.payload);
      }
    });
  });

  $("#charts-reset-zoom")?.addEventListener("click", () => {
    cState.chart?.resetZoom();
  });

  $("#charts-refresh")?.addEventListener("click", () => {
    if (cState.selectedSymbol) {
      loadHoldingChart(cState.selectedSymbol, { refresh: true });
    }
  });

  const jumpToTradeRow = (row) => {
    if (!row || !cState.chart) return;
    const tradeDate = row.dataset.tradeDate;
    if (!tradeDate) return;
    $$("#charts-trades-table .charts-trade-row.active").forEach((r) =>
      r.classList.remove("active"),
    );
    row.classList.add("active");
    if (cState.chart.focusDate(tradeDate)) {
      $("#charts-workspace-card")?.scrollIntoView({
        behavior: "smooth",
        block: "nearest",
      });
    }
  };

  $("#charts-trades-table")?.addEventListener("click", (e) => {
    const row = e.target.closest(".charts-trade-row");
    if (row) jumpToTradeRow(row);
  });

  $("#charts-trades-table")?.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const row = e.target.closest(".charts-trade-row");
    if (!row) return;
    e.preventDefault();
    jumpToTradeRow(row);
  });
}

export function onChartsTabShown(symbol = "") {
  cState.active = true;
  if (symbol) cState.selectedSymbol = symbol;
  if (MA_SORTS.has(cState.sort)) {
    ensureTechnicalsLoaded();
  }
  const target = ensureValidSelection();
  renderSidebar();
  if (!target) {
    renderWorkspaceHeader(null);
    renderChartCanvas(null);
    renderTradesTable(null);
    return;
  }
  const hash = `#charts/${encodeURIComponent(target)}`;
  if (window.location.hash !== hash) {
    history.replaceState(null, "", hash);
  }
  if (!cState.payload || cState.payload.symbol !== target) {
    loadHoldingChart(target);
  } else {
    renderWorkspaceHeader(cState.payload);
    renderChartCanvas(cState.payload);
  }
}

export function onChartsTabHidden() {
  cState.active = false;
}

export function openHoldingChart(symbol) {
  if (!symbol) return;
  cState.selectedSymbol = symbol;
  if (typeof cState.deps.activateChartsTab === "function") {
    cState.deps.activateChartsTab(symbol);
  }
}

export function syncChartsData(dashboard, scorecard) {
  if (dashboard !== undefined) cState.dashboard = dashboard;
  if (scorecard !== undefined) cState.scorecard = scorecard;
  if (!cState.active) return;

  const target = ensureValidSelection();
  renderSidebar();
  if (!target) return;
  if (!cState.payload || cState.payload.symbol !== target) {
    loadHoldingChart(target);
  } else {
    renderWorkspaceHeader(cState.payload);
    renderChartCanvas(cState.payload);
  }
}

export function refreshChartsIfLoaded() {
  if (cState.technicals) {
    ensureTechnicalsLoaded({ refresh: true });
  }
  if (cState.payload && cState.selectedSymbol) {
    loadHoldingChart(cState.selectedSymbol);
  }
}
