import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import tinytuya
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("tuya_dashboard")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

BASE_DIR = Path(__file__).resolve().parent
DEVICES_FILE = BASE_DIR / "devices.json"
CONFIG_FILE = BASE_DIR / "config.json"

# Common Tuya protocol versions to try when auto-detecting local devices
TUYA_VERSIONS = (3.3, 3.4, 3.5, 3.1)

# Standard DP code -> DP id mapping fallbacks (used for Cloud -> internal state)
CODE_TO_DP_FALLBACK: Dict[str, int] = {
    "switch": 1,
    "switch_1": 1,
    "switch_2": 2,
    "switch_3": 3,
    "switch_4": 4,
    "switch_5": 5,
    "switch_6": 6,
    "add_ele": 17,
    "cur_current": 18,
    "cur_power": 19,
    "cur_voltage": 20,
    "switch_led": 20,
    "bright_value_v2": 22,
    "temp_value_v2": 23,
    "work_mode": 21,
}


def load_cloud_config() -> Dict[str, str]:
    """Load Tuya Cloud credentials from config.json first, then .env."""
    cfg = {
        "api_key": os.getenv("TUYA_API_KEY", "").strip(),
        "api_secret": os.getenv("TUYA_API_SECRET", "").strip(),
        "api_region": os.getenv("TUYA_API_REGION", "us").strip(),
        "api_device_id": os.getenv("TUYA_API_DEVICE_ID", "").strip(),
    }
    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            for k in cfg:
                if saved.get(k):
                    cfg[k] = str(saved[k]).strip()
        except Exception as exc:
            logger.warning("Failed to read config.json: %s", exc)
    return cfg


def save_cloud_config(api_key: str, api_secret: str, api_region: str, api_device_id: str) -> Dict[str, str]:
    cfg = {
        "api_key": api_key.strip(),
        "api_secret": api_secret.strip(),
        "api_region": (api_region or "us").strip().lower(),
        "api_device_id": api_device_id.strip(),
    }
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg


def _parse_switch_index(code: str) -> Optional[int]:
    """Safely extract numeric index from 'switch_1', 'switch_2', etc. Avoids ValueError on 'switch_led'."""
    if not code or not code.startswith("switch_"):
        return None
    suffix = code[len("switch_") :]
    if suffix.isdigit():
        return int(suffix)
    return None


def _normalize_device(raw: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(raw)
    if "local_key" in item and not item.get("key"):
        item["key"] = item["local_key"]
    status_list = item.get("status")
    status_map: Dict[str, Any] = {}
    if isinstance(status_list, list):
        for s in status_list:
            if isinstance(s, dict) and "code" in s:
                status_map[str(s["code"])] = s.get("value")
    item["status_map"] = status_map
    return item


class DeviceWorker:
    """Manages a single Tuya device with non-blocking Local LAN + Cloud fallback."""

    def __init__(
        self,
        device_info: Dict[str, Any],
        get_cloud: Callable[[], Optional[tinytuya.Cloud]],
        get_ip: Callable[[str], Optional[str]],
        on_change: Callable[[str, Dict[str, Any]], None],
        cloud_poll_interval: float = 5.0,
    ):
        self.info = device_info
        self.dev_id: str = device_info["id"]
        self.dev_key: str = device_info.get("key", "")
        self.name: str = device_info.get("name", "Tuya Device")
        self.category: str = device_info.get("category", "")
        self.product_name: str = device_info.get("product_name", "")
        self.version: Optional[float] = self._parse_version(device_info.get("version"))
        self.ip: Optional[str] = device_info.get("ip") or None

        self._get_cloud = get_cloud
        self._get_ip = get_ip
        self._on_change = on_change
        self.cloud_poll_interval = cloud_poll_interval
        self.cloud_only: bool = os.getenv("CLOUD_ONLY", "").strip().lower() in ("1", "true", "yes")

        self._lock = threading.Lock()
        self._dev_lock = threading.Lock()  # Separate socket lock so UI reads NEVER block on socket I/O!
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        self.dev: Optional[tinytuya.OutletDevice] = None
        self.mode: str = "Checking"  # "Local" | "Cloud" | "Offline" | "Checking"
        self.online: bool = bool(device_info.get("online", False))
        self.last_error: str = ""
        self.last_updated: float = 0.0
        self.lock_until: float = 0.0

        # Both code-based (e.g. "switch_1": True) and DP-based (e.g. "1": True)
        self.status_by_code: Dict[str, Any] = dict(device_info.get("status_map") or {})
        self.dps: Dict[str, Any] = {}
        self._hydrate_dps_from_codes()

        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def _parse_version(val: Any) -> Optional[float]:
        if val is None or val == "":
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _hydrate_dps_from_codes(self) -> None:
        for code, val in self.status_by_code.items():
            dp_id = CODE_TO_DP_FALLBACK.get(code)
            if dp_id is None:
                sw_idx = _parse_switch_index(code)
                if sw_idx is not None:
                    dp_id = sw_idx
            if dp_id is not None:
                self.dps[str(dp_id)] = val

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name=f"tuya-{self.dev_id[-6:]}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._dev_lock:
            if self.dev:
                try:
                    self.dev.close()
                except Exception:
                    pass
                self.dev = None

    def trigger_refresh(self) -> None:
        self._wake_event.set()

    def update_info(self, info: Dict[str, Any]) -> None:
        with self._lock:
            self.info = info
            self.name = info.get("name", self.name)
            self.category = info.get("category", self.category)
            self.product_name = info.get("product_name", self.product_name)
            if info.get("key"):
                self.dev_key = info["key"]
            if info.get("ip"):
                self.ip = info["ip"]
            if info.get("version"):
                parsed = self._parse_version(info["version"])
                if parsed:
                    self.version = parsed
            if "online" in info:
                self.online = bool(info["online"])

    def snapshot(self) -> Dict[str, Any]:
        """Thread-safe, lock-free-from-socket snapshot for the UI."""
        with self._lock:
            return {
                "id": self.dev_id,
                "name": self.name,
                "category": self.category,
                "product_name": self.product_name,
                "ip": self.ip,
                "version": self.version,
                "mode": self.mode,
                "online": self.online,
                "status": dict(self.status_by_code),
                "dps": dict(self.dps),
                "last_updated": self.last_updated,
                "last_error": self.last_error,
            }

    def _emit_change(self) -> None:
        try:
            self._on_change(self.dev_id, self.snapshot())
        except Exception as exc:
            logger.debug("on_change callback error for %s: %s", self.dev_id, exc)

    def _try_connect_local(self) -> bool:
        ip = self.ip or self._get_ip(self.dev_id)
        if not ip or not self.dev_key:
            return False

        versions_to_try = (
            [self.version] + [v for v in TUYA_VERSIONS if v != self.version]
            if self.version
            else list(TUYA_VERSIONS)
        )

        with self._dev_lock:
            for ver in versions_to_try:
                if self._stop_event.is_set():
                    return False
                try:
                    dev = tinytuya.OutletDevice(self.dev_id, ip, self.dev_key)
                    dev.set_version(ver)
                    dev.set_socketPersistent(True)
                    dev.set_socketTimeout(1.0)
                    dev.set_socketRetryLimit(1)
                    res = dev.status()
                    if isinstance(res, dict) and "dps" in res and isinstance(res["dps"], dict):
                        self.dev = dev
                        with self._lock:
                            self.ip = ip
                            self.version = ver
                            self.mode = "Local"
                            self.online = True
                            self.last_error = ""
                            self._apply_local_dps_locked(res["dps"])
                        self._emit_change()
                        logger.info("Connected LOCAL to %s (%s) v%s", self.name, ip, ver)
                        return True
                    try:
                        dev.close()
                    except Exception:
                        pass
                except Exception as exc:
                    logger.debug("Local try %s v%s failed: %s", self.dev_id, ver, exc)
        return False

    def _apply_local_dps_locked(self, dps: Dict[str, Any]) -> None:
        now = time.time()
        if now < self.lock_until:
            return
        for k, v in dps.items():
            ks = str(k)
            self.dps[ks] = v
            # Keep status_by_code reasonably synced for common DPs
            if ks == "1":
                if "switch" in self.status_by_code and "switch_1" not in self.status_by_code:
                    self.status_by_code["switch"] = v
                else:
                    self.status_by_code["switch_1"] = v
            elif ks in ("2", "3", "4", "5", "6") and isinstance(v, bool):
                self.status_by_code[f"switch_{ks}"] = v
            elif ks == "17" and self.category == "dlq":
                self.status_by_code["add_ele"] = v
            elif ks == "18" and self.category == "dlq":
                self.status_by_code["cur_current"] = v
            elif ks == "19" and self.category == "dlq":
                self.status_by_code["cur_power"] = v
            elif ks == "20" and self.category == "dlq":
                self.status_by_code["cur_voltage"] = v
            elif ks == "20" and self.category == "dj":
                self.status_by_code["switch_led"] = v
            elif ks == "22" and self.category == "dj":
                self.status_by_code["bright_value_v2"] = v
        self.last_updated = now

    def _fetch_cloud_status(self) -> bool:
        cloud = self._get_cloud()
        if not cloud:
            with self._lock:
                self.mode = "Offline"
                self.last_error = "ยังไม่ได้ตั้งค่า Tuya Cloud API"
            self._emit_change()
            return False
        try:
            res = cloud.getstatus(self.dev_id)
            if isinstance(res, dict) and res.get("success") and isinstance(res.get("result"), list):
                with self._lock:
                    now = time.time()
                    if now >= self.lock_until:
                        for item in res["result"]:
                            if not isinstance(item, dict) or "code" not in item:
                                continue
                            code = str(item["code"])
                            val = item.get("value")
                            self.status_by_code[code] = val

                            dp_id = CODE_TO_DP_FALLBACK.get(code)
                            if dp_id is None:
                                sw_idx = _parse_switch_index(code)
                                if sw_idx is not None:
                                    dp_id = sw_idx
                            if dp_id is not None:
                                self.dps[str(dp_id)] = val
                        self.last_updated = now
                    self.mode = "Cloud"
                    self.online = True
                    self.last_error = ""
                self._emit_change()
                return True

            err_msg = ""
            if isinstance(res, dict):
                err_msg = str(res.get("msg") or res.get("Error") or "Cloud response error")
            with self._lock:
                if self.mode != "Local":
                    self.mode = "Offline"
                self.last_error = err_msg or "ไม่สามารถดึงสถานะจาก Cloud ได้"
            self._emit_change()
            return False
        except Exception as exc:
            with self._lock:
                if self.mode != "Local":
                    self.mode = "Offline"
                self.last_error = str(exc)
            self._emit_change()
            return False

    def _run_loop(self) -> None:
        if self.cloud_only:
            self._fetch_cloud_status()
        elif not self._try_connect_local():
            self._fetch_cloud_status()

        next_local_retry = time.time() + 45.0
        next_local_poll = time.time() + 3.0
        error_count = 0

        while not self._stop_event.is_set():
            if self.mode == "Local" and self.dev is not None:
                try:
                    data = None
                    with self._dev_lock:
                        if self.dev is not None:
                            if time.time() >= next_local_poll:
                                data = self.dev.status()
                                next_local_poll = time.time() + 3.0
                            else:
                                data = self.dev.receive()
                    if isinstance(data, dict) and "dps" in data and isinstance(data["dps"], dict):
                        error_count = 0
                        with self._lock:
                            self._apply_local_dps_locked(data["dps"])
                            self.online = True
                            self.last_error = ""
                        self._emit_change()
                    elif isinstance(data, dict) and "Error" in data:
                        error_count += 1
                        if error_count >= 3:
                            logger.info("Local connection dropped for %s, switching to Cloud", self.name)
                            with self._dev_lock:
                                try:
                                    self.dev.close()
                                except Exception:
                                    pass
                                self.dev = None
                            with self._lock:
                                self.mode = "Cloud"
                            next_local_retry = time.time() + 30.0
                            self._fetch_cloud_status()
                except Exception as exc:
                    error_count += 1
                    logger.debug("Local receive error for %s: %s", self.name, exc)
                    if error_count >= 3:
                        with self._dev_lock:
                            if self.dev:
                                try:
                                    self.dev.close()
                                except Exception:
                                    pass
                                self.dev = None
                        with self._lock:
                            self.mode = "Cloud"
                            self.last_error = str(exc)
                        next_local_retry = time.time() + 30.0
                        self._fetch_cloud_status()
                self._wake_event.wait(0.25)
                self._wake_event.clear()
            else:
                # Periodically retry Local LAN if we have an IP cached (skip in CLOUD_ONLY mode)
                if not self.cloud_only and time.time() >= next_local_retry and self._get_ip(self.dev_id):
                    next_local_retry = time.time() + 60.0
                    if self._try_connect_local():
                        error_count = 0
                        continue
                self._fetch_cloud_status()
                self._wake_event.wait(self.cloud_poll_interval)
                self._wake_event.clear()

    def send_command(
        self,
        dp_id: Optional[int] = None,
        code: Optional[str] = None,
        value: Any = None,
    ) -> Dict[str, Any]:
        """Optimistically update state, then send via Local LAN or fallback to Tuya Cloud."""
        # Determine best dp_id / code pair
        if dp_id is None and code:
            dp_id = CODE_TO_DP_FALLBACK.get(code)
            if dp_id is None:
                sw_idx = _parse_switch_index(code)
                if sw_idx is not None:
                    dp_id = sw_idx

        if code is None and dp_id is not None:
            if self.category == "dj" and dp_id == 20:
                code = "switch_led"
            elif self.category == "dj" and dp_id == 22:
                code = "bright_value_v2"
            elif dp_id == 1:
                if "switch" in self.status_by_code and "switch_1" not in self.status_by_code:
                    code = "switch"
                else:
                    code = "switch_1"
            else:
                code = f"switch_{dp_id}"

        # Optimistic UI update + short lock window so stale reads don't flicker the switch back
        with self._lock:
            if dp_id is not None:
                self.dps[str(dp_id)] = value
            if code:
                self.status_by_code[code] = value
            self.lock_until = time.time() + 2.0
            self.last_updated = time.time()
        self._emit_change()

        # 1) Try Local LAN first
        if self.mode == "Local" and self.dev is not None and dp_id is not None:
            try:
                with self._dev_lock:
                    if isinstance(value, bool) and 1 <= dp_id <= 6:
                        res = self.dev.set_status(value, switch=dp_id)
                    else:
                        res = self.dev.set_value(dp_id, value)
                if isinstance(res, dict) and "Error" not in res:
                    with self._lock:
                        self.last_error = ""
                    return {"ok": True, "via": "Local", "result": res}
            except Exception as exc:
                logger.warning("Local send failed for %s: %s", self.name, exc)
                with self._lock:
                    self.mode = "Cloud"
                    self.last_error = f"Local failed, trying Cloud: {exc}"

        # 2) Fallback to Tuya Cloud
        cloud = self._get_cloud()
        if not cloud:
            with self._lock:
                self.last_error = "ส่งคำสั่งไม่สำเร็จ: ไม่มีทั้ง Local LAN และ Cloud API"
            self._emit_change()
            return {"ok": False, "error": self.last_error}

        try:
            candidate_codes = [code] if code else []
            if code == "switch_1":
                candidate_codes.append("switch")
            elif code == "switch":
                candidate_codes.append("switch_1")

            last_res: Any = None
            for c in candidate_codes:
                if not c:
                    continue
                payload = {"commands": [{"code": c, "value": value}]}
                res = cloud.sendcommand(self.dev_id, payload)
                last_res = res
                if isinstance(res, dict) and res.get("success"):
                    with self._lock:
                        self.last_error = ""
                    self._emit_change()
                    return {"ok": True, "via": "Cloud", "result": res}

            err_msg = str(last_res.get("msg") if isinstance(last_res, dict) else last_res)
            with self._lock:
                self.last_error = f"Cloud command failed: {err_msg}"
            self._emit_change()
            return {"ok": False, "via": "Cloud", "error": err_msg, "result": last_res}
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            self._emit_change()
            return {"ok": False, "via": "Cloud", "error": str(exc)}


class TuyaHub:
    """Central coordinator managing Cloud client, LAN IP cache, and all DeviceWorkers."""

    def __init__(self, on_change: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        self._config = load_cloud_config()
        self._cloud: Optional[tinytuya.Cloud] = None
        self._cloud_lock = threading.Lock()
        self._ip_cache: Dict[str, Dict[str, Any]] = {}
        self._ip_lock = threading.Lock()
        self._workers: Dict[str, DeviceWorker] = {}
        self._workers_lock = threading.Lock()
        self._on_change = on_change or (lambda _id, _snap: None)
        self._scan_in_progress = False
        self._last_cloud_init_try = 0.0
        self.cloud_only: bool = os.getenv("CLOUD_ONLY", "").strip().lower() in ("1", "true", "yes")

        self.load_devices_and_start()
        # Initialize Cloud token in background (and auto-sync if devices.json is missing)
        threading.Thread(target=self._bootstrap_cloud, name="tuya-cloud-init", daemon=True).start()

    def _bootstrap_cloud(self) -> None:
        self._init_cloud()
        if self._cloud is not None and (not DEVICES_FILE.exists() or not self._workers):
            logger.info("No local devices.json found; auto-syncing from Tuya Cloud...")
            res = self.sync_from_cloud()
            if not res.get("ok"):
                logger.warning("Auto-sync skipped/failed: %s", res.get("error"))

    def _init_cloud(self, force: bool = False) -> None:
        with self._cloud_lock:
            now = time.time()
            if not force and self._cloud is not None:
                return
            if not force and (now - self._last_cloud_init_try) < 15.0:
                return
            self._last_cloud_init_try = now
            if (
                self._config.get("api_key")
                and self._config.get("api_secret")
                and self._config.get("api_region")
            ):
                try:
                    self._cloud = tinytuya.Cloud(
                        apiRegion=self._config["api_region"],
                        apiKey=self._config["api_key"],
                        apiSecret=self._config["api_secret"],
                        apiDeviceID=self._config.get("api_device_id") or None,
                    )
                    logger.info("Tuya Cloud client initialized (%s).", self._config["api_region"])
                except Exception as exc:
                    logger.error("Failed to initialize Tuya Cloud client: %s", exc)
                    self._cloud = None
            else:
                self._cloud = None

    def get_cloud(self, force_retry: bool = False) -> Optional[tinytuya.Cloud]:
        if self._cloud is None:
            self._init_cloud(force=force_retry)
        with self._cloud_lock:
            return self._cloud

    def get_config_public(self) -> Dict[str, Any]:
        key = self._config.get("api_key", "")
        secret = self._config.get("api_secret", "")
        return {
            "api_key": key,
            "api_secret_masked": (secret[:4] + "..." + secret[-4:]) if len(secret) > 8 else ("***" if secret else ""),
            "has_secret": bool(secret),
            "api_region": self._config.get("api_region", "us"),
            "api_device_id": self._config.get("api_device_id", ""),
            "cloud_configured": bool(self._cloud),
            "cloud_only": self.cloud_only,
        }

    def update_config(self, api_key: str, api_secret: str, api_region: str, api_device_id: str) -> Dict[str, Any]:
        final_secret = api_secret.strip() if api_secret and api_secret.strip() else self._config.get("api_secret", "")
        self._config = save_cloud_config(api_key, final_secret, api_region, api_device_id)
        self._init_cloud(force=True)
        return self.get_config_public()

    def get_cached_ip(self, dev_id: str) -> Optional[str]:
        with self._ip_lock:
            entry = self._ip_cache.get(dev_id)
            return entry.get("ip") if entry else None

    def scan_lan(self, timeout: int = 3) -> Dict[str, Any]:
        if self._scan_in_progress:
            return {"ok": False, "error": "กำลังสแกนวงแลนอยู่ กรุณารอสักครู่"}
        self._scan_in_progress = True
        try:
            logger.info("Scanning LAN for Tuya devices (%ss)...", timeout)
            scanned = tinytuya.deviceScan(False, timeout)
            found: List[Dict[str, Any]] = []
            with self._ip_lock:
                for ip, info in scanned.items():
                    dev_id = info.get("gwId") or info.get("id")
                    if not dev_id:
                        continue
                    ver = info.get("version")
                    self._ip_cache[dev_id] = {"ip": ip, "version": ver}
                    found.append({"id": dev_id, "ip": ip, "version": ver})
            # Push discovered IPs into running workers and wake them up
            with self._workers_lock:
                for entry in found:
                    w = self._workers.get(entry["id"])
                    if w:
                        w.update_info({"ip": entry["ip"], "version": entry["version"]})
                        w.trigger_refresh()
            return {"ok": True, "count": len(found), "devices": found}
        except Exception as exc:
            logger.error("LAN scan error: %s", exc)
            return {"ok": False, "error": str(exc)}
        finally:
            self._scan_in_progress = False

    def load_devices_and_start(self) -> List[Dict[str, Any]]:
        if not DEVICES_FILE.exists():
            return []
        try:
            raw_devices = json.loads(DEVICES_FILE.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("Failed to read devices.json: %s", exc)
            return []

        devices = [_normalize_device(d) for d in raw_devices if isinstance(d, dict) and d.get("id")]
        with self._workers_lock:
            seen_ids = set()
            for d in devices:
                dev_id = d["id"]
                seen_ids.add(dev_id)
                if dev_id in self._workers:
                    self._workers[dev_id].update_info(d)
                else:
                    w = DeviceWorker(
                        device_info=d,
                        get_cloud=self.get_cloud,
                        get_ip=self.get_cached_ip,
                        on_change=self._on_change,
                    )
                    self._workers[dev_id] = w
                    w.start()
            # Stop workers for devices removed from devices.json
            for old_id in list(self._workers.keys()):
                if old_id not in seen_ids:
                    self._workers.pop(old_id).stop()
        return devices

    def sync_from_cloud(self) -> Dict[str, Any]:
        cloud = self.get_cloud(force_retry=True)
        if not cloud:
            return {"ok": False, "error": "ยังไม่ได้ตั้งค่า Tuya Cloud API (กรุณาตั้งค่าในปุ่ม Settings)"}
        try:
            raw_res = cloud.getdevices(True)
            dev_list: List[Dict[str, Any]] = []
            if isinstance(raw_res, dict) and isinstance(raw_res.get("result"), list):
                dev_list = raw_res["result"]
            elif isinstance(raw_res, list):
                dev_list = raw_res
            else:
                return {"ok": False, "error": f"Cloud ตอบกลับ: {raw_res}"}

            formatted = [_normalize_device(d) for d in dev_list if isinstance(d, dict) and d.get("id")]
            # Preserve any previously discovered LAN IP / version
            with self._ip_lock:
                for d in formatted:
                    cached = self._ip_cache.get(d["id"])
                    if cached:
                        d["ip"] = cached["ip"]
                        if cached.get("version"):
                            d["version"] = cached["version"]

            DEVICES_FILE.write_text(
                json.dumps(formatted, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            self.load_devices_and_start()
            return {"ok": True, "count": len(formatted), "devices": self.list_snapshots()}
        except Exception as exc:
            logger.error("Cloud sync error: %s", exc)
            return {"ok": False, "error": str(exc)}

    def list_snapshots(self) -> List[Dict[str, Any]]:
        with self._workers_lock:
            snaps = [w.snapshot() for w in self._workers.values()]
        snaps.sort(key=lambda x: (x["category"], x["name"].lower()))
        return snaps

    def get_snapshot(self, dev_id: str) -> Optional[Dict[str, Any]]:
        with self._workers_lock:
            w = self._workers.get(dev_id)
        return w.snapshot() if w else None

    def send_command(
        self,
        dev_id: str,
        dp_id: Optional[int] = None,
        code: Optional[str] = None,
        value: Any = None,
    ) -> Dict[str, Any]:
        with self._workers_lock:
            w = self._workers.get(dev_id)
        if not w:
            return {"ok": False, "error": "ไม่พบอุปกรณ์นี้ในระบบ"}
        return w.send_command(dp_id=dp_id, code=code, value=value)

    def refresh_device(self, dev_id: str) -> bool:
        with self._workers_lock:
            w = self._workers.get(dev_id)
        if not w:
            return False
        w.trigger_refresh()
        return True

    def stop_all(self) -> None:
        with self._workers_lock:
            for w in self._workers.values():
                w.stop()
            self._workers.clear()
