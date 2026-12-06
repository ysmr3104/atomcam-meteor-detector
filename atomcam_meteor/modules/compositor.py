"""Create lighten composite images (比較明合成)."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from atomcam_meteor.exceptions import CompositorError

logger = logging.getLogger(__name__)


# 流星だけを貼る合成の調整値（2026-12-02 の 1 夜分で調整）
_BG_WINDOW = 9  # 背景（中央値）を作るときに使う、時刻の近い画像の枚数
_DIFF_STRONG = 35  # 背景との差がこれ以上なら「確かに明るい」画素
_DIFF_WEAK = 18  # 背景との差がこれ以上なら、流星の候補領域に含める
_MIN_LENGTH = 18  # 流星とみなす筋の最小の長さ（px）
_MAX_WIDTH = 10  # 筋の平均の太さの上限（px）。太い形は雲として外す
_MAX_SHORT_SIDE = 21  # 外接する回転矩形の短辺の上限（px）
_MIN_ELONGATION = 12  # 細長さ（共分散の固有値の比）の下限。星の点を外す
_MIN_STRONG_PIXELS = 6
_SKIP_BOTTOM_RATIO = 0.25  # 画面の下 25% は地上の光なので対象にしない


def _time_key(path: Path) -> tuple[int, int] | None:
    """`02_43_group5.png` のファイル名から、夜を通した時刻の並びを返す。"""
    m = re.match(r"^(\d{2})_(\d{2})_", path.name)
    if m is None:
        return None
    return ((int(m.group(1)) - 12) % 24, int(m.group(2)))


class Compositor:
    """Combines multiple images using lighten blending (pixel-wise maximum)."""

    @staticmethod
    def _meteor_mask(image: np.ndarray, background: np.ndarray) -> np.ndarray:
        """背景との差から、細長い筋（流星）だけを残したマスクを返す（0/255）。"""
        h, w = image.shape[:2]
        diff = cv2.GaussianBlur(
            cv2.subtract(
                cv2.cvtColor(image, cv2.COLOR_BGR2GRAY),
                cv2.cvtColor(background, cv2.COLOR_BGR2GRAY),
            ),
            (3, 3),
            0,
        )
        strong = diff > _DIFF_STRONG
        weak = (diff > _DIFF_WEAK).astype(np.uint8)
        weak = cv2.morphologyEx(weak, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(weak)

        mask = np.zeros((h, w), np.uint8)
        for c in range(1, count):
            x, y, cw, ch, _area = stats[c]
            if max(cw, ch) < 14 or y > h * (1 - _SKIP_BOTTOM_RATIO):
                continue
            ys, xs = np.nonzero(labels[y : y + ch, x : x + cw] == c)
            ys, xs = ys + y, xs + x
            pts = np.column_stack([xs, ys]).astype(np.float32)
            (_, (a1, a2), _) = cv2.minAreaRect(pts)
            long_side, short_side = max(a1, a2), max(min(a1, a2), 1.0)
            if long_side < _MIN_LENGTH or short_side > _MAX_SHORT_SIDE:
                continue
            if len(xs) / long_side > _MAX_WIDTH:
                continue
            eig = np.linalg.eigvalsh(np.cov(pts.T))
            if eig[1] / max(eig[0], 0.1) < _MIN_ELONGATION:
                continue
            if strong[ys, xs].sum() < _MIN_STRONG_PIXELS:
                continue
            mask[ys, xs] = 255
        return cv2.GaussianBlur(
            cv2.dilate(mask, np.ones((7, 7), np.uint8)), (7, 7), 0
        )

    def composite_meteors(self, image_paths: list[Path], output_path: Path) -> Path:
        """星の点を残さず、流星の筋だけを重ねた合成画像を作る。

        下地は時刻が真ん中の画像（星は 1 回分だけ写る）。各画像から、時刻の近い
        画像の中央値（星も流星も消えた背景）を引き、残った細長い筋だけを下地に貼る。
        ファイル名が ``HH_MM_`` で始まるときは、夜を通した時刻順に並べ替える。
        画像が 3 枚未満のときは背景を作れないので、通常の比較明合成にする。
        """
        paths = list(image_paths)
        if all(_time_key(p) is not None for p in paths):
            paths.sort(key=lambda p: _time_key(p) or (0, 0))

        cache: dict[int, np.ndarray | None] = {}

        def load(i: int) -> np.ndarray | None:
            if i not in cache:
                if len(cache) >= _BG_WINDOW + 3:
                    cache.pop(next(iter(cache)))
                img = cv2.imread(str(paths[i]))
                if img is None:
                    logger.warning("Failed to load image, skipping: %s", paths[i])
                cache[i] = img
            return cache[i]

        if len(paths) < 3:
            return self.composite(paths, output_path)

        base = load(len(paths) // 2)
        if base is None:
            return self.composite(paths, output_path)

        result = base.copy()
        for i in range(len(paths)):
            image = load(i)
            if image is None or image.shape != base.shape:
                continue
            k = min(_BG_WINDOW, len(paths))
            start = min(max(0, i - k // 2), len(paths) - k)
            window = [
                im for j in range(start, start + k)
                if (im := load(j)) is not None and im.shape == base.shape
            ]
            background = np.median(np.stack(window), axis=0).astype(np.uint8)
            alpha = self._meteor_mask(image, background)[..., None] / 255.0
            layer = (base * (1 - alpha) + image * alpha).astype(np.uint8)
            result = np.maximum(result, layer)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(output_path), result)
        logger.info("Meteor composite saved: %s", output_path)
        return output_path

    @staticmethod
    def mask_lines(
        image: np.ndarray,
        lines: list[tuple[int, int, int, int]],
        padding: int = 80,
        min_size: int = 120,
    ) -> np.ndarray:
        """Black out rectangular regions around specified line coordinates.

        Uses the same region computation as MeteorDetector._save_line_crops.
        """
        result = image.copy()
        h, w = result.shape[:2]
        for x1, y1, x2, y2 in lines:
            cy1 = max(0, min(y1, y2) - padding)
            cy2 = min(h, max(y1, y2) + padding)
            cx1 = max(0, min(x1, x2) - padding)
            cx2 = min(w, max(x1, x2) + padding)
            if cy2 - cy1 < min_size:
                mid = (cy1 + cy2) // 2
                cy1 = max(0, mid - min_size // 2)
                cy2 = min(h, cy1 + min_size)
            if cx2 - cx1 < min_size:
                mid = (cx1 + cx2) // 2
                cx1 = max(0, mid - min_size // 2)
                cx2 = min(w, cx1 + min_size)
            result[cy1:cy2, cx1:cx2] = 0
        return result

    def composite(
        self,
        image_paths: list[Path],
        output_path: Path,
        existing_composite: Optional[Path] = None,
    ) -> Path:
        """Create a lighten composite from the given images.

        If *existing_composite* is provided and exists on disk, it is used as
        the starting image so that composites can be built incrementally.

        Returns *output_path* after writing the result.

        Raises ``CompositorError`` when no valid images could be loaded.
        """
        result: np.ndarray | None = None

        if existing_composite is not None and existing_composite.exists():
            result = cv2.imread(str(existing_composite))
            if result is None:
                logger.warning(
                    "Failed to load existing composite: %s", existing_composite
                )

        for path in image_paths:
            image = cv2.imread(str(path))
            if image is None:
                logger.warning("Failed to load image, skipping: %s", path)
                continue

            if result is None:
                result = image
            elif image.shape != result.shape:
                logger.warning(
                    "Size mismatch (%s vs %s), skipping: %s",
                    result.shape,
                    image.shape,
                    path,
                )
            else:
                result = np.maximum(result, image)

        if result is None:
            raise CompositorError("No valid images to composite")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(output_path), result)
        logger.info("Composite saved: %s", output_path)
        return output_path
