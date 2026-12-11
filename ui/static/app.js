/* Chess Cheater Watchdog review app: plain JS, no libraries.
   Views: #/ (queue), #/player/<name>, #/game/<id>[?side=w|b], #/live */
"use strict";

// ------------------------------------------------------------------ helpers
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (x, d = 1) => (x == null || Number.isNaN(x) ? "–" : Number(x).toFixed(d));
const pct = (x, d = 0) => (x == null ? "–" : (100 * x).toFixed(d) + "%");
const SPEEDS = ["bullet", "blitz", "rapid", "classical"];
let THRESHOLD = 0.8;
let cleanup = [];

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) { /* not json */ }
    throw new Error(msg);
  }
  return r.json();
}
const post = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("on"), 2200);
}

function clock(s) {
  if (s == null) return "–";
  s = Math.max(0, s);
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return s < 20 ? `${m}:${String(sec).padStart(2, "0")}.${Math.floor((s % 1) * 10)}` : `${m}:${String(sec).padStart(2, "0")}`;
}

function riskBadge(r, label = "") {
  if (r == null) return `<span class="badge">${label}risk –</span>`;
  const cls = r >= THRESHOLD ? "critical" : r >= 0.5 ? "serious" : "";
  const icon = r >= THRESHOLD ? "⚠ " : "";
  return `<span class="badge ${cls}" title="model risk score">${icon}${label}${(r * 100).toFixed(0)}%</span>`;
}

function labelBadge(label, disabled) {
  if (label === 1) return `<span class="badge critical" title="Lichess closed this account for a ToS violation">⛔ banned by Lichess</span>`;
  if (label === 0) return `<span class="badge good" title="Account open, no ToS mark when checked">✓ open account</span>`;
  if (disabled) return `<span class="badge" title="Closed, reason unknown">closed</span>`;
  return `<span class="badge" title="Not checked by the label crawler yet">not checked</span>`;
}

const DECISION_TXT = { cheating: "⚑ cheating", clean: "✓ clean", unsure: "? unsure" };
function decisionBadge(d) {
  if (!d) return `<span class="muted small">open</span>`;
  const cls = d === "cheating" ? "critical" : d === "clean" ? "good" : "serious";
  return `<span class="badge ${cls}">${DECISION_TXT[d]}</span>`;
}

// Lichess win chance (White's view) from an eval in centipawns; mates count as ±1000
function cpOf(m) {
  if (!m) return null;
  if (m.mate != null && m.mate !== 0) return m.mate > 0 ? 1000 : -1000;
  if (m.eval_cp == null) return null;
  return Math.max(-1000, Math.min(1000, m.eval_cp));
}
const winPct = (cp) => 50 + 50 * (2 / (1 + Math.exp(-0.00368208 * cp)) - 1);
function evalText(m) {
  if (!m) return "";
  if (m.mate != null && m.mate !== 0) return `#${m.mate}`;
  if (m.eval_cp == null) return "";
  return (m.eval_cp > 0 ? "+" : "") + (m.eval_cp / 100).toFixed(1);
}

// ------------------------------------------------------------------ board
// Original piece set (flat, chunky, softly shaded), drawn on a 100x100 grid and defined once as
// <symbol>s in a hidden <svg>; boards place them with <use>. Board colours: green/cream.
const PIECE_BASE = `<path d="M24,82 h52 a4,4 0 0 1 4,4 v5 h-60 v-5 a4,4 0 0 1 4,-4 z"/>`;
const PIECES = {
  p: `<circle cx="50" cy="27" r="12"/>
      <path d="M41,45 h18 c0,13 6,24 13,37 h-44 c7,-13 13,-24 13,-37 z"/>
      <path d="M36,40 h28 a3.5,3.5 0 0 1 0,7 h-28 a3.5,3.5 0 0 1 0,-7 z"/>${PIECE_BASE}`,
  r: `<path d="M28,16 h10 v8 h7 v-8 h10 v8 h7 v-8 h10 v19 l-6,6 v30 l6,6 v5 h-44 v-5 l6,-6 v-30 l-6,-6 z"/>
      <path class="dt" d="M34,41 h32 M34,71 h32"/>${PIECE_BASE}`,
  n: `<path d="M66,82 H29 C29,71 35,63 45,57 C41,55 35,57 29,61 C24,64 19,61 19,56 C19,49 26,43 32,37 C36,29 40,24 46,20 L44,10 L53,16 C56,13 60,12 62,14 L61,20 C74,27 80,42 78,59 C77,69 72,77 66,82 Z"/>
      <path class="dt" d="M61,22 C69,31 73,45 71,62"/>
      <circle class="eye" cx="43" cy="31" r="3"/><circle class="eye" cx="25" cy="53" r="1.8"/>${PIECE_BASE}`,
  b: `<circle cx="50" cy="13" r="5.5"/>
      <path d="M50,19 C35,31 33,46 39,57 H61 C67,46 65,31 50,19 Z"/>
      <path class="dt" d="M55,31 L46,45"/>
      <path d="M35,56 h30 a3.5,3.5 0 0 1 0,7 h-30 a3.5,3.5 0 0 1 0,-7 z"/>
      <path d="M40,63 h20 c0,8 4,14 11,19 h-42 c7,-5 11,-11 11,-19 z"/>${PIECE_BASE}`,
  q: `<circle cx="17" cy="30" r="5.5"/><circle cx="35" cy="21" r="5.5"/><circle cx="50" cy="16" r="5.5"/><circle cx="65" cy="21" r="5.5"/><circle cx="83" cy="30" r="5.5"/>
      <path d="M19,34 L31,63 H69 L81,34 L65,49 L64,26 L56,47 L50,21 L44,47 L36,26 L35,49 Z"/>
      <path d="M31,63 h38 l3,8 h-44 z"/>
      <path d="M28,71 h44 c0,4 2,8 6,11 h-56 c4,-3 6,-7 6,-11 z"/>${PIECE_BASE}`,
  k: `<path d="M46.5,5 h7 v7 h7 v7 h-7 v8 h-7 v-8 h-7 v-7 h7 z"/>
      <path d="M50,44 C45,36 42,32 50,27 C58,32 55,36 50,44 Z"/>
      <path d="M22,45 C22,32 40,30 50,42 C60,30 78,32 78,45 C78,55 70,60 68,64 H32 C30,60 22,55 22,45 Z"/>
      <path class="dt" d="M50,42 V64"/>
      <path d="M32,64 h36 l3,7 h-42 z"/>
      <path d="M29,71 h42 c0,4 2,8 6,11 h-54 c4,-3 6,-7 6,-11 z"/>${PIECE_BASE}`,
};
(function definePieces() {
  const ink = { w: { fill: "url(#pc-gw)", line: "#3a3836", detail: "#3a3836", eye: "#3a3836" },
                b: { fill: "url(#pc-gb)", line: "#121110", detail: "#a8a39d", eye: "#d8d3cc" } };
  const sym = (c, p) => {
    const k = ink[c];
    const body = PIECES[p]
      .replaceAll('class="dt"', `fill="none" stroke="${k.detail}" stroke-width="3" stroke-linecap="round"`)
      .replaceAll('class="eye"', `fill="${k.eye}" stroke="none"`);
    return `<symbol id="pc-${c}${p}" viewBox="0 0 100 100"><g fill="${k.fill}" stroke="${k.line}" stroke-width="3.2" stroke-linejoin="round" filter="url(#pc-sh)">${body}</g></symbol>`;
  };
  const defs = `<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
    <linearGradient id="pc-gw" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffffff"/><stop offset="1" stop-color="#d6d3cf"/></linearGradient>
    <linearGradient id="pc-gb" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#5c5955"/><stop offset="1" stop-color="#262421"/></linearGradient>
    <filter id="pc-sh" x="-10%" y="-10%" width="120%" height="125%"><feDropShadow dx="0" dy="1.6" stdDeviation="1" flood-color="#000" flood-opacity=".35"/></filter>
    ${"prnbqk".split("").map((p) => sym("w", p) + sym("b", p)).join("")}</defs></svg>`;
  document.body.insertAdjacentHTML("afterbegin", defs);
})();

function parseFen(fen) {
  const rows = (fen || "8/8/8/8/8/8/8/8").split(" ")[0].split("/");
  const sq = [];
  rows.forEach((row, r) => {
    let f = 0;
    for (const ch of row) {
      if (/\d/.test(ch)) f += +ch;
      else { sq.push({ r, f, p: ch }); f++; }
    }
  });
  return sq;
}
// The board scales with its container (width 100%): it never sets its own pixel size.
function sqXY(name, flip) {
  const f = "abcdefgh".indexOf(name[0]), r = 8 - +name[1];
  return flip ? [(7 - f) * 100 + 50, (7 - r) * 100 + 50] : [f * 100 + 50, r * 100 + 50];
}
function arrowSvg(uci, color, flip, width = 15) {
  if (!uci || uci.length < 4) return "";
  const [x1, y1] = sqXY(uci.slice(0, 2), flip), [x2, y2] = sqXY(uci.slice(2, 4), flip);
  const dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1, ux = dx / len, uy = dy / len;
  const head = 34, ex = x2 - ux * head, ey = y2 - uy * head, px = -uy, py = ux;
  const sx = x1 + ux * 22, sy = y1 + uy * 22;
  return `<g opacity=".82" pointer-events="none"><line x1="${sx}" y1="${sy}" x2="${ex}" y2="${ey}" stroke="${color}" stroke-width="${width}" stroke-linecap="round"/>
    <polygon points="${x2 - ux * 6},${y2 - uy * 6} ${ex + px * 26},${ey + py * 26} ${ex - px * 26},${ey - py * 26}" fill="${color}"/></g>`;
}
function squareAt(svg, ev, flip) {
  const r = svg.getBoundingClientRect();
  let f = Math.floor(((ev.clientX - r.left) / r.width) * 8), rk = Math.floor(((ev.clientY - r.top) / r.height) * 8);
  if (f < 0 || f > 7 || rk < 0 || rk > 7) return null;
  if (flip) { f = 7 - f; rk = 7 - rk; }
  return "abcdefgh"[f] + (8 - rk);
}
const ARROW = { engine: "#2f80ed", played: "#2e9b4f", wrong: "#d64545" };

function boardSvg(fen, { lastUci = null, flip = false, coords = true, arrows = [], selected = null, targets = [] } = {}) {
  const s = 100;
  const pos = (f, r) => (flip ? [(7 - f) * s, (7 - r) * s] : [f * s, r * s]);
  const hl = new Set(lastUci && lastUci.length >= 4 ? [lastUci.slice(0, 2), lastUci.slice(2, 4)] : []);
  let out = `<svg class="board" viewBox="0 0 800 800" role="img" aria-label="Chess position ${esc(fen)}">`;
  for (let r = 0; r < 8; r++) {
    for (let f = 0; f < 8; f++) {
      const [x, y] = pos(f, r);
      const dark = (r + f) % 2 === 1;
      const name = "abcdefgh"[f] + (8 - r);
      out += `<rect x="${x}" y="${y}" width="${s}" height="${s}" fill="var(${dark ? "--sq-dark" : "--sq-light"})"/>`;
      if (hl.has(name) || name === selected) out += `<rect x="${x}" y="${y}" width="${s}" height="${s}" fill="var(${dark ? "--sq-hl-dark" : "--sq-hl-light"})"/>`;
    }
  }
  if (coords) {
    // file letters on the bottom row, rank numbers on the left column, in the opposite square colour
    for (let i = 0; i < 8; i++) {
      const fileDark = (i + 7) % 2 === 1, rankDark = i % 2 === 1;   // same pattern flipped or not
      const file = "abcdefgh"[flip ? 7 - i : i], rank = flip ? i + 1 : 8 - i;
      out += `<text class="co" x="${i * s + s - 7}" y="792" text-anchor="end" fill="var(${fileDark ? "--sq-light" : "--sq-dark"})">${file}</text>`;
      out += `<text class="co" x="7" y="${i * s + 24}" fill="var(${rankDark ? "--sq-light" : "--sq-dark"})">${rank}</text>`;
    }
  }
  for (const { r, f, p } of parseFen(fen)) {
    const [x, y] = pos(f, r);
    const c = p === p.toUpperCase() ? "w" : "b";
    out += `<use href="#pc-${c}${p.toLowerCase()}" x="${x + 4}" y="${y + 4}" width="${s - 8}" height="${s - 8}"/>`;
  }
  const occupied = new Set(parseFen(fen).map(({ r, f }) => "abcdefgh"[f] + (8 - r)));
  for (const t of targets) {
    const [cx, cy] = sqXY(t, flip);
    out += occupied.has(t) ? `<circle cx="${cx}" cy="${cy}" r="44" fill="none" stroke="rgba(0,0,0,.22)" stroke-width="9" pointer-events="none"/>`
      : `<circle cx="${cx}" cy="${cy}" r="15" fill="rgba(0,0,0,.22)" pointer-events="none"/>`;
  }
  for (const a of arrows) out += arrowSvg(a.uci, a.color, flip);
  return out + "</svg>";
}
function evalBar(cp, flip = false) {
  const w = cp == null ? 50 : winPct(cp);
  return `<div class="evalbar ${flip ? "flip" : ""}" title="White's win chance ${w.toFixed(0)}%"><i style="height:${w}%"></i></div>`;
}

// ------------------------------------------------------------------ router
function setNav(name) { $$(".top nav a").forEach((a) => a.classList.toggle("on", a.dataset.nav === name)); }
async function route() {
  cleanup.forEach((f) => { try { f(); } catch (_) { /* ignore */ } });
  cleanup = [];
  const h = location.hash.slice(1) || "/";
  const [path, qs] = h.split("?");
  const params = new URLSearchParams(qs || "");
  const parts = path.split("/").filter(Boolean);
  const view = $("#view");
  try {
    if (parts[0] === "player") { setNav("queue"); await playerView(view, decodeURIComponent(parts[1])); }
    else if (parts[0] === "game") { setNav(""); await gameView(view, parts[1], params.get("side"), params.get("puzzle") === "1"); }
    else if (parts[0] === "live") { setNav("live"); await liveView(view); }
    else if (parts[0] === "investigate") { setNav("investigate"); await investigateView(view, parts[1] ? decodeURIComponent(parts[1]).toLowerCase() : ""); }
    else { setNav("queue"); await queueView(view, params); }
  } catch (e) {
    view.innerHTML = `<div class="card empty">Could not load this page: ${esc(e.message)}</div>`;
  }
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", route);

// ------------------------------------------------------------------ queue
async function queueView(view, params) {
  const sum = await api("/api/summary");
  THRESHOLD = sum.alert_threshold;
  const month = params.get("month") || sum.months[0] || "";
  const speed = params.get("speed") || "";
  const status = params.get("status") || "all";
  const q = params.get("q") || "";
  const d = sum.decisions || {};
  view.innerHTML = `
    <h1>Review queue</h1>
    <p class="muted">Players the batch model ranks most engine-like, ${esc(month || "no month exported yet")}. Open a player to see their games and why each was flagged.</p>
    <div class="stats">
      <div class="stat"><b>${sum.queue}</b><span>players in the queue</span></div>
      <div class="stat"><b>${(d.cheating || 0) + (d.clean || 0) + (d.unsure || 0)}</b><span>reviewed: ${d.cheating || 0} cheating · ${d.clean || 0} clean · ${d.unsure || 0} unsure</span></div>
      <div class="stat"><b>${sum.live_games}</b><span>live games now · <a href="#/live">watch</a></span></div>
      <div class="stat"><b>${sum.live_alerts}</b><span>live alerts, last 3 h</span></div>
    </div>
    <div class="filters">
      <select id="f-month">${sum.months.map((m) => `<option ${m === month ? "selected" : ""}>${m}</option>`).join("")}</select>
      <select id="f-speed"><option value="">all time controls</option>${SPEEDS.map((s) => `<option ${s === speed ? "selected" : ""}>${s}</option>`).join("")}</select>
      <select id="f-status">${[["all", "all"], ["open", "not reviewed"], ["cheating", "marked cheating"], ["clean", "marked clean"], ["unsure", "unsure"]]
        .map(([v, t]) => `<option value="${v}" ${v === status ? "selected" : ""}>${t}</option>`).join("")}</select>
      <input id="f-q" type="search" placeholder="player name" value="${esc(q)}">
      <span class="muted small" id="f-count"></span>
    </div>
    <div class="card" style="padding:0"><table class="t" id="qt"><thead><tr>
      <th class="num">#</th><th>Player</th><th>Time control</th><th>Risk</th><th>Why (vs players of the same rating)</th>
      <th>Lichess status</th><th class="num">Games</th><th class="num">Accuracy</th><th>Review</th></tr></thead><tbody><tr><td colspan="9" class="empty">Loading…</td></tr></tbody></table></div>`;
  const go = () => {
    const p = new URLSearchParams({ month: $("#f-month").value, speed: $("#f-speed").value, status: $("#f-status").value, q: $("#f-q").value });
    for (const [k, v] of [...p]) if (!v || (k === "status" && v === "all")) p.delete(k);
    location.hash = "#/?" + p.toString();
  };
  ["#f-month", "#f-speed", "#f-status"].forEach((s) => $(s).addEventListener("change", go));
  $("#f-q").addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
  if (!month) { $("#qt tbody").innerHTML = `<tr><td colspan="9" class="empty">No review export yet: run J7 (jobs/j7_review_export.py).</td></tr>`; return; }
  const data = await api(`/api/queue?${new URLSearchParams({ month, speed, status, q })}`);
  $("#f-count").textContent = `${data.rows.length} shown`;
  $("#qt tbody").innerHTML = data.rows.length ? data.rows.map((r) => `
    <tr class="click" data-p="${esc(r.player)}">
      <td class="num muted">${r.rank}</td>
      <td><b>${esc(r.player)}</b></td>
      <td>${esc(r.speed)} <span class="muted small">${r.band ?? ""}</span></td>
      <td class="nowrap"><span class="riskbar"><i style="width:${(r.risk_score * 100).toFixed(0)}%"></i></span>${(r.risk_score * 100).toFixed(0)}%</td>
      <td>${(r.reasons || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("") || '<span class="muted small">no single feature stands out</span>'}</td>
      <td>${labelBadge(r.label, r.disabled)}</td>
      <td class="num">${r.n_games}</td>
      <td class="num">${fmt(r.acc_mean)}</td>
      <td>${decisionBadge(r.decision)}</td>
    </tr>`).join("") : `<tr><td colspan="9" class="empty">Nothing matches these filters.</td></tr>`;
  $$("#qt tr.click").forEach((tr) => tr.addEventListener("click", () => { location.hash = `#/player/${encodeURIComponent(tr.dataset.p)}`; }));
}

// ------------------------------------------------------------------ z-score bars (diverging, ±3σ)
function zBar(z, w = 170) {
  if (z == null) return "";
  const h = 14, mid = w / 2, cl = Math.max(-3, Math.min(3, z)), len = (Math.abs(cl) / 3) * (mid - 2);
  const x = cl >= 0 ? mid : mid - len;
  const col = cl >= 0 ? "var(--div-pos)" : "var(--div-neg)";
  return `<svg width="${w}" height="${h}" role="img" aria-label="${z.toFixed(1)} standard deviations">
    <line x1="${mid}" x2="${mid}" y1="0" y2="${h}" stroke="var(--div-mid)" stroke-width="1"/>
    ${[-2, -1, 1, 2].map((t) => `<line x1="${mid + (t / 3) * (mid - 2)}" x2="${mid + (t / 3) * (mid - 2)}" y1="${h - 3}" y2="${h}" stroke="var(--div-mid)"/>`).join("")}
    <rect x="${x}" y="3" width="${Math.max(2, len)}" height="${h - 6}" rx="2" fill="${col}"/>
  </svg> <span class="small num">${z >= 0 ? "+" : ""}${z.toFixed(1)}σ</span>`;
}
const Z_LEGEND = `<div class="legend"><span><i style="background:var(--div-neg)"></i>more human-like than peers</span><span><i style="background:var(--div-pos)"></i>more engine-like than peers</span><span>scale ±3σ</span></div>`;

// ------------------------------------------------------------------ decision panel
function decisionPanel(player, current, note, gameId) {
  const id = "dec-" + Math.random().toString(36).slice(2, 8);
  setTimeout(() => {
    const root = document.getElementById(id);
    if (!root) return;
    $$("button[data-d]", root).forEach((b) => b.addEventListener("click", async () => {
      const decision = b.dataset.d === "clear" ? null : b.dataset.d;
      try {
        await post("/api/review", { player, decision, note: $("textarea", root).value, game_id: gameId || null });
        $$("button[data-d]", root).forEach((x) => x.classList.toggle("on", x.dataset.d === decision));
        toast(decision ? `Saved: ${player} marked ${decision}` : `Cleared the decision for ${player}`);
      } catch (e) { toast("Could not save: " + e.message); }
    }));
  });
  const btn = (d, t) => `<button data-d="${d}" class="${d} ${current === d ? "on" : ""}">${t}</button>`;
  return `<div class="decide" id="${id}"><b class="small">Your decision on ${esc(player)}:</b>
    ${btn("cheating", "⚑ Cheating")}${btn("clean", "✓ Clean")}${btn("unsure", "? Unsure")}<button data-d="clear" class="ghost small">clear</button>
    <textarea placeholder="Note (optional): what convinced you?">${esc(note || "")}</textarea></div>`;
}

// ------------------------------------------------------------------ player
const ZFEATS = { acc_mean: "accuracy", acpl: "avg centipawn loss", pct_best: "share of best moves", pct_blunder: "blunder rate",
  acc_balanced: "accuracy in balanced positions", switch_on_delta: "accuracy jump when behind", think_cv: "think-time variation",
  think_diff_corr: "think time vs difficulty", perf_minus_exp: "results vs rating", acc_game_max: "best-game accuracy" };
const ZDIR = { acc_mean: 1, acpl: -1, pct_best: 1, pct_blunder: -1, acc_balanced: 1, switch_on_delta: 1, think_cv: -1, think_diff_corr: -1, perf_minus_exp: 1, acc_game_max: 1 };

async function playerView(view, name) {
  const p = await api(`/api/player/${encodeURIComponent(name)}`);
  const entries = p.entries || [];
  const lab = p.label || {};
  const label = lab.tos_violation ? 1 : lab.checked_at && !lab.disabled ? 0 : null;
  view.innerHTML = `
    <p class="small"><a href="#/">‹ Review queue</a></p>
    <div class="row wrap" style="align-items:center;gap:12px">
      <h1>${esc(p.player)}</h1>
      ${labelBadge(label, lab.disabled)}
      <a class="small" href="https://lichess.org/@/${encodeURIComponent(p.player)}" target="_blank" rel="noopener">Lichess profile ↗</a>
      ${lab.created_at ? `<span class="muted small">account created ${esc(String(lab.created_at).slice(0, 10))}</span>` : ""}
    </div>
    ${p.live.length ? `<div class="card" style="margin-top:12px"><h2><span class="pulse"></span>Playing now</h2>${p.live.map((g) =>
      `<div><a href="#/game/${g.game_id}">${esc(g.white)} – ${esc(g.black)}</a> · ${esc(g.speed)} · move ${Math.ceil(g.ply / 2)} ${riskBadge(g.white === p.player ? g.risk_w : g.risk_b, "live ")}</div>`).join("")}</div>` : ""}
    <div class="card" style="margin-top:12px">${decisionPanel(p.player, p.review.decision, p.review.note)}</div>
    ${entries.length ? "" : `<div class="card empty" style="margin-top:12px">Not in the review queue; only live data for this player.</div>`}
    ${entries.map((e) => `
    <div class="card" style="margin-top:12px">
      <div class="why-head"><h2>${esc(e.speed)} · ${esc(e.month)}</h2>
        <span class="big">${(e.risk_score * 100).toFixed(0)}%</span><span class="muted">model risk · rank ${e.rank} · rating band ${e.band}–${e.band + 199} · ${e.n_games} games (${e.n_eval_games} with evals)</span></div>
      <div>${(e.reasons || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>
      <div class="row wrap" style="margin-top:8px">
        <div class="grow" style="min-width:360px">
          <h3>Compared with players of the same rating and time control</h3>
          <table class="t feat"><tbody>${Object.keys(ZFEATS).filter((k) => e.z && e.z[k] != null).sort((a, b) => e.z[b] * ZDIR[b] - e.z[a] * ZDIR[a])
            .map((k) => `<tr><td>${ZFEATS[k]}</td><td class="zcell">${zBar(e.z[k] * ZDIR[k])}</td></tr>`).join("")}</tbody></table>
          ${Z_LEGEND}
          <p class="muted small">Signed so that right = more engine-like (for example, lower centipawn loss or steadier think times count as engine-like).</p>
        </div>
        <div class="grow" style="min-width:420px">
          <h3>Most accurate games (open one to see the moves)</h3>
          <table class="t"><thead><tr><th>Date</th><th>Colour</th><th class="num">Opp.</th><th>Result</th><th class="num">Accuracy</th><th class="num">Best moves</th><th class="num">ACPL</th></tr></thead><tbody>
          ${(e.games || []).map((g) => `<tr class="click" data-g="${g.game_id}" data-s="${g.side}">
            <td>${esc((g.utc_ts || "").slice(0, 16).replace("T", " "))}</td>
            <td><span class="side-dot ${g.side}"></span>${g.side === "w" ? "White" : "Black"}</td>
            <td class="num">${g.opp_elo ?? "–"}</td><td>${g.score === 1 ? "won" : g.score === 0 ? "lost" : g.score === 0.5 ? "draw" : "–"}</td>
            <td class="num">${fmt(g.acc_mean)}</td><td class="num">${pct(g.pct_best)}</td><td class="num">${fmt(g.acpl, 0)}</td></tr>`).join("")}
          </tbody></table>
        </div>
      </div>
    </div>`).join("")}`;
  $$("tr[data-g]", view).forEach((tr) => tr.addEventListener("click", () => { location.hash = `#/game/${tr.dataset.g}?side=${tr.dataset.s}`; }));
}

// ------------------------------------------------------------------ charts over plies
function plyChart(el, cfg) {
  // cfg: {moves, height, yMax, yMin, value(m) -> number|null, kind: "line"|"bar", side, cur, onPick(ply), tip(m)->html, yTicks, yFmt, mid}
  const W = Math.max(320, el.clientWidth || 900), H = cfg.height || 150, M = { l: 38, r: 10, t: 8, b: 20 };
  const moves = cfg.moves;
  const maxPly = Math.max(2, ...moves.map((m) => m.ply));
  const x = (p) => M.l + ((p - 0.5) / maxPly) * (W - M.l - M.r);
  const y = (v) => M.t + (1 - (Math.min(cfg.yMax, Math.max(cfg.yMin || 0, v)) - (cfg.yMin || 0)) / (cfg.yMax - (cfg.yMin || 0))) * (H - M.t - M.b);
  const bw = Math.max(1.5, ((W - M.l - M.r) / maxPly) - 2);
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}"><g class="axis">`;
  for (const t of cfg.yTicks) svg += `<line class="gridline" x1="${M.l}" x2="${W - M.r}" y1="${y(t)}" y2="${y(t)}"/><text x="${M.l - 6}" y="${y(t) + 4}" text-anchor="end">${cfg.yFmt ? cfg.yFmt(t) : t}</text>`;
  const step = maxPly > 120 ? 40 : maxPly > 60 ? 20 : 10;
  for (let p = step; p <= maxPly; p += step) svg += `<text x="${x(p)}" y="${H - 4}" text-anchor="middle">${Math.ceil(p / 2)}</text>`;
  svg += `</g>`;
  if (cfg.mid != null) svg += `<line class="midline" x1="${M.l}" x2="${W - M.r}" y1="${y(cfg.mid)}" y2="${y(cfg.mid)}"/>`;
  if (cfg.kind === "line") {
    let d = "", pen = false;
    for (const m of moves) {
      const v = cfg.value(m);
      if (v == null) { pen = false; continue; }
      d += `${pen ? "L" : "M"}${x(m.ply).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
    }
    svg += `<path d="${d}" fill="none" stroke="var(--text-primary)" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`;
    for (const m of moves) {
      const v = cfg.value(m);
      if (v == null || !m.suspicious || (cfg.side && m.side !== cfg.side)) continue;
      const cx = x(m.ply), cy = y(v);
      svg += `<rect x="${cx - 4.5}" y="${cy - 4.5}" width="9" height="9" transform="rotate(45 ${cx} ${cy})" fill="var(--critical)" stroke="var(--surface-1)" stroke-width="2"/>`;
    }
  } else {
    for (const m of moves) {
      const v = cfg.value(m);
      if (v == null) continue;
      const top = y(v), base = y(cfg.yMin || 0);
      const dim = cfg.side && m.side !== cfg.side;
      const h = Math.max(1, base - top);
      svg += `<path d="M${x(m.ply) - bw / 2},${base} v${-Math.max(0, h - 2)} q0,-2 2,-2 h${Math.max(0, bw - 4)} q2,0 2,2 v${Math.max(0, h - 2)} z" fill="var(--series-${m.side === "w" ? 1 : 2})" opacity="${dim ? 0.3 : 1}"/>`;
      if (cfg.clipAt && v > cfg.yMax) svg += `<text x="${x(m.ply)}" y="${M.t + 8}" text-anchor="middle" font-size="9" fill="var(--text-secondary)">▲</text>`;
    }
  }
  svg += `<line class="cur" x1="0" x2="0" y1="${M.t}" y2="${H - M.b}" stroke="var(--accent)" stroke-width="1.5" style="display:none"/>`;
  svg += `<line class="hover" x1="0" x2="0" y1="${M.t}" y2="${H - M.b}" stroke="var(--text-secondary)" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke" style="display:none"/>`;
  svg += `<rect x="${M.l}" y="0" width="${W - M.l - M.r}" height="${H}" fill="transparent" style="cursor:crosshair"/></svg><div class="tip"></div>`;
  el.innerHTML = svg;
  const svgEl = $("svg", el), tip = $(".tip", el), hover = $("line.hover", el);
  const plyAt = (ev) => {
    const r = svgEl.getBoundingClientRect();
    const px = ((ev.clientX - r.left) / r.width) * W;
    const p = Math.round(((px - M.l) / (W - M.l - M.r)) * maxPly + 0.5);
    return moves.reduce((best, m) => (Math.abs(m.ply - p) < Math.abs(best.ply - p) ? m : best), moves[0]);
  };
  svgEl.addEventListener("mousemove", (ev) => {
    const m = plyAt(ev);
    if (!m) return;
    hover.setAttribute("x1", x(m.ply)); hover.setAttribute("x2", x(m.ply)); hover.style.display = "";
    tip.innerHTML = cfg.tip(m);
    tip.style.display = "block";
    const r = el.getBoundingClientRect(), left = ev.clientX - r.left;
    tip.style.left = Math.min(left + 12, r.width - tip.offsetWidth - 4) + "px";
    tip.style.top = "4px";
  });
  svgEl.addEventListener("mouseleave", () => { tip.style.display = "none"; hover.style.display = "none"; });
  svgEl.addEventListener("click", (ev) => { const m = plyAt(ev); if (m) cfg.onPick(m.ply); });
  const curLine = $("line.cur", el);
  const handle = {
    setCur(ply) {
      const on = moves.some((m) => m.ply === ply);
      curLine.style.display = on ? "" : "none";
      if (on) { curLine.setAttribute("x1", x(ply)); curLine.setAttribute("x2", x(ply)); }
    },
  };
  handle.setCur(cfg.cur);
  return handle;
}

// ------------------------------------------------------------------ engine match
const BOOK_PLIES = 10, HOT_STREAK = 5;
function engineStats(moves, upto = Infinity) {
  const out = {};
  for (const s of ["w", "b"]) {
    let known = 0, match = 0, cur = 0, longest = 0;
    for (const m of moves) {
      if (m.side !== s || m.ply <= BOOK_PLIES || m.ply > upto || m.engine_match == null) continue;
      known++;
      if (m.engine_match) { match++; cur++; longest = Math.max(longest, cur); } else cur = 0;
    }
    out[s] = { known, match, streak: cur, longest };
  }
  return out;
}
function streakBadge(st) {
  if (!st || !st.known) return "";
  const hot = st.streak >= HOT_STREAK;
  return `<span class="streak ${hot ? "hot" : ""}" title="After the opening: ${st.match} of ${st.known} moves were the engine's top choice; longest run ${st.longest}">` +
    `⚡ ${st.match}/${st.known}${st.streak >= 2 ? ` · ${st.streak} in a row` : ""}</span>`;
}

// ------------------------------------------------------------------ game
const TAG_TXT = { best: "best move", hard: "balanced position", critical: "sharp (opponent's move swung it)", instant: "instant (<1 s)",
  mistake: "mistake", blunder: "blunder", book: "opening book", engine: "engine's top move" };
function moveTip(m) {
  const mv = `${Math.ceil(m.ply / 2)}${m.side === "w" ? "." : "…"} ${esc(m.san)}`;
  const cp = cpOf(m);
  return `<b>${mv}</b> <span class="side-dot ${m.side}"></span>${m.side === "w" ? "White" : "Black"}<br>` +
    (cp != null ? `eval ${evalText(m)} · White win ${winPct(cp).toFixed(0)}%<br>` : m.pending ? "eval pending…<br>" : "") +
    (m.accuracy != null ? `accuracy ${fmt(m.accuracy)} · loss ${fmt(m.cp_loss, 0)} cp<br>` : "") +
    (m.think_s != null ? `thought ${fmt(m.think_s)} s · clock ${clock(m.clock_s)}<br>` : "") +
    (m.engine_match === true ? `<span class="engtxt">⚡ the engine's top move</span><br>`
      : m.engine_match === false && (m.engine_best_san || m.engine_best) ? `engine preferred <b>${esc(m.engine_best_san || m.engine_best)}</b><br>` : "") +
    ((m.tags || []).length ? m.tags.map((t) => TAG_TXT[t] || t).join(" · ") : "") +
    (m.suspicious ? `<br><span class="flagtxt">◆ best move in a hard spot</span>` : "");
}

async function gameView(view, gid, sideParam, puzzleParam) {
  let g = await api(`/api/game/${gid}`);
  THRESHOLD = (g.live && g.live.alert_threshold) || THRESHOLD;
  const state = {
    ply: g.moves.length ? g.moves[g.moves.length - 1].ply : 0,
    side: sideParam || (g.flagged_sides && g.flagged_sides[0]) || "w",
    flip: false, follow: true, arrow: localStorage.getItem("cw-arrow") !== "off", puzzle: null,
  };
  state.flip = state.side === "b";
  const isLive = g.source === "live";
  let chartHandles = [];

  view.innerHTML = `
    <p class="small"><a href="javascript:history.back()">‹ Back</a></p>
    <div id="g-head"></div>
    <div class="game-grid" style="margin-top:12px">
      <div class="card play">
        <div class="play-row">
          <div class="board-col">
            <div class="players" id="p-top"></div>
            <div class="board-wrap"><div id="p-eval" class="evalslot"></div><div class="board-box" id="p-board"></div></div>
            <div class="players" id="p-bot"></div>
          </div>
          <div class="side-col">
            <div class="notation" id="p-moves" tabindex="-1"></div>
            <div class="move-detail small" id="p-detail"></div>
            <div class="puzzle" id="p-puzzle"></div>
            <div class="nav-btns">
              <button data-n="first" title="Start (Home)">⏮</button><button data-n="prev" title="Previous (←)">◀</button>
              <button data-n="next" title="Next (→)">▶</button><button data-n="last" title="Latest (End)">⏭</button>
              <button data-n="flip" title="Flip board">⇅</button>
            </div>
          </div>
        </div>
        <div class="tools">
          <button id="p-puzzle-btn" class="primary">🧩 Find the move</button>
          <button id="p-engine" hidden>⚙ Run Stockfish on this game</button>
          <label id="p-arrow-l" class="small"><input type="checkbox" id="p-arrow"> engine arrow</label>
        </div>
        <div class="legend" style="margin-top:8px"><span><i class="dia"></i>best move in a hard spot</span><span><u class="eng-u">underlined</u> = engine's top move</span><span>?? blunder</span>${isLive ? "<span>grey italic = eval pending</span>" : ""}</div>
      </div>
      <div class="card" id="g-why"></div>
    </div>
    <div class="card" style="margin-top:16px" id="g-charts"></div>`;
  $$(".play button[data-n]", view).forEach((b) => b.addEventListener("click", (e) => { e.currentTarget.blur(); nav(b.dataset.n); }));
  $("#p-arrow").checked = state.arrow;
  $("#p-arrow").addEventListener("change", (e) => { state.arrow = e.target.checked; localStorage.setItem("cw-arrow", state.arrow ? "on" : "off"); position(); });
  $("#p-engine").addEventListener("click", () => runEngine());
  $("#p-puzzle-btn").addEventListener("click", (e) => { e.currentTarget.blur(); startPuzzle(); });
  $("#p-board").addEventListener("click", (ev) => boardClick(ev));

  const lastPly = () => (g.moves.length ? g.moves[g.moves.length - 1].ply : 0);
  function head() {
    const m = g.meta;
    const res = m.result ? ` · result ${esc(m.result)}` : "";
    const live = isLive ? (m.ended ? `<span class="badge">finished</span>` : `<span class="badge good"><span class="pulse"></span>live</span>`) : `<span class="badge">batch · ${esc(m.month || "")}</span>`;
    $("#g-head").innerHTML = `<div class="row wrap" style="align-items:center;gap:10px">
      <h1><span class="side-dot w"></span>${esc(m.white)} <span class="muted">(${m.white_elo ?? "?"})</span> – <span class="side-dot b"></span>${esc(m.black)} <span class="muted">(${m.black_elo ?? "?"})</span></h1>
      ${live}<span class="muted">${esc(m.speed || "")}${m.base_s != null ? ` ${m.base_s / 60}+${m.inc_s ?? 0}` : ""}${res}${m.termination ? ` · ${esc(m.termination)}` : ""}${m.utc_ts ? ` · ${esc(m.utc_ts.slice(0, 16).replace("T", " "))} UTC` : ""}${m.eval_source ? ` · evals: ${esc(m.eval_source)}` : ""}</span>
      <a href="${esc(m.url)}" target="_blank" rel="noopener">Open on Lichess ↗</a></div>`;
  }

  function liveRisk(s) {
    if (!isLive) return "";
    const sc = g.live.scores[s];
    return sc && sc.risk != null ? riskBadge(sc.risk, "live ") : "";
  }

  // notation: rebuilt only when the move list changes; its scroll position is kept
  function notation() {
    const box = $("#p-moves");
    const keep = box.scrollTop;
    const rows = [];
    for (let i = 0; i < g.moves.length; i += 1) {
      const x = g.moves[i];
      if (x.side === "w" || i === 0) rows.push({ n: Math.ceil(x.ply / 2), w: x.side === "w" ? x : null, b: x.side === "b" ? x : null });
      else rows[rows.length - 1].b = x;
    }
    const cell = (x) => (x ? `<span class="mv ${x.engine_match ? "eng" : ""} ${x.suspicious ? "sus" : ""} ${(x.tags || []).includes("blunder") ? "bl" : ""} ${x.pending ? "pend" : ""}" data-ply="${x.ply}" title="${(x.tags || []).map((t) => TAG_TXT[t] || t).join(", ")}">${esc(x.san)}</span>` : "<span></span>");
    box.innerHTML = rows.length ? rows.map((r) => `<div class="nrow"><span class="n">${r.n}.</span>${cell(r.w)}${cell(r.b)}</div>`).join("")
      : `<div class="empty small">No moves yet</div>`;
    box.scrollTop = keep;
    $$(".mv", box).forEach((s) => s.addEventListener("click", () => goto(+s.dataset.ply)));
  }

  // scroll only the notation box, never the page
  function keepVisible(box, el) {
    const c = box.getBoundingClientRect(), e = el.getBoundingClientRect();
    if (e.top < c.top) box.scrollTop -= c.top - e.top + 6;
    else if (e.bottom > c.bottom) box.scrollTop += e.bottom - c.bottom + 6;
  }

  function position() {
    if (state.puzzle) return renderPuzzle();
    const m = g.moves.find((x) => x.ply === state.ply);
    const fen = m ? m.fen : g.start_fen;
    const lastEval = [...g.moves].reverse().find((x) => x.ply <= state.ply && cpOf(x) != null);
    const clocks = { w: null, b: null };
    for (const x of g.moves) if (x.ply <= state.ply && x.clock_s != null) clocks[x.side] = x.clock_s;
    const toMove = m ? (m.side === "w" ? "b" : "w") : "w";
    const est = engineStats(g.moves, state.ply);
    const pl = (s) => `<span><span class="side-dot ${s}"></span><b>${esc(g.sides[s].player)}</b> <span class="muted">${g.sides[s].elo ?? ""}</span> ${liveRisk(s)} ${streakBadge(est[s])}</span><span class="clock ${s === toMove ? "on" : ""}">${clock(clocks[s])}</span>`;
    $(state.flip ? "#p-bot" : "#p-top").innerHTML = pl("b");
    $(state.flip ? "#p-top" : "#p-bot").innerHTML = pl("w");
    $("#p-eval").innerHTML = evalBar(cpOf(lastEval), state.flip);
    const suggestion = state.arrow ? (m ? m.best_after : g.moves[0] && g.moves[0].engine_best) : null;
    $("#p-board").innerHTML = boardSvg(fen, { lastUci: m && m.uci, flip: state.flip, arrows: suggestion ? [{ uci: suggestion, color: ARROW.engine }] : [] });
    $("#p-detail").innerHTML = m ? moveTip(m) : `<span class="muted">Starting position. Use ◀ ▶ or the arrow keys.</span>`;
    const box = $("#p-moves");
    $$(".mv.cur", box).forEach((x) => x.classList.remove("cur"));
    const cur = $(`.mv[data-ply="${state.ply}"]`, box);
    if (cur) { cur.classList.add("cur"); keepVisible(box, cur); } else if (!state.ply) box.scrollTop = 0;
    chartHandles.forEach((h) => h.setCur(state.ply));
  }

  function why() {
    const s = state.side, sd = g.sides[s], other = s === "w" ? "b" : "w";
    const q = g.queue[sd.player];
    const dec = g.decisions[sd.player] || {};
    const sm = sd.summary;
    const ex = sd.explain || [];
    const best = ex.find((r) => r.feature === "pct_best");
    const flagged = (g.flagged_sides || []).includes(s);
    const flagRows = ex.filter((r) => r.flag);
    let sentence = sm.moves ? `After the opening, <b>${sm.best} of ${sm.moves}</b> moves were within 10 centipawns of Stockfish's choice (${pct(sm.best / sm.moves)}${best && best.peer_mean != null ? `; similar players average ${pct(best.peer_mean)}` : ""}).
       In the <b>${sm.hard}</b> hard positions (balanced, or sharp after the opponent's move), <b>${sm.hard_best}</b> were best moves. ${sm.mistakes} mistakes, ${sm.blunders} blunders.` : "No evaluated moves after the opening yet.";
    if (sm.instant && sm.moves) sentence += ` ${sm.instant} ${sm.instant === 1 ? "move was" : "moves were"} played in under a second.`;
    const sc = isLive ? g.live.scores[s] : null;
    $("#g-why").innerHTML = `
      <div class="tabs">${["w", "b"].map((x) => `<button data-side="${x}" class="${x === s ? "on" : ""}"><span class="side-dot ${x}"></span>${esc(g.sides[x].player)}${(g.flagged_sides || []).includes(x) ? " ⚑" : ""}</button>`).join("")}</div>
      <div class="why-head">
        <h2 style="margin:0">Why ${esc(sd.player)} ${flagged ? "was flagged" : "is on screen"}</h2>
        ${sc && sc.risk != null ? `${riskBadge(sc.risk, "live risk ")}<span class="muted small">at move ${Math.ceil(sc.ply / 2)} · ${esc(sc.model_version || "")}</span>` : ""}
        ${q ? `${riskBadge(q.risk_score, "player risk ")}<span class="muted small">${esc(q.speed)} ${esc(q.month)} · rank ${q.rank} · ${q.n_games} games</span>` : ""}
        ${q ? labelBadge(q.label, q.disabled) : ""}
        <a class="small" href="#/player/${encodeURIComponent(sd.player)}">player page ›</a>
      </div>
      ${q && q.reasons && q.reasons.length ? `<div style="margin-top:6px"><span class="muted small">Across the month: </span>${q.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>` : ""}
      ${sc && sc.reasons && sc.reasons.length ? `<div style="margin-top:4px"><span class="muted small">Live model: </span>${sc.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>` : ""}
      <p class="sentence">${sentence}</p>
      ${flagRows.length ? `<p class="small"><span class="flagtxt">▲ stands out in this game:</span> ${flagRows.map((r) => esc(r.label)).join(", ")}</p>` : `<p class="small muted">No single feature of this game is 1.5σ beyond similar players.</p>`}
      <h3>This game vs players of the same rating and time control</h3>
      <table class="t feat"><thead><tr><th>Feature</th><th class="num">This game</th><th class="num">Peers</th><th>Difference</th></tr></thead><tbody>
      ${ex.map((r) => `<tr class="${r.context ? "ctx" : ""}"><td>${esc(r.label)}</td>
        <td class="num">${r.percent ? pct(r.value) : fmt(r.value, r.feature.startsWith("think") ? 2 : 1)}</td>
        <td class="num">${r.peer_mean == null ? "–" : r.percent ? pct(r.peer_mean) : fmt(r.peer_mean, r.feature.startsWith("think") ? 2 : 1)}</td>
        <td class="zcell">${r.z != null ? zBar(r.z) + (r.flag ? ' <span class="flagtxt">▲</span>' : "") : '<span class="muted small">context</span>'}</td></tr>`).join("")}
      </tbody></table>
      ${Z_LEGEND}
      <p class="muted small">One game is weak evidence on its own; the player's month (player page) weighs more. The opponent, ${esc(g.sides[other].player)}, is on the other tab.</p>
      ${decisionPanel(sd.player, dec.decision, dec.note, gid)}`;
    $$("button[data-side]", $("#g-why")).forEach((b) => b.addEventListener("click", () => {
      state.side = b.dataset.side; state.flip = state.side === "b";
      why(); charts(); position();
    }));
  }

  function charts() {
    const ms = g.moves;
    const box = $("#g-charts");
    if (!ms.length) { box.innerHTML = `<div class="empty">No moves yet.</div>`; chartHandles = []; return; }
    const tableOpen = !!(box.querySelector("details") || {}).open;
    const thinks = ms.map((m) => m.think_s).filter((v) => v != null).sort((a, b) => a - b);
    const p95 = thinks.length ? thinks[Math.floor(thinks.length * 0.95)] : 10;
    const tMax = Math.max(2, Math.ceil(Math.min(thinks[thinks.length - 1] || 10, p95 * 2)));
    const sideName = (x) => esc(g.sides[x].player);
    box.innerHTML = `
      <div class="chart-title"><b>White's win chance by move</b><div class="legend"><span><i class="dia"></i>${sideName(state.side)}: best move in a hard spot</span><span>blue line = current move</span></div></div>
      <div class="chart" id="c-win"></div>
      <div class="chart-title"><b>Accuracy of each move</b><div class="legend"><span><i style="background:var(--series-1)"></i>${sideName("w")} (White)</span><span><i style="background:var(--series-2)"></i>${sideName("b")} (Black)</span><span>faded = the other side</span></div></div>
      <div class="chart" id="c-acc"></div>
      <div class="chart-title"><b>Time spent on each move (seconds)</b><div class="legend"><span><i style="background:var(--series-1)"></i>White</span><span><i style="background:var(--series-2)"></i>Black</span><span>▲ = longer than the scale</span></div></div>
      <div class="chart" id="c-think"></div>
      <details class="tbl" ${tableOpen ? "open" : ""}><summary>Move table (all numbers)</summary><div class="scroll"><table class="t small">
        <thead><tr><th class="num">Move</th><th>Side</th><th>SAN</th><th class="num">Eval</th><th class="num">Accuracy</th><th class="num">Loss (cp)</th><th class="num">Think (s)</th><th class="num">Clock</th><th>Tags</th></tr></thead>
        <tbody>${ms.map((m) => `<tr class="click" data-ply="${m.ply}"><td class="num">${Math.ceil(m.ply / 2)}</td><td><span class="side-dot ${m.side}"></span></td><td>${esc(m.san)}</td><td class="num">${evalText(m)}</td><td class="num">${fmt(m.accuracy)}</td><td class="num">${fmt(m.cp_loss, 0)}</td><td class="num">${fmt(m.think_s)}</td><td class="num">${clock(m.clock_s)}</td><td>${(m.tags || []).map((t) => TAG_TXT[t] || t).join(", ")}${m.suspicious ? ' <span class="flagtxt">◆</span>' : ""}</td></tr>`).join("")}</tbody></table></div></details>`;
    const common = { moves: ms, cur: state.ply, side: state.side, onPick: goto, tip: moveTip };
    chartHandles = [
      plyChart($("#c-win"), { ...common, kind: "line", height: 170, yMax: 100, yMin: 0, yTicks: [0, 25, 50, 75, 100], yFmt: (t) => t + "%", mid: 50,
        value: (m) => { const cp = cpOf(m); return cp == null ? null : winPct(cp); } }),
      plyChart($("#c-acc"), { ...common, kind: "bar", height: 120, yMax: 100, yMin: 0, yTicks: [0, 50, 100], value: (m) => m.accuracy }),
      plyChart($("#c-think"), { ...common, kind: "bar", height: 110, yMax: tMax, yMin: 0, yTicks: [0, Math.round(tMax / 2), tMax], clipAt: true, value: (m) => m.think_s }),
    ];
    $$("tr[data-ply]", box).forEach((tr) => tr.addEventListener("click", () => goto(+tr.dataset.ply)));
  }

  function goto(p) {
    state.ply = p;
    state.follow = p === lastPly();
    position();
  }
  function nav(n) {
    const plies = g.moves.map((m) => m.ply);
    const i = plies.indexOf(state.ply);
    if (n === "flip") { state.flip = !state.flip; position(); return; }
    if (n === "first") goto(0);
    else if (n === "last") goto(lastPly());
    else if (n === "prev") goto(i > 0 ? plies[i - 1] : 0);
    else if (n === "next") goto(i < 0 ? plies[0] ?? 0 : plies[Math.min(plies.length - 1, i + 1)]);
  }
  // ---------------------------------------------------------- engine pass for stored games
  function toolsState() {
    const has = g.moves.some((m) => m.engine_best != null);
    const btn = $("#p-engine");
    btn.hidden = has || isLive || !g.moves.length;
    $("#p-arrow-l").hidden = !has;
  }
  async function runEngine() {
    const btn = $("#p-engine");
    btn.disabled = true;
    btn.textContent = "Stockfish is thinking…";
    try {
      await post(`/api/game/${gid}/engine`, {});
      g = await api(`/api/game/${gid}`);
      notation(); why(); charts(); position(); toolsState();
      toast("Engine moves added: arrows, ⚡ streaks and engine marks are on");
    } catch (e) { toast("Engine pass failed: " + e.message); }
    btn.disabled = false;
    btn.textContent = "⚙ Run Stockfish on this game";
  }

  // ---------------------------------------------------------- puzzle: find the suspect's move
  async function startPuzzle() {
    try {
      const d = await api(`/api/game/${gid}/puzzles?side=${state.side}`);
      if (!d.puzzles.length) { toast(`No hard positions to quiz for ${d.player} in this game`); return; }
      state.puzzle = { items: d.puzzles, i: 0, results: [], sel: null, grade: null, busy: false, player: d.player };
      $(".side-col").classList.add("puzzling");
      renderPuzzle();
    } catch (e) { toast("Could not start: " + e.message); }
  }
  function exitPuzzle() {
    state.puzzle = null;
    $(".side-col").classList.remove("puzzling");
    position();
  }
  function puzzlePlayers(it, flip) {
    const pl = (s) => `<span><span class="side-dot ${s}"></span><b>${esc(g.sides[s].player)}</b> <span class="muted">${g.sides[s].elo ?? ""}</span></span>${s === it.to_move ? '<span class="clock on">to move</span>' : "<span></span>"}`;
    $(flip ? "#p-bot" : "#p-top").innerHTML = pl("b");
    $(flip ? "#p-top" : "#p-bot").innerHTML = pl("w");
  }
  function renderPuzzle() {
    const P = state.puzzle;
    const box = $("#p-puzzle");
    if (P.i >= P.items.length) return puzzleSummary();
    const it = P.items[P.i];
    const played = g.moves.find((m) => m.ply === it.ply);
    const prev = g.moves.filter((m) => m.ply < it.ply).pop();
    const flip = it.to_move === "b";
    const targets = P.sel && !P.grade ? it.legal.filter((u) => u.startsWith(P.sel)).map((u) => u.slice(2, 4)) : [];
    const arrows = P.grade ? [...(P.grade.found || !P.lastUci ? [] : [{ uci: P.lastUci, color: ARROW.wrong }]), { uci: played.uci, color: ARROW.played }] : [];
    puzzlePlayers(it, flip);
    $("#p-eval").innerHTML = evalBar(null, flip);
    $("#p-board").innerHTML = boardSvg(it.fen, { flip, lastUci: prev && prev.uci, selected: P.sel, targets, arrows });
    $("#p-board").classList.toggle("clickable", !P.grade);
    const who = it.to_move === "w" ? "White" : "Black";
    let body;
    if (P.busy) body = `<p class="muted">Checking with Stockfish…</p>`;
    else if (!P.grade) {
      body = `<p><b>${who} to move.</b> Find the move <b>${esc(P.player)}</b> played here (move ${Math.ceil(it.ply / 2)}).</p>
        <p class="muted small">Click a piece, then its square. The last move is highlighted.</p>
        <button data-pz="reveal" class="small">Show me</button>`;
    } else {
      const G = P.grade;
      const res = G.gaveUp ? `<p><b>${esc(P.player)}</b> played <b>${esc(G.played.san)}</b> <span class="muted">(${G.played.text})</span>.</p>`
        : G.found ? `<p class="ok">✓ Correct: <b>${esc(G.played.san)}</b> <span class="muted">(${G.played.text})</span></p>`
          : `<p class="bad">✗ You played <b>${esc(G.user.san)}</b> <span class="muted">(${G.user.text})</span></p><p><b>${esc(P.player)}</b> played <b>${esc(G.played.san)}</b> <span class="muted">(${G.played.text})</span>.</p>`;
      body = `${res}
        <div class="pz-badges">${G.played_is_best ? '<span class="badge serious">⚡ Stockfish\'s top choice</span>' : ""}
        ${G.only_move && G.played_is_best ? '<span class="badge critical">🎯 only good move</span>' : ""}</div>
        ${G.only_move && G.played_is_best ? `<p class="small muted">Every other move is at least 1.5 pawns worse, out of ${G.legal_count} legal moves.</p>` : ""}
        <div class="small"><b>Stockfish's top moves</b>${G.best.map((b, k) => `<div class="pz-line"><span>${k + 1}. ${esc(b.san)}</span><span class="muted">${b.text}</span></div>`).join("")}</div>
        <div class="legend"><span><i style="background:${ARROW.played}"></i>played</span>${!G.found && P.lastUci ? `<span><i style="background:${ARROW.wrong}"></i>your move</span>` : ""}</div>
        <button data-pz="next" class="primary">${P.i + 1 < P.items.length ? "Next position ▶" : "See the result"}</button>`;
    }
    box.innerHTML = `<div class="pz-head"><b>🧩 Find the move</b><span class="muted small">${P.i + 1} / ${P.items.length}</span></div>
      <div class="pz-dots">${P.items.map((_, k) => `<i class="${k < P.results.length ? (P.results[k].found ? "ok" : "bad") : k === P.i ? "cur" : ""}"></i>`).join("")}</div>
      ${body}<button data-pz="exit" class="small pz-exit">Back to the game</button>`;
    $$("[data-pz]", box).forEach((b) => b.addEventListener("click", () => puzzleAction(b.dataset.pz)));
  }
  function puzzleSummary() {
    const P = state.puzzle;
    const found = P.results.filter((r) => r.found).length;
    const eng = P.results.filter((r) => r.engine).length;
    const only = P.results.filter((r) => r.only).length;
    $("#p-puzzle").innerHTML = `<div class="pz-head"><b>🧩 Result</b></div>
      <p class="big">${found} / ${P.items.length}</p>
      <p>You found <b>${found}</b> of the ${P.items.length} moves. <b>${esc(P.player)}</b> found all of them${eng ? `; <b>${eng}</b> were Stockfish's top choice` : ""}${only ? ` and <b>${only}</b> were the only good move` : ""}.</p>
      <p class="small muted">Finding hard "only moves" again and again, quickly, is one of the patterns that makes a reviewer look closer.</p>
      <div class="row" style="gap:6px"><button data-pz="again" class="primary">Try again</button><button data-pz="exit">Back to the game</button></div>`;
    $$("[data-pz]", $("#p-puzzle")).forEach((b) => b.addEventListener("click", () => puzzleAction(b.dataset.pz)));
  }
  async function puzzleAction(a) {
    const P = state.puzzle;
    if (a === "exit") return exitPuzzle();
    if (a === "again") { Object.assign(P, { i: 0, results: [], sel: null, grade: null }); return renderPuzzle(); }
    if (a === "next") { P.i += 1; P.sel = null; P.grade = null; P.lastUci = null; return renderPuzzle(); }
    if (a === "reveal") return submitPuzzle(null);
  }
  async function submitPuzzle(uci) {
    const P = state.puzzle, it = P.items[P.i];
    const played = g.moves.find((m) => m.ply === it.ply);
    P.busy = true; P.lastUci = uci; P.sel = null;
    renderPuzzle();
    try {
      const G = await post("/api/puzzle/grade", { fen: it.fen, uci: uci || played.uci, played: played.uci });
      if (!uci) { G.found = false; G.gaveUp = true; }
      P.grade = G;
      P.results.push({ found: G.found, engine: G.played_is_best, only: G.only_move && G.played_is_best });
    } catch (e) { toast("Stockfish check failed: " + e.message); }
    P.busy = false;
    renderPuzzle();
  }
  function boardClick(ev) {
    const P = state.puzzle;
    if (!P || P.grade || P.busy || P.i >= P.items.length) return;
    const it = P.items[P.i];
    const sq = squareAt($("#p-board svg"), ev, it.to_move === "b");
    if (!sq) return;
    if (P.sel) {
      const cands = it.legal.filter((u) => u.startsWith(P.sel + sq));
      if (cands.length) return submitPuzzle(cands.find((u) => u.length === 4 || u.endsWith("q")) || cands[0]);
    }
    P.sel = it.legal.some((u) => u.startsWith(sq)) ? sq : null;
    renderPuzzle();
  }

  const keys = (e) => {
    if (e.target.matches("textarea,input,select") || state.puzzle) return;
    const k = { ArrowLeft: "prev", ArrowRight: "next", Home: "first", End: "last", ArrowUp: "first", ArrowDown: "last" }[e.key];
    if (k) { e.preventDefault(); nav(k); }
  };
  document.addEventListener("keydown", keys);
  cleanup.push(() => document.removeEventListener("keydown", keys));
  head(); notation(); why(); charts(); position(); toolsState();
  if (puzzleParam) startPuzzle();
  const resize = () => charts() || position();
  let rt = null;
  const onResize = () => { clearTimeout(rt); rt = setTimeout(resize, 150); };
  window.addEventListener("resize", onResize);
  cleanup.push(() => window.removeEventListener("resize", onResize));

  if (isLive && !g.meta.ended) {
    const timer = setInterval(async () => {
      try {
        const n = await api(`/api/game/${gid}`);
        const changed = JSON.stringify(n.moves) !== JSON.stringify(g.moves);
        const follow = state.follow;
        g = n;
        if (follow) state.ply = lastPly();
        head();
        if (changed) { notation(); charts(); toolsState(); }
        if (!state.puzzle) position();
        if (!$("#g-why textarea:focus")) why();
        if (g.meta.ended) clearInterval(timer);
      } catch (_) { /* keep trying */ }
    }, 2000);
    cleanup.push(() => clearInterval(timer));
  }
}

// ------------------------------------------------------------------ investigate any player
const STAGE_TXT = { queued: "Waiting for the previous investigation…", profile: "Reading the Lichess profile…",
  games: "Downloading recent games from Lichess…", engine: "Stockfish is analysing every move…", scoring: "Scoring with the model…" };

async function investigateView(view, name) {
  view.innerHTML = `
    <h1>Investigate a player</h1>
    <p class="muted">Any Lichess account: the app downloads their recent rated games, runs Stockfish on every move, and scores them with the same features and model as the rest of the pipeline.</p>
    <form id="inv-form" class="filters">
      <input type="text" id="inv-name" placeholder="Lichess username or profile link" value="${esc(name || "")}" style="min-width:280px">
      <select id="inv-games">${[10, 20, 40, 60].map((n) => `<option value="${n}" ${n === 20 ? "selected" : ""}>last ${n} games</option>`).join("")}</select>
      <button class="primary">Investigate</button>
      <span class="muted small">About 1–2 minutes for 20 games.</span>
    </form>
    <div id="inv-body"></div>
    <h3>Recent investigations</h3>
    <div class="card" style="padding:0"><table class="t" id="inv-recent"><tbody><tr><td class="empty">Loading…</td></tr></tbody></table></div>`;
  $("#inv-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const player = $("#inv-name").value.trim();
    if (!player) return;
    try {
      const r = await post("/api/investigate", { player, games: +$("#inv-games").value });
      if (location.hash === `#/investigate/${r.player}`) route();
      else location.hash = `#/investigate/${r.player}`;
    } catch (err) { toast(err.message); }
  });
  recent();
  if (!name) return;

  let timer = null;
  async function load() {
    let d;
    try { d = await api(`/api/investigate/${encodeURIComponent(name)}`); }
    catch (_) { $("#inv-body").innerHTML = `<div class="card empty">No investigation for ${esc(name)} yet: press Investigate.</div>`; return; }
    if (d.status === "queued" || d.status === "running") {
      const p = d.progress || {};
      const frac = p.total ? p.positions / p.total : 0;
      $("#inv-body").innerHTML = `<div class="card"><h2>${esc(d.profile?.username || name)}</h2>
        <p>${STAGE_TXT[d.stage || d.status] || "Working…"}</p>
        <div class="progress"><i style="width:${(100 * frac).toFixed(0)}%"></i></div>
        <p class="muted small">${p.total ? `${p.positions} of ${p.total} positions · ${p.games || 0} of ${p.n_games} games done` : ""}</p></div>`;
      timer = setTimeout(load, 1200);
      return;
    }
    if (d.status === "error") {
      $("#inv-body").innerHTML = `<div class="card empty">Investigation of ${esc(name)} failed: ${esc(d.error || "unknown error")}</div>`;
      return;
    }
    renderResult(d);
    recent();
  }
  cleanup.push(() => clearTimeout(timer));
  load();

  function renderResult(d) {
    const pr = d.profile || {};
    const label = pr.tos_violation ? 1 : pr.disabled ? null : 0;
    const ageDays = pr.created_at ? Math.floor((Date.now() - Date.parse(pr.created_at)) / 86400000) : null;
    const top = (d.speeds || [])[0];
    $("#inv-body").innerHTML = `
      <div class="card" style="margin-top:8px">
        <div class="row wrap" style="align-items:center;gap:12px">
          <h2 style="margin:0">${pr.title ? `<span class="badge">${esc(pr.title)}</span> ` : ""}${esc(pr.username || name)}</h2>
          ${labelBadge(label, pr.disabled)}
          <a class="small" href="https://lichess.org/@/${encodeURIComponent(name)}" target="_blank" rel="noopener">Lichess profile ↗</a>
          <span class="muted small">${ageDays != null ? `account ${ageDays} days old · ` : ""}${Object.entries(pr.ratings || {}).filter(([, v]) => v).map(([k, v]) => `${k} ${v}`).join(" · ")}</span>
          <span class="muted small">checked ${esc(String(d.finished_at || "").slice(0, 16).replace("T", " "))} UTC in ${d.elapsed_s ?? "?"} s · ${esc(d.model_version || "")}</span>
        </div>
        ${top ? `<p class="sentence">${verdict(top, d.threshold)}</p>` : ""}
      </div>
      ${(d.speeds || []).map((sp) => `
      <div class="card" style="margin-top:12px">
        <div class="why-head"><h2>${esc(sp.speed)}</h2><span class="big">${(sp.risk_score * 100).toFixed(0)}%</span>
          ${sp.above ? `<span class="badge critical">⚠ above the alert threshold (${(d.threshold * 100).toFixed(0)}%)</span>` : `<span class="badge">below the alert threshold (${(d.threshold * 100).toFixed(0)}%)</span>`}
          <span class="muted">${sp.n_games} games (${sp.n_eval_games} with evals) · rating band ${sp.band ?? "?"}</span></div>
        <div>${(sp.reasons || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("") || '<span class="muted small">no single feature stands out</span>'}</div>
        <table class="t feat" style="margin-top:8px;max-width:620px"><tbody>${Object.keys(ZFEATS).filter((k) => sp.z && sp.z[k] != null).sort((a, b) => sp.z[b] * ZDIR[b] - sp.z[a] * ZDIR[a])
          .map((k) => `<tr><td>${ZFEATS[k]}</td><td class="zcell">${zBar(sp.z[k] * ZDIR[k])}</td></tr>`).join("")}</tbody></table>
        ${Z_LEGEND}
      </div>`).join("")}
      <div class="card" style="margin-top:12px;padding:0">
        <table class="t"><thead><tr><th>Date</th><th>Time control</th><th>Colour</th><th>Opponent</th><th>Result</th>
          <th class="num">Accuracy</th><th class="num">Best moves</th><th class="num">ACPL</th><th class="num">Engine match</th><th class="num">Longest run</th><th class="num">◆</th></tr></thead><tbody>
        ${(d.games || []).map((x) => `<tr class="click" data-g="${x.game_id}" data-s="${x.side}">
          <td>${esc((x.utc_ts || "").slice(0, 16).replace("T", " "))}</td><td>${esc(x.speed)}</td>
          <td><span class="side-dot ${x.side}"></span>${x.side === "w" ? "White" : "Black"}</td>
          <td>${esc(x.opponent)} <span class="muted">${x.opp_elo ?? ""}</span></td>
          <td>${x.score === 1 ? "won" : x.score === 0 ? "lost" : x.score === 0.5 ? "draw" : "–"}</td>
          <td class="num">${fmt(x.acc_mean)}</td><td class="num">${pct(x.pct_best)}</td><td class="num">${fmt(x.acpl, 0)}</td>
          <td class="num">${x.engine_known ? `${x.engine}/${x.engine_known} (${pct(x.engine / x.engine_known)})` : "–"}</td>
          <td class="num">${x.engine_streak >= HOT_STREAK ? `<span class="streak hot">⚡ ${x.engine_streak}</span>` : x.engine_streak ?? "–"}</td>
          <td class="num">${x.suspicious || ""}</td></tr>`).join("")}
        </tbody></table></div>
      <p class="muted small">Engine match = the move was Stockfish's top choice at ${"10k"} nodes (after the first 5 moves each). ◆ = best moves in hard positions. Click a game to replay it, see why, or play "find the move".</p>`;
    $$("tr[data-g]", $("#inv-body")).forEach((tr) => tr.addEventListener("click", () => { location.hash = `#/game/${tr.dataset.g}?side=${tr.dataset.s}`; }));
  }
}

function verdict(sp, threshold) {
  const r = (sp.risk_score * 100).toFixed(0);
  if (sp.risk_score >= threshold) return `<b>Worth a closer look.</b> In ${esc(sp.speed)} the model puts this player at <b>${r}%</b>, above the alert threshold: their play looks more engine-like than ${sp.band ?? ""}-rated peers.`;
  if (sp.risk_score >= 0.3) return `<b>Some signals, not enough to alert.</b> ${esc(sp.speed)} risk ${r}%: check the games with long ⚡ runs.`;
  return `<b>Nothing unusual.</b> In ${esc(sp.speed)} the model puts this player at ${r}%, in line with players of the same rating.`;
}

async function recent() {
  try {
    const d = await api("/api/investigations");
    const tb = $("#inv-recent tbody");
    if (!tb) return;
    tb.innerHTML = d.rows.length ? d.rows.map((r) => {
      const top = (r.speeds || [])[0];
      return `<tr class="click" data-p="${esc(r.player)}"><td><b>${esc(r.profile?.username || r.player)}</b></td>
        <td>${r.status === "done" ? (top ? riskBadge(top.risk_score, top.speed + " ") : "–") : `<span class="muted">${esc(r.status)}</span>`}</td>
        <td>${r.profile ? labelBadge(r.profile.tos_violation ? 1 : r.profile.disabled ? null : 0, r.profile.disabled) : ""}</td>
        <td class="muted small">${esc(String(r.finished_at || r.requested_at || "").slice(0, 16).replace("T", " "))}</td></tr>`;
    }).join("") : `<tr><td class="empty">None yet.</td></tr>`;
    $$("tr[data-p]", tb).forEach((tr) => tr.addEventListener("click", () => { location.hash = `#/investigate/${tr.dataset.p}`; }));
  } catch (_) { /* keep the page */ }
}

// ------------------------------------------------------------------ live
const SEL_KEY = "cw-live-selected";
async function liveView(view) {
  let selected = JSON.parse(localStorage.getItem(SEL_KEY) || "[]");
  let arrowsOn = localStorage.getItem("cw-live-arrow") !== "off";
  let rows = [];
  const states = {};
  let es = null;
  view.innerHTML = `
    <h1>Live</h1>
    <p class="muted">Games the live pipeline follows: Lichess TV channels, watchlist players and games you ask for. Tick games to watch them side by side; boards move as Lichess sends each move, evals and risk scores follow a few seconds later.</p>
    <div class="live-grid" style="margin-top:12px">
      <div class="card">
        <h2>Follow a game</h2>
        <form id="follow" class="row" style="gap:6px"><input type="text" id="follow-id" class="grow" placeholder="Lichess game URL or id, e.g. lichess.org/abcdEFGH"><button class="primary">Follow</button></form>
        <p class="muted small" id="follow-msg">The game is added to the pipeline (up to 8 followed games at once besides TV).</p>
        <h2 style="margin-top:14px">Games <span class="muted small" id="lv-count"></span></h2>
        <div class="filters" style="margin:4px 0 8px"><label class="small"><input type="checkbox" id="lv-ended"> show finished</label>
          <label class="small"><input type="checkbox" id="lv-arrow"> engine arrows</label>
          <button class="ghost small" id="lv-top">select top 4 by risk</button><button class="ghost small" id="lv-none">clear</button></div>
        <div class="livelist"><table class="t" id="lv"><tbody><tr><td class="empty">Loading…</td></tr></tbody></table></div>
      </div>
      <div><div class="boards" id="boards"></div></div>
    </div>`;

  async function loadList() {
    try {
      const d = await api("/api/live/games");
      rows = d.rows;
      $("#status").innerHTML = d.kafka ? `<span class="pulse"></span>live feed connected` : `live feed offline (Kafka down?)`;
      drawList();
    } catch (e) { $("#lv tbody").innerHTML = `<tr><td class="empty">${esc(e.message)}</td></tr>`; }
  }
  function drawList() {
    const showEnded = $("#lv-ended").checked;
    const vis = rows.filter((r) => showEnded || !r.ended || selected.includes(r.game_id));
    $("#lv-count").textContent = `${rows.filter((r) => !r.ended).length} playing`;
    $("#lv tbody").innerHTML = vis.length ? vis.map((r) => `
      <tr><td style="width:24px"><input type="checkbox" data-sel="${r.game_id}" ${selected.includes(r.game_id) ? "checked" : ""} aria-label="watch ${esc(r.white)} – ${esc(r.black)}"></td>
      <td><a href="#/game/${r.game_id}">${esc(r.white || "?")} – ${esc(r.black || "?")}</a><br>
        <span class="muted small">${esc(r.speed || "")} · ${esc(r.source || "")} · move ${Math.ceil((r.ply || 0) / 2)}${r.ended ? " · finished" : ""}</span></td>
      <td class="num">${(r.alerted || []).length ? '<span class="badge solid-critical">⚠ alert</span><br>' : ""}${riskBadge(Math.max(r.risk_w ?? -1, r.risk_b ?? -1) < 0 ? null : Math.max(r.risk_w ?? 0, r.risk_b ?? 0))}</td></tr>`).join("")
      : `<tr><td class="empty">No live games in the last 3 hours. Is the stream profile running?</td></tr>`;
    $$("input[data-sel]", $("#lv")).forEach((c) => c.addEventListener("change", () => toggle(c.dataset.sel, c.checked)));
  }
  function save() { localStorage.setItem(SEL_KEY, JSON.stringify(selected)); }
  function toggle(id, on) {
    selected = selected.filter((x) => x !== id);
    if (on) selected.unshift(id);
    selected = selected.slice(0, 12);
    save(); connect(); drawBoards();
  }
  function connect() {
    if (es) es.close();
    es = null;
    if (!selected.length) return;
    es = new EventSource(`/api/live/stream?ids=${selected.join(",")}`);
    es.onmessage = (ev) => { const st = JSON.parse(ev.data); states[st.game_id] = st; drawBoard(st.game_id); };
  }
  function drawBoards() {
    const box = $("#boards");
    box.innerHTML = selected.length ? selected.map((id) => `<div class="mini" id="mb-${id}"><div class="empty">Waiting for ${id}…</div></div>`).join("")
      : `<div class="card empty">Tick games on the left to watch them here.</div>`;
    selected.forEach(drawBoard);
  }
  // Each card is built once; updates touch only its parts, and the board takes its size from CSS
  // (the old code measured the card and set a pixel size, which made the grid track grow each update).
  function drawBoard(id) {
    const el = document.getElementById("mb-" + id);
    const st = states[id];
    if (!el || !st) return;
    if (st.missing) { el.innerHTML = `<div class="empty">${id}: not in the live feed (yet).<br><button data-x="${id}">remove</button></div>`; el.dataset.built = ""; bindX(el); return; }
    if (!el.dataset.built) {
      el.innerHTML = `<div class="players" data-p="b"></div>
        <div class="board-wrap"><div class="evalslot"></div><div class="board-box"></div></div>
        <div class="players" data-p="w"></div>
        <div class="reason"></div>
        <div class="foot"><span class="muted"></span>
        <span><a href="#/game/${id}">details ›</a> · <a href="https://lichess.org/${id}" target="_blank" rel="noopener">Lichess ↗</a> · <a href="javascript:void 0" data-x="${id}" title="stop watching">✕</a></span></div>`;
      el.dataset.built = "1";
      bindX(el);
    }
    const cp = st.mate != null && st.mate !== 0 ? (st.mate > 0 ? 1000 : -1000) : st.eval_cp;
    const worst = (st.risk_b ?? 0) > (st.risk_w ?? 0) ? "b" : "w";
    const reasons = (worst === "w" ? st.reasons_w : st.reasons_b) || [];
    const toMove = st.fen && st.fen.split(" ")[1];
    const pl = (s) => `<span><span class="side-dot ${s}"></span><b>${esc(s === "w" ? st.white : st.black)}</b> <span class="muted">${(s === "w" ? st.white_elo : st.black_elo) ?? ""}</span> ${riskBadge(s === "w" ? st.risk_w : st.risk_b)} ${streakBadge(st.engine && st.engine[s])}</span><span class="clock ${s === toMove && !st.ended ? "on" : ""}">${clock(st.clocks && st.clocks[s])}</span>`;
    const set = (sel, html) => { const n = $(sel, el); if (n.innerHTML !== html) n.innerHTML = html; };
    el.classList.toggle("alert", (st.alerted || []).length > 0);
    set('[data-p="b"]', pl("b"));
    set('[data-p="w"]', pl("w"));
    set(".evalslot", evalBar(cp));
    const arrow = arrowsOn && st.best_after && !st.ended ? st.best_after : null;
    const key = `${st.fen}|${st.last_uci}|${arrow}`;
    if (el.dataset.pos !== key) {
      $(".board-box", el).innerHTML = boardSvg(st.fen, { lastUci: st.last_uci, arrows: arrow ? [{ uci: arrow, color: ARROW.engine }] : [] });
      el.dataset.pos = key;
    }
    // a newly evaluated move that was the engine's top choice: flash the board
    if (st.eval_ply && el.dataset.evalPly && +st.eval_ply > +el.dataset.evalPly && st.last_match === true) {
      const bb = $(".board-box", el);
      bb.classList.remove("flash");
      void bb.offsetWidth;
      bb.classList.add("flash");
      bb.dataset.label = "⚡ engine move";
    }
    if (st.eval_ply) el.dataset.evalPly = st.eval_ply;
    set(".reason", reasons.length ? `${esc(worst === "w" ? st.white : st.black)}: ${reasons.map(esc).join(" · ")}` : "");
    set(".foot > span.muted", `${esc(st.speed || "")} · move ${Math.ceil((st.ply || 0) / 2)}${st.eval_ply ? ` · eval at ${Math.ceil(st.eval_ply / 2)}` : ""}${st.ended ? ` · finished ${esc(st.result || "")}` : ""}`);
  }
  function bindX(el) { $$("[data-x]", el).forEach((a) => a.addEventListener("click", () => { toggle(a.dataset.x, false); drawList(); })); }

  $("#lv-ended").addEventListener("change", drawList);
  $("#lv-arrow").checked = arrowsOn;
  $("#lv-arrow").addEventListener("change", (e) => {
    arrowsOn = e.target.checked;
    localStorage.setItem("cw-live-arrow", arrowsOn ? "on" : "off");
    selected.forEach(drawBoard);
  });
  $("#lv-none").addEventListener("click", () => { selected = []; save(); connect(); drawBoards(); drawList(); });
  $("#lv-top").addEventListener("click", () => {
    selected = rows.filter((r) => !r.ended).slice(0, 4).map((r) => r.game_id);
    save(); connect(); drawBoards(); drawList();
  });
  $("#follow").addEventListener("submit", async (e) => {
    e.preventDefault();
    const v = $("#follow-id").value.trim();
    if (!v) return;
    try {
      const r = await post("/api/live/follow", { game: v });
      $("#follow-msg").textContent = `Asked the pipeline to follow ${r.game_id}…`;
      toggle(r.game_id, true);
      drawList();
      const t0 = Date.now();
      const poll = setInterval(async () => {
        const s = await api(`/api/live/follow/${r.game_id}`).catch(() => null);
        if (s && s.status !== "pending") {
          clearInterval(poll);
          $("#follow-msg").textContent = { following: `Following ${r.game_id}.`, already: `${r.game_id} was already followed.`,
            busy: `All follow slots are busy; ${r.game_id} was not added. Try again when a game ends.` }[s.status] || s.status;
        } else if (Date.now() - t0 > 20000) {
          clearInterval(poll);
          $("#follow-msg").textContent = "No answer from the producers yet: is the stream profile running?";
        }
      }, 1500);
      cleanup.push(() => clearInterval(poll));
      $("#follow-id").value = "";
    } catch (err) { $("#follow-msg").textContent = err.message; }
  });

  await loadList();
  if (!selected.length) selected = rows.filter((r) => !r.ended).slice(0, 4).map((r) => r.game_id);
  save(); drawList(); drawBoards(); connect();
  const timer = setInterval(loadList, 5000);
  cleanup.push(() => { clearInterval(timer); if (es) es.close(); $("#status").textContent = ""; });
}

// ------------------------------------------------------------------ theme + start
(function theme() {
  const saved = localStorage.getItem("cw-theme");
  if (saved) document.documentElement.dataset.theme = saved;
  $("#theme").addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = dark ? "light" : "dark";
    localStorage.setItem("cw-theme", document.documentElement.dataset.theme);
  });
})();
route();
