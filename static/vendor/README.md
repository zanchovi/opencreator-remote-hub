# Vendored libraries

Unmodified copies, served by the hub itself (CSP `script-src 'self'`). No build step.

## htmx 2.0.11 (`htmx.min.js`)

- Source: `npm pack htmx.org@2.0.11`, file `dist/htmx.min.js`, unmodified.
- SHA-256: `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717`
- License: Zero-Clause BSD (see `htmx.LICENSE`).
- Loaded by `templates/base.html` with the CSP nonce. `base.html` sets
  `<meta name="htmx-config" content='{"includeIndicatorStyles":false,"allowEval":false,"allowScriptTags":false}'>`:
  - `includeIndicatorStyles: false`: htmx would otherwise inject an inline `<style>`, which
    the CSP (`style-src 'self'`) blocks. `.htmx-indicator` styles live in `css/app.css`.
  - `allowEval: false`: htmx's `Function(...)` paths (`hx-on`, `js:` values, event filters)
    are switched off, so the CSP needs no `unsafe-eval`.
  - `allowScriptTags: false`: swapped-in HTML never runs `<script>`.

## mqtt.js 5.17.0 (`mqtt.esm.js`)

- Source: `npm pack mqtt@5` (version 5.17.0), file `dist/mqtt.esm.js`, unmodified.
- SHA-256: `b37510f73e27881af8a8a6ff011b83423caf3bf2438e9daadc2122660dccfa4d`
- License: MIT (see `mqtt.LICENSE.md`).
- Used by `../js/live.js` for the browser's MQTT-over-WSS connection to the broker.

### CSP / eval check

`grep` finds no `eval(` call and no `new Function`. The bundle does contain three
dormant references that are never reached in a modern browser:

- `Function("r","regeneratorRuntime = r")` in the regenerator-runtime shim, only
  when `globalThis` is undefined.
- `Function("binder", ...)` in the `function-bind` fallback, only when
  `Function.prototype.bind` is missing.
- `"%eval%": eval` in get-intrinsic: a reference, never called.

## Updating

Repeat the `npm pack` in an empty temp directory, copy the file, and update the version and
SHA-256 here. Load the dashboard afterwards and check the browser console for CSP violations.
