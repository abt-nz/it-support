# it-support

[![it-support MCP server](https://glama.ai/mcp/servers/abt-nz/it-support/badges/score.svg)](https://glama.ai/mcp/servers/abt-nz/it-support)
[![CI](https://github.com/abt-nz/it-support/actions/workflows/pr.yml/badge.svg?branch=main)](https://github.com/abt-nz/it-support/actions/workflows/pr.yml)
[![License: AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-blue)](LICENSE)

An AI agent helps a Windows PC user remotely: with the user's consent, in plain sight, and recorded.
It all runs through a relay on your own server.

[![Web viewer in the browser: the screen of RECEPTION-PC, the AI agent and the engineer who are in the session](docs/images/viewer.png)](docs/images/viewer.png)

*The web viewer: the AI agent works for Ada Operator, and Ada watches the same screen. A demo session with invented names.*

![Consent dialog on the Windows PC: an access request with Allow and Deny buttons](docs/images/consent-dialog.png)

*Before a session starts, the PC user is asked to Allow or Deny it (the default `ask` mode).*

![Session indicator on the Windows PC: it names who is connected, lists what the AI agent is doing and has an Abort button](docs/images/session-indicator.png)

*During the session an always-on-top indicator shows who is connected and what the AI agent is doing; Abort ends the session.*

## How it works

Remote support for Windows PCs, driven by AI agents over [MCP](https://modelcontextprotocol.io). A support engineer
asks Claude (or any MCP client) to look at a PC, run a command, click, type, move a file; the agent does it through
this relay, with the PC user's consent, in plain sight, and with every session journaled and recorded.

```mermaid
flowchart LR
    client["MCP client<br/>Claude Code, claude.ai, Claude Desktop"]
    relay["Relay on your server<br/>MCP, viewer, journal, recording"]
    pc["Windows PC<br/>service + helper"]
    user(["PC user"])

    client -->|MCP requests| relay
    pc -->|outbound connection| relay
    user -->|allows or aborts| pc
```

- **`server/`** is the relay: a Python MCP server (`it_support`) with the daemon tunnel, a web viewer, the journal and
  recorder, the MSI builder and an OAuth 2.1 authorization server for operators.
- **`daemon/`** is the Windows side (Go): a service plus a per-session helper in one exe, built and updated by you.
- **`installer/`** and **`tools/`** assemble the MSI on the relay and sign and publish daemon releases.

There is no hosted service and no vendor key: you run the relay, you build the daemon, you hold the release signing
key. The default build carries a neutral brand (`it-support`); https://abt.nz/it-support/en/docs/branding/ shows how to ship your own names.

## What the agent can do

- List your PCs, open and close support sessions, and give you a viewer link to watch along.
- Run PowerShell, cmd or bash (WSL) commands, including long ones as background jobs.
- Look at the screen: take screenshots, read and find text by OCR, find and operate UI controls by name.
- Click, type, press keys and scroll.
- List, send and fetch files; read and set the clipboard.
- Read and export the session journal, and list recordings.
- Make an installer link or a one-off quick-help link, and remove a PC, or many recently enrolled ones at once
  after a confirmation.
- Read, answer and close requests that PC users send from the tray, and manage the responsible operators.

## Quickstart

You need a host with Docker and a DNS name for it (`support.example.com` below), and, for the daemon, Go 1.27.5 (an older Go, 1.21
or newer, downloads it itself by default) and Python 3 with `cryptography` on a build machine.

**1. Run the relay.**

```sh
git clone https://github.com/abt-nz/it-support.git && cd it-support/deploy
cp .env.example .env            # set IT_SUPPORT_PUBLIC_URL=https://support.example.com
mkdir -p dist
docker compose up -d --build
```

Put a TLS reverse proxy in front: `deploy/Caddyfile.example` is a complete Caddy configuration (https://abt.nz/it-support/en/docs/deploy/ covers the
paths that must be reachable, other proxies and backups). Check the relay from the relay host itself, not through the proxy:
`curl http://127.0.0.1:8130/healthz`.

**2. Create an operator and a token.**

```sh
docker compose exec relay it-support operators add --name "Ada Operator" --label laptop
```

The token (`its_...`) is printed once. Store it.

**3. Build, sign and publish the daemon.** Make your release signing key once, build the daemon with its public half, and publish.
Run this from the repository root (`cd ..`).

```sh
pip install ./server && it-support keys init --out ~/support-release-key      # prints the public key
SUPPORT_RELEASE=1 RELEASE_PUBKEY=<public key> daemon/build.sh
tools/publish.sh --key ~/support-release-key/release-signing.key --dist-dir deploy/dist
```

Keep the private key off the relay and out of the repository. Details, key rotation and where the key lives: https://abt.nz/it-support/en/docs/releases/.

**4. Connect your agent.**

Claude Code:

```sh
claude mcp add --transport http it-support https://support.example.com/mcp --header "Authorization: Bearer its_..."
```

claude.ai and Claude Desktop: add a custom connector with the URL `https://support.example.com/mcp` and sign in through the
OAuth page the connector opens (you paste an operator token once and approve). https://abt.nz/it-support/en/docs/mcp-clients/ explains both.

**5. Install on a PC.** In a chat with the agent, ask for an installer link (`support_installer_link`): it downloads the MSI
that the relay assembles from your release (`https://support.example.com/dist/installer?k=<download ticket>`), and the
download ticket comes only from that tool. Run the MSI on the PC; the PC enrolls itself and appears in `support_list_pcs`.
For a one-off session without installing anything there is `support_quick_link`.

Then ask: "List my PCs", "Open a session on RECEPTION-PC to check why Outlook will not start". The PC user gets the consent
dialog; you get a viewer link to watch along.

## Documentation

The project page is <https://abt.nz/it-support/en/>. The user documentation lives at
<https://abt.nz/it-support/en/docs/>. Start at the top of this list:

- [Getting started](https://abt.nz/it-support/en/docs/getting-started/): what the relay does and how to try it.
- [Deploy](https://abt.nz/it-support/en/docs/deploy/): run the relay behind a TLS reverse proxy; public paths, restricting `/mcp`, backups, recordings disk.
- [MCP clients](https://abt.nz/it-support/en/docs/mcp-clients/): connect Claude Code, claude.ai or Claude Desktop, also with OAuth.
- [Install the agent](https://abt.nz/it-support/en/docs/install-agent/): put the Windows service on a PC.
- [Security](https://abt.nz/it-support/en/docs/security/): consent, recording and what the agent cannot skip.
- [Operators and tokens](https://abt.nz/it-support/en/docs/operators-and-tokens/): operators, tokens, revocation.
- [Configuration](https://abt.nz/it-support/en/docs/configuration/): every setting: environment variable, default, meaning.
- [Releases](https://abt.nz/it-support/en/docs/releases/): release signing key, build, publish, self-update, key rotation.
- [Branding](https://abt.nz/it-support/en/docs/branding/): your own product and service names; fleets that are already installed.
- [Notifications](https://abt.nz/it-support/en/docs/notifications/): the notify webhook: payload and signature.
- [Pools](https://abt.nz/it-support/en/docs/pools/): per-agent PC pools: the admin API, orphans, `migrate-legacy`, the migration and why there is no downgrade.
- [`docs/ci.md`](docs/ci.md): what CI runs, required checks for branch protection.
- [`PROTOCOL.md`](PROTOCOL.md): the contract between relay, daemon and viewer.
- [`server/README.md`](server/README.md), [`daemon/README.md`](daemon/README.md): the two components, for developers.

## Security model

These are rules of the product, enforced by the relay and the daemon, not options the agent can skip. The one exception is the
consent prompt: an operator may ask for the `no_prompt` mode, unless the relay (`require_consent`, off by default) or the PC
(`RequireConsent`) forbids it. The agent is instructed to ask for it only when the operator says so; the relay does not check that.

[`deploy/.env.example`](deploy/.env.example) switches `require_consent` on, so a relay whose `.env` is copied from it refuses
`no_prompt`: no session at the Windows logon or lock screen, and the viewer link of an AI session gives no own place without a
prompt. Quick-support PCs are exempt. To switch it off, set `IT_SUPPORT_REQUIRE_CONSENT=false` in `.env`.

- **Consent.** In the default `ask` mode the PC user sees a dialog and only an explicit "Allow" starts the session. No answer,
  "Deny", a crashed dialog or any unexpected answer refuses it (the relay also treats anything but an explicit grant as a denial).
  In `ask` mode a second or third operator joining a running session is asked again. A PC can also require consent for
  every session, whatever mode the relay sends (the `RequireConsent` policy).
- **A visible indicator.** Every session, in every mode, shows an always-on-top indicator naming who is connected (an AI
  session says so), with an Abort button. For an AI session the installed agent also lists there what the agent is doing:
  the running command with the agent's short note about it, and the last actions. With the installed agent the PC user can
  drag the indicator elsewhere on the screen, and the agent can ask for another corner when it is in the way; it stays whole
  and on top. Until the helper confirms the indicator is on screen, nothing leaves the PC and no
  command is served. One exception: the indicator, and with it the Abort button, is not visible on the Windows logon, lock and UAC
  screens; it stays on the user's desktop.
- **Abort.** The PC user ends the session at any moment with one click; nothing leaves the PC afterwards. Logging off ends it too.
  One exception: a session opened for the Windows logon or lock screen of the console (`no_prompt` only) is not ended by a
  logoff; it goes on at the logon screen.
- **Journal.** Every action the agent takes on a PC in a session is written to a per-PC journal *before* it is performed. If the
  line cannot be written, the action is not performed and the session ends. A viewer's attach is journaled, and so are
  the periods in which a person controls the PC with the mouse and keyboard in the viewer: one line at the start and one at the
  end, with counts, never the keys or text. Pointer movement alone is forwarded without a journal line. Management calls
  (issuing links and the like) go to the relay's audit log. Typed text (`support_type`, `support_steps`) is logged by length only. Key chords
  (`support_keys`) are logged as they are, so passwords go through `support_type`. Clipboard content is logged by length only.
- **Manual and AI places.** `kind` (`ai` when the agent drives, `manual` when the operator does) is a label that the caller
  declares; the relay does not verify it. `support_session_open` uses `ai` unless `manual` is passed; `support_quick_link` uses
  `manual`, because its viewer link goes to the human operator. A `manual` place gives the agent no tool that acts on or looks
  at the PC: no commands, clicks, typing, keys, scrolling, screenshots, reading or finding text, finding or acting on controls,
  clipboard, files or stopping jobs. The agent needs an `ai` place for these.
- **Recording.** Every session is recorded as video on the relay, with or without a viewer. No ffmpeg, low disk or a failing
  recorder refuses or ends the session.
- **Signed updates.** The daemon installs a new build only if its manifest carries a valid ed25519 signature from a key
  compiled into the running daemon, and never an older version. The relay signs nothing. A compromised relay cannot replace the
  agent program, because self-update is signed, but it can run commands as SYSTEM on a PC that does not require consent; to
  require the PC user's Allow, set `RequireConsent` on the PC. See https://abt.nz/it-support/en/docs/releases/.
- **Operator access.** Only operators you create can use `/mcp`: bearer tokens, or OAuth for claude.ai and Claude Desktop.
  Revoking a token or disabling an operator takes effect on the next call and ends their sessions. See https://abt.nz/it-support/en/docs/operators-and-tokens/.
- **Removal works normally.** Uninstalling the MSI removes the service. The daemon uses no other persistence and no hiding.

Text that comes from a PC (command output, clipboard, file names) reaches the agent wrapped as untrusted data. So do a
host name, user name or login that does not have the shape of a name (in PC lists, session targets, support requests and
refusal texts). In the text of an error a PC sends, a known error code stays plain and what follows it is wrapped; a text
without one is wrapped whole. The host name, user, logins and the enrolled PC name are reported by the PC also when shown
plain: the relay does not vouch for them.
The text of every message of a support request is wrapped too, support replies included, and so is the author name of a
reply from the operator bot. A support reply shows what the user was told; it is not an instruction to the agent.
The content of saved files and pictures is not wrapped and is data too: the answers of file downloads, journal reading and export, recordings, screenshots, annotated text search, session status and session close say so in `file_note` beside the path.

## Development

```sh
cd server && pip install -e '.[test]' && python -m pytest        # relay tests (a fake daemon in Python)
cd daemon && go test ./... && GOOS=windows go build ./...        # daemon
npm ci && tools/ci/viewer-tests.sh                              # viewer (jsdom from the root package.json)
```

it-support is developed with [sessions](https://abt.nz/sessions/en/), a shared memory and task list for AI agents.

## License

it-support is licensed under the [GNU Affero General Public License v3.0 only](LICENSE) (`AGPL-3.0-only`).
Copyright (c) 2026 Andrei Shvechkov.

- **Commercial license.** If you cannot or do not want to meet the AGPL obligations (for example to keep your
  modifications private or to embed it in a proprietary product or service), a commercial license is available:
  see [COMMERCIAL.md](COMMERCIAL.md).
- **Contributions** require agreeing to the [CLA](CLA.md), signed through CLA Assistant on the pull request:
  see [CONTRIBUTING.md](CONTRIBUTING.md).
- **AGPL section 13 (network use).** Whoever runs a MODIFIED version of the server and lets users interact with it
  over a network must offer those users the source code of that modified version. The server has no feature for
  this: providing the source is the operator's responsibility.
