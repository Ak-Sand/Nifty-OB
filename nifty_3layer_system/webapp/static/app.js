/* ================================================================
   NIFTY/SENSEX Levels Dashboard – app.js v22
   Adds: Option chain tab with multi-position tracking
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
let activeSymbol = sessionStorage.getItem('activeSymbol') || 'NIFTY';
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

      // Update option chain spot price in real-time
      if (ocSpotPrice) ocSpotPrice.textContent = `Spot: ${ltp.toFixed(2)}`;
      const inlineSpot = document.getElementById('ocSpotInline');
      if (inlineSpot) inlineSpot.textContent = ltp.toFixed(2);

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

async function restoreCachedLevels(symbol) {
  if (!isChartReady || !candleSeries) return;
  try {
    const res = await fetch(`/api/cached-levels?symbol=${symbol}`);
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
      setStatus(`✓ Restored ${lv.direction} levels`);
    }
  } catch (e) {
    console.error('restoreCachedLevels fail:', e);
  }
}

// ══════════════════════════════════════════════════════════════════
// SYMBOL SWITCHING – full reset
// ══════════════════════════════════════════════════════════════════
async function switchSymbol(symbol) {
  activeSymbol = symbol;
  sessionStorage.setItem('activeSymbol', symbol);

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
  _ocScrollToATM = true;

  // CRITICAL: Load data FIRST, then start WS (prevents race condition)
  await loadData(activeSymbol);
  connectStream(activeSymbol);
  startAutoRefresh();

  // Refresh history for new symbol
  loadHistory(activeSymbol);

  // Sync option chain with new symbol if Options tab is active
  const optTab = document.querySelector('.sidebar-tab[data-tab="options"]');
  if (optTab && optTab.classList.contains('active')) {
    loadExpiries(activeSymbol);
    loadPositions();
  }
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
// AUTO REFRESH (candles only – levels are manual)
// ══════════════════════════════════════════════════════════════════
function startAutoRefresh() {
  if (autoRefreshInterval) clearInterval(autoRefreshInterval);
  // Only refresh candle data periodically, NOT levels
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
function activateTab(tabName, skipStorage) {
  document.querySelectorAll('.sidebar-tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
  const tabBtn = document.querySelector(`.sidebar-tab[data-tab="${tabName}"]`);
  if (tabBtn) tabBtn.classList.add('active');
  const target = document.getElementById('tab-' + tabName);
  if (target) target.classList.add('active');
  if (!skipStorage) sessionStorage.setItem('activeTab', tabName);

  if (tabName === 'history') loadHistory(activeSymbol);
  if (tabName === 'stats')   loadStats();
  if (tabName === 'options') {
    loadExpiries(activeSymbol);
    loadPositions();
    connectOptionStream();
  } else {
    disconnectOptionStream();
  }
}

document.querySelectorAll('.sidebar-tab').forEach(tab => {
  tab.addEventListener('click', () => activateTab(tab.dataset.tab));
});

// ══════════════════════════════════════════════════════════════════
// STATS
// ══════════════════════════════════════════════════════════════════
async function loadStats() {
  try {
    const res = await fetch('/api/stats');
    const data = await res.json();
    if (data.error) {
      document.getElementById('statsNote').textContent = data.error;
      return;
    }
    const t = data.today || {};
    const o = data.overall || {};

    // Today
    document.getElementById('todayTrades').textContent = t.closed_trades || 0;
    document.getElementById('todayWins').textContent = t.wins || 0;
    document.getElementById('todayLosses').textContent = t.losses || 0;
    document.getElementById('todayWinRate').textContent = `${t.win_rate || 0}%`;
    const tPnl = t.realized_pnl || 0;
    const todayPnlEl = document.getElementById('todayPnl');
    todayPnlEl.textContent = `${tPnl >= 0 ? '+' : ''}₹${tPnl.toFixed(2)}`;
    todayPnlEl.style.color = tPnl >= 0 ? 'var(--green)' : 'var(--red)';
    const tOpen = t.unrealized_pnl || 0;
    const todayOpenEl = document.getElementById('todayOpen');
    todayOpenEl.textContent = `${tOpen >= 0 ? '+' : ''}₹${tOpen.toFixed(2)}`;
    todayOpenEl.style.color = tOpen >= 0 ? 'var(--green)' : 'var(--red)';

    // Overall
    document.getElementById('overallTrades').textContent = o.closed_trades || 0;
    document.getElementById('overallWins').textContent = o.wins || 0;
    document.getElementById('overallLosses').textContent = o.losses || 0;
    document.getElementById('overallWinRate').textContent = `${o.win_rate || 0}%`;
    const oPnl = o.realized_pnl || 0;
    const overallPnlEl = document.getElementById('overallPnl');
    overallPnlEl.textContent = `${oPnl >= 0 ? '+' : ''}₹${oPnl.toFixed(2)}`;
    overallPnlEl.style.color = oPnl >= 0 ? 'var(--green)' : 'var(--red)';
    const bestEl = document.getElementById('overallBest');
    bestEl.textContent = `₹${(o.best_trade || 0).toFixed(2)}`;
    bestEl.style.color = (o.best_trade || 0) >= 0 ? 'var(--green)' : 'var(--muted)';

    // Recent trades list
    const recent = data.recent_trades || [];
    const listEl = document.getElementById('recentTradesList');
    if (!recent.length) {
      listEl.innerHTML = '<div class="positions-empty">No trades yet</div>';
    } else {
      listEl.innerHTML = recent.map(r => {
        const pnl = r.pnl || 0;
        const pnlClass = pnl >= 0 ? 'profit' : 'loss';
        const pnlSign = pnl >= 0 ? '+' : '';
        const lot = r.lot_size || 1;
        const time = r.exit_time || r.entry_time || '';
        const timeShort = time ? time.split(' ')[1] || time : '';
        return `<div class="recent-trade-row">
          <span class="pos-type ${r.option_type.toLowerCase()}">${r.option_type} ${r.strike}</span>
          <span>${r.entry_ltp?.toFixed(2) || '--'}</span>
          <span>${r.exit_ltp?.toFixed(2) || '--'}</span>
          <span>x${lot}</span>
          <span class="pos-pnl ${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</span>
          <span class="recent-time">${timeShort}</span>
        </div>`;
      }).join('');
    }

    document.getElementById('statsNote').textContent = `${t.open_trades || 0} open | Updated ${new Date().toLocaleTimeString('en-IN', {hour:'2-digit',minute:'2-digit',hour12:true,timeZone:'Asia/Kolkata'})}`;
  } catch (e) {
    console.error('Stats fail:', e);
    document.getElementById('statsNote').textContent = 'Failed to load';
  }
}

document.getElementById('refreshStats')?.addEventListener('click', loadStats);

// ══════════════════════════════════════════════════════════════════
// OUTCOME TOAST
// ══════════════════════════════════════════════════════════════════
function showOutcomeToast(outcome, detail, price) {
  document.querySelectorAll('.outcome-toast').forEach(el => el.remove());
  const t = document.createElement('div');
  const isGood = ['TARGET', 'PROFIT', 'ENTRY'].includes(outcome.toUpperCase());
  t.className = `outcome-toast ${isGood ? 'target' : 'sl'}`;
  const icon = isGood ? '🎯' : '⛔';
  t.textContent = `${icon} ${outcome} | ${detail} @ ${typeof price === 'number' ? price.toFixed(2) : price}`;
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
  // Restore saved symbol button highlight
  symbolButtons.forEach(b => {
    b.classList.toggle('active', b.dataset.symbol === activeSymbol);
  });

  initChart();
  // CRITICAL: await loadData so lastCandle is set BEFORE WS starts
  await loadData(activeSymbol);
  connectStream(activeSymbol);
  startAutoRefresh();

  // Restore levels from server cache (if previously generated)
  await restoreCachedLevels(activeSymbol);

  loadStats();
  loadHistory(activeSymbol);

  // Restore last active tab
  const savedTab = sessionStorage.getItem('activeTab');
  if (savedTab && savedTab !== 'levels') {
    activateTab(savedTab);
  }
});

// Periodic stats refresh
setInterval(loadStats, 5 * 60 * 1000);

// ══════════════════════════════════════════════════════════════════
// OPTION CHAIN TAB
// ══════════════════════════════════════════════════════════════════
let ocData = null;           // raw option chain response
let ocExpiries = [];         // available expiries
let activePositions = {};    // posId -> { type, strike, entry_ltp, current_ltp, pnl }
let ocRefreshTimer = null;
let ocWs = null;             // option-stream WebSocket
let _posRenderPending = false;
let _ocScrollToATM = true;   // auto-scroll to ATM on first render

const ocExpirySelect  = document.getElementById('ocExpirySelect');
const ocTableBody     = document.getElementById('ocTableBody');
const ocSpotPrice     = document.getElementById('ocSpotPrice');
const positionsList   = document.getElementById('positionsList');
const posCountBadge   = document.getElementById('posCount');
const totalPnlRow     = document.getElementById('totalPnlRow');
const totalPosPnlEl   = document.getElementById('totalPosPnl');

async function loadExpiries(symbol) {
  try {
    const res = await fetch(`/api/option-expiries?symbol=${symbol || activeSymbol}`);
    if (!res.ok) return;
    const data = await res.json();
    ocExpiries = data.expiries || [];
    if (!ocExpiries.length) {
      ocExpirySelect.innerHTML = '<option>No expiries</option>';
      return;
    }

    // Pick current weekly expiry: nearest expiry >= today
    const todayStr = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' }); // YYYY-MM-DD
    const currentWeeklyIdx = ocExpiries.findIndex(e => e >= todayStr);
    const selectedIdx = currentWeeklyIdx >= 0 ? currentWeeklyIdx : 0;

    ocExpirySelect.innerHTML = ocExpiries.map((e, i) =>
      `<option value="${e}"${i === selectedIdx ? ' selected' : ''}>${e}${i === selectedIdx ? ' (weekly)' : ''}</option>`
    ).join('');
    // Auto-load chain for current weekly expiry
    _ocScrollToATM = true;
    loadOptionChain(activeSymbol, ocExpiries[selectedIdx]);
  } catch (e) {
    console.error('loadExpiries fail:', e);
  }
}

ocExpirySelect?.addEventListener('change', () => {
  _ocScrollToATM = true;
  loadOptionChain(activeSymbol, ocExpirySelect.value);
});

document.getElementById('ocRefreshBtn')?.addEventListener('click', () => {
  _ocScrollToATM = true;
  loadOptionChain(activeSymbol, ocExpirySelect.value);
  loadPositions();
});

async function loadOptionChain(symbol, expiry) {
  if (!expiry || !/^\d{4}-\d{2}-\d{2}$/.test(expiry)) return;  // Guard: must be YYYY-MM-DD
  try {
    const res = await fetch(`/api/option-chain?symbol=${symbol || activeSymbol}&expiry=${expiry}`);
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    ocData = data;
    renderOptionChain(data);
  } catch (e) {
    console.error('loadOptionChain fail:', e);
    ocTableBody.innerHTML = '<tr><td colspan="7" class="oc-empty">Failed to load option chain</td></tr>';
  }
}

function renderOptionChain(data) {
  const strikes = data.strikes || [];
  const spot = data.spot_price || 0;
  const maxCeOi = data.max_ce_oi || 1;
  const maxPeOi = data.max_pe_oi || 1;
  ocSpotPrice.textContent = `Spot: ${spot.toFixed(2)}`;

  const wrap = document.querySelector('.oc-table-wrap');
  const prevScroll = wrap ? wrap.scrollTop : 0;

  if (!strikes.length) {
    ocTableBody.innerHTML = '<tr><td colspan="7" class="oc-empty">No strikes found</td></tr>';
    return;
  }

  const atmStrike = data.atm_strike || 0;
  let spotRowInserted = false;
  let html = '';

  strikes.forEach((s, idx) => {
    const isATM = s.strike === atmStrike;
    const ceLtp = s.ce_ltp != null ? s.ce_ltp.toFixed(2) : '--';
    const peLtp = s.pe_ltp != null ? s.pe_ltp.toFixed(2) : '--';
    const isITMce = s.strike < spot;
    const isITMpe = s.strike > spot;

    // Insert spot price row
    if (!spotRowInserted && s.strike > spot) {
      html += `<tr class="oc-spot-row"><td colspan="7" style="text-align:center;"><span class="oc-spot-indicator" id="ocSpotInline">${spot.toFixed(2)}</span></td></tr>`;
      spotRowInserted = true;
    }

    // Active position check
    const cePos = Object.values(activePositions).find(p => p.strike === s.strike && p.option_type === 'CE' && p.status === 'OPEN');
    const pePos = Object.values(activePositions).find(p => p.strike === s.strike && p.option_type === 'PE' && p.status === 'OPEN');

    const ceBtnHtml = cePos
      ? `<button class="oc-btn exit-btn" onclick="exitPosition(${cePos.id})">EXIT</button>`
      : (s.ce_ltp != null ? `<button class="oc-btn buy-ce" onclick="enterPosition('CE', ${s.strike}, ${s.ce_ltp}, ${s.ce_security_id || 0}, ${s.ce_lot_size || 1})">BUY</button>` : '');
    const peBtnHtml = pePos
      ? `<button class="oc-btn exit-btn" onclick="exitPosition(${pePos.id})">EXIT</button>`
      : (s.pe_ltp != null ? `<button class="oc-btn buy-pe" onclick="enterPosition('PE', ${s.strike}, ${s.pe_ltp}, ${s.pe_security_id || 0}, ${s.pe_lot_size || 1})">BUY</button>` : '');

    const rowClass = isATM ? 'oc-atm' : '';
    const ceTdClass = isITMce ? 'oc-itm-ce' : '';
    const peTdClass = isITMpe ? 'oc-itm-pe' : '';

    // OI bars proportional to max OI
    const ceOiPct = maxCeOi > 0 ? Math.min(100, Math.round((s.ce_oi || 0) / maxCeOi * 100)) : 0;
    const peOiPct = maxPeOi > 0 ? Math.min(100, Math.round((s.pe_oi || 0) / maxPeOi * 100)) : 0;

    // Strength colors
    const ceStrPct = s.ce_strength || 0;
    const peStrPct = s.pe_strength || 0;
    const ceStrCol = strengthColor(ceStrPct);
    const peStrCol = strengthColor(peStrPct);

    // Detailed tooltip (hover for delta, IV, vol, OI change)
    const ceTitle = `Str: ${ceStrPct} | IV: ${s.ce_iv || 0}% | \u0394: ${s.ce_delta || 0} | Vol: ${formatOI(s.ce_volume)} | OI\u0394: ${(s.ce_oi_change||0) > 0 ? '+' : ''}${formatOI(s.ce_oi_change)}`;
    const peTitle = `Str: ${peStrPct} | IV: ${s.pe_iv || 0}% | \u0394: ${s.pe_delta || 0} | Vol: ${formatOI(s.pe_volume)} | OI\u0394: ${(s.pe_oi_change||0) > 0 ? '+' : ''}${formatOI(s.pe_oi_change)}`;

    html += `<tr class="${rowClass}" data-strike="${s.strike}">`;
    // CE OI
    html += `<td class="oc-oi-cell ${ceTdClass}" title="CE OI: ${(s.ce_oi||0).toLocaleString()}">`;
    html += `<div class="oc-oi-bar ce" style="width:${ceOiPct}%"></div><span class="oc-oi-text">${formatOI(s.ce_oi)}</span></td>`;
    // CE LTP + strength
    html += `<td class="oc-data-cell ${ceTdClass}" data-secid="${s.ce_security_id || ''}" title="${ceTitle}">`;
    html += `<div class="oc-str-fill ce" style="width:${ceStrPct}%;background:${ceStrCol}"></div><span class="oc-ltp">${ceLtp}</span></td>`;
    // CE Action
    html += `<td class="oc-action-cell ${ceTdClass}">${ceBtnHtml}</td>`;
    // Strike
    html += `<td class="oc-strike-cell">${s.strike.toLocaleString()}</td>`;
    // PE Action
    html += `<td class="oc-action-cell ${peTdClass}">${peBtnHtml}</td>`;
    // PE LTP + strength
    html += `<td class="oc-data-cell ${peTdClass}" data-secid="${s.pe_security_id || ''}" title="${peTitle}">`;
    html += `<div class="oc-str-fill pe" style="width:${peStrPct}%;background:${peStrCol}"></div><span class="oc-ltp">${peLtp}</span></td>`;
    // PE OI
    html += `<td class="oc-oi-cell ${peTdClass}" title="PE OI: ${(s.pe_oi||0).toLocaleString()}">`;
    html += `<div class="oc-oi-bar pe" style="width:${peOiPct}%"></div><span class="oc-oi-text">${formatOI(s.pe_oi)}</span></td>`;
    html += `</tr>`;
  });

  ocTableBody.innerHTML = html;

  // Auto-scroll to ATM on first load / manual refresh
  if (_ocScrollToATM) {
    _ocScrollToATM = false;
    requestAnimationFrame(() => {
      const atmRow = ocTableBody.querySelector('tr.oc-atm') || ocTableBody.querySelector('tr.oc-spot-row');
      if (atmRow && wrap) {
        wrap.scrollTop = atmRow.offsetTop - wrap.clientHeight / 2 + atmRow.clientHeight / 2;
      }
    });
  } else if (wrap) {
    wrap.scrollTop = prevScroll;
  }
}

function formatOI(val) {
  if (val === null || val === undefined) return '0';
  const absVal = Math.abs(val);
  const sign = val < 0 ? '-' : '';
  if (absVal >= 10000000) return sign + (absVal / 10000000).toFixed(1) + 'Cr';
  if (absVal >= 100000) return sign + (absVal / 100000).toFixed(1) + 'L';
  if (absVal >= 1000) return sign + (absVal / 1000).toFixed(1) + 'K';
  return sign + absVal.toString();
}

function strengthColor(score) {
  if (score >= 67) return 'rgba(34,197,94,0.2)';
  if (score >= 34) return 'rgba(245,158,11,0.2)';
  return 'rgba(239,68,68,0.15)';
}

// ── Enter / Exit Position ──
async function enterPosition(optionType, strike, ltp, securityId, lotSize) {
  try {
    const res = await fetch('/api/enter-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        symbol: activeSymbol,
        option_type: optionType,
        strike: strike,
        entry_ltp: ltp,
        security_id: securityId,
        lot_size: lotSize || 1
      })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    const cost = (ltp * (lotSize || 1)).toFixed(2);
    showOutcomeToast('ENTRY', `${optionType} ${strike} x${lotSize || 1} | ₹${cost}`, ltp);
    loadPositions();
    // Re-render option chain to show EXIT button
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('enterPosition fail:', e);
  }
}

async function exitPosition(posId) {
  try {
    // Send client-side live LTP for accurate exit price
    const liveLtp = activePositions[posId]?.current_ltp || null;
    const res = await fetch('/api/exit-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position_id: posId, exit_ltp: liveLtp })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    const pnl = data.pnl || 0;
    const pnlSign = pnl >= 0 ? '+' : '';
    showOutcomeToast(
      pnl >= 0 ? 'PROFIT' : 'LOSS',
      `P&L: ${pnlSign}${pnl.toFixed(2)}`,
      data.exit_price || 0
    );
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('exitPosition fail:', e);
  }
}

// ── Positions Panel ──
async function loadPositions() {
  try {
    const res = await fetch(`/api/active-positions?symbol=${activeSymbol}`);
    if (!res.ok) return;
    const data = await res.json();
    const positions = data.positions || [];

    // Update activePositions map
    activePositions = {};
    positions.forEach(p => { activePositions[p.id] = p; });

    posCountBadge.textContent = positions.length;

    if (!positions.length) {
      positionsList.innerHTML = '<div class="positions-empty">No active positions</div>';
      totalPnlRow.style.display = 'none';
      return;
    }

    let totalPnl = 0;
    positionsList.innerHTML = positions.map(p => {
      const lot = p.lot_size || 1;
      const pnl = p.pnl || 0;
      totalPnl += pnl;
      const pnlClass = pnl >= 0 ? 'profit' : 'loss';
      const pnlSign = pnl >= 0 ? '+' : '';
      const curLtp = p.current_ltp || p.entry_ltp;
      return `<div class="pos-row">
        <span class="pos-type ${p.option_type.toLowerCase()}">${p.option_type} ${p.strike}</span>
        <span>${p.entry_ltp.toFixed(2)}</span>
        <span>${curLtp.toFixed(2)}</span>
        <span title="Qty: ${lot}">x${lot}</span>
        <span class="pos-pnl ${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</span>
        <button class="pos-exit-btn" onclick="exitPosition(${p.id})">EXIT</button>
      </div>`;
    }).join('');

    totalPnlRow.style.display = 'flex';
    totalPosPnlEl.textContent = `${totalPnl >= 0 ? '+' : ''}₹${totalPnl.toFixed(2)}`;
    totalPosPnlEl.className = `positions-total-val ${totalPnl >= 0 ? 'profit' : 'loss'}`;
  } catch (e) {
    console.error('loadPositions fail:', e);
  }
}

// ── Real-time Option Price Stream ──
function connectOptionStream() {
  if (ocWs) {
    ocWs.onclose = null;
    try { ocWs.close(); } catch {}
    ocWs = null;
  }
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/option-stream`;
  ocWs = new WebSocket(url);

  ocWs.onopen = () => console.log('Option stream connected');

  ocWs.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);
      if (msg.type === 'option_tick') {
        updateOptionLtp(msg.security_id, msg.ltp, msg.strike, msg.option_type);
      }
    } catch (e) {
      console.error('Option WS msg error:', e);
    }
  };

  ocWs.onerror = () => console.error('Option stream error');
  ocWs.onclose = () => {
    console.log('Option stream closed, reconnecting in 3s…');
    setTimeout(connectOptionStream, 3000);
  };
}

function disconnectOptionStream() {
  if (ocWs) {
    ocWs.onclose = null;
    try { ocWs.close(); } catch {}
    ocWs = null;
  }
}

function updateOptionLtp(securityId, ltp, strike, optionType) {
  const cell = document.querySelector(`td[data-secid="${securityId}"]`);
  if (cell) {
    const ltpSpan = cell.querySelector('.oc-ltp');
    const oldLtp = parseFloat(ltpSpan?.textContent) || 0;
    if (ltpSpan) ltpSpan.textContent = ltp.toFixed(2);
    cell.classList.remove('oc-tick-up', 'oc-tick-down');
    void cell.offsetWidth;
    if (ltp > oldLtp) cell.classList.add('oc-tick-up');
    else if (ltp < oldLtp) cell.classList.add('oc-tick-down');
  }

  // Update cached ocData so full re-renders use fresh values
  if (ocData && ocData.strikes) {
    const sd = ocData.strikes.find(st => st.strike === strike);
    if (sd) {
      if (optionType === 'CE') sd.ce_ltp = ltp;
      else sd.pe_ltp = ltp;
    }
  }

  // Update active positions P&L in-memory
  let changed = false;
  for (const pos of Object.values(activePositions)) {
    if (pos.status === 'OPEN' && pos.strike === strike && pos.option_type === optionType) {
      pos.current_ltp = ltp;
      pos.pnl = (ltp - pos.entry_ltp) * (pos.lot_size || 1);
      changed = true;
    }
  }
  if (changed) _schedulePositionRefresh();
}

function _schedulePositionRefresh() {
  if (_posRenderPending) return;
  _posRenderPending = true;
  setTimeout(() => {
    _posRenderPending = false;
    _renderPositionsFromCache();
  }, 500);
}

function _renderPositionsFromCache() {
  const positions = Object.values(activePositions).filter(p => p.status === 'OPEN');
  posCountBadge.textContent = positions.length;

  if (!positions.length) {
    positionsList.innerHTML = '<div class="positions-empty">No active positions</div>';
    totalPnlRow.style.display = 'none';
    return;
  }

  let totalPnl = 0;
  positionsList.innerHTML = positions.map(p => {
    const lot = p.lot_size || 1;
    const pnl = p.pnl || 0;
    totalPnl += pnl;
    const pnlClass = pnl >= 0 ? 'profit' : 'loss';
    const pnlSign = pnl >= 0 ? '+' : '';
    const curLtp = p.current_ltp || p.entry_ltp;
    return `<div class="pos-row">
      <span class="pos-type ${p.option_type.toLowerCase()}">${p.option_type} ${p.strike}</span>
      <span>${p.entry_ltp.toFixed(2)}</span>
      <span>${curLtp.toFixed(2)}</span>
      <span title="Qty: ${lot}">x${lot}</span>
      <span class="pos-pnl ${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</span>
      <button class="pos-exit-btn" onclick="exitPosition(${p.id})">EXIT</button>
    </div>`;
  }).join('');

  totalPnlRow.style.display = 'flex';
  totalPosPnlEl.textContent = `${totalPnl >= 0 ? '+' : ''}₹${totalPnl.toFixed(2)}`;
  totalPosPnlEl.className = `positions-total-val ${totalPnl >= 0 ? 'profit' : 'loss'}`;
}

// Auto-refresh option chain & positions every 30s (fallback, WS handles real-time)
setInterval(() => {
  const optTab = document.querySelector('.sidebar-tab[data-tab="options"]');
  if (optTab && optTab.classList.contains('active')) {
    loadPositions();
    const exp = ocExpirySelect?.value;
    if (exp && /^\d{4}-\d{2}-\d{2}$/.test(exp)) {
      loadOptionChain(activeSymbol, exp);
    }
  }
}, 30000);
