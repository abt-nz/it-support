# Continuous integration

One workflow, `.github/workflows/pr.yml` (named `CI`), on GitHub-hosted `ubuntu-24.04` runners only. It runs on pull
requests, on pushes to `main` and on manual dispatch (`workflow_dispatch`).

It uses no secrets, has `permissions: contents: read`, and pins every action to a full commit SHA (the version is in a
comment next to it). A new push to a pull request cancels the run in progress for that pull request; runs on `main`
are never cancelled. Runners are fresh virtual machines thrown away after each job, so tools are installed with apt in
the job that needs them.

## Jobs

| Job | What it checks |
|---|---|
| `python` | Python 3.12; ffmpeg, wixl, msitools and tesseract (with the `eng` and `rus` packs and the DejaVu font) from apt; `tools/ci/check-lock.sh` (`uv.lock` and the exports `server/requirements*.lock.txt` are current); `pip install --require-hashes -r server/requirements-test.lock.txt` (the exact versions of `server/uv.lock`) and `pip install --no-deps ./server`; then `tools/ci/python-tests.sh`: a preflight (imports and tools present) and `pytest server/tests`, where any skipped test fails the job except two allow-listed environment-dependent ones (the POSIX-ACL test in `vendor/test_safe_fs_bounded.py`, the root-only tests in `contract/test_contract_safety.py`). Uses `pytest-xdist` (`-n auto`) when installed |
| `go` | In `daemon/` (Go version from `daemon/go.mod`): `go vet`, `go test`, a Windows `vet` and `build`, then `./build.sh` builds the Windows daemon (a keyless dev build that never self-updates) and the exe, `VERSION` and `SHA256SUMS` are uploaded as the artifact `it-support-daemon-windows-amd64` (kept 14 days) |
| `viewer` | Node 20, `npm ci` at the repository root (jsdom, from `package-lock.json`), `tools/ci/viewer-tests.sh`. The DOM tests run; a failed or skipped test fails the job |
| `msi` | wixl and msitools from apt, `installer/build-msi-check.sh --direct` (MSI tables against the contract), then `installer/release_check.py` and the MSI builder tests. A skipped test fails the job |
| `spdx` | `tools/ci/check-spdx.sh`: every tracked source file (include and exclude lists at the top of the script) carries the SPDX licence header and copyright lines in its first lines; `tools/ci/test-check-spdx.sh` is the checker's self-test |
| `image` | Builds `server/Dockerfile` (with `GIT_SHA` set to the commit), starts the image on a random loopback port, probes `GET /healthz` through `tools/ci/image-smoke.sh`, then removes the container and the image |

The `msi` job proves the MSI is well formed and carries the contract's rows. It does not install anything on Windows:
acceptance on a real Windows 10 or 11 machine stays a manual checklist.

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
- `spdx`

Add `license/cla` (CLA Assistant, below) once it is set up. `image` is not in the list; add it if you want the image
build to block merging. Keep the job ids as they are: renaming one silently removes it from the protection until the
rule is updated.

## CLA Assistant

CONTRIBUTING.md requires a signed CLA, but only a required status check enforces it. Set it up once:

1. Install the CLA Assistant GitHub app on abt-nz/it-support.
2. Point it at the text of `CLA.md` (for example a gist containing a copy of `CLA.md`; keep the two in sync).
3. Add its status check, `license/cla`, to the required checks on `main` (the list above).

Until step 3 is done, a pull request without a signed CLA can be merged.

## What CI cannot test: Windows stall detection

CI runs on Linux only. For Windows it runs `GOOS=windows go vet` and `go build`, which compile the Windows code and its
`//go:build windows` tests (`daemon/core/winprobe/probe_windows_test.go`, `daemon/core/ops/stats_windows_test.go`) but run
none of it. So these are NOT executed anywhere in CI: the job-object accounting (`QueryInformationJobObject`), `EnumWindows` /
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
   (`desktops[].station` like `Service-0x0-3e7$`); check the picture is not black. If it is, `shot_error` must say so (the known
   risk: `PrintWindow` in a non-interactive station can give blank or partial frames for some UI toolkits).
3. A hung-window app (a process that stops pumping messages): the probe returns within its budget, the hung window shows no
   control text, no other window is lost.
4. A WPF (or Electron) dialog: expect the title and few or no control texts; the stall is still reported.
5. The push arrives with a non-black picture; `support_job_status` shows `stalled:true`; clicking the dialog through the
   viewer lets the job finish (`resumed` is not pushed, the status turns `stalled:false`).
6. A password edit control in the dialog: its text is never in the report.
7. A job that sleeps without any window (`Start-Sleep 300`): no stall, and `probe_error` empty.

## Local equivalents

```sh
python -m pytest server/tests                                   # needs ffmpeg for the recorder tests
(cd daemon && go vet ./... && go test ./... && GOOS=windows go build ./...)
npm ci && tools/ci/viewer-tests.sh                              # needs node >= 20
installer/build-msi-check.sh                                    # docker mode when docker is present, else --direct
python -m pytest installer/release_check.py
```
