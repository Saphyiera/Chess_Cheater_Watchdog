/* Chess Cheater Watchdog review app: plain JS, no libraries.
   Views: #/ (queue), #/player/<name>, #/game/<id>[?side=w|b][&puzzle=1], #/live, #/investigate[/<name>]
   Boards: pieces slide, can be dragged or clicked; on a live game your moves are a prediction (light
   board) and you are alerted when the player moves; on a finished game they are an analysis line. */
"use strict";

// ------------------------------------------------------------------ helpers
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (x, d = 1) => (x == null || Number.isNaN(x) ? "–" : Number(x).toFixed(d));
const pct = (x, d = 0) => (x == null ? "–" : (100 * x).toFixed(d) + "%");
// a risk score: whole percent, but 99.5% and up keep a decimal rather than read as a certain "100%"
const riskPct = (x) => (x == null ? "–" : x >= 0.995 || (x > 0 && x < 0.005) ? (100 * x).toFixed(1) + "%" : pct(x));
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

// ------------------------------------------------------------------ pieces
// Open-licensed sets from the Lichess source tree (ui/static/pieces/CREDITS.md); fresca is the default.
const PIECE_SETS = {
  fresca: "fresca (sadsnake1, CC BY-NC-SA 4.0)",
  maestro: "maestro (sadsnake1, CC BY-NC-SA 4.0)",
  cardinal: "cardinal (sadsnake1, CC BY-NC-SA 4.0)",
  staunty: "staunty (sadsnake1, CC BY-NC-SA 4.0)",
  merida: "merida (Armando Hernandez Marroquin, GPLv2+)",
  cburnett: "cburnett (Colin M.L. Burnett, GPLv2+)",
};
function usePieceSet(name) {
  if (!PIECE_SETS[name]) name = "fresca";
  let css = document.getElementById("pieceset-css");
  if (!css) {
    css = document.createElement("style");
    css.id = "pieceset-css";
    document.head.appendChild(css);
  }
  css.textContent = ["w", "b"].flatMap((c) => [..."KQRBNP"].map((p) => `.p-${c}${p}{background-image:url(/static/pieces/${name}/${c}${p}.svg)}`)).join("\n");
  localStorage.setItem("cw-pieces", name);
  return name;
}

// ------------------------------------------------------------------ sound (synthesised, no audio files)
const Sound = {
  ctx: null,
  noise: null,
  on: localStorage.getItem("cw-sound") !== "off",
  unlock() {   // browsers start audio only after a click or a key press
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      this.ctx = new AC();
    }
    if (this.ctx.state === "suspended") this.ctx.resume();
  },
  play(kind) {
    const c = this.ctx;
    if (!this.on || !c || c.state !== "running") return;
    const t = c.currentTime + 0.01;
    if (kind === "alert") { this.tone(t, 659, 0.13, 0.16); this.tone(t + 0.14, 988, 0.22, 0.16); return; }
    this.knock(t, kind === "capture" ? 0.9 : 0.6, kind === "capture" ? 1100 : 1700);
    if (kind === "capture") this.knock(t + 0.045, 0.45, 800);
  },
  tone(t, freq, dur, vol) {
    const c = this.ctx, o = c.createOscillator(), g = c.createGain();
    o.type = "sine";
    o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(vol, t + 0.015);
    g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
    o.connect(g).connect(c.destination);
    o.start(t);
    o.stop(t + dur + 0.02);
  },
  knock(t, vol, freq) {   // a filtered noise burst and a low thump: a piece landing on a wooden board
    const c = this.ctx;
    if (!this.noise) {
      const n = Math.floor(c.sampleRate * 0.08);
      this.noise = c.createBuffer(1, n, c.sampleRate);
      const d = this.noise.getChannelData(0);
      for (let i = 0; i < n; i++) d[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / n, 4);
    }
    const src = c.createBufferSource(), bp = c.createBiquadFilter(), g = c.createGain();
    src.buffer = this.noise;
    bp.type = "bandpass";
    bp.frequency.value = freq;
    bp.Q.value = 1.2;
    g.gain.setValueAtTime(vol, t);
    g.gain.exponentialRampToValueAtTime(0.0001, t + 0.08);
    src.connect(bp).connect(g).connect(c.destination);
    src.start(t);
    const o = c.createOscillator(), og = c.createGain();
    o.type = "sine";
    o.frequency.setValueAtTime(220, t);
    o.frequency.exponentialRampToValueAtTime(90, t + 0.07);
    og.gain.setValueAtTime(vol * 0.5, t);
    og.gain.exponentialRampToValueAtTime(0.0001, t + 0.09);
    o.connect(og).connect(c.destination);
    o.start(t);
    o.stop(t + 0.1);
  },
};
["pointerdown", "keydown"].forEach((ev) => document.addEventListener(ev, () => Sound.unlock(), true));

// an alert while the tab is in the background shows in its title until you come back
const BASE_TITLE = document.title;
function notifyTitle(text) { if (document.hidden) document.title = `● ${text} · ${BASE_TITLE}`; }
document.addEventListener("visibilitychange", () => { if (!document.hidden) document.title = BASE_TITLE; });

// ------------------------------------------------------------------ running clocks
// Live clocks arrive as {w, b, turn, since, running}: both clocks when the last move arrived and the
// server time of that moment. The side to move's clock counts down here, against the server's clock.
let SERVER_OFFSET = 0;
function syncServer(now) { if (now) SERVER_OFFSET = now - Date.now() / 1000; }
const serverNow = () => Date.now() / 1000 + SERVER_OFFSET;
function clockLeft(c, s) {
  if (!c || c[s] == null) return null;
  return c.running && c.turn === s && c.since ? c[s] - (serverNow() - c.since) : c[s];
}
function liveClockHtml(c, s, ended) {
  const left = clockLeft(c, s);
  const run = !!(c && c.running && c.turn === s && c.since && c[s] != null);
  const on = !!(c && c.turn === s && !ended);
  return `<span class="clock ${on ? "on" : ""} ${on && left != null && left < 20 ? "low" : ""}"${run ? ` data-run="1" data-base="${c[s]}" data-since="${c.since}"` : ""}>${clock(left)}</span>`;
}
setInterval(() => {
  const now = serverNow();
  for (const el of document.querySelectorAll('.clock[data-run="1"]')) {
    const left = +el.dataset.base - (now - +el.dataset.since);
    const txt = clock(left);
    if (el.textContent !== txt) el.textContent = txt;
    el.classList.toggle("low", left < 20);
  }
}, 100);

// ------------------------------------------------------------------ positions
const START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
const FILES = "abcdefgh";
const sqName = (f, r) => FILES[f] + (r + 1);           // f, r from 0: a1 = (0, 0)
const sqFR = (s) => [FILES.indexOf(s[0]), +s[1] - 1];
const isDark = (s) => { const [f, r] = sqFR(s); return (f + r) % 2 === 0; };
function fenPieces(fen) {   // Map square -> piece code ("wK", "bP", ...)
  const out = new Map();
  (fen || START_FEN).split(" ")[0].split("/").forEach((row, i) => {
    let f = 0;
    for (const ch of row) {
      if (ch >= "1" && ch <= "8") f += +ch;
      else { out.set(sqName(f, 7 - i), (ch === ch.toUpperCase() ? "w" : "b") + ch.toUpperCase()); f++; }
    }
  });
  return out;
}
const fenTurn = (fen) => ((fen || "").split(" ")[1] === "b" ? "b" : "w");
function kingSquare(fen, color) {
  for (const [sq, p] of fenPieces(fen)) if (p === color + "K") return sq;
  return null;
}
// the side to move is in check when the move that led here was a check (SAN + or #)
const checkSq = (fen, san) => (san && /[+#]$/.test(san) ? kingSquare(fen, fenTurn(fen)) : null);

// captured pieces and the material balance, as shown next to the players' names
const PVAL = { P: 1, N: 3, B: 3, R: 5, Q: 9 };
function material(fen) {
  const n = { w: { P: 0, N: 0, B: 0, R: 0, Q: 0 }, b: { P: 0, N: 0, B: 0, R: 0, Q: 0 } };
  for (const p of fenPieces(fen).values()) if (p[1] !== "K") n[p[0]][p[1]]++;
  const full = { P: 8, N: 2, B: 2, R: 2, Q: 1 };
  const took = { w: [], b: [] };
  let diff = 0;
  for (const t of "PNBRQ") {
    for (const c of ["w", "b"]) for (let i = n[c][t]; i < full[t]; i++) took[c === "w" ? "b" : "w"].push(c + t);
    diff += (n.w[t] - n.b[t]) * PVAL[t];
  }
  return { took, diff };
}
function capsHtml(mat, s, icons = true) {
  const lead = s === "w" ? mat.diff : -mat.diff;
  let prev = "", html = "";
  if (icons) {
    for (const p of mat.took[s]) {
      html += `<i class="cap p-${p} ${prev && prev !== p ? "gap" : ""}"></i>`;
      prev = p;
    }
  }
  return html || lead > 0 ? `<span class="caps">${html}${lead > 0 ? `<b>+${lead}</b>` : ""}</span>` : "";
}

// legal moves (with SAN and the resulting FEN) and Stockfish evals come from the server, cached here
const POS_CACHE = new Map(), EVAL_CACHE = new Map();
function cached(map, key, load, max = 400) {
  if (!map.has(key)) {
    map.set(key, load().catch((e) => { map.delete(key); throw e; }));
    if (map.size > max) map.delete(map.keys().next().value);
  }
  return map.get(key);
}
const legalMoves = (fen) => cached(POS_CACHE, fen, () => api(`/api/position?fen=${encodeURIComponent(fen)}`).then((d) => d.moves));
const engineEval = (fen) => cached(EVAL_CACHE, fen, () => api(`/api/eval?fen=${encodeURIComponent(fen)}`));

function predScore(gid, hit) {   // your predictions in one game, kept for this browser tab
  const k = "cw-pred-" + gid;
  const s = JSON.parse(sessionStorage.getItem(k) || '{"hits":0,"tries":0}');
  if (hit != null) {
    s.tries += 1;
    if (hit) s.hits += 1;
    sessionStorage.setItem(k, JSON.stringify(s));
  }
  return s;
}

// ------------------------------------------------------------------ board
// Green chess.com-style board. The squares are the board's background; highlights, coordinates,
// pieces, arrows, move dots and the promotion chooser are layers on top. Pieces are elements that
// slide to their new squares, so moves animate, and you can drag them or click them.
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
  return `<g opacity=".82"><line x1="${sx}" y1="${sy}" x2="${ex}" y2="${ey}" stroke="${color}" stroke-width="${width}" stroke-linecap="round"/>
    <polygon points="${x2 - ux * 6},${y2 - uy * 6} ${ex + px * 26},${ey + py * 26} ${ex - px * 26},${ey - py * 26}" fill="${color}"/></g>`;
}
const ARROW = { engine: "#2f80ed", played: "#2e9b4f", wrong: "#d64545", user: "rgba(255,170,0,.9)" };
const ANIM_MS = 200;

class Board {
  // opts: orientation "w" | "b"; coords; interactive (pieces can be moved);
  //       legal(fen) -> Promise<[{uci, san, fen}]>; onMove(move, how, fenBefore), how = "drag" | "click"
  constructor(host, opts = {}) {
    this.o = { coords: true, interactive: false, legal: legalMoves, onMove: null, ...opts };
    this.orient = opts.orientation || "w";
    this.fen = null;
    this.pieces = new Map();   // square -> piece element
    this.lastMove = null; this.check = null; this.arrows = []; this.shapes = [];
    this.sel = null; this.hover = null; this.drag = null; this.rdown = null; this.promo = null;
    this.moves = null; this.movesFen = null; this.movable = true;
    const el = this.el = document.createElement("div");
    el.className = "cb";
    el.innerHTML = `<div class="cb-hl"></div><div class="cb-co"></div><div class="cb-pcs"></div>
      <svg class="cb-svg" viewBox="0 0 800 800" aria-hidden="true"></svg><div class="cb-dots"></div><div class="cb-ui"></div><div class="cb-banner" hidden></div>`;
    host.replaceChildren(el);
    el._board = this;   // handy from the browser console
    [this.hlEl, this.coEl, this.pcEl, this.svgEl, this.dotEl, this.uiEl, this.bannerEl] = el.children;
    this.drawCoords();
    el.addEventListener("contextmenu", (e) => e.preventDefault());
    el.addEventListener("pointerdown", (e) => this.down(e));
    el.addEventListener("pointermove", (e) => this.dragMove(e));
    el.addEventListener("pointerup", (e) => this.up(e));
    el.addEventListener("pointercancel", () => this.dropDrag(null));
    el.addEventListener("pointerenter", () => { if (this.canMove()) this.ensureMoves(); });
  }

  // ---------------------------------------------------------- geometry
  xy(sq) { const [f, r] = sqFR(sq); return this.orient === "w" ? [f, 7 - r] : [7 - f, r]; }
  tr(sq) { const [x, y] = this.xy(sq); return `translate(${x * 100}%,${y * 100}%)`; }
  sqAt(cx, cy) {
    const b = this.el.getBoundingClientRect();
    const x = Math.floor(((cx - b.left) / b.width) * 8), y = Math.floor(((cy - b.top) / b.height) * 8);
    if (x < 0 || x > 7 || y < 0 || y > 7) return null;
    return this.orient === "w" ? sqName(x, 7 - y) : sqName(7 - x, y);
  }

  // ---------------------------------------------------------- state
  set(fen, { lastMove = null, check = null, arrows, animate = true } = {}) {
    fen = fen || START_FEN;
    if (arrows !== undefined) this.arrows = arrows;
    this.lastMove = lastMove;
    this.check = check;
    if (fen !== this.fen) {
      if (this.drag) this.dropDrag(null);
      if (this.promo) this.promo(null);
      this.sel = null; this.moves = null; this.movesFen = null; this.shapes = [];
      this.placeAll(fenPieces(fen), animate && this.fen !== null);
      this.fen = fen;
      this.el.dataset.turn = fenTurn(fen);
    }
    this.el.classList.toggle("movable", this.canMove());
    this.drawHl(); this.drawSvg(); this.drawDots();
  }
  setArrows(arrows) { this.arrows = arrows || []; this.drawSvg(); }
  setLight(on) { this.el.classList.toggle("light", !!on); }
  setMovable(on) {
    this.movable = !!on;
    if (!on) this.select(null);
    this.el.classList.toggle("movable", this.canMove());
  }
  setOrientation(o) {
    if (o === this.orient) return;
    this.orient = o;
    for (const [sq, el] of this.pieces) this.place(el, sq, 0);
    this.drawCoords(); this.drawHl(); this.drawSvg(); this.drawDots();
  }
  canMove() { return !!(this.o.interactive && this.movable && this.fen); }
  // a piece is in your hand (dragged, promotion chooser open, move being checked): live updates wait
  busy() { return !!((this.drag && this.drag.started) || this.promo || this.trying); }
  banner(html, ms = 0) {   // a message pill over the top of the board
    const b = this.bannerEl;
    clearTimeout(this._bt);
    if (!html) { b.hidden = true; b.innerHTML = ""; return; }
    b.innerHTML = html;
    b.hidden = false;
    b.classList.remove("pop");
    void b.offsetWidth;
    b.classList.add("pop");
    if (ms) this._bt = setTimeout(() => { b.hidden = true; }, ms);
  }

  // ---------------------------------------------------------- pieces: keep, slide, fade
  placeAll(next, animate) {
    const keep = new Map(), free = [];
    for (const [sq, el] of this.pieces) {
      if (next.get(sq) === el._p) keep.set(sq, el);
      else free.push(el);
    }
    const placed = new Map(keep), slides = [];
    for (const [sq, p] of next) {
      if (keep.has(sq)) continue;
      let best = -1, bd = 1e9;   // the nearest piece of the same kind that left its square slides here
      free.forEach((el, i) => {
        if (!el || el._p !== p) return;
        const [f1, r1] = sqFR(el._sq), [f2, r2] = sqFR(sq), d = (f1 - f2) ** 2 + (r1 - r2) ** 2;
        if (d < bd) { bd = d; best = i; }
      });
      if (best >= 0) {
        slides.push([free[best], sq]);
        placed.set(sq, free[best]);
        free[best] = null;
      } else placed.set(sq, this.newPiece(p, sq, animate));
    }
    for (const el of free) if (el) this.dropPiece(el, animate);
    for (const [el, sq] of slides) this.place(el, sq, animate ? ANIM_MS : 0);
    this.pieces = placed;
  }
  place(el, sq, ms = 0) {
    el._sq = sq;
    clearTimeout(el._t);
    el.style.transition = ms ? `transform ${ms}ms cubic-bezier(.25,.7,.3,1)` : "none";
    el.style.transform = this.tr(sq);
    if (ms) {
      el.classList.add("moving");
      el._t = setTimeout(() => { el.classList.remove("moving"); el.style.transition = ""; }, ms + 40);
    }
  }
  newPiece(p, sq, fade) {
    const el = document.createElement("div");
    el.className = `pc p-${p}`;
    el._p = p;
    el._sq = sq;
    el.style.transform = this.tr(sq);
    this.pcEl.appendChild(el);
    if (fade) {
      el.style.opacity = "0";
      void el.offsetWidth;
      el.style.transition = `opacity ${ANIM_MS}ms`;
      el.style.opacity = "";
      setTimeout(() => { el.style.transition = ""; }, ANIM_MS + 40);
    }
    return el;
  }
  dropPiece(el, fade) {
    if (!fade) { el.remove(); return; }
    el.style.transition = `opacity ${ANIM_MS}ms`;
    el.style.opacity = "0";
    setTimeout(() => el.remove(), ANIM_MS);
  }

  // ---------------------------------------------------------- layers
  drawCoords() {
    if (!this.o.coords) { this.coEl.innerHTML = ""; return; }
    const w = this.orient === "w";
    let h = "";
    for (let i = 0; i < 8; i++) {
      const file = FILES[w ? i : 7 - i], rank = w ? 8 - i : i + 1;
      h += `<span class="file ${isDark(file + (w ? 1 : 8)) ? "on-dark" : "on-light"}" style="left:${i * 12.5}%">${file}</span>`;
      h += `<span class="rank ${isDark((w ? "a" : "h") + rank) ? "on-dark" : "on-light"}" style="top:${i * 12.5}%">${rank}</span>`;
    }
    this.coEl.innerHTML = h;
  }
  drawHl() {
    const out = [];
    const add = (sq, cls) => { if (sq) out.push(`<i class="${cls}" style="transform:${this.tr(sq)}"></i>`); };
    if (this.lastMove && this.lastMove.length >= 4) { add(this.lastMove.slice(0, 2), "last"); add(this.lastMove.slice(2, 4), "last"); }
    if (this.sel) add(this.sel, "sel");
    if (this.check) add(this.check, "check");
    for (const s of this.shapes) if (!s.to) add(s.from, "mark");
    if (this.hover && this.drag) add(this.hover, "hover");
    this.hlEl.innerHTML = out.join("");
  }
  drawSvg() {
    const flip = this.orient === "b";
    this.svgEl.innerHTML = this.arrows.map((a) => arrowSvg(a.uci, a.color, flip)).join("") +
      this.shapes.filter((s) => s.to).map((s) => arrowSvg(s.from + s.to, ARROW.user, flip)).join("");
  }
  drawDots() {
    const seen = new Set();
    let h = "";
    if (this.sel && this.moves && this.movesFen === this.fen) {
      for (const m of this.moves) {
        if (!m.uci.startsWith(this.sel)) continue;
        const to = m.uci.slice(2, 4);
        if (seen.has(to)) continue;
        seen.add(to);
        h += `<i class="${this.pieces.has(to) ? "ring" : "dot"}" style="transform:${this.tr(to)}"></i>`;
      }
    }
    this.dotEl.innerHTML = h;
  }
  select(sq) {
    if (this.sel === sq) return;
    this.sel = sq;
    this.drawHl();
    this.drawDots();
  }

  // ---------------------------------------------------------- moving pieces: drag or click
  async ensureMoves() {
    const fen = this.fen;
    if (!fen || !this.o.legal) return null;
    if (this.movesFen === fen) return this.moves;
    try {
      const mv = await this.o.legal(fen);
      if (this.fen !== fen) return null;
      this.moves = mv;
      this.movesFen = fen;
      if (this.sel) this.drawDots();
      return mv;
    } catch (_) { return null; }
  }
  down(e) {
    if (this.promo || e.target.closest(".cb-banner")) return;
    const sq = this.sqAt(e.clientX, e.clientY);
    if (!sq) return;
    if (e.button === 2) { this.rdown = sq; return; }   // right button: arrows and square marks
    if (e.button !== 0) return;
    if (this.shapes.length) { this.shapes = []; this.drawHl(); this.drawSvg(); }
    if (!this.canMove()) return;
    const el = this.pieces.get(sq);
    const own = !!el && el._p[0] === fenTurn(this.fen);
    if (this.sel && sq !== this.sel && !own) { e.preventDefault(); this.tryMove(this.sel, sq, "click"); return; }
    if (!own) { this.select(null); return; }
    e.preventDefault();
    this.ensureMoves();
    const wasSel = this.sel === sq;
    this.select(sq);
    this.drag = { sq, el, x: e.clientX, y: e.clientY, started: false, wasSel };
    try { this.el.setPointerCapture(e.pointerId); } catch (_) { /* capture is optional */ }
  }
  dragMove(e) {
    const d = this.drag;
    if (!d) return;
    if (!d.started) {
      if (Math.hypot(e.clientX - d.x, e.clientY - d.y) < 4) return;
      d.started = true;
      this.el.classList.add("dragging");
      d.el.classList.add("drag");
      d.el.style.transition = "none";
    }
    const b = this.el.getBoundingClientRect(), size = b.width / 8;
    const x = (e.clientX - b.left) / size - 0.5, y = (e.clientY - b.top) / size - 0.5;
    d.el.style.transform = `translate(${x * 100}%,${y * 100}%)`;
    const over = this.sqAt(e.clientX, e.clientY);
    if (over !== this.hover) { this.hover = over; this.drawHl(); }
  }
  up(e) {
    if (e.button === 2) {
      if (this.rdown) this.toggleShape(this.rdown, this.sqAt(e.clientX, e.clientY));
      this.rdown = null;
      return;
    }
    if (this.drag) this.dropDrag(this.drag.started ? this.sqAt(e.clientX, e.clientY) : undefined);
  }
  dropDrag(to) {   // to: a square, undefined = it was a click, null = cancelled or off the board
    const d = this.drag;
    if (!d) return;
    this.drag = null;
    this.el.classList.remove("dragging");
    d.el.classList.remove("drag");
    if (this.hover) { this.hover = null; this.drawHl(); }
    if (to === undefined) { if (d.wasSel) this.select(null); return; }   // a second click unselects
    if (!to || to === d.sq) { this.place(d.el, d.sq, 120); return; }
    this.tryMove(d.sq, to, "drag", d.el);
  }
  async tryMove(from, to, how, dragEl = null) {
    const fen = this.fen;
    this.trying = true;
    try { await this.tryMove2(fen, from, to, how, dragEl); } finally { this.trying = false; }
  }
  async tryMove2(fen, from, to, how, dragEl) {
    const moves = await this.ensureMoves();
    const back = () => { if (dragEl && this.fen === fen) this.place(dragEl, from, 120); };
    if (this.fen !== fen || !moves) return back();
    let cands = moves.filter((m) => m.uci.startsWith(from + to));
    const p = this.pieces.get(from), t = this.pieces.get(to);
    if (!cands.length && p && t && p._p[1] === "K" && t._p === p._p[0] + "R") {   // king dropped on its own rook: castle
      cands = moves.filter((m) => m.uci === from + (to[0] > from[0] ? "g" : "c") + from[1]);
    }
    if (!cands.length) { back(); this.select(null); return; }
    let mv = cands[0];
    if (cands.length > 1) {   // a promotion: choose the piece
      back();
      const pick = await this.choosePromotion(to, fenTurn(fen));
      if (!pick || this.fen !== fen) { this.select(null); return; }
      mv = cands.find((m) => m.uci.endsWith(pick)) || cands[0];
    }
    this.select(null);
    this.set(mv.fen, { lastMove: mv.uci, check: checkSq(mv.fen, mv.san), animate: how !== "drag", arrows: [] });
    Sound.play(mv.san.includes("x") ? "capture" : "move");
    if (this.o.onMove) this.o.onMove(mv, how, fen);
  }
  choosePromotion(to, color) {
    return new Promise((resolve) => {
      const [x, y] = this.xy(to), dir = y === 0 ? 1 : -1;
      const names = { q: "queen", n: "knight", r: "rook", b: "bishop" };
      this.uiEl.innerHTML = `<div class="promo-bg"></div>` + ["q", "n", "r", "b"].map((p, i) =>
        `<div class="promo p-${color}${p.toUpperCase()}" data-p="${p}" title="${names[p]}" style="transform:translate(${x * 100}%,${(y + dir * i) * 100}%)"></div>`).join("");
      this.promo = (pick) => { this.uiEl.innerHTML = ""; this.promo = null; resolve(pick); };
      this.uiEl.querySelectorAll("[data-p]").forEach((n) => n.addEventListener("pointerdown", (e) => { e.stopPropagation(); this.promo(n.dataset.p); }));
      this.uiEl.querySelector(".promo-bg").addEventListener("pointerdown", (e) => { e.stopPropagation(); this.promo(null); });
    });
  }
  toggleShape(from, to) {   // right-drag draws an arrow, right-click marks a square; a left click clears them
    to = to && to !== from ? to : null;
    const i = this.shapes.findIndex((s) => s.from === from && s.to === to);
    if (i >= 0) this.shapes.splice(i, 1);
    else this.shapes.push({ from, to });
    this.drawHl();
    this.drawSvg();
  }
}

function evalBar(cp, flip = false) {
  const w = cp == null ? 50 : winPct(cp);
  return `<div class="evalbar ${flip ? "flip" : ""}" title="White's win chance ${w.toFixed(0)}%"><i style="height:${w}%"></i></div>`;
}
function setIn(root, sel, html) { const n = $(sel, root); if (n && n.innerHTML !== html) n.innerHTML = html; }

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
    else if (parts[0] === "graph") { setNav("graph"); await graphView(view, params); }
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

// ------------------------------------------------------------------ how the model got to a score (waterfall)
// J7 and the investigations store it (common.models.explain): from the model's starting point each signal
// pushes the score up (more engine-like) or down, biggest push first, signals past the top 8 summed into
// one bar; the last bar ends at the player's score.
const ptsText = (d) => {
  const a = Math.abs(d) * 100, s = a >= 0.95 ? a.toFixed(0) : a >= 0.05 ? a.toFixed(1) : "0";
  return s === "0" ? "±0" : `${d > 0 ? "+" : "−"}${s}`;
};
const WHY_NOTE = "Each bar is measured in the order shown, biggest push first. The model adds up evidence on a log-odds scale, where the same push moves the score more near 50% than near 0% or 100%, so in another order a bar would show a different number of points; the bars always end at the player's score. A feature and its comparison with peers (σ) count as one signal. The pushes come from the model's own trees (TreeSHAP).";
function whyLegend(threshold) {
  return `<span><i style="background:var(--div-pos)"></i>raises the risk (more engine-like)</span><span><i style="background:var(--div-neg)"></i>lowers it</span>` +
    (threshold != null ? `<span><i class="dash"></i>alert threshold (${pct(threshold)})</span>` : "");
}
function whySentence(ex) {
  const bars = (ex.bars || []).filter((b) => b.key !== "other");
  const up = bars.filter((b) => b.to - b.from >= 0.005).slice(0, 2), down = bars.filter((b) => b.from - b.to >= 0.005).slice(0, 2);
  const one = (b) => `${esc(b.label)} (${esc(b.value)}, ${ptsText(b.to - b.from)} points)`;
  let s = `The model starts every player at ${pct(ex.start)}. `;
  s += up.length ? `For this player <b>${up.map(one).join("</b> and <b>")}</b> pushed the score up the most` : "For this player no signal pushed the score up much";
  if (down.length) s += `, while ${down.map(one).join(" and ")} pulled it down`;
  return `${s}; it ends at <b>${riskPct(ex.score)}</b>.`;
}
function whyTable(ex) {
  const odds = (v) => `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(2)}`;
  return `<table class="t small"><thead><tr><th>Signal</th><th>This player</th><th class="num">Score before</th><th class="num">After</th><th class="num">Change (points)</th><th class="num">Log-odds</th></tr></thead><tbody>
    <tr><td>model's starting point</td><td class="muted">average for the players it learned from</td><td></td><td class="num">${pct(ex.start, 1)}</td><td></td><td></td></tr>
    ${ex.bars.map((b) => `<tr><td>${esc(b.label)}</td><td>${esc(b.value)}</td><td class="num">${pct(b.from, 1)}</td><td class="num">${pct(b.to, 1)}</td><td class="num">${ptsText(b.to - b.from)}</td><td class="num">${odds(b.logodds)}</td></tr>`).join("")}
    <tr><td><b>score</b></td><td></td><td></td><td class="num"><b>${pct(ex.score, 1)}</b></td><td></td><td></td></tr></tbody></table>`;
}
function whyBlock(ex, threshold, key) {
  return `<div class="chart-title"><b>How the model got to ${riskPct(ex.score)}</b><div class="legend">${whyLegend(threshold)}</div></div>
    <p class="small chart-note">${whySentence(ex)}</p>
    <div class="chart" data-why="${key}"></div>
    <p class="muted small chart-note">${WHY_NOTE}</p>
    <details class="tbl"><summary>The numbers behind the chart</summary>${whyTable(ex)}</details>`;
}

function whyChart(el, ex, threshold) {
  const rows = [{ kind: "start", label: "model's starting point", value: "", from: 0, to: ex.start },
    ...ex.bars.map((b) => ({ kind: "bar", ...b })), { kind: "end", label: "this player's score", value: "", from: 0, to: ex.score }];
  const W = Math.min(920, Math.max(560, el.clientWidth || 800)), nameW = 226, valW = 122, rowH = 26, barH = 14;
  const M = { l: nameW + valW + 18, r: 44, t: 24, b: threshold != null ? 22 : 6 };
  const H = M.t + rows.length * rowH + M.b, pw = W - M.l - M.r;
  const x = (p) => M.l + Math.max(0, Math.min(1, p)) * pw;
  const yc = (i) => M.t + i * rowH + rowH / 2;
  const halo = 'stroke="var(--surface-1)" stroke-width="3" paint-order="stroke" stroke-linejoin="round"';
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="How the model got from ${pct(ex.start)} to ${riskPct(ex.score)}, one bar per signal">`;
  svg += `<rect class="hl" x="0" y="0" width="${W}" height="${rowH}" rx="4" fill="var(--text-primary)" opacity=".05" style="display:none"/><g class="axis">`;
  for (const t of [0, 0.25, 0.5, 0.75, 1]) {
    svg += `<line class="gridline" x1="${x(t)}" x2="${x(t)}" y1="${M.t - 4}" y2="${M.t + rows.length * rowH}"/><text x="${x(t)}" y="${M.t - 9}" text-anchor="middle">${t * 100}%</text>`;
  }
  svg += `</g><line x1="0" x2="${W}" y1="${M.t + (rows.length - 1) * rowH}" y2="${M.t + (rows.length - 1) * rowH}" stroke="var(--border)"/>`;
  if (threshold != null) {
    const tx = x(threshold);
    svg += `<line x1="${tx}" x2="${tx}" y1="${M.t - 4}" y2="${M.t + rows.length * rowH + 4}" stroke="var(--text-secondary)" stroke-width="1.5" stroke-dasharray="5 4"/>` +
      `<text x="${tx}" y="${H - 6}" text-anchor="middle" font-size="11" fill="var(--text-secondary)">alert threshold ${pct(threshold)}</text>`;
  }
  rows.forEach((r, i) => {
    const y = yc(i), total = r.kind !== "bar", lo = Math.min(r.from, r.to), hi = Math.max(r.from, r.to), up = r.to >= r.from;
    const name = r.label.length > 34 ? r.label.slice(0, 33) + "…" : r.label;
    svg += `<text x="0" y="${y + 4}" font-size="12" fill="var(--text-primary)"${r.kind === "end" ? ' font-weight="650"' : ""}>${esc(name)}</text>`;
    if (r.value) svg += `<text x="${nameW + valW}" y="${y + 4}" font-size="12" fill="var(--text-secondary)" text-anchor="end">${esc(r.value)}</text>`;
    const fill = r.kind === "start" ? "var(--div-mid)" : r.kind === "end" ? "var(--text-secondary)" : up ? "var(--div-pos)" : "var(--div-neg)";
    svg += `<rect x="${x(lo)}" y="${y - barH / 2}" width="${Math.max(2, x(hi) - x(lo))}" height="${barH}" rx="2" fill="${fill}"/>`;
    const text = total ? riskPct(r.to) : ptsText(r.to - r.from);
    const right = total || up || x(lo) - M.l < 34;   // a push down is labelled on its left, unless there is no room
    svg += `<text x="${right ? x(hi) + 6 : x(lo) - 6}" y="${y + 4}" font-size="12" fill="var(--text-primary)" text-anchor="${right ? "start" : "end"}" ${halo}${r.kind === "end" ? ' font-weight="650"' : ""}>${text}</text>`;
    if (i < rows.length - 1 && r.kind !== "end") {   // the running score carries on to the next bar
      svg += `<line x1="${x(r.to)}" x2="${x(r.to)}" y1="${y + barH / 2}" y2="${y + rowH - barH / 2}" stroke="var(--text-secondary)" stroke-width="1" stroke-dasharray="2 2"/>`;
    }
  });
  svg += `<rect x="0" y="${M.t}" width="${W}" height="${rows.length * rowH}" fill="transparent"/></svg><div class="tip"></div>`;
  el.innerHTML = svg;
  const svgEl = $("svg", el), tip = $(".tip", el), hl = $("rect.hl", el);
  svgEl.addEventListener("mousemove", (ev) => {
    const b = svgEl.getBoundingClientRect(), k = W / b.width, i = Math.floor(((ev.clientY - b.top) * k - M.t) / rowH);
    const r = rows[i];
    if (!r) { tip.style.display = "none"; hl.style.display = "none"; return; }
    hl.setAttribute("y", M.t + i * rowH); hl.style.display = "";
    tip.innerHTML = r.kind === "start" ? `<b>Model's starting point: ${pct(r.to, 1)}</b><br><span class="muted">its average for the players it learned from, before it looks at this player</span>`
      : r.kind === "end" ? `<b>This player's score: ${pct(r.to, 1)}</b>${threshold != null ? `<br><span class="muted">${r.to >= threshold ? "above" : "below"} the alert threshold (${pct(threshold)})</span>` : ""}`
      : `<b>${esc(r.label)}</b>${r.value ? `: ${esc(r.value)}` : ""}<br>moves the score from ${pct(r.from, 1)} to ${pct(r.to, 1)} (${ptsText(r.to - r.from)} points)` +
        `<br><span class="muted">${r.logodds >= 0 ? "+" : "−"}${Math.abs(r.logodds).toFixed(2)} on the model's log-odds scale${r.key === "other" ? "; these signals together" : ""}</span>`;
    tip.style.display = "block";
    const s = el.getBoundingClientRect().width / W;
    tip.style.left = Math.max(0, Math.min(x(Math.max(r.from, r.to)) * s + 10, el.clientWidth - tip.offsetWidth - 4)) + "px";
    tip.style.top = Math.max(0, (M.t + i * rowH) * s - tip.offsetHeight - 4) + "px";
  });
  svgEl.addEventListener("mouseleave", () => { tip.style.display = "none"; hl.style.display = "none"; });
}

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
  const sessions = p.sessions || [];
  const liveNow = p.live.filter((g) => !g.ended), liveDone = p.live.filter((g) => g.ended);
  const liveLine = (g) => `<div><a href="#/game/${g.game_id}">${esc(g.white)} – ${esc(g.black)}</a> · ${esc(g.speed)} · move ${Math.ceil(g.ply / 2)}${g.ended ? ` · finished${g.result ? " " + esc(g.result) : ""}` : ""} ${riskBadge(g.white === p.player ? g.risk_w : g.risk_b, "live ")}</div>`;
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
    ${p.live.length || sessions.length ? `<div class="card" style="margin-top:12px"><h2>${liveNow.length ? '<span class="pulse"></span>Playing now' : "Seen live"}</h2>
      ${liveNow.map(liveLine).join("")}
      ${liveDone.length > 3 ? `<details><summary class="small">${liveDone.length} finished live games in the last 3 hours</summary>${liveDone.map(liveLine).join("")}</details>` : liveDone.map(liveLine).join("")}
      ${sessions.length ? `<h3>Live sessions: their live games scored together</h3>
      <table class="t"><tbody>${sessions.map((r) => `<tr><td style="white-space:nowrap">${esc(r.speed || "")}<br><span class="muted small">${clockTime(r.first_ts)}–${clockTime(r.last_ts)}</span></td>
        <td>${sessionGames(r)}<br><span class="muted small">${r.n_games} ${r.n_games === 1 ? "game" : "games"} · ${r.n_eval_moves} evaluated moves · ${sessionStatus(r)}</span>
          ${(r.reasons || []).length && r.enough ? `<br>${r.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}` : ""}</td>
        <td class="num">${sessionRisk(r, p.session_rules)}</td></tr>`).join("")}</tbody></table>
      <p class="muted small">${sessionNote(p.session_rules)}</p>` : ""}</div>` : ""}
    <div class="card" style="margin-top:12px">${decisionPanel(p.player, p.review.decision, p.review.note)}</div>
    ${entries.length ? "" : `<div class="card empty" style="margin-top:12px">Not in the review queue${p.live.length || sessions.length ? "; only live data for this player" : ""}.</div>`}
    ${entries.map((e, i) => `
    <div class="card" style="margin-top:12px">
      <div class="why-head"><h2>${esc(e.speed)} · ${esc(e.month)}</h2>
        <span class="big">${riskPct(e.risk_score)}</span><span class="muted">model risk · rank ${e.rank} · rating band ${e.band}–${e.band + 199} · ${e.n_games} games (${e.n_eval_games} with evals)</span></div>
      <div>${(e.reasons || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>
      ${e.explain ? whyBlock(e.explain, p.alert_threshold, i) : ""}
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
      ${(e.think_points || []).length ? `
      <div class="chart-title"><b>Think time vs difficulty in these ${(e.games || []).length} games</b><div class="legend">${thinkLegend(p.player, "var(--series-1)", !!e.think_curve)}</div></div>
      <p class="small chart-note" data-tvd-sum="${i}"></p>
      <div class="chart" data-tvd="${i}"></div>
      <details class="tbl"><summary>The numbers behind the chart</summary><div data-tvd-tbl="${i}"></div></details>` : ""}
    </div>`).join("")}
    ${opponentsCard(p.player, p.opponents)}`;
  $$("tr[data-g]", view).forEach((tr) => tr.addEventListener("click", () => { location.hash = `#/game/${tr.dataset.g}?side=${tr.dataset.s}`; }));
  entries.forEach((e, i) => { const el = $(`[data-why="${i}"]`, view); if (el) whyChart(el, e.explain, p.alert_threshold); });
  const ego = $("[data-ego]", view);
  if (ego) egoChart(ego, p.player, p.opponents);
  const edges = p.difficulty_edges || DIFF_EDGES;
  entries.forEach((e, i) => {
    const el = $(`[data-tvd="${i}"]`, view);
    if (!el) return;
    const sideOf = Object.fromEntries((e.games || []).map((g) => [g.game_id, g.side]));
    const curve = e.think_curve && e.think_curve.length === edges.length + 1 ? e.think_curve : null;
    const ch = thinkChart(el, {
      points: e.think_points.map((x) => ({ swing: x.swing, think: x.think_s, key: `${x.game_id}:${x.ply}`, seed: seedOf(`${x.game_id}:${x.ply}`), ...x })),
      edges, curve, color: "var(--series-1)", name: p.player,
      tip: (x) => `<b>${Math.ceil(x.ply / 2)}${x.ply % 2 ? "." : "…"} ${esc(x.san || "")}</b> · ${secs(x.think)}<br><span class="muted">${esc((x.utc_ts || "").slice(0, 16).replace("T", " "))} · difficulty ${fmt(x.swing)} points · click to open the game</span>`,
      onPick: (x) => { location.hash = `#/game/${x.game_id}?side=${sideOf[x.game_id] || "w"}`; } });
    $(`[data-tvd-sum="${i}"]`, view).innerHTML = thinkSentence(p.player, ch.stats, edges);
    $(`[data-tvd-tbl="${i}"]`, view).innerHTML = thinkTable(ch.stats, edges, curve);
  });
}

// ------------------------------------------------------------------ opponent graph (J8)
// Who played whom in the lake's games. A status is Lichess's verdict now (the label crawler): banned for a
// terms-of-service violation, closed, open, or not checked yet. Never a model feature (common/graph.py):
// Lichess pairs banned accounts with each other, so "plays banned accounts" partly means "already banned".
const intFmt = (n) => (n == null ? "–" : Number(n).toLocaleString("en"));
const plural = (n, w) => `${w}${n === 1 ? "" : "s"}`;
const signed = (v) => (v == null ? "–" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v)}`);
function monthRange(ms) {
  if (!ms || !ms.length) return "";
  const nm = (m) => new Date(`${m}-01T00:00:00Z`).toLocaleString("en", { month: "long", timeZone: "UTC" });
  const a = ms[0], b = ms[ms.length - 1];
  if (ms.length === 1) return `${nm(a)} ${a.slice(0, 4)}`;
  return a.slice(0, 4) === b.slice(0, 4) ? `${nm(a)}–${nm(b)} ${b.slice(0, 4)}` : `${nm(a)} ${a.slice(0, 4)}–${nm(b)} ${b.slice(0, 4)}`;
}
// the lake's games of each month are its dump's first million games: the first hours of the 1st
function lakeSpan(s) {
  const w = s.windows;
  if (!w || !w.length) return monthRange(s.months);
  const hours = Math.round(Math.max(...w.map((x) => (Date.parse(x.to) - Date.parse(x.from)) / 3.6e6)));
  const day = (iso) => new Date(`${iso.slice(0, 10)}T00:00:00Z`).toLocaleString("en", { month: "long", day: "numeric", timeZone: "UTC" });
  const days = w.map((x) => day(x.from)), list = days.length > 1 ? `${days.slice(0, -1).join(", ")} and ${days[days.length - 1]}` : days[0];
  return `the first ${hours} hours of ${list}, ${w[w.length - 1].from.slice(0, 4)}`;
}
function statusBadge(s) { return s === "flagged" ? labelBadge(1) : s === "open" ? labelBadge(0) : labelBadge(null, s === "closed"); }
function nodeStyle(status, lead) {
  if (status === "flagged") return 'fill="var(--critical)" stroke="var(--surface-1)" stroke-width="2"';
  if (lead) return 'fill="var(--serious)" stroke="var(--surface-1)" stroke-width="2"';
  if (status === "closed") return 'fill="var(--text-secondary)" stroke="var(--surface-1)" stroke-width="2"';
  return `fill="var(--surface-1)" stroke="var(--text-secondary)" stroke-width="1.5"${status === "open" ? "" : ' stroke-dasharray="2.5 2"'}`;
}
const OPP_LEGEND = `<span><i class="dot" style="background:var(--critical)"></i>banned by Lichess</span><span><i class="dot" style="background:var(--text-secondary)"></i>closed</span>` +
  `<span><i class="dot hollow"></i>open</span><span><i class="dot hollow dashed"></i>not checked yet</span><span>thicker line: more games together</span>`;
const edgeW = (g) => Math.min(6, 1 + 1.6 * Math.log2(Math.max(1, g)));
const EVIDENCE_TXT = { loser_banned: "loser banned by Lichess", loser_closed: "loser's account closed", loser_new: "loser's account was new", short_games: "most games over within 10 moves" };
const wdl = (r) => `${r.wins}–${r.draws}–${r.losses}`;
function gameSpan(a, b) {   // "2026-04-01 02:13–09:40", or "2026-04-01 to 05-01" across days
  if (!a) return "–";
  if (!b || b.slice(0, 16) === a.slice(0, 16)) return `${a.slice(0, 10)} ${a.slice(11, 16)}`;
  return b.slice(0, 10) === a.slice(0, 10) ? `${a.slice(0, 10)} ${a.slice(11, 16)}–${b.slice(11, 16)}` : `${a.slice(0, 10)} to ${b.slice(5, 10)}`;
}

function oppSentence(name, o) {
  let s = `In the lake's games (${lakeSpan(o)}), <b>${esc(name)}</b> played ${intFmt(o.games)} ${plural(o.games, "game")} against ${intFmt(o.opponents)} ${plural(o.opponents, "opponent")}`;
  if (!o.checked_opponents) s += `, none of whom the label crawler has checked yet`;
  else {
    s += `. Of the ${o.checked_opponents} checked, <b>${o.banned_opponents} ${o.banned_opponents === 1 ? "is" : "are"} banned by Lichess</b>`;
    if (o.banned_opponents) s += ` (${o.banned_games} ${plural(o.banned_games, "game")} together)`;
    if (o.closed_opponents) s += ` and ${o.closed_opponents} closed`;
  }
  const t = o.top;
  if (t && t.games >= 2) s += `. Most games against one opponent: <a href="#/player/${encodeURIComponent(t.opponent)}">${esc(t.opponent)}</a> (${t.games}, won–drawn–lost ${wdl(t)})`;
  return `${s}.`;
}
function farmLine(f, name) {
  const won = f.winner === name, other = won ? f.loser : f.winner;
  const ev = f.evidence.map((k) => `<span class="chip">${esc(EVIDENCE_TXT[k] || k)}</span>`).join("");
  return `<div class="small" style="margin-top:6px"><span class="badge serious">possible rating farming</span> ${won ? "Won" : "Lost"} ${fmt(won ? f.winner_pts : f.results - f.winner_pts, 1).replace(".0", "")} of ${f.results} points ${won ? "against" : "to"} <a href="#/player/${encodeURIComponent(other)}">${esc(other)}</a> ${ev}</div>`;
}
function oppTable(rows) {
  const line = (r) => `<tr><td><a href="#/player/${encodeURIComponent(r.opponent)}">${esc(r.opponent)}</a></td><td>${statusBadge(r.status)}</td>
    <td class="num">${r.games}</td><td class="num">${wdl(r)}</td><td class="num">${r.opp_elo != null ? Math.round(r.opp_elo) : "–"}</td>
    <td class="num">${r.elo != null && r.opp_elo != null ? signed(Math.round(r.elo - r.opp_elo)) : "–"}</td><td class="num">${r.risk != null ? riskPct(r.risk) : "–"}</td>
    <td class="num">${esc(gameSpan(r.first_ts, r.last_ts))}${(r.game_ids || []).length ? ` <a href="https://lichess.org/${encodeURIComponent(r.game_ids[0])}" target="_blank" rel="noopener" title="their latest game together, on Lichess">↗</a>` : ""}</td></tr>`;
  const head = `<thead><tr><th>Opponent</th><th>Status now</th><th class="num">Games</th><th class="num">Won–drawn–lost</th><th class="num">Their rating</th><th class="num">Rating gap</th><th class="num">Their risk</th><th class="num">When (UTC)</th></tr></thead>`;
  const top = rows.slice(0, 12), rest = rows.slice(12);
  return `<table class="t small">${head}<tbody>${top.map(line).join("")}</tbody></table>` +
    (rest.length ? `<details class="tbl"><summary>${rest.length} more ${plural(rest.length, "opponent")}</summary><table class="t small">${head}<tbody>${rest.map(line).join("")}</tbody></table></details>` : "");
}
function opponentsCard(name, o) {
  if (!o) return "";
  const cl = o.cluster;
  return `<div class="card" style="margin-top:12px"><h2>Opponents</h2>
    <p class="sentence">${oppSentence(name, o)}</p>
    ${cl ? `<p class="small">Part of <a href="#/graph?cluster=${encodeURIComponent(cl._id)}">cluster ${esc(cl._id)}</a>: ${cl.size} banned or high-risk accounts that played each other (${cl.banned} banned, ${cl.leads} high-risk and not banned).</p>` : ""}
    ${(o.farming || []).map((f) => farmLine(f, name)).join("")}
    <div class="row wrap" style="margin-top:8px;gap:20px;align-items:flex-start">
      <div style="flex:0 0 auto"><div class="legend" style="max-width:480px">${OPP_LEGEND}</div><div class="chart" data-ego></div></div>
      <div class="grow" style="min-width:420px">${oppTable(o.rows)}</div>
    </div>
    <p class="muted small">Statuses are Lichess's verdicts now, from the label crawler, which has not reached every player yet. The lake holds the games Lichess analysed plus a calibration sample, so most players appear in only a few of them. Not used by the model: Lichess pairs banned accounts with each other, so playing banned accounts partly means being banned already. <a href="#/graph">The whole graph</a></p>
  </div>`;
}

function egoChart(el, name, o, max = 24) {
  const rows = o.rows.slice(0, max), n = rows.length;
  const W = Math.min(480, Math.max(340, el.clientWidth || 440)), H = Math.round(W * 0.84), cx = W / 2, cy = H / 2;
  const R = Math.min(W, H) / 2 - 58, rad = (g) => Math.min(12, 4 + 2 * Math.sqrt(g));
  const placed = rows.map((r, i) => {
    const ang = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(n, 1);
    return { r, ang, x: cx + R * Math.cos(ang), y: cy + R * Math.sin(ang), s: rad(r.games) };
  });
  const halo = 'stroke="var(--surface-1)" stroke-width="3" paint-order="stroke" stroke-linejoin="round"';
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(name)} and ${n} of their opponents">`;
  for (const p of placed) svg += `<line x1="${cx}" y1="${cy}" x2="${p.x.toFixed(1)}" y2="${p.y.toFixed(1)}" stroke="var(--text-secondary)" stroke-opacity=".55" stroke-width="${edgeW(p.r.games).toFixed(1)}" stroke-linecap="round"/>`;
  const named = n <= 14 ? placed : [...placed].sort((a, b) => b.r.games - a.r.games).slice(0, 12);
  for (const p of placed) svg += `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${p.s}" ${nodeStyle(p.r.status)}/>`;
  for (const p of named) {
    const c = Math.cos(p.ang), sn = Math.sin(p.ang), txt = `${p.r.opponent.length > 14 ? p.r.opponent.slice(0, 13) + "…" : p.r.opponent}${p.r.games > 1 ? ` ×${p.r.games}` : ""}`;
    let x = p.x + c * (p.s + 5), y = p.y + sn * (p.s + 5) + 4, anchor = c > 0.12 ? "start" : c < -0.12 ? "end" : "middle";
    if (anchor === "middle") y = sn < 0 ? p.y - p.s - 6 : p.y + p.s + 14;
    svg += `<text x="${x.toFixed(1)}" y="${y.toFixed(1)}" font-size="11" text-anchor="${anchor}" fill="var(--text-primary)" ${halo}>${esc(txt)}</text>`;
  }
  svg += `<circle cx="${cx}" cy="${cy}" r="12" fill="var(--text-primary)" stroke="var(--surface-1)" stroke-width="2"/>`;
  svg += `<text x="${cx}" y="${cy + 28}" font-size="12" font-weight="650" text-anchor="middle" fill="var(--text-primary)" ${halo}>${esc(name)}</text>`;
  if (o.rows.length > n) svg += `<text x="${W - 4}" y="${H - 6}" font-size="11" text-anchor="end" fill="var(--text-secondary)">+${o.rows.length - n} more in the table</text>`;
  svg += `<circle class="hl" r="0" fill="none" stroke="var(--accent)" stroke-width="2" style="display:none"/></svg><div class="tip"></div>`;
  el.innerHTML = svg;
  hoverNodes(el, W, placed.map((p) => ({ x: p.x, y: p.y, s: p.s, key: p.r.opponent, tip: () => oppTip(p.r) })));
}
function oppTip(r) {
  return `<b>${esc(r.opponent)}</b> · ${esc(STATUS_TXT[r.status] || r.status)}<br>${r.games} ${plural(r.games, "game")} together, won–drawn–lost ${wdl(r)}` +
    `<br><span class="muted">their rating ${r.opp_elo != null ? Math.round(r.opp_elo) : "–"}${r.risk != null ? ` · their model risk ${riskPct(r.risk)}` : ""} · ${esc(gameSpan(r.first_ts, r.last_ts))} UTC · click to open</span>`;
}
const STATUS_TXT = { flagged: "banned by Lichess", closed: "account closed", open: "open account", unknown: "not checked yet" };

// tooltip and click for the nodes of a network chart: the nearest node within 18 px of the pointer
function hoverNodes(el, W, nodes) {
  const svgEl = $("svg", el), tip = $(".tip", el), hl = $("circle.hl", el);
  const nearest = (ev) => {
    const b = svgEl.getBoundingClientRect(), k = W / b.width, px = (ev.clientX - b.left) * k, py = (ev.clientY - b.top) * k;
    let best = null, bd = (18 * k) ** 2;
    for (const d of nodes) { const dd = (d.x - px) ** 2 + (d.y - py) ** 2; if (dd < bd) { bd = dd; best = d; } }
    return best;
  };
  svgEl.addEventListener("mousemove", (ev) => {
    const d = nearest(ev);
    svgEl.style.cursor = d ? "pointer" : "default";
    if (!d) { tip.style.display = "none"; hl.style.display = "none"; return; }
    hl.setAttribute("cx", d.x); hl.setAttribute("cy", d.y); hl.setAttribute("r", d.s + 3); hl.style.display = "";
    tip.innerHTML = d.tip();
    tip.style.display = "block";
    const s = el.getBoundingClientRect().width / W;
    tip.style.left = Math.max(0, Math.min(d.x * s + 14, el.clientWidth - tip.offsetWidth - 4)) + "px";
    tip.style.top = Math.max(0, d.y * s - tip.offsetHeight - 10) + "px";
  });
  svgEl.addEventListener("mouseleave", () => { tip.style.display = "none"; hl.style.display = "none"; });
  svgEl.addEventListener("click", (ev) => { const d = nearest(ev); if (d) location.hash = `#/player/${encodeURIComponent(d.key)}`; });
}

// spring layout (Fruchterman-Reingold) for a cluster: linked accounts pull together, all push apart; a weak
// pull to the centre keeps separate pieces on screen. Same input, same picture: it starts from a circle.
function springLayout(nodes, edges, W, H, iters = 320) {
  const n = nodes.length, k = Math.sqrt((W * H) / Math.max(n, 1)) * 0.62, idx = new Map(nodes.map((p, i) => [p.player, i]));
  nodes.forEach((p, i) => { const a = (2 * Math.PI * i) / n; p.x = W / 2 + (W / 3) * Math.cos(a); p.y = H / 2 + (H / 3) * Math.sin(a); });
  const E = edges.map((e) => [idx.get(e.a), idx.get(e.b)]).filter(([i, j]) => i != null && j != null);
  let t = W / 8;
  for (let it = 0; it < iters; it++) {
    const dx = new Float64Array(n), dy = new Float64Array(n);
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        const x = nodes[i].x - nodes[j].x, y = nodes[i].y - nodes[j].y, d = Math.sqrt(x * x + y * y) || 0.01, f = (k * k) / d / d;
        dx[i] += x * f; dy[i] += y * f; dx[j] -= x * f; dy[j] -= y * f;
      }
    }
    for (const [i, j] of E) {
      const x = nodes[i].x - nodes[j].x, y = nodes[i].y - nodes[j].y, d = Math.sqrt(x * x + y * y) || 0.01, f = d / k;
      dx[i] -= x * f; dy[i] -= y * f; dx[j] += x * f; dy[j] += y * f;
    }
    for (let i = 0; i < n; i++) {
      dx[i] += (W / 2 - nodes[i].x) * 0.04; dy[i] += (H / 2 - nodes[i].y) * 0.04;
      const d = Math.sqrt(dx[i] * dx[i] + dy[i] * dy[i]) || 1, m = Math.min(d, t);
      nodes[i].x = Math.max(14, Math.min(W - 14, nodes[i].x + (dx[i] / d) * m));
      nodes[i].y = Math.max(14, Math.min(H - 14, nodes[i].y + (dy[i] / d) * m));
    }
    t = Math.max(0.4, t * 0.975);
  }
}
// each connected piece gets its own spring layout in a box sized to it; the boxes are packed in rows,
// biggest first, so pieces never fight over the space. Returns the height used.
function packLayout(nodes, edges, W) {
  const idx = new Map(nodes.map((p, i) => [p.player, i])), parent = nodes.map((_, i) => i);
  const find = (i) => { while (parent[i] !== i) { parent[i] = parent[parent[i]]; i = parent[i]; } return i; };
  for (const e of edges) { const i = idx.get(e.a), j = idx.get(e.b); if (i != null && j != null) parent[find(i)] = find(j); }
  const groups = new Map();
  nodes.forEach((p, i) => { const r = find(i); if (!groups.has(r)) groups.set(r, []); groups.get(r).push(p); });
  const parts = [...groups.values()].sort((a, b) => b.length - a.length);
  let x = 0, y = 0, rowH = 0;
  for (const part of parts) {
    const n = part.length, named = n <= 2 ? Math.max(...part.map((p) => (p.lead ? Math.min(16, p.player.length) * 6.4 + 6 : 0))) : 0;   // room for a name
    const w = Math.min(W, (n === 1 ? 46 : n === 2 ? 110 : Math.max(150, 78 * Math.sqrt(n))) + named), h = n === 1 ? 46 : n === 2 ? 56 : Math.max(120, w * 0.72);
    if (x + w > W && x > 0) { x = 0; y += rowH; rowH = 0; }
    const names = new Set(part.map((p) => p.player));
    springLayout(part, edges.filter((e) => names.has(e.a) && names.has(e.b)), w, h);
    part.forEach((p) => { p.x += x; p.y += y; });
    x += w; rowH = Math.max(rowH, h);
  }
  return y + rowH;
}
const CLUSTER_DRAW = 60;   // a bigger cluster is drawn with the members that played most games inside it
function clusterChart(el, c) {
  const shown = [...c.members].sort((a, b) => b.games - a.games || b.lead - a.lead || (a.player < b.player ? -1 : 1)).slice(0, CLUSTER_DRAW);
  const keep = new Set(shown.map((m) => m.player)), edges = c.edges.filter((e) => keep.has(e.a) && keep.has(e.b));
  const W = Math.min(900, Math.max(420, el.clientWidth || 800)), nodes = shown.map((m) => ({ ...m }));
  const H = Math.round(packLayout(nodes, edges, W - 90)) + 8;   // 90 px on the right for the last names
  const at = new Map(nodes.map((p) => [p.player, p])), rad = (g) => Math.min(11, 4 + 1.6 * Math.sqrt(g));
  const halo = 'stroke="var(--surface-1)" stroke-width="3" paint-order="stroke" stroke-linejoin="round"';
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="Cluster ${esc(c._id)}: ${nodes.length} accounts and the games between them">`;
  for (const e of edges) { const a = at.get(e.a), b = at.get(e.b); svg += `<line x1="${a.x.toFixed(1)}" y1="${a.y.toFixed(1)}" x2="${b.x.toFixed(1)}" y2="${b.y.toFixed(1)}" stroke="var(--text-secondary)" stroke-opacity=".5" stroke-width="${edgeW(e.games).toFixed(1)}" stroke-linecap="round"/>`; }
  for (const p of nodes) svg += `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${rad(p.games)}" ${nodeStyle(p.status, p.lead)}/>`;
  for (const p of nodes.filter((q) => q.lead || nodes.length <= 16)) {
    svg += `<text x="${(p.x + rad(p.games) + 4).toFixed(1)}" y="${(p.y + 4).toFixed(1)}" font-size="11" fill="var(--text-primary)" ${halo}>${esc(p.player.length > 16 ? p.player.slice(0, 15) + "…" : p.player)}</text>`;
  }
  svg += `<circle class="hl" r="0" fill="none" stroke="var(--accent)" stroke-width="2" style="display:none"/></svg><div class="tip"></div>`;
  el.innerHTML = svg;
  hoverNodes(el, W, nodes.map((p) => ({ x: p.x, y: p.y, s: rad(p.games), key: p.player,
    tip: () => `<b>${esc(p.player)}</b> · ${p.lead ? "high risk, not banned" : esc(STATUS_TXT[p.status] || p.status)}<br>${p.games} ${plural(p.games, "game")} against ${p.opponents} other ${plural(p.opponents, "member")} of the cluster` +
      `<br><span class="muted">${p.risk != null ? `highest model risk in a month ${riskPct(p.risk)} · ` : ""}click to open</span>` })));
  return nodes.length < c.members.length ? `Showing the ${nodes.length} of ${c.size} accounts with the most games inside the cluster; the list below has them all.` : "";
}

function rateBars(el, rows) {
  const W = Math.min(700, Math.max(420, el.clientWidth || 640)), H = 230, M = { l: 44, r: 104, t: 18, b: 52 };
  const pw = W - M.l - M.r, ph = H - M.t - M.b, bw = pw / rows.length, y = (v) => M.t + (1 - v) * ph;
  const all = rows.reduce((s, r) => s + r.players, 0), ban = rows.reduce((s, r) => s + r.flagged, 0), base = all ? ban / all : null;
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="Share of checked players Lichess banned, by the share of their checked opponents it banned"><g class="axis">`;
  for (const t of [0, 0.25, 0.5, 0.75, 1]) svg += `<line class="gridline" x1="${M.l}" x2="${M.l + pw}" y1="${y(t)}" y2="${y(t)}"/><text x="${M.l - 6}" y="${y(t) + 4}" text-anchor="end">${t * 100}%</text>`;
  rows.forEach((r, i) => {
    const xc = M.l + bw * (i + 0.5);
    svg += `<text x="${xc}" y="${H - M.b + 16}" text-anchor="middle">${esc(r.bucket)}</text><text x="${xc}" y="${H - M.b + 30}" text-anchor="middle">${intFmt(r.players)} ${plural(r.players, "player")}</text>`;
  });
  svg += `<text x="${M.l + pw / 2}" y="${H - 6}" text-anchor="middle">share of their checked opponents that Lichess banned</text></g>`;
  rows.forEach((r, i) => {
    if (r.rate == null) return;
    const x = M.l + bw * i + bw * 0.22, w = bw * 0.56, top = y(r.rate);
    svg += `<rect x="${x}" y="${top}" width="${w}" height="${Math.max(1, y(0) - top)}" rx="3" fill="var(--series-1)"/>`;
    svg += `<text x="${x + w / 2}" y="${top - 6}" font-size="12" text-anchor="middle" fill="var(--text-primary)">${pct(r.rate, 1)}</text>`;
  });
  if (base != null) {
    svg += `<line x1="${M.l}" x2="${M.l + pw}" y1="${y(base)}" y2="${y(base)}" stroke="var(--text-secondary)" stroke-width="1.5" stroke-dasharray="5 4"/>` +
      `<text x="${M.l + pw + 6}" y="${y(base) - 3}" font-size="11" fill="var(--text-secondary)">all checked</text><text x="${M.l + pw + 6}" y="${y(base) + 10}" font-size="11" fill="var(--text-secondary)">players: ${pct(base, 1)}</text>`;
  }
  el.innerHTML = svg + "</svg>";
}

async function graphView(view, params) {
  let d;
  try { d = await api("/api/graph"); }
  catch (e) { view.innerHTML = `<h1>Opponent graph</h1><div class="card empty">${esc(e.message)}</div>`; return; }
  const s = d.summary, rows = s.flag_rate_by_share || [], top = rows[rows.length - 1] || {}, none = rows[0] || {};
  const ratio = s.banned_pairs_expected ? s.banned_pairs / s.banned_pairs_expected : null;
  const pick = params.get("cluster") || (d.clusters[0] || {})._id;
  view.innerHTML = `
    <h1>Opponent graph</h1>
    <p class="muted">Who played whom in the lake's games: ${intFmt(s.games)} games between ${intFmt(s.pairs)} pairs of players from ${lakeSpan(s)} (each month's first million games, those with evaluations and a calibration sample). Built by J8 from the lake and Lichess's verdicts as the label crawler found them.</p>
    <div class="stats">
      <div class="stat"><b>${intFmt(s.met3)}</b><span>pairs met ${s.rules.repeat_games}+ times (${intFmt(s.met5)} met 5+)</span></div>
      <div class="stat"><b>${ratio ? ratio.toFixed(1) + "×" : "–"}</b><span>banned accounts met each other, against chance</span></div>
      <div class="stat"><b>${intFmt(s.clusters)}</b><span>clusters of ${s.rules.min_cluster}+ banned or high-risk accounts</span></div>
      <div class="stat"><b>${intFmt(s.farming)}</b><span>series that look like rating farming</span></div>
    </div>
    <div class="card" style="margin-top:12px">
      <h2>Banned accounts play each other</h2>
      <p class="sentence">Among ${intFmt(s.checked_pairs)} pairs of players the label crawler has checked, ${intFmt(s.banned_pairs)} were two accounts Lichess has banned: ${ratio ? `<b>${ratio.toFixed(1)} times</b> the ${Math.round(s.banned_pairs_expected)} expected if opponents were drawn at random, keeping how many opponents each player had` : ""}. Of checked players with no banned opponent, ${pct(none.rate, 1)} are banned themselves; of those whose checked opponents were mostly banned, <b>${pct(top.rate, 1)}</b>.</p>
      <div class="chart" id="g-rates"></div>
      <p class="muted small chart-note">Not a model feature, on purpose: Lichess pairs accounts it has marked with each other, and we do not know when an account was marked, so many of these games were played after the ban. Playing banned accounts then means "already banned" (label leakage). The graph is for reviewers: who a suspect played, and which accounts sit in the same clusters.</p>
      <details class="tbl"><summary>The numbers behind the chart</summary><table class="t small"><thead><tr><th>Banned share of checked opponents</th><th class="num">Players</th><th class="num">Banned themselves</th><th class="num">Share</th></tr></thead><tbody>
        ${rows.map((r) => `<tr><td>${esc(r.bucket)}</td><td class="num">${intFmt(r.players)}</td><td class="num">${intFmt(r.flagged)}</td><td class="num">${pct(r.rate, 1)}</td></tr>`).join("")}</tbody></table></details>
    </div>
    <div class="card" style="margin-top:12px">
      <h2>Clusters: banned or high-risk accounts that played each other</h2>
      <p class="small">${intFmt(s.cluster_nodes)} accounts are banned by Lichess or scored at or above the alert threshold (${riskPct(s.alert_threshold)}) in some month; ${intFmt(s.cluster_pairs)} pairs of them played each other. Spark joined them into connected groups in ${s.cluster_rounds} rounds of label propagation. In these clusters, <b>${intFmt(s.cluster_leads)}</b> high-risk accounts Lichess has not banned are the leads to review: <span class="badge serious">high risk, not banned</span>.</p>
      <div class="row wrap" style="gap:20px;align-items:flex-start">
        <div style="flex:1 1 420px;max-height:560px;overflow:auto"><table class="t small" id="g-clusters"><thead><tr><th>Cluster</th><th class="num">Accounts</th><th class="num">Banned</th><th class="num">Leads</th><th class="num">Games</th><th>Accounts (leads first)</th></tr></thead><tbody>
          ${d.clusters.map((c) => `<tr class="click${c._id === pick ? " on" : ""}" data-c="${esc(c._id)}"><td><b>${esc(c._id)}</b><br><span class="muted">${esc((c.speeds || []).join(", "))}</span></td><td class="num">${c.size}</td><td class="num">${c.banned}</td><td class="num">${c.leads}</td><td class="num">${c.games}</td>
            <td>${c.members.map((m) => `<span class="chip${m.lead ? " lead" : ""}">${esc(m.player)}</span>`).join("")}${c.size > c.members.length ? `<span class="muted">+${c.size - c.members.length} more</span>` : ""}</td></tr>`).join("")}
        </tbody></table></div>
        <div style="flex:2 1 520px" id="g-cluster"></div>
      </div>
    </div>
    <div class="card" style="margin-top:12px">
      <h2>Possible rating farming</h2>
      <p class="small">Series of ${s.rules.farm_min_games}+ decided games in which one side took at least ${pct(s.rules.farm_min_share)} of the points, and the loser was banned or closed, an account at most ${s.rules.farm_new_days} days old at the first game, or lost games that were mostly over within ${s.rules.short_plies / 2} moves. Strongest evidence first.</p>
      ${d.farming.length ? `<div style="max-height:520px;overflow:auto"><table class="t small"><thead><tr><th>Winner</th><th>Loser</th><th class="num">Games</th><th class="num">Winner's points</th><th>Evidence</th><th class="num">Rating gap</th><th class="num">Winner's rating change</th><th class="num">When (UTC)</th></tr></thead><tbody>
        ${d.farming.map((f) => `<tr><td><a href="#/player/${encodeURIComponent(f.winner)}">${esc(f.winner)}</a><br>${statusBadge(f.winner_status)}</td><td><a href="#/player/${encodeURIComponent(f.loser)}">${esc(f.loser)}</a><br>${statusBadge(f.loser_status)}</td>
          <td class="num">${f.games}</td><td class="num">${fmt(f.winner_pts, 1).replace(".0", "")} / ${f.results}</td><td>${f.evidence.map((k) => `<span class="chip">${esc(EVIDENCE_TXT[k] || k)}</span>`).join("")}${f.loser_age_days != null && f.loser_age_days <= s.rules.farm_new_days ? `<span class="muted"> (${Math.max(0, Math.round(f.loser_age_days))} days)</span>` : ""}</td>
          <td class="num">${f.rating_gap != null ? signed(Math.round(f.rating_gap)) : "–"}</td><td class="num">${f.winner_gain != null ? signed(Math.round(f.winner_gain)) : "–"}</td>
          <td class="num">${esc(gameSpan(f.first_ts, f.last_ts))}${(f.game_ids || []).length ? ` <a href="https://lichess.org/${encodeURIComponent(f.game_ids[0])}" target="_blank" rel="noopener" title="their latest game, on Lichess">↗</a>` : ""}</td></tr>`).join("")}
      </tbody></table></div>` : `<div class="empty">None found.</div>`}
    </div>`;
  rateBars($("#g-rates"), rows);
  async function show(id) {
    const box = $("#g-cluster");
    if (!id) { box.innerHTML = ""; return; }
    $$("#g-clusters tr[data-c]").forEach((tr) => tr.classList.toggle("on", tr.dataset.c === id));
    box.innerHTML = `<p class="muted small">Loading ${esc(id)}…</p>`;
    let c;
    try { c = await api(`/api/graph/cluster/${encodeURIComponent(id)}`); } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
    box.innerHTML = `<div class="chart-title" style="margin-top:0"><b>Cluster ${esc(c._id)}: ${c.size} accounts, ${c.games} games between them</b>
      <div class="legend"><span><i class="dot" style="background:var(--critical)"></i>banned by Lichess</span><span><i class="dot" style="background:var(--serious)"></i>high risk, not banned</span><span>thicker line: more games together</span></div></div>
      <div class="chart" id="g-net"></div><p class="muted small chart-note" id="g-net-note"></p>
      <details class="tbl"><summary>All ${c.size} accounts</summary><table class="t small"><thead><tr><th>Account</th><th>Status now</th><th class="num">Games in the cluster</th><th class="num">Opponents in it</th><th class="num">Highest risk in a month</th></tr></thead><tbody>
        ${c.members.map((m) => `<tr><td><a href="#/player/${encodeURIComponent(m.player)}">${esc(m.player)}</a></td><td>${m.lead ? '<span class="badge serious">high risk, not banned</span>' : statusBadge(m.status)}</td><td class="num">${m.games}</td><td class="num">${m.opponents}</td><td class="num">${m.risk != null ? riskPct(m.risk) : "–"}</td></tr>`).join("")}
      </tbody></table></details>`;
    $("#g-net-note").textContent = clusterChart($("#g-net"), c) + " Hover an account for details, click to open it.";
  }
  $$("#g-clusters tr[data-c]").forEach((tr) => tr.addEventListener("click", () => show(tr.dataset.c)));
  show(pick);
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

// ------------------------------------------------------------------ think time vs difficulty
// One dot per move of one player: how sharp the position was (how many points the opponent's last move
// moved the player's win chance, in the buckets of DIFFICULTY_EDGES) against the seconds spent on it.
// Honest players slow down as positions get sharper; engine users tend to take the same time on every
// move. Similar players' median and middle half (J7) are drawn behind as the reference.
const DIFF_EDGES = [0.5, 2, 5, 10];   // the server sends the same edges (common.review.DIFFICULTY_EDGES)
const MIN_BUCKET_MOVES = 3;           // fewer moves than this in a bucket: no median drawn
function diffLabels(edges) {
  const f = (x) => String(+x.toFixed(1));
  return [`< ${f(edges[0])}`, ...edges.slice(1).map((e, i) => `${f(edges[i])}–${f(e)}`), `${f(edges[edges.length - 1])}+`];
}
const diffBucket = (swing, edges) => { let i = 0; while (i < edges.length && swing >= edges[i]) i++; return i; };
function median(xs) {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b), k = s.length >> 1;
  return s.length % 2 ? s[k] : (s[k - 1] + s[k]) / 2;
}
const secs = (v) => (v == null ? "–" : v < 10 ? `${+v.toFixed(1)} s` : `${Math.round(v)} s`);
function seedOf(s) { let h = 0; for (const ch of String(s)) h = (h * 31 + ch.charCodeAt(0)) | 0; return h; }

// the player's median per bucket, and calm (first two buckets) against sharp (last two), with the peers'
function thinkStats(points, edges, curve) {
  const nb = edges.length + 1, by = Array.from({ length: nb }, () => []);
  for (const p of points) by[diffBucket(p.swing, edges)].push(p.think);
  const calm = [...by[0], ...by[1]], sharp = [...by[nb - 2], ...by[nb - 1]];
  const peer = (bs) => {   // n-weighted mean of the buckets' medians: "typical", not a true median
    if (!curve) return null;
    const rows = bs.map((b) => curve[b]), n = rows.reduce((s, r) => s + r.n, 0);
    return n ? rows.reduce((s, r) => s + r.q50 * r.n, 0) / n : null;
  };
  return { by, med: by.map((xs) => (xs.length >= MIN_BUCKET_MOVES ? median(xs) : null)),
    calm: calm.length >= MIN_BUCKET_MOVES ? median(calm) : null, sharp: sharp.length >= MIN_BUCKET_MOVES ? median(sharp) : null,
    nCalm: calm.length, nSharp: sharp.length, peerCalm: peer([0, 1]), peerSharp: peer([nb - 2, nb - 1]) };
}
function thinkSentence(name, st, edges) {
  const chg = (a, b) => (Math.abs(b - a) < 0.5 ? "about the same" : `${b > a ? "+" : "−"}${secs(Math.abs(b - a))}`);
  const def = `calm: the opponent's move changed the win chance by under ${edges[1]} points; sharp: ${edges[edges.length - 2]} or more`;
  if (st.calm == null || st.sharp == null) {
    return `Too few ${st.calm == null ? "calm" : "sharp"} positions to compare yet (${st.nCalm} calm, ${st.nSharp} sharp moves; ${def}).`;
  }
  let s = `<b>${esc(name)}</b> took a median of <b>${secs(st.calm)}</b> per move in calm positions and <b>${secs(st.sharp)}</b> in sharp ones (${chg(st.calm, st.sharp)}).`;
  if (st.peerCalm != null) s += ` Similar players typically take ${secs(st.peerCalm)} and ${secs(st.peerSharp)} (${chg(st.peerCalm, st.peerSharp)}).`;
  return `${s} <span class="muted">(${def})</span>`;
}
function thinkLegend(name, color, hasCurve) {
  return `<span><i class="dot" style="background:${color}"></i>${esc(name)}'s moves</span><span><i class="ln" style="background:${color}"></i>${esc(name)}'s median</span>` +
    (hasCurve ? `<span><i class="dash"></i>similar players: median</span><span><i class="band"></i>their middle half</span>` : "") +
    `<span>time on a square-root scale</span>`;
}
function thinkTable(st, edges, curve) {
  const labels = diffLabels(edges);
  return `<table class="t small"><thead><tr><th>Difficulty (points)</th><th class="num">Moves</th><th class="num">Median think</th>${curve ? '<th class="num">Similar players: median</th><th class="num">Middle half</th>' : ""}</tr></thead><tbody>
    ${labels.map((lab, b) => `<tr><td>${lab}</td><td class="num">${st.by[b].length}</td><td class="num">${secs(st.by[b].length ? median(st.by[b]) : null)}</td>
      ${curve ? `<td class="num">${secs(curve[b].q50)}</td><td class="num">${secs(curve[b].q25)} – ${secs(curve[b].q75)}</td>` : ""}</tr>`).join("")}</tbody></table>`;
}

function thinkChart(el, cfg) {
  // cfg: {points: [{swing, think, key, seed, ...}], edges, curve: [{bucket, q25, q50, q75, n}] | null, color,
  //       name, tip(point) -> html, onPick(point), cur (key of the move shown on the board), height}
  const edges = cfg.edges || DIFF_EDGES, nb = edges.length + 1, labels = diffLabels(edges);
  const pts = cfg.points.filter((p) => p.swing != null && p.think != null).map((p) => ({ ...p, b: diffBucket(p.swing, edges) }));
  const curve = cfg.curve && cfg.curve.length === nb ? cfg.curve : null;
  const st = thinkStats(pts, edges, curve);
  const W = Math.min(920, Math.max(340, el.clientWidth || 700)), H = cfg.height || 240, M = { l: 40, r: 70, t: 10, b: 40 };
  const pw = W - M.l - M.r, ph = H - M.t - M.b, bw = pw / nb;
  const sorted = pts.map((p) => p.think).sort((a, b) => a - b);
  const p95 = sorted.length ? sorted[Math.floor((sorted.length - 1) * 0.95)] : 5;
  const want = Math.max(5, p95 * 1.2, curve ? Math.max(...curve.map((c) => c.q75)) * 1.15 : 0);
  const yMax = [5, 10, 20, 30, 60, 120, 300, 600].find((t) => t >= want) || Math.ceil(want);
  const ticks = [0, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600].filter((t) => t <= yMax);
  const y = (v) => M.t + (1 - Math.sqrt(Math.max(0, Math.min(v, yMax)) / yMax)) * ph;   // square-root scale
  const xc = (b) => M.l + bw * (b + 0.5);
  const jit = (p) => { const h = Math.sin((p.seed || 0) * 12.9898 + 78.233) * 43758.5453; return (h - Math.floor(h) - 0.5) * bw * 0.56; };
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(cfg.name)}: seconds per move by position difficulty"><g class="axis">`;
  for (const t of ticks) svg += `<line class="gridline" x1="${M.l}" x2="${M.l + pw}" y1="${y(t)}" y2="${y(t)}"/><text x="${M.l - 6}" y="${y(t) + 4}" text-anchor="end">${t}${t === ticks[ticks.length - 1] ? " s" : ""}</text>`;
  labels.forEach((lab, b) => { svg += `<text x="${xc(b)}" y="${H - M.b + 15}" text-anchor="middle">${lab}</text>`; });
  svg += `<text x="${xc(0)}" y="${H - M.b + 30}" text-anchor="middle">calm</text><text x="${xc(nb - 1)}" y="${H - M.b + 30}" text-anchor="middle">sharp</text>`;
  svg += `<text x="${M.l + pw / 2}" y="${H - M.b + 30}" text-anchor="middle">difficulty: points the opponent's move moved the win chance</text></g>`;
  if (curve) {   // similar players: middle half as a light band, median as a dashed reference line
    for (const c of curve) svg += `<rect x="${xc(c.bucket) - bw * 0.36}" y="${y(c.q75)}" width="${bw * 0.72}" height="${Math.max(2, y(c.q25) - y(c.q75))}" rx="4" fill="var(--text-secondary)" opacity=".13"/>`;
    svg += `<polyline points="${curve.map((c) => `${xc(c.bucket)},${y(c.q50)}`).join(" ")}" fill="none" stroke="var(--text-secondary)" stroke-width="1.5" stroke-dasharray="6 4" stroke-linejoin="round"/>`;
  }
  const placed = pts.map((p) => ({ p, x: xc(p.b) + jit(p), y: y(p.think), over: p.think > yMax }));
  for (const d of placed) {
    svg += d.over ? `<path d="M${d.x},${d.y} l4.5,8 h-9 z" fill="${cfg.color}" fill-opacity=".55"/>`
      : `<circle cx="${d.x.toFixed(1)}" cy="${d.y.toFixed(1)}" r="3.5" fill="${cfg.color}" fill-opacity=".5" stroke="var(--surface-1)" stroke-width="1"/>`;
  }
  let path = "", pen = false;
  st.med.forEach((v, b) => { if (v == null) { pen = false; return; } path += `${pen ? "L" : "M"}${xc(b)},${y(v)}`; pen = true; });
  if (path) svg += `<path d="${path}" fill="none" stroke="${cfg.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
  st.med.forEach((v, b) => { if (v != null) svg += `<circle cx="${xc(b)}" cy="${y(v)}" r="5" fill="${cfg.color}" stroke="var(--surface-1)" stroke-width="2"/>`; });
  // each line ends in its name and number, set just right of its last point (a surface halo keeps the
  // text readable over dots); two labels at the same spot are pushed apart
  const ends = [];
  const lastB = st.med.reduce((k, v, b) => (v != null ? b : k), -1);
  const peerAt = (x) => {   // the similar players' dashed median at x, or null outside it
    if (!curve) return null;
    const cs = [...curve].sort((a, b) => a.bucket - b.bucket), xs = cs.map((c) => xc(c.bucket));
    if (x < xs[0] || x > xs[xs.length - 1]) return null;
    let i = 0;
    while (i < xs.length - 2 && x > xs[i + 1]) i++;
    return y(cs[i].q50) + ((x - xs[i]) / (xs[i + 1] - xs[i])) * (y(cs[i + 1].q50) - y(cs[i].q50));
  };
  if (lastB >= 0) {
    const e = { x: xc(lastB) + 10, ly: y(st.med[lastB]), text: `${cfg.name}: ${secs(st.med[lastB])}` };
    if (curve && lastB < nb - 1) {   // the dashed line goes on past the label: keep the label off it, on the point's side
      const span = [];
      for (let x = e.x; x <= e.x + Math.min(26, e.text.length) * 6.2; x += 4) { const v = peerAt(x); if (v != null) span.push(v); }
      if (span.length) {
        const lo = Math.min(...span), hi = Math.max(...span), py = y(st.med[lastB]);
        if (e.ly + 6 > lo - 3 && e.ly - 6 < hi + 3) {
          e.ly = py <= peerAt(xc(lastB)) ? Math.min(lo, py) - 11 : Math.max(hi, py) + 11;
          e.ly = Math.max(M.t + 8, Math.min(M.t + ph - 4, e.ly));
        }
      }
    }
    ends.push(e);
  }
  if (curve) ends.push({ x: xc(nb - 1) + 10, ly: y(curve[nb - 1].q50), text: `similar players: ${secs(curve[nb - 1].q50)}` });
  if (ends.length === 2 && ends[0].x === ends[1].x && Math.abs(ends[0].ly - ends[1].ly) < 14) {
    const [a, b] = ends[0].ly <= ends[1].ly ? ends : [ends[1], ends[0]], mid = (a.ly + b.ly) / 2;
    a.ly = mid - 7; b.ly = mid + 7;
  }
  for (const e of ends) {
    const tx = e.text.length > 26 ? e.text.slice(0, 25) + "…" : e.text;
    svg += `<text x="${e.x}" y="${e.ly + 4}" font-size="11" fill="var(--text-primary)" stroke="var(--surface-1)" stroke-width="3" paint-order="stroke" stroke-linejoin="round">${esc(tx)}</text>`;
  }
  svg += `<circle class="cur" r="6.5" fill="none" stroke="var(--text-primary)" stroke-width="2" style="display:none"/>`;
  svg += `<circle class="hl" r="6" fill="none" stroke="var(--accent)" stroke-width="2" style="display:none"/>`;
  svg += `<rect x="${M.l}" y="0" width="${pw}" height="${H - M.b}" fill="transparent" style="cursor:${cfg.onPick ? "pointer" : "default"}"/></svg><div class="tip"></div>`;
  el.innerHTML = svg;
  const svgEl = $("svg", el), tip = $(".tip", el), hl = $("circle.hl", el), curEl = $("circle.cur", el);
  const nearest = (ev) => {   // the dot closest to the pointer, within 16 px: no need to land on a 7 px dot
    const r = svgEl.getBoundingClientRect(), k = W / r.width;
    const px = (ev.clientX - r.left) * k, py = (ev.clientY - r.top) * k;
    let best = null, bd = (16 * k) ** 2;
    for (const d of placed) { const dd = (d.x - px) ** 2 + (d.y - py) ** 2; if (dd < bd) { bd = dd; best = d; } }
    return best;
  };
  svgEl.addEventListener("mousemove", (ev) => {
    const d = nearest(ev);
    if (!d) { tip.style.display = "none"; hl.style.display = "none"; return; }
    hl.setAttribute("cx", d.x); hl.setAttribute("cy", d.y); hl.style.display = "";
    tip.innerHTML = cfg.tip(d.p);
    tip.style.display = "block";
    const r = el.getBoundingClientRect(), s = r.width / W;
    tip.style.left = Math.max(0, Math.min(d.x * s + 12, r.width - tip.offsetWidth - 4)) + "px";
    tip.style.top = Math.max(0, d.y * s - tip.offsetHeight - 8) + "px";
  });
  svgEl.addEventListener("mouseleave", () => { tip.style.display = "none"; hl.style.display = "none"; });
  if (cfg.onPick) svgEl.addEventListener("click", (ev) => { const d = nearest(ev); if (d) cfg.onPick(d.p); });
  const handle = {
    stats: st,
    setCur(key) {
      const d = placed.find((x) => x.p.key === key);
      curEl.style.display = d ? "" : "none";
      if (d) { curEl.setAttribute("cx", d.x); curEl.setAttribute("cy", d.y); }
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

// ---- live player sessions: one player's live games in one time control, scored together by the stream
const RESULT_LETTER = { 1: "W", 0: "L", 0.5: "D" };
const clockTime = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "–");
function sessionGames(r, curId) {
  return (r.games || []).map((g) => {
    const playing = g.score == null;
    const t = `${g.side === "w" ? "White" : "Black"} · ${playing ? "no result yet" : g.result}` +
      `${g.acc_mean == null ? "" : ` · accuracy ${fmt(g.acc_mean, 0)}%`}${g.pct_best == null ? "" : ` · best moves ${pct(g.pct_best)}`}` +
      ` · ${g.n_eval_moves} evaluated moves${g.game_id === curId ? " · this game" : ""}`;
    return `<a class="gchip ${g.game_id === curId ? "cur" : ""}" href="#/game/${g.game_id}?side=${g.side}" title="${esc(t)}"><span class="side-dot ${g.side}"></span>${playing ? "▶" : RESULT_LETTER[g.score] || "?"}${g.acc_mean == null ? "" : ` ${fmt(g.acc_mean, 0)}%`}</a>`;
  }).join("");
}
function sessionStatus(r) {
  if (r.closed) return "session over";
  if (r.idle_s == null) return "";
  return r.idle_s < 90 ? "playing now" : `last move ${Math.round(r.idle_s / 60)} min ago`;
}
function sessionRisk(r, rules) {
  const need = rules ? `An alert needs ${rules.min_games}+ games and ${rules.min_moves}+ evaluated moves.` : "";
  if (r.alerted) return `<span class="badge solid-critical" title="Raised a player alert">⚠ player alert</span> ${riskBadge(r.risk, "session ")}`;
  if (!r.enough) return `<span class="badge" title="Too few games or moves to judge yet. ${need}">session ${r.risk == null ? "–" : pct(r.risk)} · early</span>`;
  return riskBadge(r.risk, "session ");
}
const sessionNote = (rules) => `Each chip is one game: <span class="side-dot w"></span>/<span class="side-dot b"></span> colour played, W/L/D the result (▶ still playing) and the accuracy. ` +
  (rules ? `A player alert needs ${rules.min_games}+ games and ${rules.min_moves}+ evaluated moves; a session ends after ${Math.round(rules.gap_s / 60)} idle minutes.` : "");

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
  syncServer(g.now);
  THRESHOLD = (g.live && g.live.alert_threshold) || THRESHOLD;
  const state = {
    ply: g.moves.length ? g.moves[g.moves.length - 1].ply : 0,
    side: sideParam || (g.flagged_sides && g.flagged_sides[0]) || "w",
    flip: false, follow: true, arrow: localStorage.getItem("cw-arrow") !== "off", puzzle: null,
    line: null,   // your own moves on top of the game: a prediction (live) or an analysis line
  };
  state.flip = state.side === "b";
  const isLive = g.source === "live";
  const liveNow = () => isLive && !g.meta.ended;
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
            <div class="line-box" id="p-line" hidden></div>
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
          <span class="muted small">${isLive && !g.meta.ended ? "Move a piece to predict the next move: the board turns light and you are told when the player moves."
            : "Move a piece to try your own line (Stockfish evaluates it)."} Right-click to draw arrows.</span>
        </div>
        <div class="legend" style="margin-top:8px"><span><i class="dia"></i>best move in a hard spot</span><span><u class="eng-u">underlined</u> = engine's top move</span><span>?? blunder</span>${isLive ? "<span>grey italic = eval pending</span>" : ""}</div>
      </div>
      <div class="card" id="g-why"></div>
    </div>
    <div class="card" style="margin-top:16px" id="g-charts"></div>`;
  const board = new Board($("#p-board"), { interactive: true, orientation: state.flip ? "b" : "w", onMove: userMove });
  $$(".play button[data-n]", view).forEach((b) => b.addEventListener("click", (e) => { e.currentTarget.blur(); nav(b.dataset.n); }));
  $("#p-arrow").checked = state.arrow;
  $("#p-arrow").addEventListener("change", (e) => {
    state.arrow = e.target.checked;
    localStorage.setItem("cw-arrow", state.arrow ? "on" : "off");
    position(false);
    if (state.line) evalLine();
  });
  $("#p-engine").addEventListener("click", () => runEngine());
  $("#p-puzzle-btn").addEventListener("click", (e) => { e.currentTarget.blur(); startPuzzle(); });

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

  const lineFen = (L) => (L.i >= 0 ? L.moves[L.i].fen : L.baseFen);
  function position(animate = true) {
    if (state.puzzle) return renderPuzzle();
    const L = state.line;
    const m = g.moves.find((x) => x.ply === state.ply);
    let fen, last, san, cp = null, arrows = [];
    if (L) {
      const cur = L.i >= 0 ? L.moves[L.i] : null;
      fen = lineFen(L);
      last = cur ? cur.uci : L.baseLast;
      san = cur ? cur.san : L.baseSan;
      const ev = L.evals[fen];
      cp = ev ? cpOf(ev) : null;
      if (state.arrow && ev && ev.best) arrows = [{ uci: ev.best, color: ARROW.engine }];
    } else {
      fen = m ? m.fen : g.start_fen || START_FEN;
      last = m && m.uci;
      san = m && m.san;
      cp = cpOf([...g.moves].reverse().find((x) => x.ply <= state.ply && cpOf(x) != null));
      const suggestion = state.arrow ? (m ? m.best_after : g.moves[0] && g.moves[0].engine_best) : null;
      if (suggestion) arrows = [{ uci: suggestion, color: ARROW.engine }];
    }
    board.setOrientation(state.flip ? "b" : "w");
    board.setLight(!!L);
    board.setMovable(true);
    board.set(fen, { lastMove: last, check: checkSq(fen, san), arrows, animate });
    players(fen);
    $("#p-eval").innerHTML = evalBar(cp, state.flip);
    $("#p-detail").innerHTML = L ? lineDetail(L) : m ? moveTip(m) : `<span class="muted">Starting position. Use ◀ ▶ or the arrow keys, or move a piece to try your own line.</span>`;
    const box = $("#p-moves");
    $$(".mv.cur, .mv.base", box).forEach((x) => x.classList.remove("cur", "base"));
    const shown = L ? L.basePly : state.ply;
    const cur = $(`.mv[data-ply="${shown}"]`, box);
    if (cur) { cur.classList.add(L ? "base" : "cur"); keepVisible(box, cur); } else if (!shown) box.scrollTop = 0;
    chartHandles.forEach((h) => h.setCur(shown));
    lineBox();
  }

  function players(fen) {
    const L = state.line;
    const shown = L ? L.basePly : state.ply;
    const est = engineStats(g.moves, shown);
    const mat = material(fen);
    // the real clocks (running) while you follow the live game or predict; otherwise the clocks at that move
    const real = isLive && g.live && (L ? L.live : state.ply === lastPly());
    const past = { w: null, b: null };
    for (const x of g.moves) if (x.ply <= shown && x.clock_s != null) past[x.side] = x.clock_s;
    const toMove = fenTurn(fen);
    const clockHtml = (s) => (real ? liveClockHtml(g.live.clock, s, g.meta.ended)
      : `<span class="clock ${!L && s === toMove ? "on" : ""}">${clock(past[s])}</span>`);
    const pl = (s) => `<span class="pl"><span class="side-dot ${s}"></span><b>${esc(g.sides[s].player)}</b> <span class="muted">${g.sides[s].elo ?? ""}</span> ${liveRisk(s)} ${streakBadge(est[s])}${capsHtml(mat, s)}</span>${clockHtml(s)}`;
    $(state.flip ? "#p-bot" : "#p-top").innerHTML = pl("b");
    $(state.flip ? "#p-top" : "#p-bot").innerHTML = pl("w");
  }

  // ---------------------------------------------------------- your own line: prediction / analysis
  function userMove(mv, how, fenBefore) {
    if (state.puzzle) return submitPuzzle(mv.uci);
    if (!state.line) {
      const m = g.moves.find((x) => x.ply === state.ply);
      const atLive = liveNow() && state.ply === lastPly();
      state.line = { baseFen: fenBefore, basePly: state.ply, baseLast: m && m.uci, baseSan: m && m.san,
        live: liveNow(), atLive, predicting: atLive, moves: [], i: -1, evals: {}, news: [], evalBusy: false };
    }
    const L = state.line;
    L.moves = L.moves.slice(0, L.i + 1);
    L.moves.push(mv);
    L.i = L.moves.length - 1;
    position(false);   // the board already shows the move
    evalLine();
  }
  function evalLine() {
    const L = state.line;
    if (!L) return;
    const fen = lineFen(L);
    if (L.evals[fen]) return;
    L.evalBusy = true;
    clearTimeout(L.evalT);
    L.evalT = setTimeout(async () => {
      try { L.evals[fen] = await engineEval(fen); } catch (_) { /* no eval: the line still works */ }
      L.evalBusy = false;
      if (state.line !== L) return;
      if (lineFen(L) === fen) position(false);
      else evalLine();
    }, 120);
  }
  function exitLine() {
    if (!state.line) return;
    state.line = null;
    board.banner(null);
    position(true);   // pieces slide back to the game (the live position if you were following it)
  }
  function lineDetail(L) {
    const base = L.basePly ? `${Math.ceil(L.basePly / 2)}${L.basePly % 2 ? "." : "…"} ${esc(L.baseSan || "")}` : "the start";
    return `<b>${L.predicting ? "Your prediction" : "Your line"}</b> from ${base}.<br>
      <span class="muted">◀ ▶ step through it · Esc or the button above to leave · right-click to draw arrows.</span>`;
  }
  function lineBox() {
    const box = $("#p-line");
    const L = state.line;
    if (!L) { box.hidden = true; box.innerHTML = ""; return; }
    box.hidden = false;
    const moves = L.moves.map((mv, k) => {
      const ply = L.basePly + 1 + k;
      const no = ply % 2 === 1 ? `${Math.ceil(ply / 2)}.` : k === 0 ? `${Math.ceil(ply / 2)}…` : "";
      return `${no ? `<span class="n">${no}</span>` : ""}<span class="lm ${k === L.i ? "cur" : ""}" data-k="${k}">${esc(mv.san)}</span>`;
    }).join("");
    const ev = L.evals[lineFen(L)];
    const sc = L.live ? predScore(gid) : null;
    box.innerHTML = `
      <div class="lb-head"><b>${L.predicting ? "🔮 Prediction" : "🔍 Analysis"}</b>
        <button class="small" data-lb="exit">${L.live ? "Back to live" : "Back to the game"} <span class="muted">Esc</span></button></div>
      <div class="lb-moves">${moves}</div>
      <div class="small">${ev ? `Stockfish <b>${evalText(ev) || "–"}</b>${ev.pv_san && ev.pv_san.length ? ` <span class="muted">${esc(ev.pv_san.slice(0, 4).join(" "))}</span>` : ""}`
        : L.evalBusy ? '<span class="muted">Stockfish is thinking…</span>' : ""}</div>
      ${L.news.length ? `<div class="lb-alert">${L.news.slice(-3).map((x) => `<div>${x}</div>`).join("")}</div>` : ""}
      ${sc && sc.tries ? `<div class="small muted">Your predictions in this game: <b>${sc.hits} of ${sc.tries}</b> right</div>` : ""}
      ${L.live ? '<div class="small muted">Only you see these moves: the game goes on.</div>' : ""}`;
    $$("[data-lb]", box).forEach((b) => b.addEventListener("click", () => exitLine()));
    $$("[data-k]", box).forEach((s) => s.addEventListener("click", () => { L.i = +s.dataset.k; position(); evalLine(); }));
  }
  // the players moved while you were on your own line: say what they played and whether you called it
  function realMoves(fresh) {
    const L = state.line;
    if (!L || !fresh.length) return;
    let shown = null;
    fresh.forEach((mv, k) => {
      let verdict = "";
      if (k === 0 && L.atLive && L.basePly === mv.ply - 1 && L.moves.length) {   // your first move was the prediction
        const hit = L.moves[0].uci === mv.uci;
        predScore(gid, hit);
        verdict = hit ? `<span class="ok">✓ you predicted it</span>` : `<span class="bad">✗ you had ${esc(L.moves[0].san)}</span>`;
      }
      const txt = `${Math.ceil(mv.ply / 2)}${mv.side === "w" ? "." : "…"} ${esc(mv.san)}`;
      L.news.push(`<b>${esc(g.sides[mv.side].player)}</b> played <b>${txt}</b>${verdict ? " " + verdict : ""}`);
      if (verdict) shown = L.news[L.news.length - 1];
    });
    L.atLive = false;
    board.banner(`<span>${shown || L.news[L.news.length - 1]}</span><button data-bn="live">Back to live</button>`, 7000);
    $("[data-bn]", board.bannerEl).addEventListener("click", () => exitLine());
    Sound.play("alert");
    notifyTitle(`${fresh[fresh.length - 1].san} played`);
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
    const ses = isLive && g.sessions ? g.sessions[s] : null;
    const sesHtml = ses && ses.n_games >= 2 ? `<div class="session-box">
        <div><b>Across ${esc(sd.player)}'s live session</b> <span class="muted small">${esc(ses.speed || "")} · ${ses.n_games} games · ${ses.n_eval_moves} evaluated moves · ${sessionStatus(ses)}</span> ${sessionRisk(ses, g.session_rules)}</div>
        <div style="margin-top:4px">${sessionGames(ses, gid)}</div>
        ${(ses.reasons || []).length && ses.enough ? `<div style="margin-top:4px">${ses.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>` : ""}
        <p class="muted small" style="margin:4px 0 0">The stream scores the live games we watched ${esc(sd.player)} play in a row as one player, the way the batch model scores a month. ${sessionNote(g.session_rules)}</p>
      </div>` : "";
    $("#g-why").innerHTML = `
      <div class="tabs">${["w", "b"].map((x) => `<button data-side="${x}" class="${x === s ? "on" : ""}"><span class="side-dot ${x}"></span>${esc(g.sides[x].player)}${(g.flagged_sides || []).includes(x) ? " ⚑" : ""}</button>`).join("")}</div>
      <div class="why-head">
        <h2 style="margin:0">Why ${esc(sd.player)} ${flagged ? "was flagged" : "is on screen"}</h2>
        ${sc && sc.risk != null ? `${riskBadge(sc.risk, "live risk ")}<span class="muted small">at move ${Math.ceil(sc.ply / 2)} · ${esc(sc.model_version || "")}</span>` : ""}
        ${q ? `${riskBadge(q.risk_score, "player risk ")}<span class="muted small">${esc(q.speed)} ${esc(q.month)}${q.rank ? ` · rank ${q.rank}` : ""} · ${q.n_games} games</span>` : ""}
        ${q ? labelBadge(q.label, q.disabled) : ""}
        <a class="small" href="#/player/${encodeURIComponent(sd.player)}">player page ›</a>
      </div>
      ${q && q.reasons && q.reasons.length ? `<div style="margin-top:6px"><span class="muted small">Across the month: </span>${q.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>` : ""}
      ${sc && sc.reasons && sc.reasons.length ? `<div style="margin-top:4px"><span class="muted small">Live model: </span>${sc.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>` : ""}
      ${sesHtml}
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
      state.side = b.dataset.side;
      state.flip = state.side === "b";
      why(); charts(); position(false);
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
    const tColor = `var(--series-${state.side === "w" ? 1 : 2})`, tEdges = g.difficulty_edges || DIFF_EDGES;
    const tCurve = (g.think_curves || {})[state.side] || null;
    box.innerHTML = `
      <div class="chart-title"><b>White's win chance by move</b><div class="legend"><span><i class="dia"></i>${sideName(state.side)}: best move in a hard spot</span><span>blue line = current move</span></div></div>
      <div class="chart" id="c-win"></div>
      <div class="chart-title"><b>Accuracy of each move</b><div class="legend"><span><i style="background:var(--series-1)"></i>${sideName("w")} (White)</span><span><i style="background:var(--series-2)"></i>${sideName("b")} (Black)</span><span>faded = the other side</span></div></div>
      <div class="chart" id="c-acc"></div>
      <div class="chart-title"><b>Time spent on each move (seconds)</b><div class="legend"><span><i style="background:var(--series-1)"></i>White</span><span><i style="background:var(--series-2)"></i>Black</span><span>▲ = longer than the scale</span></div></div>
      <div class="chart" id="c-think"></div>
      <div class="chart-title"><b>Think time vs difficulty: ${sideName(state.side)}</b><div class="legend">${thinkLegend(g.sides[state.side].player, tColor, !!tCurve)}</div></div>
      <p class="small chart-note" id="c-tvd-sum"></p>
      <div class="chart" id="c-tvd"></div>
      <details class="tbl" ${tableOpen ? "open" : ""}><summary>Move table (all numbers)</summary><div class="scroll"><table class="t small">
        <thead><tr><th class="num">Move</th><th>Side</th><th>SAN</th><th class="num">Eval</th><th class="num">Accuracy</th><th class="num">Loss (cp)</th><th class="num">Think (s)</th><th class="num">Difficulty</th><th class="num">Clock</th><th>Tags</th></tr></thead>
        <tbody>${ms.map((m) => `<tr class="click" data-ply="${m.ply}"><td class="num">${Math.ceil(m.ply / 2)}</td><td><span class="side-dot ${m.side}"></span></td><td>${esc(m.san)}</td><td class="num">${evalText(m)}</td><td class="num">${fmt(m.accuracy)}</td><td class="num">${fmt(m.cp_loss, 0)}</td><td class="num">${fmt(m.think_s)}</td><td class="num">${fmt(m.swing)}</td><td class="num">${clock(m.clock_s)}</td><td>${(m.tags || []).map((t) => TAG_TXT[t] || t).join(", ")}${m.suspicious ? ' <span class="flagtxt">◆</span>' : ""}</td></tr>`).join("")}</tbody></table></div></details>`;
    const shown = state.line ? state.line.basePly : state.ply;
    const common = { moves: ms, cur: shown, side: state.side, onPick: goto, tip: moveTip };
    const tvd = thinkChart($("#c-tvd"), {
      points: ms.filter((m) => m.side === state.side).map((m) => ({ swing: m.swing, think: m.think_s, key: m.ply, seed: m.ply, m })),
      edges: tEdges, curve: tCurve, color: tColor, name: g.sides[state.side].player, cur: shown,
      tip: (p) => `${moveTip(p.m)}<br><span class="muted">difficulty: the opponent's move moved the win chance ${fmt(p.swing)} points</span>`,
      onPick: (p) => goto(p.m.ply) });
    $("#c-tvd-sum").innerHTML = thinkSentence(g.sides[state.side].player, tvd.stats, tEdges);
    chartHandles = [
      plyChart($("#c-win"), { ...common, kind: "line", height: 170, yMax: 100, yMin: 0, yTicks: [0, 25, 50, 75, 100], yFmt: (t) => t + "%", mid: 50,
        value: (m) => { const cp = cpOf(m); return cp == null ? null : winPct(cp); } }),
      plyChart($("#c-acc"), { ...common, kind: "bar", height: 120, yMax: 100, yMin: 0, yTicks: [0, 50, 100], value: (m) => m.accuracy }),
      plyChart($("#c-think"), { ...common, kind: "bar", height: 110, yMax: tMax, yMin: 0, yTicks: [0, Math.round(tMax / 2), tMax], clipAt: true, value: (m) => m.think_s }),
      tvd,
    ];
    $$("tr[data-ply]", box).forEach((tr) => tr.addEventListener("click", () => goto(+tr.dataset.ply)));
  }

  function goto(p) {
    if (state.line) { state.line = null; board.banner(null); }
    state.ply = p;
    state.follow = p === lastPly();
    position();
  }
  function nav(n) {
    if (n === "flip") { state.flip = !state.flip; position(false); return; }
    const L = state.line;
    if (L) {   // inside your line: step through it; going back past its first move returns to the game
      if (n === "prev") { if (L.i > 0) { L.i -= 1; position(); evalLine(); } else exitLine(); return; }
      if (n === "next") { if (L.i < L.moves.length - 1) { L.i += 1; position(); evalLine(); } return; }
      exitLine();
    }
    const plies = g.moves.map((m) => m.ply);
    const i = plies.indexOf(state.ply);
    if (n === "first") goto(0);
    else if (n === "last") goto(lastPly());
    else if (n === "prev") goto(i > 0 ? plies[i - 1] : 0);
    else if (n === "next") goto(i < 0 ? plies[0] ?? 0 : plies[Math.min(plies.length - 1, i + 1)]);
  }
  // ---------------------------------------------------------- engine pass for stored games
  function toolsState() {
    const has = g.moves.some((m) => m.engine_best != null);
    $("#p-engine").hidden = has || isLive || !g.moves.length;
  }
  async function runEngine() {
    const btn = $("#p-engine");
    btn.disabled = true;
    btn.textContent = "Stockfish is thinking…";
    try {
      await post(`/api/game/${gid}/engine`, {});
      g = await api(`/api/game/${gid}`);
      notation(); why(); charts(); position(false); toolsState();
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
      if (state.line) { state.line = null; board.banner(null); lineBox(); }
      state.puzzle = { items: d.puzzles, i: 0, results: [], grade: null, busy: false, player: d.player, shown: -1 };
      $(".side-col").classList.add("puzzling");
      renderPuzzle();
    } catch (e) { toast("Could not start: " + e.message); }
  }
  function exitPuzzle() {
    state.puzzle = null;
    $(".side-col").classList.remove("puzzling");
    position(false);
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
    const fresh = P.shown !== P.i;   // a new position: no sliding from the previous one
    P.shown = P.i;
    puzzlePlayers(it, flip);
    $("#p-eval").innerHTML = evalBar(null, flip);
    board.setOrientation(flip ? "b" : "w");
    board.setLight(false);
    const G = P.grade;
    if (P.busy) { /* your move stays on the board while Stockfish checks it */ }
    else if (!G) board.set(it.fen, { lastMove: prev && prev.uci, check: checkSq(it.fen, prev && prev.san), arrows: [], animate: !fresh });
    else if (G.found || G.gaveUp) board.set(played.fen, { lastMove: played.uci, check: checkSq(played.fen, played.san), arrows: [{ uci: played.uci, color: ARROW.played }] });
    else board.set(it.fen, { lastMove: prev && prev.uci, arrows: [{ uci: P.lastUci, color: ARROW.wrong }, { uci: played.uci, color: ARROW.played }] });
    board.setMovable(!G && !P.busy);
    const who = it.to_move === "w" ? "White" : "Black";
    let body;
    if (P.busy) body = `<p class="muted">Checking with Stockfish…</p>`;
    else if (!G) {
      body = `<p><b>${who} to move.</b> Find the move <b>${esc(P.player)}</b> played here (move ${Math.ceil(it.ply / 2)}).</p>
        <p class="muted small">Drag or click a piece to its square. The last move is highlighted.</p>
        <button data-pz="reveal" class="small">Show me</button>`;
    } else {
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
    board.setMovable(false);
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
    if (a === "again") { Object.assign(P, { i: 0, results: [], grade: null, shown: -1 }); return renderPuzzle(); }
    if (a === "next") { P.i += 1; P.grade = null; P.lastUci = null; return renderPuzzle(); }
    if (a === "reveal") return submitPuzzle(null);
  }
  async function submitPuzzle(uci) {
    const P = state.puzzle, it = P.items[P.i];
    const played = g.moves.find((m) => m.ply === it.ply);
    P.busy = true;
    P.lastUci = uci;
    renderPuzzle();
    try {
      const G = await post("/api/puzzle/grade", { fen: it.fen, uci: uci || played.uci, played: played.uci });
      if (!uci) { G.found = false; G.gaveUp = true; }
      P.grade = G;
      P.results.push({ found: G.found, engine: G.played_is_best, only: G.only_move && G.played_is_best });
    } catch (e) { toast("Stockfish check failed: " + e.message); }
    P.busy = false;
    if (state.puzzle === P) renderPuzzle();
  }

  // ---------------------------------------------------------- live: moves as they happen
  let es = null, lastSig = null, refreshing = false, again = false, soundPly = lastPly();
  function moveSound(ply, capture) {
    if (ply > soundPly) { soundPly = ply; Sound.play(capture ? "capture" : "move"); }
  }
  let waitT = null;
  async function refresh() {
    if (board.busy()) { clearTimeout(waitT); waitT = setTimeout(refresh, 200); return; }   // you hold a piece
    if (refreshing) { again = true; return; }
    refreshing = true;
    try {
      const n = await api(`/api/game/${gid}`);
      syncServer(n.now);
      const before = lastPly();
      const changed = JSON.stringify(n.moves) !== JSON.stringify(g.moves);
      g = n;
      const fresh = g.moves.filter((m) => m.ply > before);
      if (state.follow) state.ply = lastPly();
      head();
      if (changed) { notation(); charts(); toolsState(); }
      if (fresh.length && state.line) realMoves(fresh);
      else if (fresh.length && state.follow && !state.puzzle) moveSound(lastPly(), (fresh[fresh.length - 1].san || "").includes("x"));
      if (!state.puzzle) position(true);
      if (!$("#g-why textarea:focus")) why();
      if (g.meta.ended && es) { es.close(); es = null; }
    } catch (e) { console.warn("game refresh failed; the next event retries:", e); }
    refreshing = false;
    if (again) { again = false; refresh(); }
  }
  function onLiveState(st) {
    if (st.missing) return;
    syncServer(st.now);
    if (g.live) g.live.clock = st.clock;
    // move the board at once (the Kafka tail); the move list and evals follow with the refresh
    if (st.ply > lastPly() && state.follow && !state.line && !state.puzzle && st.fen && st.fen !== board.fen && !board.busy()) {
      const n0 = fenPieces(board.fen).size;
      board.set(st.fen, { lastMove: st.last_uci, arrows: [], animate: true });
      moveSound(st.ply, fenPieces(st.fen).size < n0);
    }
    const sig = [st.ply, st.eval_ply, st.risk_w, st.risk_b, st.ended, (st.alerted || []).join()].join("|");
    if (sig !== lastSig) { lastSig = sig; refresh(); }
  }

  const keys = (e) => {
    if (e.target.matches("textarea,input,select")) return;
    if (e.key === "Escape") { if (state.line) { e.preventDefault(); exitLine(); } return; }
    if (state.puzzle) return;
    const k = { ArrowLeft: "prev", ArrowRight: "next", Home: "first", End: "last", ArrowUp: "first", ArrowDown: "last" }[e.key];
    if (k) { e.preventDefault(); nav(k); }
  };
  document.addEventListener("keydown", keys);
  cleanup.push(() => document.removeEventListener("keydown", keys));
  head(); notation(); why(); charts(); position(false); toolsState();
  if (puzzleParam) startPuzzle();
  let rt = null;
  const onResize = () => { clearTimeout(rt); rt = setTimeout(charts, 150); };
  window.addEventListener("resize", onResize);
  cleanup.push(() => window.removeEventListener("resize", onResize));

  if (liveNow()) {
    es = new EventSource(`/api/live/stream?ids=${gid}`);
    es.onmessage = (ev) => onLiveState(JSON.parse(ev.data));
    const slow = setInterval(() => { if (!es || es.readyState === 2) refresh(); }, 10000);   // if the stream drops
    cleanup.push(() => { clearInterval(slow); clearTimeout(waitT); if (es) es.close(); });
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
        <div class="why-head"><h2>${esc(sp.speed)}</h2><span class="big">${riskPct(sp.risk_score)}</span>
          ${sp.above ? `<span class="badge critical">⚠ above the alert threshold (${(d.threshold * 100).toFixed(0)}%)</span>` : `<span class="badge">below the alert threshold (${(d.threshold * 100).toFixed(0)}%)</span>`}
          <span class="muted">${sp.n_games} games (${sp.n_eval_games} with evals) · rating band ${sp.band ?? "?"}</span></div>
        <div>${(sp.reasons || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("") || '<span class="muted small">no single feature stands out</span>'}</div>
        ${sp.explain ? whyBlock(sp.explain, d.threshold, `inv-${sp.speed}`) : ""}
        <h3>Compared with players of the same rating and time control</h3>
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
    (d.speeds || []).forEach((sp) => { const el = $(`[data-why="inv-${sp.speed}"]`, $("#inv-body")); if (el) whyChart(el, sp.explain, d.threshold); });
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
  } catch (e) { console.warn("recent investigations failed:", e); }
}

// ------------------------------------------------------------------ live
const SEL_KEY = "cw-live-selected";
async function liveView(view) {
  let selected = JSON.parse(localStorage.getItem(SEL_KEY) || "[]");
  let arrowsOn = localStorage.getItem("cw-live-arrow") !== "off";
  let rows = [];
  const states = {};
  let cards = {};   // game id -> {el, board, st, line, lastPly, liveFen}
  let es = null;
  view.innerHTML = `
    <h1>Live</h1>
    <p class="muted">Games the live pipeline follows: Lichess TV channels, watchlist players and games you ask for. Tick games to watch them side by side: pieces move as Lichess sends each move, evals and risk scores follow a few seconds later.
      <b>Move a piece on any board to predict the next move</b>: the board turns light, and you are told what the player really played.</p>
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
        <h2 style="margin-top:14px">Players across games <span class="muted small" id="lp-count"></span></h2>
        <p class="muted small">One game is weak evidence. The stream keeps each player's live games in one time control together (Spark state per player) and scores them like a player's month in the batch data.</p>
        <div class="filters" style="margin:4px 0 8px"><label class="small"><input type="checkbox" id="lp-single"> show players with one game</label></div>
        <div class="livelist short"><table class="t" id="lp"><tbody><tr><td class="empty">Loading…</td></tr></tbody></table></div>
        <p class="muted small" id="lp-note"></p>
      </div>
      <div><div class="boards" id="boards"></div></div>
    </div>`;
  let players = [], prules = null;

  async function loadList() {
    loadPlayers();
    try {
      const d = await api("/api/live/games");
      rows = d.rows;
      $("#status").innerHTML = d.kafka ? `<span class="pulse"></span>live feed connected` : `live feed offline (Kafka down?)`;
      drawList();
    } catch (e) { $("#lv tbody").innerHTML = `<tr><td class="empty">${esc(e.message)}</td></tr>`; }
  }
  async function loadPlayers() {
    try {
      const d = await api("/api/live/players");
      players = d.rows;
      prules = d.rules;
      drawPlayers();
    } catch (e) { if ($("#lp")) $("#lp tbody").innerHTML = `<tr><td class="empty">${esc(e.message)}</td></tr>`; }
  }
  function drawPlayers() {
    if (!$("#lp")) return;
    const single = $("#lp-single").checked;
    const multi = players.filter((r) => r.n_games >= 2);
    const vis = single ? players : multi;
    $("#lp-count").textContent = `${multi.length} with 2+ games`;
    $("#lp-note").innerHTML = sessionNote(prules);
    $("#lp tbody").innerHTML = vis.length ? vis.map((r) => `
      <tr class="${r.alerted ? "alert-row" : ""}"><td><a href="#/player/${encodeURIComponent(r.player)}"><b>${esc(r.player)}</b></a> <span class="muted small">${esc(r.speed || "")}</span>
        <div>${sessionGames(r)}</div>
        <div class="muted small">${r.n_games} ${r.n_games === 1 ? "game" : "games"} · ${r.n_eval_moves} moves · ${sessionStatus(r)}</div>
        ${(r.reasons || []).length && r.enough ? `<div>${r.reasons.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>` : ""}</td>
      <td class="num" style="vertical-align:top">${sessionRisk(r, prules)}</td></tr>`).join("")
      : `<tr><td class="empty">${players.length ? "Nobody has two live games yet: tick “show players with one game”." : "No live player sessions in the last 3 hours."}</td></tr>`;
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
    es.onmessage = (ev) => {
      const st = JSON.parse(ev.data);
      syncServer(st.now);
      states[st.game_id] = st;
      drawBoard(st.game_id);
    };
  }
  function drawBoards() {
    const box = $("#boards");
    cards = {};
    box.innerHTML = selected.length ? selected.map((id) => `<div class="mini" id="mb-${id}"><div class="empty">Waiting for ${id}…</div></div>`).join("")
      : `<div class="card empty">Tick games on the left to watch them here.</div>`;
    selected.forEach(drawBoard);
  }

  // Each card is built once; updates touch only its parts, and the board takes its size from CSS.
  function drawBoard(id) {
    const el = document.getElementById("mb-" + id);
    const st = states[id];
    if (!el || !st) return;
    if (st.missing) {
      el.innerHTML = `<div class="empty">${id}: not in the live feed (yet).<br><button data-x="${id}">remove</button></div>`;
      delete cards[id];
      bindX(el);
      return;
    }
    let C = cards[id];
    if (!C) {
      el.innerHTML = `<div class="players" data-p="b"></div>
        <div class="board-wrap"><div class="evalslot"></div><div class="board-box"></div></div>
        <div class="players" data-p="w"></div>
        <div class="predict-strip" hidden></div>
        <div class="reason"></div>
        <div class="foot"><span class="muted"></span>
        <span><a href="#/game/${id}">details ›</a> · <a href="https://lichess.org/${id}" target="_blank" rel="noopener">Lichess ↗</a> · <a href="javascript:void 0" data-x="${id}" title="stop watching">✕</a></span></div>`;
      bindX(el);
      C = cards[id] = { el, line: null, lastPly: null, liveFen: null };
      C.board = new Board($(".board-box", el), { interactive: true, onMove: (mv, how, before) => cardMove(id, mv, before) });
    }
    const prevPly = C.lastPly, prevFen = C.liveFen;
    C.st = st;
    const cp = st.mate != null && st.mate !== 0 ? (st.mate > 0 ? 1000 : -1000) : st.eval_cp;
    const worst = (st.risk_b ?? 0) > (st.risk_w ?? 0) ? "b" : "w";
    const reasons = (worst === "w" ? st.reasons_w : st.reasons_b) || [];
    const mat = material(st.fen);
    const pl = (s) => `<span><span class="side-dot ${s}"></span><b>${esc(s === "w" ? st.white : st.black)}</b> <span class="muted">${(s === "w" ? st.white_elo : st.black_elo) ?? ""}</span> ${riskBadge(s === "w" ? st.risk_w : st.risk_b)} ${streakBadge(st.engine && st.engine[s])}${capsHtml(mat, s, false)}</span>${liveClockHtml(st.clock, s, st.ended)}`;
    el.classList.toggle("alert", (st.alerted || []).length > 0);
    setIn(el, '[data-p="b"]', pl("b"));
    setIn(el, '[data-p="w"]', pl("w"));
    if (!C.line && C.board.busy()) {   // you hold a piece: the board waits; a move you make becomes a prediction
      clearTimeout(C.retry);
      C.retry = setTimeout(() => drawBoard(id), 200);
      return;
    }
    if (!C.line) {
      const arrow = arrowsOn && st.best_after && !st.ended ? st.best_after : null;
      C.board.set(st.fen, { lastMove: st.last_uci, arrows: arrow ? [{ uci: arrow, color: ARROW.engine }] : [], animate: true });
      setIn(el, ".evalslot", evalBar(cp));
    } else if (prevPly != null && st.ply > prevPly) {
      cardAlert(id, C, prevFen, prevPly);   // you are predicting: the board stays on your line
    }
    C.lastPly = st.ply;
    C.liveFen = st.fen;
    // a newly evaluated move that was the engine's top choice: flash the board
    if (st.eval_ply && el.dataset.evalPly && +st.eval_ply > +el.dataset.evalPly && st.last_match === true && !C.line) {
      const bb = $(".board-box", el);
      bb.classList.remove("flash");
      void bb.offsetWidth;
      bb.classList.add("flash");
      bb.dataset.label = "⚡ engine move";
    }
    if (st.eval_ply) el.dataset.evalPly = st.eval_ply;
    setIn(el, ".reason", reasons.length ? `${esc(worst === "w" ? st.white : st.black)}: ${reasons.map(esc).join(" · ")}` : "");
    setIn(el, ".foot > span.muted", `${esc(st.speed || "")} · move ${Math.ceil((st.ply || 0) / 2)}${st.eval_ply ? ` · eval at ${Math.ceil(st.eval_ply / 2)}` : ""}${st.ended ? ` · finished ${esc(st.result || "")}` : ""}`);
  }
  function bindX(el) { $$("[data-x]", el).forEach((a) => a.addEventListener("click", () => { toggle(a.dataset.x, false); drawList(); })); }

  // ---------------------------------------------------------- predicting on a card
  const cardFen = (C) => (C.line.moves.length ? C.line.moves[C.line.moves.length - 1].fen : C.line.baseFen);
  function cardMove(id, mv, before) {
    const C = cards[id];
    if (!C) return;
    if (!C.line) {
      const atLive = !C.st.ended && before === C.liveFen;
      C.line = { baseFen: before, basePly: C.lastPly, atLive, predicting: atLive, moves: [], evals: {}, news: [] };
      C.board.setLight(true);
    }
    C.line.moves.push(mv);
    strip(id);
    cardEval(id);
  }
  function cardUndo(id) {
    const C = cards[id];
    if (!C || !C.line) return;
    C.line.moves.pop();
    if (!C.line.moves.length) return cardExit(id);
    const m = C.line.moves[C.line.moves.length - 1];
    C.board.set(m.fen, { lastMove: m.uci, check: checkSq(m.fen, m.san), arrows: [] });
    strip(id);
    cardEval(id);
  }
  function cardExit(id) {
    const C = cards[id];
    if (!C || !C.line) return;
    C.line = null;
    C.board.setLight(false);
    C.board.banner(null);
    strip(id);
    drawBoard(id);   // slides back to the live position
  }
  async function cardEval(id) {
    const C = cards[id];
    if (!C || !C.line) return;
    const L = C.line, fen = cardFen(C);
    if (!L.evals[fen]) {
      try { L.evals[fen] = await engineEval(fen); } catch (_) { return; }
    }
    if (C.line !== L || cardFen(C) !== fen) return;
    const ev = L.evals[fen];
    setIn(C.el, ".evalslot", evalBar(cpOf(ev)));
    C.board.setArrows(arrowsOn && ev.best ? [{ uci: ev.best, color: ARROW.engine }] : []);
    strip(id);
  }
  function strip(id) {
    const C = cards[id], s = $(".predict-strip", C.el);
    if (!C.line) { s.hidden = true; s.innerHTML = ""; return; }
    const L = C.line, ev = L.evals[cardFen(C)];
    const sc = predScore(id);
    s.hidden = false;
    s.innerHTML = `<span class="ps-tag">${L.predicting ? "🔮" : "🔍"}</span><span class="ps-moves" title="your line">${L.moves.map((m) => esc(m.san)).join(" ")}</span>
      <span class="ps-eval">${ev ? esc(evalText(ev)) : ""}</span>
      <span class="ps-btns"><button class="small" data-ps="undo" title="Take back your last move">↶</button><button class="small" data-ps="live" title="Back to the live position (Esc)">⟲ live</button></span>
      ${L.news.slice(-2).map((n) => `<div class="ps-alert">${newsHtml(n)}</div>`).join("")}${sc.tries ? `<div class="ps-score muted">predictions here: ${sc.hits} of ${sc.tries} right</div>` : ""}`;
    $$("[data-ps]", s).forEach((b) => b.addEventListener("click", () => (b.dataset.ps === "undo" ? cardUndo(id) : cardExit(id))));
  }
  const newsHtml = (n) => `${n.text || "…"}${n.verdict ? " " + n.verdict : ""}`;
  async function cardAlert(id, C, prevFen, prevPly) {
    const st = C.st, L = C.line, n = st.ply - prevPly;
    const entry = { text: null, verdict: "" };
    if (L.atLive && L.basePly === prevPly && L.moves.length && n === 1) {   // your first move was the prediction
      const hit = L.moves[0].uci === st.last_uci;
      predScore(id, hit);
      entry.verdict = hit ? `<span class="ok">✓ called it</span>` : `<span class="bad">✗ you had ${esc(L.moves[0].san)}</span>`;
    }
    L.atLive = false;
    L.news.push(entry);
    let san = null;
    if (n === 1 && prevFen && st.last_uci) {
      try { const mv = (await legalMoves(prevFen)).find((m) => m.uci === st.last_uci); san = mv ? mv.san : null; } catch (_) { /* uci only */ }
    }
    if (C.line !== L || cards[id] !== C) return;
    const side = n === 1 ? fenTurn(prevFen) : null;
    const who = side ? esc(side === "w" ? st.white : st.black) : "";
    const txt = san ? `${Math.ceil(st.ply / 2)}${side === "w" ? "." : "…"} ${esc(san)}` : n === 1 ? esc(st.last_uci) : `${n} moves`;
    entry.text = `${who ? `<b>${who}</b> played ` : ""}<b>${txt}</b>`;
    C.board.banner(`<span>${newsHtml(entry)}</span><button data-bn="1">⟲ live</button>`, 6000);
    $("[data-bn]", C.board.bannerEl).addEventListener("click", () => cardExit(id));
    strip(id);
    Sound.play("alert");
    notifyTitle(`${san || "a move"} played`);
  }

  const keys = (e) => {
    if (e.key === "Escape" && !e.target.matches("textarea,input,select")) Object.keys(cards).forEach(cardExit);
  };
  document.addEventListener("keydown", keys);
  cleanup.push(() => document.removeEventListener("keydown", keys));

  $("#lv-ended").addEventListener("change", drawList);
  $("#lp-single").addEventListener("change", drawPlayers);
  $("#lv-arrow").checked = arrowsOn;
  $("#lv-arrow").addEventListener("change", (e) => {
    arrowsOn = e.target.checked;
    localStorage.setItem("cw-live-arrow", arrowsOn ? "on" : "off");
    selected.forEach((id) => (cards[id] && cards[id].line ? cardEval(id) : drawBoard(id)));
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

// ------------------------------------------------------------------ settings, theme, start
(function settings() {
  const sel = $("#pieceset");
  const cur = usePieceSet(localStorage.getItem("cw-pieces") || "fresca");
  sel.innerHTML = Object.entries(PIECE_SETS).map(([k, t]) => `<option value="${k}" ${k === cur ? "selected" : ""} title="${esc(t)}">${k}</option>`).join("");
  sel.addEventListener("change", () => usePieceSet(sel.value));
  const snd = $("#sound");
  const draw = () => {
    snd.textContent = Sound.on ? "🔊" : "🔇";
    snd.title = Sound.on ? "Sound on: moves and alerts (click to mute)" : "Sound off (click to turn on)";
  };
  draw();
  snd.addEventListener("click", () => {
    Sound.on = !Sound.on;
    localStorage.setItem("cw-sound", Sound.on ? "on" : "off");
    draw();
    if (Sound.on) { Sound.unlock(); Sound.play("move"); }
  });
})();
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
