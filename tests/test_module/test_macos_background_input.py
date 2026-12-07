import json
import os
import socket
import threading
import pytest

from module.automation import macos_background_input as mbi
from module.automation import macos_window as mw
from module.automation.background_input import GameWindowLost


class _MockBridgeServer:
    def __init__(self, token="secret-token", width=1920, height=1080):
        self.token = token
        self.width = width
        self.height = height
        self.received = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(4)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            rfile = conn.makefile("rb")
            for raw in rfile:
                req = json.loads(raw.decode("utf-8"))
                self.received.append(req)
                if req.get("token") != self.token:
                    resp = {"ok": False, "error": "unauthorized"}
                elif req.get("op") == "window_info":
                    resp = {"ok": True, "found": True, "hwnd": 1001, "client_w": self.width, "client_h": self.height, "visible": True, "minimized": False}
                else:
                    resp = {"ok": True}
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass


class _DummyPause:
    def register_input(self, handler):
        self.handler = handler

    def checkpoint(self):
        pass

    def check_stop(self):
        pass


def _make_shm(path):
    path.write_bytes(mw.AUTOMATION_SHM_STRUCT.pack(
        mw.AUTOMATION_SHM_MAGIC, mw.AUTOMATION_SHM_VERSION, os.getpid(), 55, mw.SHM_FLAG_VISIBLE, 2,
        100.0, 50.0, 960.0, 540.0, 2.0, 0, 0, 0, 0.0, 0.0, b"\x00" * 32,
    ))


def test_macos_background_input_click_drag_key_and_virtual_cursor(monkeypatch, tmp_path):
    shm_path = tmp_path / "bg.shm"
    _make_shm(shm_path)
    server = _MockBridgeServer()
    try:
        ctx = {"bridgePort": server.port, "bridgeToken": server.token, "shmPath": str(shm_path), "retinaMode": True}
        win = mw.MacWindow(55, os.getpid(), "崩坏：星穹铁道", 100.0, 50.0, 960.0, 540.0, 2.0, 1920, 1080, True, False)
        monkeypatch.setattr(mbi, "read_active_hsr_context", lambda: ctx)
        monkeypatch.setattr(mbi, "is_game_process_running", lambda name: True)
        monkeypatch.setattr(mbi, "find_window", lambda title: win)

        handler = mbi.MacBackgroundInput(None, "崩坏：星穹铁道", "StarRail.exe", controller=_DummyPause())
        try:
            assert handler.is_available() is True
            assert handler.mouse_click(960, 540) is True
            ops = [r["op"] for r in server.received]
            assert "mouse_move" in ops and "mouse_down" in ops and "mouse_up" in ops

            with mw.AutomationSHM(shm_path, writable=False) as shm:
                state = shm.read_state()
                assert state is not None
                assert state["cursor_active"] == 1
                assert state["cursor_x"] == pytest.approx(580.0)
                assert state["cursor_y"] == pytest.approx(320.0)

            assert handler.press_key("f", wait_time=0.01) is True
            assert handler.mouse_move_relative(40, -10) is True
            assert handler.secretly_write("ab", interval=0.0) is True
            assert handler.mouse_drag(100, 100, 300, 300, duration=0.02) is True
            assert handler.mouse_scroll(2, direction=-1, pause=False) is True

            assert any(r["op"] == "key_event" and r["vk"] == ord("F") for r in server.received)
            assert any(r["op"] == "mouse_relative" and r["dx"] == 40 and r["dy"] == -10 for r in server.received)
            assert any(r["op"] == "char_event" and r["code"] == ord("a") for r in server.received)
            assert any(r["op"] == "mouse_move" and r.get("down") is True for r in server.received)
            assert any(r["op"] == "mouse_wheel" and r["delta"] == -120 for r in server.received)

            handler.release_all()
            with mw.AutomationSHM(shm_path, writable=False) as shm:
                cleared = shm.read_state()
                assert cleared is not None
                assert cleared["cursor_active"] == 0
                assert cleared["suppress_bg_mouse"] == 0
        finally:
            handler.close()
    finally:
        server.close()


def test_macos_background_input_wait_raises_on_process_exit(monkeypatch):
    monkeypatch.setattr(mbi, "is_game_process_running", lambda name: False)
    handler = mbi.MacBackgroundInput(None, "崩坏：星穹铁道", "StarRail.exe", controller=_DummyPause())
    try:
        with pytest.raises(GameWindowLost):
            handler.wait_for_window(1.0)
    finally:
        handler.close()
