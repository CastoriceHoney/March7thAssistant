from math import ceil
import time
from typing import Optional

from .input_base import InputBase, begin_input_dispatch, input_deadline_reached
from .macos_window import client_to_screen_point, find_window
from utils.pause import pause_ctl


# macOS ANSI virtual key codes (HIToolbox/Events.h).
_MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
    "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "enter": 36, "return": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50,
    "backspace": 51, "esc": 53, "escape": 53,
    "command": 55, "win": 55, "shift": 56, "shiftleft": 56, "capslock": 57,
    "alt": 58, "altleft": 58, "option": 58, "ctrl": 59, "control": 59, "ctrlleft": 59,
    "shiftright": 60, "altright": 61, "ctrlright": 62,
    "f17": 64, "decimal": 65, "multiply": 67, "add": 69, "numlock": 71, "divide": 75,
    "subtract": 78, "f18": 79, "f19": 80, "f20": 90,
    "num0": 82, "num1": 83, "num2": 84, "num3": 85, "num4": 86,
    "num5": 87, "num6": 88, "num7": 89, "num8": 91, "num9": 92,
    "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100, "f9": 101, "f11": 103,
    "f13": 105, "f16": 106, "f14": 107, "f10": 109, "f12": 111, "f15": 113,
    "insert": 114, "home": 115, "pageup": 116, "delete": 117, "f4": 118,
    "end": 119, "f2": 120, "pagedown": 121, "f1": 122,
    "left": 123, "right": 124, "down": 125, "up": 126,
}


def _mac_keycode(key: str) -> int:
    normalized = str(key).lower()
    if normalized in _MAC_KEYCODES:
        return _MAC_KEYCODES[normalized]
    raise ValueError(f"macOS 前台输入不支持此按键：{key}")


class MacForegroundInput(InputBase):
    reports_dispatch = True

    def __init__(self, logger, window_title: str = ""):
        self.logger = logger
        self.window_title = window_title
        self._last_point: Optional[tuple[float, float]] = None
        self._held_keys: set[str] = set()
        self._mouse_down = False

    def _to_screen_point(self, x: float, y: float) -> tuple[float, float]:
        if self.window_title:
            window = find_window(self.window_title)
            if window is not None:
                return client_to_screen_point(window, x, y)
        return (float(x), float(y))

    def _current_screen_point(self) -> tuple[float, float]:
        if self._last_point is not None:
            return self._last_point
        import Quartz
        ev = Quartz.CGEventCreate(None)
        loc = Quartz.CGEventGetLocation(ev)
        return (float(loc.x), float(loc.y))

    def _post_mouse(self, event_type, point: tuple[float, float], button=None) -> None:
        import Quartz
        btn = Quartz.kCGMouseButtonLeft if button is None else button
        ev = Quartz.CGEventCreateMouseEvent(None, event_type, point, btn)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        self._last_point = point

    def release_all(self):
        try:
            if self._mouse_down:
                self.mouse_up()
            for key in list(self._held_keys):
                self.press_key_up(key)
        except Exception:
            pass

    def mouse_click(self, x, y):
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            import Quartz
            pt = self._to_screen_point(x, y)
            self._post_mouse(Quartz.kCGEventMouseMoved, pt)
            time.sleep(0.01)
            self._post_mouse(Quartz.kCGEventLeftMouseDown, pt)
            time.sleep(0.025)
            self._post_mouse(Quartz.kCGEventLeftMouseUp, pt)
            if self.logger:
                self.logger.debug(f"macOS 鼠标点击 ({x}, {y}) -> ({pt[0]:.1f}, {pt[1]:.1f})")
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 鼠标点击出错：{exc}")
            return False

    def mouse_down(self, x, y):
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            import Quartz
            pt = self._to_screen_point(x, y)
            self._post_mouse(Quartz.kCGEventMouseMoved, pt)
            self._post_mouse(Quartz.kCGEventLeftMouseDown, pt)
            self._mouse_down = True
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 鼠标按下出错：{exc}")
            return False

    def mouse_up(self):
        try:
            import Quartz
            pt = self._current_screen_point()
            self._post_mouse(Quartz.kCGEventLeftMouseUp, pt)
            self._mouse_down = False
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 鼠标释放出错：{exc}")
            return False

    def mouse_move(self, x, y):
        try:
            import Quartz
            pt = self._to_screen_point(x, y)
            ev_type = Quartz.kCGEventLeftMouseDragged if self._mouse_down else Quartz.kCGEventMouseMoved
            self._post_mouse(ev_type, pt)
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 鼠标移动出错：{exc}")
            return False

    def mouse_move_relative(self, dx, dy=0):
        pause_ctl.check_stop()
        try:
            import Quartz
            cur_x, cur_y = self._current_screen_point()
            nx = cur_x + float(dx)
            ny = cur_y + float(dy)
            ev = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, (nx, ny), Quartz.kCGMouseButtonLeft)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventDeltaX, int(round(dx)))
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventDeltaY, int(round(dy)))
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            self._last_point = (nx, ny)
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 相对移动出错：{exc}")
            return False

    def mouse_drag(self, start_x, start_y, end_x, end_y, duration=0.5, end_pause=0.0, repeats=1):
        import Quartz
        duration = max(0.0, float(duration or 0.0))
        steps = max(1, ceil(duration * 60))
        start_pt = self._to_screen_point(start_x, start_y)
        end_pt = self._to_screen_point(end_x, end_y)
        try:
            for index in range(repeats):
                pause_ctl.check_stop()
                if input_deadline_reached(time.monotonic()):
                    return False
                self._post_mouse(Quartz.kCGEventMouseMoved, start_pt)
                pause_ctl.check_stop()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                try:
                    self._post_mouse(Quartz.kCGEventLeftMouseDown, start_pt)
                    self._mouse_down = True
                    started = time.monotonic()
                    for step in range(1, steps + 1):
                        pause_ctl.check_stop()
                        progress = step / steps
                        remaining = started + duration * progress - time.monotonic()
                        if remaining > 0:
                            time.sleep(remaining)
                        pause_ctl.check_stop()
                        px = start_pt[0] + (end_pt[0] - start_pt[0]) * progress
                        py = start_pt[1] + (end_pt[1] - start_pt[1]) * progress
                        self._post_mouse(Quartz.kCGEventLeftMouseDragged, (px, py))
                    if end_pause and index == repeats - 1:
                        release_at = time.monotonic() + end_pause
                        while (remaining := release_at - time.monotonic()) > 0:
                            pause_ctl.check_stop()
                            time.sleep(min(1 / 60, remaining))
                finally:
                    self._post_mouse(Quartz.kCGEventLeftMouseUp, self._current_screen_point())
                    self._mouse_down = False
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 鼠标拖动出错：{exc}")
            raise

    def mouse_scroll(self, count, direction=-1, pause=True):
        try:
            import Quartz
            step = 1 if direction >= 0 else -1
            for _ in range(max(0, int(count))):
                pause_ctl.check_stop()
                ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, step)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                if pause:
                    time.sleep(0.05)
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 滚轮滚动出错：{exc}")
            return False

    def _post_key(self, key: str, down: bool) -> None:
        import Quartz
        code = _mac_keycode(key)
        ev = Quartz.CGEventCreateKeyboardEvent(None, code, bool(down))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def press_key(self, key, wait_time=0.2):
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            self._post_key(key, True)
            self._held_keys.add(str(key))
            time.sleep(max(0.0, float(wait_time)))
            self._post_key(key, False)
            self._held_keys.discard(str(key))
            if self.logger:
                self.logger.debug(f"macOS 键盘按下 {key}")
            return True
        except Exception as exc:
            self._held_keys.discard(str(key))
            if self.logger:
                self.logger.error(f"macOS 键盘按下 {key} 出错：{exc}")
            return False

    def press_key_down(self, key):
        try:
            self._post_key(key, True)
            self._held_keys.add(str(key))
            return True
        except Exception as exc:
            if self.logger:
                self.logger.error(f"macOS 按键按下 {key} 出错：{exc}")
            return False

    def press_key_up(self, key):
        try:
            self._post_key(key, False)
            self._held_keys.discard(str(key))
            return True
        except Exception as exc:
            self._held_keys.discard(str(key))
            if self.logger:
                self.logger.error(f"macOS 按键释放 {key} 出错：{exc}")
            return False

    def secretly_press_key(self, key, wait_time=0.2):
        try:
            self._post_key(key, True)
            time.sleep(max(0.0, float(wait_time)))
            self._post_key(key, False)
            if self.logger:
                self.logger.debug("macOS 键盘按下 *")
            return True
        except Exception:
            if self.logger:
                self.logger.error("macOS 键盘按下 * 出错")
            return False

    def press_mouse(self, wait_time=0.2):
        try:
            import Quartz
            pt = self._current_screen_point()
            self._post_mouse(Quartz.kCGEventLeftMouseDown, pt)
            self._mouse_down = True
            time.sleep(max(0.0, float(wait_time)))
            self._post_mouse(Quartz.kCGEventLeftMouseUp, pt)
            self._mouse_down = False
            return True
        except Exception as exc:
            self._mouse_down = False
            if self.logger:
                self.logger.error(f"macOS 按下鼠标左键出错：{exc}")
            return False

    def secretly_write(self, text, interval=0.1):
        try:
            import Quartz
            for ch in str(text):
                pause_ctl.check_stop()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                if ch in ("\r", "\n"):
                    self._post_key("return", True)
                    self._post_key("return", False)
                elif ch == "\t":
                    self._post_key("tab", True)
                    self._post_key("tab", False)
                else:
                    down = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
                    Quartz.CGEventKeyboardSetUnicodeString(down, len(ch), ch)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
                    up = Quartz.CGEventCreateKeyboardEvent(None, 0, False)
                    Quartz.CGEventKeyboardSetUnicodeString(up, len(ch), ch)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
                if interval > 0:
                    time.sleep(float(interval))
            if self.logger:
                self.logger.debug("macOS 键盘输入 ***")
            return True
        except Exception:
            pause_ctl.check_stop()
            if self.logger:
                self.logger.error("macOS 键盘输入 *** 出错")
            return False
