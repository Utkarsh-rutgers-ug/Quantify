// drawChart(el, {series, markers, yFormat, onRange, reset})
//
//   series   [{name, color, points: [[ms, value], ...]}]  points sorted by time; a null value
//            breaks the line, and so does a step longer than `gap` ms (default 5x the usual step)
//   markers  [{t, label, color}]  vertical lines at time t
//   yFormat  value => text, for the axis and the readout
//   onRange  (startMs, endMs) => ...  called shortly after the viewer zooms or pans
//   reset    true to show everything again; otherwise a zoomed view survives a redraw
//
// el needs class "time-chart" (quantify.css), and quantify.js must be loaded first.
// Call again with new data to redraw. drawChart.range(el) is [startMs, endMs] while el is
// zoomed in, otherwise null.
// Drag selects a range, ctrl/cmd + wheel zooms, shift + drag or sideways scroll pans,
// double-click shows everything.

// Wrapped so the helper names stay out of the page's globals.
const drawChart = (() => {

const charts = new WeakMap();
let count = 0;
// [milliseconds, days, months] between axis labels
const STEPS = [[1e3], [5e3], [15e3], [3e4], [6e4], [3e5], [9e5], [18e5], [36e5], [108e5], [216e5], [432e5],
  [0, 1], [0, 2], [0, 7], [0, 0, 1], [0, 0, 3], [0, 0, 6], [0, 0, 12], [0, 0, 24], [0, 0, 60], [0, 0, 120]];

function drawChart(el, opts) {
  let c = charts.get(el);
  if (!c) {
    c = {el, clip: "time-chart-clip-" + ++count};
    charts.set(el, c);
    listen(c);
  }
  c.series = (opts.series || []).filter(s => s.points.length).map(s => {
    const step = usualStep(s.points);
    return {name: s.name, color: s.color || "var(--green)", points: s.points, step, gap: s.gap || 5 * step};
  });
  c.markers = opts.markers || [];
  c.yFormat = opts.yFormat || (v => v.toLocaleString(undefined, {maximumFractionDigits: 2}));
  c.onRange = opts.onRange;
  c.min = Math.min(...c.series.map(s => s.points[0][0]));
  c.max = Math.max(...c.series.map(s => s.points.at(-1)[0]));
  if (c.min === c.max) { c.min -= 6e4; c.max += 6e4; }
  if (opts.reset || !c.zoomed || c.t1 <= c.min || c.t0 >= c.max) {
    c.t0 = c.min; c.t1 = c.max; c.zoomed = false;
  }
  render(c);
}

function usualStep(points) {
  const steps = [];
  for (let i = 1; i < points.length; i++) steps.push(points[i][0] - points[i - 1][0]);
  steps.sort((a, b) => a - b);
  return steps[steps.length >> 1] || Infinity;
}

// index of the first point later than t
function firstAfter(points, t) {
  let lo = 0, hi = points.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid][0] > t) hi = mid; else lo = mid + 1;
  }
  return lo;
}

function niceStep(raw) {
  const unit = 10 ** Math.floor(Math.log10(raw)), f = raw / unit;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * unit;
}

// Label times fall on local clock boundaries (midnight, the 1st of a month), so a label
// always names the local day or month that starts at its grid line.
function timeTicks(t0, t1, count) {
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
      months >= 12 ? at.getFullYear()
      : months ? at.toLocaleDateString(undefined, {month: "short", year: "numeric"})
      : midnight ? at.toLocaleDateString(undefined, {month: "short", day: "numeric"})
      : at.toLocaleTimeString(undefined, ms < 6e4 ? {hour: "numeric", minute: "2-digit", second: "2-digit"} : {hour: "numeric", minute: "2-digit"})});
  }
  return ticks;
}

// One pixel column keeps only its lowest and highest point, so 20,000 points cost about as much as 2,000.
function linePath(s, from, to, x, y) {
  let d = "", column = null, lo = null, hi = null, last = null, drawing = false;
  const flush = () => {
    if (!lo) return;
    for (const p of lo === hi ? [lo] : lo[0] < hi[0] ? [lo, hi] : [hi, lo]) {
      const at = x(p[0]).toFixed(1) + " " + y(p[1]).toFixed(1);
      // h0 makes a point with no neighbours show as a dot
      d += drawing ? "L" + at : "M" + at + "h0";
      drawing = true;
    }
    lo = hi = null;
  };
  for (let i = from; i < to; i++) {
    const p = s.points[i];
    if (p[1] == null || (last !== null && p[0] - last > s.gap)) { flush(); drawing = false; last = null; }
    if (p[1] == null) continue;
    const px = Math.round(x(p[0]));
    if (px !== column) { flush(); column = px; }
    if (!lo || p[1] < lo[1]) lo = p;
    if (!hi || p[1] > hi[1]) hi = p;
    last = p[0];
  }
  flush();
  return d;
}

function render(c) {
  const el = c.el, W = el.clientWidth, H = el.clientHeight;
  if (!W || !H) return;
  if (!c.series.length) {
    el.innerHTML = '<div class="time-chart-empty">No data to show</div>';
    return;
  }
  const L = c.L = 8, R = c.R = W - 70, T = c.T = 22, B = c.B = H - 20;
  const x = c.x = t => L + (t - c.t0) / (c.t1 - c.t0) * (R - L);

  let lo = Infinity, hi = -Infinity;
  const slices = c.series.map(s => {
    const from = Math.max(0, firstAfter(s.points, c.t0) - 1), to = Math.min(s.points.length, firstAfter(s.points, c.t1) + 1);
    for (let i = from; i < to; i++) {
      const v = s.points[i][1];
      if (v == null) continue;
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
    return [from, to];
  });
  if (lo > hi) { lo = 0; hi = 1; }
  const pad = (hi - lo) * 0.06 || Math.abs(hi) * 0.01 || 1;
  lo -= pad; hi += pad;
  const y = c.y = v => B - (v - lo) / (hi - lo) * (B - T);

  let svg = `<svg width="${W}" height="${H}"><clipPath id="${c.clip}"><rect x="${L}" y="${T - 2}" width="${R - L}" height="${B - T + 4}"/></clipPath>`;
  const yStep = niceStep((hi - lo) / Math.max(2, (B - T) / 40));
  for (let v = Math.ceil(lo / yStep) * yStep; v <= hi; v += yStep) {
    svg += `<line class="grid" x1="${L}" x2="${R}" y1="${y(v)}" y2="${y(v)}"/>
      <text class="chart-axis-label" x="${R + 6}" y="${y(v) + 3}">${escapeHTML(c.yFormat(v))}</text>`;
  }
  for (const tick of timeTicks(c.t0, c.t1, Math.max(2, (R - L) / 90))) {
    const at = x(tick.t), anchor = at < L + 30 ? "start" : at > R - 30 ? "end" : "middle";
    svg += `<line class="grid" x1="${at}" x2="${at}" y1="${T}" y2="${B}"/>
      <text class="chart-axis-label" x="${at}" y="${B + 14}" text-anchor="${anchor}">${escapeHTML(tick.label)}</text>`;
  }
  let free = L;
  for (const m of c.markers) {
    if (m.t < c.t0 || m.t > c.t1) continue;
    const at = x(m.t), color = m.color || "var(--amber)", width = String(m.label || "").length * 6.2;
    svg += `<line class="marker" stroke="${color}" x1="${at}" x2="${at}" y1="${T}" y2="${B}"/>`;
    const left = at + 4 + width > R ? at - 4 - width : at + 4;
    if (m.label && left >= free) {
      svg += `<text class="chart-axis-label" style="fill:${color}" x="${left}" y="${T + 10}">${escapeHTML(m.label)}</text>`;
      free = left + width + 4;
    }
  }
  c.series.forEach((s, i) => {
    svg += `<path class="line" clip-path="url(#${c.clip})" stroke="${s.color}" d="${linePath(s, ...slices[i], x, y)}"/>`;
  });
  el.innerHTML = svg + '<g class="hover"></g><rect class="select" height="0"/></svg><div class="time-chart-readout"></div>';
  readout(c);
}

// The strip above the plot: series names, plus the time and values under the pointer.
function readout(c, t, values = []) {
  const time = t == null ? "" : `<span>${new Date(t).toLocaleString(undefined, {year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit"})}</span>`;
  const near = t == null ? [] : c.markers.filter(m => m.label && Math.abs(c.x(m.t) - c.x(t)) < 6);
  c.el.querySelector(".time-chart-readout").innerHTML = time + c.series.map((s, i) =>
    `<span><i class="legend-dot" style="background:${s.color}"></i>${escapeHTML(s.name || "")}${t == null ? "" : " " + escapeHTML(values[i] ? c.yFormat(values[i][1]) : "—")}</span>`
  ).join("") + near.map(m => `<span style="color:${m.color || "var(--amber)"}">${escapeHTML(m.label)}</span>`).join("");
}

function hover(c, t) {
  // A series shows a value only from a point at the pointer: within its usual step, or six
  // pixels where the points are packed closer than that. Further away it shows a dash.
  const pixels = 6 * (c.t1 - c.t0) / (c.R - c.L);
  const nearest = (s, t) => {
    const i = firstAfter(s.points, t), reach = Math.max(Number.isFinite(s.step) ? s.step : 0, pixels);
    return [s.points[i - 1], s.points[i]]
      .filter(p => p && p[1] != null && Math.abs(p[0] - t) <= reach)
      .sort((p, q) => Math.abs(p[0] - t) - Math.abs(q[0] - t))[0];
  };
  const snap = c.series.map(s => nearest(s, t)).filter(Boolean).sort((p, q) => Math.abs(p[0] - t) - Math.abs(q[0] - t))[0];
  if (snap) t = snap[0];
  const values = c.series.map(s => nearest(s, t));
  c.el.querySelector(".hover").innerHTML = `<line class="cross" x1="${c.x(t)}" x2="${c.x(t)}" y1="${c.T}" y2="${c.B}"/>` +
    values.map((p, i) => p ? `<circle cx="${c.x(p[0])}" cy="${c.y(p[1])}" r="3" fill="${c.series[i].color}"/>` : "").join("");
  readout(c, t, values);
}

function setRange(c, start, end) {
  const span = Math.min(Math.max(end - start, 1000), c.max - c.min);
  start = Math.min(Math.max(start, c.min), c.max - span);
  if (start === c.t0 && start + span === c.t1) return;
  c.t0 = start; c.t1 = start + span;
  c.zoomed = span < c.max - c.min;
  render(c);
  clearTimeout(c.timer);
  if (c.onRange) c.timer = setTimeout(() => c.onRange(c.t0, c.t1), 200);
}

function listen(c) {
  const el = c.el;
  const timeAt = e => {
    const px = Math.min(Math.max(e.clientX - el.getBoundingClientRect().left, c.L), c.R);
    return c.t0 + (px - c.L) / (c.R - c.L) * (c.t1 - c.t0);
  };
  const zoom = (t, factor) => setRange(c, t - (t - c.t0) * factor, t + (c.t1 - t) * factor);
  let drag = null;

  el.addEventListener("pointerdown", e => {
    if (e.button || !c.series.length) return;
    drag = {t: timeAt(e), x: e.clientX, pan: e.shiftKey, t0: c.t0, t1: c.t1};
    el.setPointerCapture(e.pointerId);
  });
  el.addEventListener("pointermove", e => {
    if (!c.series.length) return;
    if (!drag) return hover(c, timeAt(e));
    if (drag.pan) {
      const moved = (drag.x - e.clientX) / (c.R - c.L) * (drag.t1 - drag.t0);
      return setRange(c, drag.t0 + moved, drag.t1 + moved);
    }
    const a = c.x(drag.t), b = c.x(timeAt(e)), box = el.querySelector(".select");
    box.setAttribute("x", Math.min(a, b));
    box.setAttribute("y", c.T);
    box.setAttribute("width", Math.abs(a - b));
    box.setAttribute("height", c.B - c.T);
  });
  el.addEventListener("pointerup", e => {
    if (!drag) return;
    const t = timeAt(e), selected = !drag.pan && Math.abs(e.clientX - drag.x) > 4;
    if (!drag.pan) el.querySelector(".select").setAttribute("height", 0);
    if (selected) setRange(c, Math.min(drag.t, t), Math.max(drag.t, t));
    drag = null;
  });
  el.addEventListener("pointercancel", () => { drag = null; render(c); });
  el.addEventListener("pointerleave", () => { if (!drag && c.series.length) { el.querySelector(".hover").innerHTML = ""; readout(c); } });
  el.addEventListener("dblclick", () => { if (c.series.length) setRange(c, c.min, c.max); });

  // A plain wheel is left alone so the page scrolls.
  el.addEventListener("wheel", e => {
    if (!c.series.length) return;
    const lines = e.deltaMode ? 16 : 1;
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      zoom(timeAt(e), Math.exp(e.deltaY * lines * 0.005));
    } else if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
      e.preventDefault();
      const moved = e.deltaX * lines / (c.R - c.L) * (c.t1 - c.t0);
      setRange(c, c.t0 + moved, c.t1 + moved);
    }
  }, {passive: false});

  new ResizeObserver(() => render(c)).observe(el);
}

drawChart.range = el => {
  const c = charts.get(el);
  return c && c.zoomed ? [c.t0, c.t1] : null;
};

return drawChart;
})();
