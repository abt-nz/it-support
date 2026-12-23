# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Step 8: packaging and public documentation. The image runs `it-support serve`, the deploy files name the paths and settings the
code has, the configuration reference page is generated from the code (it is printed by tools/gen_configuration_md.py and published
with the books; the user documentation is no longer in this repository), and the public documents carry no internal references."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from it_support import cli, wsguard
from docs_helpers import load_generator
from it_support.config import Settings

ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DOCS = ["README.md", "PROTOCOL.md", "CLAUDE.md", "server/README.md", "daemon/README.md",
               "deploy/docker-compose.yml", "deploy/Caddyfile.example", "deploy/.env.example", "deploy/config.example.toml", "server/Dockerfile"]
# Wire constants and the module path are not internal references (PROTOCOL.md fixes them).
ALLOWED = (# the Glama listing of the server (README badge)
           "glama.ai/mcp/servers/abt-nz/it-support",
           "abt-support-pop-v1", "ABTQK1", "github.com/abt-nz/it-support", "InstallKey",
           # the public documentation site
           "abt.nz/it-support",
           # the server's name in the MCP Registry
           "io.github.abt-nz/it-support",
           # the public page of sessions
           "abt.nz/sessions/en/",
           # gateway identity wire constants (the "Gateway identity" section of the operators-and-tokens page)
           "X-ABT-", "abt-gw-sig/1", "abt-id-tok/1")
DOCS_URL = "https://abt.nz/it-support/en/docs/"
# The user documentation moved to the books; only these files are left in docs/.
DELETED_DOCS = ("auth", "branding", "configuration", "deploy", "pools", "release", "webhook")
DOC_PAGES = ("index", "getting-started", "deploy", "install-agent", "branding", "releases", "mcp-clients", "operators-and-tokens", "pools",
             "notifications", "security", "licensing", "configuration")
INTERNAL = re.compile(r"\bled_[0-9a-f]{6,}|\bITEM[ -]?\d|\bTrack [A-E]\b|design §|design section|runbook|\bcorp\b|abt|[А-Яа-я]|\btenant|\bvault\b", re.I)
PUBLIC_PATHS = ["/tunnel", "/enroll", "/dist", "/view", "/viewer/ws", "/mcp", "/oauth", "/.well-known"]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_serve_passes_host_port_and_ws_flags(monkeypatch):
    configs = []
    import uvicorn

    monkeypatch.setattr(uvicorn.Server, "run", lambda self, *a, **kw: configs.append(self.config))
    cli.main(["serve", "--host", "127.0.0.1", "--port", "9001"])
    (c,) = configs
    assert c.app == "it_support.app:app"
    # the small WebSocket limit on the relay's own protocol class, which raises it at the login
    assert (c.host, c.port, c.ws_max_size, c.ws_per_message_deflate, c.proxy_headers) == ("127.0.0.1", 9001, 64 * 1024, False, False)
    assert c.ws is wsguard.RelayWebSocketProtocol
    # an open MCP SSE stream must not hold a stop forever (uvicorn waits for open responses)
    assert c.timeout_graceful_shutdown == cli.GRACEFUL_SHUTDOWN_S == 5


def test_serve_defaults_match_the_image(monkeypatch):
    configs = []
    import uvicorn

    monkeypatch.setattr(uvicorn.Server, "run", lambda self, *a, **kw: configs.append(self.config))
    cli.main(["serve"])
    assert configs[0].host == "0.0.0.0" and configs[0].port == 8130


def test_dockerfile():
    d = read("server/Dockerfile")
    assert 'CMD ["it-support", "serve"]' in d
    # the image installs exactly what uv.lock pins (hash-checked), then the package without dependencies
    assert "pip install --no-cache-dir --require-hashes -r /app/server/requirements.lock.txt" in d
    assert "pip install --no-cache-dir --no-deps /app/server" in d
    assert d.index("requirements.lock.txt") < d.index("--no-deps /app/server")
    assert re.search(r"^USER itsupport$", d, re.M) and "useradd" in d and "--uid 10001" in d
    assert re.search(r"^HEALTHCHECK .*\\\n\s+CMD .*/healthz", d, re.M)
    assert 'VOLUME ["/var/lib/it-support/data", "/var/lib/it-support/storage", "/var/lib/it-support/dist"]' in d
    assert "ffmpeg wixl msitools" in d and "COPY installer /app/installer" in d
    assert d.index("RUN printf") < d.index("USER itsupport")  # the stamp is written as root, before the switch
    assert (ROOT / ".dockerignore").is_file()


def test_compose_env_and_proxy_files():
    c = read("deploy/docker-compose.yml")
    for vol in ("/var/lib/it-support/data", "/var/lib/it-support/storage", "/var/lib/it-support/dist"):
        assert vol in c
    assert "env_file: .env" in c and "dockerfile: server/Dockerfile" in c and "context: .." in c
    env = read("deploy/.env.example")
    assert "IT_SUPPORT_PUBLIC_URL=https://support.example.com" in env and "IT_SUPPORT_TRUSTED_PROXIES=" in env
    # every IT_SUPPORT_* name in the example environment is a real setting (or the config file pointer)
    names = set(re.findall(r"^#?\s*IT_SUPPORT_([A-Z0-9_]+)=", env, re.M))
    assert names and all(n.lower() in Settings.__dataclass_fields__ for n in names)
    caddy = read("deploy/Caddyfile.example")
    assert "support.example.com" in caddy and "reverse_proxy" in caddy and "X-Forwarded-For" in caddy
    for p in PUBLIC_PATHS:
        assert p in caddy


def test_example_toml_holds_the_defaults():
    env = {"IT_SUPPORT_CONFIG": str(ROOT / "deploy" / "config.example.toml")}
    assert Settings.from_env(env) == Settings.from_env({}), "deploy/config.example.toml must list the built-in defaults"


def test_configuration_page_is_generated_from_the_code():
    gen = load_generator()
    text = gen.render()
    for name in Settings.__dataclass_fields__:
        if name != "extra":
            assert f"`IT_SUPPORT_{name.upper()}`" in text, name
    # front matter: exactly title and description, JSON-quoted, then the body without an H1 that repeats the title
    head, sep, body = text.partition("\n---\n")
    lines = head.split("\n")
    assert lines[0] == "---" and len(lines) == 3 and sep
    assert lines[1].startswith("title: ") and json.loads(lines[1][len("title: "):]) == "Configuration reference"
    assert lines[2].startswith("description: ") and json.loads(lines[2][len("description: "):])
    assert not re.search(r"^# ", body, re.M)


def test_generator_prints_the_page_and_check_succeeds():
    script = str(ROOT / "tools" / "gen_configuration_md.py")
    printed = subprocess.run([sys.executable, script], capture_output=True, text=True, timeout=120)
    assert printed.returncode == 0 and printed.stdout.startswith('---\ntitle: "Configuration reference"\ndescription: "')
    checked = subprocess.run([sys.executable, script, "--check"], capture_output=True, text=True, timeout=120)
    assert checked.returncode == 0 and checked.stdout == ""
    assert not (ROOT / "docs" / "configuration.md").exists()  # nothing is written to the repository


def test_generator_fails_on_a_setting_that_is_in_no_section(monkeypatch):
    gen = load_generator()
    monkeypatch.setattr(gen, "SECTIONS", [(title, intro, [n for n in names if n != "public_url"]) for title, intro, names in gen.SECTIONS])
    with pytest.raises(SystemExit) as e:
        gen.render()
    assert "public_url" in str(e.value)


def test_generator_fails_on_a_section_entry_that_is_not_a_setting(monkeypatch):
    gen = load_generator()
    monkeypatch.setattr(gen, "SECTIONS", [*gen.SECTIONS, ("Extra", "", ["no_such_setting"])])
    with pytest.raises(SystemExit) as e:
        gen.render()
    assert "no_such_setting" in str(e.value)


def test_generator_fails_on_an_example_key_that_is_not_a_setting(monkeypatch):
    gen = load_generator()
    real = gen.example_comments
    monkeypatch.setattr(gen, "example_comments", lambda: {**real(), "no_such_key": "x"})
    with pytest.raises(SystemExit) as e:
        gen.render()
    assert "no_such_key" in str(e.value)


def test_the_deleted_docs_are_gone_and_nothing_points_at_them():
    assert (ROOT / "docs" / "ci.md").is_file()
    assert not [n for n in DELETED_DOCS if (ROOT / "docs" / f"{n}.md").exists()]
    pat = re.compile("|".join(re.escape(f"docs/{n}.md") for n in DELETED_DOCS))
    listing = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True, timeout=60)
    assert listing.returncode == 0
    hits = []
    for rel in filter(None, listing.stdout.decode().split("\0")):
        f = ROOT / rel
        if not f.is_file() or f.is_symlink() or f.resolve() == Path(__file__).resolve():
            continue
        try:
            if pat.search(f.read_text(encoding="utf-8")):
                hits.append(rel)
        except (UnicodeDecodeError, OSError):
            continue
    assert not hits, hits


def test_claude_md_mentions_session_docs():
    assert "session_docs" in read("CLAUDE.md")


@pytest.mark.parametrize("rel", PUBLIC_DOCS)
def test_no_internal_references(rel):
    text = read(rel)
    for token in ALLOWED:
        text = text.replace(token, "")
    hit = INTERNAL.search(text)
    assert hit is None, f"{rel}: internal reference {hit.group(0)!r}"


def test_readme_quickstart():
    r = read("README.md")
    assert 'claude mcp add --transport http it-support https://support.example.com/mcp --header "Authorization: Bearer its_..."' in r
    assert "AGPL-3.0" in r and "(COMMERCIAL.md)" in r
    # the documentation section links the public pages, not files of the repository
    assert "## Documentation" in r and r.index("## Documentation") < r.index("## Security model")
    assert DOCS_URL in r
    for page in ("getting-started", "deploy", "install-agent", "mcp-clients", "security"):
        assert f"{DOCS_URL}{page}/" in r, page
    for page in re.findall(re.escape(DOCS_URL) + r"([a-z-]+)/", "\n".join(read(rel) for rel in PUBLIC_DOCS)):
        assert page in DOC_PAGES, page
    assert "it-support operators add" in r and "tools/publish.sh" in r and "docker compose up" in r
