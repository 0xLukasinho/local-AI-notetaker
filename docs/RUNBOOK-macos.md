# Meeting Notes on macOS: runbook

## Install or update (the only supported way)

```bash
scripts/install_macos.sh          # install / update; waits while a call records
scripts/install_macos.sh --check  # show state, change nothing
```

The installer is idempotent. It never rebuilds the old helper in place, never
edits the LaunchAgent by hand, and never prints secrets. Steps: idle check ->
venv + package (non-editable) -> capture helper
built from `native/macos` and signed with a stable local identity -> config
migration (with a backup) -> LaunchAgent via `meeting-notes watch --install`
(ProcessType Interactive) -> `meeting-notes selftest`.

## Health check

```bash
~/.meeting-notes/venv/bin/meeting-notes selftest            # static checks
~/.meeting-notes/venv/bin/meeting-notes selftest --capture  # + real capture of a 3-voice clip
~/.meeting-notes/venv/bin/meeting-notes selftest --e2e      # + name the speakers from a Meet timeline
```

PASS / WARN / FAIL lines with evidence: LaunchAgent ProcessType, watcher
heartbeat and scheduling priority (Background throttling = pri 4, lost ~50 %
of audio on Nov 24), which helper records and its designated requirement,
track sync (`--capture`: the remote track must not lag the microphone),
webhook/archive settings (values never shown), and the last five sessions. The capture checks refuse to run while a call records.

Logs: `~/.meeting-notes/watch.log` (watcher), `<session>/recorder.log`,
`<session>/resume.log`, `~/.meeting-notes/launchd.err.log`.

## Capture: why the remote track was silent, and the permanent fix

* The helper set `CATapDescription.isExclusive = false` after
  `stereoGlobalTapButExcludeProcesses: []`. Exclusive means "everything except
  the list", so false turned the empty exclusion list into an empty inclusion
  list: the tap captured no process and wrote digital silence. Fixed in
  `native/macos/MeetingAudioCapture.swift` (plus App Nap opt-out, a capped mix
  buffer, and a writer paced by the microphone clock).
* There is one capture helper, `MeetingAudioCapture-signed.app`. The older
  ad-hoc helper and its run-time shim were removed in December 2026.

### TCC-safe install path (signed helper)

`install_macos.sh` creates a self-signed code-signing certificate in its own
keychain (`~/.meeting-notes/signing/`, random password in a 0600 file, no
login-keychain changes, no prompts) and signs
`~/.meeting-notes/bin/MeetingAudioCapture-signed.app` with it (hardened
runtime, microphone entitlement, identifier `com.meeting-notes.audio-capture`).
Its designated requirement is
`identifier "com.meeting-notes.audio-capture" and certificate leaf = H"<cert>"`,
which does not change when the helper is rebuilt, so grants survive updates.

One-time steps on a new Mac:

```bash
~/.meeting-notes/venv/bin/meeting-notes selftest --verify-signed
~/.meeting-notes/venv/bin/meeting-notes permissions request
```

The first plays a test clip; click **Allow** when macOS asks whether
*Meeting Audio Capture* may record audio. It passes only if the remote
track is non-silent and at least 95 % of the wall-clock time was captured.
The second asks for *Screen & System Audio Recording*, which Slack huddle
detection needs to read window titles. Switch the entry on in System
Settings > Privacy & Security. It is listed as `MeetingAudioCapture-signed`.

If the entry is on and `meeting-notes permissions check` still says
`missing`, the entry belongs to an older build of the helper. Clear it and
ask again:

```bash
tccutil reset ScreenCapture com.meeting-notes.audio-capture
~/.meeting-notes/venv/bin/meeting-notes permissions request
```

### System audio: process tap, then ScreenCaptureKit

Recording uses the Core Audio process tap. Silence does **not** trigger a
switch: a quiet start is normal, and the tap picks up the call as soon as
Chrome plays audio. ScreenCaptureKit is used only when

* System Audio Recording is not granted (it is then tried first), or
* the tap cannot be created, or
* a tap that had delivered audio dies with its device and cannot be
  restarted (the helper restarts it up to three times per call).

Without a *Screen & System Audio Recording* grant for
`MeetingAudioCapture-signed`, ScreenCaptureKit fails with
`SCStreamErrorDomain -3801` and the helper keeps the tap.

### When capture goes wrong mid-call

* **Microphone stops** (the input device changed, e.g. AirPods connected):
  the helper logs `capture-warning: the microphone stopped delivering
  audio`, keeps recording system audio, and reopens the microphone every
  five seconds. Look in the session's `recorder.log`.
* **Helper exits**: the recorder notices within a second, transcribes what
  was captured, and the watcher starts a new recording for the rest of the
  call (up to three times per call). `status.json` gets
  `recorder_ended_early: true`.
* **Short recording**: when less than 85 % of the recording time ended up
  as audio, `status.json` gets `audio_shortfall_seconds`.
* **Crash or power loss**: WAV headers are refreshed about every five
  seconds, so at most the last few seconds are lost.

Mic track = you (`self_name`). Remote names come only from Google Meet via
the Chrome extension: the caption speaker (CC on), else the tile Meet
highlights as speaking, else the only other participant. Nothing is guessed
from voices, wording, calendars or window titles. Put your full Meet display
name in `self_aliases` so your own tile is never a remote speaker. Details:
README, "Speaker names". Voice profiles, `meeting-notes voices`,
`meeting-notes models` and `meeting-notes calendar` were removed; an old
`~/.meeting-notes/voices/` and `~/.meeting-notes/models/` can be deleted.

## Delivery and audio retention

* Webhook: JSON bodies <= `webhook_max_body_bytes` with `chunk_index`,
  `chunk_count`, `transcript_sha256`; a receiver that echoes a different
  checksum fails the delivery (retried, kept in the outbox).
* `transcript_archive_dir` (the installer points it at
  `My Drive/Meeting Transcripts`): every call's complete `transcript.txt`,
  `transcript.json` and `transcript.sha256`, verified after writing. Its path
  is sent as `transcript_archive_path`. Only watcher sessions are archived;
  a manual `start` stays local.
* The webhook must be `https://` and must not redirect. A redirect is a
  failed delivery (the token is not sent on).
* WAVs are deleted only when the transcript is verified (non-empty, has
  segments, not mic-only) **and**, for watcher calls, delivered or archived.
  Otherwise `status.json` says `audio_kept` and why, and
  `meeting-notes reprocess` can redo it.
* A recording that transcribes to nothing is not re-transcribed on every
  watcher start any more.

## Watcher

* `meeting-notes watch --status` shows the watcher, its heartbeat and any
  recording. `~/.meeting-notes/watch.log` is the log.
* After sleep the supervisor waits up to a minute for a new heartbeat before
  it treats the watcher as hung. A healthy watcher is no longer killed on
  wake.
* A watcher that restarts mid-call takes over the recording that is already
  running. A recording left running with no call is stopped after about
  100 s.
* Anything the watcher prints outside its log (a crash at import, native
  code) is in `~/.meeting-notes/watcher.stderr.log`. `watch.log` records how
  each watcher ended (`watcher pid N ended: signal SIGKILL`).
* A folder whose transcription fails is retried after 5, 10, 15 and 20
  minutes, then left alone. `meeting-notes process FOLDER` retries it by
  hand.
* Config problems (a misspelt key, a wrong type) are logged as
  `Config: ...` when the watcher starts. A bad value keeps its default.

## Checking a transcript

Each session folder holds, next to `transcript.txt`:

* `transcript.json`: `alignment` says what was measured. `echo_measured`
  (true / false / null), `bleed_words_removed`, `remote_words_by_rule` (how
  each remote word got its name), `meet_samples_without_tiles`,
  `single_remote_highlight_share`, `tracks_skipped_as_silent`.
* `bleed-removed.json`: every microphone word removed as echo, with its
  time and the rule that removed it.
* `words.json`: what Whisper heard on each track, before naming.
  `meeting-notes reprocess FOLDER --no-summary --names-only` names the
  session again from this file in seconds.
* `speakers.raw.jsonl`: the Meet samples exactly as the extension sent them
  (caption text left out).

`reprocess` keeps the earlier files as `transcript.previous.txt` / `.json`
and, for a watcher session, sends the new transcript to the webhook and the
archive again (`--no-deliver` to skip).

## Tests

```bash
python -m pytest -q                      # unit + integration (never touches the live LaunchAgent)
MEETING_NOTES_E2E=1 python -m pytest tests/test_e2e_capture.py -s   # real capture on this Mac
```

`tests/conftest.py` points `HOME` at a temp dir and fails any test that runs
`launchctl`.
