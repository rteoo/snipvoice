"""Plan a two-sided meeting transcript from the microphone and system tracks.

Each side is transcribed from its own track, so a line keeps who said it and
two people talking at once do not garble each other. Through loudspeakers the
call also reaches the microphone, a little late and quieter than on its own
track; left alone it would be transcribed twice. Two checks remove it:

- before recognition, a microphone frame only counts as speech when it is at
  least half as loud as the loudest call audio around it;
- after recognition, the words a microphone chunk repeats from what the call
  said at the same moment are dropped.

The level rules and thresholds follow omarchy-meeting-recorder (MIT,
https://github.com/jankeesvw/omarchy-meeting-recorder), reworked to read each
track once as a stream instead of holding a whole meeting in memory.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re

from i18n import tr


FRAME_SECONDS = 0.03
# Padding keeps word edges; regions closer than the merge gap are one turn.
PAD_SECONDS = 0.3
MERGE_GAP_SECONDS = 0.8
# Echo trails the call by a few frames, and the gaps between the call's words
# would otherwise let it through in short bursts.
ECHO_AROUND_FRAMES = 3
MIN_OWN_RUN_FRAMES = 3
TARGET_LEVEL = 0.1
# Below about -50 dBFS there is no speech to find.
SILENT_LEVEL = 0.003
MIN_ACTIVE_LEVEL = 0.002
# Echo is recorded while the call speaks, so a microphone chunk is compared
# only with call chunks it shares this much time with, and only when both
# sides sounded at once for as long. Padding alone makes back-to-back turns
# overlap by 0.6 s; a reply that repeats the question is not compared.
MIN_ECHO_OVERLAP_SECONDS = 1.0
# ceiling: six words in a row matching the call is taken as echo even inside
# a longer sentence; "na quinta de manhã" is a reused phrase, not an echo.
# Tune against real loudspeaker recordings.
MIN_ECHO_RUN_WORDS = 6
# ceiling: two days of 30 ms frames (about 46 MB of levels per track). A
# timestamp beyond it is damage, not a meeting; raise only with a streaming
# percentile.
MAX_TIMELINE_SECONDS = 48 * 3600.0

TRACKS = ("microphone", "system")


@dataclass(frozen=True)
class Chunk:
    """One stretch of one track to recognize, in meeting-timeline seconds.

    ``call_seconds`` is how long the local voice and the call sounded at once
    inside a microphone chunk; echo can only have been recorded then.
    """

    track: str
    start: float
    end: float
    call_seconds: float = 0.0


def _numpy():
    # Deferred like the mixdown: app startup imports the meeting modules, but
    # analysis only runs once a recording is transcribed.
    import numpy

    return numpy


def measure_levels(events):
    """Return ``(levels, peak)`` for one track's ``(event, payload)`` stream.

    ``levels`` holds the RMS of each 30 ms frame on the meeting timeline;
    frames no audio covered (a pause, a device reopening) stay at zero, so both
    tracks share one clock.
    """
    np = _numpy()
    squares = np.zeros(4096)
    counts = np.zeros(4096)
    used = 0
    peak = 0.0
    for event, payload in events:
        rate, channels = event["rate"], event["channels"]
        data = np.frombuffer(payload, dtype="<f4")
        if data.size % channels:
            raise ValueError(tr("O bloco de áudio está incompleto."))
        mono = data.reshape(-1, channels).mean(axis=1, dtype=np.float64)
        if not mono.size:
            continue
        mono = np.where(np.isfinite(mono), mono, 0.0)
        end = event["timestamp"] + mono.size / rate
        if end > MAX_TIMELINE_SECONDS:
            raise ValueError(tr("Formato ou relógio de captura inválido."))
        index = ((event["timestamp"] + np.arange(mono.size) / rate) / FRAME_SECONDS).astype(np.int64)
        first, last = int(index[0]), int(index[-1])
        if last >= squares.size:
            size = max(last + 1, squares.size * 2)
            squares = np.concatenate([squares, np.zeros(size - squares.size)])
            counts = np.concatenate([counts, np.zeros(size - counts.size)])
        local = index - first
        squares[first:last + 1] += np.bincount(local, weights=mono * mono, minlength=last - first + 1)
        counts[first:last + 1] += np.bincount(local, minlength=last - first + 1)
        used = max(used, last + 1)
        peak = max(peak, float(np.abs(mono).max()))
    return np.sqrt(squares[:used] / np.maximum(counts[:used], 1.0)), peak


def _levelled(levels, peak, frames):
    """Bring a track to a common speaking level so the two sides compare.

    The level while something is said is the 95th percentile of the frames, so
    pauses do not drag it down; a track that is only noise is left as it is.
    """
    np = _numpy()
    padded = np.zeros(frames)
    padded[:levels.size] = levels
    speaking = np.sort(padded)[frames * 95 // 100]
    if peak < SILENT_LEVEL or speaking < SILENT_LEVEL:
        return padded
    return padded * min(8.0, max(0.25, TARGET_LEVEL / speaking))


def _active_frames(levels, *, adaptive):
    """Frames with sound in them, measured against the track's own noise floor.

    The call keeps a fixed bar of four times its floor. The microphone uses a
    third of the way from its floor up to its speech level, between 3 and
    12 dB: on a noisy microphone speech stands only 10 to 15 dB over the
    floor, and a fixed 12 dB would drop most of it.

    Music or steady noise under the call leaves it no quiet tenth, and four
    times that floor would sit above the speech itself. The bar then stops
    at half the speaking level, so the side is transcribed instead of lost.
    """
    np = _numpy()
    ordered = np.sort(levels)
    floor = float(ordered[levels.size // 10])
    speech = float(ordered[min(levels.size * 95 // 100, levels.size - 1)])
    if adaptive:
        gap_db = 20.0 * math.log10(max(speech, 1e-9) / max(floor, 1e-9))
        bar = floor * 10.0 ** (min(12.0, max(3.0, gap_db / 3.0)) / 20.0)
    else:
        bar = min(floor * 4.0, speech / 2.0)
    return levels >= max(bar, MIN_ACTIVE_LEVEL)


def _runs(active):
    """``(first, end)`` frame pairs of each run of true values."""
    np = _numpy()
    edges = np.flatnonzero(np.diff(np.concatenate([[0], active.astype(np.int8), [0]])))
    return [(int(first), int(end)) for first, end in zip(edges[::2], edges[1::2])]


def _own_speech_frames(microphone, system):
    """Microphone frames holding the local voice rather than the call's echo."""
    np = _numpy()
    active = _active_frames(microphone, adaptive=True)
    loudest = system.copy()
    for shift in range(1, ECHO_AROUND_FRAMES + 1):
        loudest[shift:] = np.maximum(loudest[shift:], system[:-shift])
        loudest[:-shift] = np.maximum(loudest[:-shift], system[shift:])
    active &= microphone * 2.0 >= loudest
    for first, end in _runs(active):
        if end - first < MIN_OWN_RUN_FRAMES:
            active[first:end] = False
    return active


def _regions(active, duration):
    regions = []
    for first, end in _runs(active):
        start = max(0.0, first * FRAME_SECONDS - PAD_SECONDS)
        stop = min(duration, end * FRAME_SECONDS + PAD_SECONDS)
        if regions and start <= regions[-1][1] + MERGE_GAP_SECONDS:
            regions[-1][1] = max(regions[-1][1], stop)
        else:
            regions.append([start, stop])
    return regions


def _split(start, end, levels, max_seconds):
    """Cut a long turn at the quietest frame of each chunk's last third."""
    np = _numpy()
    while end - start > max_seconds:
        low = int((start + max_seconds * 2.0 / 3.0) / FRAME_SECONDS)
        high = int((start + max_seconds) / FRAME_SECONDS)
        window = levels[low:high]
        cut = start + max_seconds
        if window.size:
            quietest = (low + int(np.argmin(window)) + 0.5) * FRAME_SECONDS
            cut = min(cut, max(quietest, start + max_seconds / 2.0))
        yield start, cut
        start = cut
    yield start, end


def plan_conversation(microphone, system, max_seconds):
    """Return the chunks to recognize on each side, ordered by start time.

    ``microphone`` and ``system`` are the ``(levels, peak)`` pairs of
    :func:`measure_levels`. Silence on either side is never planned, so it is
    never sent to the recognizer.
    """
    frames = max(microphone[0].size, system[0].size)
    if not frames:
        return []
    duration = frames * FRAME_SECONDS
    own = _levelled(*microphone, frames)
    call = _levelled(*system, frames)
    speaking = _own_speech_frames(own, call)
    call_speaking = _active_frames(call, adaptive=False)
    both = speaking & call_speaking

    def call_seconds(track, start, end):
        if track != "microphone":
            return 0.0
        return float(both[int(start / FRAME_SECONDS):math.ceil(end / FRAME_SECONDS)].sum()) * FRAME_SECONDS

    sides = (("microphone", own, speaking), ("system", call, call_speaking))
    chunks = [
        Chunk(track, start, end, call_seconds(track, start, end))
        for track, levels, active in sides
        for region in _regions(active, duration)
        for start, end in _split(*region, levels, max_seconds)
    ]
    return sorted(chunks, key=lambda chunk: (chunk.start, TRACKS.index(chunk.track)))


def _words(text):
    return re.findall(r"\w+", text.lower())


def _trigrams(words):
    return [" ".join(words[index:index + 3]) for index in range(len(words) - 2)]


def _spans(flags):
    """``(first, end)`` index pairs of each run of true values."""
    first = None
    for index, flag in enumerate([*flags, False]):
        if flag and first is None:
            first = index
        elif not flag and first is not None:
            yield first, index
            first = None


def remove_echo(text, call_texts):
    """Drop the words of ``text`` that repeat what the call said meanwhile.

    Words count as repeated when they sit in a three-word sequence the call
    also said. Such a run is echo when it is at least six words long or
    makes up half of its sentence; a shorter match is someone reusing a
    phrase. The recognizer often fuses echo and the local voice into one
    sentence, so only the run is removed, together with any leftover of one
    or two words, and the rest of the sentence stays.
    """
    heard = {trigram for other in call_texts for trigram in _trigrams(_words(other))}
    tokens = text.split()
    # One entry per word; a token such as "sexta-feira" holds two.
    owners = [index for index, token in enumerate(tokens) for _word in _words(token)]
    words = _words(text)
    repeated = [False] * len(words)
    for index, trigram in enumerate(_trigrams(words)):
        if trigram in heard:
            repeated[index:index + 3] = [True] * 3
    if not any(repeated):
        return text
    removed = [False] * len(words)
    sentence_start = 0
    for index, owner in enumerate(owners):
        last = index + 1 == len(words)
        if not last and not (owners[index + 1] != owner and tokens[owner][-1] in ".!?…"):
            continue
        sentence = range(sentence_start, index + 1)
        sentence_start = index + 1
        flags = [repeated[position] for position in sentence]
        echo = [span for span in _spans(flags)
                if span[1] - span[0] >= MIN_ECHO_RUN_WORDS or sum(flags) * 2 >= len(flags)]
        if not echo:
            continue
        kept = [True] * len(flags)
        for first, end in echo:
            kept[first:end] = [False] * (end - first)
        for first, end in _spans(kept):
            if end - first < 3:
                kept[first:end] = [False] * (end - first)
        for position, keep in zip(sentence, kept):
            removed[position] = not keep
    dropped = {owner for owner, gone in zip(owners, removed) if gone}
    spoken = {owner for owner, gone in zip(owners, removed) if not gone}
    result = []
    keeping = True
    for index, token in enumerate(tokens):
        if index in spoken:
            keeping = True
        elif index in dropped:
            keeping = False
        # A token without a word (a dash, a quote) follows the word before it.
        if keeping:
            result.append(token)
    return " ".join(result)
