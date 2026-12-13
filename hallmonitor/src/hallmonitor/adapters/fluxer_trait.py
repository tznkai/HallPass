# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Fluxer trait adapter: one Fluxer user trait or one allowlisted flag per service, present when the Console allows
the person and absent otherwise. It reads the user and writes only the traits route, and the flags route for a flag
service, and only when the value disagrees with the desired state. It never ends sessions, bans, or touches
enforcement. It refuses a server-managed trait as configuration, and the traits it sends are the account's current
list plus or minus the one trait, so Fluxer's own traits and any trait another admin set stay in place. A flag write
is a delta of the one configured bit, so no other flag is sent or changed.

Settings (per service slug): SSO_PROVIDER_ID, and exactly one of TRAIT or FLAG. The admin URL and key are
FLUXER_ADMIN_URL and FLUXER_ADMIN_KEY, shared with the fluxer adapter.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from hallmonitor.adapters.base import SERVICE_WIDE_REASONS, AdapterError, Capabilities, Observed
from hallmonitor.adapters.context import AdapterContext
from hallmonitor.adapters.fluxer_admin import (
    DISABLED,
    FluxerAdmin,
    has_identity,
    json_body,
    parse_flags,
    raw_user,
    user_path,
)
from hallmonitor.contract import Subject
from hallmonitor.logs import log_event

log = logging.getLogger(__name__)
ADAPTER = "fluxer_trait"
MAX_TRAIT_LENGTH = 128
# Traits Fluxer sets or derives itself. HallMonitor never configures one of these.
SERVER_MANAGED_TRAITS = frozenset({"sso", "passkey", "premium", "dob_deferred", "dob_skipped", "below_minimum_age",
                                   "registration_pending_approval", "registration_rejected"})
SERVER_MANAGED_PREFIXES = ("sso:", "sso_provider:", "sso_identity:")
# The only flags this adapter may manage, by name. Any other flag (DISABLED, PROFILE_HIDDEN, LIMIT_EXEMPT, a bare
# number) is a configuration error.
FLAG_BITS = {"STAFF": 1 << 0, "PARTNER": 1 << 2, "BUG_HUNTER": 1 << 3}
# Fluxer's refusals of a flag change, on purpose: a 400 whose nested error is the first, or a 409 with the second as
# its top-level code. Any other answer to a flag write is not a refusal.
REFUSAL_CODES = frozenset({"FLAG_REQUIRES_ENFORCEMENT_ROUTE", "ENFORCEMENT_DECISION_OWNS_STATE"})


@dataclass(frozen=True)
class Target:
    """What one service manages: a lowercase trait name, or one allowlisted flag bit."""
    trait: str | None = None
    flag: int | None = None


def target_from_settings(settings: Mapping[str, str]) -> Target | str:
    """The service's target, or a reason token naming what is wrong with its settings."""
    trait = settings.get("trait")
    flag = settings.get("flag")
    if trait is not None and flag is not None:
        return "trait_and_flag"
    if trait is None and flag is None:
        return "no_trait_or_flag"
    if trait is not None:
        name = trait.lower()
        if not 1 <= len(name) <= MAX_TRAIT_LENGTH:
            return "trait_length"
        if not name.isprintable() or name != name.strip():
            return "trait_unprintable"
        if name in SERVER_MANAGED_TRAITS or name.startswith(SERVER_MANAGED_PREFIXES):
            return "trait_server_managed"
        return Target(trait=name)
    bit = FLAG_BITS.get((flag or "").upper())
    if bit is None:
        return "flag_not_allowed"
    return Target(flag=bit)


@dataclass(frozen=True)
class Account:
    """The fields of a Fluxer user this adapter reads. The trait list is held only to compute the check and the
    write: it can carry SSO identifiers, so it is never logged, stored or reported."""
    flags: int
    traits: tuple[str, ...]


def _account(body: Any) -> Account:
    raw = raw_user(body)
    traits = raw.get("traits", ...)
    if traits is ...:
        raise AdapterError("unexpected")   # without the list, a write could drop traits it never saw
    if traits is None:
        traits = []
    if not isinstance(traits, list) or not all(isinstance(trait, str) for trait in traits):
        raise AdapterError("unexpected")
    return Account(flags=parse_flags(raw["flags"]), traits=tuple(traits))


def _refusal_code(response: httpx.Response) -> str | None:
    """Fluxer's code when it refuses a flag change on purpose: a 400 whose nested error is
    FLAG_REQUIRES_ENFORCEMENT_ROUTE, or a 409 ENFORCEMENT_DECISION_OWNS_STATE. None for any other answer."""
    if response.status_code not in (400, 409):
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    codes = [body.get("code")]
    errors = body.get("errors")
    if isinstance(errors, list):
        codes += [entry.get("code") for entry in errors if isinstance(entry, dict)]
    return next((code for code in codes if isinstance(code, str) and code in REFUSAL_CODES), None)


class FluxerTraitAdapter:
    capabilities = Capabilities(suspend=True, restore=True, read_state=True, removes_connected=False)

    def __init__(self, *, admin: FluxerAdmin, target: Target, service: str) -> None:
        self._admin = admin
        self._target = target
        self._service = service

    def _present(self, account: Account) -> bool:
        if self._target.flag is not None:
            return bool(account.flags & self._target.flag)
        return self._target.trait in (trait.lower() for trait in account.traits)

    async def _read(self, user_id: str) -> Account | None:
        """The account, or None for an unknown user (404)."""
        response = await self._admin.send("GET", user_path(user_id))
        if response.status_code == 404:
            return None
        return _account(json_body(response))

    async def _observe_one(self, subject: Subject) -> Observed:
        if not has_identity(subject):
            return Observed("error", "no_identity")
        user_id = await self._admin.user_id(subject)
        if user_id is None:
            return Observed("suspended" if subject.desired == "suspended" else "allowed", "no_account")
        account = await self._read(user_id)
        if account is None:
            return Observed("error", "unknown_user")
        if account.flags & DISABLED:
            return Observed("banned_external")
        return Observed("allowed" if self._present(account) else "suspended")

    async def observe(self, subjects: Sequence[Subject]) -> dict[str, Observed]:
        """Observed state per subject. A failure that belongs to one account is that subject's `error`; a service-wide
        reason (`auth`, `rate_limited`, `timeout`, `unreachable`) is raised, so the whole service reports it."""
        observed: dict[str, Observed] = {}
        for subject in subjects:
            try:
                observed[subject.ref] = await self._observe_one(subject)
            except AdapterError as error:
                if error.reason in SERVICE_WIDE_REASONS:
                    raise
                observed[subject.ref] = Observed("error", error.reason)
        return observed

    async def _write_trait(self, user_id: str, account: Account, present: bool) -> Account:
        """PUT the current list plus or minus the one trait. Fluxer keeps its own server-managed traits either way."""
        trait = self._target.trait
        if present:
            traits = [*account.traits, trait]
        else:
            traits = [name for name in account.traits if name.lower() != trait]
        response = await self._admin.send("PUT", user_path(user_id, "/traits"), json={"traits": traits}, audit=True)
        return _account(json_body(response))

    async def _write_flag(self, user_id: str, present: bool) -> Account | str:
        """PATCH the one configured bit. Fluxer applies the delta, so no other bit is sent or changed."""
        field_name = "add_flags" if present else "remove_flags"
        response = await self._admin.send("PATCH", user_path(user_id, "/flags"),
                                          json={field_name: [str(self._target.flag)]}, audit=True)
        code = _refusal_code(response)
        if code is not None:
            return code
        return _account(json_body(response))

    async def apply(self, subject: Subject, desired: str) -> Observed:
        if desired not in ("allowed", "suspended"):
            raise ValueError("desired must be allowed or suspended")
        if not has_identity(subject):
            return Observed("error", "no_identity")
        user_id = await self._admin.user_id(subject)
        if user_id is None:
            return Observed(desired, "no_account")
        account = await self._read(user_id)            # read again: the list may have changed since observe
        if account is None:
            return Observed("error", "unknown_user")
        if account.flags & DISABLED:
            return Observed("banned_external")
        want = desired == "allowed"
        if self._present(account) == want:
            return Observed(desired)
        if self._target.flag is not None:
            written = await self._write_flag(user_id, want)
            if isinstance(written, str):
                log_event(log, "flag_refused", service=self._service, code=written, level=logging.WARNING)
                return Observed("error", "refused")
            outcome = "flag_disagrees"
        else:
            written = await self._write_trait(user_id, account, want)
            outcome = "trait_disagrees"
        if self._present(written) != want:
            log_event(log, "not_applied", service=self._service, outcome=outcome, level=logging.WARNING)
            return Observed("error", "not_applied")
        return Observed(desired)

    async def unmanaged_count(self, subjects: Sequence[Subject]) -> int | None:
        return None   # Fluxer users cannot be enumerated cheaply


def create(ctx: AdapterContext) -> FluxerTraitAdapter | None:
    provider_id = ctx.settings.get("sso_provider_id")
    url = ctx.config.fluxer_admin_url
    key = ctx.config.fluxer_admin_key
    if not (url and key and provider_id):
        log_event(log, "adapter_not_configured", adapter=ADAPTER, service=ctx.slug)
        return None
    target = target_from_settings(ctx.settings)
    if isinstance(target, str):
        log_event(log, "adapter_misconfigured", adapter=ADAPTER, service=ctx.slug, reason=target,
                  level=logging.WARNING)
        return None
    admin = FluxerAdmin(http=ctx.http, base_url=url, key=key, sso_provider_id=provider_id,
                        rate_limited_is_service_wide=True)
    return FluxerTraitAdapter(admin=admin, target=target, service=ctx.slug)
