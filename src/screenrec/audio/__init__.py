"""Audio module: the audio input boundary (per GLOSSARY, ticket 05).

Part of the package layout per ADR 0002. The module owns the audio data
seam the recording session pulls from, and ships two implementations:

- ``NoopAudioSource``: v1's default, producing no audio, so recordings stay
  pure video when ``--audio`` is not given.
- ``MicAudioSource``: real microphone capture via PortAudio (the
- ``MicAudioSource``: real microphone capture via PortAudio (the
  ``sounddevice`` package), Windows-only, backgrounded into a bounded queue so the
  session's per-frame pull never blocks on the mic.

The session calls ``start`` once at session start and ``stop`` at session
end; ``sample`` is the data seam, returning the next captured chunk (raw
s16le PCM) or ``None`` when nothing is ready.
"""

import queue
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

DEFAULT_SAMPLE_RATE = 44100
DEFAULT_CHANNELS = 2


@dataclass(frozen=True)
class AudioFormat:
    """The PCM format of an audio source: sample rate and channel count."""

    sample_rate: int
    channels: int


class AudioStream(Protocol):
    """The minimal stream surface ``MicAudioSource`` needs (PortAudio or a fake)."""

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...


class AudioSource(ABC):
    """A source of audio data for the recording pipeline.

    The recording session pulls ``sample`` from it once per frame (draining
    whatever is ready) and calls ``start``/``stop`` around the recording.
    Sources that need no setup inherit the no-op ``start``/``stop``.
    """

    @abstractmethod
    def sample(self) -> bytes | None:
        """Return the next audio chunk, or ``None`` when nothing is ready."""
        ...

    def start(self) -> None:
        """Begin producing audio. Default no-op for sources needing no setup."""

    def stop(self) -> None:
        """Stop producing audio. Default no-op for sources needing no setup."""


class NoopAudioSource(AudioSource):
    """No-op stub: recordings without ``--audio`` stay pure video."""

    def sample(self) -> bytes | None:
        return None


class MicAudioSource(AudioSource):
    """Microphone capture via PortAudio, backgrounded into a bounded queue.

    The capture stream runs in its own callback thread; ``sample`` pops
    captured chunks without blocking. When the queue is full the newest
    chunk is dropped, keeping the recorded audio from lagging behind real
    time. Chunks are raw s16le PCM matching ``AudioFormat``.

    ``stream_factory`` is the test seam: it receives the capture callback
    and returns a stream object with ``start``/``stop``/``close``; the
    default builds a real ``sounddevice.InputStream`` (imported lazily, so
    the module loads on hosts without PortAudio). Only available on Windows:
    ``sounddevice`` ships no usable Linux build, so microphone capture is a
    Windows-only feature.
    """

    def __init__(
        self,
        device: int | str | None = None,
        audio_format: AudioFormat | None = None,
        stream_factory: Callable[[Callable], AudioStream] | None = None,
    ) -> None:
        self._format = audio_format or AudioFormat(
            DEFAULT_SAMPLE_RATE, DEFAULT_CHANNELS
        )
        self._device = device
        self._stream_factory = stream_factory or self._open_stream
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=8)
        self._stop_event = threading.Event()
        self._stream: AudioStream | None = None

    def _open_stream(self, callback: Callable) -> AudioStream:
        import sys

        if sys.platform != "win32":
            raise RuntimeError("microphone capture is only available on Windows")

        import sounddevice as sd

        return sd.InputStream(
            samplerate=self._format.sample_rate,
            channels=self._format.channels,
            dtype="int16",
            device=self._device,
            callback=callback,
        )

    def start(self) -> None:
        if self._stream is not None:
            return
        try:
            self._stream = self._stream_factory(self._on_audio)
            self._stream.start()
        except OSError as exc:
            raise RuntimeError(f"microphone capture unavailable: {exc}") from exc

    def _on_audio(self, indata: Any, frames: int, time: Any, status: Any) -> None:
        if self._stop_event.is_set():
            return
        with suppress(queue.Full):
            self._queue.put_nowait(bytes(indata))

    def sample(self) -> bytes | None:
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return None

    def stop(self) -> None:
        self._stop_event.set()
        stream, self._stream = self._stream, None
        if stream is not None:
            with suppress(Exception):
                stream.stop()
                stream.close()
