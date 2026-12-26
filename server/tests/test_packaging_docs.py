# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Step 8: packaging and public documentation. The image runs `it-support serve`, the deploy files name the paths and settings the
code has, the configuration reference page is generated from the code (it is printed by tools/gen_configuration_md.py and published
with the books; the user documentation is no longer in this repository), and the public documents carry no internal references."""
from __future__ import annotations

import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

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
    # the build stage makes the wheel with the hash-checked build requirements; the relay stage installs exactly what uv.lock
    # pins (hash-checked, its own layer before the source), then that wheel without dependencies and without an index
    stages = {s.name: "\n".join(s.lines) for s in dockerfile_stages(d)}
    build, relay = stages["build"], stages["relay"]
    assert "pip install --no-cache-dir --require-hashes -r /app/server/requirements-build.lock.txt" in build
    assert "pip wheel --no-cache-dir --no-deps --no-build-isolation" in build
    assert "apt-get" not in build and "apt-get" not in stages["base"]
    runtime = "pip install --no-cache-dir --require-hashes -r /app/server/requirements.lock.txt"
    wheel = re.search(r"pip install --no-cache-dir --no-deps --no-index \S+\.whl", relay)
    assert runtime in relay and wheel and relay.index(runtime) < relay.index("COPY --from=build") < wheel.start()
    assert "server/src" not in relay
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


def test_the_env_example_trusts_exactly_the_gateway_pinned_in_the_compose_file():
    compose = yaml.safe_load(read("deploy/docker-compose.yml"))
    (pinned,) = compose["networks"]["default"]["ipam"]["config"]
    subnet, gateway = ipaddress.ip_network(pinned["subnet"]), ipaddress.ip_address(pinned["gateway"])
    assert gateway in subnet and gateway not in (subnet.network_address, subnet.broadcast_address)
    # inside the range an older .env trusts: an installation that is updated keeps working
    assert subnet.subnet_of(ipaddress.ip_network("172.16.0.0/12"))
    values = re.findall(r"^IT_SUPPORT_TRUSTED_PROXIES=(.*)$", read("deploy/.env.example"), re.M)
    assert values == [f"{gateway}/32"]
    settings = Settings.from_env({"IT_SUPPORT_TRUSTED_PROXIES": values[0]})
    assert settings.trusted_proxies == (ipaddress.ip_network(f"{gateway}/32"),)
    # the relay is on that default network, and its port is reachable from this host only
    relay = compose["services"]["relay"]
    assert "networks" not in relay and "network_mode" not in relay
    assert relay["ports"] == ["127.0.0.1:8130:8130"]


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


# ---- pinned build inputs ------------------------------------------------------------------------------------------
# Static checks over text: each function returns the list of what is wrong, so a mutated text proves that it can fail.

PINNED_REF = re.compile(r"[^\s@$]+@sha256:[0-9a-f]{64}")
BUILD_LOCK = "server/requirements-build.lock.txt"


class Stage:
    def __init__(self, ref: str, name: str):
        self.ref, self.name, self.lines = ref, name, []


def logical_lines(text: str) -> list[str]:
    """Without comment and blank lines, backslash continuations joined."""
    kept = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    joined = re.sub(r"\\[ \t]*\n[ \t]*", " ", "\n".join(kept))
    return [line.strip() for line in joined.split("\n")]


def dockerfile_stages(text: str) -> list[Stage]:
    stages: list[Stage] = []
    for line in logical_lines(text):
        m = re.match(r"(?i)FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?$", line)
        if m:
            stages.append(Stage(m.group(1), m.group(2) or ""))
        elif stages:
            stages[-1].lines.append(line)
    return stages


def base_reference(text: str) -> str:
    stages = dockerfile_stages(text)
    return stages[0].ref if stages else ""


def base_problems(text: str) -> list[str]:
    stages = dockerfile_stages(text)
    if not stages:
        return ["no FROM"]
    bad = []
    if not logical_lines(text)[0].upper().startswith("FROM "):
        bad.append("an instruction before the first FROM")
    first = stages[0]
    if first.name != "base" or not PINNED_REF.fullmatch(first.ref) or not first.ref.startswith("python:3.12-slim@"):
        bad.append(f"the first stage is not the pinned base: {first.ref} AS {first.name}")
    bad += [f"stage {s.name or s.ref} is not based on the pinned base: {s.ref}" for s in stages[1:] if s.ref != "base"]
    names: list[str] = []
    for stage in stages:
        for line in stage.lines:
            for source in re.findall(r"(?:--from=|[ ,]from=)([^\s,]+)", line):
                if source not in names:
                    bad.append(f"--from={source} is not an earlier stage")
        names.append(stage.name)
    return bad


def relay_problems(text: str) -> list[str]:
    stages = dockerfile_stages(text)
    by_name = {s.name: s for s in stages}
    if "relay" not in by_name:
        return ["no relay stage"]
    bad = [] if stages[-1].name == "relay" else ["the relay stage is not the last one"]
    chain, stage = [], by_name["relay"]
    while stage is not None and stage not in chain:
        chain.append(stage)
        stage = by_name.get(stage.ref)
    for line in (line for s in chain for line in s.lines):
        if "setuptools" in line or "requirements-build" in line:
            bad.append(f"setuptools reaches the relay stage: {line}")
        words = line.split()
        if words[0].upper() == "COPY" and any(w.startswith("--from=") for w in words):
            sources = [w for w in words[1:] if not w.startswith("--")][:-1]
            if any(not re.fullmatch(r"/app/wheels(/[^/.][^/]*)?/?", w) for w in sources):
                bad.append(f"the relay stage takes more than the wheel from another stage: {line}")
    return bad


def project_commands(command: str) -> tuple[bool, bool, str]:
    """(installs the hashed build requirements, builds or installs the project, the command) for one shell command."""
    words = [w.strip("\"'[],") for w in command.split()]
    pip = next((i for i, w in enumerate(words) if re.fullmatch(r"(.*/)?pip[0-9.]*", w)), None)
    if pip is None:
        return False, False, command
    verb = next((i for i in range(pip + 1, len(words)) if words[i] in ("install", "wheel")), None)
    if verb is None:
        return False, False, command
    requirements, targets, args = [], [], iter(words[verb + 1:])
    for word in args:
        if word in ("-r", "--requirement"):
            requirements.append(next(args, ""))
        elif word.startswith("--requirement="):
            requirements.append(word.partition("=")[2])
        elif word in ("-w", "--wheel-dir", "-c", "--constraint", "-t", "--target"):
            next(args, "")
        elif word in ("-e", "--editable"):
            continue
        elif not word.startswith("-"):
            targets.append(word)
    hashed = words[verb] == "install" and "--require-hashes" in words and any(r.endswith("requirements-build.lock.txt") for r in requirements)
    project = any(re.fullmatch(r"(\.|(.*/)?server/?)(\[[^\]]*)?", t.rstrip("]")) for t in targets)
    return hashed, project, command


def isolation_problems(commands: list[str], where: str, ready: bool = False) -> tuple[list[str], bool]:
    bad = []
    for command in (c for line in commands for c in re.split(r"&&|\|\||;|\|", line)):
        hashed, project, shown = project_commands(command)
        if project and "--no-build-isolation" not in shown.split():
            bad.append(f"{where}: the project is built with build isolation: {shown.strip()}")
        if project and not ready:
            bad.append(f"{where}: the project is built before the hashed build requirements: {shown.strip()}")
        ready = ready or hashed
    return bad, ready


def dockerfile_isolation_problems(text: str) -> list[str]:
    bad: list[str] = []
    ready: dict[str, bool] = {}
    seen = 0
    for stage in dockerfile_stages(text):
        runs = [line[4:] for line in stage.lines if line.upper().startswith("RUN ")]
        found, ready[stage.name] = isolation_problems(runs, f"stage {stage.name}", ready.get(stage.ref, False))
        bad += found
        seen += sum(project_commands(c)[1] for line in runs for c in re.split(r"&&|;", line))
    return bad if seen else bad + ["the project is not built in any stage"]


def workflow_jobs(text: str) -> dict[str, list[str]]:
    """The shell commands of the `run:` keys of every job, in order (enough YAML for this workflow)."""
    lines = text.partition("\njobs:\n")[2].split("\n")
    jobs: dict[str, list[str]] = {}
    job, i = "", 0
    while i < len(lines):
        line = lines[i]
        i += 1
        head = re.match(r"  ([A-Za-z0-9_-]+):\s*(#.*)?$", line)
        if head:
            job = head.group(1)
            jobs[job] = []
            continue
        run = re.match(r"(\s*(?:- )?)run:\s*(.*)$", line)
        if not run:
            continue
        value, block = run.group(2), []
        if not re.fullmatch(r"[|>][+-]?", value):
            jobs[job] += logical_lines(value)
            continue
        while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > len(run.group(1))):
            block.append(lines[i].strip())
            i += 1
        jobs[job] += logical_lines(" ".join(block) if value.startswith(">") else "\n".join(block))
    return jobs


def workflow_isolation_problems(text: str) -> list[str]:
    jobs = workflow_jobs(text)
    bad = [p for name, commands in jobs.items() for p in isolation_problems(commands, f"job {name}")[0]]
    for name in ("python", "msi"):
        if not any(project_commands(c)[1] for c in jobs.get(name, [])):
            bad.append(f"job {name}: the project install was not found")
    return bad


def build_lock_problems(text: str) -> list[str]:
    bad, names = [], []
    for line in logical_lines(text):
        m = re.fullmatch(r"([A-Za-z0-9._-]+)==[0-9][A-Za-z0-9.+!-]*(?:\s*;[^-]*?)?((?:\s+--hash=sha256:[0-9a-f]{64})*)", line)
        if not m:
            bad.append(f"not an exact version: {line}")
            continue
        names.append(m.group(1).lower())
        if not m.group(2):
            bad.append(f"no hash: {line}")
    if "setuptools" not in names:
        bad.append("no setuptools")
    return bad


def msi_image_problems(script: str, dockerfile: str) -> list[str]:
    base = base_reference(dockerfile)
    default = re.findall(r'^IMAGE="\$\{SUPPORT_MSI_CHECK_IMAGE:-([^}"]*)\}"', script, re.M)
    comment = re.findall(r"^#\s+SUPPORT_MSI_CHECK_IMAGE\s.*\(default (\S+)", script, re.M)
    bad = []
    if default != [base]:
        bad.append(f"the default IMAGE {default} is not the base of the Dockerfile ({base})")
    if comment != [base]:
        bad.append(f"the comment names another default: {comment}")
    return bad


def mutated(text: str, old: str, new: str) -> str:
    assert old in text, f"the sample no longer applies: {old!r}"
    return text.replace(old, new, 1)


def test_every_stage_is_on_the_pinned_base():
    assert base_problems(read("server/Dockerfile")) == []


def test_the_relay_stage_is_last_and_has_no_setuptools():
    assert relay_problems(read("server/Dockerfile")) == []
    assert "setuptools" not in read("server/requirements.lock.txt")


def test_the_project_is_built_without_isolation_after_the_hashed_build_requirements():
    assert dockerfile_isolation_problems(read("server/Dockerfile")) == []
    assert workflow_isolation_problems(read(".github/workflows/pr.yml")) == []


def test_the_build_lock_is_exact_and_hashed():
    assert build_lock_problems(read(BUILD_LOCK)) == []


def test_the_msi_check_uses_the_base_of_the_dockerfile():
    assert msi_image_problems(read("installer/build-msi-check.sh"), read("server/Dockerfile")) == []


DIGEST = "@sha256:"
BUILD_INSTALL = "RUN pip install --no-cache-dir --require-hashes -r /app/server/requirements-build.lock.txt\n"


@pytest.mark.parametrize("change", [
    lambda d: re.sub(r"@sha256:[0-9a-f]{64}", "", d),
    lambda d: re.sub(r"(@sha256:[0-9a-f]{63})[0-9a-f]", r"\1", d),
    lambda d: mutated(d, DIGEST, "@sha1:"),
    lambda d: mutated(d, "FROM base AS build", "FROM python:3.12-slim AS build"),
    lambda d: mutated(d, "FROM base AS relay", f"FROM python:3.12-slim{DIGEST}{'0' * 64} AS relay"),
    lambda d: mutated(d, "FROM base AS relay", "FROM build AS relay"),
    lambda d: mutated(d, "FROM python:", "ARG BASE=python:3.12-slim\nFROM python:"),
    lambda d: mutated(d, "COPY --from=build", "COPY --from=python:3.12-slim"),
], ids=["no-digest", "short-digest", "other-hash", "unpinned-stage", "second-base", "on-build", "arg", "external-copy"])
def test_the_base_check_fails_on(change):
    assert base_problems(change(read("server/Dockerfile")))


@pytest.mark.parametrize("change", [
    lambda d: d + "\nFROM base AS extra\n",
    lambda d: mutated(d, "FROM base AS relay", "FROM base AS other"),
    lambda d: mutated(d, "FROM base AS relay", "FROM build AS relay"),
    lambda d: mutated(d, "WORKDIR /app\n\n# ffmpeg", "WORKDIR /app\nRUN pip install setuptools\n\n# ffmpeg"),
    lambda d: mutated(d, "COPY installer /app/installer", "COPY --from=build /usr/local/lib /usr/local/lib"),
    lambda d: mutated(d, "/app/wheels /app/wheels", "/ /"),
], ids=["not-last", "renamed", "on-build", "installs-setuptools", "copies-site-packages", "copies-all"])
def test_the_relay_check_fails_on(change):
    assert relay_problems(change(read("server/Dockerfile")))


@pytest.mark.parametrize("change", [
    lambda d: mutated(d, " --no-build-isolation", ""),
    lambda d: mutated(d, BUILD_INSTALL, ""),
    lambda d: mutated(mutated(d, BUILD_INSTALL, ""), "/app/wheels /app/server\n", "/app/wheels /app/server\n" + BUILD_INSTALL),
    lambda d: mutated(d, "--require-hashes -r /app/server/requirements-build", "-r /app/server/requirements-build"),
    lambda d: mutated(d, "USER itsupport", "RUN pip install --no-deps /app/server\nUSER itsupport"),
    lambda d: mutated(d, "USER itsupport", "RUN cd /app/server && \\\n    python -m pip install .\nUSER itsupport"),
], ids=["isolation", "no-requirements", "requirements-too-late", "no-hashes", "second-install", "dot-install"])
def test_the_dockerfile_isolation_check_fails_on(change):
    assert dockerfile_isolation_problems(change(read("server/Dockerfile")))


PR_BUILD_INSTALL = "          python -m pip install --require-hashes -r server/requirements-build.lock.txt\n"
PR_PROJECT_INSTALL = "          python -m pip install --no-deps --no-build-isolation ./server\n"


def in_job(text: str, job: str, old: str, new: str) -> str:
    before, sep, after = text.partition(f"\n  {job}:\n")
    assert sep, job
    return before + sep + mutated(after, old, new)


@pytest.mark.parametrize("job", ["python", "msi"])
@pytest.mark.parametrize("old,new", [
    (" --no-build-isolation", ""),
    (PR_BUILD_INSTALL, ""),
    (PR_BUILD_INSTALL + PR_PROJECT_INSTALL, PR_PROJECT_INSTALL + PR_BUILD_INSTALL),
    ("--require-hashes -r server/requirements-build", "-r server/requirements-build"),
    (PR_PROJECT_INSTALL, PR_PROJECT_INSTALL + "          pip wheel ./server\n"),
    (PR_PROJECT_INSTALL, ""),
], ids=["isolation", "no-requirements", "wrong-order", "no-hashes", "pip-wheel", "no-install"])
def test_the_workflow_isolation_check_fails_on(job, old, new):
    assert workflow_isolation_problems(in_job(read(".github/workflows/pr.yml"), job, old, new))


@pytest.mark.parametrize("run", ["run: pip install ./server", "run: >-\n          python -m pip install\n          './server[test]'"])
def test_the_workflow_isolation_check_reads_every_form_of_run(run):
    text = f"on: push\njobs:\n  other:\n    steps:\n      - {run}\n"
    assert any(p.startswith("job other: ") for p in workflow_isolation_problems(text))


@pytest.mark.parametrize("change", [
    lambda t: re.sub(r"\s*\\\n\s*--hash=sha256:[0-9a-f]+", "", t),
    lambda t: t + "wheel==1.0\n",
    lambda t: t + "wheel>=1.0 --hash=sha256:" + "0" * 64 + "\n",
    lambda t: t + "wheel==1.* --hash=sha256:" + "0" * 64 + "\n",
    lambda t: t + "wheel --hash=sha256:" + "0" * 64 + "\n",
    lambda t: re.sub(r"(?m)^setuptools==", "other==", t),
    lambda t: "",
], ids=["no-hashes", "one-without-hash", "range", "wildcard", "no-version", "no-setuptools", "empty"])
def test_the_build_lock_check_fails_on(change):
    text = read(BUILD_LOCK)
    assert change(text) != text
    assert build_lock_problems(change(text))


def test_the_msi_image_check_fails_on_a_difference():
    script, dockerfile = read("installer/build-msi-check.sh"), read("server/Dockerfile")
    base = base_reference(dockerfile)
    other = base[:-64] + "0" * 64
    assert msi_image_problems(mutated(script, f":-{base}}}", f":-{other}}}"), dockerfile)
    assert msi_image_problems(mutated(script, f":-{base}}}", ":-python:3.12-slim}"), dockerfile)
    assert msi_image_problems(mutated(script, f"(default {base}", f"(default {other}"), dockerfile)
    assert msi_image_problems(script, mutated(dockerfile, base, other))
