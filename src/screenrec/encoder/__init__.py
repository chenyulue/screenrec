"""Encoder module: the raw-frame to video-file boundary (per ADR 0002).

Owns the encoding pipeline that compresses raw frames captured by the
capture module into a video file, via an ffmpeg raw-frame pipe.

With ``audio_format`` set, the pipeline is two-stage: stage 1 encodes the
video into a temporary intermediate file while audio chunks are appended
to a raw s16le file; ``finalize`` then runs a second ffmpeg pass to mux
the audio in (``-c:v copy``). The split keeps the pipeline portable: a
single ffmpeg process cannot read video and audio from two pipes on
Windows, and a growing input file cannot serve as a live audio source.
``abort`` retains the stage-1 intermediate as the partial output.
"""

import subprocess
from abc import ABC, abstractmethod
from contextlib import suppress
from pathlib import Path
from typing import IO

from imageio_ffmpeg import get_ffmpeg_exe

from screenrec.audio import AudioFormat


class EncoderError(RuntimeError):
    """Raised when the ffmpeg encoding pipeline fails."""


class FrameEncoder(ABC):
    """Encodes raw captured frames into a video file."""

    @abstractmethod
    def push(self, frame: bytes) -> None:
        """Accept one raw frame for encoding."""
        ...

    @abstractmethod
    def finalize(self) -> None:
        """Finalize the output file so it is a complete, playable video."""
        ...

    @abstractmethod
    def abort(self) -> None:
        """Stop without finalizing, retaining whatever was written.

        Called on the fatal-stop path so the partial output is flushed
        deterministically instead of relying on process-exit timing
        (GLOSSARY: partial output). Implementations are best-effort and
        must not raise.
        """
        ...

    def push_audio(self, chunk: bytes) -> None:
        """Accept one audio chunk; encoders without audio support ignore it."""


class FfmpegFrameEncoder(FrameEncoder):
    """Feeds raw BGRA frames to an ffmpeg process over a pipe, writing MP4/H.264.

    With ``audio_format``, audio chunks go to a raw s16le file and are
    muxed into the output by a second ffmpeg pass at finalize (see the
    module docstring for why the pipeline is split).
    """

    def __init__(
        self,
        width: int,
        height: int,
        fps: int,
        output: str,
        audio_format: AudioFormat | None = None,
    ) -> None:
        self._output = output
        self._audio_format = audio_format
        self._audio_file: IO[bytes] | None = None
        self._audio_used = False
        if audio_format is not None:
            tmp = Path(output)
            self._video_tmp: Path | None = tmp.parent / f".{tmp.name}.video.mp4"
            self._audio_tmp: Path | None = tmp.parent / f".{tmp.name}.audio.raw"
            target = str(self._video_tmp)
        else:
            self._video_tmp = None
            self._audio_tmp = None
            target = output
        cmd = [
            get_ffmpeg_exe(),
            "-y",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgra",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            target,
        ]
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE
        )

    def push(self, frame: bytes) -> None:
        if self._proc.stdin is None:
            raise EncoderError("ffmpeg stdin is closed")
        try:
            self._proc.stdin.write(frame)
        except OSError as exc:
            raise EncoderError(f"ffmpeg stopped accepting frames: {exc}") from exc

    def push_audio(self, chunk: bytes) -> None:
        """Append one raw s16le PCM chunk to the audio capture file."""
        if self._audio_format is None or self._audio_tmp is None:
            return
        audio_file = self._audio_file
        if audio_file is None:
            audio_file = open(self._audio_tmp, "ab")
            self._audio_file = audio_file
        audio_file.write(chunk)
        self._audio_used = True

    def finalize(self) -> None:
        if self._audio_format is None:
            stderr = b""
            if self._proc.stdin is not None:
                with suppress(OSError):
                    self._proc.stdin.close()
            code = self._proc.wait()
            if self._proc.stderr is not None:
                stderr = self._proc.stderr.read()
            if code != 0:
                detail = stderr.decode(errors="replace").strip()
                raise EncoderError(f"ffmpeg exited with code {code}: {detail}")
            return

        if self._audio_file is not None:
            self._audio_file.close()
            self._audio_file = None
        self._wait_stage1()
        if self._audio_used:
            self._mux_audio()
        else:
            # No audio captured: the video-only intermediate is the output.
            video_tmp = self._video_tmp
            if video_tmp is not None:
                video_tmp.replace(self._output)
        self._cleanup_temps()

    def _wait_stage1(self) -> None:
        """Close stage 1's stdin, wait for it, and raise on failure."""
        if self._proc.stdin is not None:
            with suppress(OSError):
                self._proc.stdin.close()
        code = self._proc.wait()
        stderr = b""
        if self._proc.stderr is not None:
            stderr = self._proc.stderr.read()
        if code != 0:
            detail = stderr.decode(errors="replace").strip()
            raise EncoderError(f"ffmpeg exited with code {code}: {detail}")

    def _mux_audio(self) -> None:
        """Run the second ffmpeg pass: copy the video, encode the audio."""
        fmt = self._audio_format
        if fmt is None or self._video_tmp is None or self._audio_tmp is None:
            return  # only reachable with audio_format set
        cmd = [
            get_ffmpeg_exe(),
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(self._video_tmp),
            "-f",
            "s16le",
            "-ar",
            str(fmt.sample_rate),
            "-ac",
            str(fmt.channels),
            "-i",
            str(self._audio_tmp),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            self._output,
        ]
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            raise EncoderError(
                f"ffmpeg audio mux exited with code {result.returncode}: {detail}"
            )

    def _cleanup_temps(self) -> None:
        for path in (self._video_tmp, self._audio_tmp):
            if path is not None:
                with suppress(OSError):
                    path.unlink()

    def abort(self) -> None:
        """Close ffmpeg's stdin so it flushes and exits, retaining the
        partial output (GLOSSARY)."""
        if self._audio_file is not None:
            with suppress(OSError):
                self._audio_file.close()
            self._audio_file = None
        if self._proc.stdin is not None:
            with suppress(OSError):
                self._proc.stdin.close()
        with suppress(OSError):
            self._proc.wait()
        if self._video_tmp is not None:
            # Stage 1 produced a complete video-only file: retain it as the
            # partial output at the user's output path.
            with suppress(OSError):
                self._video_tmp.replace(self._output)

        self._cleanup_temps()  # drop the audio raw; the video is retained


class NoopFrameEncoder(FrameEncoder):
    """A FrameEncoder that discards every frame and finalizes trivially.

    Used by preview-only mode, which shows the capture live without writing
    a video file (ticket 07).
    """

    def push(self, frame: bytes) -> None:
        """Discard the frame; nothing is written."""
        return

    def finalize(self) -> None:
        """No output to finalize."""
        return

    def abort(self) -> None:
        """Nothing to abort; no output was ever written."""
        return
