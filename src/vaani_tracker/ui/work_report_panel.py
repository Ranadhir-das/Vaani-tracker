"""Work Report, Projects, and Early Shift End UI panels for Vaani Desktop Tracker.

Enables a 100% phone-free employee workflow directly from Windows Desktop:
- Daily Work Reports (standard roles) and Project-Wise Work Reports (IT & Video Editor)
- Self-created Projects, Completion Requests, and Due-Date Extension Requests
- Recent Work Report & Early-End Request History
- In-app Early Shift End Request dialog when clocking out before 8h net duration
"""

from __future__ import annotations

from datetime import date, timedelta
import logging
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional

from .dpi import (
    bind_dynamic_wraplength,
    fit_and_center_window,
    make_scrollable_frame,
)
from ..core.work_report import (
    PROJECT_WORK_STATUSES,
    encode_work_photo_base64,
    format_minutes_to_duration,
    generate_client_entry_id,
    validate_daily_work_report,
    validate_iso_date,
    validate_project_work_entries,
)

logger = logging.getLogger(__name__)


def _bind_mousewheel(canvas: tk.Canvas, container: tk.Widget) -> None:
    """Binds smooth vertical mousewheel scrolling on Windows/Tk while pointer hovers canvas."""
    def _on_wheel(event):
        try:
            if canvas.winfo_exists():
                delta = int(-1 * (event.delta / 120)) if event.delta else 0
                if delta:
                    canvas.yview_scroll(delta, "units")
        except Exception:
            pass

    def _on_enter(_event):
        try:
            canvas.bind_all("<MouseWheel>", _on_wheel)
        except Exception:
            pass

    def _on_leave(_event):
        try:
            canvas.unbind_all("<MouseWheel>")
        except Exception:
            pass

    container.bind("<Enter>", _on_enter)
    container.bind("<Leave>", _on_leave)


class WorkReportPanel:
    """Renders the phone-free Work Report, Projects, and History workspace inside VaaniDashboard."""

    def __init__(self, dashboard: Any) -> None:
        self.dashboard = dashboard
        self.subtab: str = "report"  # "report" | "projects" | "history"
        self.workspace: Optional[Dict[str, Any]] = None
        self.loading: bool = False
        self.load_error: Optional[str] = None
        self._submitting: bool = False

        # Preserved standard report draft across theme toggles / refreshes
        self._daily_notes_draft: str = ""
        self._daily_links_draft: str = ""
        self._daily_photo_b64: Optional[str] = None
        self._daily_photo_name: Optional[str] = None

        # Preserved project entry drafts (with persistent RFC4122 UUIDs across retries)
        self._project_entries: List[Dict[str, Any]] = [self._new_project_entry()]
        self._entry_widgets: List[Dict[str, Any]] = []
        self._daily_notes_widget: Optional[tk.Text] = None
        self._daily_links_widget: Optional[tk.Text] = None

    @staticmethod
    def _new_project_entry(project_id: Optional[int] = None, project_name: str = "") -> Dict[str, Any]:
        return {
            "client_entry_id": generate_client_entry_id(),
            "project_id": project_id,
            "project_name": project_name,
            "hours": "",
            "minutes": "",
            "status": "In Progress",
            "expected_completion_date": (date.today() + timedelta(days=3)).isoformat(),
            "notes": "",
            "reference_link": "",
            "photo": None,
            "photo_name": None,
        }

    @property
    def is_project_worker(self) -> bool:
        if self.workspace is not None and "is_project_worker" in self.workspace:
            return bool(self.workspace["is_project_worker"])
        shift = getattr(self.dashboard.state_machine, "shift_info", None)
        return bool(getattr(shift, "is_project_worker", False))

    @property
    def server_date(self) -> str:
        if self.workspace and self.workspace.get("date"):
            return str(self.workspace["date"])
        return date.today().isoformat()

    def snapshot_form_drafts(self) -> None:
        """Persists live Tk widget inputs back into draft state before rerendering."""
        try:
            if self._daily_notes_widget and self._daily_notes_widget.winfo_exists():
                self._daily_notes_draft = self._daily_notes_widget.get("1.0", "end-1c")
        except Exception:
            pass
        try:
            if self._daily_links_widget and self._daily_links_widget.winfo_exists():
                self._daily_links_draft = self._daily_links_widget.get("1.0", "end-1c")
        except Exception:
            pass

        for idx, widgets in enumerate(self._entry_widgets):
            if idx >= len(self._project_entries):
                break
            entry = self._project_entries[idx]
            try:
                if widgets.get("project_var") is not None:
                    sel = widgets["project_var"].get()
                    proj_map = widgets.get("project_map") or {}
                    if sel in proj_map:
                        entry["project_id"] = proj_map[sel]["id"]
                        entry["project_name"] = proj_map[sel]["title"]
                    else:
                        entry["project_id"] = None
                        if widgets.get("custom_name_var") is not None:
                            entry["project_name"] = widgets["custom_name_var"].get()
                if widgets.get("hours_var") is not None:
                    entry["hours"] = widgets["hours_var"].get()
                if widgets.get("minutes_var") is not None:
                    entry["minutes"] = widgets["minutes_var"].get()
                if widgets.get("status_var") is not None:
                    entry["status"] = widgets["status_var"].get()
                if widgets.get("exp_date_var") is not None:
                    entry["expected_completion_date"] = widgets["exp_date_var"].get()
                if widgets.get("ref_link_var") is not None:
                    entry["reference_link"] = widgets["ref_link_var"].get()
                notes_w = widgets.get("notes_widget")
                if notes_w is not None and notes_w.winfo_exists():
                    entry["notes"] = notes_w.get("1.0", "end-1c")
            except Exception:
                pass

    def refresh_async(self, force: bool = False) -> None:
        """Fetches work report workspace from backend without blocking Tk UI thread."""
        if self.loading and not force:
            return
        if self.dashboard._is_closed or self.dashboard._is_closing:
            return
        self.loading = True
        self.load_error = None

        def _worker():
            ok, data_or_err = self.dashboard.vm.fetch_work_reports_workspace()
            def _apply():
                self.loading = False
                if ok and isinstance(data_or_err, dict):
                    self.workspace = data_or_err
                    self.load_error = None
                    # Sync today's submitted flag into shift_info so Overview banner stays accurate
                    shift = getattr(self.dashboard.state_machine, "shift_info", None)
                    if shift is not None:
                        today_rep = data_or_err.get("today_report")
                        shift.today_work_report_submitted = bool(today_rep)
                        shift.today_work_report_id = today_rep.get("id") if isinstance(today_rep, dict) else None
                        if data_or_err.get("role"):
                            shift.employee_role = data_or_err.get("role")
                        if data_or_err.get("role_label"):
                            shift.employee_role_label = data_or_err.get("role_label")
                        shift.is_project_worker = bool(data_or_err.get("is_project_worker", shift.is_project_worker))
                else:
                    self.load_error = str(data_or_err) if not ok else "Could not load work reports."

                if (
                    not self.dashboard._is_closed
                    and not self.dashboard._is_closing
                    and self.dashboard._current_tab == "work_report"
                ):
                    self.dashboard.show_view("work_report")

            try:
                if self.dashboard.root and not self.dashboard._is_closed:
                    self.dashboard.root.after(0, _apply)
            except Exception:
                self.loading = False

        threading.Thread(target=_worker, daemon=True, name="WorkReportFetchWorker").start()

    def render(self, container: tk.Frame) -> None:
        """Renders the Work Report workspace inside the dashboard content container."""
        t = self.dashboard.theme
        self._entry_widgets = []
        self._daily_notes_widget = None
        self._daily_links_widget = None

        if self.workspace is None and not self.loading and self.load_error is None:
            self.refresh_async()

        # Header Row
        top_row = tk.Frame(container, bg=t["bg_app"])
        top_row.pack(fill="x", pady=(0, 12))

        title_block = tk.Frame(top_row, bg=t["bg_app"])
        title_block.pack(side="left")

        role_lbl = ""
        if self.workspace and self.workspace.get("role_label"):
            role_lbl = f" · {self.workspace['role_label']}"
        elif getattr(self.dashboard.state_machine.shift_info, "employee_role_label", None):
            role_lbl = f" · {self.dashboard.state_machine.shift_info.employee_role_label}"

        tk.Label(
            title_block,
            text="Work Report",
            font=("Segoe UI", 15, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(anchor="w")

        tk.Label(
            title_block,
            text=f"Submit your daily work report right from desktop ({self.server_date}{role_lbl})",
            font=("Segoe UI", 9),
            fg=t["text_muted"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(2, 0))

        # Right side controls: Sub-tab segmented pill + Refresh
        right_ctrl = tk.Frame(top_row, bg=t["bg_app"])
        right_ctrl.pack(side="right", anchor="n")

        seg = tk.Frame(right_ctrl, bg=t["bg_card"], padx=3, pady=3, highlightbackground=t["border"], highlightthickness=1)
        seg.pack(side="left", padx=(0, 8))

        subtabs = [("report", "Daily Report")]
        if self.is_project_worker:
            subtabs.append(("projects", "My Projects"))
        subtabs.append(("history", "History"))
        if self.subtab not in {k for k, _ in subtabs}:
            self.subtab = "report"

        def _switch_sub(key: str):
            self.snapshot_form_drafts()
            self.subtab = key
            self.dashboard.show_view("work_report")

        for key, lbl in subtabs:
            active = self.subtab == key
            tk.Button(
                seg,
                text=lbl,
                font=("Segoe UI", 8, "bold" if active else "normal"),
                bg=t["accent"] if active else t["bg_card"],
                fg="#FFFFFF" if active else t["text_muted"],
                activebackground=t["accent_hover"] if active else t["bg_card_hover"],
                activeforeground="#FFFFFF" if active else t["text_main"],
                relief="flat",
                bd=0,
                padx=11,
                pady=4,
                cursor="hand2",
                command=lambda k=key: _switch_sub(k),
            ).pack(side="left")

        tk.Button(
            right_ctrl,
            text="↻ Refresh",
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_pill"],
            fg=t["accent_text"],
            activebackground=t["bg_card_hover"],
            activeforeground=t["text_main"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=10,
            pady=5,
            cursor="hand2",
            command=self._on_refresh_click,
        ).pack(side="left")

        # Status / Error Banner
        if self.load_error:
            err_box = tk.Frame(
                container,
                bg=t["danger_bg"],
                padx=12,
                pady=8,
                highlightbackground=t["danger"],
                highlightthickness=1,
            )
            err_box.pack(fill="x", pady=(0, 10))
            tk.Label(
                err_box,
                text=f"Could not refresh from server: {self.load_error}",
                font=("Segoe UI", 8, "bold"),
                fg=t["danger_fg"],
                bg=t["danger_bg"],
                anchor="w",
            ).pack(side="left")

        # Scrollable main workspace body
        scroll_wrap = tk.Frame(container, bg=t["bg_app"])
        scroll_wrap.pack(fill="both", expand=True)

        canvas = tk.Canvas(scroll_wrap, bg=t["bg_app"], highlightthickness=0, bd=0)
        scrollbar = ttk.Scrollbar(scroll_wrap, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=t["bg_app"])

        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        def _sync_scroll(_e=None):
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        def _sync_width(event):
            try:
                canvas.itemconfigure(inner_id, width=event.width)
            except Exception:
                pass

        inner.bind("<Configure>", _sync_scroll)
        canvas.bind("<Configure>", _sync_width)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        _bind_mousewheel(canvas, scroll_wrap)

        if self.loading and self.workspace is None:
            tk.Label(
                inner,
                text="Loading your work report workspace from Vaani CRM...",
                font=("Segoe UI", 9),
                fg=t["text_muted"],
                bg=t["bg_app"],
                pady=28,
            ).pack()
            return

        if self.subtab == "projects" and self.is_project_worker:
            self._render_projects_subtab(inner)
        elif self.subtab == "history":
            self._render_history_subtab(inner)
        else:
            self._render_daily_report_subtab(inner)

    def _on_refresh_click(self) -> None:
        self.snapshot_form_drafts()
        self.refresh_async(force=True)
        self.dashboard.show_view("work_report")

    # ------------------------------------------------------------------
    # SUBTAB 1: DAILY WORK REPORT (ROLE-AWARE)
    # ------------------------------------------------------------------
    def _render_daily_report_subtab(self, parent: tk.Frame) -> None:
        t = self.dashboard.theme
        today_report = (self.workspace or {}).get("today_report")

        # Today's submitted status card
        if today_report:
            status_card = tk.Frame(
                parent,
                bg=t["success_bg"],
                padx=14,
                pady=10,
                highlightbackground=t["success"],
                highlightthickness=1,
            )
            status_card.pack(fill="x", pady=(0, 12))

            summary_parts = [f"✓ Today's Work Report Submitted ({today_report.get('date', self.server_date)})"]
            if today_report.get("entries_count"):
                summary_parts.append(
                    f"{today_report['entries_count']} project entry(s) · Total {today_report.get('total_project_formatted', '0m')}"
                )
            elif today_report.get("notes"):
                snippet = str(today_report["notes"]).replace("\n", " ")[:90]
                summary_parts.append(snippet + ("..." if len(str(today_report["notes"])) > 90 else ""))

            tk.Label(
                status_card,
                text="  ·  ".join(summary_parts),
                font=("Segoe UI", 9, "bold"),
                fg=t["success_fg"],
                bg=t["success_bg"],
                anchor="w",
                wraplength=680,
                justify="left",
            ).pack(anchor="w")

            tk.Label(
                status_card,
                text="You can add more entries or update today's report below — existing entries are safely preserved.",
                font=("Segoe UI", 8),
                fg=t["success_fg"],
                bg=t["success_bg"],
                anchor="w",
            ).pack(anchor="w", pady=(2, 0))
        else:
            pending_card = tk.Frame(
                parent,
                bg=t["warning_bg"],
                padx=14,
                pady=10,
                highlightbackground=t["warning"],
                highlightthickness=1,
            )
            pending_card.pack(fill="x", pady=(0, 12))
            tk.Label(
                pending_card,
                text=f"○ Work report not submitted yet for {self.server_date}. Submit before ending your shift.",
                font=("Segoe UI", 9, "bold"),
                fg=t["warning_fg"],
                bg=t["warning_bg"],
                anchor="w",
            ).pack(anchor="w")

        if self.is_project_worker:
            self._render_project_report_form(parent)
        else:
            self._render_standard_report_form(parent)

    def _render_standard_report_form(self, parent: tk.Frame) -> None:
        t = self.dashboard.theme
        card = tk.Frame(
            parent,
            bg=t["bg_card"],
            padx=18,
            pady=16,
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        card.pack(fill="x", pady=(0, 12))

        tk.Label(
            card,
            text="Daily Work Summary *",
            font=("Segoe UI", 10, "bold"),
            fg=t["text_main"],
            bg=t["bg_card"],
        ).pack(anchor="w")
        tk.Label(
            card,
            text="Describe the tasks, calls, or deliverables you completed today.",
            font=("Segoe UI", 8),
            fg=t["text_muted"],
            bg=t["bg_card"],
        ).pack(anchor="w", pady=(2, 6))

        notes_txt = tk.Text(
            card,
            height=6,
            font=("Segoe UI", 9),
            bg=t["bg_input"],
            fg=t["text_main"],
            insertbackground=t["text_main"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            wrap="word",
            padx=8,
            pady=6,
        )
        notes_txt.pack(fill="x", pady=(0, 12))
        if self._daily_notes_draft:
            notes_txt.insert("1.0", self._daily_notes_draft)
        self._daily_notes_widget = notes_txt

        tk.Label(
            card,
            text="Work Links (Optional)",
            font=("Segoe UI", 9, "bold"),
            fg=t["text_main"],
            bg=t["bg_card"],
        ).pack(anchor="w")
        tk.Label(
            card,
            text="Paste one link per line (e.g. Google Sheet, Drive, or CRM URL starting with https://).",
            font=("Segoe UI", 8),
            fg=t["text_muted"],
            bg=t["bg_card"],
        ).pack(anchor="w", pady=(2, 6))

        links_txt = tk.Text(
            card,
            height=2,
            font=("Consolas", 9),
            bg=t["bg_input"],
            fg=t["text_main"],
            insertbackground=t["text_main"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            wrap="word",
            padx=8,
            pady=6,
        )
        links_txt.pack(fill="x", pady=(0, 12))
        if self._daily_links_draft:
            links_txt.insert("1.0", self._daily_links_draft)
        self._daily_links_widget = links_txt

        # Photo Attachment Row
        photo_row = tk.Frame(card, bg=t["bg_card"])
        photo_row.pack(fill="x", pady=(0, 14))

        tk.Button(
            photo_row,
            text="📎 Attach Work Screenshot / Photo",
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_pill"],
            fg=t["text_main"],
            activebackground=t["bg_card_hover"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=10,
            pady=5,
            cursor="hand2",
            command=self._on_pick_daily_photo,
        ).pack(side="left")

        if self._daily_photo_name:
            tk.Label(
                photo_row,
                text=f"Attached: {self._daily_photo_name}",
                font=("Segoe UI", 8, "bold"),
                fg=t["success_fg"],
                bg=t["bg_card"],
                padx=10,
            ).pack(side="left")
            tk.Button(
                photo_row,
                text="✕ Remove",
                font=("Segoe UI", 8),
                bg=t["bg_card"],
                fg=t["danger"],
                relief="flat",
                cursor="hand2",
                command=self._on_clear_daily_photo,
            ).pack(side="left")

        # Submit Row
        btn_row = tk.Frame(card, bg=t["bg_card"])
        btn_row.pack(fill="x")

        btn_text = "Saving Report..." if self._submitting else "✓ Submit Daily Work Report"
        self.btn_submit_daily = tk.Button(
            btn_row,
            text=btn_text,
            font=("Segoe UI", 9, "bold"),
            bg=t["accent"],
            fg="#FFFFFF",
            activebackground=t["accent_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            padx=18,
            pady=8,
            cursor="hand2",
            state="disabled" if self._submitting else "normal",
            command=self._on_submit_daily_report,
        )
        self.btn_submit_daily.pack(side="right")

    def _on_pick_daily_photo(self) -> None:
        self.snapshot_form_drafts()
        path = filedialog.askopenfilename(
            parent=self.dashboard.root,
            title="Select Work Screenshot or Photo",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp"), ("All files", "*.*")],
        )
        if not path:
            return
        ok, b64, err = encode_work_photo_base64(Path(path))
        if not ok:
            messagebox.showerror("Image Error", err, parent=self.dashboard.root)
            return
        self._daily_photo_b64 = b64
        self._daily_photo_name = Path(path).name
        self.dashboard.show_view("work_report")

    def _on_clear_daily_photo(self) -> None:
        self.snapshot_form_drafts()
        self._daily_photo_b64 = None
        self._daily_photo_name = None
        self.dashboard.show_view("work_report")

    def _on_submit_daily_report(self) -> None:
        if self._submitting:
            return
        self.snapshot_form_drafts()
        ok_val, payload, err_msg = validate_daily_work_report(
            notes=self._daily_notes_draft,
            raw_links=self._daily_links_draft,
            report_date=self.server_date,
            photo_b64=self._daily_photo_b64,
        )
        if not ok_val:
            messagebox.showwarning("Missing Information", err_msg, parent=self.dashboard.root)
            return

        self._submitting = True
        self.dashboard.show_view("work_report")

        def _worker():
            ok, msg, resp_data = self.dashboard.vm.submit_work_report(payload)
            def _done():
                self._submitting = False
                if ok:
                    self._daily_notes_draft = ""
                    self._daily_links_draft = ""
                    self._daily_photo_b64 = None
                    self._daily_photo_name = None
                    self.refresh_async(force=True)
                    messagebox.showinfo("Work Report Saved", msg, parent=self.dashboard.root)
                else:
                    messagebox.showerror("Submission Failed", msg, parent=self.dashboard.root)
                if not self.dashboard._is_closed and self.dashboard._current_tab == "work_report":
                    self.dashboard.show_view("work_report")
            try:
                self.dashboard.root.after(0, _done)
            except Exception:
                self._submitting = False

        threading.Thread(target=_worker, daemon=True, name="DailyReportSubmitWorker").start()

    # ------------------------------------------------------------------
    # PROJECT-WISE REPORT FORM (IT & VIDEO EDITOR)
    # ------------------------------------------------------------------
    def _render_project_report_form(self, parent: tk.Frame) -> None:
        t = self.dashboard.theme
        projects = list((self.workspace or {}).get("projects") or [])
        active_projects = [
            p for p in projects
            if str(p.get("status", "")).upper() not in ("CANCELLED",)
        ]

        # Quick action strip
        strip = tk.Frame(parent, bg=t["bg_app"])
        strip.pack(fill="x", pady=(0, 10))
        tk.Label(
            strip,
            text="Project Work Entries",
            font=("Segoe UI", 10, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(side="left")

        tk.Button(
            strip,
            text="+ New Project",
            font=("Segoe UI", 8, "bold"),
            bg=t["bg_pill"],
            fg=t["accent_text"],
            activebackground=t["bg_card_hover"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._open_create_project_dialog,
        ).pack(side="right")

        custom_label = "Custom / Other Project..."
        proj_map: Dict[str, Dict[str, Any]] = {}
        combo_choices: List[str] = []
        for p in active_projects:
            due = f" (Due {p['due_date']})" if p.get("due_date") else ""
            label = f"#{p['id']} · {p['title']}{due}"
            proj_map[label] = p
            combo_choices.append(label)
        combo_choices.append(custom_label)

        for idx, entry in enumerate(self._project_entries):
            card = tk.Frame(
                parent,
                bg=t["bg_card"],
                padx=16,
                pady=14,
                highlightbackground=t["border"],
                highlightthickness=1,
            )
            card.pack(fill="x", pady=(0, 12))

            hdr = tk.Frame(card, bg=t["bg_card"])
            hdr.pack(fill="x", pady=(0, 10))
            tk.Label(
                hdr,
                text=f"Project Entry #{idx + 1}",
                font=("Segoe UI", 10, "bold"),
                fg=t["text_main"],
                bg=t["bg_card"],
            ).pack(side="left")

            if len(self._project_entries) > 1:
                tk.Button(
                    hdr,
                    text="Remove",
                    font=("Segoe UI", 8, "bold"),
                    bg=t["danger_bg"],
                    fg=t["danger_fg"],
                    relief="flat",
                    padx=8,
                    pady=2,
                    cursor="hand2",
                    command=lambda i=idx: self._on_remove_project_entry(i),
                ).pack(side="right")

            # Row 1: Project picker + optional custom name
            row1 = tk.Frame(card, bg=t["bg_card"])
            row1.pack(fill="x", pady=(0, 8))

            tk.Label(row1, text="Project *", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 3))

            selected_label = custom_label
            if entry.get("project_id") is not None:
                for lbl, p in proj_map.items():
                    if int(p["id"]) == int(entry["project_id"]):
                        selected_label = lbl
                        break
            elif not entry.get("project_name") and active_projects:
                selected_label = combo_choices[0]
                entry["project_id"] = active_projects[0]["id"]
                entry["project_name"] = active_projects[0]["title"]

            proj_var = tk.StringVar(master=self.dashboard.root, value=selected_label)
            custom_name_var = tk.StringVar(master=self.dashboard.root, value=entry.get("project_name") or "")

            combo_proj = ttk.Combobox(row1, textvariable=proj_var, values=combo_choices, state="readonly")
            combo_proj.pack(fill="x")

            custom_frame = tk.Frame(row1, bg=t["bg_card"])
            custom_entry = tk.Entry(
                custom_frame,
                textvariable=custom_name_var,
                font=("Segoe UI", 9),
                bg=t["bg_input"],
                fg=t["text_main"],
                insertbackground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
            )
            tk.Label(custom_frame, text="Custom Project Name *", font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(6, 2))
            custom_entry.pack(fill="x", ipady=4)

            def _toggle_custom(_e=None, pv=proj_var, cf=custom_frame, cl=custom_label):
                if pv.get() == cl:
                    cf.pack(fill="x")
                else:
                    cf.pack_forget()

            combo_proj.bind("<<ComboboxSelected>>", _toggle_custom)
            _toggle_custom()

            # Row 2: Duration (Hours + Minutes), Status, Expected Completion Date
            row2 = tk.Frame(card, bg=t["bg_card"])
            row2.pack(fill="x", pady=(0, 8))

            dur_col = tk.Frame(row2, bg=t["bg_card"])
            dur_col.pack(side="left", padx=(0, 14))
            tk.Label(dur_col, text="Duration (Hrs / Mins) *", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 3))
            dur_inputs = tk.Frame(dur_col, bg=t["bg_card"])
            dur_inputs.pack(anchor="w")

            hours_var = tk.StringVar(master=self.dashboard.root, value=str(entry.get("hours") or ""))
            minutes_var = tk.StringVar(master=self.dashboard.root, value=str(entry.get("minutes") or ""))

            tk.Entry(
                dur_inputs,
                textvariable=hours_var,
                width=5,
                font=("Segoe UI", 9),
                bg=t["bg_input"],
                fg=t["text_main"],
                insertbackground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
            ).pack(side="left", ipady=4)
            tk.Label(dur_inputs, text="h", font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"], padx=4).pack(side="left")
            tk.Entry(
                dur_inputs,
                textvariable=minutes_var,
                width=5,
                font=("Segoe UI", 9),
                bg=t["bg_input"],
                fg=t["text_main"],
                insertbackground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
            ).pack(side="left", ipady=4)
            tk.Label(dur_inputs, text="m", font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"], padx=4).pack(side="left")

            status_col = tk.Frame(row2, bg=t["bg_card"])
            status_col.pack(side="left", padx=(0, 14))
            tk.Label(status_col, text="Status *", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 3))
            status_var = tk.StringVar(master=self.dashboard.root, value=str(entry.get("status") or "In Progress"))
            combo_st = ttk.Combobox(status_col, textvariable=status_var, values=list(PROJECT_WORK_STATUSES), state="readonly", width=13)
            combo_st.pack(anchor="w")

            exp_col = tk.Frame(row2, bg=t["bg_card"])
            exp_col.pack(side="left", fill="x", expand=True)
            tk.Label(exp_col, text="Expected Completion (YYYY-MM-DD)", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 3))
            exp_row = tk.Frame(exp_col, bg=t["bg_card"])
            exp_row.pack(anchor="w")

            exp_date_var = tk.StringVar(master=self.dashboard.root, value=str(entry.get("expected_completion_date") or ""))
            exp_entry = tk.Entry(
                exp_row,
                textvariable=exp_date_var,
                width=13,
                font=("Consolas", 9),
                bg=t["bg_input"],
                fg=t["text_main"],
                insertbackground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
            )
            exp_entry.pack(side="left", ipady=4, padx=(0, 6))

            quick_btns: List[tk.Button] = []
            for days_add in (1, 3, 7):
                qb = tk.Button(
                    exp_row,
                    text=f"+{days_add}d",
                    font=("Segoe UI", 7, "bold"),
                    bg=t["bg_pill"],
                    fg=t["text_muted"],
                    relief="flat",
                    padx=6,
                    pady=3,
                    cursor="hand2",
                    command=lambda d=days_add, v=exp_date_var: v.set((date.today() + timedelta(days=d)).isoformat()),
                )
                qb.pack(side="left", padx=(0, 3))
                quick_btns.append(qb)

            def _toggle_exp(_e=None, sv=status_var, ee=exp_entry, qbs=quick_btns):
                st = "disabled" if sv.get() == "Completed" else "normal"
                ee.configure(state=st)
                for b in qbs:
                    b.configure(state=st)

            combo_st.bind("<<ComboboxSelected>>", _toggle_exp)
            _toggle_exp()

            # Row 3: Work Notes
            tk.Label(card, text="Work Progress Notes", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 3))
            notes_w = tk.Text(
                card,
                height=3,
                font=("Segoe UI", 9),
                bg=t["bg_input"],
                fg=t["text_main"],
                insertbackground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
                wrap="word",
                padx=8,
                pady=5,
            )
            notes_w.pack(fill="x", pady=(0, 8))
            if entry.get("notes"):
                notes_w.insert("1.0", entry["notes"])

            # Row 4: Reference Link + Optional Photo
            row4 = tk.Frame(card, bg=t["bg_card"])
            row4.pack(fill="x")

            link_col = tk.Frame(row4, bg=t["bg_card"])
            link_col.pack(side="left", fill="x", expand=True, padx=(0, 10))
            tk.Label(link_col, text="Reference Link (Optional)", font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 2))
            ref_link_var = tk.StringVar(master=self.dashboard.root, value=str(entry.get("reference_link") or ""))
            tk.Entry(
                link_col,
                textvariable=ref_link_var,
                font=("Consolas", 8),
                bg=t["bg_input"],
                fg=t["text_main"],
                insertbackground=t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
            ).pack(fill="x", ipady=4)

            photo_col = tk.Frame(row4, bg=t["bg_card"])
            photo_col.pack(side="right", anchor="s")
            tk.Button(
                photo_col,
                text=("📎 " + entry["photo_name"][:16]) if entry.get("photo_name") else "📎 Attach Photo",
                font=("Segoe UI", 8, "bold"),
                bg=t["success_bg"] if entry.get("photo_name") else t["bg_pill"],
                fg=t["success_fg"] if entry.get("photo_name") else t["text_main"],
                relief="flat",
                highlightbackground=t["border"],
                highlightthickness=1,
                padx=9,
                pady=4,
                cursor="hand2",
                command=lambda i=idx: self._on_pick_entry_photo(i),
            ).pack(side="left")

            if entry.get("photo_name"):
                tk.Button(
                    photo_col,
                    text="✕",
                    font=("Segoe UI", 8, "bold"),
                    bg=t["bg_card"],
                    fg=t["danger"],
                    relief="flat",
                    cursor="hand2",
                    command=lambda i=idx: self._on_clear_entry_photo(i),
                ).pack(side="left", padx=(4, 0))

            self._entry_widgets.append(
                {
                    "project_var": proj_var,
                    "project_map": proj_map,
                    "custom_name_var": custom_name_var,
                    "hours_var": hours_var,
                    "minutes_var": minutes_var,
                    "status_var": status_var,
                    "exp_date_var": exp_date_var,
                    "ref_link_var": ref_link_var,
                    "notes_widget": notes_w,
                }
            )

        # Bottom Action Row
        action_bar = tk.Frame(parent, bg=t["bg_app"])
        action_bar.pack(fill="x", pady=(4, 14))

        tk.Button(
            action_bar,
            text="+ Add Another Project Entry",
            font=("Segoe UI", 9, "bold"),
            bg=t["bg_card"],
            fg=t["accent_text"],
            activebackground=t["bg_card_hover"],
            relief="flat",
            highlightbackground=t["border"],
            highlightthickness=1,
            padx=12,
            pady=7,
            cursor="hand2",
            command=self._on_add_project_entry,
        ).pack(side="left")

        btn_label = "Saving Report..." if self._submitting else "✓ Submit Project Work Report"
        self.btn_submit_projects = tk.Button(
            action_bar,
            text=btn_label,
            font=("Segoe UI", 9, "bold"),
            bg=t["accent"],
            fg="#FFFFFF",
            activebackground=t["accent_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            padx=18,
            pady=8,
            cursor="hand2",
            state="disabled" if self._submitting else "normal",
            command=self._on_submit_project_report,
        )
        self.btn_submit_projects.pack(side="right")

    def _on_add_project_entry(self) -> None:
        self.snapshot_form_drafts()
        self._project_entries.append(self._new_project_entry())
        self.dashboard.show_view("work_report")

    def _on_remove_project_entry(self, index: int) -> None:
        self.snapshot_form_drafts()
        if len(self._project_entries) > 1 and 0 <= index < len(self._project_entries):
            self._project_entries.pop(index)
            self.dashboard.show_view("work_report")

    def _on_pick_entry_photo(self, index: int) -> None:
        self.snapshot_form_drafts()
        path = filedialog.askopenfilename(
            parent=self.dashboard.root,
            title="Select Project Work Screenshot",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp"), ("All files", "*.*")],
        )
        if not path:
            return
        ok, b64, err = encode_work_photo_base64(Path(path))
        if not ok:
            messagebox.showerror("Image Error", err, parent=self.dashboard.root)
            return
        self._project_entries[index]["photo"] = b64
        self._project_entries[index]["photo_name"] = Path(path).name
        self.dashboard.show_view("work_report")

    def _on_clear_entry_photo(self, index: int) -> None:
        self.snapshot_form_drafts()
        self._project_entries[index]["photo"] = None
        self._project_entries[index]["photo_name"] = None
        self.dashboard.show_view("work_report")

    def _on_submit_project_report(self) -> None:
        if self._submitting:
            return
        self.snapshot_form_drafts()
        ok_val, payload, err_msg = validate_project_work_entries(
            entries=self._project_entries,
            report_date=self.server_date,
        )
        if not ok_val:
            messagebox.showwarning("Missing Information", err_msg, parent=self.dashboard.root)
            return

        self._submitting = True
        self.dashboard.show_view("work_report")

        def _worker():
            ok, msg, _resp = self.dashboard.vm.submit_work_report(payload)
            def _done():
                self._submitting = False
                if ok:
                    self._project_entries = [self._new_project_entry()]
                    self.refresh_async(force=True)
                    messagebox.showinfo("Project Work Report Saved", msg, parent=self.dashboard.root)
                else:
                    # Preserve entries & client UUIDs intact on failure for safe idempotent retry
                    messagebox.showerror("Submission Failed", msg, parent=self.dashboard.root)
                if not self.dashboard._is_closed and self.dashboard._current_tab == "work_report":
                    self.dashboard.show_view("work_report")
            try:
                self.dashboard.root.after(0, _done)
            except Exception:
                self._submitting = False

        threading.Thread(target=_worker, daemon=True, name="ProjectReportSubmitWorker").start()

    # ------------------------------------------------------------------
    # SUBTAB 2: MY PROJECTS (IT & VIDEO EDITOR)
    # ------------------------------------------------------------------
    def _render_projects_subtab(self, parent: tk.Frame) -> None:
        t = self.dashboard.theme
        projects = list((self.workspace or {}).get("projects") or [])

        bar = tk.Frame(parent, bg=t["bg_app"])
        bar.pack(fill="x", pady=(0, 10))
        tk.Label(
            bar,
            text=f"Assigned & Self-Created Projects ({len(projects)})",
            font=("Segoe UI", 10, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(side="left")

        tk.Button(
            bar,
            text="+ New Project",
            font=("Segoe UI", 8, "bold"),
            bg=t["accent"],
            fg="#FFFFFF",
            activebackground=t["accent_hover"],
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
            command=self._open_create_project_dialog,
        ).pack(side="right")

        if not projects:
            empty = tk.Frame(parent, bg=t["bg_card"], padx=20, pady=24, highlightbackground=t["border"], highlightthickness=1)
            empty.pack(fill="x")
            tk.Label(
                empty,
                text="No projects assigned yet. Click '+ New Project' to create one.",
                font=("Segoe UI", 9),
                fg=t["text_muted"],
                bg=t["bg_card"],
            ).pack()
            return

        for p in projects:
            card = tk.Frame(
                parent,
                bg=t["bg_card"],
                padx=16,
                pady=12,
                highlightbackground=t["border"],
                highlightthickness=1,
            )
            card.pack(fill="x", pady=(0, 10))

            top = tk.Frame(card, bg=t["bg_card"])
            top.pack(fill="x")

            tk.Label(
                top,
                text=f"#{p['id']} · {p['title']}",
                font=("Segoe UI", 10, "bold"),
                fg=t["text_main"],
                bg=t["bg_card"],
            ).pack(side="left")

            st_val = str(p.get("status", "")).upper()
            if st_val == "COMPLETED":
                s_bg, s_fg = t["success_bg"], t["success_fg"]
            elif st_val == "PENDING_REVIEW":
                s_bg, s_fg = t["purple_bg"], t["purple_fg"]
            elif p.get("is_overdue"):
                s_bg, s_fg = t["danger_bg"], t["danger_fg"]
            else:
                s_bg, s_fg = t["blue_bg"], t["blue_fg"]

            tk.Label(
                top,
                text=p.get("status_display") or st_val,
                font=("Segoe UI", 7, "bold"),
                bg=s_bg,
                fg=s_fg,
                padx=8,
                pady=2,
            ).pack(side="right")

            due_text = f"Due: {p['due_date']}" if p.get("due_date") else "Due: Not set"
            if p.get("is_overdue"):
                due_text += " (OVERDUE)"
            meta = f"Priority: {p.get('priority_display') or p.get('priority')}  ·  {due_text}"
            tk.Label(
                card,
                text=meta,
                font=("Segoe UI", 8),
                fg=t["danger"] if p.get("is_overdue") else t["text_muted"],
                bg=t["bg_card"],
            ).pack(anchor="w", pady=(4, 4))

            if p.get("description"):
                tk.Label(
                    card,
                    text=str(p["description"])[:220],
                    font=("Segoe UI", 8),
                    fg=t["text_muted"],
                    bg=t["bg_card"],
                    wraplength=680,
                    justify="left",
                ).pack(anchor="w", pady=(0, 6))

            pend_ext = p.get("pending_due_date_request")
            if isinstance(pend_ext, dict):
                tk.Label(
                    card,
                    text=f"⏳ Due-date extension pending: requested {pend_ext.get('requested_due_date')}",
                    font=("Segoe UI", 8, "bold"),
                    fg=t["warning_fg"],
                    bg=t["warning_bg"],
                    padx=8,
                    pady=3,
                ).pack(anchor="w", pady=(0, 6))

            actions = tk.Frame(card, bg=t["bg_card"])
            actions.pack(fill="x", pady=(4, 0))

            tk.Button(
                actions,
                text="Log Work →",
                font=("Segoe UI", 8, "bold"),
                bg=t["accent_soft"],
                fg=t["accent_text"],
                relief="flat",
                padx=10,
                pady=4,
                cursor="hand2",
                command=lambda proj=p: self._log_work_for_project(proj),
            ).pack(side="left", padx=(0, 8))

            if p.get("can_request_due_date_extension") and not pend_ext:
                tk.Button(
                    actions,
                    text="Request Extend Due Date",
                    font=("Segoe UI", 8, "bold"),
                    bg=t["bg_pill"],
                    fg=t["text_main"],
                    relief="flat",
                    highlightbackground=t["border"],
                    highlightthickness=1,
                    padx=10,
                    pady=4,
                    cursor="hand2",
                    command=lambda proj=p: self._open_due_date_extension_dialog(proj),
                ).pack(side="left", padx=(0, 8))

            if p.get("can_request_completion"):
                tk.Button(
                    actions,
                    text="✓ Request Completion",
                    font=("Segoe UI", 8, "bold"),
                    bg=t["success_bg"],
                    fg=t["success_fg"],
                    relief="flat",
                    padx=10,
                    pady=4,
                    cursor="hand2",
                    command=lambda proj=p: self._on_request_project_completion(proj),
                ).pack(side="left")

    def _log_work_for_project(self, proj: Dict[str, Any]) -> None:
        self._project_entries = [self._new_project_entry(project_id=int(proj["id"]), project_name=str(proj["title"]))]
        self.subtab = "report"
        self.dashboard.show_view("work_report")

    def _on_request_project_completion(self, proj: Dict[str, Any]) -> None:
        if not messagebox.askyesno(
            "Request Completion Review",
            f"Submit '{proj['title']}' to Admin for completion review?",
            parent=self.dashboard.root,
        ):
            return

        def _worker():
            ok, msg = self.dashboard.vm.request_project_completion(int(proj["id"]))
            def _done():
                if ok:
                    self.refresh_async(force=True)
                    messagebox.showinfo("Completion Requested", msg, parent=self.dashboard.root)
                else:
                    messagebox.showerror("Request Failed", msg, parent=self.dashboard.root)
            try:
                self.dashboard.root.after(0, _done)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="ProjectCompletionWorker").start()

    def _open_create_project_dialog(self) -> None:
        t = self.dashboard.theme
        dlg = tk.Toplevel(self.dashboard.root)
        dlg.title("Create New Project")
        dlg.configure(bg=t["bg_card"])
        dlg.transient(self.dashboard.root)
        dlg.grab_set()

        # Pinned footer packed FIRST so Create Project / Cancel buttons never clip at any DPI
        footer_wrap = tk.Frame(dlg, bg=t["bg_card"])
        footer_wrap.pack(side="bottom", fill="x")
        tk.Frame(footer_wrap, bg=t["border"], height=1).pack(side="top", fill="x")
        btn_bar = tk.Frame(footer_wrap, bg=t["bg_card"], padx=20, pady=12)
        btn_bar.pack(side="top", fill="x")

        scroll_wrap, _canvas, body = make_scrollable_frame(dlg, bg=t["bg_card"], pad_x=20, pad_y=16)
        scroll_wrap.pack(side="top", fill="both", expand=True)

        tk.Label(body, text="New Project", font=("Segoe UI", 12, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(anchor="w", pady=(0, 10))

        tk.Label(body, text="Project Title *", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w")
        title_var = tk.StringVar(master=dlg)
        e_title = tk.Entry(body, textvariable=title_var, font=("Segoe UI", 9), bg=t["bg_input"], fg=t["text_main"], relief="flat", highlightbackground=t["border"], highlightthickness=1)
        e_title.pack(fill="x", ipady=5, pady=(2, 8))
        e_title.focus_set()

        row = tk.Frame(body, bg=t["bg_card"])
        row.pack(fill="x", pady=(0, 8))
        c1 = tk.Frame(row, bg=t["bg_card"])
        c1.pack(side="left", fill="x", expand=True, padx=(0, 8))
        tk.Label(c1, text="Priority", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w")
        prio_var = tk.StringVar(master=dlg, value="MEDIUM")
        ttk.Combobox(c1, textvariable=prio_var, values=["LOW", "MEDIUM", "HIGH", "URGENT"], state="readonly").pack(fill="x", pady=(2, 0))

        c2 = tk.Frame(row, bg=t["bg_card"])
        c2.pack(side="left", fill="x", expand=True)
        tk.Label(c2, text="Due Date (YYYY-MM-DD)", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w")
        due_var = tk.StringVar(master=dlg, value=(date.today() + timedelta(days=7)).isoformat())
        tk.Entry(c2, textvariable=due_var, font=("Consolas", 9), bg=t["bg_input"], fg=t["text_main"], relief="flat", highlightbackground=t["border"], highlightthickness=1).pack(fill="x", ipady=4, pady=(2, 0))

        tk.Label(body, text="Description (Optional)", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w")
        desc_txt = tk.Text(body, height=4, font=("Segoe UI", 9), bg=t["bg_input"], fg=t["text_main"], relief="flat", highlightbackground=t["border"], highlightthickness=1, wrap="word", padx=6, pady=4)
        desc_txt.pack(fill="x", pady=(2, 8))

        lbl_err = tk.Label(body, text="", font=("Segoe UI", 8, "bold"), fg=t["danger"], bg=t["bg_card"], justify="left", anchor="w", wraplength=400)
        lbl_err.pack(fill="x", anchor="w", pady=(0, 6))
        bind_dynamic_wraplength(body, [lbl_err], pad=40)

        def _submit():
            title = title_var.get().strip()
            if not title:
                lbl_err.configure(text="Please enter a project title.")
                return
            due_str = due_var.get().strip()
            if due_str:
                ok_d, due_str, err_d = validate_iso_date(due_str)
                if not ok_d:
                    lbl_err.configure(text=err_d)
                    return
            payload = {
                "title": title,
                "priority": prio_var.get(),
                "description": desc_txt.get("1.0", "end-1c").strip(),
                "due_date": due_str or None,
            }
            btn_ok.configure(state="disabled", text="Creating...")

            def _worker():
                ok, msg, _ = self.dashboard.vm.create_project(payload)
                def _done():
                    if ok:
                        try:
                            dlg.destroy()
                        except Exception:
                            pass
                        self.refresh_async(force=True)
                        messagebox.showinfo("Project Created", msg, parent=self.dashboard.root)
                    else:
                        btn_ok.configure(state="normal", text="Create Project")
                        lbl_err.configure(text=msg)
                try:
                    self.dashboard.root.after(0, _done)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True, name="CreateProjectWorker").start()

        tk.Button(btn_bar, text="Cancel", font=("Segoe UI", 9), bg=t["bg_pill"], fg=t["text_muted"], relief="flat", padx=14, pady=6, command=dlg.destroy).pack(side="right", padx=(8, 0))
        btn_ok = tk.Button(btn_bar, text="Create Project", font=("Segoe UI", 9, "bold"), bg=t["accent"], fg="#FFFFFF", relief="flat", padx=14, pady=6, cursor="hand2", command=_submit)
        btn_ok.pack(side="right")

        fit_and_center_window(dlg, base_w=490, base_h=410, min_w=400, min_h=330, resizable=True, parent=self.dashboard.root)

    def _open_due_date_extension_dialog(self, proj: Dict[str, Any]) -> None:
        t = self.dashboard.theme
        dlg = tk.Toplevel(self.dashboard.root)
        dlg.title(f"Extend Due Date — {proj['title']}")
        dlg.configure(bg=t["bg_card"])
        dlg.transient(self.dashboard.root)
        dlg.grab_set()

        # Pinned footer packed FIRST so Submit Request / Cancel buttons never clip at any DPI
        footer_wrap = tk.Frame(dlg, bg=t["bg_card"])
        footer_wrap.pack(side="bottom", fill="x")
        tk.Frame(footer_wrap, bg=t["border"], height=1).pack(side="top", fill="x")
        btn_bar = tk.Frame(footer_wrap, bg=t["bg_card"], padx=20, pady=12)
        btn_bar.pack(side="top", fill="x")

        scroll_wrap, _canvas, body = make_scrollable_frame(dlg, bg=t["bg_card"], pad_x=20, pad_y=16)
        scroll_wrap.pack(side="top", fill="both", expand=True)

        tk.Label(body, text="Request Due-Date Extension", font=("Segoe UI", 11, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(anchor="w")
        lbl_proj = tk.Label(
            body,
            text=f"Project: {proj['title']}  ·  Current Due: {proj.get('due_date') or 'Not set'}",
            font=("Segoe UI", 8),
            fg=t["text_muted"],
            bg=t["bg_card"],
            justify="left",
            anchor="w",
            wraplength=420,
        )
        lbl_proj.pack(fill="x", anchor="w", pady=(2, 10))

        default_date = (date.today() + timedelta(days=5)).isoformat()
        tk.Label(body, text="Requested New Due Date (YYYY-MM-DD) *", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w")
        date_var = tk.StringVar(master=dlg, value=default_date)
        tk.Entry(body, textvariable=date_var, font=("Consolas", 9), bg=t["bg_input"], fg=t["text_main"], relief="flat", highlightbackground=t["border"], highlightthickness=1).pack(fill="x", ipady=4, pady=(2, 8))

        tk.Label(body, text="Reason for Extension *", font=("Segoe UI", 8, "bold"), fg=t["text_muted"], bg=t["bg_card"]).pack(anchor="w")
        reason_txt = tk.Text(body, height=4, font=("Segoe UI", 9), bg=t["bg_input"], fg=t["text_main"], relief="flat", highlightbackground=t["border"], highlightthickness=1, wrap="word", padx=6, pady=4)
        reason_txt.pack(fill="x", pady=(2, 6))

        lbl_err = tk.Label(body, text="", font=("Segoe UI", 8, "bold"), fg=t["danger"], bg=t["bg_card"], justify="left", anchor="w", wraplength=420)
        lbl_err.pack(fill="x", anchor="w", pady=(0, 6))
        bind_dynamic_wraplength(body, [lbl_proj, lbl_err], pad=40)

        def _submit():
            ok_d, clean_d, err_d = validate_iso_date(date_var.get())
            if not ok_d:
                lbl_err.configure(text=err_d)
                return
            reason = reason_txt.get("1.0", "end-1c").strip()
            if not reason:
                lbl_err.configure(text="Please enter a reason for the extension.")
                return
            btn_ok.configure(state="disabled", text="Submitting...")

            def _worker():
                ok, msg = self.dashboard.vm.request_project_due_date_extension(int(proj["id"]), clean_d, reason)
                def _done():
                    if ok:
                        try:
                            dlg.destroy()
                        except Exception:
                            pass
                        self.refresh_async(force=True)
                        messagebox.showinfo("Extension Requested", msg, parent=self.dashboard.root)
                    else:
                        btn_ok.configure(state="normal", text="Submit Request")
                        lbl_err.configure(text=msg)
                try:
                    self.dashboard.root.after(0, _done)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True, name="DueDateExtWorker").start()

        tk.Button(btn_bar, text="Cancel", font=("Segoe UI", 9), bg=t["bg_pill"], fg=t["text_muted"], relief="flat", padx=14, pady=6, command=dlg.destroy).pack(side="right", padx=(8, 0))
        btn_ok = tk.Button(btn_bar, text="Submit Request", font=("Segoe UI", 9, "bold"), bg=t["accent"], fg="#FFFFFF", relief="flat", padx=14, pady=6, cursor="hand2", command=_submit)
        btn_ok.pack(side="right")

        fit_and_center_window(dlg, base_w=490, base_h=350, min_w=400, min_h=290, resizable=True, parent=self.dashboard.root)

    # ------------------------------------------------------------------
    # SUBTAB 3: REPORT & SHIFT REQUEST HISTORY
    # ------------------------------------------------------------------
    def _render_history_subtab(self, parent: tk.Frame) -> None:
        t = self.dashboard.theme
        reports = list((self.workspace or {}).get("recent_reports") or [])
        att_reqs = list((self.workspace or {}).get("attendance_requests") or [])

        tk.Label(
            parent,
            text="Submitted Work Reports (Last 14 Days)",
            font=("Segoe UI", 10, "bold"),
            fg=t["text_main"],
            bg=t["bg_app"],
        ).pack(anchor="w", pady=(0, 8))

        if not reports:
            box = tk.Frame(parent, bg=t["bg_card"], padx=18, pady=20, highlightbackground=t["border"], highlightthickness=1)
            box.pack(fill="x", pady=(0, 14))
            tk.Label(box, text="No work reports submitted yet.", font=("Segoe UI", 9), fg=t["text_muted"], bg=t["bg_card"]).pack()
        else:
            for rep in reports:
                card = tk.Frame(parent, bg=t["bg_card"], padx=14, pady=10, highlightbackground=t["border"], highlightthickness=1)
                card.pack(fill="x", pady=(0, 8))

                hdr = tk.Frame(card, bg=t["bg_card"])
                hdr.pack(fill="x")
                tk.Label(hdr, text=str(rep.get("date", "")), font=("Segoe UI", 9, "bold"), fg=t["text_main"], bg=t["bg_card"]).pack(side="left")

                badges = []
                if rep.get("entries_count"):
                    badges.append(f"{rep['entries_count']} project(s) · {rep.get('total_project_formatted', '0m')}")
                if rep.get("work_links"):
                    badges.append(f"{len(rep['work_links'])} link(s)")
                if rep.get("has_photo"):
                    badges.append("📎 Photo")
                if badges:
                    tk.Label(hdr, text="  ·  ".join(badges), font=("Segoe UI", 8, "bold"), fg=t["accent_text"], bg=t["accent_soft"], padx=8, pady=2).pack(side="right")

                entries = rep.get("project_reports") or []
                if entries:
                    for item in entries:
                        line = f"• {item.get('project_name', 'Project')} [{item.get('status', '')}] — {item.get('duration') or format_minutes_to_duration(int(item.get('duration_minutes') or 0))}"
                        if item.get("notes"):
                            line += f": {str(item['notes'])[:120]}"
                        tk.Label(card, text=line, font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"], wraplength=680, justify="left").pack(anchor="w", pady=(3, 0))
                elif rep.get("notes"):
                    tk.Label(card, text=str(rep["notes"])[:320], font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"], wraplength=680, justify="left").pack(anchor="w", pady=(4, 0))

        if att_reqs:
            tk.Label(
                parent,
                text="Early Shift End & Attendance Requests",
                font=("Segoe UI", 10, "bold"),
                fg=t["text_main"],
                bg=t["bg_app"],
            ).pack(anchor="w", pady=(10, 8))

            for req in att_reqs[:6]:
                rc = tk.Frame(parent, bg=t["bg_card"], padx=14, pady=9, highlightbackground=t["border"], highlightthickness=1)
                rc.pack(fill="x", pady=(0, 8))

                rh = tk.Frame(rc, bg=t["bg_card"])
                rh.pack(fill="x")
                tk.Label(
                    rh,
                    text=f"{req.get('date', '')} · {req.get('request_type_display') or req.get('request_type')}",
                    font=("Segoe UI", 9, "bold"),
                    fg=t["text_main"],
                    bg=t["bg_card"],
                ).pack(side="left")

                st_u = str(req.get("status", "")).upper()
                if st_u == "APPROVED":
                    bg, fg = t["success_bg"], t["success_fg"]
                elif st_u == "REJECTED":
                    bg, fg = t["danger_bg"], t["danger_fg"]
                else:
                    bg, fg = t["warning_bg"], t["warning_fg"]
                tk.Label(rh, text=req.get("status_display") or st_u, font=("Segoe UI", 7, "bold"), bg=bg, fg=fg, padx=8, pady=2).pack(side="right")

                tk.Label(rc, text=str(req.get("reason", ""))[:220], font=("Segoe UI", 8), fg=t["text_muted"], bg=t["bg_card"], wraplength=680, justify="left").pack(anchor="w", pady=(3, 0))


def open_early_end_request_dialog(
    dashboard: Any,
    policy_message: str,
    session_id: Optional[int] = None,
) -> None:
    """Opens a modal dialog letting an employee submit an Early Shift End request right from Desktop."""
    t = dashboard.theme
    dlg = tk.Toplevel(dashboard.root)
    dlg.title("Request Early Shift End")
    dlg.configure(bg=t["bg_card"])
    dlg.transient(dashboard.root)
    dlg.grab_set()

    # Pinned footer packed FIRST so Submit Request / Cancel buttons never clip at any DPI
    footer_wrap = tk.Frame(dlg, bg=t["bg_card"])
    footer_wrap.pack(side="bottom", fill="x")
    tk.Frame(footer_wrap, bg=t["border"], height=1).pack(side="top", fill="x")
    btn_bar = tk.Frame(footer_wrap, bg=t["bg_card"], padx=20, pady=12)
    btn_bar.pack(side="top", fill="x")

    scroll_wrap, _canvas, body = make_scrollable_frame(dlg, bg=t["bg_card"], pad_x=20, pad_y=16)
    scroll_wrap.pack(side="top", fill="both", expand=True)

    tk.Label(
        body,
        text="Early Shift End Approval Required",
        font=("Segoe UI", 11, "bold"),
        fg=t["text_main"],
        bg=t["bg_card"],
    ).pack(anchor="w")

    lbl_policy = tk.Label(
        body,
        text=policy_message,
        font=("Segoe UI", 8),
        fg=t["warning_fg"],
        bg=t["warning_bg"],
        padx=10,
        pady=6,
        wraplength=420,
        justify="left",
        anchor="w",
    )
    lbl_policy.pack(fill="x", pady=(8, 10))

    tk.Label(
        body,
        text="Reason for ending shift early (min 10 characters) *",
        font=("Segoe UI", 8, "bold"),
        fg=t["text_muted"],
        bg=t["bg_card"],
    ).pack(anchor="w")

    reason_txt = tk.Text(
        body,
        height=4,
        font=("Segoe UI", 9),
        bg=t["bg_input"],
        fg=t["text_main"],
        insertbackground=t["text_main"],
        relief="flat",
        highlightbackground=t["border"],
        highlightthickness=1,
        wrap="word",
        padx=8,
        pady=6,
    )
    reason_txt.pack(fill="x", pady=(3, 6))
    reason_txt.focus_set()

    lbl_err = tk.Label(body, text="", font=("Segoe UI", 8, "bold"), fg=t["danger"], bg=t["bg_card"], justify="left", anchor="w", wraplength=420)
    lbl_err.pack(fill="x", anchor="w", pady=(0, 6))
    bind_dynamic_wraplength(body, [lbl_policy, lbl_err], pad=44)

    def _submit():
        reason = reason_txt.get("1.0", "end-1c").strip()
        if len(reason) < 10:
            lbl_err.configure(text="Please provide at least 10 characters explaining why you need to end early.")
            return
        btn_ok.configure(state="disabled", text="Submitting...")

        def _worker():
            ok, msg = dashboard.vm.submit_early_end_request(reason=reason, session_id=session_id)
            def _done():
                if ok:
                    try:
                        dlg.destroy()
                    except Exception:
                        pass
                    messagebox.showinfo(
                        "Request Submitted",
                        f"{msg}\n\nOnce an Admin approves your request, click End Shift again to clock out.",
                        parent=dashboard.root,
                    )
                else:
                    btn_ok.configure(state="normal", text="Submit Request")
                    lbl_err.configure(text=msg)
            try:
                dashboard.root.after(0, _done)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="EarlyEndRequestWorker").start()

    tk.Button(btn_bar, text="Cancel", font=("Segoe UI", 9), bg=t["bg_pill"], fg=t["text_muted"], relief="flat", padx=14, pady=6, command=dlg.destroy).pack(side="right", padx=(8, 0))
    btn_ok = tk.Button(btn_bar, text="Submit Request", font=("Segoe UI", 9, "bold"), bg=t["accent"], fg="#FFFFFF", relief="flat", padx=14, pady=6, cursor="hand2", command=_submit)
    btn_ok.pack(side="right")

    fit_and_center_window(dlg, base_w=500, base_h=360, min_w=420, min_h=300, resizable=True, parent=dashboard.root)
