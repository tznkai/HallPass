# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake Fluxer admin API for tests, served through an httpx MockTransport.

It serves exactly the routes the adapter may call, with the shapes recorded in docs/service-notes.md. Besides the
sessions routes it also serves the traits write and the flags PATCH that `fluxer_trait` may call. There are no ban or
enforcement-decision routes: any request to a path it does not serve is recorded and answered 404, so a test can see
that the adapter tried one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

FLUXER_KEY = "k" * 40
STAFF = 1
SPAMMER = 1 << 6
DELETED = 1 << 34
DISABLED = 1 << 38
REPORT_BANNED = 1 << 48
RESTRICTION_FLAGS = DISABLED | DELETED | SPAMMER | REPORT_BANNED
HAS_SESSION_STARTED = 1 << 39
AUDIT_HEADER = "X-Audit-Log-Reason"
# Decoy values a real user object carries. The adapter must never return, log or store them.
DECOY_EMAIL = "decoy-address@mail.invalid"
DECOY_IP = ".".join(["198", "51", "100", "7"])   # built from parts so the file holds no dotted address

USER_PATH = re.compile(r"/v1/admin/users/([0-9]+)")
SESSIONS_PATH = re.compile(r"/v1/admin/users/([0-9]+)/sessions")
TRAITS_PATH = re.compile(r"/v1/admin/users/([0-9]+)/traits")
FLAGS_PATH = re.compile(r"/v1/admin/users/([0-9]+)/flags")
SSO_PATH = "/v1/admin/sso-identities"
# Fluxer's server-managed traits: the server sets them, drops them from a write, and keeps the ones already present.
SERVER_MANAGED_TRAITS = frozenset({"sso", "passkey", "registration_pending_approval", "registration_rejected",
                                   "dob_deferred", "dob_skipped", "below_minimum_age"})
SERVER_MANAGED_PREFIXES = ("sso:", "sso_provider:", "sso_identity:")
MAX_TRAITS = 100
MAX_TRAIT_LENGTH = 128


@dataclass
class FakeFluxerAdminState:
    key: str = FLUXER_KEY
    users: dict[str, dict[str, Any]] = field(default_factory=dict)            # id -> {"id", "flags", decoys}
    sso: dict[tuple[str, str], str] = field(default_factory=dict)             # (provider_id, subject) -> user id
    sessions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)   # user id -> [{"id", "deleted_at"}]
    requests: list[tuple[str, str]] = field(default_factory=list)             # (method, path with query)
    fail_next: dict[str, int] = field(default_factory=dict)                   # route name -> status, once each
    malformed_next: set[str] = field(default_factory=set)                     # route names whose next 200 is not JSON
    keep_sessions: bool = False                                               # DELETE answers 200 but ends nothing
    writes: list[tuple[str, str, Any, str | None]] = field(default_factory=list)  # every non-GET: (method, path, body, audit)
    ignore_writes: bool = False                                               # a traits PUT or flags PATCH answers 200, changes nothing
    enforcement_owned: set[str] = field(default_factory=set)                  # user ids whose flag removals answer 409
    refuse_flags_for: set[str] = field(default_factory=set)                   # user ids whose next flags PATCH answers 400


def add_user(state: FakeFluxerAdminState, user_id: str, flags: int = HAS_SESSION_STARTED,
             traits: tuple[str, ...] = ()) -> None:
    state.users[user_id] = {"id": user_id, "flags": str(flags), "email": DECOY_EMAIL, "last_active_ip": DECOY_IP,
                            "traits": sorted({trait.lower() for trait in traits})}
    state.sessions.setdefault(user_id, [])


def _server_managed(name: str) -> bool:
    return name in SERVER_MANAGED_TRAITS or name.startswith(SERVER_MANAGED_PREFIXES)


def link_sso(state: FakeFluxerAdminState, provider_id: str, subject: str, user_id: str) -> None:
    state.sso[(provider_id, subject)] = user_id


def external_ban(state: FakeFluxerAdminState, user_id: str) -> None:
    """Sets the DISABLED bit, as a moderator's ban would. The adapter is never meant to do this."""
    user = state.users[user_id]
    user["flags"] = str(int(user["flags"]) | DISABLED)


def sign_in(state: FakeFluxerAdminState, user_id: str) -> None:
    sessions = state.sessions.setdefault(user_id, [])
    sessions.append({"id": f"session-{len(sessions) + 1}", "deleted_at": None})


def active_sessions(state: FakeFluxerAdminState, user_id: str) -> int:
    return sum(1 for session in state.sessions.get(user_id, []) if session["deleted_at"] is None)


def mutations(state: FakeFluxerAdminState) -> list[tuple[str, str]]:
    return [request for request in state.requests if request[0] != "GET"]


def _json(status: int, body: Any) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(body), headers={"content-type": "application/json"})


def make_transport(state: FakeFluxerAdminState) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.query.decode("ascii") if request.url.query else ""
        state.requests.append((request.method, f"{request.url.path}?{query}" if query else request.url.path))
        if request.method != "GET":
            state.writes.append((request.method, request.url.path, _body_json(request),
                                 request.headers.get(AUDIT_HEADER)))
        if request.headers.get("authorization") != f"Admin {state.key}":
            return _json(401, {"message": "unauthorized"})
        path = request.url.path
        if request.method == "GET" and path == SSO_PATH:
            return _sso_lookup(state, request)
        traits_match = TRAITS_PATH.fullmatch(path)
        if request.method == "PUT" and traits_match:
            return _put_traits(state, traits_match.group(1), request)
        flags_match = FLAGS_PATH.fullmatch(path)
        if request.method == "PATCH" and flags_match:
            return _patch_flags(state, flags_match.group(1), request)
        user_match = USER_PATH.fullmatch(path)
        if request.method == "GET" and user_match:
            return _get_user(state, user_match.group(1))
        sessions_match = SESSIONS_PATH.fullmatch(path)
        if sessions_match:
            user_id = sessions_match.group(1)
            if request.method == "GET":
                return _list_sessions(state, user_id)
            if request.method == "DELETE":
                return _end_sessions(state, user_id, request)
        return _json(404, {"message": "not found"})

    return httpx.MockTransport(handler)


def _body_json(request: httpx.Request) -> Any:
    try:
        return json.loads(request.content)
    except ValueError:
        return None


def _valid_traits_body(body: Any) -> list[str] | None:
    """The names of a `{"traits": [...]}` write, or None when the body is not in the shape Fluxer accepts."""
    if not isinstance(body, dict) or set(body) != {"traits"} or not isinstance(body["traits"], list):
        return None
    names = body["traits"]
    if len(names) > MAX_TRAITS:
        return None
    if not all(isinstance(name, str) and 1 <= len(name) <= MAX_TRAIT_LENGTH for name in names):
        return None
    return names


def _put_traits(state: FakeFluxerAdminState, user_id: str, request: httpx.Request) -> httpx.Response:
    if not request.headers.get(AUDIT_HEADER):
        return _json(400, {"message": "audit log reason required"})
    failure = _take_failure(state, "traits_put")
    if failure is not None:
        return failure
    if user_id not in state.users:
        return _json(404, {"message": "unknown user"})
    names = _valid_traits_body(_body_json(request))
    if names is None:
        return _json(400, {"code": "INVALID_FORM_BODY"})
    user = state.users[user_id]
    if not state.ignore_writes:
        kept = [name.lower() for name in names]
        kept = [name for name in kept if not _server_managed(name)]
        kept_managed = [trait for trait in (user["traits"] or []) if _server_managed(trait)]   # null reads as empty
        user["traits"] = sorted(set(kept) | set(kept_managed))
    return _json(200, {"user": user})


def _flag_bits(body: Any, field_name: str) -> list[int] | None:
    """The integers of an `add_flags` or `remove_flags` list, or None when the list is not in the shape Fluxer takes."""
    values = body.get(field_name, [])
    if not isinstance(values, list) or len(values) > 64:
        return None
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9]+", value) for value in values):
        return None
    return [int(value) for value in values]


def _patch_flags(state: FakeFluxerAdminState, user_id: str, request: httpx.Request) -> httpx.Response:
    if not request.headers.get(AUDIT_HEADER):
        return _json(400, {"message": "audit log reason required"})
    failure = _take_failure(state, "flags_patch")
    if failure is not None:
        return failure
    if user_id not in state.users:
        return _json(404, {"message": "unknown user"})
    body = _body_json(request)
    if not isinstance(body, dict) or set(body) - {"add_flags", "remove_flags"}:
        return _json(400, {"code": "INVALID_FORM_BODY"})
    added = _flag_bits(body, "add_flags")
    removed = _flag_bits(body, "remove_flags")
    if added is None or removed is None:
        return _json(400, {"code": "INVALID_FORM_BODY"})
    if user_id in state.refuse_flags_for:
        state.refuse_flags_for.discard(user_id)
        return _json(400, {"code": "INVALID_FORM_BODY", "message": "INVALID_FORM_BODY",
                           "errors": [{"path": "add_flags", "message": "FLAG_REQUIRES_ENFORCEMENT_ROUTE",
                                       "code": "FLAG_REQUIRES_ENFORCEMENT_ROUTE"}]})
    if any(bit & RESTRICTION_FLAGS for bit in added):
        return _json(400, {"code": "INVALID_FORM_BODY", "message": "INVALID_FORM_BODY",
                           "errors": [{"path": "add_flags", "message": "FLAG_REQUIRES_ENFORCEMENT_ROUTE",
                                       "code": "FLAG_REQUIRES_ENFORCEMENT_ROUTE"}]})
    if removed and user_id in state.enforcement_owned:
        return _json(409, {"code": "ENFORCEMENT_DECISION_OWNS_STATE", "message": "ENFORCEMENT_DECISION_OWNS_STATE",
                           "decision_id": "d-1"})
    user = state.users[user_id]
    if not state.ignore_writes:
        flags = int(user["flags"])
        for bit in added:
            flags |= bit
        for bit in removed:
            flags &= ~bit
        user["flags"] = str(flags)
    return _json(200, {"user": user})


def _take_failure(state: FakeFluxerAdminState, route: str) -> httpx.Response | None:
    """The fault for the next call on `route`, if one is armed: a non-JSON 200, or the status in fail_next."""
    if route in state.malformed_next:
        state.malformed_next.discard(route)
        return httpx.Response(200, content=b"<html>not json</html>", headers={"content-type": "text/html"})
    if route in state.fail_next:
        return _json(state.fail_next.pop(route), {"message": "failed"})
    return None


def _sso_lookup(state: FakeFluxerAdminState, request: httpx.Request) -> httpx.Response:
    failure = _take_failure(state, "sso")
    if failure is not None:
        return failure
    provider_id = request.url.params.get("provider_id")
    subject = request.url.params.get("subject")
    if provider_id is None or subject is None:
        return _json(400, {"message": "provider_id and subject are required"})
    user_id = state.sso.get((provider_id, subject))
    if user_id is None:
        return _json(200, {"sso_identity": None})
    identity = {"provider_id": provider_id, "subject": subject, "user_id": user_id,
                "claimed_at": "2026-11-13T12:00:00Z"}
    return _json(200, {"sso_identity": identity})


def _get_user(state: FakeFluxerAdminState, user_id: str) -> httpx.Response:
    failure = _take_failure(state, "user")
    if failure is not None:
        return failure
    if user_id not in state.users:
        return _json(404, {"message": "unknown user"})
    return _json(200, {"users": [state.users[user_id]]})


def _list_sessions(state: FakeFluxerAdminState, user_id: str) -> httpx.Response:
    failure = _take_failure(state, "sessions")
    if failure is not None:
        return failure
    return _json(200, {"sessions": state.sessions.get(user_id, [])})


def _end_sessions(state: FakeFluxerAdminState, user_id: str, request: httpx.Request) -> httpx.Response:
    if not request.headers.get(AUDIT_HEADER):
        return _json(400, {"message": "audit log reason required"})
    failure = _take_failure(state, "sessions_delete")
    if failure is not None:
        return failure
    if state.keep_sessions:
        return _json(200, {"terminated_count": 0})
    terminated = 0
    for session in state.sessions.get(user_id, []):
        if session["deleted_at"] is None:
            session["deleted_at"] = "2026-11-13T12:00:00Z"
            terminated += 1
    return _json(200, {"terminated_count": terminated})
