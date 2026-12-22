"""Record one session and finish it: the part of `meeting-notes start` that
is not about command-line arguments.

`record_session` is what runs between "a folder has been chosen" and "the
transcript is written and delivered". The command line calls it, and so can
anything else (a menu-bar app, a test, a later multi-user step) without
going through argument parsing or `sys.exit`.

Everything that touches the outside world is passed in through `Hooks`:
the recorder, Whisper, the notes function, the stop signal. Callers replace
only what they need to.
"""

import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from meeting_notes.call_sources import SOURCE_GOOGLE_MEET
from meeting_notes.session import (
    STATE_FAILED,
    begin_session,
    clear_active,
    iso_now,
    stop_requested,
    update_status,
)


class SessionError(Exception):
    """The session could not be recorded or finished.

    The reason has already been printed and written to status.json.
    `exit_code` is what a command-line caller should exit with.
    """

    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = int(exit_code)


# --- stop signal -------------------------------------------------------------


def hotkey_label():
    return "Cmd+Alt+Q" if sys.platform == "darwin" else "Ctrl+Alt+Q"


def hotkey_combo():
    return "cmd+alt+q" if sys.platform == "darwin" else "ctrl+alt+q"


def install_stop_signal():
    """Wire up Ctrl+C and the global hotkey to a single stop Event.

    Returns the Event. The caller blocks on it (with periodic timeouts so
    SIGINT can be delivered on Windows during the wait). SIGBREAK is also
    accepted on Windows so CTRL_BREAK_EVENT can stop a process group.
    """
    stop_event = threading.Event()
    previous = {}

    def handle_sigint(_sig, _frame):
        stop_event.set()

    previous[signal.SIGINT] = signal.signal(signal.SIGINT, handle_sigint)
    if sys.platform == "win32" and hasattr(signal, "SIGBREAK"):
        try:
            previous[signal.SIGBREAK] = signal.signal(signal.SIGBREAK, handle_sigint)
        except Exception:
            pass
    stop_event.previous_signals = previous

    hotkey_installed = False
    try:
        import keyboard  # type: ignore

        keyboard.add_hotkey(hotkey_combo(), stop_event.set)
        hotkey_installed = True
    except Exception as e:
        print(
            f"Note: global hotkey unavailable ({e}). "
            "Press Ctrl+C in this terminal to stop.",
            file=sys.stderr,
        )

    if hotkey_installed:
        print(f"Press {hotkey_label()} (or Ctrl+C) to stop recording.\n")
    else:
        print("Press Ctrl+C to stop recording.\n")

    return stop_event


def restore_stop_signals(stop_event):
    previous = getattr(stop_event, "previous_signals", None) or {}
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except Exception:
            pass


def wait_for_stop(stop_event, should_stop=None, poll_timeout=0.5):
    """Block until the stop event fires, polling so SIGINT can be serviced.

    `should_stop` is an optional callback polled alongside the event so a stop
    file written by `meeting-notes stop` (or another process) ends the
    recording without a console signal.
    """
    while not stop_event.is_set():
        if should_stop is not None and should_stop():
            stop_event.set()
            break
        stop_event.wait(timeout=poll_timeout)


def release_hotkey():
    try:
        import keyboard  # type: ignore

        keyboard.unhook_all_hotkeys()
    except Exception:
        pass


# --- recording ---------------------------------------------------------------


def takes_tracks(function):
    """Whether `function` accepts ``separate_tracks``.

    Asked up front. Catching TypeError around the call instead would also
    swallow a real TypeError from inside the recorder and silently fall back
    to one mixed track, which loses speaker names.
    """
    import inspect

    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return True
    return "separate_tracks" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


def begin_recording(audio_path, separate_tracks, record_audio):
    """Write the microphone and everyone else as their own files when we can.

    Windows does this with WASAPI. macOS does it with the audio helper, which
    is what lets a two-person call be named from the participant tile without
    captions. A recorder that only accepts a path keeps the single mixed
    recording.
    """
    if separate_tracks and sys.platform in ("win32", "darwin") and takes_tracks(record_audio):
        return record_audio(audio_path, separate_tracks=True)
    return record_audio(audio_path)


def wav_seconds(path):
    """Length of a WAV file from its size, or None. Works on an unfinalised header."""
    import wave

    try:
        with wave.open(path, "rb") as handle:
            rate = handle.getframerate()
            width = handle.getsampwidth() * handle.getnchannels()
        if not rate or not width:
            return None
        return max(0, os.path.getsize(path) - 44) / float(rate * width)
    except Exception:
        return None


def check_recording_length(meeting_dir, audio_path, wall_seconds):
    """Record how much audio was captured against how long the recorder ran.

    A large gap means capture stalled or ended early. It is written to
    status.json and printed, so a short recording is noticed the same day
    and not when someone reads the transcript.
    """
    audio_seconds = wav_seconds(audio_path)
    if audio_seconds is None:
        return None
    updates = {
        "audio_seconds": round(audio_seconds, 1),
        "recording_wall_seconds": round(wall_seconds, 1),
    }
    missing = wall_seconds - audio_seconds
    if wall_seconds >= 30 and audio_seconds < 0.85 * wall_seconds:
        updates["audio_shortfall_seconds"] = round(missing, 1)
        print(
            "Warning: %.0f s of audio was captured in a recording that ran %.0f s "
            "(%.0f s missing). Capture stalled or ended early."
            % (audio_seconds, wall_seconds, missing),
            file=sys.stderr,
        )
    try:
        update_status(meeting_dir, updates)
    except Exception:
        pass
    return updates


def uses_meet_speaker_bridge(source):
    """The Chrome extension only understands Google Meet.

    Manual recordings and Meet watch sessions keep it. Slack Huddles (and any
    later source) use the microphone / loopback split and do not collect Meet
    names.
    """
    return source in (None, "", SOURCE_GOOGLE_MEET)


def start_speaker_bridge(meeting_dir, config):
    """Listen for the Meet extension while this recording is running."""
    # The bridge is a localhost HTTP server. Windows and macOS both use it so
    # the Chrome extension can name speakers. Other platforms have no watcher.
    if not getattr(config, "speaker_labels", False) or sys.platform not in ("win32", "darwin"):
        return None
    from meeting_notes.speaker_bridge import SpeakerBridge

    bridge = SpeakerBridge(
        os.path.join(meeting_dir, "speakers.jsonl"),
        port=getattr(config, "speaker_bridge_port", 8765),
    )
    try:
        bridge.start()
    except OSError as exc:
        print(
            f"Speaker bridge not started ({exc}). Remote speakers will be labeled Them.",
            file=sys.stderr,
        )
        return None
    print(
        f"Speaker bridge: 127.0.0.1:{bridge.bound_port} "
        "(optional Chrome extension; without it, other people are labeled Them)"
    )
    return bridge


def stop_speaker_bridge(bridge):
    if bridge is None:
        return
    try:
        bridge.stop()
    except Exception:
        pass


def mark_failed(folder, error):
    try:
        update_status(
            folder,
            {
                "state": STATE_FAILED,
                "error": error,
                "finished_at": iso_now(),
            },
        )
    except Exception:
        pass


def lower_priority(increment=10):
    """Best-effort nice for the transcription phase (POSIX only)."""
    nice = getattr(os, "nice", None)
    if nice is None:
        return
    try:
        nice(increment)
    except OSError:
        pass


# --- the session -------------------------------------------------------------


def _default_record_audio(*args, **kwargs):
    from meeting_notes.recorder import record_audio

    return record_audio(*args, **kwargs)


def _default_stop_recording(handle):
    from meeting_notes.recorder import stop_recording

    return stop_recording(handle)


def _default_recorder_ended(handle):
    from meeting_notes.recorder import recorder_ended

    return recorder_ended(handle)


def _default_transcribe(path, **kwargs):
    from meeting_notes.transcriber import transcribe

    return transcribe(path, **kwargs)


def _default_generate_notes(*args, **kwargs):
    from meeting_notes.summarizer import generate_notes

    return generate_notes(*args, **kwargs)


@dataclass
class Hooks:
    """The replaceable pieces of a session. Defaults are the real ones."""

    record_audio: Callable = _default_record_audio
    stop_recording: Callable = _default_stop_recording
    recorder_ended: Callable = _default_recorder_ended
    transcribe: Callable = _default_transcribe
    generate_notes: Callable = _default_generate_notes
    install_stop_signal: Callable = install_stop_signal
    restore_stop_signals: Callable = restore_stop_signals
    wait_for_stop: Callable = wait_for_stop
    release_hotkey: Callable = release_hotkey
    uses_meet_speaker_bridge: Callable = uses_meet_speaker_bridge
    # (audio_path, separate_tracks) -> recorder handle. None means
    # `begin_recording` with `record_audio` above.
    begin_recording: Optional[Callable] = None
    lower_priority: Callable = lower_priority
    start_speaker_bridge: Callable = start_speaker_bridge


@dataclass
class SessionRequest:
    """One recording to make. The folder already exists."""

    meeting_name: str
    meeting_dir: str
    meeting_date: str
    control_dir: str
    config: Any
    mode: str = "manual"  # "watch" for a watcher session
    honor_existing_stop: bool = False
    transcript_only: bool = False
    keep_audio: bool = False
    model: Optional[str] = None
    whisper_model: str = "medium"
    language: str = "en"
    source: Optional[str] = None
    meet_code: Optional[str] = None
    window_title: Optional[str] = None
    meet_participants: list = field(default_factory=list)
    joined_at: Optional[str] = None


def record_session(request, hooks=None):
    """Record until stopped, then transcribe, summarize and deliver.

    Returns what `session_finish.finish_folder` returns. Raises
    `SessionError` when no audio was recorded or the folder could not be
    finished; the reason is already printed and in status.json.
    """
    hooks = hooks or Hooks()
    config = request.config
    meeting_dir = request.meeting_dir
    control_dir = request.control_dir
    audio_path = os.path.join(meeting_dir, "audio.wav")

    begin_session(
        meeting_dir,
        control_dir,
        mode=request.mode,
        transcript_only=request.transcript_only,
        meeting_name=request.meeting_name,
        whisper_model=request.whisper_model,
        language=request.language,
        meet_code=request.meet_code,
        window_title=request.window_title,
        meet_participants=list(request.meet_participants or []),
        joined_at=request.joined_at,
        break_ok=False,
        honor_existing_stop=bool(request.honor_existing_stop),
        source=request.source,
    )

    print(f"Recording meeting: {request.meeting_name}")
    print(f"Output directory: {meeting_dir}")

    stop_event = None
    handle = None
    bridge = None
    try:
        stop_event = hooks.install_stop_signal()
        bridge = None
        if hooks.uses_meet_speaker_bridge(request.source):
            bridge = hooks.start_speaker_bridge(meeting_dir, config)
        try:
            if hooks.begin_recording is not None:
                handle = hooks.begin_recording(audio_path, bool(config.speaker_labels))
            else:
                handle = begin_recording(
                    audio_path, bool(config.speaker_labels), hooks.record_audio
                )
        except SystemExit:
            mark_failed(meeting_dir, "recording failed to start")
            raise
        if bridge is not None:
            bridge.mark_audio_start()
        recording_began = time.monotonic()
        ended_early = {"value": False}

        def _should_stop():
            if stop_requested(meeting_dir, control_dir):
                return True
            if hooks.recorder_ended(handle):
                ended_early["value"] = True
                return True
            return False

        try:
            hooks.wait_for_stop(stop_event, should_stop=_should_stop)
        finally:
            recording_wall = time.monotonic() - recording_began
            if ended_early["value"]:
                print(
                    "Error: the recorder stopped by itself after %.0f s. "
                    "Transcribing what was captured." % recording_wall,
                    file=sys.stderr,
                )
                try:
                    update_status(meeting_dir, {"recorder_ended_early": True})
                except Exception:
                    pass
            print("\nStopping recording...")
            if handle is not None:
                try:
                    hooks.stop_recording(handle)
                except Exception as e:
                    print(f"Recorder error: {e}", file=sys.stderr)
            hooks.release_hotkey()
            stop_speaker_bridge(bridge)
            bridge = None

        if not os.path.exists(audio_path) or os.path.getsize(audio_path) == 0:
            mark_failed(meeting_dir, "No audio was recorded")
            print(
                "Error: No audio was recorded. Check your audio device settings.",
                file=sys.stderr,
            )
            raise SessionError("No audio was recorded", exit_code=1)

        stopped_at = iso_now()
        update_status(
            meeting_dir,
            {
                "recording_stopped_at": stopped_at,
                "left_at": stopped_at,
            },
        )
        check_recording_length(meeting_dir, audio_path, recording_wall)
        from meeting_notes.session_finish import SessionFinishError, finish_folder
        from meeting_notes.transcriber import transcribe_paths

        # Recording is over. Free the session lock so the watcher can record
        # the next call while this one transcribes, and drop priority so the
        # transcription does not starve that new recording.
        clear_active(control_dir, pid=os.getpid())
        hooks.lower_priority()
        whisper_model = request.whisper_model
        language = request.language
        try:
            return finish_folder(
                meeting_dir,
                config,
                meeting_name=request.meeting_name,
                meeting_date=request.meeting_date,
                model=request.model,
                whisper_model=whisper_model,
                language=language,
                transcript_only=request.transcript_only,
                keep_audio=request.keep_audio,
                control_dir=control_dir,
                transcribe_plain=lambda path: hooks.transcribe(
                    path, model_size=whisper_model, language=language
                ),
                transcribe_paths=lambda paths: transcribe_paths(
                    paths,
                    model_size=whisper_model,
                    language=language,
                    word_timestamps=True,
                ),
                notes_fn=hooks.generate_notes,
            )
        except SessionFinishError as exc:
            # finish_folder has already recorded why in status.json.
            raise SessionError(str(exc), exit_code=1) from exc
    except SessionError:
        raise
    except Exception as exc:
        mark_failed(meeting_dir, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        stop_speaker_bridge(bridge)
        if stop_event is not None:
            hooks.restore_stop_signals(stop_event)
        clear_active(control_dir, pid=os.getpid())
