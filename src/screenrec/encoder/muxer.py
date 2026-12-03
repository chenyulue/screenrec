"""Audio muxing: the audio-to-output seam of the encoding pipeline.

Owns the second stage of the two-stage pipeline: raw s16le audio chunks from
the audio abstraction are appended to a temporary file, and ``mux`` runs a
second ffmpeg pass that copies the stage-1 video and encodes the audio into
the final output. The frame-encoding module composes this seam; it never knows
about audio (candidate-2 deepening). The seam is split into two role
interfaces — ``AudioSink`` (the push surface the recording session sees) and
``MuxStep`` (the finalization surface the frame-encoding module drives) — so
each caller is typed against exactly the half it uses.
"""

import subprocess
from abc import ABC, abstractmethod
from contextlib import suppress
from pathlib import Path
from typing import IO

from screenrec.audio import AudioFormat
from screenrec.encoder.ffmpeg import (
    EncoderError,
    child_isolation_kwargs,
    get_ffmpeg_exe,
)


class AudioSink(ABC):
    """The audio data surface the recording session pushes into.

    The session drains captured audio chunks into the sink; it knows nothing
    about muxing or finalization.
    """

    @abstractmethod
    def push_audio(self, chunk: bytes) -> None:
        """Append one raw s16le PCM chunk to the audio capture file."""
        ...


class MuxStep(ABC):
    """The finalization surface the frame-encoding module drives.

    The encoder reads ``used`` to decide whether to run the second pass
    (``mux``) or simply promote the stage-1 video as the output, and calls
    ``abort`` on the fatal-stop path.
    """

    @property
    @abstractmethod
    def used(self) -> bool:
        """Whether any audio chunk has been pushed."""
        ...

    @abstractmethod
    def mux(self, video_tmp: Path, output: str) -> None:
        """Run the second ffmpeg pass: copy the video, encode the audio."""
        ...

    @abstractmethod
    def abort(self) -> None:
        """Tear down without muxing; best-effort, must not raise."""
        ...


class FfmpegAudioMuxer(AudioSink, MuxStep):
    """Two-stage audio muxing via a second ffmpeg pass.

    Owns the raw s16le audio temp file. ``push_audio`` appends chunks and
    marks the stream used; ``mux`` runs the second pass (``-c:v copy``) and
    removes the audio temp; ``abort`` removes the audio temp without muxing.
    """

    def __init__(self, audio_format: AudioFormat, output: str) -> None:
        self._format = audio_format
        self._audio_tmp: Path = Path(output).parent / f".{Path(output).name}.audio.raw"
        self._audio_file: IO[bytes] | None = None
        self._used = False

    @property
    def used(self) -> bool:
        return self._used

    def push_audio(self, chunk: bytes) -> None:
        audio_file = self._audio_file
        if audio_file is None:
            audio_file = open(self._audio_tmp, "ab")
            self._audio_file = audio_file
        audio_file.write(chunk)
        self._used = True

    def mux(self, video_tmp: Path, output: str) -> None:
        if self._audio_file is not None:
            self._audio_file.close()
            self._audio_file = None
        cmd = [
            get_ffmpeg_exe(),
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(video_tmp),
            "-f",
            "s16le",
            "-ar",
            str(self._format.sample_rate),
            "-ac",
            str(self._format.channels),
            "-i",
            str(self._audio_tmp),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            output,
        ]
        result = subprocess.run(cmd, capture_output=True, **child_isolation_kwargs())
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            raise EncoderError(
                f"ffmpeg audio mux exited with code {result.returncode}: {detail}"
            )
        self._cleanup_audio()

    def abort(self) -> None:
        if self._audio_file is not None:
            with suppress(OSError):
                self._audio_file.close()
            self._audio_file = None
        self._cleanup_audio()

    def _cleanup_audio(self) -> None:
        with suppress(OSError):
            self._audio_tmp.unlink()


class NullAudioMuxer(AudioSink, MuxStep):
    """No-op muxer for recordings without audio.

    All methods are no-ops; ``used`` is always ``False``, so the frame-encoding
    module promotes the video-only intermediate as the output.
    """

    @property
    def used(self) -> bool:
        return False

    def push_audio(self, chunk: bytes) -> None:
        return

    def mux(self, video_tmp: Path, output: str) -> None:
        return

    def abort(self) -> None:
        return
