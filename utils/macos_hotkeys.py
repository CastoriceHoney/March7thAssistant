import sys
import threading
import time
from typing import Callable, Optional

from module.automation.macos_foreground_input import _MAC_KEYCODES


_MOD_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "left ctrl": "ctrl",
    "right ctrl": "ctrl",
    "left control": "ctrl",
    "right control": "ctrl",
    "shift": "shift",
    "left shift": "shift",
    "right shift": "shift",
    "alt": "alt",
    "left alt": "alt",
    "right alt": "alt",
    "alt gr": "alt",
    "option": "alt",
    "cmd": "cmd",
    "command": "cmd",
    "win": "cmd",
    "windows": "cmd",
    "left win": "cmd",
    "right win": "cmd",
    "left windows": "cmd",
    "right windows": "cmd",
}

_KEY_ALIASES = {
    "return": "enter",
    "escape": "esc",
    "plus": "+",
}


def parse_macos_hotkey(hotkey: str) -> Optional[tuple[int, frozenset[str]]]:
    text = str(hotkey or "").strip().lower()
    if not text:
        return None
    first = text.split(",")[0].strip()
    parts = [part.strip() for part in first.split("+") if part.strip()]
    if not parts:
        return None
    modifiers: set[str] = set()
    trigger: Optional[str] = None
    for part in parts:
        if part in _MOD_ALIASES:
            modifiers.add(_MOD_ALIASES[part])
        else:
            key = _KEY_ALIASES.get(part, part)
            if key not in _MAC_KEYCODES:
                return None
            trigger = key
    if trigger is None:
        return None
    return (_MAC_KEYCODES[trigger], frozenset(modifiers))


class MacGlobalHotkeyManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._bindings: dict[str, tuple[int, frozenset[str], Callable[[], None]]] = {}
        self._last_fire: dict[str, float] = {}
        self._thread: Optional[threading.Thread] = None
        self._runloop = None
        self._tap = None
        self._started = threading.Event()
        self._ready = False
        self._warned = False

    def _ensure_started(self) -> bool:
        if sys.platform != "darwin":
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._ready
            self._started.clear()
            self._ready = False
            self._thread = threading.Thread(target=self._run_loop, name="M7AMacHotkeys", daemon=True)
            self._thread.start()
        self._started.wait(timeout=2.0)
        return self._ready

    def _active_modifiers(self, flags: int) -> frozenset[str]:
        import Quartz
        mods: set[str] = set()
        if flags & Quartz.kCGEventFlagMaskControl:
            mods.add("ctrl")
        if flags & Quartz.kCGEventFlagMaskShift:
            mods.add("shift")
        if flags & Quartz.kCGEventFlagMaskAlternate:
            mods.add("alt")
        if flags & Quartz.kCGEventFlagMaskCommand:
            mods.add("cmd")
        return frozenset(mods)

    def _run_loop(self) -> None:
        try:
            import Quartz

            def _callback(_proxy, event_type, event, _refcon):
                if event_type in (Quartz.kCGEventTapDisabledByTimeout, Quartz.kCGEventTapDisabledByUserInput):
                    if self._tap is not None:
                        Quartz.CGEventTapEnable(self._tap, True)
                    return event
                if event_type != Quartz.kCGEventKeyDown:
                    return event
                keycode = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                mods = self._active_modifiers(int(Quartz.CGEventGetFlags(event)))
                now = time.monotonic()
                callbacks: list[Callable[[], None]] = []
                with self._lock:
                    for name, (bind_code, bind_mods, cb) in self._bindings.items():
                        if keycode == bind_code and mods == bind_mods:
                            if now - self._last_fire.get(name, 0.0) >= 0.12:
                                self._last_fire[name] = now
                                callbacks.append(cb)
                for cb in callbacks:
                    try:
                        cb()
                    except Exception:
                        pass
                return event

            tap = Quartz.CGEventTapCreate(
                Quartz.kCGSessionEventTap,
                Quartz.kCGHeadInsertEventTap,
                Quartz.kCGEventTapOptionListenOnly,
                Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown),
                _callback,
                None,
            )
            if tap is None:
                if not self._warned:
                    self._warned = True
                    print("macOS 全局热键未启用：请在系统设置 → 隐私与安全性 → 辅助功能/输入监控中授权后生效")
                self._started.set()
                return

            source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            runloop = Quartz.CFRunLoopGetCurrent()
            Quartz.CFRunLoopAddSource(runloop, source, Quartz.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(tap, True)
            with self._lock:
                self._tap = tap
                self._runloop = runloop
                self._ready = True
            self._started.set()
            Quartz.CFRunLoopRun()
        except Exception as exc:
            if not self._warned:
                self._warned = True
                print(f"macOS 全局热键监听初始化失败: {exc}")
            self._started.set()
        finally:
            with self._lock:
                self._ready = False
                self._tap = None
                self._runloop = None

    def register(self, name: str, hotkey: str, callback: Callable[[], None]) -> bool:
        parsed = parse_macos_hotkey(hotkey)
        if parsed is None:
            return False
        if not self._ensure_started():
            return False
        with self._lock:
            self._bindings[name] = (parsed[0], parsed[1], callback)
        return True

    def unregister(self, name: str) -> None:
        with self._lock:
            self._bindings.pop(name, None)
            self._last_fire.pop(name, None)

    def stop(self) -> None:
        with self._lock:
            self._bindings.clear()
            runloop = self._runloop
            tap = self._tap
        if sys.platform == "darwin" and (runloop is not None or tap is not None):
            try:
                import Quartz
                if tap is not None:
                    Quartz.CGEventTapEnable(tap, False)
                if runloop is not None:
                    Quartz.CFRunLoopStop(runloop)
            except Exception:
                pass


macos_hotkey_manager = MacGlobalHotkeyManager()
