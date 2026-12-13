from __future__ import annotations

import asyncio
import logging
import math
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import FaceIdConfig
from app.storage.db import LabDatabase

logger = logging.getLogger("labk.faceid")

try:
    import cv2
except ImportError:
    cv2 = None

try:
    import numpy as np
except ImportError:
    np = None

try:
    import edge_tts
except ImportError:
    edge_tts = None


def to_ascii_display_name(name: str, max_len: int = 14) -> str:
    norm = unicodedata.normalize("NFD", name)
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    stripped = stripped.replace("Đ", "D").replace("đ", "d")
    clean = "".join(ch for ch in stripped if 32 <= ord(ch) <= 126).strip().upper()
    return (clean or "MEMBER")[:max_len]


def normalize_embedding(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm < 1e-9:
        return list(vec)
    return [float(x / norm) for x in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return -1.0
    return sum(x * y for x, y in zip(a, b))


@dataclass
class FaceMatch:
    member_id: int
    name: str
    display_name: str
    score: float
    wav_path: Path | None


class FaceIdEngine:
    def __init__(self, cfg: FaceIdConfig, db: LabDatabase, members_dir: Path) -> None:
        self.cfg = cfg
        self.db = db
        self.members_dir = members_dir
        self.members_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._app: Any = None
        self._ready = False
        self._status = "disabled" if not cfg.enabled else "loading"
        self._members_cache: list[dict[str, Any]] = []
        self.reload_members()

    @property
    def is_ready(self) -> bool:
        return self._ready

    @property
    def status(self) -> str:
        return self._status

    def start_async_load(self) -> None:
        if not self.cfg.enabled:
            self._status = "disabled"
            return
        t = threading.Thread(target=self._load_model, name="insightface-loader", daemon=True)
        t.start()

    def _load_model(self) -> None:
        try:
            from insightface.app import FaceAnalysis

            root_dir = self.members_dir.parent / "insightface_models"
            root_dir.mkdir(parents=True, exist_ok=True)
            app = FaceAnalysis(
                name=self.cfg.model_name,
                root=str(root_dir),
                providers=["CPUExecutionProvider"],
            )
            app.prepare(ctx_id=-1, det_size=(320, 320))
            with self._lock:
                self._app = app
                self._ready = True
                self._status = f"ready:{self.cfg.model_name}"
            logger.info("InsightFace (%s) loaded on CPU", self.cfg.model_name)
        except Exception as exc:
            with self._lock:
                self._ready = False
                self._status = f"unavailable:{type(exc).__name__}"
            logger.warning("InsightFace unavailable (%s); FaceID running in fallback GUEST mode", exc)

    def reload_members(self) -> None:
        members = self.db.list_members()
        with self._lock:
            self._members_cache = members

    def list_members_public(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "id": m["id"],
                    "name": m["name"],
                    "display_name": to_ascii_display_name(m["name"]),
                    "greeting": m["greeting"],
                    "sample_count": m["sample_count"],
                    "has_wav": bool(m["wav_path"] and Path(m["wav_path"]).exists()),
                    "created_ts": m["created_ts"],
                }
                for m in self._members_cache
            ]

    def extract_embedding(self, bgr_image) -> list[float] | None:
        if not self._ready or self._app is None or bgr_image is None:
            return None
        with self._lock:
            app = self._app
        faces = app.get(bgr_image)
        if not faces:
            return None
        best = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        emb = getattr(best, "normed_embedding", None)
        if emb is None:
            emb = getattr(best, "embedding", None)
        if emb is None:
            return None
        return normalize_embedding([float(x) for x in emb.tolist()])

    def match_embedding(self, embedding: list[float]) -> FaceMatch | None:
        norm_emb = normalize_embedding(embedding)
        with self._lock:
            members = list(self._members_cache)

        best_match: FaceMatch | None = None
        best_score = self.cfg.similarity_threshold

        for m in members:
            for ref in m["embeddings"]:
                score = cosine_similarity(norm_emb, ref)
                if score >= best_score:
                    best_score = score
                    wp = Path(m["wav_path"]) if m["wav_path"] else None
                    if wp and not wp.exists():
                        wp = None
                    best_match = FaceMatch(
                        member_id=m["id"],
                        name=m["name"],
                        display_name=to_ascii_display_name(m["name"]),
                        score=round(score, 3),
                        wav_path=wp,
                    )
        return best_match

    def identify_from_frames(
        self,
        frames: list[Any],
        person_box: tuple[float, float, float, float] | None = None,
    ) -> FaceMatch | None:
        if not self._ready or not frames:
            return None
        with self._lock:
            if not self._members_cache:
                return None

        crops: list[tuple[float, Any]] = []
        for frame in reversed(frames):
            if frame is None:
                continue
            crop = self._crop_upper_region(frame, person_box)
            sharp = self._sharpness(crop)
            crops.append((sharp, crop))

        crops.sort(key=lambda item: item[0], reverse=True)
        for _, crop in crops[:2]:
            emb = self.extract_embedding(crop)
            if emb is not None:
                match = self.match_embedding(emb)
                if match is not None:
                    return match

        # Fallback: full newest frame if person box missed the face
        emb = self.extract_embedding(frames[-1])
        return self.match_embedding(emb) if emb is not None else None

    def _crop_upper_region(self, frame, box: tuple[float, float, float, float] | None):
        if box is None:
            return frame
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = box
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        cx1 = max(0, int(x1 - bw * 0.25))
        cy1 = max(0, int(y1 - bh * 0.20))
        cx2 = min(w, int(x2 + bw * 0.25))
        cy2 = min(h, int(y1 + bh * 0.65))
        if (cx2 - cx1) < 60 or (cy2 - cy1) < 60:
            return frame
        return frame[cy1:cy2, cx1:cx2]

    def _sharpness(self, img) -> float:
        if cv2 is None or img is None or img.size == 0:
            return 0.0
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())

    def enroll_from_bgr(self, name: str, greeting: str, bgr_image) -> dict[str, Any]:
        if not self._ready:
            raise RuntimeError(f"InsightFace not ready ({self._status})")
        emb = self.extract_embedding(bgr_image)
        if emb is None:
            raise ValueError("Không phát hiện khuôn mặt rõ trong ảnh — hãy đứng đối diện camera sáng hơn")
        final_greeting = greeting.strip() or f"Chào mừng {name.strip()} đến AC Lab"
        rec = self.db.upsert_member(name=name, greeting=final_greeting, embedding=emb)
        wav_path = self.synthesize_member_wav(rec["id"], final_greeting)
        if wav_path is not None:
            self.db.update_member_wav(rec["id"], str(wav_path))
            rec["wav_path"] = str(wav_path)
            rec["has_wav"] = True
        else:
            rec["has_wav"] = False
        self.reload_members()
        rec["display_name"] = to_ascii_display_name(rec["name"])
        return rec

    def delete_member(self, member_id: int) -> bool:
        removed = self.db.delete_member(member_id)
        if not removed:
            return False
        wp = removed.get("wav_path")
        if wp:
            try:
                Path(wp).unlink(missing_ok=True)
            except Exception:
                pass
        self.reload_members()
        return True

    def synthesize_member_wav(self, member_id: int, text: str) -> Path | None:
        if edge_tts is None:
            logger.warning("edge_tts not installed; skipping custom greeting WAV for member %d", member_id)
            return None
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            logger.warning("ffmpeg not installed; skipping custom greeting WAV for member %d", member_id)
            return None

        out_wav = self.members_dir / f"member_{member_id}.wav"
        try:
            with tempfile.TemporaryDirectory() as td:
                mp3_path = Path(td) / "voice.mp3"

                async def _gen() -> None:
                    last_exc: Exception | None = None
                    for attempt in range(6):
                        try:
                            comm = edge_tts.Communicate(text=text, voice=self.cfg.tts_voice)
                            await comm.save(str(mp3_path))
                            return
                        except Exception as exc:
                            last_exc = exc
                            if attempt + 1 < 6:
                                await asyncio.sleep(1.2)
                    assert last_exc is not None
                    raise last_exc

                asyncio.run(_gen())
                flt = (
                    "aresample=44100,aformat=channel_layouts=mono,"
                    "silenceremove=start_periods=1:start_threshold=-45dB,"
                    "equalizer=f=2400:t=q:w=1.2:g=3.5,"
                    "aecho=0.8:0.7:50|100:0.20|0.08,"
                    "acompressor=threshold=-16dB:ratio=3.5:attack=4:release=70:makeup=5dB,"
                    "alimiter=limit=0.95,"
                    "adelay=150|150"
                )
                res = subprocess.run(
                    [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(mp3_path),
                        "-af", flt,
                        "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
                        str(out_wav),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if res.returncode != 0:
                    logger.warning("ffmpeg member WAV failed: %s", res.stderr)
                    return None
            return out_wav
        except Exception as exc:
            logger.warning("Failed to synthesize greeting for member %d: %s", member_id, exc)
            return None
