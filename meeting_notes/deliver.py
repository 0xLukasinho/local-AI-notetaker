"""Webhook delivery for a finished session.

POSTs a JSON body with retries. Failures are written to an outbox directory
and retried later. The auth header value is read from config at send time and
is never written to the outbox or to status.json.
"""

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime

from meeting_notes.atomic_io import atomic_write_json
from meeting_notes.session import (
    iso_now,
    outbox_dir,
    read_status,
    transcript_path,
    update_status,
)
from meeting_notes.speakers import speaker_webhook_fields


class DeliveryError(Exception):
    pass


def build_payload(status, transcript, folder):
    status = status or {}
    folder = os.path.abspath(folder)
    joined = status.get("joined_at")
    left = status.get("left_at") or status.get("recording_stopped_at") or status.get("finished_at")
    payload = {
        "folder_name": os.path.basename(folder),
        "folder_path": folder,
        "meet_code": status.get("meet_code"),
        "window_title": status.get("window_title"),
        "joined_at": joined,
        "left_at": left,
        "duration_seconds": duration_seconds(joined, left),
        "whisper_model": status.get("whisper_model"),
        "language": status.get("language"),
        "transcript": transcript,
    }
    # Watcher sessions name the call source. Manual and older sessions omit it.
    source = status.get("source")
    if source:
        payload["source"] = source
    meeting_name = status.get("meeting_name")
    if meeting_name:
        payload["meeting_name"] = meeting_name
    payload.update(speaker_webhook_fields(folder))
    return payload


# One JSON body stays under a typical 8 KB first-read / field limit. Two calls
# were stored cut off mid-sentence around 7–9 minutes while transcript.txt on
# disk was intact (~32 KB), which is what a receiver that keeps only the first
# chunk of a larger body looks like. Each piece is a complete JSON document.
# 0 disables the limit and sends the transcript in one request.
DEFAULT_MAX_BODY_BYTES = 6000
_MIN_BODY_BYTES = 2048


def chunk_body_limit(config):
    """Byte budget for one POST body. ``None`` means send a single body."""
    raw = getattr(config, "webhook_max_body_bytes", DEFAULT_MAX_BODY_BYTES)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_BODY_BYTES
    if value <= 0:
        return None
    if value < _MIN_BODY_BYTES:
        return _MIN_BODY_BYTES
    return value


def redact_secret(text, secret):
    """Remove the webhook credential from an error string before it is stored."""
    if text is None or not secret or len(str(secret)) < 4:
        return text
    return str(text).replace(str(secret), "[redacted]")


def split_transcript_to_fit(text, fits):
    """Split ``text`` so each piece satisfies ``fits``, keeping line breaks.

    ``fits(piece)`` is true when that string is small enough. Pieces join back
    to ``text``. A line longer than the budget is split mid-line so progress
    is always made.
    """
    if text == "":
        return [""]
    if fits(text):
        return [text]
    parts = []
    rest = text
    while rest:
        if fits(rest):
            parts.append(rest)
            break
        take = _largest_fitting_prefix(rest, fits)
        newline = rest.rfind("\n", 0, take)
        if newline > 0 and fits(rest[: newline + 1]):
            take = newline + 1
        if take < 1:
            take = 1
        parts.append(rest[:take])
        rest = rest[take:]
    return parts


def _largest_fitting_prefix(text, fits):
    if not text:
        return 0
    if not fits(text[:1]):
        return 1
    best = 1
    left = 1
    right = len(text)
    while left <= right:
        mid = (left + right) // 2
        if fits(text[:mid]):
            best = mid
            left = mid + 1
        else:
            right = mid - 1
    return best


def _estimate_body_bytes(payload, piece, total_chars, digest, speakers=None):
    """Upper bound on the JSON body size for this transcript piece.

    Chunk indexes are estimated with three digits so the real body (smaller
    indexes) cannot grow past a piece that passed this check. `speakers`, when
    given, is the slice that belongs to this piece rather than the full list.
    """
    trial = dict(payload)
    trial.pop("speakers", None)
    trial.pop("speakers_omitted", None)
    trial["transcript"] = piece
    trial["chunk_index"] = 999
    trial["chunk_count"] = 999
    trial["transcript_sha256"] = digest
    trial["transcript_chars"] = total_chars
    if speakers is not None:
        trial["speakers"] = speakers
    return len(json.dumps(trial, ensure_ascii=False).encode("utf-8"))


def _transcript_lines(text):
    """Split `text` into lines, keeping the newline on each line that has one."""
    if text == "":
        return []
    lines = []
    start = 0
    for index, char in enumerate(text):
        if char == "\n":
            lines.append(text[start : index + 1])
            start = index + 1
    if start < len(text):
        lines.append(text[start:])
    return lines


def _pack_transcript_lines(lines, speakers, fits):
    """Pack whole lines. A line that cannot fit is split, and its speaker
    stays on the first fragment.
    """
    parts = []
    buf = []
    buf_speakers = []

    def flush():
        if not buf:
            return
        parts.append(("".join(buf), list(buf_speakers)))
        buf.clear()
        buf_speakers.clear()

    for line, speaker in zip(lines, speakers):
        if buf:
            trial = "".join(buf) + line
            if not fits(trial, buf_speakers + [speaker]):
                flush()
        if fits(line, [speaker]):
            buf.append(line)
            buf_speakers.append(speaker)
            continue
        flush()
        parts.extend(_split_oversized_line(line, speaker, fits))
    flush()
    if not parts:
        parts.append(("", list(speakers) if speakers else []))
    return parts


def _split_oversized_line(line, speaker, fits):
    pieces = []
    rest = line
    first = True
    while rest:
        attached = [speaker] if first else []
        if fits(rest, attached):
            pieces.append((rest, attached))
            break
        take = _largest_fitting_prefix(rest, lambda piece: fits(piece, attached))
        if take < 1:
            take = 1
        pieces.append((rest[:take], attached))
        rest = rest[take:]
        first = False
    return pieces


def iter_delivery_bodies(payload, max_body_bytes):
    """Yield POST bodies. ``transcript`` is one piece; the other fields repeat.

    ``chunk_index`` / ``chunk_count`` put the piece back in order.
    ``transcript_sha256`` and ``transcript_chars`` describe the full transcript.
    A transcript that already fits is one body with ``chunk_count`` 1.

    When ``speakers`` has one entry per transcript line, each body gets only
    the speakers for its lines so a long meeting still fits the body budget.
    """
    payload = dict(payload)
    speakers = payload.pop("speakers", None)
    text = payload.get("transcript")
    if not isinstance(text, str):
        text = "" if text is None else str(text)
        payload["transcript"] = text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    total_chars = len(text)
    lines = _transcript_lines(text)
    aligned = isinstance(speakers, list) and len(lines) > 0 and len(speakers) == len(lines)

    def fits(piece, speaker_slice):
        if max_body_bytes is None:
            return True
        return (
            _estimate_body_bytes(payload, piece, total_chars, digest, speakers=speaker_slice)
            <= max_body_bytes
        )

    if max_body_bytes is None:
        body = dict(payload)
        body["transcript"] = text
        if isinstance(speakers, list):
            body["speakers"] = speakers
        body["chunk_index"] = 0
        body["chunk_count"] = 1
        body["transcript_sha256"] = digest
        body["transcript_chars"] = total_chars
        yield body
        return

    if aligned:
        parts = _pack_transcript_lines(lines, speakers, fits)
    else:
        if isinstance(speakers, list) and speakers:
            payload["speakers_omitted"] = True
        text_parts = split_transcript_to_fit(text, lambda piece: fits(piece, None))
        parts = [(part, None) for part in text_parts]

    count = len(parts)
    for index, (part, speaker_slice) in enumerate(parts):
        body = dict(payload)
        body["transcript"] = part
        if speaker_slice is not None:
            body["speakers"] = speaker_slice
        body["chunk_index"] = index
        body["chunk_count"] = count
        body["transcript_sha256"] = digest
        body["transcript_chars"] = total_chars
        yield body


def send_payload(config, payload, poster, sleep, log=None):
    """POST every chunk. Returns ``(ok, error)``. The error never contains the key."""
    limit = chunk_body_limit(config)
    bodies = list(iter_delivery_bodies(payload, limit))
    total = len(bodies)
    chars = bodies[0].get("transcript_chars", 0) if bodies else 0
    if log is not None:
        if limit is None:
            log.info("Posting transcript (%s chars, 1 request)", chars)
        else:
            log.info(
                "Posting transcript (%s chars, %s request(s), max body %s bytes)",
                chars,
                total,
                limit,
            )
    for body in bodies:
        ok, error = post_with_retry(config, body, poster, sleep)
        if not ok:
            error = redact_secret(error, getattr(config, "webhook_auth_value", ""))
            index = int(body.get("chunk_index") or 0) + 1
            detail = f"chunk {index}/{total}: {error}"
            if log is not None:
                log.error("Transcript POST failed: %s", detail)
            return False, detail
    return True, None


def duration_seconds(joined_at, left_at):
    start = _parse_iso(joined_at)
    end = _parse_iso(left_at)
    if start is None or end is None:
        return None
    return int((end - start).total_seconds())


def _parse_iso(value):
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects.

    urllib follows a 301/302/303 on a POST as a GET with no body and keeps
    the Authorization header. The transcript was then never posted, the
    token went to wherever the redirect pointed, and the 200 from that page
    counted as "delivered".
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def check_webhook_url(url):
    """Raise DeliveryError unless `url` is https (plain http only to this machine)."""
    import urllib.parse

    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and (parts.hostname or "") in _LOOPBACK_HOSTS:
        return
    raise DeliveryError(
        "webhook_url must start with https:// (the transcript and the token "
        "would otherwise travel unencrypted)"
    )


def urllib_poster(url, payload, header_name, header_value, timeout):
    """POST JSON. Raises DeliveryError on any HTTP or network failure."""
    check_webhook_url(url)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    if header_name and header_value:
        request.add_header(header_name, header_value)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            status = getattr(response, "status", 200)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise DeliveryError(
                f"HTTP {exc.code}: the webhook redirects; set webhook_url to the final address"
            ) from exc
        raise DeliveryError(f"HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise DeliveryError(f"request failed: {reason}") from exc
    if status >= 400:
        raise DeliveryError(f"HTTP {status}")
    check_receiver_ack(payload, raw)
    return status


def check_receiver_ack(payload, raw):
    """Optional ack: a receiver that echoes the transcript checksum must agree.

    A JSON response with `transcript_sha256` (or `sha256`) that differs from
    what was sent on the last chunk is a failed delivery, so it is retried and
    kept in the outbox instead of being marked delivered.
    """
    if not raw:
        return
    try:
        answer = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return
    if not isinstance(answer, dict):
        return
    sent = payload.get("transcript_sha256")
    echoed = answer.get("transcript_sha256") or answer.get("sha256")
    last = int(payload.get("chunk_index") or 0) + 1 >= int(payload.get("chunk_count") or 1)
    if sent and echoed and last and str(echoed).lower() != str(sent).lower():
        raise DeliveryError("receiver checksum mismatch")


def post_with_retry(config, payload, poster, sleep, attempts=None, backoff=None):
    """Try `poster` up to `attempts` times. Sleep doubles between tries.

    Returns (True, None) or (False, error_message).
    """
    attempts = config.delivery_attempts if attempts is None else attempts
    backoff = config.delivery_backoff_seconds if backoff is None else backoff
    if attempts < 1:
        attempts = 1
    last_error = None
    for index in range(attempts):
        try:
            poster(
                config.webhook_url,
                payload,
                config.webhook_auth_header,
                config.webhook_auth_value,
                config.delivery_timeout_seconds,
            )
            return True, None
        except DeliveryError as exc:
            last_error = str(exc)
        except Exception as exc:
            last_error = str(exc)
        if index + 1 < attempts:
            delay = float(backoff) * (2 ** index)
            sleep(delay)
    return False, last_error or "delivery failed"


def deliver_folder(folder, config, poster=None, sleep=None, outbox=None, control_dir=None, log=None):
    """POST the session transcript. On failure, write an outbox entry.

    Returns True on success. A missing webhook URL is a skip (False) and is
    not written to the outbox — there is nothing to retry until the URL exists.
    HTTP failures are written to the outbox.
    """
    poster = poster or urllib_poster
    sleep = sleep or time.sleep
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise DeliveryError(f"meeting folder not found: {folder}")
    path = transcript_path(folder)
    if not os.path.isfile(path):
        raise DeliveryError(f"no transcript at {path}")
    with open(path, "r", encoding="utf-8") as handle:
        transcript = handle.read()
    status = read_status(folder) or {}
    payload = build_payload(status, transcript, folder)
    if status.get("archived_to"):
        payload["transcript_archive_path"] = status.get("archived_to")
    if not config.webhook_url:
        return False
    ok, error = send_payload(config, payload, poster, sleep, log=log)
    if ok:
        update_status(
            folder,
            {
                "delivered": True,
                "delivered_at": iso_now(),
                "delivery_error": None,
            },
            preserve=(),
        )
        if config.delete_audio_after_delivery:
            _delete_audio(folder)
        if outbox is None and control_dir is not None:
            outbox = outbox_dir(control_dir)
        if outbox:
            _remove_outbox_entry(outbox, payload["folder_name"])
        return True
    if outbox is None and control_dir is not None:
        outbox = outbox_dir(control_dir)
    if outbox:
        write_outbox(outbox, payload, error)
    update_status(
        folder,
        {"delivered": False, "delivery_error": error},
        preserve=("delivered_at",),
    )
    return False


def write_outbox(directory, payload, error):
    os.makedirs(directory, exist_ok=True)
    name = payload.get("folder_name") or "session"
    path = os.path.join(directory, f"{name}.json")
    existing = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                existing = json.load(handle)
        except (OSError, json.JSONDecodeError):
            existing = {}
    body = {
        "folder_name": payload.get("folder_name"),
        "folder_path": payload.get("folder_path"),
        "payload": payload,
        "last_error": error,
        "attempts": int(existing.get("attempts") or 0) + 1,
        "created_at": existing.get("created_at") or iso_now(),
        "updated_at": iso_now(),
    }
    atomic_write_json(path, body)
    return path


def _remove_outbox_entry(directory, folder_name):
    if not folder_name:
        return
    path = os.path.join(directory, f"{folder_name}.json")
    try:
        os.remove(path)
    except OSError:
        pass


def archive_transcript(folder, config):
    """Write the complete transcript to `transcript_archive_dir/<folder>/`.

    transcript.txt, transcript.json (when present) and transcript.sha256 are
    written atomically, read back and checked against the source hash. One
    complete file per call, so a receiver that truncates webhook bodies can
    always fall back to it (e.g. a Google Drive synced folder). Returns the
    archived transcript path, or "" when archiving is off.
    """
    base = os.path.expanduser(getattr(config, "transcript_archive_dir", "") or "")
    if not base:
        return ""
    folder = os.path.abspath(folder)
    source = transcript_path(folder)
    with open(source, "rb") as handle:
        data = handle.read()
    digest = hashlib.sha256(data).hexdigest()
    target_dir = os.path.join(base, os.path.basename(folder))
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, "transcript.txt")
    from meeting_notes.atomic_io import atomic_write_text

    atomic_write_text(target, data.decode("utf-8"))
    extra = os.path.join(folder, "transcript.json")
    if os.path.isfile(extra):
        with open(extra, "r", encoding="utf-8") as handle:
            atomic_write_text(os.path.join(target_dir, "transcript.json"), handle.read())
    atomic_write_text(os.path.join(target_dir, "transcript.sha256"), f"{digest}  transcript.txt\n")
    with open(target, "rb") as handle:
        if hashlib.sha256(handle.read()).hexdigest() != digest:
            raise DeliveryError("archived transcript does not match (checksum)")
    return target


def _delete_audio(folder):
    from meeting_notes.session_finish import transcript_verified

    ok, _reason = transcript_verified(folder)
    if not ok:
        return
    for name in ("audio.wav", "audio-self.wav", "audio-others.wav"):
        path = os.path.join(folder, name)
        try:
            os.remove(path)
        except OSError:
            pass


def retry_outbox(directory, config, poster=None, sleep=None, log=None):
    """Retry every outbox file once (each try still uses post_with_retry).

    Returns the number of successful deliveries. Does nothing when no webhook
    is configured, leaving the files in place.
    """
    if not config.webhook_url or not directory or not os.path.isdir(directory):
        return 0
    poster = poster or urllib_poster
    sleep = sleep or time.sleep
    delivered = 0
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                item = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict):
            continue
        ok, error = send_payload(config, payload, poster, sleep, log=log)
        if ok:
            folder = payload.get("folder_path")
            if folder and os.path.isdir(folder):
                update_status(
                    folder,
                    {
                        "delivered": True,
                        "delivered_at": iso_now(),
                        "delivery_error": None,
                    },
                    preserve=(),
                )
                if config.delete_audio_after_delivery:
                    _delete_audio(folder)
            try:
                os.remove(path)
            except OSError:
                pass
            delivered += 1
        else:
            item["last_error"] = error
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["updated_at"] = iso_now()
            try:
                atomic_write_json(path, item)
            except OSError:
                pass
    return delivered
