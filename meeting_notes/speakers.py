"""Attribute transcript lines to people.

Who said what comes from two places only:

* The microphone track (audio-self.wav) is the local user, `self_name`.
* Everyone else is on the system-audio track (audio-others.wav). Each remote
  word is named from what Google Meet itself shows, as read by the Chrome
  extension into speakers.jsonl: the live caption speaker when captions are
  on, otherwise the participant tile Meet highlights as speaking. A call
  with one other participant names every remote line after that person.
  Whatever Meet did not attribute is "Remote" ("Them" without the extension).

There is no voice recognition and nothing is guessed from what was said.
Every name in a transcript was on the Meet screen during the call.

The local user's own Meet tile is recognised by `self_name`, `self_aliases`,
the extension's self flag, or (when none of those match) by whose speaking
highlight lines up with the microphone instead of the remote track.

Two timing problems are measured from the recording and corrected before
naming (`estimate_alignment`): the remote track can lag the microphone (older
capture helpers queued seconds of system audio at the start), and the Meet
timeline can trail the audio (it was stamped from process launch, and the
speaking highlight itself lags speech).

Speaker bleed: with loudspeakers the microphone also hears the remote side.
Microphone words that repeat the remote track at the same moment are removed
(`remove_bleed`).

This module does not open devices or load Whisper. Callers pass transcript
segments in.
"""

import array
import bisect
import json
import os
import re
import sys
import unicodedata
import wave
from difflib import SequenceMatcher


THEM = "Them"
REMOTE = "Remote"
# Remote speech while Meet showed no participant tiles (tab switched, someone
# presenting, a layout change, the extension stopped). Whoever reads the
# transcript decides from context; nothing is carried over from the last name.
UNKNOWN = "Unknown"
MARKER_TRACK = "marker"
# Used when the system-audio track was recorded but is digital silence (every
# sample is 0). The microphone then also hears remote voices from the
# speakers, so its lines cannot be attributed to self_name.
UNATTRIBUTED = "Unattributed"
MIC_ONLY_WARNING = (
    "System audio was not captured (audio-others.wav is digital silence). "
    "All lines come from the microphone, which also picks up remote voices "
    "from the speakers, so they are labeled Unattributed instead of self_name."
)
TRANSCRIPT_JSON = "transcript.json"
SPEAKER_LOG = "speakers.jsonl"
SELF_TRACK = "audio-self.wav"
OTHERS_TRACK = "audio-others.wav"

# A Meet sample covers until the next sample, but not longer than this. The
# extension reports about once a second while a call is open.
SAMPLE_COVER_SECONDS = 1.6
TURN_GAP_SECONDS = 1.0
# Skip Whisper on a track this quiet. Speech sits well above it; a muted or
# unused track does not, and Whisper will invent words on digital silence.
SILENT_TRACK_RMS = 0.004

# Remote naming.
# Meet's highlight flickers between syllables; a word in such a gap takes the
# nearest single highlighted speaker within this distance.
NEAREST_SPEAKER_SECONDS = 2.0
# A run of words shorter than this, between other speakers' words, is treated
# as highlight flicker and takes its neighbours' name.
FLICKER_SECONDS = 0.7
FLICKER_WORDS = 2
# Words Meet attributed to nobody ("Remote") take a neighbour's name only
# when the stretch is short. Between two turns of the same person a few
# seconds is a dropped highlight; next to one speaker only, a second or two.
# Anything longer stays "Remote": on a group call it may be someone else.
GENERIC_BRIDGE_SECONDS = 6.0
GENERIC_EDGE_SECONDS = 3.0
GENERIC_EDGE_WORDS = 8

# Meet samples further apart than this, or samples saying no tiles were
# visible, are a gap: the remote speaker is Unknown there.
GAP_MIN_SECONDS = 4.0

# Alignment search.
ALIGN_HZ = 20
ALIGN_MAX_LAG_SECONDS = 10.0
TRACK_LAG_MIN_CORRELATION = 0.1
TRACK_LAG_MIN_SHARPNESS = 2.0
TIMELINE_LAG_MIN_CORRELATION = 0.15

# Bleed removal.
BLEED_WINDOW_SECONDS = 2.0
BLEED_MIN_RUN = 3
# The microphone and the remote track must be this correlated before any
# microphone word is removed as echo. With headphones there is no echo, the
# correlation is near zero, and nothing may be deleted.
BLEED_EVIDENCE_CORRELATION = 0.2
BLEED_LOG = "bleed-removed.json"
WORDS_CACHE = "words.json"
# Bumped when transcript.json gains or changes fields. 1 = files written
# before the field existed.
TRANSCRIPT_SCHEMA_VERSION = 2

SPEAKER_LIMITS = [
    "The microphone track is labeled with self_name. Other people in the same room share that label.",
    "Remote names come only from Google Meet (the Chrome extension reads the speaking highlight and, when on, live captions). Nothing is guessed from voices or wording.",
    "A two-person call has one remote person, so every remote line gets that name.",
    "With several remote people, a stretch Meet did not attribute to exactly one person is labeled Remote, and a stretch where Meet showed no participant tiles is labeled Unknown.",
    "A conference-room speakerphone is a single Meet name, not each person around it.",
    "Slack Huddles and calls without the extension are labeled self_name and Them.",
    "Loudspeakers leak remote voices into the microphone. Microphone words that repeat the remote track are removed; headphones avoid the leak entirely.",
]


# --- names ------------------------------------------------------------------


def clean_name(value):
    if value is None:
        return ""
    return " ".join(str(value).split())


def fold_name(value):
    """Case- and accent-insensitive key: "Lukas Müller" == "lukas unterschutz"."""
    text = unicodedata.normalize("NFKD", clean_name(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.casefold()


# Meet toasts are full sentences that share a tile with the real name.
_TOAST_PHRASES = (
    "might still",
    "your video",
    "your full video",
    "see your",
    "joined",
    "left the",
    "is presenting",
    "raised a hand",
    "turned on",
    "turned off",
)

# Meet chrome that has been scraped out of a tile. Exact, case-insensitive.
_DENIED_NAMES = frozenset(
    (
        "reframe",
        "font size",
        "others might still see your full video.",
        "others might still see your full video",
    )
)


def plausible_display_name(value):
    """A Meet display name. A toast or a sentence is not one."""
    name = clean_name(value)
    if not name or len(name) > 80:
        return ""
    if "!" in name or "?" in name:
        return ""
    words = name.split()
    if len(words) > 6:
        return ""
    # A full stop is fine after an initial or a title ("Dr.", "J.R.", "Jr.")
    # and marks a sentence after a longer word ("...your full video.").
    for word in words:
        if "." in word and len(word.rstrip(".").split(".")[-1]) > 3:
            return ""
    lower = name.lower()
    if lower in _DENIED_NAMES:
        return ""
    for phrase in _TOAST_PHRASES:
        if phrase in lower:
            return ""
    return name


def clean_text(value):
    if value is None:
        return ""
    return " ".join(str(value).split())


def _unique(items):
    seen = []
    for item in items:
        if item and item not in seen:
            seen.append(item)
    return seen


# --- audio tracks -----------------------------------------------------------


def _numpy():
    try:
        import numpy

        return numpy
    except Exception:
        return None


def track_rms(path, peak=False):
    """RMS of a 16-bit PCM WAV (0..1), or None when the file is not that format."""
    np = _numpy()
    with wave.open(str(path), "rb") as handle:
        if handle.getsampwidth() != 2 or handle.getnchannels() < 1:
            return None
        channels = handle.getnchannels()
        total = 0.0
        count = 0
        loudest = 0.0
        while True:
            raw = handle.readframes(160000)
            if not raw:
                break
            usable = raw[: len(raw) - (len(raw) % (2 * channels))]
            if not usable:
                continue
            if np is not None:
                samples = np.frombuffer(usable, dtype="<i2")[::channels].astype(np.float64)
                energy = float(np.dot(samples, samples))
                total += energy
                count += int(samples.size)
                if samples.size:
                    loudest = max(loudest, (energy / samples.size) ** 0.5 / 32768.0)
                continue
            samples = array.array("h")
            samples.frombytes(usable)
            if sys.byteorder != "little":
                samples.byteswap()
            if channels > 1:
                samples = samples[::channels]
            energy = 0.0
            for value in samples:
                energy += float(value) * float(value)
            total += energy
            count += len(samples)
            if len(samples):
                loudest = max(loudest, (energy / len(samples)) ** 0.5 / 32768.0)
        if count == 0:
            return 0.0
        if peak:
            return loudest
        return (total / count) ** 0.5 / 32768.0


def track_has_speech(path, threshold=SILENT_TRACK_RMS):
    """False only when every ten-second stretch of the WAV is below `threshold`.

    The loudest stretch decides, not the average of the file. Averaged over
    a long call, a person who spoke for half a minute falls under the
    threshold, and their whole track used to be skipped without a word.
    An unreadable file returns True so the caller still tries transcription.
    """
    try:
        rms = track_rms(path, peak=True)
    except (OSError, wave.Error, EOFError):
        return True
    if rms is None:
        return True
    return rms >= threshold


def track_is_digital_silence(path):
    """True when `path` is a readable 16-bit WAV whose samples are all 0.

    A Core Audio process tap without the System Audio Recording grant writes
    exact zeros. Real loopback audio, even a quiet call, has non-zero samples.
    False on any read problem, an empty file, or another sample format.
    """
    try:
        with wave.open(str(path), "rb") as handle:
            if handle.getsampwidth() != 2 or handle.getnframes() == 0:
                return False
            while True:
                raw = handle.readframes(160000)
                if not raw:
                    return True
                if raw.count(0) != len(raw):
                    return False
    except (OSError, wave.Error, EOFError):
        return False


def track_envelope(path, hz=ALIGN_HZ):
    """RMS per 1/hz seconds of a 16-bit WAV as a numpy array, or None."""
    np = _numpy()
    if np is None or not path or not os.path.isfile(path):
        return None
    try:
        with wave.open(str(path), "rb") as handle:
            if handle.getsampwidth() != 2:
                return None
            channels = max(1, handle.getnchannels())
            hop = max(1, handle.getframerate() // int(hz))
            chunk = hop * int(hz) * 60
            parts = []
            carry = np.zeros(0, dtype=np.float32)
            while True:
                raw = handle.readframes(chunk)
                if not raw:
                    break
                usable = raw[: len(raw) - (len(raw) % (2 * channels))]
                samples = np.frombuffer(usable, dtype="<i2").astype(np.float32)
                if channels > 1:
                    samples = samples.reshape(-1, channels).mean(axis=1)
                samples = np.concatenate([carry, samples])
                frames = samples.size // hop
                if frames:
                    block = samples[: frames * hop].reshape(frames, hop)
                    parts.append(np.sqrt((block * block).mean(axis=1)))
                carry = samples[frames * hop :]
    except (OSError, wave.Error, EOFError, ValueError):
        return None
    if not parts:
        return None
    return np.concatenate(parts)


def _speech_mask(envelope):
    """Frames clearly above the track's own noise floor."""
    np = _numpy()
    floor = float(np.percentile(envelope, 20))
    threshold = max(floor * 4.0, 100.0)  # ~12 dB over the floor, int16 units
    return (envelope > threshold).astype(np.float32)


# --- Meet samples -----------------------------------------------------------


def coerce_event(item):
    """Normalize one speaker sample. Returns None when it has no timestamp."""
    if not isinstance(item, dict) or item.get("kind") == "start":
        return None
    if "t" not in item:
        return None
    try:
        moment = float(item["t"])
    except (TypeError, ValueError):
        return None

    self_name = plausible_display_name(item.get("self") or "")
    self_active = bool(item.get("self_active"))
    active = []
    active_ids = []
    named_ids = {}
    participants = []

    def take_person(entry, into_active):
        nonlocal self_name, self_active
        if isinstance(entry, str):
            name = plausible_display_name(entry)
            if name:
                (active if into_active else participants).append(name)
            return
        if not isinstance(entry, dict):
            return
        name = plausible_display_name(entry.get("name") or "")
        ident = str(entry.get("id") or "").strip()
        is_self = bool(entry.get("self"))
        if is_self and name and not self_name:
            self_name = name
        if is_self and into_active:
            self_active = True
        if ident and name and not is_self:
            named_ids[ident] = name
        if into_active:
            if is_self:
                return
            if name:
                active.append(name)
            elif ident:
                active_ids.append(ident)
            return
        if name:
            participants.append(name)

    for entry in item.get("active") or []:
        take_person(entry, True)
    for ident in item.get("active_ids") or []:
        text = str(ident).strip()
        if text:
            active_ids.append(text)
    for entry in item.get("participants") or []:
        take_person(entry, False)
    if self_name:
        participants.append(self_name)
    raw_named = item.get("named_ids")
    if isinstance(raw_named, dict):
        for ident, name in raw_named.items():
            ident = str(ident).strip()
            name = plausible_display_name(name)
            if ident and name:
                named_ids[ident] = name

    captions = []
    raw_captions = item.get("captions")
    if isinstance(raw_captions, list):
        for entry in raw_captions[:8]:
            if not isinstance(entry, dict):
                continue
            speaker = plausible_display_name(entry.get("speaker") or entry.get("name"))[:80]
            text = clean_text(entry.get("text"))[:600]
            if speaker and text:
                captions.append({"speaker": speaker, "text": text})
    caption_speaker = plausible_display_name(item.get("caption_speaker") or "")[:80]
    captions_enabled = item.get("captions_enabled")
    if captions_enabled is not None:
        captions_enabled = bool(captions_enabled)
    if not caption_speaker and len(captions) == 1:
        caption_speaker = captions[0]["speaker"]

    event = {
        "t": moment,
        "active": _unique(active),
        "active_ids": _unique(active_ids),
        "self": self_name,
        "self_active": self_active,
        "participants": _unique(participants),
        "named_ids": named_ids,
        "captions": captions,
        "caption_speaker": caption_speaker,
    }
    if captions_enabled is not None:
        event["captions_enabled"] = captions_enabled
    try:
        if item.get("wall") is not None:
            event["wall"] = float(item["wall"])
    except (TypeError, ValueError):
        pass
    # Whether Meet showed participant tiles at all. Dropping this field made
    # every blind sample look like "nobody is highlighted", and speech in
    # that stretch took the next speaker's name.
    if item.get("tiles_visible") is not None:
        event["tiles_visible"] = bool(item["tiles_visible"])
    if item.get("tab_visible") is not None:
        event["tab_visible"] = bool(item["tab_visible"])
    where = item.get("tiles_where")
    if isinstance(where, str) and where:
        event["tiles_where"] = where[:24]
    version = item.get("v")
    if isinstance(version, (str, int, float)) and str(version):
        event["v"] = str(version)[:24]
    return event


def load_speaker_events(path, audio_start_epoch=None):
    """Load speakers.jsonl. Bad lines are skipped.

    With `audio_start_epoch` (when sample 0 of the WAVs was captured, from
    the capture helper), each sample's time is recomputed from its wall
    clock, so the timeline matches the audio rather than process launch.
    """
    if not path or not os.path.isfile(path):
        return []
    events = []
    try:
        handle = open(path, "r", encoding="utf-8")
    except OSError:
        return []
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            event = coerce_event(item)
            if event is None:
                continue
            if audio_start_epoch is not None and "wall" in event:
                event["t"] = round(event["wall"] - float(audio_start_epoch), 3)
            events.append(event)
    events.sort(key=lambda event: event["t"])
    return events


def meet_self_name(events):
    for event in events or []:
        if event.get("self"):
            return event["self"]
    return ""


def choose_self_label(configured, events, self_meet_name=""):
    """Use the Meet display name when the config still has the default."""
    configured = clean_name(configured) or "You"
    observed = self_meet_name or meet_self_name(events)
    if configured == "You" and observed:
        return observed
    return configured


def self_keys(events, self_label, aliases=()):
    """Folded names that are the local user."""
    keys = {fold_name(self_label), fold_name(meet_self_name(events)), "you"}
    for alias in aliases or ():
        keys.add(fold_name(alias))
    keys.discard("")
    return keys


def _anonymous_label(index):
    """0 -> Speaker A, 25 -> Speaker Z, 26 -> Speaker AA."""
    letters = ""
    value = index
    while True:
        letters = chr(ord("A") + (value % 26)) + letters
        value = value // 26 - 1
        if value < 0:
            break
    return f"Speaker {letters}"


def _id_labels(events):
    """Map device ids to a Meet name, or else Speaker A/B in first-seen order."""
    named = {}
    for event in events:
        for ident, name in (event.get("named_ids") or {}).items():
            if name and ident not in named:
                named[ident] = name
    order = []
    for event in events:
        for ident in event.get("active_ids") or []:
            if ident not in named and ident not in order:
                order.append(ident)
    labels = dict(named)
    for index, ident in enumerate(order):
        labels[ident] = _anonymous_label(index)
    return labels


def caption_status(events):
    """`on` when captions were enabled or a line was seen, else `off`."""
    if not events:
        return ""
    for event in events:
        if clean_name(event.get("caption_speaker") or "") or event.get("captions"):
            return "on"
        if event.get("captions_enabled"):
            return "on"
    return "off"


class MeetTimeline:
    """Who Meet showed as speaking, over time, with the local user split out.

    `self_keys` are folded names of the local user; those never name a
    remote word. Built once per transcript; lookups use bisect so a long
    call with tens of thousands of words stays fast.
    """

    def __init__(self, events, keys):
        self.events = sorted(events or [], key=lambda event: event["t"])
        self.keys = set(keys)
        id_labels = _id_labels(self.events)
        self.starts = []
        self.spans = []  # (begin, finish, remote names, self active)
        self.span_events = []  # the sample behind each span, same order
        self.blind = []  # (begin, finish) samples with no tiles visible
        for index, event in enumerate(self.events):
            begin = float(event["t"])
            if index + 1 < len(self.events):
                finish = min(float(self.events[index + 1]["t"]), begin + SAMPLE_COVER_SECONDS)
            else:
                finish = begin + SAMPLE_COVER_SECONDS
            if finish <= begin:
                finish = begin + 0.01
            if event.get("tiles_visible") is False:
                # The extension says Meet showed no tiles: nothing is known
                # about who spoke. Kept only for the participant list.
                self.blind.append((begin, finish))
                continue
            names = []
            self_active = bool(event.get("self_active"))
            for name in event.get("active") or []:
                if self.is_self(name):
                    self_active = True
                elif name not in names:
                    names.append(name)
            for ident in event.get("active_ids") or []:
                label = id_labels.get(ident) or ""
                if label and not self.is_self(label) and label not in names:
                    names.append(label)
            self.starts.append(begin)
            self.spans.append((begin, finish, tuple(names), self_active))
            self.span_events.append(event)
        self.captions = self._caption_intervals()
        self.caption_starts = [item[0] for item in self.captions]
        self.remote_people = self._remote_people()
        self.exclusive = [span for span in self.spans if len(span[2]) == 1]
        self.exclusive_mids = [(span[0] + span[1]) / 2.0 for span in self.exclusive]

    def is_self(self, name):
        return fold_name(name) in self.keys

    def gaps(self, until):
        """Stretches up to `until` seconds with no usable Meet sample.

        Usable means the extension saw participant tiles. Before the first
        sample, between samples more than GAP_MIN_SECONDS apart, and after
        the last one, Meet said nothing about who was speaking.
        """
        out = []
        cursor = 0.0
        for begin, finish, _names, _self in self.spans:
            if begin - cursor >= GAP_MIN_SECONDS:
                out.append((cursor, begin))
            cursor = max(cursor, finish)
        if until - cursor >= GAP_MIN_SECONDS:
            out.append((cursor, float(until)))
        self._gaps = out
        self._gap_starts = [gap[0] for gap in out]
        return out

    def in_gap(self, start, end):
        """True when [start, end) lies mostly inside a gap (call `gaps` first)."""
        gaps = getattr(self, "_gaps", None)
        if not gaps:
            return False
        middle = (float(start) + float(end)) / 2.0
        index = bisect.bisect_right(self._gap_starts, middle) - 1
        return index >= 0 and gaps[index][0] <= middle < gaps[index][1]

    def shifted(self, seconds):
        """A copy with every sample moved earlier by `seconds`."""
        moved = []
        for event in self.events:
            item = dict(event)
            item["t"] = float(event["t"]) - float(seconds)
            moved.append(item)
        return MeetTimeline(moved, self.keys)

    def _caption_intervals(self):
        """(start, end, speaker) owned by the remote caption speaker at that time."""
        raw = []
        last_text = {}
        for event, (begin, finish, _names, _self) in zip(self.span_events, self.spans):
            explicit = clean_name(event.get("caption_speaker") or "")
            if explicit:
                if not self.is_self(explicit):
                    raw.append((begin, finish, explicit))
                for caption in event.get("captions") or []:
                    last_text[caption.get("speaker")] = caption.get("text")
                continue
            changed = []
            for caption in event.get("captions") or []:
                speaker = caption.get("speaker") or ""
                text = caption.get("text") or ""
                if not speaker or not text:
                    continue
                if last_text.get(speaker) != text and speaker not in changed:
                    changed.append(speaker)
                last_text[speaker] = text
            if len(changed) == 1 and not self.is_self(changed[0]):
                raw.append((begin, finish, changed[0]))
        merged = []
        for begin, finish, speaker in raw:
            if merged and merged[-1][2] == speaker and begin <= merged[-1][1] + 0.35:
                merged[-1] = (merged[-1][0], max(merged[-1][1], finish), speaker)
            else:
                merged.append((begin, finish, speaker))
        return merged

    def _remote_people(self):
        names = []
        folded = set()
        for event in self.events:
            seen = list(event.get("participants") or []) + list(event.get("active") or [])
            seen += [caption.get("speaker") for caption in event.get("captions") or []]
            for name in seen:
                key = fold_name(name)
                if name and key not in self.keys and key not in folded:
                    folded.add(key)
                    names.append(name)
        for _begin, _finish, spoken, _self in self.spans:
            for name in spoken:
                key = fold_name(name)
                if key not in folded:
                    folded.add(key)
                    names.append(name)
        return names

    def _overlapping(self, starts, items, start, end):
        index = max(0, bisect.bisect_right(starts, start) - 1)
        while index < len(items):
            item = items[index]
            if item[0] >= end:
                break
            if item[1] > start:
                yield item
            index += 1

    def caption_at(self, start, end):
        totals = {}
        for begin, finish, speaker in self._overlapping(self.caption_starts, self.captions, start, end):
            totals[speaker] = totals.get(speaker, 0.0) + min(end, finish) - max(start, begin)
        return _dominant(totals)

    def active_at(self, start, end):
        totals = {}
        for begin, finish, names, _self in self._overlapping(self.starts, self.spans, start, end):
            if not names:
                continue
            share = (min(end, finish) - max(start, begin)) / float(len(names))
            for name in names:
                totals[name] = totals.get(name, 0.0) + share
        return _dominant(totals)

    def self_active_share(self, start, end):
        """(fraction of [start, end) Meet showed the local user, ... a remote person)."""
        span = max(end - start, 0.01)
        mine = theirs = 0.0
        for begin, finish, names, self_active in self._overlapping(self.starts, self.spans, start, end):
            overlap = min(end, finish) - max(start, begin)
            if self_active:
                mine += overlap
            if names:
                theirs += overlap
        return mine / span, theirs / span

    def nearest_speaker(self, moment, limit=NEAREST_SPEAKER_SECONDS):
        if not self.exclusive:
            return ""
        index = bisect.bisect_left(self.exclusive_mids, moment)
        best = ""
        distance = limit
        for candidate in (index - 1, index):
            if 0 <= candidate < len(self.exclusive):
                begin, finish, names, _self = self.exclusive[candidate]
                gap = 0.0 if begin <= moment <= finish else min(abs(moment - begin), abs(moment - finish))
                if gap <= distance:
                    distance = gap
                    best = names[0]
        return best

    def remote_name(self, start, end):
        """Name for one remote word, or "" when Meet does not say."""
        return self.remote_name_rule(start, end)[0]

    def remote_name_rule(self, start, end):
        """`(name, rule)` for one remote word. `rule` says where the name came from."""
        name = self.caption_at(start, end)
        if name:
            return name, "caption"
        if self.in_gap(start, end):
            # Meet showed nothing. With one other person it can only be them.
            if len(self.remote_people) == 1:
                return self.remote_people[0], "only-remote"
            return UNKNOWN, "no-tiles"
        name = self.active_at(start - 0.2, end + 0.2)
        if name:
            return name, "highlight"
        if len(self.remote_people) == 1:
            return self.remote_people[0], "only-remote"
        name = self.nearest_speaker((start + end) / 2.0)
        return name, ("nearest-highlight" if name else "none")

    def blind_seconds(self):
        return sum(finish - begin for begin, finish in self.blind)

    def highlight_shares(self):
        """Share of samples with exactly one remote highlight, and with the local user's."""
        total = len(self.spans)
        if not total:
            return 0.0, 0.0
        single = sum(1 for span in self.spans if len(span[2]) == 1)
        mine = sum(1 for span in self.spans if span[3])
        return single / float(total), mine / float(total)

    def mixed_name(self, start, end, self_label):
        """Name for a word in a single mixed recording (local user included)."""
        mine, theirs = self.self_active_share(start - 0.2, end + 0.2)
        if mine > 0 and mine >= theirs:
            return self_label
        return self.remote_name(start, end)


def _dominant(totals):
    """The one name clearly ahead of the rest, else ""."""
    if not totals:
        return ""
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    name, best = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    if best <= 0.02 or (second and best < 2.0 * second):
        return ""
    return name


def detect_self_by_audio(timeline, self_envelope, others_envelope, hz=ALIGN_HZ):
    """Meet name whose speaking highlight matches the microphone, not the remote track.

    Used only when no Meet name matched self_name / self_aliases. The local
    user is the one person Meet highlights while the remote track is quiet.
    Returns "" unless exactly one name fits clearly.
    """
    np = _numpy()
    if np is None or self_envelope is None or others_envelope is None:
        return ""
    mic = _speech_mask(self_envelope)
    remote = _speech_mask(others_envelope)
    frames = min(mic.size, remote.size)
    scores = {}
    for begin, finish, names, _self in timeline.spans:
        lo = int(max(0.0, begin) * hz)
        hi = min(frames, int(finish * hz))
        if hi <= lo:
            continue
        for name in names:
            entry = scores.setdefault(name, [0, 0.0, 0.0])
            entry[0] += hi - lo
            entry[1] += float(mic[lo:hi].sum())
            entry[2] += float(remote[lo:hi].sum())
    candidates = []
    remote_rates = {}
    for name, (count, on_mic, on_remote) in scores.items():
        if count < 20 * hz:
            continue
        remote_rates[name] = on_remote / count
        if on_mic / count >= 0.4 and on_remote / count <= 0.25:
            candidates.append(name)
    if len(candidates) != 1:
        return ""
    picked = candidates[0]
    others = [rate for name, rate in remote_rates.items() if name != picked]
    if others and min(others) < 2.0 * remote_rates[picked] + 0.1:
        return ""
    return picked


# --- alignment --------------------------------------------------------------


def _best_lag(reference, moving, max_lag):
    """Lag L (frames) maximising corr(reference[n], moving[n + L]), and that correlation."""
    np = _numpy()
    n = min(reference.size, moving.size)
    a = reference[:n].astype(np.float64)
    b = moving[:n].astype(np.float64)
    best = (0, 0.0)
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            x = a[: n - lag]
            y = b[lag:]
        else:
            x = a[-lag:]
            y = b[: n + lag]
        if x.size < 10 * ALIGN_HZ:
            continue
        x = x - x.mean()
        y = y - y.mean()
        denom = float(np.linalg.norm(x) * np.linalg.norm(y))
        if denom <= 0:
            continue
        value = float(np.dot(x, y)) / denom
        if value > best[1]:
            best = (lag, value)
    return best


BLEED_HZ = 50


def _fine_structure(envelope, hz):
    """Log envelope minus its 1 s moving average: syllables, not turn-taking."""
    np = _numpy()
    log = np.log1p(envelope.astype(np.float64))
    width = max(1, int(hz))
    kernel = np.ones(width) / width
    return log - np.convolve(log, kernel, mode="same")


def measure_track_lag(self_path, others_path, hz=BLEED_HZ):
    """`(lag_seconds, correlation, sharpness)` of the remote track against the mic.

    Speaker bleed puts the remote waveform into the microphone, so the two
    tracks share syllable-level structure at exactly one lag. Turn-taking
    (people alternating) also correlates, but only broadly; requiring a
    sharp peak at syllable resolution keeps that from being read as a lag.
    Returns `(0.0, corr, sharpness)` when there is no clear bleed.
    """
    np = _numpy()
    if np is None:
        return 0.0, 0.0, 0.0
    mic = track_envelope(self_path, hz)
    remote = track_envelope(others_path, hz)
    if mic is None or remote is None:
        return 0.0, 0.0, 0.0
    n = min(mic.size, remote.size)
    if n < 20 * hz:
        return 0.0, 0.0, 0.0
    a = _fine_structure(mic[:n], hz)
    b = _fine_structure(remote[:n], hz)
    max_lag = int(ALIGN_MAX_LAG_SECONDS * hz)
    size = 1
    while size < 2 * n:
        size *= 2
    a = (a - a.mean()) / (a.std() or 1.0)
    b = (b - b.mean()) / (b.std() or 1.0)
    spectrum = np.fft.irfft(np.conj(np.fft.rfft(a, size)) * np.fft.rfft(b, size), size)
    lags = np.concatenate([np.arange(0, max_lag + 1), np.arange(-max_lag, 0)])
    values = np.concatenate([spectrum[: max_lag + 1], spectrum[size - max_lag :]])
    overlap = n - np.abs(lags)
    corr = values / np.maximum(overlap, 1)
    best = int(np.argmax(corr))
    peak = float(corr[best])
    lag = int(lags[best])
    away = np.abs(lags - lag) > int(0.5 * hz)
    rest = float(np.max(np.abs(corr[away]))) if away.any() else 0.0
    sharpness = peak / rest if rest > 0 else float("inf")
    if peak >= TRACK_LAG_MIN_CORRELATION and sharpness >= TRACK_LAG_MIN_SHARPNESS:
        return lag / float(hz), peak, sharpness
    return 0.0, peak, sharpness


def _indicator(timeline, frames, hz, want_self):
    np = _numpy()
    out = np.zeros(frames, dtype=np.float32)
    for begin, finish, names, self_active in timeline.spans:
        if (self_active if want_self else bool(names)):
            lo = int(max(0.0, begin) * hz)
            hi = min(frames, int(finish * hz))
            if hi > lo:
                out[lo:hi] = 1.0
    return out


def estimate_alignment(self_path, others_path, timeline, hz=ALIGN_HZ):
    """`(remote_track_lag, meet_timeline_lag, details)` in seconds.

    remote_track_lag: how late audio-others.wav runs against the microphone
    (`measure_track_lag`). With headphones there is no bleed and it stays 0.

    meet_timeline_lag: how late the Meet speaking highlights run against the
    corrected remote audio (and the local user's highlight against the mic).
    """
    np = _numpy()
    details = {}
    if np is None:
        return 0.0, 0.0, {"reason": "numpy unavailable"}
    max_lag = int(ALIGN_MAX_LAG_SECONDS * hz)
    track_lag = 0.0
    if self_path and others_path:
        track_lag, corr, sharpness = measure_track_lag(self_path, others_path)
        details["remote_track_correlation"] = round(corr, 3)
        details["remote_track_sharpness"] = round(min(sharpness, 99.0), 2)
    self_envelope = track_envelope(self_path, hz) if self_path else None
    others_envelope = track_envelope(others_path, hz) if others_path else None
    timeline_lag = 0.0
    if timeline is not None and timeline.spans:
        candidates = []
        if others_envelope is not None:
            shift = int(round(track_lag * hz))
            remote = _speech_mask(others_envelope)
            remote = remote[shift:] if shift >= 0 else np.concatenate([np.zeros(-shift, dtype=np.float32), remote])
            lag, corr = _best_lag(remote, _indicator(timeline, remote.size, hz, False), max_lag)
            details["remote_highlight_correlation"] = round(corr, 3)
            candidates.append((corr, lag))
        if self_envelope is not None:
            mic = _speech_mask(self_envelope)
            indicator = _indicator(timeline, mic.size, hz, True)
            if indicator.sum() >= 10 * hz:
                lag, corr = _best_lag(mic, indicator, max_lag)
                details["self_highlight_correlation"] = round(corr, 3)
                candidates.append((corr, lag))
        if candidates:
            corr, lag = max(candidates)
            if corr >= TIMELINE_LAG_MIN_CORRELATION:
                timeline_lag = lag / float(hz)
    return track_lag, timeline_lag, details


def _shift_segments(segments, seconds):
    if not seconds:
        return segments
    moved = []
    for segment in segments or []:
        item = dict(segment)
        item["start"] = float(segment.get("start", 0.0)) - seconds
        item["end"] = float(segment.get("end", item["start"])) - seconds
        if segment.get("words"):
            words = []
            for word in segment["words"]:
                entry = dict(word)
                entry["start"] = float(word.get("start", item["start"])) - seconds
                entry["end"] = float(word.get("end", entry["start"])) - seconds
                words.append(entry)
            item["words"] = words
        moved.append(item)
    return moved


# --- words, bleed, turns ----------------------------------------------------


def _tokens(text):
    return re.findall(r"[a-z0-9']+", clean_text(text).lower().replace("-", " "))


def _words_of(segment):
    """Timed words of a Whisper segment (one pseudo-word when there are none)."""
    words = []
    for word in segment.get("words") or []:
        text = clean_text(word.get("text") or word.get("word"))
        if not text:
            continue
        words.append(
            {
                "start": float(word.get("start", segment.get("start", 0.0))),
                "end": float(word.get("end", segment.get("end", 0.0))),
                "text": text,
            }
        )
    if words:
        return words
    text = clean_text(segment.get("text"))
    if not text:
        return []
    start = float(segment.get("start", 0.0))
    return [{"start": start, "end": float(segment.get("end", start)), "text": text}]


def remove_bleed(self_segments, remote_words, timeline=None, evidence=None, removed_log=None):
    """Microphone words with the remote words that are not repeats of them.

    `remote_words` are the (time-corrected) remote track's words. A run of
    at least BLEED_MIN_RUN microphone words that appears, in order, among
    the remote words within a couple of seconds is speaker bleed. A run of
    two counts too while Meet shows a remote person, not the local user,
    speaking. Returns `(kept_words, removed_count)`.

    `evidence` says whether echo was measured between the two tracks:

    * False: measured, and there is none (headphones). Nothing is removed.
      Whatever the microphone heard, the local user said.
    * None: not measured. Only word-for-word repeats are removed.
    * True: echo is present. Repeats are removed, and so are microphone
      words spoken while Meet showed only a remote person talking.

    Every removed word is appended to `removed_log` (when given) with the
    rule that removed it, so a deletion can be checked and undone.
    """
    kept = []
    if evidence is False:
        for segment in self_segments or []:
            kept.extend(_words_of(segment))
        return kept, 0
    use_timeline = timeline is not None and evidence is True
    remote_words = sorted(remote_words or [], key=lambda word: float(word["start"]))
    remote_starts = [float(word["start"]) for word in remote_words]
    removed = 0

    def _log(words, rule):
        if removed_log is None:
            return
        for word in words:
            removed_log.append(
                {
                    "start": round(float(word["start"]), 3),
                    "end": round(float(word["end"]), 3),
                    "text": word["text"],
                    "rule": rule,
                }
            )

    for segment in self_segments or []:
        words = _words_of(segment)
        if not words:
            continue
        seg_start = words[0]["start"]
        seg_end = words[-1]["end"]
        lo = bisect.bisect_left(remote_starts, seg_start - BLEED_WINDOW_SECONDS)
        hi = bisect.bisect_right(remote_starts, seg_end + BLEED_WINDOW_SECONDS)
        theirs = []
        theirs_at = []
        for word in remote_words[lo:hi]:
            for token in _tokens(word.get("text") or word.get("word")):
                theirs.append(token)
                theirs_at.append(float(word["start"]))
        mine = []
        owner = []
        for index, word in enumerate(words):
            for token in _tokens(word["text"]):
                mine.append(token)
                owner.append(index)
        bleed = set()
        if mine and theirs:
            matcher = SequenceMatcher(None, mine, theirs, autojunk=False)
            for block in matcher.get_matching_blocks():
                if not block.size:
                    continue
                # An echo arrives with the original, not many seconds away.
                # Without this, the same phrase said at the other end of a
                # long sentence counted as a repeat.
                apart = abs(float(words[owner[block.a]]["start"]) - theirs_at[block.b])
                if apart > BLEED_WINDOW_SECONDS:
                    continue
                if block.size >= BLEED_MIN_RUN:
                    bleed.update(owner[block.a : block.a + block.size])
                elif block.size == 2 and use_timeline:
                    first = words[owner[block.a]]
                    last = words[owner[block.a + 1]]
                    mine_share, theirs_share = timeline.self_active_share(first["start"], last["end"])
                    if theirs_share > 0.5 and mine_share == 0:
                        bleed.update(owner[block.a : block.a + 2])
        survivors = [word for index, word in enumerate(words) if index not in bleed]
        _log([word for index, word in enumerate(words) if index in bleed], "repeats-remote")
        # A remainder of one or two stray words between bleed is Whisper
        # noise from the same echo, not something the user said.
        if bleed and (len(survivors) < 2 or len(survivors) < 0.25 * len(words)):
            _log(survivors, "stray-between-repeats")
            removed += len(words)
            continue
        if use_timeline:
            checked = []
            for word in survivors:
                if _echo_by_timeline(word, timeline, remote_words, remote_starts):
                    _log([word], "remote-highlighted")
                else:
                    checked.append(word)
            survivors = _drop_uncovered_fragments(
                checked, timeline, remote_words, remote_starts, on_drop=lambda run: _log(run, "fragment-no-tiles")
            )
        removed += len(words) - len(survivors)
        kept.extend(survivors)
    return kept, removed


UNCOVERED_FRAGMENT_WORDS = 4


def _remote_overlaps(start, end, remote_words, remote_starts, slack=0.2):
    index = bisect.bisect_left(remote_starts, start - BLEED_WINDOW_SECONDS)
    while index < len(remote_words) and remote_starts[index] <= end + slack:
        if float(remote_words[index]["end"]) >= start - slack:
            return True
        index += 1
    return False


def _drop_uncovered_fragments(words, timeline, remote_words, remote_starts, on_drop=None):
    """Short mic fragments inside remote speech, where Meet sent no samples.

    When the extension goes quiet mid-call (layout change, hidden tiles) the
    highlight check above cannot run. A run of at most a few mic words, every
    one of them while the remote track is talking, is then leftover echo.
    Longer runs are kept: they are more likely you talking over someone.
    """
    if not words:
        return words
    runs = [[words[0]]]
    for word in words[1:]:
        if float(word["start"]) - float(runs[-1][-1]["end"]) <= TURN_GAP_SECONDS:
            runs[-1].append(word)
        else:
            runs.append([word])
    kept = []
    for run in runs:
        start, end = float(run[0]["start"]), float(run[-1]["end"])
        uncovered = timeline.in_gap(start, end)
        if (
            uncovered
            and len(run) <= UNCOVERED_FRAGMENT_WORDS
            and all(_remote_overlaps(float(w["start"]), float(w["end"]), remote_words, remote_starts) for w in run)
        ):
            if on_drop is not None:
                on_drop(run)
            continue
        kept.extend(run)
    return kept


def _echo_by_timeline(word, timeline, remote_words, remote_starts):
    """A microphone word Meet says you were not speaking, while the remote side was.

    Whisper often hears the echo differently from the clean remote track
    ("the beady" for "the BD pipeline"), so the wording does not match. Meet's
    highlight still says who talked: you were silent, a remote person was
    speaking, and the remote track has words at that moment.
    """
    start, end = float(word["start"]), float(word["end"])
    mine, theirs = timeline.self_active_share(start - 0.3, end + 0.3)
    if mine > 0 or theirs < 0.6:
        return False
    index = bisect.bisect_left(remote_starts, start - BLEED_WINDOW_SECONDS)
    while index < len(remote_words) and remote_starts[index] <= end + 0.5:
        other = remote_words[index]
        if float(other["end"]) >= start - 0.5:
            return True
        index += 1
    return False


def name_remote_words(remote_segments, timeline, fallback, report=None):
    """Every remote word with a speaker. Highlight flicker is smoothed out.

    `report`, when given, receives how many words each rule named.
    """
    words = []
    for segment in remote_segments or []:
        words.extend(_words_of(segment))
    words.sort(key=lambda word: word["start"])
    first = []
    for word in words:
        if timeline is not None:
            name, rule = timeline.remote_name_rule(word["start"], word["end"])
        else:
            name, rule = "", "none"
        word["speaker"] = name or fallback
        word["rule"] = rule
        first.append(word["speaker"])
    words = smooth_speakers(words)
    counts = {}
    for word, before in zip(words, first):
        if word["speaker"] != before:
            word["rule"] = "neighbour"
        counts[word["rule"]] = counts.get(word["rule"], 0) + 1
    if report is not None:
        report["remote_words"] = len(words)
        report["remote_words_by_rule"] = dict(sorted(counts.items()))
    return words


def smooth_speakers(words, flicker_seconds=FLICKER_SECONDS, flicker_words=FLICKER_WORDS):
    """Short runs between other speakers take a neighbour's name."""
    if len(words) < 3:
        return words
    runs = []
    for index, word in enumerate(words):
        if runs and runs[-1][0] == word["speaker"]:
            runs[-1][2] = index
        else:
            runs.append([word["speaker"], index, index])
    changed = True
    while changed and len(runs) > 2:
        changed = False
        for position in range(len(runs)):
            name, first, last = runs[position]
            duration = words[last]["end"] - words[first]["start"]
            count = last - first + 1
            if name == UNKNOWN:
                continue  # never filled in from a neighbouring name
            generic = name in (REMOTE, THEM)
            if not generic and (duration > flicker_seconds or count > flicker_words):
                continue
            before = runs[position - 1] if position > 0 else None
            after = runs[position + 1] if position + 1 < len(runs) else None
            if before and before[0] == UNKNOWN:
                before = None
            if after and after[0] == UNKNOWN:
                after = None
            if not before and not after:
                continue
            if before and after and before[0] == after[0]:
                if generic and duration > GENERIC_BRIDGE_SECONDS:
                    continue
                target = before[0]
            elif generic:
                if duration > GENERIC_EDGE_SECONDS or count > GENERIC_EDGE_WORDS:
                    continue
                # Unattributed words take the side that is a real name, if any.
                options = [run for run in (before, after) if run and run[0] not in (REMOTE, THEM)]
                if not options:
                    continue
                target = max(options, key=lambda run: run[2] - run[1])[0]
            else:
                options = [run for run in (before, after) if run]
                target = max(options, key=lambda run: run[2] - run[1])[0]
            if target == name:
                continue
            runs[position][0] = target
            changed = True
        merged = []
        for run in runs:
            if merged and merged[-1][0] == run[0]:
                merged[-1][2] = run[2]
            else:
                merged.append(run)
        runs = merged
    for name, first, last in runs:
        for index in range(first, last + 1):
            words[index]["speaker"] = name
    return words


def group_turns(tokens, gap=TURN_GAP_SECONDS):
    """Build one turn per track and speaker, then order the turns by time.

    Someone else talking does not split a sentence. A turn breaks only when
    that same speaker on that same track has been silent for longer than
    `gap`. A short interjection from the other person stays its own line, and
    the sentence underneath stays intact.
    """
    buckets = {}
    for token in tokens or []:
        key = (token.get("track") or "", token.get("speaker") or "")
        buckets.setdefault(key, []).append(token)
    groups = []
    for items in buckets.values():
        items.sort(key=lambda item: (float(item["start"]), float(item["end"])))
        current = None
        for token in items:
            start = float(token["start"])
            end = float(token["end"])
            if current is not None and start - float(current["end"]) <= gap:
                current["end"] = max(float(current["end"]), end)
                current["text"] = (current["text"] + " " + token["text"]).strip()
                continue
            current = {
                "start": start,
                "end": end,
                "text": token["text"],
                "speaker": token.get("speaker") or "",
                "track": token.get("track") or "",
            }
            groups.append(current)
    groups.sort(
        key=lambda item: (item["start"], 0 if item.get("track") == "self" else 1, item["end"])
    )
    return groups


_ASSUME_ECHO = object()


def align_tracks(
    self_segments,
    remote_segments,
    events,
    self_label,
    self_aliases=(),
    timeline=None,
    bleed_evidence=_ASSUME_ECHO,
    report=None,
    removed_log=None,
):
    """Label microphone words `self_label` and remote words from Meet.

    Returns `(turns, bleed_removed)`. `bleed_evidence` (True, False or None)
    is passed to `remove_bleed`. Callers that leave it out get the earlier
    behaviour: echo is assumed when Meet samples exist.
    """
    self_label = clean_name(self_label) or "You"
    if timeline is None:
        timeline = MeetTimeline(events, self_keys(events, self_label, self_aliases)) if events else None
    fallback = REMOTE if timeline is not None and len(timeline.remote_people) > 1 else THEM
    if timeline is not None and len(timeline.remote_people) == 1:
        fallback = timeline.remote_people[0]
    if timeline is not None:
        timeline.gaps(_last_word_end(self_segments, remote_segments))
    remote_words = name_remote_words(remote_segments, timeline, fallback, report=report)
    if bleed_evidence is _ASSUME_ECHO:
        bleed_evidence = True if timeline is not None else None
    self_words, removed = remove_bleed(
        self_segments, remote_words, timeline, evidence=bleed_evidence, removed_log=removed_log
    )
    tokens = []
    for word in self_words:
        tokens.append(dict(word, speaker=self_label, track="self"))
    for word in remote_words:
        token = dict(word, track="others")
        token.pop("rule", None)
        tokens.append(token)
    return _with_gap_markers(group_turns(tokens), timeline), removed


def _last_word_end(*segment_lists):
    end = 0.0
    for segments in segment_lists:
        for segment in segments or []:
            for word in _words_of(segment):
                end = max(end, float(word["end"]))
    return end


def gap_marker_texts(start, end):
    return (
        "--- Speaker names unavailable from {0} to {1}: Meet showed no participant tiles "
        "(tab switched, someone presenting, or a layout change). Other participants' lines "
        "until then are labeled Unknown. ---".format(format_timestamp(start), format_timestamp(end)),
        "--- Speaker names available again ---",
    )


def _with_gap_markers(turns, timeline):
    """Insert a line where Meet names stopped and where they came back.

    Only for gaps in which some remote line actually became Unknown. On a
    call with one other person nothing is lost, so no marker is added.
    """
    if timeline is None or not getattr(timeline, "_gaps", None):
        return turns
    out = list(turns)
    for start, end in timeline._gaps:
        if not any(
            turn.get("speaker") == UNKNOWN and start <= float(turn["start"]) < end for turn in turns
        ):
            continue
        lost, back = gap_marker_texts(start, end)
        out.append({"start": start, "end": start, "text": lost, "speaker": "", "track": MARKER_TRACK})
        out.append({"start": end, "end": end, "text": back, "speaker": "", "track": MARKER_TRACK})
    out.sort(key=lambda item: (item["start"], 0 if item.get("track") == MARKER_TRACK else 1, item["end"]))
    return out


def align_mixed(segments, events, self_label, self_aliases=()):
    """Label a single mixed recording from the Meet timeline (self included)."""
    self_label = choose_self_label(self_label, events)
    timeline = MeetTimeline(events, self_keys(events, self_label, self_aliases))
    timeline.gaps(_last_word_end(segments))
    fallback = REMOTE if len(timeline.remote_people) > 1 else THEM
    tokens = []
    for segment in segments or []:
        for word in _words_of(segment):
            name = timeline.mixed_name(word["start"], word["end"], self_label) or fallback
            tokens.append(dict(word, speaker=name, track="mix"))
    return _with_gap_markers(group_turns(smooth_speakers(tokens)), timeline)


# --- output -----------------------------------------------------------------


def format_timestamp(seconds):
    seconds = max(0.0, float(seconds))
    minutes = int(seconds // 60)
    remain = int(seconds % 60)
    return f"{minutes:02d}:{remain:02d}"


def render_transcript(segments, labeled=True):
    """`[MM:SS] Name: text` lines. Unlabeled lines omit the name."""
    lines = []
    for segment in segments or []:
        text = clean_text(segment.get("text"))
        if not text:
            continue
        stamp = format_timestamp(segment.get("start", 0.0))
        speaker = clean_name(segment.get("speaker"))
        if labeled and speaker:
            lines.append(f"[{stamp}] {speaker}: {text}")
        else:
            lines.append(f"[{stamp}] {text}")
    return "\n".join(lines)


def _is_generic(name):
    return name in ("", THEM, REMOTE, UNKNOWN, UNATTRIBUTED) or str(name).startswith("Speaker ")


def participant_list(self_label, segments, timeline=None):
    """self label first, then who Meet listed, then anyone else who spoke."""
    self_label = clean_name(self_label) or "You"
    names = [self_label]
    folded = {fold_name(self_label)}
    candidates = list(timeline.remote_people) if timeline is not None else []
    candidates += [segment.get("speaker") for segment in segments or []]
    for name in candidates:
        key = fold_name(name)
        if not name or _is_generic(name) or key in folded:
            continue
        if timeline is not None and timeline.is_self(name):
            continue
        folded.add(key)
        names.append(name)
    return names


def classify_source(segments, timeline, used_tracks, used_mix, self_label=""):
    named = [
        segment.get("speaker")
        for segment in segments or []
        if not _is_generic(segment.get("speaker")) and segment.get("speaker") != self_label
    ]
    if named and timeline is not None:
        return "meet"
    if used_tracks:
        return "tracks"
    if used_mix:
        return "mix"
    return "plain"


def build_document(segments, events, self_label, source, timeline=None, alignment=None):
    rounded = []
    for segment in segments or []:
        rounded.append(
            {
                "start": round(float(segment["start"]), 3),
                "end": round(float(segment["end"]), 3),
                "speaker": segment.get("speaker") or ("" if segment.get("track") == MARKER_TRACK else THEM),
                "text": clean_text(segment.get("text")),
                "track": segment.get("track") or "",
            }
        )
    document = {
        "schema_version": TRANSCRIPT_SCHEMA_VERSION,
        "self_name": self_label,
        "meet_self_name": meet_self_name(events) or None,
        "participants": participant_list(self_label, rounded, timeline),
        "speaker_source": source,
        "limits": list(SPEAKER_LIMITS),
        "segments": rounded,
    }
    if alignment:
        document["alignment"] = alignment
    gaps = getattr(timeline, "_gaps", None) if timeline is not None and events else None
    if gaps:
        # Where Meet said nothing about who spoke (see gap markers in the text).
        document["meet_gaps"] = [{"start": round(a, 3), "end": round(b, 3)} for a, b in gaps]
    status = caption_status(events)
    if status:
        document["captions"] = status
    return document


def speaker_webhook_fields(folder):
    """Fields added to the webhook body. Empty when there is no transcript.json."""
    path = os.path.join(folder, TRANSCRIPT_JSON)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(document, dict):
        return {}
    speakers = []
    for segment in document.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        try:
            start = float(segment.get("start"))
            end = float(segment.get("end"))
        except (TypeError, ValueError):
            continue
        speakers.append(
            {
                "start": round(start, 3),
                "end": round(end, 3),
                "speaker": segment.get("speaker") or ("" if segment.get("track") == MARKER_TRACK else THEM),
                "text": clean_text(segment.get("text")),
            }
        )
    participants = document.get("participants")
    if not isinstance(participants, list):
        participants = []
    participants = [clean_name(name) for name in participants if clean_name(name)]
    fields = {
        "self_name": clean_name(document.get("self_name")) or "You",
        "participants": participants,
        "speakers": speakers,
    }
    source = document.get("speaker_source")
    if source:
        fields["speaker_source"] = str(source)
    if document.get("warning"):
        fields["warning"] = str(document["warning"])
    return fields


def record_session_roster(folder, timeline, captions=""):
    """Write who Meet showed (other than the local user) and the caption state."""
    if timeline is None:
        return
    from meeting_notes.session import read_status, update_status

    status = read_status(folder) or {}
    merged = []
    for name in list(status.get("meet_participants") or []) + list(timeline.remote_people):
        text = clean_name(name)
        if text and not timeline.is_self(text) and fold_name(text) not in {fold_name(n) for n in merged}:
            merged.append(text)
    changes = {"meet_participants": merged}
    if captions in ("on", "off"):
        changes["captions_enabled"] = captions == "on"
    try:
        update_status(folder, changes)
    except OSError:
        pass


# --- entry point ------------------------------------------------------------


def _existing_track(folder, name):
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        return None
    try:
        if os.path.getsize(path) <= 44:
            return None
    except OSError:
        return None
    if not track_has_speech(path):
        return None
    return path


def _audio_start_epoch(folder):
    try:
        with open(os.path.join(folder, "status.json"), "r", encoding="utf-8") as handle:
            value = json.load(handle).get("audio_start_epoch")
        return float(value) if value is not None else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _track_stamp(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return [int(info.st_size), int(info.st_mtime)]


def load_words_cache(folder, paths, roles):
    """Whisper's per-track words from an earlier run on the same audio, or None."""
    try:
        with open(os.path.join(folder, WORDS_CACHE), "r", encoding="utf-8") as handle:
            cache = json.load(handle)
    except (OSError, ValueError):
        return None
    tracks = cache.get("tracks") if isinstance(cache, dict) else None
    if not isinstance(tracks, dict):
        return None
    out = []
    for path, role in zip(paths, roles):
        entry = tracks.get(role)
        if not isinstance(entry, dict) or entry.get("file") != _track_stamp(path):
            return None
        out.append(entry.get("segments") or [])
    return out


def save_words_cache(folder, paths, roles, detailed):
    """Keep what Whisper heard on each track, before any naming or echo removal.

    Naming rules change. With this file a session can be named again in
    seconds, and without running Whisper a second time.
    """
    tracks = {}
    for path, role, segments in zip(paths, roles, detailed):
        tracks[role] = {"file": _track_stamp(path), "segments": segments or []}
    try:
        from meeting_notes.atomic_io import atomic_write_json

        atomic_write_json(os.path.join(folder, WORDS_CACHE), {"schema_version": 1, "tracks": tracks})
    except Exception:
        pass


def _write_bleed_log(folder, removed_log, evidence, correlation):
    """What echo removal took out of the microphone track, and why."""
    path = os.path.join(folder, BLEED_LOG)
    try:
        from meeting_notes.atomic_io import atomic_write_json

        if not removed_log:
            if os.path.isfile(path):
                os.remove(path)
            return
        atomic_write_json(
            path,
            {
                "schema_version": 1,
                "echo_measured": evidence,
                "track_correlation": correlation,
                "removed": removed_log,
            },
        )
    except Exception:
        pass


def produce_transcript(
    folder,
    self_name,
    enabled,
    transcribe_plain,
    transcribe_paths,
    self_aliases=(),
    reuse_words=False,
):
    """Return `(text, document_or_none)`.

    With labeling off, or with nothing but a mixed file and no speaker log,
    the text is whatever `transcribe_plain` returns and the document is None.
    That keeps older sessions and the unlabeled config on the historical line
    format.
    """
    audio = os.path.join(folder, "audio.wav")
    if not enabled:
        return transcribe_plain(audio), None

    events = load_speaker_events(os.path.join(folder, SPEAKER_LOG), _audio_start_epoch(folder))
    self_path = _existing_track(folder, SELF_TRACK)
    others_path = _existing_track(folder, OTHERS_TRACK)
    others_raw = os.path.join(folder, OTHERS_TRACK)
    remote_capture_failed = bool(
        self_path
        and not others_path
        and os.path.isfile(others_raw)
        and track_is_digital_silence(others_raw)
    )

    if not (self_path or others_path):
        if events:
            detailed = transcribe_paths([audio])
            segments = detailed[0] if detailed else []
            self_label = choose_self_label(self_name, events)
            labeled = align_mixed(segments, events, self_label, self_aliases)
            timeline = MeetTimeline(events, self_keys(events, self_label, self_aliases))
            timeline.gaps(_last_word_end(segments))
            source = classify_source(labeled, timeline, used_tracks=False, used_mix=True, self_label=self_label)
            record_session_roster(folder, timeline, caption_status(events))
            document = build_document(labeled, events, self_label, source, timeline)
            return render_transcript(labeled, labeled=True), document
        return transcribe_plain(audio), None

    paths = []
    roles = []
    if self_path:
        paths.append(self_path)
        roles.append("self")
    if others_path:
        paths.append(others_path)
        roles.append("others")
    detailed = load_words_cache(folder, paths, roles) if reuse_words else None
    if detailed is None:
        detailed = transcribe_paths(paths)
        save_words_cache(folder, paths, roles, detailed)
    by_role = {role: segments or [] for role, segments in zip(roles, detailed)}
    skipped_tracks = [
        name
        for name, found in ((SELF_TRACK, self_path), (OTHERS_TRACK, others_path))
        if not found and os.path.isfile(os.path.join(folder, name))
    ]

    timeline = None
    alignment = None
    self_meet_name = ""
    # Echo between the tracks: None = not measured, False = measured, none.
    bleed_evidence = None
    correlation = None
    self_known = True
    if self_path and others_path and not events:
        _lag, correlation, _sharp = _safe_track_lag(self_path, others_path)
        if correlation is not None:
            bleed_evidence = correlation >= BLEED_EVIDENCE_CORRELATION
            alignment = {"remote_track_correlation": round(correlation, 3)}
    if events:
        keys = self_keys(events, self_name, self_aliases)
        timeline = MeetTimeline(events, keys)
        self_env = track_envelope(self_path) if self_path else None
        others_env = track_envelope(others_path) if others_path else None
        track_lag, timeline_lag, details = estimate_alignment(self_path, others_path, timeline)
        if timeline_lag:
            timeline = timeline.shifted(timeline_lag)
        if not any(fold_name(name) in keys for name in _all_meet_names(events)):
            # No Meet name matched self_name / self_aliases or the self flag.
            # Find the local user's tile from the audio instead.
            shift = int(round(track_lag * ALIGN_HZ))
            corrected = None
            if others_env is not None:
                corrected = others_env[shift:] if shift >= 0 else others_env
            found = detect_self_by_audio(timeline, self_env, corrected)
            if found:
                keys = set(keys) | {fold_name(found)}
                timeline = MeetTimeline(timeline.events, keys)
                self_meet_name = found
            else:
                # The local user's own tile is somewhere among the "remote"
                # people. Their highlight would then read as a remote person
                # speaking, and echo removal would delete their words.
                self_known = False
        else:
            for name in _all_meet_names(events):
                if fold_name(name) in keys and fold_name(name) != fold_name(self_name):
                    self_meet_name = name
                    break
        alignment = {
            "remote_track_lag_seconds": round(track_lag, 2),
            "meet_timeline_lag_seconds": round(timeline_lag, 2),
        }
        alignment.update(details)
        if self_meet_name:
            alignment["self_meet_name"] = self_meet_name
        by_role["others"] = _shift_segments(by_role.get("others"), track_lag)
        correlation = details.get("remote_track_correlation")
        if correlation is not None:
            bleed_evidence = correlation >= BLEED_EVIDENCE_CORRELATION
        if bleed_evidence and not self_known:
            bleed_evidence = None  # repeats only; no deletion by highlight
        alignment["self_tile_identified"] = self_known
        single, mine = timeline.highlight_shares()
        alignment["meet_samples"] = len(timeline.events)
        alignment["meet_samples_without_tiles"] = len(timeline.blind)
        alignment["single_remote_highlight_share"] = round(single, 3)
        alignment["self_highlight_share"] = round(mine, 3)

    self_label = choose_self_label(self_name, events, self_meet_name)
    if timeline is None:
        # No Meet samples (Slack Huddle, extension missing). A participant list
        # the user gave (`reprocess --participants`) with exactly one other
        # person names that side of a 1:1 call. Nothing else is inferred.
        listed = _listed_remote_people(folder, self_label, self_aliases)
        if len(listed) == 1:
            timeline = MeetTimeline(
                [{"t": 0.0, "participants": listed, "active": [], "captions": []}],
                self_keys([], self_label, self_aliases),
            )
    report = {}
    removed_log = []
    labeled, removed = align_tracks(
        by_role.get("self") or [],
        by_role.get("others") or [],
        events,
        self_label,
        self_aliases,
        timeline=timeline,
        bleed_evidence=bleed_evidence,
        report=report,
        removed_log=removed_log,
    )
    _write_bleed_log(folder, removed_log, bleed_evidence, correlation)
    if alignment is None:
        alignment = {}
    alignment["bleed_words_removed"] = removed
    alignment["echo_measured"] = bleed_evidence
    alignment.update(report)
    if skipped_tracks:
        # A track that exists but was too quiet to transcribe.
        alignment["tracks_skipped_as_silent"] = skipped_tracks
    source = classify_source(labeled, timeline, used_tracks=True, used_mix=False, self_label=self_label)
    if source == "meet" and not events:
        source = "participants"
    if remote_capture_failed:
        for segment in labeled:
            if segment.get("speaker") in (self_label, "", None):
                segment["speaker"] = UNATTRIBUTED
        source = "mic-only"
    if timeline is not None:
        record_session_roster(folder, timeline, caption_status(events))
    document = build_document(labeled, events, self_label, source, timeline, alignment)
    if remote_capture_failed:
        document["warning"] = MIC_ONLY_WARNING
        print("Warning: " + MIC_ONLY_WARNING, file=sys.stderr)
    return render_transcript(labeled, labeled=True), document


def _safe_track_lag(self_path, others_path):
    if _numpy() is None:
        return 0.0, None, 0.0
    try:
        return measure_track_lag(self_path, others_path)
    except Exception:
        return 0.0, None, 0.0


def _listed_remote_people(folder, self_label, self_aliases):
    try:
        with open(os.path.join(folder, "status.json"), "r", encoding="utf-8") as handle:
            listed = json.load(handle).get("meet_participants") or []
    except (OSError, ValueError, AttributeError):
        return []
    keys = self_keys([], self_label, self_aliases)
    people = []
    for name in listed:
        name = plausible_display_name(name)
        if name and fold_name(name) not in keys and name not in people:
            people.append(name)
    return people


def _all_meet_names(events):
    names = []
    for event in events or []:
        for name in list(event.get("participants") or []) + list(event.get("active") or []):
            if name and name not in names:
                names.append(name)
        if event.get("self") and event["self"] not in names:
            names.append(event["self"])
    return names
