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
