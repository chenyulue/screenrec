"""Tests for the real microphone audio path (audio seam, session, encoder).

The microphone capture itself is exercised against an injected fake
stream, so no PortAudio or real mic is needed. The encoder's two-stage
video+audio muxing is exercised against the real ffmpeg binary.
"""

import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from screenrec.audio import AudioFormat, AudioSource, MicAudioSource
from screenrec.capture import Monitor, MonitorTable, WindowRect, WindowSource
from screenrec.encoder import (
    AudioSink,
    FfmpegAudioMuxer,
    FfmpegFrameEncoder,
    FrameEncoder,
    MuxStep,
)
from screenrec.session import DefaultRecordingSession, SessionOutcome

_ONE_MONITOR_TABLE = MonitorTable(
    all_screen=Monitor(0, 0, 1920, 1080),
    monitors=(Monitor(0, 0, 1920, 1080),),
)

AUDIO_FORMAT = AudioFormat(8000, 1)  # small rate keeps test chunks tiny


class _NeverFailsSource(WindowSource):
    """Capture source that produces frames indefinitely."""

    def grab(self) -> bytes:
        return b"\x00" * 16

    def capture_rect(self) -> WindowRect:
        return WindowRect(0, 0, 4, 4)

    def monitors(self) -> MonitorTable:
        return _ONE_MONITOR_TABLE


class _RecordingEncoder(FrameEncoder):
    """Records pushed frames; tracks finalize/abort."""

    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.finalized = False
        self.aborted = False

    def push(self, frame: bytes) -> None:
        self.frames.append(frame)

    def finalize(self) -> None:
        self.finalized = True

    def abort(self) -> None:
        self.aborted = True


class _RecordingMuxer(AudioSink, MuxStep):
    """Records pushed audio chunks; ``used`` tracks whether any arrived."""

    def __init__(self) -> None:
        self.audio: list[bytes] = []

    @property
    def used(self) -> bool:
        return bool(self.audio)

    def push_audio(self, chunk: bytes) -> None:
        self.audio.append(chunk)

    def mux(self, video_tmp: Path, output: str) -> None:
        pass

    def abort(self) -> None:
        pass


class _FakeStream:
    """Records lifecycle calls; the test drives the capture callback."""

    def __init__(self, callback) -> None:
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def close(self) -> None:
        self.closed = True


def _mic_with_fake_stream() -> tuple[MicAudioSource, list[_FakeStream]]:
    streams: list[_FakeStream] = []

    def factory(callback):
        stream = _FakeStream(callback)
        streams.append(stream)
        return stream

    return MicAudioSource(stream_factory=factory), streams


def test_mic_start_opens_and_starts_the_stream() -> None:
    mic, streams = _mic_with_fake_stream()
    mic.start()
    assert len(streams) == 1
    assert streams[0].started
    assert mic.sample() is None


def test_mic_captured_chunks_are_sampled_in_order() -> None:
    mic, streams = _mic_with_fake_stream()
    mic.start()
    chunks = [b"\x11" * 8, b"\x22" * 8]
    for chunk in chunks:
        streams[0].callback(chunk, 8, None, None)
    assert mic.sample() == chunks[0]
    assert mic.sample() == chunks[1]
    assert mic.sample() is None


def test_mic_stop_closes_stream_and_halts_capture() -> None:
    mic, streams = _mic_with_fake_stream()
    mic.start()
    mic.stop()
    assert streams[0].stopped and streams[0].closed
    streams[0].callback(b"\x33" * 8, 8, None, None)  # after stop: ignored
    assert mic.sample() is None


def test_mic_start_failure_raises_clear_error() -> None:
    def factory(callback):
        raise OSError("PortAudio library not found")

    mic = MicAudioSource(stream_factory=factory)
    with pytest.raises(RuntimeError, match="microphone capture unavailable"):
        mic.start()


class _ScriptedAudio(AudioSource):
    """Returns queued chunks one per pull, then None."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def sample(self) -> bytes | None:
        return self._chunks.pop(0) if self._chunks else None


class _TailAudio(AudioSource):
    """Nothing ready during the run; chunks appear once stop is called."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def sample(self) -> bytes | None:
        if not self._stopped:
            return None
        return self._chunks.pop(0) if self._chunks else None


def _run_session(
    session: DefaultRecordingSession, timeout: float = 10.0
) -> SessionOutcome:
    """Drive the session to its stop and return the outcome."""
    outcome: list[SessionOutcome] = []
    t = threading.Thread(target=lambda: outcome.append(session.run()), daemon=True)
    t.start()
    t.join(timeout=timeout)
    assert not t.is_alive(), f"session did not stop within {timeout}s"
    return outcome[0]


def test_session_starts_and_stops_the_audio_source() -> None:
    audio = _ScriptedAudio([])
    encoder = _RecordingEncoder()
    session = DefaultRecordingSession(
        _NeverFailsSource(), encoder, 30, 0.1, audio=audio
    )
    outcome = _run_session(session)
    assert outcome.status == "graceful"
    assert audio.started and audio.stopped


def test_session_feeds_audio_chunks_to_muxer() -> None:
    chunks = [b"\x01" * 4, b"\x02" * 4, b"\x03" * 4]
    audio = _ScriptedAudio(chunks)
    encoder = _RecordingEncoder()
    muxer = _RecordingMuxer()
    session = DefaultRecordingSession(
        _NeverFailsSource(), encoder, 30, 0.2, audio=audio, muxer=muxer
    )
    outcome = _run_session(session)
    assert outcome.status == "graceful"
    assert muxer.audio == chunks
    assert encoder.finalized


def test_session_drains_audio_tail_on_stop() -> None:
    # Chunks that arrive only after the stop request must still reach the
    # muxer, so the tail of the recording is not lost.
    chunks = [b"\x01" * 4] * 20
    audio = _TailAudio(chunks)
    encoder = _RecordingEncoder()
    muxer = _RecordingMuxer()
    session = DefaultRecordingSession(
        _NeverFailsSource(), encoder, 30, 0.1, audio=audio, muxer=muxer
    )
    outcome = _run_session(session)
    assert outcome.status == "graceful"
    assert muxer.audio == chunks
    assert encoder.finalized


needs_ffprobe = pytest.mark.skipif(
    shutil.which("ffprobe") is None, reason="ffprobe is not installed"
)
needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


def _ffprobe_audio_codec(path: Path) -> str:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None, "ffprobe is not installed"
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ffprobe could not read {path}: {result.stderr}"
    return result.stdout.strip()


def _ffprobe_video_frames(path: Path) -> int:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None, "ffprobe is not installed"
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ffprobe could not decode {path}: {result.stderr}"
    return int(result.stdout.strip())


@needs_ffprobe
@needs_ffmpeg
def test_encoder_muxes_audio_into_output(tmp_path: Path) -> None:
    output = tmp_path / "mux.mp4"
    muxer = FfmpegAudioMuxer(AUDIO_FORMAT, str(output))
    encoder = FfmpegFrameEncoder(32, 32, 10, str(output), muxer=muxer)
    frame = bytes(32 * 32 * 4)
    for _ in range(5):
        encoder.push(frame)
    for _ in range(5):
        muxer.push_audio(b"\x00" * 1600)  # 0.5 s total: matches the video
    encoder.finalize()

    assert output.is_file()
    assert _ffprobe_audio_codec(output) == "aac"
    assert _ffprobe_video_frames(output) == 5
    assert not list(tmp_path.glob(".*"))  # temps cleaned up


@needs_ffprobe
@needs_ffmpeg
def test_encoder_without_audio_chunks_stays_video_only(tmp_path: Path) -> None:
    output = tmp_path / "noaudio.mp4"
    muxer = FfmpegAudioMuxer(AUDIO_FORMAT, str(output))
    encoder = FfmpegFrameEncoder(32, 32, 10, str(output), muxer=muxer)
    for _ in range(3):
        encoder.push(bytes(32 * 32 * 4))
    encoder.finalize()
    assert output.is_file()
    assert _ffprobe_audio_codec(output) == ""  # no audio stream
    assert _ffprobe_video_frames(output) == 3
    assert not list(tmp_path.glob(".*"))


@needs_ffprobe
@needs_ffmpeg
def test_encoder_abort_with_audio_retains_partial_output(tmp_path: Path) -> None:
    output = tmp_path / "partial.mp4"
    muxer = FfmpegAudioMuxer(AUDIO_FORMAT, str(output))
    encoder = FfmpegFrameEncoder(32, 32, 10, str(output), muxer=muxer)
    encoder.push(bytes(32 * 32 * 4))
    muxer.push_audio(b"\x00" * 400)
    encoder.abort()

    # The stage-1 intermediate is retained at the output path; temps are gone.
    assert output.is_file()
    assert _ffprobe_video_frames(output) >= 1
    assert not list(tmp_path.glob(".*"))
