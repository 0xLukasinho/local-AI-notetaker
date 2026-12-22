"""Speaker attribution from the Meet timeline. Whisper and audio are fakes."""

import array
import json
import os
import sys
import wave

import pytest

from meeting_notes.speakers import (
    REMOTE,
    THEM,
    MeetTimeline,
    align_mixed,
    align_tracks,
    caption_status,
    choose_self_label,
    coerce_event,
    detect_self_by_audio,
    estimate_alignment,
    fold_name,
    load_speaker_events,
    produce_transcript,
    record_session_roster,
    remove_bleed,
    render_transcript,
    self_keys,
    smooth_speakers,
    track_envelope,
    track_has_speech,
)


# --- helpers ----------------------------------------------------------------


def _wav(path, amplitude, n=1600):
    frames = array.array("h", [int(amplitude)] * n)
    if sys.byteorder != "little":
        frames.byteswap()
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(frames.tobytes())


def _event(t, active=None, participants=None, self_name="", self_active=False, active_ids=None, captions=None, caption_speaker=""):
    body = {
        "t": t,
        "active": active or [],
        "participants": participants or [],
        "self": self_name,
        "self_active": self_active,
    }
    if active_ids:
        body["active_ids"] = active_ids
    if captions:
        body["captions"] = captions
    if caption_speaker:
        body["caption_speaker"] = caption_speaker
    return coerce_event(body)


def _hold(start, end, step=0.5, **kwargs):
    """Samples every `step` seconds so coverage spans the whole range."""
    moment = start
    events = []
    while moment < end - 1e-9:
        events.append(_event(moment, **kwargs))
        moment += step
    return events


def _words(start, text, step=0.3):
    """A Whisper segment with evenly spaced word timestamps."""
    words = []
    moment = start
    for token in text.split():
        words.append({"start": moment, "end": moment + step * 0.9, "word": " " + token})
        moment += step
    return {"start": start, "end": moment, "text": text, "words": words}


def _lines(turns):
    return [(turn["speaker"], turn["text"]) for turn in turns]


TWO = ["Lukas Müller", "Ada Lovelace"]
THREE = ["Ada Lovelace", "Grace Hopper", "Katherine Johnson"]


# --- Meet samples -----------------------------------------------------------


def test_a_meet_toast_is_not_a_participant_and_captions_can_be_on_with_no_lines():
    event = coerce_event(
        {
            "t": 1.0,
            "self": "",
            "participants": [
                {"id": "spaces/x/devices/537", "name": "Others might still see your full video.", "self": False},
                {"id": "self", "name": "Alex Chen", "self": True},
            ],
            "captions_enabled": True,
        }
    )
    assert event["self"] == "Alex Chen"
    assert event["participants"] == ["Alex Chen"]
    assert event["named_ids"] == {}
    assert caption_status([event]) == "on"
    for leaked in ("Reframe", "Font size", "Others might still see your full video."):
        leaked_event = coerce_event({"t": 2.0, "participants": [{"id": "tile", "name": leaked, "self": False}]})
        assert leaked_event["participants"] == []


def test_captions_round_trip_and_drop_garbage():
    event = coerce_event(
        {
            "t": 1.5,
            "captions": [
                "nope",
                {"speaker": "Ada Lovelace", "text": "ship it"},
                {"text": "missing speaker"},
                {"speaker": "Grace Hopper", "text": "   "},
            ],
        }
    )
    assert event["captions"] == [{"speaker": "Ada Lovelace", "text": "ship it"}]
    assert event["caption_speaker"] == "Ada Lovelace"


def test_names_compare_without_case_or_accents():
    assert fold_name("Lukas Müller") == fold_name("lukas  MULLER")
    keys = self_keys([], "Lukas", ["Lukas Mueller", "Lukas Muller"])
    assert fold_name("Lukas Müller") in keys


def test_silence_and_speech_tracks(tmp_path):
    silent = tmp_path / "silent.wav"
    loud = tmp_path / "loud.wav"
    _wav(silent, 0)
    _wav(loud, 8000)
    assert track_has_speech(silent) is False
    assert track_has_speech(loud) is True
    assert track_has_speech(tmp_path / "missing.wav") is True


# --- naming -----------------------------------------------------------------


def test_microphone_is_self_and_loopback_without_names_is_them():
    labeled, removed = align_tracks(
        [{"start": 0.2, "end": 1.4, "text": "I can take the notes"}],
        [{"start": 2.0, "end": 3.2, "text": "Thanks, that works"}],
        events=[],
        self_label="Alex",
    )
    assert removed == 0
    assert _lines(labeled) == [("Alex", "I can take the notes"), (THEM, "Thanks, that works")]
    assert render_transcript(labeled) == "[00:00] Alex: I can take the notes\n[00:02] Them: Thanks, that works"


def test_your_own_meet_tile_never_names_a_remote_line():
    # The 2026-11-27 regression: Meet did not flag the local tile as self, so
    # "Lukas Müller" was treated as a second remote person and remote
    # words were split between that tile and Ada. self_aliases fixes it.
    events = _hold(0.0, 6.0, participants=TWO, active=["Lukas Müller"])
    labeled, _ = align_tracks(
        [],
        [_words(1.0, "we were working and going to that event")],
        events,
        "Lukas",
        self_aliases=["Lukas Muller"],
    )
    assert _lines(labeled) == [("Ada Lovelace", "we were working and going to that event")]


def test_two_person_call_names_every_remote_word_without_a_highlight():
    events = _hold(0.0, 10.0, participants=["Ada Lovelace"], self_name="Lukas Müller")
    labeled, _ = align_tracks([], [_words(1.0, "no highlight at all here"), _words(6.0, "still him")], events, "Lukas")
    assert {turn["speaker"] for turn in labeled} == {"Ada Lovelace"}


def test_remote_words_follow_the_speaking_highlight_across_a_segment():
    events = _hold(0.0, 2.0, participants=THREE, active=["Ada Lovelace"]) + _hold(
        2.0, 4.0, participants=THREE, active=["Grace Hopper"]
    )
    segment = _words(0.1, "one two three four five six seven eight nine ten eleven twelve", step=0.3)
    labeled, _ = align_tracks([], [segment], events, "Alex")
    assert [turn["speaker"] for turn in labeled] == ["Ada Lovelace", "Grace Hopper"]
    assert labeled[0]["text"].startswith("one two")
    assert labeled[1]["text"].endswith("twelve")


def test_captions_win_over_the_highlight():
    events = _hold(
        0.0,
        3.0,
        participants=THREE,
        active=["Grace Hopper"],
        caption_speaker="Ada Lovelace",
        captions=[{"speaker": "Ada Lovelace", "text": "ship it on friday"}],
    )
    labeled, _ = align_tracks([], [_words(0.5, "ship it on friday")], events, "Alex")
    assert _lines(labeled) == [("Ada Lovelace", "ship it on friday")]


def test_several_people_and_no_highlight_is_remote_not_a_guess():
    events = _hold(0.0, 3.0, participants=THREE) + _hold(20.0, 21.0, participants=THREE, active=["Ada Lovelace"])
    labeled, _ = align_tracks([], [_words(0.5, "who said this")], events, "Alex")
    assert _lines(labeled) == [(REMOTE, "who said this")]


def test_two_people_highlighted_at_once_is_not_a_combined_label():
    events = _hold(0.0, 3.0, participants=THREE, active=["Ada Lovelace", "Grace Hopper"])
    labeled, _ = align_tracks([], [_words(0.5, "talking over each other")], events, "Alex")
    assert labeled[0]["speaker"] == REMOTE
    assert " / " not in labeled[0]["speaker"]


def test_a_gap_in_the_highlight_takes_the_nearest_speaker():
    events = (
        _hold(0.0, 1.0, participants=THREE, active=["Ada Lovelace"])
        + _hold(1.0, 2.0, participants=THREE)
        + _hold(2.0, 3.0, participants=THREE, active=["Ada Lovelace"])
    )
    labeled, _ = align_tracks([], [_words(0.1, "one two three four five six seven eight nine")], events, "Alex")
    assert _lines(labeled) == [("Ada Lovelace", "one two three four five six seven eight nine")]


def test_flicker_of_one_word_is_smoothed_into_the_turn():
    words = [{"start": i * 0.3, "end": i * 0.3 + 0.25, "text": f"w{i}", "speaker": "Ada Lovelace"} for i in range(9)]
    words[4]["speaker"] = "Grace Hopper"
    smoothed = smooth_speakers(words)
    assert {word["speaker"] for word in smoothed} == {"Ada Lovelace"}


def test_anonymous_ids_become_speaker_letters():
    events = _hold(0.0, 2.0, active_ids=["dev/1"], participants=THREE) + _hold(
        2.0, 4.0, active_ids=["dev/2"], participants=THREE
    )
    labeled, _ = align_tracks([], [_words(0.2, "first person here"), _words(2.2, "second person here")], events, "Alex")
    assert [turn["speaker"] for turn in labeled] == ["Speaker A", "Speaker B"]


# --- bleed ------------------------------------------------------------------


def test_microphone_bleed_of_a_remote_sentence_is_removed():
    remote = _words(1.0, "we flagged that we needed access to the bank account")
    echo = _words(1.05, "we flagged that we needed access to the bank account")
    labeled, removed = align_tracks([echo], [remote], _hold(0.0, 5.0, participants=["Ada Lovelace"]), "Lukas")
    assert removed == len(echo["words"])
    assert _lines(labeled) == [("Ada Lovelace", "we flagged that we needed access to the bank account")]


def test_bleed_inside_a_longer_microphone_line_keeps_what_you_said():
    remote = _words(1.0, "market makers said to be done during the week")
    mine = _words(0.0, "yeah totally agree")
    mine["words"] += _words(1.02, "market makers said to be done during the week")["words"]
    mine["text"] += " market makers said to be done during the week"
    kept, removed = remove_bleed([mine], remote["words"])
    assert [word["text"] for word in kept] == ["yeah", "totally", "agree"]
    assert removed == 9


def test_a_short_reply_that_shares_words_is_kept():
    remote = _words(1.0, "can you send the deck tonight")
    reply = _words(3.0, "yes the deck")
    kept, removed = remove_bleed([reply], remote["words"])
    assert removed == 0
    assert [word["text"] for word in kept] == ["yes", "the", "deck"]


def test_real_overlap_keeps_both_lines():
    # Meet highlights both of you while you talk over each other.
    events = _hold(0.0, 2.0, active=["Ada Lovelace"], self_name="Alex", self_active=True)
    labeled, removed = align_tracks(
        [{"start": 0.0, "end": 1.5, "text": "I agree with that"}],
        [{"start": 0.1, "end": 1.6, "text": "We should ship Friday"}],
        events,
        "Alex",
    )
    assert removed == 0
    assert set(_lines(labeled)) == {("Alex", "I agree with that"), ("Ada Lovelace", "We should ship Friday")}


# --- alignment --------------------------------------------------------------


RATE = 16000


def _speech(spans, seconds, seed):
    """Noise bursts with syllable-like (4-8 Hz) loudness changes."""
    import numpy

    rng = numpy.random.default_rng(seed)
    audio = numpy.zeros(int(seconds * RATE))
    for start, end in spans:
        lo, hi = int(start * RATE), min(int(end * RATE), audio.size)
        if hi <= lo:
            continue
        syllables = numpy.repeat(rng.uniform(0.1, 1.0, (hi - lo) // 2000 + 1), 2000)[: hi - lo]
        audio[lo:hi] = rng.normal(0, 6000, hi - lo) * syllables
    return audio


def _write(path, audio, seed):
    import numpy

    noise = numpy.random.default_rng(seed).normal(0, 30, audio.size)
    pcm = numpy.clip(audio + noise, -32767, 32767).astype("<i2")
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(pcm.tobytes())


def _delay(audio, seconds):
    import numpy

    shift = int(round(seconds * RATE))
    if shift <= 0:
        return audio
    return numpy.concatenate([numpy.zeros(shift), audio[:-shift]])


REMOTE_SPANS = [(2, 5), (9, 11), (14, 19), (25, 27), (31, 36), (41, 44), (50, 52), (56, 59)]
SELF_SPANS = [(6, 8), (12, 13.5), (20, 24), (28, 30), (37, 40), (45, 49), (53, 55)]


def _call(folder, track_lag=3.5, bleed=True, seconds=64):
    """A minute-long call: the remote track `track_lag` late; the mic hears the speakers."""
    pytest.importorskip("numpy")
    remote = _speech(REMOTE_SPANS, seconds, seed=1)
    mine = _speech(SELF_SPANS, seconds, seed=2)
    _write(folder / "audio-others.wav", _delay(remote, track_lag), seed=3)
    mic = mine + (0.3 * _delay(remote, 0.02) if bleed else 0)
    _write(folder / "audio-self.wav", mic, seed=4)


def test_alignment_measures_a_late_remote_track_and_a_late_meet_timeline(tmp_path):
    _call(tmp_path, track_lag=3.5)
    # Meet highlights trail the real audio by 2 s.
    events = []
    for start, end in REMOTE_SPANS:
        events += _hold(start + 2.0, end + 2.0, active=["Ada Lovelace"], participants=TWO)
    for start, end in SELF_SPANS:
        events += _hold(start + 2.0, end + 2.0, active=["Lukas Müller"], participants=TWO)
    events.sort(key=lambda e: e["t"])
    timeline = MeetTimeline(events, self_keys(events, "Lukas", ["Lukas Müller"]))
    track_lag, timeline_lag, details = estimate_alignment(
        str(tmp_path / "audio-self.wav"), str(tmp_path / "audio-others.wav"), timeline
    )
    assert track_lag == pytest.approx(3.5, abs=0.05)
    assert timeline_lag == pytest.approx(2.0, abs=0.2)
    assert details["remote_track_sharpness"] >= 2.0


def test_headphones_leave_no_bleed_and_no_track_correction(tmp_path):
    _call(tmp_path, track_lag=0.0, bleed=False)
    # People taking turns correlate loosely at some lag; that is not bleed.
    track_lag, _timeline_lag, _details = estimate_alignment(
        str(tmp_path / "audio-self.wav"), str(tmp_path / "audio-others.wav"), None
    )
    assert track_lag == 0.0


def test_the_local_tile_is_found_from_the_audio_when_no_name_matches(tmp_path):
    _call(tmp_path, track_lag=0.0, bleed=False)
    events = []
    for start, end in REMOTE_SPANS:
        events += _hold(start, end, active=["Ada Lovelace"], participants=TWO)
    for start, end in SELF_SPANS:
        events += _hold(start, end, active=["Lukas Müller"], participants=TWO)
    events.sort(key=lambda e: e["t"])
    timeline = MeetTimeline(events, self_keys(events, "Lukas"))
    found = detect_self_by_audio(
        timeline,
        track_envelope(str(tmp_path / "audio-self.wav")),
        track_envelope(str(tmp_path / "audio-others.wav")),
    )
    assert found == "Lukas Müller"


# --- produce_transcript -----------------------------------------------------


def _write_events(folder, events):
    with open(folder / "speakers.jsonl", "w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")
        handle.write("{not json\n")


def test_produce_corrects_timing_drops_bleed_and_names_from_meet(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    _call(folder, track_lag=3.5)
    _wav(folder / "audio.wav", 8000)
    events = []
    for start, end in REMOTE_SPANS:
        events += _hold(start, end, active=["Ada Lovelace"], participants=TWO)
    for start, end in SELF_SPANS:
        events += _hold(start, end, active=["Lukas Müller"], participants=TWO)
    events.sort(key=lambda e: e["t"])
    _write_events(folder, events)

    def many(paths):
        found = []
        for path in paths:
            if path.endswith("audio-self.wav"):
                # Real speech at 6 s, plus bleed of the remote line at 14 s.
                found.append([_words(6.0, "here is my update"), _words(14.05, "the bank account access is still blocked")])
            else:
                # The same remote line, 3.5 s late on the remote track.
                found.append([_words(14.0 + 3.5, "the bank account access is still blocked")])
        return found

    text, document = produce_transcript(
        str(folder),
        self_name="Lukas",
        enabled=True,
        transcribe_plain=lambda _p: (_ for _ in ()).throw(AssertionError("tracks exist")),
        transcribe_paths=many,
        self_aliases=["Lukas Müller"],
    )
    assert text == "[00:06] Lukas: here is my update\n[00:14] Ada Lovelace: the bank account access is still blocked"
    assert document["speaker_source"] == "meet"
    assert document["participants"] == ["Lukas", "Ada Lovelace"]
    assert document["alignment"]["remote_track_lag_seconds"] == pytest.approx(3.5, abs=0.1)
    assert document["alignment"]["bleed_words_removed"] == 7
    assert document["captions"] == "off"
    assert "speaker_map" not in document
    status = json.loads((folder / "status.json").read_text(encoding="utf-8"))
    assert status["meet_participants"] == ["Ada Lovelace"]


def test_produce_uses_the_wall_clock_when_the_helper_reported_the_audio_start(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    _wav(folder / "audio-self.wav", 8000)
    _wav(folder / "audio-others.wav", 8000)
    # The bridge started 4 s before the first audio sample.
    events = []
    for event in _hold(4.0 + 1.0, 4.0 + 3.0, active=["Ada Lovelace"], participants=THREE):
        event["wall"] = 1000.0 + event["t"]
        events.append(event)
    for event in _hold(4.0 + 3.0, 4.0 + 5.0, active=["Grace Hopper"], participants=THREE):
        event["wall"] = 1000.0 + event["t"]
        events.append(event)
    _write_events(folder, events)
    (folder / "status.json").write_text(json.dumps({"audio_start_epoch": 1004.0}), encoding="utf-8")

    def many(paths):
        return [[] if p.endswith("audio-self.wav") else [_words(1.2, "ada talks"), _words(3.2, "grace talks")] for p in paths]

    text, _document = produce_transcript(str(folder), "Alex", True, lambda _p: "", many)
    assert text == "[00:01] Ada Lovelace: ada talks\n[00:03] Grace Hopper: grace talks"


def test_a_listed_single_participant_names_a_call_without_meet_samples(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    _wav(folder / "audio-self.wav", 8000)
    _wav(folder / "audio-others.wav", 8000)
    (folder / "status.json").write_text(json.dumps({"meet_participants": ["Lukas Müller", "Siobhan"]}), encoding="utf-8")

    def many(paths):
        return [[_words(0.5, "hi")] if p.endswith("audio-self.wav") else [_words(2.0, "hello there")] for p in paths]

    text, document = produce_transcript(str(folder), "Lukas", True, lambda _p: "", many, self_aliases=["Lukas Müller"])
    assert text == "[00:00] Lukas: hi\n[00:02] Siobhan: hello there"
    assert document["speaker_source"] == "participants"


def test_mixed_audio_uses_meet_self_when_the_config_name_is_you():
    assert choose_self_label("You", [_event(0, self_name="Alex Chen")]) == "Alex Chen"
    assert choose_self_label("Alex", [_event(0, self_name="Alex Chen")]) == "Alex"
    events = _hold(0.0, 2.0, self_name="Alex Chen", self_active=True, participants=THREE) + _hold(
        2.0, 4.0, active=["Ada Lovelace"], self_name="Alex Chen", participants=THREE
    )
    labeled = align_mixed([_words(0.2, "from me"), _words(2.2, "from Ada")], events, "You")
    assert _lines(labeled) == [("Alex Chen", "from me"), ("Ada Lovelace", "from Ada")]


def test_record_session_roster_keeps_remote_people_and_captions_flag(tmp_path):
    (tmp_path / "status.json").write_text(json.dumps({"meet_participants": []}), encoding="utf-8")
    events = [
        _event(0.0, self_name="Alex", participants=["Alex"]),
        _event(5.0, self_name="Alex", participants=["Alex", "Ada Lovelace"]),
    ]
    record_session_roster(str(tmp_path), MeetTimeline(events, self_keys(events, "Alex")), "off")
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["meet_participants"] == ["Ada Lovelace"]
    assert status["captions_enabled"] is False


def test_produce_without_tracks_or_events_stays_unlabeled(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    (folder / "audio.wav").write_bytes(b"RIFFaudio")

    def many(_paths):
        raise AssertionError("no detailed transcribe without tracks or events")

    text, document = produce_transcript(str(folder), "Alex", True, lambda _p: "[00:01] hello", many)
    assert text == "[00:01] hello"
    assert document is None


def test_labels_off_keeps_the_plain_transcript(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    _wav(folder / "audio-self.wav", 8000)
    text, document = produce_transcript(str(folder), "Alex", False, lambda _p: "[00:03] untouched", lambda _p: [])
    assert text == "[00:03] untouched"
    assert document is None


def test_old_speaker_logs_still_load(tmp_path):
    path = tmp_path / "speakers.jsonl"
    path.write_text(json.dumps({"t": 1.0, "active": ["Ada Lovelace"]}) + "\n", encoding="utf-8")
    events = load_speaker_events(str(path), audio_start_epoch=500.0)  # no wall field: t kept
    assert events[0]["t"] == 1.0


def test_meet_dom_heuristic_and_captions():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = os.path.join(os.path.dirname(__file__), "meet_dom_check.js")
    result = subprocess.run([node, script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_echo_that_whisper_heard_differently_is_dropped_when_meet_says_you_were_silent():
    # Remote: "the BD pipeline looks great". The echo on the mic came out as
    # "the beady pipe line" - no 3-word match, but Meet shows only Ada.
    events = _hold(0.0, 4.0, participants=TWO, active=["Ada Lovelace"])
    timeline = MeetTimeline(events, self_keys(events, "Lukas", ["Lukas Müller"]))
    remote = _words(1.0, "the BD pipeline looks great")
    echo = _words(1.05, "the beady pipe line")
    kept, removed = remove_bleed([echo], remote["words"], timeline, evidence=True)
    assert kept == [] and removed == 4


def test_you_talking_over_someone_is_kept_when_meet_highlights_you():
    events = _hold(0.0, 4.0, participants=TWO, active=["Ada Lovelace", "Lukas Müller"])
    timeline = MeetTimeline(events, self_keys(events, "Lukas", ["Lukas Müller"]))
    remote = _words(1.0, "the BD pipeline looks great")
    mine = _words(1.2, "I do not expect that")
    kept, removed = remove_bleed([mine], remote["words"], timeline)
    assert removed == 0 and len(kept) == 5


def test_short_echo_fragments_are_dropped_where_meet_sent_no_samples():
    # Meet data stops at 10 s; the call goes on with only the participant list.
    events = _hold(0.0, 10.0, participants=TWO, active=["Ada Lovelace"])
    timeline = MeetTimeline(events, self_keys(events, "Lukas", ["Lukas Müller"]))
    timeline.gaps(50.0)
    remote = _words(20.0, "my brother has a kid and has another one on the way")
    fragment = _words(21.0, "Mamoud does")
    reply = _words(40.0, "yeah that makes sense to me")  # nobody else talking
    kept, removed = remove_bleed([fragment, reply], remote["words"], timeline, evidence=True)
    assert removed == 2
    assert [w["text"] for w in kept] == ["yeah", "that", "makes", "sense", "to", "me"]


# --- gaps in the Meet data --------------------------------------------------


def test_a_gap_in_meet_data_is_unknown_and_marked_not_the_last_name():
    # Three people. Ada is highlighted until 10 s, then the tab is switched:
    # nothing until 30 s, when Grace is highlighted.
    events = _hold(0.0, 10.0, participants=THREE, active=["Ada Lovelace"]) + _hold(
        30.0, 40.0, participants=THREE, active=["Grace Hopper"]
    )
    labeled, _ = align_tracks(
        [],
        [_words(2.0, "ada before the switch"), _words(15.0, "somebody during the gap"), _words(32.0, "grace after")],
        events,
        "Alex",
    )
    lines = [(turn["speaker"], turn["text"]) for turn in labeled]
    assert ("Ada Lovelace", "ada before the switch") in lines
    assert ("Unknown", "somebody during the gap") in lines
    assert ("Grace Hopper", "grace after") in lines
    text = render_transcript(labeled)
    # The last sample (9.5 s) still covers 1.6 s, so the gap starts at 11 s.
    assert "[00:11] --- Speaker names unavailable from 00:11 to 00:30" in text
    assert "[00:30] --- Speaker names available again ---" in text
    order = [turn["text"][:12] for turn in labeled]
    assert order.index("--- Speaker ") < order.index("somebody dur")


def test_the_extension_saying_no_tiles_is_a_gap_too():
    events = _hold(0.0, 6.0, participants=THREE, active=["Ada Lovelace"])
    for event in _hold(6.0, 20.0, participants=THREE):
        event["tiles_visible"] = False
        events.append(event)
    labeled, _ = align_tracks([], [_words(10.0, "presenting now")], events, "Alex")
    assert [turn["speaker"] for turn in labeled if turn["track"] == "others"] == ["Unknown"]


def test_a_gap_on_a_one_to_one_call_keeps_the_only_other_name_and_adds_no_marker():
    events = _hold(0.0, 5.0, participants=["Ada Lovelace"], active=["Ada Lovelace"])
    labeled, _ = align_tracks([], [_words(60.0, "still me talking")], events, "Lukas")
    assert [(t["speaker"], t["text"]) for t in labeled] == [("Ada Lovelace", "still me talking")]


def test_unknown_is_never_smoothed_into_a_neighbouring_name():
    words = [{"start": i * 0.3, "end": i * 0.3 + 0.25, "text": f"w{i}", "speaker": "Ada Lovelace"} for i in range(9)]
    words[4]["speaker"] = "Unknown"
    assert smooth_speakers(words)[4]["speaker"] == "Unknown"


def test_gaps_are_listed_in_transcript_json(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    _wav(folder / "audio-self.wav", 8000)
    _wav(folder / "audio-others.wav", 8000)
    events = _hold(0.0, 5.0, participants=THREE, active=["Ada Lovelace"]) + _hold(
        20.0, 25.0, participants=THREE, active=["Grace Hopper"]
    )
    _write_events(folder, events)

    def many(paths):
        return [[] if p.endswith("audio-self.wav") else [_words(10.0, "in the gap")] for p in paths]

    text, document = produce_transcript(str(folder), "Alex", True, lambda _p: "", many)
    assert document["meet_gaps"][0]["start"] == pytest.approx(4.5 + 1.6, abs=0.01)
    assert document["meet_gaps"][0]["end"] == pytest.approx(20.0, abs=0.01)
    markers = [s for s in document["segments"] if s["track"] == "marker"]
    assert len(markers) == 2 and all(s["speaker"] == "" for s in markers)
    assert "Unknown: in the gap" in text
