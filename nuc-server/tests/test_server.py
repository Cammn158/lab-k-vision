from __future__ import annotations

import wave
from pathlib import Path

from app.audio.maika_player import MaikaAudioPlayer
from app.config import AudioConfig, ConfigStore, DoorLineConfig
from app.controller import LabController
from app.storage.db import LabDatabase
from app.transport.serial_bridge import BINARY_MAGIC, decode_packet, encode_binary_frame, encode_packet
from app.vision.counter import LineCrossTracker, MotionGate, SimpleBoxTracker
from app.vision.face_id import FaceIdEngine, normalize_embedding, to_ascii_display_name
from scripts.generate_audio_assets import generate_all


class _SilentAudio(MaikaAudioPlayer):
    def __init__(self, assets_dir: Path) -> None:
        super().__init__(AudioConfig(nuc_audio_enabled=True), assets_dir)
        self.played: list[tuple[str, bool]] = []
        self._bt_connected = True

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def play(self, sound_key: str, interrupt: bool = False) -> bool:
        if sound_key == "none":
            return False
        self.played.append((sound_key, interrupt))
        return True


def test_audio_generation(tmp_path: Path) -> None:
    report = generate_all(tmp_path)
    assert len(report) == 8
    for key, (path, dur, rms) in report.items():
        assert path.exists()
        assert dur > 0.3
        assert rms > -25.0
        with wave.open(str(path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            expected_sr = 44100 if key.startswith("maika/") else 22050
            assert wf.getframerate() == expected_sr


def test_line_cross_tracker_directions_and_debounce() -> None:
    line = DoorLineConfig(x1=0.2, y1=0.5, x2=0.8, y2=0.5, invert_direction=False)
    tracker = LineCrossTracker(line=line, min_track_frames=3, per_track_cooldown_sec=1.0)

    assert tracker.update([(1, 0.5, 0.2)], now=1.0) == []
    assert tracker.update([(1, 0.5, 0.4)], now=1.1) == []
    assert tracker.update([(1, 0.5, 0.65)], now=1.2) == ["ENTER"]
    # Jitter back across within cooldown should not double-fire
    assert tracker.update([(1, 0.5, 0.4)], now=1.5) == []
    # Crossing after cooldown registers EXIT
    assert tracker.update([(1, 0.5, 0.65)], now=2.6) == ["ENTER"]
    assert tracker.update([(1, 0.5, 0.35)], now=4.0) == ["EXIT"]

    # Invert direction flips ENTER <-> EXIT
    tracker.update_line(DoorLineConfig(x1=0.2, y1=0.5, x2=0.8, y2=0.5, invert_direction=True))
    assert tracker.update([(2, 0.5, 0.2)], now=5.0) == []
    assert tracker.update([(2, 0.5, 0.4)], now=5.1) == []
    assert tracker.update([(2, 0.5, 0.7)], now=5.2) == ["EXIT"]


def test_simple_box_tracker_preserves_ids() -> None:
    bt = SimpleBoxTracker()
    r1 = bt.update([(100, 100, 180, 260)], 640, 480, now=1.0)
    r2 = bt.update([(110, 112, 190, 272), (400, 100, 480, 260)], 640, 480, now=1.1)
    assert r1[0][0] == 1
    ids = {row[0] for row in r2}
    assert ids == {1, 2}


def test_ndjson_packet_budget() -> None:
    raw = encode_packet({"k": "labk", "t": "ev", "seq": 1, "ev": "ENTER", "cnt": 2, "snd": "circle_k", "bt": 1})
    assert raw.endswith(b"\n")
    decoded = decode_packet(raw.decode("ascii"))
    assert decoded is not None and decoded["ev"] == "ENTER"
    assert decode_packet('{"k":"other","t":"ev"}\n') is None


def test_controller_modes_cooldown_and_persistence(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    store = ConfigStore(cfg_path)
    store.config.vision.audio_cooldown_sec = 2.0
    db = LabDatabase(tmp_path / "lab.db")
    audio = _SilentAudio(tmp_path)

    ctrl = LabController(store=store, db=db, audio=audio, enable_vision=False)
    sent_events: list[tuple[str, int, str, bool, str]] = []
    ctrl.bridge.send_event = (
        lambda event, count, sound, bt_ok, who="GUEST": sent_events.append((event, count, sound, bt_ok, who)) or True
    )
    ctrl.bridge.send_state = lambda *a, **kw: True

    ctrl.on_door_cross("ENTER")
    assert ctrl.get_state()["count"] == 1
    assert audio.played[-1] == ("circle_k", False)

    # Rapid second person increments count cleanly even during audio cooldown
    ctrl.on_door_cross("ENTER")
    assert ctrl.get_state()["count"] == 2
    assert len(audio.played) == 1

    # MUTE mode silences audio but keeps counting
    ctrl.set_mode("MUTE")
    ctrl.on_door_cross("EXIT")
    assert ctrl.get_state()["count"] == 1
    assert len(audio.played) == 1

    # NIGHT mode raises INTRUDER + urgent siren
    ctrl.set_mode("NIGHT")
    ctrl.on_door_cross("ENTER")
    assert ctrl.get_state()["count"] == 2
    assert audio.played[-1] == ("siren", True)
    assert sent_events[-1][0] == "INTRUDER"

    # Restart persistence check
    db.close()
    db2 = LabDatabase(tmp_path / "lab.db")
    restored = db2.load_runtime_state()
    assert restored["count"] == 2
    assert restored["mode"] == "NIGHT"
    db2.close()


def test_binary_frame_framing_and_checksum() -> None:
    jpg = b"\xFF\xD8\xFF\xE0" + bytes(range(200)) + b"\xFF\xD9"
    pkt = encode_binary_frame(jpg, frame_id=7, is_snapshot=True)
    assert pkt[:2] == BINARY_MAGIC
    assert pkt[2] == 7
    assert pkt[3] == 1
    assert int.from_bytes(pkt[4:6], "little") == len(jpg)
    xor = 0
    for b in pkt[2:-1]:
        xor ^= b
    assert pkt[-1] == xor


def test_face_id_matching_and_member_crud(tmp_path: Path) -> None:
    db = LabDatabase(tmp_path / "faces.db")
    cfg_store = ConfigStore(tmp_path / "config.yaml")
    engine = FaceIdEngine(cfg_store.config.face_id, db, tmp_path / "members")

    v_khang = normalize_embedding([1.0, 0.2, 0.1, 0.0])
    v_minh = normalize_embedding([0.0, 0.1, 0.9, 0.4])
    m1 = db.upsert_member("Nguyễn Khang", "Chào Khang!", v_khang)
    db.upsert_member("Minh", "Chào Minh!", v_minh)
    engine.reload_members()

    assert to_ascii_display_name("Nguyễn Đức Khang") == "NGUYEN DUC KHA"
    hit = engine.match_embedding([0.98, 0.22, 0.08, 0.01])
    assert hit is not None
    assert hit.name == "Nguyễn Khang"
    assert hit.score > 0.95

    miss = engine.match_embedding([-1.0, 0.0, 0.0, 0.0])
    assert miss is None

    assert engine.delete_member(m1["id"]) is True
    assert len(engine.list_members_public()) == 1
    db.close()


def test_anti_spam_deadzone_and_global_cooldown() -> None:
    line = DoorLineConfig(x1=0.71, y1=0.02, x2=0.71, y2=0.98, invert_direction=False)
    tracker = LineCrossTracker(
        line=line,
        min_track_frames=3,
        per_track_cooldown_sec=5.0,
        deadzone_norm=0.045,
        global_cooldown_sec=4.0,
    )

    # Jitter hovering on both sides inside deadzone [0.665 .. 0.755] must never fire
    for i, x in enumerate([0.69, 0.73, 0.68, 0.74, 0.70, 0.72]):
        assert tracker.update([(1, x, 0.5)], now=10.0 + i * 0.25) == []

    # Clean walk from outside (-side) through deadzone to (+side) fires once
    assert tracker.update([(2, 0.60, 0.5)], now=20.0) == []
    assert tracker.update([(2, 0.72, 0.5)], now=20.25) == []
    ev = tracker.update([(2, 0.78, 0.5)], now=20.50)
    assert len(ev) == 1

    # Duplicate track ID crossing same direction within global_cooldown_sec (4.0s) is dropped
    assert tracker.update([(3, 0.60, 0.5)], now=21.0) == []
    assert tracker.update([(3, 0.72, 0.5)], now=21.25) == []
    assert tracker.update([(3, 0.78, 0.5)], now=21.50) == []

    # After global cooldown elapses (>24.5s), a new person crossing registers normally
    assert tracker.update([(4, 0.60, 0.5)], now=24.2) == []
    assert tracker.update([(4, 0.72, 0.5)], now=24.45) == []
    assert tracker.update([(4, 0.78, 0.5)], now=24.70) == ev


def test_motion_gate_scan_interval_pacing() -> None:
    gate = MotionGate(
        enabled=False,
        active_infer_interval_sec=0.25,
        idle_after_sec=4.0,
        idle_infer_interval_sec=1.5,
    )
    assert gate.should_infer(None, has_tracks=False, now=1.00) is True
    assert gate.should_infer(None, has_tracks=False, now=1.10) is False
    assert gate.should_infer(None, has_tracks=False, now=1.24) is False
    assert gate.should_infer(None, has_tracks=False, now=1.26) is True
