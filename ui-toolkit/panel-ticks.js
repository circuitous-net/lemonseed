/* panel-ticks.js — Lemonseed UI toolkit
 *
 * Optional hand-drawn accent: gives every .panel its own random
 * overshoot per corner (2-8px, the --tick-left/right/top/bottom
 * variables consumed by components.css), so no two boxes are drawn
 * exactly alike. Without this script all corners share --tick.
 *
 * Re-run panelTicks.scan() after dynamically inserting panels;
 * pass a seed to make the draw reproducible per page load.
 */
"use strict";

(function () {
  function rand(min, max) { return min + Math.random() * (max - min); }

  function decorate(el) {
    el.style.setProperty("--tick-left", rand(2, 8).toFixed(1) + "px");
    el.style.setProperty("--tick-right", rand(2, 8).toFixed(1) + "px");
    el.style.setProperty("--tick-top", rand(2, 8).toFixed(1) + "px");
    el.style.setProperty("--tick-bottom", rand(2, 8).toFixed(1) + "px");
  }

  function scan(root) {
    (root || document)
      .querySelectorAll(".panel:not([style*='--tick-left'])")
      .forEach(decorate);
  }

  window.panelTicks = { scan };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => scan());
  } else {
    scan();
  }
})();
