"use strict";

const POLL_MS = 3000;
const BLANK = "data:image/gif;base64,R0lGODlhAQABAAAAACwAAAAAAQABAAA=";
let state = null;

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));
const setHTML = (el, html) => { if (el._html !== html) { el.innerHTML = html; el._html = html; } };

// ---- formatting ------------------------------------------------------------

function fmtDuration(sec) {
  if (sec == null) return "–";
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`;
}

function bigDuration(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}<small>h</small> ${String(m).padStart(2, "0")}<small>m</small>` : `${m}<small>m</small>`;
}

function fmtClock(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return time;
  const tomorrow = new Date(now); tomorrow.setDate(now.getDate() + 1);
  if (d.toDateString() === tomorrow.toDateString()) return `Tmrw ${time}`;
  return `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

function temp(pair) {
  const [cur, target] = Array.isArray(pair) ? pair : [pair, null];
  if (cur == null) return "–";
  return target ? `<b>${Math.round(cur)}°</b> / ${Math.round(target)}°` : `<b>${Math.round(cur)}°</b>`;
}

const sw = (color, title = "") => `<span class="sw" style="background:${esc(color || "#777")}" title="${esc(title)}"></span>`;
const thumbImg = (src, cls = "th") => src ? `<img class="${cls}" src="${esc(src)}" alt="" loading="lazy">` : `<div class="${cls}"></div>`;
const printerById = (id) => state.printers.find((x) => x.id === id);
const printerName = (id) => (printerById(id) || {}).name || "?";

function toast(msg, err = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `show${err ? " err" : ""}`;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (el.className = ""), 4000);
}

// Jobs this browser uploaded can be edited/removed with the token the server gave back.
const tokens = JSON.parse(localStorage.getItem("quilt3d-tokens") || "{}");
const saveTokens = () => localStorage.setItem("quilt3d-tokens", JSON.stringify(tokens));
// A stored token only proves you uploaded an anonymous job; account-owned jobs belong to
// that account, not to whoever holds a leftover token in this browser.
const mine = (j) => !!(state.is_admin
  || (tokens[j.id] && (j.user_id == null || j.user_id === state.user_id)));
const canEdit = (j) => j.status === "queued" && mine(j);
const canCancel = (j) => mine(j) || (state.user_id != null
  && (j.user_id === state.user_id || state.allow_cancel_any));

// ---- printer state ---------------------------------------------------------

function cardState(p) {
  if (!p.enabled || !p.online) return "s-off";
  if (p.attention || (p.state === "FAILED" && p.needs_clear)) return "s-error";
  if (p.state === "PAUSE") return "s-pause";
  if (p.active || p.upload_progress != null) return "s-print";
  if (p.state === "FINISH" && p.needs_clear) return "s-done";
  return "s-idle";
}

function cardLabel(p) {
  if (p.online && !p.active && p.upload_progress == null && ["FINISH", "FAILED"].includes(p.state) && !p.needs_clear) return "Ready";
  return p.label;
}

const nextJobFor = (p) => state.queue.find((j) => j.status === "queued" && j.planned_printer === p.id);

// ---- printer cards ---------------------------------------------------------

const cards = new Map();

function makeCard() {
  const el = document.createElement("article");
  el.innerHTML = `<div class="cam"><div class="fallback"></div><img class="feed" alt="" hidden><div class="ov"></div></div><div class="pbody"></div>`;
  el._feed = $(".feed", el);
  return el;
}

// The camera is an MJPEG stream. Read it with fetch() rather than pointing an <img> at it:
// an <img> on an endless stream keeps the page "loading" forever (Firefox's
// "Transferring data from…"), while fetch() runs in the background.
function syncCamera(el, p) {
  const want = p.camera && !document.hidden ? p.camera : null;
  if (want === (el._camSrc || null)) return;
  el._camSrc = want;
  if (el._camCtl) el._camCtl.abort();
  clearTimeout(el._retry);
  el._camCtl = null;
  el._feed.hidden = true;
  if (want) camLoop(el, want);
}

async function camLoop(el, url) {
  const ctl = (el._camCtl = new AbortController());
  try {
    const res = await fetch(`${url}?t=${Date.now()}`, { signal: ctl.signal, cache: "no-store" });
    if (!res.ok || !res.body) throw new Error(res.status);
    const reader = res.body.getReader();
    let buf = new Uint8Array(0);
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      const joined = new Uint8Array(buf.length + value.length);
      joined.set(buf); joined.set(value, buf.length);
      buf = joined;
      // Each part: "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: N\r\n\r\n" + N bytes
      for (;;) {
        const end = findBytes(buf, HDR_END);
        if (end < 0) break;
        const head = new TextDecoder().decode(buf.subarray(0, end));
        const len = parseInt((head.match(/content-length:\s*(\d+)/i) || [])[1], 10);
        const start = end + 4;
        if (!len) { buf = buf.slice(start); continue; }
        if (buf.length < start + len) break;
        showFrame(el, buf.slice(start, start + len));
        buf = buf.slice(start + len);
      }
    }
  } catch (e) {
    if (ctl.signal.aborted) return;
  }
  if (ctl.signal.aborted || el._camCtl !== ctl) return;
  // Stream dropped (printer asleep, camera busy...): try again shortly.
  el._feed.hidden = true;
  el._retry = setTimeout(() => { if (el._camSrc === url && el._camCtl === ctl) camLoop(el, url); }, 10000);
}

const HDR_END = new Uint8Array([13, 10, 13, 10]);
function findBytes(hay, needle) {
  outer: for (let i = 0; i <= hay.length - needle.length; i++) {
    for (let k = 0; k < needle.length; k++) if (hay[i + k] !== needle[k]) continue outer;
    return i;
  }
  return -1;
}

function showFrame(el, bytes) {
  const url = URL.createObjectURL(new Blob([bytes], { type: "image/jpeg" }));
  const old = el._frameUrl;
  el._frameUrl = url;
  el._feed.src = url;
  el._feed.hidden = false;
  if (old) URL.revokeObjectURL(old);
}

function renderOverlay(el, p) {
  const job = p.job_id ? state.queue.find((j) => j.id === p.job_id) : null;
  const pct = p.upload_progress != null ? Math.round(p.upload_progress * 100) : p.progress;
  const showPct = pct != null && (p.active || p.upload_progress != null || (p.state === "FINISH" && p.needs_clear));
  const thumb = p.thumb || (job && job.thumb);
  setHTML($(".ov", el), `
    <span class="chip">${esc(cardLabel(p))}</span>
    <div class="tr">${p.online && p.issues.length ? `<button class="info" type="button" aria-label="Printer problems">i
      <div class="tip" role="tooltip"><b>${p.issues.length === 1 ? "The printer reports" : `The printer reports ${p.issues.length} problems`}</b>
        ${p.issues.map((x) => `<p><span>${esc(x.severity)}</span>${esc(x.text)}</p>`).join("")}</div></button>` : ""}
      ${p.camera_live ? `<span class="livebadge">LIVE</span>` : ""}</div>
    ${p.camera_live && thumb ? `<div class="inset"><img src="${esc(thumb)}" alt=""></div>` : ""}
    ${p.camera_note && !p.camera_live ? `<span class="camnote" title="${esc(p.camera_note)}"><span class="material-symbols-rounded" aria-hidden="true">videocam_off</span><span>${esc(p.camera_note)}</span></span>` : ""}
    ${showPct ? `<span class="pct">${pct}%</span><div class="bar"><i style="width:${pct}%"></i></div>` : ""}`);

  const icon = p.online
    ? `<span class="material-symbols-rounded" aria-hidden="true">inventory_2</span>`
    : `<span class="material-symbols-rounded" aria-hidden="true">power_settings_new</span>`;
  const text = !p.online ? "Offline" : p.camera_note ? (p.active || p.needs_clear ? "No preview" : "Bed empty") : p.camera ? "Connecting to camera…" : p.active || p.needs_clear ? "No preview" : "Bed empty";
  setHTML($(".fallback", el), thumb ? `<img src="${esc(thumb)}" alt="">` : `<div class="ph">${icon}${text}</div>`);
}

function renderBody(el, p) {
  const job = p.job_id ? state.queue.find((j) => j.id === p.job_id) : null;
  let main;
  // Printer stopped itself / something serious: say so above everything else.
  const attn = p.attention ? `<div class="attn">
      <span class="material-symbols-rounded" aria-hidden="true">warning</span>
      <div><b>${p.state === "PAUSE" ? "Printing paused" : "Printer needs attention"}</b>
      <p>${esc(p.attention_text) || (p.state === "PAUSE" ? "The printer stopped and is waiting for someone to check it." : "The printer reported a problem.")}</p>
      ${state.is_admin ? `<a href="/admin#printer-${p.id}">Deal with it on the admin page →</a>` : ""}</div></div>` : "";
  if (p.upload_progress != null) {
    main = `<div class="jobline"><div class="t">${esc(job ? job.name : "")}</div>
      <div class="m">Sending the file to the printer…</div></div>`;
  } else if (p.active) {
    const eta = state.now + (p.remaining_min || 0) * 60;
    main = `<div class="jobline"><div class="t" title="${esc(p.file)}">${esc(p.file || "Unnamed print")}</div>
        <div class="m">${job && job.uploader ? esc(job.uploader) : ""}
          ${job && canCancel(job) ? `<button class="linkbtn" data-stop="${job.id}">Cancel print</button>` : ""}</div></div>
      <div class="timing">
        <div class="big">${bigDuration((p.remaining_min || 0) * 60)}<small> left</small></div>
        <div class="eta">Done at <b>${fmtClock(eta)}</b>${p.total_layers ? `<br>Layer <b>${p.layer}</b> / ${p.total_layers}` : ""}</div>
      </div>`;
  } else if (p.online) {
    const next = nextJobFor(p);
    let title, sub;
    if (p.state === "FINISH" && p.needs_clear) {
      title = "Print finished"; sub = "Take it off the plate, then confirm below.";
    } else if (p.state === "FAILED" && p.needs_clear) {
      title = "Print failed";
      sub = (p.print_error_text ? `${esc(p.print_error_text)} ` : "") + "Clear the plate and check the printer, then confirm below.";
    } else if (p.needs_clear) {
      title = "Idle"; sub = "Check the bed is empty, then confirm below to start printing from the queue.";
    } else {
      title = "Ready"; sub = next ? "The next print will start automatically." : "Waiting for something in the queue.";
    }
    const lastFile = p.needs_clear && p.file && ["FINISH", "FAILED"].includes(p.state) ? ` · ${esc(p.file)}` : "";
    main = `<div class="statemsg"><b>${title}</b>${lastFile}<p>${sub}</p></div>
      ${next ? `<div class="nextup">${thumbImg(next.thumb)}<div><div class="t">Next: ${esc(next.name)}</div>
        <div class="m">${[next.uploader && esc(next.uploader), next.est_seconds && fmtDuration(next.est_seconds)].filter(Boolean).join(" · ")}</div></div></div>` : ""}`;
  } else {
    main = `<div class="statemsg"><b>Offline</b><p>${esc(p.error || "Can't reach the printer. Check it's on and connected to the network.")}</p></div>`;
  }

  const facts = p.online ? `<div class="facts">
      <span>Nozzle ${temp(p.nozzle)}</span><span>Bed ${temp(p.bed)}</span>
      ${p.chamber ? `<span>Chamber ${temp(p.chamber)}</span>` : ""}
      ${p.speed && p.active ? `<span>Speed <b>${esc(p.speed)}</b></span>` : ""}
    </div>` : "";

  const ams = p.online && p.trays.length ? `<div class="ams">${p.trays.map((t) => t.loaded
    ? `<span class="tray">${sw(t.color)}${esc(t.label)} <small>${esc(t.type)}</small>${gramsTag(t)}</span>`
    : `<span class="tray none"><span class="sw"></span>${esc(t.label)}</span>`).join("")}</div>` : "";

  const alerts = [];
  const dismiss = (code) => state.is_admin ? `<button class="dismiss" data-dismiss="${p.id}" data-code="${esc(code)}" title="Dismiss">Dismiss</button>` : "";
  // Everyone reads the descriptions via the "i" and the banner; admins also get codes + Dismiss here.
  if (p.print_error && state.is_admin) alerts.push(`<div class="alert bad"><span>Printer error</span><code>${esc(p.print_error)}</code>${dismiss("print_error")}</div>`);
  if (p.hms.length) {
    for (const h of p.hms) {
      alerts.push(`<div class="alert${["Fatal", "Serious"].includes(h.severity) ? " bad" : ""}"><span>${esc(h.severity)}</span>
        <code>${esc(h.code)}</code><a href="${esc(h.url)}" data-help data-code="${esc(h.code)}" data-text="${esc(h.text)}" data-severity="${esc(h.severity)}">What's this?</a>${dismiss(h.code)}</div>`);
    }
  }

  let action = "";
  if (p.needs_clear) {
    const next = nextJobFor(p);
    const done = p.state === "FINISH";
    // Filled green when pressing it starts a print; a quiet outline when it only records the bed is empty.
    action = next
      ? `<button class="btn big start" data-clear="${p.id}">
          <span class="material-symbols-rounded" aria-hidden="true">play_arrow</span>
          ${done ? "Print removed – start next print" : "Bed is empty – start next print"}</button>`
      : `<button class="btn big outline" data-clear="${p.id}">
          <span class="material-symbols-rounded" aria-hidden="true">check</span>
          ${done ? "Print removed – mark bed clear" : "Mark bed as empty"}</button>`;
  }

  setHTML($(".pbody", el), `
    <div class="ptitle"><h3>${esc(p.name)}</h3><span>${esc(p.model || "")}</span></div>
    ${attn}${main}${facts}${ams}${alerts.length ? `<div class="alerts">${alerts.join("")}</div>` : ""}${action}`);
}

function renderPrinters(printers) {
  const box = $("#printers");
  if (!printers.length) return;
  const seen = new Set();
  printers.forEach((p, i) => {
    let el = cards.get(p.id);
    if (!el) { el = makeCard(); cards.set(p.id, el); }
    if (box.children[i] !== el) box.insertBefore(el, box.children[i] || null);
    el._p = p;
    el.className = `printer ${cardState(p)}`;
    syncCamera(el, p);
    renderOverlay(el, p);
    renderBody(el, p);
    seen.add(p.id);
  });
  for (const [id, el] of cards) if (!seen.has(id)) { syncCamera(el, {}); el.remove(); cards.delete(id); }
  [...box.children].forEach((c) => { if (!c.classList.contains("printer")) c.remove(); });
}

function renderStats(printers) {
  const count = (cls) => printers.filter((p) => cardState(p) === cls).length;
  const queued = state.queue.filter((j) => j.status === "queued");
  const work = queued.reduce((a, j) => a + (j.est_seconds || 0), 0);
  const tile = (n, label, icon, cls = "") => `<div class="stat ${cls}">
    <span class="material-symbols-rounded" aria-hidden="true">${icon}</span><b>${n}</b><span>${label}</span></div>`;
  const done = count("s-done"), off = count("s-off"), err = count("s-error");
  setHTML($("#stats"), [
    tile(queued.length, `queued${work ? ` · ${fmtDuration(work)} of printing` : ""}`, "format_list_bulleted", "hero"),
    tile(count("s-print"), "printing", "print", "s-print"),
    tile(count("s-idle"), "idle", "hourglass_empty", "s-idle"),
    done ? tile(done, "waiting to be cleared", "task_alt", "s-done") : "",
    err ? tile(err, "need attention", "warning", "s-error") : "",
    off ? tile(off, "offline", "wifi_off", "s-off") : "",
  ].join(""));
}

// ---- timeline --------------------------------------------------------------

function renderTimeline(printers) {
  const el = $("#timeline");
  if (!printers.length) { setHTML(el, `<p class="muted">No printers.</p>`); return; }

  const now = state.now;
  const lastEnd = Math.max(now, ...state.timeline.map((s) => s.end));
  const start = now - 2 * 3600;
  const end = Math.min(Math.max(now + 8 * 3600, lastEnd + 1800), now + 72 * 3600);
  const span = end - start;
  const x = (t) => ((Math.min(Math.max(t, start), end) - start) / span) * 100;

  const stepH = span > 36 * 3600 ? 6 : span > 16 * 3600 ? 2 : 1;
  const ticks = [], lines = [];
  const first = new Date(start * 1000); first.setMinutes(0, 0, 0);
  for (let t = first.getTime() / 1000 + 3600; t < end; t += 3600) {
    const d = new Date(t * 1000);
    if (d.getHours() % stepH) continue;
    const label = d.getHours() === 0
      ? d.toLocaleDateString([], { weekday: "short" })
      : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    ticks.push(`<span class="tick" style="left:${x(t).toFixed(2)}%">${label}</span>`);
    lines.push(`<i class="gridline" style="left:${x(t).toFixed(2)}%"></i>`);
  }

  const rows = printers.map((p) => {
    const segs = state.timeline.filter((s) => s.printer_id === p.id && s.end > start && s.start < end).map((s) => {
      const l = x(s.start), w = Math.max(x(s.end) - l, 0.4);
      const tip = `${s.name}\n${fmtClock(s.start)} → ${fmtClock(s.end)} (${fmtDuration(s.end - s.start)})`;
      return `<div class="seg ${s.kind}" style="left:${l.toFixed(2)}%;width:${w.toFixed(2)}%" title="${esc(tip)}"><span>${esc(s.name)}</span></div>`;
    }).join("");
    return `<div class="tl-row"><div class="tl-label">${esc(p.name)}</div>
      <div class="tl-track">${lines.join("")}${segs}<div class="nowline" style="left:${x(now).toFixed(2)}%"></div></div></div>`;
  }).join("");

  setHTML(el, `${rows}<div class="tl-row axis"><div class="tl-label"></div><div class="tl-track">${ticks.join("")}</div></div>
    <div class="legend"><span><i class="key done"></i>Done</span><span><i class="key failed"></i>Failed</span>
      <span><i class="key printing"></i>Printing</span><span><i class="key queued"></i>Queued (estimate)</span></div>`);
}

// ---- queue & history -------------------------------------------------------

function slotChips(j) {
  if (j.ams && j.ams.length) {
    return `<span class="slots">${j.ams.map((s) => `<span class="slot" title="${esc(s.type)} → ${esc(s.slot)}">${sw(s.have || s.want)}${esc(s.slot)}</span>`).join("")}</span>`;
  }
  return j.filaments.length ? `<span class="slots">${j.filaments.map((f) => sw(f.color, f.type)).join("")}</span>` : "";
}

function whoLabel(j) {
  if (j.user_name) return `<span class="by">${esc(j.user_name)}</span>`;
  if (state.require_login) return `<span class="by anon">Anonymous</span>`;
  return "";
}

function queueRow(j) {
  let when;
  if (j.status === "printing" || j.status === "uploading") {
    when = `Now<small>${esc(printerName(j.printer_id))}</small>`;
  } else if (j.planned_printer) {
    when = `${fmtClock(j.planned_start)}<small>${esc(printerName(j.planned_printer))}</small>`;
  } else {
    when = `–<small>${j.target_printer ? esc(printerName(j.target_printer)) : "Waiting"}</small>`;
  }
  const meta = [
    whoLabel(j),
    j.uploader && `<span>${esc(j.uploader)}</span>`,
    j.est_seconds && `<span>${fmtDuration(j.est_seconds)}</span>`,
    j.weight_g && `<span>${j.weight_g.toFixed(0)} g</span>`,
    slotChips(j),
  ].filter(Boolean).join("");
  const problem = j.ams_error || j.error;
  return `<div class="job">
    ${thumbImg(j.thumb)}
    <div><div class="t" title="${esc(j.name)}">${esc(j.name)}</div><div class="m">${meta}</div>
      ${problem ? `<div class="e">${esc(problem)}</div>` : ""}
      ${canEdit(j) ? `<div class="acts"><button class="btn sm" data-edit="${j.id}">Printer &amp; filament</button>
        <button class="btn sm danger" data-remove="${j.id}">Remove</button></div>` : ""}
      ${canCancel(j) && j.status === "queued" && !canEdit(j)
        ? `<div class="acts"><button class="btn sm danger" data-remove="${j.id}">Cancel</button></div>` : ""}
      ${canCancel(j) && (j.status === "printing" || j.status === "uploading")
        ? `<div class="acts"><button class="btn sm danger" data-stop="${j.id}">Cancel print</button></div>` : ""}</div>
    <div class="when">${when}</div>
  </div>`;
}

function historyRow(j) {
  const who = j.user_name || (state.require_login ? "Anonymous" : "");
  return `<div class="job">
    ${thumbImg(j.thumb)}
    <div><div class="t" title="${esc(j.name)}">${esc(j.name)}</div>
      <div class="m">${[who && `<span class="by${who === "Anonymous" ? " anon" : ""}">${esc(who)}</span>`, j.uploader && esc(j.uploader), j.printer_id && esc(printerName(j.printer_id)), j.finished_at && fmtClock(j.finished_at)].filter(Boolean).join(" · ")}</div></div>
    <div class="hres"><span class="res ${esc(j.status)}">${esc(j.status)}</span>
      ${mine(j) ? `<button class="x" data-delete="${j.id}" title="Delete from history" aria-label="Delete from history">×</button>` : ""}</div>
  </div>`;
}

// ---- printer & filament dialog ---------------------------------------------

const X1_GROUP = ["X1 Carbon", "X1"];
const fits = (j, p) => !j.model || !p.model || j.model === p.model || (X1_GROUP.includes(j.model) && X1_GROUP.includes(p.model));
const baseType = (t) => (t || "").toUpperCase().replace("-", " ").split(" ")[0];
function colourDistance(a, b) {
  const rgb = (c) => { c = (c || "#808080").replace("#", ""); return [0, 2, 4].map((i) => parseInt(c.slice(i, i + 2), 16) || 128); };
  const [r1, g1, b1] = rgb(a), [r2, g2, b2] = rgb(b), rm = (r1 + r2) / 2;
  return Math.sqrt((2 + rm / 256) * (r1 - r2) ** 2 + 4 * (g1 - g2) ** 2 + (2 + (255 - rm) / 256) * (b1 - b2) ** 2);
}
function autoPick(f, trays) {
  const same = trays.filter((t) => t.loaded && baseType(t.type) === baseType(f.type));
  return same.sort((a, b) => colourDistance(a.color, f.color) - colourDistance(b.color, f.color))[0] || null;
}

const dlg = $("#ams-dialog");
let dlgJob = null, dlgChoice = {};
// Files that were just uploaded but not confirmed yet ("drafts"). One plate at a time;
// nothing joins the queue until "Add to queue" is pressed, and closing discards it.
let drafts = [], draftTotal = 0, dlgSubmitted = false;

function openJobDialog(j, isDraft = false) {
  dlgJob = j;
  dlgSubmitted = false;
  dlg.classList.toggle("draft", isDraft);
  const plate = draftTotal > 1 ? ` · plate ${draftTotal - drafts.length} of ${draftTotal}` : "";
  $("#ams-title").textContent = isDraft ? "Where should it print?" : "Printer & filament";
  $("#ams-save").textContent = isDraft ? "Add to queue" : "Save";
  $("#ams-close").textContent = isDraft ? "Back" : "Close";
  $("#ams-cancel-job").textContent = isDraft ? "Discard" : "Remove from queue";
  $("#ams-name").textContent = j.name + (isDraft ? plate : "");
  dlgChoice = { ...(j.ams_choice || {}) };
  $("#ams-name").textContent = j.name;
  $("#ams-thumb").src = j.thumb || BLANK;
  const sel = $("#ams-printer");
  const allowedIds = state.allowed_printer_ids;
  sel.innerHTML = `<option value="">Any compatible printer</option>` +
    state.printers.filter((p) => p.enabled && fits(j, p) && (!allowedIds || allowedIds.includes(p.id)))
    .map((p) => `<option value="${p.id}">${esc(p.name)}${p.online ? "" : " (offline)"}</option>`).join("");
  sel.value = j.target_printer || "";
  renderPicks();
  dlg.showModal();
}

// Grams left on a slot's spool, if known. Red when it's less than `need` (or under 50 g).
function gramsTag(t, need = 0) {
  if (t.grams_left == null) return "";
  const short = need ? t.grams_left < need : t.grams_left < 50;
  return ` <small class="grams${short ? " low" : ""}"${short && need ? ` title="Only ${t.grams_left} g left; this print needs ${Math.ceil(need)} g"` : ""}>${t.grams_left} g</small>`;
}

function renderPicks() {
  const j = dlgJob, box = $("#ams-fils");
  const allowedIds = state.allowed_printer_ids;  // null = every printer
  const p = printerById(Number($("#ams-printer").value));
  const filHead = (f) => `<div class="fil-head">${sw(f.color)}${esc(f.type)}${f.used_g ? ` <span>${f.used_g.toFixed(1)} g</span>` : ""}</div>`;
  if (!j.filaments.length) {
    box.innerHTML = `<p class="dlg-note">This file doesn't list its filaments, so the printer will use its default.</p>`;
    return;
  }
  if (!p) {
    // Any printer: show every compatible AMS printer's slots. The auto match is marked;
    // clicking a slot picks that printer and slot together.
    const amsPrinters = state.printers.filter((q) => q.enabled && fits(j, q) && q.use_ams && q.trays.some((t) => t.loaded)
      && (!allowedIds || allowedIds.includes(q.id)));
    box.innerHTML = `<p class="dlg-note">Leave it like this and it prints on whichever printer is free first, matching filament
      automatically (same material, closest colour). Or pick a slot below to send it to that printer.</p>` +
      j.filaments.map((f) => `<div class="fil">${filHead(f)}${amsPrinters.map((q) => {
        const auto = autoPick(f, q.trays);
        return `<div class="anyrow"><span class="pname">${esc(q.name)}${q.online ? "" : " <small>offline</small>"}</span><div class="picks">
          ${q.trays.map((t) => `<button type="button" class="pick${auto && auto.index === t.index ? " best" : ""}" data-any="${q.id}" data-fil="${f.id}" data-val="${t.index}"
            ${t.loaded ? "" : "disabled"} title="${auto && auto.index === t.index ? "Automatic match" : ""}">${t.loaded
            ? `${sw(t.color)}${esc(t.label)} <small${baseType(t.type) !== baseType(f.type) ? ` class="warn"` : ""}>${esc(t.type)}</small>${gramsTag(t, f.used_g)}`
            : `<span class="sw"></span>${esc(t.label)} <small>empty</small>`}</button>`).join("")}
          </div></div>`;
      }).join("") || `<p class="dlg-note">No printer that can run this has filament loaded in an AMS.</p>`}</div>`).join("");
    return;
  }
  if (!p.use_ams || !p.trays.length) {
    const many = j.filaments.length > 1;
    box.innerHTML = `<p class="dlg-note${many ? " bad" : ""}">${esc(p.name)} prints from the external spool${many ? ", but this print needs several filaments." : "."}</p>`;
    return;
  }
  const anyLoaded = p.trays.some((t) => t.loaded);
  box.innerHTML = j.filaments.map((f) => {
    const cur = String(dlgChoice[f.id] ?? "auto");
    const auto = autoPick(f, p.trays);
    const btn = (val, inner, disabled = false) =>
      `<button type="button" class="pick" data-fil="${f.id}" data-val="${val}" aria-pressed="${cur === String(val)}"${disabled ? " disabled" : ""}>${inner}</button>`;
    return `<div class="fil">${filHead(f)}<div class="picks">
        ${btn("auto", auto ? `Auto <small>→ ${esc(auto.label)}</small>` : `Auto <small class="warn">no ${esc(f.type)} loaded</small>`)}
        ${p.trays.map((t) => btn(t.index, t.loaded
          ? `${sw(t.color)}${esc(t.label)} <small${baseType(t.type) !== baseType(f.type) ? ` class="warn" title="Different material"` : ""}>${esc(t.type)}</small>${gramsTag(t, f.used_g)}`
          : `<span class="sw"></span>${esc(t.label)} <small>empty</small>`, !t.loaded)).join("")}
        ${j.filaments.length === 1 ? btn("ext", "External spool") : ""}
      </div></div>`;
  }).join("") + (anyLoaded ? "" : `<p class="dlg-note bad">Nothing is loaded in this printer's AMS right now.</p>`);
}

$("#ams-printer").addEventListener("change", () => { dlgChoice = {}; renderPicks(); });
$("#ams-fils").addEventListener("click", (ev) => {
  const b = ev.target.closest(".pick");
  if (!b) return;
  if (b.dataset.any) { // chosen from the "any printer" overview: switch to that printer
    $("#ams-printer").value = b.dataset.any;
    dlgChoice = { [b.dataset.fil]: Number(b.dataset.val) };
    renderPicks();
    return;
  }
  const v = b.dataset.val;
  if (v === "ext") dlgChoice = {};
  else for (const k of Object.keys(dlgChoice)) if (dlgChoice[k] === "ext") delete dlgChoice[k];
  dlgChoice[b.dataset.fil] = v === "auto" || v === "ext" ? v : Number(v);
  renderPicks();
});

async function postJSON(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `Failed (${r.status})`);
  return r.json();
}

const isDraftDlg = () => dlg.classList.contains("draft");

$("#ams-save").addEventListener("click", async () => {
  const pid = $("#ams-printer").value, draft = isDraftDlg(), btn = $("#ams-save");
  btn.disabled = true;
  try {
    await postJSON(`/api/jobs/${dlgJob.id}/ams`, {
      token: tokens[dlgJob.id] || "", printer_id: pid ? Number(pid) : null,
      slots: pid && Object.keys(dlgChoice).length ? dlgChoice : null, submit: draft,
    });
    dlgSubmitted = true;
    dlg.close();
    if (!draft) toast("Saved");
    else if (!drafts.length) toast(draftTotal > 1 ? "Plates added to the queue" : "Added to the queue");
    refresh();
  } catch (e) { toast(e.message, true); }
  btn.disabled = false;
});

async function discard(j) {
  await postJSON(`/api/jobs/${j.id}/cancel`, { token: tokens[j.id] || "" });
  delete tokens[j.id];
  saveTokens();
}

$("#ams-cancel-job").addEventListener("click", async () => {
  if (isDraftDlg()) { dlg.close(); return; } // the close handler discards it
  if (!confirm(`Remove "${dlgJob.name}" from the queue?`)) return;
  try {
    await discard(dlgJob);
    dlgSubmitted = true;
    dlg.close();
    toast("Removed from the queue");
    refresh();
  } catch (e) { toast(e.message, true); }
});

// Closing a draft without "Add to queue" (Back, Discard, Esc) throws the upload away.
dlg.addEventListener("close", () => {
  if (!isDraftDlg()) return;
  dlg.classList.remove("draft");
  if (!dlgSubmitted) {
    discard(dlgJob).catch(() => {}); // if this fails, the server drops it within the hour anyway
    toast(draftTotal > 1 ? `Plate ${draftTotal - drafts.length} discarded` : "Discarded – nothing was added");
  }
  if (drafts.length) setTimeout(() => openJobDialog(drafts.shift(), true), 150);
});

// ---- main loop -------------------------------------------------------------

// This script also runs on the upload page, which has only the upload form and dialog:
// each part draws itself only if its element is on the page.
function render() {
  const printers = state.printers.filter((p) => p.enabled);
  if ($("#stats")) renderStats(printers);
  if ($("#printers")) renderPrinters(printers);
  if ($("#timeline")) renderTimeline(printers);
  const queued = state.queue.filter((j) => j.status === "queued").length;
  if ($("#queue-count")) $("#queue-count").textContent = queued ? `${queued} waiting` : "";
  if ($("#queue")) setHTML($("#queue"), state.queue.map(queueRow).join("")
    || `<div class="empty-state"><b>Nothing queued</b>Add a print to get started.</div>`);
  if ($("#history")) setHTML($("#history"), state.history.slice(0, 8).map(historyRow).join("")
    || `<div class="empty-state">Nothing yet.</div>`);
}

function setLive(ok) {
  const el = $("#live");
  if (!el) return;
  el.className = `live ${ok ? "on" : "off"}`;
  el.lastElementChild.textContent = ok ? "Live" : "Reconnecting…";
}

async function refresh() {
  try {
    const r = await fetch("/api/state", { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    state = await r.json();
    render();
    setLive(true);
  } catch (e) {
    setLive(false);
  }
}

// Stop camera streams while the tab is in the background.
document.addEventListener("visibilitychange", () => { if (state && $("#printers")) renderPrinters(state.printers.filter((p) => p.enabled)); });

document.addEventListener("click", async (ev) => {
  const edit = ev.target.closest("[data-edit]");
  if (edit) {
    const j = state.queue.find((x) => x.id === Number(edit.dataset.edit));
    if (j) openJobDialog(j);
    return;
  }
  const act = ev.target.closest("[data-remove],[data-stop],[data-delete]");
  if (act) {
    const id = Number(act.dataset.remove || act.dataset.stop || act.dataset.delete);
    const j = [...state.queue, ...state.history].find((x) => x.id === id);
    const name = j ? `"${j.name}"` : "this print";
    const [url, ask, done] = act.dataset.stop
      ? ["cancel", `Stop ${name}? The printer stops straight away and whatever is printed so far stays on the bed.`, "Print cancelled"]
      : act.dataset.remove
        ? ["cancel", `Remove ${name} from the queue?`, "Removed from the queue"]
        : ["delete", `Delete ${name} from the history? Its file is deleted too.`, "Deleted"];
    if (!confirm(ask)) return;
    act.disabled = true;
    try {
      await postJSON(`/api/jobs/${id}/${url}`, { token: tokens[id] || "" });
      if (url === "delete") { delete tokens[id]; saveTokens(); }
      toast(done);
    } catch (e) { toast(e.message, true); act.disabled = false; }
    refresh();
    return;
  }
  const dis = ev.target.closest("[data-dismiss]");
  if (dis) {
    dis.disabled = true;
    try {
      await postJSON(`/api/printers/${dis.dataset.dismiss}/dismiss`, { code: dis.dataset.code });
      toast("Dismissed");
    } catch (e) { toast(e.message, true); }
    refresh();
    return;
  }
  const btn = ev.target.closest("[data-clear]");
  if (!btn) return;
  const p = printerById(Number(btn.dataset.clear));
  const next = p && nextJobFor(p);
  if (!confirm(`Is the bed of ${p ? p.name : "this printer"} empty, with the plate back in place?`
    + (next ? `\n\n"${next.name}" will start straight away.` : ""))) return;
  btn.disabled = true;
  const r = await fetch(`/api/printers/${btn.dataset.clear}/clear-bed`, { method: "POST" });
  if (r.ok) toast(next ? "Bed cleared – starting the next print" : "Bed marked clear");
  else toast((await r.json().catch(() => ({}))).detail || "Couldn't mark the bed clear", true);
  refresh();
});

// ---- upload ----------------------------------------------------------------

const form = $("#upload");
if (form) {
  const drop = $("#drop"), fileInput = form.file;
  const mode = $("#upload-mode"), orcaSettings = $("#orca-settings");
  const previewPanel = $("#slicer-preview-panel"), uploadSteps = $("#upload-steps");
  const profiles = JSON.parse($("#orca-profiles").textContent || "[]");
  const profileSelect = $("#orca-profile"), filamentSelect = $("#orca-filament");
  const button = form.querySelector("button[type=submit]");
  const downloadDialog = $("#slice-download-dialog");
  const isAdmin = form.dataset.admin === "1";
  const bar = $("#upload-progress");
  const heading = $("#upload-heading");
  const taskStorageKey = "quilt3d-slice-task";
  let downloadOnly = false;

  if (isAdmin && downloadDialog) {
    button.addEventListener("click", (ev) => {
      if (!ev.shiftKey || mode.value !== "orca") return;
      ev.preventDefault();
      downloadDialog.showModal();
    });
    downloadDialog.addEventListener("close", () => {
      if (downloadDialog.returnValue !== "download") return;
      downloadOnly = true;
      form.requestSubmit(button);
    });
  }

  function syncMode() {
    const slicing = mode.value === "orca";
    document.body.classList.toggle("orca-upload-active", slicing);
    orcaSettings.hidden = !slicing;
    previewPanel.hidden = !slicing;
    uploadSteps.hidden = slicing;
    fileInput.accept = slicing ? ".stl,.3mf" : ".3mf";
    heading.textContent = slicing ? "Slice a model" : "Choose file";
    $("#drop-name").textContent = fileInput.files.length
      ? fileInput.files[0].name : slicing ? "Drop an STL or 3MF model here" : "Drop a .gcode.3mf here";
    button.textContent = slicing ? "Slice model & choose printer" : "Choose printer & filament";
  }

  function syncFilaments() {
    const profile = profiles.find((p) => p.id === profileSelect.value);
    filamentSelect.innerHTML = (profile?.filaments || [])
      .map((name) => `<option value="${esc(name)}">${esc(name)}</option>`).join("");
  }
  mode.addEventListener("change", syncMode);
  profileSelect.addEventListener("change", syncFilaments);
  syncMode();
  syncFilaments();

  function showFile() {
    const f = fileInput.files[0];
    drop.classList.toggle("has", !!f);
    $("#drop-name").textContent = f ? f.name
      : mode.value === "orca" ? "Drop an STL or 3MF model here" : "Drop a .gcode.3mf here";
    $("#drop-hint").textContent = f ? `${(f.size / 1048576).toFixed(1)} MB · click to change` : "or click to choose a file";
  }
  fileInput.addEventListener("change", showFile);
  ["dragenter", "dragover"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach((e) => drop.addEventListener(e, () => drop.classList.remove("over")));
  drop.addEventListener("drop", (ev) => {
    ev.preventDefault();
    if (ev.dataTransfer.files.length) {
      fileInput.files = ev.dataTransfer.files;
      fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });

  function acceptQueuedJobs(data) {
    for (const id of data.job_ids) tokens[id] = data.token;
    saveTokens();
    fileInput.value = "";
    form.uploader.value = "";
    showFile();
    drafts = data.jobs.slice();
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    draftTotal = drafts.length;
    if (drafts.length) openJobDialog(drafts.shift(), true);
    else toast("Slicing finished, but no printable plates were found", true);
  }

  async function watchSliceTask(task, done) {
    localStorage.setItem(taskStorageKey, JSON.stringify(task));
    button.disabled = true;
    button.textContent = "Slicing model…";
    for (;;) {
      try {
        const response = await fetch(`/api/slice-jobs/${encodeURIComponent(task.id)}`, {
          headers: { "X-Job-Token": task.token },
          cache: "no-store",
        });
        const status = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(status.detail || `Could not check slicing status (${response.status})`);
        if (status.status === "failed") throw new Error(status.error || "Slicing failed");
        if (status.status === "completed") {
          localStorage.removeItem(taskStorageKey);
          done();
          if (task.downloadOnly) {
            window.location.assign(`/api/slice-jobs/${encodeURIComponent(task.id)}/download`);
            return;
          }
          acceptQueuedJobs(status);
          return;
        }
        button.textContent = status.status === "pending" ? "Waiting to slice…" : "Slicing model…";
      } catch (e) {
        if (e.message !== "Failed to fetch" && !e.message.includes("NetworkError")) {
          localStorage.removeItem(taskStorageKey);
          done();
          toast(e.message, true);
          return;
        }
        button.textContent = "Slicing – reconnecting…";
      }
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    }
  }

  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const slicing = mode.value === "orca";
    const shouldDownload = downloadOnly;
    downloadOnly = false;
    const filename = fileInput.files[0]?.name || "";
    if (!filename) { toast(slicing ? "Choose an STL or 3MF model first" : "Choose a sliced .gcode.3mf file first", true); return; }
    if (slicing ? !/\.(stl|3mf)$/i.test(filename) : !/\.3mf$/i.test(filename)) {
      toast(slicing ? "Choose an STL or 3MF model" : "Choose a sliced 3MF file", true);
      return;
    }
    const btn = button;
    const xhr = new XMLHttpRequest();
    xhr.open("POST", slicing ? "/api/slice-jobs" : "/api/jobs");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) bar.firstElementChild.style.width = `${(e.loaded / e.total) * 100}%`;
    };
    const label = btn.textContent;
    const done = () => { bar.classList.add("hidden"); btn.disabled = false; btn.textContent = label; };
    xhr.onload = async () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch {}
      if (xhr.status !== 200) { done(); toast(data.detail || `Upload failed (${xhr.status})`, true); return; }
      if (slicing) {
        bar.firstElementChild.style.width = "100%";
        watchSliceTask({
          id: data.slice_job_id,
          token: data.token,
          downloadOnly: shouldDownload,
        }, done);
      } else {
        done();
        acceptQueuedJobs(data);
      }
    };
    xhr.onerror = () => { done(); toast("Upload failed – network error", true); };
    bar.classList.remove("hidden");
    bar.firstElementChild.style.width = "0";
    btn.disabled = true;
    btn.textContent = "Uploading…";
    const data = new FormData(form);
    if (slicing) {
      data.set("download_gcode", shouldDownload ? "1" : "0");
      const settings = {};
      for (const input of document.querySelectorAll("[data-setting]")) {
        if (input.dataset.setting === "enable_support") {
          if (input.value !== "") settings[input.dataset.setting] = input.value === "1";
        } else if (input.value !== "") {
          settings[input.dataset.setting] = ["curr_bed_type", "support_type", "sparse_infill_pattern"].includes(input.dataset.setting)
            ? input.value : Number(input.value);
        }
      }
      data.set("quantity", $("#orca-quantity").value);
      data.set("settings", JSON.stringify(settings));
    }
    xhr.send(data);
  });

  try {
    const task = JSON.parse(localStorage.getItem(taskStorageKey) || "null");
    if (task?.id && task?.token) {
      mode.value = "orca";
      syncMode();
      watchSliceTask(task, () => {
        bar.classList.add("hidden");
        button.disabled = false;
        button.textContent = "Slice model & choose printer";
      });
    }
  } catch {
    localStorage.removeItem(taskStorageKey);
  }
}

refresh();
setInterval(refresh, POLL_MS);
