"""Focused tests for the monitor-table value seam (deepening #6).

The raw mss monitor dicts are parsed into a ``MonitorTable`` at the capture
boundary, and a ``Monitor`` value is rendered back into the mss grab dict at
the grab edge. These tests pin both conversions — and the index-0
convention hiding behind the seam — without a real display.
"""

from typing import cast

import pytest
from mss.base import MSS

from screenrec.capture import (
    FullscreenSource,
    Monitor,
    MonitorTable,
    WindowRect,
    _monitor_table,
)


def _monitor_dict(left: int, top: int, width: int, height: int) -> dict:
    """One mss-style monitor dict (the backend's raw shape)."""
    return {"left": left, "top": top, "width": width, "height": height}


_RAW_TWO = [
    _monitor_dict(0, 0, 3840, 1080),  # index 0: virtual full-screen dummy
    _monitor_dict(0, 0, 1920, 1080),
    _monitor_dict(1920, 0, 1920, 1080),
]


class _FakeSct:
    """Stands in for the mss instance: raw monitor dicts, records grab rects."""

    def __init__(self, monitors: list[dict]) -> None:
        self.monitors = monitors
        self.grabbed: list[dict] = []

    def grab(self, rect: dict):
        self.grabbed.append(rect)

        class _Shot:
            raw = bytearray(b"\x00" * 16)

        return _Shot()


def test_monitor_table_hides_index_zero_as_all_screen() -> None:
    """Index 0 becomes ``all_screen``; the rest are the real monitors."""
    table = _monitor_table(_RAW_TWO)
    assert table.all_screen == Monitor(0, 0, 3840, 1080)
    assert table.monitors == (
        Monitor(0, 0, 1920, 1080),
        Monitor(1920, 0, 1920, 1080),
    )


def test_monitor_table_rejects_empty_backend_table() -> None:
    with pytest.raises(ValueError, match="no monitors"):
        _monitor_table([])


def test_fullscreen_source_numbers_real_monitors_from_one() -> None:
    """Monitor numbering starts at 1 over the real monitors, not the dummy."""
    sct = _FakeSct(_RAW_TWO)
    source = FullscreenSource(2, cursor_highlight=False, sct=cast(MSS, sct))
    assert source.capture_rect() == WindowRect(1920, 0, 1920, 1080)
    # monitors() hands the value-typed table across the interface.
    assert source.monitors() == _monitor_table(_RAW_TWO)


def test_fullscreen_source_out_of_range_monitor_raises() -> None:
    sct = _FakeSct(_RAW_TWO)
    with pytest.raises(ValueError, match="out of range: 1..2"):
        FullscreenSource(3, cursor_highlight=False, sct=cast(MSS, sct))


def test_grab_renders_monitor_value_to_mss_dict_at_the_edge() -> None:
    """grab() renders the Monitor value back into the mss grab dict."""
    sct = _FakeSct(_RAW_TWO)
    source = FullscreenSource(2, cursor_highlight=False, sct=cast(MSS, sct))
    source.grab()
    assert sct.grabbed == [{"left": 1920, "top": 0, "width": 1920, "height": 1080}]


def test_monitor_and_monitortable_are_frozen_values() -> None:
    """The value types are immutable, so tables can be shared across threads."""
    monitor = Monitor(0, 0, 1920, 1080)
    table = MonitorTable(all_screen=monitor, monitors=(monitor,))
    with pytest.raises(Exception):
        monitor.width = 1  # type: ignore[misc]
    assert table.monitors[0] is monitor
