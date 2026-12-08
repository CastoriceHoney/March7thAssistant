import os
from types import SimpleNamespace

from PIL import Image
import pytest

from module.automation import macos_window as mw


def _write_shm_file(path, *, pid=1234, window_id=42, flags=mw.SHM_FLAG_VISIBLE, meta_seq=2,
                    content=(100.0, 50.0, 960.0, 540.0), backing_scale=2.0):
    payload = mw.AUTOMATION_SHM_STRUCT.pack(
        mw.AUTOMATION_SHM_MAGIC,
        mw.AUTOMATION_SHM_VERSION,
        pid,
        window_id,
        flags,
        meta_seq,
        content[0],
        content[1],
        content[2],
        content[3],
        backing_scale,
        0,
        0,
        0,
        0.0,
        0.0,
        b"\x00" * 32,
    )
    path.write_bytes(payload)


def test_shm_struct_size_is_128_bytes():
    assert mw.AUTOMATION_SHM_SIZE == 128


def test_shm_read_and_virtual_cursor_write_clear(tmp_path):
    shm_path = tmp_path / "automation.shm"
    _write_shm_file(shm_path, pid=os.getpid(), window_id=99, meta_seq=3, content=(120.0, 60.0, 960.0, 540.0), backing_scale=2.0)

    with mw.AutomationSHM(shm_path, writable=True) as shm:
        state = shm.read_state()
        assert state is not None
        assert state["pid"] == os.getpid()
        assert state["window_id"] == 99
        assert (state["content_x"], state["content_y"], state["content_w"], state["content_h"]) == (120.0, 60.0, 960.0, 540.0)
        assert state["backing_scale"] == 2.0
        assert state["cursor_active"] == 0

        assert shm.write_virtual_cursor(300.5, 220.25, ttl_ns=2_000_000_000, suppress_bg=True) is True
        updated = shm.read_state()
        assert updated is not None
        assert updated["cursor_active"] == 1
        assert updated["suppress_bg_mouse"] == 1
        assert updated["cursor_x"] == pytest.approx(300.5)
        assert updated["cursor_y"] == pytest.approx(220.25)
        assert updated["cursor_expire_ns"] > 0

        assert shm.clear_virtual_cursor(suppress_bg=False) is True
        cleared = shm.read_state()
        assert cleared is not None
        assert cleared["cursor_active"] == 0
        assert cleared["suppress_bg_mouse"] == 0


def test_shm_rejects_bad_magic(tmp_path):
    shm_path = tmp_path / "bad.shm"
    shm_path.write_bytes(b"\x00" * mw.AUTOMATION_SHM_SIZE)
    with mw.AutomationSHM(shm_path, writable=False) as shm:
        assert shm.read_state() is None


def test_client_to_screen_point_retina_and_non_retina():
    retina_win = mw.MacWindow(
        window_id=1, pid=1, title="Star Rail",
        content_x=100.0, content_y=50.0, content_w=960.0, content_h=540.0,
        backing_scale=2.0, real_width=1920, real_height=1080,
    )
    assert mw.client_to_screen_point(retina_win, 960, 540) == pytest.approx((580.0, 320.0))

    std_win = mw.MacWindow(
        window_id=2, pid=1, title="Star Rail",
        content_x=10.0, content_y=20.0, content_w=1920.0, content_h=1080.0,
        backing_scale=1.0, real_width=1920, real_height=1080,
    )
    assert mw.client_to_screen_point(std_win, 960, 540) == pytest.approx((970.0, 560.0))


def test_crop_client_area_removes_macos_titlebar():
    full_img = Image.new("RGB", (1920, 1136), (10, 20, 30))
    win = mw.MacWindow(
        window_id=1, pid=1, title="Star Rail",
        content_x=100.0, content_y=78.0, content_w=960.0, content_h=540.0,
        backing_scale=2.0, real_width=1920, real_height=1080,
    )
    cropped = mw._crop_client_area(full_img, win, (100.0, 50.0, 960.0, 568.0))
    assert cropped.size == (1920, 1080)


def test_crop_client_area_handles_mission_control_warped_frame_bounds():
    full_img = Image.new("RGB", (1920, 1144), (10, 20, 30))
    win = mw.MacWindow(
        window_id=1, pid=1, title="Star Rail",
        content_x=116.0, content_y=62.0, content_w=960.0, content_h=540.0,
        backing_scale=2.0, real_width=1920, real_height=1080,
    )
    cropped = mw._crop_client_area(full_img, win, (600.0, 310.0, 417.0, 248.5))
    assert cropped.size == (1920, 1080)


def test_is_game_process_running_ignores_automation_bridge(monkeypatch):
    procs = [
        SimpleNamespace(info={"name": "wine64-preloader", "cmdline": ["wine64", "march7th-injector.exe", "automation-bridge", "--exe", "StarRail.exe"]}),
        SimpleNamespace(info={"name": "Python", "cmdline": ["python", "main.py"]}),
    ]
    monkeypatch.setattr(mw.psutil, "process_iter", lambda attrs=None: procs)
    assert mw.is_game_process_running("StarRail.exe") is False

    procs.append(SimpleNamespace(info={"name": "wine64-preloader", "cmdline": ["Z:\\Games\\StarRail.exe"]}))
    assert mw.is_game_process_running("StarRail.exe") is True
    assert mw.is_game_process_running("StarRail") is True


def test_find_window_from_shm(monkeypatch, tmp_path):
    shm_path = tmp_path / "active.shm"
    _write_shm_file(shm_path, pid=os.getpid(), window_id=777, content=(50.0, 80.0, 960.0, 540.0), backing_scale=2.0)
    monkeypatch.setattr(mw, "read_active_hsr_context", lambda: {"shmPath": str(shm_path), "retinaMode": True})
    monkeypatch.setattr(mw, "_query_cg_window_info", lambda wid: {
        "kCGWindowName": "崩坏：星穹铁道",
        "kCGWindowBounds": {"X": 50.0, "Y": 52.0, "Width": 960.0, "Height": 568.0},
    })
    win = mw.find_window_from_shm("崩坏：星穹铁道")
    assert win is not None
    assert win.window_id == 777
    assert (win.real_width, win.real_height) == (1920, 1080)
    assert win.visible is True and win.miniaturized is False
