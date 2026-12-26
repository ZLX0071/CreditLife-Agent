#!/usr/bin/env bash
# Run offline against published snapshots or their original local equivalents.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
echo "$work"
base=138d0bbae3f4fc0cd82b7b1d75faf44209e03c1c
if ! git cat-file -e "$base^{commit}" 2>/dev/null; then base=afdef4c; fi
test "$(git rev-parse "$base^{tree}")" = 4f165afa32c96514980476ca0bc65f37e9824927
for file in docs/{blind-inputs,subject-inputs,accept-input,pair-input,authority-input}.sha256; do
    shasum -a 256 -c "$file"
done
.venv/bin/python - "$work/prior.json" <<'PY'
import json, sys
from pathlib import Path
folder = Path("data/eval/blind")
old = ["diagnostic", "final", "subject-sealed", "context-sealed", "accept-sealed", "pair-sealed"]
cases = [case for name in old for case in json.loads((folder / (name + ".json")).read_text(encoding="utf8"))]
Path(sys.argv[1]).write_text(json.dumps(cases), encoding="utf8")
PY
read -r digest input <docs/authority-input.sha256
for ref in "$base" HEAD; do
    mkdir "$work/$ref"
    git archive "$ref" agents api core mcp memory monitor evaluation skills frontend/console frontend/dist data/demo_docs | tar -xf - -C "$work/$ref"
    env -i PATH="$PATH" HOME="$HOME" CREDITLIFE_OFFLINE=1 .venv/bin/python scripts/blind_eval.py \
        "$input" --sha256 "$digest" --checkout "$work/$ref" --prior "$work/prior.json" \
        --output "$work/$ref.json"
done
