import { fmt } from "./charts.js";

const ZAKAT_POLL_MS = 2500;

const METHOD_META = {
  aaoifi_net: {
    label: "AAOIFI Net",
    desc: "AAOIFI Standard 35: max(0, Cash & ST Inv + Receivables + Inventory − Current Liabilities) from balance sheet; ETFs use proxy %.",
  },
  cri_gross: {
    label: "CRI Gross",
    desc: "Joe Bradford / Zoya CRI: Cash & ST Inv + Receivables + Inventory without deducting current liabilities; ETFs use proxy %.",
  },
  proxy: {
    label: "Proxy Rule",
    desc: "Scholarly approximation: applies a fixed liquid-asset ratio (default 30%, or 25%) to long-term stocks and equity ETFs.",
  },
  market_value: {
    label: "Market Value",
    desc: "Active trading (Urud al-Tijarah) / precautionary bound: 100% of market value is zakatable.",
  },
};

const INTENT_LABELS = {
  auto: "Auto",
  long_term: "Long-Term",
  active_trade: "Active Trade (100%)",
  gold_etf: "Gold / Metal (100%)",
  exempt: "Exempt (0%)",
};

const zState = {
  report: null,
  active: false,
  fetching: false,
  requestToken: 0,
  pollTimer: null,
  sort: { key: "zakat_due", dir: "desc" },
  search: "",
  modalSymbol: null,
  initialized: false,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]),
  );
}

/* ------------------------------------------------------------------- API */

async function loadZakat() {
  if (zState.fetching) return;
  zState.fetching = true;
  const token = ++zState.requestToken;
  try {
    const res = await fetch("/api/zakat", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = await res.json();
    if (token !== zState.requestToken) return;
    if (body && !body.error) {
      zState.report = body;
      renderZakat();
      syncZakatPoll();
    }
  } catch (err) {
    if (token === zState.requestToken) {
      renderZakatError(err.message || "Could not load Zakat calculation.");
    }
  } finally {
    if (token === zState.requestToken) {
      zState.fetching = false;
    }
  }
}

async function saveZakatSettings(patch) {
  try {
    const res = await fetch("/api/zakat/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = await res.json();
    if (body && !body.error) {
      zState.report = body;
      renderZakat();
      syncZakatPoll();
    }
  } catch (err) {
    renderZakatError(err.message || "Could not save settings.");
  }
}

async function saveOverride(symbol, payload) {
  const res = await fetch(`/api/zakat/overrides/${encodeURIComponent(symbol)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const body = await res.json();
  if (!res.ok) {
    throw new Error(body.detail || body.error || `HTTP ${res.status}`);
  }
  zState.report = body;
  renderZakat();
  syncZakatPoll();
}

async function resetOverride(symbol) {
  const res = await fetch(`/api/zakat/overrides/${encodeURIComponent(symbol)}`, {
    method: "DELETE",
  });
  const body = await res.json();
  if (!res.ok) {
    throw new Error(body.detail || body.error || `HTTP ${res.status}`);
  }
  zState.report = body;
  renderZakat();
  syncZakatPoll();
}

async function triggerZakatRefresh() {
  const btn = $("#zakat-refresh");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Refreshing…";
  }
  try {
    await fetch("/api/zakat/refresh", { method: "POST" });
    await loadZakat();
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Refresh balance sheets";
    }
  }
}

function stopZakatPoll() {
  if (zState.pollTimer) {
    clearInterval(zState.pollTimer);
    zState.pollTimer = null;
  }
}

function syncZakatPoll() {
  stopZakatPoll();
  if (!zState.active) return;
  if (zState.report?.worker?.status === "running") {
    zState.pollTimer = setInterval(loadZakat, ZAKAT_POLL_MS);
  }
}

/* ----------------------------------------------------------------- render */

function renderZakatError(message) {
  const container = $("#zakat-positions-table");
  if (container && !zState.report) {
    container.innerHTML = `<p class="empty">${escapeHtml(message)}</p>`;
  }
}

function renderZakat() {
  const r = zState.report;
  if (!r) return;
  renderControls(r);
  renderHeroAndTiles(r);
  renderComparison(r);
  renderShariaBanner(r);
  renderPositionsTable(r);
  renderCashTable(r);
  if (zState.modalSymbol) {
    renderModal(zState.modalSymbol);
  }
}

function renderControls(r) {
  const s = r.settings || {};
  const method = s.method || "aaoifi_net";
  const meta = METHOD_META[method] || METHOD_META.aaoifi_net;
  $("#zakat-method-desc").textContent = meta.desc;

  $$("[data-zakat-method]").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(btn.dataset.zakatMethod === method));
  });

  const proxyPct = Number(s.proxy_pct ?? 30);
  $$("[data-zakat-proxy]").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(Number(btn.dataset.zakatProxy) === proxyPct));
  });
  const proxyInput = $("#zakat-proxy-input");
  if (proxyInput && document.activeElement !== proxyInput) {
    proxyInput.value = String(proxyPct);
  }
  const proxyGroup = $("#zakat-proxy-group");
  if (proxyGroup) {
    proxyGroup.style.opacity = method === "market_value" ? "0.45" : "1";
  }

  $$("[data-zakat-calendar]").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(btn.dataset.zakatCalendar === s.calendar));
  });
  $$("[data-zakat-nisab]").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(btn.dataset.zakatNisab === s.nisab_standard));
  });
  const cashToggle = $("#zakat-include-cash");
  if (cashToggle) {
    cashToggle.checked = Boolean(s.include_cash);
  }
}

function renderHeroAndTiles(r) {
  const c = r.base_currency || "USD";
  const sum = r.summary || {};
  const s = r.settings || {};
  const nisab = r.nisab || {};
  const worker = r.worker || { status: "idle", done: 0, total: 0 };

  $("#zakat-hero-total").textContent = fmt.currency(sum.total_zakat, c, 2);
  $("#zakat-hero-rate").textContent =
    `${s.calendar === "solar" ? "Solar" : "Lunar"} rate · ${r.rate_pct}%`;

  const note = $("#zakat-hero-note");
  if (note) {
    note.className = "delta";
    note.textContent =
      `Zakatable base ${fmt.currency(sum.total_zakatable, c)} ` +
      `(${fmt.pct(sum.effective_stocks_ratio_pct, 1)} effective on stocks)`;
  }

  const chip = $("#zakat-nisab-chip");
  if (chip) {
    if (nisab.available) {
      chip.hidden = false;
      chip.className = `chip zakat-nisab-chip ${nisab.above_nisab ? "above" : "below"}`;
      const stdLabel = nisab.standard === "silver" ? "Silver (595g)" : "Gold (85g)";
      chip.querySelector(".txt").textContent = nisab.above_nisab
        ? `Above ${stdLabel} Nisab (${fmt.currency(nisab.threshold, c)})`
        : `Below ${stdLabel} Nisab (${fmt.currency(nisab.threshold, c)})`;
      chip.title =
        `Gold 85g: ${fmt.currency(nisab.gold_nisab, c)} · ` +
        `Silver 595g: ${fmt.currency(nisab.silver_nisab, c)}`;
    } else {
      chip.hidden = true;
    }
  }

  const progress = $("#zakat-progress");
  if (progress) {
    if (worker.status === "running" && worker.total > 0) {
      progress.hidden = false;
      const pct = Math.min(100, Math.round((worker.done / worker.total) * 100));
      $("#zakat-progress-text").textContent =
        `Fetching Yahoo balance sheets: ${worker.done} of ${worker.total} stocks…`;
      $("#zakat-progress-fill").style.width = `${pct}%`;
    } else {
      progress.hidden = true;
    }
  }

  const nisabTileVal = nisab.available
    ? fmt.currency(nisab.threshold, c)
    : "Unavailable";
  const nisabTileDelta = nisab.available
    ? nisab.above_nisab
      ? "Zakat is obligatory (above Nisab)"
      : "Below Nisab threshold"
    : "Spot prices pending or offline";

  const tiles = [
    {
      label: "Stocks & ETFs Zakat",
      value: fmt.currency(sum.stocks_zakat, c, 2),
      delta: `${fmt.currency(sum.stocks_zakatable, c)} base on ${fmt.currency(sum.stocks_market_value, c)}`,
    },
    {
      label: "IBKR Cash Zakat",
      value: fmt.currency(sum.cash_zakat, c, 2),
      delta: s.include_cash
        ? `100% of ${fmt.currency(sum.cash_market_value, c)} cash`
        : "Excluded (toggle above to include)",
    },
    {
      label: "Effective Stock Ratio",
      value: fmt.pct(sum.effective_stocks_ratio_pct, 1),
      delta: sum.override_count
        ? `${sum.holding_count} holdings · ${sum.override_count} overridden`
        : `${sum.holding_count} holdings`,
    },
    {
      label: `${nisab.standard === "silver" ? "Silver" : "Gold"} Nisab`,
      value: nisabTileVal,
      delta: nisabTileDelta,
      cls: nisab.available ? (nisab.above_nisab ? "up" : "") : "",
    },
  ];

  $("#zakat-tiles").innerHTML = tiles
    .map(
      (t) => `<div class="tile">
        <div class="label">${escapeHtml(t.label)}</div>
        <div class="value ${t.cls || ""}">${escapeHtml(t.value)}</div>
        <div class="delta">${escapeHtml(t.delta)}</div>
      </div>`,
    )
    .join("");
}

function renderComparison(r) {
  const c = r.base_currency || "USD";
  const active = r.settings?.method || "aaoifi_net";
  const comp = r.comparison || {};
  const order = ["aaoifi_net", "cri_gross", "proxy", "market_value"];

  $("#zakat-comparison").innerHTML = order
    .map((m) => {
      const entry = comp[m] || {};
      const meta = METHOD_META[m];
      const isActive = m === active;
      return `<button type="button" class="zakat-comp-card ${isActive ? "active" : ""}" data-zakat-compare="${m}">
        <span class="zakat-comp-name">${escapeHtml(meta.label)}</span>
        <span class="zakat-comp-val">${fmt.currency(entry.total_zakat ?? 0, c, 2)}</span>
        <span class="zakat-comp-meta">${fmt.pct(entry.effective_ratio_pct ?? 0, 1)} avg stock ratio</span>
      </button>`;
    })
    .join("");

  $$("[data-zakat-compare]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.zakatCompare;
      if (next && next !== r.settings?.method) {
        saveZakatSettings({ method: next });
      }
    });
  });
}

function renderShariaBanner(r) {
  const box = $("#zakat-sharia-banner");
  if (!box) return;
  const bad = r.summary?.non_compliant_symbols || [];
  if (!bad.length) {
    box.hidden = true;
    return;
  }
  box.innerHTML =
    `<span class="icon">&#9432;</span><div><strong>Scorecard Sharia note:</strong> ` +
    `${bad.map(escapeHtml).join(", ")} flagged as non-compliant by Stock Scorecard. ` +
    `Zakat still applies to zakatable assets you hold, while any impure dividends or gains require separate purification.</div>`;
  box.hidden = false;
}

function basisPillClass(basis) {
  if (basis === "balance_sheet") return "good";
  if (basis === "balance_sheet_zero" || basis === "exempt") return "";
  if (basis === "gold_etf" || basis === "active_trade" || basis === "custom_ratio") return "accent";
  if (basis === "proxy_error") return "warn";
  return "";
}

function hawlBadge(hawl) {
  if (!hawl || hawl.status === "unknown") return `<span class="zakat-pill" title="No synced trade history">—</span>`;
  if (hawl.status === "recent_buy") {
    return `<span class="zakat-pill warn" title="Purchased on ${escapeHtml(hawl.latest_buy_date || "recent date")} (within 1 Hawl)">&lt; 1y</span>`;
  }
  if (hawl.status === "partial_hawl") {
    return `<span class="zakat-pill warn" title="Added ${fmt.number(hawl.recent_buy_qty, 2)} shares within 1 Hawl (latest ${escapeHtml(hawl.latest_buy_date || "")})">Added &lt; 1y</span>`;
  }
  return `<span class="zakat-pill good" title="No BUY trades in the last Hawl">&ge; 1y</span>`;
}

function shariaBadge(sharia) {
  if (sharia === "pass") return `<span class="zakat-pill good">Halal</span>`;
  if (sharia === "fail") return `<span class="zakat-pill bad">Non-halal</span>`;
  if (sharia === "unclear") return `<span class="zakat-pill warn">Review</span>`;
  return `<span class="zakat-pill">—</span>`;
}

function renderPositionsTable(r) {
  const c = r.base_currency || "USD";
  const rows = (r.positions || []).filter((row) => {
    if (!zState.search) return true;
    const q = zState.search.toLowerCase();
    return (
      row.symbol.toLowerCase().includes(q) ||
      (row.description || "").toLowerCase().includes(q)
    );
  });

  const { key, dir } = zState.sort;
  rows.sort((a, b) => {
    const av = a[key];
    const bv = b[key];
    const cmp =
      typeof av === "string"
        ? av.localeCompare(String(bv ?? ""))
        : (Number(av ?? 0) - Number(bv ?? 0));
    return dir === "asc" ? cmp : -cmp;
  });

  const sum = r.summary || {};
  $("#zakat-positions-sub").textContent =
    `${rows.length} of ${(r.positions || []).length} holdings · click a ticker to audit formula or override`;

  if (!rows.length) {
    $("#zakat-positions-table").innerHTML = `<p class="empty">No matching holdings.</p>`;
    return;
  }

  const cols = [
    { key: "symbol", label: "Symbol", sortable: true },
    { key: "description", label: "Name", sortable: false },
    { key: "market_value", label: "Market Value", sortable: true },
    { key: "intent", label: "Intent", sortable: false },
    { key: "basis", label: "Basis / Source", sortable: false },
    { key: "hawl", label: "Hawl", sortable: false },
    { key: "sharia", label: "Sharia", sortable: false },
    { key: "effective_ratio_pct", label: "Zakatable %", sortable: true },
    { key: "zakatable_amount", label: "Zakatable Base", sortable: true },
    { key: "zakat_due", label: "Zakat Due", sortable: true },
  ];

  const head = cols
    .map((col) => {
      if (!col.sortable) return `<th>${escapeHtml(col.label)}</th>`;
      const active = col.key === key;
      const sortAttr = active ? ` aria-sort="${dir === "asc" ? "ascending" : "descending"}"` : "";
      const arrow = active ? (dir === "asc" ? "▲" : "▼") : "▾";
      return `<th class="sortable" data-zakat-sort="${col.key}"${sortAttr}>${escapeHtml(col.label)}<span class="arrow">${arrow}</span></th>`;
    })
    .join("");

  const body = rows
    .map((row) => {
      const intentOpts = Object.entries(INTENT_LABELS)
        .map(
          ([val, lbl]) =>
            `<option value="${val}"${row.intent === val ? " selected" : ""}>${escapeHtml(lbl)}</option>`,
        )
        .join("");
      const basisTitle = row.fundamental_error
        ? `title="${escapeHtml(row.fundamental_error)}"`
        : "";
      return `<tr>
        <td class="sym">
          <button type="button" class="holding-link" data-zakat-audit="${escapeHtml(row.symbol)}" title="Inspect balance sheet & override ${escapeHtml(row.symbol)}">${escapeHtml(row.symbol)}</button>
        </td>
        <td class="desc" title="${escapeHtml(row.description)}">${escapeHtml(row.description)}</td>
        <td>${fmt.currency(row.market_value, c)}</td>
        <td><select class="zakat-intent-select" data-zakat-intent="${escapeHtml(row.symbol)}" aria-label="Intent for ${escapeHtml(row.symbol)}">${intentOpts}</select></td>
        <td><span class="zakat-pill ${basisPillClass(row.basis)}" ${basisTitle}>${escapeHtml(row.basis_label)}</span></td>
        <td>${hawlBadge(row.hawl)}</td>
        <td>${shariaBadge(row.sharia)}</td>
        <td>${fmt.pct(row.effective_ratio_pct, 1)}</td>
        <td>${fmt.currency(row.zakatable_amount, c)}</td>
        <td class="sym">${fmt.currency(row.zakat_due, c, 2)}</td>
      </tr>`;
    })
    .join("");

  const foot = `<tfoot>
    <tr>
      <td colspan="2">Stocks subtotal</td>
      <td>${fmt.currency(sum.stocks_market_value, c)}</td>
      <td colspan="4"></td>
      <td>${fmt.pct(sum.effective_stocks_ratio_pct, 1)}</td>
      <td>${fmt.currency(sum.stocks_zakatable, c)}</td>
      <td>${fmt.currency(sum.stocks_zakat, c, 2)}</td>
    </tr>
    <tr>
      <td colspan="2">IBKR cash (${r.settings?.include_cash ? "included" : "excluded"})</td>
      <td>${fmt.currency(sum.cash_market_value, c)}</td>
      <td colspan="4"></td>
      <td>${r.settings?.include_cash ? "100.0%" : "0.0%"}</td>
      <td>${fmt.currency(sum.cash_zakatable, c)}</td>
      <td>${fmt.currency(sum.cash_zakat, c, 2)}</td>
    </tr>
    <tr class="zakat-total-row">
      <td colspan="2">Total Zakat payable</td>
      <td>${fmt.currency(sum.total_wealth, c)}</td>
      <td colspan="4"></td>
      <td>—</td>
      <td>${fmt.currency(sum.total_zakatable, c)}</td>
      <td>${fmt.currency(sum.total_zakat, c, 2)}</td>
    </tr>
  </tfoot>`;

  $("#zakat-positions-table").innerHTML =
    `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody>${foot}</table>`;

  $$("#zakat-positions-table th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const nextKey = th.dataset.zakatSort;
      zState.sort =
        zState.sort.key === nextKey
          ? { key: nextKey, dir: zState.sort.dir === "asc" ? "desc" : "asc" }
          : { key: nextKey, dir: nextKey === "symbol" ? "asc" : "desc" };
      renderPositionsTable(zState.report);
    });
  });

  $$("#zakat-positions-table [data-zakat-audit]").forEach((btn) => {
    btn.addEventListener("click", () => openModal(btn.dataset.zakatAudit));
  });

  $$("#zakat-positions-table [data-zakat-intent]").forEach((sel) => {
    sel.addEventListener("change", () => {
      const sym = sel.dataset.zakatIntent;
      const existing = (zState.report?.positions || []).find((p) => p.symbol === sym);
      saveOverride(sym, {
        intent: sel.value,
        custom_ratio_pct: existing?.custom_ratio_pct ?? null,
        notes: existing?.notes || "",
      }).catch((err) => renderZakatError(err.message));
    });
  });
}

function renderCashTable(r) {
  const c = r.base_currency || "USD";
  const rows = r.cash || [];
  const included = Boolean(r.settings?.include_cash);
  $("#zakat-cash-sub").textContent = included
    ? `Cash is 100% zakatable at ${r.rate_pct}%`
    : "Currently excluded — toggle 'Include IBKR cash' above to include";

  if (!rows.length) {
    $("#zakat-cash-table").innerHTML = `<p class="empty">No cash balances reported.</p>`;
    return;
  }

  $("#zakat-cash-table").innerHTML = `<table>
    <thead><tr><th>Currency</th><th>Balance</th><th>In ${escapeHtml(c)}</th><th>Zakatable</th><th>Zakat Due</th></tr></thead>
    <tbody>${rows
      .map(
        (row) => `<tr>
          <td class="sym">${escapeHtml(row.currency)}</td>
          <td>${fmt.number(row.amount, 2)}</td>
          <td>${fmt.currency(row.amount_base, c)}</td>
          <td>${fmt.currency(row.zakatable_amount, c)}</td>
          <td class="sym">${fmt.currency(row.zakat_due, c, 2)}</td>
        </tr>`,
      )
      .join("")}</tbody>
  </table>`;
}

/* ----------------------------------------------------- Audit & Override Modal */

function openModal(symbol) {
  zState.modalSymbol = symbol;
  renderModal(symbol);
  $("#zakat-modal-overlay").hidden = false;
}

function closeModal() {
  zState.modalSymbol = null;
  $("#zakat-modal-overlay").hidden = true;
}

function renderModal(symbol) {
  const r = zState.report;
  if (!r) return;
  const row = (r.positions || []).find((p) => p.symbol === symbol);
  if (!row) {
    closeModal();
    return;
  }

  const c = r.base_currency || "USD";
  $("#zakat-modal-title").textContent = `${row.symbol} — Zakat Audit & Override`;
  $("#zakat-modal-sub").textContent =
    `${row.description || "Holding"} · ${row.security_type} · ${fmt.number(row.quantity, 2)} shares · ${fmt.currency(row.market_value, c)}`;

  const bs = row.balance_sheet;
  let bsHtml = "";
  let formulaLines = [];

  if (bs) {
    const rc = bs.reporting_currency || row.currency || "USD";
    const fxNote = rc !== c ? `1 ${rc} = ${bs.fx_to_base.toFixed(4)} ${c}` : "1.0000 (same currency)";
    bsHtml = `
      <div class="zakat-audit-grid">
        <div class="zakat-audit-item"><span class="label">Period (${escapeHtml(bs.frequency || "latest")})</span><span class="val">${escapeHtml(bs.period_end || "—")} (${escapeHtml(bs.yahoo_ticker || row.symbol)})</span></div>
        <div class="zakat-audit-item"><span class="label">Cash &amp; ST Inv</span><span class="val">${fmt.compact(bs.cash_and_st_investments, rc)}</span></div>
        <div class="zakat-audit-item"><span class="label">Receivables</span><span class="val">${fmt.compact(bs.receivables, rc)}</span></div>
        <div class="zakat-audit-item"><span class="label">Inventory</span><span class="val">${fmt.compact(bs.inventory, rc)}</span></div>
        <div class="zakat-audit-item"><span class="label">Current Liabilities</span><span class="val">${fmt.compact(bs.current_liabilities, rc)}</span></div>
        <div class="zakat-audit-item"><span class="label">FX to ${escapeHtml(c)}</span><span class="val">${escapeHtml(fxNote)}</span></div>
      </div>
    `;
    const isNet = r.settings?.method === "aaoifi_net";
    const poolFormula = isNet
      ? `max(0, Cash ${fmt.compact(bs.cash_and_st_investments, rc)} + Rec ${fmt.compact(bs.receivables, rc)} + Inv ${fmt.compact(bs.inventory, rc)} − Liab ${fmt.compact(bs.current_liabilities, rc)}) = ${fmt.compact(bs.pool_rep, rc)}`
      : `Cash ${fmt.compact(bs.cash_and_st_investments, rc)} + Rec ${fmt.compact(bs.receivables, rc)} + Inv ${fmt.compact(bs.inventory, rc)} = ${fmt.compact(bs.pool_rep, rc)}`;
    formulaLines.push(`1. Zakatable corporate pool: ${poolFormula}`);
    if (bs.valuation_mode === "market_cap_ratio") {
      formulaLines.push(
        `2. ADR/Market-Cap ratio: (${fmt.compact(bs.pool_rep * bs.fx_to_base, c)} / ${fmt.compact((bs.market_cap || 0) * (bs.market_cap_fx_to_base || 1), c)} mcap) × ${fmt.currency(row.market_value, c)} = ${fmt.currency(row.zakatable_amount, c, 2)}`,
      );
    } else {
      const perShare = bs.shares_outstanding ? (bs.pool_rep / bs.shares_outstanding) * bs.fx_to_base : 0;
      formulaLines.push(
        `2. Per-share base: (${fmt.compact(bs.pool_rep, rc)} / ${fmt.number(bs.shares_outstanding || 0, 0)} shares) × ${bs.fx_to_base.toFixed(4)} = ${fmt.currency(perShare, c, 4)}/share`,
      );
      formulaLines.push(
        `3. Your zakatable base: ${fmt.number(row.quantity, 2)} shares × ${fmt.currency(perShare, c, 4)} = ${fmt.currency(row.zakatable_amount, c, 2)}`,
      );
    }
  } else {
    formulaLines.push(
      `1. Basis (${row.basis_label}): ${fmt.currency(row.market_value, c)} × ${fmt.pct(row.effective_ratio_pct, 2)} = ${fmt.currency(row.zakatable_amount, c, 2)}`,
    );
    if (row.fundamental_error) {
      formulaLines.push(`   Note: ${row.fundamental_error}`);
    }
  }
  formulaLines.push(
    `→ Zakat payable: ${fmt.currency(row.zakatable_amount, c, 2)} × ${r.rate_pct}% = ${fmt.currency(row.zakat_due, c, 2)}`,
  );

  const intentOptions = Object.entries(INTENT_LABELS)
    .map(
      ([val, lbl]) =>
        `<option value="${val}"${row.intent === val ? " selected" : ""}>${escapeHtml(lbl)}</option>`,
    )
    .join("");

  $("#zakat-modal-body").innerHTML = `
    ${bsHtml}
    <div class="zakat-formula">${formulaLines.map(escapeHtml).join("<br>")}</div>
    <form class="zakat-form" id="zakat-override-form">
      <label>
        Holding intent
        <select name="intent">${intentOptions}</select>
      </label>
      <label>
        Custom zakatable % (optional, 0–100)
        <input type="number" name="custom_ratio_pct" min="0" max="100" step="0.1"
          placeholder="Leave blank for method default"
          value="${row.custom_ratio_pct ?? ""}">
      </label>
      <label class="full">
        Notes
        <input type="text" name="notes" maxlength="500" placeholder="Optional reason (e.g., Bought Jan 2026 — per-lot Hawl)" value="${escapeHtml(row.notes || "")}">
      </label>
      <div class="full zakat-form-actions">
        <button type="button" id="zakat-override-reset">Reset to Auto</button>
        <button type="submit" class="primary">Save override</button>
      </div>
    </form>
  `;

  $("#zakat-override-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const rawRatio = String(fd.get("custom_ratio_pct") ?? "").trim();
    try {
      await saveOverride(row.symbol, {
        intent: fd.get("intent"),
        custom_ratio_pct: rawRatio === "" ? null : Number(rawRatio),
        notes: String(fd.get("notes") ?? ""),
      });
      closeModal();
    } catch (err) {
      alert(err.message);
    }
  });

  $("#zakat-override-reset").addEventListener("click", async () => {
    try {
      await resetOverride(row.symbol);
      closeModal();
    } catch (err) {
      alert(err.message);
    }
  });
}

/* ------------------------------------------------------------------- CSV */

function csvEscape(val) {
  const s = String(val ?? "");
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function exportCsv() {
  const r = zState.report;
  if (!r) return;
  const c = r.base_currency || "USD";
  const lines = [
    [
      "Symbol",
      "Description",
      "Category",
      "Quantity",
      `Market Value (${c})`,
      "Intent",
      "Basis",
      "Hawl",
      "Zakatable %",
      `Zakatable Amount (${c})`,
      `Zakat Due (${c})`,
      "Notes",
    ].map(csvEscape).join(","),
  ];

  for (const row of r.positions || []) {
    lines.push(
      [
        row.symbol,
        row.description,
        row.category,
        row.quantity,
        row.market_value,
        row.intent,
        row.basis_label,
        row.hawl?.label || "",
        row.effective_ratio_pct,
        row.zakatable_amount,
        row.zakat_due,
        row.notes || "",
      ].map(csvEscape).join(","),
    );
  }

  for (const cash of r.cash || []) {
    lines.push(
      [
        `CASH:${cash.currency}`,
        `${cash.currency} cash balance`,
        "cash",
        cash.amount,
        cash.amount_base,
        r.settings?.include_cash ? "included" : "excluded",
        r.settings?.include_cash ? "100% cash" : "Excluded",
        "",
        r.settings?.include_cash ? 100 : 0,
        cash.zakatable_amount,
        cash.zakat_due,
        "",
      ].map(csvEscape).join(","),
    );
  }

  lines.push(
    [
      "TOTAL",
      `${METHOD_META[r.settings?.method]?.label || r.settings?.method} (${r.rate_pct}%)`,
      "",
      "",
      r.summary?.total_wealth,
      "",
      "",
      "",
      "",
      r.summary?.total_zakatable,
      r.summary?.total_zakat,
      "",
    ].map(csvEscape).join(","),
  );

  const blob = new Blob([lines.join("\r\n")], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const stamp = new Date().toISOString().slice(0, 10);
  a.href = url;
  a.download = `zakat-report-${stamp}.csv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

/* ----------------------------------------------------------------- lifecycle */

export function initZakat() {
  if (zState.initialized) return;
  zState.initialized = true;

  $$("[data-zakat-method]").forEach((btn) => {
    btn.addEventListener("click", () => {
      saveZakatSettings({ method: btn.dataset.zakatMethod });
    });
  });

  $$("[data-zakat-proxy]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pct = Number(btn.dataset.zakatProxy);
      saveZakatSettings({ proxy_pct: pct });
    });
  });

  const proxyInput = $("#zakat-proxy-input");
  if (proxyInput) {
    proxyInput.addEventListener("change", () => {
      const val = Number(proxyInput.value);
      if (Number.isFinite(val)) {
        saveZakatSettings({ proxy_pct: Math.max(0, Math.min(100, val)) });
      }
    });
  }

  $$("[data-zakat-calendar]").forEach((btn) => {
    btn.addEventListener("click", () => {
      saveZakatSettings({ calendar: btn.dataset.zakatCalendar });
    });
  });

  $$("[data-zakat-nisab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      saveZakatSettings({ nisab_standard: btn.dataset.zakatNisab });
    });
  });

  const cashToggle = $("#zakat-include-cash");
  if (cashToggle) {
    cashToggle.addEventListener("change", () => {
      saveZakatSettings({ include_cash: cashToggle.checked });
    });
  }

  $("#zakat-refresh")?.addEventListener("click", triggerZakatRefresh);
  $("#zakat-export-csv")?.addEventListener("click", exportCsv);

  $("#zakat-search")?.addEventListener("input", (e) => {
    zState.search = e.target.value.trim();
    if (zState.report) renderPositionsTable(zState.report);
  });

  $("#zakat-modal-close")?.addEventListener("click", closeModal);
  $("#zakat-modal-overlay")?.addEventListener("click", (e) => {
    if (e.target.id === "zakat-modal-overlay") closeModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#zakat-modal-overlay")?.hidden) {
      closeModal();
    }
  });
}

export function onZakatTabShown() {
  zState.active = true;
  if (zState.report) {
    renderZakat();
    syncZakatPoll();
  }
  loadZakat();
}

export function onZakatTabHidden() {
  zState.active = false;
  stopZakatPoll();
}

export function refreshZakatIfLoaded() {
  if (zState.active || zState.report) {
    loadZakat();
  }
}
