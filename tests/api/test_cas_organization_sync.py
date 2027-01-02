"""Unit tests for CAS organization sync.

The sync helper lives on the services layer and operates on the
``principals`` / ``principal_memberships`` tables; tests mock the
AsyncSession so the match/create/reconcile decision tree can be
exercised without standing up a real database.
"""

import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from gpustack.api.exceptions import InternalServerErrorException
from gpustack.routes import auth as auth_route
from gpustack.schemas.principals import (
    OrgRole,
    Principal,
    PrincipalMembership,
    PrincipalType,
)
from gpustack.schemas.users import AuthProviderEnum
from gpustack.server.services import (
    _organization_name_from_code,
    _organization_name_from_label,
    sync_user_organization_membership,
)

# ---- _organization_name_from_label -----------------------------------------


@pytest.mark.parametrize(
    "label, expected",
    [
        ("Computer Science", "computer-science"),
        ("  Network & Info  Center ", "network-info-center"),
        ("CS", "cs"),
    ],
)
def test_organization_name_ascii_label_becomes_kebab_case(label, expected):
    assert _organization_name_from_label(label) == expected


def test_organization_name_chinese_label_is_stable_and_valid():
    first = _organization_name_from_label("计算机与网络安全学院")
    second = _organization_name_from_label("计算机与网络安全学院")
    assert first == second
    assert first.startswith("cas-")
    assert re.match(r"^[a-z][a-z0-9-]*[a-z0-9]$", first)


@pytest.mark.parametrize(
    "code, expected",
    [
        ("12700", "org-12700"),
        ("  A-12 ", "org-a-12"),
        ("学院", None),
        ("", None),
    ],
)
def test_organization_name_from_code(code, expected):
    assert _organization_name_from_code(code) == expected


def test_organization_name_distinguishes_departments():
    assert _organization_name_from_label("计算机学院") != (
        _organization_name_from_label("外国语学院")
    )


def test_organization_name_long_labels_sharing_a_prefix_stay_distinct():
    prefix = "department-of-information-and-network-engineering"
    first = _organization_name_from_label(f"{prefix} east campus")
    second = _organization_name_from_label(f"{prefix} west campus")
    assert first != second
    for name in (first, second):
        assert len(name) <= 48
        assert re.match(r"^[a-z][a-z0-9-]*[a-z0-9]$", name)
    assert first == _organization_name_from_label(f"{prefix} east campus")


# ---- sync_user_organization_membership -------------------------------------


def _org(
    id: int,
    name: str,
    display_name: str,
    source: AuthProviderEnum = AuthProviderEnum.Local,
) -> Principal:
    p = MagicMock(spec=Principal)
    p.id = id
    p.kind = PrincipalType.ORG
    p.name = name
    p.display_name = display_name
    p.source = source
    p.deleted_at = None
    return p


def _membership(
    parent_id: int,
    member_id: int,
    source: AuthProviderEnum = AuthProviderEnum.CAS,
    role=OrgRole.MEMBER,
    deleted: bool = False,
) -> PrincipalMembership:
    m = MagicMock(spec=PrincipalMembership)
    m.parent_principal_id = parent_id
    m.member_principal_id = member_id
    m.role = role
    m.source = source
    m.deleted_at = datetime.now(timezone.utc).replace(tzinfo=None) if deleted else None
    return m


def _assign_ids(objects=None):
    """Mimic a database flush assigning primary keys to new ORG rows."""
    for obj in objects or []:
        if isinstance(obj, Principal) and getattr(obj, "id", None) is None:
            obj.id = 101


def _session(exec_results, *, flush_raises=None):
    """Mock AsyncSession whose successive ``exec`` calls return queued
    results. Each item is a list of rows (.all() / .first() from it)."""
    session = MagicMock()
    results = []
    for value in exec_results:
        result = MagicMock()
        result.all = MagicMock(return_value=value)
        result.first = MagicMock(return_value=value[0] if value else None)
        results.append(result)
    session.exec = AsyncMock(side_effect=results)
    session.add = MagicMock()
    if flush_raises is None:
        session.flush = AsyncMock(side_effect=_assign_ids)
    else:
        session.flush = AsyncMock(side_effect=flush_raises)
    nested_ctx = MagicMock()
    nested_ctx.__aenter__ = AsyncMock(return_value=nested_ctx)
    nested_ctx.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=nested_ctx)
    return session


def _added(session, cls):
    return [c.args[0] for c in session.add.call_args_list if isinstance(c.args[0], cls)]


def _new_memberships(session):
    """Only the freshly constructed rows, excluding re-added mocks."""
    return [
        c.args[0]
        for c in session.add.call_args_list
        if type(c.args[0]) is PrincipalMembership
    ]


@pytest.mark.asyncio
async def test_sync_rejects_local_provider():
    session = _session([])
    with pytest.raises(InternalServerErrorException):
        await sync_user_organization_membership(
            session,
            user_principal_id=100,
            provider=AuthProviderEnum.Local,
            organization_name="计算机学院",
        )


@pytest.mark.asyncio
async def test_sync_blank_name_is_noop():
    session = _session([])
    org = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="   ",
    )
    assert org is None
    session.exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_reserved_display_name_is_skipped(caplog):
    session = _session([])
    org = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="Global",
    )
    assert org is None
    session.exec.assert_not_awaited()
    assert "reserved display name" in caplog.text


@pytest.mark.asyncio
async def test_sync_creates_organization_and_member():
    session = _session(
        [
            [],  # existing organization lookup: none
            [],  # provider-sourced ORG memberships: none
            [],  # active membership in the organization: none
        ]
    )
    org = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    created = _added(session, Principal)
    assert len(created) == 1
    assert created[0].kind == PrincipalType.ORG
    assert created[0].display_name == "计算机学院"
    assert created[0].name == _organization_name_from_label("计算机学院")
    assert created[0].source == AuthProviderEnum.CAS
    assert org is created[0]

    memberships = _added(session, PrincipalMembership)
    assert len(memberships) == 1
    assert memberships[0].parent_principal_id == 101
    assert memberships[0].member_principal_id == 100
    assert memberships[0].role == OrgRole.MEMBER
    assert memberships[0].source == AuthProviderEnum.CAS


@pytest.mark.asyncio
async def test_sync_matches_existing_local_organization_by_display_name():
    existing = _org(5, "cs", "计算机学院", source=AuthProviderEnum.Local)
    session = _session(
        [
            [existing],  # existing organization lookup
            [],  # provider-sourced ORG memberships: none
            [],  # active membership: none
        ]
    )
    org = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    assert org is existing
    assert _added(session, Principal) == []
    memberships = _added(session, PrincipalMembership)
    assert len(memberships) == 1
    assert memberships[0].parent_principal_id == 5


@pytest.mark.asyncio
async def test_sync_prefers_provider_owned_match_when_ambiguous():
    local = _org(3, "cs", "计算机学院", source=AuthProviderEnum.Local)
    owned = _org(9, "cs-2", "计算机学院", source=AuthProviderEnum.CAS)
    session = _session(
        [
            [local, owned],  # existing organization lookup
            [],  # provider-sourced ORG memberships: none
            [],  # active membership in owned org: none
        ]
    )
    org = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    assert org is owned
    memberships = _added(session, PrincipalMembership)
    assert memberships[0].parent_principal_id == 9


@pytest.mark.asyncio
async def test_sync_does_not_duplicate_existing_active_membership():
    existing = _org(5, "cs", "计算机学院", source=AuthProviderEnum.CAS)
    active_local = _membership(5, 100, source=AuthProviderEnum.Local)
    session = _session(
        [
            [existing],
            [],  # provider-sourced ORG memberships: none
            [active_local],  # active membership (manual) already covers it
        ]
    )
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    assert _added(session, PrincipalMembership) == []
    assert active_local.deleted_at is None


@pytest.mark.asyncio
async def test_sync_revives_soft_deleted_provider_membership():
    org = _org(5, "cs", "计算机学院", source=AuthProviderEnum.CAS)
    row = _membership(5, 100, deleted=True)
    session = _session([[org], [row], []])
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    assert row.deleted_at is None
    assert row.role == OrgRole.MEMBER
    assert _new_memberships(session) == []


@pytest.mark.asyncio
async def test_sync_does_not_revive_when_local_membership_is_active():
    org = _org(5, "cs", "计算机学院", source=AuthProviderEnum.CAS)
    deleted_row = _membership(5, 100, deleted=True)
    active_local = _membership(5, 100, source=AuthProviderEnum.Local)
    session = _session([[org], [deleted_row], [active_local]])
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    assert deleted_row.deleted_at is not None
    assert active_local.deleted_at is None
    assert _new_memberships(session) == []


@pytest.mark.asyncio
async def test_sync_keeps_promoted_role_on_existing_membership():
    org = _org(5, "cs", "计算机学院", source=AuthProviderEnum.CAS)
    row = _membership(5, 100, role=OrgRole.OWNER)
    session = _session([[org], [row]])
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="计算机学院",
    )
    assert row.role == OrgRole.OWNER
    assert row.deleted_at is None
    assert _added(session, PrincipalMembership) == []


@pytest.mark.asyncio
async def test_sync_moves_user_from_previous_cas_organization():
    org = _org(8, "foreign-languages", "外国语学院", source=AuthProviderEnum.CAS)
    old_row = _membership(5, 100)
    session = _session(
        [
            [org],  # new department matched
            [old_row],  # previous CAS-sourced membership
            [],  # active membership in new org: none
        ]
    )
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="外国语学院",
    )
    assert old_row.deleted_at is not None
    memberships = _new_memberships(session)
    assert len(memberships) == 1
    assert memberships[0].parent_principal_id == 8


@pytest.mark.asyncio
async def test_sync_leaves_owner_membership_in_place():
    org = _org(8, "foreign-languages", "外国语学院", source=AuthProviderEnum.CAS)
    old_owner_row = _membership(5, 100, role=OrgRole.OWNER)
    session = _session([[org], [old_owner_row], []])
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="外国语学院",
    )
    assert old_owner_row.deleted_at is None


@pytest.mark.asyncio
async def test_sync_race_recovers_when_concurrent_insert_wins():
    winner = _org(7, "cs", "Computer Science", source=AuthProviderEnum.CAS)
    session = _session(
        [
            [],  # initial lookup: empty
            [winner],  # SAVEPOINT recovery re-fetch finds the winner
            [],  # provider-sourced ORG memberships: none
            [],  # active membership: none
        ],
        flush_raises=[IntegrityError("dup", None, Exception())],
    )
    org = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="Computer Science",
    )
    assert org is winner
    memberships = _added(session, PrincipalMembership)
    assert len(memberships) == 1
    assert memberships[0].parent_principal_id == 7


@pytest.mark.asyncio
async def test_sync_uses_organization_code_for_identifier():
    session = _session([[], [], []])
    await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="网络与信息化处",
        organization_code="12700",
    )
    created = _added(session, Principal)
    assert len(created) == 1
    assert created[0].name == "org-12700"
    assert created[0].display_name == "网络与信息化处"


@pytest.mark.asyncio
async def test_sync_rename_resolves_through_code_and_updates_display_name():
    org = _org(5, "org-12700", "旧部门名", source=AuthProviderEnum.CAS)
    row = _membership(5, 100)
    session = _session([[org], [row]])
    result = await sync_user_organization_membership(
        session,
        user_principal_id=100,
        provider=AuthProviderEnum.CAS,
        organization_name="新部门名",
        organization_code="12700",
    )
    assert result is org
    assert org.display_name == "新部门名"
    assert org in [c.args[0] for c in session.add.call_args_list]
    assert _new_memberships(session) == []


# ---- login-time wrapper -----------------------------------------------------


def _sync_config(attribute, code_attribute=None):
    config = MagicMock()
    config.cas_organization_attribute = attribute
    config.cas_organization_code_attribute = code_attribute
    return config


@pytest.mark.asyncio
async def test_login_organization_sync_invalidates_access_cache_after_commit(
    monkeypatch,
):
    user = MagicMock()
    user.id = 7
    session = MagicMock()
    session.commit = AsyncMock()
    synced = AsyncMock()
    monkeypatch.setattr(auth_route, "sync_user_organization_membership", synced)

    async def after_commit(*user_ids):
        session.commit.assert_awaited_once()

    invalidated = AsyncMock(side_effect=after_commit)
    monkeypatch.setattr(auth_route, "delete_accessible_model_cache", invalidated)

    await auth_route._sync_cas_organization_if_enabled(
        session,
        user,
        {"deptName": "计算机学院"},
        _sync_config("deptName"),
    )

    synced.assert_awaited_once_with(
        session, 7, AuthProviderEnum.CAS, "计算机学院", None
    )
    invalidated.assert_awaited_once_with(7)


@pytest.mark.asyncio
async def test_login_organization_sync_uses_first_non_empty_list_value(
    monkeypatch,
):
    user = MagicMock()
    user.id = 7
    session = MagicMock()
    session.commit = AsyncMock()
    synced = AsyncMock()
    monkeypatch.setattr(auth_route, "sync_user_organization_membership", synced)
    monkeypatch.setattr(auth_route, "delete_accessible_model_cache", AsyncMock())

    await auth_route._sync_cas_organization_if_enabled(
        session,
        user,
        {"deptName": ["", "  ", "网络中心"]},
        _sync_config("deptName"),
    )

    synced.assert_awaited_once_with(session, 7, AuthProviderEnum.CAS, "网络中心", None)


@pytest.mark.asyncio
async def test_login_organization_sync_passes_code_attribute(monkeypatch):
    user = MagicMock()
    user.id = 7
    session = MagicMock()
    session.commit = AsyncMock()
    synced = AsyncMock()
    monkeypatch.setattr(auth_route, "sync_user_organization_membership", synced)
    monkeypatch.setattr(auth_route, "delete_accessible_model_cache", AsyncMock())

    await auth_route._sync_cas_organization_if_enabled(
        session,
        user,
        {"organizationName": "网络与信息化处", "organizationCode": "12700"},
        _sync_config("organizationName", "organizationCode"),
    )

    synced.assert_awaited_once_with(
        session, 7, AuthProviderEnum.CAS, "网络与信息化处", "12700"
    )


@pytest.mark.asyncio
async def test_login_without_organization_attribute_keeps_access_cache(
    monkeypatch,
):
    session = MagicMock()
    session.commit = AsyncMock()
    synced = AsyncMock()
    monkeypatch.setattr(auth_route, "sync_user_organization_membership", synced)
    invalidated = AsyncMock()
    monkeypatch.setattr(auth_route, "delete_accessible_model_cache", invalidated)

    await auth_route._sync_cas_organization_if_enabled(
        session,
        MagicMock(),
        {"deptName": "计算机学院"},
        _sync_config(None),
    )

    synced.assert_not_awaited()
    session.commit.assert_not_awaited()
    invalidated.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_with_missing_attribute_value_skips_sync(monkeypatch, caplog):
    session = MagicMock()
    session.commit = AsyncMock()
    synced = AsyncMock()
    monkeypatch.setattr(auth_route, "sync_user_organization_membership", synced)
    invalidated = AsyncMock()
    monkeypatch.setattr(auth_route, "delete_accessible_model_cache", invalidated)

    await auth_route._sync_cas_organization_if_enabled(
        session,
        MagicMock(),
        {"displayName": "不知道"},
        _sync_config("deptName"),
    )

    synced.assert_not_awaited()
    session.commit.assert_not_awaited()
    invalidated.assert_not_awaited()
    assert "deptName" in caplog.text
    assert "displayName" in caplog.text


# ---- CAS callback wiring ----------------------------------------------------


class _AsyncClientFake:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_cas_callback_runs_organization_sync_after_authorize_login(
    monkeypatch,
):
    user = MagicMock()
    user.id = 42
    order = []
    monkeypatch.setattr(
        auth_route,
        "validate_cas_ticket",
        AsyncMock(return_value={"username": "alice", "deptName": "计算机学院"}),
    )
    monkeypatch.setattr(auth_route, "use_proxy_env_for_url", lambda url: False)
    monkeypatch.setattr(auth_route, "make_ssl_context", lambda: None)
    monkeypatch.setattr(
        auth_route.httpx, "AsyncClient", lambda **kw: _AsyncClientFake()
    )
    monkeypatch.setattr(
        auth_route,
        "_resolve_or_provision_external_user",
        AsyncMock(return_value=user),
    )
    monkeypatch.setattr(
        auth_route,
        "authorize_login",
        AsyncMock(side_effect=lambda *a, **k: order.append("authorize")),
    )
    sync_org = AsyncMock(side_effect=lambda *a, **k: order.append("sync"))
    monkeypatch.setattr(auth_route, "_sync_cas_organization_if_enabled", sync_org)

    request = MagicMock()
    cfg = request.app.state.server_config
    cfg.cas_server_url = "https://cas.example.com/cas"
    cfg.cas_callback_url = None
    cfg.server_external_url = "https://gpustack.example.com"
    cfg.cas_username_attribute = None
    cfg.cas_full_name_attribute = None
    cfg.cas_avatar_attribute = None
    cfg.cas_organization_attribute = "deptName"
    cfg.external_auth_default_inactive = False
    cfg.external_auth_insecure_skip_tls_verify = False
    request.url_path_for.return_value = "/auth/cas/callback"
    request.query_params = {"ticket": "ST-1"}
    request.url.scheme = "https"
    request.app.state.jwt_manager.create_jwt_token.return_value = "jwt"

    session = MagicMock()
    response = await auth_route.cas_callback(request=request, session=session)

    assert response.status_code == 307
    assert order == ["authorize", "sync"]
    sync_org.assert_awaited_once()
    call_args = sync_org.await_args.args
    assert call_args[1] is user
    assert call_args[2]["deptName"] == "计算机学院"
