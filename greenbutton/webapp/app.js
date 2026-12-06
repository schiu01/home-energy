"use strict";
/* Home Energy dashboard: overview, plan what-if and time-shift what-if.
   Data: window.GB_DATA (inlined in the standalone report) or data.json (web). */

// =====================================================================  utilities
const NS = "http://www.w3.org/2000/svg";
const $ = id => document.getElementById(id);
const ROOT = () => document.querySelector(".viz-root");
const css = v => getComputedStyle(ROOT()).getPropertyValue(v).trim();
const fmt = (x, d = 1) => x == null || isNaN(x) ? "–" : x.toLocaleString("en-CA", {minimumFractionDigits: d, maximumFractionDigits: d});
const money = (x, d = 2) => (x < 0 ? "−$" : "$") + Math.abs(x).toLocaleString("en-CA", {minimumFractionDigits: d, maximumFractionDigits: d});
const signedMoney = x => (x > 0.005 ? "+" : x < -0.005 ? "−" : "") + "$" + Math.abs(x).toLocaleString("en-CA", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const pct = (x, d = 0) => (x > 0 ? "+" : x < 0 ? "−" : "") + fmt(Math.abs(x), d) + "%";
const cents = x => fmt(x * 100, 1) + "¢";
const el = (tag, attrs = {}, parent) => { const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]); if (parent) parent.appendChild(e); return e; };
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const dlabel = s => { const [y, m, d] = s.split("-"); return `${MONTHS[+m - 1]} ${+d}, ${y}`; };
const mlabel = s => { const [y, m] = s.split("-"); return `${MONTHS[+m - 1]} ${y}`; };
const mshort = s => { const [y, m] = s.split("-"); return `${MONTHS[+m - 1]} ’${y.slice(2)}`; };
const hlabel = h => { h = ((h % 24) + 24) % 24; return h === 0 ? "12 am" : h < 12 ? `${h} am` : h === 12 ? "12 pm" : `${h - 12} pm`; };
const sum = a => a.reduce((s, x) => s + x, 0);

const tip = $("tip");
function showTip(ev, html) {
  tip.innerHTML = html; tip.style.opacity = 1;
  const w = tip.offsetWidth, h = tip.offsetHeight; let x = ev.clientX + 14, y = ev.clientY + 14;
  if (x + w > innerWidth - 8) x = ev.clientX - w - 14; if (y + h > innerHeight - 8) y = ev.clientY - h - 14;
  tip.style.left = Math.max(4, x) + "px"; tip.style.top = Math.max(4, y) + "px";
}
const hideTip = () => tip.style.opacity = 0;
const sw = c => `<span class="sw" style="background:${c}"></span>`;

// =====================================================================  chart primitives
function niceStep(v) { if (v <= 0) return 1; const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v - 1e-12) return m * p; return 10 * p; }
function niceRange(min, max) {
  min = Math.min(0, min); max = Math.max(0, max); if (max - min < 1e-9) max = min + 1;
  const st = niceStep((max - min) / 4);
  return [Math.floor(min / st + 1e-9) * st, Math.ceil(max / st - 1e-9) * st, st];
}
// Bar path with a 4px rounded data end, square at the baseline. Works for negative bars.
function barPath(x, yBase, yEnd, w, r = 4) {
  const h = Math.abs(yBase - yEnd); if (h < 0.5) return ""; r = Math.min(r, w / 2, h);
  if (yEnd < yBase) return `M${x},${yBase}V${yEnd + r}Q${x},${yEnd} ${x + r},${yEnd}H${x + w - r}Q${x + w},${yEnd} ${x + w},${yEnd + r}V${yBase}Z`;
  return `M${x},${yBase}V${yEnd - r}Q${x},${yEnd} ${x + r},${yEnd}H${x + w - r}Q${x + w},${yEnd} ${x + w},${yEnd - r}V${yBase}Z`;
}
function frame(id, H, lo, hi, yFmt) {
  const box = $(id); box.innerHTML = "";
  const [ymin, ymax, st] = niceRange(lo, hi);
  yFmt = yFmt || (v => fmt(v, st < 1 ? (st < 0.1 ? 2 : 1) : 0));
  const W = Math.max(280, box.clientWidth), m = {l: 48, r: 10, t: 10, b: 26};
  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, height: H, role: "img"}, box);
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const y = v => m.t + (ymax - v) / (ymax - ymin) * ih;
  for (let t = ymin; t <= ymax + st / 1e6; t += st) {
    const tv = Math.abs(t) < st / 1e6 ? 0 : t;
    el("line", {x1: m.l, x2: W - m.r, y1: y(tv), y2: y(tv), stroke: tv === 0 ? css("--axis") : css("--grid"), "stroke-width": 1}, svg);
    el("text", {x: m.l - 7, y: y(tv) + 4, "text-anchor": "end"}, svg).textContent = yFmt(tv);
  }
  return {svg, W, H, m, iw, ih, y, box};
}
function hoverBands(f, n, step, onHover) {
  for (let i = 0; i < n; i++) {
    const r = el("rect", {x: f.m.l + i * step, y: f.m.t, width: step, height: f.ih, fill: "transparent"}, f.svg);
    r.addEventListener("mousemove", ev => onHover(ev, i)); r.addEventListener("mouseleave", hideTip);
  }
}
function xLabels(f, labels, step, every) {
  labels.forEach((l, i) => { if (i % every) return;
    el("text", {x: f.m.l + i * step + step / 2, y: f.H - 8, "text-anchor": "middle"}, f.svg).textContent = l; });
}
// Grouped columns: series = [{label, color, values[]}]
function groupedBars(id, cats, series, {height = 280, yFmt, tipFmt, valFmt} = {}) {
  const all = series.flatMap(s => s.values);
  const f = frame(id, height, Math.min(0, ...all), Math.max(0, ...all), yFmt);
  const step = f.iw / cats.length, gap = 2;
  const bw = Math.max(2, Math.min(24, (step * 0.78 - gap * (series.length - 1)) / series.length));
  const groupW = bw * series.length + gap * (series.length - 1);
  cats.forEach((c, i) => series.forEach((s, j) => {
    const x = f.m.l + i * step + (step - groupW) / 2 + j * (bw + gap);
    el("path", {d: barPath(x, f.y(0), f.y(s.values[i]), bw, Math.min(4, bw / 2)), fill: s.color}, f.svg);
  }));
  xLabels(f, cats.map(c => c.short), step, Math.ceil(cats.length / Math.max(1, Math.floor(f.iw / 56))));
  hoverBands(f, cats.length, step, (ev, i) => showTip(ev, `<b>${cats[i].long}</b><br>` +
    series.map(s => `${sw(s.color)}${s.label}: ${(tipFmt || valFmt || fmt)(s.values[i])}`).join("<br>")));
  return f;
}
function singleBars(id, cats, values, {height = 230, color, yFmt, tipFmt, labelFmt} = {}) {
  const f = frame(id, height, Math.min(0, ...values), Math.max(0, ...values), yFmt);
  const step = f.iw / cats.length, bw = Math.max(2, Math.min(24, step - 4));
  const showVals = labelFmt && cats.length <= 14 && step >= 34;
  values.forEach((v, i) => {
    const x = f.m.l + i * step + (step - bw) / 2;
    el("path", {d: barPath(x, f.y(0), f.y(v), bw, Math.min(4, bw / 2)), fill: color}, f.svg);
    if (showVals) el("text", {x: x + bw / 2, y: v >= 0 ? f.y(v) - 5 : f.y(v) + 13, "text-anchor": "middle", class: "val"}, f.svg).textContent = labelFmt(v);
  });
  xLabels(f, cats.map(c => c.short), step, Math.ceil(cats.length / Math.max(1, Math.floor(f.iw / 56))));
  hoverBands(f, cats.length, step, (ev, i) => showTip(ev, `<b>${cats[i].long}</b><br>${sw(color)}${(tipFmt || fmt)(values[i])}`));
  return f;
}
// 24-hour line chart with optional shaded hour bands [{hours:Set, color}]
function hourLines(id, series, {height = 240, bands = [], unit = "kWh"} = {}) {
  const vals = series.flatMap(s => s.values.filter(v => v != null));
  const f = frame(id, height, 0, Math.max(...vals, 0.01));
  const x = h => f.m.l + (h + 0.5) / 24 * f.iw, cw = f.iw / 24;
  bands.forEach(b => b.hours.forEach(h => el("rect", {x: f.m.l + h * cw, y: f.m.t, width: cw, height: f.ih, fill: b.color, "fill-opacity": 0.12}, f.svg)));
  for (const h of [0, 6, 12, 18]) el("text", {x: f.m.l + h * cw, y: f.H - 8, "text-anchor": h ? "middle" : "start"}, f.svg).textContent = hlabel(h);
  el("text", {x: f.m.l + f.iw, y: f.H - 8, "text-anchor": "end"}, f.svg).textContent = "12 am";
  series.forEach(s => { const pts = s.values.map((v, h) => v == null ? null : [x(h), f.y(v)]).filter(Boolean);
    if (pts.length) el("path", {d: "M" + pts.map(p => p.map(n => n.toFixed(1)).join(",")).join("L"), fill: "none", stroke: s.color,
      "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round", "stroke-dasharray": s.dash || ""}, f.svg); });
  const cross = el("line", {y1: f.m.t, y2: f.m.t + f.ih, stroke: css("--axis"), opacity: 0}, f.svg);
  const dots = series.map(s => el("circle", {r: 4, fill: s.color, stroke: css("--surface-1"), "stroke-width": 2, opacity: 0}, f.svg));
  const hit = el("rect", {x: f.m.l, y: f.m.t, width: f.iw, height: f.ih, fill: "transparent"}, f.svg);
  hit.addEventListener("mousemove", ev => { const r = f.svg.getBoundingClientRect();
    const h = Math.max(0, Math.min(23, Math.floor(((ev.clientX - r.left) * f.W / r.width - f.m.l) / cw)));
    cross.setAttribute("x1", x(h)); cross.setAttribute("x2", x(h)); cross.setAttribute("opacity", 1);
    series.forEach((s, i) => { const v = s.values[h]; dots[i].setAttribute("opacity", v == null ? 0 : 1);
      if (v != null) { dots[i].setAttribute("cx", x(h)); dots[i].setAttribute("cy", f.y(v)); } });
    showTip(ev, `<b>${hlabel(h)} – ${hlabel(h + 1)}</b><br>` + series.map(s => `${sw(s.color)}${s.label}: ${fmt(s.values[h], 2)} ${unit}`).join("<br>")); });
  hit.addEventListener("mouseleave", () => { hideTip(); cross.setAttribute("opacity", 0); dots.forEach(d => d.setAttribute("opacity", 0)); });
  return f;
}

// =====================================================================  state
let STORE_KEY = "gb-state-v1";
const PLANS = [
  {id: "tou", name: "Time-of-Use", color: "--s1"},
  {id: "ulo", name: "Ultra-Low Overnight", color: "--s2"},
  {id: "tiered", name: "Tiered", color: "--s3"},
];
const planName = id => PLANS.find(p => p.id === id).name;
const PRESETS = [
  {id: "evening", title: "Evening peak → overnight", note: "Dishwasher, laundry, water heater after 11 pm",
   from: [16, 17, 18, 19, 20], to: [23, 0, 1, 2, 3, 4, 5, 6], mode: "pct", pct: 30, days: "weekdays"},
  {id: "ev", title: "Charge an EV overnight", note: "7 kWh/day moved from 5–10 pm to midnight–6 am",
   from: [17, 18, 19, 20, 21], to: [0, 1, 2, 3, 4, 5], mode: "kwh", kwh: 7, days: "weekdays"},
  {id: "daytime", title: "Daytime → after 7 pm", note: "Run appliances in TOU off-peak evening hours",
   from: [11, 12, 13, 14, 15, 16], to: [19, 20, 21, 22], mode: "pct", pct: 25, days: "weekdays"},
  {id: "morning", title: "Morning peak → midday", note: "Winter: avoid 7–11 am on-peak",
   from: [7, 8, 9, 10], to: [11, 12, 13, 14], mode: "pct", pct: 30, days: "weekdays"},
];
const defaultState = () => ({
  range: "12m", basis: "commodity", current: null, dailyRange: 0,
  ssPeriod: "last30", ssInstance: null, ssAgainst: "typical",
  shift: {preset: "evening", ...structuredClone(PRESETS[0])},
});
let state = defaultState();
function loadState(key) {  // settings are kept per account in this browser
  STORE_KEY = key;
  try { state = Object.assign(defaultState(), JSON.parse(localStorage.getItem(key) || "{}")); } catch { state = defaultState(); }
}
const save = () => localStorage.setItem(STORE_KEY, JSON.stringify(state));

let D, A, DAYS, MONTHS_META, SCHED;

// =====================================================================  pricing engine
function rangeDays() {
  if (state.range === "all") return DAYS;
  const n = {"3m": 3, "6m": 6, "12m": 12, "24m": 24}[state.range];
  const last = new Date(DAYS[DAYS.length - 1].d + "T12:00:00");
  const cut = new Date(last); cut.setMonth(cut.getMonth() - n);
  const cutS = cut.toISOString().slice(0, 10);
  return DAYS.filter(d => d.d > cutS);
}
function rangeOptions() {
  const spanDays = DAYS.length, opts = [];
  for (const [id, label, need] of [["3m", "3 months", 60], ["6m", "6 months", 150], ["12m", "12 months", 300], ["24m", "24 months", 650]])
    if (spanDays >= need) opts.push([id, label]);
  opts.push(["all", "All data"]);
  if (!opts.some(o => o[0] === state.range)) state.range = opts.length > 1 ? opts[opts.length - 2][0] : "all";
  return opts;
}
const rangeText = () => ({"3m": "the last 3 months", "6m": "the last 6 months", "12m": "the last 12 months", "24m": "the last 24 months", "all": "all your data"}[state.range]);

// Price a list of days. kwhOf(day) returns that day's 24 hourly kWh (possibly modified).
function price(days, kwhOf = d => d.k) {
  const bill = state.basis === "bill";
  const inWin = {}; days.forEach(d => inWin[d.m] = (inWin[d.m] || 0) + 1);
  const used = {}, months = new Map();
  const tot = {tou: 0, ulo: 0, tiered: 0, kwh: 0};
  for (const day of days) {
    const s = SCHED[day.s], mm = MONTHS_META[day.m];
    const f = bill ? 1.13 - s.oer : 1;
    const thr = mm.threshold * inWin[day.m] / mm.dim;
    let mo = months.get(mm.key);
    if (!mo) months.set(mm.key, mo = {key: mm.key, tou: 0, ulo: 0, tiered: 0, kwh: 0, days: 0, dim: mm.dim});
    mo.days++;
    const k = kwhOf(day);
    for (let h = 0; h < 24; h++) {
      const v = k[h]; if (!v) continue;
      const tou = v * s.tou[day.t[h]] * f, ulo = v * s.ulo[day.u[h]] * f;
      const room = Math.max(0, thr - (used[day.m] || 0)), t1 = Math.min(v, room);
      used[day.m] = (used[day.m] || 0) + v;
      const tier = (t1 * s.tiered.tier1 + (v - t1) * s.tiered.tier2) * f;
      mo.tou += tou; mo.ulo += ulo; mo.tiered += tier; mo.kwh += v;
      tot.tou += tou; tot.ulo += ulo; tot.tiered += tier; tot.kwh += v;
    }
  }
  tot.months = [...months.values()];
  return tot;
}

// =====================================================================  shift scenario
function shiftConfig() {
  const s = state.shift, from = [...new Set(s.from)].sort((a, b) => a - b);
  const to = [...new Set(s.to)].filter(h => !from.includes(h)).sort((a, b) => a - b);
  return {...s, from, to};
}
function shifter(cfg) {
  let moved = 0, nDays = 0;
  const fn = day => {
    if (cfg.days === "weekdays" && day.w) return day.k;
    if (!cfg.from.length || !cfg.to.length) return day.k;
    const avail = sum(cfg.from.map(h => day.k[h]));
    if (avail <= 0) return day.k;
    const mv = cfg.mode === "pct" ? avail * cfg.pct / 100 : Math.min(cfg.kwh, avail);
    moved += mv; nDays++;
    const k = day.k.slice();
    cfg.from.forEach(h => k[h] -= mv * day.k[h] / avail);
    cfg.to.forEach(h => k[h] += mv / cfg.to.length);
    return k;
  };
  fn.stats = () => ({moved, nDays});
  return fn;
}
function hoursText(hours) {
  if (!hours.length) return "no hours";
  const set = new Set(hours), runs = [];
  let start = null;
  for (let h = 0; h < 24; h++) {
    if (set.has(h) && start === null) start = h;
    if ((!set.has(h) || h === 23) && start !== null) { runs.push([start, set.has(h) ? 24 : h]); start = null; }
  }
  if (runs.length > 1 && runs[0][0] === 0 && runs[runs.length - 1][1] === 24) { const first = runs.shift(); runs[runs.length - 1][1] = 24 + first[1]; }
  return runs.map(([a, b]) => `${hlabel(a)}–${hlabel(b)}`).join(", ");
}

// =====================================================================  shared controls
function seg(container, options, value, onChange) {
  container.innerHTML = options.map(([v, l]) => `<button type="button" data-v="${v}" aria-pressed="${String(v) === String(value)}">${esc(l)}</button>`).join("");
  container.querySelectorAll("button").forEach(b => b.onclick = () => {
    container.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", x === b));
    onChange(b.dataset.v);
  });
}
function bindShared() {
  document.querySelectorAll('[data-bind="range"]').forEach(c => seg(c, rangeOptions(), state.range, v => { state.range = v; save(); rerender(); }));
  document.querySelectorAll('[data-bind="basis"]').forEach(c => seg(c, [["commodity", "Electricity charge"], ["bill", "Bill impact (HST, OER)"]],
    state.basis, v => { state.basis = v; save(); rerender(); }));
}
const basisNote = () => state.basis === "bill"
  ? "Estimated change to your total bill: electricity charge plus 13% HST, less the Ontario Electricity Rebate in effect at the time. Delivery and regulatory charges don't change between plans."
  : "Electricity (commodity) charge only. Delivery, regulatory charges, HST and the Ontario Electricity Rebate are left out.";
function deltaSpan(d, base) {
  const cls = d > 0.005 ? "up" : d < -0.005 ? "down" : "";
  const arrow = d > 0.005 ? "▲" : d < -0.005 ? "▼" : "";
  const p = base ? ` (${pct(d / base * 100, 1)})` : "";
  return `<span class="delta ${cls}">${arrow} ${signedMoney(d)}${p}</span>`;
}

// =====================================================================  OVERVIEW
function renderOverview() {
  const S = A.summary;
  $("period").textContent = `${dlabel(S.start.slice(0, 10))} – ${dlabel(S.end.slice(0, 10))} · ${S.days} days of ${S.interval_minutes}-minute readings`;
  const tiles = [
    ["Total usage", fmt(S.total_kwh, 0) + " kWh", `${S.complete_days} complete days`],
    ["Average per day", fmt(S.avg_daily_kwh) + " kWh", A.trends.vs_prev_pct != null ? `${pct(A.trends.vs_prev_pct)} last 30 days vs prior 30` : ""],
    ["Always-on load", fmt(S.baseload_kw * 1000, 0) + " W", `${fmt(S.always_on_share_pct, 0)}% of usage`],
    ["Peak demand", fmt(S.peak_kw, 2) + " kW", S.peak_at],
    ["Cheapest plan", A.cheapest_plan, money(A.plan_totals[A.cheapest_plan]) + " electricity, all data"],
  ];
  if (S.exported_kwh) tiles.push(["Exported to grid", fmt(S.exported_kwh, 0) + " kWh", "generation"]);
  $("tiles").innerHTML = tiles.map(([l, v, n]) => `<div class="tile"><div class="label">${l}</div><div class="value">${v}</div><div class="note">${esc(n)}</div></div>`).join("");
  $("insights").innerHTML = A.insights.map(t => `<li>${esc(t)}</li>`).join("");
  renderProjection();
  renderBills();

  // daily
  const ranges = [["30", "30 days"], ["90", "90 days"], ["365", "1 year"], ["0", "All"]].filter(([n]) => +n === 0 || +n < A.daily.length);
  seg($("daily-range"), ranges, state.dailyRange, v => { state.dailyRange = +v; save(); drawDaily(); });
  drawDaily();

  // monthly stacked TOU
  const keys = [["off_peak", "--s1", "Off-peak"], ["mid_peak", "--s2", "Mid-peak"], ["on_peak", "--s3", "On-peak"]];
  const data = A.monthly;
  const f = frame("ch-monthly", 270, 0, Math.max(...data.map(m => m.kwh)));
  const step = f.iw / data.length, bw = Math.min(30, step * 0.6);
  data.forEach((m, i) => {
    const x = f.m.l + i * step + (step - bw) / 2; let base = 0;
    const present = keys.filter(([k]) => m.tou_kwh[k] > 0);
    present.forEach(([k, c], j) => { const v = m.tou_kwh[k], y0 = f.y(base), y1 = f.y(base + v); base += v;
      const top = j === present.length - 1, h = y0 - y1 - (j ? 2 : 0);
      el("path", {d: top ? barPath(x, y1 + h, y1, bw) : `M${x},${y1}h${bw}v${Math.max(0, h)}h${-bw}Z`, fill: css(c)}, f.svg); });
    if (step >= 34) el("text", {x: x + bw / 2, y: f.y(m.kwh) - 5, "text-anchor": "middle", class: "val"}, f.svg).textContent = fmt(m.kwh, 0);
  });
  xLabels(f, data.map(m => mshort(m.month) + (m.partial ? "*" : "")), step, Math.ceil(data.length / Math.max(1, Math.floor(f.iw / 56))));
  hoverBands(f, data.length, step, (ev, i) => { const m = data[i];
    showTip(ev, `<b>${mlabel(m.month)}</b>${m.partial ? ` <span class="muted">(${m.days} days)</span>` : ""}<br>` +
      keys.slice().reverse().map(([k, c, l]) => `${sw(css(c))}${l}: ${fmt(m.tou_kwh[k], 0)} kWh (${fmt(m.tou_kwh[k] / m.kwh * 100, 0)}%)`).join("<br>") +
      `<br><b>${fmt(m.kwh, 0)} kWh</b> · ${fmt(m.avg_daily_kwh)} kWh/day`); });

  hourLines("ch-profile", [{label: "Weekdays", color: css("--s1"), values: A.profile.weekday},
                           {label: "Weekends & holidays", color: css("--s2"), values: A.profile.off_day}]);
  singleBars("ch-dow", A.by_dow.map(d => ({short: d.dow, long: d.dow})), A.by_dow.map(d => d.avg_kwh || 0),
    {height: 222, color: css("--s1"), labelFmt: v => fmt(v), tipFmt: v => fmt(v, 2) + " kWh average"});
  drawHeat();

  const u = A.unusual_days;
  $("tb-unusual").innerHTML = u.length
    ? `<thead><tr><th>Day</th><th>kWh</th><th>Typical</th><th>Ratio</th></tr></thead><tbody>` +
      u.map(d => `<tr><td>${d.dow} ${dlabel(d.date)}</td><td>${fmt(d.kwh)}</td><td>${fmt(d.typical_kwh)}</td><td>${fmt(d.ratio)}×</td></tr>`).join("") + "</tbody>"
    : `<tbody><tr><td class="muted">None found.</td></tr></tbody>`;
  $("tb-top").innerHTML = `<thead><tr><th>Day</th><th>kWh</th></tr></thead><tbody>` +
    A.top_days.map(d => `<tr><td>${d.dow} ${dlabel(d.date)}</td><td>${fmt(d.kwh)}</td></tr>`).join("") + "</tbody>";
}
// Last 3 bills (actual, from Green Button billing data) or, without bills, the last 3 full months (estimates).
const dshort = s => { const [y, m, d] = s.split("-"); return `${MONTHS[+m - 1]} ${+d}`; };
function renderBills() {
  const B = A.billing, grid = $("bl-grid");
  $("bl-basis").hidden = !!B;
  if (B && B.bills.length) {
    const bills = B.bills.slice(-3).reverse();
    $("bl-title").textContent = bills.length > 1 ? `Your last ${bills.length} bills` : "Your last bill";
    $("bl-sub").textContent = "Electricity charges from your utility's billing data, with what the same usage would have cost on the other plans";
    grid.innerHTML = bills.map(b => {
      const elec = b.lines.filter(l => l.kind === "electricity");
      const rows = [
        [`Electricity (${planName(b.plan)})`, money(b.electricity)],
        ...elec.map(l => [`${esc(l.label)}${l.dates ? ` <span class="muted">(${dshort(l.dates[0])}–${dshort(l.dates[1])})</span>` : ""}` +
          `${l.kwh ? ` · ${fmt(l.kwh, 0)} kWh × ${cents(l.rate)}` : ""}`, money(l.amount), "sub"]),
        ...b.lines.filter(l => !["electricity", "hst", "oer"].includes(l.kind)).map(l => [esc(l.label), money(l.amount)]),
        [`HST (${fmt(b.hst_rate * 100, 0)}%)`, money(b.hst)],
        [b.split_prices ? "Ontario Electricity Rebate" : `Ontario Electricity Rebate (${fmt(b.oer_rate * 100, 1)}%)`, "−" + money(b.oer)],
        ["Total electricity", money(b.total), "total"],
      ];
      let alt = "";
      if (b.plans) {
        const best = PLANS.reduce((x, y) => b.plans[y.id].total < b.plans[x.id].total ? y : x).id;
        alt = `<h3>Same usage on each plan</h3><table class="alt"><tbody>` + PLANS.map(p => {
          const v = b.plans[p.id], mine = p.id === b.plan;
          return `<tr><td>${sw(css(p.color))}<span class="${mine ? "cur" : ""}">${p.name}</span>${mine ? ' <span class="muted">(billed)</span>' : ""}${p.id === best ? ' <span class="badge best">✓ Cheapest</span>' : ""}</td>` +
            `<td class="d">${money(v.total)}</td><td class="d">${mine ? "" : deltaSpan(v.vs_actual)}</td></tr>`;
        }).join("") + "</tbody></table>";
      } else {
        alt = `<p class="due">Not enough hourly data for this billing period to compare plans.</p>`;
      }
      const due = b.other_on_bill != null
        ? `<p class="due">Amount due on the bill: <b>${money(b.amount_due)}</b>, including ${money(b.other_on_bill)} of other charges (for example water/wastewater or a previous balance).</p>` : "";
      return `<div class="bill"><div class="period">${dshort(b.start)} – ${dlabel(b.end)}</div>
        <div class="meta">${b.days} days · ${fmt(b.kwh, 0)} kWh</div>
        <div class="big">${money(b.total)}</div>
        <table><tbody>${rows.map(([l, v, cls]) => `<tr class="${cls || ""}"><td>${l}</td><td>${v}</td></tr>`).join("")}</tbody></table>
        ${due}${alt}</div>`;
    }).join("");
    const withPlans = B.bills.filter(b => b.plans);
    if (withPlans.length) {
      const tot = id => sum(withPlans.map(b => b.plans[id].total)), base = tot(B.plan);
      const others = PLANS.filter(p => p.id !== B.plan).map(p => `${p.name} ${money(tot(p.id))} (${signedMoney(tot(p.id) - base)})`);
      const errs = withPlans.map(b => Math.abs(b.estimate_error_pct || 0));
      $("bl-note").textContent = `Over your last ${withPlans.length} bills you paid ${money(base)} for electricity on ${planName(B.plan)}; ` +
        `the same usage would have cost ${others.join(" or ")}. Alternatives keep the billed delivery and regulatory charges and recalculate HST and the rebate; ` +
        `the electricity part is priced hour by hour (our estimate of your billed electricity charge was within ${fmt(Math.max(...errs), 1)}% on every bill).`;
    } else $("bl-note").textContent = "";
    return;
  }
  // No bills: last 3 full calendar months, estimated
  seg($("bl-basis"), [["commodity", "Electricity charge"], ["bill", "Bill impact (HST, OER)"]], state.basis, v => { state.basis = v; save(); rerender(); });
  const P = price(DAYS), months = P.months.filter(m => m.days >= m.dim).slice(-3).reverse();
  $("bl-title").textContent = "Your last 3 months";
  $("bl-sub").textContent = "Estimated from your hourly usage and the Ontario prices in effect";
  const cur = state.current;
  grid.innerHTML = months.map(m => {
    const best = PLANS.reduce((x, y) => m[y.id] < m[x.id] ? y : x).id;
    return `<div class="bill"><div class="period">${mlabel(m.key)}</div><div class="meta">${m.days} days · ${fmt(m.kwh, 0)} kWh</div>
      <div class="big">${money(m[cur])}</div><div class="meta">${planName(cur)}, ${state.basis === "bill" ? "with HST and the rebate" : "electricity charge"}</div>
      <h3>Same usage on each plan</h3><table class="alt"><tbody>` + PLANS.map(p => `<tr><td>${sw(css(p.color))}<span class="${p.id === cur ? "cur" : ""}">${p.name}</span>` +
        `${p.id === best ? ' <span class="badge best">✓ Cheapest</span>' : ""}</td><td class="d">${money(m[p.id])}</td><td class="d">${p.id === cur ? "" : deltaSpan(m[p.id] - m[cur])}</td></tr>`).join("") +
      "</tbody></table></div>";
  }).join("") || `<p class="muted">Not enough data for a full month yet.</p>`;
  $("bl-note").textContent = (SERVER ? "To see your actual bills with delivery, regulatory, HST and rebate lines, upload a Green Button file with “Billing Data” ticked, or turn on automatic download. " : "") +
    "Delivery and regulatory charges are the same on every plan, so they're left out of these estimates.";
}

// Month in progress: actual days so far plus a forecast for the rest (computed in analytics.py).
function renderProjection() {
  const P = A.projection, show = !!P;
  $("pj-card").hidden = $("pj-plans").hidden = !show;
  if (!show) return;
  bindShared();
  const basis = state.basis === "bill" ? "bill" : "cost", cur = state.current;
  const mname = mlabel(P.month);
  $("pj-title").textContent = `Projection for ${mname}`;
  $("pj-sub").textContent = P.days_actual
    ? `${P.days_actual} of ${P.days_in_month} days measured (through ${dlabel(P.through)}); the rest is forecast`
    : `No days measured yet; all ${P.days_in_month} days are forecast`;
  const refs = [["prev_month", "Last month"], ["last_year", "Same month last year"]].filter(([k]) => P[k]);
  const vs = (ref) => { const r = P[ref], dk = (P.projected_kwh / r.kwh - 1) * 100, dc = P.projected[basis][cur] - r[basis][cur];
    return `<span class="delta ${dk > 0 ? "up" : "down"}">${pct(dk)}</span> kWh · ${signedMoney(dc)} ${planName(cur)}`; };
  $("pj-stats").innerHTML = [
    ["Projected usage", `${fmt(P.projected_kwh, 0)} kWh`, `likely ${fmt(P.low.kwh, 0)}–${fmt(P.high.kwh, 0)} · ${fmt(P.projected_daily_kwh)} kWh/day`],
    [`Projected ${planName(cur)}`, money(P.projected[basis][cur]), `likely ${money(P.low[basis][cur], 0)}–${money(P.high[basis][cur], 0)} · ${money(P.to_date[basis][cur])} so far`],
    ...refs.map(([k, l]) => [`vs ${l.toLowerCase()} (${mshort(P[k].month)})`, `${fmt(P[k].kwh, 0)} kWh`, vs(k)]),
  ].map(([l, v, n]) => `<div><div class="label">${esc(l)}</div><div class="value">${v}</div><div class="note">${n}</div></div>`).join("");

  // Cumulative kWh by day of month.
  const n = P.days_in_month, cum = a => { let t = 0; return a.map(v => v == null ? null : (t += v)); };
  const act = [], proj = [], lo = [], hi = [];
  let t = 0, tl = 0, th = 0;
  P.daily.forEach((d, i) => {
    t += d.kwh; tl += d.projected ? d.low : d.kwh; th += d.projected ? d.high : d.kwh;
    act.push(d.projected ? null : t); proj.push(t); lo.push(tl); hi.push(th);
  });
  const lastAct = act.reduce((m, v, i) => v != null ? i : m, -1);
  const series = [];
  if (P.prev_month) series.push({label: `Last month (${mshort(P.prev_month.month)})`, color: css("--s3"), values: cum(P.prev_month.daily)});
  if (P.last_year) series.push({label: `Last year (${mshort(P.last_year.month)})`, color: css("--s2"), values: cum(P.last_year.daily)});
  $("pj-legend").innerHTML = `<span class="line" style="--c:var(--s1)">This month, measured</span>` +
    `<span class="dash" style="--c:var(--s1)">Forecast</span><span class="band" style="--c:var(--s1)">Likely range</span>` +
    series.map(s => `<span class="line" style="--c:${s.color}">${esc(s.label)}</span>`).join("");
  const all = [...hi, ...series.flatMap(s => s.values.filter(v => v != null))];
  const f = frame("ch-proj", 260, 0, Math.max(...all));
  const step = f.iw / n, x = i => f.m.l + (i + 0.5) * step;
  const line = (vals, attrs) => { let d = "", pen = false;
    vals.forEach((v, i) => { if (v == null) { pen = false; return; } d += (pen ? "L" : "M") + x(i).toFixed(1) + "," + f.y(v).toFixed(1); pen = true; });
    if (d) el("path", {d, fill: "none", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round", ...attrs}, f.svg); };
  const from = Math.max(0, lastAct);  // band and forecast start at the last measured day
  const bandPts = [];
  for (let i = from; i < n; i++) bandPts.push(`${x(i).toFixed(1)},${f.y(i === lastAct ? act[i] : hi[i]).toFixed(1)}`);
  for (let i = n - 1; i >= from; i--) bandPts.push(`${x(i).toFixed(1)},${f.y(i === lastAct ? act[i] : lo[i]).toFixed(1)}`);
  if (bandPts.length > 2) el("polygon", {points: bandPts.join(" "), fill: css("--s1"), "fill-opacity": 0.14}, f.svg);
  series.forEach(s => line(s.values, {stroke: s.color}));
  line(proj.map((v, i) => i >= from ? v : null), {stroke: css("--s1"), "stroke-dasharray": "5 4"});
  line(act, {stroke: css("--s1")});
  if (lastAct >= 0) el("circle", {cx: x(lastAct), cy: f.y(act[lastAct]), r: 4, fill: css("--s1"), stroke: css("--surface-1"), "stroke-width": 2}, f.svg);
  el("text", {x: x(n - 1) - 6, y: f.y(proj[n - 1]) - 8, "text-anchor": "end", class: "val"}, f.svg).textContent = fmt(P.projected_kwh, 0) + " kWh";
  for (const i of [0, 9, 19, n - 1]) el("text", {x: x(i), y: f.H - 8, "text-anchor": "middle"}, f.svg).textContent = `${MONTHS[+P.month.slice(5) - 1]} ${i + 1}`;
  const cross = el("line", {y1: f.m.t, y2: f.y(0), stroke: css("--axis"), opacity: 0}, f.svg);
  const hit = el("rect", {x: f.m.l, y: f.m.t, width: f.iw, height: f.ih, fill: "transparent"}, f.svg);
  hit.addEventListener("mousemove", ev => { const r = f.svg.getBoundingClientRect();
    const i = Math.max(0, Math.min(n - 1, Math.floor(((ev.clientX - r.left) * f.W / r.width - f.m.l) / step)));
    const d = P.daily[i];
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("opacity", 1);
    showTip(ev, `<b>${dlabel(d.date)}</b> <span class="muted">· ${d.projected ? "forecast" : "measured"}</span><br>` +
      `${sw(css("--s1"))}That day: ${fmt(d.kwh)} kWh${d.projected ? ` <span class="muted">(${fmt(d.low)}–${fmt(d.high)})</span>` : ""}<br>` +
      `${sw(css("--s1"))}Month to date: ${fmt(proj[i], 0)} kWh${d.projected ? ` <span class="muted">(${fmt(lo[i], 0)}–${fmt(hi[i], 0)})</span>` : ""}` +
      series.map(s => s.values[i] == null ? "" : `<br>${sw(s.color)}${esc(s.label)}: ${fmt(s.values[i], 0)} kWh`).join("")); });
  hit.addEventListener("mouseleave", () => { hideTip(); cross.setAttribute("opacity", 0); });

  const drift = P.seasonal_drift_pct ? ` adjusted ${pct(P.seasonal_drift_pct)} for how your usage changed over the same weeks last year` : "";
  $("pj-note").textContent = `Forecast: your last 3 weeks' average weekday (${fmt(P.recent_weekday_kwh)} kWh) and weekend/holiday ` +
    `(${fmt(P.recent_offday_kwh)} kWh) usage${drift ? "," + drift : ""}, priced hour by hour.` +
    (P.backtest_median_error_pct != null ? ` Tested on ${P.backtest_months} past months from the same day of the month, it was off by ` +
      `${fmt(P.backtest_median_error_pct, 0)}% in a typical month; the likely range covers 80% of those outcomes.` : "") +
    ` Tiered: the first ${fmt(P.tier_threshold, 0)} kWh are at the lower price. ${basisNote()}`;

  const costs = P.projected[basis], best = PLANS.reduce((a, b) => costs[b.id] < costs[a.id] ? b : a).id;
  $("pj-plans").innerHTML = PLANS.map(p => {
    const c = costs[p.id], d = c - costs[cur];
    return `<div class="pcard ${p.id === cur ? "current" : ""}" style="--c:${css(p.color)}">
      <div class="name">${p.name}${p.id === cur ? '<span class="badge">Your plan</span>' : ""}${p.id === best ? '<span class="badge best">✓ Cheapest</span>' : ""}</div>
      <div class="big">${money(c)}</div>
      <div class="row"><span>Likely range</span><b>${money(P.low[basis][p.id], 0)}–${money(P.high[basis][p.id], 0)}</b></div>
      <div class="row"><span>So far this month</span><b>${money(P.to_date[basis][p.id])}</b></div>
      ${P.last_year ? `<div class="row"><span>${mshort(P.last_year.month)} actual</span><b>${money(P.last_year[basis][p.id])}</b></div>` : ""}
      <div class="diff">${p.id === cur ? `<span class="muted">Projected ${mname} · ${fmt(P.projected_kwh, 0)} kWh</span>` : `vs your plan: ${deltaSpan(d, costs[cur])}`}</div></div>`;
  }).join("");
}
function drawDaily() {
  const all = A.daily.map((d, i, a) => { const w = a.slice(Math.max(0, i - 6), i + 1).filter(x => x.complete);
    return {...d, avg: w.length >= 4 ? sum(w.map(x => x.kwh)) / w.length : null}; });
  const data = state.dailyRange ? all.slice(-state.dailyRange) : all;
  const f = frame("ch-daily", 260, 0, Math.max(...data.map(d => d.kwh)));
  const step = f.iw / data.length, bw = Math.min(24, Math.max(1, step - 2));
  data.forEach((d, i) => { const x = f.m.l + i * step + (step - bw) / 2;
    el("path", {d: barPath(x, f.y(0), f.y(d.kwh), bw, Math.min(4, bw / 2)), fill: css("--s1"), "fill-opacity": d.complete ? 1 : .4}, f.svg); });
  let path = "", pen = false;
  data.forEach((d, i) => { if (d.avg == null) { pen = false; return; } path += (pen ? "L" : "M") + (f.m.l + i * step + step / 2).toFixed(1) + "," + f.y(d.avg).toFixed(1); pen = true; });
  el("path", {d: path, fill: "none", stroke: css("--s2"), "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round"}, f.svg);
  let lastM = "", lastX = -1e9;
  data.forEach((d, i) => { const mo = d.date.slice(0, 7); if (mo === lastM) return; lastM = mo;
    const x = f.m.l + i * step; if (x - lastX < 50) return; lastX = x;
    el("text", {x, y: f.H - 8}, f.svg).textContent = mshort(mo); });
  const cross = el("line", {y1: f.m.t, y2: f.y(0), stroke: css("--axis"), opacity: 0}, f.svg);
  const hit = el("rect", {x: f.m.l, y: f.m.t, width: f.iw, height: f.ih, fill: "transparent"}, f.svg);
  hit.addEventListener("mousemove", ev => { const r = f.svg.getBoundingClientRect();
    const i = Math.max(0, Math.min(data.length - 1, Math.floor(((ev.clientX - r.left) * f.W / r.width - f.m.l) / step)));
    const d = data[i], cx = f.m.l + i * step + step / 2;
    cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("opacity", 1);
    showTip(ev, `<b>${d.dow} ${dlabel(d.date)}</b>${d.off_day ? " <span class='muted'>· weekend/holiday</span>" : ""}<br>` +
      `${sw(css("--s1"))}${fmt(d.kwh, 2)} kWh${d.complete ? "" : " <span class='muted'>(partial day)</span>"}` +
      (d.avg != null ? `<br>${sw(css("--s2"))}7-day avg ${fmt(d.avg, 2)} kWh` : "")); });
  hit.addEventListener("mouseleave", () => { hideTip(); cross.setAttribute("opacity", 0); });
}
function drawHeat() {
  const box = $("ch-heat"); box.innerHTML = "";
  const n = DAYS.length, W = Math.max(280, box.clientWidth), m = {l: 64, r: 6, t: 4, b: 22};
  const cw = (W - m.l - m.r) / 24, ch = Math.max(1.5, Math.min(10, 560 / n)), H = m.t + ch * n + m.b;
  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, height: H}, box);
  const all = DAYS.flatMap(d => d.k).filter(v => v > 0).sort((a, b) => a - b);
  const vmax = all.length ? all[Math.floor(all.length * 0.98)] : 1;
  const steps = ["--seq-0", "--seq-1", "--seq-2", "--seq-3", "--seq-4", "--seq-5", "--seq-6"].map(css);
  const color = v => steps[Math.min(steps.length - 1, Math.round(v / vmax * (steps.length - 1)))];
  const g = el("g", {}, svg);
  DAYS.forEach((d, i) => d.k.forEach((v, h) => el("rect", {x: (m.l + h * cw).toFixed(1), y: (m.t + i * ch).toFixed(1),
    width: (cw - (cw > 8 ? 1 : 0)).toFixed(1), height: (ch - (ch > 4 ? 1 : 0)).toFixed(1), fill: color(v)}, g)));
  let lastM = "", lastY = -1e9;
  DAYS.forEach((d, i) => { const mo = d.d.slice(0, 7); if (mo === lastM) return; lastM = mo; const y = m.t + i * ch;
    if (y - lastY > 13) { el("text", {x: m.l - 6, y: y + 9, "text-anchor": "end"}, svg).textContent = mlabel(mo); lastY = y; } });
  for (const h of [0, 3, 6, 9, 12, 15, 18, 21]) el("text", {x: m.l + h * cw + cw / 2, y: H - 6, "text-anchor": "middle"}, svg).textContent = hlabel(h).replace(" ", "");
  const hit = el("rect", {x: m.l, y: m.t, width: 24 * cw, height: ch * n, fill: "transparent"}, svg);
  hit.addEventListener("mousemove", ev => { const r = svg.getBoundingClientRect(), sx = W / r.width;
    const h = Math.floor(((ev.clientX - r.left) * sx - m.l) / cw), i = Math.floor(((ev.clientY - r.top) * sx - m.t) / ch);
    if (h < 0 || h > 23 || i < 0 || i >= n) return hideTip();
    showTip(ev, `<b>${dlabel(DAYS[i].d)}</b>, ${hlabel(h)}<br>${fmt(DAYS[i].k[h], 2)} kWh`); });
  hit.addEventListener("mouseleave", hideTip);
  $("heat-legend").innerHTML = "<span class='muted'>kWh per hour</span>" + steps.map((c, i) =>
    `<span style="--c:${c}">${i === 0 ? "0" : i === steps.length - 1 ? fmt(vmax, 1) + "+" : ""}</span>`).join("");
}


// =====================================================================  SEASONS
const SEASONS = [
  {id: "winter", name: "Winter", months: "Dec–Feb", color: "--s1"},
  {id: "spring", name: "Spring", months: "Mar–May", color: "--s3"},
  {id: "summer", name: "Summer", months: "Jun–Aug", color: "--s2"},
  {id: "fall", name: "Fall", months: "Sep–Nov", color: "--s4"},
];
const seasonOf = ds => { const m = +ds.slice(5, 7); return m === 12 || m <= 2 ? "winter" : m <= 5 ? "spring" : m <= 8 ? "summer" : "fall"; };
const seasonYear = ds => { const y = +ds.slice(0, 4), m = +ds.slice(5, 7); return m <= 2 ? y - 1 : y; };  // winter belongs to its December
const instKey = ds => `${seasonYear(ds)}-${seasonOf(ds)}`;
const seasonName = id => SEASONS.find(s => s.id === id).name;
const instLabel = key => { const [y, s] = key.split("-"); return s === "winter" ? `Winter ${y}–${String(+y + 1).slice(2)}` : `${seasonName(s)} ${y}`; };
const BLOCKS = [["Overnight", "12–6 am", 0, 6], ["Morning", "6 am–12 pm", 6, 12], ["Afternoon", "12–6 pm", 12, 18], ["Evening", "6 pm–12 am", 18, 24]];

function ssPeriodDays() {
  const comp = DAYS.filter(d => d.c), L = comp[comp.length - 1].d;
  const dt = s => new Date(s + "T12:00:00"), iso = x => x.toISOString().slice(0, 10);
  const back = n => { const x = dt(L); x.setDate(x.getDate() - n + 1); return iso(x); };
  const p = state.ssPeriod;
  if (p === "instance" && state.ssInstance) return {days: comp.filter(d => instKey(d.d) === state.ssInstance), label: instLabel(state.ssInstance)};
  if (p === "last7") return {days: comp.filter(d => d.d >= back(7)), label: "the last 7 days"};
  if (p === "month") return {days: comp.filter(d => d.d.slice(0, 7) === L.slice(0, 7)), label: `${mlabel(L.slice(0, 7))} so far`};
  if (p === "lastmonth") { const x = dt(L.slice(0, 7) + "-01"); x.setMonth(x.getMonth() - 1); const k = iso(x).slice(0, 7);
    return {days: comp.filter(d => d.d.slice(0, 7) === k), label: mlabel(k)}; }
  if (p === "season") { const k = instKey(L); return {days: comp.filter(d => instKey(d.d) === k), label: `${instLabel(k)} so far`}; }
  return {days: comp.filter(d => d.d >= back(30)), label: "the last 30 days"};
}
// Baseline: for each period day, the average 24-hour profile of comparable days.
function ssBaseline(period) {
  const inPeriod = new Set(period.map(d => d.d));
  const pools = new Map();
  const poolFor = d => {
    const prevKey = `${seasonYear(d.d) - 1}-${seasonOf(d.d)}`;
    const match = state.ssAgainst === "lastyear" ? (x => instKey(x.d) === prevKey) : (x => seasonOf(x.d) === seasonOf(d.d));
    const key = `${state.ssAgainst}|${state.ssAgainst === "lastyear" ? prevKey : seasonOf(d.d)}|${d.w}`;
    if (!pools.has(key)) {
      let cand = DAYS.filter(x => x.c && !inPeriod.has(x.d) && match(x));
      const same = cand.filter(x => x.w === d.w);
      if (same.length >= 3) cand = same;
      pools.set(key, cand.length ? {n: cand.length, prof: Array.from({length: 24}, (_, h) => sum(cand.map(x => x.k[h])) / cand.length)} : null);
    }
    return pools.get(key);
  };
  const out = new Map(); let missing = 0;
  period.forEach(d => { const p = poolFor(d); if (p) out.set(d.d, p.prof); else missing++; });
  return {byDay: out, missing};
}
function renderSeasons() {
  bindShared();
  const N = A.season_norms || {}, cur = state.current, L = DAYS[DAYS.length - 1].d, nowSeason = seasonOf(L);
  // tiles
  $("ss-tiles").innerHTML = SEASONS.filter(s => N[s.id]).map(s => { const n = N[s.id];
    return `<div class="tile" style="--c:${css(s.color)}"><div class="label"><span>${s.name} · ${s.months}</span>${s.id === nowSeason ? '<span class="badge">Now</span>' : ""}</div>
      <div class="value">${fmt(n.avg_daily_kwh)} kWh<span class="muted" style="font-size:13px;font-weight:500"> /day</span></div>
      <div class="row"><span>Weekday · weekend</span><b>${fmt(n.weekday_kwh)} · ${fmt(n.offday_kwh)}</b></div>
      <div class="row"><span>${planName(cur)} per month</span><b>${money(n.cost_per_day[cur] * 30.44, 0)}</b></div>
      <div class="row"><span>Share of the year</span><b>${n.share_of_year_pct != null ? fmt(n.share_of_year_pct, 0) + "%" : "–"}</b></div>
      <div class="row"><span>Busiest hour</span><b>${hlabel(n.peak_hour)}</b></div>
      <div class="note" style="margin-top:6px">${n.days} days over ${n.years} year${n.years > 1 ? "s" : ""}</div></div>`; }).join("");

  // controls
  const insts = (A.seasons || []).map(x => x.key);
  seg($("ss-period"), [["last7", "Last 7 days"], ["last30", "Last 30 days"], ["month", "This month"], ["lastmonth", "Last month"], ["season", "Season so far"]],
    state.ssPeriod, v => { state.ssPeriod = v; save(); renderSeasons(); });
  const sel = $("ss-instance");
  sel.innerHTML = `<option value="">Or pick a season…</option>` + insts.slice().reverse().map(k => `<option value="${k}" ${state.ssPeriod === "instance" && state.ssInstance === k ? "selected" : ""}>${instLabel(k)}</option>`).join("");
  sel.classList.toggle("active", state.ssPeriod === "instance");
  sel.onchange = () => { if (sel.value) { state.ssPeriod = "instance"; state.ssInstance = sel.value; } else state.ssPeriod = "last30"; save(); renderSeasons(); };
  seg($("ss-against"), [["typical", "Typical for the season"], ["lastyear", "Same season last year"]], state.ssAgainst,
    v => { state.ssAgainst = v; save(); renderSeasons(); });

  // comparison
  const {days: P, label} = ssPeriodDays();
  const base = ssBaseline(P);
  const usable = P.filter(d => base.byDay.has(d.d));
  if (!P.length || !usable.length) {
    $("ss-headline").innerHTML = !P.length ? "No complete days in this period yet." :
      `There's no ${state.ssAgainst === "lastyear" ? "data for the same season a year earlier" : "other data from this season"} to compare with. Try “${state.ssAgainst === "lastyear" ? "Typical for the season" : "Same season last year"}”.`;
    ["ss-cmp-tiles", "ch-ss-daily", "ch-ss-profile", "tb-ss-blocks"].forEach(id => $(id).innerHTML = "");
  } else {
    const n = usable.length, act = sum(usable.map(d => sum(d.k))), exp = sum(usable.map(d => sum(base.byDay.get(d.d))));
    const diff = (act - exp) / n, pctd = (act / exp - 1) * 100;
    const ca = price(usable), cb = price(usable, d => base.byDay.get(d.d));
    const dc = ca[cur] - cb[cur];
    const seasonsIn = [...new Set(usable.map(d => seasonOf(d.d)))].map(seasonName).map(x => x.toLowerCase());
    const against = state.ssAgainst === "lastyear" ? `the same ${seasonsIn.join(" and ")} days a year earlier` : `a typical ${seasonsIn.join(" and ")} in your history`;
    const word = Math.abs(pctd) < 2 ? "about the same as" : pctd > 0 ? `<span class="delta up">${fmt(Math.abs(pctd), 0)}% more</span> than` : `<span class="delta down">${fmt(Math.abs(pctd), 0)}% less</span> than`;
    $("ss-headline").innerHTML = `In <b>${label}</b> you used <b>${fmt(act / n)} kWh a day</b>, ${word} ${against} (${fmt(exp / n)} kWh a day). ` +
      (Math.abs(dc) >= 0.01 ? `On ${planName(cur)} that's ${dc > 0 ? `<span class="delta up">${money(dc)} more</span>` : `<span class="delta down">${money(-dc)} less</span>`} over ${n} day${n > 1 ? "s" : ""} (${signedMoney(dc / n * 30.44)} a month).` : "") +
      (base.missing ? ` <span class="muted">${base.missing} day(s) had nothing to compare with and are left out.</span>` : "");
    const tile = (l, v, note) => `<div class="tile"><div class="label">${l}</div><div class="value">${v}</div><div class="note">${note}</div></div>`;
    $("ss-cmp-tiles").innerHTML =
      tile("This period", fmt(act / n) + " kWh/day", `${n} complete days · ${fmt(act, 0)} kWh`) +
      tile(state.ssAgainst === "lastyear" ? "Same season last year" : "Seasonal baseline", fmt(exp / n) + " kWh/day", "matched weekday for weekday") +
      tile("Difference", `${diff >= 0 ? "+" : "−"}${fmt(Math.abs(diff))} kWh/day`, `${pct(pctd, 1)}`) +
      tile(`Cost difference · ${planName(cur)}`, signedMoney(dc), `${signedMoney(dc / n * 30.44)} per month · ${state.basis === "bill" ? "bill impact" : "electricity charge"}`);

    // day-by-day bars with a stepped baseline
    const vals = usable.map(d => sum(d.k)), bl = usable.map(d => sum(base.byDay.get(d.d)));
    const f = frame("ch-ss-daily", 240, 0, Math.max(...vals, ...bl));
    const step = f.iw / usable.length, bw = Math.min(24, Math.max(1, step - 2));
    usable.forEach((d, i) => { const x = f.m.l + i * step + (step - bw) / 2;
      el("path", {d: barPath(x, f.y(0), f.y(vals[i]), bw, Math.min(4, bw / 2)), fill: css("--s1")}, f.svg); });
    let path = ""; usable.forEach((d, i) => { const x0 = f.m.l + i * step, x1 = x0 + step, y = f.y(bl[i]).toFixed(1);
      path += (i ? "L" : "M") + x0.toFixed(1) + "," + y + "L" + x1.toFixed(1) + "," + y; });
    el("path", {d: path, fill: "none", stroke: css("--text-secondary"), "stroke-width": 2, "stroke-linejoin": "round"}, f.svg);
    const every = Math.ceil(usable.length / Math.max(1, Math.floor(f.iw / 64)));
    usable.forEach((d, i) => { if (i % every) return; el("text", {x: f.m.l + i * step + step / 2, y: f.H - 8, "text-anchor": "middle"}, f.svg).textContent = dlabel(d.d).replace(/, \d{4}$/, ""); });
    hoverBands(f, usable.length, step, (ev, i) => { const d = usable[i], dd = vals[i] - bl[i];
      showTip(ev, `<b>${WEEKDAY_NAMES[new Date(d.d + "T12:00:00").getDay()]} ${dlabel(d.d)}</b>${d.w ? " <span class='muted'>· weekend/holiday</span>" : ""}<br>` +
        `${sw(css("--s1"))}${fmt(vals[i], 1)} kWh<br>${sw(css("--text-secondary"))}Baseline ${fmt(bl[i], 1)} kWh<br>` +
        `<b>${dd >= 0 ? "+" : "−"}${fmt(Math.abs(dd), 1)} kWh</b> (${pct((vals[i] / bl[i] - 1) * 100)})`); });
    $("ss-daily-sub").textContent = `kWh per day in ${label} against the baseline for that day`;

    // average day
    const avgP = Array.from({length: 24}, (_, h) => sum(usable.map(d => d.k[h])) / n);
    const avgB = Array.from({length: 24}, (_, h) => sum(usable.map(d => base.byDay.get(d.d)[h])) / n);
    hourLines("ch-ss-profile", [{label: "This period", color: css("--s1"), values: avgP},
                                {label: "Baseline", color: css("--text-secondary"), values: avgB, dash: "5 4"}]);
    // blocks table
    const tot = sum(avgP) - sum(avgB);
    $("tb-ss-blocks").innerHTML = `<thead><tr><th>Time of day</th><th>This period</th><th>Baseline</th><th>Difference</th><th>Share of change</th></tr></thead><tbody>` +
      BLOCKS.map(([nm, rng, a, b]) => { const pa = sum(avgP.slice(a, b)), pb = sum(avgB.slice(a, b)), dd = pa - pb;
        return `<tr><td>${nm} <span class="muted">${rng}</span></td><td>${fmt(pa)}</td><td>${fmt(pb)}</td>` +
          `<td class="${dd > 0.05 ? "pos" : dd < -0.05 ? "neg" : ""}">${dd >= 0 ? "+" : "−"}${fmt(Math.abs(dd))}</td>` +
          `<td>${Math.abs(tot) > 0.1 ? fmt(dd / tot * 100, 0) + "%" : "–"}</td></tr>`; }).join("") +
      `<tr><td><b>Whole day</b></td><td><b>${fmt(sum(avgP))}</b></td><td><b>${fmt(sum(avgB))}</b></td><td><b>${tot >= 0 ? "+" : "−"}${fmt(Math.abs(tot))}</b></td><td></td></tr></tbody>`;
  }

  // history chart: avg kWh/day per season, with a tick for the typical value of that season
  const H = A.seasons || [];
  if (H.length) {
    const vals = H.map(x => x.avg_daily_kwh), typ = H.map(x => N[x.season] ? N[x.season].avg_daily_kwh : null);
    const f = frame("ch-ss-history", 260, 0, Math.max(...vals, ...typ.filter(v => v != null)));
    const step = f.iw / H.length, bw = Math.min(30, step * 0.55);
    H.forEach((x, i) => { const bx = f.m.l + i * step + (step - bw) / 2;
      el("path", {d: barPath(bx, f.y(0), f.y(x.avg_daily_kwh), bw), fill: css("--s1"), "fill-opacity": x.partial ? .4 : 1}, f.svg);
      if (typ[i] != null) el("line", {x1: bx - 5, x2: bx + bw + 5, y1: f.y(typ[i]), y2: f.y(typ[i]), stroke: css("--text-primary"), "stroke-width": 2, "stroke-linecap": "round"}, f.svg);
      if (step >= 40) el("text", {x: bx + bw / 2, y: f.y(Math.max(x.avg_daily_kwh, typ[i] || 0)) - 6, "text-anchor": "middle", class: "val"}, f.svg).textContent = fmt(x.avg_daily_kwh);
    });
    xLabels(f, H.map(x => (x.season === "winter" ? `Win ’${String(x.year).slice(2)}–${String(x.year + 1).slice(2)}` : `${seasonName(x.season).slice(0, 3)} ’${String(x.year).slice(2)}`)), step,
      Math.ceil(H.length / Math.max(1, Math.floor(f.iw / 64))));
    hoverBands(f, H.length, step, (ev, i) => { const x = H[i];
      showTip(ev, `<b>${x.label}</b>${x.partial ? ` <span class="muted">(${x.days} of ${x.season_days} days)</span>` : ""}<br>` +
        `${sw(css("--s1"))}${fmt(x.avg_daily_kwh)} kWh/day · ${fmt(x.kwh, 0)} kWh total<br>` +
        `Typical ${x.season}: ${fmt(typ[i])} kWh/day${x.vs_typical_pct != null ? ` (${pct(x.vs_typical_pct)})` : ""}<br>` +
        (x.vs_prev_year_pct != null ? `vs a year earlier: ${pct(x.vs_prev_year_pct)}<br>` : "") +
        `${planName(cur)}: ${money(x.cost[cur])} (${money(x.cost_per_day[cur])}/day)`); });
    $("tb-ss-history").innerHTML = `<thead><tr><th>Season</th><th>Days</th><th>kWh</th><th>kWh/day</th><th>vs typical</th><th>vs year before</th><th>${planName(cur)}</th><th>On-peak share</th></tr></thead><tbody>` +
      H.slice().reverse().map(x => `<tr><td>${x.label}${x.partial ? " <span class='muted'>(partial)</span>" : ""}</td><td>${x.days}</td><td>${fmt(x.kwh, 0)}</td><td>${fmt(x.avg_daily_kwh)}</td>` +
        `<td>${x.vs_typical_pct != null ? pct(x.vs_typical_pct) : "–"}</td><td>${x.vs_prev_year_pct != null ? pct(x.vs_prev_year_pct) : "–"}</td>` +
        `<td>${money(x.cost[cur])}</td><td>${fmt(x.tou_share.on_peak, 0)}%</td></tr>`).join("") + "</tbody>";
  }
  // typical-day profiles per season
  const avail = SEASONS.filter(s => N[s.id]);
  $("ss-profile-legend").innerHTML = avail.map(s => `<span class="line" style="--c:var(${s.color})">${s.name}</span>`).join("");
  if (avail.length) hourLines("ch-ss-norms", avail.map(s => ({label: s.name, color: css(s.color), values: N[s.id].profile})), {height: 260});
}
const WEEKDAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

// =====================================================================  PLAN WHAT-IF
function renderPlans() {
  bindShared();
  const cur = state.current;
  seg($("pl-current"), PLANS.map(p => [p.id, p.name]), cur, v => { setPlan(v); renderPlans(); });
  const days = rangeDays(), P = price(days);
  const nMonths = Math.max(1, days.length / 30.44);
  const costs = {tou: P.tou, ulo: P.ulo, tiered: P.tiered};
  const best = PLANS.reduce((a, b) => costs[b.id] < costs[a.id] ? b : a).id;
  const base = costs[cur];

  if (best === cur) {
    const second = PLANS.filter(p => p.id !== cur).reduce((a, b) => costs[b.id] < costs[a.id] ? b : a);
    $("pl-headline").innerHTML = `Your current plan, <b>${planName(cur)}</b>, is already the cheapest for ${rangeText()}. ` +
      `The next best, ${second.name}, would have cost <span class="delta up">${money(costs[second.id] - base)} more</span>.`;
  } else {
    const save_ = base - costs[best];
    $("pl-headline").innerHTML = `Switching from <b>${planName(cur)}</b> to <b>${planName(best)}</b> would have saved ` +
      `<span class="delta down">${money(save_)}</span> over ${rangeText()} (${fmt(save_ / base * 100, 1)}%, about ${money(save_ / nMonths)} a month).`;
  }
  $("pl-cards").innerHTML = PLANS.map(p => {
    const c = costs[p.id], d = c - base;
    return `<div class="pcard ${p.id === cur ? "current" : ""}" style="--c:${css(p.color)}">
      <div class="name">${p.name}${p.id === cur ? '<span class="badge">Your plan</span>' : ""}${p.id === best ? '<span class="badge best">✓ Cheapest</span>' : ""}</div>
      <div class="big">${money(c)}</div>
      <div class="row"><span>Per month</span><b>${money(c / nMonths)}</b></div>
      <div class="row"><span>Effective rate</span><b>${cents(c / P.kwh)}/kWh</b></div>
      <div class="diff">${p.id === cur ? `<span class="muted">Baseline · ${fmt(P.kwh, 0)} kWh</span>` : `vs your plan: ${deltaSpan(d, base)}`}</div></div>`;
  }).join("");

  $("pl-chart-sub").textContent = `${state.basis === "bill" ? "Estimated bill impact" : "Electricity charge"} per month · * partial month. ${basisNote()}`;
  const cats = P.months.map(m => ({short: mshort(m.key) + (m.days < m.dim ? "*" : ""), long: mlabel(m.key) + (m.days < m.dim ? ` (${m.days} days)` : "")}));
  groupedBars("ch-plans", cats, PLANS.map(p => ({label: p.name, color: css(p.color), values: P.months.map(m => m[p.id])})),
    {yFmt: v => "$" + fmt(v, 0), tipFmt: v => money(v)});
  $("tb-plans").innerHTML = `<thead><tr><th>Month</th><th>kWh</th>${PLANS.map(p => `<th>${p.name}</th>`).join("")}<th>Best vs yours</th></tr></thead><tbody>` +
    P.months.map(m => { const b = Math.min(m.tou, m.ulo, m.tiered);
      return `<tr><td>${mlabel(m.key)}${m.days < m.dim ? "*" : ""}</td><td>${fmt(m.kwh, 0)}</td>` +
        PLANS.map(p => `<td class="${m[p.id] === b ? "best" : ""}">${money(m[p.id])}</td>`).join("") +
        `<td>${signedMoney(b - m[cur])}</td></tr>`; }).join("") +
    `<tr><td><b>Total</b></td><td><b>${fmt(P.kwh, 0)}</b></td>${PLANS.map(p => `<td><b>${money(costs[p.id])}</b></td>`).join("")}<td><b>${signedMoney(costs[best] - base)}</b></td></tr></tbody>`;
  const s = SCHED[SCHED.length - 1];
  $("pl-prices").textContent = `Current prices (from ${dlabel(s.effective)}): TOU ${cents(s.tou.o)} / ${cents(s.tou.m)} / ${cents(s.tou.p)} (off/mid/on) · ` +
    `ULO ${cents(s.ulo.u)} overnight, ${cents(s.ulo.w)} weekend, ${cents(s.ulo.m)} mid, ${cents(s.ulo.p)} on-peak · Tiered ${cents(s.tiered.tier1)} / ${cents(s.tiered.tier2)}. ` +
    `Earlier days use the prices in effect at the time.`;
}

// =====================================================================  SHIFT WHAT-IF
let dragging = null;
function renderShiftControls() {
  $("sh-presets").innerHTML = PRESETS.map(p => `<button class="chip" data-id="${p.id}" aria-pressed="${state.shift.preset === p.id}"><b>${esc(p.title)}</b><small>${esc(p.note)}</small></button>`).join("") +
    `<button class="chip" data-id="custom" aria-pressed="${state.shift.preset === "custom"}"><b>Custom</b><small>Pick your own hours below</small></button>`;
  $("sh-presets").querySelectorAll(".chip").forEach(b => b.onclick = () => {
    const p = PRESETS.find(x => x.id === b.dataset.id);
    state.shift = p ? {preset: p.id, ...structuredClone(p), kwh: p.kwh ?? state.shift.kwh ?? 5, pct: p.pct ?? state.shift.pct ?? 25}
                    : {...state.shift, preset: "custom"};
    save(); renderShift();
  });

  // Hour grid: header, from-row, to-row, then price reference rows.
  const ref = D.reference_day, s = SCHED[ref.schedule];
  $("sh-season").textContent = `${ref.season} (${dlabel(s.effective)} prices)`;
  const touP = [...ref.tou].map(c => s.tou[c]), uloP = [...ref.ulo].map(c => s.ulo[c]);
  const maxP = Math.max(...touP, ...uloP);
  const steps = ["--seq-0", "--seq-1", "--seq-2", "--seq-3", "--seq-4", "--seq-5"].map(css);
  const shade = v => steps[Math.min(steps.length - 1, Math.round(v / maxP * (steps.length - 1)))];
  const ink = hex => { const n = parseInt(hex.slice(1), 16), r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) > 150 ? "#191919" : "#ffffff"; };
  const cfg = state.shift;
  let html = `<div></div>` + Array.from({length: 24}, (_, h) => `<div class="hl">${h % 12 === 0 ? (h ? "12p" : "12a") : h % 12}</div>`).join("");
  for (const [row, label, sub] of [["from", "Move from", ""], ["to", "Move to", ""]]) {
    html += `<div class="rl"><b>${label}</b>${sub}</div>` + Array.from({length: 24}, (_, h) =>
      `<div class="hcell ${row} ${cfg[row].includes(h) ? "on" : ""}" data-row="${row}" data-h="${h}" tabindex="0" role="checkbox" aria-checked="${cfg[row].includes(h)}" aria-label="${label} ${hlabel(h)}"></div>`).join("");
  }
  for (const [label, arr] of [["TOU ¢", touP], ["ULO ¢", uloP]]) {
    html += `<div class="rl">${label}</div>` + arr.map((p, h) => { const bg = shade(p);
      return `<div class="pcell" style="background:${bg};color:${ink(bg)}" title="${hlabel(h)}: ${cents(p)}/kWh">${fmt(p * 100, 0)}</div>`; }).join("");
  }
  const grid = $("sh-grid"); grid.innerHTML = html;
  const toggle = (cell, on) => {
    const row = cell.dataset.row, other = row === "from" ? "to" : "from", h = +cell.dataset.h;
    const set = new Set(state.shift[row]); on ? set.add(h) : set.delete(h); state.shift[row] = [...set];
    if (on) state.shift[other] = state.shift[other].filter(x => x !== h);
    state.shift.preset = "custom";
  };
  grid.querySelectorAll(".hcell").forEach(cell => {
    cell.addEventListener("pointerdown", e => { e.preventDefault(); dragging = {row: cell.dataset.row, on: !cell.classList.contains("on")};
      toggle(cell, dragging.on); paintGrid(); updateShift(); });
    cell.addEventListener("pointerenter", () => { if (dragging && cell.dataset.row === dragging.row) { toggle(cell, dragging.on); paintGrid(); updateShift(); } });
    cell.addEventListener("keydown", e => { if (e.key === " " || e.key === "Enter") { e.preventDefault(); toggle(cell, !cell.classList.contains("on")); paintGrid(); updateShift(); } });
  });
  // amount
  seg($("sh-mode"), [["pct", "% of usage"], ["kwh", "kWh per day"]], cfg.mode, v => { state.shift.mode = v; state.shift.preset = "custom"; save(); renderShiftAmount(); updateShift(); });
  seg($("sh-days"), [["weekdays", "Weekdays"], ["all", "Every day"]], cfg.days, v => { state.shift.days = v; state.shift.preset = "custom"; save(); updateShift(); });
  renderShiftAmount();
  bindShared();
}
addEventListener("pointerup", () => { if (dragging) { dragging = null; save(); paintPresets(); } });
function paintGrid() {
  $("sh-grid").querySelectorAll(".hcell").forEach(c => { const on = state.shift[c.dataset.row].includes(+c.dataset.h);
    c.classList.toggle("on", on); c.setAttribute("aria-checked", on); });
}
function paintPresets() { $("sh-presets").querySelectorAll(".chip").forEach(b => b.setAttribute("aria-pressed", b.dataset.id === state.shift.preset)); }
function renderShiftAmount() {
  const r = $("sh-amount"), c = state.shift;
  if (c.mode === "pct") { r.min = 0; r.max = 100; r.step = 5; r.value = c.pct ?? 25; }
  else { r.min = 0; r.max = 20; r.step = 0.5; r.value = c.kwh ?? 5; }
  r.oninput = () => { if (c.mode === "pct") state.shift.pct = +r.value; else state.shift.kwh = +r.value;
    state.shift.preset = "custom"; paintPresets(); updateShift(); };
  r.onchange = save;
}
function renderShift() { renderShiftControls(); updateShift(); }
function updateShift() {
  const cfg = shiftConfig(), c = state.shift;
  $("sh-amount-label").textContent = c.mode === "pct" ? `${c.pct}% of the usage in the "from" hours` : `${fmt(c.kwh)} kWh per day (or all the "from" usage, if less)`;
  const days = rangeDays(), before = price(days), sh = shifter(cfg), after = price(days, sh), st = sh.stats();
  const cur = state.current, nMonths = Math.max(1, days.length / 30.44);
  const saving = id => before[id] - after[id];
  const bestAfter = PLANS.reduce((a, b) => after[b.id] < after[a.id] ? b : a).id;

  if (!cfg.from.length || !cfg.to.length) {
    $("sh-headline").innerHTML = `Pick at least one <b>“from”</b> hour and one <b>“to”</b> hour above.`;
  } else {
    const sv = saving(cur), dayWord = cfg.days === "weekdays" ? "weekday " : "";
    let h = `Moving ${c.mode === "pct" ? `<b>${c.pct}%</b> of your ` : `up to <b>${fmt(c.kwh)} kWh</b> of your `}${dayWord}usage from <b>${hoursText(cfg.from)}</b> to <b>${hoursText(cfg.to)}</b> ` +
      `(${fmt(st.moved / Math.max(1, st.nDays), 1)} kWh a day, ${fmt(st.moved, 0)} kWh in total) would ` +
      (Math.abs(sv) < 0.005 ? `make no difference on <b>${planName(cur)}</b>` :
        sv > 0 ? `save <span class="delta down">${money(sv)}</span> on your <b>${planName(cur)}</b> plan` :
                 `cost <span class="delta up">${money(-sv)} more</span> on your <b>${planName(cur)}</b> plan`) +
      ` over ${rangeText()}${Math.abs(sv) >= 0.005 ? ` (about ${money(Math.abs(sv) / nMonths)} a month)` : ""}.`;
    const bestBefore = PLANS.reduce((a, b) => before[b.id] < before[a.id] ? b : a).id;
    if (bestAfter !== cur && bestAfter !== bestBefore) {
      h += ` It would also make <b>${planName(bestAfter)}</b> your cheapest plan: with the shift, it costs ${money(before[cur] - after[bestAfter])} less than you pay today.`;
    } else if (bestAfter !== cur) {
      h += ` <span class="muted">(${planName(bestAfter)} is cheaper than your plan either way; see Plan what-if.)</span>`;
    }
    $("sh-headline").innerHTML = h;
  }
  $("sh-cards").innerHTML = PLANS.map(p => {
    const sv = saving(p.id);
    return `<div class="pcard ${p.id === cur ? "current" : ""}" style="--c:${css(p.color)}">
      <div class="name">${p.name}${p.id === cur ? '<span class="badge">Your plan</span>' : ""}${p.id === bestAfter ? '<span class="badge best">✓ Cheapest after shift</span>' : ""}</div>
      <div class="big">${money(after[p.id])}</div>
      <div class="row"><span>Before the shift</span><b>${money(before[p.id])}</b></div>
      <div class="row"><span>Change per month</span><b>${signedMoney(-sv / nMonths)}</b></div>
      <div class="diff">${p.id === "tiered" ? '<span class="muted">Tiered doesn\'t depend on the time of day</span>' : `Shift effect: ${deltaSpan(-sv, before[p.id])}`}</div></div>`;
  }).join("");

  // profiles on the days the shift applies to
  const applies = days.filter(d => d.c && (cfg.days === "all" || !d.w));
  const avg = (fn) => Array.from({length: 24}, (_, h) => applies.length ? sum(applies.map(d => fn(d)[h])) / applies.length : null);
  const sh2 = shifter(cfg);
  hourLines("ch-shift-profile", [
    {label: "Before", color: css("--text-secondary"), values: avg(d => d.k), dash: "5 4"},
    {label: "After shift", color: css("--s3"), values: avg(sh2)},
  ], {bands: [{hours: cfg.from, color: css("--from")}, {hours: cfg.to, color: css("--to")}]});

  $("sh-monthly-sub").textContent = `${planName(cur)}: savings per month (negative = costs more). ${state.basis === "bill" ? "Estimated bill impact." : "Electricity charge."}`;
  const am = new Map(after.months.map(m => [m.key, m]));
  singleBars("ch-shift-monthly", before.months.map(m => ({short: mshort(m.key), long: mlabel(m.key) + (m.days < m.dim ? ` (${m.days} days)` : "")})),
    before.months.map(m => m[cur] - am.get(m.key)[cur]),
    {height: 222, color: css("--s3"), yFmt: v => "$" + fmt(v, Math.abs(v) < 10 && v % 1 ? 1 : 0), tipFmt: v => `${v >= 0 ? "Saves" : "Costs"} ${money(Math.abs(v))}`, labelFmt: v => money(v, Math.abs(v) >= 10 ? 0 : 2)});
}

// =====================================================================  DATA
function renderData() {
  const S = A.summary, last = DAYS[DAYS.length - 1].d;
  const tiles = [
    ["Data range", `${DAYS.length} days`, `${dlabel(DAYS[0].d)} – ${dlabel(last)}`],
    ["Total readings", fmt(S.total_kwh, 0) + " kWh", `${S.interval_minutes}-minute intervals · ${S.missing_hours} missing hours`],
    ["Page built", D.generated, D.last_import ? `last import ${D.last_import}` : ""],
  ];
  if (!SERVER) $("dt-update").textContent = "This file is a snapshot. Rebuild it on the server with gb report.";
  $("dt-tiles").innerHTML = tiles.map(([l, v, n]) => `<div class="tile"><div class="label">${l}</div><div class="value" style="font-size:20px">${esc(v)}</div><div class="note">${esc(n)}</div></div>`).join("");
  $("tb-prices").innerHTML = `<thead><tr><th>From</th><th>TOU off</th><th>TOU mid</th><th>TOU on</th><th>ULO overnight</th><th>ULO weekend</th><th>ULO mid</th><th>ULO on</th><th>Tier 1</th><th>Tier 2</th><th>OER</th><th>Source</th></tr></thead><tbody>` +
    SCHED.map(s => `<tr><td>${dlabel(s.effective)}</td>${[s.tou.o, s.tou.m, s.tou.p, s.ulo.u, s.ulo.w, s.ulo.m, s.ulo.p, s.tiered.tier1, s.tiered.tier2].map(v => `<td>${fmt(v * 100, 1)}</td>`).join("")}` +
      `<td>${fmt(s.oer * 100, 1)}%</td><td style="text-align:left" class="muted">${esc(s.note)}</td></tr>`).join("") + "</tbody>";
  const dl = (name, rows) => { const blob = new Blob([rows.map(r => r.join(",")).join("\n") + "\n"], {type: "text/csv"});
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000); };
  $("dl-hourly").onclick = () => dl("hourly-usage.csv", [["date", "hour", "kwh", "tou_period", "ulo_period"],
    ...DAYS.flatMap(d => d.k.map((v, h) => [d.d, h, v, {o: "off_peak", m: "mid_peak", p: "on_peak"}[d.t[h]], {u: "ultra_low", w: "weekend_off_peak", m: "mid_peak", p: "on_peak"}[d.u[h]]]))]);
  $("dl-daily").onclick = () => dl("daily-usage.csv", [["date", "day", "kwh", "weekend_or_holiday", "complete"], ...A.daily.map(d => [d.date, d.dow, d.kwh, d.off_day, d.complete])]);
  $("dl-monthly").onclick = () => { const P = price(DAYS);
    dl(`monthly-costs-${state.basis}.csv`, [["month", "kwh", "days", "tou", "ulo", "tiered"], ...P.months.map(m => [m.key, m.kwh.toFixed(2), m.days, m.tou.toFixed(2), m.ulo.toFixed(2), m.tiered.toFixed(2)])]); };
}

// =====================================================================  server: accounts and uploads
let SERVER = false, ME = null, EMPTY = false;
async function api(path, {method = "GET", json, form} = {}) {
  const opt = {method, credentials: "same-origin", headers: {}};
  if (method !== "GET") opt.headers["X-GB"] = "1";
  if (json) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(json); }
  if (form) opt.body = form;
  let res;
  try { res = await fetch(path, opt); } catch { throw Object.assign(new Error("Can't reach the server. Check your connection."), {status: 0}); }
  let data = {};
  try { data = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) {
    if (res.status === 401 && path !== "api/login") { showAuth("login", "Your session ended. Please log in again."); }
    throw Object.assign(new Error(data.error || `Request failed (${res.status}).`), {status: res.status, data});
  }
  return data;
}
function setPlan(v) {
  state.current = v; save();
  if (SERVER && ME) { ME.current_plan = v; api("api/plan", {method: "POST", json: {plan: v}}).catch(() => {}); }
}
const msg = (id, text, kind = "err") => { const m = $(id); m.textContent = text || ""; m.className = "form-msg " + (text ? kind : ""); };

// ---- log in / sign up / forced password change
const pwProblem = pw => pw.length < 8 || !/\d/.test(pw) || !/[^A-Za-z0-9\s]/.test(pw)
  ? "Use a password of at least 8 characters, including a number and a symbol (e.g. ! ? # $ % -)." : "";
let authMode = "login", canSignup = false;
// Sign-up: check the username as it's typed (format here, availability on the server).
let nameTimer = null, nameSeq = 0, nameState = null;   // nameState: {name, available} of the latest answer
const NAME_RE = /^[a-z0-9][a-z0-9._-]{2,31}$/;
function nameHint(text, kind = "") { const h = $("name-hint"); h.textContent = text; h.className = "name-hint " + kind; }
function checkName() {
  clearTimeout(nameTimer); nameState = null;
  if (authMode !== "signup") return nameHint("");
  const name = $("auth-form").username.value.trim().toLowerCase();
  if (!name) return nameHint("");
  if (name.length < 3) return nameHint("At least 3 characters.", "bad");
  if (!NAME_RE.test(name)) return nameHint("Use letters, numbers, dot, dash or underscore, starting with a letter or number.", "bad");
  nameHint("Checking…");
  const seq = ++nameSeq;
  nameTimer = setTimeout(async () => {
    try {
      const r = await api("api/username-available?name=" + encodeURIComponent(name));
      if (seq !== nameSeq) return;  // a newer keystroke is being checked
      nameState = {name, available: r.available};
      nameHint(r.available ? `✓ ${name} is available` : `✗ ${r.message}`, r.available ? "ok" : "bad");
    } catch (e) { if (seq === nameSeq) nameHint(e.message, "bad"); }
  }, 400);
}
function showAuth(mode, note) {
  ME = mode === "change" ? ME : null;
  document.querySelectorAll(".page").forEach(s => s.hidden = true);
  $("loading").hidden = true; $("tabs").hidden = true; $("user-link").hidden = true; $("foot").textContent = "";
  $("auth").hidden = false;
  setAuthMode(mode);
  if (note) msg("auth-msg", note);
}
function setAuthMode(mode) {
  authMode = mode;
  const f = $("auth-form");
  $("auth-mode").hidden = mode === "change" || !canSignup;
  if (!$("auth-mode").hidden) seg($("auth-mode"), [["login", "Log in"], ["signup", "Create account"]], mode, v => setAuthMode(v));
  $("auth-title").textContent = {login: "Log in", signup: "Create your account", change: "Choose a new password"}[mode];
  $("auth-sub").textContent = mode === "change" ? `Your password was reset. Pick a new one to continue, ${ME ? ME.username : ""}.`
    : mode === "signup" ? "You'll need the invite code from the person who shared this site."
    : "See your home's electricity use, what it costs on each Ontario price plan, and how to pay less.";
  $("auth-submit").textContent = {login: "Log in", signup: "Create account", change: "Save new password"}[mode];
  $("pw-label").textContent = mode === "login" ? "Password" : "New password (8+ characters, with a number and a symbol)";
  f.password.autocomplete = mode === "login" ? "current-password" : "new-password";
  f.querySelectorAll(".fld[data-for]").forEach(l => l.hidden = !l.dataset.for.split(" ").includes(mode));
  msg("auth-msg", "");
  checkName();
}
async function submitAuth(ev) {
  ev.preventDefault();
  const f = $("auth-form"), v = n => f[n].value;
  if (authMode !== "change" && !v("username").trim()) return msg("auth-msg", "Enter your username.");
  if (!v("password")) return msg("auth-msg", "Enter your password.");
  if (authMode !== "login") {
    if (pwProblem(v("password"))) return msg("auth-msg", pwProblem(v("password")));
    if (v("password") !== v("confirm")) return msg("auth-msg", "The passwords don't match.");
  }
  if (authMode === "signup" && !v("invite").trim()) return msg("auth-msg", "Enter the invite code.");
  if (authMode === "signup" && nameState && !nameState.available && nameState.name === v("username").trim().toLowerCase())
    return msg("auth-msg", "That username is taken; choose another.");
  $("auth-submit").disabled = true;
  try {
    if (authMode === "change") {
      await api("api/password", {method: "POST", json: {current: v("current"), new: v("password")}});
      ME.must_change_password = false;
    } else {
      const r = await api(authMode === "login" ? "api/login" : "api/signup", {method: "POST",
        json: {username: v("username"), password: v("password"), invite: v("invite")}});
      ME = r.user;
    }
    f.reset(); $("auth").hidden = true;
    if (ME.must_change_password) return showAuth("change");
    await enterApp();
  } catch (e) { msg("auth-msg", e.message); }
  finally { $("auth-submit").disabled = false; }
}
async function logout() {
  try { await api("api/logout", {method: "POST"}); } catch { /* ignore */ }
  D = A = null; ME = null; location.hash = "";
  showAuth("login");
}

// ---- after login: load this user's dashboard
async function enterApp() {
  loadState("gb-state-v1:" + ME.username);
  state.current = ME.current_plan || "tou";
  $("user-name").textContent = ME.username; $("user-link").hidden = false;
  $("auth").hidden = true; $("loading").hidden = false; $("loading").textContent = "Loading your energy data…";
  await loadData();
  $("loading").hidden = true;
  route();
}
async function loadData() {
  const d = await api("api/data");
  EMPTY = !!d.empty;
  document.querySelectorAll(".tabs a").forEach(a => a.hidden = (EMPTY && !a.hasAttribute("data-server")) ||
    (a.hasAttribute("data-admin") && !ME.is_admin));
  $("tabs").hidden = false;
  if (EMPTY) { D = A = null; $("brand-sub").textContent = "Green Button"; $("foot").textContent = ""; return; }
  start(d);
}
function start(d) {
  D = d; A = D.analysis; DAYS = D.days; MONTHS_META = D.months; SCHED = D.schedules;
  if (!state.current || !PLANS.some(p => p.id === state.current)) state.current = D.current_plan || "tou";
  $("brand-sub").textContent = `Green Button · data to ${dlabel(DAYS[DAYS.length - 1].d)}`;
  $("foot").textContent = `Built ${D.generated} from Green Button data. Prices: Ontario Energy Board Regulated Price Plan; check oeb.ca for current rates. Estimates only, not a bill.`;
}

// ---- upload page
function renderUpload() {
  uploadHead();
  loadImports();
  renderAuto();
}
function uploadHead() {
  $("up-title").textContent = EMPTY ? `Welcome, ${ME.username}! Upload your Green Button data` : "Upload Green Button data";
  $("up-sub").textContent = EMPTY
    ? "Let this site fetch your usage from Alectra automatically, or upload XML files yourself. Your dashboard appears once there are at least two days of hourly readings; more history (up to 2 years) makes the seasonal comparisons and the projection better."
    : "Fetch it automatically from Alectra, or add XML files any time. Overlapping data is merged.";
}
async function loadImports() {
  try {
    const r = await api("api/imports");
    $("up-coverage").textContent = r.count ? `${fmt(r.count, 0)} readings stored, ${dlabel(r.first.slice(0, 10))} – ${dlabel(r.last.slice(0, 10))}` : "Nothing uploaded yet.";
    $("tb-imports").innerHTML = r.imports.length ? `<thead><tr><th>File</th><th>Readings</th><th>Covers</th><th>Added</th></tr></thead><tbody>` +
      r.imports.map(i => `<tr><td title="${esc(i.filename)}">${esc(i.filename.length > 34 ? i.filename.slice(0, 31) + "…" : i.filename)}${i.source === "upload" ? "" : ` <span class="muted">(${esc(i.source)})</span>`}</td>` +
        `<td>${fmt(i.readings, 0)}</td><td>${i.first ? i.first.slice(0, 10) + " – " + i.last.slice(0, 10) : ""}</td><td>${esc(i.imported_at)}</td></tr>`).join("") + "</tbody>" : "";
  } catch (e) { if (e.status !== 401) $("up-coverage").textContent = e.message; }
}
async function uploadFiles(files) {
  files = [...files].filter(f => f.size);
  if (!files.length) return;
  const bad = files.filter(f => !/\.xml$/i.test(f.name));
  if (bad.length === files.length) return msg("up-msg", "Choose Green Button .xml files.");
  if (files.length > 30) return msg("up-msg", "Upload at most 30 files at a time.");
  const big = files.find(f => f.size > 25 * 1024 * 1024);
  if (big) return msg("up-msg", `${big.name} is larger than 25 MB.`);
  const form = new FormData(); files.forEach(f => form.append("files", f, f.name));
  msg("up-msg", `Uploading and reading ${files.length} file${files.length > 1 ? "s" : ""}…`, "ok");
  $("tb-up-results").innerHTML = "";
  let r;
  try { r = await api("api/upload", {method: "POST", form}); }
  catch (e) { r = e.data && e.data.results ? e.data : null; if (!r) return msg("up-msg", e.message); }
  $("tb-up-results").innerHTML = `<thead><tr><th>File</th><th>Result</th></tr></thead><tbody>` + r.results.map(x =>
    `<tr><td>${esc(x.file)}</td>${x.error ? `<td class="err">${esc(x.error)}</td>` : `<td class="ok">${fmt(x.readings, 0)} readings, ${x.first} – ${x.last}</td>`}</tr>`).join("") + "</tbody>";
  if (!r.imported) return msg("up-msg", "Nothing was imported. See the reasons below.");
  msg("up-msg", "Imported. Updating your dashboard…", "ok");
  const wasEmpty = EMPTY;
  try { await loadData(); } catch (e) { return msg("up-msg", e.message); }
  uploadHead(); loadImports();
  if (EMPTY) return msg("up-msg", "Imported, but that's not enough data yet: upload at least two full days of hourly readings.");
  msg("up-msg", `Imported ${fmt(r.imported, 0)} readings. ` + (wasEmpty ? "Your dashboard is ready." : "Your dashboard is updated."), "ok");
  if (wasEmpty) setTimeout(() => { location.hash = "#overview"; }, 900);
}
function bindUpload() {
  const drop = $("drop"), input = $("up-files");
  input.onchange = () => { uploadFiles(input.files); input.value = ""; };
  ["dragenter", "dragover"].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.remove("over"); }));
  drop.addEventListener("drop", e => uploadFiles(e.dataTransfer.files));
}

// ---- automatic download from Alectra (Upload page)
let AUTO = null, autoTimer = null, autoEditing = false;
// Fill empty fields of the set-up form with the details already on file (the user's own saved
// details), so they can check they're right.
function prefillAuto() {
  const f = $("auto-form"), p = AUTO && AUTO.prefill;
  if (!p) return;
  for (const k of ["account_name", "account_number", "phone"]) if (p[k] && !f[k].value) f[k].value = p[k];
}
async function renderAuto() {
  clearTimeout(autoTimer);
  try { AUTO = await api("api/alectra"); } catch { return; }
  const card = $("auto-card");
  card.hidden = !AUTO.available;
  if (!AUTO.available) return;
  const pending = AUTO.configured && (AUTO.requested_at || AUTO.last_status === "running");
  const setup = !AUTO.configured || autoEditing || AUTO.unreadable;
  $("auto-form").hidden = !setup; $("auto-status").hidden = setup;
  $("auto-cancel").hidden = !(AUTO.configured && autoEditing);
  const badge = $("auto-badge");
  badge.hidden = !AUTO.configured;
  badge.className = "badge " + (AUTO.configured && AUTO.enabled && AUTO.last_status !== "error" ? "on" : AUTO.last_status === "error" ? "warn" : "");
  badge.textContent = !AUTO.configured ? "" : pending ? "Downloading soon" : !AUTO.enabled ? "Paused" : AUTO.last_status === "error" ? "Needs attention" : "On";
  if (setup) prefillAuto();
  $("auto-sub").textContent = setup
    ? "Enter the details from your Alectra bill and new usage is added to your history every day, with no files to handle. They're stored encrypted on this server."
    : "New usage is fetched every morning and added to your history.";
  if (!setup) {
    const rows = [
      ["Alectra account", `${esc(AUTO.account_name)} · ${esc(AUTO.account_number)}`],
      ["Phone", esc(AUTO.phone)],
      ["Status", pending ? (AUTO.last_status === "running" ? "Downloading now…" : "Waiting to start (usually within 10 minutes)")
        : !AUTO.enabled ? "Paused" : "Daily, around 7:30 am"],
      ["Last download", AUTO.last_run_at ? `${esc(AUTO.last_run_at)}${AUTO.last_message ? ` · <span class="${AUTO.last_status === "error" ? "err-text" : "muted"}">${esc(AUTO.last_message)}</span>` : ""}` : "Not yet"],
    ];
    if (AUTO.set_by === "admin") rows.push(["Set up by", "the site administrator"]);
    $("auto-kv").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("");
    $("auto-run").disabled = !!pending;
    $("auto-toggle").textContent = AUTO.enabled ? "Pause" : "Resume";
  }
  if (AUTO.unreadable) msg("auto-msg", "Your saved details can no longer be read. Please enter them again.");
  if (pending && page === "upload") autoTimer = setTimeout(async () => {
    const before = AUTO.last_run_at;
    await renderAuto();
    if (AUTO.last_run_at !== before && AUTO.last_status === "ok") {
      msg("auto-run-msg", AUTO.last_message + " Updating your dashboard…", "ok");
      try { await loadData(); } catch { /* shown elsewhere */ }
      uploadHead(); loadImports();
      msg("auto-run-msg", AUTO.last_message + (EMPTY ? "" : " Your dashboard is updated."), "ok");
    }
  }, 15000);
}
function bindAuto() {
  $("auto-form").onsubmit = async ev => {
    ev.preventDefault(); const f = ev.target;
    if (!f.account_name.value.trim()) return msg("auto-msg", "Enter the account name from your bill.");
    if (f.account_number.value.replace(/\D/g, "").length !== 10) return msg("auto-msg", "The account number has 10 digits.");
    if (f.phone.value.replace(/\D/g, "").replace(/^1(?=\d{10}$)/, "").length !== 10) return msg("auto-msg", "Enter a 10-digit phone number.");
    if (!f.consent.checked) return msg("auto-msg", "Tick the box to allow the download.");
    try {
      await api("api/alectra", {method: "POST", json: {account_name: f.account_name.value, account_number: f.account_number.value,
        phone: f.phone.value, consent: true}});
      f.reset(); autoEditing = false; msg("auto-msg", "");
      msg("auto-run-msg", "Saved. Your first download is queued; this page updates when it's done.", "ok");
      renderAuto();
    } catch (e) { msg("auto-msg", e.message); }
  };
  $("auto-cancel").onclick = () => { autoEditing = false; $("auto-form").reset(); msg("auto-msg", ""); renderAuto(); };
  $("auto-edit").onclick = () => {
    autoEditing = true; msg("auto-run-msg", "");
    const f = $("auto-form");
    f.reset(); prefillAuto();
    renderAuto().then(() => f.account_name.focus());
  };
  $("auto-run").onclick = async () => {
    try { await api("api/alectra/run", {method: "POST"}); msg("auto-run-msg", "Queued. It usually starts within 10 minutes; this page updates when it's done.", "ok"); renderAuto(); }
    catch (e) { msg("auto-run-msg", e.message); }
  };
  $("auto-toggle").onclick = async () => {
    try { await api("api/alectra/enabled", {method: "POST", json: {enabled: !AUTO.enabled}}); msg("auto-run-msg", ""); renderAuto(); }
    catch (e) { msg("auto-run-msg", e.message); }
  };
  $("auto-remove").onclick = async () => {
    if (!confirm("Remove your saved Alectra details and stop automatic downloads? Your existing data stays.")) return;
    try { await api("api/alectra/delete", {method: "POST"}); msg("auto-run-msg", ""); renderAuto(); }
    catch (e) { msg("auto-run-msg", e.message); }
  };
}

// ---- account page
function renderAccount() {
  $("ac-sub").textContent = `Signed in as ${ME.username}${ME.is_admin ? " · administrator" : ""}`;
  seg($("ac-plan"), PLANS.map(p => [p.id, p.name]), state.current, v => setPlan(v));
  ["pw-msg", "del-msg"].forEach(id => msg(id, ""));
}
function bindAccount() {
  $("ac-logout").onclick = logout;
  $("pw-form").onsubmit = async ev => {
    ev.preventDefault(); const f = ev.target;
    if (pwProblem(f.password.value)) return msg("pw-msg", pwProblem(f.password.value));
    if (f.password.value !== f.confirm.value) return msg("pw-msg", "The new passwords don't match.");
    try { await api("api/password", {method: "POST", json: {current: f.current.value, new: f.password.value}}); f.reset();
      msg("pw-msg", "Password changed. Other devices were logged out.", "ok"); }
    catch (e) { msg("pw-msg", e.message); }
  };
  let act = "data";
  $("del-form").querySelectorAll("button").forEach(b => b.onclick = () => { act = b.dataset.act; });
  $("del-form").onsubmit = async ev => {
    ev.preventDefault(); const pw = ev.target.password.value;
    if (!pw) return msg("del-msg", "Enter your password to confirm.");
    const what = act === "account" ? "your account and all your data" : "all your uploaded readings";
    if (!confirm(`Permanently delete ${what}? This can't be undone.`)) return;
    try {
      if (act === "account") {
        await api("api/delete-account", {method: "POST", json: {password: pw}});
        localStorage.removeItem(STORE_KEY); ME = null; location.hash = ""; showAuth("login", ""); msg("auth-msg", "Your account was deleted.", "ok");
      } else {
        await api("api/delete-data", {method: "POST", json: {password: pw}});
        ev.target.reset(); await loadData(); location.hash = "#upload"; route();
      }
    } catch (e) { msg("del-msg", e.message); }
  };
}

// ---- admin page (administrators only; the server checks too)
let ADM = null, admSel = null;
const PLAN_NAME = {tou: "Time-of-Use", ulo: "Ultra-Low Overnight", tiered: "Tiered"};
const signupLink = () => location.origin + location.pathname;
function autoText(x) {
  const a = x.auto || {};
  if (!a.configured) return "–";
  if (a.unreadable) return "Details unreadable";
  if (a.requested_at || a.last_status === "running") return "Downloading soon";
  if (!a.enabled) return "Paused";
  return a.last_status === "error" ? "Needs attention" : "On";
}
async function renderAdmin() {
  try { ADM = await api("api/admin"); } catch (e) { $("ad-users-sub").textContent = e.message; return; }
  // sign-ups
  const code = ADM.invite_code;
  $("ad-inv-badge").textContent = code ? "Open" : "Closed";
  $("ad-inv-badge").className = "badge " + (code ? "on" : "");
  $("ad-inv-sub").textContent = code
    ? "Anyone with the invite code can create an account. Share the link and the code; change the code to stop new sign-ups with the old one."
    : "Nobody can create an account. Create an invite code to open sign-ups.";
  $("ad-inv-open").hidden = !code;
  $("ad-code").textContent = code || ""; $("ad-link").textContent = signupLink();
  $("ad-inv-off").hidden = !code;
  // users
  const us = ADM.users, nb = us.filter(x => x.blocked).length;
  $("ad-users-sub").textContent = `${us.length} account${us.length === 1 ? "" : "s"}` + (nb ? ` · ${nb} blocked` : "") +
    " · select a user to manage them";
  $("tb-users").innerHTML = `<thead><tr><th>User</th><th>Signed up</th><th>Last login</th><th class="num">Hours of data</th><th>Data to</th><th class="num">Bills</th><th>Auto download</th><th></th></tr></thead><tbody>` +
    us.map(x => `<tr data-id="${x.id}"${x.id === admSel ? ' class="sel"' : ""}><td><b>${esc(x.username)}</b><span class="tags">${tags(x)}</span></td>
      <td>${esc(x.created_at || "–")}</td><td>${esc(x.last_login_at || "Never")}</td>
      <td class="num">${x.hours.toLocaleString()}</td><td>${esc(x.data_to || "–")}</td><td class="num">${x.bills || "–"}</td>
      <td>${esc(autoText(x))}</td><td><button class="btn small" type="button" data-manage="${x.id}">Manage</button></td></tr>`).join("") + "</tbody>";
  $("tb-users").querySelectorAll("[data-manage]").forEach(b => b.onclick = () => { admSel = +b.dataset.manage; renderAdmin().then(() => $("ad-user").scrollIntoView({behavior: "smooth", block: "start"})); });
  renderAdminUser();
}
function tags(x) {
  return [x.is_you && '<span class="badge">you</span>', x.is_admin && '<span class="badge on">admin</span>',
    x.blocked && '<span class="badge warn">blocked</span>', x.must_change_password && '<span class="badge">temporary password</span>'].filter(Boolean).join("");
}
function renderAdminUser() {
  const x = ADM && ADM.users.find(u => u.id === admSel);
  $("ad-user").hidden = !x;
  if (!x) return;
  const a = x.auto || {};
  $("ad-u-title").innerHTML = `${esc(x.username)}<span class="tags">${tags(x)}</span>`;
  $("ad-u-sub").textContent = x.blocked ? "Blocked: can't log in, and automatic downloads are skipped. Their data is kept." : `Account #${x.id}`;
  const rows = [["Signed up", x.created_at || "–"], ["Last login", x.last_login_at || "Never"],
    ["Data", x.hours ? `${x.hours.toLocaleString()} hours, ${x.data_from} to ${x.data_to}` : "None yet"],
    ["Bills", x.bills ? `${x.bills} stored` : "None"], ["Price plan", PLAN_NAME[x.current_plan] || x.current_plan]];
  $("ad-u-kv").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("");
  const self = x.is_you;
  $("ad-u-admin").textContent = x.is_admin ? "Remove admin" : "Make admin";
  $("ad-u-block").textContent = x.blocked ? "Unblock" : "Block";
  $("ad-u-block").className = "btn" + (x.blocked ? "" : " danger");
  ["ad-u-admin", "ad-u-block", "ad-u-delete"].forEach(id => { $(id).disabled = self && !(id === "ad-u-admin" && !x.is_admin);
    $(id).title = $(id).disabled ? "Not for your own account (use the Account page)" : ""; });
  const rf = $("ad-u-rename"); if (document.activeElement !== rf.username) rf.username.value = x.username;
  seg($("ad-u-plan"), PLANS.map(p => [p.id, p.name]), x.current_plan, v => admAct("plan", {plan: v}, `Price plan set to ${PLAN_NAME[v]}.`));
  // automatic download
  $("ad-u-auto").innerHTML = !ADM.alectra ? "Not available: the server has no encryption key."
    : !a.configured ? "Not set up."
    : [`${esc(autoText(x))}${a.set_by === "admin" ? " · set up by an administrator" : ""}`,
       a.account_name ? `${esc(a.account_name)} · ${esc(a.account_number)} · phone ${esc(a.phone)}` : "",
       `Last download: ${a.last_run_at ? esc(a.last_run_at) + (a.last_message ? ` · <span class="${a.last_status === "error" ? "err-text" : "muted"}">${esc(a.last_message)}</span>` : "") : "not yet"}`]
      .filter(Boolean).join("<br>");
  $("ad-u-auto-btns").hidden = !a.configured;
  $("ad-u-pause").textContent = a.enabled ? "Pause" : "Resume";
  $("ad-u-alectra").hidden = !ADM.alectra;
  $("ad-u-alectra-save").textContent = a.configured ? "Replace details" : "Save details";
}
async function admAct(action, extra = {}, okText = "Done.") {
  const x = ADM.users.find(u => u.id === admSel);
  try {
    const r = await api(`api/admin/users/${x.id}`, {method: "POST", json: {action, ...extra}});
    if (action === "delete") { admSel = null; msg("ad-inv-msg", ""); }
    if (action === "rename" && x.is_you) { ME.username = r.username; $("user-name").textContent = r.username; }
    if (action === "plan" && x.is_you) { state.current = extra.plan; ME.current_plan = extra.plan; save(); }
    await renderAdmin();
    if (admSel) msg("ad-u-msg", typeof okText === "function" ? okText(r) : okText, "ok");
    else msg("ad-inv-msg", typeof okText === "function" ? okText(r) : okText, "ok");
    return r;
  } catch (e) { msg("ad-u-msg", e.message); }
}
async function admInvite(action, code) {
  try { await api("api/admin/invite", {method: "POST", json: {action, code}}); $("ad-inv-form").reset();
    await renderAdmin(); msg("ad-inv-msg", action === "off" ? "Sign-ups are closed." : "Invite code saved. The old code no longer works.", "ok"); }
  catch (e) { msg("ad-inv-msg", e.message); }
}
function bindAdmin() {
  const copy = (id, btn) => navigator.clipboard.writeText($(id).textContent).then(() => { $(btn).textContent = "Copied"; setTimeout(() => $(btn).textContent = "Copy", 1500); }, () => {});
  $("ad-copy-code").onclick = () => copy("ad-code", "ad-copy-code");
  $("ad-copy-link").onclick = () => copy("ad-link", "ad-copy-link");
  $("ad-inv-new").onclick = () => admInvite("new");
  $("ad-inv-off").onclick = () => confirm("Close sign-ups? Existing accounts aren't affected.") && admInvite("off");
  $("ad-inv-form").onsubmit = ev => { ev.preventDefault(); admInvite("set", ev.target.code.value.trim()); };
  $("ad-u-close").onclick = () => { admSel = null; renderAdmin(); };
  const who = () => ADM.users.find(u => u.id === admSel);
  $("ad-u-reset").onclick = () => confirm(`Reset ${who().username}'s password? They'll be logged out everywhere and must choose a new one at their next login.`) &&
    admAct("reset-password", {}, r => `Temporary password: ${r.password} — give it to them privately. It's shown only once.`);
  $("ad-u-admin").onclick = () => { const x = who();
    if (confirm(x.is_admin ? `Remove ${x.username}'s administrator rights?` : `Make ${x.username} an administrator? They'll be able to manage every account.`))
      admAct(x.is_admin ? "remove-admin" : "make-admin", {}, x.is_admin ? "No longer an administrator." : "Now an administrator."); };
  $("ad-u-block").onclick = () => { const x = who();
    if (x.blocked) admAct("unblock", {}, "Unblocked: they can log in again.");
    else if (confirm(`Block ${x.username}? They'll be logged out and can't log in, and automatic downloads stop. Their data is kept.`))
      admAct("block", {}, "Blocked."); };
  $("ad-u-rename").onsubmit = ev => { ev.preventDefault(); const n = ev.target.username.value.trim().toLowerCase();
    if (n && n !== who().username) admAct("rename", {username: n}, r => `Renamed to ${r.username}. They log in with the new name.`); };
  $("ad-u-run").onclick = () => admAct("alectra-run", {}, "Download queued; it starts within about 10 minutes.");
  $("ad-u-pause").onclick = () => { const on = who().auto.enabled; admAct(on ? "alectra-pause" : "alectra-resume", {}, on ? "Paused." : "Resumed."); };
  $("ad-u-clear").onclick = () => confirm(`Remove ${who().username}'s saved Alectra details? Their existing data stays.`) &&
    admAct("alectra-clear", {}, "Alectra details removed.");
  $("ad-u-alectra").onsubmit = async ev => { ev.preventDefault(); const f = ev.target;
    if (f.account_number.value.replace(/\D/g, "").length !== 10) return msg("ad-u-msg", "The account number has 10 digits.");
    if (f.phone.value.replace(/\D/g, "").replace(/^1(?=\d{10}$)/, "").length !== 10) return msg("ad-u-msg", "Enter a 10-digit phone number.");
    if (await admAct("alectra-set", {account_name: f.account_name.value, account_number: f.account_number.value, phone: f.phone.value},
      "Saved. The first download is queued.")) f.reset(); };
  $("ad-u-deldata").onclick = () => { const x = who();
    if (confirm(`Delete all of ${x.username}'s readings and bills? Their account stays. This can't be undone.`))
      admAct("delete-data", {}, r => `Deleted ${r.deleted.toLocaleString()} readings and their bills.`); };
  $("ad-u-delete").onclick = () => { const x = who();
    const typed = prompt(`Permanently delete ${x.username} and all their data? Type the username to confirm.`);
    if (typed === null) return;
    if (typed.trim() !== x.username) return msg("ad-u-msg", "The username didn't match; nothing was deleted.");
    admAct("delete", {confirm: x.username}, `Deleted ${x.username}.`); };
}

// =====================================================================  routing, theme, boot
const PAGES = {overview: renderOverview, seasons: renderSeasons, plans: renderPlans, shift: renderShift, data: renderData,
  upload: renderUpload, account: renderAccount, admin: renderAdmin};
const SERVER_PAGES = new Set(["upload", "account", "admin"]);
let page = "overview";
const ready = () => SERVER ? !!ME && !ME.must_change_password && $("auth").hidden : !!D;
function route() {
  if (!ready()) return;
  page = (location.hash || "#overview").slice(1);
  if (!PAGES[page] || (!SERVER && SERVER_PAGES.has(page)) || (page === "admin" && !ME.is_admin)) page = "overview";
  if (EMPTY && !SERVER_PAGES.has(page)) page = "upload";
  document.querySelectorAll(".page").forEach(s => s.hidden = s.id !== "page-" + page);
  document.querySelectorAll(".tabs a").forEach(a => a.dataset.tab === page ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  page === "account" ? $("user-link").setAttribute("aria-current", "page") : $("user-link").removeAttribute("aria-current");
  scrollTo(0, 0);
  PAGES[page]();
}
function redraw() { if (ready() && !(EMPTY && !SERVER_PAGES.has(page))) PAGES[page](); }
function rerender() { hideTip(); if (page === "shift") updateShift(); else redraw(); }
function initTheme() {
  const saved = localStorage.getItem("gb-theme"); if (saved) document.documentElement.dataset.theme = saved;
  $("theme").onclick = () => {
    const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = dark ? "light" : "dark"; localStorage.setItem("gb-theme", dark ? "light" : "dark");
    redraw();
  };
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", redraw);
}
async function boot() {
  initTheme();
  addEventListener("hashchange", route);
  let t; addEventListener("resize", () => { clearTimeout(t); t = setTimeout(redraw, 150); });
  if (window.GB_DATA) {  // standalone report: data inlined, no server
    loadState("gb-state-v1"); start(window.GB_DATA);
    $("loading").hidden = true; $("tabs").hidden = false;
    document.querySelectorAll(".tabs a[data-server]").forEach(a => a.hidden = true);
    return route();
  }
  SERVER = true;
  $("auth-form").onsubmit = submitAuth;
  $("auth-form").username.addEventListener("input", checkName);
  bindUpload(); bindAccount(); bindAuto(); bindAdmin();
  try {
    const me = await api("api/me");
    canSignup = !!me.signup;
    if (!me.user) return showAuth("login");
    ME = me.user;
    if (ME.must_change_password) return showAuth("change");
    await enterApp();
  } catch (e) {
    if (e.status !== 401) $("loading").textContent = e.message;
  }
}
boot();
