# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Fluxer admin API client shared by the Fluxer adapters: the request (admin key, audit reason, timeout and error
mapping) and the lookup of a person's Fluxer user id. The paths and shapes come from docs/service-notes.md."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from hallmonitor.adapters.base import AdapterError
from hallmonitor.contract import Subject

ADMIN_PREFIX = "/v1/admin"
DISABLED = 1 << 38            # set by a ban, which only someone else places; read here, never written
AUDIT_HEADER = "X-Audit-Log-Reason"
AUDIT_REASON = "hallmonitor"
SSO_SUBJECT = "sso_subject"
FLUXER_USER_ID = "fluxer_user_id"
REQUEST_TIMEOUT_SECONDS = 30.0


def first(subject: Subject, kind: str) -> str | None:
    return next((identity.value for identity in subject.identities if identity.kind == kind), None)


def has_identity(subject: Subject) -> bool:
    return first(subject, SSO_SUBJECT) is not None or first(subject, FLUXER_USER_ID) is not None


def json_body(response: httpx.Response) -> Any:
    """The JSON of a 2xx response. Any other status is an `http` failure."""
    if not 200 <= response.status_code < 300:
        raise AdapterError("http")
    try:
        return response.json()
    except ValueError:
        raise AdapterError("unexpected") from None


def raw_user(body: Any) -> dict[str, Any]:
    """The user object from a `{"users": [user]}` lookup body, a `{"user": user}` write body or a bare user object.
    Callers keep only the fields they need from it, so no other field (names, emails, addresses) is logged, stored
    or returned."""
    raw = body
    if isinstance(body, dict) and isinstance(body.get("users"), list):
        users = [entry for entry in body["users"] if isinstance(entry, dict)]
        raw = users[0] if users else None
    elif isinstance(body, dict) and isinstance(body.get("user"), dict):
        raw = body["user"]
    if not isinstance(raw, dict) or "id" not in raw or "flags" not in raw:
        raise AdapterError("unexpected")
    return raw


def parse_user(body: Any) -> dict[str, Any]:
    """Only `id` and `flags` are kept."""
    raw = raw_user(body)
    return {"id": str(raw["id"]), "flags": raw["flags"]}


def parse_flags(flags: Any) -> int:
    """`flags` is a string holding a 64-bit integer. It is parsed as an int, never as a float."""
    try:
        return int(flags)
    except (TypeError, ValueError):
        raise AdapterError("unexpected") from None


def is_disabled(flags: Any) -> bool:
    return bool(parse_flags(flags) & DISABLED)


def user_path(user_id: str, suffix: str = "") -> str:
    return f"/users/{quote(user_id, safe='')}{suffix}"


class FluxerAdmin:
    """One instance's admin API under one key, and the SSO provider whose subjects identify people."""

    def __init__(self, *, http: httpx.AsyncClient, base_url: str, key: str, sso_provider_id: str,
                 rate_limited_is_service_wide: bool = False) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._key = key
        self._provider_id = sso_provider_id
        self._rate_limited_is_service_wide = rate_limited_is_service_wide

    async def send(self, method: str, path: str, *, params: dict[str, str] | None = None, json: Any = None,
                   audit: bool = False) -> httpx.Response:
        """One request. A transport failure is `unreachable`; a 401 or 403 is `auth`. Other statuses are the caller's.
        `audit` adds the audit-log reason, which every write carries."""
        headers = {"Authorization": f"Admin {self._key}"}
        if audit:
            headers[AUDIT_HEADER] = AUDIT_REASON
        try:
            response = await self._http.request(method, f"{self._base}{ADMIN_PREFIX}{path}", params=params,
                                                json=json, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
        except httpx.HTTPError:
            raise AdapterError("unreachable") from None
        if response.status_code in (401, 403):
            raise AdapterError("auth")
        if response.status_code == 429 and self._rate_limited_is_service_wide:
            raise AdapterError("rate_limited")
        return response

    async def user_id(self, subject: Subject) -> str | None:
        """The Fluxer user id. A `fluxer_user_id` identity is an admin override and needs no lookup. Otherwise the
        Authentik uuid is looked up under the configured provider; a null identity means no Fluxer sign-in yet."""
        override = first(subject, FLUXER_USER_ID)
        if override is not None:
            return override
        subject_value = first(subject, SSO_SUBJECT)
        response = await self.send("GET", "/sso-identities",
                                   params={"provider_id": self._provider_id, "subject": subject_value or ""})
        body = json_body(response)
        if not isinstance(body, dict) or "sso_identity" not in body:
            raise AdapterError("unexpected")
        identity = body["sso_identity"]
        if identity is None:
            return None
        if not isinstance(identity, dict) or "user_id" not in identity:
            raise AdapterError("unexpected")
        return str(identity["user_id"])
