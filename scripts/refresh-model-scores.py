#!/usr/bin/env python3
"""Refresh the bundled whatmodel.sh score snapshot.

The model picker ranks each family's models by an overall quality score so
users never have to know good from bad or old from new (BM-2 feedback). The
scores come from the open whatmodel.sh leaderboard — a one-factor latent fit
over ~37,800 published benchmark results, licensed CC BY-SA 4.0. We snapshot
them at release-build time and ship them in the image: the appliance is
offline-first and never calls out, so a slightly stale snapshot beats a
cloud dependency.

    ./scripts/refresh-model-scores.py          # fetch + rewrite the snapshot

Usage:
    make refresh-model-scores   (forced by check-model-filters whenever the
                                 pinned lemonade release is newer than the
                                 snapshot — i.e. on every engine bump)

Output: control-plane/catalog/whatmodel-scores.json — {source, license,
retrieved_at, models:[{id, name, released, params_b, score, rank}]} trimmed
to open-weight text models that carry a score. The runtime join
(control-plane/catalog.py) fuzzy-matches lemond's discovered model names
against these ids; nothing here needs to know about Lemonseed.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "control-plane" / "catalog" / "whatmodel-scores.json"
API_URL = "https://whatmodel.sh/?format=json&n=1000"  # 910 LLMs; >1000 returns an HTML page
_TIMEOUT = 30


def fetch() -> list[dict]:
    # The site serves its HTML app shell to unknown user agents; a curl-style
    # UA gets the JSON. Pin it with a comment saying why.
    req = urllib.request.Request(
        API_URL, headers={"User-Agent": "curl/8.5.0"}
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as response:
        data = json.load(response)
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list) or not models:
        raise ValueError(f"{API_URL} returned no model list")
    return models


def trim(models: list[dict]) -> list[dict]:
    """Keep open-weight LLMs with a score; drop API-only and unscored rows."""
    out = []
    for m in models:
        if not isinstance(m, dict) or not m.get("open_weights"):
            continue
        score = m.get("score")
        if not isinstance(score, (int, float)):
            continue  # "not yet calibrated" — no score, no value to us here
        out.append(
            {
                "id": str(m.get("id") or ""),
                "name": str(m.get("name") or ""),
                "category": str(m.get("category") or ""),
                "released": m.get("released"),
                "params_b": m.get("params_b"),
                "score": round(float(score), 1),
                "rank": m.get("rank"),
            }
        )
    return out


def main() -> int:
    try:
        models = trim(fetch())
    except Exception as exc:  # noqa: BLE001 — a failed refresh must fail loudly
        print(f"refresh-model-scores: fetch failed: {exc}", file=sys.stderr)
        return 1
    if len(models) < 50:  # the leaderboard is ~900 LLMs; guard against truncation
        print(
            f"refresh-model-scores: only {len(models)} scored models returned — "
            "refusing to write a truncated snapshot",
            file=sys.stderr,
        )
        return 1
    payload = {
        "source": "whatmodel.sh",
        "license": "CC BY-SA 4.0 (scores derived from published benchmark results; see data/sources.json upstream)",
        "retrieved_at": datetime.now(timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "models": sorted(models, key=lambda m: m["score"], reverse=True),
    }
    OUT_PATH.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    print(
        f"refresh-model-scores: wrote {len(models)} scored models "
        f"(retrieved {payload['retrieved_at']}) → {OUT_PATH.relative_to(ROOT)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
