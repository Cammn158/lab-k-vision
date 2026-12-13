from __future__ import annotations

import json
import logging
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable

from app.config import SerialConfig

logger = logging.getLogger("labk.serial")

try:
    import serial
except ImportError:
    serial = None

BINARY_MAGIC = b"\xAA\x55"
MAX_BINARY_JPEG_LEN = 28000


def encode_packet(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    raw = (body + "\n").encode("ascii")
    if len(body.encode("ascii")) > 240:
        raise ValueError(f"Packet exceeds ESP-NOW 240-byte budget: {len(body)} bytes")
    return raw


def encode_binary_frame(jpeg_bytes: bytes, frame_id: int, is_snapshot: bool) -> bytes:
    n = len(jpeg_bytes)
    if n == 0 or n > MAX_BINARY_JPEG_LEN:
        raise ValueError(f"JPEG frame size out of range: {n} bytes")
    fid = (frame_id & 0xFF) or 1
    flags = 1 if is_snapshot else 0
    header = struct.pack("<BBH", fid, flags, n)
    xor = 0
    for b in header:
        xor ^= b
    for b in jpeg_bytes:
        xor ^= b
    return BINARY_MAGIC + header + jpeg_bytes + bytes([xor])


def decode_packet(line: str) -> dict[str, Any] | None:
    text = line.strip()
    if not text or not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or obj.get("k") != "labk":
        return None
    return obj


class SerialBridge:
    def __init__(
        self,
        cfg: SerialConfig,
        on_command: Callable[[dict[str, Any]], None],
    ) -> None:
        self.cfg = cfg
        self.on_command = on_command
        self._stop = threading.Event()
        self._write_lock = threading.Lock()
        self._seq_lock = threading.Lock()
        self._seq = 0
        self._frame_id = 0
        self._ser: Any = None
        self._active_port: str | None = None
        self._thread: threading.Thread | None = None

        self._last_door_rx = 0.0
        self._last_guard_hb = 0.0
        self._guard_rssi: int | None = None
        self._door_local_spk = False

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq = (self._seq + 1) % 65535
            return self._seq

    def _next_frame_id(self) -> int:
        with self._seq_lock:
            self._frame_id = (self._frame_id % 255) + 1
            return self._frame_id

    @property
    def active_port(self) -> str | None:
        return self._active_port

    @property
    def is_door_online(self) -> bool:
        return self._ser is not None and (time.time() - self._last_door_rx) < 25.0

    @property
    def is_guard_online(self) -> bool:
        return self.is_door_online and (time.time() - self._last_guard_hb) < 30.0

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "serial_port": self._active_port,
            "baudrate": self.cfg.baudrate,
            "door_online": self.is_door_online,
            "guard_online": self.is_guard_online,
            "guard_rssi": self._guard_rssi,
            "door_local_spk": self._door_local_spk,
        }

    def start(self) -> None:
        if serial is None:
            logger.warning("pyserial not installed; SerialBridge running in dry mode")
            return
        self._thread = threading.Thread(target=self._run_loop, name="m5-serial-bridge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close_serial()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _candidate_ports(self) -> list[str]:
        ports = [self.cfg.port] + list(self.cfg.fallback_ports)
        seen: list[str] = []
        for p in ports:
            if p and p not in seen:
                seen.append(p)
        return seen

    def _open_serial(self) -> bool:
        if serial is None:
            return False
        for port in self._candidate_ports():
            if port.startswith("/dev/") and not Path(port).exists():
                continue
            try:
                ser = serial.Serial(
                    port=port,
                    baudrate=self.cfg.baudrate,
                    timeout=0.5,
                    write_timeout=1.5,
                )
                self._ser = ser
                self._active_port = port
                self._last_door_rx = time.time()
                logger.info("Connected to M5 #1 Door Bridge on %s @ %d baud", port, self.cfg.baudrate)
                return True
            except Exception as exc:
                logger.debug("Serial open failed for %s: %s", port, exc)
        return False

    def _close_serial(self) -> None:
        with self._write_lock:
            if self._ser is not None:
                try:
                    self._ser.close()
                except Exception:
                    pass
                self._ser = None
                self._active_port = None

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            if self._ser is None:
                if not self._open_serial():
                    self._stop.wait(self.cfg.reconnect_delay_sec)
                    continue

            try:
                raw = self._ser.readline()
                if not raw:
                    continue
                text = raw.decode("utf-8", errors="ignore")
                msg = decode_packet(text)
                if msg is None:
                    continue
                self._handle_incoming(msg)
            except Exception as exc:
                logger.warning("Serial read error (%s); reconnecting", exc)
                self._close_serial()
                self._stop.wait(self.cfg.reconnect_delay_sec)

    def _handle_incoming(self, msg: dict[str, Any]) -> None:
        now = time.time()
        self._last_door_rx = now
        msg_type = msg.get("t")

        if msg_type == "hb":
            src = msg.get("src", "")
            if src == "GUARD":
                self._last_guard_hb = now
                if "rssi" in msg:
                    self._guard_rssi = int(msg["rssi"])
            elif src == "DOOR":
                if "guard_ok" in msg and msg["guard_ok"]:
                    self._last_guard_hb = now
                if "lspk" in msg:
                    self._door_local_spk = bool(msg["lspk"])
        elif msg_type == "cmd":
            if msg.get("src") == "GUARD":
                self._last_guard_hb = now
            try:
                self.on_command(msg)
            except Exception as exc:
                logger.exception("Command handler failed: %s", exc)

    def _write_bytes(self, data: bytes) -> bool:
        with self._write_lock:
            if self._ser is None:
                return False
            try:
                self._ser.write(data)
                self._ser.flush()
                return True
            except Exception as exc:
                logger.warning("Serial write failed: %s", exc)
                try:
                    self._ser.close()
                except Exception:
                    pass
                self._ser = None
                self._active_port = None
                return False

    def send_raw(self, payload: dict[str, Any]) -> bool:
        return self._write_bytes(encode_packet(payload))

    def send_jpeg_frame(self, jpeg_bytes: bytes, is_snapshot: bool = False) -> bool:
        if not self.is_door_online:
            return False
        try:
            packet = encode_binary_frame(jpeg_bytes, self._next_frame_id(), is_snapshot=is_snapshot)
        except ValueError as exc:
            logger.debug("Skipping JPEG frame: %s", exc)
            return False
        return self._write_bytes(packet)

    def send_event(
        self, event: str, count: int, sound: str, bt_ok: bool, who: str = "GUEST"
    ) -> bool:
        clean_who = "".join(ch for ch in who if 32 <= ord(ch) <= 126)[:14] or "GUEST"
        return self.send_raw(
            {
                "k": "labk",
                "t": "ev",
                "seq": self._next_seq(),
                "ev": event,
                "cnt": int(count),
                "who": clean_who,
                "snd": sound,
                "bt": 1 if bt_ok else 0,
            }
        )

    def send_state(self, mode: str, count: int, fps: float, bt_ok: bool, snooze_rem: int) -> bool:
        return self.send_raw(
            {
                "k": "labk",
                "t": "st",
                "mode": mode,
                "cnt": int(count),
                "fps": int(round(fps)),
                "bt": 1 if bt_ok else 0,
                "snz": max(0, int(snooze_rem)),
            }
        )
