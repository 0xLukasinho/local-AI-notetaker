"""Naming and echo removal do not guess, and do not delete without a record.

Each test is a defect found in the December 2026 review of real sessions:
blind samples read as "nobody speaking", long unattributed stretches
named after a neighbour, speech deleted as echo on headphones, a quiet
speaker's whole track skipped, and nothing kept to check any of it.
"""

import array
import json
import os
import sys
import wave

from meeting_notes.speaker_bridge import SpeakerBridge, raw_log_path
from meeting_notes.speakers import (
    BLEED_LOG,
    REMOTE,
    TRANSCRIPT_SCHEMA_VERSION,
    UNKNOWN,
    WORDS_CACHE,
    MeetTimeline,
    align_tracks,
    coerce_event,
    load_speaker_events,
    produce_transcript,
    remove_bleed,
    self_keys,
    smooth_speakers,
    track_has_speech,
)
from tests.test_speakers import THREE, TWO, _hold, _words


# --- the extension's "no tiles" flag survives storage ------------------------


def test_tiles_visible_survives_coercion():
    event = coerce_event({"t": 1.0, "participants": ["Ada Lovelace"], "tiles_visible": False, "v": "1.4"})
    assert event["tiles_visible"] is False
    assert event["v"] == "1.4"
    assert "tiles_visible" not in coerce_event({"t": 1.0, "participants": []})


def test_blind_samples_stored_by_the_bridge_become_unknown(tmp_path):
    """The whole path: bridge -> speakers.jsonl -> loader -> names."""
    path = tmp_path / "speakers.jsonl"
    now = {"t": 1000.0}
    bridge = SpeakerBridge(str(path), port=0, clock=lambda: now["t"])
    bridge.mark_audio_start()
    people = [{"name": name} for name in THREE]
    for step in range(12):  # 0-6 s: Ada highlighted
        now["t"] = 1000.0 + step * 0.5
        bridge.record({"participants": people, "active": [{"name": "Ada Lovelace"}], "tiles_visible": True})
    for step in range(28):  # 6-20 s: someone presents, no tiles
        now["t"] = 1006.0 + step * 0.5
        bridge.record({"participants": people, "active": [], "tiles_visible": False})
    for step in range(8):  # 20-24 s: Grace highlighted
        now["t"] = 1020.0 + step * 0.5
        bridge.record({"participants": people, "active": [{"name": "Grace Hopper"}], "tiles_visible": True})

    events = load_speaker_events(str(path))
    labeled, _ = align_tracks([], [_words(12.0, "said during the presentation")], events, "Alex")

    remote = [turn for turn in labeled if turn["track"] == "others"]
    assert [turn["speaker"] for turn in remote] == [UNKNOWN]


def test_captions_stay_with_their_own_sample_when_blind_samples_are_skipped():
    events = []
    for event in _hold(0.0, 4.0, participants=THREE):
        event["tiles_visible"] = False
        events.append(event)
    events += _hold(4.0, 8.0, participants=THREE, caption_speaker="Grace Hopper")
    timeline = MeetTimeline(events, self_keys(events, "Alex"))

    assert timeline.captions
    assert timeline.captions[0][0] >= 4.0  # not shifted onto the blind stretch


def test_the_bridge_keeps_the_raw_sample_and_refuses_an_empty_one(tmp_path):
    path = tmp_path / "speakers.jsonl"
    bridge = SpeakerBridge(str(path), port=0, clock=lambda: 50.0)
    bridge.mark_audio_start()

    assert bridge.record({}) is None
    bridge.record(
        {
            "participants": [{"name": "Ada Lovelace"}],
            "tiles_visible": False,
            "some_future_field": 7,
            "captions": [{"speaker": "Ada Lovelace", "text": "private words"}],
        }
    )

    raw = [json.loads(line) for line in open(raw_log_path(str(path)), encoding="utf-8")]
    assert len(raw) == 1
    assert raw[0]["some_future_field"] == 7
    assert raw[0]["captions"] == [{"speaker": "Ada Lovelace"}]  # who spoke, not what
    assert len(open(str(path), encoding="utf-8").read().splitlines()) == 1


# --- unattributed speech is not handed to a neighbour ------------------------


def _run(name, start, count, step=0.4):
    return [
        {"start": start + i * step, "end": start + i * step + 0.3, "text": "w", "speaker": name}
        for i in range(count)
    ]


def test_a_long_unattributed_stretch_stays_remote():
    words = _run("Ada Lovelace", 0.0, 10) + _run(REMOTE, 4.0, 100) + _run("Grace Hopper", 44.0, 10)
    out = smooth_speakers(words)
    assert sum(1 for word in out if word["speaker"] == REMOTE) == 100


def test_a_long_unattributed_stretch_between_the_same_person_stays_remote():
    words = _run("Ada Lovelace", 0.0, 10) + _run(REMOTE, 4.0, 50) + _run("Ada Lovelace", 24.0, 10)
    out = smooth_speakers(words)
    assert sum(1 for word in out if word["speaker"] == REMOTE) == 50


def test_a_short_dropout_inside_one_persons_turn_is_still_filled():
    words = _run("Ada Lovelace", 0.0, 10) + _run(REMOTE, 4.0, 6) + _run("Ada Lovelace", 6.4, 10)
    out = smooth_speakers(words)
    assert all(word["speaker"] == "Ada Lovelace" for word in out)


def test_a_couple_of_unattributed_words_next_to_one_speaker_are_still_filled():
    words = _run("Ada Lovelace", 0.0, 10) + _run(REMOTE, 4.0, 3) + _run("Grace Hopper", 5.2, 10)
    out = smooth_speakers(words)
    assert not any(word["speaker"] == REMOTE for word in out)


def test_naming_reports_which_rule_named_each_word():
    events = _hold(0.0, 6.0, participants=THREE, active=["Ada Lovelace"])
    report = {}
    align_tracks([], [_words(1.0, "three words here")], events, "Alex", report=report)
    assert report["remote_words"] == 3
    assert report["remote_words_by_rule"] == {"highlight": 3}


# --- echo removal ------------------------------------------------------------


def _ada_talking():
    events = _hold(0.0, 6.0, participants=TWO, active=["Ada Lovelace"])
    return MeetTimeline(events, self_keys(events, "Lukas", ["Lukas Müller"]))


def test_nothing_is_removed_when_no_echo_was_measured_between_the_tracks():
    """Headphones. A reply that repeats the other person is real speech."""
    remote = _words(1.0, "we should ship it on friday")
    reply = _words(1.6, "ship it on friday yes")
    interjection = _words(3.0, "yeah exactly")
    kept, removed = remove_bleed([reply, interjection], remote["words"], _ada_talking(), evidence=False)
    assert removed == 0
    assert [word["text"] for word in kept] == "ship it on friday yes yeah exactly".split()


def test_unmeasured_echo_removes_repeats_but_not_words_by_highlight():
    remote = _words(1.0, "the BD pipeline looks great")
    different = _words(1.05, "the beady pipe line")
    kept, removed = remove_bleed([different], remote["words"], _ada_talking(), evidence=None)
    assert removed == 0 and len(kept) == 4


def test_a_phrase_repeated_many_seconds_later_is_not_echo():
    remote = _words(0.0, "let us look at the numbers")
    later = {
        "start": 0.0,
        "end": 30.0,
        "text": "x",
        "words": [
            {"start": 25.0 + i * 0.3, "end": 25.2 + i * 0.3, "text": text}
            for i, text in enumerate("so about the numbers we saw".split())
        ],
    }
    kept, removed = remove_bleed([later], remote["words"], None, evidence=True)
    assert removed == 0 and len(kept) == 6


def test_every_removed_word_is_logged_with_its_rule():
    remote = _words(1.0, "the BD pipeline looks great")
    echo = _words(1.05, "the beady pipe line")
    repeat = _words(1.1, "the BD pipeline looks great")
    log = []
    remove_bleed([echo], remote["words"], _ada_talking(), evidence=True, removed_log=log)
    assert {entry["rule"] for entry in log} == {"remote-highlighted"}
    assert [entry["text"] for entry in log] == ["the", "beady", "pipe", "line"]
    log = []
    remove_bleed([repeat], remote["words"], None, evidence=True, removed_log=log)
    assert {entry["rule"] for entry in log} == {"repeats-remote"}


# --- quiet tracks ------------------------------------------------------------


def _track(path, loud_seconds, total_seconds, amplitude=700):
    rate = 16000
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        loud = array.array("h", [amplitude, -amplitude] * (rate // 2))
        quiet = array.array("h", [0] * rate)
        if sys.byteorder != "little":
            loud.byteswap()
        for second in range(total_seconds):
            handle.writeframes((loud if second < loud_seconds else quiet).tobytes())


def test_half_a_minute_of_speech_in_a_long_quiet_track_is_not_skipped(tmp_path):
    path = tmp_path / "audio-self.wav"
    _track(path, loud_seconds=30, total_seconds=1800)
    assert track_has_speech(str(path)) is True


def test_a_track_that_is_quiet_throughout_is_still_skipped(tmp_path):
    path = tmp_path / "audio-self.wav"
    _track(path, loud_seconds=0, total_seconds=60)
    assert track_has_speech(str(path)) is False


# --- what is kept on disk ----------------------------------------------------


def _session(tmp_path):
    _track(tmp_path / "audio-self.wav", 5, 5)
    _track(tmp_path / "audio-others.wav", 5, 5)
    (tmp_path / "audio.wav").write_bytes(b"RIFF")
    (tmp_path / "status.json").write_text("{}")
    return str(tmp_path)


def _fake_whisper(calls):
    def transcribe_paths(paths):
        calls.append(list(paths))
        out = []
        for path in paths:
            text = "hello from me" if path.endswith("audio-self.wav") else "hello from them"
            out.append([_words(1.0, text)])
        return out

    return transcribe_paths


def test_whisper_words_are_cached_and_reused_only_on_request(tmp_path):
    folder = _session(tmp_path)
    calls = []

    produce_transcript(folder, "Lukas", True, None, _fake_whisper(calls))
    assert len(calls) == 1
    cache = json.load(open(os.path.join(folder, WORDS_CACHE)))
    assert sorted(cache["tracks"]) == ["others", "self"]

    produce_transcript(folder, "Lukas", True, None, _fake_whisper(calls))
    assert len(calls) == 2  # a normal run always listens again

    text, document = produce_transcript(folder, "Lukas", True, None, _fake_whisper(calls), reuse_words=True)
    assert len(calls) == 2  # names only: no Whisper
    assert "hello from them" in text
    assert document["schema_version"] == TRANSCRIPT_SCHEMA_VERSION


def test_cached_words_are_not_reused_after_the_audio_changed(tmp_path):
    folder = _session(tmp_path)
    calls = []
    produce_transcript(folder, "Lukas", True, None, _fake_whisper(calls))
    _track(tmp_path / "audio-self.wav", 8, 8)
    os.utime(str(tmp_path / "audio-self.wav"), (1, 1))

    produce_transcript(folder, "Lukas", True, None, _fake_whisper(calls), reuse_words=True)

    assert len(calls) == 2


def test_the_transcript_says_what_was_measured(tmp_path):
    folder = _session(tmp_path)
    _text, document = produce_transcript(folder, "Lukas", True, None, _fake_whisper([]))
    alignment = document["alignment"]
    assert "echo_measured" in alignment
    assert alignment["remote_words"] == 3
    assert alignment["bleed_words_removed"] == 0
    assert not os.path.exists(os.path.join(folder, BLEED_LOG))


def test_a_track_skipped_as_silent_is_named_in_the_transcript(tmp_path):
    _track(tmp_path / "audio-self.wav", 0, 5)  # recorded, but silent
    _track(tmp_path / "audio-others.wav", 5, 5)
    (tmp_path / "audio.wav").write_bytes(b"RIFF")
    (tmp_path / "status.json").write_text("{}")

    _text, document = produce_transcript(str(tmp_path), "Lukas", True, None, _fake_whisper([]))

    assert document["alignment"]["tracks_skipped_as_silent"] == ["audio-self.wav"]


# --- names -------------------------------------------------------------------


def test_names_with_titles_and_initials_are_kept_and_sentences_are_not():
    from meeting_notes.speakers import plausible_display_name

    for name in ("Dr. Ada Lovelace", "J.R. Hopper", "Grace Hopper Jr.", "Ada B. Lovelace"):
        assert plausible_display_name(name) == name
    assert plausible_display_name("Others might still see your full video.") == ""
    assert plausible_display_name("Is this thing on?") == ""
    assert plausible_display_name("one two three four five six seven") == ""


def test_unmeasured_echo_passed_explicitly_is_not_upgraded_to_measured():
    """`None` from the caller means "repeats only", also when Meet samples exist."""
    events = _hold(0.0, 6.0, participants=TWO, active=["Ada Lovelace"])
    remote = _words(1.0, "the BD pipeline looks great")
    mine = _words(1.05, "the beady pipe line")

    _turns, removed = align_tracks([mine], [remote], events, "Lukas", ["Lukas Müller"], bleed_evidence=None)
    assert removed == 0
    _turns, removed = align_tracks([mine], [remote], events, "Lukas", ["Lukas Müller"])
    assert removed == 4  # left out: the earlier behaviour
