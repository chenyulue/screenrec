"""Shared ffmpeg integration vocabulary (per ADR 0002, deepening #7).

Both stages of the encoding pipeline — the stage-1 raw-frame pipe in
``encoder`` and the stage-2 audio mux pass in ``encoder.muxer`` — invoke
ffmpeg, so the vocabulary they share lives here with a single owner: the
pipeline error type, the child-process isolation policy, and the binary
resolution. Neither the frame encoder nor the muxer imports the other to
obtain these, and neither imports ``imageio_ffmpeg`` directly.
"""

import subprocess
import sys

from imageio_ffmpeg import get_ffmpeg_exe

__all__ = ["EncoderError", "child_isolation_kwargs", "get_ffmpeg_exe"]


class EncoderError(RuntimeError):
    """Raised when the ffmpeg encoding pipeline fails."""


def child_isolation_kwargs() -> dict:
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
