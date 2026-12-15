import builtins
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))


class MeetingEntrypointTests(unittest.TestCase):
    def test_capture_probe_exits_before_desktop_or_user_data_initialization(self):
        import meeting_audio
        path = Path(__file__).resolve().parents[1] / "snipvoice.pyw"
        code = compile(path.read_text(encoding="utf-8"), str(path), "exec")
        original_import = builtins.__import__

        def guarded_import(name, *args, **kwargs):
            if name in {"platform_support", "tkinter", "app_paths", "pystray", "pynput.keyboard"}:
                self.fail("A non-recording capture probe imported desktop code")
            return original_import(name, *args, **kwargs)

        with mock.patch.object(sys, "argv", [str(path), "--meeting-capture-probe"]), \
                mock.patch.object(meeting_audio.NativeCapture, "self_test", return_value=True) as probe, \
                mock.patch("builtins.__import__", side_effect=guarded_import):
            with self.assertRaises(SystemExit) as stopped:
                exec(code, {"__name__": "__main__", "__file__": str(path)})
        self.assertEqual(stopped.exception.code, 0)
        probe.assert_called_once_with()

    def test_sqlite_probe_exits_before_desktop_or_user_data_initialization(self):
        path = Path(__file__).resolve().parents[1] / "snipvoice.pyw"
        code = compile(path.read_text(encoding="utf-8"), str(path), "exec")
        with mock.patch.object(sys, "argv", [str(path), "--sqlite-runtime-probe"]):
            with self.assertRaises(SystemExit) as stopped:
                exec(code, {"__name__": "__main__", "__file__": str(path)})
        self.assertEqual(stopped.exception.code, 0)


class RecordingIndicatorEntrypointTests(unittest.TestCase):
    def setUp(self):
        from app_module import snipvoice

        self.app = snipvoice.Snipvoice.__new__(snipvoice.Snipvoice)
        self.app.voice_status_indicator = mock.Mock()
        self.app.manager_window = None
        self.app.meetings = mock.Mock()
        self.app.voice = mock.Mock()
        self.app.voice.status_snapshot.return_value = {"state": "idle", "mode": None}
        self.app._quitting = threading.Event()
        self.app._recording_indicator_after = None
        self.app._meeting_menu_key = None
        self.app.icon = None
        self.root = mock.Mock()

    def test_poll_survives_closed_manager_and_observes_controller_state(self):
        for state, processing, interval in (
            ("starting", False, 200), ("recording", False, 200),
            ("paused", False, 200), ("stopping", False, 200),
            ("postprocessing", True, 200), ("idle", True, 200),
            ("idle", False, 1000),
        ):
            snapshot = {"state": state, "processing": processing, "elapsed": 136}
            self.app.meetings.snapshot.return_value = snapshot
            self.app._poll_recording_indicator(self.root)
            self.app.voice_status_indicator.update_meeting.assert_called_with(snapshot)
            self.root.after.assert_called_with(interval, mock.ANY)

    def test_recording_indicator_follows_manager_minimize_and_restore(self):
        self.app.manager_window = mock.Mock()
        snapshot = {"state": "recording"}
        for state in ("iconic", "withdrawn"):
            self.app.manager_window.state.return_value = state
            self.app._render_recording_indicator(self.root, snapshot)
            self.app.voice_status_indicator.update_meeting.assert_called_with(snapshot)
        self.app.manager_window.state.return_value = "normal"
        self.app._render_recording_indicator(self.root, snapshot)
        self.app.voice_status_indicator.hide.assert_called_once_with()

    def test_poll_leaves_active_dictation_indicator_owned_by_voice(self):
        self.app.meetings.snapshot.return_value = {"state": "idle"}
        self.app.voice.status_snapshot.return_value = {"state": "recording"}
        self.app._poll_recording_indicator(self.root)
        self.app.voice_status_indicator.update_meeting.assert_not_called()
        self.app.voice_status_indicator.hide.assert_not_called()

    def test_tray_start_names_its_blocker_and_redraws_only_when_it_changes(self):
        self.app._meeting_startup_ready = True
        self.app.refresh_tray_menu = mock.Mock()
        self.app.meetings.snapshot.return_value = {"state": "idle", "processing": True,
                                                   "processing_kind": "report"}
        self.assertEqual(self.app._meeting_menu_label(), "Iniciar gravação (aguardando o resumo)")
        self.assertFalse(self.app._meeting_start_enabled())
        for _ in range(3):
            self.app._poll_recording_indicator(self.root)
        self.app.refresh_tray_menu.assert_called_once_with()
        self.app.meetings.snapshot.return_value = {"state": "idle", "processing": False}
        self.app._poll_recording_indicator(self.root)
        self.assertEqual(self.app.refresh_tray_menu.call_count, 2)
        self.assertEqual(self.app._meeting_menu_label(), "Iniciar gravação")
        self.assertTrue(self.app._meeting_start_enabled())
        self.app.meetings.snapshot.return_value = {"state": "idle", "playback": {"active": True}}
        self.assertEqual(self.app._meeting_menu_label(), "Iniciar gravação (aguardando a reprodução)")
        self.assertFalse(self.app._meeting_start_enabled())
        self.app.meetings.snapshot.return_value = {"state": "recording"}
        self.assertEqual(self.app._meeting_menu_label(), "Gravação em andamento")
        self.assertFalse(self.app._meeting_start_enabled())

    def test_tray_tile_follows_the_taskbar_theme(self):
        from app_module import snipvoice

        self.app.meetings.snapshot.return_value = {"state": "idle"}
        self.app.icon = mock.Mock()
        self.app._tray_light = False
        with mock.patch.object(snipvoice.platform_support, "IS_WINDOWS", True), \
                mock.patch.object(snipvoice.ui_theme, "windows_taskbar_light", return_value=True), \
                mock.patch.object(snipvoice.Snipvoice, "_tray_image", return_value="light") as image:
            self.app._poll_recording_indicator(self.root)
            self.app._poll_recording_indicator(self.root)
        image.assert_called_once_with(True)
        self.assertEqual(self.app.icon.icon, "light")

    def test_tray_images_load_from_both_bundled_icons(self):
        from app_module import snipvoice

        with mock.patch.object(snipvoice.platform_support, "IS_WINDOWS", True):
            dark, light = snipvoice.Snipvoice._tray_image(False), snipvoice.Snipvoice._tray_image(True)
        self.assertEqual((dark.size, light.size), ((32, 32), (32, 32)))
        corner = (16, 1)
        self.assertLess(sum(dark.convert("RGB").getpixel(corner)), 100)
        self.assertGreater(sum(light.convert("RGB").getpixel(corner)), 600)

    @unittest.skipUnless(sys.platform == "win32", "Windows balloon notifications")
    def test_notifications_carry_the_tray_icon(self):
        from app_module import snipvoice
        from pystray._util import win32

        fields = dict(win32.NOTIFYICONDATAW._fields_)
        self.assertIn("dwInfoFlags", fields)
        self.assertIn("hBalloonIcon", fields)
        # A real icon owns a hidden window nobody pumps here, which blocks
        # later broadcast messages; exercise the override on a stand-in.
        icon = mock.Mock(title="Title", _icon_handle=1234)
        with mock.patch.object(snipvoice.platform_support, "IS_WINDOWS", True):
            snipvoice.TrayIcon._notify(icon, "Saved")
        icon._assert_icon_handle.assert_called_once_with()
        icon._message.assert_called_once_with(
            win32.NIM_MODIFY, win32.NIF_INFO, szInfo="Saved", szInfoTitle="Title",
            dwInfoFlags=0x4 | 0x20, hBalloonIcon=1234)
        for name in ("_message", "_assert_icon_handle"):
            self.assertTrue(callable(getattr(snipvoice.pystray.Icon, name, None)), name)

    def test_shutdown_stops_poll_and_hides_overlay(self):
        self.app._quitting.set()
        self.app._poll_recording_indicator(self.root)
        self.app.voice_status_indicator.hide.assert_called_once_with()
        self.root.after.assert_not_called()
