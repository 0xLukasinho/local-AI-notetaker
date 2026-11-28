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
* The installed helper from Nov 16 is ad-hoc signed. macOS privacy grants for
  an ad-hoc binary are keyed to its exact hash, so any rebuild silently drops
  them. Until the signed helper is verified, the old helper keeps recording
  with `~/.meeting-notes/shim/libtapfix.dylib` (forces the tap exclusive at
  run time; the binary and its grants stay unchanged).

### TCC-safe install path (signed helper)

`install_macos.sh` creates a self-signed code-signing certificate in its own
keychain (`~/.meeting-notes/signing/`, random password in a 0600 file, no
login-keychain changes, no prompts) and signs
`~/.meeting-notes/bin/MeetingAudioCapture-signed.app` with it (hardened
runtime, microphone entitlement, identifier `com.meeting-notes.audio-capture`).
Its designated requirement is
`identifier "com.meeting-notes.audio-capture" and certificate leaf = H"<cert>"`,
which does not change when the helper is rebuilt, so grants survive updates.

One-time switch (the only manual step, ever):

```bash
~/.meeting-notes/venv/bin/meeting-notes selftest --verify-signed
```

Click **Allow** when macOS asks whether *Meeting Audio Capture* may record
audio. The command records a test clip with the signed helper; only if the
remote track is non-silent and >= 95 % of wall clock does it write
`~/.meeting-notes/bin/.signed-helper-verified.json`. From then on recording
uses the signed helper (no shim is loaded), and the next installer run moves
the shim to `~/.meeting-notes/backups/`. Window-title probing keeps using the
old helper unless the signed one also has Screen Recording.

### ScreenCaptureKit fallback (TCC -3801)

Recording uses the Core Audio process tap. If the tap delivers only digital
silence for 15 s (often just the seconds before anyone in the call speaks),
the helper tries ScreenCaptureKit. Without a *Screen & System Audio
Recording* grant for `MeetingAudioCapture-signed` that fails with
`SCStreamErrorDomain -3801` and the helper keeps the tap, which picks up the
call as soon as Chrome plays audio. The recording is not affected. To make
the fallback usable, grant the signed helper once in System Settings >
Privacy & Security > Screen & System Audio Recording; `selftest` shows a WARN
until then.

### Track sync (fixed Nov 27)

The helper paced its writer by the microphone and took the same number of
samples from the system-audio buffer. System audio starts first; the
microphone takes seconds to deliver its first buffer, so that head start
stayed queued for the whole call and `audio-others.wav` (and the mix) ran
1-4 s late. The helper now drops queued system audio beyond what the
microphone has delivered and logs `capture: first-frame-epoch=...`, which the
recorder stores as `audio_start_epoch` in `status.json`. Older recordings are
corrected at transcription time from the measured lag (`alignment` in
`transcript.json`). The fix needs the helper rebuilt and re-signed:
`scripts/install_macos.sh`, then `meeting-notes selftest --capture`.

## Speaker names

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
  is sent as `transcript_archive_path`.
* WAVs are deleted only when the transcript is verified (non-empty, has
  segments, not mic-only) **and**, for watcher calls, delivered or archived.
  Otherwise `status.json` says `audio_kept` and why, and
  `meeting-notes reprocess` can redo it.
* A recording that transcribes to nothing is not re-transcribed on every
  watcher start any more.

## Tests

```bash
python -m pytest -q                      # unit + integration (never touches the live LaunchAgent)
MEETING_NOTES_E2E=1 python -m pytest tests/test_e2e_capture.py -s   # real capture on this Mac
```

`tests/conftest.py` points `HOME` at a temp dir and fails any test that runs
`launchctl`.
