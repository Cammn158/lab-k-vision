from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from app.audio.maika_player import MaikaAudioPlayer
from app.config import ConfigStore
from app.storage.db import LabDatabase
from app.transport.serial_bridge import SerialBridge
from app.vision.counter import VisionWorker
from app.vision.face_id import FaceIdEngine, FaceMatch

logger = logging.getLogger("labk.controller")

VALID_MODES = ("NORMAL", "MUTE", "NIGHT")


class LabController:
    def __init__(
        self,
        store: ConfigStore,
        db: LabDatabase,
        audio: MaikaAudioPlayer,
        face_id: FaceIdEngine | None = None,
        enable_vision: bool = True,
    ) -> None:
        self.store = store
        self.db = db
        self.audio = audio
        self.face_id = face_id or FaceIdEngine(
            cfg=store.config.face_id,
            db=db,
            members_dir=store.resolve_path(store.config.face_id.members_dir),
        )
        self._lock = threading.RLock()
        self._stop = threading.Event()

        saved = self.db.load_runtime_state(default_mode=store.config.system.default_mode)
        self._count: int = saved["count"]
        self._mode: str = saved["mode"] if saved["mode"] in VALID_MODES else "NORMAL"
        self._snooze_until: int = saved["snooze_until"]
        self._last_audio_ts: float = 0.0
        self._last_person: str = "GUEST"

        self._face_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="faceid")
        self.bridge = SerialBridge(store.config.serial_bridge, on_command=self.handle_device_command)
        self.vision = VisionWorker(
            cam_cfg=store.config.camera,
            vis_cfg=store.config.vision,
            models_dir=store.resolve_path("models"),
            on_cross=self._on_vision_cross,
            on_m5_frame=self._on_m5_live_frame,
            enabled=enable_vision,
        )

        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._sync_thread: threading.Thread | None = None

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._ws_loop = loop

    def subscribe_ws(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        with self._lock:
            self._ws_queues.add(q)
        return q

    def unsubscribe_ws(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._ws_queues.discard(q)

    def _broadcast_ws(self, payload: dict[str, Any]) -> None:
        loop = self._ws_loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            queues = list(self._ws_queues)

        def _push() -> None:
            for q in queues:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass

        loop.call_soon_threadsafe(_push)

    def start(self) -> None:
        self.audio.start()
        self.bridge.start()
        self.face_id.start_async_load()
        self.vision.start()
        self._sync_thread = threading.Thread(target=self._state_sync_loop, name="state-sync", daemon=True)
        self._sync_thread.start()
        self._push_state_to_devices()

    def stop(self) -> None:
        self._stop.set()
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=2.0)
        self.vision.stop()
        self.bridge.stop()
        self.audio.stop()
        self._face_pool.shutdown(wait=False, cancel_futures=True)
        self.db.close()

    def _snooze_remaining(self, now: float | None = None) -> int:
        ts = int(now if now is not None else time.time())
        return max(0, self._snooze_until - ts)

    def _state_sync_loop(self) -> None:
        interval = max(2.0, float(self.store.config.serial_bridge.state_sync_interval_sec))
        while not self._stop.wait(interval):
            self._push_state_to_devices()

    def _push_state_to_devices(self) -> None:
        with self._lock:
            mode = self._mode
            count = self._count
            snz = self._snooze_remaining()
        self.bridge.send_state(
            mode=mode,
            count=count,
            fps=self.vision.fps,
            bt_ok=self.audio.is_bt_connected,
            snooze_rem=snz,
        )

    def _on_m5_live_frame(self, jpeg_bytes: bytes, is_snapshot: bool) -> None:
        self.bridge.send_jpeg_frame(jpeg_bytes, is_snapshot=is_snapshot)

    def _on_vision_cross(
        self, direction: str, person_box: tuple[float, float, float, float] | None
    ) -> None:
        frames = self.vision.get_recent_frames()
        snap_jpg = self.vision.encode_m5_jpeg(frames[-1]) if frames else None
        threading.Thread(
            target=self.on_door_cross,
            args=(direction, "VISION", frames, person_box, snap_jpg),
            name=f"door-{direction.lower()}",
            daemon=True,
        ).start()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            snz = self._snooze_remaining()
            return {
                "mode": self._mode,
                "count": self._count,
                "last_person": self._last_person,
                "snooze_remaining_sec": snz,
                "volume_percent": self.store.config.audio.volume_percent,
                "bt_connected": self.audio.is_bt_connected
                and (self.audio.sink_name is not None or not self.audio._is_linux),
                "bt_name": self.store.config.audio.bluetooth_name,
                "bt_mac": self.store.config.audio.bluetooth_mac,
                "bt_sink": self.audio.sink_name,
                "bt_error": self.audio.last_bt_error,
                "camera_online": self.vision.camera_online,
                "vision_backend": self.vision.backend_label,
                "vision_eco_idle": self.vision.is_idle_power_save,
                "m5_live_remaining_sec": self.vision.m5_live_remaining_sec,
                "face_id_status": self.face_id.status,
                "member_count": len(self.face_id.list_members_public()),
                "fps": round(self.vision.fps, 1),
                "door_line": asdict(self.store.config.vision.door_line),
                "devices": self.bridge.status_snapshot(),
            }

    def _identify_member_bounded(
        self,
        frames: list[Any] | None,
        person_box: tuple[float, float, float, float] | None,
    ) -> FaceMatch | None:
        if not frames or not self.face_id.is_ready:
            return None
        timeout = max(0.15, float(self.store.config.face_id.match_timeout_sec))
        fut = self._face_pool.submit(self.face_id.identify_from_frames, frames, person_box)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            logger.debug("FaceID timed out after %.2fs; falling back to GUEST", timeout)
            return None
        except Exception as exc:
            logger.debug("FaceID failed: %s", exc)
            return None

    def on_door_cross(
        self,
        direction: str,
        source: str = "VISION",
        frames: list[Any] | None = None,
        person_box: tuple[float, float, float, float] | None = None,
        snap_jpg: bytes | None = None,
    ) -> dict[str, Any]:
        match: FaceMatch | None = None
        if direction == "ENTER" and frames:
            match = self._identify_member_bounded(frames, person_box)

        who_log = match.name if match else "GUEST"
        who_m5 = match.display_name if match else "GUEST"
        custom_wav: Path | None = match.wav_path if match else None

        now = time.time()
        with self._lock:
            if direction == "ENTER":
                self._count += 1
                self._last_person = who_log
            elif direction == "EXIT":
                self._count = max(0, self._count - 1)
            else:
                raise ValueError(f"Unsupported direction: {direction}")

            count = self._count
            mode = self._mode
            snz = self._snooze_remaining(now)
            self.db.save_runtime_state(count, mode, self._snooze_until)

            event_name = direction
            sound_key = "none"
            urgent = False

            if mode == "NIGHT" and direction == "ENTER":
                event_name = "INTRUDER"
                sound_key = "siren"
                urgent = True
            elif mode == "NORMAL" and snz == 0:
                cooldown = self.store.config.vision.audio_cooldown_sec
                if (now - self._last_audio_ts) >= cooldown:
                    sound_key = "circle_k" if direction == "ENTER" else "exit_soft"
                    self._last_audio_ts = now

        rec = self.db.record_event(
            event=event_name, count=count, person=who_log, source=source, ts=int(now)
        )
        bt_ok = self.audio.is_bt_connected
        if sound_key != "none":
            if sound_key == "circle_k" and custom_wav is not None:
                self.audio.play_file(custom_wav, interrupt=False)
            else:
                self.audio.play(sound_key, interrupt=urgent)

        self.bridge.send_event(event=event_name, count=count, sound=sound_key, bt_ok=bt_ok, who=who_m5)

        if event_name in ("ENTER", "INTRUDER"):
            jpg = snap_jpg or self.vision.encode_m5_jpeg()
            if jpg:
                time.sleep(0.08)
                self.bridge.send_jpeg_frame(jpg, is_snapshot=True)

        self._push_state_to_devices()
        self._broadcast_ws({"type": "event", "event": rec, "state": self.get_state()})
        return rec

    def set_mode(self, mode: str, source: str = "WEB") -> dict[str, Any]:
        norm = mode.strip().upper()
        if norm not in VALID_MODES:
            raise ValueError(f"Invalid mode: {mode}")
        with self._lock:
            self._mode = norm
            if norm != "NORMAL":
                self._snooze_until = 0
            count = self._count
            self.db.save_runtime_state(count, self._mode, self._snooze_until)

        rec = self.db.record_event(event=f"MODE_{norm}", count=count, person="SYS", source=source)
        self._push_state_to_devices()
        self._broadcast_ws({"type": "state", "event": rec, "state": self.get_state()})
        return self.get_state()

    def adjust_count(self, action: str, source: str = "WEB") -> dict[str, Any]:
        with self._lock:
            if action == "+1":
                self._count += 1
            elif action == "-1":
                self._count = max(0, self._count - 1)
            elif action == "0":
                self._count = 0
            else:
                raise ValueError(f"Invalid count action: {action}")
            count = self._count
            self.db.save_runtime_state(count, self._mode, self._snooze_until)

        rec = self.db.record_event(event=f"ADJ_{action}", count=count, person="SYS", source=source)
        self._push_state_to_devices()
        self._broadcast_ws({"type": "state", "event": rec, "state": self.get_state()})
        return self.get_state()

    def set_snooze(self, seconds: int, source: str = "WEB") -> dict[str, Any]:
        sec = max(0, int(seconds))
        with self._lock:
            self._snooze_until = int(time.time()) + sec if sec > 0 else 0
            self.db.save_runtime_state(self._count, self._mode, self._snooze_until)
        self._push_state_to_devices()
        self._broadcast_ws({"type": "state", "state": self.get_state()})
        return self.get_state()

    def set_volume(self, volume_percent: int) -> dict[str, Any]:
        vol = self.store.update_volume(volume_percent)
        self.audio.set_volume(vol)
        self._broadcast_ws({"type": "state", "state": self.get_state()})
        return self.get_state()

    def set_m5_cam_live(self, enabled: bool, duration_sec: int | None = None) -> dict[str, Any]:
        self.vision.set_m5_live_stream(enabled, duration_sec=duration_sec)
        if enabled:
            jpg = self.vision.encode_m5_jpeg()
            if jpg:
                self.bridge.send_jpeg_frame(jpg, is_snapshot=False)
        self._broadcast_ws({"type": "state", "state": self.get_state()})
        return self.get_state()

    def send_m5_snapshot(self) -> bool:
        jpg = self.vision.encode_m5_jpeg()
        if not jpg:
            return False
        return self.bridge.send_jpeg_frame(jpg, is_snapshot=True)

    def trigger_test_chime(self, sound_key: str = "circle_k", source: str = "WEB") -> dict[str, Any]:
        if sound_key not in ("circle_k", "exit_soft", "siren", "test_ping"):
            sound_key = "circle_k"
        bt_ok = self.audio.is_bt_connected
        self.audio.play(sound_key, interrupt=True)
        with self._lock:
            count = self._count
        rec = self.db.record_event(event=f"TEST_{sound_key.upper()}", count=count, person="SYS", source=source)
        self.bridge.send_event(event="TEST", count=count, sound=sound_key, bt_ok=bt_ok, who="TEST")
        self._broadcast_ws({"type": "event", "event": rec, "state": self.get_state()})
        return rec

    def update_door_line(
        self, x1: float, y1: float, x2: float, y2: float, invert_direction: bool
    ) -> dict[str, Any]:
        line = self.store.update_door_line(x1, y1, x2, y2, invert_direction)
        self.vision.update_door_line(line)
        self._broadcast_ws({"type": "state", "state": self.get_state()})
        return self.get_state()

    def enroll_member_from_camera(self, name: str, greeting: str = "") -> dict[str, Any]:
        frame = self.vision.get_latest_raw_frame()
        if frame is None:
            raise RuntimeError("Camera chưa sẵn sàng để chụp khuôn mặt")
        rec = self.face_id.enroll_from_bgr(name=name, greeting=greeting, bgr_image=frame)
        self._broadcast_ws({"type": "state", "state": self.get_state()})
        return rec

    def enroll_member_from_bytes(self, name: str, greeting: str, image_bytes: bytes) -> dict[str, Any]:
        import cv2
        import numpy as np

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError("File ảnh không hợp lệ")
        rec = self.face_id.enroll_from_bgr(name=name, greeting=greeting, bgr_image=bgr)
        self._broadcast_ws({"type": "state", "state": self.get_state()})
        return rec

    def delete_member(self, member_id: int) -> bool:
        ok = self.face_id.delete_member(member_id)
        if ok:
            self._broadcast_ws({"type": "state", "state": self.get_state()})
        return ok

    def handle_device_command(self, msg: dict[str, Any]) -> None:
        cmd = str(msg.get("cmd", "")).upper()
        val = str(msg.get("val", ""))
        src = str(msg.get("src", "M5"))
        logger.info("Device command from %s: %s=%s", src, cmd, val)

        if cmd == "SET_MODE":
            self.set_mode(val, source=src)
        elif cmd == "ADJ_CNT":
            self.adjust_count(val, source=src)
        elif cmd == "TEST_CHIME":
            self.trigger_test_chime(val or "circle_k", source=src)
        elif cmd == "SNOOZE":
            self.set_snooze(int(val) if val.isdigit() else 900, source=src)
        elif cmd == "CAM_LIVE":
            self.set_m5_cam_live(val == "1")
        elif cmd == "CAM_SNAP":
            self.send_m5_snapshot()
        elif cmd == "ACK":
            self._broadcast_ws({"type": "ack", "src": src, "ts": int(time.time())})
