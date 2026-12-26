#!/usr/bin/env bash
# Run from the repository root with a full checkout and offline dependencies.
set -euo pipefail
work=$(mktemp -d)
echo "$work"
base=f9b5666a1d2b2127ca8d36ec96eb2985bb9ffe4c
export_stage(){
    local stage=$1 ref=$2
    if ! git cat-file -e "$ref^{commit}" 2>/dev/null; then ref=$3; fi
    test "$(git rev-parse "$ref^{tree}")" = "$4"
    mkdir "$work/$stage"
    git archive "$ref" agents api core mcp memory monitor evaluation skills frontend/console frontend/dist data/demo_docs | tar -xf - -C "$work/$stage"
}
for file in docs/{blind-inputs,subject-inputs,accept-input,pair-input,authority-input,independent-input,wave-input,field-input,release-input}.sha256; do
    shasum -a 256 -c "$file"
done
export_stage base "$base" "$base" 1ed4f745747033ae69976c4da3cd750113434206
export_stage wave 82c8aefc1bd226e093f9623e2a27a7ba31f7503e 15dc5bc cfd2ad57a0ea6f6c2654533434616d19c040b501
export_stage field 0990aa1b29c8f36292f75446a59c3abf3703b3ee 681bc95 ed49222b52d45367557b8aa89167ca5c0fc946e6
export_stage release f614dea6d6aae6c925d343d28d6cacfff3b36ea1 34e71a6 bcf80276c671cfb5ebcbd547498516aaa9adb6b3
.venv/bin/python - "$work" <<'PY'
from pathlib import Path
import json, sys
folder = Path("data/eval/blind")
work = Path(sys.argv[1])
names = ["accept-sealed", "authority-sealed", "context-sealed", "diagnostic", "final",
         "independent-sealed", "pair-sealed", "subject-sealed"]
for stage in ("wave", "field", "release", "regression"):
    cases = [c for n in names for c in json.loads((folder / (n + ".json")).read_text(encoding="utf8"))]
    (work / (stage + ".json")).write_text(json.dumps(cases), encoding="utf8")
    names.append(stage + "-sealed")
PY
run(){
    env -i PATH="$PATH" HOME="$HOME" CREDITLIFE_OFFLINE=1 .venv/bin/python scripts/blind_eval.py "$@"
}
for stage in wave field release; do
    read -r digest file <"docs/$stage-input.sha256"
    for ref in base "$stage"; do
        echo "$stage / $ref"
        run "$file" --sha256 "$digest" --prior "$work/$stage.json" --checkout "$work/$ref" --output "$work/$stage-$ref.json"
    done
done
echo "Current checkout / all released cases"
run "$work/regression.json" --sha256 "$(shasum -a 256 "$work/regression.json" | cut -d' ' -f1)" --output "$work/current.json"
