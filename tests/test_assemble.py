"""In-process unit tests for the CLI assembly seam (assemble).

The wiring decisions (which source, which encoder, output path, preview) are
tested by monkeypatching the heavy constructors, so no display, mss or ffmpeg
is needed — the subprocess end-to-end tests stay as the real-platform layer.
"""

import argparse
import signal
import sys
from importlib import import_module
from typing import cast

import pytest

from screenrec.audio import AudioFormat
from screenrec.capture import Monitor, MonitorTable, WindowRect
from screenrec.capture.window_matching import WindowMatch
from screenrec.cli.main import _install_stop_signal_handlers, assemble, build_parser
from screenrec.encoder import FfmpegAudioMuxer, NullAudioMuxer
from screenrec.session import DefaultRecordingSession

_ONE_MONITOR_TABLE = MonitorTable(
    all_screen=Monitor(0, 0, 1920, 1080),
    monitors=(Monitor(0, 0, 1920, 1080),),
)


class _FakeSource:
    """Answers the geometry assemble queries without a real display."""

    def __init__(self, *args, **kwargs):
        self.width = 100
        self.height = 100

    def capture_rect(self):
        return WindowRect(0, 0, 100, 100)

    def monitors(self):
        return _ONE_MONITOR_TABLE


class _FakeFullscreenSource(_FakeSource):
    pass


class _FakeRegionSource(_FakeSource):
    pass


class _FakeFfmpegEncoder:
    def __init__(self, *args, **kwargs):
        self.args = args


class _FakeNoopEncoder:
    def __init__(self, *args, **kwargs):
        self.args = args


class _FakePreview:
    def __init__(self, *args, **kwargs):
        self.args = args


def _patch(monkeypatch, tmp_path):
    # import_module: the package attribute "main" is the function, not the
    # module (cli/__init__.py rebinds it), so the string target would resolve
    # to the function and fail.
    cli_main = import_module("screenrec.cli.main")
    monkeypatch.setattr(cli_main, "FullscreenSource", _FakeFullscreenSource)
    monkeypatch.setattr(cli_main, "RegionSource", _FakeRegionSource)
    monkeypatch.setattr(cli_main, "FfmpegFrameEncoder", _FakeFfmpegEncoder)
    monkeypatch.setattr(cli_main, "NoopFrameEncoder", _FakeNoopEncoder)
    monkeypatch.setattr(cli_main, "OpenCvPreview", _FakePreview)
    monkeypatch.setattr(cli_main, "default_output_path", lambda: tmp_path / "rec.mp4")
    return cli_main


def _args(*argv: str) -> argparse.Namespace:
    return build_parser().parse_args(list(argv))


def test_assemble_fullscreen_default_wires_ffmpeg(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path)
    plan = assemble(_args())
    assert isinstance(plan.source, _FakeFullscreenSource)
    assert isinstance(plan.encoder, _FakeFfmpegEncoder)
    assert plan.output == tmp_path / "rec.mp4"
    assert plan.preview is None
    assert plan.preview_only is False


def test_assemble_region_source(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path)
    plan = assemble(_args("--region", "10,20,30,40"))
    assert isinstance(plan.source, _FakeRegionSource)


def test_assemble_window_source(monkeypatch, tmp_path) -> None:
    cli_main = _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli_main, "find_window", lambda title: WindowMatch(WindowRect(0, 0, 50, 50))
    )
    plan = assemble(_args("--window", "Title"))
    assert isinstance(plan.source, _FakeRegionSource)


def test_assemble_preview_only_uses_noop_encoder(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path)
    plan = assemble(_args("--preview-only"))
    assert isinstance(plan.encoder, _FakeNoopEncoder)
    assert plan.output is None
    assert plan.preview_only is True


def test_assemble_preview_constructs_preview(monkeypatch, tmp_path) -> None:
    _patch(monkeypatch, tmp_path)
    plan = assemble(_args("--preview"))
    assert isinstance(plan.preview, _FakePreview)


def test_assemble_invalid_source_raises(monkeypatch, tmp_path) -> None:
    cli_main = _patch(monkeypatch, tmp_path)

    class _BadRegionSource(_FakeRegionSource):
        def __init__(self, *args, **kwargs):
            raise ValueError("invalid region")

    monkeypatch.setattr(cli_main, "RegionSource", _BadRegionSource)
    with pytest.raises(ValueError, match="invalid region"):
        assemble(_args("--region", "0,0,10,10"))


def test_assemble_audio_wires_mic_and_muxer(monkeypatch, tmp_path) -> None:
    cli_main = _patch(monkeypatch, tmp_path)
    # Microphone capture is Windows-only: simulate win32 so the wiring test
    # runs on the Linux CI arm as well.
    monkeypatch.setattr(sys, "platform", "win32")
    captured: dict = {}

    class _FakeMic:
        def __init__(self, device=None, audio_format=None) -> None:
            captured["device"] = device
            captured["mic_format"] = audio_format

    class _CapturingEncoder:
        def __init__(self, *args, **kwargs) -> None:
            captured["muxer"] = kwargs.get("muxer")

    monkeypatch.setattr(cli_main, "MicAudioSource", _FakeMic)
    monkeypatch.setattr(cli_main, "FfmpegFrameEncoder", _CapturingEncoder)

    plan = assemble(_args("--audio", "--mic", "my mic"))

    assert captured["device"] == "my mic"
    assert captured["mic_format"] == AudioFormat(44100, 2)
    muxer = captured["muxer"]
    assert isinstance(muxer, FfmpegAudioMuxer)
    assert muxer._format == AudioFormat(44100, 2)
    assert plan.output == tmp_path / "rec.mp4"


def test_assemble_mic_implies_audio(monkeypatch, tmp_path) -> None:
    """Regression: --mic alone must wire mic audio, not be silently ignored.

    Specifying a mic device means the user wants mic audio, so it implies
    --audio even when --audio is left at its default (off).
    """
    cli_main = _patch(monkeypatch, tmp_path)
    # Microphone capture is Windows-only: simulate win32 so the wiring test
    # runs on the Linux CI arm as well.
    monkeypatch.setattr(sys, "platform", "win32")
    captured: dict = {}

    class _FakeMic:
        def __init__(self, device=None, audio_format=None) -> None:
            captured["device"] = device
            captured["mic_format"] = audio_format

    class _CapturingEncoder:
        def __init__(self, *args, **kwargs) -> None:
            captured["muxer"] = kwargs.get("muxer")

    monkeypatch.setattr(cli_main, "MicAudioSource", _FakeMic)
    monkeypatch.setattr(cli_main, "FfmpegFrameEncoder", _CapturingEncoder)

    plan = assemble(_args("--mic", "my mic"))
    assert captured["device"] == "my mic"
    assert captured["mic_format"] == AudioFormat(44100, 2)
    assert isinstance(captured["muxer"], FfmpegAudioMuxer)
    assert plan.output == tmp_path / "rec.mp4"


def test_assemble_audio_rejected_off_windows(monkeypatch, tmp_path) -> None:
    """Microphone capture is Windows-only: --audio/--mic fail fast elsewhere.

    The sounddevice dependency is a Windows-only install, so on Linux the
    audio flags must be rejected at assembly time with a clear error instead
    of failing later on a missing import.
    """
    _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ValueError, match="only supported on Windows"):
        assemble(_args("--audio"))
    with pytest.raises(ValueError, match="only supported on Windows"):
        assemble(_args("--mic", "my mic"))


def test_assemble_default_wires_no_audio(monkeypatch, tmp_path) -> None:
    cli_main = _patch(monkeypatch, tmp_path)
    captured: dict = {}

    class _CapturingEncoder:
        def __init__(self, *args, **kwargs) -> None:
            captured["muxer"] = kwargs.get("muxer")

    monkeypatch.setattr(cli_main, "FfmpegFrameEncoder", _CapturingEncoder)

    assemble(_args())

    assert isinstance(captured["muxer"], NullAudioMuxer)


def test_install_stop_signal_handlers_routes_ctrl_c_to_request_stop(
    monkeypatch,
) -> None:
    """Ctrl+C and SIGTERM must trigger a graceful stop via request_stop.

    Regression: Ctrl+C used to raise KeyboardInterrupt and, because ffmpeg
    shared the process group, killed ffmpeg — yielding a fatal partial stop.
    Routing the signals through request_stop makes them behave like q/Enter.
    """

    class _StopStub:
        def __init__(self) -> None:
            self.stopped = False

        def request_stop(self) -> None:
            self.stopped = True

    stub = _StopStub()
    registered: dict = {}

    def fake_signal(sig, handler):
        registered[sig] = handler

    monkeypatch.setattr(signal, "signal", fake_signal)
    _install_stop_signal_handlers(cast(DefaultRecordingSession, stub))
    assert signal.SIGINT in registered
    assert signal.SIGTERM in registered
    registered[signal.SIGINT](signal.SIGINT, None)
    assert stub.stopped
    registered[signal.SIGTERM](signal.SIGTERM, None)
    assert stub.stopped
