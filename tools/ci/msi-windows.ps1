# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Installs the MSIs of tools/ci/windows_msis.py on a Windows machine and checks which repairs are refused, what stays of the
# exe, the product and the folder for uploaded programs. It changes the machine (services, products, folders under Program Files): only for a CI runner that is thrown
# away (job msi-windows), elevated. -Python runs server/tests/protected_folder_cli.py, the relay's side of that folder.
param([Parameter(Mandatory)][string]$MsiDir, [Parameter(Mandatory)][string]$LogDir, [Parameter(Mandatory)][string]$Python)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false # exit codes are checked here

$script:checks = 0
$script:step = 'start'
$script:done = @()

$MsiDir = [IO.Path]::GetFullPath($MsiDir) # msiexec does not take forward slashes
$LogDir = [IO.Path]::GetFullPath($LogDir)
$null = New-Item -ItemType Directory -Force -Path $LogDir
$m = Get-Content -Raw -LiteralPath (Join-Path $MsiDir 'msis.json') | ConvertFrom-Json
$System32 = [Environment]::SystemDirectory
$CmdExe = Join-Path $System32 'cmd.exe'
$ProgramFiles = [Environment]::GetFolderPath('ProgramFiles')
$InstallDir = Join-Path $ProgramFiles $m.product
$ExePath = Join-Path $InstallDir $m.exe
$UploadsRoot = Join-Path $ProgramFiles $m.uploads
$MsiFirst = Join-Path $MsiDir $m.msis.first.file
$MsiSecond = Join-Path $MsiDir $m.msis.second.file
$MsiTwin = Join-Path $MsiDir $m.msis.twin.file
$CodeFirst = $m.msis.first.code
$CodeSecond = $m.msis.second.code
$CodeTwin = $m.msis.twin.code
$TempBase = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
$Work = Join-Path $TempBase "msi-windows-$([Guid]::NewGuid().ToString('N'))"
$null = New-Item -ItemType Directory -Path $Work
$Cli = Join-Path $PSScriptRoot '..\..\server\tests\protected_folder_cli.py'
# The message of the launch condition that refuses a repair (installer/support.wxs).
$Refusal = "This repair mode can replace a newer $($m.product) with an older one. Run an ordinary repair instead (msiexec /fomus)."

# Only a real boolean counts: an empty result of a command or a list must not pass as true.
function Assert([object]$ok, [string]$text) {
    if ($ok -isnot [bool]) { throw "$($script:step): the check gave no boolean: $text" }
    if (-not $ok) { throw "$($script:step): $text" }
    $script:checks++
    Write-Host "ok   $text"
}

function Step([string]$StepName, [scriptblock]$StepBody) {
    $script:step = $StepName
    Write-Host "== $StepName"
    . $StepBody
    $script:done += $StepName
}

# msiexec with a verbose log and the expected exit code; returns the log's text.
function Msi([string]$log, [string]$arguments, [int]$code = 0) {
    $path = Join-Path $LogDir "$log.log"
    for ($attempt = 1; ; $attempt++) {
        $p = Start-Process -FilePath (Join-Path $System32 'msiexec.exe') -ArgumentList "$arguments /qn /norestart /l*v `"$path`"" -Wait -PassThru
        if ($p.ExitCode -ne 1618 -or $attempt -ge 5) { break } # 1618: another installation runs
        Start-Sleep -Seconds 20
    }
    Assert ($p.ExitCode -eq $code) "msiexec $arguments ends with exit code $code (got $($p.ExitCode))"
    $text = Get-Content -Raw -LiteralPath $path
    Assert (-not [string]::IsNullOrEmpty($text)) "the log $log.log is not empty"
    $text -split "`r?`n" | Where-Object { $_ -like '*Component: SupportService;*' } | ForEach-Object { Write-Host "     $_" }
    return $text
}

# How often the folder's removal ran and how often its condition refused it.
function Removal([string]$text, [int]$ran, [int]$skipped) {
    $did = [regex]::Matches($text, 'Doing action: RemoveUploadsFolder').Count
    $not = [regex]::Matches($text, 'Skipping action: RemoveUploadsFolder \(condition is false\)').Count
    Assert ($did -eq $ran) "RemoveUploadsFolder ran $ran time(s) (found $did)"
    Assert ($not -eq $skipped) "RemoveUploadsFolder was skipped $skipped time(s) (found $not)"
    if ($ran -eq 1) {
        Assert ($text -match 'Property\(S\): ALLUSERS = 1\b') 'ALLUSERS is 1 in this run'
        $want = "/d /c rd /s /q `"$UploadsRoot`""
        $scheduled = @($text -split "`r?`n" | Where-Object { $_.Contains('Executing op: CustomActionSchedule(Action=RemoveUploadsFolder,ActionType=3186,') })
        Assert ($scheduled.Count -ge 1) 'the deferred action of type 3186 is in the script'
        foreach ($line in $scheduled) {
            Assert ($line.IndexOf($want, [StringComparison]::OrdinalIgnoreCase) -ge 0) "the scheduled command is $want"
        }
    }
}

# The product codes installed under the product's name (GetValue: a wildcard Get-ItemProperty stops at malformed values of others).
function Products() {
    Get-ChildItem -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall' |
        Where-Object { $_.GetValue('DisplayName') -eq $m.product } | ForEach-Object { $_.PSChildName }
}

function HasProducts([string[]]$expected) {
    $have = @(Products | Sort-Object) -join ' '
    $want = @($expected | Sort-Object) -join ' '
    Assert ($have -eq $want) "the installed products are $want (found: $have)"
}

# Not Get-Service: its open handle would keep a deleted service "marked for deletion".
function Service() {
    Get-CimInstance -ClassName Win32_Service -Filter "Name='$($m.service)'"
}

# The service runs the installed exe and stays the same process; returns its process id.
function Running() {
    $s = Service
    Assert ($null -ne $s) "the service $($m.service) exists"
    Assert ($s.State -eq 'Running') "the service is running (state $($s.State))"
    Assert ($s.ProcessId -gt 0) 'the service has a process'
    Assert ($s.PathName.IndexOf($ExePath, [StringComparison]::OrdinalIgnoreCase) -ge 0) "the service runs $ExePath (path $($s.PathName))"
    Assert (Test-Path -LiteralPath $ExePath -PathType Leaf) "$ExePath exists"
    Start-Sleep -Seconds 5
    $again = Service
    Assert ($null -ne $again -and $again.ProcessId -eq $s.ProcessId) 'the service did not crash or restart within 5 seconds'
    return $s.ProcessId
}

function ExeHash() {
    return (Get-FileHash -LiteralPath $ExePath -Algorithm SHA256).Hash
}

# The version Windows Installer compares: the *Part properties come from VS_FIXEDFILEINFO, not from the version's strings.
function ExeVersion() {
    $info = [Diagnostics.FileVersionInfo]::GetVersionInfo($ExePath)
    return [version]::new($info.FileMajorPart, $info.FileMinorPart, $info.FileBuildPart, $info.FilePrivatePart)
}

function ExeProcesses() {
    Get-CimInstance -ClassName Win32_Process -Filter "Name='$($m.exe)'" | Where-Object { $_.ExecutablePath -eq $ExePath }
}

# Stops the service and waits until no process holds the exe. A requested stop starts no recovery action.
function StopAgent() {
    $s = Service
    Assert ($null -ne $s) "the service $($m.service) exists"
    $r = Invoke-CimMethod -InputObject $s -MethodName StopService
    Assert ($r.ReturnValue -eq 0) "the service takes the stop (result $($r.ReturnValue))"
    $limit = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $limit -and ((Service).State -ne 'Stopped' -or @(ExeProcesses).Count -gt 0)) { Start-Sleep -Seconds 1 }
    Assert ((Service).State -eq 'Stopped') 'the service is stopped'
    foreach ($left in @(ExeProcesses)) { Stop-Process -Id $left.ProcessId -Force -ErrorAction SilentlyContinue }
    $limit = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $limit -and @(ExeProcesses).Count -gt 0) { Start-Sleep -Seconds 1 }
    Assert (@(ExeProcesses).Count -eq 0) "no process runs $ExePath"
}

function StartAgent() {
    $r = Invoke-CimMethod -InputObject (Service) -MethodName StartService
    Assert ($r.ReturnValue -eq 0) "the service takes the start (result $($r.ReturnValue))"
    $limit = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $limit -and (Service).State -ne 'Running') { Start-Sleep -Seconds 1 }
    $null = Running
}

# Makes the installed exe newer than the packaged one, as after an update of the agent by itself: the major number of
# FILEVERSION in its VS_FIXEDFILEINFO goes up by one. Returns the new hash.
function MakeNewer() {
    $before = ExeVersion
    $hash = ExeHash
    StopAgent
    $bytes = [IO.File]::ReadAllBytes($ExePath)
    $latin = [Text.Encoding]::Latin1 # one character per byte: IndexOf searches the bytes
    $text = $latin.GetString($bytes)
    $key = $latin.GetString([Text.Encoding]::Unicode.GetBytes('VS_VERSION_INFO'))
    $signature = $latin.GetString([byte[]](0xBD, 0x04, 0xEF, 0xFE)) # 0xFEEF04BD
    $found = 0
    for ($i = $text.IndexOf($key, [StringComparison]::Ordinal); $i -ge 0; $i = $text.IndexOf($key, $i + 1, [StringComparison]::Ordinal)) {
        $at = $text.IndexOf($signature, $i + $key.Length, [StringComparison]::Ordinal)
        if ($at -lt 0 -or $at -gt $i + $key.Length + 4) { continue }
        # dwFileVersionMS is at +8, its high word (the major number) at +10
        $major = [BitConverter]::ToUInt16($bytes, $at + 10)
        [BitConverter]::GetBytes([uint16]($major + 1)).CopyTo($bytes, $at + 10)
        $found++
    }
    Assert ($found -eq 1) "the exe has one VS_FIXEDFILEINFO (found $found)"
    [IO.File]::WriteAllBytes($ExePath, $bytes)
    $after = ExeVersion
    Assert ($after -gt $before) "Windows reads a greater version of the exe ($after after $before)"
    $newer = ExeHash
    Assert ($newer -cne $hash) 'the exe has other bytes'
    StartAgent
    return $newer
}

# The product is gone: service, exe and the entry of the product list.
function Gone() {
    $limit = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $limit -and ($null -ne (Service) -or (Test-Path -LiteralPath $ExePath) -or @(Products).Count -gt 0)) {
        Start-Sleep -Seconds 1
    }
    Assert ($null -eq (Service)) "the service $($m.service) is gone"
    Assert (-not (Test-Path -LiteralPath $ExePath)) "$ExePath is gone"
    Assert (@(Products).Count -eq 0) 'the product is gone from the product list'
}

function UploadsEntries() {
    Get-ChildItem -LiteralPath $ProgramFiles -Force | Where-Object { $_.Name -eq $m.uploads }
}

# Nothing of that name below Program Files: no folder, no file, no link.
function NoRoot() {
    Assert (@(UploadsEntries).Count -eq 0) "$UploadsRoot does not exist"
}

# A process with its input, both outputs and a time limit.
function Capture([string]$file, [string[]]$list, [string]$stdin, [int]$seconds, [string[]]$without = @()) {
    $utf8 = [Text.UTF8Encoding]::new($false)
    $psi = [Diagnostics.ProcessStartInfo]::new($file)
    foreach ($a in $list) { $psi.ArgumentList.Add($a) }
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardInputEncoding = $utf8
    $psi.StandardOutputEncoding = $utf8
    $psi.StandardErrorEncoding = $utf8
    $psi.Environment['PYTHONUTF8'] = '1'
    foreach ($name in $without) { $null = $psi.Environment.Remove($name) }
    $p = [Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEndAsync()
    $err = $p.StandardError.ReadToEndAsync()
    $p.StandardInput.Write($stdin)
    $p.StandardInput.Close()
    $timedOut = -not $p.WaitForExit($seconds * 1000)
    if ($timedOut) { $p.Kill($true) }
    $p.WaitForExit()
    return [pscustomobject]@{ Code = $p.ExitCode; Out = [string]$out.Result; Err = [string]$err.Result; TimedOut = [bool]$timedOut }
}

function RelaySide([hashtable]$request) {
    $r = Capture $Python @('-B', $Cli) (ConvertTo-Json -InputObject $request -Compress) 60
    Assert ($r.Code -eq 0) "the relay module answered (exit code $($r.Code): $($r.Err))"
    return ConvertFrom-Json -InputObject $r.Out
}

# The protected folder, prepared by the relay's real script in Windows PowerShell 5.1 and judged by the relay, with a file in it.
function Prepare() {
    $c = RelaySide @{ op = 'command'; product = $m.product; live = @() }
    Assert ($c.root -ceq $m.uploads) "the upload and the MSI name the same folder ($($c.root))"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($c.command))
    # PowerShell 7 leaves its module path to the child; the agent's service has none.
    $r = Capture (Join-Path $System32 'WindowsPowerShell\v1.0\powershell.exe') `
        @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-OutputFormat', 'Text', '-EncodedCommand', $encoded) '' 90 @('PSModulePath')
    $v = RelaySide @{ op = 'judge'; root = $c.root; temp = $c.temp; folder = $c.folder; stdout = $r.Out; stderr = $r.Err; timed_out = $r.TimedOut }
    Assert ($v.ok) "the relay accepts the prepared folder: $(ConvertTo-Json -InputObject $v -Compress) $($r.Err)"
    Assert ($v.path.StartsWith("$UploadsRoot\", [StringComparison]::OrdinalIgnoreCase)) "the folder $($v.path) is below $UploadsRoot"
    $file = Join-Path $v.path 'tool.txt'
    $text = [Guid]::NewGuid().ToString()
    [IO.File]::WriteAllText($file, $text)
    return [pscustomobject]@{ Folder = $v.path; File = $file; Text = $text
        RootSddl = (Get-Acl -LiteralPath $UploadsRoot).Sddl; FolderSddl = (Get-Acl -LiteralPath $v.path).Sddl }
}

function HasText([string]$file, [string]$text) {
    Assert (Test-Path -LiteralPath $file -PathType Leaf) "$file exists"
    Assert ([IO.File]::ReadAllText($file) -ceq $text) "$file has its text"
}

# The folder and its file are untouched since Prepare.
function Intact([object]$p) {
    HasText $p.File $p.Text
    Assert ((Get-Acl -LiteralPath $UploadsRoot).Sddl -ceq $p.RootSddl) "the access rights of $UploadsRoot are the same"
    Assert ((Get-Acl -LiteralPath $p.Folder).Sddl -ceq $p.FolderSddl) "the access rights of $($p.Folder) are the same"
}

function Junction([string]$link, [string]$target) {
    $out = & $CmdExe /d /c mklink /J $link $target 2>&1
    Assert ($LASTEXITCODE -eq 0) "a link $link to $target is made ($out)"
}

# A folder outside of everything, with a file that must survive.
function Target([string]$name) {
    $dir = Join-Path $Work $name
    $null = New-Item -ItemType Directory -Path $dir
    $text = [Guid]::NewGuid().ToString()
    [IO.File]::WriteAllText((Join-Path $dir 'keep.txt'), $text)
    return [pscustomobject]@{ Dir = $dir; Text = $text }
}

try {
    $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    Assert ($me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) 'the script runs elevated'
    Assert (@(Products).Count -eq 0) "no product $($m.product) is installed"
    Assert ($null -eq (Service)) "no service $($m.service) exists"
    NoRoot

    Step 'install' {
        $log = Msi '1-install' "/i `"$MsiFirst`""
        Removal $log 0 1
        $null = Running
        $script:packagedHash = ExeHash
        HasProducts @($CodeFirst)
        $prepared = Prepare
        HasText $prepared.File $prepared.Text
        $script:prepared = $prepared
    }

    Step 'a newer exe' {
        $script:newerHash = MakeNewer
    }

    # Modes a and d replace a newer exe: refused, however they reach msiexec, and nothing changes.
    Step 'refused repairs' {
        $servicePid = Running
        $cases = @("/fa `"$MsiFirst`"", "/fd `"$MsiFirst`"") +
            @('amus', 'AMUS', 'dmus', 'DMUS' | ForEach-Object { "/i `"$MsiFirst`" REINSTALL=ALL REINSTALLMODE=$_" }) +
            @("/i `"$MsiFirst`" REMOVE=ALL REINSTALL=ALL REINSTALLMODE=amus") # REMOVE=ALL does not make it an uninstall
        Assert ($cases.Count -eq 7) 'seven refused command lines'
        $number = 0
        foreach ($case in $cases) {
            $number++
            $log = Msi "2-refused-$number" $case 1603
            Assert ($log.Contains($Refusal)) 'the log shows the message of the launch condition'
            Assert ((ExeHash) -ceq $script:newerHash) 'the newer exe is unchanged'
            $after = Running
            Assert ($after -eq $servicePid) 'the service was not touched'
            HasProducts @($CodeFirst)
            Intact $script:prepared
        }
    }

    # The ordinary repair, and mode c (it only concerns files with the checksum attribute), keep the newer exe.
    Step 'repair' {
        foreach ($mode in 'omus', 'cmus', 'ocmus') {
            $log = Msi "2-repair-$mode" "/f$mode `"$MsiFirst`""
            Removal $log 0 1
            Assert ($log -match 'Property\(S\): REINSTALL = ALL') 'the run was a repair of everything'
            Assert ((ExeHash) -ceq $script:newerHash) "the repair $mode keeps the newer exe"
            Intact $script:prepared
            $null = Running
            HasProducts @($CodeFirst)
        }
    }

    # The way back from a broken exe: delete it and run the ordinary repair.
    Step 'rescue' {
        StopAgent
        Remove-Item -LiteralPath $ExePath -Force
        Assert (-not (Test-Path -LiteralPath $ExePath)) "$ExePath is deleted"
        $log = Msi '2-rescue' "/fomus `"$MsiFirst`""
        Removal $log 0 1
        $null = Running
        Assert ((ExeHash) -ceq $script:packagedHash) 'the packaged exe is back'
        Intact $script:prepared
        HasProducts @($CodeFirst)
    }

    Step 'upgrade' {
        $script:newerHash = MakeNewer
        $log = Msi '3-upgrade' "/i `"$MsiSecond`""
        Removal $log 0 2 # the new product, and the nested removal of the old one
        HasProducts @($CodeSecond)
        Intact $script:prepared
        $null = Running
        Assert ((ExeHash) -ceq $script:newerHash) 'the upgrade keeps the newer exe'
        Assert ($log -match 'Component: SupportService;\s+Installed: Local;\s+Request: Absent;\s+Action: Null') `
            'the old product leaves the service component, which the new one holds'
    }

    Step 'uninstall' {
        $log = Msi '4-uninstall' "/x $CodeSecond"
        Removal $log 1 0
        Gone
        NoRoot
        Assert (-not (Test-Path -LiteralPath $InstallDir)) "$InstallDir is gone"
    }

    Step 'uninstall with a file in use' {
        $null = Msi '5-install' "/i `"$MsiFirst`""
        $p = Prepare
        $free = Join-Path $p.Folder 'free.txt'
        [IO.File]::WriteAllText($free, 'free')
        Assert (Test-Path -LiteralPath $free -PathType Leaf) "$free exists before the uninstall"
        $handle = [IO.File]::Open($p.File, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
        try {
            $log = Msi '5-uninstall-in-use' "/x $CodeFirst"
            Removal $log 1 0
            Gone
            Assert (Test-Path -LiteralPath $p.File -PathType Leaf) 'the file in use stays'
            Assert (-not (Test-Path -LiteralPath $free)) 'the file beside it is gone: the action ran'
        } finally {
            $handle.Dispose()
        }
        HasText $p.File $p.Text
        Remove-Item -LiteralPath $UploadsRoot -Recurse -Force
        NoRoot
    }

    Step 'link inside the folder' {
        $null = Msi '6-install' "/i `"$MsiFirst`""
        $p = Prepare
        $t = Target 'inside'
        $link = Join-Path $p.Folder 'link'
        Junction $link $t.Dir
        HasText (Join-Path $link 'keep.txt') $t.Text
        $log = Msi '6-uninstall' "/x $CodeFirst"
        Removal $log 1 0
        Gone
        NoRoot
        HasText (Join-Path $t.Dir 'keep.txt') $t.Text
    }

    Step 'the folder is a link' {
        $null = Msi '7-install' "/i `"$MsiFirst`""
        NoRoot
        $t = Target 'root'
        $sub = Join-Path $t.Dir 'sub'
        $null = New-Item -ItemType Directory -Path $sub
        [IO.File]::WriteAllText((Join-Path $sub 'keep.txt'), $t.Text)
        Junction $UploadsRoot $t.Dir
        HasText (Join-Path $UploadsRoot 'keep.txt') $t.Text
        HasText (Join-Path $UploadsRoot 'sub\keep.txt') $t.Text
        $log = Msi '7-uninstall' "/x $CodeFirst"
        Removal $log 1 0
        Gone
        HasText (Join-Path $t.Dir 'keep.txt') $t.Text
        HasText (Join-Path $sub 'keep.txt') $t.Text
        $left = @(UploadsEntries)
        if ($left.Count -gt 0) {
            Write-Host '     the link itself is left'
            Assert ([bool]($left[0].Attributes -band [IO.FileAttributes]::ReparsePoint)) 'what is left is the link'
            & $CmdExe /d /c rd $UploadsRoot # never recursively
        } else {
            Write-Host '     the link itself is gone'
        }
        NoRoot
    }

    Step 'two products side by side' {
        $log = Msi '8-install-first' "/i `"$MsiFirst`""
        Removal $log 0 1
        $log = Msi '8-install-twin' "/i `"$MsiTwin`""
        Removal $log 0 1
        HasProducts @($CodeFirst, $CodeTwin)
        $p = Prepare
        $servicePid = Running
        $log = Msi '8-uninstall-first' "/x $CodeFirst"
        Removal $log 0 1
        HasProducts @($CodeTwin)
        Intact $p
        $after = Running
        Assert ($after -eq $servicePid) 'the service was not touched'
        $log = Msi '8-uninstall-twin' "/x $CodeTwin"
        Removal $log 1 0
        Gone
        NoRoot
    }

    Step 'properties on the command line change nothing' {
        $null = Msi '9-install' "/i `"$MsiFirst`""
        $null = Prepare
        $other = Join-Path $Work 'other'
        $decoy = Join-Path $other $m.uploads
        $null = New-Item -ItemType Directory -Path $decoy
        $keep = Join-Path $decoy 'keep.txt'
        [IO.File]::WriteAllText($keep, 'keep')
        Assert (-not $other.Contains(' ')) "no space in $other (it goes to the command line unquoted)"
        $log = Msi '9-uninstall' "/x $CodeFirst UploadsCmdExe=$System32\hostname.exe ProgramFiles64Folder=$other\"
        Assert ($log.IndexOf("$other\", [StringComparison]::OrdinalIgnoreCase) -ge 0) 'the run received the properties of the command line'
        Removal $log 1 0 # also checks that the command still names the real folder
        NoRoot
        HasText $keep 'keep'
        Gone
    }

    # The refusal is only for a repair: these runs go through with a replacing mode on the command line.
    Step 'a replacing mode at install, upgrade and uninstall' {
        $log = Msi '10-install' "/i `"$MsiFirst`" REINSTALLMODE=amus"
        Assert ($log -match 'Property\(S\): REINSTALLMODE = amus') 'the install received the mode'
        Removal $log 0 1
        HasProducts @($CodeFirst)
        $null = Running
        $log = Msi '10-upgrade' "/i `"$MsiSecond`" REINSTALLMODE=amus"
        Assert ($log -match 'Property\(S\): REINSTALLMODE = amus') 'the upgrade received the mode'
        Removal $log 0 2
        HasProducts @($CodeSecond)
        $null = Running
        $log = Msi '10-uninstall' "/x $CodeSecond REINSTALLMODE=amus"
        Assert ($log -match 'Property\(S\): REINSTALLMODE = amus') 'the uninstall received the mode'
        Removal $log 1 0
        Gone
        NoRoot
    }

    $script:step = 'end'
    $expected = @('install', 'a newer exe', 'refused repairs', 'repair', 'rescue', 'upgrade', 'uninstall',
        'uninstall with a file in use', 'link inside the folder', 'the folder is a link', 'two products side by side',
        'properties on the command line change nothing', 'a replacing mode at install, upgrade and uninstall')
    Assert (($script:done -join '|') -ceq ($expected -join '|')) "all $($expected.Count) steps ran"
    Write-Host "$($script:checks) checks passed"
} finally {
    $daemonLog = Join-Path $env:ProgramData 'it-support\daemon.log'
    if (Test-Path -LiteralPath $daemonLog) { Copy-Item -LiteralPath $daemonLog -Destination $LogDir -ErrorAction Continue }
}
exit 0
