from dataclasses import dataclass
import mmap
import os
from pathlib import Path
import struct
import sys
import threading
import time
from typing import Any, Optional

from PIL import Image
import psutil

from module.game.macos_launcher import read_active_hsr_context


AUTOMATION_SHM_MAGIC = 0x4D374155
AUTOMATION_SHM_VERSION = 1
AUTOMATION_SHM_STRUCT = struct.Struct("<6I5d2IQ2d32s")
AUTOMATION_SHM_SIZE = AUTOMATION_SHM_STRUCT.size

SHM_FLAG_VISIBLE = 1 << 0
SHM_FLAG_MINIATURIZED = 1 << 1
SHM_FLAG_APP_ACTIVE = 1 << 2
SHM_FLAG_KEY_WINDOW = 1 << 3

_CURSOR_FLAGS_OFFSET = 64
_CURSOR_PAYLOAD_OFFSET = 72
_CURSOR_FLAGS_STRUCT = struct.Struct("<2I")
_CURSOR_PAYLOAD_STRUCT = struct.Struct("<Q2d")

_DEFAULT_TITLEBAR_POINTS = 28.0


@dataclass
class MacWindow:
    window_id: int
    pid: int
    title: str
    content_x: float
    content_y: float
    content_w: float
    content_h: float
    backing_scale: float
    real_width: int
    real_height: int
    visible: bool = True
    miniaturized: bool = False
    app_active: bool = False
    window_bounds: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    shm_path: str = ""

    @property
    def _hWnd(self) -> int:
        return self.window_id

    @property
    def left(self) -> int:
        return int(round(self.content_x))

    @property
    def top(self) -> int:
        return int(round(self.content_y))

    @property
    def width(self) -> int:
        return int(round(self.content_w))

    @property
    def height(self) -> int:
        return int(round(self.content_h))


class AutomationSHM:
    def __init__(self, path: str | Path, *, writable: bool = False):
        self.path = Path(path)
        self._writable = bool(writable)
        self._fd: Optional[int] = None
        self._mm: Optional[mmap.mmap] = None

    def open(self) -> bool:
        if self._mm is not None:
            return True
        if not self.path.exists():
            return False
        flags = os.O_RDWR if self._writable else os.O_RDONLY
        access = mmap.ACCESS_WRITE if self._writable else mmap.ACCESS_READ
        try:
            fd = os.open(str(self.path), flags)
            try:
                size = os.fstat(fd).st_size
                if size < AUTOMATION_SHM_SIZE:
                    os.close(fd)
                    return False
                mm = mmap.mmap(fd, AUTOMATION_SHM_SIZE, access=access)
            except Exception:
                os.close(fd)
                raise
            self._fd = fd
            self._mm = mm
            return True
        except OSError:
            return False

    def close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except Exception:
                pass
            self._mm = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except Exception:
                pass
            self._fd = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def read_state(self) -> Optional[dict[str, Any]]:
        if not self.open() or self._mm is None:
            return None
        for _ in range(4):
            raw_before = bytes(self._mm[:AUTOMATION_SHM_SIZE])
            fields = AUTOMATION_SHM_STRUCT.unpack(raw_before)
            magic, version, pid, window_id, window_flags, meta_seq = fields[:6]
            if magic != AUTOMATION_SHM_MAGIC or version != AUTOMATION_SHM_VERSION:
                return None
            raw_after = bytes(self._mm[:24])
            seq_after = struct.unpack_from("<I", raw_after, 20)[0]
            if seq_after != meta_seq:
                time.sleep(0.001)
                continue
            return {
                "pid": int(pid),
                "window_id": int(window_id),
                "window_flags": int(window_flags),
                "meta_seq": int(meta_seq),
                "content_x": float(fields[6]),
                "content_y": float(fields[7]),
                "content_w": float(fields[8]),
                "content_h": float(fields[9]),
                "backing_scale": float(fields[10]) or 1.0,
                "cursor_active": int(fields[11]),
                "suppress_bg_mouse": int(fields[12]),
                "cursor_expire_ns": int(fields[13]),
                "cursor_x": float(fields[14]),
                "cursor_y": float(fields[15]),
            }
        return None

    def write_virtual_cursor(self, x: float, y: float, *, ttl_ns: int = 3_000_000_000, suppress_bg: bool = True) -> bool:
        if not self._writable or not self.open() or self._mm is None:
            return False
        expire_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC) + max(0, int(ttl_ns))
        # Write coordinates and expiry before enabling cursor_active so readers never see partial state.
        self._mm[_CURSOR_PAYLOAD_OFFSET:_CURSOR_PAYLOAD_OFFSET + _CURSOR_PAYLOAD_STRUCT.size] = _CURSOR_PAYLOAD_STRUCT.pack(
            expire_ns, float(x), float(y)
        )
        self._mm[_CURSOR_FLAGS_OFFSET:_CURSOR_FLAGS_OFFSET + _CURSOR_FLAGS_STRUCT.size] = _CURSOR_FLAGS_STRUCT.pack(
            1, 1 if suppress_bg else 0
        )
        return True

    def clear_virtual_cursor(self, *, suppress_bg: bool = False) -> bool:
        if not self._writable or not self.open() or self._mm is None:
            return False
        self._mm[_CURSOR_FLAGS_OFFSET:_CURSOR_FLAGS_OFFSET + _CURSOR_FLAGS_STRUCT.size] = _CURSOR_FLAGS_STRUCT.pack(
            0, 1 if suppress_bg else 0
        )
        return True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_game_process_running(process_name: str = "StarRail.exe") -> bool:
    if not isinstance(process_name, str):
        return False
    target = process_name.strip().lower()
    if not target:
        return False
    target_stem = target[:-4] if target.endswith(".exe") else target
    target_exe = target if target.endswith(".exe") else f"{target}.exe"
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmdline = proc.info.get("cmdline") or []
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        joined = " ".join(cmdline).lower()
        if "march7th-injector" in joined or "automation-bridge" in joined:
            continue
        if target in name or (target_stem and name == target_stem):
            return True
        for arg in cmdline:
            base = os.path.basename(arg.replace("\\", "/")).lower()
            if base in (target, target_exe):
                return True
    return False


def _query_cg_window_info(window_id: int) -> Optional[dict[str, Any]]:
    if sys.platform != "darwin" or window_id <= 0:
        return None
    try:
        import Quartz
        info_list = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, int(window_id))
        if info_list and len(info_list) > 0:
            return dict(info_list[0])
    except Exception:
        return None
    return None


def _cg_bounds_tuple(info: Optional[dict[str, Any]]) -> tuple[float, float, float, float]:
    if not info:
        return (0.0, 0.0, 0.0, 0.0)
    bounds = info.get("kCGWindowBounds") or {}
    return (
        float(bounds.get("X", 0.0)),
        float(bounds.get("Y", 0.0)),
        float(bounds.get("Width", 0.0)),
        float(bounds.get("Height", 0.0)),
    )


def _display_backing_scale(x: float = 0.0, y: float = 0.0) -> float:
    if sys.platform != "darwin":
        return 1.0
    try:
        from AppKit import NSScreen
        screens = NSScreen.screens() or []
        if not screens:
            return 1.0
        primary_h = float(screens[0].frame().size.height)
        for screen in screens:
            frame = screen.frame()
            top = primary_h - (float(frame.origin.y) + float(frame.size.height))
            left = float(frame.origin.x)
            if left <= x < left + float(frame.size.width) and top <= y < top + float(frame.size.height):
                return float(screen.backingScaleFactor()) or 1.0
        return float(screens[0].backingScaleFactor()) or 1.0
    except Exception:
        return 1.0


def get_screen_physical_resolution() -> tuple[int, int]:
    if sys.platform != "darwin":
        return (1920, 1080)
    try:
        from AppKit import NSScreen
        screen = NSScreen.mainScreen()
        if screen is None:
            screens = NSScreen.screens()
            screen = screens[0] if screens else None
        if screen is not None:
            frame = screen.frame()
            scale = float(screen.backingScaleFactor()) or 1.0
            return (int(round(float(frame.size.width) * scale)), int(round(float(frame.size.height) * scale)))
    except Exception:
        pass
    try:
        import Quartz
        display = Quartz.CGMainDisplayID()
        mode = Quartz.CGDisplayCopyDisplayMode(display)
        if mode is not None:
            return (int(Quartz.CGDisplayModeGetPixelWidth(mode)), int(Quartz.CGDisplayModeGetPixelHeight(mode)))
    except Exception:
        pass
    return (1920, 1080)


def _compute_real_resolution(content_w: float, content_h: float, backing_scale: float, retina_mode: Optional[bool]) -> tuple[int, int]:
    scale = backing_scale if backing_scale > 0 else 1.0
    if retina_mode is True:
        return (max(1, int(round(content_w * scale))), max(1, int(round(content_h * scale))))
    if retina_mode is False:
        return (max(1, int(round(content_w))), max(1, int(round(content_h))))
    # Infer Retina scaling when a 16:9 client area fits logically at half of 1080p or above.
    if scale > 1.0 and content_w < 1600 and round(content_w * scale) >= 1280:
        return (max(1, int(round(content_w * scale))), max(1, int(round(content_h * scale))))
    return (max(1, int(round(content_w))), max(1, int(round(content_h))))


def find_window_from_shm(title: str = "") -> Optional[MacWindow]:
    ctx = read_active_hsr_context()
    if not ctx:
        return None
    shm_path = str(ctx.get("shmPath") or "").strip()
    if not shm_path or not os.path.exists(shm_path):
        return None
    with AutomationSHM(shm_path, writable=False) as shm:
        state = shm.read_state()
    if not state:
        return None
    pid = state["pid"]
    window_id = state["window_id"]
    if window_id <= 0 or not _pid_alive(pid):
        return None
    cw = state["content_w"]
    ch = state["content_h"]
    if cw <= 0 or ch <= 0:
        return None
    flags = state["window_flags"]
    visible = bool(flags & SHM_FLAG_VISIBLE)
    miniaturized = bool(flags & SHM_FLAG_MINIATURIZED)
    app_active = bool(flags & SHM_FLAG_APP_ACTIVE)
    cg_info = _query_cg_window_info(window_id)
    cg_title = str((cg_info or {}).get("kCGWindowName") or title)
    if title and cg_title and cg_title != title:
        # Respect explicit non-game window lookups instead of hijacking unrelated titles.
        if title not in {"崩坏：星穹铁道", "Honkai: Star Rail"}:
            return None
    bounds = _cg_bounds_tuple(cg_info)
    if bounds[2] <= 0 or bounds[3] <= 0:
        bounds = (state["content_x"], state["content_y"], cw, ch)
    retina_mode = ctx.get("retinaMode")
    if not isinstance(retina_mode, bool):
        retina_mode = None
    real_w, real_h = _compute_real_resolution(cw, ch, state["backing_scale"], retina_mode)
    return MacWindow(
        window_id=window_id,
        pid=pid,
        title=cg_title or title,
        content_x=state["content_x"],
        content_y=state["content_y"],
        content_w=cw,
        content_h=ch,
        backing_scale=state["backing_scale"],
        real_width=real_w,
        real_height=real_h,
        visible=visible,
        miniaturized=miniaturized,
        app_active=app_active,
        window_bounds=bounds,
        shm_path=shm_path,
    )


def find_window(title: str, *, prefer_shm: bool = True) -> Optional[MacWindow]:
    if prefer_shm:
        shm_win = find_window_from_shm(title)
        if shm_win is not None:
            return shm_win
    if sys.platform != "darwin":
        return None
    try:
        import Quartz
        options = Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements
        windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []
    except Exception:
        return None

    ctx = read_active_hsr_context() or {}
    retina_mode = ctx.get("retinaMode") if isinstance(ctx.get("retinaMode"), bool) else None
    front_pid = _frontmost_pid()
    best: Optional[MacWindow] = None
    best_area = -1.0

    for item in windows:
        if int(item.get("kCGWindowLayer", 0)) != 0:
            continue
        name = str(item.get("kCGWindowName") or "")
        if name != title:
            continue
        bx, by, bw, bh = _cg_bounds_tuple(item)
        if bw < 200 or bh < 150:
            continue
        area = bw * bh
        if area <= best_area:
            continue
        wid = int(item.get("kCGWindowNumber", 0))
        pid = int(item.get("kCGWindowOwnerPID", 0))
        if wid <= 0 or pid <= 0:
            continue
        scale = _display_backing_scale(bx + bw / 2.0, by + bh / 2.0)
        # Estimate standard macOS titlebar height when SHM contentRect is unavailable.
        expected_16_9 = bw * 9.0 / 16.0
        titlebar = 0.0
        if 16.0 <= (bh - expected_16_9) <= 44.0:
            titlebar = bh - expected_16_9
        elif bh > expected_16_9 + 8.0:
            titlebar = _DEFAULT_TITLEBAR_POINTS
        content_y = by + titlebar
        content_h = max(1.0, bh - titlebar)
        real_w, real_h = _compute_real_resolution(bw, content_h, scale, retina_mode)
        on_screen = bool(item.get("kCGWindowIsOnscreen", True))
        best_area = area
        best = MacWindow(
            window_id=wid,
            pid=pid,
            title=name,
            content_x=bx,
            content_y=content_y,
            content_w=bw,
            content_h=content_h,
            backing_scale=scale,
            real_width=real_w,
            real_height=real_h,
            visible=on_screen,
            miniaturized=not on_screen,
            app_active=(front_pid == pid),
            window_bounds=(bx, by, bw, bh),
        )
    return best


def _frontmost_pid() -> Optional[int]:
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSWorkspace
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else None
    except Exception:
        return None


def is_window_foreground(window: MacWindow | int) -> bool:
    if sys.platform != "darwin":
        return False
    if isinstance(window, MacWindow):
        if window.miniaturized or not window.visible:
            return False
        front_pid = _frontmost_pid()
        return front_pid is not None and front_pid == window.pid
    info = _query_cg_window_info(int(window))
    if not info:
        return False
    pid = int(info.get("kCGWindowOwnerPID", 0))
    front_pid = _frontmost_pid()
    return pid > 0 and front_pid == pid and bool(info.get("kCGWindowIsOnscreen", True))


def activate_window(window: MacWindow | int) -> bool:
    if sys.platform != "darwin":
        return False
    pid = window.pid if isinstance(window, MacWindow) else int((_query_cg_window_info(int(window)) or {}).get("kCGWindowOwnerPID", 0))
    if pid <= 0:
        return False
    try:
        from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return False
        return bool(app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
    except Exception:
        return False


def check_screen_recording_permission() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        import Quartz
        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        return True


def check_accessibility_permission() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        import ApplicationServices
        return bool(ApplicationServices.AXIsProcessTrusted())
    except Exception:
        return False


def client_to_screen_point(window: MacWindow, x: float, y: float) -> tuple[float, float]:
    rw = max(1, window.real_width)
    rh = max(1, window.real_height)
    pt_x = window.content_x + (float(x) / rw) * window.content_w
    pt_y = window.content_y + (float(y) / rh) * window.content_h
    return (pt_x, pt_y)


def _cgimage_to_pil(cg_image) -> Optional[Image.Image]:
    if cg_image is None:
        return None
    import Quartz
    width = int(Quartz.CGImageGetWidth(cg_image))
    height = int(Quartz.CGImageGetHeight(cg_image))
    if width <= 0 or height <= 0:
        return None
    bytes_per_row = int(Quartz.CGImageGetBytesPerRow(cg_image))
    provider = Quartz.CGImageGetDataProvider(cg_image)
    raw = Quartz.CGDataProviderCopyData(provider)
    if raw is None:
        return None
    buf = bytes(raw)
    bitmap_info = int(Quartz.CGImageGetBitmapInfo(cg_image))
    byte_order = bitmap_info & Quartz.kCGBitmapByteOrderMask
    alpha_info = bitmap_info & Quartz.kCGBitmapAlphaInfoMask
    if byte_order == Quartz.kCGBitmapByteOrder32Little:
        raw_mode = "BGRX" if alpha_info in (
            Quartz.kCGImageAlphaPremultipliedFirst,
            Quartz.kCGImageAlphaFirst,
            Quartz.kCGImageAlphaNoneSkipFirst,
        ) else "XBGR"
    else:
        raw_mode = "XRGB" if alpha_info in (
            Quartz.kCGImageAlphaPremultipliedFirst,
            Quartz.kCGImageAlphaFirst,
            Quartz.kCGImageAlphaNoneSkipFirst,
        ) else "RGBX"
    return Image.frombuffer("RGB", (width, height), buf, "raw", raw_mode, bytes_per_row, 1).copy()


def _crop_client_area(img: Image.Image, window: MacWindow, frame_bounds: tuple[float, float, float, float]) -> Image.Image:
    fx, fy, fw, fh = frame_bounds
    if fw <= 0 or fh <= 0 or window.content_w <= 0 or window.content_h <= 0:
        return img
    tol = 2.0
    content_fits_frame = (
        fw >= window.content_w - tol
        and fh >= window.content_h - tol
        and window.content_x >= fx - tol
        and window.content_y >= fy - tol
        and window.content_x + window.content_w <= fx + fw + tol
        and window.content_y + window.content_h <= fy + fh + tol
    )
    if content_fits_frame:
        scale_x = img.width / fw
        scale_y = img.height / fh
        left = max(0, min(img.width - 1, int(round((window.content_x - fx) * scale_x))))
        top = max(0, min(img.height - 1, int(round((window.content_y - fy) * scale_y))))
        right = max(left + 1, min(img.width, int(round((window.content_x - fx + window.content_w) * scale_x))))
        bottom = max(top + 1, min(img.height, int(round((window.content_y - fy + window.content_h) * scale_y))))
    else:
        # Mission Control or window moves can warp SCK frame bounds; strip only the top titlebar by client aspect.
        inferred_h = int(round(img.width * (window.content_h / window.content_w)))
        if 0 < inferred_h <= img.height:
            left, top, right, bottom = 0, img.height - inferred_h, img.width, img.height
        else:
            return img
    if left == 0 and top == 0 and right == img.width and bottom == img.height:
        return img
    return img.crop((left, top, right, bottom))


def _apply_normalized_crop(img: Image.Image, crop: tuple[float, float, float, float]) -> Image.Image:
    if crop == (0, 0, 1, 1):
        return img
    w, h = img.size
    left = max(0, min(w - 1, int(w * crop[0])))
    top = max(0, min(h - 1, int(h * crop[1])))
    right = max(left + 1, min(w, left + max(1, int(w * crop[2]))))
    bottom = max(top + 1, min(h, top + max(1, int(h * crop[3]))))
    return img.crop((left, top, right, bottom))


def capture_window_sck(window: MacWindow, crop: tuple[float, float, float, float] = (0, 0, 1, 1), timeout: float = 3.0) -> Optional[Image.Image]:
    if sys.platform != "darwin" or window.window_id <= 0:
        return None
    try:
        import ScreenCaptureKit as sck
    except Exception:
        return None

    content_event = threading.Event()
    content_holder: list[Any] = [None, None]

    def _on_content(content, error):
        content_holder[0] = content
        content_holder[1] = error
        content_event.set()

    sck.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
        True, False, _on_content
    )
    if not content_event.wait(timeout):
        return None
    content = content_holder[0]
    if content is None:
        return None

    target_sc = None
    for sc_win in content.windows() or []:
        if int(sc_win.windowID()) == window.window_id:
            target_sc = sc_win
            break
    if target_sc is None:
        return None

    frame = target_sc.frame()
    fw = float(frame.size.width)
    fh = float(frame.size.height)
    if fw <= 0 or fh <= 0:
        return None
    frame_bounds = (float(frame.origin.x), float(frame.origin.y), fw, fh)

    capture_scale = window.real_width / window.content_w if window.content_w > 0 else (window.backing_scale or 1.0)
    capture_scale = max(1.0, min(capture_scale, max(window.backing_scale or 1.0, 2.0)))
    req_w = max(1, int(round(fw * capture_scale)))
    req_h = max(1, int(round(fh * capture_scale)))
    if window.real_width > 0 and req_w < window.real_width:
        req_w = int(window.real_width)
        req_h = max(1, int(round(req_w * (fh / fw))))

    content_filter = sck.SCContentFilter.alloc().initWithDesktopIndependentWindow_(target_sc)
    stream_cfg = sck.SCStreamConfiguration.alloc().init()
    stream_cfg.setWidth_(req_w)
    stream_cfg.setHeight_(req_h)
    stream_cfg.setShowsCursor_(False)
    if hasattr(stream_cfg, "setIgnoreShadowsSingleWindow_"):
        stream_cfg.setIgnoreShadowsSingleWindow_(True)
    if hasattr(stream_cfg, "setShouldBeOpaque_"):
        stream_cfg.setShouldBeOpaque_(True)

    img_event = threading.Event()
    img_holder: list[Any] = [None, None]

    def _on_image(cg_image, error):
        img_holder[0] = cg_image
        img_holder[1] = error
        img_event.set()

    sck.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
        content_filter, stream_cfg, _on_image
    )
    if not img_event.wait(timeout):
        return None
    cg_image = img_holder[0]
    if cg_image is None:
        return None

    full_img = _cgimage_to_pil(cg_image)
    if full_img is None:
        return None
    client_img = _crop_client_area(full_img, window, frame_bounds)
    if client_img.size != (window.real_width, window.real_height) and window.real_width > 0 and window.real_height > 0:
        client_img = client_img.resize((window.real_width, window.real_height), Image.Resampling.BILINEAR)
    return _apply_normalized_crop(client_img, crop)


def capture_window_cg(window: MacWindow, crop: tuple[float, float, float, float] = (0, 0, 1, 1)) -> Optional[Image.Image]:
    if sys.platform != "darwin" or window.window_id <= 0:
        return None
    try:
        import Quartz
        cg_image = Quartz.CGWindowListCreateImage(
            Quartz.CGRectNull,
            Quartz.kCGWindowListOptionIncludingWindow,
            int(window.window_id),
            Quartz.kCGWindowImageBoundsIgnoreFraming,
        )
    except Exception:
        return None
    full_img = _cgimage_to_pil(cg_image)
    if full_img is None:
        return None
    client_img = _crop_client_area(full_img, window, window.window_bounds)
    if client_img.size != (window.real_width, window.real_height) and window.real_width > 0 and window.real_height > 0:
        client_img = client_img.resize((window.real_width, window.real_height), Image.Resampling.BILINEAR)
    return _apply_normalized_crop(client_img, crop)


def capture_window_mss(window: MacWindow, crop: tuple[float, float, float, float] = (0, 0, 1, 1)) -> Optional[Image.Image]:
    try:
        import mss
    except Exception:
        return None
    left = int(round(window.content_x + window.content_w * crop[0]))
    top = int(round(window.content_y + window.content_h * crop[1]))
    width = max(1, int(round(window.content_w * crop[2])))
    height = max(1, int(round(window.content_h * crop[3])))
    with mss.mss() as sct:
        shot = sct.grab({"left": left, "top": top, "width": width, "height": height})
        img = Image.frombytes("RGB", shot.size, shot.rgb)
    target_w = max(1, int(round(window.real_width * crop[2])))
    target_h = max(1, int(round(window.real_height * crop[3])))
    if img.size != (target_w, target_h):
        img = img.resize((target_w, target_h), Image.Resampling.BILINEAR)
    return img


def capture_window(
    window: MacWindow,
    crop: tuple[float, float, float, float] = (0, 0, 1, 1),
    *,
    use_background: bool = True,
    require_background: bool = False,
) -> Optional[Image.Image]:
    if window.miniaturized:
        return None
    if use_background or require_background:
        img = capture_window_sck(window, crop)
        if img is not None:
            return img
        if require_background:
            return None
        img = capture_window_cg(window, crop)
        if img is not None:
            return img
    return capture_window_mss(window, crop)
