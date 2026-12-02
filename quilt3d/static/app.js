"use strict";

const POLL_MS = 3000;
let state = null;

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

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

function chipClass(p) {
  if (!p.enabled || !p.online) return "";
  if (p.state === "FAILED" || p.print_error) return "bad";
  if (p.state === "PAUSE") return "warn";
  if (p.active || p.upload_progress != null) return "busy";
  if (p.needs_clear) return "warn";
  return "ok";
}

const swatches = (list) => (list || []).map((f) =>
  `<span class="sw" style="background:${esc(f.color || "#888")}" title="${esc(f.type || "")}${f.used_g ? ` · ${f.used_g.toFixed(1)} g` : ""}"></span>`
).join("");

const printerName = (id) => (state.printers.find((x) => x.id === id) || {}).name || "?";

function toast(msg, err = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `show${err ? " err" : ""}`;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (el.className = ""), 4000);
}

// ---- printers --------------------------------------------------------------

function alertsHtml(p) {
  const out = [];
  if (p.print_error) {
    out.push(`<div class="alert bad"><span>Printer error</span><code>${esc(p.print_error)}</code></div>`);
  }
  if (p.hms.length) {
    for (const h of p.hms) {
      out.push(`<div class="alert${h.severity === "Fatal" || h.severity === "Serious" ? " bad" : ""}">
        <span>${esc(h.severity)}</span><code>${esc(h.code)}</code>
        <a href="${esc(h.url)}" target="_blank" rel="noopener">What's this?</a></div>`);
    }
  } else if (p.hms_count) {
    out.push(`<div class="alert"><span>${p.hms_count} health warning${p.hms_count > 1 ? "s" : ""}</span>
      <span class="muted">Details are shown to admins</span></div>`);
  }
  return out.length ? `<div class="alerts">${out.join("")}</div>` : "";
}

function nextJobFor(p) {
  return state.queue.find((j) => j.status === "queued" && j.planned_printer === p.id);
}

function renderPrinter(p) {
  const job = p.job_id ? state.queue.find((j) => j.id === p.job_id) : null;
  const showProgress = p.upload_progress == null && p.progress != null;
  const pct = p.upload_progress != null ? Math.round(p.upload_progress * 100) : p.progress;

  const cam = `<div class="cam">
    ${p.thumb ? `<img src="${esc(p.thumb)}" alt="">`
      : `<div class="noprev"><b>${p.online ? "—" : "⏻"}</b>${!p.online ? "Offline" : p.active || p.needs_clear ? "No preview" : "Bed empty"}</div>`}
    <span class="chip ${chipClass(p)}">${esc(p.label)}</span>
    ${pct != null ? `<span class="pct">${pct}%</span>
      <div class="bar${p.state === "FINISH" ? " done" : ""}"><i style="width:${pct}%"></i></div>` : ""}
  </div>`;

  let main = "";
  if (p.upload_progress != null) {
    main = `<div class="job"><div class="t">${esc(job ? job.name : "")}</div>
      <div class="m">Sending the file to the printer…</div></div>`;
  } else if (showProgress && p.active) {
    const eta = state.now + (p.remaining_min || 0) * 60;
    main = `<div class="job"><div class="t" title="${esc(p.file)}">${esc(p.file || "Unnamed print")}</div>
        ${job && job.uploader ? `<div class="m">Queued by ${esc(job.uploader)}</div>` : ""}</div>
      <div class="timing">
        <div class="big">${bigDuration((p.remaining_min || 0) * 60)}<small> left</small></div>
        <div class="eta">Done at <b>${fmtClock(eta)}</b>${p.total_layers ? `<br>Layer <b>${p.layer}</b> / ${p.total_layers}` : ""}</div>
      </div>`;
  } else if (p.online) {
    const next = nextJobFor(p);
    const title = p.state === "FINISH" ? "Print finished" : p.state === "FAILED" ? "Print failed" : "Ready";
    const sub = p.needs_clear
      ? "Take the print off and check the plate, then confirm below."
      : next ? "Next print starts automatically." : "Waiting for something in the queue.";
    main = `<div><div class="idle-msg"><b>${title}</b>${p.file && !p.active && p.state !== "IDLE" ? ` · ${esc(p.file)}` : ""}</div>
      <div class="m">${sub}</div></div>
      ${next ? `<div class="nextup">${next.thumb ? `<img src="${esc(next.thumb)}" alt="">` : `<div class="ph"></div>`}
        <div><div class="t">Next: ${esc(next.name)}</div>
        <div class="m">${[next.uploader && `by ${esc(next.uploader)}`, next.est_seconds && fmtDuration(next.est_seconds)].filter(Boolean).join(" · ")}</div></div></div>` : ""}`;
  } else {
    main = `<div class="m muted">${esc(p.error || "Can't reach the printer. Check it's on and connected to the network.")}</div>`;
  }

  const facts = p.online ? `<div class="facts">
      <span>Nozzle ${temp(p.nozzle)}</span><span>Bed ${temp(p.bed)}</span>
      ${p.chamber ? `<span>Chamber ${temp(p.chamber)}</span>` : ""}
      ${p.speed && p.active ? `<span>Speed <b>${esc(p.speed)}</b></span>` : ""}
    </div>` : "";

  const ams = p.online && p.trays.length ? `<div class="ams">${p.trays.map((t) => `
      <div class="tray${t.type ? "" : " none"}" title="${esc(t.type || "Empty")}">
        <span class="sw" style="${t.type && t.color ? `background:${esc(t.color)}` : ""}"></span>
        ${String.fromCharCode(65 + t.unit)}${t.slot + 1}</div>`).join("")}</div>` : "";

  const clear = p.needs_clear
    ? `<button class="btn primary go" data-clear="${p.id}">Bed is clear${nextJobFor(p) ? " – start next print" : ""}</button>` : "";

  return `<article class="printer${p.needs_clear ? " attn" : ""}${p.online ? "" : " offline"}">
    ${cam}
    <div class="pbody">
      <div class="pname"><h3>${esc(p.name)}</h3><span>${esc(p.model || "")}</span></div>
      ${main}${facts}${ams}${alertsHtml(p)}${clear}
    </div>
  </article>`;
}

function renderSummary(printers) {
  const printing = printers.filter((p) => p.active).length;
  const clear = printers.filter((p) => p.needs_clear).length;
  const ready = printers.filter((p) => p.online && !p.active && !p.needs_clear).length;
  const offline = printers.filter((p) => !p.online).length;
  const queued = state.queue.filter((j) => j.status === "queued");
  const work = queued.reduce((a, j) => a + (j.est_seconds || 0), 0);
  const stat = (n, label, attn) => `<div class="stat${attn ? " attn" : ""}"><b>${n}</b><span>${label}</span></div>`;
  $("#summary").innerHTML = [
    stat(printing, "printing"),
    stat(ready, "ready"),
    clear ? stat(clear, `bed${clear > 1 ? "s" : ""} to clear`, true) : "",
    offline ? stat(offline, "offline") : "",
    stat(queued.length, `in queue${work ? ` · ${fmtDuration(work)} of printing` : ""}`),
  ].join("");
}

// ---- timeline --------------------------------------------------------------

function renderTimeline(printers) {
  const el = $("#timeline");
  if (!printers.length) { el.innerHTML = `<p class="muted">No printers.</p>`; return; }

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
    ticks.push(`<span class="tick" style="left:${x(t)}%">${label}</span>`);
    lines.push(`<i class="gridline" style="left:${x(t)}%"></i>`);
  }

  const rows = printers.map((p) => {
    const segs = state.timeline.filter((s) => s.printer_id === p.id && s.end > start && s.start < end).map((s) => {
      const l = x(s.start), w = Math.max(x(s.end) - l, 0.4);
      const tip = `${s.name}\n${fmtClock(s.start)} → ${fmtClock(s.end)} (${fmtDuration(s.end - s.start)})`;
      return `<div class="seg ${s.kind}" style="left:${l}%;width:${w}%" title="${esc(tip)}"><span>${esc(s.name)}</span></div>`;
    }).join("");
    return `<div class="tl-row"><div class="tl-label">${esc(p.name)}</div>
      <div class="tl-track">${lines.join("")}${segs}<div class="nowline" style="left:${x(now)}%"></div></div></div>`;
  }).join("");

  el.innerHTML = `${rows}<div class="tl-row axis"><div class="tl-label"></div><div class="tl-track">${ticks.join("")}</div></div>
    <div class="legend"><span><i class="key done"></i>Done</span><span><i class="key failed"></i>Failed</span>
      <span><i class="key printing"></i>Printing</span><span><i class="key queued"></i>Queued (estimate)</span></div>`;
}

// ---- queue & history -------------------------------------------------------

function queueRow(j) {
  let when, where;
  if (j.status === "printing" || j.status === "uploading") {
    when = `Now<small>${esc(printerName(j.printer_id))}</small>`;
    where = `<span class="chip busy">${j.status === "uploading" ? "Sending" : "Printing"}</span>`;
  } else if (j.planned_printer) {
    when = `${fmtClock(j.planned_start)}<small>${esc(printerName(j.planned_printer))}</small>`;
    where = `<span class="chip ghost">Queued</span>`;
  } else {
    when = `–<small>${j.target_printer ? esc(printerName(j.target_printer)) : "No printer"}</small>`;
    where = `<span class="chip ghost" title="${j.target_printer ? "Waiting for that printer to come online" : "No compatible printer online"}">Waiting</span>`;
  }
  const meta = [
    j.uploader && `<span>${esc(j.uploader)}</span>`,
    j.est_seconds && `<span>${fmtDuration(j.est_seconds)}</span>`,
    j.weight_g && `<span>${j.weight_g.toFixed(0)} g</span>`,
    j.model && `<span>${esc(j.model)}</span>`,
    j.filaments.length && `<span>${swatches(j.filaments)}</span>`,
  ].filter(Boolean).join("");
  return `<div class="row">
    <div class="when">${when}</div>
    ${j.thumb ? `<img class="thumb" src="${esc(j.thumb)}" alt="" loading="lazy">` : `<div class="thumb"></div>`}
    <div><div class="t" title="${esc(j.name)}">${esc(j.name)}</div><div class="m">${meta}</div>
      ${j.error ? `<div class="e">${esc(j.error)}</div>` : ""}</div>
    <div>${where}</div>
  </div>`;
}

function historyRow(j) {
  return `<div class="row">
    ${j.thumb ? `<img class="thumb" src="${esc(j.thumb)}" alt="" loading="lazy">` : `<div class="thumb"></div>`}
    <div><div class="t" title="${esc(j.name)}">${esc(j.name)}</div>
      <div class="m">${[j.uploader && esc(j.uploader), j.printer_id && esc(printerName(j.printer_id)), j.finished_at && fmtClock(j.finished_at)].filter(Boolean).join(" · ")}</div></div>
    <span class="res ${esc(j.status)}">${esc(j.status)}</span>
  </div>`;
}

// ---- main loop -------------------------------------------------------------

function render() {
  const printers = state.printers.filter((p) => p.enabled);
  renderSummary(printers);
  if (printers.length) $("#printers").innerHTML = printers.map(renderPrinter).join("");
  renderTimeline(printers);
  const queued = state.queue.filter((j) => j.status === "queued").length;
  $("#queue-count").textContent = queued ? `${queued} waiting` : "";
  $("#queue").innerHTML = state.queue.map(queueRow).join("")
    || `<div class="empty">Nothing queued. Add a print on the right.</div>`;
  $("#history").innerHTML = state.history.slice(0, 10).map(historyRow).join("")
    || `<div class="empty">Nothing yet.</div>`;
}

function setLive(ok) {
  const el = $("#live");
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

document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-clear]");
  if (!btn) return;
  const p = state.printers.find((x) => x.id === Number(btn.dataset.clear));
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

const form = $("#upload"), drop = $("#drop"), fileInput = form.file;

function showFile() {
  const f = fileInput.files[0];
  drop.classList.toggle("has", !!f);
  $("#drop-name").textContent = f ? f.name : "Drop a .gcode.3mf here";
  $("#drop-hint").textContent = f ? `${(f.size / 1048576).toFixed(1)} MB · click to change` : "or click to choose a file";
}
fileInput.addEventListener("change", showFile);
["dragenter", "dragover"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((e) => drop.addEventListener(e, () => drop.classList.remove("over")));
drop.addEventListener("drop", (ev) => {
  ev.preventDefault();
  if (ev.dataTransfer.files.length) { fileInput.files = ev.dataTransfer.files; showFile(); }
});

form.addEventListener("submit", (ev) => {
  ev.preventDefault();
  if (!fileInput.files.length) { toast("Choose a sliced .gcode.3mf file first", true); return; }
  const bar = $("#upload-progress"), btn = form.querySelector("button[type=submit]");
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/jobs");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) bar.firstElementChild.style.width = `${(e.loaded / e.total) * 100}%`;
  };
  const done = () => { bar.classList.add("hidden"); btn.disabled = false; btn.textContent = "Add to queue"; };
  xhr.onload = () => {
    done();
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch {}
    if (xhr.status === 200) {
      toast(data.job_ids.length > 1 ? `Added ${data.job_ids.length} plates to the queue` : "Added to the queue");
      fileInput.value = "";
      showFile();
      refresh();
    } else {
      toast(data.detail || `Upload failed (${xhr.status})`, true);
    }
  };
  xhr.onerror = () => { done(); toast("Upload failed – network error", true); };
  bar.classList.remove("hidden");
  bar.firstElementChild.style.width = "0";
  btn.disabled = true;
  btn.textContent = "Uploading…";
  const name = form.uploader.value.trim();
  if (name) localStorage.setItem("quilt3d-name", name);
  xhr.send(new FormData(form));
});

form.uploader.value = localStorage.getItem("quilt3d-name") || "";
refresh();
setInterval(refresh, POLL_MS);
