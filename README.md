# screenrec

Cross-platform screen recording software: a Python + mss CLI for recording
the screen to video files. Developed on Windows (x86_64) and targeting
Linux aarch64 on an X11 display server.

## Install

```sh
uv sync
```

On Linux, microphone recording (`--audio`) additionally needs the PortAudio
system library:

```sh
sudo apt-get install libportaudio2
```

## Usage

```sh
uv run screenrec --help
uv run screenrec --version
```

Common options:

- `--duration S` — record for S seconds, then stop gracefully and finalize the MP4.
- `--fps F` — frame rate, 1–60 (default: 30).
- `--output PATH` — output MP4 path (default: `./recordings/rec-YYYYMMDD-HHMMSS.mp4`; the directory is created if missing).
- `--audio` / `--no-audio` — record microphone audio alongside the video (default: off).
- `--mic DEVICE` — microphone device (index or name) for `--audio`; defaults to the system default.

A recording runs until `--duration` elapses, or until you stop it with **Ctrl-C** or **Enter** — both trigger a graceful stop that finalizes the MP4 normally.

### Fullscreen capture

```sh
uv run screenrec --monitor 1 --duration 30
```

Records the entire visible screen of monitor `N` (default: 1). This is the default capture mode when no `--region` or `--window` is given. An out-of-range monitor number fails at startup with a clear error and a non-zero exit code.

### Region capture

```sh
uv run screenrec --region x,y,w,h --duration 30
```

Records the rectangular region of the screen at `(x, y)` with size `w` by `h`.
Invalid coordinates (non-positive size, or a rect outside the screen) fail at
startup with a clear error and a non-zero exit code.

### Window capture

```sh
screenrec --list-windows
screenrec --window "terminal" --duration 30
```

Records the first window whose title contains the given substring; when several
windows match, the first match is used and a warning is printed. If you don't
know the window titles, run `screenrec --list-windows` first to enumerate every
top-level window's title and bounding rect, then pick a substring for
`--window`.

Window capture uses **region-grab semantics**: the window's bounding rectangle
is resolved at session start and the visible on-screen content within that
rectangle is recorded — including any other window overlapping it. The
window's own buffer (PrintWindow-style semantics) is not captured. On Linux,
only EWMH-managed top-level windows are visible to the window enumeration.

### Cursor highlight

The real mouse cursor is captured and composited into each frame with a
light-yellow highlight around it, so mouse movement is clearly visible. It is
on by default; pass `--no-cursor-highlight` to produce a clean recording without
it. When recording a region or window, the highlight is suppressed while the
cursor is outside the captured area.

### Audio recording

Pass `--audio` to record the microphone alongside the video; the audio is
muxed into the same MP4 as AAC. The system default microphone is used;
`--mic DEVICE` selects another by index or name. Microphone capture is
PortAudio-based: bundled with the `sounddevice` package on Windows, and the
`libportaudio2` system package on Linux. If the microphone cannot be
opened, the recording fails at startup with a clear error; recordings
without `--audio` are unaffected.

### Preview window

```sh
uv run screenrec --preview --duration 30
uv run screenrec --preview-only
```

`--preview` shows a live preview window of the frames being recorded, alongside
encoding them to the video file (off by default, so scripted and headless
recordings never open a window). `--preview-only` shows the capture live in the
preview window without writing a video file. Press **q** in the preview window
to stop the recording gracefully, finalizing the MP4 the same as Ctrl-C. The
preview window requires a display server — a real display on Windows, Xvfb on
Linux. On a multi-monitor setup the preview window is moved automatically to a
spare monitor the capture does not touch; when there is no spare monitor it
stays on the captured screen and is painted out of every frame, so it never
appears in the recording or inside the preview itself.

## Development

The project is developed with [uv](https://docs.astral.sh/uv/): sync
dependencies and run every command through `uv`.

```sh
uv sync              # install dependencies
uv run pytest        # full test suite (unit + subprocess CLI tests)
uv run ruff check    # lint
uv run ruff format   # formatting (CI runs both checks)
```

### Project layout

The package is split by responsibility; the full module map and dependency
directions live in `docs/adr/0002-package-layout.md`.

```
src/screenrec/
├── capture/       # capture backend boundary: WindowSource, Monitor value
│                  # types, window matching, cursor capture + highlight
├── encoder/       # encoding pipeline boundary: FrameEncoder, the
│                  # AudioSink/MuxStep role seams, shared ffmpeg seam
├── session/       # recording session lifecycle: run() drives the stop
│                  # contract, decide_stop owns the failure policy
├── audio/         # audio input boundary: AudioSource (noop + mic)
├── preview/       # preview window boundary: Preview, placement policy
└── cli/           # argument parsing, assemble() wiring seam, main()
```

Every seam is real (two adapters or an injection point), and each domain
concept owns exactly one module — see `docs/architecture-deepening.md` for
the deepening log: the friction each change addressed, what changed, and the
gains in locality and leverage.

### Documentation

- `GLOSSARY.md` — domain vocabulary; use these terms when discussing the code.
- `docs/adr/` — accepted architectural decisions.
- `docs/architecture-deepening.md` — the module-deepening log.
- `docs/agents/` — process docs for agents (issue tracker, triage labels).
- `.scratch/screenrec-cli/` — spec and per-ticket issue tracker.
