# Lemonseed UI toolkit

The one stylesheet root for every Lemonseed web surface — lemonseed.ai, the
control plane's portal/setup/login/settings pages, and (via `owui/`, later)
the Open WebUI theme. Edit here once; everywhere inherits.

## Look

Typewriter on paper. Light "paper" is the default; a dark "carbon paper"
variant is fully tokenized in `tokens.css` and dormant — activated per page
with `<html data-theme="dark">`. Type: Special Elite (display, single weight
— differentiate by size, never bold) + Latin Modern Mono (body, all four
styles). Signatures: `=-` text rules, `=>` list arrows, `>` callout gutters,
greenbar tables, box lines that overshoot their corners (`--tick`), bracketed
`[ buttons ]`, rubber-stamp verdicts, ASCII progress meters.

## Files

| File | Role |
|---|---|
| `tokens.css` | every design decision as a custom property; dark variant lives here |
| `base.css` | webfonts, reset, document typography |
| `components.css` | panels, buttons, fields, callouts, greenbar, stamps, progress |
| `text-hr.js` | turns `<hr>` into the `=-` rule (or emit glyphs server-side and skip it) |
| `ascii-progress.js` | renders/updates `[####····]` meters from `data-value` |
| `panel-ticks.js` | randomizes each panel's corner overshoot 2-8px (hand-drawn look); optional — without it corners share `--tick` |
| `kitchen-sink.html` | every component on one page — review surface and regression check |
| `images/paper-tile.jpg` | the repeating paper ground, wired into base.css (`--paper-image: none` to silence) |
| `images/brand/` | block-print lemon master + 64/96/128/256 sizes + favicon; GitHub cat marks for site footers |
| `fonts/` | subsetted woff2 (latin) + licenses. ~130 KB total |

## Usage

```html
<link rel="stylesheet" href="tokens.css">
<link rel="stylesheet" href="base.css">
<link rel="stylesheet" href="components.css">
<script src="text-hr.js" defer></script>       <!-- optional -->
<script src="ascii-progress.js" defer></script> <!-- only if meters used -->
<script src="panel-ticks.js" defer></script>    <!-- only for hand-drawn ticks -->

Buttons: write the label ONLY — `[ Save ]` is drawn by the component
(`.btn::before/::after`). A literal bracket in your markup gives `[[ Save ]]`.
```

Component names mirror the control plane's existing classes (`.panel`,
`.btn`, `.field`, `table.greenbar`) so adoption is mostly a markup no-op.
Do not fork: fixes and new components land here, consumers re-copy.

## Fonts

Regenerate with fonttools after editing the subset ranges
(`U+0020-007E,U+00A0-00FF,U+2010-205F,U+2190-21FF,U+2500-257F` — note Latin
Modern Mono has NO block elements, so meters use `#`/`·`):

```bash
python3 -m fontTools.subset <src>.otf --unicodes=<ranges> \
  --flavor=woff2 --output-file=fonts/<name>.woff2
```

Sources: `lmmonolt10-*` from the GUST Latin Modern Mono release (GUST Font
License), Special Elite (Apache 2.0). License texts ship beside the files.
