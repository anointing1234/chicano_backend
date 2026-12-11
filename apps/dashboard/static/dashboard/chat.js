/*
 * Live chat (Dashboard → Live chat). Progressive enhancement over plain form posts:
 *   · replies send without reloading and show at once (greyed until the server has them)
 *   · Enter sends, Shift+Enter new line; the box grows with the text; quick replies fill it
 *   · while you type, the visitor's page shows typing dots (one signal every 3 s at most)
 *   · new messages arrive every 3 s; a soft chime and the tab title flag a visitor's message
 *   · the inbox list on the left refreshes itself (data-poll in dashboard.js)
 */
(function () {
  "use strict";
  var conv = document.getElementById("wc-conv");
  var baseTitle = document.title;
  var unseen = 0;

  function csrf() { var m = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/); var i = document.querySelector("input[name=csrfmiddlewaretoken]"); return m ? decodeURIComponent(m[1]) : (i ? i.value : ""); }
  function post(url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "X-CSRFToken": csrf(), "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" }, body: body || "" });
  }

  // A short two-note chime made on the fly (no audio file). Browsers only allow it after the first click on the page.
  var audio = null;
  function chime() {
    try {
      audio = audio || new (window.AudioContext || window.webkitAudioContext)();
      [[880, 0], [1318.5, 0.12]].forEach(function (n) {
        var o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime + n[1];
        o.type = "sine"; o.frequency.value = n[0];
        g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(0.12, t + 0.02); g.gain.exponentialRampToValueAtTime(0.0001, t + 0.35);
        o.connect(g); g.connect(audio.destination); o.start(t); o.stop(t + 0.4);
      });
    } catch (e) { /* no sound: fine */ }
  }
  function flagTitle() { unseen += 1; document.title = "(" + unseen + ") " + baseTitle; }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { unseen = 0; document.title = baseTitle; } });

  // Inbox list: chime when a chat gains unread messages (new chats included), even with no chat open.
  var list = document.getElementById("wc-list");
  function unreadTotal() { var n = 0; if (list) list.querySelectorAll(".wc-unread").forEach(function (b) { n += parseInt(b.textContent, 10) || 0; }); return n; }
  if (list) {
    var known = unreadTotal();
    new MutationObserver(function () { var now = unreadTotal(); if (now > known) { chime(); if (document.hidden) flagTitle(); } known = now; }).observe(list, { childList: true, subtree: true });
  }

  if (!conv) return;
  var thread = document.getElementById("wc-thread");
  var form = document.getElementById("wc-composer");
  var text = document.getElementById("wc-text");
  var err = document.getElementById("wc-err");
  var dot = document.getElementById("wc-dot");
  var presence = document.getElementById("wc-presence");
  var last = parseInt(conv.getAttribute("data-last"), 10) || 0;
  var busy = false;

  function nearBottom() { return thread.scrollHeight - thread.scrollTop - thread.clientHeight < 120; }
  function toBottom(smooth) { thread.style.scrollBehavior = smooth ? "" : "auto"; thread.scrollTop = thread.scrollHeight; thread.style.scrollBehavior = ""; }
  toBottom(false);

  function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    fetch(conv.getAttribute("data-messages") + "?after=" + last, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        if (d.count) {
          var stick = nearBottom();
          thread.querySelectorAll(".wmsg.pending").forEach(function (p) { p.remove(); });   // the server's copy replaces ours
          thread.insertAdjacentHTML("beforeend", d.html);
          last = d.lastId;
          if (stick) toBottom(true);
          if (d.visitor) { chime(); if (document.hidden) flagTitle(); }
        }
        if (dot) dot.classList.toggle("on", d.online && d.status === "open");
        if (presence) presence.textContent = d.status === "closed" ? "Chat ended" : (d.online ? "On the website now" : "Away from the page");
        if (d.status !== conv.getAttribute("data-status")) location.reload();      // ended or reopened elsewhere
      })
      .catch(function () { /* try again next tick */ })
      .then(function () { busy = false; });
  }
  setInterval(refresh, 3000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });

  if (!form) return;
  function grow() { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 140) + "px"; }
  var lastTyping = 0;
  text.addEventListener("input", function () {
    grow();
    if (err) err.textContent = "";
    var now = Date.now();
    if (text.value.trim() && now - lastTyping > 3000) { lastTyping = now; post(conv.getAttribute("data-typing")).catch(function () {}); }
  });
  text.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event("submit", { cancelable: true })); }
  });
  form.querySelectorAll("[data-quick]").forEach(function (b) {
    b.addEventListener("click", function () { text.value = b.getAttribute("data-quick"); grow(); text.focus(); text.setSelectionRange(text.value.length, text.value.length); text.dispatchEvent(new Event("input")); });
  });

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    e.stopImmediatePropagation();          // dashboard.js would lock the button for a full page post
    var value = text.value.trim();
    if (!value) { text.focus(); return; }
    var bubble = document.createElement("div");
    bubble.className = "wmsg agent pending";
    bubble.innerHTML = '<div class="wmsg-bubble"></div><div class="wmsg-meta">Sending…</div>';
    bubble.firstChild.textContent = value;
    thread.appendChild(bubble);
    toBottom(true);
    text.value = ""; grow(); text.focus();
    post(conv.getAttribute("data-reply"), "text=" + encodeURIComponent(value))
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok) throw new Error(res.d && res.d.error);
        var take = document.querySelector("[data-take]"), owner = document.getElementById("wc-owner");
        if (take) take.remove();                                   // the first reply takes the chat
        if (owner && /Not taken/.test(owner.textContent)) owner.lastChild.textContent = "Handled by you";
        refresh();
      })
      .catch(function (x) {
        bubble.classList.remove("pending"); bubble.classList.add("failed");
        bubble.lastChild.textContent = "Not sent. Tap to put it back in the box.";
        bubble.style.cursor = "pointer";
        bubble.addEventListener("click", function () { text.value = value; grow(); bubble.remove(); text.focus(); }, { once: true });
        if (err) err.textContent = (x && x.message) || "Couldn't send. Check your connection.";
      });
  }, true);
  grow();
  text.focus({ preventScroll: true });
})();
