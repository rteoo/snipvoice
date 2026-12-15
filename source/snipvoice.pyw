"""Snipvoice - local push-to-talk dictation for Windows and macOS.
Version: 1.6.2
Channel: stable

Recording is explicit and local. Audio and transcripts are kept in recoverable
history; model downloads are the only transcription-related network operation.
"""

import base64
import ctypes
import functools
import gc
import io
import os
import sys
import threading
import time


def run_voice_runtime_probe_if_requested(argv=None):
    """Run packaged diagnostics before desktop imports or instance locks."""
    arguments = sys.argv[1:] if argv is None else argv
    if "--voice-runtime-probe" not in arguments:
        return False
    from voice_runtime_probe import main as probe_main
    raise SystemExit(probe_main())


def run_summary_runtime_probe_if_requested(argv=None):
    """Run the packaged llama.cpp diagnostic before desktop imports."""
    arguments = sys.argv[1:] if argv is None else argv
    if "--summary-runtime-probe" not in arguments:
        return False
    from summary_runtime_probe import main as probe_main
    raise SystemExit(probe_main())


def run_summary_worker_if_requested(argv=None):
    """Start the isolated llama.cpp process before desktop or voice imports."""
    arguments = sys.argv[1:] if argv is None else argv
    if "--summary-worker" not in arguments:
        return False
    from summary_runtime_worker import main as worker_main
    raise SystemExit(worker_main())


def run_sqlite_runtime_probe_if_requested(argv=None):
    """Run the SQLite/FTS diagnostic before desktop or user-data imports."""
    arguments = sys.argv[1:] if argv is None else argv
    if "--sqlite-runtime-probe" not in arguments:
        return False
    from sqlite_runtime_probe import main as probe_main
    raise SystemExit(probe_main())


def run_manager_window_probe_if_requested(argv=None):
    """Start the bundled manager window hidden and wait for it to reach the bridge."""
    arguments = sys.argv[1:] if argv is None else argv
    if "--manager-window-probe" not in arguments:
        return False
    from manager_window_probe import main as probe_main
    raise SystemExit(probe_main())


def run_meeting_audio_probe_if_requested(argv=None):
    """Run the model-free MP3 capture/storage diagnostic before app startup."""
    arguments = sys.argv[1:] if argv is None else argv
    if "--meeting-audio-probe" not in arguments:
        return False
    from meeting_audio_probe import main as probe_main
    raise SystemExit(probe_main())


run_summary_worker_if_requested()
run_voice_runtime_probe_if_requested()
run_summary_runtime_probe_if_requested()
run_sqlite_runtime_probe_if_requested()
run_meeting_audio_probe_if_requested()
run_manager_window_probe_if_requested()

if "--meeting-capture-probe" in sys.argv[1:]:
    from meeting_audio import NativeCapture
    NativeCapture().self_test()
    raise SystemExit(0)

import platform_support
platform_support.pin_tray_backend()

from pynput.keyboard import Controller
import pystray
from PIL import Image
import tkinter as tk
import weakref
from tkinter import filedialog, font as tkfont, messagebox, ttk

import app_paths
import data_relocation
from gui_support import center_dialog, center_on_screen
from gui_thread import GuiThread
import i18n
from i18n import N_, tr
import macos_permissions
from runtime_support import AppLogger, BackgroundTaskRunner, TextInserter, configure_logging
from settings_support import load_settings, save_settings
from trigger_index import compile_trigger_index
import ui_theme
from voice_dispatch import VoiceTarget
from voice_indicator import VoiceStatusIndicator
from voice_support import VoiceController
from meeting_library import MeetingLibrary
from manager_summary_providers import SummaryProviderActions
from meeting_support import CAPTURE_STATES, MeetingController, start_blocker
from meeting_settings import resolve_meeting_settings, validate_hotkey_conflicts

APP_VERSION = "1.6.2"
RELEASE_CHANNEL = "stable"
BETA_NUMBER = 5
APP_DISPLAY_NAME = f"SnipVoice v{APP_VERSION}"
# ceiling: a six-hour pass is cheap for hundreds of recordings; lower it only
# if users expect removal within hours of the deadline.
RETENTION_INTERVAL_SECONDS = 6 * 60 * 60
if RELEASE_CHANNEL == "beta":
    APP_DISPLAY_NAME = f"{APP_DISPLAY_NAME} beta {BETA_NUMBER}"
elif RELEASE_CHANNEL != "stable":
    APP_DISPLAY_NAME = f"{APP_DISPLAY_NAME} {RELEASE_CHANNEL}"
APP_MUTEX_NAME = r"Local\SnipvoiceSingleton"
APP_MUTEX_HANDLES = []
RELAUNCH_FLAG = "--relaunch"
# A relaunched copy waits for the exiting instance to release the lock.
RELAUNCH_LOCK_WAIT_SECONDS = 60


class TrayIcon(pystray.Icon):
    """The tray icon, whose Windows notifications carry the tray's own image.

    pystray sends balloons without an icon flag, so Windows shows a generic
    one. ``NIIF_USER | NIIF_LARGE_ICON`` with the tray's handle makes them use
    the same (theme-matched) SnipVoice icon as the tray.
    """

    def _notify(self, message, title=None):
        if not platform_support.IS_WINDOWS:
            return super()._notify(message, title)
        # ceiling: overrides pystray's private win32 backend (verified on 0.19.5);
        # pin pystray or upstream a balloon-icon option if a release moves these.
        self._assert_icon_handle()
        self._message(0x1, 0x10,  # NIM_MODIFY, NIF_INFO
                      szInfo=message, szInfoTitle=title or self.title or "",
                      dwInfoFlags=0x4 | 0x20,  # NIIF_USER | NIIF_LARGE_ICON
                      hBalloonIcon=self._icon_handle)


def voice_history_status(value):
    """A saved dictation's written state and semantic tone."""
    labels = {
        "recording": (N_("Gravando"), "info"),
        "pending": (N_("Pendente"), "warning"),
        "transcribed": (N_("Transcrito"), "text"),
        "completed": (N_("Concluído"), "text"),
        "failed": (N_("Falhou"), "danger"),
        "interrupted": (N_("Interrompido"), "warning"),
        "cancelled": (N_("Cancelado"), "text_muted"),
    }
    label, tone = labels.get(value, (N_("Desconhecido"), "text_muted"))
    return tr(label), tone


def voice_history_attention(count):
    if count == 1:
        return tr("1 ditado precisa de atenção. Selecione um item para ver as ações disponíveis.")
    return tr("{count} ditados precisam de atenção. Selecione um item para ver as ações disponíveis.", count=count)


class _HistoryCallbackLease:
    """Only the GUI owns/resolves the callback that retains history widgets."""

    def __init__(self, callback):
        self.callback = callback
        self.active = threading.Event()
        self.active.set()

    def close(self):
        self.active.clear()
        self.callback = None


def _post_history_result(gui_ref, lease_ref, active, quitting, result):
    if not active.is_set() or quitting.is_set():
        return False
    gui = gui_ref()
    if gui is None:
        return False

    def deliver(_root):
        if not active.is_set() or quitting.is_set():
            return
        lease = lease_ref()
        if lease is not None and lease.callback is not None:
            lease.callback(result)
    try:
        return gui.submit(deliver)
    except RuntimeError:
        if not active.is_set() or quitting.is_set() or getattr(gui, "_stopping", False):
            return False
        raise


def voice_profile_downloading(snapshot, profile, selected_profile):
    """Attribute shared byte counters to their current explicit/runtime owner."""
    if snapshot.get("download_active"):
        return snapshot.get("download_profile") == profile
    return bool(snapshot.get("state") == "loading" and snapshot.get("download_total")
                and profile == selected_profile)


def voice_status_presentation(voice):
    """Describe actual controller readiness without probing models or disk."""
    from meeting_gui import hotkey_display
    from voice_settings import ACTIVATION_HOLD, ACTIVATION_SMART, ACTIVATION_TOGGLE
    snapshot = voice.status_snapshot()
    if not isinstance(snapshot, dict):
        snapshot = {}
    state = snapshot.get("state")
    if snapshot.get("meeting_busy"):
        label, tone = tr("Aguardando a gravação"), "warning"
    elif snapshot.get("shortcut_editing"):
        label, tone = tr("Atalhos pausados para configurar"), "info"
    elif snapshot.get("shortcut_problem"):
        label, tone = tr("O atalho de ditado está indisponível."), "danger"
    elif state == "unavailable" and snapshot.get("load_failed"):
        label, tone = tr("Não foi possível preparar o ditado."), "danger"
    elif state == "loading" or snapshot.get("shortcut_connecting"):
        label, tone = tr("Preparando o ditado…"), "info"
    elif not voice.is_enabled():
        label, tone = tr("Ditado desligado"), "text_muted"
    elif state == "idle":
        label, tone = tr("Ditado pronto"), "success"
    elif state in {"recording", "transcribing", "routing"}:
        label, tone = voice.status_label(), "info"
    else:
        label, tone = tr("Ditado indisponível."), "warning"
    detail = ""
    if snapshot.get("shortcut_problem") == macos_permissions.INPUT_MONITORING:
        detail = tr("Permita o Monitoramento de Entrada para o SnipVoice nos Ajustes do Sistema e reinicie o aplicativo.")
    elif snapshot.get("shortcut_problem") == macos_permissions.ACCESSIBILITY:
        detail = tr("Permita a Acessibilidade para o SnipVoice nos Ajustes do Sistema e reinicie o aplicativo.")
    elif snapshot.get("shortcut_problem"):
        detail = tr("Tente ativar o atalho novamente.")
    elif state == "unavailable" and snapshot.get("load_failed"):
        detail = tr("Verifique a conexão e o espaço livre e tente novamente.")
    elif state == "idle" and tone == "success":
        hotkey = hotkey_display(voice.settings.hotkey)
        mode = getattr(voice.settings, "activation_mode", ACTIVATION_SMART)
        if mode == ACTIVATION_HOLD:
            detail = tr("Segure {hotkey} para ditar e solte para inserir o texto.", hotkey=hotkey)
        elif mode == ACTIVATION_TOGGLE:
            detail = tr("Pressione {hotkey} para ditar e pressione de novo para inserir o texto.", hotkey=hotkey)
        else:
            detail = tr("Toque rápido em {hotkey} para iniciar ou parar. Segure para ditar e solte para inserir o texto.", hotkey=hotkey)
    return f"{label}\n{detail}", tone


def acquire_single_instance_mutex():
    """Keep Snipvoice copies exclusive while allowing Sniptype to coexist."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.GetLastError.restype = ctypes.c_ulong
    handle = kernel32.CreateMutexW(None, False, APP_MUTEX_NAME)
    if not handle:
        raise OSError("Could not acquire the SnipVoice instance mutex")
    if kernel32.GetLastError() == 183:
        kernel32.CloseHandle(handle)
        return False
    APP_MUTEX_HANDLES.append(handle)
    return True


def get_runtime_resource_dir():
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


class Snipvoice:
    """Standalone voice tray app; the only global listener observes voice chords."""

    # False selects the Tk manager; __init__ resets it to None so a running app
    # resolves the Tauri opt-in lazily. Instances built without __init__ never spawn.
    _manager_host = False

    def __init__(self, startup_notices=()):
        self.data_dir, data_dir_warning = app_paths.resolve_data_dir()
        configure_logging(os.path.join(self.data_dir, "logs"))
        self.logger = AppLogger()
        self._startup_notices = [notice for notice in (*startup_notices, data_dir_warning) if notice]
        for notice in self._startup_notices:
            self.logger.warning(notice)
        self.relaunch_requested = False
        self.task_runner = BackgroundTaskRunner()
        self.gui = GuiThread(logger=self.logger)
        self.settings_file = os.path.join(self.data_dir, "settings.json")
        self.settings = load_settings(self.settings_file, defaults={"voice_enabled": True})
        i18n.set_language(self.settings.get("language"))
        self.keyboard_controller = Controller()
        timings = platform_support.insertion_timings(self.settings)
        self.text_inserter = TextInserter(
            self.keyboard_controller, logger=self.logger, notify=self.notify_error,
            settle_delay=timings["clipboard_settle_delay"],
            restore_delay=timings["paste_restore_delay"],
        )
        self.icon = None
        self._tray_light = False
        self.manager_window = None
        self._manager_host = None
        self._manager_resume_after = None
        self._manager_notebook = None
        self._manager_voice_tab = None
        self._manager_voice_refresher = None
        self._manager_voice_tk_vars = []
        self._manager_meeting_view = None
        self._manager_recording_tab = None
        self._manager_library_tab = None
        self.voice_status_indicator = None
        self._recording_indicator_after = None
        self._meeting_menu_key = None
        self._manager_view_state = None
        self._tray_close_notified = False
        self._quitting = threading.Event()
        self._autostart_state = platform_support.AUTOSTART_ABSENT
        self._notification_lock = threading.Lock()
        self._notification_times = {}
        self.voice = None
        self._meeting_monitor = None
        self._meeting_startup_ready = False
        self._meeting_startup_status = N_("Preparando privacidade e recuperação local…")
        self._meeting_startup_error = ""
        self._settings_lock = threading.RLock()
        self._summary_provider_actions = SummaryProviderActions(
            lambda: dict(self.settings), self._persist_voice_settings,
        )
        self._commands_lock = threading.Lock()
        self.snippets = {}
        self.trigger_index = compile_trigger_index({})
        self._load_commands()
        self.voice = VoiceController(
            self.settings, task_runner=self.task_runner,
            insert_text=self._insert_voice_text, expand_trigger=self.expand_from_voice,
            notify=self.notify_error, logger=self.logger,
            persist_settings=self._persist_voice_settings,
            capture_target=self._capture_voice_target, restore_target=self._restore_voice_target,
            secure_input_blocks=macos_permissions.secure_input_enabled,
            microphone_status=macos_permissions.check_microphone,
            on_status_change=self._voice_status_changed,
            history_dir=os.path.join(self.data_dir, "voice-history"),
        )
        self.voice.bind_library(lambda: self.snippets, lambda: self.trigger_index)
        meeting_root = os.path.join(self.data_dir, "meetings")
        # One lazy MeetingStore is shared by the controller and its
        # sidecar/index façade; the workspace and disposable SQLite catalog
        # live beside ``meetings/`` under the app data home.
        self.meeting_library = MeetingLibrary(meeting_root, workspace_root=self.data_dir)
        self.meetings = MeetingController(
            meeting_root, self.voice, notify=self.notify_error, library=self.meeting_library,
            prepare_models=True, settings_getter=lambda: dict(self.settings),
        )

    def open_meetings(self, icon=None, item=None):
        self.gui.submit(self._show_meetings)

    def _show_meetings(self, root):
        host = self._tauri_manager()
        if host is not None:
            host.show("recording" if self.meetings.snapshot().get("state") in CAPTURE_STATES else None)
            return
        self._show_manager_window(root)
        if self.meetings.snapshot().get("state") not in CAPTURE_STATES:
            return
        notebook = self._manager_notebook
        tab = self._manager_recording_tab
        if notebook is None or tab is None:
            return
        try:
            notebook.select(tab)
        except tk.TclError:
            pass

    def _rebuild_meeting_monitor(self):
        # Called from the GUI worker after persistence; listener construction stays off Tk.
        from voice_hotkey import VoiceHotkeyMonitor, parse_chord
        with self._settings_lock:
            if self._meeting_monitor is not None:
                self._meeting_monitor.stop()
                self._meeting_monitor = None
            if self._quitting.is_set() or not self._meeting_startup_ready:
                return
            try:
                validate_hotkey_conflicts(self.settings)
                settings = resolve_meeting_settings(self.settings)
                if not settings.hotkey:
                    return
                chord = parse_chord(settings.hotkey)
                monitor = VoiceHotkeyMonitor(chord, chord,
                    # Keyboard callbacks only enqueue a GUI request.  They do
                    # not read settings, open capture devices, show Tk, or join.
                    on_press=lambda mode: self._meeting_hotkey_request(),
                    on_release=lambda mode: None,
                    passthrough_state=self.voice.hotkey_edit_state)
                monitor.start()
                self._meeting_monitor = monitor
            except Exception:
                self.notify_error(tr("Atalho de gravação indisponível. Revise os atalhos nas configurações."))

    def _meeting_hotkey_request(self):
        """Bounded keyboard callback: enqueue the shared GUI toggle path."""
        if self._quitting.is_set() or not self._meeting_startup_ready:
            return False
        epoch, editing = self.voice.hotkey_edit_state()
        if editing:
            return False
        try:
            @functools.wraps(self._meeting_hotkey_on_gui)
            def dispatch(root):
                self._meeting_hotkey_on_gui(root, hotkey_epoch=epoch)
            return bool(self.gui.submit(dispatch))
        except Exception:
            return False

    def _meeting_hotkey_on_gui(self, root, *, hotkey_epoch=None):
        if self._quitting.is_set() or not self._meeting_startup_ready:
            return
        epoch, editing = self.voice.hotkey_edit_state()
        if editing or hotkey_epoch is not None and hotkey_epoch != epoch:
            return
        host = self._tauri_manager()
        if host is not None:
            if self.meetings.snapshot().get("state", "idle") in CAPTURE_STATES:
                self.task_runner.start(self.meetings.stop, name="meeting-stop")
            else:
                self._request_tauri_start(host, "hotkey")
            return
        view = self._manager_meeting_view
        if view is None or getattr(view, "closed", False):
            self._show_manager_window(root)
            view = self._manager_meeting_view
        if view is None:
            return
        snapshot = self.meetings.snapshot()
        state = snapshot.get("state", "idle") if isinstance(snapshot, dict) else "idle"
        if state in {"starting", "recording", "paused", "stopping"}:
            view.stop()
        else:
            view.request_start("hotkey")

    def request_meeting_start(self, icon=None, item=None):
        """Tray callback routed to the same GUI-thread start path."""
        if self._quitting.is_set():
            return False
        try:
            return bool(self.gui.submit(self._request_meeting_start_on_gui))
        except Exception:
            return False

    def _request_meeting_start_on_gui(self, root):
        if not self._meeting_startup_ready:
            self.notify_error(tr("A gravação aguarda a recuperação local do SnipVoice."), key="meeting-startup")
            return
        host = self._tauri_manager()
        if host is not None:
            self._request_tauri_start(host, "tray")
            return
        self._show_manager_window(root)
        if self._manager_meeting_view is not None:
            self._manager_meeting_view.request_start("tray")

    @staticmethod
    def _request_tauri_start(host, origin):
        """The window owns the source choice and the consent dialog, as the Tk manager does."""
        host.show("recording")
        host.notify("recording.requestStart", {"origin": origin})

    def request_meeting_stop(self, icon=None, item=None):
        """Tray stop action; the controller stop request stays worker-owned."""
        if self._quitting.is_set():
            return False
        try:
            return bool(self.gui.submit(self._request_meeting_stop_on_gui))
        except Exception:
            return False

    def _request_meeting_stop_on_gui(self, root):
        view = self._manager_meeting_view
        if view is not None and not getattr(view, "closed", False):
            view.stop()
        else:
            # A closed manager has no BackgroundBridge to own this request.
            # Keep the controller stop off Tk just as the visible window does.
            self.task_runner.start(self.meetings.stop, name="meeting-stop")

    def _load_commands(self):
        from voice_commands import load_commands

        path = os.path.join(self.data_dir, "commands.json")
        with self._commands_lock:
            try:
                commands = load_commands(path)
            except (OSError, ValueError) as exc:
                self.logger.warning(f"Could not load spoken commands: {type(exc).__name__}")
                self.notify_error(tr("Não foi possível ler commands.json. Os comandos anteriores foram preservados."))
                return False
            self.snippets = commands
            self.trigger_index = compile_trigger_index(commands)
        return True

    def _save_commands(self, commands, expected):
        from voice_commands import save_commands

        with self._commands_lock:
            index = compile_trigger_index(commands)
            save_commands(os.path.join(self.data_dir, "commands.json"), commands, expected)
            self.snippets = dict(commands)
            self.trigger_index = index

    def reload_commands(self, icon=None, item=None):
        self.task_runner.start(self._load_commands, name="commands-load")

    def expand_from_voice(self, trigger):
        value = self.snippets.get(trigger)
        return bool(isinstance(value, str) and self.text_inserter.insert_text(value))

    def notify_error(self, message, key=None, cooldown_seconds=8):
        # Notifications never include recorded audio or transcript text.
        with self._notification_lock:
            now = time.monotonic()
            if key and now - self._notification_times.get(key, -float("inf")) < cooldown_seconds:
                return
            if key:
                self._notification_times[key] = now
        if self.icon is not None:
            self.icon.notify(message, "SnipVoice")
        else:
            self.logger.warning(message)

    def toggle_voice(self, icon=None, item=None):
        if self.voice is None:
            self.notify_error(tr("Entrada por voz indisponível. Verifique o runtime de transcrição."))
            return
        if self.voice.is_enabled():
            self.task_runner.start(self._disable_voice, name="voice-disable")
        else:
            self.gui.submit(self._confirm_and_enable_voice)

    def _tauri_manager(self):
        """The Tauri manager host when opted in and built; None keeps the Tk manager."""
        if self._manager_host is not None:
            return self._manager_host or None
        from manager_bridge import ManagerApi, ManagerHost, manager_executable, tauri_manager_requested
        import summary_models
        from manager_dictation import DictationActions
        from manager_library import LibraryActions
        from manager_readiness import ReadinessActions
        from manager_settings import SettingsActions

        if not tauri_manager_requested():
            self._manager_host = False
            return None
        checkout = None if getattr(sys, "frozen", False) else os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
        executable = manager_executable(get_runtime_resource_dir(), checkout)
        if executable is None:
            self.logger.warning("No manager window executable exists; using the Tk manager")
            self._manager_host = False
            return None
        api = ManagerApi(
            meetings=self.meetings, voice=self.voice,
            settings_getter=lambda: dict(self.settings),
            persist_settings=self._persist_voice_settings,
            startup_status=lambda: (self._meeting_startup_ready, self._meeting_startup_status),
            voice_presentation=lambda: voice_status_presentation(self.voice),
            history_status=voice_history_status,
            set_voice_enabled=self._manager_set_voice_enabled,
            on_language_changed=self._manager_language_changed,
            display_name=APP_DISPLAY_NAME, version=APP_VERSION,
        )
        api.extensions = [
            self._summary_provider_actions,
            LibraryActions(
                meetings=self.meetings, meeting_settings=api.saved_meeting_settings,
                summary_model_installed=summary_models.summary_model_is_installed,
                choose_path=self._choose_manager_path, startup_status=api.startup_status,
            ),
            SettingsActions(
                meetings=self.meetings, voice=self.voice, settings_getter=lambda: dict(self.settings),
                persist_settings=self._persist_voice_settings,
                on_settings_changed=lambda: self.task_runner.start(
                    self._rebuild_meeting_monitor, name="meeting-hotkey"),
                summary_models=summary_models, choose_directory=self._choose_manager_directory,
                notify=lambda method, params: self._manager_host and self._manager_host.notify(method, params),
                data_location=self.data_location, models_location=self.models_location,
                relocate_data=self.request_data_relocation, relocate_models=self.request_models_relocation,
            ),
            DictationActions(
                voice=self.voice, settings_getter=lambda: dict(self.settings),
                commands_getter=lambda: dict(self.snippets),
                save_commands=self._save_commands, reload_commands=self._load_commands,
                on_changed=self.refresh_tray_menu,
            ),
            ReadinessActions(meetings=self.meetings, startup_status=api.startup_status),
        ]
        self._manager_host = ManagerHost(
            api, executable, logger=self.logger, on_closed=self._tauri_manager_closed,
            on_spawn_failed=self._tauri_manager_unusable, on_unusable=self._tauri_manager_unusable,
        )
        return self._manager_host

    def _tauri_manager_unusable(self):
        """The window cannot start or render here (e.g. no WebView2): use Tk for this session."""
        self._manager_host = False
        self.notify_error(tr("A nova janela não abriu neste computador; usando a janela clássica."),
                          key="manager-unusable")
        self.gui.submit(self._show_manager_window)

    def _choose_manager_path(self, kind, title, filename, filetypes):
        """A native save or open dialog on the Tk thread for the Tauri window; "" when cancelled."""
        def ask(root):
            options = {"parent": root, "title": title, "filetypes": filetypes}
            if kind == "save":
                return filedialog.asksaveasfilename(initialfile=filename,
                                                    defaultextension=os.path.splitext(filename)[1], **options)
            return filedialog.askopenfilename(**options)
        return self.gui.call(ask) or ""

    def _choose_manager_directory(self, title, initial):
        """A native folder picker on the Tk thread for the Tauri window; "" when cancelled."""
        def ask(root):
            options = {"parent": root, "title": title, "mustexist": True}
            if initial:
                options["initialdir"] = initial
            return filedialog.askdirectory(**options)
        return self.gui.call(ask) or ""

    def _tauri_manager_closed(self):
        if self._quitting.is_set() or self._tray_close_notified or self.icon is None:
            return
        try:
            self.icon.notify(tr("SnipVoice continua na bandeja; gravação e processamento continuam"), "SnipVoice")
        except Exception:
            self.logger.warning("Could not show the close-to-tray notice")
        else:
            self._tray_close_notified = True

    def _manager_language_changed(self, language):
        self.settings["language"] = i18n.set_language(language)
        self.refresh_tray_menu()

    def _manager_set_voice_enabled(self, enabled, _confirmed):
        """Bridge worker: the Ditado switch and retry share automatic preparation."""
        if not enabled:
            self.task_runner.start(self._disable_voice, name="voice-disable")
            return {"status": "accepted"}
        if self._voice_microphone_blocked():
            return {"status": "blocked"}
        self.gui.submit(self._start_voice_enable)
        return {"status": "accepted"}

    def _show_manager_window(self, root):
        host = self._tauri_manager()
        if host is not None:
            host.show()
            return
        if self.manager_window is not None and self.manager_window.winfo_exists():
            self.manager_window.deiconify()
            self.manager_window.lift()
            view = self._manager_meeting_view
            if view is not None:
                view.set_visible(True)
            return
        appearance = ui_theme.normalize_preference(self.settings.get("appearance"))
        ui = ui_theme.bind(root, preference=appearance)
        window = tk.Toplevel(root)
        self.manager_window = window
        window._snipvoice_set_icon = self._set_window_icon
        window.title(APP_DISPLAY_NAME)
        geometry, min_width, min_height = ui.manager_window_size
        window.geometry(geometry)
        window.minsize(min_width, min_height)
        window.configure(bg=ui.surface)
        self._set_window_icon(window)
        style = ttk.Style(window)
        ui_theme.apply_ttk_theme(style, resolved=ui)
        ui_theme.configure_manager_styles(style, ui)
        ui_theme.apply_window_chrome(window, ui)

        # Identity, navigation, and the privacy promise share a left sidebar
        # so every page gets the window's full height; the notebook below is
        # only the page container and draws no tab strip.
        sidebar = tk.Frame(window, bg=ui.surface_alt, padx=ui.space_md, pady=ui.space_lg)
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        tk.Frame(window, bg=ui.divider, width=1).pack(side=tk.LEFT, fill=tk.Y)
        identity = tk.Frame(sidebar, bg=ui.surface_alt)
        identity.pack(fill=tk.X, padx=(ui.space_sm, 0), pady=(0, ui.space_lg))
        logo = self._sidebar_logo(window)
        if logo is not None:
            logo_label = tk.Label(identity, image=logo, bg=ui.surface_alt)
            logo_label.image = logo  # Tk keeps no reference of its own.
            logo_label.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, ui.space_sm))
        tk.Label(
            identity,
            text="SnipVoice",
            font=ui.font(12, "bold"),
            bg=ui.surface_alt,
            fg=ui.text_strong,
            anchor="w",
        ).grid(row=0, column=1, sticky="w")
        tk.Label(
            identity,
            text=APP_DISPLAY_NAME.removeprefix("SnipVoice "),
            font=ui.caption(),
            bg=ui.surface_alt,
            fg=ui.text_muted,
            anchor="w",
        ).grid(row=1, column=1, sticky="w", pady=(ui.space_xs, 0))
        nav = tk.Frame(sidebar, bg=ui.surface_alt)
        nav.pack(fill=tk.BOTH, expand=True)
        privacy = tk.Frame(sidebar, bg=ui.surface_alt)
        privacy.pack(side=tk.BOTTOM, fill=tk.X, padx=(ui.space_sm, 0))
        tk.Label(
            privacy,
            text=tr("Transcrição local"),
            font=ui.caption(),
            bg=ui.surface_alt,
            fg=ui.text_muted,
            anchor="w",
        ).pack(fill=tk.X)

        notebook = ttk.Notebook(window, style="Pages.TNotebook")
        self._manager_notebook = notebook
        notebook.pack(fill=tk.BOTH, expand=True)
        from meeting_gui import add_meeting_tabs
        meeting_view = add_meeting_tabs(
            root, window, notebook, self.meetings,
            lambda: dict(self.settings), self._persist_voice_settings,
            on_settings_changed=lambda: self.task_runner.start(
                self._rebuild_meeting_monitor, name="meeting-hotkey"),
            on_recording_state_changed=self._manager_recording_state_changed,
            on_appearance_changed=lambda preference: self._reopen_manager_for_appearance(
                root, preference,
            ),
            on_language_changed=lambda language: self._reopen_manager_for_language(
                root, language,
            ),
            set_window_icon=self._set_window_icon,
            data_location=self.data_location,
            relocate_data=self.request_data_relocation,
            models_location=self.models_location,
            relocate_models=self.request_models_relocation,
            summary_provider_actions=self._summary_provider_actions,
        )
        dictation_settings = meeting_view.settings_sections.add("dictation", tr("Ditado"))
        leave_settings = meeting_view.request_leave_settings
        meeting_view.request_leave_settings = lambda after: (
            self._request_leave_voice_settings(after)
            if meeting_view.settings_sections.current == "dictation"
            else leave_settings(after)
        )
        self._manager_meeting_view = meeting_view
        meeting_view.preference_gate = self._before_manager_preference
        meeting_view.on_forms_settled = self._manager_forms_settled
        self._manager_recording_tab = meeting_view.recording_tab
        self._manager_library_tab = meeting_view.library_tab
        meeting_view.set_startup_status(
            self._meeting_startup_ready,
            tr(self._meeting_startup_status),
        )
        tab = tk.Frame(notebook, bg=ui.surface)
        self._manager_voice_tab = tab
        # Dictation is the primary destination; Settings remains last.
        notebook.insert(0, tab, text=tr("Ditado"))
        if self.voice is None:
            tk.Label(tab, text=tr("Entrada por voz indisponível. Verifique o runtime de transcrição."),
                     bg=ui.surface, fg=ui.text, font=ui.font(11), wraplength=640).pack(padx=24, pady=24)
            tk.Label(dictation_settings, text=tr("Entrada por voz indisponível. Verifique o runtime de transcrição."),
                     bg=ui.surface, fg=ui.text, font=ui.font(11), wraplength=640).pack(anchor="w")
            models_parent = getattr(meeting_view, "transcription_models_parent", None)
            if models_parent is not None:
                tk.Label(
                    models_parent,
                    text=tr("Modelos de transcrição indisponíveis. Verifique o runtime de transcrição."),
                    bg=ui.card,
                    fg=ui.text_muted,
                    font=ui.font(9),
                    wraplength=640,
                    justify="left",
                ).pack(anchor="w", pady=(0, ui.space_md))
        else:
            self._create_voice_tab(
                tab,
                window,
                models_parent=getattr(meeting_view, "transcription_models_parent", None),
                settings_parent=dictation_settings,
                on_settings=lambda: (self._select_manager_destination(meeting_view.settings_tab),
                                     meeting_view.settings_sections.select("dictation")),
            )
            for widget in (dictation_settings, *self._voice_descendants(dictation_settings)):
                self._bind_mousewheel(widget, meeting_view.settings_canvas)
                widget.bind("<FocusIn>", lambda event: self._reveal_voice_field(
                    event.widget, meeting_view.settings_content, meeting_view.settings_canvas), add="+")
        meeting_view.attach_voice_status(
            lambda: {"enabled": bool(self.voice is not None and self.voice.is_enabled()),
                     "state": self.voice.state if self.voice is not None else "disabled",
                     "status": self.voice.status_label() if self.voice is not None else ""}, tab,
        )
        self._build_manager_nav(ui, nav, notebook, self._select_manager_destination)
        notebook.select(tab)
        saved_state = getattr(self, "_manager_view_state", None)
        if saved_state is not None:
            meeting_view.restore_view_state(saved_state)
            self._manager_view_state = None
        # Keep the four destinations available from the keyboard while focus
        # remains inside a recording, search, or settings control.
        def select_destination(index):
            self._select_manager_destination(index)
            return "break"

        for index in range(4):
            window.bind(
                f"<Control-Key-{index + 1}>",
                lambda _event, tab_index=index: select_destination(tab_index),
            )
        window.protocol("WM_DELETE_WINDOW", self._close_settings_window)
        window.bind("<FocusIn>", lambda event: self._reprobe_manager_appearance(root, ui)
                    if event.widget is window else None, add="+")
        window.bind("<Control-s>", self._save_manager_voice_shortcut, add="+")
        window_width, window_height = (int(value) for value in geometry.split("x"))
        screen_width = window.winfo_screenwidth()
        screen_height = window.winfo_screenheight()
        window_width = min(window_width, screen_width)
        window_height = min(window_height, screen_height)
        x = max(0, (screen_width - window_width) // 2)
        y = max(0, (screen_height - window_height) // 2)
        window.geometry(f"{window_width}x{window_height}+{x}+{y}")

    @staticmethod
    def _build_manager_nav(ui, nav, notebook, on_select=None):
        """One sidebar button per notebook page, in tab order, tracking selection."""
        bg = nav.cget("background")
        items = {}
        for index, tab_id in enumerate(notebook.tabs()):
            item = tk.Frame(nav, bg=bg)
            item.pack(side=tk.BOTTOM if index == 3 else tk.TOP, fill=tk.X, pady=ui.space_xs)
            # Windows selection indicator: a 3x16 pill on the selection plane.
            marker = tk.Frame(item, bg=bg, width=3, height=16)
            marker.pack(side=tk.LEFT)
            # A page's state ("Desligado", "● Gravando · 12:03") is a caption
            # under its one-line label, never a second centered button line.
            column = tk.Frame(item, bg=bg)
            column.pack(side=tk.LEFT, fill=tk.X, expand=True)
            row = tk.Frame(column, bg=bg)
            row.pack(fill=tk.X)
            select = lambda _event=None, target=tab_id: (on_select or notebook.select)(target)
            icon = tk.Label(row, text=ui.icon(("dictation", "record", "library", "settings")[index]),
                            font=ui.icon_font(), fg=ui.text_muted, bg=bg, takefocus=False)
            icon.pack(side=tk.LEFT, padx=ui.space_sm)
            icon.bind("<Button-1>", select)
            button = tk.Button(
                row, text=notebook.tab(tab_id, "text").split("\n", 1)[0], font=ui.body(),
                anchor="w", command=select,
                **ui.nav_button_colors(bg), **ui.button_chrome(compact=True, ring=False),
            )
            ui_theme.focus_ring(button, ui)
            button.pack(side=tk.LEFT, fill=tk.X, expand=True)
            # Inset the caption to the label's first character.
            inset = (icon.winfo_reqwidth() + 2 * ui.space_sm
                     + button.winfo_pixels(button.cget("padx")) + button.winfo_pixels(button.cget("bd")))
            caption = tk.Label(column, font=ui.caption(), anchor="w", justify="left", bg=bg,
                               fg=ui.text_muted, padx=0, takefocus=False)
            caption.bind("<Button-1>", select)
            items[str(tab_id)] = (item, button, marker, icon, (column, row), caption, inset)
        # The selected label turns semibold; reserve the widest semibold label
        # so selecting a page never widens the sidebar and shifts every page.
        strong = tkfont.Font(root=nav, font=ui.body_strong())
        widest = max(inset + strong.measure(button.cget("text"))
                     + button.winfo_pixels(button.cget("padx")) + button.winfo_pixels(button.cget("bd"))
                     for _item, button, *_rest, inset in items.values())
        tk.Frame(nav, bg=bg, width=3 + widest, height=0).pack(side=tk.TOP)

        def highlight(_event=None):
            current = str(notebook.select())
            for tab_id, (item, button, marker, icon, frames, caption, inset) in items.items():
                selected = tab_id == current
                colors = ui.nav_button_colors(bg, selected=selected)
                plane = colors.get("bg", bg)
                label, _newline, state = notebook.tab(tab_id, "text").partition("\n")
                item.configure(bg=plane)
                for frame in frames:
                    frame.configure(bg=plane)
                button.configure(text=label, font=ui.body_strong() if selected else ui.body(),
                                 **colors)
                caption.configure(text=state, bg=plane)
                if state and not caption.winfo_manager():
                    caption.pack(fill=tk.X, padx=(inset, ui.space_sm), pady=(0, ui.space_xs))
                elif not state and caption.winfo_manager():
                    caption.pack_forget()
                marker.configure(bg=ui.accent_mark if selected else plane)
                icon.configure(bg=plane, fg=ui.select_fg if selected else ui.text_muted)

        notebook.bind("<<NotebookTabChanged>>", highlight, add="+")
        notebook.bind("<<ManagerStatusChanged>>", highlight, add="+")
        highlight()

    def _manager_recording_state_changed(self, state, _snapshot):
        self.refresh_tray_menu()
        window = self.manager_window
        if window is not None and window.winfo_exists():
            labels = {"starting": tr("Iniciando"), "recording": tr("Gravando"),
                      "paused": tr("Pausado"), "stopping": tr("Salvando")}
            window.title(APP_DISPLAY_NAME + (" · " + labels[state] if state in labels else ""))

    def _reopen_manager_for_appearance(self, root, preference):
        """Publish the persisted preference only at current rebuild admission."""
        preference = ui_theme.normalize_preference(preference)
        self._reopen_manager(root, before_reopen=ui_theme.reset, preflight_done=True,
                             publish=lambda: self.settings.update(appearance=preference))

    def _reopen_manager_for_language(self, root, language):
        """Apply a persisted interface language to the tray and a rebuilt manager."""
        def publish():
            self.settings["language"] = i18n.set_language(language)
            self.refresh_tray_menu()
        self._reopen_manager(root, preflight_done=True, publish=publish)

    def _before_manager_preference(self, operation):
        form = getattr(self, "_manager_voice_form", None)
        view = self._manager_meeting_view
        if ((form and form["saving"]()) or getattr(view, "_title_save_pending", None)
                or getattr(view, "_summary_provider_saving", False) is True or any(draft["saving"] for draft in
                getattr(view, "_settings_drafts", {}).values())):
            self._manager_preference_waiter = operation
            return
        operation()

    def _manager_forms_settled(self):
        if (getattr(self, "_manager_preference_waiter", None) is None or self._quitting.is_set()
                or getattr(self, "_manager_resume_after", None) is not None):
            return
        owner = self.manager_window
        if owner is None:
            return
        def resume():
            if getattr(self, "_manager_resume_after", None) != (owner, token):
                return
            self._manager_resume_after = None
            if self.manager_window is not owner or self._quitting.is_set():
                return
            operation = getattr(self, "_manager_preference_waiter", None)
            if operation is not None:
                self._manager_preference_waiter = None
                self._before_manager_preference(operation)
        token = owner.after_idle(resume)
        self._manager_resume_after = (owner, token)

    def _cancel_manager_resume(self):
        pending, self._manager_resume_after = getattr(self, "_manager_resume_after", None), None
        if pending is not None:
            owner, token = pending
            owner.after_cancel(token)

    def _reprobe_manager_appearance(self, root, ui):
        if (getattr(self, "_system_reprobe_pending", False) or self._quitting.is_set()
                or not ui_theme.system_appearance_changed(self.manager_window, ui)):
            return
        self._system_reprobe_pending = True
        def rebuild():
            self._reopen_manager(root, before_reopen=ui_theme.reset, preflight_done=True)
            self._system_reprobe_pending = False
        def cancelled():
            self._system_reprobe_pending = False
        self._manager_meeting_view._request_preference(rebuild, cancelled)

    def _save_manager_voice_shortcut(self, _event=None):
        view = self._manager_meeting_view
        if (str(self._manager_notebook.select()) == str(view.settings_tab)
                and view.settings_sections.current == "dictation"
                and getattr(self, "_manager_voice_form", None)):
            if self._manager_voice_form["dirty"]():
                self._manager_voice_form["save"]()
            return "break"

    def _request_leave_voice_settings(self, after):
        form = getattr(self, "_manager_voice_form", None)
        if not form or not (form["dirty"]() or form["saving"]()):
            after()
        elif form["saving"]():
            form["after_save"] = after
        else:
            answer = ui_theme.confirm_draft(self.manager_window)
            if answer == "save":
                form["after_save"] = after
                form["save"]()
            elif answer == "discard":
                form["discard"]()
                after()

    def _select_manager_destination(self, target):
        notebook = self._manager_notebook
        target = notebook.tabs()[target] if isinstance(target, int) else target
        current = str(notebook.select())
        if current == str(target):
            return
        def select():
            notebook.select(target)
        if current == str(self._manager_meeting_view.settings_tab):
            self._manager_meeting_view.request_leave_settings(select)
        else:
            select()

    def _reopen_manager(self, root, *, before_reopen=None, preflight_done=False, publish=None):
        requested_owner = getattr(self, "manager_window", None)
        def reopen():
            if before_reopen is not None:
                before_reopen()
            self._show_manager_window(root)

        def finish():
            self._destroy_manager_window()
            root.after_idle(reopen)

        def admitted():
            if (self._quitting.is_set()
                    or preflight_done and self.manager_window is not requested_owner):
                return
            if publish is not None:
                publish()
            view = self._manager_meeting_view
            if view is not None and not view.closed:
                self._manager_view_state = view.capture_view_state()
                form = getattr(self, "_manager_voice_form", None)
                if form:
                    self._manager_voice_restore = form["capture"]()
                if preflight_done:
                    view.close_without_prompt(destroy=False, after_close=finish)
                else:
                    view.close(destroy=False, after_close=finish)
            else:
                finish()
        if preflight_done:
            # Recheck at execution, after any current completion callback's UI
            # work returns. Saves may have been admitted since initial preflight.
            root.after_idle(lambda: self._before_manager_preference(admitted)
                            if self.manager_window is requested_owner and not self._quitting.is_set() else None)
        else:
            admitted()

    def _close_settings_window(self, force=False):
        meeting_view = self._manager_meeting_view
        if not force:
            window = self.manager_window
            if window is not None:
                window.withdraw()
                if meeting_view is not None:
                    meeting_view.set_visible(False)
                if not getattr(self, "_tray_close_notified", False) and self.icon is not None:
                    try:
                        self.icon.notify(tr("SnipVoice continua na bandeja; gravação e processamento continuam"),
                                         "SnipVoice")
                    except Exception:
                        self.logger.warning("Could not show the close-to-tray notice")
                    else:
                        self._tray_close_notified = True
            return
        if meeting_view is not None and not meeting_view.closed:
            if force:
                meeting_view.close_without_prompt(destroy=False)
            else:
                meeting_view.close(destroy=False, after_close=self._destroy_manager_window)
                return
        self._destroy_manager_window()

    def _destroy_manager_window(self):
        self._cancel_manager_resume()
        self._manager_voice_refresher = None
        self._manager_voice_form = None
        self._manager_preference_waiter = None
        self._manager_voice_tk_vars = []
        self._manager_voice_tab = None
        self._manager_notebook = None
        self._manager_meeting_view = None
        self._manager_recording_tab = None
        self._manager_library_tab = None
        window, self.manager_window = self.manager_window, None
        if window is not None:
            window.destroy()
        gc.collect()

    def _sidebar_logo(self, window, size=32):
        """The app icon at ``size`` logical pixels, or None if it cannot load.

        Built from the bundled .ico (packaged builds ship no PNG) and handed to
        Tk as PNG data, so no Pillow-Tk bridge has to be packaged.
        """
        pixels = max(16, round(size * window.winfo_fpixels("1i") / 96))
        try:
            with Image.open(os.path.join(get_runtime_resource_dir(), "snipvoice.ico")) as icon:
                icon.size = min(icon.info.get("sizes") or {icon.size},
                                key=lambda size: (abs(size[0] - pixels), -size[0]))
                image = icon.convert("RGBA").resize((pixels, pixels), Image.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            return tk.PhotoImage(master=window, data=base64.b64encode(buffer.getvalue()))
        except (OSError, ValueError, tk.TclError):
            self.logger.warning("Could not load the sidebar icon")
            return None

    def _set_window_icon(self, window):
        if platform_support.IS_WINDOWS:
            path = os.path.join(get_runtime_resource_dir(), "snipvoice.ico")
            try:
                window.iconbitmap(path)
            except tk.TclError:
                self.logger.warning("Could not load the window icon")

    def on_tray_ready(self, icon):
        icon.visible = True
        for index, notice in enumerate(self._startup_notices):
            self.notify_error(notice, key=f"data-dir-{index}")
        self.task_runner.start(self._resolve_startup, name="startup-checks")

    def _resolve_startup(self):
        startup_error = ""
        startup_status = N_("Privacidade e recuperação local verificadas.")
        # Privacy defaults and interrupted retention journals are resolved in
        # one worker before the meeting hotkey or destructive UI is admitted.
        # Expired trash is deliberately left untouched here.
        try:
            self.meetings.refresh_privacy_defaults()
            recovered = self.meetings.recover_retention_operations()
            if recovered:
                startup_status = N_("Recuperação local concluída; revise a lixeira se necessário.")
            else:
                startup_status = N_("Privacidade e recuperação local verificadas.")
        except Exception as exc:
            startup_error = type(exc).__name__
            startup_status = N_(
                "A recuperação local exige reconciliação manual; gravação, hotkeys e exclusões estão bloqueadas."
            )
        # Keep only an internal classification; exception text may contain a
        # workspace path and must never reach status/tray/log surfaces.
        self._meeting_startup_error = startup_error
        self._meeting_startup_status = startup_status
        self._meeting_startup_ready = not bool(startup_error)
        self._autostart_state = platform_support.autostart_state()
        if platform_support.IS_MAC:
            status = macos_permissions.check_permissions()
            if macos_permissions.needs_onboarding(status):
                self.notify_error(tr("Conceda Monitoramento de Entrada e Acessibilidade ao SnipVoice e reinicie."))
        if self.voice.is_enabled():
            self.task_runner.start(self.voice.prepare_dictation, persist=False, name="dictation-preparation")
        if self._meeting_startup_ready:
            self._rebuild_meeting_monitor()
            self.task_runner.start(self._retention_loop, name="retention")
        else:
            self.notify_error(
                tr("A recuperação local do SnipVoice precisa de revisão manual; o atalho de reunião foi desativado."),
                key="meeting-recovery",
            )
        try:
            self.gui.submit(
                lambda root: self._surface_meeting_startup(root),
            )
        except Exception:
            pass
        self.refresh_tray_menu()

    def _retention_loop(self):
        """Apply the automatic retention settings now, then periodically."""
        while not self._quitting.is_set():
            try:
                result = self.meetings.sweep_retention()
                if not isinstance(result, dict):
                    result = {}
                if result.get("trashed"):
                    self.logger.info("Moved %d recording(s) past the retention period to the trash",
                                     result["trashed"])
                if result.get("raw_removed"):
                    self.logger.info("Removed original tracks from %d recording(s) past the retention period",
                                     result["raw_removed"])
                if result.get("errors"):
                    self.logger.warning("Automatic retention skipped %d recording(s): %s",
                                        len(result["errors"]), ", ".join(sorted(set(result["errors"]))))
            except Exception as exc:
                # Class name only: exception text can carry workspace paths.
                self.logger.warning("Automatic retention failed: %s", type(exc).__name__)
            if self._quitting.wait(RETENTION_INTERVAL_SECONDS):
                return

    def _surface_meeting_startup(self, _root=None):
        view = self._manager_meeting_view
        if view is not None and not getattr(view, "closed", False):
            view.set_startup_status(self._meeting_startup_ready, tr(self._meeting_startup_status))

    def _autostart_menu_label(self, item=None):
        if self._autostart_state == platform_support.AUTOSTART_MANAGED:
            return tr("Iniciar com o sistema…")
        return tr("Iniciar com o sistema")

    def toggle_autostart(self, icon=None, item=None):
        self.task_runner.start(self._toggle_autostart, name="autostart-toggle")

    def _toggle_autostart(self):
        if self._autostart_state == platform_support.AUTOSTART_MANAGED:
            try:
                platform_support.open_startup_settings()
            except OSError:
                self.notify_error(tr("Não foi possível abrir as configurações de inicialização do Windows."))
            return
        try:
            if self._autostart_state == platform_support.AUTOSTART_CURRENT:
                changed = platform_support.remove_autostart()
            else:
                changed = platform_support.install_autostart()
            if not changed:
                self.notify_error(tr("Não foi possível alterar a inicialização automática do SnipVoice."))
        except OSError:
            self.notify_error(tr("Não foi possível alterar a inicialização automática do SnipVoice."))
        self._autostart_state = platform_support.autostart_state()
        self.refresh_tray_menu()

    def data_location(self):
        """Describe the data folder for the Configurações > Geral card."""
        return {
            "path": self.data_dir,
            "default": app_paths.default_data_dir(),
            "env_locked": bool(app_paths.env_data_dir()),
        }

    def models_location(self):
        """Describe the model root for the Configurações > Geral card."""
        return {
            "path": app_paths.configured_models_dir(),
            "default": app_paths.default_models_dir(),
            "env_locked": data_relocation.models_env_locked()
            or bool(self.voice is not None and self.voice.settings.cache_dir),
        }

    def request_models_relocation(self, target):
        """Record a model-folder move and restart. Return "" or a user-facing reason."""
        downloading = self.voice is not None and self.voice.model_download_in_progress()
        if self.meetings.is_busy() or downloading:
            return tr("Aguarde downloads, gravações e processamentos terminarem antes de mover os modelos.")
        try:
            data_relocation.request_models_relocation(app_paths.configured_models_dir(), target)
        except (OSError, data_relocation.RelocationError) as exc:
            return str(exc)
        self.relaunch_requested = True
        self.quit_app(None, None)
        return ""

    def request_data_relocation(self, target):
        """Record a move and restart. Return "" on success or a user-facing reason."""
        if self.meetings.is_busy():
            return tr("Aguarde a gravação, o processamento ou a reprodução terminar antes de mover os dados.")
        try:
            data_relocation.request_relocation(self.data_dir, target)
        except (OSError, data_relocation.RelocationError) as exc:
            return str(exc)
        self.relaunch_requested = True
        self.quit_app(None, None)
        return ""

    def quit_app(self, icon, item):
        if self._quitting.is_set():
            return
        self._quitting.set()
        # Joins never block a Tk/Cocoa callback; shutdown then schedules teardown.
        self.task_runner.start(self._shutdown, name="voice-shutdown")

    def _shutdown(self):
        with self._settings_lock:
            if self._meeting_monitor is not None:
                self._meeting_monitor.stop()
                self._meeting_monitor = None
        if self._manager_host:
            self._manager_host.shutdown()
        self.meetings.shutdown()
        self.voice.shutdown()
        self.gui.submit(self._shutdown_gui_owner)
        self.gui.stop()
        if self.icon is not None:
            self.icon.stop()

    def _shutdown_gui_owner(self, root):
        """Release every app-owned Tk reference on its owner at actual Quit."""
        self._cancel_manager_resume()
        timer, self._recording_indicator_after = getattr(self, "_recording_indicator_after", None), None
        if timer is not None:
            root.after_cancel(timer)
        indicator, self.voice_status_indicator = self.voice_status_indicator, None
        if indicator is not None:
            indicator.destroy()
        self._close_settings_window(force=True)
        gc.collect()

    def run(self, *, show_settings=False):
        if platform_support.tk_runs_on_main_thread():
            started = self.gui.adopt_main_thread()
        else:
            started = self.gui.ensure_started()
        if not started:
            raise RuntimeError("Could not start the shared GUI root")
        self.gui.submit(self._poll_recording_indicator)
        if platform_support.tk_runs_on_main_thread():
            platform_support.hide_dock_icon()
        menu = pystray.Menu(
            pystray.MenuItem(lambda _item: tr("Abrir Gravação…"), self.open_meetings, default=True),
            pystray.MenuItem(self._meeting_menu_label, self.request_meeting_start,
                             enabled=self._meeting_start_enabled),
            pystray.MenuItem(lambda _item: tr("Parar gravação"), self.request_meeting_stop,
                             enabled=self._meeting_stop_enabled),
            pystray.MenuItem(self._voice_menu_label, self.toggle_voice, checked=self._voice_menu_checked),
            pystray.MenuItem(lambda _item: tr("Configurar ditado…"), self.open_voice_settings),
            pystray.MenuItem(self._autostart_menu_label, self.toggle_autostart,
                             checked=lambda item: self._autostart_state == platform_support.AUTOSTART_CURRENT),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(APP_DISPLAY_NAME, lambda icon, item: None, enabled=False),
            pystray.MenuItem(lambda _item: tr("Sair"), self.quit_app),
        )
        self._tray_light = platform_support.IS_WINDOWS and ui_theme.windows_taskbar_light()
        self.icon = TrayIcon("snipvoice",self._tray_image(self._tray_light), APP_DISPLAY_NAME, menu,
                                 **platform_support.tray_icon_options())
        if show_settings:
            self.open_meetings()
        if platform_support.tk_runs_on_main_thread():
            self.icon.run_detached(setup=self.on_tray_ready)
            self.gui.run_mainloop()
        else:
            self.icon.run(setup=self.on_tray_ready)

    @staticmethod
    def _tray_image(light):
        name = "snipvoice-tray-light.ico" if light else "snipvoice.ico"
        with Image.open(os.path.join(get_runtime_resource_dir(), name)) as image:
            if platform_support.IS_WINDOWS and (32, 32) in image.info.get("sizes", ()):
                image.size = (32, 32)
            return image.copy()

    def _follow_taskbar_theme(self):
        """Match the tray tile to the taskbar so only the glyph stands out."""
        light = ui_theme.windows_taskbar_light()
        if light != self._tray_light:
            self._tray_light = light
            self.icon.icon = self._tray_image(light)

    def _capture_voice_target(self):
        if VoiceTarget is None:
            return None
        handle = platform_support.capture_text_target()
        if handle is None:
            return VoiceTarget("self")
        return VoiceTarget("window", handle)


    def _restore_voice_target(self, target):
        if target is None:
            return False
        if target.kind == "form":
            return True
        if target.kind != "window":
            return False
        return platform_support.restore_text_target(target.handle)


    def _insert_voice_text(self, text):
        return bool(self.text_inserter.insert_text(text))


    def _persist_voice_settings(self, payload):
        with self._settings_lock:
            current = load_settings(self.settings_file)
            if not isinstance(current, dict):
                current = {}
            current.update(payload)
            validate_hotkey_conflicts(current)
            if save_settings(self.settings_file, current):
                self.settings.update(payload)
                return True
            return False


    def _voice_menu_label(self, _text=None):
        if self.voice is None:
            return tr("Entrada por voz")
        return self.voice.status_label()

    def _meeting_menu_label(self, _item=None):
        try:
            snapshot = self.meetings.snapshot()
            if not isinstance(snapshot, dict):
                snapshot = {}
        except Exception:
            snapshot = {}
        if snapshot.get("state", "idle") in CAPTURE_STATES:
            return tr("Gravação em andamento")
        job = start_blocker(snapshot)
        if job:
            return tr("Iniciar gravação (aguardando {job})", job=job)
        return tr("Iniciar gravação")

    def _meeting_start_enabled(self, _item=None):
        if not self._meeting_startup_ready:
            return False
        try:
            snapshot = self.meetings.snapshot()
            return snapshot.get("state", "idle") == "idle" and not start_blocker(snapshot)
        except Exception:
            return False

    def _meeting_stop_enabled(self, _item=None):
        try:
            state = self.meetings.snapshot().get("state", "idle")
            return state in {"starting", "recording", "paused", "stopping"}
        except Exception:
            return False


    def _voice_status_changed(self):
        """Refresh voice UI without touching Tk from a voice worker."""
        voice = self.voice
        if voice is None:
            return
        snapshot = voice.status_snapshot()
        try:
            self.gui.submit(
                lambda root, value=snapshot: self._render_voice_status(root, value)
            )
        except Exception as exc:
            self.logger.warning(f"Não foi possível atualizar o indicador de voz: {exc}")
        tray_state = (snapshot.get("state"), snapshot.get("download_active"),
                      snapshot.get("download_profile"), snapshot.get("enabled"),
                      snapshot.get("meeting_busy"), voice.settings.profile,
                      voice.settings.language)
        changed = tray_state != getattr(self, "_voice_tray_state", None)
        self._voice_tray_state = tray_state
        if changed and snapshot["state"] not in {"recording", "transcribing", "routing"}:
            self.refresh_tray_menu()
        if self._manager_host:
            self._manager_host.voice_changed()


    def _render_voice_status(self, root, snapshot):
        if self.voice_status_indicator is None:
            self.voice_status_indicator = VoiceStatusIndicator(root, on_open=self._queue_indicator_target)
        meeting = self.meetings.snapshot()
        if (meeting.get("state") in {"starting", "recording", "paused", "stopping", "postprocessing"}
                or meeting.get("processing") and (meeting.get("audio_export") or {}).get("stage")
                in {"preparing", "encoding", "finalizing"}):
            self._render_recording_indicator(root, meeting)
        else:
            self.voice_status_indicator.update(snapshot["state"], snapshot["mode"])
        self._refresh_manager_voice_tab()
        for refresh in tuple(getattr(self, "_voice_history_refreshers", ())):
            refresh()


    def _render_recording_indicator(self, root, snapshot):
        if self.voice_status_indicator is None:
            self.voice_status_indicator = VoiceStatusIndicator(root, on_open=self._queue_indicator_target)
        host = self._manager_host
        if host:
            hidden = not host.window_visible
        else:
            window = self.manager_window
            hidden = window is None or window.state() in {"withdrawn", "iconic"}
        if hidden:
            self.voice_status_indicator.update_meeting(snapshot)
        else:
            self.voice_status_indicator.hide()

    def _queue_indicator_target(self, session_id=None):
        # A Cocoa target/action frame must never call Tcl, even on the main thread.
        self.gui.submit(lambda _root: self._open_indicator_target(session_id))

    def _open_indicator_target(self, session_id=None):
        # Called only by a deliberate pointer click on the GUI-owned HUD.
        host = self._tauri_manager()
        if host is not None:
            host.show("library" if session_id else "recording")
            if session_id:
                host.notify("library.open", {"id": session_id})
            return
        self._show_manager_window(self.gui.root)
        view = self._manager_meeting_view
        if session_id and view is not None:
            self._manager_notebook.select(view.library_tab)
            view.load_session(session_id)
        elif view is not None:
            self._manager_notebook.select(view.recording_tab)

    def _poll_recording_indicator(self, root):
        """Observe capture independently of manager lifetime, using only the Tk pump."""
        self._recording_indicator_after = None
        if self._quitting.is_set():
            if self.voice_status_indicator is not None:
                self.voice_status_indicator.hide()
            return
        snapshot = self.meetings.snapshot()
        voice = self.voice.status_snapshot()
        # The tray menu names what holds Start; redraw it only when that changes.
        menu_key = (snapshot.get("state"), start_blocker(snapshot))
        if menu_key != self._meeting_menu_key:
            self._meeting_menu_key = menu_key
            self.refresh_tray_menu()
        from voice_indicator import indicator_content, meeting_indicator_content
        content = meeting_indicator_content(snapshot)
        voice_content = indicator_content(voice.get("state"), voice.get("mode"))
        tooltip = APP_DISPLAY_NAME + (" · " + content[1] if content else
                                      " · " + voice_content[0] if voice_content else "")
        if self.icon is not None and getattr(self, "_tray_status_title", None) != tooltip:
            self._tray_status_title = tooltip
            self.icon.title = tooltip
        if self.icon is not None and platform_support.IS_WINDOWS:
            self._follow_taskbar_theme()
        if (snapshot.get("state") in {"starting", "recording", "paused", "stopping", "postprocessing"}
                or snapshot.get("processing") and (snapshot.get("audio_export") or {}).get("stage")
                in {"preparing", "encoding", "finalizing"}
                or voice.get("state") not in {"recording", "transcribing", "routing"}):
            self._render_recording_indicator(root, snapshot)
        busy = (snapshot.get("state") in CAPTURE_STATES or snapshot.get("processing")
                or voice.get("state") in {"recording", "transcribing", "routing"})
        self._recording_indicator_after = root.after(200 if busy else 1000,
                                                    lambda: self._poll_recording_indicator(root))


    def _refresh_manager_voice_tab(self):
        """Update manager voice widgets. GUI thread only; no-op after close."""
        refresher = self._manager_voice_refresher
        if refresher is None:
            return
        try:
            refresher()
        except Exception as exc:
            self.logger.warning(f"Falha ao atualizar a aba de voz: {exc}")


    def _voice_menu_checked(self, _item=None):
        return bool(self.voice is not None and self.voice.is_enabled())


    def _voice_menu_visible(self, _item=None):
        return self.voice is not None


    def _disable_voice(self):
        """Join capture workers off the Tk/Cocoa callback that requested disable."""
        if self.voice is None:
            return
        self.voice.disable()
        self.refresh_tray_menu()


    def _confirm_and_enable_voice(self, _root=None):
        if self._voice_microphone_blocked():
            self._refresh_manager_voice_tab()
            return
        self._start_voice_enable()

    def _voice_microphone_blocked(self):
        if macos_permissions.check_microphone() != macos_permissions.DENIED:
            return False
        self.notify_error(
            tr("O macOS bloqueou o microfone. Conceda Microfone em Privacidade "
               "e reinicie o SnipVoice."),
            key="voice-mic",
        )
        macos_permissions.open_settings_pane(macos_permissions.MICROPHONE)
        return True

    def _start_voice_enable(self, _root=None):
        """GUI thread: enable dictation on the task runner."""
        if getattr(self, "_voice_enable_pending", False):
            return
        self._voice_enable_pending = True
        voice = self.voice

        def enable():
            try:
                if self.voice is voice and not self._quitting.is_set():
                    voice.prepare_dictation()
                    self.refresh_tray_menu()
            except Exception:
                self.notify_error(tr("Não foi possível ativar o ditado. Tente novamente."), key="voice-enable")
            finally:
                def finished(_root):
                    self._voice_enable_pending = False
                    if self.voice is voice:
                        self._refresh_manager_voice_tab()
                self.gui.submit(finished)
        try:
            self.task_runner.start(enable, name="voice-enable")
        except Exception:
            self._voice_enable_pending = False
            self.notify_error(tr("Não foi possível ativar o ditado. Tente novamente."), key="voice-enable")


    def open_voice_settings(self, icon=None, item=None):
        """Open the voice profile/license controls on the GUI thread."""
        try:
            self.gui.submit(self._show_voice_settings)
        except Exception as exc:
            self.logger.error(f"Erro ao abrir configurações de voz: {exc}")
            self.notify_error(
                tr("Erro ao abrir configurações de voz: {error}", error=exc),
                key="voice-settings-open",
                cooldown_seconds=5,
            )


    def _show_voice_settings(self, root):
        """Open the dictation settings in the manager from the tray."""
        host = self._tauri_manager()
        if host is not None:
            host.show("settings", settings_section="dictation")
            return
        self._show_manager_window(root)
        notebook = self._manager_notebook
        view = self._manager_meeting_view
        tab = view.settings_tab if view is not None else None
        if notebook is None or tab is None:
            return
        try:
            self._select_manager_destination(tab)
            view.settings_sections.user_select("dictation")
        except tk.TclError:
            pass


    def _show_voice_third_party_notices(self, owner, notices):
        """Show model licenses in a bounded, scrollable child window."""
        ui = ui_theme.theme()
        dialog = tk.Toplevel(owner)
        ui_theme.prepare_dialog(dialog, owner, resolved=ui, set_icon=self._set_window_icon)
        dialog.title(tr("Licenças e atribuições"))
        dialog.geometry("700x420")
        dialog.minsize(520, 300)
        dialog.configure(bg=ui.surface)
        dialog.transient(owner)

        container = tk.Frame(dialog, bg=ui.surface, padx=16, pady=16)
        container.pack(fill=tk.BOTH, expand=True)
        container.grid_columnconfigure(0, weight=1)
        container.grid_rowconfigure(1, weight=1)

        tk.Label(
            container,
            text=tr("Licenças e atribuições"),
            font=ui.font(11, "bold"),
            bg=ui.surface,
            fg=ui.text,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, ui.space_md))

        notice_text = tk.Text(
            container,
            wrap=tk.WORD,
            font=ui.font(9),
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=ui.border,
            padx=ui.space_md,
            pady=8,
            **ui.text_colors(),
        )
        scrollbar = ttk.Scrollbar(
            container,
            orient=tk.VERTICAL,
            command=notice_text.yview,
        )
        notice_text.configure(yscrollcommand=scrollbar.set)
        notice_text.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")
        notice_text.insert("1.0", "\n\n".join(notices))
        notice_text.configure(state=tk.DISABLED)

        ui_theme.button(
            container, tr("Fechar"), dialog.destroy, width=ui.button_width(10), resolved=ui,
        ).grid(row=2, column=0, columnspan=2, sticky="e", pady=(12, 0))

        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_on_screen(dialog)
        dialog.lift()
        dialog.focus_force()
        return dialog


    def _show_voice_replacements(self, owner):
        """Edit optional transcript corrections without creating another Tk root."""
        from voice_text_support import validate_replacements

        ui = ui_theme.theme()
        dialog = tk.Toplevel(owner)
        ui_theme.prepare_dialog(dialog, owner, resolved=ui, set_icon=self._set_window_icon)
        dialog.title(tr("Correções da transcrição"))
        dialog.transient(owner)
        dialog.resizable(True, True)
        dialog.minsize(480, 300)
        container = tk.Frame(dialog, bg=ui.surface, padx=16, pady=16)
        container.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            container,
            text=tr("Corrija termos recorrentes reconhecidos incorretamente."),
            bg=ui.surface,
            fg=ui.text,
            font=ui.font(9),
            wraplength=560,
            justify="left",
        ).pack(anchor="w", pady=(0, ui.space_md))
        list_frame = tk.Frame(container, bg=ui.surface)
        list_frame.pack(fill=tk.BOTH, expand=True)
        listbox = tk.Listbox(
            list_frame,
            height=8,
            font=ui.mono_font(9),
            **ui.listbox_colors(),
            **ui.entry_chrome(),
        )
        ui_theme.focus_ring(listbox, ui, shrink=("bd",))
        scrollbar = tk.Scrollbar(list_frame, orient=tk.VERTICAL, command=listbox.yview)
        listbox.configure(yscrollcommand=scrollbar.set)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        baseline = dict(
            getattr(self.voice.settings, "voice_replacements", {}) or {}
        )
        replacements = dict(baseline)

        def redraw():
            listbox.delete(0, tk.END)
            for source, replacement in replacements.items():
                listbox.insert(tk.END, f"{source}  →  {replacement}")

        def edit_selected():
            selection = listbox.curselection()
            if not selection:
                return
            source = list(replacements)[selection[0]]
            replacement = replacements[source]
            values = correction_form(source, replacement)
            if values is None:
                return
            checked = dict(replacements)
            checked.pop(source)
            checked[values["source"]] = values["replacement"]
            replacements.clear()
            replacements.update(checked)
            redraw()

        def correction_form(source="", replacement=""):
            def validate(values):
                candidate = dict(replacements)
                candidate.pop(source, None)
                candidate[values["source"]] = values["replacement"]
                if validate_replacements(candidate) != candidate:
                    raise ValueError(tr("O texto não pode ser vazio ou muito longo."))
            return ui_theme.form_dialog(dialog, tr("Correções da transcrição"),
                (("source", tr("Texto reconhecido incorretamente:"), source),
                 ("replacement", tr("Substituir por:"), replacement)),
                validate=validate, set_icon=self._set_window_icon)

        def add_entry():
            values = correction_form()
            if values is None:
                return
            replacements[values["source"]] = values["replacement"]
            redraw()

        def remove_entry():
            selection = listbox.curselection()
            if selection:
                replacements.pop(list(replacements)[selection[0]], None)
                redraw()

        actions = tk.Frame(container, bg=ui.surface)
        actions.pack(fill=tk.X, pady=(ui.space_md, 0))
        for label, command in (
            (tr("Adicionar"), add_entry),
            (tr("Editar"), edit_selected),
            (tr("Remover"), remove_entry),
        ):
            ui_theme.button(actions, label, command, resolved=ui).pack(side=tk.LEFT, padx=(0, ui.space_sm))

        def save_and_close():
            checked = validate_replacements(replacements)
            if checked != replacements:
                messagebox.showerror(
                    tr("Correções inválidas"),
                    tr("Revise os termos informados."),
                    parent=dialog,
                )
                return
            result = self.voice.save_replacements(checked, baseline)
            if result != "saved":
                message = (tr("As correções mudaram desde que você abriu o editor. Reabra o editor antes de salvar.")
                           if result == "conflict" else tr("Não foi possível salvar as correções da transcrição."))
                messagebox.showerror(
                    tr("Falha ao salvar"),
                    message,
                    parent=dialog,
                )
                return
            dialog.destroy()

        ui_theme.button(actions, tr("Salvar"), save_and_close, "primary",
                        resolved=ui).pack(side=tk.RIGHT)
        ui_theme.button(actions, tr("Cancelar"), dialog.destroy,
                        resolved=ui).pack(side=tk.RIGHT, padx=(0, ui.space_sm))
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        redraw()
        center_on_screen(dialog)
        dialog.lift()
        dialog.focus_force()
        return dialog


    def _show_voice_commands(self, owner):
        """Edit a private draft on the shared Tk root; persist it off the GUI thread."""
        from voice_commands import CommandConflictError, validate_command

        ui = ui_theme.theme()
        dialog = tk.Toplevel(owner)
        ui_theme.prepare_dialog(dialog, owner, resolved=ui, set_icon=self._set_window_icon)
        dialog.title(tr("Comandos por voz"))
        dialog.transient(owner)
        dialog.geometry("680x570")
        dialog.minsize(560, 510)
        container = tk.Frame(dialog, bg=ui.surface, padx=ui.space_lg, pady=ui.space_lg)
        container.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            container, text=tr("Associe uma frase falada ao texto que deseja inserir. O comando deve corresponder à frase inteira."),
            bg=ui.surface, fg=ui.text_muted, font=ui.font(), wraplength=620, justify="left",
        ).pack(fill=tk.X, anchor="w", pady=(0, ui.space_md))
        baseline = dict(self.snippets)
        commands = dict(baseline)
        original = None
        saving = False
        tree_frame = tk.Frame(container, bg=ui.surface)
        tree_frame.pack(fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(tree_frame, columns=("phrase", "text"), show="headings", height=4,
                            selectmode="browse", style="Manager.Treeview")
        tree.heading("phrase", text=tr("Frase falada"))
        tree.heading("text", text=tr("Texto a inserir"))
        tree.column("phrase", width=190, minwidth=120)
        tree.column("text", width=360, minwidth=180)
        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        empty_label = tk.Label(container, bg=ui.surface, fg=ui.text_muted, font=ui.font(9))
        empty_label.pack(anchor="w", pady=(ui.space_xs, ui.space_sm))
        tk.Label(container, text=tr("Frase falada"), bg=ui.surface, fg=ui.text,
                 font=ui.font()).pack(anchor="w")
        phrase = tk.Entry(container, font=ui.body(), **ui.entry_colors(), **ui.entry_chrome())
        ui_theme.focus_ring(phrase, ui, shrink=("bd",))
        phrase.pack(fill=tk.X, pady=(ui.space_xs, ui.space_sm))
        tk.Label(container, text=tr("Texto a inserir"), bg=ui.surface, fg=ui.text,
                 font=ui.font()).pack(anchor="w")
        text = tk.Text(container, height=5, wrap=tk.WORD, font=ui.font(),
                       **ui.text_colors(), **ui.entry_chrome())
        ui_theme.focus_ring(text, ui, shrink=("bd",))
        text.pack(fill=tk.BOTH, expand=True, pady=(ui.space_xs, ui.space_sm))

        def redraw():
            tree.delete(*tree.get_children())
            for key, value in commands.items():
                tree.insert("", tk.END, iid=key, values=(key, " ".join(value.split())[:100]))
            empty_label.configure(text=tr("Nenhum comando. Adicione uma frase e o texto abaixo.")
                                  if not commands else (tr("1 comando") if len(commands) == 1
                                                        else tr("{count} comandos", count=len(commands))))

        def clear_form():
            nonlocal original
            original = None
            tree.selection_remove(*tree.selection())
            phrase.delete(0, tk.END)
            text.delete("1.0", tk.END)
            phrase.focus_set()

        def selected(_event=None):
            nonlocal original
            selection = tree.selection()
            if saving or not selection or selection[0] not in commands:
                return
            original = selection[0]
            phrase.delete(0, tk.END)
            phrase.insert(0, original)
            text.delete("1.0", tk.END)
            text.insert("1.0", commands[original])

        def apply_command():
            nonlocal original
            try:
                key, value = validate_command(phrase.get(), text.get("1.0", "end-1c"),
                                              commands, original)
            except ValueError as exc:
                messagebox.showerror(tr("Comando inválido"), str(exc), parent=dialog)
                return False
            if original is not None:
                commands.pop(original)
            commands[key] = value
            original = key
            redraw()
            tree.selection_set(key)
            selected()
            return True

        def remove_command():
            if original is None or not messagebox.askyesno(
                tr("Remover comando"), tr("Remover o comando selecionado?"), parent=dialog,
            ):
                return
            commands.pop(original)
            clear_form()
            redraw()

        actions = tk.Frame(container, bg=ui.surface)
        actions.pack(fill=tk.X, pady=(0, ui.space_md))
        controls = [phrase, text]
        for label, callback in ((tr("Novo comando"), clear_form),
                                (tr("Aplicar comando"), apply_command),
                                (tr("Remover"), remove_command)):
            button = ui_theme.button(actions, label, callback, resolved=ui)
            button.pack(side=tk.LEFT, padx=(0, ui.space_sm))
            controls.append(button)

        def finish(error):
            nonlocal saving
            saving = False
            if not dialog.winfo_exists():
                return
            if error is None:
                dialog.destroy()
                self._refresh_manager_voice_tab()
                return
            for control in controls:
                control.configure(state=tk.NORMAL)
            messagebox.showerror(tr("Falha ao salvar"), error, parent=dialog)

        def save():
            nonlocal saving
            if saving:
                return
            current_phrase = phrase.get()
            current_text = text.get("1.0", "end-1c")
            edited = (current_phrase != original or current_text != commands.get(original))
            has_input = bool(current_phrase.strip() or current_text)
            if edited and (original is not None or has_input) and not apply_command():
                return
            saving = True
            for control in controls:
                control.configure(state=tk.DISABLED)
            snapshot = dict(commands)

            def persist():
                error = None
                try:
                    self._save_commands(snapshot, baseline)
                except CommandConflictError as exc:
                    error = str(exc)
                except (OSError, ValueError):
                    error = tr("Não foi possível salvar os comandos. A biblioteca anterior foi preservada; revise o arquivo e tente novamente.")
                self.gui.submit(lambda _root: finish(error))

            try:
                self.task_runner.start(persist, name="commands-save")
            except RuntimeError:
                finish(tr("Não foi possível salvar os comandos. A biblioteca anterior foi preservada; revise o arquivo e tente novamente."))

        def close():
            if not saving:
                dialog.destroy()

        footer = tk.Frame(container, bg=ui.surface)
        footer.pack(fill=tk.X)
        for label, callback, accent in ((tr("Salvar comandos"), save, True),
                                         (tr("Cancelar"), close, False)):
            button = ui_theme.button(footer, label, callback, "primary" if accent else "neutral",
                                     resolved=ui)
            button.pack(side=tk.RIGHT, padx=(ui.space_sm, 0))
            controls.append(button)
        tree.bind("<<TreeviewSelect>>", selected)
        dialog.bind("<Escape>", lambda _event: close())
        dialog.protocol("WM_DELETE_WINDOW", close)
        redraw()
        center_on_screen(dialog)
        dialog.lift()
        phrase.focus_set()
        return dialog


    def _build_voice_settings_controls(self, parent, owner, models_parent=None, actions_parent=None):
        """Build Ditado controls and, when supplied, the Configurações model inventory."""
        from meeting_gui import hotkey_display
        from voice_catalog import (
            available_languages,
            default_language_for_profile,
            format_size,
            selectable_catalog,
            third_party_notices,
        )
        from voice_hotkey import parse_chord
        from voice_settings import ACTIVATION_HOLD, ACTIVATION_MODES, ACTIVATION_SMART, ACTIVATION_TOGGLE
        import voice_models

        ui = ui_theme.theme()
        wrap = 640
        visible = selectable_catalog()
        selected = tk.StringVar(master=owner, value=self.voice.settings.profile)
        language = tk.StringVar(master=owner, value=self.voice.settings.language)
        hotkey = tk.StringVar(master=owner, value=self.voice.settings.hotkey)
        command_hotkey = tk.StringVar(
            master=owner, value=self.voice.settings.command_hotkey
        )
        activation_mode = tk.StringVar(master=owner, value=ACTIVATION_SMART)
        form = {"baseline": None, "syncing": False, "saving": False}
        self._manager_voice_tk_vars = [
            selected,
            language,
            hotkey,
            command_hotkey,
            activation_mode,
        ]
        profile_labels = []
        download_buttons = []
        inventory_state = [None]
        installed_profiles = {}

        # The Configurações page owns the long download inventory. The fallback keeps direct
        # callers and older embedded views functional while the manager view is
        # being upgraded to expose ``transcription_models_parent``.
        model_parent = models_parent if models_parent is not None else parent
        models_card = tk.Frame(
            model_parent,
            padx=ui.space_lg,
            pady=ui.space_md,
            **ui.card_options(),
        )
        models_card.pack(fill=tk.X, pady=(0, ui.space_md))
        tk.Label(
            models_card,
            text=tr("Modelos de transcrição"),
            font=ui.font(11, "bold"),
            bg=ui.card,
            fg=ui.text_strong,
        ).pack(anchor="w")
        tk.Label(
            models_card,
            text=tr("O ditado prepara o modelo automaticamente. O áudio fica neste computador."),
            font=ui.font(9),
            bg=ui.card,
            fg=ui.text_muted,
            wraplength=wrap,
            justify="left",
        ).pack(anchor="w", pady=(ui.space_xs, ui.space_sm))

        def profile_label(entry):
            installed = voice_models.model_is_installed(entry, self.voice.cache_dir)
            return tr("Baixado") if installed else tr("Não baixado")

        def refresh_profile_labels():
            snapshot = self.voice.status_snapshot()
            if not isinstance(snapshot, dict):
                snapshot = {}
            inventory_key = (snapshot.get("download_active"), snapshot.get("state"),
                             snapshot.get("download_profile"))
            inventory_changed = inventory_state[0] != inventory_key
            inventory_state[0] = inventory_key
            for button, entry in profile_labels:
                try:
                    if not button.winfo_exists():
                        continue
                except tk.TclError:
                    continue
                downloading = voice_profile_downloading(snapshot, entry["profile"], self.voice.settings.profile)
                if downloading:
                    total = snapshot.get("download_total")
                    button.configure(text=tr("Baixando {percent}%", percent=min(100, int(
                        100 * snapshot.get("download_done", 0) / total))) if total else tr("Baixando…"), fg=ui.info)
                elif inventory_changed:
                    button.configure(text=profile_label(entry), fg=ui.text_muted)
            for button, entry in download_buttons:
                try:
                    if not button.winfo_exists():
                        continue
                except tk.TclError:
                    continue
                if inventory_changed or entry["profile"] not in installed_profiles:
                    installed_profiles[entry["profile"]] = voice_models.model_is_installed(
                        entry, self.voice.cache_dir)
                installed = installed_profiles[entry["profile"]]
                downloading = voice_profile_downloading(snapshot, entry["profile"],
                                                        self.voice.settings.profile)
                if snapshot.get("download_active") and snapshot.get("download_profile") == entry["profile"]:
                    button.configure(text=tr("Cancelar"), state=tk.NORMAL)
                elif installed:
                    button.configure(text=tr("Baixado"), state=tk.DISABLED)
                elif downloading:
                    button.configure(text=tr("Aguarde"), state=tk.DISABLED)
                else:
                    button.configure(text=tr("Baixar"), state=tk.NORMAL)

        table = ui_theme.model_table(models_card, ui)
        for index, entry in enumerate(visible, 1):
            label, row = ui_theme.model_table_row(table, index,
                (entry["upstream_model"], tr(entry["purpose"]), format_size(entry["size_bytes"]), entry["license_id"]), ui)
            download_button = ui_theme.button(
                row, tr("Baixar"), lambda item=entry: self.voice.cancel_profile_download(item["profile"])
                if self.voice.model_download_in_progress(item["profile"]) else download_model(item),
                width=0, resolved=ui,
            )
            download_button.pack(side=tk.RIGHT, padx=(8, 0))
            download_buttons.append((download_button, entry))
            label.configure(text=profile_label(entry))
            profile_labels.append((label, entry))

        def update_language_options(*_args):
            profile = selected.get()
            allowed = available_languages(profile)
            if language.get() not in allowed:
                language.set(default_language_for_profile(profile, language.get()))
            language_combo.configure(
                values=[language_display_labels[lang] for lang in allowed]
            )
            language_display.set(language_display_labels.get(language.get(), language.get()))

        selected.trace_add("write", update_language_options)

        # The compact controls are deliberately kept in Ditado. Internal
        # values remain profile/language IDs so persistence and runtime code do
        # not depend on the localized labels shown to users.
        from meeting_gui import PROFILE_LABELS

        profile_display_labels = {
            entry["profile"]: tr(PROFILE_LABELS[entry["profile"]]) for entry in visible
        }
        profile_display_to_id = {
            label: profile for profile, label in profile_display_labels.items()
        }
        language_display_labels = {
            "auto": tr("Automático"),
            "pt-BR": tr("Português (Brasil)"),
            "en-US": tr("Inglês (Estados Unidos)"),
        }
        language_display_to_id = {
            label: lang for lang, label in language_display_labels.items()
        }
        model_display = tk.StringVar(master=owner)
        language_display = tk.StringVar(master=owner)
        selector_frame = tk.Frame(
            parent,
            padx=ui.space_lg,
            pady=ui.space_md,
            **ui.card_options(),
        )
        selector_frame.pack(fill=tk.X, pady=(0, ui.space_md))
        selector_frame.grid_columnconfigure(1, weight=1)
        tk.Label(
            selector_frame,
            text=tr("Modelo e idioma"),
            bg=ui.card,
            fg=ui.text_strong,
            font=ui.font(11, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, ui.space_sm))
        tk.Label(
            selector_frame,
            text=tr("Modelo de transcrição"),
            bg=ui.card,
            fg=ui.text,
            font=ui.font(9),
        ).grid(row=1, column=0, sticky="w", padx=(0, 12), pady=4)
        model_combo = ttk.Combobox(
            selector_frame,
            state="readonly",
            textvariable=model_display,
            values=list(profile_display_labels.values()),
            width=34,
        )
        model_combo.grid(row=1, column=1, sticky="ew", pady=4)
        tk.Label(
            selector_frame,
            text=tr("Idioma"),
            bg=ui.card,
            fg=ui.text,
            font=ui.font(9),
        ).grid(row=2, column=0, sticky="w", padx=(0, 12), pady=4)
        language_combo = ttk.Combobox(
            selector_frame,
            state="readonly",
            textvariable=language_display,
            values=list(language_display_labels.values()),
            width=34,
        )
        language_combo.grid(row=2, column=1, sticky="ew", pady=4)

        def on_model_selected(_event=None):
            profile = profile_display_to_id.get(model_display.get())
            if profile is not None:
                selected.set(profile)

        def on_language_selected(_event=None):
            lang = language_display_to_id.get(language_display.get())
            if lang is not None:
                language.set(lang)

        model_combo.bind("<<ComboboxSelected>>", on_model_selected)
        language_combo.bind("<<ComboboxSelected>>", on_language_selected)

        shortcut_frame = tk.Frame(
            parent,
            padx=ui.space_lg,
            pady=ui.space_md,
            **ui.card_options(),
        )
        shortcut_frame.pack(fill=tk.X, pady=(0, ui.space_md))
        shortcut_frame.grid_columnconfigure(1, weight=1)
        tk.Label(
            shortcut_frame,
            text=tr("Atalhos"),
            bg=ui.card,
            fg=ui.text_strong,
            font=ui.font(11, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, ui.space_sm))
        tk.Label(
            shortcut_frame,
            text=tr("Ditado:"),
            bg=ui.card,
            fg=ui.text,
            font=ui.font(9),
        ).grid(row=1, column=0, sticky="w", padx=(0, 12), pady=4)
        dictation_entry = ui_theme.focus_ring(tk.Entry(
            shortcut_frame,
            textvariable=tk.StringVar(master=owner),
            font=ui.body(),
            width=28,
            **ui.entry_colors(),
            **ui.entry_chrome(),
        ), ui, shrink=("bd",))
        dictation_entry.grid(row=1, column=1, sticky="ew", pady=4)
        tk.Label(
            shortcut_frame,
            text=tr("Comando por voz:"),
            bg=ui.card,
            fg=ui.text,
            font=ui.font(9),
        ).grid(row=2, column=0, sticky="w", padx=(0, 12), pady=4)
        command_entry = ui_theme.focus_ring(tk.Entry(
            shortcut_frame,
            textvariable=tk.StringVar(master=owner),
            font=ui.body(),
            width=28,
            **ui.entry_colors(),
            **ui.entry_chrome(),
        ), ui, shrink=("bd",))
        command_entry.grid(row=2, column=1, sticky="ew", pady=4)
        tk.Label(
            shortcut_frame,
            text=tr("Selecione o campo e pressione o atalho. Para o Ctrl direito sozinho, pressione e solte. Tab avança e Esc sai do campo."),
            bg=ui.card,
            fg=ui.text_muted,
            font=ui.font(8),
            wraplength=wrap,
            justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        tk.Label(shortcut_frame, text=tr("Modo de gravação:"), bg=ui.card, fg=ui.text,
                 font=ui.font(9)).grid(row=4, column=0, sticky="w", padx=(0, 12), pady=(8, 0))
        mode_choices = tk.Frame(shortcut_frame, bg=ui.card)
        mode_choices.grid(row=4, column=1, sticky="w", pady=(8, 0))
        for label, value in ((tr("Inteligente"), ACTIVATION_SMART),
                             (tr("Segure para falar"), ACTIVATION_HOLD),
                             (tr("Iniciar / Parar (mãos livres)"), ACTIVATION_TOGGLE)):
            tk.Radiobutton(mode_choices, text=label, variable=activation_mode, value=value,
                           font=ui.font(9), **ui.checkbutton_colors(ui.card)).pack(side=tk.LEFT)
        mode_help = {
            ACTIVATION_HOLD: tr("Segure o atalho para falar e solte para concluir. Esc cancela."),
            ACTIVATION_TOGGLE: tr("Pressione o mesmo atalho para iniciar e parar. Esc cancela."),
            ACTIVATION_SMART: tr("Toque rápido para iniciar ou parar. Segure para falar e solte para concluir. Esc cancela."),
        }
        mode_description = tk.Label(
            shortcut_frame,
            text=mode_help[ACTIVATION_SMART],
            bg=ui.card, fg=ui.text_muted, font=ui.font(8), wraplength=wrap, justify="left",
        )
        mode_description.grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))
        activation_mode.trace_add("write", lambda *_args: mode_description.configure(
            text=mode_help.get(activation_mode.get(), mode_help[ACTIVATION_SMART])))
        shortcut_error = tk.Label(shortcut_frame, bg=ui.card, fg=ui.danger,
                                  font=ui.caption(), wraplength=wrap, justify="left")
        shortcut_error.grid(row=6, column=0, columnspan=2, sticky="w")
        editing_voice = self.voice

        def validate_shortcuts(_event=None):
            try:
                dictation = parse_chord(hotkey.get())
                command = parse_chord(command_hotkey.get())
                candidate = dict(self.settings, voice_hotkey=dictation.spec,
                                 voice_command_hotkey=command.spec)
                if dictation == command:
                    raise ValueError("duplicate hotkeys")
                validate_hotkey_conflicts(candidate)
            except ValueError:
                shortcut_error.configure(text=tr("Use atalhos diferentes, com Ctrl direito ou uma combinação de modificador e tecla, sem conflito com a gravação."), fg=ui.danger)
                return False
            shortcut_error.configure(text="", fg=ui.text_muted)
            return True

        def bind_capture(widget, variable):
            editing = {"token": None, "ready": False, "right_ctrl_only": False}
            pressed = set()
            modifier_masks = ((0x4, "ctrl"), (0x8, "alt"), (0x20000, "alt"), (0x1, "shift"),
                              (0x40, "cmd" if sys.platform == "darwin" else "win"))

            def end_edit(_event=None):
                token = editing["token"]
                editing["token"], editing["ready"] = None, False
                pressed.clear()
                editing["right_ctrl_only"] = False
                if token is not None:
                    token.clear()
                    editing_voice.end_hotkey_edit(token)
                if shortcut_error.winfo_exists():
                    validate_shortcuts()

            def begin_edit(_event=None):
                token = threading.Event()
                token.set()
                editing["token"] = token
                editing["ready"] = editing_voice.begin_hotkey_edit(token) is True
                shortcut_error.configure(text=tr("Atalhos globais pausados. Pressione a combinação ou solte o Ctrl direito sozinho.") if editing["ready"] else
                                         tr("Aguarde o ditado terminar antes de capturar um atalho."),
                                         fg=ui.info if editing["ready"] else ui.warning)

            def display(*_args):
                widget.setvar(widget.cget("textvariable"), hotkey_display(variable.get(), " + "))

            def physical_key(event):
                # Tk can report the same keycode for left and right Control on Windows.
                key = event.keysym.lower()
                return key if key.startswith("control") else event.keycode

            def capture(event):
                key = event.keysym.lower()
                if key != "control_r":
                    editing["right_ctrl_only"] = False
                if key in {"tab", "iso_left_tab"}:
                    return None
                if key == "escape":
                    widget.tk_focusNext().focus_set()
                    return "break"
                identity = physical_key(event)
                modifiers = [name for mask, name in modifier_masks if event.state & mask]
                if key == "control_r":
                    if identity not in pressed:
                        editing["right_ctrl_only"] = editing["ready"] and not pressed and not modifiers
                    pressed.add(identity)
                    return "break"
                pressed.add(identity)
                if not editing["ready"]:
                    return "break"
                if key.startswith(("control", "alt", "shift", "meta", "super", "win")):
                    return "break"
                key = {"return": "enter", "kp_enter": "enter"}.get(key, key)
                try:
                    variable.set(parse_chord("+".join(dict.fromkeys([*modifiers, key]))).spec)
                except ValueError:
                    shortcut_error.configure(text=tr("Pressione e solte o Ctrl direito ou use uma combinação de modificador e tecla."), fg=ui.danger)
                return "break"

            def release(event):
                identity = physical_key(event)
                pressed.discard(identity)
                if editing["ready"] and editing["right_ctrl_only"] and identity == "control_r":
                    variable.set("ctrl_r")
                editing["right_ctrl_only"] = False

            variable.trace_add("write", display)
            widget.bind("<KeyPress>", capture)
            widget.bind("<KeyRelease>", release)
            widget.bind("<FocusIn>", begin_edit, add="+")
            widget.bind("<FocusOut>", end_edit, add="+")
            widget.bind("<Destroy>", end_edit, add="+")
            display()

        bind_capture(dictation_entry, hotkey)
        bind_capture(command_entry, command_hotkey)

        commands_card = tk.Frame(parent, padx=ui.space_lg, pady=ui.space_md, **ui.card_options())
        commands_card.pack(fill=tk.X, pady=(0, ui.space_md))
        tk.Label(commands_card, text=tr("Comandos por voz"), bg=ui.card, fg=ui.text_strong,
                 font=ui.font(11, "bold")).pack(side=tk.LEFT)
        commands_count = tk.Label(commands_card, bg=ui.card, fg=ui.text_muted, font=ui.font(9))
        commands_count.pack(side=tk.LEFT, padx=ui.space_sm)
        ui_theme.button(commands_card, tr("Configurar comandos…"),
                        lambda: self._show_voice_commands(owner), resolved=ui).pack(side=tk.RIGHT)

        def form_values():
            return tuple(variable.get() for variable in self._manager_voice_tk_vars)

        def update_dirty(*_args):
            if form["syncing"]:
                return
            dirty = form_values() != form["baseline"]
            save_button.configure(state=tk.DISABLED if form["saving"] or not dirty else tk.NORMAL)
            discard_button.configure(state=tk.NORMAL if dirty and not form["saving"] else tk.DISABLED)
            save_status.configure(text=tr("Salvando…") if form["saving"] else
                                  tr("Alterações não salvas") if dirty else ui_theme.saved_receipt(form),
                                  fg=ui.text_muted)

        def refresh_form(force=False):
            refresh_profile_labels()
            voice = self.voice
            if voice is None:
                return
            commands_count.configure(text=tr("1 comando") if len(self.snippets) == 1
                                     else tr("{count} comandos", count=len(self.snippets)))
            if not force and (form["saving"] or form["baseline"] is not None
                              and form_values() != form["baseline"]):
                return
            form["syncing"] = True
            selected.set(voice.settings.profile)
            language.set(voice.settings.language)
            hotkey.set(voice.settings.hotkey)
            command_hotkey.set(voice.settings.command_hotkey)
            configured_mode = getattr(voice.settings, "activation_mode", ACTIVATION_SMART)
            activation_mode.set(configured_mode if configured_mode in ACTIVATION_MODES else ACTIVATION_SMART)
            update_language_options()
            model_display.set(
                profile_display_labels.get(selected.get(), selected.get())
            )
            language_display.set(
                language_display_labels.get(language.get(), language.get())
            )
            form["baseline"] = form_values()
            form["syncing"] = False
            validate_shortcuts()
            update_dirty()

        def apply_voice_settings():
            if form["saving"]:
                return
            pending_leave, form_api["after_save"] = form_api.get("after_save"), None
            if not validate_shortcuts():
                return
            profile = selected.get()
            try:
                dictation_chord = parse_chord(hotkey.get())
            except ValueError:
                messagebox.showerror(
                    tr("Atalho inválido"),
                    tr("Para o atalho de ditado, use o Ctrl direito ou uma combinação de modificador e tecla.\n\n"
                       "Exemplo: ctrl+alt+space"),
                    parent=owner,
                )
                return
            try:
                command_chord = parse_chord(command_hotkey.get())
            except ValueError:
                messagebox.showerror(
                    tr("Atalho inválido"),
                    tr("Para o atalho de comando, use o Ctrl direito ou uma combinação de modificador e tecla.\n\n"
                       "Exemplo: ctrl+alt+shift+space"),
                    parent=owner,
                )
                return
            if command_chord == dictation_chord:
                messagebox.showerror(
                    tr("Atalhos em conflito"),
                    tr("Escolha atalhos diferentes para ditado e comando por voz."),
                    parent=owner,
                )
                return
            entry = next(
                (item for item in visible if item["profile"] == profile),
                None,
            )
            if (self.voice.is_enabled() and profile != self.voice.settings.profile
                    and entry is not None and not voice_models.model_is_installed(entry, self.voice.cache_dir)):
                warning = tr(
                    "Isso vai baixar {size} "
                    "({license}).\n\n{attribution}",
                    size=format_size(entry["size_bytes"]),
                    license=entry["license_id"], attribution=entry["attribution"],
                )
                if not messagebox.askokcancel(
                    tr("Baixar modelo de voz"), warning, parent=owner
                ):
                    return
            candidate = dict(self.settings, voice_hotkey=dictation_chord.spec,
                             voice_command_hotkey=command_chord.spec)
            try:
                validate_hotkey_conflicts(candidate)
            except ValueError as exc:
                messagebox.showerror(tr("Atalhos em conflito"), str(exc), parent=owner)
                return
            options = dict(profile=profile, language=language.get(),
                           hotkey=dictation_chord.spec, command_hotkey=command_chord.spec,
                           activation_mode=activation_mode.get())
            saved_values = form_values()
            voice = self.voice
            form["saving"] = True
            form_api["after_save"] = pending_leave
            update_dirty()

            def apply():
                succeeded = False
                try:
                    if self.voice is not voice or self._quitting.is_set():
                        return
                    if voice.apply_options(**options) is not True:
                        return
                    self.refresh_tray_menu()
                    succeeded = True
                except Exception:
                    self.logger.warning("Could not apply dictation settings")
                finally:
                    def finished(_root):
                        if (self.voice is not voice or self._quitting.is_set()
                                or not buttons.winfo_exists()):
                            return
                        form["saving"] = False
                        if succeeded:
                            form["baseline"] = saved_values
                            form["saved_at"] = time.time()
                        update_dirty()
                        if not succeeded:
                            save_status.configure(text=tr("Não foi possível salvar. Tente novamente."), fg=ui.danger)
                        after, form_api["after_save"] = form_api.get("after_save"), None
                        if succeeded and after and not form_api["dirty"]():
                            after()
                        self._manager_forms_settled()
                    self.gui.submit(finished)

            try:
                self.task_runner.start(apply, name="voice-settings")
            except Exception:
                form["saving"] = False
                form_api["after_save"] = None
                update_dirty()
                save_status.configure(text=tr("Não foi possível salvar. Tente novamente."), fg=ui.danger)

        def download_model(entry):
            if voice_models.model_is_installed(entry, self.voice.cache_dir):
                refresh_profile_labels()
                return
            warning = tr(
                "Baixar {purpose} "
                "({size})?\n\n"
                "Licença: {license}\n{attribution}\n\n"
                "O arquivo fica no cache local de modelos. A entrada por voz "
                "não será ativada automaticamente.",
                purpose=tr(entry["purpose"]), size=format_size(entry["size_bytes"]),
                license=entry["license_id"], attribution=entry["attribution"],
            )
            if not messagebox.askokcancel(
                tr("Baixar modelo de voz"), warning, parent=owner
            ):
                return
            if not self.voice.download_profile(entry["profile"]):
                refresh_profile_labels()
                return
            refresh_profile_labels()

        def remove_model():
            if not messagebox.askokcancel(
                tr("Remover modelo"),
                tr("A entrada por voz será desligada e só o modelo deste perfil será apagado."),
                parent=owner,
            ):
                return
            voice = self.voice

            def remove():
                voice.delete_active_model()
                self.refresh_tray_menu()
                self.gui.submit(lambda _root: self._refresh_manager_voice_tab()
                                if self.voice is voice and buttons.winfo_exists() else None)
            self.task_runner.start(remove, name="voice-model-remove")

        def action_button(text, command, accent=False):
            # X11 lacks Win32's extra native button inset. Keep this new save
            # bar at Compact height without changing shared controls in WP8.
            options = {"pady": 6} if ui.system == "linux" else {}
            return ui_theme.button(buttons, text, command, "primary" if accent else "neutral",
                                   resolved=ui, **options)

        action_host = actions_parent if actions_parent is not None else parent
        buttons = tk.Frame(action_host, bg=ui.surface)
        buttons.pack(fill=tk.X, pady=(ui.space_sm, 0))
        save_button = action_button(tr("Salvar"), apply_voice_settings, accent=True)
        save_button.pack(side=tk.LEFT)
        discard_button = action_button(tr("Descartar"), lambda: refresh_form(force=True))
        discard_button.pack(side=tk.LEFT, padx=(ui.space_sm, 0))
        save_status = tk.Label(action_host, bg=ui.surface, fg=ui.text_muted, font=ui.caption())
        save_status.pack(anchor="w", pady=(ui.space_xs, 0))
        more_button = tk.Menubutton(
            buttons, text=tr("Mais opções ▾"), direction="below", font=ui.body(),
            **ui.button_colors(), **ui.button_chrome(),
        )
        ui_theme.disclosure(more_button, tr("Mais opções"), resolved=ui)
        ui_theme.focus_ring(more_button, ui)
        menu_colors = {}
        if ui.system != "darwin":
            menu_colors = {
                "bg": ui.card, "fg": ui.text,
                "activebackground": ui.select_bg,
                "activeforeground": ui.select_fg,
            }
        more_menu = tk.Menu(more_button, tearoff=False, **menu_colors)
        tool_actions = (
            (tr("Correções…"), lambda: self._show_voice_replacements(owner)),
            (tr("Recarregar comandos"), self.reload_commands),
            (tr("Licenças e atribuições…"),
             lambda: self._show_voice_third_party_notices(owner, third_party_notices())),
            (tr("Remover modelo"), remove_model),
        )
        for label, command in tool_actions:
            more_menu.add_command(label=label, command=command)
        more_button.configure(menu=more_menu)
        more_button.pack(side=tk.RIGHT)
        action_button(tr("Histórico de voz…"), lambda: self._open_voice_history(owner)).pack(
            side=tk.RIGHT, padx=(0, ui.space_sm),
        )

        for variable in self._manager_voice_tk_vars:
            variable.trace_add("write", update_dirty)
        def restore(values):
            form["syncing"] = True
            for variable, value in zip(self._manager_voice_tk_vars, values["values"]):
                variable.set(value)
            form["baseline"] = values["baseline"]
            form["syncing"] = False
            update_language_options()
            model_display.set(profile_display_labels.get(selected.get(), selected.get()))
            validate_shortcuts()
            update_dirty()
        form_api = self._manager_voice_form = {
            "capture": lambda: {"values": form_values(), "baseline": form["baseline"]},
            "saving": lambda: form["saving"], "dirty": lambda: form_values() != form["baseline"],
            "save": apply_voice_settings, "discard": lambda: refresh_form(force=True), "after_save": None,
        }
        refresh_form()
        previous = getattr(self, "_manager_voice_restore", None)
        if previous is not None:
            restore(previous)
            self._manager_voice_restore = None
        return refresh_form


    def _create_voice_tab(self, parent, root, models_parent=None, settings_parent=None, on_settings=None):
        """Build manager voice controls backed by the existing tray actions."""
        ui = ui_theme.theme()
        main = tk.Frame(parent, bg=ui.surface, padx=ui.space_lg, pady=ui.space_lg)
        main.pack(fill=tk.BOTH, expand=True)
        footer = tk.Frame(main, bg=ui.surface)
        footer.pack(side=tk.BOTTOM, fill=tk.X, pady=(ui.space_sm, 0))

        enabled = bool(self.voice is not None and self.voice.is_enabled())
        status_text, status_tone = voice_status_presentation(self.voice)

        def refresh():
            voice = self.voice
            if voice is None:
                return
            try:
                if not checkbox.winfo_exists() or not status_label.winfo_exists():
                    return
            except tk.TclError:
                return
            if voice.is_enabled():
                checkbox.select()
            else:
                checkbox.deselect()
            text, tone = voice_status_presentation(voice)
            status_label.configure(text=text, fg=getattr(ui, tone))
            refresh_shortcut_action()
            refresh_form()

        def on_toggle():
            was_enabled = bool(self.voice is not None and self.voice.is_enabled())
            self.toggle_voice()
            # Disable is asynchronous; controller callbacks own that state.
            # A cancelled enable still needs an immediate checkbox reset.
            if not was_enabled:
                refresh()

        # The page title carries the on/off switch, as a Windows settings page
        # does; the controller's written readiness follows on its own line.
        header = ui_theme.PageHeader(main, ui, tr("Ditado"))
        header.pack(fill=tk.X)
        checkbox = ui_theme.toggle_switch(header.actions, ui, tr("Ativar entrada por voz"),
                                          on_toggle, bg=ui.surface)
        checkbox.pack(side=tk.RIGHT)
        if enabled:
            checkbox.select()
        else:
            checkbox.deselect()

        status_label = tk.Label(
            main,
            text=status_text,
            font=ui.font(9),
            bg=ui.surface,
            fg=getattr(ui, status_tone),
            wraplength=640,
            justify="left",
            anchor="w",
        )
        status_label.pack(fill=tk.X, pady=(ui.space_xs, ui.space_lg))
        def recover_shortcut():
            problem = self.voice.status_snapshot().get("shortcut_problem")
            if problem in macos_permissions.PERMISSIONS:
                macos_permissions.open_settings_pane(problem)
            else:
                self._confirm_and_enable_voice()

        shortcut_action = ui_theme.button(main, tr("Tentar novamente"), recover_shortcut, "neutral", resolved=ui)

        def refresh_shortcut_action():
            problem = self.voice.status_snapshot().get("shortcut_problem")
            if problem:
                shortcut_action.configure(text=tr("Abrir Ajustes do Sistema") if problem in macos_permissions.PERMISSIONS
                                          else tr("Tentar novamente"))
                shortcut_action.pack(after=status_label, anchor="w", pady=(0, ui.space_md))
            else:
                shortcut_action.pack_forget()

        refresh_shortcut_action()
        if on_settings is not None:
            ui_theme.button(main, tr("Configuração do ditado"), on_settings, "neutral",
                            resolved=ui).pack(anchor="w", pady=(0, ui.space_md))

        # Keep recent dictations in the landing page's scroll region.
        config_host = tk.Frame(main, bg=ui.surface)
        config_host.pack(fill=tk.BOTH, expand=True)
        config_canvas = tk.Canvas(config_host, bg=ui.surface, bd=0, highlightthickness=0,
                                  takefocus=False, height=180)
        config_slot, _config_scroll, config_set = ui_theme.scroll_slot(
            config_host, ui, config_canvas.yview, bg=ui.surface)
        config_canvas.configure(yscrollcommand=config_set)
        config_slot.pack(side=tk.RIGHT, fill=tk.Y, padx=(ui.space_sm, 0))
        config_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        config = tk.Frame(config_canvas, bg=ui.surface)
        config_item = config_canvas.create_window((0, 0), window=config, anchor="nw")
        config.bind("<Configure>", lambda _event: config_canvas.configure(
            scrollregion=config_canvas.bbox("all")))
        config_canvas.bind("<Configure>", lambda event: config_canvas.itemconfigure(
            config_item, width=event.width))

        recent = tk.Frame(config, bg=ui.surface)
        recent.pack(fill=tk.X, pady=(0, ui.space_lg))
        self._build_voice_history_rows(recent, root, limit=5, height=5)
        form_parent = settings_parent if settings_parent is not None else config
        tk.Label(form_parent, text=tr("Configuração do ditado"), bg=ui.surface,
                 fg=ui.text_strong, font=ui.heading()).pack(anchor="w", pady=(0, ui.space_sm))

        refresh_form = self._build_voice_settings_controls(
            form_parent,
            root,
            models_parent=models_parent,
            actions_parent=footer if settings_parent is None else settings_parent,
        )
        for widget in (config_canvas, config, *self._voice_descendants(config)):
            self._bind_mousewheel(widget, config_canvas)
            widget.bind("<FocusIn>", lambda event: self._reveal_voice_field(
                event.widget, config, config_canvas), add="+")
        self._manager_voice_refresher = refresh
        refresh()


    @staticmethod
    def _voice_descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from Snipvoice._voice_descendants(child)

    @staticmethod
    def _reveal_voice_field(widget, content, canvas):
        content.update_idletasks()
        total = max(1, content.winfo_height())
        top = widget.winfo_rooty() - content.winfo_rooty()
        visible_top = canvas.canvasy(0)
        if top < visible_top:
            canvas.yview_moveto(max(0, top / total))
        elif top + widget.winfo_height() > visible_top + canvas.winfo_height():
            canvas.yview_moveto(max(0, (top + widget.winfo_height() - canvas.winfo_height()) / total))

    def _build_voice_history_rows(self, parent, owner, *, limit, height):
        """Bound history projection; all reads and retry checks run off Tk."""
        from meeting_text import format_local_timestamp
        ui = ui_theme.theme()
        tk.Label(parent, text=tr("Últimos ditados") if limit == 5 else tr("Gravações recuperáveis"),
                 font=ui.body_strong(), bg=ui.surface, fg=ui.text).pack(anchor="w")
        state_line = tk.Label(parent, text=tr("Carregando histórico…"), bg=ui.surface,
                              fg=ui.text_muted, font=ui.caption(), anchor="w", width=1,
                              wraplength=640, justify="left")
        state_line.pack(fill=tk.X, pady=(ui.space_xs, 0))
        state_line.bind("<Configure>", lambda event: state_line.configure(wraplength=max(120, event.width)))
        actions = tk.Frame(parent, bg=ui.surface)
        actions.pack(side=tk.BOTTOM, fill=tk.X, pady=(ui.space_xs, 0))
        frame = tk.Frame(parent, bg=ui.card)
        frame.pack(fill=tk.BOTH, expand=True, pady=(ui.space_xs, 0))
        columns = (("time", "status", "transcript") if limit == 5 else
                   ("time", "status", "provider", "transcript"))
        tree = ttk.Treeview(frame, columns=columns, show="headings", height=height,
                            selectmode="browse", style="Manager.Treeview")
        for column, label, width in (("time", tr("Data"), 145), ("status", tr("Estado"), 110),
                                     ("transcript", tr("Transcrição / erro"), 340)):
            tree.heading(column, text=label, anchor="w")
            tree.column(column, width=width, minwidth=80, stretch=column == "transcript")
        if limit != 5:
            tree.heading("provider", text=tr("Provedor"), anchor="w")
            tree.column("provider", width=85, minwidth=60, stretch=False)
        for tone in ("text", "text_muted", "info", "warning", "danger"):
            tree.tag_configure(tone, foreground=getattr(ui, tone))
        slot, _scrollbar, scroll_set = ui_theme.scroll_slot(frame, ui, tree.yview, bg=ui.card)
        tree.configure(yscrollcommand=scroll_set)
        slot.pack(side=tk.RIGHT, fill=tk.Y)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        state = {"pending": False, "again": False, "key": None, "rows": {}, "alive": True}
        voice = self.voice
        gui_ref = weakref.ref(self.gui)
        quitting = getattr(self, "_quitting", threading.Event())

        def selected():
            selection = tree.selection()
            return state["rows"].get(selection[0]) if selection else None

        def update_actions(_event=None):
            entry = selected()
            snapshot = voice.status_snapshot()
            ready = isinstance(snapshot, dict) and snapshot.get("retry_available") is True
            can_retry = bool(entry and entry.get("retryable") and ready)
            retry.configure(state=tk.NORMAL if can_retry else tk.DISABLED)
            if limit == 5:
                if can_retry:
                    retry.pack(side=tk.LEFT, before=copy)
                else:
                    retry.pack_forget()
            copy.configure(state=tk.NORMAL if entry and entry.get("transcript") else tk.DISABLED)

        def run_action(kind):
            entry = selected()
            if entry is None:
                return
            record_id = entry["id"]

            def work():
                try:
                    succeeded = (voice.retry_history(record_id) if kind == "retry"
                                 else voice.copy_history_transcript(record_id))
                except Exception:
                    succeeded = False
                _post_history_result(gui_ref, lease_ref, active, quitting, ("action", succeeded))
            self.task_runner.start(work, name="voice-history-action")

        retry = ui_theme.button(actions, tr("Tentar novamente"), lambda: run_action("retry"), resolved=ui)
        retry.pack(side=tk.LEFT)
        copy = ui_theme.button(actions, tr("Copiar transcrição"), lambda: run_action("copy"), resolved=ui)
        copy.pack(side=tk.LEFT, padx=(ui.space_sm, 0))
        ui_theme.button(actions, tr("Atualizar"), lambda: refresh(force=True), resolved=ui).pack(side=tk.RIGHT)
        tree.bind("<<TreeviewSelect>>", update_actions)

        def apply_result(result):
            if not state["alive"] or self.voice is not voice:
                return
            if result[0] == "action":
                refresh(force=True)
                if not result[1]:
                    state_line.configure(text=tr("A ação não foi concluída. Atualize o histórico e tente novamente."), fg=ui.danger)
                return
            rows, failed = result[1:]
            if not state["alive"] or self.voice is not voice:
                return
            state["pending"] = False
            selection = tree.selection()
            tree.delete(*tree.get_children())
            state["rows"] = {entry["id"]: entry for entry in rows[:limit]}
            attention = 0
            for entry in state["rows"].values():
                label, tone = voice_history_status(entry.get("status"))
                attention += entry.get("status") in {"failed", "interrupted", "pending"}
                preview = " ".join(str(entry.get("transcript") or entry.get("error") or "").split())[:80]
                values = (format_local_timestamp(entry.get("created_at")), label)
                if limit != 5:
                    values += (entry.get("provider", "—"),)
                tree.insert("", tk.END, iid=entry["id"], values=(*values, preview), tags=(tone,))
            if failed:
                state_line.configure(text=tr("Não foi possível ler o histórico. Use Atualizar para tentar novamente."), fg=ui.danger)
            elif not rows:
                state_line.configure(text=tr("Nenhuma gravação."), fg=ui.text_muted)
            elif attention:
                state_line.configure(text=voice_history_attention(attention), fg=ui.warning)
            else:
                state_line.configure(text=tr("Ditados recentes sem pendências."), fg=ui.text_muted)
            chosen = selection[0] if selection and selection[0] in state["rows"] else next(iter(state["rows"]), None)
            if chosen:
                tree.selection_set(chosen)
            update_actions()
            if state["again"]:
                state["again"] = False
                refresh(force=True)

        def refresh(*, force=False):
            if not state["alive"] or self.voice is not voice:
                return
            snapshot = voice.status_snapshot()
            if not isinstance(snapshot, dict):
                snapshot = {}
            key = (snapshot.get("state"), snapshot.get("retry_available"), snapshot.get("enabled"))
            update_actions()
            if not force and state["key"] == key:
                return
            if state["pending"]:
                state["again"] = True
                return
            state["key"] = key
            state["pending"] = True

            def read():
                rows, failed = [], False
                try:
                    rows = voice.history_rows(limit=limit)
                    if not isinstance(rows, list):
                        raise ValueError("history result must be a list")
                except Exception:
                    failed = True
                _post_history_result(gui_ref, lease_ref, active, quitting, ("rows", rows, failed))
            self.task_runner.start(read, name="voice-history-read")

        lease = _HistoryCallbackLease(apply_result)
        lease_ref, active = weakref.ref(lease), lease.active
        parent._voice_history_lease = lease
        callbacks = getattr(self, "_voice_history_refreshers", None)
        if callbacks is None:
            callbacks = self._voice_history_refreshers = []
        callbacks.append(refresh)

        def destroyed(event):
            if event.widget is parent:
                state["alive"] = False
                lease.close()
                parent._voice_history_lease = None
                if refresh in callbacks:
                    callbacks.remove(refresh)
        parent.bind("<Destroy>", destroyed, add="+")
        self._bind_mousewheel(tree, tree)
        refresh()
        return tree, refresh

    def _open_voice_history(self, root):
        """Show recoverable recordings without replaying them into stale targets."""
        ui = ui_theme.theme()
        history_window = tk.Toplevel(root)
        ui_theme.prepare_dialog(history_window, root, resolved=ui, set_icon=self._set_window_icon)
        history_window.title(tr("Histórico de voz"))
        history_window.geometry("760x400")
        history_window.minsize(620, 300)
        history_window.configure(bg=ui.surface)
        history_window.transient(root)
        outer = tk.Frame(history_window, bg=ui.surface, padx=ui.space_lg, pady=ui.space_lg)
        outer.pack(fill=tk.BOTH, expand=True)
        close_row = tk.Frame(outer, bg=ui.surface)
        close_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(ui.space_sm, 0))
        opener = root.focus_get()

        def close(_event=None):
            history_window.destroy()
            if opener is not None and opener.winfo_exists():
                opener.focus_set()
            return "break"

        ui_theme.button(close_row, tr("Fechar"), close, resolved=ui).pack(side=tk.RIGHT)
        rows = tk.Frame(outer, bg=ui.surface)
        rows.pack(fill=tk.BOTH, expand=True)
        self._build_voice_history_rows(rows, history_window, limit=200, height=7)
        history_window.bind("<Escape>", close)
        history_window.protocol("WM_DELETE_WINDOW", close)
        center_dialog(history_window, root)
        return history_window


    def _bind_mousewheel(self, widget, target=None):
        scroll_target = target or widget

        def on_mousewheel(event):
            if getattr(event, "delta", 0):
                steps = -1 if event.delta > 0 else 1
            elif getattr(event, "num", None) == 4:
                steps = -1
            elif getattr(event, "num", None) == 5:
                steps = 1
            else:
                return None
            scroll_target.yview_scroll(steps, "units")
            return "break"

        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(sequence, on_mousewheel, add="+")


    def refresh_tray_menu(self):
        """Re-render the tray menu so check states reflect a background change.

        Callers are worker threads (autostart/permission resolves). On macOS
        pystray's ``update_menu`` mutates AppKit (NSMenu/``setMenu_``) on the
        calling thread, and AppKit may only be touched from the main thread —
        so the update is routed through the GuiThread pump, which runs it on the
        main thread from inside the Tk loop. That is AppKit-from-Tk-pump, the
        opposite of the forbidden Tcl-from-Cocoa direction (issue #53), so it is
        safe. ``submit`` queues rather than running inline even if the caller is
        already the GUI thread, so this never deadlocks. Windows/Linux post an
        internal message and call it directly, unchanged.
        """
        if not self.icon:
            return
        if platform_support.tray_menu_updates_on_gui_thread():
            self.gui.submit(self._update_tray_menu)
            return
        self._update_tray_menu()


    def _update_tray_menu(self, _root=None):
        """Rebuild the tray menu. ``_root`` is the arg the GuiThread pump passes."""
        try:
            self.icon.update_menu()
        except Exception as e:
            self.logger.warning(f"Falha ao atualizar o menu da bandeja: {e}")


def _acquire_instance_lock(acquire, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while not acquire():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    return True


def relaunch():
    """Start a fresh instance that waits for this one to exit."""
    import subprocess

    command = platform_support.default_autostart_command() + [RELAUNCH_FLAG]
    if platform_support.IS_WINDOWS:
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(command, creationflags=flags, close_fds=True)
    else:
        subprocess.Popen(command, start_new_session=True, close_fds=True)


def main():
    arguments = sys.argv[1:]
    wait_seconds = RELAUNCH_LOCK_WAIT_SECONDS if RELAUNCH_FLAG in arguments else 0
    lock_path = None
    if platform_support.IS_WINDOWS:
        acquire = acquire_single_instance_mutex
    else:
        # The lock lives beside the location pointer so it never moves with the data.
        lock_path = os.path.join(app_paths.config_dir(), "snipvoice.lock")
        acquire = functools.partial(platform_support.acquire_lockfile, lock_path)
    if not _acquire_instance_lock(acquire, wait_seconds):
        return
    app = None
    try:
        notices = (
            data_relocation.complete_pending_relocation(),
            data_relocation.complete_pending_models_relocation(),
        )
        app = Snipvoice(startup_notices=notices)
        app.run(show_settings="--show-settings" in arguments)
    finally:
        if lock_path is not None:
            platform_support.release_lockfile(lock_path)
    if app is not None and app.relaunch_requested:
        relaunch()


if __name__ == "__main__":
    main()
