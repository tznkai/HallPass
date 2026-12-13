# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Fluxer adapter. HallMonitor never bans a Fluxer account, and never lifts a ban or changes a flag.

A Fluxer hold is three things, and this adapter does only the last one:
  1. the Console removes the person from Authentik's Fluxer group;
  2. Fluxer "Require SSO" stops any other way in;
  3. this adapter ends the person's Fluxer sessions, the only mutating call (DELETE .../sessions).

Restoring needs no call: the Console puts the person back in the group. The paths and shapes come from
docs/service-notes.md (Fluxer Admin API and Design changes). Fluxer traits and flags are the `fluxer_trait` adapter's, never this one's.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import httpx

from hallmonitor.adapters.base import SERVICE_WIDE_REASONS, AdapterError, Capabilities, Observed
from hallmonitor.adapters.context import AdapterContext
from hallmonitor.adapters.fluxer_admin import DISABLED as DISABLED  # re-exported: tests import it from here
from hallmonitor.adapters.fluxer_admin import FluxerAdmin, has_identity, is_disabled, json_body, parse_user, user_path
from hallmonitor.contract import Subject
from hallmonitor.logs import log_event

log = logging.getLogger(__name__)


def _session_entries(body: Any) -> list[Any]:
    if not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
        raise AdapterError("unexpected")
    return body["sessions"]


class FluxerAdapter:
    capabilities = Capabilities(suspend=True, restore=True, read_state=True, removes_connected=True)

    def __init__(self, *, http: httpx.AsyncClient, base_url: str, key: str, sso_provider_id: str) -> None:
        self._admin = FluxerAdmin(http=http, base_url=base_url, key=key, sso_provider_id=sso_provider_id)

    async def _user_flags(self, user_id: str) -> tuple[bool, bool]:
        """(found, disabled). A 404 is an unknown user; any other failure raises."""
        response = await self._admin.send("GET", user_path(user_id))
        if response.status_code == 404:
            return False, False
        return True, is_disabled(parse_user(json_body(response))["flags"])

    async def _active_session_count(self, user_id: str) -> int:
        """Sessions whose `deleted_at` is null. Ended sessions stay listed, so they are not counted."""
        response = await self._admin.send("GET", user_path(user_id, "/sessions"))
        entries = _session_entries(json_body(response))
        return sum(1 for entry in entries if isinstance(entry, dict) and entry.get("deleted_at") is None)

    async def _observe_one(self, subject: Subject) -> Observed:
        if not has_identity(subject):
            return Observed("error", "no_identity")
        user_id = await self._admin.user_id(subject)
        if user_id is None:
            return Observed("suspended" if subject.desired == "suspended" else "allowed", "no_account")
        found, disabled = await self._user_flags(user_id)
        if not found:
            return Observed("error", "unknown_user")
        if disabled:
            return Observed("banned_external")
        if subject.desired == "allowed":
            return Observed("allowed")
        return Observed("allowed" if await self._active_session_count(user_id) else "suspended")

    async def observe(self, subjects: Sequence[Subject]) -> dict[str, Observed]:
        """Observed state per subject. A failure that belongs to one account is that subject's `error`, so the other
        accounts still reconcile. `auth` and `unreachable` are raised: they mean the key or the instance, so the whole
        service fails with the same reason."""
        observed: dict[str, Observed] = {}
        for subject in subjects:
            try:
                observed[subject.ref] = await self._observe_one(subject)
            except AdapterError as error:
                if error.reason in SERVICE_WIDE_REASONS:
                    raise
                observed[subject.ref] = Observed("error", error.reason)
        return observed

    async def _end_sessions(self, user_id: str) -> bool:
        """The only mutating call. True when the server answered 2xx. A service-wide failure (a refused key, or an
        instance that cannot be reached) is raised, so the loop stops the service's remaining applies. Any other failure
        is False and stays with this subject."""
        try:
            response = await self._admin.send("DELETE", user_path(user_id, "/sessions"), audit=True)
        except AdapterError as error:
            if error.reason in SERVICE_WIDE_REASONS:
                raise
            return False
        return 200 <= response.status_code < 300

    async def apply(self, subject: Subject, desired: str) -> Observed:
        if desired == "allowed":
            return Observed("allowed")          # restoring is the Console putting the person back in the group
        if desired != "suspended":
            raise ValueError("desired must be allowed or suspended")
        if not has_identity(subject):
            return Observed("error", "no_identity")
        user_id = await self._admin.user_id(subject)
        if user_id is None:
            return Observed("suspended", "no_account")
        ended = await self._end_sessions(user_id)
        if not ended:
            log_event(log, "sessions_not_ended", service="fluxer", outcome="delete_failed", level=logging.WARNING)
            return Observed("error", "sessions_not_ended")
        if await self._active_session_count(user_id):
            return Observed("error", "sessions_not_ended")
        return Observed("suspended")

    async def unmanaged_count(self, subjects: Sequence[Subject]) -> int | None:
        return None   # Fluxer users cannot be enumerated cheaply


def create(ctx: AdapterContext) -> FluxerAdapter | None:
    provider_id = ctx.settings.get("sso_provider_id")
    url = ctx.config.fluxer_admin_url
    key = ctx.config.fluxer_admin_key
    if not (url and key and provider_id):
        log_event(log, "adapter_not_configured", adapter="fluxer", service=ctx.slug)
        return None
    return FluxerAdapter(http=ctx.http, base_url=url, key=key, sso_provider_id=provider_id)
