"""Bounded, local transcription jobs for durable meeting recordings."""

import array
import collections
import heapq
import itertools
import math
import operator
import os
import struct
import sys
import threading

from i18n import N_, tr
from meeting_conversation import (
    MIN_ECHO_OVERLAP_SECONDS,
    measure_levels,
    plan_conversation,
    remove_echo,
)
from voice_activity import SileroVoiceActivity, VoiceActivityError
from voice_provider import LocalVoiceProvider
from voice_resampler import StreamingResampler


TARGET_RATE = 16000
CHUNK_SECONDS = 30.0
# Chunks end inside a pause once they hold this share of the chunk length.
# A hard cut through a word makes ASR transcribe it on both sides.
PAUSE_SPLIT_FRACTION = 2 / 3
PAUSE_WINDOW_SECONDS = 0.3
# ceiling: a pause is a 300 ms window 20 dB below the chunk's mean level,
# and chunks quieter than -60 dBFS never split early. Tune only against
# boundary errors on real recordings.
PAUSE_ENERGY_RATIO = 0.01
PAUSE_MIN_CHUNK_ENERGY = 1e-6
MAX_CHUNK_SAMPLES = int(TARGET_RATE * CHUNK_SECONDS)
_FLOAT = struct.Struct("<f")


class MeetingTranscriptionError(RuntimeError):
    """A local transcription job could not complete."""

    def __init__(self, message, resource_live=False):
        super().__init__(message)
        self.resource_live = resource_live


def _pcm_to_mono(payload, channels):
    """Average little-endian float32 frames into float64 mono samples.

    Channels are summed left to right from zero, exactly as a per-sample
    loop would, but decoding runs in C: unpacking every sample in Python was
    most of a meeting transcription's CPU time.
    """
    if not isinstance(channels, int) or channels < 1:
        raise MeetingTranscriptionError(tr("O formato do canal de áudio é inválido."))
    if len(payload) % (_FLOAT.size * channels):
        raise MeetingTranscriptionError(tr("O bloco de áudio está incompleto."))
    values = array.array("f")
    values.frombytes(payload)
    if sys.byteorder != "little":
        values.byteswap()
    if channels == 1:
        mono = array.array("d", values)
    else:
        # Not sum(): since Python 3.12 it compensates rounding, which can differ
        # from the plain left-to-right additions this conversion has always used.
        total = itertools.repeat(0.0, len(values) // channels)
        for channel in range(channels):
            total = map(operator.add, total, values[channel::channels])
        mono = array.array("d", map(operator.truediv, total, itertools.repeat(float(channels))))
    # A damaged sample is silence, as in the mixdown. The recognizer refuses a
    # chunk that holds one, and the raw track would fail again on every retry.
    if not math.isfinite(sum(mono)):
        mono = array.array("d", (value if math.isfinite(value) else 0.0 for value in mono))
    return mono


class _PauseFinder:
    """Detect a quiet window relative to the chunk being accumulated."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._total_energy = 0.0
        self._total_samples = 0
        self._recent = collections.deque()
        self._recent_energy = 0.0
        self._recent_samples = 0

    def add(self, values, rate):
        """Add source-rate mono samples; return whether they end a pause."""
        count = len(values)
        if not count:
            return False
        energy = math.sumprod(values, values)
        self._total_energy += energy
        self._total_samples += count
        self._recent.append((energy, count))
        self._recent_energy += energy
        self._recent_samples += count
        window = PAUSE_WINDOW_SECONDS * rate
        while len(self._recent) > 1 and self._recent_samples - self._recent[0][1] >= window:
            dropped_energy, dropped_count = self._recent.popleft()
            self._recent_energy -= dropped_energy
            self._recent_samples -= dropped_count
        if self._recent_samples < window:
            return False
        level = self._total_energy / self._total_samples
        return (level > PAUSE_MIN_CHUNK_ENERGY
                and self._recent_energy / self._recent_samples < PAUSE_ENERGY_RATIO * level)


class MeetingTranscriber:
    """Process a meeting one bounded source chunk at a time.

    ``provider`` is an injected ``VoiceProvider``.  The provider is prepared
    with ``allow_download=False`` so opening a meeting can never start a
    network download.  Jobs on one transcriber serialize native inference.
    """

    def __init__(self, store, provider, resampler_factory=StreamingResampler,
                 chunk_seconds=CHUNK_SECONDS, final_audio_decoder=None):
        self.store = store
        self.provider = provider
        self.resampler_factory = resampler_factory
        if not isinstance(chunk_seconds, (int, float)) or not 0.1 <= chunk_seconds <= 30.0:
            raise ValueError(tr("O tamanho do bloco de transcrição é inválido."))
        self.chunk_seconds = float(chunk_seconds)
        self._max_chunk_samples = min(MAX_CHUNK_SAMPLES, int(TARGET_RATE * self.chunk_seconds))
        self.final_audio_decoder = final_audio_decoder
        self._lock = threading.Lock()

    def transcribe(self, session_id, profile, language, cancel_event=None, revision=None):
        """Transcribe all saved tracks, returning the processing revision ID."""
        cancel_event = cancel_event or threading.Event()
        if not self._lock.acquire(blocking=False):
            raise MeetingTranscriptionError(tr("Já existe uma transcrição em andamento."))
        completed = []
        if revision is None:
            try:
                revision = self.store.begin_revision(session_id, profile, language)
            except Exception:
                self._lock.release()
                raise
            completed_ids = set()
        else:
            try:
                metadata = self.store.get(session_id)
            except Exception:
                self._lock.release()
                raise
            revision_item = next((item for item in metadata.get("revisions", []) if item.get("id") == revision), None)
            if revision_item is None:
                self._lock.release()
                raise ValueError(tr("A revisão de transcrição não foi encontrada."))
            if revision_item.get("status") not in {"processing", "pending", "failed", "cancelled"}:
                self._lock.release()
                raise ValueError(tr("A revisão de transcrição já foi encerrada."))
            if revision_item.get("profile") != profile or revision_item.get("language") != language:
                self._lock.release()
                raise ValueError(tr("Retome com o mesmo modelo e idioma ou crie uma nova revisão."))
            # An interrupted JSONL may end in an incomplete line. Preserve its bytes
            # and copy only the valid prefix into a fresh revision before appending.
            previous = revision
            try:
                revision = self.store.begin_revision(session_id, profile, language)
                source_tracks = self._source_tracks(metadata)
                previous_segments = list(self.store.get_transcript(session_id, previous))
                previous_tracks = {
                    str(segment.get("track")) for segment in previous_segments
                    if isinstance(segment, dict) and isinstance(segment.get("track"), str)
                }
                # Mixed final audio cannot safely resume source-specific
                # microphone/system segments. Preserve the old revision, but
                # start this revision clean when the source kind changes.
                copy_previous = previous_tracks.issubset(set(source_tracks))
                two_sided = _two_sided(metadata)
                completed_ids = set()
                for segment in previous_segments if copy_previous else ():
                    if isinstance(segment.get("id"), str):
                        segment = dict(segment, revision=revision)
                        if two_sided:
                            # Copied once the conversation plan confirms them.
                            completed.append(segment)
                        else:
                            self.store.add_transcript(session_id, revision, segment)
                            completed_ids.add(segment["id"])
                self.store.finish_revision(session_id, previous, "superseded",
                                           N_("Retomada em uma nova revisão; os resultados originais foram preservados."))
            except Exception:
                self._lock.release()
                raise

        try:
            try:
                if cancel_event.is_set():
                    raise _Cancelled
                self.provider.prepare(
                    profile,
                    language,
                    cancel_event=cancel_event,
                    allow_download=False,
                )
                metadata = self.store.get(session_id, include_events=False)
                wrote_audio = False
                if _two_sided(metadata):
                    wrote_audio = self._transcribe_conversation(
                        session_id, profile, language, revision, completed, cancel_event)
                    tracks = ()
                else:
                    tracks = self._source_tracks(metadata)
                for track in tracks:
                    if cancel_event.is_set():
                        raise _Cancelled
                    wrote_audio = self._transcribe_track(
                        session_id,
                        track,
                        profile,
                        language,
                        revision,
                        completed_ids,
                        cancel_event,
                    ) or wrote_audio
                if not wrote_audio:
                    raise MeetingTranscriptionError(
                        tr("A fonte de áudio não contém blocos decodificáveis para transcrição.")
                    )
                self.store.finish_revision(session_id, revision, "completed")
                return revision
            except _Cancelled:
                self.store.finish_revision(session_id, revision, "cancelled", N_("A transcrição foi cancelada."))
                self.provider.cancel()
                return revision
            except Exception as exc:
                self.store.finish_revision(session_id, revision, "failed", str(exc))
                raise
        finally:
            try:
                self.provider.unload()
            except Exception as exc:
                raise MeetingTranscriptionError(
                    tr("A transcrição terminou, mas o modelo local não foi liberado; feche a reunião antes de tentar outra."),
                    resource_live=True,
                ) from exc
            finally:
                self._lock.release()

    def _source_tracks(self, metadata):
        if _two_sided(metadata):
            return ("microphone", "system")
        final = metadata.get("final_audio") if isinstance(metadata, dict) else None
        path = final.get("path") if isinstance(final, dict) else None
        if isinstance(path, str) and path and os.path.isfile(path):
            return ("final",)
        return ("microphone", "system")

    def _source_events(self, session_id, track, cancel_event):
        if track != "final":
            yield from self.store.iter_audio(session_id, track=track)
            return
        metadata = self.store.get(session_id, include_events=False)
        decoder = self.final_audio_decoder
        if decoder is None:
            from meeting_files import _final_audio_chunks
            decoder = _final_audio_chunks
        timestamp = 0.0
        sequence = 0
        saw_audio = False
        try:
            for item in decoder(metadata, 0.0, cancel_event):
                if cancel_event.is_set():
                    raise _Cancelled
                try:
                    rate, channels, payload = item
                    frames = len(payload) // (channels * 4)
                except (TypeError, ValueError, ZeroDivisionError) as exc:
                    raise MeetingTranscriptionError(
                        tr("O decodificador do áudio final retornou um bloco inválido.")
                    ) from exc
                if (not isinstance(rate, int) or not 8000 <= rate <= 192000
                        or not isinstance(channels, int) or channels not in (1, 2)
                        or frames <= 0 or len(payload) != frames * channels * 4):
                    raise MeetingTranscriptionError(
                        tr("O decodificador do áudio final retornou um formato incompatível.")
                    )
                saw_audio = True
                yield {
                    "type": "audio", "generation": 0, "track": "final",
                    "rate": rate, "channels": channels, "frames": frames,
                    "timestamp": timestamp, "sequence": sequence,
                }, payload
                timestamp += frames / rate
                sequence += 1
        except _Cancelled:
            raise
        except Exception:
            if cancel_event.is_set():
                raise _Cancelled
            raise
        if not saw_audio:
            raise MeetingTranscriptionError(
                tr("O áudio final não contém blocos decodificáveis para transcrição.")
            )

    def _transcribe_track(self, session_id, track, profile, language, revision, completed_ids, cancel_event):
        samples = []
        chunk_start = None
        chunk_end = None
        source_rate = None
        resampler = None
        expected_next = None
        pauses = _PauseFinder()

        def flush():
            nonlocal samples, chunk_start, chunk_end, resampler
            pauses.reset()
            if chunk_start is None:
                return
            if resampler is not None:
                samples.extend(resampler.finish())
            if samples:
                segment_id = self._segment_id(track, chunk_start, chunk_end)
                if segment_id not in completed_ids:
                    self._write_segment(
                        session_id,
                        track,
                        profile,
                        language,
                        revision,
                        segment_id,
                        chunk_start,
                        chunk_end,
                        samples,
                        cancel_event,
                    )
                    completed_ids.add(segment_id)
            samples = []
            chunk_start = None
            chunk_end = None
            resampler = None

        wrote_audio = False
        for event, payload in self._source_events(session_id, track, cancel_event):
            if cancel_event.is_set():
                raise _Cancelled
            wrote_audio = True
            rate = event["rate"]
            event_start = float(event["timestamp"])
            event_end = event_start + event["frames"] / rate
            if chunk_start is not None and (
                source_rate != rate
                or (expected_next is not None and event_start > expected_next + 0.05)
                or event_end - chunk_start > self.chunk_seconds
            ):
                flush()
            if chunk_start is None:
                chunk_start = event_start
                source_rate = rate
                resampler = self.resampler_factory(rate, TARGET_RATE)
            values = _pcm_to_mono(payload, event["channels"])
            samples.extend(resampler.push(values))
            chunk_end = event_end
            expected_next = event_end
            paused = pauses.add(values, rate)
            if len(samples) >= self._max_chunk_samples:
                flush()
                expected_next = None
            elif paused and chunk_end - chunk_start >= self.chunk_seconds * PAUSE_SPLIT_FRACTION:
                flush()
        flush()
        return wrote_audio

    def _transcribe_conversation(self, session_id, profile, language, revision, completed, cancel_event):
        """Transcribe each side from its own track, as one conversation.

        Segments reach the revision in start order, so its readers see the two
        sides interleaved. A microphone chunk is recognized only after every
        call chunk that overlaps it, which is what lets its echo be told from
        the local voice.
        """
        def events(track):
            source = self.store.iter_audio(session_id, track=track)
            try:
                for item in source:
                    if cancel_event.is_set():
                        raise _Cancelled
                    yield item
            finally:
                # Windows keeps a raw segment locked for as long as it is open.
                source.close()

        try:
            levels = {track: measure_levels(events(track)) for track in ("microphone", "system")}
            plan = plan_conversation(levels["microphone"], levels["system"], self.chunk_seconds)
        except BaseException:
            # Stopped before the plan could vouch for the earlier segments:
            # keep them, so the next resume still starts from that progress.
            for segment in completed:
                self.store.add_transcript(session_id, revision, segment)
            raise
        if not any(values.size for values, _peak in levels.values()):
            return False
        planned = {self._segment_id(chunk.track, chunk.start, chunk.end) for chunk in plan}
        # A revision cut differently (per track before two-sided transcripts, or
        # under other thresholds) shares no chunk edges with this plan. Copying
        # it would repeat its text beside the new segments, so it starts over.
        if not all(segment["id"] in planned for segment in completed):
            completed = []
        for segment in completed:
            self.store.add_transcript(session_id, revision, segment)
        done = {segment["id"] for segment in completed}
        call = [segment for segment in completed if segment.get("track") == "system"]
        readers = {track: _TrackReader(events(track), self.resampler_factory)
                   for track in ("microphone", "system")}
        waiting = sorted(chunk.start for chunk in plan
                         if self._segment_id(chunk.track, chunk.start, chunk.end) not in done)
        finished = []
        order = sorted(plan, key=lambda chunk: (chunk.start, 0) if chunk.track == "system"
                       else (chunk.end, 1))
        try:
            for index, chunk in enumerate(order):
                segment_id = self._segment_id(chunk.track, chunk.start, chunk.end)
                if segment_id in done:
                    continue
                samples = readers[chunk.track].read(chunk.start, chunk.end)
                segment = self._recognize(chunk.track, profile, language, revision, segment_id,
                                          chunk.start, chunk.end, samples, cancel_event)
                if chunk.track == "system":
                    call.append(segment)
                elif chunk.call_seconds >= MIN_ECHO_OVERLAP_SECONDS:
                    segment["text"] = remove_echo(segment["text"], [
                        other["text"] for other in call
                        if min(chunk.end, other["end"]) - max(chunk.start, other["start"])
                        >= MIN_ECHO_OVERLAP_SECONDS])
                waiting.remove(chunk.start)
                heapq.heappush(finished, (chunk.start, index, segment))
                # Nothing still to recognize starts before these, so their order is final.
                while finished and (not waiting or finished[0][0] <= waiting[0]):
                    self.store.add_transcript(session_id, revision, heapq.heappop(finished)[2])
        finally:
            for reader in readers.values():
                reader.close()
        return True

    def _write_segment(self, session_id, track, profile, language, revision, segment_id, start, end, samples, cancel_event):
        self.store.add_transcript(session_id, revision, self._recognize(
            track, profile, language, revision, segment_id, start, end, samples, cancel_event))

    def _recognize(self, track, profile, language, revision, segment_id, start, end, samples, cancel_event):
        """Return the transcript segment for one chunk of 16 kHz mono samples."""
        if cancel_event.is_set():
            raise _Cancelled
        # Silent chunks remain represented with an empty result, which lets a
        # resumed job distinguish processed silence from a missing chunk.
        # Production providers own speech detection. Keep the legacy shortcut
        # only for injected providers without a detector, preserving their
        # deterministic silent-chunk test contract without dropping quiet speech.
        energy = math.sqrt(sum(value * value for value in samples) / len(samples)) if samples else 0.0
        if not samples or (energy < 1e-5 and getattr(self.provider, "speech_gate", None) is None):
            raw_text = ""
        else:
            try:
                raw_text = self.provider.transcribe(samples, cancel_event=cancel_event)
            except VoiceActivityError:
                if cancel_event.is_set():
                    raise _Cancelled
                raise
        return {
            "id": segment_id,
            "track": track,
            "start": start,
            "end": end,
            "text": "" if raw_text is None else str(raw_text).strip(),
            "raw_text": "" if raw_text is None else str(raw_text),
            "timing_precision": "chunk",
            "profile": profile,
            "language": language,
            "revision": revision,
        }

    @staticmethod
    def _segment_id(track, start, end):
        return "%s:%0.6f:%0.6f" % (track, start, end)


def _two_sided(metadata):
    """Whether both raw tracks hold audio, so each side can be transcribed on its own."""
    tracks = metadata.get("tracks") if isinstance(metadata, dict) else None
    if not isinstance(tracks, dict):
        return False

    def recorded(track):
        segments = track.get("segments") if isinstance(track, dict) else None
        if not isinstance(segments, list):
            return False
        # The same flags the store refuses to read through.
        if any(item.get("available") is False or item.get("raw_removed") is True
               or item.get("purged") is True or item.get("purged_at") is not None
               for item in (track, *segments) if isinstance(item, dict)):
            return False
        return track.get("state") != "purged" and any(
            isinstance(item, dict) and item.get("bytes") for item in segments)

    return recorded(tracks.get("microphone")) and recorded(tracks.get("system"))


class _TrackReader:
    """Forward-only 16 kHz mono reads of one raw track, a chunk at a time."""

    def __init__(self, events, resampler_factory):
        self._events = events
        self._resampler_factory = resampler_factory
        self._block = None

    def _next(self):
        if self._block is None:
            item = next(self._events, None)
            if item is not None:
                event, payload = item
                self._block = (float(event["timestamp"]), event["rate"],
                               _pcm_to_mono(payload, event["channels"]))
        return self._block

    def close(self):
        self._events.close()

    def read(self, start, end):
        samples = []
        resampler = rate = None
        position = start
        while True:
            block = self._next()
            if block is None or block[0] >= end:
                break
            block_start, block_rate, values = block
            block_end = block_start + len(values) / block_rate
            first = max(0, round((start - block_start) * block_rate))
            last = min(len(values), round((end - block_start) * block_rate))
            if last > first:
                piece_start = block_start + first / block_rate
                if resampler is None or block_rate != rate or piece_start > position + 0.05:
                    if resampler is not None:
                        samples.extend(resampler.finish())
                    # A pause or a reopened device keeps its length, so the
                    # words on either side of it do not run together.
                    samples.extend(itertools.repeat(0.0, int(max(0.0, piece_start - position) * TARGET_RATE)))
                    resampler, rate = self._resampler_factory(block_rate, TARGET_RATE), block_rate
                samples.extend(resampler.push(values[first:last]))
                position = block_start + last / block_rate
            if block_end > end:
                break
            self._block = None
        if resampler is not None:
            samples.extend(resampler.finish())
        return samples


class _Cancelled(Exception):
    pass


def transcribe_meeting(
    store,
    session_id,
    profile,
    language,
    cache_dir,
    cancel_event=None,
    revision=None,
    reprocess=False,
):
    """Run one manually requested, installed only local transcription job.

    A matching processing revision is resumed by default.  ``reprocess``
    explicitly creates a new revision while preserving previous results.
    """
    if revision is None and not reprocess:
        metadata = store.get(session_id)
        for item in reversed(metadata.get("revisions", [])):
            if (
                item.get("status") in {"processing", "pending", "failed", "cancelled"}
                and item.get("profile") == profile
                and item.get("language") == language
            ):
                revision = item.get("id")
                break
    provider = LocalVoiceProvider(cache_dir, speech_gate=SileroVoiceActivity())
    return MeetingTranscriber(store, provider).transcribe(
        session_id,
        profile,
        language,
        cancel_event=cancel_event,
        revision=revision,
    )


__all__ = [
    "MeetingTranscriber",
    "MeetingTranscriptionError",
    "transcribe_meeting",
    "CHUNK_SECONDS",
    "MAX_CHUNK_SAMPLES",
]
