from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.config import CameraConfig, DoorLineConfig, VisionConfig

logger = logging.getLogger("labk.vision")

try:
    import cv2
except ImportError:
    cv2 = None

try:
    from ultralytics import YOLO
except ImportError:
    YOLO = None


@dataclass
class _TrackMem:
    last_x: float
    last_y: float
    anchor_x: float
    anchor_y: float
    last_side: int
    frames: int
    last_seen: float
    last_cross: float = -1e9


@dataclass
class _BoxTrack:
    track_id: int
    box: tuple[float, float, float, float]
    last_seen: float


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0.0 else 0.0


def _box_center(b: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5)


class SimpleBoxTracker:
    def __init__(
        self,
        iou_threshold: float = 0.20,
        max_center_dist_norm: float = 0.22,
        max_age_sec: float = 0.9,
    ) -> None:
        self.iou_threshold = iou_threshold
        self.max_center_dist_norm = max_center_dist_norm
        self.max_age_sec = max_age_sec
        self._next_id = 1
        self._tracks: dict[int, _BoxTrack] = {}

    def update(
        self,
        boxes: list[tuple[float, float, float, float]],
        frame_w: int,
        frame_h: int,
        now: float | None = None,
    ) -> list[tuple[int, float, float, float, float]]:
        ts = now if now is not None else time.monotonic()
        diag = math.hypot(max(frame_w, 1), max(frame_h, 1))

        candidates: list[tuple[float, int, int]] = []
        for tid, tr in self._tracks.items():
            tcx, tcy = _box_center(tr.box)
            for idx, box in enumerate(boxes):
                iou = _box_iou(tr.box, box)
                bcx, bcy = _box_center(box)
                dist_norm = math.hypot(bcx - tcx, bcy - tcy) / diag
                if iou >= self.iou_threshold:
                    score = 1.0 + iou
                elif dist_norm <= self.max_center_dist_norm:
                    score = max(0.0, 1.0 - dist_norm / self.max_center_dist_norm)
                else:
                    continue
                candidates.append((score, tid, idx))

        candidates.sort(key=lambda item: item[0], reverse=True)
        matched_tids: set[int] = set()
        matched_idxs: set[int] = set()
        output: list[tuple[int, float, float, float, float]] = []

        for _, tid, idx in candidates:
            if tid in matched_tids or idx in matched_idxs:
                continue
            matched_tids.add(tid)
            matched_idxs.add(idx)
            box = boxes[idx]
            self._tracks[tid].box = box
            self._tracks[tid].last_seen = ts
            output.append((tid, box[0], box[1], box[2], box[3]))

        for idx, box in enumerate(boxes):
            if idx in matched_idxs:
                continue
            tid = self._next_id
            self._next_id += 1
            self._tracks[tid] = _BoxTrack(track_id=tid, box=box, last_seen=ts)
            output.append((tid, box[0], box[1], box[2], box[3]))

        stale = [tid for tid, tr in self._tracks.items() if (ts - tr.last_seen) > self.max_age_sec]
        for tid in stale:
            del self._tracks[tid]

        return output


def _signed_side(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> int:
    val = (bx - ax) * (py - ay) - (by - ay) * (px - ax)
    if abs(val) < 1e-6:
        return 0
    return 1 if val > 0.0 else -1


def _signed_dist_to_line(
    ax: float, ay: float, bx: float, by: float, px: float, py: float
) -> float:
    length = math.hypot(bx - ax, by - ay)
    if length < 1e-6:
        return 0.0
    return ((bx - ax) * (py - ay) - (by - ay) * (px - ax)) / length


def _segments_intersect(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
) -> bool:
    def _on_seg(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> bool:
        return (
            min(px, rx) - 1e-6 <= qx <= max(px, rx) + 1e-6
            and min(py, ry) - 1e-6 <= qy <= max(py, ry) + 1e-6
        )

    o1 = _signed_side(ax, ay, bx, by, cx, cy)
    o2 = _signed_side(ax, ay, bx, by, dx, dy)
    o3 = _signed_side(cx, cy, dx, dy, ax, ay)
    o4 = _signed_side(cx, cy, dx, dy, bx, by)

    if o1 != o2 and o3 != o4:
        return True
    if o1 == 0 and _on_seg(ax, ay, cx, cy, bx, by):
        return True
    if o2 == 0 and _on_seg(ax, ay, dx, dy, bx, by):
        return True
    if o3 == 0 and _on_seg(cx, cy, ax, ay, dx, dy):
        return True
    if o4 == 0 and _on_seg(cx, cy, bx, by, dx, dy):
        return True
    return False


class LineCrossTracker:
    def __init__(
        self,
        line: DoorLineConfig,
        min_track_frames: int = 3,
        per_track_cooldown_sec: float = 5.0,
        track_ttl_sec: float = 6.0,
        deadzone_norm: float = 0.045,
        global_cooldown_sec: float = 0.0,
    ) -> None:
        self._lock = threading.Lock()
        self._line = line
        self.min_track_frames = max(1, int(min_track_frames))
        self.per_track_cooldown_sec = max(0.0, float(per_track_cooldown_sec))
        self.track_ttl_sec = max(1.0, float(track_ttl_sec))
        self.deadzone_norm = max(0.0, float(deadzone_norm))
        self.global_cooldown_sec = max(0.0, float(global_cooldown_sec))
        self._tracks: dict[int, _TrackMem] = {}
        self._last_global_cross: dict[str, float] = {}

    def _side_of(self, line: DoorLineConfig, x: float, y: float) -> int:
        if self.deadzone_norm <= 0.0:
            return _signed_side(line.x1, line.y1, line.x2, line.y2, x, y)
        dist = _signed_dist_to_line(line.x1, line.y1, line.x2, line.y2, x, y)
        if dist >= self.deadzone_norm:
            return 1
        if dist <= -self.deadzone_norm:
            return -1
        return 0

    def update_line(self, line: DoorLineConfig) -> None:
        with self._lock:
            self._line = line
            for mem in self._tracks.values():
                mem.last_side = self._side_of(line, mem.last_x, mem.last_y)
                mem.anchor_x = mem.last_x
                mem.anchor_y = mem.last_y

    def get_line(self) -> DoorLineConfig:
        with self._lock:
            return self._line

    def update(self, points: list[tuple[int, float, float]], now: float | None = None) -> list[str]:
        return [ev for _, ev in self.update_with_ids(points, now=now)]

    def update_with_ids(
        self, points: list[tuple[int, float, float]], now: float | None = None
    ) -> list[tuple[int, str]]:
        ts = now if now is not None else time.monotonic()
        events: list[tuple[int, str]] = []

        with self._lock:
            ln = self._line
            for tid, x, y in points:
                side = self._side_of(ln, x, y)
                mem = self._tracks.get(tid)
                if mem is None:
                    self._tracks[tid] = _TrackMem(
                        last_x=x,
                        last_y=y,
                        anchor_x=x,
                        anchor_y=y,
                        last_side=side,
                        frames=1,
                        last_seen=ts,
                    )
                    continue

                mem.frames += 1
                prev_side = mem.last_side
                anchor_x, anchor_y = mem.anchor_x, mem.anchor_y
                mem.last_x, mem.last_y, mem.last_seen = x, y, ts

                crossed = (
                    mem.frames >= self.min_track_frames
                    and prev_side != 0
                    and side != 0
                    and prev_side != side
                    and (ts - mem.last_cross) >= self.per_track_cooldown_sec
                    and _segments_intersect(anchor_x, anchor_y, x, y, ln.x1, ln.y1, ln.x2, ln.y2)
                )

                if crossed:
                    entering = prev_side < 0 and side > 0
                    if ln.invert_direction:
                        entering = not entering
                    ev_name = "ENTER" if entering else "EXIT"
                    last_glob = self._last_global_cross.get(ev_name, -1e9)
                    if (ts - last_glob) >= self.global_cooldown_sec:
                        mem.last_cross = ts
                        self._last_global_cross[ev_name] = ts
                        events.append((tid, ev_name))

                if side != 0:
                    mem.last_side = side
                    mem.anchor_x = x
                    mem.anchor_y = y

            stale = [tid for tid, m in self._tracks.items() if (ts - m.last_seen) > self.track_ttl_sec]
            for tid in stale:
                del self._tracks[tid]

        return events


class MotionGate:
    def __init__(
        self,
        enabled: bool = True,
        threshold_ratio: float = 0.015,
        active_infer_interval_sec: float = 0.25,
        idle_after_sec: float = 4.0,
        idle_infer_interval_sec: float = 1.5,
    ) -> None:
        self.enabled = enabled
        self.threshold_ratio = threshold_ratio
        self.active_infer_interval_sec = max(0.0, float(active_infer_interval_sec))
        self.idle_after_sec = idle_after_sec
        self.idle_infer_interval_sec = max(self.active_infer_interval_sec, float(idle_infer_interval_sec))
        self._prev_small: Any = None
        self._last_check_ts: float = -1e9
        self._last_active_ts: float = -1e9
        self._last_infer_ts: float = -1e9
        self._idle_mode: bool = False

    @property
    def is_idle(self) -> bool:
        return self._idle_mode

    def should_infer(self, frame: Any, has_tracks: bool, now: float) -> bool:
        if (now - self._last_check_ts) < self.active_infer_interval_sec:
            return False
        self._last_check_ts = now

        if not self.enabled or cv2 is None:
            self._idle_mode = False
            self._last_infer_ts = now
            return True

        small = cv2.resize(frame, (160, 120), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        motion = False
        if self._prev_small is None:
            motion = True
        else:
            diff = cv2.absdiff(gray, self._prev_small)
            changed = int((diff > 25).sum())
            ratio = changed / float(gray.size)
            motion = ratio >= self.threshold_ratio
        self._prev_small = gray

        if motion or has_tracks:
            self._last_active_ts = now
            self._idle_mode = False
            self._last_infer_ts = now
            return True

        if (now - self._last_active_ts) < self.idle_after_sec:
            self._idle_mode = False
            self._last_infer_ts = now
            return True

        self._idle_mode = True
        if (now - self._last_infer_ts) >= self.idle_infer_interval_sec:
            self._last_infer_ts = now
            return True
        return False


class VisionWorker:
    def __init__(
        self,
        cam_cfg: CameraConfig,
        vis_cfg: VisionConfig,
        models_dir: Path,
        on_cross: Callable[[str, tuple[float, float, float, float] | None], None],
        on_m5_frame: Callable[[bytes, bool], None] | None = None,
        enabled: bool = True,
    ) -> None:
        self.cam_cfg = cam_cfg
        self.vis_cfg = vis_cfg
        self.models_dir = models_dir
        self.on_cross = on_cross
        self.on_m5_frame = on_m5_frame
        self.enabled = enabled

        self.line_tracker = LineCrossTracker(
            line=vis_cfg.door_line,
            min_track_frames=vis_cfg.min_track_frames,
            per_track_cooldown_sec=vis_cfg.per_track_cooldown_sec,
            track_ttl_sec=max(6.0, float(vis_cfg.per_track_cooldown_sec) + 1.0),
            deadzone_norm=vis_cfg.line_deadzone_norm,
            global_cooldown_sec=vis_cfg.event_cooldown_sec,
        )
        self.motion_gate = MotionGate(
            enabled=vis_cfg.motion_gate_enabled,
            threshold_ratio=vis_cfg.motion_threshold_ratio,
            active_infer_interval_sec=vis_cfg.active_infer_interval_sec,
            idle_after_sec=vis_cfg.idle_after_sec,
            idle_infer_interval_sec=vis_cfg.idle_infer_interval_sec,
        )

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame_lock = threading.Lock()
        self._latest_jpeg: bytes | None = None
        self._ring_frames: deque[Any] = deque(maxlen=5)
        self._frame_cond = threading.Condition(self._frame_lock)
        self._viewer_count = 0
        self._m5_live_until = 0.0
        self._last_m5_push = 0.0
        self._fps = 0.0
        self._camera_online = False
        self._backend_label = "disabled"

    @property
    def fps(self) -> float:
        return self._fps

    @property
    def camera_online(self) -> bool:
        return self._camera_online

    @property
    def backend_label(self) -> str:
        return self._backend_label

    @property
    def is_idle_power_save(self) -> bool:
        return self.motion_gate.is_idle

    @property
    def m5_live_remaining_sec(self) -> int:
        return max(0, int(round(self._m5_live_until - time.monotonic())))

    def set_m5_live_stream(self, enabled: bool, duration_sec: int | None = None) -> int:
        if not enabled:
            self._m5_live_until = 0.0
            return 0
        dur = duration_sec if duration_sec is not None else self.vis_cfg.m5_live_timeout_sec
        self._m5_live_until = time.monotonic() + max(5, int(dur))
        self._last_m5_push = 0.0
        return int(dur)

    def update_door_line(self, line: DoorLineConfig) -> None:
        self.line_tracker.update_line(line)

    def acquire_viewer(self) -> None:
        with self._frame_lock:
            self._viewer_count += 1

    def release_viewer(self) -> None:
        with self._frame_lock:
            self._viewer_count = max(0, self._viewer_count - 1)

    def get_latest_jpeg(self, timeout: float = 1.0) -> bytes | None:
        with self._frame_cond:
            self._frame_cond.wait(timeout=timeout)
            return self._latest_jpeg

    def get_recent_frames(self) -> list[Any]:
        with self._frame_lock:
            return list(self._ring_frames)

    def get_latest_raw_frame(self) -> Any:
        with self._frame_lock:
            return self._ring_frames[-1].copy() if self._ring_frames else None

    def encode_m5_jpeg(self, frame: Any | None = None) -> bytes | None:
        if cv2 is None:
            return None
        src = frame if frame is not None else self.get_latest_raw_frame()
        if src is None:
            return None
        resized = cv2.resize(
            src,
            (self.vis_cfg.m5_jpeg_width, self.vis_cfg.m5_jpeg_height),
            interpolation=cv2.INTER_AREA,
        )
        ok, buf = cv2.imencode(
            ".jpg",
            resized,
            [int(cv2.IMWRITE_JPEG_QUALITY), int(self.vis_cfg.m5_jpeg_quality)],
        )
        return buf.tobytes() if ok else None

    def start(self) -> None:
        if not self.enabled:
            logger.info("VisionWorker disabled via flag")
            return
        if cv2 is None:
            logger.warning("OpenCV not installed; VisionWorker inactive")
            self._backend_label = "missing-opencv"
            return
        self._thread = threading.Thread(target=self._run_loop, name="vision-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._frame_cond:
            self._frame_cond.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _load_model(self):
        if YOLO is None:
            logger.warning("ultralytics not installed; running camera preview without detection")
            self._backend_label = "preview-only"
            return None

        self.models_dir.mkdir(parents=True, exist_ok=True)
        model_path = self.models_dir / self.vis_cfg.model_name
        ov_dir = model_path.with_name(f"{model_path.stem}_openvino_model")

        if self.vis_cfg.use_openvino:
            if ov_dir.exists():
                self._backend_label = "openvino"
                logger.info("Loading OpenVINO model: %s", ov_dir)
                return YOLO(str(ov_dir), task="detect")
            try:
                base = YOLO(str(model_path))
                logger.info("Exporting %s to OpenVINO (imgsz=%d)...", model_path.name, self.vis_cfg.imgsz)
                exported = base.export(format="openvino", imgsz=self.vis_cfg.imgsz)
                self._backend_label = "openvino"
                return YOLO(str(exported), task="detect")
            except Exception as exc:
                logger.warning("OpenVINO export failed (%s); falling back to PyTorch", exc)

        self._backend_label = "pytorch"
        return YOLO(str(model_path))

    def _open_camera(self):
        cap = cv2.VideoCapture(self.cam_cfg.device, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(self.cam_cfg.device)
        if not cap.isOpened():
            cap.release()
            return None
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.cam_cfg.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cam_cfg.height)
        cap.set(cv2.CAP_PROP_FPS, self.cam_cfg.fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return cap

    def _run_loop(self) -> None:
        try:
            self._run_loop_inner()
        except Exception:
            logger.exception("VisionWorker crashed unexpectedly")
            self._camera_online = False

    def _run_loop_inner(self) -> None:
        model = self._load_model()
        box_tracker = SimpleBoxTracker(max_age_sec=self.vis_cfg.tracker_max_age_sec)
        cap = None
        scan_times: list[float] = []
        last_tracked: list[tuple[int, int, int, int, int]] = []
        live_interval = 1.0 / max(0.5, float(self.vis_cfg.m5_live_fps))
        min_area_ratio = max(0.0, float(self.vis_cfg.min_box_area_ratio))

        while not self._stop.is_set():
            if cap is None:
                cap = self._open_camera()
                if cap is None:
                    self._camera_online = False
                    self._fps = 0.0
                    logger.warning(
                        "Camera %s unavailable; retrying in %.1fs",
                        self.cam_cfg.device,
                        self.cam_cfg.reconnect_delay_sec,
                    )
                    self._stop.wait(self.cam_cfg.reconnect_delay_sec)
                    continue
                self._camera_online = True
                logger.info("Camera %s opened", self.cam_cfg.device)

            ok, frame = cap.read()
            if not ok or frame is None:
                logger.warning("Camera frame read failed; reopening device")
                cap.release()
                cap = None
                self._camera_online = False
                self._fps = 0.0
                self._stop.wait(self.cam_cfg.reconnect_delay_sec)
                continue

            now = time.monotonic()

            with self._frame_lock:
                self._ring_frames.append(frame)

            h, w = frame.shape[:2]
            frame_area = float(max(w * h, 1))
            tracked_boxes: list[tuple[int, int, int, int, int]] = []

            if model is not None:
                run_yolo = self.motion_gate.should_infer(frame, bool(last_tracked), now)
                if run_yolo:
                    scan_times.append(now)
                    if len(scan_times) > 12:
                        scan_times.pop(0)
                    if len(scan_times) >= 2:
                        span = scan_times[-1] - scan_times[0]
                        self._fps = (len(scan_times) - 1) / span if span > 0 else 0.0

                    results = model.predict(
                        frame,
                        imgsz=self.vis_cfg.imgsz,
                        conf=self.vis_cfg.confidence,
                        classes=[0],
                        verbose=False,
                    )
                    raw_boxes: list[tuple[float, float, float, float]] = []
                    boxes_obj = results[0].boxes
                    if boxes_obj is not None and len(boxes_obj) > 0:
                        for xyxy in boxes_obj.xyxy.cpu().tolist():
                            bx1, by1, bx2, by2 = (
                                float(xyxy[0]),
                                float(xyxy[1]),
                                float(xyxy[2]),
                                float(xyxy[3]),
                            )
                            box_area = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
                            if (box_area / frame_area) < min_area_ratio:
                                continue
                            raw_boxes.append((bx1, by1, bx2, by2))

                    tracked = box_tracker.update(raw_boxes, w, h, now=now)
                    points: list[tuple[int, float, float]] = []
                    box_by_tid: dict[int, tuple[float, float, float, float]] = {}
                    for tid, x1, y1, x2, y2 in tracked:
                        cx = ((x1 + x2) * 0.5) / w
                        cy = (y1 + (y2 - y1) * 0.72) / h
                        points.append((tid, cx, cy))
                        box_by_tid[tid] = (x1, y1, x2, y2)
                        tracked_boxes.append((tid, int(x1), int(y1), int(x2), int(y2)))

                    last_tracked = tracked_boxes
                    for tid, ev in self.line_tracker.update_with_ids(points, now=now):
                        try:
                            self.on_cross(ev, box_by_tid.get(tid))
                        except Exception as exc:
                            logger.exception("on_cross callback failed: %s", exc)
                else:
                    tracked_boxes = last_tracked
                    if self._viewer_count == 0 and now >= self._m5_live_until:
                        time.sleep(0.04)
            else:
                scan_times.append(now)
                if len(scan_times) > 20:
                    scan_times.pop(0)
                if len(scan_times) >= 2:
                    span = scan_times[-1] - scan_times[0]
                    self._fps = (len(scan_times) - 1) / span if span > 0 else 0.0

            if self._viewer_count > 0:
                annotated = self._annotate_frame(frame, tracked_boxes)
                encoded_ok, buf = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                if encoded_ok:
                    with self._frame_cond:
                        self._latest_jpeg = buf.tobytes()
                        self._frame_cond.notify_all()

            if self.on_m5_frame is not None and now < self._m5_live_until:
                if (now - self._last_m5_push) >= live_interval:
                    self._last_m5_push = now
                    jpg = self.encode_m5_jpeg(frame)
                    if jpg:
                        try:
                            self.on_m5_frame(jpg, False)
                        except Exception as exc:
                            logger.debug("on_m5_frame failed: %s", exc)

        if cap is not None:
            cap.release()
        self._camera_online = False

    def _annotate_frame(
        self, frame, tracked_boxes: list[tuple[int, int, int, int, int]]
    ):
        vis = frame.copy()
        h, w = vis.shape[:2]
        ln = self.line_tracker.get_line()

        p1 = (int(ln.x1 * w), int(ln.y1 * h))
        p2 = (int(ln.x2 * w), int(ln.y2 * h))
        cv2.line(vis, p1, p2, (0, 230, 120), 3)
        cv2.circle(vis, p1, 6, (0, 200, 255), -1)
        cv2.circle(vis, p2, 6, (0, 200, 255), -1)

        mx, my = (p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        length = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / length, dx / length
        dz = self.line_tracker.deadzone_norm
        if dz > 0.0:
            ox = int(round(nx * dz * w))
            oy = int(round(ny * dz * h))
            cv2.line(vis, (p1[0] + ox, p1[1] + oy), (p2[0] + ox, p2[1] + oy), (0, 140, 80), 1)
            cv2.line(vis, (p1[0] - ox, p1[1] - oy), (p2[0] - ox, p2[1] - oy), (0, 140, 80), 1)
        if ln.invert_direction:
            nx, ny = -nx, -ny
        tip = (int(mx + nx * 36), int(my + ny * 36))
        cv2.arrowedLine(vis, (int(mx), int(my)), tip, (255, 220, 0), 2, tipLength=0.35)
        cv2.putText(vis, "IN", (tip[0] + 6, tip[1] + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 220, 0), 2)

        for tid, x1, y1, x2, y2 in tracked_boxes:
            cv2.rectangle(vis, (x1, y1), (x2, y2), (70, 180, 255), 2)
            cv2.putText(
                vis,
                f"ID {tid}",
                (x1, max(18, y1 - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (70, 180, 255),
                2,
            )

        status_tag = "IDLE-ECO" if self.motion_gate.is_idle else self._backend_label.upper()
        cv2.putText(
            vis,
            f"{status_tag} {self._fps:4.1f} FPS",
            (10, 24),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (240, 240, 240),
            2,
        )
        return vis
