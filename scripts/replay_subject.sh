#!/usr/bin/env bash
# Replay the registered rounds from local history without loading a .env.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
echo "$work"
shasum -a 256 -c docs/blind-inputs.sha256
shasum -a 256 -c docs/subject-inputs.sha256
shasum -a 256 -c docs/accept-input.sha256
shasum -a 256 -c docs/pair-input.sha256
.venv/bin/python - "$work" <<'PY'
import json, sys
from pathlib import Path
corpus = Path("data/eval/blind")
prior = []
for stage, inputs in [
    ("first", ("diagnostic", "final")),
    ("second", ("subject-sealed", "context-sealed")),
    ("final", ("accept-sealed",)),
]:
    for name in inputs:
        prior.extend(json.loads((corpus / (name + ".json")).read_text(encoding="utf8")))
    (Path(sys.argv[1]) / (stage + ".json")).write_text(json.dumps(prior), encoding="utf8")
PY

replay_round() {
    local stage=$1 manifest=$2
    shift 2
    for version in "$@"; do
        mkdir -p "$work/$version"
        git archive "$version" agents api core mcp memory monitor evaluation skills frontend/console frontend/dist data/demo_docs | tar -xf - -C "$work/$version"
        while read -r digest input; do
            env -i PATH="$PATH" HOME="$HOME" CREDITLIFE_OFFLINE=1 .venv/bin/python scripts/blind_eval.py \
                "$input" --sha256 "$digest" --checkout "$work/$version" --prior "$work/$stage.json" \
                --output "$work/$version-$(basename "$input")"
        done < "$manifest"
    done
}
replay_round final docs/pair-input.sha256 c53fbc0 3b5db3d
replay_round second docs/accept-input.sha256 c53fbc0 5ca6985 3b5db3d
replay_round first docs/subject-inputs.sha256 c53fbc0 98d958c 5ca6985 3b5db3d
