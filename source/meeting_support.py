"""Worker-owned meeting lifecycle; keyboard and Tk callbacks only enqueue work."""

import array
import contextlib
import copy
from collections import deque
import itertools
import json
import math
import os
from pathlib import Path
import queue
import shutil
import sys
import tempfile
import threading
import time

from i18n import N_, tr
from meeting_audio import NativeCapture
from meeting_mixdown import MixdownCancelled, export_mixdown
from meeting_library import MeetingLibrary, REPORT_HISTORY_LIMIT as LIBRARY_REPORT_HISTORY_LIMIT
from meeting_settings import resolve_meeting_settings, resolve_summary_route
from meeting_store import MeetingStore
from meeting_storage import compact_capture, recover_capture_compaction, verify_final_audio, verify_mp3_file
from meeting_titles import initial_recording_title, refine_recording_title, safe_filename_stem


_UNSET = object()


class ProcessingCancelled(RuntimeError):
    """A worker was stopped while its saved inputs remain available."""


class _RequestCancellation:
    """Read-only cancellation shared by the controller and one UI request.

    The request Event must survive the controller clearing its reusable active
    Event at admission. Intelligence and runtime consumers only call is_set().
    """

    def __init__(self, active, request):
        self.active, self.request = active, request

    def is_set(self):
        return self.active.is_set() or self.request.is_set()


def _check_request_cancelled(event):
    if event is not None and event.is_set():
        raise ProcessingCancelled(tr("A operação foi cancelada; o áudio salvo e os arquivos anteriores foram preservados."))


WAVEFORM_POINTS = 360
WAVEFORM_BLOCK_POINTS = 24
TRANSCRIPT_PAGE_SIZE = 100
TRANSCRIPT_LIMIT = 500
REPORT_HISTORY_LIMIT = LIBRARY_REPORT_HISTORY_LIMIT
PLAYBACK_PROGRESS_INTERVAL = 0.25
CAPTURE_STATES = frozenset({"starting", "recording", "paused", "stopping"})
# What holds the processing lane, as people name it ("Aguardando o resumo").
# Multi-step jobs (a recording's automatic post-processing, an import, a
# manual transcription) report their current step here as they advance.
JOB_LABELS = {
    "final_audio": N_("o áudio final"),
    "transcription": N_("a transcrição"),
    "summary": N_("o resumo"),
    "capture_cleanup": N_("a liberação dos arquivos temporários"),
    "report": N_("o resumo"),
    "ask": N_("a resposta do chat"),
    "cross_question": N_("a pergunta entre gravações"),
    "save_answer": N_("o salvamento da resposta"),
    "import": N_("a importação de áudio"),
    "model_import": N_("a importação do modelo"),
    "model_delete": N_("a remoção do modelo"),
    "export": N_("a exportação"),
    "preview": N_("o teste das fontes"),
}
# The steps of one recording's own pipeline. Stopping one keeps the original
# audio, and the Library offers the step again; every other job just stops.
PIPELINE_JOBS = frozenset({"final_audio", "transcription", "summary", "capture_cleanup"})


class ModelPreparationError(RuntimeError):
    """A recording is saved and its processing can be retried."""


def processing_job_label(snapshot):
    """Name the running processing job and step ("o resumo"), or "" when none runs."""
    if not snapshot.get("processing"):
        return ""
    label = JOB_LABELS.get(snapshot.get("processing_kind"))
    # A snapshot without a kind still holds the lane; name the lane itself.
    return tr(label) if label else tr("o processamento")


def start_blocker(snapshot):
    """Name the controller work a capture start waits for, or "" when none.

    A pure projection of ``MeetingController.snapshot()`` shared by the
    manager and the tray. Capture states and ``unavailable`` are named by the
    state itself, so they return "".
    """
    state = snapshot.get("state", "idle")
    if state == "postprocessing":
        return processing_job_label(snapshot) or tr("o processamento")
    if state != "idle":
        return ""
    if snapshot.get("processing"):
        return processing_job_label(snapshot)
    if snapshot.get("final_copy"):
        return tr("a cópia do áudio final")
    if (snapshot.get("playback") or {}).get("active"):
        return tr("a reprodução")
    if snapshot.get("retention_active"):
        return tr("a retenção local")
    return ""


def _report_history_projection(report):
    """Detach only bounded report metadata for controller/UI history calls."""
    if not isinstance(report, dict):
        return None
    identifier = report.get("id", report.get("report_id"))
    if not isinstance(identifier, str) or not identifier:
        return None
    result = {"id": identifier}
    for key in (
        "schema_version", "kind", "profile_id", "profile_version",
        "session_id", "transcript_revision", "status", "created_at",
        "completed_at", "virtual",
    ):
        value = report.get(key)
        if isinstance(value, (str, int, float, bool)) or value is None:
            if key in report:
                result[key] = value
    model = report.get("model")
    if isinstance(model, dict):
        result["model"] = {
            key: model[key]
            for key in ("id", "sha256", "runtime", "context_limit", "provider")
            if key in model and isinstance(model[key], (str, int, float, bool))
        }
    reviewed = report.get("reviewed_artifact")
    result["reviewed"] = reviewed is not None or bool(report.get("reviewed"))
    if isinstance(reviewed, dict) and isinstance(reviewed.get("generation"), int):
        result["review_generation"] = reviewed["generation"]
    return result


def _normalize_saved_answer(answer, question="", revision=None, revision_id=None):
    """Remove controller/UI metadata before crossing the intelligence seam."""
    if not isinstance(answer, dict):
        return answer, question, revision if revision is not None else revision_id, None
    clean = dict(answer)
    provenance = clean.pop("_provenance", None)
    embedded_question = clean.pop("question", None)
    embedded_revision = clean.pop("revision", None)
    embedded_revision_id = clean.pop("revision_id", None)
    if (embedded_revision is not None and embedded_revision_id is not None
            and embedded_revision != embedded_revision_id):
        raise ValueError(tr("A revisão de transcrição foi informada duas vezes."))
    embedded_revision = (embedded_revision if embedded_revision is not None
                         else embedded_revision_id)
    provenance_revision = provenance.get("revision") if isinstance(provenance, dict) else None
    selected_revision = revision if revision is not None else revision_id
    if selected_revision is not None and embedded_revision is not None and selected_revision != embedded_revision:
        raise ValueError(tr("A revisão de transcrição foi informada duas vezes."))
    if selected_revision is None:
        selected_revision = embedded_revision if embedded_revision is not None else provenance_revision
    selected_question = question
    if not selected_question and isinstance(embedded_question, str):
        selected_question = embedded_question
    return clean, selected_question, selected_revision, provenance


def _bounded_report_history_limit(value):
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = REPORT_HISTORY_LIMIT
    if isinstance(value, bool):
        result = REPORT_HISTORY_LIMIT
    return max(1, min(REPORT_HISTORY_LIMIT, result))


def _amplitude_envelope(values, channels, points=WAVEFORM_BLOCK_POINTS):
    """Return bounded real peaks from one interleaved native audio block."""
    frames = len(values) // channels if channels else 0
    if frames <= 0:
        return []
    bucket_frames = max(1, math.ceil(frames / max(1, points)))
    peaks = []
    for first in range(0, frames, bucket_frames):
        last = min(frames, first + bucket_frames)
        peak = 0.0
        for frame in range(first, last):
            offset = frame * channels
            for channel in range(channels):
                value = values[offset + channel]
                if math.isfinite(value):
                    peak = max(peak, abs(value))
        peaks.append(min(1.0, peak))
    return peaks


def _gap_loses_audio(event, reason):
    """Whether a journaled gap means captured samples are actually missing.

    WASAPI raises its discontinuity flag for engine timing glitches even when
    the device position is exactly where the previous packet ended. Those
    packets are contiguous: the event stays journaled as evidence, but it must
    not mark the recording partial or alert the user mid-meeting.
    """
    if not any(word in reason for word in
               ("overflow", "invalid", "discontinuity", "timestamp_error", "capture_interruption")):
        return False
    if reason == "native_discontinuity":
        position = event.get("device_position")
        expected = event.get("expected_device_position")
        if (isinstance(position, int) and not isinstance(position, bool)
                and isinstance(expected, int) and not isinstance(expected, bool)
                and position == expected):
            return False
    return True


def _native_dropped_seconds(event, reason):
    """Seconds a native discontinuity skipped, or None when it is unknown."""
    if reason != "native_discontinuity":
        return None
    position = event.get("device_position")
    expected = event.get("expected_device_position")
    rate = event.get("sample_rate")
    if (not all(isinstance(value, int) and not isinstance(value, bool) for value in (position, expected, rate))
            or rate <= 0 or position <= expected):
        return None
    return (position - expected) / rate


def _measure_audio(payload, channels):
    """Return a finite peak and bounded waveform from one native audio block."""
    values = array.array("f")
    values.frombytes(payload)
    if sys.byteorder != "little":
        values.byteswap()
    peak = min(1.0, max((abs(value) for value in values if math.isfinite(value)), default=0.0))
    return peak, _amplitude_envelope(values, channels)


def _final_audio_path(root, settings, session_id, title=""):
    """Resolve one non-overwriting visible recording path."""
    if settings.destination:
        destination = Path(settings.destination).expanduser()
        if not destination.is_absolute() or not destination.is_dir():
            raise ValueError(tr("A pasta padrão de gravações não existe ou não é absoluta."))
    else:
        destination = Path(root).resolve().parent / "recordings"
        destination.mkdir(parents=True, exist_ok=True)
    clean_title = safe_filename_stem(title, fallback="")
    stem = session_id + (" - " + clean_title if clean_title else "")
    candidate = destination / (stem + ".mp3")
    # ceiling: a session will not probe an unbounded hostile destination.
    for suffix in range(2, 1002):
        if not candidate.exists():
            return candidate
        candidate = destination / f"{stem} ({suffix}).mp3"
    raise RuntimeError(tr("A pasta de gravações contém muitas cópias com o mesmo nome."))


class MeetingController:
    def __init__(self, root, voice, notify=None, capture_factory=NativeCapture, store=None,
                 library=None, clock=None, *, prepare_models=False, settings_getter=None):
        self.root = root
        self.voice = voice
        self.notify = notify or (lambda message: None)
        self.capture_factory = capture_factory
        self._prepare_models = prepare_models
        self._settings_getter = settings_getter
        self._clock = time.monotonic if clock is None else clock
        # Store initialization/recovery is lazy and runs on an IO worker.
        self._store = store
        self._library = library
        if self._library is not None and self._store is not None:
            existing = getattr(self._library, "_store", None)
            if existing is None:
                self._library._store = self._store
            elif existing is not self._store:
                raise ValueError("MeetingController recebeu dois MeetingStore diferentes.")
        self._store_lock = threading.RLock()
        self._lock = threading.RLock()
        self._thread = None
        self._processing_thread = None
        self._play_thread = None
        self._play_stop = threading.Event()
        self._playback_generation = 0
        self._playback_active = False
        self._playback_session = None
        self._playback_track = None
        self._playback_start = 0.0
        self._playback_position = 0.0
        self._playback_started = 0.0
        self._playback_error = ""
        self._cancel = threading.Event()
        self._file_done = threading.Event()
        self._file_done.set()
        self._final_copy_done = threading.Event()
        self._final_copy_done.set()
        self._final_copy_active = False
        self._commands = queue.Queue(maxsize=16)
        self._stop = threading.Event()
        self._closed = False
        self._generation = 0
        self._state = "idle"
        self._session_id = None
        self._recording_settings = None
        self._recording_endpoints = {}
        self._recording_error = ""
        self._recording_attempt = 0
        self._error = ""
        self._started = 0.0
        self._elapsed = 0.0
        self._levels = {"microphone": 0.0, "system": 0.0}
        self._previewing = False
        # ceiling: the UI keeps only the latest 360 measured envelope points
        # per source, independent of recording duration.
        self._waveforms = {track: deque(maxlen=WAVEFORM_POINTS)
                           for track in ("microphone", "system")}
        self._output_path = ""
        self._postprocess = ""
        self._audio_export_progress = None
        self._processing = False
        self._processing_session = None
        self._processing_kind = None
        self._retention_active = False
        self._retention_service = None
        self._privacy_defaults = None
        self._recording_consent_granted = False
        self._last_status = ""
        self._source_errors = set()
        self._capture_health = {}
        self._no_audio_alerted = set()
        self._annotation_generations = {}
        self._index_rebuild_lock = threading.Lock()
        self._index_rebuild_cancel = threading.Event()
        self._index_rebuild_progress = {"done": 0, "total": None, "state": "idle"}

    # -- Privacy and retention admission --------------------------------

    def refresh_privacy_defaults(self):
        """Load validated privacy settings on an IO/UI worker and cache them.

        Hotkey callbacks must not read workspace files.  The application can
        call this seam during startup or when the settings view is opened;
        ``start`` only consults the resulting in-memory snapshot.
        """
        reader = getattr(self.library, "read_privacy_defaults", None)
        if callable(reader):
            value = reader()
        else:
            workspace = self.library.read_workspace()
            value = workspace.get("privacy_defaults", {})
        if not isinstance(value, dict):
            raise ValueError(tr("As configurações de privacidade são inválidas."))
        with self._lock:
            self._privacy_defaults = value
        return copy.deepcopy(value)

    def read_workspace(self):
        """Read the detached workspace projection on a background worker.

        The GUI uses this small controller seam instead of reaching through to
        ``MeetingLibrary``.  Keeping the read here also makes it possible for
        the application to swap the controller's library without teaching Tk
        about the canonical storage layout.
        """
        return self.library.read_workspace()

    def update_workspace(self, patch, *, expected_generation=_UNSET):
        """Atomically merge workspace settings and refresh controller caches."""
        kwargs = {}
        if expected_generation is not _UNSET:
            kwargs["expected_generation"] = expected_generation
        result = self.library.update_workspace(patch, **kwargs)
        if not isinstance(result, dict):
            raise ValueError(tr("A atualização do workspace retornou um estado inválido."))
        privacy = result.get("privacy_defaults", {})
        if not isinstance(privacy, dict):
            raise ValueError(tr("As configurações de privacidade retornadas são inválidas."))
        with self._lock:
            self._privacy_defaults = copy.deepcopy(privacy)
        # The retention service captures its trash deadline at construction;
        # discard it after a policy edit so the next operation reads the new
        # validated defaults.  No active operation can overlap this call.
        with self._store_lock:
            self._retention_service = None
        return copy.deepcopy(result)

    save_workspace = update_workspace

    def update_privacy_defaults(self, patch, *, expected_generation=_UNSET):
        """Merge only the privacy section while preserving unknown keys."""
        return self.update_workspace({"privacy_defaults": patch}, expected_generation=expected_generation)

    def update_retention_defaults(self, patch, *, expected_generation=_UNSET):
        """Merge only retention settings while preserving future policy keys."""
        return self.update_workspace({"retention_defaults": patch}, expected_generation=expected_generation)

    def privacy_defaults(self):
        with self._lock:
            cached = self._privacy_defaults
        if cached is not None:
            return copy.deepcopy(cached)
        return self.refresh_privacy_defaults()

    @staticmethod
    def recording_notice_text(language="pt-BR"):
        if language == "en-US":
            language = "en"
        if language == "en":
            return (
                "This meeting is being recorded locally by SnipVoice. "
                "Audio stays on this device. If an API summary provider is selected, "
                "SnipVoice sends transcript text to that service. "
                "Please confirm that everyone has been informed and consents before recording."
            )
        if language != "pt-BR":
            raise ValueError(tr("O idioma do aviso de gravação é inválido."))
        return (
            "Esta reunião está sendo gravada localmente pelo SnipVoice. "
            "O áudio fica neste dispositivo. Se um provedor de API for selecionado para os resumos, "
            "o SnipVoice envia o texto da transcrição a esse serviço. "
            "Confirme que todas as pessoas foram informadas e consentiram antes de gravar."
        )

    def recording_notice(self, language=None):
        defaults = self.privacy_defaults()
        notice = defaults.get("recording_notice")
        if not isinstance(notice, dict):
            notice = {}
        if language is None:
            language = notice.get("language", defaults.get("recording_notice_language", "pt-BR"))
        return self.recording_notice_text(language)

    def recording_notice_required(self):
        with self._lock:
            defaults = self._privacy_defaults
            granted = self._recording_consent_granted
        if not isinstance(defaults, dict):
            return False
        notice = defaults.get("recording_notice")
        enabled = notice.get("enabled", False) if isinstance(notice, dict) else defaults.get(
            "recording_notice_enabled", False,
        )
        return bool(enabled) and not granted

    def grant_recording_consent(self):
        with self._lock:
            self._recording_consent_granted = True
        return True

    def revoke_recording_consent(self):
        with self._lock:
            self._recording_consent_granted = False
        return True

    def _retention_lease_checker(self, _session_id=None):
        """Report capture/process/playback leases, excluding retention itself."""
        with self._lock:
            # ``_retention_active`` is deliberately absent from this result:
            # MeetingRetention calls back into this checker while it owns the
            # controller admission slot and must not self-block.
            if self._state in {"starting", "recording", "paused", "stopping", "postprocessing"}:
                return True
            if self._processing:
                return True
            if self._final_copy_active:
                return True
            if self._playback_active or (self._play_thread and self._play_thread.is_alive()):
                return True
        return False

    def _retention(self):
        with self._store_lock:
            if self._retention_service is None:
                from meeting_retention import MeetingRetention

                workspace_root = getattr(self.library, "home_root", None)
                reader = getattr(self.library, "read_retention_defaults", None)
                if callable(reader):
                    defaults = reader()
                else:
                    workspace = self.library.read_workspace()
                    defaults = workspace.get("retention_defaults", {})
                trash_days = defaults.get("trash_days", 30.0)
                self._retention_service = MeetingRetention(
                    self.store,
                    library=self.library,
                    workspace_root=workspace_root,
                    lease_checker=self._retention_lease_checker,
                    trash_retention_days=trash_days,
                )
            return self._retention_service

    def _begin_retention(self):
        with self._lock:
            if self._closed:
                raise RuntimeError(tr("O controlador de reuniões está encerrado."))
            if self._retention_active:
                raise RuntimeError(tr("Uma operação de retenção já está em andamento."))
            if self._state != "idle":
                raise RuntimeError(tr("Aguarde a gravação terminar antes da retenção."))
            if self._processing:
                raise RuntimeError(tr("Aguarde o processamento terminar antes da retenção."))
            if self._final_copy_active:
                raise RuntimeError(tr("Aguarde a cópia do áudio final terminar antes da retenção."))
            if self._playback_active or (self._play_thread and self._play_thread.is_alive()):
                raise RuntimeError(tr("Aguarde a reprodução terminar antes da retenção."))
            self._retention_active = True

    def _run_retention(self, operation):
        self._begin_retention()
        try:
            return operation(self._retention())
        finally:
            with self._lock:
                self._retention_active = False

    def retention_active(self):
        with self._lock:
            return self._retention_active

    def is_busy(self):
        """True while capture, processing, playback, or retention work is running."""
        return self._retention_lease_checker() or self.retention_active()

    @property
    def store(self):
        with self._store_lock:
            if self._store is None:
                if self._library is not None:
                    self._store = self._library.store
                else:
                    self._store = MeetingStore(self.root)
            return self._store

    @property
    def library(self):
        with self._store_lock:
            if self._library is None:
                workspace_root = os.path.dirname(os.path.abspath(self.root)) \
                    if os.path.basename(os.path.abspath(self.root)).casefold() == "meetings" else self.root
                self._library = MeetingLibrary(self.store, workspace_root=workspace_root)
            return self._library

    def snapshot(self):
        with self._lock:
            playback_position = self._playback_position
            if self._playback_active:
                elapsed = max(0.0, self._clock() - self._playback_started)
                # Playback is intentionally reported at controller-poll granularity.  The
                # native writer remains the owner of actual audio timing; this bounded value
                # is only used to select the visible transcript chunk.
                playback_position = max(self._playback_start, self._playback_start + elapsed)
                if elapsed >= PLAYBACK_PROGRESS_INTERVAL:
                    self._playback_position = playback_position
            return {"state": self._state, "session_id": self._session_id,
                    "recording_settings": self._recording_settings,
                    "recording_endpoints": dict(self._recording_endpoints),
                    "recording_error": self._recording_error,
                    "recording_attempt": self._recording_attempt,
                    "error": self._error, "processing": self._processing,
                    "processing_kind": self._processing_kind,
                    "processing_session": self._processing_session,
                    "final_copy": self._final_copy_active,
                    "retention_active": self._retention_active,
                    "last_status": self._last_status, "partial": bool(self._source_errors),
                    "elapsed": max(0.0, time.monotonic() - self._started)
                    if self._state in {"starting", "recording", "paused", "stopping"} else self._elapsed,
                    "levels": dict(self._levels),
                    "capture_health": {track: dict(value) for track, value in self._capture_health.items()},
                    "previewing": self._previewing,
                    "waveforms": {track: list(values) for track, values in self._waveforms.items()},
                    "final_audio": self._output_path,
                    "postprocess": self._postprocess,
                    "audio_export": dict(self._audio_export_progress) if self._audio_export_progress else None,
                    "playback": {
                        "active": self._playback_active,
                        "session_id": self._playback_session,
                        "track": self._playback_track,
                        "start": self._playback_start,
                        "position": playback_position,
                        "generation": self._playback_generation,
                        "error": self._playback_error,
                    }}

    def devices(self):
        return self.capture_factory().list_devices()

    def preview_sources(self, settings, seconds=3.0):
        """Measure selected sources without creating a meeting or writing audio."""
        if isinstance(settings, dict):
            settings = resolve_meeting_settings(settings)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) \
                or not math.isfinite(seconds) or not 0 < seconds <= 10:
            raise ValueError(tr("A duração do teste de áudio é inválida."))
        enabled = ("microphone", "system") if settings.sources == "both" else (settings.sources,)

        def work():
            token, capture, failure = None, None, None
            peaks = {track: 0.0 for track in enabled}
            errors = set()
            with self._lock:
                self._generation += 1
                generation = self._generation
                self._previewing = True
                self._levels = {"microphone": 0.0, "system": 0.0}
                for values in self._waveforms.values():
                    values.clear()
            try:
                token = self.voice.reserve_for_meeting()
                capture = self.capture_factory()
                capture.start(settings, generation)
                deadline = time.monotonic() + seconds
                stop_deadline = None
                while True:
                    if stop_deadline is None and (time.monotonic() >= deadline or self._cancel.is_set()):
                        capture.command("stop")
                        stop_deadline = time.monotonic() + 5
                    if stop_deadline is not None and time.monotonic() >= stop_deadline:
                        raise RuntimeError(tr("O capturador não confirmou o fim do teste de áudio."))
                    item = capture.read_event(timeout=0.1)
                    if item is None:
                        continue
                    event, payload = item
                    if event["type"] == "stopped":
                        break
                    if event["type"] == "source_error" and event.get("track") in enabled:
                        errors.add(event["track"])
                    reason = str(event.get("reason", ""))
                    if (event["type"] == "gap" and event.get("track") in enabled
                            and "capture_interruption" not in reason
                            and _gap_loses_audio(event, reason)):
                        errors.add(event["track"])
                    if event["type"] != "audio" or event.get("track") not in enabled:
                        continue
                    peak, envelope = _measure_audio(payload, event["channels"])
                    track = event["track"]
                    peaks[track] = max(peaks[track], peak)
                    with self._lock:
                        self._levels[track] = peak
                        self._waveforms[track].extend(envelope)
            except Exception as exc:
                failure = exc
            finally:
                live = False
                if capture is not None:
                    try:
                        capture.stop(force=failure is not None)
                    except Exception as exc:
                        live = getattr(exc, "resource_live", True)
                        failure = failure or exc
                with self._lock:
                    self._previewing = False
                    self._levels.update(peaks)
                    if live:
                        self._state = "unavailable"
                if token is not None and not live:
                    self.voice.release_meeting(token)
            if failure is not None:
                raise failure
            return {"enabled": enabled, "peaks": peaks, "errors": tuple(sorted(errors))}

        return self._file_work(work, kind="preview")

    def start(self, settings, title=""):
        if isinstance(settings, dict):
            settings = resolve_meeting_settings(settings)
        with self._lock:
            if (self._closed or self._retention_active or self._processing
                    or self._final_copy_active or self._state != "idle"):
                return False
            if self._play_thread and self._play_thread.is_alive():
                return False
            defaults = self._privacy_defaults
            notice = defaults.get("recording_notice") if isinstance(defaults, dict) else None
            notice_enabled = notice.get("enabled", False) if isinstance(notice, dict) else (
                defaults.get("recording_notice_enabled", False) if isinstance(defaults, dict) else False
            )
            if notice_enabled and not self._recording_consent_granted:
                self._error = tr("Confirme o aviso de gravação antes de iniciar.")
                return False
            # Consent is one explicit acknowledgement for one recording start.
            self._recording_consent_granted = False
            title = initial_recording_title(title)
            self._generation += 1
            self._state, self._error = "starting", ""
            self._session_id = None
            self._recording_settings = settings
            self._recording_endpoints.clear()
            self._recording_error = ""
            self._recording_attempt = self._generation
            self._source_errors.clear()
            self._capture_health.clear()
            self._no_audio_alerted.clear()
            self._elapsed = 0.0
            self._output_path = ""
            self._postprocess = ""
            self._audio_export_progress = None
            self._levels = {"microphone": 0.0, "system": 0.0}
            for values in self._waveforms.values():
                values.clear()
            self._started = time.monotonic()
            self._stop.clear()
            self._cancel.clear()
            self._commands = queue.Queue(maxsize=16)
            self._thread = threading.Thread(target=self._capture,
                                            args=(settings, title, self._generation), daemon=True)
            self._thread.start()
            return True

    def stop(self):
        with self._lock:
            if self._state not in {"starting", "recording", "paused", "stopping"}:
                return False
            self._stop.set()
            self._state = "stopping"
            return True

    def _enqueue(self, command):
        with self._lock:
            if self._state not in {"recording", "paused"}:
                return False
            try:
                self._commands.put_nowait(command)
            except queue.Full:
                return False
            return True

    def pause(self):
        return self._enqueue("pause")

    def resume(self):
        return self._enqueue("resume")

    def toggle(self, settings):
        # Hotkey path: only state checks and thread launch; no capture/disk/joins.
        with self._lock:
            active = self._state != "idle"
        return self.stop() if active else self.start(settings)

    def _capture(self, settings, title, generation):
        token, session, capture = None, None, None
        error, clean_stop, final_status = "", True, "failed"
        try:
            if settings.destination and (not os.path.isabs(settings.destination)
                                         or not os.path.isdir(settings.destination)):
                raise ValueError(tr("A pasta padrão de gravações não existe ou não é absoluta."))
            token = self.voice.reserve_for_meeting()
            if self._stop.is_set():
                final_status = "cancelled"
                return
            session_settings = settings.payload()
            # The output directory can contain a user name or client folder.
            # It is an app preference, not recording provenance.
            session_settings.pop("meeting_destination", None)
            session = self.store.begin(session_settings, title)
            with self._lock:
                self._session_id = session
            capture = self.capture_factory()
            with self._lock:
                self._started = time.monotonic()
            capture.start(settings, generation)
            with self._lock:
                if not self._stop.is_set():
                    self._state = "recording"
            sent_stop, deadline = False, None
            while True:
                if self._stop.is_set() and not sent_stop:
                    capture.command("stop")
                    sent_stop, deadline = True, time.monotonic() + 8
                if deadline is not None and time.monotonic() > deadline:
                    raise RuntimeError(tr("O capturador não confirmou a parada; o áudio parcial foi preservado."))
                try:
                    command = self._commands.get_nowait()
                except queue.Empty:
                    command = None
                if command and not sent_stop:
                    capture.command(command)
                    self.store.add_event(session, {"type": command, "timestamp": time.monotonic() - self._started})
                    with self._lock:
                        if not self._stop.is_set():
                            self._state = "paused" if command == "pause" else "recording"
                item = capture.read_event(timeout=0.1)
                if item is None:
                    continue
                event, payload = item
                if event["type"] == "stopped":
                    self.store.add_event(session, {"type": "recording_stopped",
                        "timestamp": time.monotonic() - self._started,
                        "clock": "controller_monotonic"})
                    break
                if event["type"] == "audio":
                    self.store.append_audio(session, event, payload)
                    peak, envelope = _measure_audio(payload, event["channels"])
                    with self._lock:
                        self._levels[event["track"]] = peak
                        self._waveforms[event["track"]].extend(envelope)
                else:
                    self.store.add_event(session, event)
                    if event["type"] == "source_changed" and event.get("track") in ("microphone", "system"):
                        with self._lock:
                            self._recording_endpoints[event["track"]] = event.get("endpoint_id")
                    if event["type"] == "capture_health" and event.get("track") in ("microphone", "system"):
                        track = event["track"]
                        with self._lock:
                            self._capture_health[track] = {
                                key: event[key] for key in ("state", "reason", "packets", "frames",
                                                           "last_packet_age", "recovery_attempt")
                            }
                            # Alert once per outage: an absent endpoint, or a
                            # reopen that keeps failing at the capped cadence.
                            silent = (event["state"] == "disconnected"
                                      or (event["state"] == "recovering" and event["recovery_attempt"] >= 6))
                            alert = silent and track not in self._no_audio_alerted
                            if alert:
                                self._no_audio_alerted.add(track)
                                outage = tr(
                                    "A gravação não está recebendo áudio do {source}. Reconecte o dispositivo; "
                                    "a gravação continua e retoma quando ele voltar.",
                                    source=tr("microfone") if track == "microphone" else tr("sistema"))
                            elif event["state"] == "receiving":
                                self._no_audio_alerted.discard(track)
                        if alert:
                            self.notify(outage)
                    reason = str(event.get("reason", ""))
                    loss = event["type"] == "gap" and _gap_loses_audio(event, reason)
                    if event["type"] == "source_error" or loss:
                        with self._lock:
                            first_loss = event.get("track", "unknown") not in self._source_errors
                            self._source_errors.add(event.get("track", "unknown"))
                            # A reopen keeps the recording going; its health
                            # events decide whether the user must act.
                            reopening = event["type"] == "gap" and "capture_interruption" in reason
                            dropped = _native_dropped_seconds(event, reason)
                            if not reopening and dropped is not None:
                                source = tr("microfone") if event.get("track") == "microphone" else tr("sistema")
                                self._error = tr(
                                    "O driver de áudio descartou {milliseconds} ms do {source}; a gravação continua.",
                                    milliseconds=max(1, round(dropped * 1000)), source=source)
                            elif not reopening:
                                detail = str(event.get("message") or reason or tr("Uma fonte foi interrompida."))[:1024]
                                self._error = tr("Verifique a captura de áudio: {detail}", detail=detail)
                        # A sub-second driver drop is recorded and marks the
                        # meeting partial, but the user cannot act on it, so
                        # it does not interrupt the meeting with a toast.
                        if first_loss and not reopening and (dropped is None or dropped >= 1.0):
                            self.notify(self._error)
        except Exception as exc:
            # Never log native buffers, transcript contents, or helper diagnostics.
            error = str(exc)
        finally:
            if capture is not None:
                try:
                    capture.stop(force=bool(error))
                except Exception as exc:
                    clean_stop = not getattr(exc, "resource_live", True)
                    error = error or str(exc)
            if session is not None:
                try:
                    final_status = "failed" if error else "partial" if self._source_errors else "completed"
                    self.store.finish(session, final_status, error or self._error or None)
                    if not error and not self._closed:
                        self.store.begin_revision(session, settings.profile, settings.language, status="pending")
                    if not error:
                        self._queue_projection(session)
                except Exception:
                    error = error or tr("Não foi possível finalizar os metadados; a recuperação ocorrerá ao reabrir.")
            admitted = False
            if session is not None and not error and clean_stop:
                # Checked under the lock shutdown takes to close, so a quit
                # either prevents this job or finds it running and cancels it.
                with self._lock:
                    admitted = not self._closed
                    if admitted:
                        self._state = "postprocessing"
                        self._processing = True
                        self._processing_session = session
                        self._processing_kind = "final_audio"
                        # A fresh event: no cancel aimed at the capture or an
                        # earlier job can skip the final audio, transcript or summary.
                        self._cancel = threading.Event()
            if admitted:
                try:
                    postprocess_errors, postprocess_resource_live = self._postprocess_recording(
                        session, title, settings)
                    if postprocess_resource_live:
                        clean_stop = False
                    if postprocess_errors:
                        error = tr("A gravação foi preservada, mas {errors}", errors="; ".join(postprocess_errors))
                except Exception as exc:
                    # A second persistence failure must still settle admission.
                    # Unknown native resource ownership requires a restart.
                    clean_stop = False
                    error = tr("A gravação foi preservada, mas {errors}", errors=str(exc))
            if token is not None and clean_stop:
                try:
                    self.voice.release_meeting(token)
                except Exception:
                    # Unknown resource ownership must block a new capture,
                    # but cannot strand the completed recording as processing.
                    clean_stop = False
                    error = error or tr(
                        "A gravação foi preservada, mas não foi possível liberar os recursos de áudio. Reinicie o aplicativo.")
            with self._lock:
                self._error = error or self._error
                self._recording_error = self._error
                self._elapsed = max(0.0, time.monotonic() - self._started)
                self._last_status = final_status
                self._levels = {"microphone": 0.0, "system": 0.0}
                self._processing = False
                self._processing_session = None
                self._processing_kind = None
                self._cancel.clear()
                # Retain the reservation and block a new capture if teardown is unproven.
                self._state = "idle" if clean_stop else "unavailable"
            if error:
                self.notify(error)

    def _postprocess_recording(self, session_id, title, settings):
        """Create the final MP3, transcribe locally, then generate a summary.

        Reuse verified models and prepare missing models when enabled by the
        application. The legacy workflow switches remain compatibility fields.
        """
        errors = []
        resource_live = False
        audio_saved = False
        try:
            with self._lock:
                self._postprocess = tr("Gerando o áudio final")
            destination = _final_audio_path(self.root, settings, session_id, title)
            self._export_audio(
                session_id, destination, save_final=True,
                enhance_microphone=settings.voice_boost,
            )
            audio_saved = True
        except Exception as exc:
            # The raw tracks stay canonical; transcription reads them instead.
            errors.append(tr("não foi possível gerar o áudio final: {error}", error=exc))

        transcription_ready = False
        if not self._cancel.is_set():
            try:
                transcription_profile = self._prepare_transcription_profile(settings.profile, self._cancel)
                _check_request_cancelled(self._cancel)
                if transcription_profile:
                    with self._lock:
                        self._postprocess = tr("Transcrevendo localmente")
                        self._processing_kind = "transcription"
                    from meeting_transcription import transcribe_meeting
                    from voice_catalog import default_language_for_profile
                    self.store.save_processing_state(session_id, "transcription", "processing")
                    transcribe_meeting(
                        self.store, session_id, transcription_profile,
                        default_language_for_profile(transcription_profile, settings.language),
                        self.voice.cache_dir, cancel_event=self._cancel,
                    )
                    if self._cancel.is_set():
                        self.store.save_processing_state(session_id, "transcription", "cancelled")
                        errors.append(tr("o processamento automático foi cancelado"))
                    else:
                        self.store.save_processing_state(session_id, "transcription", "completed")
                        self._refine_automatic_title(session_id)
                        transcription_ready = True
                        self._queue_projection(session_id)
            except Exception as exc:
                if getattr(exc, "resource_live", False):
                    resource_live = True
                cancelled = self._cancel.is_set()
                self.store.save_processing_state(session_id, "transcription",
                                                "cancelled" if cancelled else "failed", str(exc)[:4096])
                errors.append(tr("o processamento automático foi cancelado") if cancelled else
                              tr("a transcrição automática falhou: {error}", error=exc))

        if transcription_ready and not self._cancel.is_set():
            try:
                if self._prepare_models and not any(
                        isinstance(segment.get("text"), str) and segment["text"].strip()
                        for segment in self.library.get_transcript(session_id)):
                    self.store.save_processing_state(session_id, "summary", "skipped")
                else:
                    self._run_summary(session_id, settings.summary_model)
            except Exception as exc:
                cancelled = self._cancel.is_set()
                self.store.save_processing_state(session_id, "summary",
                                                "cancelled" if cancelled else "failed", str(exc)[:4096])
                errors.append(tr("o processamento automático foi cancelado") if cancelled else
                              tr("o resumo automático falhou: {error}", error=exc))

        if self._cancel.is_set() and not errors:
            errors.append(tr("o processamento automático foi cancelado"))

        # Raw capture is the fallback for every step above, so it is removed
        # only after the verified MP3 and all automatic processing succeeded.
        if audio_saved and not errors and not self._cancel.is_set():
            try:
                self._compact_capture(session_id)
            except Exception as exc:
                errors.append(tr("não foi possível liberar os arquivos temporários: {error}", error=exc))
        elif audio_saved:
            self.store.save_processing_state(
                session_id, "capture_cleanup", "skipped",
                "Raw capture was kept because automatic processing did not complete.")
        with self._lock:
            self._postprocess = tr("Pós-processamento concluído") if not errors else tr("Processamento interrompido; tente novamente.")
        return errors, resource_live

    def _prepare_transcription_profile(self, preferred, cancel_event):
        profile = self._installed_voice_profile(preferred)
        if profile or cancel_event.is_set() or not self._prepare_models:
            return profile
        from voice_catalog import DEFAULT_PROFILE, catalog_entry
        from voice_models import download_model

        entry = catalog_entry(preferred) or catalog_entry(DEFAULT_PROFILE)
        self._model_preparation_step("transcription", tr("Preparando a transcrição local…"))
        try:
            download_model(entry, self.voice.cache_dir, cancel_event=cancel_event)
        except Exception as exc:
            _check_request_cancelled(cancel_event)
            raise ModelPreparationError(tr("Não foi possível preparar a transcrição. Verifique sua conexão e o espaço em disco e tente novamente.")) from exc
        _check_request_cancelled(cancel_event)
        return entry["profile"]

    def _prepare_summary_model(self, preferred, cancel_event, *, exact=False):
        from summary_catalog import DEFAULT_SUMMARY_MODEL, summary_catalog_entry
        from summary_models import download_summary_model, summary_model_is_installed

        entry = summary_catalog_entry(preferred) or summary_catalog_entry(DEFAULT_SUMMARY_MODEL)
        selected = entry["id"]
        if exact:
            model = selected if summary_model_is_installed(selected) else None
        else:
            model = self._installed_summary_model(preferred)
        if model or cancel_event.is_set() or not self._prepare_models:
            return model
        if not exact and entry["requires_acceptance"]:
            entry = summary_catalog_entry(DEFAULT_SUMMARY_MODEL)
            selected = entry["id"]
        if entry["requires_acceptance"]:
            raise ModelPreparationError(tr("Aceite a licença deste modelo em Configurações → Modelos para usá-lo."))
        self._model_preparation_step("summary", tr("Preparando o resumo local…"))
        try:
            download_summary_model(selected, cancel_event=cancel_event)
        except Exception as exc:
            _check_request_cancelled(cancel_event)
            raise ModelPreparationError(tr("Não foi possível preparar o resumo. Verifique sua conexão e o espaço em disco e tente novamente.")) from exc
        _check_request_cancelled(cancel_event)
        return selected

    def _model_preparation_step(self, kind, text):
        with self._lock:
            self._postprocess = text
            if self._state == "postprocessing":
                self._processing_kind = kind

    def installed_transcription_profile(self, preferred=None):
        """Read installed-only ASR selection on an IO worker, using the pipeline's fallback order."""
        if self.voice is None:
            return None
        if preferred is None:
            preferred = getattr(getattr(self.voice, "settings", None), "profile", None)
        return self._installed_voice_profile(preferred, refresh_manifest=False)

    def _installed_voice_profile(self, preferred, *, refresh_manifest=True):
        """Return the preferred installed ASR profile, then the default, then catalog order."""
        from voice_catalog import DEFAULT_PROFILE, catalog_entry, selectable_catalog
        from voice_models import model_is_installed

        entries = []
        for profile in (preferred, DEFAULT_PROFILE):
            entry = catalog_entry(profile)
            if entry is not None and entry not in entries:
                entries.append(entry)
        entries.extend(entry for entry in selectable_catalog() if entry not in entries)
        read_errors = []
        for entry in entries:
            try:
                installed = (model_is_installed(entry, self.voice.cache_dir) if refresh_manifest
                             else model_is_installed(entry, self.voice.cache_dir, refresh_manifest=False))
                if installed:
                    return entry["profile"]
            except (OSError, TypeError, ValueError) as exc:
                if not refresh_manifest:
                    read_errors.append(exc)
                continue
        if read_errors:
            raise OSError("Installed transcription inventory could not be verified") from read_errors[0]
        return None

    @staticmethod
    def _installed_summary_model(preferred):
        """Return the preferred installed summary model, then catalog order."""
        from summary_catalog import summary_catalog, summary_catalog_entry
        from summary_models import summary_model_is_installed

        entries = []
        preferred_entry = summary_catalog_entry(preferred)
        if preferred_entry is not None:
            entries.append(preferred_entry)
        entries.extend(entry for entry in summary_catalog() if entry not in entries)
        for entry in entries:
            try:
                if summary_model_is_installed(entry["id"]):
                    return entry["id"]
            except (OSError, TypeError, ValueError):
                continue
        return None

    def _queue_projection(self, session_id):
        """Queue disposable indexing without making capture/finalization depend on it."""
        try:
            return self.library.queue_index_session(session_id)
        except Exception:
            # Canonical metadata/transcript/audio already committed.  A missing,
            # locked, or unavailable index is repaired by a later reconcile.
            return None

    def list_sessions_page(self, *, limit=50, cursor=None, offset=0, query="", status="", **filters):
        """Read one bounded library page on the controller's IO worker."""
        return self.library.list_sessions_page(
            limit=limit, cursor=cursor, offset=offset, query=query, status=status, **filters,
        )

    list_sessions_cursor = list_sessions_page

    def list_sessions(self, offset=0, limit=50, query="", status="", **filters):
        # Compatibility wrapper retained for existing manager callers.  New
        # UI code consumes the keyset page seam above.
        return self.library.list_sessions(offset, limit, query, status=status, **filters)

    def search_library(self, query, *, limit=50, offset=0, **filters):
        return self.library.search(query, limit=limit, offset=offset, **filters)

    search = search_library

    def resolve_search_result(self, result):
        return self.library.resolve_search_result(result)

    def index_state(self):
        return self.library.index_state

    def list_collections(self, *, include_archived=True):
        return self.library.list_collections(include_archived=include_archived)

    def list_series(self, *, include_archived=True):
        return self.library.list_series(include_archived=include_archived)

    def save_collection(self, value, *, expected_generation):
        return self.library.save_collection(value, expected_generation=expected_generation)

    create_collection = save_collection
    update_collection = save_collection

    def save_series(self, value, *, expected_generation):
        return self.library.save_series(value, expected_generation=expected_generation)

    create_series = save_series
    update_series = save_series

    def assign_organization(self, session_id, *, collection_ids=None, tags=None, people=None,
                            series_id=_UNSET, expected_generation=_UNSET):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        kwargs = {
            "collection_ids": collection_ids, "tags": tags, "people": people,
            "expected_generation": expected,
        }
        if series_id is not _UNSET:
            kwargs["series_id"] = series_id
        return self._annotation_result(session_id, self.library.assign_organization(session_id, **kwargs))

    def preview_organization_batch(self, session_ids, **changes):
        return self.library.preview_organization_batch(session_ids, **changes)

    def assign_organization_batch(self, session_ids, *, expected_generations, cancel_event=None, **changes):
        return self.library.assign_organization_batch(
            session_ids, expected_generations=expected_generations,
            cancel_event=cancel_event or self._cancel, **changes,
        )

    def rebuild_index(self, *, cancel_event=None, progress=None):
        """Rebuild the disposable catalog without blocking canonical reads."""
        if not self._index_rebuild_lock.acquire(blocking=False):
            raise RuntimeError(tr("A reconstrução do índice já está em andamento."))
        event = cancel_event or self._index_rebuild_cancel
        if cancel_event is None:
            event.clear()
        with self._lock:
            self._index_rebuild_progress = {"done": 0, "total": None, "state": "rebuilding"}

        def report(done, total):
            with self._lock:
                self._index_rebuild_progress = {
                    "done": done, "total": total, "state": "rebuilding",
                }
            if progress is not None:
                progress(done, total)

        try:
            result = self.library.reconcile(cancel_event=event, progress=report)
            with self._lock:
                self._index_rebuild_progress = {
                    "done": result.get("sessions", 0) if isinstance(result, dict) else 0,
                    "total": result.get("sessions") if isinstance(result, dict) else None,
                    "state": result.get("state", "ready") if isinstance(result, dict) else "ready",
                }
            return result
        except Exception:
            with self._lock:
                self._index_rebuild_progress = {
                    "done": self._index_rebuild_progress.get("done", 0),
                    "total": self._index_rebuild_progress.get("total"),
                    "state": "cancelled" if event.is_set() else "failed",
                }
            raise
        finally:
            self._index_rebuild_lock.release()

    def cancel_rebuild_index(self):
        self._index_rebuild_cancel.set()
        return True

    def rebuild_progress(self):
        with self._lock:
            return dict(self._index_rebuild_progress)

    def get_session(self, session_id, include_events=True):
        metadata = self.library.get_session(session_id, include_events=include_events)
        generation = metadata.get("annotation_generation", 0)
        if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0:
            with self._lock:
                self._annotation_generations[session_id] = generation
        metadata.setdefault("annotation_generation", 0)
        return metadata

    def delete_session(self, session_id):
        """Move a completed meeting to recoverable app trash.

        The controller is the user-facing deletion seam. Direct canonical
        ``MeetingLibrary.delete`` fails closed; permanent purge has its own
        explicit method and confirmation token.
        """
        return self._run_retention(lambda retention: retention.trash_meeting(
            session_id, confirm=True,
        ))

    def retention_plan(self, session_id, policy=None, *, tracks=None, override=None):
        return self._run_retention(lambda retention: retention.plan(
            session_id, policy, tracks=tracks, override=override,
        ))

    plan_retention = retention_plan

    def apply_retention(self, plan, *, confirm=False, permanent=False):
        return self._run_retention(lambda retention: retention.apply(
            plan, confirm=confirm, permanent=permanent,
        ))

    def list_trash(self):
        return self._run_retention(lambda retention: retention.list_trash())

    def restore_session(self, session_id):
        return self._run_retention(lambda retention: retention.restore(session_id))

    restore_from_trash = restore_session

    def purge_session(self, session_id, *, confirm=False):
        return self._run_retention(lambda retention: retention.purge(
            session_id, confirm=confirm,
        ))

    permanently_delete_session = purge_session

    def empty_trash(self, *, confirm=False):
        return self._run_retention(lambda retention: retention.empty_trash(confirm=confirm))

    def recover_retention_operations(self):
        """Reconcile interrupted local operations before admitting capture."""
        def recover(retention):
            results = list(retention.recover_operations())
            for session_id in self._all_session_ids():
                journal = Path(self.store._session_dir(session_id)) / "capture-compaction.json"
                if not journal.is_file():
                    continue
                with journal.open(encoding="utf-8") as handle:
                    operation = json.load(handle)
                if operation.get("state") in {"complete", "rolled_back"}:
                    continue
                recovered = recover_capture_compaction(self.store, session_id)
                # Before the canonical commit, recovery restores working data.
                # The existing verification is checked again before retrying.
                self._compact_capture(session_id)
                results.append(recovered)
            return results
        return self._run_retention(recover)

    startup_recover_retention = recover_retention_operations

    def _raw_retention_policy(self, tracks=None, policy=None):
        from meeting_retention import RetentionPolicy

        if policy is None:
            defaults = self.library.read_retention_defaults()
            policy = defaults.get(
                "raw_audio",
                defaults.get("raw_audio_policy", defaults.get("raw_tracks")),
            )
            if tracks is None and defaults.get("raw_audio_tracks") is not None:
                tracks = defaults.get("raw_audio_tracks")
        if policy is None:
            policy = RetentionPolicy.raw_tracks(after_days=0, tracks=tracks or ())
        else:
            policy = RetentionPolicy.from_value(policy)
            if policy.mode == "keep":
                policy = RetentionPolicy.raw_tracks(
                    after_days=0 if policy.after_days is None else policy.after_days,
                    tracks=policy.tracks,
                    purge_after_days=policy.purge_after_days,
                )
            elif policy.mode != "raw_tracks":
                raise ValueError(tr("A política selecionada não é de remoção de áudio raw."))
        if tracks is not None:
            policy = RetentionPolicy.raw_tracks(
                after_days=0 if policy.after_days is None else policy.after_days,
                tracks=tracks,
                purge_after_days=policy.purge_after_days,
            )
        return policy

    def plan_raw_tracks(self, session_id, tracks=None, *, policy=None):
        resolved = self._raw_retention_policy(tracks, policy)
        return self._run_retention(lambda retention: retention.plan(
            session_id, resolved, tracks=resolved.tracks,
        ))

    plan_raw_audio = plan_raw_tracks

    def sweep_retention(self):
        """Apply the automatic retention settings to every eligible recording.

        The settings are the user's standing consent, so plans apply without a
        per-recording prompt. Whole recordings older than their limit move to
        the restorable trash. Eligibility is the planner's (age, final state,
        no active lease). Legacy source policies never discard recovery data. The
        pass is skipped while the controller is busy rather than waiting.
        """
        from meeting_retention import RetentionPolicy

        defaults = self.library.read_retention_defaults()
        trash_days = defaults.get("trash_days", 30.0)
        policies = []
        whole = defaults.get("whole_meeting")
        whole = RetentionPolicy.from_value(whole) if isinstance(whole, dict) else None
        if whole is not None and whole.mode == "whole_meeting" and whole.after_days is not None:
            policies.append(("trashed", RetentionPolicy.whole_meeting(
                after_days=whole.after_days, purge_after_days=trash_days)))
        # Legacy source-retention settings no longer trigger hidden deletions.
        # New working captures use verified, journaled MP3 compaction instead.
        counts = {"trashed": 0, "raw_removed": 0}
        if not policies:
            return {**counts, "errors": [], "active": False}
        errors = []

        def sweep(retention):
            for key, policy in policies:
                # Re-list per policy: recordings trashed by the first pass are gone.
                for session_id in self._all_session_ids():
                    try:
                        plan = retention.plan(session_id, policy)
                        if plan.eligible:
                            retention.apply(plan, confirm=True)
                            counts[key] += 1
                    except Exception as exc:  # one bad recording must not stop the pass
                        errors.append(type(exc).__name__)

        try:
            self._run_retention(sweep)
        except RuntimeError:
            return {**counts, "errors": [], "active": True, "busy": True}
        return {**counts, "errors": errors, "active": True}

    def _all_session_ids(self):
        from meeting_store import MAX_LIST_LIMIT

        session_ids, offset = [], 0
        while True:
            page = self.store.list_sessions(offset=offset, limit=MAX_LIST_LIMIT)
            session_ids.extend(item["id"] for item in page if isinstance(item, dict) and item.get("id"))
            if len(page) < MAX_LIST_LIMIT:
                return session_ids
            offset += MAX_LIST_LIMIT

    def apply_raw_tracks(self, plan, *, confirm=False):
        return self.apply_retention(plan, confirm=confirm)

    remove_raw_tracks = apply_raw_tracks

    def get_transcript(self, session_id, revision=None, offset=0, limit=TRANSCRIPT_LIMIT):
        """Return one bounded transcript window without retaining the full JSONL file."""
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError(tr("O deslocamento da transcrição é inválido."))
        if limit is None:
            limit = TRANSCRIPT_LIMIT
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(tr("O limite da transcrição é inválido."))
        limit = min(limit, TRANSCRIPT_LIMIT)
        return list(itertools.islice(self.library.get_transcript(session_id, revision), offset, offset + limit))

    def get_transcript_preview(self, session_id, revision=None, style="full_text", max_chars=None,
                               speakers=None):
        """Return a formatted transcript preview without changing canonical data."""
        from meeting_text import transcript_preview

        options = {"style": style, "speakers": speakers}
        if max_chars is not None:
            options["max_chars"] = max_chars
        return transcript_preview(self.library.get_transcript(session_id, revision), **options)

    def get_transcript_page(self, session_id, revision=None, offset=0, limit=TRANSCRIPT_PAGE_SIZE):
        """Return a bounded page plus navigation metadata for the transcript workspace."""
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError(tr("O deslocamento da transcrição é inválido."))
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(tr("O limite da transcrição é inválido."))
        limit = min(limit, TRANSCRIPT_LIMIT)
        values = list(itertools.islice(
            self.library.get_transcript(session_id, revision), offset, offset + limit + 1,
        ))
        return {
            "segments": values[:limit],
            "offset": offset,
            "limit": limit,
            "has_previous": offset > 0,
            "has_more": len(values) > limit,
            "revision": revision,
        }

    def _annotation_expected_generation(self, session_id, expected_generation):
        if expected_generation is not _UNSET:
            return expected_generation
        with self._lock:
            cached = self._annotation_generations.get(session_id)
        if cached is not None:
            return cached
        current = self.library.read_annotations(session_id)
        generation = current.get("generation", 0)
        with self._lock:
            self._annotation_generations[session_id] = generation
        return generation

    def _annotation_result(self, session_id, result):
        generation = result.get("generation") if isinstance(result, dict) else None
        if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0:
            with self._lock:
                self._annotation_generations[session_id] = generation
        return result

    def get_annotations(self, session_id, revision=None, active_only=False):
        result = self.library.read_annotations(
            session_id, revision=revision, active_only=active_only,
        )
        return self._annotation_result(session_id, result)

    def create_speaker_label(self, session_id, value=None, *, expected_generation=_UNSET, **fields):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.create_speaker_label(
            session_id, value, expected_generation=expected, **fields,
        ))

    def add_speaker_label(self, session_id, revision, segment_id, label, *, expected_generation=_UNSET,
                          note="", label_id=None):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.add_speaker_label(
            session_id, revision, segment_id, label, expected_generation=expected,
            note=note, label_id=label_id,
        ))

    save_speaker_label = add_speaker_label

    def set_speaker_label(self, session_id, revision, segment_id, label, *, expected_generation=_UNSET,
                          note="", label_id=None):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.set_speaker_label(
            session_id, revision, segment_id, label, expected_generation=expected,
            note=note, label_id=label_id,
        ))

    def update_speaker_label(self, session_id, label_id, patch=None, *, expected_generation=_UNSET,
                             **fields):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.update_speaker_label(
            session_id, label_id, patch, expected_generation=expected, **fields,
        ))

    edit_speaker_label = update_speaker_label

    def delete_speaker_label(self, session_id, label_id, *, expected_generation=_UNSET):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.delete_speaker_label(
            session_id, label_id, expected_generation=expected,
        ))

    remove_speaker_label = delete_speaker_label

    def create_highlight(self, session_id, value=None, *, expected_generation=_UNSET, **fields):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.create_highlight(
            session_id, value, expected_generation=expected, **fields,
        ))

    def add_highlight(self, session_id, revision, start, end, track, segment_ids, *,
                      expected_generation=_UNSET, label="", note="", highlight_id=None):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.add_highlight(
            session_id, revision, start, end, track, segment_ids,
            expected_generation=expected, label=label, note=note, highlight_id=highlight_id,
        ))

    save_highlight = add_highlight

    def update_highlight(self, session_id, highlight_id, patch=None, *, expected_generation=_UNSET,
                         **fields):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.update_highlight(
            session_id, highlight_id, patch, expected_generation=expected, **fields,
        ))

    edit_highlight = update_highlight

    def delete_highlight(self, session_id, highlight_id, *, expected_generation=_UNSET):
        expected = self._annotation_expected_generation(session_id, expected_generation)
        return self._annotation_result(session_id, self.library.delete_highlight(
            session_id, highlight_id, expected_generation=expected,
        ))

    remove_highlight = delete_highlight

    def export_highlight_clip(self, session_id, highlight, path):
        from meeting_files import export_highlight_clip
        return self._file_work(lambda: export_highlight_clip(
            self.store, session_id, highlight, path, cancel_event=self._cancel,
        ), session_id=session_id, kind="export")

    def rename_session(self, session_id, title, *, expected_generation=_UNSET):
        """Rename a recording without rewriting legacy notes or bookmarks."""
        expected = self._annotation_expected_generation(session_id, expected_generation)
        self._annotation_result(session_id, self.library.update_annotations(
            session_id, {"title": title}, expected_generation=expected,
        ))
        return True

    def update_notes(self, session_id, title, notes, bookmarks=None, expected_generation=_UNSET):
        fields = {"title": title, "notes": notes}
        if bookmarks is not None:
            fields["bookmarks"] = bookmarks
        expected = self._annotation_generations.get(session_id) if expected_generation is _UNSET else expected_generation
        kwargs = ({"expected_generation": expected}
                  if expected_generation is not _UNSET or expected is not None else {})
        result = self.library.update_annotations(session_id, fields, **kwargs)
        with self._lock:
            self._annotation_generations[session_id] = result["generation"]
        return True

    def update_summary(self, session_id, text, expected_generation=_UNSET):
        expected = self._annotation_generations.get(session_id) if expected_generation is _UNSET else expected_generation
        kwargs = ({"expected_generation": expected}
                  if expected_generation is not _UNSET or expected is not None else {})
        result = self.library.update_annotations(
            session_id, {"reviewed_summary": text}, **kwargs,
        )
        with self._lock:
            self._annotation_generations[session_id] = result["generation"]
        return True

    def _launch_processing(self, function, session_id=None, *, kind):
        with self._lock:
            if (self._closed or self._retention_active or self._processing
                    or self._final_copy_active or self._state != "idle"):
                return False
            self._processing = True
            self._processing_session = session_id
            self._processing_kind = kind
            self._audio_export_progress = None
            self._postprocess = ""
            self._error = ""
            self._cancel.clear()

            def worker():
                try:
                    function()
                except Exception as exc:
                    with self._lock:
                        self._error = str(exc)
                    self.notify(str(exc))
                finally:
                    with self._lock:
                        self._processing = False
                        self._processing_session = None
                        self._processing_kind = None
                        # A cancel belongs to the job it stopped; reads that
                        # default to this event must not inherit it.
                        self._cancel.clear()

            self._processing_thread = threading.Thread(target=worker, daemon=True)
            self._processing_thread.start()
            return True

    def transcribe(self, session_id, profile, language, preferred_summary=None):
        def work():
            try:
                self._transcribe_and_summarize(session_id, profile, language, preferred_summary)
            except Exception:
                if self._prepare_models:
                    self._queue_projection(session_id)
                if not self._cancel.is_set():
                    raise
        return self._launch_processing(work, session_id=session_id, kind="transcription")

    def _transcribe_and_summarize(self, session_id, profile, language, preferred_summary=None):
        """Run transcription and summary on one processing lane."""
        from meeting_transcription import transcribe_meeting
        from voice_runtime import VoiceRuntimeError

        token = None
        release = True
        try:
            self._processing_step("transcription")
            self.store.save_processing_state(session_id, "transcription", "processing")
            try:
                try:
                    token = self.voice.reserve_for_meeting()
                except VoiceRuntimeError as exc:
                    if getattr(exc, "resource_live", False):
                        raise
                    raise ModelPreparationError(str(exc)) from exc
                if self._prepare_models:
                    from voice_catalog import default_language_for_profile
                    profile = self._prepare_transcription_profile(profile, self._cancel)
                    _check_request_cancelled(self._cancel)
                    language = default_language_for_profile(profile, language)
                self._model_preparation_step("transcription", tr("Transcrevendo localmente"))
                transcribe_meeting(
                    self.store, session_id, profile, language,
                    self.voice.cache_dir, cancel_event=self._cancel,
                )
            except Exception as exc:
                if getattr(exc, "resource_live", False):
                    release = False
                    with self._lock:
                        self._state = "unavailable"
                self.store.save_processing_state(session_id, "transcription",
                                                "cancelled" if self._cancel.is_set() else "failed", str(exc)[:4096])
                raise
            if self._cancel.is_set():
                self.store.save_processing_state(session_id, "transcription", "cancelled")
                return False
            self.store.save_processing_state(session_id, "transcription", "completed")
            self._refine_automatic_title(session_id)
            self._queue_projection(session_id)
            # Silence is a successful import/transcription with no summary evidence.
            if not any(isinstance(segment.get("text"), str) and segment["text"].strip()
                       for segment in self.library.get_transcript(session_id)):
                self.store.save_processing_state(session_id, "summary", "skipped")
                return True
            if preferred_summary is None:
                metadata = self.library.get_session(session_id)
                stored = metadata.get("settings") if isinstance(metadata, dict) else None
                preferred_summary = stored.get("meeting_summary_model") if isinstance(stored, dict) else None
            self._run_summary(session_id, preferred_summary)
            return True
        except Exception as exc:
            if getattr(exc, "resource_live", False):
                release = False
                with self._lock:
                    self._state = "unavailable"
            raise
        finally:
            if release and token is not None:
                self.voice.release_meeting(token)

    def _summary_route(self, preferred, *, keep_local_choice=False):
        if self._settings_getter is None:
            return "local", preferred
        provider, model = resolve_summary_route(self._settings_getter())
        if provider == "local" and keep_local_choice and preferred is not None:
            model = preferred
        return provider, model

    def _authorize_summary_request(self, provider, model):
        # A running job keeps one route. A setting change stops any later
        # requests in that job, including reductions of long transcripts.
        if self._summary_route(None) != (provider, model):
            raise RuntimeError(tr("O provedor ou o modelo de resumo mudou. Gere o resumo novamente."))

    def _run_summary(self, session_id, preferred=None, *, keep_local_choice=False):
        """Generate the session summary with the current effective route."""
        if self._cancel.is_set():
            return False
        from meeting_summary import summarize_meeting
        self._processing_step("summary")
        provider = None
        try:
            provider, model = self._summary_route(preferred, keep_local_choice=keep_local_choice)
            if provider == "local":
                model = self._prepare_summary_model(model, self._cancel)
            _check_request_cancelled(self._cancel)
            if not model:
                if provider == "local":
                    return False
                raise ValueError(tr("Informe um ID de modelo válido para o provedor de resumo."))
            self._model_preparation_step("summary", tr("Gerando o resumo local") if provider == "local"
                                         else tr("Gerando o resumo com o provedor da API"))
            self.store.save_processing_state(session_id, "summary", "processing")
            route = {} if provider == "local" else {
                "provider": provider,
                "authorize_request": lambda: self._authorize_summary_request(provider, model),
            }
            summarize_meeting(self.store, session_id, model, cancel_event=self._cancel, **route)
        except Exception as exc:
            self.store.save_processing_state(session_id, "summary",
                                            "cancelled" if self._cancel.is_set() else "failed", str(exc)[:4096])
            if provider != "local":
                raise ModelPreparationError(str(exc)) from exc
            raise
        # A result returned after the atomic write is committed even if a late
        # cancel arrives before the processing state is published.
        self.store.save_processing_state(session_id, "summary", "completed")
        self._queue_projection(session_id)
        return True

    def _refine_automatic_title(self, session_id):
        metadata = self.library.get_session(session_id)
        if self.library.has_annotation_sidecar(session_id):
            # A sidecar may contain a human title. Automatic transcription must
            # never overwrite it, even when the generated title is better.
            return
        current = metadata.get("title", "")
        refined = refine_recording_title(
            current,
            session_id,
            self.library.get_transcript(session_id),
        )
        if refined != current:
            # Keep legacy bundles sidecar-free until a human mutation occurs.
            self.library.store.update(session_id, title=refined)

    def cancel_processing(self, kinds=None):
        """Cancel the running processing job; return whether a cancel was issued.

        A capture has no job to cancel, so a request during one is refused:
        the shared event would otherwise reach the recording's automatic
        post-processing. ``kinds`` limits the cancel to those job kinds, so a
        window cancels only the work it asked for.
        """
        with self._lock:
            if self._state in CAPTURE_STATES or not self._processing:
                return False
            if kinds is not None and self._processing_kind not in kinds:
                return False
            self._cancel.set()
            return True

    def _processing_step(self, kind):
        """Report the running job's current step as its ``processing_kind``."""
        with self._lock:
            self._processing_kind = kind

    def import_model(self, profile, path):
        from voice_models import import_local_model
        def work():
            token = self.voice.reserve_for_meeting()
            try:
                import_local_model(profile, path, self.voice.cache_dir, cancel_event=self._cancel)
            finally:
                self.voice.release_meeting(token)
        return self._launch_processing(work, kind="model_import")

    def remove_summary_model(self, model, delete=None):
        """Remove a cache entry while holding the same lane as summary generation."""
        if delete is None:
            from summary_models import delete_summary_model
            delete = delete_summary_model
        return self._file_work(lambda: delete(model), kind="model_delete")

    def import_audio(self, path, settings):
        from meeting_files import import_audio
        def work():
            session_id = import_audio(self.store, path, settings, cancel_event=self._cancel)
            try:
                self._prepare_mp3(session_id, settings=settings)
            finally:
                self._queue_projection(session_id)
            transcription_profile = (settings.profile if self._prepare_models else
                                     self._installed_voice_profile(settings.profile))
            if transcription_profile and not self._cancel.is_set():
                from voice_catalog import default_language_for_profile
                try:
                    self._transcribe_and_summarize(
                        session_id, transcription_profile,
                        default_language_for_profile(transcription_profile, settings.language),
                        settings.summary_model,
                    )
                except (ModelPreparationError, ProcessingCancelled) as exc:
                    # The imported recording and verified MP3 already exist.
                    # Return its id so the library can offer a direct retry.
                    self.notify(str(exc))
            self._queue_projection(session_id)
            return session_id
        return self._file_work(work, kind="import", stop_playback=True)

    def recover_audio(self, session_id, settings=None):
        """Resume final MP3 preparation while preserving every prior artifact."""
        return self._launch_processing(
            lambda: self._prepare_mp3(session_id, settings=settings), session_id=session_id,
            kind="final_audio",
        )

    def _prepare_mp3(self, session_id, settings=None):
        self._processing_step("final_audio")
        recover_capture_compaction(self.store, session_id)
        metadata = self.store.get(session_id, include_events=False)
        if metadata.get("status") == "recording":
            raise RuntimeError(tr("Finalize a gravação antes de preparar o MP3."))
        final = metadata.get("final_audio") or {}
        path = final.get("path")
        if isinstance(path, str) and Path(path).suffix.lower() == ".mp3" and os.path.isfile(path):
            self.store.save_processing_state(session_id, "audio", "processing")
            try:
                evidence = verify_final_audio(self.store, session_id, cancel_event=self._cancel)
                prior = final.get("verification")
                if isinstance(prior, dict) and prior.get("sources_complete") is False:
                    evidence["sources_complete"] = False
                self.store.save_final_audio(session_id, path, bool(final.get("voice_boost")), verification=evidence)
                self.store.save_processing_state(session_id, "audio", "completed")
                with self._lock:
                    self._output_path = path
            except Exception as exc:
                self.store.save_processing_state(session_id, "audio", "failed", str(exc)[:4096])
                raise
        else:
            settings = settings or resolve_meeting_settings(metadata.get("settings") or {})
            destination = _final_audio_path(self.root, settings, session_id, metadata.get("title", ""))
            self._export_audio(session_id, destination, enhance_microphone=settings.voice_boost, save_final=True)
        self._compact_capture(session_id)
        self._queue_projection(session_id)

    def _compact_capture(self, session_id):
        metadata = self.store.get(session_id, include_events=False)
        final = metadata.get("final_audio") or {}
        verification = final.get("verification")
        if not isinstance(verification, dict):
            raise RuntimeError(tr("O MP3 precisa ser verificado antes de liberar espaço."))
        self._processing_step("capture_cleanup")
        self.store.save_processing_state(session_id, "capture_cleanup", "processing")
        try:
            recover_capture_compaction(self.store, session_id)
            compact_capture(self.store, session_id, {**verification, "path": final["path"]},
                            cancel_event=self._cancel)
            self.store.save_processing_state(session_id, "capture_cleanup", "completed")
        except Exception as exc:
            self.store.save_processing_state(session_id, "capture_cleanup",
                                            "cancelled" if self._cancel.is_set() else "failed", str(exc)[:4096])
            raise

    def import_wav(self, path, settings):
        return self.import_audio(path, settings)

    def export(self, session_id, path, format="markdown"):
        return self._file_work(lambda: self.library.export(
            session_id, path, format, cancel_event=self._cancel,
        ), session_id=session_id, kind="export")

    def export_transcript(self, session_id, path, *, style="full_text", revision=None,
                          speakers=None):
        """Export one complete formatted transcript through the file worker."""
        def operation():
            from meeting_files import export_transcript
            return export_transcript(
                self.store, session_id, path, style=style, revision=revision,
                speakers=speakers, cancel_event=self._cancel,
            )
        return self._file_work(operation, session_id=session_id, kind="export")

    def export_mixdown(self, session_id, path, enhance_microphone=False):
        return self._file_work(lambda: self._export_audio(
            session_id, path, enhance_microphone=enhance_microphone,
        ), session_id=session_id, kind="export")

    def _export_audio(self, session_id, path, *, enhance_microphone=False, save_final=False):
        """Publish bounded worker progress; saved means file and metadata committed."""
        def publish(stage, done, total):
            if stage == "completed" and save_final:
                stage = "finalizing"
            percent = None
            if stage == "encoding" and total:
                percent = min(99, max(0, int(done / total * 100)))
            elif stage == "finalizing":
                percent = 99
            elif stage == "completed":
                percent = 100
            labels = {
                "preparing": tr("Preparando o áudio final…"),
                "encoding": tr("Criando áudio final · {percent}%", percent=percent)
                if percent is not None else tr("Criando áudio final…"),
                "finalizing": tr("Finalizando e salvando o áudio final…"),
                "completed": tr("Áudio final salvo"),
                "cancelled": tr("Exportação cancelada; os originais foram preservados."),
                "failed": tr("Não foi possível salvar o áudio final; os originais foram preservados."),
            }
            with self._lock:
                self._audio_export_progress = {"session_id": session_id, "stage": stage,
                                               "done": done, "total": total,
                                               "percent": percent, "label": labels[stage]}
                self._postprocess = labels[stage]

        publish("preparing", 0.0, None)
        verification = {}
        missing_audio = threading.Event()

        def validate(temporary, duration):
            verification.update(verify_mp3_file(temporary, expected_duration=duration, cancel_event=self._cancel))

        try:
            # A writer admitted just before a copy may reach this point later.
            # Preparing blocks new copies; drain the admitted reader first.
            if not self._final_copy_done.wait(12):
                raise RuntimeError(tr("Uma cópia do áudio final ainda está encerrando."))
            if save_final:
                self.store.save_processing_state(session_id, "audio", "processing")
            output = export_mixdown(self.store, session_id, path,
                                    enhance_microphone=enhance_microphone,
                                    cancel_event=self._cancel, progress=publish,
                                    validate_output=validate if Path(path).suffix.lower() == ".mp3" else None,
                                    on_missing=(lambda _event: missing_audio.set()) if save_final else None)
            if save_final:
                if not verification:
                    validate(output, None)
                verification["path"] = output
                # Silence rendered for unreadable payloads still verifies at
                # full length; record it so compaction keeps the originals.
                verification["sources_complete"] = not missing_audio.is_set()
                self.store.save_final_audio(session_id, output, enhance_microphone, verification=verification)
                self.store.save_processing_state(session_id, "audio", "completed")
                with self._lock:
                    self._output_path = output
        except Exception as exc:
            with self._lock:
                latest = dict(self._audio_export_progress)
            failed_stage = "cancelled" if self._cancel.is_set() or isinstance(exc, MixdownCancelled) else "failed"
            publish(failed_stage, latest["done"], latest["total"])
            if save_final:
                self.store.save_processing_state(session_id, "audio", failed_stage, str(exc)[:4096])
            raise
        with self._lock:
            self._audio_export_progress["stage"] = "completed"
            self._audio_export_progress["percent"] = 100
            self._audio_export_progress["label"] = tr("Áudio final salvo")
            self._postprocess = self._audio_export_progress["label"]
        return output

    def export_track(self, session_id, track, path):
        """Export one raw source on its own, as MP3."""
        if track not in ("microphone", "system"):
            raise ValueError(tr("A fonte de áudio é inválida."))
        if Path(path).suffix.lower() != ".mp3":
            raise ValueError(tr("Salve a faixa original como MP3."))
        return self._file_work(lambda: export_mixdown(
            self.store, session_id, path, tracks=(track,), cancel_event=self._cancel,
        ), session_id=session_id, kind="export")

    def export_final_audio(self, session_id, path):
        """Copy the saved final audio as-is; it needs no raw tracks."""
        def work():
            final = self.store.get(session_id, include_events=False).get("final_audio")
            source = final.get("path") if isinstance(final, dict) else None
            if not (isinstance(source, str) and os.path.isfile(source)):
                raise ValueError(tr("O áudio final desta gravação não foi encontrado."))
            destination = Path(path).absolute()
            if destination.suffix.lower() != Path(source).suffix.lower():
                raise ValueError(tr("Salve o áudio final com a extensão original ({suffix}).",
                                    suffix=Path(source).suffix.lower()))
            library = os.path.realpath(self.store.root)
            try:
                inside = os.path.commonpath((library, os.path.realpath(destination))) == library
            except ValueError:
                inside = False
            if inside:
                raise ValueError(tr("Escolha um destino fora da biblioteca de reuniões para preservar as gravações originais."))
            if destination.exists() and os.path.samefile(source, destination):
                raise ValueError(tr("Escolha um arquivo diferente do áudio final original."))
            if not destination.parent.is_dir() or destination.is_dir():
                raise ValueError(tr("A pasta destino deve existir e o destino deve ser um arquivo."))
            descriptor, temporary = tempfile.mkstemp(
                prefix="." + destination.name + "-", suffix=".tmp", dir=destination.parent,
            )
            os.close(descriptor)
            try:
                shutil.copyfile(source, temporary)
                os.replace(temporary, destination)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary)
                raise
            return str(destination)
        # A saved-file copy can overlap inference. Its own lease protects it
        # from retention/shutdown without changing inference cancellation.
        with self._lock:
            # Automatic post-recording work never rewrites a saved MP3 except
            # through _export_audio, which publishes "preparing" and then
            # waits for this lease, so copies may overlap it like manual work.
            if (self._closed or self._retention_active
                    or self._state not in {"idle", "postprocessing"}
                    or self._final_copy_active):
                raise RuntimeError(tr("Aguarde a gravação ou outra cópia terminar."))
            # Playback and this copy are independent readers. The copy lease
            # still blocks retention and makes audio writers wait before replacing.
            progress = self._audio_export_progress or {}
            if (progress.get("stage") in {"preparing", "encoding", "finalizing"}
                    and progress.get("session_id") == session_id):
                raise RuntimeError(tr("Aguarde a preparação do áudio final terminar."))
            self._final_copy_active = True
            self._final_copy_done.clear()
        try:
            return work()
        finally:
            with self._lock:
                self._final_copy_active = False
                self._final_copy_done.set()

    def audio_inventory(self, session_id):
        """Bytes of the final audio and each raw source; None where absent."""
        final = self.store.get(session_id, include_events=False).get("final_audio")
        source = final.get("path") if isinstance(final, dict) else None
        final_bytes = None
        if isinstance(source, str) and os.path.isfile(source):
            final_bytes = os.path.getsize(source)
        return {
            "final": final_bytes,
            "final_format": Path(source).suffix.lstrip(".").upper() if final_bytes is not None else "",
            **{track: self.store.raw_track_bytes(session_id, track) for track in ("microphone", "system")},
        }

    def regenerate_final_audio(self, session_id):
        """Rebuild the final audio with the microphone boost; raw tracks are untouched.

        An existing MP3 final is replaced in place (atomically), so repeated
        adjustments don't pile up copies. A legacy WAV final is left where it is
        and a new MP3 becomes the final audio.
        """
        def work():
            metadata = self.store.get(session_id, include_events=False)
            microphone = metadata.get("tracks", {}).get("microphone")
            if (not isinstance(microphone, dict) or microphone.get("available") is False
                    or microphone.get("raw_removed")):
                raise ValueError(tr("O áudio original do microfone não está disponível para ajustar o volume."))
            if metadata.get("status") == "recording":
                raise ValueError(tr("Finalize a gravação antes de ajustar o volume."))
            with self._lock:
                self._postprocess = tr("Ajustando o volume do microfone")
            # Capture omits private destination settings from session metadata;
            # the previous final file still identifies the user's output folder.
            previous = metadata.get("final_audio") or {}
            previous_path = previous.get("path") if isinstance(previous, dict) else None
            stored_settings = metadata.get("settings") or {}
            folder = stored_settings.get("meeting_destination", "")
            if isinstance(previous_path, str) and os.path.isabs(previous_path):
                folder = str(Path(previous_path).parent)
            if (isinstance(previous_path, str) and os.path.isabs(previous_path)
                    and previous_path.lower().endswith(".mp3") and os.path.isfile(previous_path)):
                destination = Path(previous_path)
            else:
                destination = _final_audio_path(
                    self.root, resolve_meeting_settings({"meeting_destination": folder}), session_id,
                    metadata.get("title", ""),
                )
            self._export_audio(session_id, destination, enhance_microphone=True, save_final=True)
            self._queue_projection(session_id)
            with self._lock:
                self._postprocess = tr("Áudio final ajustado; originais preservados")

        with self._lock:
            if self._playback_active or (self._play_thread and self._play_thread.is_alive()):
                return False
            return self._launch_processing(work, session_id=session_id, kind="final_audio")

    def _file_work(self, operation, session_id=None, *, kind, cancel_event=None, stop_playback=False):
        # Caller is a worker; reserve admission without another nested thread.
        # A request's cancellation intent must survive clearing the reusable
        # active-job Event below, including bridge-to-controller handoff races.
        with self._lock:
            if (self._closed or self._retention_active or self._processing
                    or self._final_copy_active or self._state != "idle"
                    or (not stop_playback and (
                        self._playback_active or (self._play_thread and self._play_thread.is_alive())))):
                if kind == "import":
                    if self._state in CAPTURE_STATES:
                        raise RuntimeError(tr("Finalize a gravação antes de importar áudio."))
                    blocker = start_blocker({
                        "state": self._state, "processing": self._processing,
                        "processing_kind": self._processing_kind, "final_copy": self._final_copy_active,
                        "retention_active": self._retention_active,
                    })
                    if blocker:
                        raise RuntimeError(tr("Aguardando {job}.", job=blocker))
                raise RuntimeError(tr("Aguarde a gravação, reprodução ou processamento terminar."))
            _check_request_cancelled(cancel_event)
            playback_worker = self._play_thread if stop_playback else None
            self._processing = True
            self._processing_session = session_id
            self._processing_kind = kind
            self._audio_export_progress = None
            self._postprocess = ""
            self._cancel.clear()
            self._file_done.clear()
        try:
            if stop_playback:
                # Reserve the lane before stopping playback so a capture or
                # another player cannot enter while the native stream drains.
                self.stop_playback()
                if playback_worker and playback_worker is not threading.current_thread():
                    playback_worker.join(12)
                    if playback_worker.is_alive():
                        raise RuntimeError(tr("A reprodução anterior ainda está encerrando."))
            _check_request_cancelled(cancel_event)
            return operation()
        finally:
            with self._lock:
                self._processing = False
                self._processing_session = None
                self._processing_kind = None
                self._cancel.clear()
                self._file_done.set()

    def summarize(self, session_id, model):
        def work():
            token = self.voice.reserve_for_meeting()
            try:
                if not self._run_summary(session_id, model, keep_local_choice=True):
                    raise ValueError(tr("Nenhum modelo de resumo instalado; instale um modelo local antes de gerar o resumo."))
            finally:
                self.voice.release_meeting(token)
        return self._launch_processing(work, session_id=session_id, kind="summary")

    def _intelligence(self):
        """Build the installed-only intelligence seam on the IO worker."""
        from meeting_intelligence import MeetingIntelligence
        return MeetingIntelligence(self.store, library=self.library)

    def list_report_profiles(self, language=None):
        return self._intelligence().read_profiles(self.library, language=language)

    get_report_profiles = list_report_profiles

    def save_report_profile(self, profile, expected_generation=None):
        return self._intelligence().save_custom_profile(
            profile, self.library, expected_generation=expected_generation,
        )

    create_report_profile = save_report_profile
    update_report_profile = save_report_profile

    def set_report_profile_enabled(self, profile_id, enabled, expected_generation=None):
        return self._intelligence().set_custom_profile_enabled(
            profile_id, enabled, self.library, expected_generation=expected_generation,
        )

    def disable_report_profile(self, profile_id, expected_generation=None):
        return self.set_report_profile_enabled(
            profile_id, False, expected_generation=expected_generation,
        )

    def enable_report_profile(self, profile_id, expected_generation=None):
        return self.set_report_profile_enabled(
            profile_id, True, expected_generation=expected_generation,
        )

    def delete_report_profile(self, profile_id, expected_generation=None):
        return self._intelligence().delete_custom_profile(
            profile_id, self.library, expected_generation=expected_generation,
        )

    remove_report_profile = delete_report_profile

    def list_reports(self, session_id, include_legacy=True, limit=REPORT_HISTORY_LIMIT,
                     cancel_event=None):
        limit = _bounded_report_history_limit(limit)
        event = self._cancel if cancel_event is None else cancel_event
        reader = getattr(self.library, "list_report_metadata", None)
        if callable(reader):
            rows = reader(
                session_id,
                include_legacy=include_legacy,
                limit=limit,
                cancel_event=event,
            )
            result = []
            for row in rows or ():
                if len(result) >= limit:
                    break
                projection = _report_history_projection(row)
                if projection is not None:
                    result.append(projection)
            return result
        # Compatibility for older library adapters: project and cap before
        # returning anything to Tk rather than retaining full report bodies.
        reports = self.library.list_reports(session_id, include_legacy=include_legacy)
        result = []
        for report in reports or ():
            if event is not None and event.is_set():
                raise RuntimeError(tr("A leitura do histórico de relatórios foi cancelada."))
            if len(result) >= limit:
                break
            projection = _report_history_projection(report)
            if projection is not None:
                result.append(projection)
        return result

    def get_report(self, session_id, report_id):
        return self.library.get_report(session_id, report_id)

    def review_report(self, session_id, report_id, sections, expected_generation=0):
        return self.library.review_report(
            session_id, report_id, sections, expected_generation=expected_generation,
        )

    def generate_report(self, session_id, model, *, profile=None, revision=None,
                        language=None, focus=None, cancel_event=None):
        """Generate one immutable structured report off the GUI thread."""
        event = self._cancel if cancel_event is None else _RequestCancellation(self._cancel, cancel_event)
        def work():
            _check_request_cancelled(event)
            token = self.voice.reserve_for_meeting()
            try:
                _check_request_cancelled(event)
                provider, resolved_model = self._summary_route(model, keep_local_choice=True)
                if provider == "local" and self._prepare_models:
                    resolved_model = self._prepare_summary_model(resolved_model, event, exact=True)
                _check_request_cancelled(event)
                self._model_preparation_step("summary", tr("Gerando o resumo local") if provider == "local"
                                             else tr("Gerando o resumo com o provedor da API"))
                route = {} if provider == "local" else {
                    "provider": provider,
                    "authorize_request": lambda: self._authorize_summary_request(provider, resolved_model),
                }
                result = self._intelligence().generate_report(
                    session_id, resolved_model, profile=profile, revision=revision,
                    language=language, focus=focus, cancel_event=event, **route,
                )
                # Intelligence owns the final cancel check before its immutable
                # write. Once it returns, a committed report remains a success.
                return result
            finally:
                self.voice.release_meeting(token)
        return self._file_work(work, session_id=session_id, kind="report", cancel_event=cancel_event)

    def ask_this_meeting(self, session_id, question, model, *, revision=None,
                         revision_id=None, language=None, history=None, cancel_event=None):
        """Run a memory-only answer; nothing is saved until save_answer()."""
        event = self._cancel if cancel_event is None else _RequestCancellation(self._cancel, cancel_event)
        def work():
            _check_request_cancelled(event)
            token = self.voice.reserve_for_meeting()
            try:
                _check_request_cancelled(event)
                resolved_model = self._prepare_summary_model(model, event, exact=True) if self._prepare_models else model
                _check_request_cancelled(event)
                result = self._intelligence().ask_this_meeting(
                    session_id, question, resolved_model, revision=revision,
                    revision_id=revision_id, language=language,
                    cancel_event=event, include_provenance=True, history=history,
                )
                _check_request_cancelled(event)
                if isinstance(result, dict):
                    result = dict(result)
                    provenance = result.get("_provenance")
                    selected_revision = revision if revision is not None else revision_id
                    if selected_revision is None and isinstance(provenance, dict):
                        selected_revision = provenance.get("revision")
                    if selected_revision is None:
                        metadata = self.library.get_session(session_id, include_events=False)
                        revisions = metadata.get("revisions", [])
                        selected_revision = (
                            revisions[-1].get("id") if revisions and isinstance(revisions[-1], dict)
                            else None
                        )
                    result["revision"] = selected_revision
                _check_request_cancelled(event)
                return result
            finally:
                self.voice.release_meeting(token)
        return self._file_work(work, session_id=session_id, kind="ask", cancel_event=cancel_event)

    def ask_across_meetings(self, question, model, *, filters=None, cancel_event=None, **kwargs):
        """Run bounded memory-only Q&A over the filtered meeting library."""
        event = self._cancel if cancel_event is None else _RequestCancellation(self._cancel, cancel_event)
        def work():
            _check_request_cancelled(event)
            token = self.voice.reserve_for_meeting()
            try:
                _check_request_cancelled(event)
                result = self._intelligence().ask_across_meetings(
                    question, model, filters=filters, cancel_event=event, **kwargs,
                )
                _check_request_cancelled(event)
                return result
            finally:
                self.voice.release_meeting(token)
        return self._file_work(work, kind="cross_question", cancel_event=cancel_event)

    ask_cross_meeting = ask_across_meetings
    ask_cross_meetings = ask_across_meetings

    def qa_mode(self):
        defaults = self.privacy_defaults()
        mode = defaults.get("qa_mode", "explicit_save")
        if mode not in {"memory_only", "explicit_save"}:
            raise ValueError(tr("O modo de Q&A do workspace é inválido."))
        return mode

    def save_answer(self, session_id, answer, model, *, question="", revision=None,
                    revision_id=None):
        if self.qa_mode() == "memory_only":
            raise ValueError(
                tr("O modo de Q&A memory_only não permite salvar respostas; "
                   "altere explicitamente a política do workspace para explicit_save.")
            )
        normalized, selected_question, selected_revision, provenance = _normalize_saved_answer(
            answer, question=question, revision=revision, revision_id=revision_id,
        )
        def work():
            return self._intelligence().save_answer(
                session_id, normalized, model, question=selected_question,
                revision=selected_revision, provenance=provenance,
            )
        return self._file_work(work, session_id=session_id, kind="save_answer")

    def export_report(self, session_id, report_id, path, format="markdown", section=None):
        from meeting_files import export_report
        destination = Path(path).absolute()
        library_root = Path(self.library.meetings_root).absolute()
        try:
            inside_library = os.path.commonpath((str(library_root), str(destination))) == str(library_root)
        except ValueError:
            inside_library = False
        if inside_library:
            raise ValueError(tr("Escolha uma pasta fora da biblioteca de reuniões para exportar o relatório."))
        return self._file_work(lambda: export_report(
            self.library.get_report(session_id, report_id), path, format=format, section=section,
            cancel_event=self._cancel,
        ), session_id=session_id, kind="export")

    def play(self, session_id, track, start=0.0):
        from meeting_files import play_audio
        with self._lock:
            if self._closed or self._retention_active or self._state != "idle" or self._processing:
                return False
            if self._play_thread and self._play_thread.is_alive():
                return False
            self._play_stop.clear()
            self._playback_generation += 1
            generation = self._playback_generation
            self._playback_active = True
            self._playback_session = session_id
            self._playback_track = track
            self._playback_start = float(start)
            self._playback_position = float(start)
            self._playback_started = self._clock()
            self._playback_error = ""

            def work():
                done = threading.Event()
                error_holder = []

                def native_worker():
                    try:
                        play_audio(self.store, session_id, track, start, self._play_stop)
                    except Exception as exc:
                        error_holder.append(str(exc))
                    finally:
                        done.set()

                native = threading.Thread(target=native_worker, daemon=True,
                                          name="MeetingPlaybackAudio")
                native.start()
                # Keep progress publication bounded and worker-owned while the native
                # stream blocks in sounddevice.write().  Tk only observes snapshots.
                while not done.wait(PLAYBACK_PROGRESS_INTERVAL):
                    with self._lock:
                        if generation != self._playback_generation or self._closed:
                            continue
                        self._playback_position = max(
                            self._playback_start,
                            self._playback_start + max(0.0, self._clock() - self._playback_started),
                        )
                native.join()
                error = error_holder[0] if error_holder else ""
                with self._lock:
                    if generation != self._playback_generation or self._closed:
                        return
                    self._playback_active = False
                    self._playback_position = max(
                        self._playback_position,
                        self._playback_start + max(0.0, self._clock() - self._playback_started),
                    )
                    self._playback_error = error
                if error and not self._closed:
                    self.notify(error)
            self._play_thread = threading.Thread(target=work, daemon=True)
            self._play_thread.start()
            return True

    def stop_playback(self):
        self._play_stop.set()
        with self._lock:
            if self._playback_active:
                # Invalidate the worker's eventual completion update.  This keeps a
                # stopped or replaced playback from selecting a stale transcript row.
                self._playback_generation += 1
                self._playback_active = False
                self._playback_error = ""

    def seek_playback(self, session_id, track, start=0.0):
        """Replace playback from a new point after the old audio stream exits."""
        if (track not in {"microphone", "system", "final"} or isinstance(start, bool)
                or not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0):
            raise ValueError(tr("Escolha uma fonte e um instante de reprodução válido."))
        with self._lock:
            if self._closed or self._retention_active or self._state != "idle" or self._processing:
                return False
            worker = self._play_thread
        self.stop_playback()
        if worker and worker is not threading.current_thread():
            worker.join(12)
            if worker.is_alive():
                raise RuntimeError(tr("A reprodução anterior ainda está encerrando."))
        return self.play(session_id, track, start=start)

    def shutdown(self):
        with self._lock:
            self._closed = True
        self.stop()
        self.cancel_processing()
        self.stop_playback()
        if not self._file_done.wait(12):
            raise RuntimeError(tr("Uma operação de arquivo de reunião ainda está encerrando."))
        if not self._final_copy_done.wait(12):
            raise RuntimeError(tr("Uma cópia do áudio final ainda está encerrando."))
        for worker in (self._thread, self._processing_thread, self._play_thread):
            if worker and worker is not threading.current_thread():
                worker.join(12)
                if worker.is_alive():
                    raise RuntimeError(tr("Uma tarefa de reunião ainda está encerrando."))
        if self._library is not None:
            self._library.shutdown()
