# Continuous integration

Three workflows, on GitHub-hosted runners only (`ubuntu-24.04`; the job `windows` on `windows-2025`):
`.github/workflows/pr.yml` (named `CI`), described here, `.github/workflows/release.yml` (named `Release`, [below](#release)) and
`.github/workflows/dependency-scan.yml` (named `Dependency scan`, [below](#dependency-scan)). `CI` runs on pull
requests, on pushes to `main` and on manual dispatch (`workflow_dispatch`).

`CI` uses no secrets, has `permissions: contents: read`, and pins every action to a full commit SHA (the version is in a
comment next to it). A new push to a pull request cancels the run in progress for that pull request; a run in progress
on `main` is never cancelled. Runners are fresh virtual machines thrown away after each job, so tools are installed with
apt in the job that needs them.

## Jobs

| Job | What it checks |
|---|---|
| `python` | Python 3.12; ffmpeg, wixl, msitools and tesseract (with the `eng` and `rus` packs and the DejaVu font) from apt; `tools/ci/check-lock.sh` (`uv.lock` and the exports `server/requirements*.lock.txt` are current); `pip install --require-hashes -r server/requirements-test.lock.txt` (the exact versions of `server/uv.lock`) and `pip install --no-deps ./server`; then `tools/ci/python-tests.sh`: a preflight (imports and tools present) and `pytest server/tests`, where any skipped test fails the job except two allow-listed environment-dependent ones (the POSIX-ACL test in `vendor/test_safe_fs_bounded.py`, the root-only tests in `contract/test_contract_safety.py`). Uses `pytest-xdist` (`-n auto`) when installed. Then `tools/ci/check-caddy-example.py`: `deploy/Caddyfile.example` in a real Caddy (image pinned by version and digest): `caddy validate`, then requests with raw targets against a stub upstream, which must get the allowed ones unchanged and none of the refused ones, and request bodies: `/enroll` takes 64 KiB, one byte more gets 413 and never reaches the stub whole, `/mcp` takes the larger one |
| `go` | In `daemon/` (Go version from `daemon/go.mod`): `go vet`, `go test` (the PowerShell wrapper tests run the runner image's `pwsh`; `IT_SUPPORT_TEST_REQUIRE_PWSH=1` makes a missing `pwsh` fail them instead of skipping), a Windows `vet` and `build`, then `./build.sh` builds the Windows daemon (a keyless dev build that never self-updates) and the exe, `VERSION` and `SHA256SUMS` are uploaded as the artifact `it-support-daemon-windows-amd64` (kept 14 days) |
| `windows` | On `windows-2025`. `tools/ci/windows-tests.ps1 prepare` makes a local account `itsuser` with a random, masked password (handed on as `IT_SUPPORT_TEST_USER` and `IT_SUPPORT_TEST_PASSWORD`). Then `go test -run '^TestWindows'` in `core/winfs`, `core/link` and `core/ops`: the state directory, uploads with the user's rights and the file helpers. `IT_SUPPORT_TEST_REQUIRE_WINDOWS=1` makes a missing precondition fail a test instead of skipping it, and a package that ran no `TestWindows` test or any skipped test fails the job. Last, `windows-tests.ps1 legacy`: a scheduled task running as SYSTEM makes a state directory the way 0.1.0 made it (`core/link/testdata/legacystate`); it must be accepted, as SYSTEM and as an administrator, and replaced once a file in it belongs to another account. No secret is used, and the job runs the same in a private copy of the repository |
| `viewer` | Node 20, `npm ci` at the repository root (jsdom, from `package-lock.json`), `tools/ci/viewer-tests.sh`. The DOM tests run; a failed or skipped test fails the job |
| `msi` | wixl and msitools from apt, `installer/build-msi-check.sh --direct` (MSI tables against the contract), then `installer/release_check.py` and the MSI builder tests. A skipped test fails the job |
| `spdx` | `tools/ci/check-spdx.sh`: every tracked source file (include and exclude lists at the top of the script) carries the SPDX licence header and copyright lines in its first lines; `tools/ci/test-check-spdx.sh` is the checker's self-test. `tools/ci/test-release.sh` is the self-test of the release scripts (stubbed docker, gh and curl, no network). `tools/ci/test_vuln_scan.py` is the self-test of the [dependency scan](#dependency-scan) (saved scanner output and stubbed tools, no network), and `tools/ci/vuln_scan.py exceptions` checks that its exceptions file is well formed. Then `tools/ci/release_meta.py check`: `server.json`, the version in `server/pyproject.toml`, the image label `io.modelcontextprotocol.server.name` in `server/Dockerfile` and the `CHANGELOG.md` section of that version agree |
| `image` | Builds `server/Dockerfile` (with `GIT_SHA` set to the commit), starts the image on a random loopback port, probes `GET /healthz` through `tools/ci/image-smoke.sh`, then removes the container and the image |

The `msi` job proves the MSI is well formed and carries the contract's rows. It does not install anything on Windows:
acceptance on a real Windows 10 or 11 machine stays a manual checklist.

## Release

`.github/workflows/release.yml` publishes a version: the relay image `ghcr.io/abt-nz/it-support`, a GitHub release and
the record `io.github.abt-nz/it-support` in the [MCP Registry](https://registry.modelcontextprotocol.io/) (described by
`server.json`). No Windows daemon binary is attached: each owner builds and signs it.

**Trigger.** Only the push of a final tag `vX.Y.Z`. A pre-release tag (`v1.0.0-rc1`) does not start it and there is no
manual dispatch. The workflow file is the one of the tagged commit.

**Permissions.** The workflow has `contents: read`; a job that publishes adds the one permission it needs. It uses no
stored secret and no personal access token: ghcr.io and the release take the run's own `GITHUB_TOKEN`, the registry
takes the run's GitHub OIDC token. Actions are pinned to a commit SHA; `mcp-publisher` is pinned by version and by the
sha256 of its archive (`MCP_PUBLISHER_VERSION`, `MCP_PUBLISHER_SHA256` in the workflow: change both together).

| Job | Extra permission | What it does | On a re-run |
|---|---|---|---|
| `verify` | none | `tools/ci/release_meta.py check --tag --main-ref origin/main`: the tagged commit is on `main`; the tag, `server/pyproject.toml`, `server.json` (version and image tag), the image label and `CHANGELOG.md` agree | checks again |
| `image` | `packages: write` | `tools/ci/publish-image.sh`: builds the image, smokes it (`tools/ci/image-smoke.sh`), pushes that same image as `X.Y.Z`, then as `latest` | whether `X.Y.Z` exists is read from ghcr.io by HTTP status: 200 it does, 404 it does not, anything else fails the job before a build or a push. An existing `X.Y.Z` is not rebuilt or overwritten: it is pulled, must come from the tagged commit, and is smoked. `latest` moves only when no higher version is tagged |
| `release` | `contents: write` | `tools/ci/github-release.sh`: a GitHub release whose notes are the `CHANGELOG.md` section of the version | an existing release is left as it is |
| `registry` | `id-token: write` | `tools/ci/check-public-image.sh` (the image can be pulled without credentials), `tools/ci/install-mcp-publisher.sh`, `mcp-publisher login github-oidc`, `mcp-publisher publish --skip-existing` | an identical version already in the registry is accepted |

A running release is never cancelled.

**What the owner does.**

1. In a pull request, set the version in `server/pyproject.toml` (and refresh `server/uv.lock` and its exports, see
   `tools/ci/check-lock.sh`), set `version` and the image tag in `server.json`, and add the `## [X.Y.Z]` section to
   `CHANGELOG.md`. Merge it.
2. Tag that commit of `main` and push the tag: `git tag vX.Y.Z <commit> && git push origin vX.Y.Z`.
3. After the first push of the image only: ghcr.io may create the package as private, and then `registry` fails and says
   so. Make the package public (the organisation's Packages, `it-support`, Package settings, Change visibility; the
   organisation must allow public packages), then re-run the failed jobs.

If `image` stops with HTTP 401 or 403 from ghcr.io, give the repository the Write role in the package's settings (Manage
Actions access). If the package was never pushed, push any image to it once under another tag first (that creates the
package), then re-run the failed jobs.

**How to re-run.** On the run's page, "Re-run failed jobs" (or `gh run rerun <run-id> --failed`); GitHub allows it for
30 days. A re-run uses the same commit and the same workflow file, so a fault in either needs a new version.

**Withdrawing a version.** The metadata of a version that the registry has accepted cannot be changed, and the record is
never permanently removed. The owner can set its status to `deprecated`, or to `deleted` (hidden from default listings,
can be restored): `mcp-publisher login github`, then
`mcp-publisher status --status deleted io.github.abt-nz/it-support X.Y.Z`.

## Dependency scan

`.github/workflows/dependency-scan.yml` looks for known vulnerabilities in what we depend on: every day, on every push to
`main`, on pull requests that change a dependency file, and by hand (`workflow_dispatch`). It has `permissions: contents:
read`, uses no secrets and is not a required status check.

| Job | What it scans | Red when |
|---|---|---|
| `scan-go` | `daemon/`, `./...`, GOOS=windows, standard library included (govulncheck) | a vulnerable symbol is called |
| `scan-python` | `server/requirements.lock.txt`, `server/requirements-test.lock.txt` (osv-scanner) | any hit |
| `scan-image` | the Debian packages of the relay image built from this commit (osv-scanner) | a hit with a fix in the image's Debian release |
| `scan-published-image` | the Debian packages of `ghcr.io/abt-nz/it-support:latest` (osv-scanner); not on pull requests, and skipped with a notice while the image cannot be pulled anonymously | a hit with a fix in the image's Debian release |

Everything else is listed in the log without failing. The log shows only the advisory id, the package and the version. To see
more, look the id up at https://osv.dev, or run the scanner yourself.

**Results.** The error annotation says which one it is:

- `Vulnerability found`: update the dependency, or add an exception when the advisory does not apply. For the image: rebuild
  when the base image has the fix; for the published image: release a new version.
- `Exception expired`: check again whether the advisory applies, then renew or remove the entry.
- `Could not check`: the scanner, its database or a registry did not answer after three attempts, or the output was not
  complete. This is not a clean result. Re-run the failed jobs. A step that fails before the scan (checkout, docker build)
  means the same.

Before each scan the same scanner runs on a small input that is known to be vulnerable. If it does not report it, the result is
`Could not check`.

**Exceptions.** `tools/ci/vuln-exceptions.toml`: the scan, the advisory id, the package, one line that says why the advisory
does not apply, and an expiry at most 90 days ahead. The file is public: the reason never describes a weakness of it-support.
An `osv-scanner.toml` is not read: only this file hides a hit.

**Scanners.** govulncheck and osv-scanner, pinned in `tools/ci/install-scanner.sh`: change a version and its checksum together.
govulncheck is built with the Go version pinned there, but it must analyse with the version of `daemon/go.mod`; the scan
fails when the two differ. The result holds for the Go version that CI uses.
When `scan-go` turns red on the standard library, raise the `go` line of `daemon/go.mod` to the newest patch release.

**Not covered.** npm packages (tests only; Dependabot alerts are meant for them), Python itself and pip inside the base image,
tools that CI installs.

**Schedule.** GitHub sends the notification of a failed scheduled run to the person who last changed the cron line, if that
person has notifications for Actions on. GitHub disables schedules in a public repository after 60 days without activity:
`gh workflow enable dependency-scan.yml` turns it on again. `scripts/session-snapshot.sh` prints the state of the last
scheduled run and marks a red, missing or old one with a warning sign.

## Pull requests from forks

Workflows of a pull request from a fork do not run until a maintainer approves them. In the repository settings
(Actions, General, Fork pull request workflows) require approval for all outside collaborators, and read the diff,
including anything under `.github/` and `tools/ci/`, before approving. Jobs have no secrets and a read-only token, so
an approved run cannot publish or push anything.

## Branch protection

Require these status checks on `main` (the job ids of the workflow):

- `python`
- `go`
- `viewer`
- `msi`
- `windows`
- `spdx`
- `license/cla` (CLA Assistant, below)

`image` is not in the list; add it if you want the image
build to block merging. The jobs of `Dependency scan` are left out on purpose: a newly published advisory must not block
an unrelated change. Keep the job ids as they are: renaming one silently removes it from the protection until the
rule is updated.

## CLA Assistant

CONTRIBUTING.md requires a signed CLA; the required status check `license/cla` enforces it. CLA Assistant is linked
to abt-nz/it-support with a gist copy of `CLA.md`
(https://gist.github.com/abt-hub/9f1b65e9f8218496f1917c542b12d5c3): when `CLA.md` changes, update the gist too.
On a new pull request the CLA Assistant bot asks the author to sign once; the check turns green after signing.

## What CI cannot test: the state directory and uploads

The job `windows` runs on a server image, in a process of an elevated administrator, with test folders and a test account.
It does not cover, so check on a live PC:

- the state directory of a really installed agent: its owners and rights before and after an update, and the same PC row
  in the relay afterwards;
- the event log entries, and what the service control manager does with a service that stops before it reports running;
- a self-update whose trial is rolled back because of the state directory: the restart into the previous version, and whether
  the relay already sees the PC offline when the report arrives;
- reinstalling with the MSI;
- the Desktop lookup by the service for a really signed-in user (the tests give the folder), also a redirected one
  (OneDrive, a share), and uploads while the screen is locked;
- the refusal of an upload when the session belongs to another user than the one it was opened for;
- shares opened with the user's rights, and cloud placeholder folders;
- antivirus and Controlled Folder Access during an upload.

## What CI cannot test: Windows stall detection

Apart from the job `windows`, which runs only the `TestWindows...` tests named above, CI runs on Linux. For Windows the
job `go` runs `GOOS=windows go vet` and `go build`, which compile the Windows code and its `//go:build windows` tests
(`daemon/core/winprobe/probe_windows_test.go`, `daemon/core/ops/stats_windows_test.go`) but run none of it. So these are
NOT executed anywhere in CI: the job-object accounting (`QueryInformationJobObject`), `EnumWindows` /
`EnumDesktops` in session 0, `WM_GETTEXT`, `PrintWindow`, and the helper-side capture of a real dialog. What is tested on Linux:
the detector state machine with fake sampler, probe, shot source and clock (`daemon/core/ops/stall_test.go`), the wiring to jobs,
the helper pipe and the protocol (`daemon/core/session/stall_test.go`, `daemon/helper/probe_test.go`, the contract test) and the
relay side against a fake daemon (`server/tests/test_jobs_stall.py`).

Before a release that touches stall detection, run on a Windows 10/11 box: `cd daemon && go test ./core/winprobe ./core/ops`
(the real-window tests; `TestCaptureDrawsOwnWindow` skips itself where `PrintWindow` gives no picture), then this manual checklist
with a background job (`support_exec background=true`) and an ai place, and expect a `stalled` update about a minute after the
dialog appears:

1. An installer with a UI as the user (`msiexec /i x.msi` with `run_as=user`): the stall names the dialog and its buttons, the
   picture shows it.
2. An MSI or EXE with a dialog as SYSTEM (`run_as=system`, session 0): the stall lists the window on the service's own station
   (`desktops[].station` like `Service-0x0-3e7$`) with its title and control texts, and `probe_error` empty. Expect no
   picture: `PrintWindow` in a non-interactive station returns success and paints nothing on Windows 11, so `shot_error`
   must say so.
3. A hung-window app (a process that stops pumping messages): the probe returns within its budget, the hung window shows no
   control text, no other window is lost. Run it with `run_as=system` too: the capture skips the hung window and the
   `stalled` update still arrives, with `shot_error`.
4. A WPF (or Electron) dialog: expect the title and few or no control texts; the stall is still reported.
5. The push arrives (for the `run_as=user` dialog with a non-black picture); `support_job_status` shows `stalled:true`;
   clicking the dialog through the viewer lets the job finish (`resumed` is not pushed, the status turns `stalled:false`).
6. A password edit control in the dialog: its text is never in the report.
7. A job that sleeps without any window (`Start-Sleep 300`): no stall, and `probe_error` empty.

## What CI cannot test: Windows PowerShell 5.1 and Constrained Language Mode

The wrapper around a PowerShell command (`daemon/core/ops/pswrap.go`) is run in CI only by PowerShell 7 on Linux, with
Constrained Language Mode switched on from inside the script. NOT covered: anything on Windows PowerShell 5.1, the CLIXML
it writes on `stderr`, the console code page, the decoding in `daemon/core/ops/oem_windows.go` at run time, AppLocker and
App Control. The Constrained Language Mode path on Windows PowerShell 5.1 is not verified until a live check.

Before a release that touches the wrapper or the output decoding, on a PC with the machine variable
`__PSLockdownPolicy=4`, with a non-English (for example Russian) Windows, with `run_as` `user` and `system`:

1. `$ExecutionContext.SessionState.LanguageMode` prints `ConstrainedLanguage`, and no mark is visible.
2. `Get-Item C:\nope; 'after'`: exit code 1, a readable localised `stderr`, no `CLIXML`, no `after`.
3. `exit 7`; `cmd /c exit 3`; `if ( {`; `[Console]::Beep()`; `Write-Host hi` (`hi` in `stdout`, nothing in `stderr`).
4. `Get-Service | Select -First 3` and `ipconfig`: readable non-ASCII text. The same as a background job, read while it
   runs.
5. `support_ui_find`: `uia_unavailable`, with the new daemon and with an old one.
6. Remove the variable and repeat 2 to 4: `stdout` and exit codes the same as before the change, no `CLIXML` in `stderr`.
7. Without the variable (full language mode), with `run_as` `user` and `system`, sync and as a background job:
   `Write-Warning 'careful'; Write-Error 'oops' -ErrorAction Continue; Write-Warning '<non-ASCII text>';
   Write-Host ('x' * 100000)`. Exit code 0; the `x` line is in `stdout`; `stderr` has `WARNING: careful`, the `oops`
   error and readable non-ASCII text, and no `CLIXML`, no XML tags, no `_x000D_`.

## Local equivalents

```sh
python -m pytest server/tests                                   # needs ffmpeg for the recorder tests
(cd daemon && go vet ./... && go test ./... && GOOS=windows go build ./...)
npm ci && tools/ci/viewer-tests.sh                              # needs node >= 20
installer/build-msi-check.sh                                    # docker mode when docker is present, else --direct
python -m pytest installer/release_check.py
python3 tools/ci/test_vuln_scan.py
```
