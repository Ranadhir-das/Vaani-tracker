"""Configuration management for Vaani Desktop Tracker."""

import json
import logging
import os
import platform
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Dict, Any, Tuple
from urllib.parse import urlparse, urlunparse

from .constants import (
    DEFAULT_APP_DIR_NAME,
    DEFAULT_DB_FILE_NAME,
    DEFAULT_CONFIG_FILE_NAME,
    DEFAULT_LOG_FILE_NAME,
    DEFAULT_IDLE_THRESHOLD_SECONDS,
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    DEFAULT_SYNC_INTERVAL_SECONDS,
)
from .security.dpapi import (
    is_dpapi_available,
    protect_token,
    unprotect_token,
    is_protected_token,
    DPAPIDecryptionError,
    DPAPIEncryptionError,
)

logger = logging.getLogger(__name__)

LOCAL_ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"}
PRODUCTION_BASE_DOMAIN = "vaaniapp.co.in"


def normalize_and_validate_backend_url(raw_url: str) -> Tuple[bool, str, str]:
    """Strictly parses, normalizes, and validates a backend URL using urllib.parse.

    Returns (is_valid, normalized_url, error_message).
    - Upgrades plain HTTP production URLs (vaaniapp.co.in / *.vaaniapp.co.in) to HTTPS.
    - Rejects non-HTTP(S) schemes (file://, ftp://, etc.) and malformed URLs.
    - Rejects plain HTTP for non-localhost/loopback remote hosts.
    """
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return False, "", "Backend URL cannot be empty."

    # Allow bare domain entry like 'vaaniapp.co.in' by defaulting to https://
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    try:
        parsed = urlparse(cleaned)
    except Exception:
        return False, "", "Invalid backend URL format."

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "", f"Unsupported URL scheme '{scheme}'. Only HTTPS (or HTTP for localhost) is allowed."

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False, "", "Backend URL must include a valid hostname."

    try:
        _ = parsed.port  # Validates port range if provided
    except ValueError:
        return False, "", "Backend URL contains an invalid port number."

    is_production = hostname == PRODUCTION_BASE_DOMAIN or hostname.endswith(f".{PRODUCTION_BASE_DOMAIN}")
    is_local = hostname in LOCAL_ALLOWED_HOSTS

    if scheme == "http":
        if is_production:
            # Automatically upgrade production HTTP to HTTPS
            netloc = parsed.netloc
            if parsed.port == 80:
                netloc = parsed.hostname or hostname
            upgraded = urlunparse(("https", netloc, parsed.path.rstrip("/"), "", "", ""))
            return True, upgraded.rstrip("/"), ""
        if not is_local:
            return False, "", "Remote CRM servers must use HTTPS (e.g., https://vaaniapp.co.in)."

    normalized = urlunparse((scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", "")).rstrip("/")
    return True, normalized, ""


def get_default_data_dir() -> Path:
    """Returns the default directory for application data and local storage.

    On Windows: %LOCALAPPDATA%\\VaaniTracker (e.g., C:\\Users\\...\\AppData\\Local\\VaaniTracker)
    On Linux/macOS: ~/.vaani_tracker
    """
    if platform.system() == "Windows":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            base_dir = Path(local_app_data)
        else:
            base_dir = Path.home() / "AppData" / "Local"
    else:
        base_dir = Path.home()

    target = base_dir / DEFAULT_APP_DIR_NAME
    target.mkdir(parents=True, exist_ok=True)
    return target


@dataclass
class TrackerConfig:
    """Configuration settings for the desktop tracker instance."""
    backend_url: str = "http://127.0.0.1:8000"
    idle_threshold_seconds: int = DEFAULT_IDLE_THRESHOLD_SECONDS
    heartbeat_interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    sync_interval_seconds: int = DEFAULT_SYNC_INTERVAL_SECONDS
    track_apps: bool = True
    log_level: str = "INFO"
    theme: str = "light"
    data_dir: Path = field(default_factory=get_default_data_dir)
    device_uuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    auth_token: Optional[str] = None
    registered_employee_id: Optional[int] = None
    registered_employee_name: Optional[str] = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / DEFAULT_DB_FILE_NAME

    @property
    def config_path(self) -> Path:
        return self.data_dir / DEFAULT_CONFIG_FILE_NAME

    @property
    def log_path(self) -> Path:
        return self.data_dir / DEFAULT_LOG_FILE_NAME

    @property
    def is_registered(self) -> bool:
        return bool(self.auth_token and self.device_uuid)

    @classmethod
    def load(cls, custom_data_dir: Optional[Path] = None, config_file: Optional[Path] = None) -> "TrackerConfig":
        """Loads configuration from environment variables and persisted config.json."""
        data_dir = custom_data_dir or get_default_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)

        config_path = config_file or (data_dir / DEFAULT_CONFIG_FILE_NAME)
        file_data: Dict[str, Any] = {}

        if config_path.exists():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    file_data = json.load(f)
            except Exception:
                pass

        def _safe_clamped_int(raw_val: Any, default_val: int, min_val: int, max_val: int) -> Tuple[int, bool]:
            try:
                parsed = int(raw_val)
            except (ValueError, TypeError):
                return default_val, True
            clamped = max(min_val, min(max_val, parsed))
            return clamped, (clamped != parsed)

        # Environment variable overrides + anti-tamper policy bounds
        default_backend = "https://vaaniapp.co.in" if getattr(sys, "frozen", False) else "http://127.0.0.1:8000"
        backend_url = os.environ.get("VAANI_BACKEND_URL", file_data.get("backend_url", default_backend))
        idle_threshold, idle_clamped = _safe_clamped_int(
            os.environ.get("VAANI_IDLE_THRESHOLD", file_data.get("idle_threshold_seconds", DEFAULT_IDLE_THRESHOLD_SECONDS)),
            DEFAULT_IDLE_THRESHOLD_SECONDS,
            15,
            300,
        )
        heartbeat_interval, hb_clamped = _safe_clamped_int(
            os.environ.get("VAANI_HEARTBEAT_INTERVAL", file_data.get("heartbeat_interval_seconds", DEFAULT_HEARTBEAT_INTERVAL_SECONDS)),
            DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
            15,
            120,
        )
        sync_interval, sync_clamped = _safe_clamped_int(
            os.environ.get("VAANI_SYNC_INTERVAL", file_data.get("sync_interval_seconds", DEFAULT_SYNC_INTERVAL_SECONDS)),
            DEFAULT_SYNC_INTERVAL_SECONDS,
            15,
            300,
        )
        track_apps = str(os.environ.get("VAANI_TRACK_APPS", file_data.get("track_apps", True))).lower() in ("true", "1", "yes")
        log_level = os.environ.get("VAANI_LOG_LEVEL", file_data.get("log_level", "INFO")).upper()
        raw_theme = str(file_data.get("theme", "light")).strip().lower()
        theme = raw_theme if raw_theme in ("light", "dark") else "light"
        device_uuid = file_data.get("device_uuid") or str(uuid.uuid4())
        raw_token = file_data.get("auth_token")
        auth_token = None
        needs_migration = idle_clamped or hb_clamped or sync_clamped

        if raw_token:
            if is_protected_token(raw_token):
                try:
                    auth_token = unprotect_token(raw_token)
                except DPAPIDecryptionError:
                    logger.warning(
                        "Stored device authentication token could not be decrypted with Windows DPAPI. "
                        "The Windows user profile or DPAPI encryption keys may have changed. "
                        "Workstation credentials cleared for re-pairing."
                    )
                    auth_token = None
            else:
                # Legacy plaintext token found: fail closed unless it can be securely migrated
                if is_dpapi_available():
                    try:
                        protect_token(raw_token)
                        auth_token = raw_token
                        needs_migration = True
                    except Exception as e:
                        logger.warning(f"Failed to protect legacy plaintext token with DPAPI; failing closed: {e}")
                        auth_token = None
                else:
                    logger.warning("Windows DPAPI is unavailable; refusing to load or use legacy plaintext token.")
                    auth_token = None

        employee_id = file_data.get("registered_employee_id")
        employee_name = file_data.get("registered_employee_name")

        instance = cls(
            backend_url=backend_url.rstrip("/"),
            idle_threshold_seconds=idle_threshold,
            heartbeat_interval_seconds=heartbeat_interval,
            sync_interval_seconds=sync_interval,
            track_apps=track_apps,
            log_level=log_level,
            theme=theme,
            data_dir=data_dir,
            device_uuid=device_uuid,
            auth_token=auth_token,
            registered_employee_id=employee_id,
            registered_employee_name=employee_name,
        )

        # Save to persist newly generated device_uuid or migrate legacy plaintext token to DPAPI
        if not config_path.exists() or "device_uuid" not in file_data or needs_migration:
            try:
                instance.save()
            except Exception as e:
                logger.warning(f"Could not persist config on load: {e}")

        return instance

    def save(self) -> None:
        """Persists current configuration to disk with DPAPI-encrypted token.

        Fails closed: never writes plaintext tokens to disk.
        Uses atomic file replacement via temporary file and os.replace to prevent partial writes.
        """
        protected_token = None
        if self.auth_token:
            if is_protected_token(self.auth_token):
                protected_token = self.auth_token
            elif is_dpapi_available():
                protected_token = protect_token(self.auth_token)
            else:
                raise DPAPIEncryptionError(
                    "Windows DPAPI is not available; refusing to persist plaintext token to config.json."
                )

        data = {
            "backend_url": self.backend_url,
            "idle_threshold_seconds": self.idle_threshold_seconds,
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "sync_interval_seconds": self.sync_interval_seconds,
            "track_apps": self.track_apps,
            "log_level": self.log_level,
            "theme": self.theme if self.theme in ("light", "dark") else "light",
            "device_uuid": self.device_uuid,
            "auth_token": protected_token,
            "registered_employee_id": self.registered_employee_id,
            "registered_employee_name": self.registered_employee_name,
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp_path = self.config_path.with_name(f"{self.config_path.name}.tmp.{uuid.uuid4().hex[:8]}")
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(temp_path, self.config_path)
        except Exception:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    pass
            raise

