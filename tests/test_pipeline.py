"""`pipeline.record_session` runs a whole session without the command line."""

import json
import os
import threading

import pytest

from meeting_notes import pipeline
from meeting_notes.config import Config


class Handle:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


def _hooks(tmp_path, handle, calls, stop_after_checks=2, notes="# notes"):
    def record_audio(path, separate_tracks=False):
        calls.append(("record", os.path.basename(path), separate_tracks))
        with open(path, "wb") as out:
            out.write(b"RIFF" + b"\0" * 100)
        return handle

    def wait_for_stop(stop_event, should_stop=None, poll_timeout=0.5):
        for _ in range(stop_after_checks):
            if should_stop():
                return
        calls.append(("stopped-by", "caller"))

    return pipeline.Hooks(
        record_audio=record_audio,
        stop_recording=lambda h: calls.append(("stop", h is handle)),
        transcribe=lambda path, **kwargs: "[00:00] hello",
        generate_notes=lambda *args, **kwargs: notes,
        install_stop_signal=threading.Event,
        restore_stop_signals=lambda event: calls.append(("restored", True)),
        wait_for_stop=wait_for_stop,
        release_hotkey=lambda: None,
        lower_priority=lambda: None,
        start_speaker_bridge=lambda folder, config: None,
    )


def _request(tmp_path, **overrides):
    folder = tmp_path / "2026-12-22_test"
    folder.mkdir()
    values = dict(
        meeting_name="Test",
        meeting_dir=str(folder),
        meeting_date="2026-12-22",
        control_dir=str(tmp_path / "control"),
        config=Config(speaker_labels=False, keep_audio=True),
        transcript_only=True,
    )
    values.update(overrides)
    return pipeline.SessionRequest(**values)


def test_a_session_runs_from_recording_to_transcript_without_the_cli(tmp_path):
    calls = []
    request = _request(tmp_path)

    result = pipeline.record_session(request, _hooks(tmp_path, Handle(), calls))

    assert result["transcript"] == "[00:00] hello"
    assert ("record", "audio.wav", False) in calls
    assert ("stop", True) in calls and ("restored", True) in calls
    status = json.loads(open(os.path.join(request.meeting_dir, "status.json")).read())
    assert status["state"] == "done"
    assert status["mode"] == "manual"
    assert not os.path.exists(os.path.join(request.control_dir, "active.json"))


def test_a_recorder_that_exits_by_itself_ends_the_wait_and_is_flagged(tmp_path):
    calls = []
    handle = Handle()
    handle.code = 2  # the capture helper died
    request = _request(tmp_path)

    pipeline.record_session(request, _hooks(tmp_path, handle, calls))

    assert ("stopped-by", "caller") not in calls
    status = json.loads(open(os.path.join(request.meeting_dir, "status.json")).read())
    assert status["recorder_ended_early"] is True
    assert status["state"] == "done"  # what was captured is still transcribed


def test_no_audio_raises_a_session_error_and_marks_the_folder_failed(tmp_path):
    calls = []
    request = _request(tmp_path)
    hooks = _hooks(tmp_path, Handle(), calls)
    hooks.record_audio = lambda path, separate_tracks=False: Handle()  # writes nothing

    with pytest.raises(pipeline.SessionError) as excinfo:
        pipeline.record_session(request, hooks)

    assert excinfo.value.exit_code == 1
    status = json.loads(open(os.path.join(request.meeting_dir, "status.json")).read())
    assert status["state"] == "failed"
    assert status["error"] == "No audio was recorded"
    assert ("restored", True) in calls


def test_an_unexpected_error_is_written_to_status_and_raised(tmp_path):
    calls = []
    request = _request(tmp_path)
    hooks = _hooks(tmp_path, Handle(), calls)

    def broken(*_args, **_kwargs):
        raise RuntimeError("device vanished")

    hooks.record_audio = broken

    with pytest.raises(RuntimeError):
        pipeline.record_session(request, hooks)

    status = json.loads(open(os.path.join(request.meeting_dir, "status.json")).read())
    assert status["state"] == "failed"
    assert "device vanished" in status["error"]


def test_a_watcher_session_with_notes_leaves_the_clipboard_alone(tmp_path, monkeypatch):
    from meeting_notes import cli

    copied = []
    monkeypatch.setattr(cli, "copy_to_clipboard", lambda text: copied.append(text) or True)
    monkeypatch.setattr(cli, "_load_config_lenient", lambda: Config(speaker_labels=False, keep_audio=True))
    monkeypatch.setattr(cli, "CONTROL_DIR", str(tmp_path / "control"))
    monkeypatch.setattr(pipeline, "record_session", lambda request, hooks: {"notes": "# notes"})

    for extra, expected in ((["--automated"], 0), ([], 1)):
        copied.clear()
        folder = tmp_path / ("out" + str(expected))
        args = cli.build_parser().parse_args(["start", "x", "--output-dir", str(folder)] + extra)
        cli.cmd_start(args)
        assert len(copied) == expected
