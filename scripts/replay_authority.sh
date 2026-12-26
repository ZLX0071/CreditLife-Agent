#!/usr/bin/env bash
# Run the two frozen access evaluations on local or published Git history.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
echo "$work"
base=138d0bbae3f4fc0cd82b7b1d75faf44209e03c1c
first=a573021521dd9d493af9d275aba46db1c77efa2d
if ! git cat-file -e "$base^{commit}" 2>/dev/null; then base=afdef4c; fi
if ! git cat-file -e "$first^{commit}" 2>/dev/null; then first=1074b9c; fi
test "$(git rev-parse "$base^{tree}")" = 4f165afa32c96514980476ca0bc65f37e9824927
test "$(git rev-parse "$first^{tree}")" = 7c9281dff06aa78e70cab41af9091af509c4051d
for file in docs/{blind-inputs,subject-inputs,accept-input,pair-input,authority-input,independent-input}.sha256; do
    shasum -a 256 -c "$file"
done
.venv/bin/python - "$work" <<'PY'
import json, sys
from pathlib import Path
folder = Path("data/eval/blind")
old = ["diagnostic", "final", "subject-sealed", "context-sealed", "accept-sealed", "pair-sealed"]
for stage in ("authority", "independent"):
    cases = [case for name in old for case in json.loads((folder / (name + ".json")).read_text(encoding="utf8"))]
    (Path(sys.argv[1]) / (stage + "-prior.json")).write_text(json.dumps(cases), encoding="utf8")
    old.append(stage + "-sealed")
PY
for ref in "$base" "$first" HEAD; do
    mkdir "$work/$ref"
    git archive "$ref" agents api core mcp memory monitor evaluation skills frontend/console frontend/dist data/demo_docs | tar -xf - -C "$work/$ref"
    for stage in authority independent; do
        if [[ "$ref" == "$first" && "$stage" == independent ]]; then continue; fi
        read -r digest input <"docs/$stage-input.sha256"
        env -i PATH="$PATH" HOME="$HOME" CREDITLIFE_OFFLINE=1 .venv/bin/python scripts/blind_eval.py \
            "$input" --sha256 "$digest" --checkout "$work/$ref" --prior "$work/$stage-prior.json" \
            --output "$work/$stage-$ref.json"
    done
done
