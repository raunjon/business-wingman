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
