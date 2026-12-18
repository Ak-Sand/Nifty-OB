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
const setupEngineSelect = document.getElementById('setupEngineSelect');
const setupEngineBadge = document.getElementById('setupEngineBadge');
const signalStrFill  = document.getElementById('signalStrFill');
const signalStrVal   = document.getElementById('signalStrVal');
const qtyInput       = document.getElementById('qtyInput');
const mmmCeQtyInput  = document.getElementById('mmmCeQtyInput');
const mmmPeQtyInput  = document.getElementById('mmmPeQtyInput');
// legacy alias — shared bar lots removed; keep null-safe for old callers
const mmmQtyInput    = mmmCeQtyInput;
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
const _MAX_HEADER_NOTIFICATIONS = 50;
const _HEADER_NOTIFY_STORAGE_KEY = 'orderNotify.v1';
const _headerNotifySeenOrderIds = new Set();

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

function _mmmSideKey(optionType) {
  return String(optionType || '').toUpperCase() === 'PE' ? 'PE' : 'CE';
}

function _mmmQtyInputForSide(optionType) {
  return _mmmSideKey(optionType) === 'PE' ? mmmPeQtyInput : mmmCeQtyInput;
}

function _mmmGetLotQuantity(optionType = 'CE') {
  const el = _mmmQtyInputForSide(optionType);
  return _sanitizeLotQuantity(el?.value || qtyInput?.value || 1);
}

function _mmmSetLotQuantity(value, optionType = 'CE') {
  const side = _mmmSideKey(optionType);
  const qty = _sanitizeLotQuantity(value);
  const el = _mmmQtyInputForSide(side);
  if (el) el.value = qty;
  try { localStorage.setItem(`mmmLotQty_${side}`, String(qty)); } catch {}
  _mmmScheduleMarginRefresh(side, { force: true, delayMs: 200 });
  _mmmUpdateCloseButtons();
  return qty;
}

function mmmAdjustLots(delta) {
  // Back-compat: bump CE lots
  return mmmAdjustSideLots('CE', delta);
}

function mmmAdjustSideLots(optionType, delta) {
  return _mmmSetLotQuantity(_mmmGetLotQuantity(optionType) + Number(delta || 0), optionType);
}

let _mmmMarginTimers = { CE: 0, PE: 0 };
let _mmmMarginReqSeq = { CE: 0, PE: 0 };
let _mmmMarginCache = { CE: null, PE: null };
let _mmmMarginLastFetchMs = { CE: 0, PE: 0 };

function _mmmFmtMarginINR(v) {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return '--';
  return `₹${Math.round(n).toLocaleString('en-IN')}`;
}

function _mmmSetMarginLabel(side, text, cls = '') {
  const el = document.getElementById(side === 'PE' ? 'mmmPeMargin' : 'mmmCeMargin');
  if (!el) return;
  el.textContent = text;
  el.classList.remove('is-err', 'is-loading');
  if (cls) el.classList.add(cls);
}

function _mmmScheduleMarginRefresh(optionType = null, { force = false, delayMs = 350 } = {}) {
  const sides = optionType ? [_mmmSideKey(optionType)] : ['CE', 'PE'];
  sides.forEach((side) => {
    if (!force && _mmmMarginLastFetchMs[side] && (Date.now() - _mmmMarginLastFetchMs[side]) < 2500) {
      // Soft throttle for LTP spam — still schedule a trailing refresh
      delayMs = Math.max(delayMs, 2500 - (Date.now() - _mmmMarginLastFetchMs[side]));
    }
    if (_mmmMarginTimers[side]) clearTimeout(_mmmMarginTimers[side]);
    _mmmMarginTimers[side] = setTimeout(() => {
      _mmmMarginTimers[side] = 0;
      _mmmRefreshSideMargin(side);
    }, delayMs);
  });
}

async function _mmmRefreshSideMargin(optionType) {
  const side = _mmmSideKey(optionType);
  const seq = ++_mmmMarginReqSeq[side];
  _mmmSetMarginLabel(side, 'Margin …', 'is-loading');
  try {
    const trade = await _mmmResolveTradeOption(side);
    if (seq !== _mmmMarginReqSeq[side]) return;
    const lots = _mmmGetLotQuantity(side);
    const qty = Math.max(1, lots) * Math.max(1, Number(trade.lotSize) || 1);
    const exch = trade.symbol === 'SENSEX' ? 'BSE_FNO' : 'NSE_FNO';
    const res = await fetch('/api/live/margin', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        security_id: String(trade.securityId),
        exchange_segment: exch,
        transaction_type: 'BUY',
        quantity: qty,
        product_type: 'INTRADAY',
        price: Number(trade.ltp),
      }),
    });
    if (seq !== _mmmMarginReqSeq[side]) return;
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.success === false) {
      // Fallback: premium paid (buy options) when Dhan margin unavailable
      const approx = Number(trade.ltp) * qty;
      _mmmMarginCache[side] = { total_margin: approx, approx: true };
      _mmmMarginLastFetchMs[side] = Date.now();
      _mmmSetMarginLabel(side, `~${_mmmFmtMarginINR(approx)}`, res.status === 503 ? '' : 'is-err');
      return;
    }
    const total = Number(data.total_margin || 0);
    _mmmMarginCache[side] = data;
    _mmmMarginLastFetchMs[side] = Date.now();
    _mmmSetMarginLabel(side, `Margin ${_mmmFmtMarginINR(total)}`);
  } catch (e) {
    if (seq !== _mmmMarginReqSeq[side]) return;
    _mmmSetMarginLabel(side, 'Margin --', 'is-err');
  }
}

function _mmmUpdateCloseButtons() {
  ['CE', 'PE'].forEach((side) => {
    const btn = document.getElementById(side === 'PE' ? 'mmmPeCloseBtn' : 'mmmCeCloseBtn');
    if (!btn) return;
    let strike = 0;
    try { strike = _mmmResolveSelectedOptionStrike(side); } catch (e) { strike = 0; }
    const pos = strike > 0 ? _mmmFindOpenPosition(_mmmSym, side, strike) : null;
    if (pos) {
      btn.style.display = '';
      btn.disabled = false;
      const n = Number(pos.num_lots || 1);
      btn.textContent = n > 1 ? `Close Position (${n})` : 'Close Position';
      btn.title = `Close open ${side} ${strike} buy`;
    } else {
      btn.style.display = 'none';
      btn.disabled = true;
      btn.textContent = 'Close Position';
    }
  });
}

function _sessionKeyFromEpoch(epochSeconds) {
  const d = new Date((epochSeconds + IST_OFFSET) * 1000);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  const day = String(d.getUTCDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

/** Floor wall-clock IST epoch to the open of the current TF bucket. */
function _candleBucketTime(nowIstEpoch, intervalMin) {
  const iv = Math.max(1, Number(intervalMin) || 1) * 60;
  const t = Math.floor(Number(nowIstEpoch) || 0);
  if (t <= 0 || iv <= 0) return 0;
  return Math.floor(t / iv) * iv;
}

/** HH:mm from IST-shifted chart epoch (stored as UTC wall clock). */
function _fmtChartTime(epochSec) {
  const t = Number(epochSec) || 0;
  if (!(t > 0)) return '--:--';
  const d = new Date(t * 1000);
  const hh = String(d.getUTCHours()).padStart(2, '0');
  const mm = String(d.getUTCMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

/**
 * Collapse overnight / weekend idle gaps so prior-day + today share the pane
 * without a blank half-chart. History keeps raw IST times; chart bars use
 * compressed times. realByChart maps chartTime → rawTime for axis labels.
 */
function _mmmCollapseIdleGaps(candles, intervalMin = _mmmInterval) {
  if (!Array.isArray(candles) || !candles.length) {
    return { bars: [], realByChart: new Map(), shift: 0 };
  }
  const iv = Math.max(1, Number(intervalMin) || 5) * 60;
  const maxGap = Math.max(iv * 4, 90 * 60);
  let shift = 0;
  let prevRaw = null;
  const bars = [];
  const realByChart = new Map();
  for (let i = 0; i < candles.length; i++) {
    const c = candles[i];
    const raw = Number(c?.time);
    if (!(raw > 0)) continue;
    if (prevRaw != null) {
      const gap = raw - prevRaw;
      if (gap > maxGap) shift += gap - iv;
    }
    prevRaw = raw;
    const ct = raw - shift;
    bars.push({
      time: ct,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
    });
    realByChart.set(ct, raw);
  }
  return { bars, realByChart, shift };
}

let _mmmIndexRealByChartTime = new Map();
let _mmmIndex15RealByChartTime = new Map();
let _mmmCeRealByChartTime = new Map();
let _mmmPeRealByChartTime = new Map();

function _mmmRealTimeMapForRole(role) {
  if (role === 'ce') return _mmmCeRealByChartTime;
  if (role === 'pe') return _mmmPeRealByChartTime;
  if (role === 'index15') return _mmmIndex15RealByChartTime;
  return _mmmIndexRealByChartTime;
}

function _mmmRememberRealTimeMap(role, realByChart) {
  if (role === 'ce') _mmmCeRealByChartTime = realByChart;
  else if (role === 'pe') _mmmPeRealByChartTime = realByChart;
  else if (role === 'index15') _mmmIndex15RealByChartTime = realByChart;
  else _mmmIndexRealByChartTime = realByChart;
}

function _mmmIntervalForRole(role) {
  if (role === 'index15') return _MMM_INDEX_TF_SECONDARY;
  if (role === 'index') return _MMM_INDEX_TF_PRIMARY;
  return _mmmInterval;
}

/** setData with session-gap collapse; keeps raw history untouched. */
function _mmmSetCandlesOnSeries(series, candles, role = 'index') {
  if (!series) return [];
  const { bars, realByChart } = _mmmCollapseIdleGaps(candles, _mmmIntervalForRole(role));
  _mmmRememberRealTimeMap(role, realByChart);
  try { series.setData(bars); } catch (e) { console.error('mmm setData fail', e); }
  return bars;
}

/** update last bar using the same collapse shift as full history. */
function _mmmUpdateCandleOnSeries(series, history, role = 'index') {
  if (!series || !Array.isArray(history) || !history.length) return null;
  const { bars, realByChart } = _mmmCollapseIdleGaps(history, _mmmIntervalForRole(role));
  _mmmRememberRealTimeMap(role, realByChart);
  const last = bars[bars.length - 1] || null;
  if (last) {
    try { series.update(last); } catch (e) {
      // Gap/shift drift — full replace once
      try { series.setData(bars); } catch (e2) { console.error('mmm update fail', e2); }
    }
  }
  return last;
}

function _mmmChartOptsForRole(role) {
  const opts = JSON.parse(JSON.stringify(_MMM_CHART_OPTS));
  const timeFmt = (time) => {
    const map = _mmmRealTimeMapForRole(role);
    const key = typeof time === 'object' && time ? Number(time.timestamp || time) : Number(time);
    const real = map.get(key) ?? key;
    return _fmtChartTime(real);
  };
  opts.localization = { ...(opts.localization || {}), timeFormatter: timeFmt };
  opts.timeScale = {
    ...(opts.timeScale || {}),
    tickMarkFormatter: (time) => timeFmt(time),
  };
  return opts;
}

/** Apply LTP into candle history using TF bucket (works for 1m / 5m / 15m). */
function _applyLiveCandleTick(lastBar, ltp, intervalMin, nowIstEpoch) {
  const price = Number(ltp);
  if (!Number.isFinite(price) || price <= 0) return null;
  const bucket = _candleBucketTime(nowIstEpoch, intervalMin);
  if (bucket <= 0) return null;
  if (!lastBar || !Number.isFinite(Number(lastBar.time))) {
    return { time: bucket, open: price, high: price, low: price, close: price };
  }
  const lastT = Number(lastBar.time);
  if (bucket > lastT) {
    return { time: bucket, open: price, high: price, low: price, close: price };
  }
  // Same bucket (or minor clock skew behind last bar) — update OHLC on lastT
  return {
    time: lastT,
    open: Number(lastBar.open),
    high: Math.max(Number(lastBar.high), price),
    low: Math.min(Number(lastBar.low), price),
    close: price,
  };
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
    // Prior-session lookback scales with TF (~1 NSE cash session)
    const barsPerSession = Math.max(20, Math.ceil(375 / Math.max(1, activeInterval || 5)));
    const fromBar = Math.max(0, firstTodayIdx - barsPerSession);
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

const _ENGINE_LABELS = {
  gann_square: 'CPR',
  pricing_native: 'CPR',
  cpr_pilot: 'CPR',
};

function _syncSetupEngineSelect(active) {
  const v = 'cpr_pilot';
  if (setupEngineBadge) {
    setupEngineBadge.textContent = 'CPR';
    setupEngineBadge.title = 'Setup engine: CPR (locked)';
  }
  if (!setupEngineSelect) return;
  if ([...setupEngineSelect.options].some(o => o.value === v)) {
    setupEngineSelect.value = v;
  }
  setupEngineSelect.title = 'Setup engine: CPR (locked)';
  setupEngineSelect.disabled = true;
}

async function loadSetupEngine() {
  _syncSetupEngineSelect('cpr_pilot');
}

async function setSetupEngine(engine) {
  // CPR-only pilot — ignore Gann / pricing switches
  _syncSetupEngineSelect('cpr_pilot');
  const v = 'cpr_pilot';
  try {
    const r = await fetch(`/api/gann/setup-engine?engine=${encodeURIComponent('pricing_native')}`, { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      setStatus(`Engine lock: CPR`);
      return;
    }
    _syncSetupEngineSelect('cpr_pilot');
    setStatus(`🟢 Engine → CPR`);
    // Force cockpit re-evaluate on the newly selected engine
    try {
      if (typeof _mmmObStripSignalKey !== 'undefined') _mmmObStripSignalKey = '';
      if (typeof _mmmObFetchInFlight !== 'undefined') _mmmObFetchInFlight = false;
      if (typeof _mmmFetchOrderBlocks === 'function') await _mmmFetchOrderBlocks();
    } catch (err) {
      console.warn('Engine switch refresh failed', err);
    }
  } catch (e) {
    setStatus(`Engine switch failed: ${e.message || e}`);
    await loadSetupEngine();
  }
}

if (setupEngineSelect) {
  setupEngineSelect.addEventListener('change', () => {
    setSetupEngine(setupEngineSelect.value);
  });
}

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
const EMA_COLORS = {
  ema_5: '#ef4444',
  ema_12: '#3b82f6',
  ema_20: '#facc15',
  ema_50: '#38bdf8',
  ema_200: '#e879f9',
};

function _isToggleOn(id) { const el = document.getElementById(id); return el ? el.checked : true; }

/** Apply LTP + day change to the header price box (points / %). */
function _updateHeaderPriceBox(ltp, prevClose = null) {
  const box = document.getElementById('priceChangeBox');
  const hdrLtp = document.getElementById('headerLtp');
  const hdrChg = document.getElementById('headerChange');
  const hdrPct = document.getElementById('headerChangePct');
  if (!box) return;

  const price = Number(ltp);
  if (Number.isFinite(price) && price > 0 && hdrLtp) {
    hdrLtp.textContent = price.toFixed(2);
  }

  let close = Number(prevClose);
  if (!(Number.isFinite(close) && close > 0) && cachedMarketInfo) {
    close = Number(cachedMarketInfo.prev_day_close);
  }
  if (!(Number.isFinite(close) && close > 0) || !(Number.isFinite(price) && price > 0)) return;

  const chgPts = price - close;
  const chgPct = (chgPts / close) * 100;
  const sign = chgPts >= 0 ? '+' : '';
  if (hdrChg) hdrChg.textContent = `${sign}${chgPts.toFixed(2)}`;
  if (hdrPct) hdrPct.textContent = `(${sign}${chgPct.toFixed(2)}%)`;
  box.classList.remove('positive', 'negative');
  box.classList.add(chgPts >= 0 ? 'positive' : 'negative');
}

// ── Fetch market-info (header day change + optional legacy overlays) ──
async function fetchMarketInfo(symbol, requestSeq = _symbolRequestSeq, requestedInterval = activeInterval, { drawOverlays = true } = {}) {
  try {
    const res = await fetch(`/api/market-info?symbol=${symbol}&interval=${requestedInterval}&days=5`);
    if (!res.ok) return null;
    const info = await res.json();
    if (info?.error) return null;
    // Header day-change must update even when interval/request races (MMM TF ≠ header TF)
    if (String(symbol || '').toUpperCase() !== String(activeSymbol || '').toUpperCase()) return null;
    cachedMarketInfo = info;
    updatePriceChangeDisplay(cachedMarketInfo);
    if (drawOverlays && isChartReady && candleSeries) {
      drawAllIndicators(cachedMarketInfo);
    }
    return info;
  } catch (e) { console.error('market-info fail:', e); return null; }
}

/** Header day-change refresh — independent of legacy chart readiness. */
async function refreshHeaderDayChange(symbol = activeSymbol) {
  const sym = String(symbol || activeSymbol || 'NIFTY').toUpperCase();
  return fetchMarketInfo(sym, _symbolRequestSeq, activeInterval || 5, { drawOverlays: false });
}

// ── Price change display (header) ──
function updatePriceChangeDisplay(info) {
  if (!info || typeof info !== 'object') return;
  const price = Number(info.current_price);
  const prev = Number(info.prev_day_close);
  if (Number.isFinite(price) && price > 0 && Number.isFinite(prev) && prev > 0) {
    _updateHeaderPriceBox(price, prev);
    return;
  }
  // Fall back to API-provided change fields
  const box = document.getElementById('priceChangeBox');
  const ltp = document.getElementById('headerLtp');
  const chg = document.getElementById('headerChange');
  const pct = document.getElementById('headerChangePct');
  if (!box) return;

  if (Number.isFinite(price) && price > 0 && ltp) ltp.textContent = price.toFixed(2);
  const changePts = Number(info.day_change_pts);
  const changePct = Number(info.day_change_pct);
  if (Number.isFinite(changePts) && Number.isFinite(changePct)) {
    const sign = changePts >= 0 ? '+' : '';
    if (chg) chg.textContent = `${sign}${changePts.toFixed(2)}`;
    if (pct) pct.textContent = `(${sign}${changePct.toFixed(2)}%)`;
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
  if (!levels || !directionEl) return;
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
      _updateHeaderPriceBox(ltp);

      // Chart guards
      if (!lastCandle || !candleSeries || !isChartReady) return;

      // Throttle chart updates to ~10 fps
      const now = performance.now();
      if (now - lastTickTime < 100) return;
      lastTickTime = now;

      // Candle update — bucket by active TF (1m / 5m / 15m)
      const nowIST = Math.floor(Date.now() / 1000) + IST_OFFSET;
      const upd = _applyLiveCandleTick(lastCandle, ltp, activeInterval, nowIST);
      if (!upd) return;
      try {
        candleSeries.update(upd);
        lastCandle = upd;
      } catch (e) { console.error('[CHART] candle tick fail:', e, upd); }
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

    // Keep a newer live forming bar if REST history is still on the prior bucket
    const prevLive = lastCandle;
    if (
      prevLive
      && Number.isFinite(Number(prevLive.time))
      && Number(prevLive.time) > Number(candles[candles.length - 1].time)
    ) {
      candles = candles.concat([{
        time: Number(prevLive.time),
        open: Number(prevLive.open),
        high: Number(prevLive.high),
        low: Number(prevLive.low),
        close: Number(prevLive.close),
      }]);
    } else if (
      prevLive
      && candles.length
      && Number(prevLive.time) === Number(candles[candles.length - 1].time)
    ) {
      const h = candles[candles.length - 1];
      candles[candles.length - 1] = {
        time: h.time,
        open: Number(h.open),
        high: Math.max(Number(h.high), Number(prevLive.high)),
        low: Math.min(Number(h.low), Number(prevLive.low)),
        close: Number(prevLive.close),
      };
    }

    const isFirstLoad = !prevLive;
    safeSetData(candleSeries, candles);
    lastCandle = candles[candles.length - 1];

    if (isFirstLoad) _scrollToToday(candles);
    // Always refresh header day-change (points/%) — not only on first load
    fetchMarketInfo(requestedSymbol, requestSeq, requestedInterval);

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
  _mmmLiveSignal = null;
  _mmmLiveSignalFeed = 'LIVE';
  _mmmLiveSignalSym = '';
  _mmmObStripSignalKey = '';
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
  _mmmClearSavedViews();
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
  refreshHeaderDayChange(symbol);

  _mmmEnsureChartInstances(true);

  // Kill old WS immediately
  if (wsReconnectTimer) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
  if (ws) {
    ws.onopen = null; ws.onmessage = null; ws.onerror = null; ws.onclose = null;
    try { ws.close(); } catch {} ws = null;
  }

  // MMM is the sole trade workspace — skip legacy ScalpX chart rebuild
  if (chartContainer) {
    destroyChart();
    initChart();
    await loadData(symbol, switchSeq);
    if (!_isCurrentSymbolRequest(symbol, requestedInterval, switchSeq)) return;
    await restoreCachedLevels(symbol);
    if (!_isCurrentSymbolRequest(symbol, requestedInterval, switchSeq)) return;
    connectStream(symbol);
    startAutoRefresh();
  }

  loadHistory(symbol);

  // Sync option chain with new symbol if Options tab is active
  const optTab = document.querySelector('.sidebar-tab[data-tab="options"]');
  if (optTab && optTab.classList.contains('active')) {
    loadExpiries(symbol);
    loadPositions();
  }
  if (_activePage === 'oi') loadOiHeatmap();

  if (!_mmmInitialized) {
    _mmmInitialized = true;
    mmmInit();
  } else {
    await mmmRefresh();
    if (symbol !== activeSymbol || switchSeq !== _symbolRequestSeq) return;
    _mmmConnectStream();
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
  const next = Number(tf);
  if (![1, 5, 15].includes(next)) return;
  activeInterval = next;
  sessionStorage.setItem('activeInterval', String(next));
  _symbolRequestSeq += 1;
  const switchSeq = _symbolRequestSeq;

  // Header TF drives MMM charts (primary trade UI)
  if (typeof mmmSetInterval === 'function') {
    try { await mmmSetInterval(next); } catch (e) { console.warn('mmmSetInterval', e); }
  }
  if (_activeTradeTab === 'mmm') return;

  // Legacy chart path (non-MMM tabs)
  destroyChart();
  if (!initChart()) {
    setStatus('✗ Chart init failed on TF switch');
    return;
  }

  lastCandle = null;
  setStatus(`Loading ${next}m candles...`);

  await loadData(activeSymbol, switchSeq);
  if (switchSeq !== _symbolRequestSeq) return;
  await restoreCachedLevels(activeSymbol);
  if (switchSeq !== _symbolRequestSeq) return;
  startAutoRefresh();
}

tfButtons.forEach(btn => {
  btn.addEventListener('click', () => {
    tfButtons.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    switchTimeframe(parseInt(btn.dataset.tf));
  });
});

refreshBtn?.addEventListener('click', () => generateLevels(activeSymbol));

// ══════════════════════════════════════════════════════════════════
// AUTO REFRESH (candles only – levels are manual)
// ══════════════════════════════════════════════════════════════════
function startAutoRefresh() {
  if (autoRefreshInterval) clearInterval(autoRefreshInterval);
  // 1m needs periodic history reconcile so WS bucket drift / missed bars heal.
  // 5m/15m refresh slower — WS handles intra-bar LTP.
  const ms = activeInterval <= 1 ? 15000 : (activeInterval <= 5 ? 45000 : 60000);
  autoRefreshInterval = setInterval(() => {
    if (_isAuthPauseActive()) return;
    if (!isChartReady || !candleSeries) return;
    loadData(activeSymbol, _symbolRequestSeq);
  }, ms);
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

// Initial page bootstrap moved to end of file (after MMM engine vars are defined).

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
  const syncBtn = document.getElementById('syncTradesBtn');
  const resetPaperBtn = document.getElementById('resetPaperBtn');
  const fundsSub = document.getElementById('tjFundsSub');
  if (badge) badge.textContent = `${modeLabel} MODE`;
  if (recentTitle) recentTitle.textContent = `Recent ${mode === 'live' ? 'Live' : 'Paper'} Trades`;
  if (journalTitle) journalTitle.textContent = 'Trader Journal';
  if (title) title.textContent = mode === 'live' ? 'Trader Journal' : 'Trader Journal · Paper';
  if (livePanel) livePanel.style.display = 'block';
  if (paperPanel) paperPanel.style.display = 'none';
  if (verified) verified.style.display = mode === 'live' ? 'inline-flex' : 'none';
  if (syncBtn) syncBtn.style.display = mode === 'live' ? '' : 'none';
  if (resetPaperBtn) resetPaperBtn.style.display = mode === 'paper' ? '' : 'none';
  if (fundsSub && mode === 'paper') fundsSub.textContent = 'Virtual capital · paper @ ₹10,000';
}

function _refreshModeAwareViews() {
  loadPositions();
  loadEquityCurve();
  loadLiveTradeJournal();
  // loadStats → loadTraderJournal (single path; avoid duplicate races)
  loadStats();
}

function _tjMoney(v, signed = true) {
  const n = Number(v || 0);
  const abs = `₹${Math.abs(n).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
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
let _tjHistPeriod = 'month'; // week | month | year
let _tjHistMonthKey = '';
let _tjHistChartMode = 'cumulative';
let _tjHistoryCache = {};
let _tjAnalytics = null;
let _tjHistChart = null;

function tjSwitchTab(name) {
  _tjActiveTab = name || 'closed';
  document.querySelectorAll('.tj-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tjTab === _tjActiveTab);
  });
  ['closed', 'open', 'diary', 'book', 'analytics', 'orders', 'history'].forEach(key => {
    const panel = document.getElementById(`tjPanel${key.charAt(0).toUpperCase()}${key.slice(1)}`);
    if (panel) panel.classList.toggle('active', key === _tjActiveTab);
  });
  if (_tjActiveTab === 'history') {
    requestAnimationFrame(() => _tjDrawHistChart());
  }
  if (_tjActiveTab === 'analytics') {
    loadTradeAnalyticsLedger();
  }
}

async function resetPaperAnalytics() {
  if (!confirm('Reset ALL paper trades and restart analytics at ₹10,000?\n\nThis backs up the DB first. Live Dhan ledger is kept.')) {
    return;
  }
  try {
    setStatus('Resetting paper analytics…');
    const r = await fetch('/api/admin/reset-analytics', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        confirm: 'RESET_ANALYTICS',
        keep_live_journal: true,
        force: true,
        scope: 'paper',
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      setStatus(`Paper reset failed: ${d.detail || r.status}`);
      return;
    }
    setStatus(`🟢 Paper reset · deleted ${d.deleted?.paper_positions || 0} paper positions · capital ₹${Number(d.start_capital || 10000).toLocaleString('en-IN')}`);
    await loadTraderJournal();
    if (typeof loadStats === 'function') loadStats();
  } catch (e) {
    setStatus(`Paper reset failed: ${e.message || e}`);
  }
}

async function syncTradeLedger() {
  if (_currentTradeMode() !== 'live') {
    setStatus('Sync Trades is live-only — use Reset Paper in paper mode');
    return;
  }
  try {
    setStatus('Syncing Dhan trade book…');
    const r = await fetch('/api/live/sync-trades', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      setStatus(`Trade sync failed: ${d.detail || r.status}`);
      return;
    }
    setStatus(`🟢 Synced fills=${d.fills_upserted || 0} rounds=${d.rounds_upserted || 0}`);
    await loadTradeAnalyticsLedger();
    await loadTraderJournal();
  } catch (e) {
    setStatus(`Trade sync failed: ${e.message || e}`);
  }
}

async function exportTradeRoundsCsv() {
  try {
    const src = _currentTradeMode() === 'paper' ? 'paper' : '';
    const q = src ? `?source=${encodeURIComponent(src)}` : '';
    window.open(`/api/analytics/export.csv${q}`, '_blank');
  } catch (e) {
    setStatus(`Export failed: ${e.message || e}`);
  }
}

async function loadTradeAnalyticsLedger() {
  const body = document.getElementById('tjAnalyticsBody');
  const sumEl = document.getElementById('tjAnalyticsSummary');
  const src = _currentTradeMode() === 'paper' ? 'paper' : '';
  const srcQ = src ? `&source=${encodeURIComponent(src)}` : '';
  try {
    const [tr, sm] = await Promise.all([
      fetch(`/api/analytics/trades?limit=100${srcQ}`).then(r => r.json()),
      fetch(`/api/analytics/summary?${src ? `source=${encodeURIComponent(src)}` : ''}`).then(r => r.json()),
    ]);
    if (sumEl) {
      sumEl.textContent = `· ${sm.total || 0} rounds · WR ${sm.win_rate || 0}% · PnL ${_tjMoney(sm.total_pnl)} · PF ${sm.profit_factor || 0}`;
    }
    const rows = tr.trades || [];
    if (!body) return;
    if (!rows.length) {
      const hint = _currentTradeMode() === 'paper' ? ' — take paper fills' : ' — click Sync Trades';
      body.innerHTML = `<tr><td colspan="12" class="oc-empty">No ${_currentTradeMode()} trade_rounds yet${hint}</td></tr>`;
      return;
    }
    body.innerHTML = rows.map((r, i) => {
      const pnl = Number(r.realized_pnl || 0);
      let eng = '—';
      try {
        const ctx = r.context_json ? JSON.parse(r.context_json) : null;
        eng = (ctx && ctx.active_engine) ? String(ctx.active_engine) : '—';
      } catch (_) { /* ignore */ }
      return `<tr>
        <td>${i + 1}</td>
        <td>${_tjTimeShort(r.entry_time)}</td>
        <td>${_tjTimeShort(r.exit_time)}</td>
        <td>${r.symbol || '—'}</td>
        <td>${r.option_type || '—'}</td>
        <td>${r.strike || '—'}</td>
        <td>${r.qty || 0}</td>
        <td>${Number(r.entry_avg || 0).toFixed(2)}</td>
        <td>${Number(r.exit_avg || 0).toFixed(2)}</td>
        <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(pnl)}</td>
        <td>${r.outcome || '—'}</td>
        <td>${_mmmEscapeHtml ? _mmmEscapeHtml(eng) : eng}</td>
      </tr>`;
    }).join('');
  } catch (e) {
    if (body) body.innerHTML = `<tr><td colspan="12" class="oc-empty">Analytics load failed</td></tr>`;
  }
}

function tjSwitchHistory(period) {
  tjSetAnalyticsMode(period);
}

function tjSetAnalyticsMode(mode) {
  _tjHistPeriod = mode || 'month';
  document.querySelectorAll('.tj-an-mode').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.anMode === _tjHistPeriod);
  });
  const strip = document.getElementById('tjMonthStrip');
  if (strip) strip.style.display = _tjHistPeriod === 'month' ? '' : 'none';
  _tjRenderAnalytics();
}

function tjSelectMonth(key) {
  _tjHistMonthKey = key || _tjHistMonthKey;
  if (_tjAnalytics && Array.isArray(_tjAnalytics.months)) {
    _tjAnalytics.months.forEach(m => { m.selected = m.key === _tjHistMonthKey; });
  }
  _tjRenderMonthStrip();
  _tjRenderAnalytics();
}

function tjSetHistChart(mode) {
  _tjHistChartMode = mode || 'cumulative';
  document.querySelectorAll('.tj-an-chart-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.chart === _tjHistChartMode);
  });
  _tjDrawHistChart();
}

function _tjFmtHold(mins) {
  const m = Math.max(0, Number(mins) || 0);
  if (m < 1) return '—';
  if (m < 60) return `${Math.round(m)}m`;
  const h = Math.floor(m / 60);
  const rem = Math.round(m % 60);
  return rem ? `${h}h ${rem}m` : `${h}h`;
}

function _tjWinGauge(pct) {
  const p = Math.max(0, Math.min(100, Number(pct) || 0));
  const r = 14;
  const c = 2 * Math.PI * r;
  const dash = (p / 100) * c;
  const color = p >= 55 ? '#22c55e' : p >= 40 ? '#fbbf24' : '#ef4444';
  return `<span class="tj-win-gauge" title="${p.toFixed(1)}%">
    <svg width="36" height="22" viewBox="0 0 36 22">
      <path d="M4 18 A14 14 0 0 1 32 18" fill="none" stroke="rgba(255,255,255,0.1)" stroke-width="3" stroke-linecap="round"/>
      <path d="M4 18 A14 14 0 0 1 32 18" fill="none" stroke="${color}" stroke-width="3" stroke-linecap="round"
        stroke-dasharray="${dash} ${c}" />
    </svg>
    <b>${p.toFixed(0)}%</b>
  </span>`;
}

function _tjActiveAnalyticsBucket() {
  if (_tjHistPeriod === 'month' && _tjAnalytics) {
    const key = _tjHistMonthKey || _tjAnalytics.selected_month;
    const buckets = _tjAnalytics.month_buckets || {};
    return buckets[key] || {};
  }
  return (_tjHistoryCache && _tjHistoryCache[_tjHistPeriod]) || {};
}

function _tjRenderMonthStrip() {
  const strip = document.getElementById('tjMonthStrip');
  if (!strip || !_tjAnalytics) return;
  const months = _tjAnalytics.months || [];
  strip.innerHTML = months.map(m => {
    const sel = m.key === (_tjHistMonthKey || _tjAnalytics.selected_month);
    return `<button type="button" class="tj-month-pill tone-${m.tone || 'flat'}${sel ? ' selected' : ''}"
      onclick="tjSelectMonth('${m.key}')" title="${_tjMoney(m.pnl)} · ${m.trades || 0} trades">${m.label}</button>`;
  }).join('');
}

function _tjRenderAnalytics() {
  const bucket = _tjActiveAnalyticsBucket();
  const fy = document.getElementById('tjAnFy');
  if (fy) fy.textContent = (_tjAnalytics && _tjAnalytics.fy_label) || 'FY—';

  const label = document.getElementById('tjAnPeriodLabel');
  if (label) {
    if (_tjHistPeriod === 'month') {
      label.textContent = bucket.label || (_tjHistMonthKey || '—');
    } else if (_tjHistPeriod === 'week') {
      label.textContent = 'This week';
    } else {
      label.textContent = 'This year';
    }
  }

  const gross = Number(bucket.gross_pnl != null ? bucket.gross_pnl : bucket.pnl || 0);
  const net = Number(bucket.net_pnl != null ? bucket.net_pnl : gross);
  const charges = Number(bucket.charges || 0);
  const _c = (id, val, color) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = val;
    if (color) el.style.color = color;
  };
  _c('tjAnGross', _tjMoney(gross), _tjColor(gross));
  _c('tjAnNet', _tjMoney(net), _tjColor(net));
  _c('tjAnCharges', _tjMoney(charges, false), '#94a3b8');

  const br = bucket.breakdown || {};
  const rows = [
    { name: 'Intraday', ...(br.intraday || {}) },
    { name: 'Carry Forward', ...(br.carry || {}) },
    { name: 'Total', ...(br.total || bucket) },
  ];
  const body = document.getElementById('tjAnBreakdown');
  if (body) {
    const hasAny = rows.some(r => Number(r.trades || 0) > 0);
    body.innerHTML = hasAny ? rows.map(r => {
      const pnl = Number(r.pnl != null ? r.pnl : r.gross_pnl || 0);
      return `<tr class="${r.name === 'Total' ? 'tj-an-total' : ''}">
        <td>${r.name}</td>
        <td>${r.trades || 0}</td>
        <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(pnl)}</td>
        <td>${_tjWinGauge(r.win_rate)}</td>
        <td>${_tjFmtHold(r.avg_hold_mins)}</td>
        <td>${Number(r.profit_factor || 0).toFixed(2)}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="6" class="oc-empty">No trades in this period</td></tr>';
  }

  const histBody = document.getElementById('tjHistBody');
  const trades = bucket.rows || [];
  if (histBody) {
    histBody.innerHTML = trades.length ? trades.map((r, i) => {
      const pnl = Number(r.pnl || 0);
      const pct = Number(r.return_pct || 0);
      return `<tr>
        <td>${i + 1}</td>
        <td>${_tjTimeShort(r.entry_time)}</td>
        <td>${_tjTimeShort(r.exit_time)}</td>
        <td>${r.symbol || '--'}</td>
        <td>${r.option_type || '--'}</td>
        <td>${r.strike || '--'}</td>
        <td>${Number(r.premium_buy || 0).toFixed(2)}</td>
        <td>${Number(r.premium_sell || 0).toFixed(2)}</td>
        <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(pnl)}</td>
        <td class="${pct >= 0 ? 'pnl-pos' : 'pnl-neg'}">${pct.toFixed(1)}%</td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" class="oc-empty">No trades in this period</td></tr>';
  }

  _tjDrawHistChart();
}

function _tjDrawHistChart() {
  const el = document.getElementById('tjHistChart');
  if (!el || typeof window.LightweightCharts === 'undefined') return;
  const bucket = _tjActiveAnalyticsBucket();
  const series = Array.isArray(bucket.series) ? bucket.series : [];
  if (!_tjHistChart) {
    el.innerHTML = '';
    _tjHistChart = window.LightweightCharts.createChart(el, {
      width: el.clientWidth || 640,
      height: 220,
      layout: { background: { color: 'transparent' }, textColor: '#94a3b8' },
      grid: { vertLines: { color: 'rgba(255,255,255,0.04)' }, horzLines: { color: 'rgba(255,255,255,0.04)' } },
      rightPriceScale: { borderVisible: false },
      timeScale: { borderVisible: false, timeVisible: true },
    });
    window.addEventListener('resize', () => {
      if (_tjHistChart && el) _tjHistChart.applyOptions({ width: el.clientWidth || 640 });
    });
  }
  // wipe old series
  try {
    (_tjHistChart._tjSeriesList || []).forEach(s => { try { _tjHistChart.removeSeries(s); } catch (e) {} });
  } catch (e) {}
  _tjHistChart._tjSeriesList = [];

  if (!series.length) {
    el.classList.add('is-empty');
    return;
  }
  el.classList.remove('is-empty');

  const toTime = (t) => {
    const s = String(t || '');
    const d = s.slice(0, 10);
    if (/^\d{4}-\d{2}-\d{2}$/.test(d)) return d;
    return d;
  };

  const mergeByDay = (points, valueKey) => {
    const map = new Map();
    points.forEach((p, i) => {
      const time = toTime(p.t) || `1970-01-${String((i % 28) + 1).padStart(2, '0')}`;
      const prev = map.get(time);
      const val = Number(p[valueKey] || 0);
      if (!prev) map.set(time, { time, value: val, wins: Number(p.win || 0), n: 1 });
      else {
        if (valueKey === 'pnl') prev.value += val;
        else prev.value = val; // cumulative already ordered
        prev.wins += Number(p.win || 0);
        prev.n += 1;
      }
    });
    return Array.from(map.values()).sort((a, b) => String(a.time).localeCompare(String(b.time)));
  };

  if (_tjHistChartMode === 'winrate') {
    let wins = 0;
    let n = 0;
    const data = mergeByDay(series, 'pnl').map((p) => {
      // approximate from series win flags via re-scan
      return p;
    });
    // rebuild winrate from original series chronologically
    const byDay = new Map();
    series.forEach((p, i) => {
      const time = toTime(p.t) || `1970-01-${String((i % 28) + 1).padStart(2, '0')}`;
      const cur = byDay.get(time) || { time, wins: 0, n: 0 };
      cur.wins += Number(p.win || 0);
      cur.n += 1;
      byDay.set(time, cur);
    });
    const days = Array.from(byDay.values()).sort((a, b) => String(a.time).localeCompare(String(b.time)));
    const wr = days.map((d) => {
      wins += d.wins;
      n += d.n;
      return { time: d.time, value: n ? (wins / n) * 100 : 0 };
    });
    const s = _tjHistChart.addLineSeries({ color: '#38bdf8', lineWidth: 2 });
    s.setData(wr);
    _tjHistChart._tjSeriesList.push(s);
  } else if (_tjHistChartMode === 'net') {
    const data = mergeByDay(series, 'pnl');
    const s = _tjHistChart.addHistogramSeries({
      color: '#22c55e',
      priceFormat: { type: 'price', precision: 2, minMove: 0.01 },
    });
    s.setData(data.map(d => ({ time: d.time, value: d.value, color: d.value >= 0 ? 'rgba(34,197,94,0.7)' : 'rgba(239,68,68,0.7)' })));
    _tjHistChart._tjSeriesList.push(s);
  } else {
    // last cumulative per day
    const map = new Map();
    series.forEach((p, i) => {
      const time = toTime(p.t) || `1970-01-${String((i % 28) + 1).padStart(2, '0')}`;
      map.set(time, Number(p.cumulative || 0));
    });
    const data = Array.from(map.entries()).map(([time, value]) => ({ time, value }))
      .sort((a, b) => String(a.time).localeCompare(String(b.time)));
    const s = _tjHistChart.addAreaSeries({
      lineColor: '#22c55e',
      topColor: 'rgba(34,197,94,0.35)',
      bottomColor: 'rgba(34,197,94,0.02)',
      lineWidth: 2,
    });
    s.setData(data);
    _tjHistChart._tjSeriesList.push(s);
  }
  try { _tjHistChart.timeScale().fitContent(); } catch (e) {}
}

function _tjRenderHistoryPeriod(_period) {
  _tjRenderAnalytics();
}

let _tjProjYears = 5;
let _tjCompoundCache = null;
let _tjDiaryCache = null;
let _tjProjChart = null;

function tjSetProjYears(y) {
  // Projection / spiral chart removed from Trade Monitor.
  if (!document.getElementById('tjProjChart')) return;
  _tjProjYears = Math.max(1, Math.min(5, Number(y) || 5));
  document.querySelectorAll('.tj-proj-btn').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.years) === _tjProjYears);
  });
  _tjRenderYearMarks();
  _tjDrawProjChart();
}

function _tjRenderYearMarks() {
  const el = document.getElementById('tjYearMarks');
  const c = _tjCompoundCache || {};
  const marks = (c.projection && c.projection.year_marks) || [];
  if (!el) return;
  el.innerHTML = marks.filter(m => m.year <= _tjProjYears).map(m => `
    <div class="tj-year-mark">
      <div class="tj-year-mark-y">Year ${m.year}</div>
      <div class="tj-year-mark-f">Spiral <b>${_tjMoney(m.fantasy, false)}</b></div>
      <div class="tj-year-mark-r">Real pace <b>${_tjMoney(m.real, false)}</b></div>
    </div>
  `).join('');
}

function _tjDrawProjChart() {
  const el = document.getElementById('tjProjChart');
  if (!el || typeof window.LightweightCharts === 'undefined') return;
  const c = _tjCompoundCache || {};
  const fant = (c.projection && c.projection.fantasy) || [];
  const real = (c.projection && c.projection.real) || [];
  const months = _tjProjYears * 12;
  if (!_tjProjChart) {
    el.innerHTML = '';
    _tjProjChart = window.LightweightCharts.createChart(el, {
      width: el.clientWidth || 640,
      height: 200,
      layout: { background: { color: 'transparent' }, textColor: '#94a3b8' },
      grid: { vertLines: { color: 'rgba(255,255,255,0.04)' }, horzLines: { color: 'rgba(255,255,255,0.04)' } },
      rightPriceScale: {
        borderVisible: false,
        scaleMargins: { top: 0.1, bottom: 0.05 },
      },
      localization: {
        priceFormatter: (p) => Number(p).toLocaleString('en-IN', {
          maximumFractionDigits: 0,
        }),
      },
      timeScale: { borderVisible: false },
    });
    window.addEventListener('resize', () => {
      if (_tjProjChart && el) _tjProjChart.applyOptions({ width: el.clientWidth || 640 });
    });
  }
  try {
    (_tjProjChart._tjSeriesList || []).forEach(s => { try { _tjProjChart.removeSeries(s); } catch (e) {} });
  } catch (e) {}
  _tjProjChart._tjSeriesList = [];
  if (!fant.length) {
    el.classList.add('is-empty');
    return;
  }
  el.classList.remove('is-empty');
  // synthetic monthly times from a fixed epoch
  const base = Date.UTC(2026, 0, 1) / 1000;
  const mk = (arr) => arr.slice(0, months + 1).map((p, i) => ({
    time: base + i * 30 * 86400,
    value: Number(p.equity || 0),
  }));
  const sF = _tjProjChart.addAreaSeries({
    lineColor: '#a78bfa',
    topColor: 'rgba(167,139,250,0.35)',
    bottomColor: 'rgba(167,139,250,0.02)',
    lineWidth: 2,
    title: 'Spiral',
  });
  sF.setData(mk(fant));
  const sR = _tjProjChart.addLineSeries({
    color: '#38bdf8',
    lineWidth: 2,
    title: 'Real pace',
  });
  sR.setData(mk(real));
  _tjProjChart._tjSeriesList.push(sF, sR);
  try { _tjProjChart.timeScale().fitContent(); } catch (e) {}
}

function _tjPct(v, digits = 2) {
  const n = Number(v || 0);
  const abs = `${Math.abs(n).toLocaleString('en-IN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}%`;
  return `${n >= 0 ? '+' : '-'}${abs}`;
}

function _tjRenderPaceTracker(c, summary) {
  // Spiral fantasy UI removed — only keep today's capital % on the P&L hero.
  const todayPct = Number((summary && summary.today_capital_pct) || 0);
  const todayClosed = Number((summary && summary.closed_count) || 0);
  const realized = Number((summary && summary.realized_pnl) || 0);
  const todayEl = document.getElementById('tjTodayCapitalPct');
  if (todayEl) {
    if (todayClosed <= 0 && Math.abs(realized) < 1e-9) {
      todayEl.textContent = 'on capital — (no closed trade today)';
      todayEl.style.color = '';
    } else {
      todayEl.textContent = `on capital ${_tjPct(todayPct, 2)}`;
      todayEl.style.color = todayPct >= 0 ? '#86efac' : '#fca5a5';
    }
  }
  const sessPct = document.getElementById('tjSessionCapitalPct');
  if (sessPct) {
    if (todayClosed <= 0 && Math.abs(realized) < 1e-9) {
      sessPct.textContent = '—';
      sessPct.style.color = '';
    } else {
      sessPct.textContent = _tjPct(todayPct, 2);
      sessPct.style.color = todayPct >= 0 ? '#86efac' : '#fca5a5';
    }
  }
  const sessPnl = document.getElementById('tjSessionPnl');
  if (sessPnl) {
    sessPnl.textContent = _tjMoney(realized);
    sessPnl.style.color = _tjColor(realized);
  }
}

function _tjRenderCompounding(c) {
  // Professional capital strip only — no fib/spiral projection UI.
  if (!c) return;
  _tjCompoundCache = c;
  const _s = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
  _s('tjCompStart', _tjMoney(c.start_capital, false));
  _s('tjCompEquity', _tjMoney(c.current_equity, false));
}

function _tjRenderDiary(diary) {
  _tjDiaryCache = diary || {};
  const snap = (_tjDiaryCache.snapshot) || {};
  const _s = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
  _s('tjDiarySnapLabel', snap.label || '—');
  const netEl = document.getElementById('tjDiaryNet');
  if (netEl) {
    netEl.textContent = _tjMoney(snap.net_pnl);
    netEl.style.color = _tjColor(snap.net_pnl);
  }
  const bp = snap.most_profitable_period || {};
  const ba = snap.most_profitable_all_time || {};
  _s('tjDiaryBestPeriod', bp.pnl != null ? `${_tjMoney(bp.pnl)} · ${bp.date || ''}` : '—');
  _s('tjDiaryBestAll', ba.pnl != null ? `${_tjMoney(ba.pnl)} · ${ba.date || ''}` : '—');

  const stats = document.getElementById('tjDiaryStats');
  if (stats) {
    stats.innerHTML = [
      ['Trading Days', snap.trading_days],
      ['Traded On', snap.traded_on],
      ['In-Profit Days', snap.in_profit_days],
      ['Winning Streak', snap.winning_streak],
      ['Current Streak', snap.current_streak],
    ].map(([lbl, v]) => `<div class="tj-diary-stat"><b>${v != null ? v : 0}</b><span>${lbl}</span></div>`).join('');
  }

  const cals = document.getElementById('tjDiaryCals');
  const months = _tjDiaryCache.calendars || [];
  if (cals) {
    const dow = ['M', 'T', 'W', 'T', 'F', 'S', 'S'];
    cals.innerHTML = months.map(m => {
      const cells = (m.cells || []).map(c => {
        if (!c.day) return `<span class="tj-cal-cell empty"></span>`;
        const tone = c.tone || 'none';
        const title = c.pnl != null ? `${c.date}: ${_tjMoney(c.pnl)}` : c.date;
        return `<span class="tj-cal-cell tone-${tone}" title="${title}"><i>${c.day}</i></span>`;
      }).join('');
      return `<div class="tj-cal-month">
        <div class="tj-cal-head">${m.label}</div>
        <div class="tj-cal-dow">${dow.map(d => `<span>${d}</span>`).join('')}</div>
        <div class="tj-cal-grid">${cells}</div>
        <div class="tj-cal-total ${Number(m.month_pnl) >= 0 ? 'up' : 'down'}">${_tjMoney(m.month_pnl)}</div>
      </div>`;
    }).join('');
  }
  const insight = document.getElementById('tjDiaryInsight');
  const focus = months[1] || months[0];
  if (insight) insight.textContent = focus && focus.insight ? `🔥 ${focus.insight}` : '';

  const sumBody = document.getElementById('tjDiarySummary');
  const rows = _tjDiaryCache.summary_rows || [];
  if (sumBody) {
    sumBody.innerHTML = rows.length ? rows.map(r => {
      const pnl = Number(r.overall_pnl || 0);
      return `<tr>
        <td>${r.month}</td>
        <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(pnl)}</td>
        <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(r.net_pnl)}</td>
        <td>${r.total_trades || 0}</td>
        <td>${_tjMoney(r.charges, false)}</td>
        <td>${r.traded_days || 0}</td>
        <td>${r.profit_days || 0}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="7" class="oc-empty">No monthly summary yet</td></tr>';
  }
}

let _tjLoadSeq = 0;

async function loadTraderJournal() {
  if (_isAuthPauseActive()) return;
  const mode = _currentTradeMode();
  const seq = ++_tjLoadSeq;
  try {
    let res = await fetch(`/api/trader-journal?mode=${encodeURIComponent(mode)}`);
    // Live fallback for older servers without /api/trader-journal
    if (!res.ok && mode === 'live') {
      res = await fetch('/api/live/journal');
    }
    // Drop stale responses (mode switched while a slow Dhan journal was in flight)
    if (seq !== _tjLoadSeq || mode !== _currentTradeMode()) return;
    if (!res.ok) {
      // Still flip badges so paper isn't stuck showing LIVE after a failed journal load
      _updatePerformanceModeUI(mode);
      if (mode === 'paper') {
        const fundsSub = document.getElementById('tjFundsSub');
        if (fundsSub) fundsSub.textContent = 'Virtual capital · paper @ ₹10,000';
        const asof = document.getElementById('tjAsOf');
        if (asof) asof.textContent = 'Restart dashboard to load paper journal API';
      }
      return;
    }
    const data = await res.json();
    if (seq !== _tjLoadSeq || mode !== _currentTradeMode()) return;
    if (!data.success) return;
    _updatePerformanceModeUI(mode);
    const s = data.summary || {};
    const funds = data.funds || {};
    const _s = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
    const _c = (id, val, color) => { const el = document.getElementById(id); if (el) { el.textContent = val; el.style.color = color; } };

    _s('tjFundsAvail', _tjMoney(funds.available_balance, false));
    _s('tjFundsUsed', _tjMoney(funds.utilized_margin, false));
    _s('tjFundsSod', _tjMoney(funds.sod_limit != null ? funds.sod_limit : funds.start_capital, false));
    const fundsSub = document.getElementById('tjFundsSub');
    if (fundsSub) {
      if (mode === 'paper' || funds.virtual) {
        fundsSub.textContent = `Virtual capital · paper @ ₹${Number(funds.start_capital || s.start_capital || 10000).toLocaleString('en-IN')}`;
      } else {
        fundsSub.textContent = funds.ok === false ? 'Funds feed unavailable' : 'Dhan margin · live';
      }
    }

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

    _tjRenderCompounding(data.compounding || {});
    _tjRenderPaceTracker(data.compounding || {}, s);
    _tjRenderDiary(data.diary || {});
    _tjHistoryCache = data.history || {};
    _tjAnalytics = (data.history && data.history.analytics) || null;
    if (_tjAnalytics) {
      _tjHistMonthKey = _tjAnalytics.selected_month || _tjHistMonthKey;
      const fy = document.getElementById('tjAnFy');
      if (fy) fy.textContent = _tjAnalytics.fy_label || 'FY—';
      _tjRenderMonthStrip();
    }
    tjSetAnalyticsMode(_tjHistPeriod || 'month');
    try { await loadTradeAnalyticsLedger(); } catch (_) { /* optional */ }
    if (seq !== _tjLoadSeq || mode !== _currentTradeMode()) return;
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
      }).join('') : `<tr><td colspan="9" class="oc-empty">No closed ${mode} positions yet</td></tr>`;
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
      }).join('') : `<tr><td colspan="8" class="oc-empty">No open ${mode} positions</td></tr>`;
    }

    const bookBody = document.getElementById('tjBookBody');
    const book = data.trade_book || [];
    if (bookBody) {
      bookBody.innerHTML = book.length ? book.map((r, i) => {
        const pnl = Number(r.pnl || 0);
        const pct = Number(r.return_pct || 0);
        return `<tr>
          <td>${i + 1}</td>
          <td>${_tjTimeShort(r.entry_time)}</td>
          <td>${_tjTimeShort(r.exit_time)}</td>
          <td>${r.symbol || '--'}</td>
          <td>${r.option_type || '--'}</td>
          <td>${r.strike || '--'}</td>
          <td>${Number(r.premium_buy || 0).toFixed(2)}</td>
          <td>${Number(r.premium_sell || 0).toFixed(2)}</td>
          <td>${r.qty || 0}</td>
          <td>${_tjMoney(r.invested, false)}</td>
          <td class="${pnl >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_tjMoney(pnl)}</td>
          <td class="${pct >= 0 ? 'pnl-pos' : 'pnl-neg'}">${pct.toFixed(1)}%</td>
        </tr>`;
      }).join('') : '<tr><td colspan="12" class="oc-empty">No closed trades in local book yet — exits sync here after fills</td></tr>';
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
      }).join('') : `<tr><td colspan="10" class="oc-empty">${mode === 'paper' ? 'No broker orders in paper mode' : 'No orders from Dhan'}</td></tr>`;
    }

    // Keep bell in sync with broker order book (TRADED / REJECTED + RMS reason)
    _ingestJournalOrdersIntoNotifications(orders, { silent: true });
    tjSwitchTab(_tjActiveTab);
  } catch (e) {
    if (!_isAuthPauseActive()) console.error('Trader journal fail:', e);
  }
}

/** @deprecated alias — use loadTraderJournal */
async function loadLiveTraderJournal() {
  return loadTraderJournal();
}

async function loadStats() {
  if (_isAuthPauseActive()) return;
  const mode = _currentTradeMode();
  _updatePerformanceModeUI(mode);
  // Both paper and live use the unified Trader Journal
  await loadTraderJournal();
  if (mode === 'live') return;
  // Paper: also keep legacy /api/stats fields populated for any leftover widgets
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
[['CE', mmmCeQtyInput, 'mmmLotQty_CE'], ['PE', mmmPeQtyInput, 'mmmLotQty_PE']].forEach(([side, el, key]) => {
  if (!el) return;
  const saved = (() => {
    try { return localStorage.getItem(key) || localStorage.getItem('mmmLotQty'); } catch { return null; }
  })();
  _mmmSetLotQuantity(saved || qtyInput?.value || 1, side);
  el.addEventListener('input', () => _mmmSetLotQuantity(el.value, side));
  el.addEventListener('blur', () => _mmmSetLotQuantity(el.value, side));
});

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
  if (norm === 'BLOCKED') return true;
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

function _loadHeaderNotifications() {
  try {
    const raw = localStorage.getItem(_HEADER_NOTIFY_STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return;
    _headerNotifications = parsed
      .filter(item => item && typeof item === 'object')
      .slice(0, _MAX_HEADER_NOTIFICATIONS)
      .map(item => ({
        id: String(item.id || `${Date.now()}_${Math.random().toString(36).slice(2, 7)}`),
        outcome: String(item.outcome || 'NOTICE'),
        detail: String(item.detail || ''),
        tone: String(item.tone || _headerNotificationTone(item.outcome)),
        time: String(item.time || ''),
        orderId: item.orderId ? String(item.orderId) : '',
      }));
    _headerNotifications.forEach(item => {
      if (item.orderId) _headerNotifySeenOrderIds.add(item.orderId);
    });
  } catch {}
}

function _persistHeaderNotifications() {
  try {
    localStorage.setItem(_HEADER_NOTIFY_STORAGE_KEY, JSON.stringify(_headerNotifications.slice(0, _MAX_HEADER_NOTIFICATIONS)));
  } catch {}
}

function _pushHeaderNotification(outcome, detail, price, extras = null) {
  const normalizedDetail = String(detail || '').trim();
  const normalizedPrice = typeof price === 'number' ? price : Number(price || 0);
  const fullDetail = normalizedPrice > 0 && !normalizedDetail.includes('₹')
    ? `${normalizedDetail} @ ₹${normalizedPrice.toFixed(2)}`
    : normalizedDetail;
  const orderId = extras && extras.orderId ? String(extras.orderId) : '';
  const silent = !!(extras && extras.silent);
  if (orderId && _headerNotifySeenOrderIds.has(orderId)) {
    // Update existing row with latest status/message instead of duplicating
    const existing = _headerNotifications.find(item => item.orderId === orderId);
    if (existing) {
      existing.outcome = String(outcome || existing.outcome || 'NOTICE').trim();
      existing.detail = fullDetail || existing.detail;
      existing.tone = _headerNotificationTone(existing.outcome);
      if (extras.time) existing.time = extras.time;
      _persistHeaderNotifications();
      _renderHeaderNotifications();
      return;
    }
  }
  if (orderId) _headerNotifySeenOrderIds.add(orderId);
  _headerNotifications.unshift({
    id: `${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
    outcome: String(outcome || 'NOTICE').trim(),
    detail: fullDetail,
    tone: _headerNotificationTone(outcome),
    time: (extras && extras.time) || _formatIstTime(new Date(), { hour12: true, withSeconds: true }),
    orderId,
  });
  _headerNotifications = _headerNotifications.slice(0, _MAX_HEADER_NOTIFICATIONS);
  if (!silent && !_headerNotificationOpen) _headerNotificationUnread += 1;
  _persistHeaderNotifications();
  _renderHeaderNotifications();
}

function _ingestJournalOrdersIntoNotifications(orders, { silent = true } = {}) {
  if (!Array.isArray(orders) || !orders.length) return;
  // Oldest first so latest statuses win when updating by orderId
  const rows = [...orders].reverse();
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const orderId = String(row.order_id || row.orderId || '').trim();
    const status = String(row.status || row.order_status || '').trim().toUpperCase();
    if (!status) continue;
    const side = String(row.side || row.transaction_type || '').toUpperCase();
    const otype = String(row.option_type || '').toUpperCase();
    const strike = row.strike != null ? row.strike : '';
    const qty = row.qty != null ? row.qty : (row.quantity != null ? row.quantity : '');
    const msg = String(row.message || row.error || '').trim();
    const sym = String(row.symbol || '').toUpperCase();
    const price = Number(row.avg || row.avg_traded_price || row.price || 0);
    const detailParts = [
      [side, otype, strike].filter(v => v !== '' && v != null).join(' '),
      qty !== '' && qty != null ? `x${qty}` : '',
      orderId ? `Order ${orderId}` : '',
      msg || status,
    ].filter(Boolean);
    const detail = `${sym ? sym + ' · ' : ''}${detailParts.join(' · ')}`;
    let outcome = status;
    if (['TRADED', 'COMPLETE', 'FILLED'].includes(status)) {
      outcome = side === 'SELL' ? 'PROFIT' : 'ENTRY';
    } else if (status === 'FAILED') {
      outcome = 'FAIL';
    }
    const isNew = !(orderId && _headerNotifySeenOrderIds.has(orderId));
    _pushHeaderNotification(outcome, detail, price, {
      orderId,
      time: row.time || row.broker_time || row.updated_at || row.created_at || undefined,
      silent: silent || !isNew,
    });
  }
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
  _headerNotifySeenOrderIds.clear();
  _persistHeaderNotifications();
  _renderHeaderNotifications();
}

document.addEventListener('click', (event) => {
  if (!_headerNotificationOpen || !headerNotifyWrap) return;
  if (headerNotifyWrap.contains(event.target)) return;
  _headerNotificationOpen = false;
  _renderHeaderNotifications();
});

_loadHeaderNotifications();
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

  // Header day change (points/%) — does not depend on legacy chart init
  refreshHeaderDayChange(activeSymbol);

  loadSetupEngine();
  loadStats();
  loadLiveTradeJournal();
  loadHistory(activeSymbol);
  loadPositions();
  loadEquityCurve();
  fetchTradingMode();

  // Warm option-chain cache for MMM strike lookups (ScalpX panel removed)
  loadExpiries(activeSymbol);
  connectOptionStream();
})();

// ── Chart boot: waits for LightweightCharts CDN ──
waitForLibrary(async () => {
  if (_activePage === 'trade') {
    switchTradeTab('mmm');
  }
});

// Periodic stats refresh (30s for structural changes; unrealized P&L is live-pushed from WS)
setInterval(() => {
  if (_activePage === 'performance') loadTraderJournal();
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
      if (ocExpirySelect) ocExpirySelect.innerHTML = '<option>No expiries</option>';
      return;
    }

    const todayStr = _todayIstDate();
    const currentWeeklyIdx = ocExpiries.findIndex(e => e >= todayStr);
    const selectedIdx = currentWeeklyIdx >= 0 ? currentWeeklyIdx : 0;

    if (ocExpirySelect) {
      ocExpirySelect.innerHTML = ocExpiries.map((e, i) =>
        `<option value="${e}"${i === selectedIdx ? ' selected' : ''}>${e}${i === selectedIdx ? ' (weekly)' : ''}</option>`
      ).join('');
    }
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
    if (ocTableBody) {
      ocTableBody.innerHTML = '<tr><td colspan="7" class="oc-empty">Failed to load option chain</td></tr>';
    }
  }
}

function renderOptionChain(data) {
  if (!ocTableBody) return;
  const strikes = data.strikes || [];
  const spot = data.spot_price || 0;
  const maxCeOi = data.max_ce_oi || 1;
  const maxPeOi = data.max_pe_oi || 1;
  if (ocSpotPrice) ocSpotPrice.textContent = `Spot: ${spot.toFixed(2)}`;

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
      tradingMode = data.mode || mode;
      // Apply UI immediately so a slow/stale journal fetch can't leave us "stuck" on live
      _applyTradingModeUI();
      _updatePerformanceModeUI(tradingMode);
      if (tradingMode === 'paper') {
        const fundsEl = document.getElementById('tmtFunds');
        if (fundsEl) {
          fundsEl.textContent = '';
          fundsEl.classList.remove('loaded');
        }
      }
      _refreshModeAwareViews();
      showOutcomeToast(tradingMode === 'live' ? 'LIVE' : 'PAPER', data.message, 0);
      if (tradingMode === 'live') fetchLiveFunds();
    } else {
      showOutcomeToast('ERROR', data.detail || 'Failed', 0);
      document.getElementById('tmtCheckbox').checked = tradingMode === 'live';
      _applyTradingModeUI();
    }
  } catch (e) {
    console.error('toggleTradingMode:', e);
    document.getElementById('tmtCheckbox').checked = tradingMode === 'live';
    _applyTradingModeUI();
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
    loadTraderJournal();
    loadEquityCurve();
  }
  if (pageName === 'trade') {
    _syncMmmTradeStatusVisibility();
    if (!_mmmInitialized) switchTradeTab('mmm');
    else mmmRefresh();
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

  // Mirror into header bell (persisted)
  if (entry.order_id && entry.order_id !== 'N/A') {
    const status = String(entry.order_status || '').toUpperCase();
    let outcome = status;
    if (['TRADED', 'COMPLETE', 'FILLED'].includes(status)) {
      outcome = entry.transaction_type === 'SELL' ? 'PROFIT' : 'ENTRY';
    } else if (status === 'FAILED') {
      outcome = 'FAIL';
    }
    const detail = [
      entry.transaction_type,
      entry.option_type,
      entry.strike,
      entry.traded_qty ? `x${entry.traded_qty}` : '',
      `Order ${entry.order_id}`,
      entry.message || status,
    ].filter(Boolean).join(' · ');
    _pushHeaderNotification(outcome, detail, Number(entry.avg_traded_price || 0), {
      orderId: String(entry.order_id),
      time: entry.time,
      silent: false,
    });
  }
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
        const fillQty = data.traded_qty || totalLots;
        showOutcomeToast(
          'LIVE ✅',
          `TRADED BUY ${optionType} ${strike} · ${fillQty} qty @ ₹${Number(fillPrice).toFixed(2)} · Order ${orderId}`,
          fillPrice
        );
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) { existing.order_status = 'TRADED'; existing.avg_traded_price = fillPrice; }
        _renderOrderBook();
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
              traded_qty: fillQty,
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
        showOutcomeToast('REJECTED', `BUY ${optionType} ${strike} · ${reason}`, 0);
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) { existing.order_status = 'REJECTED'; existing.message = reason; }
        _renderOrderBook();
        return;
      } else if (st === 'CANCELLED') {
        showOutcomeToast('CANCELLED', `BUY ${optionType} ${strike} · Order ${orderId} cancelled on Dhan`, 0);
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) existing.order_status = 'CANCELLED';
        _renderOrderBook();
        return;
      }
      if (st === 'TRANSIT' || st === 'PENDING') {
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing && existing.order_status !== 'TRADED') {
          existing.order_status = st;
          _renderOrderBook();
        }
      }
    } catch (e) {
      console.warn('Poll error:', e);
    }
  }
  const existing = _liveOrderBook.find(o => o.order_id === orderId);
  if (existing && !['TRADED','REJECTED','CANCELLED'].includes(existing.order_status)) {
    existing.order_status = 'TIMEOUT';
    existing.message = 'Status unknown after 30s — verify on Dhan portal';
    _renderOrderBook();
  }
  showOutcomeToast('TIMEOUT', `Order ${orderId} still open on Dhan — check portal`, 0);
}

async function _pollExitOrderStatus(orderId, posId, pos) {
  for (let i = 0; i < 15; i++) {
    await new Promise(r => setTimeout(r, 2000));
    try {
      const res = await fetch(`/api/live/order-status/${orderId}`);
      if (!res.ok) continue;
      const data = await res.json();
      const st = data.order_status;
      console.log(`[EXIT POLL #${i + 1}] order=${orderId} status=${st} price=${data.avg_traded_price}`);
      if (st === 'TRADED') {
        const fillPrice = Number(data.avg_traded_price || 0);
        showOutcomeToast(
          'LIVE ✅',
          `SELL TRADED ${pos.option_type} ${pos.strike} @ ₹${fillPrice.toFixed(2)} · Order ${orderId}`,
          fillPrice
        );
        const existing = _liveOrderBook.find(o => o.order_id === orderId);
        if (existing) {
          existing.order_status = 'TRADED';
          existing.avg_traded_price = fillPrice;
        }
        _renderOrderBook();
        try { await fetch('/api/live/sync', { method: 'POST' }); } catch (_) {}
        fetchLiveFunds();
        await loadPositions();
        if (ocData) renderOptionChain(ocData);
        return;
      }
      if (st === 'REJECTED') {
        showOutcomeToast('REJECTED', `SELL ${pos.option_type} ${pos.strike} · ${data.message || 'rejected'}`, 0);
        return;
      }
      if (st === 'CANCELLED') {
        showOutcomeToast('CANCELLED', `SELL ${pos.option_type} ${pos.strike} · Order ${orderId} cancelled on Dhan`, 0);
        return;
      }
    } catch (e) {
      console.warn('Exit poll error:', e);
    }
  }
  showOutcomeToast('TIMEOUT', `SELL ${orderId} still open on Dhan — check portal`, 0);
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
      console.log(`[LIVE ORDER] ${exchSeg} | ${requestedOrderType} | ${optionType} ${strike} x${totalLots} qty (${qty} lot)`);
      showOutcomeToast(
        'PENDING',
        `Sending ${requestedOrderType} BUY ${activeSymbol} ${optionType} ${strike} · ${qty} lot (${totalLots} qty)${requestedOrderType === 'LIMIT' ? ` @ ₹${requestedPrice.toFixed(2)}` : ''}…`,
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
      const fillQty = data.traded_qty || totalLots;
      const fillPrice = Number(data.avg_traded_price || ltp || 0);

      if (data.order_status === 'TRADED') {
        alertSoundEntry();
        if (data.merged_into_existing) {
          showOutcomeToast(
            'LIVE ✅',
            `ADDED to open ${optionType} ${strike} · +${fillQty} @ ₹${fillPrice.toFixed(2)} · Order ${data.order_id}`,
            fillPrice
          );
        } else {
          showOutcomeToast(
            'LIVE ✅',
            `TRADED BUY ${optionType} ${strike} · ${fillQty} qty @ ₹${fillPrice.toFixed(2)} · Order ${data.order_id}`,
            fillPrice
          );
        }
        fetchLiveFunds();
        _addToOrderBook({ ...data, option_type: optionType, strike, transaction_type: 'BUY' });
        if (attachDefaultSl && data.position_id) {
          await _attachDefaultPositionSl(data.position_id, optionType, fillPrice, strike);
        }
      } else if (data.order_status === 'CANCELLED') {
        const reason = data.message || 'Order cancelled on Dhan';
        showOutcomeToast('CANCELLED', `BUY ${optionType} ${strike} · Order ${data.order_id} · ${reason}`, 0);
        _addToOrderBook({ ...data, option_type: optionType, strike, message: reason });
        return null;
      } else if (data.order_status === 'REJECTED') {
        const reason = data.message || 'Order rejected by exchange';
        showOutcomeToast('REJECTED', `BUY ${optionType} ${strike} · ${reason}`, 0);
        _addToOrderBook({ ...data, option_type: optionType, strike, message: reason });
        return null;
      } else if (data.order_status === 'PENDING' || data.order_status === 'TRANSIT') {
        showOutcomeToast(
          'PENDING',
          `Working on Dhan · Order ${data.order_id} · BUY ${optionType} ${strike} · polling…`,
          0
        );
        _addToOrderBook({ ...data, option_type: optionType, strike, transaction_type: 'BUY' });
        _pollOrderStatus(data.order_id, optionType, strike, qty, totalLots, securityId, activeSymbol, attachDefaultSl);
        return data;
      } else if (data.order_status === 'FAILED') {
        showOutcomeToast('FAIL', data.error || 'Order placement failed', 0);
        return null;
      } else {
        showOutcomeToast('FAIL', data.error || data.message || `Unknown status: ${data.order_status}`, 0);
        return null;
      }

      await loadPositions();
      if (ocData) renderOptionChain(ocData);
      return data;
    }

    // ── PAPER MODE — net position book (average same strike; never touches live)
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
        num_lots: qty,
        trade_mode: 'paper',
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
    if (data.averaged) {
      showOutcomeToast(
        'ADD',
        `${optionType} ${strike} +${qty} lot${qty > 1 ? 's' : ''} | Avg ₹${Number(data.entry_ltp).toFixed(2)} · Qty ${data.lot_size}`,
        ltp
      );
    } else {
      showOutcomeToast('ENTRY', `${optionType} ${strike} x${qty} lot${qty>1?'s':''} | ₹${(ltp * totalLots).toFixed(2)}`, ltp);
    }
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
        `Sending ${requestedOrderType} SELL ${pos.symbol || activeSymbol} ${pos.option_type} ${pos.strike}${requestedOrderType === 'LIMIT' ? ` @ ₹${requestedPrice.toFixed(2)}` : ''}…`,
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
            option_type: pos.option_type, strike: pos.strike,
            avg_traded_price: data.exit_price, traded_qty: data.exited_lots });
          if (data.partial) {
            showOutcomeToast('PARTIAL', `LIVE exited ${data.exited_lots} lot${data.exited_lots>1?'s':''} @ ₹${data.exit_price} | Booked: ${pnlSign}₹${pnl.toFixed(2)} | ${data.num_lots} left`, data.exit_price || 0);
          } else {
            showOutcomeToast(
              pnl >= 0 ? 'PROFIT' : 'LOSS',
              `LIVE SELL TRADED ${pos.option_type} ${pos.strike} @ ₹${data.exit_price} | P&L: ${pnlSign}₹${pnl.toFixed(2)} · Order ${data.order_id}`,
              data.exit_price || 0
            );
          }
          fetchLiveFunds();
          loadPositions();
          if (ocData) renderOptionChain(ocData);
          return;
        } else if (data.order_status === 'CANCELLED') {
          showOutcomeToast('CANCELLED', `SELL ${pos.option_type} ${pos.strike} · Order ${data.order_id} · ${data.message || 'cancelled on Dhan'}`, 0);
          _addToOrderBook({ order_id: data.order_id, order_status: 'CANCELLED', transaction_type: 'SELL', message: data.message || '' });
          return;
        } else if (data.order_status === 'PENDING' || data.order_status === 'TRANSIT') {
          showOutcomeToast('PENDING', `SELL working on Dhan · Order ${data.order_id} · polling…`, 0);
          _addToOrderBook({
            order_id: data.order_id,
            order_status: data.order_status,
            transaction_type: 'SELL',
            option_type: pos.option_type,
            strike: pos.strike,
          });
          await _pollExitOrderStatus(data.order_id, posId, pos);
          return;
        } else {
          showOutcomeToast('FAIL', data.error || data.message || `SELL ${data.order_status || 'failed'}`, 0);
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
    const fromDhan = String(p.pnl_source || p.source || '').toLowerCase() === 'dhan';
    const entryTime = p.entry_time ? _formatIstTime(p.entry_time, { hour12: true, withSeconds: false }) : '--';
    const lotQty = _positionPanelQty(p.id, 'mmmPos');
    const pnlClass = pnl >= 0 ? 'profit' : 'loss';
    const lotsLabel = `${lots} lot${lots > 1 ? 's' : ''}`;
    const riskId = Number.isFinite(Number(p.local_id)) ? Number(p.local_id)
      : (Number.isFinite(Number(p.id)) ? Number(p.id) : null);
    const risk = (riskId != null) ? (_positionRiskCache[riskId] || {}) : {};
    const slVal = Number(risk.sl || p.sl || 0);
    const tgtVal = Number(risk.target || p.target || 0);
    const titleSym = p.trading_symbol || `${p.symbol} ${p.strike}`;
    const metaBits = fromDhan
      ? `Dhan · ${p.product || 'INTRADAY'} · Qty ${qty}${riskId != null ? ` · #${riskId}` : ''}`
      : `Pos #${p.id} · ${lotsLabel} · Qty ${qty} · Opened ${entryTime}`;
    const riskRow = riskId != null
      ? `<div class="mmm-pos-risk-row">
        <input type="number" class="pos-risk-input" id="${_positionFieldId('mmmPos', 'sl', riskId)}" placeholder="SL" step="0.5" title="Stop Loss price" value="${slVal > 0 ? slVal : ''}" />
        <input type="number" class="pos-risk-input" id="${_positionFieldId('mmmPos', 'target', riskId)}" placeholder="Target" step="0.5" title="Target price" value="${tgtVal > 0 ? tgtVal : ''}" />
        <button class="pos-risk-btn" onclick="setPositionRisk(${riskId}, 'mmmPos')" title="Set SL/Target for auto-exit">🛡️</button>
      </div>`
      : `<div class="mmm-pos-meta" style="margin-top:6px">No local id yet — sync after fill to attach app SL</div>`;
    const canAct = riskId != null;
    const actions = canAct ? `
      <div class="mmm-pos-actions">
        <div class="pos-lot-ctrl mmm-pos-stepper">
          <button class="pos-lot-btn" onclick="posLotAdj(${riskId},-1,'mmmPos')">−</button>
          <span class="pos-lot-val" id="${_positionFieldId('mmmPos', 'lot', riskId)}">${lotQty}</span>
          <button class="pos-lot-btn" onclick="posLotAdj(${riskId},1,'mmmPos')">+</button>
        </div>
        <button class="pos-buy-btn" onclick="posBuy(${riskId}, 'mmmPos')">ADD</button>
        <button class="pos-exit-btn" onclick="posExit(${riskId}, 'mmmPos')">EXIT</button>
        <button class="pos-exitall-btn" onclick="posExitAll(${riskId})">EXIT ALL</button>
      </div>` : `<div class="mmm-pos-meta">Open on Dhan — waiting local sync</div>`;
    return `<article class="mmm-pos-card" data-posid="${riskId != null ? riskId : p.id}">
      <div class="mmm-pos-top">
        <div class="mmm-pos-title-wrap">
          <div class="mmm-pos-title-line">
            <span class="mmm-pos-type ${(p.option_type || '').toLowerCase()}">${p.option_type || ''}</span>
            <strong class="mmm-pos-symbol">${titleSym}</strong>
          </div>
          <div class="mmm-pos-meta">${metaBits}</div>
        </div>
        <div class="mmm-pos-mtm ${pnlClass}">
          <strong>${_formatPositionMoney(pnl, true)}</strong>
          <span>${fromDhan ? 'Dhan unrealized' : 'Live MTM'}</span>
        </div>
      </div>
      <div class="mmm-pos-metrics">
        <div class="mmm-pos-metric"><span>Buy Avg</span><strong>${entry.toFixed(2)}</strong></div>
        <div class="mmm-pos-metric"><span>LTP</span><strong>${curLtp.toFixed(2)}</strong></div>
        <div class="mmm-pos-metric"><span>Qty</span><strong>${qty}</strong></div>
        <div class="mmm-pos-metric"><span>Premium</span><strong>${_formatPositionMoney(premium)}</strong></div>
      </div>
      ${riskRow}
      ${actions}
    </article>`;
  }).join('');
}

function _renderPositionsPanels(positions) {
  const openPositions = (positions || []).filter(p => p.status === 'OPEN').sort((a, b) => {
    const ai = Number(a.id);
    const bi = Number(b.id);
    if (Number.isFinite(ai) && Number.isFinite(bi)) return ai - bi;
    return String(a.trading_symbol || a.id).localeCompare(String(b.trading_symbol || b.id));
  });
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
      const fromDhan = String(p.pnl_source || p.source || '').toLowerCase() === 'dhan'
        || String(data.source || '').toLowerCase() === 'dhan'
        || _currentTradeMode() === 'live';
      // Never overwrite Dhan unrealized with local mark−entry math
      if (!fromDhan) {
        const existing = activePositions[p.id];
        if (existing && existing.current_ltp && existing.current_ltp !== existing.entry_ltp) {
          p.current_ltp = existing.current_ltp;
          p.pnl = (p.current_ltp - p.entry_ltp) * (p.lot_size || 1);
        }
      }
      newMap[p.id] = p;
    });
    activePositions = newMap;
    await _hydratePositionRiskCache();
    _renderPositionsPanels(positions);
    _mmmSyncTradeSlLinesFromPositions();
    _mmmUpdateCloseButtons();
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

  // Update active positions P&L in-memory (paper only — live MTM comes from Dhan)
  let changed = false;
  for (const pos of Object.values(activePositions)) {
    if (pos.status !== 'OPEN' || pos.strike !== strike || pos.option_type !== optionType) continue;
    const fromDhan = String(pos.pnl_source || pos.source || '').toLowerCase() === 'dhan'
      || String(pos.trade_mode || '').toLowerCase() === 'live';
    if (fromDhan) continue;
    pos.current_ltp = ltp;
    pos.pnl = (ltp - pos.entry_ltp) * (pos.lot_size || 1);
    changed = true;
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
    if (typeof mmmRefreshIndexBracketStatus === 'function') mmmRefreshIndexBracketStatus();
  } else if (at === 'TARGET_HIT') {
    alertSoundTarget();
    showOutcomeToast(
      'TARGET HIT — EXITED',
      `${msg.option_type} ${msg.strike} @ ₹${Number(msg.ltp || 0).toFixed(2)} | P&L: ₹${msg.pnl?.toFixed(2)}`,
      msg.ltp || 0,
    );
    if (msg.position_id) delete _positionRiskCache[Number(msg.position_id)];
    _mmmSyncTradeSlLinesFromPositions();
    loadPositions();
    setTimeout(loadStats, 1000);
    if (typeof mmmRefreshIndexBracketStatus === 'function') mmmRefreshIndexBracketStatus();
  } else if (at === 'INDEX_ENTRY_TRIGGERED') {
    alertSoundEntry();
    showOutcomeToast(
      'ATM ENTERED',
      `${msg.option_type} ${msg.strike} @ ₹${Number(msg.ltp || 0).toFixed(2)} (Index trigger)`,
      msg.ltp || 0,
    );
    loadPositions();
    if (typeof mmmRefreshIndexBracketStatus === 'function') mmmRefreshIndexBracketStatus();
  } else if (at === 'INDEX_SL_HIT' || at === 'INDEX_TARGET_HIT') {
    if (at === 'INDEX_TARGET_HIT') alertSoundTarget();
    else alertSoundSL();
    showOutcomeToast(
      at === 'INDEX_TARGET_HIT' ? 'INDEX TARGET HIT' : 'INDEX SL HIT',
      `${msg.option_type} ${msg.strike} | P&L: ₹${msg.pnl?.toFixed(2)}`,
      msg.ltp || 0,
    );
    if (msg.position_id) delete _positionRiskCache[Number(msg.position_id)];
    _mmmSyncTradeSlLinesFromPositions();
    loadPositions();
    setTimeout(loadStats, 1000);
    if (typeof mmmRefreshIndexBracketStatus === 'function') mmmRefreshIndexBracketStatus();
  } else if (at === 'KILL_SWITCH') {
    if (msg.kill_switch_enabled === false) {
      _killSwitchActive = false;
      const banner = document.getElementById('killSwitchBanner');
      if (banner) banner.style.display = 'none';
    } else {
      alertSoundKillSwitch();
      _killSwitchActive = true;
      _showKillSwitchBanner(msg);
      loadPositions();
      setTimeout(() => {
        loadStats();
        if (typeof loadLiveTradeJournal === 'function') loadLiveTradeJournal();
      }, 1200);
    }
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
  const placing = _mmmSlPlace?.side === side && (_mmmSlPlace?.kind || 'sl') === 'sl';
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
  _mmmClearAllTradeTargetLines();
  _mmmClearAllTradeEntryMarks();
}

function _mmmClearTradeEntryMark(side) {
  const state = _mmmTradeEntryMarks?.[side];
  if (state?.el?.parentNode) {
    try { state.el.parentNode.removeChild(state.el); } catch (e) {}
  }
  _mmmTradeEntryMarks[side] = null;
}

function _mmmClearAllTradeEntryMarks() {
  _mmmClearTradeEntryMark('ce');
  _mmmClearTradeEntryMark('pe');
}

function _mmmClearTradeTargetLine(side, { keepBadge = false } = {}) {
  const state = _mmmTradeTargetLines?.[side];
  if (state?.line && state?.series) {
    try { state.series.removePriceLine(state.line); } catch (e) {}
  }
  _mmmTradeTargetLines[side] = null;
  if (!keepBadge) _mmmUpdateTargetBadge(side, 0);
}

function _mmmClearAllTradeTargetLines() {
  _mmmClearTradeTargetLine('ce');
  _mmmClearTradeTargetLine('pe');
}

/** SL/Target: visible line + price on axis. */
function _mmmRiskLineOpts(price, color, lineStyle = 0) {
  return {
    price: Number(price),
    color,
    lineWidth: 2,
    lineStyle,
    axisLabelVisible: true,
    title: '',
  };
}

/** Position entry price on the right of the chart — mark only, no horizontal line. */
function _mmmPositionEntryMark(side) {
  const host = _mmmChartElForSide(side);
  const series = _mmmSeriesForSide(side);
  const state = _mmmTradeEntryMarks?.[side];
  if (!host || !series || !state || !(state.price > 0)) {
    if (state?.el) state.el.style.display = 'none';
    return;
  }
  let y = null;
  try { y = series.priceToCoordinate(Number(state.price)); } catch (e) { y = null; }
  if (y == null || !Number.isFinite(y)) {
    state.el.style.display = 'none';
    return;
  }
  state.el.style.display = '';
  state.el.style.top = `${Math.round(y)}px`;
  state.el.textContent = Number(state.price).toFixed(2);
}

function _mmmDrawTradeEntryMark(side, price, posId, strike) {
  const host = _mmmChartElForSide(side);
  if (!host || !(price > 0) || !posId) return;
  let el = _mmmTradeEntryMarks?.[side]?.el;
  if (!el || !el.isConnected) {
    el = document.createElement('div');
    el.className = 'mmm-entry-price-mark';
    el.title = 'Entry price';
    host.style.position = host.style.position || 'relative';
    host.appendChild(el);
  }
  _mmmTradeEntryMarks[side] = {
    el,
    posId: Number(posId),
    strike: Number(strike) || 0,
    price: Number(price),
  };
  _mmmPositionEntryMark(side);
}

function _mmmSyncTradeEntryMarks() {
  ['ce', 'pe'].forEach(side => {
    const pos = _mmmFindSlPositionForSide(side);
    if (!pos) {
      _mmmClearTradeEntryMark(side);
      return;
    }
    const entry = Number(pos.entry_ltp || pos.entry || 0);
    if (!(entry > 0)) {
      _mmmClearTradeEntryMark(side);
      return;
    }
    _mmmDrawTradeEntryMark(side, entry, pos.id, pos.strike);
  });
}

function _mmmRepositionAllEntryMarks() {
  _mmmPositionEntryMark('ce');
  _mmmPositionEntryMark('pe');
}

function _mmmRenderRrBadge(el, entry, target, sl, unitLabel = 'pts') {
  if (!el) return;
  const e = Number(entry || 0);
  const t = Number(target || 0);
  const s = Number(sl || 0);
  const validLong = e > 0 && s > 0 && t > 0 && s < e && e < t;
  const validShort = e > 0 && s > 0 && t > 0 && t < e && e < s;
  if (!validLong && !validShort) {
    el.style.display = 'none';
    el.textContent = '';
    el.classList.remove('is-good', 'is-mid', 'is-low');
    return;
  }
  const risk = Math.abs(e - s);
  const reward = Math.abs(t - e);
  if (!(risk > 0) || !(reward > 0)) {
    el.style.display = 'none';
    return;
  }
  const ratio = reward / risk;
  const ratioTxt = ratio >= 10 ? ratio.toFixed(1) : ratio.toFixed(2);
  el.style.display = '';
  el.textContent = `R:R 1:${ratioTxt}`;
  el.title = `Risk ${risk.toFixed(2)} ${unitLabel} · Reward ${reward.toFixed(2)} ${unitLabel} (1:${ratioTxt})`;
  el.classList.remove('is-good', 'is-mid', 'is-low');
  if (ratio >= 1.5) el.classList.add('is-good');
  else if (ratio >= 1.0) el.classList.add('is-mid');
  else el.classList.add('is-low');
}

function _mmmUpdateOptionRrBadge(side) {
  const el = document.getElementById(side === 'ce' ? 'mmmCeRrBadge' : 'mmmPeRrBadge');
  if (!el) return;
  const pos = _mmmFindSlPositionForSide(side);
  if (!pos) {
    _mmmRenderRrBadge(el, 0, 0, 0, '₹');
    return;
  }
  const risk = _positionRiskCache[pos.id] || {};
  const sl = Number(_mmmTradeSlLines?.[side]?.price || _mmmEffectiveRiskSl(risk) || 0);
  const target = Number(_mmmTradeTargetLines?.[side]?.price || risk.target || 0);
  const entry = Number(pos.entry_ltp || pos.entry || _positionLivePremium(pos) || 0);
  _mmmRenderRrBadge(el, entry, target, sl, '₹');
}

function _mmmTargetBadgeForSide(side) {
  return document.getElementById(side === 'ce' ? 'mmmCeTgtBadge' : 'mmmPeTgtBadge');
}

function _mmmUpdateTargetBadge(side, price) {
  const el = _mmmTargetBadgeForSide(side);
  if (!el) return;
  const placing = _mmmSlPlace?.side === side && _mmmSlPlace?.kind === 'target';
  if (placing) {
    el.textContent = price > 0 ? `Target ${Number(price).toFixed(2)} · click chart` : 'Target · click chart';
    el.classList.add('is-active', 'is-placing');
    el.title = 'Click a price on the chart to place Target · Esc to cancel';
    return;
  }
  el.classList.remove('is-placing');
  if (price > 0) {
    el.textContent = `Target ${Number(price).toFixed(2)}`;
    el.classList.add('is-active');
  } else {
    el.textContent = 'Set Target';
    el.classList.remove('is-active');
  }
  el.title = 'Click here, then click a price on the chart to set Target';
}

function _mmmDrawTradeTargetLine(side, price, posId, strike, source = 'position') {
  const series = side === 'ce' ? _mmmCeSeries : _mmmPeSeries;
  if (!series || !(price > 0) || !posId) return;
  _mmmClearTradeTargetLine(side, { keepBadge: true });
  try {
    const line = series.createPriceLine(_mmmRiskLineOpts(price, '#22c55e', 0));
    _mmmTradeTargetLines[side] = {
      line,
      series,
      posId: Number(posId) || 0,
      strike: Number(strike) || 0,
      price: Number(price),
      source: String(source || 'position'),
    };
    _mmmUpdateTargetBadge(side, price);
  } catch (e) {
    _mmmTradeTargetLines[side] = null;
    _mmmUpdateTargetBadge(side, 0);
  }
}

function _mmmTicketPremiumPlan() {
  return _mmmLiveSignal?.cockpit?.premium_plan
    || _mmmLiveSignal?.premium_plan
    || null;
}

/** Target like SL: only draw when an open position has an explicit target set. */
function _mmmSyncTradeTargetLines() {
  ['ce', 'pe'].forEach(side => {
    const pos = _mmmFindSlPositionForSide(side);
    if (!pos) {
      _mmmClearTradeTargetLine(side);
      _mmmUpdateTargetBadge(side, 0);
      return;
    }
    const risk = _positionRiskCache[pos.id] || {};
    const posTarget = Number(risk.target || 0);
    if (!(posTarget > 0)) {
      _mmmClearTradeTargetLine(side);
      _mmmUpdateTargetBadge(side, 0);
      return;
    }

    _mmmDrawTradeTargetLine(side, posTarget, pos.id, pos.strike, 'position');
  });
  _mmmUpdateOptionRrBadge('ce');
  _mmmUpdateOptionRrBadge('pe');
}

function _mmmDrawTradeSlLine(side, price, posId, strike) {
  const series = side === 'ce' ? _mmmCeSeries : _mmmPeSeries;
  if (!series || !(price > 0) || !posId) return;
  _mmmClearTradeSlLine(side, { keepBadge: true });
  try {
    const line = series.createPriceLine(_mmmRiskLineOpts(price, '#ef4444', 2));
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
      _mmmClearTradeEntryMark(side);
      return;
    }
    const risk = _positionRiskCache[pos.id] || {};
    const sl = _mmmEffectiveRiskSl(risk);
    if (!(sl > 0)) {
      _mmmUpdateSlBadge(side, 0);
    } else {
      _mmmDrawTradeSlLine(side, sl, pos.id, pos.strike);
    }
  });
  _mmmSyncTradeEntryMarks();
  _mmmSyncTradeTargetLines();
  _mmmUpdateOptionRrBadge('ce');
  _mmmUpdateOptionRrBadge('pe');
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
  const { side, kind } = _mmmSlPlace;
  const placeKind = kind || 'sl';
  const price = placeKind === 'target'
    ? Number(_mmmTradeTargetLines?.[side]?.price || 0)
    : Number(_mmmTradeSlLines?.[side]?.price || 0);
  _mmmSlPlace = null;
  const el = _mmmChartElForSide(side);
  el?.classList.remove('mmm-sl-placing', 'mmm-tgt-placing');
  _mmmSetOptChartInteraction(side, true);
  if (placeKind === 'target') _mmmUpdateTargetBadge(side, price);
  else _mmmUpdateSlBadge(side, price);
  _mmmUpdateOptionRrBadge(side);
  if (!silent) showOutcomeToast(placeKind === 'target' ? 'TARGET' : 'SL', 'Placement cancelled', 0);
}

function _mmmStartSlPlace(side) {
  _mmmStartRiskPlace(side, 'sl');
}

function _mmmStartTargetPlace(side) {
  _mmmStartRiskPlace(side, 'target');
}

function _mmmStartRiskPlace(side, kind = 'sl') {
  const placeKind = kind === 'target' ? 'target' : 'sl';
  const pos = _mmmFindSlPositionForSide(side);
  if (!pos) {
    showOutcomeToast(placeKind === 'target' ? 'TARGET' : 'SL', 'Open a position on this strike first', 0);
    return;
  }
  if (_mmmSlPlace?.side === side && (_mmmSlPlace?.kind || 'sl') === placeKind) {
    _mmmCancelSlPlace();
    return;
  }
  if (_mmmSlPlace) _mmmCancelSlPlace(true);
  _mmmSlPlace = { side, posId: Number(pos.id), kind: placeKind };
  const el = _mmmChartElForSide(side);
  el?.classList.remove('mmm-sl-placing', 'mmm-tgt-placing');
  el?.classList.add(placeKind === 'target' ? 'mmm-tgt-placing' : 'mmm-sl-placing');
  _mmmSetOptChartInteraction(side, false);
  if (placeKind === 'target') {
    _mmmUpdateTargetBadge(side, Number(_mmmTradeTargetLines?.[side]?.price || 0));
    _mmmUpdateSlBadge(side, Number(_mmmTradeSlLines?.[side]?.price || 0));
    showOutcomeToast('SET TARGET', 'Click the premium chart at your Target price', 0);
  } else {
    _mmmUpdateSlBadge(side, Number(_mmmTradeSlLines?.[side]?.price || 0));
    _mmmUpdateTargetBadge(side, Number(_mmmTradeTargetLines?.[side]?.price || 0));
    showOutcomeToast('SET SL', 'Click the premium chart at your SL price', 0);
  }
}

async function _mmmPlaceSlAtPrice(side, rawPrice) {
  return _mmmPlaceRiskAtPrice(side, rawPrice, 'sl');
}

async function _mmmPlaceTargetAtPrice(side, rawPrice) {
  return _mmmPlaceRiskAtPrice(side, rawPrice, 'target');
}

async function _mmmPlaceRiskAtPrice(side, rawPrice, kind = 'sl') {
  const place = _mmmSlPlace;
  const placeKind = kind === 'target' ? 'target' : 'sl';
  if (!place || place.side !== side || (place.kind || 'sl') !== placeKind) return;
  const posId = place.posId;
  const pos = activePositions[posId] || _mmmFindSlPositionForSide(side);
  let price = Number(rawPrice);
  if (!(price > 0) || !posId) return;
  const premium = _positionLivePremium(pos);
  if (placeKind === 'sl') {
    // SL must stay under live premium
    if (premium > 0 && price >= premium) {
      showOutcomeToast('SL', `SL must be below live premium ₹${premium.toFixed(2)}`, 0);
      return;
    }
  } else if (premium > 0 && price <= premium) {
    showOutcomeToast('TARGET', `Target must be above live premium ₹${premium.toFixed(2)}`, 0);
    return;
  }
  price = Math.round(Math.max(0.05, price) * 100) / 100;

  if (placeKind === 'target') {
    _mmmDrawTradeTargetLine(side, price, posId, pos?.strike, 'position');
    const tgtInput = document.getElementById(_positionFieldId('mmmPos', 'target', posId))
      || document.getElementById(_positionFieldId('pos', 'target', posId));
    if (tgtInput) tgtInput.value = price.toFixed(2);
  } else {
    _mmmDrawTradeSlLine(side, price, posId, pos?.strike);
    const slInput = document.getElementById(_positionFieldId('mmmPos', 'sl', posId))
      || document.getElementById(_positionFieldId('pos', 'sl', posId));
    if (slInput) slInput.value = price.toFixed(2);
  }

  _mmmSlPlace = null;
  const el = _mmmChartElForSide(side);
  el?.classList.remove('mmm-sl-placing', 'mmm-tgt-placing');
  _mmmSetOptChartInteraction(side, true);
  if (placeKind === 'target') _mmmUpdateTargetBadge(side, price);
  else _mmmUpdateSlBadge(side, price);
  _mmmUpdateOptionRrBadge(side);

  if (_mmmSlPersistTimer) clearTimeout(_mmmSlPersistTimer);
  _mmmSlPersistTimer = setTimeout(async () => {
    try {
      if (placeKind === 'target') {
        await _persistPositionSl(posId, null, price, false);
      } else {
        await _persistPositionSl(posId, price, null, false);
      }
    } catch (e) {
      console.error(`${placeKind} place persist fail:`, e);
      showOutcomeToast('ERROR', e?.message || `Failed to update ${placeKind}`, 0);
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
    const kind = _mmmSlPlace.kind || 'sl';
    if (kind === 'target') _mmmPlaceTargetAtPrice(side, price);
    else _mmmPlaceSlAtPrice(side, price);
  });
}

function _mmmBindTradeSlHandlers() {
  if (!_mmmSlHandlersBound) {
    _mmmSlHandlersBound = true;
    ['ce', 'pe'].forEach(side => {
      const badge = _mmmBadgeForSide(side);
      if (badge && !badge._mmmSlClickBound) {
        badge._mmmSlClickBound = true;
        badge.style.cursor = 'pointer';
        badge.addEventListener('click', (e) => {
          e.preventDefault();
          e.stopPropagation();
          _mmmStartSlPlace(side);
        });
      }
      const tgtBadge = _mmmTargetBadgeForSide(side);
      if (tgtBadge && !tgtBadge._mmmTgtClickBound) {
        tgtBadge._mmmTgtClickBound = true;
        tgtBadge.style.cursor = 'pointer';
        tgtBadge.addEventListener('click', (e) => {
          e.preventDefault();
          e.stopPropagation();
          _mmmStartTargetPlace(side);
        });
      }
    });
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && _mmmSlPlace) _mmmCancelSlPlace();
      if (e.key === 'Escape' && _mmmIdxBracketDraft.placing) _mmmIdxCancelPlace();
    });
  }
  _mmmBindSlChartClick('ce');
  _mmmBindSlChartClick('pe');
  _mmmBindIdxBracketChartClick('primary');
  _mmmBindIdxBracketChartClick('secondary');
}

// ══════════════════════════════════════════════════════════════════
// INDEX BRACKET SETUP (5m / 15m Index Charts -> Auto ATM Option)
// ══════════════════════════════════════════════════════════════════
let _mmmIdxBracketDraft = { direction: 'AUTO', entry: 0, target: 0, sl: 0, placing: null };
let _mmmIdxBracketServer = null;
let _mmmIdxBracketLines = { entry5: null, entry15: null, target5: null, target15: null, sl5: null, sl15: null };
let _mmmIdxBracketPollTimer = null;

function _mmmIdxRoundTick(price) {
  return Math.round(Math.max(0.05, Number(price || 0)) * 20) / 20;
}

function _mmmIdxSetChartInteraction(enabled) {
  [_mmmChart, _mmmChart15].forEach((chart) => {
    if (!chart) return;
    try { chart.applyOptions({ handleScroll: enabled, handleScale: enabled }); } catch (e) {}
  });
  ['mmmIndexChart', 'mmmIndexChart15'].forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    if (enabled) el.classList.remove('mmm-idx-placing');
    else el.classList.add('mmm-idx-placing');
  });
}

function _mmmIdxEffectiveSide(entry, target, sl, dirPref) {
  if (dirPref === 'CE' || dirPref === 'PE') return dirPref;
  if (entry > 0 && target > 0 && sl > 0) {
    if (sl < entry && entry < target) return 'CE';
    if (target < entry && entry < sl) return 'PE';
  }
  if (entry > 0 && target > 0) return target > entry ? 'CE' : (target < entry ? 'PE' : '');
  if (entry > 0 && sl > 0) return sl < entry ? 'CE' : (sl > entry ? 'PE' : '');
  return '';
}

function _mmmIdxValidateGeometry(entry, target, sl, dirPref) {
  if (!(entry > 0) || !(target > 0) || !(sl > 0)) {
    return { valid: false, side: _mmmIdxEffectiveSide(entry, target, sl, dirPref), reason: 'Fix Entry · Target · SL' };
  }
  const side = _mmmIdxEffectiveSide(entry, target, sl, dirPref);
  if (side === 'CE') {
    if (sl < entry && entry < target) return { valid: true, side: 'CE', reason: '' };
    return { valid: false, side: 'CE', reason: 'CE needs SL < Entry < Target' };
  }
  if (side === 'PE') {
    if (target < entry && entry < sl) return { valid: true, side: 'PE', reason: '' };
    return { valid: false, side: 'PE', reason: 'PE needs Target < Entry < SL' };
  }
  return { valid: false, side: '', reason: 'Invalid Entry / Target / SL order' };
}

function _mmmIdxClearRenderedLines() {
  const specs = [
    ['entry5', _mmmCandleSeries],
    ['entry15', _mmmCandleSeries15],
    ['target5', _mmmCandleSeries],
    ['target15', _mmmCandleSeries15],
    ['sl5', _mmmCandleSeries],
    ['sl15', _mmmCandleSeries15],
  ];
  specs.forEach(([key, series]) => {
    const item = _mmmIdxBracketLines[key];
    if (item && (item.series || series)) {
      try { (item.series || series).removePriceLine(item.line); } catch (e) {}
    }
    _mmmIdxBracketLines[key] = null;
  });
}

function _mmmIdxDrawSingleLine(key, series, price, color, lineStyle, title) {
  if (!series || !(price > 0)) return;
  try {
    const line = series.createPriceLine({
      price: Number(price),
      color,
      lineWidth: 2,
      lineStyle,
      axisLabelVisible: true,
      title,
    });
    _mmmIdxBracketLines[key] = { line, series, price: Number(price) };
  } catch (e) {
    _mmmIdxBracketLines[key] = null;
  }
}

function _mmmIdxSyncChartLines() {
  _mmmIdxClearRenderedLines();
  const srv = _mmmIdxBracketServer;
  const activeSrv = srv && ['ARMED', 'TRIGGERING', 'OPEN'].includes(String(srv.status || '').toUpperCase());
  const entry = activeSrv ? Number(srv.entry_price || 0) : Number(_mmmIdxBracketDraft.entry || 0);
  const target = activeSrv ? Number(srv.target_price || 0) : Number(_mmmIdxBracketDraft.target || 0);
  const sl = activeSrv ? Number(srv.sl_price || 0) : Number(_mmmIdxBracketDraft.sl || 0);
  const dir = activeSrv
    ? String(srv.direction || '')
    : _mmmIdxEffectiveSide(entry, target, sl, _mmmIdxBracketDraft.direction);

  if (entry > 0) {
    const lbl = dir ? `ENTRY ${dir}` : 'ENTRY';
    _mmmIdxDrawSingleLine('entry5', _mmmCandleSeries, entry, '#38bdf8', 0, lbl);
    _mmmIdxDrawSingleLine('entry15', _mmmCandleSeries15, entry, '#38bdf8', 0, lbl);
  }
  if (target > 0) {
    _mmmIdxDrawSingleLine('target5', _mmmCandleSeries, target, '#22c55e', 0, 'TARGET');
    _mmmIdxDrawSingleLine('target15', _mmmCandleSeries15, target, '#22c55e', 0, 'TARGET');
  }
  if (sl > 0) {
    _mmmIdxDrawSingleLine('sl5', _mmmCandleSeries, sl, '#ef4444', 2, 'SL');
    _mmmIdxDrawSingleLine('sl15', _mmmCandleSeries15, sl, '#ef4444', 2, 'SL');
  }
}

function _mmmIdxRenderUi() {
  const srv = _mmmIdxBracketServer;
  const srvStatus = String(srv?.status || '').toUpperCase();
  const isSrvActive = ['ARMED', 'TRIGGERING', 'OPEN'].includes(srvStatus);

  const entry = isSrvActive ? Number(srv.entry_price || 0) : Number(_mmmIdxBracketDraft.entry || 0);
  const target = isSrvActive ? Number(srv.target_price || 0) : Number(_mmmIdxBracketDraft.target || 0);
  const sl = isSrvActive ? Number(srv.sl_price || 0) : Number(_mmmIdxBracketDraft.sl || 0);
  const placing = _mmmIdxBracketDraft.placing;

  const entryEl = document.getElementById('mmmIdxEntryBadge');
  const tgtEl = document.getElementById('mmmIdxTgtBadge');
  const slEl = document.getElementById('mmmIdxSlBadge');
  const rrEl = document.getElementById('mmmIdxRrBadge');
  const chipEl = document.getElementById('mmmIdxStatusChip');
  _mmmRenderRrBadge(rrEl, entry, target, sl, 'pts');
  const confirmBtn = document.getElementById('mmmIdxConfirmBtn');
  const exitBtn = document.getElementById('mmmIdxExitBtn');
  const clearBtn = document.getElementById('mmmIdxClearBtn');

  if (entryEl) {
    entryEl.classList.toggle('is-placing', placing === 'entry');
    entryEl.classList.toggle('is-active', entry > 0 || placing === 'entry');
    entryEl.textContent = placing === 'entry'
      ? 'Entry · click chart'
      : (entry > 0 ? `Entry ${entry.toFixed(1)}` : 'Set Entry');
  }
  if (tgtEl) {
    tgtEl.classList.toggle('is-placing', placing === 'target');
    tgtEl.classList.toggle('is-active', target > 0 || placing === 'target');
    tgtEl.textContent = placing === 'target'
      ? 'Target · click chart'
      : (target > 0 ? `Tgt ${target.toFixed(1)}` : 'Set Target');
  }
  if (slEl) {
    slEl.classList.toggle('is-placing', placing === 'sl');
    slEl.classList.toggle('is-active', sl > 0 || placing === 'sl');
    slEl.textContent = placing === 'sl'
      ? 'SL · click chart'
      : (sl > 0 ? `SL ${sl.toFixed(1)}` : 'Set SL');
  }

  const activeDir = isSrvActive ? String(srv.direction || 'AUTO') : _mmmIdxBracketDraft.direction;
  document.querySelectorAll('#mmmIdxBracketBar .mmm-idx-dir-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.dir === activeDir);
    btn.disabled = isSrvActive;
  });

  const qtyInputEl = document.getElementById('mmmIdxBracketQtyInput');
  if (qtyInputEl) {
    if (isSrvActive && Number(srv.num_lots) > 0) qtyInputEl.value = String(srv.num_lots);
    qtyInputEl.disabled = isSrvActive;
  }

  if (isSrvActive) {
    if (confirmBtn) confirmBtn.style.display = 'none';
    if (exitBtn) exitBtn.style.display = srvStatus === 'OPEN' ? '' : 'none';
    if (clearBtn) {
      clearBtn.style.display = srvStatus === 'OPEN' ? 'none' : '';
      clearBtn.textContent = srvStatus === 'OPEN' ? 'Clear' : 'Cancel';
    }
    if (chipEl) {
      const step = String(_mmmSym || activeSymbol || 'NIFTY').toUpperCase() === 'NIFTY' ? 50 : 100;
      const estStrike = entry > 0 ? Math.round(entry / step) * step : 0;
      chipEl.classList.remove('is-armed', 'is-open', 'is-error');
      if (srvStatus === 'OPEN') {
        chipEl.classList.add('is-open');
        const strikeTxt = srv.option_strike ? ` ${Math.round(Number(srv.option_strike))}` : '';
        chipEl.textContent = `OPEN ${srv.direction}${strikeTxt} ATM`;
      } else if (srvStatus === 'TRIGGERING') {
        chipEl.classList.add('is-armed');
        chipEl.textContent = `Executing ${srv.direction}${estStrike ? ` ${estStrike}` : ''} ATM…`;
      } else {
        chipEl.classList.add('is-armed');
        const cond = srv.trigger_condition === 'ABOVE' ? '≥' : (srv.trigger_condition === 'BELOW' ? '≤' : '@');
        chipEl.textContent = `ARMED ${srv.direction}${estStrike ? ` ~${estStrike}` : ' ATM'} · Spot ${cond} ${entry.toFixed(1)}`;
      }
    }
  } else {
    const geom = _mmmIdxValidateGeometry(entry, target, sl, _mmmIdxBracketDraft.direction);
    const step = String(_mmmSym || activeSymbol || 'NIFTY').toUpperCase() === 'NIFTY' ? 50 : 100;
    const estStrike = entry > 0 ? Math.round(entry / step) * step : 0;
    if (confirmBtn) {
      confirmBtn.style.display = '';
      confirmBtn.disabled = !geom.valid;
      confirmBtn.textContent = geom.valid ? `Confirm ${geom.side}` : 'Confirm';
    }
    if (exitBtn) exitBtn.style.display = 'none';
    if (clearBtn) {
      clearBtn.style.display = '';
      clearBtn.textContent = 'Clear';
    }
    if (chipEl) {
      chipEl.classList.remove('is-armed', 'is-open', 'is-error');
      if (geom.valid) {
        chipEl.textContent = `${geom.side} ~${estStrike || 'ATM'} ready`;
      } else {
        if (entry > 0 && target > 0 && sl > 0) chipEl.classList.add('is-error');
        chipEl.textContent = estStrike ? `ATM @ ${estStrike} · ${geom.reason}` : geom.reason;
      }
    }
  }
  _mmmIdxSyncChartLines();
}

function mmmIdxSetDirection(dir) {
  const srvStatus = String(_mmmIdxBracketServer?.status || '').toUpperCase();
  if (['ARMED', 'TRIGGERING', 'OPEN'].includes(srvStatus)) return;
  const val = ['AUTO', 'CE', 'PE'].includes(String(dir || '').toUpperCase())
    ? String(dir).toUpperCase()
    : 'AUTO';
  _mmmIdxBracketDraft.direction = val;
  _mmmIdxRenderUi();
}

function mmmIdxAdjustLots(delta) {
  const srvStatus = String(_mmmIdxBracketServer?.status || '').toUpperCase();
  if (['ARMED', 'TRIGGERING', 'OPEN'].includes(srvStatus)) return;
  const inp = document.getElementById('mmmIdxBracketQtyInput');
  if (!inp) return;
  const next = Math.max(1, Math.min(100, (parseInt(inp.value, 10) || 1) + Number(delta || 0)));
  inp.value = String(next);
}

function _mmmIdxCancelPlace(silent = true) {
  if (!_mmmIdxBracketDraft.placing) return;
  _mmmIdxBracketDraft.placing = null;
  _mmmIdxSetChartInteraction(true);
  _mmmIdxRenderUi();
  if (!silent) showOutcomeToast('INDEX SETUP', 'Placement cancelled', 0);
}

function mmmIdxStartPlace(kind) {
  const srv = _mmmIdxBracketServer;
  const srvStatus = String(srv?.status || '').toUpperCase();
  if (srvStatus === 'TRIGGERING') return;
  if (srvStatus === 'OPEN' && kind === 'entry') {
    showOutcomeToast('OPEN POSITION', 'Position already entered — adjust Target or SL', 0);
    return;
  }
  if (_mmmIdxBracketDraft.placing === kind) {
    _mmmIdxCancelPlace(false);
    return;
  }
  if (_mmmSlPlace) _mmmCancelSlPlace(true);
  _mmmIdxBracketDraft.placing = kind;
  _mmmIdxSetChartInteraction(false);
  _mmmIdxRenderUi();
}

async function _mmmIdxApplyChartPrice(rawPrice) {
  const kind = _mmmIdxBracketDraft.placing;
  if (!kind) return;
  const price = _mmmIdxRoundTick(rawPrice);
  if (!(price > 0)) return;

  _mmmIdxBracketDraft.placing = null;
  _mmmIdxSetChartInteraction(true);

  const srv = _mmmIdxBracketServer;
  const srvStatus = String(srv?.status || '').toUpperCase();
  if (['ARMED', 'OPEN'].includes(srvStatus) && (kind === 'target' || kind === 'sl')) {
    try {
      const body = { symbol: _mmmSym || activeSymbol || 'NIFTY' };
      if (kind === 'target') body.target_price = price;
      else body.sl_price = price;
      const res = await fetch('/api/index-bracket/update-levels', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      _mmmIdxBracketServer = data.bracket || _mmmIdxBracketServer;
      _mmmIdxRenderUi();
      showOutcomeToast('INDEX SETUP', `${kind.toUpperCase()} updated to ${price.toFixed(1)}`, 0);
    } catch (e) {
      _mmmIdxRenderUi();
      showOutcomeToast('ERROR', e?.message || 'Failed to update index level', 0);
    }
    return;
  }

  _mmmIdxBracketDraft[kind] = price;
  _mmmIdxRenderUi();
}

function _mmmBindIdxBracketChartClick(paneKey) {
  const chart = paneKey === 'secondary' ? _mmmChart15 : _mmmChart;
  const series = paneKey === 'secondary' ? _mmmCandleSeries15 : _mmmCandleSeries;
  if (!chart || !series || chart._mmmIdxBracketClickBound) return;
  chart._mmmIdxBracketClickBound = true;
  chart.subscribeClick((param) => {
    if (!_mmmIdxBracketDraft.placing) return;
    if (!param?.point) return;
    let price = null;
    try { price = series.coordinateToPrice(param.point.y); } catch (e) { price = null; }
    if (price == null || !(price > 0)) return;
    _mmmIdxApplyChartPrice(price);
  });
}

async function mmmIdxConfirmSetup() {
  const geom = _mmmIdxValidateGeometry(
    _mmmIdxBracketDraft.entry,
    _mmmIdxBracketDraft.target,
    _mmmIdxBracketDraft.sl,
    _mmmIdxBracketDraft.direction
  );
  if (!geom.valid) {
    showOutcomeToast('INDEX SETUP', geom.reason, 0);
    return;
  }
  const sym = _mmmSym || activeSymbol || 'NIFTY';
  const lots = Math.max(1, Math.min(100, parseInt(document.getElementById('mmmIdxBracketQtyInput')?.value || '1', 10) || 1));
  const confirmBtn = document.getElementById('mmmIdxConfirmBtn');
  if (confirmBtn) confirmBtn.disabled = true;

  try {
    const res = await fetch('/api/index-bracket/arm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        symbol: sym,
        direction: geom.side,
        entry_price: Number(_mmmIdxBracketDraft.entry),
        target_price: Number(_mmmIdxBracketDraft.target),
        sl_price: Number(_mmmIdxBracketDraft.sl),
        num_lots: lots,
        trade_mode: tradingMode || 'paper',
        spot_hint: Number(_mmmIdxBracketDraft.spotHint || _mmmSpotPrice || 0),
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    _mmmIdxBracketServer = data.bracket || null;
    _mmmIdxBracketDraft.placing = null;
    _mmmIdxRenderUi();
    _mmmEnsureIdxBracketPolling();
    const bStatus = String(_mmmIdxBracketServer?.status || '').toUpperCase();
    if (bStatus === 'OPEN') {
      const strikeTxt = _mmmIdxBracketServer?.option_strike ? ` ${Math.round(_mmmIdxBracketServer.option_strike)}` : '';
      showOutcomeToast('ATM EXECUTED', `${geom.side}${strikeTxt} entered from Index Setup`, 0);
      loadPositions();
    } else {
      showOutcomeToast('ARMED', `${geom.side} ATM armed @ Index ${_mmmIdxBracketDraft.entry.toFixed(1)}`, 0);
    }
  } catch (e) {
    showOutcomeToast('ERROR', e?.message || 'Failed to arm Index Setup', 0);
    _mmmIdxRenderUi();
  }
}

async function mmmIdxClearOrCancel() {
  const srvStatus = String(_mmmIdxBracketServer?.status || '').toUpperCase();
  if (['ARMED', 'TRIGGERING'].includes(srvStatus)) {
    try {
      const sym = _mmmSym || activeSymbol || 'NIFTY';
      const res = await fetch('/api/index-bracket/cancel', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol: sym }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      _mmmIdxBracketServer = null;
      _mmmIdxBracketDraft = { direction: 'AUTO', entry: 0, target: 0, sl: 0, placing: null };
      _mmmIdxSetChartInteraction(true);
      _mmmIdxRenderUi();
      showOutcomeToast('CANCELLED', `${sym} Index Setup cancelled`, 0);
    } catch (e) {
      showOutcomeToast('ERROR', e?.message || 'Cancel failed', 0);
    }
    return;
  }
  _mmmIdxBracketDraft = { direction: 'AUTO', entry: 0, target: 0, sl: 0, placing: null };
  _mmmIdxSetChartInteraction(true);
  _mmmIdxRenderUi();
}

async function mmmIdxExitOpen() {
  const srv = _mmmIdxBracketServer;
  if (!srv || String(srv.status || '').toUpperCase() !== 'OPEN' || !srv.position_id) return;
  try {
    await exitPosition(
      Number(srv.position_id),
      Number(srv.num_lots || 1),
      tradingMode === 'live' ? { orderType: 'MARKET', source: 'index_bracket' } : null
    );
    await mmmRefreshIndexBracketStatus();
  } catch (e) {
    showOutcomeToast('ERROR', e?.message || 'Failed to exit ATM position', 0);
  }
}

function _mmmEnsureIdxBracketPolling() {
  const st = String(_mmmIdxBracketServer?.status || '').toUpperCase();
  if (['ARMED', 'TRIGGERING', 'OPEN'].includes(st)) {
    if (!_mmmIdxBracketPollTimer) {
      _mmmIdxBracketPollTimer = setInterval(() => {
        if (_activePage !== 'trade' || _activeTradeTab !== 'mmm') return;
        mmmRefreshIndexBracketStatus();
      }, 2000);
    }
  } else if (_mmmIdxBracketPollTimer) {
    clearInterval(_mmmIdxBracketPollTimer);
    _mmmIdxBracketPollTimer = null;
  }
}

async function mmmRefreshIndexBracketStatus() {
  try {
    const sym = _mmmSym || activeSymbol || 'NIFTY';
    const res = await fetch(`/api/index-bracket/status?symbol=${encodeURIComponent(sym)}`);
    if (!res.ok) return;
    const data = await res.json();
    const prevStatus = String(_mmmIdxBracketServer?.status || '').toUpperCase();
    _mmmIdxBracketServer = data.bracket || null;
    const nextStatus = String(_mmmIdxBracketServer?.status || '').toUpperCase();
    if (prevStatus === 'ARMED' && nextStatus === 'OPEN') {
      loadPositions();
    }
    _mmmIdxRenderUi();
    _mmmEnsureIdxBracketPolling();
  } catch (e) {}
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
        height: 220,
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
    _killSwitchActive = data.kill_switch_enabled !== false && !!data.kill_switch_active;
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
  }
  await loadTraderJournal();
  if (_currentTradeMode() === 'paper') {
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
        height: 264,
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
// TRADE ENGINE — MMM only
// -------------------------------------------------------

const _activeTradeTab = 'mmm';

function switchTradeTab(_tab) {
  _syncMmmTradeStatusVisibility();
  if (!_mmmInitialized) {
    _mmmInitialized = true;
    mmmInit();
  } else {
    mmmRefresh();
  }
}

function _syncMmmTradeStatusVisibility() {
  const statusBar = document.getElementById('mmmTradeStatusBar');
  if (statusBar) statusBar.style.display = 'flex';
}

// -------------------------------------------------------
// MMM ENGINE
// -------------------------------------------------------

let _mmmInitialized   = false;
let _mmmUiBound       = false;
let _mmmInitRetryHandle = 0;
let _mmmSym           = 'NIFTY';
let _mmmInterval      = 5;          // primary index pane (locked to 5m in dual layout)
const _MMM_INDEX_TF_PRIMARY = 5;
const _MMM_INDEX_TF_SECONDARY = 15;
let _mmmSpotSource    = 'idx5min';
let _mmmSpotSourcesBySym = {};
let _mmmManualSeedsBySym = {};
let _mmmManualSeed    = '';
let _mmmSpotPrice     = 0;
let _mmmLevels        = [];
let _mmmIndexHistory  = [];
let _mmmIndexHistory15 = [];       // secondary 15m index pane
let _mmmLastCandle15  = null;
let _mmmGannLines     = [];        // drawn lines on index chart
let _mmmCeLines       = [];        // drawn lines on CE chart
let _mmmPeLines       = [];        // drawn lines on PE chart
let _mmmSigLines      = [];        // signal price lines on index chart
let _mmmBeLines       = [];        // breakeven price lines on index chart
let _mmmLineLabelsVisible = true; // always on — Labels toggle removed from UI
let _positionRiskCache = {};       // posId → { sl, target, trailing_sl }
let _mmmTradeSlLines = { ce: null, pe: null }; // open-trade SL lines on option charts
let _mmmTradeTargetLines = { ce: null, pe: null }; // position Target lines on option charts
let _mmmTradeEntryMarks = { ce: null, pe: null }; // entry price axis mark only (no visible line)
let _mmmPremiumSeeds = { CE: 0, PE: 0 };       // session first-5m premium seeds
let _mmmSlPlace = null;            // { side, posId } — click badge, then click chart
let _mmmSlHandlersBound = false;
let _mmmSlPersistTimer = 0;
let _mmmObLines = [];              // order-block zone lines on index chart
let _mmmObBlocks = [];             // last fetched OB payloads
let _mmmObDecision = null;         // consolidated trade decision from OB+OI
let _mmmLiveSignal = null;         // WHERE+WHEN live signal packet
let _mmmLiveSignalFeed = 'LIVE';   // LIVE | STALE
let _mmmLiveSignalSym = '';
let _mmmLastAutoNotifyKey = '';
let _mmmObFetchInFlight = false;
let _mmmObFetchController = null;  // cancel slow decision request before next poll
let _mmmObRequestId = 0;           // last-response-wins guard within same symbol
let _mmmObVisible = false; // OB toggle removed — order blocks stay off
let _mmmObStripSignalKey = '';
let _mmmChartOverlays = null;
let _mmmIntelLines = [];
let _mmmPremGannLines = [];
let _mmmFlowIndexLines = [];
let _mmmFlowCeLines = [];
let _mmmFlowPeLines = [];
let _mmmOrderFlow = null;

function _mmmNotifyAutoEntry(autoEntry, symbol) {
  if (!autoEntry || typeof autoEntry !== 'object') return;
  const attempted = !!autoEntry.attempted;
  const reason = String(autoEntry.reason || '').toLowerCase();
  const intent = autoEntry.intent || {};
  const strike = intent.strike != null ? intent.strike : '';
  const side = String(intent.side || '').toUpperCase();
  const result = autoEntry.result || {};
  const orderId = result.order_id || result.orderId || '';
  const msg = String(
    result.message || result.error || autoEntry.error || autoEntry.reason || ''
  ).trim();
  const sym = String(symbol || _mmmLiveSignalSym || _mmmSym || '').toUpperCase();

  // Idle / spam reasons — do not litter the bell
  if (!attempted && ['disabled', 'no_buy', 'already_fired', 'day_locked', 'ok'].includes(reason)) {
    return;
  }

  const dedupe = `${sym}|${attempted}|${autoEntry.ok}|${reason}|${strike}|${side}|${orderId}|${msg.slice(0, 80)}`;
  if (dedupe === _mmmLastAutoNotifyKey) return;
  _mmmLastAutoNotifyKey = dedupe;

  const label = [sym, strike, side].filter(Boolean).join(' ');
  if (attempted && autoEntry.ok) {
    const fill = Number(result.fill_price || result.avg_traded_price || intent.premium || 0);
    showOutcomeToast(
      'ENTRY',
      `AUTO BUY ${label}${orderId ? ` · Order ${orderId}` : ''}${msg ? ` · ${msg}` : ''}`,
      fill || 0
    );
    if (orderId) {
      _pushHeaderNotification('ENTRY', `AUTO BUY ${label} · Order ${orderId}${msg ? ` · ${msg}` : ''}`, fill || 0, { orderId: String(orderId) });
    }
    return;
  }

  if (attempted) {
    const status = String(result.order_status || reason.replace(/^order_/, '') || 'FAILED').toUpperCase();
    const outcome = ['REJECTED', 'CANCELLED', 'FAILED', 'TIMEOUT'].includes(status)
      ? status
      : (status.startsWith('ORDER_') ? status.replace('ORDER_', '') : 'FAIL');
    const detail = `AUTO BUY ${label}${orderId ? ` · Order ${orderId}` : ''} · ${msg || reason || 'not filled'}`;
    showOutcomeToast(outcome === 'FAILED' ? 'FAIL' : outcome, detail, 0);
    if (orderId) {
      _pushHeaderNotification(outcome === 'FAILED' ? 'FAIL' : outcome, detail, 0, { orderId: String(orderId) });
    }
    return;
  }

  // Not attempted but blocked while cockpit wanted a buy — tell why once
  const blockMap = {
    not_live: 'Switch to LIVE mode for auto orders',
    insufficient_funds: (autoEntry.warning
      || (autoEntry.funds && autoEntry.funds.warning)
      || `Not enough funds — need ₹${Math.round(Number(autoEntry.funds?.shortfall || 0)).toLocaleString('en-IN')} more`),
    kill_switch: 'Kill switch blocked auto BUY',
    no_dhan_client: 'Dhan client unavailable',
    low_live_conf: `Conf too low for auto (${autoEntry.live_confidence_pct ?? '—'}% < ${autoEntry.min_live_conf ?? 60}%)`,
    low_setup: `Setup too low for auto (${autoEntry.setup_score ?? '—'} < ${autoEntry.min_setup ?? 55})`,
    already_open: 'Already have an open position',
    no_security_id: 'No security id for strike — cannot place',
    no_place_fn: 'Auto place hook missing',
    error: msg || 'Auto entry error',
  };
  if (blockMap[reason]) {
    showOutcomeToast('BLOCKED', `AUTO ${label || sym} · ${blockMap[reason]}`, 0);
  }
}

function _mmmOverlayOn(id) {
  const el = document.getElementById(id);
  return el ? el.checked : true;
}

function _mmmFmtNum(v, n = 2) {
  if (v == null || v === '' || Number.isNaN(Number(v))) return '—';
  return Number(v).toFixed(n);
}

// Charts
let _mmmChart         = null;
let _mmmChart15       = null;      // 15m index pane
let _mmmCandleSeries15 = null;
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
// Preserve zoom across setData / refresh (per chart role)
let _mmmViewKey = '';              // `${sym}|${interval}` that saved ranges belong to
const _mmmSavedViews = {
  index: null, // { from, to, len, pinnedRight }
  index15: null,
  ce: null,
  pe: null,
};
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
  layout:   {
    background: { color: '#0b1220' },
    textColor: '#8b9cb3',
    fontSize: 11,
  },
  grid:     {
    vertLines: { color: 'rgba(148,163,184,0.06)' },
    horzLines: { color: 'rgba(148,163,184,0.06)' },
  },
  timeScale:{
    timeVisible: true,
    secondsVisible: false,
    borderColor: 'rgba(148,163,184,0.12)',
    rightOffset: 6,
    // Start denser so prior-day + today fit; setVisibleLogicalRange refines this
    barSpacing: 5,
    minBarSpacing: 1.5,
  },
  rightPriceScale: {
    borderColor: 'rgba(148,163,184,0.12)',
    scaleMargins: { top: 0.06, bottom: 0.08 },
    autoScale: true,
  },
  crosshair:{
    mode: 1,
    vertLine: { color: 'rgba(148,163,184,0.35)', width: 1, style: 2, labelBackgroundColor: '#1e293b' },
    horzLine: { color: 'rgba(148,163,184,0.35)', width: 1, style: 2, labelBackgroundColor: '#1e293b' },
  },
  handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: true },
  handleScale: { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
};

function _mmmCurrentViewKey(sym = _mmmSym, interval = _mmmInterval) {
  return `${String(sym || '').toUpperCase()}|${interval || 5}`;
}

function _mmmClearSavedViews() {
  _mmmSavedViews.index = null;
  _mmmSavedViews.index15 = null;
  _mmmSavedViews.ce = null;
  _mmmSavedViews.pe = null;
  _mmmViewKey = '';
}

function _mmmCaptureChartView(chart, role, candleCount) {
  if (!chart || !role) return null;
  try {
    const range = chart.timeScale().getVisibleLogicalRange();
    if (!range || !Number.isFinite(range.from) || !Number.isFinite(range.to)) return null;
    const len = Number(candleCount) || 0;
    const span = range.to - range.from;
    // Ignore fitContent / full-history flashes — not a real user zoom
    if (len > 20 && span >= len * 0.8) return null;
    const saved = {
      from: range.from,
      to: range.to,
      len,
      pinnedRight: len > 0 ? range.to >= (len - 5) : true,
    };
    _mmmSavedViews[role] = saved;
    _mmmViewKey = _mmmCurrentViewKey();
    return saved;
  } catch {
    return null;
  }
}

function _mmmIsOptionRole(role) {
  return role === 'ce' || role === 'pe';
}

/** Bars in one NSE cash session (~09:15–15:30). */
function _mmmBarsPerSession() {
  const interval = Math.max(1, Number(_mmmInterval) || 5);
  return Math.max(20, Math.ceil(375 / interval));
}

/** Soft cap: prior full session + today (grows through the day). */
function _mmmIndexBarsTarget() {
  return _mmmBarsPerSession() * 2 + 8;
}

/** CE/PE: same visible depth as index (prior day + today). */
function _mmmOptionBarsBack() {
  return _mmmIndexBarsTarget();
}

/** Fit Y to visible premium window (sample look — room for S/R lines). */
function _mmmFitOptionPriceToLive(series, candles, visibleFrom, len) {
  if (!series || !Array.isArray(candles) || !candles.length) return;
  const end = Math.max(0, (Number(len) || candles.length) - 1);
  const visFrom = Math.max(0, Math.floor(Number(visibleFrom) || 0));
  _mmmFitPriceToCandleWindow(series, candles, visFrom, end);
}

/** Index/option bar index at a session's 09:15 IST (candles already IST-shifted). */
function _mmmSessionOpenIdxForDay(candles, day) {
  if (!Array.isArray(candles) || !candles.length || !(day > 0)) return -1;
  const openTime = day * 86400 + 9 * 3600 + 15 * 60;
  let idx = candles.findIndex(c => {
    const t = Number(c.time) || 0;
    return Math.floor(t / 86400) === day && t >= openTime;
  });
  if (idx < 0) {
    idx = candles.findIndex(c => Math.floor(Number(c.time) / 86400) === day);
  }
  return idx;
}

/** Index bar index at today's 09:15 IST (candles already IST-shifted). */
function _mmmIndexSessionOpenIdx(candles) {
  if (!Array.isArray(candles) || !candles.length) return 0;
  const lastT = Number(candles[candles.length - 1]?.time) || 0;
  if (!(lastT > 0)) return 0;
  const day = Math.floor(lastT / 86400);
  const idx = _mmmSessionOpenIdxForDay(candles, day);
  return Math.max(0, idx < 0 ? 0 : idx);
}

/** Start of previous trading day session in the candle series (or ~1 session back). */
function _mmmIndexPrevSessionOpenIdx(candles) {
  if (!Array.isArray(candles) || !candles.length) return 0;
  const todayIdx = _mmmIndexSessionOpenIdx(candles);
  if (todayIdx <= 0) return 0;
  const todayDay = Math.floor(Number(candles[todayIdx]?.time) / 86400);
  // Walk back to a prior calendar day that has bars
  let i = todayIdx - 1;
  while (i >= 0 && Math.floor(Number(candles[i]?.time) / 86400) === todayDay) i--;
  if (i < 0) return Math.max(0, todayIdx - _mmmBarsPerSession());
  const prevDay = Math.floor(Number(candles[i]?.time) / 86400);
  const prevOpen = _mmmSessionOpenIdxForDay(candles, prevDay);
  if (prevOpen >= 0 && prevOpen < todayIdx) return prevOpen;
  return Math.max(0, todayIdx - _mmmBarsPerSession());
}

function _mmmVisibleFromPriorDay(candles) {
  if (!Array.isArray(candles) || !candles.length) return 0;
  const todayIdx = _mmmIndexSessionOpenIdx(candles);
  const prevOpen = _mmmIndexPrevSessionOpenIdx(candles);
  const len = candles.length;
  // Prefer previous session open so yesterday's candles are fully visible
  let from = (prevOpen >= 0 && prevOpen < todayIdx)
    ? prevOpen
    : Math.max(0, todayIdx - _mmmBarsPerSession());
  const maxBars = _mmmIndexBarsTarget();
  if (len - from > maxBars) {
    // Late day: keep prior open when it still fits the soft cap
    if (prevOpen < todayIdx && (len - prevOpen) <= maxBars) from = prevOpen;
    else from = Math.max(0, len - maxBars);
  }
  return Math.max(0, Math.min(from, Math.max(0, len - 4)));
}

/** Apply shared prior-day zoom (index + premium panes stay aligned). */
function _mmmApplyPriorDayZoom(chart, candles) {
  if (!chart || !Array.isArray(candles) || !candles.length) return 0;
  const len = candles.length;
  const from = _mmmVisibleFromPriorDay(candles);
  const to = len + 6;
  // Logical range only — time-based range wastes width on the overnight gap
  const applyRange = () => {
    try {
      chart.timeScale().applyOptions({
        rightOffset: 8,
        minBarSpacing: 1,
        barSpacing: 3.5,
      });
      chart.timeScale().setVisibleLogicalRange({ from, to });
    } catch {
      try { chart.timeScale().fitContent(); } catch {}
    }
  };
  applyRange();
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(() => applyRange());
  }
  if (chart._mmmZoomLockTimer) {
    try { clearInterval(chart._mmmZoomLockTimer); } catch {}
    chart._mmmZoomLockTimer = null;
  }
  let punches = 0;
  chart._mmmZoomLockTimer = setInterval(() => {
    applyRange();
    if (++punches >= 10) {
      clearInterval(chart._mmmZoomLockTimer);
      chart._mmmZoomLockTimer = null;
    }
  }, 100);

  try {
    window.__mmmZoomDebug = {
      len, from, to,
      fromTime: candles[from]?.time,
      toTime: candles[len - 1]?.time,
      range: (() => { try { return chart.timeScale().getVisibleLogicalRange(); } catch { return null; } })(),
    };
  } catch {}
  return from;
}

function _mmmFocusOptionLive(chart, candles, role) {
  if (!chart || !Array.isArray(candles) || !candles.length) return;
  const len = candles.length;
  let from = _mmmApplyPriorDayZoom(chart, candles);
  // Short option series (often today-only): still use same bar depth as index target
  if (from >= len - 3) {
    from = Math.max(0, len - Math.min(len, _mmmOptionBarsBack()));
    try {
      chart.timeScale().setVisibleLogicalRange({ from, to: len + 4 });
    } catch {}
  }
  _mmmResetPriceAutoscale(chart, role);
  const series = role === 'ce' ? _mmmCeSeries : _mmmPeSeries;
  _mmmFitOptionPriceToLive(series, candles, from, len);
}

function _mmmResetPriceAutoscale(chart, role) {
  if (!chart) return;
  try {
    chart.priceScale('right').applyOptions({ autoScale: true });
  } catch {}
  const series = role === 'index'
    ? _mmmCandleSeries
    : role === 'index15'
      ? _mmmCandleSeries15
      : role === 'ce'
        ? _mmmCeSeries
        : _mmmPeSeries;
  if (!series) return;
  try {
    series.priceScale().applyOptions({ autoScale: true });
  } catch {}
}

/** Fit Y-axis to candle highs/lows in [from,to] — ignores far-away Gann/BE price lines. */
function _mmmFitPriceToCandleWindow(series, candles, from, to) {
  if (!series || !Array.isArray(candles) || !candles.length) return;
  let i0 = Math.max(0, Math.floor(Number(from) || 0));
  const i1 = Math.min(candles.length - 1, Math.ceil(Number(to) || candles.length - 1));
  // Prefer today's session for Y so prior-day swings don't flatten live tape
  const todayIdx = _mmmIndexSessionOpenIdx(candles);
  if (todayIdx > i0 && todayIdx < i1) i0 = todayIdx;
  // If today still spans a huge move, tighten further to last ~2 hours
  const interval = Math.max(
    1,
    Number(
      series === _mmmCandleSeries15
        ? _MMM_INDEX_TF_SECONDARY
        : (series === _mmmCandleSeries ? _MMM_INDEX_TF_PRIMARY : _mmmInterval)
    ) || 5
  );
  const recentBars = Math.max(16, Math.round(120 / interval));
  const recentFrom = Math.max(i0, i1 - recentBars);

  const scan = (a, b) => {
    let lo = Infinity;
    let hi = -Infinity;
    for (let i = a; i <= b; i++) {
      const c = candles[i];
      if (!c) continue;
      const l = Number(c.low);
      const h = Number(c.high);
      if (Number.isFinite(l)) lo = Math.min(lo, l);
      if (Number.isFinite(h)) hi = Math.max(hi, h);
    }
    return { lo, hi };
  };
  let { lo, hi } = scan(i0, i1);
  const recent = scan(recentFrom, i1);
  if (
    Number.isFinite(recent.lo) && Number.isFinite(recent.hi) && recent.lo < recent.hi
    && Number.isFinite(lo) && Number.isFinite(hi) && lo < hi
    && (hi - lo) > (recent.hi - recent.lo) * 1.6
  ) {
    lo = recent.lo;
    hi = recent.hi;
  }
  if (!(lo < hi) || !Number.isFinite(lo) || !Number.isFinite(hi)) {
    try { series.applyOptions({ autoscaleInfoProvider: undefined }); } catch {}
    return;
  }
  const pad = Math.max((hi - lo) * 0.14, (hi - lo) === 0 ? 5 : (hi - lo) * 0.06);
  try {
    series.applyOptions({
      autoscaleInfoProvider: () => ({
        priceRange: { minValue: lo - pad, maxValue: hi + pad },
      }),
    });
  } catch {}
}

/**
 * Index default: prior session open → now so yesterday's candles are readable.
 */
function _mmmFocusIndexToday(chart, candles) {
  if (!chart || !Array.isArray(candles) || !candles.length) return;
  const len = candles.length;
  const from = _mmmApplyPriorDayZoom(chart, candles);
  _mmmResetPriceAutoscale(chart, 'index');
  if (_mmmCandleSeries) {
    _mmmFitPriceToCandleWindow(_mmmCandleSeries, candles, from, len - 1);
    // Re-fit after zoom lock settles (gap-down mornings need today's lows on Y)
    setTimeout(() => {
      if (_mmmCandleSeries && Array.isArray(_mmmIndexHistory) && _mmmIndexHistory.length) {
        const f = _mmmVisibleFromPriorDay(_mmmIndexHistory);
        _mmmFitPriceToCandleWindow(_mmmCandleSeries, _mmmIndexHistory, f, _mmmIndexHistory.length - 1);
      }
    }, 350);
  }
}

function _mmmFocusIndex15Today(chart, candles) {
  if (!chart || !Array.isArray(candles) || !candles.length) return;
  const len = candles.length;
  const from = _mmmApplyPriorDayZoom(chart, candles);
  _mmmResetPriceAutoscale(chart, 'index15');
  if (_mmmCandleSeries15) {
    _mmmFitPriceToCandleWindow(_mmmCandleSeries15, candles, from, len - 1);
    setTimeout(() => {
      if (_mmmCandleSeries15 && Array.isArray(_mmmIndexHistory15) && _mmmIndexHistory15.length) {
        const f = _mmmVisibleFromPriorDay(_mmmIndexHistory15);
        _mmmFitPriceToCandleWindow(_mmmCandleSeries15, _mmmIndexHistory15, f, _mmmIndexHistory15.length - 1);
      }
    }, 350);
  }
}

function _mmmFocusRecentBars(chart, candleCount, barsBack = null, role = 'index') {
  if (!chart || !(candleCount > 0)) return;
  if (role === 'index' && Array.isArray(_mmmIndexHistory) && _mmmIndexHistory.length === candleCount) {
    _mmmFocusIndexToday(chart, _mmmIndexHistory);
    return;
  }
  if (role === 'index15' && Array.isArray(_mmmIndexHistory15) && _mmmIndexHistory15.length === candleCount) {
    _mmmFocusIndex15Today(chart, _mmmIndexHistory15);
    return;
  }
  if (_mmmIsOptionRole(role)) {
    const candles = role === 'ce' ? _mmmCeHistory : _mmmPeHistory;
    if (Array.isArray(candles) && candles.length) {
      _mmmFocusOptionLive(chart, candles, role);
      return;
    }
  }
  const interval = Number(_mmmIntervalForRole(role)) || 5;
  let back = barsBack;
  if (back == null) {
    back = Math.max(40, Math.min(80, Math.round((4 * 60) / interval)));
  }
  back = Math.min(candleCount, back);
  const pad = 6;
  const to = candleCount + pad;
  const from = Math.max(0, to - back - pad);
  try {
    chart.timeScale().setVisibleLogicalRange({ from, to });
  } catch {
    try { chart.timeScale().fitContent(); } catch {}
  }
  _mmmResetPriceAutoscale(chart, role);
}

function _mmmRestoreChartView(chart, role, newLen) {
  if (!chart) return;
  const len = Number(newLen) || 0;

  const apply = () => {
    if (role === 'index') {
      _mmmFocusIndexToday(chart, _mmmIndexHistory);
    } else if (role === 'index15') {
      _mmmFocusIndex15Today(chart, _mmmIndexHistory15);
    } else {
      const candles = role === 'ce' ? _mmmCeHistory : _mmmPeHistory;
      _mmmFocusOptionLive(chart, candles, role);
    }
    _mmmCaptureChartView(chart, role, len);
  };
  apply();
  setTimeout(apply, 80);
  setTimeout(apply, 250);
  setTimeout(apply, 600);
}

function _mmmBindViewTracker(chart, role) {
  if (!chart || chart._mmmViewBound || !role) return;
  chart._mmmViewBound = true;
  try {
    chart.timeScale().subscribeVisibleLogicalRangeChange(() => {
      const len = role === 'index'
        ? (_mmmIndexHistory?.length || 0)
        : role === 'index15'
          ? (_mmmIndexHistory15?.length || 0)
          : role === 'ce'
            ? (_mmmCeHistory?.length || 0)
            : (_mmmPeHistory?.length || 0);
      // Ignore empty / loading flashes
      if (!(len > 5)) return;
      _mmmCaptureChartView(chart, role, len);
      if (role === 'ce' || role === 'pe') _mmmPositionEntryMark(role);
    });
  } catch {}
  try {
    // Keep entry price mark glued to the price scale when zooming/panning
    if ((role === 'ce' || role === 'pe') && !chart._mmmEntryMarkBound) {
      chart._mmmEntryMarkBound = true;
      chart.subscribeCrosshairMove(() => _mmmPositionEntryMark(role));
    }
  } catch {}
}

function _mmmSetSeriesDataPreserveView(chart, series, candles, role) {
  if (!series) return;
  const next = Array.isArray(candles) ? candles : [];
  // Prefer already-tracked zoom; only capture if we have nothing saved for this role/key
  const keyOk = _mmmViewKey === _mmmCurrentViewKey();
  if (chart && !(keyOk && _mmmSavedViews[role])) {
    try {
      const range = chart.timeScale().getVisibleLogicalRange();
      if (range && Number.isFinite(range.from) && Number.isFinite(range.to) && (range.to - range.from) < next.length) {
        _mmmCaptureChartView(chart, role, next.length);
      }
    } catch {}
  }
  _mmmSetCandlesOnSeries(series, next, role || 'index');
  const apply = () => _mmmRestoreChartView(chart, role, next.length);
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(() => setTimeout(apply, 0));
  else setTimeout(apply, 30);
}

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
  return _candleBucketTime(nowIST, _mmmInterval);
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
  if (series && bar && _activeTradeTab === 'mmm') {
    _mmmUpdateCandleOnSeries(series, history, isCe ? 'ce' : 'pe');
    _mmmPositionEntryMark(isCe ? 'ce' : 'pe');
  }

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
  // Soft-throttled Dhan margin update when premium moves
  _mmmScheduleMarginRefresh(isCe ? 'CE' : 'PE', { delayMs: 1200 });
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
  const srvSt = String(_mmmIdxBracketServer?.status || '').toUpperCase();
  if (!['ARMED', 'TRIGGERING', 'OPEN'].includes(srvSt)) {
    _mmmIdxBracketDraft = { ..._mmmIdxBracketDraft, entry: 0, target: 0, sl: 0, placing: null };
    _mmmIdxSetChartInteraction(true);
    _mmmIdxRenderUi();
  }
}

function mmmResetPeLines() {
  _mmmResetChartSelections('pe');
}

/** Clear Sq9/manual lines on both CE and PE premium charts (keeps SL/Target/Entry marks). */
function mmmResetPremiumLines() {
  mmmResetCeLines();
  mmmResetPeLines();
  // Also drop any leftover auto premium gann ladder lines
  (_mmmPremGannLines || []).forEach(item => {
    try { item.series?.removePriceLine(item.line); } catch (e) {}
  });
  _mmmPremGannLines = [];
  (_mmmCeLines || []).forEach(item => {
    try { (item.series || _mmmCeSeries)?.removePriceLine(item?.line || item); } catch (e) {}
  });
  (_mmmPeLines || []).forEach(item => {
    try { (item.series || _mmmPeSeries)?.removePriceLine(item?.line || item); } catch (e) {}
  });
  _mmmCeLines = [];
  _mmmPeLines = [];
}

function mmmOnResetLinesChange(sel) {
  if (!sel) return;
  const v = String(sel.value || '');
  if (v === 'index') mmmResetIndexLines();
  else if (v === 'premium') mmmResetPremiumLines();
  sel.value = '';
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
      indexHistory15: _mmmIndexHistory15,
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
    _mmmSetSeriesDataPreserveView(_mmmChart, _mmmCandleSeries, _mmmIndexHistory, 'index');
    _mmmLastCandle = _mmmIndexHistory[_mmmIndexHistory.length - 1] || null;
  }
  if (Array.isArray(snapshot.indexHistory15) && snapshot.indexHistory15.length && _mmmCandleSeries15) {
    _mmmIndexHistory15 = snapshot.indexHistory15;
    _mmmSetSeriesDataPreserveView(_mmmChart15, _mmmCandleSeries15, _mmmIndexHistory15, 'index15');
    _mmmLastCandle15 = _mmmIndexHistory15[_mmmIndexHistory15.length - 1] || null;
  }
  if (Array.isArray(snapshot.ceHistory) && snapshot.ceHistory.length && _mmmCeSeries) {
    _mmmCeHistory = snapshot.ceHistory;
    _mmmSetSeriesDataPreserveView(_mmmCeChart, _mmmCeSeries, _mmmCeHistory, 'ce');
  }
  if (Array.isArray(snapshot.peHistory) && snapshot.peHistory.length && _mmmPeSeries) {
    _mmmPeHistory = snapshot.peHistory;
    _mmmSetSeriesDataPreserveView(_mmmPeChart, _mmmPeSeries, _mmmPeHistory, 'pe');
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
  const host = document.getElementById('mmmIndexStack')
    || document.getElementById('mmmIndexChart');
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
    _mmmDisposeChartInstance(_mmmChart15);
    _mmmDisposeChartInstance(_mmmCeChart);
    _mmmDisposeChartInstance(_mmmPeChart);
    _mmmChart = null;
    _mmmChart15 = null;
    _mmmCeChart = null;
    _mmmPeChart = null;
    _mmmCandleSeries = null;
    _mmmCandleSeries15 = null;
    _mmmCeSeries = null;
    _mmmPeSeries = null;
    _mmmFlowIndexLines = [];
    _mmmFlowCeLines = [];
    _mmmFlowPeLines = [];
    _mmmClearAllTradeSlLines();
  }

  const _mmmCandleOpts = {
    upColor: '#22c55e', downColor: '#ef4444',
    borderUpColor: '#22c55e', borderDownColor: '#ef4444',
    wickUpColor: '#22c55e', wickDownColor: '#ef4444',
    priceLineVisible: true,
    priceLineWidth: 1,
    priceLineColor: 'rgba(148,163,184,0.45)',
    priceLineStyle: 2,
    lastValueVisible: true,
  };

  const idxEl = document.getElementById('mmmIndexChart');
  if (idxEl && !_mmmChart) {
    _mmmChart = LightweightCharts.createChart(idxEl, {
      ..._mmmChartOptsForRole('index'),
      autoSize: true,
      height: Math.max(120, idxEl.clientHeight || 160),
    });
    _mmmCandleSeries = _mmmChart.addCandlestickSeries({ ..._mmmCandleOpts });
  }

  const idx15El = document.getElementById('mmmIndexChart15');
  if (idx15El && !_mmmChart15) {
    _mmmChart15 = LightweightCharts.createChart(idx15El, {
      ..._mmmChartOptsForRole('index'),
      autoSize: true,
      height: Math.max(120, idx15El.clientHeight || 160),
    });
    _mmmCandleSeries15 = _mmmChart15.addCandlestickSeries({ ..._mmmCandleOpts });
  }

  const ceEl = document.getElementById('mmmCeChart');
  if (ceEl && !_mmmCeChart) {
    _mmmCeChart = LightweightCharts.createChart(ceEl, {
      ..._mmmChartOptsForRole('ce'),
      autoSize: true,
      height: 264,
    });
    _mmmCeSeries = _mmmCeChart.addCandlestickSeries({
      upColor: '#22c55e', downColor: '#ef4444',
      borderUpColor: '#22c55e', borderDownColor: '#ef4444',
      wickUpColor: '#22c55e', wickDownColor: '#ef4444',
      priceLineVisible: false,
      lastValueVisible: true,
    });
  }

  const peEl = document.getElementById('mmmPeChart');
  if (peEl && !_mmmPeChart) {
    _mmmPeChart = LightweightCharts.createChart(peEl, {
      ..._mmmChartOptsForRole('pe'),
      autoSize: true,
      height: 264,
    });
    _mmmPeSeries = _mmmPeChart.addCandlestickSeries({
      upColor: '#22c55e', downColor: '#ef4444',
      borderUpColor: '#22c55e', borderDownColor: '#ef4444',
      wickUpColor: '#22c55e', wickDownColor: '#ef4444',
      priceLineVisible: false,
      lastValueVisible: true,
    });
  }

  _mmmBindTradeSlHandlers();
  // Strip colored price tags from any in-memory CE/PE lines (keep lines, drop labels)
  _mmmCeLines = _mmmRebuildTrackedLines(_mmmCeLines);
  _mmmPeLines = _mmmRebuildTrackedLines(_mmmPeLines);
  _mmmFlowCeLines = _mmmRebuildTrackedLines(_mmmFlowCeLines);
  _mmmFlowPeLines = _mmmRebuildTrackedLines(_mmmFlowPeLines);
  if (_mmmChart) {
    _mmmBindViewTracker(_mmmChart, 'index');
    try { window.__mmmChart = _mmmChart; window.__mmmCandleSeries = _mmmCandleSeries; window.__mmmIndexHistoryRef = () => _mmmIndexHistory; } catch {}
    try {
      const h = Math.max(120, document.getElementById('mmmIndexChart')?.clientHeight || 160);
      _mmmChart.applyOptions({ height: h });
    } catch {}
  }
  if (_mmmChart15) {
    _mmmBindViewTracker(_mmmChart15, 'index15');
    try { window.__mmmChart15 = _mmmChart15; } catch {}
    try {
      const h = Math.max(120, document.getElementById('mmmIndexChart15')?.clientHeight || 160);
      _mmmChart15.applyOptions({ height: h });
    } catch {}
  }
  if (_mmmCeChart) {
    _mmmBindViewTracker(_mmmCeChart, 'ce');
    try { window.__mmmCeChart = _mmmCeChart; } catch {}
    try {
      const h = document.getElementById('mmmCeChart')?.clientHeight || 264;
      _mmmCeChart.applyOptions({ height: h });
    } catch {}
  }
  if (_mmmPeChart) {
    _mmmBindViewTracker(_mmmPeChart, 'pe');
    try { window.__mmmPeChart = _mmmPeChart; } catch {}
    try {
      const h = document.getElementById('mmmPeChart')?.clientHeight || 264;
      _mmmPeChart.applyOptions({ height: h });
    } catch {}
  }
  _mmmSyncChartHeights();
  _mmmIdxSyncChartLines();
  return !!(_mmmChart && _mmmCandleSeries && _mmmChart15 && _mmmCandleSeries15
    && _mmmCeChart && _mmmCeSeries && _mmmPeChart && _mmmPeSeries);
}

let _mmmResizeTimer = null;
function _mmmSyncChartHeights() {
  const idxEl = document.getElementById('mmmIndexChart');
  if (_mmmChart && idxEl) {
    const h = Math.max(100, idxEl.clientHeight || 140);
    try { _mmmChart.applyOptions({ height: h }); } catch {}
  }
  const idx15El = document.getElementById('mmmIndexChart15');
  if (_mmmChart15 && idx15El) {
    const h = Math.max(100, idx15El.clientHeight || 140);
    try { _mmmChart15.applyOptions({ height: h }); } catch {}
  }
  const ceEl = document.getElementById('mmmCeChart');
  if (_mmmCeChart && ceEl) {
    try { _mmmCeChart.applyOptions({ height: Math.max(100, ceEl.clientHeight || 160) }); } catch {}
  }
  const peEl = document.getElementById('mmmPeChart');
  if (_mmmPeChart && peEl) {
    try { _mmmPeChart.applyOptions({ height: Math.max(100, peEl.clientHeight || 160) }); } catch {}
  }
  _mmmRepositionAllEntryMarks();
  const tab = document.getElementById('mmm-tab');
  if (tab) tab.scrollTop = 0;
}

if (typeof window !== 'undefined' && !window.__mmmResizeBound) {
  window.__mmmResizeBound = true;
  window.addEventListener('resize', () => {
    if (_mmmResizeTimer) clearTimeout(_mmmResizeTimer);
    _mmmResizeTimer = setTimeout(_mmmSyncChartHeights, 120);
  });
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
      const prevLen = _mmmCeHistory.length;
      if (prevLen > 5) _mmmCaptureChartView(_mmmCeChart, 'ce', prevLen);
      _mmmCeHistory = ceCandles;
      _mmmSetCandlesOnSeries(_mmmCeSeries, _mmmCeHistory, 'ce');
      setTimeout(() => _mmmRestoreChartView(_mmmCeChart, 'ce', _mmmCeHistory.length), 30);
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
      const prevLen = _mmmPeHistory.length;
      if (prevLen > 5) _mmmCaptureChartView(_mmmPeChart, 'pe', prevLen);
      _mmmPeHistory = peCandles;
      _mmmSetCandlesOnSeries(_mmmPeSeries, _mmmPeHistory, 'pe');
      setTimeout(() => _mmmRestoreChartView(_mmmPeChart, 'pe', _mmmPeHistory.length), 30);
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
    if ([1, 5, 15].includes(Number(state?.interval))) _mmmInterval = Number(state.interval);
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
    _mmmLineLabelsVisible = true; // Labels toggle removed — always show axis titles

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

function _mmmObDecisionActionClass(action, advisor = null) {
  const state = String(advisor?.state || '').toUpperCase();
  const side = String(advisor?.side || '').toUpperCase();
  if (state === 'BUY' || state === 'WATCH' || state === 'HOLD') {
    if (side === 'CE') return 'go-ce';
    if (side === 'PE') return 'go-pe';
  }
  const a = String(action || 'WAIT').toUpperCase();
  if (a === 'BUY_CE' || a === 'PREPARE_CE' || a === 'HOLD_CE') return 'go-ce';
  if (a === 'BUY_PE' || a === 'PREPARE_PE' || a === 'HOLD_PE') return 'go-pe';
  return 'go-wait';
}

function _mmmObStripSignalFingerprint(d, adv, setup, dayCtx, tradeMap) {
  const ticket = setup?.ticket || adv?.ticket || d?.premium_plan || {};
  const checklist = Array.isArray(setup?.checklist) ? setup.checklist.map(c => `${c.id}:${c.met}`).join('|') : '';
  return [
    setup?.phase || adv?.state || '',
    setup?.grade || adv?.quality || '',
    setup?.setup_type || '',
    dayCtx?.day_type || '',
    tradeMap?.trade_style || '',
    setup?.waiting_for || adv?.headline || d?.headline || '',
    checklist,
    ticket?.strike,
    ticket?.entry,
    ticket?.t1,
  ].join('::');
}

function _mmmObReferenceFingerprint(adv, lastLevels, flow = null) {
  const ref = adv?.reference || {};
  const vol = ref.vol || lastLevels?.vol_regime || lastLevels?.vol_label || '';
  return [
    ref.ob?.label,
    ref.oi,
    ref.pcr,
    vol,
    ref.ce_pct,
    ref.pe_pct,
    adv?.cpr_lane,
    JSON.stringify(adv?.confluence || {}),
    flow?.signal,
    flow?.move,
    flow?.label,
    flow?.has_futures_book,
  ].join('::');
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

/** Strip foot: funds shortfall warn only — no OK/balance filler (sidebar has balance). */
function _mmmCockpitFundsHtml(ck, sig, entry, qtyDisplay) {
  const funds = (ck && ck.funds) || (sig && sig.funds) || null;
  if (!(funds && funds.ok === false && Number(funds.shortfall) > 0)) return '';
  const amountNeeded = Number(funds?.amount_needed) > 0
    ? Number(funds.amount_needed)
    : (Number(entry) || 0) * (Number(qtyDisplay) || 0);
  return `<div class="cockpit-funds-warn">Not enough funds — need ₹${Math.round(Number(funds.shortfall)).toLocaleString('en-IN')} more <em>(need ₹${Math.round(amountNeeded).toLocaleString('en-IN')} · have ₹${Math.round(Number(funds.available_balance || 0)).toLocaleString('en-IN')})</em></div>`;
}

function _mmmEscapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/** Plain-English checklist chip labels (IDs unchanged for logic). */
const _MMM_FROZEN_RULE_ORDER = [
  { id: 'rule1', name: 'Break continuation', plain: 'Break' },
  { id: 'rule2', name: 'Reject fade', plain: 'Bounce' },
  { id: 'rule3', name: 'Confluence', plain: 'Levels' },
  { id: 'rule4', name: 'Structure bias', plain: 'Structure' },
  { id: 'rule5', name: 'Trend align', plain: 'Trend' },
  { id: 'rule6', name: 'First reaction', plain: 'Touch' },
  { id: 'rule7', name: '1m trigger', plain: '1m' },
];

const _MMM_RULE_PLAIN_BY_ID = Object.fromEntries(
  _MMM_FROZEN_RULE_ORDER.map((s) => [s.id, s.plain])
);
const _MMM_RULE_PLAIN_BY_NAME = {
  'break continuation': 'Break',
  'reject fade': 'Bounce',
  confluence: 'Levels',
  'structure bias': 'Structure',
  'trend align': 'Trend',
  'first reaction': 'Touch',
  '1m trigger': '1m',
};

function _mmmRulePlainName(rule) {
  if (!rule) return 'Check';
  const byId = _MMM_RULE_PLAIN_BY_ID[String(rule.id || '')];
  if (byId) return byId;
  const byName = _MMM_RULE_PLAIN_BY_NAME[String(rule.name || '').toLowerCase()];
  if (byName) return byName;
  return String(rule.name || rule.id || 'Check');
}

/** Strip weekly CPR crumbs — week lives in muted Week meta, never in why. */
function _mmmStripWeekCrumbs(text) {
  let s = String(text == null ? '' : text).trim();
  if (!s) return '';
  s = s.replace(/^Wait\s*[—–-]\s*Week\b[^·]*(?:·\s*)*/i, 'Waiting — ');
  s = s.replace(/^Week\b[^·]*(?:·\s*)+/i, '');
  s = s.replace(/\bWeek\s+(?:ASC|DESC|OVERLAP)\b[^·]*(?:·\s*)*/gi, '');
  s = s.replace(/\b(?:ABOVE|BELOW|INSIDE)_w(?:TC|BC|PIVOT|CPR)?\b/gi, '');
  s = s.replace(/\s*[·|]\s*/g, ' · ');
  s = s.replace(/(?:\s·\s*){2,}/g, ' · ').replace(/^\s*·\s*|\s*·\s*$/g, '').trim();
  return s;
}

/** Kill any leftover FVG wait copy — Magnet confirm is VWAP only. */
function _mmmScrubFvgWait(text) {
  let s = String(text == null ? '' : text);
  if (!s) return '';
  s = s.replace(/\b(?:need(?:s)?|wait(?:ing)?)\s+(?:1m\s+|5m\s+)?FVG\b/gi, 'need VWAP agree');
  s = s.replace(/\bretest needs\s+(?:1m\s+|5m\s+)?FVG\b/gi, 'needs VWAP agree');
  s = s.replace(/\b(?:1m|5m)\s+FVG\b/gi, 'VWAP agree');
  s = s.replace(/\bFVG\b/gi, 'VWAP');
  return s.replace(/\s{2,}/g, ' ').trim();
}

/** Strip engine path jargon from Why line for the desk. */
function _mmmPlainWhy(text) {
  let s = _mmmScrubFvgWait(_mmmStripWeekCrumbs(text));
  if (!s) return '';
  s = s.replace(/\[[^\]]*\]/g, '');
  s = s.replace(/\bBREAK[- ]with[- ]trend\b/gi, 'follow-the-break');
  s = s.replace(/\bREJECT[- ]with[- ]trend\b/gi, 'bounce-off-level');
  s = s.replace(/\bBreak continuation\.?/gi, 'Need a clean break.');
  s = s.replace(/\bReject fade\.?/gi, 'Need a bounce off the level.');
  s = s.replace(/\bNo BREAK-with-trend path\.?/gi, 'No clean break yet.');
  s = s.replace(/\bNo follow-the-break path\.?/gi, 'No clean break yet.');
  s = s.replace(/\bNo REJECT path\.?/gi, 'No bounce setup yet.');
  s = s.replace(/\bpath\s*=\s*UNCLEAR\b/gi, 'direction unclear');
  s = s.replace(/\bpath\s*=\s*BREAK\b/gi, 'follow-the-break');
  s = s.replace(/\bpath\s*=\s*REJECT\b/gi, 'bounce-off-level');
  s = s.replace(/\bL\s*=\s*/gi, 'level ');
  s = s.replace(/\bWAITING\s*[—–-]\s*/i, 'Waiting — ');
  s = s.replace(/\bNO[_ ]?TRADE\s*[—–-]\s*/i, 'No trade — ');
  s = s.replace(/\s*[·|]\s*/g, ' · ');
  s = s.replace(/\s{2,}/g, ' ').replace(/(?:\s·\s*){2,}/g, ' · ').trim();
  // Keep only the human clause — drop trailing level/path telemetry (shown elsewhere).
  // Do not cut on EMA/15m when that IS the wait reason.
  const cut = s.search(/\s·\s(?:level\s|L\s*=|path\s*=|target\s|align\s*=|bounce-off|follow-the)/i);
  if (cut > 18) s = s.slice(0, cut).trim();
  if (s.length > 96) s = `${s.slice(0, 93)}…`;
  return s;
}

function _mmmPlainCommentary(text) {
  let s = String(text == null ? '' : text).trim();
  if (!s) return '';
  s = s.replace(/\[[^\]]*\]/g, '');
  s = s.replace(/\bLOCKED\b/gi, 'locked');
  s = s.replace(/\s{2,}/g, ' ').trim();
  if (s.length > 100) s = `${s.slice(0, 97)}…`;
  return s;
}

function _mmmPlainStateTitle(state, ck, displayCand, fmt) {
  const st = String(state || '').toUpperCase();
  // Strike/side live only in the trade card — keep titles identical shape
  if (st === 'BUY') return 'BUY NOW';
  if (st === 'ARMED') return 'READY';
  if (st === 'IN_TRADE') return 'IN TRADE';
  if (st === 'NO_TRADE') return 'NO TRADE';
  return 'WAITING';
}

/** CPR day width → session expectation (not textbook Narrow/Wide). */
function _mmmCprExpectDay(raw) {
  const w = String(raw || '').toUpperCase();
  if (w === 'NARROW') return 'Breakout day';
  if (w === 'WIDE') return 'Range day';
  if (w === 'NORMAL') return 'Mixed day';
  return '—';
}

/** CPR day slope → bias up / down / mixed. */
function _mmmCprExpectBias(raw) {
  const s = String(raw || '').toUpperCase();
  if (s === 'ASCENDING') return 'bias up';
  if (s === 'DESCENDING') return 'bias down';
  if (s === 'OVERLAP') return 'bias mixed';
  return '—';
}

/** Weekly spot location — static context only (not in live Now). */
function _mmmCprWeekLocPlain(raw) {
  const loc = String(raw || '').toUpperCase();
  if (!loc) return '';
  if (loc.includes('ABOVE')) return 'Above week';
  if (loc.includes('BELOW')) return 'Below week';
  if (loc.includes('INSIDE')) return 'Inside week';
  return '';
}

/** Plain active magnet label: CPR_R3 → R3, CPR_TC → TC. */
function _mmmCprActiveLevelPlain(active) {
  if (!active || typeof active !== 'object') return '';
  let lab = String(active.label || '').trim();
  if (!lab) return '';
  lab = lab.replace(/^CPR_/i, '').replace(/^W_/i, 'w');
  if (/^PIVOT$/i.test(lab) || lab === 'P') lab = 'pivot';
  return `at ${lab}`;
}

/**
 * Live daily CPR location vs TC/BC/Pivot.
 * Updates every poll — this is the Now focus (not weekly).
 */
function _mmmCprDailyLocPlain(ck) {
  const reg = (ck && ck.cpr_regime && typeof ck.cpr_regime === 'object') ? ck.cpr_regime : {};
  const spot = Number(ck?.spot);
  const tc = Number(reg.day_tc);
  const bc = Number(reg.day_bc);
  const pivot = Number(reg.day_pivot);
  if (!(spot > 0)) return '';
  const near = 8; // pts band around pivot / edges
  if (tc > 0 && bc > 0 && tc > bc) {
    if (spot > tc + near) return 'Above TC';
    if (spot < bc - near) return 'Below BC';
    if (pivot > 0 && Math.abs(spot - pivot) <= near) return 'At pivot';
    if (spot >= bc && spot <= tc) return 'Inside CPR';
  } else if (tc > 0 && spot > tc + near) {
    return 'Above TC';
  } else if (bc > 0 && spot < bc - near) {
    return 'Below BC';
  } else if (pivot > 0 && Math.abs(spot - pivot) <= near) {
    return 'At pivot';
  }
  return '';
}

/** Short gate from lifecycle — no phase codes / ASC jargon. */
function _mmmCprNowGate(ck, life) {
  const state = String(ck?.state || '').toUpperCase();
  if (state === 'IN_TRADE') return 'manage';
  if (life?.place_ok) {
    const side = String(life.side || ck?.candidate?.side || '').toUpperCase();
    return side === 'CE' || side === 'PE' ? `BUY ${side} ready` : 'BUY ready';
  }
  if (life?.vwap_ok === false) return 'wait VWAP';
  // Prefer intraday trigger / ema / flow fields — never week-prefixed status_line
  const why = String(
    life?.trigger || life?.ema_detail || life?.flow_detail || life?.vwap_detail
    || _mmmStripWeekCrumbs(life?.status_line || ck?.status_line || '')
  ).toLowerCase();
  if (why.includes('vwap')) return 'wait VWAP';
  if (why.includes('ema')) return 'wait EMA';
  if (why.includes('flow')) return 'wait flow';
  if (why.includes('damp') || why.includes('continuation')) return 'wait damp';
  if (state === 'NO_TRADE') return 'no trade';
  return 'wait confirm';
}

/** Active CPR/magnet level as "LABEL @ PRICE" from lifecycle (never invent). */
function _mmmActiveCprLevelText(ck) {
  const life = ck?.level_lifecycle || ck?.frozen_rulebook?.lifecycle || {};
  const active = life?.active || ck?.active || null;
  if (!active || typeof active !== 'object') return '';
  const lab = String(active.label || '').trim();
  const px = Number(active.price);
  if (!lab && !(Number.isFinite(px) && px > 0)) return '';
  if (lab && Number.isFinite(px) && px > 0) return `${lab} @ ${Math.round(px)}`;
  if (lab) return lab;
  return `L @ ${Math.round(px)}`;
}

/** Replace vague "CPR level" / "at CPR" with concrete LABEL @ PRICE when known. */
function _mmmWithActiveCprLevel(text, ck) {
  let s = String(text || '').trim();
  if (!s) return '';
  const lvl = _mmmActiveCprLevelText(ck);
  if (!lvl) {
    return s.replace(/\bat CPR level\b/gi, 'at CPR').replace(/\s+/g, ' ').trim();
  }
  s = s.replace(/\bat CPR level\b/gi, `at ${lvl}`);
  s = s.replace(/\bat CPR\b(?!\s*@)/gi, `at ${lvl}`);
  // VWAP / legacy FVG waits with no level token → append concrete level
  if (!s.includes(lvl) && !/\b@\s*\d/.test(s)) {
    if (/\bVWAP\b/i.test(s)) {
      s = s.replace(/\bat CPR\b/gi, `at ${lvl}`);
      if (!s.includes(lvl)) s = `${s} at ${lvl}`;
    } else if (/\b5m FVG\b/i.test(s)) {
      s = s.replace(/\b(need 5m FVG|wait(?:ing)? 5m FVG|5m FVG)\b/i, `VWAP agree at ${lvl}`);
    }
  }
  return s.replace(/\s+/g, ' ').trim();
}

/**
 * Full WAITING why — intraday gate only (FVG / EMA / flow / magnet).
 * Week CPR never belongs here (muted Week span already shows it).
 */
function _mmmCprWaitWhy(ck, life) {
  const state = String(ck?.state || '').toUpperCase();
  if (state === 'BUY' || state === 'IN_TRADE') return '';
  if (life?.place_ok) return '';

  const pin = (msg) => _mmmWithActiveCprLevel(msg, ck);

  const side = String(life?.side || '').toUpperCase();
  if (life?.vwap_ok === false) {
    return pin(side ? `Waiting — ${side} needs VWAP agree` : 'Waiting — needs VWAP agree');
  }

  const trig = String(life?.trigger || '').toLowerCase();
  const emaDet = String(life?.ema_detail || '').toLowerCase();
  const flowDet = String(life?.flow_detail || '').toLowerCase();
  const statusClean = _mmmStripWeekCrumbs(life?.status_line || ck?.status_line || '').toLowerCase();
  const blob = `${trig} ${emaDet} ${flowDet} ${statusClean}`;

  if (blob.includes('vwap')) return pin(side ? `Waiting — ${side} needs VWAP agree` : 'Waiting — needs VWAP agree');
  if (blob.includes('index room') || blob.includes('no_index_room') || blob.includes('40+')) {
    const nxt = life?.ticket?.next_label || life?.ticket?.target_label || life?.up_magnet?.label || life?.down_magnet?.label || 'next magnet';
    return pin(`Waiting — need 40+ index room to ${nxt}`);
  }
  if (blob.includes('premium band') || (blob.includes('prem') && blob.includes('20'))) {
    return pin('Waiting — premium band 20–25');
  }
  if (blob.includes('range at') && blob.includes('break')) {
    return pin(`Waiting — range at level, need 40+ room`);
  }
  if (blob.includes('ema')) return pin('Waiting — 15m EMA');
  if (blob.includes('flow')) return pin('Waiting — flow against');
  if (blob.includes('damp') || blob.includes('continuation')) return pin('Waiting — continuation damped');
  if (blob.includes('prefers') || blob.includes('blocks')) return pin('Waiting — bias blocks side');
  if (blob.includes('regime')) return pin('Waiting — regime blocks');

  const trigPlain = _mmmPlainWhy(_mmmStripWeekCrumbs(life?.trigger || ''));
  if (trigPlain) {
    let out = trigPlain;
    if (/^waiting\s*[—–-]/i.test(trigPlain) || /^wait\s*[—–-]/i.test(trigPlain)) {
      out = trigPlain.replace(/^wait\s*[—–-]\s*/i, 'Waiting — ');
    } else if (/^at\s+/i.test(trigPlain)) {
      out = `Waiting — ${trigPlain.replace(/^at\s+/i, 'at ')}`;
    } else {
      out = `Waiting — ${trigPlain}`;
    }
    return pin(out);
  }
  const statusPlain = _mmmPlainWhy(_mmmStripWeekCrumbs(life?.status_line || ck?.status_line || ''));
  if (statusPlain && !/^week\b/i.test(statusPlain)) {
    return pin(statusPlain.replace(/^wait\s*[—–-]\s*/i, 'Waiting — '));
  }
  const sum = _mmmPlainWhy(_mmmStripWeekCrumbs(ck?.decision_summary || ck?.reason || ''));
  if (sum) return pin(sum.replace(/^wait\s*[—–-]\s*/i, 'Waiting — '));
  if (state === 'NO_TRADE') return 'No trade — conditions not aligned';
  return pin('Waiting — confirm at level');
}

/**
 * Daily-first market state:
 * Expect = daily CPR session (static-ish)
 * Now    = daily location + active level + gate (live)
 * Week   = optional muted one-liner (not in Now)
 */
function _mmmCprMarketStateMeta(ck) {
  const reg = (ck && ck.cpr_regime && typeof ck.cpr_regime === 'object') ? ck.cpr_regime : {};
  const life = ck?.level_lifecycle || ck?.frozen_rulebook?.lifecycle || {};
  const dayBit = _mmmCprExpectDay(reg.day_width);
  const biasBit = _mmmCprExpectBias(reg.day_slope);
  const expect = (dayBit === '—' && biasBit === '—')
    ? 'Expect  —'
    : `Expect  ${dayBit}${biasBit !== '—' ? ' · ' + biasBit : ''}`;

  const locBit = _mmmCprDailyLocPlain(ck);
  const levelBit = _mmmCprActiveLevelPlain(life?.active);
  const gateBit = _mmmCprNowGate(ck, life);
  const nowParts = [locBit, levelBit, gateBit].filter(Boolean);
  const now = nowParts.length ? `Now  ${nowParts.join(' · ')}` : 'Now  —';

  const weekPlain = _mmmCprWeekLocPlain(reg.spot_vs_week);
  const week = weekPlain ? `Week  ${weekPlain}` : '';
  return { expect, now, week };
}

function _mmmNormalizeFrozenRules(ck) {
  const raw = Array.isArray(ck?.rules) ? ck.rules : [];
  const byId = {};
  raw.forEach((r) => {
    if (r && r.id) byId[String(r.id)] = r;
  });
  const ordered = _MMM_FROZEN_RULE_ORDER.map((spec) => {
    const hit = byId[spec.id];
    if (hit) {
      return {
        ...hit,
        id: spec.id,
        name: spec.plain,
        name_raw: hit.name || spec.name,
      };
    }
    return {
      id: spec.id,
      name: spec.plain,
      name_raw: spec.name,
      ok: false,
      status: 'FAIL',
      detail: 'Waiting for checklist update.',
      blocking: true,
    };
  });
  const hasFrozenIds = ordered.some((r) => byId[r.id]);
  if (hasFrozenIds) return ordered;
  if (!raw.length) return ordered;
  return raw.map((r) => ({
    ...r,
    name: _mmmRulePlainName(r),
    name_raw: r.name,
  }));
}

function _mmmRulesPanelHtml(ck) {
  const rules = _mmmNormalizeFrozenRules(ck);
  if (!rules.length) return '';
  const passed = rules.filter(r => r.ok).length;
  const total = rules.length;
  const fr = ck?.frozen_rulebook || {};
  // Full telemetry stays in chip modal title/body — not dumped under chips.
  const tipExtra = fr.detail_line ? String(fr.detail_line) : '';
  const chips = rules.map((r, i) => {
    const ok = !!r.ok;
    const name = _mmmEscapeHtml(_mmmRulePlainName(r));
    const cls = ok ? 'is-ok' : (r.blocking ? 'is-block' : 'is-fail');
    const mark = ok ? '✓' : '✗';
    const tip = _mmmEscapeHtml([r.detail || name, tipExtra].filter(Boolean).join(' · '));
    return `<button type="button" class="cockpit-rule-chip ${cls}" data-rule-idx="${i}" title="${tip}">
      <i>${mark}</i><span>${name}</span>
    </button>`;
  }).join('');
  return `
    <div class="cockpit-rules" id="cockpitRulesPanel">
      <span class="cockpit-rules-count" title="Checklist ${passed}/${total}">${passed}/${total}</span>
      <div class="cockpit-rules-chips">${chips}</div>
    </div>`;
}

function _mmmBindRuleChips(ck) {
  const panel = document.getElementById('cockpitRulesPanel');
  if (!panel) return;
  const rules = _mmmNormalizeFrozenRules(ck);
  panel.querySelectorAll('.cockpit-rule-chip').forEach(btn => {
    btn.addEventListener('click', (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const idx = Number(btn.getAttribute('data-rule-idx'));
      const rule = rules[idx];
      if (!rule) return;
      _mmmShowRulePopup(rule, ck);
    });
  });
}

function _mmmShowRulePopup(rule, ck) {
  let modal = document.getElementById('cockpitRuleModal');
  if (!modal) {
    modal = document.createElement('div');
    modal.id = 'cockpitRuleModal';
    modal.className = 'cockpit-rule-modal';
    modal.innerHTML = `
      <div class="cockpit-rule-modal-backdrop" data-close="1"></div>
      <div class="cockpit-rule-modal-card" role="dialog" aria-modal="true">
        <div class="cockpit-rule-modal-head">
          <div class="cockpit-rule-modal-title" id="cockpitRuleModalTitle"></div>
          <button type="button" class="cockpit-rule-modal-x" data-close="1" aria-label="Close">×</button>
        </div>
        <div class="cockpit-rule-modal-status" id="cockpitRuleModalStatus"></div>
        <div class="cockpit-rule-modal-body" id="cockpitRuleModalBody"></div>
        <div class="cockpit-rule-modal-foot" id="cockpitRuleModalFoot"></div>
      </div>`;
    document.body.appendChild(modal);
    modal.addEventListener('click', (e) => {
      if (e.target && e.target.getAttribute('data-close')) {
        modal.classList.remove('is-open');
      }
    });
  }
  const ok = !!rule.ok;
  const title = document.getElementById('cockpitRuleModalTitle');
  const status = document.getElementById('cockpitRuleModalStatus');
  const body = document.getElementById('cockpitRuleModalBody');
  const foot = document.getElementById('cockpitRuleModalFoot');
  if (title) title.textContent = _mmmRulePlainName(rule);
  if (status) {
    status.className = `cockpit-rule-modal-status ${ok ? 'is-ok' : 'is-fail'}`;
    status.textContent = ok
      ? 'Passed'
      : (rule.blocking ? 'Failed · blocking entry' : 'Failed');
  }
  if (body) {
    const fr = ck?.frozen_rulebook || {};
    const bits = [rule.detail || 'No extra detail.'];
    if (fr.detail_line) bits.push(fr.detail_line);
    const t15 = fr.trend_15m?.trend;
    const t1 = fr.trend_1m?.trend;
    if (t15 || t1) bits.push(`15m trend ${t15 || '—'} · 1m trend ${t1 || '—'}`);
    body.textContent = bits.filter(Boolean).join('\n');
  }
  if (foot) foot.textContent = _mmmPlainWhy(ck?.decision_summary || ck?.reason || '');
  modal.classList.add('is-open');
}

/** Compact “Now” — CPR lifecycle magnet first (weekly + FVG reject). */
function _mmmCockpitNowLine(ck) {
  const life = ck?.level_lifecycle || ck?.frozen_rulebook?.lifecycle || null;
  const reg = ck?.cpr_regime || life?.regime || null;
  if (life && (life.active || life.status_line || life.phase)) {
    const bits = [];
    const act = life.active || {};
    const lab = act.label
      ? `${act.label}@${act.price != null ? Math.round(Number(act.price)) : '—'}`
      : '';
    const weekLine = life.week_line || ck?.week_line || '';
    if (weekLine) bits.push(String(weekLine));
    else if (reg?.week_slope || reg?.spot_vs_week) {
      const ws = String(reg.week_slope || '').replace('ASCENDING', 'ASC').replace('DESCENDING', 'DESC') || '—';
      const loc = String(reg.spot_vs_week || reg.week_bias || '');
      bits.push(`Week ${ws}${loc ? ' · ' + loc : ''}`);
    }
    const phase = String(life.phase || '').toUpperCase();
    if (phase && phase !== 'IDLE') bits.push(phase.replace('_', ' '));
    else if (lab) bits.push('Watch');
    if (String(life.side || '').toUpperCase()) bits.push(String(life.side).toUpperCase());
    else if (reg?.trend_side) bits.push(`trend ${reg.trend_side}`);
    if (lab) bits.push(lab);
    if (act.tag === 'WEEKLY' || String(act.kind || '').toUpperCase() === 'WEEKLY') bits.push('WEEKLY');
    if (life.leg) bits.push(String(life.leg).replace('_', ' '));
    if (life.chase) bits.push('chase');
    if (life.vwap_ok === false) bits.push('wait VWAP');
    else if (life.fvg_reject) bits.push(`FVG ${life.fvg_reject}`);
    else if (!life.place_ok && lab) {
      const geo = life.session_geometry?.tag || life.session_geometry?.mode || '';
      bits.push(geo ? `wait VWAP · ${geo}` : 'wait VWAP');
    }
    if (!bits.length && life.status_line) bits.push(String(life.status_line));
    if (!bits.length) return '';
    const tip = life.status_line || life.trigger || bits.join(' · ');
    const cls = life.place_ok ? 'is-active' : 'is-idle';
    return `<div class="cockpit-now-row ${cls}"><span class="cockpit-now-lbl">Now</span><span title="${_mmmEscapeHtml(tip)}">${_mmmEscapeHtml(bits.join(' · '))}</span></div>`;
  }

  const prep = ck?.bubble_15m || null;
  const m1 = ck?.m1_setup || (prep && String(prep.engine || '') === 'm1_setup' ? prep : null);
  const px = ck?.pricing_ticket || null;
  const planPx = ck?.premium_plan || null;
  const engId = String(ck?.active_engine || planPx?.engine || '').toLowerCase();

  if ((engId === 'pricing_native' || engId === 'cpr_pilot') && px && (px.commentary || px.richness)) {
    const comment = _mmmPlainCommentary(px.commentary || planPx?.commentary || '');
    const bits = [];
    if (px.richness) bits.push(String(px.richness));
    if (px.expected_dp != null) bits.push(`move +${Number(px.expected_dp).toFixed(1)}`);
    if (!bits.length && comment) bits.push(comment);
    if (!bits.length) return '';
    return `<div class="cockpit-now-row"><span class="cockpit-now-lbl">Now</span><span title="${_mmmEscapeHtml(comment || bits.join(' · '))}">${_mmmEscapeHtml(bits.join(' · '))}</span></div>`;
  }

  if (!m1) return '';
  // Do not show stale locked CPR_R2 arming when lifecycle has moved on
  const lvl = m1.level || {};
  const bits = [];
  const side = String(m1.side || '').toUpperCase();
  if (side) bits.push(side);
  if (lvl.label) bits.push(`${lvl.label}@${lvl.price != null ? Math.round(Number(lvl.price)) : '—'}`);
  if (!bits.length) return '';
  return `<div class="cockpit-now-row is-idle"><span class="cockpit-now-lbl">Now</span><span>${_mmmEscapeHtml(bits.join(' · '))}</span></div>`;
}

/** Format width like reference panel: "Narrow 0.07%". */
function _mmmDeskWidthCell(row) {
  const cls = String(row?.width_class || '').trim();
  const pct = row?.width_pct;
  const n = Number(pct);
  const pctStr = Number.isFinite(n) ? `${n.toFixed(2)}%` : '';
  const title = cls
    ? cls.charAt(0) + cls.slice(1).toLowerCase()
    : '';
  if (title && pctStr) return `${title} ${pctStr}`;
  return title || pctStr || '—';
}

/** ATR phase with arrow prefix like reference panel. */
function _mmmDeskAtrCell(row) {
  const raw = String(row?.atr_phase || '').trim();
  if (!raw || raw === '—') return '—';
  const low = raw.toLowerCase();
  if (low.indexOf('contract') >= 0) return `↓ ${raw}`;
  if (low.indexOf('expand') >= 0) return `↑ ${raw}`;
  return raw;
}

/** CPR type with triangle glyph like reference panel. */
function _mmmDeskTypeCell(row) {
  const t = String(row?.type || '').trim();
  if (!t) return '—';
  const u = t.toUpperCase();
  if (u.indexOf('ASC') >= 0 || u.indexOf('HIGHER') >= 0) {
    return (u.indexOf('OL') >= 0 ? '△ ' : '▲ ') + t;
  }
  if (u.indexOf('DESC') >= 0 || u.indexOf('LOWER') >= 0) {
    return (u.indexOf('OL') >= 0 ? '▽ ' : '▼ ') + t;
  }
  return t;
}

/** Left-column CPR desk — TF as rows, metrics as columns (reference panel layout). */
function _mmmCprDeskPanel(ck) {
  const desk = ck?.cpr_desk || ck?.cpr_regime?.cpr_desk || ck?.level_lifecycle?.cpr_desk || null;
  if (!desk) {
    return `<div class="cockpit-cpr-desk is-driver is-warming">
      <div class="cockpit-desk-plan">CPR desk</div>
      <div class="cockpit-desk-foot">Warming up — retrying live feeds…</div>
    </div>`;
  }
  const plan = String(desk.game_plan || ck?.cpr_regime?.game_plan || '').trim();
  const rel = String(desk.relationship_label || desk.relationship || '').trim();
  const pb = String(desk.playbook || ck?.cpr_regime?.playbook || '').trim();
  const plain = String(desk.plain_words || ck?.cpr_regime?.plain_words || '').trim();
  const elig = desk.premium_eligibility || ck?.cpr_regime?.premium_eligibility || {};
  const d = desk.daily || {};
  const w = desk.weekly || {};
  const yes = !!elig.ok;
  const head = [plan, rel, pb].filter(Boolean).join(' · ');
  const warm = !desk.available || desk.feed_ok === false;
  const cell = (v) => _mmmEscapeHtml(v == null || v === '' ? '—' : String(v));
  const virginCell = (row, isWeekly) => {
    if (!row || (!row.type && row.read === '—')) return '—';
    if (isWeekly && (row.read === '—' || !row.type)) return row.virgin != null ? (row.virgin ? 'Yes' : 'No') : '—';
    return row.virgin ? 'Yes' : 'No';
  };
  const tfRow = (label, row, isWeekly) => (
    `<tr>`
    + `<th scope="row">${_mmmEscapeHtml(label)}</th>`
    + `<td>${cell(_mmmDeskTypeCell(row))}</td>`
    + `<td>${cell(_mmmDeskWidthCell(row))}</td>`
    + `<td>${cell(_mmmDeskAtrCell(row))}</td>`
    + `<td>${cell(virginCell(row, isWeekly))}</td>`
    + `<td>${cell(row.read)}</td>`
    + `</tr>`
  );
  const rows = [];
  rows.push(`<tr>`
    + `<th scope="col">TF</th>`
    + `<th scope="col">CPR Type</th>`
    + `<th scope="col">Width</th>`
    + `<th scope="col">ATR Phase</th>`
    + `<th scope="col">Virgin CPR</th>`
    + `<th scope="col">Read</th>`
    + `</tr>`);
  rows.push(tfRow('Daily', d, false));
  rows.push(tfRow('Weekly', w, true));
  const footShow = plain ? _mmmWithActiveCprLevel(plain, ck) : '';
  const flowSig = ck?.cpr_flow_signal || ck?.cpr_regime?.cpr_flow_signal || desk?.flow_signal || null;
  const flowHtml = _mmmCprFlowSignalBadge(flowSig);
  return `<div class="cockpit-cpr-desk is-driver${warm ? ' is-warming' : ''}">
    <div class="cockpit-desk-plan" title="${_mmmEscapeHtml(head || 'CPR desk')}">${_mmmEscapeHtml(head || 'CPR desk')}</div>
    ${flowHtml}
    <div class="cockpit-desk-table-wrap">
      <table class="cockpit-desk-table cockpit-desk-table--tf-rows" aria-label="CPR Daily Weekly desk">${rows.join('')}</table>
    </div>
    ${footShow ? `<div class="cockpit-desk-foot${yes ? ' is-yes' : ''}" title="${_mmmEscapeHtml(footShow)}">${_mmmEscapeHtml(footShow)}</div>` : ''}
  </div>`;
}

/** Advisory CPR flow signal badge (OI + futures stack/CVD) — display only. */
function _mmmCprFlowSignalBadge(sig) {
  if (!sig || !sig.available) {
    return `<div class="cpr-flow-signal is-wait" title="CPR flow signal warming — needs Data API">
      <span class="cpr-flow-side">WAIT</span>
      <span class="cpr-flow-sum">Flow signal — waiting for OI / futures book</span>
    </div>`;
  }
  const side = String(sig.side || 'WAIT').toUpperCase();
  const sideClass = side === 'CE' ? 'is-ce' : (side === 'PE' ? 'is-pe' : 'is-wait');
  const sum = String(sig.summary || `${sig.label || '—'} · ${sig.oi_action || 'Neutral'} → ${side}`);
  const tipParts = [
    sig.label && `L ${sig.label}`,
    sig.role && `role ${sig.role}`,
    sig.oi_action,
    sig.oi_local && sig.oi_local !== 'flat' ? sig.oi_local : '',
    sig.flow_tag,
    sig.vwap_side ? `VWAP ${sig.vwap_side}` : '',
    'advisory only',
  ].filter(Boolean);
  return `<div class="cpr-flow-signal ${sideClass}" title="${_mmmEscapeHtml(tipParts.join(' · '))}">
    <span class="cpr-flow-side">${_mmmEscapeHtml(side)}</span>
    <span class="cpr-flow-sum">${_mmmEscapeHtml(sum)}</span>
  </div>`;
}

/** One labeled cell inside a paired trade line. */
function _mmmCockpitTradeStackRow(label, valueHtml, tip) {
  return `<div class="cockpit-trade-cell"${tip ? ` title="${_mmmEscapeHtml(tip)}"` : ''}>`
    + `<span class="cockpit-trade-row-lbl">${_mmmEscapeHtml(label)}</span>`
    + `<span class="cockpit-trade-row-val">${valueHtml}</span>`
    + `</div>`;
}

/** Pair two cells on one row (Entry|LTP, Target|SL). */
function _mmmCockpitTradePair(leftHtml, rightHtml) {
  return `<div class="cockpit-trade-pair">${leftHtml || ''}${rightHtml || ''}</div>`;
}

/**
 * Right-column trade stack: Entry / Target / SL (and IN_TRADE rows) stacked.
 * Live LTP pricing only — never Gann square snaps.
 */
function _mmmCockpitTradeStack(ck, displayTicket, displayCand, fmt) {
  const state = String(ck?.state || '').toUpperCase();
  const pos = ck?.position || null;
  const plan = ck?.premium_plan || null;
  const eng = String(plan?.engine || ck?.active_engine || '').toLowerCase();
  const fvgLocked = !!(ck?.cpr_fvg_lock?.active || plan?.fvg_lock || eng === 'cpr_fvg_lock'
    || String(plan?.step_tag || '') === 'fvg_lock');
  const isCprPricing = eng === 'cpr_pilot' || eng === 'pricing_native' || eng === 'pricing_oracle'
    || eng === 'cpr_fvg_lock'
    || String(plan?.step_tag || '') === 'pricing' || String(plan?.step_tag || '') === 'pricing_blocked'
    || String(plan?.step_tag || '') === 'fvg_lock' || fvgLocked;

  // Open position — stacked broker rows
  if (state === 'IN_TRADE' && pos) {
    const posMode = String(pos.trade_mode || pos.mode || '').toLowerCase();
    const uiMode = (typeof tradingMode !== 'undefined' && String(tradingMode).toLowerCase() === 'live')
      ? 'live' : 'paper';
    if (posMode && posMode !== uiMode) {
      return _mmmCockpitTradeEmpty('No trade yet');
    }
    const side = String(pos.side || '').toUpperCase();
    const strikeTxt = (pos.strike != null)
      ? `${fmt(pos.strike, 0)}${side ? ' ' + side : ''}`
      : (pos.trading_symbol || '—');
    const avg = pos.avg != null ? pos.avg : pos.entry;
    const pnlCls = Number(pos.pnl) >= 0 ? '' : ' is-loss';
    const lines = [];
    lines.push(_mmmCockpitTradePair(
      _mmmCockpitTradeStackRow('Entry', avg != null ? `₹${fmt(avg, 1)}` : '—'),
      _mmmCockpitTradeStackRow('LTP', pos.mark != null ? `₹${fmt(pos.mark, 1)}` : '—'),
    ));
    lines.push(_mmmCockpitTradePair(
      _mmmCockpitTradeStackRow('Target', (pos.target != null && Number(pos.target) > 0) ? `₹${fmt(pos.target, 1)}` : '—'),
      _mmmCockpitTradeStackRow('SL', (pos.sl != null && Number(pos.sl) > 0) ? `₹${fmt(pos.sl, 1)}` : '—'),
    ));
    if (pos.qty != null || pos.pnl != null) {
      const pnlHtml = pos.pnl != null
        ? `<em class="${Number(pos.pnl) >= 0 ? 'pnl-up' : 'pnl-down'}">${Number(pos.pnl) >= 0 ? '+' : ''}₹${fmt(pos.pnl, 1)}</em>`
        : '—';
      lines.push(_mmmCockpitTradePair(
        _mmmCockpitTradeStackRow('Qty', pos.qty != null ? String(pos.qty) : '—'),
        _mmmCockpitTradeStackRow('P&L', pnlHtml),
      ));
    }
    return `<div class="cockpit-trade-stack${pnlCls}">`
      + `<div class="cockpit-trade-stack-head"><span class="cockpit-now-lbl">Trade</span>`
      + `<b>${_mmmEscapeHtml(String(strikeTxt).trim())}</b></div>`
      + lines.join('')
      + `</div>`;
  }

  if (plan && !isCprPricing) return _mmmCockpitTradeEmpty('No trade plan');
  if (eng === 'gann_square') return _mmmCockpitTradeEmpty('No trade plan');
  if (!plan && !displayTicket && !displayCand) return _mmmCockpitTradeEmpty('No trade yet');

  const lockMeta = ck?.cpr_fvg_lock || null;
  const lockedSrc = fvgLocked ? (lockMeta?.active ? lockMeta : null) : null;
  const entry = (lockedSrc?.entry != null ? lockedSrc.entry : null)
    ?? (displayTicket?.entry != null ? displayTicket.entry : null)
    ?? (plan?.entry != null ? plan.entry : null);
  const target = (lockedSrc?.target != null ? lockedSrc.target : null)
    ?? (displayTicket?.target != null ? displayTicket.target : null)
    ?? plan?.target;
  const sl = (lockedSrc?.sl != null ? lockedSrc.sl : null)
    ?? (displayTicket?.sl != null ? displayTicket.sl : null)
    ?? plan?.sl;
  const ltp = plan?.ltp != null ? plan.ltp : displayCand?.premium;
  const strike = (lockedSrc?.strike != null ? lockedSrc.strike : null)
    ?? (plan?.strike != null ? plan.strike : null)
    ?? (displayCand?.strike != null ? displayCand.strike : null);
  const side = String(plan?.side || lockedSrc?.side || displayCand?.side || '').toUpperCase();
  if (strike == null && entry == null && target == null && ltp == null) {
    return _mmmCockpitTradeEmpty('No trade yet');
  }
  const strikeTxt = strike != null ? `${fmt(strike, 0)}${side ? ' ' + side : ''}` : '—';
  const blocked = !fvgLocked && plan && (
    String(plan.step_tag || '') === 'pricing_blocked'
    || (plan.blocks_entry || plan.ok === false)
  );
  if (blocked && (entry == null || target == null)) {
    const alert = (plan.alerts && plan.alerts[0]) ? String(plan.alerts[0]) : 'awaiting quote';
    return `<div class="cockpit-trade-stack is-warn">`
      + `<div class="cockpit-trade-stack-head"><span class="cockpit-now-lbl">Trade</span>`
      + `<b>${_mmmEscapeHtml(strikeTxt)}</b></div>`
      + _mmmCockpitTradeStackRow('Status', _mmmEscapeHtml(alert), alert)
      + `</div>`;
  }
  const showEntry = entry != null ? entry : ltp;
  const lockCls = fvgLocked ? ' is-locked' : '';
  const headBits = [`<b>${_mmmEscapeHtml(strikeTxt)}</b>`];
  if (fvgLocked) headBits.push('<span class="cockpit-trade-lock">LOCKED</span>');
  if (showEntry == null && target == null && sl == null && ltp == null) {
    return _mmmCockpitTradeEmpty('No trade yet');
  }
  const entryCell = _mmmCockpitTradeStackRow('Entry', showEntry != null ? `₹${fmt(showEntry, 1)}` : '—');
  const ltpCell = _mmmCockpitTradeStackRow('LTP', ltp != null ? `₹${fmt(ltp, 1)}` : '—');
  const tgtCell = _mmmCockpitTradeStackRow('Target', target != null ? `₹${fmt(target, 1)}` : '—');
  const slCell = _mmmCockpitTradeStackRow('SL', sl != null ? `₹${fmt(sl, 1)}` : '—');
  return `<div class="cockpit-trade-stack${lockCls}">`
    + `<div class="cockpit-trade-stack-head"><span class="cockpit-now-lbl">Trade</span>${headBits.join(' ')}</div>`
    + _mmmCockpitTradePair(entryCell, ltpCell)
    + _mmmCockpitTradePair(tgtCell, slCell)
    + `</div>`;
}

/** @deprecated Prefer _mmmCockpitTradeStack — thin wrapper for any leftover callers. */
function _mmmCockpitTradeLine(ck, displayTicket, displayCand, fmt) {
  return _mmmCockpitTradeStack(ck, displayTicket, displayCand, fmt);
}

function _mmmCockpitTradeEmpty(msg) {
  return `<div class="cockpit-trade-stack is-empty">`
    + `<div class="cockpit-trade-stack-head"><span class="cockpit-now-lbl">Trade</span></div>`
    + _mmmCockpitTradeStackRow('Status', _mmmEscapeHtml(msg || '—'))
    + `</div>`;
}

/** @deprecated Use _mmmCockpitNowLine + _mmmCockpitTradeLine — kept for any leftover callers. */
function _mmmBubblePlanHtml(ck) {
  return `<div class="cockpit-bubble-plan">${_mmmCockpitNowLine(ck)}</div>`;
}

function _mmmRenderObStrip(blocks, decision = null, liveSignal = null) {
  const strip = document.getElementById('tradeSetupPanel') || document.getElementById('mmmObStrip');
  if (!strip) return;
  const fmt = _mmmFmtNum;
  const sig = liveSignal || _mmmLiveSignal || null;

  if (!sig || sig.available === false) {
    const emptyMsg = (sig?.reason === 'orchestrator_error' || sig?.reason === 'retrying')
      ? 'Refreshing signal…'
      : 'No signal yet — waiting for data.';
    strip.innerHTML = `<div class="mmm-ob-strip-empty">${emptyMsg}</div>`;
    _mmmObStripSignalKey = '';
    return;
  }

  // Fallback: build minimal cockpit if backend packet lacks it
  let ck = sig.cockpit || null;
  if (!ck || !ck.state) {
    const timing = String(sig.timing || 'WAIT').toUpperCase();
    const best = sig.best || null;
    const openPos = sig.open_position || null;
    let state = 'WAITING';
    if (openPos) state = 'IN_TRADE';
    else if (timing === 'ENTER') state = 'BUY';
    else if (timing === 'ABORT' || String(sig.cpr_stage || '').toUpperCase() === 'NO_TRADE') state = 'NO_TRADE';
    ck = {
      state,
      title: state.replace('_', ' '),
      bias: (best && best.side === 'CE') ? 'BULLISH' : (best && best.side === 'PE') ? 'BEARISH' : 'NEUTRAL',
      candidate: best ? { strike: best.strike, side: best.side, premium: best.premium } : null,
      setup_score: best && best.score != null ? Math.round(Number(best.score)) : null,
      confidence_pct: null,
      trigger: sig.action || 'Waiting for confirmation',
      reason: sig.context || '',
      ticket: null,
      position: openPos ? {
        id: openPos.id, strike: openPos.strike, side: openPos.option_type || openPos.side,
        entry: openPos.entry_ltp, avg: openPos.entry_ltp, mark: openPos.current_ltp,
        pnl: openPos.pnl != null ? openPos.pnl : null, pnl_pts: null,
        sl: openPos.sl, target: openPos.target,
        qty: openPos.qty != null ? openPos.qty : openPos.lot_size,
        status: 'Open',
        trade_mode: openPos.trade_mode || openPos.mode,
      } : null,
      spot: null,
      bar_tf: '1M',
      clock: '',
      symbol: sig.symbol || _mmmSym,
      feed: sig.feed || 'LIVE',
      market_state: String(sig.cpr_stage || '').replace(/_/g, ' '),
    };
  }

  let state = String(ck.state || 'WAITING').toUpperCase();
  const feed = String(ck.feed || sig.feed || _mmmLiveSignalFeed || 'LIVE').toUpperCase();
  const sym = String(ck.symbol || sig.symbol || _mmmSym || '').toUpperCase();
  const spot = ck.spot != null ? ck.spot : (_mmmSpotPrice || null);
  const clock = ck.clock || '';
  // Drop IN_TRADE if cockpit position is from the other book (paper vs live)
  const uiMode = (typeof tradingMode !== 'undefined' && String(tradingMode).toLowerCase() === 'live')
    ? 'live' : 'paper';
  const posMode = String(ck.position?.trade_mode || ck.position?.mode || '').toLowerCase();
  if (state === 'IN_TRADE' && posMode && posMode !== uiMode) {
    state = 'WAITING';
    ck = { ...ck, state: 'WAITING', position: null };
  }
  const barTf = ck.bar_tf || '1M';
  const cand = ck.candidate || null;
  const ticket = ck.ticket || null;
  const pos = ck.position || null;
  const candSide = String(cand?.side || ck.premium_plan?.side || 'CE').toUpperCase();
  const lots = _mmmGetLotQuantity(candSide === 'PE' ? 'PE' : 'CE');
  const lotSize = Number(ticket?.lot_size || (sym === 'SENSEX' ? 20 : sym === 'BANKNIFTY' ? 15 : 65));
  const qtyDisplay = (ticket && ticket.recommended_lots != null)
    ? lots * lotSize
    : lots * lotSize;

  const signalKey = [
    state, feed, sym, clock, ck.title, ck.bias, ck.trigger, ck.reason,
    ck.setup_score, ck.confidence_pct, ck.decision_summary, ck.rules_passed, ck.rules_total,
    (ck.rules || []).map(r => `${r.id}:${r.ok ? 1 : 0}:${r.name || ''}`).join(','),
    ck.frozen_rulebook?.detail_line, ck.frozen_rulebook?.place_ok,
    ck.frozen_rulebook?.path, ck.frozen_rulebook?.trend_15m?.trend, ck.frozen_rulebook?.trend_1m?.trend,
    ck.frozen_rulebook?.ema5, ck.frozen_rulebook?.ema12, ck.frozen_rulebook?.ema_gap, ck.frozen_rulebook?.target_level,
    cand?.strike, cand?.side, cand?.premium,
    ticket?.entry, ticket?.target, ticket?.sl, qtyDisplay,
    pos?.entry, pos?.mark, pos?.pnl, pos?.status, pos?.id,
    ck.position_advice?.action, ck.position_advice?.line || ck.position_advice?.label,
    ck.funds?.shortfall, ck.funds?.amount_needed, ck.funds?.ok,
    sig?.funds?.shortfall, sig?.auto_entry?.reason,
    ck.bubble?.status, ck.bubble?.room_pts, ck.bubble?.need_pts, ck.bubble?.mins_left,
    ck.bubble_15m?.status, ck.bubble_15m?.mode, ck.bubble_15m?.side, ck.bubble_15m?.allow_1m_entry,
    ck.m1_setup?.bubble_state, ck.m1_setup?.side, ck.m1_setup?.score, ck.m1_setup?.commentary,
    ck.m1_setup?.range_lo, ck.m1_setup?.range_hi, ck.m1_setup?.allow_1m_entry,
    ck.premium_plan?.strike, ck.premium_plan?.entry, ck.premium_plan?.target, ck.premium_plan?.sl,
    ck.premium_plan?.engine, ck.premium_plan?.richness, ck.pricing_ticket?.expected_dp,
    ck.pricing_ticket?.richness, (ck.pricing_alerts || []).join(','),
    ck.active_engine, sig?.active_engine,
    ck.cpr_regime?.day_width, ck.cpr_regime?.day_slope,
    ck.cpr_regime?.day_tc, ck.cpr_regime?.day_bc, ck.cpr_regime?.day_pivot,
    ck.cpr_regime?.spot_vs_week,
    ck.level_lifecycle?.active?.label, ck.level_lifecycle?.place_ok,
    ck.spot,
  ].join('|');
  if (signalKey === _mmmObStripSignalKey && strip.querySelector('.cockpit')) return;
  _mmmObStripSignalKey = signalKey;

  // Keep header dropdown in sync with the engine that stamped this packet
  const liveEng = String(ck.active_engine || sig.active_engine || '').trim();
  if (liveEng) _syncSetupEngineSelect(liveEng);

  const stateCls = state === 'BUY' ? 'is-buy'
    : state === 'ARMED' ? 'is-armed'
    : state === 'NO_TRADE' ? 'is-notrade'
    : state === 'IN_TRADE' ? 'is-intrade'
    : 'is-waiting';
  const side = String(cand?.side || pos?.side || '').toUpperCase();
  const sideCls = side === 'CE' ? 'side-ce' : side === 'PE' ? 'side-pe' : 'side-none';
  // Same rules panel for every state
  const rulesHtml = _mmmRulesPanelHtml(ck) || '<div class="cockpit-rules is-empty"></div>';

  const engBadge = '<span class="cockpit-engine-badge is-pricing">CPR</span>';
  const modeBadge = (typeof tradingMode !== 'undefined' && String(tradingMode).toLowerCase() === 'live')
    ? '<span class="cockpit-mode-badge is-live">LIVE</span>'
    : '<span class="cockpit-mode-badge is-paper">PAPER</span>';
  const header = `
    <div class="cockpit-header">
      <div class="cockpit-header-left">
        <span class="cockpit-sym">${sym || '—'}</span>
        <span class="cockpit-spot">${spot != null ? fmt(spot, 0) : '—'}</span>
        <span class="cockpit-sep">│</span>
        <span class="cockpit-tf">${barTf}</span>
        ${clock ? `<span class="cockpit-sep">│</span><span class="cockpit-clock">${clock}</span>` : ''}
        <span class="cockpit-sep">│</span>${engBadge}
        <span class="cockpit-sep">│</span>${modeBadge}
      </div>
      <div class="cockpit-header-right">
        ${state === 'BUY' ? '<span class="cockpit-signal-badge">BUY</span>' : ''}
        <span class="cockpit-feed cockpit-feed-${feed === 'STALE' ? 'stale' : 'live'}">${feed}</span>
      </div>
    </div>`;

  const fundsEntry = ticket?.entry != null ? ticket.entry : (cand?.premium != null ? cand.premium : null);
  const fundsHtml = _mmmCockpitFundsHtml(ck, sig, fundsEntry, qtyDisplay);
  const plan = ck.premium_plan || null;
  const planEng = String(plan?.engine || ck.active_engine || '').toLowerCase();
  const fvgLocked = !!(ck?.cpr_fvg_lock?.active || plan?.fvg_lock || planEng === 'cpr_fvg_lock'
    || String(plan?.step_tag || '') === 'fvg_lock');
  const planIsPricing = (
    planEng === 'pricing_native' || planEng === 'cpr_pilot' || planEng === 'pricing_oracle'
    || planEng === 'cpr_fvg_lock' || fvgLocked
  ) && (
    String(plan?.step_tag || '') === 'pricing'
    || String(plan?.step_tag || '') === 'fvg_lock'
    || String(plan?.step_tag || '') === ''
  )
    && plan?.ok !== false
    && (fvgLocked || !plan?.blocks_entry)
    && plan?.entry != null;
  const displayCand = cand || (
    plan && (plan.strike != null || plan.entry != null)
      ? { strike: plan.strike, side: plan.side, premium: plan.ltp != null ? plan.ltp : plan.entry }
      : null
  );
  let displayTicket = null;
  const lockMeta = ck?.cpr_fvg_lock?.active ? ck.cpr_fvg_lock : null;
  if (fvgLocked && (lockMeta || plan) && ((lockMeta?.entry ?? plan?.entry) != null)) {
    displayTicket = {
      ...(ticket || {}),
      entry: lockMeta?.entry ?? plan.entry,
      target: lockMeta?.target ?? plan.target,
      t1: plan?.t1,
      sl: lockMeta?.sl ?? plan.sl,
      lot_size: ticket?.lot_size,
      recommended_lots: ticket?.recommended_lots || 1,
      rr: plan?.rr != null ? plan.rr : ticket?.rr,
      fvg_lock: true,
      engine: 'cpr_fvg_lock',
    };
  } else if (planIsPricing && plan && (plan.entry != null || plan.target != null)) {
    displayTicket = {
      ...(ticket || {}),
      entry: plan.entry,
      target: plan.target,
      t1: plan.t1,
      sl: plan.sl,
      lot_size: ticket?.lot_size,
      recommended_lots: ticket?.recommended_lots || 1,
      rr: plan.rr != null ? plan.rr : ticket?.rr,
    };
  } else if (ticket) {
    displayTicket = { ...ticket };
  } else if (plan && (plan.entry != null || plan.target != null)) {
    displayTicket = {
      entry: plan.entry,
      target: plan.target,
      sl: plan.sl,
      recommended_lots: 1,
      rr: plan.rr != null ? plan.rr : null,
    };
  }

  // WAITING why = intraday gate only — never week CPR location.
  const lifeForWhy = ck.level_lifecycle || ck.frozen_rulebook?.lifecycle || {};
  const lifeTrig = lifeForWhy.trigger || ck.trigger || '';
  const lifeStatus = ck.status_line || lifeForWhy.status_line || '';
  let whyRaw = '';
  if (state === 'WAITING' || state === 'ARMED' || state === 'NO_TRADE') {
    whyRaw = _mmmCprWaitWhy(ck, lifeForWhy)
      || _mmmPlainWhy(_mmmStripWeekCrumbs(lifeTrig))
      || _mmmPlainWhy(_mmmStripWeekCrumbs(ck.decision_summary || ck.reason || ''))
      || (state === 'NO_TRADE' ? 'No trade — conditions not aligned' : 'Waiting — confirm at level');
  } else {
    whyRaw = _mmmPlainWhy(_mmmStripWeekCrumbs(lifeStatus || lifeTrig || ck.decision_summary || ck.reason || ''))
      || lifeTrig || ck.reason || '';
  }
  // Normalize legacy FVG wait copy → VWAP; pin concrete CPR LABEL @ PRICE
  let whyPlain = _mmmPlainWhy(whyRaw) || _mmmScrubFvgWait(whyRaw);
  whyPlain = _mmmWithActiveCprLevel(whyPlain, ck);
  const stateTitle = _mmmEscapeHtml(_mmmPlainStateTitle(state, ck, displayCand, fmt));

  // Compact Expect/Now only (week muted into title tip — desk table is the driver)
  const ms = _mmmCprMarketStateMeta({ ...ck, spot: spot != null ? spot : ck.spot });
  const locTip = [ms.expect, ms.now].filter(Boolean).join(' · ');
  const deskHtml = _mmmCprDeskPanel(ck);

  // Equal columns: left desk driver · right Trade + Rules + funds (bottom)
  const tradeStack = _mmmCockpitTradeStack(ck, displayTicket, displayCand, fmt);
  const fundsBlock = fundsHtml
    ? `<div class="cockpit-funds-slot">${fundsHtml}</div>`
    : '';

  const bodyCls = state === 'BUY' ? 'cockpit-buy'
    : state === 'ARMED' ? 'cockpit-armed'
    : state === 'IN_TRADE' ? 'cockpit-intrade'
    : state === 'NO_TRADE' ? 'cockpit-notrade'
    : 'cockpit-waiting';

  strip.innerHTML = `<div class="cockpit signal-strip-wrap ${stateCls} ${sideCls} has-rules">
    ${header}
    <div class="cockpit-body ${bodyCls}">
      <div class="cockpit-col cockpit-col-msg">
        ${deskHtml}
        <div class="cockpit-status-chip" title="${_mmmEscapeHtml(locTip || whyPlain)}">
          <span class="cockpit-state-title">${stateTitle}</span>
          <span class="cockpit-why">${_mmmEscapeHtml(whyPlain)}</span>
        </div>
      </div>
      <div class="cockpit-col cockpit-col-trade">
        ${tradeStack}
        ${rulesHtml}
        ${fundsBlock}
      </div>
    </div>
  </div>`;
  _mmmBindRuleChips(ck);
  _mmmSyncTradeTargetLines();
}

function _mmmDrawOrderBlocks(blocks, decision = null) {
  _mmmClearOrderBlockLines();
  const dec = decision || _mmmObDecision;
  if (!_mmmObVisible || !_mmmCandleSeries) {
    _mmmRenderObStrip(blocks, dec, _mmmLiveSignal);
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
  _mmmRenderObStrip(blocks, dec, _mmmLiveSignal);
}

function _mmmClearIntelLines() {
  (_mmmIntelLines || []).forEach(item => {
    const series = item?.series || _mmmCandleSeries;
    const line = item?.line || item;
    try { series?.removePriceLine(line); } catch (e) {}
  });
  _mmmIntelLines = [];
}

function _mmmDrawIndexIntelligence(overlays, decision = null) {
  _mmmClearIntelLines();
  overlays = overlays || _mmmChartOverlays;
  // Prefer live_signal A-Zone geometry when overlay payload is thin/stale
  const liveAz = (_mmmLiveSignal && typeof _mmmLiveSignal.a_zone === 'object')
    ? _mmmLiveSignal.a_zone
    : null;
  if (liveAz && liveAz.active_zone) {
    const prev = (overlays && overlays.a_zone) || {};
    overlays = Object.assign({}, overlays || {}, {
      a_zone: Object.assign({}, prev, {
        active_zone: prev.active_zone || liveAz.active_zone,
        zones: prev.zones || (liveAz.ladder && liveAz.ladder.zones) || liveAz.zones,
        stack: prev.stack || (liveAz.ladder && liveAz.ladder.stack) || liveAz.stack,
        lines: prev.lines || liveAz.chart_lines || [],
      }),
    });
  }
  if (!_mmmCandleSeries || !overlays) {
    _mmmClearFlowLines();
    try { _mmmCandleSeries?.setMarkers([]); } catch (e) {}
    return;
  }

  // Index overlays: BE + A-Zone only (always on)
  {
    const beUp = Number(overlays.breakeven?.upper || 0);
    const beDn = Number(overlays.breakeven?.lower || 0);
    [beUp, beDn].forEach((px, i) => {
      if (!(px > 0)) return;
      try {
        _mmmCreateTrackedPriceLine(_mmmCandleSeries, _mmmIntelLines, {
          price: px,
          color: i === 0 ? 'rgba(251, 146, 60, 0.85)' : 'rgba(251, 191, 36, 0.75)',
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: true,
          title: i === 0 ? 'BE↑' : 'BE↓',
        });
      } catch (e) {}
    });
  }

  // A-Zone ladder: ALWAYS paint both active edges (AZ↓ + AZ↑) from active_zone.
  {
    const az = overlays.a_zone || {};
    const azLines = Array.isArray(az.lines) ? az.lines : [];
    const azZones = (Array.isArray(az.zones) && az.zones.length)
      ? az.zones
      : (Array.isArray(az.stack) ? az.stack : []);
    const activeLo = Number(az.active_zone?.low);
    const activeHi = Number(az.active_zone?.high);
    const seenPx = new Set();
    const pxKey = (n) => Math.round(Number(n) * 100) / 100;
    const drawAzLine = (px, title, isActive) => {
      const n = Number(px);
      if (!(n > 0)) return;
      const key = pxKey(n);
      if (seenPx.has(key)) return;
      seenPx.add(key);
      try {
        _mmmCreateTrackedPriceLine(_mmmCandleSeries, _mmmIntelLines, {
          price: n,
          color: isActive ? '#38bdf8' : '#64748b',
          lineWidth: isActive ? 2 : 1,
          lineStyle: 2,
          axisLabelVisible: !!isActive,
          title: String(title || 'AZ').slice(0, 10),
        });
      } catch (e) {}
    };

    if (activeLo > 0 && activeHi > activeLo) {
      drawAzLine(activeLo, 'AZ↓', true);
      drawAzLine(activeHi, 'AZ↑', true);
    }

    if (azZones.length) {
      azZones.forEach((z) => {
        drawAzLine(z?.low, 'AZ', false);
        drawAzLine(z?.high, 'AZ', false);
      });
    } else {
      azLines.forEach((row) => {
        const title = String(row?.title || 'AZ');
        if (title === 'AZ↓' || title === 'AZ↑') return;
        drawAzLine(row?.price, title, false);
      });
    }
  }

  // Clear leftover MSS / Flow / auto T1-T2 overlays (Target is click-to-set like SL)
  try { _mmmCandleSeries.setMarkers([]); } catch (e) {}
  _mmmClearFlowLines();
  (_mmmPremGannLines || []).forEach(item => {
    try { item.series?.removePriceLine(item.line); } catch (e) {}
  });
  _mmmPremGannLines = [];
}

function _mmmClearFlowLines() {
  (_mmmFlowIndexLines || []).forEach(item => {
    try { (item.series || _mmmCandleSeries)?.removePriceLine(item.line); } catch (e) {}
  });
  (_mmmFlowCeLines || []).forEach(item => {
    try { (item.series || _mmmCeSeries)?.removePriceLine(item.line); } catch (e) {}
  });
  (_mmmFlowPeLines || []).forEach(item => {
    try { (item.series || _mmmPeSeries)?.removePriceLine(item.line); } catch (e) {}
  });
  _mmmFlowIndexLines = [];
  _mmmFlowCeLines = [];
  _mmmFlowPeLines = [];
}

function _mmmFlowLineKey(options = {}) {
  const price = Number(options.price || 0);
  const keyPrice = Number.isFinite(price) ? price.toFixed(2) : '0.00';
  return `${options.__flowSource || 'flow'}|${options.__flowSide || ''}|${options.title || ''}|${keyPrice}`;
}

function _mmmSyncFlowLines(series, collection, desiredOptions = []) {
  if (!series || !collection) return [];
  const existing = new Map();
  (collection || []).forEach(item => {
    const key = item?.flowKey || _mmmFlowLineKey(item?.options || {});
    if (key) existing.set(key, item);
  });

  const next = [];
  (desiredOptions || []).forEach(options => {
    const key = _mmmFlowLineKey(options);
    const tracked = existing.get(key);
    if (tracked) {
      next.push({ ...tracked, flowKey: key });
      existing.delete(key);
      return;
    }
    const created = { series, options: { ...options }, flowKey: key };
    try {
      created.line = series.createPriceLine(_mmmBuildPriceLineOptions(options, series));
      next.push(created);
    } catch (e) {}
  });

  existing.forEach(item => {
    try { (item.series || series)?.removePriceLine(item.line); } catch (e) {}
  });
  return next;
}

function _mmmFlowColor(hex, intensity, alphaBase) {
  const a = Math.max(0.28, Math.min(0.85, (alphaBase || 0.35) + 0.5 * Number(intensity || 0)));
  // hex #rrggbb → rgba
  const n = String(hex || '#f59e0b').replace('#', '');
  const r = parseInt(n.slice(0, 2), 16);
  const g = parseInt(n.slice(2, 4), 16);
  const b = parseInt(n.slice(4, 6), 16);
  return `rgba(${r},${g},${b},${a})`;
}

function _mmmIndexWallSide(row, spot = 0) {
  const side = String(row?.side || '').toLowerCase();
  const wall = String(row?.wall || '').toLowerCase();
  const px = Number(row?.price || 0);
  if (side === 'bid' || wall === 'bid_wall' || wall === 'pe_wall') return 'below';
  if (side === 'ask' || wall === 'ask_wall' || wall === 'ce_wall') return 'above';
  if (spot > 0 && px > 0) return px >= spot ? 'above' : 'below';
  return '';
}

function _mmmWallDistanceScore(price, spot) {
  const px = Number(price || 0);
  if (!(px > 0) || !(spot > 0)) return 0;
  return Math.abs(px - spot);
}

function _mmmNormalizeIndexWallRow(row, fallbackSource = 'oi') {
  if (!row) return null;
  const px = Number(row.price || 0);
  if (!(px > 0)) return null;
  return {
    ...row,
    price: px,
    source: String(row.source || fallbackSource),
    intensity: Number(row.intensity || 0),
  };
}

function _mmmPickMainIndexWalls(overlays, flow) {
  const spot = Number(_mmmSpotPrice || 0);
  const symbol = String(_mmmSym || '').toUpperCase();
  const dedupeGap = symbol === 'NIFTY' ? 8 : 15;
  const beLevels = [
    Number(overlays?.breakeven?.upper || 0),
    Number(overlays?.breakeven?.lower || 0),
  ].filter(px => px > 0);
  const out = [];
  const seen = [];
  const tryAdd = (row) => {
    const normalized = _mmmNormalizeIndexWallRow(row, row?.source || 'oi');
    if (!normalized) return;
    if (seen.some(px => Math.abs(px - normalized.price) <= dedupeGap)) return;
    if (beLevels.some(px => Math.abs(px - normalized.price) <= dedupeGap)) return;
    seen.push(normalized.price);
    out.push(normalized);
  };
  const scoreRow = (row) => {
    const intensity = Number(row?.intensity || 0);
    const dist = _mmmWallDistanceScore(row?.price, spot);
    const proximityBoost = spot > 0 ? Math.max(0, 1 - (dist / 400)) : 0;
    const sourceBoost = String(row?.source || '') === 'fut_book' ? 0.08 : 0;
    return intensity + proximityBoost + sourceBoost;
  };
  const pickBy = (rows, wantSide) => {
    const filtered = (rows || []).filter(row => _mmmIndexWallSide(row, spot) === wantSide);
    filtered.sort((a, b) => scoreRow(b) - scoreRow(a));
    return filtered[0] || null;
  };

  const futRows = ((overlays && overlays.index_liquidity) || flow?.index_liquidity || [])
    .map(row => _mmmNormalizeIndexWallRow(row, 'fut_book'))
    .filter(row => row && row.source === 'fut_book');
  const oiRows = ((flow && flow.oi_liquidity) || [])
    .map(row => _mmmNormalizeIndexWallRow(row, 'oi'))
    .filter(Boolean);

  ['above', 'below'].forEach(side => {
    tryAdd(pickBy(futRows, side));
    tryAdd(pickBy(oiRows, side));
  });

  return out;
}

function _mmmDrawFlowBookLines(series, collection, clusters, largeOrders) {
  if (!series) return;
  (clusters || []).forEach(row => {
    const px = Number(row.price);
    if (!(px > 0)) return;
    const isBid = String(row.side || '') === 'bid';
    try {
      _mmmCreateTrackedPriceLine(series, collection, {
        price: px,
        color: _mmmFlowColor(isBid ? '#22c55e' : '#ef4444', row.intensity, 0.4),
        lineWidth: Number(row.intensity || 0) >= 0.75 ? 2 : 1,
        lineStyle: 2,
        axisLabelVisible: true,
        title: isBid ? 'BID LIQ' : 'ASK LIQ',
      });
    } catch (e) {}
  });
  (largeOrders || []).slice(0, 3).forEach(row => {
    const px = Number(row.price);
    if (!(px > 0)) return;
    const isBid = String(row.side || '') === 'bid';
    try {
      _mmmCreateTrackedPriceLine(series, collection, {
        price: px,
        color: isBid ? '#4ade80' : '#f87171',
        lineWidth: 2,
        lineStyle: 0,
        axisLabelVisible: true,
        title: isBid ? 'BIG BID' : 'BIG ASK',
      });
    } catch (e) {}
  });
}

function _mmmDrawFlowOverlays(overlays, decision = null) {
  if (!_mmmOverlayOn('mmmTogFlow')) {
    // Still clear any leftover index walls if Flow was just turned off
    if (_mmmCandleSeries) {
      _mmmFlowIndexLines = _mmmSyncFlowLines(_mmmCandleSeries, _mmmFlowIndexLines, []);
    }
    return;
  }
  const flow = (overlays && overlays.order_flow) || _mmmOrderFlow || (decision && decision.order_flow) || {};
  // Index chart: never draw green/red fut LIQ / OI walls — noise, not actionable.
  if (_mmmCandleSeries) {
    _mmmFlowIndexLines = _mmmSyncFlowLines(_mmmCandleSeries, _mmmFlowIndexLines, []);
  }
  const visibleCeStrike = Number(_mmmResolvedOptionStrike('ce') || 0);
  const visiblePeStrike = Number(_mmmResolvedOptionStrike('pe') || 0);
  const flowCeStrike = Number(flow.ce_strike || 0);
  const flowPeStrike = Number(flow.pe_strike || 0);
  const canDrawCeFlow = !!(_mmmCeSeries && flowCeStrike > 0 && visibleCeStrike > 0 && flowCeStrike === visibleCeStrike);
  const canDrawPeFlow = !!(_mmmPeSeries && flowPeStrike > 0 && visiblePeStrike > 0 && flowPeStrike === visiblePeStrike);

  if (canDrawCeFlow) {
    const desiredCeLines = [];
    ((overlays && overlays.ce_liquidity) || flow.ce_liquidity || []).forEach(row => {
      const px = Number(row.price);
      if (!(px > 0)) return;
      const isBid = String(row.side || '') === 'bid';
      desiredCeLines.push({
        price: px,
        color: _mmmFlowColor(isBid ? '#22c55e' : '#ef4444', row.intensity, 0.4),
        lineWidth: Number(row.intensity || 0) >= 0.75 ? 2 : 1,
        lineStyle: 2,
        axisLabelVisible: true,
        title: isBid ? 'BID LIQ' : 'ASK LIQ',
        __flowSource: 'ce_book',
        __flowSide: String(row.side || ''),
      });
    });
    (((overlays && overlays.ce_large) || flow.ce_large || []).slice(0, 3)).forEach(row => {
      const px = Number(row.price);
      if (!(px > 0)) return;
      const isBid = String(row.side || '') === 'bid';
      desiredCeLines.push({
        price: px,
        color: isBid ? '#4ade80' : '#f87171',
        lineWidth: 2,
        lineStyle: 0,
        axisLabelVisible: true,
        title: isBid ? 'BIG BID' : 'BIG ASK',
        __flowSource: 'ce_large',
        __flowSide: String(row.side || ''),
      });
    });
    _mmmFlowCeLines = _mmmSyncFlowLines(_mmmCeSeries, _mmmFlowCeLines, desiredCeLines);
  } else {
    _mmmFlowCeLines = _mmmSyncFlowLines(_mmmCeSeries, _mmmFlowCeLines, []);
  }

  if (canDrawPeFlow) {
    const desiredPeLines = [];
    ((overlays && overlays.pe_liquidity) || flow.pe_liquidity || []).forEach(row => {
      const px = Number(row.price);
      if (!(px > 0)) return;
      const isBid = String(row.side || '') === 'bid';
      desiredPeLines.push({
        price: px,
        color: _mmmFlowColor(isBid ? '#22c55e' : '#ef4444', row.intensity, 0.4),
        lineWidth: Number(row.intensity || 0) >= 0.75 ? 2 : 1,
        lineStyle: 2,
        axisLabelVisible: true,
        title: isBid ? 'BID LIQ' : 'ASK LIQ',
        __flowSource: 'pe_book',
        __flowSide: String(row.side || ''),
      });
    });
    (((overlays && overlays.pe_large) || flow.pe_large || []).slice(0, 3)).forEach(row => {
      const px = Number(row.price);
      if (!(px > 0)) return;
      const isBid = String(row.side || '') === 'bid';
      desiredPeLines.push({
        price: px,
        color: isBid ? '#4ade80' : '#f87171',
        lineWidth: 2,
        lineStyle: 0,
        axisLabelVisible: true,
        title: isBid ? 'BIG BID' : 'BIG ASK',
        __flowSource: 'pe_large',
        __flowSide: String(row.side || ''),
      });
    });
    _mmmFlowPeLines = _mmmSyncFlowLines(_mmmPeSeries, _mmmFlowPeLines, desiredPeLines);
  } else {
    _mmmFlowPeLines = _mmmSyncFlowLines(_mmmPeSeries, _mmmFlowPeLines, []);
  }
}

function _mmmDrawStructureMarkers(overlays) {
  if (!_mmmCandleSeries) return;
  if (!_mmmOverlayOn('mmmTogMss')) {
    try { _mmmCandleSeries.setMarkers([]); } catch (e) {}
    return;
  }
  const raw = (overlays && overlays.structure_markers) || [];
  // Keep chart neat: only the most recent structure events
  const markers = raw
    .filter(a => a && Number.isFinite(Number(a.time)))
    .map(a => ({
      time: Number(a.time) + IST_OFFSET,
      position: a.position || 'aboveBar',
      color: a.color || '#94a3b8',
      shape: a.shape || 'circle',
      text: String(a.text || 'MSS').slice(0, 5),
      size: 0.75,
    }))
    .sort((a, b) => a.time - b.time)
    .slice(-4);
  try {
    _mmmCandleSeries.setMarkers(markers);
  } catch (e) {
    console.error('MSS setMarkers fail:', e);
  }
}

function _mmmDrawPremiumGannLevels(decision) {
  (_mmmPremGannLines || []).forEach(item => {
    try { item.series?.removePriceLine(item.line); } catch (e) {}
  });
  _mmmPremGannLines = [];

  const tm = decision?.trade_map || decision?.advisor?.trade_map || {};
  const side = tm.side || 'PE';
  const center = Number(tm.entry_zone?.price || 0);
  const t1 = Number(tm.targets?.t1?.price || 0);
  const t2 = Number(tm.targets?.t2?.price || 0);
  const series = side === 'CE' ? _mmmCeSeries : _mmmPeSeries;
  if (!series || !center) return;
  const lines = [
    { price: center, color: '#60a5fa', title: 'Center' },
    { price: t1, color: '#22c55e', title: 'T1' },
    { price: t2, color: '#16a34a', title: 'T2' },
  ];
  lines.forEach(row => {
    if (!(row.price > 0)) return;
    try {
      const tracked = {
        series,
        options: { price: row.price, color: row.color, lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: '' },
      };
      tracked.line = series.createPriceLine(_mmmBuildPriceLineOptions(tracked.options, series));
      _mmmPremGannLines.push(tracked);
    } catch (e) {}
  });
}

function mmmRefreshIndexOverlays() {
  _mmmDrawIndexIntelligence(_mmmChartOverlays, _mmmObDecision);
  if (_mmmObVisible) _mmmDrawOrderBlocks(_mmmObBlocks, _mmmObDecision);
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
  // Do not abort in-flight work — that blanked the strip when Dhan was slow.
  if (_mmmObFetchInFlight) {
    if (_mmmLiveSignal && _mmmLiveSignalSym === requestedSym) {
      _mmmLiveSignalFeed = 'STALE';
      _mmmRenderObStrip(_mmmObBlocks, _mmmObDecision, _mmmLiveSignal);
    }
    return;
  }
  _mmmObFetchInFlight = true;
  const requestId = ++_mmmObRequestId;
  try {
    const qs = new URLSearchParams({ symbol: requestedSym, mode: _currentTradeMode() });
    const ceShort = _mmmPremiumShortChgPct(_mmmCeHistory, 6);
    const peShort = _mmmPremiumShortChgPct(_mmmPeHistory, 6);
    if (ceShort != null) qs.set('ce_short_chg_pct', String(ceShort));
    if (peShort != null) qs.set('pe_short_chg_pct', String(peShort));
    const r = await fetch(`/api/gann/order-blocks?${qs.toString()}`);
    if (requestId !== _mmmObRequestId || !_mmmMatchesRequest(requestedSym, _mmmInterval, requestSeq)) return;
    if (!r.ok) {
      // Keep last good market read visible
      if (_mmmLiveSignal && _mmmLiveSignalSym === requestedSym) {
        _mmmLiveSignalFeed = 'STALE';
        _mmmRenderObStrip(_mmmObBlocks, _mmmObDecision, _mmmLiveSignal);
      } else {
        _mmmRenderObStrip([], null, { available: false, reason: 'retrying' });
      }
      return;
    }
    const d = await r.json();
    if (requestId !== _mmmObRequestId || !_mmmMatchesRequest(requestedSym, _mmmInterval, requestSeq)) return;
    _mmmObBlocks = Array.isArray(d.blocks) ? d.blocks : [];
    _mmmObDecision = d.decision || null;
    if (d.live_signal && d.live_signal.available !== false) {
      _mmmLiveSignal = d.live_signal;
      _mmmLiveSignal.feed = 'LIVE';
      _mmmLiveSignalSym = requestedSym;
      _mmmLiveSignalFeed = 'LIVE';
      _mmmNotifyAutoEntry(d.live_signal.auto_entry, requestedSym);
    } else if (_mmmLiveSignal && _mmmLiveSignalSym === requestedSym) {
      _mmmLiveSignalFeed = 'STALE';
      if (_mmmLiveSignal) _mmmLiveSignal.feed = 'STALE';
    } else {
      _mmmLiveSignal = d.live_signal || _mmmLiveSignal;
      _mmmLiveSignalFeed = _mmmLiveSignal ? 'STALE' : 'LIVE';
    }
    _mmmOrderFlow = d.order_flow || null;
    if (_mmmObDecision && _mmmOrderFlow) _mmmObDecision.order_flow = _mmmOrderFlow;
    _mmmChartOverlays = d.chart_overlays || null;
    _mmmDrawOrderBlocks(_mmmObBlocks, _mmmObDecision);
    _mmmDrawIndexIntelligence(_mmmChartOverlays, _mmmObDecision);
  } catch (e) {
    if (e?.name === 'AbortError') return;
    if (requestId !== _mmmObRequestId || !_mmmMatchesRequest(requestedSym, _mmmInterval, requestSeq)) return;
    // Never wipe the strip on network errors
    if (_mmmLiveSignal && _mmmLiveSignalSym === requestedSym) {
      _mmmLiveSignalFeed = 'STALE';
      _mmmLiveSignal.feed = 'STALE';
      _mmmRenderObStrip(_mmmObBlocks, _mmmObDecision, _mmmLiveSignal);
    } else {
      _mmmRenderObStrip([], null, { available: false, reason: 'retrying' });
    }
  } finally {
    if (requestId === _mmmObRequestId) _mmmObFetchInFlight = false;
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
    _mmmRenderObStrip(_mmmObBlocks, _mmmObDecision, _mmmLiveSignal);
  }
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

function _mmmIsPremiumSeries(series) {
  return !!(series && (series === _mmmCeSeries || series === _mmmPeSeries));
}

function _mmmBuildPriceLineOptions(options, series = null) {
  const next = { ...options };
  // Premium CE/PE charts: line only — no title box and no colored axis price tag.
  // Index chart still uses normal labels when Labels are on.
  if (_mmmIsPremiumSeries(series)) {
    next.title = '';
    next.axisLabelVisible = false;
  } else {
    next.title = _mmmResolveLineTitle(options?.title || '');
  }
  return next;
}

function _mmmCreateTrackedPriceLine(series, collection, options) {
  if (!series || !collection) return null;
  const tracked = { series, options: { ...options } };
  try {
    tracked.line = series.createPriceLine(_mmmBuildPriceLineOptions(options, series));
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
        line: series.createPriceLine(_mmmBuildPriceLineOptions(options, series)),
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
  _mmmFlowIndexLines = _mmmRebuildTrackedLines(_mmmFlowIndexLines);
  _mmmFlowCeLines = _mmmRebuildTrackedLines(_mmmFlowCeLines);
  _mmmFlowPeLines = _mmmRebuildTrackedLines(_mmmFlowPeLines);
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
  const isPremium = target === 'ce' || target === 'pe';

  _mmmClearGridTarget(selection.row, selection.col, target, selection.sym, selection.spotSource);
  if (!series) return;

  try {
    const line = series.createPriceLine({
      price: selection.price,
      color,
      lineWidth: 1.5,
      lineStyle: 0,
      axisLabelVisible: !isPremium, // premium: line only, no colored price tags
      title: '',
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
  _mmmInterval = _MMM_INDEX_TF_PRIMARY;
  activeInterval = _MMM_INDEX_TF_PRIMARY;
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
  _mmmLastCandle15 = _mmmIndexHistory15.length ? (_mmmIndexHistory15[_mmmIndexHistory15.length - 1] || null) : null;
  if (!_mmmCandleSeries) return;
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  _mmmWs = new WebSocket(`${proto}://${location.host}/ws/stream?symbol=${requestedSym}`);
  _mmmWs.onmessage = (ev) => {
    try {
      if (wsSeq !== _mmmWsSessionSeq || requestedSym !== _mmmSym) return;
      const msg = JSON.parse(ev.data);
      const ltp = Number(msg.ltp);
      if (!Number.isFinite(ltp) || ltp <= 0) return;
      _mmmIdxBracketDraft.spotHint = ltp;
      // Same header LTP + day change as the main stream
      if (requestedSym === activeSymbol) {
        _updateHeaderPriceBox(ltp);
        if (lastUpdatedEl) lastUpdatedEl.textContent = _formatIstTime(new Date(), { hour12: true, withSeconds: true });
      }
      if (!_mmmLastCandle && !_mmmIndexHistory.length) return; // wait for historical data
      if (!_mmmLastCandle && _mmmIndexHistory.length) {
        _mmmLastCandle = _mmmIndexHistory[_mmmIndexHistory.length - 1];
      }
      const nowIST = Math.floor(Date.now() / 1000) + IST_OFFSET;
      const upd = _applyLiveCandleTick(_mmmLastCandle, ltp, _MMM_INDEX_TF_PRIMARY, nowIST);
      if (!upd) return;
      try {
        const grew = !_mmmLastCandle || Number(upd.time) > Number(_mmmLastCandle.time);
        _mmmLastCandle = upd;
        if (grew) {
          _mmmIndexHistory.push(upd);
          if (_mmmIndexHistory.length > 2000) _mmmIndexHistory.shift();
        } else if (_mmmIndexHistory.length) {
          _mmmIndexHistory[_mmmIndexHistory.length - 1] = upd;
        }
        _mmmUpdateCandleOnSeries(_mmmCandleSeries, _mmmIndexHistory, 'index');
        // Keep 15m pane live from the same LTP stream
        if (_mmmCandleSeries15) {
          const upd15 = _applyLiveCandleTick(_mmmLastCandle15, ltp, _MMM_INDEX_TF_SECONDARY, nowIST);
          if (upd15) {
            const grew15 = !_mmmLastCandle15 || Number(upd15.time) > Number(_mmmLastCandle15.time);
            _mmmLastCandle15 = upd15;
            if (grew15) {
              _mmmIndexHistory15.push(upd15);
              if (_mmmIndexHistory15.length > 1200) _mmmIndexHistory15.shift();
            } else if (_mmmIndexHistory15.length) {
              _mmmIndexHistory15[_mmmIndexHistory15.length - 1] = upd15;
            }
            _mmmUpdateCandleOnSeries(_mmmCandleSeries15, _mmmIndexHistory15, 'index15');
          }
        }
        _mmmScheduleSnapshotPersist();
      } catch (e) {}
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
  // Keep header points/% in sync even when legacy loadData never runs
  refreshHeaderDayChange(_mmmSym || activeSymbol);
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
  _mmmUpdateCloseButtons();
  _mmmScheduleMarginRefresh();
  mmmRefreshIndexBracketStatus();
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
  const spotDisp = document.getElementById('mmmSpotDisplay');
  if (spotDisp) spotDisp.textContent = price ? price.toFixed(2) : snapshotDisplay;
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

async function mmmSetInterval(interval) {
  // Index panes are fixed 5m + 15m; TF buttons re-focus / reload the dual stack.
  const next = Number(interval);
  if (![1, 5, 15].includes(next)) return;
  _mmmInterval = _MMM_INDEX_TF_PRIMARY;
  activeInterval = _MMM_INDEX_TF_PRIMARY;
  sessionStorage.setItem('activeInterval', String(_MMM_INDEX_TF_PRIMARY));
  document.querySelectorAll('.mmm-int-btn').forEach(b => b.classList.toggle('active', +b.dataset.int === _MMM_INDEX_TF_PRIMARY));
  document.querySelectorAll('.tf-btn').forEach(b => b.classList.toggle('active', parseInt(b.dataset.tf, 10) === _MMM_INDEX_TF_PRIMARY));
  if (_mmmIndexHistory.length > 20 && _mmmIndexHistory15.length > 10) {
    if (_mmmChart) _mmmRestoreChartView(_mmmChart, 'index', _mmmIndexHistory.length);
    if (_mmmChart15) _mmmRestoreChartView(_mmmChart15, 'index15', _mmmIndexHistory15.length);
    return;
  }
  _mmmRefreshSeq += 1;
  const refreshId = _mmmRefreshSeq;
  _mmmClearSavedViews();
  _mmmLastCandle = null;
  _mmmLastCandle15 = null;
  _mmmIndexHistory = [];
  _mmmIndexHistory15 = [];
  _mmmCeHistory = [];
  _mmmPeHistory = [];
  _mmmSetIndexChartNotice('Loading 5m / 15m charts...');
  _mmmPersistState();
  await _mmmLoadChart();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  await _mmmLoadOptionCharts();
  if (!_mmmIsLatestRefresh(refreshId)) return;
  _mmmConnectStream();
}

function _mmmMergeLiveOntoCandles(candles, prevLive) {
  let out = Array.isArray(candles) ? candles.slice() : [];
  if (!out.length || !prevLive || !Number.isFinite(Number(prevLive.time))) return out;
  if (Number(prevLive.time) > Number(out[out.length - 1].time)) {
    out = out.concat([{
      time: Number(prevLive.time),
      open: Number(prevLive.open),
      high: Number(prevLive.high),
      low: Number(prevLive.low),
      close: Number(prevLive.close),
    }]);
  } else if (Number(prevLive.time) === Number(out[out.length - 1].time)) {
    const h = out[out.length - 1];
    out[out.length - 1] = {
      time: h.time,
      open: Number(h.open),
      high: Math.max(Number(h.high), Number(prevLive.high)),
      low: Math.min(Number(h.low), Number(prevLive.low)),
      close: Number(prevLive.close),
    };
  }
  return out;
}

async function _mmmFetchIndexCandles(sym, interval, requestSeq) {
  const r = await fetch(`/api/candles?symbol=${sym}&interval=${interval}&days=${MMM_HISTORY_FETCH_DAYS}`);
  if (sym !== _mmmSym || requestSeq !== _mmmRefreshSeq) return null;
  if (!r.ok) return null;
  const d = await r.json();
  if (sym !== _mmmSym || requestSeq !== _mmmRefreshSeq) return null;
  return _mmmTrimToRecentTradingSessions(d.candles || []);
}

// -- Index charts (5m top + 15m bottom) --
async function _mmmLoadChart() {
  if (!_mmmChart || !_mmmCandleSeries) return;
  // Dual index panes are fixed 5m / 15m
  _mmmInterval = _MMM_INDEX_TF_PRIMARY;
  activeInterval = _MMM_INDEX_TF_PRIMARY;
  const requestedSym = _mmmSym;
  const requestedInterval = _MMM_INDEX_TF_PRIMARY;
  const requestSeq = _mmmRefreshSeq;
  _mmmSetIndexChartNotice(`Loading ${requestedSym} 5m / 15m charts...`);
  try {
    const [candles5, candles15] = await Promise.all([
      _mmmFetchIndexCandles(requestedSym, _MMM_INDEX_TF_PRIMARY, requestSeq),
      _mmmFetchIndexCandles(requestedSym, _MMM_INDEX_TF_SECONDARY, requestSeq),
    ]);
    if (requestedSym !== _mmmSym || requestSeq !== _mmmRefreshSeq) return;

    let ok5 = false;
    if (candles5 && candles5.length) {
      let candles = _mmmMergeLiveOntoCandles(candles5, _mmmLastCandle);
      const prevLen = _mmmIndexHistory.length;
      if (prevLen > 5) _mmmCaptureChartView(_mmmChart, 'index', prevLen);
      _mmmIndexHistory = candles;
      _mmmSetCandlesOnSeries(_mmmCandleSeries, candles, 'index');
      _mmmLastCandle = candles[candles.length - 1];
      const applyView = () => {
        if (requestedSym !== _mmmSym || requestSeq !== _mmmRefreshSeq) return;
        _mmmRestoreChartView(_mmmChart, 'index', candles.length);
      };
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(() => setTimeout(applyView, 0));
      else setTimeout(applyView, 30);
      ok5 = true;
    }

    if (_mmmChart15 && _mmmCandleSeries15 && candles15 && candles15.length) {
      let c15 = _mmmMergeLiveOntoCandles(candles15, _mmmLastCandle15);
      const prevLen15 = _mmmIndexHistory15.length;
      if (prevLen15 > 5) _mmmCaptureChartView(_mmmChart15, 'index15', prevLen15);
      _mmmIndexHistory15 = c15;
      _mmmSetCandlesOnSeries(_mmmCandleSeries15, c15, 'index15');
      _mmmLastCandle15 = c15[c15.length - 1];
      const apply15 = () => {
        if (requestedSym !== _mmmSym || requestSeq !== _mmmRefreshSeq) return;
        _mmmRestoreChartView(_mmmChart15, 'index15', c15.length);
      };
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(() => setTimeout(apply15, 0));
      else setTimeout(apply15, 30);
    }

    if (ok5) {
      _mmmSetIndexChartNotice('');
      _mmmPersistSnapshot();
    } else {
      _mmmApplySnapshot(_mmmGetSnapshot());
      if (!_mmmIndexHistory.length) {
        _mmmSetIndexChartNotice('Historical candles unavailable. Showing seed and Sq9 fallback until live data recovers.');
      }
    }
  } catch (e) {
    _mmmApplySnapshot(_mmmGetSnapshot());
    if (!_mmmIndexHistory.length) {
      _mmmSetIndexChartNotice('Historical candles unavailable. Showing seed and Sq9 fallback until live data recovers.');
    }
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
    const seedBadge = document.getElementById('mmmSeedBadge');
    if (seedBadge) seedBadge.textContent = `Seed: ${d.seed_price?.toFixed(0) || '--'}`;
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
  const isPremium = target === 'ce' || target === 'pe';
  const opts  = {
    price,
    color,
    lineWidth: 1.5,
    lineStyle: 0,
    axisLabelVisible: !isPremium,
    title: '',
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
  // Visual-only Sq9 — click cells to draw levels; never used for BUY/auto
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
  const _setBe = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  };
  _setBe('mmmBeAtm', '--');
  _setBe('mmmBeStraddle', '--');
  _setBe('mmmBeUp', '--');
  _setBe('mmmBeDn', '--');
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
    _setBe('mmmBeAtm', d.atm_strike ?? '--');
    _setBe('mmmBeStraddle', d.avg_premium ? d.avg_premium.toFixed(2) : '--');
    _setBe('mmmBeUp', d.upper_breakeven ? d.upper_breakeven.toFixed(2) : '--');
    _setBe('mmmBeDn', d.lower_breakeven ? d.lower_breakeven.toFixed(2) : '--');
    // BE lines are drawn only via _mmmDrawIndexIntelligence (mmmTogBe) to avoid duplicates.
    if (_mmmBeLines.length) {
      (_mmmBeLines || []).forEach(item => {
        try { (item.series || _mmmCandleSeries)?.removePriceLine(item.line || item); } catch (e) {}
      });
      _mmmBeLines = [];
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
    const side = _mmmSideKey(optionType);
    if (String(action || '').toLowerCase() === 'sell' || String(action || '').toLowerCase() === 'close') {
      await mmmClosePosition(side);
      return;
    }

    const trade = await _mmmResolveTradeOption(side);
    _mmmRequireTradeQuote(side, trade.strike);
    const qtyLots = _mmmGetLotQuantity(side);
    await enterPosition(
      trade.optionType,
      trade.strike,
      trade.ltp,
      trade.securityId,
      trade.lotSize,
      qtyLots,
      // Live MMM: MARKET so toast status matches Dhan fill (LIMIT was auto-cancelled in ~1s and lied).
      tradingMode === 'live'
        ? { orderType: 'MARKET', source: 'mmm', attachDefaultSl: true }
        : { source: 'mmm', attachDefaultSl: true }
    );
    _mmmUpdateCloseButtons();
    _mmmScheduleMarginRefresh(side);
  } catch (e) {
    console.error('mmmTradeOption fail:', e);
    showOutcomeToast('ERROR', e?.message || 'MMM trade failed', 0);
  }
}

/** Close an open BUY on this side/strike — never opens a short. */
async function mmmClosePosition(optionType) {
  try {
    const side = _mmmSideKey(optionType);
    const trade = await _mmmResolveTradeOption(side);
    await loadPositions();
    const pos = _mmmFindOpenPosition(trade.symbol, trade.optionType, trade.strike);
    if (!pos) {
      showOutcomeToast('NO POS', `No open ${trade.optionType} ${trade.strike} to close`, 0);
      _mmmUpdateCloseButtons();
      return;
    }
    // Exit full open size for this leg (not the lot stepper, which is for new buys)
    const exitLots = Number(pos.num_lots || 1);
    await exitPosition(
      pos.id,
      exitLots,
      tradingMode === 'live' ? { orderType: 'MARKET', source: 'mmm' } : null
    );
    _mmmUpdateCloseButtons();
    _mmmScheduleMarginRefresh(side);
  } catch (e) {
    console.error('mmmClosePosition fail:', e);
    showOutcomeToast('ERROR', e?.message || 'Close failed', 0);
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
    _mmmSavedViews.ce = null;
  } else {
    _mmmPeStrike = nextValue;
    _mmmRememberStrike('pe', nextValue, _mmmSym);
    _mmmPeHistory = [];
    _mmmPeLastLiveTickMs = 0;
    _mmmSavedViews.pe = null;
  }
  _mmmPersistState();
  await _mmmLoadOptionCharts();
  await _mmmPollOnce();
  _mmmUpdateCloseButtons();
  _mmmScheduleMarginRefresh(side === 'ce' ? 'CE' : 'PE');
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
      let candles = (d.candles || []).map(c => ({
        time: c.time + IST_OFFSET,
        open: c.open, high: c.high, low: c.low, close: c.close,
      })).filter(c => c.open > 0);
      // Keep prior session + today (aligned with index prior-day zoom)
      const keepBars = Math.max(_mmmOptionBarsBack() + _mmmBarsPerSession(), 160);
      if (candles.length > keepBars) candles = candles.slice(-keepBars);
      if (candles.length) {
        const role = otype === 'CE' ? 'ce' : 'pe';
        const chart = otype === 'CE' ? _mmmCeChart : _mmmPeChart;
        const prevLen = histArr.length;
        if (prevLen > 5 && chart) _mmmCaptureChartView(chart, role, prevLen);
        histArr.length = 0;
        candles.forEach(c => histArr.push(c));
        _mmmSetCandlesOnSeries(series, histArr, role);
        const applyView = () => {
          if (requestedSym !== _mmmSym || requestedInterval !== _mmmInterval || requestSeq !== _mmmRefreshSeq) return;
          // Always practical window on current premium for option charts
          _mmmRestoreChartView(chart, role, histArr.length);
        };
        if (typeof requestAnimationFrame === 'function') requestAnimationFrame(() => setTimeout(applyView, 0));
        else setTimeout(applyView, 30);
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
  _mmmUpdateCloseButtons();
  _mmmScheduleMarginRefresh();
  mmmRefreshIndexBracketStatus();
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
  try { await _mmmFetchOrderBlocks(); } catch (e) {}
  // Failover: if feed marked STALE or desk missing/old, force another OB refresh soon
  try {
    const ck = _mmmLiveSignal?.cockpit || {};
    const desk = ck.cpr_desk || ck.cpr_regime?.cpr_desk;
    const updatedAt = Number(ck.updated_at || _mmmLiveSignal?.updated_at || 0);
    const ageSec = updatedAt > 0 ? (Date.now() / 1000 - updatedAt) : 999;
    const deskStale = !desk || desk.feed_ok === false || ageSec > 45;
    if (_mmmLiveSignalFeed === 'STALE' || deskStale) {
      if (!_mmmObFetchInFlight) {
        setTimeout(() => {
          try { _mmmFetchOrderBlocks(); } catch (e) {}
        }, 800);
      }
    }
  } catch (e) {}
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

// Bootstrap saved page AFTER all trade/MMM symbols exist (early activatePage crashed the script).
(function bootstrapSavedPage() {
  const savedPage = localStorage.getItem('activePage') || 'trade';
  if (savedPage === 'backtest') {
    localStorage.setItem('activePage', 'ml');
    activatePage('ml', true);
    switchMLTab('backtest');
    return;
  }
  activatePage(savedPage, true);
})();
