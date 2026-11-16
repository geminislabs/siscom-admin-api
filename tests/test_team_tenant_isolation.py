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
from app.models.team import Team, TeamInvite, TeamMember, TeamShare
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
