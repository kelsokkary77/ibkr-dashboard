import { fmt } from "./charts.js";

/**
 * Pure technical & series helpers (exported for testing and reuse).
 */

export function computeSMA(bars, period) {
  const out = new Array(bars.length).fill(null);
  if (!bars.length || period <= 0) return out;
  let sum = 0;
  for (let i = 0; i < bars.length; i += 1) {
    sum += Number(bars[i].close) || 0;
    if (i >= period) {
      sum -= Number(bars[i - period].close) || 0;
    }
    if (i >= period - 1) {
      out[i] = sum / period;
    }
  }
  return out;
}

export function computeRSI(bars, period = 14) {
  const out = new Array(bars.length).fill(null);
  if (bars.length <= period || period <= 0) return out;

  let avgGain = 0;
  let avgLoss = 0;
  for (let i = 1; i <= period; i += 1) {
    const diff = bars[i].close - bars[i - 1].close;
    if (diff >= 0) avgGain += diff;
    else avgLoss += -diff;
  }
  avgGain /= period;
  avgLoss /= period;

  const toRsi = (g, l) => {
    if (l === 0) return g === 0 ? 50 : 100;
    const rs = g / l;
    return 100 - 100 / (1 + rs);
  };

  out[period] = toRsi(avgGain, avgLoss);
  for (let i = period + 1; i < bars.length; i += 1) {
    const diff = bars[i].close - bars[i - 1].close;
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? -diff : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    out[i] = toRsi(avgGain, avgLoss);
  }
  return out;
}

function mondayOfIsoDate(iso) {
  const d = new Date(`${String(iso).slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
  const day = d.getUTCDay(); // 0=Sun..6=Sat
  const diff = day === 0 ? -6 : 1 - day;
  d.setUTCDate(d.getUTCDate() + diff);
  return d.toISOString().slice(0, 10);
}

export function aggregateWeekly(bars) {
  if (!bars.length) return [];
  const out = [];
  let curWeek = null;
  let bucket = null;
  for (const bar of bars) {
    const weekStart = mondayOfIsoDate(bar.as_of);
    if (weekStart !== curWeek) {
      if (bucket) out.push(bucket);
      curWeek = weekStart;
      bucket = {
        as_of: bar.as_of,
        week_start: weekStart,
        open: bar.open,
        high: bar.high,
        low: bar.low,
        close: bar.close,
        volume: bar.volume || 0,
      };
    } else {
      bucket.as_of = bar.as_of;
      bucket.high = Math.max(bucket.high, bar.high);
      bucket.low = Math.min(bucket.low, bar.low);
      bucket.close = bar.close;
      bucket.volume += bar.volume || 0;
    }
  }
  if (bucket) out.push(bucket);
  return out;
}

export function sliceRangeIndices(bars, rangeKey) {
  const n = bars.length;
  if (!n) return { startIdx: 0, endIdx: 0 };
  const lastIso = bars[n - 1].as_of;
  const lastDate = new Date(`${lastIso}T00:00:00Z`);
  if (Number.isNaN(lastDate.getTime())) return { startIdx: 0, endIdx: n - 1 };

  const cutoff = new Date(lastDate);
  switch (rangeKey) {
    case "1M":
      cutoff.setUTCMonth(cutoff.getUTCMonth() - 1);
      break;
    case "3M":
      cutoff.setUTCMonth(cutoff.getUTCMonth() - 3);
      break;
    case "6M":
      cutoff.setUTCMonth(cutoff.getUTCMonth() - 6);
      break;
    case "YTD":
      cutoff.setUTCMonth(0, 1);
      break;
    case "1Y":
      cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 1);
      break;
    case "2Y":
      cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 2);
      break;
    case "5Y":
    default:
      cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 5);
      break;
  }

  const cutoffIso = cutoff.toISOString().slice(0, 10);
  let startIdx = bars.findIndex((b) => b.as_of >= cutoffIso);
  if (startIdx < 0) startIdx = 0;
  // Ensure at least a handful of bars are visible if range is tiny.
  if (n - startIdx < Math.min(n, 10)) startIdx = Math.max(0, n - 10);
  return { startIdx, endIdx: n - 1 };
}

/* ---------------------------------------------------------- color helpers */

function cssVar(name, fallback) {
  const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return val || fallback;
}

function withAlpha(color, alpha) {
  const c = color.trim();
  if (c.startsWith("#")) {
    let hex = c.slice(1);
    if (hex.length === 3) {
      hex = hex.split("").map((ch) => ch + ch).join("");
    }
    if (hex.length === 6) {
      const r = parseInt(hex.slice(0, 2), 16);
      const g = parseInt(hex.slice(2, 4), 16);
      const b = parseInt(hex.slice(4, 6), 16);
      return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }
  }
  const rgbMatch = c.match(/^rgba?\(([^)]+)\)$/i);
  if (rgbMatch) {
    const parts = rgbMatch[1].split(",").slice(0, 3).map((s) => s.trim());
    return `rgba(${parts.join(", ")}, ${alpha})`;
  }
  return c;
}

function nicePriceStep(min, max, targetTicks = 5) {
  const span = Math.max(1e-9, max - min);
  const raw = span / Math.max(2, targetTicks);
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  const mult = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
  return mult * mag;
}

function formatPriceTick(val, span) {
  const digits = val >= 1000 && span >= 10 ? 0 : val >= 100 ? 2 : val >= 10 ? 2 : 3;
  return fmt.number(val, digits);
}

function formatAxisDate(iso, showYear) {
  return fmt.date(iso, showYear ? { month: "short", year: "2-digit" } : { month: "short", day: "numeric" });
}

function compactVolume(v) {
  if (!Number.isFinite(v) || v <= 0) return "0";
  if (v >= 1e9) return `${(v / 1e9).toFixed(1)}B`;
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(0)}K`;
  return String(Math.round(v));
}

function roundRectPath(ctx, x, y, w, h, r) {
  const rad = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rad, y);
  ctx.lineTo(x + w - rad, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + rad);
  ctx.lineTo(x + w, y + h - rad);
  ctx.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
  ctx.lineTo(x + rad, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - rad);
  ctx.lineTo(x, y + rad);
  ctx.quadraticCurveTo(x, y, x + rad, y);
  ctx.closePath();
}

/* ----------------------------------------------------------- main widget */

export function createStockChart(container, initialOptions = {}) {
  const canvas = document.createElement("canvas");
  canvas.className = "stock-chart-canvas";
  canvas.style.display = "block";
  canvas.style.width = "100%";
  canvas.style.touchAction = "pan-y";
  container.innerHTML = "";
  container.appendChild(canvas);

  const ctx = canvas.getContext("2d");

  let opts = {
    bars: [],
    markers: [],
    currency: "USD",
    avgCost: 0,
    currentPrice: 0,
    range: "6M",
    mode: "candles",
    indicators: { volume: true, sma50: true, sma200: true, rsi: false },
    onHover: null,
    onZoomChange: null,
    ...initialOptions,
  };

  let prepared = {
    series: [],
    sma50: [],
    sma200: [],
    rsi: [],
    isWeekly: false,
    markerMap: new Map(), // barIdx -> array of markers
  };

  let viewStart = 0;
  let viewEnd = 0;
  let defaultStart = 0;
  let defaultEnd = 0;
  let isCustomZoom = false;

  let hoverIdx = null;
  let hoverY = null;
  let focusedIdx = null;
  let dragging = false;
  let dragStartX = 0;
  let dragStartViewStart = 0;
  let dragStartViewEnd = 0;
  let lastLayout = null;
  let rafPending = false;

  function findBarIndexForDate(isoDate, series = prepared.series, isWeekly = prepared.isWeekly) {
    const mDate = String(isoDate || "").slice(0, 10);
    if (!mDate || !series.length) return -1;
    let idx = -1;
    if (isWeekly) {
      idx = series.findIndex(
        (b) => (b.week_start || b.as_of) <= mDate && mDate <= b.as_of,
      );
    } else {
      idx = series.findIndex((b) => b.as_of === mDate);
    }
    if (idx < 0) {
      const candIdx = series.findIndex((b) => b.as_of >= mDate);
      if (candIdx >= 0) {
        const diffDays =
          (Date.parse(`${series[candIdx].as_of}T00:00:00Z`) -
            Date.parse(`${mDate}T00:00:00Z`)) /
          86400000;
        if (diffDays <= 5) idx = candIdx;
      }
    }
    return idx;
  }

  function buildPrepared() {
    const rawBars = Array.isArray(opts.bars) ? opts.bars : [];
    const isWeekly = opts.range === "5Y" && opts.mode === "candles";
    const series = isWeekly ? aggregateWeekly(rawBars) : rawBars;

    // Compute indicators across the full series BEFORE slicing so there is no
    // warm-up gap at the left edge of 1M/3M/6M/1Y.
    const sma50 = computeSMA(series, 50);
    const sma200 = computeSMA(series, 200);
    const rsi = computeRSI(series, 14);

    // Map markers onto bar indices.
    const markerMap = new Map();
    const markers = Array.isArray(opts.markers) ? opts.markers : [];
    if (series.length && markers.length) {
      for (const m of markers) {
        const idx = findBarIndexForDate(m.as_of, series, isWeekly);
        if (idx >= 0) {
          if (!markerMap.has(idx)) markerMap.set(idx, []);
          markerMap.get(idx).push(m);
        }
      }
    }

    prepared = { series, sma50, sma200, rsi, isWeekly, markerMap };

    const sliced = sliceRangeIndices(series, opts.range);
    defaultStart = sliced.startIdx;
    defaultEnd = sliced.endIdx;
    if (!isCustomZoom || viewEnd >= series.length || viewStart < 0) {
      viewStart = defaultStart;
      viewEnd = defaultEnd;
      isCustomZoom = false;
    }
  }

  function notifyZoom(flag) {
    if (flag !== isCustomZoom) {
      isCustomZoom = flag;
      if (typeof opts.onZoomChange === "function") opts.onZoomChange(isCustomZoom);
    }
  }

  function emitHover(idx) {
    if (typeof opts.onHover !== "function") return;
    const { series, sma50, sma200, rsi, markerMap, isWeekly } = prepared;
    if (!series.length) {
      opts.onHover(null);
      return;
    }
    const useIdx = idx !== null && idx >= 0 && idx < series.length ? idx : series.length - 1;
    const bar = series[useIdx];
    const prevClose = useIdx > 0 ? series[useIdx - 1].close : bar.open;
    const changePct = prevClose ? ((bar.close - prevClose) / prevClose) * 100 : 0;
    opts.onHover({
      bar,
      prevClose,
      changePct,
      sma50: sma50[useIdx],
      sma200: sma200[useIdx],
      rsi: rsi[useIdx],
      markersOnBar: markerMap.get(useIdx) || [],
      isWeekly,
      isHovered: idx !== null,
    });
  }

  function scheduleDraw() {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(() => {
      rafPending = false;
      draw();
    });
  }

  function draw() {
    const width = container.clientWidth;
    if (width <= 0) return;

    const showRsi = Boolean(opts.indicators?.rsi);
    const showVol = Boolean(opts.indicators?.volume);
    const height = showRsi ? 510 : 410;

    const dpr = Math.max(1, window.devicePixelRatio || 1);
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.style.height = `${height}px`;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const palette = {
      surface: cssVar("--surface-1", "#fcfcfb"),
      sunken: cssVar("--surface-sunken", "#f2f1ed"),
      text: cssVar("--text-primary", "#0b0b0b"),
      textSec: cssVar("--text-secondary", "#52514e"),
      muted: cssVar("--text-muted", "#898781"),
      grid: cssVar("--grid", "#e1e0d9"),
      axis: cssVar("--axis", "#c3c2b7"),
      up: cssVar("--delta-up", "#006300"),
      down: cssVar("--delta-down", "#d03b3b"),
      line: cssVar("--series-1", "#2a78d6"),
      avg: cssVar("--series-2", "#eb6834"),
      sma50: cssVar("--series-4", "#eda100"),
      sma200: cssVar("--series-7", "#4a3aa7"),
      font: cssVar("--font", "system-ui, sans-serif"),
    };

    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = palette.surface;
    ctx.fillRect(0, 0, width, height);

    const { series, sma50, sma200, rsi, markerMap } = prepared;
    if (!series.length) {
      ctx.fillStyle = palette.muted;
      ctx.font = `13px ${palette.font}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("No historical OHLCV bars available for this holding.", width / 2, height / 2);
      lastLayout = null;
      return;
    }

    const start = Math.max(0, Math.min(viewStart, series.length - 1));
    const end = Math.max(start, Math.min(viewEnd, series.length - 1));
    const count = end - start + 1;

    const padLeft = 10;
    const padRight = 72;
    const padTop = 14;
    const padBottom = 26;
    const plotW = Math.max(40, width - padLeft - padRight);
    const rightMargin = Math.min(28, Math.max(14, Math.round(plotW * 0.03)));
    const dataW = Math.max(20, plotW - rightMargin);
    const totalPlotH = height - padTop - padBottom;

    // Vertical pane allocation.
    const paneGap = 12;
    let rsiH = showRsi ? 96 : 0;
    let volH = showVol ? (showRsi ? 62 : 76) : 0;
    const gaps = (showVol ? paneGap : 0) + (showRsi ? paneGap : 0);
    const priceH = Math.max(150, totalPlotH - volH - rsiH - gaps);

    const priceTop = padTop;
    const priceBottom = priceTop + priceH;
    const volTop = showVol ? priceBottom + paneGap : priceBottom;
    const volBottom = volTop + volH;
    const rsiTop = showRsi ? (showVol ? volBottom : priceBottom) + paneGap : volBottom;
    const rsiBottom = rsiTop + rsiH;

    lastLayout = {
      width,
      height,
      padLeft,
      padRight,
      plotW,
      dataW,
      priceTop,
      priceBottom,
      volTop,
      volBottom,
      rsiTop,
      rsiBottom,
      start,
      end,
      count,
    };

    // Determine visible price domain from visible candles + enabled visible SMAs.
    let minP = Infinity;
    let maxP = -Infinity;
    let maxVol = 0;
    for (let i = start; i <= end; i += 1) {
      const b = series[i];
      if (opts.mode === "candles") {
        minP = Math.min(minP, b.low);
        maxP = Math.max(maxP, b.high);
      } else {
        minP = Math.min(minP, b.close);
        maxP = Math.max(maxP, b.close);
      }
      if (opts.indicators?.sma50 && sma50[i] !== null) {
        minP = Math.min(minP, sma50[i]);
        maxP = Math.max(maxP, sma50[i]);
      }
      if (opts.indicators?.sma200 && sma200[i] !== null) {
        minP = Math.min(minP, sma200[i]);
        maxP = Math.max(maxP, sma200[i]);
      }
      if (b.volume > maxVol) maxVol = b.volume;
    }

    if (!Number.isFinite(minP) || !Number.isFinite(maxP)) {
      minP = 0;
      maxP = 100;
    }
    if (maxP <= minP) {
      minP *= 0.96;
      maxP *= 1.04;
    }

    const baseSpan = maxP - minP;
    const avgCost = Number(opts.avgCost) || 0;
    let avgInRange = false;
    if (avgCost > 0) {
      if (avgCost >= minP - baseSpan * 0.15 && avgCost <= maxP + baseSpan * 0.15) {
        avgInRange = true;
        minP = Math.min(minP, avgCost);
        maxP = Math.max(maxP, avgCost);
      }
    }

    // Add padding so larger trade markers & labels never clip.
    const rawSpan = Math.max(1e-6, maxP - minP);
    minP -= rawSpan * 0.11;
    maxP += rawSpan * 0.11;
    const priceSpan = maxP - minP;

    const xFor = (i) => padLeft + ((i - start + 0.5) / count) * dataW;
    const yForPrice = (p) => priceTop + ((maxP - p) / priceSpan) * priceH;
    const priceForY = (y) => maxP - ((y - priceTop) / priceH) * priceSpan;

    // Horizontal price grid + right Y-axis labels.
    const step = nicePriceStep(minP, maxP, 5);
    const firstTick = Math.ceil(minP / step) * step;
    ctx.strokeStyle = palette.grid;
    ctx.lineWidth = 1;
    ctx.font = `11px ${palette.font}`;
    ctx.fillStyle = palette.muted;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    for (let tick = firstTick; tick <= maxP + step * 0.001; tick += step) {
      const y = Math.round(yForPrice(tick)) + 0.5;
      if (y < priceTop + 4 || y > priceBottom - 4) continue;
      ctx.beginPath();
      ctx.moveTo(padLeft, y);
      ctx.lineTo(padLeft + plotW, y);
      ctx.stroke();
      ctx.fillText(formatPriceTick(tick, priceSpan), padLeft + plotW + 6, y);
    }

    // Right axis border line.
    ctx.strokeStyle = palette.axis;
    ctx.beginPath();
    ctx.moveTo(padLeft + plotW + 0.5, priceTop);
    ctx.lineTo(padLeft + plotW + 0.5, showRsi ? rsiBottom : showVol ? volBottom : priceBottom);
    ctx.stroke();

    // X-axis vertical grid & date labels.
    const maxXTicks = Math.max(3, Math.floor(plotW / 96));
    const xStep = Math.max(1, Math.ceil(count / maxXTicks));
    const showYear =
      series[start].as_of.slice(0, 4) !== series[end].as_of.slice(0, 4) || count > 200;
    const dateY = (showRsi ? rsiBottom : showVol ? volBottom : priceBottom) + 14;
    ctx.fillStyle = palette.muted;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    let lastLabelRight = -Infinity;
    for (let i = start; i <= end; i += xStep) {
      const x = xFor(i);
      const label = formatAxisDate(series[i].as_of, showYear);
      const w = ctx.measureText(label).width;
      if (x - w / 2 > lastLabelRight + 10 && x + w / 2 < padLeft + plotW) {
        ctx.strokeStyle = palette.grid;
        ctx.beginPath();
        ctx.moveTo(Math.round(x) + 0.5, priceTop);
        ctx.lineTo(Math.round(x) + 0.5, showRsi ? rsiBottom : showVol ? volBottom : priceBottom);
        ctx.stroke();
        ctx.fillText(label, x, dateY);
        lastLabelRight = x + w / 2;
      }
    }

    // Clip price pane for candles/lines.
    ctx.save();
    ctx.beginPath();
    ctx.rect(padLeft, priceTop, plotW, priceH);
    ctx.clip();

    // Draw candles or line.
    const slotW = dataW / count;
    const bodyW = Math.max(1.5, Math.min(14, slotW * 0.68));

    if (opts.mode === "candles") {
      for (let i = start; i <= end; i += 1) {
        const b = series[i];
        const x = xFor(i);
        const isUp = b.close >= b.open;
        const color = isUp ? palette.up : palette.down;

        const yHigh = yForPrice(b.high);
        const yLow = yForPrice(b.low);
        const yOpen = yForPrice(b.open);
        const yClose = yForPrice(b.close);

        ctx.strokeStyle = color;
        ctx.lineWidth = Math.max(1, Math.min(1.8, bodyW * 0.2));
        ctx.beginPath();
        ctx.moveTo(x, yHigh);
        ctx.lineTo(x, yLow);
        ctx.stroke();

        const top = Math.min(yOpen, yClose);
        const rectH = Math.max(1.5, Math.abs(yClose - yOpen));
        ctx.fillStyle = color;
        ctx.fillRect(x - bodyW / 2, top, bodyW, rectH);
      }
    } else {
      // Smooth line + subtle 10% area fill.
      ctx.beginPath();
      for (let i = start; i <= end; i += 1) {
        const x = xFor(i);
        const y = yForPrice(series[i].close);
        if (i === start) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = palette.line;
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.stroke();

      ctx.lineTo(xFor(end), priceBottom);
      ctx.lineTo(xFor(start), priceBottom);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, priceTop, 0, priceBottom);
      grad.addColorStop(0, withAlpha(palette.line, 0.16));
      grad.addColorStop(1, withAlpha(palette.line, 0.01));
      ctx.fillStyle = grad;
      ctx.fill();
    }

    // Moving averages.
    const drawMA = (arr, color) => {
      ctx.beginPath();
      let started = false;
      for (let i = start; i <= end; i += 1) {
        const val = arr[i];
        if (val === null || val === undefined) {
          started = false;
          continue;
        }
        const x = xFor(i);
        const y = yForPrice(val);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      if (started) {
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
    };

    if (opts.indicators?.sma50) drawMA(sma50, palette.sma50);
    if (opts.indicators?.sma200) drawMA(sma200, palette.sma200);

    // Average buy price overlay (in-range dashed line).
    if (avgCost > 0 && avgInRange) {
      const yAvg = yForPrice(avgCost);
      ctx.save();
      ctx.setLineDash([6, 4]);
      ctx.strokeStyle = palette.avg;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(padLeft, yAvg);
      ctx.lineTo(padLeft + plotW, yAvg);
      ctx.stroke();
      ctx.restore();
    }

    // Focused trade highlight column behind candles/markers.
    if (focusedIdx !== null && focusedIdx >= start && focusedIdx <= end) {
      const fx = xFor(focusedIdx);
      const bandW = Math.max(12, Math.min(28, slotW * 1.4));
      ctx.fillStyle = withAlpha(palette.line, 0.12);
      ctx.fillRect(fx - bandW / 2, priceTop, bandW, priceH);
      ctx.save();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = withAlpha(palette.line, 0.7);
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.moveTo(fx, priceTop);
      ctx.lineTo(fx, priceBottom);
      ctx.stroke();
      ctx.restore();
    }

    // Buy / Sell trade markers (prominent, with stem + highlight ring when focused).
    for (let i = start; i <= end; i += 1) {
      const ms = markerMap.get(i);
      if (!ms || !ms.length) continue;
      const b = series[i];
      const x = xFor(i);
      const isFocusedBar = i === focusedIdx;
      for (const m of ms) {
        const isBuy = m.side === "BUY";
        const size = Math.max(7.5, Math.min(10, slotW * 0.65)) + (isFocusedBar ? 2 : 0);
        const candleEdgeY = yForPrice(
          opts.mode === "candles" ? (isBuy ? b.low : b.high) : b.close,
        );
        const anchorY = isBuy
          ? Math.min(priceBottom - size - 4, candleEdgeY + size + 7)
          : Math.max(priceTop + size + 4, candleEdgeY - size - 7);
        const fillCol = isBuy ? palette.up : palette.down;

        // Subtle stem connecting candle edge to marker.
        ctx.strokeStyle = withAlpha(fillCol, 0.65);
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        ctx.moveTo(x, candleEdgeY);
        ctx.lineTo(x, anchorY);
        ctx.stroke();

        if (isFocusedBar) {
          ctx.beginPath();
          ctx.arc(x, anchorY, size + 5, 0, Math.PI * 2);
          ctx.fillStyle = withAlpha(fillCol, 0.22);
          ctx.fill();
          ctx.strokeStyle = fillCol;
          ctx.lineWidth = 1.5;
          ctx.stroke();
        }

        ctx.fillStyle = fillCol;
        ctx.strokeStyle = palette.surface;
        ctx.lineWidth = 2;
        ctx.beginPath();
        if (isBuy) {
          ctx.moveTo(x, anchorY - size);
          ctx.lineTo(x + size * 0.95, anchorY + size * 0.85);
          ctx.lineTo(x - size * 0.95, anchorY + size * 0.85);
        } else {
          ctx.moveTo(x, anchorY + size);
          ctx.lineTo(x + size * 0.95, anchorY - size * 0.85);
          ctx.lineTo(x - size * 0.95, anchorY - size * 0.85);
        }
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }
    }

    // Off-range average cost pinned pill (when avgCost is far above/below visible range).
    if (avgCost > 0 && !avgInRange) {
      const curP = Number(opts.currentPrice) || series[series.length - 1].close;
      const diffPct = avgCost > 0 ? ((curP / avgCost) - 1) * 100 : 0;
      const isBelow = avgCost < minP;
      const arrow = isBelow ? "↓" : "↑";
      const label = `${arrow} Avg ${fmt.number(avgCost, 2)} (${fmt.signedPct(diffPct, 1)})`;
      ctx.font = `600 11px ${palette.font}`;
      const tw = ctx.measureText(label).width + 14;
      const pillY = isBelow ? priceBottom - 24 : priceTop + 6;
      const pillX = padLeft + 8;
      ctx.fillStyle = withAlpha(palette.avg, 0.14);
      ctx.strokeStyle = withAlpha(palette.avg, 0.65);
      ctx.lineWidth = 1;
      roundRectPath(ctx, pillX, pillY, tw, 19, 5);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = palette.avg;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(label, pillX + 7, pillY + 9.5);
    }

    ctx.restore(); // end price clip

    // Right-axis pills for Last price & in-range Avg price.
    const drawAxisPill = (y, text, bg, fg = "#ffffff") => {
      const clampedY = Math.max(priceTop + 9, Math.min(priceBottom - 9, y));
      ctx.font = `600 11px ${palette.font}`;
      const w = Math.max(padRight - 6, ctx.measureText(text).width + 10);
      roundRectPath(ctx, padLeft + plotW + 2, clampedY - 9, Math.min(w, padRight - 4), 18, 4);
      ctx.fillStyle = bg;
      ctx.fill();
      ctx.fillStyle = fg;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(text, padLeft + plotW + 6, clampedY);
    };

    const lastClose = Number(opts.currentPrice) || series[series.length - 1].close;
    const prevBarClose = series.length > 1 ? series[series.length - 2].close : lastClose;
    drawAxisPill(
      yForPrice(lastClose),
      formatPriceTick(lastClose, priceSpan),
      lastClose >= prevBarClose ? palette.up : palette.down,
    );
    if (avgCost > 0 && avgInRange) {
      drawAxisPill(
        yForPrice(avgCost),
        `Avg ${formatPriceTick(avgCost, priceSpan)}`,
        palette.avg,
      );
    }

    // Volume sub-pane.
    if (showVol) {
      ctx.strokeStyle = palette.grid;
      ctx.beginPath();
      ctx.moveTo(padLeft, volTop + 0.5);
      ctx.lineTo(padLeft + plotW, volTop + 0.5);
      ctx.stroke();

      ctx.fillStyle = palette.muted;
      ctx.font = `10px ${palette.font}`;
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillText(`Vol ${compactVolume(maxVol)}`, padLeft + plotW + 6, volTop + 2);

      const safeMaxVol = maxVol > 0 ? maxVol : 1;
      for (let i = start; i <= end; i += 1) {
        const b = series[i];
        const barH = (b.volume / safeMaxVol) * (volH - 6);
        if (barH <= 0) continue;
        const x = xFor(i);
        const isUp = b.close >= b.open;
        ctx.fillStyle = withAlpha(isUp ? palette.up : palette.down, 0.42);
        ctx.fillRect(x - bodyW / 2, volBottom - barH, bodyW, barH);
      }
    }

    // RSI(14) sub-pane.
    if (showRsi) {
      ctx.strokeStyle = palette.grid;
      ctx.beginPath();
      ctx.moveTo(padLeft, rsiTop + 0.5);
      ctx.lineTo(padLeft + plotW, rsiTop + 0.5);
      ctx.stroke();

      const yForRsi = (val) => rsiTop + ((100 - val) / 100) * rsiH;
      const y70 = yForRsi(70);
      const y30 = yForRsi(30);

      // 30-70 band.
      ctx.fillStyle = withAlpha(palette.line, 0.06);
      ctx.fillRect(padLeft, y70, plotW, y30 - y70);

      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = palette.axis;
      ctx.beginPath();
      ctx.moveTo(padLeft, y70);
      ctx.lineTo(padLeft + plotW, y70);
      ctx.moveTo(padLeft, y30);
      ctx.lineTo(padLeft + plotW, y30);
      ctx.stroke();
      ctx.restore();

      ctx.fillStyle = palette.muted;
      ctx.font = `10px ${palette.font}`;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText("RSI 70", padLeft + plotW + 6, y70);
      ctx.fillText("RSI 30", padLeft + plotW + 6, y30);

      ctx.beginPath();
      let started = false;
      for (let i = start; i <= end; i += 1) {
        const val = rsi[i];
        if (val === null || val === undefined) {
          started = false;
          continue;
        }
        const x = xFor(i);
        const y = yForRsi(val);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      if (started) {
        ctx.strokeStyle = palette.line;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
    }

    // Crosshair overlay.
    if (hoverIdx !== null && hoverIdx >= start && hoverIdx <= end) {
      const cx = xFor(hoverIdx);
      const cy =
        hoverY !== null && hoverY >= priceTop && hoverY <= priceBottom
          ? hoverY
          : yForPrice(series[hoverIdx].close);

      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = palette.textSec;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, priceTop);
      ctx.lineTo(cx, showRsi ? rsiBottom : showVol ? volBottom : priceBottom);
      if (hoverY !== null && hoverY >= priceTop && hoverY <= priceBottom) {
        ctx.moveTo(padLeft, cy);
        ctx.lineTo(padLeft + plotW, cy);
      }
      ctx.stroke();
      ctx.restore();

      if (hoverY !== null && hoverY >= priceTop && hoverY <= priceBottom) {
        drawAxisPill(
          cy,
          formatPriceTick(priceForY(cy), priceSpan),
          palette.sunken,
          palette.text,
        );
      }
    }
  }

  function idxFromClientX(clientX) {
    if (!lastLayout) return null;
    const rect = canvas.getBoundingClientRect();
    const x = clientX - rect.left;
    const { padLeft, plotW, dataW, start, count } = lastLayout;
    if (x < padLeft || x > padLeft + plotW) return null;
    const rel = Math.max(0, Math.min(0.999999, (x - padLeft) / dataW));
    return Math.max(start, Math.min(lastLayout.end, start + Math.floor(rel * count)));
  }

  function onPointerDown(e) {
    if (!lastLayout || e.button !== 0) return;
    dragging = true;
    dragStartX = e.clientX;
    dragStartViewStart = viewStart;
    dragStartViewEnd = viewEnd;
    canvas.style.cursor = "grabbing";
    canvas.setPointerCapture?.(e.pointerId);
  }

  function onPointerMove(e) {
    if (!lastLayout) return;
    const rect = canvas.getBoundingClientRect();
    const y = e.clientY - rect.top;

    if (dragging) {
      const dx = e.clientX - dragStartX;
      const span = dragStartViewEnd - dragStartViewStart;
      const barsShift = Math.round((-dx / Math.max(1, lastLayout.dataW)) * (span + 1));
      const n = prepared.series.length;
      let nextStart = dragStartViewStart + barsShift;
      let nextEnd = nextStart + span;
      if (nextStart < 0) {
        nextStart = 0;
        nextEnd = span;
      }
      if (nextEnd >= n) {
        nextEnd = n - 1;
        nextStart = Math.max(0, nextEnd - span);
      }
      if (nextStart !== viewStart || nextEnd !== viewEnd) {
        viewStart = nextStart;
        viewEnd = nextEnd;
        notifyZoom(viewStart !== defaultStart || viewEnd !== defaultEnd);
      }
    }

    const idx = idxFromClientX(e.clientX);
    hoverIdx = idx;
    hoverY = y;
    emitHover(idx);
    scheduleDraw();
  }

  function onPointerUp(e) {
    if (!dragging) return;
    dragging = false;
    canvas.style.cursor = "crosshair";
    canvas.releasePointerCapture?.(e.pointerId);
  }

  function onPointerLeave() {
    if (dragging) return;
    hoverIdx = null;
    hoverY = null;
    emitHover(null);
    scheduleDraw();
  }

  function onWheel(e) {
    if (!lastLayout || !prepared.series.length) return;
    const rect = canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    if (x < lastLayout.padLeft || x > lastLayout.padLeft + lastLayout.plotW) return;

    e.preventDefault();
    const n = prepared.series.length;
    const curSpan = viewEnd - viewStart + 1;
    const factor = e.deltaY > 0 ? 1.15 : 0.87;
    const nextSpan = Math.max(Math.min(n, 15), Math.min(n, Math.round(curSpan * factor)));
    if (nextSpan === curSpan) return;

    const anchorFrac = Math.max(0, Math.min(1, (x - lastLayout.padLeft) / lastLayout.dataW));
    const anchorIdx = viewStart + anchorFrac * (curSpan - 1);
    let nextStart = Math.round(anchorIdx - anchorFrac * (nextSpan - 1));
    let nextEnd = nextStart + nextSpan - 1;
    if (nextStart < 0) {
      nextStart = 0;
      nextEnd = nextSpan - 1;
    }
    if (nextEnd >= n) {
      nextEnd = n - 1;
      nextStart = Math.max(0, nextEnd - nextSpan + 1);
    }

    viewStart = nextStart;
    viewEnd = nextEnd;
    notifyZoom(viewStart !== defaultStart || viewEnd !== defaultEnd);
    scheduleDraw();
  }

  function resetZoom() {
    focusedIdx = null;
    viewStart = defaultStart;
    viewEnd = defaultEnd;
    notifyZoom(false);
    emitHover(null);
    scheduleDraw();
  }

  function focusDate(isoDate) {
    const { series } = prepared;
    const idx = findBarIndexForDate(isoDate);
    if (idx < 0 || !series.length) return false;

    const n = series.length;
    const curSpan = viewEnd - viewStart + 1;
    const targetSpan = Math.min(
      n,
      Math.max(Math.min(n, 30), Math.min(curSpan, 120)),
    );

    if (idx < viewStart || idx > viewEnd || curSpan > 120) {
      let nextStart = Math.round(idx - targetSpan / 2);
      let nextEnd = nextStart + targetSpan - 1;
      if (nextStart < 0) {
        nextStart = 0;
        nextEnd = Math.min(n - 1, targetSpan - 1);
      }
      if (nextEnd >= n) {
        nextEnd = n - 1;
        nextStart = Math.max(0, nextEnd - targetSpan + 1);
      }
      viewStart = nextStart;
      viewEnd = nextEnd;
      notifyZoom(viewStart !== defaultStart || viewEnd !== defaultEnd);
    }

    focusedIdx = idx;
    hoverIdx = idx;
    hoverY = null;
    emitHover(idx);
    scheduleDraw();
    return true;
  }

  canvas.style.cursor = "crosshair";
  canvas.addEventListener("pointerdown", onPointerDown);
  canvas.addEventListener("pointermove", onPointerMove);
  canvas.addEventListener("pointerup", onPointerUp);
  canvas.addEventListener("pointercancel", onPointerUp);
  canvas.addEventListener("pointerleave", onPointerLeave);
  canvas.addEventListener("dblclick", resetZoom);
  canvas.addEventListener("wheel", onWheel, { passive: false });

  const observer = new ResizeObserver(scheduleDraw);
  observer.observe(container);
  document.addEventListener("themechange", scheduleDraw);

  buildPrepared();
  emitHover(null);
  draw();

  return {
    render(nextOptions = {}) {
      const rangeChanged = nextOptions.range && nextOptions.range !== opts.range;
      const barsChanged = nextOptions.bars && nextOptions.bars !== opts.bars;
      const modeChanged = nextOptions.mode && nextOptions.mode !== opts.mode;
      opts = { ...opts, ...nextOptions };
      if (barsChanged) focusedIdx = null;
      if (rangeChanged || barsChanged || modeChanged) {
        isCustomZoom = false;
        if (typeof opts.onZoomChange === "function") opts.onZoomChange(false);
        if (!barsChanged && focusedIdx !== null) {
          // Keep focused date aligned if switching between daily/weekly or ranges.
          const oldSeries = prepared.series;
          const prevIso = oldSeries[focusedIdx]?.as_of;
          buildPrepared();
          focusedIdx = prevIso ? findBarIndexForDate(prevIso) : null;
          if (focusedIdx === -1) focusedIdx = null;
          emitHover(focusedIdx !== null ? focusedIdx : hoverIdx);
          scheduleDraw();
          return;
        }
      }
      buildPrepared();
      emitHover(hoverIdx);
      scheduleDraw();
    },
    focusDate,
    resetZoom,
    destroy() {
      observer.disconnect();
      document.removeEventListener("themechange", scheduleDraw);
      canvas.removeEventListener("pointerdown", onPointerDown);
      canvas.removeEventListener("pointermove", onPointerMove);
      canvas.removeEventListener("pointerup", onPointerUp);
      canvas.removeEventListener("pointercancel", onPointerUp);
      canvas.removeEventListener("pointerleave", onPointerLeave);
      canvas.removeEventListener("dblclick", resetZoom);
      canvas.removeEventListener("wheel", onWheel);
      container.innerHTML = "";
    },
  };
}
