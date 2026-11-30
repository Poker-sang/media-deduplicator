from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from photo_deduplicator.windowing import _drag_form
from photo_deduplicator.native_frame import hit_test, NativeFrame


class Form:
    DeviceDpi = 144
    Handle = SimpleNamespace(ToInt64=lambda: 0x100000001)

    def __init__(self, state="maximized", left=-1920, top=0):
        self._state = state
        self.Width = 1920 if state == "maximized" else 1280
        self.Left, self.Top = left, top
        self.Bounds = SimpleNamespace(Left=left, Top=top, Width=self.Width)

    @property
    def WindowState(self):
        return self._state

    @WindowState.setter
    def WindowState(self, state):
        self._state = state
        self.Width = 1280


class WindowDragTests(TestCase):
    def test_native_edges_and_caption_buttons(self):
        for position, expected in [((1, 1), 13), ((500, 1), 12), ((999, 1), 14),
                                   ((1, 400), 10), ((999, 400), 11), ((1, 799), 16),
                                   ((500, 799), 15), ((999, 799), 17),
                                   ((500, 20), 2), ((890, 20), 8), ((934, 20), 9), ((978, 20), 20),
                                   ((500, 100), 1)]:
            with self.subTest(position=position):
                self.assertEqual(hit_test(*position, 1000, 800, 6, 43, 44, False), expected)
        self.assertEqual(hit_test(1, 400, 1000, 800, 0, 43, 44, True), 1)

    def test_resize_uses_native_loop_only_while_pressed_and_not_maximized(self):
        frame = NativeFrame.__new__(NativeFrame)
        frame.hwnd = 0x100000001
        frame.user = Mock()
        frame.user.IsZoomed.return_value = False
        frame.user.GetAsyncKeyState.return_value = 0x8000
        frame.resize(8)
        frame.user.SendMessageW.assert_called_once_with(frame.hwnd, 0x112, 0xF008, 0)
        frame.user.SendMessageW.reset_mock()
        frame.resize(9)
        frame.user.GetAsyncKeyState.return_value = 0
        frame.resize(8)
        frame.user.GetAsyncKeyState.return_value = 0x8000
        frame.user.IsZoomed.return_value = True
        frame.resize(8)
        frame.user.SendMessageW.assert_not_called()

    def test_maximized_drag_restores_size_and_keeps_cursor_anchor_on_negative_monitor(self):
        form = Form()
        user32 = Mock()
        user32.GetAsyncKeyState.return_value = -32768
        cursor = SimpleNamespace(X=-480, Y=24)
        _drag_form(form, user32, cursor, "normal", "maximized")
        self.assertEqual(form.WindowState, "normal")
        self.assertEqual(form.Width, 1280)
        self.assertEqual((form.Left, form.Top), (-1440, 0))
        user32.ReleaseCapture.assert_called_once_with()
        user32.SendMessageW.assert_called_once_with(0x100000001, 0xA1, 2, (24 << 16) | (-480 & 0xFFFF))

    def test_normal_drag_preserves_size_and_position_for_native_move_loop(self):
        form = Form("normal", 200, 150)
        user32 = Mock()
        user32.GetAsyncKeyState.return_value = 0x8000
        _drag_form(form, user32, SimpleNamespace(X=500, Y=170), "normal", "maximized")
        self.assertEqual((form.WindowState, form.Width, form.Left, form.Top), ("normal", 1280, 200, 150))
        user32.SendMessageW.assert_called_once()

    def test_releasing_mouse_before_bridge_call_does_not_restore_or_start_move(self):
        form = Form()
        user32 = Mock()
        user32.GetAsyncKeyState.return_value = 0
        _drag_form(form, user32, SimpleNamespace(X=200, Y=24), "normal", "maximized")
        self.assertEqual(form.WindowState, "maximized")
        user32.ReleaseCapture.assert_not_called()
        user32.SendMessageW.assert_not_called()
