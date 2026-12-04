"""Capture module: the capture backend boundary (per ADR 0002).

Owns the mss wrapper and the platform-specific window-resolution abstraction
that the rest of the pipeline consumes frames from. Fullscreen, region, and
window capture sources are implemented against this boundary.
"""

import ctypes
import sys
from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import dataclass

import mss
from mss.base import MSS
from mss.screenshot import ScreenShot

from screenrec.capture.cursor import CursorAnnotator
from screenrec.capture.cursor.platform import current_cursor, mss_composites_cursor


def _open_mss(cursor_highlight: bool) -> MSS:
    """Open an mss instance with cursor compositing where the platform supports it.

    ``with_cursor`` is a Linux-only mss feature; passing it on other
    platforms raises a DeprecationWarning from mss.
    """
    if mss_composites_cursor():
        return mss.mss(with_cursor=cursor_highlight)
    return mss.mss()


@dataclass(frozen=True)
class WindowRect:
    """A window's bounding rectangle on the virtual screen."""

    left: int
    top: int
    width: int
    height: int


@dataclass(frozen=True)
class Monitor:
    """A rectangular display area on the virtual screen (GLOSSARY: monitor).

    A value object parsed once from the capture backend's monitor table, so
    that no consumer of the capture boundary sees the backend's raw dict
    shape.
    """

    left: int
    top: int
    width: int
    height: int


@dataclass(frozen=True)
class MonitorTable:
    """The virtual screen's monitor layout (GLOSSARY: monitor table).

    ``all_screen`` is the virtual full-screen dummy entry; ``monitors`` holds
    the real displays. The backend's index-0 convention is absorbed here,
    behind the capture boundary.
    """

    all_screen: Monitor
    monitors: tuple[Monitor, ...]


def _monitor_table(raw: list[dict]) -> MonitorTable:
    """Parse mss monitor dicts into a ``MonitorTable`` (pure, testable).

    Index 0 of the mss monitor list is the virtual full-screen dummy entry;
    the rest are the real displays, in enumeration order.
    """
    if not raw:
        raise ValueError("capture backend reported no monitors")
    return MonitorTable(
        all_screen=Monitor(
            raw[0]["left"], raw[0]["top"], raw[0]["width"], raw[0]["height"]
        ),
        monitors=tuple(
            Monitor(m["left"], m["top"], m["width"], m["height"]) for m in raw[1:]
        ),
    )


class WindowSource(ABC):
    """A source of raw screen frames for the recording pipeline."""

    # Window rectangle painted out of every frame. The recording session
    # syncs it via ``sync_exclude`` before the capture thread starts, and may
    # live-update it as the preview window is dragged — the capture thread
    # reads whatever value is current on each frame.
    _exclude: WindowRect | None = None

    def sync_exclude(self, rect: WindowRect | None) -> None:
        """Sync the window rectangle to erase from every frame.

        Idempotent: the erase is only rewired when the rect actually changes,
        so callers may sync on every tick without redundant state churn.
        Passing None clears the erase.
        """
        if rect == self._exclude:
            return
        self._exclude = rect

    @property
    def width(self) -> int:
        """Frame width in pixels, derived from the captured rect."""
        return self.capture_rect().width

    @property
    def height(self) -> int:
        """Frame height in pixels, derived from the captured rect."""
        return self.capture_rect().height

    @abstractmethod
    def grab(self) -> bytes:
        """Capture and return one raw frame."""
        ...

    @abstractmethod
    def capture_rect(self) -> WindowRect:
        """The area of the virtual screen this source captures."""
        ...

    @abstractmethod
    def monitors(self) -> MonitorTable:
        """The virtual screen's monitor table."""
        ...


class _MssFrameSource(WindowSource):
    """Shared frame preparation for all mss-backed sources.

    Cursor annotation and preview-window erasure collapse into one
    ``prepare_frame`` step, so a new source cannot forget the erase that
    keeps the preview out of the recording.
    """

    # Set by each subclass once its captured rect is known.
    _annotator: CursorAnnotator

    def __init__(self, cursor_highlight: bool, *, sct: MSS | None = None) -> None:
        # Injected mss backend (tests supply a fake); opened for real by default.
        self._sct = sct if sct is not None else _open_mss(cursor_highlight)
        # Monitor geometry parsed once, at the capture boundary: the raw mss
        # dicts never leave this module.
        self._table = _monitor_table(self._sct.monitors)

    def monitors(self) -> MonitorTable:
        return self._table

    def _grab_dict(self, monitor: Monitor) -> dict:
        """Convert a ``Monitor`` value back to the mss grab dict at the grab
        edge — the only place a Monitor is rendered into the backend's raw
        shape."""
        return {
            "left": monitor.left,
            "top": monitor.top,
            "width": monitor.width,
            "height": monitor.height,
        }

    def prepare_frame(self, shot: ScreenShot) -> bytes:
        """Annotate the reused mss buffer in place, erase the excluded
        window, then hand the caller a private copy."""
        rect = self.capture_rect()
        frame = self._annotator.annotate(shot.raw)
        _erase_excluded_window(
            frame,
            rect.width,
            rect.height,
            rect.left,
            rect.top,
            self._exclude,
        )
        return bytes(frame)


def _erase_excluded_window(
    frame: bytearray,
    width: int,
    height: int,
    left: int,
    top: int,
    exclude: WindowRect | None,
) -> None:
    """Paint the excluded window's rectangle black, in place.

    The preview window sits on the screen being captured; without this the
    preview would show itself inside itself, a recursive preview. ``exclude``
    is the window's rect on the virtual screen (or None when there is
    nothing to exclude); its coordinates are mapped into the frame's local
    space and clipped to it.
    """
    if exclude is None:
        return
    x0 = max(exclude.left - left, 0)
    y0 = max(exclude.top - top, 0)
    x1 = min(exclude.left + exclude.width - left, width)
    y1 = min(exclude.top + exclude.height - top, height)
    if x0 >= x1 or y0 >= y1:
        return  # excluded window is outside the captured area
    for row in range(y0, y1):
        start = (row * width + x0) * 4
        frame[start : start + (x1 - x0) * 4] = b"\x00" * ((x1 - x0) * 4)


class FullscreenSource(_MssFrameSource):
    """mss-backed fullscreen capture for a single monitor (raw BGRA frames)."""

    def __init__(
        self,
        monitor: int = 1,
        cursor_highlight: bool = True,
        *,
        sct: MSS | None = None,
    ) -> None:
        super().__init__(cursor_highlight, sct=sct)
        table = self._table
        # The table hides the backend's index-0 virtual dummy: real displays
        # are table.monitors, numbered from 1.
        if not 1 <= monitor <= len(table.monitors):
            raise ValueError(
                f"monitor {monitor} is out of range: 1..{len(table.monitors)}"
            )
        self._monitor = table.monitors[monitor - 1]
        self._annotator = CursorAnnotator(
            self._monitor.width,
            self._monitor.height,
            current_cursor,
            left=self._monitor.left,
            top=self._monitor.top,
            enabled=cursor_highlight,
        )

    def grab(self) -> bytes:
        return self.prepare_frame(self._sct.grab(self._grab_dict(self._monitor)))

    def capture_rect(self) -> WindowRect:
        """The recorded monitor's rect on the virtual screen."""
        monitor = self._monitor
        return WindowRect(monitor.left, monitor.top, monitor.width, monitor.height)


class RegionSource(_MssFrameSource):
    """mss-backed capture of an arbitrary rectangular region (raw BGRA frames)."""

    def __init__(
        self,
        rect: WindowRect,
        cursor_highlight: bool = True,
        *,
        sct: MSS | None = None,
    ) -> None:
        super().__init__(cursor_highlight, sct=sct)
        if rect.width <= 0 or rect.height <= 0:
            raise ValueError(
                f"invalid region {rect.left},{rect.top},{rect.width},{rect.height}: "
                "width and height must be positive"
            )
        virtual = self._table.all_screen
        if (
            rect.left < virtual.left
            or rect.top < virtual.top
            or rect.left + rect.width > virtual.left + virtual.width
            or rect.top + rect.height > virtual.top + virtual.height
        ):
            raise ValueError(
                f"invalid region {rect.left},{rect.top},{rect.width},{rect.height}: "
                "region is outside the screen bounds"
            )
        self._rect = {
            "left": rect.left,
            "top": rect.top,
            "width": rect.width,
            "height": rect.height,
        }
        self._annotator = CursorAnnotator(
            rect.width,
            rect.height,
            current_cursor,
            left=rect.left,
            top=rect.top,
            enabled=cursor_highlight,
        )

    def grab(self) -> bytes:
        return self.prepare_frame(self._sct.grab(self._rect))

    def capture_rect(self) -> WindowRect:
        """The captured region's rect on the virtual screen."""
        return WindowRect(
            self._rect["left"],
            self._rect["top"],
            self._rect["width"],
            self._rect["height"],
        )


def ensure_dpi_aware() -> None:
    """Make the process per-monitor DPI aware on Windows.

    Process-start setup step: ``GetWindowRect`` reports logical pixels in a
    DPI-unaware process, while mss captures physical pixels; at any display
    scaling other than 100% window rects are then misaligned with the
    captured frames. Call once at process start, before any window-rect
    query (``list_windows``/``find_window``).
    """
    if sys.platform == "win32":
        with suppress(OSError):
            # PROCESS_PER_MONITOR_DPI_AWARE
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
