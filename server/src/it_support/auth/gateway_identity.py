# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Gateway-signed identity: the verifier side of the signed request and of the identity tokens.

A signing gateway holds an ed25519 private key; the relay holds only PUBLIC keys (``identity_pubkeys``) and so can check, but
never produce, what the gateway signs. Two codecs share the keys and the key id:

    X-ABT-Gateway-Signature: v1;kid=<16 hex>;ts=<unix int>;nonce=<b64url 8..64>;sig=<b64url 64B>

``sig`` signs these fields (UTF-8, joined with ``\\n``): ``abt-gw-sig/1``, the audience (``support``, signed and not sent), the
values of X-ABT-Project-Num, -Company-Id, -User-Id, -Task-Id, -Run-Id, -Agent (empty when absent), the METHOD in upper case, the
path without query, the sha256 hex of the exact body, ``ts`` and ``nonce``. It proves "the gateway forwarded THIS request".

    X-ABT-Delegated-Token / X-ABT-Identity-Token: v1;kid=<16 hex>;c=<b64url claims JSON>;sig=<b64url 64B>

``sig`` signs ``abt-id-tok/1`` + ``\\n`` + the claim bytes exactly as received: the relay verifies the received bytes and never
re-serialises. The token says who asked (user, company, agent_id); a ``delegated`` token rides on a signed request
(``tools/call``), an ``operator`` token stands alone (push sessions, the bot's reply). The domain tags differ and the wire shapes
have 5 and 4 fields, so a token never verifies as a signature or the other way round.

Replay state (nonces, jtis) is in memory, bounded, and never evicts: a full store refuses new requests. An entry is recorded only
after the signature has verified, so unsigned traffic cannot fill it. Everything signed before this process started is refused
(the stores died with the previous process).

Pure stdlib + ``cryptography``. HTTP dispatch lives in ``gate.py``; this module reads no request and no database."""
from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import heapq
import json
import logging
import math
import re
import threading
import time
from typing import Any, Callable, Mapping
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .principal import KIND_DELEGATED, KIND_OPERATOR, Principal

_LOG = logging.getLogger("support.identity")

AUDIENCE = "support"
SIGNATURE_HEADER = "X-ABT-Gateway-Signature"
DELEGATED_TOKEN_HEADER = "X-ABT-Delegated-Token"
OPERATOR_TOKEN_HEADER = "X-ABT-Identity-Token"
GATEWAY_HEADERS = (SIGNATURE_HEADER, DELEGATED_TOKEN_HEADER, OPERATOR_TOKEN_HEADER)
PROJECT_HEADER = "X-ABT-Project-Num"
COMPANY_HEADER = "X-ABT-Company-Id"
USER_HEADER = "X-ABT-User-Id"
SIGNED_HEADERS = (PROJECT_HEADER, COMPANY_HEADER, USER_HEADER, "X-ABT-Task-Id", "X-ABT-Run-Id", "X-ABT-Agent")

SIGNATURE_DOMAIN = "abt-gw-sig/1"
TOKEN_DOMAIN = "abt-id-tok/1"
TOKEN_ISSUER = "gateway"

DEFAULT_SIGNATURE_SKEW_S = 60.0
DEFAULT_TOKEN_SKEW_S = 30.0
MAX_ALLOWED_SKEW_S = 300.0
DEFAULT_STORE_MAX = 50_000
# One agent may hold at most this share of the token-id store: a delegated jti stays until exp + skew (up to 730 s), so one agent's
# call rate alone could fill the store for every other pool. Past its share only that agent's tokens are refused (store_full).
DEFAULT_AGENT_SHARE = 0.25
# A log line (once a minute) when a replay store passes this share of its capacity, so the operator can raise identity_store_max in time.
STORE_HIGH_WATER = 0.8
# The longest life a token of each kind may claim (exp - iat): a delegated token covers one tool call (the gateway's call
# deadline is about 690 s), an operator token one push connection or one reply. Longer is refused, whatever the signer says.
MAX_LIFETIME_S = {KIND_DELEGATED: 700, KIND_OPERATOR: 600}
# A token for POST /bot/reply lives this long at most (+ the token skew): it is spent by one request.
REPLY_MAX_LIFETIME_S = 60

USE_PUSH = "push"
USE_REPLY = "reply"

_VERSION = "v1"
_TOKEN_MAX_LEN = 4096
_SIGNATURE_MAX_LEN = 512
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_KID_RE = re.compile(r"^[0-9a-f]{16}$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_JTI_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_AUD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
USER_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")  # an operator-bot user id (use with fullmatch)
MAX_USER_ALIASES = 4
_QUEUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_REQUIRED_CLAIMS = ("iss", "kind", "aud", "project", "iat", "exp", "jti", "user", "company", "agent_id")

# Taken once at import: a verifier built lazily (first request) must not move the floor forward and refuse what was signed
# between the boot and that request.
_PROCESS_START = math.floor(time.time())
_STORE_FULL_LOG_EVERY_S = 60.0
_LOG_EVERY_S = _STORE_FULL_LOG_EVERY_S

REASONS = frozenset({
    "mode_disabled", "no_verify_key", "no_project", "duplicate_header", "missing_signature", "malformed_signature", "unknown_key",
    "bad_signature", "before_start", "expired", "future", "wrong_project", "replay", "store_full",
    "missing_token", "malformed_token", "bad_claims", "wrong_kind", "wrong_audience", "not_yet_valid", "lifetime",
    "agent_id_missing", "user_mismatch", "company_mismatch", "mixed_credentials", "signature_required", "token_not_allowed",
})


class IdentityError(Exception):
    """A request or token that is not accepted. ``reason`` is one of REASONS (safe to log and to show); it never holds a claim
    value, a token or key material."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        assert reason in REASONS, reason
        self.reason = reason


# --------------------------------------------------------------------------- keys


def key_id(public_raw: bytes) -> str:
    """First 16 hex characters of sha256(raw public key)."""
    return hashlib.sha256(public_raw).hexdigest()[:16]


def parse_pubkeys(value: str | None) -> dict[str, Ed25519PublicKey]:
    """``kid -> key`` from comma-separated standard-base64 raw 32-byte public keys. Blank -> ``{}``; ``ValueError`` when malformed
    (the text never echoes the value)."""
    out: dict[str, Ed25519PublicKey] = {}
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            raw = base64.b64decode(part, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("public key: not valid standard base64") from None
        if len(raw) != 32:
            raise ValueError(f"public key: must decode to 32 bytes, got {len(raw)}")
        out[key_id(raw)] = Ed25519PublicKey.from_public_bytes(raw)
    return out


def _b64url_decode(value: str) -> bytes:
    if not _B64URL_RE.match(value):
        raise ValueError("not base64url")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("not base64url") from None


# ------------------------------------------------------------------------ signature


def header_values(headers: Any, name: str) -> list[str]:
    """Every value of ``name`` (case-insensitive) from a Starlette ``Headers`` or a plain mapping."""
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        return [str(v) for v in getlist(name)]
    low = name.lower()
    return [str(v) for k, v in headers.items() if str(k).lower() == low]


def has_gateway_headers(headers: Any) -> bool:
    """True when the request carries any of the three gateway headers (even an empty one): it is then a gateway request."""
    return any(header_values(headers, n) for n in GATEWAY_HEADERS)


def canonical_bytes(*, method: str, path: str, body_sha256: str, ts: int | str, nonce: str, headers: Mapping[str, str]) -> bytes:
    """The exact bytes that are signed. ``ValueError`` if a field holds CR/LF (a separator inside a field would let two different
    tuples share one byte string). Caller guarantees no signed header appears twice."""
    signed = []
    for name in SIGNED_HEADERS:
        vals = header_values(headers, name)
        signed.append(vals[0].strip() if vals else "")
    fields = [SIGNATURE_DOMAIN, AUDIENCE, *signed, (method or "").strip().upper(),
              (path or "").strip().split("?", 1)[0].split("#", 1)[0], (body_sha256 or "").strip().lower(), str(ts).strip(), (nonce or "").strip()]
    for f in fields:
        if "\n" in f or "\r" in f:
            raise ValueError("identity field contains a line break")
    return "\n".join(fields).encode("utf-8")


def _parse_signature(value: str) -> tuple[str, int, str, bytes]:
    """``(kid, ts, nonce, sig)``; ``ValueError`` on any deviation from the v1 format."""
    if len(value) > _SIGNATURE_MAX_LEN:
        raise ValueError("format")
    parts = value.strip().split(";")
    if len(parts) != 5 or parts[0] != _VERSION:
        raise ValueError("format")
    kv: dict[str, str] = {}
    for p in parts[1:]:
        k, sep, v = p.partition("=")
        if not sep or k in kv:
            raise ValueError("format")
        kv[k] = v
    if set(kv) != {"kid", "ts", "nonce", "sig"}:
        raise ValueError("format")
    if not _KID_RE.match(kv["kid"]) or not kv["ts"].isascii() or not kv["ts"].isdigit() or len(kv["ts"]) > 15:
        raise ValueError("format")
    if not _NONCE_RE.match(kv["nonce"]):
        raise ValueError("format")
    sig = _b64url_decode(kv["sig"])
    if len(sig) != 64:
        raise ValueError("format")
    return kv["kid"], int(kv["ts"]), kv["nonce"], sig


@dataclasses.dataclass(frozen=True)
class SignedRequest:
    """A request whose gateway signature verified. The identity headers are the signed values, stripped."""

    kid: str
    ts: int
    nonce: str
    project: str
    company: str
    user: str
    agent_header: str  # X-ABT-Agent: the queue name, informational; the agent id comes from a token only


@dataclasses.dataclass(frozen=True)
class VerifiedToken:
    kind: str
    user: str
    company: str
    agent_id: str
    jti: str
    iat: int
    exp: int
    kid: str
    agent_queue: str = ""
    user_aliases: tuple[str, ...] = ()  # operator tokens only; read by the bot reply, never part of the principal

    def principal(self) -> Principal:
        return Principal(self.kind, self.user, self.agent_id)


class _ExpiryStore:
    """key -> (expiry, tag, owner), bounded. Expired entries are purged first; at capacity with only live entries a new key is refused,
    never made room for by evicting one (an evicted entry could be replayed). An ``owner`` (the agent of a token) may hold at most
    ``owner_cap`` live entries: past that only its own new keys are refused, the store keeps room for everybody else."""

    def __init__(self, capacity: int, owner_cap: int | None = None) -> None:
        self._capacity = max(1, int(capacity))
        self._owner_cap = None if owner_cap is None else max(1, int(owner_cap))
        self._seen: dict[str, tuple[float, str, str]] = {}
        self._owned: dict[str, int] = {}
        self._heap: list[tuple[float, str]] = []
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._seen)

    @property
    def capacity(self) -> int:
        return self._capacity

    def owned(self, owner: str) -> int:
        return self._owned.get(owner, 0)

    def _purge(self, now: float) -> None:
        while self._heap and self._heap[0][0] < now:
            exp, key = heapq.heappop(self._heap)
            held = self._seen.get(key)
            if held is not None and held[0] == exp:
                del self._seen[key]
                if held[2]:
                    left = self._owned.get(held[2], 0) - 1
                    if left > 0:
                        self._owned[held[2]] = left
                    else:
                        self._owned.pop(held[2], None)

    def claim(self, key: str, expires_at: float, now: float, tag: str = "", *, same_tag_ok: bool = False, owner: str = "") -> str:
        """``"ok"``: recorded now (or, with same_tag_ok, already held under the same tag). ``"replay"``: held (under another tag
        when same_tag_ok). ``"full"``: no room. ``"quota"``: the owner holds its whole share (the store itself has room)."""
        with self._lock:
            self._purge(now)
            held = self._seen.get(key)
            if held is not None:
                return "ok" if same_tag_ok and held[1] == tag else "replay"
            if len(self._seen) >= self._capacity:
                return "full"
            if owner and self._owner_cap is not None and self._owned.get(owner, 0) >= self._owner_cap:
                return "quota"
            self._seen[key] = (expires_at, tag, owner)
            if owner:
                self._owned[owner] = self._owned.get(owner, 0) + 1
            heapq.heappush(self._heap, (expires_at, key))
            return "ok"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_uuid(value: Any) -> bool:
    """Only the canonical lower-case hyphenated form: one spelling per id, so string equality is identity."""
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def _refuse_constant(_: str) -> Any:
    raise ValueError("non-finite number")


def _claims(claims_bytes: bytes) -> dict[str, Any]:
    """The claims object from the received bytes, shape-checked (``IdentityError("bad_claims")``). Unknown claims are ignored."""
    try:
        out = json.loads(claims_bytes.decode("utf-8"), object_pairs_hook=_no_duplicate_keys, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        raise IdentityError("bad_claims") from None
    if not isinstance(out, dict) or any(name not in out for name in _REQUIRED_CLAIMS):
        raise IdentityError("bad_claims")

    def text(name: str, pattern: re.Pattern[str]) -> None:
        if not (isinstance(out[name], str) and pattern.match(out[name])):
            raise IdentityError("agent_id_missing" if name == "agent_id" else "bad_claims")

    for name, pattern in (("iss", re.compile(r"^[a-z][a-z-]{0,31}$")), ("kind", re.compile(r"^[a-z_]{1,32}$")), ("aud", _AUD_RE),
                          ("project", _PROJECT_RE), ("jti", _JTI_RE), ("agent_id", _AGENT_ID_RE)):
        text(name, pattern)
    if not all(_is_int(out[n]) and 0 <= out[n] < 1 << 40 for n in ("iat", "exp")) or out["exp"] <= out["iat"]:
        raise IdentityError("bad_claims")
    if not all(_canonical_uuid(out[n]) for n in ("user", "company")):
        raise IdentityError("bad_claims")
    if "agent_queue" in out and not (isinstance(out["agent_queue"], str) and _QUEUE_RE.match(out["agent_queue"])):
        raise IdentityError("bad_claims")
    if "parent_jti" in out and not (isinstance(out["parent_jti"], str) and _JTI_RE.match(out["parent_jti"])):
        raise IdentityError("bad_claims")
    return out


def _user_aliases(claims: dict[str, Any]) -> tuple[str, ...]:
    """The optional ``user_aliases`` claim of an operator token: a list of at most MAX_USER_ALIASES user ids (``IdentityError("bad_claims")``
    when malformed). Absent is empty."""
    value = claims.get("user_aliases")
    if "user_aliases" not in claims:
        return ()
    if not isinstance(value, list) or len(value) > MAX_USER_ALIASES or not all(isinstance(a, str) and USER_ID_RE.fullmatch(a) for a in value):
        raise IdentityError("bad_claims")
    return tuple(value)


class GatewayIdentity:
    """Checks the gateway signature and the identity tokens. One instance per process (the replay stores are in memory).

    ``pubkeys`` empty -> every call is refused (``no_verify_key``). ``started_at`` is the process-start floor for ``ts`` and ``iat``.
    """

    def __init__(self, *, project_num: str, pubkeys: Mapping[str, Ed25519PublicKey], signature_skew_s: float = DEFAULT_SIGNATURE_SKEW_S,
                 token_skew_s: float = DEFAULT_TOKEN_SKEW_S, store_max: int = DEFAULT_STORE_MAX, clock: Callable[[], float] = time.time,
                 started_at: float | None = None, agent_share: float = DEFAULT_AGENT_SHARE) -> None:
        self.project_num = str(project_num or "").strip()
        self.pubkeys = dict(pubkeys)
        if not 0 < float(signature_skew_s) <= MAX_ALLOWED_SKEW_S:  # also False for NaN
            raise ValueError(f"signature_skew_s must be within (0, {MAX_ALLOWED_SKEW_S:g}]")
        if not 0 <= float(token_skew_s) <= MAX_ALLOWED_SKEW_S:
            raise ValueError(f"token_skew_s must be within [0, {MAX_ALLOWED_SKEW_S:g}]")
        self.signature_skew_s = float(signature_skew_s)
        self.token_skew_s = float(token_skew_s)
        self._clock = clock
        self._started_at = math.floor(float(_PROCESS_START if started_at is None else started_at))
        if not 0 < float(agent_share) <= 1:
            raise ValueError("agent_share must be within (0, 1]")
        self._nonces = _ExpiryStore(store_max)
        self._jtis = _ExpiryStore(store_max, owner_cap=max(1, int(int(store_max) * float(agent_share))))
        self._logged_at: dict[str, float] = {}
        self._full_lock = threading.Lock()

    @property
    def kids(self) -> list[str]:
        return sorted(self.pubkeys)

    def _log_once(self, what: str, level: int, message: str, *args: Any) -> None:
        mono = time.monotonic()
        with self._full_lock:
            last = self._logged_at.get(what)
            if last is not None and mono - last < _LOG_EVERY_S:
                return
            self._logged_at[what] = mono
        _LOG.log(level, message, *args)

    def _log_store_full(self, which: str) -> None:
        self._log_once(f"full:{which}", logging.ERROR, "gateway identity: the %s store is full of unexpired entries; refusing new requests", which)

    def _log_agent_quota(self, agent_id: str) -> None:
        # the agent id is a verified claim (letters, digits, . _ : -; at most 128): safe to log. One line a minute for all agents.
        self._log_once("quota", logging.ERROR, "gateway identity: agent %r holds its whole share of the token-id store; refusing its new tokens "
                       "(the other agents are served)", agent_id)

    def _note_fill(self, which: str, store: _ExpiryStore) -> None:
        """A warning, once a minute, while a store holds STORE_HIGH_WATER of its capacity or more (before it refuses anybody)."""
        if len(store) >= STORE_HIGH_WATER * store.capacity:
            self._log_once(f"high:{which}", logging.WARNING, "gateway identity: the %s store is %d%% full (%d of %d); raise identity_store_max "
                           "(IT_SUPPORT_IDENTITY_STORE_MAX) before it refuses new requests", which, 100 * len(store) // store.capacity, len(store), store.capacity)

    def _ready(self) -> None:
        if not self.project_num:
            raise IdentityError("no_project")
        if not self.pubkeys:
            raise IdentityError("no_verify_key")

    # -- the signed request

    def verify_signature(self, *, method: str, path: str, headers: Any, body: bytes) -> SignedRequest:
        """Check the signature of one request; ``IdentityError`` otherwise. Order: keys, duplicates, format, kid, signature, then
        floor, window, project and the nonce (so an unsigned caller learns nothing about the window and cannot fill the store)."""
        self.precheck_signature(headers)  # a second copy of a signed header would be read by nobody and signed by nobody
        kid, ts, nonce, sig = _parse_signature(header_values(headers, SIGNATURE_HEADER)[0])
        pub = self.pubkeys[kid]
        try:
            pub.verify(sig, canonical_bytes(method=method, path=path, body_sha256=hashlib.sha256(body or b"").hexdigest(), ts=ts, nonce=nonce,
                                            headers=headers))
        except (InvalidSignature, ValueError):
            raise IdentityError("bad_signature") from None
        now = float(self._clock())
        if ts < self._started_at:
            raise IdentityError("before_start")
        if now - ts > self.signature_skew_s:
            raise IdentityError("expired")
        if ts - now > self.signature_skew_s:
            raise IdentityError("future")

        def one(name: str) -> str:
            vals = header_values(headers, name)
            return vals[0].strip() if vals else ""

        if one(PROJECT_HEADER) != self.project_num:
            raise IdentityError("wrong_project")
        seen = self._nonces.claim(nonce, ts + self.signature_skew_s, now)
        if seen == "replay":
            raise IdentityError("replay")
        if seen == "full":
            self._log_store_full("nonce")
            raise IdentityError("store_full")
        self._note_fill("nonce", self._nonces)
        return SignedRequest(kid=kid, ts=ts, nonce=nonce, project=one(PROJECT_HEADER), company=one(COMPANY_HEADER), user=one(USER_HEADER),
                             agent_header=one("X-ABT-Agent"))

    # -- the tokens

    @staticmethod
    def _parse_token(value: str) -> tuple[str, bytes, bytes]:
        """(kid, claims bytes, signature) of a token's text; ``malformed_token`` otherwise. Nothing is verified here."""
        if not value or len(value) > _TOKEN_MAX_LEN or not value.isascii():
            raise IdentityError("malformed_token")
        parts = value.strip().split(";")
        if len(parts) != 4 or parts[0] != _VERSION:
            raise IdentityError("malformed_token")
        kv: dict[str, str] = {}
        for p in parts[1:]:
            k, sep, v = p.partition("=")
            if not sep or k in kv:
                raise IdentityError("malformed_token")
            kv[k] = v
        if set(kv) != {"kid", "c", "sig"} or not _KID_RE.match(kv["kid"]):
            raise IdentityError("malformed_token")
        try:
            claims_bytes, sig = _b64url_decode(kv["c"]), _b64url_decode(kv["sig"])
        except ValueError:
            raise IdentityError("malformed_token") from None
        if len(sig) != 64 or not claims_bytes:
            raise IdentityError("malformed_token")
        return kv["kid"], claims_bytes, sig

    def precheck_signature(self, headers: Any) -> None:
        """The checks of ``verify_signature`` that need no body: keys, duplicate headers, signature format, known kid. ``IdentityError``
        otherwise. Run before the request body is read, so an unauthenticated caller cannot make the relay buffer or hash one."""
        self._ready()
        if any(len(header_values(headers, n)) > 1 for n in (*SIGNED_HEADERS, *GATEWAY_HEADERS)):
            raise IdentityError("duplicate_header")
        sig_vals = header_values(headers, SIGNATURE_HEADER)
        if not sig_vals or not sig_vals[0].strip():
            raise IdentityError("missing_signature")
        try:
            kid = _parse_signature(sig_vals[0])[0]
        except ValueError:
            raise IdentityError("malformed_signature") from None
        if kid not in self.pubkeys:
            raise IdentityError("unknown_key")

    def precheck_operator(self, headers: Any) -> None:
        """The body-free checks of ``verify_operator``: keys, one token header, token format, known kid."""
        self._ready()
        vals = header_values(headers, OPERATOR_TOKEN_HEADER)
        if len(vals) > 1:
            raise IdentityError("duplicate_header")
        if not vals or not vals[0].strip():
            raise IdentityError("missing_token")
        if self._parse_token(vals[0])[0] not in self.pubkeys:
            raise IdentityError("unknown_key")

    def _verified_claims(self, value: str, kind: str) -> tuple[dict[str, Any], str, tuple[str, ...]]:
        """Claims (and the operator's validated aliases) of ``value`` after the signature and every time and shape rule, but BEFORE the jti is recorded."""
        kid, claims_bytes, sig = self._parse_token(value)
        pub = self.pubkeys.get(kid)
        if pub is None:
            raise IdentityError("unknown_key")
        try:
            # The bytes as received: never re-serialised, so a differently spelled copy of the same claims cannot verify.
            pub.verify(sig, TOKEN_DOMAIN.encode("ascii") + b"\n" + claims_bytes)
        except InvalidSignature:
            raise IdentityError("bad_signature") from None
        claims = _claims(claims_bytes)
        if claims["iss"] != TOKEN_ISSUER:
            raise IdentityError("bad_claims")
        if claims["kind"] != kind:
            raise IdentityError("wrong_kind")
        aliases = _user_aliases(claims) if kind == KIND_OPERATOR else ()
        if claims["aud"] != AUDIENCE:
            raise IdentityError("wrong_audience")
        if claims["project"] != self.project_num:
            raise IdentityError("wrong_project")
        now = float(self._clock())
        if claims["iat"] < self._started_at:
            raise IdentityError("before_start")
        if now - claims["exp"] > self.token_skew_s:
            raise IdentityError("expired")
        if claims["iat"] - now > self.token_skew_s:
            raise IdentityError("not_yet_valid")
        if claims["exp"] - claims["iat"] > MAX_LIFETIME_S[kind]:
            raise IdentityError("lifetime")
        return claims, kid, aliases

    def _token(self, headers: Any, header: str, kind: str, signed: SignedRequest | None, use: str | None) -> VerifiedToken:
        self._ready()
        vals = header_values(headers, header)
        if len(vals) > 1:
            raise IdentityError("duplicate_header")
        if not vals or not vals[0].strip():
            raise IdentityError("missing_token")
        claims, kid, aliases = self._verified_claims(vals[0], kind)
        if signed is not None:  # bind the token to the request the gateway signed (uuids compare case-insensitively)
            if claims["user"] != signed.user.lower():
                raise IdentityError("user_mismatch")
            if claims["company"] != signed.company.lower():
                raise IdentityError("company_mismatch")
            if claims["project"] != signed.project:
                raise IdentityError("wrong_project")
        if use == USE_REPLY and claims["exp"] - claims["iat"] > REPLY_MAX_LIFETIME_S + self.token_skew_s:
            raise IdentityError("lifetime")
        # Recorded last, only for a token that passed every check above.
        now = float(self._clock())
        held = self._jtis.claim(claims["jti"], claims["exp"] + self.token_skew_s, now, use or "tool",
                                same_tag_ok=use == USE_PUSH,  # a push token serves one connection's requests; every other use is single
                                owner=claims["agent_id"])
        if held == "replay":
            raise IdentityError("replay")
        if held == "full":
            self._log_store_full("jti")
            raise IdentityError("store_full")
        if held == "quota":
            self._log_agent_quota(claims["agent_id"])
            raise IdentityError("store_full")
        self._note_fill("jti", self._jtis)
        return VerifiedToken(kind=kind, user=claims["user"], company=claims["company"], agent_id=claims["agent_id"], jti=claims["jti"],
                             iat=claims["iat"], exp=claims["exp"], kid=kid, agent_queue=str(claims.get("agent_queue") or ""),
                             user_aliases=aliases)

    def verify_delegated(self, headers: Any, signed: SignedRequest) -> VerifiedToken:
        """The delegated token of a signed ``tools/call``, bound to the signed headers; its jti is spent."""
        return self._token(headers, DELEGATED_TOKEN_HEADER, KIND_DELEGATED, signed, None)

    def verify_operator(self, headers: Any, *, use: str) -> VerifiedToken:
        """The operator token of a push request (``use=push``) or of POST /bot/reply (``use=reply``).

        A reply token lives at most 60 s (+ skew), is single-use and must not have been seen on push; a push token may be shown on
        every request of its connection but never after it was spent on a reply."""
        if use not in (USE_PUSH, USE_REPLY):
            raise ValueError(use)
        return self._token(headers, OPERATOR_TOKEN_HEADER, KIND_OPERATOR, None, use)

    def health(self) -> dict[str, Any]:
        """Key ids only, never key material."""
        return {"identity_kids": self.kids}


def check_modes(raw: str) -> tuple[str, ...]:
    """The canonical auth modes from ``bearer`` | ``bearer,gateway`` | ``gateway`` (order and spaces free); ``ValueError`` otherwise."""
    modes = {p.strip().lower() for p in raw.split(",")}
    if not modes or not modes <= {"bearer", "gateway"}:
        raise ValueError("auth_modes (IT_SUPPORT_AUTH_MODES) must be bearer, bearer,gateway or gateway")
    return tuple(m for m in ("bearer", "gateway") if m in modes)
