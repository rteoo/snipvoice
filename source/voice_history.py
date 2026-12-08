"""Crash-recoverable voice recordings and retry metadata.

Audio is an append-only float32 journal. Metadata is replaced atomically after
each state transition, so a process crash can leave at worst an item marked as
``recording``; the next process classifies it as ``interrupted`` and keeps it
retryable. Inactive dictation history expires after the configured retention period.
"""

import array
from datetime import datetime, timezone
import json
import logging
import os
import threading
import time
import uuid

from i18n import tr


STATUS_RECORDING = "recording"
STATUS_PENDING = "pending"
STATUS_TRANSCRIBED = "transcribed"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"
STATUS_CANCELLED = "cancelled"

RETRYABLE_STATUSES = {STATUS_PENDING, STATUS_FAILED, STATUS_INTERRUPTED}
METADATA_NAME = "metadata.json"
AUDIO_NAME = "audio.f32"


def _timestamp(now=None):
    value = time.time() if now is None else now
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


def _audio_bytes(values):
    if values is None:
        return b""
    if hasattr(values, "flatten"):
        values = values.flatten()
    samples = array.array("f", (float(value) for value in values))
    return samples.tobytes()


class VoiceRecording:
    """Open append-only audio journal for one capture session."""

    def __init__(self, store, record_id, handle):
        self.store = store
        self.record_id = record_id
        self._handle = handle
        self._lock = threading.Lock()
        self._closed = False
        self._bytes_written = 0

    def write_chunk(self, values):
        payload = _audio_bytes(values)
        if not payload:
            return
        with self._lock:
            if self._closed:
                return
            self._write_all(payload)
            self._handle.flush()
            os.fsync(self._handle.fileno())

    def _write_all(self, payload):
        offset = 0
        while offset < len(payload):
            written = self._handle.write(payload[offset:])
            if not isinstance(written, int) or written <= 0:
                raise OSError(tr("A gravação de áudio não avançou no disco."))
            offset += written
            self._bytes_written += written

    def finish_capture(self, fallback_samples=None, capture_metadata=None):
        with self._lock:
            if self._closed:
                return self.record_id
            if fallback_samples is not None:
                payload = _audio_bytes(fallback_samples)
                if len(payload) > self._bytes_written:
                    remainder = payload[self._bytes_written :]
                    self._write_all(remainder)
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._handle.close()
            self._closed = True
        fields = {
            "status": STATUS_PENDING,
            "captured_at": _timestamp(),
            "audio_bytes": self._bytes_written,
        }
        if isinstance(capture_metadata, dict):
            reserved = {"id", "status", "captured_at", "audio_bytes"}
            fields.update(
                (key, value)
                for key, value in capture_metadata.items()
                if key not in reserved
            )
        self.store.update(
            self.record_id,
            **fields,
        )
        return self.record_id

    def close_as(self, status, error=None):
        with self._lock:
            if not self._closed:
                self._handle.flush()
                os.fsync(self._handle.fileno())
                self._handle.close()
                self._closed = True
        fields = {"status": status, "audio_bytes": self._bytes_written}
        if error:
            fields["error"] = str(error)
        self.store.update(self.record_id, **fields)

    def discard(self):
        """Close and remove a tentative shortcut capture."""
        with self._lock:
            if not self._closed:
                self._handle.close()
                self._closed = True
        self.store._discard_recording(self.record_id)


class VoiceHistoryStore:
    """Persistent recording index with atomic lifecycle updates."""

    def __init__(self, root_dir, retention_days=30):
        if type(retention_days) is not int or not 1 <= retention_days <= 3650:
            raise ValueError("retention_days must be an integer from 1 to 3650")
        self.retention_days = retention_days
        self.root_dir = os.path.abspath(root_dir)
        self._lock = threading.Lock()
        os.makedirs(self.root_dir, exist_ok=True)
        self.prune()
        self.recover_interrupted()

    def prune(self, now=None):
        """Expire inactive entries; preserve unknown files and linked directories."""
        cutoff = (time.time() if now is None else now) - self.retention_days * 86400
        removed = []
        with self._lock:
            for entry in self.list_entries():
                if entry.get("status") not in {
                    STATUS_COMPLETED, STATUS_CANCELLED, STATUS_FAILED,
                    STATUS_INTERRUPTED, STATUS_PENDING, STATUS_TRANSCRIBED,
                }:
                    continue
                try:
                    timestamp = datetime.strptime(
                        entry.get("updated_at") or entry["created_at"],
                        "%Y-%m-%dT%H:%M:%SZ",
                    ).replace(tzinfo=timezone.utc).timestamp()
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if timestamp >= cutoff:
                    continue
                try:
                    if self._remove_entry_files(entry["id"]):
                        removed.append(entry["id"])
                except OSError:
                    logging.getLogger(__name__).warning("Could not expire a voice history entry")
        return removed

    def _discard_recording(self, record_id):
        with self._lock:
            if self._entry_files_for_removal(record_id) is None:
                raise OSError("Could not discard the tentative voice recording")
            entry = self.get(record_id)
            if entry is None or entry.get("status") != STATUS_RECORDING:
                raise OSError("Could not discard the tentative voice recording")
            # Recovery must never offer rejected audio if unlink is interrupted.
            entry.update(status=STATUS_CANCELLED, updated_at=_timestamp())
            self._write_metadata(record_id, entry)
            if not self._remove_entry_files(record_id):
                raise OSError("Could not discard the tentative voice recording")

    def _entry_files_for_removal(self, record_id):
        item_dir = self._item_dir(record_id)
        # Resolve junctions as well as symlinks before any deletion.
        expected = os.path.join(os.path.realpath(self.root_dir), record_id)
        if os.path.normcase(os.path.realpath(item_dir)) != os.path.normcase(expected):
            return None
        names = set(os.listdir(item_dir))
        if not names <= {METADATA_NAME, AUDIO_NAME}:
            return None
        paths = [os.path.join(item_dir, name) for name in (AUDIO_NAME, METADATA_NAME) if name in names]
        if any(os.path.islink(path) or not os.path.isfile(path) for path in paths):
            return None
        return paths

    def _remove_entry_files(self, record_id):
        paths = self._entry_files_for_removal(record_id)
        if paths is None:
            return False
        # No recursive deletion: only this store's known files.
        for path in paths:
            os.unlink(path)
        os.rmdir(self._item_dir(record_id))
        return True

    def begin(self, mode, provider, profile, language, target_kind):
        record_id = time.strftime("%Y%m%d-%H%M%S", time.localtime()) + "-" + uuid.uuid4().hex[:8]
        item_dir = self._item_dir(record_id)
        os.makedirs(item_dir)
        metadata = {
            "id": record_id,
            "created_at": _timestamp(),
            "status": STATUS_RECORDING,
            "mode": mode,
            "provider": provider,
            "profile": profile,
            "language": language,
            "target_kind": target_kind,
            "sample_rate": 16000,
            "sample_rate_hz": 16000,
            "channels": 1,
            "sample_format": "float32-native-endian",
            "audio_bytes": 0,
            "transcript": "",
            "outcome": None,
            "error": None,
        }
        self._write_metadata(record_id, metadata)
        handle = open(self._audio_path(record_id), "ab", buffering=0)
        return VoiceRecording(self, record_id, handle)

    def recover_interrupted(self):
        for entry in self.list_entries():
            if entry.get("status") == STATUS_RECORDING:
                self.update(
                    entry["id"],
                    status=STATUS_INTERRUPTED,
                    error=tr("A gravação foi interrompida antes de terminar."),
                )

    def update(self, record_id, **fields):
        if not self._valid_record_id(record_id):
            return False
        with self._lock:
            metadata = self.get(record_id)
            if metadata is None:
                return False
            metadata.update(fields)
            metadata["updated_at"] = _timestamp()
            self._write_metadata(record_id, metadata)
        return True

    def mark_transcribed(self, record_id, transcript, raw_transcript=None, **metadata):
        fields = {
            "status": STATUS_TRANSCRIBED,
            "transcript": transcript or "",
            "error": None,
        }
        if raw_transcript is not None and raw_transcript != transcript:
            fields["raw_transcript"] = raw_transcript
        fields.update(metadata)
        return self.update(record_id, **fields)

    def complete(self, record_id, transcript, outcome):
        return self.update(
            record_id,
            status=STATUS_COMPLETED,
            transcript=transcript or "",
            outcome=outcome,
            error=None,
        )

    def fail(self, record_id, error):
        return self.update(record_id, status=STATUS_FAILED, error=str(error))

    def cancel(self, record_id):
        return self.update(record_id, status=STATUS_CANCELLED)

    def is_retryable(self, record_id):
        entry = self.get(record_id)
        if not entry or entry.get("status") not in RETRYABLE_STATUSES:
            return False
        try:
            size = os.path.getsize(self._audio_path(record_id))
        except OSError:
            return False
        return size > 0 and size % array.array("f").itemsize == 0

    def get(self, record_id, *, strict=False):
        if not self._valid_record_id(record_id):
            return None
        path = self._metadata_path(record_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError, TypeError):
            if strict:
                raise
            return None
        if strict and not isinstance(value, dict):
            raise ValueError("voice history metadata must be an object")
        return value if isinstance(value, dict) else None

    def list_entries(self, *, strict=False):
        try:
            names = os.listdir(self.root_dir)
        except OSError:
            if strict:
                raise
            return []
        entries = []
        for name in names:
            if not self._valid_record_id(name) or not os.path.isdir(self._item_dir(name)):
                continue
            entry = self.get(name, strict=strict)
            if entry is not None:
                entry = dict(entry)
                # Directory identity wins over editable metadata so recovery
                # can never be redirected outside the history root.
                entry["id"] = name
                entries.append(entry)
        return sorted(entries, key=lambda item: item.get("created_at", ""), reverse=True)

    def load_samples(self, record_id):
        try:
            with open(self._audio_path(record_id), "rb") as handle:
                payload = handle.read()
        except OSError as exc:
            raise ValueError(tr("O áudio salvo não está disponível.")) from exc
        if not payload:
            raise ValueError(tr("O áudio salvo está vazio."))
        if len(payload) % array.array("f").itemsize:
            raise ValueError(tr("O áudio salvo está corrompido."))
        samples = array.array("f")
        samples.frombytes(payload)
        return samples.tolist()

    def _item_dir(self, record_id):
        if not self._valid_record_id(record_id):
            raise ValueError(tr("Identificador de histórico inválido."))
        return os.path.join(self.root_dir, str(record_id))

    @staticmethod
    def _valid_record_id(record_id):
        if not isinstance(record_id, str) or not record_id or len(record_id) > 64:
            return False
        return all(character.isalnum() or character == "-" for character in record_id)

    def _metadata_path(self, record_id):
        return os.path.join(self._item_dir(record_id), METADATA_NAME)

    def _audio_path(self, record_id):
        return os.path.join(self._item_dir(record_id), AUDIO_NAME)

    def _write_metadata(self, record_id, metadata):
        path = self._metadata_path(record_id)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(metadata, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
