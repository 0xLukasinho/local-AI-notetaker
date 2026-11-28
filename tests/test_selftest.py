import io
import wave

from meeting_notes import selftest


def _wav(path, seconds, value):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(int(value).to_bytes(2, "little", signed=True) * int(seconds * 16000))


def test_wav_stats(tmp_path):
    _wav(tmp_path / "a.wav", 2, 1000)
    seconds, rms, nonzero = selftest.wav_stats(str(tmp_path / "a.wav"))
    assert seconds == 2.0 and round(rms) == 1000 and nonzero == 1.0


def _result(seconds, wall, rms=500.0, nonzero=0.5):
    return {"wall_seconds": wall, "tracks": {"audio-others.wav": {"seconds": seconds, "rms": rms, "nonzero": nonzero, "ratio": seconds / wall}}}


def test_recorder_length_must_match_wall_clock():
    report = selftest.Report(io.StringIO())
    assert selftest.judge_capture(_result(62.5, 65.4), report)
    report = selftest.Report(io.StringIO())
    # The Nov 24 failure mode: Background throttling lost half the audio.
    assert not selftest.judge_capture(_result(31.0, 65.0), report)
    assert any(name == "length" and status == "FAIL" for status, name, _ in report.items)


def test_silent_remote_track_fails():
    report = selftest.Report(io.StringIO())
    assert not selftest.judge_capture(_result(60, 61, rms=0.0, nonzero=0.0), report)
    assert any(name == "remote track" and status == "FAIL" for status, name, _ in report.items)


def test_names_judge_checks_each_remote_line_against_the_meet_timeline():
    turns = [
        {"voice": "Ralph", "start": 0.0, "end": 4.0},
        {"voice": "Karen", "start": 4.6, "end": 9.0},
    ]
    document = {
        "alignment": {"meet_timeline_lag_seconds": 0.0},
        "segments": [
            {"start": 0.2, "end": 3.8, "speaker": "Alex Chen", "track": "others"},
            {"start": 4.8, "end": 8.5, "speaker": "Maya Patel", "track": "others"},
            {"start": 5.0, "end": 6.0, "speaker": "Lukas", "track": "self"},
        ],
    }
    assert selftest.judge_names(document, turns, selftest.Report(io.StringIO()))
    document["segments"][1]["speaker"] = "Remote"
    assert not selftest.judge_names(document, turns, selftest.Report(io.StringIO()))


def test_meet_timeline_for_the_clip_names_who_is_playing(tmp_path):
    from meeting_notes.speakers import load_speaker_events

    turns = [{"voice": "Ralph", "start": 0.0, "end": 2.0}, {"voice": "Aman", "start": 2.5, "end": 4.0}]
    selftest.write_meet_timeline(str(tmp_path), turns, play_started_epoch=1000.0)
    events = load_speaker_events(str(tmp_path / "speakers.jsonl"), audio_start_epoch=999.0)
    first = [e for e in events if e["active"]][0]
    assert first["t"] == 1.0  # one second of audio before playback started
    assert first["active"] == ["Alex Chen"]
    assert any(e["active"] == ["Ravi Kumar"] for e in events)


def test_recording_now_reads_heartbeat(tmp_path):
    (tmp_path / "heartbeat.json").write_text('{"state": "recording"}')
    assert selftest.recording_now(str(tmp_path))
