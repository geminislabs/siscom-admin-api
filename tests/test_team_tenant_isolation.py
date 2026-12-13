"""Aislamiento de tenant (cuenta/marca) en Teams — NEXUS-S2-01.

Una invitación y los permisos de gestión de un team quedan atados a la cuenta
comercial dueña del team. Ningún token ni rol sirve desde otra cuenta.
"""

from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, status

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.main import app
from app.models.account import Account
from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.team import (
    MembershipEndReason,
    Team,
    TeamInvite,
    TeamMember,
    TeamShare,
)
from app.models.unit import Unit
from app.models.user import User
from app.services.team_service import TENANT_MISMATCH, TeamService
from app.utils.datetime import utcnow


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
