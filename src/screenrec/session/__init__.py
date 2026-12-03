"""Session module: the recording session lifecycle boundary (per ADR 0002).

Owns the recording session lifecycle — start, frame pacing, stop, and the
failure policy — coordinating the capture and encoder modules without
owning either of them, and pulling audio from the reserved audio abstraction.

The stop contract has a single owner: ``run()`` drives the session to a
stop request and returns the ``SessionOutcome``, while every stop trigger
(Enter, Ctrl-C, SIGTERM, q, the duration timer) funnels into
``request_stop()``. ``start()`` and ``stop()`` are private steps of the
drive — stopping is triggered, never invoked.
"""

import queue
import threading
import time
from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from screenrec.audio import AudioSource, NoopAudioSource
from screenrec.capture import WindowRect, WindowSource
from screenrec.encoder import AudioMuxer, FrameEncoder, NullAudioMuxer
from screenrec.preview import Preview


@dataclass(frozen=True)
class SessionOutcome:
    """How a recording session ended (GLOSSARY: graceful stop, fatal stop).

    ``status`` is the stop type; ``error`` carries the fatal error when the
    stop was fatal. The encoding pipeline is finalized exactly when the
    status is graceful — enforced by ``stop()``, not stored here.
    """

    status: Literal["graceful", "fatal"]
    error: Exception | None = None


def _interrupt_as_error(message: str, interrupt: KeyboardInterrupt) -> RuntimeError:
    """Wrap a ``KeyboardInterrupt`` into a reportable failure error.

    ``KeyboardInterrupt`` is a ``BaseException``, not an ``Exception``, so
    the failure policy (which reports ``Exception``) needs it wrapped
    explicitly. The cause chain is preserved for debugging.
    """
    error = RuntimeError(message)
    error.__cause__ = interrupt
    return error


class StopPhase(Enum):
    """The decision points of a stop, in order."""

    PRE_DRAIN = "pre-drain"  # teardown start, before the audio/tail drain
    POST_DRAIN = "post-drain"  # after the drain, before finalize
    POST_FINALIZE = "post-finalize"  # after finalize: the outcome is decided


class StopAction(Enum):
    """What the failure policy chooses to do next at a decision point."""

    DRAIN = "drain"  # proceed to the drain phase
    ABORT = "abort"  # abort the encoding pipeline (fatal stop)
    FINALIZE = "finalize"  # proceed to finalize
    NONE = "none"  # nothing more to do


@dataclass(frozen=True)
class StopDecision:
    """One verdict of the failure policy: the next action and, when the
    stop is already determined, the outcome itself."""

    action: StopAction
    outcome: SessionOutcome | None = None


def decide_stop(error: Exception | None, phase: StopPhase) -> StopDecision:
    """The failure policy as a pure decision (GLOSSARY: graceful/fatal stop).

    Given whether an error has been recorded and which decision point the
    stop has reached, decide the next action and — once the stop is
    determined — the outcome. The rules:

    - an error at any phase means a fatal stop; before finalize it also
      means the encoding pipeline is aborted (partial output retained);
    - without an error the stop drains, then finalizes; the outcome is
      decided only after finalize (a finalize failure flips it to fatal);
    - the drain/finalize phases record failures through ``_fail``, which is
      why the policy is consulted again after each phase.
    """
    if error is not None:
        action = (
            StopAction.NONE if phase is StopPhase.POST_FINALIZE else StopAction.ABORT
        )
        return StopDecision(action, SessionOutcome("fatal", error))
    if phase is StopPhase.PRE_DRAIN:
        return StopDecision(StopAction.DRAIN)
    if phase is StopPhase.POST_DRAIN:
        return StopDecision(StopAction.FINALIZE)
    return StopDecision(StopAction.NONE, SessionOutcome("graceful"))


_STOP_PHASE_ORDER = {
    StopPhase.PRE_DRAIN: StopPhase.POST_DRAIN,
    StopPhase.POST_DRAIN: StopPhase.POST_FINALIZE,
}


def _next_stop_phase(phase: StopPhase) -> StopPhase:
    """The decision point following ``phase`` in the stop sequence."""
    return _STOP_PHASE_ORDER[phase]


class RecordingSession(ABC):
    """The full lifecycle from starting a recording to producing the video file.

    The public interface is two methods: ``run()`` drives the session to a
    stop and returns how it ended; ``request_stop()`` is the single trigger
    seam every stop source funnels through.
    """

    @abstractmethod
    def run(self) -> SessionOutcome:
        """Drive the session to a stop and return how it ended.

        Starts the session when needed, waits for a stop request, stops,
        and returns the outcome.
        """
        ...

    @abstractmethod
    def request_stop(self) -> None:
        """Ask the session to stop; ``run()`` performs the stop."""
        ...


class DefaultRecordingSession(RecordingSession):
    """Producer-consumer recording: a capture thread feeds a bounded queue
    that a writer thread drains into the encoder, so encoding jitter never
    blocks capture beyond the queue depth."""

    QUEUE_SIZE = 2

    def __init__(
        self,
        source: WindowSource,
        encoder: FrameEncoder,
        fps: int,
        duration: float | None = None,
        audio: AudioSource | None = None,
        preview: Preview | None = None,
        muxer: AudioMuxer | None = None,
    ) -> None:
        self._source = source
        self._encoder = encoder
        self._fps = fps
        self._duration = duration
        # v1 is video-only: the session depends on the audio abstraction and
        # defaults to the no-op stub.
        self._audio = audio if audio is not None else NoopAudioSource()
        self._preview = preview
        # The audio-muxing seam; defaults to the no-op muxer so recordings
        # without audio never need a None check in the drain.
        self._muxer = muxer if muxer is not None else NullAudioMuxer()
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=self.QUEUE_SIZE)
        self._preview_queue: queue.Queue[bytes] = queue.Queue(maxsize=self.QUEUE_SIZE)
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._error: Exception | None = None
        self._capture_thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._writer_thread = threading.Thread(target=self._write_loop, daemon=True)
        self._timer: threading.Timer | None = None
        self._started = False
        self._outcome: SessionOutcome | None = None

    def _start(self) -> None:
        with self._lock:
            if self._started:
                raise RuntimeError("session is already started")
            self._started = True
        if self._preview is not None:
            # Exclude the preview window from capture: it sits on the screen
            # being captured and would otherwise appear inside its own
            # frames, a recursive preview. The window must be mapped — and
            # its rect known — before the capture thread starts, so the
            # preview is prepared here, on this thread; a rect that never
            # materializes is a hard failure, not a recorded preview.
            rect = self._preview.prepare()
            if rect is None:
                raise RuntimeError(
                    "preview window could not be located; refusing to record "
                    "with the preview inside the captured area"
                )
            self._source.set_exclude(rect)
        self._audio.start()
        self._capture_thread.start()
        self._writer_thread.start()
        if self._duration is not None:
            self._timer = threading.Timer(self._duration, self.request_stop)
            self._timer.daemon = True
            self._timer.start()

    def request_stop(self) -> None:
        """Ask the running session to stop; run() performs the graceful stop."""
        self._stop_event.set()

    def run(self) -> SessionOutcome:
        """Drive the session to a stop and return how it ended.

        The single owner of the stop contract: starts the session when
        needed, drives it until a stop is requested (Enter, Ctrl-C, SIGTERM,
        q, or the duration timer), performs the stop, and returns the
        outcome. A ``KeyboardInterrupt`` during the drive is coalesced
        into a stop request.

        A session's lifecycle produces one outcome: calling ``run()`` on a
        session that has already stopped raises.
        """
        if self._outcome is not None:
            raise RuntimeError("session is already stopped")
        if not self._started:
            self._start()
        try:
            if self._preview is not None:
                self._preview_loop()
            else:
                self._stop_event.wait()
        except KeyboardInterrupt:
            # A raw Ctrl-C with no signal handler installed: coalesce it
            # into the stop trigger — the stop is still performed and the
            # outcome still produced.
            self.request_stop()
        return self._stop()

    def _stop(self) -> SessionOutcome:
        """Stop the session and return how it ended (called by ``run()``).

        Idempotent: the first stop computes the outcome and caches it;
        later calls return the same one. Teardown is interrupt-resilient:
        a ``KeyboardInterrupt`` landing during teardown is coalesced into
        the stop trigger, and the outcome is still computed — an interrupt
        never silently skips finalization.

        The failure policy itself is a pure decision (``decide_stop``): this
        method only orchestrates — teardown, then executing the action the
        policy chooses at each phase boundary.
        """
        with self._lock:
            if self._outcome is not None:
                return self._outcome  # already stopped
            if not self._started:
                # Never started: nothing to stop.
                return SessionOutcome("graceful")
            self._started = False
            self._stop_event.set()
        if self._timer is not None:
            self._timer.cancel()
        self._join_threads()
        if self._preview is not None:
            with suppress(KeyboardInterrupt):
                self._preview.close()
        with suppress(KeyboardInterrupt):
            self._audio.stop()
        outcome: SessionOutcome | None = None
        phase = StopPhase.PRE_DRAIN
        while outcome is None:
            decision = decide_stop(self._error, phase)
            if decision.action is StopAction.ABORT:
                self._abort_encoder()
            elif decision.action is StopAction.DRAIN:
                self._drain_phase()
            elif decision.action is StopAction.FINALIZE:
                self._finalize_phase()
            outcome = decision.outcome
            if outcome is None:
                # The phase may have recorded a failure through _fail; the
                # policy decides the next step from the new state.
                phase = _next_stop_phase(phase)
        self._outcome = outcome
        return outcome

    def _drain_phase(self) -> None:
        """Drain the audio tail and the queued frames (orchestration).

        Failures during the drain are recorded through ``_fail``; the
        failure policy decides what they mean at the next phase boundary.
        """
        # Drain the audio tail captured before the stop, so the last
        # chunks are muxed into the finalized file.
        try:
            self._drain_audio()
        except KeyboardInterrupt as exc:
            # Interrupted mid-drain: the tail cannot be guaranteed, so
            # report fatal rather than finalize without it.
            self._fail(_interrupt_as_error("audio drain interrupted during stop", exc))
        # Drain whatever is still queued so the tail of the recording is not
        # lost; a push failure flips the stop to fatal (via _fail).
        while not self._queue.empty():
            try:
                self._encoder.push(self._queue.get_nowait())
            except KeyboardInterrupt as exc:
                self._fail(
                    _interrupt_as_error("tail drain interrupted during stop", exc)
                )
            except Exception as exc:
                self._fail(exc)

    def _finalize_phase(self) -> None:
        """Finalize the encoding pipeline (orchestration).

        A finalize failure is recorded through ``_fail``, which the failure
        policy turns into a fatal outcome at the post-finalize boundary.
        """
        try:
            self._encoder.finalize()
        except KeyboardInterrupt as exc:
            self._fail(_interrupt_as_error("encoding finalization interrupted", exc))
        except Exception as exc:
            self._fail(exc)

    def _join_threads(self) -> None:
        """Join the capture and writer threads, absorbing interrupts.

        A ``KeyboardInterrupt`` landing during teardown is coalesced into
        the stop trigger: both loops exit on the stop event, so the join is
        retried until the threads are gone and teardown still completes.
        """
        for thread in (self._capture_thread, self._writer_thread):
            while thread.is_alive():
                with suppress(KeyboardInterrupt):
                    thread.join(timeout=0.2)

    def _abort_encoder(self) -> None:
        """Tear down the encoding pipeline on the fatal path. Best-effort
        by contract: ``abort()`` does not raise."""
        self._encoder.abort()

    def _fail(self, exc: Exception) -> None:
        if self._error is None:
            self._error = exc
        self._stop_event.set()

    def _drain_audio(self) -> None:
        """Push every captured audio chunk into the muxer; stop on first error.

        Single owner of the audio-to-muxer drain invariant. Drains until the
        source is empty (it does not check ``_stop_event``, so the tail captured
        before a stop is never lost); the only early exit is a push error, which
        calls ``_fail`` and stops the drain (fail-fast).
        """
        while (chunk := self._audio.sample()) is not None:
            try:
                self._muxer.push_audio(chunk)
            except Exception as exc:
                self._fail(exc)
                return

    def _capture_loop(self) -> None:
        interval = 1.0 / self._fps
        next_tick = time.monotonic()
        try:
            while not self._stop_event.is_set():
                frame = self._source.grab()
                if self._preview is not None:
                    self._dispatch_preview(frame)
                if self._enqueue(frame) or self._stop_event.is_set():
                    break
                next_tick += interval
                delay = next_tick - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_tick = time.monotonic()  # fell behind: resync, no busy-wait
        except Exception as exc:
            self._fail(exc)

    def _preview_loop(self) -> None:
        """Drive the preview display on the main thread.

        OpenCV's GUI functions (imshow/waitKey) must run on the main thread,
        so the display is pumped here rather than in the capture thread.
        """
        preview = self._preview
        if preview is None:
            return
        last_exclude: WindowRect | None = None
        while not self._stop_event.is_set():
            # The preview window can be dragged while recording: refresh its
            # live rect on the main thread and rewire the capture erase, so the
            # blackout follows the window — and clears once it leaves the area.
            rect = preview.refresh_rect()
            if rect != last_exclude:
                self._source.set_exclude(rect)
                last_exclude = rect
            try:
                frame = self._preview_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            preview.show(frame)
            if preview.quit_requested():
                self.request_stop()

    def _dispatch_preview(self, frame: bytes) -> None:
        """Hand a frame to the preview display without blocking capture.

        If the display falls behind, the frame is dropped — the preview is
        best-effort real-time and never stalls capture.
        """
        with suppress(queue.Full):
            self._preview_queue.put_nowait(frame)

    def _enqueue(self, frame: bytes) -> bool:
        """Enqueue a frame, blocking while the writer falls behind.

        Interruptible by stop: without this, a full queue at stop time would
        deadlock capture against a writer that has already exited.
        """
        while not self._stop_event.is_set():
            try:
                self._queue.put(frame, timeout=0.1)
                return False
            except queue.Full:
                continue
        return True  # stop was requested while waiting; tail frame dropped

    def _write_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    frame = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                self._encoder.push(frame)
                # Audio data seam: drain every audio chunk captured so far.
                self._drain_audio()
        except Exception as exc:
            self._fail(exc)
