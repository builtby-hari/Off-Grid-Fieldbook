// Windows add-on for the shell (app/web/index.html). The Windows server loads this right after the
// shell's own script; the Mac app never loads it. It does three things the Mac window does natively:
//   1. Adds the Ask tab (ask.html in this folder).
//   2. Starts the wiki library reader (kiwix-serve) when Learn, the wiki or Ask is opened.
//   3. Answers the shell's "native" messages (window.webkit...) that only exist in the Mac window.
"use strict";
(() => {
  if (typeof FRAMES === "undefined" || typeof TABS === "undefined") return;
  const $ = s => document.querySelector(s);
  const post = (url, body) => fetch(url, { method: "POST", headers: { "X-OffGrid": "1", "Content-Type": "application/json" }, body: JSON.stringify(body || {}) })
    .then(r => r.json());

  // ---------- 1. the Ask tab ----------
  FRAMES.ask = "/win/ask.html";
  TABS.push("ask");
  const sec = document.createElement("section"); sec.id = "s-ask"; sec.className = "frame";
  $("main").append(sec);
  const btn = UI.el("button", { class: "tab", "data-tab": "ask" }, UI.el("i", {}, "?"), "Ask");
  const learn = $('nav .tab[data-tab="learn"]');
  if (learn) learn.after(btn); else $("nav .grow").before(btn);
  const fixTitle = () => { if (/^#ask\b/.test(location.hash)) document.title = "Off-Grid Fieldbook · Ask"; };

  // ---------- 2. the library reader, on demand ----------
  let starting = null;
  const startLibrary = () => starting || (starting = post("/api/kiwix/start").finally(() => { starting = null; }));
  const wikiMsg = t => { const m = $("#wikiMsg"); if (m && !$("#wikiHost iframe")) m.textContent = t; };
  function onRoute() {
    fixTitle();
    const tab = location.hash.replace(/^#/, "").split(/[/?]/)[0];
    if (tab === "learn" || tab === "ask") startLibrary().catch(() => {});      // warm it up; nothing waits on it
    if (tab === "wiki" && !(M.zims || []).length)                                  // the shell says "No library files": say why
      fetch("/api/kiwix/status", { cache: "no-store" }).then(r => r.json()).then(st => wikiMsg(st.message)).catch(() => {});
  }
  addEventListener("hashchange", onRoute);
  setTimeout(onRoute, 0);
  setTimeout(fixTitle, 1500);

  // ---------- 3. what the Mac window does natively ----------
  if (!window.webkit) window.webkit = { messageHandlers: { offgrid: { postMessage(msg) {
    msg = msg || {};
    if (msg.action === "kiwix") {
      startLibrary().then(st => { if (st.url) window.onKiwix(st.url); else wikiMsg(st.message); })
        .catch(() => wikiMsg("Fieldbook's local server is not answering."));
    } else if ((msg.action === "openFile" || msg.action === "reveal") && msg.path) {
      window.open(msg.path, "_blank", "noopener");
    } else if (msg.action === "openBrowser" && msg.url) {
      window.open(msg.url, "_blank", "noopener");
    }
  } } } };
})();
