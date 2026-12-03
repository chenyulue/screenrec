"""Focused tests for the shared ffmpeg seam (deepening #7).

The vocabulary both stages of the encoding pipeline share — the pipeline
error type, the child-process isolation policy, and the binary resolution —
lives in ``encoder.ffmpeg`` with a single owner. These tests pin that
vocabulary: the error type is one class shared by both stages, the isolation
policy branches per platform, and the binary resolution is callable.
"""

import sys

from screenrec.encoder import EncoderError as ReExportedEncoderError
from screenrec.encoder.ffmpeg import (
    EncoderError,
    child_isolation_kwargs,
    get_ffmpeg_exe,
)


def test_encoder_error_is_one_class_shared_by_both_stages() -> None:
    """The error type the frame encoder raises is the one the muxer raises."""
    assert ReExportedEncoderError is EncoderError
    assert issubclass(EncoderError, RuntimeError)


def test_child_isolation_kwargs_posix_branch(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert child_isolation_kwargs() == {"start_new_session": True}


def test_child_isolation_kwargs_win32_branch(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    import subprocess

    assert child_isolation_kwargs() == {
        "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
    }


def test_get_ffmpeg_exe_resolves_a_binary_path() -> None:
    exe = get_ffmpeg_exe()
    assert isinstance(exe, str)
    assert exe
