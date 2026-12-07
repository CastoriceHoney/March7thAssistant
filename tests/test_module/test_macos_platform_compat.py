from pathlib import Path
from types import SimpleNamespace
import pytest

from module.automation import input_base
from module.content_visibility import Visibility
from module.gacha.fetch import _translate_wine_path
from module.settings_registry import SETTINGS
from utils.game_server import detect_server_for_game_path
from utils.macos_hotkeys import parse_macos_hotkey
from utils import system_power, windows_power


class _Cfg:
    def __init__(self, **values):
        self.values = values

    def __getattr__(self, name):
        if name == "values":
            raise AttributeError(name)
        return self.values.get(name)

    def get_value(self, key, default=None):
        return self.values.get(key, default)


def test_visibility_unlocks_local_and_hides_windows_only_on_darwin():
    vis = Visibility.read(_Cfg(control_backend="local"), platform="darwin")
    shown = {item.id for item in SETTINGS if vis.setting(item)}
    assert "game_path" in shown
    assert "game_launch_method" in shown
    assert "use_background_screenshot" in shown
    assert "local_control_mode" in shown
    assert "auto_set_resolution_enable" in shown
    assert "auto_set_game_path_enable" not in shown
    assert "background_mouse_protection" not in shown
    assert "update_via_launcher" not in shown
    assert "autostart_open_gui" not in shown
    assert "uacFreeCard" not in shown


def test_background_enabled_allows_darwin(monkeypatch, tmp_path):
    from module.config.config import Config
    monkeypatch.setattr(input_base, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(input_base, "get_control_backend", lambda cfg: "local")
    assert input_base.background_enabled(_Cfg()) is True
    assert input_base.background_enabled(_Cfg(local_control_mode="background")) is True
    assert input_base.background_enabled(_Cfg(local_control_mode="foreground")) is False

    monkeypatch.setattr("module.config.config.sys", SimpleNamespace(platform="darwin"))
    cfg = Config("./assets/config/version.txt", "./assets/config/config.example.yaml", str(tmp_path / "config.yaml"))
    assert cfg.get_value("local_control_mode") == "background"


def test_detect_server_for_game_path_reads_app_info(tmp_path):
    cn_dir = tmp_path / "cn"
    (cn_dir / "StarRail_Data").mkdir(parents=True)
    (cn_dir / "StarRail_Data" / "app.info").write_text("miHoYo\n崩坏：星穹铁道\n", encoding="utf-8")
    assert detect_server_for_game_path(str(cn_dir / "StarRail.exe")) == "cn"
    assert detect_server_for_game_path(str(cn_dir)) == "cn"

    os_dir = tmp_path / "global"
    (os_dir / "StarRail_Data").mkdir(parents=True)
    (os_dir / "StarRail_Data" / "app.info").write_text("Cognosphere\nStar Rail\n", encoding="utf-8")
    assert detect_server_for_game_path(str(os_dir / "StarRail.exe")) == "global"


def test_parse_macos_hotkey():
    assert parse_macos_hotkey("f8") == (100, frozenset())
    assert parse_macos_hotkey("f9") == (101, frozenset())
    assert parse_macos_hotkey("f10") == (109, frozenset())
    assert parse_macos_hotkey("ctrl+shift+f10") == (109, frozenset({"ctrl", "shift"}))
    assert parse_macos_hotkey("cmd+option+a") == (0, frozenset({"cmd", "alt"}))
    assert parse_macos_hotkey("") is None


def test_translate_wine_path(tmp_path):
    prefix = tmp_path / "wineprefix"
    (prefix / "drive_c").mkdir(parents=True)
    assert _translate_wine_path(r"Z:\Games\StarRail_Data\\", prefix) == Path("/Games/StarRail_Data")
    assert _translate_wine_path(r"C:\Program Files\StarRail_Data", prefix) == prefix / "drive_c" / "Program Files/StarRail_Data"


def test_macos_power_actions_and_caffeinate(monkeypatch):
    calls = []
    monkeypatch.setattr(system_power, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(system_power.subprocess, "run", lambda cmd, check=True: calls.append(cmd))
    assert system_power.execute_power_action("Sleep") is True
    assert system_power.execute_power_action("TurnOffDisplay") is True
    assert system_power.execute_power_action("Shutdown") is True
    assert calls[0] == ["pmset", "sleepnow"]
    assert calls[1] == ["pmset", "displaysleepnow"]
    assert calls[2][0] == "osascript"

    spawned = []
    class _FakeProc:
        def __init__(self, cmd):
            self.cmd = cmd
            self.terminated = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    def _fake_popen(cmd, **kwargs):
        proc = _FakeProc(cmd)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(windows_power, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(windows_power.subprocess, "Popen", _fake_popen)
    req = windows_power.WindowsSystemPowerRequest()
    logger = SimpleNamespace(debug=lambda msg: None, warning=lambda msg: None)
    req.acquire(logger)
    assert len(spawned) == 1 and spawned[0].cmd[:2] == ["caffeinate", "-i"]
    req.release(logger)
    assert spawned[0].terminated is True
