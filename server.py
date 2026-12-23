import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Set

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tuya_manager import TuyaHub

logger = logging.getLogger("tuya_server")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


class ConnectionManager:
    def __init__(self) -> None:
        self.active: Set[WebSocket] = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.active.discard(ws)

    async def broadcast_json(self, payload: Dict[str, Any]) -> None:
        if not self.active:
            return
        dead = []
        for ws in list(self.active):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.active.discard(ws)

    def broadcast_threadsafe(self, payload: Dict[str, Any]) -> None:
        if self.loop and self.loop.is_running() and self.active:
            asyncio.run_coroutine_threadsafe(self.broadcast_json(payload), self.loop)


ws_manager = ConnectionManager()
hub: Optional[TuyaHub] = None


def _on_device_change(dev_id: str, snapshot: Dict[str, Any]) -> None:
    ws_manager.broadcast_threadsafe({"type": "device_update", "device": snapshot})


@asynccontextmanager
async def lifespan(app: FastAPI):
    global hub
    ws_manager.loop = asyncio.get_running_loop()
    hub = TuyaHub(on_change=_on_device_change)
    logger.info("Tuya Dashboard server started.")
    try:
        yield
    finally:
        if hub:
            hub.stop_all()
        logger.info("Tuya Dashboard server stopped.")


app = FastAPI(title="Smart Home Tuya Dashboard", lifespan=lifespan)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class CommandRequest(BaseModel):
    dp_id: Optional[int] = None
    code: Optional[str] = None
    value: Any


class ConfigRequest(BaseModel):
    api_key: str
    api_secret: str = ""
    api_region: str = "us"
    api_device_id: str = ""


@app.get("/")
async def serve_index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="UI file not found")
    return FileResponse(str(index_path))


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "device_count": len(hub.list_snapshots()) if hub else 0,
        "ws_clients": len(ws_manager.active),
    }


@app.get("/api/config")
async def get_config():
    assert hub is not None
    return hub.get_config_public()


@app.post("/api/config")
async def update_config(req: ConfigRequest):
    assert hub is not None
    cfg = await asyncio.to_thread(
        hub.update_config, req.api_key, req.api_secret, req.api_region, req.api_device_id
    )
    return {"ok": True, "config": cfg}


@app.get("/api/devices")
async def list_devices():
    assert hub is not None
    return {"devices": hub.list_snapshots()}


@app.get("/api/devices/{dev_id}")
async def get_device(dev_id: str):
    assert hub is not None
    snap = hub.get_snapshot(dev_id)
    if not snap:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"device": snap}


@app.post("/api/devices/{dev_id}/command")
async def send_command(dev_id: str, req: CommandRequest):
    assert hub is not None
    if req.dp_id is None and not req.code:
        raise HTTPException(status_code=400, detail="Must provide dp_id or code")
    res = await asyncio.to_thread(hub.send_command, dev_id, req.dp_id, req.code, req.value)
    return res


@app.post("/api/devices/{dev_id}/refresh")
async def refresh_device(dev_id: str):
    assert hub is not None
    ok = hub.refresh_device(dev_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True}


@app.post("/api/sync")
async def sync_devices():
    assert hub is not None
    res = await asyncio.to_thread(hub.sync_from_cloud)
    if res.get("ok"):
        await ws_manager.broadcast_json({"type": "snapshot", "devices": res["devices"]})
    return res


@app.post("/api/scan")
async def scan_lan():
    assert hub is not None
    res = await asyncio.to_thread(hub.scan_lan, 3)
    await ws_manager.broadcast_json({"type": "snapshot", "devices": hub.list_snapshots()})
    return res


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    assert hub is not None
    await ws_manager.connect(ws)
    try:
        # Send immediate initial snapshot on connect
        await ws.send_json({"type": "snapshot", "devices": hub.list_snapshots()})
        while True:
            # Keep connection alive; accept optional ping/refresh messages
            data = await ws.receive_json()
            if data.get("type") == "ping":
                await ws.send_json({"type": "pong"})
            elif data.get("type") == "refresh":
                await ws.send_json({"type": "snapshot", "devices": hub.list_snapshots()})
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=False)
