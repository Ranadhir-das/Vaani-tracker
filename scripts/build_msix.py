"""Automated Microsoft Store MSIX package builder for Vaani Desktop Tracker.

Generates all required Microsoft Store visual assets, renders AppxManifest.xml
from msix/msix_config.json, compiles MRT resources.pri via makepri.exe, and
packages a Store-ready .msix via makeappx.exe.

Usage:
    # Build unsigned Store-upload package (Microsoft Partner Center signs on ingest):
    python scripts/build_msix.py

    # Rebuild PyInstaller binary first, then package MSIX:
    python scripts/build_msix.py --rebuild-exe

    # Override Partner Center identity directly from CLI:
    python scripts/build_msix.py \
        --identity-name "12345YourCompany.VaaniDesktopTracker" \
        --publisher "CN=XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX" \
        --publisher-display-name "Your Company Name"

    # Also build & locally test-sign an .msix for sideload testing on this dev PC:
    python scripts/build_msix.py --test-sign
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Optional
from xml.sax.saxutils import escape as xml_escape

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MSIX_DIR = PROJECT_ROOT / "msix"
CONFIG_PATH = MSIX_DIR / "msix_config.json"
MANIFEST_TEMPLATE_PATH = MSIX_DIR / "AppxManifest.template.xml"
GENERATED_ASSETS_DIR = MSIX_DIR / "assets"
STORE_LISTING_DIR = MSIX_DIR / "store_listing"
STAGING_DIR = MSIX_DIR / "staging"
DIST_DIR = PROJECT_ROOT / "dist"
DIST_APP_DIR = DIST_DIR / "VaaniTracker"
SOURCE_ASSETS_DIR = PROJECT_ROOT / "assets"
TOOLS_DIR = PROJECT_ROOT / ".tools" / "windows-sdk-buildtools"

PLACEHOLDER_PUBLISHER = "CN=00000000-0000-0000-0000-000000000000"
SDK_BUILDTOOLS_VERSION = "10.0.28000.3231"


def _fit_centered(
    src: Image.Image,
    target_w: int,
    target_h: int,
    padding_ratio: float = 0.12,
    bg_rgba: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> Image.Image:
    """Centers an RGBA source image inside (target_w, target_h) with clean LANCZOS resampling."""
    canvas = Image.new("RGBA", (target_w, target_h), bg_rgba)
    avail_w = max(1, int(round(target_w * (1.0 - 2.0 * padding_ratio))))
    avail_h = max(1, int(round(target_h * (1.0 - 2.0 * padding_ratio))))
    scale = min(avail_w / src.width, avail_h / src.height)
    new_w = max(1, int(round(src.width * scale)))
    new_h = max(1, int(round(src.height * scale)))
    resized = src.resize((new_w, new_h), Image.Resampling.LANCZOS)
    ox = (target_w - new_w) // 2
    oy = (target_h - new_h) // 2
    canvas.paste(resized, (ox, oy), resized)
    return canvas


def generate_msix_assets(
    icon_src_path: Path = SOURCE_ASSETS_DIR / "vaani-icon.png",
    logo_src_path: Path = SOURCE_ASSETS_DIR / "vaani-logo.png",
    out_dir: Path = GENERATED_ASSETS_DIR,
    listing_dir: Path = STORE_LISTING_DIR,
) -> Dict[str, Path]:
    """Generates all required Microsoft Store MSIX PNG tile/icon variants + listing images."""
    if not icon_src_path.is_file():
        raise FileNotFoundError(f"Master icon not found: {icon_src_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    listing_dir.mkdir(parents=True, exist_ok=True)

    icon = Image.open(icon_src_path).convert("RGBA")
    wide_src = Image.open(logo_src_path).convert("RGBA") if logo_src_path.is_file() else icon

    # Required MSIX assets + HiDPI scale-200 + unplated taskbar targetsize icons
    specs = [
        # (filename, width, height, source, padding_ratio)
        ("StoreLogo.png", 50, 50, icon, 0.08),
        ("StoreLogo.scale-200.png", 100, 100, icon, 0.08),
        ("Square44x44Logo.png", 44, 44, icon, 0.06),
        ("Square44x44Logo.scale-200.png", 88, 88, icon, 0.06),
        ("Square44x44Logo.targetsize-24_altform-unplated.png", 24, 24, icon, 0.02),
        ("Square44x44Logo.targetsize-32_altform-unplated.png", 32, 32, icon, 0.02),
        ("Square44x44Logo.targetsize-48_altform-unplated.png", 48, 48, icon, 0.02),
        ("Square71x71Logo.png", 71, 71, icon, 0.14),
        ("Square71x71Logo.scale-200.png", 142, 142, icon, 0.14),
        ("Square150x150Logo.png", 150, 150, icon, 0.18),
        ("Square150x150Logo.scale-200.png", 300, 300, icon, 0.18),
        ("Wide310x150Logo.png", 310, 150, wide_src, 0.16),
        ("Wide310x150Logo.scale-200.png", 620, 300, wide_src, 0.16),
        ("Square310x310Logo.png", 310, 310, icon, 0.22),
        ("Square310x310Logo.scale-200.png", 620, 620, icon, 0.22),
    ]

    generated: Dict[str, Path] = {}
    for filename, w, h, src_img, pad in specs:
        img = _fit_centered(src_img, w, h, padding_ratio=pad)
        dest = out_dir / filename
        img.save(dest, format="PNG", optimize=True)
        generated[filename] = dest

    # Partner Center Store Listing helper artwork (opaque brand indigo card)
    brand_bg = (79, 70, 229, 255)  # #4F46E5
    _fit_centered(icon, 300, 300, padding_ratio=0.18, bg_rgba=brand_bg).save(
        listing_dir / "StoreIcon_300x300.png", format="PNG", optimize=True
    )
    _fit_centered(wide_src, 1920, 1080, padding_ratio=0.22, bg_rgba=brand_bg).save(
        listing_dir / "StorePoster_1920x1080.png", format="PNG", optimize=True
    )
    return generated


def load_msix_config(config_path: Path = CONFIG_PATH) -> dict:
    """Loads msix_config.json and returns normalized dictionary."""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return data


def validate_msix_config(cfg: dict, *, allow_placeholder: bool = False) -> None:
    """Validates Microsoft Store manifest fields before packing."""
    version = str(cfg.get("version", "")).strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version):
        raise ValueError(f"MSIX version must be 4-part Major.Minor.Build.Revision, got: {version!r}")
    if not version.endswith(".0"):
        raise ValueError(
            f"Microsoft Store requires the 4th version segment (Revision) to be 0, got: {version!r}"
        )

    publisher = str(cfg.get("publisher", "")).strip()
    if not publisher.startswith("CN="):
        raise ValueError(f"MSIX Publisher must start with 'CN=', got: {publisher!r}")
    if not allow_placeholder and publisher == PLACEHOLDER_PUBLISHER:
        raise ValueError(
            "msix/msix_config.json still has the placeholder Publisher "
            f"({PLACEHOLDER_PUBLISHER}). Paste your Partner Center Publisher ID "
            "or pass --allow-placeholder for local validation."
        )

    identity_name = str(cfg.get("identity_name", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9.\-]{3,50}", identity_name):
        raise ValueError(f"Invalid MSIX Identity Name: {identity_name!r}")

    arch = str(cfg.get("architecture", "x64")).strip()
    if arch not in ("x64", "arm64", "x86", "neutral"):
        raise ValueError(f"Unsupported architecture: {arch!r}")


def render_manifest(cfg: dict, template_path: Path = MANIFEST_TEMPLATE_PATH) -> str:
    """Renders AppxManifest.xml with XML-escaped config placeholders."""
    tpl = template_path.read_text(encoding="utf-8")
    replacements = {
        "__IDENTITY_NAME__": cfg["identity_name"],
        "__PUBLISHER__": cfg["publisher"],
        "__VERSION__": cfg["version"],
        "__ARCHITECTURE__": cfg.get("architecture", "x64"),
        "__DISPLAY_NAME__": cfg["display_name"],
        "__PUBLISHER_DISPLAY_NAME__": cfg["publisher_display_name"],
        "__DESCRIPTION__": cfg["description"],
        "__MIN_VERSION__": cfg.get("min_version", "10.0.17763.0"),
        "__MAX_VERSION_TESTED__": cfg.get("max_version_tested", "10.0.26100.0"),
        "__STARTUP_TASK_ID__": cfg.get("startup_task_id", "VaaniTrackerStartup"),
        "__BACKGROUND_COLOR__": cfg.get("background_color", "#4F46E5"),
    }
    rendered = tpl
    for token, value in replacements.items():
        rendered = rendered.replace(token, xml_escape(str(value), {'"': "&quot;"}))
    return rendered


def find_sdk_tool(tool_name: str) -> Optional[Path]:
    """Locates makeappx.exe / makepri.exe / signtool.exe across local .tools, Windows Kits, and PATH."""
    search_roots = [
        TOOLS_DIR,
        Path(r"C:\Program Files (x86)\Windows Kits\10\bin"),
        Path(r"C:\Program Files\Windows Kits\10\bin"),
    ]
    for root in search_roots:
        if not root.exists():
            continue
        candidates = sorted(
            [p for p in root.rglob(tool_name) if "\\x64\\" in str(p).lower()],
            key=lambda p: str(p),
            reverse=True,
        )
        if candidates:
            return candidates[0]

    on_path = shutil.which(tool_name)
    return Path(on_path) if on_path else None


def ensure_sdk_tools(auto_download: bool = False) -> Dict[str, Path]:
    """Ensures makeappx.exe, makepri.exe, and signtool.exe are available."""
    tools = {name: find_sdk_tool(name) for name in ("makeappx.exe", "makepri.exe", "signtool.exe")}
    if all(tools.values()):
        return {k: v for k, v in tools.items() if v is not None}

    if not auto_download:
        missing = [k for k, v in tools.items() if v is None]
        raise FileNotFoundError(
            f"Missing Windows SDK tools: {', '.join(missing)}. "
            "Re-run with --download-tools to fetch Microsoft.Windows.SDK.BuildTools into .tools/."
        )

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    nupkg = TOOLS_DIR / "buildtools.nupkg"
    url = (
        f"https://api.nuget.org/v3-flatcontainer/microsoft.windows.sdk.buildtools/"
        f"{SDK_BUILDTOOLS_VERSION}/microsoft.windows.sdk.buildtools.{SDK_BUILDTOOLS_VERSION}.nupkg"
    )
    print(f"Downloading Microsoft.Windows.SDK.BuildTools {SDK_BUILDTOOLS_VERSION}...")
    urllib.request.urlretrieve(url, nupkg)
    with zipfile.ZipFile(nupkg, "r") as zf:
        for member in zf.namelist():
            if "/x64/" in member.lower():
                zf.extract(member, TOOLS_DIR)
    nupkg.unlink(missing_ok=True)

    tools = {name: find_sdk_tool(name) for name in ("makeappx.exe", "makepri.exe", "signtool.exe")}
    if not all(tools.values()):
        missing = [k for k, v in tools.items() if v is None]
        raise RuntimeError(f"SDK tools still missing after download: {', '.join(missing)}")
    return {k: v for k, v in tools.items() if v is not None}


def stage_msix_payload(cfg: dict) -> Path:
    """Assembles the clean MSIX staging folder ready for makepri + makeappx."""
    if not (DIST_APP_DIR / "VaaniTracker.exe").is_file():
        raise FileNotFoundError(
            f"Compiled executable not found at {DIST_APP_DIR / 'VaaniTracker.exe'}. "
            "Run 'python build_exe.py' or pass --rebuild-exe."
        )

    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)
    STAGING_DIR.mkdir(parents=True, exist_ok=True)

    # 1. AppxManifest.xml
    manifest_xml = render_manifest(cfg)
    (STAGING_DIR / "AppxManifest.xml").write_text(manifest_xml, encoding="utf-8")

    # 2. MSIX Store visual assets
    shutil.copytree(GENERATED_ASSETS_DIR, STAGING_DIR / "Assets")

    # 3. Application binaries + runtime assets inside app\
    app_dest = STAGING_DIR / "app"
    shutil.copytree(DIST_APP_DIR, app_dest)
    shutil.copytree(SOURCE_ASSETS_DIR, app_dest / "assets", dirs_exist_ok=True)
    for extra in ("config.example.json", "PRIVACY.md", "README.md"):
        src_extra = PROJECT_ROOT / extra
        if src_extra.is_file():
            shutil.copy2(src_extra, app_dest / extra)

    return STAGING_DIR


def compile_pri_resources(makepri_exe: Path, staging_dir: Path) -> Path:
    """Generates a single unified MRT resources.pri (no split scale PRI files for single-.msix Store uploads)."""
    priconfig = staging_dir.parent / "priconfig.xml"
    pri_out = staging_dir / "resources.pri"
    if priconfig.exists():
        priconfig.unlink()

    subprocess.run(
        [str(makepri_exe), "createconfig", "/cf", str(priconfig), "/dq", "en-US", "/o"],
        check=True,
    )
    # Remove <packaging> auto-split block so MakePri embeds all scale-200/targetsize assets in one resources.pri
    # (prevents Microsoft Partner Center split-PRI validation error on standalone .msix submissions).
    cfg_text = priconfig.read_text(encoding="utf-8")
    cfg_text = re.sub(r"<packaging\b[^>]*>.*?</packaging>", "", cfg_text, flags=re.DOTALL)
    priconfig.write_text(cfg_text, encoding="utf-8")

    subprocess.run(
        [
            str(makepri_exe),
            "new",
            "/pr", str(staging_dir),
            "/cf", str(priconfig),
            "/mn", str(staging_dir / "AppxManifest.xml"),
            "/of", str(pri_out),
            "/o",
        ],
        check=True,
    )
    priconfig.unlink(missing_ok=True)
    # Guard: ensure no accidental split resources.*.pri files remain
    for split_pri in staging_dir.glob("resources.*.pri"):
        split_pri.unlink()
    return pri_out


def pack_msix(makeappx_exe: Path, staging_dir: Path, output_path: Path) -> Path:
    """Packs the staged directory into a schema-validated .msix package."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            str(makeappx_exe),
            "pack",
            "/d", str(staging_dir),
            "/p", str(output_path),
            "/o",
        ],
        check=True,
    )
    return output_path


def test_sign_msix(signtool_exe: Path, msix_path: Path, publisher: str) -> Path:
    """Creates/reuses a local dev self-signed certificate and signs a copy for sideload testing ONLY."""
    signed_path = msix_path.with_name(msix_path.stem.replace("-store", "") + "-test-signed.msix")
    shutil.copy2(msix_path, signed_path)

    pfx_path = PROJECT_ROOT / ".tools" / "vaani-msix-devtest.pfx"
    cer_path = PROJECT_ROOT / ".tools" / "vaani-msix-devtest.cer"
    pfx_pwd = "VaaniLocalTestOnly!"

    ps_create_cert = f"""
$ErrorActionPreference = 'Stop'
$subject = '{publisher}'
$existing = Get-ChildItem Cert:\\CurrentUser\\My -CodeSigningCert | Where-Object {{ $_.Subject -eq $subject -and $_.NotAfter -gt (Get-Date).AddDays(7) }} | Select-Object -First 1
if (-not $existing) {{
    $existing = New-SelfSignedCertificate -Type Custom -Subject $subject -KeyUsage DigitalSignature -FriendlyName 'Vaani MSIX Local Test Cert' -CertStoreLocation 'Cert:\\CurrentUser\\My' -TextExtension @('2.5.29.37={{text}}1.3.6.1.5.5.7.3.3', '2.5.29.19={{text}}')
}}
$sec = ConvertTo-SecureString -String '{pfx_pwd}' -Force -AsPlainText
Export-PfxCertificate -Cert $existing -FilePath '{pfx_path}' -Password $sec | Out-Null
Export-Certificate -Cert $existing -FilePath '{cer_path}' | Out-Null
Write-Host ('CERT_THUMBPRINT=' + $existing.Thumbprint)
"""
    subprocess.run(["powershell", "-NoProfile", "-Command", ps_create_cert], check=True)
    subprocess.run(
        [
            str(signtool_exe),
            "sign",
            "/fd", "SHA256",
            "/f", str(pfx_path),
            "/p", pfx_pwd,
            str(signed_path),
        ],
        check=True,
    )
    print(f"[TEST-SIGN] Local sideload test package: {signed_path}")
    print(f"[TEST-SIGN] Public cert (import into LocalMachine\\TrustedPeople to sideload): {cer_path}")
    return signed_path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build Microsoft Store MSIX package for Vaani Desktop Tracker.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="Path to msix_config.json")
    parser.add_argument("--identity-name", type=str, default=None, help="Override Partner Center Identity Name")
    parser.add_argument("--publisher", type=str, default=None, help="Override Partner Center Publisher (CN=...)")
    parser.add_argument("--publisher-display-name", type=str, default=None, help="Override PublisherDisplayName")
    parser.add_argument("--version", type=str, default=None, help="Override 4-part version (e.g. 1.1.0.0)")
    parser.add_argument("--rebuild-exe", action="store_true", help="Run build_exe.py before staging MSIX")
    parser.add_argument("--download-tools", action="store_true", help="Auto-download Microsoft.Windows.SDK.BuildTools")
    parser.add_argument("--allow-placeholder", action="store_true", help="Allow placeholder Publisher for dry-run/local test")
    parser.add_argument("--test-sign", action="store_true", help="Also generate a locally test-signed copy for sideload testing")
    args = parser.parse_args(argv)

    cfg = load_msix_config(args.config)
    if args.identity_name:
        cfg["identity_name"] = args.identity_name
    if args.publisher:
        cfg["publisher"] = args.publisher
    if args.publisher_display_name:
        cfg["publisher_display_name"] = args.publisher_display_name
    if args.version:
        cfg["version"] = args.version

    is_placeholder = cfg.get("publisher") == PLACEHOLDER_PUBLISHER
    validate_msix_config(cfg, allow_placeholder=args.allow_placeholder or args.test_sign)

    if args.rebuild_exe:
        print("=== Rebuilding PyInstaller executable ===")
        subprocess.run([sys.executable, str(PROJECT_ROOT / "build_exe.py")], check=True, cwd=str(PROJECT_ROOT))

    print("=== Generating Microsoft Store PNG assets ===")
    generated = generate_msix_assets()
    print(f"Generated {len(generated)} MSIX tile/icon PNGs in {GENERATED_ASSETS_DIR}")

    print("=== Locating Windows SDK BuildTools (makeappx / makepri / signtool) ===")
    tools = ensure_sdk_tools(auto_download=args.download_tools)
    for name, path in tools.items():
        print(f"  {name}: {path}")

    print("=== Staging MSIX package payload ===")
    staging = stage_msix_payload(cfg)

    print("=== Compiling resources.pri (MRT assets) ===")
    compile_pri_resources(tools["makepri.exe"], staging)

    arch = cfg.get("architecture", "x64")
    version = cfg["version"]
    suffix = "-preview.msix" if is_placeholder else "-store.msix"
    out_msix = DIST_DIR / f"VaaniTracker-{version}-{arch}{suffix}"

    print(f"=== Packing MSIX -> {out_msix.name} ===")
    pack_msix(tools["makeappx.exe"], staging, out_msix)

    digest = sha256_file(out_msix)
    size_mb = out_msix.stat().st_size / (1024 * 1024)
    print("\n============================================================")
    print(f"[OK] MSIX Package Built Successfully!")
    print(f"File:        {out_msix}")
    print(f"Size:        {out_msix.stat().st_size:,} bytes ({size_mb:.2f} MB)")
    print(f"SHA-256:     {digest}")
    print(f"Identity:    {cfg['identity_name']} ({version}, {arch})")
    print(f"Publisher:   {cfg['publisher']}")
    if is_placeholder:
        print("NOTE: Built with placeholder Publisher for local validation only.")
        print("      Update msix/msix_config.json with your Partner Center Publisher ID")
        print("      and re-run 'python scripts/build_msix.py' before uploading to Microsoft Store.")
    else:
        print("READY FOR PARTNER CENTER UPLOAD! (Leave unsigned — Microsoft signs on Store ingest.)")
    print("============================================================")

    if args.test_sign:
        test_sign_msix(tools["signtool.exe"], out_msix, cfg["publisher"])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
