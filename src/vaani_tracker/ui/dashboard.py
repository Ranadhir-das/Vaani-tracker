"""Modern desktop dashboard interface for Vaani Desktop Tracker."""

from datetime import datetime, timezone
import logging
import os
import platform
import subprocess
import sys
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Callable

import tkinter as tk
from tkinter import ttk, messagebox
from PIL import Image, ImageTk

from ..config import TrackerConfig, normalize_and_validate_backend_url
from ..constants import TrackerState, ShiftStatus, SyncStatus, APP_VERSION
from ..core.state_machine import TrackingStateMachine
from ..core.syncer import BackgroundSyncer
from ..models import ShiftInfo
from ..storage.queue import ActivityQueue
from ..client.auth import DeviceAuthManager
from .dpi import (
    bind_dynamic_wraplength,
    fit_and_center_window,
    make_scrollable_frame,
    scale_px,
)
from .icons import get_asset_path, STATE_COLORS
from .work_report_panel import WorkReportPanel, open_early_end_request_dialog
from ..core.work_report import extract_api_error_message
from ..windows.win32 import (
    MSIX_STARTUP_TASK_ID,
    get_msix_package_family_name,
    is_running_as_msix,
)
from .summary import format_duration

logger = logging.getLogger(__name__)

# Legacy color constants (retained for backwards compatibility with ViewModel & tests)
BG_DARK = "#0f172a"
BG_CARD = "#1e293b"
BG_CARD_HOVER = "#273549"
BG_SIDEBAR = "#0b1120"
TEXT_MAIN = "#f8fafc"
TEXT_MUTED = "#94a3b8"
TEXT_DARK = "#64748b"
BORDER_COLOR = "#334155"
ACCENT = "#4f46e5"
ACCENT_LIGHT = "#6366f1"
ACCENT_HOVER = "#4338ca"
COLOR_SUCCESS = "#059669"
COLOR_WARNING = "#d97706"
COLOR_DANGER = "#e11d48"
COLOR_PURPLE = "#7c3aed"
COLOR_BLUE = "#0284c7"

# Dual Theme Palettes (Light default matching Vaani CRM + Optional Dark theme)
THEMES: Dict[str, Dict[str, str]] = {
    "light": {
        "bg_app": "#f4f6fb",
        "bg_header": "#ffffff",
        "bg_sidebar": "#ffffff",
        "bg_card": "#ffffff",
        "bg_card_hover": "#eef2ff",
        "bg_input": "#f8fafc",
        "bg_pill": "#f1f5f9",
        "bg_subtle": "#f8fafc",
        "border": "#e2e8f0",
        "text_main": "#0f172a",
        "text_muted": "#475569",
        "text_subtle": "#64748b",
        "accent": "#4f46e5",
        "accent_hover": "#4338ca",
        "accent_soft": "#eef2ff",
        "accent_text": "#4338ca",
        "success": "#059669",
        "success_bg": "#ecfdf5",
        "success_fg": "#047857",
        "warning": "#d97706",
        "warning_bg": "#fffbeb",
        "warning_fg": "#b45309",
        "danger": "#e11d48",
        "danger_hover": "#be123c",
        "danger_bg": "#fff1f2",
        "danger_fg": "#be123c",
        "purple": "#7c3aed",
        "purple_hover": "#6d28d9",
        "purple_bg": "#f5f3ff",
        "purple_fg": "#6d28d9",
        "blue": "#0284c7",
        "blue_bg": "#eff6ff",
        "blue_fg": "#1d4ed8",
        "tree_selected_bg": "#e0e7ff",
        "tree_selected_fg": "#1e1b4b",
        "progress_track": "#e2e8f0",
    },
    "dark": {
        "bg_app": "#0f172a",
        "bg_header": "#0b1120",
        "bg_sidebar": "#0b1120",
        "bg_card": "#1e293b",
        "bg_card_hover": "#273549",
        "bg_input": "#0f172a",
        "bg_pill": "#1e293b",
        "bg_subtle": "#111827",
        "border": "#334155",
        "text_main": "#f8fafc",
        "text_muted": "#cbd5e1",
        "text_subtle": "#94a3b8",
        "accent": "#6366f1",
        "accent_hover": "#4f46e5",
        "accent_soft": "#1e293b",
        "accent_text": "#a5b4fc",
        "success": "#10b981",
        "success_bg": "#064e3b",
        "success_fg": "#6ee7b7",
        "warning": "#f59e0b",
        "warning_bg": "#451a03",
        "warning_fg": "#fcd34d",
        "danger": "#f43f5e",
        "danger_hover": "#e11d48",
        "danger_bg": "#4c0519",
        "danger_fg": "#fda4af",
        "purple": "#8b5cf6",
        "purple_hover": "#7c3aed",
        "purple_bg": "#3b0764",
        "purple_fg": "#d8b4fe",
        "blue": "#38bdf8",
        "blue_bg": "#172554",
        "blue_fg": "#93c5fd",
        "tree_selected_bg": "#312e81",
        "tree_selected_fg": "#f8fafc",
        "progress_track": "#0f172a",
    },
}


def is_run_on_startup_enabled() -> bool:
    """Checks if VaaniTracker is configured to launch at Windows sign-in.

    When running as an MSIX / Microsoft Store package, inspects the native
    windows.startupTask state rather than HKCU\\...\\Run.
    """
    if os.name != "nt":
        return False
    try:
        import winreg
        if is_running_as_msix():
            pfn = get_msix_package_family_name()
            if not pfn:
                return True
            task_key = (
                rf"Software\Classes\Local Settings\Software\Microsoft\Windows"
                rf"\CurrentVersion\AppModel\SystemAppData\{pfn}\{MSIX_STARTUP_TASK_ID}"
            )
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, task_key, 0, winreg.KEY_READ) as key:
                    state, _ = winreg.QueryValueEx(key, "State")
                    # StartupTaskState: 0=Disabled, 1=DisabledByUser, 2=Enabled, 3=DisabledByPolicy, 4=EnabledByPolicy
                    return int(state) in (2, 4)
            except FileNotFoundError:
                # Manifest declares Enabled="true"; key is only created after Windows records state
                return True

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, "VaaniTracker")
            return True
    except Exception:
        return False


def set_run_on_startup(enabled: bool) -> bool:
    """Enables or disables automatic startup in Windows user registry.

    When running as an MSIX package, Windows manages startup natively via the
    declared windows.startupTask extension (Settings -> Apps -> Startup), so
    we intentionally avoid writing virtualized HKCU\\...\\Run keys.
    """
    if os.name != "nt":
        return False
    if is_running_as_msix():
        logger.debug("Running inside MSIX package; Windows Startup Apps manages startupTask natively.")
        return False
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                target_exe = sys.executable
                if not getattr(sys, "frozen", False):
                    # In dev mode, point to python executable running main
                    target_exe = f'"{sys.executable}" -m vaani_tracker'
                else:
                    target_exe = f'"{target_exe}"'
                winreg.SetValueEx(key, "VaaniTracker", 0, winreg.REG_SZ, target_exe)
            else:
                try:
                    winreg.DeleteValue(key, "VaaniTracker")
                except FileNotFoundError:
                    pass
        return True
    except Exception as e:
        logger.error(f"Failed to update Windows startup registry: {e}")
        return False


class DashboardViewModel:
    """Pure logic view model computing dashboard representations for UI rendering and tests."""

    def __init__(
        self,
        config: TrackerConfig,
        state_machine: TrackingStateMachine,
        syncer: BackgroundSyncer,
        queue: ActivityQueue,
        auth_manager: DeviceAuthManager,
    ):
        self.config = config
        self.state_machine = state_machine
        self.syncer = syncer
        self.queue = queue
        self.auth_manager = auth_manager

    @staticmethod
    def mask_token(token: Optional[str]) -> str:
        """Masks auth tokens to protect credentials in UI and diagnostics."""
        if not token:
            return "None"
        if len(token) <= 8:
            return "***"
        return f"{token[:6]}...***"

    def get_header_data(self) -> Dict[str, Any]:
        """Returns header summary data: employee info, current state, and sync badge."""
        auth_id = self.auth_manager.get_authenticated_employee_id()
        if auth_id:
            emp = self.auth_manager.get_bound_employee()
            emp_name = emp.get("employee_name") or "Employee"
            emp_id = auth_id
            emp_email = emp.get("employee_email") or "—"
            pending_count = self.queue.get_pending_count(employee_id=auth_id)
            is_synced = (pending_count == 0)
            sync_text = "All synced" if is_synced else f"{pending_count} pending sync"
        else:
            emp_name = "Not Paired"
            emp_id = "—"
            emp_email = "—"
            pending_count = 0
            is_synced = True
            sync_text = "Not paired"

        state = self.state_machine.current_state
        state_color_tuple = STATE_COLORS.get(state, (148, 163, 184))
        state_hex = f"#{state_color_tuple[0]:02x}{state_color_tuple[1]:02x}{state_color_tuple[2]:02x}"

        shift = self.state_machine.shift_info
        shift_status = shift.status.value if hasattr(shift.status, "value") else str(shift.status)

        return {
            "employee_name": emp_name,
            "employee_id": emp_id,
            "employee_email": emp_email,
            "device_uuid": self.config.device_uuid,
            "state": state,
            "state_label": state.value,
            "state_color": state_hex,
            "shift_status": shift_status,
            "current_break_name": shift.current_break_name or "",
            "pending_count": pending_count,
            "is_synced": is_synced,
            "sync_status_text": sync_text,
        }

    def get_kpi_cards(self) -> List[Dict[str, Any]]:
        """Computes data for 6 metric KPI cards for the Overview panel."""
        auth_id = self.auth_manager.get_authenticated_employee_id()
        # Calculate local calendar day start boundary converted to UTC
        local_now = datetime.now().astimezone()
        local_today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_iso = local_today_start.astimezone(timezone.utc).isoformat()

        if auth_id:
            stats = self.queue.get_summary_stats(today_start_iso, employee_id=auth_id)
            pending_count = self.queue.get_pending_count(employee_id=auth_id)
            active_secs = stats.get("total_active_seconds", 0)
            idle_secs = stats.get("total_idle_seconds", 0)
        else:
            stats = {}
            pending_count = 0
            active_secs = 0
            idle_secs = 0

        shift = self.state_machine.shift_info
        state = self.state_machine.current_state
        break_secs = shift.break_seconds

        # Format KPI cards
        cards = [
            {
                "title": "Active Work Time",
                "value": format_duration(active_secs),
                "subtext": "Keyboard & mouse active today",
                "color": COLOR_SUCCESS,
                "icon": "⚡",
            },
            {
                "title": "Idle Time",
                "value": format_duration(idle_secs),
                "subtext": "Away from keyboard (>60s)",
                "color": COLOR_WARNING,
                "icon": "⏳",
            },
            {
                "title": "Break Time",
                "value": format_duration(break_secs),
                "subtext": shift.current_break_name or "Official shift breaks",
                "color": COLOR_PURPLE,
                "icon": "☕",
            },
            {
                "title": "Current State",
                "value": state.value,
                "subtext": f"Shift: {shift.status.value}",
                "color": ACCENT,
                "icon": "🎯",
            },
            {
                "title": "Pending Sync",
                "value": str(pending_count),
                "subtext": "Buckets queued locally" if pending_count > 0 else "Up to date with server",
                "color": COLOR_WARNING if pending_count > 0 else COLOR_SUCCESS,
                "icon": "☁",
            },
            {
                "title": "Workstation Status",
                "value": "Locked" if self.state_machine.session_notifier.is_locked else "Unlocked",
                "subtext": "System sleep: Active" if self.state_machine.power_notifier.is_sleeping else "System awake",
                "color": COLOR_BLUE if self.state_machine.session_notifier.is_locked else COLOR_SUCCESS,
                "icon": "🔒",
            },
        ]
        return cards

    def get_timeline_intervals(self, limit: int = 40) -> List[Dict[str, Any]]:
        """Returns recent activity buckets for the Activity Timeline panel."""
        auth_id = self.auth_manager.get_authenticated_employee_id()
        if auth_id:
            buckets = self.queue.get_recent_buckets(limit=limit, employee_id=auth_id)
        else:
            buckets = []
        items = []
        for b in buckets:
            # Parse start time and convert UTC to workstation local timezone
            try:
                dt_start = datetime.fromisoformat(b.bucket_start.replace("Z", "+00:00"))
                if dt_start.tzinfo is None:
                    dt_start = dt_start.replace(tzinfo=timezone.utc)
                start_str = dt_start.astimezone().strftime("%H:%M:%S")
            except Exception:
                start_str = b.bucket_start

            # Parse end time and convert UTC to workstation local timezone
            try:
                dt_end = datetime.fromisoformat(b.bucket_end.replace("Z", "+00:00"))
                if dt_end.tzinfo is None:
                    dt_end = dt_end.replace(tzinfo=timezone.utc)
                end_str = dt_end.astimezone().strftime("%H:%M:%S")
            except Exception:
                end_str = b.bucket_end

            top_app = "—"
            if b.app_usages:
                top_app = max(b.app_usages, key=lambda a: a.duration_seconds).process_name

            items.append({
                "bucket_id": b.bucket_id,
                "time_range": f"{start_str} - {end_str}",
                "state": b.state.value if hasattr(b.state, "value") else str(b.state),
                "active_seconds": b.active_seconds,
                "idle_seconds": b.idle_seconds,
                "active_str": f"{b.active_seconds}s",
                "idle_str": f"{b.idle_seconds}s",
                "top_app": top_app,
                "sync_status": b.sync_status.value if hasattr(b.sync_status, "value") else str(b.sync_status),
            })
        return items

    def get_app_usage(self) -> List[Tuple[str, str, int, int]]:
        """Returns sorted list of (process_name, duration_formatted, percentage, duration_seconds)."""
        auth_id = self.auth_manager.get_authenticated_employee_id()
        if not auth_id:
            return []

        # Calculate local calendar day start boundary converted to UTC
        local_now = datetime.now().astimezone()
        local_today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_iso = local_today_start.astimezone(timezone.utc).isoformat()
        stats = self.queue.get_summary_stats(today_start_iso, employee_id=auth_id)
        total_active = max(1, stats.get("total_active_seconds", 0))

        app_breakdown = stats.get("app_breakdown", {})
        sorted_apps = sorted(app_breakdown.items(), key=lambda x: x[1], reverse=True)

        results = []
        for proc, dur in sorted_apps:
            dur_str = format_duration(dur)
            pct = min(100, int((dur / total_active) * 100))
            results.append((proc, dur_str, pct, dur))
        return results

    def get_device_account(self) -> Dict[str, Any]:
        """Returns complete device, workstation, and employee binding parameters."""
        auth_id = self.auth_manager.get_authenticated_employee_id()
        if auth_id:
            emp = self.auth_manager.get_bound_employee()
            emp_id = auth_id
            emp_name = emp.get("employee_name") or "Employee"
            emp_email = emp.get("employee_email") or "—"
        else:
            emp_id = "—"
            emp_name = "Not Paired"
            emp_email = "—"

        return {
            "machine_name": platform.node(),
            "os_version": f"{platform.system()} {platform.release()} ({platform.version()})",
            "device_uuid": self.config.device_uuid,
            "client_version": APP_VERSION,
            "backend_url": self.config.backend_url,
            "employee_id": emp_id,
            "employee_name": emp_name,
            "employee_email": emp_email,
            "auth_token_masked": self.mask_token(self.auth_manager.get_token()),
            "data_dir": str(self.config.data_dir),
            "db_path": str(self.config.db_path),
            "log_path": str(self.config.log_path),
            "is_authenticated": self.auth_manager.is_authenticated(),
        }

    def get_diagnostics(self) -> Dict[str, Any]:
        """Compiles technical diagnostic information for debugging."""
        db_size_bytes = 0
        if self.config.db_path.exists():
            try:
                db_size_bytes = self.config.db_path.stat().st_size
            except Exception:
                pass

        auth_id = self.auth_manager.get_authenticated_employee_id()
        quarantine = self.queue.get_quarantine_diagnostics()
        diag_counts = self.queue.get_device_diagnostic_counts()
        total_buckets = diag_counts.get("total", 0)

        if auth_id:
            pending_buckets = self.queue.get_pending_count(employee_id=auth_id)
        else:
            pending_buckets = 0

        return {
            "database_size_kb": round(db_size_bytes / 1024, 2),
            "total_buckets": total_buckets,
            "pending_buckets": pending_buckets,
            "synced_buckets": diag_counts.get(SyncStatus.SYNCED.value, 0),
            "orphaned_buckets": quarantine.get("orphaned_count", 0),
            "dead_letter_buckets": quarantine.get("dead_letter_count", 0),
            "is_locked": self.state_machine.session_notifier.is_locked,
            "is_sleeping": self.state_machine.power_notifier.is_sleeping,
            "current_state": self.state_machine.current_state.value,
            "idle_threshold_seconds": self.config.idle_threshold_seconds,
            "sync_interval_seconds": self.config.sync_interval_seconds,
            "track_apps": self.config.track_apps,
            "log_level": self.config.log_level,
            "run_on_startup": is_run_on_startup_enabled(),
        }

    def get_recent_logs(self, max_lines: int = 150) -> str:
        """Reads recent lines from log file, masking any sensitive tokens."""
        if not self.config.log_path.exists():
            return "No log entries recorded yet."

        try:
            with open(self.config.log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                recent = lines[-max_lines:]
                # Mask tokens if present in logs
                clean_lines = []
                for line in recent:
                    if "token" in line.lower() and "vdt_" in line:
                        # Mask token sequence
                        parts = line.split("vdt_")
                        masked_line = parts[0] + "vdt_***"
                        clean_lines.append(masked_line)
                    else:
                        clean_lines.append(line)
                return "".join(clean_lines)
        except Exception as e:
            return f"Error reading log file: {e}"

    def get_shift_metadata(self, refresh: bool = False) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fetches and caches shift categories and break reasons from backend."""
        if (
            not refresh
            and hasattr(self, "_cached_categories")
            and hasattr(self, "_cached_break_reasons")
            and (self._cached_categories or self._cached_break_reasons)
        ):
            return list(self._cached_categories), list(self._cached_break_reasons)

        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token or not self.syncer or not hasattr(self.syncer, "api_client"):
            return (
                list(getattr(self, "_cached_categories", [])),
                list(getattr(self, "_cached_break_reasons", [])),
            )
        try:
            res = self.syncer.api_client.fetch_shift_meta(self.config.device_uuid, token)
            if isinstance(res, tuple) and len(res) == 4:
                ok, cats, breaks, _ = res
                if ok and isinstance(cats, list) and isinstance(breaks, list):
                    self._cached_categories = list(cats)
                    self._cached_break_reasons = list(breaks)
                    return list(cats), list(breaks)
        except Exception:
            pass
        return (
            list(getattr(self, "_cached_categories", [])),
            list(getattr(self, "_cached_break_reasons", [])),
        )

    def get_break_reason_by_id(
        self, break_reason_id: int, refresh: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Looks up a break reason dictionary from shift metadata by ID."""
        _, breaks = self.get_shift_metadata(refresh=refresh)
        for b in breaks:
            if isinstance(b, dict) and b.get("id") is not None:
                try:
                    if int(b["id"]) == int(break_reason_id):
                        return dict(b)
                except (ValueError, TypeError):
                    continue
        return None

    @staticmethod
    def validate_break_note(note: Optional[str], requires_note: bool = False) -> Tuple[bool, str, str]:
        """Validates a break note against CRM requirements.

        Returns (is_valid, cleaned_note, error_message).
        Never logs the note content.
        """
        raw = "" if note is None else str(note)
        cleaned = raw.strip()
        if requires_note and not cleaned:
            return False, "", "Please enter a short note for this break reason."
        if len(cleaned) > 255:
            return False, "", "Break note cannot exceed 255 characters."
        return True, cleaned, ""

    def start_shift(self, category_id: Optional[int] = None, note: str = "") -> Tuple[bool, str]:
        token = self.auth_manager.get_token()
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, shift, extra = self.syncer.api_client.start_shift(
            device_uuid=self.config.device_uuid,
            token=token,
            category_id=category_id,
            note=note,
        )
        if ok:
            self.state_machine.update_shift_status(shift)
            return True, "Shift started successfully."
        return False, extra.get("message") or extra.get("error") or "Failed to start shift."

    def pause_shift(
        self,
        break_reason_id: int,
        note: str = "",
        enforce_metadata: bool = False,
    ) -> Tuple[bool, str]:
        token = self.auth_manager.get_token()
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."

        requires_note = False
        cached_breaks = getattr(self, "_cached_break_reasons", None)
        if enforce_metadata or cached_breaks is not None:
            brk_meta = self.get_break_reason_by_id(break_reason_id)
            if brk_meta is not None:
                requires_note = bool(brk_meta.get("requires_note", False))
            elif enforce_metadata:
                # Refresh once before rejecting unknown break_reason_id
                brk_meta = self.get_break_reason_by_id(break_reason_id, refresh=True)
                if brk_meta is None:
                    return False, "Selected break reason is not available in server metadata."
                requires_note = bool(brk_meta.get("requires_note", False))

        valid_note, cleaned_note, err_msg = self.validate_break_note(note, requires_note=requires_note)
        if not valid_note:
            return False, err_msg

        ok, shift, extra = self.syncer.api_client.pause_shift(
            device_uuid=self.config.device_uuid,
            token=token,
            break_reason_id=break_reason_id,
            note=cleaned_note,
        )
        if ok:
            self.state_machine.update_shift_status(shift)
            return True, f"Shift paused on break: {shift.current_break_name or 'Break'}."

        if extra.get("error") in ("NOTE_REQUIRED", "INVALID_BREAK_REASON"):
            self.get_shift_metadata(refresh=True)
        return False, extra.get("message") or extra.get("error") or "Failed to pause shift."

    def resume_shift(self, category_id: Optional[int] = None, note: str = "") -> Tuple[bool, str]:
        token = self.auth_manager.get_token()
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, shift, extra = self.syncer.api_client.resume_shift(
            device_uuid=self.config.device_uuid,
            token=token,
            category_id=category_id,
            note=note,
        )
        if ok:
            self.state_machine.update_shift_status(shift)
            return True, "Shift resumed successfully."
        return False, extra.get("message") or extra.get("error") or "Failed to resume shift."

    def end_shift(self, note: str = "", force_early: bool = False) -> Tuple[bool, str]:
        self._last_end_shift_extra: Dict[str, Any] = {}
        token = self.auth_manager.get_token()
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, shift, extra = self.syncer.api_client.end_shift(
            device_uuid=self.config.device_uuid,
            token=token,
            note=note,
            force_early=force_early,
        )
        self._last_end_shift_extra = dict(extra or {})
        if ok:
            self.state_machine.update_shift_status(shift)
            if hasattr(self.syncer, "trigger_immediate_sync"):
                try:
                    self.syncer.trigger_immediate_sync()
                except Exception:
                    pass
            return True, "Shift ended successfully."
        return False, extra.get("message") or extra.get("error") or "Failed to end shift."

    def get_last_end_shift_extra(self) -> Dict[str, Any]:
        return dict(getattr(self, "_last_end_shift_extra", {}) or {})

    def logout(
        self,
        aggregator: Optional[Any] = None,
        reason: str = "Employee logged out from desktop tracker",
    ) -> Tuple[bool, str]:
        """Logs out cleanly matching Vaani mobile APK semantics.

        - Flushes any in-progress activity bucket and attempts a bounded sync before revoking token.
        - Calls backend /logout/ (falling back to /device/revoke/) so server revokes token & logs AuditEvent.
        - Does NOT silently close an active WorkSession (shift start/end are explicit; forgotten shifts auto-end at 12:00 AM).
        - Halts local tracking state and clears DPAPI credentials.
        """
        if aggregator is not None and hasattr(aggregator, "close_current_bucket"):
            try:
                aggregator.close_current_bucket()
            except Exception as e:
                logger.debug(f"Best-effort bucket flush before logout skipped: {e}")

        if self.syncer is not None and hasattr(self.syncer, "sync_pending_now"):
            try:
                self.syncer.sync_pending_now()
            except Exception as e:
                logger.debug(f"Best-effort sync before logout skipped: {e}")

        token = self.auth_manager.get_token() if self.auth_manager else None
        device_uuid = self.config.device_uuid
        if token and self.syncer and hasattr(self.syncer, "api_client"):
            api = self.syncer.api_client
            try:
                if hasattr(api, "logout_device"):
                    api.logout_device(device_uuid, token, reason=reason)
                elif hasattr(api, "revoke_device"):
                    api.revoke_device(device_uuid, token, reason=reason)
            except Exception as e:
                logger.debug(f"Best-effort server logout skipped: {e}")

        if self.state_machine:
            self.state_machine.update_shift_status(ShiftInfo())
            self.state_machine.set_connected(False)

        if self.auth_manager:
            self.auth_manager.clear_credentials()

        return True, "Logged out successfully."

    # ------------------------------------------------------------------
    # Work Report, Projects & Early Shift End ViewModel Methods
    # ------------------------------------------------------------------

    def fetch_work_reports_workspace(self) -> Tuple[bool, Any]:
        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, data = self.syncer.api_client.fetch_work_reports(self.config.device_uuid, token)
        if ok:
            return True, data
        return False, extract_api_error_message(data, "Could not load work reports.")

    def submit_work_report(self, payload: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token:
            return False, "Device is not authenticated.", {}
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available.", {}
        ok, data = self.syncer.api_client.submit_work_report(self.config.device_uuid, token, payload)
        if ok:
            shift = getattr(self.state_machine, "shift_info", None)
            if shift is not None:
                shift.today_work_report_submitted = True
                if data.get("id") is not None:
                    shift.today_work_report_id = data.get("id")
            return True, str(data.get("message") or "Work report saved successfully."), data
        return False, extract_api_error_message(data, "Failed to submit work report."), data

    def create_project(self, payload: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token:
            return False, "Device is not authenticated.", {}
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available.", {}
        ok, data = self.syncer.api_client.create_project(self.config.device_uuid, token, payload)
        if ok:
            return True, f"Project '{data.get('title', '')}' created successfully.", data
        return False, extract_api_error_message(data, "Failed to create project."), data

    def request_project_completion(self, project_id: int) -> Tuple[bool, str]:
        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, data = self.syncer.api_client.request_project_completion(self.config.device_uuid, token, project_id)
        if ok:
            return True, str(data.get("detail") or "Completion review requested.")
        return False, extract_api_error_message(data, "Could not request completion.")

    def request_project_due_date_extension(self, project_id: int, requested_due_date: str, reason: str) -> Tuple[bool, str]:
        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, data = self.syncer.api_client.request_project_due_date_extension(
            self.config.device_uuid,
            token,
            project_id,
            requested_due_date,
            reason,
        )
        if ok:
            return True, str(data.get("detail") or "Due-date extension request submitted.")
        return False, extract_api_error_message(data, "Could not request due-date extension.")

    def submit_early_end_request(self, reason: str, session_id: Optional[int] = None) -> Tuple[bool, str]:
        token = self.auth_manager.get_token() if self.auth_manager else None
        if not token:
            return False, "Device is not authenticated."
        if not self.syncer or not hasattr(self.syncer, "api_client"):
            return False, "API client is not available."
        ok, data = self.syncer.api_client.submit_early_end_request(
            device_uuid=self.config.device_uuid,
            token=token,
            reason=reason,
            session_id=session_id,
        )
        if ok:
            return True, str(data.get("detail") or "Early shift end request submitted for admin approval.")
        return False, extract_api_error_message(data, "Could not submit early shift end request.")


class VaaniDashboard:
    """Tkinter/ttk desktop GUI dashboard application."""

    def __init__(
        self,
        config: TrackerConfig,
        state_machine: TrackingStateMachine,
        syncer: BackgroundSyncer,
        queue: ActivityQueue,
        auth_manager: DeviceAuthManager,
        on_exit: Optional[Callable[[], None]] = None,
        on_logout: Optional[Callable[[], None]] = None,
        root: Optional[tk.Tk] = None,
        aggregator: Optional[Any] = None,
    ):
        self.config = config
        self.state_machine = state_machine
        self.syncer = syncer
        self.queue = queue
        self.auth_manager = auth_manager
        self.on_exit = on_exit
        self.on_logout = on_logout
        self.aggregator = aggregator

        self.vm = DashboardViewModel(
            config=config,
            state_machine=state_machine,
            syncer=syncer,
            queue=queue,
            auth_manager=auth_manager,
        )

        self._is_closed = False
        self._is_closing = False
        self._tick_id: Optional[str] = None
        self._current_tab = "overview"
        self._activity_subtab = "timeline"
        self._overview_kpi_labels: Dict[str, Tuple[tk.Label, tk.Label]] = {}
        self._overview_shift_desc_lbl: Optional[tk.Label] = None
        self._last_rendered_shift_status: Optional[ShiftStatus] = None
        self._last_rendered_auto_closed_id: Optional[int] = None
        self._dismissed_auto_closed_id: Optional[int] = None
        self._notified_auto_closed_id: Optional[int] = None
        self._meta_prefetch_in_flight = False
        self.work_report_panel = WorkReportPanel(self)

        raw_theme = str(getattr(config, "theme", "light") or "light").strip().lower()
        self._theme_name = raw_theme if raw_theme in THEMES else "light"
        self.theme: Dict[str, str] = THEMES[self._theme_name]

        # Create or use existing Tk root
        if root is not None:
            self.root = root
            self._owns_root = False
        else:
            self.root = tk.Tk()
            self._owns_root = True

        self._setup_window()
        self._setup_styles()
        self._create_layout()
        fit_and_center_window(
            self.root,
            base_w=1080,
            base_h=700,
            min_w=800,
            min_h=540,
            resizable=True,
            max_screen_ratio=0.92,
        )

        # Start periodic UI refresh timer (2.0s)
        try:
            self._tick_id = self.root.after(2000, self._tick_ui)
        except Exception:
            self._tick_id = None

    def set_theme(self, theme_name: str) -> None:
        """Switches UI between light and dark theme, persists preference, and re-renders cleanly."""
        target = str(theme_name or "light").strip().lower()
        if target not in THEMES:
            target = "light"
        if target == self._theme_name:
            return

        self._theme_name = target
        self.theme = THEMES[target]
        self.config.theme = target
        try:
            self.config.save()
        except Exception as e:
            logger.debug(f"Could not persist theme preference: {e}")

        self._rebuild_ui_for_theme()

    def toggle_theme(self) -> None:
        """Toggles between Light and Dark themes."""
        next_theme = "dark" if self._theme_name == "light" else "light"
        self.set_theme(next_theme)

    def _rebuild_ui_for_theme(self) -> None:
        """Re-applies styles and rebuilds window chrome cleanly for the active theme."""
        active_tab = self._current_tab
        if active_tab == "work_report" and hasattr(self, "work_report_panel"):
            self.work_report_panel.snapshot_form_drafts()
        self.root.configure(bg=self.theme["bg_app"])
        self._setup_styles()
        for child in self.root.winfo_children():
            child.destroy()
        self._create_layout(initial_tab=active_tab)
        self._update_header_data()

    def _setup_window(self) -> None:
        """Configures root window title, icons, and close interception."""
        self.root.title("Vaani Desktop Tracker")
        self.root.configure(bg=self.theme["bg_app"])

        # Set taskbar/window icon
        ico_path = get_asset_path("vaani.ico")
        if ico_path.exists():
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass

        # Handle window close [X] -> minimize to tray
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

    def _setup_styles(self) -> None:
        """Sets up theme-aware ttk widget styling."""
        t = self.theme
        self.style = ttk.Style(master=self.root)
        try:
            self.style.theme_use("clam")
        except Exception:
            pass

        # Treeview styling
        self.style.configure(
            "Treeview",
            background=t["bg_card"],
            foreground=t["text_main"],
            fieldbackground=t["bg_card"],
            rowheight=scale_px(self.root, 32),
            borderwidth=0,
            font=("Segoe UI", 9),
        )
        self.style.configure(
            "Treeview.Heading",
            background=t["bg_subtle"],
            foreground=t["text_muted"],
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padding=(10, 8),
        )
        self.style.map(
            "Treeview",
            background=[("selected", t["tree_selected_bg"])],
            foreground=[("selected", t["tree_selected_fg"])],
        )

        # Combobox styling
        self.style.configure(
            "TCombobox",
            fieldbackground=t["bg_input"],
            background=t["bg_pill"],
            foreground=t["text_main"],
            arrowcolor=t["text_muted"],
            bordercolor=t["border"],
            lightcolor=t["border"],
            darkcolor=t["border"],
            padding=(8, 5),
        )
        self.style.map(
            "TCombobox",
            fieldbackground=[("readonly", t["bg_input"])],
            foreground=[("readonly", t["text_main"])],
            selectbackground=[("readonly", t["bg_input"])],
            selectforeground=[("readonly", t["text_main"])],
        )

        # Scrollbar styling
        self.style.configure(
            "Vertical.TScrollbar",
            background=t["border"],
            troughcolor=t["bg_app"],
            bordercolor=t["bg_app"],
            arrowcolor=t["text_muted"],
            relief="flat",
        )

    def _create_layout(self, initial_tab: str = "overview") -> None:
        """Constructs header, sleek sidebar, and dynamic content pane."""
        t = self.theme

        # Top Header Bar (auto-height so pills/buttons never clip at 150%-200% DPI)
        self.header_frame = tk.Frame(self.root, bg=t["bg_header"])
        self.header_frame.pack(side="top", fill="x")

        header_inner = tk.Frame(self.header_frame, bg=t["bg_header"])
        header_inner.pack(fill="x", padx=16, pady=10)
        self._header_inner = header_inner

        self._build_header()

        # Horizontal Separator
        sep = tk.Frame(self.root, bg=t["border"], height=1)
        sep.pack(side="top", fill="x")

        # Main Body Frame (Sidebar + Content Pane)
        self.body_frame = tk.Frame(self.root, bg=t["bg_app"])
        self.body_frame.pack(side="top", fill="both", expand=True)

        # Left Sidebar (Nav) — width scaled by display DPI
        self.sidebar_frame = tk.Frame(self.body_frame, bg=t["bg_sidebar"], width=scale_px(self.root, 196))
        self.sidebar_frame.pack(side="left", fill="y")
        self.sidebar_frame.pack_propagate(False)

        self._build_sidebar()

        # Vertical Divider
        v_sep = tk.Frame(self.body_frame, bg=t["border"], width=1)
        v_sep.pack(side="left", fill="y")

        # Right Content View Area
        self._content_outer = tk.Frame(self.body_frame, bg=t["bg_app"])
        self._content_outer.pack(side="right", fill="both", expand=True, padx=20, pady=16)
        self.content_container = self._content_outer

        # Show initial tab
        self.show_view(initial_tab)

    def _build_header(self) -> None:
        """Populates header with branding, theme toggle, live status badge, employee pill, and sync action."""
        t = self.theme
        parent = self._header_inner

        # Left: Brand Logo & Title
        brand_frame = tk.Frame(parent, bg=t["bg_header"])
        brand_frame.pack(side="left")

        self._header_logo_img = None
        icon_path = get_asset_path("vaani-icon.png")
        if icon_path.exists():
            try:
                pil_img = Image.open(icon_path).resize((32, 32), Image.Resampling.LANCZOS)
                self._header_logo_img = ImageTk.PhotoImage(pil_img, master=self.root)
                lbl_icon = tk.Label(brand_frame, image=self._header_logo_img, bg=t["bg_header"])
                lbl_icon.pack(side="left", padx=(0, 10))
            except Exception:
                pass

        title_frame = tk.Frame(brand_frame, bg=t["bg_header"])
        title_frame.pack(side="left")

        tk.Label(
            title_frame,
            text="VAANI TRACKER",
            font=("Segoe UI", 12, "bold"),
            fg=t["text_main"],
            bg=t["bg_header"],
        ).pack(anchor="w")

        tk.Label(
            title_frame,
            text=f"v{APP_VERSION} · Workspace",
            font=("Segoe UI", 8),
            fg=t["text_subtle"],
            bg=t["bg_header"],
        ).pack(anchor="w")

        # Right: Sync Badge, Sync Button, State Pill, Employee Pill, Theme Toggle
        actions_frame = tk.Frame(parent, bg=t["bg_header"])
        actions_frame.pack(side="right")

        # Sync Status Badge
        self.lbl_sync_badge = tk.Label(
            actions_frame,
            text="● Synced",
            font=("Segoe UI", 8, "bold"),
            fg=t["success_fg"],
            bg=t["success_bg"],
            padx=10,
            pady=5,
        )
        self.lbl_sync_badge.pack(side="left", padx=(0, 6))

        # "Sync Now" button
        self.btn_sync_now = tk.Button(
            actions_frame,
            text="↻ Sync",
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_pill"],
            fg=t["accent_text"],
            activebackground=t["bg_card_hover"],
            activeforeground=t["text_main"],
            relief="flat",
            bd=0,
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=11,
            pady=4,
            cursor="hand2",
            command=self._on_sync_now_click,
        )
        self.btn_sync_now.pack(side="left", padx=(0, 6))

        # State Pill
        self.state_pill_frame = tk.Frame(
            actions_frame,
            bg=t["bg_pill"],
            padx=10,
            pady=4,
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        self.state_pill_frame.pack(side="left", padx=(0, 6))

        self.state_canvas = tk.Canvas(self.state_pill_frame, width=10, height=10, bg=t["bg_pill"], highlightthickness=0)
        self.state_canvas.pack(side="left", padx=(0, 6))
        self.state_dot = self.state_canvas.create_oval(1, 1, 9, 9, fill=t["success"], outline="")

        self.lbl_state_text = tk.Label(
            self.state_pill_frame,
            text="ACTIVE",
            font=("Segoe UI", 8, "bold"),
            fg=t["text_main"],
            bg=t["bg_pill"],
        )
        self.lbl_state_text.pack(side="left")

        # Employee Pill
        emp_header = self.vm.get_header_data()
        self.lbl_emp_pill = tk.Label(
            actions_frame,
            text=f"{emp_header['employee_name']} (#{emp_header['employee_id']})",
            font=("Segoe UI", 8, "bold"),
            fg=t["text_main"],
            bg=t["bg_pill"],
            padx=10,
            pady=5,
        )
        self.lbl_emp_pill.pack(side="left", padx=(0, 6))

        # Light / Dark Theme Toggle Pill (matching Vaani CRM header)
        toggle_label = "☾ Dark" if self._theme_name == "light" else "☀ Light"
        self.btn_theme_toggle = tk.Button(
            actions_frame,
            text=toggle_label,
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_pill"],
            fg=t["text_main"],
            activebackground=t["bg_card_hover"],
            activeforeground=t["text_main"],
            relief="flat",
            bd=0,
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self.toggle_theme,
        )
        self.btn_theme_toggle.pack(side="left", padx=(0, 6))

        # Logout Button (matching Vaani Mobile APK 1-click sign out)
        self.btn_header_logout = tk.Button(
            actions_frame,
            text="Logout",
            font=("Segoe UI", 8, "bold"),
            bg=t["danger_bg"],
            fg=t["danger_fg"],
            activebackground=t["danger"],
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._on_logout_click,
        )
        self.btn_header_logout.pack(side="left")

    def _build_sidebar(self) -> None:
        """Constructs sleek left navigation bar with pinned footer and essential views."""
        t = self.theme

        # Pinned footer packed FIRST so it never gets clipped on high-DPI / compact screens
        footer = tk.Frame(self.sidebar_frame, bg=t["bg_sidebar"], padx=14, pady=12)
        footer.pack(side="bottom", fill="x")

        tk.Frame(footer, bg=t["border"], height=1).pack(fill="x", pady=(0, 8))

        tk.Label(
            footer,
            text=f"Vaani Tracker v{APP_VERSION}",
            font=("Segoe UI", 8, "bold"),
            fg=t["text_muted"],
            bg=t["bg_sidebar"],
        ).pack(anchor="w")

        btn_web = tk.Label(
            footer,
            text="vaaniapp.co.in ↗",
            font=("Segoe UI", 8),
            fg=t["accent_text"],
            bg=t["bg_sidebar"],
            cursor="hand2",
        )
        btn_web.pack(anchor="w", pady=(2, 0))
        btn_web.bind("<Button-1>", lambda _e: self._on_visit_website())

        tk.Label(
            self.sidebar_frame,
            text="WORKSPACE",
            font=("Segoe UI", 8, "bold"),
            fg=t["text_subtle"],
            bg=t["bg_sidebar"],
            padx=16,
            pady=14,
        ).pack(anchor="w")

        nav_items = [
            ("overview", "Overview"),
            ("work_report", "Work Report"),
            ("activity", "Activity"),
            ("account", "Account"),
            ("settings", "Settings"),
        ]

        self.nav_buttons: Dict[str, tk.Button] = {}
        self._nav_indicators: Dict[str, tk.Frame] = {}

        for tab_id, label in nav_items:
            row = tk.Frame(self.sidebar_frame, bg=t["bg_sidebar"])
            row.pack(fill="x", pady=2, padx=10)

            indicator = tk.Frame(row, bg=t["bg_sidebar"], width=3)
            indicator.pack(side="left", fill="y")

            btn = tk.Button(
                row,
                text=label,
                font=("Segoe UI", 9),
                fg=t["text_muted"],
                bg=t["bg_sidebar"],
                activebackground=t["accent_soft"],
                activeforeground=t["accent_text"],
                relief="flat",
                bd=0,
                anchor="w",
                padx=12,
                pady=10,
                cursor="hand2",
                command=lambda tab=tab_id: self.show_view(tab),
            )
            btn.pack(side="left", fill="x", expand=True)

            def _on_enter(_e, b=btn, tab=tab_id):
                if self._current_tab != tab:
                    b.configure(bg=self.theme["bg_card_hover"], fg=self.theme["text_main"])

            def _on_leave(_e, b=btn, tab=tab_id):
                if self._current_tab != tab:
                    b.configure(bg=self.theme["bg_sidebar"], fg=self.theme["text_muted"])

            btn.bind("<Enter>", _on_enter)
            btn.bind("<Leave>", _on_leave)

            self.nav_buttons[tab_id] = btn
            self._nav_indicators[tab_id] = indicator

    def show_view(self, tab_id: str) -> None:
        """Switches active navigation tab and displays the selected view."""
        t = self.theme

        # Map legacy tab names cleanly for backwards compatibility
        if self._current_tab == "work_report" and tab_id != "work_report" and hasattr(self, "work_report_panel"):
            self.work_report_panel.snapshot_form_drafts()

        alias_map = {
            "timeline": ("activity", "timeline"),
            "apps": ("activity", "apps"),
            "device": ("account", None),
            "report": ("work_report", None),
            "reports": ("work_report", None),
            "projects": ("work_report", "projects"),
            "privacy": ("overview", None),
            "about": ("overview", None),
            "diagnostics": ("settings", None),
        }
        if tab_id in alias_map:
            canonical, sub = alias_map[tab_id]
            tab_id = canonical
            if sub == "projects":
                self.work_report_panel.subtab = "projects"
            elif sub:
                self._activity_subtab = sub

        if tab_id not in self.nav_buttons:
            tab_id = "overview"

        self._current_tab = tab_id
        self._overview_kpi_labels = {}
        self._overview_shift_desc_lbl = None

        # Update button visual active state & indicator stripe
        for tab_key, btn in self.nav_buttons.items():
            ind = self._nav_indicators.get(tab_key)
            if tab_key == tab_id:
                btn.configure(bg=t["accent_soft"], fg=t["accent_text"], font=("Segoe UI", 9, "bold"))
                if ind:
                    ind.configure(bg=t["accent"])
            else:
                btn.configure(bg=t["bg_sidebar"], fg=t["text_muted"], font=("Segoe UI", 9))
                if ind:
                    ind.configure(bg=t["bg_sidebar"])

        # Clear content area completely before rendering selected view
        outer = getattr(self, "_content_outer", self.content_container)
        for child in outer.winfo_children():
            child.destroy()

        # Overview, Account, and Settings use a DPI-safe scrollable viewport so bottom
        # buttons/cards are never clipped on 125%-200% scaled laptop displays.
        if tab_id in ("overview", "account", "settings"):
            scroll_wrap, _canvas, scroll_inner = make_scrollable_frame(outer, bg=t["bg_app"], pad_x=2, pad_y=2)
            scroll_wrap.pack(fill="both", expand=True)
            self.content_container = scroll_inner
        else:
            self.content_container = outer

        # Render selected view
        if tab_id == "overview":
            self._render_overview_view()
        elif tab_id == "work_report":
            self.work_report_panel.render(self.content_container)
        elif tab_id == "activity":
            self._render_activity_view()
        elif tab_id == "account":
            self._render_device_view()
        elif tab_id == "settings":
            self._render_settings_view()

    # --------------------------------------------------------------------------
    # VIEW: OVERVIEW
    # --------------------------------------------------------------------------
    def _render_overview_view(self) -> None:
        t = self.theme

        title_row = tk.Frame(self.content_container, bg=t["bg_app"])
        title_row.pack(fill="x", pady=(0, 12))

        tk.Label(
            title_row,
            text="Today's Shift Overview",
            font=("Segoe UI", 15, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(side="left")

        local_date_str = datetime.now().strftime("%a, %d %b %Y")
        tk.Label(
            title_row,
            text=local_date_str,
            font=("Segoe UI", 9),
            fg=t["text_muted"],
            bg=t["bg_app"],
        ).pack(side="right", pady=(4, 0))

        # Missing Checkout Alert Banner (when a previous shift auto-ended at 12:00 AM)
        self._render_midnight_missing_checkout_banner()

        # Shift & Attendance Controls Card
        self._render_shift_controls_card()

        # Compact Daily Work Report Status Strip (phone-free daily workflow)
        self._render_work_report_overview_strip()

        # 4 Essential Metric Cards (Active, Idle, Break, Sync Queue)
        cards_grid = tk.Frame(self.content_container, bg=t["bg_app"])
        cards_grid.pack(fill="x", pady=(0, 14))

        all_cards = self.vm.get_kpi_cards()
        essential_titles = ("Active Work Time", "Idle Time", "Break Time", "Sync Queue")
        cards_by_title = {c["title"]: c for c in all_cards}
        essential_cards = [cards_by_title[title] for title in essential_titles if title in cards_by_title]
        accent_map = {
            "Active Work Time": t["success"],
            "Idle Time": t["warning"],
            "Break Time": t["purple"],
            "Sync Queue": t["accent"],
        }

        for col, card in enumerate(essential_cards):
            outer = tk.Frame(
                cards_grid,
                bg=t["bg_card"],
                highlightbackground=t["border"],
                highlightthickness=1,
            )
            outer.grid(
                row=0,
                column=col,
                sticky="nsew",
                padx=(0 if col == 0 else 5, 0 if col == len(essential_cards) - 1 else 5),
            )
            cards_grid.grid_columnconfigure(col, weight=1, uniform="kpi")

            bar_color = accent_map.get(card["title"], card["color"])
            tk.Frame(outer, bg=bar_color, height=3).pack(fill="x")

            body = tk.Frame(outer, bg=t["bg_card"], padx=14, pady=12)
            body.pack(fill="both", expand=True)

            tk.Label(
                body,
                text=card["title"].upper(),
                font=("Segoe UI", 7, "bold"),
                fg=t["text_subtle"],
                bg=t["bg_card"],
            ).pack(anchor="w")

            lbl_val = tk.Label(body, text=card["value"], font=("Segoe UI", 18, "bold"), fg=t["text_main"], bg=t["bg_card"])
            lbl_val.pack(anchor="w", pady=(6, 2))

            lbl_sub = tk.Label(body, text=card["subtext"], font=("Segoe UI", 8), fg=t["text_subtle"], bg=t["bg_card"])
            lbl_sub.pack(anchor="w")

            self._overview_kpi_labels[card["title"]] = (lbl_val, lbl_sub)

        # Recent Activity Card (Last 5 Intervals)
        snap_hdr = tk.Frame(self.content_container, bg=t["bg_app"])
        snap_hdr.pack(fill="x", pady=(4, 6))

        tk.Label(
            snap_hdr,
            text="Recent Activity",
            font=("Segoe UI", 11, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(side="left")

        btn_view_all = tk.Label(
            snap_hdr,
            text="View full timeline →",
            font=("Segoe UI", 8, "bold"),
            fg=t["accent_text"],
            bg=t["bg_app"],
            cursor="hand2",
        )
        btn_view_all.pack(side="right", pady=(3, 0))
        btn_view_all.bind("<Button-1>", lambda _e: self.show_view("activity"))

        recent_intervals = self.vm.get_timeline_intervals(limit=5)
        recent_box = tk.Frame(
            self.content_container,
            bg=t["bg_card"],
            padx=14,
            pady=8,
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        recent_box.pack(fill="both", expand=True, pady=(0, 12))

        if not recent_intervals:
            tk.Label(
                recent_box,
                text="No activity buckets recorded yet today. Start your shift to begin tracking.",
                font=("Segoe UI", 9),
                fg=t["text_subtle"],
                bg=t["bg_card"],
                pady=18,
            ).pack()
        else:
            for idx, item in enumerate(recent_intervals):
                if idx > 0:
                    tk.Frame(recent_box, bg=t["border"], height=1).pack(fill="x", pady=2)

                row_f = tk.Frame(recent_box, bg=t["bg_card"], pady=5)
                row_f.pack(fill="x")

                tk.Label(row_f, text=item["time_range"], font=("Consolas", 9), fg=t["accent_text"], bg=t["bg_card"], width=18, anchor="w").pack(side="left")

                if item["state"] == "ACTIVE":
                    badge_fg, badge_bg = t["success_fg"], t["success_bg"]
                elif item["state"] == "PAUSED":
                    badge_fg, badge_bg = t["purple_fg"], t["purple_bg"]
                else:
                    badge_fg, badge_bg = t["warning_fg"], t["warning_bg"]

                tk.Label(row_f, text=item["state"], font=("Segoe UI", 7, "bold"), fg=badge_fg, bg=badge_bg, padx=7, pady=2).pack(side="left", padx=8)

                tk.Label(row_f, text=f"Active {item['active_str']}  ·  Idle {item['idle_str']}", font=("Segoe UI", 9), fg=t["text_muted"], bg=t["bg_card"]).pack(side="left", padx=8)

                tk.Label(row_f, text=item["top_app"], font=("Segoe UI", 9, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(side="right")

        # Concise Privacy Guarantee Strip
        banner = tk.Frame(
            self.content_container,
            bg=t["bg_subtle"],
            padx=12,
            pady=8,
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        banner.pack(fill="x")

        lbl_priv = tk.Label(
            banner,
            text="Privacy Protected · Records only active/idle duration and foreground app names (.exe). No screenshots, keystrokes, or URLs.",
            font=("Segoe UI", 8),
            fg=t["text_muted"],
            bg=t["bg_subtle"],
            anchor="w",
            justify="left",
            wraplength=600,
        )
        lbl_priv.pack(fill="x")
        bind_dynamic_wraplength(banner, [lbl_priv], pad=28)

    def _prefetch_shift_metadata_async(self) -> None:
        """Fetches shift categories and break reasons off the Tk main thread so startup never freezes."""
        if self._meta_prefetch_in_flight or self._is_closed or self._is_closing:
            return
        self._meta_prefetch_in_flight = True

        def _worker():
            try:
                cats, breaks = self._safe_get_shift_metadata(refresh=True)
                if (cats or breaks) and not self._is_closed and not self._is_closing and hasattr(self, "root") and self.root:
                    def _apply():
                        if not self._is_closed and not self._is_closing and self._current_tab == "overview":
                            self.show_view("overview")
                    try:
                        self.root.after(0, _apply)
                    except Exception:
                        pass
            finally:
                self._meta_prefetch_in_flight = False

        threading.Thread(target=_worker, daemon=True, name="ShiftMetaPrefetchWorker").start()

    def _safe_get_shift_metadata(
        self, refresh: bool = False, non_blocking: bool = False
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Safely retrieves shift metadata without ever freezing the Tk main thread when non_blocking=True."""
        if non_blocking and not refresh and isinstance(DashboardViewModel, type) and isinstance(self.vm, DashboardViewModel):
            cached_cats = list(getattr(self.vm, "_cached_categories", []) or [])
            cached_breaks = list(getattr(self.vm, "_cached_break_reasons", []) or [])
            if cached_cats or cached_breaks:
                return cached_cats, cached_breaks
            # Cache empty: trigger background fetch and return immediately so UI renders in <100ms
            self._prefetch_shift_metadata_async()
            return [], []

        try:
            try:
                res = self.vm.get_shift_metadata(refresh=refresh)
            except TypeError:
                res = self.vm.get_shift_metadata()
            if isinstance(res, tuple) and len(res) == 2:
                cats, breaks = res
                if isinstance(cats, list) and isinstance(breaks, list):
                    return cats, breaks
        except Exception:
            pass
        return [], []

    def _render_midnight_missing_checkout_banner(self) -> None:
        """Displays a prominent alert when a recent shift was auto-ended at 12:00 AM (Missing Checkout)."""
        t = self.theme
        shift = self.state_machine.shift_info
        auto_closed_id = getattr(shift, "last_auto_closed_id", None)
        self._last_rendered_auto_closed_id = auto_closed_id

        if not auto_closed_id or auto_closed_id == self._dismissed_auto_closed_id:
            return

        msg = getattr(shift, "last_auto_closed_message", None) or (
            "Your previous shift was automatically ended at 12:00 AM and counted as Missing Checkout."
        )

        banner = tk.Frame(
            self.content_container,
            bg=t["warning_bg"],
            padx=14,
            pady=10,
            highlightbackground=t["warning"],
            highlightthickness=1,
        )
        banner.pack(fill="x", pady=(0, 12))

        text_col = tk.Frame(banner, bg=t["warning_bg"])
        text_col.pack(side="left", fill="x", expand=True)

        tk.Label(
            text_col,
            text="⚠ Previous Shift Auto-Ended at 12:00 AM (Missing Checkout)",
            font=("Segoe UI", 9, "bold"),
            fg=t["warning_fg"],
            bg=t["warning_bg"],
            anchor="w",
        ).pack(anchor="w")

        lbl_ac_msg = tk.Label(
            text_col,
            text=msg,
            font=("Segoe UI", 8),
            fg=t["text_main"],
            bg=t["warning_bg"],
            anchor="w",
            wraplength=520,
            justify="left",
        )
        lbl_ac_msg.pack(fill="x", anchor="w", pady=(2, 0))
        bind_dynamic_wraplength(text_col, [lbl_ac_msg], pad=16)

        def _dismiss():
            self._dismissed_auto_closed_id = auto_closed_id
            self.show_view("overview")

        tk.Button(
            banner,
            text="Dismiss",
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_card"],
            fg=t["warning_fg"],
            activebackground=t["bg_card_hover"],
            activeforeground=t["text_main"],
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=_dismiss,
        ).pack(side="right", padx=(10, 0))

    def _render_shift_controls_card(self) -> None:
        """Renders interactive Shift Controls according to authoritative CRM shift status."""
        t = self.theme
        shift = self.state_machine.shift_info
        status = shift.status
        self._last_rendered_shift_status = status

        card = tk.Frame(
            self.content_container,
            bg=t["bg_card"],
            padx=16,
            pady=14,
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        card.pack(fill="x", pady=(0, 14))

        # Top row: Section title & status pill
        top_row = tk.Frame(card, bg=t["bg_card"])
        top_row.pack(fill="x", pady=(0, 10))

        tk.Label(
            top_row,
            text="Shift & Attendance",
            font=("Segoe UI", 11, "bold"),
            fg=t["text_main"],
            bg=t["bg_card"],
        ).pack(side="left")

        # Status badge color and text
        if status == ShiftStatus.ACTIVE:
            status_text = "● ACTIVE SHIFT"
            status_bg = t["success_bg"]
            status_fg = t["success_fg"]
        elif status == ShiftStatus.PAUSED:
            brk = shift.current_break_name or "Break"
            status_text = f"⏸ ON BREAK ({brk.upper()})"
            status_bg = t["purple_bg"]
            status_fg = t["purple_fg"]
        elif status == ShiftStatus.COMPLETED:
            status_text = "✓ SHIFT COMPLETED"
            status_bg = t["blue_bg"]
            status_fg = t["blue_fg"]
        elif status == ShiftStatus.AUTO_CLOSED:
            status_text = "⚠ AUTO-ENDED (12:00 AM)"
            status_bg = t["warning_bg"]
            status_fg = t["warning_fg"]
        else:
            status_text = "○ NOT STARTED"
            status_bg = t["bg_pill"]
            status_fg = t["text_muted"]

        tk.Label(
            top_row,
            text=status_text,
            font=("Segoe UI", 8, "bold"),
            fg=status_fg,
            bg=status_bg,
            padx=10,
            pady=3,
        ).pack(side="right")

        # Controls & Action row
        action_row = tk.Frame(card, bg=t["bg_card"])
        action_row.pack(fill="x", pady=(2, 0))

        if status == ShiftStatus.ACTIVE:
            cat_display = shift.current_category_name or "General Work"
            target_sec = int(getattr(shift, "min_net_work_seconds", 28800) or 28800)
            info_col = tk.Frame(action_row, bg=t["bg_card"])
            info_col.pack(side="left")

            lbl_desc = tk.Label(
                info_col,
                text=f"Category: {cat_display}  ·  Net Work: {format_duration(shift.net_seconds)} / {format_duration(target_sec)}",
                font=("Segoe UI", 9, "bold"),
                fg=t["text_main"],
                bg=t["bg_card"],
            )
            lbl_desc.pack(anchor="w")
            self._overview_shift_desc_lbl = lbl_desc

            tk.Label(
                info_col,
                text="Auto-ends at 12:00 AM IST if you forget to end shift (counted as Missing Checkout).",
                font=("Segoe UI", 8),
                fg=t["text_subtle"],
                bg=t["bg_card"],
            ).pack(anchor="w", pady=(2, 0))

            btn_frame = tk.Frame(action_row, bg=t["bg_card"])
            btn_frame.pack(side="right")

            # Break reason selector (dynamic from CRM shift metadata; never uses hardcoded fallback IDs)
            cats, breaks = self._safe_get_shift_metadata(non_blocking=True)
            valid_breaks = [
                b for b in breaks
                if isinstance(b, dict) and b.get("name") and b.get("id") is not None
            ]
            self._breaks_meta_by_name: Dict[str, Dict[str, Any]] = {
                str(b["name"]): dict(b) for b in valid_breaks
            }
            self._breaks_map: Dict[str, int] = {
                str(b["name"]): int(b["id"]) for b in valid_breaks
            }
            if valid_breaks:
                break_names = [str(b["name"]) for b in valid_breaks]
                default_brk = break_names[0]
            else:
                break_names = ["Select Break..."]
                default_brk = break_names[0]
            self._var_selected_break = tk.StringVar(master=self.root, value=default_brk)

            self.combo_break = ttk.Combobox(
                btn_frame,
                textvariable=self._var_selected_break,
                values=break_names,
                state="readonly",
                width=16,
            )
            self.combo_break.pack(side="left", padx=(0, 8))

            self.btn_take_break = tk.Button(
                btn_frame,
                text="⏸ Take Break",
                font=("Segoe UI", 9, "bold"),
                bg=t["purple"],
                fg="#FFFFFF",
                activebackground=t["purple_hover"],
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=12,
                pady=6,
                cursor="hand2",
                command=self._on_take_break_click,
            )
            self.btn_take_break.pack(side="left", padx=(0, 8))

            self.btn_end_shift = tk.Button(
                btn_frame,
                text="■ End Shift",
                font=("Segoe UI", 9, "bold"),
                bg=t["danger"],
                fg="#FFFFFF",
                activebackground=t["danger_hover"],
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=12,
                pady=6,
                cursor="hand2",
                command=self._on_end_shift_click,
            )
            self.btn_end_shift.pack(side="left")

        elif status == ShiftStatus.PAUSED:
            brk_display = shift.current_break_name or "Break"
            info_col = tk.Frame(action_row, bg=t["bg_card"])
            info_col.pack(side="left")

            lbl_desc = tk.Label(
                info_col,
                text=f"Paused on {brk_display}  ·  Break Time: {format_duration(shift.break_seconds)}",
                font=("Segoe UI", 9, "bold"),
                fg=t["text_main"],
                bg=t["bg_card"],
            )
            lbl_desc.pack(anchor="w")
            self._overview_shift_desc_lbl = lbl_desc

            tk.Label(
                info_col,
                text="Auto-ends at 12:00 AM IST if not resumed/ended (counted as Missing Checkout).",
                font=("Segoe UI", 8),
                fg=t["text_subtle"],
                bg=t["bg_card"],
            ).pack(anchor="w", pady=(2, 0))

            btn_frame = tk.Frame(action_row, bg=t["bg_card"])
            btn_frame.pack(side="right")

            self.btn_resume_shift = tk.Button(
                btn_frame,
                text="▶ Resume Shift",
                font=("Segoe UI", 9, "bold"),
                bg=t["success"],
                fg="#FFFFFF",
                activebackground="#047857",
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=14,
                pady=6,
                cursor="hand2",
                command=self._on_resume_shift_click,
            )
            self.btn_resume_shift.pack(side="left", padx=(0, 8))

            self.btn_end_shift = tk.Button(
                btn_frame,
                text="■ End Shift",
                font=("Segoe UI", 9, "bold"),
                bg=t["danger"],
                fg="#FFFFFF",
                activebackground=t["danger_hover"],
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=12,
                pady=6,
                cursor="hand2",
                command=self._on_end_shift_click,
            )
            self.btn_end_shift.pack(side="left")

        elif status == ShiftStatus.COMPLETED:
            lbl_desc = tk.Label(
                action_row,
                text=f"Completed today's shift  ·  Net Work: {format_duration(shift.net_seconds)}  ·  Breaks: {format_duration(shift.break_seconds)}",
                font=("Segoe UI", 9),
                fg=t["text_muted"],
                bg=t["bg_card"],
            )
            lbl_desc.pack(side="left")
            self._overview_shift_desc_lbl = lbl_desc

            btn_frame = tk.Frame(action_row, bg=t["bg_card"])
            btn_frame.pack(side="right")

            self.btn_start_new = tk.Button(
                btn_frame,
                text="▶ Start New Session",
                font=("Segoe UI", 9, "bold"),
                bg=t["accent"],
                fg="#FFFFFF",
                activebackground=t["accent_hover"],
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=14,
                pady=6,
                cursor="hand2",
                command=self._on_start_shift_click,
            )
            self.btn_start_new.pack(side="left")

        else:
            # Shift NOT started / None / Auto-closed at midnight (ready to start today's shift)
            start_hint = (
                "Previous shift auto-ended at 12:00 AM (Missing Checkout). Ready to start today's shift."
                if status == ShiftStatus.AUTO_CLOSED
                else "Choose work category and start your shift to begin tracking."
            )
            lbl_desc = tk.Label(
                action_row,
                text=start_hint,
                font=("Segoe UI", 9),
                fg=t["warning_fg"] if status == ShiftStatus.AUTO_CLOSED else t["text_muted"],
                bg=t["bg_card"],
            )
            lbl_desc.pack(side="left")

            btn_frame = tk.Frame(action_row, bg=t["bg_card"])
            btn_frame.pack(side="right")

            cats, _ = self._safe_get_shift_metadata(non_blocking=True)
            valid_cats = [c for c in cats if isinstance(c, dict) and c.get("name") and c.get("id") is not None]
            if valid_cats:
                cat_names = [str(c["name"]) for c in valid_cats]
                self._cats_map = {str(c["name"]): int(c["id"]) for c in valid_cats}
            else:
                cat_names = ["Default Work"]
                self._cats_map = {"Default Work": None}

            self._var_selected_cat = tk.StringVar(master=self.root, value=cat_names[0])

            combo_cat = ttk.Combobox(
                btn_frame,
                textvariable=self._var_selected_cat,
                values=cat_names,
                state="readonly",
                width=18,
            )
            combo_cat.pack(side="left", padx=(0, 10))

            self.btn_start_shift = tk.Button(
                btn_frame,
                text="▶ Start Shift",
                font=("Segoe UI", 9, "bold"),
                bg=t["accent"],
                fg="#FFFFFF",
                activebackground=t["accent_hover"],
                activeforeground="#FFFFFF",
                relief="flat",
                bd=0,
                padx=16,
                pady=6,
                cursor="hand2",
                command=self._on_start_shift_click,
            )
            self.btn_start_shift.pack(side="left")

    def _on_start_shift_click(self) -> None:
        cat_id = None
        if hasattr(self, "_var_selected_cat") and hasattr(self, "_cats_map"):
            cat_id = self._cats_map.get(self._var_selected_cat.get())

        def _worker():
            ok, msg = self.vm.start_shift(category_id=cat_id)
            def _ui_done():
                if ok:
                    self._update_header_data()
                    self.show_view("overview")
                else:
                    messagebox.showerror("Shift Start Failed", msg, parent=self.root)
            self.root.after(0, _ui_done)

        threading.Thread(target=_worker, daemon=True, name="ShiftStartWorker").start()

    def _prompt_break_note_dialog(self, break_name: str) -> Optional[str]:
        """Opens a modal dialog prompting for a required break note (max 255 chars).

        Returns the validated note string, or None if the employee cancels.
        Never logs the note content.
        """
        t = self.theme
        result: Dict[str, Optional[str]] = {"note": None}

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Break Note Required — {break_name}")
        dlg.configure(bg=t["bg_card"])
        dlg.transient(self.root)
        dlg.grab_set()

        # Pinned footer packed FIRST so Start Break / Cancel buttons can never clip at high DPI
        footer_wrap = tk.Frame(dlg, bg=t["bg_card"])
        footer_wrap.pack(side="bottom", fill="x")
        tk.Frame(footer_wrap, bg=t["border"], height=1).pack(side="top", fill="x")
        btn_row = tk.Frame(footer_wrap, bg=t["bg_card"], padx=20, pady=12)
        btn_row.pack(side="top", fill="x")

        container = tk.Frame(dlg, bg=t["bg_card"], padx=20, pady=16)
        container.pack(side="top", fill="both", expand=True)

        tk.Label(
            container,
            text=f"Note Required for '{break_name}'",
            font=("Segoe UI", 11, "bold"),
            fg=t["text_main"],
            bg=t["bg_card"],
        ).pack(anchor="w", pady=(0, 6))

        lbl_prompt = tk.Label(
            container,
            text="Please enter a short note for this break reason (1–255 characters):",
            font=("Segoe UI", 9),
            fg=t["text_muted"],
            bg=t["bg_card"],
            justify="left",
            anchor="w",
            wraplength=400,
        )
        lbl_prompt.pack(fill="x", anchor="w", pady=(0, 8))

        note_var = tk.StringVar(master=dlg, value="")
        entry = tk.Entry(
            container,
            textvariable=note_var,
            font=("Segoe UI", 10),
            bg=t["bg_input"],
            fg=t["text_main"],
            insertbackground=t["text_main"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        entry.pack(fill="x", ipady=5, pady=(0, 6))
        entry.focus_set()

        lbl_err = tk.Label(
            container,
            text="",
            font=("Segoe UI", 8, "bold"),
            fg=t["danger"],
            bg=t["bg_card"],
            justify="left",
            anchor="w",
            wraplength=400,
        )
        lbl_err.pack(fill="x", anchor="w", pady=(0, 8))
        bind_dynamic_wraplength(container, [lbl_prompt, lbl_err], pad=40)

        def _on_cancel(*_args):
            result["note"] = None
            try:
                dlg.destroy()
            except Exception:
                pass

        def _on_submit(*_args):
            valid, cleaned, err_msg = DashboardViewModel.validate_break_note(
                note_var.get(),
                requires_note=True,
            )
            if not valid:
                lbl_err.configure(text=err_msg)
                return
            result["note"] = cleaned
            try:
                dlg.destroy()
            except Exception:
                pass

        tk.Button(
            btn_row,
            text="Cancel",
            font=("Segoe UI", 9),
            bg=t["bg_pill"],
            fg=t["text_muted"],
            relief="flat",
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
            command=_on_cancel,
        ).pack(side="right", padx=(8, 0))

        tk.Button(
            btn_row,
            text="Start Break",
            font=("Segoe UI", 9, "bold"),
            bg=t["purple"],
            fg="#FFFFFF",
            activebackground=t["purple_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
            command=_on_submit,
        ).pack(side="right")

        dlg.protocol("WM_DELETE_WINDOW", _on_cancel)
        dlg.bind("<Return>", _on_submit)
        dlg.bind("<Escape>", _on_cancel)

        fit_and_center_window(dlg, base_w=460, base_h=250, min_w=380, min_h=220, resizable=True, parent=self.root)
        self.root.wait_window(dlg)
        return result["note"]

    def _on_take_break_click(self) -> None:
        sel_var = getattr(self, "_var_selected_break", None)
        sel_name = sel_var.get() if sel_var else ""
        breaks_map: Dict[str, int] = getattr(self, "_breaks_map", {}) or {}
        breaks_meta: Dict[str, Dict[str, Any]] = getattr(self, "_breaks_meta_by_name", {}) or {}

        if not breaks_map or sel_name not in breaks_map:
            # Attempt a live metadata refresh before failing; never submit a guessed break ID
            _, fresh_breaks = self._safe_get_shift_metadata(refresh=True)
            valid_fresh = [
                b for b in fresh_breaks
                if isinstance(b, dict) and b.get("name") and b.get("id") is not None
            ]
            breaks_meta = {str(b["name"]): dict(b) for b in valid_fresh}
            breaks_map = {str(b["name"]): int(b["id"]) for b in valid_fresh}
            self._breaks_meta_by_name = breaks_meta
            self._breaks_map = breaks_map

            if not breaks_map:
                messagebox.showerror(
                    "Break Reasons Unavailable",
                    "Break reasons could not be loaded from the server. Please check your connection and try again.",
                    parent=self.root,
                )
                return

            if sel_name not in breaks_map:
                first_name = next(iter(breaks_map.keys()))
                if hasattr(self, "combo_break"):
                    try:
                        self.combo_break.configure(values=list(breaks_map.keys()))
                    except Exception:
                        pass
                if sel_var:
                    sel_var.set(first_name)
                sel_name = first_name

        brk_id = breaks_map[sel_name]
        brk_info = breaks_meta.get(sel_name, {})
        requires_note = bool(brk_info.get("requires_note", False))

        note_val = ""
        if requires_note:
            prompted = self._prompt_break_note_dialog(sel_name)
            if prompted is None:
                # Employee cancelled note entry; do not start break
                return
            note_val = prompted

        def _worker():
            ok, msg = self.vm.pause_shift(break_reason_id=brk_id, note=note_val)
            def _ui_done():
                if ok:
                    self._update_header_data()
                    self.show_view("overview")
                else:
                    messagebox.showerror("Break Failed", msg, parent=self.root)
            self.root.after(0, _ui_done)

        threading.Thread(target=_worker, daemon=True, name="ShiftPauseWorker").start()

    def _on_resume_shift_click(self) -> None:
        def _worker():
            ok, msg = self.vm.resume_shift()
            def _ui_done():
                if ok:
                    self._update_header_data()
                    self.show_view("overview")
                else:
                    messagebox.showerror("Resume Shift Failed", msg, parent=self.root)
            self.root.after(0, _ui_done)

        threading.Thread(target=_worker, daemon=True, name="ShiftResumeWorker").start()

    def _render_work_report_overview_strip(self) -> None:
        """Compact Work Report status banner on Overview with 1-click navigation."""
        t = self.theme
        shift = self.state_machine.shift_info
        submitted = bool(getattr(shift, "today_work_report_submitted", False))

        bg = t["success_bg"] if submitted else t["bg_card"]
        border = t["success"] if submitted else t["border"]
        fg = t["success_fg"] if submitted else t["text_main"]

        strip = tk.Frame(
            self.content_container,
            bg=bg,
            padx=14,
            pady=10,
            highlightbackground=border,
            highlightthickness=1,
        )
        strip.pack(fill="x", pady=(0, 14))

        if submitted:
            msg = "✓ Today's Work Report has been submitted to Vaani CRM."
            btn_text = "View / Update Report →"
            btn_bg, btn_fg = t["bg_card"], t["success_fg"]
        else:
            msg = "Daily Work Report: Not submitted yet for today — submit directly from desktop before ending shift."
            btn_text = "Submit Work Report →"
            btn_bg, btn_fg = t["accent"], "#FFFFFF"

        tk.Label(
            strip,
            text=msg,
            font=("Segoe UI", 9, "bold" if submitted else "normal"),
            fg=fg,
            bg=bg,
            anchor="w",
        ).pack(side="left", fill="x", expand=True)

        tk.Button(
            strip,
            text=btn_text,
            font=("Segoe UI", 8, "bold"),
            bg=btn_bg,
            fg=btn_fg,
            activebackground=t["accent_hover"] if not submitted else t["bg_card_hover"],
            activeforeground=btn_fg,
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
            command=lambda: self.show_view("work_report"),
        ).pack(side="right", padx=(10, 0))

    def _on_end_shift_click(self) -> None:
        shift = self.state_machine.shift_info
        if not bool(getattr(shift, "today_work_report_submitted", False)):
            choice = messagebox.askyesnocancel(
                "Submit Work Report First?",
                "You haven't submitted today's Work Report yet.\n\n"
                "• Click YES to submit your Work Report before ending shift.\n"
                "• Click NO to end shift now without submitting.\n"
                "• Click Cancel to stay clocked in.",
                parent=self.root,
            )
            if choice is True:
                self.show_view("work_report")
                return
            if choice is None:
                return
        else:
            if not messagebox.askyesno(
                "Confirm End Shift",
                "Are you sure you want to clock out and end your shift for today?",
                parent=self.root,
            ):
                return

        current_session_id = shift.session_id

        def _worker():
            ok, msg = self.vm.end_shift()
            extra = self.vm.get_last_end_shift_extra() if hasattr(self.vm, "get_last_end_shift_extra") else {}
            def _ui_done():
                if ok:
                    self._update_header_data()
                    self.show_view("overview")
                else:
                    if extra.get("can_request_early_end"):
                        open_early_end_request_dialog(self, msg, session_id=current_session_id)
                    elif "minimum" in msg.lower() or "remaining" in msg.lower() or "shortfall" in msg.lower():
                        open_early_end_request_dialog(self, msg, session_id=current_session_id)
                    else:
                        messagebox.showerror("End Shift Failed", msg, parent=self.root)
            self.root.after(0, _ui_done)

        threading.Thread(target=_worker, daemon=True, name="ShiftEndWorker").start()

    # --------------------------------------------------------------------------
    # VIEW: ACTIVITY (UNIFIED TIMELINE + APP USAGE)
    # --------------------------------------------------------------------------
    def _render_activity_view(self) -> None:
        t = self.theme

        top_row = tk.Frame(self.content_container, bg=t["bg_app"])
        top_row.pack(fill="x", pady=(0, 12))

        title_block = tk.Frame(top_row, bg=t["bg_app"])
        title_block.pack(side="left")

        tk.Label(
            title_block,
            text="Activity & App Usage",
            font=("Segoe UI", 15, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(anchor="w")

        sub_text = (
            "Chronological 60-second activity buckets recorded during today's shift."
            if self._activity_subtab == "timeline"
            else "Today's active time by executable name (.exe only — no URLs or titles)."
        )
        tk.Label(
            title_block,
            text=sub_text,
            font=("Segoe UI", 9),
            fg=t["text_muted"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(2, 0))

        # Segmented Pill Toggle (Timeline | App Usage)
        seg = tk.Frame(top_row, bg=t["bg_card"], padx=3, pady=3, highlightbackground=t["border"], highlightthickness=1)
        seg.pack(side="right", anchor="n")

        def _switch_sub(sub: str):
            self._activity_subtab = sub
            self.show_view("activity")

        for sub_key, sub_label in (("timeline", "Timeline"), ("apps", "App Usage")):
            is_sel = self._activity_subtab == sub_key
            tk.Button(
                seg,
                text=sub_label,
                font=("Segoe UI", 8, "bold"),
                bg=t["accent"] if is_sel else t["bg_card"],
                fg="#FFFFFF" if is_sel else t["text_muted"],
                activebackground=t["accent_hover"] if is_sel else t["bg_card_hover"],
                activeforeground="#FFFFFF" if is_sel else t["text_main"],
                relief="flat",
                bd=0,
                padx=14,
                pady=5,
                cursor="hand2",
                command=lambda s=sub_key: _switch_sub(s),
            ).pack(side="left")

        if self._activity_subtab == "apps":
            self._render_apps_body()
        else:
            self._render_timeline_body()

    def _render_timeline_body(self) -> None:
        t = self.theme
        table_frame = tk.Frame(
            self.content_container,
            bg=t["bg_card"],
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        table_frame.pack(fill="both", expand=True)

        columns = ("time", "state", "active", "idle", "app", "sync")
        self.timeline_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=14)

        self.timeline_tree.heading("time", text="TIME WINDOW")
        self.timeline_tree.heading("state", text="STATE")
        self.timeline_tree.heading("active", text="ACTIVE")
        self.timeline_tree.heading("idle", text="IDLE")
        self.timeline_tree.heading("app", text="PRIMARY APP")
        self.timeline_tree.heading("sync", text="SYNC")

        self.timeline_tree.column("time", width=150, anchor="w")
        self.timeline_tree.column("state", width=95, anchor="center")
        self.timeline_tree.column("active", width=70, anchor="e")
        self.timeline_tree.column("idle", width=70, anchor="e")
        self.timeline_tree.column("app", width=180, anchor="w")
        self.timeline_tree.column("sync", width=95, anchor="center")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.timeline_tree.yview)
        self.timeline_tree.configure(yscrollcommand=scrollbar.set)

        self.timeline_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        intervals = self.vm.get_timeline_intervals(limit=80)
        for item in intervals:
            self.timeline_tree.insert("", "end", values=(
                item["time_range"],
                item["state"],
                item["active_str"],
                item["idle_str"],
                item["top_app"],
                item["sync_status"],
            ))

    def _render_apps_body(self) -> None:
        t = self.theme
        apps = self.vm.get_app_usage()
        if not apps:
            empty_card = tk.Frame(
                self.content_container,
                bg=t["bg_card"],
                padx=24,
                pady=40,
                highlightbackground=t["border"],
                highlightthickness=1,
            )
            empty_card.pack(fill="both", expand=True)
            tk.Label(
                empty_card,
                text="No application usage recorded for today yet.",
                font=("Segoe UI", 10),
                fg=t["text_muted"],
                bg=t["bg_card"],
            ).pack()
            return

        scroll_canvas = tk.Canvas(self.content_container, bg=t["bg_app"], highlightthickness=0)
        scroll_bar = ttk.Scrollbar(self.content_container, orient="vertical", command=scroll_canvas.yview)
        scroll_content = tk.Frame(scroll_canvas, bg=t["bg_app"])

        window_id = scroll_canvas.create_window((0, 0), window=scroll_content, anchor="nw")
        scroll_canvas.configure(yscrollcommand=scroll_bar.set)

        scroll_content.bind(
            "<Configure>",
            lambda _e: scroll_canvas.configure(scrollregion=scroll_canvas.bbox("all")),
        )
        scroll_canvas.bind(
            "<Configure>",
            lambda e: scroll_canvas.itemconfigure(window_id, width=max(320, e.width)),
        )

        scroll_canvas.pack(side="left", fill="both", expand=True)
        scroll_bar.pack(side="right", fill="y")

        for proc_name, dur_str, pct, _ in apps:
            row = tk.Frame(scroll_content, bg=t["bg_card"], padx=16, pady=10, highlightbackground=t["border"], highlightthickness=1)
            row.pack(fill="x", pady=4)

            top = tk.Frame(row, bg=t["bg_card"])
            top.pack(fill="x")

            tk.Label(top, text=proc_name, font=("Segoe UI", 9, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(side="left")
            tk.Label(top, text=f"{dur_str}  ({pct}%)", font=("Segoe UI", 9, "bold"), fg=t["accent_text"], bg=t["bg_card"]).pack(side="right")

            # Responsive visual progress bar
            pb_canvas = tk.Canvas(row, height=7, bg=t["progress_track"], highlightthickness=0)
            pb_canvas.pack(fill="x", pady=(7, 0))
            bar_id = pb_canvas.create_rectangle(0, 0, 2, 7, fill=t["accent"], outline="")

            def _redraw_bar(event, c=pb_canvas, b=bar_id, p=pct):
                w = max(2, int(event.width * (p / 100.0)))
                c.coords(b, 0, 0, w, 7)

            pb_canvas.bind("<Configure>", _redraw_bar)

    # --------------------------------------------------------------------------
    # VIEW: ACCOUNT (DEVICE & EMPLOYEE)
    # --------------------------------------------------------------------------
    def _render_device_view(self) -> None:
        t = self.theme

        tk.Label(
            self.content_container,
            text="Account & Workstation",
            font=("Segoe UI", 15, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(0, 4))

        tk.Label(
            self.content_container,
            text="Your bound Vaani CRM profile and paired workstation status.",
            font=("Segoe UI", 9),
            fg=t["text_muted"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(0, 14))

        info = self.vm.get_device_account()

        card = tk.Frame(self.content_container, bg=t["bg_card"], padx=20, pady=16, highlightbackground=t["border"], highlightthickness=1)
        card.pack(fill="x", pady=(0, 16))

        fields = [
            ("Employee", f"{info['employee_name']}  (#{info['employee_id']})"),
            ("Email", info["employee_email"]),
            ("Workstation", info["machine_name"]),
            ("Operating System", info["os_version"]),
            ("Device ID", info["device_uuid"]),
            ("Tracker Version", f"v{info['client_version']}"),
            ("Pairing Status", "Paired & Verified" if info["is_authenticated"] else "Not Paired"),
        ]

        for idx, (label, val) in enumerate(fields):
            if idx > 0:
                tk.Frame(card, bg=t["border"], height=1).pack(fill="x", pady=4)
            row = tk.Frame(card, bg=t["bg_card"])
            row.pack(fill="x", pady=3)

            tk.Label(row, text=label, font=("Segoe UI", 9), fg=t["text_muted"], bg=t["bg_card"], width=18, anchor="w").pack(side="left")

            val_color = t["success_fg"] if (label == "Pairing Status" and info["is_authenticated"]) else (
                t["warning_fg"] if label == "Pairing Status" else t["text_main"]
            )
            tk.Label(row, text=str(val), font=("Segoe UI", 9, "bold"), fg=val_color, bg=t["bg_card"], anchor="w").pack(side="left", fill="x", expand=True)

        # Account Logout Card (matching Vaani Mobile APK login/logout parity)
        logout_card = tk.Frame(
            self.content_container,
            bg=t["bg_card"],
            padx=20,
            pady=14,
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        logout_card.pack(fill="x", pady=(0, 12))

        row_logout = tk.Frame(logout_card, bg=t["bg_card"])
        row_logout.pack(fill="x")

        logout_text_col = tk.Frame(row_logout, bg=t["bg_card"])
        logout_text_col.pack(side="left", fill="x", expand=True)

        tk.Label(
            logout_text_col,
            text="Account Sign Out (Logout)",
            font=("Segoe UI", 9, "bold"),
            fg=t["text_main"],
            bg=t["bg_card"],
        ).pack(anchor="w")

        tk.Label(
            logout_text_col,
            text="Log out of your Vaani account and return to the Sign In screen (just like Vaani mobile app).",
            font=("Segoe UI", 8),
            fg=t["text_muted"],
            bg=t["bg_card"],
        ).pack(anchor="w", pady=(2, 0))

        self.btn_account_logout = tk.Button(
            row_logout,
            text="Logout",
            font=("Segoe UI", 9, "bold"),
            bg=t["accent"],
            fg="#FFFFFF",
            activebackground=t["accent_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            padx=16,
            pady=6,
            cursor="hand2",
            command=self._on_logout_click,
        )
        self.btn_account_logout.pack(side="right", padx=(12, 0))

        # Shift-guarded Device Unpair (cannot unpair mid-shift to evade tracking)
        shift_status = self.state_machine.shift_info.status if self.state_machine else ShiftStatus.NONE
        shift_active_or_paused = shift_status in (ShiftStatus.ACTIVE, ShiftStatus.PAUSED)

        action_card = tk.Frame(self.content_container, bg=t["bg_card"], padx=20, pady=14, highlightbackground=t["border"], highlightthickness=1)
        action_card.pack(fill="x")

        if shift_active_or_paused:
            tk.Label(
                action_card,
                text="Workstation pairing is locked while a shift is active or paused. End your shift first if you need to unpair this PC.",
                font=("Segoe UI", 9),
                fg=t["text_muted"],
                bg=t["bg_card"],
                wraplength=640,
                justify="left",
            ).pack(anchor="w")
        else:
            row_unpair = tk.Frame(action_card, bg=t["bg_card"])
            row_unpair.pack(fill="x")

            tk.Label(
                row_unpair,
                text="Switching workstations? Unpair this PC when off shift.",
                font=("Segoe UI", 9),
                fg=t["text_muted"],
                bg=t["bg_card"],
            ).pack(side="left")

            tk.Button(
                row_unpair,
                text="Unpair Device",
                font=("Segoe UI", 9, "bold"),
                bg=t["danger_bg"],
                fg=t["danger_fg"],
                activebackground=t["danger"],
                activeforeground="#FFFFFF",
                relief="flat",
                padx=14,
                pady=6,
                cursor="hand2",
                command=self._on_unpair_click,
            ).pack(side="right")

    def _on_logout_click(self) -> None:
        """Logs the employee out cleanly and returns to the Sign In screen (matching Vaani mobile APK)."""
        shift_status = self.state_machine.shift_info.status if self.state_machine else ShiftStatus.NONE
        if shift_status in (ShiftStatus.ACTIVE, ShiftStatus.PAUSED):
            choice = messagebox.askyesnocancel(
                "Active Shift Running — Logout?",
                "Your work shift is currently active.\n\n"
                "• Click YES to log out of the desktop app now (your shift stays active until you end it or it auto-ends at 12:00 AM as Missing Checkout).\n"
                "• Click NO to End Shift first.\n"
                "• Click Cancel to stay logged in.",
                parent=self.root,
            )
            if choice is None:
                return
            if choice is False:
                self.show_view("overview")
                self._on_end_shift_click()
                return
        else:
            if not messagebox.askyesno(
                "Confirm Logout",
                "Are you sure you want to log out of Vaani Desktop Tracker?\n\n"
                "You will be returned to the Sign In screen.",
                parent=self.root,
            ):
                return

        self.vm.logout(aggregator=self.aggregator)
        if self.on_logout:
            try:
                self.on_logout()
            except Exception as e:
                logger.error(f"Error in on_logout callback: {e}", exc_info=True)
        else:
            messagebox.showinfo("Logged Out", "You have been logged out cleanly.", parent=self.root)
            self._update_header_data()
            self.show_view("account")

    def notify_midnight_auto_end(self, shift_info: ShiftInfo) -> None:
        """Thread-safe notification handler invoked when a shift auto-ends at 12:00 AM IST."""
        if self._is_closed or self._is_closing:
            return
        auto_id = getattr(shift_info, "last_auto_closed_id", None)
        msg = getattr(shift_info, "last_auto_closed_message", None) or (
            "Your shift was automatically ended at 12:00 AM IST and counted as Missing Checkout."
        )

        def _apply():
            if self._is_closed or self._is_closing:
                return
            self._update_header_data()
            if self._current_tab == "overview":
                self.show_view("overview")
            if auto_id is None or self._notified_auto_closed_id != auto_id:
                self._notified_auto_closed_id = auto_id
                try:
                    messagebox.showwarning(
                        "Shift Auto-Ended at 12:00 AM",
                        f"{msg}\n\nYou can start a fresh shift for the new day whenever you're ready.",
                        parent=self.root,
                    )
                except Exception:
                    pass

        if hasattr(self, "root") and self.root:
            try:
                self.root.after(0, _apply)
            except Exception:
                pass

    def _on_unpair_click(self) -> None:
        """Revokes device token (best-effort) and unpairs workstation only when no shift is active."""
        shift_status = self.state_machine.shift_info.status if self.state_machine else ShiftStatus.NONE
        if shift_status in (ShiftStatus.ACTIVE, ShiftStatus.PAUSED):
            messagebox.showwarning(
                "Unpair Locked During Shift",
                "This workstation cannot be unpaired while your shift is active or paused.\n"
                "Please end your shift first, or ask an administrator to revoke the device.",
                parent=self.root,
            )
            return

        confirm = messagebox.askyesno(
            "Confirm Device Unpair",
            "Are you sure you want to unpair this workstation?\n\n"
            "This will clear local device credentials until you sign in again.",
            parent=self.root,
        )
        if not confirm:
            return

        # Best-effort server-side revocation before clearing local token
        token = self.auth_manager.get_token() if self.auth_manager else None
        device_uuid = self.config.device_uuid
        if token and self.syncer and hasattr(self.syncer, "api_client") and hasattr(self.syncer.api_client, "revoke_device"):
            try:
                self.syncer.api_client.revoke_device(device_uuid, token)
            except Exception as e:
                logger.debug(f"Best-effort server revoke skipped: {e}")

        # Halt tracking state cleanly BEFORE clearing credentials so aggregator never emits ORPHANED buckets
        if self.state_machine:
            self.state_machine.update_shift_status(ShiftInfo())
            self.state_machine.set_connected(False)

        self.auth_manager.clear_credentials()
        messagebox.showinfo("Device Unpaired", "Device unpaired cleanly. Restart Vaani Tracker to pair again.", parent=self.root)
        self._update_header_data()
        self.show_view("account")

    # --------------------------------------------------------------------------
    # VIEW: SETTINGS (EMPLOYEE-ONLY PREFERENCES + LOCKED SERVER POLICY)
    # --------------------------------------------------------------------------
    def _render_settings_view(self) -> None:
        t = self.theme

        tk.Label(
            self.content_container,
            text="Settings",
            font=("Segoe UI", 15, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(0, 4))

        tk.Label(
            self.content_container,
            text="Personalize display theme and startup preference. Tracking rules are managed by Vaani CRM.",
            font=("Segoe UI", 9),
            fg=t["text_muted"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(0, 14))

        # Card 1: Employee Preferences (Appearance + Startup ONLY)
        pref_card = tk.Frame(self.content_container, bg=t["bg_card"], padx=20, pady=16, highlightbackground=t["border"], highlightthickness=1)
        pref_card.pack(fill="x", pady=(0, 14))

        tk.Label(pref_card, text="Preferences", font=("Segoe UI", 10, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 12))

        # Appearance Theme Row
        theme_row = tk.Frame(pref_card, bg=t["bg_card"])
        theme_row.pack(fill="x", pady=(0, 12))

        theme_lbl_box = tk.Frame(theme_row, bg=t["bg_card"])
        theme_lbl_box.pack(side="left")
        tk.Label(theme_lbl_box, text="Appearance Theme", font=("Segoe UI", 9, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(anchor="w")
        tk.Label(theme_lbl_box, text="Switch between crisp Light mode and Dark mode.", font=("Segoe UI", 8), fg=t["text_subtle"], bg=t["bg_card"]).pack(anchor="w")

        theme_seg = tk.Frame(theme_row, bg=t["bg_subtle"], padx=3, pady=3, highlightbackground=t["border"], highlightthickness=1)
        theme_seg.pack(side="right")

        for mode_key, mode_label in (("light", "☀ Light"), ("dark", "☾ Dark")):
            is_sel = self._theme_name == mode_key
            tk.Button(
                theme_seg,
                text=mode_label,
                font=("Segoe UI", 8, "bold"),
                bg=t["accent"] if is_sel else t["bg_subtle"],
                fg="#FFFFFF" if is_sel else t["text_muted"],
                activebackground=t["accent_hover"] if is_sel else t["bg_card_hover"],
                activeforeground="#FFFFFF" if is_sel else t["text_main"],
                relief="flat",
                bd=0,
                padx=14,
                pady=5,
                cursor="hand2",
                command=lambda m=mode_key: self.set_theme(m),
            ).pack(side="left")

        tk.Frame(pref_card, bg=t["border"], height=1).pack(fill="x", pady=(0, 12))

        # Windows Startup Preference (MSIX uses native Windows Startup Apps; standalone uses HKCU Run)
        self.var_startup = tk.BooleanVar(master=self.root, value=is_run_on_startup_enabled())
        startup_row = tk.Frame(pref_card, bg=t["bg_card"])
        startup_row.pack(fill="x")

        if is_running_as_msix():
            status_txt = "Enabled" if self.var_startup.get() else "Disabled"
            tk.Label(
                startup_row,
                text=f"Windows Startup: {status_txt} (managed by Windows Startup Apps)",
                font=("Segoe UI", 9),
                fg=t["text_main"],
                bg=t["bg_card"],
            ).pack(side="left")
            tk.Button(
                startup_row,
                text="Open Startup Settings ↗",
                font=("Segoe UI", 8, "bold"),
                bg=t["bg_pill"],
                fg=t["accent_text"],
                activebackground=t["bg_card_hover"],
                activeforeground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
                padx=10,
                pady=4,
                cursor="hand2",
                command=self._on_open_windows_startup_settings,
            ).pack(side="right")
        else:
            tk.Checkbutton(
                startup_row,
                text="Launch Vaani Tracker automatically when Windows starts",
                variable=self.var_startup,
                font=("Segoe UI", 9),
                fg=t["text_main"],
                bg=t["bg_card"],
                activebackground=t["bg_card"],
                activeforeground=t["text_main"],
                selectcolor=t["bg_input"],
                command=self._on_save_settings_click,
            ).pack(side="left")

        # Card 2: Organization Tracking Policy (Read-Only / Anti-Tamper)
        policy_card = tk.Frame(self.content_container, bg=t["bg_card"], padx=20, pady=16, highlightbackground=t["border"], highlightthickness=1)
        policy_card.pack(fill="x", pady=(0, 14))

        pol_hdr = tk.Frame(policy_card, bg=t["bg_card"])
        pol_hdr.pack(fill="x", pady=(0, 10))

        tk.Label(pol_hdr, text="Organization Tracking Policy", font=("Segoe UI", 10, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(side="left")
        tk.Label(pol_hdr, text="MANAGED BY CRM", font=("Segoe UI", 7, "bold"), fg=t["accent_text"], bg=t["accent_soft"], padx=8, pady=2).pack(side="right")

        policy_rows = [
            ("CRM Workspace", self.config.backend_url),
            ("Idle Detection Timeout", f"{self.config.idle_threshold_seconds} seconds (enforced)"),
            ("Sync Interval", f"{self.config.sync_interval_seconds} seconds (enforced)"),
            ("Foreground App Names", "Enabled · .exe only (enforced)" if self.config.track_apps else "Disabled by policy"),
        ]
        for idx, (label, val) in enumerate(policy_rows):
            if idx > 0:
                tk.Frame(policy_card, bg=t["border"], height=1).pack(fill="x", pady=4)
            r = tk.Frame(policy_card, bg=t["bg_card"])
            r.pack(fill="x", pady=2)
            tk.Label(r, text=label, font=("Segoe UI", 9), fg=t["text_muted"], bg=t["bg_card"], width=22, anchor="w").pack(side="left")
            tk.Label(r, text=val, font=("Segoe UI", 9, "bold"), fg=t["text_main"], bg=t["bg_card"], anchor="w").pack(side="left")

        # Card 3: Sync & Support (Safe Read-Only Actions Only — No Data Folder Exposure)
        diag = self.vm.get_diagnostics()
        maint_card = tk.Frame(self.content_container, bg=t["bg_card"], padx=20, pady=14, highlightbackground=t["border"], highlightthickness=1)
        maint_card.pack(fill="x")

        tk.Label(
            maint_card,
            text="Sync & Support",
            font=("Segoe UI", 10, "bold"),
            fg=t["text_main"],
            bg=t["bg_card"],
        ).pack(anchor="w", pady=(0, 6))

        summary_line = f"Synced records: {diag['synced_buckets']}  ·  Pending sync: {diag['pending_buckets']}"
        tk.Label(
            maint_card,
            text=summary_line,
            font=("Segoe UI", 8),
            fg=t["text_muted"],
            bg=t["bg_card"],
        ).pack(anchor="w", pady=(0, 10))

        tools_bar = tk.Frame(maint_card, bg=t["bg_card"])
        tools_bar.pack(fill="x")

        tk.Button(
            tools_bar,
            text="Copy Support Info",
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_pill"],
            fg=t["accent_text"],
            activebackground=t["bg_card_hover"],
            activeforeground=t["text_main"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=12,
            pady=6,
            cursor="hand2",
            command=self._on_copy_diagnostics,
        ).pack(side="left", padx=(0, 8))

        if diag.get("dead_letter_buckets", 0) > 0:
            tk.Button(
                tools_bar,
                text="↻ Retry Offline Sync",
                font=("Segoe UI", 8, "bold"),
                bg=t["warning_bg"],
                fg=t["warning_fg"],
                activebackground=t["warning"],
                activeforeground="#FFFFFF",
                relief="flat",
                padx=12,
                pady=6,
                cursor="hand2",
                command=self._on_retry_dead_letters_click,
            ).pack(side="left")

    def _on_retry_dead_letters_click(self) -> None:
        """Requeues recent (<7 days) dead-letter buckets for current employee and triggers sync."""
        emp_id = self.auth_manager.get_authenticated_employee_id() if self.auth_manager else None
        count = self.queue.requeue_dead_letters(employee_id=emp_id)
        if count > 0:
            if self.syncer:
                self.syncer.trigger_immediate_sync()
            messagebox.showinfo(
                "Queue Recovery Triggered",
                f"Re-queued {count} recent offline record(s) for synchronization.",
                parent=self.root,
            )
            self._update_header_data()
            self.show_view("settings")
        else:
            messagebox.showinfo(
                "Nothing to Retry",
                "No recent offline records (within 7 days) were eligible for re-queuing.",
                parent=self.root,
            )

    def _on_open_windows_startup_settings(self) -> None:
        """Opens Windows Settings -> Apps -> Startup for MSIX-managed startupTask."""
        try:
            if hasattr(os, "startfile"):
                os.startfile("ms-settings:startupapps")
        except Exception as e:
            logger.debug(f"Could not open Windows Startup Settings: {e}")

    def _on_save_settings_click(self) -> None:
        """Saves allowed employee preferences (startup toggle and theme) without permitting policy tampering."""
        if not is_running_as_msix() and hasattr(self, "var_startup") and self.var_startup is not None:
            set_run_on_startup(bool(self.var_startup.get()))
        self.config.theme = self._theme_name
        try:
            self.config.save()
        except Exception as e:
            logger.debug(f"Could not save preference: {e}")

    def _on_copy_diagnostics(self) -> None:
        """Copies masked diagnostic report to clipboard."""
        diag = self.vm.get_diagnostics()
        dev = self.vm.get_device_account()
        pkg_mode = "Microsoft Store (MSIX)" if is_running_as_msix() else "Windows Standalone (.exe)"
        report = (
            f"=== VAANI TRACKER SUPPORT INFO ===\n"
            f"Timestamp: {datetime.now(timezone.utc).isoformat()}\n"
            f"Client Version: {dev['client_version']}\n"
            f"Packaging: {pkg_mode}\n"
            f"Machine: {dev['machine_name']}\n"
            f"OS: {dev['os_version']}\n"
            f"Device UUID: {dev['device_uuid']}\n"
            f"Employee: {dev['employee_name']} (#{dev['employee_id']})\n"
            f"Backend URL: {dev['backend_url']}\n"
            f"Pending Sync: {diag['pending_buckets']}\n"
            f"State: {diag['current_state']}\n"
        )
        self.root.clipboard_clear()
        self.root.clipboard_append(report)
        messagebox.showinfo("Copied", "Support info copied to clipboard.", parent=self.root)

    def _on_visit_website(self) -> None:
        import webbrowser
        webbrowser.open("https://vaaniapp.co.in")

    # --------------------------------------------------------------------------
    # CONTROLLER & EVENT METHODS
    # --------------------------------------------------------------------------
    def _on_sync_now_click(self) -> None:
        """Triggers manual background sync and refreshes status badge."""
        self.btn_sync_now.configure(text="Syncing...", state="disabled")

        def _worker():
            try:
                self.syncer.sync_pending_now()
            finally:
                if not self._is_closed:
                    self.root.after(0, self._on_sync_finished)

        threading.Thread(target=_worker, daemon=True, name="DashboardManualSync").start()

    def _on_sync_finished(self) -> None:
        """Called when manual sync completes."""
        self.btn_sync_now.configure(text="↻ Sync", state="normal")
        self._update_header_data()
        if self._current_tab in ("overview", "activity", "settings"):
            self.show_view(self._current_tab)

    def _update_header_data(self) -> None:
        """Updates header badge indicators."""
        t = self.theme
        header = self.vm.get_header_data()

        # Update sync badge
        if header["is_synced"]:
            self.lbl_sync_badge.configure(text="● Synced", fg=t["success_fg"], bg=t["success_bg"])
        else:
            self.lbl_sync_badge.configure(text=f"● {header['pending_count']} pending", fg=t["warning_fg"], bg=t["warning_bg"])

        # Update state pill
        self.lbl_state_text.configure(text=header["state_label"])
        self.state_canvas.itemconfig(self.state_dot, fill=header["state_color"])

        # Update employee pill
        self.lbl_emp_pill.configure(text=f"{header['employee_name']} (#{header['employee_id']})")

    def _refresh_overview_live_metrics(self) -> None:
        """Updates Overview KPI values and shift summary smoothly in-place without rebuilding widgets."""
        if self._current_tab != "overview":
            return

        current_shift_status = self.state_machine.shift_info.status
        current_auto_closed_id = getattr(self.state_machine.shift_info, "last_auto_closed_id", None)
        if (
            (self._last_rendered_shift_status is not None and current_shift_status != self._last_rendered_shift_status)
            or (current_auto_closed_id != self._last_rendered_auto_closed_id)
        ):
            # Shift status or midnight auto-close alert changed externally; rebuild Overview cleanly
            self.show_view("overview")
            return

        if self._overview_kpi_labels:
            cards_by_title = {c["title"]: c for c in self.vm.get_kpi_cards()}
            for title, (lbl_val, lbl_sub) in self._overview_kpi_labels.items():
                card = cards_by_title.get(title)
                if card and lbl_val.winfo_exists():
                    lbl_val.configure(text=card["value"])
                    lbl_sub.configure(text=card["subtext"])

        if self._overview_shift_desc_lbl and self._overview_shift_desc_lbl.winfo_exists():
            shift = self.state_machine.shift_info
            if shift.status == ShiftStatus.ACTIVE:
                cat_display = shift.current_category_name or "General Work"
                target_sec = int(getattr(shift, "min_net_work_seconds", 28800) or 28800)
                self._overview_shift_desc_lbl.configure(
                    text=f"Category: {cat_display}  ·  Net Work: {format_duration(shift.net_seconds)} / {format_duration(target_sec)}"
                )
            elif shift.status == ShiftStatus.PAUSED:
                brk_display = shift.current_break_name or "Break"
                self._overview_shift_desc_lbl.configure(
                    text=f"Paused on {brk_display}  ·  Break Time: {format_duration(shift.break_seconds)}"
                )

    def _tick_ui(self) -> None:
        """Periodic UI update every 2 seconds."""
        if self._is_closed or self._is_closing:
            return

        try:
            # Enforce client-side 12:00 AM IST midnight cutoff check promptly on live dashboard
            if (
                self.state_machine
                and self.state_machine.shift_info.is_past_midnight_cutoff()
                and self.syncer
                and hasattr(self.syncer, "check_midnight_cutoff")
            ):
                threading.Thread(
                    target=self.syncer.check_midnight_cutoff,
                    daemon=True,
                    name="UiMidnightCutoffWorker",
                ).start()
            self._update_header_data()
            self._refresh_overview_live_metrics()
        except Exception:
            pass

        if not self._is_closed and not self._is_closing and hasattr(self, "root") and self.root:
            try:
                self._tick_id = self.root.after(2000, self._tick_ui)
            except Exception:
                self._tick_id = None

    def hide_to_tray(self) -> None:
        """Minimizes dashboard window to system tray instead of destroying."""
        if self._is_closed or self._is_closing:
            return
        if hasattr(self, "root") and self.root:
            try:
                self.root.withdraw()
            except Exception:
                pass

    def show(self) -> None:
        """Restores and brings dashboard window to foreground."""
        if self._is_closed or self._is_closing:
            return
        if hasattr(self, "root") and self.root:
            try:
                self.root.deiconify()
                try:
                    self.root.state("normal")
                except Exception:
                    pass
                self.root.lift()
                self.root.focus_force()
                self._update_header_data()
                self.show_view(self._current_tab)
            except Exception as e:
                logger.debug(f"Error restoring dashboard: {e}")

    def request_close(self) -> None:
        """Thread-safe request to close dashboard on the Tk-owning thread."""
        if self._is_closing or self._is_closed:
            return
        self._is_closing = True
        if hasattr(self, "root") and self.root:
            try:
                self.root.after(0, self._destroy_on_main_thread)
            except Exception as e:
                logger.debug(f"Error scheduling Tk destroy, executing direct fallback: {e}")
                self._destroy_on_main_thread()

    def _destroy_on_main_thread(self) -> None:
        """Destroys UI and unblocks mainloop on the Tk-owning thread only."""
        if self._is_closed:
            return
        self._is_closed = True
        self._is_closing = True

        if hasattr(self, "_tick_id") and self._tick_id and hasattr(self, "root") and self.root:
            try:
                self.root.after_cancel(self._tick_id)
            except Exception:
                pass
            self._tick_id = None

        if hasattr(self, "root") and self.root:
            try:
                self.root.quit()
            except Exception:
                pass
            try:
                self.root.destroy()
            except Exception:
                pass

    def close(self) -> None:
        """Halts dashboard and cleans up resources."""
        self.request_close()

