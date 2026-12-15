"""ラベル付け用の一覧画像（直線周辺の切り出し＋ID）を作る。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import cv2
import numpy as np

DATA = Path(__file__).parent / "data"
s = (DATA / "labeler.html").read_text()
items = json.loads(re.search(r"const items=(\[.*?\]);let i", s, re.S).group(1))
C, COLS, ROWS = 320, 4, 4
for n in range(0, len(items), COLS * ROWS):
    tiles = []
    for k, it in enumerate(items[n:n + COLS * ROWS]):
        im = cv2.imread(str(DATA / it["img"]))
        h, w = im.shape[:2]
        xs = [v for l in it["lines"] for v in (l[0], l[2])]
        ys = [v for l in it["lines"] for v in (l[1], l[3])]
        cx, cy = (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2
        half = max(160, (max(max(xs) - min(xs), max(ys) - min(ys)) // 2) + 40)
        x0, y0 = max(0, min(w - 2 * half, cx - half)), max(0, min(h - 2 * half, cy - half))
        crop = im[y0:y0 + 2 * half, x0:x0 + 2 * half]
        crop = cv2.resize(crop, (C, C))
        sc = C / (2 * half)
        for l in it["lines"]:
            cv2.line(crop, (int((l[0]-x0)*sc), int((l[1]-y0)*sc)), (int((l[2]-x0)*sc), int((l[3]-y0)*sc)), (0, 0, 255), 1)
        cv2.putText(crop, f"{n+k} r{it['run']}", (4, 16), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        tiles.append(crop)
    while len(tiles) < COLS * ROWS:
        tiles.append(np.zeros((C, C, 3), np.uint8))
    rows = [np.hstack(tiles[r*COLS:(r+1)*COLS]) for r in range(ROWS)]
    cv2.imwrite(str(DATA / "sheets" / f"sheet{n//(COLS*ROWS):02d}.jpg"), np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 85])
print(len(items))
