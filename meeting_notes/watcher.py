"""Long-running call watcher (Google Meet and Slack Huddle).

The loop is platform-neutral: detectors, the session launcher, and delivery
are injected. On Windows, `serve` wires the window and mic probes and a
hidden recorder subprocess. The mic probe ORs the consent-store registry with
WASAPI capture sessions. On macOS the same loop uses the audio helper for
window titles and for which app is using the microphone. One session records
at a time. A call that is already in progress keeps going if the other source
appears; a manual session blocks a watcher start for the rest of that call.
"""

import logging
import logging.handlers
import os
import subprocess
import sys
import shutil
import threading
import time
import traceback
from dataclasses import dataclass

from meeting_notes.autostart import find_pythonw
from meeting_notes.watch_guard import (
    HEARTBEAT_INTERVAL_SECONDS,
    Heartbeat,
    acquire_instance_lock,
    clear_instance,
    consume_start_reason,
    maybe_send_health,
    package_version,
    read_heartbeat,
    read_instance,
    read_watcher_recording,
    write_instance,
)
from meeting_notes.deliver import deliver_folder, retry_outbox
from meeting_notes.device_log import DEVICE_LOG_FILENAME, read_new_device_events
from meeting_notes.meet_detect import session_name
from meeting_notes.session import (
    allocate_meeting_dir,
    clear_watcher_pid,
    iso_now,
    live_session,
    outbox_dir,
    pid_alive,
    read_status,
    request_stop,
    update_status,
    write_watcher_pid,
    LOG_FILENAME,
)


CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


def _transcript_ready(folder):
    from meeting_notes.session_finish import transcript_ready

    return transcript_ready(folder)


def _folder_has_audio(folder):
    from meeting_notes.session_finish import folder_has_audio

    return folder_has_audio(folder)


_RUNNING = {"recording", "transcribing", "running"}
_FINISHED_OK = {"done"}
_FINISHED_BAD = {"failed", "exited", "timeout"}

# Background transcription runs at low priority so a live recording is not hurt.
BACKGROUND_NICE = 10
# A recording that fails to start, or ends while the call is still on, is
# started again this many times per call.
MAX_CALL_RESTARTS = 3
RESTART_DELAY_SECONDS = 5.0
# A watcher recording with no call is stopped after the join and leave holds
# plus this margin.
ORPHAN_EXTRA_SECONDS = 60.0
# A folder whose background transcription keeps failing is retried with a
# growing pause, then left alone until someone runs `meeting-notes process`.
MAX_FINISH_ATTEMPTS = 5
FINISH_RETRY_BASE_SECONDS = 300.0


def _stop_was_requested(folder):
    from meeting_notes.session import session_stop_path

    try:
        return os.path.isfile(session_stop_path(folder))
    except Exception:
        return False
TICK_ERROR_PAUSE_SECONDS = 2.0


def _thread_background(fn):
    """Run ``fn`` on a daemon thread (delivery must never block tick())."""
    thread = threading.Thread(target=fn, name="watcher-background", daemon=True)
    thread.start()
    return thread


def _default_background():
    return _thread_background


def build_process_argv(folder, executable=None):
    """Argv for a low-priority `meeting-notes process <folder>`."""
    program = executable or find_pythonw()
    argv = [program, "-m", "meeting_notes.cli", "process", folder]
    if sys.platform != "win32":
        nice = shutil.which("nice")
        if nice:
            argv = [nice, "-n", str(BACKGROUND_NICE)] + argv
    return argv


def spawn_process_folder(folder, popen=None):
    """Transcribe an unfinished folder in a separate, niced, detached process."""
    log_handle = open(os.path.join(folder, "resume.log"), "a", encoding="utf-8")
    kwargs = hidden_popen_kwargs()
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    try:
        proc = (popen or subprocess.Popen)(
            build_process_argv(folder),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
    except Exception:
        log_handle.close()
        raise
    log_handle.close()  # the child holds its own copy of the descriptor
    return proc


def _default_resumer():
    return spawn_process_folder


@dataclass
class SessionSpec:
    name: str
    folder: str
    meet_code: str
    window_title: str
    joined_at: str
    transcript_only: bool
    whisper_model: str
    language: str
    source: str = ""
    meet_participants: tuple = ()


@dataclass
class RunningSession:
    folder: str
    pid: int
    popen: object = None
    log_handle: object = None
    break_ok: bool = False


def build_start_argv(spec, executable=None):
    """Argv for a hidden `meeting-notes start` of one watcher session."""
    program = executable or find_pythonw()
    argv = [
        program,
        "-m",
        "meeting_notes.cli",
        "start",
        spec.name,
        "--output-dir",
        spec.folder,
        "--automated",
        "--whisper-model",
        spec.whisper_model,
        "--language",
        spec.language,
        "--joined-at",
        spec.joined_at,
    ]
    if spec.transcript_only:
        argv.append("--transcript-only")
    if spec.meet_code:
        argv.extend(["--meet-code", spec.meet_code])
    if spec.window_title:
        argv.extend(["--window-title", spec.window_title])
    if getattr(spec, "source", ""):
        argv.extend(["--source", spec.source])
    return argv


def hidden_popen_kwargs():
    """Creation flags for a recorder with no console, in its own process group.

    CREATE_NEW_PROCESS_GROUP lets `meeting-notes stop` target CTRL_BREAK_EVENT
    at this pid. CREATE_NO_WINDOW keeps python.exe from flashing a console.
    pythonw has no console either way; the stop file is what actually ends a
    hidden process. CTRL_BREAK is a best-effort extra.
    """
    if sys.platform != "win32":
        return {}
    return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}


class FileLockStore:
    def __init__(self, control_dir):
        self.control_dir = control_dir

    def current(self):
        return live_session(self.control_dir)


class SubprocessLauncher:
    """Start `meeting-notes start` and stop it via the session STOP file."""

    def __init__(self, control_dir, popen=None):
        self.control_dir = control_dir
        self._popen = popen or subprocess.Popen

    def start(self, spec):
        os.makedirs(spec.folder, exist_ok=True)
        log_path = os.path.join(spec.folder, "recorder.log")
        log_handle = open(log_path, "a", encoding="utf-8")
        argv = build_start_argv(spec)
        kwargs = hidden_popen_kwargs()
        if sys.platform != "win32":
            # Own session: a launchd kill of the watcher must not take down a
            # recording or the transcription that follows it.
            kwargs["start_new_session"] = True
        try:
            proc = self._popen(
                argv,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                **kwargs,
            )
        except Exception:
            log_handle.close()
            raise
        return RunningSession(
            folder=spec.folder,
            pid=proc.pid,
            popen=proc,
            log_handle=log_handle,
            # Stop file only. CTRL_BREAK against pythonw (no console) kills the
            # process group, and the child dies before Whisper starts.
            break_ok=False,
        )

    def request_stop(self, session):
        # The stop file first. A failed status write must never leave the
        # recorder running after the call has ended.
        request_stop(
            self.control_dir,
            session.folder,
            session.pid,
            break_ok=session.break_ok,
        )
        try:
            update_status(session.folder, {"left_at": iso_now()})
        except Exception:
            pass

    def state(self, session):
        status = read_status(session.folder) or {}
        file_state = status.get("state")
        proc = session.popen
        if proc is not None:
            code = proc.poll()
            if code is None:
                return file_state or "recording"
            if file_state in ("done", "failed"):
                self._close_log(session)
                return file_state
            self._close_log(session)
            if code == 0 and file_state:
                return file_state
            return "failed" if code != 0 else (file_state or "done")
        if file_state in ("recording", "transcribing") and session.pid:
            if not pid_alive(session.pid):
                # Read again: the process may have finished between the two
                # checks above.
                latest = (read_status(session.folder) or {}).get("state")
                if latest in ("recording", "transcribing"):
                    return "exited"
                return latest or "exited"
            return file_state
        if file_state:
            return file_state
        if session.pid and pid_alive(session.pid):
            return "recording"
        return "exited"

    def _close_log(self, session):
        handle = session.log_handle
        session.log_handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


class MeetWatcher:
    def __init__(
        self,
        config,
        detector,
        launcher,
        deliver_fn,
        lock_store,
        outbox_retry,
        sleep,
        monotonic,
        wall_iso,
        wall_datetime,
        output_dir,
        log,
        heartbeat=None,
        background=None,
        resumer=None,
    ):
        self.config = config
        self.detector = detector
        self.launcher = launcher
        self.deliver_fn = deliver_fn
        self.lock_store = lock_store
        self.outbox_retry = outbox_retry
        self.sleep = sleep
        self.monotonic = monotonic
        self.wall_iso = wall_iso
        self.wall_datetime = wall_datetime
        self.output_dir = output_dir
        self.log = log
        self.heartbeat = heartbeat if heartbeat is not None else None
        self.activity = "idle"
        self._last_beat_state = None
        self._last_session_folder = None
        self._last_session_pid = None
        from meeting_notes.meet_detect import CallDebouncer

        self.debouncer = CallDebouncer(
            config.join_debounce_seconds,
            config.leave_debounce_seconds,
        )
        self.session = None
        self.suppressed = False
        self.delivered = False
        self._last_outbox = None
        self._last_seen_key = None
        self._device_log_offsets = {}
        self._stop_requested_for = None
        self._background = background if background is not None else _default_background()
        self._resumer = resumer if resumer is not None else _default_resumer()
        # Sessions whose recorder was told to stop and is still transcribing.
        self._finishing = []
        # Folders waiting for, or running, a background `process` child.
        self._resume_queue = []
        self._resume_running = None
        self._resume_started = set()
        self._started = False
        self.tick_errors = 0
        # Restarts of a recording that failed or died while the call is on.
        self._call_restarts = 0
        self._restart_at = None
        # When a watcher recording was first seen running with no call.
        self._orphan_since = None
        # Set by SIGTERM: leave a running recording alone on the way out. The
        # next watcher adopts it.
        self.detach_on_stop = False
        self._resume_retry_at = {}
        self._outbox_busy = threading.Event()

    def start(self):
        """One-time startup. Never blocks on transcription."""
        if self._started:
            return
        self._started = True
        try:
            self._resume_unfinished()
        except Exception:
            self.log.error("Could not queue unfinished sessions: %s", traceback.format_exc())
        self._retry_outbox_background()
        self._last_outbox = self.monotonic()

    def run(self, stop_event=None, max_ticks=None):
        self.start()
        ticks = 0
        while max_ticks is None or ticks < max_ticks:
            if stop_event is not None and stop_event.is_set():
                self.shutdown()
                return
            self.safe_tick()
            ticks += 1
            self._safe_sleep(self.config.poll_interval_seconds)

    def safe_tick(self):
        """tick() that logs an exception and keeps the loop alive."""
        try:
            self.tick()
            self.tick_errors = 0
        except Exception:
            self.tick_errors += 1
            self.log.error(
                "Watcher tick failed (%s in a row); continuing: %s",
                self.tick_errors,
                traceback.format_exc(),
            )
            try:
                self._beat()
            except Exception:
                pass
            self._safe_sleep(TICK_ERROR_PAUSE_SECONDS)

    def _safe_sleep(self, seconds):
        try:
            self.sleep(max(0.0, float(seconds)))
        except Exception:
            self.log.error("Sleep failed; continuing: %s", traceback.format_exc())
            try:
                time.sleep(max(0.0, min(float(seconds), 5.0)))
            except Exception:
                pass

    def tick(self):
        now = self.monotonic()
        if (
            self._last_outbox is not None
            and now - self._last_outbox >= self.config.outbox_retry_seconds
        ):
            # Network calls stay off this thread: a webhook that hangs must
            # not stop call detection or the heartbeat.
            self._retry_outbox_background()
            self._last_outbox = now
        # arming: after the first coincident sample, either signal may finish
        # the join hold (the Meet tab does not have to stay focused).
        # active/dropping: a mute or a background tab must not look like a hangup.
        in_call = self.debouncer.phase in ("arming", "active", "dropping")
        sighting = self.detector.poll(in_call=in_call)
        self._log_signal(sighting)
        events = self.debouncer.update(sighting, now)
        for event in events:
            if event == "join":
                self._on_join()
            elif event == "leave":
                self._on_leave()
        self._poll_child()
        self._restart_if_due(now)
        self._stop_orphan_if_due(now)
        self._poll_finishing()
        self._poll_resume()
        if self.session is not None:
            self._mirror_device_log(self.session.folder)
        self._beat()

    def _active_watch_recording(self):
        """Live watcher session from the lock, or None.

        The recorder is a child process. Its ``active.json`` (mode ``watch``)
        is what makes the heartbeat say recording when this process's own
        activity flag is still idle.
        """
        current_fn = getattr(self.lock_store, "current", None)
        if current_fn is None:
            return None
        try:
            current = current_fn()
        except Exception:
            return None
        if not isinstance(current, dict) or current.get("mode") != "watch":
            return None
        return current

    def _recording_marker(self):
        active = self._active_watch_recording()
        if active is not None:
            return active.get("folder") or active.get("folder_name"), active.get("pid")
        if self.activity == "recording" and self.session is not None:
            return self.session.folder, self.session.pid
        return None, None

    def health_state(self):
        folder, pid = self._recording_marker()
        if folder or pid or self.activity == "recording":
            return "recording"
        return "idle"

    def _beat(self):
        heartbeat = self.heartbeat
        if heartbeat is None:
            return
        state = self.health_state()
        folder, pid = (None, None)
        if state == "recording":
            folder, pid = self._recording_marker()
        force = (
            state != self._last_beat_state
            or folder != self._last_session_folder
            or pid != self._last_session_pid
        )
        self._last_beat_state = state
        self._last_session_folder = folder
        self._last_session_pid = pid
        try:
            heartbeat.beat(
                force=force,
                state=state,
                session_folder=folder,
                session_pid=pid,
            )
        except Exception as exc:
            self.log.error("Could not write the heartbeat: %s", exc)

    def shutdown(self):
        """Stop a recording we started and deliver it before the process exits."""
        if self.detach_on_stop:
            if self.session is not None and not self.delivered:
                self.log.info(
                    "Leaving the recording %s running; the next watcher takes it over.",
                    self.session.folder,
                )
            self.session = None
            return
        if self.session is not None and not self.delivered:
            self._on_leave()
            self._poll_finishing()
        else:
            self.session = None

    def _log_signal(self, sighting):
        key = sighting.key if sighting is not None else None
        if key == self._last_seen_key:
            return
        if key:
            self.log.info("Call signal present: %s", sighting.window_title)
        elif self._last_seen_key:
            self.log.info("Call signal lost")
        self._last_seen_key = key

    def _on_join(self):
        self._call_restarts = 0
        self._restart_at = None
        active = None
        try:
            active = self.lock_store.current()
        except Exception as exc:
            self.log.error("Could not read the session lock: %s", exc)
        if active is not None:
            if active.get("mode") == "watch" and active.get("folder"):
                self._adopt(active)
                return
            self.suppressed = True
            self.session = None
            pending = getattr(self.debouncer.active, "source", "") or "call"
            self.log.warning(
                "Not starting a %s recording: a session is already running "
                "(pid %s, mode %s, folder %s).",
                pending,
                active.get("pid"),
                active.get("mode"),
                active.get("folder"),
            )
            return
        self._start_recording()

    def _adopt(self, active):
        """Take over a recording an earlier watcher started.

        The recorder is its own process and outlives the watcher. Without
        this, a watcher that restarted mid-call ignored the recording, nobody
        told it to stop when the call ended, and it kept recording the room.
        """
        self.session = RunningSession(folder=active.get("folder"), pid=active.get("pid"))
        self.suppressed = False
        self.delivered = False
        self._stop_requested_for = None
        self._orphan_since = None
        self.activity = "recording"
        self.log.warning(
            "Took over the recording already running for this call: %s (pid %s).",
            active.get("folder"),
            active.get("pid"),
        )
        self._beat()

    def _start_recording(self):
        """Start a recorder for the call the debouncer holds. True on success."""
        sighting = self.debouncer.active
        if sighting is None:
            return False
        when = self.wall_datetime()
        name = session_name(sighting, when=when)
        folder = allocate_meeting_dir(
            self.output_dir,
            name,
            unique=True,
            when=when,
        )
        spec = SessionSpec(
            name=name,
            folder=folder,
            meet_code=sighting.meet_code,
            window_title=sighting.window_title,
            meet_participants=tuple(getattr(sighting, "participants", None) or ()),
            joined_at=self.wall_iso(),
            transcript_only=bool(self.config.watcher_transcript_only),
            whisper_model=self.config.whisper_model,
            language=self.config.language,
            source=getattr(sighting, "source", "") or "",
        )
        try:
            self.session = self.launcher.start(spec)
        except Exception as exc:
            self.suppressed = True
            self.session = None
            self.log.error("Failed to start session: %s", exc)
            self._schedule_restart("the recorder could not be started")
            return False
        self.delivered = False
        self.suppressed = False
        self._stop_requested_for = None
        self.activity = "recording"
        self.log.info(
            "Started transcript session %s (%s, source %s)",
            folder,
            name,
            spec.source or "unspecified",
        )
        self._beat()
        return True

    def _schedule_restart(self, why):
        """Try again shortly while the same call is still on (three times)."""
        if self._call_restarts >= MAX_CALL_RESTARTS:
            self.log.error(
                "Not restarting the recording again for this call (%s; %s restarts used).",
                why,
                self._call_restarts,
            )
            self._restart_at = None
            return
        self._call_restarts += 1
        self._restart_at = self.monotonic() + RESTART_DELAY_SECONDS
        self.log.warning(
            "Recording will be restarted in %.0fs (%s; restart %s of %s).",
            RESTART_DELAY_SECONDS,
            why,
            self._call_restarts,
            MAX_CALL_RESTARTS,
        )

    def _restart_if_due(self, now):
        if self._restart_at is None or now < self._restart_at:
            return
        self._restart_at = None
        if self.debouncer.phase not in ("active", "dropping"):
            return
        if self.session is not None and not self.delivered:
            return
        try:
            if self.lock_store.current() is not None:
                return
        except Exception:
            pass
        self._start_recording()

    def _stop_orphan_if_due(self, now):
        """Stop a watcher recording that is running with no call in sight.

        Happens when the watcher was restarted and the call ended before the
        new one could take the recording over.
        """
        if self.session is not None or self.debouncer.phase != "idle":
            self._orphan_since = None
            return
        active = self._active_watch_recording()
        if active is None or not active.get("folder"):
            self._orphan_since = None
            return
        if self._orphan_since is None:
            self._orphan_since = now
            return
        limit = (
            float(self.config.join_debounce_seconds)
            + float(self.config.leave_debounce_seconds)
            + ORPHAN_EXTRA_SECONDS
        )
        if now - self._orphan_since < limit:
            return
        self._orphan_since = None
        session = RunningSession(folder=active.get("folder"), pid=active.get("pid"))
        self.log.warning(
            "Stopping %s (pid %s): it is still recording and no call has been "
            "seen for %.0fs.",
            session.folder,
            session.pid,
            limit,
        )
        try:
            self.launcher.request_stop(session)
        except Exception as exc:
            self.log.error("Failed to signal stop for %s: %s", session.folder, exc)
            return
        self._finishing.append(
            {
                "session": session,
                "deadline": self.monotonic() + float(self.config.transcribe_timeout_seconds),
            }
        )

    def _on_leave(self):
        session = self.session
        suppressed = self.suppressed
        self.session = None
        self.suppressed = False
        if session is not None and session.folder == self._stop_requested_for:
            return
        if suppressed or session is None:
            self.activity = "idle"
            self.log.info("Call ended with no watcher recording to stop.")
            self._beat()
            return
        if self.delivered:
            self.activity = "idle"
            self.log.info("Call ended; session %s was already delivered.", session.folder)
            self._beat()
            return
        self._stop_requested_for = session.folder
        self.log.info("Call ended; stopping %s", session.folder)
        try:
            self._mirror_device_log(session.folder)
            try:
                self.launcher.request_stop(session)
            except Exception as exc:
                self.log.error("Failed to signal stop for %s: %s", session.folder, exc)
            # Transcription and delivery continue in the recorder child (or a
            # background process). Return to watching at once so a back-to-back
            # call is picked up; _poll_finishing() collects the result later.
            self._finishing.append(
                {
                    "session": session,
                    "deadline": self.monotonic() + float(self.config.transcribe_timeout_seconds),
                }
            )
            self.delivered = True
        finally:
            self.activity = "idle"
            self._beat()

    def _poll_finishing(self):
        """Collect sessions whose recorder is transcribing in the background."""
        remaining = []
        for entry in self._finishing:
            session = entry["session"]
            try:
                state = self.launcher.state(session)
            except Exception as exc:
                self.log.error("Could not read session state: %s", exc)
                remaining.append(entry)
                continue
            popen = getattr(session, "popen", None)
            if state in _RUNNING and popen is not None:
                try:
                    if popen.poll() is not None:
                        state = "exited"
                except Exception:
                    pass
            if state in _RUNNING or state is None:
                if self.monotonic() >= entry["deadline"]:
                    self.log.error(
                        "Still transcribing %s after %ss; no longer waiting on it.",
                        session.folder,
                        int(float(self.config.transcribe_timeout_seconds)),
                    )
                else:
                    remaining.append(entry)
                continue
            self._mirror_device_log(session.folder)
            if state in _FINISHED_OK or _transcript_ready(session.folder):
                self._deliver_background(session.folder)
            else:
                self._finish_if_recorder_died(session.folder, state)
                if state not in _FINISHED_OK:
                    self.log.error(
                        "Session %s finished with state %s; not delivering.",
                        session.folder,
                        state,
                    )
        self._finishing = remaining

    def _deliver_background(self, folder):
        try:
            self._background(lambda: self._deliver(folder))
        except Exception:
            self.log.error("Could not start delivery of %s: %s", folder, traceback.format_exc())

    def _poll_child(self):
        if self.session is None or self.delivered:
            return
        try:
            state = self.launcher.state(self.session)
        except Exception as exc:
            self.log.error("Could not read session state: %s", exc)
            return
        if state == "recording" or state is None:
            return
        session = self.session
        call_on = self.debouncer.phase in ("active", "dropping")
        stopped_on_purpose = _stop_was_requested(session.folder)
        if state in ("transcribing", "running"):
            # The recorder stopped recording by itself. If nobody asked it to,
            # its capture ended early; start a new recording for the rest of
            # the call and let this one finish in the background.
            if stopped_on_purpose or not call_on:
                return
            self.log.error(
                "Recording %s stopped before the call ended.", session.folder
            )
            self._finishing.append(
                {
                    "session": session,
                    "deadline": self.monotonic() + float(self.config.transcribe_timeout_seconds),
                }
            )
            self.session = None
            self.delivered = True
            self.activity = "idle"
            self._schedule_restart("the recording stopped by itself")
            return
        if state in _FINISHED_OK:
            self._mirror_device_log(session.folder)
            self.log.info("Recording process finished; delivering %s", session.folder)
            self._deliver_background(session.folder)
            self.delivered = True
            self.activity = "idle"
            if call_on and not stopped_on_purpose:
                self._schedule_restart("the recording finished before the call ended")
            return
        if state in _FINISHED_BAD:
            self.log.error("Recording process ended (%s) before the call ended.", state)
            self._finish_if_recorder_died(session.folder, state)
            if _transcript_ready(session.folder):
                self._deliver_background(session.folder)
            self.delivered = True
            self.activity = "idle"
            if call_on and not stopped_on_purpose:
                self._schedule_restart("the recorder ended (%s)" % state)

    def _mirror_device_log(self, folder):
        """Copy new recorder device lines into the watcher log."""
        if not folder:
            return
        path = os.path.join(folder, DEVICE_LOG_FILENAME)
        offset = self._device_log_offsets.get(folder, 0)
        try:
            lines, offset = read_new_device_events(path, offset)
        except Exception as exc:
            self.log.error("Could not read the audio device log: %s", exc)
            return
        self._device_log_offsets[folder] = offset
        for line in lines:
            self.log.info("recorder: %s", line)

    def _transcript_is_ready(self, folder):
        return _transcript_ready(folder)

    def _finish_if_recorder_died(self, folder, state):
        """Transcribe here when the recorder child exited with no transcript.

        The child is supposed to transcribe after the stop file. A reboot,
        ``taskkill``, or CTRL_BREAK can kill it after the wavs are closed and
        before transcript.txt is published. Finish that folder in place.
        """
        if _transcript_ready(folder) or not _folder_has_audio(folder):
            return
        self.log.warning(
            "Recorder exited (%s) before a transcript was written; finishing %s",
            state,
            folder,
        )
        self._resume_one(folder)

    def _resume_unfinished(self):
        """Queue folders left behind when a recorder or this watcher died.

        Nothing is transcribed here: each folder is handed to a niced
        background process, one at a time, so watching starts at once.
        """
        from meeting_notes.session_finish import unfinished_folders

        skip = None
        try:
            active = self.lock_store.current()
        except Exception:
            active = None
        if active:
            skip = active.get("folder")
        skipped = []
        folders = unfinished_folders(
            self.output_dir,
            skip_folder=skip,
            deliver_configured=bool(getattr(self.config, "webhook_url", "")),
            skipped=skipped,
        )
        for folder in skipped:
            self.log.error(
                "Not retrying %s: it failed %s times. Run `meeting-notes process` "
                "on that folder to try again.",
                folder,
                MAX_FINISH_ATTEMPTS,
            )
        for folder in folders:
            self._resume_one(folder)

    def _resume_one(self, folder):
        """Queue one folder for background transcription (never blocks)."""
        folder = os.path.abspath(folder)
        if folder in self._resume_started or folder in self._resume_queue:
            return
        if self._resume_running is not None and self._resume_running[0] == folder:
            return
        self._resume_queue.append(folder)
        self.log.info("Queued unfinished session for background transcription: %s", folder)

    def _poll_resume(self):
        running = self._resume_running
        if running is not None:
            folder, proc = running
            try:
                code = proc.poll()
            except Exception:
                code = -1
            if code is None:
                return
            self._resume_running = None
            if code == 0:
                self.log.info("Background transcription finished: %s", folder)
            else:
                self._resume_failed(folder, code)
        self._requeue_due()
        if not self._resume_queue:
            return
        folder = self._resume_queue.pop(0)
        self._resume_started.add(folder)
        try:
            proc = self._resumer(folder)
        except Exception as exc:
            self.log.error("Could not start background transcription of %s: %s", folder, exc)
            return
        self._resume_running = (folder, proc)
        self.log.info("Background transcription started: %s", folder)

    def _resume_failed(self, folder, code):
        """Count the failure and schedule another try with a growing pause."""
        attempts = 1
        try:
            from meeting_notes.session_finish import finish_attempts

            attempts = finish_attempts(read_status(folder)) + 1
            update_status(folder, {"finish_attempts": attempts})
        except Exception as exc:
            self.log.error("Could not record the failed attempt for %s: %s", folder, exc)
        if attempts >= MAX_FINISH_ATTEMPTS:
            self.log.error(
                "Background transcription of %s exited with code %s; that was "
                "attempt %s of %s, so it is not retried again. Run "
                "`meeting-notes process` on that folder to try again.",
                folder,
                code,
                attempts,
                MAX_FINISH_ATTEMPTS,
            )
            return
        pause = FINISH_RETRY_BASE_SECONDS * attempts
        self._resume_retry_at[folder] = self.monotonic() + pause
        self.log.error(
            "Background transcription of %s exited with code %s (attempt %s of %s); "
            "trying again in %.0f minutes.",
            folder,
            code,
            attempts,
            MAX_FINISH_ATTEMPTS,
            pause / 60.0,
        )

    def _requeue_due(self):
        if not self._resume_retry_at:
            return
        now = self.monotonic()
        for folder, due in list(self._resume_retry_at.items()):
            if now < due:
                continue
            del self._resume_retry_at[folder]
            self._resume_started.discard(folder)
            if not _transcript_ready(folder) and _folder_has_audio(folder):
                self._resume_one(folder)

    def _deliver(self, folder):
        from meeting_notes.session import read_status

        status = read_status(folder) or {}
        if status.get("delivered"):
            self.log.info("Session %s was already delivered.", folder)
            return True
        try:
            ok = self.deliver_fn(folder)
        except Exception as exc:
            from meeting_notes.deliver import redact_secret

            secret = getattr(self.config, "webhook_auth_value", "")
            self.log.error(
                "Delivery failed for %s: %s",
                folder,
                redact_secret(str(exc), secret),
            )
            return False
        if ok:
            self.log.info("Delivered %s", folder)
            return True
        self.log.error("Delivery did not succeed for %s.", folder)
        return False

    def _retry_outbox_background(self):
        if self._outbox_busy.is_set():
            return
        self._outbox_busy.set()

        def _run():
            try:
                self._retry_outbox()
            finally:
                self._outbox_busy.clear()

        try:
            self._background(_run)
        except Exception:
            self._outbox_busy.clear()
            self.log.error("Could not start the outbox retry: %s", traceback.format_exc())

    def _retry_outbox(self):
        try:
            count = self.outbox_retry()
        except Exception as exc:
            self.log.error("Outbox retry failed: %s", exc)
            return
        if count:
            self.log.info("Retried outbox; delivered %s session(s).", count)


class _DuplicateLogFilter(logging.Filter):
    """Drop the same message twice in one poll.

    Meet detection was logging ``Meet window detected`` once per detector.
    A real change of window title is a different message and is kept.
    """

    def __init__(self):
        super().__init__()
        self._last = None
        self._at = 0.0

    def filter(self, record):
        message = record.getMessage()
        now = time.monotonic()
        if message == self._last and now - self._at < 2.0:
            return False
        self._last = message
        self._at = now
        return True


def configure_watch_logging(control_dir, max_bytes=1_000_000, backup_count=3):
    """Log to ~/.meeting-notes/watch.log and rotate so the file stays bounded."""
    os.makedirs(control_dir, exist_ok=True)
    path = os.path.join(control_dir, LOG_FILENAME)
    logger = logging.getLogger("meeting_notes.watch")
    logger.setLevel(logging.INFO)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    logger.propagate = False
    # Two detectors in one process were writing the same Meet line twice.
    logger.filters.clear()
    logger.addFilter(_DuplicateLogFilter())
    file_handler = logging.handlers.RotatingFileHandler(
        path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    logger.addHandler(stream)
    return logger, path


def build_windows_detector(config, log=None, presence=None):
    from meeting_notes.call_sources import build_call_detector
    from meeting_notes.meet_detect_windows import list_top_level_windows, probe_microphone

    return build_call_detector(
        config,
        windows=list_top_level_windows,
        probe_microphone=probe_microphone,
        log=log,
        presence=presence,
    )


def build_macos_detector(config, log=None, presence=None):
    """Same call sources as Windows, with the macOS window and mic probes."""
    from meeting_notes.call_sources import build_call_detector
    from meeting_notes.meet_detect_macos import list_windows, probe_microphone

    return build_call_detector(
        config,
        windows=list_windows,
        probe_microphone=probe_microphone,
        log=log,
        presence=presence,
    )


def build_platform_detector(config, log=None, presence=None):
    if sys.platform == "darwin":
        return build_macos_detector(config, log=log, presence=presence)
    return build_windows_detector(config, log=log, presence=presence)


def _start_health_ping(config, previous, log):
    """Send the optional health ping without delaying call detection."""
    if not getattr(config, "watcher_health_ping", False) or not previous:
        return

    def _run():
        try:
            import time

            maybe_send_health(config, previous, time.time(), log=log)
        except Exception:
            log.exception("Unhandled exception during watcher-health ping")

    threading.Thread(target=_run, name="watcher-health-ping", daemon=True).start()


def serve(config, control_dir, output_dir, sleep=None, monotonic=None):
    """Run the watcher until Ctrl+C. Windows and macOS.

    A second process exits immediately when one watcher already holds the lock.
    """
    import time

    if sys.platform not in ("win32", "darwin"):
        raise RuntimeError(
            "meeting-notes watch requires Windows or macOS "
            "(call detection is implemented for those systems)."
        )
    logger, _path = configure_watch_logging(control_dir)
    lock = acquire_instance_lock(control_dir)
    for _ in range(10):
        # `watch --ensure` and the watchdog test the lock by taking it for a
        # moment. Losing to that probe is not "another watcher is running".
        if lock is not None:
            break
        time.sleep(0.2)
        lock = acquire_instance_lock(control_dir)
    if lock is None:
        owner = read_instance(control_dir) or {}
        logger.warning(
            "Watcher not started: another watcher holds the lock (pid %s). Exiting.",
            owner.get("pid"),
        )
        logger.info(
            "Watcher stopped: pid=%s reason=another watcher holds the lock",
            os.getpid(),
        )
        other = owner.get("pid")
        suffix = f" (pid {other})" if other else ""
        print(
            f"Another watcher is already running{suffix}. This process is exiting.",
            file=sys.stderr,
        )
        return

    reason = consume_start_reason(control_dir)
    version = package_version()
    started = time.time()
    write_instance(control_dir, os.getpid(), version, started)
    write_watcher_pid(control_dir)
    # Read the previous beat before this process overwrites it. That gap is
    # how long the watcher was down.
    previous_heartbeat = read_heartbeat(control_dir)
    heartbeat = Heartbeat(
        control_dir,
        interval=HEARTBEAT_INTERVAL_SECONDS,
        version=version,
    )
    stop_reason = "stopped before the loop started"
    presence_listener = None
    try:
        try:
            active = read_watcher_recording(control_dir)
            if active:
                heartbeat.beat(
                    force=True,
                    state="recording",
                    session_folder=active.get("folder") or active.get("folder_name"),
                    session_pid=active.get("pid"),
                )
            else:
                heartbeat.beat(force=True, state="idle")
        except Exception:
            logger.exception("Could not write the heartbeat")
        logger.info(
            "Watcher starting: pid=%s version=%s reason=%s",
            os.getpid(),
            version,
            reason,
        )
        try:
            from meeting_notes.config import config_warnings

            for line in config_warnings(config):
                logger.warning("Config: %s", line)
        except Exception:
            pass
        from meeting_notes.meet_presence import PresenceBook, PresenceServer, presence_port
        from meeting_notes.permissions_report import (
            permission_warning,
            read_screen_permission,
        )

        presence = PresenceBook()
        presence_listener = PresenceServer(
            presence, presence_port(getattr(config, "speaker_bridge_port", 8765))
        )
        try:
            presence_listener.start()
            logger.info(
                "Meet extension presence: 127.0.0.1:%s/presence",
                presence_listener.port,
            )
        except OSError as exc:
            logger.warning("Meet extension presence listener did not start (%s)", exc)
            presence_listener = None
        screen_permission = read_screen_permission()
        warning = permission_warning(screen_permission)
        if warning:
            logger.warning("%s", warning)

        def _health_extra():
            return {
                "screen_permission": screen_permission,
                "extension_presence": _format_seen(presence.last_seen_unix()),
            }

        heartbeat.extra = _health_extra
        _start_health_ping(config, previous_heartbeat, logger)
        stop_event = threading.Event()

        def _handle_sigint(_sig, _frame):
            stop_event.set()
            logger.info("Stop requested; finishing the current session if one is recording.")

        termination = {"signal": None, "watcher": None}

        def _handle_sigterm(_sig, _frame):
            # launchd, logout, or `kill`. Unlike Ctrl+C this is not the user
            # asking to end the meeting: exit, and leave a running recording
            # to the watcher that starts next.
            termination["signal"] = "SIGTERM"
            current = termination["watcher"]
            if current is not None:
                current.detach_on_stop = True
            stop_event.set()
            logger.warning("SIGTERM received; exiting and leaving any recording running.")

        previous_signal = None
        try:
            import signal

            previous_signal = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _handle_sigint)
            if hasattr(signal, "SIGBREAK"):
                signal.signal(signal.SIGBREAK, _handle_sigint)
            if sys.platform != "win32":
                signal.signal(signal.SIGTERM, _handle_sigterm)
        except Exception:
            previous_signal = None

        def _sleep(seconds):
            interruptible_sleep(
                seconds, stop_event, sleep or time.sleep, monotonic or time.monotonic
            )

        box = outbox_dir(control_dir)

        def _deliver(folder):
            return deliver_folder(folder, config, control_dir=control_dir, log=logger)

        def _retry():
            return retry_outbox(box, config, log=logger)

        watcher = MeetWatcher(
            config=config,
            detector=build_platform_detector(config, log=logger, presence=presence),
            launcher=SubprocessLauncher(control_dir),
            deliver_fn=_deliver,
            lock_store=FileLockStore(control_dir),
            outbox_retry=_retry,
            sleep=_sleep,
            monotonic=monotonic or time.monotonic,
            wall_iso=iso_now,
            wall_datetime=_wall_datetime,
            output_dir=output_dir,
            log=logger,
            heartbeat=heartbeat,
        )
        termination["watcher"] = watcher
        logger.info(
            "Watching for %s (join %.0fs, leave %.0fs). Ctrl+C to stop.",
            _watched_sources(config),
            config.join_debounce_seconds,
            config.leave_debounce_seconds,
        )
        stop_reason = "stop requested"
        try:
            run_forever(watcher, stop_event, logger)
            if termination["signal"]:
                stop_reason = termination["signal"]
        finally:
            try:
                import signal

                if previous_signal is not None:
                    signal.signal(signal.SIGINT, previous_signal)
            except Exception:
                pass
    finally:
        try:
            if presence_listener is not None:
                presence_listener.stop()
        except Exception:
            logger.exception("Could not stop the Meet presence listener")
        try:
            heartbeat.beat(force=True, state="idle")
        except Exception:
            logger.exception("Could not write the final heartbeat")
        clear_watcher_pid(control_dir, pid=os.getpid())
        clear_instance(control_dir, pid=os.getpid())
        logger.info("Watcher stopped: pid=%s reason=%s", os.getpid(), stop_reason)
        lock.release()


def interruptible_sleep(seconds, stop_event, sleep_fn, monotonic_fn):
    """Sleep in 0.2 s slices, waking on stop. Never passes a negative length."""
    if stop_event.is_set():
        return
    end = monotonic_fn() + max(0.0, float(seconds))
    while monotonic_fn() < end:
        if stop_event.is_set():
            return
        remaining = end - monotonic_fn()
        sleep_fn(max(0.0, min(0.2, remaining)))


def run_forever(watcher, stop_event, log, pause=5.0, sleep=None):
    """watcher.run() that survives anything short of a stop request.

    run() already survives a failing tick. This is the second net: if run()
    itself raises, log it and start the loop again.
    """
    nap = sleep or time.sleep
    while not stop_event.is_set():
        try:
            watcher.run(stop_event=stop_event)
            return
        except Exception:
            log.error("Unhandled exception in watcher; restarting the loop: %s", traceback.format_exc())
            try:
                nap(pause)
            except Exception:
                pass


def _format_seen(unix):
    if not unix:
        return "never"
    from datetime import datetime

    return datetime.fromtimestamp(float(unix)).astimezone().isoformat(timespec="seconds")


def _watched_sources(config):
    """Human list of enabled sources, for the startup log line."""
    enabled = []
    if getattr(config, "watch_google_meet", True):
        enabled.append("Google Meet")
    if getattr(config, "watch_slack_huddle", True):
        enabled.append("Slack Huddle")
    if not enabled:
        return "no call sources (both are disabled in config)"
    if len(enabled) == 1:
        return enabled[0]
    return "%s and %s" % (enabled[0], enabled[1])


def _wall_datetime():
    from datetime import datetime

    return datetime.now().astimezone()
