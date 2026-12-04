# Build QoderManager.exe (Native Windows Desktop App: WinForms + Edge WebView2 + System Tray)
# Uses Windows built-in .NET Framework 4.x csc.exe (zero external SDK required).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File windows\desktop\build.ps1
#   powershell -ExecutionPolicy Bypass -File windows\desktop\build.ps1 -CreateDesktopShortcut

param(
    [switch]$CreateDesktopShortcut,
    [string]$OutputPath = "",
    [string]$ShortcutName = "Qoder Manager"
)

$ErrorActionPreference = "Stop"

$DesktopDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent (Split-Path -Parent $DesktopDir)
$SourceFile = Join-Path $DesktopDir "QoderManager.cs"
$ManifestFile = Join-Path $DesktopDir "QoderManager.manifest"
$IconFile = Join-Path $DesktopDir "QoderManager.ico"
$RuntimeDir = Join-Path $RepoRoot "desktop-runtime"

if (-not $OutputPath) {
    $OutputPath = Join-Path $RepoRoot "QoderManager.exe"
}

if (-not (Test-Path $SourceFile)) {
    throw "Source file not found: $SourceFile"
}

# 1. Locate .NET Framework 4.x csc.exe (prefer 64-bit)
$FxDir = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
$CscExe = Join-Path $FxDir "csc.exe"
if (-not (Test-Path $CscExe)) {
    $FxDir = "C:\Windows\Microsoft.NET\Framework\v4.0.30319"
    $CscExe = Join-Path $FxDir "csc.exe"
}
if (-not (Test-Path $CscExe)) {
    throw "Cannot locate .NET Framework 4.x csc.exe"
}

# 2. Locate WebView2 DLLs (from existing desktop-runtime/ or installed pywebview / NuGet cache)
function Resolve-WebView2Dlls {
    param([string]$TargetDir)

    if (-not (Test-Path $TargetDir)) {
        New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
    }

    $coreDst = Join-Path $TargetDir "Microsoft.Web.WebView2.Core.dll"
    $formsDst = Join-Path $TargetDir "Microsoft.Web.WebView2.WinForms.dll"
    $loaderDst = Join-Path $TargetDir "WebView2Loader.dll"

    if ((Test-Path $coreDst) -and (Test-Path $formsDst) -and (Test-Path $loaderDst)) {
        return
    }

    $searchRoots = New-Object System.Collections.ArrayList

    # Try Python pywebview site-packages first
    foreach ($pyCand in @(
        (Join-Path $RepoRoot "python\python.exe"),
        (Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
    )) {
        if ($pyCand -and (Test-Path $pyCand)) {
            try {
                $wvDir = & $pyCand -c "import webview, os; print(os.path.join(os.path.dirname(webview.__file__), 'lib'))" 2>$null
                if ($wvDir -and (Test-Path $wvDir)) {
                    [void]$searchRoots.Add($wvDir.Trim())
                    break
                }
            } catch {}
        }
    }

    # NuGet cache fallback
    $nugetWv = Join-Path $env:USERPROFILE ".nuget\packages\microsoft.web.webview2"
    if (Test-Path $nugetWv) {
        Get-ChildItem $nugetWv -Directory | Sort-Object Name -Descending | ForEach-Object {
            [void]$searchRoots.Add($_.FullName)
        }
    }

    $foundCore = $null
    $foundForms = $null
    $foundLoader = $null

    foreach ($root in $searchRoots) {
        if (-not $foundCore) {
            $foundCore = Get-ChildItem $root -Recurse -Filter "Microsoft.Web.WebView2.Core.dll" -ErrorAction SilentlyContinue |
                Where-Object { $_.FullName -notmatch "net6|net8|netcore" } | Select-Object -First 1 -ExpandProperty FullName
        }
        if (-not $foundForms) {
            $foundForms = Get-ChildItem $root -Recurse -Filter "Microsoft.Web.WebView2.WinForms.dll" -ErrorAction SilentlyContinue |
                Where-Object { $_.FullName -notmatch "net6|net8|netcore" } | Select-Object -First 1 -ExpandProperty FullName
        }
        if (-not $foundLoader) {
            $foundLoader = Get-ChildItem $root -Recurse -Filter "WebView2Loader.dll" -ErrorAction SilentlyContinue |
                Where-Object { $_.FullName -match "win-x64" } | Select-Object -First 1 -ExpandProperty FullName
        }
    }

    if (-not $foundCore -or -not $foundForms -or -not $foundLoader) {
        throw "WebView2 DLLs not found. Install pywebview (`pip install pywebview`) or place Microsoft.Web.WebView2.Core.dll, Microsoft.Web.WebView2.WinForms.dll, and win-x64 WebView2Loader.dll in $TargetDir."
    }

    Copy-Item $foundCore $coreDst -Force
    Copy-Item $foundForms $formsDst -Force
    Copy-Item $foundLoader $loaderDst -Force
}

# 3. Generate multi-resolution PNG-in-ICO from official Qoder 512px PNG icon
Add-Type -AssemblyName System.Drawing

function Build-OfficialQoderIco {
    param([string]$OutPath)

    $pngCandidates = @(
        (Join-Path $RepoRoot "web\public\favicon\android-chrome-512x512.png"),
        (Join-Path $RepoRoot "web\public\favicon\apple-touch-icon.png")
    )
    $srcPng = $pngCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $srcPng) {
        $fallbackIco = Join-Path $RepoRoot "web\public\favicon\favicon.ico"
        if (Test-Path $fallbackIco) {
            Copy-Item $fallbackIco $OutPath -Force
            return
        }
        throw "Official Qoder icon PNG not found under web\public\favicon\"
    }

    $srcImg = [System.Drawing.Image]::FromFile($srcPng)
    $sizes = @(16, 24, 32, 48, 64, 128, 256)
    $pngBlobs = New-Object System.Collections.ArrayList

    try {
        foreach ($sz in $sizes) {
            $bmp = New-Object System.Drawing.Bitmap($sz, $sz)
            $g = [System.Drawing.Graphics]::FromImage($bmp)
            $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
            $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
            $g.Clear([System.Drawing.Color]::Transparent)
            $g.DrawImage($srcImg, 0, 0, $sz, $sz)

            $ms = New-Object System.IO.MemoryStream
            $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
            [void]$pngBlobs.Add(@{ Size = $sz; Bytes = $ms.ToArray() })

            $ms.Dispose()
            $g.Dispose()
            $bmp.Dispose()
        }
    }
    finally {
        $srcImg.Dispose()
    }

    $fs = [System.IO.File]::Open($OutPath, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
    $bw = New-Object System.IO.BinaryWriter($fs)
    try {
        $bw.Write([UInt16]0)
        $bw.Write([UInt16]1)
        $bw.Write([UInt16]$pngBlobs.Count)

        $offset = 6 + (16 * $pngBlobs.Count)
        foreach ($item in $pngBlobs) {
            $dim = if ($item.Size -ge 256) { [byte]0 } else { [byte]$item.Size }
            $bw.Write($dim)
            $bw.Write($dim)
            $bw.Write([byte]0)
            $bw.Write([byte]0)
            $bw.Write([UInt16]1)
            $bw.Write([UInt16]32)
            $bw.Write([UInt32]$item.Bytes.Length)
            $bw.Write([UInt32]$offset)
            $offset += $item.Bytes.Length
        }
        foreach ($item in $pngBlobs) {
            $bw.Write($item.Bytes)
        }
    }
    finally {
        $bw.Close()
        $fs.Close()
    }
}

Write-Host "[1/4] Preparing WebView2 runtime DLLs in desktop-runtime\..."
Resolve-WebView2Dlls -TargetDir $RuntimeDir

Write-Host "[2/4] Generating crisp multi-size official Qoder icon..."
Build-OfficialQoderIco -OutPath $IconFile

Write-Host "[3/4] Compiling $OutputPath via csc.exe (x64, PerMonitorV2 DPI)..."
$coreDll = Join-Path $RuntimeDir "Microsoft.Web.WebView2.Core.dll"
$formsDll = Join-Path $RuntimeDir "Microsoft.Web.WebView2.WinForms.dll"

$cscArgs = @(
    "/nologo",
    "/optimize+",
    "/target:winexe",
    "/platform:x64",
    "/utf8output",
    "/codepage:65001",
    "/win32icon:$IconFile",
    "/win32manifest:$ManifestFile",
    "/out:$OutputPath",
    "/reference:System.dll",
    "/reference:System.Core.dll",
    "/reference:System.Drawing.dll",
    "/reference:System.Management.dll",
    "/reference:System.Web.Extensions.dll",
    "/reference:System.Windows.Forms.dll",
    "/reference:$coreDll",
    "/reference:$formsDll",
    $SourceFile
)

& $CscExe @cscArgs
if ($LASTEXITCODE -ne 0) {
    throw "csc.exe compilation failed with exit code $LASTEXITCODE"
}

$exeInfo = Get-Item $OutputPath
Write-Host ("[OK] Built {0} ({1:N1} KB)" -f $exeInfo.FullName, ($exeInfo.Length / 1KB))

if ($CreateDesktopShortcut) {
    Write-Host "[4/4] Creating Desktop shortcut '$ShortcutName.lnk'..."
    $desktop = [Environment]::GetFolderPath("Desktop")
    $lnkPath = Join-Path $desktop "$ShortcutName.lnk"
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = $exeInfo.FullName
    $sc.WorkingDirectory = $RepoRoot
    $sc.IconLocation = "$($exeInfo.FullName),0"
    $sc.Description = "Qoder Manager Desktop Application"
    $sc.Save()
    Write-Host "[OK] Desktop shortcut created: $lnkPath"
} else {
    Write-Host "[4/4] Skipped Desktop shortcut (pass -CreateDesktopShortcut to create one)."
}
