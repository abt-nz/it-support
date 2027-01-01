# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Relay settings. One frozen dataclass: an optional TOML file (IT_SUPPORT_CONFIG) overridden by IT_SUPPORT_* env vars,
read once (tests build their own)."""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import tomllib
import uuid
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping, Union
from urllib.parse import urlsplit

from .auth.gateway_identity import MAX_ALLOWED_SKEW_S, check_modes, parse_pubkeys
from .findtext import LANG_RE

# The web viewer ships as package data next to this module.
VIEWER_DIR = Path(__file__).resolve().parent / "viewer"

ENV_PREFIX = "IT_SUPPORT_"
CONFIG_ENV = ENV_PREFIX + "CONFIG"

_LOG = logging.getLogger("support.config")

# instance_id goes into the quick trailer (the daemon takes at most 32 bytes, no control characters), file names
# (<exe stem>-<id>.msi), Content-Disposition and the msiexec command line.
INSTANCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
# Settings that were removed and are still accepted in an old config file: ignored with a warning.
REMOVED_SETTINGS = frozenset({"bot_url", "brand_state_dir"})

ADMIN_HASH_RE = re.compile(r"[0-9a-fA-F]{64}")
BOT_TOKEN_RE = re.compile(r"[\x21-\x7e]{32,512}")

# Brand (https://abt.nz/it-support/en/docs/branding/): the names the MSI and the offered downloads carry. They reach the wixl command line, the
# MSI tables and file names, so each has a strict character set. The defaults are the it-support brand and match the
# daemon's defaults (daemon/brand); a rebranded daemon build needs the same values here.
BRAND_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()-]{0,63}")  # product, manufacturer, registry subkey
BRAND_SERVICE_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
BRAND_EXE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,59}\.exe")
BRAND_GUID_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
BRAND_OPTIONAL_GUID_RE = re.compile(f"(?:{BRAND_GUID_RE.pattern})?")  # empty = derived
DEFAULT_UPGRADE_CODE = "5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C"
# Windows Installer component GUIDs of installer/support.wxs. They are fixed per brand: the late RemoveExistingProducts
# of a major upgrade relies on the old and the new product sharing them. Every brand (the default one included) derives
# its own pair from its UpgradeCode, so two brands never share a component GUID with different key paths. A fleet that
# is already installed must pin the pair its installed MSI used (brand_service_component_guid /
# brand_enroll_component_guid, https://abt.nz/it-support/en/docs/branding/).
_BRAND_PATTERNS = {"brand_product": BRAND_TEXT_RE, "brand_manufacturer": BRAND_TEXT_RE, "brand_service": BRAND_SERVICE_RE,
                   "brand_exe": BRAND_EXE_RE, "brand_upgrade_code": BRAND_GUID_RE, "brand_registry_key": BRAND_TEXT_RE,
                   "brand_service_component_guid": BRAND_OPTIONAL_GUID_RE, "brand_enroll_component_guid": BRAND_OPTIONAL_GUID_RE}

IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


# Operators connected to one PC at once (relay and daemon both enforce it). One session per PC, up to this many participants.
MAX_OPERATORS = 3

# Support sessions running on one PC at once (feature multi_session: one per Windows user; the daemon enforces the same cap).
MAX_PC_SESSIONS = 8

# Quick support (PROTOCOL.md "Quick support"): the tool refuses while the published release is older than this.
# UTC yyyymmddHHMM, compared with the date part of manifest.version (`<snap>-<date>-<sha>`).
QUICK_MIN_RELEASE = "202611131600"

# session_start worst case at the daemon = consent + 25 s (hello 10 + grace 5 + indicator 10).
OPEN_WAIT_MARGIN_S = 30.0
OPEN_WAIT_MIN_MARGIN_S = 20.0


@dataclass(frozen=True)
class Brand:
    """The names the daemon and its MSI carry, as one value (Settings.brand). Defaults = the it-support brand."""

    product: str = "IT Support"
    manufacturer: str = "it-support"
    service: str = "ItSupport"
    exe: str = "it-support.exe"
    upgrade_code: str = DEFAULT_UPGRADE_CODE
    # Component GUIDs of the exe/service component and of the enrollment registry component. Empty = the brand's own
    # (see component_guids).
    service_component_guid: str = ""
    enroll_component_guid: str = ""
    # The registry subkey below SOFTWARE\<manufacturer> that the MSI writes EnrollUrl/EnrollKey to. Empty = the product
    # name. An installed fleet's exes read a fixed subkey, so it is independent of the product name.
    registry_key: str = ""

    @property
    def registry_subkey(self) -> str:
        """The effective registry subkey: registry_key, else the product name (daemon brand.RegistrySubkey())."""
        return self.registry_key or self.product

    @property
    def component_guids(self) -> tuple[str, str]:
        """(service component, enrollment component) GUIDs: the explicit values, else a pair derived from the brand's
        UpgradeCode (stable, and different per brand)."""
        base = uuid.UUID(self.upgrade_code)
        service, enroll = (str(uuid.uuid5(base, f"it-support/{name}")).upper() for name in ("SupportService", "SupportEnroll"))
        return (self.service_component_guid.upper() or service, self.enroll_component_guid.upper() or enroll)

    @property
    def unpinned_rebrand(self) -> bool:
        """A non-default UpgradeCode with a component GUID that is not pinned (an installed fleet would lose its service)."""
        return self.upgrade_code.upper() != DEFAULT_UPGRADE_CODE and not (self.service_component_guid and self.enroll_component_guid)

    @property
    def exe_stem(self) -> str:
        """The exe name without `.exe`: the prefix of the offered file names."""
        return self.exe[:-4]


@dataclass(frozen=True)
class Settings:
    # Single-instance relay. The id goes on the wire unchanged under its old name `project_num` (PoP message, enroll
    # answer, quick trailer) and into the file names offered to users.
    instance_id: str = "1"
    # sqlite database and built MSIs.
    data_dir: Path = Path("/var/lib/it-support/data")
    # Journal, recordings and the per-user tmp slot (MCP file hand-off).
    storage_dir: Path = Path("/var/lib/it-support/storage")
    # Where the forced journal and the session recordings are kept. Empty = under storage_dir (support/journal, support/recordings), as before.
    # Set them to keep both OFF the storage tree that is shared with other tools (the per-user tmp slot lives there). Changing a path does not move
    # what is already written: the relay warns at start when the old default location holds data.
    journal_dir: str = ""
    recordings_dir: str = ""
    # Signed release (manifest + daemon EXE) the installer and quick EXE are built from.
    dist_dir: Path = Path("/var/lib/it-support/dist")
    viewer_dir: Path = VIEWER_DIR
    wxs_path: Path = Path("/app/installer/support.wxs")
    # Public base of the relay as the PCs and browsers reach it, e.g. https://support.example.com (no trailing /).
    public_url: str = ""
    # Optional web-site base for viewer links when it differs from public_url (same-origin link in a web chat).
    web_base: str = ""
    # Webhook that receives event notices (https://abt.nz/it-support/en/docs/notifications/). Empty = disabled: notices are skipped.
    notify_webhook_url: str = ""
    # Optional secret: when set, every notice carries an HMAC-SHA256 signature header.
    notify_webhook_secret: str = field(default="", repr=False)
    # /mcp and the OAuth endpoints accept only clients from these networks (403 before any auth). Empty = allow all.
    mcp_allowed_networks: tuple[IPNetwork, ...] = ()
    # Admin HTTP API (https://abt.nz/it-support/en/docs/operators-and-tokens/ "Admin API"): sha256 (64 hex) of the admin token; empty = the API is off (404). Only clients
    # from admin_allowed_networks reach it; empty = nobody (403).
    admin_token_sha256: str = field(default="", repr=False)
    admin_allowed_networks: tuple[IPNetwork, ...] = ()
    # Bearer token of the operator bot for POST /bot/reply (https://abt.nz/it-support/en/docs/notifications/ "Reply endpoint"). Empty = the endpoint is off (404).
    bot_token: str = field(default="", repr=False)
    # Authentication modes of /mcp and POST /bot/reply (https://abt.nz/it-support/en/docs/operators-and-tokens/, "Gateway identity"): bearer | bearer,gateway | gateway.
    auth_modes: str = "bearer"
    # Public keys (standard base64 of the raw 32 bytes, comma-separated) of the gateway whose signed identity the relay accepts.
    identity_pubkeys: str = field(default="", repr=False)
    # Public keys (same format; one or two) of the release signature. Set = installers only from a release whose manifest.sig and exe
    # pass the check (dist.py); empty = not checked.
    release_pubkeys: str = field(default="", repr=False)
    # Longest life of one SSE stream opened with an operator identity token (the stream also ends at the token's exp + 30 s).
    identity_stream_max_s: float = 600.0
    # Clock skew accepted on a request signature, and on both ends of a token's [iat, exp].
    identity_skew_s: float = 60.0
    identity_token_skew_s: float = 30.0
    # Cap on the agents-mode `support_request` notices of ONE pool per rolling hour (0 = no cap). A pool over it is not told again until the hour
    # passes (the requests stay in the queue; the bot-mode events of a pool with responsible operators are never capped).
    pool_notice_max_per_hour: int = 0
    # Entries each replay store (signature nonces, token ids) holds; when full, new requests are refused, never an old entry dropped.
# One agent's tokens may hold at most a quarter of the token-id store; both stores log a warning from 80 percent full.
    identity_store_max: int = 50000
    # OAuth: dynamic client registrations per IP per hour, wrong operator tokens at the login page per IP per 10 minutes,
    # and the cap on registered clients.
    oauth_register_per_hour: int = 30
    oauth_login_fail_per_10min: int = 5
    oauth_max_clients: int = 1000
    # Proxies whose X-Forwarded-For is believed. Empty = the client is the socket peer.
    trusted_proxies: tuple[IPNetwork, ...] = ()
    ffmpeg: str = "ffmpeg"
    wixl: str = "wixl"
    # Tesseract language codes of support_find_text and support_read_text (OCR of the PC screen), joined by `+`; the packs must be installed on the relay.
    ocr_lang: str = "eng+rus"
    # Brand of the MSI and the downloads (https://abt.nz/it-support/en/docs/branding/). brand_upgrade_code is the MSI UpgradeCode GUID: a rebranded
    # fleet must keep the code its installed MSIs carry, or the new MSI installs side by side instead of upgrading.
    brand_product: str = Brand.product  # display name: MSI ProductName, install directory, service display name
    brand_manufacturer: str = Brand.manufacturer
    brand_service: str = Brand.service  # Windows service name
    brand_exe: str = Brand.exe  # exe file name in the MSI and in the offered file names
    brand_upgrade_code: str = Brand.upgrade_code
    brand_registry_key: str = Brand.registry_key  # registry subkey below SOFTWARE\<manufacturer>; empty = brand_product
    # MSI component GUIDs; empty = derived from brand_upgrade_code.
    brand_service_component_guid: str = Brand.service_component_guid
    brand_enroll_component_guid: str = Brand.enroll_component_guid
    heartbeat_s: float = 20.0  # keep it below dead_after_s and at most 200: the agent takes 10 minutes of silence for a dead connection
    dead_after_s: float = 60.0
    hello_timeout_s: float = 15.0
    proof_timeout_s: float = 5.0
    # Refuse every session, join and logon-screen session on an installed PC that the PC user did not allow (mode=no_prompt -> consent_required).
    # A quick-support PC is exempt: its user started the program.
    require_consent: bool = False
    consent_timeout_s: float = 60.0
    # Must exceed the daemon's worst case for session_start: helper hello 10 s + consent + grace 5 s + indicator 10 s
    # = consent + 25 s. from_env derives it as consent_timeout_s + 30 s and refuses an override <= consent + 20 s.
    open_wait_s: float = 90.0
    idle_s: float = 30 * 60.0
    hold_max_s: float = 1800.0  # longest hold of support_session_hold; 0 = the tool is off
    max_session_s: float = 8 * 3600.0
    stream_start_s: float = 20.0
    ticket_ttl_s: float = 600.0
    link_reuse_window_s: float = 3600.0
    installer_ticket_ttl_s: float = 24 * 3600.0
    quick_ticket_ttl_s: float = 24 * 3600.0
    quick_max_pending: int = 5  # unused unexpired quick tickets per issuer
    quick_max_downloads: int = 3  # per ticket; the ticket is spent at enroll, not at download
    quick_orphan_s: float = 120.0  # a quick PC without tunnel and session this long after enroll is revoked
    max_tunnels: int = 1000
    max_preauth: int = 200
    enroll_per_min: int = 20
    enroll_new_per_day: int = 200  # new PCs per install key in 24 h; 0 = no limit
    handshake_per_min: int = 120
    enroll_bad_key_per_10min: int = 5
    min_free_mb: int = 200  # free MB a recorded session needs to start; also sets the disk notices (disk_space.py), 0 switches them off
    recorder_interval_s: float = 0.5
    recorder_keepalive_s: float = 2.0
    recorder_max_mpixels: int = 512  # canvases of all recorders together, millions of pixels
    recording_max_mb: int = 16384  # one recording
    quick_recording_max_mb: int = 4096  # one recording of a quick PC; unset = this or recording_max_mb when smaller
    op_timeout_s: float = 30.0
    file_max_bytes: int = 100 * 1024 * 1024
    # one-time links with which an agent uploads a file into the storage or downloads one that a support tool saved for it (file_links.py)
    file_links: bool = True
    watchdog_s: float = 2.0
    # MCP push (PROTOCOL.md §H "MCP transport"): sessions made by `initialize`, the SSE stream of `GET /mcp`.
    mcp_session_ttl_s: float = 3600.0
    mcp_sessions_per_operator: int = 16
    mcp_event_buffer: int = 256
    mcp_sse_ping_s: float = 15.0
    # Background exec jobs (PROTOCOL.md §A "Background jobs", §H support_exec background=true).
    job_default_timeout_s: int = 1800
    job_max_timeout_s: int = 7200
    job_max_per_session: int = 4
    # Support requests of PC users (PROTOCOL.md "Support requests (PC user <-> support)").
    request_ring: int = 200
    request_rate_per_min: int = 10
    request_reply_rate_per_min: int = 10
    request_max_open_per_pc: int = 20
    request_idle_close_s: float = 7 * 86400.0
    request_retention_days: int = 90
    requests_autosubscribe: bool = True
    extra: dict = field(default_factory=dict)

    @property
    def brand(self) -> Brand:
        return Brand(product=self.brand_product, manufacturer=self.brand_manufacturer, service=self.brand_service, exe=self.brand_exe,
                     upgrade_code=self.brand_upgrade_code, registry_key=self.brand_registry_key,
                     service_component_guid=self.brand_service_component_guid, enroll_component_guid=self.brand_enroll_component_guid)

    @property
    def auth_mode_set(self) -> tuple[str, ...]:
        """The enabled modes: ("bearer",), ("bearer", "gateway") or ("gateway",)."""
        return check_modes(self.auth_modes)

    @property
    def journal_root(self) -> Path:
        """The directory that holds the PC journals (``<name>_<pcid8>.log``)."""
        return Path(self.journal_dir) if self.journal_dir else self.storage_dir / "support" / "journal"

    @property
    def recordings_root(self) -> Path:
        """The directory that holds the recordings (``<name>_<pcid8>/<day>/<session>.mkv``)."""
        return Path(self.recordings_dir) if self.recordings_dir else self.storage_dir / "support" / "recordings"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        """Defaults < TOML file (path in IT_SUPPORT_CONFIG; keys = setting names) < IT_SUPPORT_<NAME> env vars.
        An unknown file key, an unreadable file or a bad value raises ValueError naming it."""
        env = os.environ if environ is None else environ
        values: dict[str, Any] = {}
        path = (env.get(CONFIG_ENV) or "").strip()
        if path:
            values.update(_read_file(Path(path)))
        for name in _SETTING_KINDS:
            raw = (env.get(ENV_PREFIX + name.upper()) or "").strip()
            if raw:
                values[name] = raw
        kw = {name: _coerce(name, _SETTING_KINDS[name], v) for name, v in values.items()}
        for name in ("public_url", "web_base"):
            if name in kw:
                kw[name] = kw[name].rstrip("/")
        if "notify_webhook_url" in kw:
            kw["notify_webhook_url"] = url = normalize_webhook_url(kw["notify_webhook_url"])  # the value the Notifier uses
            if url and not webhook_url_ok(url):
                raise ValueError("notify_webhook_url (IT_SUPPORT_NOTIFY_WEBHOOK_URL) must be an http(s) URL with a host, e.g. https://hooks.example.com/it-support")
        if "instance_id" in kw:
            kw["instance_id"] = kw["instance_id"].strip() or "1"
            if not INSTANCE_ID_RE.fullmatch(kw["instance_id"]):
                raise ValueError(f"instance_id (IT_SUPPORT_INSTANCE_ID)={kw['instance_id']!r} must be 1 to 32 characters: letters, digits, '.', '_' or '-', "
                                 "starting with a letter or digit")
        for name, pattern in _BRAND_PATTERNS.items():
            if name in kw and not pattern.fullmatch(kw[name]):
                raise ValueError(f"{name} ({ENV_PREFIX + name.upper()})={kw[name]!r} is not valid: expected {_BRAND_HINTS[name]}")
        if "admin_token_sha256" in kw:
            kw["admin_token_sha256"] = kw["admin_token_sha256"].strip().lower()
            if kw["admin_token_sha256"] and not ADMIN_HASH_RE.fullmatch(kw["admin_token_sha256"]):
                raise ValueError("admin_token_sha256 (IT_SUPPORT_ADMIN_TOKEN_SHA256) must be empty or 64 hex characters (the sha256 of the admin token)")
        if "auth_modes" in kw:
            try:
                kw["auth_modes"] = ",".join(check_modes(kw["auth_modes"]))
            except ValueError as exc:
                raise ValueError(str(exc)) from None
        if "identity_pubkeys" in kw:
            try:
                kw["identity_pubkeys"] = kw["identity_pubkeys"].strip()
                parse_pubkeys(kw["identity_pubkeys"])
            except ValueError as exc:
                raise ValueError(f"identity_pubkeys (IT_SUPPORT_IDENTITY_PUBKEYS): {exc}") from None
        if "release_pubkeys" in kw:
            try:
                value = kw["release_pubkeys"] = kw["release_pubkeys"].strip()
                parse_pubkeys(value)
                if value and not 1 <= sum(1 for part in value.split(",") if part.strip()) <= 2:  # "," must not switch the check off
                    raise ValueError("expected one or two public keys")
            except ValueError as exc:
                raise ValueError(f"release_pubkeys (IT_SUPPORT_RELEASE_PUBKEYS): {exc}") from None
        if not 0 < kw.get("identity_skew_s", cls.identity_skew_s) <= MAX_ALLOWED_SKEW_S:
            raise ValueError(f"identity_skew_s (IT_SUPPORT_IDENTITY_SKEW_S) must be greater than 0 and at most {MAX_ALLOWED_SKEW_S:g}")
        if not 0 <= kw.get("identity_token_skew_s", cls.identity_token_skew_s) <= MAX_ALLOWED_SKEW_S:
            raise ValueError(f"identity_token_skew_s (IT_SUPPORT_IDENTITY_TOKEN_SKEW_S) must be within 0..{MAX_ALLOWED_SKEW_S:g}")
        if not 1 <= kw.get("identity_stream_max_s", cls.identity_stream_max_s) <= 86400:
            raise ValueError("identity_stream_max_s (IT_SUPPORT_IDENTITY_STREAM_MAX_S) must be within 1..86400")
        if kw.get("pool_notice_max_per_hour", cls.pool_notice_max_per_hour) < 0:
            raise ValueError("pool_notice_max_per_hour (IT_SUPPORT_POOL_NOTICE_MAX_PER_HOUR) must be 0 (no cap) or more")
        if kw.get("enroll_new_per_day", cls.enroll_new_per_day) < 0:
            raise ValueError("enroll_new_per_day (IT_SUPPORT_ENROLL_NEW_PER_DAY) must be 0 (no limit) or more")
        for name in ("journal_dir", "recordings_dir"):
            if kw.get(name, "").strip():
                kw[name] = kw[name].strip()
                if "\x00" in kw[name] or not Path(kw[name]).is_absolute():
                    raise ValueError(f"{name} (IT_SUPPORT_{name.upper()}) must be an absolute path")
        if kw.get("identity_store_max", cls.identity_store_max) < 1:
            raise ValueError("identity_store_max (IT_SUPPORT_IDENTITY_STORE_MAX) must be at least 1")
        if "ocr_lang" in kw and not LANG_RE.fullmatch(kw["ocr_lang"]):
            raise ValueError("ocr_lang (IT_SUPPORT_OCR_LANG) must be Tesseract language codes joined by '+', e.g. eng+rus")
        if "bot_token" in kw and kw["bot_token"] and not BOT_TOKEN_RE.fullmatch(kw["bot_token"]):
            raise ValueError("bot_token (IT_SUPPORT_BOT_TOKEN) must be empty or 32 to 512 visible ASCII characters (no spaces)")
        for name in ("brand_upgrade_code", "brand_service_component_guid", "brand_enroll_component_guid"):
            if name in kw:
                kw[name] = kw[name].upper()
        if not 0 <= kw.get("link_reuse_window_s", cls.link_reuse_window_s) <= 86400:
            raise ValueError("link_reuse_window_s (IT_SUPPORT_LINK_REUSE_WINDOW_S) must be within 0..86400 (0 = single-use viewer links)")
        hold = kw.get("hold_max_s", cls.hold_max_s)
        if hold != 0 and not 60 <= hold <= 86400:
            raise ValueError("hold_max_s (IT_SUPPORT_HOLD_MAX_S) must be 0 (off) or within 60..86400")
        job_max = kw.get("job_max_timeout_s", cls.job_max_timeout_s)
        if not 1 <= job_max <= 7200:
            raise ValueError(f"job_max_timeout_s (IT_SUPPORT_JOB_MAX_TIMEOUT_S)={job_max} must be within 1..7200 (the PC's agent caps a job at 2 h)")
        job_def = kw.get("job_default_timeout_s", cls.job_default_timeout_s)
        if not 1 <= job_def <= job_max:
            raise ValueError(f"job_default_timeout_s (IT_SUPPORT_JOB_DEFAULT_TIMEOUT_S)={job_def} must be within 1..job_max_timeout_s ({job_max})")
        if not 1 <= kw.get("job_max_per_session", cls.job_max_per_session) <= 4:
            raise ValueError("job_max_per_session (IT_SUPPORT_JOB_MAX_PER_SESSION) must be within 1..4 (the PC's agent runs at most 4 jobs per session)")
        for name, lo in (("request_ring", 1), ("request_rate_per_min", 1), ("request_reply_rate_per_min", 1), ("request_max_open_per_pc", 1), ("request_retention_days", 1)):
            if name in kw and kw[name] < lo:
                raise ValueError(f"{name} ({ENV_PREFIX + name.upper()})={kw[name]} must be at least {lo}")
        if kw.get("request_idle_close_s", cls.request_idle_close_s) <= 0:
            raise ValueError("request_idle_close_s (IT_SUPPORT_REQUEST_IDLE_CLOSE_S) must be greater than 0")
        # 80 = recorder.PC_MAX_PIXELS in megapixels (what one PC may use, twice the cap of one monitor); this module does not import it
        if kw.get("recorder_max_mpixels", cls.recorder_max_mpixels) < 80:
            raise ValueError("recorder_max_mpixels (IT_SUPPORT_RECORDER_MAX_MPIXELS) must be at least 80")
        rec_max = kw.get("recording_max_mb", cls.recording_max_mb)
        if rec_max < 100:
            raise ValueError("recording_max_mb (IT_SUPPORT_RECORDING_MAX_MB) must be at least 100")
        if "quick_recording_max_mb" not in kw:
            kw["quick_recording_max_mb"] = min(cls.quick_recording_max_mb, rec_max)
        elif not 100 <= kw["quick_recording_max_mb"] <= rec_max:
            raise ValueError(f"quick_recording_max_mb (IT_SUPPORT_QUICK_RECORDING_MAX_MB) must be within 100..recording_max_mb ({rec_max})")
        consent_s = kw.get("consent_timeout_s", cls.consent_timeout_s)
        if "open_wait_s" in kw:
            if kw["open_wait_s"] <= consent_s + OPEN_WAIT_MIN_MARGIN_S:
                raise ValueError(
                    f"open_wait_s (IT_SUPPORT_OPEN_WAIT_S)={kw['open_wait_s']:g} must exceed consent_timeout_s "
                    f"(IT_SUPPORT_CONSENT_TIMEOUT_S) + {OPEN_WAIT_MIN_MARGIN_S:g} s ({consent_s + OPEN_WAIT_MIN_MARGIN_S:g}): "
                    "the daemon's session_start takes up to consent + 25 s")
        else:
            kw["open_wait_s"] = consent_s + OPEN_WAIT_MARGIN_S
        return cls(**kw)


_BRAND_HINTS = {
    "brand_product": "1 to 64 characters: letters, digits, space, '.', '_', '(', ')' or '-', starting with a letter or digit",
    "brand_manufacturer": "1 to 64 characters: letters, digits, space, '.', '_', '(', ')' or '-', starting with a letter or digit",
    "brand_service": "1 to 64 characters: letters, digits or '_'",
    "brand_exe": "a file name ending in .exe: letters, digits, '.', '_' or '-', starting with a letter or digit",
    "brand_registry_key": "1 to 64 characters: letters, digits, space, '.', '_', '(', ')' or '-', starting with a letter or digit",
    "brand_upgrade_code": "a GUID such as 5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C",
    "brand_service_component_guid": "empty or a GUID such as AAAAAAAA-1111-4222-8333-444444444444",
    "brand_enroll_component_guid": "empty or a GUID such as BBBBBBBB-1111-4222-8333-444444444444",
}


def normalize_webhook_url(raw: str) -> str:
    """The one normalisation of notify_webhook_url: config validates this value and the Notifier posts to it."""
    return raw.strip()


def webhook_url_ok(url: str) -> bool:
    """An http(s) URL with a host and no whitespace or control characters."""
    if not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    try:
        sp = urlsplit(url)
        sp.port  # noqa: B018 — raises ValueError for a bad port
        return sp.scheme.lower() in ("http", "https") and bool(sp.hostname)
    except ValueError:
        return False


def _kind(default: Any) -> str:
    if isinstance(default, tuple):
        return "networks"
    return "Path" if isinstance(default, Path) else type(default).__name__


# setting name -> value kind (str | Path | float | int | networks), from the dataclass defaults.
_SETTING_KINDS: dict[str, str] = {f.name: _kind(f.default) for f in fields(Settings) if f.name != "extra"}


def parse_networks(value: Any, name: str = "networks") -> tuple[IPNetwork, ...]:
    """Comma-separated CIDRs (or a list of them); a bare address is a /32 or /128. Empty = none."""
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not all(isinstance(i, str) for i in items):
        raise ValueError(f"{name}: expected a comma-separated string or a list of CIDR strings")
    out = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        try:
            out.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise ValueError(f"{name}: {item!r} is not a CIDR network") from None
    return tuple(out)


def _coerce(name: str, kind: str, value: Any) -> Any:
    """One setting from a TOML value or an env string."""
    env = ENV_PREFIX + name.upper()
    try:
        if kind == "networks":
            return parse_networks(value, name)
        if kind == "bool":
            if isinstance(value, bool):
                return value
            word = value.strip().lower() if isinstance(value, str) else ""
            if word in ("true", "1", "yes", "on"):
                return True
            if word in ("false", "0", "no", "off"):
                return False
            raise TypeError
        if isinstance(value, bool):
            raise TypeError
        if kind in ("str", "Path"):
            if not isinstance(value, str):
                raise TypeError
            return Path(value) if kind == "Path" else value
        if kind == "float":
            if isinstance(value, str):
                return float(value)
            if isinstance(value, (int, float)):
                return float(value)
            raise TypeError
        if kind == "int":
            if isinstance(value, str):
                return int(value)
            if isinstance(value, int):
                return value
            raise TypeError
    except (TypeError, ValueError) as exc:
        if kind == "networks":
            raise ValueError(f"{name} ({env}): {exc}") from None
        shown = "" if name == "release_pubkeys" else f"={value!r}"
        raise ValueError(f"{name} ({env}){shown} is not a valid {kind}") from None
    raise AssertionError(kind)


def _read_file(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError as exc:
        raise ValueError(f"{CONFIG_ENV}: cannot read {path} ({exc.__class__.__name__})") from None
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{CONFIG_ENV}: {path} is not valid TOML ({exc})") from None
    for key in list(data):
        if key in REMOVED_SETTINGS:
            _LOG.warning("%s: the setting %r was removed and is ignored; delete it from the file", path, key)
            del data[key]
        elif key not in _SETTING_KINDS:
            raise ValueError(f"{path}: unknown setting {key!r}")
    return data
