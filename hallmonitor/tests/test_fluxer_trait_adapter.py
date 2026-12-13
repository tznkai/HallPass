# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The fluxer_trait adapter (fluxer-trait-adapter AC1, AC3, AC4): traits follow the desired state, nothing else on the
account is harmed, bad configuration is refused, and the adapter's routes and writes stay within the four it may use."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from hallmonitor.adapters.base import Observed
from hallmonitor.adapters.context import AdapterContext
from hallmonitor.adapters.fluxer_admin import FluxerAdmin
from hallmonitor.adapters.fluxer_trait import FluxerTraitAdapter, Target
from hallmonitor.adapters.registry import build_adapter
from hallmonitor.client import MonitorClient
from hallmonitor.config import Config
from hallmonitor.contract import Identity, Subject
from hallmonitor.db import Database
from hallmonitor.logs import FIELDS_ATTR, JsonFormatter
from hallmonitor.reconcile import cycle
from tests.fake_fluxer_admin import (
    DECOY_EMAIL,
    DECOY_IP,
    FLUXER_KEY,
    FakeFluxerAdminState,
    add_user,
    external_ban,
    link_sso,
)
from tests.fake_fluxer_admin import make_transport as make_fluxer_transport
from tests.fake_hallpass import TOKEN, FakeHallpassState
from tests.fake_hallpass import make_transport as make_hallpass_transport

ADMIN_URL = "https://fluxer.invalid"
HALLPASS_URL = "https://hallpass.invalid"
PROVIDER = "prov-1"
SUBJECT = "00000000-0000-4000-8000-00000000abcd"
OTHER = "00000000-0000-4000-8000-00000000beef"
SLUG = "sub-admins"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
SEEN: list[FakeFluxerAdminState] = []

# The only (method, path) shapes fluxer_trait may send (AC4.1).
SSO_PATH = re.compile(r"/v1/admin/sso-identities\?provider_id=[^&]+&subject=[^&]*")
USER_PATH = re.compile(r"/v1/admin/users/[0-9]+")
TRAITS_PATH = re.compile(r"/v1/admin/users/[0-9]+/traits")
FLAGS_PATH = re.compile(r"/v1/admin/users/[0-9]+/flags")
ALLOWED_ROUTES = [("GET", SSO_PATH), ("GET", USER_PATH), ("PUT", TRAITS_PATH), ("PATCH", FLAGS_PATH)]
FORBIDDEN_PARTS = ("/sessions", "/ban", "/enforcement")


@pytest.fixture(autouse=True)
def only_trait_routes_ever() -> Iterator[None]:
    """Every test: the adapter reaches only the four allowed routes, never a session, ban or enforcement path, and
    every write carries the audit reason."""
    SEEN.clear()
    yield
    for state in SEEN:
        for method, path in state.requests:
            assert any(method == verb and route.fullmatch(path) for verb, route in ALLOWED_ROUTES), \
                f"fluxer_trait sent a request it may not send: {method} {path}"
            assert not any(part in path for part in FORBIDDEN_PARTS), f"forbidden path: {path}"
        for _method, _path, _body, audit in state.writes:
            assert audit == "hallmonitor", "every write must carry the audit reason"


@dataclass
class Env:
    state: FakeFluxerAdminState
    adapter: FluxerTraitAdapter
    http: httpx.AsyncClient
    hallpass: FakeHallpassState
    client: MonitorClient


def subject(desired: str = "allowed", ref: str = "r1", identities: list[dict[str, str]] | None = None) -> dict[str, Any]:
    if identities is None:
        identities = [{"kind": "sso_subject", "value": SUBJECT}]
    return {"ref": ref, "identities": identities, "desired": desired, "generation": 2}


def subject_with(identities: list[Identity], desired: str = "allowed", ref: str = "r1") -> Subject:
    return Subject(ref=ref, identities=tuple(identities), desired=desired, generation=2)


SSO_SUBJECT = subject_with([Identity("sso_subject", SUBJECT)])


def _make_adapter(state: FakeFluxerAdminState, http: httpx.AsyncClient, trait: str = "subadmin",
                  service: str = SLUG) -> FluxerTraitAdapter:
    admin = FluxerAdmin(http=http, base_url=ADMIN_URL, key=FLUXER_KEY, sso_provider_id=PROVIDER,
                        rate_limited_is_service_wide=True)
    return FluxerTraitAdapter(admin=admin, target=Target(trait=trait), service=service)


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    state = FakeFluxerAdminState()
    SEEN.append(state)
    http = httpx.AsyncClient(transport=make_fluxer_transport(state))
    adapter = _make_adapter(state, http)
    hallpass = FakeHallpassState(services=[{"slug": SLUG, "adapter": "fluxer_trait", "subjects": [subject()]}])
    client = MonitorClient(HALLPASS_URL, TOKEN, transport=make_hallpass_transport(hallpass))
    try:
        yield Env(state=state, adapter=adapter, http=http, hallpass=hallpass, client=client)
    finally:
        await client.aclose()
        await http.aclose()


def _reports(env: Env) -> list[dict[str, Any]]:
    return env.hallpass.reports


async def run_cycle(env: Env) -> dict[str, dict[str, Any]]:
    """One reconcile cycle over the fake hallpass; returns the latest report for each ref."""
    adapters = {SLUG: env.adapter}
    await cycle(client=env.client, adapter_for=lambda s: adapters.get(s.slug), now=NOW)
    return {entry["ref"]: entry for entry in _reports(env)}


def _puts(state: FakeFluxerAdminState) -> list[Any]:
    return [body for method, _path, body, _audit in state.writes if method == "PUT"]


def _records(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == message]


# AC1.1: adding the trait -------------------------------------------------------------------------

async def test_an_allowed_user_without_the_trait_gets_it_and_then_observes_allowed(env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "allowed"
    assert env.state.users["1001"]["traits"] == ["subadmin"]
    assert len(_puts(env.state)) == 1


async def test_a_second_cycle_after_the_add_observes_allowed_and_writes_nothing(env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    await run_cycle(env)

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "allowed"
    assert len(_puts(env.state)) == 1


# AC1.2: removing the trait -----------------------------------------------------------------------

async def test_a_suspended_user_with_the_trait_loses_it(env: Env) -> None:
    add_user(env.state, "1001", traits=("subadmin",))
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.hallpass.services[0]["subjects"] = [subject(desired="suspended")]

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "suspended"
    assert "subadmin" not in env.state.users["1001"]["traits"]


# AC1.3: observe by presence, and no write when observed equals desired --------------------------

async def test_observe_reports_allowed_for_a_stored_mixed_case_trait_and_suspended_when_absent(env: Env) -> None:
    add_user(env.state, "1001")
    add_user(env.state, "1002")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    link_sso(env.state, PROVIDER, OTHER, "1002")
    env.state.users["1001"]["traits"] = ["SubAdmin"]   # stored in another case: observe still compares case-insensitively
    other = subject_with([Identity("sso_subject", OTHER)], ref="r2")

    observed = await env.adapter.observe([SSO_SUBJECT, other])

    assert observed == {"r1": Observed("allowed"), "r2": Observed("suspended")}
    assert env.state.writes == []


async def test_a_cycle_where_observed_equals_desired_makes_no_write(env: Env) -> None:
    add_user(env.state, "1001", traits=("subadmin",))
    link_sso(env.state, PROVIDER, SUBJECT, "1001")

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "allowed"
    assert env.state.writes == []


# AC1.4: the trait is lowercased -------------------------------------------------------------------

async def test_a_mixed_case_trait_setting_manages_the_lowercase_trait(database: Database,
                                                                      env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    adapter = build_adapter("fluxer_trait", _ctx(database, {"sso_provider_id": PROVIDER, "trait": "SubAdmin"},
                                                 http=env.http))
    assert isinstance(adapter, FluxerTraitAdapter)

    result = await adapter.apply(SSO_SUBJECT, "allowed")

    assert result == Observed("allowed")
    assert _puts(env.state) == [{"traits": ["subadmin"]}]
    assert env.state.users["1001"]["traits"] == ["subadmin"]


# AC1.5: a fluxer_user_id identity overrides the lookup ---------------------------------------------

async def test_a_fluxer_user_id_identity_overrides_the_sso_lookup(env: Env) -> None:
    add_user(env.state, "1001")
    add_user(env.state, "1002")
    link_sso(env.state, PROVIDER, SUBJECT, "1002")   # the lookup would name the other user
    override = subject_with([Identity("sso_subject", SUBJECT), Identity("fluxer_user_id", "1001")])

    result = await env.adapter.apply(override, "allowed")

    assert result == Observed("allowed")
    assert not any("sso-identities" in path for _, path in env.state.requests)
    assert env.state.users["1001"]["traits"] == ["subadmin"]
    assert env.state.users["1002"]["traits"] == []


# AC1.6: no Fluxer account -------------------------------------------------------------------------

@pytest.mark.parametrize("desired", ["allowed", "suspended"])
async def test_a_person_with_no_fluxer_account_reports_desired_with_no_account_and_no_write(env: Env,
                                                                                            desired: str) -> None:
    env.hallpass.services[0]["subjects"] = [subject(desired=desired)]

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == desired
    assert reports["r1"]["detail"] == "no_account"
    assert env.state.writes == []


# AC1.7: a disabled account is banned_external -----------------------------------------------------

@pytest.mark.parametrize("desired", ["allowed", "suspended"])
async def test_a_disabled_account_is_banned_external_and_never_written(env: Env, desired: str) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    external_ban(env.state, "1001")
    env.hallpass.services[0]["subjects"] = [subject(desired=desired)]

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "banned_external"
    assert env.state.writes == []


# AC1.8: a write that does not show the change ------------------------------------------------------

async def test_a_write_the_server_does_not_apply_is_not_applied(env: Env,
                                                                caplog: pytest.LogCaptureFixture) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.state.ignore_writes = True
    env.hallpass.services[0]["subjects"] = [subject(desired="allowed")]

    with caplog.at_level(logging.WARNING):
        reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "error"
    assert reports["r1"]["detail"] == "not_applied"
    assert len(_records(caplog, "not_applied")) == 1
    assert _records(caplog, "not_applied")[0].levelno == logging.WARNING


# Guards: the account must carry a usable trait list ------------------------------------------------

async def test_a_user_body_without_a_trait_list_is_unexpected_and_never_written(env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    del env.state.users["1001"]["traits"]

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "error"
    assert reports["r1"]["detail"] == "unexpected"
    assert env.state.writes == []


@pytest.mark.parametrize("malformed", ["subadmin", [1]])
async def test_a_user_body_with_a_malformed_trait_list_is_unexpected_and_never_written(env: Env,
                                                                                      malformed: Any) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.state.users["1001"]["traits"] = malformed

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "error"
    assert reports["r1"]["detail"] == "unexpected"
    assert env.state.writes == []


async def test_a_null_trait_list_is_read_as_empty(env: Env) -> None:
    # Pinned: a null list counts as no traits, so the trait is absent and an allowed desire adds it.
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.state.users["1001"]["traits"] = None

    observed = await env.adapter.observe([SSO_SUBJECT])
    reports = await run_cycle(env)

    assert observed == {"r1": Observed("suspended")}
    assert reports["r1"]["observed"] == "allowed"
    assert _puts(env.state) == [{"traits": ["subadmin"]}]


# Direct apply and observe: the refusals the loop never reaches ------------------------------------

@pytest.mark.parametrize("desired", ["allowed", "suspended"])
async def test_apply_refuses_a_disabled_account_for_either_desired_state(env: Env, desired: str) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    external_ban(env.state, "1001")

    result = await env.adapter.apply(SSO_SUBJECT, desired)

    assert result == Observed("banned_external")
    assert env.state.writes == []


async def test_apply_reports_unknown_user_when_the_linked_id_has_no_user(env: Env) -> None:
    link_sso(env.state, PROVIDER, SUBJECT, "1001")   # no add_user: the re-read is a 404

    result = await env.adapter.apply(SSO_SUBJECT, "allowed")

    assert result == Observed("error", "unknown_user")
    assert env.state.writes == []


async def test_apply_reports_no_identity_for_a_subject_with_no_identities(env: Env) -> None:
    result = await env.adapter.apply(subject_with([]), "allowed")

    assert result == Observed("error", "no_identity")
    assert env.state.requests == []


async def test_apply_rejects_a_desired_value_that_is_not_allowed_or_suspended(env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")

    with pytest.raises(ValueError):
        await env.adapter.apply(SSO_SUBJECT, "banned_external")
    assert env.state.writes == []


async def test_observe_reports_unknown_user_when_the_linked_id_has_no_user(env: Env) -> None:
    link_sso(env.state, PROVIDER, SUBJECT, "1001")   # no add_user

    observed = await env.adapter.observe([SSO_SUBJECT])

    assert observed == {"r1": Observed("error", "unknown_user")}


async def test_observe_reports_no_identity_for_a_subject_with_no_identities(env: Env) -> None:
    observed = await env.adapter.observe([subject_with([])])

    assert observed == {"r1": Observed("error", "no_identity")}
    assert env.state.requests == []


# AC3.1 and AC3.2: other traits are kept -----------------------------------------------------------

KEPT = ("sso", "sso:x", "sso_provider:p", "sso_identity:p:s", "passkey", "donor")


async def test_an_add_keeps_the_server_managed_and_unmanaged_traits(env: Env) -> None:
    add_user(env.state, "1001", traits=KEPT)
    link_sso(env.state, PROVIDER, SUBJECT, "1001")

    await run_cycle(env)

    assert set(KEPT) <= set(env.state.users["1001"]["traits"])
    assert "subadmin" in env.state.users["1001"]["traits"]


async def test_a_remove_keeps_the_server_managed_and_unmanaged_traits(env: Env) -> None:
    add_user(env.state, "1001", traits=(*KEPT, "subadmin"))
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.hallpass.services[0]["subjects"] = [subject(desired="suspended")]

    await run_cycle(env)

    assert set(KEPT) <= set(env.state.users["1001"]["traits"])
    assert "subadmin" not in env.state.users["1001"]["traits"]


# AC3.3: the write is exactly the current list plus or minus the one trait -------------------------

def _seed_unsorted(env: Env, traits: list[str]) -> None:
    # add_user sorts its traits, so an unsorted list is assigned directly. A sorting adapter would then fail here.
    env.state.users["1001"]["traits"] = list(traits)


async def test_an_add_sends_the_current_list_plus_the_trait_in_order(env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    _seed_unsorted(env, ["sso_provider:p", "zeta", "donor", "sso", "passkey"])

    await run_cycle(env)

    assert _puts(env.state) == [{"traits": ["sso_provider:p", "zeta", "donor", "sso", "passkey", "subadmin"]}]


async def test_a_remove_sends_the_current_list_minus_the_trait_in_order(env: Env) -> None:
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.hallpass.services[0]["subjects"] = [subject(desired="suspended")]
    _seed_unsorted(env, ["zeta", "subadmin", "sso", "beta"])

    await run_cycle(env)

    assert _puts(env.state) == [{"traits": ["zeta", "sso", "beta"]}]


# AC3.5: an unconfigured service -------------------------------------------------------------------

def _ctx(database: Database, settings: dict[str, str], *, http: httpx.AsyncClient, slug: str = SLUG,
         url: str | None = ADMIN_URL, key: str | None = FLUXER_KEY) -> AdapterContext:
    config = Config(hallpass_url=HALLPASS_URL, hallpass_token=TOKEN, fluxer_admin_url=url, fluxer_admin_key=key)
    return AdapterContext(slug=slug, settings=settings, config=config, db=database, http=http, clock=lambda: NOW)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database.open(tmp_path / "hallmonitor.db")
    try:
        yield db
    finally:
        db.close()


def test_no_provider_id_is_not_configured(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        adapter = build_adapter("fluxer_trait", _ctx(database, {"trait": "subadmin"}, http=httpx.AsyncClient()))
    assert adapter is None
    assert len(_records(caplog, "adapter_not_configured")) == 1


def test_no_admin_url_or_key_is_not_configured(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    settings = {"sso_provider_id": PROVIDER, "trait": "subadmin"}
    with caplog.at_level(logging.INFO):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient(), url=None)) is None
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient(), key=None)) is None
    assert len(_records(caplog, "adapter_not_configured")) == 2


# AC3.6: exactly one of TRAIT or FLAG -------------------------------------------------------------

@pytest.mark.parametrize(("settings", "reason"), [
    ({"trait": "subadmin", "flag": "STAFF"}, "trait_and_flag"),
    ({}, "no_trait_or_flag"),
])
def test_trait_and_flag_together_or_neither_is_misconfigured(database: Database, caplog: pytest.LogCaptureFixture,
                                                             settings: dict[str, str], reason: str) -> None:
    full = {"sso_provider_id": PROVIDER, **settings}
    with caplog.at_level(logging.WARNING):
        adapter = build_adapter("fluxer_trait", _ctx(database, full, http=httpx.AsyncClient()))
    assert adapter is None
    records = _records(caplog, "adapter_misconfigured")
    assert len(records) == 1
    assert getattr(records[0], FIELDS_ATTR)["reason"] == reason


# AC3.7: server-managed traits are refused ---------------------------------------------------------

@pytest.mark.parametrize("name", [
    "sso", "SSO", "sso:x", "sso_provider:x", "sso_identity:x", "passkey", "premium", "dob_skipped", "dob_deferred",
    "below_minimum_age", "registration_pending_approval", "registration_rejected",
])
def test_a_server_managed_trait_is_misconfigured(database: Database, caplog: pytest.LogCaptureFixture,
                                                 name: str) -> None:
    settings = {"sso_provider_id": PROVIDER, "trait": name}
    with caplog.at_level(logging.WARNING):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient())) is None
    assert getattr(_records(caplog, "adapter_misconfigured")[0], FIELDS_ATTR)["reason"] == "trait_server_managed"


# AC3.8: trait length -----------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["", "a" * 129])
def test_an_empty_or_overlong_trait_is_misconfigured(database: Database, caplog: pytest.LogCaptureFixture,
                                                     name: str) -> None:
    settings = {"sso_provider_id": PROVIDER, "trait": name}
    with caplog.at_level(logging.WARNING):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient())) is None
    assert getattr(_records(caplog, "adapter_misconfigured")[0], FIELDS_ATTR)["reason"] == "trait_length"


def test_a_128_character_trait_is_accepted(database: Database) -> None:
    settings = {"sso_provider_id": PROVIDER, "trait": "a" * 128}
    assert isinstance(build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient())),
                      FluxerTraitAdapter)


@pytest.mark.parametrize("name", ["sub\tadmin", "sub\nadmin", " subadmin"])
def test_an_unprintable_or_padded_trait_is_misconfigured(database: Database, caplog: pytest.LogCaptureFixture,
                                                         name: str) -> None:
    settings = {"sso_provider_id": PROVIDER, "trait": name}
    with caplog.at_level(logging.WARNING):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient())) is None
    assert getattr(_records(caplog, "adapter_misconfigured")[0], FIELDS_ATTR)["reason"] == "trait_unprintable"


# AC3.9: the flag allowlist ------------------------------------------------------------------------

@pytest.mark.parametrize("flag", ["DISABLED", "LIMIT_EXEMPT", "PROFILE_HIDDEN", "1", "4"])
def test_a_flag_outside_the_allowlist_is_misconfigured(database: Database, caplog: pytest.LogCaptureFixture,
                                                       flag: str) -> None:
    settings = {"sso_provider_id": PROVIDER, "flag": flag}
    with caplog.at_level(logging.WARNING):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient())) is None
    assert getattr(_records(caplog, "adapter_misconfigured")[0], FIELDS_ATTR)["reason"] == "flag_not_allowed"


def test_an_allowlisted_flag_is_not_supported_until_flag_mode_lands(database: Database,
                                                                    caplog: pytest.LogCaptureFixture) -> None:
    settings = {"sso_provider_id": PROVIDER, "flag": "STAFF"}
    with caplog.at_level(logging.WARNING):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient())) is None
    assert getattr(_records(caplog, "adapter_misconfigured")[0], FIELDS_ATTR)["reason"] == "flag_not_supported"


# AC3.10: the misconfiguration log holds the slug and a reason only ---------------------------------

def test_the_misconfiguration_log_names_the_slug_and_reason_and_never_the_value(database: Database,
                                                                                caplog: pytest.LogCaptureFixture
                                                                                ) -> None:
    settings = {"sso_provider_id": PROVIDER, "trait": "sso:secretvalue"}
    with caplog.at_level(logging.WARNING):
        assert build_adapter("fluxer_trait", _ctx(database, settings, http=httpx.AsyncClient(), slug=SLUG)) is None
    record = _records(caplog, "adapter_misconfigured")[0]
    assert getattr(record, FIELDS_ATTR) == {"adapter": "fluxer_trait", "service": SLUG,
                                            "reason": "trait_server_managed"}
    assert "secretvalue" not in JsonFormatter().format(record)


# AC4.3: a refused key is service-wide --------------------------------------------------------------

async def test_a_forbidden_user_read_fails_every_subject_of_the_service_with_auth(env: Env) -> None:
    add_user(env.state, "1001")
    add_user(env.state, "1002")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    link_sso(env.state, PROVIDER, OTHER, "1002")
    env.hallpass.services[0]["subjects"] = [subject(ref="r1"),
                                            subject(ref="r2", identities=[{"kind": "sso_subject", "value": OTHER}])]
    env.state.fail_next["user"] = 403

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "error" and reports["r1"]["detail"] == "auth"
    assert reports["r2"]["observed"] == "error" and reports["r2"]["detail"] == "auth"
    assert env.state.writes == []


async def test_a_refused_trait_write_is_auth_and_the_rest_of_the_service_is_not_applied(env: Env) -> None:
    add_user(env.state, "1001")
    add_user(env.state, "1002")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    link_sso(env.state, PROVIDER, OTHER, "1002")
    env.hallpass.services[0]["subjects"] = [subject(ref="r1"),
                                            subject(ref="r2", identities=[{"kind": "sso_subject", "value": OTHER}])]
    env.state.fail_next["traits_put"] = 401

    reports = await run_cycle(env)

    assert reports["r1"]["detail"] == "auth"
    assert reports["r2"]["detail"] == "auth"
    assert len(_puts(env.state)) == 1


# Privacy ------------------------------------------------------------------------------------------

async def test_no_decoy_or_identifier_trait_text_reaches_a_report_or_a_log(env: Env,
                                                                           caplog: pytest.LogCaptureFixture) -> None:
    add_user(env.state, "1001", traits=("sso_identity:prov-1:s3cret-subject",))
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    env.hallpass.services[0]["subjects"] = [subject(desired="suspended")]
    with caplog.at_level(logging.DEBUG):
        observed = await env.adapter.observe([SSO_SUBJECT])
        await run_cycle(env)
    logged = "".join(JsonFormatter().format(record) for record in caplog.records)
    shown = repr(observed) + repr(_reports(env)) + logged
    assert DECOY_EMAIL not in shown
    assert DECOY_IP not in shown
    assert "s3cret-subject" not in shown


# AC4.2: a rate limit is service-wide --------------------------------------------------------------

async def test_a_rate_limited_write_stops_the_rest_of_the_service_for_this_cycle(env: Env,
                                                                                 caplog: pytest.LogCaptureFixture
                                                                                 ) -> None:
    add_user(env.state, "1001")
    add_user(env.state, "1002")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    link_sso(env.state, PROVIDER, OTHER, "1002")
    env.hallpass.services[0]["subjects"] = [subject(ref="r1"),
                                            subject(ref="r2", identities=[{"kind": "sso_subject", "value": OTHER}])]
    env.state.fail_next["traits_put"] = 429

    with caplog.at_level(logging.WARNING):
        reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "error" and reports["r1"]["detail"] == "rate_limited"
    assert reports["r2"]["observed"] == "error" and reports["r2"]["detail"] == "rate_limited"
    assert len(_records(caplog, "apply_skipped")) == 1
    assert len(_puts(env.state)) == 1
    assert env.state.users["1002"]["traits"] == []


async def test_a_rate_limited_observe_reports_every_subject_of_the_service_as_rate_limited(env: Env) -> None:
    add_user(env.state, "1001")
    add_user(env.state, "1002")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    link_sso(env.state, PROVIDER, OTHER, "1002")
    env.hallpass.services[0]["subjects"] = [subject(ref="r1"),
                                            subject(ref="r2", identities=[{"kind": "sso_subject", "value": OTHER}])]
    env.state.fail_next["user"] = 429

    reports = await run_cycle(env)

    assert reports["r1"]["observed"] == "error" and reports["r1"]["detail"] == "rate_limited"
    assert reports["r2"]["observed"] == "error" and reports["r2"]["detail"] == "rate_limited"
    assert env.state.writes == []


async def test_a_rate_limit_in_one_service_does_not_touch_another_service(env: Env) -> None:
    donor_state = FakeFluxerAdminState()
    SEEN.append(donor_state)
    donor_http = httpx.AsyncClient(transport=make_fluxer_transport(donor_state))
    donor_adapter = _make_adapter(donor_state, donor_http, trait="donor", service="donors")
    add_user(env.state, "1001")
    link_sso(env.state, PROVIDER, SUBJECT, "1001")
    add_user(donor_state, "2001")
    link_sso(donor_state, PROVIDER, OTHER, "2001")
    env.state.fail_next["traits_put"] = 429
    env.hallpass.services = [
        {"slug": SLUG, "adapter": "fluxer_trait", "subjects": [subject(ref="r1")]},
        {"slug": "donors", "adapter": "fluxer_trait",
         "subjects": [subject(ref="r2", identities=[{"kind": "sso_subject", "value": OTHER}])]},
    ]
    adapters = {SLUG: env.adapter, "donors": donor_adapter}
    try:
        await cycle(client=env.client, adapter_for=lambda s: adapters.get(s.slug), now=NOW)
    finally:
        await donor_http.aclose()

    reports = {entry["ref"]: entry for entry in _reports(env)}
    assert reports["r1"]["detail"] == "rate_limited"
    assert reports["r2"]["observed"] == "allowed"
    assert donor_state.users["2001"]["traits"] == ["donor"]
