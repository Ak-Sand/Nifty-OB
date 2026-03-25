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
const symbolButtons  = document.querySelectorAll('.seg-btn');
const tfButtons      = document.querySelectorAll('.tf-btn');
const statusText     = document.getElementById('statusText');
const signalStrFill  = document.getElementById('signalStrFill');
const signalStrVal   = document.getElementById('signalStrVal');
const qtyInput       = document.getElementById('qtyInput');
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

// ── Indicator overlay state ──
let emaSeries = {};              // { ema_20: LineSeries, ema_50: LineSeries, ema_200: LineSeries }
let cprLines = [];               // price lines for CPR (pivot, TC, BC)
let srLines = [];                // price lines for S/R (S1-S3, R1-R3)
let prevDayLines = [];           // price lines for prev day high/low
let cachedMarketInfo = null;     // cached /api/market-info response

const IST_OFFSET = 19800;           // 5h30m in seconds
const LEVEL_VALIDITY_MS = 60 * 1000;  // 1-min auto-refresh for scalping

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
}

// ══════════════════════════════════════════════════════════════════
// INDICATOR OVERLAYS – EMA / CPR / S-R / Prev Day
// ══════════════════════════════════════════════════════════════════
const EMA_COLORS = { ema_20: '#facc15', ema_50: '#38bdf8', ema_200: '#e879f9' };

function _isToggleOn(id) { const el = document.getElementById(id); return el ? el.checked : true; }

// ── Fetch market-info and draw everything ──
async function fetchMarketInfo(symbol) {
  try {
    const res = await fetch(`/api/market-info?symbol=${symbol}&interval=${activeInterval}&days=5`);
    if (!res.ok) return;
    cachedMarketInfo = await res.json();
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

// ── Wire up indicator toggle checkboxes ──
['togEma', 'togCpr', 'togSR', 'togPrevDay'].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener('change', () => {
    if (cachedMarketInfo) drawAllIndicators(cachedMarketInfo);
  });
});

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

      // Update header time
      if (lastUpdatedEl) lastUpdatedEl.textContent = new Date().toLocaleTimeString('en-IN', {
        hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata'
      });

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

    const res = await fetch(`/api/candles?symbol=${symbol}&interval=${activeInterval}&days=5`);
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
    _scrollToToday(candles);

    lastCandle = candles[candles.length - 1];
    if (lastUpdatedEl) lastUpdatedEl.textContent = new Date().toLocaleTimeString('en-IN', {
      hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata'
    });

    setStatus(`🟢 LIVE | ${symbol} | ${candles.length} candles`);

    // Fetch market info & draw indicators after candle data is set
    fetchMarketInfo(symbol);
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

  // Reset level state for new symbol (different symbol = different levels)
  lastLevels = null;
  lastLevelGeneratedTime = null;
  activeHistoryId = null;
  _ocScrollToATM = true;

  // CRITICAL: Load data FIRST, then restore levels, then start WS
  await loadData(activeSymbol);
  await restoreCachedLevels(activeSymbol);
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
      const dirLabel = isBuy ? 'CALL' : 'PUT';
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

// Auto-refresh news every 10 minutes
setInterval(() => {
  const activeTab = sessionStorage.getItem('activeTab');
  if (activeTab === 'news') loadNews();
}, 600000);

// ══════════════════════════════════════════════════════════════════
// STATS
// ══════════════════════════════════════════════════════════════════
async function loadStats() {
  try {
    const res = await fetch('/api/stats');
    const data = await res.json();
    if (data.error) return;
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
      tbody.innerHTML = '<tr><td colspan="10" class="oc-empty">No trades yet</td></tr>';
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
    console.error('Stats fail:', e);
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
  // Restore saved timeframe button highlight
  tfButtons.forEach(b => {
    b.classList.toggle('active', parseInt(b.dataset.tf) === activeInterval);
  });

  initChart();
  await loadData(activeSymbol);
  connectStream(activeSymbol);
  startAutoRefresh();

  await restoreCachedLevels(activeSymbol);

  loadStats();
  loadHistory(activeSymbol);
  loadPositions();  // Always load positions on startup
  loadEquityCurve(); // Load P&L equity curve

  // Restore last active tab (default to options since levels/stats tabs removed)
  const savedTab = sessionStorage.getItem('activeTab');
  if (savedTab && ['options', 'history'].includes(savedTab)) {
    activateTab(savedTab);
  } else {
    activateTab('options');
  }
});

// Periodic stats refresh (30s for structural changes; unrealized P&L is live-pushed from WS)
setInterval(loadStats, 30 * 1000);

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

// ── Enter / Exit Position ──
async function enterPosition(optionType, strike, ltp, securityId, lotSizePerLot) {
  try {
    const qty = parseInt(qtyInput?.value) || 1;
    const totalLots = (lotSizePerLot || 1) * qty;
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
        return;
      }
      throw new Error(res.status);
    }
    const data = await res.json();
    alertSoundEntry();
    showOutcomeToast('ENTRY', `${optionType} ${strike} x${qty} lot${qty>1?'s':''} | ₹${(ltp * totalLots).toFixed(2)}`, ltp);
    loadPositions();
    if (ocData) renderOptionChain(ocData);
  } catch (e) {
    console.error('enterPosition fail:', e);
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

async function exitPosition(posId) {
  try {
    const pos = activePositions[posId];
    if (!pos) return;
    const liveLtp = pos.current_ltp || null;
    const qty = parseInt(qtyInput?.value) || 1;
    const totalLots = pos.num_lots || 1;
    // exit_qty: 0 = exit all, else partial
    const exitQty = qty >= totalLots ? 0 : qty;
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

// ── Per-position lot controls ──
function posLotAdj(posId, delta) {
  const el = document.getElementById(`posLot_${posId}`);
  if (!el) return;
  let v = parseInt(el.textContent) || 1;
  v = Math.max(1, v + delta);
  const pos = activePositions[posId];
  if (pos) v = Math.min(v, pos.num_lots || 1);
  el.textContent = v;
}

async function posBuy(posId) {
  const el = document.getElementById(`posLot_${posId}`);
  const qty = el ? parseInt(el.textContent) || 1 : 1;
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

async function posExit(posId) {
  const el = document.getElementById(`posLot_${posId}`);
  const qty = el ? parseInt(el.textContent) || 1 : 1;
  const pos = activePositions[posId];
  if (!pos) return;
  // Get freshest LTP: DOM cell > in-memory > null (server will use OPTION_LTP_CACHE)
  const liveLtp = _getFreshestLtp(pos) || null;
  const totalLots = pos.num_lots || 1;
  const exitQty = qty >= totalLots ? 0 : qty;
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
  try {
    const res = await fetch(`/api/active-positions?symbol=${activeSymbol}`);
    if (!res.ok) return;
    const data = await res.json();
    const positions = data.positions || [];

    // Merge DB data into activePositions, preserving live WS prices
    const newMap = {};
    positions.forEach(p => {
      const existing = activePositions[p.id];
      if (existing && existing.current_ltp && existing.current_ltp !== existing.entry_ltp) {
        // Keep live WS LTP and P&L if fresher than DB
        p.current_ltp = existing.current_ltp;
        p.pnl = (p.current_ltp - p.entry_ltp) * (p.lot_size || 1);
      }
      newMap[p.id] = p;
    });
    activePositions = newMap;

    posCountBadge.textContent = positions.length;

    if (!positions.length) {
      positionsList.innerHTML = '<div class="positions-empty">No active positions</div>';
      totalPnlRow.style.display = 'none';
      return;
    }

    let totalPnl = 0;
    positionsList.innerHTML = positions.map(p => {
      const lot = p.lot_size || 1;
      const lots = p.num_lots || 1;
      const pnl = p.pnl || 0;
      totalPnl += pnl;
      const pnlClass = pnl >= 0 ? 'profit' : 'loss';
      const pnlSign = pnl >= 0 ? '+' : '';
      const curLtp = p.current_ltp || p.entry_ltp;
      return `<div class="pos-row" data-posid="${p.id}">
        <div class="pos-info-line">
          <span class="pos-type ${p.option_type.toLowerCase()}">${p.option_type} ${p.strike} x${lots}</span>
          <span>${p.entry_ltp.toFixed(2)}</span>
          <span>${curLtp.toFixed(2)}</span>
          <span class="pos-pnl ${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</span>
        </div>
        <div class="pos-risk-line">
          <input type="number" class="pos-risk-input" id="posSL_${p.id}" placeholder="SL" step="0.5" title="Stop Loss price" />
          <input type="number" class="pos-risk-input" id="posTgt_${p.id}" placeholder="Target" step="0.5" title="Target price" />
          <button class="pos-risk-btn" onclick="setPositionRisk(${p.id})" title="Set SL/Target for auto-exit">🛡️</button>
        </div>
        <div class="pos-controls-line">
          <div class="pos-lot-ctrl">
            <button class="pos-lot-btn" onclick="posLotAdj(${p.id},-1)">−</button>
            <span class="pos-lot-val" id="posLot_${p.id}">1</span>
            <button class="pos-lot-btn" onclick="posLotAdj(${p.id},1)">+</button>
          </div>
          <button class="pos-buy-btn" onclick="posBuy(${p.id})">BUY</button>
          <button class="pos-exit-btn" onclick="posExit(${p.id})">EXIT</button>
          <button class="pos-exitall-btn" onclick="posExitAll(${p.id})">EXIT ALL</button>
        </div>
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
      } else if (msg.type === 'alert') {
        _handleServerAlert(msg);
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
  // Sort by id ascending (entry order)
  positions.sort((a, b) => a.id - b.id);
  posCountBadge.textContent = positions.length;

  if (!positions.length) {
    positionsList.innerHTML = '<div class="positions-empty">No active positions</div>';
    totalPnlRow.style.display = 'none';
    return;
  }

  let totalPnl = 0;
  positionsList.innerHTML = positions.map(p => {
    const lot = p.lot_size || 1;
    const lots = p.num_lots || 1;
    const pnl = p.pnl || 0;
    totalPnl += pnl;
    const pnlClass = pnl >= 0 ? 'profit' : 'loss';
    const pnlSign = pnl >= 0 ? '+' : '';
    const curLtp = p.current_ltp || p.entry_ltp;
    // Preserve existing per-position lot qty if already set
    const existingEl = document.getElementById(`posLot_${p.id}`);
    const lotQty = existingEl ? parseInt(existingEl.textContent) || 1 : 1;
    return `<div class="pos-row" data-posid="${p.id}">
      <div class="pos-info-line">
        <span class="pos-type ${p.option_type.toLowerCase()}">${p.option_type} ${p.strike} x${lots}</span>
        <span>${p.entry_ltp.toFixed(2)}</span>
        <span>${curLtp.toFixed(2)}</span>
        <span class="pos-pnl ${pnlClass}">${pnlSign}₹${pnl.toFixed(2)}</span>
      </div>
      <div class="pos-risk-line">
        <input type="number" class="pos-risk-input" id="posSL_${p.id}" placeholder="SL" step="0.5" title="Stop Loss price" />
        <input type="number" class="pos-risk-input" id="posTgt_${p.id}" placeholder="Target" step="0.5" title="Target price" />
        <button class="pos-risk-btn" onclick="setPositionRisk(${p.id})" title="Set SL/Target for auto-exit">🛡️</button>
      </div>
      <div class="pos-controls-line">
        <div class="pos-lot-ctrl">
          <button class="pos-lot-btn" onclick="posLotAdj(${p.id},-1)">−</button>
          <span class="pos-lot-val" id="posLot_${p.id}">${lotQty}</span>
          <button class="pos-lot-btn" onclick="posLotAdj(${p.id},1)">+</button>
        </div>
        <button class="pos-buy-btn" onclick="posBuy(${p.id})">BUY</button>
        <button class="pos-exit-btn" onclick="posExit(${p.id})">EXIT</button>
        <button class="pos-exitall-btn" onclick="posExitAll(${p.id})">EXIT ALL</button>
      </div>
    </div>`;
  }).join('');

  totalPnlRow.style.display = 'flex';
  totalPosPnlEl.textContent = `${totalPnl >= 0 ? '+' : ''}₹${totalPnl.toFixed(2)}`;
  totalPosPnlEl.className = `positions-total-val ${totalPnl >= 0 ? 'profit' : 'loss'}`;

  // ── Live-push unrealized P&L to stats display (Today + Overall) ──
  const todayStr = new Date().toISOString().slice(0, 10);
  let todayUnreal = 0, overallUnreal = 0;
  for (const pos of positions) {
    const pnl = pos.pnl || 0;
    overallUnreal += pnl;
    // Check if entry_time is today (IST date string starts with YYYY-MM-DD)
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
    loadPositions();
    setTimeout(loadStats, 1000);
  } else if (at === 'TARGET_HIT') {
    alertSoundTarget();
    showOutcomeToast('TARGET', `${msg.option_type} ${msg.strike} | P&L: ₹${msg.pnl?.toFixed(2)}`, msg.ltp || 0);
    loadPositions();
    setTimeout(loadStats, 1000);
  } else if (at === 'KILL_SWITCH') {
    alertSoundKillSwitch();
    _killSwitchActive = true;
    _showKillSwitchBanner(msg.daily_pnl, msg.limit);
  }
}

function _showKillSwitchBanner(dailyPnl, limit) {
  let banner = document.getElementById('killSwitchBanner');
  if (!banner) {
    banner = document.createElement('div');
    banner.id = 'killSwitchBanner';
    banner.className = 'kill-switch-banner';
    document.body.prepend(banner);
  }
  banner.innerHTML = `🚨 KILL SWITCH ACTIVE — Daily loss ₹${Math.abs(dailyPnl||0).toFixed(0)} exceeds limit ₹${limit||0} — New entries blocked <button onclick="resetKillSwitch()" class="ks-reset-btn">Reset</button>`;
  banner.style.display = 'block';
}

async function resetKillSwitch() {
  try {
    await fetch('/api/reset-kill-switch', { method: 'POST' });
    _killSwitchActive = false;
    const banner = document.getElementById('killSwitchBanner');
    if (banner) banner.style.display = 'none';
  } catch (e) { console.error('Reset kill switch fail:', e); }
}

// ══════════════════════════════════════════════════════════════════
// SL/TARGET PER POSITION
// ══════════════════════════════════════════════════════════════════
async function setPositionRisk(posId) {
  const slEl = document.getElementById(`posSL_${posId}`);
  const tgtEl = document.getElementById(`posTgt_${posId}`);
  const sl = slEl ? parseFloat(slEl.value) : null;
  const target = tgtEl ? parseFloat(tgtEl.value) : null;
  if (!sl && !target) return;
  try {
    const body = { position_id: posId };
    if (sl && sl > 0) body.sl = sl;
    if (target && target > 0) body.target = target;
    const res = await fetch('/api/set-position-risk', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    showOutcomeToast('RISK SET', `SL: ${data.risk?.sl || '--'} | Target: ${data.risk?.target || '--'}`, 0);
    _playBeep(600, 0.08);
  } catch (e) { console.error('setRisk fail:', e); }
}

// ══════════════════════════════════════════════════════════════════
// EQUITY CURVE CHART
// ══════════════════════════════════════════════════════════════════
let equityChart = null;
let equityLine = null;

async function loadEquityCurve() {
  try {
    const res = await fetch('/api/equity-curve');
    if (!res.ok) return;
    const data = await res.json();
    const equity = data.equity || [];
    if (!equity.length) return;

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
      _showKillSwitchBanner(null, data.daily_loss_limit);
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

// Reload equity curve on stats refresh
document.getElementById('refreshStats')?.addEventListener('click', () => { loadStats(); loadEquityCurve(); });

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
      const ts = pt.timestamp.replace(' ', 'T');
      const d = new Date(ts);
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

// Boot: load model status and OI heatmap
loadModelStatus();
loadOiHeatmap();
setInterval(loadModelStatus, 60000);  // refresh model status every 60s
