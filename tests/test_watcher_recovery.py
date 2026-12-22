"""The watcher and its supervisor recover instead of losing a recording.

Each test is one failure seen in watch.log or found in review:
a healthy watcher killed after sleep, a recorder nobody stops after a
watcher restart, a recorder that dies mid-call, a stale lock whose pid
was reused, and a broken folder retried forever.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

import pytest

from meeting_notes import session as session_module
from meeting_notes import watch_guard
from meeting_notes.session import (
    live_session,
    owner_is_original,
    stop_requested,
    write_active,
    write_stop_request,
)
from meeting_notes.session_finish import MAX_FINISH_ATTEMPTS, unfinished_folders
from meeting_notes.watch_guard import Heartbeat, ensure_watcher, write_instance
from meeting_notes.watcher import (
    MAX_CALL_RESTARTS,
    ORPHAN_EXTRA_SECONDS,
    RESTART_DELAY_SECONDS,
    MeetWatcher,
    RunningSession,
    SubprocessLauncher,
)
from tests.test_watcher import SIGHT, Clock, ListLog, Lock, _config


NOW = 1_800_000_000.0
PID = 4321


# --- supervisor -------------------------------------------------------------


def _stale_watcher(control, age=400.0, state="idle"):
    write_instance(control, PID, "0.1.0", NOW - 5000)
    Heartbeat(
        control, now=lambda: NOW - age, version="0.1.0", pid=PID, iso=lambda _u: "then"
    ).beat(force=True, state=state)


def _run_ensure(control, heartbeat_recovers, killed, spawned):
    return ensure_watcher(
        control,
        log=ListLog(),
        now=lambda: NOW,
        is_alive=lambda pid: pid == PID,
        lock_held_fn=lambda: True,
        kill=killed.append,
        spawn=spawned.append,
        wait_until_dead=lambda _pid: True,
        sleep=lambda _s: None,
        heartbeat_recovers=heartbeat_recovers,
    )


def test_a_watcher_that_beats_again_after_wake_is_not_killed(tmp_path):
    control = str(tmp_path)
    _stale_watcher(control)
    killed, spawned = [], []

    decision = _run_ensure(control, lambda *_args: True, killed, spawned)

    assert decision.action == "healthy"
    assert killed == []
    assert spawned == []
    assert "not restarting" in decision.user_message


def test_a_watcher_that_stays_silent_is_still_killed(tmp_path):
    control = str(tmp_path)
    _stale_watcher(control)
    killed, spawned = [], []

    decision = _run_ensure(control, lambda *_args: False, killed, spawned)

    assert decision.action == "restart"
    assert killed == [PID]
    assert spawned


def test_heartbeat_recovers_sees_a_newer_beat_from_the_same_pid(tmp_path):
    control = str(tmp_path)
    _stale_watcher(control)
    baseline = watch_guard.read_heartbeat(control)["unix"]
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            Heartbeat(control, now=lambda: NOW, version="0.1.0", pid=PID).beat(force=True)

    assert watch_guard._heartbeat_recovers(control, PID, baseline, sleep, wait=30) is True
    assert len(naps) == 3


def test_heartbeat_recovers_ignores_a_beat_from_another_pid(tmp_path):
    control = str(tmp_path)
    _stale_watcher(control)
    baseline = watch_guard.read_heartbeat(control)["unix"]
    Heartbeat(control, now=lambda: NOW, version="0.1.0", pid=PID + 1).beat(force=True)

    assert (
        watch_guard._heartbeat_recovers(control, PID, baseline, lambda _s: None, wait=3)
        is False
    )


@pytest.mark.skipif(sys.platform == "win32", reason="zombies are a POSIX matter")
def test_a_spawned_watcher_is_reaped_so_it_does_not_look_alive(tmp_path):
    log = ListLog()
    process = watch_guard._spawn_popen(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
        "test",
        str(tmp_path),
        log,
    )
    deadline = time.time() + 10
    while session_module.pid_alive(process.pid) and time.time() < deadline:
        time.sleep(0.05)

    assert not session_module.pid_alive(process.pid)
    deadline = time.time() + 5
    while not log.messages and time.time() < deadline:
        time.sleep(0.05)
    assert any("exit code 3" in text for _level, text in log.messages)
    with open(os.path.join(str(tmp_path), watch_guard.WATCHER_STDERR_FILENAME)) as handle:
        assert "boom" in handle.read()


def test_describe_exit_names_the_signal():
    assert watch_guard.describe_exit(0) == "exit code 0"
    if sys.platform != "win32":
        assert watch_guard.describe_exit(-9) == "signal SIGKILL"


# --- session lock -----------------------------------------------------------


def test_a_lock_whose_pid_was_reused_by_a_later_process_is_not_live(tmp_path):
    control = str(tmp_path)
    write_active(
        control,
        {"pid": os.getpid(), "folder": "/x", "mode": "watch", "started_unix": NOW},
    )
    session_module._owner_checks.clear()
    data = session_module.read_active(control)

    # The process holding that pid today started an hour after the lock.
    assert owner_is_original(data, start_of=lambda _pid: NOW + 3600) is False
    session_module._owner_checks.clear()
    assert owner_is_original(data, start_of=lambda _pid: NOW - 2) is True
    session_module._owner_checks.clear()
    # Unknown start time: keep the lock. Freeing a live recording is worse.
    assert owner_is_original(data, start_of=lambda _pid: None) is True


@pytest.mark.skipif(sys.platform == "win32", reason="uses ps")
def test_live_session_drops_a_lock_older_than_its_process(tmp_path):
    control = str(tmp_path)
    session_module._owner_checks.clear()
    # This test process is alive, but it started long after this lock.
    write_active(
        control,
        {"pid": os.getpid(), "folder": "/x", "mode": "watch", "started_unix": 1000.0},
    )
    assert live_session(control) is None

    session_module._owner_checks.clear()
    write_active(
        control,
        {"pid": os.getpid(), "folder": "/x", "mode": "watch", "started_unix": time.time()},
    )
    assert live_session(control)["folder"] == "/x"


def test_parse_etime_formats():
    assert session_module._parse_etime("00:07") == 7
    assert session_module._parse_etime("01:02:03") == 3723
    assert session_module._parse_etime("2-01:00:00") == 2 * 86400 + 3600
    assert session_module._parse_etime("") is None
    assert session_module._parse_etime("junk") is None


def test_an_old_stop_request_for_another_folder_does_not_stop_a_new_recorder(tmp_path):
    folder = tmp_path / "new"
    folder.mkdir()
    write_stop_request(str(tmp_path), pid=os.getpid(), folder=str(tmp_path / "old"))

    assert stop_requested(str(folder), str(tmp_path)) is False


def test_stop_file_is_written_even_when_the_status_update_fails(tmp_path, monkeypatch):
    folder = tmp_path / "session"
    folder.mkdir()
    import meeting_notes.watcher as watcher_module

    def boom(*_args, **_kwargs):
        raise OSError("status.json is locked")

    monkeypatch.setattr(watcher_module, "update_status", boom)
    launcher = SubprocessLauncher(str(tmp_path / "control"))

    launcher.request_stop(RunningSession(folder=str(folder), pid=99))

    assert os.path.isfile(os.path.join(str(folder), "STOP"))


def test_two_status_writers_that_time_out_together_do_not_raise(tmp_path, monkeypatch):
    lock_path = tmp_path / ".status.lock"
    lock_path.write_text("")
    real_open = os.open
    calls = {"n": 0}

    def racing_open(path, flags, *rest):
        if str(path) == str(lock_path) and flags & os.O_EXCL:
            calls["n"] += 1
            raise FileExistsError(path)
        return real_open(path, flags, *rest)

    monkeypatch.setattr(os, "open", racing_open)
    monkeypatch.setattr(time, "monotonic", iter([0.0, 10.0, 20.0, 30.0]).__next__)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with session_module._StatusLock(str(tmp_path)):
        pass

    assert calls["n"] >= 2


# --- watcher ----------------------------------------------------------------


class PresenceDetector:
    """Call present while ``on`` is true."""

    def __init__(self, clock):
        self.clock = clock
        self.on = True

    def poll(self, in_call=False):
        return SIGHT if self.on else None


class Recorder:
    """Launcher whose sessions can be made to fail or die."""

    def __init__(self):
        self.started = []
        self.stopped = []
        self.states = {}
        self.fail_next = 0

    def start(self, spec):
        if self.fail_next:
            self.fail_next -= 1
            raise OSError("helper missing")
        self.started.append(spec)
        self.states[spec.folder] = "recording"
        return RunningSession(folder=spec.folder, pid=4242)

    def request_stop(self, session):
        self.stopped.append(session.folder)
        self.states[session.folder] = "done"

    def state(self, session):
        return self.states.get(session.folder, "recording")


class MutableLock:
    def __init__(self, current=None):
        self.value = current

    def current(self):
        return self.value


def _make(tmp_path, launcher, lock, config=None):
    clock = Clock()
    detector = PresenceDetector(clock)
    log = ListLog()
    delivered = []
    watcher = MeetWatcher(
        config=config or _config(),
        detector=detector,
        launcher=launcher,
        deliver_fn=lambda folder: delivered.append(folder) or True,
        lock_store=lock,
        outbox_retry=lambda: 0,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        wall_iso=lambda: "2026-10-29T15:04:00+00:00",
        wall_datetime=lambda: datetime(2026, 10, 29, 15, 4, tzinfo=timezone.utc),
        output_dir=str(tmp_path / "out"),
        log=log,
    )
    os.makedirs(str(tmp_path / "out"), exist_ok=True)
    return watcher, clock, detector, log, delivered


def _ticks(watcher, clock, count, step=1.0):
    for _ in range(count):
        watcher.tick()
        clock.sleep(step)


def test_a_restarted_watcher_takes_over_the_running_recording_and_stops_it(tmp_path):
    folder = str(tmp_path / "out" / "2026-10-29_call")
    launcher = Recorder()
    lock = MutableLock({"pid": 77, "mode": "watch", "folder": folder})
    watcher, clock, detector, log, _delivered = _make(tmp_path, launcher, lock)

    _ticks(watcher, clock, 3)
    assert launcher.started == []  # no second recorder for the same call
    assert watcher.session is not None and watcher.session.folder == folder
    assert any("Took over" in text for _level, text in log.messages)

    detector.on = False
    _ticks(watcher, clock, 3)
    assert launcher.stopped == [folder]


def test_a_manual_recording_is_still_left_alone(tmp_path):
    launcher = Recorder()
    lock = MutableLock({"pid": 77, "mode": "manual", "folder": str(tmp_path / "mine")})
    watcher, clock, detector, _log, _delivered = _make(tmp_path, launcher, lock)

    _ticks(watcher, clock, 3)
    detector.on = False
    _ticks(watcher, clock, 3)

    assert launcher.started == []
    assert launcher.stopped == []


def test_a_recording_left_running_with_no_call_is_stopped(tmp_path):
    folder = str(tmp_path / "out" / "2026-10-29_orphan")
    launcher = Recorder()
    lock = MutableLock({"pid": 77, "mode": "watch", "folder": folder})
    watcher, clock, detector, log, _delivered = _make(tmp_path, launcher, lock)
    detector.on = False  # the call ended while no watcher was running

    _ticks(watcher, clock, int(ORPHAN_EXTRA_SECONDS) - 5)
    assert launcher.stopped == []
    _ticks(watcher, clock, 10)

    assert launcher.stopped == [folder]
    assert any("no call has been seen" in text for _level, text in log.messages)


def test_a_recorder_that_dies_mid_call_is_started_again(tmp_path):
    launcher = Recorder()
    watcher, clock, _detector, log, _delivered = _make(tmp_path, launcher, MutableLock())

    _ticks(watcher, clock, 2)
    assert len(launcher.started) == 1
    first = launcher.started[0].folder
    launcher.states[first] = "failed"

    _ticks(watcher, clock, int(RESTART_DELAY_SECONDS) + 3)

    assert len(launcher.started) == 2
    assert launcher.started[1].folder != first
    assert any("restart 1 of" in text for _level, text in log.messages)


def test_a_recorder_stopped_on_purpose_is_not_started_again(tmp_path):
    launcher = Recorder()
    watcher, clock, _detector, _log, _delivered = _make(tmp_path, launcher, MutableLock())

    _ticks(watcher, clock, 2)
    first = launcher.started[0].folder
    # `meeting-notes stop`: a STOP file, then the recorder finishes.
    with open(os.path.join(first, "STOP"), "w") as handle:
        handle.write("stop\n")
    launcher.states[first] = "done"

    _ticks(watcher, clock, int(RESTART_DELAY_SECONDS) + 5)

    assert len(launcher.started) == 1


def test_a_recorder_that_stops_recording_by_itself_is_replaced(tmp_path):
    launcher = Recorder()
    watcher, clock, _detector, _log, _delivered = _make(tmp_path, launcher, MutableLock())

    _ticks(watcher, clock, 2)
    first = launcher.started[0].folder
    launcher.states[first] = "transcribing"  # capture ended, nobody asked

    _ticks(watcher, clock, int(RESTART_DELAY_SECONDS) + 3)

    assert len(launcher.started) == 2


def test_a_failed_start_is_retried_while_the_call_is_on(tmp_path):
    launcher = Recorder()
    launcher.fail_next = 2
    watcher, clock, _detector, _log, _delivered = _make(tmp_path, launcher, MutableLock())

    _ticks(watcher, clock, int(RESTART_DELAY_SECONDS) * 3 + 6)

    assert len(launcher.started) == 1


def test_restarts_stop_after_the_limit(tmp_path):
    launcher = Recorder()
    launcher.fail_next = 100
    watcher, clock, _detector, log, _delivered = _make(tmp_path, launcher, MutableLock())

    _ticks(watcher, clock, int(RESTART_DELAY_SECONDS) * (MAX_CALL_RESTARTS + 4))

    assert launcher.started == []
    assert 100 - launcher.fail_next == MAX_CALL_RESTARTS + 1
    assert any("Not restarting the recording again" in text for _level, text in log.messages)


def test_sigterm_style_shutdown_leaves_the_recording_running(tmp_path):
    launcher = Recorder()
    watcher, clock, _detector, _log, _delivered = _make(tmp_path, launcher, MutableLock())
    _ticks(watcher, clock, 2)
    assert len(launcher.started) == 1

    watcher.detach_on_stop = True
    watcher.shutdown()

    assert launcher.stopped == []


def test_adopted_session_whose_process_died_reads_as_exited(tmp_path, monkeypatch):
    folder = tmp_path / "session"
    folder.mkdir()
    (folder / "status.json").write_text(json.dumps({"state": "recording", "pid": 99}))
    import meeting_notes.watcher as watcher_module

    monkeypatch.setattr(watcher_module, "pid_alive", lambda _pid: False)
    launcher = SubprocessLauncher(str(tmp_path / "control"))

    assert launcher.state(RunningSession(folder=str(folder), pid=99)) == "exited"


# --- unfinished folders -----------------------------------------------------


def _session_folder(root, name, status, transcript=None, audio=True):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "status.json").write_text(json.dumps(status))
    if audio:
        (folder / "audio.wav").write_bytes(b"RIFF....")
    if transcript is not None:
        (folder / "transcript.txt").write_text(transcript)
    return str(folder)


def test_a_folder_that_failed_too_often_is_not_queued_again(tmp_path):
    broken = _session_folder(
        tmp_path, "a", {"state": "failed", "finish_attempts": MAX_FINISH_ATTEMPTS}
    )
    fresh = _session_folder(tmp_path, "b", {"state": "failed", "finish_attempts": 1})
    skipped = []

    found = unfinished_folders(str(tmp_path), skipped=skipped)

    assert found == [fresh]
    assert skipped == [broken]


def test_undelivered_sessions_are_not_queued_when_no_webhook_is_set(tmp_path):
    done = _session_folder(
        tmp_path, "a", {"state": "done", "mode": "watch", "delivered": False}, transcript="hi"
    )

    assert unfinished_folders(str(tmp_path), deliver_configured=False) == []
    assert unfinished_folders(str(tmp_path), deliver_configured=True) == [done]


class FakeProcess:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


def test_a_failed_background_transcription_is_counted_and_retried_later(tmp_path):
    out = tmp_path / "out"
    folder = _session_folder(out, "2026-10-29_x", {"state": "failed", "mode": "watch"})
    launcher = Recorder()
    watcher, clock, detector, log, _delivered = _make(tmp_path, launcher, MutableLock())
    detector.on = False
    runs = []
    watcher._resumer = lambda path: runs.append(path) or FakeProcess(1)

    watcher.start()
    _ticks(watcher, clock, 3)
    assert runs == [os.path.abspath(folder)]
    status = json.loads(open(os.path.join(folder, "status.json")).read())
    assert status["finish_attempts"] == 1
    assert any("attempt 1 of" in text for _level, text in log.messages)

    _ticks(watcher, clock, 4, step=100.0)  # past the five-minute pause
    assert len(runs) == 2


def test_a_hung_probe_is_killed(tmp_path):
    from meeting_notes.responsible_spawn import run_responsible

    def spawn(argv, stdin=None, stdout=None, stderr=None):
        return subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr)

    started = time.time()
    code, text = run_responsible(
        [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5, spawn=spawn
    )

    assert (code, text) == (124, "")
    assert time.time() - started < 10
