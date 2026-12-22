"""Signed-helper shim retirement, log labels, and screen-recording checks."""

import json
import sys

import pytest
import os
from pathlib import Path

from meeting_notes.platform_match import display_label
from meeting_notes.slack_detect import DESKTOP_MARKER, _format_mic
from meeting_notes.meet_detect import MicStatus


def test_display_label_uses_app_names_on_macos_not_windows_exe():
    assert display_label("slack.exe", platform="darwin") == "Slack"
    assert display_label("chrome.exe", platform="darwin") == "Google Chrome"
    assert display_label("slack.exe", platform="win32") == "slack.exe"
    status = MicStatus(False, ())
    line = _format_mic(status)
    # The function uses the current platform. On macOS this must not say slack.exe.
    if os.sys.platform == "darwin":
        assert "slack.exe" not in line
        assert "Slack" in line
    else:
        assert "slack.exe" in line


def test_refresh_signed_screen_recording_clears_stale_true_grant(tmp_path):
    from meeting_notes.macos_capture import SIGNED_MARKER, refresh_signed_screen_recording

    home = tmp_path / "home"
    bindir = home / ".meeting-notes" / "bin"
    signed = bindir / "MeetingAudioCapture-signed.app" / "Contents" / "MacOS"
    signed.mkdir(parents=True)
    helper = signed / "meeting-audio-capture"
    helper.write_text("x", encoding="utf-8")
    marker = bindir / SIGNED_MARKER
    marker.write_text(
        json.dumps({"record_ok": True, "screen_recording": True, "helper": str(helper)}),
        encoding="utf-8",
    )

    updated = refresh_signed_screen_recording(
        home=str(home),
        run=lambda argv: (0, json.dumps({"screen_recording": False, "system_audio": "granted"})),
    )
    assert updated["record_ok"] is True
    assert updated["screen_recording"] is False
    saved = json.loads(marker.read_text(encoding="utf-8"))
    assert saved["screen_recording"] is False
    assert saved["record_ok"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="macOS paths and helper")
def test_the_signed_helper_is_the_only_helper_used(tmp_path, monkeypatch):
    """Recording and probing use the same binary, with or without the marker file.

    Losing the marker used to send recording back to an older helper that
    records silence. There is one helper now.
    """
    from meeting_notes import meet_detect_macos
    from meeting_notes.macos_capture import find_capture_helper

    home = tmp_path / "home"
    bindir = home / ".meeting-notes" / "bin"
    signed = bindir / "MeetingAudioCapture-signed.app" / "Contents" / "MacOS" / "meeting-audio-capture"
    legacy = bindir / "MeetingAudioCapture.app" / "Contents" / "MacOS" / "meeting-audio-capture"
    signed.parent.mkdir(parents=True)
    legacy.parent.mkdir(parents=True)
    signed.write_text("s", encoding="utf-8")
    legacy.write_text("l", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    assert find_capture_helper(environ={}, home=str(home), purpose="record") == str(signed)
    assert find_capture_helper(environ={}, home=str(home), purpose="probe") == str(signed)

    meet_detect_macos.reset_probe_cache()
    seen = []

    def fake_run(argv):
        seen.append(argv[0])
        return 0, json.dumps({"windows": [{"title": "", "owner": "Google Chrome"}], "inputs": []})

    meet_detect_macos._read(now=100.0, runner=fake_run)
    assert seen == [str(signed)]  # blank titles do not send it looking for another helper


def test_screen_capture_is_denied_for_a_signed_helper_without_the_grant(tmp_path, monkeypatch):
    from meeting_notes.macos_capture import SCREEN_CAPTURE_ENV, SIGNED_MARKER, screen_capture_policy
    from meeting_notes.recorder_mac import _ScreenCaptureEnv

    home = tmp_path / "home"
    bindir = home / ".meeting-notes" / "bin"
    signed = bindir / "MeetingAudioCapture-signed.app" / "Contents" / "MacOS"
    signed.mkdir(parents=True)
    helper = str(signed / "meeting-audio-capture")
    marker = bindir / SIGNED_MARKER

    marker.write_text(json.dumps({"record_ok": True, "screen_recording": False}), encoding="utf-8")
    assert screen_capture_policy(helper, home=str(home)) == "deny"
    marker.write_text(json.dumps({"record_ok": True, "screen_recording": True}), encoding="utf-8")
    assert screen_capture_policy(helper, home=str(home)) == ""
    # The older ad-hoc helper keeps its own default.
    assert screen_capture_policy(str(bindir / "MeetingAudioCapture.app" / "x"), home=str(home)) == ""

    monkeypatch.setattr("meeting_notes.macos_capture.screen_capture_policy", lambda path, home=None: "deny")
    monkeypatch.delenv(SCREEN_CAPTURE_ENV, raising=False)
    with _ScreenCaptureEnv(helper):
        assert os.environ[SCREEN_CAPTURE_ENV] == "deny"
    assert SCREEN_CAPTURE_ENV not in os.environ
    # A value the user set explicitly is left alone.
    monkeypatch.setenv(SCREEN_CAPTURE_ENV, "allow")
    with _ScreenCaptureEnv(helper):
        assert os.environ[SCREEN_CAPTURE_ENV] == "allow"
    assert os.environ[SCREEN_CAPTURE_ENV] == "allow"
