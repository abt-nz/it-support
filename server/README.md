# it-support relay

The relay: Python FastAPI/uvicorn, one container (`server/Dockerfile`), port 8130. Contract: `PROTOCOL.md` at the repository root
(the additions at its end record where the contract was silent). The PC side is `daemon/`. To run it, see the root `README.md` and https://abt.nz/it-support/en/docs/deploy/.

| Surface | Path |
|---|---|
| Daemon tunnel (PoP, heartbeat, screen/input/exec/files) | `WS /tunnel` |
| Enrollment, release distribution, MSI installer, quick-support EXE | `POST /enroll`, `GET /dist/{manifest.json,manifest.sig,file,installer,quick}` |
| Web viewer (static, from `viewer/`) and its socket | `GET /view*`, `WS /viewer/ws`, `GET /viewer/download/<id>` |
| Agent tools, OAuth | `POST /mcp`, `/oauth/*`, `/.well-known/oauth-*` |
| Health | `GET /healthz` (for the container health check; keep it off the public proxy) |

Modules (package `it_support`, `src/it_support/`): `app.py` (app, MCP envelope), `tunnel.py`, `sessions.py` (state machine, fan-out, watchdog), `viewer_ws.py`,
`wsguard.py` (WebSocket size limits until login), `loginslots.py` (caps on connections logging in and on unverified bodies being read), `bodies.py` (request bodies under a size and a time limit),
`ops.py` (exec/files/clipboard/screenshot/indicator place on a live session), `wsl.py` (the PowerShell source that runs a bash script in the PC user's WSL), `mcp_tools.py`, `mcp_push.py` (MCP sessions, the SSE stream of `GET /mcp`, resource providers, subscriptions), `requests.py` (support requests of PC users: store, limits, daemon frames, `it-support://requests`), `conversation.py` (the conversation id: PC, Windows account, typed company and full name), `support_bot.py` (the operator bot: the ordered webhook queue of `support_message` / `support_reply` and `POST /bot/reply`), `journal.py`, `recorder.py` (ffmpeg),
`state.py` (sqlite), `quick.py` (quick support: gate, trailer, auto-open, end hook), `dist.py`, `msi.py` (wixl), `auth/` (`store.py` sqlite: operators, bearer tokens, OAuth clients/codes/tokens; `bearer.py` /mcp check; `oauth.py` built-in OAuth 2.1 server), `notify.py` (event notices through the generic webhook, https://abt.nz/it-support/en/docs/notifications/), `storage.py`, `grid.py`, `shots.py` (the picture of the screen in a tool answer), `findtext.py`, `keys.py`,
`frames.py`, `pop.py`, `config.py`, `cli.py` (`it-support serve`, `it-support operators ...`, `it-support keys ...`), `_vendor/` (vendored helpers: no-follow file access, user-scoped paths, untrusted-text wrapping), `viewer/` (static web viewer, package data).

## What the platform enforces (skills only steer)

- Forced journal `storage/support/journal/<PCNAME>_<pcid8>.log`: for every action the agent takes on a PC in a session the line is written before the action; no line, no action (one exception, removing a PC: `PROTOCOL.md`). A viewer's attach is journaled, and so are the periods in which a person controls the PC with the mouse and keyboard in the viewer: one line at the start and one at the end, with counts, never the keys or text. Pointer movement alone is forwarded without a journal line. Management calls (issuing links and the like) go to the relay's audit log. `support_type` is journaled by length only, `support_keys` chords as they are. With `check`, and in `support_steps`, the PC compares a field with the typed text by a salted slow hash: the text is not given to the script and the field's value does not leave it.
- Forced recording `storage/support/recordings/<PCNAME>_<pcid8>/<date>/<session_id>.mkv` (MJPEG in Matroska, composited
  canvas, 2 fps without a viewer). No ffmpeg, low disk, a failing journal or a dying recorder refuses or ends the session; screen size, memory and recording size have limits.
- One session per PC, up to 3 operators (participants) at once with a daemon that has `multi_operator`; idle 30 min (per participant; `support_session_hold` keeps a place longer) and 8 h caps; consent in `ask` mode is decided on the PC (asked again for every joiner; a user of an installed PC who locked the screen is not asked, the request is refused).
- Background jobs: `support_exec background=true` runs a command up to 2 h (4 per session) and pushes an update of `it-support://job/<id>` when it ends; `support_job_status wait_s=N` is the long-poll fallback, and its answer has the last 2 KiB of the output. A job dies with its session or its AI place (`PROTOCOL.md` §H).
- Support requests (installed PCs only; hello and welcome feature `support_requests`): a PC user writes to support from the tray at any time, with or without a session. The first message opens a request (one open per PC and Windows user) that every operator sees through `support_requests_list` / `support_request_read` and the resources `it-support://requests` and `it-support://request/<id>`; every MCP session is subscribed to the first at `initialize` (`requests_autosubscribe`) and told by push. `support_request_reply` answers (shown on the PC, or queued for the user's next sync; at most `request_reply_rate_per_min` replies per operator per request per minute, then `rate_limited`); `support_request_close` closes. The journal gets `REQUEST_OPEN`, `REQUEST_MSG` (length only, not the text) and `REQUEST_CLOSE` before anything is stored or sent; no line, no message. Requests live in `support.sqlite3` (ring of `request_ring` messages, idle close after `request_idle_close_s`, purge after `request_retention_days`); the user's text is the one thing the journal and the log never hold. The message carries the company the user typed beside the full name; one Windows account of one PC with one typed company and name is one conversation (`conversation_id`). Two modes (https://abt.nz/it-support/en/docs/notifications/, "Support bot"): with NO responsible operator (`support_responsible_add|remove`, `support_responsibles_list`) messages accumulate, agents are pushed as before and the documents and the `support_request` webhook event carry a notice to set responsible operators (the event now carries the name, the company and a 300-character preview); with a responsible operator set AND `notify_webhook_url` configured, every message goes at once to the operator bot as the `support_message` event (full text: it leaves the relay, passwords included; MCP agents get no push), the bot answers through `POST /bot/reply` (bearer `bot_token`, off while empty; each `reply_id` delivered once; a reply to a conversation with no open request reopens the latest one, and an id from before the upgrade that several users had is refused with `conversation_ambiguous`) and every stored reply is echoed as `support_reply`.
- Quick support (`support_quick_link`): one-shot EXE for a client without the service; any end of its session revokes the PC (PROTOCOL.md "Quick support"). Closed while the published release is older than `QUICK_MIN_RELEASE` (`config.py`).
- File links (`support_file_link`): one transfer, 10 minutes, the ticket stored as a hash; the owner's access is checked at use and before an upload is saved; uploads are deleted within 24 h (`PROTOCOL.md` §C).
- Install key and PC registry live in `<data_dir>/support.sqlite3` (the install key is stored there).

## Run the tests

```bash
cd server && python -m pytest          # host (fake recorder; ffmpeg/wixl tests skip); pytest finds src/ itself
# with the real ffmpeg + wixl: inside the image (it has both), see Dockerfile
docker build -f server/Dockerfile -t it-support:<tag> .     # from the repository root
```

`tests/vendor/` holds the tests of `_vendor/`. `tests/fake_daemon.py` is a Python PC daemon (real ed25519 PoP, tiles, exec, files, clipboard) for the relay's tests and
for local smoke. `tests/vectors/*.json` (regenerate with `PYTHONPATH=src python tests/gen_vectors.py`) are the PoP and binary-frame parity
vectors the daemon's Go tests read.

## Local smoke

```bash
cd server && pip install -e .
IT_SUPPORT_INSTANCE_ID=1 IT_SUPPORT_STORAGE_DIR=/tmp/support-dev/storage IT_SUPPORT_DATA_DIR=/tmp/support-dev/data \
IT_SUPPORT_DIST_DIR=/tmp/support-dev/dist IT_SUPPORT_PUBLIC_URL=http://127.0.0.1:8130 \
it-support serve --port 8130
```
Settings come from `IT_SUPPORT_*` env vars and/or a TOML file (`IT_SUPPORT_CONFIG`; env wins; https://abt.nz/it-support/en/docs/configuration/, `deploy/config.example.toml`).
Operators authenticate to `/mcp` with a bearer token. Create one (the token is printed once; the data dir comes from the same settings):

```bash
it-support operators add --name "Ada Operator" --label laptop    # operator + first token
it-support operators token --operator <id> --label ci             # another token
it-support operators list                                          # no secrets
it-support operators revoke --token-id <id>                        # or: --operator <id> to disable the operator, --grant-id <id> to end one OAuth grant
```
Send it as `Authorization: Bearer its_...`.

Release signing key for daemon self-update (every operator makes their own; https://abt.nz/it-support/en/docs/releases/):

```bash
it-support keys init --out ~/support-release-key        # release-signing.key (0600) + release-signing.pub; prints the public key
it-support keys show --private ~/support-release-key/release-signing.key   # print the public key again
```

### Connecting agents, OAuth, reverse proxy

https://abt.nz/it-support/en/docs/operators-and-tokens/ (bearer tokens, revocation), https://abt.nz/it-support/en/docs/mcp-clients/ (the built-in OAuth 2.1 server for claude.ai and Claude Desktop connectors) and
https://abt.nz/it-support/en/docs/deploy/ (reverse proxy, public paths, `trusted_proxies`, `mcp_allowed_networks`, backups) describe these; every setting
is in https://abt.nz/it-support/en/docs/configuration/. The quick-support notice goes to an optional webhook (https://abt.nz/it-support/en/docs/notifications/).

## Not covered by these tests

The Windows daemon itself, a real reverse proxy in front of the relay, and the installation of the MSI on Windows.
