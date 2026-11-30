"""Native window behavior for the HTML title bar; no drawing occurs here.

Browser pointer events forward edge resizing and maximize hover to Windows.
The subclass retains native frame styles for Snap while leaving all pixels to HTML.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import logging


def hit_test(x: int, y: int, width: int, height: int, border: int,
             title: int, button: int, maximized: bool) -> int:
    if not maximized:
        left, right = x < border, x >= width - border
        top, bottom = y < border, y >= height - border
        if top:
            return 13 if left else 14 if right else 12
        if bottom:
            return 16 if left else 17 if right else 15
        if left or right:
            return 10 if left else 11
    if y < title:
        offset = width - 1 - x
        if offset <= button:
            return 20  # HTCLOSE
        if offset <= 2 * button:
            return 9   # HTMAXBUTTON: Windows owns maximize and Snap Layouts.
        if offset <= 3 * button:
            return 8   # HTMINBUTTON
        return 2       # HTCAPTION: native move loop, double click and Snap.
    return 1           # HTCLIENT


class _MonitorInfo(C.Structure):
    _fields_ = [("size", W.DWORD), ("monitor", W.RECT), ("work", W.RECT), ("flags", W.DWORD)]


class NativeFrame:
    def __init__(self, hwnd: int):
        self.hwnd = hwnd
        self.user = C.WinDLL("user32", use_last_error=True)
        self.comctl = C.WinDLL("comctl32", use_last_error=True)
        self.dwm = C.WinDLL("dwmapi", use_last_error=True)
        self.callback_type = C.WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM, C.c_size_t, C.c_size_t)
        # Every pointer-sized handle/result is declared explicitly for 64-bit Python.
        definitions = [
            (self.dwm, "DwmSetWindowAttribute", C.c_long, [W.HWND, W.DWORD, C.c_void_p, W.DWORD]),
            (self.user, "GetWindowLongPtrW", C.c_ssize_t, [W.HWND, C.c_int]),
            (self.user, "SetWindowLongPtrW", C.c_ssize_t, [W.HWND, C.c_int, C.c_ssize_t]),
            (self.user, "SetWindowPos", W.BOOL, [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]),
            (self.user, "GetAsyncKeyState", C.c_short, [C.c_int]),
            (self.user, "ReleaseCapture", W.BOOL, []),
            (self.user, "GetCursorPos", W.BOOL, [C.POINTER(W.POINT)]),
            (self.user, "SendMessageW", C.c_ssize_t, [W.HWND, W.UINT, W.WPARAM, W.LPARAM]),
            (self.user, "GetWindowRect", W.BOOL, [W.HWND, C.POINTER(W.RECT)]),
            (self.user, "GetDpiForWindow", W.UINT, [W.HWND]),
            (self.user, "IsZoomed", W.BOOL, [W.HWND]),
            (self.user, "DefWindowProcW", C.c_ssize_t, [W.HWND, W.UINT, W.WPARAM, W.LPARAM]),
            (self.user, "MonitorFromWindow", W.HANDLE, [W.HWND, W.DWORD]),
            (self.user, "GetMonitorInfoW", W.BOOL, [W.HANDLE, C.POINTER(_MonitorInfo)]),
            (self.comctl, "SetWindowSubclass", W.BOOL, [W.HWND, self.callback_type, C.c_size_t, C.c_size_t]),
            (self.comctl, "RemoveWindowSubclass", W.BOOL, [W.HWND, self.callback_type, C.c_size_t]),
            (self.comctl, "DefSubclassProc", C.c_ssize_t, [W.HWND, W.UINT, W.WPARAM, W.LPARAM]),
        ]
        for library, name, result, arguments in definitions:
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments
        self.callback = self.callback_type(self._proc)
        if not self.comctl.SetWindowSubclass(hwnd, self.callback, 1, 0):
            raise C.WinError(C.get_last_error())
        self.style = self.user.GetWindowLongPtrW(hwnd, -16)
        # Caption + thick frame + system menu + min/max flags enable native Snap.
        self.user.SetWindowLongPtrW(hwnd, -16, self.style | 0x00CF0000)
        # Let DWM clip the actual HWND, not just the inner HTML rectangle.
        # Windows automatically removes this rounding when maximized or snapped.
        corner = C.c_int(2)  # DWMWCP_ROUND (Windows 11)
        self.dwm.DwmSetWindowAttribute(hwnd, 33, C.byref(corner), C.sizeof(corner))
        border_color = W.DWORD(0x483c38)
        self.dwm.DwmSetWindowAttribute(hwnd, 34, C.byref(border_color), C.sizeof(border_color))
        self.user.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0037)  # FRAMECHANGED, no move/size/activate/z-order

    def metrics(self):
        scale = (self.user.GetDpiForWindow(self.hwnd) or 96) / 96
        maximized = bool(self.user.IsZoomed(self.hwnd))
        return (0 if maximized else round(6 * scale), round(43 * scale), round(44 * scale), scale, maximized)

    def resize(self, edge: int):
        if edge not in range(1, 9) or self.user.IsZoomed(self.hwnd):
            return
        if self.user.GetAsyncKeyState(1) & 0x8000:
            self.user.ReleaseCapture()
            self.user.SendMessageW(self.hwnd, 0x0112, 0xF000 | edge, 0)

    def snap_hover(self, active: bool):
        if active:
            point = W.POINT()
            self.user.GetCursorPos(C.byref(point))
            position = (point.x & 0xffff) | ((point.y & 0xffff) << 16)
            self.user.DefWindowProcW(self.hwnd, 0x00A0, 9, position)
        else:
            self.user.DefWindowProcW(self.hwnd, 0x02A2, 0, 0)

    def _proc(self, hwnd, message, wparam, lparam, subclass_id, data):
        try:
            if message == 0x0083:  # WM_NCCALCSIZE; first RECT also covers NCCALCSIZE_PARAMS.
                rect = C.cast(lparam, C.POINTER(W.RECT)).contents
                border, title, _, _, maximized = self.metrics()
                if maximized:
                    info = _MonitorInfo()
                    info.size = C.sizeof(info)
                    if self.user.GetMonitorInfoW(self.user.MonitorFromWindow(hwnd, 2), C.byref(info)):
                        rect.left, rect.top, rect.right, rect.bottom = info.work.left, info.work.top, info.work.right, info.work.bottom
                return 0
            if message == 0x0084:  # WM_NCHITTEST; screen coordinates are signed (negative monitors).
                rect = W.RECT()
                self.user.GetWindowRect(hwnd, C.byref(rect))
                x, y = C.c_short(lparam & 0xFFFF).value - rect.left, C.c_short((lparam >> 16) & 0xFFFF).value - rect.top
                border, title, button, _, maximized = self.metrics()
                return hit_test(x, y, rect.right - rect.left, rect.bottom - rect.top, border, title, button, maximized)
            if message == 0x0085:  # HTML paints the entire frame.
                return 0
            if message == 0x0086:
                return self.user.DefWindowProcW(hwnd, message, wparam, -1)
            if message == 0x0082:  # NCDESTROY: unhook before the HWND becomes invalid.
                self.comctl.RemoveWindowSubclass(hwnd, self.callback, subclass_id)
        except Exception:
            logging.exception("Custom window frame message failed")
        return self.comctl.DefSubclassProc(hwnd, message, wparam, lparam)


def install_native_frame(window) -> None:
    """Install on the WinForms UI thread and retain the callback for HWND lifetime."""
    from System import Action
    form = window.native
    def install():
        window._native_frame = NativeFrame(form.Handle.ToInt64())
    form.Invoke(Action(install))


def _drag_form(form, user32, cursor, normal_state, maximized_state) -> None:
    # The bridge runs asynchronously; ignore drags whose mouse button was released.
    if not user32.GetAsyncKeyState(0x01) & 0x8000:
        return
    if form.WindowState == maximized_state:
        bounds = form.Bounds
        horizontal = max(0, min(1, (cursor.X - bounds.Left) / bounds.Width))
        title_offset = max(0, min(cursor.Y - bounds.Top, round(36 * form.DeviceDpi / 96)))
        form.WindowState = normal_state
        # WinForms bounds and cursor coordinates both use physical pixels.
        form.Left = round(cursor.X - form.Width * horizontal)
        form.Top = cursor.Y - title_offset
    user32.ReleaseCapture()
    position = (cursor.X & 0xFFFF) | ((cursor.Y & 0xFFFF) << 16)
    # Let Windows own the move loop, including capture, snapping and mouse release.
    user32.SendMessageW(form.Handle.ToInt64(), 0x00A1, 2, position)


def start_window_drag(window) -> None:
    from System import Action
    from System.Windows.Forms import Cursor, FormWindowState

    user32 = C.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.argtypes = [C.c_int]
    user32.GetAsyncKeyState.restype = C.c_short
    user32.ReleaseCapture.argtypes = []
    user32.ReleaseCapture.restype = W.BOOL
    user32.SendMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    user32.SendMessageW.restype = C.c_ssize_t
    form = window.native
    form.Invoke(Action(lambda: _drag_form(
        form, user32, Cursor.Position, FormWindowState.Normal, FormWindowState.Maximized,
    )))


def resize_edge(window, edge: int) -> None:
    from System import Action
    window.native.Invoke(Action(lambda: window._native_frame.resize(edge)))


def snap_hover(window, active: bool) -> None:
    from System import Action
    window.native.Invoke(Action(lambda: window._native_frame.snap_hover(active)))
