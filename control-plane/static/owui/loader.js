// Lemonseed pre-boot loader for Open WebUI.
// Ships EMPTY upstream and is loaded with defer before the app boots
// (index.html references /static/loader.js); we bind-mount over it.
// Keep this tiny: font preload so the typewriter faces paint on the
// first frame instead of swapping in mid-render (FOUT).

if (document.fonts && document.fonts.load) {
  try {
    document.fonts.load('1em "Special Elite"');
    document.fonts.load('1em "Latin Modern Mono"');
  } catch (e) { /* font preload is best-effort */ }
}
