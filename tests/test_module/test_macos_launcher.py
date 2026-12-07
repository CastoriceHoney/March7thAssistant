from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import socketserver
import tempfile
import threading
import pytest

from module.game import macos_launcher as ml


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


def _start_mock_launcher(sock_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            received.append(("GET", self.path, None))
            body = json.dumps({"ok": True, "version": "2.0.5", "platform": "darwin", "running": False}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            received.append(("POST", self.path, payload))
            if self.path == "/v1/hsr/start" and payload.get("gamePath") == "BAD":
                status_code = 400
                resp = {"ok": False, "error": "game_path_missing"}
            else:
                status_code = 200
                resp = {"ok": True, "started": True, "alreadyRunning": False}
            body = json.dumps(resp).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _UnixHTTPServer(str(sock_path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, received


def test_launcher_bridge_client_unix_socket_endpoints():
    with tempfile.TemporaryDirectory(prefix="m7a-", dir="/tmp") as short_dir:
        sock_path = Path(short_dir) / "c.sock"
        server, received = _start_mock_launcher(sock_path)
        try:
            client = ml.LauncherBridgeClient(sock_path)
            assert client.is_socket_available() is True
            status = client.status()
            assert status["platform"] == "darwin"

            started = client.start_hsr("/tmp/StarRail.exe", width=1920, height=1080, automation=True)
            assert started["started"] is True
            assert client.fit_window(1920, 1080)["ok"] is True
            assert client.stop_hsr("/tmp/StarRail.exe")["ok"] is True

            with pytest.raises(ml.LauncherBridgeError) as exc:
                client.start_hsr("BAD")
            assert exc.value.code == "game_path_missing"

            paths = [entry[1] for entry in received]
            assert "/v1/status" in paths
            assert "/v1/hsr/start" in paths
            assert "/v1/hsr/fit-window" in paths
            assert "/v1/hsr/stop" in paths
        finally:
            server.shutdown()
            server.server_close()


def test_launcher_context_and_profile_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("MARCH7TH_LAUNCHER_DATA_DIR", str(tmp_path))
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "active-hsr-launch.json").write_text(json.dumps({"bridgePort": 54321, "retinaMode": True}), encoding="utf-8")
    (runtime / "hsr-profile.json").write_text(json.dumps({"gamePath": "/tmp/Game/StarRail.exe"}), encoding="utf-8")

    assert ml.read_active_hsr_context()["bridgePort"] == 54321
    assert ml.read_hsr_profile()["gamePath"] == "/tmp/Game/StarRail.exe"
