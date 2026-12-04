# Package layout: src-layout with capture/encoder/session/cli/preview modules

The project is structured as an installable package in src-layout, split by
responsibility: `capture` (mss wrapper plus the platform-specific WindowSource
abstraction), `encoder` (ffmpeg raw-frame pipe via imageio-ffmpeg), `session`
(recording session lifecycle: a single `run()` drive covering start, frame
pacing, and stop, plus the failure policy),
`preview` (the live preview-window display boundary, added in ticket 07), and
`cli` (argument parsing and the `screenrec` console entry point). A
single-file script was rejected because the capture→encode producer-consumer
pipeline, platform-specific window enumeration, and the test suite all need
independently testable boundaries.

## Final module map

The layout below reflects the module-deepening refactors (see
`docs/architecture-deepening.md`). Each domain concept owns exactly one
module, and every seam is real (two adapters or an injection point):

```
src/screenrec/
├── capture/                  # capture backend boundary (pure capture)
│   ├── __init__.py           #   WindowSource ABC, FullscreenSource,
│   │                         #   RegionSource, WindowRect, Monitor value type,
│   │                         #   MonitorTable, _monitor_table, _erase_excluded_window
│   ├── window_matching.py    #   window matching, split out from the backend:
│   │                         #   WindowMatch, list_windows/find_window, wmctrl parsing
│   └── cursor/               #   cursor capture + highlight annotation
│       ├── annotation.py     #     CursorAnnotator: pure geometry, CursorImage
│       └── platform.py       #     current_cursor dispatch: X11Cursor (injectable)
│                             #     + WinCursor (injectable), mss_composites_cursor
├── encoder/                  # encoding pipeline boundary
│   ├── __init__.py           #   FrameEncoder ABC (pure video: push/finalize/abort),
│   │                         #   FfmpegFrameEncoder (stage-1 raw-frame pipe), NoopFrameEncoder
│   ├── muxer.py              #   AudioSink/MuxStep role seams: FfmpegAudioMuxer
│   │                         #   (stage-2 mux) + NullAudioMuxer
│   └── ffmpeg.py             #   shared ffmpeg seam: EncoderError,
│                             #   child_isolation_kwargs, get_ffmpeg_exe
├── session/                  # recording session lifecycle and failure policy;
│                             #   single stop owner: run() drives, request_stop()
│                             #   triggers; owns the audio-drain invariant (_drain_audio)
├── audio/                    # audio input boundary: AudioSource ABC,
│                             #   NoopAudioSource + MicAudioSource (PortAudio, Windows-only)
├── preview/                  # Preview ABC: OpenCvPreview (namedWindow/imshow),
│                             #   resolve_placement
└── cli/                      # argument parsing, assemble() wiring seam, main()
```

Directional dependencies: `cli` assembles everything; `session` depends on
`capture`, `encoder`, `audio`, `preview`; `encoder.muxer` depends on
`audio` and the shared ffmpeg seam `encoder.ffmpeg` (error type, child-process isolation, binary resolution); `capture.window_matching` depends
on `capture` (for `WindowRect`) — no cycles.

**Status**: accepted (amended for the final module map after the
module-deepening refactors)
