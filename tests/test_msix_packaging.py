"""Tests for MSIX runtime detection, startup task handling, and Microsoft Store packaging."""

import importlib.util
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from vaani_tracker.ui import dashboard
from vaani_tracker.windows import win32

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_build_msix_module():
    spec = importlib.util.spec_from_file_location("build_msix", PROJECT_ROOT / "scripts" / "build_msix.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMsixRuntimeDetection:
    def test_unpackaged_process_is_not_msix(self):
        # Test process running inside Python venv is not packaged as MSIX
        assert win32.get_msix_package_full_name() is None
        assert win32.get_msix_package_family_name() is None
        assert win32.is_running_as_msix() is False

    def test_msix_startup_never_writes_hkcu_run_key(self):
        with patch.object(dashboard, "is_running_as_msix", return_value=True):
            with patch("winreg.OpenKey") as mock_open:
                assert dashboard.set_run_on_startup(True) is False
                assert dashboard.set_run_on_startup(False) is False
                mock_open.assert_not_called()

    @pytest.mark.parametrize(
        "state_value,expected",
        [
            (0, False),  # Disabled
            (1, False),  # DisabledByUser
            (2, True),   # Enabled
            (3, False),  # DisabledByPolicy
            (4, True),   # EnabledByPolicy
        ],
    )
    def test_msix_startup_reads_system_app_data_state(self, state_value, expected):
        mock_key = MagicMock()
        mock_key.__enter__.return_value = mock_key
        with (
            patch.object(dashboard, "is_running_as_msix", return_value=True),
            patch.object(dashboard, "get_msix_package_family_name", return_value="VaaniCRM.VaaniDesktopTracker_abc123"),
            patch("winreg.OpenKey", return_value=mock_key) as mock_open,
            patch("winreg.QueryValueEx", return_value=(state_value, 4)),
        ):
            assert dashboard.is_run_on_startup_enabled() is expected
            called_path = mock_open.call_args[0][1]
            assert "SystemAppData\\VaaniCRM.VaaniDesktopTracker_abc123\\VaaniTrackerStartup" in called_path

    def test_msix_startup_defaults_true_when_key_not_yet_created(self):
        with (
            patch.object(dashboard, "is_running_as_msix", return_value=True),
            patch.object(dashboard, "get_msix_package_family_name", return_value="VaaniCRM.VaaniDesktopTracker_abc123"),
            patch("winreg.OpenKey", side_effect=FileNotFoundError),
        ):
            assert dashboard.is_run_on_startup_enabled() is True


class TestMsixManifestAndAssets:
    def test_manifest_template_renders_valid_store_xml(self):
        mod = _load_build_msix_module()
        cfg = mod.load_msix_config()
        cfg["identity_name"] = "12345Vaani.VaaniDesktopTracker"
        cfg["publisher"] = "CN=11111111-2222-3333-4444-555555555555"
        mod.validate_msix_config(cfg, allow_placeholder=False)

        xml_text = mod.render_manifest(cfg)
        root = ET.fromstring(xml_text)

        ns = {
            "appx": "http://schemas.microsoft.com/appx/manifest/foundation/windows10",
            "uap": "http://schemas.microsoft.com/appx/manifest/uap/windows10",
            "uap5": "http://schemas.microsoft.com/appx/manifest/uap/windows10/5",
            "rescap": "http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities",
        }
        identity = root.find("appx:Identity", ns)
        assert identity is not None
        assert identity.attrib["Name"] == "12345Vaani.VaaniDesktopTracker"
        assert identity.attrib["Publisher"] == "CN=11111111-2222-3333-4444-555555555555"
        assert identity.attrib["Version"].endswith(".0")
        assert identity.attrib["ProcessorArchitecture"] == "x64"

        app_el = root.find("appx:Applications/appx:Application", ns)
        assert app_el is not None
        assert app_el.attrib["Executable"] == r"app\VaaniTracker.exe"
        assert app_el.attrib["EntryPoint"] == "Windows.FullTrustApplication"

        startup = root.find(".//uap5:StartupTask", ns)
        assert startup is not None
        assert startup.attrib["TaskId"] == win32.MSIX_STARTUP_TASK_ID
        assert startup.attrib["Enabled"] == "true"

        caps = [c.attrib["Name"] for c in root.findall("appx:Capabilities/appx:Capability", ns)]
        rescaps = [c.attrib["Name"] for c in root.findall("appx:Capabilities/rescap:Capability", ns)]
        assert "internetClient" in caps
        assert "runFullTrust" in rescaps

    def test_validate_rejects_placeholder_publisher_unless_allowed(self):
        mod = _load_build_msix_module()
        cfg = mod.load_msix_config()
        cfg["publisher"] = mod.PLACEHOLDER_PUBLISHER
        with pytest.raises(ValueError, match="placeholder Publisher"):
            mod.validate_msix_config(cfg, allow_placeholder=False)
        mod.validate_msix_config(cfg, allow_placeholder=True)

    def test_validate_rejects_nonzero_revision_for_store(self):
        mod = _load_build_msix_module()
        cfg = mod.load_msix_config()
        cfg["publisher"] = "CN=11111111-2222-3333-4444-555555555555"
        cfg["version"] = "1.1.0.1"
        with pytest.raises(ValueError, match="Revision"):
            mod.validate_msix_config(cfg, allow_placeholder=False)

    def test_generate_msix_assets_exact_dimensions(self, tmp_path: Path):
        mod = _load_build_msix_module()
        out_assets = tmp_path / "assets"
        out_listing = tmp_path / "listing"
        generated = mod.generate_msix_assets(out_dir=out_assets, listing_dir=out_listing)

        expected_sizes = {
            "StoreLogo.png": (50, 50),
            "StoreLogo.scale-200.png": (100, 100),
            "Square44x44Logo.png": (44, 44),
            "Square44x44Logo.scale-200.png": (88, 88),
            "Square44x44Logo.targetsize-24_altform-unplated.png": (24, 24),
            "Square44x44Logo.targetsize-48_altform-unplated.png": (48, 48),
            "Square71x71Logo.png": (71, 71),
            "Square150x150Logo.png": (150, 150),
            "Wide310x150Logo.png": (310, 150),
            "Square310x310Logo.png": (310, 310),
        }
        for filename, dims in expected_sizes.items():
            assert filename in generated
            with Image.open(generated[filename]) as im:
                assert im.size == dims, f"{filename} expected {dims}, got {im.size}"

        with Image.open(out_listing / "StoreIcon_300x300.png") as im:
            assert im.size == (300, 300)
        with Image.open(out_listing / "StorePoster_1920x1080.png") as im:
            assert im.size == (1920, 1080)
