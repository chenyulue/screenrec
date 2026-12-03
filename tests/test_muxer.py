"""Focused tests for the AudioSink/MuxStep seam (candidate-2 deepening).

The seam under test is ``encoder.muxer``: the audio-muxing boundary that the
frame-encoding module composes. No real audio source is needed; the ffmpeg
mux pass is exercised against the real ffmpeg binary where noted. The contract
asserted:

- ``NullAudioMuxer`` is never used and all methods are no-ops;
- ``FfmpegAudioMuxer`` tracks ``used`` and owns the audio temp file's lifecycle;
- the encoder delegates to ``mux`` when audio was used and promotes the
  video-only intermediate otherwise.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from screenrec.audio import AudioFormat
from screenrec.encoder import (
    AudioSink,
    FfmpegAudioMuxer,
    FfmpegFrameEncoder,
    MuxStep,
    NullAudioMuxer,
)
from screenrec.encoder.ffmpeg import child_isolation_kwargs

AUDIO_FORMAT = AudioFormat(8000, 1)

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


class _FakeMuxer(AudioSink, MuxStep):
    """Records the mux decision; ``used`` controls the encoder's finalize branch."""

    def __init__(self, used: bool = False) -> None:
        self._used = used
        self.muxed: list[tuple[Path, str]] = []
        self.aborted = False

    @property
    def used(self) -> bool:
        return self._used

    def push_audio(self, chunk: bytes) -> None:
        return

    def mux(self, video_tmp: Path, output: str) -> None:
        self.muxed.append((video_tmp, output))

    def abort(self) -> None:
        self.aborted = True


def test_null_muxer_is_never_used_and_noop() -> None:
    muxer = NullAudioMuxer()

    assert muxer.used is False
    muxer.push_audio(b"chunk")
    assert muxer.used is False
    assert muxer.mux(Path("v.mp4"), "out.mp4") is None
    assert muxer.abort() is None


def test_ffmpeg_muxer_tracks_used_and_appends(tmp_path: Path) -> None:
    output = tmp_path / "out.mp4"
    muxer = FfmpegAudioMuxer(AUDIO_FORMAT, str(output))

    assert muxer.used is False
    muxer.push_audio(b"\x00" * 8)
    assert muxer.used is True

    audio_tmp = tmp_path / ".out.mp4.audio.raw"
    if muxer._audio_file is not None:
        muxer._audio_file.flush()
    assert audio_tmp.read_bytes() == b"\x00" * 8


def test_ffmpeg_muxer_abort_removes_audio_tmp(tmp_path: Path) -> None:
    output = tmp_path / "out.mp4"
    muxer = FfmpegAudioMuxer(AUDIO_FORMAT, str(output))
    muxer.push_audio(b"\x00" * 8)

    audio_tmp = tmp_path / ".out.mp4.audio.raw"
    assert audio_tmp.exists()

    muxer.abort()

    assert not audio_tmp.exists()


@needs_ffmpeg
def test_encoder_finalize_muxes_when_audio_used(tmp_path: Path) -> None:
    output = tmp_path / "out.mp4"
    muxer = _FakeMuxer(used=True)
    encoder = FfmpegFrameEncoder(32, 32, 30, str(output), muxer=muxer)
    encoder.push(bytes(32 * 32 * 4))

    encoder.finalize()

    assert muxer.muxed == [(encoder._video_tmp, str(output))]
    assert not encoder._video_tmp.exists()  # video temp cleaned up


@needs_ffmpeg
def test_encoder_finalize_renames_when_no_audio(tmp_path: Path) -> None:
    output = tmp_path / "out.mp4"
    muxer = _FakeMuxer(used=False)
    encoder = FfmpegFrameEncoder(32, 32, 30, str(output), muxer=muxer)
    encoder.push(bytes(32 * 32 * 4))

    encoder.finalize()

    assert muxer.muxed == []
    assert output.is_file()  # video-only intermediate promoted to the output


def test_child_isolation_kwargs_shields_ffmpeg_from_ctrl_c() -> None:
    """The ffmpeg child must be isolated from the console's interrupt signal.

    Without isolation Ctrl+C reaches ffmpeg (same process group), rupturing
    the encoding pipe and turning a graceful stop into a fatal one.
    """
    kwargs = child_isolation_kwargs()
    if sys.platform == "win32":
        assert kwargs == {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        assert kwargs == {"start_new_session": True}


def test_adapters_satisfy_both_role_interfaces() -> None:
    """One adapter, two roles: each implementation is an AudioSink and a MuxStep."""
    adapters = [FfmpegAudioMuxer(AUDIO_FORMAT, "unused.mp4"), NullAudioMuxer()]
    for adapter in adapters:
        assert isinstance(adapter, AudioSink)
        assert isinstance(adapter, MuxStep)
