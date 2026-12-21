// The chat list keeps its place (BW-49): on a phone, opening a chat replaces the list, and coming
// back would otherwise start at the top. The position lives in this tab's sessionStorage only.
(function () {
  "use strict";
  var KEY = "wingman.chat-list.scroll";

  document.addEventListener("click", function (event) {
    var row = event.target.closest && event.target.closest(".chat-row");
    if (row) sessionStorage.setItem(KEY, String(window.scrollY));
  });

  function restore() {
    var saved = sessionStorage.getItem(KEY);
    if (saved === null || !document.querySelector(".desk.mode-list")) return;
    sessionStorage.removeItem(KEY);
    // After htmx has done its own scroll-to-top for the boosted page.
    requestAnimationFrame(function () { window.scrollTo(0, Number(saved) || 0); });
  }

  document.addEventListener("DOMContentLoaded", restore);
  document.addEventListener("htmx:afterSettle", restore);
})();

// A chat opens at its newest message (BW-50), unless the owner asked for earlier ones.
(function () {
  "use strict";

  var stayPut = false;

  function scroller(thread) {
    var pane = thread.closest(".pane-chat");
    return pane && getComputedStyle(pane).overflowY === "auto" ? pane : document.documentElement;
  }

  function toNewest() {
    var thread = document.getElementById("thread");
    if (!thread || !thread.offsetParent) return; // no chat open, or a phone showing the list
    if (/[?&]messages=/.test(location.search)) return;
    if (stayPut) { stayPut = false; return; }
    var box = scroller(thread);
    requestAnimationFrame(function () {
      if (box === document.documentElement) window.scrollTo(0, box.scrollHeight);
      else box.scrollTop = box.scrollHeight;
    });
  }

  // The simulator refreshes its thread every 2 s (BW-54): follow new messages only when the
  // reader is already at the newest, so scrolling back to read isn't undone by the refresh.
  document.addEventListener("htmx:beforeSwap", function (event) {
    var thread = document.getElementById("thread");
    if (!thread || event.detail.target !== thread) return;
    var box = scroller(thread);
    var gap = box.scrollHeight - box.scrollTop - box.clientHeight;
    var polled = event.detail.requestConfig && event.detail.requestConfig.verb === "get";
    stayPut = polled && gap > 80;
  });

  document.addEventListener("DOMContentLoaded", toNewest);
  document.addEventListener("htmx:afterSettle", toNewest);
})();

// The chat info panel (BW-53). The header's ⓘ opens it: on laptops a column that stays open
// between chats until it is closed (a cookie tells the server, so the next chat renders it open),
// on phones and tablets a full-screen sheet over the chat. Escape or ✕ closes it, and focus goes
// back to the ⓘ button.
(function () {
  "use strict";
  var LAPTOP = window.matchMedia("(min-width: 1100px)");
  var COOKIE = "chat_info";

  function desk() { return document.querySelector(".desk"); }
  function button() { return document.getElementById("info-toggle"); }
  function panel() { return document.getElementById("chat-info"); }

  function isOpen() {
    var d = desk();
    return !!d && d.classList.contains(LAPTOP.matches ? "info-open" : "info-sheet");
  }

  // While the sheet covers the screen, what lies under it can't be reached with Tab.
  function cover(on) {
    var d = desk();
    var behind = [document.querySelector(".topbar")].concat(
      d ? Array.prototype.slice.call(d.children) : []
    );
    behind.forEach(function (el) { if (el && el !== panel()) el.inert = on; });
  }

  function sync() {
    var b = button();
    if (b) b.setAttribute("aria-expanded", String(isOpen()));
  }

  function set(open) {
    var d = desk(), b = button();
    if (!d || !b || !panel()) return;
    if (LAPTOP.matches) {
      d.classList.toggle("info-open", open);
      document.cookie = COOKIE + "=" + (open ? "open" : "closed") + "; path=/; max-age=31536000; samesite=lax";
    } else {
      d.classList.toggle("info-sheet", open);
      cover(open);
    }
    sync();
    if (open) document.getElementById("chat-info-title").focus();
    else b.focus();
  }

  document.addEventListener("click", function (event) {
    if (!event.target.closest) return;
    if (event.target.closest("#info-toggle")) set(!isOpen());
    else if (event.target.closest(".info-close")) set(false);
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || !isOpen()) return;
    var p = panel();
    // The sheet takes Escape from anywhere; the laptop column only when focus is in it.
    if (!LAPTOP.matches || (p && p.contains(document.activeElement))) {
      event.preventDefault();
      set(false);
    }
  });

  // Crossing from phone to laptop width (or back) drops the sheet; the column follows the cookie.
  LAPTOP.addEventListener("change", function () {
    var d = desk();
    if (d && d.classList.contains("info-sheet")) {
      d.classList.remove("info-sheet");
      cover(false);
    }
    sync();
  });

  document.addEventListener("DOMContentLoaded", sync);
  document.addEventListener("htmx:afterSettle", sync);
})();

// The composer and the reply card (BW-51). Everything here is an enhancement: without it the
// forms still post, a blank reply is refused by the server, and long drafts show in full.
(function () {
  "use strict";
  var MAX_LINES = 8; // a longer draft folds behind "Show all N lines"
  var wide = window.matchMedia("(pointer: fine)");

  function grow(box) {
    box.style.height = "auto";
    box.style.height = box.scrollHeight + 2 + "px"; // capped by the CSS max-height
  }

  function blank(box) {
    return !box.value.trim();
  }

  function setUp() {
    document.querySelectorAll(".composer textarea").forEach(function (box) {
      if (box.dataset.ready) return;
      box.dataset.ready = "1";
      var send = box.form.querySelector(".composer-send");
      var sync = function () { grow(box); if (send) send.disabled = blank(box); };
      box.addEventListener("input", sync);
      // On a laptop, Enter sends and Shift+Enter adds a line; on a phone, Enter adds a line.
      box.addEventListener("keydown", function (event) {
        if (event.key !== "Enter" || event.shiftKey || event.isComposing || !wide.matches) return;
        event.preventDefault();
        if (!blank(box)) box.form.requestSubmit();
      });
      sync();
      if (box.id === "final_text") {
        // Edit: the draft is in the box, ready to change.
        box.focus();
        box.setSelectionRange(box.value.length, box.value.length);
      }
    });

    document.querySelectorAll(".card-text").forEach(function (text) {
      if (text.dataset.ready) return;
      text.dataset.ready = "1";
      var lineHeight = parseFloat(getComputedStyle(text).lineHeight) || 24;
      var lines = Math.round(text.scrollHeight / lineHeight);
      if (lines <= MAX_LINES) return;
      text.classList.add("clamped");
      var more = document.createElement("button");
      more.type = "button";
      more.className = "card-more";
      more.textContent = "Show all " + lines + " lines";
      more.addEventListener("click", function () {
        text.classList.remove("clamped");
        more.remove();
      });
      text.after(more);
    });
  }

  document.addEventListener("DOMContentLoaded", setUp);
  document.addEventListener("htmx:afterSettle", setUp);
})();

// The simulator's "Open the Desk side by side" (BW-54): on a laptop, the Desk in a window of its
// own on the right half of the screen, so a demo shows both sides at once. Without script, or if
// the browser refuses the window, the link still opens the Desk in a named tab.
(function () {
  "use strict";
  document.addEventListener("click", function (event) {
    var link = event.target.closest && event.target.closest("a[data-side-by-side]");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    var width = Math.floor(screen.availWidth / 2);
    var features = "popup,width=" + width + ",height=" + screen.availHeight +
      ",left=" + width + ",top=0";
    var opened = window.open(link.href, link.target, features);
    if (opened) {
      event.preventDefault();
      opened.focus();
    }
  });
})();
