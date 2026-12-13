from __future__ import annotations

import argparse
import logging
import socket
from pathlib import Path

import uvicorn

from app.audio.maika_player import MaikaAudioPlayer
from app.config import ConfigStore
from app.controller import LabController
from app.storage.db import LabDatabase
from app.web.api import create_app


def _can_bind(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Lab-K Vision Server")
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parents[1] / "config.yaml")
    parser.add_argument("--no-camera", action="store_true", help="Disable OpenCV/YOLO worker")
    parser.add_argument("--host", type=str, default=None, help="Override listen host")
    parser.add_argument("--port", type=int, default=None, help="Override listen port")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger = logging.getLogger("labk.main")

    store = ConfigStore(args.config)
    db = LabDatabase(
        store.resolve_path(store.config.storage.db_path),
        max_events=store.config.storage.max_db_events,
    )
    audio = MaikaAudioPlayer(store.config.audio, store.resolve_path(store.config.audio.assets_dir))
    controller = LabController(store=store, db=db, audio=audio, enable_vision=not args.no_camera)
    app = create_app(controller)

    host = args.host or store.config.server.host
    port = args.port or store.config.server.port
    if not _can_bind(host, port):
        logger.warning("Cannot bind %s:%d; falling back to %s:%d", host, port, store.config.server.fallback_host, port)
        host = store.config.server.fallback_host

    controller.start()
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        controller.stop()


if __name__ == "__main__":
    main()
