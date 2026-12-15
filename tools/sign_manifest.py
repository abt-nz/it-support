#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Ed25519 signing of the Support daemon update manifest (PROTOCOL.md §C, release doc).

The daemon runs as SYSTEM on external PCs; it installs an update only if
``manifest.sig`` is a valid ed25519 signature over the EXACT bytes of ``manifest.json`` made with
the release key whose public half is compiled into the binary (two slots, so the key can rotate).
A server compromise therefore does not equal code execution on every client.

Key handling (this tool never generates or stores the private key; ``it-support keys init`` makes it):
* The private key is the 32-byte ed25519 seed, base64 (std alphabet, padded): the file ``it-support keys init``
  writes. Pass its path with ``--key PATH``, or ``--key -`` (the default) to read the seed from STDIN, so a
  secret store can pipe it in. There is no option that takes the seed itself (argv shows up in ``ps``).
* A key file must be a regular file that group/others cannot read (mode 0600); anything looser is refused.
* Every operator uses their own key. The repository carries none; the daemon trusts the public half(s) that
  ``daemon/build.sh`` compiled in (RELEASE_PUBKEY, RELEASE_PUBKEY_NEXT for rotation).

Wire format (what the relay serves and the Go verifier checks):
* ``manifest.sig`` = base64 (std alphabet, padded, NO trailing newline) of the 64-byte signature
  over the raw manifest file bytes. No canonicalisation: the bytes on disk are the signed bytes.
* Public keys travel as base64 of the raw 32 bytes (the form ``crypto/ed25519.PublicKey`` takes).

Sub-commands (sign and pubkey take ``--key PATH|-``):
  sign     --manifest M --out SIG         sign M with the key
  pubkey                                   print the public key (b64) for the key
  verify   --manifest M --sig SIG --pubkey B64 [--pubkey B64 ...]    exit 0 only if ANY key verifies
  vectors                                  deterministic test vectors (JSON) for the Go verifier
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import stat
import sys
import tempfile

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
except ImportError:  # pragma: no cover - environment guard
    sys.stderr.write(
        "sign_manifest: python 'cryptography' is required "
        "(use a python that has `cryptography`, e.g. `pip install cryptography`)\n"
    )
    raise SystemExit(3)

# TEST-ONLY seed for ``vectors``: publicly known (it is in the repository), it signs nothing real, and no daemon
# build trusts its public key. The Go verifier tests use it.
VECTOR_SEED = bytes(range(32))


def _b64d(text: str, what: str, expect_len: int) -> bytes:
    try:
        raw = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SystemExit(f"sign_manifest: {what} is not valid base64: {exc}")
    if len(raw) != expect_len:
        raise SystemExit(f"sign_manifest: {what} must be {expect_len} bytes, got {len(raw)}")
    return raw


def load_seed(key: str = "-", stream=None) -> Ed25519PrivateKey:
    """The private key from the file `key`, or from `stream` (default stdin) when `key` is "-"."""
    if key == "-":
        text = (stream or sys.stdin).read()
        if not text.strip():
            raise SystemExit("sign_manifest: no seed on stdin")
    else:
        try:
            st = os.stat(key)
            if not stat.S_ISREG(st.st_mode):
                raise SystemExit(f"sign_manifest: {key} is not a regular file")
            if st.st_mode & 0o077:
                raise SystemExit(f"sign_manifest: {key} is readable by group/others (mode {stat.S_IMODE(st.st_mode):04o}); chmod 600 it")
            with open(key, encoding="ascii") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise SystemExit(f"sign_manifest: cannot read key file {key}: {exc}")
        if not text.strip():
            raise SystemExit(f"sign_manifest: key file {key} is empty")
    return Ed25519PrivateKey.from_private_bytes(_b64d(text, "seed", 32))


def pubkey_b64(priv: Ed25519PrivateKey) -> str:
    raw = priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


def sign_bytes(priv: Ed25519PrivateKey, data: bytes) -> str:
    return base64.b64encode(priv.sign(data)).decode("ascii")


def verify_bytes(pubkeys_b64: list[str], data: bytes, sig_b64: str) -> bool:
    """True when ANY of the (up to two) trusted keys verifies the signature."""
    try:
        sig = _b64d(sig_b64, "signature", 64)
    except SystemExit:
        return False
    for pk in pubkeys_b64:
        try:
            Ed25519PublicKey.from_public_bytes(_b64d(pk, "public key", 32)).verify(sig, data)
            return True
        except (InvalidSignature, SystemExit):
            continue
    return False


def atomic_write(path: str, data: bytes) -> None:
    """tmp in the same dir + fsync + rename: a reader sees the old file or the new, never half."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".sig-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def make_vectors() -> dict:
    priv = Ed25519PrivateKey.from_private_bytes(VECTOR_SEED)
    manifest = (
        '{\n  "version": "261101-20261110-120000-abc1234",\n  "artifacts": [\n'
        '    {"os": "windows", "arch": "amd64", "file": "it-support-windows-amd64-0123456789ab.exe",'
        ' "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", "size": 12345}\n'
        "  ]\n}\n"
    ).encode()
    good = sign_bytes(priv, manifest)
    other = Ed25519PrivateKey.from_private_bytes(bytes(reversed(range(32))))
    tampered = manifest.replace(b"12345", b"12346")
    return {
        "note": "TEST-ONLY throwaway seed (public by design, trusted by no daemon build). Generated by sign_manifest.py vectors. "
        "Signature is over the raw manifest bytes; sig is std base64 with padding.",
        "seed_b64": base64.b64encode(VECTOR_SEED).decode(),
        "pubkey_b64": pubkey_b64(priv),
        "other_pubkey_b64": pubkey_b64(other),
        "manifest_utf8": manifest.decode(),
        "sig_b64": good,
        "cases": [
            {"name": "valid", "manifest_utf8": manifest.decode(), "sig_b64": good,
             "pubkeys": ["pubkey_b64"], "verifies": True},
            {"name": "valid_second_slot", "manifest_utf8": manifest.decode(), "sig_b64": good,
             "pubkeys": ["other_pubkey_b64", "pubkey_b64"], "verifies": True},
            {"name": "tampered_manifest", "manifest_utf8": tampered.decode(), "sig_b64": good,
             "pubkeys": ["pubkey_b64"], "verifies": False},
            {"name": "wrong_key", "manifest_utf8": manifest.decode(), "sig_b64": good,
             "pubkeys": ["other_pubkey_b64"], "verifies": False},
            {"name": "sig_wrong_length", "manifest_utf8": manifest.decode(),
             "sig_b64": base64.b64encode(b"short").decode(),
             "pubkeys": ["pubkey_b64"], "verifies": False},
            {"name": "sig_not_base64", "manifest_utf8": manifest.decode(), "sig_b64": "***",
             "pubkeys": ["pubkey_b64"], "verifies": False},
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sign")
    s.add_argument("--manifest", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--key", default="-", help="private key file, or - for stdin (default)")
    v = sub.add_parser("verify")
    v.add_argument("--manifest", required=True)
    v.add_argument("--sig", required=True)
    v.add_argument("--pubkey", action="append", required=True)
    pk = sub.add_parser("pubkey")
    pk.add_argument("--key", default="-", help="private key file, or - for stdin (default)")
    sub.add_parser("vectors")
    a = ap.parse_args(argv)

    if a.cmd == "sign":
        priv = load_seed(a.key)
        data = open(a.manifest, "rb").read()
        atomic_write(a.out, sign_bytes(priv, data).encode("ascii"))
        print(f"signed {a.manifest} ({len(data)} bytes) -> {a.out}; pubkey {pubkey_b64(priv)}")
        return 0
    if a.cmd == "verify":
        data = open(a.manifest, "rb").read()
        sig = open(a.sig, "r", encoding="ascii").read()
        ok = verify_bytes(a.pubkey, data, sig)
        print("OK" if ok else "BAD SIGNATURE")
        return 0 if ok else 1
    if a.cmd == "pubkey":
        print(pubkey_b64(load_seed(a.key)))
        return 0
    if a.cmd == "vectors":
        json.dump(make_vectors(), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
