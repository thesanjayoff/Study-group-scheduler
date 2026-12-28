/* Progressive enhancement for Nera Nanbar.
 * Core poll viewing & saving works completely without JS via standard HTML forms.
 */
(function () {
  "use strict";

  // Register service worker for installable offline-ready PWA
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(function () {});
  }

  // Copy link buttons
  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var id = btn.getAttribute("data-copy-target");
      var el = document.getElementById(id);
      if (!el) return;
      var val = el.value || el.textContent || "";
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(val).then(function () {
          var prev = btn.textContent;
          btn.textContent = "Copied!";
          setTimeout(function () { btn.textContent = prev; }, 1600);
        });
      }
    });
  });

  // Interactive drag-selection & Busy/Free toggle on weekly availability grid
  var grid = document.querySelector("[data-avail-grid]");
  if (!grid) return;

  var mode = "free"; // "free" | "busy"
  var dragging = false;

  document.querySelectorAll("[data-grid-mode]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      mode = btn.getAttribute("data-grid-mode") || "free";
      document.querySelectorAll("[data-grid-mode]").forEach(function (b) {
        b.classList.toggle("active", b === btn);
      });
    });
  });

  function applyCellState(td, makeFree) {
    var cb = td.querySelector("input[type='checkbox']");
    if (!cb) return;
    cb.checked = makeFree;
    td.classList.toggle("cell-busy", !makeFree);
    td.setAttribute("aria-pressed", makeFree ? "true" : "false");
  }

  function syncAllCells() {
    grid.querySelectorAll("td.avail-cell").forEach(function (td) {
      var cb = td.querySelector("input[type='checkbox']");
      if (cb) {
        td.classList.toggle("cell-busy", !cb.checked);
      }
    });
  }

  grid.querySelectorAll("td.avail-cell").forEach(function (td) {
    var cb = td.querySelector("input[type='checkbox']");
    if (cb) {
      cb.addEventListener("change", function () {
        td.classList.toggle("cell-busy", !cb.checked);
      });
    }
    td.addEventListener("pointerdown", function (e) {
      if (e.target && e.target.tagName === "INPUT") return;
      dragging = true;
      applyCellState(td, mode === "free");
    });
    td.addEventListener("pointerenter", function () {
      if (!dragging) return;
      applyCellState(td, mode === "free");
    });
  });

  document.addEventListener("pointerup", function () {
    dragging = false;
  });

  // "Copy from last week" / Copy column 0 pattern across all days
  var copyBtn = document.querySelector("[data-copy-pattern]");
  if (copyBtn) {
    copyBtn.addEventListener("click", function () {
      var byTime = {};
      grid.querySelectorAll("td.avail-cell").forEach(function (td) {
        var row = td.getAttribute("data-row");
        var col = td.getAttribute("data-col");
        var cb = td.querySelector("input[type='checkbox']");
        if (!cb) return;
        if (col === "0") {
          byTime[row] = cb.checked;
        }
      });
      grid.querySelectorAll("td.avail-cell").forEach(function (td) {
        var row = td.getAttribute("data-row");
        if (Object.prototype.hasOwnProperty.call(byTime, row)) {
          applyCellState(td, byTime[row]);
        }
      });
    });
  }

  // Filter grid cell granularity by reloading with ?step=15|30|60
  document.querySelectorAll("[data-step-btn]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var step = btn.getAttribute("data-step-btn");
      var url = new URL(window.location.href);
      url.searchParams.set("step", step);
      window.location.href = url.toString();
    });
  });

  syncAllCells();
})();
