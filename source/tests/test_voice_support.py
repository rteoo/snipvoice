import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from trigger_index import compile_trigger_index
from voice_audio import AudioCapture, CaptureIssue, CaptureResult, VoiceAudioError
from voice_catalog import PROFILE_STREAMING
from voice_dispatch import (
    MODE_COMMAND,
    MODE_DICTATION,
    OUTCOME_FAILED,
    OUTCOME_INSERTED,
    OUTCOME_SECURE_INPUT,
    OUTCOME_TARGET_LOST,
    VoiceTarget,
)
from voice_runtime import FakeAsrBackend, VoiceRuntimeError
from voice_settings import (
    ACTIVATION_HOLD,
    ACTIVATION_MODES,
    ACTIVATION_SMART,
    ACTIVATION_TOGGLE,
    resolve_voice_settings,
)
from voice_support import (
    DICTATION_IDLE_UNLOAD_SECONDS,
    HOTKEY_QUEUE_LIMIT,
    STATE_IDLE,
    STATE_LOADING,
    STATE_RECORDING,
    STATE_ROUTING,
    STATE_TRANSCRIBING,
    STATE_UNAVAILABLE,
    VoiceController,
)


class _PassThroughSpeechGate:
    """Keep controller tests independent from the packaged ONNX VAD asset."""

    def voiced_samples(self, pcm, cancel_event=None):
        del cancel_event
        return pcm

    def reset(self):
        return None


_production_create_provider = sys.modules["voice_support"].create_provider


def _test_create_provider(*args, **kwargs):
    kwargs.setdefault("speech_gate", _PassThroughSpeechGate())
    provider = _production_create_provider(*args, **kwargs)
    # Keep streaming-controller contracts covered while the pass-through gate
    # isolates ordinary transcription tests from the packaged ONNX asset.
    provider.supports_stream = lambda: provider.backend.supports_stream()
    return provider


def setUpModule():
    sys.modules["voice_support"].create_provider = _test_create_provider


def tearDownModule():
    sys.modules["voice_support"].create_provider = _production_create_provider


class InlineRunner:
    def start(self, fn, *args, name=None):
        fn(*args)


class ThreadRunner:
    def __init__(self):
        self.threads = []

    def start(self, fn, *args, name=None):
        thread = threading.Thread(target=fn, args=args, daemon=True, name=name)
        self.threads.append(thread)
        thread.start()
        return thread


class ReorderedRunner:
    """Expose scheduling inversions without relying on thread timing."""

    def __init__(self):
        self.pending = []

    def start(self, fn, *args, name=None):
        self.pending.append((fn, args))

    def drain(self):
        while self.pending:
            fn, args = self.pending.pop()
            fn(*args)


class DictationProjectionTests(unittest.TestCase):
    """Pure status/projection contracts; no capture, Tk, models or NumPy."""

    def test_cancel_profile_download_only_sets_the_matching_explicit_event(self):
        controller = self._edit_controller()
        controller._model_download_active = True
        controller._model_download_profile = "whisper-small"
        controller._model_download_cancel = threading.Event()
        controller._cancel = threading.Event()
        controller._download_done, controller._download_total = 25, 200
        controller._state = STATE_RECORDING
        controller._provider = mock.Mock()
        self.assertFalse(controller.cancel_profile_download("whisper-large-v3"))
        controller._emit_status.assert_not_called()
        self.assertFalse(controller._model_download_cancel.is_set())
        self.assertTrue(controller.cancel_profile_download("whisper-small"))
        controller._emit_status.assert_called_once_with()
        self.assertTrue(controller._model_download_cancel.is_set())
        self.assertFalse(controller._cancel.is_set())
        self.assertEqual((controller._download_done, controller._download_total), (25, 200))
        self.assertEqual(controller._model_download_profile, "whisper-small")
        self.assertEqual(controller._state, STATE_RECORDING)
        self.assertEqual(controller._session_generation, 0)
        self.assertTrue(controller.settings.enabled)
        controller._provider.assert_not_called()
        controller._provider.unload.assert_not_called()
        controller._model_download_active = False
        self.assertFalse(controller.cancel_profile_download("whisper-small"))

    def test_only_progress_callbacks_are_throttled(self):
        controller = VoiceController.__new__(VoiceController)
        controller._lock = threading.Lock()
        controller._last_progress_emit = float("-inf")
        controller._on_status_change = mock.Mock()
        with mock.patch("voice_support.time.monotonic", side_effect=[0, .1, .24, .25, .5, .74, .75]):
            for _ in range(7):
                controller._emit_status(progress=True)
        self.assertEqual(controller._on_status_change.call_count, 4)
        with mock.patch("voice_support.time.monotonic", return_value=.76):
            for _ in range(5):
                controller._emit_status()
        self.assertEqual(controller._on_status_change.call_count, 9)

    def test_history_projection_bounds_rows_and_uses_audio_retry_rules(self):
        controller = VoiceController.__new__(VoiceController)
        controller._history = mock.Mock()
        controller._history.list_entries.return_value = [{"id": str(n)} for n in range(10)]
        controller._history.is_retryable.side_effect = lambda record_id: record_id == "1"
        controller.status_snapshot = lambda: {"retry_available": True}
        rows = controller.history_rows(limit=3)
        self.assertEqual([row["id"] for row in rows], ["0", "1", "2"])
        self.assertEqual([row["retryable"] for row in rows], [False, True, False])
        controller._history.list_entries.assert_called_once_with(strict=True)
        controller.status_snapshot = lambda: {"retry_available": False}
        controller._history.is_retryable.reset_mock()
        self.assertFalse(any(row["retryable"] for row in controller.history_rows()))
        controller._history.is_retryable.assert_not_called()

    def test_history_projection_propagates_read_errors(self):
        controller = VoiceController.__new__(VoiceController)
        controller._history = mock.Mock()
        controller._history.list_entries.side_effect = OSError("synthetic read failure")
        with self.assertRaises(OSError):
            controller.history_rows()

    def _edit_controller(self):
        controller = VoiceController.__new__(VoiceController)
        controller._lock = threading.Lock()
        controller._options_lock = threading.RLock()
        controller._hotkey_edit_token = None
        controller._hotkey_edit_epoch = 0
        controller._hotkey_edit_snapshot = (0, False)
        controller._hotkey_cancel_pending = False
        controller._session_generation = 0
        controller._capture_starting = False
        controller._meeting_token = None
        controller._preparation = None
        controller._disable_requested = False
        controller._shutdown = threading.Event()
        controller._state = STATE_IDLE
        controller.settings = mock.Mock(enabled=True)
        controller._stop_monitor = mock.Mock()
        controller._start_monitor = mock.Mock()
        controller._emit_status = mock.Mock()
        return controller

    def _edit_token(self):
        token = threading.Event()
        token.set()
        return token

    def test_shortcut_edit_refuses_capture_startup_and_cancelled_admission(self):
        controller = self._edit_controller()
        token = self._edit_token()
        for state in (STATE_RECORDING, STATE_TRANSCRIBING, STATE_ROUTING, STATE_LOADING):
            controller._state = state
            self.assertFalse(controller.begin_hotkey_edit(token))
        controller._state = STATE_IDLE
        controller._capture_starting = True
        self.assertFalse(controller.begin_hotkey_edit(token))
        controller._capture_starting = False
        controller._meeting_token = object()
        self.assertFalse(controller.begin_hotkey_edit(token))
        controller._meeting_token = None
        token.clear()  # Blur/destroy happened before this worker was admitted.
        self.assertFalse(controller.begin_hotkey_edit(token))
        controller._stop_monitor.assert_not_called()

    def test_latest_shortcut_field_owns_observer_and_restarts_are_fenced(self):
        controller = self._edit_controller()
        first, second = self._edit_token(), self._edit_token()
        self.assertTrue(controller.begin_hotkey_edit(first))
        self.assertTrue(controller.begin_hotkey_edit(second))
        # The observers remain installed and read the shared state gate.
        self.assertEqual(controller.hotkey_edit_state(), (2, True))
        first.clear()
        stops = controller._stop_monitor.call_count
        self.assertFalse(controller.begin_hotkey_edit(first))
        controller.end_hotkey_edit(first)
        self.assertEqual(controller._stop_monitor.call_count, stops)
        controller._stop_monitor.assert_not_called()
        self.assertIs(controller._hotkey_edit_token, second)
        controller.end_hotkey_edit(second)
        self.assertEqual(controller.hotkey_edit_state(), (3, False))
        controller._stop_monitor.assert_not_called()
        self.assertTrue(controller.settings.enabled)

    def test_shortcut_edit_status_edges_publish_after_releasing_state_lock(self):
        controller = self._edit_controller()
        emit = VoiceController._emit_status.__get__(controller)
        controller._last_progress_emit = float("-inf")
        seen, callsite_unlocked = [], []

        def checked_emit():
            acquired = controller._lock.acquire(blocking=False)
            callsite_unlocked.append(acquired)
            if acquired:
                controller._lock.release()
                emit()
        controller._emit_status = checked_emit

        def changed():
            acquired = controller._lock.acquire(blocking=False)
            seen.append((acquired, controller.hotkey_edit_state()))
            if acquired:
                controller._lock.release()
        controller._on_status_change = changed
        first, second = self._edit_token(), self._edit_token()
        self.assertTrue(controller.begin_hotkey_edit(first))
        self.assertTrue(controller.begin_hotkey_edit(second))
        controller.end_hotkey_edit(first)  # Stale release publishes nothing.
        controller.end_hotkey_edit(second)
        controller._state = STATE_TRANSCRIBING
        self.assertFalse(controller.begin_hotkey_edit(self._edit_token()))
        self.assertEqual(callsite_unlocked, [True, True, True])
        self.assertEqual(seen, [(True, (1, True)), (True, (2, True)), (True, (3, False))])

    def test_shortcut_release_cannot_reenable_disabled_or_shutdown_voice(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                controller = self._edit_controller()
                token = self._edit_token()
                self.assertTrue(controller.begin_hotkey_edit(token))
                if shutdown:
                    controller._shutdown.set()
                else:
                    controller.settings.enabled = False
                controller.end_hotkey_edit(token)
                controller._start_monitor.assert_not_called()
                self.assertEqual(controller.settings.enabled, shutdown)
                self.assertIsNone(controller._hotkey_edit_token)

    def test_edit_epoch_fences_enqueued_callbacks_after_rapid_begin_and_end(self):
        controller = self._edit_controller()
        from collections import deque
        controller._hotkey_lock = threading.Lock()
        controller._hotkey_events = deque()
        controller._hotkey_worker_active = False
        controller._hotkey_overflow = False
        controller._start_worker = mock.Mock()
        handler = mock.Mock()
        controller._enqueue_hotkey(handler)
        token = self._edit_token()
        self.assertTrue(controller.begin_hotkey_edit(token))
        controller._enqueue_hotkey(handler)
        controller.end_hotkey_edit(token)
        controller._process_hotkeys()
        handler.assert_not_called()
        controller._enqueue_hotkey(handler)
        controller._process_hotkeys()
        handler.assert_called_once_with(_hotkey_epoch=controller.hotkey_edit_state()[0])

    def test_stale_epoch_is_rechecked_inside_real_handler_admission(self):
        controller = self._edit_controller()
        controller._cancel_session_locked = mock.Mock()
        controller.settings.activation_mode = ACTIVATION_HOLD
        token = self._edit_token()
        self.assertTrue(controller.begin_hotkey_edit(token))
        controller.end_hotkey_edit(token)
        self.assertFalse(controller.handle_hotkey_press(MODE_DICTATION, _hotkey_epoch=0))
        self.assertFalse(controller.handle_hotkey_release(MODE_DICTATION, _hotkey_epoch=0))
        self.assertFalse(controller.cancel(_hotkey_epoch=0))
        controller._cancel_session_locked.assert_not_called()

    def test_queued_cancel_reserves_admission_without_holding_state_lock_over_native_work(self):
        controller = self._edit_controller()
        entered, release = threading.Event(), threading.Event()

        def cancel(reason):
            self.assertEqual(reason, "cancel")
            self.assertTrue(controller._lock.acquire(blocking=False))
            controller._lock.release()
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic cancellation timed out")
        controller._cancel_session_locked = cancel
        worker = threading.Thread(target=lambda: controller.cancel(_hotkey_epoch=0))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(controller.begin_hotkey_edit(self._edit_token()))
            self.assertFalse(controller.handle_hotkey_press(MODE_DICTATION))
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(controller._hotkey_cancel_pending)
        self.assertTrue(controller.begin_hotkey_edit(self._edit_token()))

    def _settings_controller(self, enabled=False):
        controller = self._edit_controller()
        controller.settings = resolve_voice_settings({"voice_enabled": enabled})
        controller._logger = mock.Mock()
        controller._persist_settings = mock.Mock(return_value=True)
        controller._notify = mock.Mock()
        return controller

    def test_rejected_settings_are_not_reported_saved(self):
        controller = self._settings_controller()
        for field, value in (("_meeting_token", object()), ("_disable_requested", True)):
            with self.subTest(field=field):
                setattr(controller, field, value)
                self.assertFalse(controller.apply_options(hotkey="ctrl+shift+f8"))
                setattr(controller, field, None if field == "_meeting_token" else False)
        controller._persist_settings.assert_not_called()
        controller._stop_monitor.assert_not_called()

    def test_failed_persistence_keeps_options_and_observer_unchanged(self):
        for raises in (False, True):
            controller = self._settings_controller()
            original = controller.settings
            if raises:
                controller._persist_settings.side_effect = OSError("synthetic failure")
            else:
                controller._persist_settings.return_value = False
            self.assertFalse(controller.apply_options(hotkey="ctrl+shift+f8"))
            self.assertIs(controller.settings, original)
            controller._stop_monitor.assert_not_called()

    def test_failed_save_does_not_undo_concurrent_disable(self):
        controller = self._settings_controller(enabled=True)

        def fail(_payload):
            controller.settings.enabled = False
            return False
        controller._persist_settings.side_effect = fail
        self.assertFalse(controller.apply_options(hotkey="ctrl+shift+f8"))
        self.assertFalse(controller.settings.enabled)
        self.assertNotEqual(controller.settings.hotkey, "ctrl+shift+f8")

    def test_older_failed_save_cannot_replace_newer_accepted_options(self):
        controller = self._settings_controller()
        entered, release, second_entered = threading.Event(), threading.Event(), threading.Event()
        result, second_result = [], []
        original = controller.settings

        def persist(payload):
            if payload["voice_hotkey"] == "ctrl+shift+f8":
                entered.set()
                if not release.wait(2):
                    raise AssertionError("synthetic persistence timed out")
                return False
            second_entered.set()
            return True
        controller._persist_settings.side_effect = persist
        worker = threading.Thread(target=lambda: result.append(controller.apply_options(hotkey="ctrl+shift+f8")))
        newer = threading.Thread(target=lambda: second_result.append(controller.apply_options(hotkey="ctrl+shift+f9")))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertIs(controller.settings, original)
            newer.start()
            self.assertFalse(second_entered.wait(.05))
        finally:
            release.set()
            worker.join(2)
            newer.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(newer.is_alive())
        self.assertEqual(result, [False])
        self.assertEqual(second_result, [True])
        self.assertEqual(controller.settings.hotkey, "ctrl+shift+f9")

    def test_post_write_admission_change_reconciles_disk_without_publishing_candidate(self):
        controller = self._settings_controller()
        original = controller.settings
        payloads = []

        def persist(payload):
            payloads.append(payload)
            self.assertIs(controller.settings, original)
            if len(payloads) == 1:
                controller._session_generation += 1
            return True
        controller._persist_settings.side_effect = persist
        self.assertFalse(controller.apply_options(hotkey="ctrl+shift+f8"))
        self.assertIs(controller.settings, original)
        self.assertEqual(payloads[0]["voice_hotkey"], "ctrl+shift+f8")
        self.assertEqual(payloads[-1]["voice_hotkey"], original.hotkey)
        controller._stop_monitor.assert_not_called()


class FakeCapture:
    def __init__(self, samples=None, overflow=False, error=None):
        self.samples = list(samples or [0.1, 0.2])
        self.overflow = overflow
        self.error = error
        self.started = False
        self.stop_calls = 0
        self.issue = None
        self._queue = _Queue(self.samples)

    def start(self):
        if self.error:
            raise self.error
        self.started = True

    def stop(self):
        self.stop_calls += 1
        self.started = False
        issue = self.issue
        if issue is None and self.overflow:
            issue = CaptureIssue.DURATION_LIMIT
        return CaptureResult(
            self.samples,
            issue=issue,
            message=("capture failed" if issue is not None else None),
            duration_seconds=len(self.samples) / 16000,
        )

    def read_chunk(self, timeout=0.1):
        return self._queue.get(timeout=timeout)


class _Queue:
    def __init__(self, items):
        self.items = list(items)

    def get(self, timeout=0.1):
        if not self.items:
            raise Exception("empty")
        return self.items.pop(0)


class _ChunkCapture:
    def __init__(self, chunks):
        self._chunks = _Queue(chunks)

    def read_chunk(self, timeout=0):
        return self._chunks.get(timeout=timeout)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        directory = os.path.join(os.path.dirname(__file__), "tmp")
        os.makedirs(directory, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(temporary.cleanup)
        self.tmp = temporary.name
        self.inserted = []
        self.expanded = []
        self.notify = mock.Mock()
        self.logger = mock.Mock()
        self.backend = FakeAsrBackend(transcript="hello world")
        self.capture = FakeCapture()
        self.controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=InlineRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: self.expanded.append(trigger) or True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=self.backend,
            capture_factory=lambda: self.capture,
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        self.controller.bind_library(
            lambda: {"xadds": "hi"},
            lambda: compile_trigger_index({"xadds": "hi"}),
        )
        self.addCleanup(self.controller.shutdown)

    def test_first_download_does_not_reserve_the_audio_lane(self):
        controller = self.controller
        captured = []

        def download(_profile, *, progress, cancel_event):
            progress(50, 100)
            snapshot = controller.status_snapshot()
            self.assertEqual(snapshot["state"], STATE_LOADING)
            self.assertEqual(snapshot["download_done"], 50)
            self.assertFalse(cancel_event.is_set())
            captured.append(controller.reserve_for_meeting())

        with mock.patch.object(controller._provider, "download_profile", side_effect=download), \
                mock.patch.object(controller._provider, "prepare") as native_load:
            controller.prepare_dictation()
            self.assertTrue(controller.status_snapshot()["meeting_busy"])
            native_load.assert_not_called()
            controller.release_meeting(captured[0])
        self.assertEqual(controller.state, STATE_IDLE)
        self.assertFalse(native_load.call_args.kwargs["allow_download"])

    def test_recording_waits_for_initial_native_loading_to_settle(self):
        controller = self.controller
        loading, resume_load, waiting = (threading.Event() for _ in range(3))
        tokens = []

        def load(*_args, **_kwargs):
            loading.set()
            if not resume_load.wait(3):
                raise AssertionError("Synthetic native load did not settle")

        setup = threading.Thread(target=controller.prepare_dictation)
        capture = threading.Thread(target=lambda: tokens.append(controller.reserve_for_meeting()))
        with mock.patch.object(controller._provider, "download_profile"), \
                mock.patch.object(controller._provider, "prepare", side_effect=load):
            setup.start()
            try:
                self.assertTrue(loading.wait(2))
                native_loaded = controller._initial_native_load
                original_wait = native_loaded.wait

                def wait(timeout):
                    waiting.set()
                    return original_wait(timeout)

                with mock.patch.object(native_loaded, "wait", side_effect=wait):
                    capture.start()
                    self.assertTrue(waiting.wait(2))
                    self.assertFalse(tokens)
            finally:
                resume_load.set()
                setup.join(3)
                if capture.ident is not None:
                    capture.join(3)
            self.assertFalse(setup.is_alive() or capture.is_alive())
            self.assertEqual(len(tokens), 1)
            self.assertTrue(controller.status_snapshot()["meeting_busy"])
            controller.release_meeting(tokens[0])

    def test_failed_setup_keeps_dictation_enabled_for_one_click_retry(self):
        controller = self.controller
        with mock.patch.object(controller._provider, "download_profile", side_effect=OSError("synthetic offline")):
            controller.prepare_dictation()
        snapshot = controller.status_snapshot()
        self.assertTrue(snapshot["enabled"])
        self.assertTrue(snapshot["load_failed"])
        self.assertEqual(snapshot["state"], STATE_UNAVAILABLE)
        self.assertIn("Verifique sua conexão", self.notify.call_args.args[0])
        with mock.patch.object(controller._provider, "download_profile"), \
                mock.patch.object(controller._provider, "prepare") as native_load:
            controller.prepare_dictation()
        self.assertFalse(controller.status_snapshot()["load_failed"])
        self.assertEqual(controller.state, STATE_IDLE)
        self.assertFalse(native_load.call_args.kwargs["allow_download"])

    def test_shortcut_start_failure_and_permission_denial_offer_recovery(self):
        controller = self.controller
        controller.settings.enabled = True
        for denied, expected in (([], "listener"), (["input_monitoring"], "input_monitoring")):
            controller._state = STATE_IDLE
            with mock.patch("voice_support.macos_permissions.denied_permissions", return_value=denied), \
                    mock.patch("voice_support.VoiceHotkeyMonitor") as hotkey:
                hotkey.return_value.start.side_effect = RuntimeError("synthetic listener error")
                controller._start_monitor()
                snapshot = controller.status_snapshot()
                self.assertEqual((snapshot["state"], snapshot["shortcut_problem"]), (STATE_UNAVAILABLE, expected))
                self.assertFalse(snapshot["load_failed"])
                self.assertTrue(snapshot["enabled"])
                if denied:
                    hotkey.assert_not_called()
                else:
                    hotkey.return_value.stop.assert_called_once()
        with mock.patch.object(controller._provider, "download_profile"), \
                mock.patch.object(controller._provider, "prepare"), \
                mock.patch("voice_support.macos_permissions.check_permissions", return_value={}), \
                mock.patch("voice_support.VoiceHotkeyMonitor") as hotkey:
            controller.prepare_dictation()
            self.assertEqual(controller.status_snapshot()["state"], STATE_IDLE)
            self.assertIsNone(controller.status_snapshot()["shortcut_problem"])
            hotkey.return_value.is_alive.return_value = False
            self.assertEqual(controller.status_snapshot()["shortcut_problem"], "listener")

    def test_cancelled_setup_cannot_overwrite_a_reenabled_attempt(self):
        controller = self.controller
        controller.task_runner = runner = mock.Mock()
        controller.prepare_dictation()
        previous = runner.start.call_args.args[1]
        controller.disable()
        self.assertTrue(previous[1].is_set())
        controller.prepare_dictation()
        current = runner.start.call_args.args[1]
        controller._finish_dictation_preparation(previous, "Old synthetic failure")
        self.assertIs(controller._preparation, current)
        snapshot = controller.status_snapshot()
        self.assertTrue(snapshot["enabled"])
        self.assertEqual(snapshot["state"], STATE_LOADING)
        self.assertFalse(snapshot["load_failed"])

    def _ready(self):
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.enable()
        self.assertEqual(self.controller.state, STATE_IDLE)

    def test_pending_failed_save_keeps_capture_on_the_previous_options(self):
        self.controller.settings.language = "pt-BR"
        self._ready()
        entered, release = threading.Event(), threading.Event()
        result = []

        def persist(_payload):
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic persistence wait timed out")
            return False
        self.controller._persist_settings = persist
        worker = threading.Thread(target=lambda: result.append(
            self.controller.apply_options(profile="whisper-large-v3", language="en-US")))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
            entry = self.controller.history_entries()[0]
            self.assertEqual((entry["profile"], entry["language"]), ("balanced", "pt-BR"))
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [False])
        self.assertEqual((self.controller.settings.profile, self.controller.settings.language), ("balanced", "pt-BR"))

    def test_shortcut_snapshot_and_filter_do_not_wait_for_retry_history_disk(self):
        from voice_hotkey import VoiceHotkeyMonitor, parse_chord
        self._ready()
        entered, release, filtered = threading.Event(), threading.Event(), threading.Event()
        snapshots, errors = [], []
        monitor = VoiceHotkeyMonitor(
            parse_chord("ctrl+alt+space"), parse_chord("ctrl+alt+shift+space"),
            on_press=mock.Mock(), on_release=mock.Mock(),
            passthrough_state=self.controller.hotkey_edit_state)
        monitor._listener = mock.Mock()

        def disk_check(_record_id):
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic eligibility read timed out")
            return False

        def filter_key():
            try:
                snapshots.append(self.controller.hotkey_edit_state())
                monitor._win32_filter(0x100, mock.Mock(vkCode=0x20))
            except BaseException as exc:
                errors.append(exc)
            finally:
                filtered.set()

        with mock.patch.object(self.controller._history, "is_retryable", side_effect=disk_check):
            reader = threading.Thread(target=lambda: self.controller.retry_history("synthetic"))
            keyboard = threading.Thread(target=filter_key)
            reader.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.controller._lock.locked())
                keyboard.start()
                self.assertTrue(filtered.wait(.5), "the keyboard filter waited on history disk I/O")
                self.assertTrue(self.controller._lock.locked())
            finally:
                release.set()
                reader.join(2)
                if keyboard.ident is not None:
                    keyboard.join(2)
        self.assertFalse(reader.is_alive())
        self.assertFalse(keyboard.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(snapshots, [(0, False)])
        monitor._listener.suppress_event.assert_not_called()

    def test_popped_shortcut_actions_cannot_cross_a_full_edit_epoch(self):
        self._ready()
        for kind in ("press", "release", "cancel"):
            with self.subTest(kind=kind):
                entered, release = threading.Event(), threading.Event()
                handler = {"press": self.controller.handle_hotkey_press,
                           "release": self.controller.handle_hotkey_release,
                           "cancel": self.controller.cancel}[kind]
                self.controller.task_runner = ThreadRunner()

                def delayed(*args, **kwargs):
                    entered.set()
                    if not release.wait(2):
                        raise AssertionError("synthetic popped callback timed out")
                    return handler(*args, **kwargs)
                self.controller._enqueue_hotkey(delayed, *(() if kind == "cancel" else (MODE_DICTATION,)))
                try:
                    self.assertTrue(entered.wait(2))
                    token = threading.Event()
                    token.set()
                    self.assertTrue(self.controller.begin_hotkey_edit(token))
                    self.controller.end_hotkey_edit(token)
                    if kind != "press":
                        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
                finally:
                    release.set()
                    self.assertTrue(self.controller._join_workers(2))
                    self.controller.task_runner = InlineRunner()
                self.assertEqual(self.controller.state, STATE_IDLE if kind == "press" else STATE_RECORDING)
                if kind != "press":
                    self.assertTrue(self.capture.started)
                    self.controller.cancel()

    def test_dictation_model_is_released_after_idle_and_reloaded_on_use(self):
        self._ready()
        self.assertTrue(self.backend.is_loaded())
        last = self.controller._last_model_use
        # A quick follow-up window keeps the model resident.
        self.assertFalse(self.controller._release_idle_model(now=last + DICTATION_IDLE_UNLOAD_SECONDS - 1))
        self.assertTrue(self.backend.is_loaded())
        # +1: at large monotonic values (last + limit) - last can round below limit.
        self.assertTrue(self.controller._release_idle_model(now=last + DICTATION_IDLE_UNLOAD_SECONDS + 1))
        self.assertFalse(self.backend.is_loaded())
        self.assertEqual(self.controller.state, STATE_IDLE)  # the hotkey still works
        with mock.patch("voice_support.installed_model_path", return_value="model.gguf"):
            self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
            self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertEqual(self.inserted, ["hello world"])
        self.assertTrue(self.backend.is_loaded())
        self.assertFalse(self.controller._model_parked)

    def test_each_press_restarts_the_idle_clock(self):
        self._ready()
        start = self.controller._last_model_use
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertGreaterEqual(self.controller._last_model_use, start)
        self.assertFalse(self.controller._release_idle_model(
            now=self.controller._last_model_use + DICTATION_IDLE_UNLOAD_SECONDS - 1))
        self.assertTrue(self.backend.is_loaded())

    def test_idle_release_waits_while_dictation_is_busy_or_reserved(self):
        self._ready()
        later = self.controller._last_model_use + DICTATION_IDLE_UNLOAD_SECONDS + 1
        self.controller._state = STATE_RECORDING
        self.assertFalse(self.controller._release_idle_model(now=later))
        self.controller._state = STATE_IDLE
        self.controller._model_users = 1  # a transcription in flight
        self.assertFalse(self.controller._release_idle_model(now=later))
        self.controller._model_users = 0
        self.controller._meeting_token = object()
        self.assertFalse(self.controller._release_idle_model(now=later))
        self.controller._meeting_token = None
        with mock.patch.object(self.controller.settings, "profile", PROFILE_STREAMING):
            self.assertFalse(self.controller._release_idle_model(now=later))
        self.assertTrue(self.backend.is_loaded())

    def test_capture_runtime_unavailable_never_enters_ready(self):
        self.controller._capture_available = lambda: False
        self.controller._capture_factory = AudioCapture

        self.controller.enable()

        self.assertEqual(self.controller.state, STATE_UNAVAILABLE)
        self.assertFalse(self.controller._provider.is_ready())
        self.notify.assert_called_with(
            "A captura de áudio não está disponível neste aplicativo.",
            key="voice-load",
        )

    def test_dictation_inserts_literally(self):
        self._ready()
        self.backend.transcript = "xadds"
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertEqual(self.inserted, ["xadds"])
        self.assertEqual(self.expanded, [])
        self.assertEqual(self.controller.last_outcome, OUTCOME_INSERTED)
        entry = self.controller.history_entries()[0]
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["transcript"], "xadds")
        self.assertEqual(entry["provider"], "local")

    def test_failed_transcription_stays_retryable_in_history(self):
        self._ready()
        self.backend.transcribe = mock.Mock(side_effect=VoiceRuntimeError("falhou"))

        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.handle_hotkey_release(MODE_DICTATION)

        entry = self.controller.history_entries()[0]
        self.assertEqual(entry["status"], "failed")
        self.assertTrue(self.controller._history.is_retryable(entry["id"]))

    def test_history_retry_copies_recovered_text_without_pasting(self):
        self._ready()
        recording = self.controller._history.begin(
            mode=MODE_DICTATION,
            provider="local",
            profile="balanced",
            language="pt-BR",
            target_kind="window",
        )
        recording.finish_capture([0.1, 0.2])
        self.controller._history.fail(recording.record_id, "offline")
        self.controller.settings.voice_replacements = {"Queen": "Qwen"}
        self.backend.transcript = "texto Queen recuperado"

        with mock.patch("voice_support.Clipboard.set_content", return_value=True) as copied:
            self.assertTrue(self.controller.retry_history(recording.record_id))

        self.assertEqual(self.inserted, [])
        copied.assert_called_once_with("texto Qwen recuperado")
        entry = self.controller.history_entry(recording.record_id)
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["outcome"], "recovered")
        self.assertEqual(entry["raw_transcript"], "texto Queen recuperado")

    def test_cancelled_history_retry_is_not_mislabeled_as_failed(self):
        self._ready()
        recording = self.controller._history.begin(
            mode=MODE_DICTATION,
            provider="local",
            profile="balanced",
            language="pt-BR",
            target_kind="window",
        )
        recording.finish_capture([0.1])
        self.controller._history.fail(recording.record_id, "offline")
        with self.controller._lock:
            self.controller._state = STATE_TRANSCRIBING
            self.controller._retry_record_id = recording.record_id
            generation = self.controller._session_generation
        self.controller.cancel()

        self.controller._retry_history_worker(
            generation,
            recording.record_id,
        )

        entry = self.controller.history_entry(recording.record_id)
        self.assertEqual(entry["status"], "cancelled")

    def test_release_during_capture_start_cancels_startup(self):
        self._ready()
        entered = threading.Event()
        release = threading.Event()
        test_case = self

        class BlockingCapture(FakeCapture):
            def start(self):
                entered.set()
                test_case.assertTrue(release.wait(1.0))
                super().start()

        capture = BlockingCapture()
        self.controller._capture_factory = lambda: capture
        result = []
        press = threading.Thread(
            target=lambda: result.append(
                self.controller.handle_hotkey_press(MODE_DICTATION)
            ),
            daemon=True,
        )
        press.start()
        self.assertTrue(entered.wait(1.0))
        self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
        release.set()
        press.join(1.0)

        self.assertFalse(press.is_alive())
        self.assertEqual(result, [False])
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertGreaterEqual(capture.stop_calls, 1)
        self.assertEqual(self.controller.history_entries()[0]["status"], "cancelled")

    def test_concurrent_presses_create_only_one_capture(self):
        self._ready()
        entered = threading.Event()
        release = threading.Event()
        captures = []
        test_case = self

        class BlockingCapture(FakeCapture):
            def start(self):
                if not entered.is_set():
                    entered.set()
                    test_case.assertTrue(release.wait(1.0))
                super().start()

        def factory():
            capture = BlockingCapture()
            captures.append(capture)
            return capture

        self.controller._capture_factory = factory
        results = []
        first = threading.Thread(
            target=lambda: results.append(
                self.controller.handle_hotkey_press(MODE_DICTATION)
            ),
            daemon=True,
        )
        second = threading.Thread(
            target=lambda: results.append(
                self.controller.handle_hotkey_press(MODE_DICTATION)
            ),
            daemon=True,
        )
        first.start()
        self.assertTrue(entered.wait(1.0))
        second.start()
        second.join(1.0)
        self.assertFalse(second.is_alive())
        release.set()
        first.join(1.0)

        self.assertFalse(first.is_alive())
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(captures), 1)
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.controller.cancel()

    def test_cancel_during_target_restore_blocks_late_insert(self):
        self._ready()
        runner = ThreadRunner()
        entered = threading.Event()
        release = threading.Event()

        def restore_target(target):
            del target
            entered.set()
            self.assertTrue(release.wait(1.0))
            return True

        self.controller.task_runner = runner
        self.controller._restore_target = restore_target
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertTrue(entered.wait(1.0))
        self.controller.cancel()
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertEqual(self.inserted, [])
        release.set()
        for thread in runner.threads:
            thread.join(1.0)

        self.assertEqual(self.inserted, [])
        self.assertFalse(any(thread.is_alive() for thread in runner.threads))
        self.assertEqual(self.controller.last_outcome, "cancelled")
        self.assertEqual(self.controller.history_entries()[0]["status"], "cancelled")

    def test_language_switch_fences_stale_history_retry(self):
        self._ready()
        recording = self.controller._history.begin(
            mode=MODE_DICTATION,
            provider="local",
            profile="balanced",
            language="pt-BR",
            target_kind="window",
        )
        recording.finish_capture([0.1, 0.2])
        self.controller._history.fail(recording.record_id, "offline")
        entered = threading.Event()
        release = threading.Event()
        copied = []

        def slow_transcribe(pcm, cancel_event=None):
            del pcm, cancel_event
            entered.set()
            self.assertTrue(release.wait(1.0))
            return "stale retry"

        self.backend.transcribe = slow_transcribe
        self.controller._leave_on_clipboard = lambda text: copied.append(text) or True
        runner = ThreadRunner()
        self.controller.task_runner = runner
        self.assertTrue(self.controller.retry_history(recording.record_id))
        self.assertTrue(entered.wait(1.0))

        with mock.patch("voice_support._SHUTDOWN_JOIN_SECONDS", 0.05), \
                mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(self.controller, "_start_monitor") as start_monitor:
            self.controller.set_language("en-US")
            self.assertEqual(self.controller.state, STATE_LOADING)
            release.set()
            self.assertTrue(self.controller._join_workers(1.0))
            self.assertEqual(self.controller.state, STATE_IDLE)
            start_monitor.assert_called_once_with()

        for thread in runner.threads:
            thread.join(1.0)
        self.assertFalse(any(thread.is_alive() for thread in runner.threads))
        self.assertEqual(self.controller.history_entry(recording.record_id)["status"], "cancelled")
        self.assertEqual(copied, [])
        self.assertEqual(
            self.controller.history_entry(recording.record_id)["status"],
            "cancelled",
        )

    def test_old_retry_cannot_cancel_a_new_retry_or_later_session(self):
        self._ready()
        recording = self.controller._history.begin(
            mode=MODE_DICTATION,
            provider="local",
            profile="balanced",
            language="pt-BR",
            target_kind="window",
        )
        recording.finish_capture([0.1, 0.2])
        self.controller._history.fail(recording.record_id, "offline")
        entered = threading.Event()
        release = threading.Event()
        copied = []
        calls = []

        def transcribe(pcm, cancel_event=None):
            del pcm, cancel_event
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(1.0))
                return "stale retry"
            return "fresh retry"

        self.backend.transcribe = transcribe
        self.controller._leave_on_clipboard = lambda text: copied.append(text) or True
        runner = ThreadRunner()
        self.controller.task_runner = runner
        self.assertTrue(self.controller.retry_history(recording.record_id))
        self.assertTrue(entered.wait(1.0))
        self.controller.cancel()
        self.controller._history.fail(recording.record_id, "retry again")

        self.assertTrue(self.controller.retry_history(recording.record_id))
        second_retry = runner.threads[-1]
        second_retry.join(1.0)
        self.assertFalse(second_retry.is_alive())
        self.assertEqual(copied, ["fresh retry"])
        self.assertEqual(
            self.controller.history_entry(recording.record_id)["status"],
            "completed",
        )

        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.controller.cancel()
        release.set()
        for thread in runner.threads:
            thread.join(1.0)

        self.assertFalse(any(thread.is_alive() for thread in runner.threads))
        self.assertEqual(copied, ["fresh retry"])
        self.assertEqual(
            self.controller.history_entry(recording.record_id)["status"],
            "completed",
        )

    def test_retry_commit_survives_cancel_during_clipboard_copy(self):
        self._ready()
        recording = self.controller._history.begin(
            mode=MODE_DICTATION,
            provider="local",
            profile="balanced",
            language="pt-BR",
            target_kind="window",
        )
        recording.finish_capture([0.1, 0.2])
        self.controller._history.fail(recording.record_id, "offline")
        entered = threading.Event()
        release = threading.Event()

        def blocked_copy(text):
            del text
            entered.set()
            self.assertTrue(release.wait(1.0))
            return True

        self.backend.transcript = "recovered"
        self.controller._leave_on_clipboard = blocked_copy
        runner = ThreadRunner()
        self.controller.task_runner = runner
        self.assertTrue(self.controller.retry_history(recording.record_id))
        self.assertTrue(entered.wait(1.0))

        self.controller.cancel()
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertEqual(
            self.controller.history_entry(recording.record_id)["status"],
            "completed",
        )
        release.set()
        for thread in runner.threads:
            thread.join(1.0)
        self.assertFalse(any(thread.is_alive() for thread in runner.threads))
        self.assertEqual(
            self.controller.history_entry(recording.record_id)["status"],
            "completed",
        )

    def test_cancel_serializes_before_a_new_retry_of_the_same_record(self):
        self._ready()
        recording = self.controller._history.begin(
            mode=MODE_DICTATION,
            provider="local",
            profile="balanced",
            language="pt-BR",
            target_kind="window",
        )
        recording.finish_capture([0.1, 0.2])
        self.controller._history.fail(recording.record_id, "offline")
        with self.controller._lock:
            self.controller._state = STATE_TRANSCRIBING
            self.controller._retry_record_id = recording.record_id
            self.controller._retry_generation = self.controller._session_generation

        entered = threading.Event()
        release = threading.Event()
        original_cancel = self.controller._history.cancel

        def blocked_cancel(record_id):
            entered.set()
            self.assertTrue(release.wait(1.0))
            return original_cancel(record_id)

        self.controller._history.cancel = blocked_cancel
        cancelling = threading.Thread(target=self.controller.cancel, daemon=True)
        cancelling.start()
        self.assertTrue(entered.wait(1.0))

        retry_result = []
        retrying = threading.Thread(
            target=lambda: retry_result.append(
                self.controller.retry_history(recording.record_id)
            ),
            daemon=True,
        )
        retrying.start()
        retrying.join(0.05)
        self.assertTrue(retrying.is_alive())
        release.set()
        cancelling.join(1.0)
        retrying.join(1.0)

        self.assertFalse(cancelling.is_alive())
        self.assertFalse(retrying.is_alive())
        self.assertEqual(retry_result, [False])
        self.assertEqual(
            self.controller.history_entry(recording.record_id)["status"],
            "cancelled",
        )

    def test_completion_history_write_serializes_cancel(self):
        self._ready()
        entered = threading.Event()
        release = threading.Event()
        original_complete = self.controller._history.complete

        def blocked_complete(*args):
            entered.set()
            self.assertTrue(release.wait(1.0))
            return original_complete(*args)

        self.controller._history.complete = blocked_complete
        runner = ThreadRunner()
        self.controller.task_runner = runner
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertTrue(entered.wait(1.0))

        cancel_thread = threading.Thread(target=self.controller.cancel, daemon=True)
        cancel_thread.start()
        cancel_thread.join(0.05)
        self.assertTrue(cancel_thread.is_alive())
        release.set()
        cancel_thread.join(1.0)
        for thread in runner.threads:
            thread.join(1.0)

        self.assertFalse(cancel_thread.is_alive())
        self.assertFalse(any(thread.is_alive() for thread in runner.threads))
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertEqual(self.controller.history_entries()[0]["status"], "completed")

    def test_clipboard_exception_reports_that_dictation_was_not_recovered(self):
        self._ready()
        self.controller._insert_text = lambda text: False
        with mock.patch("voice_support.Clipboard.set_content", side_effect=OSError("busy")):
            self.controller.handle_hotkey_press(MODE_DICTATION)
            self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertEqual(self.controller.last_outcome, OUTCOME_FAILED)
        self.notify.assert_called_with(
            "Não foi possível inserir o texto de voz nem copiá-lo "
            "para a área de transferência.",
            key="voice-insert",
        )
        self.logger.warning.assert_called_once()

    def test_failed_insertion_reports_successful_clipboard_recovery(self):
        self._ready()
        self.controller._insert_text = lambda text: False
        with mock.patch("voice_support.Clipboard.set_content", return_value=True):
            self.controller.handle_hotkey_press(MODE_DICTATION)
            self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertEqual(self.controller.last_outcome, OUTCOME_FAILED)
        self.notify.assert_called_with(
            "Não foi possível inserir o texto de voz automaticamente. "
            "Ele está na área de transferência.",
            key="voice-insert",
        )

    def test_dispatch_exception_marks_history_failed_and_returns_to_idle(self):
        self._ready()
        self.controller._insert_text = mock.Mock(
            side_effect=RuntimeError("insert exploded")
        )

        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION))

        self.assertEqual(self.controller.state, STATE_IDLE)
        entry = self.controller.history_entries()[0]
        self.assertEqual(entry["status"], "failed")
        self.notify.assert_called_with(
            "Falha ao processar o texto de voz: insert exploded",
            key="voice-error",
        )

    def test_secure_input_reports_clipboard_failure_truthfully(self):
        self._ready()
        self.controller._secure_input_blocks = lambda: True
        with mock.patch("voice_support.Clipboard.set_content", return_value=False):
            self.controller.handle_hotkey_press(MODE_DICTATION)
            self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertEqual(self.controller.last_outcome, OUTCOME_SECURE_INPUT)
        self.notify.assert_called_with(
            "Entrada segura do macOS ativa. Não foi possível copiar o texto "
            "para a área de transferência.",
            key="voice-secure",
        )
        self.logger.warning.assert_called_once()

    def test_lost_target_reports_clipboard_failure_truthfully(self):
        self._ready()
        self.controller._restore_target = lambda target: False
        with mock.patch("voice_support.Clipboard.set_content", return_value=False):
            self.controller.handle_hotkey_press(MODE_DICTATION)
            self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertEqual(self.controller.last_outcome, OUTCOME_TARGET_LOST)
        self.notify.assert_called_with(
            "O aplicativo de destino não está mais na frente e não foi "
            "possível copiar o texto para a área de transferência.",
            key="voice-target",
        )
        self.logger.warning.assert_called_once()

    def test_status_callback_covers_interactive_session_states(self):
        self._ready()
        seen = []
        self.controller._on_status_change = lambda: seen.append(
            self.controller.status_snapshot()
        )
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertEqual(
            [item["state"] for item in seen],
            [STATE_RECORDING, STATE_TRANSCRIBING, STATE_ROUTING, STATE_IDLE],
        )
        self.assertEqual(seen[0]["mode"], MODE_DICTATION)
        self.assertIsNone(seen[-1]["mode"])

    def test_cancel_returns_indicator_state_to_idle(self):
        self._ready()
        seen = []
        self.controller._on_status_change = lambda: seen.append(self.controller.state)
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.cancel()
        self.assertEqual(seen, [STATE_RECORDING, STATE_IDLE])

    def test_voice_command_expands(self):
        self._ready()
        self.controller.settings.voice_replacements = {"xadds": "wrong"}
        self.backend.transcript = "xadds"
        self.controller.handle_hotkey_press(MODE_COMMAND)
        self.controller.handle_hotkey_release(MODE_COMMAND)
        self.assertEqual(self.expanded, ["xadds"])

    def test_stream_tail_chunks_are_fed_before_finalize(self):
        self.backend.start_stream()
        capture = _ChunkCapture([[0.1, 0.2], [0.3]])

        self.controller._drain_stream_chunks(capture)

        self.assertEqual(self.backend._stream, [[0.1, 0.2], [0.3]])

    def test_stream_completion_is_scoped_to_its_generation(self):
        import threading

        old_done = threading.Event()
        new_done = threading.Event()
        self.controller._stream_worker_events[2] = new_done

        self.controller._stream_worker(1, old_done)

        self.assertTrue(old_done.is_set())
        self.assertFalse(new_done.is_set())

    def test_cancelled_stream_cannot_feed_the_next_session(self):
        import threading
        import time

        class ThreadRunner:
            def __init__(self):
                self.threads = []

            def start(self, fn, *args, name=None):
                thread = threading.Thread(target=fn, args=args, daemon=True, name=name)
                self.threads.append(thread)
                thread.start()
                return thread

        class BlockingCapture(FakeCapture):
            def __init__(self, chunk):
                super().__init__(samples=chunk)
                self.chunk = chunk
                self.read_entered = threading.Event()
                self.release_read = threading.Event()
                self.returned = False

            def read_chunk(self, timeout=0.1):
                del timeout
                self.read_entered.set()
                self.release_read.wait(1.0)
                if self.returned:
                    raise Exception("empty")
                self.returned = True
                return self.chunk

        class TrackingBackend(FakeAsrBackend):
            def __init__(self):
                super().__init__()
                self.stream_starts = 0
                self.second_stream_started = threading.Event()

            def start_stream(self):
                super().start_stream()
                self.stream_starts += 1
                if self.stream_starts == 2:
                    self.second_stream_started.set()

        runner = ThreadRunner()
        first_capture = BlockingCapture([0.1])
        second_capture = BlockingCapture([0.2])
        captures = iter((first_capture, second_capture))
        backend = TrackingBackend()
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=runner,
            insert_text=lambda text: True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: next(captures),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            deadline = time.time() + 1.0
            while controller.state != STATE_IDLE and time.time() < deadline:
                time.sleep(0.01)
        controller.settings.profile = "streaming"

        self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(first_capture.read_entered.wait(1.0))
        first_stream_worker = runner.threads[-1]
        controller.cancel()
        self.assertEqual(controller.state, STATE_IDLE)
        self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(backend.second_stream_started.wait(1.0))
        self.assertTrue(second_capture.read_entered.wait(1.0))

        first_capture.release_read.set()
        first_stream_worker.join(1.0)

        self.assertFalse(first_stream_worker.is_alive())
        self.assertEqual(backend._stream, [])

        controller.cancel()
        second_capture.release_read.set()
        controller.shutdown()

    def test_cancelled_stream_closes_before_a_racing_next_start(self):
        class NativeStream:
            def __init__(self, name, start_in_progress):
                self.name = name
                self._start_in_progress = start_in_progress
                self.closed = False
                self.close_during_start = False

            def close(self):
                self.close_during_start = self._start_in_progress()
                self.closed = True

            def feed(self, chunk):
                del chunk

            def text(self):
                return ""

        stream_requested = threading.Event()
        release_start = threading.Event()
        start_in_progress = True
        streams = []
        stream_starts = []
        cancel_lock_acquired = []
        controller_ref = []

        def close_during_start():
            return start_in_progress

        streams.extend(
            (NativeStream("first", close_during_start),
             NativeStream("second", close_during_start))
        )

        class NativeSession:
            def stream(self):
                stream = streams[len(stream_starts)]
                stream_starts.append(stream)
                if len(stream_starts) == 1:
                    stream_requested.set()
                    if not release_start.wait(1.0):
                        raise AssertionError("start_stream release timed out")
                    nonlocal start_in_progress
                    start_in_progress = False
                return stream

            def cancel(self):
                acquired = controller_ref[0]._lock.acquire(timeout=1.0)
                cancel_lock_acquired.append(acquired)
                if acquired:
                    controller_ref[0]._lock.release()

        from voice_runtime import TranscribeCppBackend

        runner = ThreadRunner()
        native = TranscribeCppBackend()
        native._profile = PROFILE_STREAMING
        native._session = NativeSession()
        captures = iter((FakeCapture([0.1]), FakeCapture([0.2])))
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=runner,
            insert_text=lambda text: True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=native,
            capture_factory=captures.__next__,
            cache_dir=self.tmp,
        )
        controller_ref.append(controller)
        controller.settings.enabled = True
        controller.settings.profile = PROFILE_STREAMING
        controller._state = STATE_IDLE

        self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(stream_requested.wait(1.0))
        controller.cancel()
        release_start.set()
        runner.threads[-1].join(1.0)

        self.assertEqual(cancel_lock_acquired, [True])
        self.assertTrue(streams[0].closed)
        self.assertFalse(streams[0].close_during_start)
        self.assertIsNone(native._stream)

        self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
        deadline = time.monotonic() + 1.0
        while len(stream_starts) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(stream_starts, streams)
        controller.cancel()
        runner.threads[-1].join(1.0)
        self.assertTrue(streams[1].closed)

    def test_dictation_applies_term_correction_and_keeps_raw_transcript(self):
        self._ready()
        self.controller.settings.voice_replacements = {"Queen": "Qwen"}
        self.backend.transcript = "Testing Queen now"

        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertEqual(self.inserted, ["Testing Qwen now"])
        entry = self.controller.history_entries()[0]
        self.assertEqual(entry["transcript"], "Testing Qwen now")
        self.assertEqual(entry["raw_transcript"], "Testing Queen now")
        self.assertIn("inference_duration_seconds", entry)

    def test_form_target_does_not_paste(self):
        self._ready()
        seen = []
        self.controller.register_form_target(lambda text: seen.append(text))
        self.backend.transcript = "João"
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertEqual(seen, ["João"])
        self.assertEqual(self.inserted, [])

    def test_queued_form_guard_expires_after_cancel(self):
        self._ready()
        queued = []
        self.controller.register_form_target(
            lambda text: None,
            lambda text, token: queued.append((text, token)),
        )
        self.backend.transcript = "João"

        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertEqual([text for text, _token in queued], ["João"])
        token = queued[0][1]
        self.assertTrue(self.controller.form_guard_valid(token))
        self.controller.cancel()
        self.assertFalse(self.controller.form_guard_valid(token))

    def test_second_press_ignored(self):
        self._ready()
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))

    def test_smart_classifies_at_300_ms_using_callback_times_despite_worker_delay(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_SMART
        for elapsed, latched in ((299_999_999, True), (300_000_000, False), (300_000_001, False)):
            with self.subTest(elapsed=elapsed):
                self.inserted.clear()
                runner = ReorderedRunner()
                self.controller.task_runner = runner
                try:
                    with mock.patch("voice_support.time", wraps=time) as clock:
                        clock.monotonic_ns.side_effect = [10, 10 + elapsed]
                        self.controller._hotkey_press_from_os(MODE_DICTATION)
                        self.controller._hotkey_release_from_os(MODE_DICTATION)
                        # The worker must use timestamps already in the queue.
                        runner.drain()
                    if latched:
                        self.assertEqual(self.controller.state, STATE_RECORDING)
                        self.assertEqual(self.inserted, [])
                        self.controller._hotkey_press_from_os(MODE_DICTATION)
                        runner.drain()
                    self.assertEqual(self.controller.state, STATE_IDLE)
                    self.assertEqual(self.inserted, ["hello world"])
                finally:
                    self.controller.task_runner = InlineRunner()
                    if self.controller.state != STATE_IDLE:
                        self.controller.cancel()

    def test_smart_matching_press_stops_command_and_keeps_the_original_target(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_SMART
        self.backend.transcript = "xadds"
        target = mock.Mock(return_value=VoiceTarget("window", handle=1))
        self.controller._capture_target = target
        self.assertTrue(self.controller.handle_hotkey_press(MODE_COMMAND, 100))
        self.assertFalse(self.controller.handle_hotkey_press(MODE_COMMAND, 200))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_COMMAND, 300))
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION, 400))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION, 500))
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertTrue(self.controller.handle_hotkey_press(MODE_COMMAND, 600))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_COMMAND, 700))
        self.assertEqual(self.expanded, ["xadds"])
        self.assertEqual(self.inserted, [])
        target.assert_called_once_with()

    def test_interrupting_the_initial_solo_press_discards_the_take_in_each_mode(self):
        self._ready()
        for activation in ACTIVATION_MODES:
            for mode in (MODE_DICTATION, MODE_COMMAND):
                with self.subTest(activation=activation, mode=mode):
                    self.controller.settings.activation_mode = activation
                    self.controller._hotkey_press_from_os(mode, standalone=True)
                    self.assertEqual(self.controller.state, STATE_RECORDING)
                    self.controller._history_recording.write_chunk([0.1, 0.2])
                    self.controller._hotkey_cancel_from_os(mode)
                    self.assertEqual(self.controller.state, STATE_IDLE)
                    self.assertFalse(self.capture.started)
                    self.assertEqual(self.controller.history_entries(), [])
                    self.assertEqual(os.listdir(self.controller._history.root_dir), [])
        self.assertEqual(self.inserted, [])
        self.assertEqual(self.expanded, [])
        self.controller.settings.activation_mode = ACTIVATION_SMART
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION, 0, standalone=True))
        self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION, 300_000_000))
        self.assertEqual(self.inserted, ["hello world"])

    def test_only_a_clean_solo_release_finishes_handsfree_dictation(self):
        self._ready()
        for activation in (ACTIVATION_SMART, ACTIVATION_TOGGLE):
            with self.subTest(activation=activation):
                self.inserted.clear()
                self.controller.settings.activation_mode = activation
                self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION, 100, standalone=True))
                self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION, 200))
                self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION, 300, standalone=True))
                self.controller._hotkey_cancel_from_os(MODE_DICTATION)
                self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION, 400))
                self.assertEqual(self.controller.state, STATE_RECORDING)
                self.assertEqual(self.inserted, [])
                self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION, 500, standalone=True))
                self.assertEqual(self.controller.state, STATE_RECORDING)
                self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION, 600))
                self.assertEqual(self.controller.state, STATE_IDLE)
                self.assertEqual(self.inserted, ["hello world"])

    def test_escape_cancels_a_latched_smart_session(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_SMART
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION, 100))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION, 200))
        self.controller._hotkey_escape_from_os()
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertEqual(self.inserted, [])
        self.assertEqual(self.controller.history_entries()[0]["status"], "cancelled")
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION, 300))
        self.assertEqual(self.controller.state, STATE_RECORDING)

    def test_handsfree_release_keeps_recording_and_next_press_transcribes(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        target = mock.Mock(return_value=VoiceTarget("window", handle=1))
        self.controller._capture_target = target
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertTrue(self.capture.started)
        self.assertEqual(self.inserted, [])
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertFalse(self.capture.started)
        self.assertEqual(self.inserted, ["hello world"])
        self.assertEqual(self.controller.state, STATE_IDLE)
        target.assert_called_once_with()
        self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION))

    def test_handsfree_commands_expand_on_the_second_press(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        self.backend.transcript = "xadds"
        self.assertTrue(self.controller.handle_hotkey_press(MODE_COMMAND))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_COMMAND))
        self.assertTrue(self.controller.handle_hotkey_press(MODE_COMMAND))
        self.assertEqual(self.expanded, ["xadds"])
        self.assertEqual(self.inserted, [])

    def test_other_shortcut_cannot_stop_a_handsfree_session(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertFalse(self.controller.handle_hotkey_press(MODE_COMMAND))
        self.assertFalse(self.controller.handle_hotkey_release(MODE_COMMAND))
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertEqual(self.inserted, [])

    def test_handsfree_press_during_transcription_does_not_start_or_cancel_another_session(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        self.controller.task_runner = ThreadRunner()
        entered = threading.Event()
        proceed = threading.Event()

        def transcribe(_samples, **_kwargs):
            entered.set()
            self.assertTrue(proceed.wait(2))
            return "hello world"

        with mock.patch.object(self.backend, "transcribe", side_effect=transcribe):
            self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
            self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.controller.state, STATE_TRANSCRIBING)
                self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
                self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION))
                self.assertFalse(self.controller._cancel.is_set())
            finally:
                proceed.set()
                self.assertTrue(self.controller._join_workers(2))
        self.assertEqual(self.inserted, ["hello world"])
        self.assertEqual(self.controller.state, STATE_IDLE)

    def test_handsfree_escape_cancels_and_the_next_press_starts_fresh(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller._hotkey_escape_from_os()
        self.assertFalse(self.capture.started)
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertEqual(self.inserted, [])

    def test_second_handsfree_press_during_startup_cancels_safely(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        started = threading.Event()
        proceed = threading.Event()

        def start():
            started.set()
            self.assertTrue(proceed.wait(2))
            self.capture.started = True

        with mock.patch.object(self.capture, "start", side_effect=start):
            worker = threading.Thread(target=self.controller.handle_hotkey_press,
                                      args=(MODE_DICTATION,))
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
                self.assertEqual(self.inserted, [])
            finally:
                proceed.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.capture.started)
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertFalse(self.controller._capture_starting)

    def test_changing_activation_mode_cancels_capture_without_reloading_the_model(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        self.controller.handle_hotkey_press(MODE_DICTATION)
        with mock.patch.object(self.controller, "_start_monitor") as start_monitor, \
                mock.patch.object(self.backend, "load") as load:
            self.controller.apply_options(activation_mode=ACTIVATION_HOLD)
        self.assertFalse(self.capture.started)
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertEqual(self.controller.settings.activation_mode, ACTIVATION_HOLD)
        self.assertEqual(self.inserted, [])
        start_monitor.assert_called_once_with()
        load.assert_not_called()

    def test_stale_handsfree_stop_cannot_finish_a_new_recording(self):
        self._ready()
        self.controller.settings.activation_mode = ACTIVATION_TOGGLE
        self.controller.handle_hotkey_press(MODE_DICTATION)
        generation = self.controller._session_generation
        self.controller.cancel()
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.assertFalse(self.controller._stop_hotkey_capture(MODE_DICTATION, generation))
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertTrue(self.capture.started)
        self.assertEqual(self.inserted, [])

    def test_os_hotkey_pairs_keep_order_when_background_tasks_are_reordered(self):
        self._ready()
        for activation in (ACTIVATION_HOLD, ACTIVATION_TOGGLE):
            with self.subTest(activation=activation):
                self.controller.settings.activation_mode = activation
                runner = ReorderedRunner()
                self.controller.task_runner = runner
                try:
                    self.controller._hotkey_press_from_os(MODE_DICTATION)
                    if activation == ACTIVATION_HOLD:
                        self.controller._hotkey_release_from_os(MODE_DICTATION)
                    else:
                        self.controller._hotkey_press_from_os(MODE_DICTATION)
                    runner.drain()
                    self.assertEqual(self.controller.state, STATE_IDLE)
                    self.assertFalse(self.capture.started)
                finally:
                    runner.drain()
                    self.controller.task_runner = InlineRunner()
                    if self.controller.state != STATE_IDLE:
                        self.controller.cancel()
        self.assertEqual(self.inserted, ["hello world", "hello world"])

    def test_os_escape_then_press_starts_a_new_take_despite_runner_reordering(self):
        self._ready()
        self.controller.handle_hotkey_press(MODE_DICTATION)
        previous = self.controller._session_generation
        runner = ReorderedRunner()
        self.controller.task_runner = runner
        try:
            self.controller._hotkey_escape_from_os()
            self.controller._hotkey_press_from_os(MODE_DICTATION)
            runner.drain()
            self.assertEqual(self.controller.state, STATE_RECORDING)
            self.assertGreater(self.controller._session_generation, previous)
            self.assertTrue(self.capture.started)
            self.assertEqual(self.inserted, [])
        finally:
            runner.drain()
            self.controller.task_runner = InlineRunner()
            self.controller.cancel()

    def test_cancelled_finish_cannot_enter_inference_after_a_new_take_starts(self):
        self._ready()
        self.controller.handle_hotkey_press(MODE_DICTATION)
        recording = self.controller._history_recording
        finish = recording.finish_capture

        def replace_take(*args, **kwargs):
            finish(*args, **kwargs)
            self.controller.cancel()
            self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))

        with mock.patch.object(recording, "finish_capture", side_effect=replace_take), \
                mock.patch.object(self.backend, "transcribe", wraps=self.backend.transcribe) as transcribe:
            self.controller.handle_hotkey_release(MODE_DICTATION)
        transcribe.assert_not_called()
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertTrue(self.capture.started)
        self.assertEqual(self.inserted, [])

    def test_finished_worker_tracking_stays_bounded_under_repeated_launches(self):
        for _ in range(200):
            self.controller._start_worker(lambda: None)
        self.assertLessEqual(len(self.controller._workers), 2)

    def test_shortcut_flood_cancels_without_growing_workers_or_losing_stop(self):
        self._ready()
        self.controller.handle_hotkey_press(MODE_DICTATION)
        runner = ReorderedRunner()
        self.controller.task_runner = runner
        try:
            for _ in range(1000):
                self.controller._hotkey_press_from_os(MODE_DICTATION)
                self.controller._hotkey_release_from_os(MODE_DICTATION)
            self.assertLessEqual(len(self.controller._hotkey_events), HOTKEY_QUEUE_LIMIT)
            self.assertEqual(len(runner.pending), 1)
            runner.drain()
            self.assertEqual(self.controller.state, STATE_IDLE)
            self.assertFalse(self.capture.started)
            self.assertEqual(self.inserted, [])
            self.assertFalse(self.controller._hotkey_worker_active)
            self.assertEqual(self.notify.call_args.kwargs["key"], "voice-hotkey")
        finally:
            runner.drain()
            self.controller.task_runner = InlineRunner()

    def test_failed_hotkey_handler_reports_error_and_allows_the_next_gesture(self):
        self._ready()
        with mock.patch.object(self.controller, "handle_hotkey_press", side_effect=RuntimeError("fixture")):
            self.controller._hotkey_press_from_os(MODE_DICTATION)
        self.assertFalse(self.controller._hotkey_worker_active)
        self.assertEqual(self.notify.call_args.kwargs["key"], "voice-hotkey")
        self.controller._hotkey_press_from_os(MODE_DICTATION)
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertTrue(self.capture.started)

    def test_failed_worker_launch_resets_a_concurrent_shortcut_flood(self):
        self._ready()

        def failed_start(*_args, **_kwargs):
            for _ in range(HOTKEY_QUEUE_LIMIT + 1):
                self.controller._hotkey_press_from_os(MODE_DICTATION)
            raise RuntimeError("fixture worker unavailable")

        self.controller.task_runner = mock.Mock(start=mock.Mock(side_effect=failed_start))
        try:
            with self.assertRaisesRegex(RuntimeError, "worker unavailable"):
                self.controller._hotkey_press_from_os(MODE_DICTATION)
        finally:
            self.controller.task_runner = InlineRunner()
        self.controller._hotkey_press_from_os(MODE_DICTATION)
        self.assertEqual(self.controller.state, STATE_RECORDING)
        self.assertTrue(self.capture.started)

    def test_failed_error_notification_does_not_strand_the_hotkey_worker(self):
        self._ready()
        handler = mock.Mock(side_effect=RuntimeError("fixture handler failed"))
        self.controller._hotkey_events.append((handler, (), self.controller.hotkey_edit_state()[0]))
        self.controller._hotkey_worker_active = True
        with mock.patch.object(self.controller, "_notify", side_effect=RuntimeError("fixture notification failed")):
            with self.assertRaisesRegex(RuntimeError, "notification failed"):
                self.controller._drain_hotkeys()
        self.assertFalse(self.controller._hotkey_worker_active)
        self.controller._hotkey_press_from_os(MODE_DICTATION)
        self.assertEqual(self.controller.state, STATE_RECORDING)

    def test_repeated_os_gestures_preserve_real_audio_journals_in_both_modes(self):
        self._ready()
        sounddevice = mock.Mock()
        sounddevice.query_devices.return_value = {"default_samplerate": 16000, "max_input_channels": 1}
        options = {}

        def input_stream(**kwargs):
            options.clear()
            options.update(kwargs)
            return mock.Mock()

        sounddevice.InputStream.side_effect = input_stream
        self.controller._capture_factory = AudioCapture
        self.controller.task_runner = ThreadRunner()
        recording, completed = threading.Event(), threading.Event()

        def status_changed():
            state = self.controller.state
            if state == STATE_RECORDING:
                recording.set()
            elif state == STATE_IDLE:
                completed.set()

        self.controller._on_status_change = status_changed
        samples = [0.25, -0.5] * 160
        expected = samples * 8
        with mock.patch.dict("sys.modules", {"sounddevice": sounddevice}):
            for iteration in range(60):
                with self.subTest(iteration=iteration):
                    mode = MODE_COMMAND if iteration % 3 == 0 else MODE_DICTATION
                    self.controller.settings.activation_mode = (
                        ACTIVATION_TOGGLE if iteration % 2 else ACTIVATION_HOLD
                    )
                    self.backend.transcript = "xadds" if mode == MODE_COMMAND else "hello world"
                    recording.clear()
                    completed.clear()
                    self.controller._hotkey_press_from_os(mode)
                    self.assertTrue(recording.wait(2))
                    record_id = self.controller._history_recording.record_id
                    for _ in range(8):
                        options["callback"](samples, len(samples), None, None)
                    self.controller._hotkey_release_from_os(mode)
                    if self.controller.settings.activation_mode == ACTIVATION_TOGGLE:
                        self.controller._hotkey_press_from_os(mode)
                    self.assertTrue(completed.wait(3))
                    self.assertTrue(self.controller._join_workers(2))
                    self.assertEqual(self.controller._history.load_samples(record_id), expected)
                    self.assertEqual(self.controller.history_entry(record_id)["status"], "completed")
                    self.assertLessEqual(len(self.controller._workers), 4)
        self.assertEqual(self.inserted, ["hello world"] * 40)
        self.assertEqual(self.expanded, ["xadds"] * 20)

    def test_repeated_recording_handoffs_restore_dictation_without_losing_audio(self):
        from meeting_settings import MeetingSettings
        from meeting_support import MeetingController
        from tests.test_meeting_support import FakeCapture as MeetingCapture

        self._ready()
        captures = []

        def capture_factory():
            capture = MeetingCapture()
            captures.append(capture)
            return capture

        meeting = MeetingController(os.path.join(self.tmp, "meetings"), self.controller,
                                    capture_factory=capture_factory)
        self.addCleanup(meeting.shutdown)
        with mock.patch.object(self.controller, "_start_monitor"), \
                mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(meeting, "_postprocess_recording", return_value=([], False)):
            for _ in range(20):
                capture_index = len(captures)
                self.assertTrue(meeting.start(MeetingSettings()))
                deadline = time.monotonic() + 2
                while len(captures) == capture_index and time.monotonic() < deadline:
                    time.sleep(0.001)
                self.assertEqual(len(captures), capture_index + 1)
                self.assertTrue(captures[capture_index].started.wait(2))
                self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
                self.assertTrue(meeting.stop())
                meeting._thread.join(3)
                self.assertFalse(meeting._thread.is_alive())
                snapshot = meeting.snapshot()
                self.assertEqual(snapshot["state"], "idle")
                self.assertEqual(meeting.store.get(snapshot["session_id"])["status"], "completed")
                self.assertEqual(len(list(meeting.store.iter_audio(snapshot["session_id"]))), 1)
                self.assertIsNone(self.controller._meeting_token)
                self.assertEqual(self.controller.state, STATE_IDLE)
                self.assertTrue(self.backend.is_loaded())
                self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
                self.assertTrue(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertEqual(self.inserted, ["hello world"] * 20)

    def test_overflow_does_not_insert(self):
        self.capture.overflow = True
        self._ready()
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertEqual(self.inserted, [])

    def test_input_status_failure_is_not_reported_as_duration_limit(self):
        self.capture.issue = CaptureIssue.INPUT_STATUS
        self._ready()
        with mock.patch.object(
            self.backend, "transcribe", wraps=self.backend.transcribe
        ) as transcribe:
            self.controller.handle_hotkey_press(MODE_DICTATION)
            self.controller.handle_hotkey_release(MODE_DICTATION)

        transcribe.assert_not_called()
        entry = self.controller.history_entries()[0]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["capture_issue"], "input_status")
        self.assertEqual(
            entry["capture_issues"],
            [{"issue": "input_status", "message": "capture failed"}],
        )
        self.assertTrue(self.controller._history.is_retryable(entry["id"]))
        self.notify.assert_called_with(
            "O microfone relatou uma falha durante a gravação. "
            "O áudio parcial foi salvo no histórico.",
            key="voice-error",
        )

    def test_unexpected_stop_failure_closes_the_history_journal(self):
        self._ready()
        self.controller.handle_hotkey_press(MODE_DICTATION)
        recording = self.controller._history_recording
        self.capture.stop = mock.Mock(side_effect=OSError("device lost"))

        self.controller.handle_hotkey_release(MODE_DICTATION)

        self.assertTrue(recording._closed)
        entry = self.controller.history_entry(recording.record_id)
        self.assertEqual(entry["status"], "failed")
        self.assertIn("device lost", entry["error"])

    def test_audio_error_stays_idle(self):
        self.capture.error = VoiceAudioError("recusado")
        self._ready()
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_IDLE)

    def test_shutdown_blocks_later_press(self):
        self._ready()
        self.controller.shutdown()
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))

    def test_shutdown_stops_a_queued_finish_capture(self):
        finish_gate = threading.Event()

        class GatedRunner:
            def __init__(self):
                self.threads = []

            def start(self, fn, *args, name=None):
                def run():
                    if name == "voice-finish":
                        finish_gate.wait(1.0)
                    fn(*args)

                thread = threading.Thread(target=run, daemon=True, name=name)
                self.threads.append(thread)
                thread.start()
                return thread

        runner = GatedRunner()
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=runner,
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=self.backend,
            capture_factory=lambda: self.capture,
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
            self.assertTrue(self.capture.started)
            self.assertTrue(controller.handle_hotkey_release(MODE_DICTATION))
            controller.shutdown(timeout=0.05)
            self.assertEqual(self.capture.stop_calls, 0)

            finish_gate.set()
            runner.threads[-1].join(1.0)

        self.assertFalse(runner.threads[-1].is_alive())
        self.assertGreaterEqual(self.capture.stop_calls, 1)
        self.assertEqual(self.inserted, [])

    def test_profile_switch_emits_final_idle_status_after_success(self):
        self._ready()
        seen = []
        self.controller._on_status_change = lambda: seen.append(self.controller.state)
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="new.gguf"), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.set_profile("whisper-large-v3")
        self.assertEqual(seen, [STATE_LOADING, STATE_IDLE])
        self.assertEqual(self.controller.settings.profile, "whisper-large-v3")

    def test_profile_switch_emits_final_idle_status_after_rollback(self):
        self._ready()
        seen = []
        self.controller._on_status_change = lambda: seen.append(self.controller.state)
        self.backend.load = mock.Mock(side_effect=[Exception("new model failed"), None])
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="old.gguf"), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.set_profile("whisper-large-v3")
        self.assertEqual(seen, [STATE_LOADING, STATE_IDLE])
        self.assertEqual(self.controller.settings.profile, "balanced")

    def test_profile_rollback_preserves_corrections_saved_during_loading(self):
        self._ready()
        controller = self.controller
        payloads = []
        controller._persist_settings = payloads.append

        def save_correction_then_fail(_generation):
            self.assertEqual(controller.state, STATE_LOADING)
            self.assertEqual(controller.save_replacements({"quen": "Qwen"}, {}), "saved")
            raise RuntimeError("new model failed")

        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_prepare_provider", side_effect=save_correction_then_fail), \
                mock.patch.object(controller, "_start_monitor"):
            controller.set_profile("whisper-large-v3")

        self.assertEqual(controller.settings.profile, "balanced")
        self.assertEqual(controller.settings.voice_replacements, {"quen": "Qwen"})
        self.assertEqual(payloads[-1]["voice_profile"], "balanced")
        self.assertEqual(payloads[-1]["voice_replacements"], {"quen": "Qwen"})

    def test_profile_switch_emits_unavailable_status_after_terminal_failure(self):
        self._ready()
        seen = []
        self.controller._on_status_change = lambda: seen.append(self.controller.state)
        self.backend.load = mock.Mock(side_effect=Exception("new model failed"))
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value=None), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.set_profile("whisper-large-v3")
        self.assertEqual(seen, [STATE_LOADING, STATE_UNAVAILABLE])
        self.assertEqual(self.controller.settings.profile, "balanced")

    def test_delete_disables(self):
        self._ready()
        with mock.patch("voice_support.delete_model"):
            self.assertTrue(self.controller.delete_active_model())
        self.assertFalse(self.controller.enabled)

    def test_deleting_another_profile_keeps_dictation_on(self):
        self._ready()
        with mock.patch.object(self.controller._provider, "delete_profile") as delete:
            self.assertTrue(self.controller.delete_profile_model("whisper-small"))
        delete.assert_called_once_with("whisper-small")
        self.assertTrue(self.controller.enabled)

    def test_deleting_the_dictation_profile_turns_voice_off(self):
        self._ready()
        with mock.patch.object(self.controller._provider, "delete_profile") as delete:
            self.assertTrue(self.controller.delete_profile_model("balanced"))
        delete.assert_called_once_with("balanced")
        self.assertFalse(self.controller.enabled)

    def test_deleting_a_profile_waits_for_a_recording_or_its_download(self):
        self._ready()
        with mock.patch.object(self.controller._provider, "delete_profile") as delete:
            self.controller._meeting_token = object()
            self.assertFalse(self.controller.delete_profile_model("whisper-small"))
            self.controller._meeting_token = None
            self.controller._model_download_active = True
            self.controller._model_download_profile = "whisper-small"
            self.assertFalse(self.controller.delete_profile_model("whisper-small"))
            self.controller._model_download_active = False
            self.controller._state = STATE_LOADING
            self.assertFalse(self.controller.delete_profile_model("whisper-large-v3"))
            self.controller._state = STATE_IDLE
            self.controller._model_download_active = True
            self.assertTrue(self.controller.delete_profile_model("whisper-large-v3"))
        delete.assert_called_once_with("whisper-large-v3")
        self.controller._model_download_active = False

    def test_reapplying_same_options_retries_an_unavailable_backend(self):
        self._ready()
        self.controller.disable()
        self.controller.settings.enabled = True
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.apply_options(profile="balanced")
        self.assertEqual(self.controller.state, STATE_IDLE)

    def test_language_change_reloads_the_idle_backend(self):
        self._ready()
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.set_language("en-US")
        self.assertEqual(self.backend.language, "en-US")
        self.assertEqual(self.controller.state, STATE_IDLE)

    def test_hotkey_change_restarts_monitor_without_reloading_backend(self):
        self._ready()
        with mock.patch.object(self.controller, "_start_monitor") as start_monitor, \
                mock.patch.object(self.backend, "load", wraps=self.backend.load) as load:
            self.controller.apply_options(
                hotkey="control+shift+f8",
                command_hotkey="ctrl+alt+f9",
            )
        self.assertEqual(self.controller.settings.hotkey, "ctrl+shift+f8")
        self.assertEqual(self.controller.settings.command_hotkey, "ctrl+alt+f9")
        start_monitor.assert_called_once_with()
        load.assert_not_called()

    def test_hotkey_change_cancels_an_active_recording(self):
        self._ready()
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        with mock.patch.object(self.controller, "_start_monitor"):
            self.controller.apply_options(hotkey="ctrl+shift+f8")
        self.assertGreaterEqual(self.capture.stop_calls, 1)
        self.assertFalse(self.capture.started)
        self.assertEqual(self.controller.state, STATE_IDLE)

    def test_denied_microphone_does_not_open_capture(self):
        self._ready()
        self.controller._microphone_status = lambda: "denied"
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertFalse(self.capture.started)

    def test_download_progress_reaches_the_tray_label(self):
        seen = []
        self.controller._on_status_change = lambda: seen.append(self.controller.status_label())

        def fake_download(entry, cache_dir, progress=None, cancel_event=None):
            if progress is not None:
                progress(50, 100)
            return os.path.join(self.tmp, "model.gguf")

        self.controller._download = fake_download
        with mock.patch("voice_support.model_is_installed", return_value=False), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.enable()
        self.assertTrue(any("baixando" in label for label in seen))

    def test_explicit_model_download_does_not_enable_or_load_voice(self):
        seen = []
        downloaded = []
        self.controller._on_status_change = lambda: seen.append(
            self.controller.status_label()
        )

        def fake_download(entry, cache_dir, progress=None, cancel_event=None):
            downloaded.append(entry["profile"])
            if progress is not None:
                progress(50, 100)
            return os.path.join(self.tmp, "model.gguf")

        self.controller._download = fake_download
        with mock.patch("voice_support.model_is_installed", return_value=False):
            started = self.controller.download_profile("whisper-small")

        self.assertTrue(started)
        self.assertEqual(downloaded, ["whisper-small"])
        self.assertFalse(self.controller.is_enabled())
        self.assertFalse(self.backend.is_loaded())
        self.assertTrue(any("baixando" in label for label in seen))
        self.notify.assert_called_with(
            "Modelo de voz baixado e verificado.", key="voice-model-download"
        )

    def test_duplicate_explicit_download_is_rejected_while_active(self):
        self.controller._model_download_active = True
        self.controller._model_download_profile = "whisper-small"

        self.assertFalse(self.controller.download_profile("whisper-small"))

    def test_runtime_switch_progress_is_fresh_before_idle_and_active_cached_switches(self):
        self._ready()
        runner = ReorderedRunner()
        self.controller.task_runner = runner

        def prepare(profile, language, progress=None, **kwargs):
            if profile == "whisper-large-v3" and progress:
                progress(100, 100)

        with mock.patch.object(self.controller, "_unload_provider", return_value=True), \
                mock.patch.object(self.controller, "_start_monitor"), \
                mock.patch.object(self.controller, "_model_loaded"), \
                mock.patch.object(self.controller._provider, "prepare", side_effect=prepare):
            for active in (False, True):
                with self.subTest(active=active):
                    self.assertTrue(self.controller.apply_options(profile="whisper-large-v3"))
                    runner.drain()
                    self.assertEqual(self.controller.state, STATE_IDLE)
                    if active:
                        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
                        runner.drain()
                    self.assertTrue(self.controller.apply_options(profile="balanced"))
                    snapshot = self.controller.status_snapshot()
                    runner.drain()
                    self.assertEqual(snapshot["state"], STATE_LOADING)
                    self.assertEqual((snapshot["download_done"], snapshot["download_total"]), (0, 0))
                    self.assertEqual(self.controller.state, STATE_IDLE)
                    self.assertEqual(self.controller.status_snapshot()["download_total"], 0)

    def test_runtime_switch_preserves_explicit_download_bytes_and_rejects_stale_progress(self):
        self._ready()
        callbacks = []
        entered, release = threading.Event(), threading.Event()
        runner = ThreadRunner()

        def prepare(profile, language, progress=None, **kwargs):
            callbacks.append(progress)
            progress(100, 100)

        def download(profile, progress=None, **kwargs):
            progress(25, 200)
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic explicit download timed out")

        with mock.patch.object(self.controller._provider, "profile_installed", return_value=False), \
                mock.patch.object(self.controller, "_unload_provider", return_value=True), \
                mock.patch.object(self.controller, "_start_monitor"), \
                mock.patch.object(self.controller, "_model_loaded"), \
                mock.patch.object(self.controller._provider, "prepare", side_effect=prepare), \
                mock.patch.object(self.controller._provider, "download_profile", side_effect=download):
            self.assertTrue(self.controller.apply_options(profile="whisper-large-v3"))
            self.controller.task_runner = runner
            try:
                self.assertTrue(self.controller.download_profile("whisper-small"))
                self.assertTrue(entered.wait(1))
                cancel_event = self.controller._model_download_cancel
                generation = self.controller._session_generation
                self.assertTrue(self.controller.apply_options(profile="balanced"))
                self.assertEqual(self.controller._session_generation, generation + 1)
                callbacks[0](99, 100)  # Old runtime cannot overwrite explicit progress.
                snapshot = self.controller.status_snapshot()
                self.assertEqual(snapshot["state"], STATE_LOADING)
                self.assertTrue(snapshot["download_active"])
                self.assertEqual(snapshot["download_profile"], "whisper-small")
                self.assertEqual((snapshot["download_done"], snapshot["download_total"]), (25, 200))
                self.assertIs(self.controller._model_download_cancel, cancel_event)
                self.assertFalse(cancel_event.is_set())
            finally:
                release.set()
                for thread in runner.threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
            self.assertEqual(self.controller.state, STATE_IDLE)
            callbacks[-1](99, 100)  # A finished runtime load cannot publish either.
            self.assertEqual(self.controller.status_snapshot()["download_total"], 0)

    def test_failed_load_is_cleared_by_an_actual_fresh_switch_and_success(self):
        with mock.patch.object(self.controller._provider, "prepare",
                               side_effect=VoiceRuntimeError("synthetic load failure")):
            self.controller.enable()
        self.assertEqual(self.controller.state, STATE_UNAVAILABLE)
        self.assertTrue(self.controller.status_snapshot()["load_failed"])
        runner = ReorderedRunner()
        self.controller.task_runner = runner
        with mock.patch.object(self.controller, "_unload_provider", return_value=True), \
                mock.patch.object(self.controller, "_start_monitor"), \
                mock.patch.object(self.controller, "_model_loaded"), \
                mock.patch.object(self.controller._provider, "prepare"):
            self.assertTrue(self.controller.apply_options(profile="whisper-large-v3"))
            self.assertEqual(self.controller.state, STATE_LOADING)
            self.assertFalse(self.controller.status_snapshot()["load_failed"])
            runner.drain()
            self.assertEqual(self.controller.state, STATE_IDLE)
            self.assertFalse(self.controller.status_snapshot()["load_failed"])

    def _assert_superseded_initial_load(self, failure=None):
        old_enter, old_release, new_enter, new_release = (threading.Event() for _ in range(4))
        runner = ThreadRunner()
        self.controller.task_runner = runner
        published = []
        self.controller._on_status_change = lambda: published.append(self.controller.status_snapshot())

        def prepare(profile, language, progress=None, **kwargs):
            if profile == "balanced":
                old_enter.set()
                if not old_release.wait(2):
                    raise AssertionError("synthetic initial load timed out")
                progress(100, 100)
                if failure:
                    raise failure("synthetic superseded load failure")
            else:
                progress(40, 200)
                new_enter.set()
                if not new_release.wait(2):
                    raise AssertionError("synthetic replacement load timed out")

        with mock.patch.object(self.controller._provider, "prepare", side_effect=prepare), \
                mock.patch.object(self.controller, "_unload_provider", return_value=True), \
                mock.patch.object(self.controller, "_model_loaded"), \
                mock.patch.object(self.controller, "_start_monitor") as start_monitor:
            try:
                self.controller.enable()
                self.assertTrue(old_enter.wait(1))
                self.assertTrue(self.controller.apply_options(profile="whisper-large-v3"))
                published.clear()
                old_release.set()
                self.assertTrue(new_enter.wait(1))
                snapshot = self.controller.status_snapshot()
                self.assertEqual(snapshot["state"], STATE_LOADING)
                self.assertFalse(snapshot["retry_available"])
                self.assertFalse(snapshot["load_failed"])
                self.assertEqual((snapshot["download_done"], snapshot["download_total"]), (40, 200))
                self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
                self.assertFalse(self.capture.started)
                self.assertFalse(any(item["state"] != STATE_LOADING for item in published))
                self.notify.assert_not_called()
                start_monitor.assert_not_called()
            finally:
                old_release.set()
                new_release.set()
                for thread in runner.threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
            self.assertEqual(self.controller.state, STATE_IDLE)
            self.assertTrue(self.controller.status_snapshot()["retry_available"])
            self.assertFalse(self.controller.status_snapshot()["load_failed"])
            start_monitor.assert_called_once_with()
            self.notify.assert_not_called()

    def test_superseded_initial_load_success_cannot_publish_ready_for_replacement(self):
        self._assert_superseded_initial_load()

    def test_superseded_initial_load_runtime_error_cannot_publish_failure_for_replacement(self):
        self._assert_superseded_initial_load(VoiceRuntimeError)

    def test_superseded_initial_load_unexpected_error_cannot_publish_failure_for_replacement(self):
        self._assert_superseded_initial_load(RuntimeError)

    def test_queued_initial_load_keeps_its_admitted_generation(self):
        runner = ReorderedRunner()
        self.controller.task_runner = runner
        status = mock.Mock()
        self.controller._on_status_change = status
        with mock.patch.object(self.controller._provider, "prepare") as prepare, \
                mock.patch.object(self.controller, "_model_loaded"), \
                mock.patch.object(self.controller, "_unload_provider", return_value=True), \
                mock.patch.object(self.controller, "_start_monitor") as start_monitor:
            self.controller.enable()
            self.assertTrue(self.controller.apply_options(profile="whisper-large-v3"))
            status.reset_mock()
            old_worker, args = runner.pending.pop(0)
            try:
                old_worker(*args)
                prepare.assert_not_called()
                status.assert_not_called()
                start_monitor.assert_not_called()
                self.assertEqual(self.controller.state, STATE_LOADING)
                self.assertFalse(self.controller.status_snapshot()["retry_available"])
            finally:
                runner.drain()
            self.assertEqual(self.controller.state, STATE_IDLE)
            self.assertEqual(prepare.call_args.args[:2], ("whisper-large-v3", self.controller.settings.language))

    def test_initial_load_superseded_before_prepare_cannot_borrow_replacement_context(self):
        checked, resume, prepared, finish = (threading.Event() for _ in range(4))
        runner = ThreadRunner()
        self.controller.task_runner = runner

        def capture_available():
            checked.set()
            if not resume.wait(2):
                raise AssertionError("synthetic capture check timed out")
            return True

        def prepare(profile, language, progress=None, **kwargs):
            progress(40, 200)
            prepared.set()
            if not finish.wait(2):
                raise AssertionError("synthetic replacement prepare timed out")

        with mock.patch.object(self.controller, "capture_available", side_effect=capture_available), \
                mock.patch.object(self.controller._provider, "prepare", side_effect=prepare) as provider_prepare, \
                mock.patch.object(self.controller, "_model_loaded"), \
                mock.patch.object(self.controller, "_unload_provider", return_value=True), \
                mock.patch.object(self.controller, "_start_monitor") as start_monitor:
            try:
                self.controller.enable()
                self.assertTrue(checked.wait(1))
                self.assertTrue(self.controller.apply_options(profile="whisper-large-v3"))
                resume.set()
                self.assertTrue(prepared.wait(1))
                provider_prepare.assert_called_once()
                self.assertEqual(provider_prepare.call_args.args[0], "whisper-large-v3")
                self.assertEqual(self.controller.state, STATE_LOADING)
                self.assertEqual(self.controller.status_snapshot()["download_done"], 40)
                self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
                start_monitor.assert_not_called()
            finally:
                resume.set()
                finish.set()
                for thread in runner.threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
            self.assertEqual(self.controller.state, STATE_IDLE)
            self.assertTrue(self.controller.status_snapshot()["retry_available"])
            self.notify.assert_not_called()

    def _assert_initial_load_cannot_overwrite_stopped_state(self, action):
        entered, release = threading.Event(), threading.Event()
        runner = ThreadRunner()
        self.controller.task_runner = runner

        def prepare(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise AssertionError("synthetic stopped load timed out")
            raise VoiceRuntimeError("synthetic cancelled load failure")

        stopper = threading.Thread(target=getattr(self.controller, action))
        with mock.patch.object(self.controller._provider, "prepare", side_effect=prepare), \
                mock.patch.object(self.controller, "_start_monitor") as start_monitor:
            try:
                self.controller.enable()
                self.assertTrue(entered.wait(1))
                stopper.start()
                self.assertTrue(self.controller._cancel.wait(1))
            finally:
                release.set()
                if stopper.ident is not None:
                    stopper.join(2)
                    self.assertFalse(stopper.is_alive())
                for thread in runner.threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
            self.assertEqual(self.controller.state, STATE_UNAVAILABLE)
            self.assertFalse(self.controller.status_snapshot()["load_failed"])
            self.assertFalse(self.controller.status_snapshot()["retry_available"])
            start_monitor.assert_not_called()
            self.notify.assert_not_called()

    def test_initial_load_error_after_disable_cannot_overwrite_stopped_state(self):
        self._assert_initial_load_cannot_overwrite_stopped_state("disable")

    def test_initial_load_error_after_shutdown_cannot_overwrite_stopped_state(self):
        self._assert_initial_load_cannot_overwrite_stopped_state("shutdown")

    def test_enable_after_disable_returns_to_idle(self):
        self._ready()
        self.controller.disable()
        self.assertEqual(self.controller.state, STATE_UNAVAILABLE)
        self._ready()
        self.assertEqual(self.controller.state, STATE_IDLE)
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_RECORDING)

    def test_disable_closes_admission_before_waiting_for_workers(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingBackend(FakeAsrBackend):
            def transcribe(self, pcm, cancel_event=None):
                entered.set()
                release.wait(2.0)
                return super().transcribe(pcm, cancel_event=cancel_event)

        self._ready()
        self.controller._provider.backend = BlockingBackend(transcript="late")
        self.controller.task_runner = ThreadRunner()
        with mock.patch.object(self.controller, "_start_monitor"):
            self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
            self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertTrue(entered.wait(1.0))

        join_entered = threading.Event()
        allow_join = threading.Event()
        original_join = self.controller._join_workers

        def gated_join(timeout, workers=None):
            join_entered.set()
            self.assertTrue(allow_join.wait(1.0))
            return original_join(timeout, workers=workers)

        self.controller._join_workers = gated_join
        disable_thread = threading.Thread(target=self.controller.disable, daemon=True)
        disable_thread.start()
        self.assertTrue(join_entered.wait(1.0))
        self.assertFalse(self.controller.settings.enabled)
        self.assertEqual(self.controller.state, STATE_UNAVAILABLE)
        self.assertGreaterEqual(self.capture.stop_calls, 1)
        self.assertEqual(self.controller.history_entries()[0]["status"], "cancelled")
        self.assertFalse(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.controller.apply_options(profile="whisper-large-v3")
        self.assertEqual(self.controller.settings.profile, "balanced")
        self.controller.enable()
        self.assertEqual(self.controller.state, STATE_UNAVAILABLE)
        self.assertFalse(self.controller.settings.enabled)

        release.set()
        allow_join.set()
        disable_thread.join(1.0)
        self.assertFalse(disable_thread.is_alive())

    def test_late_escape_does_not_cancel_during_disable(self):
        self._ready()
        self.controller.task_runner = ThreadRunner()
        join_entered = threading.Event()
        allow_join = threading.Event()
        original_join = self.controller._join_workers

        def gated_join(timeout, workers=None):
            join_entered.set()
            self.assertTrue(allow_join.wait(1.0))
            return original_join(timeout, workers=workers)

        self.controller._join_workers = gated_join
        disable_thread = threading.Thread(target=self.controller.disable, daemon=True)
        disable_thread.start()
        self.assertTrue(join_entered.wait(1.0))
        cancel_calls_before_escape = self.backend.cancel_calls

        self.controller._hotkey_escape_from_os()
        self.controller._wait_for_workers()
        self.assertEqual(self.backend.cancel_calls, cancel_calls_before_escape)

        allow_join.set()
        disable_thread.join(1.0)
        self.assertFalse(disable_thread.is_alive())

    def test_switch_rollback_persists_without_holding_controller_lock(self):
        self._ready()
        payloads = []
        lock_observed = []

        def persist(payload):
            payloads.append(payload)
            acquired = self.controller._lock.acquire(timeout=1.0)
            lock_observed.append(acquired)
            if acquired:
                self.controller._lock.release()

        self.controller._persist_settings = persist
        self.backend.load = mock.Mock(side_effect=[Exception("boom"), None])
        with mock.patch("voice_support.installed_model_path", return_value="old.gguf"):
            self.controller.set_profile("whisper-large-v3")

        self.assertEqual(self.controller.settings.profile, "balanced")
        self.assertEqual(payloads[-1]["voice_profile"], "balanced")
        self.assertTrue(lock_observed)
        self.assertTrue(all(lock_observed))

    def test_switch_during_recording_stops_capture(self):
        self._ready()
        self.assertTrue(self.controller.handle_hotkey_press(MODE_DICTATION))
        self.assertEqual(self.controller.state, STATE_RECORDING)
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(self.controller, "_start_monitor"):
            self.controller.set_language("en-US")
        self.assertGreaterEqual(self.capture.stop_calls, 1)
        self.assertFalse(self.capture.started)
        self.assertFalse(self.controller.handle_hotkey_release(MODE_DICTATION))
        self.assertEqual(self.inserted, [])

    def test_closed_form_does_not_receive_a_later_forms_transcript(self):
        self._ready()
        first = []
        second = []
        self.controller.register_form_target(lambda text: first.append(text))
        self.controller.handle_hotkey_press(MODE_DICTATION)
        self.controller.unregister_form_target()
        self.controller.register_form_target(lambda text: second.append(text))
        self.backend.transcript = "João"
        self.controller.handle_hotkey_release(MODE_DICTATION)
        self.assertEqual(first, [])
        self.assertEqual(second, [])
        self.assertEqual(self.inserted, [])
        self.controller._invoke_session_form("tarde demais")
        self.assertEqual(first, [])
        self.assertEqual(second, [])

    def test_shutdown_cancels_native_inference_before_unload(self):
        import threading
        import time

        class ThreadRunner:
            def start(self, fn, *args, name=None):
                thread = threading.Thread(target=fn, args=args, daemon=True, name=name)
                thread.start()
                return thread

        entered = threading.Event()
        left = threading.Event()
        unloaded_before_exit = []

        class SlowBackend(FakeAsrBackend):
            def transcribe(self, pcm, cancel_event=None):
                entered.set()
                try:
                    deadline = time.time() + 1.0
                    while time.time() < deadline:
                        if self._cancelled(cancel_event):
                            raise VoiceRuntimeError("Transcrição cancelada.")
                        time.sleep(0.01)
                    return self.transcript
                finally:
                    left.set()

            def unload(self):
                unloaded_before_exit.append(not left.is_set())
                super().unload()

        backend = SlowBackend(transcript="late")
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=ThreadRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
        self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
        self.assertTrue(controller.handle_hotkey_release(MODE_DICTATION))
        self.assertTrue(entered.wait(1.0))
        controller.shutdown(timeout=1.0)
        self.assertTrue(left.wait(1.0))
        self.assertGreaterEqual(backend.cancel_calls, 1)
        self.assertEqual(unloaded_before_exit, [False])
        self.assertEqual(self.inserted, [])

    def test_shutdown_defers_unload_when_backend_ignores_cancel(self):
        entered = threading.Event()
        release = threading.Event()
        left = threading.Event()
        unloaded = threading.Event()
        unloaded_before_exit = []

        class IgnoringCancelBackend(FakeAsrBackend):
            def transcribe(self, pcm, cancel_event=None):
                del pcm, cancel_event
                entered.set()
                try:
                    release.wait(2.0)
                    return self.transcript
                finally:
                    left.set()

            def cancel(self):
                self.cancel_calls += 1

            def unload(self):
                unloaded_before_exit.append(not left.is_set())
                unloaded.set()
                super().unload()

        backend = IgnoringCancelBackend(transcript="late")
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=ThreadRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            deadline = time.monotonic() + 1.0
            while controller.state != STATE_IDLE and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
            self.assertTrue(controller.handle_hotkey_release(MODE_DICTATION))
            self.assertTrue(entered.wait(1.0))

            started = time.monotonic()
            controller.shutdown(timeout=0.05)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertGreaterEqual(backend.cancel_calls, 1)
            self.assertFalse(unloaded.is_set())

            release.set()
            self.assertTrue(left.wait(1.0))
            self.assertTrue(unloaded.wait(1.0))

        self.assertEqual(unloaded_before_exit, [False])
        self.assertEqual(self.inserted, [])

    def test_concurrent_profile_switches_do_not_wait_on_each_other(self):
        entered = threading.Event()
        release = threading.Event()

        class IgnoringCancelBackend(FakeAsrBackend):
            def transcribe(self, pcm, cancel_event=None):
                del pcm, cancel_event
                entered.set()
                release.wait(2.0)
                return self.transcript

            def cancel(self):
                self.cancel_calls += 1

        backend = IgnoringCancelBackend(transcript="late")
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=ThreadRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            deadline = time.monotonic() + 1.0
            while controller.state != STATE_IDLE and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
            self.assertTrue(controller.handle_hotkey_release(MODE_DICTATION))
            self.assertTrue(entered.wait(1.0))

            controller.set_language("en-US")
            controller.set_profile("whisper-large-v3")
            release.set()

            deadline = time.monotonic() + 2.0
            while controller.state != STATE_IDLE and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertFalse(any(thread.is_alive() for thread in controller.task_runner.threads))
            self.assertEqual(self.inserted, [])

    def test_repeated_shutdown_does_not_overlap_deferred_unload(self):
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        active = 0
        calls = []
        overlap = []
        active_lock = threading.Lock()

        class BlockingUnloadBackend(FakeAsrBackend):
            def unload(self):
                nonlocal active
                with active_lock:
                    active += 1
                    calls.append(active)
                    if active > 1:
                        overlap.append(True)
                entered.set()
                try:
                    if len(calls) == 1:
                        release.wait(1.0)
                    super().unload()
                finally:
                    with active_lock:
                        active -= 1
                    finished.set()

        backend = BlockingUnloadBackend()
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=InlineRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            controller._schedule_unload_after_workers()
            self.assertTrue(entered.wait(1.0))

            started = time.monotonic()
            controller.shutdown(timeout=0.0)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(calls, [1])
            self.assertEqual(overlap, [])

            release.set()
            self.assertTrue(finished.wait(1.0))

        self.assertEqual(calls, [1])
        self.assertEqual(overlap, [])

    def test_delete_model_waits_for_deferred_unload(self):
        entered = threading.Event()
        release = threading.Event()
        first_unload = True

        class BlockingUnloadBackend(FakeAsrBackend):
            def unload(self):
                nonlocal first_unload
                if first_unload:
                    first_unload = False
                    entered.set()
                    release.wait(1.0)
                super().unload()

        backend = BlockingUnloadBackend()
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=InlineRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            controller._schedule_unload_after_workers()
            self.assertTrue(entered.wait(1.0))
            with mock.patch.object(controller._provider, "delete_profile") as delete:
                self.assertFalse(controller.delete_active_model())
                delete.assert_not_called()

            release.set()
            deadline = time.monotonic() + 1.0
            while controller._unload_pending and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(controller._unload_pending)
            with mock.patch.object(controller._provider, "delete_profile") as delete:
                self.assertTrue(controller.delete_active_model())
                delete.assert_called_once_with("balanced")

    def test_stale_switch_failure_cannot_restore_after_disable(self):
        entered = threading.Event()
        release = threading.Event()

        class FailingSwitchBackend(FakeAsrBackend):
            def load(self, model_path, profile, language):
                if profile == "whisper-large-v3":
                    entered.set()
                    release.wait(2.0)
                    raise RuntimeError("new model failed")
                super().load(model_path, profile, language)

        backend = FailingSwitchBackend()
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=ThreadRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch("voice_support._SHUTDOWN_JOIN_SECONDS", 0.05), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            deadline = time.monotonic() + 1.0
            while controller.state != STATE_IDLE and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.state, STATE_IDLE)

            controller.set_profile("whisper-large-v3")
            self.assertTrue(entered.wait(1.0))
            controller.disable()
            self.assertEqual(controller.state, STATE_UNAVAILABLE)
            self.assertFalse(controller.settings.enabled)

            release.set()
            for thread in controller.task_runner.threads:
                thread.join(1.0)

        self.assertFalse(any(thread.is_alive() for thread in controller.task_runner.threads))
        self.assertEqual(controller.state, STATE_UNAVAILABLE)
        self.assertFalse(controller.settings.enabled)
        self.assertEqual(controller.settings.profile, "whisper-large-v3")

    def test_superseded_switch_failure_cannot_restore_an_older_profile(self):
        entered = threading.Event()
        release = threading.Event()

        class FailingSwitchBackend(FakeAsrBackend):
            def load(self, model_path, profile, language):
                if (
                    profile == "balanced"
                    and language == "en-US"
                    and not entered.is_set()
                ):
                    entered.set()
                    release.wait(2.0)
                    raise RuntimeError("new model failed")
                super().load(model_path, profile, language)

        backend = FailingSwitchBackend()
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=ThreadRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=lambda: FakeCapture(),
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            deadline = time.monotonic() + 1.0
            while controller.state != STATE_IDLE and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.state, STATE_IDLE)

            controller.set_language("en-US")
            self.assertTrue(entered.wait(1.0))
            controller.set_profile("whisper-large-v3")
            release.set()
            deadline = time.monotonic() + 2.0
            while controller.state != STATE_IDLE and time.monotonic() < deadline:
                time.sleep(0.01)

        self.assertEqual(controller.state, STATE_IDLE)
        self.assertTrue(controller.settings.enabled)
        self.assertEqual(controller.settings.profile, "whisper-large-v3")
        # The newest model honors the language chosen while the switch ran.
        self.assertEqual(controller.settings.language, "en-US")

    def test_worker_is_tracked_before_runner_returns(self):
        started = threading.Event()
        allow_runner_return = threading.Event()
        entered = threading.Event()
        release = threading.Event()

        class DelayedRunner:
            def start(self, fn, *args, name=None):
                thread = threading.Thread(target=fn, args=args, daemon=True, name=name)
                thread.start()
                started.set()
                self.assertTrue(allow_runner_return.wait(1.0))
                return thread

            @staticmethod
            def assertTrue(value):
                if not value:
                    raise AssertionError("runner return gate timed out")

        self.controller.task_runner = DelayedRunner()

        def slow_worker():
            entered.set()
            self.assertTrue(release.wait(1.0))

        starter = threading.Thread(
            target=lambda: self.controller._start_worker(slow_worker, name="slow-test"),
            daemon=True,
        )
        starter.start()
        self.assertTrue(started.wait(1.0))
        self.assertTrue(entered.wait(1.0))

        joined = self.controller._join_workers(0.05)
        self.assertFalse(joined)
        self.assertEqual(len(self.controller._workers), 1)

        release.set()
        allow_runner_return.set()
        starter.join(1.0)
        self.assertFalse(starter.is_alive())
        self.assertTrue(self.controller._join_workers(1.0))

    def test_switch_during_transcription_keeps_loading_and_rejects_press(self):
        import threading
        import time

        class ThreadRunner:
            def start(self, fn, *args, name=None):
                thread = threading.Thread(target=fn, args=args, daemon=True, name=name)
                thread.start()
                return thread

        entered = threading.Event()
        in_unload = threading.Event()
        allow_unload = threading.Event()
        captures = []

        class SlowBackend(FakeAsrBackend):
            def transcribe(self, pcm, cancel_event=None):
                entered.set()
                deadline = time.time() + 1.0
                while time.time() < deadline:
                    if self._cancelled(cancel_event):
                        raise VoiceRuntimeError("Transcrição cancelada.")
                    time.sleep(0.01)
                return self.transcript

            def unload(self):
                in_unload.set()
                allow_unload.wait(1.0)
                super().unload()

        def factory():
            capture = FakeCapture()
            captures.append(capture)
            return capture

        backend = SlowBackend(transcript="late")
        controller = VoiceController(
            {"voice_activation_mode": ACTIVATION_HOLD},
            task_runner=ThreadRunner(),
            insert_text=lambda text: self.inserted.append(text) or True,
            expand_trigger=lambda trigger: True,
            notify=self.notify,
            logger=self.logger,
            capture_target=lambda: VoiceTarget("window", handle=1),
            restore_target=lambda target: True,
            secure_input_blocks=lambda: False,
            backend=backend,
            capture_factory=factory,
            cache_dir=self.tmp,
            download=lambda entry, cache_dir, progress=None, cancel_event=None: os.path.join(
                self.tmp, "model.gguf"
            ),
        )
        with mock.patch("voice_support.model_is_installed", return_value=True), \
                mock.patch("voice_support.installed_model_path", return_value="model.gguf"), \
                mock.patch.object(controller, "_start_monitor"):
            controller.enable()
            deadline = time.time() + 1.0
            while controller.state != STATE_IDLE and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(controller.handle_hotkey_press(MODE_DICTATION))
            self.assertTrue(controller.handle_hotkey_release(MODE_DICTATION))
            self.assertTrue(entered.wait(1.0))
            controller.set_language("en-US")
            self.assertTrue(in_unload.wait(1.0))
            self.assertEqual(controller.state, STATE_LOADING)
            self.assertFalse(controller.handle_hotkey_press(MODE_DICTATION))
            allow_unload.set()
            deadline = time.time() + 1.0
            while controller.state == STATE_LOADING and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(controller.state, STATE_IDLE)
        self.assertFalse(any(capture.started for capture in captures))
        self.assertEqual(self.inserted, [])


if __name__ == "__main__":
    unittest.main()
