/* text-hr.js — Lemonseed UI toolkit
 *
 * Replaces every <hr> with a typewriter rule: <div class="eq-rule">
 * filled with exactly enough "=-" glyphs to reach its own width
 * (default 90%, or the hr's width/align attributes).
 *
 * Server-rendered pages may skip this script and emit the glyphs
 * themselves; the .eq-rule styling in components.css covers both.
 */
"use strict";

(function () {
  const SYMBOL = "=-";
  const FILLER = SYMBOL.repeat(1000);

  function convert(hr) {
    const rule = document.createElement("div");
    rule.className = "eq-rule" + (hr.className ? " " + hr.className : "");

    // Set width FIRST, from attributes
    const w = hr.getAttribute("width");
    if (w) {
      rule.style.width = /^\d+(\.\d+)?$/.test(w) ? w + "%" : w;
    } else {
      rule.style.width = "90%";
    }

    const align = (hr.getAttribute("align") || "").toLowerCase();
    if (align === "center") {
      rule.style.marginLeft = rule.style.marginRight = "auto";
    } else if (align === "right") {
      rule.style.marginLeft = "auto";
    }

    // Insert in the hr's exact position BEFORE measuring,
    // so % widths resolve against the real parent, not <body>
    hr.replaceWith(rule);

    // Trim to whole glyphs using a hidden measurer inside the element itself
    const measurer = document.createElement("span");
    measurer.textContent = SYMBOL;
    measurer.style.cssText = "position:absolute;visibility:hidden;white-space:pre;";
    rule.appendChild(measurer);

    requestAnimationFrame(() => {
      const charW = measurer.getBoundingClientRect().width;
      if (charW > 0) {
        const count = Math.max(1, Math.floor(rule.clientWidth / charW));
        rule.textContent = SYMBOL.repeat(count);
      } else {
        rule.textContent = FILLER; // fallback: just clip
      }
    });
  }

  function init() {
    document.querySelectorAll("hr:not(.eq-rule)").forEach(convert);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
