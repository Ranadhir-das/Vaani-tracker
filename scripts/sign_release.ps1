<#
.SYNOPSIS
    Signs all unsigned Vaani Desktop Tracker binaries (.pyd, .dll, .exe) and builds
    a fully Authenticode-signed VaaniTrackerSetup.exe installer + signed uninstaller.

.DESCRIPTION
    Windows 11 Smart App Control (Error 4551: "An Application Control policy has
    blocked this file") validates EVERY PE binary loaded into memory — not just the
    outer installer. This script:
      1. Audits dist\VaaniTracker\ and signs every unsigned .pyd/.dll first, then
         VaaniTracker.exe (leaving already-valid Microsoft/PSF signatures intact).
      2. Compiles vaani_tracker.iss with Inno Setup's SignTool + SignedUninstaller=yes
         so both VaaniTrackerSetup.exe and unins000.exe are signed & RFC-3161 timestamped.
      3. Verifies 0 NotSigned binaries remain in dist\VaaniTracker\ and VaaniTrackerSetup.exe.

.EXAMPLE
    # Sign using a certificate installed in Windows cert store (USB token / Cloud HSM / Certum / Sectigo):
    .\scripts\sign_release.ps1 -CertThumbprint "YOUR_CERT_SHA1_THUMBPRINT"

.EXAMPLE
    # Sign using a PKCS#12 (.pfx) file:
    .\scripts\sign_release.ps1 -PfxPath "C:\certs\vaani-codesign.pfx" -PfxPassword "secret"
#>
[CmdletBinding()]
param(
    [string]$CertThumbprint = "",
    [string]$CertSubject = "",
    [string]$PfxPath = "",
    [string]$PfxPassword = "",
    [string]$TimestampUrl = "http://timestamp.digicert.com",
    [string]$SignToolPath = "",
    [string]$IsccPath = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$DistAppDir = Join-Path $ProjectRoot "dist\VaaniTracker"
$IssPath = Join-Path $ProjectRoot "vaani_tracker.iss"
$SetupExe = Join-Path $ProjectRoot "dist\VaaniTrackerSetup.exe"

if (-not (Test-Path $DistAppDir)) {
    throw "Build output not found at $DistAppDir. Run 'python build_exe.py' first."
}

# Locate signtool.exe
if (-not $SignToolPath) {
    $found = Get-ChildItem "C:\Program Files (x86)\Windows Kits\10\bin" -Recurse -Filter "signtool.exe" -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match "\\x64\\signtool\.exe$" } |
        Sort-Object FullName -Descending |
        Select-Object -First 1
    if ($found) { $SignToolPath = $found.FullName }
}
if (-not $SignToolPath -or -not (Test-Path $SignToolPath)) {
    throw "signtool.exe not found. Install Windows 10/11 SDK (Signing Tools) or pass -SignToolPath."
}

# Locate Inno Setup ISCC.exe
if (-not $IsccPath) {
    foreach ($candidate in @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )) {
        if (Test-Path $candidate) { $IsccPath = $candidate; break }
    }
}
if (-not $IsccPath -or -not (Test-Path $IsccPath)) {
    throw "Inno Setup 6 ISCC.exe not found. Pass -IsccPath."
}

# Build signtool argument vector
$signArgs = @("sign", "/fd", "SHA256", "/tr", $TimestampUrl, "/td", "SHA256")
if ($PfxPath) {
    if (-not (Test-Path $PfxPath)) { throw "PFX file not found: $PfxPath" }
    $signArgs += @("/f", $PfxPath)
    if ($PfxPassword) { $signArgs += @("/p", $PfxPassword) }
} elseif ($CertThumbprint) {
    $signArgs += @("/sha1", ($CertThumbprint -replace "\s+", ""))
} elseif ($CertSubject) {
    $signArgs += @("/n", $CertSubject)
} else {
    $signArgs += @("/a")
}

function Invoke-SignFile([string]$FilePath) {
    Write-Host ("Signing: {0}" -f $FilePath)
    & $SignToolPath @signArgs $FilePath
    if ($LASTEXITCODE -ne 0) {
        throw "signtool failed for $FilePath (exit code $LASTEXITCODE)"
    }
}

# Step 1: Sign all unsigned inner .dll/.pyd files first, then VaaniTracker.exe last
$innerBinaries = Get-ChildItem $DistAppDir -Recurse -Include *.dll, *.pyd | Where-Object {
    (Get-AuthenticodeSignature $_.FullName).Status -ne "Valid"
}
foreach ($bin in $innerBinaries) {
    Invoke-SignFile $bin.FullName
}

$mainExe = Join-Path $DistAppDir "VaaniTracker.exe"
if ((Get-AuthenticodeSignature $mainExe).Status -ne "Valid") {
    Invoke-SignFile $mainExe
}

# Step 2: Compile Inno Setup installer with SignTool so both setup.exe and unins000.exe are signed
$quotedArgs = ($signArgs | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
$signToolDef = "vaanisign=`"$SignToolPath`" $quotedArgs `$f"
Write-Host "Compiling signed Inno Setup installer..."
& $IsccPath "/S$signToolDef" "/DSignEnabled=1" $IssPath
if ($LASTEXITCODE -ne 0) {
    throw "ISCC failed with exit code $LASTEXITCODE"
}

# Step 3: Verify 0 NotSigned binaries remain
Write-Host "=== Verifying signatures ==="
$stillUnsigned = Get-ChildItem $DistAppDir -Recurse -Include *.exe, *.dll, *.pyd | Where-Object {
    (Get-AuthenticodeSignature $_.FullName).Status -ne "Valid"
}
if ($stillUnsigned) {
    $stillUnsigned | Select-Object FullName | Format-Table -AutoSize
    throw "Found unsigned binaries remaining inside $DistAppDir"
}

$setupSig = Get-AuthenticodeSignature $SetupExe
if ($setupSig.Status -ne "Valid") {
    throw "Installer signature invalid: $($setupSig.Status) - $($setupSig.StatusMessage)"
}
$sha = (Get-FileHash $SetupExe -Algorithm SHA256).Hash.ToLower()
Write-Host ("SUCCESS! Signed installer ready: {0}" -f $SetupExe)
Write-Host ("Signer: {0}" -f $setupSig.SignerCertificate.Subject)
Write-Host ("SHA-256: {0}" -f $sha)
