import os
import shutil
import subprocess
import sys
import threading

from meeting_notes.macos_capture import (
    avfoundation_device,
    capture_backend_for,
    find_capture_helper,
    helper_record_argv,
)
from meeting_notes.responsible_spawn import popen_responsible


def check_ffmpeg():
    """Verify ffmpeg is installed and available."""
    if not shutil.which("ffmpeg"):
        print("Error: ffmpeg is not installed.", file=sys.stderr)
        print("Install it with one of:", file=sys.stderr)
        print("  brew install ffmpeg", file=sys.stderr)
        print("  Or download from https://evermeet.cx/ffmpeg/", file=sys.stderr)
        sys.exit(1)


def list_audio_devices():
    """List available AVFoundation audio devices."""
    result = subprocess.run(
        ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True,
        text=True,
    )
    return result.stderr


FIRST_FRAME_MARKER = "capture: first-frame-epoch="


def _note_first_frame(line, folder):
    """Store when sample 0 of the WAVs was captured (wall clock, seconds).

    Meet speaker samples carry the same wall clock, so they are aligned with
    the audio itself instead of with the moment the helper was launched (the
    microphone can take several seconds to deliver its first buffer).
    """
    if folder is None or FIRST_FRAME_MARKER not in line:
        return
    try:
        epoch = float(line.split(FIRST_FRAME_MARKER, 1)[1].split()[0])
    except (IndexError, ValueError):
        return
    try:
        from meeting_notes.session import update_status

        update_status(folder, {"audio_start_epoch": round(epoch, 3)})
    except OSError:
        pass


def _relay_stderr(stream, folder=None):
    try:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace")
            _note_first_frame(line, folder)
            print(line, end="", file=sys.stderr)
    except Exception:
        pass


def _start_ffmpeg(output_path, device_index):
    check_ffmpeg()
    cmd = [
        "ffmpeg",
        "-f", "avfoundation",
        "-i", ":%s" % device_index,
        "-ar", "16000",
        "-ac", "1",
        "-y",
        output_path,
    ]
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _track_paths(output_path):
    folder = os.path.dirname(os.path.abspath(output_path))
    return (
        os.path.join(folder, "audio-self.wav"),
        os.path.join(folder, "audio-others.wav"),
    )


TAPFIX_SHIM = os.path.expanduser("~/.meeting-notes/shim/libtapfix.dylib")


class _TapfixEnv:
    """Load the tap-fix shim into the already-authorized helper for `record`.

    Helpers built before the isExclusive fix tap no process (digital silence).
    The shim forces the global tap to stay exclusive without rebuilding, so
    the helper keeps its code signature and its existing TCC grants.
    MEETING_NOTES_TAPFIX=0 turns it off.
    """

    def __init__(self, helper=None):
        self.helper = helper

    def __enter__(self):
        from meeting_notes.macos_capture import is_signed_helper

        self.previous = os.environ.get("DYLD_INSERT_LIBRARIES")
        self.applied = (
            not is_signed_helper(self.helper)  # built from fixed source; no shim
            and os.environ.get("MEETING_NOTES_TAPFIX", "1") != "0"
            and self.previous is None
            and os.path.isfile(TAPFIX_SHIM)
        )
        if self.applied:
            os.environ["DYLD_INSERT_LIBRARIES"] = TAPFIX_SHIM
        return self

    def __exit__(self, *exc):
        if self.applied:
            os.environ.pop("DYLD_INSERT_LIBRARIES", None)
        return False


class _ScreenCaptureEnv:
    """Tell the helper not to start ScreenCaptureKit when it has no grant."""

    def __init__(self, helper=None):
        self.helper = helper
        self.applied = False

    def __enter__(self):
        from meeting_notes.macos_capture import SCREEN_CAPTURE_ENV, screen_capture_policy

        self.name = SCREEN_CAPTURE_ENV
        self.previous = os.environ.get(self.name)
        policy = screen_capture_policy(self.helper)
        if policy and self.previous is None:
            os.environ[self.name] = policy
            self.applied = True
        return self

    def __exit__(self, *exc):
        if self.applied:
            os.environ.pop(self.name, None)
        return False


def _start_helper(helper, output_path, device_index, separate_tracks=False):
    """Record with the Swift helper. If it exits immediately, use ffmpeg.

    The helper mixes system audio and the microphone. ffmpeg records one
    AVFoundation input and cannot hear other applications, so it is only the
    fallback when the helper is missing or refuses to start.
    """
    with _TapfixEnv(helper), _ScreenCaptureEnv(helper):
        process = popen_responsible(
            helper_record_argv(
                helper,
                output_path,
                *(_track_paths(output_path) if separate_tracks else (None, None)),
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    try:
        process.wait(timeout=0.6)
    except subprocess.TimeoutExpired:
        if process.stderr is not None:
            folder = os.path.dirname(os.path.abspath(output_path))
            threading.Thread(
                target=_relay_stderr, args=(process.stderr, folder), daemon=True
            ).start()
        return process
    if process.stderr is not None:
        try:
            error = process.stderr.read()
        except Exception:
            error = b""
        if error:
            print(error.decode("utf-8", "replace"), end="", file=sys.stderr)
    print(
        "System-audio helper exited. Recording the AVFoundation input device "
        "instead (other participants are on that device only if it already "
        "carries their audio).",
        file=sys.stderr,
    )
    return _start_ffmpeg(output_path, device_index)


def record_audio(output_path, device_index="1", separate_tracks=False):
    """Start a macOS recording and return the subprocess handle.

    `separate_tracks` matches the Windows recorder. The helper then writes
    audio-self.wav (microphone) and audio-others.wav (system audio) beside
    the mix, so speaker names use the same tile and two-person rules as
    Windows and do not require captions.

    When ``scripts/setup_macos.sh`` has built the helper, that program
    captures system audio (Core Audio process tap; ScreenCaptureKit only as a
    last resort, and never without a Screen Recording grant)
    plus the microphone. Otherwise this is the original ffmpeg AVFoundation
    recording of one input device.
    """
    device = avfoundation_device(os.environ, device_index)
    helper = find_capture_helper()
    backend = capture_backend_for(os.environ, helper is not None)
    if backend == "helper":
        if not helper:
            print(
                "Error: MEETING_NOTES_CAPTURE=helper but the audio helper is not installed.",
                file=sys.stderr,
            )
            print("Run scripts/setup_macos.sh, or unset MEETING_NOTES_CAPTURE.", file=sys.stderr)
            sys.exit(1)
        return _start_helper(helper, output_path, device, separate_tracks=separate_tracks)
    return _start_ffmpeg(output_path, device)


def stop_recording(process):
    """Stop ffmpeg or the audio helper by sending ``q`` and closing stdin.

    ffmpeg quits on the ``q`` byte. The helper reads a line, and also stops
    when stdin hits EOF, which is what closing the pipe does.
    """
    if process.poll() is None and process.stdin:
        try:
            process.stdin.write(b"q\n")
            process.stdin.flush()
            process.stdin.close()
        except Exception:
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # A helper that will not exit still holds the WAV files open.
            # Transcribing them while it writes gives a broken transcript,
            # and the process would otherwise record on indefinitely.
            print(
                "Recorder did not stop within 10 s; killing it.", file=sys.stderr
            )
            try:
                process.kill()
            except Exception:
                pass
            try:
                process.wait(timeout=5)
            except Exception:
                pass
