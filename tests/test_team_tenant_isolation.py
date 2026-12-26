"""Aislamiento de tenant (cuenta/marca) en Teams — NEXUS-S2-01.

Una invitación y los permisos de gestión de un team quedan atados a la cuenta
comercial dueña del team. Ningún token ni rol sirve desde otra cuenta.
"""

import json
from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, status
from sqlalchemy import select

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.main import app
from app.models.account import Account
from app.models.device import Device
from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import (
    MembershipEndReason,
    Team,
    TeamInvite,
    TeamMember,
    TeamShare,
)
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.services import session_revocation
from app.services.access_control import ACCESS_SHARED, ScopeSubject
from app.services.data_token_issuance import issue_for_subject
from app.services.scope_store import ScopeStore, revoked_key, scope_keys
from app.services.session_revocation import (
    _ORGANIZACIONES,
    _OUTBOX_IDS,
    _OUTBOX_POR_SHARE,
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
    _UNIDADES,
    _USUARIOS,
)
from app.services.team_service import TENANT_MISMATCH, TeamService
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from app.utils.datetime import utcnow
from tests.test_scope_store import INDEX_SECRET, FakeValkey


@pytest.fixture
def mock_kafka_producer():
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True
    app.dependency_overrides[get_team_rules_kafka_producer] = lambda: mock_producer
    yield mock_producer
    app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def _act_as(user):
    app.dependency_overrides[get_current_user_full] = lambda: user


@pytest.fixture
def outsider(db_session):
    """Usuario de otra cuenta (otra marca)."""
    other_account = Account(id=uuid4(), name="Otra Marca", status="ACTIVE")
    db_session.add(other_account)
    db_session.commit()
    other_org = Organization(
        id=uuid4(),
        account_id=other_account.id,
        name="Org de otra marca",
        status="ACTIVE",
    )
    db_session.add(other_org)
    db_session.commit()
    user = User(
        id=uuid4(),
        default_organization_id=other_org.id,
        cognito_sub=f"outsider-{uuid4()}",
        email=f"outsider-{uuid4().hex[:8]}@otra-marca.com",
        full_name="Outsider",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def insider(db_session, test_organization_data):
    user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub=f"insider-{uuid4()}",
        email=f"insider-{uuid4().hex[:8]}@test.com",
        full_name="Insider",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _create_team(client) -> str:
    res = client.post("/api/v1/teams", json={"name": "Familia", "type": "FAMILY"})
    assert res.status_code == status.HTTP_201_CREATED
    return res.json()["data"]["id"]


def _create_invite(client, team_id: str, role: str = "MEMBER", max_uses: int = 1):
    res = client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": role,
            "expires_at": (utcnow() + timedelta(days=7)).isoformat(),
            "max_uses": max_uses,
        },
    )
    assert res.status_code == status.HTTP_201_CREATED
    return res.json()["data"]


def _insert_legacy_member(db_session, team_id, user, role="MEMBER") -> TeamMember:
    """Simula una membresía cruzada creada por el alta directa antes del fix."""
    member = TeamMember(
        id=uuid4(),
        team_id=team_id,
        user_id=user.id,
        role=role,
        joined_at=utcnow(),
        member_metadata={},
    )
    db_session.add(member)
    db_session.commit()
    db_session.refresh(member)
    return member


# --- Integración: aceptar invitaciones ---


def test_aceptar_invitacion_de_otra_marca_responde_403(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    _act_as(outsider)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")

    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH
    assert (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == outsider.id)
        .first()
        is None
    )
    # El intento rechazado no consume la invitación ni publica eventos de alta.
    db_invite = db_session.get(TeamInvite, invite["id"])
    db_session.refresh(db_invite)
    assert db_invite.used_count == 0
    assert db_invite.is_active is True
    event_types = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_MEMBER_JOINED" not in event_types


def test_invitacion_rechazada_sigue_sirviendo_dentro_de_la_marca(
    authenticated_client, outsider, insider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    _act_as(outsider)
    assert (
        authenticated_client.post(
            f"/api/v1/invites/{invite['token']}/accept"
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )

    _act_as(insider)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED


def test_invitacion_owner_de_otra_marca_tambien_403(
    authenticated_client, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id, role="OWNER")

    _act_as(outsider)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_403_FORBIDDEN


def test_aceptar_invitacion_otra_marca_con_membresia_vencida_responde_403_sin_mutar(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    """B19 (NEXUS-S3-05b1 T7): un usuario de otra marca, incluso con una
    membresía legada vencida en el team, recibe 403 TENANT_MISMATCH antes de
    terminar la membresía, crear una nueva o consumir la invitación."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)
    legacy = _insert_legacy_member(db_session, team_id, outsider)
    legacy.expires_at = utcnow() - timedelta(minutes=5)
    db_session.commit()

    _act_as(outsider)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")

    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH

    db_session.refresh(legacy)
    assert legacy.ended_at is None
    assert legacy.ended_reason is None
    rows = (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == outsider.id)
        .all()
    )
    assert len(rows) == 1

    db_invite = db_session.get(TeamInvite, invite["id"])
    db_session.refresh(db_invite)
    assert db_invite.used_count == 0
    assert db_invite.is_active is True
    event_types = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_MEMBER_JOINED" not in event_types


@pytest.mark.parametrize("estado_previo", ["terminada", "vigente"])
def test_aceptar_invitacion_otra_marca_b19_con_membresia_previa_responde_403(
    authenticated_client,
    db_session,
    outsider,
    mock_kafka_producer,
    estado_previo,
):
    """B19 (NEXUS-S3-05b1 T10): un usuario de otra marca recibe siempre
    403 TENANT_MISMATCH al aceptar una invitación, tanto si tiene una membresía
    legada ya terminada (que `not_ended_filter()` permitiría reingresar en la
    misma marca) como si tiene una vigente (no filtra 409 ALREADY_MEMBER)."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)
    legacy = _insert_legacy_member(db_session, team_id, outsider)
    if estado_previo == "terminada":
        legacy.ended_at = utcnow() - timedelta(minutes=5)
        legacy.ended_reason = MembershipEndReason.REMOVED.value
        db_session.commit()

    _act_as(outsider)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")

    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH

    rows = (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == outsider.id)
        .all()
    )
    assert len(rows) == 1
    assert rows[0].id == legacy.id

    db_invite = db_session.get(TeamInvite, invite["id"])
    db_session.refresh(db_invite)
    assert db_invite.used_count == 0
    assert db_invite.is_active is True
    event_types = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_MEMBER_JOINED" not in event_types


# --- Integración: permisos de gestión desde otra marca ---


def test_miembro_legado_de_otra_marca_no_puede_invitar(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _insert_legacy_member(db_session, team_id, outsider, role="ADMIN")

    _act_as(outsider)
    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": "MEMBER",
            "expires_at": (utcnow() + timedelta(days=7)).isoformat(),
            "max_uses": 1,
        },
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH
    assert db_session.query(TeamInvite).filter_by(team_id=team_id).count() == 0


@pytest.mark.parametrize(
    "method,path_suffix,body",
    [
        ("get", "/invites", None),
        ("patch", "", {"name": "Renombrado"}),
        ("post", "/suspend", None),
        (
            "post",
            "/visibility-rules",
            {
                "subject_role": "GUEST",
                "viewer_role": "ADMIN",
                "access_mode": "ON_DEMAND",
            },
        ),
    ],
)
def test_admin_legado_de_otra_marca_no_gestiona_el_team(
    authenticated_client,
    db_session,
    outsider,
    mock_kafka_producer,
    method,
    path_suffix,
    body,
):
    team_id = _create_team(authenticated_client)
    _insert_legacy_member(db_session, team_id, outsider, role="ADMIN")

    _act_as(outsider)
    kwargs = {"json": body} if body is not None else {}
    res = getattr(authenticated_client, method)(
        f"/api/v1/teams/{team_id}{path_suffix}", **kwargs
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH


def test_owner_legado_de_otra_marca_no_elimina_el_team(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _insert_legacy_member(db_session, team_id, outsider, role="OWNER")

    _act_as(outsider)
    res = authenticated_client.delete(f"/api/v1/teams/{team_id}")
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH
    team = db_session.query(Team).filter_by(id=team_id).first()
    db_session.refresh(team)
    assert team.status != "DELETED"
    emitted = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_DELETED" not in emitted


def test_no_se_conceden_roles_a_miembro_de_otra_marca(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    legacy = _insert_legacy_member(db_session, team_id, outsider)

    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{legacy.id}", json={"role": "ADMIN"}
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    db_session.refresh(legacy)
    assert legacy.role == "MEMBER"


def test_miembro_legado_de_otra_marca_si_puede_ser_removido(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    legacy = _insert_legacy_member(db_session, team_id, outsider)

    res = authenticated_client.delete(f"/api/v1/teams/{team_id}/members/{legacy.id}")
    assert res.status_code == status.HTTP_204_NO_CONTENT


# --- Integración: compartir (shares) desde otra marca ---


def _my_member_id(client, team_id, user_id) -> str:
    res = client.get(f"/api/v1/teams/{team_id}/members")
    return next(m["id"] for m in res.json()["data"] if m["user_id"] == str(user_id))


def test_miembro_legado_de_otra_marca_no_lista_shares(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _insert_legacy_member(db_session, team_id, outsider)

    _act_as(outsider)
    res = authenticated_client.get(f"/api/v1/teams/{team_id}/shares")
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH


def test_miembro_legado_de_otra_marca_no_crea_shares(
    authenticated_client, db_session, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    legacy = _insert_legacy_member(db_session, team_id, outsider)

    _act_as(outsider)
    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/members/{legacy.id}/shares",
        json={"source_type": "none"},
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH
    assert db_session.query(TeamShare).filter_by(team_id=team_id).count() == 0
    emitted = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_SHARE_CREATED" not in emitted


def test_owner_legado_de_otra_marca_no_modifica_shares(
    authenticated_client, db_session, test_user_data, outsider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    created = authenticated_client.post(
        f"/api/v1/teams/{team_id}/members/{me}/shares", json={"source_type": "none"}
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    share_id = created.json()["data"]["id"]
    _insert_legacy_member(db_session, team_id, outsider, role="OWNER")

    _act_as(outsider)
    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/shares/{share_id}", json={"status": "revoked"}
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH
    share = db_session.get(TeamShare, share_id)
    db_session.refresh(share)
    assert share.status == "active"


# --- Unitarios: guarda de tenant ---


def test_require_same_account_acepta_misma_cuenta(
    db_session, test_organization_data, insider
):
    team = Team(
        id=uuid4(),
        account_id=test_organization_data.account_id,
        name="t",
        type="FAMILY",
        status="ACTIVE",
    )
    TeamService.require_same_account(db_session, team, insider)


def test_require_same_account_rechaza_otra_cuenta(
    db_session, test_organization_data, outsider
):
    team = Team(
        id=uuid4(),
        account_id=test_organization_data.account_id,
        name="t",
        type="FAMILY",
        status="ACTIVE",
    )
    with pytest.raises(HTTPException) as exc:
        TeamService.require_same_account(db_session, team, outsider)
    assert exc.value.status_code == status.HTTP_403_FORBIDDEN
    assert exc.value.detail == TENANT_MISMATCH


# --- Unitarios: guardia 404 de miembro vigente en el tenant (NEXUS-S3-05e) ---


def _team_in(db_session, account_id) -> Team:
    team = Team(
        id=uuid4(),
        account_id=account_id,
        name="t",
        type="FAMILY",
        status="ACTIVE",
    )
    db_session.add(team)
    db_session.commit()
    return team


def _assert_team_404(db_session, team_id, user):
    with pytest.raises(HTTPException) as exc:
        TeamService.require_active_member_in_tenant_or_404(db_session, team_id, user)
    assert exc.value.status_code == status.HTTP_404_NOT_FOUND
    assert exc.value.detail == "Team no encontrado"


def test_guardia_404_devuelve_team_y_miembro_vigente(
    db_session, test_organization_data, insider
):
    team = _team_in(db_session, test_organization_data.account_id)
    member = _insert_legacy_member(db_session, team.id, insider)
    got_team, got_member = TeamService.require_active_member_in_tenant_or_404(
        db_session, team.id, insider
    )
    assert got_team.id == team.id
    assert got_member.id == member.id


def test_guardia_404_team_inexistente(db_session, insider):
    _assert_team_404(db_session, uuid4(), insider)


def test_guardia_404_team_de_otra_marca_aunque_sea_miembro(
    db_session, test_organization_data, outsider
):
    team = _team_in(db_session, test_organization_data.account_id)
    _insert_legacy_member(db_session, team.id, outsider, role="OWNER")
    _assert_team_404(db_session, team.id, outsider)


def test_guardia_404_no_miembro_de_la_misma_marca(
    db_session, test_organization_data, insider
):
    team = _team_in(db_session, test_organization_data.account_id)
    _assert_team_404(db_session, team.id, insider)


def test_guardia_404_membresia_vencida(db_session, test_organization_data, insider):
    team = _team_in(db_session, test_organization_data.account_id)
    member = _insert_legacy_member(db_session, team.id, insider)
    member.expires_at = utcnow() - timedelta(minutes=1)
    db_session.commit()
    _assert_team_404(db_session, team.id, insider)


# --- shareable-units entre marcas (NEXUS-S3-05e, T10) ---


def _make_owner_of_own_org(db_session, user) -> None:
    """Convierte al usuario en OWNER ACTIVE de su organización (marca X)."""
    db_session.add(
        OrganizationUser(
            organization_id=user.default_organization_id,
            user_id=user.id,
            role=OrganizationRole.OWNER.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )
    db_session.commit()
    db_session.refresh(user)
    assert user.is_owner_of(user.default_organization_id)


def _add_unit(db_session, org_id, name) -> Unit:
    unit = Unit(id=uuid4(), organization_id=org_id, name=name)
    db_session.add(unit)
    db_session.commit()
    return unit


@pytest.mark.parametrize(
    "legacy_member", [False, True], ids=["sin-membresia", "miembro-legado"]
)
def test_owner_de_otra_marca_no_ve_shareable_units_del_team(
    authenticated_client,
    db_session,
    test_organization_data,
    outsider,
    mock_kafka_producer,
    legacy_member,
):
    # Marca Y: el team y sus unidades, del usuario autenticado.
    team_id = _create_team(authenticated_client)
    unit_y = _add_unit(db_session, test_organization_data.id, "Unidad de Y")
    # Marca X: el outsider es OWNER de su organización y tiene su unidad.
    _make_owner_of_own_org(db_session, outsider)
    unit_x = _add_unit(db_session, outsider.default_organization_id, "Unidad de X")
    if legacy_member:
        _insert_legacy_member(db_session, team_id, outsider, role="OWNER")

    _act_as(outsider)
    res = authenticated_client.get(f"/api/v1/teams/{team_id}/shareable-units")

    assert res.status_code == status.HTTP_404_NOT_FOUND, res.text
    assert res.json()["detail"] == "Team no encontrado"
    assert str(unit_x.id) not in res.text
    assert str(unit_y.id) not in res.text
    assert "Unidad de" not in res.text


# --- Revocación por pérdida de derecho entre marcas (NEXUS-S3-05b3, T9) ---


@pytest.fixture
def _dos_marcas_valkey(monkeypatch):
    """Store en memoria y emisor de data tokens para el test de aislamiento T9."""
    session_revocation.registrar()
    private_key, _ = generate_ed25519_keypair_b64()
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64", private_key
    )
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    fake_valkey = FakeValkey()
    scope_store = ScopeStore(fake_valkey)
    anterior = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: scope_store)
    try:
        yield fake_valkey, scope_store, DataTokenIssuer()
    finally:
        session_revocation.usar_store(anterior)


def _crear_viewer_en_cuenta(db_session, account_id, etiqueta: str):
    org = Organization(
        id=uuid4(),
        account_id=account_id,
        name=f"Org {etiqueta}",
        status="ACTIVE",
    )
    db_session.add(org)
    db_session.flush()
    viewer = User(
        id=uuid4(),
        default_organization_id=org.id,
        cognito_sub=f"viewer-{etiqueta}-{uuid4()}",
        email=f"viewer-{etiqueta}-{uuid4().hex[:8]}@test.com",
        full_name=f"Viewer {etiqueta}",
    )
    db_session.add(viewer)
    db_session.flush()
    db_session.add(
        OrganizationUser(
            organization_id=org.id,
            user_id=viewer.id,
            role=OrganizationRole.OWNER.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )
    return viewer, org


def _crear_unidad_con_device(db_session, org_id, nombre: str, imei: str, assigned_at):
    unidad = Unit(id=uuid4(), organization_id=org_id, name=nombre)
    device = Device(device_id=imei, status="asignado")
    db_session.add_all([unidad, device])
    db_session.flush()
    db_session.add(
        UnitDevice(
            unit_id=unidad.id,
            device_id=device.device_id,
            assigned_at=assigned_at,
        )
    )
    return unidad, device


def _crear_team_con_share(
    db_session, account_id, nombre: str, sharer, viewer, unidad, ahora
):
    team = Team(
        id=uuid4(),
        account_id=account_id,
        name=nombre,
        type="family",
        status="ACTIVE",
    )
    db_session.add(team)
    db_session.flush()
    m_sharer = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=sharer.id,
        role="OWNER",
        joined_at=ahora - timedelta(days=30),
    )
    m_viewer = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=viewer.id,
        role="MEMBER",
        joined_at=ahora - timedelta(days=30),
    )
    db_session.add_all([m_sharer, m_viewer])
    db_session.flush()
    share = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=m_sharer.id,
        source_type="vehicle",
        unit_id=unidad.id,
        status="active",
        expires_at=ahora + timedelta(days=5),
        created_at=ahora - timedelta(days=1),
        updated_at=ahora - timedelta(days=1),
    )
    db_session.add(share)
    return team, m_sharer, m_viewer, share


@pytest.fixture
def _escena_dos_marcas(
    db_session, test_account_data, test_organization_data, test_user_data
):
    """A es OWNER de unidades en dos marcas distintas y comparte en dos teams
    de cada marca (inv-92f86dc3)."""
    db = db_session
    ahora = utcnow()
    usuario_a = test_user_data

    # Marca 1: cuenta comercial principal del fixture.
    account_1 = test_account_data
    org_1 = test_organization_data
    memb_a_m1 = (
        db.query(OrganizationUser)
        .filter(
            OrganizationUser.organization_id == org_1.id,
            OrganizationUser.user_id == usuario_a.id,
        )
        .one()
    )
    org_1_otra = Organization(
        id=uuid4(),
        account_id=account_1.id,
        name="Org Marca 1 Sin Owner A",
        status="ACTIVE",
    )
    db.add(org_1_otra)
    db.flush()

    unidad_1, device_1 = _crear_unidad_con_device(
        db, org_1.id, "Unidad Marca 1", "710000000000001", ahora - timedelta(days=30)
    )
    b1a, org_b1a = _crear_viewer_en_cuenta(db, account_1.id, "m1a")
    b1b, org_b1b = _crear_viewer_en_cuenta(db, account_1.id, "m1b")
    team_1a, m_a_1a, _, share_1a = _crear_team_con_share(
        db, account_1.id, "Team Marca 1 A", usuario_a, b1a, unidad_1, ahora
    )
    team_1b, m_a_1b, _, share_1b = _crear_team_con_share(
        db, account_1.id, "Team Marca 1 B", usuario_a, b1b, unidad_1, ahora
    )

    # Marca 2: segunda cuenta comercial donde A también es OWNER ACTIVE.
    account_2 = Account(id=uuid4(), name="Segunda Marca", status="ACTIVE")
    db.add(account_2)
    db.flush()
    org_2 = Organization(
        id=uuid4(),
        account_id=account_2.id,
        name="Org Marca 2",
        status="ACTIVE",
    )
    db.add(org_2)
    db.flush()
    memb_a_m2 = OrganizationUser(
        organization_id=org_2.id,
        user_id=usuario_a.id,
        role=OrganizationRole.OWNER.value,
        status=MembershipStatus.ACTIVE.value,
    )
    db.add(memb_a_m2)
    db.flush()

    unidad_2, device_2 = _crear_unidad_con_device(
        db, org_2.id, "Unidad Marca 2", "720000000000002", ahora - timedelta(days=30)
    )
    b2a, org_b2a = _crear_viewer_en_cuenta(db, account_2.id, "m2a")
    b2b, org_b2b = _crear_viewer_en_cuenta(db, account_2.id, "m2b")
    team_2a, m_a_2a, _, share_2a = _crear_team_con_share(
        db, account_2.id, "Team Marca 2 A", usuario_a, b2a, unidad_2, ahora
    )
    team_2b, m_a_2b, _, share_2b = _crear_team_con_share(
        db, account_2.id, "Team Marca 2 B", usuario_a, b2b, unidad_2, ahora
    )

    db.commit()
    for obj in (
        memb_a_m1,
        memb_a_m2,
        unidad_1,
        device_1,
        unidad_2,
        device_2,
        share_1a,
        share_1b,
        share_2a,
        share_2b,
    ):
        db.refresh(obj)
    for clave in (
        _USUARIOS,
        _UNIDADES,
        _ORGANIZACIONES,
        _SHARES_REVOCAR,
        _SHARES_REESCRIBIR,
        _OUTBOX_IDS,
        _OUTBOX_POR_SHARE,
    ):
        db.info.pop(clave, None)

    return {
        "a": usuario_a,
        "org_1": org_1,
        "org_1_otra": org_1_otra,
        "memb_a_m1": memb_a_m1,
        "unidad_1": unidad_1,
        "device_1": device_1,
        "b1a": b1a,
        "org_b1a": org_b1a,
        "b1b": b1b,
        "org_b1b": org_b1b,
        "team_1a": team_1a,
        "m_a_1a": m_a_1a,
        "share_1a": share_1a,
        "team_1b": team_1b,
        "m_a_1b": m_a_1b,
        "share_1b": share_1b,
        "org_2": org_2,
        "memb_a_m2": memb_a_m2,
        "unidad_2": unidad_2,
        "device_2": device_2,
        "b2a": b2a,
        "org_b2a": org_b2a,
        "b2b": b2b,
        "org_b2b": org_b2b,
        "team_2a": team_2a,
        "m_a_2a": m_a_2a,
        "share_2a": share_2a,
        "team_2b": team_2b,
        "m_a_2b": m_a_2b,
        "share_2b": share_2b,
    }


def _emitir_token_viewer(db_session, viewer, org, scope_store, issuer):
    return issue_for_subject(
        db_session,
        subject=ScopeSubject(organization_id=org.id, viewer_id=viewer.id),
        subject_id=viewer.id,
        issuer=issuer,
        store=scope_store,
    )


def _assert_ve_unidad_compartida(fake_valkey, scope_ref, unidad, device) -> None:
    dev_key, unit_key = scope_keys(scope_ref)
    assert dev_key in fake_valkey.hashes
    assert unit_key in fake_valkey.hashes
    assert str(unidad.unit_ref) in fake_valkey.hashes[unit_key]
    assert (
        json.loads(fake_valkey.hashes[unit_key][str(unidad.unit_ref)])["access"]
        == ACCESS_SHARED
    )
    assert str(device.device_ref) in fake_valkey.hashes[dev_key]


def _assert_no_ve_unidad(fake_valkey, scope_ref, unidad, device) -> None:
    dev_key, unit_key = scope_keys(scope_ref)
    assert str(unidad.unit_ref) not in fake_valkey.hashes.get(unit_key, {})
    assert str(device.device_ref) not in fake_valkey.hashes.get(dev_key, {})


_PERDIDAS_EN_MARCA_1 = [
    pytest.param(
        lambda _db, e: setattr(e["unidad_1"], "deleted_at", utcnow()),
        id="soft-delete-unidad-m1",
    ),
    pytest.param(
        lambda _db, e: setattr(e["unidad_1"], "organization_id", e["org_1_otra"].id),
        id="reasignar-org-sin-owner-m1",
    ),
    pytest.param(
        lambda _db, e: setattr(e["unidad_1"], "organization_id", e["org_2"].id),
        id="reasignar-unidad-a-otra-marca",
    ),
    pytest.param(
        lambda _db, e: setattr(e["memb_a_m1"], "role", OrganizationRole.MEMBER.value),
        id="rol-owner-a-member-m1",
    ),
    pytest.param(
        lambda _db, e: setattr(
            e["memb_a_m1"], "status", MembershipStatus.INACTIVE.value
        ),
        id="membresia-inactiva-m1",
    ),
    pytest.param(
        lambda db, e: db.delete(e["memb_a_m1"]),
        id="delete-membresia-m1",
    ),
]


@pytest.mark.parametrize("mutar", _PERDIDAS_EN_MARCA_1)
def test_perdida_de_derecho_en_una_marca_no_revoca_ni_encola_otra_marca(
    db_session,
    _dos_marcas_valkey,
    _escena_dos_marcas,
    mutar,
):
    """NEXUS-S3-05b3 T9 (inv-92f86dc3): A es owner de unidades en dos marcas y
    pierde el derecho en la primera. Solo los viewers de los teams de esa cuenta
    reciben fila en `revocation_outbox` (`reason='unit_right_lost'`) y se
    revocan; ningún viewer de la otra marca aparece en el outbox ni pierde su
    sesión ni sus shares."""
    fake_valkey, scope_store, issuer = _dos_marcas_valkey
    e = _escena_dos_marcas

    # Emitir data tokens previos para los viewers de ambas marcas.
    tok_b1a = _emitir_token_viewer(
        db_session, e["b1a"], e["org_b1a"], scope_store, issuer
    )
    tok_b1b = _emitir_token_viewer(
        db_session, e["b1b"], e["org_b1b"], scope_store, issuer
    )
    tok_b2a = _emitir_token_viewer(
        db_session, e["b2a"], e["org_b2a"], scope_store, issuer
    )
    tok_b2b = _emitir_token_viewer(
        db_session, e["b2b"], e["org_b2b"], scope_store, issuer
    )

    for tok in (tok_b1a, tok_b1b):
        _assert_ve_unidad_compartida(
            fake_valkey, tok.scope_ref, e["unidad_1"], e["device_1"]
        )
    for tok in (tok_b2a, tok_b2b):
        _assert_ve_unidad_compartida(
            fake_valkey, tok.scope_ref, e["unidad_2"], e["device_2"]
        )

    # 1. Flush (antes del commit): el outbox contiene solo viewers de Marca 1.
    mutar(db_session, e)
    db_session.flush()

    filas_outbox = db_session.execute(select(RevocationOutbox)).scalars().all()
    viewers_en_outbox = {f.viewer_user_id for f in filas_outbox}
    assert viewers_en_outbox == {e["b1a"].id, e["b1b"].id}
    assert viewers_en_outbox.isdisjoint({e["b2a"].id, e["b2b"].id, e["a"].id})
    assert len(filas_outbox) == 2
    assert all(
        f.reason == "unit_right_lost" and f.scope_ref is None for f in filas_outbox
    )

    revocados_info = db_session.info.get(_SHARES_REVOCAR, set())
    assert revocados_info == {
        (e["team_1a"].id, e["m_a_1a"].id, "unit_right_lost"),
        (e["team_1b"].id, e["m_a_1b"].id, "unit_right_lost"),
    }
    assert all(
        team_id not in {e["team_2a"].id, e["team_2b"].id}
        for team_id, _, _ in revocados_info
    )

    # 2. Commit: Marca 1 revocada; Marca 2 intacta en Valkey y en base de datos.
    db_session.commit()

    assert db_session.execute(select(RevocationOutbox)).scalars().all() == []

    for tok in (tok_b1a, tok_b1b):
        dev_key, unit_key = scope_keys(tok.scope_ref)
        assert dev_key not in fake_valkey.hashes
        assert unit_key not in fake_valkey.hashes
        assert fake_valkey.strings[revoked_key(tok.scope_ref)] == "unit_right_lost"

    for tok in (tok_b2a, tok_b2b):
        _assert_ve_unidad_compartida(
            fake_valkey, tok.scope_ref, e["unidad_2"], e["device_2"]
        )
        assert revoked_key(tok.scope_ref) not in fake_valkey.strings

    db_session.expire_all()
    assert db_session.get(TeamShare, e["share_1a"].id).status == "revoked"
    assert db_session.get(TeamShare, e["share_1b"].id).status == "revoked"
    assert db_session.get(TeamShare, e["share_2a"].id).status == "active"
    assert db_session.get(TeamShare, e["share_2b"].id).status == "active"

    # Al reemitir: los viewers de Marca 1 pierden la unidad; los de Marca 2 la conservan.
    for viewer, org in ((e["b1a"], e["org_b1a"]), (e["b1b"], e["org_b1b"])):
        nuevo = _emitir_token_viewer(db_session, viewer, org, scope_store, issuer)
        _assert_no_ve_unidad(fake_valkey, nuevo.scope_ref, e["unidad_1"], e["device_1"])

    for viewer, org in ((e["b2a"], e["org_b2a"]), (e["b2b"], e["org_b2b"])):
        nuevo = _emitir_token_viewer(db_session, viewer, org, scope_store, issuer)
        _assert_ve_unidad_compartida(
            fake_valkey, nuevo.scope_ref, e["unidad_2"], e["device_2"]
        )


# --- Reasignar el GPS de una unidad compartida entre marcas (NEXUS-S3-BLK-02) ---


def _desasignar_gps(_db, _e, asignacion):
    asignacion.unassigned_at = utcnow()


def _mover_gps_en_la_marca(db, e, asignacion):
    otra = Unit(id=uuid4(), organization_id=e["org_1"].id, name="Otra Marca 1")
    db.add(otra)
    db.flush()
    asignacion.unit_id = otra.id


def _mover_gps_a_otra_marca(_db, e, asignacion):
    asignacion.unit_id = e["unidad_2"].id


@pytest.mark.parametrize(
    "mutar",
    [
        pytest.param(_desasignar_gps, id="desasignar"),
        pytest.param(_mover_gps_en_la_marca, id="mover-en-la-marca"),
        pytest.param(_mover_gps_a_otra_marca, id="mover-a-unidad-de-otra-marca"),
    ],
)
def test_reasignar_gps_en_una_marca_no_encola_ni_revoca_en_otra(
    db_session, _dos_marcas_valkey, _escena_dos_marcas, mutar
):
    """NEXUS-S3-BLK-02 T8 (inv-92f86dc3): A comparte unidades en dos marcas y
    la de la marca 1 pierde su GPS. Solo reciben fila los viewers de los teams
    que comparten esa unidad; ni otro team de la marca 1 ni la marca 2."""
    fake_valkey, scope_store, issuer = _dos_marcas_valkey
    e = _escena_dos_marcas

    # Otro team de la marca 1, con A compartiendo una unidad distinta.
    ahora = utcnow()
    account_id = e["team_1a"].account_id
    unidad_3, device_3 = _crear_unidad_con_device(
        db_session, e["org_1"].id, "Unidad 3", "710000000000003", ahora
    )
    b1c, org_b1c = _crear_viewer_en_cuenta(db_session, account_id, "m1c")
    _crear_team_con_share(
        db_session, account_id, "Team Marca 1 C", e["a"], b1c, unidad_3, ahora
    )
    db_session.commit()

    afectados = [
        _emitir_token_viewer(db_session, e[v], e[f"org_{v}"], scope_store, issuer)
        for v in ("b1a", "b1b")
    ]
    ajenos = [
        (
            _emitir_token_viewer(db_session, viewer, org, scope_store, issuer),
            unidad,
            device,
        )
        for viewer, org, unidad, device in (
            (b1c, org_b1c, unidad_3, device_3),
            (e["b2a"], e["org_b2a"], e["unidad_2"], e["device_2"]),
            (e["b2b"], e["org_b2b"], e["unidad_2"], e["device_2"]),
        )
    ]
    for tok in afectados:
        _assert_ve_unidad_compartida(
            fake_valkey, tok.scope_ref, e["unidad_1"], e["device_1"]
        )
    asignacion = (
        db_session.query(UnitDevice)
        .filter(UnitDevice.unit_id == e["unidad_1"].id)
        .one()
    )

    mutar(db_session, e, asignacion)
    db_session.flush()

    filas = db_session.execute(select(RevocationOutbox)).scalars().all()
    assert sorted((str(f.viewer_user_id), f.reason) for f in filas) == sorted(
        (str(e[v].id), "unit_device_changed") for v in ("b1a", "b1b")
    )

    db_session.commit()

    assert db_session.execute(select(RevocationOutbox)).scalars().all() == []
    for tok in afectados:
        assert fake_valkey.strings[revoked_key(tok.scope_ref)] == "unit_device_changed"
    for tok, unidad, device in ajenos:
        assert revoked_key(tok.scope_ref) not in fake_valkey.strings
        _assert_ve_unidad_compartida(fake_valkey, tok.scope_ref, unidad, device)

    # Al reemitir, los viewers de la marca 1 ya no reciben ese GPS.
    for v in ("b1a", "b1b"):
        nuevo = _emitir_token_viewer(
            db_session, e[v], e[f"org_{v}"], scope_store, issuer
        )
        dev_key, _ = scope_keys(nuevo.scope_ref)
        assert str(e["device_1"].device_ref) not in fake_valkey.hashes.get(dev_key, {})


# --- NEXUS-S3-05b2 T5: /suspend solo OWNER ---


def _filas_del_team(db_session, team_id):
    db_session.expire_all()
    team = db_session.get(Team, team_id)
    miembros = [
        (m.id, m.role, m.ended_at)
        for m in db_session.query(TeamMember).filter_by(team_id=team_id).all()
    ]
    invites = [
        (i.id, i.is_active)
        for i in db_session.query(TeamInvite).filter_by(team_id=team_id).all()
    ]
    return team.status, sorted(miembros, key=str), sorted(invites, key=str)


def test_admin_de_la_misma_marca_no_puede_suspender(
    authenticated_client, db_session, insider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _create_invite(authenticated_client, team_id)
    _insert_legacy_member(db_session, team_id, insider, role="ADMIN")
    antes = _filas_del_team(db_session, team_id)
    mock_kafka_producer.publish_team_event.reset_mock()

    _act_as(insider)
    res = authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")

    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == "Solo el OWNER puede suspender el team"
    assert _filas_del_team(db_session, team_id) == antes
    assert antes[0] == "ACTIVE"
    mock_kafka_producer.publish_team_event.assert_not_called()


def test_owner_de_la_misma_marca_si_puede_suspender(
    authenticated_client, db_session, insider, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _insert_legacy_member(db_session, team_id, insider, role="OWNER")

    _act_as(insider)
    res = authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")

    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["status"] == "SUSPENDED"


@pytest.mark.parametrize("rol", [None, "OWNER"])
def test_otra_marca_no_suspende_y_conserva_su_codigo(
    authenticated_client, db_session, outsider, mock_kafka_producer, rol
):
    """Otra marca recibe el mismo 403 de antes (no miembro o TENANT_MISMATCH),
    nunca el 403 de rol, y el team no cambia."""
    team_id = _create_team(authenticated_client)
    _create_invite(authenticated_client, team_id)
    if rol:
        _insert_legacy_member(db_session, team_id, outsider, role=rol)
    antes = _filas_del_team(db_session, team_id)
    mock_kafka_producer.publish_team_event.reset_mock()

    _act_as(outsider)
    res = authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")

    assert res.status_code == status.HTTP_403_FORBIDDEN
    esperado = TENANT_MISMATCH if rol else "No eres miembro de este team"
    assert res.json()["detail"] == esperado
    assert _filas_del_team(db_session, team_id) == antes
    mock_kafka_producer.publish_team_event.assert_not_called()
