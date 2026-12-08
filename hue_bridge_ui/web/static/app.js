/* Hue Bridge UI client (DESIGN.md "Components"). One static file, CSP script-src 'self'.
 *
 * Every control posts to /api/write/* with the per-process CSRF token (X-Hue-Bridge-UI-CSRF) through
 * DirectControl -> BridgeWriter. The click only marks the control "pending"; the tile re-lights
 * from /api/events: light state as the cache has it after the BRIDGE's own SSE event. A bridge
 * outside writable_bridges (data-ro) answers inline, before anything is sent.
 * Nothing bridge-supplied is ever written as HTML: textContent only.
 */
(() => {
  "use strict";
  const RO_WORDS = "Hue Bridge UI is set to read-only for this bridge, so nothing was sent.";  // byte-identical to RO_TEXT in hue_bridge_ui/web/app.py (a test compares them)
  const DEMO_TEXT = "Demo house: nothing is changed. Pair a bridge to control lights.";  // byte-identical to DEMO_TEXT in app.py
  const RO_TEXT = document.body.dataset.demo ? DEMO_TEXT : RO_WORDS;  // what a refused control answers
  const PENDING_MS = 8000;
  const FX_LOCK = "An effect is driving this light. Stop the effect first (Effects · Running); nothing was sent.";
  const L = new Map(); // "BID/ID" -> {on, bri, rgb:[r,g,b]}
  let csrf = null;
  // the path prefix the app is served under (add-on mode: Home Assistant's `/api/hassio_ingress/<token>`, else "");
  // every URL this file builds is prefixed with it
  const BASE = document.body.dataset.base || "";

  // ------------------------------------------------------------------ colour (same maths as hue_bridge_ui/web/colour.py)
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const hex = c => c.map(v => v.toString(16).padStart(2, "0")).join("");
  const unhex = h => [0, 2, 4].map(i => parseInt(h.slice(i, i + 2), 16));
  const css = (c, a = 1) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  const mixc = (a, b, t) => a.map((v, i) => Math.round(v + (b[i] - v) * t));
  function gamma(c) { return c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(c, 1 / 2.4) - 0.055; }
  function xyToRgb(x, y) {
    if (y <= 0) return [255, 196, 140];
    const z = 1 - x - y, Y = 1, X = (Y / y) * x, Z = (Y / y) * z;
    let r = X * 1.656492 - Y * 0.354851 - Z * 0.255038, g = -X * 0.707196 + Y * 1.655397 + Z * 0.036152,
      b = X * 0.051713 - Y * 0.121364 + Z * 1.011530;
    r = Math.max(0, r); g = Math.max(0, g); b = Math.max(0, b);
    const m = Math.max(r, g, b) || 1;
    return [r, g, b].map(c => Math.floor(clamp(gamma(c / m), 0, 1) * 255 + 0.5));
  }
  function ctToRgb(ct) {
    const k = clamp(1e6 / ct, 1700, 6500) / 100; let r, g, b;
    if (k <= 66) { r = 255; g = 99.4708025861 * Math.log(k) - 161.1195681661; b = k <= 19 ? 0 : 138.5177312231 * Math.log(k - 10) - 305.0447927307; }
    else { r = 329.698727446 * Math.pow(k - 60, -0.1332047592); g = 288.1221695283 * Math.pow(k - 60, -0.0755148492); b = 255; }
    return [r, g, b].map(v => Math.floor(clamp(v, 0, 255) + 0.5));
  }
  function hueToXy(h) {
    h = ((h % 360) + 360) % 360;
    const c = 1, x = c * (1 - Math.abs(((h / 60) % 2) - 1)); let r, g, b;
    if (h < 60) [r, g, b] = [c, x, 0]; else if (h < 120) [r, g, b] = [x, c, 0]; else if (h < 180) [r, g, b] = [0, c, x];
    else if (h < 240) [r, g, b] = [0, x, c]; else if (h < 300) [r, g, b] = [x, 0, c]; else [r, g, b] = [c, 0, x];
    const lin = u => u <= 0.04045 ? u / 12.92 : Math.pow((u + 0.055) / 1.055, 2.4);
    r = lin(r); g = lin(g); b = lin(b);
    const X = r * 0.664511 + g * 0.154324 + b * 0.162028, Y = r * 0.283881 + g * 0.668433 + b * 0.047685,
      Z = r * 0.000088 + g * 0.072310 + b * 0.986039, S = X + Y + Z || 1;
    return [+(X / S).toFixed(4), +(Y / S).toFixed(4)];
  }
  function hueOf(c) {
    const [r, g, b] = c, mx = Math.max(r, g, b), mn = Math.min(r, g, b); if (mx === mn) return 40; let h;
    if (mx === r) h = (60 * ((g - b) / (mx - mn)) + 360) % 360; else if (mx === g) h = 60 * ((b - r) / (mx - mn)) + 120; else h = 60 * ((r - g) / (mx - mn)) + 240;
    return Math.round(h) % 360;
  }
  function hueName(c) {
    if (Math.max(...c) === Math.min(...c)) return "red";
    return hueWord(hueOf(c));
  }
  function hueWord(h) { // the colour word for a hue in degrees (also what the colour bar's label shows while held)
    for (const [lim, n] of [[20, "red"], [45, "amber"], [70, "gold"], [160, "green"], [200, "teal"], [260, "blue"], [300, "violet"], [340, "magenta"]]) if (h < lim) return n;
    return "red";
  }
  function colourWords(s) { // mirrors hue_bridge_ui.web.colour.describe for one light
    const white = Math.max(...s.rgb) - Math.min(...s.rgb) < 90;
    if (s.mode === "ct" || white) return s.ct ? `${kelvin(s.ct)} K ${s.ct > 300 ? "warm" : s.ct > 220 ? "neutral" : "cool"}` : "white";
    return hueName(s.rgb);
  }
  const pct = bri => Math.max(1, Math.floor(bri / 254 * 100 + 0.5));
  const briOf = p => clamp(Math.round(p * 254 / 100), 1, 254);
  const kelvin = ct => Math.round(1e6 / ct / 50) * 50;
  // THE white-bar mapping (same formula as hue_bridge_ui.web.model.ct_knob): warm (high mired) left
  const ctPos = (ct, lo, hi) => hi > lo ? clamp(Math.round((hi - ct) / (hi - lo) * 100), 0, 100) : 0;
  // the range input is mirrored: value = lo + hi - ct, and the ct sent is lo + hi - value
  const ctMirror = (v, lo, hi) => lo + hi - clamp(v, lo, hi);
  function groupColour(keys) {
    const on = keys.map(k => L.get(k)).filter(s => s && s.on);
    if (!on.length) return { rgb: [42, 44, 51], lum: 0, n: 0, bri: 254 };
    let acc = [0, 0, 0], w = 0, bs = 0;
    on.forEach(s => { const b = s.bri / 254; acc = acc.map((v, i) => v + s.rgb[i] * b); w += b; bs += s.bri; });
    return { rgb: acc.map(v => Math.floor(v / w + 0.5)), lum: w / on.length, n: on.length, bri: Math.round(bs / on.length) };
  }
  function glowCss(c, lum) { // mirrors paint_css g-<hex>-<L>
    const night = [8, 9, 14], d = clamp(Math.floor(lum * 9 + 0.5), 1, 9) / 9, a = 0.7 + d * 0.3, base = mixc(c, night, 0.88);
    return `radial-gradient(circle at 28% 22%,${css(mixc(c, [255, 255, 255], 0.25), a)} 0,${css(c, a * 0.85)} 18%,` +
      `${css(mixc(c, night, 0.45), 0.75)} 34%,rgba(8,9,14,0) 62%),radial-gradient(circle at 82% 78%,${css(c, 0.3 + 0.3 * d)} 0,transparent 42%),` +
      `rgb(${base[0]},${base[1]},${base[2]})`;
  }

  // ------------------------------------------------------------------ live state -> DOM
  const keysOf = el => (el.dataset.ls || "").split(" ").filter(Boolean).map(t => t.split(":")[0]);
  function seed() {
    document.querySelectorAll("[data-ls]").forEach(el => {
      for (const t of el.dataset.ls.split(" ")) {
        const [k, on, bri, h] = t.split(":");
        if (k && !L.has(k)) L.set(k, { on: on === "1", bri: +bri || 254, rgb: unhex(h || "ffc48c") });
      }
    });
  }
  function paint(el) {
    const keys = keysOf(el), gc = groupColour(keys), lit = gc.n > 0, p = pct(gc.bri);
    el.style.setProperty("--g", "#" + hex(gc.rgb));
    if (el.matches(".tile,.fav,.drow")) el.classList.toggle("dark", !lit);
    if (el.matches(".light")) el.classList.toggle("off", !lit);
    const glow = el.querySelector(":scope .glow");
    if (glow) { glow.style.background = lit ? glowCss(gc.rgb, gc.lum) : ""; glow.classList.toggle("g-off", !lit); }
    const orb = el.querySelector(".orb");
    if (orb) { orb.classList.toggle("on", lit); orb.style.setProperty("--g", "#" + hex(gc.rgb)); orb.setAttribute("aria-pressed", lit ? "true" : "false"); }
    const lum = el.querySelector(".lum");
    if (lum) {
      lum.classList.toggle("off", !lit); lum.style.setProperty("--g", "#" + hex(gc.rgb));
      const r = lum.querySelector("input"), drag = lum.classList.contains("drag"); // a finger on the bar wins over a frame
      const fill = lum.querySelector(".fill"); if (fill && !drag) fill.style.width = (lit ? p : 0) + "%";
      const lab = lum.querySelector("[data-f=pct]"); if (lab && !drag) lab.textContent = lit ? p + "%" : "off";
      if (r && !drag && !r.matches(":active") && !el.classList.contains("pending")) r.value = p;
    }
    if (keys.length === 1) { // one light: its words and knobs follow the bridge too (never stale after a relight)
      const s = L.get(keys[0]);
      const words = el.querySelector(":scope [data-f=words]");
      if (words && s) words.textContent = !s.on ? "Off" : `On · ${pct(s.bri)}% · ${colourWords(s)}`;
      const gw = el.querySelector(":scope [data-f=gwords]"); if (gw && s) gw.textContent = s.on ? ` · ${colourWords(s)}` : "";
      const hb = el.querySelector(".ctbar.hue"), hdrag = !!hb && hb.classList.contains("drag");
      const hk = hb && hb.querySelector(".k"); if (hk && !hdrag && s && s.mode === "xy") hk.style.left = Math.round(hueOf(s.rgb) / 360 * 100) + "%";
      const hv = el.querySelector("[data-f=huev]"); if (hv && !hdrag && s && s.mode === "xy") hv.textContent = colourWords(s);
      const cd = el.querySelector(".cdot"); if (cd && !hdrag) cd.style.background = ""; // back to the bridge's colour (--g)
      const cb = el.querySelector(".ctbar:not(.hue)");
      if (cb && s && s.ct && !cb.classList.contains("drag")) {
        const lo = +cb.dataset.ctmin || 153, hi = +cb.dataset.ctmax || 500;
        const ck = cb.querySelector(".k"); if (ck) ck.style.left = ctPos(s.ct, lo, hi) + "%";
        const ci = cb.querySelector("input"); if (ci && !ci.matches(":active") && !el.classList.contains("pending")) ci.value = ctMirror(s.ct, lo, hi);
      }
      const cv = el.querySelector("[data-f=ctv]"); if (cv && s && s.ct && !(cb && cb.classList.contains("drag"))) cv.textContent = kelvin(s.ct) + " K";
    }
    const cnt = el.querySelector("[data-f=count]");
    if (cnt) {
      cnt.textContent = "";
      const b = document.createElement("b"); b.textContent = String(gc.n); cnt.appendChild(b);
      cnt.appendChild(document.createTextNode(el.matches(".hero") ? ` of ${keys.length} lights on` : `/${keys.length} on`));
      if (lit) cnt.appendChild(document.createTextNode(` · ${p}%`));
    }
  }
  function onFrames(frames) {
    const touched = new Set();
    for (const f of frames) { L.set(f.k, { on: !!f.on, bri: f.bri, rgb: unhex(f.rgb), mode: f.mode, ct: f.ct }); touched.add(f.k); }
    // a change to a light of a "Now" scene clears the mark (it is not re-proven here); a recall's own frames
    // arrive within NOW_GRACE_MS of the mark and keep it
    document.querySelectorAll(".now").forEach(c => {
      const sk = c.dataset.sk || (c.querySelector("[data-sk]") || { dataset: {} }).dataset.sk || "";
      if (!sk.split(" ").some(k => touched.has(k)) || Date.now() - (+c.dataset.nowAt || 0) < NOW_GRACE_MS) return;
      c.classList.remove("now"); c.removeAttribute("aria-current"); c.querySelectorAll("[aria-current]").forEach(x => x.removeAttribute("aria-current"));
    });
    document.querySelectorAll("[data-ls]").forEach(el => {
      if (!keysOf(el).some(k => touched.has(k))) return;
      paint(el);
      if (el.classList.contains("pending")) { el.classList.remove("pending"); el.dataset.relit = frames[0].ev || "1"; note(el, ""); }
    });
  }
  function listen() {
    if (!document.body.dataset.events || !document.querySelector("[data-ls]")) return; // offline: no stream
    let es;
    try { es = new EventSource(BASE + "/api/events"); } catch (e) { return; }
    es.addEventListener("lights", ev => { try { onFrames(JSON.parse(ev.data)); } catch (e) { /* a bad frame is dropped */ } });
    es.onerror = () => { document.body.classList.add("sse-down"); };
    es.onopen = () => { document.body.classList.remove("sse-down"); };
  }

  // ------------------------------------------------------------------ writes
  async function token() {
    if (csrf) return csrf;
    const r = await fetch(BASE + "/api/csrf", { credentials: "same-origin" });
    if (!r.ok) throw new Error("no write routes on this server");
    csrf = (await r.json()).csrf;
    return csrf;
  }
  async function post(path, body) {
    const t = await token();
    const r = await fetch(BASE + path, { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Hue-Bridge-UI-CSRF": t }, body: JSON.stringify(body || {}) });
    let j = null; try { j = await r.json(); } catch (e) { j = null; }
    if (!r.ok) { const err = new Error((j && (j.reason || j.detail)) || `HTTP ${r.status}`); err.info = j; err.status = r.status; throw err; }
    if (j) fxCount(j.fx_n);
    return j;
  }
  function holder(ctl) { return ctl.closest("[data-ls]") || ctl.closest("form,.scard,.tile,.panel") || document.body; }
  // a recall the bridge accepted moves the "Now" mark to that card (and chip) within its grid / chip row
  const NOW_GRACE_MS = 4000;
  function nowMark(ctl) {
    const card = ctl.closest(".scard") || ctl, list = card.parentElement;
    if (!list) return;
    list.querySelectorAll(":scope > .now").forEach(c => { c.classList.remove("now"); c.querySelectorAll("[aria-current]").forEach(x => x.removeAttribute("aria-current")); });
    card.classList.add("now"); card.dataset.nowAt = String(Date.now());
    if (card !== ctl) ctl.setAttribute("aria-current", "true");
  }
  function note(scope, text, kind) {
    const sec = scope.closest && scope.closest(".section,.sb");  // a scene card answers under its grid
    const n = scope.querySelector(":scope .wnote") || scope.querySelector(".wnote") || (sec && sec.querySelector(":scope > .wnote"))
      || document.querySelector("#sceneform .wnote");
    if (!n) { if (text) toast(text); return null; }
    n.textContent = text; n.hidden = !text; n.className = "wnote" + (kind ? " " + kind : "");
    return n;
  }
  // the result in place plus a link to where it lives (no page moves on a timer after an action)
  function linkNote(scope, text, kind, href, label) {
    const n = note(scope, text, kind); if (!n) return;
    const a = document.createElement("a"); a.className = "wlink"; a.href = href; a.textContent = label;
    n.appendChild(document.createTextNode(" ")); n.appendChild(a);
  }
  function why(e) {
    const i = e.info || {};
    if (i.reason === "bridge_not_writable" || i.reason === "allowlist_empty") return RO_TEXT;
    if (i.code === "HOST_OP_ACTIVE") return FX_LOCK;  // the writer's refusal (build 2), same words as the page lock
    if (i.code === "OWNERSHIP") return `Refused: not Hue Bridge UI's to change (${i.reason}). Nothing was sent.`;
    if (i.code === "BRIDGE") return `The bridge rejected it (${i.reason}). A partial receipt was kept.`;
    return `Not sent: ${e.message}`;
  }
  let toastT = 0;
  function toast(msg, undo, label) {
    const t = document.getElementById("toast"); if (!t) return;
    t.querySelector(".msg").textContent = msg;
    const u = t.querySelector(".undo");
    u.textContent = label || "Undo";
    u.hidden = !undo; u.onclick = undo ? () => { t.hidden = true; undo(); } : null;
    t.hidden = false; clearTimeout(toastT); toastT = setTimeout(() => { t.hidden = true; }, undo ? 9000 : 3500);
  }
  function undoer(rec, label, after) {
    return async () => {
      try { await post(`/api/write/revert/${rec.bridge_id}/${rec.receipt_id}`); if (after) after(); toast(`Undone: ${label}`); }
      catch (e) { toast(`Undo refused: ${(e.info && e.info.reason) || e.message}`); }
    };
  }
  function record(rec, label) {
    (window.__hue_bridge_ui && window.__hue_bridge_ui.receipts || []).push({ id: rec.receipt_id, bridge: rec.bridge_id, label, ops: rec.ops.map(o => o.addr + " " + o.outcome) });
  }
  function done(rec, label) {
    record(rec, label);
    toast(label, undoer(rec, label));
  }

  function pathFor(ctl) {
    const { k, b, id } = ctl.dataset;
    return k === "group" ? `/api/write/group/${b}/${id}` : `/api/write/light/${b}/${id}`;
  }
  async function write(ctl, body, label, optimistic) {
    const scope = holder(ctl);
    if (ctl.dataset.ro) {  // a refused slider goes back to where it was before the drag; nothing else repaints
      if (ctl.dataset.was !== undefined) ctl.value = ctl.dataset.was;
      note(scope, RO_TEXT, "ro"); scope.classList.add("refused"); return;
    }
    if (ctl.dataset.lock) { note(scope, FX_LOCK, "ro"); scope.classList.add("refused"); paint(scope); return; }
    scope.classList.remove("refused");
    if (optimistic) optimistic();
    scope.classList.add("pending"); note(scope, "Sent · waiting for the bridge…", "wait");
    const started = Date.now();
    try {
      const j = await post(pathFor(ctl), body);
      done(j.receipt, label);
      setTimeout(() => { if (scope.classList.contains("pending") && Date.now() - started >= PENDING_MS) { scope.classList.remove("pending"); note(scope, "The bridge took it (receipt kept) but reported no change for this tile.", "wait"); } }, PENDING_MS);
    } catch (e) { scope.classList.remove("pending"); paint(scope); note(scope, why(e), "bad"); }
  }

  // a room's light row: the chevron opens its drawer (white, colour, the light's page), one drawer open per list
  function drawer(row, open) {
    const b = row.querySelector(":scope > button[data-more]"), d = row.querySelector(":scope > .drawer");
    if (!b || !d) return;
    row.classList.toggle("open", open); d.hidden = !open;
    b.setAttribute("aria-expanded", String(open)); b.setAttribute("aria-label", `More for ${b.dataset.name}, ${open ? "open" : "closed"}`);
  }
  document.addEventListener("click", ev => {
    const b = ev.target.closest && ev.target.closest("button[data-more]"); if (!b) return;
    const row = b.closest(".light"), open = b.getAttribute("aria-expanded") !== "true";
    if (open && row.parentElement) row.parentElement.querySelectorAll(":scope > .light.open").forEach(r => { if (r !== row) drawer(r, false); });
    drawer(row, open);
  });

  document.addEventListener("click", ev => {
    const ctl = ev.target.closest("[data-act]");
    if (!ctl || ctl.tagName === "INPUT" || ctl.dataset.act === "save") return;
    const act = ctl.dataset.act;
    if (act === "toggle") {
      ev.preventDefault();
      const scope = holder(ctl), lit = groupColour(keysOf(scope)).n > 0;
      write(ctl, { on: !lit }, `${lit ? "Off" : "On"}: ${ctl.getAttribute("aria-label").replace(/^Toggle /, "")}`,
        () => { ctl.classList.toggle("on", !lit); ctl.setAttribute("aria-pressed", String(!lit)); });
    } else if (act === "recall") {
      ev.preventDefault();
      const scope = holder(ctl);
      if (ctl.dataset.ro) { note(scope, RO_TEXT, "ro"); toast(RO_TEXT); return; }
      if (ctl.dataset.lock) { note(scope, FX_LOCK, "ro"); toast(FX_LOCK); return; }
      ctl.classList.add("pending");
      post(`/api/write/recall/${ctl.dataset.b}/${ctl.dataset.id}/${ctl.dataset.s}`)
        .then(j => { ctl.classList.remove("pending"); nowMark(ctl); done(j.receipt, ctl.getAttribute("aria-label") || ctl.textContent.trim()); })
        .catch(e => { ctl.classList.remove("pending"); note(scope, why(e), "bad"); toast(why(e)); });
    } else if (act === "identify") {
      ev.preventDefault();
      const scope = holder(ctl);
      if (ctl.dataset.ro) { note(scope, RO_TEXT, "ro"); return; }
      ctl.disabled = true;
      post(`/api/write/identify/${ctl.dataset.b}/${ctl.dataset.id}`)
        .then(j => {
          ctl.disabled = false;
          const ok = j.receipt.ops.every(o => o.outcome === "ok");
          note(scope, ok ? "Blinked once." : "Sent, but the bridge did not confirm the blink.", ok ? "ok" : "wait");
          toast(`Blink: ${ctl.dataset.name || "light"}`); // nothing to undo
        })
        .catch(e => { ctl.disabled = false; note(scope, why(e), "bad"); });
    } else if (act === "dup") {
      ev.preventDefault();
      if (ctl.dataset.ro) { note(document.getElementById("sceneform"), RO_TEXT, "ro"); return; }
      post(`/api/write/duplicate/${ctl.dataset.b}/${ctl.dataset.id}`)
        .then(j => {
          const id = j.receipt.ops[0].addr.split("/")[2], sf = document.getElementById("sceneform");
          linkNote(sf, "Duplicated.", "ok", editHref(id), "Open the new scene");
          record(j.receipt, "Duplicated");
          toast("Duplicated", undoer(j.receipt, "Duplicated", () => note(sf, "Undone: the copy was removed.", "ok")));
        })
        .catch(e => note(document.getElementById("sceneform"), (e.info || {}).reason === "duplicate_incomplete"
          ? `Not copied: Hue Bridge UI cannot carry every light's setting exactly (${e.info.detail}). Nothing was sent.` : why(e), "bad"));
    }
  });
  // ------------------------------------------------------------------ device settings
  // Rename, power-on behaviour, motion sensitivity: one device_config write each through the existing write
  // routes; a receipt's images are the whole device, `pick` reads the one value. The new value shows in place with an Undo beside it (and on the toast); the page never moves.
  const CFG = {
    name: f => ({ path: `/api/write/config/light/${f.dataset.b}/${f.dataset.id}/name`,
                  body: { name: f.elements.name.value.trim() }, field: "name", key: "name", pick: img => img.name }),
    startup: f => ({ path: `/api/write/config/light/${f.dataset.b}/${f.dataset.id}/startup`,
                     body: { mode: f.elements.mode.value }, field: "startup", key: "mode",
                     pick: img => ((img.config || {}).startup || {}).mode }),
    sensitivity: f => ({ path: `/api/write/config/motion/${f.dataset.b}/${f.dataset.id}`,
                         body: { sensitivity: +f.elements.sensitivity.value }, field: "sensitivity", key: "sensitivity",
                         pick: img => (img.config || {}).sensitivity }),
  };
  function cfgShown(f, kind, v) {  // what the settings list says for value v
    if (kind === "startup") { const o = [...f.elements.mode.options].find(x => x.value === v); return o ? o.textContent : v; }
    if (kind === "sensitivity") return `${v} of ${f.dataset.max}`;
    return v;
  }
  function cfgSet(f, kind, v, shown) {  // the form's control and the settings list show value v
    const scope = f.closest(".panel"), dd = scope && scope.querySelector(`[data-f=${CFG[kind](f).field}]`);
    const el = f.elements[kind === "startup" ? "mode" : kind];
    el.value = String(v); if (dd) dd.textContent = shown;
  }
  document.addEventListener("submit", async ev => {
    const f = ev.target.closest && ev.target.closest("form[data-cfg]");
    if (!f) return;
    ev.preventDefault();
    const kind = f.dataset.cfg, scope = f.closest(".panel") || f, btn = f.querySelector("button[type=submit]");
    if (f.dataset.ro) { note(scope, RO_TEXT, "ro"); return; }
    const c = CFG[kind](f);
    if (kind === "name" && !c.body.name) { note(scope, "Not sent: type a name first.", "bad"); return; }
    if (kind === "startup" && !c.body.mode) { note(scope, "Not sent: choose what happens when the power comes back.", "bad"); return; }
    const dd = scope.querySelector(`[data-f=${c.field}]`), before = dd ? dd.textContent : "";
    btn.disabled = true; note(scope, "Sent · waiting for the bridge…", "wait");
    try {
      const j = await post(c.path, c.body), rec = j.receipt, op = rec.ops[0] || {};
      btn.disabled = false;
      const read = c.pick(op.post_image || {});  // the value the writer read back after the write
      if (op.outcome !== "ok" || read === undefined) {
        // never the submitted value: the page keeps what the bridge last reported, and says it is not confirmed
        if (read !== undefined) cfgSet(f, kind, read, cfgShown(f, kind, String(read)));
        const msg = `Not confirmed: the bridge did not confirm the change (${op.outcome}). The page shows the last value the bridge reported. The receipt was kept.`;
        record(rec, msg); note(scope, msg, "wait"); toast(`Not confirmed by the bridge (${op.outcome})`); return;
      }
      const v = read, shown = cfgShown(f, kind, String(v));
      const prev = c.pick(op.pre_image || {});
      cfgSet(f, kind, v, shown);
      const label = kind === "name" ? `Renamed to ${shown}` : kind === "startup" ? `Power-on: ${shown}` : `Sensitivity: ${shown}`;
      record(rec, label);
      let used = false;
      const undo = async () => {
        if (used) return; used = true;
        const n = scope.querySelector(".wundo"); if (n) n.disabled = true;
        try {
          const back = await post(`/api/write/revert/${rec.bridge_id}/${rec.receipt_id}`);
          // the value the revert read back, not the page's copy (another app may have changed it before this write)
          const got = c.pick(((back.receipt.ops || [])[0] || {}).post_image || {});
          const now = got === undefined ? (prev === undefined ? v : prev) : got;
          cfgSet(f, kind, now, got === undefined && prev === undefined ? before : cfgShown(f, kind, String(now)));
          note(scope, `Undone: ${label}.`, "ok"); toast(`Undone: ${label}`);
        } catch (e) { used = false; note(scope, `Undo refused: ${(e.info && e.info.reason) || e.message}`, "bad"); }
      };
      const n = note(scope, `${label}. The bridge read it back.`, "ok");
      if (n) {
        const u = document.createElement("button"); u.type = "button"; u.className = "wlink wundo"; u.textContent = "Undo";
        u.addEventListener("click", undo);
        n.appendChild(document.createTextNode(" ")); n.appendChild(u);
      }
      toast(label, undo);
    } catch (e) { btn.disabled = false; note(scope, why(e), "bad"); }
  });
  // what a bar shows for value v (fill, knob, label) while the finger is on it; nothing is sent until "change"
  function slide(r, v) {
    const scope = holder(r);
    if (r.dataset.act === "bri") {
      const lum = r.closest(".lum"); lum.classList.remove("off");
      lum.querySelector(".fill").style.width = v + "%"; lum.querySelector("[data-f=pct]").textContent = v + "%";
    } else if (r.dataset.act === "ct") {
      const lo = +r.min, hi = +r.max, ct = ctMirror(v, lo, hi);
      const o = scope.querySelector("[data-f=ctv]"); if (o) o.textContent = kelvin(ct) + " K";
      const k = r.closest(".ctbar").querySelector(".k"); if (k) k.style.left = ctPos(ct, lo, hi) + "%";
    } else if (r.dataset.act === "hue") {
      const k = r.closest(".ctbar").querySelector(".k"); if (k) k.style.left = Math.round(v / 360 * 100) + "%";
      const o = scope.querySelector("[data-f=huev]"); if (o) o.textContent = hueWord(v);
      const cd = r.closest(".ct").querySelector(".cdot"); if (cd) cd.style.background = "#" + hex(xyToRgb(...hueToXy(v))); // the held colour
    }
  }
  const undrag = r => { const bar = r.closest && r.closest(".lum,.ctbar"); if (bar) bar.classList.remove("drag"); };
  // a refused (data-ro) slider's value before the finger or key moved it, so the refusal can put it back
  for (const t of ["pointerdown", "focusin"]) document.addEventListener(t, ev => {
    const r = ev.target; if (r && r.matches && r.matches("input[type=range][data-ro]")) r.dataset.was = r.value;
  }, true);
  document.addEventListener("input", ev => {
    const r = ev.target;
    if (!r.matches("input[type=range][data-act]") || r.dataset.ro || r.dataset.lock) return; // refused on release
    const bar = r.closest(".lum,.ctbar"); if (bar) bar.classList.add("drag");
    slide(r, +r.value);
  });
  // a drag that ends with no "change" (it ended where it began, or the browser cancelled it after the value moved)
  // sent nothing: drop the preview and repaint the bar from the state the page holds, so live frames reach it again.
  // A real release fires its "change" inside the same pointerup / mouseup / touchend dispatch, before this timer, and
  // that "change" has already cleared `drag` and written once, so this does nothing after a write.
  for (const t of ["pointerup", "pointercancel", "touchend", "touchcancel", "focusout"]) document.addEventListener(t, ev => {
    const r = ev.target; if (!(r && r.matches && r.matches("input[type=range][data-act]"))) return;
    setTimeout(() => {
      const bar = r.closest(".lum,.ctbar"); if (!bar || !bar.classList.contains("drag")) return;
      bar.classList.remove("drag");
      const sc = r.closest("[data-ls]"); if (sc) paint(sc);
    }, 0);
  });
  document.addEventListener("change", ev => {
    const r = ev.target;
    if (!r.matches("input[type=range][data-act]")) return;
    undrag(r);
    if (r.dataset.lock) { const sc = holder(r); note(sc, FX_LOCK, "ro"); sc.classList.add("refused"); paint(sc); return; }
    const v = +r.value;
    if (r.dataset.act === "bri") {
      write(r, { on: true, bri: briOf(v) }, `Brightness ${v}%`, () => slide(r, v));
    } else if (r.dataset.act === "ct") {
      const ct = ctMirror(v, +r.min, +r.max);
      write(r, { on: true, ct }, `White ${kelvin(ct)} K`, () => slide(r, v));
    } else if (r.dataset.act === "hue") {
      write(r, { on: true, xy: hueToXy(v) }, "Colour", () => slide(r, v));
    }
  });

  // ------------------------------------------------------------------ scene creator / editor
  const editHref = id => `${BASE}/scenes/${document.getElementById("sceneform").dataset.slug}/${id}/edit`;
  function sceneEditor(form) {
    const cards = [...form.querySelectorAll(".swt[data-draft]")];
    const drafts = cards.map(c => JSON.parse(c.dataset.draft));
    const palBtns = [...form.querySelectorAll(".pal")];
    const picked = () => palBtns.filter(b => b.classList.contains("on")).map(b => b.dataset.ct ? { ct: +b.dataset.ct } : { xy: [+b.dataset.x, +b.dataset.y] });
    function rgbOf(d) { return d.mode === "xy" && d.xy ? xyToRgb(d.xy[0], d.xy[1]) : d.ct ? ctToRgb(d.ct) : [255, 196, 140]; }
    function apply(d, p) { if (d.plug) return; if (p.ct && d.ctc) { d.ct = p.ct; d.mode = "ct"; } else if (p.xy && d.col) { d.xy = p.xy; d.mode = "xy"; } d.on = true; }
    function draw(i) {
      const d = drafts[i], c = cards[i], rgb = rgbOf(d);
      c.style.setProperty("--g", "#" + hex(rgb));
      const o = c.querySelector(".orb"); o.classList.toggle("on", d.on); o.style.setProperty("--g", "#" + hex(rgb));
      const set = (e, v) => { const x = c.querySelector(`[data-e=${e}]`); if (x) { if (x.type === "checkbox") x.checked = v; else x.value = v; } };
      set("on", d.on); set("bri", d.bri); if (d.ct) set("ct", ctMirror(d.ct, d.ctmin, d.ctmax)); set("hue", hueOf(rgb));
      c.querySelector("[data-f=desc]").textContent = !d.on ? "off" : d.plug ? "on" : `${pct(d.bri)}% · ${d.mode === "xy" ? "colour" : kelvin(d.ct || 370) + " K"}`;
    }
    function deal() {
      const ps = picked(); if (!ps.length) return;
      if (form.dataset.mode === "palette") drafts.forEach((d, i) => apply(d, ps[i % ps.length]));
      if (form.dataset.mode === "gradient") {
        const n = drafts.length;
        drafts.forEach((d, i) => { const t = n === 1 ? 0 : i / (n - 1); apply(d, ps[Math.min(ps.length - 1, Math.round(t * (ps.length - 1)))]); });
      }
      drafts.forEach((_, i) => draw(i));
    }
    palBtns.forEach(b => b.addEventListener("click", () => {
      const on = !b.classList.contains("on");
      if (on && picked().length >= 5) { note(form, "Up to 5 colours.", "wait"); return; }
      b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on)); deal();
    }));
    cards.forEach((c, i) => c.addEventListener("input", ev => {
      const d = drafts[i], e = ev.target.dataset.e, v = ev.target.type === "checkbox" ? ev.target.checked : +ev.target.value;
      if (e === "on") d.on = v; else if (e === "bri") { d.bri = v; d.on = true; }
      else if (e === "ct") { d.ct = ctMirror(v, d.ctmin, d.ctmax); d.mode = "ct"; d.on = true; } else if (e === "hue") { d.xy = hueToXy(v); d.mode = "xy"; d.on = true; }
      draw(i);
    }));
    function lightstates() {  // the draft as the scene (and "Try it") would set it
      const tt = +form.querySelector("[name=tt]").value, ls = {};
      drafts.forEach(d => {
        const s = { on: d.on }; if (!d.plug && d.on) { s.bri = d.bri; if (d.mode === "xy" && d.xy) s.xy = d.xy; else if (d.ct) s.ct = d.ct; }
        if (d.on) s.transitiontime = tt; ls[d.id] = s;
      });
      return ls;
    }
    let renamed = () => {};  // set by the delete sheet below, when the page has one
    form.addEventListener("submit", async ev => {
      ev.preventDefault();
      if (form.dataset.ro) { note(form, RO_TEXT, "ro"); return; }
      if (form.dataset.locked) { note(form, "Made by another app: Hue Bridge UI never edits it.", "ro"); return; }
      if (form.dataset.gone) { note(form, "This scene was deleted. Nothing was sent.", "ro"); return; }
      if (form.dataset.full && !form.dataset.sid) { note(form, "This bridge has no scene slots Hue Bridge UI may use. Nothing was sent.", "ro"); return; }
      const name = form.querySelector("[name=name]").value.trim() || "Scene", ls = lightstates();
      const sid = form.dataset.sid, b = form.dataset.b;
      note(form, "Saving…", "wait");
      try {
        const j = sid ? await post(`/api/write/scene/${b}/${sid}`, { name, lightstates: ls })
          : await post(`/api/write/scene/${b}`, { name, lights: drafts.map(d => d.id), lightstates: ls });
        // the delete sheet asks for the name the bridge now holds
        const saved = ((j.receipt.ops[0] || {}).post_image || {}).name || name.slice(0, 32);
        if (sid) { note(form, "Saved to the bridge.", "ok"); renamed(saved); done(j.receipt, `Saved ${name}`); }
        else {
          // the page stays; a second Save now edits the scene just made instead of making another, and Undo removes it
          const id = j.receipt.ops[0].addr.split("/")[2], rec = j.receipt, label = `Created ${name}`;
          form.dataset.sid = id;
          linkNote(form, "Created on the bridge.", "ok", editHref(id), "Open the new scene");
          record(rec, label);
          toast(label, undoer(rec, label, () => {
            if (form.dataset.sid === id) delete form.dataset.sid;
            note(form, "Undone: the new scene was removed. Save makes it again.", "ok");
          }));
        }
      } catch (e) { note(form, why(e), "bad"); }
    });
    // set all = one value to every light in the DRAFT (client-side, no write)
    const sa = form.querySelector("[data-role=setall]");
    if (sa) {
      let colour = null;  // the last bar touched in the row: white or colour
      sa.querySelectorAll("input[data-a=ct],input[data-a=hue]").forEach(x => x.addEventListener("input", () => { colour = x.dataset.a; }));
      sa.querySelector("[data-role=applyall]").addEventListener("click", () => {
        // the bar runs warm-to-cool left to right like every .ctbar: mirrored
        const bri = +sa.querySelector("[data-a=bri]").value, ct = ctMirror(+sa.querySelector("[data-a=ct]").value, 153, 500);
        const xy = hueToXy(+sa.querySelector("[data-a=hue]").value);
        drafts.forEach((d, i) => {
          d.on = true;
          if (!d.plug) {
            d.bri = bri;
            if (colour === "hue" && d.col) { d.xy = xy; d.mode = "xy"; } else if (colour === "ct" && d.ctc) { d.ct = ct; d.mode = "ct"; }
          }
          draw(i);
        });
        note(form, "Applied to all lights in the draft. Nothing was sent.", "wait");
      });
    }
    // try the draft on the real lights (one receipt); Discard reverts that receipt
    const tryBtn = form.querySelector("[data-act=try]"), disBtn = form.querySelector("[data-act=discard]");
    const nameOf = id => (drafts.find(d => d.id === id) || { name: `light ${id}` }).name;
    let tried = null, busy = false;
    // revert the open trial. "back": every op of the revert verified, the handle is cleared. "kept": the bridge did not
    // put some lights back (named), the handle stays. "gone": someone else changed the lights since the try, so the
    // bridge is no longer in our trial state: nothing to put back, the handle is dropped
    async function discard() {
      if (!tried) return "back";
      const unsure = (tried.unsure || []).map(nameOf);
      try {
        const j = await post(`/api/write/revert/${tried.bridge_id}/${tried.receipt_id}`);
        const bad = ((j.receipt || {}).ops || []).filter(o => o.outcome !== "ok").map(o => (o.addr.match(/\/lights\/(\w+)/) || [])[1]);
        if (bad.length) {
          note(form, `Not discarded: ${bad.map(x => x ? nameOf(x) : "a light").join(", ")} not confirmed back.`, "bad");
          return "kept";
        }
        tried = null; disBtn.hidden = true;
        note(form, unsure.length
          ? `Discarded the rest. ${unsure.join(", ")}: not put back (the bridge did not confirm the try).`
          : "Discarded: the lights are back as they were.", unsure.length ? "bad" : "ok");
        return "back";
      } catch (e) {
        const i = e.info || {};
        if (i.code === "DIVERGED" && i.reason === "discard_partial") {
          // another app changed some lights since the try: those are left as it set them, the rest were put back
          // (server-side); the trial is over either way, so the handle is dropped
          const changed = (i.changed || []).map(nameOf), restored = (i.restored || []).map(nameOf);
          tried = null; disBtn.hidden = true;
          note(form, `Someone else changed ${changed.join(", ") || "the lights"} since the try; left as they set ${changed.length === 1 ? "it" : "them"}. `
            + (restored.length ? `Put back: ${restored.join(", ")}.` : "Nothing else to put back."), "bad");
          return "gone";
        }
        if (Array.isArray(i.not_back)) {
          note(form, i.not_back.length
            ? `Not discarded: ${i.not_back.map(nameOf).join(", ")} not put back (the bridge refused or did not confirm).`
            : why(e), "bad");
          return "kept";
        }
        note(form, why(e), "bad");
        return "kept";
      }
    }
    if (tryBtn) tryBtn.addEventListener("click", async () => {
      if (tryBtn.dataset.ro) { note(form, RO_TEXT, "ro"); return; }
      if (busy) return;  // single flight: one trial (and its receipt) at a time
      busy = true; tryBtn.disabled = true;
      try {
        // a second Try puts the lights back first, so Discard always returns to the state before the FIRST try
        // a Discard that did not end in "back" leaves its own note; this Try waits for the next click
        if (tried) { note(form, "Putting the last try back…", "wait"); if ((await discard()) !== "back") return; }
        note(form, "Trying it on the lights…", "wait");
        try {
          const j = await post(`/api/write/try/${form.dataset.b}`, { lightstates: lightstates() });
          tried = j.receipt; done(j.receipt, "Tried on the lights");
          note(form, "On the lights now. Save keeps the scene; Discard puts the lights back.", "ok");
        } catch (e) {
          const i = e.info || {};
          if (i.failed) {  // partial batch: the receipt keeps the accepted ops, revertible
            if (i.revertible) tried = { bridge_id: form.dataset.b, receipt_id: i.detail, unsure: i.unsure };
            const parts = [];
            if (i.failed.length) parts.push(`Not applied to ${i.failed.map(nameOf).join(", ")}.`);
            Object.entries(i.refused || {}).forEach(([id, attrs]) => parts.push(`${attrs.join(", ")} refused on ${nameOf(id)}.`));
            if (i.unsure.length) parts.push(`${i.unsure.map(nameOf).join(", ")}: the bridge did not confirm; Discard may not put ${i.unsure.length === 1 ? "it" : "them"} back.`);
            parts.push(i.revertible ? "Discard puts the rest back." : "Nothing to discard.");
            note(form, parts.join(" "), "bad");
          } else note(form, why(e), "bad");
        }
        disBtn.hidden = !tried;
      } finally { busy = false; tryBtn.disabled = false; }
    });
    if (disBtn) disBtn.addEventListener("click", async () => {
      if (busy || !tried) return;
      busy = true;
      try { await discard(); }
      finally { busy = false; }
    });
    // delete (ours only) in a bottom sheet asking for the scene's name; the writer names any referrer
    const sheet = document.getElementById("delsheet"), opener = form.querySelector("[data-act=delsheet]");
    if (sheet && opener) {
      const sf = sheet.querySelector("form"), inp = sf.querySelector("[name=confirm]"), go = sf.querySelector("button[type=submit]");
      const close = () => { sheet.hidden = true; opener.focus(); };
      renamed = n => {
        sf.dataset.name = n; document.getElementById("delsheet-t").textContent = `Delete ${n}?`;
        go.disabled = inp.value !== n;
      };
      opener.addEventListener("click", () => {
        if (opener.dataset.ro) { note(form, RO_TEXT, "ro"); return; }
        sheet.hidden = false; inp.value = ""; go.disabled = true; note(sf, ""); inp.focus();
      });
      inp.addEventListener("input", () => { go.disabled = inp.value !== sf.dataset.name; });
      sf.querySelector("[data-role=cancel]").addEventListener("click", close);
      sheet.addEventListener("click", ev => { if (ev.target === sheet) close(); });
      sheet.addEventListener("keydown", ev => {
        if (ev.key === "Escape") { close(); return; }
        if (ev.key !== "Tab") return;
        const f = [...sheet.querySelectorAll("button,input,select,textarea,a[href]")].filter(x => !x.disabled && x.getClientRects().length);
        if (!f.length) return;
        const first = f[0], last = f[f.length - 1], at = document.activeElement;
        if (ev.shiftKey && (at === first || !sheet.contains(at))) { ev.preventDefault(); last.focus(); }
        else if (!ev.shiftKey && (at === last || !sheet.contains(at))) { ev.preventDefault(); first.focus(); }
      });
      sf.addEventListener("submit", async ev => {
        ev.preventDefault();
        if (go.disabled) return;
        go.disabled = true; note(sf, "Deleting…", "wait");
        try {
          await post(`/api/write/scene/${sf.dataset.b}/${sf.dataset.sid}/delete`, { confirm: inp.value });
          // the page stays and says so; the scene is gone, so nothing on it takes a write any more
          sheet.hidden = true; form.dataset.gone = "1";
          form.querySelectorAll("[data-act=save],[data-act=try],[data-act=dup],[data-act=delsheet]").forEach(b => { b.disabled = true; });
          linkNote(form, `Deleted ${sf.dataset.name}.`, "ok", sf.dataset.back, sf.dataset.back === BASE + "/scenes" ? "Back to Scenes" : "Back to the room");
          toast(`Deleted ${sf.dataset.name}`);
          const back = form.querySelector(".wnote a"); if (back) back.focus();
        } catch (e) {
          const i = e.info || {};
          const by = String(i.detail || "").split(" ")[0];
          note(sf, i.reason === "reverse_ref" ? `Not deleted: another app's ${by} still recalls it. Nothing was removed.`
            : i.code === "DEPENDENCY" ? `Not deleted: Hue Bridge UI's ${by} still recalls it. Remove that first; nothing was removed.`
            : why(e), "bad");
          go.disabled = inp.value !== sf.dataset.name;
        }
      });
    }
  }

  // ------------------------------------------------------------------ programmer
  // ONE pattern, identical to BRIDGE_KEY_RE in web/app.py (a test compares them): the segment after /api/ is a
  // bridge key unless it is 0, the <key> placeholder, or a class word NOT followed by /<class word>; length and
  // charset don't matter, and /api/lights/groups/1 has the key "lights"
  const BRIDGE_KEY = /\/api\/(?!(?:0|<key>)(?:[\/?#\s"'\\]|$))(?!(?:lights|groups|scenes|rules|schedules|sensors|resourcelinks|config|capabilities)(?:[?#\s"'\\]|$|\/(?!(?:lights|groups|scenes|rules|schedules|sensors|resourcelinks|config|capabilities)(?:[\/?#\s"'\\]|$))))[^\/?#\s"'\\]+/g;
  // JSON-escaped and percent-encoded slashes are decoded before scanning (same list as web/app.py)
  const ESCAPED_SLASH = /\\\/|\\u002[fF]|%2[fF]/g;
  const keyNorm = s => s.replace(ESCAPED_SLASH, "/");
  function redactKeys(text) {
    // the normalised raw text, then every decoded JSON string (keys and values), so no escape form hides one
    const norm = keyNorm(text);
    let hit = norm.replace(BRIDGE_KEY, "/api/<key>") !== norm;
    if (hit) text = norm.replace(BRIDGE_KEY, "/api/<key>");
    let obj;
    try { obj = JSON.parse(text); } catch (e) { return text; }
    let found = false;
    const walk = o => {
      if (typeof o === "string") {
        const n = keyNorm(o), r = n.replace(BRIDGE_KEY, "/api/<key>");
        if (r !== n) { found = true; return r; }
        return o;
      }
      if (Array.isArray(o)) return o.map(walk);
      if (o && typeof o === "object") { const out = {}; for (const k of Object.keys(o)) out[walk(k)] = walk(o[k]); return out; }
      return o;
    };
    const red = walk(obj);
    return found ? JSON.stringify(red, null, 1) : text;
  }
  function programmer() {
    const pf = document.getElementById("progform");
    // the programmer is a GET form rendered by the server; a change re-renders it (summary, new fields). The field
    // you changed keeps its place in the window and its focus across that reload (sessionStorage, this tab only)
    const KEEP = "hue_bridge_ui.progkeep";
    // same-name controls (cycle steps, weekday boxes) are told apart by their index among them, then their value
    const named = n => [...pf.elements].filter(e => e.type !== "hidden" && e.name === n);
    if (pf) pf.addEventListener("change", ev => {
      const t = ev.target;
      if (!t.matches("select,input[type=radio],input[type=checkbox]")) return;
      try {
        sessionStorage.setItem(KEEP, JSON.stringify({ path: location.pathname, name: t.name, idx: named(t.name).indexOf(t),
          value: t.matches("input") ? t.value : null, top: Math.round(t.getBoundingClientRect().top), y: Math.round(scrollY) }));
      } catch (e) { /* storage off: the reload lands at the top, as before */ }
      pf.requestSubmit();
    });
    if (pf) {
      let k = null;
      try { k = JSON.parse(sessionStorage.getItem(KEEP) || "null"); sessionStorage.removeItem(KEEP); } catch (e) { k = null; }
      if (k && k.path === location.pathname) {
        const all = named(k.name), at = all[k.idx];
        const f = at && (k.value === null || at.value === k.value) ? at : all.find(e => k.value !== null && e.value === k.value) || at || all[0];
        if (f) {
          for (let d = f.closest("details"); d; d = d.parentElement && d.parentElement.closest("details")) d.open = true; // a disclosure the server closed
          scrollTo(0, scrollY + f.getBoundingClientRect().top - k.top); f.focus({ preventScroll: true });
        }
        else scrollTo(0, k.y);
      }
    }
    // the generic editor POSTs its source in the body, so it never reaches a URL, history or access log.
    // Stripping a pasted bridge key here is defence in depth; the server refuses any it sees
    const sf = document.querySelector("form.srcform");
    if (sf) sf.addEventListener("submit", ev => {
      const ta = sf.querySelector("textarea[name=src]");
      const clean = redactKeys(ta.value);
      if (clean !== ta.value) { ta.value = clean; note(sf, "Removed a bridge key from the source before sending it.", "ro"); }
    });
    const inf = document.getElementById("installform");
    let installing = false;  // single flight: a double click must not install the same plan twice
    if (inf) inf.addEventListener("submit", async ev => {
      ev.preventDefault();
      if (installing) return;
      if (inf.dataset.ro) { note(inf, RO_TEXT, "ro"); return; }
      if (inf.dataset.gated) { note(inf, "Installing is switched off until the automation-core hardening lands. Nothing was sent.", "ro"); return; }
      const tick = inf.querySelector("[name=ack]");
      if (tick && !tick.checked) { note(inf, "Another app's rules also run on this input. Tick \"Both will run\" to install anyway. Nothing was sent.", "ro"); return; }
      installing = true;
      const btn = inf.querySelector("button[type=submit]"); if (btn) btn.disabled = true;
      note(inf, "Installing…", "wait");
      try {
        const src = JSON.parse(inf.querySelector("[name=source]").value);
        // the plan lists the foreign rules that will also run; install carries their ids only when ticked
        const ack = inf.querySelector("[name=ack]");
        const ackIds = ack && ack.checked ? ack.value.split(",").filter(Boolean) : [];
        const j = await post(`/api/write/program/${inf.dataset.b}/install`, { source: src, digest: inf.dataset.digest, ack_conflicts: ackIds });
        const rec = j.receipt;
        linkNote(inf, "Installed.", "ok", `${BASE}/automations/${inf.dataset.slug}/receipt/${rec.receipt_id}`, "See the receipt");
        record(rec, "Installed program");
        toast("Installed", async () => {
          try {
            await post(`/api/write/program/${rec.bridge_id}/uninstall/${rec.receipt_id}`);
            linkNote(inf, "Undone: the program was uninstalled.", "ok", `${BASE}/automations/${inf.dataset.slug}/receipt/${rec.receipt_id}`, "See the receipt");
            installing = false; if (btn) btn.disabled = false;  // uninstalled: this plan can be installed again
            toast("Undone: program uninstalled");
          } catch (e) { toast(`Undo refused: ${(e.info && (e.info.detail || e.info.reason)) || e.message}`); }
        });
        // stays disabled after success: this plan is installed (Preview again for another)
      } catch (e) { note(inf, progWhy(e), "bad"); installing = false; if (btn) btn.disabled = false; }
    });
    const unf = document.getElementById("uninstallform");
    if (unf) unf.addEventListener("submit", async ev => {
      ev.preventDefault();
      if (unf.dataset.ro) { note(unf, RO_TEXT, "ro"); return; }
      note(unf, "Uninstalling…", "wait");
      try {
        const j = await post(`/api/write/program/${unf.dataset.b}/uninstall/${unf.dataset.rid}`);
        linkNote(unf, "Uninstalled.", "ok", `${BASE}/automations/${unf.dataset.slug}/receipt/${j.receipt.receipt_id}`, "See the receipt");
        done(j.receipt, "Uninstalled program");
      } catch (e) { note(unf, progWhy(e), "bad"); }
    });
  }
  function progWhy(e) {
    const i = e.info || {};
    if (i.reason === "install_gated") return "Installing is switched off until the automation-core hardening lands. Nothing was sent.";
    if (i.reason === "plan_changed") return "The bridge changed since this preview. Preview again; nothing was sent.";
    if (i.reason === "already_installed") return "This program is already installed. Uninstall it first; nothing was sent.";
    if (i.reason === "trigger_bound") return `Another installed program already uses this event (${i.detail}). Nothing was sent.`;
    if (i.reason === "foreign_conflict") return `Other rules on this input changed since this preview (now: ${i.detail}). Preview again; nothing was sent.`;
    if (i.code === "DEPENDENCY") return `Refused: something else still uses it (${i.detail}). Nothing was removed.`;
    if (e.status === 422) return `Not installable: ${i.reason}.`;
    return why(e);
  }


  // ------------------------------------------------------------------ effects
  // Undo: after Start the toast's Undo is Stop & restore; after Stop there is no Undo, only Run again;
  // Install keeps the receipt Undo (= uninstall). Refusals are words from the server (`words`), else FX_WHY.
  const FX_WHY = {
    slot_busy: d => `Entertainment slot in use by ${d || "another app"}. Nothing was sent.`,
    host_op_active: d => `Another effect is already driving ${d || "these lights"}. Stop it first; nothing was sent.`,
    not_streamable: d => `${d} is an on/off plug or cannot stream. Nothing was sent.`,
    too_many_lights: () => "An effect drives at most 10 lights. Nothing was sent.",
    capacity: d => `Not enough room on the bridge: ${d}. Nothing was sent.`,
    budget: d => `Too many sequences stepping at once on this bridge: ${d}. Nothing was sent.`,
  };
  function fxWhy(e) {
    const i = e.info || {};
    if (i.words) return i.words;
    if (FX_WHY[i.reason]) return FX_WHY[i.reason](i.detail || "");
    return why(e);
  }
  const speedOf = (kind, s) => kind === "candle"
    ? Math.round((1.0 - 0.95 * s / 100) * 100) / 100              // flicker_s 1.0 .. 0.05
    : Math.round(60 * Math.pow(2 / 60, s / 100) * 10) / 10;       // period_s 60 .. 2
  function restoredWords(op) {
    const r = Object.values((op && op.restore) || {}), ok = r.filter(x => x === "ok").length;
    const n = r.length || ((op && op.lights) || []).length;
    return ok === n ? `Restored ${ok} light${ok === 1 ? "" : "s"}` : `Restored ${ok} of ${n} lights`;
  }
  // A Running row (not a sequence row) follows each answer in place: the server sends the op's row as the
  // page renders it (`row`, `tone`, `actions`, `recent`), so nothing reloads and no toast's Undo / Run again is cut
  // short by a navigation. The row moves between Running and Recent with it.
  const isOpRow = el => !!el && !!el.classList && el.classList.contains("fxrow") && !el.dataset.rid;
  const FX_ACT = { stop: ["Stop & restore", "pbtn pri"], restore: ["Restore again", "pbtn"], again: ["Run again", "pbtn"],
    dismiss: ["Dismiss", "pbtn"] };
  function fxRowUpdate(row, j) {
    if (!j || !j.op) return;
    if (j.op.op_id) row.dataset.op = j.op.op_id;
    const st = row.querySelector("[data-f=state]");
    if (st && j.row) { st.textContent = j.row; st.className = `fxstate tone-${j.tone || "ok"}`; }
    const acts = row.querySelector(".fxacts");
    if (acts && Array.isArray(j.actions)) {
      acts.textContent = "";
      for (const a of j.actions) {
        const key = a === "run_again" ? (j.op.residency === "host" ? "again" : null) : a;
        if (!key || !FX_ACT[key]) continue;
        const btn = document.createElement("button"); btn.type = "button"; btn.className = FX_ACT[key][1];
        btn.dataset.fx = key; btn.textContent = FX_ACT[key][0]; acts.appendChild(btn);
      }
    }
    const list = document.querySelector(`.fxpage [data-list=${j.recent ? "recent" : "main"}]`);
    if (list && row.parentElement !== list) list.prepend(row);
    fxLists();
  }
  // the live count (header pill, Running tab badge, Running heading) follows every effects answer, which carries the
  // server's count from the same ops as the rows; an answer without one changes nothing
  function fxCount(n) {
    if (typeof n !== "number") return;
    const word = n === 1 ? "effect" : "effects";
    document.querySelectorAll(".fx-pill").forEach(p => {
      p.classList.toggle("live", n > 0); p.hidden = n === 0; p.setAttribute("aria-label", `${n} ${word} running`);
      const num = p.querySelector("[data-f=fxn]"); if (num) { num.textContent = String(n); const w = num.nextElementSibling; if (w) w.textContent = `${word} running`; }
    });
    const tab = document.querySelector("[data-f=fxtab]"); if (tab) { tab.textContent = String(n); tab.hidden = n === 0; }
    const run = document.querySelector("[data-f=fxrun]"); if (run) run.textContent = `${n} driving lights now`;
  }
  // the Running tab's empty line, the Recent count and whether Recent shows at all follow the rows on the page
  function fxLists() {
    const main = document.querySelector(".fxpage [data-list=main]"), recent = document.querySelector(".fxpage [data-list=recent]");
    if (main) { const none = document.querySelector(".fxpage [data-f=none]"); if (none) none.hidden = main.children.length > 0; }
    if (recent) {
      const box = recent.closest("details"), n = recent.children.length;
      box.hidden = n === 0;
      box.querySelector("[data-f=nrecent]").textContent = `${n} stopped, lights restored`;
    }
  }
  // `live` (the Run tab's action bar): Start shows the running state and Stop & restore in place. Without
  // it (a Running row's Run again) the row itself shows the new run. With `live` the toast's Undo / Run again go
  // through the bar's own guarded stop / start, so the bar is the one place that knows whether its
  // effect runs. Nothing here navigates.
  async function fxStart(b, lights, spec, scope, live) {
    const j = await post("/api/write/effects/run", { bridge_id: b, lights, spec });
    const op = j.op;
    if (live) live.running(op, b, lights, spec, j.row || op.state);
    else if (isOpRow(scope)) { fxRowUpdate(scope, j); note(scope, "", ""); }
    else note(scope, `Running · ${j.row || op.state}`, "ok");
    toast(`Started ${spec.kind === "candle" ? "Candle" : "Palette cycle"} on ${lights.length} light${lights.length === 1 ? "" : "s"}`,
      live ? () => live.stop(op.op_id) : () => fxStop(op.op_id, b, lights, spec, isOpRow(scope) ? scope : null, null), "Undo");
    return op;
  }
  async function fxStop(opId, b, lights, spec, scope, live) {
    try {
      const j = await post(`/api/write/effects/${opId}/stop`);
      if (isOpRow(scope)) { fxRowUpdate(scope, j); note(scope, "", ""); }
      else if (scope) note(scope, j.row || "stopped", "ok");
      if (live) live.stopped();
      // after Stop there is no Undo; the one action offered is Run again (host effects only)
      const again = spec && j.op && j.op.residency === "host"
        ? (live ? () => live.start(b, lights, spec) : () => fxStart(b, lights, spec, scope || document.body, null).catch(e => toast(fxWhy(e))))
        : null;
      toast(restoredWords(j.op), again, "Run again");
      return true;
    } catch (e) {
      // the op already ended by itself (stream dropped, taken over, restore failed) or is no longer listed: nothing
      // runs to stop, so the bar goes back to Start instead of offering Stop & restore forever. Only the
      // engine's own "no such op" answers mean that; any other 404 (a missing route) says nothing about the effect,
      // which may still run
      if (live && e.status === 404 && FX_GONE.has((e.info || {}).reason)) { live.stopped(); note(scope, FX_ENDED, "ro"); return true; }
      if (scope) note(scope, fxWhy(e), "bad"); toast(fxWhy(e)); return false;
    }
  }
  const FX_ENDED = "That effect had already ended. Nothing was sent.";
  const FX_GONE = new Set(["no_running_effect", "unknown_op"]);
  function effects() {
    const run = document.getElementById("fxrun");
    if (run) {
      // the sticky action bar carries Start, the effect's name, the room + light count and the notes
      const bar = document.getElementById("fxbar"), nb = bar || run;
      const go = bar && bar.querySelector("[data-f=go]"), stopB = bar && bar.querySelector("[data-f=stop]");
      const KIND = { candle: "Candle", palette_cycle: "Palette cycle" };
      const kind = () => run.querySelector("[name=kind]:checked").value;
      const speed = run.querySelector("[name=speed]"), lo = run.querySelector("[name=bri_lo]"), hi = run.querySelector("[name=bri_hi]");
      const picked = () => [...run.querySelectorAll("[name=light]:checked")].map(x => x.value);
      const who = n => `${bar.dataset.room} · ${n} light${n === 1 ? "" : "s"}`;
      // THE bar state: `liveOp` is the op this bar runs (seeded from the server's op on load, set by the
      // Start answer, cleared by the Stop answer); `busy` is a Start or Stop in flight. Every start and stop from
      // this bar, its toast's Undo and Run again included, goes through live.start / live.stop below.
      let liveOp = null, busy = false;
      const STOP_TEXT = "Stop & restore";
      const show = () => {
        const k = kind(), s = speedOf(k, +speed.value);
        run.querySelector("[data-f=speed]").textContent = k === "candle" ? `a new flicker every ${s} s` : `one lap every ${s} s`;
        if (+lo.value > +hi.value) { const t = lo.value; lo.value = hi.value; hi.value = t; }
        run.querySelector("[data-f=band]").textContent = `${pct(+lo.value)}% to ${pct(+hi.value)}%`;
        run.querySelectorAll("[data-for]").forEach(f => { f.hidden = f.dataset.for !== k; });
        run.querySelectorAll(".fxcard").forEach(c => c.classList.toggle("sel", c.querySelector("input").checked));
        run.querySelectorAll(".optchips label.chip, .lightpick label.chip").forEach(c => c.classList.toggle("sel", c.querySelector("input").checked));
        if (bar && !liveOp) {  // while an effect runs the bar names that one, not the next pick
          bar.querySelector("[data-f=what]").textContent = KIND[k];
          bar.querySelector("[data-f=who]").textContent = who(picked().length);
          go.textContent = `Start ${KIND[k]}`;
        }
      };
      const live = bar && {
        running(op, b, lights, spec, state) {
          liveOp = { op, b, lights, spec };
          bar.dataset.state = "running"; go.hidden = true; stopB.hidden = false; stopB.disabled = false;
          note(nb, "", "");
          bar.querySelector("[data-f=what]").textContent = `${KIND[spec.kind]} · ${state}`;
          // an op reaching past this page's lights (a light page) says what Stop restores; decided by
          // the op's lights, not its id, so a Run again of the same lights keeps it
          const mine = [...run.querySelectorAll("[name=light]")].map(x => x.value);
          const wide = lights.some(l => !mine.includes(l));
          const same = (bar.dataset.lights || "") === lights.join(",");
          bar.querySelector("[data-f=who]").textContent = !wide ? who(lights.length) : same && bar.dataset.who ? bar.dataset.who : `${lights.length} lights`;
          stopB.textContent = wide ? `Stop & restore all ${lights.length} lights` : STOP_TEXT;
        },
        stopped() {
          // back to what a fresh load shows: every streamable light picked except the ones another effect drives (a
          // light that was in THIS effect rendered unchecked "in effect" after a reload; Start then had 0 lights)
          const was = liveOp ? liveOp.lights : [];
          run.querySelectorAll("[name=light]").forEach(x => {
            const drv = x.closest("label").querySelector("[data-f=drv]");
            if (x.disabled || (drv && !was.includes(x.value))) return;
            if (drv) drv.remove();
            x.checked = true;
          });
          liveOp = null; bar.dataset.state = "idle"; go.hidden = false; stopB.hidden = true; stopB.textContent = STOP_TEXT;
          show();
        },
        async start(b, lights, spec) {
          if (busy || liveOp) return;  // one effect per bar: a second Start (bar, Enter, toast Run again) sends nothing
          busy = true; note(nb, "Starting…", "wait");
          try { await fxStart(b, lights, spec, nb, live); }
          catch (e) { note(nb, fxWhy(e), "bad"); }
          finally { busy = false; }
        },
        async stop(opId) {
          if (busy || !liveOp || (opId && liveOp.op.op_id !== opId)) return;  // one /stop per op (bar + toast Undo)
          if (run.dataset.ro) { note(nb, RO_TEXT, "ro"); return; }  // a read-only page sends no Stop
          const { op, b, lights, spec } = liveOp;
          busy = true; stopB.disabled = true; note(nb, "Stopping and restoring your lights…", "wait");
          try { if (!await fxStop(op.op_id, b, lights, spec, nb, live)) stopB.disabled = false; }
          finally { busy = false; }
        },
      };
      if (bar && bar.dataset.op) live.running({ op_id: bar.dataset.op }, run.dataset.b, bar.dataset.lights.split(",").filter(Boolean),
        JSON.parse(bar.dataset.spec), bar.dataset.row);
      if (stopB) stopB.addEventListener("click", () => live.stop());
      const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
      run.addEventListener("change", ev => {
        if (ev.target.name === "preset") speed.value = ev.target.value;
        if (ev.target.name === "speed") run.querySelectorAll("[name=preset]").forEach(p => { p.checked = false; });
        show();
        // picking an effect brings its settings into view (above the sticky bar: .fxparams scroll-margin)
        if (ev.target.name === "kind") run.querySelector(".fxparams").scrollIntoView({ block: "nearest", behavior: reduce ? "auto" : "smooth" });
      });
      run.addEventListener("input", show);
      run.querySelectorAll(".fxpal").forEach(pal => pal.addEventListener("click", ev => {
        const btn = ev.target.closest(".pal"); if (!btn) return;
        if (pal.dataset.pick === "one") pal.querySelectorAll(".pal").forEach(p => { p.classList.remove("on"); p.setAttribute("aria-pressed", "false"); });
        const on = !btn.classList.contains("on");
        btn.classList.toggle("on", on); btn.setAttribute("aria-pressed", String(on));
      }));
      show();
      run.addEventListener("submit", async ev => {
        ev.preventDefault();
        if (run.dataset.ro) { note(nb, RO_TEXT, "ro"); return; }
        const lights = picked();
        if (!lights.length) { note(nb, "Pick at least one light that can stream. Nothing was sent.", "ro"); return; }
        if (lights.length > 10) { note(nb, FX_WHY.too_many_lights(), "ro"); return; }
        const k = kind(), band = [+lo.value, +hi.value], s = speedOf(k, +speed.value);
        const pick = () => [...run.querySelectorAll(`[data-for=${k}] .fxpal .pal.on`)].map(p => [+p.dataset.x, +p.dataset.y]);
        let spec;
        if (k === "candle") {
          const c = pick()[0]; if (!c) { note(nb, "Pick a colour. Nothing was sent.", "ro"); return; }
          spec = { kind: "candle", colour: c, band, flicker_s: s };
        } else {
          const pal = pick(); if (pal.length < 2 || pal.length > 8) { note(nb, "Pick 2 to 8 colours. Nothing was sent.", "ro"); return; }
          spec = { kind: "palette_cycle", palette: pal, period_s: s, band, order: run.querySelector("[name=order]:checked").value,
            spread: run.querySelector("[name=spread]:checked").value };
        }
        await live.start(run.dataset.b, lights, spec);
      });
    }
    const seq = document.getElementById("fxseq");
    if (seq) {
      // Install lives in the sticky bar; its notes show there, where the eye is
      const sb = document.getElementById("fxseqbar") || seq;
      const list = seq.querySelector(".fxsteps"), steps = [];
      let busy = false;
      // edits wait while Install is in flight: the request already holds the steps it sends
      const frozen = () => { if (!busy) return false; note(sb, "Installing… edits wait until it answers.", "wait"); return true; };
      const draw = () => {
        list.textContent = "";
        steps.forEach((s, i) => {
          const li = document.createElement("li"); li.className = "chip " + s.c;
          const dot = document.createElement("span"); dot.className = "dot"; li.appendChild(dot);
          li.appendChild(document.createTextNode(`${i + 1} · ${s.name}`));
          li.tabIndex = 0; li.setAttribute("role", "button"); li.setAttribute("aria-label", `Remove step ${i + 1}, ${s.name}`);
          const drop = () => { if (frozen()) return; steps.splice(i, 1); draw(); };
          li.addEventListener("click", drop);
          li.addEventListener("keydown", ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); drop(); } });
          list.appendChild(li);
        });
        const free = seq.dataset.free, n = steps.length;
        (sb.querySelector("[data-f=cost]") || seq.querySelector("[data-f=cost]")).textContent =
          `${n} step${n === 1 ? "" : "s"} · uses 1 sensor and ${n + 1} rule${n === 0 ? "" : "s"} of ${free || "?"} free`;
      };
      seq.querySelector(".fxpal").addEventListener("click", ev => {
        const b = ev.target.closest(".pal"); if (!b) return;
        if (frozen()) return;
        if (steps.length >= 16) { note(sb, "A sequence has at most 16 steps.", "ro"); return; }
        steps.push({ x: +b.dataset.x, y: +b.dataset.y, c: b.dataset.c, name: b.dataset.n }); draw();
      });
      seq.addEventListener("change", ev => { if (ev.target.matches("[type=radio]")) seq.querySelectorAll(".optchips label.chip").forEach(c => c.classList.toggle("sel", c.querySelector("input").checked)); });
      draw();
      // the installed sequence's row, built from what was sent and the receipt: it shows under Installed at once
      const seqRow = (rec, name, spec) => {
        const proto = document.querySelector(".fxpage .fxbadge.fx-bridge");
        const row = document.createElement("div"); row.className = "ritem fxrow";
        row.dataset.rid = rec.receipt_id; row.dataset.b = seq.dataset.b;
        const info = document.createElement("div");
        const nm = document.createElement("span"); nm.className = "nm"; nm.textContent = name; info.appendChild(nm);
        if (proto) { info.appendChild(document.createTextNode(" ")); info.appendChild(proto.cloneNode(true)); }
        const pr = document.createElement("span"); pr.className = "pr";
        const n = spec.steps.length;
        pr.appendChild(document.createTextNode(`${n} steps · ${Math.round(spec.dwell_s * 10) / 10} s each · uses ${n + 1} rules · `));
        const a = document.createElement("a"); a.href = `${BASE}/automations/${seq.dataset.b}/receipt/${rec.receipt_id}`; a.textContent = "receipt";
        pr.appendChild(a); info.appendChild(pr); row.appendChild(info);
        const acts = document.createElement("div"); acts.className = "fxacts";
        for (const [fx, label, cls] of [["seqstart", "Start", "pbtn pri"], ["uninstall", "Uninstall", "pbtn danger"]]) {
          const btn = document.createElement("button"); btn.type = "button"; btn.className = cls; btn.dataset.fx = fx; btn.textContent = label;
          acts.appendChild(btn);
        }
        row.appendChild(acts);
        const wn = document.createElement("p"); wn.className = "wnote"; wn.setAttribute("role", "status"); wn.setAttribute("aria-live", "polite"); wn.hidden = true;
        row.appendChild(wn);
        return row;
      };
      const seqList = document.querySelector(".fxpage .fxseqs"), noSeq = document.querySelector(".fxpage [data-f=noseq]");
      const seqEmpty = () => { if (noSeq && seqList) noSeq.hidden = seqList.children.length > 0; };
      seq.addEventListener("submit", async ev => {
        ev.preventDefault();
        if (busy) return;
        if (seq.dataset.ro) { note(sb, RO_TEXT, "ro"); return; }
        if (steps.length < 2) { note(sb, "Add at least 2 steps. Nothing was sent.", "ro"); return; }
        const dwell = +seq.querySelector("[name=dwell]").value, fade = +seq.querySelector("[name=fade]").value;
        if (!(dwell >= 2)) { note(sb, "Each step lasts at least 2 seconds. Nothing was sent.", "ro"); return; }
        if (fade > dwell) { note(sb, "The fade cannot be longer than the step. Nothing was sent.", "ro"); return; }
        const spec = { kind: "sequence", steps: steps.map(s => ({ xy: [s.x, s.y], bri: 254 })), dwell_s: dwell, fade_s: fade,
          order: seq.querySelector("[name=order]:checked").value, loop: seq.querySelector("[name=loop]").checked, target_group: seq.dataset.group };
        busy = true; note(sb, "Installing…", "wait");
        try {
          const j = await post("/api/write/effects/sequence/install", { bridge_id: seq.dataset.b, lights: seq.dataset.lights.split(",").filter(Boolean),
            spec, name: seq.querySelector("[name=name]").value });
          const rec = j.receipt, name = j.name || "Sequence";  // the name the server stored (an empty field is "Sequence")
          record(rec, "Installed sequence");
          // the new sequence is a row under Installed now; the draft empties for the next one
          const row = seqRow(rec, name, spec);
          if (seqList) { seqList.prepend(row); wireRow(row); seqEmpty(); }
          steps.length = 0; draw();
          linkNote(sb, `Installed ${name}.`, "ok", `${BASE}/automations/${seq.dataset.b}/receipt/${rec.receipt_id}`, "See the receipt");
          toast("Installed sequence", async () => {
            try {
              await post(`/api/write/effects/sequence/${rec.bridge_id}/${rec.receipt_id}/uninstall`);
              row.remove(); seqEmpty(); note(sb, `Undone: ${name} was uninstalled.`, "ok"); toast("Undone: sequence uninstalled");
            } catch (e) { toast(`Undo refused: ${fxWhy(e)}`); }
          });
        } catch (e) { note(sb, fxWhy(e), "bad"); }
        busy = false;
      });
    }
    const clearAll = document.querySelector("[data-fx-clear]");
    if (clearAll) clearAll.addEventListener("click", async () => {
      const box = clearAll.closest("details");
      // removes exactly the rows the server says it cleared; returns how many
      const drop = ids => { const gone = new Set(ids || []); box.querySelectorAll("[data-list=recent] > .fxrow").forEach(r => { if (gone.has(r.dataset.op)) r.remove(); }); fxLists(); return gone.size; };
      clearAll.disabled = true;
      try {
        // Hue Bridge UI forgets its record of each clean stop; nothing is sent to a bridge
        const j = await post("/api/write/effects/clear");
        const gone = drop(j.cleared);
        const left = box.querySelectorAll("[data-list=recent] > .fxrow").length;
        toast(gone ? `Cleared ${gone} finished effect${gone === 1 ? "" : "s"}` : "Nothing to clear");
        if (left) note(box, `${left} left: on a bridge Hue Bridge UI does not write.`, "ro");
      } catch (e) { drop((e.info || {}).cleared); note(box, fxWhy(e), "bad"); }  // a refusal still names the rows it cleared first
      clearAll.disabled = false;
    });
    document.querySelectorAll(".fxrow").forEach(r => { wireRow(r); seqWatchLoaded(r); });
  }
  // A sequence that does not loop disarms itself on the bridge. Once it has had time to finish, the open tab asks the
  // read-only sequence listing (no write, no navigation) until the bridge says it stopped AND its op is closed (the
  // server refuses Start while the op is open), then gives the row its Start back. A looping
  // sequence runs until stopped, so nothing is asked. Rows already running when the page opens are watched too.
  const SEQ_ASK_MS = 5000, SEQ_ASKS = 24;
  function seqWatch(row, b, opId, waitS, finished) {
    let asks = 0;
    const ask = async () => {
      if (row.dataset.op !== opId || !row.isConnected) return;  // stopped, undone or uninstalled here meanwhile
      try {
        const r = await fetch(`${BASE}/api/effects/sequences/${b}`, { credentials: "same-origin" });
        const j = r.ok ? await r.json() : null;
        const me = j && (j.sequences || []).find(q => q.receipt_id === row.dataset.rid);
        if (j) fxCount(j.fx_n);
        if (me && !me.running && !me.op_id && row.dataset.op === opId) { finished(); note(row, "Finished on its own.", "ok"); return; }
      } catch (e) { /* asked again below */ }
      if (++asks < SEQ_ASKS) setTimeout(ask, SEQ_ASK_MS);
    };
    setTimeout(ask, Math.max(1000, (waitS + 1) * 1000));
  }
  // a sequence row swaps Start <-> Stop & restore (and its "running" mark) from the response itself
  function seqRowBtn(row, btn, fx, label, opId) {
    if (opId) row.dataset.op = opId; else delete row.dataset.op;
    btn.dataset.fx = fx; btn.textContent = label;
    let mark = row.querySelector(":scope > div:first-child > .fxstate");
    if (opId && !mark) {
      mark = document.createElement("span"); mark.className = "fxstate tone-ok"; mark.textContent = "running";
      row.querySelector(":scope > div:first-child").appendChild(mark);
    } else if (!opId && mark) mark.remove();
  }
  function seqWatchLoaded(row) {
    const btn = row.querySelector('[data-fx="stop"]');
    if (!row.dataset.rid || !row.dataset.op || row.dataset.once === undefined || row.dataset.ro || !btn) return;
    seqWatch(row, row.dataset.b, row.dataset.op, +row.dataset.once || 0, () => seqRowBtn(row, btn, "seqstart", "Start", null));
  }
  function wireRow(row) {
    row.addEventListener("click", async ev => {
      const btn = ev.target.closest("[data-fx]"); if (!btn) return;
      ev.preventDefault();
      if (row.dataset.ro) { note(row, RO_TEXT, "ro"); return; }
      const act = btn.dataset.fx, op = row.dataset.op, b = row.dataset.b;
      const lights = (row.dataset.lights || "").split(",").filter(Boolean);
      const spec = row.dataset.spec ? JSON.parse(row.dataset.spec) : null;
      const seqBtn = (fx, label, opId) => seqRowBtn(row, btn, fx, label, opId);
      btn.disabled = true;
      try {
        if (act === "stop") { note(row, "Stopping and restoring your lights…", "wait");
          if (await fxStop(op, b, lights, spec, row) && row.dataset.rid) seqBtn("seqstart", "Start", null); }
        else if (act === "again") { await fxStart(b, lights, spec, row); }
        else if (act === "restore") { const j = await post(`/api/write/effects/${op}/restore`); fxRowUpdate(row, j); note(row, j.row, "ok"); toast(restoredWords(j.op)); }
        else if (act === "dismiss") { await post(`/api/write/effects/${op}/dismiss`); row.remove(); fxLists(); }
        else if (act === "seqstart") { const j = await post(`/api/write/effects/sequence/${b}/${row.dataset.rid}/start`); note(row, j.row, "ok");
          seqBtn("stop", "Stop & restore", j.op.op_id);
          const sp = (j.op && j.op.spec) || {};
          if (sp.loop === false && j.op.op_id)
            seqWatch(row, b, j.op.op_id, (sp.steps || []).length * (+sp.dwell_s || 0), () => seqBtn("seqstart", "Start", null));
          toast("Sequence started", async () => { if (await fxStop(j.op.op_id, b, j.op.lights, null, row)) seqBtn("seqstart", "Start", null); }, "Undo"); }
        else if (act === "uninstall") {
          note(row, "Uninstalling (a running sequence is stopped and your lights restored first)…", "wait");
          const j = await post(`/api/write/effects/sequence/${b}/${row.dataset.rid}/uninstall`);
          // the uninstall receipt holds deletes, which the writer never reverts (receipt_contains_delete): the toast
          // carries no Undo. The row stays, says so and links the receipt
          const rec = j.receipt;
          record(rec, "Uninstalled sequence");
          delete row.dataset.op;
          const mark = row.querySelector(":scope > div:first-child > .fxstate"); if (mark) mark.remove();
          row.querySelector(".fxacts").remove(); row.classList.add("gone");
          linkNote(row, "Uninstalled.", "ok", `${BASE}/automations/${b}/receipt/${rec.receipt_id}`, "See the receipt");
          toast("Uninstalled sequence");
          return;
        }
      } catch (e) { note(row, fxWhy(e), "bad"); }
      btn.disabled = false;
    });
  }

  // ------------------------------------------------------------------ pins: a Hue Bridge UI preference, never a bridge
  // write. One tap pins or unpins; the button is the state and the undo. Nothing navigates.
  document.addEventListener("click", async ev => {
    const btn = ev.target.closest("button[data-pin]"); if (!btn) return;
    ev.preventDefault();
    if (btn.dataset.ro) { note(holder(btn), RO_TEXT, "ro"); return; }  // the demo house: no pin store to write
    if (btn.dataset.busy) return;  // one request at a time; the button keeps focus (no disabled flip)
    const want = btn.getAttribute("aria-pressed") !== "true", [b, g] = btn.dataset.pin.split("/");
    btn.dataset.busy = "1";
    try {
      const j = await post(`/api/write/pin/${b}/${g}`, { pinned: want });
      btn.setAttribute("aria-pressed", String(j.pinned)); btn.classList.toggle("on", j.pinned);
      btn.querySelector("[data-f=pinword]").textContent = j.pinned ? "Pinned on Home" : "Pin to Home";
      toast(j.pinned ? `Pinned ${j.name} on Home` : `Unpinned ${j.name}`);
    } catch (e) { toast(`Not changed: ${e.message}`); }
    delete btn.dataset.busy;
  });

  // ------------------------------------------------------------------ swatch names
  // a swatch is colour only (its name is in aria-label / title, which a touch user never sees): the picked swatches'
  // names are printed under the row. The add-a-step palette is skipped: its steps list already names each step.
  function palName(pal) {
    if (pal.dataset.pick === "steps") return;
    let out = pal.nextElementSibling;
    if (!out || !out.classList.contains("palname")) {
      out = document.createElement("p"); out.className = "hint palname"; out.setAttribute("aria-live", "polite"); pal.after(out);
    }
    const names = [...pal.querySelectorAll(".pal.on")].map(b => b.dataset.n || b.getAttribute("aria-label") || "").filter(Boolean);
    out.textContent = names.join(", "); out.hidden = !names.length;
  }
  // bubbles after the palette's own handler has toggled the swatch
  document.addEventListener("click", ev => { const pal = ev.target.closest && ev.target.closest(".palette"); if (pal) palName(pal); });

  // ------------------------------------------------------------------ home: filter room/zone tiles by name
  // every typed word must be in the name (the Devices search rule); a hidden tile keeps its data-ls and is painted
  function tileSearch() {
    const box = document.getElementById("tilesearch"); if (!box) return;
    const input = box.querySelector("input"), clr = box.querySelector(".clr"), none = document.getElementById("tilenone");
    const tiles = [...document.querySelectorAll(".tiles > .tile")];
    const run = () => {
      const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
      let n = 0;
      for (const t of tiles) { const ok = words.every(w => (t.dataset.name || "").toLowerCase().includes(w)); t.hidden = !ok; n += ok ? 1 : 0; }
      none.hidden = n > 0 || !words.length; clr.hidden = !input.value;
    };
    input.addEventListener("input", run);
    box.addEventListener("submit", ev => ev.preventDefault());
    clr.addEventListener("click", () => { input.value = ""; run(); input.focus(); });
    run();
  }

  // ------------------------------------------------------------------ pair a bridge (add-on mode, /pair)
  // One background job on the server: the page posts the address, then polls /api/pair each second for the
  // countdown and the result, shown in place. After a pairing the server restarts itself; /health answering with
  // another started_at means the new process (with the bridge) is up, and only then the page loads Home.
  function pairPage(f) {
    const btn = f.querySelector("button[type=submit]"), input = f.querySelector("input[name=address]");
    const n = f.querySelector(".wnote");
    let boot = null, back = false;
    const say = (text, kind) => { n.textContent = text; n.hidden = !text; n.className = "wnote" + (kind ? " " + kind : ""); };
    const busy = on => { btn.disabled = on; input.disabled = on; };
    async function comeBack() {
      back = true;
      try {
        const r = await fetch(BASE + "/health", { credentials: "same-origin", cache: "no-store" });
        if (r.ok) { const h = await r.json(); if (h.started_at && h.started_at !== boot) { location.assign(BASE + "/"); return; } }
      } catch (e) { /* the server is restarting */ }
      setTimeout(comeBack, 1000);
    }
    function show(s) {  // true while the job runs (keep polling)
      if (boot === null) boot = s.started_at;
      else if (s.started_at !== boot) { location.assign(BASE + "/"); return false; }  // restarted between two polls
      const who = s.bridge || "the bridge";
      if (s.state === "checking") { busy(true); say(`Looking for a bridge at ${s.address} ...`); return true; }
      if (s.state === "waiting") { busy(true); say(`Press the round link button on ${who} now. ${s.left_s} s left.`, "ok"); return true; }
      if (s.state === "restarting") {
        busy(true); say(`${s.moved ? `${who} now uses ${s.moved} and keeps its pairing` : `${who} is paired`}. Hue Bridge UI is restarting; this page opens your house when it is back.`, "ok");
        if (!back) comeBack();
        return false;
      }
      busy(false);
      if (s.state === "failed") say(s.message || "Pairing did not finish.", "bad");
      return false;
    }
    async function poll() {
      try {
        const r = await fetch(BASE + "/api/pair", { credentials: "same-origin", cache: "no-store" });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        if (show(await r.json())) setTimeout(poll, 1000);
      } catch (e) { if (!back) setTimeout(poll, 2000); }
    }
    f.addEventListener("submit", async ev => {
      ev.preventDefault();
      busy(true); say("");
      try {
        if (show(await post("/api/write/pair", { address: input.value }))) setTimeout(poll, 1000);
      } catch (e) {
        busy(false);
        say((e.info && e.info.detail) || `Not sent: ${e.message}`, "bad");
        if (e.status === 409) poll();  // a pairing already runs: show it
      }
    });
    poll();
  }

  document.addEventListener("DOMContentLoaded", () => {
    seed();
    tileSearch();
    listen();
    const f = document.getElementById("sceneform"); if (f) sceneEditor(f);
    const pf = document.getElementById("pairform"); if (pf) pairPage(pf);
    window.__hue_bridge_ui = { L, onFrames, ready: true, receipts: JSON.parse(sessionStorage.getItem("hue_bridge_ui.receipts") || "[]"),
      revert: (b, id) => post(`/api/write/revert/${b}/${id}`) };
    addEventListener("pagehide", () => sessionStorage.setItem("hue_bridge_ui.receipts", JSON.stringify(window.__hue_bridge_ui.receipts.slice(-50))));
    programmer();
    effects();
    document.querySelectorAll(".palette").forEach(palName);
  });
})();
