"""Regression & parity tests for Vaani Desktop Tracker v1.3.0.

Covers:
- Automatic 12:00 AM IST midnight cutoff detection (ShiftInfo, TrackingStateMachine, BackgroundSyncer)
- Missing Checkout server payload parsing & Overview alert banner rendering
- Mobile-parity Login & Logout flow (Header/Account/Tray Logout, active-shift prompt, in-app Sign In screen)
"""

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import tkinter as tk

from vaani_tracker.client.api import VaaniApiClient
from vaani_tracker.client.auth import DeviceAuthManager
from vaani_tracker.config import TrackerConfig
from vaani_tracker.constants import APP_VERSION, ShiftStatus, TrackerState
from vaani_tracker.core.aggregator import ActivityAggregator
from vaani_tracker.core.state_machine import TrackingStateMachine
from vaani_tracker.core.syncer import BackgroundSyncer
from vaani_tracker.models import ShiftInfo, SyncResult
from vaani_tracker.storage.queue import ActivityQueue
from vaani_tracker.ui.dashboard import VaaniDashboard
from vaani_tracker.ui.first_run import FirstRunWizard
from vaani_tracker.ui.tray import VaaniTrayApp
from vaani_tracker.windows.apps import WindowsProcessIdentifier
from vaani_tracker.windows.idle import WindowsIdleDetector
from vaani_tracker.windows.power import WindowsPowerNotifier
from vaani_tracker.windows.session import WindowsSessionNotifier


class TestV13MidnightAndLogoutParity(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.config = TrackerConfig(
            data_dir=self.data_dir,
            device_uuid="dev-v13-parity",
            backend_url="https://vaaniapp.co.in",
            sync_interval_seconds=60,
        )
        self.queue = ActivityQueue(self.config.db_path)
        self.auth = DeviceAuthManager(self.config, self.queue)
        self.auth.bind_employee(88, "Aarav Verma", "aarav@vaaniapp.co.in")
        self.auth.set_token("vdt_v13_test_token")

        self.idle_detector = WindowsIdleDetector(idle_provider=lambda: 0.0)
        self.session_notifier = WindowsSessionNotifier()
        self.power_notifier = WindowsPowerNotifier()
        self.process_id = WindowsProcessIdentifier(provider=lambda: "code.exe")
        self.sm = TrackingStateMachine(
            self.idle_detector,
            self.session_notifier,
            self.power_notifier,
            idle_threshold_seconds=60.0,
        )
        self.agg = ActivityAggregator(
            state_machine=self.sm,
            process_identifier=self.process_id,
            queue=self.queue,
            device_uuid=self.config.device_uuid,
            bucket_duration_seconds=60,
            track_apps=True,
            employee_id=88,
        )
        self.mock_api = MagicMock()
        self.midnight_events = []
        self.syncer = BackgroundSyncer(
            config=self.config,
            api_client=self.mock_api,
            queue=self.queue,
            auth_manager=self.auth,
            state_machine=self.sm,
            aggregator=self.agg,
            on_midnight_auto_end=lambda s: self.midnight_events.append(s),
        )

    def tearDown(self):
        self.syncer.stop()
        self.temp_dir.cleanup()

    def test_shift_info_midnight_cutoff_boundary_ist(self):
        # 2026-05-10 IST midnight cutoff is 2026-05-10 18:30:00 UTC (= 2026-05-11 00:00:00 IST)
        shift = ShiftInfo(
            session_id=101,
            status=ShiftStatus.ACTIVE,
            session_date="2026-05-10",
            midnight_cutoff_at="2026-05-10T18:30:00+00:00",
        )
        before_midnight = datetime(2026, 5, 10, 18, 29, 59, tzinfo=timezone.utc)
        at_midnight = datetime(2026, 5, 10, 18, 30, 0, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 5, 10, 18, 31, 0, tzinfo=timezone.utc)

        self.assertFalse(shift.is_past_midnight_cutoff(now_utc=before_midnight))
        self.assertTrue(shift.is_past_midnight_cutoff(now_utc=at_midnight))
        self.assertTrue(shift.is_past_midnight_cutoff(now_utc=after_midnight))

        # Also works from session_date alone (fallback IST calculation)
        shift_date_only = ShiftInfo(
            session_id=102,
            status=ShiftStatus.PAUSED,
            session_date="2026-05-10",
        )
        self.assertFalse(shift_date_only.is_past_midnight_cutoff(now_utc=before_midnight))
        self.assertTrue(shift_date_only.is_past_midnight_cutoff(now_utc=at_midnight))

    def test_state_machine_stops_tracking_immediately_past_midnight_cutoff(self):
        past_shift = ShiftInfo(
            session_id=201,
            status=ShiftStatus.ACTIVE,
            session_date="2020-01-01",
            midnight_cutoff_at="2020-01-01T18:30:00+00:00",
        )
        self.sm.update_shift_status(past_shift)
        self.assertEqual(self.sm.current_state, TrackerState.STOPPED)

        auto_closed = ShiftInfo(session_id=201, status=ShiftStatus.AUTO_CLOSED)
        self.sm.update_shift_status(auto_closed)
        self.assertEqual(self.sm.current_state, TrackerState.STOPPED)

    def test_syncer_check_midnight_cutoff_flushes_bucket_and_notifies_online_and_offline(self):
        # Start active shift on a future date first so ticks accumulate cleanly
        self.sm.update_shift_status(
            ShiftInfo(
                session_id=301,
                status=ShiftStatus.ACTIVE,
                session_date="2099-01-01",
                midnight_cutoff_at="2099-01-01T18:30:00+00:00",
            )
        )
        for _ in range(12):
            self.agg.tick(1.0)

        # Simulate clock crossing 12:00 AM IST while PC is online
        self.sm._shift_info.midnight_cutoff_at = "2020-01-01T18:30:00+00:00"
        self.sm._shift_info.session_date = "2020-01-01"

        server_post_midnight = ShiftInfo(
            session_id=None,
            status=ShiftStatus.NOT_STARTED,
            last_auto_closed_id=301,
            last_auto_closed_date="2020-01-01",
            last_auto_closed_message="Shift on 01 Jan 2020 was automatically ended at 12:00 AM and counted as Missing Checkout.",
        )
        self.mock_api.fetch_status.return_value = (True, server_post_midnight, {})

        triggered = self.syncer.check_midnight_cutoff()
        self.assertTrue(triggered)
        self.assertEqual(self.sm.current_state, TrackerState.STOPPED)
        self.assertEqual(self.sm.shift_info.status, ShiftStatus.NOT_STARTED)
        self.assertEqual(self.sm.shift_info.last_auto_closed_id, 301)
        self.assertEqual(len(self.midnight_events), 1)
        # Pre-midnight 12 seconds were preserved in queue
        self.assertEqual(self.queue.get_pending_count(employee_id=88), 1)

        # Offline fallback case
        self.midnight_events.clear()
        self.sm.update_shift_status(
            ShiftInfo(
                session_id=302,
                status=ShiftStatus.ACTIVE,
                session_date="2020-01-02",
                midnight_cutoff_at="2020-01-02T18:30:00+00:00",
            )
        )
        self.mock_api.fetch_status.return_value = (False, ShiftInfo(), {"error": "OFFLINE"})
        triggered_offline = self.syncer.check_midnight_cutoff()
        self.assertTrue(triggered_offline)
        self.assertEqual(self.sm.shift_info.status, ShiftStatus.AUTO_CLOSED)
        self.assertEqual(self.sm.shift_info.last_auto_closed_id, 302)
        self.assertEqual(len(self.midnight_events), 1)

    def test_api_client_parses_midnight_and_missing_checkout_and_calls_logout(self):
        client = VaaniApiClient("https://vaaniapp.co.in")
        parsed = client._parse_shift_payload({
            "has_active_session": False,
            "has_completed_today": False,
            "session": None,
            "min_net_work_seconds": 28800,
            "last_auto_closed_session": {
                "id": 444,
                "date": "2026-05-10",
                "status": "AUTO_CLOSED",
                "closure_reason": "MIDNIGHT_CUTOFF",
                "attendance_status": "MISSING_CHECKOUT",
                "message": "Shift on 10 May 2026 was automatically ended at 12:00 AM and counted as Missing Checkout.",
            },
            "server_time": "2026-05-11T04:00:00+00:00",
        })
        self.assertEqual(parsed.status, ShiftStatus.NOT_STARTED)
        self.assertEqual(parsed.last_auto_closed_id, 444)
        self.assertEqual(parsed.last_auto_closed_date, "2026-05-10")
        self.assertIn("Missing Checkout", parsed.last_auto_closed_message)
        self.assertEqual(parsed.min_net_work_seconds, 28800)

        with patch.object(client, "_make_request", return_value=(200, {"status": "LOGGED_OUT"})) as mock_req:
            ok, data = client.logout_device("dev-v13-parity", "vdt_tok")
            self.assertTrue(ok)
            self.assertEqual(data["status"], "LOGGED_OUT")
            args, kwargs = mock_req.call_args
            self.assertEqual(args[0], "/api/v1/desktop-tracker/logout/")
            self.assertEqual(kwargs["method"], "POST")

        # Graceful fallback to /device/revoke/ on 404
        with patch.object(client, "_make_request", side_effect=[(404, {}), (200, {"status": "REVOKED"})]) as mock_req2:
            ok2, data2 = client.logout_device("dev-v13-parity", "vdt_tok")
            self.assertTrue(ok2)
            self.assertEqual(data2["status"], "REVOKED")
            self.assertEqual(mock_req2.call_count, 2)

    def test_dashboard_logout_and_missing_checkout_ui_and_login_screen(self):
        root = tk.Tk()
        root.withdraw()
        try:
            self.sm.update_shift_status(
                ShiftInfo(
                    session_id=501,
                    status=ShiftStatus.ACTIVE,
                    session_date="2099-05-10",
                    midnight_cutoff_at="2099-05-10T18:30:00+00:00",
                    last_auto_closed_id=500,
                    last_auto_closed_date="2099-05-09",
                    last_auto_closed_message="Shift on 09 May 2099 was automatically ended at 12:00 AM and counted as Missing Checkout.",
                )
            )
            self.mock_api.fetch_shift_meta.return_value = (False, [], [], {"error": "OFFLINE"})
            self.mock_api.logout_device.return_value = (True, {"status": "LOGGED_OUT"})
            self.mock_api.sync_buckets.return_value = SyncResult(success=True, synced_count=0)

            logout_called = []
            dash = VaaniDashboard(
                config=self.config,
                state_machine=self.sm,
                syncer=self.syncer,
                queue=self.queue,
                auth_manager=self.auth,
                on_logout=lambda: logout_called.append(True),
                root=root,
                aggregator=self.agg,
            )

            self.assertTrue(hasattr(dash, "btn_header_logout"))
            dash.show_view("account")
            self.assertTrue(hasattr(dash, "btn_account_logout"))

            # Clicking Logout while shift is active -> Cancel keeps user logged in
            with patch("vaani_tracker.ui.dashboard.messagebox.askyesnocancel", return_value=None):
                dash._on_logout_click()
            self.assertTrue(self.auth.is_authenticated())
            self.assertEqual(len(logout_called), 0)

            # Clicking Logout while shift is active -> YES logs out cleanly and fires on_logout
            with patch("vaani_tracker.ui.dashboard.messagebox.askyesnocancel", return_value=True):
                dash._on_logout_click()
            self.mock_api.logout_device.assert_called_once()
            self.assertFalse(self.auth.is_authenticated())
            self.assertEqual(self.sm.current_state, TrackerState.STOPPED)
            self.assertEqual(len(logout_called), 1)

            # Tray reflects AUTO_CLOSED cleanly
            self.sm.update_shift_status(ShiftInfo(session_id=None, status=ShiftStatus.AUTO_CLOSED))
            tray = VaaniTrayApp(
                config=self.config,
                state_machine=self.sm,
                syncer=self.syncer,
                queue=self.queue,
                on_logout=lambda: None,
                auth_manager=self.auth,
            )
            self.assertIn("Auto-Ended", tray._get_status_text())

            dash._destroy_on_main_thread()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

        # In-app Sign In screen after logout starts directly on Step 3 Credentials tab
        login_root = tk.Tk()
        login_root.withdraw()
        try:
            wiz = FirstRunWizard(
                config=self.config,
                auth_manager=self.auth,
                api_client=self.mock_api,
                root=login_root,
                start_at_login=True,
            )
            self.assertEqual(wiz._current_step, 3)
            self.assertEqual(wiz.auth_method, "CREDENTIALS")
            self.assertEqual(wiz.btn_pair.cget("text"), "Sign In →")
        finally:
            try:
                login_root.destroy()
            except Exception:
                pass

    def test_high_dpi_wizard_and_modal_dialogs_never_clip_action_buttons(self):
        """Regression test for Windows 11 150%/175% DPI scaling where fixed-size windows clipped Next/Submit buttons."""
        from vaani_tracker.ui.dpi import get_dpi_scale
        from vaani_tracker.ui.work_report_panel import open_early_end_request_dialog

        # 1. Verify FirstRunWizard pins its action footer on ALL 4 steps even at 150% DPI scaling
        wiz_root = tk.Tk()
        wiz_root.withdraw()
        try:
            # Simulate 150% Windows DPI (144 DPI = 2.0 px/pt in Tk)
            wiz_root.tk.call("tk", "scaling", 2.0)
            self.assertGreaterEqual(get_dpi_scale(wiz_root), 1.45)

            wiz = FirstRunWizard(
                config=self.config,
                auth_manager=self.auth,
                api_client=self.mock_api,
                root=wiz_root,
            )
            wiz_root.update_idletasks()
            # Window must be resizable (never trapped at fixed small geometry)
            self.assertEqual(wiz_root.resizable(), (True, True))

            for step_num in (1, 2, 3, 4):
                wiz.show_step(step_num)
                wiz_root.update_idletasks()
                footer_children = wiz.footer_bar.winfo_children()
                self.assertGreaterEqual(len(footer_children), 1, f"Step {step_num} must have action button(s) in pinned footer")
                # Pinned footer must have positive requested height and remain inside window bounds
                self.assertGreater(wiz.footer_outer.winfo_reqheight(), 30)
                win_h = wiz_root.winfo_height()
                if win_h > 50:
                    footer_bottom = wiz.footer_outer.winfo_y() + wiz.footer_outer.winfo_height()
                    self.assertLessEqual(footer_bottom, win_h + 2, f"Step {step_num} footer clipped past window bottom")
        finally:
            try:
                wiz_root.destroy()
            except Exception:
                pass

        # 2. Verify Early Shift End dialog pins Submit Request button and stays resizable at 150% DPI
        dash_root = tk.Tk()
        dash_root.withdraw()
        try:
            dash_root.tk.call("tk", "scaling", 2.0)
            self.mock_api.fetch_shift_meta.return_value = (False, [], [], {"error": "OFFLINE"})
            dash = VaaniDashboard(
                config=self.config,
                state_machine=self.sm,
                syncer=self.syncer,
                queue=self.queue,
                auth_manager=self.auth,
                root=dash_root,
            )
            open_early_end_request_dialog(dash, "You need 2h 15m more net work before ending shift.", session_id=99)
            dash_root.update_idletasks()
            toplevels = [w for w in dash_root.winfo_children() if isinstance(w, tk.Toplevel)]
            self.assertEqual(len(toplevels), 1)
            dlg = toplevels[0]
            self.assertEqual(dlg.resizable(), (True, True))
            # Confirm Submit Request button exists inside dialog
            all_btns = []
            def _collect_buttons(widget):
                if isinstance(widget, tk.Button):
                    all_btns.append(widget.cget("text"))
                for c in widget.winfo_children():
                    _collect_buttons(c)
            _collect_buttons(dlg)
            self.assertIn("Submit Request", all_btns)
            self.assertIn("Cancel", all_btns)
            dlg.destroy()
            dash._destroy_on_main_thread()
        finally:
            try:
                dash_root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
