// Display values for printer status. Mirrors apps/dashboard/status.py: keep the words, tones and number
// formats identical, so a card doesn't change wording when the first live message arrives.
// Everything here returns plain strings; callers put them on the page with textContent only.

const STATES = {
  standby: ["Idle", "ok"],
  printing: ["Printing", "info"],
  paused: ["Paused", "warn"],
  complete: ["Idle", "ok"],
  cancelled: ["Idle", "ok"],
  error: ["Error", "danger"],
  offline_klippy: ["Printer software not running", "danger"],
};
export const TONES = ["ok", "warn", "danger", "info", "muted"];
export const IDLE = new Set(["standby", "complete", "cancelled"]);
export const ACTIVE = new Set(["printing", "paused"]);
const JOB_STATES = new Set(["printing", "paused", "complete", "cancelled", "error"]);
const JOB_CAPTIONS = {
  complete: "Last print · finished",
  cancelled: "Last print · cancelled",
  error: "Last print · stopped by an error",
};

const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v, limit = 200) => (typeof v === "string" ? v.slice(0, limit) : "");
const obj = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : null);

export function stateOf(status, online) {
  if (!online) return ["Offline", "muted"];
  if (!status) return ["No status yet", "muted"];
  return STATES[status.state] || [str(status.state, 40) || "Unknown", "muted"];
}

export function duration(seconds) {
  const s0 = num(seconds);
  if (s0 === null || s0 < 0) return "";
  const s = Math.round(s0);
  const mins = Math.floor(s / 60);
  const h = Math.floor(mins / 60), m = mins % 60;
  if (h) return m ? `${h} h ${m} min` : `${h} h`;
  if (m) return `${m} min`;
  return "under a minute";
}

export function temp(v) {
  const n = num(v);
  return n === null ? "–" : `${Math.round(n)}°`;
}

export function tempText(t) {
  if (!obj(t)) return "–";
  const actual = temp(t.actual);
  if (!("target" in t)) return actual;
  const target = num(t.target);
  return target ? `${actual} / ${temp(target)}` : `${actual} · off`;
}

export function heaterLabel(key) {
  if (key === "extruder") return "Nozzle";
  const m = /^extruder(\d+)$/.exec(key);
  if (m) return `Nozzle ${Number(m[1]) + 1}`;
  if (key === "heater_bed") return "Bed";
  const name = key.includes(" ") ? key.slice(key.indexOf(" ") + 1) : key;
  const t = name.replaceAll("_", " ").trim();
  return t ? t[0].toUpperCase() + t.slice(1).toLowerCase() : key;
}

const HEATER_RE = /^(extruder\d*|heater_bed|heater_generic .+|temperature_sensor .+)$/;
const rank = (k) => (k.startsWith("extruder") ? 0 : k === "heater_bed" ? 1 : k.startsWith("heater_generic ") ? 2 : 3);

export function heaters(status) {
  const temps = obj(status && status.temps);
  if (!temps) return [];
  return Object.keys(temps)
    .filter((k) => HEATER_RE.test(k))
    .sort((a, b) => rank(a) - rank(b) || (a < b ? -1 : a > b ? 1 : 0))
    .map((key) => {
      const t = obj(temps[key]) || {};
      return { key, label: heaterLabel(key), text: tempText(t), settable: "target" in t };
    });
}

export const basename = (p) => (typeof p === "string" ? p.split("/").pop() : "");

export function ago(ms, now = Date.now()) {
  if (!ms) return "";
  const s = (now - ms) / 1000;
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  const d = Math.round(s / 86400);
  return d === 1 ? "1 day ago" : `${d} days ago`;
}

export function connText(online, lastSeenMs) {
  if (online) return "Online";
  return lastSeenMs ? `Last seen ${ago(lastSeenMs)}` : "Not connected yet";
}

export function bytes(n) {
  if (num(n) === null) return "";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${i === 0 ? n : n.toFixed(n < 10 ? 1 : 0)} ${u[i]}`;
}

export function dateTime(t) {
  const n = num(t);
  if (n === null) return "";
  const d = new Date(n > 1e12 ? n : n * 1000);
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

/** Everything a card or the printer page shows, from the latest status and connection state. */
export function summarize(status, online, lastSeenMs) {
  const s = obj(status);
  const state = s && typeof s.state === "string" ? s.state : "";
  const [label, tone] = stateOf(s, online);
  const job = s && obj(s.job);
  const progress = job ? num(job.progress) : null;
  const pct = progress === null ? 0 : Math.max(0, Math.min(100, Math.round(progress * 100)));
  const layer = job && obj(job.layer);
  const lc = layer ? num(layer.current) : null, lt = layer ? num(layer.total) : null;
  const q = (s && obj(s.queue)) || {};
  const list = Array.isArray(q.jobs) ? q.jobs.slice(0, 50) : [];
  const temps = heaters(s);
  const byKey = Object.fromEntries(temps.map((h) => [h.key, h]));
  return {
    online,
    state,
    label,
    tone: TONES.includes(tone) ? tone : "muted",
    hasStatus: !!s,
    hasJob: !!job && JOB_STATES.has(state),
    active: !!online && ACTIVE.has(state),
    jobCaption: job ? JOB_CAPTIONS[state] || "" : "",
    filename: job ? basename(job.filename) : "",
    path: job ? str(job.filename, 255) : "",
    progress: pct,
    eta: job && ACTIVE.has(state) ? duration(job.eta_s) : "",
    elapsed: job ? duration(job.print_duration_s) : "",
    layer: lc !== null && lt ? `${Math.trunc(lc)} / ${Math.trunc(lt)}` : "",
    message: s ? str(s.message) : "",
    heaters: temps,
    byKey,
    queueState: str(q.state, 20),
    queueJobs: list.filter(obj).map((j) => ({ jobId: str(j.job_id, 64), path: str(j.filename, 255), name: basename(j.filename) })),
    conn: connText(online, lastSeenMs),
  };
}

// ---------- the printer's answers, in people's words (PROTOCOL.md 5, 5.1, 5.2)

const CMD_ERRORS = {
  stale: "The printer ignored that because it arrived late. Check that the printer's date and time are right, then try again.",
  duplicate: "The printer already got this command.",
  bad_request: "The printer didn't accept that request.",
  disabled: "That's turned off on this printer. An owner can turn it on in remote.conf.",
  busy: "The printer can't do that right now.",
  not_found: "The printer couldn't find that file. It may have been deleted.",
  unsupported: "This printer's remote plugin doesn't support that yet. Updating the plugin should fix it.",
  moonraker: "The printer's software reported a problem.",
  internal: "Something went wrong on the printer. Try again; if it keeps happening, restart the printer.",
  rate_limited: "Too many commands at once. Wait a moment, then try again.",
  timeout: "The printer didn't answer. It may be offline or restarting.",
  not_connected: "Not connected to the printer right now. Wait for live updates to come back, then try again.",
  // job.download results (download.finished events)
  expired: "The download link expired before the printer finished. Send the file again.",
  bad_response: "The printer couldn't download the file from the hub.",
  blocked_destination: "The printer refused the download address. An owner can allow it with download_allow_hosts in remote.conf.",
  too_large: "The file is larger than this printer accepts (max_download_mb in remote.conf).",
  checksum: "The file arrived damaged. Send it again.",
  unsafe_gcode: "The printer's safety check rejected this file.",
  quota: "The printer's storage for remote files is full.",
  no_space: "The printer is out of storage space.",
};
// Codes where the printer's own message adds something useful ("door open", Moonraker's error text).
const WITH_DETAIL = new Set(["busy", "moonraker", "bad_request", "unsafe_gcode"]);
const PER_COMMAND = {
  "temp.set": { bad_request: "The printer refused that temperature. It may be over the limit set in remote.conf." },
};

/** {code, message} from a resp or event -> a sentence. The message is untrusted text: render with textContent. */
export function errorText(err, cmdType = "") {
  const e = obj(err) || {};
  const code = str(e.code, 40);
  const detail = str(e.message, 160).trim();
  const base = (PER_COMMAND[cmdType] && PER_COMMAND[cmdType][code]) || CMD_ERRORS[code];
  if (!base) return detail ? `The printer couldn't do that: ${detail}` : "The printer couldn't do that. Try again.";
  return detail && WITH_DETAIL.has(code) ? `${base.replace(/\.$/, "")} (${detail}).` : base;
}

/** Success words for a command, or "" to stay quiet. */
export function okText(type, data, label) {
  switch (type) {
    case "print.pause": return "Pausing the print.";
    case "print.resume": return "Resuming the print.";
    case "print.cancel": return "Print cancelled.";
    case "estop": return "Emergency stop sent. Restart the firmware in Mainsail or Fluidd before printing again.";
    case "print.start": return `Starting ${basename(data.filename)}.`;
    case "queue.add": return "Added to the printer's queue.";
    case "queue.remove": return "Removed from the queue.";
    case "queue.start": return "Queue started.";
    case "temp.set": {
      const name = label || heaterLabel(String(data.heater || ""));
      return Number(data.target) > 0 ? `${name} set to ${Math.round(Number(data.target))} °C.` : `${name} turned off.`;
    }
    default: return "";
  }
}

/** One line for the activity list: {text, tone}. */
export function eventLine(type, data) {
  const d = obj(data) || {};
  const f = basename(d.filename);
  switch (type) {
    case "print.started": return { text: `Started printing ${f}`, tone: "info", badge: "Started" };
    case "print.finished": {
      const r = d.result;
      if (r === "complete") return { text: `Finished ${f}`, tone: "ok", badge: "Finished" };
      if (r === "cancelled") return { text: `Cancelled ${f}`, tone: "muted", badge: "Cancelled" };
      const msg = str(d.message, 120);
      return { text: `${f} failed${msg ? `: ${msg}` : ""}`, tone: "danger", badge: "Failed" };
    }
    case "download.finished":
      return d.ok
        ? { text: `Received ${f}`, tone: "ok", badge: "Received" }
        : { text: `Couldn't receive ${f}. ${errorText(d.error)}`, tone: "danger", badge: "Failed" };
    case "klippy.state": {
      const k = str(d.klippy, 20);
      return k === "ready"
        ? { text: "Printer software is ready", tone: "ok", badge: "Ready" }
        : { text: `Printer software: ${k || "unknown"}`, tone: k === "shutdown" || k === "error" ? "danger" : "muted", badge: "Firmware" };
    }
    default: return null;
  }
}
