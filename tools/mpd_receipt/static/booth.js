// MPD218 x duck booth page. Polls /state.json and /frame.jpg; draws nothing it is not told.
// Operator keys: M = MIDI monitor, R = reprint failed receipts, E = end the play, F = full screen.
"use strict";

const MOOD_SAY = { happy: "うれしい！", sleepy: "ねむい…", curious: "なんだろう？", surprised: "びっくり！" };
const LANE_X = 860;
const LANE_Y0 = 30;
const LANE_DY = 50;
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
let last = null;
let lanesDrawn = "";

// ------------------------------------------------------------- duck's-eye dots
// The server turns the frame upright (--camera-rotate, 90 by default). One square dot per
// camera pixel (at most 64 a side), as large as fits a 576x448 box, centred in the column:
// the real camera's 64x64 -> 7 px dots (448x448), 64x48 -> 9 px (576x432), 48x64 -> 7 px (336x448).
const EYE_BOX_W = 576;
const EYE_BOX_H = 448;
const EYE_MAX = 64;
const eyeCanvas = $("eye");
const eye = eyeCanvas.getContext("2d");
const src = document.createElement("canvas");
const srcCtx = src.getContext("2d", { willReadFrequently: true });
const BAYER = [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]];
let frameOk = false;
let grid = null; // {cols, rows, dot}

function eyeGrid(width, height) {
  const scale = Math.min(1, EYE_MAX / Math.max(width, height, 1));
  const cols = Math.max(1, Math.round(width * scale));
  const rows = Math.max(1, Math.round(height * scale));
  if (!grid || grid.cols !== cols || grid.rows !== rows) {
    const dot = Math.max(2, Math.min(9, Math.floor(EYE_BOX_W / cols), Math.floor(EYE_BOX_H / rows)));
    grid = { cols, rows, dot };
    src.width = cols; src.height = rows;
    eyeCanvas.width = cols * dot; eyeCanvas.height = rows * dot;
    eyeCanvas.style.marginLeft = `${Math.max(0, Math.floor((EYE_BOX_W - cols * dot) / 2))}px`;
  }
  return grid;
}

function drawDots(img) {
  // Without a frame, keep the last grid (before any frame: the real camera's 64x64)
  const { cols, rows, dot } = img ? eyeGrid(img.width, img.height) : (grid || eyeGrid(64, 64));
  eye.fillStyle = "#10131a";
  eye.fillRect(0, 0, eyeCanvas.width, eyeCanvas.height);
  if (img) {
    srcCtx.drawImage(img, 0, 0, cols, rows);
  }
  const d = img ? srcCtx.getImageData(0, 0, cols, rows).data : null;
  for (let y = 0; y < rows; y++) {
    for (let x = 0; x < cols; x++) {
      let lit = false;
      if (d) {
        const i = (y * cols + x) * 4;
        const v = Math.min(255, (0.3 * d[i] + 0.59 * d[i + 1] + 0.11 * d[i + 2]) * 1.6);
        lit = v > (BAYER[y % 4][x % 4] + 0.5) * 16;
      }
      eye.fillStyle = lit ? "#f2d79a" : (d ? "#1f4a4c" : "#1a2230");
      eye.fillRect(x * dot + 1, y * dot + 1, dot - 2, dot - 2);
    }
  }
}

function pullFrame() {
  fetch("/frame.jpg", { cache: "no-store" }).then((r) => {
    if (r.status !== 200) throw new Error("no frame");
    return r.blob();
  }).then(createImageBitmap).then((bmp) => {
    frameOk = true;
    drawDots(bmp);
  }).catch(() => {
    if (frameOk) { frameOk = false; }
    drawDots(null);
  }).finally(() => setTimeout(pullFrame, 100));
}

// ------------------------------------------------------------------ pads
function buildGrid(pads) {
  const grid = $("grid");
  grid.innerHTML = "";
  // pads come bottom row first; the screen shows them as the device lays them out
  for (let row = pads.length - 1; row >= 0; row--) {
    pads[row].forEach((label, col) => {
      const el = document.createElement("div");
      el.className = "pad";
      el.dataset.pad = String(row * 4 + col);
      el.dataset.row = String(row);
      el.textContent = label;
      grid.appendChild(el);
    });
  }
}

function drawPads(s) {
  if (!$("grid").children.length) buildGrid(s.pads);
  for (const el of $("grid").children) {
    const pad = Number(el.dataset.pad);
    const row = Number(el.dataset.row);
    const degraded = s.duck.status === "paused" || s.duck.status === "fallen";
    el.classList.toggle("on", s.active_pads.includes(pad));
    el.classList.toggle("off", (row === 3 && !s.walk_allowed) || (degraded && row !== 2));
    const hit = s.last_pad && s.last_pad.pad === pad;
    el.classList.toggle("hit", !!hit);
    el.classList.toggle("no", !!hit && !s.last_pad.accepted);
  }
}

// ------------------------------------------------------------------ score
function drawScore(s) {
  const svg = $("score");
  const key = s.lanes.join(",");
  if (lanesDrawn !== key) {
    let g = "";
    s.lanes.forEach((name, i) => {
      const y = LANE_Y0 + i * LANE_DY;
      g += `<line x1="0" x2="${LANE_X}" y1="${y}" y2="${y}"/><text x="-16" y="${y + 10}">${esc(name)}</text>`;
    });
    svg.innerHTML = `<g>${g}</g><g id="dots"></g>`;
    lanesDrawn = key;
  }
  const span = s.play_s || 90;
  let dots = "";
  for (const [t, lane, ok] of s.hits) {
    const x = Math.min(LANE_X, (t / span) * LANE_X);
    const y = LANE_Y0 + lane * LANE_DY;
    dots += ok ? `<circle cx="${x.toFixed(1)}" cy="${y}" r="13"/>` : `<circle class="no" cx="${x.toFixed(1)}" cy="${y}" r="11"/>`;
  }
  $("dots").innerHTML = dots;
}

// ------------------------------------------------------------------ text
function drawText(s) {
  const say = $("say");
  const degraded = s.duck.status === "paused" || s.duck.status === "fallen";
  $("rest").hidden = !(degraded && s.state === "play");
  if (s.state === "idle") {
    say.textContent = "あそぼう！";
    say.className = "say";
  } else if (s.state === "print") {
    say.textContent = "ありがとう！";
    say.className = "say";
  } else {
    say.textContent = MOOD_SAY[s.mood] || "…";
    say.className = "say";
  }

  const bar = $("bar");
  if (s.state === "play") {
    bar.style.width = `${(100 * s.elapsed / s.play_s).toFixed(1)}%`;
    bar.parentElement.classList.toggle("last", s.remaining <= 10);
    $("left").textContent = `のこり ${Math.ceil(s.remaining)} びょう`;
    $("count").textContent = `${s.count} かい`;
  } else if (s.state === "print") {
    bar.style.width = "100%";
    bar.parentElement.classList.remove("last");
    $("left").textContent = "おしまい";
    $("count").textContent = `${s.count} かい`;
  } else {
    bar.style.width = "0";
    bar.parentElement.classList.remove("last");
    $("left").textContent = "パッドを たたくと はじまるよ";
    $("count").textContent = `${Math.round(s.play_s)} びょう`;
  }

  const h = $("handoff");
  if (s.state === "print" && s.handoff) {
    const no = `No.${String(s.handoff.number).padStart(4, "0")}`;
    if (s.handoff.later) {
      h.innerHTML = `${no} は あとで わたすね<small>かかりの人に この ばんごうを いってね</small>`;
    } else if (s.handoff.state === "done") {
      h.innerHTML = `${no} の にっき、できたよ<small>プリンタから とってね</small>`;
    } else {
      h.innerHTML = `${no} の にっきを かいてるよ<small>プリンタから でてくるよ</small>`;
    }
    h.hidden = false;
  } else {
    h.hidden = true;
  }
}

// ------------------------------------------------------------- operator line
function drawOps(s) {
  const d = s.duck;
  const duckText = { offline: "duck: つながっていない", ok: "duck: ok", paused: "duck: いちじていし", fallen: "duck: ころんだ" };
  $("opsDuck").textContent = `${duckText[d.status] || d.status}${d.source ? " / " + d.source : ""} / ${s.walk_allowed ? "あるく OK" : "くび だけ"}`;
  $("opsMidi").textContent = s.midi.port ? `MIDI: ${s.midi.port}` : `MIDI: ${s.midi.error || "-"}`;
  const p = s.printer;
  const parts = [`プリンタ: ${p.via || "-"}`];
  if (p.battery != null) parts.push(`でんち ${p.battery}%`);
  if (p.paper_ok != null) parts.push(p.paper_ok ? "かみ ok" : "かみ なし");
  parts.push(`まち ${p.pending.length}${p.printing ? " (いんさつちゅう No." + p.printing + ")" : ""}`);
  $("opsPrinter").textContent = parts.join(" / ");
  const warn = [...p.warnings];
  if (p.failed.length) warn.push(`あとで: ${p.failed.map((n) => "No." + String(n).padStart(4, "0")).join(" ")} (R で いんさつ)`);
  if (d.status === "offline") warn.push("duck の じょうたいが こない");
  if (!s.midi.port) warn.push("MPD218 を つないで");
  $("opsWarn").textContent = warn.join("  ");
}

// ------------------------------------------------------------- MIDI monitor
function drawMonitor(s) {
  const m = $("monitor");
  m.hidden = !s.monitor;
  if (!s.monitor) return;
  $("monPort").textContent = s.midi.port || s.midi.error || "";
  $("monCount").textContent = `${s.midi.count} こ`;
  const rows = s.midi.recent.slice().reverse().map((e) => {
    const t = new Date(e.t * 1000).toLocaleTimeString("ja-JP", { hour12: false });
    const info = e.msg && e.msg.type === "info";
    return `<tr><td class="time">${t}</td><td class="${info ? "info" : "raw"}">${info ? "" : esc(e.raw)}</td><td class="mean">${esc(e.meaning)}</td></tr>`;
  });
  $("monRows").innerHTML = rows.join("");
}

function poll() {
  fetch("/state.json", { cache: "no-store" }).then((r) => r.json()).then((s) => {
    last = s;
    drawPads(s);
    drawScore(s);
    drawText(s);
    drawOps(s);
    drawMonitor(s);
  }).catch(() => {
    $("opsWarn").textContent = "ブースの プログラムが とまっている";
  }).finally(() => setTimeout(poll, 100));
}

function post(action) {
  fetch(`/action/${action}`, { method: "POST" }).then(() => {});
}

document.addEventListener("keydown", (e) => {
  const k = e.key.toLowerCase();
  if (k === "m") post("monitor");
  else if (k === "r") post("reprint");
  else if (k === "e") post("end");
  else if (k === "f") {
    if (document.fullscreenElement) document.exitFullscreen();
    else document.documentElement.requestFullscreen();
  }
});

drawDots(null);
pullFrame();
poll();
