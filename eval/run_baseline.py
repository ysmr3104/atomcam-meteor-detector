"""評価用クリップに現行の検出器を回し、結果を JSON と画像で保存する。

ラズパイの DB 設定（exclude_bottom_pct=25 など）と同じ値で動かす。
使い方: uv run python eval/run_baseline.py [出力ディレクトリ]
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from atomcam_meteor.config import DetectionConfig
from atomcam_meteor.modules.detector import MeteorDetector

DATA = Path(__file__).parent / "data"
# ラズパイの state.db の settings（2026-12-15 時点）
PI_CONFIG = DetectionConfig(exclude_bottom_pct=25.0)


def run_one(rel: str, out_root: str) -> dict:
    clip = DATA / "clips" / rel
    out_dir = Path(out_root) / Path(rel).parent
    result = MeteorDetector(PI_CONFIG).detect(clip, out_dir)
    return {
        "clip": rel,
        "detected": result.detected,
        "fps": result.fps,
        "groups": result.detection_groups,
        "group_lines": {str(k): v for k, v in result.group_lines.items()},
    }


def main() -> None:
    out_root = Path(sys.argv[1] if len(sys.argv) > 1 else DATA / "baseline")
    clips = [ln.strip() for ln in (DATA / "clip_list.txt").read_text().splitlines() if ln.strip()]
    with ProcessPoolExecutor() as ex:
        rows = list(ex.map(run_one, clips, [str(out_root)] * len(clips)))
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    n = sum(r["detected"] for r in rows)
    g = sum(len(r["groups"]) for r in rows)
    print(f"clips={len(rows)} detected={n} groups={g}")


if __name__ == "__main__":
    main()
