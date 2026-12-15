/* ascii-progress.js — Lemonseed UI toolkit
 *
 * Renders <span class="ascii-progress" data-value="42">[#####·····] as text.
 *
 * The glyph count INSIDE the brackets is fixed by data-cols (default 28)
 * rather than measured from element width — measuring made the bar length
 * depend on which font was loaded at first render, so the meter jumped one
 * character when a live update arrived after the webfont finished loading.
 * A fixed count renders identically server-side and client-side.
 *
 * Attributes:
 *   data-value  percent complete (required, clamped 0-100)
 *   data-cols   glyphs between the brackets (default 28)
 *   data-fill   fill glyph   (default "#")
 *   data-track  track glyph  (default "·", middle dot; both are in
 *                            the subsetted Latin Modern Mono)
 * Live views: call asciiProgress.update(el, value) when a poller
 * gets a new percent — it re-renders and updates aria-valuenow.
 */
"use strict";

(function () {
  const DEFAULT_COLS = 28;

  function render(el) {
    const pct = Math.max(0, Math.min(100, Number(el.dataset.value) || 0));
    const cols = Math.max(4, Number(el.dataset.cols) || DEFAULT_COLS);
    const fill = el.dataset.fill || "#";
    const track = el.dataset.track || "·";
    const done = Math.round((pct / 100) * cols);
    el.textContent =
      "[" + fill.repeat(done) + track.repeat(cols - done) + "]";
    if (!el.hasAttribute("role")) {
      el.setAttribute("role", "progressbar");
      el.setAttribute("aria-valuemin", "0");
      el.setAttribute("aria-valuemax", "100");
    }
    el.setAttribute("aria-valuenow", String(Math.round(pct)));
  }

  function scan(root) {
    (root || document).querySelectorAll(".ascii-progress").forEach(render);
  }

  window.asciiProgress = {
    update: function (el, value) { el.dataset.value = value; render(el); },
    scan,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => scan());
  } else {
    scan();
  }

  // Re-render after the webfont loads so nothing depends on metrics
  // captured with fallback glyphs.
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => scan());
  }
})();
