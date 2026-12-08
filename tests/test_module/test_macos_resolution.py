import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from module.game.local import LocalGameController
from tasks.game.starrailcontroller import StarRailController


def test_start_macos_game_passes_1080_when_auto_resolution_enabled(monkeypatch, tmp_path):
    exe = tmp_path / "StarRail.exe"
    exe.write_bytes(b"")
    cfg = SimpleNamespace(
        game_path=str(exe),
        game_process_name="StarRail",
        game_title_name="崩坏：星穹铁道",
        game_launch_method="march7th_launcher",
        script_path="",
        control_backend="local",
        auto_set_resolution_enable=True,
        get_value=lambda k, d=None: True if k == "auto_set_resolution_enable" else d,
    )
    ctrl = LocalGameController(cfg, logger=MagicMock())
    start_calls = []

    class FakeClient:
        def start_hsr(self, game_path="", *, private_server=None, width=0, height=0, automation=True, timeout=60.0):
            start_calls.append({
                "game_path": game_path,
                "private_server": private_server,
                "width": width,
                "height": height,
                "automation": automation,
            })
            return {"ok": True, "started": True, "alreadyRunning": False}

    monkeypatch.delenv("MARCH7TH_LAUNCHER_PRIVATE_SERVER", raising=False)
    monkeypatch.setattr("module.game.macos_launcher.LauncherBridgeClient", FakeClient)
    monkeypatch.setattr("module.game.macos_launcher.launcher_app_installed", lambda: True)
    assert ctrl._start_macos_game() is True
    assert start_calls == [{
        "game_path": str(exe),
        "private_server": False,
        "width": 1920,
        "height": 1080,
        "automation": True,
    }]


def test_start_macos_game_passes_zero_size_when_auto_resolution_disabled(monkeypatch, tmp_path):
    exe = tmp_path / "StarRail.exe"
    exe.write_bytes(b"")
    cfg = SimpleNamespace(
        game_path=str(exe),
        game_process_name="StarRail",
        game_title_name="崩坏：星穹铁道",
        game_launch_method="march7th_launcher",
        script_path="",
        control_backend="local",
        auto_set_resolution_enable=False,
        get_value=lambda k, d=None: False if k == "auto_set_resolution_enable" else d,
    )
    ctrl = LocalGameController(cfg, logger=MagicMock())
    start_calls = []

    class FakeClient:
        def start_hsr(self, game_path="", *, private_server=None, width=0, height=0, automation=True, timeout=60.0):
            start_calls.append((width, height, private_server, automation))
            return {"ok": True, "started": True, "alreadyRunning": False}

    monkeypatch.delenv("MARCH7TH_LAUNCHER_PRIVATE_SERVER", raising=False)
    monkeypatch.setattr("module.game.macos_launcher.LauncherBridgeClient", FakeClient)
    monkeypatch.setattr("module.game.macos_launcher.launcher_app_installed", lambda: True)
    assert ctrl._start_macos_game() is True
    assert start_calls == [(0, 0, False, True)]


def test_starrailcontroller_resize_delegates_exclusively_to_launcher(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    cfg = SimpleNamespace(
        game_path="/tmp/Star Rail Game/StarRail.exe",
        game_process_name="StarRail",
        game_title_name="崩坏：星穹铁道",
        game_launch_method="march7th_launcher",
        script_path="",
        get_value=lambda _k, d=None: d,
    )
    monkeypatch.setattr("module.automation.macos_window.get_screen_physical_resolution", lambda: (3024, 1964))
    ctrl = StarRailController(cfg, logger=MagicMock())
    fit_calls = []

    class FakeClient:
        def fit_window(self, width=1920, height=1080, timeout=30.0):
            fit_calls.append((width, height))
            return {"ok": True}

    monkeypatch.setattr("module.game.macos_launcher.LauncherBridgeClient", FakeClient)
    assert ctrl.resize_game_window(1920, 1080) is True
    assert fit_calls == [(1920, 1080)]


def test_finish_game_run_does_not_resize_live_macos_window(monkeypatch):
    from tasks import game

    monkeypatch.setattr(sys, "platform", "darwin")
    restore_calls = []
    monkeypatch.setattr(game, "restore_temporary_graphics", lambda final=True: restore_calls.append(final))
    monkeypatch.setattr(game.task_power_request, "release", lambda _log: None)

    class FailClient:
        def fit_window(self, *args, **kwargs):
            raise AssertionError("live window must not be resized on finish")

    monkeypatch.setattr("module.game.macos_launcher.LauncherBridgeClient", FailClient)
    game._finish_game_run()
    assert restore_calls == [True]
