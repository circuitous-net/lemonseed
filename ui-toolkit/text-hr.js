/* text-hr.js — Lemonseed UI toolkit
 *
 * Replaces every <hr> with a typewriter rule: <div class="eq-rule">
 * filled with exactly enough "=-" glyphs to reach its own width
 * (default 90%, or the hr's width/align attributes).
 *
 * Measured synchronously at conversion time, then re-trimmed when the
 * webfont finishes loading and on resize — glyph widths change across
 * those events, so a one-shot rAF measurement goes stale (or fires
 * before layout exists) and the rule ends up short.
 *
 * Server-rendered pages may skip this script and emit the glyphs
 * themselves; the .eq-rule styling in components.css covers both.
 */
"use strict";

(function () {
  const SYMBOL = "=-";
  const FILLER = SYMBOL.repeat(1000);

  // Re-fit one rule. Structure: [text node of glyphs][hidden measurer].
  function trim(rule) {
    const measurer = rule.querySelector(".eq-rule-measure");
    const glyphs = rule.firstChild;
    if (!measurer || !glyphs) return;
    const charW = measurer.getBoundingClientRect().width;
    if (charW > 0 && rule.clientWidth > 0) {
      glyphs.nodeValue = SYMBOL.repeat(
        Math.max(1, Math.floor(rule.clientWidth / charW)));
    } else {
      glyphs.nodeValue = FILLER; // fallback: just clip
    }
  }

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

    // Insert in the hr's exact position, then measure synchronously —
    // getBoundingClientRect forces layout, so there is no rAF timing
    // dependency to get wrong.
    hr.replaceWith(rule);

    const glyphs = document.createTextNode("");
    rule.appendChild(glyphs);
    const measurer = document.createElement("span");
    measurer.className = "eq-rule-measure";
    measurer.textContent = SYMBOL;
    measurer.style.cssText =
      "position:absolute;visibility:hidden;white-space:pre;";
    rule.appendChild(measurer);

    trim(rule);
    return rule;
  }

  function init(root) {
    (root || document)
      .querySelectorAll("hr:not(.eq-rule)")
      .forEach(convert);
  }

  window.textHr = { scan: init };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => init());
  } else {
    init();
  }

  // Glyph widths change when the webfont lands; re-fit every rule.
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => {
      document.querySelectorAll(".eq-rule").forEach(trim);
    });
  }
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      document.querySelectorAll(".eq-rule").forEach(trim);
    }, 100);
  });
})();
