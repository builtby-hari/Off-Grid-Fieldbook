// Windows add-on for the Map screen (app/web/map/index.html). The Windows server loads it after the
// map's own script; the Mac app never loads it. While there is no map yet (a pack can take a while to
// download or build), it says so plainly over the map area, lists where it is looking, and picks the
// map up on its own when one appears: no restart, no reload by hand.
"use strict";
(() => {
  const $ = s => document.querySelector(s);
  const get = u => fetch(u, { cache: "no-store" }).then(r => r.ok ? r.json() : null).catch(() => null);
  let shown = null, box = null;

  async function maps() {
    const [list, packs] = await Promise.all([get("/maps/maps.json"), get("/api/packs")]);
    const ready = (packs || []).filter(p => p.parts && p.parts.basemap);
    return { n: (list || []).length + ready.length, names: (list || []).concat(ready.map(p => p.name + (p.level ? " (" + p.level + ")" : ""))) };
  }
  function waiting(roots, note) {
    if (!box) {
      box = document.createElement("div");
      box.setAttribute("role", "status");
      box.style.cssText = "position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:24px;z-index:5;pointer-events:none";
      const host = $("#map"); (host || document.body).append(box);
      if (host && getComputedStyle(host).position === "static") host.style.position = "relative";
    }
    box.innerHTML = "";
    const card = document.createElement("div");
    card.className = "card"; card.style.cssText = "max-width:440px;pointer-events:auto;gap:8px";
    const h = document.createElement("b"); h.textContent = "No offline maps yet";
    const p = document.createElement("div"); p.textContent = (note ? note + " " : "If a map is downloading or being built, ") + "It appears here automatically when it is ready: no restart needed. My Place, Learn, Ask and the rest work meanwhile.";
    const w = document.createElement("small"); w.className = "muted"; w.textContent = roots && roots.length ? "Looking in: " + roots.join(", ") : "";
    const b = document.createElement("button"); b.className = "btn ghost"; b.type = "button"; b.textContent = "Get maps";
    b.onclick = () => (window.UI && UI.go ? UI.go("setup") : (location.hash = "setup"));
    card.append(h, p, w, b); box.append(card);
    const say = () => { const e = $("#err"); if (e) e.textContent = "No offline maps yet." + (note ? " " + note : ""); };
    say(); setTimeout(say, 800);       // the map's own script may answer later with its Mac wording
  }
  async function check() {
    const m = await maps();
    if (shown === null) {
      shown = m.n;
      if (!m.n) { const s = await get("/api/setup/status"); waiting((s && s.packRoots) || [], (s && s.mapsNote) || ""); }
      return;
    }
    if (m.n > shown) {
      if (shown === 0) return location.reload();            // the first map arrived: open it
      shown = m.n;
      const e = $("#err"); if (e) { e.textContent = "A new map is ready. "; const b = document.createElement("button"); b.className = "btn"; b.type = "button"; b.textContent = "Show it"; b.onclick = () => location.reload(); e.append(b); }
    }
  }
  check(); setInterval(check, 15000);
})();
