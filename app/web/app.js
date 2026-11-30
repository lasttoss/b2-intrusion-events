const $ = (s) => document.querySelector(s);
const state = { cameras: [], tiles: new Map(), drawing: null, pollTimer: null };

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
  if (res.status === 204) return null;
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

// ---------------------------------------------------------------- camera grid
function tileFor(cam) {
  const el = document.createElement("div");
  el.className = "tile";
  el.dataset.cam = cam.id;
  el.innerHTML = `
    <img alt="${cam.name}" src="/api/cameras/${cam.id}/stream.mjpg?fps=5">
    <div class="bar">
      <span class="name">${cam.name}</span>
      <span class="chip connecting" data-role="state">…</span>
      <span style="flex:1"></span>
      <select data-role="ui-fps" title="display fps">
        <option value="2">2 fps</option><option value="5" selected>5 fps</option>
        <option value="10">10 fps</option><option value="15">15 fps</option>
      </select>
    </div>
    <div class="foot"><span data-role="fps">—</span><span data-role="infer">—</span></div>`;
  el.querySelector('[data-role="ui-fps"]').addEventListener("change", (e) => {
    const img = el.querySelector("img");
    img.src = `/api/cameras/${cam.id}/stream.mjpg?fps=${e.target.value}&t=${Date.now()}`;
  });
  el.addEventListener("click", () => { state.drawing = state.drawing ? { ...state.drawing, cam } : null; });
  return el;
}

function renderGrid() {
  const grid = $("#grid");
  const seen = new Set(state.cameras.map((c) => c.id));
  for (const [id, el] of state.tiles) if (!seen.has(id)) { el.remove(); state.tiles.delete(id); }
  for (const cam of state.cameras) {
    if (!state.tiles.has(cam.id)) {
      const el = tileFor(cam);
      state.tiles.set(cam.id, el);
      grid.appendChild(el);
    }
    const el = state.tiles.get(cam.id);
    const chip = el.querySelector('[data-role="state"]');
    chip.textContent = cam.status;
    chip.className = `chip ${cam.status}`;
    el.querySelector('[data-role="fps"]').textContent =
      cam.fps != null ? `${cam.fps.toFixed(1)} fps read` : "no frames";
    el.querySelector('[data-role="infer"]').textContent =
      cam.infer_ms != null ? `${cam.infer_ms.toFixed(0)} ms infer` : "—";
  }
  $("#hdr").textContent = `${state.cameras.length} camera(s) · ${state.cameras.filter(c => c.status === "connected").length} connected`;
}

async function pollCameras() {
  try { state.cameras = await api("/api/cameras"); renderGrid(); refreshActCameras(); refreshEvCameras(state.cameras); }
  catch (e) { $("#hdr").textContent = `api error: ${e.message}`; }
}

// --------------------------------------------------------------------- events
function fmtTime(ts) {
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString("en-GB", { hour12: false });
}

function addEventRow(ev, prepend = true) {
  const body = $("#ev-body");
  const tr = document.createElement("tr");
  tr.className = ev.event_type;
  tr.dataset.evId = ev.id;
  const score = (ev.decision || "").replace(/[^0-9.]/g, "");
  tr.innerHTML = `<td>${fmtTime(ev.ts)}</td><td>${(ev.camera_id || "").slice(0, 6)}</td>
    <td class="ev">${ev.event_type}</td><td>${ev.object_class}</td>
    <td>${Number(ev.confidence).toFixed(2)}</td><td>${ev.zone_name || (ev.zone_id || "").slice(0, 6)}</td>
    <td>${score || "—"}</td><td>${ev.snapshot ? `<a class="snap" href="#" data-snap="/api/events/${ev.id}/snapshot">jpg</a>` : "—"}</td>`;
  if (prepend) body.prepend(tr); else body.appendChild(tr);
  while (body.children.length > 200) body.lastChild.remove();
}

function evQuery() {
  const cam = $("#f-ev-cam").value;
  const type = $("#f-ev-type").value;
  const win = Number($("#f-ev-window").value || 0);
  const q = new URLSearchParams({ limit: "80" });
  if (cam) q.set("camera_id", cam);
  if (type) q.set("event_type", type);
  return { qs: q.toString(), klass: $("#f-ev-class").value, since: win ? Date.now() / 1000 - win : 0 };
}

async function loadEvents() {
  const { qs, klass, since } = evQuery();
  const [all, stats] = await Promise.all([api(`/api/events?${qs}`), api("/api/events/stats")]);
  const events = all.filter((e) => (!klass || e.object_class === klass) && (!since || e.ts >= since));
  const body = $("#ev-body"); body.innerHTML = "";
  for (const ev of events) addEventRow(ev, false);
  $("#stats").innerHTML = Object.entries(stats.by_type)
    .map(([k, v]) => `<span>${k} <b>${v}</b></span>`).join("") +
    Object.entries(stats.by_class).slice(0, 4)
      .map(([k, v]) => `<span>${k} <b>${v}</b></span>`).join("");
}

// ------------------------------------------------------------------ websocket
function connectWs() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/events`);
  ws.onmessage = (msg) => {
    const data = JSON.parse(msg.data);
    if (data.type === "event") { addEventRow(data); loadStatsSoon(); }
    if (data.type === "status") { pollCameras(); }
    if (data.type === "activity") { loadActivity(); }
    if (data.type === "alert") { loadAlerts(); loadActivity(); }
  };
  ws.onclose = () => setTimeout(connectWs, 1500);
  setInterval(() => { if (ws.readyState === 1) ws.send("ping"); }, 20000);
}

let statsTimer = null;
async function openEvent(id) {
  const pack = await api(`/api/events/${id}/evidence`);
  const ev = pack.event;
  $("#ev-title").textContent =
    `${ev.event_type} · ${ev.object_class} · conf ${Number(ev.confidence).toFixed(2)} · ` +
    `${fmtTime(ev.ts)} · zone ${ev.zone_name || ev.zone_id || "-"}`;
  $("#ev-snap").src = pack.snapshot_url || "";
  $("#ev-snap").style.display = pack.snapshot_url ? "" : "none";
  const clip = $("#ev-clip");
  if (pack.clip_url) { clip.src = pack.clip_url; clip.style.display = ""; }
  else { clip.removeAttribute("src"); clip.style.display = "none"; }
  $("#ev-json").textContent = JSON.stringify(
    { event: ev, activity_around_event: pack.activity }, null, 2);
  $("#ev-links").innerHTML =
    `${pack.snapshot_url ? `<a href="${pack.snapshot_url}" target="_blank">snapshot</a>` : ""}
     ${pack.clip_url ? `<a href="${pack.clip_url}" target="_blank">clip (mp4)</a>` : ""}
     <a href="/api/events/${id}/evidence" target="_blank">evidence json</a>`;
  $("#ev-modal").classList.add("on");
}

function loadStatsSoon() { clearTimeout(statsTimer); statsTimer = setTimeout(loadEvents, 800); }

// -------------------------------------------------------------------- alerts
async function loadAlerts() {
  try {
    const data = await api("/api/alerts");
    const box = $("#alerts");
    if (!data.active.length) { box.innerHTML = ""; box.className = ""; return; }
    box.className = "has-alerts";
    box.innerHTML = data.active.map((a) =>
      `<div class="alert ${a.severity}"><b>${a.severity.toUpperCase()}</b> ${a.code} — ${a.message}</div>`).join("");
  } catch {}
}

// ------------------------------------------------------------------ activity
const LVL_CLASS = { info: "connected", warn: "reconnecting", error: "lost", debug: "connecting" };

function actRow(a) {
  const t = new Date(a.ts * 1000).toLocaleTimeString("en-GB", { hour12: false });
  const cam = state.cameras.find((c) => c.id === a.camera_id);
  const ctx = a.context ? JSON.stringify(a.context) : "";
  return `<div class="act"><span class="chip ${LVL_CLASS[a.level] || ""}">${a.level}</span>
    <span class="mono">${t}</span> <b>${a.code}</b>
    <span class="dim">${cam ? cam.name : (a.component || "")}</span> — ${a.message}
    ${ctx ? `<span class="ctx">${ctx.slice(0, 160)}</span>` : ""}</div>`;
}

async function loadActivity() {
  const level = $("#f-act-level").value;
  const cam = $("#f-act-cam").value;
  const qs = new URLSearchParams({ limit: "120" });
  if (level) qs.set("level", level);
  if (cam) qs.set("camera_id", cam);
  const [rows, summary] = await Promise.all([api(`/api/activity?${qs}`), api("/api/activity/summary")]);
  $("#activity").innerHTML = rows.map(actRow).join("") || '<div class="act dim">no activity yet</div>';
  const lv = summary.by_level || {};
  $("#act-summary").textContent =
    `15m: ${lv.info || 0} info · ${lv.warn || 0} warn · ${lv.error || 0} error`;
}

function refreshEvCameras(cams) {
  const sel = $("#f-ev-cam");
  const current = sel.value;
  sel.innerHTML = '<option value="">all cameras</option>' +
    cams.map((c) => `<option value="${c.id}">${c.name}</option>`).join("");
  if (current) sel.value = current;
}

function refreshActCameras() {
  const sel = $("#f-act-cam");
  const keep = sel.value;
  sel.innerHTML = '<option value="">all cameras</option>' +
    state.cameras.map((c) => `<option value="${c.id}">${c.name}</option>`).join("");
  sel.value = keep;
}

$("#f-act-level").addEventListener("change", loadActivity);
$("#f-act-cam").addEventListener("change", loadActivity);
$("#btn-bundle").addEventListener("click", async () => {
  const data = await api("/api/debug/bundle");
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `b2-debug-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "")}.json`;
  a.click(); URL.revokeObjectURL(a.href);
});

// --------------------------------------------------------------- zone drawing
function startDraw() {
  const cam = state.drawing?.cam || state.cameras[0];
  if (!cam) return;
  state.drawing = { cam, points: [] };
  $("#hint").textContent = "Click on the image to add points, then press Draw zone again to save.";
  $("#btn-draw").textContent = "Save zone";
}

function handleDrawClick(ev, el) {
  if (!state.drawing) return;
  const img = el.querySelector("img");
  const rect = img.getBoundingClientRect();
  const x = (ev.clientX - rect.left) / rect.width;
  const y = (ev.clientY - rect.top) / rect.height;
  state.drawing.points.push([+x.toFixed(4), +y.toFixed(4)]);
  const svg = el.querySelector("svg") || (() => {
    const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    s.setAttribute("viewBox", "0 0 1 1");
    s.setAttribute("preserveAspectRatio", "none");
    s.style.cssText = "position:absolute;inset:0;width:100%;height:100%;pointer-events:none";
    el.appendChild(s); return s;
  })();
  svg.innerHTML = `<polygon points="${state.drawing.points.map(p => p.join(",")).join(" ")}"
      fill="#eb6c3622" stroke="#eb6c36" stroke-width="0.004" vector-effect="non-scaling-stroke"/>`;
}

async function saveZone() {
  const d = state.drawing;
  if (!d || d.points.length < 3) { $("#hint").textContent = "Need at least 3 points."; return; }
  const name = prompt("Zone name?", "Zone 1") || "Zone 1";
  await api("/api/zones", { method: "POST", body: JSON.stringify({
    camera_id: d.cam.id, name, polygon: d.points, min_frames: 3, dwell_s: 3, cooldown_s: 8 }) });
  state.drawing = null;
  $("#hint").textContent = "Zone saved. It is live within one plan poll (5 s).";
  $("#btn-draw").textContent = "Draw zone";
  const svg = document.querySelector(".tile svg"); if (svg) svg.remove();
}

// -------------------------------------------------------------------- wiring
$("#btn-add-cam").addEventListener("click", () => $("#drawer").classList.toggle("on"));
$("#btn-save-cam").addEventListener("click", async () => {
  const body = {
    name: $("#f-cam-name").value || "Camera",
    rtsp_url: $("#f-cam-url").value,
    target_fps: +$("#f-cam-fps").value, every_n: +$("#f-cam-every").value,
  };
  if (!body.rtsp_url) { $("#hint").textContent = "RTSP URL is required."; return; }
  await api("/api/cameras", { method: "POST", body: JSON.stringify(body) });
  $("#drawer").classList.remove("on"); $("#hint").textContent = "Camera added.";
  pollCameras();
});
$("#btn-draw").addEventListener("click", () => state.drawing?.points?.length ? saveZone() : startDraw());
document.addEventListener("click", (ev) => {
  const tile = ev.target.closest(".tile");
  if (tile && state.drawing) handleDrawClick(ev, tile);
  const row = ev.target.closest("tr[data-ev-id]");
  if (row && !ev.target.closest("a.snap")) openEvent(row.dataset.evId);
  const snap = ev.target.closest("a.snap");
  if (snap) { ev.preventDefault(); $("#snap-img").src = snap.dataset.snap; $("#snap-modal").classList.add("on"); }
});
$("#snap-modal").addEventListener("click", () => $("#snap-modal").classList.remove("on"));
$("#ev-close").addEventListener("click", () => $("#ev-modal").classList.remove("on"));
$("#ev-modal").addEventListener("click", (e) => { if (e.target.id === "ev-modal") e.target.classList.remove("on"); });
for (const id of ["f-ev-cam", "f-ev-type", "f-ev-class", "f-ev-window"]) {
  $(`#${id}`).addEventListener("change", loadEvents);
}
$("#btn-ev-reset").addEventListener("click", () => {
  for (const id of ["f-ev-cam", "f-ev-type", "f-ev-class", "f-ev-window"]) $(`#${id}`).value = "";
  loadEvents();
});

async function sysInfo() {
  try { const s = await api("/api/system"); $("#sys").textContent =
    `load ${s.load1.toFixed(2)} · mem used ${s.mem_used_pct.toFixed(0)}%`; } catch {}
}

pollCameras(); loadEvents(); loadActivity(); loadAlerts(); connectWs(); sysInfo();
setInterval(pollCameras, 3000); setInterval(sysInfo, 8000);
setInterval(loadActivity, 5000); setInterval(loadAlerts, 5000);
