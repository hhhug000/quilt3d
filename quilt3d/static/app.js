"use strict";

const POLL_MS = 3000;
let state = null;

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

function fmtDuration(sec) {
  if (sec == null) return "–";
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`;
}

function fmtClock(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return time;
  return `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

function temp(pair) {
  const [cur, target] = Array.isArray(pair) ? pair : [pair, null];
  if (cur == null) return "–";
  return target ? `${Math.round(cur)}° / ${Math.round(target)}°` : `${Math.round(cur)}°`;
}

function pillClass(p) {
  if (!p.enabled || !p.online) return "off";
  if (p.state === "FAILED" || p.print_error) return "bad";
  if (p.state === "PAUSE") return "warn";
  if (p.active || p.upload_progress != null) return "busy";
  if (p.needs_clear) return "warn";
  return "ok";
}

function filamentDots(list) {
  return (list || []).map((f) =>
    `<span class="dot" style="background:${esc(f.color || "#888")}" title="${esc(f.type || "")}${f.used_g ? ` · ${f.used_g.toFixed(1)} g` : ""}"></span>`
  ).join("");
}

function printerName(id) {
  const p = state.printers.find((x) => x.id === id);
  return p ? p.name : "?";
}

// ---- printers --------------------------------------------------------------

function renderPrinter(p) {
  const job = p.job_id ? state.queue.find((j) => j.id === p.job_id) : null;
  const thumb = job && job.thumb
    ? `<img src="${esc(job.thumb)}" alt="">`
    : `<div class="thumb-empty">${p.online ? "" : "⏻"}</div>`;

  let body = "";
  if (p.upload_progress != null) {
    const pct = Math.round(p.upload_progress * 100);
    body += `<div class="file">${esc(job ? job.name : "")}</div>
      <div class="progress"><div style="width:${pct}%"></div></div>
      <div class="row muted small"><span>Sending to printer</span><span>${pct}%</span></div>`;
  } else if (p.progress != null) {
    const eta = p.remaining_min != null ? state.now + p.remaining_min * 60 : null;
    body += `<div class="file" title="${esc(p.file)}">${esc(p.file || "Unnamed print")}</div>
      <div class="progress"><div style="width:${p.progress}%"></div></div>
      <div class="row small">
        <span><b>${p.progress}%</b>${p.total_layers ? ` · layer ${p.layer}/${p.total_layers}` : ""}</span>
        <span>${p.active ? `${fmtDuration((p.remaining_min || 0) * 60)} left` : "Done"}</span>
      </div>
      ${eta && p.active ? `<div class="muted small">Done around ${fmtClock(eta)}</div>` : ""}
      ${job && job.uploader ? `<div class="muted small">Queued by ${esc(job.uploader)}</div>` : ""}`;
  } else if (p.online) {
    body += `<div class="muted">${p.needs_clear ? "Waiting for the bed to be cleared" : "Ready for the next print"}</div>`;
  } else if (p.error) {
    body += `<div class="muted small">${esc(p.error)}</div>`;
  }

  const stats = p.online ? `
    <dl class="stats">
      <div><dt>Nozzle</dt><dd>${temp(p.nozzle)}</dd></div>
      <div><dt>Bed</dt><dd>${temp(p.bed)}</dd></div>
      ${p.chamber ? `<div><dt>Chamber</dt><dd>${temp(p.chamber)}</dd></div>` : ""}
      ${p.speed && p.active ? `<div><dt>Speed</dt><dd>${esc(p.speed)}</dd></div>` : ""}
    </dl>
    ${p.trays.length ? `<div class="trays">${p.trays.map((t) =>
      `<span class="dot big" style="background:${esc(t.color || "transparent")}" title="AMS ${t.unit + 1} slot ${t.slot + 1}: ${esc(t.type || "empty")}"></span>`).join("")}</div>` : ""}
    ${p.print_error ? `<div class="flash error small">Printer error ${p.print_error.toString(16).toUpperCase().padStart(8, "0")}</div>` : ""}
    ${p.hms_count ? `<div class="flash warn small">${p.hms_count} health warning${p.hms_count > 1 ? "s" : ""} – check the printer screen</div>` : ""}
  ` : "";

  const clearBtn = p.needs_clear
    ? `<button class="primary wide" data-clear="${p.id}">✓ Bed is clear – start next print</button>` : "";

  return `<article class="card printer">
    <div class="printer-head">
      <div><h3>${esc(p.name)}</h3><span class="muted small">${esc(p.model || "")}</span></div>
      <span class="pill ${pillClass(p)}">${esc(p.label)}</span>
    </div>
    <div class="printer-body">
      <div class="thumb">${thumb}</div>
      <div class="printer-info">${body}</div>
    </div>
    ${stats}
    ${clearBtn}
  </article>`;
}

// ---- timeline --------------------------------------------------------------

function renderTimeline() {
  const el = $("#timeline");
  const printers = state.printers.filter((p) => p.enabled);
  if (!printers.length) { el.innerHTML = `<p class="muted">No printers.</p>`; return; }

  const now = state.now;
  const lastEnd = Math.max(now, ...state.timeline.map((s) => s.end));
  const start = now - 2 * 3600;
  const end = Math.min(Math.max(now + 8 * 3600, lastEnd + 1800), now + 72 * 3600);
  const span = end - start;
  const x = (t) => ((Math.min(Math.max(t, start), end) - start) / span) * 100;

  const stepH = span > 36 * 3600 ? 6 : span > 16 * 3600 ? 2 : 1;
  const ticks = [];
  const first = new Date(start * 1000); first.setMinutes(0, 0, 0);
  for (let t = first.getTime() / 1000 + 3600; t < end; t += 3600) {
    const d = new Date(t * 1000);
    if (d.getHours() % stepH) continue;
    const label = d.getHours() === 0
      ? d.toLocaleDateString([], { weekday: "short" })
      : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    ticks.push(`<span class="tick" style="left:${x(t)}%">${label}</span>`);
  }

  const rows = printers.map((p) => {
    const segs = state.timeline.filter((s) => s.printer_id === p.id && s.end > start && s.start < end)
      .map((s) => {
        const l = x(s.start), w = Math.max(x(s.end) - l, 0.4);
        const tip = `${s.name}\n${fmtClock(s.start)} → ${fmtClock(s.end)} (${fmtDuration(s.end - s.start)})`;
        return `<div class="seg ${s.kind}" style="left:${l}%;width:${w}%" title="${esc(tip)}"><span>${esc(s.name)}</span></div>`;
      }).join("");
    return `<div class="tl-row"><div class="tl-label">${esc(p.name)}</div>
      <div class="tl-track">${segs}<div class="now" style="left:${x(now)}%"></div></div></div>`;
  }).join("");

  el.innerHTML = `${rows}<div class="tl-row axis"><div class="tl-label"></div><div class="tl-track">${ticks.join("")}</div></div>
    <div class="legend small muted">
      <span><i class="seg-key done"></i>Done</span><span><i class="seg-key failed"></i>Failed</span>
      <span><i class="seg-key printing"></i>Printing</span><span><i class="seg-key queued"></i>Queued (estimate)</span>
    </div>`;
}

// ---- queue & history -------------------------------------------------------

function jobRow(j, history) {
  let where = "";
  if (j.status === "printing" || j.status === "uploading") {
    where = `<span class="pill busy">${j.status === "uploading" ? "Sending" : "Printing"} on ${esc(printerName(j.printer_id))}</span>`;
  } else if (history) {
    const cls = j.status === "done" ? "ok" : j.status === "failed" ? "bad" : "off";
    where = `<span class="pill ${cls}">${esc(j.status)}</span>`;
  } else if (j.planned_printer) {
    where = `<span class="muted small">${esc(printerName(j.planned_printer))} · ~${fmtClock(j.planned_start)}</span>`;
  } else {
    where = `<span class="muted small">${j.target_printer ? `Waiting for ${esc(printerName(j.target_printer))}` : "No compatible printer online"}</span>`;
  }
  const meta = [
    j.est_seconds ? fmtDuration(j.est_seconds) : null,
    j.weight_g ? `${j.weight_g.toFixed(0)} g` : null,
    j.model || null,
    j.uploader ? `by ${esc(j.uploader)}` : null,
    history && j.finished_at ? fmtClock(j.finished_at) : null,
  ].filter(Boolean).join(" · ");
  return `<div class="job">
    <div class="job-thumb">${j.thumb ? `<img src="${esc(j.thumb)}" alt="" loading="lazy">` : ""}</div>
    <div class="job-main">
      <div class="job-name" title="${esc(j.name)}">${esc(j.name)}</div>
      <div class="muted small">${meta} ${filamentDots(j.filaments)}</div>
      ${j.error ? `<div class="small err">${esc(j.error)}</div>` : ""}
    </div>
    <div class="job-where">${where}</div>
  </div>`;
}

// ---- main loop -------------------------------------------------------------

function render() {
  const enabled = state.printers.filter((p) => p.enabled);
  if (enabled.length) $("#printers").innerHTML = enabled.map(renderPrinter).join("");
  renderTimeline();
  const queued = state.queue.filter((j) => j.status === "queued").length;
  $("#queue-count").textContent = queued ? `${queued} waiting` : "";
  $("#queue").innerHTML = state.queue.map((j) => jobRow(j, false)).join("")
    || `<p class="muted">Queue is empty.</p>`;
  $("#history").innerHTML = state.history.map((j) => jobRow(j, true)).join("")
    || `<p class="muted">Nothing yet.</p>`;
}

async function refresh() {
  try {
    const r = await fetch("/api/state");
    if (!r.ok) throw new Error(r.status);
    state = await r.json();
    render();
    $("#updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (e) {
    $("#updated").textContent = "Connection lost – retrying…";
  }
}

document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-clear]");
  if (!btn) return;
  const p = state.printers.find((x) => x.id === Number(btn.dataset.clear));
  if (!confirm(`Confirm the bed of ${p ? p.name : "this printer"} is empty and the plate is back in place?\n\nThe next queued print will start automatically.`)) return;
  btn.disabled = true;
  const r = await fetch(`/api/printers/${btn.dataset.clear}/clear-bed`, { method: "POST" });
  if (!r.ok) alert((await r.json().catch(() => ({}))).detail || "Failed");
  refresh();
});

$("#upload").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const form = ev.target, msg = $("#upload-msg"), bar = $("#upload-progress");
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/jobs");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) bar.firstElementChild.style.width = `${(e.loaded / e.total) * 100}%`;
  };
  xhr.onload = () => {
    bar.classList.add("hidden");
    form.querySelector("button").disabled = false;
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch {}
    if (xhr.status === 200) {
      msg.className = "small ok";
      msg.textContent = data.job_ids.length > 1 ? `Added ${data.job_ids.length} plates to the queue.` : "Added to the queue.";
      form.file.value = "";
      refresh();
    } else {
      msg.className = "small err";
      msg.textContent = data.detail || `Upload failed (${xhr.status})`;
    }
  };
  xhr.onerror = () => {
    bar.classList.add("hidden");
    form.querySelector("button").disabled = false;
    msg.className = "small err";
    msg.textContent = "Upload failed – network error";
  };
  msg.textContent = "";
  bar.classList.remove("hidden");
  bar.firstElementChild.style.width = "0";
  form.querySelector("button").disabled = true;
  const name = form.uploader.value.trim();
  if (name) localStorage.setItem("quilt3d-name", name);
  xhr.send(new FormData(form));
});

$("#upload").uploader.value = localStorage.getItem("quilt3d-name") || "";
refresh();
setInterval(refresh, POLL_MS);
