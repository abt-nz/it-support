# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Spec: per-operator release keys (keys init/show, signing, daemon verification, no committed release key)."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SIGN = REPO / "tools" / "sign_manifest.py"
# Only a digest of a retired release public key is kept here; the key itself must not appear anywhere.
OLD_KEY_SHA256 = "5fc093b576bce9e3d5af6f1394e4f261ba67180e5634819addf2a2b656f556c1"
# A raw 32-byte ed25519 public key in base64 is exactly 44 characters ending in "=".
B64_KEY_RE = re.compile(rb"[A-Za-z0-9+/]{43}=")
MANIFEST = b'{"version": "1", "artifacts": []}\n'


def cli(*args: str) -> subprocess.CompletedProcess:
    code = "import sys; from it_support.cli import main; main(sys.argv[1:])"
    env = dict(os.environ, PYTHONPATH=str(REPO / "server" / "src"))
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, env=env)


def init_dir(d: Path) -> tuple[Path, str]:
    r = cli("keys", "init", "--out", str(d))
    assert r.returncode == 0, r.stderr
    files = sorted(p for p in d.iterdir() if p.is_file())
    assert len(files) == 2, files
    priv = [p for p in files if stat.S_IMODE(p.stat().st_mode) == 0o600]
    assert len(priv) == 1, [(p, oct(p.stat().st_mode)) for p in files]
    s = cli("keys", "show", "--private", str(priv[0]))
    assert s.returncode == 0, s.stderr
    return priv[0], s.stdout.strip()


def sign(priv: Path, manifest: Path, out: Path) -> None:
    r = subprocess.run([sys.executable, str(SIGN), "sign", "--manifest", str(manifest), "--out", str(out), "--key", str(priv)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def verify(manifest: Path, sig: Path, pub: str) -> int:
    return subprocess.run([sys.executable, str(SIGN), "verify", "--manifest", str(manifest), "--sig", str(sig), "--pubkey", pub],
                          capture_output=True, text=True).returncode


def test_init_creates_two_files_private_0600_and_show_matches(tmp_path):
    d = tmp_path / "keys"
    r = cli("keys", "init", "--out", str(d))
    assert r.returncode == 0, r.stderr
    files = [p for p in d.iterdir() if p.is_file()]
    assert len(files) == 2
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in files}
    assert sorted(m == 0o600 for m in modes.values()).count(True) == 1, modes
    priv = next(p for p in files if modes[p.name] == 0o600)
    pub_file = next(p for p in files if p != priv)
    pub = cli("keys", "show", "--private", str(priv)).stdout.strip()
    assert pub and pub in pub_file.read_text()
    assert pub in r.stdout
    assert cli("keys", "show", "--private", str(priv)).stdout.strip() == pub  # stable


def test_second_init_refuses_and_keeps_keys(tmp_path):
    d = tmp_path / "keys"
    priv, pub = init_dir(d)
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    r = cli("keys", "init", "--out", str(d))
    assert r.returncode != 0
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before
    assert cli("keys", "show", "--private", str(priv)).stdout.strip() == pub


def test_two_inits_give_different_keys(tmp_path):
    assert init_dir(tmp_path / "a")[1] != init_dir(tmp_path / "b")[1]


def test_sign_verify_python(tmp_path):
    priv, pub = init_dir(tmp_path / "k")
    _, other_pub = init_dir(tmp_path / "k2")
    m = tmp_path / "manifest.json"
    m.write_bytes(MANIFEST)
    sig = tmp_path / "manifest.sig"
    sign(priv, m, sig)
    assert verify(m, sig, pub) == 0
    assert verify(m, sig, other_pub) != 0
    empty = tmp_path / "empty.sig"
    empty.write_text("")
    assert verify(m, empty, pub) != 0
    m.write_bytes(MANIFEST + b" ")
    assert verify(m, sig, pub) != 0


def test_sign_with_other_key_fails_and_loose_key_refused(tmp_path):
    priv, pub = init_dir(tmp_path / "k")
    priv2, _ = init_dir(tmp_path / "k2")
    m = tmp_path / "manifest.json"
    m.write_bytes(MANIFEST)
    sig = tmp_path / "s"
    sign(priv2, m, sig)
    assert verify(m, sig, pub) != 0
    priv.chmod(0o644)
    r = subprocess.run([sys.executable, str(SIGN), "sign", "--manifest", str(m), "--out", str(tmp_path / "x"), "--key", str(priv)],
                       capture_output=True, text=True)
    assert r.returncode != 0


@pytest.mark.skipif(subprocess.run(["which", "go"], capture_output=True).returncode != 0, reason="go missing")
def test_daemon_go_verifier_accepts_cli_key_signature(tmp_path):
    priv, pub = init_dir(tmp_path / "k")
    _, other_pub = init_dir(tmp_path / "k2")
    m = tmp_path / "manifest.json"
    m.write_bytes(MANIFEST)
    sig = tmp_path / "manifest.sig"
    sign(priv, m, sig)
    env = dict(os.environ, ITSUP_XSIG_PUB=pub, ITSUP_XSIG_OTHER_PUB=other_pub,
               ITSUP_XSIG_MANIFEST=str(m), ITSUP_XSIG_SIG=str(sig))
    r = subprocess.run(["go", "test", "-count=1", "-v", "-run", "TestCrossSignedManifest", "./core/update/"],
                       cwd=REPO / "daemon", env=env, capture_output=True, text=True, timeout=500)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--- PASS: TestCrossSignedManifest" in r.stdout and "SKIP" not in r.stdout


def test_no_committed_release_pubkey():
    assert not (REPO / "tools" / "release-pubkey.txt").exists()
    tracked = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    assert not [f for f in tracked if "release-pubkey" in f]


def _holds_old_key(path: Path) -> bool:
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return any(hashlib.sha256(m).hexdigest() == OLD_KEY_SHA256 for m in B64_KEY_RE.findall(data))


def test_retired_public_key_absent_from_tree():
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout.split(b"\0")
    hits = [f.decode() for f in filter(None, tracked) if _holds_old_key(REPO / f.decode())]
    assert not hits, hits
    # the key must not be hiding in the working tree either (untracked, e.g. build leftovers)
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        hits += [str(Path(root, f)) for f in files if _holds_old_key(Path(root, f))]
    assert not hits, hits


def test_old_key_detector_finds_a_known_key(tmp_path):
    # guard against the scan silently matching nothing: hash of a throwaway token must be reachable by the same regex
    tok = b"A" * 43 + b"="
    f = tmp_path / "x.txt"
    f.write_bytes(b"key=" + tok + b"\n")
    assert [hashlib.sha256(m).hexdigest() for m in B64_KEY_RE.findall(f.read_bytes())] == [hashlib.sha256(tok).hexdigest()]
