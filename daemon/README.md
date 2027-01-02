# Support daemon (`it-support.exe` by default; the names come from `brand/`, see https://abt.nz/it-support/en/docs/branding/)

The Windows side of it-support, an operator-run remote-support product. An administrator installs it with an MSI
on the PCs it supports. The relay (`server/`, `PROTOCOL.md` at the repository root) is the
server side. Release tooling: `tools/` (`sign_manifest.py`, `publish.sh`).

## What the PC user can rely on

These are product rules, not options. Each one fails closed. On an installed PC two things run in the user's
session and they are separate: the consent prompt, the indicator and the Abort button are windows of the
SYSTEM helper, shown by a process of their own that it starts (see "The process of the helper's windows"; compact,
anchored near the tray, topmost); the chat with support is the tray host's own
window, which runs under the user's own token and is not topmost (see "The tray host (chat) and the helper
windows"). The rules below apply to the helper's windows. A quick-support exe keeps its own single window.

- **Consent is the default.** A session in `ask` mode, or with a missing or unknown mode, shows a
  consent dialog on the PC. Only an explicit "Allow" grants the session. No answer within the timeout,
  "Deny", Abort, a crashed dialog, or any unexpected answer refuses it. "Allow" counts only when the prompt shows
  who asks and why at that moment; a prompt that cannot show it within 2 seconds counts as Deny. The
  quick-support prompt follows the same rule. The installed service asks only a signed-in, unlocked user: while
  the screen of the Windows session is locked a start or join that would ask is refused at once, and an "Allow"
  that arrives then is refused too.
- **The PC can require consent.** With the registry policy `RequireConsent` (see "On the PC") the installed
  service admits nobody without an explicit "Allow", whatever mode the relay sends: a `no_prompt` session or join
  is asked, the logon screen is refused, and running sessions that somebody was not allowed into are ended. The one
  exception is the second place (viewer or AI) of a connected operator the user already allowed in this session.
- **An indicator is always visible.** Every session shows an always-on-top indicator, in every mode,
  `no_prompt` included. It names the operator (in the installed service "AI on behalf of <operator> is
  connected to this computer" for an AI session and "Operator <operator> is connected to this computer"
  otherwise, bold white on a dark background; a quick-support window says "AI on behalf of <operator>") and
  has an Abort button (its label follows the Windows UI language). The helper must confirm that the indicator is on screen:
  it does so only when Windows reports the operator lines and the Abort button as present and visible. Until it
  does, the service sends the relay no "session open" answer, no screen tile and no cursor, and serves
  no input, command, file or clipboard request. If the indicator cannot be shown, the session is not
  started. If the helper dies mid-session, it is restarted and must confirm the indicator again, otherwise
  the session ends. The daemon waits 10 s for that confirmation (the helper's own show timeout is 5 s)
  and 20 s in all for a respawn (process launch, pipe accept, hello, indicator).
  If the indicator cannot be kept on screen during a session for about 3 seconds, the session ends (`helper_lost`).
  A change of the displays (docking, resolution, a remote desktop reconnect, a locked screen) does not end a
  session by itself; a disconnect of the Windows session still ends a session that does not follow the console, as
  a logoff does. If the process of these windows ends by itself (a crash, Task Manager, a Windows sign-out), the
  helper ends too and is replaced like a helper that died; until the new indicator is confirmed the PC performs
  nothing new (picture, input, command, file or clipboard request). If that process hangs, or can no longer keep a
  window, the helper ends it and waits for its exit (0.3 s at most): then an open prompt counts as Deny and the
  session ends. Nothing new is performed from the moment the helper finds the fault. A hang is noticed after about
  5 s, at the latest after about 16 s; until then remote control goes on while Abort does not answer. The
  quick-support window follows the same rules for the indicator; its windows stay in its one process.
  One exception: the indicator, and with it the Abort button, is not visible on the Windows logon, lock and UAC
  screens; it stays on the user's desktop.
- **The indicator says what an AI agent is doing.** While an AI operator is connected, the installed service's
  indicator has four more rows (`PROTOCOL.md` "AI actions"): the command that is running with the agent's own note
  about it, marked as the agent's words, and the last actions with their time. The words are the PC's own; the text
  of a command, typed text, keys and clipboard text never appear. The rows are not part of the check above: a row
  that cannot be drawn stops nothing, and on a screen with no room for them they are left out. They need a relay
  that agrees the feature; the quick-support window has none. Actions done on the logon, lock and UAC screens are
  listed with their time when the window is seen again.
- **Abort ends the session at once.** The relay is told (`session_ended client_abort`). Nothing
  leaves the PC after that. A file transfer to the PC that is not complete leaves no file, and no new
  command starts.
- **Every session is journaled and recorded on the server.** The relay owns the journal and the
  video recording. If the tunnel to the relay drops, the session ends on the PC too.
- **Updates are signed.** A self-update installs only a manifest that carries a valid ed25519
  signature from a release key compiled into the binary. An unsigned update, a bad signature, or a
  build with no key compiled in is never installed. A signed manifest whose version is older than the
  running one is refused too (anti-rollback, see Build). A failed new version is rolled back.
- **Removal works normally.** Uninstalling the MSI ("Apps & features", or `msiexec /x`) removes the
  service. The program uses no other persistence, no hiding and no anti-removal. The Ctrl+Alt+Del policy that the
  service changes is restored when it stops (see "On the PC").
- **Logoff ends the session.** A logoff or disconnect of the target user's Windows session (the user who
  consented) ends the session (`user_logoff`). On a multi-user PC (RDS) other users logging on or connecting
  do not end it; on a PC with one user a console switch away from that user does, because the session gets
  its disconnect. One exception: a session opened for the Windows logon or lock screen of the console (`no_prompt`
  only) is not ended by a logoff; it goes on at the logon screen.
- **On a multi-user PC every Windows user's support session is separate.** With several users (RDS) the PC runs
  one support session per Windows session at the same time (feature `multi_session`, up to 8). Each has its own
  helper running in that user's Windows session, its own consent prompt, indicator, screen stream, recording,
  journal and background jobs. Ending or aborting one (Abort, logoff, a lock, a failed helper, support stopping
  it) never touches another, nothing of one session lands in another user's Windows session, and a second
  session cannot stop or take over the first one's helper. A second support session for a Windows session that
  already has one is refused (`busy`) before anything is shown.
- **Two separate windows, same fail-closed rules.** The SYSTEM helper's consent prompt and indicator (both in one
  process of their own, which runs as SYSTEM too) are
  compact (about 360 logical px wide, DPI aware) windows at the bottom-right corner of the work area
  of the monitor that holds the notification area (the primary monitor when there is none), fully on screen,
  always on top. The PC user can drag the indicator elsewhere inside the work area, and an AI agent can ask for
  another corner of it, but not move it from where the user dragged it; both last until the session ends or the
  helper is restarted. Both carry the blue badge of the tray icon; in Windows high contrast they use the system
  colours. Neither takes the keyboard focus when it is shown. Neither gets it when the program the person works in
  ends, with one exception, an accepted limit: when the user had that window in front right before that program,
  Windows gives the keyboard back to it. No button has the focus then either, so Space or Enter alone presses
  nothing, but the window does answer the keyboard: on the prompt Esc refuses, and Tab then Space presses Allow
  (on the indicator Tab then Space presses Abort). A click on the indicator, or a drag, leaves the
  keyboard with that program (so Esc does not cancel a drag); a click on the prompt switches to it. Both windows are
  on the taskbar and in Alt+Tab: after the user switches to one, Tab moves to its next button and Shift+Tab to the
  one before. The focused button has a thick frame inside it (in high contrast in the system's button text colour).
  The frame is there only after Tab or Shift+Tab; it follows the focus and goes when the window is left.
  **Narrator does not read these two windows of the installed agent**, because they run as SYSTEM: the prompt cannot be
  heard there (what the tray program says instead is in the next item but one). NVDA is not checked. (Windows can be set to
  activate windows by hovering; that works on these two as well.) Long names and
  purposes wrap and the window grows with them. A join prompt is at the usual corner; where the indicator stands
  there, the prompt sits directly above it, or beside it when there is no room above, without overlap. A moved
  indicator that would leave the prompt no room is shown at the usual corner while the prompt is up. The prompt has no Minimize and no
  Maximize button and is shown again if something minimizes or hides it (Win+D); [X], Esc and Alt+F4 count
  as Deny. Once the process that shows them (of the installed agent, or the quick exe) keeps 200 closed windows, a new
  consent prompt is not shown and counts as Deny. Allow (green check) and Deny (red cross) are equal in size
  and neither is the default. The
  indicator has no [X]: Abort is the only way to end the session from it, and Alt+F4 does nothing. It cannot
  be minimized or hidden for good, stays on top, and is shown again if something hides it. It reports "shown"
  only once it is visible, not minimized, entirely on screen and on top, with the
  operator lines and the Abort button. The clicks and keys meant here are those of the person at the PC (remote input:
  next item). The chat window is a different window of a different process (the user's), is NOT
  topmost, and never covers or replaces the consent or the indicator. The helper runs as SYSTEM while the tray
  host and the user's programs run at the user's integrity level, so UIPI stops them from clicking Allow or
  sending input to the helper's windows. Remote input is sent by the helper itself, which UIPI does not stop (next
  item). The tray host has no consent, indicator or session role: it
  never dials a session pipe and can allow, refuse or end nothing. It announces access (next item but one), and
  killing or crashing it changes nothing about a running session.
- **Remote input does not press anything in these windows.** Mouse and keys of a web viewer or an AI agent do nothing
  on the consent prompt and the indicator, Abort, title bar, menus and Deny included; a remote click does not bring
  them to the front, and remote keys and text have no effect while one of them is in front (a click on another window
  or Alt+Tab leaves it). The one exception is a viewer's left-button drag of the indicator by its title bar; an agent
  drags nothing. While a consent prompt is on screen the helper sends no remote input at all, pointer moves and wheel
  included, and releases what remote input holds down; commands, `support_ui_act`, screenshots, the clipboard, files
  and Ctrl+Alt+Del are not paused. What is dropped is reported (`input_refused`). The quick-support window and its
  prompt follow the same rules. The tray chat window is not covered. This needs a relay and an agent of a version that
  has it (hello feature `input_guard`; PROTOCOL.md "Remote input and the PC's own windows"); an older agent is not
  protected. It is a rule for remote input, not a barrier against other programs. Known limits:
  - In an allowed session a command can run as SYSTEM, and such a command can do anything, pressing Allow included.
  - In quick support the program runs as the user: a command run as the user, or `support_ui_act`, can press its
    buttons, Allow included.
  - The on-screen keyboard and other programs of the PC that react to remote input send input of their own, which is
    not dropped: with the indicator in front, remote clicks on the on-screen keyboard (Tab, Space) press Abort.
  - Closing through the taskbar or Alt+Tab comes from another program and cannot be told apart: it ends a
    quick-support session. The installed indicator cannot be closed that way.
  - Win+arrows sent as remote keys can still snap or resize the indicator and the quick-support window (the system
    does it); this is not undone, Win+Down restores.
  - That input is a viewer's is the relay's word: a compromised relay can drag these windows by the title bar.
- **Access is announced while a screen reader is on** (installed agent; the Windows screen reader flag, or Narrator
  running in the same Windows session). The tray program says with a Windows notification: a request (who,
  Alt+Shift+Tab to the window with its title, Tab and Space allow, Esc refuses, the seconds left, then after "The
  requester writes:" the start of the purpose); that it was refused, that time ran out or that it is closed; who is
  connected and how to end the session (Alt+Tab to the indicator, Tab and Space; not said while a request is open);
  and the end of the session. Limits: it only informs, nothing can be allowed or ended through it, and a click does
  nothing; without the tray program (Exit chosen) there is no announcement; Do Not Disturb and the Windows
  notification switch silence it; a request with less than 10 s left is not announced; a session or a prompt never
  waits for it. **That a screen reader speaks it has not yet been checked by ear**; NVDA and other Windows versions
  are not checked.
- **The chat with support is a separate channel.** The tray icon is there for every logged-on user, always, and
  the PC user can write to support at any time, with no session. What goes to the support team is shown in
  the window: the messages, the name the user typed, the PC name and the Windows login. Messages are shown
  as plain text (no links, no formatting). A support reply never starts a session and never grants anything.
- **The tray host is started only by the service, under the user's own token.** There is no Run key and no
  scheduled task: the service is the only autostart, and the program still uses no other persistence. The
  service starts one tray host per logged-on Windows session (at service start and on logon, connect and
  unlock) with that user's own (filtered, never elevated) token, ends it at logoff and at service stop, and the
  tray host exits by itself when the service's pipe closes. The menu has an Exit item: the tray host ends and the
  service does not start it again in that session until the next logon (an unexpected exit is respawned with a
  backoff). The full name and the company the user typed are written by the tray host into that user's own
  registry hive (`HKCU\Software\<Manufacturer>\<RegistryProduct>\SupportRequests`, values `FullName` and
  `Company`, both REG_SZ). It is user data in the
  user's profile and **stays there after the MSI is uninstalled**; the service itself writes nothing to any
  user hive and validates both values every time they are reported.

## Modes of the one binary

| Invocation | What runs |
|---|---|
| started by the SCM | the branded service (`ItSupport` by default; LocalSystem, auto start): relay link, enrollment, session state machine, exec/files, signed self-update |
| `--helper --pipe <name>` | the per-session helper. The service starts it in the target user's Windows session (the relay names the user; without one, the console session if active, else the first active one) (SYSTEM token with `TokenSessionId`, `winsta0\default`). It does capture, input and the clipboard, and decides on consent and the indicator |
| `--session-windows [--ui-lang <tag>] [--crash-log <file>]` | the consent dialog and the indicator of one helper, in the helper's Windows session with the helper's token. Started only by the helper; its channel is its standard input and output |
| `--tray --pipe <name> [--ui-lang <tag>]` | the resident tray host of the INSTALLED service, one per logged-on Windows session, started only by the service under the logged-on USER's own token (`WTSQueryUserToken`, filtered, `CreateProcessAsUser` with the user's environment). It owns the notification-area icon and the chat window only (not topmost) and keeps the full name and the company in its own `HKCU`; it has no consent, indicator or session role (it only announces access, `access_notice`). Never used by the quick-support exe |
| `--install-service` / `--uninstall-service` | MSI fallback: register and start, or stop and delete, the service (needs administrator rights). A service that is already running is registered but not restarted. `--install-service` only accepts an exe in a folder of its own below the 64-bit `Program Files` that no ordinary account may change (see "Place of the service program" below); the program files and the folder for uploaded programs stay |
| `--version` | prints the build stamp |

Off Windows, the default mode runs the service logic in the foreground. That is the headless dev build, which uses the
helper stub. It is configured by `IT_SUPPORT_ENROLL_URL`, `IT_SUPPORT_INSTALL_KEY`, `IT_SUPPORT_STATE_DIR` (the prefix
is the brand's `EnvPrefix`) and `--allow-insecure` (needed only for plain `ws://` to a non-loopback relay; the installed
Windows service needs it for any plain `ws://`). `IT_SUPPORT_HELPER_CMD`, honoured only in that headless build, runs
another helper program for integration tests.

## Code map

| Path | What |
|---|---|
| `main.go` | mode dispatch |
| `brand/` | every name the daemon shows or registers (service, exe, state dir, window titles, env prefix); overridable at link time |
| `core/version.go` | `core.Version`, stamped by `build.sh` |
| `core/link/` | WSS tunnel, enrollment, proof of possession, device key, §B frame codec (`PROTOCOL.md`), flow-control window |
| `core/showntext/` | the rules for text the PC user reads that is not the PC's own: the agent's note and file names (the relay has the same in `server/src/it_support/ai_actions.py`; shared vectors `server/tests/vectors/shown_text_v1.json`) |
| `core/update/` | signed manifest check, download, swap, rollback |
| `core/session/` | the session state machine (§A): consent, the PC's consent policy (`consent.go`: a latch checked at every start and join, again before activation and admission, and polled), no prompt for a locked Windows session, the indicator gate, tile and cursor relay with end-of-frame, input, screenshot and clipboard through the helper, respawn, OS session events, the log of AI actions for the indicator (`actions.go`), an AI agent's request for another corner and its limit (`place.go`), a text entered by paste (`paste.go`). The manager keeps up to `MaxSessions` (8) sessions keyed by support session id (`sessions` map, `lookupLocked`), each pinned to its own Windows session (feature `multi_session`, installed service only: a plain launcher, the quick EXE and the headless build keep one session). Admission under one lock: `busy` for a duplicate id, a second session on a plain launcher, the cap, or a Windows session that already has a support session (checked atomically where the pin is set). Windows session events go to the session(s) pinned there only. Each session has its own helper, consent, indicator, stream config, shots, jobs and `file_put` uploads (`Uploads.CancelOwner`); the helper teardown of an ended session runs on its own goroutine so a slow helper never holds up another session. The tile queue and the link's flow-control window are shared, so two streaming sessions share the 4 unacked frames. Each session's tiles carry its stream number (`session_start.stream`, 1..255) in SCREEN_TILE header byte 3: the helper writes 0, the service stamps it in `onTile`, the relay routes on it |
| `core/ipc/` | §E pipe codec and server. It accepts only the launched helper PID (`GetNamedPipeClientProcessId`; `SO_PEERCRED` on Linux) and the pipe ACL is SYSTEM-only. `ListenTray(wts, sid)` makes the tray host pipe: a random 128-bit name per launch (`<prefix>tray-<wts>-<32 hex>`), first instance with `FILE_FLAG_FIRST_PIPE_INSTANCE`, ACL `D:P(D;;GA;;;NU)(A;;GA;;;SY)(A;;0x0012019b;;;<user SID>)` (no network logons, user without `FILE_CREATE_PIPE_INSTANCE`); `AcceptSession` also checks `ProcessIdToSessionId`; a tray connection is limited to `TrayMaxFrame` (64 KiB, `ErrFrameTooLarge`) |
| `core/requests/` | the PC user ↔ support request channel (`PROTOCOL.md` "Support requests"): per-SID routing between the tray hosts and the relay, the in-memory outbox (20 per user, one `request_msg` in flight, 15 s ack timeout, a stalled head resent with the same `cmid` on the same tunnel after 30 s then every 60 s and at once after the next welcome; any `ok:false` ack is final), `request_sync` (at most one per 5 s per SID, coalesced) / `request_shown`, the in-memory full name and company per SID (validated by `ValidName` / `ValidCompany` on every use) and the untrusted-input rules for tray frames (`cmid` uuid, text rules, rates); the `access_notice` message (`wire.go`) |
| `core/winusers/` | the PC's logged-on Windows users (`PROTOCOL.md` "Target user (multi-user PCs)"): the `WinUser` list from WTS (active and disconnected sessions with a user), `Pick` (the target's Windows session by SID and/or session id), and the reporter that sends `hello.win_users` and a full `win_users` snapshot on every change (WTS events, re-read after 3 s and 15 s because the token is not ready at logon, plus a 60 s poll; forced once after every welcome). Feature `target_user`: listed only by the installed Windows service, and `multi_session` (parallel sessions, one per Windows user) with it |
| `core/winfs/` | Windows file handles for the state directory check, `--install-service` and uploads: open relative to an open folder, links and owners, rename by handle, and a check of owner and rights (it only reads; the caller names the trusted accounts) |
| `core/ops/` | exec (PowerShell `-EncodedCommand` or `cmd /d /s /c`, as SYSTEM or as the logged-on user, with a timeout that kills the process tree, 1 MiB output cap per stream) and files (list, put and get, 256 KiB CHUNKs, 100 MiB cap, temp file plus sha256 check, then rename) |
| `core/svchost/` | SCM host (recovery actions, session-change notifications), the helper launcher, the consent policy (`consent_policy*.go`: the Windows code reads the raw registry value, the portable code decides), the tray manager (`tray.go`, `tray_windows.go`: spawn under the user's token, respawn backoff, identity from WTS), the access notices for the tray hosts (`access.go`: 1 s delay, routing by Windows session, replay), the check of the exe's place for `--install-service` (`place_windows.go`), the agent wiring, `daemon.log` |
| `helper/` | the helper and the tray host (`clipboard.go` / `clipboard_windows.go` `clip_get` and `clip_set`, `paste.go` / `paste_windows.go` a text entered through the clipboard, `tray.go` runner, `chatmodel.go` chat state, `notice.go` the text of the access notifications, `screenreader_windows.go` / `screenreader_other.go` whether a screen reader is on, `profile_windows.go` the name in HKCU, `supportwin_windows.go` chat-only window, `trayicon_windows.go` icon, `ui_windows.go` the helper's consent and indicator, `winmsg.go` / `winserve.go` / `winhost.go` / `winproc_windows.go` the process of those windows: the messages, its loop, the helper's end and its start, `wincheck.go` / `wincheck_windows.go` the check that a prompt and an indicator are completely shown, `anchor.go` / `anchor_windows.go` window placement, `drag_windows.go` the move and menu loops of a window the person holds, `inputguard.go` / `ownwindows_windows.go` / `inputgate.go` / `refusals.go` remote input and these windows, `texts_actions.go` and `actionpace.go` the indicator's action rows and their redraw pace, `look.go` / `look_windows.go` their colours, wrapping, icons and the keep-visible guard); UI texts in `texts.go`, English by default, Russian for a Russian Windows UI language (`<EnvPrefix>LANG` overrides) |
| `winres/winres.json.tmpl` | the template of the exe manifest (common controls v6, which lxn/walk needs; per-monitor-v2 DPI) and the version info; build.sh fills it from the brand |

### Exec on Windows

`core/ops/exec_windows.go` calls `CreateProcess` (`run_as:system`) or `CreateProcessAsUser`
(`run_as:user`) itself, not `os/exec`:

- `run_as:user` takes the token of the target user of the support session (the user whose Windows session the helper runs in; without a target, the console session's user, else the first active one) (`WTSQueryUserToken`), that user's environment block
  (`CreateEnvironmentBlock`), the profile directory as working directory and
  `StartupInfo.Desktop = winsta0\default`. Without a desktop the child would get the service's
  window station, which does not exist in the user's session, and programs that load user32 would
  fail to start (`0xC0000142`).
- Every command is created SUSPENDED, put into its own kill job, and only then resumed. Nothing it
  starts can escape the timeout or session-end kill. If it cannot be put into the job, it is
  terminated before it runs (`exec_error`).
- Only stdin (`NUL`) and the two output pipes are inherited (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`).
  A background program the command started on purpose may keep the pipes open: the answer is sent
  2 s after the command itself exits, with the output read so far.
- A PowerShell command is wrapped (`core/ops/pswrap.go`). In Constrained Language Mode the wrapper's
  first line runs the command through `Invoke-Expression`, which stays in that mode, and ends the
  script; its first `stdout` line is a mark (0x1E, `sup-clm`, a hash of the command). Seeing the mark,
  the daemon removes it and decodes both streams from the OEM code page (`core/ops/clmout.go`). In
  every language mode it turns CLIXML on `stderr`, which Windows PowerShell 5.1 writes when the stream
  is redirected, into plain text (`core/ops/clixml.go`): warning, verbose and debug lines get their
  prefix, the `Write-Host` record (its text is on `stdout`) and progress records are dropped. Both
  steps run before output is counted, capped or paged. Without the mark nothing is decoded: `stdout`,
  and whatever on `stderr` is not CLIXML, pass byte for byte. A line that
  another program or the wrapper writes to `stderr` while the XML there is half written comes out when
  it ends in a newline, at times with a fragment of the XML around it. Text without a line end that
  arrives inside a dropped record is lost, as can be the start of a line over 16 KiB there. Limits in Constrained Language Mode: a
  program that always writes UTF-8 shows wrong non-ASCII characters, a character outside the OEM page
  becomes `?`, and `stderr` read before the mark is not decoded. Known limits in every mode: the
  position text of a `Write-Error` that the command continues past (`-ErrorAction Continue`) shows the
  wrapper's own code, and one error, warning, verbose or debug record longer than 64 KiB stays XML.
  `shell=cmd` is not wrapped. Not verified on Windows PowerShell 5.1, see `docs/ci.md`.

`clip_get` answers `too_large` for clipboard text over 1 MiB, the same limit as `clip_set`; exactly 1 MiB is taken both
ways. A clipboard that could not be opened is `clipboard_busy`, never an empty text, and `clip_set` answers `confirmed`
only when Windows took the text (`PROTOCOL.md` §A "Clipboard").

## Service ↔ helper additions to §E

§E is the service-helper pipe section of `PROTOCOL.md`. The service needs one H→S message that it does not list: `indicator_state {shown:bool,
error?}`. The helper sends `shown:true` once the indicator is up with the operator lines and Abort. It sends
`shown:false` when the window cannot be shown, and also during a session when it cannot be kept on screen, and then
performs nothing more. The service treats a missing `indicator_state` as "not shown".

The service also sends S→H `still_there`, which the helper ignores: before a command, a job, a file request or
Ctrl+Alt+Del, which it performs without the helper, it writes this to the pipe. A helper that has closed the pipe
(the write fails, or is not taken within 2 s) gets the request refused `not_active`, or Ctrl+Alt+Del dropped, also
while its end has not been read yet. A quick PC writes nothing.

The helper answers every `clip_get` and `clip_set` exactly once, with its `req`: `clip {req, text, error?}` and H→S
`clip_set_result {req, error?}` (PROTOCOL.md §E). `core/session/handlers.go` waits for that answer under the session's
clipboard lock and drops one with another `req`.

Stall detection of background jobs adds S→H `probe_windows {req, pids}` and `probe_shot {req, monitor, transfer_id}` and H→S
`probe_windows_result {req, windows, desktops, monitors, error?}` (PROTOCOL.md §A "Stall detection", §E). The helper answers
only while the indicator is up; `probe_shot` is a `screenshot` (CHUNK frames) the service keeps in memory until the relay asks
for it with `job_shot`. The window walk is `core/winprobe`; the thresholds are `ops.DefaultStallConfig`.

The AI actions (hello feature `ai_actions`, `core/session/actions.go`) add `indicator_show.ai_actions` and S→H
`indicator_actions`, the whole state of the rows, not answered. One goroutine per session sends it after each change,
so a stuck pipe holds nothing else. The helper paces the redraws (`helper/actionpace.go`, at most one in 250 ms) and
writes the row texts straight into the controls, with no walk layout.

Entering text by paste (hello feature `paste_text`, Windows builds, PROTOCOL.md "Entering text by paste") adds S→H
`paste {req, text, expires}` and H→S `paste_result {req, error?, clipboard?, asked?, reader?}`. `core/session/paste.go` holds
the session's clipboard lock until the answer, so no `clip_get` or `clip_set` lands inside, and logs fixed words only when
something went wrong or when the reader could not be told (`reader`). In the helper (`helper/paste.go`, `helper/paste_windows.go`) one job of the desktop worker reads the
clipboard, puts the text on it by delayed rendering and sends ctrl+v; the wait for the read is outside the worker, and a
second job puts the old content back. The message-only window that owns the clipboard has a thread of its own, which
never waits for the worker: Windows sends it messages from inside the worker's clipboard calls. A run that ends
mid-paste still restores before the worker stops.

The place of the indicator (hello feature `indicator_place`, PROTOCOL.md "Place of the session indicator") adds S→H
`indicator_place` and H→S `indicator_place_result`: the helper judges the request, the service (`core/session/place.go`)
adds the lock state and the clock of the limit. The place itself is state of the helper (usual, the agent's corner, the
person's), written at the end of a drag (a viewer's too) and on an accepted request. While a window is held its thread runs only window
messages, so `helper/drag_windows.go` watches the move loop (from the press on the title bar or frame) and the menu
loop: it keeps a dragged indicator inside a work area and ends a hold after 10 s, or 2 s after the indicator or a join
prompt needs the thread.

Remote input and the helper's own windows (hello feature `input_guard`, PROTOCOL.md "Remote input and the PC's own
windows") adds `viewer` on S→H `input` and H→S `input_refused` (`core/session/inputrefused.go`). The helper does it in
two layers that do not depend on each other:

- Every event it sends has a `dwExtraInfo` mark, remote or viewer (`helper/inputguard.go`, which also has the rules).
  `helper/ownwindows_windows.go` puts two hooks on the window thread (in the installed agent that of the process of
  the windows, which sends its counts to the helper): `WH_MOUSE` eats marked mouse messages and
  `WH_GETMESSAGE` turns marked key messages into `WM_NULL`, before a window is activated, before walk's shortcuts and
  any window procedure, also in the move and menu loops. A process that cannot install them shows no indicator and no
  prompt: the session is refused, a prompt counts as Deny.
- While a consent prompt is up the runner sends no remote input (`helper/inputgate.go`); a text is sent character by
  character, so the pause takes effect in the middle of it.

`helper/refusals.go` counts what both dropped and limits the reports. The quick-support window is watched, and gets the
styles that keep Windows from handing it the keyboard, at its first `ShowIndicator`; its prompt after it is first shown.

Input that Windows does not take is reported the same way, as H→S `input_failed` (hello feature `input_failed`).
`helper/inputfailed.go` collects it and limits the reports; `core/session/inputfailed.go` checks and forwards them.
After a failed event, only releases of what remote input holds down are sent from the rest of its batch.

The picture is paced (`helper/pace.go`, `core/session/stream.go`). Every S→H `stream_start` carries `paced:true`, and
after a frame with an end-of-frame tile the helper captures no next one until S→H `frame_left {seq}` names that tile's
seq (the helper's own) or a later one, or 60 s have passed; so the next frame is current and a difference to the last
one sent. It never captures faster than `fps_max`. Cursor, input, screenshots, clipboard and probes are not held. A
`stream_start` in place (fps, quality) keeps the hold, a new stream starts free. The service says `frame_left` when the
frame has left the PC (written to the connection, and the window of its stream takes a new frame), and again every
second while it has nothing queued and wants no full picture. A helper or a service without these two runs as before.
Each session has its own queue and sender. A frame whose sending has not begun within 3 s, or that finds 4096 tiles
queued, is dropped with the frames behind it, and the service asks for a full picture instead, once the path is free;
differences are dropped until it starts, and at most one full picture is wanted at a time. Without a first tile it asks
again after 3, 6, 12 and then every 15 s.

A stream that makes no frame says why with H→S `screen_error {code, step, errno}` (PROTOCOL.md §A, §E): a pair of
`link.ScreenErrorSteps` and the Windows error number of the failing call (0 = not given), no text. The helper sends it
after 3 s of unbroken failure and then every 5 s while it lasts, keeps trying at the frame rate, and sends a keyframe
as the first good frame after a report. The service adds the session id and forwards it, only from the live helper
with a confirmed indicator. `daemon.log` gets `no picture: <code>/<step> errno=N` with the monitors, the Windows
session, the input desktop and the tile counters (no user name), and `pictures: ...` with the counters when a session
ends.

The service also tells the relay when the picture is late (`core/session/picturelate.go`, hello feature
`picture_late`, in every build): `picture_late {session_id, age_ms, dropped}` while the oldest picture that has not left
the PC, dropped and not yet replaced, or not acked, is more than 5 s old, every 2 s and also while nothing is being
sent, and `age_ms: 0` after 6 s without that (PROTOCOL.md "picture_late"). It looks once a second, and a picture that
was that old when it left since the last look counts too.

`daemon.log` also says whether pictures leave the PC in time (`core/session/picturemeter.go`; numbers and the session
id only):

- `session <id>: picture late: <fields>` when `late_age` is more than 5 s, and every 5 s while it is;
  `session <id>: picture no longer late: lasted 47s, largest age 61.2s` when a look finds it 5 s or less again. A
  session that ends while late has no such line. `late_age` is the age of the oldest picture that has not left the PC,
  dropped and not yet replaced, or not acked; unlike the notice above, these lines end at the first look without it.
- `session <id>: pictures so far: <fields>` once a minute.
- The closing `pictures:` line goes on with the session's totals: `max_age` (the longest a tile frame waited in the
  service's queue; the queue only), `late` (the time it was late), `max_late_age` (the largest `late_age` while late,
  0.0s if never; the whole lateness, so it can be far above `max_age`), `max_queue`, frames in and out, and the waits,
  acks and restarts.

Fields: `age` (of the oldest tile frame in the service's queue), `late_age`, `queue` (tiles/frames/bytes), `unacked`,
`oldest_unacked`, `ack_max`, `limit` and `est_rate` are the state now. `in`, `out`, `out_rate`, `ack_wait` (waiting for
a free slot of the flow-control window), `writing` (to the socket),
`acks[...]` (frames by the time from the end of writing them to their `screen_ack`), `acked` and `cleared` (the
window was freed after 15 s without an ack) are those of `period`, the time since the last line of the same kind.
`restarts[...]` counts, since the session began, the full-picture restarts by cause. A full-picture restart, or a
session that starts, respawns or ends, forgets the frames of its stream that are in flight: their acks are in
neither `acks[...]` nor `acked`, so read those two together with `restarts[...]`. `in` counts the frames that
reached the queue, also those dropped from it later, not those the service refused (the tile counters of the
`pictures:` line have both).
The window is one per stream: `ack_wait`, `writing` and `unacked` are those of the session's own tiles (a wait
behind another session's tile being written is in neither time), and `ack_max` is the largest of the connection for the
session's stream number, which an earlier session may have used.
`limit` is how many bytes of the stream may be unacked when a new frame starts, and `est_rate` the measured rate behind
it (0: no ack in the last 2 s). `max_unacked` is the most that was unacked at once; like `ack_max` it is the largest of
the connection for the stream number. The closing line has only `max_unacked`.
A new frame of a stream starts when nothing of it is unacked, or at most `limit` bytes in fewer than 4 frames are
(`core/link/window.go`): 0.5 s of `est_rate`, at least 64 KiB and at most 256 KiB, and 64 KiB while `oldest_unacked` is
over 1 s. The estimate never reads above the line, so up to about 1 Mbit/s the limit stays 64 KiB. Large frames gain
only while the round trip plus the transfer of one frame is under about 0.5 s. The price: on a line of about 1 to
8 Mbit/s that is full, up to half a second of pictures waits on the line, so the picture is smoother and can be a little
older. When a fast line suddenly drops to 1 Mbit/s with frames of 200 kB, the picture is late once by about 3.5 s, with
two sessions about twice that, and a full picture of 1 MB asked for just then takes about 10 s.
A field is `-` when the link keeps no such numbers. 1 kB and 1 MB are 1000 and 1000000 bytes.

## The process of the helper's windows

The helper of the installed service shows no window itself. It starts the same exe once more with `--session-windows`
(`helper/winproc_windows.go`): with its own token, so as SYSTEM in the same Windows session, on `winsta0\default`,
with two anonymous pipes as standard input and output and no other handle, a fixed environment, no console, and in a
job that ends the process when the helper is gone. One process per helper, never restarted within it. The channel
is described in `PROTOCOL.md` §E.

The helper takes what that process says as a claim. It gives Allow, lets remote input through again after a prompt
and reports the indicator shown only after its own look at the window from outside, and it goes on looking. Remote
input comes back after a prompt only when the window named for it is not visible and no other window of the process
but the indicator is (a tooltip does not count), or when the process has exited. Known limit, not tried: a tool
that puts visible windows of its own into every program would keep remote input paused after a prompt, and after
about 5 s the session ends. A process that hangs or breaks the
channel is ended and waited for (0.3 s at most) before the prompt counts as Deny and the indicator as lost. Capture,
input, clipboard, paste, the consent countdown and the pipe to the service stay in the helper. The quick-support exe
has no second process.

A start that fails (an antivirus or a policy may refuse the second start although it let the helper start) has no
fallback: the helper connects, a prompt counts as Deny without being on the screen, and the indicator is reported as
not shown, so no session starts (a following session tries again for a while, as for any helper that fails). The
reason is in `daemon.log` only, in the line `helper pid ... exited`, which quotes the crash log: for example
`window process: CreateProcess: win32 error 5`. The same line holds `window process: ...` when the process ended by
itself (with its exit code) or was ended by the helper (why), and the Go runtime's trace of a crash in it, which the
process appends to the same file.

## Service ↔ tray host pipe

`--tray` hosts speak `PROTOCOL.md` "Service ↔ tray host pipe" on `\\.\pipe\<ProductName>-tray-<wts_session_id>-<32 hex random>` (framing as §E).
The suffix is fresh per launch and passed on the command line; the tray host is the user's own process, so the
pipe proves only "some process of this user in this session". Daemon-side rules:

- The pipe is created BEFORE the process starts, first instance with `FILE_FLAG_FIRST_PIPE_INSTANCE` (a clash
  fails the launch and goes to backoff). ACL: SYSTEM full, exactly the session user's SID read/write without
  `FILE_CREATE_PIPE_INSTANCE`, network logons denied. The SID is validated (`^S-1-[0-9-]{3,180}$`) before it goes
  into the SDDL. The service accepts only the launched PID whose process runs in that WTS session; the tray host
  checks `GetNamedPipeServerSessionId == 0` before it sends anything and takes its own session from
  `ProcessIdToSessionId`, not from the pipe name.
- The service resolves SID and login of the tray's user itself (`WTSQueryUserToken` + token user,
  `WTSQuerySessionInformation`); nothing a tray host or the user sends can name another account.
- Everything from the tray host is untrusted: at most 64 KiB a frame (a larger one closes the pipe and the host
  is terminated and respawned), unknown `t` and bad JSON ignored, `cmid` a uuid, text by the relay rules,
  `profile_set` (both `full_name` and `company` must be valid) at most 10 a minute and `chat_open` at most one `request_sync` per 5 s per SID, `tray_state.error`
  capped at 200 characters. `daemon.log` never holds a message text, a name or a company, only lengths and error codes.
- `tray_hello` must arrive within 10 s, from the launched PID and for its own session, else the process is
  terminated. An unexpected exit is respawned after 2, 4, .. 60 s, at most 10 times an hour per session, then
  not until the next logon/connect event (logged in `daemon.log`).
- The tray host reports its stored name in `tray_hello.full_name` and its stored company in
  `tray_hello.company`; the service keeps each in memory per SID only when `ValidName` / `ValidCompany` passes
  (1..100 characters, no control characters), and `tray_config.full_name` / `tray_config.company` are `null`
  for a missing or invalid value. An older tray host sends no `company`: it is read as none.
- The company is a REQUIRED plain free-text field next to the full name, with no prefill (nothing derives it:
  no domain, no list, no default). A user upgraded from a build without it sees the form with the name filled
  and the company empty and cannot send until it is entered. `chat_send` without a valid company is refused
  locally with `chat_ack.error = company_required` (checked after `name_required`). `profile_set` carries
  `{full_name, company}` and `profile_result` answers with both. The company is captured per message at
  `chat_send` time and travels in `request_msg.company`; a relay that does not know the field ignores it, and a
  relay that gets none from an older daemon treats it as an empty company (`PROTOCOL.md`).
- The tray host never serves a support session: the classic SYSTEM `--helper` is spawned for every session, as
  before. No frame of the tray pipe can abort, close or deny a session.
- `access_notice` (S→T only) tells the tray host of the session's Windows session that access was asked for,
  refused, timed out or closed, that an operator is connected, or that the session ended. The service
  (`core/svchost/access.go`, facts from `core/session/access.go`) sends a request 1 s after its prompt went up, if it
  is still unanswered, and everything else at once, whatever the screen reader state; it replays the running session
  and the open request to a restarted tray host, and never waits for the tray host.
- The feature `support_requests` is listed in the hello of the installed service only (`link.Config.ExtraFeatures`;
  `link.DefaultFeatures` and the quick hello never list it). `request_*` frames are routed before the session
  manager. Old relay (no `welcome.features`): the tray and the window work, the chat says it is not available.
- Off Windows and in quick mode there is no tray manager (tests inject a platform).

## The tray host (chat) and the helper windows

`helper/tray.go` runs the tray host: hello (with the stored `FullName` and `Company`), `tray_config` into the chat model, the
user's events into `chat_send` / `profile_set` / `chat_open`. A `profile_result ok` is written to
`HKCU\...\SupportRequests\FullName` and `...\Company` (a failed write is only logged locally, without the values).
The profile form (`nameForm`) has two fields, "Full name" and "Company"; Enter in either saves, both must pass
the 1..100 rule, and "Change" fills both with the stored values. An answer relayed from the support bot (support message
`kind:"bot"`) is labelled "<Name> (support)" (localised on a Russian UI); an older tray shows the name only. The chat window
(`supportwin_windows.go`) is compact, anchored to the bottom-right of the work area of the tray's monitor, NOT
topmost, hidden until opened, and [X] and Esc hide it; its tooltip is the product name. A `chat_thread` that holds
a support message with `shown:false` this tray host has not signalled yet sets the unread icon and shows ONE
balloon; a `chat_msg` signals once per reply. A message of the user's with the `cmid` of a local pending or
failed line replaces that line. The status under a message is "Waiting for connection…" only while
`tray_config.chat` is `offline`, otherwise "Sending…". The icon is re-added when Explorer restarts (walk's form
window procedure handles `TaskbarCreated` for every `NotifyIcon`; a same-integrity process receives it
normally), shows an unread variant, and its menu has "Chat with support" and "Exit".

On `access_notice` the tray host checks for a screen reader and, if one is on, shows a notification in the Windows
display language (texts: `helper/notice.go`, English and Russian). While an announced request is open, a chat
notification waits and is shown once after the outcome, if the reply is still unread. A notification that could not
be shown is reported in `tray_state.error` and so in `daemon.log`, without title, name or purpose.

The SYSTEM helper's consent dialog and indicator (`ui_windows.go`, run by the process of the helper's windows) are separate compact windows (about 360
logical px wide, DPI aware), placed by `anchor.go` / `anchor_windows.go` (pure geometry is unit tested) at the
bottom-right of the work area of the `Shell_TrayWnd` monitor, the consent prompt directly above the indicator
(beside it when there is no room above). The indicator can be moved from there (above). Their height follows their content. The exception are the action rows of the
indicator (`helper/texts_actions.go`): four one-line rows of a fixed height between the operator lines and Abort, the
note in italics, long rows shortened with `…`. `rowsFit` (`anchor.go`) leaves them out where they would not fit. No
window is excluded from screen capture, so the agent can find its own lines in a screenshot.

The quick-support window keeps its own look, size and indicator line, and its prompt and indicator follow the rules
above, with one difference: its windows run as the user. Tab and Shift+Tab move between the buttons, which have the same
frame. Narrator reads the window, before and during a session: its title, then on Tab the button (Close, Abort), by name
and as a button. The consent prompt (Allow, Deny) is not yet checked with it.
Allow has a description, not on the screen, that says who asks for access; that Narrator reads it there is not yet
checked either. NVDA is not checked. While a session runs it cannot stay minimized (it is shown again without taking the
focus) and it reports the indicator as shown only when it is visible, not minimized, on top and on a monitor, with the
operator lines and the Abort button. Before a session it can be minimized. From its first session on, a remote press
does not bring it to the front, a press by the person does, Windows does not give it the keyboard on its own, and a move
or resize of it by the person ends after 10 s (2 s when a join prompt has to be shown). Its prompt gets the same after
its first show, and cannot be dragged by a viewer.

Texts (English and Russian, chosen like the Abort label by `--ui-lang` or `<EnvPrefix>LANG`) are in
`helper/texts.go` and `helper/texts_chat.go`.

### Manual checklist (Windows, not automated)

1. Install the MSI, log on: the icon appears in the notification area with no session running. Log on as a
   second user (RDP or fast user switching): that user gets an icon of their own tray host, and Task Manager
   shows each tray host running as that user, not as SYSTEM.
2. Left-click the icon: the chat window opens in the bottom-right corner of the work area next to the tray, fully
   on screen (try the taskbar at the bottom, top, left, with 100/150/200 % scaling and a second monitor). It is
   not topmost (another window can cover it). The menu (right click) opens once and shows "Chat with support" and
   "Exit"; Exit removes the icon, and it comes back only after the next logon. Esc and [X] hide the window. The tooltip is the product name.
3. First chat open asks the full name and the company (both required; the company field is empty, not prefilled;
   after saving only the name the Send button stays disabled; "Change" edits both and the header reads
   "You: <name>, <company>"); write a message: "Sending…" then "Delivered, awaiting reply". Stop the relay:
   the next message says "Waiting for connection…" (and only then; with the relay up and a message queued behind
   another it says "Sending…"); start it: it is delivered once. A reply from an agent shows the unread icon and
   one balloon; opening the chat clears it. Restart the tray host (end it in Task Manager; the service restarts it)
   with an unread reply stored meanwhile: one balloon, the mark again. Close the request on the relay: "Closed by
   support"; an idle or PC-removed close says "Closed"; the next message opens a new one.
4. Run this step at 100 %, 150 % and 200 % display scaling. Open a support session in `ask` mode: the helper's
   consent prompt appears at the bottom-right corner, on top, as its own window, with the chat window (if open)
   below it, without taking the keyboard focus. It has no Minimize or Maximize button, shows the blue badge in
   its title bar, a large bold headline, a small grey countdown, and Allow (green check) and Deny (red cross)
   of equal size, neither the default and neither with a focus rectangle; Space and Enter typed right after it
   appears do nothing (try this on the first prompt of a freshly started helper, with another program in front).
   Click the window: Esc refuses, Tab then Space presses a button. Close and kill (Task Manager) the program in
   front while the prompt is up, and again while the indicator is up, also with every other window minimized: keys
   typed then do not reach our windows. The exception is the one you were in right before that program: Windows
   returns to it, Space or Enter alone presses nothing there, and on the prompt Esc refuses and Tab then Space
   presses Allow. Win+D, "Show desktop" and Win+M: it is back within about half a second.
   Deny, [X], Esc, Alt+F4 and waiting out the countdown each refuse. With three 80-character operator names
   (join prompt) and a 500-character purpose every word is visible and the buttons are on screen. Allow: the
   indicator (same corner, same width) has a dark background, bold white text, the badge inside the window, no
   [X], and names the operator ("... is connected to this computer"); with one ordinary name it is as small as
   before, a long name wraps and nothing is cut. Abort ends the session at once. During the session Alt+F4 does
   nothing and the indicator comes back after Win+D. Add a second and third operator: the join prompt shows
   above the indicator (or beside it) without overlapping it, and moves when the indicator grows.
   Moving the indicator: drag it to each edge and to a second monitor (also one with another scaling): it stays
   whole inside the work area and Abort is always visible; let operators join and leave: the place stays. Hold it
   for over 10 s: the hold ends by itself. While you drag it, and after a click beside Abort, the program in front
   keeps the keyboard; Esc does not cancel the drag. Both windows are on the taskbar and in Alt+Tab: switch to each by
   Alt+Tab and by its taskbar button; Tab then Space presses Abort (on the prompt, Allow). No button has a frame before
   Tab; Tab and Shift+Tab move it; it goes with a switch to another program; a mouse press on the title bar or beside
   the buttons leaves it on the focused button. Look at it in high contrast and at 200 % scaling, and hover the focused
   button. Narrator does not read these windows (they run as SYSTEM). Right-click the prompt's title bar: its system
   menu opens, closes on a click elsewhere, and its Close refuses. On a touch screen, tap the prompt beside its buttons:
   it gets the keyboard; one tap on Allow or Deny answers it.
   Win+L and unlock keep the place. Unplug the monitor it is on, then plug it back;
   change the resolution and the scaling. With the window moved, and again dropped onto the prompt's
   place, start a join: the prompt is whole and nothing overlaps. Ask for a corner from the agent before a drag
   (it moves) and after one (`person_placed`). In an AI session
   the indicator has the action rows ("No actions yet" first): run a command with a note, click and take a
   screenshot, and check the running row, the note and the past lines; they are gone when the AI place leaves. Switch high
   contrast on and off while each window is up: system colours, then ours, within about half a second. Change
   the display scaling while they are up: the icons and marks are back. Open and close sessions many times: the
   GDI object count of the `--session-windows` process (Task Manager) does not keep growing. Try to click Allow or send keys to the
   helper's windows from a user program: nothing happens (UIPI). Through the web viewer and through an agent, on the
   prompt and the indicator: clicks on Allow, Deny, Abort and the title bar, and Tab, Space, Enter, Esc and Alt+F4 with
   the window in front, do nothing, and a click does not bring the window to the front; only the viewer drags the
   indicator. During a join prompt no remote input reaches any program. The person's clicks and keys work as before.
   Known limits to look at: the on-screen keyboard clicked remotely, Win+arrows, and Close of the quick-support window
   from the taskbar. In quick mode: the window can be minimized
   while it connects, is restored without taking the focus when the operator connects, and cannot stay
   minimized during the session; its consent prompt looks as before. With Narrator on, in the window before and during
   a session and in its prompt: Tab and Shift+Tab name Close, Abort, Allow and Deny as buttons, Allow also says who
   asks (for a join too), and the frame is on the named button.
5. Kill the tray host process mid-consent and mid-session: the session is NOT affected (consent still answerable,
   the session continues, the indicator stays), and the tray host comes back after the backoff. Restart Explorer:
   the icon comes back. Stop the service: the tray hosts disappear. Log off: the tray of that session ends; log
   on: the thread history returns, but replies already handed to any tray host of that user count as shown, so their unread mark is not restored.
6. Parallel sessions (RDS or two interactive users, both active): open a session for user A and, while it runs, one
   for user B. Each user sees only their own consent prompt and indicator; each helper runs in its own Windows
   session (Task Manager: two helpers and two processes of their windows, one of each per session). Both streams are watched at once, each showing its own
   user's screen only (check the recordings too). Abort in A: only A's session ends, B's indicator, stream and
   input go on. Lock and unlock B's session: only B's helper restarts. Log A off: only A's session ends. Open for
   B again while B's session runs: the relay joins it (a second operator line in B's indicator, nothing in A's).
   Stop the service: both end.
7. At the logon screen (nobody logged on) a `no_prompt` session uses the classic helper with its indicator at
   the primary monitor's corner of the default desktop: it is not visible on the logon screen, only after the
   sign-in. After a sign-in that starts a new helper the window is at the usual corner.
8. Uninstall: the service and trays are gone; `HKCU\Software\<Manufacturer>\<RegistryProduct>\SupportRequests`
   (values `FullName` and `Company`) stay in each user's profile. There is no Run key and no scheduled task at any time
   (`reg query HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, `schtasks /query`).
9. Consent policy (needs a relay with `require_consent` off; with it on, `no_prompt` is refused before the PC sees it): open a
   `no_prompt` session without the policy. Set it
   (`reg add "HKLM\SOFTWARE\Policies\it-support\IT Support" /v RequireConsent /t REG_DWORD /d 1 /f /reg:64`): the running
   session ends within about 15 s and `daemon.log` shows the policy on with its full path. A new `no_prompt` session
   shows the consent prompt; a session at the logon screen is refused. Delete the value: the prompt still comes until
   the service is restarted; after the restart a session on the logon screen opens again.
10. Access notices, by ear with Narrator on (**not yet done**): allow, deny, let the time run out, abort, and abort while
    a join request is open; press the spoken keys on the real prompt and on the indicator, and note what is heard when
    a join prompt opens while "To end the session" is being spoken; restart the tray host during a session; switch Do
    Not Disturb on; click a notification (nothing happens); with Narrator off nothing new appears.
11. The process of the helper's windows on a real PC, under SYSTEM (CI does not cover this, **not yet done**): a
    prompt, Allow and Abort; lock and unlock; end the `--session-windows` process in Task Manager during a prompt (never
    allowed) and during a session (a new indicator comes); sign out with a session that follows the console.

## Build

```bash
SUPPORT_RELEASE=1 RELEASE_PUBKEY=<b64 32-byte ed25519 pubkey> ./daemon/build.sh   # a release build
tools/publish.sh --key <private key file> --dist-dir <the relay's dist dir>      # sign + publish
```

`build.sh` cross-builds `dist/it-support-windows-amd64.exe` (manifest embedded through a pinned
go-winres) and `dist/it-support-linux-amd64` (the stem is the brand's `ExeName`; `BRAND_FILE=<file>` rebrands, see https://abt.nz/it-support/en/docs/branding/), plus `dist/VERSION` and `dist/SHA256SUMS`. The version
stamp is `-X github.com/abt-nz/it-support/daemon/core.Version=<snap>-<YYYYMMDDHHMM UTC>-<sha>`
(`<snap>` is `YYMM01` of the build month unless `SUPPORT_SNAPSHOT` is set).

- **A release build is `SUPPORT_RELEASE=1`** (`SUPPORT_REQUIRE_RELEASE_KEY=1` is the same switch).
  It fails without `RELEASE_PUBKEY` (`RELEASE_PUBKEY_NEXT` is the second slot, for key rotation), and with a version the anti-rollback cannot order.
  Every build you publish must be a release build. `publish.sh` also refuses an exe that lacks the
  signing key's public half. A build without the switch is a dev build and only warns; one without any key warns
  loudly that self-update is disabled. The key pair comes from `it-support keys init`, the whole flow is in
  https://abt.nz/it-support/en/docs/releases/.
- **Anti-rollback.** The daemon refuses a signed manifest whose version is lower than its own
  (`core/update/version.go`). Versions are ordered by the build stamp first, then by the snapshot
  number. The trailing sha is never compared. A running `dev` build has no floor. A release build
  refuses a manifest version that it cannot order.
- **To roll back to old code, rebuild it.** The rebuild gets a newer stamp and is accepted.
  Re-publishing the old artifact, or an old snapshot's `dist/` as it is, is refused on every PC
  that already runs a newer version.

Tests: `cd daemon && go test ./... && GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go vet ./...`.

## On the PC

- The state directory is `%ProgramData%\it-support\` (the brand's `StateDirName`) (SYSTEM and Administrators only). It holds the
  DPAPI-sealed device key, the enrollment state, the update state and `daemon.log`. The log holds
  events only: no keys and no command output. It holds the name of the operator who connects, but no login, name or
  company of a PC user. The path of a requested file is not logged. The SID of an account can appear when the state
  directory check fails, and when Windows returns a malformed SID.
- **A command that could not be started** (a command or a background job) gives one line in `daemon.log`:
  `session <id>: command not started: kind=exec step=create program=powershell.exe run_as=user win_session=1 errno=5 image=ok`.
  `kind` is `exec` or `job`; `step` is what failed (`token`, `environment`, `directory`, `kill_job`, `stdin`,
  `stdout_pipe`, `stderr_pipe`, `attributes`, `create`, `assign`, `resume`); `errno` is the Windows error number (0 =
  none). `image=` is there only when process creation answered "access denied": the agent then opens the program file
  for execution, without running it. `image=ok` means the file opened, so the refusal is of the process creation;
  `image=errno=N` means the file itself could not be opened. The check uses the agent's own account, for `run_as=user`
  too. The line holds no command text, login, SID, profile path or error text.
- **State directory check.** At start the agent uses the directory only when SYSTEM or Administrators (in a manual run
  also the user running it) own it and everything in it AND no other account may change it, and nothing in it is a link
  or a file with a second name. Keys sealed by another account are not used. Otherwise, except during the trial of a
  self-update (below), it renames the directory to `<name>.untrusted-<16 hex>`, uses nothing in it and starts with an
  empty one. The install key leaves the registry at the first start that uses a directory, so an empty one made after
  that has none: the PC then needs an MSI repair (while the install key has not been rotated) or an uninstall and an
  install with a current MSI ("No install key" below). The relay lists it as a new PC. A directory that cannot be
  checked or renamed stops the start. The service writes to the Windows
  Application log: event id 1 = renamed, 2 = not started, 3 = update rolled back. A copy or `takeown` by an
  administrator that leaves that person's own account as owner counts as a foreign owner; to repair it before the agent
  starts, after checking that the files are yours: `icacls "%ProgramData%\it-support" /setowner *S-1-5-32-544 /T /C`.
  This repairs the owner only, not the rights. Uninstalling leaves renamed directories in place.
- **Place of the service program.** `--install-service` registers the exe only when its real location (links and `subst`
  drives resolved) is in a folder of its own below the 64-bit `Program Files`, at any depth. Only SYSTEM, Administrators
  and TrustedInstaller may own or change the exe, everything in its folder and subfolders, the folders up to
  `Program Files` and `Program Files` itself. The account that runs the command counts too, only when it is an
  administrator whose token is not split. Read rights of other accounts do not matter. A link or a file with a second
  name in the exe's folder is refused, and so are an exe directly in `Program Files`, `Program Files (x86)` and a path
  that is not on a local drive. A folder that an administrator makes there in the ordinary way fits. On a refusal, or when
  the rights cannot be read, nothing is changed, the exit code is 1 and the message names the file or folder, the reason
  and the account. No switch overrides it, and it is not checked when the service starts. The service is registered with
  the real path. A service that is already running gets the new path but is not restarted, so the old exe runs until the
  next start; the command then prints the registered path, says that the service was not restarted and gives the
  command that restarts it (a restart ends running support sessions). To move a service, run `--uninstall-service` with
  the old exe first. Copy the exe there, do not move it: a
  moved file keeps its owner and rights. To repair a moved exe, after checking that the file is yours, set the owner
  first and then the rights (with your path):
  `icacls "C:\Program Files\IT Support\it-support.exe" /setowner *S-1-5-32-544`, then
  `icacls "C:\Program Files\IT Support\it-support.exe" /reset`.
- **During the trial of a self-update** an untrusted directory is not renamed or changed. The agent puts the previous
  version back, writes event id 3 and tells the relay; `support_list_pcs` shows `update_report` and the journal has
  `UPDATE_ROLLED_BACK`. A directory that cannot be checked is handled the same way. A version from before this check does
  not have it; one that has it, put back, then applies the strict rule above (rename and start empty). The
  PC is **as vulnerable as before the update and counts as possibly compromised until somebody has examined it**. The report is not proven and can be missing, so also look for PCs that stay on an old `daemon_version`.
  The update is tried again: versions from before this check try every 6 to 7 hours, later ones once a day. After the examination:
  uninstall, move the directory away, install a current MSI.
- **Listing and download.** On Windows they take a local path with a drive letter only, and only of a fixed, removable,
  CD-ROM or RAM disk drive (`PROTOCOL.md` "Local paths"); a mapped network drive is refused, the user's own on a
  quick-support PC too. Links on the way are not checked.
- **Uploads.** A file for the user's Desktop (which the agent finds itself) or for a folder in the user's profile is
  written with that user's rights; elsewhere the service writes it, the folder for uploaded programs under
  `Program Files` included. A quick run writes with its own rights. A folder
  reached through a link or a volume mounted in a folder is refused (`path_redirected`), except on the way to the
  default Desktop. A share path that names this PC by `localhost`, its host name or its own addresses is refused; other
  names of this PC are not recognised.
- The MSI registry key is `HKLM\SOFTWARE\<Manufacturer>\<RegistryProduct, default DisplayName>` (`EnrollUrl`, `EnrollKey`). At the first service
  start the install key is sealed into the state directory and then removed from the registry, before enrollment; enrollment uses
  the sealed copy. A repair writes `EnrollKey` again and does not always restart the service: the running service looks for it
  about every 15 s, enrolled or not, and seals and removes it the same way. The MSI that Windows keeps in `C:\Windows\Installer` while the product is installed still holds the install
  key and local users can read it, so rotate the key when the rollout is finished.
- `Program Files\<product name> Uploads\` is made by the relay when a file is uploaded without a destination (SYSTEM and
  Administrators only). The uninstall of the MSI removes it, an upgrade keeps it.
- **Ctrl+Alt+Del policy:** at each start the service sets `SoftwareSASGeneration` under
  `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System` to 1 (3 if it was 2; 1 and 3 stay). The old value is
  recorded as `SASPolicyBefore` in the MSI registry key and restored at every orderly end of the service (stop, shutdown,
  update restart, uninstall), unless somebody else changed the policy meanwhile. An uninstall can still leave it changed:
  on a PC where an older agent already changed it, and after a crash or kill with no start before the uninstall. In the
  second case `SASPolicyBefore` stays in the product's key too: an administrator who checks and removes the policy value
  should delete it as well, or a later install may act on the old record.
- **Consent policy** (`PROTOCOL.md` "Consent required by the PC"): `HKLM\SOFTWARE\Policies\<Manufacturer>\<RegistryProduct,
  default DisplayName>`, value `RequireConsent` (REG_DWORD, 64-bit view), set by the PC's administrator or by Group
  Policy; the MSI and the relay never write it. No value or 0 is off; anything else, or a read error, is on.
  `daemon.log` has `consent policy: <path>: on|off (...)` at start and on every change. It comes on without a restart.
  To remove it: take it out of the Group Policy if it came from there, delete the value, then restart the service
  (the requirement stays on until then, and the restart ends running sessions):
  `reg delete "HKLM\SOFTWARE\Policies\it-support\IT Support" /v RequireConsent /f /reg:64`, then
  `Restart-Service ItSupport` in PowerShell (default brand names).
  What it does not protect against:
  - In an allowed session a command can run as SYSTEM, and such a command can remove the policy. Programs and scheduled
    tasks left by a command outlive the session.
  - On a PC with several users, one user's "Allow" gives SYSTEM rights over the whole PC.
  - The operator name and purpose in the prompt come from the relay. A compromised relay can show false ones (a screen
    reader also hears them from the tray program, the purpose marked as the requester's words) and ask
    again right after "Deny" or a timeout; there is no pause between prompts. Inside an allowed session it can still
    press "Allow" for a further operator with a command run as SYSTEM (remote input presses nothing on the prompt of
    an agent with `input_guard`; on an older one it can), or add the second place of an allowed operator, which shows
    no prompt.
  - Without a session the relay can still send text to the tray chat, see the PC name and the logged-on users, end
    sessions, trigger a re-enrollment at the same address and trigger an update check. Updates must still be signed.
- **The relay is identified by its TLS certificate alone** (TLS 1.2 or newer, the trusted roots of Windows, no
  pinning). The device key proves the PC to the relay; nothing else proves the relay to the PC. Plain `http` and `ws`
  need `--allow-insecure` (development and tests). A manual run and quick mode also accept them for a loopback host;
  the installed Windows service does not.
- `ws_url` comes from the relay's enrollment answer and is never derived on the PC. If an MSI
  reinstall brings a different `EnrollUrl`, the service enrolls again at the new address, with the
  same device key, and dials the `ws_url` it gets back.
- The installed service connects only with TLS and only to the host of `EnrollUrl` (the port may differ). A stored or
  answered address that breaks this is not used and the service logs `relay address refused`: a stored one is dropped
  and the PC enrolls again at once; after a refused answer it tries again after 5 minutes. So moving the relay to
  another host needs a new MSI on every PC.
- **No install key (PC offline).** A PC that is not enrolled and has no install key in the state directory or the
  registry logs `PC OFFLINE (no install key)`. Recovery: uninstall the agent, then install it with a current MSI. The
  relay lists it as a new PC; the operator removes the old entry (`support_pc_remove`). An MSI repair writes the key
  too: the running service takes it within about 15 seconds and enrolls at its next attempt, within 6 minutes.
- **`pc_exists` (PC offline).** The sealed device key may not open: DPAPI failed, or the image was
  cloned. The service then makes a new key and enrolls again. The relay refuses that with 409
  `pc_exists`, because it holds this `machine_id` with the old key. The service logs
  `PC OFFLINE (pc_exists)` once and retries once an hour. Recovery: the operator removes the PC
  (`support_pc_remove`) and rotates the install key, then the MSI is reinstalled on the PC.
