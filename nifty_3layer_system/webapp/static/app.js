/* ================================================================
   NIFTY/SENSEX Levels Dashboard – app.js v25
   Full option chain + levels bar + stats section + qty handling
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
const lastUpdatedEl  = document.getElementById('lastUpdated');
const directionEl    = document.getElementById('direction');
const entryEl        = document.getElementById('entry');
const targetEl       = document.getElementById('target');
const stoplossEl     = document.getElementById('stoploss');
const rrEl           = document.getElementById('rr');
const zoneEl         = document.getElementById('zone');
const noteEl         = document.getElementById('note');
const refreshBtn     = document.getElementById('refreshBtn');
const symbolButtons  = document.querySelectorAll('.trade-sym-btn');
const tfButtons      = document.querySelectorAll('.tf-btn');
const statusText     = document.getElementById('statusText');
const signalStrFill  = document.getElementById('signalStrFill');
const signalStrVal   = document.getElementById('signalStrVal');
const qtyInput       = document.getElementById('qtyInput');
const mmmQtyInput    = document.getElementById('mmmQtyInput');
const headerNotifyWrap = document.getElementById('headerNotifyWrap');
const headerNotifyBtn = document.getElementById('headerNotifyBtn');
const headerNotifyBadge = document.getElementById('headerNotifyBadge');
const headerNotifyPanel = document.getElementById('headerNotifyPanel');
const headerNotifyList = document.getElementById('headerNotifyList');
// Tier 1 intelligence DOM refs (3 clear fields)
const intelTrendEl   = document.getElementById('intelTrend');
const intelVolEl     = document.getElementById('intelVol');
const intelZoneEl    = document.getElementById('intelZone');

// ── State ──
let activeSymbol = sessionStorage.getItem('activeSymbol') || 'NIFTY';
let activeInterval = parseInt(sessionStorage.getItem('activeInterval')) || 5; // 1, 5, or 15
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
let _symbolRequestSeq = 0;
let _candleLoadSeq = 0;
let _candleLoadController = null;
let _wsSessionSeq = 0;

// ── Live Trading State ──
let tradingMode = 'paper';       // 'paper' or 'live'
let liveAvailable = false;       // server confirmed live client ready
let _lastOrderTime = 0;          // double-click guard (3s cooldown)
let _liveOrderBook = [];         // order history [{order_id, order_status, transaction_type, option_type, strike, avg_traded_price, traded_qty, time, message}]
let _headerNotifications = [];
let _headerNotificationUnread = 0;
let _headerNotificationOpen = false;
const _MAX_HEADER_NOTIFICATIONS = 20;

// ── Indicator overlay state ──
let emaSeries = {};              // { ema_20: LineSeries, ema_50: LineSeries, ema_200: LineSeries }
let cprLines = [];               // price lines for CPR (pivot, TC, BC)
let srLines = [];                // price lines for S/R (S1-S3, R1-R3)
let prevDayLines = [];           // price lines for prev day high/low
let vwapSeries = {};             // { vwap: LineSeries, upper1: LineSeries, lower1: LineSeries, upper2: LineSeries, lower2: LineSeries }
let sessionLines = [];           // price lines for session levels (s1/s2 high/low/mid)
let cachedMarketInfo = null;     // cached /api/market-info response

// ── Position Box overlay state ──
let positionBoxData = null;      // { entry, target, sl, isBuy, startTime, holdMin, isActive, ... }
let posBoxCanvas = null;         // <canvas> overlay for position rectangles
let _posBoxTimerHandle = null;   // deactivation timer
let _posBoxRafId = 0;            // RAF debounce guard

// ── Option Chain state ──
let ocData = null;
let ocExpiries = [];
let activePositions = {};
let ocRefreshTimer = null;
let ocWs = null;
let _posRenderPending = false;
let _ocScrollToATM = true;

const IST_OFFSET = 19800;           // 5h30m in seconds
const MMM_HISTORY_TRADING_SESSIONS = 5;
const MMM_HISTORY_FETCH_DAYS = 10;
const LEVEL_VALIDITY_MS = 60 * 1000;  // 1-min auto-refresh for scalping
const APP_TIMEZONE = 'Asia/Kolkata';

function _parseServerTimestampToDate(ts) {
  if (!ts) return null;
  if (ts instanceof Date) return ts;
  if (typeof ts === 'number') return new Date(ts);
  const s = String(ts).trim();
  // If server sends naive datetime "YYYY-MM-DD HH:MM:SS", treat it as IST explicitly.
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(s)) {
    return new Date(s.replace(' ', 'T') + '+05:30');
  }
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/.test(s)) {
    return new Date(s + '+05:30');
  }
  return new Date(s);
}

function _formatIstTime(ts, { hour12 = true, withSeconds = false } = {}) {
  const d = _parseServerTimestampToDate(ts);
  if (!d || Number.isNaN(d.getTime())) return '--';
  return d.toLocaleTimeString('en-IN', {
    hour: '2-digit',
    minute: '2-digit',
    second: withSeconds ? '2-digit' : undefined,
    hour12,
    timeZone: APP_TIMEZONE,
  });
}

function _syncSymbolButtons(symbol) {
  symbolButtons.forEach(btn => {
    const isActive = btn.dataset.symbol === symbol;
    btn.classList.toggle('active', isActive);
    btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
  });
}

function _isCurrentSymbolRequest(symbol, interval, requestSeq) {
  return symbol === activeSymbol && interval === activeInterval && requestSeq === _symbolRequestSeq;
}

function _cancelPendingCandleLoad() {
  if (!_candleLoadController) return;
  try { _candleLoadController.abort(); } catch {}
  _candleLoadController = null;
}

function _todayIstDate() {
  return new Date().toLocaleDateString('en-CA', { timeZone: APP_TIMEZONE });
}

function _sanitizeLotQuantity(value) {
  const parsed = parseInt(value, 10);
  if (!Number.isFinite(parsed) || parsed < 1) return 1;
  return Math.min(parsed, 100);
}

function _mmmGetLotQuantity() {
  return _sanitizeLotQuantity(mmmQtyInput?.value || qtyInput?.value || 1);
}

function _mmmSetLotQuantity(value) {
  const qty = _sanitizeLotQuantity(value);
  if (mmmQtyInput) mmmQtyInput.value = qty;
  try { localStorage.setItem('mmmLotQty', String(qty)); } catch {}
  return qty;
}

function mmmAdjustLots(delta) {
  return _mmmSetLotQuantity(_mmmGetLotQuantity() + delta);
}

function _sessionKeyFromEpoch(epochSeconds) {
  const d = new Date((epochSeconds + IST_OFFSET) * 1000);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  const day = String(d.getUTCDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function _mmmTrimToRecentTradingSessions(rawCandles, sessionCount = MMM_HISTORY_TRADING_SESSIONS) {
  if (!Array.isArray(rawCandles) || !rawCandles.length) return [];
  const ordered = rawCandles
    .filter(c => Number.isFinite(Number(c?.time)))
    .slice()
    .sort((a, b) => Number(a.time) - Number(b.time));

  const sessionKeys = [];
  ordered.forEach(c => {
    const key = _sessionKeyFromEpoch(Number(c.time));
    if (sessionKeys[sessionKeys.length - 1] !== key) sessionKeys.push(key);
  });

  const keep = new Set(sessionKeys.slice(-sessionCount));
  return ordered
    .filter(c => keep.has(_sessionKeyFromEpoch(Number(c.time))))
    .map(c => ({
      time: c.time + IST_OFFSET,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
    }));
}

// ── Sound alerts (Web Audio API — no external files needed) ──
const _audioCtx = new (window.AudioContext || window.webkitAudioContext)();
function _playBeep(freq = 800, duration = 0.15, type = 'sine') {
  try {
    const osc = _audioCtx.createOscillator();
    const gain = _audioCtx.createGain();
    osc.connect(gain);
    gain.connect(_audioCtx.destination);
    osc.type = type;
    osc.frequency.value = freq;
    gain.gain.setValueAtTime(0.3, _audioCtx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.01, _audioCtx.currentTime + duration);
    osc.start(_audioCtx.currentTime);
    osc.stop(_audioCtx.currentTime + duration);
  } catch {}
}
function alertSoundEntry() { _playBeep(880, 0.1); setTimeout(() => _playBeep(1100, 0.1), 120); }
function alertSoundSL() { _playBeep(300, 0.3, 'square'); setTimeout(() => _playBeep(200, 0.4, 'square'), 350); }
function alertSoundTarget() { _playBeep(1000, 0.1); setTimeout(() => _playBeep(1200, 0.1), 120); setTimeout(() => _playBeep(1500, 0.15), 250); }
function alertSoundKillSwitch() { for (let i = 0; i < 5; i++) setTimeout(() => _playBeep(400, 0.15, 'sawtooth'), i * 200); }

// ── Kill switch state ──
let _killSwitchActive = false;
const WS_RECONNECT_MS = 3000;       // reconnect after 3s
const AUTH_BACKOFF_MS = 15000;      // pause background retries after auth expiry
let _authPauseUntilMs = 0;
let _authPauseTimer = null;
let _authPauseReason = '';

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

function _scrollToToday(candles) {
  if (!chart || !candles || !candles.length) { if (chart) chart.timeScale().fitContent(); return; }

  const nowIst = Math.floor(Date.now() / 1000) + IST_OFFSET;
  const todayMidnightIst = Math.floor(nowIst / 86400) * 86400;
  const todayOpenIst  = todayMidnightIst + 9 * 3600 + 15 * 60;

  const firstTodayIdx = candles.findIndex(c => c.time >= todayOpenIst);

  if (firstTodayIdx >= 0) {
    // Show ~1 previous day of candles (~75 bars per day) for proper zoom
    const fromBar = Math.max(0, firstTodayIdx - 75);
    setTimeout(() => {
      try {
        chart.timeScale().setVisibleLogicalRange({
          from: fromBar,
          to: candles.length + 15,
        });
      } catch(e) { chart.timeScale().fitContent(); }
    }, 150);
  } else {
    chart.timeScale().fitContent();
  }
}

// ══════════════════════════════════════════════════════════════════
// CHART
// ══════════════════════════════════════════════════════════════════
function destroyChart() {
  if (resizeObserver) { resizeObserver.disconnect(); resizeObserver = null; }
  // Clear indicator overlays (they belong to the chart instance)
  emaSeries = {};
  cprLines = [];
  srLines = [];
  prevDayLines = [];
  // Clear position box overlay
  _removePosCanvas();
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
      timeScale: {
        timeVisible: true, secondsVisible: false, borderColor: '#1f2937',
        rightOffset: 12,
        tickMarkFormatter: (time, tickMarkType) => {
          const d = new Date(time * 1000);
          const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
          if (tickMarkType <= 1) return `${months[d.getUTCMonth()]} '${String(d.getUTCFullYear()).slice(2)}`;
          if (tickMarkType === 2) return `${d.getUTCDate()} ${months[d.getUTCMonth()]}`;
          const h = d.getUTCHours().toString().padStart(2, '0');
          const m = d.getUTCMinutes().toString().padStart(2, '0');
          return `${h}:${m}`;
        },
      },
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
      // Redraw position box immediately after chart resizes
      _schedulePositionBoxRedraw();
    });
    resizeObserver.observe(chartContainer);
    isChartReady = true;
    // Subscribe to time scale changes for position box redraw
    chart.timeScale().subscribeVisibleLogicalRangeChange(() => {
      if (positionBoxData) _schedulePositionBoxRedraw();
    });
    setStatus('Ready');
    return true;
  } catch (e) {
    console.error('Chart init failed:', e);
    setStatus('✗ Chart init failed');
    return false;
  }
}

function setStatus(msg) { if (statusText) statusText.textContent = msg; }

function _isTokenExpiredMessage(message) {
  return String(message || '').toLowerCase().includes('token expired');
}

function _isAuthPauseActive() {
  return _authPauseUntilMs > Date.now();
}

function _stopMainStreamForAuthPause() {
  if (wsReconnectTimer) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
  if (!ws) return;
  ws.onopen = null;
  ws.onmessage = null;
  ws.onerror = null;
  ws.onclose = null;
  try { ws.close(); } catch {}
  ws = null;
}

function _stopMmmStreamForAuthPause() {
  if (typeof _mmmWsReconnectTimer !== 'undefined' && _mmmWsReconnectTimer) {
    clearTimeout(_mmmWsReconnectTimer);
    _mmmWsReconnectTimer = null;
  }
  if (typeof _mmmWs === 'undefined' || !_mmmWs) return;
  _mmmWs.onopen = null;
  _mmmWs.onmessage = null;
  _mmmWs.onerror = null;
  _mmmWs.onclose = null;
  try { _mmmWs.close(); } catch {}
  _mmmWs = null;
}

function _resumeAfterAuthPause() {
  if (_isAuthPauseActive()) return;
  loadData(activeSymbol, _symbolRequestSeq);
  connectStream(activeSymbol);
  loadPositions();
  loadStats();
  loadEquityCurve();
  loadLiveTradeJournal();
  connectOptionStream();
  if (typeof _activeTradeTab !== 'undefined' && _activeTradeTab === 'mmm') {
    Promise.resolve(mmmRefresh()).finally(() => {
      if (_isAuthPauseActive()) return;
      if (typeof _activeTradeTab !== 'undefined' && _activeTradeTab === 'mmm') {
        _mmmConnectStream();
      }
    });
  }
}

function _enterAuthPause(reason) {
  _authPauseReason = String(reason || 'Token expired - please update DHAN_ACCESS_TOKEN in .env');
  _authPauseUntilMs = Date.now() + AUTH_BACKOFF_MS;
  _stopMainStreamForAuthPause();
  disconnectOptionStream();
  _stopMmmStreamForAuthPause();
  setStatus('⚠️ Dhan auth refresh detected - pausing live updates for 15s');
  if (_authPauseTimer) clearTimeout(_authPauseTimer);
  _authPauseTimer = setTimeout(() => {
    _authPauseTimer = null;
    _authPauseUntilMs = 0;
    _authPauseReason = '';
    setStatus('🟡 Reconnecting live feeds...');
    _resumeAfterAuthPause();
  }, AUTH_BACKOFF_MS);
}

const _nativeFetch = window.fetch.bind(window);
window.fetch = async function (...args) {
  const res = await _nativeFetch(...args);
  if (res.status === 401) {
    let detail = '';
    try {
      const body = await res.clone().json();
      detail = String(body?.detail || '');
    } catch (e) {}
    if (_isTokenExpiredMessage(detail)) _enterAuthPause(detail);
  }
  return res;
};

// ══════════════════════════════════════════════════════════════════
// PRICE LINES
// ══════════════════════════════════════════════════════════════════
function clearPriceLines() {
  priceLines.forEach(l => { try { candleSeries.removePriceLine(l); } catch {} });
  priceLines = [];
  try { candleSeries.setMarkers([]); } catch {}
  clearPositionBox();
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
  priceLines.push(candleSeries.createPriceLine({ price: entryVal,  color: isBuy ? '#22c55e' : '#ef4444', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Call' : 'Put' }));
  priceLines.push(candleSeries.createPriceLine({ price: targetVal, color: '#a855f7', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Call TP' : 'Put TP' }));
  priceLines.push(candleSeries.createPriceLine({ price: stopVal,   color: '#6b7280', lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: 'SL' }));

  // Marker on last candle
  const markerTime = lastCandle ? lastCandle.time : data[data.length - 1].time;
  if (Number.isFinite(markerTime)) {
    candleSeries.setMarkers([{
      time: markerTime,
      position: isBuy ? 'belowBar' : 'aboveBar',
      color: isBuy ? '#22c55e' : '#ef4444',
      shape: isBuy ? 'arrowUp' : 'arrowDown',
      text: isBuy ? 'CALL' : 'PUT',
    }]);
  }

  lastLevels = levels;
  lastLevelGeneratedTime = Date.now();

  // Persist to sessionStorage so levels survive timeframe switches & page refreshes
  try { sessionStorage.setItem('levels_' + activeSymbol, JSON.stringify(levels)); } catch {}

  // Draw position box (TradingView-style Long/Short rectangle)
  drawPositionBox(levels);
}

// ══════════════════════════════════════════════════════════════════
// POSITION BOX – TradingView-style Long / Short position overlay
// ══════════════════════════════════════════════════════════════════

function _initPosCanvas() {
  if (posBoxCanvas) return;
  posBoxCanvas = document.createElement('canvas');
  posBoxCanvas.style.cssText = 'position:absolute;top:0;left:0;pointer-events:none;z-index:3;';
  chartContainer.appendChild(posBoxCanvas);
}

function _removePosCanvas() {
  positionBoxData = null;
  if (_posBoxRafId) { cancelAnimationFrame(_posBoxRafId); _posBoxRafId = 0; }
  if (_posBoxTimerHandle) { clearInterval(_posBoxTimerHandle); _posBoxTimerHandle = null; }
  if (posBoxCanvas) { posBoxCanvas.remove(); posBoxCanvas = null; }
}

/** Sync overlay canvas size to match the chart's internal content area */
function _syncPosCanvasSize() {
  if (!posBoxCanvas || !chartContainer) return false;
  const innerDiv = chartContainer.firstElementChild;
  if (!innerDiv) return false;
  const mainCanvas = innerDiv.querySelector('canvas');
  if (!mainCanvas) return false;
  const cr = mainCanvas.getBoundingClientRect();
  const pr = chartContainer.getBoundingClientRect();
  const left = cr.left - pr.left;
  const top  = cr.top  - pr.top;
  const w = cr.width;
  const h = cr.height;
  posBoxCanvas.style.left   = left + 'px';
  posBoxCanvas.style.top    = top  + 'px';
  posBoxCanvas.style.width  = w + 'px';
  posBoxCanvas.style.height = h + 'px';
  const dpr = window.devicePixelRatio || 1;
  posBoxCanvas.width  = Math.round(w * dpr);
  posBoxCanvas.height = Math.round(h * dpr);
  return true;
}

/** Debounced RAF scheduler — coalesces multiple redraw requests into one frame */
function _schedulePositionBoxRedraw() {
  if (!positionBoxData) return;
  if (_posBoxRafId) return;  // already scheduled
  _posBoxRafId = requestAnimationFrame(() => {
    _posBoxRafId = 0;
    _renderPositionBox();
  });
}

/**
 * Draw the position box for the current signal.
 * CALL → green zone on top (entry→target), red zone below (entry→SL)
 * PUT  → red zone on top (entry→SL), green zone below (entry→target)
 */
function drawPositionBox(levels) {
  if (!chart || !candleSeries || !isChartReady) return;
  const togEl = document.getElementById('togPosition');
  if (togEl && !togEl.checked) return;

  const isBuy   = levels.direction === 'BUY';
  const entry   = Number(levels.entry);
  const target  = Number(levels.exit_target);
  const sl      = Number(levels.stoploss);
  if (![entry, target, sl].every(Number.isFinite)) return;

  const holdMin = levels.estimated_hold_minutes || 20;
  const data = candleSeries.data();
  if (!data || !data.length) return;
  const startTime = lastCandle ? lastCandle.time : data[data.length - 1].time;
  if (!Number.isFinite(startTime)) return;

  positionBoxData = {
    entry, target, sl, isBuy, startTime, holdMin,
    isActive: true,
    generatedAt: Date.now(),
    rr:     levels.risk_reward_ratio || 0,
    risk:   levels.risk_per_trade   || Math.abs(entry - sl),
    reward: levels.reward_per_trade || Math.abs(target - entry),
  };

  _initPosCanvas();
  _renderPositionBox();

  // Start deactivation timer — check every 10 s
  if (_posBoxTimerHandle) clearInterval(_posBoxTimerHandle);
  _posBoxTimerHandle = setInterval(() => {
    if (!positionBoxData) { clearInterval(_posBoxTimerHandle); return; }
    const elapsed = (Date.now() - positionBoxData.generatedAt) / 60000;
    if (elapsed >= positionBoxData.holdMin && positionBoxData.isActive) {
      positionBoxData.isActive = false;
      _renderPositionBox();
    }
  }, 10000);
}

/** Internal render — called on draw + every scroll / zoom */
function _renderPositionBox() {
  if (!posBoxCanvas || !positionBoxData || !chart || !candleSeries) return;
  if (!_syncPosCanvasSize()) return;

  const dpr = window.devicePixelRatio || 1;
  const ctx = posBoxCanvas.getContext('2d');
  ctx.clearRect(0, 0, posBoxCanvas.width, posBoxCanvas.height);
  ctx.save();
  ctx.scale(dpr, dpr);

  const d = positionBoxData;
  const cw = posBoxCanvas.width / dpr;   // CSS-pixel width
  const ch = posBoxCanvas.height / dpr;  // CSS-pixel height

  // ── Y coordinates ──
  const yEntry  = candleSeries.priceToCoordinate(d.entry);
  const yTarget = candleSeries.priceToCoordinate(d.target);
  const ySl     = candleSeries.priceToCoordinate(d.sl);

  // ── X start coordinate ──
  const xStart = chart.timeScale().timeToCoordinate(d.startTime);

  if ([yEntry, yTarget, ySl, xStart].some(v => v == null || !Number.isFinite(v))) {
    ctx.restore(); return;
  }

  // ── X end: compute from pixel-per-second using two known data points ──
  let pxPerSec = 0;
  const cData = candleSeries.data();
  if (cData.length >= 2) {
    const t1 = cData[cData.length - 2].time;
    const t2 = cData[cData.length - 1].time;
    const x1 = chart.timeScale().timeToCoordinate(t1);
    const x2 = chart.timeScale().timeToCoordinate(t2);
    if (x1 != null && x2 != null && t2 !== t1) pxPerSec = (x2 - x1) / (t2 - t1);
  }
  const boxW = pxPerSec > 0 ? Math.max(d.holdMin * 60 * pxPerSec, 50) : 100;
  const xEnd = xStart + boxW;

  // Ensure at least partially visible
  if (xEnd < 0 || xStart > cw) { ctx.restore(); return; }

  const active = d.isActive;

  // ── Profit zone (GREEN: entry ↔ target) ──
  const profitTop = Math.min(yEntry, yTarget);
  const profitBot = Math.max(yEntry, yTarget);
  const profitH   = Math.max(profitBot - profitTop, 1);
  ctx.fillStyle   = active ? 'rgba(34, 197, 94, 0.18)' : 'rgba(107, 114, 128, 0.08)';
  ctx.fillRect(xStart, profitTop, boxW, profitH);
  ctx.strokeStyle = active ? 'rgba(34, 197, 94, 0.55)' : 'rgba(107, 114, 128, 0.25)';
  ctx.lineWidth   = 1;
  ctx.strokeRect(xStart + 0.5, profitTop + 0.5, boxW - 1, profitH - 1);

  // ── Risk zone (RED: entry ↔ SL) ──
  const riskTop = Math.min(yEntry, ySl);
  const riskBot = Math.max(yEntry, ySl);
  const riskH   = Math.max(riskBot - riskTop, 1);
  ctx.fillStyle   = active ? 'rgba(239, 68, 68, 0.18)' : 'rgba(107, 114, 128, 0.08)';
  ctx.fillRect(xStart, riskTop, boxW, riskH);
  ctx.strokeStyle = active ? 'rgba(239, 68, 68, 0.55)' : 'rgba(107, 114, 128, 0.25)';
  ctx.lineWidth   = 1;
  ctx.strokeRect(xStart + 0.5, riskTop + 0.5, boxW - 1, riskH - 1);

  // ── Entry dashed line ──
  ctx.setLineDash([6, 4]);
  ctx.strokeStyle = active ? 'rgba(255, 255, 255, 0.65)' : 'rgba(107, 114, 128, 0.25)';
  ctx.lineWidth   = 1.5;
  ctx.beginPath(); ctx.moveTo(xStart, yEntry); ctx.lineTo(xEnd, yEntry); ctx.stroke();
  ctx.setLineDash([]);

  // ── Target line (solid green) ──
  ctx.strokeStyle = active ? '#22c55e' : '#6b7280';
  ctx.lineWidth   = 1;
  ctx.beginPath(); ctx.moveTo(xStart, yTarget); ctx.lineTo(xEnd, yTarget); ctx.stroke();

  // ── SL line (solid red) ──
  ctx.strokeStyle = active ? '#ef4444' : '#6b7280';
  ctx.lineWidth   = 1;
  ctx.beginPath(); ctx.moveTo(xStart, ySl); ctx.lineTo(xEnd, ySl); ctx.stroke();

  // ── Left vertical connector ──
  const boxTop = Math.min(yTarget, ySl);
  const boxBot = Math.max(yTarget, ySl);
  ctx.strokeStyle = active ? 'rgba(255, 255, 255, 0.35)' : 'rgba(107, 114, 128, 0.15)';
  ctx.lineWidth   = 1.5;
  ctx.beginPath(); ctx.moveTo(xStart, boxTop); ctx.lineTo(xStart, boxBot); ctx.stroke();

  // ── Labels ──
  const lx = xEnd + 6;   // label X (just right of box)
  const font600  = '600 11px Inter, system-ui, sans-serif';
  const font500  = '500 10px Inter, system-ui, sans-serif';
  const font700  = '700 11px Inter, system-ui, sans-serif';
  ctx.textBaseline = 'middle';

  // Profit label (centre of green zone)
  ctx.fillStyle = active ? '#22c55e' : '#6b7280';
  ctx.font = font600;
  const pmY = (profitTop + profitBot) / 2;
  ctx.fillText(`+${d.reward.toFixed(1)} pts`, lx, pmY - 7);
  ctx.font = font500;
  ctx.fillText(`R:R 1:${d.rr.toFixed(2)}`, lx, pmY + 7);

  // Risk label (centre of red zone)
  ctx.fillStyle = active ? '#ef4444' : '#6b7280';
  ctx.font = font600;
  const rmY = (riskTop + riskBot) / 2;
  ctx.fillText(`\u2212${d.risk.toFixed(1)} pts`, lx, rmY);

  // Direction + hold time (above box)
  ctx.fillStyle = active ? '#e5e7eb' : '#6b7280';
  ctx.font = font700;
  const dirLabel = d.isBuy ? '\u25B2 LONG' : '\u25BC SHORT';
  ctx.fillText(dirLabel, xStart + 4, boxTop - 16);

  ctx.fillStyle = active ? '#94a3b8' : '#6b7280';
  ctx.font = font500;
  if (active) {
    const elapsed   = (Date.now() - d.generatedAt) / 60000;
    const remaining = Math.max(0, Math.ceil(d.holdMin - elapsed));
    ctx.fillText(`~${remaining} min left`, xStart + 4, boxTop - 4);
  } else {
    ctx.fillText('Expired', xStart + 4, boxTop - 4);
  }

  // Entry price (just above entry line, inside the box)
  ctx.fillStyle = active ? 'rgba(255, 255, 255, 0.75)' : '#6b7280';
  ctx.font = font500;
  ctx.fillText(`Entry ${d.entry.toFixed(2)}`, xStart + 4, yEntry - 8);

  ctx.restore();
}

function clearPositionBox() {
  positionBoxData = null;
  if (_posBoxTimerHandle) { clearInterval(_posBoxTimerHandle); _posBoxTimerHandle = null; }
  if (posBoxCanvas) {
    const ctx = posBoxCanvas.getContext('2d');
    ctx.clearRect(0, 0, posBoxCanvas.width, posBoxCanvas.height);
  }
}

function deactivatePositionBox() {
  if (positionBoxData) {
    positionBoxData.isActive = false;
    _renderPositionBox();
  }
}

// ══════════════════════════════════════════════════════════════════
// INDICATOR OVERLAYS – EMA / CPR / S-R / Prev Day
// ══════════════════════════════════════════════════════════════════
const EMA_COLORS = { ema_20: '#facc15', ema_50: '#38bdf8', ema_200: '#e879f9' };

function _isToggleOn(id) { const el = document.getElementById(id); return el ? el.checked : true; }

// ── Fetch market-info and draw everything ──
async function fetchMarketInfo(symbol, requestSeq = _symbolRequestSeq, requestedInterval = activeInterval) {
  try {
    const res = await fetch(`/api/market-info?symbol=${symbol}&interval=${requestedInterval}&days=5`);
    if (!res.ok) return;
    const info = await res.json();
    if (!_isCurrentSymbolRequest(symbol, requestedInterval, requestSeq)) return;
    cachedMarketInfo = info;
    updatePriceChangeDisplay(cachedMarketInfo);
    drawAllIndicators(cachedMarketInfo);
  } catch (e) { console.error('market-info fail:', e); }
}

// ── Price change display (header) ──
function updatePriceChangeDisplay(info) {
  const box = document.getElementById('priceChangeBox');
  const ltp = document.getElementById('headerLtp');
  const chg = document.getElementById('headerChange');
  const pct = document.getElementById('headerChangePct');
  if (!box) return;

  const price = info.current_price;
  const changePts = info.day_change_pts;
  const changePct = info.day_change_pct;

  if (price != null && Number.isFinite(price)) {
    ltp.textContent = price.toFixed(2);
  }
  if (changePts != null && Number.isFinite(changePts)) {
    const sign = changePts >= 0 ? '+' : '';
    chg.textContent = `${sign}${changePts.toFixed(2)}`;
    pct.textContent = `(${sign}${changePct.toFixed(2)}%)`;
    box.classList.remove('positive', 'negative');
    box.classList.add(changePts >= 0 ? 'positive' : 'negative');
  }
}

// ── Draw all indicators based on toggle state ──
function drawAllIndicators(info) {
  if (!info) return;
  clearIndicators();
  if (_isToggleOn('togEma'))     drawEmaLines(info.ema_lines);
  if (_isToggleOn('togCpr'))     drawCprLines(info.cpr);
  if (_isToggleOn('togSR'))      drawSrLines(info.cpr);
  if (_isToggleOn('togPrevDay')) drawPrevDayLines(info);
  if (_isToggleOn('togVwap'))    drawVwapLines(info);
  if (_isToggleOn('togSession')) drawSessionLines(info.session_levels);
  updateExpiryBanner(info.expiry_info);
}

// ── Clear all indicator overlays ──
function clearIndicators() {
  // Remove EMA line series
  Object.values(emaSeries).forEach(s => { try { chart.removeSeries(s); } catch {} });
  emaSeries = {};
  // Remove CPR price lines
  cprLines.forEach(l => { try { candleSeries.removePriceLine(l); } catch {} });
  cprLines = [];
  // Remove S/R price lines
  srLines.forEach(l => { try { candleSeries.removePriceLine(l); } catch {} });
  srLines = [];
  // Remove prev day lines
  prevDayLines.forEach(l => { try { candleSeries.removePriceLine(l); } catch {} });
  prevDayLines = [];
  // Remove VWAP line series
  Object.values(vwapSeries).forEach(s => { try { chart.removeSeries(s); } catch {} });
  vwapSeries = {};
  // Remove session price lines
  sessionLines.forEach(l => { try { candleSeries.removePriceLine(l); } catch {} });
  sessionLines = [];
}

// ── EMA lines (20, 50, 200) ──
function drawEmaLines(emaLinesData) {
  if (!chart || !isChartReady || !emaLinesData) return;
  Object.entries(EMA_COLORS).forEach(([key, color]) => {
    const points = emaLinesData[key];
    if (!points || !points.length) return;
    try {
      const series = chart.addLineSeries({
        color: color,
        lineWidth: 1,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
      });
      const data = points
        .filter(p => p && Number.isFinite(p.time) && Number.isFinite(p.value))
        .map(p => ({ time: p.time, value: p.value }))
        .sort((a, b) => a.time - b.time);
      if (data.length) {
        series.setData(data);
        emaSeries[key] = series;
      }
    } catch (e) { console.error(`EMA ${key} draw fail:`, e); }
  });
}

// ── CPR lines (Pivot, TC, BC) ──
function drawCprLines(cpr) {
  if (!candleSeries || !isChartReady || !cpr) return;
  const lines = [
    { price: cpr.pivot, title: 'Pivot', color: '#f472b6', style: 0 },
    { price: cpr.tc,    title: 'TC',    color: '#fb923c', style: 2 },
    { price: cpr.bc,    title: 'BC',    color: '#fb923c', style: 2 },
  ];
  lines.forEach(l => {
    if (!Number.isFinite(l.price)) return;
    try {
      cprLines.push(candleSeries.createPriceLine({
        price: l.price, color: l.color, lineWidth: 1, lineStyle: l.style,
        axisLabelVisible: true, title: l.title,
      }));
    } catch {}
  });
}

// ── S/R lines (S1-S3, R1-R3) ──
function drawSrLines(cpr) {
  if (!candleSeries || !isChartReady || !cpr) return;
  const lines = [
    { price: cpr.r3, title: 'R3', color: '#ef4444' },
    { price: cpr.r2, title: 'R2', color: '#f87171' },
    { price: cpr.r1, title: 'R1', color: '#fca5a5' },
    { price: cpr.s1, title: 'S1', color: '#86efac' },
    { price: cpr.s2, title: 'S2', color: '#4ade80' },
    { price: cpr.s3, title: 'S3', color: '#22c55e' },
  ];
  lines.forEach(l => {
    if (!Number.isFinite(l.price)) return;
    try {
      srLines.push(candleSeries.createPriceLine({
        price: l.price, color: l.color, lineWidth: 1, lineStyle: 2,
        axisLabelVisible: true, title: l.title,
      }));
    } catch {}
  });
}

// ── Previous day High / Low ──
function drawPrevDayLines(info) {
  if (!candleSeries || !isChartReady) return;
  const lines = [
    { price: info.prev_day_high, title: 'PDH', color: '#a3e635' },
    { price: info.prev_day_low,  title: 'PDL', color: '#a3e635' },
  ];
  lines.forEach(l => {
    if (!Number.isFinite(l.price)) return;
    try {
      prevDayLines.push(candleSeries.createPriceLine({
        price: l.price, color: l.color, lineWidth: 1, lineStyle: 1,
        axisLabelVisible: true, title: l.title,
      }));
    } catch {}
  });
}

// ── VWAP + Standard Deviation Bands ──
const VWAP_COLORS = {
  vwap:   { color: '#fbbf24', lineWidth: 2 },       // Gold VWAP line
  upper1: { color: 'rgba(96,165,250,0.5)', lineWidth: 1 },   // +1σ blue
  lower1: { color: 'rgba(96,165,250,0.5)', lineWidth: 1 },   // -1σ blue
  upper2: { color: 'rgba(168,85,247,0.4)', lineWidth: 1 },   // +2σ purple
  lower2: { color: 'rgba(168,85,247,0.4)', lineWidth: 1 },   // -2σ purple
};

function drawVwapLines(info) {
  if (!chart || !isChartReady) return;
  const keys = [
    { key: 'vwap',   data: info.vwap_line },
    { key: 'upper1', data: info.vwap_upper1 },
    { key: 'lower1', data: info.vwap_lower1 },
    { key: 'upper2', data: info.vwap_upper2 },
    { key: 'lower2', data: info.vwap_lower2 },
  ];
  keys.forEach(({ key, data }) => {
    if (!data || !data.length) return;
    try {
      const cfg = VWAP_COLORS[key];
      const series = chart.addLineSeries({
        color: cfg.color,
        lineWidth: cfg.lineWidth,
        lineStyle: key === 'vwap' ? 0 : 2,   // solid for VWAP, dashed for bands
        priceLineVisible: false,
        lastValueVisible: key === 'vwap',
        crosshairMarkerVisible: false,
      });
      const pts = data
        .filter(p => p && Number.isFinite(p.time) && Number.isFinite(p.value))
        .map(p => ({ time: p.time, value: p.value }))
        .sort((a, b) => a.time - b.time);
      if (pts.length) {
        series.setData(pts);
        vwapSeries[key] = series;
      }
    } catch (e) { console.error(`VWAP ${key} draw fail:`, e); }
  });
}

// ── Session Level Lines (S1/S2 high, low, mid) ──
function drawSessionLines(sl) {
  if (!candleSeries || !isChartReady || !sl) return;
  const lines = [];
  if (sl.s1_high != null) {
    lines.push({ price: sl.s1_high, title: 'S1H', color: '#67e8f9', style: 0 });
    lines.push({ price: sl.s1_low,  title: 'S1L', color: '#67e8f9', style: 0 });
    lines.push({ price: sl.s1_mid,  title: 'S1M', color: '#67e8f9', style: 2 });
  }
  if (sl.s2_high != null) {
    lines.push({ price: sl.s2_high, title: 'S2H', color: '#a78bfa', style: 0 });
    lines.push({ price: sl.s2_low,  title: 'S2L', color: '#a78bfa', style: 0 });
    lines.push({ price: sl.s2_mid,  title: 'S2M', color: '#a78bfa', style: 2 });
  }
  lines.forEach(l => {
    if (!Number.isFinite(l.price)) return;
    try {
      sessionLines.push(candleSeries.createPriceLine({
        price: l.price, color: l.color, lineWidth: 1, lineStyle: l.style,
        axisLabelVisible: true, title: l.title,
      }));
    } catch {}
  });
}

// ── Expiry Day Banner ──
function updateExpiryBanner(expiry) {
  const banner = document.getElementById('expiryBanner');
  if (!banner) return;
  banner.style.display = 'none';
}

// ── Risk Settings: Trail % ──
async function setTrailPct() {
  const val = parseFloat(document.getElementById('trailPctInput')?.value);
  if (isNaN(val) || val < 0 || val > 100) return;
  try {
    const res = await fetch('/api/set-trail-pct', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trail_pct: val / 100 }),
    });
    if (res.ok) showOutcomeToast('SET', `Trail set to ${val}%`, 0);
    else showOutcomeToast('ERROR', 'Failed to set trail %', 0);
  } catch {}
}

// ── Risk Settings: Time Exit ──
async function setTimeExit() {
  const mins = parseInt(document.getElementById('timeExitMinInput')?.value);
  const dz = parseFloat(document.getElementById('timeExitDzInput')?.value);
  if (isNaN(mins) || mins < 0) return;
  try {
    const res = await fetch('/api/set-time-exit', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ minutes: mins, dead_zone: isNaN(dz) ? 5.0 : dz }),
    });
    if (res.ok) showOutcomeToast('SET', mins > 0 ? `Time exit: ${mins}min, DZ ₹${dz}` : 'Time exit disabled', 0);
    else showOutcomeToast('ERROR', 'Failed to set time exit', 0);
  } catch {}
}

// ── Wire up indicator toggle checkboxes ──
['togEma', 'togCpr', 'togSR', 'togPrevDay', 'togVwap', 'togSession'].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener('change', () => {
    if (cachedMarketInfo) drawAllIndicators(cachedMarketInfo);
  });
});

// ── Master Show/Hide All Indicators ──
(function initMasterToggle() {
  const btn = document.getElementById('indMasterToggle');
  if (!btn) return;

  const ids = ['togEma', 'togCpr', 'togSR', 'togPrevDay', 'togVwap', 'togSession', 'togPatterns', 'togPosition'];
  const syncMasterLabel = () => {
    const allOn = ids.every(id => {
      const el = document.getElementById(id);
      return el ? el.checked : true;
    });
    btn.textContent = allOn ? 'Hide Indicators' : 'Show Indicators';
    btn.classList.toggle('toggled-off', !allOn);
    return allOn;
  };

  syncMasterLabel();
  btn.addEventListener('click', () => {
    const allOn = syncMasterLabel();
    const nextState = !allOn;
    ids.forEach(id => {
      const el = document.getElementById(id);
      if (el) el.checked = nextState;
    });
    syncMasterLabel();
    if (cachedMarketInfo) drawAllIndicators(cachedMarketInfo);
  });
})();

// ══════════════════════════════════════════════════════════════════
// LEVELS CARD
// ══════════════════════════════════════════════════════════════════
function updateLevelsCard(levels) {
  // Direction badge – CALL / PUT
  const isBuy = levels.direction === 'BUY';
  directionEl.textContent = isBuy ? 'CALL' : 'PUT';
  directionEl.className = 'lb-dir-badge ' + (isBuy ? 'long' : 'short');

  // Signal Strength = combined confidence + quality + R:R
  const conf = levels.confidence || 0;
  const qual = levels.quality_score || 0;
  const rrVal = levels.risk_reward_ratio || 0;
  const rrScore = Math.min(rrVal / 3 * 100, 100);
  const sigStr = Math.round(conf * 0.4 + qual * 0.4 + rrScore * 0.2);
  if (signalStrFill) {
    signalStrFill.style.width = `${sigStr}%`;
    signalStrFill.style.background = sigStr >= 65 ? 'var(--green)' : sigStr >= 40 ? 'var(--yellow)' : 'var(--red)';
  }
  if (signalStrVal) {
    signalStrVal.textContent = `${sigStr}%`;
    signalStrVal.style.color = sigStr >= 65 ? 'var(--green)' : sigStr >= 40 ? 'var(--yellow)' : 'var(--red)';
  }

  // Level values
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

  // Update inline pattern boost from levels response
  if (levels.pattern_boost !== undefined && levels.pattern_boost !== null) {
    updatePatternBoostInline({ pattern_boost: levels.pattern_boost });
  }

  // ── Tier 1 Intelligence Row (3 clear trader-friendly fields) ──
  
  // FIELD 1: TREND — combines regime + ADX into one readable label
  if (intelTrendEl) {
    const regime = levels.regime || '';
    const adx = levels.adx != null ? parseFloat(levels.adx) : 0;
    const hurst = levels.hurst != null ? parseFloat(levels.hurst) : 0.5;
    
    let trendLabel = '--';
    let trendColor = '#94a3b8';
    
    if (regime === 'TRENDING_UP') {
      trendLabel = adx > 40 ? 'Strong Uptrend ↑' : 'Uptrend ↑';
      trendColor = 'var(--green)';
    } else if (regime === 'TRENDING_DOWN') {
      trendLabel = adx > 40 ? 'Strong Downtrend ↓' : 'Downtrend ↓';
      trendColor = 'var(--red)';
    } else if (regime === 'RANGING') {
      trendLabel = 'Ranging ↔';
      trendColor = '#eab308';
    } else if (regime === 'SQUEEZE') {
      trendLabel = 'Squeeze ⊡';
      trendColor = '#a855f7';
    } else if (regime === 'ACCUMULATION') {
      trendLabel = 'Accumulating';
      trendColor = '#06b6d4';
    } else if (regime === 'DISTRIBUTION') {
      trendLabel = 'Distributing';
      trendColor = '#f97316';
    }
    
    intelTrendEl.textContent = trendLabel;
    intelTrendEl.style.color = trendColor;
  }
  
  // FIELD 2: VOLATILITY — ATR-based vol regime
  if (intelVolEl) {
    const volLabel = levels.vol_label || levels.vol_regime || '--';
    const volTrend = levels.vol_trend || '';
    const volRegime = levels.vol_regime || '';
    
    let volText = volLabel;
    if (volTrend === 'EXPANDING') volText += ' ▲';
    else if (volTrend === 'CONTRACTING') volText += ' ▼';
    
    intelVolEl.textContent = volText;
    const volColors = { 'LOW': 'var(--green)', 'NORMAL': '#22c55e', 'ELEVATED': '#eab308', 'EXTREME': 'var(--red)' };
    intelVolEl.style.color = volColors[volRegime] || '#94a3b8';
  }
  
  // FIELD 3: VP ZONE — price position relative to volume profile POC
  if (intelZoneEl) {
    const poc = levels.poc != null ? parseFloat(levels.poc) : null;
    const vah = levels.vah != null ? parseFloat(levels.vah) : null;
    const val = levels.val != null ? parseFloat(levels.val) : null;
    const price = levels.current_price ? parseFloat(levels.current_price) : null;
    
    let zoneLabel = '--';
    let zoneColor = '#94a3b8';
    
    if (poc != null && price != null) {
      const dist = Math.round(price - poc);
      if (vah != null && price > vah) {
        zoneLabel = `Above Value +${Math.round(price - vah)}`;
        zoneColor = 'var(--green)';
      } else if (val != null && price < val) {
        zoneLabel = `Below Value ${Math.round(price - val)}`;
        zoneColor = 'var(--red)';
      } else if (Math.abs(dist) <= 10) {
        zoneLabel = 'At POC ↔';
        zoneColor = '#eab308';
      } else if (dist > 0) {
        zoneLabel = `POC +${dist}pts`;
        zoneColor = '#22c55e';
      } else {
        zoneLabel = `POC ${dist}pts`;
        zoneColor = '#f87171';
      }
    }
    
    intelZoneEl.textContent = zoneLabel;
    intelZoneEl.style.color = zoneColor;
  }

  lastLevels = levels;
  lastLevelGeneratedTime = Date.now();
}

// ══════════════════════════════════════════════════════════════════
// WEBSOCKET – with auto-reconnect
// ══════════════════════════════════════════════════════════════════
function connectStream(symbol) {
  if (_isAuthPauseActive()) {
    setStatus('⚠️ Dhan token update in progress - live stream paused');
    return;
  }
  const requestedSymbol = symbol;
  const streamSeq = ++_wsSessionSeq;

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

  const wsUrl = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/stream?symbol=${requestedSymbol}`;
  ws = new WebSocket(wsUrl);

  ws.onopen = () => {
    if (streamSeq !== _wsSessionSeq || requestedSymbol !== activeSymbol) return;
    console.log('WS connected:', requestedSymbol);
    setStatus(`🟢 LIVE | ${requestedSymbol}`);
  };

  ws.onmessage = (event) => {
    try {
      if (streamSeq !== _wsSessionSeq || requestedSymbol !== activeSymbol) return;
      const msg = JSON.parse(event.data);

      // Outcome notification
      if (msg.type === 'outcome') {
        showOutcomeToast(msg.outcome, msg.direction, msg.price);
        return;
      }

      const ltp = Number(msg.ltp);
      if (!Number.isFinite(ltp)) return;

      // Update header time
      if (lastUpdatedEl) lastUpdatedEl.textContent = _formatIstTime(new Date(), { hour12: true, withSeconds: true });

      // Update option chain spot price in real-time
      if (ocSpotPrice) ocSpotPrice.textContent = `Spot: ${ltp.toFixed(2)}`;
      const inlineSpot = document.getElementById('ocSpotInline');
      if (inlineSpot) inlineSpot.textContent = ltp.toFixed(2);

      // Update header LTP & day change in real-time
      const hdrLtp = document.getElementById('headerLtp');
      if (hdrLtp) hdrLtp.textContent = ltp.toFixed(2);
      if (cachedMarketInfo && Number.isFinite(cachedMarketInfo.prev_day_close)) {
        const chgPts = ltp - cachedMarketInfo.prev_day_close;
        const chgPct = (chgPts / cachedMarketInfo.prev_day_close) * 100;
        const sign = chgPts >= 0 ? '+' : '';
        const hdrChg = document.getElementById('headerChange');
        const hdrPct = document.getElementById('headerChangePct');
        const box = document.getElementById('priceChangeBox');
        if (hdrChg) hdrChg.textContent = `${sign}${chgPts.toFixed(2)}`;
        if (hdrPct) hdrPct.textContent = `(${sign}${chgPct.toFixed(2)}%)`;
        if (box) { box.classList.remove('positive','negative'); box.classList.add(chgPts >= 0 ? 'positive' : 'negative'); }
      }

      // Chart guards
      if (!lastCandle || !candleSeries || !isChartReady) return;

      // Throttle chart updates to ~10 fps
      const now = performance.now();
      if (now - lastTickTime < 100) return;
      lastTickTime = now;

      // Candle update logic:
      //   Compare wall-clock IST epoch with lastCandle.time boundary
      const nowIST = Math.floor(Date.now() / 1000) + IST_OFFSET;
      const INTERVAL = activeInterval * 60;
      const nextBoundary = lastCandle.time + INTERVAL;

      if (nowIST >= nextBoundary) {
        // New candle — derive time from lastCandle to stay aligned
        const newTime = Math.floor(nowIST / INTERVAL) * INTERVAL;
        const nc = { time: newTime, open: ltp, high: ltp, low: ltp, close: ltp };
        try {
          candleSeries.update(nc);
          lastCandle = nc;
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

  ws.onerror = () => {
    if (!_isAuthPauseActive()) console.error('WS error');
  };

  ws.onclose = () => {
    if (streamSeq !== _wsSessionSeq || requestedSymbol !== activeSymbol) return;
    if (_isAuthPauseActive()) return;
    console.log('WS closed, will reconnect in', WS_RECONNECT_MS, 'ms');
    setStatus(`🟡 Reconnecting ${requestedSymbol}...`);
    wsReconnectTimer = setTimeout(() => {
      if (streamSeq !== _wsSessionSeq || requestedSymbol !== activeSymbol || _isAuthPauseActive()) return;
      connectStream(requestedSymbol);
    }, WS_RECONNECT_MS);
  };
}

// ══════════════════════════════════════════════════════════════════
// DATA LOADING
// ══════════════════════════════════════════════════════════════════
async function loadData(symbol, requestSeq = _symbolRequestSeq) {
  // Chart not ready yet — silently skip, waitForLibrary will call us when ready
  if (!isChartReady || !chart || !candleSeries) return;
  if (_isAuthPauseActive()) {
    setStatus('⚠️ Dhan token update in progress - waiting to reconnect');
    return;
  }
  const requestedSymbol = symbol;
  const requestedInterval = activeInterval;
  const loadSeq = ++_candleLoadSeq;
  _cancelPendingCandleLoad();
  const controller = new AbortController();
  _candleLoadController = controller;

  try {
    const res = await fetch(`/api/candles?symbol=${requestedSymbol}&interval=${requestedInterval}&days=5`, {
      signal: controller.signal,
    });
    if (!_isCurrentSymbolRequest(requestedSymbol, requestedInterval, requestSeq) || loadSeq !== _candleLoadSeq) return;
    if (!res.ok) {
      let detail = '';
      try {
        const body = await res.json();
        detail = body?.detail || '';
      } catch (e) {}
      throw new Error(detail || `Candles API ${res.status}`);
    }
    const body = await res.json();
    if (!_isCurrentSymbolRequest(requestedSymbol, requestedInterval, requestSeq) || loadSeq !== _candleLoadSeq) return;
    let candles = Array.isArray(body) ? body : (body.candles || []);
    if (!candles.length) throw new Error('No candles');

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

    const isFirstLoad = !lastCandle;
    safeSetData(candleSeries, candles);
    lastCandle = candles[candles.length - 1];

    if (isFirstLoad) {
      _scrollToToday(candles);
      fetchMarketInfo(requestedSymbol, requestSeq, requestedInterval);
    }

    if (lastUpdatedEl) lastUpdatedEl.textContent = _formatIstTime(new Date(), { hour12: true, withSeconds: true });
    setStatus(`🟢 LIVE | ${requestedSymbol} | ${candles.length} candles`);
  } catch (e) {
    if (e?.name === 'AbortError') return;
    if (!_isCurrentSymbolRequest(requestedSymbol, requestedInterval, requestSeq) || loadSeq !== _candleLoadSeq) return;
    console.error('loadData fail:', e);
    const message = String(e?.message || 'Candle load failed');
    if (_isTokenExpiredMessage(message)) {
      _enterAuthPause(message);
      return;
    }
    setStatus(`✗ ${message}`);
  } finally {
    if (_candleLoadController === controller) _candleLoadController = null;
  }
}

async function fetchAndApplyLevels(symbol) {
  if (!isChartReady || !candleSeries) return;
  try {
    const res = await fetch(`/api/levels?symbol=${symbol}&interval=${activeInterval}&days=5`);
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
        setStatus(`✓ ${lv.direction === 'BUY' ? 'CALL' : 'PUT'} signal – Entry: ${lv.entry.toFixed(2)}`);
      }
    }
    // Refresh history on new level
    loadHistory(symbol);
    // Auto-fetch pattern analysis after levels are generated
    fetchPatterns(symbol);
  } catch (e) {
    console.error('Levels fail:', e);
  }
}

async function generateLevels(symbol) {
  setStatus('Generating fresh levels...');
  // Force bypass all caches — fresh candles + fresh levels
  try {
    const res = await fetch(`/api/levels?symbol=${symbol}&interval=${activeInterval}&days=5&force=true`);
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
      setStatus(`✓ ${lv.direction === 'BUY' ? 'CALL' : 'PUT'} signal – Entry: ${lv.entry.toFixed(2)}`);
    }
    loadHistory(symbol);
    fetchPatterns(symbol);
  } catch (e) {
    console.error('Generate fail:', e);
    setStatus('Generation failed');
  }
}

async function restoreCachedLevels(symbol) {
  if (!isChartReady || !candleSeries) return;

  // 1. Try in-memory (fastest – same page session)
  if (lastLevels && lastLevels.direction) {
    setPriceLines(lastLevels);
    updateLevelsCard(lastLevels);
    setStatus(`✓ Restored ${lastLevels.direction} levels`);
    return;
  }

  // 2. Try sessionStorage (survives timeframe switches & page refresh)
  try {
    const saved = sessionStorage.getItem(`levels_${symbol}`);
    if (saved) {
      const lv = JSON.parse(saved);
      if (lv && lv.direction) {
        lv.entry       = Number(lv.entry);
        lv.exit_target = Number(lv.exit_target);
        lv.stoploss    = Number(lv.stoploss);
        if ([lv.entry, lv.exit_target, lv.stoploss].every(Number.isFinite)) {
          setPriceLines(lv);
        }
        updateLevelsCard(lv);
        setStatus(`✓ Restored ${lv.direction} levels`);
        return;
      }
    }
  } catch {}

  // 3. Fall back to server cache (survives browser close if server is still running)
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
  const switchSeq = ++_symbolRequestSeq;
  const requestedInterval = activeInterval;
  activeSymbol = symbol;
  sessionStorage.setItem('activeSymbol', symbol);
  _cancelPendingCandleLoad();

  _mmmSym = symbol;
  _mmmRefreshSeq += 1;
  _mmmSyncSymbolInputs(symbol);
  _mmmSpotPrice = 0;
  _mmmAtm = 0;
  _mmmLevels = [];
  _mmmIndexHistory = [];
  _mmmCeHistory = [];
  _mmmPeHistory = [];
  _mmmCeLastLiveTickMs = 0;
  _mmmPeLastLiveTickMs = 0;
  _mmmLastCandle = null;
  _mmmLastTickTime = 0;
  _mmmClearGridLines();
  _mmmClearChartOverlayLines();
  _mmmClearBreakevenLines();
  _mmmClearOrderBlockLines();
  if (_mmmCandleSeries) _mmmCandleSeries.setData([]);
  if (_mmmCeSeries) _mmmCeSeries.setData([]);
  if (_mmmPeSeries) _mmmPeSeries.setData([]);
  _mmmClearSeedDerivedUi();
  _mmmSetIndexChartNotice(`Loading ${symbol} chart...`);
  if (document.getElementById('mmmSpotDisplay')) document.getElementById('mmmSpotDisplay').textContent = '--';
  if (document.getElementById('mmmSeedBadge')) document.getElementById('mmmSeedBadge').textContent = 'Seed: --';
  if (document.getElementById('mmmCeLtp')) document.getElementById('mmmCeLtp').textContent = '--';
  if (document.getElementById('mmmPeLtp')) document.getElementById('mmmPeLtp').textContent = '--';
  _mmmApplyStateToUi();
  _mmmPersistState();
  _syncSymbolButtons(symbol);

  if (_activeTradeTab === 'mmm') {
    _mmmEnsureChartInstances(true);
  }

  // Kill old WS immediately
  if (wsReconnectTimer) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
  if (ws) {
    ws.onopen = null; ws.onmessage = null; ws.onerror = null; ws.onclose = null;
    try { ws.close(); } catch {} ws = null;
  }

  // Full chart teardown + rebuild for clean slate
  destroyChart();
  initChart();

  // Reset level state for new symbol (different symbol = different levels)
  lastLevels = null;
  lastLevelGeneratedTime = null;
  lastCandle = null;
  activeHistoryId = null;
  _ocScrollToATM = true;

  // CRITICAL: Load data FIRST, then restore levels, then start WS
  await loadData(symbol, switchSeq);
  if (!_isCurrentSymbolRequest(symbol, requestedInterval, switchSeq)) return;
  await restoreCachedLevels(symbol);
  if (!_isCurrentSymbolRequest(symbol, requestedInterval, switchSeq)) return;
  connectStream(symbol);
  startAutoRefresh();

  // Refresh history for new symbol
  loadHistory(symbol);

  // Sync option chain with new symbol if Options tab is active
  const optTab = document.querySelector('.sidebar-tab[data-tab="options"]');
  if (optTab && optTab.classList.contains('active')) {
    loadExpiries(symbol);
    loadPositions();
  }
  if (_activePage === 'oi') loadOiHeatmap();

  if (_activeTradeTab === 'mmm') {
    if (!_mmmInitialized) {
      _mmmInitialized = true;
      mmmInit();
    } else {
      await mmmRefresh();
      if (symbol !== activeSymbol || switchSeq !== _symbolRequestSeq) return;
      _mmmConnectStream();
    }
  }
}

symbolButtons.forEach(btn => {
  btn.addEventListener('click', () => {
    if (btn.dataset.symbol === activeSymbol) return;
    switchSymbol(btn.dataset.symbol);
  });
});

// ── Timeframe switching ──
async function switchTimeframe(tf) {
  activeInterval = tf;
  sessionStorage.setItem('activeInterval', tf);

  // Full chart teardown + rebuild for clean candle alignment
  destroyChart();
  initChart();

  lastCandle = null;

  await loadData(activeSymbol);
  await restoreCachedLevels(activeSymbol);
  startAutoRefresh();
}

tfButtons.forEach(btn => {
  btn.addEventListener('click', () => {
    tfButtons.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    switchTimeframe(parseInt(btn.dataset.tf));
  });
});

refreshBtn.addEventListener('click', () => generateLevels(activeSymbol));

// ══════════════════════════════════════════════════════════════════
// AUTO REFRESH (candles only – levels are manual)
// ══════════════════════════════════════════════════════════════════
function startAutoRefresh() {
  if (autoRefreshInterval) clearInterval(autoRefreshInterval);
  autoRefreshInterval = null;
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
      const dirLabel = isBuy ? 'CALL' : 'PUT';
      const entry  = s.entry_price != null ? Number(s.entry_price).toFixed(2) : '--';
      const target = s.target_price != null ? Number(s.target_price).toFixed(2) : '--';
      const sl     = s.sl_price != null ? Number(s.sl_price).toFixed(2) : '--';
      const conf   = s.confidence != null ? `${Number(s.confidence).toFixed(0)}%` : '--';
      const qual   = s.quality_score != null ? `${Number(s.quality_score).toFixed(0)}%` : '--';
      const time   = s.timestamp ? _formatIstTime(s.timestamp, { hour12: true, withSeconds: false }) : '--';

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
            <span class="history-dir ${isBuy ? 'buy' : 'sell'}">${dirLabel}</span>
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
          priceLines.push(candleSeries.createPriceLine({ price: eVal, color: isBuy ? '#22c55e' : '#ef4444', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Call' : 'Put' }));
          priceLines.push(candleSeries.createPriceLine({ price: tVal, color: '#a855f7', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? 'Call TP' : 'Put TP' }));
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
  if (tabName === 'patterns') fetchPatterns(activeSymbol);
  if (tabName === 'news') loadNews();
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

let _activePage = 'trade';
let _oiLoadedOnce = false;
let _gannInitialized = false;

const _savedPage = localStorage.getItem('activePage') || 'trade';
// 'backtest' was a standalone page before the merge — remap it to the ml page
if (_savedPage === 'backtest') {
  localStorage.setItem('activePage', 'ml');
  activatePage('ml', true);
  switchMLTab('backtest');
} else {
  activatePage(_savedPage, true);
}

// ══════════════════════════════════════════════════════════════════
// NEWS & SENTIMENT
// ══════════════════════════════════════════════════════════════════
let _newsData = null;
let _newsFilter = 'all';

async function loadNews(force = false) {
  const list = document.getElementById('newsList');
  try {
    const res = await fetch(`/api/news${force ? '?force=true' : ''}`);
    _newsData = await res.json();
    if (_newsData.error) {
      list.innerHTML = '<div class="news-empty">Failed to load news</div>';
      return;
    }
    updateNewsMood(_newsData.mood);
    updateNewsStats(_newsData);
    renderNewsList();
  } catch (e) {
    list.innerHTML = '<div class="news-empty">Failed to load news</div>';
  }
}

function updateNewsMood(mood) {
  if (!mood) return;
  const badge = document.getElementById('newsMoodBadge');
  const icon = document.getElementById('newsMoodIcon');
  const label = document.getElementById('newsMoodLabel');
  const score = document.getElementById('newsMoodScore');
  const needle = document.getElementById('newsMoodNeedle');
  const bearFill = document.getElementById('newsBearFill');
  const bullFill = document.getElementById('newsBullFill');

  badge.className = 'news-mood-badge ' + mood.label.toLowerCase();
  icon.textContent = mood.label === 'BULLISH' ? '🟢' : mood.label === 'BEARISH' ? '🔴' : '⚪';
  label.textContent = mood.label;
  score.textContent = `(${mood.score >= 0 ? '+' : ''}${mood.score.toFixed(2)})`;

  // Needle position: score -1 to +1 → left 0% to 100%
  const pct = ((mood.score + 1) / 2) * 100;
  needle.style.left = pct + '%';

  // Fill bars
  if (mood.score < 0) {
    bearFill.style.width = (Math.abs(mood.score) * 50) + '%';
    bullFill.style.width = '0%';
  } else {
    bearFill.style.width = '0%';
    bullFill.style.width = (mood.score * 50) + '%';
  }
}

function updateNewsStats(data) {
  const mood = data.mood || {};
  document.getElementById('newsBullPct').textContent = `🟢 ${mood.bullish_pct || 0}%`;
  document.getElementById('newsNeutralPct').textContent = `⚪ ${mood.neutral_pct || 0}%`;
  document.getElementById('newsBearPct').textContent = `🔴 ${mood.bearish_pct || 0}%`;
  document.getElementById('newsHighImpact').textContent = `⚡ ${mood.high_impact_count || 0}`;
  document.getElementById('newsLastRefresh').textContent = `Updated: ${data.last_refresh || '--'}`;
}

function renderNewsList() {
  const list = document.getElementById('newsList');
  if (!_newsData || !_newsData.news || _newsData.news.length === 0) {
    list.innerHTML = '<div class="news-empty">No market news found</div>';
    return;
  }

  let items = _newsData.news;
  // Apply filter
  if (_newsFilter === 'HIGH') {
    items = items.filter(n => n.impact === 'HIGH');
  } else if (_newsFilter === 'BULLISH') {
    items = items.filter(n => n.sentiment === 'BULLISH');
  } else if (_newsFilter === 'BEARISH') {
    items = items.filter(n => n.sentiment === 'BEARISH');
  }

  if (items.length === 0) {
    list.innerHTML = '<div class="news-empty">No news matching filter</div>';
    return;
  }

  list.innerHTML = items.map(n => {
    const sentClass = n.sentiment.toLowerCase();
    const isHigh = n.impact === 'HIGH';
    const impactHtml = n.impact !== 'LOW' ?
      `<span class="news-item-impact ${n.impact.toLowerCase()}">${n.impact}</span>` : '';
    const timeStr = n.published ? n.published.split(' ')[1] || n.published : '';

    return `
      <div class="news-item${isHigh ? ' high-impact' : ''}">
        <div class="news-item-title">
          <a href="${n.url}" target="_blank" rel="noopener">${escapeHtml(n.title)}</a>
        </div>
        <div class="news-item-meta">
          <span class="news-sentiment-dot ${sentClass}"></span>
          <span class="news-item-source">${escapeHtml(n.source)}</span>
          <span class="news-item-time">${timeStr}</span>
          ${n.category ? `<span class="news-item-category">${escapeHtml(n.category)}</span>` : ''}
          ${impactHtml}
        </div>
      </div>`;
  }).join('');
}

function escapeHtml(str) {
  const d = document.createElement('div');
  d.textContent = str;
  return d.innerHTML;
}

// News filter buttons
document.querySelectorAll('.news-filter').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.news-filter').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    _newsFilter = btn.dataset.filter;
    renderNewsList();
  });
});

// News refresh button
document.getElementById('newsRefreshBtn')?.addEventListener('click', () => loadNews(true));

// Auto-refresh news every 10 minutes if on news page
setInterval(() => {
  if (_activePage === 'news') loadNews();
}, 600000);

// ══════════════════════════════════════════════════════════════════
// STATS
// ══════════════════════════════════════════════════════════════════
function _currentTradeMode() {
  return (tradingMode || 'paper') === 'live' ? 'live' : 'paper';
}

function _updatePerformanceModeUI(mode) {
  const modeLabel = mode === 'live' ? 'LIVE' : 'PAPER';
  const badge = document.getElementById('performanceModeBadge');
  const recentTitle = document.getElementById('recentTradesTitle');
  const journalTitle = document.getElementById('liveJournalTitle');
  const title = document.getElementById('performancePageTitle');
  const livePanel = document.getElementById('liveJournalPanel');
  const paperPanel = document.getElementById('paperStatsPanel');
  const verified = document.getElementById('tjVerifiedBadge');
  if (badge) badge.textContent = `${modeLabel} MODE`;
  if (recentTitle) recentTitle.textContent = `Recent ${mode === 'live' ? 'Live' : 'Paper'} Trades`;
  if (journalTitle) journalTitle.textContent = 'Live Order Journal';
  if (title) title.textContent = mode === 'live' ? "Trader Journal" : 'Trading Performance';
  if (livePanel) livePanel.style.display = mode === 'live' ? 'block' : 'none';
  if (paperPanel) paperPanel.style.display = mode === 'live' ? 'none' : 'block';
  if (verified) verified.style.display = mode === 'live' ? 'inline-flex' : 'none';
}

function _refreshModeAwareViews() {
  loadPositions();
  loadStats();
  loadEquityCurve();
  loadLiveTradeJournal();
  if (_currentTradeMode() === 'live') loadLiveTraderJournal();
}

function _tjMoney(v, signed = true) {
  const n = Number(v || 0);
  const abs = `₹${Math.abs(n).toFixed(2)}`;
  if (!signed) return abs;
  return `${n >= 0 ? '+' : '-'}${abs}`;
}

function _tjColor(n) {
  n = Number(n || 0);
  return n > 0 ? 'var(--green)' : (n < 0 ? 'var(--red)' : 'var(--text)');
}

function _tjTimeShort(raw) {
  if (!raw) return '--';
  const s = String(raw);
  if (s.includes(' ')) return s.split(' ')[1]?.substring(0, 8) || s;
  if (s.includes('T')) return s.split('T')[1]?.substring(0, 8) || s;
  return s.substring(0, 8);
}

let _tjActiveTab = 'closed';
function tjSwitchTab(name) {
  _tjActiveTab = name || 'closed';
  document.querySelectorAll('.tj-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tjTab === _tjActiveTab);
  });
  ['closed', 'open', 'fills', 'orders'].forEach(key => {
    const panel = document.getElementById(`tjPanel${key.charAt(0).toUpperCase()}${key.slice(1)}`);
    if (panel) panel.classList.toggle('active', key === _tjActiveTab);
  });
}

async function loadLiveTraderJournal() {
  if (_isAuthPauseActive()) return;
  if (_currentTradeMode() !== 'live') return;
  try {
    const res = await fetch('/api/live/journal');
    if (!res.ok) return;
    const data = await res.json();
    if (!data.success) return;
    _updatePerformanceModeUI('live');
    const s = data.summary || {};
    const _s = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
    const _c = (id, val, color) => { const el = document.getElementById(id); if (el) { el.textContent = val; el.style.color = color; } };

    _c('tjRealized', _tjMoney(s.realized_pnl), _tjColor(s.realized_pnl));
    _c('tjUnrealized', _tjMoney(s.unrealized_pnl), _tjColor(s.unrealized_pnl));
    _s('tjBuyValue', _tjMoney(s.buy_value, false));
    _s('tjSellValue', _tjMoney(s.sell_value, false));
    _s('tjWinRate', `${Number(s.win_rate || 0).toFixed(1)}%`);
    _s('tjClosedCount', s.closed_count || 0);
    _s('tjOpenCount', s.open_count || 0);
    _s('tjWins', s.wins || 0);
    _s('tjLosses', s.losses || 0);
    _s('tjFills', s.fills_count || 0);
    _c('tjBest', _tjMoney(s.best_trade), _tjColor(s.best_trade));
    _c('tjWorst', _tjMoney(s.worst_trade), _tjColor(s.worst_trade));
    const asof = document.getElementById('tjAsOf');
    if (asof) asof.textContent = data.as_of ? `Synced ${data.as_of}` : '';

    const closedBody = document.getElementById('tjClosedBody');
    const closed = data.closed_positions || [];
    if (closedBody) {
      closedBody.innerHTML = closed.length ? closed.map((r, i) => {
        const pnl = Number(r.pnl || r.realized_pnl || 0);
        return `<tr>
          <td>${i + 1}</td>
          <td>${r.symbol || '--'}</td>
          <td>${r.option_type || '--'}</td>
          <td>${r.strike || '--'}</td>
          <td>${r.buy_qty || 0}</td>
          <td>${Number(r.buy_avg || 0).toFixed(2)}</td>
          <td>${r.sell_qty || 0}</td>
          <td>${Number(r.sell_avg || 0).toFixed(2)}</td>
          <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(pnl)}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="9" class="oc-empty">No closed positions on Dhan today</td></tr>';
    }

    const openBody = document.getElementById('tjOpenBody');
    const opens = data.open_positions || [];
    if (openBody) {
      openBody.innerHTML = opens.length ? opens.map((r, i) => {
        const upnl = Number(r.unrealized_pnl || 0);
        return `<tr>
          <td>${i + 1}</td>
          <td>${r.symbol || '--'}</td>
          <td>${r.option_type || '--'}</td>
          <td>${r.strike || '--'}</td>
          <td>${r.net_qty || 0}</td>
          <td>${Number(r.buy_avg || 0).toFixed(2)}</td>
          <td>${Number(r.ltp || 0).toFixed(2)}</td>
          <td class="${upnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(upnl)}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="8" class="oc-empty">No open positions on Dhan</td></tr>';
    }

    const fillsBody = document.getElementById('tjFillsBody');
    const fills = data.past_trades || [];
    if (fillsBody) {
      fillsBody.innerHTML = fills.length ? fills.map((r, i) => {
        const side = String(r.side || '').toUpperCase();
        return `<tr>
          <td>${i + 1}</td>
          <td>${_tjTimeShort(r.exchange_time)}</td>
          <td>${r.symbol || '--'}</td>
          <td class="${side === 'BUY' ? 'side-buy' : 'side-sell'}">${side || '--'}</td>
          <td>${r.option_type || '--'}</td>
          <td>${r.strike || '--'}</td>
          <td>${r.qty || 0}</td>
          <td>${Number(r.price || 0).toFixed(2)}</td>
          <td>₹${Number(r.value || 0).toFixed(2)}</td>
          <td title="${r.order_id || ''}">${String(r.order_id || '--').slice(-8)}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="10" class="oc-empty">No past trades in Dhan trade book</td></tr>';
    }

    const ordersBody = document.getElementById('tjOrdersBody');
    const orders = data.orders || [];
    if (ordersBody) {
      ordersBody.innerHTML = orders.length ? orders.map((r, i) => {
        const st = String(r.status || '--').toUpperCase();
        const stClass = st.includes('TRADE') ? 'status-traded'
          : (st.includes('REJECT') || st.includes('CANCEL') ? 'status-rejected' : 'status-pending');
        return `<tr>
          <td>${i + 1}</td>
          <td>${_tjTimeShort(r.time)}</td>
          <td>${r.symbol || '--'}</td>
          <td class="${String(r.side).toUpperCase() === 'BUY' ? 'side-buy' : 'side-sell'}">${r.side || '--'}</td>
          <td>${r.option_type || '--'}</td>
          <td>${r.strike || '--'}</td>
          <td>${r.traded_qty || r.qty || 0}</td>
          <td class="${stClass}">${st}</td>
          <td>${Number(r.avg || 0).toFixed(2)}</td>
          <td title="${r.order_id || ''}">${String(r.order_id || '--').slice(-8)}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="10" class="oc-empty">No orders from Dhan</td></tr>';
    }
    tjSwitchTab(_tjActiveTab);
  } catch (e) {
    if (!_isAuthPauseActive()) console.error('Live trader journal fail:', e);
  }
}

async function loadStats() {
  if (_isAuthPauseActive()) return;
  const mode = _currentTradeMode();
  _updatePerformanceModeUI(mode);
  if (mode === 'live') {
    await loadLiveTraderJournal();
    return;
  }
  try {
    const res = await fetch(`/api/stats?mode=${encodeURIComponent(mode)}`);
    if (!res.ok) return;
    const data = await res.json();
    if (data.error) return;
    _updatePerformanceModeUI(data.mode || mode);
    const t = data.today || {};
    const o = data.overall || {};
    const p = data.performance || {};

    // Helper to set text
    const _s = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
    // Helper to set text + color
    const _c = (id, val, color) => { const el = document.getElementById(id); if (el) { el.textContent = val; el.style.color = color; } };

    // ── Today ──
    _s('todayTrades', t.closed_trades || 0);
    _s('todayWins', t.wins || 0);
    _s('todayLosses', t.losses || 0);
    _s('todayWinRate', `${t.win_rate || 0}%`);
    const tPnl = t.realized_pnl || 0;
    _c('todayPnl', `${tPnl >= 0 ? '+' : ''}₹${tPnl.toFixed(2)}`, tPnl >= 0 ? 'var(--green)' : 'var(--red)');
    const tOpen = t.unrealized_pnl || 0;
    _c('todayOpen', `${tOpen >= 0 ? '+' : ''}₹${tOpen.toFixed(2)}`, tOpen >= 0 ? 'var(--green)' : 'var(--red)');
    const tBest = t.best_trade || 0;
    _c('todayBest', `₹${tBest.toFixed(2)}`, tBest > 0 ? 'var(--green)' : 'var(--muted)');
    const tWorst = t.worst_trade || 0;
    _c('todayWorst', `₹${tWorst.toFixed(2)}`, tWorst < 0 ? 'var(--red)' : 'var(--muted)');

    // ── Overall ──
    _s('overallTrades', o.closed_trades || 0);
    _s('overallWins', o.wins || 0);
    _s('overallLosses', o.losses || 0);
    _s('overallWinRate', `${o.win_rate || 0}%`);
    const oPnl = o.realized_pnl || 0;
    _c('overallPnl', `${oPnl >= 0 ? '+' : ''}₹${oPnl.toFixed(2)}`, oPnl >= 0 ? 'var(--green)' : 'var(--red)');
    const oBest = o.best_trade || 0;
    _c('overallBest', `₹${oBest.toFixed(2)}`, oBest > 0 ? 'var(--green)' : 'var(--muted)');
    const oWorst = o.worst_trade || 0;
    _c('overallWorst', `₹${oWorst.toFixed(2)}`, oWorst < 0 ? 'var(--red)' : 'var(--muted)');
    _s('overallAvgDur', `${(o.avg_duration_mins || 0).toFixed(1)}m`);

    // ── Performance ──
    const pAvgWin = p.avg_win || 0;
    _c('perfAvgWin', `₹${pAvgWin.toFixed(2)}`, pAvgWin > 0 ? 'var(--green)' : 'var(--muted)');
    const pAvgLoss = p.avg_loss || 0;
    _c('perfAvgLoss', `₹${pAvgLoss.toFixed(2)}`, pAvgLoss > 0 ? 'var(--red)' : 'var(--muted)');
    _s('perfFactor', p.profit_factor || '0');
    const pExp = p.expectancy || 0;
    _c('perfExpectancy', `₹${pExp.toFixed(2)}`, pExp >= 0 ? 'var(--green)' : 'var(--red)');
    _s('perfCeTrades', p.ce_trades || 0);
    _s('perfPeTrades', p.pe_trades || 0);
    const pDD = p.max_drawdown || 0;
    _c('perfMaxDD', `₹${pDD.toFixed(2)}`, pDD > 0 ? 'var(--red)' : 'var(--muted)');
    _s('perfStreak', p.max_win_streak || 0);

    // ── Recent Trades Table ──
    const recent = data.recent_trades || [];
    const tbody = document.getElementById('recentTradesBody');
    if (!tbody) return;
    if (!recent.length) {
      const modeLabel = (data.mode || _currentTradeMode()) === 'live' ? 'live' : 'paper';
      tbody.innerHTML = `<tr><td colspan="10" class="oc-empty">No ${modeLabel} trades yet</td></tr>`;
    } else {
      tbody.innerHTML = recent.map((r, i) => {
        const pnl = r.pnl || 0;
        const pnlClass = pnl >= 0 ? 'pnl-pos' : 'pnl-neg';
        const pnlSign = pnl >= 0 ? '+' : '';
        const lot = r.lot_size || 1;
        const time = r.exit_time || r.entry_time || '';
        const timeShort = time ? time.split(' ')[1]?.substring(0, 5) || time.substring(11, 16) || '' : '';
        const dur = r.duration_mins != null ? `${r.duration_mins}m` : '--';
        return `<tr>
          <td>${i + 1}</td>
          <td>${r.symbol || activeSymbol}</td>
          <td>${r.option_type}</td>
          <td>${r.strike}</td>
          <td>${r.entry_ltp?.toFixed(2) || '--'}</td>
          <td>${r.exit_ltp?.toFixed(2) || '--'}</td>
          <td>x${lot}</td>
          <td class="${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</td>
          <td>${dur}</td>
          <td>${timeShort}</td>
        </tr>`;
      }).join('');
    }
  } catch (e) {
    if (!_isAuthPauseActive()) console.error('Stats fail:', e);
  }
}

async function loadLiveTradeJournal() {
  try {
    const res = await fetch('/api/live/trade-journal?limit=30');
    if (!res.ok) return;
    const data = await res.json();
    const rows = data.journal || [];
    const tbody = document.getElementById('liveTradeJournalBody');
    if (!tbody) return;
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="10" class="oc-empty">No live order journal yet</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((row, index) => {
      const status = (row.order_status || '--').toUpperCase();
      const avg = Number(row.avg_traded_price || 0);
      const qty = Number(row.traded_qty || row.quantity || 0);
      const updated = row.updated_at || row.created_at || '';
      const timeShort = updated ? updated.split(' ')[1]?.substring(0, 5) || updated.substring(11, 16) || '' : '--';
      const orderId = row.order_id || row.request_tag || '--';
      return `<tr>
        <td>${index + 1}</td>
        <td>${row.symbol || '--'}</td>
        <td>${row.transaction_type || '--'}</td>
        <td>${row.option_type || '--'}</td>
        <td>${row.strike || '--'}</td>
        <td>${qty || '--'}</td>
        <td>${status}</td>
        <td>${avg > 0 ? `₹${avg.toFixed(2)}` : '--'}</td>
        <td>${orderId}</td>
        <td>${timeShort}</td>
      </tr>`;
    }).join('');
  } catch (e) {
    console.error('Live trade journal fail:', e);
  }
}

// refreshStats click handler is set at bottom of file (includes equity curve)

// Qty +/- buttons
document.getElementById('qtyMinus')?.addEventListener('click', () => {
  const v = parseInt(qtyInput?.value) || 1;
  if (v > 1 && qtyInput) qtyInput.value = v - 1;
});
document.getElementById('qtyPlus')?.addEventListener('click', () => {
  const v = parseInt(qtyInput?.value) || 1;
  if (qtyInput) qtyInput.value = v + 1;
});
if (mmmQtyInput) {
  const savedMmmLots = (() => {
    try { return localStorage.getItem('mmmLotQty'); } catch { return null; }
  })();
  _mmmSetLotQuantity(savedMmmLots || qtyInput?.value || 1);
  mmmQtyInput.addEventListener('input', () => {
    _mmmSetLotQuantity(mmmQtyInput.value);
  });
  mmmQtyInput.addEventListener('blur', () => {
    _mmmSetLotQuantity(mmmQtyInput.value);
  });
}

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
  if (_shouldCaptureOrderNotification(outcome, detail)) {
    _pushHeaderNotification(outcome, detail, price);
  }
  setTimeout(() => t.remove(), 5000);
  setTimeout(() => { loadStats(); loadEquityCurve(); loadLiveTradeJournal(); loadHistory(activeSymbol); }, 1000);
}

function _shouldCaptureOrderNotification(outcome, detail) {
  const norm = String(outcome || '').trim().toUpperCase();
  const text = String(detail || '').trim().toUpperCase();
  if (norm.startsWith('LIVE')) return true;
  if (['PENDING', 'REJECTED', 'CANCELLED', 'FAIL', 'TIMEOUT', 'ENTRY', 'ADD', 'PARTIAL', 'PROFIT', 'LOSS', 'NO POS'].includes(norm)) return true;
  if (norm === 'WAIT') return text.includes('COOLDOWN');
  if (norm === 'BLOCKED') return text.includes('KILL SWITCH') || text.includes('LOCKED') || text.includes('ACTIVE');
  if (norm === 'ERROR') {
    return /ENTRY FAILED|EXIT FAILED|MMM TRADE FAILED|LIVE TRADING UNAVAILABLE|NO VALID .* QUOTE AVAILABLE|ORDER FAILED/i.test(text);
  }
  return false;
}

function _headerNotificationTone(outcome) {
  const norm = String(outcome || '').trim().toUpperCase();
  if (norm.startsWith('LIVE') || ['ENTRY', 'ADD', 'PARTIAL', 'PROFIT'].includes(norm)) return 'good';
  if (['REJECTED', 'CANCELLED', 'FAIL', 'TIMEOUT', 'ERROR', 'BLOCKED', 'LOSS'].includes(norm)) return 'bad';
  return 'neutral';
}

function _escapeHtml(text) {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function _pushHeaderNotification(outcome, detail, price) {
  const normalizedDetail = String(detail || '').trim();
  const normalizedPrice = typeof price === 'number' ? price : Number(price || 0);
  const fullDetail = normalizedPrice > 0 && !normalizedDetail.includes('₹')
    ? `${normalizedDetail} @ ₹${normalizedPrice.toFixed(2)}`
    : normalizedDetail;
  _headerNotifications.unshift({
    id: `${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
    outcome: String(outcome || 'NOTICE').trim(),
    detail: fullDetail,
    tone: _headerNotificationTone(outcome),
    time: _formatIstTime(new Date(), { hour12: true, withSeconds: true }),
  });
  _headerNotifications = _headerNotifications.slice(0, _MAX_HEADER_NOTIFICATIONS);
  if (!_headerNotificationOpen) _headerNotificationUnread += 1;
  _renderHeaderNotifications();
}

function _renderHeaderNotifications() {
  if (!headerNotifyBtn || !headerNotifyPanel || !headerNotifyList || !headerNotifyBadge) return;
  headerNotifyBtn.classList.toggle('is-open', _headerNotificationOpen);
  headerNotifyBtn.setAttribute('aria-expanded', _headerNotificationOpen ? 'true' : 'false');
  headerNotifyPanel.style.display = _headerNotificationOpen ? 'block' : 'none';
  if (_headerNotificationUnread > 0) {
    headerNotifyBadge.style.display = 'inline-block';
    headerNotifyBadge.textContent = String(Math.min(_headerNotificationUnread, 9));
  } else {
    headerNotifyBadge.style.display = 'none';
  }

  if (!_headerNotifications.length) {
    headerNotifyList.innerHTML = '<div class="header-notify-empty">No order notifications yet.</div>';
    return;
  }

  headerNotifyList.innerHTML = _headerNotifications.map(item => `
    <div class="header-notify-item ${item.tone}">
      <div class="header-notify-row">
        <span class="header-notify-outcome">${_escapeHtml(item.outcome)}</span>
        <span class="header-notify-time">${_escapeHtml(item.time)}</span>
      </div>
      <div class="header-notify-detail">${_escapeHtml(item.detail)}</div>
    </div>
  `).join('');
}

function toggleHeaderNotifications(event) {
  event?.stopPropagation?.();
  _headerNotificationOpen = !_headerNotificationOpen;
  if (_headerNotificationOpen) _headerNotificationUnread = 0;
  _renderHeaderNotifications();
}

function clearHeaderNotifications(event) {
  event?.stopPropagation?.();
  _headerNotifications = [];
  _headerNotificationUnread = 0;
  _renderHeaderNotifications();
}

document.addEventListener('click', (event) => {
  if (!_headerNotificationOpen || !headerNotifyWrap) return;
  if (headerNotifyWrap.contains(event.target)) return;
  _headerNotificationOpen = false;
  _renderHeaderNotifications();
});

_renderHeaderNotifications();

// ══════════════════════════════════════════════════════════════════
// BOOT
// ══════════════════════════════════════════════════════════════════
function waitForLibrary(cb, n = 0) {
  if (typeof window.LightweightCharts !== 'undefined') cb();
  else if (n < 50) setTimeout(() => waitForLibrary(cb, n + 1), 100);
  else setStatus('✗ Chart library failed to load');
}

// ── Non-chart boot: runs immediately, no CDN dependency ──
(async () => {
  // Restore saved symbol/TF button highlight
  _syncSymbolButtons(activeSymbol);
  tfButtons.forEach(b => {
    b.classList.toggle('active', parseInt(b.dataset.tf) === activeInterval);
  });

  connectStream(activeSymbol);
  startAutoRefresh();

  loadStats();
  loadLiveTradeJournal();
  loadHistory(activeSymbol);
  loadPositions();
  loadEquityCurve();
  fetchTradingMode();

  // Option chain is always visible in the trade panel — connect it immediately
  loadExpiries(activeSymbol);
  connectOptionStream();
})();

// ── Chart boot: waits for LightweightCharts CDN ──
waitForLibrary(async () => {
  initChart();
  await loadData(activeSymbol);
  await restoreCachedLevels(activeSymbol);
  if (_activePage === 'trade' && (localStorage.getItem('activeTradeTab') || 'scalpx') === 'mmm') {
    switchTradeTab('mmm');
  }
});

// Periodic stats refresh (30s for structural changes; unrealized P&L is live-pushed from WS)
setInterval(() => {
  if (_currentTradeMode() === 'live' && _activePage === 'performance') loadLiveTraderJournal();
  else loadStats();
}, 15 * 1000);

// ══════════════════════════════════════════════════════════════════
// OPTION CHAIN TAB
// ══════════════════════════════════════════════════════════════════

const ocExpirySelect  = document.getElementById('ocExpirySelect');
const ocTableBody     = document.getElementById('ocTableBody');
const ocSpotPrice     = document.getElementById('ocSpotPrice');
const positionsList   = document.getElementById('positionsList');
const posCountBadge   = document.getElementById('posCount');
const totalPnlRow     = document.getElementById('totalPnlRow');
const totalPosPnlEl   = document.getElementById('totalPosPnl');
const mmmPositionsList = document.getElementById('mmmPositionsList');
const mmmPosCountBadge = document.getElementById('mmmPosCount');
const mmmPosModeBadge = document.getElementById('mmmPosMode');
const mmmOpenLegsEl = document.getElementById('mmmOpenLegs');
const mmmNetQtyEl = document.getElementById('mmmNetQty');
const mmmPremiumAtRiskEl = document.getElementById('mmmPremiumAtRisk');
const mmmLiveMtmEl = document.getElementById('mmmLiveMtm');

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
    const todayStr = _todayIstDate(); // YYYY-MM-DD IST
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
    const requestedSymbol = symbol || activeSymbol;
    const focusStrikes = requestedSymbol === _mmmSym
      ? [_mmmResolveSelectedOptionStrike('CE'), _mmmResolveSelectedOptionStrike('PE')]
      : [];
    const res = await fetch(_mmmFocusedOptionChainUrl(requestedSymbol, expiry, focusStrikes));
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    ocData = data;
    ocData._strikeMap = null; // Invalidate — rebuilt on next tick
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

  // Update option strength in levels bar
  updateOptionStrength(data);
}

function updateOptionStrength(data) {
  const strikes = data.strikes || [];
  const spotPrice = data.spot_price || 0;
  if (!strikes.length || !spotPrice) return;

  // Find ATM index
  let atmIdx = 0;
  let minDiff = Infinity;
  strikes.forEach((s, i) => {
    const diff = Math.abs(s.strike - spotPrice);
    if (diff < minDiff) { minDiff = diff; atmIdx = i; }
  });

  // Near-ATM strikes (±5 from ATM)
  const from = Math.max(0, atmIdx - 5);
  const to = Math.min(strikes.length, atmIdx + 6);
  const near = strikes.slice(from, to);

  let ceOi = 0, peOi = 0, ceOiChg = 0, peOiChg = 0;
  let ceVol = 0, peVol = 0, ceIvSum = 0, peIvSum = 0, ivCount = 0;
  near.forEach(s => {
    ceOi += (s.ce_oi || 0);
    peOi += (s.pe_oi || 0);
    ceOiChg += (s.ce_oi_change || 0);
    peOiChg += (s.pe_oi_change || 0);
    ceVol += (s.ce_volume || 0);
    peVol += (s.pe_volume || 0);
    if (s.ce_iv) { ceIvSum += s.ce_iv; ivCount++; }
    if (s.pe_iv) { peIvSum += s.pe_iv; }
  });

  // PCR = PE OI / CE OI
  const pcr = ceOi > 0 ? (peOi / ceOi).toFixed(2) : '--';
  const pcrVal = ceOi > 0 ? peOi / ceOi : 0;

  // IV Skew = avg PE IV - avg CE IV
  const avgCeIv = ivCount > 0 ? ceIvSum / ivCount : 0;
  const avgPeIv = ivCount > 0 ? peIvSum / ivCount : 0;
  const ivSkew = (avgPeIv - avgCeIv).toFixed(1);

  // Flow: who is more active (volume + OI change)
  const ceFlow = ceVol + Math.max(ceOiChg, 0);
  const peFlow = peVol + Math.max(peOiChg, 0);
  const flowBias = ceFlow > peFlow ? 'CALL' : 'PUT';

  // Update DOM — colors indicate market bias:
  // PCR ≥1 = bullish (puts provide support) | <1 = bearish (calls resist)
  // CE OI = resistance overhead (bearish) → RED | PE OI = support below (bullish) → GREEN
  // Dominant side gets bright color, weaker side gets dimmed
  const _oi = (id, val, color) => { const el = document.getElementById(id); if (el) { el.textContent = val; if (color) el.style.color = color; } };
  const pcrColor = pcrVal >= 1.3 ? '#22c55e' : pcrVal >= 1 ? 'var(--green)' : pcrVal >= 0.7 ? '#f59e0b' : 'var(--red)';
  _oi('optPCR', pcr, pcrColor);
  const ceDominant = ceOi > peOi;
  _oi('optCeOI', formatOI(ceOi), ceDominant ? 'var(--red)' : 'rgba(239,68,68,0.4)');
  _oi('optPeOI', formatOI(peOi), !ceDominant ? 'var(--green)' : 'rgba(34,197,94,0.4)');
  _oi('optIVSkew', `${ivSkew}%`, parseFloat(ivSkew) > 0 ? 'var(--red)' : 'var(--green)');
  _oi('optFlow', flowBias, flowBias === 'CALL' ? 'var(--green)' : 'var(--red)');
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

// ══════════════════════════════════════════════════════════════════
// PATTERN ANALYSIS
// ══════════════════════════════════════════════════════════════════
let lastPatternData = null;

async function fetchPatterns(symbol, fresh = false) {
  try {
    const res = await fetch(`/api/patterns?symbol=${symbol}&fresh=${fresh}`);
    if (!res.ok) return null;
    const data = await res.json();
    if (data.status !== 'ok') return null;
    lastPatternData = data;
    renderPatternWidget(data);
    updatePatternBoostInline(data);
    if (_isToggleOn('togPatterns')) applyPatternMarkers(data);
    return data;
  } catch (e) {
    console.error('fetchPatterns fail:', e);
    return null;
  }
}

function renderPatternWidget(data) {
  // Direction badge
  const dirEl = document.getElementById('patDirection');
  if (dirEl) {
    const dir = data.pattern_direction || 'NEUTRAL';
    dirEl.textContent = dir;
    dirEl.className = 'pat-direction-badge ' + (dir === 'BULLISH' ? 'bullish' : dir === 'BEARISH' ? 'bearish' : '');
  }

  // Summary stats
  const _ps = (id, val, color) => { const el = document.getElementById(id); if (el) { el.textContent = val; if (color) el.style.color = color; } };
  const score = data.pattern_score || 0;
  const boost = data.pattern_boost || 0;
  _ps('patScore', score > 0 ? `+${score.toFixed(1)}` : score.toFixed(1), score > 0 ? 'var(--green)' : score < 0 ? 'var(--red)' : 'var(--muted)');
  _ps('patBoost', boost > 0 ? `+${boost.toFixed(1)}` : boost.toFixed(1), boost > 0 ? 'var(--green)' : boost < 0 ? 'var(--red)' : 'var(--muted)');
  _ps('patTotal', data.total_patterns || 0);
  _ps('patHighRel', data.high_reliability_count || 0);

  // Candlestick list
  const cdlList = document.getElementById('patCandlestickList');
  if (cdlList) {
    const patterns = (data.candlestick && data.candlestick.patterns) || [];
    if (!patterns.length) {
      cdlList.innerHTML = '<div class="pat-empty">No candlestick patterns</div>';
    } else {
      cdlList.innerHTML = patterns.map(p => {
        const dir = p.direction || 'NEUTRAL';
        const cls = dir === 'BULLISH' ? 'bullish' : dir === 'BEARISH' ? 'bearish' : 'neutral';
        const arrow = dir === 'BULLISH' ? '▲' : dir === 'BEARISH' ? '▼' : '●';
        const rel = (p.reliability || 'LOW').toUpperCase();
        return `<div class="pat-item ${cls}">
          <span class="pat-item-arrow" style="color:${cls === 'bullish' ? 'var(--green)' : cls === 'bearish' ? 'var(--red)' : 'var(--muted)'}">${arrow}</span>
          <span class="pat-item-name" title="${p.description || p.name}">${p.name}</span>
          <span class="pat-item-rel ${rel.toLowerCase()}">${rel}</span>
        </div>`;
      }).join('');
    }
  }

  // Chart patterns list
  const chartList = document.getElementById('patChartList');
  if (chartList) {
    const patterns = (data.chart_patterns && data.chart_patterns.patterns) || [];
    if (!patterns.length) {
      chartList.innerHTML = '<div class="pat-empty">No chart patterns</div>';
    } else {
      chartList.innerHTML = patterns.map(p => {
        const dir = p.direction || 'NEUTRAL';
        const cls = dir === 'BULLISH' ? 'bullish' : dir === 'BEARISH' ? 'bearish' : 'neutral';
        const arrow = dir === 'BULLISH' ? '▲' : dir === 'BEARISH' ? '▼' : '●';
        const rel = (p.reliability || 'LOW').toUpperCase();
        const vol = p.volume_confirmed ? ' 📊' : '';
        return `<div class="pat-item ${cls}">
          <span class="pat-item-arrow" style="color:${cls === 'bullish' ? 'var(--green)' : cls === 'bearish' ? 'var(--red)' : 'var(--muted)'}">${arrow}</span>
          <span class="pat-item-name" title="${p.description || p.name}">${p.name}${vol}</span>
          <span class="pat-item-rel ${rel.toLowerCase()}">${rel}</span>
        </div>`;
      }).join('');
    }
  }

  // Meta
  const metaEl = document.getElementById('patMeta');
  if (metaEl) {
    metaEl.textContent = data.analyzed_at ? `Analyzed: ${data.analyzed_at} | ${data.candles_analyzed || '?'} candles` : '--';
  }
}

function updatePatternBoostInline(data) {
  const el = document.getElementById('patBoostInline');
  if (!el) return;
  const boost = data.pattern_boost || 0;
  if (boost === 0) {
    el.textContent = '0';
    el.style.color = 'var(--muted)';
  } else {
    el.textContent = (boost > 0 ? '+' : '') + boost.toFixed(1);
    el.style.color = boost > 0 ? 'var(--green)' : 'var(--red)';
  }
}

let patternMarkersSeries = [];
function applyPatternMarkers(data) {
  // Clear old pattern markers
  patternMarkersSeries.forEach(s => { try { chart.removeSeries(s); } catch {} });
  patternMarkersSeries = [];

  if (!candleSeries || !isChartReady) return;
  const annotations = data.annotations || [];
  if (!annotations.length) return;

  // LightweightCharts markers must be set on the candleSeries
  // But we already use setMarkers for entry signal — so we merge
  const existingMarkers = [];
  // Keep existing entry marker if present
  if (lastLevels && lastLevels.direction && lastCandle) {
    const isBuy = lastLevels.direction === 'BUY';
    existingMarkers.push({
      time: lastCandle.time,
      position: isBuy ? 'belowBar' : 'aboveBar',
      color: isBuy ? '#22c55e' : '#ef4444',
      shape: isBuy ? 'arrowUp' : 'arrowDown',
      text: isBuy ? 'CALL' : 'PUT',
    });
  }

  // Add pattern annotations (convert server UTC timestamps to IST)
  const patMarkers = annotations
    .filter(a => a && Number.isFinite(a.time))
    .map(a => ({
      time: a.time + IST_OFFSET,
      position: a.position || 'aboveBar',
      color: a.color || '#c084fc',
      shape: a.shape || 'circle',
      text: a.text || '?',
    }));

  // Merge and sort by time (required by LightweightCharts)
  const allMarkers = [...existingMarkers, ...patMarkers]
    .sort((a, b) => a.time - b.time);

  try {
    candleSeries.setMarkers(allMarkers);
  } catch (e) {
    console.error('setMarkers fail:', e);
  }
}

function clearPatternMarkers() {
  patternMarkersSeries.forEach(s => { try { chart.removeSeries(s); } catch {} });
  patternMarkersSeries = [];
  // Reset to just entry marker
  if (lastLevels && lastLevels.direction && lastCandle && candleSeries) {
    const isBuy = lastLevels.direction === 'BUY';
    try {
      candleSeries.setMarkers([{
        time: lastCandle.time,
        position: isBuy ? 'belowBar' : 'aboveBar',
        color: isBuy ? '#22c55e' : '#ef4444',
        shape: isBuy ? 'arrowUp' : 'arrowDown',
        text: isBuy ? 'CALL' : 'PUT',
      }]);
    } catch {}
  } else if (candleSeries) {
    try { candleSeries.setMarkers([]); } catch {}
  }
}

// Pattern toggle
const togPatterns = document.getElementById('togPatterns');
if (togPatterns) {
  togPatterns.addEventListener('change', () => {
    if (togPatterns.checked && lastPatternData) {
      applyPatternMarkers(lastPatternData);
    } else {
      clearPatternMarkers();
    }
  });
}

// Pattern refresh button
const patRefreshBtn = document.getElementById('patRefreshBtn');
if (patRefreshBtn) {
  patRefreshBtn.addEventListener('click', () => fetchPatterns(activeSymbol, true));
}

// Position box toggle
const togPosition = document.getElementById('togPosition');
if (togPosition) {
  togPosition.addEventListener('change', () => {
    if (togPosition.checked && lastLevels) {
      drawPositionBox(lastLevels);
    } else {
      clearPositionBox();
    }
  });
}

// Window resize — backup redraw for position box
window.addEventListener('resize', () => _schedulePositionBoxRedraw());

// ── Trading Mode ──
async function fetchTradingMode() {
  try {
    const res = await fetch('/api/trading-mode');
    const data = await res.json();
    tradingMode = data.mode || 'paper';
    liveAvailable = data.live_available || false;
    _applyTradingModeUI();
    _refreshModeAwareViews();
  } catch (e) { console.warn('fetchTradingMode:', e); }
}

async function toggleTradingMode(isLive) {
  const mode = isLive ? 'live' : 'paper';
  if (isLive && !liveAvailable) {
    showOutcomeToast('ERROR', 'Live trading unavailable — check server logs', 0);
    document.getElementById('tmtCheckbox').checked = false;
    return;
  }
  // Confirm before enabling live
  if (isLive) {
    const ok = await _showLiveConfirm();
    if (!ok) {
      document.getElementById('tmtCheckbox').checked = false;
      return;
    }
  }
  try {
    const res = await fetch('/api/trading-mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode })
    });
    const data = await res.json();
    if (res.ok) {
      tradingMode = data.mode;
      _applyTradingModeUI();
      _refreshModeAwareViews();
      showOutcomeToast(mode === 'live' ? 'LIVE' : 'PAPER', data.message, 0);
      if (mode === 'live') fetchLiveFunds();
    } else {
      showOutcomeToast('ERROR', data.detail || 'Failed', 0);
      document.getElementById('tmtCheckbox').checked = false;
    }
  } catch (e) {
    console.error('toggleTradingMode:', e);
    document.getElementById('tmtCheckbox').checked = false;
  }
}

function _applyTradingModeUI() {
  const toggle = document.getElementById('tradingModeToggle');
  const label = document.getElementById('tmtLabel');
  const cb = document.getElementById('tmtCheckbox');
  const appEl = document.querySelector('.app-shell') || document.querySelector('.app');
  const obPanel = document.getElementById('orderBookPanel');
  const mmmMode = document.getElementById('mmmPosMode');
  if (!toggle) return;
  if (tradingMode === 'live') {
    toggle.classList.add('live-active');
    label.textContent = 'LIVE';
    cb.checked = true;
    appEl?.classList.add('live-mode');
    if (obPanel) obPanel.style.display = '';
    if (mmmMode) {
      mmmMode.textContent = 'LIVE';
      mmmMode.className = 'mmm-pos-mode live';
    }
  } else {
    toggle.classList.remove('live-active');
    label.textContent = 'PAPER';
    cb.checked = false;
    appEl?.classList.remove('live-mode');
    if (obPanel) obPanel.style.display = 'none';
    if (mmmMode) {
      mmmMode.textContent = 'PAPER';
      mmmMode.className = 'mmm-pos-mode paper';
    }
  }
}

// ══════════════════════════════════════════════════════════════════
// TOP-LEVEL PAGE NAVIGATION
// ══════════════════════════════════════════════════════════════════
function activatePage(pageName, skipStorage = false) {
  _activePage = pageName;
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.app-page').forEach(p => p.classList.remove('active'));

  const navBtn = document.querySelector(`.nav-btn[data-page="${pageName}"]`);
  if (navBtn) navBtn.classList.add('active');

  const target = document.getElementById(`page-${pageName}`);
  if (target) target.classList.add('active');

  const headerTradeTabs = document.getElementById('headerTradeTabs');
  if (headerTradeTabs) headerTradeTabs.classList.toggle('visible', pageName === 'trade');

  if (!skipStorage) localStorage.setItem('activePage', pageName);

  // Lazy-load page content when first navigated to
  if (pageName === 'oi') {
    _oiLoadedOnce = true;
    loadOiHeatmap();
  }
  if (pageName === 'news') loadNews();
  if (pageName === 'patterns') fetchPatterns(activeSymbol, true);
  if (pageName === 'history') loadHistory(activeSymbol);
  if (pageName === 'performance') {
    if (_currentTradeMode() === 'live') loadLiveTraderJournal();
    else { loadStats(); loadLiveTradeJournal(); }
    loadEquityCurve();
  }
}

function switchMLTab(tabName) {
  document.querySelectorAll('.ml-tab-btn').forEach(b => b.classList.toggle('active', b.dataset.mltab === tabName));
  document.getElementById('mltab-model').style.display   = tabName === 'model'   ? '' : 'none';
  document.getElementById('mltab-backtest').style.display = tabName === 'backtest' ? '' : 'none';
}

document.querySelectorAll('.nav-btn').forEach(btn => {
  btn.addEventListener('click', () => activatePage(btn.dataset.page));
});

// Collapsible sidebar — expose toggleNav for the logo button
let _toggleNav;
(function () {
  const shell = document.querySelector('.app-shell');
  const collapseBtn = document.getElementById('navCollapseBtn');
  if (!shell) return;
  if (localStorage.getItem('navCollapsed') === '1') shell.classList.add('nav-collapsed');
  _toggleNav = function () {
    const collapsed = shell.classList.toggle('nav-collapsed');
    localStorage.setItem('navCollapsed', collapsed ? '1' : '0');
  };
  if (collapseBtn) collapseBtn.addEventListener('click', _toggleNav);
})();
function toggleNav() { if (_toggleNav) _toggleNav(); }

function _showLiveConfirm() {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'live-confirm-overlay';
    overlay.innerHTML = `
      <div class="live-confirm-box">
        <h3>⚠️ Switch to LIVE Trading?</h3>
        <p>Real money orders will be placed on your Dhan account.<br>
        Ensure you have sufficient margin. This cannot be undone automatically.</p>
        <div class="lcb-btns">
          <button class="lcb-cancel" onclick="this.closest('.live-confirm-overlay').remove()">Cancel</button>
          <button class="lcb-confirm" id="lcbConfirmBtn">Yes, Go LIVE</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    overlay.querySelector('.lcb-cancel').onclick = () => { overlay.remove(); resolve(false); };
    overlay.querySelector('#lcbConfirmBtn').onclick = () => { overlay.remove(); resolve(true); };
  });
}

async function fetchLiveFunds() {
  const el = document.getElementById('tmtFunds');
  if (!el) return;
  try {
    const res = await fetch('/api/live/funds');
    const data = await res.json();
    if (data.success) {
      const bal = data.available_balance || 0;
      el.textContent = `₹${bal.toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
      el.classList.add('loaded');
    } else {
      el.textContent = data.error ? '⚠️' : '';
    }
  } catch (e) { el.textContent = ''; }
}

// ── Order Book Helpers ──
function _addToOrderBook(data) {
  const entry = {
    order_id: data.order_id || 'N/A',
    order_status: data.order_status || 'UNKNOWN',
    transaction_type: data.transaction_type || 'BUY',
    avg_traded_price: data.avg_traded_price || 0,
    traded_qty: data.traded_qty || 0,
    message: data.message || '',
    option_type: data.option_type || '',
    strike: data.strike || '',
    time: _formatIstTime(new Date(), { hour12: false, withSeconds: true }),
  };
  // Update existing entry if same order_id, otherwise prepend
  const idx = _liveOrderBook.findIndex(o => o.order_id === entry.order_id && entry.order_id !== 'N/A');
  if (idx >= 0) { _liveOrderBook[idx] = { ..._liveOrderBook[idx], ...entry }; }
  else { _liveOrderBook.unshift(entry); }
  if (_liveOrderBook.length > 50) _liveOrderBook.length = 50;
  _renderOrderBook();
}

function _renderOrderBook() {
  const container = document.getElementById('liveOrderBookBody');
  if (!container) return;
  if (!_liveOrderBook.length) {
    container.innerHTML = '<tr><td colspan="5" style="text-align:center;opacity:.5">No orders yet</td></tr>';
    return;
  }
  container.innerHTML = _liveOrderBook.map(o => {
    const statusClass = o.order_status === 'TRADED' ? 'ob-traded' :
                        o.order_status === 'REJECTED' ? 'ob-rejected' :
                        o.order_status === 'PENDING' || o.order_status === 'TRANSIT' ? 'ob-pending' :
                        o.order_status === 'TIMEOUT' ? 'ob-timeout' : '';
    const typeClass = o.transaction_type === 'BUY' ? 'ob-buy' : 'ob-sell';
    const sideLabel = o.option_type && o.strike
      ? `${o.transaction_type} ${o.option_type} ${o.strike}`
      : o.transaction_type;
    const statusTitle = o.message ? `title="${o.message.replace(/"/g, '&quot;')}"` : '';
    const statusLabel = o.order_status === 'REJECTED' && o.message
      ? `REJECTED ⓘ`
      : o.order_status;
    return `<tr class="${statusClass}">
      <td>${o.time}</td>
      <td class="${typeClass}">${sideLabel}</td>
      <td>${o.avg_traded_price > 0 ? '₹' + o.avg_traded_price.toFixed(2) : '—'}</td>
      <td class="ob-status" ${statusTitle}>${statusLabel}</td>
      <td title="${o.order_id}">${o.order_id ? o.order_id.toString().slice(-6) : '—'}</td>
    </tr>`;
  }).join('');
}

async function fetchLiveOrderBook() {
  try {
    const res = await fetch('/api/live/orders');
    if (!res.ok) return;
    const data = await res.json();
    if (data.success && data.orders && data.orders.length) {
      _liveOrderBook = data.orders.map(o => ({
        order_id: o.orderId || o.order_id || 'N/A',
        order_status: o.orderStatus || o.order_status || 'UNKNOWN',
        transaction_type: o.transactionType || o.transaction_type || '',
        avg_traded_price: parseFloat(o.averageTradedPrice || o.avg_traded_price || 0),
        traded_qty: parseInt(o.tradedQuantity || o.traded_qty || 0),
        message: o.omsErrorDescription || o.rejectedReason || '',
        time: o.createTime ? _formatIstTime(o.createTime, { hour12: false, withSeconds: true }) : '--:--',
      }));
      _renderOrderBook();
    }
  } catch (e) { console.warn('fetchLiveOrderBook:', e); }
}

async function _pollOrderStatus(orderId, optionType, strike, qty, totalLots, securityId, symbol, attachDefaultSl = false) {
  // Poll every 2s up to 15 times (30s total) for PENDING/TRANSIT orders
  for (let i = 0; i < 15; i++) {
    await new Promise(r => setTimeout(r, 2000));
    try {
      const res = await fetch(`/api/live/order-status/${orderId}`);
      if (!res.ok) continue;
      const data = await res.json();
      const st = data.order_status;
      console.log(`[POLL #${i+1}] order=${orderId} status=${st} price=${data.avg_traded_price}`);

      if (st === 'TRADED') {
        alertSoundEntry();
        const fillPrice = data.avg_traded_price || 0;
        showOutcomeToast('LIVE ✅', `TRADED: ${optionType} ${strike} x${qty} @ ₹${fillPrice.toFixed(2)}`, fillPrice);
        // Update order book entry
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) { existing.order_status = 'TRADED'; existing.avg_traded_price = fillPrice; }
        _renderOrderBook();
        // Tell backend to create the position in DB (backend returned PENDING earlier, so no position exists yet)
        try {
          const confirmRes = await fetch('/api/live/confirm-fill', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              order_id: orderId,
              security_id: String(securityId),
              symbol: symbol || activeSymbol,
              option_type: optionType,
              strike: strike,
              fill_price: fillPrice,
              traded_qty: data.traded_qty || totalLots,
              lot_size_per_lot: totalLots > 0 && qty > 0 ? Math.round(totalLots / qty) : 0,
              exchange_segment: (activeSymbol === 'SENSEX') ? 'BSE_FNO' : 'NSE_FNO',
            })
          });
          if (attachDefaultSl && confirmRes.ok) {
            const confirmData = await confirmRes.json().catch(() => ({}));
            if (confirmData.position_id) {
              await _attachDefaultPositionSl(confirmData.position_id, optionType, fillPrice, strike);
            }
          }
        } catch (ce) { console.warn('confirm-fill error:', ce); }
        fetchLiveFunds();
        await loadPositions();
        if (ocData) renderOptionChain(ocData);
        return;
      } else if (st === 'REJECTED') {
        const reason = data.message || 'Order rejected by exchange';
        showOutcomeToast('REJECTED', `${optionType} ${strike} | ${reason}`, 0);
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) { existing.order_status = 'REJECTED'; existing.message = reason; }
        _renderOrderBook();
        return;
      } else if (st === 'CANCELLED') {
        showOutcomeToast('CANCELLED', `${optionType} ${strike} | Order cancelled`, 0);
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) existing.order_status = 'CANCELLED';
        _renderOrderBook();
        return;
      }
      // PENDING / TRANSIT / other — keep polling
      if (st === 'TRANSIT') {
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing && existing.order_status !== 'TRADED') { existing.order_status = 'TRANSIT'; _renderOrderBook(); }
      }
    } catch (e) {
      console.warn('Poll error:', e);
    }
  }
  // Gave up after 30s — mark order book entry
  const existing = _liveOrderBook.find(o => o.order_id === orderId);
  if (existing && !['TRADED','REJECTED','CANCELLED'].includes(existing.order_status)) {
    existing.order_status = 'TIMEOUT';
    existing.message = 'Status unknown after 30s — verify on Dhan portal';
    _renderOrderBook();
  }
  showOutcomeToast('TIMEOUT', `Order ${orderId} — check Dhan portal`, 0);
}

// ── Enter / Exit Position ──
async function enterPosition(optionType, strike, ltp, securityId, lotSizePerLot, quantityLots = null, orderOptions = null) {
  try {
    const qty = quantityLots == null ? _sanitizeLotQuantity(qtyInput?.value) : _sanitizeLotQuantity(quantityLots);
    const totalLots = (lotSizePerLot || 1) * qty;
    const requestedOrderType = String(orderOptions?.orderType || 'MARKET').toUpperCase();
    const requestedPrice = requestedOrderType === 'LIMIT' ? Number(orderOptions?.price || ltp || 0) : 0;
    // Every entry gets the default protective stop; the caller can only opt out
    // explicitly. Positions must never sit unprotected because they were opened
    // from the option chain instead of the MMM page.
    const attachDefaultSl = orderOptions?.attachDefaultSl !== false;
    console.log(`[enterPosition] mode=${tradingMode} | ${optionType} ${strike} @ ${ltp} | secId=${securityId} | lots=${totalLots}`);

    // ── Double-click guard (3s cooldown) ──
    const now = Date.now();
    if (now - _lastOrderTime < 3000) {
      showOutcomeToast('WAIT', 'Cooldown — wait 3s between orders', 0);
      return null;
    }
    _lastOrderTime = now;

    // ── LIVE MODE — place real order, poll for TRADED/REJECTED ──
    if (tradingMode === 'live') {
      const exchSeg = (activeSymbol === 'SENSEX') ? 'BSE_FNO' : 'NSE_FNO';
      if (requestedOrderType === 'LIMIT' && !(requestedPrice > 0)) {
        showOutcomeToast('ERROR', `No valid ${optionType} quote available for a limit order`, 0);
        return null;
      }
      console.log(`[LIVE ORDER] ${exchSeg} | ${requestedOrderType} | ${optionType} ${strike} x${totalLots}`);
      showOutcomeToast(
        'PENDING',
        `Placing LIVE ${requestedOrderType} order: ${optionType} ${strike} x${qty}${requestedOrderType === 'LIMIT' ? ` @ ₹${requestedPrice.toFixed(2)}` : ''}...`,
        0
      );

      const res = await fetch('/api/live/place-order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          security_id: String(securityId),
          exchange_segment: exchSeg,
          transaction_type: 'BUY',
          quantity: totalLots,
          order_type: requestedOrderType,
          product_type: 'INTRA',
          price: requestedPrice,
          symbol: activeSymbol,
          option_type: optionType,
          strike: strike,
          lot_size_per_lot: lotSizePerLot || 0,
          tag: `dash_${optionType}_${strike}`
        })
      });

      if (!res.ok) {
        if (res.status === 403) {
          const err = await res.json();
          alertSoundKillSwitch();
          showOutcomeToast('BLOCKED', err.detail || 'Kill switch active', 0);
          return null;
        }
        const err = await res.json().catch(() => ({}));
        showOutcomeToast('ERROR', err.detail || `Order failed (${res.status})`, 0);
        return null;
      }

      const data = await res.json();
      console.log('[LIVE ORDER RESULT]', data);

      if (data.order_status === 'TRADED') {
        // Order filled — position created with actual fill price
        alertSoundEntry();
        const fillPrice = data.avg_traded_price || ltp;
        showOutcomeToast('LIVE ✅', `TRADED: ${optionType} ${strike} x${qty} @ ₹${fillPrice.toFixed(2)} | Order: ${data.order_id}`, fillPrice);
        fetchLiveFunds();
        _addToOrderBook({ ...data, option_type: optionType, strike });
        if (attachDefaultSl && data.position_id) {
          await _attachDefaultPositionSl(data.position_id, optionType, fillPrice, strike);
        }
      } else if (data.order_status === 'CANCELLED') {
        const reason = data.message || 'Limit price did not fill and the order was cancelled';
        showOutcomeToast('CANCELLED', `${optionType} ${strike} | ${reason}`, 0);
        _addToOrderBook({ ...data, option_type: optionType, strike, message: reason });
        return null;
      } else if (data.order_status === 'REJECTED') {
        const reason = data.message || 'Order rejected by exchange';
        showOutcomeToast('REJECTED', `${optionType} ${strike} | ${reason}`, 0);
        _addToOrderBook({ ...data, option_type: optionType, strike, message: reason });
        return null;
      } else if (data.order_status === 'PENDING' || data.order_status === 'TRANSIT') {
        // Still pending/in-transit after 5s — start frontend polling
        showOutcomeToast('PENDING', `Order pending: ${data.order_id} — polling...`, 0);
        _addToOrderBook({ ...data, option_type: optionType, strike });
        _pollOrderStatus(data.order_id, optionType, strike, qty, totalLots, securityId, activeSymbol, attachDefaultSl);
        return data;
      } else if (data.order_status === 'FAILED') {
        showOutcomeToast('FAIL', data.error || 'Order placement failed', 0);
        return null;
      } else {
        showOutcomeToast('FAIL', data.error || data.message || 'Unknown order status', 0);
        return null;
      }

      await loadPositions();
      if (ocData) renderOptionChain(ocData);
      return data;
    }

    // ── PAPER MODE — existing paper tracking ──
    const res = await fetch('/api/enter-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        symbol: activeSymbol,
        option_type: optionType,
        strike: strike,
        entry_ltp: ltp,
        security_id: securityId,
        lot_size: totalLots,
        num_lots: qty
      })
    });
    if (!res.ok) {
      if (res.status === 403) {
        const err = await res.json();
        alertSoundKillSwitch();
        showOutcomeToast('BLOCKED', err.detail || 'Kill switch active', 0);
        return null;
      }
      throw new Error(res.status);
    }
    const data = await res.json();
    alertSoundEntry();
    showOutcomeToast('ENTRY', `${optionType} ${strike} x${qty} lot${qty>1?'s':''} | ₹${(ltp * totalLots).toFixed(2)}`, ltp);
    if (attachDefaultSl && data.id) {
      await _attachDefaultPositionSl(data.id, optionType, ltp, strike);
    }
    await loadPositions();
    if (ocData) renderOptionChain(ocData);
    return data;
  } catch (e) {
    console.error('enterPosition fail:', e);
    showOutcomeToast('ERROR', `Entry failed: ${e.message || e}`, 0);
    return null;
  }
}

async function addToPosition(posId) {
  const pos = activePositions[posId];
  if (!pos) return;
  try {
    const qty = parseInt(qtyInput?.value) || 1;
    const res = await fetch('/api/add-to-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position_id: posId, add_qty: qty })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    showOutcomeToast('ADD', `${pos.option_type} ${pos.strike} +${qty} lot${qty>1?'s':''} | Avg ₹${data.entry_ltp}`, data.current_ltp);
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('addToPosition fail:', e);
  }
}

async function exitPosition(posId, quantityLots = null, orderOptions = null) {
  try {
    const pos = activePositions[posId];
    if (!pos) return;
    const liveLtp = pos.current_ltp || null;
    const qty = quantityLots == null ? _sanitizeLotQuantity(qtyInput?.value) : _sanitizeLotQuantity(quantityLots);
    const totalLots = pos.num_lots || 1;
    const requestedOrderType = String(orderOptions?.orderType || 'MARKET').toUpperCase();
    const requestedPrice = requestedOrderType === 'LIMIT' ? Number(orderOptions?.price || liveLtp || 0) : 0;
    // exit_qty: 0 = exit all, else partial
    const exitQty = qty >= totalLots ? 0 : qty;

    // ── LIVE MODE — place sell order via dedicated exit endpoint ──
    if (tradingMode === 'live' && pos.security_id) {
      const exchSeg = (pos.symbol === 'SENSEX') ? 'BSE_FNO' : 'NSE_FNO';
      if (requestedOrderType === 'LIMIT' && !(requestedPrice > 0)) {
        showOutcomeToast('ERROR', `No valid ${pos.option_type} quote available for a limit exit`, 0);
        return;
      }
      showOutcomeToast(
        'PENDING',
        `Placing LIVE ${requestedOrderType} SELL: ${pos.option_type} ${pos.strike}${requestedOrderType === 'LIMIT' ? ` @ ₹${requestedPrice.toFixed(2)}` : ''}...`,
        0
      );

      const res = await fetch('/api/live/exit-order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          position_id: posId,
          security_id: String(pos.security_id),
          exchange_segment: exchSeg,
          quantity: pos.lot_size || totalLots,
          symbol: pos.symbol || activeSymbol,
          option_type: pos.option_type || 'CE',
          strike: pos.strike || 0,
          exit_qty: exitQty,
          order_type: requestedOrderType,
          price: requestedPrice
        })
      });

      if (res.ok) {
        const data = await res.json();
        console.log('[LIVE EXIT RESULT]', data);
        if (data.success && data.order_status === 'TRADED') {
          const pnl = data.pnl || 0;
          const pnlSign = pnl >= 0 ? '+' : '';
          _addToOrderBook({ order_id: data.order_id, order_status: 'TRADED', transaction_type: 'SELL',
            avg_traded_price: data.exit_price, traded_qty: data.exited_lots });
          if (data.partial) {
            showOutcomeToast('PARTIAL', `LIVE exited ${data.exited_lots} lot${data.exited_lots>1?'s':''} @ ₹${data.exit_price} | Booked: ${pnlSign}₹${pnl.toFixed(2)} | ${data.num_lots} left`, data.exit_price || 0);
          } else {
            showOutcomeToast(
              pnl >= 0 ? 'PROFIT' : 'LOSS',
              `LIVE Exit ALL @ ₹${data.exit_price} | P&L: ${pnlSign}₹${pnl.toFixed(2)}`,
              data.exit_price || 0
            );
          }
          fetchLiveFunds();
          loadPositions();
          if (ocData) renderOptionChain(ocData);
          return;
        } else if (data.order_status === 'CANCELLED') {
          showOutcomeToast('CANCELLED', data.message || 'Limit exit did not fill and was cancelled', 0);
          _addToOrderBook({ order_id: data.order_id, order_status: 'CANCELLED', transaction_type: 'SELL', message: data.message || '' });
          return;
        } else {
          showOutcomeToast('FAIL', data.error || `SELL order ${data.order_status || 'failed'}`, 0);
          // Don't fall through to paper exit — live exit failed
          return;
        }
      } else {
        const err = await res.json().catch(() => ({}));
        showOutcomeToast('ERROR', err.detail || `Exit failed (${res.status})`, 0);
        return;
      }
    }

    // ── Paper exit (always runs — keeps local DB in sync) ──
    const res = await fetch('/api/exit-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position_id: posId, exit_ltp: liveLtp, exit_qty: exitQty })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    const pnl = data.pnl || 0;
    const pnlSign = pnl >= 0 ? '+' : '';
    if (data.partial) {
      showOutcomeToast('PARTIAL', `Exited ${data.exited_lots} lot${data.exited_lots>1?'s':''} | Booked: ${pnlSign}₹${pnl.toFixed(2)} | ${data.num_lots} left`, data.exit_price || 0);
    } else {
      showOutcomeToast(
        pnl >= 0 ? 'PROFIT' : 'LOSS',
        `Exited ALL | P&L: ${pnlSign}₹${pnl.toFixed(2)}`,
        data.exit_price || 0
      );
    }
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('exitPosition fail:', e);
  }
}

// ── Get freshest LTP for a position (DOM > in-memory > null) ──
function _getFreshestLtp(pos) {
  // Try reading from option chain DOM cell (updated on every WS tick)
  if (pos.security_id) {
    const cell = document.querySelector(`td[data-secid="${pos.security_id}"]`);
    if (cell) {
      const ltpSpan = cell.querySelector('.oc-ltp');
      const domLtp = parseFloat(ltpSpan?.textContent);
      if (domLtp && domLtp > 0) return domLtp;
    }
  }
  // Fallback to in-memory position cache
  return pos.current_ltp || null;
}

function _positionFieldId(prefix, field, posId) {
  const base = prefix || 'pos';
  if (field === 'lot') return `${base}Lot_${posId}`;
  if (field === 'sl') return `${base}SL_${posId}`;
  return `${base}Tgt_${posId}`;
}

function _positionPanelQty(posId, prefix = 'pos') {
  const el = document.getElementById(_positionFieldId(prefix, 'lot', posId));
  return el ? parseInt(el.textContent) || 1 : 1;
}

function _formatPositionMoney(value, withSign = false) {
  const amount = Number(value || 0);
  const sign = withSign && amount >= 0 ? '+' : '';
  return `${sign}₹${amount.toFixed(2)}`;
}

function _renderScalpxPositions(positions) {
  if (!positionsList || !posCountBadge || !totalPnlRow || !totalPosPnlEl) return;

  posCountBadge.textContent = positions.length;

  if (!positions.length) {
    positionsList.innerHTML = '<div class="positions-empty">No active positions</div>';
    totalPnlRow.style.display = 'none';
    return;
  }

  let totalPnl = 0;
  positionsList.innerHTML = positions.map(p => {
    const lots = Number(p.num_lots) || 1;
    const pnl = Number(p.pnl) || 0;
    totalPnl += pnl;
    const pnlClass = pnl >= 0 ? 'profit' : 'loss';
    const pnlSign = pnl >= 0 ? '+' : '';
    const curLtp = Number(p.current_ltp) || Number(p.entry_ltp) || 0;
    const lotQty = _positionPanelQty(p.id, 'pos');
    const risk = _positionRiskCache[p.id] || {};
    const slVal = _mmmEffectiveRiskSl(risk);
    const tgtVal = Number(risk.target || 0);
    return `<div class="pos-row" data-posid="${p.id}">
      <div class="pos-info-line">
        <span class="pos-type ${p.option_type.toLowerCase()}">${p.option_type} ${p.strike} x${lots}</span>
        <span>${Number(p.entry_ltp).toFixed(2)}</span>
        <span>${curLtp.toFixed(2)}</span>
        <span class="pos-pnl ${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</span>
      </div>
      <div class="pos-risk-line">
        <input type="number" class="pos-risk-input" id="${_positionFieldId('pos', 'sl', p.id)}" placeholder="SL" step="0.5" title="Stop Loss price" value="${slVal > 0 ? slVal : ''}" />
        <input type="number" class="pos-risk-input" id="${_positionFieldId('pos', 'target', p.id)}" placeholder="Target" step="0.5" title="Target price" value="${tgtVal > 0 ? tgtVal : ''}" />
        <button class="pos-risk-btn" onclick="setPositionRisk(${p.id}, 'pos')" title="Set SL/Target for auto-exit">🛡️</button>
      </div>
      <div class="pos-controls-line">
        <div class="pos-lot-ctrl">
          <button class="pos-lot-btn" onclick="posLotAdj(${p.id},-1,'pos')">−</button>
          <span class="pos-lot-val" id="${_positionFieldId('pos', 'lot', p.id)}">${lotQty}</span>
          <button class="pos-lot-btn" onclick="posLotAdj(${p.id},1,'pos')">+</button>
        </div>
        <button class="pos-buy-btn" onclick="posBuy(${p.id}, 'pos')">BUY</button>
        <button class="pos-exit-btn" onclick="posExit(${p.id}, 'pos')">EXIT</button>
        <button class="pos-exitall-btn" onclick="posExitAll(${p.id})">EXIT ALL</button>
      </div>
    </div>`;
  }).join('');

  totalPnlRow.style.display = 'flex';
  totalPosPnlEl.textContent = `${totalPnl >= 0 ? '+' : ''}₹${totalPnl.toFixed(2)}`;
  totalPosPnlEl.className = `positions-total-val ${totalPnl >= 0 ? 'profit' : 'loss'}`;
}

function _renderMmmPositions(positions) {
  if (mmmPosModeBadge) {
    mmmPosModeBadge.textContent = tradingMode === 'live' ? 'LIVE' : 'PAPER';
    mmmPosModeBadge.className = `mmm-pos-mode ${tradingMode === 'live' ? 'live' : 'paper'}`;
  }
  if (mmmPosCountBadge) mmmPosCountBadge.textContent = positions.length;

  const openLegs = positions.length;
  const netQty = positions.reduce((sum, pos) => sum + (Number(pos.lot_size) || 1), 0);
  const premiumAtRisk = positions.reduce((sum, pos) => sum + ((Number(pos.entry_ltp) || 0) * (Number(pos.lot_size) || 1)), 0);
  const liveMtm = positions.reduce((sum, pos) => sum + (Number(pos.pnl) || 0), 0);

  if (mmmOpenLegsEl) mmmOpenLegsEl.textContent = String(openLegs);
  if (mmmNetQtyEl) mmmNetQtyEl.textContent = String(netQty);
  if (mmmPremiumAtRiskEl) mmmPremiumAtRiskEl.textContent = _formatPositionMoney(premiumAtRisk);
  if (mmmLiveMtmEl) {
    mmmLiveMtmEl.textContent = _formatPositionMoney(liveMtm, true);
    mmmLiveMtmEl.className = `mmm-book-stat-value ${liveMtm >= 0 ? 'profit' : 'loss'}`;
  }

  if (!mmmPositionsList) return;
  if (!positions.length) {
    mmmPositionsList.innerHTML = `<div class="mmm-positions-empty">No open positions for ${_mmmSym}</div>`;
    return;
  }

  mmmPositionsList.innerHTML = positions.map(p => {
    const entry = Number(p.entry_ltp) || 0;
    const curLtp = Number(p.current_ltp) || entry;
    const qty = Number(p.lot_size) || 1;
    const lots = Number(p.num_lots) || 1;
    const pnl = Number(p.pnl) || 0;
    const premium = entry * qty;
    const entryTime = p.entry_time ? _formatIstTime(p.entry_time, { hour12: true, withSeconds: false }) : '--';
    const lotQty = _positionPanelQty(p.id, 'mmmPos');
    const pnlClass = pnl >= 0 ? 'profit' : 'loss';
    const lotsLabel = `${lots} lot${lots > 1 ? 's' : ''}`;
    const risk = _positionRiskCache[p.id] || {};
    const slVal = _mmmEffectiveRiskSl(risk);
    const tgtVal = Number(risk.target || 0);
    return `<article class="mmm-pos-card" data-posid="${p.id}">
      <div class="mmm-pos-top">
        <div class="mmm-pos-title-wrap">
          <div class="mmm-pos-title-line">
            <span class="mmm-pos-type ${p.option_type.toLowerCase()}">${p.option_type}</span>
            <strong class="mmm-pos-symbol">${p.symbol} ${p.strike}</strong>
          </div>
          <div class="mmm-pos-meta">Pos #${p.id} · ${lotsLabel} · Qty ${qty} · Opened ${entryTime}</div>
        </div>
        <div class="mmm-pos-mtm ${pnlClass}">
          <strong>${_formatPositionMoney(pnl, true)}</strong>
          <span>Live MTM</span>
        </div>
      </div>
      <div class="mmm-pos-metrics">
        <div class="mmm-pos-metric"><span>Avg</span><strong>${entry.toFixed(2)}</strong></div>
        <div class="mmm-pos-metric"><span>LTP</span><strong>${curLtp.toFixed(2)}</strong></div>
        <div class="mmm-pos-metric"><span>Qty</span><strong>${qty}</strong></div>
        <div class="mmm-pos-metric"><span>Premium</span><strong>${_formatPositionMoney(premium)}</strong></div>
      </div>
      <div class="mmm-pos-risk-row">
        <input type="number" class="pos-risk-input" id="${_positionFieldId('mmmPos', 'sl', p.id)}" placeholder="SL" step="0.5" title="Stop Loss price" value="${slVal > 0 ? slVal : ''}" />
        <input type="number" class="pos-risk-input" id="${_positionFieldId('mmmPos', 'target', p.id)}" placeholder="Target" step="0.5" title="Target price" value="${tgtVal > 0 ? tgtVal : ''}" />
        <button class="pos-risk-btn" onclick="setPositionRisk(${p.id}, 'mmmPos')" title="Set SL/Target for auto-exit">🛡️</button>
      </div>
      <div class="mmm-pos-actions">
        <div class="pos-lot-ctrl mmm-pos-stepper">
          <button class="pos-lot-btn" onclick="posLotAdj(${p.id},-1,'mmmPos')">−</button>
          <span class="pos-lot-val" id="${_positionFieldId('mmmPos', 'lot', p.id)}">${lotQty}</span>
          <button class="pos-lot-btn" onclick="posLotAdj(${p.id},1,'mmmPos')">+</button>
        </div>
        <button class="pos-buy-btn" onclick="posBuy(${p.id}, 'mmmPos')">ADD</button>
        <button class="pos-exit-btn" onclick="posExit(${p.id}, 'mmmPos')">EXIT</button>
        <button class="pos-exitall-btn" onclick="posExitAll(${p.id})">EXIT ALL</button>
      </div>
    </article>`;
  }).join('');
}

function _renderPositionsPanels(positions) {
  const openPositions = (positions || []).filter(p => p.status === 'OPEN').sort((a, b) => a.id - b.id);
  _renderScalpxPositions(openPositions);
  _renderMmmPositions(openPositions);

  const todayStr = _todayIstDate();
  let todayUnreal = 0;
  for (const pos of openPositions) {
    const pnl = Number(pos.pnl) || 0;
    if (pos.entry_time && pos.entry_time.slice(0, 10) === todayStr) {
      todayUnreal += pnl;
    }
  }
  const todayOpenEl = document.getElementById('todayOpen');
  if (todayOpenEl) {
    todayOpenEl.textContent = `${todayUnreal >= 0 ? '+' : ''}₹${todayUnreal.toFixed(2)}`;
    todayOpenEl.style.color = todayUnreal >= 0 ? 'var(--green)' : 'var(--red)';
  }
}

// ── Per-position lot controls ──
function posLotAdj(posId, delta, prefix = 'pos') {
  const el = document.getElementById(_positionFieldId(prefix, 'lot', posId));
  if (!el) return;
  let v = parseInt(el.textContent) || 1;
  v = Math.max(1, v + delta);
  const pos = activePositions[posId];
  if (pos) v = Math.min(v, pos.num_lots || 1);
  el.textContent = v;
}

async function posBuy(posId, prefix = 'pos') {
  const qty = _positionPanelQty(posId, prefix);
  const pos = activePositions[posId];
  if (!pos) return;
  try {
    const res = await fetch('/api/add-to-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position_id: posId, add_qty: qty })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    showOutcomeToast('ADD', `${pos.option_type} ${pos.strike} +${qty} lot${qty>1?'s':''} | Avg ₹${data.entry_ltp}`, data.current_ltp);
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('posBuy fail:', e);
  }
}

async function posExit(posId, prefix = 'pos') {
  const qty = _positionPanelQty(posId, prefix);
  const pos = activePositions[posId];
  if (!pos) return;
  const liveLtp = _getFreshestLtp(pos) || null;
  const totalLots = pos.num_lots || 1;
  const exitQty = qty >= totalLots ? 0 : qty;

  if (tradingMode === 'live' && pos.security_id) {
    try {
      await exitPosition(posId, qty);
    } catch (e) { console.error('posExit live fail:', e); }
    return;
  }

  try {
    const res = await fetch('/api/exit-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position_id: posId, exit_ltp: liveLtp, exit_qty: exitQty })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    const pnl = data.pnl || 0;
    const pnlSign = pnl >= 0 ? '+' : '';
    if (data.partial) {
      showOutcomeToast('PARTIAL', `Exited ${data.exited_lots} lot${data.exited_lots>1?'s':''} | Booked: ${pnlSign}₹${pnl.toFixed(2)} | ${data.num_lots} left`, data.exit_price || 0);
    } else {
      showOutcomeToast(pnl >= 0 ? 'PROFIT' : 'LOSS', `Exited ALL | P&L: ${pnlSign}₹${pnl.toFixed(2)}`, data.exit_price || 0);
    }
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('posExit fail:', e);
  }
}

async function posExitAll(posId) {
  const pos = activePositions[posId];
  if (!pos) return;
  const liveLtp = _getFreshestLtp(pos) || null;

  if (tradingMode === 'live' && pos.security_id) {
    try {
      await exitPosition(posId, pos.num_lots || 1);
    } catch (e) { console.error('posExitAll live fail:', e); }
    return;
  }

  try {
    const res = await fetch('/api/exit-position', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position_id: posId, exit_ltp: liveLtp, exit_qty: 0 })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    const pnl = data.pnl || 0;
    const pnlSign = pnl >= 0 ? '+' : '';
    showOutcomeToast(pnl >= 0 ? 'PROFIT' : 'LOSS', `Exited ALL | P&L: ${pnlSign}₹${pnl.toFixed(2)}`, data.exit_price || 0);
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('posExitAll fail:', e);
  }
}

// ── Positions Panel ──
async function loadPositions() {
  if (_isAuthPauseActive()) return;
  try {
    const res = await fetch(`/api/active-positions?symbol=${encodeURIComponent(activeSymbol)}&mode=${encodeURIComponent(_currentTradeMode())}`);
    if (!res.ok) return;
    const data = await res.json();
    const positions = data.positions || [];

    const newMap = {};
    positions.forEach(p => {
      const existing = activePositions[p.id];
      if (existing && existing.current_ltp && existing.current_ltp !== existing.entry_ltp) {
        p.current_ltp = existing.current_ltp;
        p.pnl = (p.current_ltp - p.entry_ltp) * (p.lot_size || 1);
      }
      newMap[p.id] = p;
    });
    activePositions = newMap;
    await _hydratePositionRiskCache();
    _renderPositionsPanels(positions);
    _mmmSyncTradeSlLinesFromPositions();
  } catch (e) {
    if (!_isAuthPauseActive()) console.error('loadPositions fail:', e);
  }
}

// ── Real-time Option Price Stream ──
function connectOptionStream() {
  if (_isAuthPauseActive()) return;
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
      } else if (msg.type === 'sl_update') {
        _handleServerSlUpdate(msg);
      } else if (msg.type === 'alert') {
        _handleServerAlert(msg);
      }
    } catch (e) {
      console.error('Option WS msg error:', e);
    }
  };

  ocWs.onerror = () => {
    if (!_isAuthPauseActive()) console.error('Option stream error');
  };
  ocWs.onclose = () => {
    if (_isAuthPauseActive()) return;
    console.log('Option stream closed, reconnecting in 3s…');
    setTimeout(() => {
      if (_isAuthPauseActive()) return;
      connectOptionStream();
    }, 3000);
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
    // Use Map for O(1) lookup if available
    if (!ocData._strikeMap) {
      ocData._strikeMap = new Map();
      ocData.strikes.forEach(st => ocData._strikeMap.set(st.strike, st));
    }
    const sd = ocData._strikeMap.get(strike);
    if (sd) {
      if (optionType === 'CE') sd.ce_ltp = ltp;
      else sd.pe_ltp = ltp;
    }
  }

  _mmmApplyOptionLtp(optionType, strike, ltp, 'ws');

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
  }, 200);
}

function _renderPositionsFromCache() {
  const positions = Object.values(activePositions).filter(p => p.status === 'OPEN');
  _renderPositionsPanels(positions);
}

// Poll positions every 10s for structural changes (new/closed positions, lot changes)
// P&L updates are real-time via WS ticks, so this doesn't need to be frequent
setInterval(() => { loadPositions(); }, 10000);

// Auto-refresh option chain every 30s when options tab is active
setInterval(() => {
  const optTab = document.querySelector('.sidebar-tab[data-tab="options"]');
  if (optTab && optTab.classList.contains('active')) {
    const exp = ocExpirySelect?.value;
    if (exp && /^\d{4}-\d{2}-\d{2}$/.test(exp)) {
      loadOptionChain(activeSymbol, exp);
    }
  }
}, 30000);

// Keep option stream connected whenever there are open positions (for live LTP ticks)
setInterval(() => {
  const hasOpenPositions = Object.values(activePositions).some(p => p.status === 'OPEN');
  if (hasOpenPositions && (!ocWs || ocWs.readyState !== WebSocket.OPEN)) {
    connectOptionStream();
  }
}, 10000);

// ══════════════════════════════════════════════════════════════════
// SERVER ALERT HANDLER (SL/Target hit, Kill Switch)
// ══════════════════════════════════════════════════════════════════
function _handleServerAlert(msg) {
  const at = msg.alert_type;
  if (at === 'SL_HIT') {
    alertSoundSL();
    showOutcomeToast('SL HIT', `${msg.option_type} ${msg.strike} | P&L: ₹${msg.pnl?.toFixed(2)}`, msg.ltp || 0);
    if (msg.position_id) delete _positionRiskCache[Number(msg.position_id)];
    _mmmSyncTradeSlLinesFromPositions();
    loadPositions();
    setTimeout(loadStats, 1000);
  } else if (at === 'TARGET_HIT') {
    alertSoundTarget();
    showOutcomeToast('TARGET', `${msg.option_type} ${msg.strike} | P&L: ₹${msg.pnl?.toFixed(2)}`, msg.ltp || 0);
    if (msg.position_id) delete _positionRiskCache[Number(msg.position_id)];
    _mmmSyncTradeSlLinesFromPositions();
    loadPositions();
    setTimeout(loadStats, 1000);
  } else if (at === 'KILL_SWITCH') {
    alertSoundKillSwitch();
    _killSwitchActive = true;
    _showKillSwitchBanner(msg);
    loadPositions();
    setTimeout(() => {
      loadStats();
      if (typeof loadLiveTradeJournal === 'function') loadLiveTradeJournal();
    }, 1200);
  } else if (at === 'AUTH_EXPIRED') {
    _enterAuthPause(msg.message || msg.detail || 'Token expired');
  }
}

function _showKillSwitchBanner(data = {}) {
  const payload = (data && typeof data === 'object')
    ? data
    : { daily_pnl: data, daily_loss_limit: 0 };
  let banner = document.getElementById('killSwitchBanner');
  if (!banner) {
    banner = document.createElement('div');
    banner.id = 'killSwitchBanner';
    banner.className = 'kill-switch-banner';
    document.body.prepend(banner);
  }
  const reasonLabel = payload.reason_label || 'Kill switch active';
  const triggerValue = Number(payload.trigger_value ?? payload.realized_loss ?? payload.unrealized_loss ?? payload.daily_pnl ?? 0);
  const triggerLimit = Number(payload.trigger_limit ?? payload.live_realized_loss_limit ?? payload.live_unrealized_loss_limit ?? payload.limit ?? payload.daily_loss_limit ?? 0);
  const triggerText = triggerLimit > 0 && Math.abs(triggerValue) > 0
    ? ` — Trigger ₹${Math.abs(triggerValue).toFixed(0)} / Limit ₹${triggerLimit.toFixed(0)}`
    : '';
  const resetButton = payload.can_reset === false
    ? ''
    : ' <button onclick="resetKillSwitch()" class="ks-reset-btn">Reset</button>';
  const blockedText = payload.trigger_date
    ? `Live entries blocked for ${payload.trigger_date}`
    : 'Live entries blocked';
  banner.innerHTML = `🚨 KILL SWITCH ACTIVE — ${reasonLabel}${triggerText} — ${blockedText}${resetButton}`;
  banner.style.display = 'block';
}

async function resetKillSwitch() {
  try {
    const res = await fetch('/api/reset-kill-switch', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      alertSoundKillSwitch();
      showOutcomeToast('BLOCKED', data.detail || 'Kill switch is locked for today', 0);
      return;
    }
    _killSwitchActive = false;
    const banner = document.getElementById('killSwitchBanner');
    if (banner) banner.style.display = 'none';
  } catch (e) { console.error('Reset kill switch fail:', e); }
}

// ══════════════════════════════════════════════════════════════════
// MMM TRADE SL (option-chart line + auto-exit risk)
// ══════════════════════════════════════════════════════════════════
function _gannPremiumCenter(seedPrice) {
  const seed = Number(seedPrice);
  if (!(seed > 0)) return 0;
  const centerRoot = Math.floor(Math.sqrt(seed)) - 1;
  if (centerRoot <= 0) return 0;
  return Math.round(centerRoot * centerRoot * 100) / 100;
}

function _gannPremiumStop(centerPrice) {
  const center = Number(centerPrice);
  if (!(center > 0)) return 0;
  const root = Math.sqrt(center);
  return Math.round(Math.max(root - 2, 0) ** 2 * 100) / 100;
}

function _mmmPremiumSeedForSide(optionType) {
  const side = String(optionType || '').toUpperCase() === 'PE' ? 'PE' : 'CE';
  return Number(_mmmPremiumSeeds?.[side] || 0);
}

function _mmmResolveDefaultSl(optionType, entryLtp) {
  const entry = Number(entryLtp);
  if (!(entry > 0)) return 0;
  // Always leave real room under entry. Gann stop is used only when it is
  // safely wider than a minimum buffer (never a slap-distance SL).
  const minBuffer = Math.max(5, entry * 0.12); // ≥12% or ₹5
  const floorSl = Math.round(Math.max(0.05, entry - minBuffer) * 100) / 100;

  const seed = _mmmPremiumSeedForSide(optionType) || entry;
  const center = _gannPremiumCenter(seed) || _gannPremiumCenter(entry);
  const gannSl = _gannPremiumStop(center);

  let sl = floorSl;
  if (gannSl > 0 && gannSl < floorSl) {
    // Wider (lower) Gann stop is fine
    sl = gannSl;
  }
  // Hard cap: never set SL in the top 5% under entry
  sl = Math.min(sl, entry * 0.95);
  if (!(sl > 0) || sl >= entry) {
    sl = floorSl;
  }
  return Math.max(0.05, Math.round(sl * 100) / 100);
}

function _mmmResolvedOptionStrike(side) {
  const spot = _mmmSpotPrice || 0;
  const atmStrike = _mmmAtm || Math.round(spot / 100) * 100;
  if (side === 'ce') return _mmmCeStrike === 'atm' ? atmStrike : Number(_mmmCeStrike);
  return _mmmPeStrike === 'atm' ? atmStrike : Number(_mmmPeStrike);
}

function _mmmFindSlPositionForSide(side) {
  const optType = side === 'ce' ? 'CE' : 'PE';
  const strike = _mmmResolvedOptionStrike(side);
  const openSide = Object.values(activePositions || {}).filter(pos =>
    pos &&
    pos.status === 'OPEN' &&
    String(pos.symbol || '').toUpperCase() === String(_mmmSym || '').toUpperCase() &&
    String(pos.option_type || '').toUpperCase() === optType
  );
  if (!openSide.length) return null;
  // Prefer exact strike match; otherwise use newest open position on this side
  // so SL edit still works when the chart is on a nearby ATM strike.
  const exact = openSide.filter(pos => Number(pos.strike) === Number(strike));
  const pool = exact.length ? exact : openSide;
  pool.sort((a, b) => Number(b.id) - Number(a.id));
  return pool[0];
}

function _mmmEffectiveRiskSl(risk) {
  const r = risk || {};
  // One canonical stop: `sl` is both the manual level and the trailed level.
  // `trailing_sl` is only read for state written by an older build.
  const sl = Number(r.sl || 0);
  if (sl > 0) return sl;
  const legacyTrail = Number(r.trailing_sl || 0);
  return legacyTrail > 0 ? legacyTrail : 0;
}

function _positionLivePremium(pos) {
  const p = pos || {};
  const candidates = [p.current_ltp, p.ltp, p.entry_ltp];
  for (const c of candidates) {
    const v = Number(c || 0);
    if (v > 0) return v;
  }
  return 0;
}

function _mmmChartForSide(side) {
  return side === 'ce' ? _mmmCeChart : _mmmPeChart;
}

function _mmmSeriesForSide(side) {
  return side === 'ce' ? _mmmCeSeries : _mmmPeSeries;
}

function _mmmChartElForSide(side) {
  return document.getElementById(side === 'ce' ? 'mmmCeChart' : 'mmmPeChart');
}

function _mmmBadgeForSide(side) {
  return document.getElementById(side === 'ce' ? 'mmmCeSlBadge' : 'mmmPeSlBadge');
}

function _mmmSetOptChartInteraction(side, enabled) {
  const chart = _mmmChartForSide(side);
  if (!chart) return;
  try {
    chart.applyOptions({
      handleScroll: enabled,
      handleScale: enabled,
    });
  } catch (e) {}
}

function _mmmUpdateSlBadge(side, price) {
  const el = _mmmBadgeForSide(side);
  if (!el) return;
  const placing = _mmmSlPlace?.side === side;
  if (placing) {
    el.textContent = price > 0 ? `SL ${Number(price).toFixed(2)} · click chart` : 'SL · click chart';
    el.classList.add('is-active', 'is-placing');
    el.title = 'Click a price on the chart to place SL · Esc to cancel';
    return;
  }
  el.classList.remove('is-placing');
  if (price > 0) {
    el.textContent = `SL ${Number(price).toFixed(2)}`;
    el.classList.add('is-active');
  } else {
    el.textContent = 'Set SL';
    el.classList.remove('is-active');
  }
  el.title = 'Click here, then click a price on the chart to set SL';
}

function _mmmClearTradeSlLine(side, { keepBadge = false } = {}) {
  const state = _mmmTradeSlLines?.[side];
  if (state?.line && state?.series) {
    try { state.series.removePriceLine(state.line); } catch (e) {}
  }
  _mmmTradeSlLines[side] = null;
  if (!keepBadge) _mmmUpdateSlBadge(side, 0);
}

function _mmmClearAllTradeSlLines() {
  _mmmClearTradeSlLine('ce');
  _mmmClearTradeSlLine('pe');
}

function _mmmDrawTradeSlLine(side, price, posId, strike) {
  const series = side === 'ce' ? _mmmCeSeries : _mmmPeSeries;
  if (!series || !(price > 0) || !posId) return;
  _mmmClearTradeSlLine(side, { keepBadge: true });
  try {
    const line = series.createPriceLine({
      price: Number(price),
      color: '#ef4444',
      lineWidth: 2,
      lineStyle: 2,
      axisLabelVisible: true,
      title: _mmmResolveLineTitle('SL'),
    });
    _mmmTradeSlLines[side] = {
      line,
      series,
      posId: Number(posId),
      strike: Number(strike),
      price: Number(price),
    };
    _mmmUpdateSlBadge(side, price);
  } catch (e) {
    _mmmTradeSlLines[side] = null;
    _mmmUpdateSlBadge(side, 0);
  }
}

function _mmmSyncTradeSlLinesFromPositions() {
  ['ce', 'pe'].forEach(side => {
    const pos = _mmmFindSlPositionForSide(side);
    if (!pos) {
      _mmmClearTradeSlLine(side);
      return;
    }
    const risk = _positionRiskCache[pos.id] || {};
    const sl = _mmmEffectiveRiskSl(risk);
    if (!(sl > 0)) {
      _mmmUpdateSlBadge(side, 0);
      return;
    }
    const existing = _mmmTradeSlLines[side];
    if (
      existing &&
      existing.posId === Number(pos.id) &&
      Number(existing.strike) === Number(pos.strike) &&
      Math.abs(Number(existing.price) - sl) < 0.005 &&
      existing.line
    ) {
      _mmmUpdateSlBadge(side, sl);
      return;
    }
    _mmmDrawTradeSlLine(side, sl, pos.id, pos.strike);
  });
}

function _handleServerSlUpdate(msg) {
  // The worker ratcheted the canonical stop — mirror it on the chart line, the
  // badge and the position SL input so the UI edits the same value.
  const posId = Number(msg?.position_id || 0);
  const sl = Number(msg?.sl || 0);
  if (!(posId > 0) || !(sl > 0)) return;

  const risk = { ...(_positionRiskCache[posId] || {}) };
  risk.sl = sl;
  risk.trail_high = Number(msg.trail_high || risk.trail_high || 0);
  risk.trail_armed = !!msg.trail_armed;
  risk.sl_source = 'trailing';
  delete risk.trailing_sl;
  _positionRiskCache[posId] = risk;

  const slInput = document.getElementById(_positionFieldId('mmmPos', 'sl', posId))
    || document.getElementById(_positionFieldId('pos', 'sl', posId));
  if (slInput && document.activeElement !== slInput) slInput.value = sl.toFixed(2);

  _mmmSyncTradeSlLinesFromPositions();
}

async function _hydratePositionRiskCache() {
  try {
    const res = await fetch('/api/risk-status');
    if (!res.ok) return;
    const data = await res.json();
    const next = {};
    Object.entries(data.position_risks || {}).forEach(([id, risk]) => {
      next[Number(id)] = risk || {};
    });
    _positionRiskCache = next;
  } catch (e) {}
}

async function _persistPositionSl(posId, sl, target = null, quiet = false) {
  const body = { position_id: Number(posId) };
  if (sl != null && Number(sl) > 0) body.sl = Number(sl);
  if (target != null && Number(target) > 0) body.target = Number(target);
  if (body.sl == null && body.target == null) return null;
  const res = await fetch('/api/set-position-risk', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      detail = err.detail || err.message || detail;
    } catch (e) {}
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  const data = await res.json();
  _positionRiskCache[Number(posId)] = data.risk || { sl: body.sl, target: body.target };
  // Clear dirty flags so next refresh can show server value
  ['pos', 'mmmPos'].forEach(prefix => {
    const slEl = document.getElementById(_positionFieldId(prefix, 'sl', posId));
    const tgtEl = document.getElementById(_positionFieldId(prefix, 'target', posId));
    if (slEl && body.sl != null) {
      slEl.value = Number(data.risk?.sl ?? body.sl).toFixed(2);
      delete slEl.dataset.dirty;
    }
    if (tgtEl && body.target != null) {
      tgtEl.value = Number(data.risk?.target ?? body.target).toFixed(2);
      delete tgtEl.dataset.dirty;
    }
  });
  if (!quiet) {
    showOutcomeToast('RISK SET', `SL: ${data.risk?.sl || '--'} | Target: ${data.risk?.target || '--'}`, 0);
    _playBeep(600, 0.08);
  }
  _mmmSyncTradeSlLinesFromPositions();
  return data;
}

async function _attachDefaultPositionSl(posId, optionType, entryLtp, strike = null) {
  if (!posId) return null;
  const sl = _mmmResolveDefaultSl(optionType, entryLtp);
  if (!(sl > 0)) return null;
  try {
    await _persistPositionSl(posId, sl, null, true);
    if (strike != null && Number(strike) > 0) {
      const side = String(optionType || '').toUpperCase() === 'PE' ? 'pe' : 'ce';
      const current = side === 'ce' ? _mmmResolvedOptionStrike('ce') : _mmmResolvedOptionStrike('pe');
      if (Number(current) !== Number(strike)) {
        await mmmSelectStrike(side, String(strike));
      }
    }
    _mmmSyncTradeSlLinesFromPositions();
    showOutcomeToast('SL SET', `${String(optionType).toUpperCase()} SL ₹${sl.toFixed(2)} — click SL badge to move`, sl);
    return sl;
  } catch (e) {
    console.warn('attachDefaultPositionSl fail:', e);
    return null;
  }
}

function _mmmCancelSlPlace(silent = false) {
  if (!_mmmSlPlace) return;
  const { side } = _mmmSlPlace;
  const price = Number(_mmmTradeSlLines?.[side]?.price || 0);
  _mmmSlPlace = null;
  const el = _mmmChartElForSide(side);
  el?.classList.remove('mmm-sl-placing');
  _mmmSetOptChartInteraction(side, true);
  _mmmUpdateSlBadge(side, price);
  if (!silent) showOutcomeToast('SL', 'Placement cancelled', 0);
}

function _mmmStartSlPlace(side) {
  const pos = _mmmFindSlPositionForSide(side);
  if (!pos) {
    showOutcomeToast('SL', 'Open a position on this strike first', 0);
    return;
  }
  if (_mmmSlPlace?.side === side) {
    _mmmCancelSlPlace();
    return;
  }
  if (_mmmSlPlace) _mmmCancelSlPlace(true);
  _mmmSlPlace = { side, posId: Number(pos.id) };
  const el = _mmmChartElForSide(side);
  el?.classList.add('mmm-sl-placing');
  _mmmSetOptChartInteraction(side, false);
  _mmmUpdateSlBadge(side, Number(_mmmTradeSlLines?.[side]?.price || 0));
  showOutcomeToast('SET SL', 'Click the premium chart at your SL price', 0);
}

async function _mmmPlaceSlAtPrice(side, rawPrice) {
  const place = _mmmSlPlace;
  if (!place || place.side !== side) return;
  const posId = place.posId;
  const pos = activePositions[posId] || _mmmFindSlPositionForSide(side);
  let price = Number(rawPrice);
  if (!(price > 0) || !posId) return;
  // The stop is a single draggable line: below entry it protects, above entry it
  // locks profit. The only hard rule is that it stays under the live premium.
  const premium = _positionLivePremium(pos);
  if (premium > 0 && price >= premium) {
    showOutcomeToast('SL', `SL must be below live premium ₹${premium.toFixed(2)}`, 0);
    return;
  }
  price = Math.round(Math.max(0.05, price) * 100) / 100;

  _mmmDrawTradeSlLine(side, price, posId, pos?.strike);
  const slInput = document.getElementById(_positionFieldId('mmmPos', 'sl', posId))
    || document.getElementById(_positionFieldId('pos', 'sl', posId));
  if (slInput) slInput.value = price.toFixed(2);

  _mmmSlPlace = null;
  const el = _mmmChartElForSide(side);
  el?.classList.remove('mmm-sl-placing');
  _mmmSetOptChartInteraction(side, true);
  _mmmUpdateSlBadge(side, price);

  // Small delay so chart click doesn't immediately re-pan
  if (_mmmSlPersistTimer) clearTimeout(_mmmSlPersistTimer);
  _mmmSlPersistTimer = setTimeout(async () => {
    try {
      await _persistPositionSl(posId, price, null, false);
    } catch (e) {
      console.error('SL place persist fail:', e);
      showOutcomeToast('ERROR', e?.message || 'Failed to update SL', 0);
    }
  }, 80);
}

function _mmmBindSlChartClick(side) {
  const chart = _mmmChartForSide(side);
  const series = _mmmSeriesForSide(side);
  if (!chart || !series || chart._mmmSlClickBound) return;
  chart._mmmSlClickBound = true;
  chart.subscribeClick((param) => {
    if (!_mmmSlPlace || _mmmSlPlace.side !== side) return;
    if (!param?.point) return;
    let price = null;
    try { price = series.coordinateToPrice(param.point.y); } catch (e) { price = null; }
    if (price == null || !(price > 0)) return;
    _mmmPlaceSlAtPrice(side, price);
  });
}

function _mmmBindTradeSlHandlers() {
  if (!_mmmSlHandlersBound) {
    _mmmSlHandlersBound = true;
    ['ce', 'pe'].forEach(side => {
      const badge = _mmmBadgeForSide(side);
      if (!badge || badge._mmmSlClickBound) return;
      badge._mmmSlClickBound = true;
      badge.style.cursor = 'pointer';
      badge.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        _mmmStartSlPlace(side);
      });
    });
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && _mmmSlPlace) _mmmCancelSlPlace();
    });
  }
  _mmmBindSlChartClick('ce');
  _mmmBindSlChartClick('pe');
}

// ══════════════════════════════════════════════════════════════════
// SL/TARGET PER POSITION
// ══════════════════════════════════════════════════════════════════
async function setPositionRisk(posId, prefix = 'pos') {
  const slEl = document.getElementById(_positionFieldId(prefix, 'sl', posId));
  const tgtEl = document.getElementById(_positionFieldId(prefix, 'target', posId));
  const sl = slEl ? parseFloat(slEl.value) : null;
  const target = tgtEl ? parseFloat(tgtEl.value) : null;
  if (!sl && !target) return;
  try {
    await _persistPositionSl(posId, sl && sl > 0 ? sl : null, target && target > 0 ? target : null, false);
  } catch (e) { console.error('setRisk fail:', e); }
}


// ══════════════════════════════════════════════════════════════════
// EQUITY CURVE CHART
// ══════════════════════════════════════════════════════════════════
let equityChart = null;
let equityLine = null;

async function loadEquityCurve() {
  try {
    const res = await fetch(`/api/equity-curve?mode=${encodeURIComponent(_currentTradeMode())}`);
    if (!res.ok) return;
    const data = await res.json();
    const equity = data.equity || [];

    const container = document.getElementById('equityCurveChart');
    if (!container) return;

    if (!equityChart) {
      equityChart = LightweightCharts.createChart(container, {
        width: container.clientWidth,
        height: 200,
        layout: { background: { type: 'solid', color: '#111827' }, textColor: '#9ca3af', fontSize: 11 },
        grid: { vertLines: { color: 'rgba(255,255,255,0.04)' }, horzLines: { color: 'rgba(255,255,255,0.04)' } },
        rightPriceScale: { borderColor: 'rgba(255,255,255,0.1)' },
        timeScale: { borderColor: 'rgba(255,255,255,0.1)', timeVisible: false },
        crosshair: { mode: 0 },
      });
      equityLine = equityChart.addAreaSeries({
        lineColor: '#6366f1',
        topColor: 'rgba(99,102,241,0.3)',
        bottomColor: 'rgba(99,102,241,0.02)',
        lineWidth: 2,
      });
      // Resize observer
      new ResizeObserver(() => {
        equityChart.applyOptions({ width: container.clientWidth });
      }).observe(container);
    }

    if (!equity.length) {
      equityLine?.setData([]);
      return;
    }

    const chartData = equity.map(e => ({
      time: e.date,
      value: e.cumulative,
    }));
    equityLine.setData(chartData);
  } catch (e) {
    console.error('Equity curve fail:', e);
  }
}

// Check kill switch on load and periodically
async function checkRiskStatus() {
  try {
    const res = await fetch('/api/risk-status');
    if (!res.ok) return;
    const data = await res.json();
    _killSwitchActive = data.kill_switch_active;
    if (_killSwitchActive) {
      _showKillSwitchBanner(data);
    } else {
      const banner = document.getElementById('killSwitchBanner');
      if (banner) banner.style.display = 'none';
    }
  } catch {}
}
checkRiskStatus();
setInterval(checkRiskStatus, 30000);

// Daily limit button
document.getElementById('setDailyLimitBtn')?.addEventListener('click', async () => {
  const val = parseFloat(document.getElementById('dailyLimitInput')?.value) || 5000;
  try {
    const res = await fetch('/api/set-daily-limit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ limit: val })
    });
    if (res.ok) {
      _playBeep(600, 0.08);
      showOutcomeToast('LIMIT', `Daily loss limit set to ₹${val}`, 0);
    }
  } catch (e) { console.error('Set daily limit fail:', e); }
});

// Reload equity curve on stats refresh — force Dhan sync first in live mode
document.getElementById('refreshStats')?.addEventListener('click', async () => {
  if (_currentTradeMode() === 'live') {
    try { await fetch('/api/live/sync', { method: 'POST' }); } catch (e) {}
    await loadLiveTraderJournal();
  } else {
    loadStats();
    loadLiveTradeJournal();
  }
  loadEquityCurve();
  loadPositions();
});

// ══════════════════════════════════════════════════════════════
// BACKTESTING ENGINE
// ══════════════════════════════════════════════════════════════

let _btEquityChart = null;

async function runBacktest() {
  const btn = document.getElementById('runBacktestBtn');
  const status = document.getElementById('btStatus');
  const results = document.getElementById('btResults');

  const params = {
    symbol: activeSymbol,
    days: parseInt(document.getElementById('btDays')?.value) || 30,
    sl_points: parseFloat(document.getElementById('btSL')?.value) || 20,
    target_points: parseFloat(document.getElementById('btTarget')?.value) || 40,
    trailing_sl_pct: (parseFloat(document.getElementById('btTrail')?.value) || 50) / 100,
    lot_size: parseInt(document.getElementById('btLots')?.value) || 75,
    initial_capital: 100000,
    interval: activeInterval,
    max_concurrent: 2,
  };

  btn.disabled = true;
  btn.textContent = '⏳ Running...';
  status.style.display = 'block';
  status.className = 'bt-status loading';
  status.textContent = `Running backtest on ${params.symbol} for ${params.days} days...`;
  results.style.display = 'none';

  try {
    const res = await fetch('/api/backtest/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params)
    });

    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.detail || 'Backtest failed');
    }

    const data = await res.json();
    status.style.display = 'none';
    results.style.display = 'block';
    _renderBacktestResults(data);
    alertSoundEntry();

  } catch (e) {
    status.className = 'bt-status error';
    status.textContent = `Error: ${e.message}`;
    alertSoundSL();
  } finally {
    btn.disabled = false;
    btn.textContent = '▶ Run Backtest';
  }
}

function _renderBacktestResults(data) {
  const m = data.metrics;
  const metricsEl = document.getElementById('btMetrics');

  const metrics = [
    { label: 'Total Trades', val: m.total_trades, cls: '' },
    { label: 'Win Rate', val: m.win_rate + '%', cls: m.win_rate >= 50 ? 'positive' : 'negative' },
    { label: 'Total P&L', val: '₹' + m.total_pnl.toLocaleString(), cls: m.total_pnl >= 0 ? 'positive' : 'negative' },
    { label: 'Return', val: m.return_pct + '%', cls: m.return_pct >= 0 ? 'positive' : 'negative' },
    { label: 'Sharpe', val: m.sharpe_ratio, cls: m.sharpe_ratio >= 1 ? 'positive' : '' },
    { label: 'Profit Factor', val: m.profit_factor, cls: m.profit_factor >= 1.5 ? 'positive' : '' },
    { label: 'Max DD', val: '₹' + m.max_drawdown.toLocaleString(), cls: 'negative' },
    { label: 'Avg Win', val: '₹' + Math.round(m.avg_win), cls: 'positive' },
    { label: 'Avg Loss', val: '₹' + Math.round(m.avg_loss), cls: 'negative' },
    { label: 'Expectancy', val: '₹' + m.expectancy, cls: m.expectancy >= 0 ? 'positive' : 'negative' },
    { label: 'Win Streak', val: m.max_win_streak, cls: '' },
    { label: 'Avg Bars Held', val: m.avg_bars_held, cls: '' },
    { label: 'BUY Win%', val: m.buy_win_rate + '%', cls: '' },
    { label: 'SELL Win%', val: m.sell_win_rate + '%', cls: '' },
  ];

  metricsEl.innerHTML = metrics.map(m =>
    `<div class="bt-metric ${m.cls}"><div class="bt-m-val">${m.val}</div><div class="bt-m-lbl">${m.label}</div></div>`
  ).join('');

  // Exit reason breakdown
  if (m.exit_reasons) {
    const reasonHtml = Object.entries(m.exit_reasons).map(([r, c]) =>
      `<div class="bt-metric"><div class="bt-m-val">${c}</div><div class="bt-m-lbl">${r}</div></div>`
    ).join('');
    metricsEl.innerHTML += reasonHtml;
  }

  // Equity curve chart
  _renderBtEquityCurve(data.equity_curve);

  // Trade log
  const tbody = document.getElementById('btTradesBody');
  if (data.trades && data.trades.length > 0) {
    tbody.innerHTML = data.trades.map((t, i) => {
      const cls = t.pnl_rupees >= 0 ? 'win' : 'danger';
      return `<tr>
        <td>${i + 1}</td>
        <td>${t.direction}</td>
        <td>${t.entry_price}</td>
        <td>${t.exit_price || '-'}</td>
        <td class="${cls}">${t.pnl_points}</td>
        <td class="${cls}">₹${Math.round(t.pnl_rupees)}</td>
        <td>${t.bars_held_final || '-'}</td>
        <td>${t.exit_reason || '-'}</td>
        <td>${t.quality_pct || '-'}%</td>
      </tr>`;
    }).join('');
  } else {
    tbody.innerHTML = '<tr><td colspan="9" class="oc-empty">No trades generated</td></tr>';
  }
}

function _renderBtEquityCurve(equityCurve) {
  const container = document.getElementById('btEquityChart');
  if (!container || !equityCurve || equityCurve.length === 0) return;
  container.innerHTML = '';

  if (typeof LightweightCharts === 'undefined') return;

  _btEquityChart = LightweightCharts.createChart(container, {
    width: container.clientWidth,
    height: 220,
    layout: { background: { color: 'transparent' }, textColor: '#9ca3af', fontSize: 10 },
    grid: { vertLines: { visible: false }, horzLines: { color: 'rgba(255,255,255,0.04)' } },
    rightPriceScale: { borderVisible: false },
    timeScale: { borderVisible: false, timeVisible: true },
    crosshair: { mode: 0 },
  });

  const series = _btEquityChart.addAreaSeries({
    topColor: 'rgba(34,197,94,0.3)',
    bottomColor: 'rgba(34,197,94,0.02)',
    lineColor: '#22c55e',
    lineWidth: 2,
  });

  // Convert to time-series data
  const chartData = [];
  for (const pt of equityCurve) {
    try {
      const d = _parseServerTimestampToDate(pt.timestamp);
      if (!isNaN(d.getTime())) {
        chartData.push({ time: Math.floor(d.getTime() / 1000), value: pt.equity });
      }
    } catch {}
  }

  // Deduplicate timestamps
  const seen = new Set();
  const deduped = chartData.filter(d => { if (seen.has(d.time)) return false; seen.add(d.time); return true; });
  deduped.sort((a, b) => a.time - b.time);

  if (deduped.length > 0) {
    series.setData(deduped);
    _btEquityChart.timeScale().fitContent();
  }
}


// ══════════════════════════════════════════════════════════════
// OI HEATMAP
// ══════════════════════════════════════════════════════════════

async function loadOiHeatmap() {
  const container = document.getElementById('oiHeatmapContainer');
  const summary = document.getElementById('oiSummary');
  if (!container) return;

  container.innerHTML = '<div style="text-align:center;padding:20px;color:var(--muted)">Loading OI data...</div>';

  try {
    const res = await fetch(`/api/oi-heatmap?symbol=${activeSymbol}`);
    if (!res.ok) throw new Error('Failed to load OI data');
    const data = await res.json();

    // Summary bar
    const pcr = data.total_pcr || 0;
    const sentiment = pcr > 1.2 ? 'bullish' : pcr < 0.8 ? 'bearish' : 'neutral';
    const sentLabel = pcr > 1.2 ? '🟢 Bullish' : pcr < 0.8 ? '🔴 Bearish' : '🟡 Neutral';
    summary.innerHTML = `
      <span class="oi-tag ${sentiment}">${sentLabel} (PCR: ${pcr})</span>
      <span style="color:var(--muted)">Max Pain: <strong style="color:var(--yellow)">${data.max_pain}</strong></span>
      <span style="color:var(--muted)">Spot: <strong style="color:var(--text)">${data.spot}</strong></span>
      <span style="color:var(--muted)">CE OI: <strong>${_formatLakh(data.total_ce_oi)}</strong></span>
      <span style="color:var(--muted)">PE OI: <strong>${_formatLakh(data.total_pe_oi)}</strong></span>
    `;

    // Heatmap table
    if (!data.strikes || data.strikes.length === 0) {
      container.innerHTML = '<div style="text-align:center;color:var(--muted);padding:20px;">No OI data available</div>';
      return;
    }

    let html = `<table class="oi-heatmap-table">
      <thead>
        <tr>
          <th>CE OI Change</th>
          <th>CE OI</th>
          <th>CE IV</th>
          <th>Strike</th>
          <th>PE IV</th>
          <th>PE OI</th>
          <th>PE OI Change</th>
          <th>PCR</th>
        </tr>
      </thead>
      <tbody>`;

    for (const s of data.strikes) {
      const isAtm = s.strike === data.atm;
      const isMaxPain = s.strike === data.max_pain;
      const rowClass = isAtm ? 'atm-row' : '';
      const ceChangeClass = s.ce_change > 0 ? 'up' : s.ce_change < 0 ? 'down' : '';
      const peChangeClass = s.pe_change > 0 ? 'up' : s.pe_change < 0 ? 'down' : '';

      html += `<tr class="${rowClass}">
        <td style="position:relative">
          <div class="oi-bar ce" style="width:${s.ce_pct}%"></div>
          <span class="oi-cell oi-change ${ceChangeClass}">${s.ce_change > 0 ? '+' : ''}${_formatLakh(s.ce_change)}</span>
        </td>
        <td style="position:relative">
          <div class="oi-bar ce" style="width:${s.ce_pct}%"></div>
          <span class="oi-cell">${_formatLakh(s.ce_oi)}</span>
        </td>
        <td>${s.ce_iv}%</td>
        <td><strong>${s.strike}</strong>${isMaxPain ? '<span class="max-pain-badge">MP</span>' : ''}${isAtm ? ' ⬤' : ''}</td>
        <td>${s.pe_iv}%</td>
        <td style="position:relative">
          <div class="oi-bar pe" style="width:${s.pe_pct}%"></div>
          <span class="oi-cell">${_formatLakh(s.pe_oi)}</span>
        </td>
        <td style="position:relative">
          <div class="oi-bar pe" style="width:${s.pe_pct}%"></div>
          <span class="oi-cell oi-change ${peChangeClass}">${s.pe_change > 0 ? '+' : ''}${_formatLakh(s.pe_change)}</span>
        </td>
        <td>${s.pcr}</td>
      </tr>`;
    }

    html += '</tbody></table>';
    container.innerHTML = html;

  } catch (e) {
    container.innerHTML = `<div style="text-align:center;color:var(--red);padding:20px;">${e.message}</div>`;
  }
}

function _formatLakh(val) {
  if (val === 0) return '0';
  const abs = Math.abs(val);
  if (abs >= 10000000) return (val / 10000000).toFixed(1) + 'Cr';
  if (abs >= 100000) return (val / 100000).toFixed(1) + 'L';
  if (abs >= 1000) return (val / 1000).toFixed(1) + 'K';
  return val.toString();
}


// ══════════════════════════════════════════════════════════════
// MODEL MANAGEMENT
// ══════════════════════════════════════════════════════════════

async function loadModelStatus() {
  try {
    const res = await fetch('/api/model/status');
    if (!res.ok) return;
    const data = await res.json();
    const container = document.getElementById('modelInfo');
    if (!container) return;

    const model = data.model || {};
    const retrain = data.retrain || {};
    const metrics = model.metrics || {};

    const cards = [
      { label: 'Model Age', val: model.age_days !== undefined ? model.age_days + 'd' : '--', cls: model.age_days > 7 ? 'warn' : 'ok' },
      { label: 'Size', val: model.size_kb ? model.size_kb + ' KB' : '--', cls: '' },
      { label: 'Accuracy', val: metrics.accuracy ? (metrics.accuracy * 100).toFixed(1) + '%' : '--', cls: metrics.accuracy >= 0.55 ? 'ok' : 'warn' },
      { label: 'Precision', val: metrics.precision ? (metrics.precision * 100).toFixed(1) + '%' : '--', cls: '' },
      { label: 'Recall', val: metrics.recall ? (metrics.recall * 100).toFixed(1) + '%' : '--', cls: '' },
      { label: 'F1 Score', val: metrics.f1_score ? metrics.f1_score.toFixed(4) : '--', cls: '' },
      { label: 'Auto Retrain', val: retrain.schedule || '09:00', cls: '' },
      { label: 'Status', val: retrain.running ? '🔄 Training...' : '✅ Ready', cls: retrain.running ? 'busy' : 'ok' },
    ];

    if (retrain.result && retrain.result.success !== undefined) {
      cards.push({
        label: 'Last Retrain',
        val: retrain.result.success ? '✅ OK' : '❌ Failed',
        cls: retrain.result.success ? 'ok' : 'warn',
      });
      if (retrain.result.duration) {
        cards.push({ label: 'Duration', val: Math.round(retrain.result.duration) + 's', cls: '' });
      }
    }

    container.innerHTML = cards.map(c =>
      `<div class="model-card ${c.cls}"><div class="mc-val">${c.val}</div><div class="mc-lbl">${c.label}</div></div>`
    ).join('');

  } catch (e) { console.error('Model status error:', e); }
}

async function triggerRetrain() {
  const btn = document.getElementById('retrainBtn');
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = '🔄 Training...';

  try {
    const res = await fetch('/api/model/retrain', { method: 'POST' });
    const data = await res.json();

    if (data.status === 'already_running') {
      showOutcomeToast('HOLD', 'Retrain already in progress', 0);
    } else if (data.success) {
      alertSoundTarget();
      showOutcomeToast('TARGET', `Retrain complete! Accuracy: ${(data.metrics.accuracy * 100).toFixed(1)}%`, 0);
    } else {
      alertSoundSL();
      showOutcomeToast('SL', `Retrain failed: ${data.error || 'Unknown'}`, 0);
    }

    loadModelStatus();
  } catch (e) {
    alertSoundSL();
    showOutcomeToast('SL', `Retrain error: ${e.message}`, 0);
  } finally {
    btn.disabled = false;
    btn.textContent = '🔄 Retrain Now';
  }
}

async function setRetrainSchedule() {
  const val = document.getElementById('retrainScheduleInput')?.value || '09:00';
  try {
    const res = await fetch('/api/model/set-schedule', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ schedule: val })
    });
    if (res.ok) {
      _playBeep(600, 0.08);
      showOutcomeToast('HOLD', `Retrain scheduled at ${val} IST`, 0);
    }
  } catch (e) { console.error('Set schedule fail:', e); }
}

// Boot: load model status (OI is lazy-loaded when OI page is opened)
loadModelStatus();
setInterval(loadModelStatus, 60000);  // refresh model status every 60s

// -----------------------------------------------
// GANN SQUARE OF 9 PAGE
// -----------------------------------------------

let _gannSym = 'NIFTY';
let _gannLevels = [];
let _gannDrawnLines = [];         // LightweightCharts price lines on gann chart
let _gannPremiumChart = null;     // LightweightCharts instance for premium chart
let _gannCeSeries = null;
let _gannPeSeries = null;
let _gannBeLineUp = null;
let _gannBeLineDn = null;
let _gannBeLineAvg = null;
let _gannPremiumHistory = {};     // sym -> [{time, ce, pe}]
let _gannPremiumInterval = null;

function gannInit() {
  // Sym tab buttons
  document.querySelectorAll('.gann-sym-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.gann-sym-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      _gannSym = btn.dataset.sym;
      gannRefresh();
    });
  });

  // Build premium chart
  if (window.LightweightCharts) {
    const container = document.getElementById('gannPremiumChart');
    if (container && !_gannPremiumChart) {
      _gannPremiumChart = LightweightCharts.createChart(container, {
        width: container.clientWidth || 600,
        height: 200,
        layout: { background: { color: '#111827' }, textColor: '#9ca3af' },
        grid: { vertLines: { color: 'rgba(255,255,255,0.04)' }, horzLines: { color: 'rgba(255,255,255,0.04)' } },
        timeScale: { timeVisible: true, secondsVisible: false },
        rightPriceScale: { borderColor: 'rgba(255,255,255,0.1)' },
      });
      _gannCeSeries = _gannPremiumChart.addLineSeries({ color: '#22c55e', lineWidth: 2, title: 'CE' });
      _gannPeSeries = _gannPremiumChart.addLineSeries({ color: '#ef4444', lineWidth: 2, title: 'PE' });
      _gannBeLineAvg = _gannPremiumChart.addLineSeries({ color: '#f59e0b', lineWidth: 1, lineStyle: 1, title: 'Avg BE' });
    }
  }

  gannRefresh();
  _gannStartPremiumPolling();
}

function gannRefresh() {
  _gannFetchLevels();
  _gannFetchSignals();
  _gannFetchBreakeven();
  _gannFetchPremiumChart();
  _gannDrawDial();
}

async function _gannFetchLevels() {
  try {
    const r = await fetch(`/api/gann/levels?symbol=${_gannSym}`);
    if (!r.ok) { console.warn('Gann levels not ready'); return; }
    const d = await r.json();
    _gannLevels = d.levels || [];
    document.getElementById('gannSeed').textContent = d.seed_price ? d.seed_price.toFixed(2) : '--';
    document.getElementById('gannRing').textContent = d.ring ?? '--';
    _gannRenderLevels(_gannLevels);
  } catch (e) { console.error('Gann levels error', e); }
}

function _gannRenderLevels(levels) {
  const tbody = document.getElementById('gannLevelsBody');
  if (!levels.length) { tbody.innerHTML = '<tr><td colspan="6" class="gann-empty">No levels</td></tr>'; return; }
  tbody.innerHTML = levels.map((l, i) => {
    const cls = l.direction === 'resistance' ? 'gann-level-res' : 'gann-level-sup';
    const strongCls = l.strength === 'cardinal' ? ' gann-level-cardinal' : '';
    return `<tr>
      <td>${l.angle}&deg;</td>
      <td class="${cls}${strongCls}">${l.price.toFixed(2)}</td>
      <td>${l.direction === 'resistance' ? '&#9650; Res' : '&#9660; Sup'}</td>
      <td>${l.strength}</td>
      <td>${l.distance_pct > 0 ? '+' : ''}${l.distance_pct.toFixed(2)}%</td>
      <td><button class="gann-draw-btn" onclick="gannDrawLevel(${l.price}, '${l.direction}', ${l.angle})">Draw</button></td>
    </tr>`;
  }).join('');
}

function gannDrawLevel(price, direction, angle) {
  // Draw on the main trade chart (if active) or note to user
  if (typeof mainChart !== 'undefined' && mainChart) {
    try {
      const color = direction === 'resistance' ? '#ef4444' : '#22c55e';
      const line = mainCandleSeries.createPriceLine({
        price: price,
        color: color,
        lineWidth: 1,
        lineStyle: 1,  // dashed
        axisLabelVisible: true,
        title: `G${angle}�`,
      });
      _gannDrawnLines.push(line);
    } catch (e) { console.warn('Draw level failed:', e); }
  } else {
    console.log(`Gann level ${price} (${direction} ${angle}�) � navigate to Trade page chart to draw`);
  }
}

async function _gannFetchSignals() {
  try {
    const r = await fetch(`/api/gann/signals?symbol=${_gannSym}`);
    if (!r.ok) { document.getElementById('gannSignalList').innerHTML = '<div class="gann-empty">No signals available</div>'; return; }
    const d = await r.json();
    _gannRenderSignals(d.signals || [], d.spot);
  } catch (e) { console.error('Gann signals error', e); }
}

function _gannRenderSignals(signals, spot) {
  const el = document.getElementById('gannSignalList');
  if (!signals.length) {
    el.innerHTML = '<div class="gann-empty">No confluent signals &mdash; score threshold not met</div>';
    return;
  }
  el.innerHTML = signals.map(s => {
    const dir = s.direction.toLowerCase();
    const rr = Math.abs(s.target - s.gann_level) / Math.abs(s.gann_level - s.sl);
    return `<div class="gann-sig ${dir}">
      <div class="gann-sig-top">
        <span class="gann-sig-dir">${s.direction}</span>
        <span class="gann-sig-conf">${s.confidence}</span>
        <span class="gann-sig-score">${s.total_score}/100</span>
      </div>
      <div class="gann-sig-levels">
        <span>Entry <b>${s.gann_level.toFixed(0)}</b></span>
        <span>SL <b>${s.sl.toFixed(0)}</b></span>
        <span>Tgt <b>${s.target.toFixed(0)}</b></span>
        <span>R:R <b>${rr.toFixed(1)}</b></span>
      </div>
      <div class="gann-sig-reasons">${s.reasons.join(' &middot; ')}</div>
      <div class="gann-sig-actions">
        <button class="gann-buy-btn" onclick="gannEnter('${_gannSym}','CE',${s.gann_level},${s.sl},${s.target})">BUY CE</button>
        <button class="gann-sell-btn" onclick="gannEnter('${_gannSym}','PE',${s.gann_level},${s.sl},${s.target})">BUY PE</button>
      </div>
    </div>`;
  }).join('');
}

function gannEnter(symbol, optType, entry, sl, target) {
  // Delegate to existing enterPosition() with pre-filled context
  if (typeof enterPosition === 'function') {
    // Switch to trade page and enter
    activatePage('trade');
    // Set symbol select if present
    const symSel = document.getElementById('symbolSelect');
    if (symSel) { symSel.value = symbol; if (typeof onSymbolChange === 'function') onSymbolChange(symbol); }
    // Small delay to let page activate, then open position modal/direct enter
    setTimeout(() => {
      alert(`Navigate to Trade page ? select ${symbol} ? enter ${optType} at ${entry.toFixed(0)}\nSL: ${sl.toFixed(0)}, Target: ${target.toFixed(0)}`);
    }, 300);
  }
}

async function _gannFetchBreakeven() {
  try {
    const r = await fetch(`/api/gann/breakeven?symbol=${_gannSym}`);
    if (!r.ok) { return; }
    const d = await r.json();
    document.getElementById('gannAtm').textContent = d.atm_strike ?? '--';
    document.getElementById('gannStraddleCost').textContent = d.straddle_cost ? d.straddle_cost.toFixed(2) : '--';
    document.getElementById('gannBeUp').textContent = d.upper_breakeven ? d.upper_breakeven.toFixed(2) : '--';
    document.getElementById('gannBeDn').textContent = d.lower_breakeven ? d.lower_breakeven.toFixed(2) : '--';
    // Update avg premium line on chart
    if (_gannBeLineAvg && d.avg_premium) {
      const now = Math.floor(Date.now() / 1000) + IST_OFFSET;
      // We use a horizontal line approach � add two points
    }
  } catch (e) { /* breakeven not available yet */ }
}

async function _gannFetchPremiumChart() {
  try {
    const r = await fetch(`/api/gann/premium-chart?symbol=${_gannSym}`);
    if (!r.ok) return;
    const d = await r.json();
    const nowTs = Math.floor(Date.now() / 1000);

    let hist = Array.isArray(d.history)
      ? d.history
          .filter(h => Number.isFinite(h?.time) && Number.isFinite(h?.ce) && Number.isFinite(h?.pe))
          .map(h => ({ time: Number(h.time), ce: Number(h.ce), pe: Number(h.pe) }))
      : (_gannPremiumHistory[_gannSym] ? [..._gannPremiumHistory[_gannSym]] : []);

    if (d.ce_ltp && d.pe_ltp) {
      const latestPoint = { time: nowTs, ce: Number(d.ce_ltp), pe: Number(d.pe_ltp) };
      const lastPoint = hist[hist.length - 1];
      if (!lastPoint || nowTs - lastPoint.time >= 2) {
        hist.push(latestPoint);
      } else {
        hist[hist.length - 1] = latestPoint;
      }
    }

    if (hist.length > 240) hist = hist.slice(-240);
    _gannPremiumHistory[_gannSym] = hist;

    if (_gannCeSeries && hist.length) {
      _gannCeSeries.setData(hist.map(h => ({ time: h.time, value: h.ce })));
      _gannPeSeries.setData(hist.map(h => ({ time: h.time, value: h.pe })));
    }
    if (_gannBeLineAvg && d.avg_premium && hist.length >= 2) {
      _gannBeLineAvg.setData([
        { time: hist[0].time, value: d.avg_premium },
        { time: hist[hist.length - 1].time, value: d.avg_premium },
      ]);
    }
  } catch (e) { /* premium not available */ }
}

function _gannStartPremiumPolling() {
  if (_gannPremiumInterval) clearInterval(_gannPremiumInterval);
  _gannPremiumInterval = setInterval(() => {
    if (_activePage === 'gann') {
      _gannFetchPremiumChart();
      _gannFetchBreakeven();
    }
  }, 3000);
}

function _gannDrawDial() {
  const svg = document.getElementById('gannDialSvg');
  if (!svg) return;
  const cx = 160, cy = 160, R = 130;
  const angles = [0, 45, 90, 135, 180, 225, 270, 315];
  const labels = ['0�','45�','90�','135�','180�','225�','270�','315�'];
  const cardinalAngles = [90, 180, 270, 0]; // 0=360

  let paths = [];
  // Outer ring
  paths.push(`<circle cx="${cx}" cy="${cy}" r="${R}" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="1"/>`);
  paths.push(`<circle cx="${cx}" cy="${cy}" r="${R*0.65}" fill="none" stroke="rgba(255,255,255,0.05)" stroke-width="1"/>`);
  paths.push(`<circle cx="${cx}" cy="${cy}" r="${R*0.3}" fill="none" stroke="rgba(255,255,255,0.05)" stroke-width="1"/>`);

  // Spoke lines
  angles.forEach((a, i) => {
    const rad = (a - 90) * Math.PI / 180;
    const x2 = cx + R * Math.cos(rad);
    const y2 = cy + R * Math.sin(rad);
    const isCard = cardinalAngles.includes(a);
    const color = isCard ? 'rgba(99,102,241,0.6)' : 'rgba(255,255,255,0.15)';
    const w = isCard ? 1.5 : 0.8;
    paths.push(`<line x1="${cx}" y1="${cy}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="${color}" stroke-width="${w}"/>`);

    // Label
    const lx = cx + (R + 14) * Math.cos(rad);
    const ly = cy + (R + 14) * Math.sin(rad);
    paths.push(`<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" dominant-baseline="middle" fill="${isCard ? '#6366f1' : '#9ca3af'}" font-size="${isCard ? 10 : 9}">${labels[i]}</text>`);
  });

  // Draw level dots for loaded levels
  if (_gannLevels.length && _gannLevels[0]) {
    const maxDist = Math.max(..._gannLevels.map(l => Math.abs(l.distance_pct)));
    _gannLevels.slice(0, 16).forEach(l => {
      const rad = ((l.angle - 90) % 360) * Math.PI / 180;
      // Radial position: closer = inner, farther = outer (normalized)
      const norm = Math.min(Math.abs(l.distance_pct) / Math.max(maxDist, 1), 1);
      const r = R * 0.3 + norm * R * 0.65;
      const x = cx + r * Math.cos(rad);
      const y = cy + r * Math.sin(rad);
      const color = l.direction === 'resistance' ? '#ef4444' : '#22c55e';
      const size = l.strength === 'cardinal' ? 5 : 3;
      paths.push(`<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${size}" fill="${color}" opacity="0.8"/>`);
      paths.push(`<text x="${x.toFixed(1)}" y="${(y - size - 3).toFixed(1)}" text-anchor="middle" fill="${color}" font-size="8">${l.price.toFixed(0)}</text>`);
    });
  }

  // Center dot
  paths.push(`<circle cx="${cx}" cy="${cy}" r="4" fill="var(--accent)"/>`);

  svg.innerHTML = paths.join('');
}

// -------------------------------------------------------
// TRADE ENGINE TABS  (ScalpX / MMM)
// -------------------------------------------------------

let _activeTradeTab = 'scalpx';

function switchTradeTab(tab) {
  _activeTradeTab = tab;
  localStorage.setItem('activeTradeTab', tab);
  _syncMmmTradeStatusVisibility();
  ['scalpx', 'mmm'].forEach(t => {
    const pane = document.getElementById(t + '-tab');
    const btn  = document.getElementById('te-' + t);
    if (pane) pane.classList.toggle('active', t === tab);
    if (btn) {
      btn.classList.toggle('active', t === tab);
      btn.setAttribute('aria-pressed', t === tab ? 'true' : 'false');
    }
  });
  if (tab === 'mmm') {
    if (!_mmmInitialized) {
      _mmmInitialized = true;
      if (window.LightweightCharts) {
        mmmInit();
        return;
      }
      // Defer init by one frame so the tab is visible and containers have dimensions
      requestAnimationFrame(() => {
        setTimeout(mmmInit, 50);
        const ensureCharts = () => {
          if (_activeTradeTab === 'mmm' && !_mmmChart) mmmInit();
        };
        if (document.readyState === 'complete') {
          setTimeout(ensureCharts, 250);
        } else {
          window.addEventListener('load', ensureCharts, { once: true });
        }
      });
    } else {
      if (!_mmmChart && window.LightweightCharts) {
        mmmInit();
        return;
      }
      mmmRefresh();
      requestAnimationFrame(() => {
        if (_mmmChart) _mmmChart.timeScale().fitContent();
      });
    }
  }
}

function _syncMmmTradeStatusVisibility() {
  const statusBar = document.getElementById('mmmTradeStatusBar');
  if (!statusBar) return;
  statusBar.style.display = _activeTradeTab === 'mmm' ? 'flex' : 'none';
}

// -------------------------------------------------------
// MMM ENGINE
// -------------------------------------------------------

let _mmmInitialized   = false;
let _mmmUiBound       = false;
let _mmmInitRetryHandle = 0;
let _mmmSym           = 'NIFTY';
let _mmmInterval      = 5;
let _mmmSpotSource    = 'idx5min';
let _mmmSpotSourcesBySym = {};
let _mmmManualSeedsBySym = {};
let _mmmManualSeed    = '';
let _mmmSpotPrice     = 0;
let _mmmLevels        = [];
let _mmmIndexHistory  = [];
let _mmmGannLines     = [];        // drawn lines on index chart
let _mmmCeLines       = [];        // drawn lines on CE chart
let _mmmPeLines       = [];        // drawn lines on PE chart
let _mmmSigLines      = [];        // signal price lines on index chart
let _mmmBeLines       = [];        // breakeven price lines on index chart
let _mmmLineLabelsVisible = false;
let _positionRiskCache = {};       // posId → { sl, target, trailing_sl }
let _mmmTradeSlLines = { ce: null, pe: null }; // open-trade SL lines on option charts
let _mmmPremiumSeeds = { CE: 0, PE: 0 };       // session first-5m premium seeds
let _mmmSlPlace = null;            // { side, posId } — click badge, then click chart
let _mmmSlHandlersBound = false;
let _mmmSlPersistTimer = 0;
let _mmmObLines = [];              // order-block zone lines on index chart
let _mmmObBlocks = [];             // last fetched OB payloads
let _mmmObDecision = null;         // consolidated trade decision from OB+OI
let _mmmObVisible = true;

// Charts
let _mmmChart         = null;
let _mmmCandleSeries  = null;
let _mmmCeChart       = null;
let _mmmCeSeries      = null;
let _mmmPeChart       = null;
let _mmmPeSeries      = null;
let _mmmWs            = null;   // live WS for index chart
let _mmmLastCandle    = null;   // tracks current candle for MMM WS updates
let _mmmWsReconnectTimer = null;

// Option premium history — OHLCV candles [{time, open, high, low, close}]
let _mmmCeHistory     = [];
let _mmmPeHistory     = [];
let _mmmStrikePrefsBySym = {};
let _mmmCeStrike      = 'atm';
let _mmmPeStrike      = 'atm';
let _mmmAtm           = 0;
let _mmmPollHandle    = null;
let _mmmCeLastLiveTickMs = 0;
let _mmmPeLastLiveTickMs = 0;
let _mmmLastTickTime  = 0;         // throttle for MMM live chart updates
let _mmmRefreshSeq    = 0;         // last requested MMM refresh id
let _mmmWsSessionSeq  = 0;
let _mmmGridDrawn     = new Map(); // key: "row_col_target" → [{line, series}]
let _mmmGridSelections = new Map();
let _mmmExpiryCache    = {};
let _mmmSnapshotPersistHandle = 0;
const _MMM_LIVE_QUOTE_FRESH_MS = 4500;
const _mmmLiveQuoteMeta = {
  CE: { price: 0, updatedAtMs: 0, strike: 0 },
  PE: { price: 0, updatedAtMs: 0, strike: 0 },
};

// Gann Sq9 constants — angle → [row_delta, col_delta] for each ring-step k
const _SQ9_ANGLE_POS = {
  45:  [0, -1],   // straight left (West)
  90:  [-1, -1],  // upper-left diagonal (NW)
  135: [-1,  0],  // straight up (North)
  180: [-1,  1],  // upper-right diagonal (NE)
  225: [ 0,  1],  // straight right (East)
  270: [ 1,  1],  // lower-right diagonal (SE)
  315: [ 1,  0],  // straight down (South)
  360: [ 1, -1],  // lower-left diagonal (SW)
};
const _SQ9_CARDINAL = new Set([90, 180, 270, 360]); // diagonal corners → green cells

const _MMM_CHART_OPTS = {
  layout:   { background: { color: '#0d1120' }, textColor: '#9ca3af' },
  grid:     { vertLines: { color: 'rgba(255,255,255,0.04)' }, horzLines: { color: 'rgba(255,255,255,0.04)' } },
  timeScale:{ timeVisible: true, secondsVisible: false, borderColor: '#1f2937', rightOffset: 5 },
  rightPriceScale: { borderColor: '#1f2937', scaleMargins: { top: 0.08, bottom: 0.08 } },
  crosshair:{ mode: 1 },
};

const _MMM_STATE_KEY = 'mmmState.v1';
const _MMM_SNAPSHOT_KEY = 'mmmSnapshot.v1';
const _MMM_SPOT_SOURCES = new Set(['idx5min', 'ce5min', 'pe5min', 'manual']);

function _mmmStateSym(sym = _mmmSym) {
  return ['NIFTY', 'SENSEX', 'BANKNIFTY'].includes(sym) ? sym : _mmmSym;
}

function _mmmNormalizeSpotSource(value) {
  if (value === 'idx15min') return 'idx5min';
  return _MMM_SPOT_SOURCES.has(value) ? value : 'idx5min';
}

function _mmmSymbolSpotSource(sym = _mmmSym) {
  return _mmmNormalizeSpotSource(_mmmSpotSourcesBySym?.[sym] || 'idx5min');
}

function _mmmRememberSpotSource(sym = _mmmSym, source = _mmmSpotSource) {
  const key = _mmmStateSym(sym);
  _mmmSpotSourcesBySym[key] = _mmmNormalizeSpotSource(source);
}

function _mmmNormalizeStrikeValue(value) {
  if (value === 'atm') return 'atm';
  const strike = Number(value);
  return Number.isFinite(strike) && strike > 0 ? String(Math.round(strike)) : 'atm';
}

function _mmmSymbolManualSeed(sym = _mmmSym) {
  const key = _mmmStateSym(sym);
  return String(_mmmManualSeedsBySym?.[key] || '');
}

function _mmmRememberManualSeed(sym = _mmmSym, value = _mmmManualSeed) {
  const key = _mmmStateSym(sym);
  const manual = String(value || '').trim();
  const numeric = Number(manual);
  if (Number.isFinite(numeric) && numeric > 0) _mmmManualSeedsBySym[key] = manual;
  else delete _mmmManualSeedsBySym[key];
}

function _mmmSymbolStrike(side, sym = _mmmSym) {
  const key = _mmmStateSym(sym);
  const prefs = _mmmStrikePrefsBySym?.[key] || {};
  return _mmmNormalizeStrikeValue(side === 'ce' ? prefs.ce : prefs.pe);
}

function _mmmRememberStrike(side, value, sym = _mmmSym) {
  const key = _mmmStateSym(sym);
  const normalized = _mmmNormalizeStrikeValue(value);
  const prefs = _mmmStrikePrefsBySym[key] || { ce: 'atm', pe: 'atm' };
  if (side === 'ce') prefs.ce = normalized;
  else prefs.pe = normalized;
  if (prefs.ce === 'atm' && prefs.pe === 'atm') delete _mmmStrikePrefsBySym[key];
  else _mmmStrikePrefsBySym[key] = prefs;
}

function _mmmSyncSymbolInputs(sym = _mmmSym) {
  const key = _mmmStateSym(sym);
  _mmmSpotSource = _mmmSymbolSpotSource(key);
  _mmmManualSeed = _mmmSymbolManualSeed(key);
  _mmmCeStrike = _mmmSymbolStrike('ce', key);
  _mmmPeStrike = _mmmSymbolStrike('pe', key);
}

function _mmmActiveChartTarget(source = _mmmSpotSource) {
  const normalized = _mmmNormalizeSpotSource(source);
  if (normalized === 'ce5min') return 'ce';
  if (normalized === 'pe5min') return 'pe';
  return 'index';
}

function _mmmManualSeedNumber() {
  const value = Number(_mmmManualSeed || document.getElementById('mmmManualSeedInput')?.value || 0);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function _mmmToggleManualSeedUi() {
  const isManual = _mmmSpotSource === 'manual';
  const input = document.getElementById('mmmManualSeedInput');
  const button = document.getElementById('mmmManualSeedApply');
  if (input) {
    input.style.display = isManual ? '' : 'none';
    input.value = _mmmManualSeed || '';
  }
  if (button) button.style.display = isManual ? '' : 'none';
}

function _mmmCurrentOptionBucketTime() {
  const nowIST = Math.floor(Date.now() / 1000) + IST_OFFSET;
  const bucketSize = _mmmInterval * 60;
  return Math.floor(nowIST / bucketSize) * bucketSize;
}

function _mmmResolveSelectedOptionStrike(optionType) {
  const spot = _mmmSpotPrice || 0;
  const atmStrike = _mmmAtm || Math.round(spot / 100) * 100;
  if (optionType === 'CE') return _mmmCeStrike === 'atm' ? atmStrike : Number(_mmmCeStrike || 0);
  return _mmmPeStrike === 'atm' ? atmStrike : Number(_mmmPeStrike || 0);
}

function _mmmUpsertOptionBar(history, ltp) {
  if (!(ltp > 0)) return null;
  const bucketTime = _mmmCurrentOptionBucketTime();
  if (history.length && history[history.length - 1].time === bucketTime) {
    const current = history[history.length - 1];
    history[history.length - 1] = {
      time: bucketTime,
      open: current.open,
      high: Math.max(current.high, ltp),
      low: Math.min(current.low, ltp),
      close: ltp,
    };
  } else {
    history.push({ time: bucketTime, open: ltp, high: ltp, low: ltp, close: ltp });
    if (history.length > 500) history.shift();
  }
  return history[history.length - 1] || null;
}

function _mmmApplyOptionLtp(optionType, strike, ltp, source = 'poll') {
  const targetStrike = Number(_mmmResolveSelectedOptionStrike(optionType) || 0);
  const incomingStrike = Number(strike || 0);
  const price = Number(ltp || 0);
  if (!(targetStrike > 0) || !(incomingStrike > 0) || targetStrike !== incomingStrike || !(price > 0)) return false;

  const isCe = optionType === 'CE';
  const history = isCe ? _mmmCeHistory : _mmmPeHistory;
  const series = isCe ? _mmmCeSeries : _mmmPeSeries;
  const label = document.getElementById(isCe ? 'mmmCeLtp' : 'mmmPeLtp');
  if (label) label.textContent = price.toFixed(2);

  const bar = _mmmUpsertOptionBar(history, price);
  if (series && bar && _activeTradeTab === 'mmm') safeUpdate(series, bar);

  if (source === 'ws') {
    if (_mmmLiveQuoteMeta[optionType]) {
      _mmmLiveQuoteMeta[optionType] = {
        price,
        updatedAtMs: Date.now(),
        strike: incomingStrike,
      };
    }
    if (isCe) _mmmCeLastLiveTickMs = Date.now();
    else _mmmPeLastLiveTickMs = Date.now();
  }
  return true;
}

function mmmManualSeedKeydown(event) {
  if (event.key === 'Enter') {
    event.preventDefault();
    mmmApplyManualSeed();
  }
}

async function mmmApplyManualSeed() {
  const input = document.getElementById('mmmManualSeedInput');
  const manualValue = Number(input?.value || 0);
  if (!(manualValue > 0)) return;
  _mmmManualSeed = String(manualValue);
  _mmmRememberManualSeed(_mmmSym, _mmmManualSeed);
  _mmmSpotSource = 'manual';
  const sourceSel = document.getElementById('mmmSpotSource');
  if (sourceSel) sourceSel.value = 'manual';
  _mmmToggleManualSeedUi();
  _mmmPersistState();
  await mmmRefresh('manual');
}

function _mmmNormalizeGridTarget(target) {
  return ['index', 'ce', 'pe'].includes(target) ? target : null;
}

function _mmmNormalizeGridSym(sym = _mmmSym) {
  return ['NIFTY', 'SENSEX', 'BANKNIFTY'].includes(sym) ? sym : _mmmSym;
}

function _mmmGridDrawKey(row, col, target, sym = _mmmSym, spotSource = _mmmSpotSource) {
  const normalizedTarget = _mmmNormalizeGridTarget(target);
  if (!normalizedTarget) return '';
  return _mmmNormalizeGridSym(sym) + '_' + _mmmNormalizeSpotSource(spotSource) + '_' + row + '_' + col + '_' + normalizedTarget;
}

function _mmmSelectionMatchesContext(selection, sym = _mmmSym, spotSource = _mmmSpotSource) {
  if (!selection) return false;
  if (_mmmNormalizeGridSym(selection.sym) !== _mmmNormalizeGridSym(sym)) return false;
  return !!_mmmNormalizeGridTarget(selection.target);
}

function _mmmResetChartSelections(target) {
  const normalizedTarget = _mmmNormalizeGridTarget(target);
  if (!normalizedTarget) return;
  Array.from(_mmmGridSelections.entries()).forEach(([key, selection]) => {
    if (_mmmNormalizeGridTarget(selection?.target) !== normalizedTarget) return;
    if (_mmmNormalizeGridSym(selection?.sym) !== _mmmNormalizeGridSym(_mmmSym)) return;
    _mmmGridSelections.delete(key);
  });
  Array.from(_mmmGridDrawn.entries()).forEach(([key, items]) => {
    const first = (items || [])[0];
    const series = first?.series;
    const matchesTarget = normalizedTarget === 'ce'
      ? series === _mmmCeSeries
      : normalizedTarget === 'pe'
        ? series === _mmmPeSeries
        : series === _mmmCandleSeries;
    if (!matchesTarget) return;
    (items || []).forEach(item => {
      try { item.series.removePriceLine(item.line); } catch (e) {}
    });
    _mmmGridDrawn.delete(key);
  });
  if (_mmmSpotPrice > 0) _mmmRenderSq9Grid(_mmmSpotPrice);
  _mmmPersistState();
}

function mmmResetCeLines() {
  _mmmResetChartSelections('ce');
}

function mmmResetIndexLines() {
  _mmmResetChartSelections('index');
}

function mmmResetPeLines() {
  _mmmResetChartSelections('pe');
}

function _mmmGridKey(row, col) {
  return row + '_' + col;
}

function _mmmGetSnapshot() {
  try {
    const raw = localStorage.getItem(_MMM_SNAPSHOT_KEY);
    if (!raw) return null;
    return JSON.parse(raw);
  } catch (e) {
    return null;
  }
}

function _mmmPersistSnapshot() {
  try {
    const snapshot = {
      sym: _mmmSym,
      interval: _mmmInterval,
      spotSource: _mmmSpotSource,
      spotPrice: _mmmSpotPrice,
      atm: _mmmAtm,
      indexHistory: _mmmIndexHistory,
      ceHistory: _mmmCeHistory,
      peHistory: _mmmPeHistory,
      ceStrike: _mmmCeStrike,
      peStrike: _mmmPeStrike,
      manualSeed: _mmmManualSeed,
      spotDisplay: document.getElementById('mmmSpotDisplay')?.textContent || '--',
      seedBadge: document.getElementById('mmmSeedBadge')?.textContent || 'Seed: --',
      beAtm: document.getElementById('mmmBeAtm')?.textContent || '--',
      beX: document.getElementById('mmmBeStraddle')?.textContent || '--',
      beUp: document.getElementById('mmmBeUp')?.textContent || '--',
      beDn: document.getElementById('mmmBeDn')?.textContent || '--',
      ceLtp: document.getElementById('mmmCeLtp')?.textContent || '--',
      peLtp: document.getElementById('mmmPeLtp')?.textContent || '--',
      signalHtml: document.getElementById('mmmSignalList')?.innerHTML || '',
    };
    localStorage.setItem(_MMM_SNAPSHOT_KEY, JSON.stringify(snapshot));
  } catch (e) {}
}

function _mmmScheduleSnapshotPersist() {
  if (_mmmSnapshotPersistHandle) return;
  _mmmSnapshotPersistHandle = setTimeout(() => {
    _mmmSnapshotPersistHandle = 0;
    _mmmPersistSnapshot();
  }, 250);
}

function _mmmApplySnapshot(snapshot) {
  if (!snapshot || snapshot.sym !== _mmmSym) return false;
  const snapshotSource = _mmmNormalizeSpotSource(snapshot.spotSource || 'idx5min');
  const sourceMatches = snapshotSource === _mmmSpotSource;

  if (Number.isFinite(Number(snapshot.spotPrice)) && Number(snapshot.spotPrice) > 0) {
    _mmmSpotPrice = Number(snapshot.spotPrice);
  }
  if (Number.isFinite(Number(snapshot.atm)) && Number(snapshot.atm) > 0) {
    _mmmAtm = Number(snapshot.atm);
  }
  if (snapshot.ceStrike) {
    _mmmCeStrike = _mmmNormalizeStrikeValue(snapshot.ceStrike);
    _mmmRememberStrike('ce', _mmmCeStrike, _mmmSym);
  }
  if (snapshot.peStrike) {
    _mmmPeStrike = _mmmNormalizeStrikeValue(snapshot.peStrike);
    _mmmRememberStrike('pe', _mmmPeStrike, _mmmSym);
  }
  if (snapshot.manualSeed) {
    _mmmManualSeed = String(snapshot.manualSeed);
    _mmmRememberManualSeed(_mmmSym, _mmmManualSeed);
  }

  if (Array.isArray(snapshot.indexHistory) && snapshot.indexHistory.length && _mmmCandleSeries) {
    _mmmIndexHistory = snapshot.indexHistory;
    _mmmCandleSeries.setData(_mmmIndexHistory);
    _mmmLastCandle = _mmmIndexHistory[_mmmIndexHistory.length - 1] || null;
  }
  if (Array.isArray(snapshot.ceHistory) && snapshot.ceHistory.length && _mmmCeSeries) {
    _mmmCeHistory = snapshot.ceHistory;
    _mmmCeSeries.setData(_mmmCeHistory);
  }
  if (Array.isArray(snapshot.peHistory) && snapshot.peHistory.length && _mmmPeSeries) {
    _mmmPeHistory = snapshot.peHistory;
    _mmmPeSeries.setData(_mmmPeHistory);
  }

  if (document.getElementById('mmmSpotDisplay')) document.getElementById('mmmSpotDisplay').textContent = sourceMatches ? (snapshot.spotDisplay || (_mmmSpotPrice ? _mmmSpotPrice.toFixed(2) : '--')) : (_mmmSpotPrice ? _mmmSpotPrice.toFixed(2) : '--');
  if (document.getElementById('mmmSeedBadge')) document.getElementById('mmmSeedBadge').textContent = sourceMatches ? (snapshot.seedBadge || 'Seed: --') : 'Seed: --';
  if (document.getElementById('mmmBeAtm')) document.getElementById('mmmBeAtm').textContent = snapshot.beAtm || '--';
  if (document.getElementById('mmmBeStraddle')) document.getElementById('mmmBeStraddle').textContent = snapshot.beX || '--';
  if (document.getElementById('mmmBeUp')) document.getElementById('mmmBeUp').textContent = snapshot.beUp || '--';
  if (document.getElementById('mmmBeDn')) document.getElementById('mmmBeDn').textContent = snapshot.beDn || '--';
  if (document.getElementById('mmmCeLtp')) document.getElementById('mmmCeLtp').textContent = snapshot.ceLtp || '--';
  if (document.getElementById('mmmPeLtp')) document.getElementById('mmmPeLtp').textContent = snapshot.peLtp || '--';
  if (document.getElementById('mmmSignalList')) document.getElementById('mmmSignalList').innerHTML = sourceMatches ? (snapshot.signalHtml || '') : '';

  const beUp = Number(snapshot.beUp);
  const beDn = Number(snapshot.beDn);
  if (_mmmCandleSeries && beUp > 0 && beDn > 0 && !_mmmBeLines.length) {
    try {
      _mmmBeLines = [
        _mmmCandleSeries.createPriceLine({ price: beUp, color: '#f59e0b', lineWidth: 1, lineStyle: 1, title: 'BE+', axisLabelVisible: true }),
        _mmmCandleSeries.createPriceLine({ price: beDn, color: '#f59e0b', lineWidth: 1, lineStyle: 1, title: 'BE-', axisLabelVisible: true }),
      ];
    } catch (e) {}
  }

  if (_mmmSpotPrice > 0) _mmmRenderSq9Grid(_mmmSpotPrice);
  return true;
}

async function _mmmFetchSeedFallback(src, requestedSym = _mmmSym, requestedInterval = _mmmInterval, requestSeq = _mmmRefreshSeq) {
  try {
    if (src === 'idx5min') {
      const r = await fetch(`/api/gann/seed?symbol=${requestedSym}`);
      if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return 0;
      if (!r.ok) return 0;
      const d = await r.json();
      if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return 0;
      const seedValue = typeof d.seed === 'object' && d.seed !== null ? d.seed.price : d.seed;
      return Number(seedValue || 0);
    }

    const r = await fetch(`/api/gann/breakeven?symbol=${requestedSym}`);
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return 0;
    if (!r.ok) return 0;
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return 0;
    if (d.atm_strike) _mmmAtm = d.atm_strike;
    return Number(src === 'ce5min' ? d.ce_ltp : d.pe_ltp || 0);
  } catch (e) {
    return 0;
  }
}

async function _mmmFetchPremiumChartFallback(requestedSym = _mmmSym) {
  try {
    const r = await fetch(`/api/gann/premium-chart?symbol=${requestedSym}`);
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    return null;
  }
}

function _mmmBuildPremiumFallbackCandles(history, key) {
  if (!Array.isArray(history) || !history.length) return [];
  let prevClose = null;
  return history
    .filter(point => Number.isFinite(Number(point?.time)) && Number.isFinite(Number(point?.[key])) && Number(point[key]) > 0)
    .map(point => {
      const close = Number(point[key]);
      const open = prevClose ?? close;
      prevClose = close;
      return {
        time: Number(point.time),
        open,
        high: Math.max(open, close),
        low: Math.min(open, close),
        close,
      };
    });
}

function _mmmSetIndexChartNotice(message) {
  const host = document.getElementById('mmmIndexChart');
  if (!host) return;
  host.style.position = 'relative';
  let notice = host.querySelector('.mmm-chart-notice');
  if (!message) {
    if (notice) notice.remove();
    return;
  }
  if (!notice) {
    notice = document.createElement('div');
    notice.className = 'mmm-chart-notice';
    notice.style.position = 'absolute';
    notice.style.inset = '0';
    notice.style.zIndex = '5';
    notice.style.display = 'flex';
    notice.style.alignItems = 'flex-start';
    notice.style.justifyContent = 'flex-start';
    notice.style.textAlign = 'left';
    notice.style.padding = '18px 20px';
    notice.style.color = 'var(--text)';
    notice.style.fontSize = '14px';
    notice.style.fontWeight = '600';
    notice.style.lineHeight = '1.5';
    notice.style.background = 'linear-gradient(180deg, rgba(11,15,26,0.56), rgba(11,15,26,0.82))';
    notice.style.backdropFilter = 'blur(1px)';
    notice.style.textShadow = '0 1px 0 rgba(0,0,0,0.35)';
    notice.style.pointerEvents = 'none';
    host.appendChild(notice);
  }
  notice.textContent = message;
}

function _mmmDisposeChartInstance(chart) {
  if (!chart) return;
  try { chart.remove(); } catch (e) {}
}

function _mmmEnsureChartInstances(rebuild = false) {
  if (!window.LightweightCharts) return false;

  if (rebuild) {
    if (_mmmSlPlace) _mmmCancelSlPlace(true);
    _mmmDisposeChartInstance(_mmmChart);
    _mmmDisposeChartInstance(_mmmCeChart);
    _mmmDisposeChartInstance(_mmmPeChart);
    _mmmChart = null;
    _mmmCeChart = null;
    _mmmPeChart = null;
    _mmmCandleSeries = null;
    _mmmCeSeries = null;
    _mmmPeSeries = null;
    _mmmClearAllTradeSlLines();
  }

  const idxEl = document.getElementById('mmmIndexChart');
  if (idxEl && !_mmmChart) {
    _mmmChart = LightweightCharts.createChart(idxEl, {
      ...JSON.parse(JSON.stringify(_MMM_CHART_OPTS)),
      autoSize: true,
      height: 420,
    });
    _mmmCandleSeries = _mmmChart.addCandlestickSeries({
      upColor: '#22c55e', downColor: '#ef4444',
      borderUpColor: '#22c55e', borderDownColor: '#ef4444',
      wickUpColor: '#22c55e', wickDownColor: '#ef4444',
    });
  }

  const ceEl = document.getElementById('mmmCeChart');
  if (ceEl && !_mmmCeChart) {
    _mmmCeChart = LightweightCharts.createChart(ceEl, {
      ...JSON.parse(JSON.stringify(_MMM_CHART_OPTS)),
      autoSize: true,
      height: 198,
    });
    _mmmCeSeries = _mmmCeChart.addCandlestickSeries({
      upColor: '#22c55e', downColor: '#ef4444',
      borderUpColor: '#22c55e', borderDownColor: '#ef4444',
      wickUpColor: '#22c55e', wickDownColor: '#ef4444',
    });
  }

  const peEl = document.getElementById('mmmPeChart');
  if (peEl && !_mmmPeChart) {
    _mmmPeChart = LightweightCharts.createChart(peEl, {
      ...JSON.parse(JSON.stringify(_MMM_CHART_OPTS)),
      autoSize: true,
      height: 198,
    });
    _mmmPeSeries = _mmmPeChart.addCandlestickSeries({
      upColor: '#22c55e', downColor: '#ef4444',
      borderUpColor: '#22c55e', borderDownColor: '#ef4444',
      wickUpColor: '#22c55e', wickDownColor: '#ef4444',
    });
  }

  _mmmBindTradeSlHandlers();
  return !!(_mmmChart && _mmmCandleSeries && _mmmCeChart && _mmmCeSeries && _mmmPeChart && _mmmPeSeries);
}

function _mmmClearSq9GridUi() {
  const gridEl = document.getElementById('mmmSq9GridEl');
  if (gridEl) gridEl.innerHTML = '';
  const rEl = document.getElementById('mmmRsR');
  if (rEl) rEl.textContent = '--';
  const sEl = document.getElementById('mmmRsS');
  if (sEl) sEl.textContent = '--';
}

function _mmmClearSeedDerivedUi(signalMessage = '') {
  _mmmLevels = [];
  if (document.getElementById('mmmSeedBadge')) document.getElementById('mmmSeedBadge').textContent = 'Seed: --';
  _mmmRenderLevelsTable([]);
  _mmmClearSq9GridUi();
  if (document.getElementById('mmmSignalList')) {
    document.getElementById('mmmSignalList').innerHTML = signalMessage
      ? `<div class="gann-empty">${signalMessage}</div>`
      : '';
  }
}

function _mmmApplyPremiumChartFallback(snapshot, options = {}) {
  if (!snapshot) return false;
  if (!_mmmAtm && snapshot.atm_strike) _mmmAtm = snapshot.atm_strike;

  const allowCe = options.ce !== false;
  const allowPe = options.pe !== false;
  const canUseCe = allowCe && (_mmmCeStrike === 'atm' || Number(_mmmCeStrike || 0) === Number(snapshot.atm_strike || 0));
  const canUsePe = allowPe && (_mmmPeStrike === 'atm' || Number(_mmmPeStrike || 0) === Number(snapshot.atm_strike || 0));
  let applied = false;

  if (canUseCe) {
    const ceCandles = _mmmBuildPremiumFallbackCandles(snapshot.history, 'ce');
    if (ceCandles.length && _mmmCeSeries) {
      _mmmCeHistory = ceCandles;
      _mmmCeSeries.setData([..._mmmCeHistory]);
      applied = true;
    }
    if (Number(snapshot.ce_ltp) > 0) {
      document.getElementById('mmmCeLtp').textContent = Number(snapshot.ce_ltp).toFixed(2);
      applied = true;
    }
  }

  if (canUsePe) {
    const peCandles = _mmmBuildPremiumFallbackCandles(snapshot.history, 'pe');
    if (peCandles.length && _mmmPeSeries) {
      _mmmPeHistory = peCandles;
      _mmmPeSeries.setData([..._mmmPeHistory]);
      applied = true;
    }
    if (Number(snapshot.pe_ltp) > 0) {
      document.getElementById('mmmPeLtp').textContent = Number(snapshot.pe_ltp).toFixed(2);
      applied = true;
    }
  }

  if (applied) _mmmPersistSnapshot();
  return applied;
}

function _mmmIsLatestRefresh(refreshId) {
  return refreshId === _mmmRefreshSeq;
}

function _mmmMatchesRequest(requestedSym, requestedInterval, requestSeq) {
  return requestedSym === _mmmSym && requestedInterval === _mmmInterval && requestSeq === _mmmRefreshSeq;
}

function _mmmPersistState() {
  try {
    _mmmRememberSpotSource(_mmmSym, _mmmSpotSource);
    _mmmRememberManualSeed(_mmmSym, _mmmManualSeed);
    _mmmRememberStrike('ce', _mmmCeStrike, _mmmSym);
    _mmmRememberStrike('pe', _mmmPeStrike, _mmmSym);
    localStorage.setItem(_MMM_STATE_KEY, JSON.stringify({
      sym: _mmmSym,
      interval: _mmmInterval,
      spotSource: _mmmSpotSource,
      spotSources: _mmmSpotSourcesBySym,
      manualSeeds: _mmmManualSeedsBySym,
      manualSeed: _mmmManualSeed,
      lineLabelsVisible: _mmmLineLabelsVisible,
      strikePrefs: _mmmStrikePrefsBySym,
      ceStrike: _mmmCeStrike,
      peStrike: _mmmPeStrike,
      gridSelections: Array.from(_mmmGridSelections.values()).map(selection => ({
        row: selection.row,
        col: selection.col,
        price: selection.price,
        angle: selection.angle,
        dirNum: selection.dirNum,
        isCenter: !!selection.isCenter,
        target: selection.target,
        sym: _mmmNormalizeGridSym(selection.sym),
        spotSource: _mmmNormalizeSpotSource(selection.spotSource),
      })),
    }));
  } catch (e) {}
}

function _mmmRestoreState() {
  try {
    const raw = localStorage.getItem(_MMM_STATE_KEY);
    if (!raw) return;
    const state = JSON.parse(raw);
    if (['NIFTY', 'SENSEX', 'BANKNIFTY'].includes(state?.sym)) _mmmSym = state.sym;
    if ([5, 15].includes(Number(state?.interval))) _mmmInterval = Number(state.interval);
    _mmmSpotSourcesBySym = {};
    _mmmManualSeedsBySym = {};
    _mmmStrikePrefsBySym = {};
    ['NIFTY', 'SENSEX', 'BANKNIFTY'].forEach(sym => {
      const src = _mmmNormalizeSpotSource(state?.spotSources?.[sym]);
      if (src) _mmmSpotSourcesBySym[sym] = src;
      _mmmRememberManualSeed(sym, state?.manualSeeds?.[sym]);
      const strikePref = state?.strikePrefs?.[sym] || {};
      _mmmRememberStrike('ce', strikePref.ce, sym);
      _mmmRememberStrike('pe', strikePref.pe, sym);
    });
    if (['NIFTY', 'SENSEX', 'BANKNIFTY'].includes(state?.sym) && state?.spotSource) {
      _mmmSpotSourcesBySym[state.sym] = _mmmNormalizeSpotSource(state.spotSource);
    }
    if (['NIFTY', 'SENSEX', 'BANKNIFTY'].includes(state?.sym)) {
      _mmmRememberManualSeed(state.sym, state?.manualSeed);
      _mmmRememberStrike('ce', state?.ceStrike, state.sym);
      _mmmRememberStrike('pe', state?.peStrike, state.sym);
    }
    _mmmSyncSymbolInputs(_mmmSym);
    _mmmLineLabelsVisible = !!state?.lineLabelsVisible;
    try {
      const savedOb = localStorage.getItem('mmmObVisible');
      if (savedOb === '0') _mmmObVisible = false;
      if (savedOb === '1') _mmmObVisible = true;
    } catch (e) {}

    _mmmGridSelections = new Map();
    if (!Array.isArray(state?.gridSelections)) return;
    state.gridSelections.forEach(sel => {
      if (!Number.isFinite(Number(sel?.row)) || !Number.isFinite(Number(sel?.col))) return;
      if (!Number.isFinite(Number(sel?.price)) || !Number.isFinite(Number(sel?.angle))) return;
      const row = Number(sel.row);
      const col = Number(sel.col);
      const selectionSym = _mmmNormalizeGridSym(sel?.sym || state?.sym || _mmmSym);
      const selectionSpotSource = _mmmNormalizeSpotSource(sel?.spotSource || state?.spotSource || _mmmSymbolSpotSource(selectionSym));
      const targets = new Set();
      const directTarget = _mmmNormalizeGridTarget(sel?.target);
      if (directTarget) targets.add(directTarget);
      if (sel?.targets?.index || sel?.drawTarget === 'index') targets.add('index');
      const legacyOptionTarget = sel?.targets?.option ? _mmmActiveChartTarget(state?.spotSource) : null;
      if (legacyOptionTarget && legacyOptionTarget !== 'index') targets.add(legacyOptionTarget);

      targets.forEach(target => {
        const key = _mmmGridDrawKey(row, col, target, selectionSym, selectionSpotSource);
        _mmmGridSelections.set(key, {
          row,
          col,
          price: Number(sel.price),
          angle: Number(sel.angle),
          dirNum: Number(sel?.dirNum) ? 1 : 0,
          isCenter: !!sel?.isCenter,
          target,
          sym: selectionSym,
          spotSource: selectionSpotSource,
        });
      });
    });
  } catch (e) {
    _mmmGridSelections = new Map();
  }
}

function _mmmApplyStateToUi() {
  document.querySelectorAll('.trade-sym-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.symbol === _mmmSym);
    btn.setAttribute('aria-pressed', btn.dataset.symbol === _mmmSym ? 'true' : 'false');
  });
  document.querySelectorAll('.mmm-int-btn').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.int) === _mmmInterval);
  });

  const sourceSel = document.getElementById('mmmSpotSource');
  if (sourceSel && _MMM_SPOT_SOURCES.has(_mmmSpotSource)) sourceSel.value = _mmmSpotSource;
  const manualSeedInput = document.getElementById('mmmManualSeedInput');
  if (manualSeedInput) manualSeedInput.value = _mmmManualSeed;
  _mmmToggleManualSeedUi();
  const ceSel = document.getElementById('mmmCeStrikeSelect');
  if (ceSel) ceSel.value = _mmmCeStrike;
  const peSel = document.getElementById('mmmPeStrikeSelect');
  if (peSel) peSel.value = _mmmPeStrike;
  _mmmRefreshLineLabelUi();
}

function _mmmClearBreakevenLines() {
  (_mmmBeLines || []).forEach(item => {
    const series = item?.series || _mmmCandleSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmBeLines = [];
}

function _mmmClearOrderBlockLines() {
  (_mmmObLines || []).forEach(item => {
    const series = item?.series || _mmmCandleSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmObLines = [];
}

function _mmmObOiShort(oi) {
  if (!oi || !oi.available) return 'OI --';
  const label = String(oi.label || 'NO_OI');
  if (label === 'PE_BUILDUP') return `PE↑ ${Number(oi.ratio || 0).toFixed(2)}x`;
  if (label === 'CE_BUILDUP') return `CE↑ ${Number(oi.ratio || 0).toFixed(2)}x`;
  if (label === 'PE_HEAVY') return `PE ${Number(oi.ratio || 0).toFixed(2)}x`;
  if (label === 'CE_HEAVY') return `CE ${Number(oi.ratio || 0).toFixed(2)}x`;
  if (label === 'FIGHT') return 'FIGHT';
  if (label === 'BALANCED') return 'BAL';
  return label;
}

function _mmmObDecisionActionClass(action) {
  const a = String(action || 'WAIT').toUpperCase();
  if (a === 'BUY_CE' || a === 'PREPARE_CE') return 'go-ce';
  if (a === 'BUY_PE' || a === 'PREPARE_PE') return 'go-pe';
  return 'go-wait';
}

function _mmmFocusBlocksFromDecision(blocks, decision) {
  const rows = Array.isArray(blocks) ? blocks : [];
  if (!rows.length) return [];
  const inZone = rows.filter(b => b.in_zone);
  if (inZone.length) return inZone.slice(0, 2);

  const focus = [];
  const supportPx = Number(decision?.support?.price);
  const resistPx = Number(decision?.resistance?.price);
  const pickNear = (px, type) => {
    if (!(px > 0)) return null;
    return rows
      .filter(b => b.ob_type === type)
      .sort((a, b) => Math.abs(((a.zone_low + a.zone_high) / 2) - px) - Math.abs(((b.zone_low + b.zone_high) / 2) - px))[0] || null;
  };
  const dem = pickNear(supportPx, 'bullish');
  const sup = pickNear(resistPx, 'bearish');
  if (dem) focus.push(dem);
  if (sup && sup !== dem) focus.push(sup);
  if (focus.length) return focus;
  return rows.slice().sort((a, b) => Number(a.distance || 0) - Number(b.distance || 0)).slice(0, 2);
}

function _mmmRenderObStrip(blocks, decision = null) {
  const strip = document.getElementById('mmmObStrip');
  if (!strip) return;
  const rows = Array.isArray(blocks) ? blocks : [];
  const d = decision || _mmmObDecision || null;
  if (!rows.length && !d) {
    strip.innerHTML = '<div class="mmm-ob-strip-empty">No trade suggestion yet.</div>';
    return;
  }

  const action = d?.action_label || d?.action || 'WAIT';
  const actionCls = _mmmObDecisionActionClass(d?.action);
  const conf = d?.confidence || 'LOW';
  const bias = d?.bias || 'NEUTRAL';
  const support = d?.support;
  const resistance = d?.resistance;

  const levels = [];
  if (support) {
    const src = support.source ? ` · ${support.source}` : '';
    levels.push(`<div class="mmm-ob-level bullish"><span>Support</span><strong>${Number(support.price).toFixed(0)}</strong><em>${Number(support.distance).toFixed(0)} pt below${src}</em></div>`);
  }
  if (resistance) {
    const src = resistance.source ? ` · ${resistance.source}` : '';
    levels.push(`<div class="mmm-ob-level bearish"><span>Resistance</span><strong>${Number(resistance.price).toFixed(0)}</strong><em>${Number(resistance.distance).toFixed(0)} pt above${src}</em></div>`);
  }

  const plan = d?.premium_plan;
  const strikeLbl = plan?.label || (plan ? `${Number(plan.strike || 0).toFixed(0)} ${plan.side}` : '');
  const gannHigh = Number(plan?.gann_high || 0);
  const upsidePts = Number(plan?.upside_pts || 0);
  const planHtml = plan ? `
    <div class="mmm-ob-plan">
      <div class="mmm-ob-plan-title">${strikeLbl} scalp (+${Number(d?.target_premium_pts?.t1 || 20).toFixed(0)} / +${Number(d?.target_premium_pts?.t2 || 50).toFixed(0)} pts)${plan.expiry ? ` · ${plan.expiry}` : ''}${gannHigh > 0 ? ` · Gann high ${gannHigh.toFixed(0)}` : ''}${upsidePts > 0 ? ` · +${upsidePts.toFixed(0)} upside` : ''}</div>
      <div class="mmm-ob-plan-row">
        <span>Strike <b>${Number(plan.strike || 0).toFixed(0)} ${plan.side || ''}</b></span>
        <span>Entry <b>${Number(plan.entry).toFixed(2)}</b></span>
        <span>T1 <b>${Number(plan.t1).toFixed(2)}</b></span>
        <span>T2 <b>${Number(plan.t2).toFixed(2)}</b></span>
        <span>SL <b>${Number(plan.sl).toFixed(2)}</b></span>
      </div>
    </div>` : '';

  const scalpPill = d?.scalp_label
    ? `Scalp ${d.scalp_label}`
    : `Scalp ${Number(d?.target_premium_pts?.t1 || 20).toFixed(0)}-${Number(d?.target_premium_pts?.t2 || 50).toFixed(0)}`;
  const rev = d?.reversal;
  const revPill = rev && typeof rev.score === 'number'
    ? `<span class="mmm-ob-pill">Rev ${rev.score}/5</span>`
    : '';

  strip.innerHTML = `
    <div class="mmm-ob-decision ${actionCls}">
      <div class="mmm-ob-decision-top">
        <div class="mmm-ob-action">${action}</div>
        <div class="mmm-ob-meta-pills">
          <span class="mmm-ob-pill">Bias ${bias}</span>
          <span class="mmm-ob-pill">Conf ${conf}</span>
          <span class="mmm-ob-pill">${scalpPill}</span>
          ${revPill}
        </div>
      </div>
      <div class="mmm-ob-headline">${d?.headline || 'Waiting for setup'}</div>
      ${planHtml}
      <div class="mmm-ob-why"><b>Why:</b> ${d?.why || '—'}</div>
      <div class="mmm-ob-next"><b>Next:</b> ${d?.next || '—'}</div>
      <div class="mmm-ob-avoid"><b>Avoid:</b> ${d?.avoid || '—'}</div>
      ${levels.length ? `<div class="mmm-ob-levels">${levels.join('')}</div>` : ''}
    </div>
  `;
}

function _mmmDrawOrderBlocks(blocks, decision = null) {
  _mmmClearOrderBlockLines();
  const dec = decision || _mmmObDecision;
  if (!_mmmObVisible || !_mmmCandleSeries) {
    _mmmRenderObStrip(blocks, dec);
    return;
  }
  const rows = _mmmFocusBlocksFromDecision(blocks, dec);
  rows.forEach(b => {
    const isBull = b.ob_type === 'bullish';
    const fresh = !!b.fresh;
    const color = isBull
      ? (fresh ? '#22c55e' : 'rgba(34,197,94,0.55)')
      : (fresh ? '#ef4444' : 'rgba(239,68,68,0.55)');
    const role = isBull ? 'SUPPORT' : 'RESIST';
    const titleHigh = _mmmResolveLineTitle(role);
    const lineStyle = fresh ? 0 : 2;
    const width = b.in_zone ? 2 : 1;
    try {
      const highLine = _mmmCandleSeries.createPriceLine({
        price: Number(b.zone_high),
        color,
        lineWidth: width,
        lineStyle,
        axisLabelVisible: true,
        title: titleHigh,
      });
      const lowLine = _mmmCandleSeries.createPriceLine({
        price: Number(b.zone_low),
        color,
        lineWidth: width,
        lineStyle,
        axisLabelVisible: false,
        title: '',
      });
      _mmmObLines.push({ series: _mmmCandleSeries, line: highLine });
      _mmmObLines.push({ series: _mmmCandleSeries, line: lowLine });
    } catch (e) {}
  });
  _mmmRenderObStrip(blocks, dec);
}

function _mmmPremiumShortChgPct(history, bars = 6) {
  const rows = Array.isArray(history) ? history : [];
  if (rows.length < 3) return null;
  const slice = rows.slice(-Math.max(3, bars));
  const first = Number(slice[0]?.close || slice[0]?.open || 0);
  const last = Number(slice[slice.length - 1]?.close || 0);
  if (!(first > 0) || !(last > 0)) return null;
  return Math.round(((last - first) / first) * 1000) / 10; // 1 decimal
}

async function _mmmFetchOrderBlocks() {
  const requestedSym = _mmmSym;
  const requestSeq = _mmmRefreshSeq;
  try {
    const qs = new URLSearchParams({ symbol: requestedSym });
    const ceShort = _mmmPremiumShortChgPct(_mmmCeHistory, 6);
    const peShort = _mmmPremiumShortChgPct(_mmmPeHistory, 6);
    if (ceShort != null) qs.set('ce_short_chg_pct', String(ceShort));
    if (peShort != null) qs.set('pe_short_chg_pct', String(peShort));
    const r = await fetch(`/api/gann/order-blocks?${qs.toString()}`);
    if (!_mmmMatchesRequest(requestedSym, _mmmInterval, requestSeq)) return;
    if (!r.ok) {
      _mmmObBlocks = [];
      _mmmObDecision = null;
      _mmmClearOrderBlockLines();
      _mmmRenderObStrip([]);
      return;
    }
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, _mmmInterval, requestSeq)) return;
    _mmmObBlocks = Array.isArray(d.blocks) ? d.blocks : [];
    _mmmObDecision = d.decision || null;
    _mmmDrawOrderBlocks(_mmmObBlocks, _mmmObDecision);
  } catch (e) {
    if (!_mmmMatchesRequest(requestedSym, _mmmInterval, requestSeq)) return;
    _mmmObBlocks = [];
    _mmmObDecision = null;
    _mmmClearOrderBlockLines();
    _mmmRenderObStrip([]);
  }
}

function mmmToggleOrderBlocks(forceVisible = null) {
  _mmmObVisible = typeof forceVisible === 'boolean' ? forceVisible : !_mmmObVisible;
  const btn = document.getElementById('mmmObToggle');
  if (btn) {
    btn.textContent = _mmmObVisible ? 'OB On' : 'OB Off';
    btn.classList.toggle('is-active', _mmmObVisible);
  }
  if (_mmmObVisible) _mmmDrawOrderBlocks(_mmmObBlocks, _mmmObDecision);
  else {
    _mmmClearOrderBlockLines();
    _mmmRenderObStrip(_mmmObBlocks, _mmmObDecision);
  }
  try { localStorage.setItem('mmmObVisible', _mmmObVisible ? '1' : '0'); } catch (e) {}
}

function _mmmClearChartOverlayLines() {
  (_mmmGannLines || []).forEach(item => {
    const series = item?.series || _mmmCandleSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmGannLines = [];

  (_mmmSigLines || []).forEach(item => {
    const series = item?.series || _mmmCandleSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmSigLines = [];

  (_mmmCeLines || []).forEach(item => {
    const series = item?.series || _mmmCeSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmCeLines = [];

  (_mmmPeLines || []).forEach(item => {
    const series = item?.series || _mmmPeSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmPeLines = [];
}

function _mmmResolveLineTitle(label = '') {
  return _mmmLineLabelsVisible ? label : '';
}

function _mmmBuildPriceLineOptions(options) {
  const next = { ...options };
  next.title = _mmmResolveLineTitle(options?.title || '');
  return next;
}

function _mmmCreateTrackedPriceLine(series, collection, options) {
  if (!series || !collection) return null;
  const tracked = { series, options: { ...options } };
  try {
    tracked.line = series.createPriceLine(_mmmBuildPriceLineOptions(options));
    collection.push(tracked);
    return tracked.line;
  } catch (e) {
    return null;
  }
}

function _mmmRebuildTrackedLines(collection = []) {
  const rebuilt = [];
  (collection || []).forEach(item => {
    const series = item?.series;
    const options = item?.options;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
    if (!series || !options) return;
    try {
      rebuilt.push({
        series,
        options: { ...options },
        line: series.createPriceLine(_mmmBuildPriceLineOptions(options)),
      });
    } catch (e) {}
  });
  return rebuilt;
}

function _mmmRefreshLineLabelUi() {
  const btn = document.getElementById('mmmLabelToggle');
  if (btn) {
    btn.textContent = _mmmLineLabelsVisible ? 'Labels On' : 'Labels Off';
    btn.classList.toggle('is-active', _mmmLineLabelsVisible);
  }
  const obBtn = document.getElementById('mmmObToggle');
  if (obBtn) {
    obBtn.textContent = _mmmObVisible ? 'OB On' : 'OB Off';
    obBtn.classList.toggle('is-active', _mmmObVisible);
  }
}

function mmmToggleLineLabels(forceVisible = null) {
  _mmmLineLabelsVisible = typeof forceVisible === 'boolean' ? forceVisible : !_mmmLineLabelsVisible;
  _mmmRefreshLineLabelUi();
  _mmmGannLines = _mmmRebuildTrackedLines(_mmmGannLines);
  _mmmCeLines = _mmmRebuildTrackedLines(_mmmCeLines);
  _mmmPeLines = _mmmRebuildTrackedLines(_mmmPeLines);
  _mmmSigLines = _mmmRebuildTrackedLines(_mmmSigLines);
  _mmmBeLines = _mmmRebuildTrackedLines(_mmmBeLines);
  if (_mmmObVisible) _mmmDrawOrderBlocks(_mmmObBlocks, _mmmObDecision);
  _mmmRestoreGridSelections();
  _mmmSyncTradeSlLinesFromPositions();
  _mmmPersistState();
}

function _mmmClearGridLines() {
  _mmmGridDrawn.forEach(items => {
    (items || []).forEach(item => {
      try { item.series.removePriceLine(item.line); } catch (e) {}
    });
  });
  _mmmGridDrawn.clear();
}

function _mmmClearGridTarget(row, col, target, sym = _mmmSym, spotSource = _mmmSpotSource) {
  const drawKey = _mmmGridDrawKey(row, col, target, sym, spotSource);
  const items = _mmmGridDrawn.get(drawKey) || [];
  items.forEach(item => {
    try { item.series.removePriceLine(item.line); } catch (e) {}
  });
  _mmmGridDrawn.delete(drawKey);
}

function _mmmDrawStoredSelection(selection, onlyTarget = null) {
  const isCenter = !!selection.isCenter;
  const direction = selection.dirNum ? 'resistance' : 'support';
  const color = isCenter ? '#60a5fa' : (direction === 'resistance' ? '#ef4444' : '#22c55e');
  const target = _mmmNormalizeGridTarget(selection?.target);
  if (!target) return;
  if (!_mmmSelectionMatchesContext(selection)) return;
  if (onlyTarget && onlyTarget !== target) return;

  const series = target === 'index'
    ? _mmmCandleSeries
    : target === 'ce'
      ? _mmmCeSeries
      : _mmmPeSeries;
  const showOptionLabel = target !== 'index';

  _mmmClearGridTarget(selection.row, selection.col, target, selection.sym, selection.spotSource);
  if (!series) return;

  try {
    const line = series.createPriceLine({
      price: selection.price,
      color,
      lineWidth: 1.5,
      lineStyle: 0,
      axisLabelVisible: true,
      title: showOptionLabel ? String(selection.price.toFixed(0)) : ''
    });
    _mmmGridDrawn.set(_mmmGridDrawKey(selection.row, selection.col, target, selection.sym, selection.spotSource), [{ line, series }]);
  } catch (e) {}
}

function _mmmRestoreGridSelections() {
  _mmmClearGridLines();
  const staleKeys = [];
  _mmmGridSelections.forEach(selection => {
    if (!_mmmSelectionMatchesContext(selection)) return;
    const selectionTarget = _mmmNormalizeGridTarget(selection?.target);
    const selectionPrice = Number(selection?.price || 0);
    if (
      selectionTarget === 'index'
      && _mmmSpotPrice > 0
      && selectionPrice > 0
      && _mmmNormalizeSpotSource(selection?.spotSource) === _mmmNormalizeSpotSource(_mmmSpotSource)
    ) {
      const drift = Math.abs(selectionPrice - _mmmSpotPrice) / Math.max(Math.abs(_mmmSpotPrice), 1);
      if (drift > 0.5) {
        staleKeys.push(_mmmGridDrawKey(selection.row, selection.col, selection.target, selection.sym, selection.spotSource));
        return;
      }
    }
    _mmmDrawStoredSelection(selection);
  });
  if (staleKeys.length) {
    staleKeys.forEach(key => _mmmGridSelections.delete(key));
    _mmmPersistState();
  }
  if (_mmmSpotPrice > 0) _mmmRenderSq9Grid(_mmmSpotPrice);
}

function _mmmResetGridSelections() {
  _mmmClearGridLines();
  Array.from(_mmmGridSelections.entries()).forEach(([key, selection]) => {
    if (_mmmSelectionMatchesContext(selection)) _mmmGridSelections.delete(key);
  });
  if (_mmmSpotPrice > 0) _mmmRenderSq9Grid(_mmmSpotPrice);
  _mmmPersistState();
}

async function _mmmGetWeeklyExpiry(force = false) {
  const sym = _mmmSym;
  const todayStr = _todayIstDate();
  const cached = _mmmExpiryCache[sym];
  if (!force && cached && cached >= todayStr) return cached;

  try {
    const re = await fetch(`/api/option-expiries?symbol=${sym}`);
    if (!re.ok) return '';
    const de = await re.json();
    const expiries = de.expiries || [];
    if (!expiries.length) return '';
    const idx = expiries.findIndex(e => e >= todayStr);
    const expiry = expiries[idx >= 0 ? idx : 0] || '';
    if (expiry) _mmmExpiryCache[sym] = expiry;
    return expiry;
  } catch (e) {
    return '';
  }
}

function mmmInit() {
  _mmmRestoreState();
  _mmmSym = activeSymbol;
  _mmmSyncSymbolInputs(_mmmSym);
  _mmmApplyStateToUi();

  if (!_mmmUiBound) {
    _mmmUiBound = true;
  }

  if (!window.LightweightCharts) {
    console.warn('LightweightCharts not loaded');
    if (!_mmmInitRetryHandle) {
      _mmmInitRetryHandle = setTimeout(() => {
        _mmmInitRetryHandle = 0;
        if (_activeTradeTab === 'mmm' && !_mmmChart) mmmInit();
      }, 150);
    }
    mmmRefresh();
    return;
  }
  if (_mmmInitRetryHandle) {
    clearTimeout(_mmmInitRetryHandle);
    _mmmInitRetryHandle = 0;
  }

  _mmmEnsureChartInstances(false);

  _mmmApplySnapshot(_mmmGetSnapshot());

  mmmRefresh();
  _mmmStartPolling();
  _mmmConnectStream();
}

function _mmmConnectStream() {
  if (_isAuthPauseActive()) return;
  const requestedSym = _mmmSym;
  const wsSeq = ++_mmmWsSessionSeq;
  if (_mmmWsReconnectTimer) {
    clearTimeout(_mmmWsReconnectTimer);
    _mmmWsReconnectTimer = null;
  }
  // Tear down existing
  if (_mmmWs) {
    _mmmWs.onopen = null; _mmmWs.onmessage = null;
    _mmmWs.onerror = null; _mmmWs.onclose = null;
    try { _mmmWs.close(); } catch (e) {}
    _mmmWs = null;
  }
  _mmmLastCandle = _mmmIndexHistory.length ? (_mmmIndexHistory[_mmmIndexHistory.length - 1] || null) : null;
  if (!_mmmCandleSeries) return;
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  _mmmWs = new WebSocket(`${proto}://${location.host}/ws/stream?symbol=${requestedSym}`);
  _mmmWs.onmessage = (ev) => {
    try {
      if (wsSeq !== _mmmWsSessionSeq || requestedSym !== _mmmSym) return;
      const msg = JSON.parse(ev.data);
      const ltp = Number(msg.ltp);
      if (!Number.isFinite(ltp) || ltp <= 0) return;
      if (!_mmmLastCandle) return; // wait for historical data to load first
      const nowIST = Math.floor(Date.now() / 1000) + IST_OFFSET;
      const INTERVAL = _mmmInterval * 60;
      const nextBoundary = _mmmLastCandle.time + INTERVAL;
      if (nowIST >= nextBoundary) {
        const newTime = Math.floor(nowIST / INTERVAL) * INTERVAL;
        const nc = { time: newTime, open: ltp, high: ltp, low: ltp, close: ltp };
        try {
          _mmmCandleSeries.update(nc);
          _mmmLastCandle = nc;
          _mmmIndexHistory.push(nc);
          if (_mmmIndexHistory.length > 500) _mmmIndexHistory.shift();
          _mmmScheduleSnapshotPersist();
        } catch (e) {}
      } else {
        const upd = {
          time: _mmmLastCandle.time, open: _mmmLastCandle.open,
          high: Math.max(_mmmLastCandle.high, ltp),
          low:  Math.min(_mmmLastCandle.low,  ltp),
          close: ltp,
        };
        try {
          _mmmCandleSeries.update(upd);
          _mmmLastCandle = upd;
          if (_mmmIndexHistory.length) _mmmIndexHistory[_mmmIndexHistory.length - 1] = upd;
          _mmmScheduleSnapshotPersist();
        } catch (e) {}
      }
    } catch (e) {}
  };
  _mmmWs.onerror = () => {};
  _mmmWs.onclose = () => {
    if (wsSeq !== _mmmWsSessionSeq) return;
    if (_isAuthPauseActive()) return;
    _mmmWs = null;
    if (_activePage !== 'trade' || _activeTradeTab !== 'mmm') return;
    _mmmWsReconnectTimer = setTimeout(() => {
      if (wsSeq !== _mmmWsSessionSeq) return;
      if (_isAuthPauseActive()) return;
      if (_activePage !== 'trade' || _activeTradeTab !== 'mmm') return;
      if (requestedSym !== _mmmSym) return;
      _mmmConnectStream();
    }, WS_RECONNECT_MS);
  };
}

async function mmmRefresh(sourceOverride = null) {
  if (_isAuthPauseActive()) return;
  const refreshId = ++_mmmRefreshSeq;
  await _mmmUpdateSpot(sourceOverride, refreshId);
  if (!_mmmIsLatestRefresh(refreshId)) return;
  if (_mmmSpotPrice > 0) _mmmRenderSq9Grid(_mmmSpotPrice);
  else _mmmClearSeedDerivedUi('Seed unavailable for the selected source.');
  await _mmmLoadChart();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmFetchLevels();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmFetchBreakeven();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmFetchSignals();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmPopulateStrikes();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmLoadOptionCharts();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  // Decision after premium charts so PE/CE short-term expansion is included
  await _mmmFetchOrderBlocks();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmPollOnce();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  _mmmRestoreGridSelections();
  _mmmPersistSnapshot();
  _mmmPersistState();
}

// -- Spot price resolution --
async function _mmmUpdateSpot(sourceOverride = null, refreshId = null) {
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = refreshId ?? _mmmRefreshSeq;
  const src = _mmmNormalizeSpotSource(sourceOverride || document.getElementById('mmmSpotSource')?.value || _mmmSpotSource || 'idx5min');
  _mmmSpotSource = src;
  _mmmToggleManualSeedUi();

  let price = 0;
  try {
    if (src === 'manual') {
      price = _mmmManualSeedNumber();
    } else if (src === 'idx5min') {
      const r = await fetch(`/api/gann/seed?symbol=${requestedSym}`);
      if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return _mmmSpotPrice;
      if (r.ok) {
        const d = await r.json();
        if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return _mmmSpotPrice;
        const seedValue = typeof d.seed === 'object' && d.seed !== null ? d.seed.price : d.seed;
        if (Number(seedValue) > 0) price = Number(seedValue);
      }
    } else if (src === 'ce5min' || src === 'pe5min') {
      const r = await fetch(`/api/gann/breakeven?symbol=${requestedSym}`);
      if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return _mmmSpotPrice;
      if (r.ok) {
        const d = await r.json();
        if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return _mmmSpotPrice;
        if (d.atm_strike) _mmmAtm = d.atm_strike;
        const seedValue = src === 'ce5min' ? d.ce_ltp : d.pe_ltp;
        if (Number(seedValue) > 0) price = Number(seedValue);
      }
    }
  } catch (e) { /* silently fail */ }

  if (!price && src !== 'manual') price = await _mmmFetchSeedFallback(src, requestedSym, requestedInterval, requestSeq);

  if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return _mmmSpotPrice;

  const snapshot = _mmmGetSnapshot();
  if (!price && snapshot && snapshot.sym === requestedSym && snapshot.spotSource === src && Number(snapshot.spotPrice) > 0) {
    price = Number(snapshot.spotPrice);
  }

  _mmmSpotPrice = price;
  const snapshotDisplay = snapshot && snapshot.sym === requestedSym && _mmmNormalizeSpotSource(snapshot.spotSource || 'idx5min') === src
    ? (snapshot.spotDisplay || '--')
    : '--';
  document.getElementById('mmmSpotDisplay').textContent = price ? price.toFixed(2) : snapshotDisplay;
  _mmmPersistState();
  return price;
}

async function mmmOnSpotSourceChange() {
  const src = _mmmNormalizeSpotSource(document.getElementById('mmmSpotSource')?.value || _mmmSpotSource || 'idx5min');
  _mmmSpotSource = src;
  _mmmRememberSpotSource(_mmmSym, src);
  if (src !== 'manual') _mmmManualSeed = _mmmManualSeed || '';
  _mmmToggleManualSeedUi();
  if (src === 'manual' && !_mmmManualSeedNumber()) {
    _mmmPersistState();
    document.getElementById('mmmSpotDisplay').textContent = '--';
    _mmmClearSeedDerivedUi('Enter a manual seed to load Gann values.');
    return;
  }
  _mmmClearSeedDerivedUi();
  await mmmRefresh(src);
}

function mmmSetInterval(interval) {
  _mmmInterval = interval;
  document.querySelectorAll('.mmm-int-btn').forEach(b => b.classList.toggle('active', +b.dataset.int === interval));
  _mmmLoadChart();
  _mmmLoadOptionCharts();
  _mmmPersistState();
}

// -- Index chart --
async function _mmmLoadChart() {
  if (!_mmmChart || !_mmmCandleSeries) return;
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  _mmmSetIndexChartNotice(`Loading ${requestedSym} chart...`);
  try {
    const r = await fetch(`/api/candles?symbol=${requestedSym}&interval=${requestedInterval}&days=${MMM_HISTORY_FETCH_DAYS}`);
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!r.ok) {
      _mmmApplySnapshot(_mmmGetSnapshot());
      if (!_mmmIndexHistory.length) _mmmSetIndexChartNotice('Historical candles unavailable. Showing seed and Sq9 fallback until live data recovers.');
      return;
    }
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    const candles = _mmmTrimToRecentTradingSessions(d.candles || []);
    if (candles.length) {
      _mmmIndexHistory = candles;
      _mmmCandleSeries.setData(candles);
      _mmmLastCandle = candles[candles.length - 1];  // seed WS live updates
      _mmmChart.timeScale().fitContent();
      _mmmSetIndexChartNotice('');
      _mmmPersistSnapshot();
    } else {
      _mmmApplySnapshot(_mmmGetSnapshot());
      if (!_mmmIndexHistory.length) _mmmSetIndexChartNotice('Historical candles unavailable. Showing seed and Sq9 fallback until live data recovers.');
    }
  } catch (e) {
    _mmmApplySnapshot(_mmmGetSnapshot());
    if (!_mmmIndexHistory.length) _mmmSetIndexChartNotice('Historical candles unavailable. Showing seed and Sq9 fallback until live data recovers.');
    console.warn('MMM chart load error', e);
  }
}

// -- Gann levels fetch + render + draw --
async function _mmmFetchLevels() {
  if (!_mmmSpotPrice) {
    _mmmClearSeedDerivedUi('Seed unavailable for the selected source.');
    return;
  }
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  const requestedSpot = _mmmSpotPrice;
  try {
    const r = await fetch(`/api/gann/levels?symbol=${requestedSym}&seed_price=${requestedSpot}`);
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!r.ok) {
      _mmmApplySnapshot(_mmmGetSnapshot());
      return;
    }
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    _mmmLevels = d.levels || [];
    document.getElementById('mmmSeedBadge').textContent = `Seed: ${d.seed_price?.toFixed(0) || '--'}`;
    _mmmRenderLevelsTable(_mmmLevels);
    _mmmRenderSq9Grid(_mmmSpotPrice);
    _mmmPersistSnapshot();
  } catch (e) { console.warn('MMM levels error', e); }
}

function _mmmRenderLevelsTable(levels) {
  const tbody = document.getElementById('mmmLevelsBody');
  if (!tbody) return;
  if (!levels.length) { tbody.innerHTML = '<tr><td colspan="5" class="gann-empty">No levels</td></tr>'; return; }
  tbody.innerHTML = levels.map(l => {
    const cls   = l.direction === 'resistance' ? 'gann-level-res' : 'gann-level-sup';
    const sCls  = l.strength === 'cardinal' ? ' gann-level-cardinal' : '';
    const icon  = l.direction === 'resistance' ? '?' : '?';
    return `<tr onclick="mmmDrawLevel(${l.price},'${l.direction}',${l.angle})" title="Click to draw ${l.direction} line at ${l.price}">
      <td>${l.angle}�</td>
      <td class="${cls}${sCls}">${l.price.toFixed(0)}</td>
      <td>${icon}</td>
      <td>${l.strength === 'cardinal' ? '?' : '?'}</td>
      <td>${l.distance_pct > 0 ? '+' : ''}${l.distance_pct.toFixed(2)}%</td>
    </tr>`;
  }).join('');
}

// Draw a Gann level on click on the chart implied by the active seed source
function mmmDrawLevel(price, direction, angle) {
  const color = direction === 'resistance' ? '#ef4444' : '#22c55e';
  const target = _mmmActiveChartTarget();
  const showOptionLabel = target !== 'index';
  const opts  = {
    price,
    color,
    lineWidth: 1.5,
    lineStyle: 0,
    axisLabelVisible: true,
    title: showOptionLabel ? String(Number(price).toFixed(0)) : ''
  };

  if (target === 'index' && _mmmCandleSeries) {
    try {
      _mmmCreateTrackedPriceLine(_mmmCandleSeries, _mmmGannLines, opts);
    } catch (e) { console.warn('Draw on index failed', e); }
  } else if (target === 'ce' && _mmmCeSeries) {
    try { _mmmCreateTrackedPriceLine(_mmmCeSeries, _mmmCeLines, opts); } catch(e) {}
  } else if (target === 'pe' && _mmmPeSeries) {
    try { _mmmCreateTrackedPriceLine(_mmmPeSeries, _mmmPeLines, opts); } catch(e) {}
  }
}

// Auto-draw all gann levels on chart (faint)
function _mmmDrawSignalLevels(levels) {
  // Remove old auto-lines first
  _mmmGannLines.forEach(({ line, series }) => { try { series.removePriceLine(line); } catch(e) {} });
  _mmmGannLines = [];
  if (!_mmmCandleSeries) return;
  levels.forEach(l => {
    const color = l.direction === 'resistance' ? 'rgba(239,68,68,0.35)' : 'rgba(34,197,94,0.35)';
    const w = l.strength === 'cardinal' ? 1 : 1;
    try {
      _mmmCreateTrackedPriceLine(_mmmCandleSeries, _mmmGannLines, {
        price: l.price, color, lineWidth: w, lineStyle: 2,
        axisLabelVisible: false,
        title: '',
      });
    } catch(e) {}
  });
}


// Gann Square of 9 Visual Grid

/**
 * Build a 7x7 Gann Sq9 grid.
 * center_ring = floor(sqrt(spot)) - 1  ->  center cell = center_ring^2
 * Ring k=1..3: r = center_ring + k - 1, value = (r + angle/360)^2
 * Green = diagonal corners (90/180/270/360) at k>=2; Red = rest; Amber = nearest to spot (LTP)
 */
function _mmmBuildSq9Grid(spot_price) {
  var center_ring = Math.floor(Math.sqrt(spot_price)) - 1;
  var SIZE = 7, C = 3;
  var ANGLES = [45, 90, 135, 180, 225, 270, 315, 360];

  // Init all cells as empty
  var grid = [];
  for (var i = 0; i < SIZE; i++) {
    var row = [];
    for (var j = 0; j < SIZE; j++) {
      row.push({ price: null, angle: 0, isEmpty: true, isCenter: false, isLTP: false, isCardinal: false, isGreen: false });
    }
    grid.push(row);
  }

  // Center cell
  var centerVal = center_ring * center_ring;
  grid[C][C] = { price: Math.round(centerVal * 100) / 100, angle: 0, isEmpty: false, isCenter: true, isLTP: false, isCardinal: false, isGreen: false };

  // Fill only 8 angle cells per ring (3 rings)
  for (var k = 1; k <= 3; k++) {
    var r = center_ring + k - 1;
    for (var ai = 0; ai < ANGLES.length; ai++) {
      var angle = ANGLES[ai];
      var pos   = _SQ9_ANGLE_POS[angle];
      var ro    = C + pos[0] * k;
      var co    = C + pos[1] * k;
      if (ro < 0 || ro >= SIZE || co < 0 || co >= SIZE) continue;
      var price      = Math.pow(r + angle / 360, 2);
      var isCardinal = _SQ9_CARDINAL.has(angle);
      grid[ro][co] = {
        price:      Math.round(price * 100) / 100,
        angle:      angle,
        isEmpty:    false,
        isCenter:   false,
        isLTP:      false,
        isCardinal: isCardinal,
        isGreen:    isCardinal && k >= 2,
      };
    }
  }

  // Find nearest ANGLE cell to spot_price → [nearR, nearC]
  var bestDiff = Infinity, nearR = -1, nearC = -1;
  for (var ri = 0; ri < SIZE; ri++) {
    for (var ci = 0; ci < SIZE; ci++) {
      var cell = grid[ri][ci];
      if (cell.isEmpty || cell.isCenter) continue;
      var diff = Math.abs(cell.price - spot_price);
      if (diff < bestDiff) { bestDiff = diff; nearR = ri; nearC = ci; }
    }
  }

  // Place LTP in the nearest EMPTY cell to [nearR, nearC]
  if (nearR >= 0) {
    var ltpR = -1, ltpC2 = -1, ltpDist = Infinity;
    for (var ri = 0; ri < SIZE; ri++) {
      for (var ci = 0; ci < SIZE; ci++) {
        if (!grid[ri][ci].isEmpty) continue;
        var dist = Math.abs(ri - nearR) + Math.abs(ci - nearC);
        if (dist < ltpDist) { ltpDist = dist; ltpR = ri; ltpC2 = ci; }
      }
    }
    if (ltpR >= 0) {
      grid[ltpR][ltpC2].isEmpty   = false;
      grid[ltpR][ltpC2].isLTP     = true;
      grid[ltpR][ltpC2].ltpPrice  = Math.round(spot_price * 100) / 100;
      grid[ltpR][ltpC2].price     = Math.round(spot_price * 100) / 100;
    }
  }

  return grid;
}

function _mmmRenderSq9Grid(spot_price) {
  if (!spot_price || spot_price <= 0) return;
  var el = document.getElementById('mmmSq9GridEl');
  if (!el) return;

  var grid  = _mmmBuildSq9Grid(spot_price);
  var SIZE  = 7;
  var activeTarget = _mmmActiveChartTarget();
  var cells = [];

  for (var r = 0; r < SIZE; r++) {
    for (var c = 0; c < SIZE; c++) {
      var cell = grid[r][c];
      var key  = _mmmGridKey(r, c);

      // Empty cell — no value
      if (cell.isEmpty) {
        cells.push('<div class="sq9-cell sq9-empty"></div>');
        continue;
      }

      // LTP cell — spot price in nearest empty slot, amber, non-clickable
      if (cell.isLTP) {
        var ltpStr = (cell.ltpPrice || spot_price).toFixed(2);
        cells.push(
          '<div class="sq9-cell sq9-ltp sq9-seed-cell" title="LTP: ' + ltpStr + '">' +
          '<span class="sq9-cell-price sq9-seed-price">' + ltpStr + '</span>' +
          '<span class="sq9-cell-angle">LTP</span>' +
          '</div>'
        );
        continue;
      }

      // Center cell — clickable, blue
      if (cell.isCenter) {
        var ctrKey = _mmmGridDrawKey(r, c, activeTarget);
        var ctrCls = 'sq9-cell sq9-center';
        if (_mmmGridSelections.has(ctrKey)) ctrCls += ' sq9-drawn';
        cells.push(
          '<div class="' + ctrCls + '" onclick="mmmGridCellClick(' + r + ',' + c + ',' + cell.price + ',0,0,1)" title="Center: ' + cell.price.toFixed(2) + '">' +
          '<span class="sq9-cell-price">' + cell.price.toFixed(0) + '</span>' +
          '<span class="sq9-cell-angle">ctr</span>' +
          '</div>'
        );
        continue;
      }

      // Angle cell — clickable
      var angleStr = cell.angle > 0 ? (cell.angle + '\u00b0') : '';
      var dirNum   = cell.price >= spot_price ? 1 : 0;
      var cls = 'sq9-cell ' + (cell.isGreen ? 'sq9-green' : 'sq9-red');
      if (_mmmGridSelections.has(_mmmGridDrawKey(r, c, activeTarget))) cls += ' sq9-drawn';
      var clickAttr = 'onclick="mmmGridCellClick(' + r + ',' + c + ',' + cell.price + ',' + cell.angle + ',' + dirNum + ')"';

      cells.push(
        '<div class="' + cls + '" ' + clickAttr +
        ' title="' + (dirNum ? 'R' : 'S') + ' ' + cell.price.toFixed(2) + ' \u2022 ' + angleStr + '">' +
        '<span class="sq9-cell-price">' + cell.price.toFixed(0) + '</span>' +
        '<span class="sq9-cell-angle">' + angleStr + '</span>' +
        '</div>'
      );
    }
  }

  el.innerHTML = cells.join('');
  _mmmUpdateRsSummary(grid, spot_price);
}

/**
 * Toggle a horizontal price line on the chart implied by the active Gann seed source.
 * dirNum: 1 = resistance (red), 0 = support (green)
 */
function mmmGridCellClick(row, col, price, angle, dirNum, isCenter) {
  var target = _mmmActiveChartTarget();
  var key = _mmmGridDrawKey(row, col, target);
  var selection = _mmmGridSelections.get(key) || {
    row: row,
    col: col,
    price: price,
    angle: angle,
    dirNum: dirNum ? 1 : 0,
    isCenter: !!isCenter,
    target: target,
    sym: _mmmNormalizeGridSym(_mmmSym),
    spotSource: _mmmNormalizeSpotSource(_mmmSpotSource),
  };

  selection.row = row;
  selection.col = col;
  selection.price = price;
  selection.angle = angle;
  selection.dirNum = dirNum ? 1 : 0;
  selection.isCenter = !!isCenter;
  selection.target = target;
  selection.sym = _mmmNormalizeGridSym(_mmmSym);
  selection.spotSource = _mmmNormalizeSpotSource(_mmmSpotSource);

  if (_mmmGridSelections.has(key)) {
    _mmmClearGridTarget(row, col, target);
    _mmmGridSelections.delete(key);
  } else {
    _mmmGridSelections.set(key, selection);
    _mmmDrawStoredSelection(selection, target);
  }

  _mmmPersistState();

  // Toggle cell visual only — no full re-render
  var gridEl = document.getElementById('mmmSq9GridEl');
  if (gridEl) {
    var cellEl = gridEl.children[row * 7 + col];
    if (cellEl) cellEl.classList.toggle('sq9-drawn', _mmmGridSelections.has(key));
  }
}

function _mmmUpdateRsSummary(grid, spot_price) {
  var SIZE = 7, res = [], sup = [];
  for (var r = 0; r < SIZE; r++) {
    for (var c = 0; c < SIZE; c++) {
      var cell = grid[r][c];
      // Only angle cells (not empty, not center, not LTP) in R/S summary
      if (!cell.isEmpty && !cell.isCenter && !cell.isLTP && cell.price !== null && cell.angle > 0) {
        if   (cell.price > spot_price)  res.push(cell.price);
        else if (cell.price < spot_price) sup.push(cell.price);
      }
    }
  }
  res.sort(function(a, b) { return a - b; });
  sup.sort(function(a, b) { return b - a; });
  var rEl = document.getElementById('mmmRsR');
  var sEl = document.getElementById('mmmRsS');
  if (rEl) rEl.textContent = res.slice(0, 5).map(function(p) { return p.toFixed(0); }).join(' · ') || '--';
  if (sEl) sEl.textContent = sup.slice(0, 5).map(function(p) { return p.toFixed(0); }).join(' · ') || '--';
}


// -- Breakeven --
async function _mmmFetchBreakeven() {
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  _mmmClearBreakevenLines();
  _mmmAtm = 0;
  document.getElementById('mmmBeAtm').textContent = '--';
  document.getElementById('mmmBeStraddle').textContent = '--';
  document.getElementById('mmmBeUp').textContent = '--';
  document.getElementById('mmmBeDn').textContent = '--';
  try {
    const r = await fetch(`/api/gann/breakeven?symbol=${requestedSym}`);
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!r.ok) {
      return;
    }
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    _mmmAtm = d.atm_strike || 0;
    _mmmPremiumSeeds.CE = Number(d.ce_ltp || 0) || 0;
    _mmmPremiumSeeds.PE = Number(d.pe_ltp || 0) || 0;
    document.getElementById('mmmBeAtm').textContent      = d.atm_strike ?? '--';
    document.getElementById('mmmBeStraddle').textContent = d.avg_premium ? d.avg_premium.toFixed(2) : '--';
    document.getElementById('mmmBeUp').textContent       = d.upper_breakeven ? d.upper_breakeven.toFixed(2) : '--';
    document.getElementById('mmmBeDn').textContent       = d.lower_breakeven ? d.lower_breakeven.toFixed(2) : '--';
    // Draw breakeven lines on index chart
    if (_mmmCandleSeries && d.upper_breakeven && d.lower_breakeven) {
      try {
        _mmmBeLines = [
          { series: _mmmCandleSeries, options: { price: d.upper_breakeven, color: '#f59e0b', lineWidth: 1, lineStyle: 1, title: 'BE+', axisLabelVisible: true } },
          { series: _mmmCandleSeries, options: { price: d.lower_breakeven, color: '#f59e0b', lineWidth: 1, lineStyle: 1, title: 'BE-', axisLabelVisible: true } }
        ];
        _mmmBeLines = _mmmRebuildTrackedLines(_mmmBeLines);
      } catch(e) {}
    }
    _mmmPersistSnapshot();
  } catch (e) {}
}

// -- Signals --
async function _mmmFetchSignals() {
  const el = document.getElementById('mmmSignalList');
  if (!el) return;
  if (!_mmmSpotPrice) {
    el.innerHTML = '<div class="gann-empty">Signals unavailable until the selected seed resolves</div>';
    return;
  }
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  try {
    const params = new URLSearchParams({ symbol: requestedSym });
    const expiry = await _mmmGetWeeklyExpiry();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (expiry) params.set('expiry', expiry);
    if (_mmmSpotPrice) params.set('seed_price', String(_mmmSpotPrice));
    const url = `/api/gann/signals?${params.toString()}`;
    const r = await fetch(url);
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!r.ok) {
      el.innerHTML = '<div class="gann-empty">Signals unavailable while live data is degraded</div>';
      return;
    }
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    _mmmRenderSignals(d.signals || []);
    _mmmPersistSnapshot();
  } catch (e) {
    el.innerHTML = '<div class="gann-empty">Signals unavailable while live data is degraded</div>';
    console.warn('MMM signals error', e);
  }
}

function _mmmRenderSignals(signals) {
  const el = document.getElementById('mmmSignalList');
  if (!signals.length) { el.innerHTML = '<div class="gann-empty">No confluent signals � score threshold not met</div>'; return; }
  el.innerHTML = signals.map(s => {
    const dir = s.direction.toLowerCase();
    const rr  = Math.abs(s.target - s.gann_level) / Math.max(Math.abs(s.gann_level - s.sl), 1);
    return `<div class="gann-sig ${dir}">
      <div class="gann-sig-top">
        <span class="gann-sig-dir">${s.direction}</span>
        <span class="gann-sig-conf">${s.confidence}</span>
        <span class="gann-sig-score">${s.total_score}/100</span>
      </div>
      <div class="gann-sig-levels">
        <span>Entry <b>${s.gann_level.toFixed(0)}</b></span>
        <span>SL <b>${s.sl.toFixed(0)}</b></span>
        <span>Tgt <b>${s.target.toFixed(0)}</b></span>
        <span>R:R <b>${rr.toFixed(1)}</b></span>
      </div>
      <div class="gann-sig-reasons">${s.reasons.join(' � ')}</div>
      <div class="gann-sig-actions">
        <button class="gann-buy-btn" onclick="mmmEnterPosition('${_mmmSym}','CE',${s.gann_level},${s.sl},${s.target})">BUY CE</button>
        <button class="gann-sell-btn" onclick="mmmEnterPosition('${_mmmSym}','PE',${s.gann_level},${s.sl},${s.target})">BUY PE</button>
      </div>
    </div>`;
  }).join('');
}

function _mmmPlotSignalsOnChart(signals) {
  // Remove old signal lines
  _mmmSigLines.forEach(({ line, series }) => { try { series.removePriceLine(line); } catch(e) {} });
  _mmmSigLines = [];
  if (!_mmmCandleSeries) return;
  signals.forEach(s => {
    const isBuy = s.direction === 'BUY';
    const opts = [
      { price: s.gann_level, color: isBuy ? '#22c55e' : '#ef4444', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: isBuy ? '?CE' : '?PE' },
      { price: s.target,     color: '#a855f7',  lineWidth: 1, lineStyle: 1, axisLabelVisible: true, title: 'Tgt' },
      { price: s.sl,         color: '#6b7280',  lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'SL' },
    ];
    opts.forEach(o => {
      try {
        _mmmCreateTrackedPriceLine(_mmmCandleSeries, _mmmSigLines, o);
      } catch(e) {}
    });
  });
}

function _mmmCurrentOptionLtp(optionType, fallback = 0) {
  const ltpEl = optionType === 'CE'
    ? document.getElementById('mmmCeLtp')
    : document.getElementById('mmmPeLtp');
  const liveLtp = parseFloat(ltpEl?.textContent || '');
  return Number.isFinite(liveLtp) && liveLtp > 0 ? liveLtp : fallback;
}

function _mmmRequireTradeQuote(optionType, strike) {
  const expectedStrike = Number(strike || 0);
  const meta = _mmmLiveQuoteMeta[optionType] || { price: 0, updatedAtMs: 0, strike: 0 };
  const price = _mmmCurrentOptionLtp(optionType, meta.price || 0);
  if (!(price > 0)) {
    throw new Error(`${optionType} price is unavailable on the MMM chart`);
  }
  if (tradingMode === 'live') {
    const ageMs = Date.now() - Number(meta.updatedAtMs || 0);
    const isFreshStrike = Number(meta.strike || 0) === expectedStrike;
    if (!isFreshStrike || !meta.updatedAtMs || ageMs > _MMM_LIVE_QUOTE_FRESH_MS) {
      throw new Error(`${optionType} live quote is stale. Wait for a fresh tick before placing the order.`);
    }
  }
  return { price, updatedAtMs: Number(meta.updatedAtMs || 0), strike: expectedStrike };
}

function _mmmFocusedOptionChainUrl(symbol, expiry, strikes = []) {
  const params = new URLSearchParams({ symbol, expiry });
  const focusStrikes = [...new Set(
    strikes
      .map(value => Number(value || 0))
      .filter(value => value > 0)
      .map(value => String(value))
  )];
  if (focusStrikes.length) params.set('focus_strikes', focusStrikes.join(','));
  return `/api/option-chain?${params.toString()}`;
}

async function _mmmPrimeOptionSubscription(symbol, expiry, ceStrike, peStrike, requestedInterval, requestSeq) {
  try {
    const r = await fetch(_mmmFocusedOptionChainUrl(symbol, expiry, [ceStrike, peStrike]));
    if (!_mmmMatchesRequest(symbol, requestedInterval, requestSeq)) return null;
    if (!r.ok) return null;
    const d = await r.json();
    if (!_mmmMatchesRequest(symbol, requestedInterval, requestSeq)) return null;
    if (!_mmmAtm && d.atm_strike) _mmmAtm = d.atm_strike;
    return d;
  } catch (e) {
    return null;
  }
}

async function _mmmResolveTradeOption(optionType) {
  const symbol = _mmmSym;
  const strike = _mmmResolveSelectedOptionStrike(optionType);
  if (!symbol || !(strike > 0)) throw new Error(`No ${optionType} strike selected`);

  const expiry = await _mmmGetWeeklyExpiry();
  if (!expiry) throw new Error(`No active expiry for ${symbol}`);
  if (symbol !== _mmmSym || symbol !== activeSymbol) throw new Error('Symbol changed while resolving option');

  const counterpartStrike = _mmmResolveSelectedOptionStrike(optionType === 'CE' ? 'PE' : 'CE');
  const res = await fetch(_mmmFocusedOptionChainUrl(symbol, expiry, [strike, counterpartStrike]));
  if (!res.ok) throw new Error(`Option chain unavailable (${res.status})`);

  const data = await res.json();
  if (symbol !== _mmmSym || symbol !== activeSymbol) throw new Error('Symbol changed while resolving option');

  const row = (data.strikes || []).find(s => Number(s.strike) === Number(strike));
  if (!row) throw new Error(`${optionType} ${strike} not found in option chain`);

  const isCe = optionType === 'CE';
  const securityId = Number(isCe ? row.ce_security_id : row.pe_security_id);
  const lotSize = Number(isCe ? row.ce_lot_size : row.pe_lot_size) || 1;
  const chainLtp = Number(isCe ? row.ce_ltp : row.pe_ltp) || 0;
  const ltp = _mmmCurrentOptionLtp(optionType, chainLtp);

  if (!(securityId > 0)) throw new Error(`${optionType} ${strike} security id missing`);
  if (!(ltp > 0)) throw new Error(`${optionType} ${strike} LTP unavailable`);

  return { symbol, optionType, strike, securityId, lotSize, ltp };
}

function _mmmFindOpenPosition(symbol, optionType, strike) {
  return Object.values(activePositions || {}).find(pos =>
    pos &&
    pos.symbol === symbol &&
    pos.option_type === optionType &&
    Number(pos.strike) === Number(strike)
  ) || null;
}

async function mmmTradeOption(optionType, action) {
  try {
    const trade = await _mmmResolveTradeOption(optionType);
    const quote = _mmmRequireTradeQuote(optionType, trade.strike);
    const qtyLots = _mmmGetLotQuantity();
    if (action === 'buy') {
      await enterPosition(
        trade.optionType,
        trade.strike,
        trade.ltp,
        trade.securityId,
        trade.lotSize,
        qtyLots,
        tradingMode === 'live'
          ? { orderType: 'LIMIT', price: quote.price, source: 'mmm', attachDefaultSl: true }
          : { source: 'mmm', attachDefaultSl: true }
      );
      return;
    }

    await loadPositions();
    const pos = _mmmFindOpenPosition(trade.symbol, trade.optionType, trade.strike);
    if (!pos) {
      showOutcomeToast('NO POS', `${trade.optionType} ${trade.strike} is not open`, 0);
      return;
    }
    await exitPosition(
      pos.id,
      qtyLots,
      tradingMode === 'live' ? { orderType: 'LIMIT', price: quote.price, source: 'mmm' } : null
    );
  } catch (e) {
    console.error('mmmTradeOption fail:', e);
    showOutcomeToast('ERROR', e?.message || 'MMM trade failed', 0);
  }
}

// Execute MMM signal-card trades through the same option-order flow as the chart header buttons.
async function mmmEnterPosition(symbol, optType, entry, sl, target) {
  try {
    if (symbol && symbol !== activeSymbol) {
      activeSymbol = symbol;
      sessionStorage.setItem('activeSymbol', symbol);
      _syncSymbolButtons(symbol);
    }
    if (symbol && symbol !== _mmmSym) _mmmSym = symbol;
    await mmmTradeOption(optType, 'buy');
  } catch (e) {
    console.error('mmmEnterPosition fail:', e);
    showOutcomeToast('ERROR', e?.message || 'MMM trade failed', 0);
  }
}

// -- Option strike dropdowns --
async function _mmmPopulateStrikes() {
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  try {
    const expiry = await _mmmGetWeeklyExpiry();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!expiry) {
      const atm = _mmmAtm || Number(_mmmGetSnapshot()?.atm) || 0;
      if (atm) {
        ['mmmCeStrikeSelect', 'mmmPeStrikeSelect'].forEach(id => {
          const sel = document.getElementById(id);
          if (sel) sel.innerHTML = `<option value="atm">ATM (${atm})</option>`;
        });
      }
      return;
    }

    const r = await fetch(`/api/option-chain?symbol=${requestedSym}&expiry=${expiry}`);
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!r.ok) {
      const atm = _mmmAtm || Number(_mmmGetSnapshot()?.atm) || 0;
      if (atm) {
        ['mmmCeStrikeSelect', 'mmmPeStrikeSelect'].forEach(id => {
          const sel = document.getElementById(id);
          if (sel) sel.innerHTML = `<option value="atm">ATM (${atm})</option>`;
        });
      }
      return;
    }
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    const strikes = (d.strikes || []).map(s => s.strike).filter(s => s > 0).sort((a, b) => a - b);
    const atm = _mmmAtm || Math.round((_mmmSpotPrice || 0) / 100) * 100;

    ['mmmCeStrikeSelect', 'mmmPeStrikeSelect'].forEach(id => {
      const sel = document.getElementById(id);
      if (!sel) return;
      const side = id === 'mmmCeStrikeSelect' ? 'ce' : 'pe';
      const prev = id === 'mmmCeStrikeSelect' ? _mmmCeStrike : _mmmPeStrike;
      sel.innerHTML = `<option value="atm">ATM (${atm})</option>` +
        strikes.map(s => `<option value="${s}">${s}</option>`).join('');
      const nextValue = prev && prev !== 'atm' && strikes.some(s => String(s) === String(prev))
        ? String(prev)
        : 'atm';
      sel.value = nextValue;
      if (side === 'ce') _mmmCeStrike = nextValue;
      else _mmmPeStrike = nextValue;
      _mmmRememberStrike(side, nextValue, _mmmSym);
    });
    _mmmPersistSnapshot();
    _mmmPersistState();
  } catch (e) {}
}

async function mmmSelectStrike(side, value) {
  const nextValue = _mmmNormalizeStrikeValue(value);
  if (side === 'ce') {
    _mmmCeStrike = nextValue;
    _mmmRememberStrike('ce', nextValue, _mmmSym);
    _mmmCeHistory = [];
    _mmmCeLastLiveTickMs = 0;
  } else {
    _mmmPeStrike = nextValue;
    _mmmRememberStrike('pe', nextValue, _mmmSym);
    _mmmPeHistory = [];
    _mmmPeLastLiveTickMs = 0;
  }
  _mmmPersistState();
  await _mmmLoadOptionCharts();
  await _mmmPollOnce();
}

// Load historical candles for CE/PE option charts
async function _mmmLoadOptionCharts() {
  if (!_mmmCeSeries || !_mmmPeSeries) return;
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  const expiry = await _mmmGetWeeklyExpiry();
  if (requestedSym !== _mmmSym || requestedInterval !== _mmmInterval || requestSeq !== _mmmRefreshSeq) return;
  if (!expiry) return;

  const spot = _mmmSpotPrice || 0;
  const atmStrike = _mmmAtm || Math.round(spot / 100) * 100;
  const ceStrike = _mmmCeStrike === 'atm' ? atmStrike : +_mmmCeStrike;
  const peStrike = _mmmPeStrike === 'atm' ? atmStrike : +_mmmPeStrike;
  const primeSubscriptionPromise = _mmmPrimeOptionSubscription(requestedSym, expiry, ceStrike, peStrike, requestedInterval, requestSeq);
  let ceLoaded = false;
  let peLoaded = false;

  async function loadSide(strike, otype, series, histArr) {
    try {
      const r = await fetch(`/api/gann/option-candles?symbol=${requestedSym}&expiry=${expiry}&strike=${strike}&otype=${otype}&interval=${requestedInterval}`);
      if (!r.ok) return;
      const d = await r.json();
      if (requestedSym !== _mmmSym || requestedInterval !== _mmmInterval || requestSeq !== _mmmRefreshSeq) return;
      const candles = (d.candles || []).map(c => ({
        time: c.time + IST_OFFSET,
        open: c.open, high: c.high, low: c.low, close: c.close,
      })).filter(c => c.open > 0);
      if (candles.length) {
        histArr.length = 0;
        candles.forEach(c => histArr.push(c));
        series.setData([...histArr]);
        const lastClose = histArr[histArr.length - 1]?.close;
        if (lastClose > 0) {
          if (otype === 'CE') document.getElementById('mmmCeLtp').textContent = Number(lastClose).toFixed(2);
          if (otype === 'PE') document.getElementById('mmmPeLtp').textContent = Number(lastClose).toFixed(2);
        }
        if (otype === 'CE') ceLoaded = true;
        if (otype === 'PE') peLoaded = true;
        _mmmPersistSnapshot();
      }
    } catch(e) {}
  }

  await Promise.all([
    loadSide(ceStrike, 'CE', _mmmCeSeries, _mmmCeHistory),
    loadSide(peStrike, 'PE', _mmmPeSeries, _mmmPeHistory),
    primeSubscriptionPromise,
  ]);

  if (requestedSym !== _mmmSym || requestedInterval !== _mmmInterval || requestSeq !== _mmmRefreshSeq) return;
  _mmmSyncTradeSlLinesFromPositions();
}

// -- Premium polling --
function _mmmStartPolling() {
  if (_mmmPollHandle) clearInterval(_mmmPollHandle);
  _mmmPollHandle = setInterval(() => {
    if (_activeTradeTab === 'mmm') _mmmPollOnce();
  }, 3000);
}

async function _mmmPollOnce() {
  if (_isAuthPauseActive()) return;
  const requestedSym = _mmmSym;
  const requestedInterval = _mmmInterval;
  const requestSeq = _mmmRefreshSeq;
  // Keep scalp decision live with latest PE/CE expansion
  try { _mmmFetchOrderBlocks(); } catch (e) {}
  try {
    const nowMs = Date.now();
    const ceLiveFresh = (nowMs - _mmmCeLastLiveTickMs) < _MMM_LIVE_QUOTE_FRESH_MS;
    const peLiveFresh = (nowMs - _mmmPeLastLiveTickMs) < _MMM_LIVE_QUOTE_FRESH_MS;
    if (ceLiveFresh && peLiveFresh) return;

    const expiry = await _mmmGetWeeklyExpiry();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!expiry) return;

    const ceTargetStrike = _mmmResolveSelectedOptionStrike('CE');
    const peTargetStrike = _mmmResolveSelectedOptionStrike('PE');
    const r = await fetch(_mmmFocusedOptionChainUrl(requestedSym, expiry, [ceTargetStrike, peTargetStrike]));
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!r.ok) return;
    const d = await r.json();
    if (!_mmmMatchesRequest(requestedSym, requestedInterval, requestSeq)) return;
    if (!_mmmAtm && d.atm_strike) _mmmAtm = d.atm_strike;
  } catch (e) { /* silent */ }
}

async function _mmmFetchStrikeLtp(sym, strike, side) {
  try {
    const expiry = await _mmmGetWeeklyExpiry();
    if (!expiry) return null;
    const r = await fetch(`/api/option-chain?symbol=${sym}&expiry=${expiry}`);
    if (!r.ok) return null;
    const d = await r.json();
    const row = (d.strikes || []).find(s => s.strike == strike);
    if (!row) return null;
    return side === 'CE' ? (row.ce_ltp || null) : (row.pe_ltp || null);
  } catch (e) { return null; }
}
