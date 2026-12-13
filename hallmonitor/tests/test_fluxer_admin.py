# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The shared Fluxer admin client: the user body shapes it accepts and the audit header it sends."""

from __future__ import annotations

import httpx
import pytest

from hallmonitor.adapters.base import AdapterError
from hallmonitor.adapters.fluxer_admin import AUDIT_HEADER, AUDIT_REASON, FluxerAdmin, parse_user

ADMIN_URL = "https://fluxer.invalid"


def test_parse_user_accepts_the_lookup_body() -> None:
    assert parse_user({"users": [{"id": 1001, "flags": "0", "email": "x@example.invalid"}]}) == {
        "id": "1001",
        "flags": "0",
    }


def test_parse_user_accepts_the_write_body() -> None:
    body = {"user": {"id": 1001, "flags": "0", "username": "not-kept"}}
    assert parse_user(body) == {"id": "1001", "flags": "0"}


def test_parse_user_rejects_a_body_without_flags() -> None:
    with pytest.raises(AdapterError) as error:
        parse_user({"user": {"id": 1001}})
    assert error.value.reason == "unexpected"


async def test_audit_flag_adds_the_reason_header_and_nothing_else() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        admin = FluxerAdmin(http=http, base_url=ADMIN_URL, key="k", sso_provider_id="p")
        await admin.send("DELETE", "/users/1001/sessions", audit=True)
        await admin.send("GET", "/users/1001")

    assert seen[0].headers[AUDIT_HEADER] == AUDIT_REASON
    assert seen[0].headers["Authorization"] == "Admin k"
    assert AUDIT_HEADER not in seen[1].headers
