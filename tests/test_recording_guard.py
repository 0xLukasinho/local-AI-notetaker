"""The recorder notices capture that ended early or came up short."""

import json
import struct
import threading

from meeting_notes import cli
from meeting_notes.recorder import recorder_ended


class Process:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


class WindowsHandle:
    def __init__(self, error=None):
        self.stop_event = threading.Event()
        self.error = error


def test_recorder_ended_reads_a_process_handle():
    assert recorder_ended(Process(None)) is False
    assert recorder_ended(Process(2)) is True
    assert recorder_ended(Process(0)) is True


def test_recorder_ended_reads_a_windows_handle():
    assert recorder_ended(WindowsHandle()) is False
    assert recorder_ended(WindowsHandle(error=OSError("device gone"))) is True


def test_recorder_ended_is_false_for_an_unknown_handle():
    assert recorder_ended(object()) is False
    assert recorder_ended(None) is False


def test_takes_tracks_asks_the_signature():
    assert cli._takes_tracks(lambda path, separate_tracks=False: None) is True
    assert cli._takes_tracks(lambda path, **kwargs: None) is True
    assert cli._takes_tracks(lambda path: None) is False


def test_a_type_error_inside_the_recorder_is_not_swallowed(monkeypatch):
    def broken(path, separate_tracks=False):
        raise TypeError("bug inside the recorder")

    monkeypatch.setattr(cli, "record_audio", broken)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    try:
        cli._begin_recording("x.wav", True)
    except TypeError as exc:
        assert "bug inside" in str(exc)
    else:
        raise AssertionError("the TypeError was swallowed")


def _wav(path, seconds, rate=16000, finalised=True):
    frames = int(seconds * rate)
    data = b"\0\0" * frames
    size = len(data) if finalised else 0
    header = b"RIFF" + struct.pack("<I", 36 + size) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16
    ) + b"data" + struct.pack("<I", size)
    path.write_bytes(header + data)


def test_wav_seconds_uses_the_file_size_when_the_header_was_never_finalised(tmp_path):
    path = tmp_path / "audio.wav"
    _wav(path, 12, finalised=False)
    assert abs(cli._wav_seconds(str(path)) - 12) < 0.01


def test_a_short_recording_is_flagged_in_status(tmp_path, capsys):
    (tmp_path / "status.json").write_text(json.dumps({"state": "recording"}))
    path = tmp_path / "audio.wav"
    _wav(path, 60)

    result = cli._check_recording_length(str(tmp_path), str(path), wall_seconds=600)

    assert result["audio_shortfall_seconds"] == 540.0
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["audio_seconds"] == 60.0
    assert status["audio_shortfall_seconds"] == 540.0
    assert "540 s missing" in capsys.readouterr().err


def test_a_full_length_recording_is_not_flagged(tmp_path):
    (tmp_path / "status.json").write_text(json.dumps({"state": "recording"}))
    path = tmp_path / "audio.wav"
    _wav(path, 590)

    result = cli._check_recording_length(str(tmp_path), str(path), wall_seconds=600)

    assert "audio_shortfall_seconds" not in result
