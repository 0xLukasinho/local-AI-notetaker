# Tech-debt report: local-AI-notetaker

Date: 2026-12-18. Code state: `main` at `0bd31ec` (PR #18).
This replaces the 2026-11-27 report. The earlier text (root causes of the
November naming bugs, list of removed modules) is in git history:
`git show 66115e2:docs/TECH-DEBT-REPORT.md`.

## How this was produced

* Every source file was read in full: the Python package, the Swift helper,
  the Chrome extension, the install scripts and the tests.
* The test suite was run: 304 pass, 6 skipped (5 of the 6 are the extension
  DOM tests, which need `jsdom` and never run on this Mac).
* Findings were checked against real use: 33 days of `watch.log`
  (2026-11-15 to 2026-12-18) and the 108 recorded sessions (numbers only, no
  meeting content).
* Each finding below marked **verified** was confirmed in the code or the
  data. Items marked **likely** follow from the code but were not triggered.

## Bottom line

The app works day to day: all 108 sessions finished and were delivered, and
the November sync fix holds. It is not yet a safe base for major features,
for three reasons:

1. **The background watcher is killed about three times a day by its own
   supervisor**, and several failure paths lose a recording without retry.
2. **Speaker naming and echo removal change the transcript in ways nobody
   can audit or undo.** One of the fixes the last report called done has
   never run in real use.
3. **The foundations every feature would build on are thin**: config
   parsing, the pipeline living inside `cli.py`, no CI, no versioned data
   formats, and a notes step that has never run in real use.

Section 2 lists the 16 items to fix first, in four work packages. Section 3
maps them to the planned features.

## Fix status (branch `fix/watcher-reliability`, 2026-12-18)

Not yet merged or installed. 374 tests pass, including the extension DOM
tests. Status per item of sections 2 and 4:

| Item | Status | What changed |
|---|---|---|
| A1 | fixed | Before a hang-kill the supervisor waits up to 60 s for a new heartbeat. |
| A2 | fixed | The supervisor waits on the watcher it starts, and logs how it ended. |
| A3 | fixed | A new watcher takes over a running watch recording; one left with no call is stopped after about 100 s. |
| A4 | fixed | A recording that fails or ends mid-call is restarted (three times per call). The recorder notices a dead helper and records `audio_shortfall_seconds`. |
| A5 | fixed | Lock owner is checked by process start time; stop requests match by folder only; stop file is written before the status update. |
| A6 | fixed | Watcher stderr goes to `watcher.stderr.log`; SIGTERM is handled and leaves the recording running. Cause of past deaths still unknown. |
| A7 | fixed | A probe that times out is killed. |
| A8 | partly | Failed folders: retry after 5 to 20 min, at most five attempts, counted in `status.json`. No webhook: old sessions are no longer re-queued. A full per-session job record is still open. |
| B1 | fixed, untested on hardware | The helper records system audio on its own when the mic stalls and reopens the mic every 5 s. Needs a test with AirPods after install. |
| B2 | fixed | Stop kills a helper that does not exit within 10 s. |
| B3 | fixed | WAV header refreshed every 5 s; write errors logged; 64-bit frame counter. |
| B4 | open | Needs a Screen Recording grant for the signed helper first (a manual step). |
| C1 | fixed | `tiles_visible` is stored; blind stretches become Unknown. Tested through the bridge. |
| C2 | fixed | Unattributed speech takes a neighbour's name only for up to 6 s between the same person, or 3 s / 8 words next to one. |
| C3 | partly | Nothing is removed when no echo is measured between the tracks, or when your own tile is not identified. Repeats must be within 2 s. Every removed word is in `bleed-removed.json`. On loudspeaker calls the highlight rule still removes what you say over a remote speaker; the log now makes that measurable. |
| C4 | fixed | The loudest 10 s decides; skipped tracks are named in `transcript.json`. |
| C5 | partly | `words.json` and `speakers.raw.jsonl` are kept; `reprocess --names-only` re-names without Whisper. "Verified" is still "non-empty". |
| C6 | partly | `transcript.json` has `schema_version` and health numbers; samples carry the extension version. `status.json` and `speakers.jsonl` are unversioned. |
| D1 | partly | Unknown keys warn with a suggestion; a bad value keeps its default; escapes and table headers parse the same on every Python; any Whisper model name is accepted. Still Python 3.9. |
| D2 | partly | CI workflow added (not yet run on GitHub). Tests cannot reach the real control folder. Branch protection is a repository setting, still off. |
| D3 | partly | `reprocess` keeps the previous transcript and delivers the new one. The pipeline still lives in `cli.py`. |
| D4 | fixed | Manual sessions are not archived; redirects and plain http are refused; archive runs before delivery. |
| D5 | open | Deferred: transcript-only is the intended mode for now. |
| D6 | partly | Installer writes `installed-from.json`; `meeting-notes --version`; installer is executable. Dependencies are still unpinned. |
| E1 | open | Needs a change tested in a real Chrome. |
| E3 | fixed | Names with titles and initials are accepted. |
| E9 | partly | RUNBOOK corrected and extended. README not yet rewritten. |
| E10 | partly | Removed in the recorder path; the one in `session_finish.py` remains. |
| E2, E4 to E8, E11, E12 | open | |

### Phase 1 clean-up (branch `refactor/phase-1-cleanup`, 2026-12-22)

The fixes above were merged in PR #19. This branch changes structure, not
behaviour, with three small exceptions listed last.

| Item | Status | What changed |
|---|---|---|
| B4 | fixed | One capture helper. The signed helper has Screen Recording; the old helper, the tap-fix shim and the second-helper fallback are removed. The helper lookup no longer depends on the marker file. |
| D3 | partly | Recording and finishing a session moved from `cli.py` (1,648 lines to 1,352) into `meeting_notes/pipeline.py`: `record_session(request, hooks)` raises `SessionError` and never calls `sys.exit`. `reprocess` is still in `cli.py`. |
| Dead code | fixed | `summarizer_local.py`, the shim source, `list_audio_devices`, `watcher.pid`, `.env.example` removed. Whisper vocabulary and the default Claude model each have one definition. |
| E11 | fixed | `meeting-notes extension` with no subcommand no longer crashes. |
| D5 (part) | fixed | A watcher session no longer replaces the clipboard with its notes. |
| C10 (part) | fixed | A slow call-detection probe is cached from when it finished. |

Next: phases 2 and 3 are specified in
`docs/plans/2026-12-22-multi-user-design.md`.

To install: `scripts/install_macos.sh` (rebuilds and re-signs the helper),
then `meeting-notes selftest --capture`, then reload the extension in
`chrome://extensions` (version 1.6.1).

---

## 1. What is working (measured)

| Area | Evidence |
|---|---|
| End-to-end pipeline | 108 of 108 sessions `state: done`, `delivered: true`. No delivery or outbox errors in the log. |
| Track sync fix (old §1.1) | Remote-track lag is -0.02 to -0.04 s in every December Meet session. Exactly one drop of queued audio per session, before the first frame. |
| Meet timeline alignment (old §1.2) | Timeline lag 0.9 to 1.25 s, stable. `audio_start_epoch` is written on macOS. |
| Transcription on the Mac GPU | CTranslate2 4.9.0 supports `mps` here; config uses it. |
| Web pages cannot reach the local listeners | Origin and Host checks block cross-site posts and DNS rebinding. |
| Secrets | No secrets in git history (all branches scanned). No token or URL in the logs. |
| Deployed copy | Installed package and extension are byte-identical to `main`. |
| Pure logic and tests | Debouncer, restart decision, title parsers, delivery chunking and atomic writes are small and tested with real logic. |

---

## 2. Fix before building new features

Order within a package is the suggested order of work.

### Package A: watcher reliability

| # | Finding | Evidence | Fix |
|---|---|---|---|
| A1 | **Waking the Mac kills a healthy watcher.** On wake or unlock, the supervisor measures the heartbeat age by wall clock before the watcher has run again. Over 180 s old means SIGKILL (`watch_guard.py:472`, `launchd_agent.py:310`). | Verified. 93 kills in 33 days, 2 of them during a recording. | After wake, wait one heartbeat interval before judging. |
| A2 | **The killed watcher stays a zombie and counts as alive**, because the supervisor starts it and never waits on it (`watch_guard.py:964`, `session.py:364`). The restart is then delayed 30 s or more. | Verified. 71 "hang-kill failed; still alive" errors: 71 of the log's 73 errors. A test asserts this behaviour as intended. | The supervisor keeps the child handle and waits on it. Fix with A1. |
| A3 | **A recorder left running after a watcher restart is never stopped or adopted.** The new watcher sees `active.json`, suppresses the call, and nobody writes the stop file when the call ends (`watcher.py:499-511`, `561-563`). The recorder keeps recording the room and blocks later calls. | Verified in code. Consistent with the 2026-11-17 incident. | On start, adopt a live watch-mode recorder from `active.json`. |
| A4 | **A recording that fails to start or dies mid-call is not retried** (`watcher.py:537-541`, `657-663`). Nothing watches the capture helper after its first 0.6 s (`recorder_mac.py:175`), so the recorder can sit through a whole meeting writing nothing. | Verified in code. | Poll the helper; restart it while the call is still on; compare audio length with wall-clock time at stop. |
| A5 | **Stale `active.json` or `stop-request.json` can block or stop recordings** when a process ID is reused (`session.py:424`, `336`). In the stop path, the status update runs before the stop request, so a failed update skips the stop (`watcher.py:240-241`). | Verified in code; frequency unknown. | Store the process start time next to the pid. Delete the global stop request (the per-folder stop file is enough). Swap the two lines. |
| A6 | **Watcher deaths leave no trace.** Its stderr goes to `/dev/null` and there is no SIGTERM handler (`watch_guard.py:952-954`). | Verified. About 37 deaths with no log line. Cause unknown. | Send stderr to a log file; log the exit signal. |
| A7 | **Call-detection probes that time out are never killed** (`responsible_spawn.py:254-255`). | Verified. 88 timeouts on 28 days. | Kill and reap the child on timeout. |
| A8 | **No per-session job state.** A folder that fails every time is retried on every watcher start, forever (one was queued 23 times). A failure in between waits for the next restart. With no webhook configured, every finished session is re-queued on every start (`session_finish.py:496-504`). | Verified. | One record per session: stage, attempts, next retry, last error. The library UI needs this too. |

### Package B: capture

| # | Finding | Evidence | Fix |
|---|---|---|---|
| B1 | **The microphone is the only clock.** If the mic stops delivering (default input changes: AirPods connect, headset unplugged), nothing is written to any track and nothing is logged (`MeetingAudioCapture.swift:870-874`). There are no device-change listeners. | Verified in code. Trigger not observed since 2026-11-26; needs a 10-minute hardware test. | Listen for device changes and restart the source. Pace by time, not by one source. |
| B2 | **Stop never kills a helper that does not exit** (`recorder_mac.py:241`). Transcription can start while the helper still holds the files. | Verified in code. | Kill after the timeout. |
| B3 | **WAV headers are written only on clean exit, and write errors are ignored** (`MeetingAudioCapture.swift:138-147`). A crash or full disk leaves a file that claims no audio or the wrong length. | Verified in code. | Rewrite the header every few seconds; repair on read. |
| B4 | **Two helpers are still in use.** Recording uses the signed helper; call detection and permission checks use the 2026-11-16 ad-hoc one, because the signed one has no Screen Recording grant. If the marker file `.signed-helper-verified.json` is lost, recording silently goes back to the old binary and the remote track is silent (`macos_capture.py:90-106`). | Verified. | Grant Screen Recording to the signed helper, then delete the legacy helper, the shim and the marker logic. The old report's "delete now" was not safe as written. |

### Package C: transcript correctness and data formats

| # | Finding | Evidence | Fix |
|---|---|---|---|
| C1 | **The "mark gaps as Unknown" fix (PR #18) has never taken effect.** The extension sends `tiles_visible: false`, but `coerce_event` drops that field before the sample is stored (`speakers.py:392-402`), so the check at `speakers.py:536` never fires. Speech during a presentation layout gets the next speaker's name. | Verified. 0 of 144,479 stored samples carry the field. The unit test sets the field after coercion, which hides the bug. | Keep the field. Fix `_caption_intervals` (`speakers.py:604`) at the same time; it misaligns once blind samples are skipped. |
| C2 | **Speech with no highlighted tile takes a neighbour's name, at any length** (`speakers.py:1127-1128`). The documented behaviour is the label "Remote". | Verified. 178,896 named remote words against 7 "Remote" words across 50 Meet sessions, while 18% of samples show no remote highlight. | Apply the same length limit to unattributed runs as to named ones. |
| C3 | **Echo removal deletes real speech and leaves no record.** A mic word is deleted when Meet does not highlight you and a remote word is within 0.5 s (`speakers.py:1085`). Meet highlights you in only 1.5% of samples, so the guard almost never protects you. It runs on headphones too, when there is no echo. The text-match rule also deletes genuine repeats (`speakers.py:992-1018`). Only a count is kept: 2,000 to 9,000 words per call. | Verified in code and reproduced on synthetic input. How much real speech is lost is unknown, because removed words are not stored. | Run it only when echo is measured (`remote_track_correlation`) and your own tile is identified. Write removed words to a side file. |
| C4 | **A track with little speech is skipped entirely.** The check is the RMS of the whole file (`speakers.py:72`, `1453`). 30 s of speech in a 30-minute track falls under the threshold. No warning. | Verified by arithmetic; likely at low mic gain. | Use the loudest window, not the whole file. Record skipped tracks in `transcript.json`. |
| C5 | **Raw inputs are not stored, so naming fixes cannot be re-applied.** `speakers.jsonl` holds the coerced sample, not what the extension sent. Whisper's per-word output is not saved. "Verified transcript" means non-empty (`session_finish.py:46-63`), and the code default deletes audio after that. This Mac keeps audio (13 GB so far), which is the only reason old calls can be reprocessed. | Verified. | Save the raw extension payload and per-track words. Naming becomes a function that can be re-run. A transcript-length check already exists on the unmerged branch `pc-uncommitted-session-finish`. |
| C6 | **No health signal and no versions.** If Meet changes its page, transcripts still look normal. `transcript.json`, `status.json` and `speakers.jsonl` have no schema version; the extension payload has no version, meeting code or tab ID. `speaker_source` has seven values on disk. | Verified. | Add to `alignment`: sample count, share of remote speech with one highlight, share named by each rule. Add `schema_version` to all three files and a version to each sample. |

### Package D: foundations

| # | Finding | Evidence | Fix |
|---|---|---|---|
| D1 | **Config has no validation.** A typo in a key is ignored (a misspelt `webhook_url` turns delivery off silently). A wrong type raises an uncaught `ValueError` and the watcher dies at every start (`config.py:273-278`). `whisper_model = "large-v3"` in config makes every watcher recording exit at argument parsing (`cli.py:1144`). The hand-written TOML parser flattens sections and corrupts `\\n` in Windows paths; on Python 3.11+ the same file parses differently. | Verified, reproduced. | One schema with types, ranges and unknown-key warnings. Move to Python 3.12 and `tomllib`. Add keys for the model and the output folder. |
| D2 | **No CI, and `main` is unprotected.** pytest is not installed in any environment on this Mac. The extension DOM tests are always skipped. No test covers the full chain from extension payload to transcript, nor the watcher's process handling, where the production failures are. Tests can still act on the real `~/.meeting-notes` through `cli.CONTROL_DIR`, which is bound at import (`cli.py:44-45`). | Verified. | GitHub Actions: pytest on macOS and Windows, the DOM tests with jsdom, `swiftc -typecheck`. Protect `main`. Point the control folder at a temp dir in `conftest.py`. |
| D3 | **The pipeline lives in `cli.py` and has two variants.** `reprocess` is a separate inline path: it never re-delivers, so the webhook receiver and the Drive copy keep the old text after names are fixed (`cli.py:548-680`). Model and language are resolved three different ways. "Delivered" is one boolean for all destinations. Other processes find the watcher by matching the text `meeting_notes.cli`, so splitting the file breaks the installer's idle check. | Verified. | An importable pipeline that raises errors and takes a logger; `reprocess` as a mode of `finish_folder`; delivery state per destination. |
| D4 | **Delivery and privacy defects.** Manual sessions are copied to the Drive archive while the CLI prints "local only" (`session_finish.py:410`). A redirect on the webhook counts as delivered and forwards the token (`deliver.py:334-345`, mechanism verified, impact likely). The first webhook post never contains the archive path, because delivery runs before archive. | Verified. | Archive only watch sessions or by explicit setting. Refuse redirects, require https. Archive first. |
| D5 | **The notes step has never run in real use.** All 108 sessions are transcript-only; no `notes.md` exists. It would fail from the watcher: `claude` is at `~/.local/bin`, which is not on the LaunchAgent PATH (`launchd_agent.py:39-42`). `claude -p` is called with the user's full Claude Code environment and no restrictions, on untrusted speech (`summarizer.py:122-129`). Any text it prints is saved as notes and reused forever. The model ID `claude-opus-4-7` is hardcoded twice and has no config key. A watcher session with notes on would overwrite the clipboard (`cli.py:536`). | Verified in code. | A provider interface with an explicit binary path, a restricted call, real failure detection and a configurable model. Needed before the library UI, which shows only notes. |
| D6 | **Nothing records what is installed.** `installed-from.json` is written by no code and names the wrong commit. The version is always `0.1.0`; there is no `--version`. Deploying is a force-reinstall from whatever is in the working tree. `scripts/install_macos.sh` is not executable in git, so the documented install command fails on a fresh clone. Only `faster-whisper` is declared as a macOS dependency; nothing is pinned. | Verified. | The installer writes the commit and helper hash; `selftest` compares them. Fix the file mode. Declare and pin dependencies. |

---

## 3. What each planned feature needs

| Feature | Current state | Needs first |
|---|---|---|
| Library UI (1a built in July, 1b not started) | `app.py` cannot start: PySide6 is not installed. It lists only `notes.md`, which no session has. Titles come from the folder slug; `status.json` is ignored. | A8, C6, D3, D5. Decide that `status.json` is the session record (the plan's `meta.json` is outdated). |
| Auto-detect improvements | Tier B (spontaneous Meet and Slack) is built and differs from the July PRD: it records without a prompt. | Package A. Also: presence keeps one slot for all Meet tabs (`meet_presence.py:119`); back-to-back calls bleed 25 s into each other and each call loses its first 12 s (`meet_detect.py:546-561`). |
| Slack huddle names | Not started. Huddles are `self_name` vs `Them`. The options in the old report (§4: macOS Accessibility recommended) still stand. | B1, B4 (the Accessibility grant belongs on the one signed helper), C5, C6. The timeline format is Meet-specific today; it needs a source-neutral record. |
| Google account integration | Not started. The earlier calendar code was removed. | D1 (settings and a secret store), Python 3.12, D6. The installer picks the first Google Drive account alphabetically (`install_macos.sh:179-182`). |
| New call sources (Zoom, Teams) | A registry exists, but Meet and Slack are special-cased in the watcher, config and status. | Package A. A desktop-app detector is about a day of work after that. |

---

## 4. Fix soon, not blocking

| # | Finding | Evidence |
|---|---|---|
| E1 | **Local listeners accept any Chrome extension and any local process.** The old report marked this done; it is partly done. The Origin check accepts every `chrome-extension://` origin and requests with no Origin; Content-Type is not checked (`local_http.py:14-20`). Such a caller can start a recording or inject speaker samples. Fix: a per-install token baked into the extension copy, as the port already is. | Verified |
| E2 | **Extension self-detection is dead on current Meet.** `self` is set in 3.7% of samples. Python compensates by matching `self_name` and `self_aliases` exactly; if the Meet name is not in that list, the user is treated as a remote participant and C3 deletes their speech. | Verified |
| E3 | **Names with `.`, `!`, `?` or more than five words are rejected** ("Dr. X", "X Jr.") (`speakers.py:155-158`). | Verified |
| E4 | **The tap is restarted at most three times per call, and only when its device dies.** A tap that goes silent is not noticed on macOS; Windows has a watchdog for this. One December session (2026-12-07) came out mic-only. | Verified in code |
| E5 | **Windows: the remote track can run up to 1 s late** (`recorder_windows.py:71`, `439-441`), and `audio_start_epoch` is never written. Windows has no watchdog, so a dead watcher stays dead. | Verified in code |
| E6 | **The installer breaks the helper's signature seal** by writing a file into the app bundle after signing (`install_macos.sh:142-143`). `codesign --verify --strict` fails on the installed helper. Permissions work today. | Verified |
| E7 | **Old config backups are world-readable and hold the webhook token**: `config.toml.bak`, `config.toml.bak-20261125-190110`, `backups/config.toml.pre-install-20261125`. Seven backups exist; none is pruned. The token is plaintext in `config.toml`. | Verified |
| E8 | **Network calls run on the watcher's main loop** (`watcher.py:396`). A hanging webhook stalls detection for minutes. Not observed. | Likely |
| E9 | **Docs do not match the code.** RUNBOOK still describes a 15 s silence fallback to ScreenCaptureKit that does not exist (the old report said this was fixed). README: ffmpeg "required", a macOS hotkey that needs an uninstalled package, a `.venv` install flow, "Autostart: Windows only". `.env.example` asks for an API key nothing reads. | Verified |
| E10 | **Production code has `except TypeError` fallbacks written for test doubles** (`cli.py:209-212`, `session_finish.py:371-374`). A real `TypeError` in the recorder silently drops the separate tracks. | Verified |
| E11 | **`meeting-notes extension` with no subcommand crashes** after copying the files (`cli.py:1347`, `1031`). | Verified |
| E12 | **The ScreenCaptureKit path probably records nothing** (single-buffer list for non-interleaved stereo, `MeetingAudioCapture.swift:401-417`). It is denied on this Mac. Test it or delete it. | Likely |

## 5. Cleanup

* **Dead code:** `summarizer_local.py`; `native/macos/shim/tapfix.m` and
  `_TapfixEnv`; `list_audio_devices`; `sum_aligned`; `watcher.pid`;
  `SessionSpec.meet_participants` (set, never passed on).
* **Duplicates:** folder-name parsing (three copies), audio deletion (two),
  default model and language constants (four places).
* **Public repo:** company vocabulary is hardcoded in `config.py:61-65` and
  `transcriber.py:52`; a real-looking participant name is in
  `tests/meet_dom_check.js:224-229`. No secrets.
* **Logging:** 146 `print` calls in `cli.py`; three processes share one
  rotating log file; `launchd.err.log` is not rotated.
* **Leftovers on disk:** `~/.meeting-notes/voices`, `models`, `scratch`, the
  legacy helper app, and `sherpa_onnx` in the venv.
* **Audio retention:** 13 GB in 33 days with `keep_audio = true` and no
  pruning. Needs a retention setting once C5 is done.
* **Branches:** about 20 merged branches remain. One is unmerged and worth
  keeping: `pc-uncommitted-session-finish` (transcript-length check, see C5).
* **Old plans:** `docs/PRD-*` and `docs/plans/2026-07-01-*` describe the
  July design; auto-detect was built differently.

---

## 6. Status of the previous report's items

| Old item | Old status | Now |
|---|---|---|
| §1.1 track sync | fixed | Confirmed in code and data. |
| §1.2 Meet timeline stamping | fixed | Confirmed. |
| §1.3 own tile treated as remote | fixed | Works only when the Meet name is in `self_aliases` (E2). |
| §1.5 echo removal | fixed | Removes echo, and also real speech (C3). |
| "Whisper medium on MPS" | stated | Correct. |
| S1 local listeners | done | Partly (E1). Web pages are blocked; extensions and local processes are not. No Content-Type check. |
| S2 backup permissions | P1 | Open (E7). |
| S3 token in plaintext | P2 | Open (E7). |
| C1 gaps become Unknown | done (partly) | Not working in practice (C1). |
| C2 extension self-detection | P1 | Open (E2). |
| C3 obfuscated selectors | P1 | Open; no health signal exists (C6). |
| C4 Windows track lag | P1 | Open (E5). |
| C5 fallback docs | doc fixed | Not fixed; RUNBOOK and `selftest` still say it (E9). |
| M1 no CI | P1 | Open (D2). |
| M2 `cli.py` and supervision size | P1 | Open (D3, Package A). 31 broad excepts in `watcher.py` confirmed; the ones that lose recordings do log but never retry. |
| M3 delete legacy helper | P1 | Not safe yet: the legacy helper is still used for call detection (B4). |
| M4 `summarizer_local.py` | P2 | Open (section 5). |
| M5 company defaults in code | P2 | Open (section 5). |
| M6 model ID hardcoded | P2 | Open, and part of a larger problem (D5). |
| M7 README | P2 | Open (E9). |
| M8 Python 3.9 | P2 | Open, raised: it forces the unsafe config parser (D1). |
| M9 state files | P2 | Confirmed. Do not merge them into one file; remove the redundant ones and fix staleness (A5). |
| M10, M11 | P2 | Open (section 5). |

---

## 7. Not verified

* How much real speech C3 removes. Measuring it needs a kept-audio session
  re-run with removals logged.
* Whether the mic really stops on a device change on this macOS version
  (B1). Needs a test with AirPods and a USB headset.
* The cause of the roughly 37 silent watcher deaths (A6).
* Whether restarting the LaunchAgent kills an in-flight recording. In the
  log, 12 of 24 supervisor starts are followed by a watcher death.
* How the Claude CLI behaves on errors, limits or very long transcripts
  (D5).
* Anything on Windows beyond reading the code.
* Whether the 17 sessions shorter than five minutes were false detections.

## 8. How to re-check

```bash
python -m pytest -q        # 304 pass, 6 skipped (needs pytest; not in the app venv)
grep -c 'hang-kill: pid' ~/.meeting-notes/watch.log        # A1: 93 on 2026-12-18
grep -c 'hang-kill failed' ~/.meeting-notes/watch.log      # A2
grep -c 'exited 124' ~/.meeting-notes/watch.log            # A7: 88
grep -l tiles_visible ~/meeting-notes/*/speakers.jsonl     # C1: no output today
codesign --verify --strict ~/.meeting-notes/bin/MeetingAudioCapture-signed.app   # E6
```
