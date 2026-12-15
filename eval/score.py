"""検出結果を仮ラベルと突き合わせ、ラベルごとに何件残ったかを出す。

使い方: uv run python eval/score.py [results.json のあるディレクトリ]
ラベルに無い新規の検出（ラベル付けの時点では出なかったもの）は「未ラベル」として数える。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

DATA = Path(__file__).parent / "data"
labels = json.loads((Path(__file__).parent / "provisional_labels.json").read_text())
d = Path(sys.argv[1]) if len(sys.argv) > 1 else DATA / "after"
rows = json.loads((d / "results.json").read_text())
got = {f"{r['clip']}#{g}" for r in rows for g in r["groups"]}
names = {"m": "流星", "n": "ノイズ", "p": "飛行機・衛星", "u": "不明"}
print(f"検出グループ {len(got)}（現行ラベル付け時 {len(labels)}）")
for k, name in names.items():
    tot = [i for i, l in labels.items() if l == k]
    kept = [i for i in tot if i in got]
    print(f"  {name}: {len(kept)} / {len(tot)} 残る")
unl = sorted(got - set(labels))
print(f"  未ラベル（新規）: {len(unl)}")
for i in unl[:10]:
    print("   ", i)
m = [i for i, l in labels.items() if l == "m"]
lost = [i for i in m if i not in got]
print("落とした流星:", lost)
kept_valid = sum(1 for i in got if labels.get(i) == "m")
print(f"適合率（流星 / 検出、不明・未ラベルは含めない）: {kept_valid}/{len(got)} = {kept_valid/max(1,len(got)):.0%}")
