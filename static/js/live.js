// Live printer pages: MQTT over WSS straight to the broker with a short-lived user token
// (PROTOCOL.md 1.2, 2, 3, 5, 6.1 /mqtt/token, 6.2 Live updates).
//
// The page is server-rendered from the last status the hub saved. This module then keeps every element
// inside [data-device-id] current:
//   [data-field]                 text from the device's status (format.js summarize), set with textContent
//   [data-show="job|nojob"]      shown when a print is (or isn't) on the printer
//   [data-show="active|inactive"]  shown while the printer is (or isn't) online and printing or paused
//   [data-control-state]         space-separated printer states; shown only while the printer is online and in one
//                                of them (Pause while printing, Resume while paused, ...)
//   [data-estop-note]            shown while the printer can't be reached from here (live link down or printer offline)
//   [data-live-banner]           the one "Live updates paused" banner; its [data-live-retry] button reconnects now
//   [data-cmd] (+ data-args)     publishes a command; a <form data-cmd> adds its fields to the args.
//                                data-when="printing paused" enables it only in those states;
//                                data-confirm-dialog="<dialog id>" asks first (button value="ok" confirms);
//                                data-quiet: no success toast
// The root's data-online attribute is kept current too; app.css hides [data-online-only] / [data-offline-only] by it.
// Token requests back off (2 s doubling to 60 s, longer if the hub sends Retry-After) so a struggling hub isn't hammered.
// Messages are attributed to a device by their topic only. Device strings are only ever set as text (textContent), never parsed as HTML.

import { toast } from "./ui.js";
import * as F from "./format.js";

const TOKEN_URL = "/api/v1/mqtt/token";
const MQTT_MODULE = new URL("../vendor/mqtt.esm.js", import.meta.url).href;
const KINDS = ["status", "conn", "event", "resp"];
const CMD_TIMEOUT_MS = 15000;
const BANNER_DELAY_MS = 1500;
const RETRY_MIN_MS = 2000;
const RETRY_MAX_MS = 60000;
const MAX_EVENTS = 20;
const MAX_FILES = 500;        // everything files.list returns; the browser pages it
const FILES_PAGE_SIZE = 10;

const devices = new Map(); // id -> {roots, name, status, online, lastSeen, canCommand, inflight, filesLoaded, queueLoaded}
const pending = new Map(); // cmd id -> {device, resolve, timer}
const seenEvents = [];     // envelope ids, to drop duplicates while two connections overlap during a token refresh

let link = "connecting";   // connecting | connected | down | signed-out
let client = null;         // the connection in use
let offsetMs = 0;          // hub clock - local clock
let prefix = "ocr/v1";
let gen = 0;
let retryDelay = RETRY_MIN_MS;
let notBefore = 0;         // no token request before this (Date.now() ms): set from 429 Retry-After
let lastAttempt = 0;
let retryTimer = 0;
let refreshTimer = 0;
let bannerTimer = 0;
let mqttLib = null;

// ---------- page model

for (const root of document.querySelectorAll("[data-device-id]")) {
  const id = root.dataset.deviceId;
  if (!devices.has(id)) {
    devices.set(id, {
      roots: [], name: root.dataset.deviceName || "Printer", status: undefined,
      online: root.dataset.online === "true", lastSeen: Number(root.dataset.lastSeen) || 0,
      canCommand: false, inflight: 0, filesLoaded: false, queueLoaded: false,
    });
  }
  devices.get(id).roots.push(root);
}

const hubNow = () => Date.now() + offsetMs;

function newId() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function setTone(badge, tone) {
  for (const t of F.TONES) badge.classList.remove(`badge-${t}`);
  badge.classList.add(`badge-${F.TONES.includes(tone) ? tone : "muted"}`);
}

// ---------- rendering

function render(id) {
  const d = devices.get(id);
  const known = d.status !== undefined;
  if (!known && !d.online) {
    // Went offline before the first live status: nothing on the printer can be running from here.
    for (const root of d.roots) for (const n of root.querySelectorAll('[data-show="active"], [data-show="inactive"]')) n.hidden = n.dataset.show === "active";
  }
  const m = F.summarize(known ? d.status : null, d.online, d.lastSeen);
  for (const root of d.roots) {
    root.dataset.online = String(d.online);
    if (known) root.dataset.state = m.state;
    for (const f of root.querySelectorAll("[data-field]")) {
      const name = f.dataset.field;
      if (name === "conn") f.textContent = m.conn;
      else if (name === "state") {
        if (!known && d.online) continue; // keep the server's badge until the first status arrives
        f.textContent = m.label;
        setTone(f, m.tone);
      }
      if (!known) continue;
      switch (name) {
        case "filename": f.textContent = m.filename; f.title = m.path; break;
        case "job-caption": f.textContent = m.jobCaption; f.hidden = !m.jobCaption; break;
        case "progress": f.value = m.progress; f.textContent = `${m.progress}%`; break;
        case "progress-text": f.textContent = `${m.progress}%`; break;
        case "eta": f.textContent = m.eta || "–"; break;
        case "eta-left": f.textContent = m.eta ? `${m.eta} left` : ""; break;
        case "elapsed": f.textContent = m.elapsed || "–"; break;
        case "layer": f.textContent = m.layer || "–"; break;
        case "message": f.textContent = m.message; f.hidden = !m.message; break;
        case "temp": f.textContent = (m.byKey[f.dataset.heater] || {}).text || "–"; break;
        case "queue-state":
          f.textContent = m.queueJobs.length ? `${m.queueJobs.length} waiting${m.queueState === "paused" ? " · queue paused" : ""}` : "";
          break;
      }
    }
    if (known) {
      for (const n of root.querySelectorAll("[data-show]")) {
        const want = n.dataset.show;
        n.hidden = want === "job" ? !m.hasJob : want === "nojob" ? m.hasJob : want === "active" ? !m.active : m.active;
      }
      for (const n of root.querySelectorAll("[data-show-queue]")) n.hidden = !(m.queueJobs.length && n.dataset.showQueue === m.queueState);
      renderHeaters(root, m.heaters);
      if (d.status && d.status.queue) renderQueue(root, m.queueJobs);
    }
  }
  gate(id);
}

function renderHeaters(root, list) {
  const ul = root.querySelector("[data-heaters]");
  if (!ul) return;
  const sig = list.map((h) => `${h.key}${h.settable ? "*" : ""}|`).join("");
  if (sig === ul.dataset.heaters) return; // same heaters: the temp fields above already updated
  ul.dataset.heaters = sig;
  const controls = ul.hasAttribute("data-heater-controls");
  const items = list.map((h) => {
    const li = el("li", "heater");
    const info = el("div", "heater__info");
    const value = el("span", "heater__value", h.text);
    value.dataset.field = "temp";
    value.dataset.heater = h.key;
    info.append(el("span", "heater__name", h.label), value);
    li.append(info);
    if (controls && h.settable) {
      const domId = `heater-${h.key.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")}`;
      const form = el("form", "heater__set");
      form.dataset.cmd = "temp.set";
      form.dataset.args = JSON.stringify({ heater: h.key });
      form.dataset.label = h.label;
      const label = el("label", "visually-hidden", `${h.label} target, °C`);
      label.htmlFor = domId;
      const input = el("input");
      Object.assign(input, { id: domId, name: "target", type: "number", min: "0", max: "500", step: "1", placeholder: "°C", required: true });
      input.inputMode = "numeric";
      const set = el("button", "btn btn-secondary btn-small", "Set");
      set.type = "submit";
      const off = el("button", "btn btn-ghost btn-small", "Off");
      off.type = "button";
      off.dataset.cmd = "temp.set";
      off.dataset.args = JSON.stringify({ heater: h.key, target: 0 });
      off.dataset.label = h.label;
      form.append(label, input, set, off);
      li.append(form);
    }
    return li;
  });
  if (!items.length) items.push(el("li", "list-empty", "Temperatures appear here once the printer connects."));
  ul.replaceChildren(...items);
}

function renderQueue(root, jobs) {
  const ul = root.querySelector("[data-queue]");
  if (!ul) return;
  const sig = JSON.stringify(jobs);
  if (sig === ul.dataset.sig) return;
  ul.dataset.sig = sig;
  const controls = ul.hasAttribute("data-queue-controls");
  const items = jobs.map((j) => {
    const li = el("li", "list__item");
    const main = el("span", "list__main");
    const title = el("span", "list__title", j.name);
    title.title = j.path;
    main.append(title);
    li.append(main);
    if (controls && j.jobId) {
      const b = el("button", "btn btn-ghost btn-small", "Remove");
      b.type = "button";
      b.dataset.cmd = "queue.remove";
      b.dataset.args = JSON.stringify({ job_ids: [j.jobId] });
      li.append(b);
    }
    return li;
  });
  if (!items.length) items.push(el("li", "list-empty", controls ? "Nothing in the queue. Add a file from the list below." : "Nothing in the queue."));
  ul.replaceChildren(...items);
}

function renderFiles(id, files) {
  const d = devices.get(id);
  if (Array.isArray(files)) {
    d.files = files
      .filter((f) => f && typeof f.path === "string")
      .sort((a, b) => (Number(b.modified) || 0) - (Number(a.modified) || 0))
      .slice(0, MAX_FILES);
  }
  const list = d.files || [];
  const pages = Math.max(1, Math.ceil(list.length / FILES_PAGE_SIZE));
  d.filesPage = Math.min(Math.max(1, d.filesPage || 1), pages);   // keep the page across refreshes
  const start = (d.filesPage - 1) * FILES_PAGE_SIZE;
  const pageItems = list.slice(start, start + FILES_PAGE_SIZE);
  for (const root of d.roots) {
    const ul = root.querySelector("[data-files]");
    if (!ul) continue;
    const status = root.querySelector("[data-files-status]");
    if (status) {
      status.textContent = !list.length
        ? "No files on this printer yet. Send one from Files."
        : `Showing ${start + 1}–${start + pageItems.length} of ${list.length}, newest first.`;
    }
    const count = root.querySelector("[data-files-count]");
    if (count) {
      count.textContent = list.length === 1 ? "1 file" : `${list.length} files`;
      count.hidden = false;
    }
    const pager = root.querySelector("[data-files-pager]");
    if (pager) {
      pager.hidden = pages < 2;
      const label = pager.querySelector("[data-files-page-label]");
      if (label) label.textContent = `Page ${d.filesPage} of ${pages}`;
      const prev = pager.querySelector('[data-files-page="prev"]');
      const next = pager.querySelector('[data-files-page="next"]');
      if (prev) prev.disabled = d.filesPage <= 1;
      if (next) next.disabled = d.filesPage >= pages;
    }
    ul.replaceChildren(...pageItems.map((f) => {
      const name = F.basename(f.path);
      const li = el("li", "list__item");
      const main = el("span", "list__main");
      const title = el("span", "list__title", name);
      title.title = f.path;
      main.append(title, el("span", "list__meta", [F.bytes(f.size), F.dateTime(f.modified)].filter(Boolean).join(" · ")));
      const actions = el("span", "list__actions");
      const print = el("button", "btn btn-secondary btn-small", "Print");
      print.type = "button";
      Object.assign(print.dataset, {
        cmd: "print.start", args: JSON.stringify({ filename: f.path }), when: "standby complete cancelled",
        confirmDialog: "dlg-print", confirmText: name,
      });
      print.setAttribute("aria-label", `Print ${name}`);
      const queue = el("button", "btn btn-ghost btn-small", "Add to queue");
      queue.type = "button";
      Object.assign(queue.dataset, { cmd: "queue.add", args: JSON.stringify({ filenames: [f.path] }) });
      queue.setAttribute("aria-label", `Add ${name} to the queue`);
      actions.append(print, queue);
      li.append(main, actions);
      return li;
    }));
  }
  gate(id);
}

// Files pager: Previous / Next re-render from the list already in memory (no new command).
document.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-files-page]");
  if (!b || b.disabled) return;
  const root = b.closest("[data-device-id]");
  const d = root && devices.get(root.dataset.deviceId);
  if (!d) return;
  d.filesPage = (d.filesPage || 1) + (b.dataset.filesPage === "next" ? 1 : -1);
  renderFiles(root.dataset.deviceId);
  const panel = b.closest("[data-files-panel]");
  if (panel) panel.querySelector("summary")?.scrollIntoView({ block: "nearest" });
});

// Remember whether the files panel is open, per printer (collapsed by default).
function restoreFilesPanels() {
  for (const panel of document.querySelectorAll("[data-files-panel]")) {
    const root = panel.closest("[data-device-id]");
    const key = root ? `ocr.files-open.${root.dataset.deviceId}` : null;
    try {
      if (key && localStorage.getItem(key) === "1") panel.open = true;
    } catch (_) { /* storage may be blocked */ }
    panel.addEventListener("toggle", () => {
      try { if (key) localStorage.setItem(key, panel.open ? "1" : "0"); } catch (_) { /* ignore */ }
    });
  }
}
restoreFilesPanels();

function addEvent(id, type, data, envId) {
  if (envId) {
    if (seenEvents.includes(envId)) return;
    seenEvents.push(envId);
    if (seenEvents.length > 200) seenEvents.shift();
  }
  const d = devices.get(id);
  if (type === "print.finished") {
    const line = F.eventLine(type, data);
    toast(`${d.name}: ${line.text}`, line.tone === "danger" ? "error" : "ok");
  }
  for (const root of d.roots) {
    const ol = root.querySelector("[data-events]");
    if (!ol) continue;
    ol.querySelector("[data-events-empty]")?.remove();
    if (type === "download.progress") {
      const reqId = String((data && data.req_id) || "");
      const total = Number(data && data.total), got = Number(data && data.received);
      const pct = total > 0 ? Math.min(100, Math.round((got / total) * 100)) : 0;
      let li = [...ol.children].find((n) => n.dataset.req === reqId);
      if (!li) {
        li = eventItem(`Receiving ${F.basename(data && data.filename)}`, "info", `${pct}%`);
        li.dataset.req = reqId;
        ol.prepend(li);
      } else li.querySelector(".badge").textContent = `${pct}%`;
      continue;
    }
    const line = F.eventLine(type, data);
    if (!line) continue;
    if (type === "download.finished") [...ol.children].find((n) => n.dataset.req === String(data && data.req_id))?.remove();
    ol.prepend(eventItem(line.text, line.tone, line.badge));
    while (ol.children.length > MAX_EVENTS) ol.lastElementChild.remove();
  }
  if (type === "download.finished" && data && data.ok && d.filesLoaded) quiet(id, "files.list", { path: "" });
}

function eventItem(text, tone, badgeText) {
  const li = el("li", "list__item");
  const main = el("span", "list__main");
  const title = el("span", "list__title", text);
  title.title = text;
  const meta = el("span", "list__meta");
  const time = el("time", "", "just now");
  time.dateTime = new Date().toISOString();
  time.dataset.format = "relative";
  meta.append(time);
  main.append(title, meta);
  const badge = el("span", "badge", badgeText);
  setTone(badge, tone);
  li.append(main, badge);
  return li;
}

// ---------- which controls can be used right now

function hint(d) {
  if (link === "signed-out") return "You've been signed out. Reload the page to sign in again.";
  if (link === "connecting") return "Connecting to the printer…";
  if (link !== "connected") return ""; // the live banner says it, once
  if (!d.online) return "The printer is offline. Controls come back when it reconnects.";
  if (!d.canCommand) return "You can watch this printer, but not control it.";
  const s = d.status && d.status.state;
  if (s === "offline_klippy" || s === "error") return "The printer software isn't ready. Check Mainsail or Fluidd on the printer.";
  if (F.IDLE.has(s)) return "Nothing is printing right now.";
  return "";
}

function gate(id) {
  const d = devices.get(id);
  const usable = link === "connected" && d.online && d.canCommand;
  const state = (d.status && d.status.state) || "";
  const shownState = d.status ? state : (d.roots[0] && d.roots[0].dataset.state) || ""; // the server's until live
  const unreachable = link === "down" || link === "signed-out" || (link === "connected" && !d.online);
  for (const root of d.roots) {
    for (const c of root.querySelectorAll("[data-control-state]")) c.hidden = !(d.online && c.dataset.controlState.split(" ").includes(shownState));
    for (const n of root.querySelectorAll("[data-estop-note]")) n.hidden = !unreachable;
    for (const c of root.querySelectorAll("[data-cmd]")) {
      let ok = usable && (d.inflight === 0 || c.dataset.cmd === "estop");
      if (ok && c.dataset.when) ok = c.dataset.when.split(" ").includes(state);
      const targets = c.tagName === "FORM" ? c.querySelectorAll("button[type=submit]") : [c];
      for (const b of targets) b.disabled = !ok || b.getAttribute("aria-busy") === "true";
    }
    for (const h of root.querySelectorAll('[data-field="control-hint"]')) h.textContent = hint(d);
  }
  // First moment the printer can answer: fill in the lists that need a command.
  if (usable) {
    if (!d.filesLoaded && d.roots.some((r) => r.querySelector("[data-files]"))) {
      d.filesLoaded = true;
      quiet(id, "files.list", { path: "" });
    }
    if (!d.queueLoaded && d.roots.some((r) => r.querySelector("[data-queue]"))) {
      d.queueLoaded = true;
      quiet(id, "queue.list", {});
    }
  }
}

const gateAll = () => devices.forEach((_, id) => gate(id));

// ---------- commands

/** Publish a command; resolves with resp.data ({req_id, ok, result | error}). Never rejects. */
function command(id, type, data) {
  const cmdId = newId();
  return new Promise((resolve) => {
    if (!client || link !== "connected") {
      resolve({ req_id: cmdId, ok: false, error: { code: "not_connected" } });
      return;
    }
    const timer = setTimeout(() => {
      pending.delete(cmdId);
      resolve({ req_id: cmdId, ok: false, error: { code: "timeout" } });
    }, CMD_TIMEOUT_MS);
    pending.set(cmdId, { device: id, resolve, timer });
    const env = { v: 1, id: cmdId, ts: Math.round(hubNow()), type, data };
    client.publish(`${prefix}/d/${id}/cmd`, JSON.stringify(env),
      { qos: 1, retain: false, properties: { messageExpiryInterval: 60 } }, (err) => {
        if (err && pending.has(cmdId)) {
          clearTimeout(timer);
          pending.delete(cmdId);
          resolve({ req_id: cmdId, ok: false, error: { code: "not_connected" } });
        }
      });
  });
}

function afterOk(id, type, result) {
  if (type === "files.list") renderFiles(id, result && result.files);
  else if (type === "queue.list") {
    // Same shape as status.queue; draw it now (the next status message carries it too).
    const m = F.summarize({ queue: { state: result && result.state, jobs: result && result.jobs } }, true, 0);
    for (const root of devices.get(id).roots) {
      renderQueue(root, m.queueJobs);
      for (const n of root.querySelectorAll("[data-show-queue]")) n.hidden = !(m.queueJobs.length && n.dataset.showQueue === m.queueState);
      for (const f of root.querySelectorAll('[data-field="queue-state"]')) {
        f.textContent = m.queueJobs.length ? `${m.queueJobs.length} waiting${m.queueState === "paused" ? " · queue paused" : ""}` : "";
      }
    }
    gate(id);
  } else if (type.startsWith("queue.")) quiet(id, "queue.list", {});
}

async function quiet(id, type, data) {
  const r = await command(id, type, data);
  if (r.ok) afterOk(id, type, r.result);
  else if (type === "files.list") {
    for (const root of devices.get(id).roots) {
      const s = root.querySelector("[data-files-status]");
      if (s) { s.hidden = false; s.textContent = `Couldn't load the files. ${F.errorText(r.error, type)}`; }
    }
    devices.get(id).filesLoaded = false; // try again next time the printer is reachable
  }
}

async function run(id, src, type, data, busy) {
  const d = devices.get(id);
  d.inflight++;
  busy.setAttribute("aria-busy", "true");
  gate(id);
  const r = await command(id, type, data);
  d.inflight--;
  busy.removeAttribute("aria-busy");
  gate(id);
  if (r.ok) {
    afterOk(id, type, r.result);
    const text = "quiet" in src.dataset ? "" : F.okText(type, data, src.dataset.label);
    if (text) toast(text, "ok");
    if (src.tagName === "FORM") src.reset();
  } else {
    toast(F.errorText(r.error, type), "error");
  }
}

function argsOf(node) {
  try {
    const a = node.dataset.args ? JSON.parse(node.dataset.args) : {};
    return a && typeof a === "object" && !Array.isArray(a) ? a : {};
  } catch {
    return {};
  }
}

function trigger(src, data, busy) {
  const root = src.closest("[data-device-id]");
  if (!root || !devices.has(root.dataset.deviceId)) return;
  const id = root.dataset.deviceId;
  const type = src.dataset.cmd;
  const dlg = src.dataset.confirmDialog && document.getElementById(src.dataset.confirmDialog);
  if (dlg instanceof HTMLDialogElement && typeof dlg.showModal === "function") {
    for (const t of dlg.querySelectorAll("[data-confirm-text]")) t.textContent = src.dataset.confirmText || "";
    dlg.returnValue = "";
    dlg.addEventListener("close", () => { if (dlg.returnValue === "ok") run(id, src, type, data, busy); }, { once: true });
    dlg.showModal();
    return;
  }
  run(id, src, type, data, busy);
}

document.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-cmd]");
  if (!b || b.disabled || b.getAttribute("aria-busy") === "true") return;
  e.preventDefault();
  trigger(b, argsOf(b), b);
});

document.addEventListener("submit", (e) => {
  const form = e.target.closest("form[data-cmd]");
  if (!form) return;
  e.preventDefault();
  const submit = form.querySelector("button[type=submit]");
  if (!submit || submit.disabled) return;
  const data = argsOf(form);
  for (const [k, v] of new FormData(form)) {
    const input = form.elements.namedItem(k);
    data[k] = input && input.type === "number" ? (v === "" ? NaN : Number(v)) : v;
  }
  if (form.dataset.cmd === "temp.set" && !(Number.isFinite(data.target) && data.target >= 0)) {
    toast("Enter a temperature in °C, 0 or more.", "error");
    form.querySelector("input")?.focus();
    return;
  }
  trigger(form, data, submit);
});

// ---------- connection

function handle(topic, payload) {
  if (!topic.startsWith(`${prefix}/d/`)) return;
  const [id, kind, extra] = topic.slice(prefix.length + 3).split("/");
  if (extra !== undefined || !devices.has(id) || !KINDS.includes(kind)) return;
  let msg;
  try { msg = JSON.parse(new TextDecoder().decode(payload)); } catch { return; }
  if (!msg || msg.v !== 1 || !msg.data || typeof msg.data !== "object" || Array.isArray(msg.data)) return;
  const d = devices.get(id);
  if (kind === "status") {
    d.status = msg.data;
    if (d.online) d.lastSeen = Date.now();
    render(id);
  } else if (kind === "conn") {
    const online = msg.data.online === true;
    if (d.online && !online) d.lastSeen = Date.now();
    d.online = online;
    render(id);
  } else if (kind === "event") {
    addEvent(id, String(msg.type), msg.data, typeof msg.id === "string" ? msg.id : "");
  } else if (kind === "resp") {
    const p = pending.get(msg.data.req_id);
    if (p && p.device === id) {
      clearTimeout(p.timer);
      pending.delete(msg.data.req_id);
      p.resolve(msg.data);
    }
  }
}

const PAUSED_TEXT = "Live updates paused. Refresh the page — if it stays like this, the hub is having trouble.";
const SIGNED_OUT_TEXT = "You've been signed out. Reload the page to sign in again.";

/** The page's one live banner (the first [data-live-banner]; any others stay hidden). */
function banner() {
  const all = document.querySelectorAll("[data-live-banner]");
  for (let i = 1; i < all.length; i++) all[i].hidden = true;
  return all[0] || null;
}

function retryBusy(b, busy) {
  const btn = b && b.querySelector("[data-live-retry]");
  if (!btn) return;
  btn.disabled = busy;
  if (busy) btn.setAttribute("aria-busy", "true"); else btn.removeAttribute("aria-busy");
  btn.textContent = busy ? "Retrying…" : "Retry";
}

function setLink(next) {
  link = next;
  const b = banner();
  clearTimeout(bannerTimer);
  if (b && (next === "connected" || next === "connecting")) {
    b.hidden = true;
    retryBusy(b, false);
  } else if (b) {
    const show = () => {
      const text = b.querySelector("[data-live-banner-text]");
      if (text) text.textContent = next === "signed-out" ? SIGNED_OUT_TEXT : PAUSED_TEXT;
      const retry = b.querySelector("[data-live-retry]");
      if (retry) retry.hidden = next === "signed-out";
      retryBusy(b, false);
      b.hidden = false;
    };
    if (next === "signed-out" || !b.hidden) show(); else bannerTimer = setTimeout(show, BANNER_DELAY_MS);
  }
  if (next !== "connected") {
    for (const [cmdId, p] of pending) {
      clearTimeout(p.timer);
      p.resolve({ req_id: cmdId, ok: false, error: { code: "not_connected" } });
    }
    pending.clear();
  }
  gateAll();
}

/** How long to wait before the next attempt: 2 s doubling to 60 s (with jitter), and never before notBefore. */
function nextDelay() {
  const wait = Math.max(retryDelay * (0.8 + Math.random() * 0.4), notBefore - Date.now());
  retryDelay = Math.min(retryDelay * 2, RETRY_MAX_MS);
  return wait;
}

function down() {
  if (link === "signed-out") return;
  if (client) { const c = client; client = null; c.end(true); }
  setLink("down");
  clearTimeout(retryTimer);
  clearTimeout(refreshTimer);
  retryTimer = setTimeout(connect, nextDelay());
}

/** Reconnect now (Retry button, tab shown again, network back), unless an attempt just ran or the hub asked us to wait. */
function retrySoon(force) {
  if (link !== "down") return;
  const now = Date.now();
  if (!force && now - lastAttempt < RETRY_MIN_MS) return;
  clearTimeout(retryTimer);
  retryTimer = setTimeout(connect, Math.max(0, notBefore - now));
}

async function fetchToken() {
  const r = await fetch(TOKEN_URL, { credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" } });
  if (r.status === 401 || r.status === 403 || r.redirected) {
    const e = new Error("signed out");
    e.signedOut = true;
    throw e;
  }
  if (r.status === 429) {
    // Retry-After in seconds (or an HTTP date); at least the current backoff step either way.
    const h = r.headers.get("Retry-After") || "";
    const secs = /^\d+$/.test(h) ? Number(h) : (Date.parse(h) - Date.now()) / 1000;
    notBefore = Date.now() + Math.min(Math.max(Number.isFinite(secs) ? secs * 1000 : 0, retryDelay), 5 * RETRY_MAX_MS);
  }
  if (!r.ok) throw new Error(`token: HTTP ${r.status}`);
  return r.json();
}

/** Get a fresh token and open a new connection. The old one (if any) keeps serving until the new one is subscribed. */
async function connect() {
  const mine = ++gen;
  lastAttempt = Date.now();
  clearTimeout(retryTimer);
  clearTimeout(refreshTimer);
  let t;
  try {
    t = await fetchToken();
    mqttLib = mqttLib || (await import(MQTT_MODULE));
  } catch (e) {
    if (mine !== gen) return;
    if (e.signedOut) { setLink("signed-out"); return; }
    if (client && link === "connected") retryTimer = setTimeout(connect, nextDelay()); // a token refresh failed: keep the live connection
    else down();
    return;
  }
  if (mine !== gen) return;
  offsetMs = Number(t.server_time) * 1000 - Date.now() || 0;
  prefix = typeof t.topic_prefix === "string" && t.topic_prefix ? t.topic_prefix : prefix;
  const allowed = new Map((Array.isArray(t.devices) ? t.devices : []).map((x) => [String(x.device_id), x]));
  const ids = [...devices.keys()].filter((id) => allowed.has(id));
  for (const [id, d] of devices) d.canCommand = !!(allowed.get(id) && allowed.get(id).can_command);
  if (!ids.length) { down(); return; } // e.g. a printer added a moment ago: the next token lists it

  const c = mqttLib.connect(t.ws_url, {
    username: t.username, password: t.token, clientId: t.client_id,
    protocolVersion: 5, clean: true, reconnectPeriod: 0, connectTimeout: 10000, keepalive: 30, resubscribe: false,
    // mqtt.js would otherwise run its keepalive timer in a blob: Worker, which the CSP (rightly) blocks.
    timerVariant: "native",
  });
  let ready = false;
  c.on("message", (topic, payload) => { if (c === client || !ready) handle(topic, payload); });
  c.on("connect", () => {
    if (mine !== gen) { c.end(true); return; }
    const subs = {};
    for (const id of ids) for (const k of KINDS) subs[`${prefix}/d/${id}/${k}`] = { qos: k === "status" ? 0 : 1 };
    c.subscribe(subs, (err) => {
      if (mine !== gen) { c.end(true); return; }
      if (err) { c.end(true); down(); return; }
      const old = client;
      client = c;
      ready = true;
      if (old && old !== c) old.end(true);
      retryDelay = RETRY_MIN_MS;
      notBefore = 0;
      setLink("connected");
      // Reconnect with a new token at 80 % of its lifetime.
      refreshTimer = setTimeout(connect, Math.max(10, Number(t.expires_in) * 0.8 || 600) * 1000);
    });
  });
  let failed = false; // "error" and "close" both fire for one failure: back off once
  const lost = () => {
    if (c === client) down();
    else if (!ready && mine === gen && !failed) {
      failed = true;
      c.end(true);
      if (!client) down();
      else { clearTimeout(retryTimer); retryTimer = setTimeout(connect, nextDelay()); } // the old connection still serves
    }
  };
  c.on("close", lost);
  c.on("error", lost);
}

// ---------- go

if (devices.size) {
  gateAll();
  connect();
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") retrySoon(false); });
  window.addEventListener("online", () => retrySoon(false));
  document.addEventListener("click", (e) => {
    if (!e.target.closest("[data-live-retry]") || link !== "down") return;
    retryBusy(banner(), true);
    retrySoon(true);
  });
  // "Last seen 5 min ago" keeps counting.
  setInterval(() => {
    for (const [id, d] of devices) if (!d.online) for (const r of d.roots) r.querySelectorAll('[data-field="conn"]').forEach((f) => { f.textContent = F.connText(false, d.lastSeen); });
  }, 30000);
}
