# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Scratch probe (not for merge): pictures of the test pages by Microsoft Edge on a Windows runner, 1920x1080 at scale 1:
# headless for every page, and a real full-screen window captured from the screen for a part of them.
param([string]$Pages = 'pages', [string]$Out = 'shots', [int]$HeadedRandom = 30)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force "$Out/headless", "$Out/headed" | Out-Null
$Out = (Resolve-Path $Out).Path
$Pages = (Resolve-Path $Pages).Path

$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $edge) { throw 'Microsoft Edge is not on the runner' }
$segoe = Test-Path "$env:windir\Fonts\segoeui.ttf"
if (-not $segoe) { throw 'Segoe UI is not on the runner' }
$info = @("edge=$((Get-Item $edge).VersionInfo.ProductVersion)", "segoeui=$segoe",
    "os=$([System.Environment]::OSVersion.Version)")

$names = Get-ChildItem "$Pages/*.html" | ForEach-Object { $_.BaseName } | Sort-Object
$profileDir = Join-Path $env:RUNNER_TEMP 'edge-headless'
$common = @('--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check', '--force-device-scale-factor=1',
    '--window-size=1920,1080', '--hide-scrollbars', "--user-data-dir=$profileDir")
function Invoke-Edge([string[]]$arguments, [string]$stdout) {
    $a = @{ FilePath = $edge; ArgumentList = $arguments; PassThru = $true }
    if ($stdout) { $a.RedirectStandardOutput = $stdout }
    $p = Start-Process @a
    if (-not $p.WaitForExit(60000)) { & taskkill /T /F /PID $p.Id | Out-Null; throw "Edge did not finish: $arguments" }
}
foreach ($n in $names) {
    $url = ([System.Uri](Join-Path $Pages "$n.html")).AbsoluteUri
    Invoke-Edge ($common + @("--screenshot=$Out\headless\$n.png", $url)) $null
    Invoke-Edge ($common + @('--dump-dom', $url)) "$Out\headless\$n.dom"
}
$info += "headless_pngs=$((Get-ChildItem "$Out/headless/*.png").Count)"

# ---- a real window
Add-Type -AssemblyName System.Drawing, System.Windows.Forms
Add-Type @'
using System; using System.Runtime.InteropServices;
public static class Native {
  [DllImport("user32.dll", SetLastError = true)] public static extern bool SystemParametersInfo(uint a, uint b, IntPtr c, uint d);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
}
'@
try { Set-DisplayResolution -Width 1920 -Height 1080 -Force | Out-Null } catch { $info += "set_resolution_failed=$_" }
$smooth = [Native]::SystemParametersInfo(0x004B, 1, [IntPtr]::Zero, 3)  # SPI_SETFONTSMOOTHING
$ct = [Native]::SystemParametersInfo(0x200B, 0, [IntPtr]2, 3)           # SPI_SETFONTSMOOTHINGTYPE = ClearType
Start-Sleep -Seconds 2
$screen = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$info += "screen=$($screen.Width)x$($screen.Height)", "smoothing_set=$smooth cleartype_set=$ct"
if ($screen.Width -eq 1920 -and $screen.Height -eq 1080) {
    $headed = @($names | Where-Object { $_ -notlike 'rnd-*' }) + @($names | Where-Object { $_ -like 'rnd-*' } | Select-Object -First $HeadedRandom)
    $dir = Join-Path $env:RUNNER_TEMP 'edge-headed'
    $done = 0
    foreach ($n in $headed) {
        $url = ([System.Uri](Join-Path $Pages "$n.html")).AbsoluteUri
        $p = Start-Process -FilePath $edge -PassThru -ArgumentList @('--kiosk', $url, '--edge-kiosk-type=fullscreen', '--no-first-run',
            '--no-default-browser-check', '--force-device-scale-factor=1', '--inprivate', "--user-data-dir=$dir")
        [Native]::SetCursorPos(1900, 1060) | Out-Null
        Start-Sleep -Milliseconds $(if ($done -eq 0) { 12000 } else { 3500 })
        $bmp = New-Object System.Drawing.Bitmap 1920, 1080
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen(0, 0, 0, 0, $bmp.Size)
        $bmp.Save("$Out\headed\$n.png", [System.Drawing.Imaging.ImageFormat]::Png)
        $g.Dispose(); $bmp.Dispose()
        & taskkill /T /F /PID $p.Id 2>$null | Out-Null
        Start-Sleep -Milliseconds 500
        $done++
    }
    $info += "headed_pngs=$done"
}
$info | Tee-Object -FilePath "$Out/render-info.txt"
exit 0
