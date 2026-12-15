"""baseline/results.json から、検出グループのラベル付け用 HTML を作る。

キー: m=流星 / p=飛行機・衛星 / n=ノイズ・その他 / u=不明 / ←→=移動。
ラベルはブラウザの localStorage に保存され、「JSON を保存」で labels.json を書き出せる。
初期値は eval/provisional_labels.json（Claude が画像を見て付けた仮ラベル）。
"""

from __future__ import annotations

import json
from pathlib import Path

DATA = Path(__file__).parent / "data"
base = DATA / "baseline"
rows = json.loads((base / "results.json").read_text())

labels0 = json.loads((Path(__file__).parent / "provisional_labels.json").read_text())
items = []
for r in rows:
    gs = sorted(int(g) for g in r["groups"])
    # 連続（間 2 以内）するグループの塊の長さ
    run_len = {}
    cur: list[int] = []
    for g in gs + [10**9]:
        if cur and g - cur[-1] > 2:
            for c in cur:
                run_len[c] = len(cur)
            cur = []
        cur.append(g)
    d, h = r["clip"].split("/")[0:2]
    mm = Path(r["clip"]).stem
    for g in gs:
        items.append({
            "id": f"{r['clip']}#{g}",
            "img": f"baseline/{d}/{h}/{h}_{mm}_group{g}.png",
            "lines": r["group_lines"][str(g)],
            "run": run_len[g],
            "guess": labels0.get(f"{r['clip']}#{g}", ""),
        })

html = """<!doctype html><meta charset=utf-8><title>流星ラベル付け</title>
<style>body{margin:0;background:#111;color:#eee;font:14px sans-serif}
#top{padding:8px}canvas{max-width:100%;display:block}
button{margin:2px;padding:4px 10px}#lab{font-weight:bold;color:#7cf}</style>
<div id=top><span id=info></span> ラベル:<span id=lab></span>
<button onclick="set('m')">m 流星</button><button onclick="set('p')">p 飛行機・衛星</button>
<button onclick="set('n')">n ノイズ</button><button onclick="set('u')">u 不明</button>
<button onclick="go(-1)">←</button><button onclick="go(1)">→</button>
<button onclick="save()">JSON を保存</button> <span id=prog></span></div>
<canvas id=c></canvas>
<script>
const items=__ITEMS__;let i=0;const L=JSON.parse(localStorage.getItem('labels')||'{}');
const cv=document.getElementById('c'),cx=cv.getContext('2d');
function show(){const it=items[i];const im=new Image();im.onload=()=>{cv.width=im.width;cv.height=im.height;
cx.drawImage(im,0,0);cx.strokeStyle='rgba(255,60,60,.7)';cx.lineWidth=2;
for(const l of it.lines){cx.beginPath();cx.moveTo(l[0],l[1]);cx.lineTo(l[2],l[3]);cx.stroke()}};
im.src=it.img;document.getElementById('info').textContent=(i+1)+'/'+items.length+' '+it.id+' 連続'+it.run;
document.getElementById('lab').textContent=L[it.id]||('(仮:'+(it.guess||'未')+')');
document.getElementById('prog').textContent='済 '+Object.keys(L).length}
function set(k){L[items[i].id]=k;localStorage.setItem('labels',JSON.stringify(L));go(1)}
function go(d){i=Math.max(0,Math.min(items.length-1,i+d));show()}
function save(){const o={};for(const it of items)o[it.id]=L[it.id]||it.guess||'';
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(o,null,1)]));a.download='labels.json';a.click()}
document.onkeydown=e=>{if('mpnu'.includes(e.key))set(e.key);else if(e.key=='ArrowRight')go(1);else if(e.key=='ArrowLeft')go(-1)};
show();
</script>"""
(DATA / "labeler.html").write_text(html.replace("__ITEMS__", json.dumps(items, ensure_ascii=False)))
print(len(items), "件 ->", DATA / "labeler.html")
