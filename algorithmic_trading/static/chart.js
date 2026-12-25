// drawChart(el, {series, markers, yFormat, onRange, reset})
//
//   series   [{name, color, points: [[ms, value], ...], gap, fill, dash, width}]  points sorted by time. A null
//            value breaks the line, and so does a step longer than gap ms (default 5x the usual step). fill shades
//            the area under the line; dash, e.g. [5, 4], tells a comparison line apart without relying on colour;
//            width (default 1.6) makes one line stand out.
//   markers  [{t, label, color}]  vertical lines at time t
//   yFormat  value => text, for the axis and the readout
//   onRange  (startMs, endMs) => ...  called once the view settles on a new window
//   reset    true to show everything again; otherwise the view survives a redraw
//
// el gets class "chart" (quantify.css); quantify.js and shell.js load first. Call again with new data to redraw.
// drawChart.range(el) is [startMs, endMs] while el is zoomed in, otherwise null.
//
// Time runs like a scroll. The past rolls up at the left edge, curving away and fading in proportion to the
// history hidden there; the recent end always lies flat, so the newest prices are never squeezed. Scrolling back
// unrolls older prices from the left while newer ones slide off the right as on any chart. With everything in
// view the chart is flat. The chart's Flat switch, or the command bar, turns the roll off for every chart.
//
// Drag scrolls, shift-drag picks a stretch to zoom into, pinch or ctrl/cmd + wheel zooms, a sideways
// swipe scrolls, a click pins the nearest sample of any line, double-click shows everything. Focused: arrows step
// through the samples, shift + arrows scroll, + and - zoom, Home and End go to the ends, 0 shows everything,
// Escape lets go.

const drawChart = (() => {

const CORE = 0.5;       // share of each half of the window kept straight: the middle half reads true
const BEND = 1.52;      // how far a rim turns at most, in radians: just short of a quarter turn
const HIDDEN = 0.15;    // a rim bends fully once this share of a window lies hidden past it
const charts = new WeakMap();
const live = new Set();
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
// [milliseconds, days, months] between axis labels
const STEPS = [[1e3], [5e3], [15e3], [3e4], [6e4], [3e5], [9e5], [18e5], [36e5], [108e5], [216e5], [432e5],
  [0, 1], [0, 2], [0, 7], [0, 0, 1], [0, 0, 3], [0, 0, 6], [0, 0, 12], [0, 0, 24], [0, 0, 60], [0, 0, 120]];
const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);
const HELP = "Drag to scroll, shift-drag to zoom into a stretch, pinch or ctrl-scroll to zoom, double-click for everything. " +
  "Keys: arrows step through samples, shift and arrows scroll, plus and minus zoom, Home and End go to the ends, 0 shows everything, Escape lets go.";
let charted = 0;
let flat = shell.chartsFlat();

// ---------- the scroll ----------

// One side of the scroll. u runs from 0 at the middle of the window to 1 at its edge; the result is the position
// across the screen in the same units. Straight up to CORE, then round a circle of the same slope, turning a
// radians by the edge. Past the edge it carries on along the tangent, which only matters for clipping.
function bend(u, a){
  if (a < 1e-3 || u <= CORE) return u;
  const rim = 1 - CORE;
  if (u >= 1) return CORE + rim * Math.sin(a) / a + (u - 1) * Math.cos(a);
  return CORE + rim * Math.sin(a * (u - CORE) / rim) / a;
}
function unbend(p, a){
  if (a < 1e-3 || p <= CORE) return p;
  const rim = 1 - CORE, edge = CORE + rim * Math.sin(a) / a;
  if (p >= edge) return 1 + (p - edge) / Math.max(Math.cos(a), 1e-3);
  return CORE + rim * Math.asin(clamp((p - CORE) * a / rim, -1, 1)) / a;
}
// How much light reaches a point as it turns away round the rim.
function light(u, a){
  if (a < 1e-3 || u <= CORE) return 1;
  return Math.max(0.04, Math.cos(a * Math.min(1, (u - CORE) / (1 - CORE)))) ** 1.1;
}

function geometry(c){
  const span = c.t1 - c.t0, half = span / 2, mid = c.t0 + half;
  const aL = BEND * c.bend * clamp((c.t0 - c.min) / (HIDDEN * span), 0, 1);
  const aR = 0;   // the recent end never rolls
  const left = bend(1, aL), scale = (c.R - c.L) / (left + bend(1, aR));
  return {
    span, aL, aR, scale,
    rate: half / scale,   // milliseconds per pixel in the straight middle
    x: t => { const u = (t - mid) / half; return c.L + (left + (u < 0 ? -bend(-u, aL) : bend(u, aR))) * scale; },
    t: x => { const p = (x - c.L) / scale - left; return mid + half * (p < 0 ? -unbend(-p, aL) : unbend(p, aR)); },
    light: t => { const u = (t - mid) / half; return u < 0 ? light(-u, aL) : light(u, aR); },
  };
}

// ---------- drawing ----------

function drawChart(el, opts){
  let c = charts.get(el);
  if (!c) c = setup(el);
  const before = {min: c.min, max: c.max, t0: c.t0, t1: c.t1};
  c.series = (opts.series || []).filter(s => s.points.some(p => p[1] != null)).map(s => {
    const step = usualStep(s.points);
    return {name: s.name, color: s.color || "var(--up)", points: s.points, step, gap: s.gap || 5 * step, fill: s.fill, dash: s.dash, width: s.width};
  });
  // every sample time of every line, so a click or an arrow key lands on whichever line has a sample there
  c.times = [...new Set(c.series.flatMap(s => s.points.filter(p => p[1] != null).map(p => p[0])))].sort((a, b) => a - b).map(t => [t]);
  c.markers = opts.markers || [];
  c.yFormat = opts.yFormat || (v => v.toLocaleString(undefined, {maximumFractionDigits: 2}));
  c.onRange = opts.onRange;
  if (c.series.length) {
    c.min = Math.min(...c.series.map(s => s.points[0][0]));
    c.max = Math.max(...c.series.map(s => s.points.at(-1)[0]));
    if (c.min === c.max) { c.min -= 6e4; c.max += 6e4; }
  }
  const following = before.t1 >= before.max - 1;   // the view ran to the newest point, so it keeps doing so
  if (opts.reset || !c.zoomed || before.t1 == null || c.t1 <= c.min || c.t0 >= c.max) {
    [c.t0, c.t1] = [c.min, c.max];
    c.lo = c.hi = null;
    c.goal = null;
    c.pinned = null;
  } else if (following && c.max > before.max) {
    [c.t0, c.t1] = fit(c, c.t0 + c.max - before.max, c.t1 + c.max - before.max);
  } else {
    [c.t0, c.t1] = fit(c, c.t0, c.t1);
  }
  c.zoomed = c.t1 - c.t0 < (c.max - c.min) * 0.999;
  c.told = [c.t0, c.t1];    // a window the data chose, not the viewer, needs no fetch
  c.emptyEl.hidden = c.series.length > 0;
  const values = c.series.flatMap(s => s.points.map(p => p[1]).filter(v => v != null));
  c.ctx.font = `500 11px ${c.mono}`;
  const widest = Math.max(...[Math.min(...values), Math.max(...values)].filter(Number.isFinite).map(v => c.ctx.measureText(c.yFormat(v)).width), 30);
  const axisW = clamp(Math.ceil(widest) + 22, 56, 120);
  if (axisW !== c.axisW) { c.axisW = axisW; size(c); }
  schedule(c);
}

function usualStep(points){
  const steps = [];
  for (let i = 1; i < points.length; i++) steps.push(points[i][0] - points[i - 1][0]);
  steps.sort((a, b) => a - b);
  return steps[steps.length >> 1] || Infinity;
}

// index of the first point later than t
function firstAfter(points, t){
  let lo = 0, hi = points.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid][0] > t) hi = mid; else lo = mid + 1;
  }
  return lo;
}

function niceStep(raw){
  const unit = 10 ** Math.floor(Math.log10(raw)), f = raw / unit;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * unit;
}

// Label times fall on local clock boundaries (midnight, the 1st of a month), so a label always names the
// local day or month that starts at its grid line.
function timeTicks(t0, t1, count){
  const step = STEPS.find(([ms = 0, days = 0, months = 0]) => (t1 - t0) / (ms + days * DAY + months * 30.44 * DAY) <= count) || STEPS.at(-1);
  const [ms = 0, days = 0, months = 0] = step;
  const d = new Date(t0), years = Math.max(1, months / 12);
  const base = months ? [d.getFullYear() - d.getFullYear() % years, 0, 1] : [d.getFullYear(), d.getMonth(), d.getDate()];
  const ticks = [];
  // start an hour early in case a clock change sits between midnight and t0
  for (let k = ms ? Math.max(0, Math.floor((t0 - new Date(...base) - 36e5) / ms)) : 0; ; k++) {
    const at = new Date(base[0], base[1] + k * months, base[2] + k * days, 0, 0, 0, k * ms);
    if (at > t1) break;
    if (at < t0) continue;
    const midnight = !(at.getHours() || at.getMinutes() || at.getSeconds());
    ticks.push({t: at.getTime(), label:
      months >= 12 ? String(at.getFullYear())
      : months ? at.toLocaleDateString(undefined, {month: "short", year: "numeric"})
      : midnight ? at.toLocaleDateString(undefined, {month: "short", day: "numeric"})
      : at.toLocaleTimeString(undefined, ms < 6e4 ? {hour: "numeric", minute: "2-digit", second: "2-digit"} : {hour: "numeric", minute: "2-digit"})});
  }
  return ticks;
}

// Colours come from the theme: "var(--up)" reads a custom property and "series:3" the theme's fourth series
// colour, so a theme change only clears this cache.
function color(c, value){
  if (!c.colors.has(value)) {
    const name = /^var\((--[\w-]+)\)$/.exec(value), series = /^series:(\d+)$/.exec(value);
    const list = series && getComputedStyle(c.el).getPropertyValue("--series").trim().split(/\s+/);
    c.colors.set(value, name ? getComputedStyle(c.el).getPropertyValue(name[1]).trim()
      : series ? list[Number(series[1]) % list.length] : value);
  }
  return c.colors.get(value);
}
function alpha(value, a){
  const hex = /^#([\da-f]{3}|[\da-f]{6})$/i.exec(value);
  if (hex) {
    const h = hex[1].length === 3 ? [...hex[1]].map(x => x + x).join("") : hex[1];
    return `rgba(${parseInt(h.slice(0, 2), 16)}, ${parseInt(h.slice(2, 4), 16)}, ${parseInt(h.slice(4, 6), 16)}, ${a})`;
  }
  const rgb = /^rgba?\(([^)]+)\)$/.exec(value);
  return rgb ? `rgba(${rgb[1].split(",").slice(0, 3).join(",")}, ${a})` : value;
}

// The points of one series as screen positions, null where the line breaks. One column of pixels keeps its
// first, lowest, highest and last point, so 20,000 points cost about as much as 2,000.
function trace(s, from, to, x, y){
  const out = [];
  let column = null, first, lo, hi, end, last = null;
  const flush = () => {
    if (!first) return;
    for (const p of [...new Set([first, lo, hi, end])].sort((a, b) => a[0] - b[0])) out.push([x(p[0]), y(p[1]), p]);
    first = lo = hi = end = null;
  };
  for (let i = from; i < to; i++) {
    const p = s.points[i];
    if (p[1] == null || (last !== null && p[0] - last > s.gap)) {
      flush();
      if (out.length && out.at(-1)) out.push(null);
      last = null;
      if (p[1] == null) continue;
    }
    const px = Math.round(x(p[0]));
    if (px !== column) { flush(); column = px; }
    if (!first) first = p;
    if (!lo || p[1] < lo[1]) lo = p;
    if (!hi || p[1] > hi[1]) hi = p;
    end = p;
    last = p[0];
  }
  flush();
  return out;
}

function runs(points){
  const out = [[]];
  for (const p of points) {
    if (p) out.at(-1).push(p);
    else if (out.at(-1).length) out.push([]);
  }
  return out.filter(run => run.length);
}

function render(c){
  const {ctx} = c;
  ctx.setTransform(c.dpr, 0, 0, c.dpr, 0, 0);
  ctx.clearRect(0, 0, c.W, c.H);
  if (!c.series.length || c.R - c.L < 40) { c.readout.innerHTML = ""; c.latest.hidden = true; return; }
  const g = geometry(c);
  const ink = name => color(c, `var(${name})`);
  const font = (size, weight = 500) => `${weight} ${size}px ${c.mono}`;

  // what is on screen, with one point either side so lines run off the edges
  const slices = c.series.map(s => [Math.max(0, firstAfter(s.points, c.t0) - 1), Math.min(s.points.length, firstAfter(s.points, c.t1) + 1)]);
  // The price range follows what is lit, so the dim rolled-up past can't squash what is flat. The samples a
  // line joins to the lit stretch count too, even with no sample inside it: the line between them crosses it.
  let from = c.t0, to = c.t1;
  while (from < to && g.light(from) < 0.4) from += (c.t1 - c.t0) / 256;
  while (to > from && g.light(to) < 0.4) to -= (c.t1 - c.t0) / 256;
  let lo = Infinity, hi = -Infinity;
  for (const s of c.series) {
    const joined = (p, q) => p && q && q[0] - p[0] <= s.gap;
    let a = firstAfter(s.points, from), b = firstAfter(s.points, to);
    if (joined(s.points[a - 1], s.points[a])) a--;
    if (joined(s.points[b - 1], s.points[b])) b++;
    for (let k = a; k < b; k++) {
      const v = s.points[k][1];
      if (v != null) { if (v < lo) lo = v; if (v > hi) hi = v; }
    }
  }
  if (lo > hi) c.series.forEach((s, i) => s.points.slice(...slices[i]).forEach(([, v]) => {
    if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
  }));
  if (lo > hi) { lo = 0; hi = 1; }
  const pad = (hi - lo) * 0.08 || Math.abs(hi) * 0.01 || 1;
  [lo, hi] = [lo - pad, hi + pad];
  if (c.lo == null || reducedMotion.matches) { c.lo = lo; c.hi = hi; }
  else {
    c.lo += (lo - c.lo) * 0.3;
    c.hi += (hi - c.hi) * 0.3;
    if (Math.abs(lo - c.lo) + Math.abs(hi - c.hi) > (hi - lo) * 1e-3) c.moving = true;
    else { c.lo = lo; c.hi = hi; }
  }
  const y = v => c.B - (v - c.lo) / (c.hi - c.lo) * (c.B - c.T);

  // ----- the scroll's surface: grid, areas, lines and marker stems, then lit by the fade -----
  ctx.save();
  ctx.beginPath();
  ctx.rect(c.L, c.T - 4, c.R - c.L, c.B - c.T + 8);
  ctx.clip();
  ctx.lineWidth = 1;
  ctx.strokeStyle = ink("--grid");
  const yStep = niceStep((c.hi - c.lo) / Math.max(2, (c.B - c.T) / 46));
  const yTicks = [];
  for (let v = Math.ceil(c.lo / yStep) * yStep; v <= c.hi; v += yStep) yTicks.push(v);
  ctx.beginPath();
  for (const v of yTicks) { ctx.moveTo(c.L, Math.round(y(v)) + .5); ctx.lineTo(c.R, Math.round(y(v)) + .5); }
  const xTicks = timeTicks(c.t0, c.t1, Math.max(2, (c.R - c.L) / 96));
  for (const tick of xTicks) { const at = Math.round(g.x(tick.t)) + .5; ctx.moveTo(at, c.T); ctx.lineTo(at, c.B); }
  ctx.stroke();

  const traces = c.series.map((s, i) => trace(s, ...slices[i], g.x, y));
  c.series.forEach((s, i) => {
    if (!s.fill) return;
    const shade = ctx.createLinearGradient(0, c.T, 0, c.B);
    shade.addColorStop(0, alpha(color(c, s.color), 0.22));
    shade.addColorStop(1, alpha(color(c, s.color), 0));
    ctx.fillStyle = shade;
    for (const run of runs(traces[i])) {
      ctx.beginPath();
      ctx.moveTo(run[0][0], c.B);
      for (const [px, py] of run) ctx.lineTo(px, py);
      ctx.lineTo(run.at(-1)[0], c.B);
      ctx.closePath();
      ctx.fill();
    }
  });
  c.series.forEach((s, i) => {
    ctx.strokeStyle = color(c, s.color);
    ctx.fillStyle = ctx.strokeStyle;
    ctx.lineWidth = s.width || 1.6;
    ctx.lineJoin = ctx.lineCap = "round";
    ctx.setLineDash(s.dash || []);
    for (const run of runs(traces[i])) {
      if (run.length === 1) { ctx.beginPath(); ctx.arc(run[0][0], run[0][1], 1.8, 0, 2 * Math.PI); ctx.fill(); continue; }
      ctx.beginPath();
      run.forEach(([px, py], k) => k ? ctx.lineTo(px, py) : ctx.moveTo(px, py));
      ctx.stroke();
    }
  });
  ctx.setLineDash([3, 3]);
  ctx.lineWidth = 1;
  const markers = c.markers.filter(m => m.t >= c.t0 && m.t <= c.t1);
  for (const m of markers) {
    const at = Math.round(g.x(m.t)) + .5;
    ctx.strokeStyle = alpha(color(c, m.color || "var(--warn)"), markers.length > 12 ? 0.35 : 0.7);
    ctx.beginPath(); ctx.moveTo(at, c.T); ctx.lineTo(at, c.B); ctx.stroke();
  }
  ctx.setLineDash([]);
  if (c.selection) {
    const [a, b] = c.selection.map(v => clamp(v, c.L, c.R));
    ctx.fillStyle = alpha(ink("--accent"), 0.14);
    ctx.fillRect(Math.min(a, b), c.T, Math.abs(b - a), c.B - c.T);
  }
  ctx.restore();

  // The fade: keep each column of the surface in proportion to the light that reaches it. Everything drawn
  // so far is inside the plot; destination-in clears the rest, and the axes come after.
  if (g.aL > 1e-3 || g.aR > 1e-3) {
    const lit = ctx.createLinearGradient(c.L, 0, c.R, 0);
    for (let k = 0; k <= 32; k++) lit.addColorStop(k / 32, `rgba(0, 0, 0, ${g.light(g.t(c.L + (c.R - c.L) * k / 32)).toFixed(3)})`);
    ctx.save();
    ctx.globalCompositeOperation = "destination-in";
    ctx.fillStyle = lit;
    ctx.fillRect(c.L, c.T - 4, c.R - c.L, c.B - c.T + 8);
    ctx.restore();
  }

  // ----- axes: prices on the right, times along the bottom, both kept off each other -----
  const lead = c.series.find(s => s.fill) || (c.series.length === 1 ? c.series[0] : null);
  let k = lead ? firstAfter(lead.points, c.t1) - 1 : -1;
  while (k >= 0 && lead.points[k][1] == null) k--;
  const shown = k >= 0 ? lead.points[k] : null;
  const tagged = shown && shown[1] != null && shown[0] >= c.t0 ? clamp(y(shown[1]), c.T + 8, c.B - 8) : null;
  ctx.font = font(11);
  ctx.textBaseline = "middle";
  ctx.fillStyle = ink("--text-3");
  for (const v of yTicks) if (tagged == null || Math.abs(y(v) - tagged) > 14) ctx.fillText(c.yFormat(v), c.R + 8, y(v));
  const placed = [];
  const free = (a, b) => placed.every(([p, q]) => b + 10 < p || a - 10 > q);
  ctx.textBaseline = "alphabetic";
  for (const tick of xTicks.map(t => ({...t, x: g.x(t.t), lit: g.light(t.t)})).sort((p, q) => q.lit - p.lit)) {
    const w = ctx.measureText(tick.label).width, a = clamp(tick.x - w / 2, c.L, c.R - w);
    if (tick.lit < 0.25 || !free(a, a + w)) continue;
    placed.push([a, a + w]);
    ctx.globalAlpha = Math.max(0.35, tick.lit);
    ctx.fillText(tick.label, a, c.B + 17);
  }
  ctx.globalAlpha = 1;
  placed.length = 0;
  ctx.font = font(10.5, 600);
  for (const m of markers) {
    if (!m.label) continue;
    const w = ctx.measureText(m.label).width, at = g.x(m.t), a = at + 4 + w > c.R ? at - 4 - w : at + 4;
    if (!free(a, a + w)) continue;
    placed.push([a, a + w]);
    ctx.globalAlpha = Math.max(0.3, g.light(m.t));
    ctx.fillStyle = color(c, m.color || "var(--warn)");
    ctx.fillText(m.label, a, c.T + 10);
  }
  ctx.globalAlpha = 1;

  // the newest price in view, tagged on the price axis
  if (tagged != null) {
    ctx.font = font(11, 600);
    const text = c.yFormat(shown[1]), ty = tagged;
    ctx.fillStyle = color(c, lead.color);
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(c.R + 3, ty - 9, c.W - c.R - 8, 18, 4); else ctx.rect(c.R + 3, ty - 9, c.W - c.R - 8, 18);
    ctx.fill();
    ctx.fillStyle = ink("--bg");
    ctx.textBaseline = "middle";
    ctx.fillText(text, c.R + 8, ty + .5);
  }

  // ----- the crosshair -----
  const at = c.pinned ?? (c.hoverX == null ? null : g.t(c.hoverX));
  const values = at == null ? null : c.series.map(s => nearest(s, at, g));
  if (values) {
    const snap = values.filter(Boolean).sort((p, q) => Math.abs(p[0] - at) - Math.abs(q[0] - at))[0];
    const t = c.pinned ?? (snap ? snap[0] : at), cx = Math.round(g.x(t)) + .5, inside = cx >= c.L && cx <= c.R;
    ctx.strokeStyle = ink("--text-2");
    ctx.lineWidth = 1;
    ctx.setLineDash(c.pinned == null ? [2, 3] : []);
    if (inside) { ctx.beginPath(); ctx.moveTo(cx, c.T); ctx.lineTo(cx, c.B); ctx.stroke(); }
    ctx.setLineDash([]);
    values.forEach((p, i) => {
      if (!p || !inside) return;
      ctx.fillStyle = ink("--panel");
      ctx.beginPath(); ctx.arc(g.x(p[0]), y(p[1]), 4.5, 0, 2 * Math.PI); ctx.fill();
      ctx.fillStyle = color(c, c.series[i].color);
      ctx.beginPath(); ctx.arc(g.x(p[0]), y(p[1]), 3, 0, 2 * Math.PI); ctx.fill();
    });
    readout(c, t, values);
  } else {
    readout(c);
  }
  c.latest.hidden = !(c.zoomed && c.max - c.t1 > (c.t1 - c.t0) * 0.02);
}

// A series shows a value only from a sample under the pointer: within its usual step, or eight pixels on screen
// where samples are packed closer than that. Further away, across a gap, it shows a dash.
function nearest(s, t, g){
  const i = firstAfter(s.points, t), px = g.x(t);
  return [s.points[i - 1], s.points[i]]
    .filter(p => p && p[1] != null && (Math.abs(g.x(p[0]) - px) <= 8 || Math.abs(p[0] - t) <= (Number.isFinite(s.step) ? s.step : 0)))
    .sort((p, q) => Math.abs(p[0] - t) - Math.abs(q[0] - t))[0];
}

function readout(c, t, values){
  const swatch = s => `<i style="background:${color(c, s.color)}"></i>`;
  if (t == null) {
    c.readout.innerHTML = c.series.map(s => `<span>${swatch(s)}${escapeHTML(s.name || "")}</span>`).join("");
    return;
  }
  const when = new Date(t).toLocaleString(undefined, {year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  const near = c.markers.filter(m => m.label && Math.abs(m.t - t) <= (c.t1 - c.t0) / 200);
  c.readout.innerHTML = `<span><b>${escapeHTML(when)}</b></span>` + c.series.map((s, i) =>
    `<span>${swatch(s)}${escapeHTML(s.name || "")} <b>${values[i] ? escapeHTML(c.yFormat(values[i][1])) : "—"}</b></span>`).join("") +
    near.map(m => `<span style="color:${color(c, m.color || "var(--warn)")}">${escapeHTML(m.label)}</span>`).join("");
}

// ---------- moving the view ----------

function fit(c, t0, t1){
  const full = c.max - c.min;
  const span = clamp(t1 - t0, Math.min(1000, full), full);
  const start = clamp(t0, c.min, c.max - span);
  return [start, start + span];
}

function setView(c, t0, t1, glide){
  [t0, t1] = fit(c, t0, t1);
  if (glide && !reducedMotion.matches) c.goal = [t0, t1];
  else { c.goal = null; [c.t0, c.t1] = [t0, t1]; }
  c.zoomed = t1 - t0 < (c.max - c.min) * 0.999;
  schedule(c);
}

function zoomAt(c, t, factor, glide){
  const [t0, t1] = c.goal || [c.t0, c.t1];
  setView(c, t - (t - t0) * factor, t + (t1 - t) * factor, glide);
}

function panBy(c, ms){
  c.goal = null;
  const before = c.t0;
  setView(c, c.t0 + ms, c.t1 + ms);
  return c.t0 !== before;
}

function schedule(c){
  if (c.frame) return;
  if (!c.moving) c.lastFrame = null;   // from rest, the first frame is a normal one, not the time since the last
  c.frame = requestAnimationFrame(now => step(c, now));
}

function step(c, now){
  c.frame = null;
  const dt = Math.min(48, now - (c.lastFrame || now)) || 16;
  c.lastFrame = now;
  c.moving = false;
  const shape = flat ? 0 : 1;
  if (Math.abs(c.bend - shape) > 1e-3) {
    c.bend = reducedMotion.matches ? shape : c.bend + (shape - c.bend) * Math.min(1, dt / 90);
    c.moving = true;
  } else c.bend = shape;
  if (c.goal) {
    const k = Math.min(1, dt / 70);
    c.t0 += (c.goal[0] - c.t0) * k;
    c.t1 += (c.goal[1] - c.t1) * k;
    if (Math.abs(c.goal[0] - c.t0) + Math.abs(c.goal[1] - c.t1) < (c.goal[1] - c.goal[0]) * 1e-4) { [c.t0, c.t1] = c.goal; c.goal = null; }
    else c.moving = true;
  }
  if (c.velocity) {
    const moved = panBy(c, -c.velocity * dt * geometry(c).rate);
    c.velocity *= 0.94 ** (dt / 16);
    if (!moved || Math.abs(c.velocity) < 0.02) c.velocity = 0;
    else c.moving = true;
  }
  render(c);
  if (c.moving) schedule(c);
  else settle(c);
}

// Tell the page once the view stops on a new window, so it can fetch that stretch in full.
function settle(c){
  if (c.drag || !c.onRange || (c.told && c.told[0] === c.t0 && c.told[1] === c.t1)) return;
  clearTimeout(c.timer);
  c.timer = setTimeout(() => {
    if (c.drag || c.goal || c.velocity) return;
    c.told = [c.t0, c.t1];
    c.onRange(c.t0, c.t1);
  }, 200);
}

// ---------- setting up one chart ----------

function setup(el){
  el.innerHTML = `<canvas></canvas><div class="chart-readout"></div>
    <div class="chart-tools">
      <div class="seg" role="group" aria-label="Chart shape">
        <button type="button" data-shape="scroll">Scroll</button><button type="button" data-shape="flat">Flat</button></div>
      <button type="button" class="btn btn-sm btn-quiet btn-icon" data-zoom="1.6" aria-label="Zoom out">−</button>
      <button type="button" class="btn btn-sm btn-quiet btn-icon" data-zoom="0.62" aria-label="Zoom in">+</button>
      <button type="button" class="btn btn-sm btn-quiet" data-all>All</button>
    </div>
    <button type="button" class="btn btn-sm chart-latest" hidden>Latest →</button>
    <div class="chart-empty" hidden>No data to show</div>
    <div class="sr-only" aria-live="polite"></div><div class="sr-only" id="chart-help-${++charted}">${HELP}</div>`;
  el.tabIndex = 0;
  el.setAttribute("role", "group");
  el.setAttribute("aria-roledescription", "chart");
  el.setAttribute("aria-describedby", `chart-help-${charted}`);
  if (!el.hasAttribute("aria-label")) el.setAttribute("aria-label", "Chart");
  const c = {
    el, canvas: el.querySelector("canvas"), readout: el.querySelector(".chart-readout"), latest: el.querySelector(".chart-latest"),
    emptyEl: el.querySelector(".chart-empty"), say: el.querySelector("[aria-live]"),
    series: [], times: [], markers: [], colors: new Map(), bend: flat ? 0 : 1, pointers: new Map(), axisW: 70,
    min: 0, max: 1, t0: null, t1: null, L: 0, R: 0, T: 0, B: 0, W: 0, H: 0, dpr: 1,
  };
  c.ctx = c.canvas.getContext("2d");
  c.mono = getComputedStyle(el).getPropertyValue("--mono").trim() || "monospace";
  charts.set(el, c);
  live.add(c);
  showShape(c);
  listen(c);
  return c;
}

function size(c){
  c.W = c.el.clientWidth;
  c.H = c.el.clientHeight;
  c.dpr = window.devicePixelRatio || 1;
  c.canvas.width = Math.round(c.W * c.dpr);
  c.canvas.height = Math.round(c.H * c.dpr);
  // a narrow chart's readout wraps onto more lines, so its plot starts lower
  [c.L, c.R, c.T, c.B] = [14, c.W - c.axisW, c.W < 520 ? 60 : 42, c.H - 26];
}

function showShape(c){
  for (const b of c.el.querySelectorAll("[data-shape]")) b.setAttribute("aria-pressed", String((b.dataset.shape === "flat") === flat));
}

function timeAt(c, e){
  return geometry(c).t(clamp(e.clientX - c.el.getBoundingClientRect().left, c.L, c.R));
}

function pin(c, t){
  if (!c.times.length) return;
  const i = clamp(firstAfter(c.times, t), 1, c.times.length) - 1;
  c.pinned = [c.times[i], c.times[i + 1]].filter(Boolean).sort((a, b) => Math.abs(a[0] - t) - Math.abs(b[0] - t))[0][0];
  if (c.pinned < c.t0 || c.pinned > c.t1) {
    const half = (c.t1 - c.t0) / 2;
    setView(c, c.pinned - half, c.pinned + half, true);
  }
  const g = geometry(c);
  c.say.textContent = new Date(c.pinned).toLocaleString() + c.series.map(s => {
    const q = nearest(s, c.pinned, g);
    return q ? `, ${s.name} ${c.yFormat(q[1])}` : "";
  }).join("");
  schedule(c);
}

function listen(c){
  const el = c.el;
  new ResizeObserver(() => { size(c); render(c); }).observe(el);

  el.querySelector(".chart-tools").addEventListener("click", e => {
    const shape = e.target.closest("[data-shape]"), zoom = e.target.closest("[data-zoom]");
    if (shape) shell.setChartsFlat(shape.dataset.shape === "flat");
    else if (zoom) zoomAt(c, c.pinned ?? (c.t0 + c.t1) / 2, Number(zoom.dataset.zoom), true);
    else if (e.target.closest("[data-all]")) setView(c, c.min, c.max, true);
  });
  c.latest.addEventListener("click", () => { const span = c.t1 - c.t0; setView(c, c.max - span, c.max, true); });
  for (const part of [el.querySelector(".chart-tools"), c.latest]) part.addEventListener("pointerdown", e => e.stopPropagation());

  el.addEventListener("pointerdown", e => {
    if (e.button || !c.series.length) return;
    c.pointers.set(e.pointerId, e.clientX);
    el.setPointerCapture(e.pointerId);
    c.velocity = 0;
    c.goal = null;
    if (c.pointers.size === 2) {
      const [a, b] = [...c.pointers.values()];
      c.drag = {pinch: Math.abs(a - b) || 1, view: [c.t0, c.t1], mid: geometry(c).t((a + b) / 2 - el.getBoundingClientRect().left)};
      return;
    }
    c.drag = {last: e.clientX, time: e.timeStamp, start: e.timeStamp, select: e.shiftKey, v: 0, moved: 0};
    if (e.shiftKey) { const x = e.clientX - el.getBoundingClientRect().left; c.selection = [x, x]; el.classList.add("selecting"); }
  });

  el.addEventListener("pointermove", e => {
    const left = el.getBoundingClientRect().left;
    if (!c.drag) { c.hoverX = e.clientX - left >= c.L && e.clientX - left <= c.R ? e.clientX - left : null; schedule(c); return; }
    if (!c.pointers.has(e.pointerId)) return;
    c.pointers.set(e.pointerId, e.clientX);
    if (c.drag.pinch) {
      const [a, b] = [...c.pointers.values()], factor = c.drag.pinch / (Math.abs(a - b) || 1), [t0, t1] = c.drag.view;
      setView(c, c.drag.mid - (c.drag.mid - t0) * factor, c.drag.mid + (t1 - c.drag.mid) * factor);
      return;
    }
    const dx = e.clientX - c.drag.last;
    c.drag.moved += Math.abs(dx);
    if (c.drag.select) { c.selection[1] = e.clientX - left; schedule(c); return; }
    if (c.drag.moved > 3) el.classList.add("dragging");
    panBy(c, -dx * geometry(c).rate);
    const elapsed = Math.max(1, e.timeStamp - c.drag.time);
    c.drag.v = 0.7 * (dx / elapsed) + 0.3 * c.drag.v;
    c.drag.last = e.clientX;
    c.drag.time = e.timeStamp;
  });

  const end = e => {
    c.pointers.delete(e.pointerId);
    if (!c.drag) return;
    const drag = c.drag;
    if (drag.pinch) { c.drag = null; schedule(c); return; }   // the first finger up ends a pinch; the other only hovers
    c.drag = null;
    el.classList.remove("dragging", "selecting");
    if (drag.select) {
      const picked = c.selection;
      c.selection = null;
      if (e.type === "pointerup" && picked && Math.abs(picked[1] - picked[0]) > 4) {
        const [a, b] = picked.map(x => geometry(c).t(clamp(x, c.L, c.R)));
        setView(c, Math.min(a, b), Math.max(a, b), true);
      } else schedule(c);
    } else if (drag.moved <= 3 && e.type === "pointerup" && e.timeStamp - drag.start < 400) {
      if (c.pinned != null && Math.abs(geometry(c).x(c.pinned) - (e.clientX - el.getBoundingClientRect().left)) < 8) { c.pinned = null; schedule(c); }
      else pin(c, timeAt(c, e));
    } else if (!reducedMotion.matches && e.timeStamp - drag.time < 80 && Math.abs(drag.v) > 0.05) {
      c.velocity = drag.v;
      schedule(c);
    } else {
      schedule(c);
    }
  };
  el.addEventListener("pointerup", end);
  el.addEventListener("pointercancel", end);
  el.addEventListener("pointerleave", () => { if (!c.drag) { c.hoverX = null; schedule(c); } });
  el.addEventListener("dblclick", e => {
    if (c.series.length && !e.target.closest(".chart-tools, .chart-latest")) { c.pinned = null; setView(c, c.min, c.max, true); }
  });

  // A plain wheel is left alone so the page scrolls.
  el.addEventListener("wheel", e => {
    if (!c.series.length) return;
    const lines = e.deltaMode ? 16 : 1;
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      c.velocity = 0;
      zoomAt(c, timeAt(c, e), Math.exp(e.deltaY * lines * 0.01));
    } else if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
      e.preventDefault();
      c.velocity = 0;
      panBy(c, e.deltaX * lines * geometry(c).rate);
    }
  }, {passive: false});

  el.addEventListener("keydown", e => {
    if (!c.series.length || e.target !== el || e.metaKey || e.ctrlKey || e.altKey) return;
    const span = c.t1 - c.t0, points = c.times;
    // the first press pins the sample nearest the middle; later presses step on from the pinned one
    const here = clamp(firstAfter(points, c.pinned ?? (c.t0 + c.t1) / 2) - 1, 0, points.length - 1);
    const by = c.pinned == null ? 0 : 1;
    const go = {
      ArrowLeft: () => e.shiftKey ? setView(c, c.t0 - span * 0.2, c.t1 - span * 0.2, true) : pin(c, points[Math.max(0, here - by)][0]),
      ArrowRight: () => e.shiftKey ? setView(c, c.t0 + span * 0.2, c.t1 + span * 0.2, true) : pin(c, points[Math.min(points.length - 1, here + by)][0]),
      "+": () => zoomAt(c, c.pinned ?? (c.t0 + c.t1) / 2, 0.62, true),
      "=": () => zoomAt(c, c.pinned ?? (c.t0 + c.t1) / 2, 0.62, true),
      "-": () => zoomAt(c, c.pinned ?? (c.t0 + c.t1) / 2, 1.6, true),
      Home: () => { setView(c, c.min, c.min + span, true); pin(c, points[0][0]); },
      End: () => { setView(c, c.max - span, c.max, true); pin(c, points.at(-1)[0]); },
      0: () => setView(c, c.min, c.max, true),
      Escape: () => { c.pinned = null; schedule(c); },
    }[e.key];
    if (go) { e.preventDefault(); go(); }
  });
}

document.addEventListener("themechange", () => { for (const c of live) { c.colors.clear(); schedule(c); } });
document.addEventListener("chartmode", e => { flat = e.detail.flat; for (const c of live) { showShape(c); schedule(c); } });
document.addEventListener("chartreset", () => { for (const c of live) if (c.series.length) { c.pinned = null; setView(c, c.min, c.max, true); } });

drawChart.range = el => {
  const c = charts.get(el);
  return c && c.zoomed ? [c.t0, c.t1] : null;
};

return drawChart;
})();
