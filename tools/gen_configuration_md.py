#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Print the "Configuration reference" page from the relay's settings (server/src/it_support/config.py) and the comments of
deploy/config.example.toml, so the three cannot drift apart.

    python tools/gen_configuration_md.py            # the page (front matter and Markdown body) on stdout
    python tools/gen_configuration_md.py --check    # generate and discard: exit 0 when generation succeeds, 1 on error

The page is not kept in the repository. When settings change, the agent regenerates it and writes the output to the books
page "configuration" with session_docs (served at https://abt.nz/it-support/en/docs/configuration/).

The meaning of a setting is the comment block above its line in deploy/config.example.toml; its type, default and
environment variable come from the Settings dataclass. A setting that is in no section below, or a key of the example
file that is not a setting, is an error (exit status 1): add it to SECTIONS."""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import fields
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server" / "src"))

from it_support.config import ENV_PREFIX, Settings, _SETTING_KINDS  # noqa: E402

EXAMPLE = ROOT / "deploy" / "config.example.toml"

SECTIONS: list[tuple[str, str, list[str]]] = [
    ("Identity and addresses", "", ["instance_id", "public_url", "web_base"]),
    ("Directories and external programs", "", ["data_dir", "storage_dir", "journal_dir", "recordings_dir", "dist_dir", "release_pubkeys", "viewer_dir", "wxs_path", "ffmpeg", "wixl", "ocr_lang"]),
    ("Who may connect", "See https://abt.nz/it-support/en/docs/operators-and-tokens/ and https://abt.nz/it-support/en/docs/deploy/.",
     ["mcp_allowed_networks", "trusted_proxies", "oauth_register_per_hour", "oauth_login_fail_per_10min", "oauth_max_clients"]),
    ("Gateway identity", "See https://abt.nz/it-support/en/docs/operators-and-tokens/, \"Gateway identity\".",
     ["auth_modes", "identity_pubkeys", "identity_stream_max_s", "identity_skew_s", "identity_token_skew_s", "identity_store_max", "pool_notice_max_per_hour"]),
    ("Admin API", "See https://abt.nz/it-support/en/docs/operators-and-tokens/, \"Admin API\".", ["admin_token_sha256", "admin_allowed_networks"]),
    ("Notices", "See https://abt.nz/it-support/en/docs/notifications/.", ["notify_webhook_url", "notify_webhook_secret"]),
    ("Support bot", "See https://abt.nz/it-support/en/docs/notifications/, \"Support bot\".", ["bot_token"]),
    ("Brand", "The names of the MSI and the downloads; a rebranded daemon needs the same values (https://abt.nz/it-support/en/docs/branding/).",
     ["brand_product", "brand_manufacturer", "brand_service", "brand_exe", "brand_upgrade_code", "brand_registry_key",
      "brand_service_component_guid", "brand_enroll_component_guid"]),
    ("Consent", "See https://abt.nz/it-support/en/docs/security/.", ["require_consent"]),
    ("Session timing", "", ["heartbeat_s", "dead_after_s", "hello_timeout_s", "proof_timeout_s", "consent_timeout_s", "open_wait_s", "idle_s", "hold_max_s",
                            "max_session_s", "stream_start_s", "ticket_ttl_s", "link_reuse_window_s", "installer_ticket_ttl_s"]),
    ("Quick support", "One-shot EXE for a PC without the service (`PROTOCOL.md`, \"Quick support\").",
     ["quick_ticket_ttl_s", "quick_max_pending", "quick_max_downloads", "quick_orphan_s"]),
    ("MCP push", "Sessions and the SSE stream of `GET /mcp` (`PROTOCOL.md` §H, \"MCP transport\"; proxy settings in https://abt.nz/it-support/en/docs/deploy/).",
     ["mcp_session_ttl_s", "mcp_sessions_per_operator", "mcp_event_buffer", "mcp_sse_ping_s"]),
    ("Background jobs", "Long-running `support_exec background=true` commands (`PROTOCOL.md` §A \"Background jobs\").",
     ["job_default_timeout_s", "job_max_timeout_s", "job_max_per_session"]),
    ("Support requests", "Messages that PC users write to support from the tray icon (`PROTOCOL.md`, \"Support requests (PC user <-> support)\").",
     ["request_ring", "request_rate_per_min", "request_reply_rate_per_min", "request_max_open_per_pc", "request_idle_close_s", "request_retention_days", "requests_autosubscribe"]),
    ("Limits, recording and operations", "", ["max_tunnels", "max_preauth", "enroll_per_min", "enroll_new_per_day", "handshake_per_min", "enroll_bad_key_per_10min",
                                              "min_free_mb", "recorder_interval_s", "recorder_keepalive_s",
                                              "recorder_max_mpixels", "recording_max_mb", "quick_recording_max_mb", "op_timeout_s", "file_max_bytes", "file_links", "watchdog_s"]),
]

TYPE_NAMES = {"str": "string", "Path": "path", "float": "number", "int": "integer", "networks": "CIDR list", "bool": "boolean"}
SPECIAL_DEFAULTS = {
    "viewer_dir": "the copy packaged with the relay",
    "open_wait_s": "`consent_timeout_s` + 30",
    "quick_recording_max_mb": "`4096`, or `recording_max_mb` when smaller",
    "brand_registry_key": "empty (= `brand_product`)",
    "brand_service_component_guid": "empty (derived from `brand_upgrade_code`)",
    "brand_enroll_component_guid": "empty (derived from `brand_upgrade_code`)",
}

TITLE = "Configuration reference"
DESCRIPTION = "Every relay setting with its environment variable, type, default and meaning, and how settings are read from the environment and a TOML file."
FRONT_MATTER = f"---\ntitle: {json.dumps(TITLE)}\ndescription: {json.dumps(DESCRIPTION)}\n---\n"

HEADER = FRONT_MATTER + """
The relay reads its settings once, at start. Sources, later ones win: the built-in defaults, then an optional TOML file
(its path in `IT_SUPPORT_CONFIG`; `deploy/config.example.toml` is a complete example with every default), then
environment variables. Every setting is also an environment variable named `IT_SUPPORT_` plus the setting name in upper
case (`public_url` is `IT_SUPPORT_PUBLIC_URL`). An empty environment variable counts as unset.

- An unknown key in the file, an unreadable file or a value of the wrong kind stops the relay at start with a message naming the setting.
  (`bot_url` and `brand_state_dir`, settings of earlier versions, are ignored with a warning.)
- A CIDR list is a comma-separated string in the environment (`10.0.0.0/8,192.0.2.7`) and a string or an array of strings in the file.
  A bare address is a single host. An empty value means none.
- `public_url` and `web_base` lose a trailing `/`.
- Fixed limits that are not settings: at most 3 operators on one PC at once, and quick support is refused while the published
  release is older than the gate in `config.py` (`QUICK_MIN_RELEASE`).

The only setting you must provide is `public_url`.
"""


def example_comments() -> dict[str, str]:
    """Setting name -> the comment block above it in deploy/config.example.toml (a blank line ends a block)."""
    out: dict[str, str] = {}
    block: list[str] = []
    for raw in EXAMPLE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            block = []
        elif line.startswith("#"):
            text = line[1:].strip()
            m = re.fullmatch(r"([a-z0-9_]+) = .*", text)
            if m and m.group(1) in _SETTING_KINDS:
                out[m.group(1)] = " ".join(block)
                block = []
            else:
                block.append(text)
        else:
            m = re.match(r"([a-z0-9_]+) = ", line)
            if not m:
                raise SystemExit(f"{EXAMPLE}: cannot parse {raw!r}")
            out[m.group(1)] = " ".join(block)
            block = []
    return out


def default_text(name: str, default: object) -> str:
    if name in SPECIAL_DEFAULTS:
        return SPECIAL_DEFAULTS[name]
    if isinstance(default, bool):
        return f"`{str(default).lower()}`"
    if isinstance(default, tuple):
        return "empty"
    if isinstance(default, str):
        return f"`{default}`" if default else "empty"
    if isinstance(default, float):
        return f"`{default:g}`"
    return f"`{default}`"


def render() -> str:
    comments = example_comments()
    defaults = {f.name: f.default for f in fields(Settings) if f.name != "extra"}
    listed = [n for _, _, names in SECTIONS for n in names]
    missing = sorted(set(_SETTING_KINDS) - set(listed))
    unknown = sorted(set(listed) - set(_SETTING_KINDS))
    undocumented = sorted(n for n in _SETTING_KINDS if not comments.get(n))
    stray = sorted(set(comments) - set(_SETTING_KINDS))
    if missing or unknown or undocumented or stray or len(listed) != len(set(listed)):
        raise SystemExit(f"settings not in SECTIONS: {missing}; not settings: {unknown}; no comment in {EXAMPLE.name}: {undocumented}; example keys that are not settings: {stray}; or a duplicate")
    parts = [HEADER]
    for title, intro, names in SECTIONS:
        parts.append(f"\n## {title}\n")
        if intro:
            parts.append(intro + "\n")
        parts.append("| Setting | Environment variable | Type | Default | Meaning |\n|---|---|---|---|---|")
        for n in names:
            meaning = comments[n].replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")
            parts.append(f"| `{n}` | `{ENV_PREFIX + n.upper()}` | {TYPE_NAMES[_SETTING_KINDS[n]]} | {default_text(n, defaults[n])} | {meaning} |")
    parts.append("")
    return "\n".join(parts).replace("\n\n\n", "\n\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="generate and discard the page: exit 0 only when generation succeeds")
    args = ap.parse_args()
    text = render()  # exits non-zero on a setting that is in no section, an example key that is not a setting, or a missing comment
    if not args.check:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
