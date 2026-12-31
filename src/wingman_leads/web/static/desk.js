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
  // Only when a page loads (boosted links), never for a live update (BW-52 scrolls those itself).
  document.addEventListener("htmx:afterSettle", function (event) {
    if (event.detail && event.detail.boosted) toNewest();
  });
})();

// Live updates (BW-52): the poller in _live.html asks /live what changed. These tell it whether
// the owner has typed in the reply box (then it's never replaced) and whether the chat is on
// screen (then what arrives counts as read), and handle what comes back.
(function () {
  "use strict";
  var NEAR_BOTTOM = 80; // px: closer than this to the end counts as "at the bottom"
  var wasAtBottom = true;

  function composer() {
    return document.querySelector("#reply-area textarea");
  }

  window.wingmanTyped = function () {
    var box = composer();
    if (!box) return 0;
    // Words the server put back after a refused send are the owner's, though unchanged.
    if (box.hasAttribute("data-edited")) return 1;
    return box.value.replace(/\r\n/g, "\n") !== box.defaultValue.replace(/\r\n/g, "\n") ? 1 : 0;
  };

  window.wingmanViewing = function () {
    var thread = document.getElementById("thread");
    return thread && thread.offsetParent && document.visibilityState === "visible" ? 1 : 0;
  };

  // The chat scrolls in its own pane on wide screens, with the page on a phone.
  function scroller() {
    var thread = document.getElementById("thread");
    var pane = thread && thread.closest(".pane-chat");
    if (pane && getComputedStyle(pane).overflowY === "auto") return pane;
    return document.scrollingElement || document.documentElement;
  }

  function atBottom() {
    var s = scroller();
    return s.scrollHeight - s.scrollTop - s.clientHeight < NEAR_BOTTOM;
  }

  function toBottom() {
    var s = scroller();
    s.scrollTop = s.scrollHeight;
    var pill = document.getElementById("new-pill");
    if (pill) pill.hidden = true;
  }

  // If the owner started typing after the poll went out, its answer may still bring a new reply
  // box. Keep theirs: drop the new box (and its facts), show the notice it carries, and keep the
  // next poll on what their box was made for, so the notice stays until they send or reload.
  function keepTypedBox(detail) {
    if (!wingmanTyped()) return;
    var answer = document.createElement("template");
    answer.innerHTML = detail.serverResponse;
    var incoming = answer.content.getElementById("reply-area");
    var mine = document.getElementById("reply-area");
    if (!incoming || !mine) return;
    var notice = document.createElement("div");
    notice.id = "reply-notice";
    notice.setAttribute("hx-swap-oob", "true");
    if (incoming.dataset.notice) {
      var p = document.createElement("p");
      p.className = "banner";
      p.setAttribute("role", "status");
      p.textContent = incoming.dataset.notice + " ";
      if (incoming.dataset.noticeLink) {
        var a = document.createElement("a");
        a.href = incoming.dataset.noticeLink;
        a.textContent = "Use the new suggestion";
        p.appendChild(a);
        p.appendChild(document.createTextNode(" (replaces your text)."));
      }
      notice.appendChild(p);
    }
    // The new box's warning (a failed send) shows anyway: it sits outside the text.
    // The new card and info panel describe a draft the owner's box isn't for: both stay.
    var card = answer.content.getElementById("suggestion");
    var warning = card && card.querySelector("#reply-warning");
    if (warning) {
      warning.setAttribute("hx-swap-oob", "true");
      answer.content.appendChild(warning);
    }
    incoming.replaceWith(notice);
    if (card) card.remove();
    var info = answer.content.getElementById("chat-info");
    if (info) info.remove();
    var live = answer.content.getElementById("live");
    if (live) {
      var url = new URL(live.getAttribute("hx-get"), location.href);
      url.searchParams.set("draft", mine.dataset.draft);
      url.searchParams.set("w", mine.dataset.window);
      url.searchParams.set("warn", warning ? incoming.dataset.warn : mine.dataset.warn);
      live.setAttribute("hx-get", url.pathname + url.search);
    }
    detail.serverResponse = answer.innerHTML;
  }

  // A stage's proposal (BW-81) the owner is editing: a live update redraws the stage section
  // (a delivery tick, a new message), so their values go into the new form when it is the same
  // proposal. A different proposal (or none) means theirs is gone: nothing to keep.
  function keepEditedProposal(detail) {
    var mine = document.getElementById("stage-proposal");
    if (!mine) return;
    var edited = Array.prototype.filter.call(
      mine.querySelectorAll('input[name^="v:"]'),
      function (input) { return input.value !== input.defaultValue; }
    );
    if (!edited.length) return;
    var answer = document.createElement("template");
    answer.innerHTML = detail.serverResponse;
    var incoming = answer.content.getElementById("stage-proposal");
    if (!incoming || incoming.getAttribute("action") !== mine.getAttribute("action")) return;
    edited.forEach(function (input) {
      var twin = incoming.querySelector('input[name="' + CSS.escape(input.name) + '"]');
      if (twin) twin.setAttribute("value", input.value);
    });
    var values = incoming.querySelector("details.proposal-values");
    if (values) values.setAttribute("open", "");
    detail.serverResponse = answer.innerHTML;
  }

  // "Send without buttons" (BW-94) ticked on a draft: a redraw of the same draft keeps it ticked,
  // so the buttons the owner chose to leave out don't go out after all.
  function keepWithoutButtons(detail) {
    var ticked = Array.prototype.filter.call(
      document.querySelectorAll('input[name="without_buttons"]'),
      function (box) { return box.checked; }
    );
    if (!ticked.length) return;
    var answer = document.createElement("template");
    answer.innerHTML = detail.serverResponse;
    var changed = false;
    ticked.forEach(function (box) {
      var form = box.form;
      var twin = answer.content.getElementById(box.id);
      var twinForm = twin && twin.closest("form");
      if (!form || !twinForm || twinForm.getAttribute("action") !== form.getAttribute("action")) {
        return;
      }
      twin.setAttribute("checked", "");
      changed = true;
    });
    if (changed) detail.serverResponse = answer.innerHTML;
  }

  // Before a live update lands: keep a box the owner is typing in (and a proposal they are
  // editing), and remember whether they were reading the newest message.
  document.addEventListener("htmx:beforeSwap", function (event) {
    if (!event.detail.target || event.detail.target.id !== "live") return;
    keepTypedBox(event.detail);
    keepEditedProposal(event.detail);
    keepWithoutButtons(event.detail);
    if (document.getElementById("thread")) wasAtBottom = atBottom();
  });

  document.addEventListener("htmx:oobAfterSwap", function (event) {
    if (!event.detail.target || event.detail.target.id !== "thread") return;
    // The bubble that used to end a run loses its tail when the new one continues it.
    var bubbles = event.detail.target.querySelectorAll("li.msg");
    for (var i = 1; i < bubbles.length; i++) {
      var before = bubbles[i - 1], now = bubbles[i];
      if (before.dataset.direction === now.dataset.direction && before.nextElementSibling === now) {
        before.classList.remove("tail");
      }
    }
    if (wasAtBottom) {
      requestAnimationFrame(toBottom);
    } else {
      var pill = document.getElementById("new-pill");
      if (pill) pill.hidden = false;
    }
  });

  // The tab title carries the waiting count: "(3) Wingman".
  document.addEventListener("htmx:load", function (event) {
    var live = event.detail.elt;
    if (!live || live.id !== "live") return;
    var n = Number(live.dataset.waiting) || 0;
    var title = document.title.replace(/^\(\d+\) /, "");
    document.title = n ? "(" + n + ") " + title : title;
  });

  document.addEventListener("click", function (event) {
    if (event.target.closest && event.target.closest("#new-pill")) toBottom();
  });

  // Reading down to the newest message puts the pill away.
  document.addEventListener("scroll", function () {
    var pill = document.getElementById("new-pill");
    if (pill && !pill.hidden && atBottom()) pill.hidden = true;
  }, true);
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

// Push updates (BW-55): one event stream per tab says the moment something changed, and the
// poller in _live.html asks /live what. While the stream is up the poller doesn't poll on its own
// (window.wingmanPushed); when it drops, polling every 5 seconds takes over until it's back.
(function () {
  "use strict";
  var RETRY_CLOSED = 30000; // ms: after the browser gives up on the stream (a 401 after logout)
  var RECHECK = 5000; // ms: asking again while the server says the window is still open
  var source = null;
  var of = ""; // the workspace the stream is of
  var ask = null; // the /live request that is out: {xhr, poller, lost}
  var askAgain = false; // something changed while it was out
  var WATCHDOG = 1000; // ms: a change dispatched in view must have started an ask by then
  var watchdog = null;
  var started = 0; // asks begun so far

  // htmx wires up a swapped-in poller in its settle step, after the swap: a change replayed
  // sooner would reach no listener and be lost.
  function settleDelay() {
    return ((window.htmx && htmx.config.defaultSettleDelay) || 20) + 10;
  }

  // A change announced while /live is out may be newer than what that answer read, and htmx
  // would queue the ask on the poller the answer replaces, then drop it. Hold it here instead,
  // and ask once the answer has landed. Only while it can still land, though: an ask whose
  // poller has left the page (a boosted page or Back replaced it) answers into nothing.
  function changed() {
    if (ask && ask.poller.isConnected && ask.xhr.readyState !== XMLHttpRequest.DONE) {
      askAgain = true;
      return;
    }
    var before = started;
    document.dispatchEvent(new CustomEvent("wingman:changed"));
    // A safety net under every timing gap: in view, the poller asks on this event (often while
    // it is dispatched). If no ask has started since, a moment later (no poller listening yet,
    // or one going away), send it again.
    clearTimeout(watchdog);
    if (document.visibilityState === "visible" && document.getElementById("live")) {
      watchdog = setTimeout(function () {
        if (started === before) changed();
      }, WATCHDOG);
    }
  }

  function isPoller(event) {
    return event.detail.elt && event.detail.elt.id === "live";
  }

  // An ask ends by its request's own events, which always fire. htmx's afterRequest doesn't
  // reliably reach the document once the poller is gone, and waiting on it froze the page.
  document.addEventListener("htmx:beforeRequest", function (event) {
    if (!isPoller(event)) return;
    started += 1;
    var mine = { xhr: event.detail.xhr, poller: event.detail.elt, lost: false };
    var xhr = mine.xhr;
    ask = mine;
    // Just before htmx handles the answer: with its poller gone, the answer has nowhere to go.
    xhr.addEventListener("readystatechange", function () {
      if (xhr.readyState === XMLHttpRequest.DONE && !mine.poller.isConnected) mine.lost = true;
    });
    // After htmx has swapped the answer in (or found a 204), or after an error, abort or timeout.
    xhr.addEventListener("loadend", function () {
      if (ask !== mine) return; // a newer ask has taken over
      ask = null;
      if (!(xhr.status >= 200 && xhr.status < 300)) {
        // The stream has moved past this change and won't announce it again, and nothing
        // polls while it is up: ask again shortly.
        askAgain = false;
        setTimeout(changed, RECHECK);
      } else if (askAgain || mine.lost) {
        askAgain = false;
        setTimeout(changed, settleDelay());
      }
    });
  });

  // The workspace the page shows (BW-126), as its poller names it; none on the default's.
  function workspace() {
    var params = poller();
    return (params && params.get("ws")) || "";
  }

  function connect() {
    if (!window.EventSource || !document.getElementById("live")) return;
    if (source && of === workspace()) return;
    // A boosted link can bring a page of another workspace: its changes, not the last one's.
    if (source) source.close();
    window.wingmanPushed = false;
    of = workspace();
    var mine = new EventSource("/events" + (of ? "?ws=" + encodeURIComponent(of) : ""));
    source = mine;
    source.addEventListener("open", function () {
      // What happened before the stream was up is asked for on the stream's first event, sent
      // once the server has read the cursor it compares against (events.py).
      window.wingmanPushed = true;
    });
    source.addEventListener("changed", changed);
    source.addEventListener("error", function () {
      window.wingmanPushed = false;
      // The browser reconnects by itself after the stream's `retry`, unless it gave up.
      if (source === mine && mine.readyState === EventSource.CLOSED) {
        source = null;
        setTimeout(connect, RETRY_CLOSED);
      }
    });
  }

  // Two things change with no write to announce them, and BW-52's poller answers both only when
  // asked: the reply window closing by the clock, and a chat on screen that isn't marked read
  // yet. Polling would ask within 5 seconds; while the stream is up, ask at those moments.
  var deadline = null;

  function poller() {
    var live = document.getElementById("live");
    return live && new URL(live.getAttribute("hx-get"), location.href).searchParams;
  }

  function askWhenDue() {
    var params = poller();
    if (!params) return;
    clearTimeout(deadline);
    var closes = Number(params.get("closes"));
    if (closes) {
      // A second late, so the server's clock is past it too. If this browser's clock runs ahead,
      // the server still says open (a 204, so no new poller): ask again every few seconds until
      // an answer brings a poller without this deadline, which calls askWhenDue afresh. Timers
      // in a hidden tab may fire late; coming back into view asks anyway.
      var wait = Math.min(closes * 1000 - Date.now() + 1000, 2147483647);
      var due = function () {
        changed();
        deadline = setTimeout(due, RECHECK);
      };
      deadline = setTimeout(due, Math.max(wait, 0));
    }
    if (unreadOnScreen()) changed();
  }

  function unreadOnScreen() {
    var params = poller();
    return !!params && window.wingmanPushed && params.get("read") === "0" && wingmanViewing();
  }

  // Back after a boosted link brings the page back from htmx's history cache, poller and cursor
  // as they were when it was left. What changed since was announced while it was away, and
  // while the stream is up nothing polls: ask now, and set the deadline timer for it again.
  document.addEventListener("htmx:historyRestore", function () {
    connect(); // the page may be another workspace's
    askWhenDue();
    changed();
  });

  // Widening the window (or turning a tablet) can bring a chat on screen that the list hid,
  // with no visibility change to ask on.
  var resizing = null;
  window.addEventListener("resize", function () {
    clearTimeout(resizing);
    resizing = setTimeout(function () { if (unreadOnScreen()) changed(); }, 250);
  });

  document.addEventListener("DOMContentLoaded", connect);
  document.addEventListener("htmx:afterSettle", function (event) {
    // A boosted link from the login page brings the poller in without a page load.
    connect();
    // Any boosted page comes with the cursor of when the server made it. A change announced
    // while it was loading was asked for on the page it replaced, and won't be announced again:
    // ask once more from the new page (a 204 when nothing was missed).
    if (event.detail.boosted && document.getElementById("live")) changed();
  });
  document.addEventListener("DOMContentLoaded", askWhenDue);
  document.addEventListener("htmx:load", function (event) {
    if (event.detail.elt && event.detail.elt.id === "live") askWhenDue();
  });
})();

// Buttons whose form waits on Claude (template drafts, BW-69) say so and can't be pressed twice;
// a Copy button copies the text of the element its data-copy selector names.
(function () {
  document.addEventListener("submit", function (event) {
    var button = event.submitter;
    if (!button || !button.dataset.busy) return;
    setTimeout(function () {
      button.disabled = true;
      button.textContent = button.dataset.busy;
    }, 0);
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy]");
    if (!button) return;
    var source = document.querySelector(button.dataset.copy);
    if (!source || !navigator.clipboard) return;
    navigator.clipboard.writeText(source.textContent).then(function () {
      button.textContent = "Copied";
    });
  });

  // The Knowledge page reloads when the knowledge, the draft or its pull request changes (BW-115).
  // Not while the owner is typing a pull request title: the next poll checks again.
  document.addEventListener("htmx:beforeOnLoad", function (event) {
    var path = event.detail.requestConfig && event.detail.requestConfig.path;
    if (!path || path.indexOf("/knowledge/live") !== 0) return;
    var title = document.getElementById("publish-title");
    if (title && title.value !== title.defaultValue) event.preventDefault();
  });
})();

// An htmx action the server refused in a suspended workspace, or one whose knowledge isn't ready
// (BW-126): htmx leaves an error's answer out of the page, so let this one in. The answer says where
// (the end of the body); a new action takes the last notice away.
(function () {
  function clear() {
    var old = document.getElementById("refused-notice");
    if (old) old.remove();
  }
  document.addEventListener("htmx:beforeRequest", function (event) {
    if (event.detail.requestConfig.verb !== "get") clear();
  });
  document.addEventListener("htmx:beforeSwap", function (event) {
    if (event.detail.xhr.getResponseHeader("X-Wingman-Refused")) event.detail.shouldSwap = true;
  });
})();
