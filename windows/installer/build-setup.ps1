# Build QoderManagerSetup.exe (All-in-One Single-File Windows Installer with Bundled Python 3.12)
# Uses Windows built-in .NET Framework 4.x csc.exe (zero external installer SDK required).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File windows\installer\build-setup.ps1
#   powershell -ExecutionPolicy Bypass -File windows\installer\build-setup.ps1 -SkipWebBuild -SkipDesktopBuild -VerifySilentInstall

param(
    [string]$PythonVersion = "3.12.10",
    [string]$PythonSha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3",
    [string]$PythonZipPath = "",
    [string]$OutputPath = "",
    [switch]$SkipWebBuild,
    [switch]$SkipDesktopBuild,
    [switch]$VerifySilentInstall
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Get-Sha256Hex {
    param([string]$FilePath)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $fs = [System.IO.File]::OpenRead($FilePath)
    try {
        $bytes = $sha.ComputeHash($fs)
        return ([System.BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
    } finally {
        $fs.Dispose()
        $sha.Dispose()
    }
}

$InstallerDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent (Split-Path -Parent $InstallerDir)
$SourceFile = Join-Path $InstallerDir "QoderManagerSetup.cs"
$ManifestFile = Join-Path $InstallerDir "QoderManagerSetup.manifest"
$DesktopBuildScript = Join-Path $RepoRoot "windows\desktop\build.ps1"
$IconFile = Join-Path $RepoRoot "windows\desktop\QoderManager.ico"
$CacheDir = Join-Path $InstallerDir ".cache"
$DistDir = Join-Path $RepoRoot "dist"

if (-not $OutputPath) {
    $OutputPath = Join-Path $DistDir "QoderManagerSetup.exe"
}

# 1. Validate cross-file version sync
$proxyTxt = Get-Content -Raw -Encoding UTF8 (Join-Path $RepoRoot "qoder_proxy.py")
if ($proxyTxt -notmatch 'VERSION\s*=\s*"([^"]+)"') {
    throw "Could not read VERSION from qoder_proxy.py"
}
$AppVer = $Matches[1]

$setupCsTxt = Get-Content -Raw -Encoding UTF8 $SourceFile
if ($setupCsTxt -notmatch 'AssemblyVersion\("([^"]+)"\)' -or $Matches[1] -ne "$AppVer.0") {
    throw "QoderManagerSetup.cs AssemblyVersion missing or does not match $AppVer.0"
}
if ($setupCsTxt -notmatch 'AssemblyFileVersion\("([^"]+)"\)' -or $Matches[1] -ne "$AppVer.0") {
    throw "QoderManagerSetup.cs AssemblyFileVersion missing or does not match $AppVer.0"
}
$setupManTxt = Get-Content -Raw -Encoding UTF8 $ManifestFile
if ($setupManTxt -notmatch 'assemblyIdentity\s+version="([^"]+)"' -or $Matches[1] -ne "$AppVer.0") {
    throw "QoderManagerSetup.manifest version missing or does not match $AppVer.0"
}

# 2. Locate .NET Framework 4.x csc.exe (x64 preferred)
$FxDir = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
$CscExe = Join-Path $FxDir "csc.exe"
if (-not (Test-Path $CscExe)) {
    $FxDir = "C:\Windows\Microsoft.NET\Framework\v4.0.30319"
    $CscExe = Join-Path $FxDir "csc.exe"
}
if (-not (Test-Path $CscExe)) {
    throw "Cannot locate .NET Framework 4.x csc.exe"
}

# 3. Ensure WebUI static export and QoderManager.exe exist
$WebOutIndex = Join-Path $RepoRoot "web\out\index.html"
if (-not $SkipWebBuild -or -not (Test-Path $WebOutIndex)) {
    Write-Host "[1/7] Building Next.js WebUI static export (web/out)..."
    Push-Location (Join-Path $RepoRoot "web")
    try {
        npm run build:export
        if ($LASTEXITCODE -ne 0) { throw "npm run build:export failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "[1/7] Reusing existing web/out/index.html"
}

$DesktopExe = Join-Path $RepoRoot "QoderManager.exe"
if (-not $SkipDesktopBuild -or -not (Test-Path $DesktopExe) -or -not (Test-Path $IconFile)) {
    Write-Host "[2/7] Building QoderManager.exe desktop shell..."
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File $DesktopBuildScript
    if ($LASTEXITCODE -ne 0) { throw "windows\desktop\build.ps1 failed ($LASTEXITCODE)" }
} else {
    Write-Host "[2/7] Reusing existing QoderManager.exe and icon"
}

# 4. Obtain and SHA-256 verify official Python Windows Embeddable x64 ZIP
Write-Host "[3/7] Preparing official Python $PythonVersion embeddable x64 runtime..."
New-Item -ItemType Directory -Path $CacheDir -Force | Out-Null
if (-not $PythonZipPath) {
    $PythonZipPath = Join-Path $CacheDir "python-$PythonVersion-embed-amd64.zip"
}
if (-not (Test-Path $PythonZipPath)) {
    $pyUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
    Write-Host "      Downloading $pyUrl ..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $pyUrl -OutFile $PythonZipPath -UseBasicParsing
}
$actualPySha = Get-Sha256Hex -FilePath $PythonZipPath
if ($PythonSha256 -and ($actualPySha -ne $PythonSha256.ToLowerInvariant())) {
    Remove-Item $PythonZipPath -Force -ErrorAction SilentlyContinue
    throw "Python embeddable zip SHA-256 mismatch! expected=$PythonSha256 actual=$actualPySha"
}
Write-Host "      Verified Python zip SHA-256: $actualPySha"

# 5. Stage clean portable payload + bundled Python runtime
Write-Host "[4/7] Staging clean all-in-one payload for v$AppVer..."
$workRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("qm-setup-stage-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
$stageDir = Join-Path $workRoot "payload"
$payloadZip = Join-Path $workRoot "QoderManager.Payload.zip"
New-Item -ItemType Directory -Path $stageDir -Force | Out-Null

try {
    New-Item -ItemType Directory -Path (Join-Path $stageDir "accounts") -Force | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $stageDir "web\out") -Force | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $stageDir "python") -Force | Out-Null

    Get-ChildItem -File -Path $RepoRoot -Filter "qoder_*.py" | ForEach-Object {
        Copy-Item $_.FullName -Destination $stageDir -Force
    }
    foreach ($helper in @(
        "_install_umid.py",
        "_diag_gateway.py",
        "_diag_campaign.py",
        "_verify_models.py",
        "_refresh_catalog.py",
        "baseprompt.json",
        "qoder_catalog_cn.json",
        "qoder_catalog_intl.json",
        "start-qoder-proxy.bat",
        "stop-qoder-proxy.bat",
        "allow-firewall.bat",
        "QoderManager.exe",
        "README.md",
        "WEBUI.md",
        "CHANGELOG.md",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md"
    )) {
        $src = Join-Path $RepoRoot $helper
        if (Test-Path $src) {
            Copy-Item $src -Destination $stageDir -Force
        }
    }

    Copy-Item (Join-Path $RepoRoot "accounts\README.txt") -Destination (Join-Path $stageDir "accounts\README.txt") -Force
    Copy-Item (Join-Path $RepoRoot "desktop-runtime") -Destination (Join-Path $stageDir "desktop-runtime") -Recurse -Force
    Copy-Item (Join-Path $RepoRoot "web\out\*") -Destination (Join-Path $stageDir "web\out") -Recurse -Force

    # Extract Python embeddable runtime into stageDir\python and add parent directory '..' to python3xx._pth
    $pyStageDir = Join-Path $stageDir "python"
    [System.IO.Compression.ZipFile]::ExtractToDirectory($PythonZipPath, $pyStageDir)

    $pthFile = Get-ChildItem -Path $pyStageDir -Filter "python*._pth" | Select-Object -First 1
    if (-not $pthFile) {
        throw "Could not find python*._pth inside $pyStageDir"
    }
    $pthLines = Get-Content -Path $pthFile.FullName -Encoding Ascii
    if ($pthLines -notcontains "..") {
        $newPth = @("..") + $pthLines
        Set-Content -Path $pthFile.FullName -Value $newPth -Encoding Ascii
    }

    # Smoke-test staged bundled python + QoderManager.exe --self-test BEFORE zipping
    Write-Host "[5/7] Smoke-testing bundled Python runtime & staged QoderManager.exe..."
    $stagedPy = Join-Path $pyStageDir "python.exe"
    Push-Location $stageDir
    try {
        & $stagedPy -c "import sys, ssl, sqlite3, qoder_proxy, qoder_accounts, qoder_wb_compat, qoder_settings; print('BUNDLED_PY_OK', sys.version.split()[0], qoder_proxy.VERSION)"
        if ($LASTEXITCODE -ne 0) { throw "Bundled Python import smoke-test failed ($LASTEXITCODE)" }

        $p = Start-Process -FilePath (Join-Path $stageDir "QoderManager.exe") -ArgumentList "--self-test" -Wait -PassThru -NoNewWindow
        if (Test-Path "logs\desktop-selftest.txt") {
            Get-Content "logs\desktop-selftest.txt" -Encoding UTF8 | Write-Host
        }
        if ($p.ExitCode -ne 0) {
            throw "Staged QoderManager.exe --self-test failed with exit code $($p.ExitCode)"
        }
        # Clean transient logs and __pycache__ generated during smoke test
        if (Test-Path "logs") { Remove-Item "logs" -Recurse -Force }
        Get-ChildItem -Path $stageDir -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
    } finally {
        Pop-Location
    }

    Write-Host "[6/7] Compressing payload & compiling single-file $OutputPath..."
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $stageDir,
        $payloadZip,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
    )

    $outParent = Split-Path -Parent $OutputPath
    if ($outParent) { New-Item -ItemType Directory -Path $outParent -Force | Out-Null }

    $cscArgs = @(
        "/nologo",
        "/optimize+",
        "/warn:4",
        "/target:winexe",
        "/platform:x64",
        "/utf8output",
        "/codepage:65001",
        "/win32icon:$IconFile",
        "/win32manifest:$ManifestFile",
        "/resource:$payloadZip,QoderManager.Payload.zip",
        "/out:$OutputPath",
        "/reference:System.dll",
        "/reference:System.Core.dll",
        "/reference:System.Drawing.dll",
        "/reference:System.IO.Compression.dll",
        "/reference:System.IO.Compression.FileSystem.dll",
        "/reference:System.Management.dll",
        "/reference:System.Windows.Forms.dll",
        $SourceFile
    )
    & $CscExe @cscArgs
    if ($LASTEXITCODE -ne 0) {
        throw "csc.exe compilation failed for QoderManagerSetup.exe ($LASTEXITCODE)"
    }

    Write-Host "[7/7] Verifying QoderManagerSetup.exe --self-test & writing .sha256..."
    $st = Start-Process -FilePath $OutputPath -ArgumentList "--self-test" -Wait -PassThru -NoNewWindow
    if ($st.ExitCode -ne 0) {
        throw "QoderManagerSetup.exe --self-test failed ($($st.ExitCode))"
    }

    if ($VerifySilentInstall) {
        $e2eDir = Join-Path ([System.IO.Path]::GetTempPath()) ("qm-setup-e2e-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
        $regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\QoderManager"
        $regBackup = $null
        if (Test-Path $regPath) {
            $regBackup = @{}
            $props = Get-ItemProperty -Path $regPath -ErrorAction SilentlyContinue
            if ($props) {
                foreach ($p in $props.PSObject.Properties) {
                    if ($p.Name -notlike "PS*") { $regBackup[$p.Name] = $p.Value }
                }
            }
        }
        try {
            Write-Host "      Running silent install E2E check into $e2eDir ..."
            $inst = Start-Process -FilePath $OutputPath -ArgumentList "--silent", "--dir", $e2eDir, "--no-shortcuts", "--no-launch", "--no-register" -Wait -PassThru -NoNewWindow
            if ($inst.ExitCode -ne 0) {
                throw "Silent install E2E failed with exit code $($inst.ExitCode)"
            }
            $e2eExe = Join-Path $e2eDir "QoderManager.exe"
            $e2ePy = Join-Path $e2eDir "python\python.exe"
            if (-not (Test-Path $e2eExe) -or -not (Test-Path $e2ePy)) {
                throw "Silent install E2E missing installed QoderManager.exe or python\python.exe"
            }
            Push-Location $e2eDir
            try {
                & $e2ePy -c "import qoder_proxy, qoder_settings; print('E2E_PY_OK', qoder_proxy.VERSION)"
                if ($LASTEXITCODE -ne 0) { throw "Installed bundled python check failed" }
                $e2eSt = Start-Process -FilePath $e2eExe -ArgumentList "--self-test" -Wait -PassThru -NoNewWindow
                if ($e2eSt.ExitCode -ne 0) { throw "Installed QoderManager.exe --self-test failed ($($e2eSt.ExitCode))" }
            } finally {
                Pop-Location
            }
            Write-Host "      [OK] Silent install E2E check PASSED!"
        } finally {
            # Restore pre-existing Uninstall entry if any, or remove E2E entry if one was created
            if ($regBackup -ne $null) {
                if (-not (Test-Path $regPath)) { New-Item -Path $regPath -Force | Out-Null }
                foreach ($k in $regBackup.Keys) {
                    Set-ItemProperty -Path $regPath -Name $k -Value $regBackup[$k] -ErrorAction SilentlyContinue
                }
            } elseif (Test-Path $regPath) {
                $loc = (Get-ItemProperty -Path $regPath -Name InstallLocation -ErrorAction SilentlyContinue).InstallLocation
                if ($loc -eq $e2eDir) {
                    Remove-Item -Path $regPath -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
            if (Test-Path $e2eDir) { Remove-Item $e2eDir -Recurse -Force -ErrorAction SilentlyContinue }
        }
    }

    $exeInfo = Get-Item $OutputPath
    $exeSha = Get-Sha256Hex -FilePath $OutputPath
    $shaFile = "$OutputPath.sha256"
    Set-Content -Path $shaFile -Value "$exeSha  $(Split-Path -Leaf $OutputPath)" -Encoding Ascii -NoNewline
    Add-Content -Path $shaFile -Value "" -Encoding Ascii

    Write-Host ("[OK] Built {0} ({1:N2} MB)" -f $exeInfo.FullName, ($exeInfo.Length / 1MB))
    Write-Host ("     SHA256: {0}" -f $exeSha)
}
finally {
    if (Test-Path $workRoot) {
        Remove-Item $workRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
