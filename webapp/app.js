// Football predictor: a Telegram Mini App over one static file, data/state.json (see DATA_FORMAT.md).
// Vanilla JS, no build step. Works in a plain browser too (no Telegram object -> browser defaults).
"use strict";

const tg = (window.Telegram && window.Telegram.WebApp) || null;
const IN_TG = !!(tg && tg.platform && tg.platform !== "unknown");
const DATA_URL = new URLSearchParams(location.search).get("data") || "data/state.json";
const STORE_KEY = "fp:mini:v1";
const OUT = { h: "П1", d: "Х", a: "П2" };
const OUT_LONG = { h: "перемога господарів", d: "нічия", a: "перемога гостей" };
const TZ = (() => {
  for (const z of ["Europe/Kyiv", "Europe/Kiev"]) {
    try { new Intl.DateTimeFormat("uk-UA", { timeZone: z }); return z; } catch (_) { /* older ICU */ }
  }
  return undefined;
})();

const state = {
  data: null,
  tab: "matches",
  detail: null,      // match_id while a match is open
  homeScroll: 0,
  historyFilter: "all",
  pushed: false,     // we added a browser history entry for the open match
};

// ---- small helpers ---------------------------------------------------------------------
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const isNum = (v) => typeof v === "number" && isFinite(v);

const NF = {};
function nf(digits) {
  return NF[digits] || (NF[digits] = new Intl.NumberFormat("uk-UA", { minimumFractionDigits: digits, maximumFractionDigits: digits }));
}
const fix = (s) => s.replace(/-/g, "−");
function num(v, d = 0) { return isNum(v) ? fix(nf(d).format(v)) : "—"; }
function signed(v, d = 0) { return isNum(v) ? (v > 0 ? "+" : "") + num(v, d) : "—"; }
function money(v, d = 0) { return isNum(v) ? `${num(v, d)}\u00a0грн` : "—"; }
function moneySigned(v, d = 2) { return isNum(v) ? `${signed(v, d)}\u00a0грн` : "—"; }
function pct(v, d = 1, sign = true) {
  if (!isNum(v)) return "—";
  const x = v * 100;
  return (sign && x > 0.0001 ? "+" : "") + num(x, d) + "%";
}
const odds = (v) => num(v, 2);
// Ukrainian plural: plural(n, ["ставку", "ставки", "ставок"]).
function plural(n, forms) {
  const a = Math.abs(n) % 100, b = a % 10;
  return forms[a > 10 && a < 20 ? 2 : b === 1 ? 0 : b >= 2 && b <= 4 ? 1 : 2];
}
const toneOf = (v) => (v > 1e-9 ? "win" : v < -1e-9 ? "loss" : "");

const DATE_FMT = {};
function dfmt(key, opts) {
  return DATE_FMT[key] || (DATE_FMT[key] = new Intl.DateTimeFormat("uk-UA", Object.assign({ timeZone: TZ }, opts)));
}
const kyivTime = (ms) => dfmt("t", { hour: "2-digit", minute: "2-digit", hour12: false }).format(ms);
const kyivDayKey = (ms) => dfmt("k", { year: "numeric", month: "2-digit", day: "2-digit" }).format(ms);
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
function kyivDayTitle(ms) {
  const k = kyivDayKey(ms), now = Date.now();
  const long = dfmt("dl", { weekday: "long", day: "numeric", month: "long" }).format(ms);
  if (k === kyivDayKey(now)) return "Сьогодні, " + long.split(", ").pop();
  if (k === kyivDayKey(now + 864e5)) return "Завтра, " + long.split(", ").pop();
  return cap(long);
}
const dateOnly = (s) => dfmt("do", { day: "numeric", month: "short", timeZone: "UTC" }).format(Date.parse(s + "T00:00:00Z"));
const dateLong = (s) => dfmt("dlu", { day: "numeric", month: "long", timeZone: "UTC" }).format(Date.parse(s + "T00:00:00Z"));
function seasonLabel(s) {
  return /^\d{4}$/.test(String(s || "")) ? `20${s.slice(0, 2)}/${s.slice(2)}` : String(s || "");
}

function haptic(kind, arg) {
  try {
    const h = tg && tg.HapticFeedback;
    if (!h || !IN_TG) return;
    if (kind === "select") h.selectionChanged();
    else if (kind === "impact") h.impactOccurred(arg || "light");
    else h.notificationOccurred(arg);
  } catch (_) { /* old client */ }
}

// localStorage may be missing or blocked (private mode, some webviews): keep an in-memory copy.
let memStore = null;
function store() {
  if (memStore) return memStore;
  try { memStore = JSON.parse(localStorage.getItem(STORE_KEY) || "null"); } catch (_) { memStore = null; }
  if (!memStore || typeof memStore !== "object") memStore = {};
  memStore.decisions = memStore.decisions || {};
  memStore.odds = memStore.odds || {};
  return memStore;
}
function save() {
  try { localStorage.setItem(STORE_KEY, JSON.stringify(store())); } catch (_) { /* works without it */ }
}

// ---- colour ----------------------------------------------------------------------------
function rgb(hex) {
  const m = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(String(hex || "").trim());
  if (!m) return null;
  let h = m[1];
  if (h.length === 3) h = h.split("").map((c) => c + c).join("");
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16));
}
function lum(hex) {
  const c = rgb(hex);
  if (!c) return 0.5;
  const [r, g, b] = c.map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a, b) {
  const x = lum(a), y = lum(b);
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}
function dist(a, b) {
  const x = rgb(a), y = rgb(b);
  if (!x || !y) return 999;
  return Math.hypot(x[0] - y[0], x[1] - y[1], x[2] - y[2]);
}
const isDark = () => document.documentElement.dataset.scheme === "dark";

// ---- teams & badges ----------------------------------------------------------------------
function team(name) {
  const t = (state.data && state.data.teams && state.data.teams[name]) || {};
  const colors = Array.isArray(t.colors) ? t.colors.filter(rgb) : [];
  return {
    key: name,
    code: String(t.code || String(name).replace(/[^A-Za-zА-Яа-яІіЇїЄєҐґ]/g, "").slice(0, 3)).toUpperCase().slice(0, 3),
    name: t.name_uk || name,
    primary: colors[0] || "#7A8594",
    secondary: colors[1] || (lum(colors[0] || "#7A8594") > 0.5 ? "#111418" : "#FFFFFF"),
    crest: typeof t.crest_url === "string" && /^(https:\/\/|\.?\/|data\/|[\w-]+\/)/.test(t.crest_url) ? t.crest_url : "",
  };
}

function badgeColors(t) {
  const band = contrast(t.primary, t.secondary) >= 1.4 ? t.secondary : (lum(t.primary) > 0.4 ? "#111418" : "#FFFFFF");
  const options = [t.secondary, "#FFFFFF", "#111418"];
  const ink = contrast(t.primary, t.secondary) >= 3
    ? t.secondary
    : options.reduce((best, c) => (contrast(t.primary, c) > contrast(t.primary, best) ? c : best), options[0]);
  return { band, ink };
}

// Generated badge (never a real crest): shield for cards, disc for compact rows.
function badge(name, size = 34, shape = "shield") {
  const t = team(name);
  const { band, ink } = badgeColors(t);
  const edge = 'style="stroke:var(--badge-edge)"';
  let svg;
  if (shape === "disc") {
    svg = `<svg viewBox="0 0 40 40" aria-hidden="true">
      <circle cx="20" cy="20" r="19" fill="${t.primary}" ${edge} stroke-width="1.2"/>
      <circle cx="20" cy="20" r="15.5" fill="none" stroke="${band}" stroke-width="2.4"/>
      <text class="crest-text" x="20" y="24.2" text-anchor="middle" font-size="11" textLength="22" lengthAdjust="spacingAndGlyphs" fill="${ink}">${esc(t.code)}</text></svg>`;
  } else {
    const shield = "M3 3.5h34v18.5c0 11-7.6 17.8-17 21.5C10.6 39.8 3 33 3 22z";
    svg = `<svg viewBox="0 0 40 46" aria-hidden="true">
      <path d="${shield}" fill="${t.primary}"/>
      <path d="M3 3.5h34v8.5H3z" fill="${band}"/>
      <path d="${shield}" fill="none" ${edge} stroke-width="1.2"/>
      <text class="crest-text" x="20" y="31" text-anchor="middle" font-size="10.5" textLength="${t.code.length > 2 ? 26 : 18}" lengthAdjust="spacingAndGlyphs" fill="${ink}">${esc(t.code)}</text></svg>`;
  }
  const h = shape === "disc" ? size : Math.round(size * 46 / 40);
  const img = t.crest ? `<img src="${esc(t.crest)}" alt="" loading="lazy" decoding="async">` : "";
  return `<span class="crest" style="width:${size}px;height:${h}px" title="${esc(t.name)}">${img}${svg}</span>`;
}
// A crest_url that fails to load falls back to the generated badge.
document.addEventListener("error", (e) => {
  const el = e.target;
  if (el && el.tagName === "IMG" && el.parentElement && el.parentElement.classList.contains("crest")) {
    el.parentElement.classList.add("fallback");
  }
}, true);

// Probability-bar colours: the clubs' own, adjusted so both show on the card and differ.
function barColors(home, away) {
  const dark = isDark();
  const visible = (c) => (dark ? lum(c) > 0.035 : lum(c) < 0.72);
  const neutral = dark ? "#9aa4b1" : "#3a4552";
  const th = team(home), ta = team(away);
  const h = [th.primary, th.secondary].find(visible) || neutral;
  const cands = [ta.primary, ta.secondary].filter(visible);
  let a = cands.find((c) => dist(c, h) > 120) || cands[0] || neutral;
  if (dist(a, h) < 70) a = dist(neutral, h) > 70 ? neutral : (dark ? "#e8ecf1" : "#1b2129");
  return { h, d: "var(--draw-seg)", a };
}

// ---- staking (mirrors src/football_predictor/betting/staking.py) -------------------------
function cfg() {
  const b = (state.data && state.data.betting) || {};
  return {
    min_edge: isNum(b.min_edge) ? b.min_edge : 0.05,
    max_edge: isNum(b.max_edge) ? b.max_edge : 0.25,
    max_odds: isNum(b.max_odds) ? b.max_odds : 5,
    kelly_fraction: isNum(b.kelly_fraction) ? b.kelly_fraction : 0.25,
    max_stake_pct: isNum(b.max_stake_pct) ? b.max_stake_pct : 0.03,
    min_stake: isNum(b.min_stake) ? b.min_stake : 10,
    drawdown_kill: isNum(b.drawdown_kill) ? b.drawdown_kill : null,
  };
}
const edgeOf = (p, o) => p * o - 1;
const SUSPECT = "Підозріло велика перевага — модель, ймовірно, помиляється";
function assess(p, o, bankroll) {
  const c = cfg();
  if (!isNum(p) || !isNum(o) || o <= 1) return { ok: false, why: "bad" };
  const e = edgeOf(p, o);
  if (o > c.max_odds) return { ok: false, e, why: "odds" };
  if (e > c.max_edge) return { ok: false, e, why: "suspect" }; // model error, not value
  if (e < c.min_edge) return { ok: false, e, why: "edge" };
  const f = Math.min(e / (o - 1) * c.kelly_fraction, c.max_stake_pct);
  const stake = Math.floor(f * bankroll + 1e-9);
  if (stake < c.min_stake || stake <= 0) return { ok: false, e, why: "stake", stake };
  return { ok: true, e, stake };
}
// mode "backtest": bankroll/summary/bets are the historical simulation; the paper bankroll has
// not started, so stakes are sized on betting.initial_bankroll and there is no drawdown pause.
const isBacktest = () => state.data.mode === "backtest";
function bankrollNow() {
  const b = state.data.bankroll || {};
  return isNum(b.current) ? b.current : isNum(b.initial) ? b.initial : 1000;
}
function initialBankroll() {
  const bt = state.data.betting || {}, b = state.data.bankroll || {};
  return isNum(bt.initial_bankroll) ? bt.initial_bankroll : isNum(b.initial) ? b.initial : 1000;
}
function stakeBankroll() { return isBacktest() ? initialBankroll() : bankrollNow(); }
function drawdownNow() {
  const b = state.data.bankroll || {};
  const hist = Array.isArray(b.history) ? b.history.map((x) => x.bankroll).filter(isNum) : [];
  const peak = Math.max(isNum(b.peak) ? b.peak : 0, ...hist, bankrollNow());
  return peak > 0 ? 1 - bankrollNow() / peak : 0;
}
function paused() {
  const k = cfg().drawdown_kill;
  return !isBacktest() && isNum(k) && drawdownNow() >= k;
}

// ---- overview (hero) -------------------------------------------------------------------
const ICON_PAPER = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M3.5 1.8h6l3 3v9.4h-9z"/><path d="M9.3 1.8v3.2h3.2M5.6 8.4h4.8M5.6 11h3.4"/></svg>`;
const ICON_CHEV = `<svg class="chev" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>`;

function renderHero() {
  const d = state.data, b = d.bankroll || {}, s = d.summary || {};
  const now = bankrollNow();
  const init = isNum(b.initial) ? b.initial : (d.betting && d.betting.initial_bankroll) || 1000;
  const diff = now - init;
  const gen = Date.parse(d.generated_at || "");
  const old = isFinite(gen) && Date.now() - gen > 3 * 864e5;
  const asof = isFinite(gen)
    ? `Дані на ${dfmt("asof", { day: "numeric", month: "short" }).format(gen)}, ${kyivTime(gen)}`
    : "";
  const bt = d.mode === "backtest";
  const badgeText = bt ? "Режим: історичний бектест (паперовий банк ще не стартував)" : "Режим: паперовий (віртуальні гроші)";
  $("#hero").innerHTML = `
    <div class="hero-top">
      <span class="paper${bt ? " backtest" : ""}">${ICON_PAPER}<span>${badgeText}</span></span>
      <span class="asof${old ? " old" : ""}">${esc(asof)}${old ? " (застарілі)" : ""}</span>
    </div>
    <div class="bank-label">${bt ? "Бектест на історії" : "Віртуальний банк"}</div>
    <div class="bank"><span>${num(now, Math.abs(now % 1) > 0.004 ? 2 : 0)}</span><small>грн</small></div>
    <div class="bank-delta"><b class="${toneOf(diff)}">${moneySigned(diff)} (${pct(init ? diff / init : NaN)})</b>
      <span class="muted">від стартових ${money(init)}</span></div>
    <div class="equity" id="equity"></div>
    <div class="equity-axis" id="equityAxis"></div>
    <div class="stats">
      <div><b class="${toneOf(s.roi)}">${pct(s.roi)}</b><span>ROI</span></div>
      <div><b>${num(s.n_bets)}</b><span>Ставок</span></div>
      <div><b class="${toneOf(s.mean_clv)}">${pct(s.mean_clv)}</b><span>Середній CLV</span></div>
      <div><b>${isNum(s.max_drawdown) ? pct(s.max_drawdown, 1, false) : "—"}</b><span>Макс. просадка</span></div>
    </div>
    ${renderGate()}`;
  renderEquity();
}

function renderGate() {
  const g = state.data.gate;
  if (!g || !Array.isArray(g.checks)) return "";
  const okN = g.checks.filter((c) => c.ok).length;
  const fmt = (c, v) => (c.unit === "pct" ? pct(v, 1, c.key !== "max_drawdown") : num(v));
  const op = { ">=": "≥", "<=": "≤", ">": ">", "<": "<" };
  const items = g.checks.map((c) => `<li><span aria-hidden="true">${c.ok ? "✅" : "❌"}</span>
      <span class="grow">${esc(c.label || c.key)}: <b>${fmt(c, c.value)}</b></span>
      <span class="req">треба ${op[c.op] || esc(c.op || "")} ${fmt(c, c.threshold)}</span></li>`).join("");
  const note = g.passed
    ? `Модель пройшла всі умови на історії${g.period ? " " + esc(g.period) : ""}. Це не гарантія прибутку: тому спершу папір.`
    : `Поки хоч одна умова не виконана, модель не довела, що знає більше за букмекерів. Ставки лише паперові.`;
  const ms = g.min_stake_stop;
  const stop = ms && ms.since
    ? `<p>Банк замалий для мінімальної ставки: з ${esc(dateLong(ms.since))} ${ms.since.slice(0, 4)} бектест пропустив ${num(ms.skipped)} ${plural(ms.skipped, ["ставку", "ставки", "ставок"])}.</p>` : "";
  return `<details class="gate">
      <summary><span class="mark ${g.passed ? "ok" : "no"}" aria-hidden="true">${g.passed ? "✓" : "✕"}</span>
        <span class="grow">Перевірка бектесту: ${g.passed ? "пройдена" : "не пройдена"}
          <span class="sub">${okN} з ${g.checks.length} умов${g.period ? `, історія ${esc(g.period)}` : ""}</span></span>${ICON_CHEV}</summary>
      <ul>${items}</ul><p>${note}</p>${stop}</details>`;
}

// Hand-rolled SVG equity line (no CDN needed): viewBox stretched to the box, strokes unscaled.
function renderEquity() {
  const box = $("#equity"), axis = $("#equityAxis");
  const hist = ((state.data.bankroll || {}).history || []).filter((p) => p && isNum(p.bankroll) && p.date);
  if (hist.length < 2) { box.hidden = true; axis.hidden = true; return; }
  const init = (state.data.bankroll || {}).initial;
  const vals = hist.map((p) => p.bankroll).concat(isNum(init) ? [init] : []);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const pad = Math.max((hi - lo) * 0.14, 1);
  lo -= pad; hi += pad;
  const W = 1000, H = 112;
  const x = (i) => (i / (hist.length - 1)) * W;
  const y = (v) => H - ((v - lo) / (hi - lo)) * H;
  const pts = hist.map((p, i) => `${x(i).toFixed(1)},${y(p.bankroll).toFixed(1)}`);
  const area = `M0,${H} L${pts.join(" L")} L${W},${H} Z`;
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Банк з ${dateLong(hist[0].date)} до ${dateLong(hist[hist.length - 1].date)}">
      <defs><linearGradient id="eqfill" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="var(--accent)" stop-opacity=".22"/><stop offset="1" stop-color="var(--accent)" stop-opacity="0"/></linearGradient></defs>
      <path d="${area}" fill="url(#eqfill)"/>
      ${isNum(init) ? `<line class="base" x1="0" x2="${W}" y1="${y(init)}" y2="${y(init)}" vector-effect="non-scaling-stroke"/>` : ""}
      <polyline class="line" points="${pts.join(" ")}" vector-effect="non-scaling-stroke"/>
    </svg>
    <div class="dot" style="left:100%;top:${(y(hist[hist.length - 1].bankroll) / H) * 100}%"></div>`;
  axis.innerHTML = `<span>${esc(dateOnly(hist[0].date))}</span><span>${esc(dateOnly(hist[hist.length - 1].date))}</span>`;

  // Scrub: finger or mouse shows the bankroll on that day.
  const dot = $(".dot", box);
  let tip = null, line = null;
  const show = (clientX) => {
    const r = box.getBoundingClientRect();
    const i = Math.round(Math.min(1, Math.max(0, (clientX - r.left) / r.width)) * (hist.length - 1));
    const p = hist[i];
    const left = (i / (hist.length - 1)) * 100;
    if (!tip) {
      tip = document.createElement("div"); tip.className = "tip"; box.appendChild(tip);
      line = document.createElement("div"); line.className = "scrub"; box.appendChild(line);
    }
    dot.style.left = left + "%";
    dot.style.top = (y(p.bankroll) / H) * 100 + "%";
    line.style.left = left + "%";
    tip.style.left = Math.min(Math.max(left, 14), 86) + "%";
    tip.innerHTML = `${esc(dateOnly(p.date))}: <b>${money(p.bankroll, 2)}</b>`;
    if (box._last !== i) { box._last = i; haptic("select"); }
  };
  const hide = () => {
    if (tip) { tip.remove(); line.remove(); tip = line = null; }
    const last = hist[hist.length - 1];
    dot.style.left = "100%"; dot.style.top = (y(last.bankroll) / H) * 100 + "%";
  };
  box.onpointerdown = (e) => { box.setPointerCapture && box.setPointerCapture(e.pointerId); show(e.clientX); };
  box.onpointermove = (e) => { if (e.buttons || e.pointerType === "mouse") show(e.clientX); };
  box.onpointerup = box.onpointercancel = box.onpointerleave = hide;
}

// ---- matches -----------------------------------------------------------------------------
function upcoming() {
  return (state.data.upcoming || []).filter((m) => m && m.match_id && m.home && m.away)
    .slice().sort((a, b) => Date.parse(a.kickoff) - Date.parse(b.kickoff));
}
// Cup matches (state.cups): forecasts only, no odds, picks or bets. Tagged with their cup.
function cupMatches() {
  const out = [];
  for (const c of state.data.cups || []) {
    if (!c || !Array.isArray(c.upcoming)) continue;
    for (const m of c.upcoming) if (m && m.match_id && m.home && m.away) out.push(Object.assign({ cup: c }, m));
  }
  return out.sort((a, b) => Date.parse(a.kickoff) - Date.parse(b.kickoff));
}
function findMatch(id) {
  return upcoming().find((x) => x.match_id === id) || cupMatches().find((x) => x.match_id === id);
}

function pickOf(m) {
  return m.pick && OUT[m.pick.outcome] && isNum(m.pick.odds) ? m.pick : null;
}

function probBars(m, cls = "") {
  const c = barColors(m.home, m.away);
  const seg = (p) => (p ? ["h", "d", "a"].map((o) => `<i style="flex:${Math.max(p[o] || 0, 0.001)};background:${c[o]}"></i>`).join("") : "");
  const pm = m.p_model, pk = m.p_market;
  return `<div class="pbar ${cls}" aria-hidden="true">${seg(pm)}</div>${pk ? `<div class="pbar ghost" aria-hidden="true">${seg(pk)}</div>` : ""}`;
}

function slipHtml(outcome, o, e, stake, done, digits = 0) {
  return `<div class="slip${done ? " done" : ""}">
    <div class="slip-main"><b>Ставка: ${OUT[outcome]} @ ${odds(o)}</b> <span class="e">· перевага&nbsp;${pct(e, digits)}</span></div>
    <div class="slip-stub">${money(stake)}</div></div>`;
}

function matchCard(m) {
  const ko = Date.parse(m.kickoff);
  const pm = m.p_model || {}, pk = m.p_market;
  const pick = pickOf(m);
  const dec = store().decisions[m.match_id];
  const lab = (o) => `<div><span class="o">${OUT[o]}</span><b>${pct(pm[o], 0, false)}</b>${pk ? `<small>ринок ${pct(pk[o], 0, false)}</small>` : ""}</div>`;
  const xg = m.exp_goals && isNum(m.exp_goals.home) ? `<span class="xg">Очікувані голи <b>${num(m.exp_goals.home, 1)} – ${num(m.exp_goals.away, 1)}</b></span>` : "<span></span>";
  const flag = dec ? `<span class="m-flag ${dec.action === "placed" ? "win" : "muted"}">${dec.action === "placed" ? "Поставив" : "Пропустив"}</span>` : "";
  const t = (n) => `<div class="m-team">${badge(n, 26)}<span>${esc(team(n).name)}</span></div>`;
  return `<button class="match" data-match="${esc(m.match_id)}" aria-label="${esc(team(m.home).name)} — ${esc(team(m.away).name)}, ${isFinite(ko) ? kyivTime(ko) : ""}">
    <div class="m-head"><div class="m-teams">${t(m.home)}${t(m.away)}</div>
      <div class="m-time">${isFinite(ko) ? kyivTime(ko) : "—"}</div></div>
    ${probBars(m)}
    <div class="plabels">${lab("h")}${lab("d")}${lab("a")}</div>
    <div class="m-foot">${xg}${flag}</div>
    ${pick ? slipHtml(pick.outcome, pick.odds, isNum(pick.edge) ? pick.edge : edgeOf(pm[pick.outcome], pick.odds), pick.stake, dec && dec.action === "skipped") : ""}
  </button>`;
}

function dayGroups(list) {
  let html = "", last = "";
  for (const m of list) {
    const ko = Date.parse(m.kickoff);
    const key = isFinite(ko) ? kyivDayKey(ko) : "?";
    if (key !== last) { html += `<h2 class="day">${isFinite(ko) ? esc(kyivDayTitle(ko)) : "Дата невідома"}</h2>`; last = key; }
    html += matchCard(m);
  }
  return html;
}

function renderMatches() {
  const list = upcoming();
  const cups = cupMatches();
  let html = "";
  if (!list.length) {
    html = `<div class="day">Найближчі матчі</div><div class="empty">Найближчих матчів поки немає. Вони з'являться після наступного оновлення даних.</div>`;
  } else {
    const picks = list.filter(pickOf).length;
    html = `<p class="hsum"><span>Матчів: <b>${list.length}</b></span><span>Ставок з перевагою: <b>${picks}</b></span></p>` + dayGroups(list);
  }
  for (const c of state.data.cups || []) {
    const ms = cups.filter((m) => m.cup === c);
    if (!ms.length) continue;
    const stage = ms[0].stage ? ` · ${esc(ms[0].stage)}` : "";
    html += `<section class="cup"><h2 class="cup-title">${esc(c.name || c.code)}${stage}</h2>
      <p class="cup-note">Лише прогноз моделі: коефіцієнтів на ці матчі в безкоштовних джерелах немає, тож ставок-підказок тут немає.</p>
      ${dayGroups(ms)}</section>`;
  }
  $("#view-matches").innerHTML = html;
}

// ---- match detail --------------------------------------------------------------------------
function renderDetail() {
  const m = findMatch(state.detail);
  const el = $("#detail");
  const back = IN_TG ? "" : `<button class="back" data-action="back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>Матчі</button>`;
  if (!m) { el.innerHTML = back + `<div class="empty">Цього матчу вже немає в даних.</div>`; return; }
  const th = team(m.home), ta = team(m.away);
  const ko = Date.parse(m.kickoff);
  const pm = m.p_model || {}, pk = m.p_market, mo = m.market_odds || {};
  const c = barColors(m.home, m.away);
  const xg = m.exp_goals && isNum(m.exp_goals.home);

  const cmp = ["h", "d", "a"].map((o) => `<div class="cmp">
      <div class="cmp-top"><span class="o">${OUT[o]}</span><span class="who">${o === "h" ? esc(th.name) : o === "a" ? esc(ta.name) : "Нічия"}</span>
        <span class="v"><b>${pct(pm[o], 1, false)}</b></span></div>
      <div class="cmp-bars"><div><i style="width:${(pm[o] || 0) * 100}%;background:${c[o]}"></i></div>
        ${pk ? `<div><i style="width:${(pk[o] || 0) * 100}%;background:${c[o]}"></i></div>` : ""}</div>
      ${pk ? `<div class="cmp-mkt">ринок ${pct(pk[o], 1, false)}${isNum(mo[o]) ? `, коефіцієнт ${odds(mo[o])}` : ""}</div>` : ""}
    </div>`).join("");

  el.innerHTML = `${back}
    <div class="face">
      <div class="face-row">
        <div class="face-team">${badge(m.home, 60)}<span>${esc(th.name)}</span></div>
        <div class="face-xg">${xg ? `<b>${num(m.exp_goals.home, 1)}<i>–</i>${num(m.exp_goals.away, 1)}</b><span>очікувані голи</span>` : `<b>—</b>`}</div>
        <div class="face-team">${badge(m.away, 60)}<span>${esc(ta.name)}</span></div>
      </div>
      <div class="face-when">${isFinite(ko) ? `${esc(kyivDayTitle(ko))}, ${kyivTime(ko)} за Києвом` : ""}</div>
    </div>

    ${m.cup ? `<section class="block"><h2>Прогноз моделі</h2>
      <p class="lead">${esc(m.cup.name || "")}${m.stage ? `, ${esc(m.stage)}` : ""}. Модель навчена на всіх матчах єврокубків за останні роки; коефіцієнтів на ці матчі немає.${(m.new_in_europe || []).length ? " Одна з команд майже не грала в єврокубках, тож для неї модель бере середній рівень." : ""}</p>
      <div class="card">${cmp}</div></section>` : `<section class="block"><h2>Модель проти ринку</h2>
      <p class="lead">Товста смуга — наша модель, тонка — ринок: ймовірності з коефіцієнтів букмекерів без їхньої маржі.</p>
      <div class="card">${cmp}</div></section>`}

    ${scoresBlock(m)}

    ${marketsBlock(m)}

    ${m.cup ? "" : `<section class="block"><h2>Мій коефіцієнт</h2>
      <p class="lead">Введіть коефіцієнти зі своєї букмекерської контори. Порожнє поле рахується за середнім коефіцієнтом ринку.</p>
      <div class="card" id="calc">
        ${["h", "d", "a"].map((o) => `<label class="odds-row"><span class="o">${OUT[o]}</span>
          <input inputmode="decimal" enterkeyhint="done" autocomplete="off" data-odds="${o}" aria-label="Коефіцієнт ${OUT[o]}, ${OUT_LONG[o]}"
            placeholder="${isNum(mo[o]) ? odds(mo[o]) : "напр. 2,10"}" value="${esc(store().odds[m.match_id]?.[o] || "")}">
          <span class="res" data-res="${o}"></span></label>`).join("")}
        <div class="odds-note" id="calcNote"></div>
      </div>
      <div id="verdict"></div>
      <div id="decision"></div>
    </section>`}`;
  if (!m.cup) updateCalc();
}

// Every market the score matrix prices (state.json upcoming[].markets). "Fair odds" = the price
// with no margin at the model's probability; on a handicap a push returns the stake.
function fair(p, push = 0) { return isNum(p) && p > 0.001 ? odds((1 - push) / p) : "—"; }
function marketsBlock(m) {
  const mk = m.markets;
  if (!mk || !mk.totals) return "";
  const th = team(m.home), ta = team(m.away);
  const row = (label, p, extra = "", push = 0) => isNum(p) ? `<div class="mk-row">
      <span class="mk-l">${label}</span>
      <span class="mk-bar"><i style="width:${Math.round(p * 100)}%"></i></span>
      <b class="mk-p">${pct(p, 0, false)}</b><span class="mk-o">${fair(p, push)}</span></div>${extra}` : "";
  const mt = m.market_totals;
  const totals = ["1.5", "2.5", "3.5"].filter((l) => mk.totals[l]).map((l) => {
    const t = mk.totals[l];
    const note = l === "2.5" && mt && isNum(mt.over)
      ? `<div class="mk-mkt">ринок: більше ${pct(mt.over, 0, false)} (коеф. ${odds(mt.odds_over)}), менше ${pct(mt.under, 0, false)} (коеф. ${odds(mt.odds_under)})</div>` : "";
    return row(`Більше ${num(Number(l), 1)}`, t.over) + row(`Менше ${num(Number(l), 1)}`, t.under, note);
  }).join("");
  const dc = mk.double_chance || {}, bt = mk.btts || {};
  const hcLabel = (l) => l === 0 ? "Фора 0" : `Фора ${l > 0 ? "+" : "−"}${num(Math.abs(l), 1)}`;
  const hc = (mk.handicap || []).filter((h) => [-1.5, -1, -0.5, 0, 0.5, 1, 1.5].includes(h.line))
    .map((h) => row(`${hcLabel(h.line)}`, h.win, h.push > 0.0005 ? `<div class="mk-mkt">повернення ставки: ${pct(h.push, 0, false)}</div>` : "", h.push)).join("");
  const tt = mk.team_totals || {};
  const team1 = ["0.5", "1.5"].map((l) => row(`${esc(th.code)} більше ${num(Number(l), 1)}`, (tt.home || {})[l])).join("");
  const team2 = ["0.5", "1.5"].map((l) => row(`${esc(ta.code)} більше ${num(Number(l), 1)}`, (tt.away || {})[l])).join("");
  const group = (title, body) => body ? `<div class="mk-group"><h3>${title}</h3>${body}</div>` : "";
  return `<section class="block"><h2>Інші ринки</h2>
    <p class="lead">Ймовірності з тієї ж моделі рахунків. Праворуч — справедливий коефіцієнт без маржі: ставка має сенс лише тоді, коли у букмекера помітно вищий. У бектесті модель не обігрувала ринок і тут, тож це прогноз, а не порада ставити.</p>
    <div class="card markets">
      ${group("Тотал голів", totals)}
      ${group("Обидві заб'ють", row("Так", bt.yes) + row("Ні", bt.no))}
      ${group("Подвійний шанс", row("1X", dc["1x"]) + row("12", dc["12"]) + row("X2", dc["x2"]))}
      ${group(`Азійська фора на ${esc(th.name)}`, hc)}
      ${group("Індивідуальні тотали", team1 + team2)}
    </div></section>`;
}

function scoresBlock(m) {
  const g = m.score_grid;
  if (!Array.isArray(g) || !g.length) return "";
  const n = Math.min(6, g.length);
  const cells = [];
  let max = 0;
  for (let i = 0; i < n; i++) for (let j = 0; j < n; j++) {
    const p = Number((g[i] || [])[j]) || 0;
    cells.push({ i, j, p }); max = Math.max(max, p);
  }
  const top = cells.slice().sort((a, b) => b.p - a.p).slice(0, 5);
  const topSet = new Set(top.map((c) => c.i + ":" + c.j));
  const th = team(m.home), ta = team(m.away);
  let grid = `<span class="ax"></span>` + Array.from({ length: n }, (_, j) => `<span class="ax">${j}</span>`).join("");
  for (let i = 0; i < n; i++) {
    grid += `<span class="ax">${i}</span>`;
    for (let j = 0; j < n; j++) {
      const c = cells[i * n + j];
      const w = max ? Math.round((c.p / max) * 88) : 0;
      grid += `<span class="c${w > 52 ? " hot" : ""}${topSet.has(i + ":" + j) ? " top" : ""}" style="--w:${w}%" title="${i}:${j}, ${pct(c.p, 1, false)}">${c.p >= 0.01 ? Math.round(c.p * 100) : ""}</span>`;
    }
  }
  return `<section class="block"><h2>Ймовірні рахунки</h2>
    <div class="card"><div class="scores">
      <div class="heat" role="img" aria-label="Ймовірності рахунків від 0:0 до 5:5">${grid}
        <span class="heat-caption">Рядки: голи ${esc(th.code)}, стовпці: голи ${esc(ta.code)}, у відсотках</span></div>
      <ol class="toplist">${top.map((c) => `<li><b>${c.i}:${c.j}</b><span>${pct(c.p, 1, false)}</span></li>`).join("")}</ol>
    </div></div></section>`;
}

function parseOdds(s) {
  const t = String(s || "").trim().replace(",", ".");
  if (!t) return null;
  const v = Number(t);
  return isFinite(v) && v > 1 && v < 1000 ? v : NaN;
}

// Live recompute on every keystroke: only the result nodes change, so the input keeps focus.
function updateCalc() {
  const m = upcoming().find((x) => x.match_id === state.detail);
  if (!m || !$("#calc")) return;
  const pm = m.p_model || {}, mo = m.market_odds || {};
  const c = cfg(), bank = stakeBankroll();
  const rows = {};
  for (const o of ["h", "d", "a"]) {
    const input = $(`[data-odds="${o}"]`);
    const raw = parseOdds(input.value);
    const used = raw === null ? (isNum(mo[o]) ? mo[o] : null) : raw;
    input.setAttribute("aria-invalid", Number.isNaN(raw) ? "true" : "false");
    const r = used === null || Number.isNaN(used) ? { ok: false, why: Number.isNaN(raw) ? "bad" : "none" } : assess(pm[o], used, bank);
    r.odds = used; r.typed = raw !== null;
    rows[o] = r;
    const res = $(`[data-res="${o}"]`);
    if (r.why === "bad") res.innerHTML = `<span class="loss">Невірне число</span>`;
    else if (r.why === "none") res.innerHTML = `<span class="muted">немає коефіцієнта</span>`;
    else if (r.ok) res.innerHTML = `<b class="win">${pct(r.e, 1)}</b><br><span>ставка ${money(r.stake)}</span>`;
    else if (r.why === "suspect") res.innerHTML = `<b>${pct(r.e, 1)}</b><br><span class="suspect">${SUSPECT}</span>`;
    else res.innerHTML = `<b class="${toneOf(r.e)}">${pct(r.e, 1)}</b><br><span class="muted">${
      r.why === "odds" ? `коеф. вище ${num(c.max_odds, 0)}` : r.why === "stake" ? `менше ${money(c.min_stake)}` : `треба від ${pct(c.min_edge, 0, false)}`}</span>`;
  }
  $("#calcNote").textContent = `Перевага = ймовірність моделі × коефіцієнт − 1. Ставка: ${num(c.kelly_fraction * 100, 0)}% від Келлі, не більше ${pct(c.max_stake_pct, 0, false)} банку (${money(bank)}${isBacktest() ? ", стартовий паперовий банк" : ""}), від ${money(c.min_stake)}. Перевага понад ${pct(c.max_edge, 0, false)} вважається помилкою моделі.`;

  // Like staking.pick_bet: one suspicious outcome means the model is wrong about the whole match.
  const suspect = ["h", "d", "a"].filter((o) => rows[o].why === "suspect").sort((a, b) => rows[b].e - rows[a].e)[0];
  const best = suspect ? undefined : ["h", "d", "a"].filter((o) => rows[o].ok).sort((a, b) => rows[b].e - rows[a].e)[0];
  const v = $("#verdict");
  let go = null;
  if (suspect) {
    const r = rows[suspect];
    v.innerHTML = `<div class="verdict"><h3>Ставити не варто</h3><p>${SUSPECT}. На ${OUT[suspect]} вона виходить ${pct(r.e, 0)}: модель дає ${pct(pm[suspect], 0, false)}, а ринок лише ${pct(1 / r.odds, 0, false)}. Справжня перевага такого розміру майже не трапляється; найімовірніше, модель погано знає одну з команд (наприклад, новачка ліги). Тому на цей матч не ставимо взагалі.</p></div>`;
  } else if (paused()) {
    v.innerHTML = `<div class="verdict"><h3>Ставити не варто</h3><p>Банк просів на ${pct(drawdownNow(), 0, false)} від піку. За правилами після просідання на ${pct(c.drawdown_kill, 0, false)} ставки зупиняються до кінця сезону.</p></div>`;
  } else if (best) {
    const r = rows[best];
    go = { outcome: best, odds: r.odds, stake: r.stake, edge: r.e };
    v.innerHTML = `<div class="verdict go">${slipHtml(best, r.odds, r.e, r.stake, false, 1)}
      <p>Модель оцінює шанс на ${OUT[best]} (${OUT_LONG[best]}) у ${pct(pm[best], 0, false)}, а коефіцієнт ${odds(r.odds)} закладає лише ${pct(1 / r.odds, 0, false)}.${r.typed ? "" : " Це середній коефіцієнт ринку: у вашій конторі він може бути іншим."}</p></div>`;
  } else {
    const cand = ["h", "d", "a"].filter((o) => isNum(rows[o].e)).sort((a, b) => rows[b].e - rows[a].e)[0];
    let why = "Немає коефіцієнтів, щоб порахувати перевагу.";
    if (cand) {
      const r = rows[cand];
      why = r.why === "odds"
        ? `Найбільша перевага на ${OUT[cand]} (${pct(r.e, 1)}), але коефіцієнт ${odds(r.odds)} вищий за ${num(c.max_odds, 0)}: на таких аутсайдерах модель помиляється найбільше.`
        : r.why === "stake"
          ? `Перевага на ${OUT[cand]} є (${pct(r.e, 1)}), але ставка за Келлі виходить менше ${money(c.min_stake)}.`
          : `Найкраще — ${OUT[cand]} з перевагою ${pct(r.e, 1)}, а треба щонайменше ${pct(c.min_edge, 0)}. Букмекер оцінює цей матч не гірше за модель.`;
    }
    v.innerHTML = `<div class="verdict"><h3>Ставити не варто</h3><p>${why}</p></div>`;
  }
  state.go = go;
  renderDecision();
}

function renderDecision() {
  const dec = store().decisions[state.detail];
  const box = $("#decision");
  if (!box) return;
  if (dec) {
    const what = dec.action === "placed"
      ? `Поставив: ${OUT[dec.outcome] || ""} @ ${odds(dec.odds)}, ${money(dec.stake)}`
      : "Пропустив цей матч";
    box.innerHTML = `<div class="marked"><span>${what}</span><button data-action="undo">Скасувати</button></div>`;
    return;
  }
  box.innerHTML = `<div class="actions">${state.go ? `<button class="primary" data-action="placed">Поставив</button>` : ""}
    <button data-action="skipped"${state.go ? "" : ` style="grid-column:1 / -1"`}>Пропустив</button></div>`;
}

function decide(action) {
  const s = store();
  if (action === "undo") { delete s.decisions[state.detail]; haptic("select"); }
  else {
    const g = state.go || {};
    s.decisions[state.detail] = action === "placed"
      ? { action, outcome: g.outcome, odds: g.odds, stake: g.stake, at: new Date().toISOString() }
      : { action, at: new Date().toISOString() };
    haptic("notify", action === "placed" ? "success" : "warning");
  }
  if (window.FP_REMOTE && window.FP_REMOTE.remote) {
    const d = s.decisions[state.detail] || {};
    const cmd = action === "placed"
      ? { cmd: "mark", match_id: state.detail, action, outcome: d.outcome, odds: Number(d.odds), stake: Number(d.stake) }
      : { cmd: "mark", match_id: state.detail, action };
    window.FP_REMOTE.sendCommand(cmd).catch(() => {
      try { tg && tg.showAlert ? tg.showAlert("Не вдалося надіслати боту. Спробуйте ще раз.") : null; } catch { /* ignore */ }
    });
  }
  save();
  renderDecision();
}

// ---- history -------------------------------------------------------------------------------
function renderHistory() {
  const all = (state.data.bets || []).filter((b) => b && b.home && b.away)
    .slice().sort((a, b) => Date.parse(b.kickoff) - Date.parse(a.kickoff));
  const won = all.filter((b) => b.result === "won"), lost = all.filter((b) => b.result === "lost");
  const f = state.historyFilter;
  const list = f === "won" ? won : f === "lost" ? lost : all;
  const fb = (k, label, n) => `<button data-filter="${k}" aria-pressed="${f === k}">${label}<span>${n}</span></button>`;
  const pnl = list.reduce((s, b) => s + (isNum(b.pnl) ? b.pnl : 0), 0);
  const staked = list.reduce((s, b) => s + (isNum(b.stake) ? b.stake : 0), 0);
  let html = `<div class="filter" role="group" aria-label="Фільтр">${fb("all", "Усі", all.length)}${fb("won", "Виграші", won.length)}${fb("lost", "Програші", lost.length)}</div>`;
  if (!all.length) {
    $("#view-history").innerHTML = html + `<div class="empty" style="margin-top:10px">Розрахованих ставок ще немає. Вони з'являться тут після перших матчів зі ставкою.</div>`;
    return;
  }
  html += `<p class="hsum"><span>Поставлено <b>${money(staked)}</b></span><span>Результат <b class="${toneOf(pnl)}">${moneySigned(pnl)}</b></span></p>`;
  let last = "", group = "";
  const flush = () => { if (group) html += `<div class="bets">${group}</div>`; group = ""; };
  for (const b of list) {
    const ko = Date.parse(b.kickoff);
    const key = isFinite(ko) ? kyivDayKey(ko) : "?";
    if (key !== last) { flush(); html += `<h2 class="day">${isFinite(ko) ? esc(cap(dfmt("hd", { weekday: "short", day: "numeric", month: "long" }).format(ko))) : "—"}</h2>`; last = key; }
    const hg = b.home_goals, ag = b.away_goals, has = isNum(hg) && isNum(ag);
    const side = (n, g, other, mine) => `<div class="bt${mine ? " mine" : ""}">${badge(n, 20, "disc")}<span class="n">${esc(team(n).name)}</span>
        <b class="g${has && g > other ? " lead" : ""}">${has ? g : "–"}</b></div>`;
    group += `<div class="bet">
      <div class="bet-teams">${side(b.home, hg, ag, b.outcome === "h")}${side(b.away, ag, hg, b.outcome === "a")}</div>
      <div class="bet-pnl ${toneOf(b.pnl)}">${moneySigned(b.pnl, b.pnl % 1 ? 2 : 0)}<small>${b.result === "won" ? "виграш" : b.result === "lost" ? "програш" : "повернення"}</small></div>
      <div class="bet-meta"><span><b>${OUT[b.outcome] || "?"} @ ${odds(b.odds)}</b></span><span>ставка ${money(b.stake)}</span>${isNum(b.clv) ? `<span>CLV <span class="${toneOf(b.clv)}">${pct(b.clv, 1)}</span></span>` : ""}</div>
    </div>`;
  }
  flush();
  if (!list.length) html += `<div class="empty" style="margin-top:10px">${f === "won" ? "Виграшів поки немає." : "Програшів поки немає."}</div>`;
  $("#view-history").innerHTML = html;
}

// ---- model -----------------------------------------------------------------------------------
function renderModel() {
  const md = state.data.model || {};
  const ll = md.log_loss || {};
  const el = $("#view-model");
  if (!isNum(ll.model)) { el.innerHTML = `<div class="empty" style="margin-top:10px">Оцінки моделі ще немає: вона з'явиться після першого бектесту.</div>`; return; }
  const pts = [
    { k: "model", label: "Модель", v: ll.model, color: "var(--accent)" },
    { k: "market", label: "Ринок", v: ll.market, color: "var(--text)" },
    { k: "base", label: "За частотами", v: ll.base_rate, color: "var(--draw-seg)" },
  ].filter((p) => isNum(p.v));
  const lo = Math.min(...pts.map((p) => p.v)), hi = Math.max(...pts.map((p) => p.v));
  const span = Math.max(hi - lo, 0.01);
  const a = lo - span * 0.12, z = hi + span * 0.12;
  const pos = (v) => ((v - a) / (z - a)) * 100;
  const sorted = pts.slice().sort((p, q) => p.v - q.v);
  sorted.forEach((p, i) => { p.side = i % 2 ? "down" : "up"; });
  const dots = pts.map((p) => `<div class="ll-pt ${p.side}" style="left:${pos(p.v)}%"><i style="background:${p.color}"></i>
      <span>${esc(p.label)}<b>${num(p.v, 3)}</b></span></div>`).join("");
  const br = md.brier || {};
  const brier = isNum(br.model)
    ? `<table class="mt"><thead><tr><th></th><th>Модель</th><th>Ринок</th><th>Частоти</th></tr></thead><tbody>
        <tr><th>Log-loss</th><td>${num(ll.model, 3)}</td><td>${num(ll.market, 3)}</td><td>${num(ll.base_rate, 3)}</td></tr>
        <tr><th>Brier</th><td>${num(br.model, 3)}</td><td>${num(br.market, 3)}</td><td>${num(br.base_rate, 3)}</td></tr></tbody></table>` : "";

  const g = state.data.gate || {};
  const fl = g.flat;
  const flatLine = fl && isNum(fl.n_bets)
    ? `<p class="flatline">На фіксованих ставках: ROI <b class="${toneOf(fl.roi)}">${pct(fl.roi)}</b>${Array.isArray(fl.roi_ci90) && isNum(fl.roi_ci90[0]) && isNum(fl.roi_ci90[1]) ? ` (90% інтервал ${pct(fl.roi_ci90[0])} … ${pct(fl.roi_ci90[1])})` : ""}, n ${num(fl.n_bets)}${isNum(fl.mean_clv) ? `, CLV ${pct(fl.mean_clv)}` : ""}. Кожен вибір моделі на 1 одиницю, без банку й зупинок.</p>` : "";
  const better = isNum(ll.market) && ll.model < ll.market;
  const text = `Log-loss — це штраф за кожен прогноз: що впевненіше модель помиляється, то більший штраф, тож менше означає краще. `
    + (better
      ? `Наша модель (${num(ll.model, 3)}) точніша за ринок (${num(ll.market, 3)}), і це рідкість, тому спершу перевіряємо, чи це не випадковість. `
      : `Наша модель (${num(ll.model, 3)}) трохи поступається ринку${isNum(ll.market) ? ` (${num(ll.market, 3)})` : ""}, але значно краща за прогноз просто за частотою перемог, нічиїх і поразок${isNum(ll.base_rate) ? ` (${num(ll.base_rate, 3)})` : ""}: футбол вона розуміє, проте поки не знає більше за букмекерів. `)
    + `На графіку калібрування точки біля пунктирної діагоналі означають, що коли модель каже «30%», це справді стається приблизно в 30% випадків. `
    + `Перевага на окремих матчах можлива саме там, де модель і ринок розходяться, але гроші поки віртуальні${g.passed === false ? ", бо перевірка бектесту не пройдена" : ""}.`;

  el.innerHTML = `<section class="block" style="margin-top:12px"><h2>Точність прогнозів</h2>
      <p class="lead">Log-loss на ${num(md.n_matches)} матчах${md.period ? ` ${esc(md.period)}` : ""}, кожен прогноз зроблено лише з даних до матчу. Менше — краще.</p>
      <div class="card"><div class="ll"><div class="ll-axis"><div class="rail"></div>${dots}</div>
        <div class="ll-ends"><span>краще</span><span>гірше</span></div></div>${brier}</div></section>
    ${calibration(md.calibration)}
    <section class="block"><h2>Що це означає</h2><p class="explain">${text}</p>${flatLine}</section>`;
}

function calibration(bins) {
  if (!Array.isArray(bins) || bins.length < 2) return "";
  const b = bins.filter((x) => isNum(x.p) && isNum(x.freq));
  const W = 300, H = 220, L = 34, R = 10, T = 10, B = 30;
  const x = (v) => L + v * (W - L - R), y = (v) => H - B - v * (H - T - B);
  const nmax = Math.max(...b.map((q) => q.n || 1));
  const ticks = [0, 0.25, 0.5, 0.75, 1];
  const grid = ticks.map((t) => `<line class="grid" x1="${x(0)}" x2="${x(1)}" y1="${y(t)}" y2="${y(t)}"/>
      <text x="${L - 6}" y="${y(t) + 3.5}" text-anchor="end">${t * 100}%</text>
      <text x="${x(t)}" y="${H - B + 16}" text-anchor="middle">${t * 100}%</text>`).join("");
  const path = b.map((q) => `${x(q.p).toFixed(1)},${y(q.freq).toFixed(1)}`).join(" ");
  const dots = b.map((q) => `<circle class="pt" cx="${x(q.p)}" cy="${y(q.freq)}" r="${(3 + Math.sqrt((q.n || 1) / nmax) * 4).toFixed(1)}"><title>Прогноз ${pct(q.p, 0, false)}, сталося ${pct(q.freq, 1, false)}${q.n ? `, ${q.n} випадків` : ""}</title></circle>`).join("");
  return `<section class="block"><h2>Калібрування</h2>
    <p class="lead">По горизонталі — що обіцяла модель, по вертикалі — як часто це справді сталося. Більша точка — більше випадків.</p>
    <div class="card"><div class="calib"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Калібрування: прогноз проти фактичної частоти">
      ${grid}<line class="diag" x1="${x(0)}" y1="${y(0)}" x2="${x(1)}" y2="${y(1)}"/>
      <polyline class="path" points="${path}"/>${dots}</svg></div></div></section>`;
}

// ---- navigation -------------------------------------------------------------------------------
const VIEWS = { matches: renderMatches, history: renderHistory, model: renderModel };

function selectTab(tab, silent) {
  if (!VIEWS[tab]) return;
  const changed = state.tab !== tab;
  state.tab = tab;
  document.querySelectorAll(".tabs button").forEach((b, i) => {
    const on = b.dataset.tab === tab;
    b.setAttribute("aria-selected", on);
    b.tabIndex = on ? 0 : -1;
    if (on) $(".tabs-thumb").style.transform = `translateX(${i * 100}%)`;
  });
  for (const k of Object.keys(VIEWS)) $("#view-" + k).hidden = k !== tab;
  VIEWS[tab]();
  if (changed && !silent) {
    haptic("select");
    const wrap = $("#tabsWrap");
    const top = wrap.getBoundingClientRect().top + scrollY - (parseFloat(getComputedStyle(wrap).top) || 0);
    if (scrollY > top) scrollTo(0, top);
  }
}

function openDetail(id) {
  state.homeScroll = scrollY;
  state.detail = id;
  haptic("impact", "light");
  $("#home").hidden = true;
  $("#detail").hidden = false;
  renderDetail();
  scrollTo(0, 0);
  try { history.pushState({ match: id }, ""); state.pushed = true; } catch (_) { state.pushed = false; }
  if (tg && tg.BackButton && IN_TG) { try { tg.BackButton.show(); } catch (_) { /* old client */ } }
}
function closeDetailView() {
  if (!state.detail) return;
  state.detail = null;
  state.go = null;
  $("#detail").hidden = true;
  $("#home").hidden = false;
  renderMatches();
  scrollTo(0, state.homeScroll);
  if (tg && tg.BackButton && IN_TG) { try { tg.BackButton.hide(); } catch (_) { /* old client */ } }
}
function goBack() {
  if (state.pushed) { state.pushed = false; history.back(); } // popstate closes the view
  else closeDetailView();
}
addEventListener("popstate", () => { state.pushed = false; closeDetailView(); });

document.addEventListener("click", (e) => {
  const t = e.target.closest("[data-tab], [data-match], [data-filter], [data-action]");
  if (!t) return;
  if (t.dataset.tab) selectTab(t.dataset.tab);
  else if (t.dataset.match) openDetail(t.dataset.match);
  else if (t.dataset.filter) { state.historyFilter = t.dataset.filter; haptic("select"); renderHistory(); }
  else if (t.dataset.action === "back") goBack();
  else if (t.dataset.action === "retry") boot();
  else if (["placed", "skipped", "undo"].includes(t.dataset.action)) decide(t.dataset.action);
});
document.addEventListener("input", (e) => {
  const o = e.target.dataset && e.target.dataset.odds;
  if (!o || !state.detail) return;
  const s = store();
  s.odds[state.detail] = Object.assign({}, s.odds[state.detail], { [o]: e.target.value.trim() });
  save();
  updateCalc();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target.dataset && e.target.dataset.odds) e.target.blur();
  // Arrow keys move between tabs (WAI-ARIA tabs pattern).
  if (e.target.closest && e.target.closest(".tabs") && (e.key === "ArrowRight" || e.key === "ArrowLeft")) {
    const order = ["matches", "history", "model"];
    const i = (order.indexOf(state.tab) + (e.key === "ArrowRight" ? 1 : 2)) % 3;
    selectTab(order[i]);
    $(`#tab-${order[i]}`).focus();
  }
});
document.addEventListener("toggle", (e) => { if (e.target.matches && e.target.matches("details.gate")) haptic("select"); }, true);

// ---- theme ---------------------------------------------------------------------------------
function applyTheme() {
  const tp = (tg && tg.themeParams) || {};
  const root = document.documentElement;
  // The SDK sets these itself; repeating it keeps a stubbed or partial client consistent.
  for (const [k, v] of Object.entries(tp)) if (typeof v === "string" && rgb(v)) root.style.setProperty(`--tg-theme-${k.replace(/_/g, "-")}`, v);
  let dark;
  if (tp.bg_color && rgb(tp.bg_color)) dark = lum(tp.bg_color) < 0.4;
  else if (IN_TG && tg.colorScheme) dark = tg.colorScheme === "dark";
  else dark = !!(window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches);
  root.dataset.scheme = dark ? "dark" : "light";
}
function rerender() {
  if (!state.data) return;
  renderHero();
  if (state.detail) { renderDetail(); } else VIEWS[state.tab]();
}

// ---- boot ----------------------------------------------------------------------------------
async function boot() {
  const bootEl = $("#boot");
  bootEl.hidden = false;
  bootEl.textContent = "Завантажую дані…";
  try {
    const data = await window.FP_REMOTE.loadState();
    if (!data || typeof data !== "object") throw new Error("bad json");
    state.data = data;
  } catch (err) {
    const why = err && err.message ? esc(err.message) : `Не вдалося завантажити дані (${esc(DATA_URL)}).`;
    bootEl.innerHTML = `${why}<br><span class="muted">Перевірте з'єднання. Якщо бот щойно запустився, перше оновлення займає до хвилини.</span><br><button data-action="retry">Спробувати ще раз</button>`;
    return;
  }
  bootEl.hidden = true;
  $("#home").hidden = false;
  const lg = state.data.league || {};
  $("#colophon").textContent = [
    `${lg.name || "Ліга"}${lg.season ? " " + seasonLabel(lg.season) : ""}`,
    state.data.model_name ? `модель ${state.data.model_name}` : "",
  ].filter(Boolean).join(", ") + ". Не є порадою робити ставки. Час матчів — київський.";
  renderHero();
  selectTab(state.tab, true);
}

function init() {
  applyTheme();
  if (tg) {
    try {
      tg.ready();
      if (IN_TG) {
        tg.expand();
        if (tg.isVersionAtLeast && tg.isVersionAtLeast("6.1")) {
          tg.setHeaderColor("secondary_bg_color");
          tg.setBackgroundColor("secondary_bg_color");
        }
        if (tg.isVersionAtLeast && tg.isVersionAtLeast("7.10") && tg.setBottomBarColor) tg.setBottomBarColor("secondary_bg_color");
        if (tg.BackButton) tg.BackButton.onClick(goBack);
        tg.onEvent("themeChanged", () => { applyTheme(); rerender(); });
      }
    } catch (_) { /* outside Telegram or an old client */ }
  }
  if (window.matchMedia) {
    const mq = matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => { if (!IN_TG) { applyTheme(); rerender(); } };
    if (mq.addEventListener) mq.addEventListener("change", onChange);
  }
  boot();
}

init();
