# Multi-user design: one set of notes per call

Date: 2026-12-22. Status: agreed in outline, not built.
Phase 1 (clean-up) comes first; this document specifies phases 2 and 3.

## Goal

Several teammates run the app. When more than one of them records the same
call, the notes pipeline must run **once**, on the **best** recording.

Notion is the source of truth. The notes pipeline (an external agent
triggered by a webhook, "the notes agent" below) turns a transcript into
notes and files them in Notion. That side is not changed by this design.

## What must not change

The message the notes agent receives today, built in
`meeting_notes/deliver.py` (`build_payload`, `build_delivery_bodies`):

| Field | Meaning |
|---|---|
| `folder_name` | Session folder name. The agent can use it to recognise a re-send. |
| `folder_path` | Absolute path on the recorder's Mac. To be dropped for team use (it contains a username). |
| `meet_code`, `window_title`, `meeting_name`, `source` | Which call. `source` is `google-meet` or `slack-huddle`. |
| `joined_at`, `left_at`, `duration_seconds` | When. |
| `whisper_model`, `language` | How it was transcribed. |
| `transcript` | The text, with `[mm:ss] Name: line`. |
| `self_name`, `participants`, `speakers`, `speaker_source`, `warning` | Who spoke. |
| `chunk_index`, `chunk_count`, `transcript_sha256`, `transcript_chars` | Long transcripts arrive in pieces of about 6 KB. |

New fields may be added. None of the above may be renamed or removed
without checking the notes agent first. Open item: read the agent's
instructions and record here which fields it actually uses.

## Parts

```
teammate's Mac                      Cloudflare Worker                notes agent
--------------                      -----------------                -----------
app  -- check-in (recording X) -->  meetings table
app  -- check-out + scorecard -->   picks the best copy
app  <-- "send yours" / "not needed"
app  -- transcript ------------->   forwards once  ---------------->  webhook
```

* **The app** on each Mac: records, transcribes, scores its own copy.
* **The service**: a Cloudflare Worker with one database table, in the
  company Cloudflare account. It decides which copy is used and is the only
  place that holds the notes agent's address and token.
* **The notes agent**: unchanged.

## Meeting identity

Two recordings are the same call when:

* **Google Meet:** same `meet_code`, and their time ranges overlap. The code
  alone is not enough: recurring meetings reuse it every week.
* **Slack huddle:** no code exists, and each person's window title is
  different. First version: overlapping time ranges, and each recorder
  appears in the other's huddle name or participant list. To be checked
  against real huddles before it is trusted. Until then a huddle is treated
  as its own meeting (duplicates possible).

## Protocol

1. **Check-in.** When recording starts, the app sends
   `{meeting key, recorder, started_at, app version}`. No audio, no text.
2. **Check-out.** When recording stops, the app sends `{stopped_at}`. The
   service now knows how many copies to expect. The latest `stopped_at`
   among all recorders is the **reference end** of the call.
3. **Scorecard.** After transcription the app sends the scorecard below.
4. **Decision.**
   * **Fast path:** a copy that passes every check is chosen at once.
   * **Otherwise:** the service waits until every checked-in recorder has
     sent a scorecard, or 30 minutes after the reference end, and chooses
     the highest score.
   * **Nothing passes:** the highest score is still chosen, and the message
     to the notes agent carries `quality: "low"` and the failed checks.
     Nothing is dropped.
5. **Delivery.** The chosen app sends its transcript to the service, which
   forwards it to the notes agent once. The others mark their session
   `delivered_by: <recorder>` and keep their transcript locally.
6. **Failure.** If the chosen app does not deliver within 15 minutes, the
   next best copy is asked. If the service cannot be reached at all, the
   app keeps the transcript in its outbox and retries; it does not send
   around the service.

A call recorded by one person skips the waiting: one check-in, one
scorecard, chosen at once.

## Scorecard

| Field | Source | Check |
|---|---|---|
| `started_at`, `stopped_at` | recorder | Covers the call: `stopped_at` within 60 s of the reference end. A teammate who left early has a partial copy. |
| `audio_seconds`, `recording_wall_seconds` | `status.json` | Audio is at least 95 % of the recording time (capture did not stall). |
| `recorder_ended_early` | `status.json` | Must be false. |
| `transcript_end_seconds` | last segment in `transcript.json` | Within 60 s of `audio_seconds` (transcription did not stop early). |
| `tracks_skipped_as_silent`, `speaker_source` | `transcript.json` | Remote track present; not `mic-only`. |
| `remote_words`, `remote_words_by_rule` | `transcript.json` `alignment` | Meet calls: at most 10 % of remote words unnamed (`no-tiles` + `none`). |
| `self_tile_identified` | `alignment` | Must be true on Meet calls. |
| `meet_samples`, `meet_samples_without_tiles` | `alignment` | Informational in the first version. |

Score for ranking: covered share of the call, times captured-audio share,
times named share of remote words. Thresholds are starting values; they are
to be checked against real sessions before phase 2 ships.

### Known limit: names while tabbed away

When the Meet tab is hidden, the extension reads names from Meet's
picture-in-picture window. On the one call measured (2026-12-21) that view
was live and as accurate as the tab **for one active remote speaker**. It is
unproven for several remote speakers. Until a test call settles it, the
score must not treat picture-in-picture samples on group calls as proof of
correct names. If the window turns out to show one tile only, those
stretches are to be labelled `Unknown` on group calls.

Where Meet shows no tiles at all, remote speech on a group call is `Unknown`
and never the last name seen.

## Access

* **Sign-in:** Google Workspace, company domain only. First run opens the
  browser; the app stores its token in the macOS keychain. No secret is
  typed or copied by the user.
* **Removal:** tokens are short-lived and renewed through Google.
  Deactivating a Workspace account ends that person's access within hours.
* **The notes agent's address and token** live only in the service.
* **Transcripts pass through the service** and are forwarded, not stored.
  The service logs metadata only, never transcript text.
* To verify before building: whether Cloudflare's built-in Google sign-in
  covers this, and the one-time Workspace admin setup it needs.

## Service data

One table, one row per meeting:

`meeting_key`, `source`, `started_at`, `reference_end`,
`recorders` (who checked in, when each stopped, their scorecards),
`chosen_recorder`, `chosen_at`, `delivered_at`, `quality`.

No transcript text and no participant names. Rows older than 90 days are
deleted.

## Testing alone

* A second "teammate" is simulated by replaying a recorded session under
  another identity, so two apps compete for one call.
* Slack huddle matching needs one real test huddle.
* Names while tabbed away need one test call with two remote people who
  both speak while the tab is hidden.

## Phases

1. **Clean-up** (no behaviour change): dead code removed, the recording and
   reprocessing logic moved out of `cli.py` into an importable module.
2. **Multi-user:** session scorecard, check-in/check-out, the service,
   huddle matching. Tested alone as above.
3. **Team-ready:** Google sign-in, local-listener token, Python 3.12 with
   pinned dependencies, packaged app with updates, extension through the
   Chrome Web Store, install guide. Update distribution is decided at the
   start of this phase.

## Decisions taken

| Decision | Choice |
|---|---|
| Where notes live | Notion, via the notes agent. No shared Drive folder. |
| Who decides which copy is used | A small central service. |
| Host | Cloudflare, company account. |
| Selection | First passing copy; otherwise best score; never drop. |
| Sign-in | Google Workspace. |
| Transcripts through the service | Yes. |
| Claude notes step in the app | Not used; left switched off. |

## Open

* Fields the notes agent reads (see "What must not change").
* Whether the notes agent should be told a copy is low quality, and what it
  does with that.
* Slack huddle identity rule, after real data.
* Picture-in-picture with several remote speakers, after a test call.
* Windows: not in scope; all teammates use Macs.
