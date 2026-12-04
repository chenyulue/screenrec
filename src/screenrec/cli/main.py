"""Argument parsing and entry point for the ``screenrec`` console command."""

import argparse
import signal
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from screenrec import __version__
from screenrec.audio import (
    DEFAULT_CHANNELS,
    DEFAULT_SAMPLE_RATE,
    AudioFormat,
    AudioSource,
    MicAudioSource,
    NoopAudioSource,
)
from screenrec.capture import (
    FullscreenSource,
    RegionSource,
    WindowRect,
    WindowSource,
    ensure_dpi_aware,
)
from screenrec.capture.window_matching import find_window, list_windows
from screenrec.encoder import (
    FfmpegAudioMuxer,
    FfmpegFrameEncoder,
    FrameEncoder,
    NoopFrameEncoder,
    NullAudioMuxer,
)
from screenrec.preview import OpenCvPreview, Preview, resolve_placement
from screenrec.session import DefaultRecordingSession


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="screenrec",
        description="Cross-platform screen recording CLI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--duration",
        type=float,
        metavar="S",
        help="Record for S seconds, then stop gracefully and finalize the MP4",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=30,
        choices=range(1, 61),
        metavar="F",
        help="Frame rate, 1-60 (default: 30)",
    )
    parser.add_argument(
        "--output",
        metavar="PATH",
        help="Output MP4 path (default: ./recordings/rec-YYYYMMDD-HHMMSS.mp4)",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--monitor",
        type=int,
        default=1,
        metavar="N",
        help="Monitor number to record (default: 1)",
    )
    selection.add_argument(
        "--region",
        type=_region_arg,
        metavar="x,y,w,h",
        help="Record a rectangular region of the screen at x,y with size w,h",
    )
    selection.add_argument(
        "--window",
        metavar="TITLE",
        help="Record the window whose title contains TITLE (region-grab semantics)",
    )
    parser.add_argument(
        "--list-windows",
        action="store_true",
        help="List all window titles, then exit (pick a --window TITLE from the list)",
    )
    parser.add_argument(
        "--cursor-highlight",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include the mouse cursor with a light-yellow highlight (default: on)",
    )
    parser.add_argument(
        "--preview",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Show a live preview window during recording (default: off)",
    )
    parser.add_argument(
        "--preview-only",
        action="store_true",
        help="Show the capture live in a preview window without writing a video file",
    )

    parser.add_argument(
        "--audio",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Record microphone audio alongside the video (Windows only, default: off)",
    )
    parser.add_argument(
        "--mic",
        metavar="DEVICE",
        help="Microphone device (index or name); implies --audio (Windows only)",
    )

    return parser


def _region_arg(value: str) -> WindowRect:
    """Parse --region x,y,w,h into a WindowRect."""
    parts = value.split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("expected x,y,w,h")
    try:
        left, top, width, height = map(int, parts)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected integers, got {value!r}") from None
    return WindowRect(left, top, width, height)


def default_output_path() -> Path:
    name = datetime.now().strftime("rec-%Y%m%d-%H%M%S.mp4")
    return Path("recordings") / name


def _stop_on_enter(session: DefaultRecordingSession) -> None:
    """Stop the session when the user presses Enter on stdin."""
    # stdin may be non-interactive: EOF, a closed pipe, or a captured test runner.
    with suppress(OSError, ValueError):
        for _ in sys.stdin:
            session.request_stop()
            break


def _install_stop_signal_handlers(session: DefaultRecordingSession) -> None:
    """Turn Ctrl+C (SIGINT) and SIGTERM into graceful stop requests.

    Without these, Ctrl+C raises KeyboardInterrupt and SIGTERM kills the
    process outright, so the MP4 is never finalized. Routing both through
    ``request_stop`` makes them behave like q/Enter: the session's loop
    exits normally and the encoder finalizes.
    """

    def _handler(signum: int, frame: object) -> None:
        session.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(ValueError, OSError, RuntimeError):
            signal.signal(sig, _handler)


@dataclass(frozen=True)
class RunPlan:
    """The assembled recording: everything ``main`` needs to run it."""

    source: WindowSource
    encoder: FrameEncoder
    output: Path | None
    preview: Preview | None
    session: DefaultRecordingSession
    preview_only: bool


def assemble(args: argparse.Namespace) -> RunPlan:
    """Build the recording plan from parsed arguments.

    Owns the wiring: source selection, encoder and output path, preview and
    session construction. Raises ``ValueError`` when a component cannot be
    built (invalid region, no matching window, bad monitor); ``main`` renders
    that as an error and exits.
    """
    if args.region is not None:
        source = RegionSource(args.region, cursor_highlight=args.cursor_highlight)
    elif args.window is not None:
        match = find_window(args.window)
        if match.warning:
            print(f"warning: {match.warning}", file=sys.stderr)
        source = RegionSource(match.rect, cursor_highlight=args.cursor_highlight)
    else:
        source = FullscreenSource(args.monitor, cursor_highlight=args.cursor_highlight)

    preview_only = args.preview_only
    preview_on = args.preview or preview_only

    audio_format: AudioFormat | None = None
    audio: AudioSource = NoopAudioSource()
    # --mic implies --audio: specifying a mic device means the user wants mic
    # audio, so it must not be silently ignored when --audio is left at its
    # default.
    audio_on = args.audio or args.mic is not None
    if audio_on and sys.platform != "win32":
        raise ValueError(
            "--audio/--mic is only supported on Windows: microphone capture "
            "needs the sounddevice package, which is a Windows-only dependency"
        )
    if audio_on and not preview_only:
        audio_format = AudioFormat(DEFAULT_SAMPLE_RATE, DEFAULT_CHANNELS)
        audio = MicAudioSource(device=args.mic, audio_format=audio_format)

    output: Path | None = None
    if not preview_only:
        output = Path(args.output) if args.output else default_output_path()
        output.parent.mkdir(parents=True, exist_ok=True)
    # The audio-muxing seam: a real ffmpeg muxer when audio is recorded, a
    # no-op muxer otherwise. One instance is shared by the encoder and session.
    muxer = (
        FfmpegAudioMuxer(audio_format, str(output))
        if audio_format is not None
        else NullAudioMuxer()
    )
    if not preview_only:
        encoder = FfmpegFrameEncoder(
            source.width,
            source.height,
            args.fps,
            str(output),
            muxer=muxer,
        )
    else:
        encoder = NoopFrameEncoder()

    preview = None
    if preview_on:
        position = resolve_placement(source.capture_rect(), source.monitors())
        preview = OpenCvPreview(source.width, source.height, position)

    session = DefaultRecordingSession(
        source,
        encoder,
        args.fps,
        args.duration,
        audio=audio,
        muxer=muxer,
        preview=preview,
    )
    return RunPlan(
        source=source,
        encoder=encoder,
        output=output,
        preview=preview,
        session=session,
        preview_only=preview_only,
    )


def main(argv: Sequence[str] | None = None) -> int:
    ensure_dpi_aware()  # process-start setup: window rects need it on Windows
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    if args.duration is not None and args.duration <= 0:
        parser.error("--duration must be greater than 0")
    if args.list_windows:
        try:
            windows = list_windows()
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        for title, rect in windows:
            print(f"{title}\t{rect.left},{rect.top},{rect.width},{rect.height}")
        return 0

    try:
        plan = assemble(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    threading.Thread(target=_stop_on_enter, args=(plan.session,), daemon=True).start()

    # Stop handlers are installed before the drive: run() auto-starts, so
    # Ctrl-C / SIGTERM route to a graceful stop from the very first frame.
    _install_stop_signal_handlers(plan.session)
    try:
        outcome = plan.session.run()
    except (OSError, RuntimeError) as exc:
        # Start-time failures (preview rect, mic) propagate from the drive;
        # nothing was recorded, so there is no outcome to render.
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if outcome.status == "fatal":
        print(f"error: {outcome.error}", file=sys.stderr)
        if plan.output is not None:
            print(f"partial output retained: {plan.output}", file=sys.stderr)
        return 1
    if plan.output is not None:
        print(plan.output)
    return 0
