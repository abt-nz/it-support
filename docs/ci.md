# Continuous integration

Three workflows, on GitHub-hosted runners only (`ubuntu-24.04`; of `CI`, the job `windows` on `windows-2025` and the job
`msi-windows` on `windows-latest`): `.github/workflows/pr.yml` (named `CI`), described here, `.github/workflows/release.yml`
(named `Release`, [below](#release)) and
`.github/workflows/dependency-scan.yml` (named `Dependency scan`, [below](#dependency-scan)). `CI` runs on pull
requests, on pushes to `main` and on manual dispatch (`workflow_dispatch`).

`CI` uses no secrets, has `permissions: contents: read`, and pins every action to a full commit SHA (the version is in a
comment next to it). A new push to a pull request cancels the run in progress for that pull request; a run in progress
on `main` is never cancelled. Runners are fresh virtual machines thrown away after each job, so tools are installed with
apt in the job that needs them, through `tools/ci/apt-install.sh` ([below](#apt-packages-and-slow-mirrors)).

## Jobs

| Job | What it checks |
|---|---|
| `python` | Python 3.12; ffmpeg, wixl, msitools and tesseract (with the `eng` and `rus` packs and the DejaVu font) from apt (`tools/ci/apt-install.sh`); `tools/ci/check-lock.sh` (`uv.lock` and the exports `server/requirements*.lock.txt` are current); `pip install --require-hashes -r server/requirements-test.lock.txt` (the exact versions of `server/uv.lock`), `pip install --require-hashes -r server/requirements-build.lock.txt` (the build backend) and `pip install --no-deps --no-build-isolation ./server`; then `tools/ci/python-tests.sh`: a preflight (imports and tools present, the runner image's `pwsh` among them; `test_uia_run.py` runs the UI Automation script in PowerShell 7 against a fake UI Automation; the job `windows` also runs the field check part of that script against a real window) and `pytest server/tests`, where any skipped test fails the job except two allow-listed environment-dependent ones (the POSIX-ACL test in `vendor/test_safe_fs_bounded.py`, the root-only tests in `contract/test_contract_safety.py`). Uses `pytest-xdist` (`-n auto`) when installed. The job keeps the tests' temporary files in memory (`--basetemp` under `/dev/shm`), so that a slow runner disk (a guess, not an established cause) does not stall the relay under test. Then `tools/ci/check-caddy-example.py`: `deploy/Caddyfile.example` in a real Caddy (image pinned by version and digest): `caddy validate`, then requests with raw targets against a stub upstream, which must get the allowed ones unchanged and none of the refused ones, and request bodies: `/enroll` takes 64 KiB, one byte more gets 413 and never reaches the stub whole, `/mcp` takes the larger one, and a slow download with the relay's HTTP class in place of the stub, which must arrive whole; a client that reads nothing is ended. Then `tools/ci/check-compose-network.py`: `deploy/docker-compose.yml` with `deploy/.env.example` as `.env` and a Caddy in place of the relay: a request from the host must arrive from the pinned gateway, on a new installation and after `down` and `up -d`; an installation made without the pinned network and updated with `up -d` only must still answer, from an address inside `172.16.0.0/12`. A network with the project's labels and no config-hash (as an old Compose leaves it) and a container of no project attached to the old network are tried too: what `up -d` does then is printed, and after `down` and `up -d` (the container disconnected first) the request must arrive from the pinned gateway |
| `go` | In `daemon/` (Go version from `daemon/go.mod`), with Python 3.12 and `pip install --require-hashes -r server/requirements-test.lock.txt` (the relay's packages at the versions of `server/uv.lock`): `go vet` (for Linux and for Windows), `go test` of every package but `daemon/contracttest` (the PowerShell wrapper tests run the runner image's `pwsh`; `IT_SUPPORT_TEST_REQUIRE_PWSH=1` makes a missing `pwsh` fail them instead of skipping), then `go test -race` (with cgo) of the tests of the AI action rows, of the place of the indicator, of the pause of remote input, of entering text by paste, of the access notices, of a lost helper, of a replaced helper and of the process of the helper's windows: those of `core/session/actions_test.go`, `core/session/helper_lost_gap_test.go`, `core/session/helper_replace_test.go`, `core/session/place_test.go`, `helper/actionpace_test.go`, `helper/actions_runner_test.go`, `helper/place_runner_test.go`, `helper/inputgate_test.go`, `helper/refusals_test.go`, `core/session/paste_test.go`, `helper/paste_runner_test.go`, `core/session/clipboard_test.go`, `helper/clipboard_runner_test.go`, `core/session/access_test.go`, `helper/tray_notice_test.go`, `core/svchost/access_test.go` and `core/svchost/access_agent_test.go`, and of the process of the helper's windows `helper/winmsg_test.go`, `helper/winserve_test.go`, `helper/winhost_test.go` and `helper/winhost_runner_test.go` (against a fake process), their names read from the files; then in its own step `go test ./contracttest -count=1 -v`, whose end-to-end tests run the real agent against the real relay from `server/src` (`IT_SUPPORT_TEST_PYTHON` names the Python with the packages). That step does not use Go's result cache: Go does not track the relay's Python code, so a change of the relay alone could show an old green result. `IT_SUPPORT_TEST_REQUIRE_RELAY=1` makes a skip of these tests fail: no `python3`, relay packages missing, no Go toolchain, or the relay does not give the stub installer. Then a Windows `build`, then `./build.sh` builds the Windows daemon (a keyless dev build that never self-updates) and the exe, `VERSION` and `SHA256SUMS` are uploaded as the artifact `it-support-daemon-windows-amd64` (kept 14 days). After the upload, `osslsigncode` from apt (`tools/ci/apt-install.sh`) and `tools/ci/test-sign-build.sh`: `build.sh` signs with a throwaway certificate (no timestamp server); the certificate password is in no argument, environment or output of the programs it watches, the password file has mode 0600 and is removed (also when signing fails), a certificate without a password still signs, and `SHA256SUMS` matches the signed exe |
| `windows` | On `windows-2025`. `tools/ci/windows-tests.ps1 prepare` makes a local account `itsuser` with a random, masked password (handed on as `IT_SUPPORT_TEST_USER` and `IT_SUPPORT_TEST_PASSWORD`). Then `go test -run '^TestWindows'` in `core/winfs`, `core/link`, `core/ops`, `core/svchost`, `core/ipc` and `helper`: the state directory, uploads with the user's rights, the file helpers, the check of the exe's folder by `--install-service`, what the helper reports when a real screen capture call or the choice of a monitor fails, a restore of the clipboard that waits while another process holds it, `clip_get` and `clip_set` refused while another process holds the clipboard, and clipboard texts of 1 MiB, over it and without a closing NUL, that a write to the helper's pipe fails once the helper has closed its end, and the start of the process of the helper's windows with stand-in children: its arguments, environment, directory, no console and no inherited handle but its channel, a child that exits, hangs or answers wrongly before it is ready, a claimed window of another process (never shown, never Allow), and that the child is gone when the process that started it is killed. `IT_SUPPORT_TEST_REQUIRE_WINDOWS=1` makes a missing precondition fail a test instead of skipping it, and a package that ran no `TestWindows` test or any skipped test fails the job. Last, `windows-tests.ps1 legacy`: a scheduled task running as SYSTEM makes a state directory the way 0.1.0 made it (`core/link/testdata/legacystate`); it must be accepted, as SYSTEM and as an administrator, and replaced once a file in it belongs to another account. No secret is used, and the job runs the same in a private copy of the repository. Then `go test ./core/ops -run '^TestProtectedFolder'` runs the relay's script for the protected upload folder through the agent's own `Exec` in Windows PowerShell 5.1: in full mode, in Constrained Language Mode (machine variable `__PSLockdownPolicy=4`; the test checks the mode) and as SYSTEM through the task scheduler. It checks the folder and its rights, a second run, two runs at once, each refusal, the cleaning, a file uploaded with the agent's upload code, and that an ordinary local user can neither read nor write there. The zip command of `support_file_push` runs there as it stands, in full mode, in Constrained Language Mode and as SYSTEM: the rights of every unpacked entry, no links, nothing outside the new folder; a failed unpack leaves no folder, does not touch the targets of links and can be run again, and a folder that was there before stays. The commands and the judgement come from the relay's module (`server/tests/protected_folder_cli.py`). The tests change the machine, so they run only with `IT_SUPPORT_TEST_WINDOWS_FOLDER=1`; a skipped test fails the job. A second step runs `TestJobStatsOfARunningCommand`: the job-object accounting of a real running command, sampled also from fresh goroutines; a test that is skipped or did not run fails the job. A third step runs `TestActionRowsKeepTheGuard`, `TestIndicatorPlaceOnWindows`, `TestHelperWindowsLeaveTheKeyboard`, `TestRemoteInputLeavesOurWindows`, `TestFocusIsSeenAndRead`, `TestPasteOnWindows`, `TestWindowProcess`, `TestFirstShowOfHelperWindows` and `TestAbandonedWindowIsNeverShown` of `helper`. The first is a real indicator window with three operators whose action rows are updated every millisecond for 10 s, over relabels in both languages; the window's check must keep passing, the rows must be redrawn at most 4 times a second and the process must not gather GDI or USER objects. The second moves real helper windows: the corners an agent asks for and the refusals, drags with injected input (`SendInput`, or posted mouse messages where the runner takes none; the log says which), the move loop ending on `WM_CANCELMODE`, after 10 s and under `show()`, a smaller work area (restored afterwards) and the join prompt beside a moved window. The runner has one monitor at one DPI and no lock screen: a second monitor, another DPI and Win+L are not covered. The third ends a program (a child process of the test, killed or closed, with an ordinary or a topmost window) while the indicator or the consent prompt is up, also right after one of them was in front or was clicked, and wants the keyboard to go to the program before; with that one minimized, to any window but those of the test's own process. One accepted limit: when our window was the one in front right before the program that ends (also the prompt after a click, which activates it; not the indicator; the test reads the window from the foreground itself), Windows returns the keyboard to it in spite of the styles. The test logs that return as `KNOWN LIMIT`, passes too when our window never gets the keyboard and the program before has it at the end, and fails on any other end there. It also fails when our window is in front at any reading (every 2 ms, from before it is shown) before the test itself puts it there, or while the program that is to end is up, also when the scene then fails; what counts as after the end is what follows the last reading of that program in front. It minimizes the windows of other programs on the runner for that time; it also clicks, drags and types into the two windows with injected input. A control window with the old styles shows whether the runner picks such a window at all. Where Windows is known to pick it (the program before minimized; a topmost program ending after ours was in front or was clicked) a control window that is not picked fails as `PRECONDITION`; in the other cases the log only says `NOT REPRODUCED HERE`, and that case proves nothing about the styles. Without injected input the log says `NOT CHECKED` and the step warns. `DEFECT` in the log is a failure of the program, `PRECONDITION` one of the test's own scene. Real Alt+Tab, the taskbar and a screen reader are not covered. The fourth sends injected input marked as a viewer's or an agent's at the indicator, the consent prompts and the quick-support window and wants nothing to happen there: no Abort, no answer, no key, no press that brings a window to the front; only a viewer's drag by the title bar moves a window, and every case has the person's counterpart. It also covers the person's open menu and move loop, another program's window (input passes), a consent request in the middle of a flood of input over a real runner (held keys and buttons are released, nothing is sent until the prompt is gone) and the `input_refused` counts. It logs what remote Alt+Tab and Win+arrows do as `PROBE` lines. Without injected input it fails. The fifth is described under [the focused button](#the-focused-button). The sixth enters text by paste through a real runner, with the helper's windows in their own process, into child processes of the test: one with an edit box, a password box, a rich edit box and boxes of its own that read the clipboard late, never, as `CF_TEXT` or without a window; one with a low-level keyboard hook that rewrites typed text the way a program that switches the keyboard layout does; one that sets, locks and watches the clipboard; and a second one with the same boxes, into which a paste goes that is sent right behind a click that the program has not handled yet. Typing `typed-marker-42` must come out wrong (the control), pasting it must arrive exact and leave the hook without a typed character, and the user's own text must be back with the marks that keep it out of history and cloud sync. It also covers an empty clipboard, a clipboard with formatting, files or a picture (refused, untouched), a change of the clipboard before and after the read, a locked clipboard, a held Shift, the indicator in front, a consent prompt and a run that ends while the read is waited for. Without injected input it fails. The seventh runs a runner with the backend of the installed service, whose windows are in a second process (the test binary, started by the product's own code): one process shows both windows and the runner's own process none; the indicator, its rows and a move to another corner; Allow, Deny, Esc, [X] and Abort by injected input that is not marked; remote clicks, keys and drags; the keyboard; the Russian texts; the process terminated or suspended during a prompt and during a session (never `granted`); a process that cannot be started; a drag, a held [X] and a held Abort that must not count as a hang; and a suspended window thread. Without injected input it fails. The eighth shows the consent prompt of the installed service and that of quick support, the indicator with its action rows and the quick-support window. A hook on the window thread reads each window while it is shown for the first time, and it wants there the rectangle, the window styles (title bar buttons, topmost) and the background colour that the window has once it has settled, and wants it visible when the show is reported. The ninth holds the window thread while the indicator, then the quick-support window, is being made, until the call has given up: it wants the timeout error and a window that is retired without ever having been shown, and then a next one that shows. The step first makes the manifest resource of the test exe from `daemon/winres/winres.json.tmpl` (the windows of `walk` need the common controls v6 manifest) and removes it afterwards; a test of the nine that is skipped or did not run fails the job. The step prints the exit code of the test binary, because `go test` hides it once the binary has printed something. Then `server/tests/test_uia_run.py` in Windows PowerShell 5.1; a skipped test fails the job. Then `tools/ci/check-uia-field.py`: the field check of `support_type` and `support_steps` as the relay sends it, against a real WinForms window that it clicks into and types into (a text box, a password box, a multiline box, two buttons and a text box in a modal dialog that the window owns) and against a WPF window (a `RichTextBox`, a read-only one and a focusable control with text only: only the first shows that its text can be edited, the other two answer `not_a_text_field`), with the real UI Automation; no browser is covered. The same script then runs `find` and `act` of `support_ui_find` and `support_ui_act` against a WPF window: the window's controls, an invoke that returns, a focus, and an invoke that opens a modal dialog, which must answer pending; each run must end by itself with exit code 0 and one result line. It then runs both against a second WinForms window: its buttons are found as buttons under their control names and its own Close button is the only one; a topmost window of a second process over a button makes that button covered, with the process named, and it is still invoked by name; `activate` brings the window to the front from behind another process's window and from the taskbar. Last, `server/tests/test_wsl_run.py` in the same PowerShell: the source that the relay builds for `support_exec shell=wsl`, with a stand-in for `wsl.exe` (a real WSL is not run); a skipped test fails the job |
| `viewer` | Node 20, `npm ci` at the repository root (jsdom, from `package-lock.json`), `tools/ci/viewer-tests.sh`. The DOM tests run; a failed or skipped test fails the job |
| `msi` | wixl and msitools from apt (`tools/ci/apt-install.sh`), `installer/build-msi-check.sh --direct` (MSI tables against the contract), then `installer/release_check.py` and the MSI builder tests, with the Python packages and `server/` installed as in the job `python`. A skipped test fails the job |
| `msi-image` | Builds the relay image and in it, with the relay's own `MsiBuilder` (`tools/ci/windows_msis.py`), three MSIs around the exe of the job `go`: two with a growing version and a second product with an equal version |
| `msi-windows` | Installs them on `windows-latest` (`tools/ci/msi-windows.ps1`): install, upgrade, uninstall, a file in use, links, two products side by side, properties on the command line, and repairs over an exe newer than the packaged one (the modes that would replace it are refused, also with `REMOVE=ALL` next to `REINSTALL` or another feature option evaluated after `REMOVE`; the ordinary repair and mode `c` keep it, an ordinary repair brings a deleted exe back; a replacing mode on the command line stops no install, upgrade or uninstall). It checks the service, the exe, the product list and the folder for uploaded programs, which the relay's real script prepares. The relay address of these MSIs does not resolve, so the service never enrolls: after the install and after an ordinary repair the job checks that `EnrollKey` leaves the registry within 60 seconds while `EnrollUrl` stays. It also checks that the Ctrl+Alt+Del policy is back to its old value after an uninstall, also after a killed service, and that a value changed by somebody else stays. It also records the access rights of the registry key and of the package that Windows keeps. It also runs `--install-service` by hand: refused from six places, each with and without a service, which stays as it was (without one, none is made); accepted from the MSI's own folder with the previous exe of an update beside it, from a folder made by hand, through a link (the real path is registered) and for a moved exe after its owner and rights were repaired; over a running service it registers the other path, says that nothing was restarted and leaves the process, and the restart command it prints starts a new one. It prints `EnableLUA` and the owner and access list of Program Files and of the accepted folder and exe. At the end no start may have moved the state directory aside, and it is owned by Administrators or SYSTEM. The installer logs are kept as an artifact when it fails |
| `spdx` | `tools/ci/check-spdx.sh`: every tracked source file (include and exclude lists at the top of the script) carries the SPDX licence header and copyright lines in its first lines; `tools/ci/test-check-spdx.sh` is the checker's self-test. `tools/ci/test-release.sh` is the self-test of the release scripts (stubbed docker, gh and curl, no network). `tools/ci/test-apt-install.sh` is the self-test of the [apt install script](#apt-packages-and-slow-mirrors) (stubbed sudo and apt-get, no network). `tools/ci/test_vuln_scan.py` is the self-test of the [dependency scan](#dependency-scan) (saved scanner output and stubbed tools, no network), and `tools/ci/vuln_scan.py exceptions` checks that its exceptions file is well formed. Then `tools/ci/release_meta.py check`: `server.json`, the version in `server/pyproject.toml`, the image label `io.modelcontextprotocol.server.name` in `server/Dockerfile`, `APP_VERSION` in `server/src/it_support/app.py` and the `CHANGELOG.md` section of that version agree |
| `image` | Builds `server/Dockerfile` (with `GIT_SHA` set to the commit), starts the image on a random loopback port, probes `GET /healthz` through `tools/ci/image-smoke.sh`, then removes the container and the image |

What CI does not prove about the process of the helper's windows: the CI account is an elevated administrator, not
SYSTEM, and the process is started by a test binary, not by a helper that the service started. So its start under
SYSTEM, its desktop there and whether the fixed environment is enough for it are not covered, and neither is a start
that an antivirus or a policy refuses (the test makes Windows refuse a command line instead), nor lock, UAC, a
sign-out or a change of the console's user with it. These stay in the manual checklist of `daemon/README.md`.

The `msi` job proves the MSI is well formed and carries the contract's rows; `msi-windows` installs it on Windows Server.
Acceptance on a real Windows 10 or 11 machine stays a manual checklist.

## Apt packages and slow mirrors

apt changes mirrors on errors, not on slowness, so a slow mirror could use up a whole job before any test.
`tools/ci/apt-install.sh <package>...` therefore downloads in up to two attempts:

| Attempt | Sources | Limit (seconds) |
|---|---|---|
| 1 | the runner's own apt sources, unchanged | `APT_PRIMARY_LIMIT`, default 180 |
| 2 | only `http://archive.ubuntu.com/ubuntu` (the release, `-updates`, `-security`; `main` and `universe`) | `APT_FALLBACK_LIMIT`, default 480 |

The limit covers `apt-get update` and the download together. Attempt 2 runs when attempt 1 runs out of time or fails;
an index that `update` cannot fetch counts as a failure, also one of a third-party source. Packages are installed only
after a complete download, without a limit, so dpkg is never interrupted. Signatures are checked on both mirrors.

Each attempt logs one line:

```
apt-install: attempt=1 mirror=primary:azure.archive.ubuntu.com seconds=180 outcome=timed-out
```

`outcome` is `ok`, `timed-out` or `failed`. A red step that says `the package mirrors are slow` means that both
attempts ran out of time: no fault in the code, re-run the failed jobs. `the packages could not be downloaded` means
that at least one attempt failed for another reason: read the apt output above it (a wrong package name, a broken index
or signature, no network).

## Pinned build inputs

What goes into the relay image changes only by a commit, Debian packages aside.

| Input | Pinned by | Where |
|---|---|---|
| base image `python:3.12-slim` (Debian and Python) | digest of the multi-arch index | `server/Dockerfile` (`AS base`), `installer/build-msi-check.sh` (default of `IMAGE`) |
| Python packages at run time | version and hashes | `server/uv.lock`, exported to `server/requirements.lock.txt` |
| build backend (`setuptools`) | version and hashes | group `build` in `server/pyproject.toml`, exported to `server/requirements-build.lock.txt` |

The wheel of `server/` is built in the image's `build` stage without build isolation, so pip fetches nothing beyond the
two lock files; the backend stays out of the final stage.

Debian packages from apt are not pinned: the mirrors drop old versions, so a version pin breaks the build. apt checks
Debian's signatures, and the newest version carries the fixes.

**Renew the base digest** when `scan-image` is red for a package that a newer base has fixed, and as a checked step
before every release: the dependency scan does not cover Python itself.

1. `docker buildx imagetools inspect python:3.12-slim`. Take the `Digest:` at the top. Its `MediaType` must be an image
   index (`application/vnd.oci.image.index.v1+json`), with `linux/amd64` and `linux/arm64` among the platforms; the
   digest of a single platform's manifest is the wrong one.
2. If it differs, replace the old digest in `server/Dockerfile` and in `installer/build-msi-check.sh`.
3. Open a pull request.

**Renew setuptools** when `scan-python` reports it, or when a newer version is wanted: change the version in the group
`build` of `server/pyproject.toml`, run `tools/ci/check-lock.sh --write`, and open a pull request.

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
| `verify` | none | `tools/ci/release_meta.py check --tag --main-ref origin/main`: the tagged commit is on `main`; the tag, `server/pyproject.toml`, `server.json` (version and image tag), the image label, `APP_VERSION` in `server/src/it_support/app.py` and `CHANGELOG.md` agree | checks again |
| `image` | `packages: write` | `tools/ci/publish-image.sh`: builds the image, smokes it (`tools/ci/image-smoke.sh`), pushes that same image as `X.Y.Z`, then as `latest` | whether `X.Y.Z` exists is read from ghcr.io by HTTP status: 200 it does, 404 it does not, anything else fails the job before a build or a push. An existing `X.Y.Z` is not rebuilt or overwritten: it is pulled, must come from the tagged commit, and is smoked. `latest` moves only when no higher version is tagged |
| `release` | `contents: write` | `tools/ci/github-release.sh`: a GitHub release whose notes are the `CHANGELOG.md` section of the version | an existing release is left as it is |
| `registry` | `id-token: write` | `tools/ci/check-public-image.sh` (the image can be pulled without credentials), `tools/ci/install-mcp-publisher.sh`, `mcp-publisher login github-oidc`, `mcp-publisher publish --skip-existing` | an identical version already in the registry is accepted |

A running release is never cancelled.

**What the owner does.**

1. Check the base image digest and renew it if it moved ([Pinned build inputs](#pinned-build-inputs)); merge that before
   the version.
2. In a pull request, set the version in `server/pyproject.toml` (and refresh `server/uv.lock` and its exports, see
   `tools/ci/check-lock.sh`), set `version` and the image tag in `server.json`, set `APP_VERSION` in
   `server/src/it_support/app.py`, and add the `## [X.Y.Z]` section to `CHANGELOG.md`. A test that reads the
   `[Unreleased]` section of `CHANGELOG.md` is moved to the `[X.Y.Z]` section in the same pull request. Merge it.
3. Tag that commit of `main` and push the tag: `git tag vX.Y.Z <commit> && git push origin vX.Y.Z`.
4. After the first push of the image only: ghcr.io may create the package as private, and then `registry` fails and says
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
`main`, on pull requests that change a dependency file or the daemon's Go code (so that a new call into a vulnerable
function shows before the merge), and by hand (`workflow_dispatch`). It has `permissions: contents: read`, uses no
secrets and is not a required status check.

| Job | What it scans | Red when |
|---|---|---|
| `scan-go` | `daemon/`, `./...`, GOOS=windows, standard library included (govulncheck) | a vulnerable symbol is called |
| `scan-python` | `server/requirements.lock.txt`, `server/requirements-test.lock.txt`, `server/requirements-build.lock.txt` (osv-scanner) | any hit |
| `scan-image` | the Debian packages of the relay image built from this commit (osv-scanner) | a hit with a fix in the image's Debian release |
| `scan-published-image` | the Debian packages of `ghcr.io/abt-nz/it-support:latest` (osv-scanner); not on pull requests, and skipped with a notice while the image cannot be pulled anonymously | a hit with a fix in the image's Debian release |

Everything else is listed in the log without failing. The log shows only the advisory id, the package and the version. To see
more, look the id up at https://osv.dev, or run the scanner yourself.

**Results.** The error annotation says which one it is:

- `Vulnerability found`: update the dependency, or add an exception when the advisory does not apply. For the image: renew the
  base digest once a newer base image has the fix ([Pinned build inputs](#pinned-build-inputs); the apt packages that
  the Dockerfile installs are fetched anew by each build); for the published image: release a new version.
- `Exception expired`: check again whether the advisory applies, then renew or remove the entry.
- `Could not check`: the scanner, its database or a registry did not answer after three attempts, or the output was not
  complete. This is not a clean result. Re-run the failed jobs. A step that fails before the scan (checkout, docker build)
  means the same.

Before each scan the same scanner runs on a small input that is known to be vulnerable. If it does not report it, the result is
`Could not check`.

**Exceptions.** `tools/ci/vuln-exceptions.toml`: the scan, the advisory id, the package, one line that says why the advisory
does not apply, and an expiry at most 90 days ahead. The file is public: the reason never describes a weakness of it-support.
An `osv-scanner.toml` is not read: only this file hides a hit.

**Dependabot alerts.** GitHub's Dependabot alerts watch the same Python lock files (`server/uv.lock` and its exports), so
one advisory can appear as several alerts, one per file. GitHub does not read `vuln-exceptions.toml`: an exception makes
the scan green while the alert stays open, which is why the two can differ. Whoever adds an exception for a Python package
also dismisses the matching Dependabot alerts with the same reason, and names the exception's expiry date in the
dismissal comment. When the exception expires the scan turns red; a dismissed alert does not come back by itself, so the
check at expiry covers both.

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

## Paste into real browsers

`.github/workflows/paste-browsers.yml` (job `paste-browsers`, on `windows-2025`) pastes into the Edge and Chrome of the
runner image through `tools/ci/paste-browsers.sh`: every week, on pull requests that change the paste code, the script or
the workflow, and by hand (`gh workflow run paste-browsers.yml --ref <branch>`, possible once the workflow is on `main`).
It has `permissions: contents: read`, uses no secrets and is not a required status check: a new browser version must not
block an unrelated change, and a browser may fail to come up for reasons of its own. The test is `TestPasteIntoBrowsers`
(`daemon/helper/paste_browser_windows_test.go`, not run by pr.yml). `plain` and `password` are pasted 10 times each on a
pull request and 5 times otherwise.

| row | scene | expected |
|---|---|---|
| `own_never_before`, `own_never_behind` | a test box that does not read, before a browser is started and with one open behind | `not_read`, no reader asked |
| `own_nowindow` | a test box that reads without a window, no Chromium window in front | `not_read`, `asked=unknown` |
| `person` | ctrl+v by injected keys, without the product's paste | the text is in the field |
| `plain`, `password` | a text field and a password field of the page | success, the text in the field, `reader=unverified` or no `reader` |
| `dead` | a field of a page that blocks paste (it cancels ctrl+v): the browser still reads the clipboard | success, `reader=unverified`, the field stays empty |
| `hold` | the browser is suspended while ctrl+v is sent, then resumed | nothing read while suspended, then the text in the field |
| `flag_off` | the browser started with `--disable-features=NonBlockingOsClipboardReads`: it reads with a window | success without `reader`, the text in the field |

A red run says which of two things happened:

- `Paste defect`: a paste did not go as the table says. The `DEFECT`, `VERDICT` and `PROBE` lines of the log name the
  row. It is not retried. Edge and Chrome both count. The verdict leaves out `flag_off`, since a browser may stop
  honouring the switch: such a row that differs is only shown in the `VERDICT` line (a clipboard that was not put back is
  a defect in every row).
- `Scene failed, no verdict`: twice the scene did not come up (`PRECONDITION` lines: a browser is not installed or does
  not start, shows no window, does not get the keyboard). It says nothing about paste: run it again.

A run is also red when the test did not pass, was skipped or lacks a row. The summary of the run has the `PROBE` lines,
with the browser versions, and the `VERDICT` lines.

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

`image`, `msi-image` and `msi-windows` are not in the list; add them if you want them to block merging. The jobs of `Dependency scan` are left out on purpose: a newly published advisory must not block
an unrelated change. The job `paste-browsers` of `Paste into browsers` is left out on purpose too (see above). Keep the job ids as they are: renaming one silently removes it from the protection until the
rule is updated.

## CLA Assistant

CONTRIBUTING.md requires a signed CLA; the required status check `license/cla` enforces it. CLA Assistant is linked
to abt-nz/it-support with a gist copy of `CLA.md`
(https://gist.github.com/abt-hub/9f1b65e9f8218496f1917c542b12d5c3): when `CLA.md` changes, update the gist too.
On a new pull request the CLA Assistant bot asks the author to sign once; the check turns green after signing.

## What CI cannot test: the state directory, uploads and the folder of the service program

The job `windows` runs on a server image, in a process of an elevated administrator, with test folders and a test account.
It does not cover, so check on a live PC:

- the state directory of a really installed agent: its owners and rights before and after an update, and the same PC row
  in the relay afterwards;
- the event log entries, and what the service control manager does with a service that stops before it reports running;
- a self-update whose trial is rolled back because of the state directory: the restart into the previous version, and whether
  the relay already sees the PC offline when the report arrives;
- that a PC keeps its row in the relay over a reinstall with the MSI;
- the Desktop lookup by the service for a really signed-in user (the tests give the folder), also a redirected one
  (OneDrive, a share), and uploads while the screen is locked;
- the refusal of an upload when the session belongs to another user than the one it was opened for;
- shares opened with the user's rights, and cloud placeholder folders;
- antivirus and Controlled Folder Access during an upload;
- `--install-service` under UAC with a split token, run by an administrator's own account that owns the exe or its
  folder (the job runs elevated on a runner; the tests give the rule the token types), and on Windows 10 and 11.

## What CI cannot test: a missing screen image

The reporting of why there is no screen image (`screen_error`) is tested on Linux with a stub screen and a helper that
only reports, from the helper to the relay and the viewer page. In the job `windows`, the `TestWindows` tests of `helper`
force a failure in real GDI (a bitmap that is too large to make) and ask for a monitor that does not exist; they also log,
without judging it, what a plain capture gives on the runner. NOT covered: a failing `BitBlt` or a refused desktop on a
user's desktop, two real monitors, a Remote Desktop session, the lock screen and UAC prompts, and a helper that the
service started as SYSTEM. A picture that arrives but is black is not reported at all. These need a live check on a PC.

## What CI cannot test: a late picture

The hold-back of the screen capture, the window of each stream, the dropping and full pictures and the `picture_late`
report are tested on Linux with a controlled clock, on a modelled slow line around the real flow-control window; the real
connection is run through a throttled socket, and the report through the real relay. In the job `windows`, a `TestWindows`
test of `helper` holds back a real capture. NOT covered: a real line (its uplink speed, a long round trip, Wi-Fi, proxies,
the buffers of a real operating system), so CI proves that such a lag cannot build up in this way, not what caused one on
a given PC; how smooth much motion looks on a long round trip; the cost of a capture on a real GPU and desktop; the real
sign-in page and a UAC prompt; and a helper that the service started as SYSTEM. These need a live check on a PC. A line so
slow that one frame takes over 15 s to be confirmed is not bounded: every 15 s one more frame goes into the buffer of the
operating system, until that is full (`cleared` in the `picture late` lines of `daemon.log` counts it).

## What CI cannot test: Windows stall detection

Apart from the jobs `windows` (the protected upload folder, the job-object accounting, the state directory and uploads, the folder of the service program, the report of a failed screen capture) and `msi-windows` (installing the MSI), CI runs on Linux. For Windows it runs `GOOS=windows go vet` and `go build`, which compile the Windows code and its
`//go:build windows` tests (such as `daemon/core/winprobe/probe_windows_test.go`) but run
none of it. So these are NOT executed anywhere in CI: `EnumWindows` /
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

The wrapper around a PowerShell command (`daemon/core/ops/pswrap.go`) is run in CI by PowerShell 7 on Linux, with Constrained Language Mode switched on from inside the script, and on Windows PowerShell 5.1 only with the script of the protected upload folder, the unpack command of `support_file_push` and, without the wrapper, the UI Automation script against a fake UI Automation (job `windows`). Not covered: real UI Automation and a real Chromium window. NOT covered: anything else on Windows PowerShell 5.1, the CLIXML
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
9. On a freshly started Electron app `support_ui_find` with `control_type=Button` lists buttons of the page at the first call;
   restart the app, then `support_ui_act` finds one of them at the first call and acts once.
10. On a PC in use, with one program's window over another's: `support_ui_find` gives the controls below it `covered` and no
    `click`, and names the upper window; `support_ui_act` `action=activate` brings the lower one to the front, also when it is
    minimized, and `how` says in which way (Windows may refuse this to a background process, which a runner does not show).
    A control under the session indicator is `covered` with `program=it_support`.

## What CI cannot test: entering text by paste

`TestPasteOnWindows` (job `windows`) runs the real clipboard, delayed rendering and injected input, with a keyboard hook of
its own in place of a program that switches the layout. NOT covered: a real layout switcher, which may treat a paste
differently from that hook; a helper that runs as SYSTEM, as the installed service starts it (on the runner the reader and
the helper are the same user); any real target program; the Windows clipboard history and cloud sync
(only that the marks are set); the logon, lock and UAC screens, where paste is refused and where the restore of an earlier
paste may have to run.

A restore that waits is tested with another process that holds the clipboard (`TestWindowsPaste...` of `helper`). NOT
covered: the real screen lock, opening the clipboard without a window on another desktop, and a new helper after a
reconnect of the Windows session. The same holds for `support_clipboard_set` and `support_clipboard_get`: another
process that holds the clipboard stands in for the lock screen, and what they answer on a really locked PC is not proven.

The real Edge and Chrome are run by the separate check ("Paste into real browsers" above). NOT covered there either: a
helper that runs as SYSTEM; other Chromium-based programs (Electron, programs that embed Chromium); other browser versions
than those of the runner. A page that blocks paste still has the browser read the clipboard, so the paste answers success
with `reader=unverified` and nothing is in the field: that is expected, and the reason the answer never says that the text
was entered.

Before a release that touches paste, on a PC with automatic layout switching on: paste into a plain and a password field
of a browser and of a desktop program; check the answer's `clipboard`, that the old text is back, and that neither text
shows in the clipboard history (Win+V); lock the screen right after a paste into a program that reads slowly. After that
lock, unlock and look at the clipboard at once: once with a program that read before the lock and once with one that did
not.

## The focused button

`TestFocusIsSeenAndRead` (job `windows`) takes the real indicator, the service's consent prompt, the quick-support window
before and during a session and its consent prompt. Each gets the keyboard through another program; then the test injects
Tab and Shift+Tab, never Space or Enter. Before the first Tab, and after another program was in front and the window came
back, no button has the focus and the window shows no pixel of the frame colour (10, 61, 145). After Tab or Shift+Tab the
frame is inside the focused button, whole on all four sides, and nowhere else; on the prompts it moves both ways and
wraps. On the prompts a press on the title bar leaves the focus and the frame on the button. The window keeps its size. A UI Automation client in a process of its own (`tools/ci/focus-uia.ps1`) must read
the focused button with its name, as a button that can have the focus and has it, and on Allow alone a description with
the headline of the prompt; the test then removes that annotation and logs whether the description goes with it
(`REPRODUCED`) or not (`NOT REPRODUCED HERE`). A viewer's or an agent's Shift+Tab on a prompt moves nothing. No scene is
skipped: one that cannot be set fails as `PRECONDITION`, and so does a client that gives no answer in 20 s. The pictures
of the windows are the artifact `it-support-focus-shots`, uploaded also when the job fails and kept 14 days.

It guards against regressions. NOT covered: what a screen reader says, as nobody listens on the runner; windows of a
process that runs as SYSTEM, as the installed service's indicator and prompt do (on the runner they belong to the same
user as the client, so that the client reads a description there does not mean that Narrator can); high contrast, where
the frame has a system colour; other screen scalings than the runner's.

## Local equivalents

```sh
python -m pytest server/tests                                   # needs ffmpeg for the recorder tests
(cd daemon && go vet ./... && go test ./... && GOOS=windows go build ./...)
npm ci && tools/ci/viewer-tests.sh                              # needs node >= 20
installer/build-msi-check.sh                                    # docker mode when docker is present, else --direct
python -m pytest installer/release_check.py
python3 tools/ci/test_vuln_scan.py
```

The end-to-end tests of `daemon/contracttest` start the relay from `server/src` with `python3`, or with the Python that
`IT_SUPPORT_TEST_PYTHON` names. Without `IT_SUPPORT_TEST_REQUIRE_RELAY=1` they skip when `python3`, the relay's
packages or the Go toolchain are missing, or the relay does not give the stub installer; with it, each of these fails.
