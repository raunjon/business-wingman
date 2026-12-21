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

  function toNewest() {
    var thread = document.getElementById("thread");
    if (!thread || !thread.offsetParent) return; // no chat open, or a phone showing the list
    if (/[?&]messages=/.test(location.search)) return;
    var pane = thread.closest(".pane-chat");
    requestAnimationFrame(function () {
      if (pane && getComputedStyle(pane).overflowY === "auto") pane.scrollTop = pane.scrollHeight;
      else window.scrollTo(0, document.documentElement.scrollHeight);
    });
  }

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
