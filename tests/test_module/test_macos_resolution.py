import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from module.game import macos_resolution as mr


def _encode_pc_res_hex(width: int, height: int, fullscreen: bool = False) -> list[str]:
    payload = json.dumps({"width": width, "height": height, "isFullScreen": fullscreen}, separators=(",", ":")).encode("utf-8") + b"\x00"
    tokens = [f"{b:02x}" for b in payload]
    # Split cleanly on byte boundaries like real Wine user.reg continuation lines.
    return [
        f'"{mr.PC_RESOLUTION_KEY}"=hex:' + ",".join(tokens[:10]) + ",\\",
        "  " + ",".join(tokens[10:]),
    ]


def _make_user_reg(prefix_dir: Path, pc_size=(2560, 1600), sm_size=(2560, 1600), fullscreen=False) -> Path:
    prefix_dir.mkdir(parents=True, exist_ok=True)
    pc_lines = _encode_pc_res_hex(pc_size[0], pc_size[1], fullscreen=fullscreen)
    lines = [
        "WINE REGISTRY Version 2",
        ";; All keys relative to \\\\User\\\\S-1-5-21",
        "",
        r"[Software\\miHoYo\\\x5d29\x574f\xff1a\x661f\x7a79\x94c1\x9053] 1796649742",
        "#time=1dd864dfe04e618",
        '"AudioSettings_MasterVolume_h1622207037"=dword:00000004',
        *pc_lines,
        '"GraphicsSettings_Version_h3593268432"=dword:0000000a',
        f'"{mr.FULLSCREEN_MODE_KEY}"=dword:00000003',
        f'"{mr.SCREEN_HEIGHT_KEY}"=dword:{sm_size[1]:08x}',
        f'"{mr.SCREEN_NATIVE_KEY}"=dword:00000000',
        f'"{mr.SCREEN_WIDTH_KEY}"=dword:{sm_size[0]:08x}',
        "",
        r"[Software\\Wine\\Mac Driver] 1791879447",
        '"RetinaMode"="y"',
        "",
    ]
    user_reg = prefix_dir / "user.reg"
    user_reg.write_text("\n".join(lines), encoding="utf-8")
    return user_reg


def _make_game_dir(root: Path, company: str = "miHoYo", product: str = "崩坏：星穹铁道") -> Path:
    game_dir = root / "Star Rail Game"
    data_dir = game_dir / "StarRail_Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.info").write_text(f"{company}\n{product}\n", encoding="utf-8")
    exe = game_dir / "StarRail.exe"
    exe.write_bytes(b"")
    return exe


def test_decode_wine_section_header_handles_escaped_cjk():
    header = r"[Software\\miHoYo\\\x5d29\x574f\xff1a\x661f\x7a79\x94c1\x9053] 1796649742"
    assert mr.decode_wine_section_header(header) == r"Software\miHoYo\崩坏：星穹铁道"
    assert mr.decode_wine_section_header(r"[Software\\Cognosphere\\Star Rail] 123") == r"Software\Cognosphere\Star Rail"


def test_restore_restores_screenmanager_dirty_writeback(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    user_reg = _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    assert mr.begin_macos_resolution_override(
        str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup
    )
    assert backup.exists()

    # Simulate Unity saving 1920x1080 into Screenmanager on exit while PCResolution stays 2560x1600.
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(1920, 1080))
    monkeypatch.setattr(mr, "_is_starrail_running", lambda: False)
    monkeypatch.setattr(mr, "is_wineserver_running", lambda _p: False)

    assert mr.restore_macos_resolution(final=True, backup_file=backup) is True
    assert not backup.exists()
    after = mr.read_user_reg_resolution(user_reg, r"Software\miHoYo\崩坏：星穹铁道")
    assert mr.parse_pc_resolution(after[mr.PC_RESOLUTION_KEY]) == {"width": 2560, "height": 1600, "isFullScreen": False}
    assert mr.parse_dword_value(after[mr.SCREEN_WIDTH_KEY]) == 2560
    assert mr.parse_dword_value(after[mr.SCREEN_HEIGHT_KEY]) == 1600
    assert '"AudioSettings_MasterVolume_h1622207037"=dword:00000004' in user_reg.read_text(encoding="utf-8")


def test_restore_restores_both_pc_resolution_and_screenmanager_when_overwritten_to_target(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    user_reg = _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    assert mr.begin_macos_resolution_override(
        str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup
    )
    # Simulate both PCResolution and Screenmanager overwritten to the 1920x1080 automation target.
    _make_user_reg(prefix, pc_size=(1920, 1080), sm_size=(1920, 1080))
    monkeypatch.setattr(mr, "_is_starrail_running", lambda: False)
    monkeypatch.setattr(mr, "is_wineserver_running", lambda _p: False)

    assert mr.restore_macos_resolution(final=True, backup_file=backup) is True
    after = mr.read_user_reg_resolution(user_reg, r"Software\miHoYo\崩坏：星穹铁道")
    assert mr.parse_pc_resolution(after[mr.PC_RESOLUTION_KEY]) == {"width": 2560, "height": 1600, "isFullScreen": False}
    assert mr.parse_dword_value(after[mr.SCREEN_WIDTH_KEY]) == 2560
    assert mr.parse_dword_value(after[mr.SCREEN_HEIGHT_KEY]) == 1600


def test_restore_preserves_intentional_user_in_game_change(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    user_reg = _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    assert mr.begin_macos_resolution_override(
        str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup
    )
    # Simulate user switching in-game to 2048x1280 while Screenmanager still had stale 1920x1080.
    _make_user_reg(prefix, pc_size=(2048, 1280), sm_size=(1920, 1080))
    monkeypatch.setattr(mr, "_is_starrail_running", lambda: False)
    monkeypatch.setattr(mr, "is_wineserver_running", lambda _p: False)

    assert mr.restore_macos_resolution(final=True, backup_file=backup) is True
    after = mr.read_user_reg_resolution(user_reg, r"Software\miHoYo\崩坏：星穹铁道")
    assert mr.parse_pc_resolution(after[mr.PC_RESOLUTION_KEY]) == {"width": 2048, "height": 1280, "isFullScreen": False}
    assert mr.parse_dword_value(after[mr.SCREEN_WIDTH_KEY]) == 2048
    assert mr.parse_dword_value(after[mr.SCREEN_HEIGHT_KEY]) == 1280


def test_second_begin_never_overwrites_original_backup_values(tmp_path):
    prefix = tmp_path / "wineprefix"
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    assert mr.begin_macos_resolution_override(
        str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup
    )
    _make_user_reg(prefix, pc_size=(1920, 1080), sm_size=(1920, 1080))
    assert mr.begin_macos_resolution_override(
        str(exe), (1920, 1080), (1920, 1080), active_context=ctx, backup_file=backup
    )
    saved = json.loads(backup.read_text(encoding="utf-8"))
    assert saved["originalWindowWidth"] == 2560
    assert saved["originalWindowHeight"] == 1600
    assert mr.parse_pc_resolution(saved["values"][mr.PC_RESOLUTION_KEY]) == {
        "width": 2560,
        "height": 1600,
        "isFullScreen": False,
    }


def test_restore_resizes_live_window_back_and_keeps_backup_while_game_runs(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    mr.begin_macos_resolution_override(str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup)
    monkeypatch.setattr(mr, "_is_starrail_running", lambda: True)
    monkeypatch.setattr(mr, "_get_live_window_size", lambda: (1920, 1080))
    fit_calls = []
    monkeypatch.setattr(mr, "_fit_live_window", lambda w, h, allow_launcher_fallback=True: fit_calls.append((w, h)) or True)

    assert mr.restore_macos_resolution(final=True, backup_file=backup) is True
    assert fit_calls == [(2560, 1600)]
    assert backup.exists()


def test_restore_skips_live_resize_if_user_already_changed_window_size(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    mr.begin_macos_resolution_override(str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup)
    monkeypatch.setattr(mr, "_is_starrail_running", lambda: True)
    monkeypatch.setattr(mr, "_get_live_window_size", lambda: (2048, 1280))
    fit_calls = []
    monkeypatch.setattr(mr, "_fit_live_window", lambda w, h, allow_launcher_fallback=True: fit_calls.append((w, h)) or True)

    assert mr.restore_macos_resolution(final=True, backup_file=backup) is True
    assert fit_calls == []


def test_restore_waits_and_keeps_backup_if_wineserver_still_running(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    mr.begin_macos_resolution_override(str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup)
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(1920, 1080))
    monkeypatch.setattr(mr, "_is_starrail_running", lambda: False)
    monkeypatch.setattr(mr, "is_wineserver_running", lambda _p: True)

    assert mr.restore_macos_resolution(final=True, wait_wineserver=0.0, backup_file=backup) is False
    assert backup.exists()


def test_starrailcontroller_resize_records_macos_resolution_backup(monkeypatch):
    import sys
    from tasks.game.starrailcontroller import StarRailController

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
    monkeypatch.setattr(ctrl, "get_resolution", lambda: (2560, 1600))
    recorded = []
    monkeypatch.setattr(
        "module.game.macos_resolution.begin_macos_resolution_override",
        lambda game_path, orig, target, logger=None, active_context=None: recorded.append((game_path, orig, target)) or True,
    )
    monkeypatch.setattr(
        "module.game.macos_launcher.read_active_hsr_context",
        lambda: {"bridgePort": 55555, "bridgeToken": "tok"},
    )
    req_calls = []

    class FakeConn:
        def configure(self, port, token):
            pass

        def request(self, op, timeout=5.0, **kwargs):
            req_calls.append((op, kwargs))
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr("module.automation.macos_background_input._WineBridgeConnection", FakeConn)
    assert ctrl.resize_game_window(1920, 1080) is True
    assert recorded == [("/tmp/Star Rail Game/StarRail.exe", (2560, 1600), (1920, 1080))]
    assert req_calls == [("fit_window", {"width": 1920, "height": 1080})]


def test_start_macos_game_defaults_to_official_without_overwriting_resolution(monkeypatch, tmp_path):
    from module.game.local import LocalGameController

    exe = tmp_path / "StarRail.exe"
    exe.write_bytes(b"")
    cfg = SimpleNamespace(
        game_path=str(exe),
        game_process_name="StarRail",
        game_title_name="崩坏：星穹铁道",
        game_launch_method="march7th_launcher",
        script_path="",
        get_value=lambda _k, d=None: d,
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
        "width": 0,
        "height": 0,
        "automation": True,
    }]


def test_restore_ignores_live_window_owned_by_another_process(tmp_path, monkeypatch):
    import os

    prefix = tmp_path / "wineprefix"
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    mr.begin_macos_resolution_override(str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup)
    record = json.loads(backup.read_text(encoding="utf-8"))
    record["ownerPid"] = os.getpid() + 99999
    backup.write_text(json.dumps(record), encoding="utf-8")

    monkeypatch.setattr(mr, "_is_starrail_running", lambda: True)
    monkeypatch.setattr(mr, "_get_live_window_size", lambda: (1920, 1080))
    fit_calls = []
    monkeypatch.setattr(mr, "_fit_live_window", lambda w, h, allow_launcher_fallback=True: fit_calls.append((w, h)) or True)

    assert mr.restore_macos_resolution(final=True, backup_file=backup) is False
    assert fit_calls == []


def test_explicit_backup_file_and_atexit_do_not_touch_other_process_override(tmp_path, monkeypatch):
    prefix = tmp_path / "wineprefix"
    _make_user_reg(prefix, pc_size=(2560, 1600), sm_size=(2560, 1600))
    exe = _make_game_dir(tmp_path)
    backup = tmp_path / "backup.json"
    ctx = {"winePrefix": str(prefix), "gameDirectory": str(exe.parent)}

    monkeypatch.setattr(mr, "_active_backup_path", None)
    assert mr.begin_macos_resolution_override(str(exe), (2560, 1600), (1920, 1080), active_context=ctx, backup_file=backup)
    assert mr._active_backup_path is None

    called = []
    monkeypatch.setattr(mr, "restore_macos_resolution", lambda **kwargs: called.append(kwargs) or True)
    mr._atexit_restore_macos_resolution()
    assert called == []


def test_pytest_isolates_macos_resolution_backup_env():
    import os

    env_path = os.environ.get("MARCH7TH_MACOS_RESOLUTION_BACKUP", "")
    assert env_path
    assert ".march7th-launcher" not in env_path

