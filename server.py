import asyncio
import hashlib
import hmac
import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Set

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tuya_manager import TuyaHub

logger = logging.getLogger("tuya_server")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# Optional password protection for public cloud deployments (e.g., Render)
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
SESSION_COOKIE = "tuya_dash_session"
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip() or secrets.token_hex(32)


def _make_session_token() -> str:
    return hmac.new(SESSION_SECRET.encode(), DASHBOARD_PASSWORD.encode(), hashlib.sha256).hexdigest()


def _is_authenticated_token(token: Optional[str]) -> bool:
    if not DASHBOARD_PASSWORD:
        return True
    if not token:
        return False
    return hmac.compare_digest(token, _make_session_token())


def require_auth(request: Request) -> None:
    if not _is_authenticated_token(request.cookies.get(SESSION_COOKIE)):
        raise HTTPException(status_code=401, detail="Unauthorized")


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
    logger.info("Tuya Dashboard server started (cloud_only=%s, auth=%s).", hub.cloud_only, bool(DASHBOARD_PASSWORD))
    try:
        yield
    finally:
        if hub:
            hub.stop_all()
        logger.info("Tuya Dashboard server stopped.")


app = FastAPI(title="Smart Home Tuya Dashboard", lifespan=lifespan)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class LoginRequest(BaseModel):
    password: str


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
        "cloud_only": hub.cloud_only if hub else False,
    }


@app.get("/api/auth/status")
async def auth_status(request: Request):
    return {
        "auth_required": bool(DASHBOARD_PASSWORD),
        "authenticated": _is_authenticated_token(request.cookies.get(SESSION_COOKIE)),
        "cloud_only": hub.cloud_only if hub else False,
    }


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, response: Response):
    if not DASHBOARD_PASSWORD:
        return {"ok": True}
    if not hmac.compare_digest(req.password, DASHBOARD_PASSWORD):
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง")
    response.set_cookie(
        key=SESSION_COOKIE,
        value=_make_session_token(),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 30,
    )
    return {"ok": True}


@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(key=SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/config", dependencies=[Depends(require_auth)])
async def get_config():
    assert hub is not None
    return hub.get_config_public()


@app.post("/api/config", dependencies=[Depends(require_auth)])
async def update_config(req: ConfigRequest):
    assert hub is not None
    cfg = await asyncio.to_thread(
        hub.update_config, req.api_key, req.api_secret, req.api_region, req.api_device_id
    )
    return {"ok": True, "config": cfg}


@app.get("/api/devices", dependencies=[Depends(require_auth)])
async def list_devices():
    assert hub is not None
    return {"devices": hub.list_snapshots()}


@app.get("/api/devices/{dev_id}", dependencies=[Depends(require_auth)])
async def get_device(dev_id: str):
    assert hub is not None
    snap = hub.get_snapshot(dev_id)
    if not snap:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"device": snap}


@app.post("/api/devices/{dev_id}/command", dependencies=[Depends(require_auth)])
async def send_command(dev_id: str, req: CommandRequest):
    assert hub is not None
    if req.dp_id is None and not req.code:
        raise HTTPException(status_code=400, detail="Must provide dp_id or code")
    res = await asyncio.to_thread(hub.send_command, dev_id, req.dp_id, req.code, req.value)
    return res


@app.post("/api/devices/{dev_id}/refresh", dependencies=[Depends(require_auth)])
async def refresh_device(dev_id: str):
    assert hub is not None
    ok = hub.refresh_device(dev_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True}


@app.post("/api/sync", dependencies=[Depends(require_auth)])
async def sync_devices():
    assert hub is not None
    res = await asyncio.to_thread(hub.sync_from_cloud)
    if res.get("ok"):
        await ws_manager.broadcast_json({"type": "snapshot", "devices": res["devices"]})
    return res


@app.post("/api/scan", dependencies=[Depends(require_auth)])
async def scan_lan():
    assert hub is not None
    if hub.cloud_only:
        return {"ok": False, "error": "โหมด Cloud-only ไม่รองรับการสแกนวงแลน"}
    res = await asyncio.to_thread(hub.scan_lan, 3)
    await ws_manager.broadcast_json({"type": "snapshot", "devices": hub.list_snapshots()})
    return res


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    assert hub is not None
    if not _is_authenticated_token(ws.cookies.get(SESSION_COOKIE)):
        await ws.close(code=1008)
        return
    await ws_manager.connect(ws)
    try:
        # Send immediate initial snapshot on connect
        await ws.send_json({"type": "snapshot", "devices": hub.list_snapshots()})
        while True:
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

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
