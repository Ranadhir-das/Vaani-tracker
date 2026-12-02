"""Unit and UI tests for Desktop Tracker Work Reports, Projects, and Early Shift End workflows."""

from datetime import date, timedelta
from pathlib import Path
import tkinter as tk
from unittest.mock import MagicMock, patch

from PIL import Image
import pytest

from vaani_tracker.client.api import VaaniApiClient
from vaani_tracker.client.auth import DeviceAuthManager
from vaani_tracker.config import TrackerConfig
from vaani_tracker.constants import ShiftStatus
from vaani_tracker.core.state_machine import TrackingStateMachine
from vaani_tracker.core.work_report import (
    encode_work_photo_base64,
    extract_api_error_message,
    format_minutes_to_duration,
    validate_daily_work_report,
    validate_project_work_entries,
)
from vaani_tracker.models import ShiftInfo
from vaani_tracker.privacy import PrivacyViolationError
from vaani_tracker.storage.queue import ActivityQueue
from vaani_tracker.ui.dashboard import VaaniDashboard


class TestWorkReportValidationAndHelpers:
    def test_daily_work_report_validation(self):
        ok, payload, err = validate_daily_work_report(
            notes="Completed 35 calls and updated follow-up notes.",
            raw_links="https://vaaniapp.co.in/leads/\nhttp://example.com/sheet",
            report_date="2026-12-02",
        )
        assert ok is True
        assert err == ""
        assert payload["date"] == "2026-12-02"
        assert len(payload["work_links"]) == 2

        ok_empty, _, err_empty = validate_daily_work_report(notes="   ")
        assert ok_empty is False
        assert "summary" in err_empty.lower()

        ok_bad_link, _, err_bad_link = validate_daily_work_report(
            notes="Did work",
            raw_links="ftp://bad.example/file",
        )
        assert ok_bad_link is False
        assert "http://" in err_bad_link

    def test_project_work_entries_validation_and_uuid_preservation(self):
        fixed_uuid = "11111111-2222-4333-8444-555555555555"
        due = (date.today() + timedelta(days=3)).isoformat()
        ok, payload, err = validate_project_work_entries(
            entries=[
                {
                    "client_entry_id": fixed_uuid,
                    "project_id": 12,
                    "project_name": "CRM Mobile Release",
                    "hours": "2",
                    "minutes": "30",
                    "status": "In Progress",
                    "expected_completion_date": due,
                    "notes": "Shipped desktop work report UI",
                    "reference_link": "https://vaaniapp.co.in/app/",
                }
            ],
            report_date="2026-12-02",
        )
        assert ok is True
        assert err == ""
        item = payload["project_reports"][0]
        assert item["client_entry_id"] == fixed_uuid
        assert item["entry_id"] == fixed_uuid
        assert item["duration_minutes"] == 150
        assert item["duration"] == "2h 30m"
        assert item["expected_completion_date"] == due

        # Completed entries do not require expected_completion_date
        ok_comp, payload_comp, _ = validate_project_work_entries(
            entries=[
                {
                    "project_name": "Hotfix",
                    "hours": "0",
                    "minutes": "45",
                    "status": "Completed",
                    "expected_completion_date": "",
                    "notes": "Done",
                }
            ],
            report_date="2026-12-02",
        )
        assert ok_comp is True
        assert payload_comp["project_reports"][0]["expected_completion_date"] == ""

        # In Progress without expected_completion_date fails cleanly
        ok_missing, _, err_missing = validate_project_work_entries(
            entries=[
                {
                    "project_name": "Portal",
                    "hours": "1",
                    "minutes": "0",
                    "status": "In Progress",
                    "expected_completion_date": "",
                }
            ]
        )
        assert ok_missing is False
        assert "Expected completion date" in err_missing

    def test_encode_work_photo_base64_compresses_image(self, tmp_path: Path):
        img_path = tmp_path / "proof.png"
        Image.new("RGBA", (640, 480), (79, 70, 229, 255)).save(img_path, format="PNG")
        ok, b64, err = encode_work_photo_base64(img_path)
        assert ok is True
        assert err == ""
        assert len(b64) > 100

    def test_format_minutes_and_error_extraction(self):
        assert format_minutes_to_duration(150) == "2h 30m"
        assert format_minutes_to_duration(60) == "1h"
        assert format_minutes_to_duration(25) == "25m"
        assert extract_api_error_message({"detail": "Reports cannot be dated in the future."}) == "Reports cannot be dated in the future."
        assert "notes" in extract_api_error_message({"notes": ["Required."]})


class TestWorkReportApiClientAndPrivacy:
    def test_parse_shift_payload_populates_role_and_report_status(self):
        shift = VaaniApiClient._parse_shift_payload(
            {
                "has_active_session": True,
                "session": {"id": 42, "status": "ACTIVE", "net_seconds": 3600, "break_seconds": 300},
                "employee_role": "IT",
                "employee_role_label": "IT",
                "is_project_worker": True,
                "today_work_report": {"submitted": True, "id": 99},
            }
        )
        assert shift.employee_role == "IT"
        assert shift.is_project_worker is True
        assert shift.today_work_report_submitted is True
        assert shift.today_work_report_id == 99

    def test_submit_work_report_allows_links_while_telemetry_still_blocks_urls(self):
        client = VaaniApiClient("https://vaaniapp.co.in")

        # 1. Telemetry endpoint MUST STILL raise PrivacyViolationError on URLs
        with pytest.raises(PrivacyViolationError):
            client._make_request(
                "/api/v1/desktop-tracker/sync/",
                method="POST",
                data={"buckets": [{"app": "https://secret.example"}]},
            )

        # 2. User-submitted work report cleanly permits work_links / reference_link
        with patch.object(client, "_make_request", return_value=(201, {"id": 15, "message": "Saved"})) as mock_req:
            ok, resp = client.submit_work_report(
                "dev-1",
                "vdt_token",
                {"date": "2026-12-02", "notes": "Finished task", "work_links": ["https://vaaniapp.co.in/leads/"]},
            )
            assert ok is True
            assert resp["id"] == 15
            _, kwargs = mock_req.call_args
            assert kwargs["audit_telemetry"] is False

    def test_early_end_request_endpoint(self):
        client = VaaniApiClient("https://vaaniapp.co.in")
        with patch.object(client, "_make_request", return_value=(201, {"detail": "Submitted"})) as mock_req:
            ok, data = client.submit_early_end_request("dev-1", "vdt_tok", reason="Family appointment approved", session_id=77)
            assert ok is True
            assert mock_req.call_args[0][0] == "/api/v1/desktop-tracker/shift/early-end-request/"
            assert mock_req.call_args[1]["data"]["request_type"] == "EARLY_SHIFT_END"
            assert mock_req.call_args[1]["data"]["session_id"] == 77


class TestWorkReportDashboardUI:
    def _make_dashboard(self, tmp_path: Path, *, is_project_worker: bool, report_submitted: bool):
        cfg = TrackerConfig(
            data_dir=tmp_path,
            backend_url="https://vaaniapp.co.in",
            auth_token="vdt_test_tok",
            registered_employee_id=10,
            registered_employee_name="Test Employee",
            device_uuid="dev-ui-test",
            theme="light",
        )
        queue = ActivityQueue(tmp_path / "events.db")
        auth = DeviceAuthManager(cfg, queue)
        idle = MagicMock()
        idle.get_idle_seconds.return_value = 0.0
        session_not = MagicMock()
        session_not.is_locked = False
        power_not = MagicMock()
        power_not.is_sleeping = False
        sm = TrackingStateMachine(idle, session_not, power_not)
        sm.update_shift_status(
            ShiftInfo(
                session_id=501,
                status=ShiftStatus.ACTIVE,
                employee_role="IT" if is_project_worker else "CALLER",
                employee_role_label="IT" if is_project_worker else "Caller",
                is_project_worker=is_project_worker,
                today_work_report_submitted=report_submitted,
            )
        )
        mock_api = MagicMock()
        mock_api.fetch_shift_meta.return_value = (False, [], [], {"error": "OFFLINE"})
        mock_api.fetch_work_reports.return_value = (
            True,
            {
                "date": "2026-12-02",
                "role": "IT" if is_project_worker else "CALLER",
                "role_label": "IT" if is_project_worker else "Caller",
                "is_project_worker": is_project_worker,
                "today_report": None,
                "recent_reports": [],
                "projects": [
                    {
                        "id": 7,
                        "title": "Desktop Work Report",
                        "description": "Phone-free desktop report",
                        "status": "IN_PROGRESS",
                        "status_display": "In progress",
                        "priority": "HIGH",
                        "priority_display": "High",
                        "due_date": "2026-12-10",
                        "is_overdue": False,
                        "can_request_completion": True,
                        "can_request_due_date_extension": True,
                        "pending_due_date_request": None,
                    }
                ]
                if is_project_worker
                else [],
                "attendance_requests": [],
            },
        )
        syncer = MagicMock()
        syncer.api_client = mock_api
        syncer.is_online = True
        syncer.last_sync_at = None

        root = tk.Tk()
        root.withdraw()
        dash = VaaniDashboard(
            config=cfg,
            state_machine=sm,
            syncer=syncer,
            queue=queue,
            auth_manager=auth,
            root=root,
        )
        return root, dash, mock_api

    def test_work_report_tab_renders_for_both_roles_and_themes(self, tmp_path: Path):
        for is_proj in (False, True):
            sub_dir = tmp_path / ("it" if is_proj else "caller")
            sub_dir.mkdir()
            root, dash, _ = self._make_dashboard(sub_dir, is_project_worker=is_proj, report_submitted=False)
            try:
                # Inject workspace directly to test deterministic rendering
                dash.work_report_panel.workspace = dash.syncer.api_client.fetch_work_reports.return_value[1]
                dash.show_view("work_report")
                assert dash._current_tab == "work_report"

                if is_proj:
                    assert hasattr(dash.work_report_panel, "btn_submit_projects")
                    dash.work_report_panel.subtab = "projects"
                    dash.show_view("work_report")
                else:
                    assert hasattr(dash.work_report_panel, "btn_submit_daily")

                # Switch to history subtab and toggle Dark theme cleanly
                dash.work_report_panel.subtab = "history"
                dash.show_view("work_report")
                dash.toggle_theme()
                assert dash._theme_name == "dark"
                assert dash._current_tab == "work_report"
                dash._destroy_on_main_thread()
            finally:
                try:
                    root.destroy()
                except Exception:
                    pass

    def test_end_shift_nudges_to_work_report_when_not_submitted(self, tmp_path: Path):
        root, dash, _ = self._make_dashboard(tmp_path, is_project_worker=False, report_submitted=False)
        try:
            dash.work_report_panel.workspace = dash.syncer.api_client.fetch_work_reports.return_value[1]
            with patch("vaani_tracker.ui.dashboard.messagebox.askyesnocancel", return_value=True):
                dash._on_end_shift_click()
            assert dash._current_tab == "work_report"
            dash._destroy_on_main_thread()
        finally:
            try:
                root.destroy()
            except Exception:
                pass
