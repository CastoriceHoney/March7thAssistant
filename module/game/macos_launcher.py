import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional


DEFAULT_LAUNCHER_APP_NAME = "March7th Launcher"


class LauncherBridgeError(RuntimeError):
    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def launcher_data_dir() -> Path:
    override = os.environ.get("MARCH7TH_LAUNCHER_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".march7th-launcher"


def control_socket_path() -> Path:
    return launcher_data_dir() / "runtime" / "control.sock"


def active_context_path() -> Path:
    return launcher_data_dir() / "runtime" / "active-hsr-launch.json"


def hsr_profile_path() -> Path:
    return launcher_data_dir() / "runtime" / "hsr-profile.json"


def _read_json_file(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def read_active_hsr_context() -> Optional[dict[str, Any]]:
    return _read_json_file(active_context_path())


def read_hsr_profile() -> Optional[dict[str, Any]]:
    return _read_json_file(hsr_profile_path())


def launcher_app_paths() -> list[Path]:
    return [
        Path("/Applications") / f"{DEFAULT_LAUNCHER_APP_NAME}.app",
        Path.home() / "Applications" / f"{DEFAULT_LAUNCHER_APP_NAME}.app",
    ]


def find_launcher_app() -> Optional[Path]:
    for candidate in launcher_app_paths():
        if candidate.exists():
            return candidate
    return None


def launcher_app_installed() -> bool:
    return control_socket_path().exists() or find_launcher_app() is not None


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 10.0):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


class LauncherBridgeClient:
    def __init__(self, sock_path: Optional[Path] = None):
        self._sock_path = Path(sock_path) if sock_path is not None else control_socket_path()

    @property
    def sock_path(self) -> Path:
        return self._sock_path

    def _request(self, method: str, endpoint: str, payload: Optional[dict[str, Any]] = None, timeout: float = 10.0) -> dict[str, Any]:
        if not self._sock_path.exists():
            raise LauncherBridgeError("未检测到 March7th Launcher 本地控制通道", code="socket_missing")
        conn = _UnixHTTPConnection(str(self._sock_path), timeout=timeout)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        try:
            conn.request(method, endpoint, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
        except OSError as exc:
            raise LauncherBridgeError(f"无法连接 March7th Launcher：{exc}", code="connect_failed") from exc
        finally:
            conn.close()

        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise LauncherBridgeError(f"March7th Launcher 返回了无效响应：{raw[:120]}", code="invalid_json") from exc

        if resp.status >= 400 or not data.get("ok", False):
            err_code = str(data.get("error") or f"http_{resp.status}")
            raise LauncherBridgeError(f"March7th Launcher 请求失败：{err_code}", code=err_code)
        return data

    def is_socket_available(self, timeout: float = 2.0) -> bool:
        try:
            self.status(timeout=timeout)
            return True
        except Exception:
            return False

    def ensure_running(self, timeout: float = 20.0) -> bool:
        if self.is_socket_available(timeout=1.5):
            return True
        if sys.platform != "darwin":
            return False
        app_path = find_launcher_app()
        cmd = ["open", "-g", str(app_path)] if app_path is not None else ["open", "-g", "-a", DEFAULT_LAUNCHER_APP_NAME]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise LauncherBridgeError(f"无法拉起 March7th Launcher：{exc}", code="launch_failed") from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_socket_available(timeout=1.0):
                return True
            time.sleep(0.3)
        raise LauncherBridgeError("等待 March7th Launcher 启动超时，请确认已安装并完成授权", code="launcher_timeout")

    def status(self, timeout: float = 5.0) -> dict[str, Any]:
        return self._request("GET", "/v1/status", timeout=timeout)

    def start_hsr(
        self,
        game_path: str = "",
        *,
        private_server: Optional[bool] = None,
        width: int = 0,
        height: int = 0,
        automation: bool = True,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        self.ensure_running(timeout=20.0)
        payload: dict[str, Any] = {"automation": bool(automation)}
        if game_path:
            payload["gamePath"] = str(game_path)
        if private_server is not None:
            payload["privateServer"] = bool(private_server)
        if width > 0 and height > 0:
            payload["width"] = int(width)
            payload["height"] = int(height)
        return self._request("POST", "/v1/hsr/start", payload=payload, timeout=timeout)

    def stop_hsr(self, game_path: str = "", timeout: float = 15.0) -> dict[str, Any]:
        payload = {"gamePath": str(game_path)} if game_path else {}
        return self._request("POST", "/v1/hsr/stop", payload=payload, timeout=timeout)

    def fit_window(self, width: int = 1920, height: int = 1080, timeout: float = 30.0) -> dict[str, Any]:
        self.ensure_running(timeout=10.0)
        return self._request("POST", "/v1/hsr/fit-window", payload={"width": int(width), "height": int(height)}, timeout=timeout)
