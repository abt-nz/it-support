# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Regenerates vectors.json: gateway identity vectors made by the SIGNER's own reference code (the signing side of the gateway
that the relay's verifier must interoperate with). Deterministic (fixed test keys, fixed times, fixed nonces).

Run:  python -I generate.py <directory holding the reference gateway_identity.py> <output vectors.json>

The reference module is imported read-only; nothing is written next to it. The keys below are public test keys, never real ones."""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

ref_dir, out_path = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
sys.path.insert(0, str(ref_dir))
sys.dont_write_bytecode = True
import gateway_identity as ref  # noqa: E402

SEED_A = bytes(range(1, 33))
SEED_B = bytes(range(64, 96))  # a second key, never configured on the relay: the "unknown kid" signer
KEY_A = ref.load_signing_key(base64.b64encode(SEED_A).decode())
KEY_B = ref.load_signing_key(base64.b64encode(SEED_B).decode())
PUB_A = ref.public_key_b64(base64.b64encode(SEED_A).decode())
PUB_B = ref.public_key_b64(base64.b64encode(SEED_B).decode())

NOW = 1_800_000_000
STARTED_AT = NOW - 3600
PROJECT = "1901"
COMPANY = "c0c0c0c0-0000-4000-8000-000000000001"
ALICE = "11111111-1111-4111-8111-111111111111"
BOB = "22222222-2222-4222-8222-222222222222"
AGENT_ID = "support-main"
BODY_LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, separators=(",", ":"))
BODY_CALL = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}},
                       separators=(",", ":"))


def ident(user: str = ALICE, project: str = PROJECT, agent: str = "support", task: str = "", run: str = "") -> list[list[str]]:
    out = [["X-ABT-Project-Num", project], ["X-ABT-Company-Id", COMPANY], ["X-ABT-User-Id", user], ["X-ABT-Agent", agent]]
    if task:
        out.append(["X-ABT-Task-Id", task])
    if run:
        out.append(["X-ABT-Run-Id", run])
    return out


def sig_case(name: str, *, method="POST", path="/mcp", body=BODY_LIST, headers=None, ts=NOW, nonce=None, key=KEY_A, aud="support",
             sign_method=None, sign_path=None, sign_body=None, extra_headers=None, expect="ok", note="") -> dict:
    headers = headers if headers is not None else ident()
    nonce = nonce or ("n-" + hashlib.sha256(name.encode()).hexdigest()[:20])
    hmap = {k: v for k, v in headers}
    signed_body = body if sign_body is None else sign_body
    header = ref.sign_headers(key=key, aud=aud, method=sign_method or method, path=sign_path or path, body=signed_body.encode(),
                              headers=hmap, now=ts, nonce=nonce)
    canon = ref.canonical_bytes(aud=aud, method=sign_method or method, path=sign_path or path,
                                body_sha256=hashlib.sha256(signed_body.encode()).hexdigest(), ts=ts, nonce=nonce, headers=hmap)
    sent = [list(h) for h in headers] + [list(h) for h in (extra_headers or [])] + [[ref.SIGNATURE_HEADER, header]]
    return {"name": name, "note": note, "now": NOW, "method": method, "path": path, "body": body, "headers": sent,
            "canonical": canon.decode("utf-8"), "expect": expect}


def claims(kind: str, *, user=ALICE, company=COMPANY, agent_id=AGENT_ID, project=PROJECT, aud="support", iat=NOW - 5, life=600, jti=None,
           **extra) -> dict:
    c = {"iss": "gateway", "kind": kind, "aud": aud, "project": project, "iat": iat, "exp": iat + life,
         "jti": jti or ("j-" + hashlib.sha256(f"{kind}{aud}{project}{user}{iat}{life}{extra}".encode()).hexdigest()[:20]),
         "user": user, "company": company, "agent_id": agent_id, "agent_queue": "support", "adm": False}
    if kind == "delegated":
        c["parent_jti"] = "p-" + hashlib.sha256(b"parent").hexdigest()[:20]
    c.update(extra)
    return c


def raw_token(claims_bytes: bytes, key=KEY_A) -> str:
    """A token over exactly these claim bytes (the reference signer would normalise them; here the bytes are the point)."""
    sig = key.sign(ref._token_signing_input(claims_bytes))
    return f"v1;kid={ref.key_id(ref._public_raw(key))};c={ref._b64url_encode(claims_bytes)};sig={ref._b64url_encode(sig)}"


def tok_case(name: str, *, kind: str, token: str, use: str, expect="ok", sig_case_name=None, headers=None, note="", claims_shown=None) -> dict:
    header = ref.TOKEN_HEADER if kind == "operator" else ref.DELEGATED_TOKEN_HEADER
    return {"name": name, "note": note, "now": NOW, "kind": kind, "use": use, "token": token, "token_header": header,
            "signature_case": sig_case_name, "headers": headers, "claims": claims_shown, "expect": expect}


# ---------------------------------------------------------------------- signature vectors
sigs = [
    sig_case("post_mcp_tools_list", note="POST /mcp, Task-Id and Run-Id absent (empty in the canonical bytes)"),
    sig_case("post_root_tools_list", path="/", note="POST /: signed with its own path, not /mcp"),
    sig_case("post_mcp_all_headers", headers=ident(task="task-1", run="run-1"), note="every signed header present"),
    sig_case("post_mcp_tools_call", body=BODY_CALL, note="the request that carries the delegated token below"),
    sig_case("post_mcp_tools_call_upper_user", body=BODY_CALL, headers=ident(user=ALICE.upper()), note="uuid header in upper case, token claims lower"),
    sig_case("post_mcp_query_not_signed", path="/mcp?x=1", sign_path="/mcp", note="the query string is not part of the signed path"),
    sig_case("get_mcp_empty_body", method="GET", body="", note="empty body: sha256 of the empty string"),
    sig_case("neg_duplicate_user_header", expect="duplicate_header", extra_headers=[["X-ABT-User-Id", BOB]],
             note="signed once, sent twice: refused whatever the signature says"),
    sig_case("neg_wrong_audience", aud="other", expect="bad_signature", note="signed for another audience"),
    sig_case("neg_wrong_project", headers=ident(project="9999"), expect="wrong_project", note="validly signed for another instance"),
    sig_case("neg_body_tampered", sign_body=BODY_LIST, body=BODY_CALL, expect="bad_signature", note="signed over another body"),
    sig_case("neg_method_tampered", sign_method="GET", expect="bad_signature", note="signed GET, sent POST"),
    sig_case("neg_path_tampered", sign_path="/", path="/mcp", expect="bad_signature", note="signed for /, sent to /mcp"),
    sig_case("neg_unknown_kid", key=KEY_B, expect="unknown_key", note="signed by a key the relay does not hold"),
    sig_case("neg_expired", ts=NOW - 120, expect="expired", note="older than the 60 s skew"),
    sig_case("neg_future", ts=NOW + 120, expect="future", note="newer than the 60 s skew"),
    sig_case("neg_before_process_start", ts=STARTED_AT - 1, expect="before_start", note="signed before the relay process started"),
]

# ---------------------------------------------------------------------- token vectors
toks = []
d_ok = claims("delegated", life=690)
toks.append(tok_case("delegated_ok", kind="delegated", token=ref.sign_token(key=KEY_A, claims=d_ok), use="delegated",
                     sig_case_name="post_mcp_tools_call", claims_shown=d_ok))
toks.append(tok_case("delegated_upper_case_user_header_ok", kind="delegated", token=ref.sign_token(key=KEY_A, claims=claims("delegated", life=690)),
                     use="delegated", sig_case_name="post_mcp_tools_call_upper_user", claims_shown=d_ok,
                     note="token.user is lower case, the signed X-ABT-User-Id upper case: equal"))
d_extra = claims("delegated", life=690, jti="j-unknown-claim-0001", future_claim="x")
toks.append(tok_case("delegated_unknown_claim_ignored", kind="delegated",
                     token=raw_token(json.dumps(d_extra, sort_keys=True, separators=(",", ":")).encode()), use="delegated",
                     sig_case_name="post_mcp_tools_call", claims_shown=d_extra,
                     note="a claim the relay does not know is ignored (the reference verifier would refuse it: hand-built with its signing primitive)"))
o_push = claims("operator", life=600)
toks.append(tok_case("operator_push_ok", kind="operator", token=ref.sign_token(key=KEY_A, claims=o_push), use="push", claims_shown=o_push))
o_reply = claims("operator", life=60, jti="j-reply-short-0001")
toks.append(tok_case("operator_reply_ok", kind="operator", token=ref.sign_token(key=KEY_A, claims=o_reply), use="reply", claims_shown=o_reply))
o_plain = claims("operator", life=600, jti="j-noncanonical-0001")
spaced = json.dumps(o_plain, indent=1).encode()  # not sorted, not compact: still the exact bytes that were signed
toks.append(tok_case("operator_non_canonical_claim_bytes_ok", kind="operator", token=raw_token(spaced), use="push", claims_shown=o_plain,
                     note="signed over pretty-printed claim bytes: the verifier checks the received bytes, it does not re-serialise"))
# negatives
o_ok_canon = json.dumps(claims("operator", life=600, jti="j-reserialised-0001"), sort_keys=True, separators=(",", ":")).encode()
good = raw_token(o_ok_canon)
kid, c_b64, sig_b64 = (p.split("=", 1)[1] for p in good.split(";")[1:])
reser = json.dumps(json.loads(o_ok_canon), indent=1).encode()  # the same claims, spelled differently, with the canonical bytes' signature
toks.append(tok_case("neg_token_reserialised_claims", kind="operator", use="push", expect="bad_signature",
                     token=f"v1;kid={kid};c={ref._b64url_encode(reser)};sig={sig_b64}",
                     note="same claims, other bytes, signature of the original bytes"))
toks.append(tok_case("neg_token_wrong_audience", kind="operator", use="push", expect="wrong_audience",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", aud="other", jti="j-wrong-aud-0001"))))
toks.append(tok_case("neg_token_wrong_project", kind="operator", use="push", expect="wrong_project",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", project="9999", jti="j-wrong-proj-001"))))
toks.append(tok_case("neg_delegated_token_wrong_project_for_signed_request", kind="delegated", use="delegated", expect="wrong_project",
                     sig_case_name="post_mcp_tools_call", token=ref.sign_token(key=KEY_A, claims=claims("delegated", project="9999", life=690, jti="j-wrong-proj-002"))))
toks.append(tok_case("neg_operator_token_in_delegated_slot", kind="delegated", use="delegated", expect="wrong_kind", sig_case_name="post_mcp_tools_call",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", life=600, jti="j-wrong-kind-001"))))
toks.append(tok_case("neg_delegated_token_in_operator_slot", kind="operator", use="push", expect="wrong_kind",
                     token=ref.sign_token(key=KEY_A, claims=claims("delegated", life=600, jti="j-wrong-kind-002"))))
toks.append(tok_case("neg_token_unknown_kid", kind="operator", use="push", expect="unknown_key",
                     token=ref.sign_token(key=KEY_B, claims=claims("operator", jti="j-unknown-kid-001"))))
toks.append(tok_case("neg_token_empty_agent_id", kind="delegated", use="delegated", expect="agent_id_missing", sig_case_name="post_mcp_tools_call",
                     token=raw_token(json.dumps(claims("delegated", life=690, agent_id="", jti="j-empty-agent-01"), sort_keys=True, separators=(",", ":")).encode()),
                     note="the reference signer refuses an empty agent_id: hand-built with its signing primitive"))
toks.append(tok_case("neg_delegated_user_differs_from_signed_header", kind="delegated", use="delegated", expect="user_mismatch", sig_case_name="post_mcp_tools_call",
                     token=ref.sign_token(key=KEY_A, claims=claims("delegated", user=BOB, life=690, jti="j-user-mism-001"))))
toks.append(tok_case("neg_delegated_company_differs_from_signed_header", kind="delegated", use="delegated", expect="company_mismatch", sig_case_name="post_mcp_tools_call",
                     token=ref.sign_token(key=KEY_A, claims=claims("delegated", company="c0c0c0c0-0000-4000-8000-000000000002", life=690, jti="j-comp-mism-001"))))
toks.append(tok_case("neg_delegated_lifetime_over_700", kind="delegated", use="delegated", expect="lifetime", sig_case_name="post_mcp_tools_call",
                     token=ref.sign_token(key=KEY_A, claims=claims("delegated", life=701, iat=NOW - 5, jti="j-long-deleg-001"))))
toks.append(tok_case("neg_operator_lifetime_over_600", kind="operator", use="push", expect="lifetime",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", life=601, jti="j-long-oper-0001"))))
toks.append(tok_case("neg_reply_token_longer_than_60", kind="operator", use="reply", expect="lifetime",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", life=600, jti="j-long-reply-001")),
                     note="a valid push token (600 s) is refused on /bot/reply"))
toks.append(tok_case("neg_token_issued_before_process_start", kind="operator", use="push", expect="before_start",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", iat=STARTED_AT - 10, life=200, jti="j-before-start-1"))))
toks.append(tok_case("neg_token_expired", kind="operator", use="push", expect="expired",
                     token=ref.sign_token(key=KEY_A, claims=claims("operator", iat=NOW - 700, life=600, jti="j-expired-00001"))))

out = {
    "doc": "Gateway identity vectors made by the signer's reference code (see README.md). Times are fixed: verify with clock=now, started_at=started_at.",
    "keys": {"pubkey_b64": PUB_A, "kid": ref.key_id(ref._public_raw(KEY_A)), "other_pubkey_b64": PUB_B, "other_kid": ref.key_id(ref._public_raw(KEY_B)),
             "seed_b64": base64.b64encode(SEED_A).decode(), "note": "test keys, public on purpose"},
    "now": NOW, "started_at": STARTED_AT, "project": PROJECT, "audience": "support",
    "users": {"alice": ALICE, "bob": BOB}, "company": COMPANY, "agent_id": AGENT_ID,
    "signatures": sigs, "tokens": toks,
}
out_path.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"{len(sigs)} signature vectors, {len(toks)} token vectors")
