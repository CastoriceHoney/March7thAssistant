import atexit
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Optional

from module.game.macos_launcher import (
    LauncherBridgeClient,
    launcher_data_dir,
    read_active_hsr_context,
)


PC_RESOLUTION_KEY = "GraphicsSettings_PCResolution_h431323223"
FULLSCREEN_MODE_KEY = "Screenmanager Fullscreen mode_h3630240806"
SCREEN_WIDTH_KEY = "Screenmanager Resolution Width_h182942802"
SCREEN_HEIGHT_KEY = "Screenmanager Resolution Height_h2627697771"
SCREEN_NATIVE_KEY = "Screenmanager Resolution Use Native_h1405027254"

TRACKED_RESOLUTION_KEYS = (
    PC_RESOLUTION_KEY,
    FULLSCREEN_MODE_KEY,
    SCREEN_WIDTH_KEY,
    SCREEN_HEIGHT_KEY,
    SCREEN_NATIVE_KEY,
)

_WINE_UNICODE_RE = re.compile(r"\\x([0-9a-fA-F]{4})")
_WINDOW_SIZE_TOLERANCE = 2
_lock = threading.RLock()
_active_backup_path: Optional[Path] = None


def backup_path() -> Path:
    override = os.environ.get("MARCH7TH_MACOS_RESOLUTION_BACKUP", "").strip()
    if override:
        return Path(override).expanduser()
    launcher_dir = launcher_data_dir()
    if launcher_dir.exists():
        return launcher_dir / "runtime" / "hsr-automation-resolution-backup.json"
    return Path.home() / "Library" / "Application Support" / "March7thAssistant" / "macos-resolution-backup.json"


def _backup_exists(path: Path) -> bool:
    try:
        path.stat()
        return True
    except FileNotFoundError:
        return False


@contextmanager
def _file_lock(path: Path, *, blocking: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.with_suffix(".lock")
    with lock_file.open("a+b") as stream:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(stream.fileno(), flags)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _atomic_write_text(path: Path, text: str, *, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def normalize_settings_key(settings_key: str) -> str:
    key = (settings_key or "").strip().replace("/", "\\")
    for prefix in ("HKEY_CURRENT_USER\\", "HKCU\\"):
        if key.upper().startswith(prefix):
            key = key[len(prefix):]
            break
    return key.strip("\\")


def decode_wine_reg_string(text: str) -> str:
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\\" and idx + 1 < length:
            nxt = text[idx + 1]
            if nxt == "x" and idx + 6 <= length:
                hex_part = text[idx + 2:idx + 6]
                if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    out.append(chr(int(hex_part, 16)))
                    idx += 6
                    continue
            if nxt in ("\\", '"'):
                out.append(nxt)
                idx += 2
                continue
        out.append(ch)
        idx += 1
    return "".join(out)


def decode_wine_section_header(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    end = stripped.rfind("]")
    if end <= 1:
        return None
    return normalize_settings_key(decode_wine_reg_string(stripped[1:end]))


def _parse_entry_name(line: str) -> Optional[str]:
    if not line.startswith('"'):
        return None
    idx = 1
    length = len(line)
    while idx < length:
        ch = line[idx]
        if ch == "\\" and idx + 1 < length:
            idx += 2
            continue
        if ch == '"':
            if idx + 1 < length and line[idx + 1] == "=":
                return decode_wine_reg_string(line[1:idx])
            return None
        idx += 1
    return None


def _find_section_bounds(lines: list[str], settings_key: str) -> Optional[tuple[int, int]]:
    target = normalize_settings_key(settings_key).lower()
    if not target:
        return None
    start = None
    for idx, line in enumerate(lines):
        header = decode_wine_section_header(line)
        if header is None:
            continue
        if start is not None:
            return (start, idx)
        if header.lower() == target:
            start = idx
    if start is not None:
        return (start, len(lines))
    return None


def _parse_section_entries(lines: list[str], start: int, end: int) -> dict[str, tuple[int, int, list[str]]]:
    entries: dict[str, tuple[int, int, list[str]]] = {}
    idx = start + 1
    while idx < end:
        name = _parse_entry_name(lines[idx])
        if name is None:
            idx += 1
            continue
        entry_start = idx
        raw = [lines[idx]]
        while lines[idx].endswith("\\") and idx + 1 < end:
            idx += 1
            raw.append(lines[idx])
        idx += 1
        entries[name] = (entry_start, idx, raw)
    return entries


def read_user_reg_resolution(user_reg: Path, settings_key: str) -> Optional[dict[str, dict[str, Any]]]:
    if not user_reg.is_file():
        return None
    lines = user_reg.read_text(encoding="utf-8", errors="replace").splitlines()
    bounds = _find_section_bounds(lines, settings_key)
    if bounds is None:
        return None
    entries = _parse_section_entries(lines, bounds[0], bounds[1])
    snapshot: dict[str, dict[str, Any]] = {}
    for key_name in TRACKED_RESOLUTION_KEYS:
        found = entries.get(key_name)
        if found is None:
            snapshot[key_name] = {"present": False, "rawLines": []}
        else:
            snapshot[key_name] = {"present": True, "rawLines": list(found[2])}
    return snapshot


def _entry_rhs(entry: Optional[dict[str, Any]]) -> Optional[str]:
    if not entry or not entry.get("present"):
        return None
    raw_lines = entry.get("rawLines") or []
    if not raw_lines:
        return None
    joined = ""
    for line in raw_lines:
        part = line.strip()
        if joined:
            joined += part
        else:
            joined = line
        if joined.endswith("\\"):
            joined = joined[:-1]
    name = _parse_entry_name(raw_lines[0])
    if name is None:
        return None
    eq_idx = joined.find('"=')
    if eq_idx < 0:
        return None
    return joined[eq_idx + 2:].strip()


def parse_pc_resolution(entry: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    rhs = _entry_rhs(entry)
    if not rhs or not rhs.lower().startswith("hex:"):
        return None
    hex_body = rhs[4:].replace(",", " ").split()
    try:
        raw_bytes = bytes(int(tok, 16) for tok in hex_body)
        data = json.loads(raw_bytes.rstrip(b"\x00").decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    width = data.get("width")
    height = data.get("height")
    is_full = data.get("isFullScreen")
    if isinstance(width, int) and isinstance(height, int) and isinstance(is_full, bool) and width > 0 and height > 0:
        return {"width": width, "height": height, "isFullScreen": is_full}
    return None


def parse_dword_value(entry: Optional[dict[str, Any]]) -> Optional[int]:
    rhs = _entry_rhs(entry)
    if not rhs or not rhs.lower().startswith("dword:"):
        return None
    try:
        return int(rhs[6:].strip(), 16)
    except ValueError:
        return None


def _format_dword_entry(key_name: str, value: int) -> dict[str, Any]:
    return {"present": True, "rawLines": [f'"{key_name}"=dword:{int(value) & 0xFFFFFFFF:08x}']}


def compute_restore_updates(
    backup_values: dict[str, dict[str, Any]],
    current_values: dict[str, dict[str, Any]],
    *,
    target_width: int = 0,
    target_height: int = 0,
) -> dict[str, dict[str, Any]]:
    orig_pc = parse_pc_resolution(backup_values.get(PC_RESOLUTION_KEY))
    cur_pc = parse_pc_resolution(current_values.get(PC_RESOLUTION_KEY))
    target_pc = (
        {"width": int(target_width), "height": int(target_height), "isFullScreen": False}
        if target_width > 0 and target_height > 0
        else None
    )
    # Restore all tracked keys unless the user picked a new resolution in-game.
    if cur_pc == orig_pc or (target_pc is not None and cur_pc == target_pc):
        return {k: backup_values[k] for k in TRACKED_RESOLUTION_KEYS if k in backup_values}
    if cur_pc is None:
        return {}
    # User changed in-game PCResolution; only fix Screenmanager if it is stuck on our automation size.
    cur_w = parse_dword_value(current_values.get(SCREEN_WIDTH_KEY))
    cur_h = parse_dword_value(current_values.get(SCREEN_HEIGHT_KEY))
    if (
        target_width > 0
        and target_height > 0
        and cur_w == int(target_width)
        and cur_h == int(target_height)
        and (cur_pc["width"], cur_pc["height"]) != (int(target_width), int(target_height))
    ):
        return {
            SCREEN_WIDTH_KEY: _format_dword_entry(SCREEN_WIDTH_KEY, cur_pc["width"]),
            SCREEN_HEIGHT_KEY: _format_dword_entry(SCREEN_HEIGHT_KEY, cur_pc["height"]),
        }
    return {}


def patch_user_reg_section(user_reg: Path, settings_key: str, updates: dict[str, dict[str, Any]]) -> bool:
    if not updates or not user_reg.is_file():
        return False
    original_text = user_reg.read_text(encoding="utf-8", errors="replace")
    has_trailing_nl = original_text.endswith("\n")
    lines = original_text.splitlines()
    bounds = _find_section_bounds(lines, settings_key)
    if bounds is None:
        return False
    sec_start, sec_end = bounds
    entries = _parse_section_entries(lines, sec_start, sec_end)

    skip_ranges: dict[int, tuple[int, list[str]]] = {}
    handled: set[str] = set()
    for key_name, desired in updates.items():
        found = entries.get(key_name)
        if found is None:
            continue
        entry_start, entry_end, _ = found
        replacement = list(desired.get("rawLines") or []) if desired.get("present") else []
        skip_ranges[entry_start] = (entry_end, replacement)
        handled.add(key_name)

    missing_additions: list[str] = []
    for key_name in TRACKED_RESOLUTION_KEYS:
        if key_name in updates and key_name not in handled:
            desired = updates[key_name]
            if desired.get("present") and desired.get("rawLines"):
                missing_additions.extend(desired["rawLines"])

    new_section: list[str] = []
    idx = sec_start
    while idx < sec_end:
        if idx in skip_ranges:
            entry_end, replacement = skip_ranges[idx]
            new_section.extend(replacement)
            idx = entry_end
        else:
            new_section.append(lines[idx])
            idx += 1

    if missing_additions:
        insert_at = len(new_section)
        while insert_at > 1 and new_section[insert_at - 1] == "":
            insert_at -= 1
        new_section[insert_at:insert_at] = missing_additions

    new_lines = lines[:sec_start] + new_section + lines[sec_end:]
    new_text = "\n".join(new_lines) + ("\n" if has_trailing_nl else "")
    if new_text == original_text:
        return False
    try:
        mode = os.stat(user_reg).st_mode & 0o777
    except OSError:
        mode = 0o644
    _atomic_write_text(user_reg, new_text, mode=mode)
    return True


def resolve_settings_key(game_path: str = "", active_context: Optional[dict[str, Any]] = None) -> Optional[str]:
    ctx = active_context if active_context is not None else (read_active_hsr_context() or {})
    candidates: list[Path] = []
    game_dir = str(ctx.get("gameDirectory") or "").strip()
    if game_dir:
        candidates.append(Path(game_dir))
    if game_path:
        p = Path(game_path)
        candidates.append(p if p.is_dir() else p.parent)
    for directory in candidates:
        app_info = directory / "StarRail_Data" / "app.info"
        try:
            lines = [ln.strip() for ln in app_info.read_text(encoding="utf-8-sig").strip().splitlines() if ln.strip()]
            if len(lines) >= 2 and "\\" not in (lines[0] + lines[1]):
                return f"Software\\{lines[0]}\\{lines[1]}"
        except (OSError, UnicodeError):
            continue
    return None


def resolve_prefix_and_settings_key(
    game_path: str = "",
    active_context: Optional[dict[str, Any]] = None,
) -> tuple[Optional[Path], Optional[str]]:
    ctx = active_context if active_context is not None else (read_active_hsr_context() or {})
    prefix_str = str(ctx.get("winePrefix") or "").strip()
    prefix_dir: Optional[Path] = Path(prefix_str) if prefix_str else None
    if prefix_dir is None or not (prefix_dir / "user.reg").is_file():
        default_prefix = launcher_data_dir() / "mac-runtime" / "wineprefix"
        if (default_prefix / "user.reg").is_file():
            prefix_dir = default_prefix
    if prefix_dir is None or not (prefix_dir / "user.reg").is_file():
        return (None, None)

    settings_key = resolve_settings_key(game_path, active_context=ctx)
    if settings_key is None:
        user_reg = prefix_dir / "user.reg"
        cn_key = "Software\\miHoYo\\崩坏：星穹铁道"
        os_key = "Software\\Cognosphere\\Star Rail"
        has_cn = read_user_reg_resolution(user_reg, cn_key) is not None
        has_os = read_user_reg_resolution(user_reg, os_key) is not None
        if has_cn and not has_os:
            settings_key = cn_key
        elif has_os and not has_cn:
            settings_key = os_key
    return (prefix_dir, settings_key)


def is_wineserver_running(prefix_dir: Path) -> bool:
    try:
        st = os.stat(prefix_dir)
    except OSError:
        return False
    server_dir = Path(f"/tmp/.wine-{os.getuid()}/server-{st.st_dev:x}-{st.st_ino:x}")
    if (server_dir / "socket").exists():
        return True
    lock_file = server_dir / "lock"
    if not lock_file.exists():
        return False
    try:
        fd = os.open(str(lock_file), os.O_RDONLY)
    except OSError:
        return False
    try:
        # macOS struct flock layout: l_start(q), l_len(q), l_pid(i), l_type(h), l_whence(h).
        flock_in = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        flock_out = fcntl.fcntl(fd, fcntl.F_GETLK, flock_in)
        _, _, _, lock_type, _ = struct.unpack("qqihh", flock_out)
        return lock_type != fcntl.F_UNLCK
    except OSError:
        return False
    finally:
        os.close(fd)


def wait_wineserver_exit(prefix_dir: Path, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while is_wineserver_running(prefix_dir):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.15)
    return True


def _is_starrail_running() -> bool:
    from module.automation.macos_window import is_game_process_running
    return is_game_process_running("StarRail")


def _get_live_window_size() -> Optional[tuple[int, int]]:
    from module.automation.macos_window import find_window
    win = find_window("崩坏：星穹铁道") or find_window("Honkai: Star Rail")
    if win is None or win.real_width <= 0 or win.real_height <= 0:
        return None
    return (int(win.real_width), int(win.real_height))


def _fit_live_window(width: int, height: int, *, allow_launcher_fallback: bool = True) -> bool:
    ctx = read_active_hsr_context() or {}
    port = int(ctx.get("bridgePort") or 0)
    token = str(ctx.get("bridgeToken") or "")
    if port > 0 and token:
        from module.automation.macos_background_input import _WineBridgeConnection
        conn = _WineBridgeConnection()
        conn.configure(port, token)
        try:
            conn.request("fit_window", timeout=2.0 if not allow_launcher_fallback else 5.0, width=int(width), height=int(height))
            return True
        except Exception:
            pass
        finally:
            conn.close()
    if not allow_launcher_fallback:
        return False
    try:
        LauncherBridgeClient().fit_window(int(width), int(height), timeout=15.0)
        return True
    except Exception:
        return False


def _read_backup_record(path: Path) -> Optional[dict[str, Any]]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(record, dict) or record.get("schema") != 1:
        return None
    return record


def _sizes_near(a: tuple[int, int], b: tuple[int, int], tol: int = _WINDOW_SIZE_TOLERANCE) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def begin_macos_resolution_override(
    game_path: str,
    original_window_size: Optional[tuple[int, int]],
    target_size: tuple[int, int],
    *,
    logger=None,
    active_context: Optional[dict[str, Any]] = None,
    backup_file: Optional[Path] = None,
) -> bool:
    global _active_backup_path
    if sys.platform != "darwin" and backup_file is None:
        return False
    target_w, target_h = int(target_size[0]), int(target_size[1])
    if target_w <= 0 or target_h <= 0:
        return False
    orig_w, orig_h = (int(original_window_size[0]), int(original_window_size[1])) if original_window_size else (0, 0)
    path = backup_file if backup_file is not None else backup_path()
    prefix_dir, settings_key = resolve_prefix_and_settings_key(game_path, active_context=active_context)
    values: dict[str, dict[str, Any]] = {}
    if prefix_dir is not None and settings_key:
        snap = read_user_reg_resolution(prefix_dir / "user.reg", settings_key)
        if snap is not None:
            values = snap

    with _lock:
        try:
            with _file_lock(path):
                existing = _read_backup_record(path) if _backup_exists(path) else None
                if existing is not None:
                    # Keep the first captured original registry values intact across retries or launcher handoffs.
                    same_target = (
                        (not prefix_dir or existing.get("prefixDir") == str(prefix_dir))
                        and (not settings_key or existing.get("settingsKey") == settings_key)
                    )
                    if same_target:
                        if not existing.get("values") and values:
                            existing["values"] = values
                        if orig_w > 0 and orig_h > 0 and not existing.get("originalWindowWidth"):
                            existing["originalWindowWidth"] = orig_w
                            existing["originalWindowHeight"] = orig_h
                        existing["targetWidth"] = target_w
                        existing["targetHeight"] = target_h
                        existing["ownerPid"] = os.getpid()
                        _atomic_write_text(path, json.dumps(existing, ensure_ascii=False, indent=2), mode=0o600)
                        if backup_file is None:
                            _active_backup_path = path
                        return True
                record = {
                    "schema": 1,
                    "prefixDir": str(prefix_dir) if prefix_dir is not None else "",
                    "settingsKey": settings_key or "",
                    "targetWidth": target_w,
                    "targetHeight": target_h,
                    "originalWindowWidth": orig_w,
                    "originalWindowHeight": orig_h,
                    "ownerPid": os.getpid(),
                    "values": values,
                }
                _atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2), mode=0o600)
                if backup_file is None:
                    _active_backup_path = path
                return True
        except Exception as exc:
            if logger is not None:
                logger.warning(f"保存 macOS 分辨率备份失败：{exc}")
            return False


def restore_macos_resolution(
    final: bool = True,
    *,
    blocking: bool = True,
    logger=None,
    wait_wineserver: float = 5.0,
    backup_file: Optional[Path] = None,
) -> bool:
    global _active_backup_path
    if sys.platform != "darwin" and backup_file is None:
        return True
    if not _lock.acquire(blocking=blocking):
        return False
    try:
        path = backup_file if backup_file is not None else (_active_backup_path or backup_path())
        if not _backup_exists(path):
            if final and backup_file is None:
                _active_backup_path = None
            return True
        try:
            with _file_lock(path, blocking=blocking):
                record = _read_backup_record(path)
                if record is None:
                    return False
                target_w = int(record.get("targetWidth") or 0)
                target_h = int(record.get("targetHeight") or 0)
                orig_w = int(record.get("originalWindowWidth") or 0)
                orig_h = int(record.get("originalWindowHeight") or 0)
                prefix_str = str(record.get("prefixDir") or "").strip()
                settings_key = str(record.get("settingsKey") or "").strip()
                backup_values = record.get("values") if isinstance(record.get("values"), dict) else {}

                if _is_starrail_running():
                    owner_pid = int(record.get("ownerPid") or 0)
                    owned_by_self = (
                        (backup_file is None and _active_backup_path == path)
                        or (owner_pid > 0 and owner_pid == os.getpid())
                    )
                    if not owned_by_self:
                        return False
                    resized_or_noop = True
                    if orig_w > 0 and orig_h > 0 and (orig_w, orig_h) != (target_w, target_h):
                        live_size = _get_live_window_size()
                        if live_size is not None and target_w > 0 and target_h > 0 and _sizes_near(live_size, (target_w, target_h)):
                            resized_or_noop = _fit_live_window(orig_w, orig_h, allow_launcher_fallback=blocking)
                            if resized_or_noop and logger is not None:
                                logger.info(f"已将 macOS 游戏窗口恢复为原始分辨率：{orig_w}x{orig_h}")
                    if final and resized_or_noop:
                        if owner_pid == os.getpid():
                            record["ownerPid"] = 0
                            _atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2), mode=0o600)
                        if backup_file is None:
                            _active_backup_path = None
                    return resized_or_noop

                if prefix_str and settings_key and backup_values:
                    prefix_dir = Path(prefix_str)
                    if is_wineserver_running(prefix_dir):
                        if not blocking or wait_wineserver <= 0 or not wait_wineserver_exit(prefix_dir, timeout=wait_wineserver):
                            if final and backup_file is None:
                                _active_backup_path = None
                            return False
                    user_reg = prefix_dir / "user.reg"
                    current_values = read_user_reg_resolution(user_reg, settings_key)
                    if current_values is not None:
                        updates = compute_restore_updates(
                            backup_values,
                            current_values,
                            target_width=target_w,
                            target_height=target_h,
                        )
                        if updates and patch_user_reg_section(user_reg, settings_key, updates):
                            if logger is not None:
                                logger.info("已恢复 macOS Wine 注册表中的原始游戏分辨率设置")

                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                if final and backup_file is None:
                    _active_backup_path = None
                return True
        except Exception as exc:
            if logger is not None:
                logger.warning(f"恢复 macOS 分辨率设置失败，备份已保留：{exc}")
            return False
    finally:
        _lock.release()


def recover_macos_resolution(logger=None, *, backup_file: Optional[Path] = None) -> bool:
    if sys.platform != "darwin" and backup_file is None:
        return True
    path = backup_file if backup_file is not None else backup_path()
    if not _backup_exists(path):
        return True
    if _is_starrail_running():
        return False
    return restore_macos_resolution(final=True, logger=logger, wait_wineserver=0.0, backup_file=path)


def _atexit_restore_macos_resolution() -> None:
    if _active_backup_path is None:
        return
    restore_macos_resolution(final=True)


atexit.register(_atexit_restore_macos_resolution)
