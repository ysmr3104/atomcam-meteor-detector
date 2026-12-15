"""各クリップの全グループについて、画像の明るさと差分の統計を出す（設計用の測定）。"""
from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).parent / "data"

def one(rel: str) -> dict:
    cap = cv2.VideoCapture(str(DATA / "clips" / rel))
    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    n = max(2, int(fps * 1.0))
    out = []
    while True:
        g = []
        for _ in range(n):
            ok, f = cap.read()
            if not ok: break
            g.append(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY))
        if len(g) < 2: break
        d = None
        for i in range(len(g) - 1):
            x = cv2.subtract(g[i + 1], g[i])
            d = x if d is None else cv2.max(d, x)
        H = d.shape[0]; top = d[: H * 3 // 4]
        out.append({
            "bright": float(np.mean(g[0][: H * 3 // 4])),
            "diff_mean": float(top.mean()),
            "diff_p99": float(np.percentile(top, 99)),
            "diff_frac10": float((top >= 10).mean()),
        })
    return {"clip": rel, "groups": out}

if __name__ == "__main__":
    clips = [l.strip() for l in (DATA / "clip_list.txt").read_text().splitlines() if l.strip()]
    with ProcessPoolExecutor() as ex:
        rows = list(ex.map(one, clips))
    (DATA / "group_stats.json").write_text(json.dumps(rows))
    print(len(rows), sum(len(r["groups"]) for r in rows))
