# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
#
# The parts of the CI job `windows` that need PowerShell (see docs/ci.md). Only for a throwaway runner: it makes a local
# account and runs programs as the service account.
#   prepare  a local test account for the TestWindows tests, and the two test programs of `legacy`
#   legacy   a state directory made by the service account the way 0.1.0 made it is accepted; with a file of another
#            account in it, it is replaced
param([Parameter(Mandatory)][ValidateSet('prepare', 'legacy')][string]$Step)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$account = 'itsuser'
$legacyState = Join-Path $env:RUNNER_TEMP 'legacystate.exe'
$linkTest = Join-Path $env:RUNNER_TEMP 'link.test.exe'
$dir = Join-Path $env:ProgramData 'it-support-ci'

function Assert-Exit([string]$What) {
    if ($LASTEXITCODE -ne 0) { throw "$What failed with exit code $LASTEXITCODE" }
}

# Runs a command line as SYSTEM through a scheduled task, prints its output and fails on a nonzero result.
function Invoke-AsSystem([string]$CmdLine, [string]$Log) {
    $task = "it-support-ci-$([guid]::NewGuid().ToString('N'))"
    # the task has an environment of its own: what the tests read is set here
    $line = "set `"IT_SUPPORT_TEST_LEGACY_DIR=$dir`"&& set `"IT_SUPPORT_TEST_REQUIRE_WINDOWS=1`"&& $CmdLine > `"$Log`" 2>&1"
    $action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32\cmd.exe') -Argument "/d /s /c `"$line`"" -WorkingDirectory $env:RUNNER_TEMP
    Register-ScheduledTask -TaskName $task -Action $action -User 'NT AUTHORITY\SYSTEM' -RunLevel Highest | Out-Null
    try {
        Start-ScheduledTask -TaskName $task
        $deadline = (Get-Date).AddSeconds(60)
        do {
            Start-Sleep -Milliseconds 500
            $state = (Get-ScheduledTask -TaskName $task).State
            $result = (Get-ScheduledTaskInfo -TaskName $task).LastTaskResult
            # 267009 running, 267011 not started yet, 267045 queued
            $pending = $state -eq 'Running' -or $state -eq 'Queued' -or $result -in 267009, 267011, 267045
        } while ($pending -and (Get-Date) -lt $deadline)
    }
    finally {
        Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
    }
    if (Test-Path -LiteralPath $Log) { Get-Content -LiteralPath $Log | Write-Host }
    if ($pending) { throw "not finished after 60 s: $CmdLine" }
    if ($result -ne 0) { throw "result $result as SYSTEM: $CmdLine" }
}

# The log of a test run must show that the test ran and passed.
function Assert-Passed([string]$Log, [string]$Test) {
    if (-not (Select-String -LiteralPath $Log -Pattern "--- PASS: $Test " -SimpleMatch -Quiet)) { throw "$Test did not pass (or did not run)" }
    if (Select-String -LiteralPath $Log -Pattern '--- SKIP' -SimpleMatch -Quiet) { throw "$Test was skipped" }
}

function Invoke-TestAsSystem([string]$Test) {
    $log = Join-Path $env:RUNNER_TEMP "$Test.system.log"
    Invoke-AsSystem "`"$linkTest`" -test.v -test.timeout 50s -test.run `"^$Test`$`"" $log
    Assert-Passed $log $Test
}

if ($Step -eq 'prepare') {
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    # the fixed start meets the complexity rule
    $password = 'Aa1!' + ([Convert]::ToBase64String($bytes) -replace '[+/=]', 'x')
    Write-Output "::add-mask::$password"
    New-LocalUser -Name $account -Password (ConvertTo-SecureString $password -AsPlainText -Force) -PasswordNeverExpires -AccountNeverExpires | Out-Null
    Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $account # Users
    # the names that daemon/core/internal/wintest reads
    Add-Content -LiteralPath $env:GITHUB_ENV -Value "IT_SUPPORT_TEST_USER=$account", "IT_SUPPORT_TEST_PASSWORD=$password"

    Set-Location (Join-Path $PSScriptRoot '..\..\daemon')
    go build -o $legacyState ./core/link/testdata/legacystate
    Assert-Exit 'go build legacystate'
    go test -c -o $linkTest ./core/link
    Assert-Exit 'go test -c ./core/link'
    return
}

if (Test-Path -LiteralPath $dir) { throw "$dir exists already" }

Invoke-AsSystem "`"$legacyState`" `"$dir`"" (Join-Path $env:RUNNER_TEMP 'legacystate.log')

@(Get-Item -LiteralPath $dir -Force) + @(Get-ChildItem -LiteralPath $dir -Recurse -Force) |
    ForEach-Object { '{0} | {1}' -f $_.FullName, (Get-Acl -LiteralPath $_.FullName).Owner } | Write-Host

# the service account's own sealed keys stay valid
Invoke-TestAsSystem 'TestWindowsSealedBlobIsAccepted'

$accepted = 'TestWindowsLegacyStateDirIsAccepted'
Invoke-TestAsSystem $accepted

# the same as the runner's administrator (a manual run)
$env:IT_SUPPORT_TEST_LEGACY_DIR = $dir
$log = Join-Path $env:RUNNER_TEMP "$accepted.admin.log"
& $linkTest '-test.v' '-test.timeout' '50s' '-test.run' "^$accepted`$" | Tee-Object -FilePath $log
Assert-Exit $accepted
Assert-Passed $log $accepted

$added = Join-Path $dir 'added'
Set-Content -LiteralPath $added -Value 'x'
icacls.exe $added /setowner $account
Assert-Exit 'icacls /setowner'
Invoke-TestAsSystem 'TestWindowsLegacyStateDirWithForeignFileIsReplaced'
# without the variable the test makes a directory of its own: this one must be the one that was renamed
if (-not (Test-Path -Path "$dir.untrusted-*")) { throw "$dir was not renamed" }
