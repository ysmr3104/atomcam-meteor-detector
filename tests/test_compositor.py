"""Tests for the compositor module."""

from pathlib import Path

import cv2
import numpy as np
import pytest

from atomcam_meteor.exceptions import CompositorError
from atomcam_meteor.modules.compositor import Compositor


@pytest.fixture
def compositor():
    return Compositor()


class TestCompositor:
    def test_lighten_composite(self, compositor, tmp_path):
        img1 = np.zeros((100, 100, 3), dtype=np.uint8)
        img1[:, :50] = 200
        img2 = np.zeros((100, 100, 3), dtype=np.uint8)
        img2[:, 50:] = 150

        p1 = tmp_path / "img1.png"
        p2 = tmp_path / "img2.png"
        cv2.imwrite(str(p1), img1)
        cv2.imwrite(str(p2), img2)

        out = tmp_path / "composite.png"
        compositor.composite([p1, p2], out)
        result = cv2.imread(str(out))

        assert (result[:, 25, 0] >= 190).all()  # left side from img1
        assert (result[:, 75, 0] >= 140).all()  # right side from img2

    def test_incremental_composite(self, compositor, tmp_path):
        existing = np.full((100, 100, 3), 100, dtype=np.uint8)
        existing_path = tmp_path / "existing.png"
        cv2.imwrite(str(existing_path), existing)

        new_img = np.full((100, 100, 3), 200, dtype=np.uint8)
        new_path = tmp_path / "new.png"
        cv2.imwrite(str(new_path), new_img)

        out = tmp_path / "result.png"
        compositor.composite([new_path], out, existing_composite=existing_path)
        result = cv2.imread(str(out))
        assert np.all(result >= 190)

    def test_empty_input_raises(self, compositor, tmp_path):
        out = tmp_path / "out.png"
        with pytest.raises(CompositorError, match="No valid images"):
            compositor.composite([], out)

    def test_output_dir_created(self, compositor, tmp_path):
        img = np.full((50, 50, 3), 128, dtype=np.uint8)
        p = tmp_path / "img.png"
        cv2.imwrite(str(p), img)

        out = tmp_path / "subdir" / "composite.png"
        compositor.composite([p], out)
        assert out.exists()

    def test_invalid_image_skipped(self, compositor, tmp_path):
        valid = np.zeros((100, 100, 3), dtype=np.uint8)
        valid_path = tmp_path / "valid.png"
        cv2.imwrite(str(valid_path), valid)

        invalid_path = tmp_path / "invalid.png"
        invalid_path.write_bytes(b"not an image")

        out = tmp_path / "out.png"
        compositor.composite([invalid_path, valid_path], out)
        assert out.exists()


class TestCompositeMeteors:
    """星の点を消し、流星の筋だけを貼る合成。"""

    @staticmethod
    def _make_images(tmp_path, n=7):
        """全画像に動く星（点）があり、2 番目（下地ではない画像）だけに細長い筋と太い雲がある。"""
        rng = np.random.default_rng(0)
        paths = []
        for i in range(n):
            img = np.full((540, 960, 3), 30, np.uint8)
            # 星: 画像ごとに位置が違う小さな点
            for _ in range(15):
                x, y = rng.integers(20, 940), rng.integers(20, 380)
                cv2.circle(img, (int(x), int(y)), 2, (255, 255, 255), -1)
            if i == 1:
                cv2.line(img, (100, 100), (260, 160), (255, 255, 255), 3)  # 流星
                cv2.ellipse(img, (700, 200), (90, 40), 0, 0, 360, (120, 120, 120), -1)  # 雲
            p = tmp_path / f"{2 + i // 4:02d}_{10 + i:02d}_group{i}.png"
            cv2.imwrite(str(p), img)
            paths.append(p)
        return paths

    def test_keeps_meteor_and_drops_stars_and_clouds(self, compositor, tmp_path):
        paths = self._make_images(tmp_path)
        out = tmp_path / "out" / "c.jpg"

        compositor.composite_meteors(paths, out)

        result = cv2.imread(str(out), cv2.IMREAD_GRAYSCALE)
        assert result[130, 180] > 200  # 流星の上
        assert result[200, 700] < 80  # 雲は貼られない
        # 星は下地 1 枚分だけ（全画像の星が残る比較明合成より大幅に少ない）
        full = np.max([cv2.imread(str(p), cv2.IMREAD_GRAYSCALE) for p in paths], axis=0)
        assert (result[:380] > 200).sum() < (full[:380] > 200).sum() * 0.5

    def test_fewer_than_three_images_falls_back_to_lighten(self, compositor, tmp_path):
        paths = self._make_images(tmp_path, n=2)
        out = tmp_path / "c.jpg"

        compositor.composite_meteors(paths, out)

        assert out.exists()

    def test_sorts_by_time_across_midnight(self, compositor):
        from atomcam_meteor.modules.compositor import _time_key

        assert _time_key(Path("23_43_group5.png")) < _time_key(Path("01_14_group36.png"))
        assert _time_key(Path("18_group19.png")) is None
