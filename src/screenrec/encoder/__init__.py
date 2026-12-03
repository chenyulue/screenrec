"""Encoder module: the raw-frame to video-file boundary (per ADR 0002).

Owns the encoding pipeline that compresses raw frames captured by the
capture module into a video file, via an ffmpeg raw-frame pipe.

The audio half of the pipeline lives behind the ``AudioMuxer`` seam in
``encoder.muxer``: stage 1 encodes video into a temporary intermediate file,
and the muxer appends audio chunks to a raw s16le file and runs a second
ffmpeg pass to mux them into the output (``-c:v copy``). The split keeps the
pipeline portable: a single ffmpeg process cannot read video and audio from
two pipes on Windows, and a growing input file cannot serve as a live audio
source. ``abort`` retains the stage-1 intermediate as the partial output.
"""

import subprocess
import sys
from abc import ABC, abstractmethod
from contextlib import suppress
from pathlib import Path

from imageio_ffmpeg import get_ffmpeg_exe


class EncoderError(RuntimeError):
    """Raised when the ffmpeg encoding pipeline fails."""


def _child_isolation_kwargs() -> dict:
    """Process-group kwargs that keep a child ffmpeg out of the console's
    interrupt signal. Ctrl+C is delivered to the foreground process group;
    ffmpeg runs as a child in that group, so without isolation it also
    receives Ctrl+C and dies — rupturing the encoding pipe and turning a
    graceful Ctrl+C stop into a fatal one. A new process group (Windows) or
    session (POSIX) keeps ffmpeg alive so the session can finalize the MP4.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


# The audio-muxing seam is imported after ``EncoderError`` is defined so the
# muxer module can import it without a circular-import problem.
from screenrec.encoder.muxer import (  # noqa: E402
    AudioMuxer,
    FfmpegAudioMuxer,
    NullAudioMuxer,
)

__all__ = [
    "EncoderError",
    "FrameEncoder",
    "FfmpegFrameEncoder",
    "NoopFrameEncoder",
    "AudioMuxer",
    "FfmpegAudioMuxer",
    "NullAudioMuxer",
]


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


class FfmpegFrameEncoder(FrameEncoder):
    """Feeds raw BGRA frames to an ffmpeg process over a pipe, writing MP4/H.264.

    Stage 1 encodes video into a temporary intermediate file. The injected
    ``muxer`` owns the audio half: at finalize it either runs the second pass
    (``mux``) when audio was captured, or the video-only intermediate is
    promoted to the output. ``abort`` retains the intermediate as partial output.
    """

    def __init__(
        self,
        width: int,
        height: int,
        fps: int,
        output: str,
        muxer: AudioMuxer,
    ) -> None:
        self._output = output
        self._muxer = muxer
        tmp = Path(output)
        self._video_tmp: Path = tmp.parent / f".{tmp.name}.video.mp4"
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
            str(self._video_tmp),
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_child_isolation_kwargs(),
        )

    def push(self, frame: bytes) -> None:
        if self._proc.stdin is None:
            raise EncoderError("ffmpeg stdin is closed")
        try:
            self._proc.stdin.write(frame)
        except OSError as exc:
            raise EncoderError(f"ffmpeg stopped accepting frames: {exc}") from exc

    def finalize(self) -> None:
        self._wait_stage1()
        if self._muxer.used:
            self._muxer.mux(self._video_tmp, self._output)
        else:
            # No audio captured: the video-only intermediate is the output.
            with suppress(OSError):
                self._video_tmp.replace(self._output)
        self._cleanup_video()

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

    def _cleanup_video(self) -> None:
        with suppress(OSError):
            self._video_tmp.unlink()

    def abort(self) -> None:
        """Close ffmpeg's stdin so it flushes and exits, retaining the
        partial output (GLOSSARY)."""
        self._muxer.abort()
        if self._proc.stdin is not None:
            with suppress(OSError):
                self._proc.stdin.close()
        with suppress(OSError):
            self._proc.wait()
        # Stage 1 produced a complete video-only file: retain it as the
        # partial output at the user's output path.
        with suppress(OSError):
            self._video_tmp.replace(self._output)
        self._cleanup_video()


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
