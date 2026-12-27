# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# Installs the MSIs of tools/ci/windows_msis.py on a Windows machine and checks which repairs are refused, what stays of the
# exe, the product and the folder for uploaded programs, and runs --install-service from several folders, also while the service
# runs. It changes the machine (services, products, folders under Program Files): only for a CI runner that is thrown away
# (job msi-windows), elevated. -Python runs server/tests/protected_folder_cli.py, the relay's side of that folder.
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

# The names (never the data) of the values of the relay's registry key, in the 64-bit view.
function EnrollValueNames() {
    $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey('LocalMachine', 'Registry64')
    try {
        $key = $hklm.OpenSubKey($m.registry)
        if ($null -eq $key) { return @() }
        try { return @($key.GetValueNames()) } finally { $key.Dispose() }
    } finally {
        $hklm.Dispose()
    }
}

# The service removes EnrollKey once it holds its own sealed copy. The relay of these MSIs does not resolve, so
# no enrollment ever succeeds here: the removal does not wait for one.
function KeyRemoved() {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    do {
        $late = $watch.Elapsed.TotalSeconds -ge 60 # checked before the read: the assertion sees a fresh value
        $names = @(EnrollValueNames)
        $gone = $names -contains 'EnrollUrl' -and $names -notcontains 'EnrollKey'
        if (-not $gone -and -not $late) { Start-Sleep -Seconds 1 }
    } while (-not $gone -and -not $late)
    if ($gone) { Write-Host "EnrollKey was gone after $([int]$watch.Elapsed.TotalSeconds) s of waiting" }
    Assert ($names -contains 'EnrollUrl') "EnrollUrl is under HKLM\$($m.registry)"
    Assert ($names -notcontains 'EnrollKey') 'EnrollKey is removed within 60 seconds, without an enrollment'
}

# Owner, SDDL and which of the broad groups an entry lets read. A record only: nothing is asserted.
function WriteRights([string]$what, [object]$acl, [int]$readMask) {
    Write-Host "RIGHTS: $what"
    Write-Host "RIGHTS:   owner $($acl.Owner)"
    Write-Host "RIGHTS:   sddl $($acl.Sddl)"
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    $groups = [ordered]@{ 'Users' = 'S-1-5-32-545'; 'Authenticated Users' = 'S-1-5-11'; 'Everyone' = 'S-1-1-0'; 'INTERACTIVE' = 'S-1-5-4' }
    foreach ($name in $groups.Keys) {
        $found = @{ Allow = $false; Deny = $false }
        foreach ($rule in $rules) {
            if ($rule.IdentityReference.Value -ne $groups[$name]) { continue }
            if ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) { continue }
            $rights = if ($rule -is [Security.AccessControl.RegistryAccessRule]) { [int]$rule.RegistryRights } else { [int]$rule.FileSystemRights }
            if ($rights -band $readMask) { $found[[string]$rule.AccessControlType] = $true }
        }
        Write-Host "RIGHTS:   $($name): read allowed $($found.Allow), read denied $($found.Deny)"
    }
}

# Opens both as a new local account that is only in Users, with an interactive logon, as a person at the PC would.
function ProbeRead([string]$package) {
    Add-Type -Namespace CiProbe -Name Native -MemberDefinition @'
[DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
public static extern bool LogonUser(string user, string domain, string password, int type, int provider,
    out Microsoft.Win32.SafeHandles.SafeAccessTokenHandle token);
'@
    $name = "msiprobe$([Guid]::NewGuid().ToString('N').Substring(0, 8))"
    $password = "Aa1!$([Guid]::NewGuid().ToString('N'))"
    $created = $false
    $token = $null
    try {
        $null = New-LocalUser -Name $name -Password (ConvertTo-SecureString $password -AsPlainText -Force)
        $created = $true
        Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $name
        if (-not [CiProbe.Native]::LogonUser($name, '.', $password, 2, 0, [ref]$token)) {
            throw "LogonUser failed with error $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
        }
        $result = [Collections.Generic.List[string]]::new()
        [Security.Principal.WindowsIdentity]::RunImpersonated($token, [Action] {
                try {
                    $key = [Microsoft.Win32.RegistryKey]::OpenBaseKey('LocalMachine', 'Registry64').OpenSubKey($m.registry)
                    if ($null -eq $key) { $result.Add('registry key: not found') }
                    else { $null = $key.GetValueNames(); $key.Dispose(); $result.Add('registry key: readable') }
                } catch {
                    $result.Add("registry key: not readable ($($_.Exception.GetBaseException().GetType().Name))")
                }
                if (-not $package) { $result.Add('cached MSI: path unknown') }
                else {
                    try { [IO.File]::OpenRead($package).Dispose(); $result.Add('cached MSI: readable') }
                    catch { $result.Add("cached MSI: not readable ($($_.Exception.GetBaseException().GetType().Name))") }
                }
            })
        foreach ($line in $result) { Write-Host "RIGHTS: non-administrator account, $line" }
    } finally {
        if ($null -ne $token) { $token.Dispose() }
        if ($created) { Remove-LocalUser -Name $name }
    }
}

# Who can read the relay's registry key and the MSI that Windows Installer keeps. Recorded, never a failure.
function RecordRights([string]$code) {
    $package = ''
    try {
        $path = "HKLM:\$($m.registry)"
        WriteRights "registry key HKLM\$($m.registry)" (Get-Acl -LiteralPath $path) ([int][Security.AccessControl.RegistryRights]::QueryValues)
    } catch {
        Write-Host "RIGHTS: the rights of the registry key were not recorded: $($_.Exception.Message)"
    }
    try {
        $installer = New-Object -ComObject WindowsInstaller.Installer
        $package = [string]$installer.GetType().InvokeMember('ProductInfo', [Reflection.BindingFlags]::GetProperty, $null,
            $installer, [object[]]@($code, 'LocalPackage'))
        # ReadData, or the generic read and all bits of an entry
        WriteRights "cached MSI $package" (Get-Acl -LiteralPath $package) (1 -bor 0x10000000 -bor [int]::MinValue)
    } catch {
        Write-Host "RIGHTS: the rights of the cached MSI were not recorded: $($_.Exception.Message)"
    }
    try { ProbeRead $package } catch { Write-Host "RIGHTS: no probe with a non-administrator account: $($_.Exception.Message)" }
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

# Ctrl+Alt+Del: the policy value the service changes, and its record of the old value in the product's key (64-bit view).
$SasPolicyPath = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'
$SasPolicyName = 'SoftwareSASGeneration'
$SasRecordName = 'SASPolicyBefore'

# The data of a value; $null when the key or the value is not there.
function HklmValue([string]$path, [string]$name) {
    $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey('LocalMachine', 'Registry64')
    try {
        $key = $hklm.OpenSubKey($path)
        if ($null -eq $key) { return $null }
        try { return $key.GetValue($name, $null) } finally { $key.Dispose() }
    } finally {
        $hklm.Dispose()
    }
}

# $null deletes the value; a number is written as a DWORD.
function SetSasPolicy([object]$value) {
    $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey('LocalMachine', 'Registry64')
    try {
        $key = $hklm.CreateSubKey($SasPolicyPath)
        try {
            if ($null -eq $value) { $key.DeleteValue($SasPolicyName, $false) }
            else { $key.SetValue($SasPolicyName, [int]$value, [Microsoft.Win32.RegistryValueKind]::DWord) }
        } finally { $key.Dispose() }
    } finally {
        $hklm.Dispose()
    }
}

function SasPolicy() { return HklmValue $SasPolicyPath $SasPolicyName }

function SasRecord() { return HklmValue $m.registry $SasRecordName }

function SasText([object]$value) { if ($null -eq $value) { return 'not set' } else { return "$value" } }

# Installs with the policy at $before and waits until the service has set $during and written $record ($null: none).
function SasInstall([string]$name, [object]$before, [int]$during, [object]$record) {
    SetSasPolicy $before
    Assert ($null -eq (SasRecord)) "$name, no record before the install"
    $null = Msi "11-sas-install-$name" "/i `"$MsiFirst`""
    $null = Running # the service reports it only after it has dealt with the policy
    KeyRemoved
    $limit = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $limit -and (SasPolicy) -ne $during) { Start-Sleep -Seconds 1 }
    SasHolds "$name, the service runs" $during $record
}

function SasHolds([string]$when, [object]$value, [object]$record) {
    $have = SasPolicy
    Assert ((SasText $have) -ceq (SasText $value)) "$when, $SasPolicyName is $(SasText $value) (found $(SasText $have))"
    $kept = SasRecord
    Assert ((SasText $kept) -ceq (SasText $record)) "$when, the record is $(SasText $record) (found $(SasText $kept))"
}

# Uninstalls; right after it the policy is $after and the record is gone.
function SasUninstall([string]$name, [object]$after) {
    $null = Msi "11-sas-uninstall-$name" "/x $CodeFirst"
    Gone
    SasHolds "$name, after the uninstall" $after $null
}

# The folders and the copy of the exe for the steps about --install-service. On the system drive: a file that is moved to
# Program Files keeps its rights only on the same drive.
$CiDir = Join-Path "$env:SystemDrive\" "its-ci-$([Guid]::NewGuid().ToString('N'))"
$AgentCopy = Join-Path $CiDir "copy\$($m.exe)"
$Admins = 'S-1-5-32-544'
$Users = 'S-1-5-32-545'
$OtherAccount = 'S-1-5-19' # LocalService: neither SYSTEM nor an administrator

function Rights([string]$path, [string[]]$arguments) {
    $out = & (Join-Path $System32 'icacls.exe') $path @arguments 2>&1
    Assert ($LASTEXITCODE -eq 0) "icacls $path $arguments ($out)"
}

function OwnerSid([string]$path) {
    return (Get-Acl -LiteralPath $path).GetOwner([Security.Principal.SecurityIdentifier]).Value
}

# A folder with a copy of the exe, made the ordinary way; returns the path of the exe.
function NewPlace([string]$dir) {
    $null = New-Item -ItemType Directory -Path $dir
    $exe = Join-Path $dir $m.exe
    Copy-Item -LiteralPath $AgentCopy -Destination $exe
    return $exe
}

function RemovePlace([string]$dir) {
    $limit = (Get-Date).AddSeconds(30)
    while ((Test-Path -LiteralPath $dir) -and (Get-Date) -lt $limit) {
        try { Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction Stop } catch { Start-Sleep -Seconds 1 } # the exe may still end
    }
    Assert (-not (Test-Path -LiteralPath $dir)) "$dir is removed"
}

# One command of the exe, with its expected exit code.
function Agent([string]$exe, [string]$argument, [int]$code) {
    $r = Capture $exe @($argument) '' 90
    Assert (-not $r.TimedOut) "$exe $argument ends within 90 seconds"
    Assert ($r.Code -eq $code) "$exe $argument ends with exit code $code (got $($r.Code): $($r.Out.Trim()) $($r.Err.Trim()))"
    return $r
}

function ServiceText() {
    $s = Service
    if ($null -eq $s) { return 'no service' }
    return "$($s.PathName) | $($s.StartMode) | $($s.State) | process $($s.ProcessId)"
}

# --install-service is refused with these texts, and the service, or its absence, is as before.
function Refused([string]$exe, [string[]]$texts) {
    $before = ServiceText
    $r = Agent $exe '--install-service' 1
    Assert ($r.Err.StartsWith('install-service: refused, nothing was changed: ', [StringComparison]::Ordinal)) "it is refused: $($r.Err.Trim())"
    foreach ($text in $texts + "below the 64-bit Program Files folder, for example `"$ProgramFiles\") {
        Assert ($r.Err.Contains($text)) "the refusal has the text: $text"
    }
    Assert ([string]::IsNullOrEmpty($r.Out)) 'nothing is reported as installed'
    $after = ServiceText
    Assert ($after -ceq $before) "the service is as before: $before (found: $after)"
}

# --install-service is accepted: the service is registered with exactly the path $real, and runs it.
function Accepted([string]$exe, [string]$real) {
    $null = Agent $exe '--install-service' 0
    $limit = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $limit -and (Service).State -ne 'Running') { Start-Sleep -Seconds 1 }
    $s = Service
    Assert ($s.State -eq 'Running') "the service is running (state $($s.State))"
    Assert ($s.PathName -ceq "`"$real`"") "the service is registered with $real (path $($s.PathName))"
    Assert ($s.StartMode -eq 'Auto' -and $s.StartName -eq 'LocalSystem') "it starts by itself as LocalSystem ($($s.StartMode), $($s.StartName))"
    $p = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$($s.ProcessId)"
    Assert ($null -ne $p -and $p.ExecutablePath -eq $real) "its process runs $real"
    Start-Sleep -Seconds 5
    $again = Service
    Assert ($null -ne $again -and $again.ProcessId -eq $s.ProcessId) 'the service did not crash or restart within 5 seconds'
}

function Unregister([string]$exe) {
    $null = Agent $exe '--uninstall-service' 0
    $limit = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $limit -and $null -ne (Service)) { Start-Sleep -Seconds 1 }
    Assert ($null -eq (Service)) "the service $($m.service) is gone"
    Assert (Test-Path -LiteralPath $exe -PathType Leaf) "$exe stays"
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
        KeyRemoved
        RecordRights $CodeFirst
        $script:packagedHash = ExeHash
        HasProducts @($CodeFirst)
        $prepared = Prepare
        HasText $prepared.File $prepared.Text
        $script:prepared = $prepared
    }

    Step 'a newer exe' {
        $script:newerHash = MakeNewer
    }

    # Modes a and d replace a newer exe: refused, however they reach msiexec, and nothing changes. REMOVE=ALL is an uninstall
    # only without the properties that Windows Installer evaluates after REMOVE: with any one of them the run is refused too.
    Step 'refused repairs' {
        $servicePid = Running
        $cases = @("/fa `"$MsiFirst`"", "/fd `"$MsiFirst`"") +
            @('amus', 'AMUS', 'dmus', 'DMUS' | ForEach-Object { "/i `"$MsiFirst`" REINSTALL=ALL REINSTALLMODE=$_" }) +
            @("/i `"$MsiFirst`" REMOVE=ALL REINSTALL=ALL REINSTALLMODE=amus") # REMOVE=ALL does not make it an uninstall
        # A feature for the feature properties, the service's component for COMPADD*, the exe's file key for FILEADD*.
        $component = $m.msis.first.component
        $later = @('ADDSOURCE=ALL', 'ADDDEFAULT=ALL', 'ADVERTISE=ALL',
            "COMPADDLOCAL=$component", "COMPADDSOURCE=$component", "COMPADDDEFAULT=$component",
            'FILEADDLOCAL=SupportExe', 'FILEADDSOURCE=SupportExe', 'FILEADDDEFAULT=SupportExe')
        $cases += @($later | ForEach-Object { "/i `"$MsiFirst`" REMOVE=ALL $_ REINSTALLMODE=amus" })
        $cases += "/i `"$MsiFirst`" REMOVE=ALL $($later[0]) REINSTALLMODE=dmus"
        Assert ($cases.Count -eq 17) 'seventeen refused command lines'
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
            KeyRemoved # the repair wrote the value again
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
        KeyRemoved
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

    Step 'the Ctrl+Alt+Del policy' {
        $original = SasPolicy
        try {
            $cases = @(
                @{ name = 'absent'; before = $null; during = 1; record = 'old=absent wrote=1' },
                @{ name = 'zero'; before = 0; during = 1; record = 'old=0 wrote=1' },
                @{ name = 'two'; before = 2; during = 3; record = 'old=2 wrote=3' },
                @{ name = 'one'; before = 1; during = 1; record = $null })
            foreach ($c in $cases) {
                SasInstall $c.name $c.before $c.during $c.record
                SasUninstall $c.name $c.before
            }

            # Somebody else changes the value while the service runs: it stays.
            SasInstall 'changed' 2 3 'old=2 wrote=3'
            SetSasPolicy 0
            SasUninstall 'changed' 0

            # A killed service restores nothing; the process of the recovery action keeps the record of the first start.
            SasInstall 'killed' 0 1 'old=0 wrote=1'
            $first = Running
            Stop-Process -Id $first -Force
            $limit = (Get-Date).AddSeconds(90)
            do {
                Start-Sleep -Seconds 1
                $s = Service
                $back = $null -ne $s -and $s.State -eq 'Running' -and $s.ProcessId -gt 0 -and $s.ProcessId -ne $first
            } while (-not $back -and (Get-Date) -lt $limit)
            Assert $back 'the recovery action started a new process within 90 seconds'
            $null = Running
            SasHolds 'killed, the service runs again' 1 'old=0 wrote=1'
            SasUninstall 'killed' 0
        } finally {
            SetSasPolicy $original # the runner's own value
        }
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
        # The control for the refused REMOVE=ALL cases: the same command line without another property is an uninstall.
        $null = Msi '10-install-again' "/i `"$MsiFirst`""
        $null = Running
        $log = Msi '10-remove-all' "/i `"$MsiFirst`" REMOVE=ALL REINSTALLMODE=amus"
        Assert ($log -match 'Property\(S\): REINSTALLMODE = amus') 'the removal received the mode'
        Removal $log 1 0
        Gone
        NoRoot
    }

    # --install-service registers the exe only from a folder of its own below Program Files that nobody else may change.
    Step 'service install: refused places' {
        $null = Msi '12-install' "/i `"$MsiFirst`""
        $null = Running
        KeyRemoved
        $null = New-Item -ItemType Directory -Path $CiDir
        Rights $CiDir @('/inheritance:r', '/grant', "*S-1-5-18:(OI)(CI)F", "*$($Admins):(OI)(CI)F") # nothing from the drive's root
        $null = New-Item -ItemType Directory -Path (Split-Path $AgentCopy)
        Copy-Item -LiteralPath $ExePath -Destination $AgentCopy

        $open = Join-Path $CiDir 'open'
        $openExe = NewPlace $open
        Rights $open @('/grant', "*$($Users):(OI)(CI)M")

        $directExe = Join-Path $ProgramFiles 'its-ci-direct.exe'
        Copy-Item -LiteralPath $AgentCopy -Destination $directExe

        $x86 = Join-Path ([Environment]::GetFolderPath('ProgramFilesX86')) 'its-ci-x86'
        $x86Exe = NewPlace $x86

        $loose = Join-Path $ProgramFiles 'its-ci-loose'
        $looseExe = NewPlace $loose
        Rights $loose @('/grant', "*$($Users):(OI)(CI)M")

        $foreign = Join-Path $ProgramFiles 'its-ci-foreign'
        $foreignExe = NewPlace $foreign
        $foreignFile = Join-Path $foreign 'note.txt'
        [IO.File]::WriteAllText($foreignFile, 'x')
        Rights $foreignFile @('/setowner', "*$OtherAccount")

        # Moved on the same drive, the exe brings its owner and its rights along.
        $script:moved = Join-Path $ProgramFiles 'its-ci-moved'
        $script:movedExe = Join-Path $script:moved $m.exe
        $from = Join-Path $CiDir 'user'
        $null = New-Item -ItemType Directory -Path $from, $script:moved
        Rights $from @('/grant', "*$($Users):(OI)(CI)M")
        $fromExe = Join-Path $from $m.exe
        Copy-Item -LiteralPath $AgentCopy -Destination $fromExe
        Rights $fromExe @('/setowner', "*$OtherAccount")
        [IO.File]::Move($fromExe, $script:movedExe)
        Assert ((OwnerSid $script:movedExe) -ceq $OtherAccount) 'the moved exe keeps its owner'
        Assert ((Get-Acl -LiteralPath $script:movedExe).Sddl -match '\(A;[A-Z]*;0x1301bf;;;BU\)') 'the moved exe keeps its rights'

        $cases = @(
            @{ exe = $openExe; texts = @("`"$openExe`" does not lie below `"$ProgramFiles`"") },
            @{ exe = $directExe; texts = @("`"$directExe`" lies directly in `"$ProgramFiles`"") },
            @{ exe = $x86Exe; texts = @("`"$x86Exe`" lies below ", 'the folder for 32-bit programs') },
            @{ exe = $looseExe; texts = @("`"$loose`" may be changed by ", "($Users)") },
            @{ exe = $foreignExe; texts = @("`"$foreignFile`" is owned by ", "($OtherAccount)") },
            @{ exe = $script:movedExe; texts = @("`"$script:movedExe`" is owned by ", "($OtherAccount)") })
        foreach ($c in $cases) { Refused $c.exe $c.texts } # the service of the MSI runs
        $null = Running
        Unregister $ExePath
        foreach ($c in $cases) { Refused $c.exe $c.texts } # there is no service, and none is made
        Assert ($null -eq (Service)) 'no refusal made a service'

        Remove-Item -LiteralPath $directExe -Force
        foreach ($dir in $x86, $loose, $foreign) { RemovePlace $dir }
    }

    # The folder as the MSI left it, with the previous exe that an update leaves beside the new one, written by the service.
    Step 'service install: the folder of the MSI' {
        $old = "$ExePath.old"
        Copy-Item -LiteralPath $ExePath -Destination $old
        Rights $old @('/setowner', '*S-1-5-18')
        Accepted $ExePath $ExePath
        $limit = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $limit -and (Test-Path -LiteralPath $old)) { Start-Sleep -Seconds 1 }
        Assert (-not (Test-Path -LiteralPath $old)) 'the started service removed the previous exe'
        $log = Msi '12-uninstall' "/x $CodeFirst"
        Removal $log 1 0
        Gone
        NoRoot
        Assert (-not (Test-Path -LiteralPath $InstallDir)) "$InstallDir is gone"
    }

    Step 'service install: a folder made by hand' {
        $first = Join-Path $ProgramFiles 'its-ci-first'
        $firstExe = NewPlace $first
        Write-Host "RIGHTS: EnableLUA $(HklmValue $SasPolicyPath 'EnableLUA'), user $([Security.Principal.WindowsIdentity]::GetCurrent().User.Value)"
        WriteRights $ProgramFiles (Get-Acl -LiteralPath $ProgramFiles) 1
        WriteRights $first (Get-Acl -LiteralPath $first) 1
        WriteRights $firstExe (Get-Acl -LiteralPath $firstExe) 1
        Accepted $firstExe $firstExe

        # Started through a link: the service that is there gets the real path, two folders down.
        StopAgent
        $second = Join-Path $ProgramFiles 'its-ci-second'
        $secondExe = NewPlace (Join-Path $second 'agent')
        $link = Join-Path $CiDir 'link'
        Junction $link (Split-Path $secondExe)
        Accepted (Join-Path $link $m.exe) $secondExe
        Unregister $secondExe
        & $CmdExe /d /c rd $link # never recursively
        Assert (-not (Test-Path -LiteralPath $link)) 'the link is removed'
        RemovePlace $first
        RemovePlace $second
    }

    # A running service is registered anew and not restarted; the command says so and names the restart.
    Step 'service install: a running service' {
        $first = Join-Path $ProgramFiles 'its-ci-running-first'
        $second = Join-Path $ProgramFiles 'its-ci-running-second'
        $firstExe = NewPlace $first
        $secondExe = NewPlace $second
        Accepted $firstExe $firstExe
        $old = (Service).ProcessId

        $want = @(
            "$($m.service) service registered with `"$secondExe`"",
            'The service was already running and was not restarted: a changed exe is used only after a restart.',
            "To restart it (this ends running support sessions): powershell -Command `"Restart-Service $($m.service)`"") -join "`n"
        foreach ($run in 'first', 'second') { # the text is the same when the path is registered already
            $r = Agent $secondExe '--install-service' 0
            $text = $r.Out.Replace("`r`n", "`n").TrimEnd("`n")
            Assert ($text -ceq $want) "the $run run says that the service was not restarted: $text"
            Assert (-not $text.Contains('installed and started')) 'it does not report a start'
            Start-Sleep -Seconds 5
            $s = Service
            Assert ($s.PathName -ceq "`"$secondExe`"") "the service is registered with $secondExe (path $($s.PathName))"
            Assert ($s.State -eq 'Running') "the service is running (state $($s.State))"
            Assert ($s.ProcessId -eq $old) "it is the same process ($old, found $($s.ProcessId))"
            $p = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$old"
            Assert ($null -ne $p -and $p.ExecutablePath -eq $firstExe) "the process still runs $firstExe"
        }

        # The command exactly as printed, from a command prompt.
        $command = ($want -split "`n")[2] -replace '^[^:]*: ', ''
        $batch = Join-Path $Work 'restart.cmd'
        [IO.File]::WriteAllText($batch, "@$command`r`n")
        # PowerShell 7 leaves its module path to the child.
        $r = Capture $CmdExe @('/d', '/c', $batch) '' 90 @('PSModulePath')
        Assert (-not $r.TimedOut -and $r.Code -eq 0) "$command succeeds (exit code $($r.Code): $($r.Err.Trim()))"
        $limit = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $limit -and ((Service).State -ne 'Running' -or (Service).ProcessId -eq $old)) { Start-Sleep -Seconds 1 }
        $s = Service
        Assert ($s.State -eq 'Running') "the service is running (state $($s.State))"
        Assert ($s.ProcessId -gt 0 -and $s.ProcessId -ne $old) "it is a new process ($old before, now $($s.ProcessId))"
        $p = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$($s.ProcessId)"
        Assert ($null -ne $p -and $p.ExecutablePath -eq $secondExe) "the new process runs $secondExe"

        Unregister $secondExe
        RemovePlace $first
        RemovePlace $second
    }

    # The repair of the documentation (page install-agent): first the owner, then the rights.
    Step 'service install: a moved exe is repaired' {
        Refused $script:movedExe @("`"$script:movedExe`" is owned by ", "($OtherAccount)")
        Rights $script:movedExe @('/setowner', "*$Admins")
        Refused $script:movedExe @("`"$script:movedExe`" may be changed by ", "($Users)") # the owner alone is not enough
        Rights $script:movedExe @('/reset')
        Accepted $script:movedExe $script:movedExe
        Unregister $script:movedExe
        RemovePlace $script:moved
        RemovePlace $CiDir
    }

    $script:step = 'end'
    $expected = @('install', 'a newer exe', 'refused repairs', 'repair', 'rescue', 'upgrade', 'uninstall',
        'uninstall with a file in use', 'link inside the folder', 'the folder is a link', 'two products side by side',
        'properties on the command line change nothing', 'the Ctrl+Alt+Del policy',
        'a replacing mode at install, upgrade and uninstall', 'service install: refused places',
        'service install: the folder of the MSI', 'service install: a folder made by hand',
        'service install: a running service', 'service install: a moved exe is repaired')
    Assert (($script:done -join '|') -ceq ($expected -join '|')) "all $($expected.Count) steps ran"
    # every start on this machine accepted its own state directory, so what one start sealed there the next one read
    $aside = @(Get-ChildItem -LiteralPath $env:ProgramData -Filter 'it-support.untrusted-*' -Force)
    Assert ($aside.Count -eq 0) 'no start moved the state directory aside'
    $stateOwner = (Get-Acl -LiteralPath (Join-Path $env:ProgramData 'it-support')).GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    Assert (@('S-1-5-32-544', 'S-1-5-18') -ccontains $stateOwner) "the state directory is owned by Administrators or SYSTEM: $stateOwner"
    Write-Host "$($script:checks) checks passed"
} finally {
    $daemonLog = Join-Path $env:ProgramData 'it-support\daemon.log'
    if (Test-Path -LiteralPath $daemonLog) { Copy-Item -LiteralPath $daemonLog -Destination $LogDir -ErrorAction Continue }
}
exit 0
