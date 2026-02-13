"""
Screen Capture - captures meeting window screenshots on Windows.

Captures only the specified meeting window (not full desktop)
to minimize privacy exposure per PRD requirement.

Uses two strategies for universal 32/64-bit Windows compatibility:
  1. PIL.ImageGrab (simple bbox crop, no handle conversion needed)
  2. PrintWindow via ctypes (captures occluded windows, proper type declarations)
"""
import logging
import platform
import struct
import tempfile
import os
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system() == "Windows"

if IS_WINDOWS:
    import ctypes
    import ctypes.wintypes
    from ctypes import windll

    # ---- Declare Win32 function signatures once (works on 32 & 64-bit) ----
    # All handle types (HWND, HDC, HBITMAP, HGDIOBJ) come from ctypes.wintypes
    # which auto-adapts to the platform pointer size.
    _user32 = windll.user32
    _gdi32 = windll.gdi32

    _user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.RECT)]
    _user32.GetWindowRect.restype = ctypes.wintypes.BOOL

    _user32.GetWindowDC.argtypes = [ctypes.c_void_p]
    _user32.GetWindowDC.restype = ctypes.c_void_p

    _user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.ReleaseDC.restype = ctypes.c_int

    _user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    _user32.PrintWindow.restype = ctypes.wintypes.BOOL

    _user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    _user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL

    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p

    _gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p

    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.SelectObject.restype = ctypes.c_void_p

    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteObject.restype = ctypes.wintypes.BOOL

    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.restype = ctypes.wintypes.BOOL

    _gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_uint, ctypes.c_uint,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
    ]
    _gdi32.GetDIBits.restype = ctypes.c_int

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_int32),
            ("biHeight", ctypes.c_int32),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_int32),
            ("biYPelsPerMeter", ctypes.c_int32),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]


def _get_window_rect(hwnd) -> Optional[tuple]:
    """Get window (left, top, right, bottom). Works on any Windows."""
    rect = ctypes.wintypes.RECT()
    ok = _user32.GetWindowRect(int(hwnd), ctypes.byref(rect))
    if not ok:
        return None
    return (rect.left, rect.top, rect.right, rect.bottom)


class ScreenCapture:
    """Captures screenshots of specific windows on Windows."""

    def __init__(self, temp_dir: Optional[str] = None):
        self._temp_dir = temp_dir or tempfile.mkdtemp(prefix="dfagent_")
        os.makedirs(self._temp_dir, exist_ok=True)

    def capture_window(self, hwnd) -> Optional[np.ndarray]:
        """
        Capture a screenshot of a specific window.

        Tries PrintWindow first (works for occluded windows),
        falls back to PIL.ImageGrab (simpler, broader compat).

        Args:
            hwnd: Window handle (int or ctypes HWND)

        Returns:
            RGB numpy array (HWC, uint8) or None if capture fails
        """
        if not IS_WINDOWS:
            logger.warning("Window capture not available on this platform")
            return None

        hwnd_int = int(hwnd)

        # Strategy 1: PrintWindow (captures occluded windows)
        try:
            img = self._capture_printwindow(hwnd_int)
            if img is not None:
                return img
        except Exception as e:
            logger.debug(f"PrintWindow failed, trying ImageGrab: {e}")

        # Strategy 2: PIL.ImageGrab (simplest, broadest compat)
        try:
            img = self._capture_imagegrab(hwnd_int)
            if img is not None:
                return img
        except Exception as e:
            logger.error(f"ImageGrab also failed: {e}")

        return None

    def _capture_printwindow(self, hwnd: int) -> Optional[np.ndarray]:
        """Capture window using PrintWindow API (handles occluded windows)."""
        coords = _get_window_rect(hwnd)
        if coords is None:
            return None
        left, top, right, bottom = coords
        width = right - left
        height = bottom - top

        if width <= 0 or height <= 0:
            logger.warning(f"Invalid window dimensions: {width}x{height}")
            return None

        # Create device contexts (all handles are c_void_p, universal)
        hwnd_dc = _user32.GetWindowDC(hwnd)
        if not hwnd_dc:
            return None

        mfc_dc = _gdi32.CreateCompatibleDC(hwnd_dc)
        bitmap = _gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
        old_obj = _gdi32.SelectObject(mfc_dc, bitmap)

        # PrintWindow: flag 2 = PW_RENDERFULLCONTENT
        _user32.PrintWindow(hwnd, mfc_dc, 2)

        # Read pixel data via GetDIBits
        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = width
        bi.biHeight = -height  # negative = top-down
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(width * height * 4)

        _gdi32.GetDIBits(mfc_dc, bitmap, 0, height, buf, ctypes.byref(bi), 0)

        # Cleanup (reverse order)
        _gdi32.SelectObject(mfc_dc, old_obj)
        _gdi32.DeleteObject(bitmap)
        _gdi32.DeleteDC(mfc_dc)
        _user32.ReleaseDC(hwnd, hwnd_dc)

        # Convert BGRA -> RGB
        img = np.frombuffer(buf, dtype=np.uint8).reshape(height, width, 4)
        img_rgb = img[:, :, :3][:, :, ::-1].copy()

        # Sanity check: all-black image means PrintWindow didn't render
        if img_rgb.max() == 0:
            logger.debug("PrintWindow returned all-black image, falling back")
            return None

        return img_rgb

    def _capture_imagegrab(self, hwnd: int) -> Optional[np.ndarray]:
        """Capture window region using PIL.ImageGrab (simple bbox crop)."""
        from PIL import ImageGrab

        coords = _get_window_rect(hwnd)
        if coords is None:
            return None
        left, top, right, bottom = coords
        if right <= left or bottom <= top:
            return None

        # Bring window to front so it's visible for ImageGrab
        try:
            _user32.SetForegroundWindow(hwnd)
            import time
            time.sleep(0.1)  # brief pause for window to render
        except Exception:
            pass

        img = ImageGrab.grab(bbox=(left, top, right, bottom))
        return np.array(img)  # PIL returns RGB directly

    def capture_full_screen(self) -> Optional[np.ndarray]:
        """
        Fallback: capture the full primary screen.
        Use only when window handle is unavailable.
        """
        if not IS_WINDOWS:
            logger.warning("Screen capture not available on this platform")
            return None

        try:
            from PIL import ImageGrab
            img = ImageGrab.grab()
            return np.array(img)
        except Exception:
            pass

        try:
            import mss
            with mss.mss() as sct:
                monitor = sct.monitors[1]
                screenshot = sct.grab(monitor)
                img = np.array(screenshot)[:, :, :3][:, :, ::-1].copy()
                return img
        except ImportError:
            logger.error("Neither PIL nor mss available for screen capture")
            return None

    def cleanup(self) -> None:
        """Remove temporary screenshot files."""
        if self._temp_dir and os.path.exists(self._temp_dir):
            import shutil
            shutil.rmtree(self._temp_dir, ignore_errors=True)

    @staticmethod
    def is_available() -> bool:
        return IS_WINDOWS
