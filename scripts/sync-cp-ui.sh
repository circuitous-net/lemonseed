#!/usr/bin/env bash
# Regenerate control-plane/static/lemonseed.css from the shared UI toolkit.
#
# Source of truth: ui-toolkit/{tokens,base,components}.css (this repo) plus
# the CP-specific layer static/cp-theme.css. Run after any toolkit edit;
# never hand-edit lemonseed.css between the GENERATED markers.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TK="$ROOT/ui-toolkit"
OUT="$ROOT/control-plane/static/lemonseed.css"

test -f "$TK/tokens.css" || { echo "missing $TK/tokens.css — is ui-toolkit present?" >&2; exit 1; }

{
  cat <<'HDR'
/* ============================================================
 *  GENERATED FILE — do not hand-edit.
 *  Regenerate with: scripts/sync-cp-ui.sh
 *  Sources: ui-toolkit/{tokens,base,components}.css (shared toolkit)
 *           + static/cp-theme.css (control-plane layer).
 *
 *  Everything the appliance renders -- setup, login, the app shell, the
 *  settings panel and the gateway's static not-ready page -- reads its
 *  theme from this file, because nginx error pages and control-plane
 *  pages must not drift apart and a second palette is how they start to.
 *
 *  Two consequences worth knowing before you add a rule:
 *   - The gateway page (bottom of this file) is scoped under .cp-down. Do
 *     not add bare element selectors to the CP layer; they would leak into
 *     the portal.
 *   - Nothing here may depend on server-side state; per-request values
 *     belong in the templates (stub.py).
 * ============================================================ */
HDR
  cat "$TK/tokens.css"
  echo ""
  cat "$TK/base.css"
  echo ""
  cat "$TK/components.css"
  echo ""
  cat "$ROOT/control-plane/static/cp-theme.css"
} > "$OUT"

# Toolkit assets ship beside the stylesheet (base.css references them
# relative to its own path).
mkdir -p "$ROOT/control-plane/static/images"
cp "$TK"/fonts/*.woff2 "$TK"/fonts/LICENSE-* "$ROOT/control-plane/static/fonts/"
cp "$TK/images/paper-tile.jpg" "$ROOT/control-plane/static/images/"

echo "wrote $OUT ($(wc -c < "$OUT") bytes)"
