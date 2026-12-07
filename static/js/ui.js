// Small progressive enhancements for every page (loaded by base.html). The pages all work without it.
//   toast(text, tone)          a message in the corner (tone: "ok" | "error" | "info"); text only, never HTML
//   <details data-menu>        closes on outside click, on Escape, and when another menu opens
//   [data-dialog-open="id"]    opens <dialog id> as a modal (a link keeps its href as the no-JS fallback)
//   [data-copy="id"]           copies the text of #id; the button is hidden until this script shows it
//   [data-code-input]          formats a pairing code as XXXX-XXXX while typing
//   time[data-format]          "relative" | "date" | "datetime": rewrites server (UTC) times in local words
//
// Confirm before doing something (uses the shared <dialog data-confirm-shared> in base.html):
//   <form method="post" data-confirm="Delete benchy.gcode? This can't be undone."
//         data-confirm-action="Delete" data-confirm-danger> ... </form>
//   data-confirm="Message"     on a <form>, on one of its submit buttons, or on a link: ask first, then go ahead.
//                              Any of these attributes may sit on the form or the button; the button's win.
//   data-confirm-action="..."  the confirm button's label (default "Confirm"); say what it does: "Remove", "Delete"
//   data-confirm-cancel="..."  the other button's label (default "Cancel")
//   data-confirm-danger        styles the confirm button as dangerous (red)
// The message is plain text. Without JavaScript the form just submits, so keep the server action safe on its own.
// Printer commands (live.js) use data-confirm-dialog="<dialog id>" instead; that is a different mechanism.

export function toast(text, tone = "info", ms) {
  const region = document.querySelector("[data-toasts]");
  if (!region) return;
  const el = document.createElement("div");
  el.className = `toast toast-${tone === "error" ? "error" : tone === "ok" ? "ok" : "info"}`;
  if (tone === "error") el.setAttribute("role", "alert");
  const p = document.createElement("p");
  p.className = "toast__text";
  p.textContent = String(text);
  const close = document.createElement("button");
  close.type = "button";
  close.className = "toast__close";
  close.setAttribute("aria-label", "Dismiss");
  close.textContent = "×";
  el.append(p, close);
  const remove = () => el.remove();
  close.addEventListener("click", remove);
  region.append(el);
  while (region.children.length > 3) region.firstElementChild.remove();
  setTimeout(remove, ms || (tone === "error" ? 10000 : 5000));
}

// ---------- menus

function closeMenus(except) {
  for (const d of document.querySelectorAll("details[data-menu][open]")) if (d !== except) d.open = false;
}

document.addEventListener("click", (e) => {
  const inMenu = e.target.closest("details[data-menu]");
  closeMenus(inMenu);
});

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const open = document.querySelector("details[data-menu][open]");
  if (open) {
    open.open = false;
    open.querySelector("summary")?.focus();
  }
});

// ---------- dialogs

document.addEventListener("click", (e) => {
  const opener = e.target.closest("[data-dialog-open]");
  if (!opener) return;
  const dlg = document.getElementById(opener.dataset.dialogOpen);
  if (!(dlg instanceof HTMLDialogElement) || typeof dlg.showModal !== "function") return; // follow the link
  e.preventDefault();
  dlg.returnValue = "";
  dlg.showModal();
});

// Tapping the backdrop closes a dialog, like Escape does.
document.addEventListener("click", (e) => {
  if (e.target instanceof HTMLDialogElement && e.target.open) {
    const r = e.target.getBoundingClientRect();
    const inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
    if (!inside) e.target.close("cancel");
  }
});

// ---------- confirm before submitting (data-confirm)

const confirmed = new WeakSet(); // forms/links already confirmed once: let the replayed submit or click through

/** data-confirm* attributes, the button's first and then its form's (a button's own attributes win). */
function confirmAttrs(...els) {
  const pick = (name) => {
    for (const el of els) if (el && el.hasAttribute(name)) return el.getAttribute(name);
    return null;
  };
  return {
    text: pick("data-confirm") || "",
    action: pick("data-confirm-action"),
    cancel: pick("data-confirm-cancel"),
    danger: pick("data-confirm-danger") !== null,
  };
}

function askConfirm({ text, action, cancel, danger }) {
  const dlg = document.querySelector("dialog[data-confirm-shared]");
  if (!(dlg instanceof HTMLDialogElement) || typeof dlg.showModal !== "function") {
    return Promise.resolve(window.confirm(text));
  }
  dlg.querySelector("[data-confirm-message]").textContent = text;
  const ok = dlg.querySelector("[data-confirm-ok]");
  ok.textContent = action || "Confirm";
  ok.classList.toggle("btn-danger", danger);
  ok.classList.toggle("btn-primary", !danger);
  dlg.querySelector("[data-confirm-cancel]").textContent = cancel || "Cancel";
  dlg.returnValue = "";
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
    dlg.showModal();
  });
}

// Capture phase on document: runs before htmx's or anyone else's submit handler on the form itself.
document.addEventListener("submit", (e) => {
  const form = e.target;
  if (!(form instanceof HTMLFormElement) || form.method === "dialog") return;
  const btn = e.submitter || null;
  if (!(btn && btn.hasAttribute("data-confirm")) && !form.hasAttribute("data-confirm")) return;
  if (form.hasAttribute("data-cmd") || (btn && btn.hasAttribute("data-cmd"))) return;
  const attrs = confirmAttrs(btn, form);
  if (confirmed.has(form)) { confirmed.delete(form); return; }
  e.preventDefault();
  e.stopPropagation();
  askConfirm(attrs).then((yes) => {
    if (!yes) return;
    confirmed.add(form);
    if (typeof form.requestSubmit === "function") form.requestSubmit(e.submitter || undefined);
    else form.submit();
  });
}, true);

document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-confirm][href]");
  if (!a || a.hasAttribute("data-dialog-open")) return;
  if (confirmed.has(a)) { confirmed.delete(a); return; }
  e.preventDefault();
  askConfirm(confirmAttrs(a)).then((yes) => { if (yes) { confirmed.add(a); a.click(); } });
});

// ---------- copy buttons

function initCopy(root = document) {
  if (!navigator.clipboard) return;
  for (const btn of root.querySelectorAll("[data-copy]")) {
    btn.hidden = false;
    if (btn.dataset.copyReady) continue;
    btn.dataset.copyReady = "1";
    const label = btn.lastChild;
    btn.addEventListener("click", async () => {
      const src = document.getElementById(btn.dataset.copy);
      if (!src) return;
      try {
        await navigator.clipboard.writeText(src.textContent.trim());
        if (label && label.nodeType === Node.TEXT_NODE) {
          label.textContent = "Copied";
          setTimeout(() => { label.textContent = "Copy"; }, 2000);
        }
      } catch {
        toast("Couldn't copy. Select the text and copy it yourself.", "error");
      }
    });
  }
}

// ---------- pairing code: uppercase, keep the alphabet, dash after four

function formatCode(raw) {
  const s = raw.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 8);
  return s.length > 4 ? `${s.slice(0, 4)}-${s.slice(4)}` : s;
}

function initCodeInputs(root = document) {
  for (const input of root.querySelectorAll("[data-code-input]")) {
    if (input.dataset.codeReady) continue;
    input.dataset.codeReady = "1";
    input.addEventListener("input", () => {
      const atEnd = input.selectionStart === input.value.length;
      const next = formatCode(input.value);
      if (next !== input.value) {
        input.value = next;
        if (atEnd) input.setSelectionRange(next.length, next.length);
      }
    });
    if (input.value) input.value = formatCode(input.value);
  }
}

// ---------- local times

function initTimes(root = document) {
  for (const t of root.querySelectorAll("time[data-format][datetime]")) localizeTime(t);
}

export function localizeTime(t) {
  const d = new Date(t.getAttribute("datetime"));
  if (Number.isNaN(d.getTime())) return;
  const fmt = t.dataset.format;
  if (!t.title) t.title = d.toLocaleString(undefined, { dateStyle: "full", timeStyle: "short" });
  if (fmt === "date") t.textContent = d.toLocaleDateString(undefined, { dateStyle: "medium" });
  else if (fmt === "datetime") t.textContent = d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  else if (fmt === "relative") t.textContent = relative(d.getTime());
}

export function relative(ms) {
  const s = (Date.now() - ms) / 1000;
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function init(root = document) {
  initCopy(root);
  initCodeInputs(root);
  initTimes(root);
}

init();
setInterval(() => initTimes(), 30000);
// Content swapped in by htmx gets the same treatment.
document.addEventListener("htmx:afterSettle", (e) => init(e.target));
