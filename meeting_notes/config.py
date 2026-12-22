"""User configuration for automation.

The file lives outside the repo, at ~/.meeting-notes/config.toml (or
config.json). Secrets belong there or in environment variables, never in git.

Manual `start` / `reprocess` keep today's behavior when this file is absent:
transcript_only defaults to false, so Claude notes are still generated.
Watcher sessions also summarize unless watcher_transcript_only is set.
"""

import json
import os
from dataclasses import dataclass, fields


class ConfigError(Exception):
    """Raised when a config file exists but cannot be parsed."""


ENV_OVERRIDES = {
    "MEETING_NOTES_WEBHOOK_URL": "webhook_url",
    "MEETING_NOTES_WEBHOOK_AUTH_HEADER": "webhook_auth_header",
    "MEETING_NOTES_WEBHOOK_AUTH_VALUE": "webhook_auth_value",
}


def default_control_dir():
    return os.path.expanduser("~/.meeting-notes")


@dataclass
class Config:
    webhook_url: str = ""
    webhook_auth_header: str = "Authorization"
    webhook_auth_value: str = ""
    join_debounce_seconds: float = 12
    leave_debounce_seconds: float = 25
    poll_interval_seconds: float = 2
    outbox_retry_seconds: float = 60
    # CLI start/reprocess. False preserves the historical Claude summary.
    transcript_only: bool = False
    # Watcher-started sessions. Independent of the CLI default.
    # False: transcribe, summarize, and deliver. True skips Claude notes.
    watcher_transcript_only: bool = False
    # Keep wav files after transcript.txt is written. The CLI --keep-audio
    # flag does the same for one command.
    keep_audio: bool = False
    delete_audio_after_delivery: bool = False
    # Empty means the built-in "Meet - ..." Chrome title pattern.
    window_title_regex: str = ""
    mic_process_marker: str = "chrome.exe"
    # Watcher sources. Both on so an existing config keeps Meet and also
    # follows Slack Huddles. Set either to false to ignore that source.
    watch_google_meet: bool = True
    watch_slack_huddle: bool = True
    whisper_model: str = "medium"
    # auto (CUDA if usable, else CPU int8), cpu, cuda, or mps (experimental
    # CTranslate2 Metal backend on Apple Silicon; falls back to CPU on error).
    whisper_device: str = "auto"
    # Spelling hint passed to Whisper as initial_prompt. Empty turns it off.
    whisper_vocabulary: str = (
        "Greek, greek.fi, Bebop, Base, Base Batches, Coinbase, Coinbase Ventures, "
        "Uniswap, PancakeSwap, Aerodrome, Kyber, Zircuit, Katana, ERC-20, RFQ, DeFi, "
        "onchain, options, strike, expiry, collateral, Cyfrin, Quantstamp, Bailsec."
    )
    # One Whisper run at a time; later sessions wait their turn.
    serial_transcription: bool = True
    language: str = "en"
    transcribe_timeout_seconds: float = 3 * 60 * 60
    delivery_attempts: int = 3
    delivery_backoff_seconds: float = 1.0
    delivery_timeout_seconds: float = 30
    # 0 sends the transcript in one POST. The default keeps each JSON body
    # under the size that was being truncated in transit (~8 KB).
    webhook_max_body_bytes: int = 6000
    # Microphone audio is labeled self_name. Loopback audio is other people.
    # False keeps the historical "[MM:SS] text" lines.
    speaker_labels: bool = True
    self_name: str = "You"
    # Loopback port the Chrome extension posts Meet speaker samples to.
    speaker_bridge_port: int = 8765
    # Off by default. When true, and webhook_url is set, a watcher that starts
    # after being down for more than 15 minutes on the same local day POSTs one
    # {"type": "watcher-health"} event. That body is not a transcript.
    watcher_health_ping: bool = False
    # --- speaker names (comma-separated lists; this TOML reader is flat) ---
    # Other names you go by, e.g. your full Google Meet display name. Your own
    # Meet tile is recognised by these, so it is never given to a remote line.
    self_aliases: str = ""
    # Names added to Whisper's spelling hints (people you talk to often).
    # Names never come from this list; they come from Google Meet.
    known_people: str = ""
    # --- delivery / retention ---
    # Also write the complete transcript (txt + json + sha256) here, e.g. a
    # Google Drive synced folder. Empty turns it off.
    transcript_archive_dir: str = ""
    # Watcher sessions keep their audio until the transcript was delivered
    # (or archived) and passed verification.
    delete_audio_requires_delivery: bool = True


_FLOAT_FIELDS = {
    "join_debounce_seconds",
    "leave_debounce_seconds",
    "poll_interval_seconds",
    "outbox_retry_seconds",
    "transcribe_timeout_seconds",
    "delivery_backoff_seconds",
    "delivery_timeout_seconds",
}
_INT_FIELDS = {
    "delivery_attempts",
    "webhook_max_body_bytes",
    "speaker_bridge_port",
}
_BOOL_FIELDS = {
    "transcript_only",
    "watcher_transcript_only",
    "keep_audio",
    "delete_audio_after_delivery",
    "speaker_labels",
    "watch_google_meet",
    "watch_slack_huddle",
    "watcher_health_ping",
    "serial_transcription",
    "delete_audio_requires_delivery",
}
_KNOWN = {item.name for item in fields(Config)}
# Keys from removed features. Old config files still have them; they are
# ignored without a warning.
_RETIRED_PREFIXES = ("diarize", "calendar_")
_RETIRED = {"hf_token", "voice_profiles", "organizations", "slack_channel_rosters"}
# Smallest sensible values. Below these the watcher spins or never settles.
_MINIMUMS = {
    "join_debounce_seconds": 0.0,
    "leave_debounce_seconds": 0.0,
    "poll_interval_seconds": 0.2,
    "outbox_retry_seconds": 5.0,
    "transcribe_timeout_seconds": 60.0,
    "delivery_backoff_seconds": 0.0,
    "delivery_timeout_seconds": 1.0,
    "delivery_attempts": 1,
    "webhook_max_body_bytes": 1024,
}


def load_config(control_dir=None, environ=None, path=None):
    """Load config. A missing file returns defaults and is not an error."""
    environ = os.environ if environ is None else environ
    if path is None:
        path = _resolve_path(control_dir, environ)
    data = {}
    if path and os.path.exists(path):
        data = _read_file(path)
    config = _from_mapping(data, path)
    _apply_env(config, environ)
    return config


def config_warnings(config):
    """Problems found while loading that did not stop the load.

    A misspelt key used to be dropped without a word, which is how a typo in
    ``webhook_url`` turned delivery off. Callers print or log these lines.
    """
    return list(getattr(config, "load_warnings", None) or [])


def _resolve_path(control_dir, environ):
    override = environ.get("MEETING_NOTES_CONFIG") if environ else None
    if override:
        return override
    directory = control_dir or default_control_dir()
    toml_path = os.path.join(directory, "config.toml")
    json_path = os.path.join(directory, "config.json")
    if os.path.exists(toml_path):
        return toml_path
    if os.path.exists(json_path):
        return json_path
    return toml_path


def _read_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise ConfigError(f"could not read {path}: {exc}") from exc
    if path.lower().endswith(".json"):
        try:
            parsed = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {path}: {exc}") from exc
    else:
        parsed = _load_toml(text, path)
    if not isinstance(parsed, dict):
        raise ConfigError(f"config root must be a table/object: {path}")
    return parsed


def _load_toml(text, path):
    try:
        import tomllib
    except ImportError:
        try:
            return _parse_simple_toml(text)
        except ValueError as exc:
            raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    try:
        parsed = tomllib.loads(text) if text.strip() else {}
    except Exception as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    return _flatten_tables(parsed)


def _flatten_tables(parsed):
    """Keys under a ``[table]`` header count as root keys.

    This project's config is flat. The built-in parser for Python 3.9 has
    always read it that way; with ``tomllib`` the same file used to lose
    every key that sat under a header.
    """
    flat = {}
    for key, value in parsed.items():
        if isinstance(value, dict):
            for inner, inner_value in value.items():
                if not isinstance(inner_value, dict):
                    flat[inner] = inner_value
        else:
            flat[key] = value
    return flat


def _parse_simple_toml(text):
    """Parse a flat TOML document (root keys only).

    Enough for this project's config on Python versions without tomllib, and
    used directly by tests. Strings, booleans, ints, and floats are supported.
    """
    data = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" not in line:
            raise ValueError(f"line {lineno}: expected key = value")
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"line {lineno}: empty key")
        data[key] = _parse_toml_value(value.strip(), lineno)
    return data


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}


def _unescape(body, lineno):
    out = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        nxt = body[index + 1] if index + 1 < len(body) else ""
        if nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            index += 2
        elif nxt == "u" and index + 6 <= len(body):
            try:
                out.append(chr(int(body[index + 2 : index + 6], 16)))
            except ValueError:
                raise ValueError(f"line {lineno}: bad \\u escape") from None
            index += 6
        else:
            raise ValueError(f"line {lineno}: unsupported escape \\{nxt}")
    return "".join(out)


def _parse_toml_value(value, lineno):
    if value.startswith('"') or value.startswith("'"):
        quote = value[0]
        end = _matching_quote(value, quote)
        if end is None:
            raise ValueError(f"line {lineno}: unterminated string")
        rest = value[end + 1 :].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"line {lineno}: unexpected text after the string: {rest!r}")
        body = value[1:end]
        if quote == '"':
            # One pass, left to right. Replacing "\\n" before "\\\\" turned the
            # Windows path C:\\Users\\name\\notes into one with a line break.
            body = _unescape(body, lineno)
        return body
    if "#" in value:
        value = value.split("#", 1)[0].strip()
    lower = value.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        raise ValueError(f"line {lineno}: unsupported value {value!r}") from None


def _matching_quote(value, quote):
    escaped = False
    for index in range(1, len(value)):
        char = value[index]
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote == '"':
            escaped = True
            continue
        if char == quote:
            return index
    return None


def _from_mapping(data, path=None):
    kwargs = {}
    warnings = []
    where = f" in {path}" if path else ""
    for key, value in data.items():
        if value is None:
            continue
        if key not in _KNOWN:
            if key in _RETIRED or str(key).startswith(_RETIRED_PREFIXES):
                continue
            import difflib

            close = difflib.get_close_matches(str(key), sorted(_KNOWN), n=1, cutoff=0.75)
            hint = f" Did you mean {close[0]}?" if close else ""
            warnings.append(f"Unknown config key {key!r}{where} is ignored.{hint}")
            continue
        try:
            kwargs[key] = _coerce(key, value, where, warnings)
        except ConfigError as exc:
            # One bad value must not stop recording. The key keeps its
            # default, and the warning says so.
            warnings.append(f"{exc}. The default is used.")
    config = Config(**kwargs)
    config.load_warnings = warnings
    return config


def _coerce(key, value, where="", warnings=None):
    if key in _BOOL_FIELDS:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no", "off", ""):
                return False
        elif isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        raise ConfigError(f"config key {key}{where} must be true or false, not {value!r}")
    if key in _INT_FIELDS or key in _FLOAT_FIELDS:
        if isinstance(value, bool):
            raise ConfigError(f"config key {key}{where} must be a number, not {value!r}")
        try:
            number = int(value) if key in _INT_FIELDS else float(value)
        except (TypeError, ValueError):
            raise ConfigError(
                f"config key {key}{where} must be a number, not {value!r}"
            ) from None
        if key == "speaker_bridge_port" and (number < 1 or number > 65535):
            return 8765
        minimum = _MINIMUMS.get(key)
        if minimum is not None and number < minimum:
            if warnings is not None:
                warnings.append(
                    f"config key {key}{where} is {number}; the smallest allowed value "
                    f"{minimum} is used."
                )
            number = type(number)(minimum)
        return number
    if key == "self_name":
        text = str(value).strip()
        return text or "You"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def _apply_env(config, environ):
    for env_name, field in ENV_OVERRIDES.items():
        if env_name in environ:
            setattr(config, field, environ[env_name])


def config_list(value):
    """Comma-separated config string (or list) -> clean list of names."""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value).split(",")
    return [" ".join(str(item).split()) for item in items if str(item).strip()]
