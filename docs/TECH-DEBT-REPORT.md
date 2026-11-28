# Tech-debt report and fix log: local-AI-notetaker

Date: 2026-11-27. Branch: `fix/meet-names-from-extension`.

## TL;DR

* **The Chrome extension was reading Meet correctly all along.** On the
  2026-11-27 call it reported Ada as the active speaker in 2,272 samples
  and Lukas in 929. The names were wrecked *after* that, by five separate
  bugs. All five are fixed on this branch.
* The "voice recognition" (sherpa-onnx diarization + voice profiles) and the
  name guessing from transcript text, window titles, calendars and Slack
  channel rosters are **removed**: about 2,000 lines of code plus their
  tests, config keys and CLI commands. Names now come only from what Meet
  shows.
* Slack Huddles: yes, the names can be read, but not with the Chrome
  extension (Slack desktop is not a web page). Options and a plan are in
  section 4. Nothing for Slack is built yet, because it can't be checked
  without a live huddle.
* 296 tests pass (`python -m pytest -q`). The new pipeline was run on a real
  10-minute excerpt of the broken call (results in 1.6).

---

## 1. Why speaker names were wrong on the MacBook (root causes)

All numbers below come from a real 2026-11-27 1:1 call
(87 min, Lukas + Ada Lovelace). The old transcript had three speakers:
`Lukas`, `Lukas Müller`, and `Grace Grace`. Most remote sentences
also appeared twice.

### 1.1 The capture helper shifted the remote track 1-4 s late (fixed)

`native/macos/MeetingAudioCapture.swift` paces its writer by the microphone.
Each cycle takes as many samples from the system-audio buffer as the mic has
delivered. System audio starts first; AVAudioEngine takes a few seconds to
deliver the first mic buffer. That head start stayed at the front of the
system buffer **for the whole call**.

Measured by cross-correlating mic bleed with the remote track:

| session | remote track late by |
|---|---|
| 2026-11-27 (1:1 call, 87 min) | **+3.52 s** (constant across all 87 min) |
| 2026-11-27 (3-person call) | **+0.96 s** |
| 2026-11-26 (call) | -0.02 s (fine) |

The mixed `audio.wav` has the same problem: the remote voice appears twice,
3.5 s apart.

**Fix:**
* Before every write, the helper drops system audio queued beyond what the
  mic has delivered: the whole head start before the first write, then
  anything over 0.25 s.
* It logs `capture: first-frame-epoch=<unix time>`.
* `recorder_mac.py` stores that as `audio_start_epoch` in `status.json`.

### 1.2 The Meet timeline was stamped from process launch (fixed)

`SpeakerBridge.mark_audio_start()` ran when the helper was launched, not
when the first sample was recorded. On top of that, Meet's speaking
highlight trails the audio. Combined, the Meet timeline ran **4.75 s late**
against the audio, so names were applied to the wrong sentences.

**Fix:**
* Every bridge sample now carries `wall` (epoch seconds).
* With `audio_start_epoch` known, `t` is recomputed from the wall clock.
* For older recordings, `speakers.estimate_alignment` measures the lag by
  correlating the Meet "remote speaking" timeline with the remote track's
  speech, and applies it.

### 1.3 Your own Meet tile was treated as a remote person (fixed)

The extension never flagged the local tile as self on current Meet
(`self` was empty in all 4,099 samples). "Lukas Müller" was therefore a
second "remote participant". Because of the timing skew in 1.1 and 1.2,
remote words landed in your highlight windows and were labeled with your
name.

**Fix:** a Meet name is the local user when it matches `self_name` or
`self_aliases` (case- and accent-insensitive), or the extension's self flag.
If none match, `detect_self_by_audio` picks the tile whose highlight lines
up with the mic rather than the remote track. Your config already has
`self_aliases = "Lukas Müller, ..."`. Before this change, only the
naming code that has now been removed read that key.

### 1.4 Voice profiles overrode Meet's correct name, and fed themselves (removed)

The old `speaker_map` for this call said:

> `Ada Lovelace` → display **"Grace Grace"**, confidence 0.95,
> evidence: "voice matches the saved profile of Grace Grace (0.91)"

"Grace Grace" was a mishearing that got "confirmed" on 2026-11-26. It was
saved as a voice embedding, matched on every later call, re-saved each time
(`profiles.json` lists 4 sessions), and added to Whisper's vocabulary prompt.
A probabilistic voice match beat the ground truth on the screen. That loop
can't be tuned safely, so it was removed (section 2).

### 1.5 Mic bleed duplicated every remote sentence (fixed)

On loudspeakers the mic hears the remote side. The old echo check compared
one Whisper segment against one other segment and needed 90 % word
coverage. Whisper cuts the two tracks into different segments, and the
tracks were 3.5 s apart (1.1), so almost nothing matched.

**Fix (`remove_bleed`):** after timing correction, each mic word is checked
against the remote words within ±2 s:

1. Mic words that repeat ≥ 3 remote words in order are removed (2 words when
   Meet shows a remote person, not you, speaking).
2. A mic word is also removed when Meet shows you silent, a remote person
   speaking, and the remote track has words at that moment. Whisper often
   hears the echo differently from the clean track ("the beady" vs "the BD
   pipeline"), so wording alone misses it.

What you say over someone else is kept, because Meet highlights you then.

### 1.6 Result on the real call (10-minute excerpt, Whisper medium on MPS)

| | old transcript | new pipeline |
|---|---|---|
| speakers | `Lukas` 42, `Lukas Müller` 15, `Grace Grace` 23 lines | `Lukas` 27, `Ada Lovelace` 28 lines |
| duplicated echo lines | most remote sentences | none (1,346 echo words removed) |
| timing corrections | none | remote track 3.52 s, Meet timeline 4.75 s |

`transcript.json` now records all of this under `alignment`.

---

## 2. What was removed

| removed | why |
|---|---|
| `meeting_notes/diarize.py` (946 lines): sherpa-onnx, pyannote, speechbrain, resemblyzer, a built-in numpy clusterer | Voice clustering guessed who was who. Meet already knows. |
| `meeting_notes/voice_profiles.py`, `~/.meeting-notes/voices/` store, `meeting-notes voices` | The self-reinforcing loop in 1.4. |
| `meeting_notes/speaker_naming.py` (610 lines): names from self-introductions, "thanks, X" vocatives, elimination, window titles, Slack channel rosters | Guessing from wording. It produced names nobody had on screen. |
| `meeting_notes/calendar_roster.py`, `calendar_sync.py`, `data/macos_calendar.jxa`, `meeting-notes calendar` | Only used as a naming roster. |
| `meeting-notes models`, installer step that downloads ONNX models, `speakers` extra in `pyproject.toml` | No model is needed any more. |
| "keep audio until names are confident" (`needs_relabel`, `unconfirmed_speakers`) | No confidence scores any more. Audio retention is back to: verified transcript + delivered/archived. |
| config keys `diarize*`, `hf_token`, `voice_profiles`, `organizations`, `calendar_*`, `slack_channel_rosters` | Ignored if present. `install_macos.sh` comments them out (with a backup). |

Kept: `self_aliases` (now recognises your own Meet tile) and `known_people`
(Whisper spelling hints only).

## 3. What changed (files)

* `meeting_notes/speakers.py`: new naming core (`MeetTimeline`,
  `estimate_alignment` / `measure_track_lag`, `remove_bleed`,
  `smooth_speakers`, `detect_self_by_audio`). It went from 1,763 to 1,476
  lines and no longer depends on the 2,000 lines of removed modules. Order
  for a remote word: caption speaker → single highlighted tile → the only
  other participant → nearest single highlight within 2 s → `Remote`
  (`Them` without the extension).
* `meeting_notes/cli.py`: `start` / `reprocess` use the same transcription
  path as the watcher (`session_finish.write_transcript`). Before, there
  were two diverging copies, and manual runs skipped naming options.
* `meeting_notes/session_finish.py`, `config.py`, `selftest.py`,
  `recorder_mac.py`, `speaker_bridge.py`: rewired as above.
* `selftest --capture` now also checks **track sync**. `selftest --e2e`
  writes the Meet timeline the extension would report for the test clip and
  checks every remote line carries the name Meet showed. The old e2e test
  checked names guessed from the clip's wording.
* `scripts/install_macos.sh`: no sherpa/models step; retires old keys;
  config backups are now `0600`.
* README, RUNBOOK, `config.example.toml`: rewritten speaker sections.

### To deploy on the MacBook

1. `scripts/install_macos.sh`. This rebuilds and re-signs the capture helper
   with the sync fix. The signing identity is stable, so TCC grants should
   survive, but confirm with step 2.
2. `~/.meeting-notes/venv/bin/meeting-notes selftest --capture` → expect
   `[PASS] track sync`.
3. The extension did not change, so no Chrome reload is needed.
4. Optional, re-name past calls whose audio is still there (they are all
   `keep_audio = true`):
   `meeting-notes reprocess <session-folder> --no-summary`. This
   overwrites that session's `transcript.txt` / `.json`.
5. Optional cleanup: `rm -r ~/.meeting-notes/voices ~/.meeting-notes/models`
   and `chmod 600 ~/.meeting-notes/config.toml.bak*`. One old backup is
   world-readable and holds the webhook token.

---

## 4. Slack Huddles: can we read the names?

Yes, but not with the Chrome extension. The Slack desktop app (4.53.287
here) is Electron, so it isn't a tab a content script can reach. Options:

| option | how | pros | cons |
|---|---|---|---|
| **A. macOS Accessibility (recommended)** | The signed helper sets `AXManualAccessibility` on Slack's app element (this makes Electron expose its UI tree), then reads the huddle window's participant names and, if exposed, the speaking indicator every ~0.5 s. It writes the same `speakers.jsonl` samples the Meet extension writes. | Works with the desktop app. No Slack restart, no network, no tokens. The naming pipeline is already source-agnostic. | Needs a one-time **Accessibility** grant for Meeting Audio Capture. Whether Slack exposes "who is speaking" in AX is unverified. A participant list alone already names every 1:1 huddle. |
| B. Chromium remote debugging | Launch Slack with `--remote-debugging-port` and inject a DOM reader over CDP. The Electron fuse check shows `EnableNodeCliInspectArguments` is off, but that fuse doesn't cover the Chromium switch. Untested: Slack may still strip it. | Full DOM access, like Meet. | Slack has to be restarted with the flag. The open debug port lets **any local process** read your Slack session. Not recommended. |
| C. Huddles in Chrome | Add `app.slack.com` to the extension and read the huddle UI like Meet. | Same code path as Meet. Also solves "Slack in a browser is not detected". | Only if you take huddles in the browser. |

What I checked: Slack is installed and running. The AX probe could not read
it from this shell because no Accessibility grant (`-25211`), and no huddle
was running.

Plan:

1. Add `meeting-audio-capture slack-dump`, which prints Slack's AX tree.
2. Grant Accessibility and run it once during a live huddle, to find the
   participant and speaking nodes.
3. Implement the reader against what the dump shows, then add a Slack
   source to `_uses_meet_speaker_bridge`.

Until then a huddle is `self_name` vs `Them`.
`reprocess FOLDER --participants "Name"` names the other side of a 1:1
huddle. The Slack window title is **not** used. It shows whatever
conversation you are looking at, not necessarily the huddle's.

---

## 5. Remaining tech debt and proposed fixes

Priority: **P0** fix soon (security or data correctness), **P1** worth
doing next, **P2** cleanup.

### Security

| # | P | finding | proposed fix |
|---|---|---|---|
| S1 | done | Neither `127.0.0.1:8765/speakers` nor `:8766/presence` checks the request `Origin`. The bridge even sends `Access-Control-Allow-Origin: *`. A `text/plain` POST needs no CORS preflight. So any web page open during a call can inject fake speaker samples, and any page at any time can send fake "in call" presence, which can **start a recording**. Chrome's Local Network Access prompt mitigates this partly. | Reject unless `Origin` is `https://meet.google.com` or `chrome-extension://<the installed id>` (`extension_install` already computes the id). Require `Content-Type: application/json`. Better still: bake a random per-install token into the extension copy (like the port) and require it as a header. |
| S2 | P1 | `~/.meeting-notes/config.toml.bak-20261125-190110` is `0644` and contains the webhook bearer token. | New backups are `0600` (fixed). `chmod 600` the old one. Consider pruning backups older than 30 days. |
| S3 | P2 | The webhook token sits in plaintext in `config.toml`. | Store it in the macOS Keychain (`security add-generic-password`) and read it at delivery time. Keep the env-var override. |

### Correctness

| # | P | finding | proposed fix |
|---|---|---|---|
| C1 | done (partly) | **Fixed:** the extension now keeps reporting with `tiles_visible: false`, reads tiles from Meet's picture-in-picture window, and gaps become `Unknown` with markers in the transcript instead of the last name. **Open:** who spoke during a gap on group calls. Originally: the Meet extension stops sending samples when it can't find participant tiles, e.g. a presentation layout or a UI change. On 11-27, samples ended at 11:45 while the call ran to 11:56, so the last 11 minutes had no names. There was also an 89 s gap at minute 11. | `sample()` returns silently when `inCall` is false. Use the presence signal (leave button) for "in call", keep sending participants, and send an explicit "no tiles visible" flag. `speakers.py` should report coverage (share of remote speech with a Meet highlight) in `alignment`, and the watcher should log a warning when it drops. |
| C2 | P1 | The extension's self detection fails on current Meet (`self` is empty in every sample). Python now compensates, but the extension should report it. | The local tile's `<video>` is mirrored (`transform: scaleX(-1)`) when the camera is on. The people panel labels you "(You)". Read the self name once from the people panel, or from the account chip (`aria-label` "Google Account: <name>"). |
| C3 | P1 | Speaking detection relies on obfuscated class names (`.a4cQT`, `.KcIKyf`, `.nMcdL`…) and a "DOM mutation activity per tile" heuristic. A Meet redesign breaks it silently. | Keep the heuristic, but add the health signal from C1, plus a `tests/meet_dom_check.js` fixture captured from a real call each time Meet changes. |
| C4 | P1 | The Windows recorder has the same pattern as 1.1. `SPK_LAG_CAP` keeps the *latest* 1 s of loopback, so the remote track can run up to 1 s late. | Same fix as the Swift helper: drop loopback surplus beyond the mic count (plus slack). The Python alignment already corrects it after the fact. |
| C5 | P1 | RUNBOOK said the helper falls back to ScreenCaptureKit after 15 s of digital silence. The code deliberately doesn't ("A quiet start is normal"). | Doc fixed where touched. Do a docs-vs-code pass (see M7). |
| C6 | P2 | Old sessions recorded before the helper fix still have a skewed `audio.wav` mix. Only the plain path (no tracks) uses it. | Nothing to do for tracked sessions. Plain/mix-only sessions can't be fixed after the fact. |

### Maintainability

| # | P | finding | proposed fix |
|---|---|---|---|
| M1 | P1 | **No CI.** The repo has no `.github/workflows`, and large unreviewed bot diffs (GrokBot: 11 commits on Nov 23-25, the voice-naming system included) went straight to `main`. One commit is literally "Commit the watcher/launchd changes deployed on Nov 18 that were never committed". | Add a GitHub Actions job: `pytest -q` on macOS and Windows, `pyflakes`, `swiftc -typecheck`. Protect `main` and require PR review. |
| M2 | P1 | `cli.py` is 1.5 k lines (argument parsing, recording loop, stop signals, extension status…). `watcher.py` (1,124) + `watch_guard.py` (1,091) + `autostart.py` (551) + `launchd_agent.py` (312) is ~3 k lines of process supervision, with 31 `except Exception` in `watcher.py` alone. | Split `cli.py` into `commands/`. In the watcher, narrow the excepts or log them at `exception()` level. Silently swallowed errors are why failures like C1 go unnoticed. |
| M3 | P1 | Two capture helpers (legacy ad-hoc + signed), a `DYLD_INSERT_LIBRARIES` tap-fix shim, verification markers, and a "fallback probe" helper. | Once `selftest --verify-signed` has passed (it has on this Mac), delete the legacy helper, the shim (`native/macos/shim/tapfix.m`, `_TapfixEnv`) and the fallback-probe code. That's one helper and one code path. |
| M4 | P2 | Dead code: `meeting_notes/summarizer_local.py`. Nothing imports it, and it needs `ollama`, which isn't a dependency. | Delete it, or wire it up properly as an optional backend. |
| M5 | P2 | Company-specific defaults are hardcoded in code (`whisper_vocabulary` "Greek, Bebop, Coinbase…" in both `config.py` and `transcriber.py`). | Neutral code default, one definition; keep the glossary in `config.toml`. |
| M6 | P2 | The default Claude model `claude-opus-4-7` is hardcoded twice (`cli.py`, `summarizer.py`) and is outdated. | One constant, configurable in `config.toml`. |
| M7 | P2 | README is 47 KB, mixes Windows and macOS, and reads like release notes. It contradicted itself (e.g. "leave `diarize` off" while the default was `true`). | Restructure: Quick start / macOS / Windows / Reference (config table) / Troubleshooting. Move history into a CHANGELOG. |
| M8 | P2 | The venv uses `/usr/bin/python3` 3.9.6 (EOL). That forces the custom TOML parser (`_parse_simple_toml`) and pins old `pycaw`. | Install with Python 3.12 (python.org or `uv`), then use `tomllib`. |
| M9 | P2 | State-file sprawl in `~/.meeting-notes`: `heartbeat.json`, `watcher.json`, `watcher.pid`, `watcher.lock`, `stop-request.json`, `autostart.json`, `installed-from.json`, `transcribe.lock`, signed-helper markers. | Consolidate into one `state.json` plus the lock. |
| M10 | P2 | Session folders hold manual relabel leftovers (`transcript.relabeled*.txt`, `*.bak`) and old `status.json` fields (`speaker_map`, `needs_relabel`). | Harmless. After step 4 of "To deploy", delete the relabel files. |
| M11 | P2 | `docs/PRD-*` and `docs/plans/2026-07-01-*` describe the July design. | Archive them under `docs/archive/`. |

---

## 6. How to verify

```bash
python -m pytest -q                                          # 296 pass, 4 skipped
~/.meeting-notes/venv/bin/meeting-notes selftest --capture   # after install: [PASS] track sync
~/.meeting-notes/venv/bin/meeting-notes selftest --e2e       # names from a Meet timeline
```

In any new `transcript.json`, `alignment` should show
`remote_track_lag_seconds` ≈ 0 once the rebuilt helper is installed, a
small `meet_timeline_lag_seconds` (Meet's own highlight delay), and
`bleed_words_removed`.
