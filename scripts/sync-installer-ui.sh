#!/usr/bin/env bash
# Regenerate installer/static/installer.css from the shared UI toolkit.
#
# Mirror of scripts/sync-cp-ui.sh: same source of truth
# (ui-toolkit/{tokens,base,components}.css) plus an installer-specific layer
# (installer/static/theme.css). The installer's own legacy palette in the old
# style.css drifted from the portal exactly the way this script prevents.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TK="$ROOT/ui-toolkit"
OUT="$ROOT/installer/static/installer.css"

test -f "$TK/tokens.css" || { echo "missing $TK/tokens.css — is ui-toolkit present?" >&2; exit 1; }
test -f "$ROOT/installer/static/theme.css" || {
  echo "missing installer/static/theme.css — write the layer first" >&2; exit 1; }

{
  cat <<'HDR'
/* ============================================================
 *  GENERATED FILE — do not hand-edit.
 *  Regenerate with: scripts/sync-installer-ui.sh
 *  Sources: ui-toolkit/{tokens,base,components}.css (shared toolkit)
 *           + installer/static/theme.css (installer layer).
 *
 *  The ISO's web installer must read as the same document as the
 *  appliance portal: same paper, same ink, same drafted boxes.
 * ============================================================ */
HDR
  cat "$TK/tokens.css"
  echo ""
  cat "$TK/base.css"
  echo ""
  cat "$TK/components.css"
  echo ""
  cat "$ROOT/installer/static/theme.css"
} > "$OUT"

# Toolkit assets ship beside the stylesheet (base.css references them
# relative to its own path: /static/fonts, /static/images).
mkdir -p "$ROOT/installer/static/images" "$ROOT/installer/static/fonts"
cp "$TK"/fonts/*.woff2 "$TK"/fonts/LICENSE-* "$ROOT/installer/static/fonts/"
cp "$TK/images/paper-tile.jpg" "$ROOT/installer/static/images/"

echo "wrote $OUT ($(wc -c < "$OUT") bytes)"
