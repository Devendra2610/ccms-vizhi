/* CCMS interface behaviour. Plain JavaScript, no build step; every feature here works against the real app. */
(function () {
  "use strict";
  var reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return [].slice.call((r || document).querySelectorAll(s)); };
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { return null; } }
  function svg(name) { return '<svg class="icon" aria-hidden="true"><use href="#i-' + name + '"></use></svg>'; }
  function esc(t) { return String(t).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }

  /* ---------- Sidebar: collapsible on desktop, drawer on phones ---------- */
  var html = document.documentElement, collapseBtn = $("#sb-collapse"), menuBtn = $("#menu-btn"), scrim = $(".scrim");
  function syncCollapse() {
    var c = html.classList.contains("sb-collapsed");
    if (collapseBtn) { collapseBtn.setAttribute("aria-expanded", String(!c)); collapseBtn.setAttribute("aria-label", c ? "Expand navigation" : "Collapse navigation"); }
  }
  if (collapseBtn) collapseBtn.addEventListener("click", function () {
    html.classList.toggle("sb-collapsed"); store("ccms-sidebar", html.classList.contains("sb-collapsed") ? "collapsed" : null); syncCollapse();
  });
  syncCollapse();
  function drawer(open) {
    document.body.classList.toggle("nav-open", open);
    if (scrim) scrim.hidden = !open;
    if (menuBtn) menuBtn.setAttribute("aria-expanded", String(open));
    if (open) { var first = $(".sb-nav a"); if (first) first.focus(); } else if (menuBtn) menuBtn.focus();
  }
  if (menuBtn) menuBtn.addEventListener("click", function () { drawer(!document.body.classList.contains("nav-open")); });
  $$("[data-drawer-close]").forEach(function (el) { el.addEventListener("click", function () { drawer(false); }); });

  /* ---------- Popovers (notifications, profile) ---------- */
  function popover(btn, panel, onOpen) {
    if (!btn || !panel) return;
    btn.addEventListener("click", function (e) {
      e.stopPropagation();
      var open = panel.hidden;
      closePopovers();
      panel.hidden = !open; btn.setAttribute("aria-expanded", String(open));
      if (open && onOpen) onOpen();
    });
    panel.addEventListener("click", function (e) { e.stopPropagation(); });
  }
  function closePopovers() { $$(".popover").forEach(function (p) { p.hidden = true; }); $$("[aria-haspopup]").forEach(function (b) { b.setAttribute("aria-expanded", "false"); }); }
  document.addEventListener("click", closePopovers);
  popover($("#profile-btn"), $("#profile-menu"));

  /* ---------- Notification centre: the officer's own WhatsApp alerts; read state is saved on the server per officer ---------- */
  var nBtn = $("#notif-btn"), nList = $("#notif-list"), nCount = $("#notif-count"), items = [];
  function renderNotifs() {
    var unread = items.filter(function (n) { return !n.read; }).length;
    if (nCount) { nCount.hidden = !unread; nCount.textContent = unread > 9 ? "9+" : unread; }
    if (nBtn) nBtn.setAttribute("aria-label", "Notifications" + (unread ? ", " + unread + " unread" : ""));
    var all = $("#notif-all"); if (all) all.hidden = !unread;
    if (!nList) return;
    if (!items.length) { nList.innerHTML = '<li class="notif-empty">' + svg("inbox") + "<span>No notifications yet. CCMS sends you a WhatsApp message when a case is assigned to you or a hearing is close; they appear here too.</span></li>"; return; }
    nList.innerHTML = items.map(function (n) {
      var inner = '<span class="n-top"><span class="n-cat ' + n.priority + '">' + (n.priority === "high" ? svg("alert") : svg("info")) + esc(n.category) + '</span><time>' + esc(n.at) + "</time></span><span class=\"n-body\">" + esc(n.body) + "</span>";
      return '<li class="' + (n.read ? "read" : "unread") + '" data-id="' + n.id + '">' + (n.case_id ? '<a href="/cases/' + n.case_id + '">' + inner + "</a>" : "<div>" + inner + "</div>") +
        (n.read ? "" : '<button type="button" class="link-btn n-mark" data-id="' + n.id + '">Mark as read</button>') + "</li>";
    }).join("");
  }
  function markRead(body, ids) {
    items.forEach(function (n) { if (body.all || ids.indexOf(n.id) > -1) n.read = true; }); renderNotifs();
    return fetch("/api/notifications/read", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), keepalive: true })
      .then(function (r) { if (!r.ok) throw new Error(r.status); })
      .catch(function () { toast("Couldn't save the read state. Please try again.", "error"); loadNotifs(); });
  }
  function loadNotifs() {
    if (!nBtn) return;
    fetch("/api/notifications", { credentials: "same-origin" }).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) { items = d.items || []; renderNotifs(); })
      .catch(function () { if (nList) nList.innerHTML = '<li class="notif-empty">' + svg("circle-x") + '<span>Notifications could not be loaded. <button type="button" class="link-btn" id="notif-retry">Try again</button></span></li>';
        var b = $("#notif-retry"); if (b) b.addEventListener("click", loadNotifs); });
  }
  popover(nBtn, $("#notif-panel"));
  if (nList) nList.addEventListener("click", function (e) {
    var m = e.target.closest(".n-mark"); if (m) { markRead({ ids: [+m.dataset.id] }, [+m.dataset.id]); return; }
    var li = e.target.closest("li[data-id]"); if (li && e.target.closest("a")) { var id = +li.dataset.id, n = items.filter(function (x) { return x.id === id; })[0]; if (n && !n.read) markRead({ ids: [id] }, [id]); }
  });
  var allBtn = $("#notif-all"); if (allBtn) allBtn.addEventListener("click", function () { markRead({ all: true }, []); });
  loadNotifs();

  /* ---------- Toasts ---------- */
  function toast(msg, kind) {
    var box = $("#toasts"); if (!box) return;
    var t = document.createElement("div"); t.className = "toast " + (kind || "ok"); t.setAttribute("role", kind === "error" ? "alert" : "status");
    t.innerHTML = svg(kind === "error" ? "circle-x" : "check") + "<span>" + esc(msg) + '</span><button type="button" class="icon-btn toast-x" aria-label="Dismiss">' + svg("close") + "</button>";
    box.appendChild(t); arm(t);
  }
  function arm(t) {
    var x = $(".toast-x", t); function bye() { t.classList.add("leaving"); setTimeout(function () { t.remove(); }, reduce ? 0 : 200); }
    if (x) x.addEventListener("click", bye);
    if (!t.classList.contains("error")) setTimeout(bye, 6000);
  }
  $$(".toast").forEach(arm);

  /* ---------- Confirmation before destructive actions ---------- */
  var dlg = $("#confirm-dialog");
  $$("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (f.dataset.confirmed || !dlg || !dlg.showModal) return;
      e.preventDefault(); e.stopImmediatePropagation();
      $("#confirm-title").textContent = f.dataset.confirmTitle || "Are you sure?";
      $("#confirm-text").textContent = f.dataset.confirm;
      $("#confirm-ok").textContent = f.dataset.confirmOk || "Confirm";
      dlg.returnValue = ""; dlg.showModal();
      dlg.addEventListener("close", function once() {
        dlg.removeEventListener("close", once);
        if (dlg.returnValue === "ok") { f.dataset.confirmed = "1"; if (f.requestSubmit) f.requestSubmit(); else f.submit(); }
      });
    }, true);
  });

  /* ---------- Command menu (Ctrl+K) and the / search shortcut ---------- */
  var pal = $("#palette"), pq = $("#palette-q"), plist = $("#palette-list"), sel = 0, opts = [];
  var pages = $$(".sb-nav a").map(function (a) { return { label: a.dataset.label, href: a.getAttribute("href"), icon: (a.querySelector("use") || { getAttribute: function () { return "#i-dashboard"; } }).getAttribute("href").slice(3) }; });
  pages.push({ label: "Dashboard: where days are lost", href: "/dashboard?view=days", icon: "activity" }, { label: "Dashboard: what went wrong, and the fixes", href: "/dashboard?view=evidence", icon: "history" });
  function renderPalette() {
    var q = pq.value.trim().toLowerCase();
    opts = pages.filter(function (p) { return !q || p.label.toLowerCase().indexOf(q) > -1; });
    if (q) opts.unshift({ label: "Search cases for “" + pq.value.trim() + "”", href: "/cases?q=" + encodeURIComponent(pq.value.trim()), icon: "search" });
    sel = Math.min(sel, Math.max(0, opts.length - 1));
    plist.innerHTML = opts.length ? opts.map(function (o, i) { return '<li role="option" id="po' + i + '" aria-selected="' + (i === sel) + '"><a href="' + o.href + '">' + svg(o.icon) + "<span>" + esc(o.label) + "</span></a></li>"; }).join("")
      : '<li class="palette-empty">No page matches. Press Enter to search cases.</li>';
    pq.setAttribute("aria-activedescendant", opts.length ? "po" + sel : "");
  }
  function openPalette() { if (!pal || !pal.showModal) return; pq.value = ""; sel = 0; renderPalette(); pal.showModal(); pq.focus(); }
  if (pq) {
    pq.addEventListener("input", function () { sel = 0; renderPalette(); });
    pq.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { sel = Math.min(opts.length - 1, sel + 1); renderPalette(); e.preventDefault(); }
      else if (e.key === "ArrowUp") { sel = Math.max(0, sel - 1); renderPalette(); e.preventDefault(); }
      else if (e.key === "Enter") { e.preventDefault(); var o = opts[sel]; location.href = o ? o.href : "/cases?q=" + encodeURIComponent(pq.value.trim()); }
    });
    pal.addEventListener("click", function (e) { if (e.target === pal) pal.close(); });
  }
  document.addEventListener("keydown", function (e) {
    var typing = /INPUT|TEXTAREA|SELECT/.test((e.target || {}).tagName || "") || e.target.isContentEditable;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
    else if (e.key === "/" && !typing) { var s = $("#q"); if (s) { e.preventDefault(); s.focus(); s.select(); } }
    else if (e.key === "Escape") { closePopovers(); if (document.body.classList.contains("nav-open")) drawer(false); hideTip(); }
  });

  /* ---------- Chart tooltips ---------- */
  var tip = $("#tip");
  function showTip(el, x, y) { tip.textContent = el.getAttribute("data-tip"); tip.style.display = "block"; var r = tip.getBoundingClientRect();
    tip.style.left = Math.min(x + 12, innerWidth - r.width - 8) + "px"; tip.style.top = Math.max(8, y - r.height - 10) + "px"; }
  function hideTip() { if (tip) tip.style.display = "none"; }
  $$("[data-tip]").forEach(function (el) {
    el.addEventListener("mousemove", function (e) { showTip(el, e.clientX, e.clientY); });
    el.addEventListener("mouseleave", hideTip);
    el.addEventListener("focus", function () { var r = el.getBoundingClientRect(); showTip(el, r.left + 20, r.top); });
    el.addEventListener("blur", hideTip);
  });

  /* ---------- Tabs on the case page: sections marked data-tab become a tab list ---------- */
  $$("[data-tabs]").forEach(function (host) {
    var panels = $$(":scope > [data-tab]", host); if (panels.length < 2) return;
    var list = document.createElement("div"); list.className = "tabs"; list.setAttribute("role", "tablist"); list.setAttribute("aria-label", host.dataset.tabs);
    var btns = panels.map(function (p, i) {
      var b = document.createElement("button"); b.type = "button"; b.setAttribute("role", "tab"); b.id = "tab-" + p.id; b.setAttribute("aria-controls", p.id);
      b.innerHTML = (p.dataset.icon ? svg(p.dataset.icon) : "") + "<span>" + esc(p.dataset.tab) + "</span>" + (p.dataset.count ? '<span class="tab-count">' + esc(p.dataset.count) + "</span>" : "");
      p.setAttribute("role", "tabpanel"); p.setAttribute("aria-labelledby", b.id); p.tabIndex = 0;
      b.addEventListener("click", function () { select(i, true); });
      b.addEventListener("keydown", function (e) { var d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0; if (d) { e.preventDefault(); select((i + d + panels.length) % panels.length, true); btns[(i + d + panels.length) % panels.length].focus(); } });
      list.appendChild(b); return b;
    });
    host.insertBefore(list, panels[0]);
    function select(i, push) {
      panels.forEach(function (p, j) { p.hidden = j !== i; btns[j].setAttribute("aria-selected", String(j === i)); btns[j].tabIndex = j === i ? 0 : -1; });
      if (push && history.replaceState) history.replaceState(null, "", "#" + panels[i].id);
    }
    var start = 0, h = location.hash.slice(1);
    panels.forEach(function (p, i) { if (p.id === h || (h && p.querySelector("#" + CSS.escape(h)))) start = i; });
    select(start, false);
  });

  /* ---------- Show more / Show less (dashboard previews and the case history) ---------- */
  function collapsible(rows, anchor, o) {
    var total = rows.length; if (total <= o.first + 2) return;
    var shown = o.first;
    var bar = document.createElement("div"); bar.className = "more-bar";
    bar.innerHTML = '<span class="more-count" aria-live="polite"></span><button type="button" class="btn-secondary more-btn"></button><button type="button" class="btn-ghost less-btn">Show less</button>';
    var count = $(".more-count", bar), more = $(".more-btn", bar), less = $(".less-btn", bar);
    anchor.parentNode.insertBefore(bar, o.fromEnd ? anchor : anchor.nextSibling);
    function render(from) {
      rows.forEach(function (r, i) {
        var vis = o.fromEnd ? i >= total - shown : i < shown; r.hidden = !vis;
        if (vis && from !== undefined && !reduce && (o.fromEnd ? i < total - from : i >= from)) { r.classList.remove("reveal"); void r.offsetWidth; r.classList.add("reveal"); }
      });
      var left = total - shown, n = Math.min(o.step, left);
      count.textContent = "Showing " + shown + " of " + total + " " + o.noun;
      more.hidden = left <= 0; more.textContent = o.fromEnd ? "Show " + n + " earlier" : "Show " + n + " more";
      less.hidden = shown <= o.first;
    }
    more.addEventListener("click", function () { var b = shown; shown = Math.min(total, shown + o.step); render(b); });
    less.addEventListener("click", function () { shown = o.first; render(); if (anchor.getBoundingClientRect().top < 0) anchor.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" }); });
    render();
  }
  $$("ol[data-collapse]").forEach(function (ol) {
    collapsible([].slice.call(ol.children), ol, { first: +(ol.dataset.first || 8), step: 10, fromEnd: ol.dataset.collapse === "end", noun: ol.dataset.noun || "items" });
  });

  /* ---------- Enterprise tables: search, sort, columns, page size, pagination, CSV export ---------- */
  function cellText(td) { return (td ? td.innerText : "").replace(/\s+/g, " ").trim(); }
  var months = { Jan: 0, Feb: 1, Mar: 2, Apr: 3, May: 4, Jun: 5, Jul: 6, Aug: 7, Sep: 8, Oct: 9, Nov: 10, Dec: 11 };
  function sortKey(t) {
    var d = /^(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{4})/.exec(t);
    if (d) return { n: Date.UTC(+d[3], months[d[2]], +d[1]) };
    var n = t.replace(/,/g, "").match(/^-?\d+(\.\d+)?/); if (n && /^[\d,.\s%−-]+$/.test(t.replace(/[a-z ]+$/i, ""))) return { n: parseFloat(n[0]) };
    var o = /overdue (\d+)d/i.exec(t); if (o) return { n: -1000 - +o[1] };
    if (/today/i.test(t)) return { n: 0 }; if (/tomorrow/i.test(t)) return { n: 1 }; var k = /in (\d+) days/i.exec(t); if (k) return { n: +k[1] };
    if (t === "—" || t === "") return { n: Infinity, s: "" };
    return { s: t.toLowerCase() };
  }
  $$("table[data-noun]").forEach(function (t, ti) {
    if (!t.tBodies.length || !t.tHead) return;
    var rows = [].slice.call(t.tBodies[0].rows), noun = t.dataset.noun;
    if (t.dataset.mode === "preview") { collapsible(rows, t.closest(".table-wrap") || t, { first: 10, step: rows.length > 100 ? 25 : 10, fromEnd: false, noun: noun }); return; }
    if (rows.length <= 10 && t.dataset.mode !== "full") return;
    var wrap = t.closest(".table-wrap") || t, heads = [].slice.call(t.tHead.rows[0].cells);
    var state = { q: "", size: 10, page: 0, col: -1, dir: 1, hidden: {} };
    var key = "ccms-cols-" + location.pathname + "-" + ti; try { state.hidden = JSON.parse(store(key) || "{}"); } catch (e) {}
    var bar = document.createElement("div"); bar.className = "table-tools";
    bar.innerHTML = '<label class="tt-search">' + svg("search") + '<span class="sr-only">Search these ' + esc(noun) + '</span><input type="search" placeholder="Search ' + esc(noun) + '"></label>' +
      '<span class="tt-count" aria-live="polite"></span>' +
      '<div class="tt-cols"><button type="button" class="btn-secondary" aria-haspopup="true" aria-expanded="false">' + svg("columns") + "<span>Columns</span></button>" +
      '<div class="popover tt-menu" hidden><p>Show columns</p>' + heads.map(function (h, i) { var n = cellText(h) || "Due"; return '<label><input type="checkbox" data-col="' + i + '"' + (state.hidden[i] ? "" : " checked") + "> " + esc(n) + "</label>"; }).join("") + "</div></div>" +
      '<button type="button" class="btn-secondary tt-export">' + svg("download") + "<span>Export CSV</span></button>";
    wrap.parentNode.insertBefore(bar, wrap);
    var pager = document.createElement("div"); pager.className = "pager";
    pager.innerHTML = '<label>Rows per page <select>' + [10, 25, 50, 100].map(function (n) { return "<option>" + n + "</option>"; }).join("") + "</select></label>" +
      '<span class="pg-info"></span><button type="button" class="icon-btn pg-prev" aria-label="Previous page">' + svg("chev-left") + '</button><button type="button" class="icon-btn pg-next" aria-label="Next page">' + svg("chev-right") + "</button>";
    wrap.parentNode.insertBefore(pager, wrap.nextSibling);
    var search = $("input", bar), count = $(".tt-count", bar), colsBtn = $(".tt-cols > button", bar), menu = $(".tt-menu", bar);
    heads.forEach(function (h, i) {
      if (!cellText(h)) return;
      h.setAttribute("aria-sort", "none");
      var label = h.innerHTML; h.innerHTML = '<button type="button" class="th-sort">' + label + '<span class="sort-ic">' + svg("sort") + "</span></button>";
      $("button", h).addEventListener("click", function () { state.dir = state.col === i ? -state.dir : 1; state.col = i; state.page = 0; apply(); });
    });
    function filtered() {
      var q = state.q.toLowerCase(), list = rows.filter(function (r) { return !q || cellText(r).toLowerCase().indexOf(q) > -1; });
      if (state.col > -1) list.sort(function (a, b) {
        var x = sortKey(cellText(a.cells[state.col])), y = sortKey(cellText(b.cells[state.col]));
        var r = (x.n !== undefined && y.n !== undefined) ? (x.n === y.n ? 0 : x.n < y.n ? -1 : 1) : String(x.s || x.n).localeCompare(String(y.s || y.n), undefined, { numeric: true });
        return r * state.dir;
      });
      return list;
    }
    function apply() {
      var list = filtered(), pages = Math.max(1, Math.ceil(list.length / state.size)); state.page = Math.min(state.page, pages - 1);
      var from = state.page * state.size, to = Math.min(list.length, from + state.size);
      rows.forEach(function (r) { r.hidden = true; });
      list.forEach(function (r) { t.tBodies[0].appendChild(r); });
      list.slice(from, to).forEach(function (r) { r.hidden = false; });
      heads.forEach(function (h, i) { if (h.hasAttribute("aria-sort")) { h.setAttribute("aria-sort", state.col === i ? (state.dir > 0 ? "ascending" : "descending") : "none");
        var ic = h.querySelector(".sort-ic"); if (ic) ic.innerHTML = svg(state.col === i ? (state.dir > 0 ? "up" : "down") : "sort"); } });
      [].slice.call(t.rows).forEach(function (r) { [].slice.call(r.cells).forEach(function (c, i) { c.hidden = !!state.hidden[i]; }); });
      count.textContent = state.q ? list.length + " of " + rows.length + " " + noun + " match" : rows.length + " " + noun;
      $(".pg-info", pager).textContent = list.length ? (from + 1) + "–" + to + " of " + list.length : "No " + noun + " match “" + state.q + "”";
      $(".pg-prev", pager).disabled = state.page === 0; $(".pg-next", pager).disabled = state.page >= pages - 1;
      var empty = t.tBodies[0].querySelector(".no-match");
      if (!list.length && !empty) { var tr = document.createElement("tr"); tr.className = "no-match"; tr.innerHTML = '<td colspan="' + heads.length + '"><div class="empty">No ' + esc(noun) + ' match “' + esc(state.q) + '”. <button type="button" class="link-btn clear-q">Clear search</button></div></td>'; t.tBodies[0].appendChild(tr);
        $(".clear-q", tr).addEventListener("click", function () { search.value = ""; state.q = ""; apply(); search.focus(); }); }
      else if (list.length && empty) empty.remove();
    }
    var timer; search.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(function () { state.q = search.value.trim(); state.page = 0; apply(); }, 120); });
    $("select", pager).addEventListener("change", function (e) { state.size = +e.target.value; state.page = 0; apply(); });
    $(".pg-prev", pager).addEventListener("click", function () { state.page--; apply(); });
    $(".pg-next", pager).addEventListener("click", function () { state.page++; apply(); });
    colsBtn.addEventListener("click", function (e) { e.stopPropagation(); var open = menu.hidden; closePopovers(); menu.hidden = !open; colsBtn.setAttribute("aria-expanded", String(open)); });
    menu.addEventListener("click", function (e) { e.stopPropagation(); });
    menu.addEventListener("change", function (e) { var i = e.target.dataset.col; if (e.target.checked) delete state.hidden[i]; else state.hidden[i] = 1; store(key, JSON.stringify(state.hidden)); apply(); });
    $(".tt-export", bar).addEventListener("click", function () {
      var list = filtered(), vis = heads.map(function (h, i) { return !state.hidden[i]; });
      var lines = [heads.filter(function (h, i) { return vis[i]; }).map(function (h) { return cellText(h) || "Due"; })].concat(list.map(function (r) { return [].slice.call(r.cells).filter(function (c, i) { return vis[i]; }).map(cellText); }));
      var csv = lines.map(function (l) { return l.map(function (v) { return '"' + String(v).replace(/"/g, '""') + '"'; }).join(","); }).join("\r\n");
      var a = document.createElement("a"); a.href = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" }));
      a.download = "ccms-" + (document.title.split("|")[0].trim().toLowerCase().replace(/[^a-z0-9]+/g, "-")) + "-" + noun + ".csv"; document.body.appendChild(a); a.click(); a.remove();
      toast("Exported " + list.length + " " + noun + " to CSV.");
    });
    apply();
  });

  /* ---------- Loading states: the button that sent a form says what is happening ---------- */
  $$("form").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (e.defaultPrevented) return;
      var btn = e.submitter || f.querySelector("button[type=submit]");
      if (f.dataset.busy) { e.preventDefault(); return; }
      f.dataset.busy = "1";
      if (!btn) return;
      var label = btn.dataset.busy || (f.method === "get" ? "Loading" : "Saving");
      setTimeout(function () {
        btn.disabled = true; btn.classList.add("is-busy"); btn.setAttribute("aria-busy", "true");
        if (btn.classList.contains("pick")) {
          // Role cards keep their size: only the reserved status line changes, and every other sign-in button waits.
          $$("button.pick, .off-btn, .uid-form button").forEach(function (o) { if (o !== btn) o.disabled = true; });
        } else if (btn.classList.contains("sb-link")) { var s = btn.querySelector("span"); if (s) s.textContent = label + "…"; }
        else { btn.dataset.label = btn.textContent; btn.innerHTML = '<span class="spinner" aria-hidden="true"></span>' + esc(label) + "…"; }
      }, 0);
      if (f.action.indexOf("/ask") > -1) {
        var sk = document.createElement("div"); sk.className = "answer-skeleton"; sk.setAttribute("role", "status");
        sk.innerHTML = '<p class="sk-label">Reading this case\'s history and asking the AI service. This usually takes about 10 seconds.</p><span class="sk-line"></span><span class="sk-line"></span><span class="sk-line short"></span>';
        f.parentNode.insertBefore(sk, f.nextSibling);
      }
    });
  });
  addEventListener("pageshow", function (e) { if (e.persisted) location.reload(); });

  /* ---------- Message log (CCMS cell outbox): search, type filter, show more / less, expandable long messages ---------- */
  $$("[data-log]").forEach(function (log) {
    var items = $$(".msg", log), q = $("[data-log-q]", log), type = $("[data-log-type]", log), count = $("[data-log-count]", log), empty = $("[data-log-empty]", log);
    var first = 10, shown = first, noun = log.dataset.noun || "items";
    var bar = document.createElement("div"); bar.className = "more-bar";
    bar.innerHTML = '<span class="more-count" aria-live="polite"></span><button type="button" class="btn-secondary more-btn"></button><button type="button" class="btn-ghost less-btn">Show less</button>';
    $(".msg-list", log).after(bar);
    function apply() {
      var qq = q.value.trim().toLowerCase(), tt = type.value;
      var hits = items.filter(function (li) { var ok = (!tt || li.dataset.type === tt) && (!qq || li.dataset.search.indexOf(qq) > -1); li.hidden = true; return ok; });
      hits.slice(0, shown).forEach(function (li) { li.hidden = false; });
      count.textContent = (qq || tt) ? hits.length + " of " + items.length + " " + noun + " match" : items.length + " " + noun;
      empty.hidden = hits.length > 0;
      var left = hits.length - Math.min(shown, hits.length);
      $(".more-count", bar).textContent = hits.length ? "Showing " + Math.min(shown, hits.length) + " of " + hits.length : "";
      $(".more-btn", bar).hidden = left <= 0; $(".more-btn", bar).textContent = "Show " + Math.min(10, left) + " more";
      $(".less-btn", bar).hidden = shown <= first;
      clampCheck();
    }
    function clampCheck() { items.forEach(function (li) { if (li.hidden) return; var b = $(".msg-body", li), m = $(".msg-more", li);
      if (!li.classList.contains("open")) m.hidden = b.scrollHeight <= b.clientHeight + 1; }); }
    log.addEventListener("click", function (e) { var m = e.target.closest(".msg-more"); if (!m) return; var li = m.closest(".msg");
      li.classList.toggle("open"); m.textContent = li.classList.contains("open") ? "Show less" : "Show full message"; });
    var t; q.addEventListener("input", function () { clearTimeout(t); t = setTimeout(function () { shown = first; apply(); }, 120); });
    type.addEventListener("change", function () { shown = first; apply(); });
    $(".more-btn", bar).addEventListener("click", function () { shown += 10; apply(); });
    $(".less-btn", bar).addEventListener("click", function () { shown = first; apply(); if (log.getBoundingClientRect().top < 0) log.scrollIntoView({ block: "start" }); });
    addEventListener("resize", clampCheck);
    apply();
  });

  /* ---------- Officer directory on the sign-in page ---------- */
  var dq = $("#dir-q"), dd = $("#dir-dept");
  if (dq && dd) {
    var groups = $$("#dir-list details.acc"), dcount = $("#dir-count"), dempty = $("#dir-empty"), total = $$("#dir-list li").length;
    function filterDir() {
      var q = dq.value.trim().toLowerCase(), dep = dd.value, shown = 0, depts = 0;
      groups.forEach(function (g) {
        var inDept = !dep || g.dataset.dept === dep, n = 0;
        $$("li", g).forEach(function (li) { var ok = inDept && (!q || li.dataset.search.indexOf(q) > -1 || g.dataset.dept.toLowerCase().indexOf(q) > -1); li.hidden = !ok; if (ok) n++; });
        g.hidden = !n; if (n) { shown += n; depts++; }
        g.open = !!n && (!!q || !!dep);
      });
      dempty.hidden = shown > 0;
      dcount.textContent = (q || dep) ? shown + " of " + total + " officers match, in " + depts + " department" + (depts === 1 ? "" : "s") : total + " officers in " + groups.length + " departments";
    }
    var dt; dq.addEventListener("input", function () { clearTimeout(dt); dt = setTimeout(filterDir, 100); });
    dd.addEventListener("change", filterDir);
  }
})();
