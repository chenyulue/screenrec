"""Unit tests for the cursor platform trackers (cursor.platform).

Both trackers are exercised with injected fakes: the X11 tracker with a fake
libX11, and the Windows tracker with fake win32 dependencies, so the logic
(X11 root-window query / BadWindow guard; win32 bitmap capture and its failure
modes) is tested without a real display — the failure mode that was invisible
when the display cache was a bare module global with no injection hook.
"""

import ctypes
from typing import cast

from screenrec.capture.cursor.platform import (
    CURSOR_SIZE,
    WinCursor,
    X11Cursor,
    _correct_monochrome_alpha,
)


class _FakeX11:
    """Stands in for the libX11 ctypes library."""

    def __init__(self, root_win=1, found=True, position=(10, 20)) -> None:
        self._root_win = root_win
        self._found = found
        self._position = position
        self.xquery_calls = 0

    def XDefaultRootWindow(self, display: int) -> int:
        return self._root_win

    def XQueryPointer(
        self, display, win, root, child, root_x, root_y, win_x, win_y, mask
    ) -> int:
        self.xquery_calls += 1
        if self._found:
            root_x._obj.value = self._position[0]
            root_y._obj.value = self._position[1]
            return 1
        return 0


def _cursor(fake: _FakeX11, display: int = 123) -> X11Cursor:
    return X11Cursor(library=cast(ctypes.CDLL, fake), display=display)


def test_x11_returns_cursor_position() -> None:
    fake = _FakeX11(root_win=1, found=True, position=(10, 20))
    assert _cursor(fake).position() == (10, 20)


def test_x11_bad_window_guard_returns_none() -> None:
    """root_win == 0 (NULL window) is rejected before XQueryPointer is called."""
    fake = _FakeX11(root_win=0)
    assert _cursor(fake).position() is None
    assert fake.xquery_calls == 0


def test_x11_query_not_found_returns_none() -> None:
    fake = _FakeX11(root_win=1, found=False)
    assert _cursor(fake).position() is None


def test_x11_no_display_returns_none() -> None:
    """An injected library with display 0 reports no display."""
    fake = _FakeX11(root_win=1)
    assert X11Cursor(library=cast(ctypes.CDLL, fake), display=0).position() is None


def test_x11_close_resets_the_cache() -> None:
    cursor = _cursor(_FakeX11())
    cursor.position()
    cursor.close()
    assert cursor._library is None
    assert cursor._display == 0


class _FakeWin32Gui:
    """Stands in for the pywin32 module (position query)."""

    def __init__(self, position: tuple[int, int] = (10, 20)) -> None:
        self._position = position

    def GetCursorPos(self) -> tuple[int, int]:
        return self._position


class _FakeUser32:
    """Stands in for the win32 user32 DLL (cursor info + DC lifecycle)."""

    def __init__(
        self,
        cursor_info_ok: bool = True,
        hcursor: int = 1,
        icon_info_ok: bool = True,
        hotspot: tuple[int, int] = (5, 5),
        hbm_color: int = 1,
    ) -> None:
        self._cursor_info_ok = cursor_info_ok
        self._hcursor = hcursor
        self._icon_info_ok = icon_info_ok
        self._hotspot = hotspot
        self._hbm_color = hbm_color

    def GetCursorInfo(self, arg) -> int:
        if not self._cursor_info_ok:
            return 0
        arg._obj.hCursor = self._hcursor
        return 1

    def GetDC(self, _) -> int:
        return 0

    def DrawIcon(self, *_) -> int:
        return 1

    def GetIconInfo(self, hcursor, arg) -> int:
        if not self._icon_info_ok:
            return 0
        arg._obj.xHotspot = self._hotspot[0]
        arg._obj.yHotspot = self._hotspot[1]
        arg._obj.hbmColor = self._hbm_color
        return 1

    def ReleaseDC(self, *_) -> int:
        return 1


class _FakeGdi32:
    """Stands in for the win32 gdi32 DLL (bitmap render + read-back)."""

    def __init__(self, pixels: bytes, getdibits_rows: int = CURSOR_SIZE) -> None:
        self._pixels = pixels
        self._getdibits_rows = getdibits_rows

    def CreateCompatibleDC(self, _) -> int:
        return 2

    def CreateCompatibleBitmap(self, *_) -> int:
        return 3

    def SelectObject(self, *_) -> int:
        return 0

    def GetDIBits(self, memdc, bitmap, first_row, rows, pixels, bmi, color) -> int:
        ctypes.memmove(pixels, self._pixels, len(self._pixels))
        return self._getdibits_rows

    def DeleteDC(self, *_) -> int:
        return 1


def _win_cursor(win32gui, user32, gdi32) -> WinCursor:
    return WinCursor(win32gui=win32gui, user32=user32, gdi32=gdi32)


def test_win_captures_position_and_image() -> None:
    win32gui = _FakeWin32Gui(position=(10, 20))
    user32 = _FakeUser32(hcursor=1, hotspot=(5, 5), hbm_color=1)
    pixels = b"\x11\x22\x33\x44" * (CURSOR_SIZE * CURSOR_SIZE)
    gdi32 = _FakeGdi32(pixels)

    position, image = _win_cursor(win32gui, user32, gdi32).capture()

    assert position == (10, 20)
    assert image is not None
    assert image.width == CURSOR_SIZE
    assert image.height == CURSOR_SIZE
    assert image.hotspot == (5, 5)
    assert image.pixels == pixels


def test_win_no_cursor_handle_returns_position_only() -> None:
    win32gui = _FakeWin32Gui(position=(10, 20))
    user32 = _FakeUser32(hcursor=0)
    gdi32 = _FakeGdi32(b"")

    position, image = _win_cursor(win32gui, user32, gdi32).capture()

    assert position == (10, 20)
    assert image is None


def test_win_getcursorinfo_fails_returns_position_only() -> None:
    win32gui = _FakeWin32Gui(position=(10, 20))
    user32 = _FakeUser32(cursor_info_ok=False)
    gdi32 = _FakeGdi32(b"")

    position, image = _win_cursor(win32gui, user32, gdi32).capture()

    assert position == (10, 20)
    assert image is None


def test_win_getdibits_fails_returns_position_only() -> None:
    win32gui = _FakeWin32Gui(position=(10, 20))
    user32 = _FakeUser32(hcursor=1)
    gdi32 = _FakeGdi32(b"", getdibits_rows=0)

    position, image = _win_cursor(win32gui, user32, gdi32).capture()

    assert position == (10, 20)
    assert image is None


def test_win_monochrome_alpha_is_corrected() -> None:
    win32gui = _FakeWin32Gui(position=(10, 20))
    user32 = _FakeUser32(hcursor=1, hbm_color=0)
    # Pixel 0 is black (alpha stays 0); pixel 1 is white (alpha -> 255).
    pixels = bytearray(CURSOR_SIZE * CURSOR_SIZE * 4)
    pixels[4:8] = b"\xff\xff\xff\x00"
    gdi32 = _FakeGdi32(bytes(pixels))

    position, image = _win_cursor(win32gui, user32, gdi32).capture()

    assert position == (10, 20)
    assert image is not None
    assert image.pixels[3] == 0  # black pixel: alpha unchanged
    assert image.pixels[7] == 255  # white pixel: alpha derived


def test_correct_monochrome_alpha() -> None:
    data = bytearray(8)
    data[4:8] = b"\xff\xff\xff\x00"
    corrected = _correct_monochrome_alpha(bytes(data))
    assert corrected[3] == 0
    assert corrected[7] == 255
