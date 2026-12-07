import json
from math import ceil
import os
import socket
import threading
import time
from typing import Any, Optional

from .background_input import (
    GameWindowLost,
    InputInterrupted,
    WINDOW_WAIT_SECONDS,
    _WINDOW_TEXT,
    _duration,
    _input_wait_limit,
    _vk,
)
from .input_base import InputBase, begin_input_dispatch, input_deadline_reached
from .macos_window import (
    AutomationSHM,
    MacWindow,
    SHM_FLAG_MINIATURIZED,
    SHM_FLAG_VISIBLE,
    find_window,
    is_game_process_running,
)
from .windows_input import WINDOW_EMPTY, WINDOW_EXITED, WINDOW_HIDDEN, WINDOW_MINIMIZED, WINDOW_MISSING
from module.game.macos_launcher import LauncherBridgeClient, read_active_hsr_context
from utils.pause import pause_ctl


_DEFAULT_VIRTUAL_CURSOR_TTL_NS = 3_000_000_000
_PARK_VIRTUAL_CURSOR_TTL_NS = 15_000_000_000


class _BridgeTransportError(RuntimeError):
    pass


class _WineBridgeConnection:
    def __init__(self, host: str = "127.0.0.1"):
        self._host = host
        self._port = 0
        self._token = ""
        self._sock: Optional[socket.socket] = None
        self._rfile = None
        self._lock = threading.Lock()

    def configure(self, port: int, token: str) -> None:
        with self._lock:
            if port != self._port or token != self._token:
                self._close_locked()
                self._port = int(port)
                self._token = str(token)

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._rfile is not None:
            try:
                self._rfile.close()
            except Exception:
                pass
            self._rfile = None
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def _ensure_connected_locked(self, timeout: float) -> None:
        if self._sock is not None and self._rfile is not None:
            self._sock.settimeout(timeout)
            return
        if self._port <= 0 or not self._token:
            raise _BridgeTransportError("后台输入桥尚未就绪")
        sock = socket.create_connection((self._host, self._port), timeout=timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(timeout)
        self._sock = sock
        self._rfile = sock.makefile("rb")

    def request(self, op: str, *, timeout: float = 3.0, **fields: Any) -> dict[str, Any]:
        payload = {"op": op, "token": self._token, **fields}
        raw_line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            last_error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    self._ensure_connected_locked(timeout)
                    assert self._sock is not None and self._rfile is not None
                    self._sock.sendall(raw_line)
                    resp_line = self._rfile.readline()
                    if not resp_line:
                        raise _BridgeTransportError("后台输入桥连接已断开")
                    data = json.loads(resp_line.decode("utf-8", errors="replace"))
                    if not isinstance(data, dict):
                        raise _BridgeTransportError("后台输入桥返回格式异常")
                    if not data.get("ok", False):
                        raise _BridgeTransportError(str(data.get("error") or f"op_{op}_failed"))
                    return data
                except (OSError, json.JSONDecodeError, _BridgeTransportError) as exc:
                    last_error = exc
                    self._close_locked()
                    if attempt == 0 and isinstance(exc, OSError):
                        continue
                    break
            raise _BridgeTransportError(str(last_error or "后台输入桥通信失败"))


class MacBackgroundInput(InputBase):
    handles_pause = True
    is_background = True
    reports_dispatch = True

    def __init__(self, logger, title, process_name, *, bridge=None, launcher_client=None, controller=None):
        self.logger = logger
        self.title = title
        self.process_name = process_name
        self._bridge = bridge if bridge is not None else _WineBridgeConnection()
        self._launcher = launcher_client if launcher_client is not None else LauncherBridgeClient()
        self._pause = controller if controller is not None else pause_ctl
        self._lock = threading.RLock()
        self._closed = False
        self._shm: Optional[AutomationSHM] = None
        self._shm_path = ""
        self._shm_warned = False
        self._keys: list[int] = []
        self._mouse_down = False
        self._activated = False
        self._point: Optional[tuple[int, int]] = None
        self._client_size: tuple[int, int] = (1920, 1080)
        self._window_wait_expired = False
        self._bridge_bootstrap_attempted = False
        self._pause.register_input(self)

    def _sync_context(self, *, allow_bootstrap: bool = False) -> Optional[dict[str, Any]]:
        ctx = read_active_hsr_context()
        if (not ctx or int(ctx.get("bridgePort") or 0) <= 0) and allow_bootstrap and not self._bridge_bootstrap_attempted:
            if is_game_process_running(self.process_name):
                self._bridge_bootstrap_attempted = True
                try:
                    resp = self._launcher.start_hsr(automation=True, timeout=15.0)
                    if isinstance(resp.get("activeContext"), dict):
                        ctx = resp["activeContext"]
                    else:
                        ctx = read_active_hsr_context()
                except Exception as exc:
                    if self.logger:
                        self.logger.debug(f"尝试补充后台输入桥失败：{exc}")
        if not ctx:
            return None
        port = int(ctx.get("bridgePort") or 0)
        token = str(ctx.get("bridgeToken") or "")
        if port > 0 and token:
            self._bridge.configure(port, token)
        shm_path = str(ctx.get("shmPath") or "").strip()
        if shm_path != self._shm_path:
            if self._shm is not None:
                self._shm.close()
                self._shm = None
            self._shm_path = shm_path
            if shm_path and os.path.exists(shm_path):
                self._shm = AutomationSHM(shm_path, writable=True)
                self._shm.open()
        return ctx

    def _query_window_info(self) -> Optional[dict[str, Any]]:
        self._sync_context(allow_bootstrap=True)
        try:
            info = self._bridge.request("window_info", timeout=2.0)
            w = int(info.get("client_w") or info.get("width") or 0)
            h = int(info.get("client_h") or info.get("height") or 0)
            if w > 0 and h > 0:
                self._client_size = (w, h)
            return info
        except Exception:
            return None

    def window_problem(self):
        if not is_game_process_running(self.process_name):
            return WINDOW_EXITED
        window = find_window(self.title)
        if window is None:
            return WINDOW_MISSING
        if window.miniaturized:
            return WINDOW_MINIMIZED
        if not window.visible:
            return WINDOW_HIDDEN
        if window.real_width <= 0 or window.real_height <= 0:
            return WINDOW_EMPTY
        info = self._query_window_info()
        if info is None or info.get("found") is False:
            return WINDOW_MISSING
        if info.get("minimized"):
            return WINDOW_MINIMIZED
        if info.get("visible") is False:
            return WINDOW_HIDDEN
        w = int(info.get("client_w") or info.get("width") or 0)
        h = int(info.get("client_h") or info.get("height") or 0)
        if w <= 0 or h <= 0:
            return WINDOW_EMPTY
        return None

    def is_available(self) -> bool:
        if self.window_problem() is None:
            return True
        self._release_quietly()
        return False

    def _release_quietly(self) -> None:
        try:
            self.release_all()
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"后台输入清理失败：{exc}")

    def wait_for_window(self, timeout: float) -> None:
        problem = self.window_problem()
        if problem is None:
            self._window_wait_expired = False
            return
        self._release_quietly()
        if self._window_wait_expired and problem != WINDOW_EXITED:
            raise self._window_timeout(problem, timeout)
        if problem != WINDOW_EXITED and timeout > 0 and self.logger:
            hint = "，请将游戏窗口还原（可以留在其他窗口之后，无需切到前台）" if problem == WINDOW_MINIMIZED else ""
            self.logger.warning(f"{_WINDOW_TEXT[problem]}，后台模式暂时无法截图和操作，最多等待 {timeout:.0f} 秒{hint}")
        deadline = time.monotonic() + timeout
        while problem is not None:
            if problem == WINDOW_EXITED:
                raise GameWindowLost("游戏进程已退出，游戏窗口已关闭")
            if time.monotonic() >= deadline:
                self._window_wait_expired = timeout > 0
                error = self._window_timeout(problem, timeout)
                error.frame_only = timeout <= 0
                raise error
            paused_at = time.monotonic()
            self._pause.checkpoint()
            deadline += max(0.0, time.monotonic() - paused_at - 0.05)
            time.sleep(max(0.0, min(0.5, deadline - time.monotonic())))
            problem = self.window_problem()
        self._window_wait_expired = False
        if timeout > 0 and self.logger:
            self.logger.info("游戏窗口已恢复，继续执行")

    @staticmethod
    def _window_timeout(problem: str, timeout: float):
        waited = f"（已等待 {timeout:.0f} 秒）" if timeout > 0 else ""
        if problem == WINDOW_MISSING:
            return GameWindowLost(f"未找到游戏窗口或后台输入桥未就绪{waited}")
        if problem == WINDOW_MINIMIZED:
            return InputInterrupted(
                f"游戏窗口已最小化{waited}。后台模式不会自动还原或激活游戏，请将游戏窗口还原（可以留在其他窗口之后）后重新运行"
            )
        return InputInterrupted(f"{_WINDOW_TEXT[problem]}{waited}，后台模式无法截图和操作，请检查游戏窗口后重新运行")

    def _check_ready(self) -> None:
        self._pause.check_stop()
        if input_deadline_reached(time.monotonic()):
            raise InputInterrupted("后台输入等待已达到任务总时限")
        if self._closed:
            raise InputInterrupted("后台输入已取消")

    def _write_virtual_cursor(self, client_x: float, client_y: float, *, ttl_ns: int = _DEFAULT_VIRTUAL_CURSOR_TTL_NS) -> None:
        if self._shm is None:
            if not self._shm_warned and self.logger:
                self._shm_warned = True
                self.logger.warning("未检测到虚拟光标共享内存，建议通过 March7th Launcher 自动化模式启动以获得完整后台鼠标支持")
            return
        state = self._shm.read_state()
        if not state:
            return
        cw = state["content_w"]
        ch = state["content_h"]
        if cw <= 0 or ch <= 0:
            return
        rw, rh = self._client_size
        rw = max(1, rw)
        rh = max(1, rh)
        mac_x = state["content_x"] + (float(client_x) / rw) * cw
        mac_y = state["content_y"] + (float(client_y) / rh) * ch
        self._shm.write_virtual_cursor(mac_x, mac_y, ttl_ns=ttl_ns, suppress_bg=True)

    def _ensure_activated(self) -> None:
        if not self._activated:
            self._bridge.request("activate", active=True)
            self._activated = True
            self._sleep_checked(0.08)

    def _ensure_session(self) -> None:
        self._check_ready()
        self._sync_context(allow_bootstrap=True)
        info = self._query_window_info()
        if info is None:
            limit = _input_wait_limit.get()
            self.wait_for_window(WINDOW_WAIT_SECONDS if limit is None else limit)
            info = self._query_window_info()
            if info is None:
                raise _BridgeTransportError("无法获取游戏窗口信息")
        self._ensure_activated()

    def _clamp_point(self, x: float, y: float) -> tuple[int, int]:
        w, h = self._client_size
        cx = max(0, min(max(0, w - 1), int(round(x))))
        cy = max(0, min(max(0, h - 1), int(round(y))))
        return (cx, cy)

    def _finish_if_idle(self) -> None:
        if not self._keys and not self._mouse_down:
            if self._activated:
                self._sleep_checked(0.12)
                try:
                    self._bridge.request("activate", active=False, timeout=1.0)
                except Exception:
                    pass
                self._activated = False

    def _sleep_checked(self, duration: float) -> None:
        end = time.monotonic() + max(0.0, duration)
        while True:
            self._check_ready()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.02, remaining))

    def release_all(self) -> None:
        with self._lock:
            self._keys.clear()
            self._mouse_down = False
            try:
                if self._bridge is not None:
                    self._bridge.request("release_all", timeout=1.5)
            except Exception:
                pass
            if self._activated:
                try:
                    self._bridge.request("activate", active=False, timeout=1.0)
                except Exception:
                    pass
                self._activated = False
            if self._shm is not None:
                try:
                    self._shm.clear_virtual_cursor(suppress_bg=False)
                except Exception:
                    pass

    def close(self) -> None:
        self._closed = True
        try:
            self.release_all()
        finally:
            self._bridge.close()
            if self._shm is not None:
                self._shm.close()
                self._shm = None

    def mouse_move(self, x, y):
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                px, py = self._clamp_point(x, y)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_move", x=px, y=py, down=self._mouse_down)
                self._point = (px, py)
                self._finish_if_idle()
                return True
            except (GameWindowLost, InputInterrupted):
                raise
            except Exception as exc:
                if self.logger:
                    self.logger.debug(f"macOS 后台鼠标移动未完成：{exc}")
                return False

    def mouse_park(self, x, y):
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                px, py = self._clamp_point(x, y)
                self._write_virtual_cursor(px, py, ttl_ns=_PARK_VIRTUAL_CURSOR_TTL_NS)
                self._bridge.request("mouse_move", x=px, y=py, down=False)
                self._point = (px, py)
                self._finish_if_idle()
                return True
            except (GameWindowLost, InputInterrupted):
                raise
            except Exception as exc:
                if self.logger:
                    self.logger.debug(f"macOS 后台鼠标停放未完成：{exc}")
                return False

    def mouse_click(self, x, y):
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                px, py = self._clamp_point(x, y)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_move", x=px, y=py, down=False)
                self._sleep_checked(0.02)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_down", x=px, y=py)
                self._mouse_down = True
                self._point = (px, py)
                self._sleep_checked(0.08)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_up", x=px, y=py)
                self._mouse_down = False
                self._finish_if_idle()
                if self.logger:
                    self.logger.debug(f"macOS 后台鼠标点击 ({px}, {py})")
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                self._release_quietly()
                if self.logger:
                    self.logger.warning(f"macOS 后台鼠标点击未完成：{exc}")
                return False

    def mouse_down(self, x, y):
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                px, py = self._clamp_point(x, y)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_move", x=px, y=py, down=False)
                self._sleep_checked(0.02)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_down", x=px, y=py)
                self._mouse_down = True
                self._point = (px, py)
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                self._release_quietly()
                if self.logger:
                    self.logger.warning(f"macOS 后台鼠标按下未完成：{exc}")
                return False

    def mouse_up(self):
        with self._lock:
            try:
                if not self._mouse_down:
                    return True
                px, py = self._point or (self._client_size[0] // 2, self._client_size[1] // 2)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_up", x=px, y=py)
                self._mouse_down = False
                self._finish_if_idle()
                return True
            except Exception as exc:
                self._mouse_down = False
                if self.logger:
                    self.logger.warning(f"macOS 后台鼠标释放未完成：{exc}")
                return False

    def mouse_drag(self, start_x, start_y, end_x, end_y, duration=0.5, end_pause=0.0, repeats=1):
        duration = _duration(duration)
        end_pause = _duration(end_pause)
        steps = max(1, ceil(duration * 60))
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                sx, sy = self._clamp_point(start_x, start_y)
                ex, ey = self._clamp_point(end_x, end_y)
                for index in range(repeats):
                    self._check_ready()
                    if not begin_input_dispatch(time.monotonic()):
                        return False
                    self._write_virtual_cursor(sx, sy)
                    self._bridge.request("mouse_move", x=sx, y=sy, down=False)
                    self._bridge.request("mouse_down", x=sx, y=sy)
                    self._mouse_down = True
                    self._point = (sx, sy)
                    try:
                        started = time.monotonic()
                        for step in range(1, steps + 1):
                            self._check_ready()
                            progress = step / steps
                            remaining = started + duration * progress - time.monotonic()
                            if remaining > 0:
                                self._sleep_checked(remaining)
                            cx = round(sx + (ex - sx) * progress)
                            cy = round(sy + (ey - sy) * progress)
                            self._write_virtual_cursor(cx, cy)
                            self._bridge.request("mouse_move", x=cx, y=cy, down=True)
                            self._point = (cx, cy)
                        if end_pause > 0 and index == repeats - 1:
                            self._sleep_checked(end_pause)
                    finally:
                        px, py = self._point or (ex, ey)
                        self._write_virtual_cursor(px, py)
                        self._bridge.request("mouse_up", x=px, y=py)
                        self._mouse_down = False
                self._finish_if_idle()
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                self._release_quietly()
                if self.logger:
                    self.logger.warning(f"macOS 后台鼠标拖动未完成：{exc}")
                return False

    def mouse_scroll(self, count, direction=-1, pause=True):
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                px, py = self._point or (self._client_size[0] // 2, self._client_size[1] // 2)
                delta = 120 * (1 if direction >= 0 else -1)
                for _ in range(max(0, int(count))):
                    self._check_ready()
                    self._write_virtual_cursor(px, py)
                    self._bridge.request("mouse_wheel", x=px, y=py, delta=delta)
                    if pause:
                        self._sleep_checked(0.05)
                self._finish_if_idle()
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                if self.logger:
                    self.logger.warning(f"macOS 后台滚轮滚动未完成：{exc}")
                return False

    def mouse_move_relative(self, dx, dy=0):
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                self._bridge.request("mouse_relative", dx=int(round(dx)), dy=int(round(dy)))
                self._finish_if_idle()
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                if self.logger:
                    self.logger.warning(f"macOS 后台相对移动未完成：{exc}")
                return False

    def press_key(self, key, wait_time=0.2):
        vk = _vk(key)
        wait_time = _duration(wait_time)
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                self._bridge.request("key_event", vk=vk, down=True)
                if vk not in self._keys:
                    self._keys.append(vk)
                self._sleep_checked(wait_time)
                self._bridge.request("key_event", vk=vk, down=False)
                if vk in self._keys:
                    self._keys.remove(vk)
                self._sleep_checked(0.02)
                self._finish_if_idle()
                if self.logger:
                    self.logger.debug(f"macOS 后台键盘按下 {key}")
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                self._release_quietly()
                if self.logger:
                    self.logger.warning(f"macOS 后台键盘按下 {key} 未完成：{exc}")
                return False

    def press_key_down(self, key):
        vk = _vk(key)
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                self._bridge.request("key_event", vk=vk, down=True)
                if vk not in self._keys:
                    self._keys.append(vk)
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                if self.logger:
                    self.logger.warning(f"macOS 后台按键按下 {key} 未完成：{exc}")
                return False

    def press_key_up(self, key):
        vk = _vk(key)
        with self._lock:
            try:
                self._bridge.request("key_event", vk=vk, down=False)
                if vk in self._keys:
                    self._keys.remove(vk)
                self._finish_if_idle()
                return True
            except Exception as exc:
                if vk in self._keys:
                    self._keys.remove(vk)
                if self.logger:
                    self.logger.warning(f"macOS 后台按键释放 {key} 未完成：{exc}")
                return False

    def secretly_press_key(self, key, wait_time=0.2):
        vk = _vk(key)
        wait_time = _duration(wait_time)
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                self._bridge.request("key_event", vk=vk, down=True)
                if vk not in self._keys:
                    self._keys.append(vk)
                self._sleep_checked(wait_time)
                self._bridge.request("key_event", vk=vk, down=False)
                if vk in self._keys:
                    self._keys.remove(vk)
                self._finish_if_idle()
                if self.logger:
                    self.logger.debug("macOS 后台键盘按下 *")
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception:
                self._release_quietly()
                if self.logger:
                    self.logger.warning("macOS 后台键盘按下 * 未完成")
                return False

    def press_mouse(self, wait_time=0.2):
        wait_time = _duration(wait_time)
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                px, py = self._point or (self._client_size[0] // 2, self._client_size[1] // 2)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_down", x=px, y=py)
                self._mouse_down = True
                self._sleep_checked(wait_time)
                self._write_virtual_cursor(px, py)
                self._bridge.request("mouse_up", x=px, y=py)
                self._mouse_down = False
                self._finish_if_idle()
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception as exc:
                self._release_quietly()
                if self.logger:
                    self.logger.warning(f"macOS 后台按住鼠标未完成：{exc}")
                return False

    def secretly_write(self, text, interval=0.1):
        interval = _duration(interval)
        self._pause.checkpoint()
        with self._lock:
            try:
                self._ensure_session()
                for ch in str(text):
                    self._check_ready()
                    if not begin_input_dispatch(time.monotonic()):
                        return False
                    if ch in ("\r", "\n"):
                        self._bridge.request("key_event", vk=13, down=True)
                        self._bridge.request("key_event", vk=13, down=False)
                    elif ch == "\t":
                        self._bridge.request("key_event", vk=9, down=True)
                        self._bridge.request("key_event", vk=9, down=False)
                    else:
                        self._bridge.request("char_event", code=ord(ch))
                    if interval > 0:
                        self._sleep_checked(interval)
                self._finish_if_idle()
                if self.logger:
                    self.logger.debug("macOS 后台键盘输入 ***")
                return True
            except (GameWindowLost, InputInterrupted):
                self._release_quietly()
                raise
            except Exception:
                self._release_quietly()
                if self.logger:
                    self.logger.error("macOS 后台键盘输入 *** 出错")
                return False
