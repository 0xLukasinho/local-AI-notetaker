import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import date

from meeting_notes.autostart import (
    AutostartError,
    autostart_status,
    install_autostart,
    uninstall_autostart,
)
from meeting_notes.call_sources import SOURCE_GOOGLE_MEET
from meeting_notes.config import Config, ConfigError, config_warnings, load_config
from meeting_notes.deliver import DeliveryError, deliver_folder
from meeting_notes.recorder import record_audio, recorder_ended, stop_recording
from meeting_notes.session import (
    STATE_DONE,
    STATE_FAILED,
    STATE_TRANSCRIBING,
    allocate_meeting_dir,
    begin_session,
    clear_active,
    has_transcript,
    iso_now,
    live_session,
    pid_alive,
    read_active,
    read_status,
    read_watcher_pid,
    request_stop,
    slugify,
    LOG_FILENAME as WATCH_LOG_FILENAME,
    stop_requested,
    transcript_path as session_transcript_path,
    update_status,
)
from meeting_notes.summarizer import generate_notes
from meeting_notes.transcriber import transcribe
from meeting_notes.watcher import configure_watch_logging, serve
from meeting_notes.watch_guard import describe_heartbeat, ensure_until_running

OUTPUT_DIR = os.path.expanduser("~/meeting-notes")
CONTROL_DIR = os.path.expanduser("~/.meeting-notes")
DEFAULT_MODEL = os.environ.get("MEETING_NOTES_MODEL", "claude-opus-4-7")
DEFAULT_WHISPER_MODEL = "medium"
DEFAULT_LANGUAGE = "en"


def _hotkey_label():
    return "Cmd+Alt+Q" if sys.platform == "darwin" else "Ctrl+Alt+Q"


def _hotkey_combo():
    return "cmd+alt+q" if sys.platform == "darwin" else "ctrl+alt+q"


def copy_to_clipboard(text):
    """Copy text to the system clipboard. Returns True on success."""
    try:
        if sys.platform == "darwin":
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
            return True
        if sys.platform == "win32":
            # Prefix with BOM so `clip` reads it as UTF-16 LE reliably.
            data = ("﻿" + text).encode("utf-16-le")
            subprocess.run(["clip"], input=data, check=True)
            return True
        return False
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def create_meeting_dir(meeting_name):
    """Create and return the meeting output directory path."""
    today = date.today().isoformat()
    slug = slugify(meeting_name)
    dir_name = f"{today}_{slug}"
    meeting_dir = os.path.join(OUTPUT_DIR, dir_name)
    os.makedirs(meeting_dir, exist_ok=True)
    return meeting_dir, today


def _install_stop_signal():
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
        keyboard.add_hotkey(_hotkey_combo(), stop_event.set)
        hotkey_installed = True
    except Exception as e:
        print(
            f"Note: global hotkey unavailable ({e}). "
            "Press Ctrl+C in this terminal to stop.",
            file=sys.stderr,
        )

    if hotkey_installed:
        print(f"Press {_hotkey_label()} (or Ctrl+C) to stop recording.\n")
    else:
        print("Press Ctrl+C to stop recording.\n")

    return stop_event


def _restore_stop_signals(stop_event):
    previous = getattr(stop_event, "previous_signals", None) or {}
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except Exception:
            pass


def _wait_for_stop(stop_event, should_stop=None, poll_timeout=0.5):
    """Block until the stop event fires, polling so SIGINT can be serviced.

    `should_stop` is an optional callback polled alongside the event so a stop
    file written by `meeting-notes stop` (or another process) ends the
    recording without a console signal. The default poll is unchanged.
    """
    while not stop_event.is_set():
        if should_stop is not None and should_stop():
            stop_event.set()
            break
        stop_event.wait(timeout=poll_timeout)


def _release_hotkey():
    try:
        import keyboard  # type: ignore
        keyboard.unhook_all_hotkeys()
    except Exception:
        pass


def _wants_keep_audio(args, config):
    if getattr(args, "keep_audio", False):
        return True
    return bool(getattr(config, "keep_audio", False))


def _maybe_delete_audio(folder, keep_audio):
    """Delete the recording once transcript.txt is on disk.

    ``--keep-audio`` and config ``keep_audio`` both retain the files.
    """
    from meeting_notes.session_finish import delete_session_audio, transcript_ready, transcript_verified

    if not transcript_ready(folder):
        return
    if keep_audio:
        update_status(folder, {"audio_kept": True, "audio_kept_reason": "keep_audio is set"})
        return
    ok, reason = transcript_verified(folder)
    if not ok:
        print(f"Audio kept ({reason}). Re-run `meeting-notes reprocess` after fixing capture.")
        return
    removed, _freed = delete_session_audio(folder)
    for path in removed:
        print(f"Audio file deleted: {path}")


def _load_config_lenient():
    """Load config for manual commands. A missing file uses defaults.

    A broken config file must not change historical start/reprocess behavior,
    so it is reported and ignored.
    """
    try:
        config = load_config(control_dir=CONTROL_DIR)
    except ConfigError as exc:
        print(
            f"Warning: could not read meeting-notes config ({exc}); using defaults.",
            file=sys.stderr,
        )
        return Config()
    for line in config_warnings(config):
        print(f"Warning: {line}", file=sys.stderr)
    return config


def _begin_recording(audio_path, separate_tracks):
    """Write the microphone and everyone else as their own files when we can.

    Windows does this with WASAPI. macOS does it with the audio helper, which
    is what lets a two-person call be named from the participant tile without
    captions, the same way Windows does. A test double that only accepts a
    path keeps the single mixed recording.
    """
    if separate_tracks and sys.platform in ("win32", "darwin") and _takes_tracks(record_audio):
        return record_audio(audio_path, separate_tracks=True)
    return record_audio(audio_path)


def _takes_tracks(function):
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


def _wav_seconds(path):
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


def _check_recording_length(meeting_dir, audio_path, wall_seconds):
    """Record how much audio was captured against how long the recorder ran.

    A large gap means capture stalled or ended early. It is written to
    status.json and printed, so a short recording is noticed the same day
    and not when someone reads the transcript.
    """
    audio_seconds = _wav_seconds(audio_path)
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


def _uses_meet_speaker_bridge(source):
    """The Chrome extension only understands Google Meet.

    Manual recordings and Meet watch sessions keep it. Slack Huddles (and any
    later source) use the microphone / loopback split and do not collect Meet
    names.
    """
    return source in (None, "", SOURCE_GOOGLE_MEET)


def _start_speaker_bridge(meeting_dir, config):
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


def _stop_speaker_bridge(bridge):
    if bridge is None:
        return
    try:
        bridge.stop()
    except Exception:
        pass


def _keep_previous_transcript(meeting_dir):
    """Copy transcript.txt / .json aside before `reprocess` replaces them."""
    import shutil

    for name in ("transcript.txt", "transcript.json"):
        source = os.path.join(meeting_dir, name)
        if not os.path.isfile(source):
            continue
        root, ext = os.path.splitext(name)
        try:
            shutil.copy2(source, os.path.join(meeting_dir, root + ".previous" + ext))
        except OSError:
            pass


def _send_again_after_reprocess(meeting_dir, config):
    """A watcher session's new transcript replaces the copies sent earlier.

    Without this the webhook receiver and the archive folder kept the old
    text (old names, old wording) while the session folder had the new one.
    """
    status = read_status(meeting_dir) or {}
    if status.get("mode") != "watch":
        return
    if getattr(config, "transcript_archive_dir", ""):
        try:
            from meeting_notes.deliver import archive_transcript

            path = archive_transcript(meeting_dir, config)
            update_status(meeting_dir, {"archived_to": path, "archive_error": None})
            print(f"Archive updated: {path}")
        except Exception as exc:
            print(f"Archive not updated: {exc}", file=sys.stderr)
    if not getattr(config, "webhook_url", ""):
        return
    update_status(meeting_dir, {"delivered": False})
    try:
        ok = deliver_folder(meeting_dir, config, control_dir=CONTROL_DIR, log=_DeliverLog())
    except DeliveryError as exc:
        print(f"Not delivered again: {exc}", file=sys.stderr)
        return
    if ok:
        print("New transcript delivered to the webhook.")
    else:
        print(
            "Delivery failed; the new transcript is in the outbox and "
            "`meeting-notes watch` will retry it.",
            file=sys.stderr,
        )


def _write_transcript(meeting_dir, config, whisper_model, language, reuse_words=False):
    """Transcribe and, when speaker labels are possible, name each line.

    The same path the watcher uses (session_finish.write_transcript), so a
    manual `start` / `reprocess` names speakers exactly like a watched call.
    """
    from meeting_notes.session_finish import write_transcript

    extra = {"reuse_words": True} if reuse_words else {}
    text = write_transcript(
        meeting_dir,
        config,
        whisper_model,
        language,
        transcribe_plain=lambda path: transcribe(path, model_size=whisper_model, language=language),
        **extra,
    )
    _print_speaker_summary(meeting_dir)
    return text


def _print_speaker_summary(meeting_dir):
    import json

    try:
        with open(os.path.join(meeting_dir, "transcript.json"), "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return
    names = ", ".join(document.get("participants") or [])
    print(f"Speakers ({document.get('speaker_source') or 'tracks'}): {names}")
    alignment = document.get("alignment") or {}
    if alignment.get("remote_track_lag_seconds") or alignment.get("meet_timeline_lag_seconds"):
        print(
            "Timing corrected: remote track {0:+.2f}s, Meet timeline {1:+.2f}s.".format(
                alignment.get("remote_track_lag_seconds") or 0.0,
                alignment.get("meet_timeline_lag_seconds") or 0.0,
            )
        )
    if alignment.get("bleed_words_removed"):
        print(f"Removed {alignment['bleed_words_removed']} microphone word(s) that were speaker bleed.")

def _wants_transcript_only(args, config):
    if getattr(args, "transcript_only", False) or getattr(args, "no_summary", False):
        return True
    return bool(config.transcript_only)


def _parse_name_list(value):
    """Comma-separated display names. Empty or missing becomes []."""
    if not value:
        return []
    names = []
    seen = set()
    for part in str(value).split(","):
        name = " ".join(part.split())
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        names.append(name)
    return names


def _optional_text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _refuse_second_session(conflict, automated):
    folder = conflict.get("folder")
    pid = conflict.get("pid")
    mode = conflict.get("mode")
    if automated:
        print(
            "Not starting a recording: a session is already running "
            f"(pid {pid}, mode {mode}, folder {folder}).",
            file=sys.stderr,
        )
        sys.exit(1)
    if mode == "watch":
        print(
            "Warning: a watcher recording is already in progress.\n"
            f"  Folder: {folder}\n"
            f"  PID: {pid}\n"
            "A second recording was not started. "
            "Stop the watcher session with `meeting-notes stop` "
            "if you want to record manually.",
            file=sys.stderr,
        )
    else:
        print(
            "Warning: another recording is already in progress.\n"
            f"  Folder: {folder}\n"
            f"  PID: {pid}\n"
            "A second recording was not started.",
            file=sys.stderr,
        )
    sys.exit(2)


def _mark_failed(folder, error):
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


def _resolve_folder(folder):
    if os.path.isabs(folder):
        return folder
    return os.path.join(OUTPUT_DIR, folder)


def _lower_priority(increment=10):
    """Best-effort nice for the transcription phase (POSIX only)."""
    nice = getattr(os, "nice", None)
    if nice is None:
        return
    try:
        nice(increment)
    except OSError:
        pass


def cmd_start(args):
    """Handle the 'start' command: record, transcribe, summarize."""
    config = _load_config_lenient()
    transcript_only = _wants_transcript_only(args, config)
    automated = bool(getattr(args, "automated", False))
    meeting_name = args.name
    model = args.model or DEFAULT_MODEL
    whisper_model = args.whisper_model or DEFAULT_WHISPER_MODEL
    language = args.language or DEFAULT_LANGUAGE

    conflict = live_session(CONTROL_DIR, ignore_pid=os.getpid())
    if conflict is not None:
        _refuse_second_session(conflict, automated)

    output_dir = _optional_text(getattr(args, "output_dir", None))
    if output_dir:
        meeting_dir = os.path.abspath(output_dir)
        os.makedirs(meeting_dir, exist_ok=True)
        today = os.path.basename(meeting_dir).split("_", 1)[0]
    elif automated:
        meeting_dir = allocate_meeting_dir(OUTPUT_DIR, meeting_name, unique=True)
        today = os.path.basename(meeting_dir).split("_", 1)[0]
    else:
        meeting_dir, today = create_meeting_dir(meeting_name)

    audio_path = os.path.join(meeting_dir, "audio.wav")
    transcript_file = session_transcript_path(meeting_dir)

    if has_transcript(meeting_dir):
        print(
            f"Error: {transcript_file} already exists and will not be overwritten.\n"
            "Pick a different meeting name, or use `meeting-notes reprocess` "
            "to regenerate notes from this session.",
            file=sys.stderr,
        )
        sys.exit(1)

    mode = "watch" if automated else "manual"
    source = _optional_text(getattr(args, "source", None))
    begin_session(
        meeting_dir,
        CONTROL_DIR,
        mode=mode,
        transcript_only=transcript_only,
        meeting_name=meeting_name,
        whisper_model=whisper_model,
        language=language,
        meet_code=_optional_text(getattr(args, "meet_code", None)),
        window_title=_optional_text(getattr(args, "window_title", None)),
        meet_participants=_parse_name_list(getattr(args, "meet_participants", None)),
        joined_at=_optional_text(getattr(args, "joined_at", None)),
        break_ok=False,
        honor_existing_stop=bool(automated or output_dir),
        source=source,
    )

    # --- Recording ---
    print(f"Recording meeting: {meeting_name}")
    print(f"Output directory: {meeting_dir}")

    stop_event = None
    handle = None
    bridge = None
    try:
        stop_event = _install_stop_signal()
        bridge = None
        if _uses_meet_speaker_bridge(source):
            bridge = _start_speaker_bridge(meeting_dir, config)
        try:
            handle = _begin_recording(audio_path, bool(config.speaker_labels))
        except SystemExit:
            _mark_failed(meeting_dir, "recording failed to start")
            raise
        if bridge is not None:
            bridge.mark_audio_start()
        recording_began = time.monotonic()
        ended_early = {"value": False}

        def _should_stop():
            if stop_requested(meeting_dir, CONTROL_DIR):
                return True
            if recorder_ended(handle):
                ended_early["value"] = True
                return True
            return False

        try:
            _wait_for_stop(stop_event, should_stop=_should_stop)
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
                    stop_recording(handle)
                except Exception as e:
                    print(f"Recorder error: {e}", file=sys.stderr)
            _release_hotkey()
            _stop_speaker_bridge(bridge)
            bridge = None

        if not os.path.exists(audio_path) or os.path.getsize(audio_path) == 0:
            _mark_failed(meeting_dir, "No audio was recorded")
            print(
                "Error: No audio was recorded. Check your audio device settings.",
                file=sys.stderr,
            )
            sys.exit(1)

        stopped_at = iso_now()
        update_status(
            meeting_dir,
            {
                "recording_stopped_at": stopped_at,
                "left_at": stopped_at,
            },
        )
        _check_recording_length(meeting_dir, audio_path, recording_wall)
        from meeting_notes.session_finish import SessionFinishError, finish_folder
        from meeting_notes.transcriber import transcribe_paths

        # Recording is over. Free the session lock so the watcher can record
        # the next call while this one transcribes, and drop priority so the
        # transcription does not starve that new recording.
        clear_active(CONTROL_DIR, pid=os.getpid())
        _lower_priority()
        try:
            result = finish_folder(
                meeting_dir,
                config,
                meeting_name=meeting_name,
                meeting_date=today,
                model=model,
                whisper_model=whisper_model,
                language=language,
                transcript_only=transcript_only,
                keep_audio=_wants_keep_audio(args, config),
                control_dir=CONTROL_DIR,
                transcribe_plain=lambda path: transcribe(
                    path, model_size=whisper_model, language=language
                ),
                transcribe_paths=lambda paths: transcribe_paths(
                    paths,
                    model_size=whisper_model,
                    language=language,
                    word_timestamps=True,
                ),
                notes_fn=generate_notes,
            )
        except SessionFinishError:
            sys.exit(1)
        notes = result.get("notes")
        if notes and not transcript_only and copy_to_clipboard(notes):
            print("Notes copied to clipboard — paste into Notion with Ctrl+V.")
    except Exception as exc:
        _mark_failed(meeting_dir, f"{type(exc).__name__}: {exc}")
        raise
    finally:
        _stop_speaker_bridge(bridge)
        if stop_event is not None:
            _restore_stop_signals(stop_event)
        clear_active(CONTROL_DIR, pid=os.getpid())


def cmd_reprocess(args):
    """Re-run transcription and/or summarization on an existing meeting."""
    config = _load_config_lenient()
    explicit_skip = bool(args.transcript_only or args.no_summary)
    notes_only = args.notes_only
    if notes_only and explicit_skip:
        print(
            "Error: --transcript-only cannot be combined with --notes-only.",
            file=sys.stderr,
        )
        sys.exit(2)
    # --notes-only is an explicit request for Claude notes, including when the
    # config file turns transcript-only on for ordinary start/reprocess runs.
    transcript_only = False if notes_only else _wants_transcript_only(args, config)

    model = args.model or DEFAULT_MODEL
    whisper_model = args.whisper_model or DEFAULT_WHISPER_MODEL
    language = args.language or DEFAULT_LANGUAGE

    meeting_dir = _resolve_folder(args.folder)

    if not os.path.isdir(meeting_dir):
        print(f"Error: Meeting folder not found: {meeting_dir}", file=sys.stderr)
        print("Use 'meeting-notes list' to see available meetings.", file=sys.stderr)
        sys.exit(1)

    audio_path = os.path.join(meeting_dir, "audio.wav")
    transcript_file = session_transcript_path(meeting_dir)
    notes_path = os.path.join(meeting_dir, "notes.md")

    extra_people = _parse_name_list(getattr(args, "participants", None))
    if extra_people:
        # Names known after the call. Whisper spelling hints, and the remote
        # name of a 1:1 call that has no Meet samples (see speakers.py).
        import json

        known = []
        try:
            with open(os.path.join(meeting_dir, "status.json"), encoding="utf-8") as handle:
                known = list(json.load(handle).get("meet_participants") or [])
        except (OSError, ValueError):
            known = []
        for name in extra_people:
            if name.casefold() not in {item.casefold() for item in known}:
                known.append(name)
        update_status(meeting_dir, {"meet_participants": known})
        print("Participants: " + ", ".join(known))

    folder_name = os.path.basename(meeting_dir)
    parts = folder_name.split("_", 1)
    meeting_date = parts[0] if len(parts) > 0 else "unknown"
    meeting_name = parts[1].replace("-", " ").title() if len(parts) > 1 else folder_name

    if notes_only:
        if not os.path.exists(transcript_file):
            print(f"Error: No transcript found at {transcript_file}", file=sys.stderr)
            sys.exit(1)

        with open(transcript_file, "r", encoding="utf-8") as f:
            transcript = f.read()

        print(f"Reprocessing notes for: {meeting_name}")
        print("\n--- Note Generation ---")
        notes = generate_notes(transcript, meeting_name, meeting_date, model=model)
    elif transcript_only:
        if not os.path.exists(audio_path):
            print(f"Error: No audio file found at {audio_path}", file=sys.stderr)
            sys.exit(1)

        print(f"Reprocessing: {meeting_name}")
        print("\n--- Transcription ---")
        update_status(
            meeting_dir,
            {
                "state": STATE_TRANSCRIBING,
                "transcription_started_at": iso_now(),
                "whisper_model": whisper_model,
                "language": language,
                "transcript_only": True,
            },
        )
        _keep_previous_transcript(meeting_dir)
        transcript = _write_transcript(
            meeting_dir, config, whisper_model, language,
            reuse_words=bool(getattr(args, "names_only", False)),
        )
        print(f"Transcript saved: {transcript_file}")
        print("Transcript-only mode: skipping note generation.")
        if not getattr(args, "no_deliver", False):
            _send_again_after_reprocess(meeting_dir, config)
        _maybe_delete_audio(meeting_dir, _wants_keep_audio(args, config))
        update_status(
            meeting_dir,
            {
                "state": STATE_DONE,
                "finished_at": iso_now(),
                "error": None,
                "transcript_only": True,
            },
        )
        print("Done!")
        return
    else:
        if not os.path.exists(audio_path):
            print(f"Error: No audio file found at {audio_path}", file=sys.stderr)
            sys.exit(1)

        print(f"Reprocessing: {meeting_name}")

        print("\n--- Transcription ---")
        _keep_previous_transcript(meeting_dir)
        transcript = _write_transcript(
            meeting_dir, config, whisper_model, language,
            reuse_words=bool(getattr(args, "names_only", False)),
        )
        print(f"Transcript saved: {transcript_file}")
        if not getattr(args, "no_deliver", False):
            _send_again_after_reprocess(meeting_dir, config)

        print("\n--- Note Generation ---")
        notes = generate_notes(transcript, meeting_name, meeting_date, model=model)

    if notes is None:
        _mark_failed(meeting_dir, "Failed to generate notes")
        print("Failed to generate notes.", file=sys.stderr)
        sys.exit(1)

    with open(notes_path, "w", encoding="utf-8") as f:
        f.write(notes)

    print(f"\nNotes saved: {notes_path}")
    if copy_to_clipboard(notes):
        print("Notes copied to clipboard — paste into Notion with Ctrl+V.")

    _maybe_delete_audio(meeting_dir, _wants_keep_audio(args, config))
    update_status(
        meeting_dir,
        {
            "state": STATE_DONE,
            "finished_at": iso_now(),
            "error": None,
            "transcript_only": False,
        },
    )
    print("Done!")


def cmd_list(_args):
    """List past meetings."""
    from meeting_notes.library import list_meetings

    meetings = list_meetings(OUTPUT_DIR)
    if not meetings:
        print("No meetings found.")
        return

    print("Past meetings:\n")
    for m in meetings:
        status = "notes ready" if m.has_notes else "no notes"
        print(f"  {m.date}  {m.title}  ({status})")


def cmd_stop(_args):
    """Ask the running recorder to flush audio and transcribe."""
    active = live_session(CONTROL_DIR)
    if active is None:
        stale = read_active(CONTROL_DIR)
        if stale is not None and not pid_alive(stale.get("pid")):
            clear_active(CONTROL_DIR, pid=stale.get("pid"))
        print("No recording session is running.", file=sys.stderr)
        sys.exit(1)
    folder = active.get("folder")
    pid = active.get("pid")
    if not folder:
        print("No recording session is running.", file=sys.stderr)
        sys.exit(1)
    sent = request_stop(CONTROL_DIR, folder, pid, break_ok=bool(active.get("break_ok")))
    print(f"Stop requested for {folder} (pid {pid}).")
    if sent:
        print("Sent CTRL_BREAK_EVENT to the recorder process group.")
    else:
        print("Signaled via stop file.")


class _DeliverLog:
    """Surface delivery progress on the console without the webhook credential."""

    def info(self, message, *args):
        print(message % args if args else message)

    def error(self, message, *args):
        print(message % args if args else message, file=sys.stderr)


def cmd_process(args):
    """Transcribe, summarize, and (for a watcher session) deliver a folder.

    Manual sessions are never delivered. Audio is deleted after the transcript
    is written unless ``--keep-audio`` or config ``keep_audio`` is set.
    """
    from meeting_notes.session_finish import SessionFinishError, finish_folder

    try:
        config = load_config(control_dir=CONTROL_DIR)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    meeting_dir = _resolve_folder(args.folder)
    if not os.path.isdir(meeting_dir):
        print(f"Error: Meeting folder not found: {meeting_dir}", file=sys.stderr)
        sys.exit(1)
    try:
        result = finish_folder(
            meeting_dir,
            config,
            model=args.model or DEFAULT_MODEL,
            whisper_model=args.whisper_model,
            language=args.language,
            keep_audio=_wants_keep_audio(args, config),
            control_dir=CONTROL_DIR,
        )
    except SessionFinishError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if result.get("delivered"):
        print(f"Delivered {meeting_dir}")
    elif session_mode_is_manual(meeting_dir):
        print("Manual session: transcript and notes are local only (not delivered).")


def session_mode_is_manual(folder):
    from meeting_notes.session import read_status

    return (read_status(folder) or {}).get("mode") != "watch"


def cmd_deliver(args):
    """POST a finished session's transcript to the configured webhook."""
    try:
        config = load_config(control_dir=CONTROL_DIR)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    meeting_dir = _resolve_folder(args.folder)
    if not os.path.isdir(meeting_dir):
        print(f"Error: Meeting folder not found: {meeting_dir}", file=sys.stderr)
        sys.exit(1)
    try:
        ok = deliver_folder(
            meeting_dir,
            config,
            control_dir=CONTROL_DIR,
            log=_DeliverLog(),
        )
    except DeliveryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if not ok:
        if not config.webhook_url:
            print(
                "Error: webhook_url is not configured. Set it in "
                "~/.meeting-notes/config.toml or MEETING_NOTES_WEBHOOK_URL.",
                file=sys.stderr,
            )
        else:
            print(
                "Error: delivery failed; the payload was saved to the outbox "
                "and will be retried by `meeting-notes watch`.",
                file=sys.stderr,
            )
        sys.exit(1)
    print(f"Delivered {meeting_dir}")


def _config_status_line():
    toml_path = os.path.join(CONTROL_DIR, "config.toml")
    json_path = os.path.join(CONTROL_DIR, "config.json")
    if os.path.exists(toml_path):
        config_path, found = toml_path, True
    elif os.path.exists(json_path):
        config_path, found = json_path, True
    else:
        config_path, found = toml_path, False
    return f"Config: {config_path} ({'found' if found else 'not found, using defaults'})"


def _print_watch_status():
    status = autostart_status(CONTROL_DIR)
    pid = read_watcher_pid(CONTROL_DIR)
    running = bool(pid) and pid_alive(pid)
    installed = "installed" if status["installed"] else "not installed"
    print(f"Autostart: {installed} ({status['detail']})")
    if running:
        print(f"Watcher process: running (pid {pid})")
    else:
        print("Watcher process: not running")
    print(describe_heartbeat(CONTROL_DIR))
    print(_config_status_line())
    print(f"Log: {os.path.join(CONTROL_DIR, 'watch.log')}")


def _log_watch(message, *args):
    try:
        logger, _path = configure_watch_logging(CONTROL_DIR)
        logger.error(message, *args)
    except Exception:
        pass


def _print_autostart_result(meta):
    removed = meta.get("removed_startup") or []
    if removed:
        print("Removed the old Startup-folder shortcut:")
        for path in removed:
            print(f"  {path}")
        print("The scheduled task replaces it.")
    print(f"Installed scheduled task {meta.get('task_name')}.")
    if meta.get("startup_trigger"):
        print("It runs hidden at system startup and at logon.")
    else:
        print("It runs hidden at logon.")
        print(
            "System startup was skipped because registering it needs an "
            "Administrator PowerShell. Logon still runs it. Rerun "
            "`meeting-notes autostart install` from an Administrator PowerShell "
            "to add the startup trigger."
        )
        detail = meta.get("startup_error") or ""
        if detail and "access is denied" not in detail.lower() and "Administrator PowerShell" not in detail:
            print(f"  {detail}")
    print("It also runs when the session unlocks.")
    if meta.get("resume_trigger"):
        print("It also runs on resume from sleep.")
    else:
        print("Resume-from-sleep could not be registered. Logon and unlock still run.")
        if meta.get("resume_error"):
            print(f"  {meta['resume_error']}")
    print("Each run starts a hidden watcher only when one is not already healthy.")
    print("If that start fails, it retries after 30 seconds, 60 seconds, and 120 seconds.")


def _print_launchd_result(meta):
    print("Installed LaunchAgent %s." % meta.get("label"))
    print("It runs at login, and again when the Mac wakes or the screen unlocks.")
    print("Each run starts a watcher only when one is not already healthy.")
    print("If that start fails, it retries after 30 seconds, 60 seconds, and 120 seconds.")
    print("A watcher that is recording is left alone.")
    print("Logs: %s" % os.path.join(CONTROL_DIR, "watch.log"))


def _cmd_install_launchd():
    from meeting_notes.launchd_agent import install_launch_agent

    try:
        meta = install_launch_agent(CONTROL_DIR)
    except AutostartError as exc:
        _log_watch("autostart install failed: %s", exc)
        print("Error: %s" % exc, file=sys.stderr)
        sys.exit(1)
    _print_launchd_result(meta)
    try:
        logger, _path = configure_watch_logging(CONTROL_DIR)
        logger.info(
            "autostart install: LaunchAgent %s triggers %s",
            meta.get("label"),
            ", ".join(meta.get("triggers") or []),
        )
    except Exception:
        pass
    result = ensure_until_running(CONTROL_DIR)
    print(result.user_message)
    if not result.ok:
        sys.exit(1)


def _cmd_install_autostart():
    if sys.platform == "darwin":
        _cmd_install_launchd()
        return
    if sys.platform != "win32":
        print("Autostart install is supported on Windows and macOS only.", file=sys.stderr)
        sys.exit(1)
    try:
        meta = install_autostart(CONTROL_DIR)
    except AutostartError as exc:
        _log_watch("autostart install failed: %s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    _print_autostart_result(meta)
    try:
        logger, _path = configure_watch_logging(CONTROL_DIR)
        logger.info(
            "autostart install: task %s triggers %s",
            meta.get("task_name"),
            ", ".join(meta.get("triggers") or []),
        )
    except Exception:
        pass
    result = ensure_until_running(CONTROL_DIR)
    print(result.user_message)
    if not result.ok:
        sys.exit(1)


def _cmd_uninstall_autostart():
    if sys.platform == "darwin":
        from meeting_notes.launchd_agent import uninstall_launch_agent

        removed = uninstall_launch_agent(CONTROL_DIR)
        if removed:
            print("Removed login autostart:")
            for item in removed:
                print("  %s" % item)
        else:
            print("Login autostart was not installed.")
        try:
            logger, _path = configure_watch_logging(CONTROL_DIR)
            logger.info("autostart uninstall: removed %s", ", ".join(removed) or "nothing")
        except Exception:
            pass
        return
    removed = uninstall_autostart(CONTROL_DIR)
    if removed:
        print("Removed login autostart:")
        for item in removed:
            print(f"  {item}")
    else:
        print("Login autostart was not installed.")
    try:
        logger, _path = configure_watch_logging(CONTROL_DIR)
        logger.info("autostart uninstall: removed %s", ", ".join(removed) or "nothing")
    except Exception:
        pass


def cmd_autostart(args):
    """Install, remove, or inspect login autostart."""
    command = args.autostart_command
    if command == "supervise":
        if sys.platform != "darwin":
            print("The launchd supervisor is macOS only.", file=sys.stderr)
            sys.exit(1)
        from meeting_notes.launchd_agent import supervise

        supervise(CONTROL_DIR)
        return
    if command == "install":
        _cmd_install_autostart()
        return
    if command == "uninstall":
        _cmd_uninstall_autostart()
        return
    if command == "status":
        _print_watch_status()
        return
    print("Error: expected install, uninstall, or status.", file=sys.stderr)
    sys.exit(2)


def cmd_permissions(args):
    """Report or request Screen & System Audio Recording for the audio helper."""
    from meeting_notes.permissions_report import (
        permission_warning,
        read_screen_permission,
        request_screen_permission,
    )

    action = args.permissions_command
    if action == "request":
        status = request_screen_permission()
    else:
        status = read_screen_permission()
    print("Meeting Audio Capture screen recording: %s" % status)
    warning = permission_warning(status)
    if warning:
        print(warning)
        sys.exit(1)
    if status == "unknown":
        print("The helper did not report a permission state. Rebuild it with scripts/setup_macos.sh.")
        sys.exit(1)


def cmd_speakers(args):
    """Copy the unpacked Meet extension and print the one-time Chrome steps."""
    from meeting_notes.extension_install import install_extension

    config = _load_config_lenient()
    try:
        folder = install_extension(CONTROL_DIR, config.speaker_bridge_port)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if args.path:
        print(folder)
        return
    print(f"Copied the Meet speaker extension to:\n  {folder}\n")
    print("One-time setup in Chrome:")
    print("  1. Open chrome://extensions")
    print("  2. Turn on Developer mode")
    print("  3. Click Load unpacked")
    print("  4. Choose the folder above")
    print()
    presence = int(config.speaker_bridge_port) + 1
    print(
        "The extension sends the Meet code and participant names to"
    )
    print(f"127.0.0.1:{presence}/presence so the watcher can start the session")
    print("and name speakers. If you turn captions on (CC button, visible only")
    print(
        f"to you), caption speakers also go to 127.0.0.1:{config.speaker_bridge_port}"
    )
    print("while a recording is running. Other people in the call cannot see it.")
    print("After every update of this folder, open chrome://extensions and click")
    print("Reload on Meeting Notes Speaker Tags.")
    print("Recording still works without the extension; remote lines are then")
    print("labeled Them.")


def cmd_watch(args):
    """Detect Google Meet calls and record transcript-only sessions."""
    selected = sum(
        bool(flag) for flag in (args.install, args.uninstall, args.status, args.ensure)
    )
    if selected > 1:
        print(
            "Error: pass only one of --ensure, --install, --uninstall, or --status.",
            file=sys.stderr,
        )
        sys.exit(2)
    if args.status:
        _print_watch_status()
        return
    if args.uninstall:
        _cmd_uninstall_autostart()
        return
    if args.install:
        _cmd_install_autostart()
        return
    if args.ensure:
        if sys.platform not in ("win32", "darwin"):
            print(
                "meeting-notes watch --ensure requires Windows or macOS.",
                file=sys.stderr,
            )
            sys.exit(1)
        result = ensure_until_running(CONTROL_DIR)
        print(result.user_message)
        sys.exit(0 if result.ok else 1)
    if sys.platform not in ("win32", "darwin"):
        print(
            "meeting-notes watch requires Windows or macOS "
            "(call detection is implemented for those systems).",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        config = load_config(control_dir=CONTROL_DIR)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        try:
            # Also into watch.log: a watcher that cannot start because of its
            # config file must say so where people look.
            logger, _path = configure_watch_logging(CONTROL_DIR)
            logger.error("Watcher not started: the config file cannot be read: %s", exc)
        except Exception:
            pass
        sys.exit(1)
    log_path = os.path.join(CONTROL_DIR, WATCH_LOG_FILENAME)
    sources = []
    if config.watch_google_meet:
        sources.append("Google Meet")
    if config.watch_slack_huddle:
        sources.append("Slack Huddle")
    watching = " and ".join(sources) if sources else "no call sources"
    print(f"Watching for {watching}. Log: {log_path}")
    print("Press Ctrl+C to stop the watcher.")
    try:
        serve(config, CONTROL_DIR, OUTPUT_DIR)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _add_transcript_flags(parser):
    parser.add_argument(
        "--transcript-only",
        action="store_true",
        help="Record and transcribe only; do not call claude or write notes.md",
    )
    parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Alias for --transcript-only",
    )


def installed_from(control_dir=None):
    """What the installer recorded about this copy, or {}."""
    import json

    path = os.path.join(control_dir or CONTROL_DIR, "installed-from.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _version_text():
    from meeting_notes.watch_guard import package_version

    text = "meeting-notes " + package_version()
    stamp = installed_from()
    if stamp.get("commit"):
        text += " (commit %s" % str(stamp["commit"])[:12]
        if stamp.get("dirty"):
            text += ", with uncommitted changes"
        if stamp.get("installed_at"):
            text += ", installed %s" % stamp["installed_at"]
        text += ")"
    return text


def build_parser():
    parser = argparse.ArgumentParser(
        prog="meeting-notes",
        description="Privacy-first local meeting notes generator (Mac + Windows)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=_version_text(),
        help="Print the version and the commit this copy was installed from",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # start
    start_parser = subparsers.add_parser("start", help="Record and process a meeting")
    start_parser.add_argument("name", help="Meeting name")
    start_parser.add_argument(
        "--model", help=f"Claude model for note generation (default: {DEFAULT_MODEL})"
    )
    start_parser.add_argument(
        "--whisper-model",
        help=f"Whisper model size (default: {DEFAULT_WHISPER_MODEL})",
    )
    start_parser.add_argument(
        "--language",
        help=f"Language code to force, or 'auto' to detect (default: {DEFAULT_LANGUAGE})",
    )
    start_parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep audio.wav on disk (default: deleted after notes are generated)",
    )
    _add_transcript_flags(start_parser)
    start_parser.add_argument(
        "--automated",
        action="store_true",
        help="Unique session folder and mode=watch (used by `meeting-notes watch`)",
    )
    start_parser.add_argument(
        "--output-dir",
        help="Write into this session directory instead of allocating one",
    )
    start_parser.add_argument("--meet-code", help="Google Meet code, stored in status.json")
    start_parser.add_argument("--window-title", help="Browser window title, stored in status.json")
    start_parser.add_argument(
        "--meet-participants",
        help="Comma-separated Meet participant names from the Chrome extension, stored in status.json",
    )
    start_parser.add_argument(
        "--joined-at",
        help="ISO 8601 join time with offset, stored in status.json",
    )
    start_parser.add_argument(
        "--source",
        help="Call source stored in status.json (used by meeting-notes watch)",
    )
    start_parser.set_defaults(func=cmd_start)

    # reprocess
    reprocess_parser = subparsers.add_parser(
        "reprocess",
        help="Re-run transcription and note generation on an existing meeting",
    )
    reprocess_parser.add_argument("folder", help="Meeting folder name (from 'meeting-notes list')")
    reprocess_parser.add_argument(
        "--participants",
        help="Comma-separated names of the people in the call. Added to Whisper's "
        "spelling hints; when Meet reported nobody and exactly one other person is "
        "listed (a 1:1 Slack Huddle), their name replaces Them",
    )
    reprocess_parser.add_argument(
        "--model", help=f"Claude model for note generation (default: {DEFAULT_MODEL})"
    )
    reprocess_parser.add_argument(
        "--whisper-model",
        help=f"Whisper model size (default: {DEFAULT_WHISPER_MODEL})",
    )
    reprocess_parser.add_argument(
        "--language",
        help=f"Language code to force, or 'auto' to detect (default: {DEFAULT_LANGUAGE})",
    )
    reprocess_parser.add_argument(
        "--notes-only",
        action="store_true",
        help="Only regenerate notes from existing transcript (skip transcription)",
    )
    reprocess_parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep audio.wav on disk (default: deleted after notes are generated)",
    )
    reprocess_parser.add_argument(
        "--names-only",
        action="store_true",
        help="Name speakers again from the words of the last transcription "
        "(words.json) without running Whisper; falls back to a full "
        "transcription when that file is missing or the audio changed",
    )
    reprocess_parser.add_argument(
        "--no-deliver",
        action="store_true",
        help="Do not send the new transcript of a watcher session to the "
        "webhook and archive again",
    )
    _add_transcript_flags(reprocess_parser)
    reprocess_parser.set_defaults(func=cmd_reprocess)

    # list
    list_parser = subparsers.add_parser("list", help="List past meetings")
    list_parser.set_defaults(func=cmd_list)

    stop_parser = subparsers.add_parser(
        "stop",
        help="Gracefully stop the running recording (flush audio, then transcribe)",
    )
    stop_parser.set_defaults(func=cmd_stop)

    deliver_parser = subparsers.add_parser(
        "deliver",
        help="POST a finished session transcript to the configured webhook",
    )
    deliver_parser.add_argument("folder", help="Meeting folder name or absolute path")
    deliver_parser.set_defaults(func=cmd_deliver)

    process_parser = subparsers.add_parser(
        "process",
        help="Transcribe and summarize a session folder from its audio",
    )
    process_parser.add_argument("folder", help="Meeting folder name or absolute path")
    process_parser.add_argument(
        "--model", help=f"Claude model for note generation (default: {DEFAULT_MODEL})"
    )
    process_parser.add_argument(
        "--whisper-model",
        help=f"Whisper model size (default: {DEFAULT_WHISPER_MODEL})",
    )
    process_parser.add_argument(
        "--language",
        help=f"Language code to force, or 'auto' to detect (default: {DEFAULT_LANGUAGE})",
    )
    process_parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep the wav files after the transcript is written",
    )
    process_parser.set_defaults(func=cmd_process)

    watch_parser = subparsers.add_parser(
        "watch",
        help="Watch for a Google Meet or Slack Huddle and record a transcript",
    )
    watch_parser.add_argument(
        "--ensure",
        action="store_true",
        help=(
            "If no healthy watcher is running, start one hidden and exit. "
            "A healthy watcher makes this return immediately."
        ),
    )
    watch_parser.add_argument(
        "--install",
        action="store_true",
        help="Same as `meeting-notes autostart install`",
    )
    watch_parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Same as `meeting-notes autostart uninstall`",
    )
    watch_parser.add_argument(
        "--status",
        action="store_true",
        help="Show the scheduled task, the watcher process, and the heartbeat",
    )
    watch_parser.set_defaults(func=cmd_watch)

    autostart_parser = subparsers.add_parser(
        "autostart",
        help="Start the watcher at login (Windows scheduled task or macOS LaunchAgent)",
    )
    autostart_subs = autostart_parser.add_subparsers(dest="autostart_command", required=True)
    autostart_subs.add_parser(
        "install",
        help="Register a per-user scheduled task that runs watch --ensure",
    )
    autostart_subs.add_parser(
        "uninstall",
        help="Remove the scheduled task and any Startup-folder shortcut",
    )
    autostart_subs.add_parser(
        "status",
        help="Show the scheduled task, the watcher process, and the heartbeat",
    )
    autostart_subs.add_parser(
        "supervise",
        help="LaunchAgent entry point: ensure the watcher, then again on wake and unlock",
    )
    autostart_parser.set_defaults(func=cmd_autostart)

    permissions_parser = subparsers.add_parser(
        "permissions",
        help="Check or request Screen & System Audio Recording for Meeting Audio Capture",
    )
    permissions_subs = permissions_parser.add_subparsers(
        dest="permissions_command", required=True
    )
    permissions_subs.add_parser(
        "check",
        help="Print whether Meeting Audio Capture is allowed to record system audio",
    )
    permissions_subs.add_parser(
        "request",
        help="Show the macOS prompt for Meeting Audio Capture",
    )
    permissions_parser.set_defaults(func=cmd_permissions)

    speakers_parser = subparsers.add_parser(
        "speakers",
        help="Install the Chrome extension that reads Google Meet speaker names",
    )
    speakers_parser.add_argument(
        "--path",
        action="store_true",
        help="Print the extension folder and do not print the setup steps",
    )
    speakers_parser.set_defaults(func=cmd_speakers)

    extension_parser = subparsers.add_parser(
        "extension",
        help="Install or check the Chrome extension that reports Meet participants",
    )
    extension_subs = extension_parser.add_subparsers(dest="extension_command")
    ext_install = extension_subs.add_parser("install", help="Copy the extension and print Chrome reload steps")
    ext_install.add_argument("--path", action="store_true", help="Print the extension folder only")
    extension_subs.add_parser("status", help="Whether the watcher has heard from the extension")
    extension_parser.set_defaults(func=cmd_extension, extension_command="install")

    selftest_parser = subparsers.add_parser(
        "selftest",
        help="Health check: watcher, helper, config; --capture/--e2e record a test clip and check sync and naming",
    )
    selftest_parser.add_argument("--capture", action="store_true", help="Record a 3-voice clip through the real capture path")
    selftest_parser.add_argument("--e2e", action="store_true", help="--capture, then name the speakers from a Meet timeline for the clip")
    selftest_parser.add_argument("--verify-signed", action="store_true", help="Prove the signed helper captures audio and switch to it")
    selftest_parser.add_argument("--model", default=None, help="Whisper model for --e2e (default: config whisper_model)")
    selftest_parser.add_argument("--keep", action="store_true", help="Keep the temporary recording")
    selftest_parser.set_defaults(func=cmd_selftest)

    return parser


def cmd_selftest(args):
    from meeting_notes.selftest import run

    report = run(args, _load_config_lenient())
    sys.exit(0 if report.ok else 1)


def cmd_extension(args):
    """Install or report the Meet Chrome extension."""
    if getattr(args, "extension_command", None) == "status":
        return cmd_extension_status(args)
    return cmd_speakers(args)


def cmd_extension_status(args):
    """Show whether the watcher has heard from the Meet extension."""
    import json
    import urllib.request

    from meeting_notes.extension_install import inspect_extension_state
    from meeting_notes.meet_presence import presence_port

    state = inspect_extension_state(CONTROL_DIR)
    folder = state["installed_dir"]
    if state["installed_version"]:
        print(
            f"Installed copy: {folder} "
            f"(version {state['installed_version']}, expected Chrome ID {state['installed_id']})"
        )
    else:
        print(f"Installed copy not found at {folder}. Run: meeting-notes extension install")
    if state["chrome_accessible"]:
        for entry in state["loaded_entries"]:
            print(
                f"Chrome loaded ({entry['profile']}): ID {entry['id']} "
                f"version {entry.get('version') or '?'} from {entry.get('path') or '?'}"
            )
        for item in state["mismatches"]:
            if item.get("path_differs"):
                print(
                    f"Mismatch: Chrome loads a different folder than {folder}. "
                    "Reloading in chrome://extensions reads that folder's manifest, not the installed copy."
                )
            elif item.get("version_differs"):
                print(
                    f"Out of date in Chrome: Chrome still holds version {item.get('version')}, "
                    f"disk has {state['installed_version']}. Click Reload in chrome://extensions."
                )
        if not state["loaded_entries"]:
            print("Chrome Preferences readable: extension is not loaded in any Chrome profile.")
    else:
        print(
            "Chrome Preferences not readable from this shell (macOS App Data protection). "
            f"Verify in chrome://extensions that the ID is {state['installed_id']}."
        )
    config = _load_config_lenient()
    port = presence_port(getattr(config, "speaker_bridge_port", 8765))
    health = "http://127.0.0.1:%s/health" % port
    try:
        with urllib.request.urlopen(health, timeout=2) as resp:
            body = resp.read().decode("utf-8", "replace")
        print(f"Presence listener: {health} -> {body.strip()}")
    except OSError:
        print(f"Presence listener: {health} not reachable (is the watcher running?)")
    beat = os.path.join(CONTROL_DIR, "heartbeat.json")
    seen = "unknown"
    if os.path.isfile(beat):
        try:
            with open(beat, encoding="utf-8") as handle:
                seen = json.load(handle).get("extension_presence") or "never"
        except (OSError, ValueError):
            seen = "unknown"
    print(f"Watcher last heard from the extension: {seen}")
    if seen == "never":
        print("If Chrome already has the extension, click Reload on")
        print("chrome://extensions, then join a Meet. If it is not loaded,")
        print("run: meeting-notes extension install")

def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
