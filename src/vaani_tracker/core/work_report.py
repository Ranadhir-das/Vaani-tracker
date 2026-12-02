"""Validation, formatting, and payload helpers for Desktop Tracker Work Reports."""

from __future__ import annotations

import base64
from datetime import date, datetime
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import uuid

PROJECT_WORK_STATUSES = ("In Progress", "Completed", "Pending")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HTTP_URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)


def generate_client_entry_id() -> str:
    """Generates a unique RFC4122 UUIDv4 for idempotent project report submission."""
    return str(uuid.uuid4())


def format_minutes_to_duration(total_minutes: int) -> str:
    """Formats total minutes into a human-readable string like '2h 30m' or '45m'."""
    mins = max(0, int(total_minutes))
    hours, rem = divmod(mins, 60)
    if hours and rem:
        return f"{hours}h {rem}m"
    if hours:
        return f"{hours}h"
    return f"{rem}m"


def parse_hours_minutes(hours_raw: Any, minutes_raw: Any) -> Tuple[bool, int, str]:
    """Parses hours and minutes text fields into total integer minutes (1..1440)."""
    h_str = str(hours_raw if hours_raw is not None else "").strip()
    m_str = str(minutes_raw if minutes_raw is not None else "").strip()
    try:
        hours = int(h_str) if h_str else 0
        mins = int(m_str) if m_str else 0
    except ValueError:
        return False, 0, "Hours and minutes must be whole numbers."
    if hours < 0 or mins < 0:
        return False, 0, "Hours and minutes cannot be negative."
    total = hours * 60 + mins
    if total <= 0:
        return False, 0, "Please enter work duration (at least 1 minute)."
    if total > 1440:
        return False, 0, "Work duration cannot exceed 24 hours (1440 minutes)."
    return True, total, ""


def validate_iso_date(date_str: str) -> Tuple[bool, str, str]:
    """Validates a YYYY-MM-DD date string."""
    cleaned = (date_str or "").strip()
    if not _ISO_DATE_RE.match(cleaned):
        return False, "", "Date must be in YYYY-MM-DD format (e.g. 2026-12-05)."
    try:
        datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError:
        return False, "", "Please enter a valid calendar date (YYYY-MM-DD)."
    return True, cleaned, ""


def parse_work_links(raw_text: str) -> Tuple[bool, List[str], str]:
    """Parses newline- or comma-separated http(s) work links."""
    links: List[str] = []
    for chunk in re.split(r"[\r\n,]+", raw_text or ""):
        link = chunk.strip()
        if not link:
            continue
        if not _HTTP_URL_RE.match(link):
            return False, [], f"Invalid link '{link}'. Links must start with http:// or https://."
        if link not in links:
            links.append(link)
    if len(links) > 30:
        return False, [], "You can attach at most 30 work links per daily report."
    return True, links, ""


def validate_daily_work_report(
    *,
    notes: str,
    raw_links: str = "",
    report_date: Optional[str] = None,
    photo_b64: Optional[str] = None,
) -> Tuple[bool, Dict[str, Any], str]:
    """Validates and builds payload for a standard daily Work Report."""
    clean_notes = (notes or "").strip()
    if not clean_notes:
        return False, {}, "Please enter a summary of your work completed today."
    if len(clean_notes) > 10000:
        return False, {}, "Work notes cannot exceed 10,000 characters."

    ok_links, links, err_links = parse_work_links(raw_links)
    if not ok_links:
        return False, {}, err_links

    date_val = (report_date or date.today().isoformat()).strip()
    ok_date, clean_date, err_date = validate_iso_date(date_val)
    if not ok_date:
        return False, {}, err_date

    payload: Dict[str, Any] = {
        "date": clean_date,
        "notes": clean_notes,
        "work_links": links,
    }
    if photo_b64 and photo_b64.strip():
        payload["photo"] = photo_b64.strip()
    return True, payload, ""


def validate_project_work_entries(
    *,
    entries: List[Dict[str, Any]],
    report_date: Optional[str] = None,
    general_notes: str = "",
) -> Tuple[bool, Dict[str, Any], str]:
    """Validates and builds canonical payload for IT / Video Editor project-wise Work Reports."""
    if not entries:
        return False, {}, "Please add at least one project work entry."

    date_val = (report_date or date.today().isoformat()).strip()
    ok_date, clean_date, err_date = validate_iso_date(date_val)
    if not ok_date:
        return False, {}, err_date

    built_items: List[Dict[str, Any]] = []
    for idx, entry in enumerate(entries, start=1):
        prefix = f"Project {idx}: "
        project_name = str(entry.get("project_name") or "").strip()
        if not project_name:
            return False, {}, f"{prefix}Please select or enter a project name."

        ok_dur, total_mins, err_dur = parse_hours_minutes(entry.get("hours"), entry.get("minutes"))
        if not ok_dur:
            return False, {}, f"{prefix}{err_dur}"

        status_val = str(entry.get("status") or "In Progress").strip()
        if status_val not in PROJECT_WORK_STATUSES:
            return False, {}, f"{prefix}Invalid status '{status_val}'."

        expected_date = ""
        if status_val != "Completed":
            ok_exp, clean_exp, err_exp = validate_iso_date(str(entry.get("expected_completion_date") or ""))
            if not ok_exp:
                return False, {}, f"{prefix}Expected completion date required ({err_exp})"
            expected_date = clean_exp

        ref_link = str(entry.get("reference_link") or "").strip()
        if ref_link and not _HTTP_URL_RE.match(ref_link):
            return False, {}, f"{prefix}Reference link must start with http:// or https://."

        entry_uuid = str(entry.get("client_entry_id") or "").strip() or generate_client_entry_id()
        project_id = entry.get("project_id")
        notes_val = str(entry.get("notes") or "").strip()

        item: Dict[str, Any] = {
            "entry_id": entry_uuid,
            "client_entry_id": entry_uuid,
            "project_id": int(project_id) if project_id is not None else None,
            "project_name": project_name[:200],
            "duration_minutes": total_mins,
            "duration": format_minutes_to_duration(total_mins),
            "status": status_val,
            "expected_completion_date": expected_date,
            "notes": notes_val[:10000],
        }
        if ref_link:
            item["reference_link"] = ref_link[:2000]
        photo_b64 = str(entry.get("photo") or "").strip()
        if photo_b64:
            item["photo"] = photo_b64
        built_items.append(item)

    payload: Dict[str, Any] = {
        "date": clean_date,
        "project_reports": built_items,
    }
    if general_notes and general_notes.strip():
        payload["notes"] = general_notes.strip()[:10000]
    return True, payload, ""


def encode_work_photo_base64(image_path: Path, max_b64_chars: int = 1_200_000) -> Tuple[bool, str, str]:
    """Compresses an image file to JPEG base64 suitable for Vaani CRM work report photo upload."""
    try:
        from PIL import Image

        path = Path(image_path)
        if not path.is_file():
            return False, "", "Selected image file was not found."

        with Image.open(path) as im:
            rgb = im.convert("RGB")
            max_dim = 1600
            if max(rgb.width, rgb.height) > max_dim:
                rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

            for quality in (80, 65, 50, 35):
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                encoded = base64.b64encode(buf.getvalue()).decode("ascii")
                if len(encoded) <= max_b64_chars:
                    return True, encoded, ""

        return False, "", "Image is too large even after compression. Please select a smaller screenshot (under 1 MB)."
    except Exception as e:
        return False, "", f"Could not read image file: {e}"


def extract_api_error_message(data: Optional[Dict[str, Any]], fallback: str = "Request failed.") -> str:
    """Extracts a clean user-readable error message from a DRF JSON error response."""
    if not isinstance(data, dict):
        return fallback
    for key in ("message", "detail", "error"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            return "; ".join(str(x) for x in val)
        if isinstance(val, dict):
            parts = []
            for fk, fv in val.items():
                if isinstance(fv, list):
                    parts.append(f"{fk}: {', '.join(str(x) for x in fv)}")
                else:
                    parts.append(f"{fk}: {fv}")
            if parts:
                return " · ".join(parts)

    # Flatten DRF field-level errors (e.g. {"notes": ["Required."]})
    field_msgs = []
    for k, v in data.items():
        if k in ("http_status", "raw"):
            continue
        if isinstance(v, list) and v:
            field_msgs.append(f"{k}: {', '.join(str(x) for x in v)}")
        elif isinstance(v, str) and v.strip():
            field_msgs.append(f"{k}: {v.strip()}")
    return " · ".join(field_msgs) if field_msgs else fallback
