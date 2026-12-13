from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.controller import LabController

STATIC_DIR = Path(__file__).resolve().parent / "static"


class ModePayload(BaseModel):
    mode: str


class CountPayload(BaseModel):
    action: str


class SimulatePayload(BaseModel):
    direction: str


class TestChimePayload(BaseModel):
    sound: str = "circle_k"


class SnoozePayload(BaseModel):
    seconds: int = 900


class VolumePayload(BaseModel):
    volume_percent: int = Field(ge=0, le=100)


class DoorLinePayload(BaseModel):
    x1: float = Field(ge=0.0, le=1.0)
    y1: float = Field(ge=0.0, le=1.0)
    x2: float = Field(ge=0.0, le=1.0)
    y2: float = Field(ge=0.0, le=1.0)
    invert_direction: bool = False


class EnrollCamPayload(BaseModel):
    name: str
    greeting: str = ""


class M5CamPayload(BaseModel):
    enabled: bool = True
    duration_sec: int = 30


def create_app(controller: LabController) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        controller.bind_event_loop(asyncio.get_running_loop())
        yield

    app = FastAPI(title="Lab-K Vision", version="2.0.0", lifespan=lifespan)

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/state")
    async def get_state():
        return controller.get_state()

    @app.get("/api/events")
    async def get_events(limit: int = 30):
        return {"events": controller.db.recent_events(limit=min(limit, 200))}

    @app.post("/api/mode")
    async def post_mode(body: ModePayload):
        try:
            return controller.set_mode(body.mode, source="WEB")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/count")
    async def post_count(body: CountPayload):
        try:
            return controller.adjust_count(body.action, source="WEB")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/simulate")
    async def post_simulate(body: SimulatePayload):
        direction = body.direction.strip().upper()
        if direction not in ("ENTER", "EXIT"):
            raise HTTPException(status_code=400, detail="direction must be ENTER or EXIT")
        frames = controller.vision.get_recent_frames() if direction == "ENTER" else None
        rec = await asyncio.to_thread(controller.on_door_cross, direction, "SIM", frames, None, None)
        return {"event": rec, "state": controller.get_state()}

    @app.post("/api/test-chime")
    async def post_test_chime(body: TestChimePayload):
        rec = controller.trigger_test_chime(body.sound, source="WEB")
        return {"event": rec, "state": controller.get_state()}

    @app.post("/api/snooze")
    async def post_snooze(body: SnoozePayload):
        return controller.set_snooze(body.seconds, source="WEB")

    @app.post("/api/volume")
    async def post_volume(body: VolumePayload):
        return controller.set_volume(body.volume_percent)

    @app.post("/api/bt/reconnect")
    async def post_bt_reconnect():
        res = await asyncio.to_thread(controller.audio.force_reconnect)
        return {**res, "state": controller.get_state()}

    @app.post("/api/m5-cam")
    async def post_m5_cam(body: M5CamPayload):
        return controller.set_m5_cam_live(body.enabled, duration_sec=body.duration_sec)

    @app.post("/api/m5-snap")
    async def post_m5_snap():
        ok = await asyncio.to_thread(controller.send_m5_snapshot)
        return {"sent": ok}

    @app.post("/api/door-line")
    async def post_door_line(body: DoorLinePayload):
        return controller.update_door_line(
            x1=body.x1,
            y1=body.y1,
            x2=body.x2,
            y2=body.y2,
            invert_direction=body.invert_direction,
        )

    @app.get("/api/members")
    async def get_members():
        return {
            "face_id_status": controller.face_id.status,
            "members": controller.face_id.list_members_public(),
        }

    @app.post("/api/members/enroll-camera")
    async def post_enroll_camera(body: EnrollCamPayload):
        try:
            member = await asyncio.to_thread(
                controller.enroll_member_from_camera, body.name, body.greeting
            )
            return {"member": member, "members": controller.face_id.list_members_public()}
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/members/enroll-upload")
    async def post_enroll_upload(
        name: str = Form(...),
        greeting: str = Form(""),
        file: UploadFile = File(...),
    ):
        raw = await file.read()
        try:
            member = await asyncio.to_thread(
                controller.enroll_member_from_bytes, name, greeting, raw
            )
            return {"member": member, "members": controller.face_id.list_members_public()}
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/members/{member_id}")
    async def delete_member(member_id: int):
        ok = controller.delete_member(member_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Member not found")
        return {"deleted": True, "members": controller.face_id.list_members_public()}

    @app.get("/api/stream.mjpeg")
    async def mjpeg_stream():
        controller.vision.acquire_viewer()

        async def _gen():
            try:
                while True:
                    jpeg = await asyncio.to_thread(controller.vision.get_latest_jpeg, 1.0)
                    if jpeg is None:
                        await asyncio.sleep(0.1)
                        continue
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                    )
            finally:
                controller.vision.release_viewer()

        return StreamingResponse(_gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        q = controller.subscribe_ws()
        try:
            await ws.send_json(
                {
                    "type": "init",
                    "state": controller.get_state(),
                    "events": controller.db.recent_events(limit=30),
                }
            )
            while True:
                msg = await q.get()
                await ws.send_json(msg)
        except WebSocketDisconnect:
            pass
        finally:
            controller.unsubscribe_ws(q)

    return app
