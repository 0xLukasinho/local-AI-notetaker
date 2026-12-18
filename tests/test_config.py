import json
import os

import pytest

from meeting_notes.config import ConfigError, _parse_simple_toml, load_config


def test_missing_file_keeps_manual_summary_and_watcher_notes(tmp_path):
    config = load_config(control_dir=str(tmp_path), environ={})
    assert config.transcript_only is False
    assert config.watcher_transcript_only is False
    assert config.keep_audio is False
    assert config.delete_audio_after_delivery is False
    assert config.webhook_url == ""
    assert config.join_debounce_seconds == 12
    assert config.leave_debounce_seconds == 25
    assert config.mic_process_marker == "chrome.exe"
    assert config.watch_google_meet is True
    assert config.watch_slack_huddle is True
    assert config.webhook_max_body_bytes == 6000
    assert config.speaker_labels is True
    assert config.self_name == "You"
    assert config.speaker_bridge_port == 8765
    assert config.watcher_health_ping is False


def test_toml_and_env_override(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '\n'.join(
            [
                'webhook_url = "https://example.invalid/from-file"',
                'webhook_auth_header = "X-Token"',
                'webhook_auth_value = "file-secret"',
                "join_debounce_seconds = 10",
                "leave_debounce_seconds = 30",
                "transcript_only = false",
                "watcher_transcript_only = true",
                "delete_audio_after_delivery = true",
                'window_title_regex = ""',
                'mic_process_marker = "chrome.exe"',
            ]
        ),
        encoding="utf-8",
    )
    config = load_config(
        control_dir=str(tmp_path),
        environ={"MEETING_NOTES_WEBHOOK_URL": "https://example.invalid/from-env"},
    )
    assert config.webhook_url == "https://example.invalid/from-env"
    assert config.webhook_auth_value == "file-secret"
    assert config.join_debounce_seconds == 10
    assert config.leave_debounce_seconds == 30
    assert config.delete_audio_after_delivery is True


def test_json_config(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"webhook_url": "https://example.invalid/json", "transcript_only": True}),
        encoding="utf-8",
    )
    config = load_config(control_dir=str(tmp_path), environ={})
    assert config.webhook_url == "https://example.invalid/json"
    assert config.transcript_only is True


def test_simple_toml_parser_and_invalid_file(tmp_path):
    parsed = _parse_simple_toml(
        '# comment\nwebhook_url = "https://example.invalid/hook" # inline\n'
        'webhook_auth_value = "secret"\njoin_debounce_seconds = 15\n'
        "delete_audio_after_delivery = false\n"
    )
    assert parsed["webhook_url"] == "https://example.invalid/hook"
    assert parsed["webhook_auth_value"] == "secret"
    assert parsed["join_debounce_seconds"] == 15
    assert parsed["delete_audio_after_delivery"] is False

    bad = tmp_path / "config.toml"
    bad.write_text("webhook_url = [\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path=str(bad), environ={})


def test_example_config_loads(tmp_path):
    example_path = os.path.join(os.path.dirname(__file__), "..", "config.example.toml")
    example = open(example_path, encoding="utf-8").read()
    target = tmp_path / "config.toml"
    target.write_text(example, encoding="utf-8")
    config = load_config(control_dir=str(tmp_path), environ={})
    assert config.webhook_url == "https://example.invalid/meeting-notes"
    assert config.webhook_auth_header == "Authorization"
    assert config.webhook_auth_value == "replace-me"
    assert config.webhook_max_body_bytes == 6000
    assert config.speaker_labels is True
    assert config.self_name == "You"
    assert config.speaker_bridge_port == 8765
    assert config.watcher_health_ping is False
    assert config.watch_google_meet is True
    assert config.watch_slack_huddle is True
    assert "replace-me" in example
    assert "sk-" not in example
    assert "diarize" not in example


def test_watcher_source_flags(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "watch_google_meet = false\nwatch_slack_huddle = true\n",
        encoding="utf-8",
    )
    config = load_config(control_dir=str(tmp_path), environ={})
    assert config.watch_google_meet is False
    assert config.watch_slack_huddle is True
    assert config.transcript_only is False


def test_retired_voice_and_calendar_keys_are_ignored(tmp_path):
    # Older config files still have these lines. They must load cleanly and
    # must not bring back voice recognition or name guessing.
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(
            [
                "diarize = true",
                'diarize_backend = "sherpa"',
                'hf_token = "from-file"',
                "voice_profiles = true",
                'calendar_json_path = "/tmp/calendar.json"',
                'organizations = "Greek"',
                'self_aliases = "Ada Lovelace, Ada L"',
            ]
        ),
        encoding="utf-8",
    )
    config = load_config(path=str(path), environ={"HF_TOKEN": "from-env"})
    for retired in ("diarize", "diarize_backend", "hf_token", "voice_profiles", "calendar_json_path", "organizations"):
        assert not hasattr(config, retired)
    assert config.self_aliases == "Ada Lovelace, Ada L"



# --- validation (December 2026) ----------------------------------------------


def test_a_misspelt_key_is_reported_with_a_suggestion(tmp_path):
    from meeting_notes.config import config_warnings

    path = tmp_path / "config.toml"
    path.write_text('webhook_urll = "https://example.invalid/hook"\n', encoding="utf-8")
    config = load_config(path=str(path), environ={})
    assert config.webhook_url == ""
    warnings = config_warnings(config)
    assert len(warnings) == 1
    assert "webhook_urll" in warnings[0] and "Did you mean webhook_url?" in warnings[0]


def test_keys_of_removed_features_are_ignored_quietly(tmp_path):
    from meeting_notes.config import config_warnings

    path = tmp_path / "config.toml"
    path.write_text('diarize = true\nhf_token = "x"\ncalendar_sync = false\n', encoding="utf-8")
    assert config_warnings(load_config(path=str(path), environ={})) == []


def test_a_wrong_type_keeps_the_default_and_warns_instead_of_crashing(tmp_path):
    from meeting_notes.config import config_warnings

    path = tmp_path / "config.toml"
    path.write_text(
        'join_debounce_seconds = "abc"\nkeep_audio = "maybe"\nwebhook_url = "https://example.invalid/hook"\n',
        encoding="utf-8",
    )
    config = load_config(path=str(path), environ={})
    assert config.join_debounce_seconds == 12
    assert config.keep_audio is False
    assert config.webhook_url == "https://example.invalid/hook"
    text = " ".join(config_warnings(config))
    assert "join_debounce_seconds" in text and "keep_audio" in text


def test_values_below_the_minimum_are_raised_to_it(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("poll_interval_seconds = 0\nleave_debounce_seconds = -5\n", encoding="utf-8")
    config = load_config(path=str(path), environ={})
    assert config.poll_interval_seconds == 0.2
    assert config.leave_debounce_seconds == 0.0


def test_a_windows_path_with_backslash_n_is_not_broken():
    from meeting_notes.config import _parse_simple_toml

    data = _parse_simple_toml('transcript_archive_dir = "C:\\\\Users\\\\name\\\\notes"\n')
    assert data["transcript_archive_dir"] == "C:\\Users\\name\\notes"


def test_simple_parser_handles_comments_and_rejects_trailing_text():
    import pytest
    from meeting_notes.config import _parse_simple_toml

    data = _parse_simple_toml('a = 5# five\nb = true#yes\nc = "x # not a comment" # comment\n')
    assert data == {"a": 5, "b": True, "c": "x # not a comment"}
    with pytest.raises(ValueError):
        _parse_simple_toml('a = "x" garbage\n')


def test_keys_under_a_table_header_are_read_the_same_on_every_python(tmp_path):
    from meeting_notes.config import _flatten_tables, _parse_simple_toml

    text = '[delivery]\nwebhook_url = "https://example.invalid/hook"\n'
    assert _parse_simple_toml(text) == {"webhook_url": "https://example.invalid/hook"}
    assert _flatten_tables({"delivery": {"webhook_url": "u"}, "keep_audio": True}) == {
        "webhook_url": "u",
        "keep_audio": True,
    }


def test_any_whisper_model_name_reaches_the_recorder():
    from meeting_notes import cli

    args = cli.build_parser().parse_args(["start", "x", "--whisper-model", "large-v3"])
    assert args.whisper_model == "large-v3"
