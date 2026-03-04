/* ================================================================
   NIFTY/SENSEX Levels Dashboard – app.js v21
   Fixes: live chart updates, WS reconnect, symbol switching, history
   ================================================================ */

// Suppress lightweight-charts "Value is null" noise
window.addEventListener('error', (e) => {
  if (e.message && e.message.includes('Value is null')) { e.preventDefault(); return true; }
}, true);
const _origConsoleError = console.error;
console.error = function (...a) {
  if (typeof a[0] === 'string' && a[0].includes('Value is null')) return;
  _origConsoleError.apply(console, a);
};

// ── DOM refs ──
const chartContainer = document.getElementById('chart');
const lastPriceEl    = document.getElementById('lastPrice');
const lastUpdatedEl  = document.getElementById('lastUpdated');
const signalDisplay  = document.getElementById('signalDisplay');
const directionEl    = document.getElementById('direction');
const confidenceEl   = document.getElementById('confidence');
const qualityEl      = document.getElementById('quality');
const entryEl        = document.getElementById('entry');
const targetEl       = document.getElementById('target');
const stoplossEl     = document.getElementById('stoploss');
const rrEl           = document.getElementById('rr');
const zoneEl         = document.getElementById('zone');
const noteEl         = document.getElementById('note');
const refreshBtn     = document.getElementById('refreshBtn');
const symbolButtons  = document.querySelectorAll('.seg-btn');
const statusText     = document.getElementById('statusText');
const signalBadge    = document.querySelector('.signal-badge');

// ── State ──
let activeSymbol = 'NIFTY';
let chart = null;
let candleSeries = null;
let priceLines = [];
let lastCandle = null;
let ws = null;
let wsReconnectTimer = null;
let isChartReady = false;
let lastTickTime = 0;
let lastLevels = null;
let lastLevelGeneratedTime = null;
let autoRefreshInterval = null;
let resizeObserver = null;
let activeHistoryId = null;    // currently selected history item

const IST_OFFSET = 19800;           // 5h30m in seconds
const LEVEL_VALIDITY_MS = 15 * 60 * 1000;
const WS_RECONNECT_MS = 3000;       // reconnect after 3s

// ── Safe helpers ──
function safePriceToCoord(series, price) {
  try { const y = series.priceToCoordinate(price); return Number.isFinite(y) ? y : null; }
  catch { return null; }
}
function safeSetData(series, data) {
  try { series.setData(data); return true; } catch (e) { console.error('setData fail', e); return false; }
}
function safeUpdate(series, bar) {
  try { series.update(bar); return true; } catch (e) { console.error('update fail', e); return false; }
}

// ══════════════════════════════════════════════════════════════════
// CHART
// ══════════════════════════════════════════════════════════════════
function destroyChart() {
  if (resizeObserver) { resizeObserver.disconnect(); resizeObserver = null; }
  if (chart) { chart.remove(); chart = null; }
  candleSeries = null;
  priceLines = [];
  lastCandle = null;
  isChartReady = false;
}

function initChart() {
  if (chart) return true;
  if (!chartContainer || typeof window.LightweightCharts === 'undefined') return false;
  try {
    chart = window.LightweightCharts.createChart(chartContainer, {
      layout: { background: { color: '#111827' }, textColor: '#e5e7eb' },
      grid:   { vertLines: { color: '#1f2937' }, horzLines: { color: '#1f2937' } },
      timeScale: { timeVisible: true, secondsVisible: false, borderColor: '#1f2937' },
      rightPriceScale: { borderColor: '#1f2937', scaleMargins: { top: 0.1, bottom: 0.1 } },
      crosshair: { mode: window.LightweightCharts.CrosshairMode.Normal },
      handleScroll: { mouseWheel: true, pressedMouseMove: true },
      handleScale: { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
    });
    candleSeries = chart.addCandlestickSeries({
      upColor: '#22c55e', downColor: '#ef4444', borderVisible: false,
      wickUpColor: '#22c55e', wickDownColor: '#ef4444',
    });
    resizeObserver = new ResizeObserver(entries => {
      if (!entries.length || entries[0].target !== chartContainer) return;
      const r = entries[0].contentRect;
      chart.applyOptions({ width: r.width, height: r.height });
    });
    resizeObserver.observe(chartContainer);
    isChartReady = true;
    setStatus('Ready');
    return true;
  } catch (e) {
    console.error('Chart init failed:', e);
    setStatus('✗ Chart init failed');
    return false;
  }
}

function setStatus(msg) { if (statusText) statusText.textContent = msg; }

// ══════════════════════════════════════════════════════════════════
// PRICE LINES
// ══════════════════════════════════════════════════════════════════
function clearPriceLines() {
  priceLines.forEach(l => { try { candleSeries.removePriceLine(l); } catch {} });
  priceLines = [];
  try { candleSeries.setMarkers([]); } catch {}
}

function setPriceLines(levels) {
  if (!candleSeries || !isChartReady) return;
  const data = candleSeries.data();
  if (!data || !data.length) return;

  const entryVal  = Number(levels.entry);
  const targetVal = Number(levels.exit_target);
  const stopVal   = Number(levels.stoploss);
  if (![entryVal, targetVal, stopVal].every(Number.isFinite)) return;

  clearPriceLines();

  const isBuy = levels.direction === 'BUY';
  priceLines.push(candleSeries.createPriceLine({ price: entryVal,  color: isBuy ? '#22c55e' : '#ef4444', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Buy' : 'Sell' }));
  priceLines.push(candleSeries.createPriceLine({ price: targetVal, color: '#a855f7', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Long TP' : 'Short TP' }));
  priceLines.push(candleSeries.createPriceLine({ price: stopVal,   color: '#6b7280', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'SL' }));

  // Marker on last candle
  const markerTime = lastCandle ? lastCandle.time : data[data.length - 1].time;
  if (Number.isFinite(markerTime)) {
    candleSeries.setMarkers([{
      time: markerTime,
      position: isBuy ? 'belowBar' : 'aboveBar',
      color: isBuy ? '#22c55e' : '#ef4444',
      shape: isBuy ? 'arrowUp' : 'arrowDown',
      text: isBuy ? 'LONG' : 'SHORT',
    }]);
  }

  lastLevels = levels;
  lastLevelGeneratedTime = Date.now();
}

// ══════════════════════════════════════════════════════════════════
// LEVELS CARD
// ══════════════════════════════════════════════════════════════════
function updateLevelsCard(levels) {
  directionEl.textContent = levels.direction;
  directionEl.style.color = levels.direction === 'BUY' ? '#22c55e' : '#ef4444';
  directionEl.style.fontWeight = 'bold';

  if (signalBadge && signalDisplay) {
    signalBadge.className = 'signal-badge ' + (levels.direction === 'BUY' ? 'long' : 'short');
    signalDisplay.textContent = levels.direction === 'BUY' ? 'LONG' : 'SHORT';
  }
  confidenceEl.textContent = levels.confidence != null ? `${levels.confidence.toFixed(1)}%` : '--';

  if (qualityEl) {
    const q = levels.quality_score;
    if (q != null) {
      qualityEl.textContent = `${q.toFixed(0)}%`;
      qualityEl.style.color = q >= 70 ? '#22c55e' : q >= 50 ? '#eab308' : '#ef4444';
    } else { qualityEl.textContent = '--'; qualityEl.style.color = '#6b7280'; }
  }

  entryEl.textContent    = levels.entry != null ? levels.entry.toFixed(2) : '--';
  targetEl.textContent   = levels.exit_target != null ? levels.exit_target.toFixed(2) : '--';
  stoplossEl.textContent = levels.stoploss != null ? levels.stoploss.toFixed(2) : '--';
  rrEl.textContent       = levels.risk_reward_ratio != null ? `1:${levels.risk_reward_ratio.toFixed(2)}` : '--';

  if (zoneEl) zoneEl.textContent = levels.zone_description || '--';
  if (noteEl) {
    if (levels.action === 'WAIT') {
      noteEl.textContent = `⚠️ WAIT: ${levels.wait_reason || 'Low quality signal'}`;
      noteEl.style.color = '#ef4444';
    } else if (levels.position_status === 'HOLD') {
      noteEl.textContent = `HOLD: ${levels.hold_reason || 'No change'}`;
      noteEl.style.color = '#eab308';
    } else {
      noteEl.textContent = levels.entry_description || '--';
      noteEl.style.color = '#22c55e';
    }
  }
}

// ══════════════════════════════════════════════════════════════════
// WEBSOCKET – with auto-reconnect
// ══════════════════════════════════════════════════════════════════
function connectStream(symbol) {
  // Tear down previous
  if (wsReconnectTimer) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
  if (ws) {
    // CRITICAL: null handlers BEFORE close so old onclose doesn't fire
    ws.onopen = null;
    ws.onmessage = null;
    ws.onerror = null;
    ws.onclose = null;
    try { ws.close(); } catch {}
    ws = null;
  }

  const wsUrl = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/stream?symbol=${symbol}`;
  ws = new WebSocket(wsUrl);

  ws.onopen = () => {
    console.log('WS connected:', symbol);
    setStatus(`🟢 LIVE | ${symbol}`);
  };

  ws.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);

      // Outcome notification
      if (msg.type === 'outcome') {
        showOutcomeToast(msg.outcome, msg.direction, msg.price);
        return;
      }

      const ltp = Number(msg.ltp);
      if (!Number.isFinite(ltp)) return;

      // ALWAYS update header price (before any chart guard)
      if (lastPriceEl) lastPriceEl.textContent = ltp.toFixed(2);
      if (lastUpdatedEl) lastUpdatedEl.textContent = new Date().toLocaleTimeString('en-IN', {
        hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata'
      });

      // Chart guards
      if (!lastCandle || !candleSeries || !isChartReady) return;

      // Throttle chart updates to ~10 fps
      const now = performance.now();
      if (now - lastTickTime < 100) return;
      lastTickTime = now;

      // Candle update logic:
      //   Compare wall-clock IST epoch with lastCandle.time boundary
      const nowIST = Math.floor(Date.now() / 1000) + IST_OFFSET;
      const INTERVAL = 300; // 5 min
      const nextBoundary = lastCandle.time + INTERVAL;

      if (nowIST >= nextBoundary) {
        // New candle — derive time from lastCandle to stay aligned
        const newTime = Math.floor(nowIST / INTERVAL) * INTERVAL;
        const nc = { time: newTime, open: ltp, high: ltp, low: ltp, close: ltp };
        try {
          candleSeries.update(nc);
          lastCandle = nc;
          chart.timeScale().scrollToRealTime();
        } catch (e) { console.error('[CHART] new candle fail:', e, nc); }
      } else {
        // Update current candle
        const upd = {
          time:  lastCandle.time,
          open:  lastCandle.open,
          high:  Math.max(lastCandle.high, ltp),
          low:   Math.min(lastCandle.low, ltp),
          close: ltp,
        };
        try {
          candleSeries.update(upd);
          lastCandle = upd;
        } catch (e) { console.error('[CHART] update fail:', e, upd); }
      }
    } catch (err) {
      console.error('WS msg error:', err);
    }
  };

  ws.onerror = () => console.error('WS error');

  ws.onclose = () => {
    console.log('WS closed, will reconnect in', WS_RECONNECT_MS, 'ms');
    setStatus(`🟡 Reconnecting ${symbol}...`);
    wsReconnectTimer = setTimeout(() => connectStream(symbol), WS_RECONNECT_MS);
  };
}

// ══════════════════════════════════════════════════════════════════
// DATA LOADING
// ══════════════════════════════════════════════════════════════════
let _loading = false;

async function loadData(symbol) {
  if (_loading) return;
  _loading = true;
  setStatus(`Loading ${symbol}...`);

  try {
    // Make sure chart exists
    if (!isChartReady || !chart || !candleSeries) {
      if (!initChart()) { _loading = false; setStatus('✗ Chart init failed'); return; }
      await new Promise(r => setTimeout(r, 80));
    }

    const res = await fetch(`/api/candles?symbol=${symbol}&interval=5&days=5`);
    if (!res.ok) throw new Error(`Candles API ${res.status}`);
    const body = await res.json();
    let candles = Array.isArray(body) ? body : (body.candles || []);
    if (!candles.length) throw new Error('No candles');

    // Sanitise + UTC→IST
    candles = candles
      .filter(c => c && [c.time, c.open, c.high, c.low, c.close].every(v => Number.isFinite(Number(v))))
      .map(c => ({
        time:  Number(c.time) + IST_OFFSET,
        open:  Number(c.open),
        high:  Number(c.high),
        low:   Number(c.low),
        close: Number(c.close),
      }))
      .sort((a, b) => a.time - b.time);

    if (!candles.length) throw new Error('All candles invalid');

    // Reset chart data
    safeSetData(candleSeries, candles);
    if (chart) chart.timeScale().fitContent();

    lastCandle = candles[candles.length - 1];
    if (lastPriceEl) lastPriceEl.textContent = lastCandle.close.toFixed(2);
    if (lastUpdatedEl) lastUpdatedEl.textContent = new Date().toLocaleTimeString('en-IN', {
      hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata'
    });

    // Fetch levels if 15min elapsed or first load
    const now = Date.now();
    if (!lastLevelGeneratedTime || (now - lastLevelGeneratedTime >= LEVEL_VALIDITY_MS)) {
      setTimeout(() => fetchAndApplyLevels(symbol), 200);
    }

    setStatus(`🟢 LIVE | ${symbol} | ${candles.length} candles`);
  } catch (e) {
    console.error('loadData fail:', e);
    setStatus(`✗ ${e.message}`);
  } finally {
    _loading = false;
  }
}

async function fetchAndApplyLevels(symbol) {
  if (!isChartReady || !candleSeries) return;
  try {
    const res = await fetch(`/api/levels?symbol=${symbol}&interval=5&days=5`);
    if (!res.ok) return;
    const lv = await res.json();
    if (lv && lv.direction) {
      lv.entry       = Number(lv.entry);
      lv.exit_target = Number(lv.exit_target);
      lv.stoploss    = Number(lv.stoploss);
      if ([lv.entry, lv.exit_target, lv.stoploss].every(Number.isFinite)) {
        setPriceLines(lv);
      }
      updateLevelsCard(lv);
      if (lv.position_status === 'HOLD') {
        setStatus(`HOLD – ${lv.hold_reason || 'unchanged'}`);
      } else {
        setStatus(`✓ ${lv.direction} signal – Entry: ${lv.entry.toFixed(2)}`);
      }
    }
    // Refresh history on new level
    loadHistory(symbol);
  } catch (e) {
    console.error('Levels fail:', e);
  }
}

async function generateLevels(symbol) {
  setStatus('Generating levels...');
  // Force clear the server-side level cache for this symbol by waiting for cadence
  await fetchAndApplyLevels(symbol);
}

// ══════════════════════════════════════════════════════════════════
// SYMBOL SWITCHING – full reset
// ══════════════════════════════════════════════════════════════════
async function switchSymbol(symbol) {
  activeSymbol = symbol;

  // Kill old WS immediately
  if (wsReconnectTimer) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
  if (ws) {
    ws.onopen = null; ws.onmessage = null; ws.onerror = null; ws.onclose = null;
    try { ws.close(); } catch {} ws = null;
  }

  // Full chart teardown + rebuild for clean slate
  destroyChart();
  initChart();

  // Reset level state
  lastLevels = null;
  lastLevelGeneratedTime = null;
  activeHistoryId = null;

  // CRITICAL: Load data FIRST, then start WS (prevents race condition)
  await loadData(activeSymbol);
  connectStream(activeSymbol);
  startAutoRefresh();

  // Refresh history for new symbol
  loadHistory(activeSymbol);
}

symbolButtons.forEach(btn => {
  btn.addEventListener('click', () => {
    symbolButtons.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    switchSymbol(btn.dataset.symbol);
  });
});

refreshBtn.addEventListener('click', () => generateLevels(activeSymbol));

// ══════════════════════════════════════════════════════════════════
// AUTO REFRESH
// ══════════════════════════════════════════════════════════════════
function startAutoRefresh() {
  if (autoRefreshInterval) clearInterval(autoRefreshInterval);
  autoRefreshInterval = setInterval(() => loadData(activeSymbol), LEVEL_VALIDITY_MS);
}

// ══════════════════════════════════════════════════════════════════
// HISTORY TAB
// ══════════════════════════════════════════════════════════════════
async function loadHistory(symbol) {
  const list = document.getElementById('historyList');
  const badge = document.getElementById('historyCount');
  if (!list) return;

  try {
    const res = await fetch(`/api/history?symbol=${symbol || activeSymbol}`);
    if (!res.ok) throw new Error(res.status);
    const body = await res.json();
    const signals = body.signals || [];

    badge.textContent = `${signals.length} signal${signals.length !== 1 ? 's' : ''}`;

    if (!signals.length) {
      list.innerHTML = '<div class="history-empty">No signals generated today</div>';
      return;
    }

    list.innerHTML = signals.map(s => {
      const dir    = s.direction || '--';
      const isBuy  = dir === 'BUY';
      const entry  = s.entry_price != null ? Number(s.entry_price).toFixed(2) : '--';
      const target = s.target_price != null ? Number(s.target_price).toFixed(2) : '--';
      const sl     = s.sl_price != null ? Number(s.sl_price).toFixed(2) : '--';
      const conf   = s.confidence != null ? `${Number(s.confidence).toFixed(0)}%` : '--';
      const qual   = s.quality_score != null ? `${Number(s.quality_score).toFixed(0)}%` : '--';
      const time   = s.timestamp ? new Date(s.timestamp + 'Z').toLocaleTimeString('en-IN', {
        hour: '2-digit', minute: '2-digit', hour12: true, timeZone: 'Asia/Kolkata'
      }) : '--';

      let outcomeHtml = '';
      if (s.outcome === 'TARGET') outcomeHtml = '<span class="history-outcome target">TARGET ✓</span>';
      else if (s.outcome === 'SL')  outcomeHtml = '<span class="history-outcome sl">SL ✗</span>';
      else outcomeHtml = '<span class="history-outcome pending">PENDING</span>';

      return `
        <div class="history-item${activeHistoryId === s.id ? ' active' : ''}"
             data-id="${s.id}"
             data-dir="${dir}"
             data-entry="${s.entry_price}"
             data-target="${s.target_price}"
             data-sl="${s.sl_price}">
          <div class="history-item-top">
            <span class="history-dir ${isBuy ? 'buy' : 'sell'}">${dir}</span>
            <span class="history-time">${time}</span>
          </div>
          <div class="history-levels">
            <div class="history-lv"><span class="history-lv-label">Entry</span><span class="history-lv-val">${entry}</span></div>
            <div class="history-lv"><span class="history-lv-label">Target</span><span class="history-lv-val">${target}</span></div>
            <div class="history-lv"><span class="history-lv-label">SL</span><span class="history-lv-val">${sl}</span></div>
          </div>
          <div class="history-meta">
            <span class="history-chip">Conf ${conf}</span>
            <span class="history-chip">Qual ${qual}</span>
            ${outcomeHtml}
          </div>
        </div>`;
    }).join('');

    // Click handler
    list.querySelectorAll('.history-item').forEach(el => {
      el.addEventListener('click', () => {
        const id     = Number(el.dataset.id);
        const dir    = el.dataset.dir;
        const eVal   = Number(el.dataset.entry);
        const tVal   = Number(el.dataset.target);
        const sVal   = Number(el.dataset.sl);

        // Toggle: click again to deselect
        if (activeHistoryId === id) {
          activeHistoryId = null;
          clearPriceLines();
          // Restore current live levels if any
          if (lastLevels) setPriceLines(lastLevels);
          list.querySelectorAll('.history-item').forEach(i => i.classList.remove('active'));
          return;
        }

        activeHistoryId = id;
        list.querySelectorAll('.history-item').forEach(i => i.classList.remove('active'));
        el.classList.add('active');

        // Overlay on chart
        if (candleSeries && isChartReady && [eVal, tVal, sVal].every(Number.isFinite)) {
          clearPriceLines();
          const isBuy = dir === 'BUY';
          priceLines.push(candleSeries.createPriceLine({ price: eVal, color: isBuy ? '#22c55e' : '#ef4444', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Buy' : 'Sell' }));
          priceLines.push(candleSeries.createPriceLine({ price: tVal, color: '#a855f7', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Long TP' : 'Short TP' }));
          priceLines.push(candleSeries.createPriceLine({ price: sVal, color: '#6b7280', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'SL' }));
        }
      });
    });
  } catch (e) {
    console.error('loadHistory fail:', e);
    list.innerHTML = '<div class="history-empty">Failed to load history</div>';
  }
}

// ══════════════════════════════════════════════════════════════════
// SIDEBAR TABS
// ══════════════════════════════════════════════════════════════════
document.querySelectorAll('.sidebar-tab').forEach(tab => {
  tab.addEventListener('click', () => {
    document.querySelectorAll('.sidebar-tab').forEach(t => t.classList.remove('active'));
    document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
    tab.classList.add('active');
    const target = document.getElementById('tab-' + tab.dataset.tab);
    if (target) target.classList.add('active');

    // Lazy-load data for tabs
    if (tab.dataset.tab === 'history') loadHistory(activeSymbol);
    if (tab.dataset.tab === 'stats')   loadStats();
  });
});

// ══════════════════════════════════════════════════════════════════
// STATS
// ══════════════════════════════════════════════════════════════════
async function loadStats() {
  try {
    const res = await fetch('/api/stats?days=7');
    const data = await res.json();
    if (data.error || data.message) {
      document.getElementById('statsNote').textContent = data.message || 'No data';
      return;
    }
    document.getElementById('winRate').textContent     = `${(data.win_rate || 0).toFixed(1)}%`;
    document.getElementById('totalTrades').textContent = data.total_signals || 0;
    document.getElementById('winCount').textContent    = data.wins || 0;
    document.getElementById('lossCount').textContent   = data.losses || 0;
    const pnl = data.total_pnl || 0;
    const pnlEl = document.getElementById('totalPnl');
    pnlEl.textContent  = pnl.toFixed(1);
    pnlEl.style.color  = pnl >= 0 ? 'var(--green)' : 'var(--red)';
    const dur = data.avg_win_duration_min;
    document.getElementById('avgDuration').textContent = dur ? `${dur.toFixed(0)}m` : '--';
    document.getElementById('statsNote').textContent   = data.best_hour !== undefined
      ? `Best hour: ${data.best_hour}:00 | Last 7 days` : 'Last 7 days';
  } catch (e) {
    console.error('Stats fail:', e);
    document.getElementById('statsNote').textContent = 'Failed to load';
  }
}

document.getElementById('refreshStats')?.addEventListener('click', loadStats);

// ══════════════════════════════════════════════════════════════════
// OUTCOME TOAST
// ══════════════════════════════════════════════════════════════════
function showOutcomeToast(outcome, direction, price) {
  document.querySelectorAll('.outcome-toast').forEach(el => el.remove());
  const t = document.createElement('div');
  t.className = `outcome-toast ${outcome.toLowerCase()}`;
  t.textContent = outcome === 'TARGET'
    ? `🎯 TARGET HIT! ${direction} @ ${price.toFixed(2)}`
    : `⛔ SL HIT! ${direction} @ ${price.toFixed(2)}`;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 5000);
  setTimeout(() => { loadStats(); loadHistory(activeSymbol); }, 1000);
}

// ══════════════════════════════════════════════════════════════════
// BOOT
// ══════════════════════════════════════════════════════════════════
function waitForLibrary(cb, n = 0) {
  if (typeof window.LightweightCharts !== 'undefined') cb();
  else if (n < 50) setTimeout(() => waitForLibrary(cb, n + 1), 100);
  else setStatus('✗ Chart library failed to load');
}

waitForLibrary(async () => {
  initChart();
  // CRITICAL: await loadData so lastCandle is set BEFORE WS starts
  await loadData(activeSymbol);
  connectStream(activeSymbol);
  startAutoRefresh();
  loadStats();
  loadHistory(activeSymbol);
});

// Periodic stats refresh
setInterval(loadStats, 5 * 60 * 1000);
