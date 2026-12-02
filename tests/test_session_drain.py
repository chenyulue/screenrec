"""Focused tests for the session's audio-drain policy (candidate-1 deepening).

The seam under test is ``DefaultRecordingSession._drain_audio``: the single
owner of the audio-to-encoder drain invariant. A fake ``AudioSource`` and a
fake ``FrameEncoder`` are injected via the constructor; no threads, no ffmpeg,
no platform. Three invariants are asserted directly:

- every captured chunk reaches the encoder (drain-to-empty);
- a single push error fails fast: the drain stops and the session error is set;
- the drain ignores ``_stop_event``, so the tail captured before a stop is
  never lost.
"""

from screenrec.audio import AudioSource
from screenrec.capture import WindowRect, WindowSource
from screenrec.encoder import FrameEncoder
from screenrec.session import DefaultRecordingSession


class _ChunkAudioSource(AudioSource):
    """Yields a fixed list of chunks, then ``None`` once the source is empty."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    def sample(self) -> bytes | None:
        if self._chunks:
            return self._chunks.pop(0)
        return None


class _DrainEncoder(FrameEncoder):
    """Records audio chunks; raises on the ``fail_after``-th push."""

    def __init__(self, fail_after: int | None = None) -> None:
        self._fail_after = fail_after
        self._n = 0
        self.audio: list[bytes] = []

    def push(self, frame: bytes) -> None:
        pass  # not exercised by _drain_audio

    def push_audio(self, chunk: bytes) -> None:
        self._n += 1
        if self._fail_after is not None and self._n > self._fail_after:
            raise RuntimeError("encoder rejected audio chunk")
        self.audio.append(chunk)

    def finalize(self) -> None:
        pass

    def abort(self) -> None:
        pass


class _DummySource(WindowSource):
    """Minimal capture source; not exercised by _drain_audio."""

    def grab(self) -> bytes:
        return b"\x00" * 16

    def capture_rect(self) -> WindowRect:
        return WindowRect(0, 0, 4, 4)

    def monitors(self) -> list[dict]:
        return []


def _session(audio: AudioSource, encoder: FrameEncoder) -> DefaultRecordingSession:
    return DefaultRecordingSession(_DummySource(), encoder, fps=30, audio=audio)


def test_drain_pushes_every_chunk() -> None:
    audio = _ChunkAudioSource([b"a", b"b", b"c"])
    encoder = _DrainEncoder()
    session = _session(audio, encoder)

    session._drain_audio()

    assert encoder.audio == [b"a", b"b", b"c"]
    assert session._error is None


def test_drain_fails_fast_on_push_error() -> None:
    audio = _ChunkAudioSource([b"a", b"b", b"c", b"d"])
    encoder = _DrainEncoder(fail_after=1)  # raise on the 2nd chunk
    session = _session(audio, encoder)

    session._drain_audio()

    assert encoder.audio == [b"a"], "drain must stop at the first push error"
    assert session._error is not None
    assert "rejected audio chunk" in str(session._error)


def test_drain_ignores_stop_event_so_tail_is_not_lost() -> None:
    """The drain must not check ``_stop_event``: the tail captured before a
    stop still reaches the encoder (candidate-1 invariant)."""
    audio = _ChunkAudioSource([b"a", b"b"])
    encoder = _DrainEncoder()
    session = _session(audio, encoder)
    session._stop_event.set()  # a stop is already requested

    session._drain_audio()

    assert encoder.audio == [b"a", b"b"]
    assert session._error is None
