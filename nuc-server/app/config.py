from __future__ import annotations

import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ServerConfig:
    host: str = "100.122.150.16"
    port: int = 8088
    fallback_host: str = "0.0.0.0"


@dataclass
class CameraConfig:
    device: int | str = 0
    width: int = 640
    height: int = 480
    fps: int = 20
    reconnect_delay_sec: float = 3.0


@dataclass
class DoorLineConfig:
    x1: float = 0.20
    y1: float = 0.55
    x2: float = 0.80
    y2: float = 0.55
    invert_direction: bool = False


@dataclass
class VisionConfig:
    model_name: str = "yolo11n.pt"
    use_openvino: bool = True
    confidence: float = 0.60
    imgsz: int = 480
    min_box_area_ratio: float = 0.03
    min_track_frames: int = 3
    line_deadzone_norm: float = 0.045
    per_track_cooldown_sec: float = 5.0
    event_cooldown_sec: float = 4.0
    audio_cooldown_sec: float = 5.0
    tracker_max_age_sec: float = 1.8
    motion_gate_enabled: bool = True
    motion_threshold_ratio: float = 0.015
    active_infer_interval_sec: float = 0.25
    idle_after_sec: float = 4.0
    idle_infer_interval_sec: float = 1.5
    m5_live_fps: float = 2.5
    m5_live_timeout_sec: int = 30
    m5_jpeg_width: int = 160
    m5_jpeg_height: int = 120
    m5_jpeg_quality: int = 52
    door_line: DoorLineConfig = field(default_factory=DoorLineConfig)


@dataclass
class FaceIdConfig:
    enabled: bool = True
    model_name: str = "buffalo_sc"
    similarity_threshold: float = 0.42
    match_timeout_sec: float = 0.45
    members_dir: str = "data/members"
    tts_voice: str = "vi-VN-HoaiMyNeural"


@dataclass
class AudioConfig:
    nuc_audio_enabled: bool = True
    bluetooth_mac: str = "E3:B3:E9:06:81:C2"
    bluetooth_name: str = "CR7"
    volume_percent: int = 90
    keepalive_interval_sec: int = 30
    silent_keepalive_sec: int = 55
    assets_dir: str = "assets/audio"


@dataclass
class SerialConfig:
    port: str = "/dev/m5_door"
    fallback_ports: list[str] = field(default_factory=list)
    baudrate: int = 921600
    state_sync_interval_sec: float = 5.0
    reconnect_delay_sec: float = 2.0


@dataclass
class StorageConfig:
    db_path: str = "data/lab_k.db"
    max_recent_events: int = 50
    max_db_events: int = 10000


@dataclass
class SystemConfig:
    default_mode: str = "NORMAL"
    night_auto_enable: bool = False
    night_start_hour: int = 22
    night_end_hour: int = 6


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    face_id: FaceIdConfig = field(default_factory=FaceIdConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    serial_bridge: SerialConfig = field(default_factory=SerialConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    system: SystemConfig = field(default_factory=SystemConfig)


def _filter_fields(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    valid = set(cls.__dataclass_fields__.keys())
    return {k: v for k, v in data.items() if k in valid}


class ConfigStore:
    def __init__(self, config_path: Path) -> None:
        self.path = config_path.resolve()
        self.base_dir = self.path.parent
        self._lock = threading.RLock()
        self.config = self._load()

    def _load(self) -> AppConfig:
        raw: dict[str, Any] = {}
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as f:
                raw = yaml.safe_load(f) or {}

        vision_raw = dict(raw.get("vision", {}))
        door_line_raw = vision_raw.pop("door_line", {})

        return AppConfig(
            server=ServerConfig(**_filter_fields(ServerConfig, raw.get("server", {}))),
            camera=CameraConfig(**_filter_fields(CameraConfig, raw.get("camera", {}))),
            vision=VisionConfig(
                **_filter_fields(VisionConfig, vision_raw),
                door_line=DoorLineConfig(**_filter_fields(DoorLineConfig, door_line_raw)),
            ),
            face_id=FaceIdConfig(**_filter_fields(FaceIdConfig, raw.get("face_id", {}))),
            audio=AudioConfig(**_filter_fields(AudioConfig, raw.get("audio", {}))),
            serial_bridge=SerialConfig(**_filter_fields(SerialConfig, raw.get("serial_bridge", {}))),
            storage=StorageConfig(**_filter_fields(StorageConfig, raw.get("storage", {}))),
            system=SystemConfig(**_filter_fields(SystemConfig, raw.get("system", {}))),
        )

    def resolve_path(self, rel_or_abs: str) -> Path:
        p = Path(rel_or_abs)
        return p if p.is_absolute() else (self.base_dir / p)

    def save(self) -> None:
        with self._lock:
            tmp = self.path.with_suffix(".yaml.tmp")
            with tmp.open("w", encoding="utf-8") as f:
                yaml.safe_dump(asdict(self.config), f, sort_keys=False, allow_unicode=True)
            tmp.replace(self.path)

    def update_door_line(
        self, x1: float, y1: float, x2: float, y2: float, invert_direction: bool
    ) -> DoorLineConfig:
        clamp = lambda v: round(max(0.0, min(1.0, float(v))), 4)
        with self._lock:
            self.config.vision.door_line = DoorLineConfig(
                x1=clamp(x1),
                y1=clamp(y1),
                x2=clamp(x2),
                y2=clamp(y2),
                invert_direction=bool(invert_direction),
            )
            self.save()
            return self.config.vision.door_line

    def update_volume(self, volume_percent: int) -> int:
        with self._lock:
            self.config.audio.volume_percent = max(0, min(100, int(volume_percent)))
            self.save()
            return self.config.audio.volume_percent
