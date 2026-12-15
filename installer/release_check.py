# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Release-chain checks for the Support daemon: sign_manifest.py + publish.sh (+ Go cross-verify).

Not under a ``tests/`` directory on purpose (the baseline drift guard counts those); run by hand:

    TMPDIR=<scratch> python -m pytest installer/release_check.py -q

Every key here is a throwaway generated per run under pytest's tmp dir (the repository holds no release key).
publish.sh reads its key from a 0600 key file written like ``it-support keys init`` writes it. The Go test uses
only crypto/ed25519 from the standard library and skips when ``go`` is absent.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SIGNER = TOOLS / "sign_manifest.py"
PUBLISH = TOOLS / "publish.sh"
VECTORS = Path(__file__).resolve().parent / "testdata" / "sign_vectors.json"


def run_signer(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SIGNER), *args], input=stdin, capture_output=True, text=True
    )


def new_seed_b64() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def write_key(path: Path, seed: str, mode: int = 0o600) -> Path:
    """A private key file in the format `it-support keys init` writes (base64 seed + newline)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(seed + "\n")
    path.chmod(mode)
    return path


def make_dist(root: Path, snap: str = "snap", version: str = "261101-20261110-120000-abc1234",
              payload: bytes = b"MZ\x90\x00fake-exe-v1", seed: str | None = None) -> Path:
    # publish.sh refuses an exe without the signing key's public half compiled in (a -X string lands verbatim
    # in the binary): a test passes its seed, the fake exe then carries the derived key.
    if seed is not None:
        payload += b"\x00" + run_signer("pubkey", stdin=seed).stdout.strip().encode() + b"\x00"
    d = root / snap / "dist"
    d.mkdir(parents=True, exist_ok=True)
    (d / "it-support-windows-amd64.exe").write_bytes(payload)
    (d / "VERSION").write_text(version + "\n")
    return root / snap


def publish(snap: Path, dist: Path, key: Path | str, stdin: str | None = None, **extra_env):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/"),
        "SUPPORT_SIGN_PYTHON": sys.executable,
        **extra_env,
    }
    for k in [k for k, v in env.items() if v is None]:
        del env[k]
    args = ["bash", str(PUBLISH), "--key", str(key), "--dist-dir", str(dist), "--daemon-dir", str(snap)]
    return subprocess.run(args, env=env, capture_output=True, text=True, input=stdin)


# ---------------------------------------------------------------- sign_manifest.py


def test_sign_verify_round_trip(tmp_path):
    seed = new_seed_b64()
    man = tmp_path / "manifest.json"
    man.write_bytes(b'{"version": "1", "artifacts": []}\n')
    sig = tmp_path / "manifest.sig"
    r = run_signer("sign", "--manifest", str(man), "--out", str(sig), stdin=seed)
    assert r.returncode == 0, r.stderr
    pub = run_signer("pubkey", stdin=seed).stdout.strip()
    raw = sig.read_bytes()
    assert not raw.endswith(b"\n") and len(base64.b64decode(raw, validate=True)) == 64
    assert run_signer("verify", "--manifest", str(man), "--sig", str(sig), "--pubkey", pub).returncode == 0
    # a single flipped byte in the manifest breaks it
    man.write_bytes(b'{"version": "2", "artifacts": []}\n')
    assert run_signer("verify", "--manifest", str(man), "--sig", str(sig), "--pubkey", pub).returncode == 1
    # a different key does not verify; two slots verify when either matches
    other = run_signer("pubkey", stdin=new_seed_b64()).stdout.strip()
    man.write_bytes(b'{"version": "1", "artifacts": []}\n')
    assert run_signer("verify", "--manifest", str(man), "--sig", str(sig), "--pubkey", other).returncode == 1
    assert run_signer("verify", "--manifest", str(man), "--sig", str(sig),
                      "--pubkey", other, "--pubkey", pub).returncode == 0


def test_sign_rejects_bad_seed(tmp_path):
    man = tmp_path / "m.json"
    man.write_bytes(b"{}")
    for bad in ("", "not base64 !!", base64.b64encode(b"short").decode()):
        r = run_signer("sign", "--manifest", str(man), "--out", str(tmp_path / "s"), stdin=bad)
        assert r.returncode != 0
    assert not (tmp_path / "s").exists()


def test_vectors_file_is_current_and_self_consistent():
    sys.path.insert(0, str(SIGNER.parent))
    import sign_manifest as sm

    regenerated = json.loads(run_signer("vectors").stdout)
    assert json.loads(VECTORS.read_text()) == regenerated, "re-run `sign_manifest.py vectors` into testdata/"
    for c in regenerated["cases"]:
        pubs = [regenerated[k] for k in c["pubkeys"]]
        assert sm.verify_bytes(pubs, c["manifest_utf8"].encode(), c["sig_b64"]) is c["verifies"], c["name"]


# ---------------------------------------------------------------- Go cross-check

GO_VERIFIER = r"""
package main

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"strings"
)

type vcase struct {
	Name     string   `json:"name"`
	Manifest string   `json:"manifest_utf8"`
	Sig      string   `json:"sig_b64"`
	Pubkeys  []string `json:"pubkeys"`
	Verifies bool     `json:"verifies"`
}

func verify(pubs []string, data []byte, sigB64 string) bool {
	sig, err := base64.StdEncoding.DecodeString(strings.TrimSpace(sigB64))
	if err != nil || len(sig) != ed25519.SignatureSize {
		return false
	}
	for _, p := range pubs {
		pk, err := base64.StdEncoding.DecodeString(p)
		if err != nil || len(pk) != ed25519.PublicKeySize {
			continue
		}
		if ed25519.Verify(ed25519.PublicKey(pk), data, sig) {
			return true
		}
	}
	return false
}

func main() {
	switch os.Args[1] {
	case "vectors":
		raw, _ := os.ReadFile(os.Args[2])
		var doc map[string]json.RawMessage
		if err := json.Unmarshal(raw, &doc); err != nil {
			panic(err)
		}
		var cases []vcase
		_ = json.Unmarshal(doc["cases"], &cases)
		keys := map[string]string{}
		for _, k := range []string{"pubkey_b64", "other_pubkey_b64"} {
			var s string
			_ = json.Unmarshal(doc[k], &s)
			keys[k] = s
		}
		for _, c := range cases {
			var pubs []string
			for _, k := range c.Pubkeys {
				pubs = append(pubs, keys[k])
			}
			if got := verify(pubs, []byte(c.Manifest), c.Sig); got != c.Verifies {
				fmt.Printf("CASE %s: go=%v want=%v\n", c.Name, got, c.Verifies)
				os.Exit(1)
			}
		}
		fmt.Println("go: all vector cases agree")
	case "verify": // verify <manifest> <sig> <pubkey_b64>
		data, _ := os.ReadFile(os.Args[2])
		sig, _ := os.ReadFile(os.Args[3])
		if !verify([]string{os.Args[4]}, data, string(sig)) {
			fmt.Println("go: BAD SIGNATURE")
			os.Exit(1)
		}
		fmt.Println("go: OK")
	case "sign": // sign <seed_b64> <manifest> -> prints sig b64
		seed, _ := base64.StdEncoding.DecodeString(os.Args[2])
		data, _ := os.ReadFile(os.Args[3])
		priv := ed25519.NewKeyFromSeed(seed)
		fmt.Print(base64.StdEncoding.EncodeToString(ed25519.Sign(priv, data)))
	}
}
"""


@pytest.fixture(scope="module")
def go_verifier(tmp_path_factory):
    if not shutil.which("go"):
        pytest.skip("go toolchain not on PATH")
    d = tmp_path_factory.mktemp("goverify")
    (d / "main.go").write_text(GO_VERIFIER)
    (d / "go.mod").write_text("module goverify\n\ngo 1.24\n")
    env = {**os.environ, "GOCACHE": str(d / "cache"), "GOFLAGS": "-mod=mod", "CGO_ENABLED": "0",
           "GOTMPDIR": str(d)}
    exe = d / "goverify"
    r = subprocess.run(["go", "build", "-o", str(exe), "."], cwd=d, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return exe


def test_go_agrees_with_committed_vectors(go_verifier):
    r = subprocess.run([str(go_verifier), "vectors", str(VECTORS)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_go_verifies_python_signature_and_python_verifies_go(go_verifier, tmp_path):
    seed = new_seed_b64()
    pub = run_signer("pubkey", stdin=seed).stdout.strip()
    man = tmp_path / "manifest.json"
    man.write_bytes(b'{\n  "version": "x",\n  "artifacts": []\n}\n')
    sig = tmp_path / "manifest.sig"
    assert run_signer("sign", "--manifest", str(man), "--out", str(sig), stdin=seed).returncode == 0
    assert subprocess.run([str(go_verifier), "verify", str(man), str(sig), pub]).returncode == 0
    gsig = subprocess.run([str(go_verifier), "sign", seed, str(man)], capture_output=True, text=True).stdout
    (tmp_path / "go.sig").write_text(gsig)
    assert run_signer("verify", "--manifest", str(man), "--sig", str(tmp_path / "go.sig"),
                      "--pubkey", pub).returncode == 0
    assert gsig == sig.read_text(), "ed25519 is deterministic: both implementations must emit the same bytes"
    man.write_bytes(man.read_bytes() + b" ")
    assert subprocess.run([str(go_verifier), "verify", str(man), str(sig), pub]).returncode == 1


# ---------------------------------------------------------------- key file handling in sign_manifest.py


def test_sign_reads_a_key_file_and_refuses_a_loose_one(tmp_path):
    seed = new_seed_b64()
    key = write_key(tmp_path / "k" / "release.key", seed)
    man = tmp_path / "m.json"
    man.write_bytes(b'{"version": "1", "artifacts": []}\n')
    assert run_signer("pubkey", "--key", str(key)).stdout.strip() == run_signer("pubkey", stdin=seed).stdout.strip()
    sig = tmp_path / "s"
    assert run_signer("sign", "--manifest", str(man), "--out", str(sig), "--key", str(key)).returncode == 0
    for mode in (0o640, 0o604, 0o644):
        key.chmod(mode)
        r = run_signer("sign", "--manifest", str(man), "--out", str(tmp_path / "s2"), "--key", str(key))
        assert r.returncode != 0 and "group/others" in r.stderr and seed not in r.stderr
    assert not (tmp_path / "s2").exists()
    key.chmod(0o600)
    for bad in (tmp_path / "nope", tmp_path):  # missing, a directory
        assert run_signer("pubkey", "--key", str(bad)).returncode != 0
    write_key(tmp_path / "empty", "")
    assert run_signer("pubkey", "--key", str(tmp_path / "empty")).returncode != 0


# ---------------------------------------------------------------- publish.sh


def test_repository_carries_no_release_key():
    """The public repo ships no release key: a default key would let its seed holder update every third-party PC."""
    repo = PUBLISH.parent.parent
    assert not (PUBLISH.parent / "release-pubkey.txt").exists()
    for script in (PUBLISH, repo / "daemon" / "build.sh"):
        assert "release-pubkey" not in script.read_text(), script
    # the one committed seed is the clearly named test-only vector seed
    assert "TEST-ONLY" in VECTORS.read_text()


def test_publish_layout_signature_and_go_verify(tmp_path):
    seed = new_seed_b64()
    key = write_key(tmp_path / "keys" / "release.key", seed)
    pub_key = run_signer("pubkey", stdin=seed).stdout.strip()
    snap = make_dist(tmp_path / "src", seed=seed)
    pub = tmp_path / "publish"
    r = publish(snap, pub, key)
    assert r.returncode == 0, r.stdout + r.stderr
    assert seed not in r.stdout + r.stderr

    man = json.loads((pub / "manifest.json").read_text())
    assert set(man) == {"version", "artifacts"}
    assert man["version"] == "261101-20261110-120000-abc1234"
    (art,) = man["artifacts"]
    assert set(art) == {"os", "arch", "file", "sha256", "size"}
    assert (art["os"], art["arch"]) == ("windows", "amd64")
    exe = pub / art["file"]
    assert "/" not in art["file"] and exe.is_file()
    data = exe.read_bytes()
    assert art["sha256"] == hashlib.sha256(data).hexdigest() and art["size"] == len(data)
    assert art["file"] == f"it-support-windows-amd64-{art['sha256'][:12]}.exe"

    sig_raw = (pub / "manifest.sig").read_bytes()
    assert len(base64.b64decode(sig_raw, validate=True)) == 64 and not sig_raw.endswith(b"\n")
    ok = run_signer("verify", "--manifest", str(pub / "manifest.json"), "--sig", str(pub / "manifest.sig"),
                    "--pubkey", pub_key)
    assert ok.returncode == 0

    # manifest + signature are written LAST (never older than the artifact), nothing left half-done
    ns = lambda p: (pub / p).stat().st_mtime_ns  # noqa: E731
    assert ns("manifest.json") >= ns(art["file"]) and ns("manifest.sig") >= ns("manifest.json")
    assert sorted(p.name for p in pub.iterdir()) == sorted(["manifest.json", "manifest.sig", art["file"]])
    for p in pub.iterdir():
        assert stat.S_IMODE(p.stat().st_mode) == 0o644  # readable by the relay's read-only mount


def test_publish_output_is_what_the_relay_dist_reads(tmp_path):
    """The directory layout is the one server/src/it_support/dist.py serves (manifest, signature, allowlisted file)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server" / "src"))
    from it_support.dist import Dist

    seed = new_seed_b64()
    key = write_key(tmp_path / "release.key", seed)
    pub = tmp_path / "dist"
    assert publish(make_dist(tmp_path / "src", seed=seed), pub, key).returncode == 0
    d = Dist(pub)
    art = d.artifact()
    assert art is not None and d.manifest()["version"] == "261101-20261110-120000-abc1234"
    assert d.file_for(art["file"], art["sha256"]) == pub / art["file"]
    pk = run_signer("pubkey", stdin=seed).stdout.strip()
    sys.path.insert(0, str(SIGNER.parent))
    import sign_manifest as sm

    assert sm.verify_bytes([pk], d.manifest_bytes(), d.signature_bytes().decode())


def test_publish_reads_the_key_from_stdin(tmp_path):
    seed = new_seed_b64()
    pub = tmp_path / "publish"
    r = publish(make_dist(tmp_path / "src", seed=seed), pub, "-", stdin=seed + "\n")
    assert r.returncode == 0, r.stdout + r.stderr
    pk = run_signer("pubkey", stdin=seed).stdout.strip()
    assert run_signer("verify", "--manifest", str(pub / "manifest.json"), "--sig", str(pub / "manifest.sig"),
                      "--pubkey", pk).returncode == 0


def test_publish_dist_dir_from_environment_and_no_default(tmp_path):
    seed = new_seed_b64()
    key = write_key(tmp_path / "release.key", seed)
    snap = make_dist(tmp_path / "src", seed=seed)
    base = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), "SUPPORT_SIGN_PYTHON": sys.executable}
    # no --dist-dir and no IT_SUPPORT_DIST_DIR: refused, nothing written next to the tools
    r = subprocess.run(["bash", str(PUBLISH), "--key", str(key), "--daemon-dir", str(snap)], env=base,
                       capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode != 0 and "IT_SUPPORT_DIST_DIR" in r.stderr
    assert not (PUBLISH.parent.parent / "daemon" / "publish").exists()
    # the environment variable is the destination, and a relative --key resolves against the caller's directory
    dest = tmp_path / "envdist"
    r = subprocess.run(["bash", str(PUBLISH), "--key", "release.key", "--daemon-dir", str(snap)],
                       env={**base, "IT_SUPPORT_DIST_DIR": str(dest)}, capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (dest / "manifest.json").is_file() and (dest / "manifest.sig").is_file()


def test_publish_cross_verified_by_go(tmp_path, go_verifier):
    seed = new_seed_b64()
    key = write_key(tmp_path / "release.key", seed)
    pub_key = run_signer("pubkey", stdin=seed).stdout.strip()
    pub = tmp_path / "publish"
    assert publish(make_dist(tmp_path / "src", seed=seed), pub, key).returncode == 0
    r = subprocess.run([str(go_verifier), "verify", str(pub / "manifest.json"),
                        str(pub / "manifest.sig"), pub_key], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_republish_keeps_previous_and_drops_older(tmp_path):
    seed = new_seed_b64()
    key = write_key(tmp_path / "release.key", seed)
    pub = tmp_path / "publish"
    names = []
    for i in (1, 2, 3):
        snap = make_dist(tmp_path / f"src{i}", version=f"26110{i}-x", payload=b"MZ-payload-%d" % i, seed=seed)
        assert publish(snap, pub, key).returncode == 0
        man = json.loads((pub / "manifest.json").read_text())
        names.append(man["artifacts"][0]["file"])
        assert man["version"] == f"26110{i}-x"
    left = {p.name for p in pub.iterdir() if p.name.endswith(".exe")}
    assert left == {names[1], names[2]}, "previous kept for in-flight downloads, older removed"
    assert len(set(names)) == 3
    # republishing the SAME build is idempotent
    assert publish(make_dist(tmp_path / "src3b", version="261103-x", payload=b"MZ-payload-3", seed=seed),
                   pub, key).returncode == 0
    assert {p.name for p in pub.iterdir() if p.name.endswith(".exe")} == {names[1], names[2]}, "same build again drops nothing"


@pytest.mark.parametrize("case", ["missing_key", "loose_key_mode", "bad_seed", "exe_built_with_other_key",
                                  "exe_without_key", "no_version", "not_pe", "no_exe"])
def test_publish_refuses_and_leaves_dist_dir_untouched(tmp_path, case):
    seed = new_seed_b64()
    snap = make_dist(tmp_path / "src", seed=seed)
    pub = tmp_path / "publish"
    pub.mkdir()
    (pub / "manifest.json").write_text('{"version":"old","artifacts":[]}\n')
    (pub / "manifest.sig").write_text("OLDSIG")
    before = {p.name: p.read_bytes() for p in pub.iterdir()}
    key = write_key(tmp_path / "release.key", seed)
    exe = snap / "dist" / "it-support-windows-amd64.exe"
    if case == "missing_key":
        key = tmp_path / "absent.key"
    elif case == "loose_key_mode":
        key.chmod(0o644)
    elif case == "bad_seed":
        write_key(key, base64.b64encode(b"short").decode())
    elif case == "exe_built_with_other_key":
        make_dist(tmp_path / "src", seed=new_seed_b64())
    elif case == "exe_without_key":
        make_dist(tmp_path / "src")
    elif case == "no_version":
        (snap / "dist" / "VERSION").unlink()
    elif case == "not_pe":
        exe.write_bytes(b"#!/bin/sh\n")
    elif case == "no_exe":
        exe.unlink()
    r = publish(snap, pub, key)
    assert r.returncode != 0, r.stdout
    assert {p.name: p.read_bytes() for p in pub.iterdir()} == before, "a refused publish must not touch the dist dir"
    assert seed not in r.stdout + r.stderr


def test_publish_requires_a_key_argument(tmp_path):
    r = subprocess.run(["bash", str(PUBLISH), "--dist-dir", str(tmp_path / "d")], capture_output=True, text=True,
                       env={"PATH": os.environ["PATH"]})
    assert r.returncode != 0 and "--key" in r.stderr
    assert not (tmp_path / "d").exists()


def test_publish_falls_back_to_plain_exe_name(tmp_path):
    seed = new_seed_b64()
    key = write_key(tmp_path / "release.key", seed)
    snap = make_dist(tmp_path / "src", seed=seed)
    (snap / "dist" / "it-support-windows-amd64.exe").rename(snap / "dist" / "it-support.exe")
    assert publish(snap, tmp_path / "publish", key).returncode == 0


def test_publish_uses_the_branded_exe_stem(tmp_path):
    seed = new_seed_b64()
    key = write_key(tmp_path / "release.key", seed)
    snap = make_dist(tmp_path / "src", seed=seed)
    (snap / "dist" / "it-support-windows-amd64.exe").rename(snap / "dist" / "acme-help-windows-amd64.exe")
    pub = tmp_path / "publish"
    pub.mkdir()
    (pub / "it-support-windows-amd64-aaaaaaaaaaaa.exe").write_bytes(b"MZ-other-brand")  # not this brand's artifact: kept
    r = publish(snap, pub, key, SUPPORT_EXE_STEM="acme-help")
    assert r.returncode == 0, r.stderr
    manifest = json.loads((pub / "manifest.json").read_text())
    assert manifest["artifacts"][0]["file"].startswith("acme-help-windows-amd64-")
    assert (pub / "it-support-windows-amd64-aaaaaaaaaaaa.exe").exists()
