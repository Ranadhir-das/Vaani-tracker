"""Regression tests for Vaani Desktop Tracker v1.1.0 reliability, security, and streamlined UI fixes.

Covers:
- REG-002: Transient network/5xx errors stay retryable within MAX_OFFLINE_DAYS (never dead-letter at 10 retries).
- REG-003: Aggregator bucket duration/overlap invariants & Syncer binary-bisection poison-pill isolation.
- SEC-018: HTTP 401 vs 403 heartbeat/sync distinction, server revoke call, and clean unpair state halt.
- REG-006: Pre-break active work flushed into an ACTIVE bucket on transition to PAUSED.
- SEC-028: DPAPIEncryptionError import, strict URL validation, RotatingFileHandler, 64-bit ctypes prototypes.
- UI v1.1: Streamlined 4-tab sidebar (overview, activity, account, settings) + legacy aliases & URL validation.
"""

from datetime import datetime, timezone, timedelta
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import tkinter as tk

from vaani_tracker.app import VaaniTrackerApp
from vaani_tracker.client.api import VaaniApiClient
from vaani_tracker.client.auth import DeviceAuthManager
from vaani_tracker.config import TrackerConfig, normalize_and_validate_backend_url
from vaani_tracker.constants import TrackerState, ShiftStatus, SyncStatus, MAX_RETRY_COUNT
from vaani_tracker.core.aggregator import ActivityAggregator
from vaani_tracker.core.state_machine import TrackingStateMachine
from vaani_tracker.core.syncer import BackgroundSyncer
from vaani_tracker.models import ActivityBucket, ShiftInfo, SyncResult
from vaani_tracker.security.dpapi import DPAPIEncryptionError
from vaani_tracker.storage.queue import ActivityQueue
from vaani_tracker.ui.dashboard import VaaniDashboard
from vaani_tracker.windows.apps import WindowsProcessIdentifier
from vaani_tracker.windows.idle import WindowsIdleDetector
from vaani_tracker.windows.power import WindowsPowerNotifier
from vaani_tracker.windows.session import WindowsSessionNotifier


class TestV11ReliabilityAndSecurity(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.config = TrackerConfig(
            data_dir=self.data_dir,
            device_uuid="dev-v11-test",
            backend_url="https://vaaniapp.co.in",
            sync_interval_seconds=60,
        )
        self.queue = ActivityQueue(self.config.db_path)
        self.auth = DeviceAuthManager(self.config, self.queue)
        self.auth.bind_employee(77, "Test Agent", "agent@vaaniapp.co.in")
        self.auth.set_token("vdt_v11_secret_token")

        self.idle_val = 0.0
        self.idle_detector = WindowsIdleDetector(idle_provider=lambda: self.idle_val)
        self.session_notifier = WindowsSessionNotifier()
        self.power_notifier = WindowsPowerNotifier()
        self.process_id = WindowsProcessIdentifier(provider=lambda: "code.exe")
        self.sm = TrackingStateMachine(
            self.idle_detector,
            self.session_notifier,
            self.power_notifier,
            idle_threshold_seconds=60.0,
        )
        self.mock_api = MagicMock()
        self.syncer = BackgroundSyncer(
            config=self.config,
            api_client=self.mock_api,
            queue=self.queue,
            auth_manager=self.auth,
            state_machine=self.sm,
        )

    def tearDown(self):
        self.syncer.stop()
        self.temp_dir.cleanup()

    # ------------------------------------------------------------------
    # REG-002: Offline resilience beyond 10 retries within 7-day window
    # ------------------------------------------------------------------
    def test_transient_outage_does_not_dead_letter_after_10_retries(self):
        bucket = ActivityBucket(
            bucket_id="b-offline-long",
            device_uuid=self.config.device_uuid,
            employee_id=77,
            active_seconds=60,
            idle_seconds=0,
        )
        self.queue.save_bucket(bucket, employee_id=77)

        self.mock_api.sync_buckets.return_value = SyncResult(
            success=False,
            http_status=0,
            error_code="NETWORK_ERROR",
            error_message="Network unreachable",
        )

        # Fail 25 consecutive times (well past MAX_RETRY_COUNT=10)
        for _ in range(MAX_RETRY_COUNT + 15):
            res = self.syncer.sync_pending_now()
            self.assertFalse(res.success)

        # Bucket must STILL be pending/failed (retryable), NOT DEAD_LETTER
        self.assertEqual(self.queue.get_pending_count(employee_id=77), 1)
        self.assertEqual(len(self.queue.get_dead_letter_buckets(employee_id=77)), 0)

        # When network returns, bucket syncs cleanly
        self.mock_api.sync_buckets.return_value = SyncResult(
            success=True,
            synced_count=1,
            accepted_bucket_ids=["b-offline-long"],
            http_status=200,
        )
        res_ok = self.syncer.sync_pending_now()
        self.assertTrue(res_ok.success)
        self.assertEqual(self.queue.get_pending_count(employee_id=77), 0)

    def test_requeue_dead_letters_restores_recent_buckets(self):
        b = ActivityBucket(
            bucket_id="b-dl-recent",
            device_uuid=self.config.device_uuid,
            employee_id=77,
            active_seconds=60,
        )
        self.queue.save_bucket(b, employee_id=77)
        self.queue.mark_buckets_dead_letter(["b-dl-recent"], "Old transient error", employee_id=77)
        self.assertEqual(self.queue.get_pending_count(employee_id=77), 0)

        restored = self.queue.requeue_dead_letters(employee_id=77)
        self.assertEqual(restored, 1)
        self.assertEqual(self.queue.get_pending_count(employee_id=77), 1)

    # ------------------------------------------------------------------
    # REG-003: Poison-pill batch bisection + bucket timestamp invariants
    # ------------------------------------------------------------------
    def test_syncer_bisects_fatal_400_batch_and_preserves_valid_buckets(self):
        buckets = [
            ActivityBucket(
                bucket_id=f"b-mix-{i}",
                device_uuid=self.config.device_uuid,
                employee_id=77,
                active_seconds=60,
            )
            for i in range(6)
        ]
        for b in buckets:
            self.queue.save_bucket(b, employee_id=77)

        # Simulate backend rejecting ANY batch containing b-mix-3 with 400 INVALID_SHIFT
        def fake_sync(device_uuid, token, buckets):
            ids = [b.bucket_id for b in buckets]
            if "b-mix-3" in ids:
                return SyncResult(
                    success=False,
                    failed_count=len(buckets),
                    http_status=400,
                    error_code="INVALID_SHIFT",
                    error_message="Bucket precedes active shift start.",
                )
            return SyncResult(
                success=True,
                synced_count=len(buckets),
                accepted_bucket_ids=ids,
                http_status=200,
            )

        self.mock_api.sync_buckets.side_effect = fake_sync
        res = self.syncer.sync_pending_now()

        self.assertTrue(res.success)
        self.assertEqual(res.synced_count, 5)
        self.assertEqual(self.queue.get_pending_count(employee_id=77), 0)

        # ONLY b-mix-3 is dead-lettered; all other 5 valid buckets are SYNCED!
        dead = self.queue.get_dead_letter_buckets(employee_id=77)
        self.assertEqual([d.bucket_id for d in dead], ["b-mix-3"])
        diag = self.queue.get_device_diagnostic_counts()
        self.assertEqual(diag.get(SyncStatus.SYNCED.value), 5)

    def test_aggregator_enforces_duration_and_non_overlap_invariants(self):
        agg = ActivityAggregator(
            state_machine=self.sm,
            process_identifier=self.process_id,
            queue=self.queue,
            device_uuid=self.config.device_uuid,
            bucket_duration_seconds=60,
            track_apps=True,
            employee_id=77,
        )
        self.sm.update_shift_status(ShiftInfo(session_id=501, status=ShiftStatus.ACTIVE))

        # Rapidly emit 2 full buckets + 1 partial bucket in milliseconds of real wall time
        buckets = []
        for _ in range(120):
            b = agg.tick(1.0)
            if b:
                buckets.append(b)
        for _ in range(25):
            agg.tick(1.0)
        partial = agg.close_current_bucket()
        self.assertIsNotNone(partial)
        buckets.append(partial)

        self.assertEqual(len(buckets), 3)
        prev_end = None
        for b in buckets:
            start_dt = datetime.fromisoformat(b.bucket_start.replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(b.bucket_end.replace("Z", "+00:00"))
            duration_secs = int((end_dt - start_dt).total_seconds())
            self.assertGreater(end_dt, start_dt)
            self.assertLessEqual(b.active_seconds + b.idle_seconds, duration_secs)
            self.assertLessEqual(duration_secs, 120)
            if prev_end is not None:
                self.assertGreaterEqual(start_dt, prev_end, "Adjacent buckets must never overlap")
            prev_end = end_dt

    # ------------------------------------------------------------------
    # REG-006: Pre-break active work flushed on PAUSED transition
    # ------------------------------------------------------------------
    def test_paused_transition_flushes_pre_break_active_work(self):
        agg = ActivityAggregator(
            state_machine=self.sm,
            process_identifier=self.process_id,
            queue=self.queue,
            device_uuid=self.config.device_uuid,
            bucket_duration_seconds=60,
            track_apps=True,
            employee_id=77,
        )
        self.sm.update_shift_status(ShiftInfo(session_id=601, status=ShiftStatus.ACTIVE))

        # Work actively for 38 seconds before going on lunch break
        for _ in range(38):
            agg.tick(1.0)
        self.assertEqual(self.queue.get_pending_count(employee_id=77), 0)

        # Transition to PAUSED (break) -> must immediately flush pre-break bucket as ACTIVE
        self.sm.update_shift_status(
            ShiftInfo(session_id=601, status=ShiftStatus.PAUSED, current_break_name="Lunch")
        )
        pending = self.queue.get_pending_buckets(employee_id=77)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].active_seconds, 38)
        self.assertEqual(pending[0].state, TrackerState.ACTIVE)
        self.assertEqual(pending[0].to_api_payload()["state"], "ACTIVE")

        # Ticking during break records 0 active seconds
        for _ in range(30):
            self.assertIsNone(agg.tick(1.0))

        # Resuming starts a fresh clean bucket
        self.sm.update_shift_status(ShiftInfo(session_id=601, status=ShiftStatus.ACTIVE))
        for _ in range(15):
            agg.tick(1.0)
        post_break = agg.close_current_bucket()
        self.assertIsNotNone(post_break)
        self.assertEqual(post_break.active_seconds, 15)
        self.assertEqual(post_break.state, TrackerState.ACTIVE)

    # ------------------------------------------------------------------
    # SEC-018: HTTP 403 ineligible preserves credentials; 401 revokes
    # ------------------------------------------------------------------
    def test_heartbeat_403_ineligible_does_not_wipe_credentials(self):
        client = VaaniApiClient("https://vaaniapp.co.in")
        with patch.object(
            client,
            "_make_request",
            return_value=(403, {"error": "INELIGIBLE_EMPLOYEE", "message": "Temporarily paused"}),
        ):
            online, _, extra = client.fetch_status(self.config.device_uuid, "vdt_v11_secret_token")
            self.assertFalse(online)
            self.assertFalse(extra.get("revoked"))
            self.assertTrue(extra.get("ineligible"))

        self.mock_api.fetch_status.return_value = (online, ShiftInfo(), extra)
        self.sm.update_shift_status(ShiftInfo(session_id=701, status=ShiftStatus.ACTIVE))

        hb_ok = self.syncer.heartbeat_now()
        self.assertFalse(hb_ok)
        # Credentials MUST still be preserved!
        self.assertTrue(self.auth.is_authenticated())
        self.assertEqual(self.auth.get_token(), "vdt_v11_secret_token")
        # Tracking state paused/stopped
        self.assertEqual(self.sm.current_state, TrackerState.STOPPED)

    def test_heartbeat_401_clears_credentials(self):
        client = VaaniApiClient("https://vaaniapp.co.in")
        with patch.object(
            client,
            "_make_request",
            return_value=(401, {"error": "UNAUTHORIZED"}),
        ):
            online, _, extra = client.fetch_status(self.config.device_uuid, "vdt_v11_secret_token")
            self.assertFalse(online)
            self.assertTrue(extra.get("revoked"))

        self.mock_api.fetch_status.return_value = (online, ShiftInfo(), extra)
        self.syncer.heartbeat_now()
        self.assertFalse(self.auth.is_authenticated())
        self.assertIsNone(self.auth.get_token())

    def test_api_client_revoke_device_endpoint(self):
        client = VaaniApiClient("https://vaaniapp.co.in")
        with patch.object(client, "_make_request", return_value=(200, {"status": "REVOKED"})) as mock_req:
            ok, data = client.revoke_device("dev-v11-test", "vdt_tok")
            self.assertTrue(ok)
            self.assertEqual(data["status"], "REVOKED")
            args, kwargs = mock_req.call_args
            self.assertEqual(args[0], "/api/v1/desktop-tracker/device/revoke/")
            self.assertEqual(kwargs["method"], "POST")
            self.assertEqual(kwargs["data"]["device_uuid"], "dev-v11-test")

    # ------------------------------------------------------------------
    # SEC-028: DPAPIEncryptionError, URL validation, RotatingFileHandler
    # ------------------------------------------------------------------
    def test_config_save_raises_dpapi_encryption_error_not_name_error(self):
        cfg = TrackerConfig(data_dir=self.data_dir, auth_token="raw_secret_token")
        with patch("vaani_tracker.config.is_dpapi_available", return_value=False):
            with self.assertRaises(DPAPIEncryptionError):
                cfg.save()

    def test_strict_backend_url_validation(self):
        # Production HTTP upgrades to HTTPS
        ok, url, _ = normalize_and_validate_backend_url("http://vaaniapp.co.in/")
        self.assertTrue(ok)
        self.assertEqual(url, "https://vaaniapp.co.in")

        # Lookalike HTTP host MUST be rejected (not mistaken for production!)
        ok_evil, _, err_evil = normalize_and_validate_backend_url("http://vaaniapp.co.in.evil.example")
        self.assertFalse(ok_evil)
        self.assertIn("HTTPS", err_evil)

        # Dangerous schemes MUST be rejected
        for bad in ("file:///C:/Windows/win.ini", "ftp://vaaniapp.co.in", "javascript:alert(1)", ""):
            ok_bad, _, _ = normalize_and_validate_backend_url(bad)
            self.assertFalse(ok_bad, f"Expected rejection for {bad}")

        # Localhost HTTP permitted for dev/testing
        ok_local, url_local, _ = normalize_and_validate_backend_url("http://127.0.0.1:8000/")
        self.assertTrue(ok_local)
        self.assertEqual(url_local, "http://127.0.0.1:8000")

    def test_app_uses_rotating_file_handler(self):
        app = VaaniTrackerApp(config=self.config, headless=True, enable_app_mutex=False)
        try:
            self.assertIsInstance(app._file_handler, RotatingFileHandler)
            self.assertEqual(app._file_handler.maxBytes, 5 * 1024 * 1024)
            self.assertEqual(app._file_handler.backupCount, 5)
        finally:
            app.close_logging()

    def test_win32_idle_and_process_ctypes_prototypes_configured(self):
        if os.name != "nt":
            self.skipTest("Windows-only ctypes prototype check")
        proc = WindowsProcessIdentifier()
        idle = WindowsIdleDetector()
        self.assertIsNotNone(proc._user32.GetForegroundWindow.restype)
        self.assertIsNotNone(proc._kernel32.OpenProcess.argtypes)
        self.assertIsNotNone(proc._kernel32.QueryFullProcessImageNameW.argtypes)
        self.assertIsNotNone(idle._user32.GetLastInputInfo.argtypes)

    # ------------------------------------------------------------------
    # Streamlined 4-Tab Dashboard UI, Theme Toggle & Anti-Cheat Guards
    # ------------------------------------------------------------------
    def test_streamlined_dashboard_has_4_essential_tabs_and_clean_unpair(self):
        root = tk.Tk()
        root.withdraw()
        try:
            self.sm.update_shift_status(ShiftInfo(session_id=801, status=ShiftStatus.ACTIVE))
            self.mock_api.fetch_shift_meta.return_value = (False, [], [], {"error": "OFFLINE"})
            self.mock_api.revoke_device.return_value = (True, {"status": "REVOKED"})

            dash = VaaniDashboard(
                config=self.config,
                state_machine=self.sm,
                syncer=self.syncer,
                queue=self.queue,
                auth_manager=self.auth,
                root=root,
            )

            # Default theme is Light, with working Light <-> Dark toggle persisted to config
            self.assertEqual(dash._theme_name, "light")
            dash.toggle_theme()
            self.assertEqual(dash._theme_name, "dark")
            self.assertEqual(self.config.theme, "dark")
            dash.toggle_theme()
            self.assertEqual(dash._theme_name, "light")
            self.assertEqual(self.config.theme, "light")

            # Focused navigation tabs (Overview, Work Report, Activity, Account, Settings — no Privacy/Diagnostics/About clutter)
            self.assertEqual(list(dash.nav_buttons.keys()), ["overview", "work_report", "activity", "account", "settings"])

            # Settings UI must NOT expose tamperable server URL / idle timeout / sync / track_apps controls
            dash.show_view("settings")
            self.assertFalse(hasattr(dash, "entry_url"))
            self.assertFalse(hasattr(dash, "entry_idle"))
            self.assertFalse(hasattr(dash, "entry_sync"))
            self.assertFalse(hasattr(dash, "var_track_apps"))

            # Legacy tab aliases still route cleanly
            dash.show_view("timeline")
            self.assertEqual(dash._current_tab, "activity")
            self.assertEqual(dash._activity_subtab, "timeline")

            dash.show_view("apps")
            self.assertEqual(dash._current_tab, "activity")
            self.assertEqual(dash._activity_subtab, "apps")

            dash.show_view("device")
            self.assertEqual(dash._current_tab, "account")

            # Anti-cheat: Unpair MUST BE BLOCKED while shift is ACTIVE
            with patch("vaani_tracker.ui.dashboard.messagebox.showwarning") as mock_warn:
                dash._on_unpair_click()
                mock_warn.assert_called_once()
            self.assertTrue(self.auth.is_authenticated())
            self.mock_api.revoke_device.assert_not_called()

            # Once shift is ended (NOT_STARTED/COMPLETED), unpair succeeds cleanly
            self.sm.update_shift_status(ShiftInfo(session_id=801, status=ShiftStatus.COMPLETED))
            with patch("vaani_tracker.ui.dashboard.messagebox.askyesno", return_value=True), \
                 patch("vaani_tracker.ui.dashboard.messagebox.showinfo"):
                dash._on_unpair_click()

            self.mock_api.revoke_device.assert_called_once_with("dev-v11-test", "vdt_v11_secret_token")
            self.assertFalse(self.auth.is_authenticated())
            self.assertEqual(self.sm.current_state, TrackerState.STOPPED)

            dash._destroy_on_main_thread()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_anti_cheat_config_tamper_clamping_and_server_policy_override(self):
        import json as _json

        # Simulate employee manually tampering config.json to disable idle detection & delay sync
        tampered = {
            "backend_url": "https://vaaniapp.co.in",
            "idle_threshold_seconds": 99999,
            "sync_interval_seconds": 99999,
            "heartbeat_interval_seconds": 99999,
            "track_apps": False,
            "theme": "invalid_theme",
        }
        (self.data_dir / "config.json").write_text(_json.dumps(tampered), encoding="utf-8")

        loaded = TrackerConfig.load(custom_data_dir=self.data_dir)
        self.assertLessEqual(loaded.idle_threshold_seconds, 300)
        self.assertLessEqual(loaded.sync_interval_seconds, 300)
        self.assertLessEqual(loaded.heartbeat_interval_seconds, 120)
        self.assertEqual(loaded.theme, "light")

        # Server heartbeat immediately enforces authoritative tracking_policy
        mock_agg = MagicMock()
        mock_agg.track_apps = False
        syncer = BackgroundSyncer(
            config=loaded,
            api_client=self.mock_api,
            queue=self.queue,
            auth_manager=self.auth,
            state_machine=self.sm,
            aggregator=mock_agg,
        )
        self.mock_api.fetch_status.return_value = (
            True,
            ShiftInfo(session_id=900, status=ShiftStatus.ACTIVE),
            {"idle_threshold_seconds": 60, "sync_interval_seconds": 60, "track_apps": True},
        )
        self.assertTrue(syncer.heartbeat_now())
        self.assertEqual(self.sm.idle_threshold_seconds, 60)
        self.assertEqual(loaded.idle_threshold_seconds, 60)
        self.assertEqual(loaded.sync_interval_seconds, 60)
        self.assertTrue(loaded.track_apps)
        self.assertTrue(mock_agg.track_apps)

    def test_socket_timeout_handled_cleanly_as_network_unreachable(self):
        client = VaaniApiClient("https://vaaniapp.co.in")
        with patch("urllib.request.urlopen", side_effect=TimeoutError("The read operation timed out")):
            status, data = client._make_request("/api/v1/desktop-tracker/status/")
            self.assertEqual(status, 0)
            self.assertEqual(data.get("error"), "NETWORK_UNREACHABLE")

    def test_dashboard_startup_does_not_block_ui_thread_on_shift_meta(self):
        import time as _time

        root = tk.Tk()
        root.withdraw()
        try:
            def slow_meta(*_args, **_kwargs):
                _time.sleep(0.5)
                return (True, [{"id": 1, "name": "IT / Dev"}], [{"id": 1, "name": "Lunch"}], {})

            self.mock_api.fetch_shift_meta.side_effect = slow_meta
            t0 = _time.monotonic()
            dash = VaaniDashboard(
                config=self.config,
                state_machine=self.sm,
                syncer=self.syncer,
                queue=self.queue,
                auth_manager=self.auth,
                root=root,
            )
            elapsed = _time.monotonic() - t0
            self.assertLess(elapsed, 0.35, "Dashboard init must not block on shift metadata HTTP request")
            dash._destroy_on_main_thread()
        finally:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
