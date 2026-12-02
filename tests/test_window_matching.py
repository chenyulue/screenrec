"""Focused tests for the window-matching seam (candidate-3 deepening).

The seam under test is ``screenrec.capture.window_matching``: locating and
enumerating on-screen windows. The platform-independent pure logic (wmctrl
output parsing, first-match selection and warning) is exercised directly, no
display or window manager needed.
"""

import pytest

from screenrec.capture import WindowRect
from screenrec.capture.window_matching import _first_match, _parse_wmctrl_output


def test_parse_wmctrl_output_extracts_titles_and_rects() -> None:
    """wmctrl -lG lines: window-id desktop-id x y width height host title."""
    text = (
        "0x00100003 0 10 20 300 400 host1 My Window\n"
        "0x00100004 0 -5 -5 1920 1080 host2 Second\n"
    )
    assert _parse_wmctrl_output(text) == [
        ("My Window", WindowRect(10, 20, 300, 400)),
        ("Second", WindowRect(-5, -5, 1920, 1080)),
    ]


def test_parse_wmctrl_output_skips_malformed_lines() -> None:
    """Short lines and non-numeric coordinates are skipped."""
    text = (
        "short line\n"
        "0x00100003 0 not-a-number 20 300 400 host bad coords\n"
        "0x00100005 0 7 8 9 10 host Valid Window\n"
    )
    assert _parse_wmctrl_output(text) == [("Valid Window", WindowRect(7, 8, 9, 10))]


def test_first_match_takes_first_and_warns_on_multiple() -> None:
    matches = [WindowRect(0, 0, 10, 10), WindowRect(20, 20, 10, 10)]
    match = _first_match(matches, "win")
    assert match.rect == matches[0]
    assert match.warning is not None and "2 windows match" in match.warning


def test_first_match_no_warning_when_unique() -> None:
    match = _first_match([WindowRect(0, 0, 10, 10)], "win")
    assert match.warning is None


def test_first_match_raises_when_nothing_matches() -> None:
    with pytest.raises(ValueError, match="no window matches"):
        _first_match([], "win")
