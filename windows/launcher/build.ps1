# Build Qoder2APIHub.exe (native .NET WinForms + System Tray controller)
# Uses Windows built-in .NET Framework 4.0 csc.exe (zero external dependencies).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File windows\launcher\build.ps1
#   powershell -ExecutionPolicy Bypass -File windows\launcher\build.ps1 -CreateDesktopShortcut

param(
    [switch]$CreateDesktopShortcut,
    [string]$OutputPath = ""
)

$ErrorActionPreference = "Stop"

$LauncherDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent (Split-Path -Parent $LauncherDir)
$SourceFile = Join-Path $LauncherDir "Qoder2APIHub.cs"
$IconFile = Join-Path $LauncherDir "Qoder2APIHub.ico"

if (-not $OutputPath) {
    $OutputPath = Join-Path $RepoRoot "Qoder2APIHub.exe"
}

if (-not (Test-Path $SourceFile)) {
    throw "Source file not found: $SourceFile"
}

$FxDir = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
$CscExe = Join-Path $FxDir "csc.exe"
if (-not (Test-Path $CscExe)) {
    $FxDir = "C:\Windows\Microsoft.NET\Framework\v4.0.30319"
    $CscExe = Join-Path $FxDir "csc.exe"
}
if (-not (Test-Path $CscExe)) {
    throw "Cannot locate .NET Framework 4.0 csc.exe"
}

# 1. Generate a crisp multi-size PNG-in-ICO application icon (16, 32, 48, 256 px)
Add-Type -AssemblyName System.Drawing

function New-QoderIcon {
    param([string]$OutPath)

    $sizes = @(16, 32, 48, 256)
    $pngBlobs = New-Object System.Collections.ArrayList

    foreach ($sz in $sizes) {
        $bmp = New-Object System.Drawing.Bitmap($sz, $sz)
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $g.Clear([System.Drawing.Color]::Transparent)

        $pad = [Math]::Max(1, [int][Math]::Round($sz * 0.05))
        $w = $sz - ($pad * 2)
        $r = [Math]::Max(3, [int][Math]::Round($w * 0.24))
        $d = $r * 2

        $path = New-Object System.Drawing.Drawing2D.GraphicsPath
        $path.AddArc($pad, $pad, $d, $d, 180, 90)
        $path.AddArc($pad + $w - $d, $pad, $d, $d, 270, 90)
        $path.AddArc($pad + $w - $d, $pad + $w - $d, $d, $d, 0, 90)
        $path.AddArc($pad, $pad + $w - $d, $d, $d, 90, 90)
        $path.CloseFigure()

        $rect = New-Object System.Drawing.Rectangle($pad, $pad, $w, $w)
        $grad = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
            $rect,
            [System.Drawing.Color]::FromArgb(37, 99, 235),
            [System.Drawing.Color]::FromArgb(79, 70, 229),
            45.0
        )
        $g.FillPath($grad, $path)

        # Stylized crisp "Q"
        $stroke = [Math]::Max(1.8, $sz * 0.105)
        $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::White, $stroke)
        $pen.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
        $pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round

        $circleSize = $sz * 0.44
        $circleX = ($sz - $circleSize) * 0.48
        $circleY = ($sz - $circleSize) * 0.44
        $g.DrawEllipse($pen, [float]$circleX, [float]$circleY, [float]$circleSize, [float]$circleSize)

        $tailX1 = $circleX + $circleSize * 0.68
        $tailY1 = $circleY + $circleSize * 0.68
        $tailX2 = $sz * 0.77
        $tailY2 = $sz * 0.78
        $g.DrawLine($pen, [float]$tailX1, [float]$tailY1, [float]$tailX2, [float]$tailY2)

        # Subtle emerald signal dot at top-right inside card
        $dotSize = [Math]::Max(2.2, $sz * 0.13)
        $dotX = $sz * 0.72
        $dotY = $sz * 0.18
        $dotBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(74, 222, 128))
        $g.FillEllipse($dotBrush, [float]$dotX, [float]$dotY, [float]$dotSize, [float]$dotSize)

        $ms = New-Object System.IO.MemoryStream
        $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
        [void]$pngBlobs.Add(@{ Size = $sz; Bytes = $ms.ToArray() })

        $dotBrush.Dispose()
        $pen.Dispose()
        $grad.Dispose()
        $path.Dispose()
        $g.Dispose()
        $bmp.Dispose()
        $ms.Dispose()
    }

    $fs = [System.IO.File]::Open($OutPath, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
    $bw = New-Object System.IO.BinaryWriter($fs)
    try {
        # ICONDIR header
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

Write-Host "[1/3] Generating application icon..."
New-QoderIcon -OutPath $IconFile

Write-Host "[2/3] Compiling $OutputPath via csc.exe..."
$cscArgs = @(
    "/nologo",
    "/optimize+",
    "/target:winexe",
    "/platform:anycpu",
    "/utf8output",
    "/codepage:65001",
    "/win32icon:$IconFile",
    "/out:$OutputPath",
    "/reference:System.dll",
    "/reference:System.Core.dll",
    "/reference:System.Drawing.dll",
    "/reference:System.Management.dll",
    "/reference:System.Web.Extensions.dll",
    "/reference:System.Windows.Forms.dll",
    $SourceFile
)

& $CscExe @cscArgs
if ($LASTEXITCODE -ne 0) {
    throw "csc.exe compilation failed with exit code $LASTEXITCODE"
}

$exeInfo = Get-Item $OutputPath
Write-Host ("[OK] Built {0} ({1:N1} KB)" -f $exeInfo.FullName, ($exeInfo.Length / 1KB))

if ($CreateDesktopShortcut) {
    Write-Host "[3/3] Creating Desktop shortcut..."
    $desktop = [Environment]::GetFolderPath("Desktop")
    $lnkPath = Join-Path $desktop "Qoder2API Hub.lnk"
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = $exeInfo.FullName
    $sc.WorkingDirectory = $RepoRoot
    $sc.IconLocation = "$($exeInfo.FullName),0"
    $sc.Description = "Qoder2API Hub Desktop Controller"
    $sc.Save()
    Write-Host "[OK] Desktop shortcut created: $lnkPath"
} else {
    Write-Host "[3/3] Skipped Desktop shortcut (pass -CreateDesktopShortcut to create one)."
}
