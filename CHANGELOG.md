# Changelog

Changes that users of it-support can see. Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

- **A window the helper has given up on is not shown.** A session indicator or quick-support window that the helper has
  given up waiting for is no longer shown for a moment. This needs an agent or quick-support program built from a
  version that includes this support.
- **The helper's windows appear ready.** The consent prompt, the session indicator and the quick-support window are
  first shown with their colour, place and size; the prompt is no longer seen for a moment as a bare title bar. Texts
  and buttons may follow a moment later. This needs an agent or quick-support program built from a version that
  includes this support.
- **The windows of the installed agent are shown by a process of their own.** The helper starts one more process of
  the same program in each supported Windows session for the consent prompt and the session indicator. They look and
  work as before, that process runs as SYSTEM too, and Narrator still does not read them. If it ends by itself, the
  helper is replaced as one that died and the session goes on once the new indicator is confirmed. If it hangs, an
  open prompt counts as refused and the session ends, after about 5 s, at the latest about 16 s. If it cannot be
  started, no session starts and a prompt counts as refused; `daemon.log` says why. A command or file request that
  arrives when the helper is already gone is refused (`not_active`). Quick support keeps its one process. This needs
  an agent built from a version that includes this support.
- **Nothing is shown on the helper of a session that has ended.** An operator who leaves at the moment the session ends
  no longer updates the PC's indicator. This needs an agent or quick-support program built from a version that includes
  this support.
- **The journal tells how an abandoned join ended.** When the relay itself gives up on an operator's join of a running
  session, it now writes `PARTICIPANT_LEAVE by=relay` with `reason=timeout` (no answer from the PC), `join_failed` (a
  failure inside the relay) or `cancelled` (the join was cancelled). The relay's record of a cancelled join also says
  `cancelled`, no longer `join_failed`.
- **A lost indicator ends the session before a waiting join is answered.** Once the helper reports that the indicator is
  gone, the session ends first, and the refused join no longer updates the PC's indicator. This needs an agent or
  quick-support program built from a version that includes this support.
- **An agent learns of a job's end without polling, also when it subscribes late.** `resources/subscribe` to a job that
  has already ended, or is stalled at a window, sends that MCP session the update at once, instead of leaving it to
  wait. `support_job_status` takes `tail: false` to leave the output tail out of a repeated check; no output is then
  read from the PC.
- **A replaced helper leaves nothing behind and gets the newest settings and names.** This is about a helper restart and
  a move to another Windows session. A helper that failed to start is closed before the next one is launched. Screen
  settings sent meanwhile are the ones used. The indicator does not keep the name of an operator who left, or whose
  join was refused. A retry of a move no longer ends the session when another user has signed in under the same Windows
  session id. This needs an agent or quick-support program built from a version that includes this support.
- **An agent can ask the PC user for access without waiting in one call.** `support_session_open` takes `wait_s`
  (0..50): with no outcome by then it answers `state: pending`, and `support_session_status` (now with `wait_s` too)
  reads the outcome; the first such answer after Allow carries the viewer link. `support_session_close` withdraws a
  waiting request. An allowed place whose opener makes no call on the session within 120 s leaves. Without `wait_s`
  the call blocks as before. Changed behaviour: `support_session_status` of a place that waits, or was never admitted,
  is short (state and reason, not the session), and closing a join that was never admitted names no other operator and
  no recording; a repeated open while the request waits answers `pending` instead of `busy`; for 10 s after a refused,
  unanswered or withdrawn request the same caller gets `rate_limited` on that PC, with a blocking open too; a request
  that a withdrawal or the end of the session cut says `withdrawn` or `session_ended` where it said `pc_offline`;
  access is checked once more when the PC user presses Allow, for every open and join.
- **A session goes on only while a running helper has confirmed its indicator**, also right after a helper restart or
  a move to another Windows session. This needs an agent or quick-support program built from a version that includes
  this support.
- **An agent can keep its place while it waits for a person.** With the new tool `support_session_hold` (`minutes`)
  the caller's place does not leave as idle until the time in `held_until`, also without a call. The relay setting
  `hold_max_s` is the longest hold (1800 s by default, 0 = the tool is not offered). A hold can be extended, is journaled
  as `PLACE_HOLD` and is shown as `held_until` in `you_idle` of `support_session_status`. Abort on the PC, the longest
  session and the end of access still end the session.
- **The tool texts say how to bring several files and what a look shows.** In a new session the same file can be pushed
  again while the relay keeps it (an upload: 23 h). Several files for SYSTEM go as one zip, unpacked in the protected
  folder by one command (Windows 10 1803 / Server 2019 or later; names inside the zip are to be ASCII), and a failed
  unpack removes the folder it made. A program run as SYSTEM has no window on the user's desktop: a program with a
  window runs with `run_as=user`. A `look` without `region` takes the whole monitor.
- **Access requests are announced to a person who uses a screen reader.** While a screen reader is on (the Windows
  screen reader flag, or Narrator in the same Windows session), the tray program of the installed agent says with a
  Windows notification who asks for access, how to answer (Alt+Shift+Tab to the prompt, Tab and Space allow, Esc
  refuses), the seconds left and the start of the purpose; then that the request was refused, timed out or closed,
  who is connected and how to end the session, and that it ended. The announcement only informs: nothing can be
  allowed or ended through it. There is none without the tray program, under Do Not Disturb or with notifications
  off, or for a request with less than 10 seconds left, and a chat notification waits while an announced request is
  open. It is not yet checked by ear, and NVDA is not checked. This needs an agent built from a version that includes
  this support; quick support is unchanged.
- **The PC's log says when a command could not be started.** `daemon.log` now gets one line for a command or
  background job that Windows did not start: the step that failed, the program (`powershell.exe` or `cmd.exe`),
  `run_as`, the Windows session and the Windows error number, and on "access denied" whether the program file could be
  opened. It holds no command text and no account. What the operator gets back is unchanged. This needs an agent or
  quick-support program built from a version that includes this support.
- **The focused button of the PC's windows is marked.** On the session indicator, the consent prompt and the
  quick-support windows, Tab, and now also Shift+Tab, draws a thick frame inside the button that has the focus (in high
  contrast in the system's button text colour). There is no frame before that, and it goes when the window is left;
  the windows keep their size. Allow in the consent prompts has a description, not on the screen, that says who asks
  for access. Narrator reads the quick-support window, before and during a session: its title, and its button on Tab; the
  quick-support prompt, with that description, is not yet checked. Narrator does not read the two windows of the
  installed agent, because they run as SYSTEM (a request is announced by the tray program instead, see the first item).
  NVDA is not checked. This needs an agent or quick-support program built from a version that includes this
  support.
- **Setting the PC's clipboard answers ok only when Windows took the text.** `support_clipboard_set` used to answer ok
  as soon as the request had reached the PC, also when the clipboard then could not be written. Success now has
  `confirmed=true`, and a refusal is an error: `clipboard_busy` (the screen is locked or another program holds the
  clipboard; the old content is still there) or `clipboard_failed` (the old text may be gone). `support_clipboard_get`
  gives the same errors instead of an empty text. With an older program on the PC the answer stays ok, with
  `confirmed=false` and a `note`: check with `support_clipboard_get`. A text of exactly 1 MiB can be set, and a longer
  one on the PC is `too_large`. On the operator page input and End go on while the clipboard is awaited, and each refusal
  of sending and of fetching is shown. A paste that still waits for the clipboard when the session ends answers
  `no_session` (nothing was entered), not `busy`. The confirmation needs a relay and an agent from a version with this
  support; with an older relay the field is missing and a refusal is a plain tool error.
- **The user's clipboard comes back after a screen lock.** When the clipboard could not be opened after a paste (the
  screen was locked right after it, for example), the PC gave up after about three seconds and the user's old text was
  lost. It now goes on trying until it works, at most 30 minutes and not after the session's helper ends, unless
  somebody else changes the clipboard. The answer says so with `clipboard_retry=pending`; `support_clipboard_get` and
  the next paste try the restore first; `support_clipboard_set` replaces the text for good once the clipboard can be opened (not while the screen is locked;
  only `confirmed=true` proves it, otherwise check with `support_clipboard_get`). Needs a relay and an agent
  from a version with this support; with an older relay the field is missing.
- **Paste works in Edge, Chrome and other Chromium-based windows.** These programs read the clipboard without a window,
  so the PC cannot tell who read the text, and until now answered `not_read`. It now hands the text over while such a
  window is in front or has the focus, and the answer of `support_type` and of a `type` step has `reader=unverified`:
  the text was handed over, not confirmed in the field. A page can read it and drop it, for example one that blocks
  paste, so the field may be empty or hold the user's previous clipboard text: use `check=true` or look at the screen.
  `reader_note` says the same and is left out when the check answers `value=yes`. After such a read the text stays on
  the clipboard about 1.5 s before the old content is put back. This needs a relay and an agent built from a version
  that includes this support. Update the relay before the program on the PCs: an older relay drops the field and answers
  plain success. An older program on the PC still answers `not_read` there: use `method=keys`.
- **Access that ends while the relay is still working on a call now refuses the call.** When a gateway agent's access
  ends, or its pool is suspended or closed, while the journal is being read, `support_journal_read` and
  `support_journal_export` now fail instead of returning it; a refused export leaves no file and keeps an earlier export
  of the same name. `support_quick_link` and `support_installer_link` check again before they issue a link, and
  `support_installer_link` before it rotates the install key (a rotation already made stays). `support_request_read` no
  longer waits for the PC before it answers: the PC learns "read by support" right afterwards.
- **A failed database write no longer ends a PC's heartbeat in silence.** The relay now writes "last seen" for all
  connected PCs together, apart from the heartbeat, and logs a warning when that write fails.
- **An agent can enter text by paste.** `support_type` and the `type` step of `support_steps` take `method`: `keys` (the
  default, as before) or `paste`, which enters the text with ctrl+v through the PC's clipboard, so that a program that
  switches the keyboard layout does not rewrite it. It works in password fields too. An empty clipboard or plain text is
  put back afterwards, and `clipboard` in the answer says whether that worked. A clipboard with a picture, files or
  formatted text, or a very large text, is left alone: nothing is entered (`clipboard_not_text`). The text is marked to
  stay out of the clipboard history and cloud sync, but other clipboard programs may see it. Paste takes no line breaks
  or control characters (tab included), does not work on the logon, lock and UAC screens, and works only where ctrl+v
  pastes. The journal holds the length and the method, never the text. This needs an agent on the PC built from a version that includes this support; an older one answers
  `pc_too_old` and nothing is entered.
- **A call that waits is refused when its pool was suspended or closed meanwhile.** Until now a waiting call of a gateway
  agent (`wait_s` of `support_list_pcs`, `support_requests_list`, `support_request_read` and `support_job_status`) still
  returned current data after the wait. It now fails with `pool_suspended` or `pool_closed`, as a new call does, and marks
  no message as read. The same check covers the other calls that wait on the relay: the journal, file links and the
  screen. The wait is not cut short, and a pool resumed before the wait ends gets its answer.
- **Input that Windows does not take is no longer lost in silence.** When Windows refuses a key, a click or a character
  of a remote session, the PC stops the rest of that text or click, still releases what it holds down, and says so:
  `support_session_status` has the new `input_failed` (what kind of input, from the viewer or an agent, how many presses
  or characters are missing, the Windows error number), the journal gets `INPUT_FAILED` lines, and `support_steps` stops
  before its next step with `input_failed`. `support_type`, `support_click`, `support_keys` and `support_scroll` still
  answer ok when the input was sent, because the report comes afterwards. Nothing is typed again by itself. Input that
  Windows blocks without an error, such as for a window with higher rights, is still not noticed. This needs a relay and
  an agent built from a version that includes this support.
- **A call no longer loses its place to the idle limit at the last moment.** When several places of a session were idle
  at once, a call that started while the first one was leaving could not keep the next one: it left all the same, and if
  it was the last one, the session ended under the running call. Now each place is checked again right before it leaves.
- **Remote input no longer presses anything on the consent prompt or the session indicator.** Clicks, the wheel, keys and
  text that come through a remote session (the web viewer or an AI agent) do nothing in these windows of the program on
  the PC, Abort included, and a remote click does not bring them to the front: only the person at the PC presses there.
  The one exception: an operator can still drag the indicator by its title bar in the web viewer; an AI agent cannot
  drag it. While a consent prompt is on screen the PC takes no remote input at all. During a join prompt the agent's
  input tools answer `prompt_open` and the viewer says that the PC user is being asked. `support_session_status` has the
  new `input_refused`, and the journal gets `INPUT_REFUSED` lines. The quick-support window and its prompt follow the
  same rules; because of this, from its first session on Windows no longer gives that window the keyboard on its own,
  and a drag or resize of it by the person ends by itself after 10 seconds (sooner when a join prompt waits). This is
  not protection from a compromised relay, which in an allowed session can run a command as SYSTEM. Known limits:
  remote keys Win+arrows can still snap or resize the indicator and the quick-support window; keys of the PC's
  on-screen keyboard, clicked remotely, are not dropped and can press Abort; closing the quick-support window from the
  taskbar or Alt+Tab ends the session; in quick support a command run as the user or `support_ui_act` can press the
  buttons; that a drag comes from the viewer is the relay's word. This needs a relay and an agent built from a version
  that includes this support; with an older agent remote clicks and keys act on these windows as before (the agent's
  input tools answer `prompt_open` during a join prompt with it too).
- **A click can be tied to a window.** `support_click` and the `click` step of `support_steps` take an optional `window`,
  a part of the window's title. The PC looks which window is at the point, and the click is sent only when it is that one,
  or a dialog or menu of it. Otherwise nothing is clicked: `window_not_there` names the program that is there,
  `window_unknown` means that it cannot be told, for example on the lock screen. A `wait` step with `window` waits until
  that window is in front, up to 20 seconds. Each check takes about one to two seconds. Without `window` nothing changes.
  It needs no new agent on the PC.
- **An agent can see the idle limit and why its place is gone.** `support_session_open` and `support_session_status` now
  answer `idle_limit_s`, the seconds without a call after which a place leaves. `support_session_status` also has
  `you_idle` (for each of your places the seconds since its last activity, `held_by_job` when a running background
  job keeps it, and `held_by_call` when a tool call under way keeps it) and `ended_at`. The errors `session_ended` and
  `not_a_participant` say when and why the session ended or your place left, and name the limit when the reason was
  `idle`, also while the session goes on for others. `manual_session` says it too when your AI place has left.
- **A long call no longer runs out the idle limit.** While a tool call runs, its place does not count as idle, and the
  clock starts again when the call ends. `support_session_status` and `support_session_link` change nothing, as before.
- **A PC that goes offline during a call is always reported as `pc_offline`.** The error reads
  `pc_offline: the PC went offline`; before, many tools answered `PC went offline` without a code.
- **`support_exec` refuses fewer commands as `nested_powershell`.** Only a nested `powershell -Command` (or `pwsh`)
  whose own argument is a double-quoted string with a `$` in it is refused. A `$` in a later statement, a bare argument
  such as `-Command Write-Output "$x"` and an expression in parentheses are allowed.
- **`support_type` warns that a keyboard layout switcher on the PC can change typed text.** The tool description and the
  `value_differs` message say so; use `check=true` when the text matters. Typing itself is not changed.
- **Ending a program no longer hands the keyboard to the session indicator or the consent prompt, with one
  exception.** When the program in front closed, Windows could hand the keyboard to one of these two windows of the
  installed agent: what you typed was lost, and Esc on the prompt meant Deny. Now Windows passes over them. The
  exception: when you had that window in front right before the program that ends, Windows still gives the keyboard
  back to it. On the prompt Esc then refuses, and Tab then Space presses Allow; Space or Enter alone presses nothing.
  A click or a drag on the indicator leaves the keyboard with your program, so Esc no longer cancels a drag; one
  click on Abort, Allow or Deny works as before. Both windows stay on the taskbar and in Alt+Tab; Tab then moves to
  the buttons. This needs an agent built from a version that includes this support. For the quick-support window see the
  entry on remote input above.
- **`support_ui_find` answers in a shorter form.** With `window`, the controls no longer come as the list `elements` but as
  `rows`: one numbered line for each control in one untrusted block, with `count` beside it. A line has the type, the name,
  `id=`, `can=` (the actions of `support_ui_act`), the states, `box=` and `click=`; every text from the PC in it is a JSON
  string, so it cannot look like another line or field. The monitor is said once when it is the same for all controls, and
  the class name is left out. The number of a line is not the `index` of `support_ui_act`. The list of windows,
  `support_ui_act` and all errors keep their form. The new form comes with the relay, not with the agent.
- **`support_ui_find` counts hidden controls and no longer lists them.** Controls that are scrolled away or otherwise not
  shown are counted in `hidden`. `hidden=true`, a `name` or an `automation_id` lists them, and so does a minimized window.
- **Checked typing no longer types into a control that shows no sign that its text can be edited.** With `check`,
  `support_type` and `support_steps` took any message, card, grid cell or document with the focus at the clicked point as a
  field, and a program could pass the keys on to another box. Now the answer is `not_a_text_field` and nothing is typed;
  click the text field itself. Refused by mistake: a web grid cell that opens its input only on the first key, and any editor
  that reports neither a value nor editable text; type there with `check=false` and look at the screen. When the focus
  leaves the field while the text is typed (`why=changed`), the answer now has a `note`: a part of the text may be elsewhere.
- **An AI agent is told when another program's window lies over the control it wants to click.** `support_ui_find` and
  `support_ui_act` now say when another program's window covers the click point of a control: `covered` is true, there is no `click`, and
  `covered_by` and `cover_note` name the covering window and say what to do. `window.foreground` says whether the window is
  in front. When it cannot be told, `covered` is left out (in a row of
  `support_ui_find`: `covered`, or `cover=?` when it is not known); a dialog or menu of the same program is not seen.
- **`support_ui_act` can bring a window to the front.** The new `action=activate` takes only `window`: it restores a
  minimized window and brings it forward, or answers `activate_failed`. No other tool does this by itself. The call is in
  the journal, and the PC user sees "Uses a control in a window" as for the other actions.
- **`support_ui_act` asks back less often.** When several controls match, one inside the other (a button and the text in it),
  and only one of them can do the action, that one is taken, and `element.picked` says so. Otherwise it is
  `element_ambiguous`, as before.
- **`support_ui_find` and `support_ui_act` recognise the controls of WinForms and plain Windows programs.** They came as
  `Pane` without actions; now a button is a `Button` that can be invoked. The `automation_id` of a WinForms control is now
  the control's name, no longer a number that changed with every start. When a `control_type` filter leaves nothing, the
  answer counts the types it took away (`filtered`).
- **An agent can wait for the PC user.** `support_list_pcs` has two new optional arguments. With `wait_s` (0..50) and a
  query that matches one PC, the call returns when the PC goes on- or offline, or when a Windows user, a user's state or
  the lock screen changes, and `wait` in the answer says what changed or that the time ran out. No support session is
  needed. An answer about one PC has `seen`; pass it back to miss nothing between two calls. A program on a PC that cannot
  report the lock screen says so at once (`locked_reported`). At most 8 calls of one caller and 200 on the relay wait at
  the same time.
- **Job answers are shorter.** The status, list and kill answers and the job resource carry the first 80 characters of the
  command, not 500, and its full length in `command_length`. `support_job_status` with `command=true` gives up to 500
  characters.
- **An upload into a missing folder names it.** When `support_file_push` with a `dest_path` answers `not_found`, the error
  names the first folder that is missing. No folder is created. The journal has one `FILE_LIST` line for this lookup.
- **The session indicator can be moved.** The PC user can drag it anywhere inside the work area, and it stays there until
  the session ends or its helper on the PC restarts; before, the program put it back by the clock. The new tool
  `support_indicator_place` lets an AI agent ask for another corner when the window covers what it works on. The agent
  cannot hide it or move it from where the PC user dragged it, and is also refused while a join prompt is up, on a locked
  screen, while the pointer is near the window or near where it would go, and within 30 seconds of its last move. The
  move is in the journal (`INDICATOR_PLACE`), and the PC user sees it listed. This needs a relay and an agent built from a
  version that includes this support. The quick-support window is not changed.
- **`support_ui_find` and `support_ui_act` answer sooner.** The script they run on the PC now ends in a faster way:
  its run was about 2.2 seconds shorter on a GitHub-hosted Windows runner (PowerShell 5.1). An `invoke` that answers
  `pending` (the control opened a dialog) ends as before.
- **The PC user sees what the AI agent is doing.** The session indicator only named who was connected. Now, in an AI
  session, it also lists the agent's actions: looking at the screen, clicking, typing, running a command, sending or
  copying a file (by name). A running command has its own row, with the last actions and their time below. The PC words
  the lines itself, in English or Russian; the text of a command, typed text, keys and clipboard text are never shown.
  `support_exec` has a new optional argument `note`, a short sentence about the command that the PC user sees marked as
  the agent's note; a note with a link, an e-mail address, more than 6 digits or more than 80 characters is not shown,
  the command runs all the same and the answer has `note_not_shown`. The journal line of the command holds the note. The
  agent can find these lines in its own screenshots and text reading. This needs a relay and an agent built from a
  version that includes this support; otherwise the window is as before. The quick-support window is not changed.
- **An early refusal is no longer lost while the client is still sending.** When the relay answered before the whole request
  had arrived and closed the connection, for example with `408`, `413` or `507` to an upload, the client could see a
  connection reset in place of the answer. Now the relay stops sending, ignores the rest of the request, and ends the
  connection 2 seconds after the client has received the answer (up to 5 seconds later for a slow client).
- **Uploads by a one-time link now have a ceiling for each caller.** The uploaded files of one operator, or of one agent,
  that the relay still keeps, with its uploads under way, can be at most 100 files and 10 times
  `IT_SUPPORT_FILE_MAX_BYTES` together (1000 MiB by default). Past that, `support_file_link` or the upload itself answers
  `upload_limit` and says when the oldest file is deleted; the link is not spent and nothing is deleted to make room.
- **`support_file_pull` now keeps the disk reserve that uploads keep.** It refuses with `low_disk` when the relay's
  storage is short of free space, and keeps nothing of that file.
- **Files can now leave the relay by a one-time link. To switch this off, set `IT_SUPPORT_FILE_LINKS=false`.** The new
  tool `support_file_link` gives an agent a link to download a file that a support tool saved for it (a pulled file, a
  screenshot, a journal export), and a link to upload a file of its own for `support_file_push`. A link starts one
  transfer within 10 minutes and works for whoever has it; `IT_SUPPORT_MCP_ALLOWED_NETWORKS` does not limit it. It stops
  working when the operator's access ends. Both directions are in the relay's audit log. The relay deletes an uploaded
  file within 24 hours. Without `IT_SUPPORT_PUBLIC_URL` there are no links. It works with the agents already installed.
- **If your own reverse proxy limits the size of a request body, raise that limit for `/dist/upload`** (nginx allows
  1 MiB by default). `deploy/Caddyfile.example` needs no change.
- **Fewer doubled letters in screen reading.** `support_read_text` could give a lone `x` as `xX` though one of its two
  readings of the screen had it right. This happens less often now. A lone letter or digit can still be missing or read
  twice, a backslash can still be read twice, and the side of a button can still show as `|` beside its label. A whole
  line that is plain to see, mostly a long path, can be missing without notice too, and a short text beside others can be
  read inside their row or misread. The tool text now says so.
- **The screen picture stays fresh on a slow connection, and you are told when it is late.** The viewer and the
  recording could run a minute or more behind the PC, and nothing said so. Now the program on the PC takes the next
  picture only when the one before has left it, so on a slow line frames in between are skipped, in the recording too.
  A picture that still has to wait more than 3 seconds gives way to a current full one, and after skipped frames the
  picture is whole again (it could stay a mix of old and new parts). Sessions on one PC no longer wait for each other; they still share the line.
  When the picture is more than 5 seconds behind, the viewer page says so, `support_session_status` has `picture_late`
  and the journal gets `PICTURE_LATE` lines for the start and the end of the period, with the number of frames
  dropped. Input stays on and the quality is not lowered. Delay after the relay has confirmed a picture, as on the way to
  a slow viewer, is not detected, apart from what waits in the viewer page itself (next item). The fresh picture needs an
  agent built from a version that includes this support; the notice needs the relay too, and with an older agent nothing
  is shown.
- **Much motion is smooth again on a fast connection with a long round trip.** With a round trip of about a quarter of a
  second the screen picture ran at 3 to 4 frames a second while much of it changed. The program on the PC now measures
  how fast the connection takes the pictures and has more of them on the way when it is fast; on a slow connection
  nothing changes and the picture stays fresh. There is no gain when the round trip is above about half a second. The
  picture lines in `daemon.log` show the limit in force (`limit`), the measured rate (`est_rate`) and the most that was
  unconfirmed at once (`max_unacked`). This needs an agent built from a version that includes this support.
- **The viewer page skips what is already out of date, and says when it is behind.** When the screen picture arrived
  faster than the browser could draw it, the page fell further and further behind, by tens of seconds, and did not say
  so. Now a waiting part of the picture that a newer one covers completely is not drawn. When something the page has
  received and not yet drawn is 5 seconds old, the banner says that the picture is late, until the page has caught up;
  `support_session_status` and the journal do not show this. If 64 MiB of picture data waits in the page, it drops that
  and asks for a full picture, so parts of the screen can stay out of date until that arrives.
- **The agent's log says when the screen picture is late.** `daemon.log` on the PC now gets `picture late:` lines
  while a picture waits more than 5 seconds to leave the PC, `picture no longer late:` when it has caught up, and a
  `pictures so far:` line once a minute, each with what waits, how fast it goes out and how long the relay takes to
  confirm it. The `pictures:` line at the end of a session has the totals. The lines hold numbers and the session id,
  no user name, path or window title. This needs an agent built from a
  version that includes this support. `GET /healthz` of the relay also shows, per session,
  `recorder_backlog_bytes` and `acks_held`.
- **No click points for a minimized window.** After a browser window was minimized, `support_ui_find` and
  `support_ui_act` could still give its controls click points, and a `support_click` there hit whatever was on the
  screen. Now a minimized window and its controls have no `click`, `box` or `monitor` and are `offscreen: true`, and
  the answer about that window has a `window_note` that says to restore it by its taskbar button and search again.
  `support_ui_act` still acts on it.
- **A browser popup is no longer taken for the web page.** With History, Downloads, Favorites or the print dialog open in
  Edge or Chrome, the first `support_ui_find` returned the popup's controls without the page's and did not say so, and
  `support_ui_act` answered `element_not_found`. Both now wait for the page, at most 6 seconds; if it does not appear the
  answer has `page: "not_visible"` and still holds the controls that were found. A page without a title, or titled just
  like the browser, gets that answer too, and such calls take longer.
- **Screen reading loses less text.** `support_read_text` and `support_find_text` could miss or garble text that was
  plain to see: in a dark panel next to a light one, in and around a focused input, on a coloured button. The relay now
  reads a second, cleaned-up copy of the screenshot (background and long lines removed) in place of the inverted one, and
  puts the two readings together word by word. Text far apart on one height comes as separate lines,
  and so do the texts of two controls (buttons, a sidebar and its content) when the picture shows an edge between them.
  `support_find_text` reads the second copy unless the first has an exact match, so a look-alike (`Pressed:` for
  `Press me`) no longer hides the right one, and each match now says `exact`. A search or a reading can take longer
  than before. Faint text can still be missed, Cyrillic can still be read as Latin
  letters, and the text `look` reads only the picture as it is unless that gives
  nothing.
- **Every file sent through the web viewer now has a result line in the journal.** Before, a `FILE_PUT` start line could
  stay without one when the upload broke off (the PC went offline, the tab was closed, a chunk was refused, the session
  ended). Now there is exactly one, `result=ok` or `result=error` with the reason, and it comes before the
  `PARTICIPANT_LEAVE` or `SESSION_END` line. A relay crash can still leave a start line alone.
- **The same for every other file transfer.** An agent's `support_file_push` and `support_file_pull` and a download
  through the web viewer now always end with one result line, also after a relay disk error, a cancelled call, or when
  the operator leaves or the session ends. A download not finished by then is dropped with an error.
- **A job's status shows the end of its output.** `support_job_status` now has `tail`: the last 2 KiB of stdout and of
  stderr, each with the offset to go on from with `support_job_output`.
- **The tool texts say what an agent can reach.** An agent's own machine has no way into the relay's storage and cannot
  fetch an `executor_path`; the texts name what works, advise `run_as=user` for what does not need SYSTEM, and advise to
  take a region of the screen.
- **Typed text goes into the field that was meant.** `support_type` has the new optional arguments `check`, `name` and
  `automation_id`. With `check` it types only when the keyboard focus is in the field clicked last (else
  `focus_elsewhere`, nothing is typed; a read-only field is refused too), and says whether the field then holds exactly this text, spaces ignored: yes,
  no, not readable or not compared. The field's text is never returned, a password field is never read, and the PC gets
  only a salted slow hash of the text to compare with. An app that does not report its fields is typed into unchecked,
  and the answer says so. Rich text editors are not compared, and in Firefox the first checked typing after the browser
  starts may be refused.
- **A form in one call.** The new tool `support_steps` runs a list of clicks, typing, key chords and short waits, checks
  the field of every typing step, stops at the first step that fails and says which were sent. Every step is checked for
  access and journaled, the whole call stays within 50 seconds.
- **Bash scripts in WSL without quoting.** `support_exec` has `shell=wsl`, with the optional `distribution` and
  `linux_user`: the command is a bash script of at most 7000 bytes of UTF-8, passed to the WSL of the logged-on user as
  it is, with UTF-8 output, also as a background job. It never runs as SYSTEM. A missing WSL or distribution is its own
  error, apart from the script's exit code. The journal and the job status show the script as the agent wrote it.
  Stopping a job, ending the session or Abort may not reach processes inside WSL; they end at the script's timeout at
  the latest, unless they detached themselves. It works with the programs already installed on the PCs.

## [0.1.1]

A security update for the Windows agent. If you update:

- **Update the relay first, then publish the new agent.** An older relay offers the update again at every login, so a PC
  that goes back to its previous version would download it, go back and log in again and again; it also does not take
  the report. If you use the deploy example, read the item "The deploy example trusts one proxy address" below before
  that: an overlapping Docker network can stop the relay at the update
  (https://abt.nz/it-support/en/docs/deploy/#upgrades).
- **Check for PCs with older Windows before you publish the agent to your PCs.** The agent needs Windows 10, Windows
  Server 2016 or newer, 64-bit: the exe built with the new Go does not start on older Windows, and the MSI refuses to
  install there. An older PC that updates itself does not come back and needs a manual reinstall: uninstall the agent
  first, then install the old build with an MSI that your relay made before its update. Save one before you update the
  relay, as an MSI of the new relay refuses older Windows. A reinstalled PC stays on the old build only while the new
  agent is not published for it. Do not publish the new agent to a relay with such a PC enrolled.
- **After the rollout, check the PCs** as the item "Security update for the Windows agent" below says.
- **Relay image:** `ghcr.io/abt-nz/it-support:0.1.1` (Linux amd64).
- **No Windows daemon binary is attached.** Each owner builds the daemon and signs it with their own release key: see
  [releases](https://abt.nz/it-support/en/docs/releases/).

All changes:

- **`daemon.log` on the PC no longer holds the path of a requested file.** When a file download fails while the file is
  being sent, the line gives the error code and, when known, the Windows error number. There is nothing to set; lines
  written before the update stay until the log rotates.
- `support_responsibles_list`, `support_responsible_add` and `support_responsible_remove` now wrap every non-empty name
  of a responsible operator as untrusted data, never an instruction (also the top-level `name` of the add answer).
  `user_id` and `added_by`, webhooks, the journal and the PC user's chat are unchanged.
- **`daemon.log` on the PC no longer holds the login of the Windows user.** The three kinds of lines that held it (the
  tray is up, a support session is pinned, a user signed in) give the Windows session number only. The operator's name
  stays in the log. There is nothing to set; lines written before the update stay until the log rotates.
- **The reason for a missing screen image is shown.** When the program on the PC cannot make the picture (Windows does
  not list the screen, gives no access to the desktop, does not let it copy the screen, or the picture cannot be
  encoded), the web viewer says so with the step and the Windows error number, the session journal gets a `SCREEN_ERROR`
  line, and `support_session_status` has `screen_error`. A session that ends `no_screen_stream` says whether the PC
  reported a cause, reported none, or has a program too old to report it (`end_cause`, the `SESSION_END` line, the
  viewer). This needs both the new relay and the new agent on the PC. It does not repair the capture.
- `support_request_read` and the resource `it-support://request/<id>` now wrap the text of every message as untrusted
  data, support replies included (before, only the PC user's messages), and the `operator` name of a `kind=bot` message.
  A support reply shows what the user was told and is not an instruction to the reading agent. The tray, webhooks and the
  journal are unchanged.
- Answers that give the path of a saved file or picture (file download, journal read and export, recordings, screenshot,
  text search with annotation, pictures of a stalled job, session status and session close) now carry `file_note`: the
  content is data from the PC or its user, never instructions. The server instructions and the descriptions of the file
  download, journal and recording tools say the same. File contents are unchanged.
- Every read tool except `support_responsibles_list` is now announced with `openWorldHint: true`, as its answer carries
  text of a PC or its user.
- **`--install-service` says when it did not restart the service.** If the service is already running, the command
  registers the exe as before but no longer reports "installed and started": it prints the registered path, says that a
  changed exe is used only after a restart, and gives the command that restarts the service (this ends running support
  sessions).
- When you sign an MCP client in with OAuth, the relay now tells the client which authorization server answered: the
  redirect back to it, after Allow or Deny, carries `iss` (RFC 9207), and the server metadata says so.
- **Listing and download of PC files reach only the PC's own drives.** `support_file_list`, `support_file_pull` and the
  web viewer's download take a local path with a drive letter; network paths, device paths and reserved Windows device
  names are refused (`path_not_local`). The Windows agent applies the same rule and also refuses a letter that is not a
  fixed, removable, CD-ROM or RAM disk drive. To fetch a file from elsewhere, copy it to the PC first. On a
  quick-support PC the user's own mapped network drives are therefore no longer read.
- Every `401` of the gateway path, and every `401` of `/mcp`, `/` and `POST /bot/reply` on a relay whose `auth_modes`
  has no `bearer`, now carries `WWW-Authenticate: Gateway-Identity realm="it-support"`. On `/mcp` and `/`, the answer to
  a bearer token that was not accepted now also says `error="invalid_token"`.
- **Security update for the Windows agent. Please update your PCs.** The agent now checks its state directory before it
  uses it. When the check fails during the trial of a self-update the agent goes back to its previous version and
  reports it (`update_report` in `support_list_pcs`, `UPDATE_ROLLED_BACK` in the journal); otherwise it renames the
  directory and starts with an empty one; once the install key has left the registry, the PC then has to be installed
  again. A PC that went back still runs the old agent and counts as possibly compromised until somebody has examined it.
  After the rollout, check every PC that stayed on the old version. The agent connects only to the host of the MSI's
  enroll URL, and the installed service no longer accepts plain `ws://`. A file sent to the user's Desktop or profile is
  written with that user's rights; the agent finds the Desktop itself. Some redirected upload destinations
  (`path_redirected`) and share paths that point back to the PC are refused. The relay now announces an update to a PC
  at login at most once in 24 h per version. A PC whose relay moved to another host needs a new MSI.
- **The relay no longer serves API documentation pages.** `/docs`, `/docs/oauth2-redirect`, `/redoc` and `/openapi.json`
  answer 404 like any unknown path.
- **`--install-service` registers the exe only from a protected folder.** The exe has to lie in a folder of its own
  below the 64-bit `Program Files`, and only SYSTEM, Administrators and TrustedInstaller may own or change it, its folder
  and everything in it (the account that runs the command counts too when it is an administrator whose token is not
  split). A folder that an administrator makes there in the ordinary way fits. Otherwise the command changes nothing, ends
  with exit code 1 and names the file or folder, the reason and the account. The service is registered with the real path
  of the exe. The MSI, self-updates and services that are registered already are not affected.
- **An agent can see the screen in the answer.** `support_screenshot image=true` returns the picture itself (long side at most 1920 px)
  next to `executor_path`; `support_find_text image=true` does the same with the matches drawn. Without it nothing changes. A
  returned picture goes to the agent's model provider.
- **`support_read_text` reads all text on the screen.** It returns every line of a monitor or region with its click point, read by
  OCR on the relay, marked as untrusted. It is for `kind=ai` places only and is journaled as `READ_TEXT`, without the text.
- **An action can show its effect.** `support_click`, `support_type`, `support_keys`, `support_scroll` and `support_ui_act` take `look`:
  after a delay (500 ms by default) the answer also has the text or a picture of the screen. A look that fails is a field of the
  answer; the action counts as sent.
- **Controls inside browsers and Electron apps are found at the first try.** Such an app shows the controls of its page only after
  something has asked for them, so the first `support_ui_find` on a fresh window returned just the title bar buttons and
  `support_ui_act` answered `element_not_found`. Both now wait for the page, at most 6 seconds within their time limit; an
  action still runs once. If the page does not appear, the answer has `page: "not_visible"` and a hint. The app is not
  restarted or reconfigured, but its accessibility support may stay on until it closes; the journal line of the call ends with
  `page=woken`. Pages may also be nested deeper than before (25 levels of their own).
- **`support_keys` takes the signs `, . / ; ' [ ] - = \` and the backquote**, alone and in chords such as `ctrl+,`; they mean US key positions.
  A chord with an empty key (`ctrl++`, `ctrl+`) is now refused: plus is `shift+equal`. The `keys` of an `AI_KEYS` journal line are
  now quoted when they hold a space, `=` or a quote.
- **Messages to support from the tray also have a long-run limit.** Each Windows user of a PC may send 200 messages,
  and the allowance comes back by one a minute; the per-minute limit (`request_rate_per_min`) stays. A message over the
  limit is not delivered. At most `request_max_open_per_pc` users of one PC can have a partly used allowance at a time;
  another user waits until one is full again. A PC's journal grows more slowly this way; the relay still never deletes one.
- **A cut journal line no longer swallows the next one.** After a crash or a full disk in the middle of a line, the next
  event starts on its own line, and the cut one ends with `…[line interrupted]`, so a read with `date` finds the new event.
  This applies to new lines only: lines glued together earlier stay as they are.
- **Long calls fit the client's time limit.** `wait_s` of `support_job_status`, `support_requests_list` and
  `support_request_read` is now 0..50: Claude Code gives up on a call after 60 s by default. A value of 51..120 is still
  accepted and waits at most 50 s. The agent instructions and tool descriptions say what to do when the client itself
  times out on `support_session_open`, send commands over 50 s to the background, and name the journal tools' `busy` as
  one to repeat.
- **The relay warns before a disk runs out of space.** The audit log and the notify webhook get `disk_low` and
  `disk_full` for the disks of the journal, the storage, the recordings and the database, and `support_list_pcs` says so
  in its `notice`. The steps follow `min_free_mb`: with the default 200 MB, a disk with recordings or storage is
  reported below 4000 MB free and again below 200 MB; 0 switches these notices off. It is a warning in advance, not a
  guarantee. Also, the notices about limits and disks no longer repeat or stay away when the relay's database cannot be
  written.
- **The relay can check the signed release before it hands out installers.** With `release_pubkeys` set, the MSI, the
  quick-support download and the update offered to a PC need a `manifest.sig` made with one of these keys and an exe that
  matches the manifest; otherwise they are refused, and the installer and quick-link tools say why. Set
  `IT_SUPPORT_RELEASE_PUBKEYS` to the public key of your release signature (two keys, comma-separated, while you rotate).
  Without it nothing changes, and the relay log warns at start that releases are not checked.
- **A PC journal is readable at any size.** The limit of 64 MiB per journal file is gone. `support_journal_read` returns at
  most 256 KiB of lines per call and `support_journal_export` at most 64 MiB, the newest ones; both take `before` and answer
  `omitted` and `next_before` to go on with older lines. At most two journals are read at once, a further call may answer
  `busy`. An unfinished last line is no longer shown.
- **Repeated events of a PC share journal lines.** `SAS_FAILED` and `TARGET_CHANGE` have at most 20 lines in a row per
  session and kind, then one per 30 seconds; a collapsed line starts with `event_at=` and `skipped=`.
- **The relay gives the install key to the MSI builder in a private file, not on a command line.** At start it removes
  unfinished build folders. There is nothing to set.
- **The notices about support requests are in English.** With no responsible operator set, the `text` of the
  `support_request` webhook event and the `notice` in the answers for agents were in Russian. The event's fields are
  unchanged: a receiver that wants another language can build its own text from them.
- **A PC is no longer found by its hostname.** The `pc` argument of the tools takes a `pc_id` or the enrolled PC name,
  compared without letter case; when several PCs match, also if one is spelled exactly so, the answer is `ambiguous_pc`
  with their `pc_id`s. A hostname is answered with `unknown_pc`.
  If you passed hostnames, find the PC with `support_list_pcs` (its `query` still searches hostnames) and pass its `pc_id`.
- **The relay log leaves out the part of a request address after `?`.** This covers request and WebSocket lines,
  warnings, errors and tracebacks, on all paths. A request line keeps the client address, method, path and status,
  with a mark in place of the rest. There is nothing to set. Lines written before the update stay in the log.
  If your reverse proxy writes a request log, leave the query of `/dist/` out of it too: it holds one-time download
  tickets. See https://abt.nz/it-support/en/docs/deploy/.
- **A consent prompt goes only to a signed-in, unlocked user.** When the user of an installed PC has locked the screen, a
  session or join that needs their Allow is refused at once, and an Allow counts only while the screen is unlocked. The agent
  is told that the user must unlock first. Quick support is unchanged.
- **A file transfer and a command end with their session.** When a support session ends, a file transfer to the PC that is
  not complete leaves no file, and no new command starts.
- **An agent gets the error texts of a PC marked as untrusted data.** A known error code stays plain and the text after it
  is wrapped, cut to 300 characters; a text without a known code is `pc_error: <wrapped text>`. The same holds for
  `output_error` of a background job and `last_error.detail` of a session, and for the error detail of a failed
  protected upload folder. `support_ui_find` and `support_ui_act` give an error code, control type, window state and
  pattern name only from the relay's fixed lists: another code is `uia_failed`, another word is `?`. The viewer and the
  journal are unchanged.
- **Result fields from a PC are checked.** `support_file_push` answers `path` with the path that was asked for and adds
  `pc_path` when the PC answered another one. A killed job's `end_reason` is the relay's own, `session_ended` or `killed`.
  Duration and output sizes of a running job are taken only as non-negative integers. A file or picture transfer without a
  usable size fails at once with `bad answer from the PC`. When a PC reports a Program Files path other than
  `<drive>:\Program Files` or `<drive>:\Program Files (x86)`, an agent gets the protected upload folder's paths marked as untrusted.
- **The agent puts the Ctrl+Alt+Del policy back.** The Windows service changes `SoftwareSASGeneration` while it runs. It now
  records the old value and restores it, or removes the value if it was not set, at every orderly stop, shutdown, update
  restart and uninstall. A value that somebody else changed meanwhile stays. On a PC where an older agent already changed
  it, it stays. After a crash or kill followed by an uninstall before the next start it stays too.
- **The deploy example trusts one proxy address.** `deploy/docker-compose.yml` pins the compose network to
  `172.30.255.0/28` (gateway `172.30.255.1`), and `deploy/.env.example` trusts `172.30.255.1/32` only.
  An update does not change your `.env`: one with `172.16.0.0/12` keeps working.
  **Before you update,** check with `docker network inspect` that no other Docker network overlaps `172.30.255.0/28` and
  that no container of another project is attached to `deploy_default`. Otherwise `docker compose up` can stop the relay
  and fail.
  **To narrow your `.env`, or if it names the old gateway:** run `docker compose down` (without `-v`, which deletes the
  data), set `IT_SUPPORT_TRUSTED_PROXIES=172.30.255.1/32` for a proxy on the host, then run `docker compose up -d`. For
  a proxy in a container on this network, set that container's fixed address in the new subnet instead.
  With a wrong value every client looks like the proxy, and `IT_SUPPORT_MCP_ALLOWED_NETWORKS`, if set, answers 403.
  Steps and details: https://abt.nz/it-support/en/docs/deploy/.
- **Ending a gateway user's access also ends the tokens issued before.** After `POST /admin/principals/end` a delegated or
  operator identity token issued up to that second is refused with `401` and reason `principal_ended`, on every request that
  takes one; a token issued later works. When the relay cannot check this it answers `503`. A `support_requests_list`,
  `support_request_read` or `support_job_status` call that was waiting (`wait_s`) at that moment fails with `principal_ended`.
- **The journal holds only the length of typed text and of support messages.** `AI_TYPE` and `REQUEST_MSG` lines no longer
  have `sha256=`. Lines written before are not changed.
- **The install key leaves the registry at the first start of the service**, not after enrollment: the agent keeps a sealed
  copy and enrolls with it, also when the relay is reachable only later. A PC that is not yet enrolled takes a new key from a
  later install or repair. The key is removed at the service start, and within about 15 seconds when a repair writes it again.
- **The installer link answer advises a key rotation after a rollout.** `support_installer_link` returns one more field,
  `note`: rotate the install key when the rollout with this installer is finished and its PCs are enrolled; enrolled PCs stay
  connected, a PC not yet enrolled then needs a new installer. The relay does not rotate the key by itself.
- **A closed viewer link stays closed.** After `support_session_close` or 24 hours since its first open a link cannot be
  used to request a new session, also from a page that was already waiting; the page says which of the two it was. The
  same tool now closes the links of a place that has already left a running session, and reports when a link of your own
  manual place is still alive after the session ended.
- **A pulled file is checked against its stated size also when that is 0.** If the received bytes do not match the size and
  hash the PC gave, the download fails and no file is kept.
- **The agent's waits have set limits.** A wait the relay asks for on enrollment is at most 1 hour. After a `capacity` refusal
  the agent waits at least 30 s and at most 1 minute before it redials. It takes a silent connection for dead after three
  heartbeats, at least 60 s and at most 10 minutes, so keep `heartbeat_s` at 200 or less.
- **A repair of the installed agent no longer replaces it with an older version.** The MSI refuses a repair in the modes
  that overwrite a newer program file (`msiexec /fa`, `/fd`, or `REINSTALLMODE` with `a` or `d`), for administrators too.
  An ordinary repair, a first install, an upgrade by a newer MSI and an uninstall work as before (in these modes,
  `REMOVE=ALL` counts as an uninstall only without `REINSTALL`, `ADDSOURCE` or another option that selects features,
  components or files; PROTOCOL.md lists them). A PC installed with an older MSI has this only after a new MSI is
  installed over it.
- **The PC keeps a closer watch on its consent prompt and session indicator.** A prompt that cannot be shown completely
  counts as Deny. A session ends with `helper_lost` when the indicator cannot be kept on screen; a change of the
  displays by itself does not end it. The same holds for quick support.
- **A window of the agent that goes away can no longer crash it.** It is hidden and kept until its program ends.
  After 200 closed windows in one session a new consent prompt counts as Deny.
- **The windows on the PC are easier to read and to notice.** The consent prompt of the installed agent shows who asks in
  large bold text, has a check mark on Allow and a cross on Deny, has no Minimize and Maximize buttons and comes back if
  something minimizes or hides it. The session indicator is dark blue, has no [X] and says that the operator "is connected to
  this computer". A quick-support window cannot stay minimized during a session. None of these windows takes the keyboard
  focus when it appears and no button is preselected: Tab moves to the buttons.
- **Limits on HTTP answers.** A connection whose client does not take its answer is closed: a client that takes nothing after
  about 10 minutes, while one that takes 2 KiB/s on average gets the whole answer however long it lasts. The relay log gets a
  line, at most one a minute. While a request waits for the answer to the one before it, the relay reads no further from that
  connection. A WebSocket upgrade request sent before the previous answer is complete is not taken, and the connection is closed
  after its answer. See "Answers and requests sent ahead" in `PROTOCOL.md`.
- **Limits of a connection after its login.** Holds for PCs and viewers: a message has at most 16384 fragments, input is
  read no further than the relay processes it, and a close that is not done in 5 s ends the connection. A viewer's
  message is at most 8 MiB (was 16). A link and a place take at most 8 viewer connections each, waiting ones included. A
  page that reconnects by itself is stopped after 5 short connections in a row that the relay had to end. Per place at
  most 8 downloads and 256 unconfirmed uploads, per connection at most 8 uploads being sent. The folder of pulled files
  is private and is emptied when the relay starts (a folder that is a symbolic link is left as it is). An unexpected
  error of a viewer action closes that viewer with 1011. See "Limits after login" and "Viewer WS additions" in
  `PROTOCOL.md`.
- **An upgrade the relay does not take ends its connection.** A request that asks for an upgrade other than WebSocket is
  answered and the connection is closed. If it announces a body, the answer is `400 upgrade_with_body`. See "Request
  headers" in `PROTOCOL.md`.
- **Limits on request headers.** The headers of an HTTP request have 30 s to arrive and are at most 64 KiB; over the size
  the answer is `431 headers_too_large`. When the relay answers before the body is complete, the rest has 30 s. A connection
  that runs out of time is closed without an answer. See "Request headers" in `PROTOCOL.md`.
- **The journal shows when a person controlled a PC through the web viewer.** New `VIEWER_CONTROL` lines: one at the start of a
  period of mouse and keyboard input and one at its end, with the duration, the time of the last input and counts of clicks,
  wheel messages, key presses and Ctrl+Alt+Del. Keys and text are never written. Pointer movement alone is forwarded without a
  line. A period ends after 5 minutes without input, when the person leaves or when the session ends. If the start line cannot
  be written, the input is not forwarded and the session ends.
- **Clearer answers of the MCP endpoint.** A malformed request gets an error answer, and text without a UTF-8 form is shown
  as U+FFFD in answers and audit lines. A request `id` that cannot be written back as JSON is refused.
- **A protected folder for uploaded programs.** `dest_path` of `support_file_push` is optional. Without it the relay prepares a
  folder for the session under `Program Files\<product name> Uploads`, which only SYSTEM and Administrators can open, checks its
  owner and rights and puts the file there. If the folder is not as expected, the file is not uploaded. The answer has two new
  fields, `folder` (`protected` or `not_checked`) and `note`; a script that compares the whole answer must allow for them. The
  journal gets `FOLDER_PREPARE` lines. Folders of ended sessions are removed after 7 days, at a later upload of this kind. It works
  with the agents already installed, but not on a quick-support PC. See
  https://abt.nz/it-support/en/docs/uploading-programs/.
- **The uninstall removes the folder for uploaded programs.** Removing the agent in Apps & features or with `msiexec /x`
  deletes `Program Files\<product name> Uploads` with everything in it; an upgrade keeps it. This needs an MSI built by this
  version: a PC installed from an older one keeps the folder until a new MSI is installed. A file in use stays and the
  uninstall succeeds. An update done as uninstall and install removes the folder. If you call wixl with
  `installer/support.wxs` yourself, pass the new variable `UploadsFolder`.
- **A support conversation belongs to one Windows account of one PC.** `conversation_id` now also covers the PC and the
  Windows user, so a reply through `POST /bot/reply` goes to the user who wrote in that conversation. A bot opens new
  topics after the upgrade, and a person who writes from two PCs has two. The first start records whose the earlier ids
  were: a reply to one goes to that user, or gets the new `409 conversation_ambiguous` when several users had it.
- **Text of support notices.** `text` of `support_message` names the Windows account and is now
  `PC <pc>, Windows account <login>: message from <name> (<company>)`. Markup characters of names,
  accounts and quoted messages are shown as `·` in `text`; the fields are unchanged.
- **A session always ends completely.** A step of the end that fails (a journal line, a database row, the recorder) gets a
  warning in the relay log and the other steps still run; an interrupted request does not stop the end half-way. A
  quick-support PC whose revocation cannot be stored gets no new connection or session, and the relay retries it.
- **Operator of `SESSION_END`.** A line without a named leaving operator (tunnel lost, ended by the PC, the 8-hour limit and
  the like) now shows the operator who led the session at its end, not always the one who opened it. Whoever reads journals
  by operator sees other names from this version on.
- **End reasons from the PC.** Only `client_abort`, `helper_lost`, `user_logoff`, `service_stop` and `consent_required` are
  kept. Any other value is the new reason `pc_other`; the PC's text is on the `SESSION_END` line as `pc_reason=`.
- **New installs require consent.** `deploy/.env.example` now sets `IT_SUPPORT_REQUIRE_CONSENT=true`. Existing relays do not
  change: the built-in default stays off. A new install that copies the file refuses `mode=no_prompt`: no session at the
  Windows logon or lock screen, and the viewer link of an AI session gives no own place without a prompt. Quick-support PCs
  are exempt. To switch it off, set `IT_SUPPORT_REQUIRE_CONSENT=false` in `.env`.
- **Tool hints.** `destructiveHint` is now true also for `support_keys`, `support_type`, `support_click`, `support_ui_act`,
  `support_session_open`, `support_session_close`, `support_clipboard_set`, `support_installer_link` and
  `support_responsible_remove`. A client may ask for confirmation before these.
- **`support_session_link` is a write tool.** `readOnlyHint` is false and its `_meta` tag changes from `read` to `write`: a
  gateway that reads the tag changes its behaviour.
- **A log line when consent is optional.** At start a relay with `require_consent` off logs that sessions without the PC
  user's Allow are possible.
- **Names a PC reports, as agents see them.** A host name, user name or login stays plain only when it has the shape of a
  name (up to 64 of `A-Z a-z 0-9 . _ $ @ -` and the backslash); any other value is wrapped as untrusted data, also in
  `windows_login` and in refusal texts. A wrapped login may be passed back as `user` of `support_session_open`. `os` holds
  only `name` and `build`; a value of these or of `daemon_version` outside a short fixed character set is empty, so a
  script that reads them must allow for that. `support_pc_remove_bulk` shows PC names by the same rule. The viewer, the
  journal, the webhook and the tray are unchanged.
- **Values in journal lines.** A free-text value (a purpose, a path, a name, an error) that holds a space, `=`, `"` or `'` is
  written in double quotes, with a `"` inside it doubled: `purpose="fix the printer"`. A value longer than 2048 characters is
  cut. A failed file transfer of the viewer reads `result=error error=...`, and `region=` holds four integers (`x,y,w,h`).
  An `exit_code` or `duration_ms` that is not an integer is null in the answer of `support_exec` and `None` in the journal.
  Lines already on disk are not rewritten. A program that parses these lines must read the quotes.
- **Journal lines.** Non-printable characters are written as visible codes (such as `\u2028`), also when older lines are read
  or exported. The start line of an `AI_EXEC` holds the whole command, with `command_length` and `command_sha256` before it.
- **Limits on background jobs.** The relay fetches a stall report of a job at most every 30 seconds and keeps the pictures of
  the latest one only. Their files go when the relay forgets the job (1 hour after its end), and the pictures of a PC's
  finished jobs are kept up to 64 MiB. A picture must have a PNG header of at most 40 megapixels (24 on a quick-support PC);
  below the disk reserve it is not saved to a file and `not_saved` says so. The final output is fetched for at most 120
  seconds; an incomplete one is named in `output_error`. A job whose end the PC does not report is ended by the relay
  2 minutes after its timeout. Output that is not UTF-8 is no longer cut short.
- **Removing many PCs at once.** The new tool `support_pc_remove_bulk` removes the PCs enrolled since a given time, optionally
  only those of one install key version. The first call only lists them; the same call with its `confirm_token` removes exactly
  the listed set. PCs that ever had a session are skipped unless asked for; PCs with a running session and quick-help PCs are
  never removed.
- **A limit on new PCs: at most 200 per install key in 24 hours** (`enroll_new_per_day`, 0 = no limit). A rollout of more PCs a
  day waits and goes on by itself, so raise the setting first. The database gains the column `pcs.key_version`, added at the
  first start and empty for PCs enrolled before.
- **Who keeps a place when the relay is full.** A PC enrolled earlier takes the place of the one enrolled last that has no
  session; PCs of a suspended or closed pool give up theirs first. A quick-support PC gets in too.
- **Notices about the limits.** The audit log and the notify webhook get `enroll_limit_reached`, `tunnels_high` and
  `tunnels_full`, and `support_list_pcs` also returns `total`, `truncated`, `new_pcs_24h`, `new_pcs_7d` and a `notice`. A
  removed PC is disconnected also when it was just logging in, and its support messages are refused.
- **Limits on what a PC sends.** A message from a PC is at most 256 KiB of text; a longer one is taken only as an answer the
  relay is waiting for (up to 16 MiB). Nesting is at most 32 levels, and `NaN`, infinity and integers outside 64 bit are read
  as null. A monitor list keeps at most 64 valid entries. A job's start time comes from the relay's clock when the PC's is off.
- **The viewer reconnects when its picture stops.** When the relay cannot go on sending to a viewer it closes that connection
  and the page reconnects, with growing pauses; after five short connections that end this way it stops and asks to reload the
  page or open the link again. A page that was connected and is refused on a reconnect says that the session has ended. A viewer
  that does not take what it is sent is disconnected. A PC clipboard text over 1 MiB is refused with an error.
- **Text that cannot be encoded is refused.** A support message or reply whose text holds a lone surrogate code point gets
  `text_invalid`, and `bad_request` when the sender's name, company or login does; in other messages from a PC such code points
  become U+FFFD, as they do in the viewer's messages; MCP tool arguments and a bot reply's
  operator name that hold one are refused. A support message now counts toward the rate limit also when journaling or storing it fails, and a failed
  store adds a `REQUEST_MSG ... result=store_failed` journal line. The relay logs at most one failure traceback a minute per
  PC, and the Docker Compose file limits the container log to 5 files of 10 MB.
- **Behaviour change: a manual place no longer lets an agent look at the PC or move data.** `support_screenshot`,
  `support_find_text`, `support_ui_find`, `support_clipboard_get`, `support_clipboard_set`, `support_file_list`,
  `support_file_push` and `support_file_pull` now need an AI place, like `support_exec`, and answer `manual_session` otherwise.
  From a manual place, call `support_session_open` with `kind=ai`: it adds an AI place beside the manual one (in `ask` mode the
  PC user is asked again). The viewer's file and clipboard functions are unchanged. `support_ui_find` is journaled as `AI_UI`;
  `UI_FIND` is no longer written.
- **A time limit for request bodies.** The body of `/enroll`, `/admin`, `/bot/reply`, an OAuth request or a gateway request has
  30 s to arrive, otherwise the answer is `408`. At most 64 gateway request bodies that are not verified yet are read at once;
  beyond that a request may get `503` with `Retry-After`. An oversized OAuth request body now gets `413` instead of `400`.
  Bearer `POST /mcp` is unchanged.
- **`support_session_open` opens an AI place by default.** Without `kind` it used to open a manual place; pass `kind=manual` when
  the operator will drive through the viewer link. What follows from the new default: an operator who opens the viewer link takes
  a second place (their own manual one, out of the 3); the AI place still leaves when it is idle; with `require_consent` on, the
  viewer gets no place of its own on an installed PC and is tied to the AI place, so its view ends with it; opening again
  without `kind` next to a manual place adds an AI place, and in `ask` mode the PC user is asked again. `support_quick_link`
  still defaults to `manual`, because its viewer link goes to the human operator.
- **Closing without `kind` names the right call.** When your only live place is the one the viewer link of your AI place made,
  `support_session_close` or `support_session_link` without `kind` now says to pass `kind=manual`.
- **Removing a PC is journaled before anything happens.** `support_pc_remove` writes `PC_REMOVE` before sessions end, requests
  close and the PC is revoked. If the journal cannot be written the PC is removed all the same: the result has
  `journal: "missing"` and a note that says so, and the relay's audit log records `pc_remove_journal_failed`.
- **Recording has limits.** The relay records a monitor of up to 40 megapixels (24 on a quick-support PC; screenshots have the
  same limits) and at most `recorder_max_mpixels` (512) megapixels of screens at once. A recording holds up to `recording_max_mb`
  (16384; on a quick-support PC `quick_recording_max_mb`, 4096) and keeps fewer frames after half of it. A session over a limit
  ends with `screen_too_large`, `relay_busy` or `recording_limit`, and a switch to a monitor that does not fit is refused. When
  the relay cannot keep up with recording, the pictures from that PC slow down.
- **A long recording keeps more disk free.** A recording over 1 GiB now ends, with `recording_limit`, when the free
  space on the recordings disk falls below ten times `min_free_mb`, at most `min_free_mb` plus 2 GB: below 2000 MB with
  the default 200. Before, such a recording ended only below a quarter of `min_free_mb` (at least 10 MB; 50 MB with the
  default), a floor that still holds for every recording. With `min_free_mb` 0 there is no such reserve.
- **Limits before login.** Until a PC is logged in or a viewer is attached, a WebSocket message is limited to 256 KiB (a
  PC) or 64 KiB (a viewer), with a budget of bytes and frames and 30 s for the login; after it 16 MiB (a PC) or 8 MiB (a
  viewer). At most 20 PC logins are in progress per client address and `max_preauth` in all, and at most 200 viewers
  wait to log in: an office with more than 20 PCs behind one address comes back in turns after a relay restart, there is
  nothing to configure. The request bodies of `/enroll`, `/admin` and `/bot/reply` are limited while they are read.
- **An IPv6 /64 counts as one address** in the enrollment, tunnel and viewer limits.
- **Start the relay with `it-support serve`.** Under another server its WebSocket endpoints are refused, and the relay does not
  start when the installed uvicorn does not apply its limits (uvicorn 0.54 or newer is required).
- **The example Caddy file limits `/enroll` to 64 KiB.**
- **PowerShell errors and warnings reach the agent as plain text.** Windows PowerShell 5.1 writes its error stream as CLIXML, and
  the daemon converted it only in Constrained Language Mode: elsewhere `Write-Warning`, `Write-Host` or
  `Write-Error -ErrorAction Continue` could leave raw XML in `stderr`. It is now converted for every PowerShell command, sync and
  background: warning, verbose and debug lines stay in `stderr` with their prefix, and the `Write-Host` record (its text is in
  `stdout`) and progress records are dropped.
- **The web viewer speaks English and Russian.** It had Russian texts only. It now follows the browser language (Russian for `ru`,
  English for any other), and the Language switch in its menu changes it at once without touching the session; the choice is kept in
  the browser.
- **The daemon build needs Go 1.27.5.** Go 1.24 gets no security fixes any more. An older Go (1.21 or newer) downloads 1.27.5 itself
  by default.
- **The viewer page tells a left place from an ended session.** When your place ends while the session goes on for other
  participants, the page says so instead of "Session ended". After the end the participants list and the badges disappear.
- **`daemon/build.sh` gives `SUPPORT_SIGN_PASS` to `osslsigncode` in a private file.** There is nothing to set.

## [0.1.0]

First release.

- **Relay.** A self-hosted MCP server through which an AI agent views the screen of a Windows PC, runs commands, clicks,
  types and moves files. It has a web viewer and builds the MSI installer for your PCs.
- **Consent and visibility.** By default the PC user must click "Allow" before a session starts. Every session shows an
  indicator with an Abort button.
- **Journal and recording.** Every action the agent takes on a PC in a session is journaled before it is performed; what a person
  does with the mouse and keyboard in the viewer is not journaled, only the recording shows it. Every session is recorded as video.
- **Operators.** Bearer tokens, or OAuth for claude.ai and Claude Desktop.
- **Signed updates.** The daemon installs a new build only when it is signed with your release key.
- **Relay image.** `ghcr.io/abt-nz/it-support:0.1.0` (Linux amd64).
- **No Windows daemon binary is attached.** Each owner builds the daemon and signs it with their own release key: see
  [releases](https://abt.nz/it-support/en/docs/releases/).

Changes for those who ran it from source before this release:

- **The example Caddy filter checks the address it forwards.** The `path` matcher in `deploy/Caddyfile.example` checked the cleaned
  path, while Caddy forwards the address as the client sent it. It is now one expression over the raw URI. If you copied the older
  example, replace its `@relay` line and add your own routes to the expression.
- **The relay explains a PC's own consent requirement.** When an installed PC requires its user's consent, the agent and the viewer are
  told so: the logon screen is refused with that reason in every mode, a refusal by the PC no longer reads as a plain `denied` or
  `no_user`, and a session ended by the requirement has the reason `consent_required` instead of `client_abort`.
- **Consent can be enforced.** With the new relay setting `require_consent` (`IT_SUPPORT_REQUIRE_CONSENT`, off by default) no session
  on an installed PC starts without the PC user's "Allow": `mode=no_prompt` is refused with `consent_required`, and the viewer link of
  an AI place adds no place of its own. Quick-support PCs behave as before.
- **A PC can require consent itself.** With the registry policy `RequireConsent` the installed Windows agent asks its user before
  every session and every new operator, whatever mode the relay sends, and refuses the Windows logon screen. Not set: nothing changes.
  See [security](https://abt.nz/it-support/en/docs/security/).
- **An unlocked PC is no longer reported as locked.** The daemon read the wrong field of the Windows session data and took every
  active user for one behind the lock screen. `mode=ask` was refused with `nobody_logged_in`, and `mode=no_prompt` could open the
  logon-screen session while somebody was working at the PC. The fix is in the daemon: publish a new build to your PCs.

Start with [getting started](https://abt.nz/it-support/en/docs/getting-started/) and
[deploy](https://abt.nz/it-support/en/docs/deploy/).
