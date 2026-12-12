"""Pipeline orchestrator for meteor detection workflow."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from atomcam_meteor.config import AppConfig
from atomcam_meteor.exceptions import AtomcamError, CameraError
from atomcam_meteor.hooks import (
    DetectionEvent,
    ErrorEvent,
    HookRunner,
    NightCompleteEvent,
)
from atomcam_meteor.modules.compositor import Compositor
from atomcam_meteor.modules.concatenator import Concatenator
from atomcam_meteor.modules.detector import MeteorDetector
from atomcam_meteor.modules.downloader import Downloader
from atomcam_meteor.modules.extractor import ClipExtractor
from atomcam_meteor.services.db import FETCH_ERROR_KEY, ClipStatus, StateDB
from atomcam_meteor.services.schedule_resolver import (
    resolve_camera_config,
    resolve_detection_config,
    resolve_schedule,
)

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class PipelineResult:
    date_str: str
    clips_processed: int
    detections_found: int
    composite_path: Optional[str]
    video_path: Optional[str]
    dry_run: bool = False


class Pipeline:
    """Orchestrates the full detection pipeline with dependency injection."""

    def __init__(
        self,
        config: AppConfig,
        *,
        dry_run: bool = False,
        hooks: HookRunner | None = None,
        downloader: Downloader | None = None,
        detector: MeteorDetector | None = None,
        compositor: Compositor | None = None,
        concatenator: Concatenator | None = None,
        extractor: ClipExtractor | None = None,
        db: StateDB | None = None,
    ) -> None:
        self._config = config
        self._dry_run = dry_run
        self._hooks = hooks or HookRunner()
        self._downloader = downloader or Downloader(config.camera)
        self._detector = detector or MeteorDetector(config.detection)
        self._compositor = compositor or Compositor()
        self._concatenator = concatenator or Concatenator()
        self._extractor = extractor or ClipExtractor(config.detection)
        self._db = db

    def execute(self, date_str: str | None = None) -> PipelineResult:
        """Run the full pipeline for a given night.

        If date_str is None, determines the current observation date automatically:
        before noon = today's date (last night), after noon = tomorrow's date (tonight).
        Date format is YYYYMMDD.
        """
        if date_str is None:
            date_str = self._determine_date()

        logger.info("Pipeline starting for date: %s (dry_run=%s)", date_str, self._dry_run)

        download_dir = self._config.paths.resolve_download_dir()
        output_dir = self._config.paths.resolve_output_dir() / date_str

        # 検出設定の解決（DB → YAML）
        resolved_detection = resolve_detection_config(
            self._db.settings if self._db else None,
            self._config.detection,
        )
        if resolved_detection is not self._config.detection:
            self._detector = MeteorDetector(resolved_detection)
            self._extractor = ClipExtractor(resolved_detection)

        # カメラ設定の解決（DB → YAML）
        resolved_camera = resolve_camera_config(
            self._db.settings if self._db else None,
            self._config.camera,
        )
        if resolved_camera is not self._config.camera:
            self._downloader = Downloader(resolved_camera)

        # スケジュール解決（DB → YAML → 薄明計算）
        start_time, end_time = resolve_schedule(
            self._db.settings if self._db else None,
            self._config.schedule,
            date_str,
        )

        # Build list of (date_for_dir, hour) pairs
        time_slots = self._build_time_slots(date_str, start_time, end_time)
        time_slots = self._filter_available_slots(time_slots)

        clips_processed = 0
        detections_found = 0
        detected_images: list[Path] = []
        new_detected_images: list[Path] = []
        clips_fetched = 0
        fetch_errors: list[str] = []

        for slot_date, hour in time_slots:
            try:
                if self._dry_run:
                    logger.info("[DRY-RUN] Would process %s hour %02d", slot_date, hour)
                    continue

                downloaded = self._downloader.download_hour(slot_date, hour, download_dir)
                clips_fetched += len(downloaded)

                for clip_url, local_path in downloaded:
                    minute = int(local_path.stem)
                    if not self._clip_in_range(hour, minute, start_time, end_time):
                        logger.debug("Clip %02d:%02d outside range, skipping", hour, minute)
                        continue
                    clips_processed += 1

                    if self._db:
                        self._db.clips.upsert_clip(
                            clip_url, date_str, hour, minute,
                            local_path=str(local_path),
                            status=ClipStatus.DOWNLOADED,
                        )
                        existing = self._db.clips.get_clip(clip_url)
                        if existing and existing["status"] in (
                            ClipStatus.DETECTED,
                            ClipStatus.NO_DETECTION,
                            ClipStatus.ERROR,
                        ):
                            logger.debug("Skipping already-processed clip: %s", clip_url)
                            if (
                                existing["status"] == ClipStatus.DETECTED
                                and existing.get("detection_image")
                            ):
                                detected_images.extend(self._group_images_for_clip(existing))
                                detections_found += 1
                            continue

                    try:
                        result = self._detector.detect(local_path, output_dir)
                    except AtomcamError as exc:
                        logger.error("Detection error for %s: %s", local_path, exc)
                        if self._db:
                            self._db.clips.update_clip_status(
                                clip_url, ClipStatus.ERROR, error_message=str(exc)
                            )
                        self._hooks.fire_error(ErrorEvent(
                            stage="detection", error=str(exc),
                            context={"clip_url": clip_url},
                        ))
                        continue

                    if result.detected:
                        detections_found += 1
                        # 合成には検出した 1 秒分のグループ画像だけを使う
                        # （クリップ全体 60 秒の画像は星の軌跡や無関係な筋が入る）
                        detected_images.extend(result.crop_paths)
                        new_detected_images.extend(result.crop_paths)

                        # Extract short clips around detected groups
                        detected_video_json = self._extract_short_clips(
                            local_path, result, output_dir,
                        )

                        if self._db:
                            self._db.clips.update_clip_status(
                                clip_url, ClipStatus.DETECTED,
                                detection_image=str(result.image_path) if result.image_path else None,
                                detected_video=detected_video_json,
                                line_count=result.line_count,
                            )
                            self._save_detections(clip_url, result)

                        self._hooks.fire_detection(DetectionEvent(
                            date_str=date_str,
                            hour=hour,
                            minute=minute,
                            line_count=result.line_count,
                            image_path=str(result.image_path) if result.image_path else "",
                            clip_path=str(local_path),
                        ))
                    else:
                        if self._db:
                            self._db.clips.update_clip_status(
                                clip_url, ClipStatus.NO_DETECTION,
                            )

            except AtomcamError as exc:
                logger.error("Error processing hour %s/%02d: %s", slot_date, hour, exc)
                if isinstance(exc, CameraError):
                    fetch_errors.append(str(exc))
                self._hooks.fire_error(ErrorEvent(
                    stage="download", error=str(exc),
                    context={"date": slot_date, "hour": hour},
                ))

        if self._dry_run:
            return PipelineResult(
                date_str=date_str, clips_processed=0, detections_found=0,
                composite_path=None, video_path=None, dry_run=True,
            )

        if time_slots:
            self._record_fetch_status(
                date_str, resolved_camera.host, clips_fetched, fetch_errors,
            )

        composite_path: str | None = None
        comp_out = output_dir / f"{date_str}_composite.jpg"

        if new_detected_images:
            try:
                # 流星だけを貼る合成は、その夜の全グループ画像から毎回作り直す
                self._build_composites(detected_images, comp_out)
                composite_path = str(comp_out)
            except AtomcamError as exc:
                logger.error("Compositing failed: %s", exc)
                self._hooks.fire_error(ErrorEvent(
                    stage="composite", error=str(exc), context={"date": date_str},
                ))
        elif comp_out.exists():
            composite_path = str(comp_out)

        if self._db:
            all_detected = self._db.clips.get_detected_clips(date_str)
            cumulative_count = len(all_detected)
            existing_output = self._db.nights.get_output(date_str)
            existing_video = (
                existing_output.get("concat_video") if existing_output else None
            )

            self._db.nights.upsert_output(
                date_str,
                composite_image=composite_path,
                concat_video=existing_video,
                detection_count=cumulative_count,
            )

        self._hooks.fire_night_complete(NightCompleteEvent(
            date_str=date_str,
            detection_count=detections_found,
            composite_path=composite_path,
            video_path=None,
        ))

        logger.info(
            "Pipeline complete: %d clips, %d detections",
            clips_processed, detections_found,
        )

        return PipelineResult(
            date_str=date_str,
            clips_processed=clips_processed,
            detections_found=detections_found,
            composite_path=composite_path,
            video_path=None,
        )

    def _record_fetch_status(
        self, date_str: str, host: str, clips_fetched: int, errors: list[str],
    ) -> None:
        """Remember whether the last run could get recordings from the camera.

        The dashboard shows the stored message until a later run succeeds.
        Getting no clips at all counts as a failure even without an error,
        because another device may have taken over the camera's address.
        """
        if errors:
            message = f"カメラ {host} から録画を取得できませんでした: {errors[-1]}"
        elif clips_fetched == 0:
            message = f"カメラ {host} に録画が1本も見つかりませんでした"
        else:
            message = None

        if message is not None:
            logger.error("%s (date=%s)", message, date_str)
            if not errors:
                self._hooks.fire_error(ErrorEvent(
                    stage="download", error=message, context={"date": date_str},
                ))

        if not self._db:
            return
        if message is None:
            self._db.settings.delete_by_prefix(FETCH_ERROR_KEY)
        else:
            self._db.settings.set(
                FETCH_ERROR_KEY,
                json.dumps({"date_str": date_str, "message": message}, ensure_ascii=False),
            )

    def redetect_from_local(
        self,
        date_str: str | None = None,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> PipelineResult:
        """Re-run detection on already-downloaded local files (no camera access).

        Scans the download directory for existing MP4 files matching the
        observation night's time slots and runs detection on each.
        """
        if date_str is None:
            date_str = self._determine_date()

        logger.info("Redetect starting for date: %s (local files only)", date_str)

        download_dir = self._config.paths.resolve_download_dir()
        output_dir = self._config.paths.resolve_output_dir() / date_str

        # 検出設定の解決（DB → YAML）
        resolved_detection = resolve_detection_config(
            self._db.settings if self._db else None,
            self._config.detection,
        )
        if resolved_detection is not self._config.detection:
            self._detector = MeteorDetector(resolved_detection)
            self._extractor = ClipExtractor(resolved_detection)

        # カメラ設定の解決（DB → YAML）— clip_url 生成に使用
        resolved_camera = resolve_camera_config(
            self._db.settings if self._db else None,
            self._config.camera,
        )

        # スケジュール解決（DB → YAML → 薄明計算）
        start_time, end_time = resolve_schedule(
            self._db.settings if self._db else None,
            self._config.schedule,
            date_str,
        )

        time_slots = self._build_time_slots(date_str, start_time, end_time)

        # 事前にクリップ総数をカウント
        all_mp4_files: list[tuple[str, int, Path]] = []
        for slot_date, hour in time_slots:
            hour_dir = download_dir / slot_date / f"{hour:02d}"
            if not hour_dir.is_dir():
                continue
            for mp4_file in sorted(hour_dir.glob("*.mp4")):
                minute = int(mp4_file.stem)
                if not self._clip_in_range(hour, minute, start_time, end_time):
                    continue
                all_mp4_files.append((slot_date, hour, mp4_file))

        total = len(all_mp4_files)
        clips_processed = 0
        detections_found = 0
        detected_images: list[Path] = []
        for slot_date, hour, mp4_file in all_mp4_files:
            if cancel_event is not None and cancel_event.is_set():
                logger.info("Redetect cancelled at %d/%d clips", clips_processed, total)
                break

            minute = int(mp4_file.stem)
            clips_processed += 1
            clip_url = (
                f"http://{resolved_camera.host}"
                f"/{resolved_camera.base_path}"
                f"/{slot_date}/{hour:02d}/{mp4_file.name}"
            )

            if self._db:
                self._db.clips.upsert_clip(
                    clip_url, date_str, hour, minute,
                    local_path=str(mp4_file),
                    status=ClipStatus.DOWNLOADED,
                )

            try:
                result = self._detector.detect(mp4_file, output_dir)
            except AtomcamError as exc:
                logger.error("Detection error for %s: %s", mp4_file, exc)
                if self._db:
                    self._db.clips.update_clip_status(
                        clip_url, ClipStatus.ERROR, error_message=str(exc),
                    )
                self._hooks.fire_error(ErrorEvent(
                    stage="detection", error=str(exc),
                    context={"clip_url": clip_url},
                ))
                if progress_callback is not None:
                    progress_callback(clips_processed, total)
                continue

            if result.detected:
                detections_found += 1
                detected_images.extend(result.crop_paths)

                detected_video_json = self._extract_short_clips(
                    mp4_file, result, output_dir,
                )

                if self._db:
                    self._db.clips.update_clip_status(
                        clip_url, ClipStatus.DETECTED,
                        detection_image=str(result.image_path) if result.image_path else None,
                        detected_video=detected_video_json,
                        line_count=result.line_count,
                    )
                    self._save_detections(clip_url, result)

                self._hooks.fire_detection(DetectionEvent(
                    date_str=date_str,
                    hour=hour,
                    minute=minute,
                    line_count=result.line_count,
                    image_path=str(result.image_path) if result.image_path else "",
                    clip_path=str(mp4_file),
                ))
            else:
                if self._db:
                    self._db.clips.update_clip_status(
                        clip_url, ClipStatus.NO_DETECTION,
                    )

            if progress_callback is not None:
                progress_callback(clips_processed, total)

        composite_path: str | None = None
        if detected_images:
            try:
                comp_out = output_dir / f"{date_str}_composite.jpg"
                self._build_composites(detected_images, comp_out)
                composite_path = str(comp_out)
            except AtomcamError as exc:
                logger.error("Compositing failed: %s", exc)
                self._hooks.fire_error(ErrorEvent(
                    stage="composite", error=str(exc), context={"date": date_str},
                ))

        if self._db:
            all_detected = self._db.clips.get_detected_clips(date_str)
            cumulative_count = len(all_detected)
            self._db.nights.upsert_output(
                date_str,
                composite_image=composite_path,
                concat_video=None,
                detection_count=cumulative_count,
            )

        self._hooks.fire_night_complete(NightCompleteEvent(
            date_str=date_str,
            detection_count=detections_found,
            composite_path=composite_path,
            video_path=None,
        ))

        logger.info(
            "Redetect complete: %d clips, %d detections",
            clips_processed, detections_found,
        )

        return PipelineResult(
            date_str=date_str,
            clips_processed=clips_processed,
            detections_found=detections_found,
            composite_path=composite_path,
            video_path=None,
        )

    def rebuild_outputs(self, date_str: str) -> PipelineResult:
        """Rebuild both composite and concatenated video (backward-compat wrapper)."""
        result = self.rebuild_composite(date_str)
        result2 = self.rebuild_concatenation(date_str)
        return PipelineResult(
            date_str=date_str,
            clips_processed=0,
            detections_found=result.detections_found,
            composite_path=result.composite_path,
            video_path=result2.video_path,
        )

    def _build_composites(self, images: list[Path], comp_out: Path) -> None:
        """合成画像を 2 種類作る。

        - ``<date>_composite.jpg``: 星の点を消し、流星の筋だけを貼ったもの（ダッシュボードに表示）
        - ``<date>_composite_full.jpg``: 従来の比較明合成（落ちた流星がないか見比べる用）
        """
        self._compositor.composite_meteors(images, comp_out)
        full_out = comp_out.with_name(f"{comp_out.stem}_full{comp_out.suffix}")
        try:
            self._compositor.composite(images, full_out)
        except AtomcamError as exc:
            logger.warning("Full lighten composite failed: %s", exc)

    def _group_images_for_clip(self, clip: dict) -> list[Path]:
        """合成に使うグループ画像（除外されていないもの）を返す。

        グループ単位のレコードが無い古いデータは、クリップ単位の除外と
        クリップ全体の検出画像で代用する。
        """
        if self._db is None:
            return []
        detections = self._db.detections.get_detections_by_clip(clip["id"])
        if not detections:
            if clip.get("excluded") or not clip.get("detection_image"):
                return []
            return [Path(clip["detection_image"])]
        return [
            Path(d["crop_image"])
            for d in detections
            if not d["excluded"] and d.get("crop_image")
        ]

    def rebuild_composite(self, date_str: str) -> PipelineResult:
        """除外されていないグループ画像（検出した 1 秒分）だけで合成を作り直す。

        全グループが除外されたクリップは合成に含めない。
        """
        if self._db is None:
            raise AtomcamError("Database required for rebuild_composite")

        output_dir = self._config.paths.resolve_output_dir() / date_str
        clips = self._db.clips.get_detected_clips(date_str)

        images: list[Path] = []
        included_clip_count = 0

        for clip in clips:
            group_images = self._group_images_for_clip(clip)
            if not group_images:
                continue
            images.extend(group_images)
            included_clip_count += 1

        composite_path: str | None = None

        if images:
            try:
                comp_out = output_dir / f"{date_str}_composite.jpg"
                self._build_composites(images, comp_out)
                composite_path = str(comp_out)
            except AtomcamError as exc:
                logger.error("Rebuild compositing failed: %s", exc)

        # Preserve existing concat_video
        existing = self._db.nights.get_output(date_str)
        existing_video = existing.get("concat_video") if existing else None

        self._db.nights.upsert_output(
            date_str,
            composite_image=composite_path,
            concat_video=existing_video,
            detection_count=included_clip_count,
        )

        return PipelineResult(
            date_str=date_str,
            clips_processed=0,
            detections_found=included_clip_count,
            composite_path=composite_path,
            video_path=existing_video,
        )

    def _video_paths_for_clip(self, clip: dict) -> list[Path]:
        """結合動画に使う切り出し動画（除外されていないもの）を返す。

        合成と同じく、グループ単位のレコードがあればその除外フラグで決め、
        無い古いデータはクリップ単位の除外で決める。
        切り出し動画は近いグループを 1 本にまとめているので、除外していない
        グループを 1 つでも含む動画は残す。
        """
        if self._db is None:
            return []
        paths = [Path(p) for p in self._db.clips.get_detected_video_paths(clip)]
        detections = self._db.detections.get_detections_by_clip(clip["id"])
        if not detections:
            return [] if clip.get("excluded") else paths
        included = [d for d in detections if not d["excluded"]]
        if not included:
            return []
        if len(included) == len(detections):
            return paths

        def group_index(detection: dict) -> int | None:
            match = re.search(r"_group(\d+)\.png$", detection.get("crop_image") or "")
            return int(match.group(1)) if match else None

        all_groups = [group_index(d) for d in detections]
        kept_groups = [group_index(d) for d in included]
        if None in all_groups:
            return paths
        # fps は時間範囲の計算に使われない
        ranges = self._extractor.compute_time_ranges(
            [g for g in all_groups if g is not None], fps=0,
        )
        if len(ranges) != len(paths):
            # 切り出し失敗や設定変更で対応が取れないときは、残す検出を落とさない
            return paths
        exposure = self._config.detection.exposure_duration_sec
        return [
            path
            for path, time_range in zip(paths, ranges, strict=True)
            if any(
                time_range.start_sec <= g * exposure < time_range.end_sec
                for g in kept_groups
                if g is not None
            )
        ]

    def rebuild_concatenation(self, date_str: str) -> PipelineResult:
        """Rebuild concatenated video from non-excluded detected clips."""
        if self._db is None:
            raise AtomcamError("Database required for rebuild_concatenation")

        output_dir = self._config.paths.resolve_output_dir() / date_str
        clips = self._db.clips.get_detected_clips(date_str)

        all_clip_paths: list[Path] = []
        included_clip_count = 0
        for c in clips:
            paths = self._video_paths_for_clip(c)
            if paths:
                all_clip_paths.extend(paths)
                included_clip_count += 1

        video_path: str | None = None

        if all_clip_paths:
            try:
                vid_out = output_dir / f"{date_str}_meteors.mp4"
                self._concatenator.concatenate(all_clip_paths, vid_out)
                video_path = str(vid_out)
            except AtomcamError as exc:
                logger.error("Rebuild concatenation failed: %s", exc)

        # Preserve existing composite_image
        existing = self._db.nights.get_output(date_str)
        existing_composite = existing.get("composite_image") if existing else None
        existing_count = (
            existing.get("detection_count", included_clip_count)
            if existing else included_clip_count
        )

        self._db.nights.upsert_output(
            date_str,
            composite_image=existing_composite,
            concat_video=video_path,
            detection_count=existing_count,
        )

        return PipelineResult(
            date_str=date_str,
            clips_processed=0,
            detections_found=included_clip_count,
            composite_path=existing_composite,
            video_path=video_path,
        )

    def _save_detections(self, clip_url: str, result: object) -> None:
        """検出グループ単位で detection レコードを DB に保存する。"""
        from atomcam_meteor.modules.detector import DetectionResult

        assert isinstance(result, DetectionResult)
        if self._db is None or not result.detection_groups:
            return

        clip = self._db.clips.get_clip(clip_url)
        if clip is None:
            return

        clip_id = clip["id"]
        # 1グループ = 1レコード（フルフレーム合成画像付き）
        lines = [(0, 0, 0, 0)] * len(result.detection_groups)
        crop_paths = [str(p) for p in result.crop_paths]
        while len(crop_paths) < len(lines):
            crop_paths.append("")

        self._db.detections.bulk_insert(clip_id, lines, crop_paths)

    def _extract_short_clips(
        self, local_path: Path, result: object, output_dir: Path
    ) -> str:
        """Extract short clips and return a JSON array of paths.

        Falls back to the original video path on failure.
        """
        from atomcam_meteor.modules.detector import DetectionResult

        assert isinstance(result, DetectionResult)
        try:
            time_ranges = self._extractor.compute_time_ranges(
                result.detection_groups, result.fps,
            )
            if time_ranges:
                extracted = self._extractor.extract(local_path, time_ranges, output_dir)
                return json.dumps([str(p) for p in extracted])
        except AtomcamError as exc:
            logger.warning("Clip extraction failed, using original: %s", exc)

        # Fallback: store the original video path
        return json.dumps([str(local_path)])

    def _determine_date(self) -> str:
        """Determine the observation date string (YYYYMMDD).

        Before noon: use today's date (observation was last night).
        After noon: use tomorrow's date (observation will be tonight).
        """
        now = datetime.now()
        if now.hour < 12:
            target = now
        else:
            target = now + timedelta(days=1)
        return target.strftime("%Y%m%d")

    def _filter_available_slots(
        self, slots: list[tuple[str, int]],
    ) -> list[tuple[str, int]]:
        """Remove time slots that are still in the future.

        When the pipeline runs during the observation night (e.g. at 23:00),
        hours that haven't started yet (0-5) would produce unnecessary HTTP
        requests to the camera.  This filter keeps only past-or-current slots.
        """
        now = datetime.now()
        available: list[tuple[str, int]] = []
        for slot_date, hour in slots:
            slot_dt = datetime.strptime(slot_date, "%Y%m%d").replace(hour=hour)
            if slot_dt <= now:
                available.append((slot_date, hour))
        return available

    def _clip_in_range(
        self, hour: int, minute: int, start_time: str, end_time: str,
    ) -> bool:
        """指定の (hour, minute) が観測時間範囲内かを判定する。"""
        start_h, start_m = (int(x) for x in start_time.split(":"))
        end_h, end_m = (int(x) for x in end_time.split(":"))

        clip = hour * 60 + minute
        start = start_h * 60 + start_m
        end = end_h * 60 + end_m

        if start >= end:  # 日付またぎ
            return clip >= start or clip < end
        else:
            return start <= clip < end

    def _build_time_slots(
        self, date_str: str, start_time: str, end_time: str,
    ) -> list[tuple[str, int]]:
        """Build (directory_date, hour) pairs for the observation night.

        An observation night spans from start_time to end_time.
        When crossing midnight, the evening hours use the previous day's
        directory and the morning hours use the current day's directory.
        """
        target = datetime.strptime(date_str, "%Y%m%d")
        prev_day = (target - timedelta(days=1)).strftime("%Y%m%d")

        start_h, start_m = (int(x) for x in start_time.split(":"))
        end_h, end_m = (int(x) for x in end_time.split(":"))
        start_total = start_h * 60 + start_m
        end_total = end_h * 60 + end_m

        slots: list[tuple[str, int]] = []
        if start_total >= end_total:  # 日付をまたぐ (例: 22:00→06:00)
            for h in range(start_h, 24):
                slots.append((prev_day, h))
            end_h_inclusive = end_h + 1 if end_m > 0 else end_h
            for h in range(0, end_h_inclusive):
                slots.append((date_str, h))
        else:  # 同日内 (例: 01:00→05:00)
            end_h_inclusive = end_h + 1 if end_m > 0 else end_h
            for h in range(start_h, end_h_inclusive):
                slots.append((date_str, h))

        return slots
