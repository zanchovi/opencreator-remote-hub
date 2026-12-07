// Files page: upload straight to storage through a pre-signed PUT (PROTOCOL.md 6.1).
// Flow: hash (crypto.subtle) -> POST /api/v1/files -> XHR PUT with progress -> POST .../complete -> refresh list.
// Every string shown to the user goes through textContent.

const ALLOWED_EXT = [".gcode", ".gco", ".g", ".3mf"];

const csrfToken = () => document.querySelector('meta[name="csrf-token"]')?.content || "";

const NETWORK_ERROR = "Upload failed — check your connection and try again. Large files can take a while on slow networks.";

class UploadError extends Error {}

function hasAllowedExt(name) {
  const lower = name.toLowerCase();
  return ALLOWED_EXT.some((ext) => lower.endsWith(ext));
}

function formatMB(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// A sliced 3MF carries its plate G-code as Metadata/plate_N.gcode. Zip file names are stored as plain text in the
// central directory at the end of the file, so reading the tail is enough to tell a sliced print from a model or
// project 3MF (which the printer can't print). Returns false only when we're sure it isn't sliced.
async function looksSliced3mf(file) {
  const tail = file.slice(Math.max(0, file.size - 1024 * 1024));
  const text = new TextDecoder("latin1").decode(await tail.arrayBuffer());
  return /Metadata\/[A-Za-z0-9_.\/-]{1,200}\.gcode/i.test(text);
}

async function sha256Hex(file) {
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function postJSON(url, body) {
  let resp;
  try {
    resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new UploadError(NETWORK_ERROR);
  }
  let data = null;
  try {
    data = await resp.json();
  } catch {
    // not JSON (e.g. a CSRF failure page)
  }
  if (!resp.ok) {
    const err = data && data.error;
    throw new UploadError(messageFor(resp.status, err && err.code, err && err.message));
  }
  return data;
}

function messageFor(status, code, message) {
  switch (code) {
    case "too_large":
      return "This file is too large.";
    case "bad_filename":
      return "This file type isn't supported. Upload a .gcode, .gco, .g or .3mf file with a plain name (letters, digits, spaces, '.', '_' and '-').";
    case "size_mismatch":
      return "The upload didn't arrive complete (size mismatch). Try again.";
    case "not_uploaded":
      return "The upload didn't reach storage. Try again.";
    case "rate_limited":
      return "Too many uploads in the last minute. Wait a moment and try again.";
    case "quota":
      return message || "This workspace is out of space. Delete files you no longer need.";
    case "too_many_pending":
      return "Too many uploads are in progress for this workspace. Wait for them to finish, or delete the incomplete ones.";
    case "daily_limit":
      return "Daily upload limit reached. Try again tomorrow.";
    case "unauthorized":
      return "Your session has ended. Sign in again.";
    default:
      if (status === 403) return "The page is out of date. Reload it and try again.";
      return message ? `Upload failed: ${message}` : `Upload failed (HTTP ${status}).`;
  }
}

function putWithProgress(upload, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(upload.method || "PUT", upload.url);
    for (const [name, value] of Object.entries(upload.headers || {})) xhr.setRequestHeader(name, value);
    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable) onProgress(e.loaded / e.total);
    });
    xhr.addEventListener("load", () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve();
      else if (xhr.status === 413) reject(new UploadError("Storage refused the file: it's larger than declared."));
      else if (xhr.status === 403 || xhr.status === 404) reject(new UploadError("The upload link expired or was refused. Try again."));
      else reject(new UploadError(`Storage rejected the upload (HTTP ${xhr.status}). Try again.`));
    });
    xhr.addEventListener("error", () => reject(new UploadError(NETWORK_ERROR)));
    xhr.addEventListener("abort", () => reject(new UploadError("Upload cancelled.")));
    xhr.send(file);
  });
}

function setupUpload(root) {
  const input = root.querySelector('input[type="file"]');
  const dropzone = root.querySelector("[data-dropzone]");
  const progress = root.querySelector("[data-upload-progress]");
  const status = root.querySelector("[data-upload-status]");
  const apiUrl = root.dataset.apiUrl;
  const workspaceId = root.dataset.workspaceId;
  const maxBytes = Number(root.dataset.maxBytes);
  const maxMB = root.dataset.maxMb;
  let busy = false;

  const say = (text, kind) => {
    status.textContent = text;
    status.classList.toggle("notice", kind === "error");
    status.classList.toggle("notice-error", kind === "error");
  };

  async function handle(file) {
    if (busy || !file) return;
    if (!hasAllowedExt(file.name)) {
      say(`"${file.name}" isn't a supported file type. Upload a .gcode, .gco, .g or .3mf file.`, "error");
      return;
    }
    if (file.size === 0) {
      say(`"${file.name}" is empty.`, "error");
      return;
    }
    if (file.size > maxBytes) {
      say(`"${file.name}" is too large (${formatMB(file.size)}). The limit is ${maxMB} MB.`, "error");
      return;
    }
    if (file.name.toLowerCase().endsWith(".3mf") && !(await looksSliced3mf(file))) {
      say(`"${file.name}" isn't sliced, so it has no G-code to print. In your slicer, slice it and export the ` +
          "sliced file (OrcaSlicer/Bambu Studio: File > Export > Export plate sliced file, a .gcode.3mf), then upload that.",
          "error");
      return;
    }
    busy = true;
    root.setAttribute("aria-busy", "true");
    progress.value = 0;
    progress.hidden = true;
    try {
      say(`Preparing… ${file.name}`);
      const sha256 = await sha256Hex(file);
      const created = await postJSON(apiUrl, {
        workspace_id: workspaceId,
        filename: file.name,
        size: file.size,
        sha256,
      });
      say(`Uploading ${file.name}…`);
      progress.hidden = false;
      await putWithProgress(created.upload, file, (fraction) => {
        progress.value = Math.round(fraction * 100);
      });
      say(`Finishing ${file.name}…`);
      await postJSON(`${apiUrl}/${encodeURIComponent(created.file_id)}/complete`);
      progress.value = 100;
      say(`Uploaded ${file.name}.`);
      refreshList();
    } catch (err) {
      say(err instanceof UploadError ? err.message : "Something went wrong preparing the file. Try again.", "error");
      refreshList(); // a failed upload may have left a pending row
    } finally {
      busy = false;
      root.removeAttribute("aria-busy");
      progress.hidden = true;
      input.value = "";
    }
  }

  input.addEventListener("change", () => handle(input.files[0]));
  for (const type of ["dragenter", "dragover"]) {
    dropzone.addEventListener(type, (e) => {
      e.preventDefault();
      dropzone.classList.add("is-dragover");
    });
  }
  for (const type of ["dragleave", "drop"]) {
    dropzone.addEventListener(type, () => dropzone.classList.remove("is-dragover"));
  }
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    const files = e.dataTransfer && e.dataTransfer.files;
    if (files && files.length > 1) say("Drop one file at a time.", "error");
    else if (files && files.length === 1) handle(files[0]);
  });
}

function refreshList() {
  // _table.html listens for this event (hx-trigger="files-changed from:body"); without HTMX, reload.
  if (window.htmx) document.body.dispatchEvent(new CustomEvent("files-changed"));
  else window.location.reload();
}

const root = document.querySelector("[data-upload]");
if (root) setupUpload(root);
