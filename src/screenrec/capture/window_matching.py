"""Window matching: locating and enumerating on-screen windows (GLOSSARY).

Owns the window-discovery boundary: enumerating top-level windows and locating
one by a title substring, across platforms (pygetwindow on Windows, wmctrl on
Linux X11). This is a sibling of the capture backend: it locates a window's
rectangle, which the capture module then records.
"""

import subprocess
import sys
from dataclasses import dataclass

from screenrec.capture import WindowRect


@dataclass(frozen=True)
class WindowMatch:
    """A located window: its bounding rect and an optional warning."""

    rect: WindowRect
    warning: str | None = None


def list_windows() -> list[tuple[str, WindowRect]]:
    """Enumerate all top-level windows as (title, bounding rect) pairs.

    Backs ``--list-windows`` so the user can pick a target for ``--window``.
    Platform-specific enumeration sits behind this boundary, same as
    ``find_window``, so callers never see platform differences.
    ``ensure_dpi_aware()`` must have run beforehand on Windows.
    """
    if sys.platform == "win32":
        return _list_windows_windows()
    return _list_windows_x11()


def find_window(title_substring: str) -> WindowMatch:
    """Locate the first window whose title contains the substring.

    Platform-specific window enumeration (pygetwindow on Windows, wmctrl on
    Linux X11) sits behind this boundary so callers never see platform
    differences. When several windows match, the first match is taken and a
    warning is returned.
    ``ensure_dpi_aware()`` must have run beforehand on Windows.
    """
    if sys.platform == "win32":
        return _find_window_windows(title_substring)
    return _find_window_x11(title_substring)


def _list_windows_windows() -> list[tuple[str, WindowRect]]:
    import pygetwindow

    return [
        (
            window.title,
            WindowRect(window.left, window.top, window.width, window.height),
        )
        for window in pygetwindow.getAllWindows()
        if (window.title or "").strip()
    ]


def _find_window_windows(title_substring: str) -> WindowMatch:
    matches = [
        rect
        for title, rect in _list_windows_windows()
        if title_substring.lower() in title.lower()
    ]
    return _first_match(matches, title_substring)


def _parse_wmctrl_output(text: str) -> list[tuple[str, WindowRect]]:
    """Parse ``wmctrl -lG`` output into (title, rect) pairs.

    Each line is: window-id desktop-id x y width height hostname title;
    lines with fewer fields or non-numeric coordinates are skipped.
    """
    # wmctrl -lG prints: window-id desktop-id x y width height hostname title.
    windows: list[tuple[str, WindowRect]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 8:
            continue
        _, _, left, top, width, height, _ = fields[:7]
        title = " ".join(fields[7:])
        if not title.strip():
            continue
        try:
            rect = WindowRect(int(left), int(top), int(width), int(height))
        except ValueError:
            continue
        windows.append((title, rect))
    return windows


def _list_windows_x11() -> list[tuple[str, WindowRect]]:
    try:
        result = subprocess.run(
            ["wmctrl", "-lG"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        raise ValueError(
            "wmctrl is not installed; required for window capture on Linux"
        ) from None
    if result.returncode != 0:
        raise ValueError(f"wmctrl failed: {result.stderr.strip()}")
    return _parse_wmctrl_output(result.stdout)


def _find_window_x11(title_substring: str) -> WindowMatch:
    matches = [
        rect
        for title, rect in _list_windows_x11()
        if title_substring.lower() in title.lower()
    ]
    return _first_match(matches, title_substring)


def _first_match(matches: list[WindowRect], title_substring: str) -> WindowMatch:
    if not matches:
        raise ValueError(f"no window matches title substring '{title_substring}'")
    return WindowMatch(
        matches[0], _multiple_match_warning(len(matches), title_substring)
    )


def _multiple_match_warning(count: int, title_substring: str) -> str | None:
    if count <= 1:
        return None
    return f"{count} windows match title substring '{title_substring}'; using the first"
