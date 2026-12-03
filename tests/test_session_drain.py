"""Focused tests for the session's audio-drain policy (candidate-1 deepening).

The seam under test is ``DefaultRecordingSession._drain_audio``: the single
owner of the audio-to-muxer drain invariant. A fake ``AudioSource`` and a
fake ``AudioSink``/``MuxStep`` are injected via the constructor; no threads, no ffmpeg,
no platform. Three invariants are asserted directly:

- every captured chunk reaches the muxer (drain-to-empty);
- a single push error fails fast: the drain stops and the session error is set;
- the drain ignores ``_stop_event``, so the tail captured before a stop is
  never lost.
"""

from pathlib import Path

from screenrec.audio import AudioSource
from screenrec.capture import Monitor, MonitorTable, WindowRect, WindowSource
from screenrec.encoder import AudioSink, MuxStep, NoopFrameEncoder
from screenrec.session import DefaultRecordingSession

_ONE_MONITOR_TABLE = MonitorTable(
    all_screen=Monitor(0, 0, 1920, 1080),
    monitors=(Monitor(0, 0, 1920, 1080),),
)


class _ChunkAudioSource(AudioSource):
    """Yields a fixed list of chunks, then ``None`` once the source is empty."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    def sample(self) -> bytes | None:
        if self._chunks:
            return self._chunks.pop(0)
        return None


class _DrainMuxer(AudioSink, MuxStep):
    """Records audio chunks; raises on the ``fail_after``-th push."""

    def __init__(self, fail_after: int | None = None) -> None:
        self._fail_after = fail_after
        self._n = 0
        self.audio: list[bytes] = []

    @property
    def used(self) -> bool:
        return bool(self.audio)

    def push_audio(self, chunk: bytes) -> None:
        self._n += 1
        if self._fail_after is not None and self._n > self._fail_after:
            raise RuntimeError("muxer rejected audio chunk")
        self.audio.append(chunk)

    def mux(self, video_tmp: Path, output: str) -> None:
        pass

    def abort(self) -> None:
        pass


class _DummySource(WindowSource):
    """Minimal capture source; not exercised by _drain_audio."""

    def grab(self) -> bytes:
        return b"\x00" * 16

    def capture_rect(self) -> WindowRect:
        return WindowRect(0, 0, 4, 4)

    def monitors(self) -> MonitorTable:
        return _ONE_MONITOR_TABLE


def _session(audio: AudioSource, muxer: AudioSink) -> DefaultRecordingSession:
    # The encoder is not exercised by _drain_audio; a no-op encoder stands in.
    return DefaultRecordingSession(
        _DummySource(), NoopFrameEncoder(), fps=30, audio=audio, muxer=muxer
    )


def test_drain_pushes_every_chunk() -> None:
    audio = _ChunkAudioSource([b"a", b"b", b"c"])
    muxer = _DrainMuxer()
    session = _session(audio, muxer)

    session._drain_audio()

    assert muxer.audio == [b"a", b"b", b"c"]
    assert session._error is None


def test_drain_fails_fast_on_push_error() -> None:
    audio = _ChunkAudioSource([b"a", b"b", b"c", b"d"])
    muxer = _DrainMuxer(fail_after=1)  # raise on the 2nd chunk
    session = _session(audio, muxer)

    session._drain_audio()

    assert muxer.audio == [b"a"], "drain must stop at the first push error"
    assert session._error is not None
    assert "rejected audio chunk" in str(session._error)


def test_drain_ignores_stop_event_so_tail_is_not_lost() -> None:
    """The drain must not check ``_stop_event``: the tail captured before a
    stop still reaches the muxer (candidate-1 invariant)."""
    audio = _ChunkAudioSource([b"a", b"b"])
    muxer = _DrainMuxer()
    session = _session(audio, muxer)
    session._stop_event.set()  # a stop is already requested

    session._drain_audio()

    assert muxer.audio == [b"a", b"b"]
    assert session._error is None


class _SinkOnly(AudioSink):
    """Implements only the push side — proves the session's dependency is the role."""

    def __init__(self) -> None:
        self.audio: list[bytes] = []

    def push_audio(self, chunk: bytes) -> None:
        self.audio.append(chunk)


def test_session_drain_depends_only_on_the_audio_sink_role() -> None:
    """The session is typed against AudioSink: a sink-only fake suffices."""
    audio = _ChunkAudioSource([b"a", b"b"])
    sink = _SinkOnly()
    session = _session(audio, sink)

    session._drain_audio()

    assert sink.audio == [b"a", b"b"]
    assert session._error is None
