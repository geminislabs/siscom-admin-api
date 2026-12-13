"""Fuentes compartidas en teams y vigencia de membresías — NEXUS-S2-02."""

from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import status

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.main import app
from app.models.account import Account
from app.models.organization import Organization
from app.models.organization_user import OrganizationRole, OrganizationUser
from app.models.team import Team, TeamInvite, TeamMember
from app.models.unit import Unit
from app.models.unit_profile import UnitProfile
from app.models.user import User
from app.models.vehicle_profile import VehicleProfile
from app.services.team_share_service import (
    MEMBERSHIP_EXPIRED,
    SHARE_ALREADY_EXISTS,
    SHARE_MODERATION_ONLY,
    SHARE_REQUIRES_SELF,
    SHARE_REVOKED,
    TEAM_EXPIRED,
    VEHICLE_SHARE_REQUIRES_ORG_OWNER,
    TeamShareService,
    can_share_unit,
)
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
def org_member(db_session, test_organization_data):
    """Usuario de la misma organización con rol `member` (no dueño)."""
    user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub=f"member-{uuid4()}",
        email=f"member-{uuid4().hex[:8]}@test.com",
        full_name="Org Member",
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(
        OrganizationUser(
            organization_id=test_organization_data.id,
            user_id=user.id,
            role=OrganizationRole.MEMBER.value,
        )
    )
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def foreign_unit(db_session):
    account = Account(id=uuid4(), name="Otra Marca", status="ACTIVE")
    db_session.add(account)
    db_session.commit()
    org = Organization(
        id=uuid4(), account_id=account.id, name="Org ajena", status="ACTIVE"
    )
    db_session.add(org)
    db_session.commit()
    unit = Unit(id=uuid4(), organization_id=org.id, name="Ajeno")
    db_session.add(unit)
    db_session.commit()
    return unit


def _future(**kw) -> str:
    return (utcnow() + timedelta(**kw)).isoformat()


def _create_team(client) -> str:
    res = client.post("/api/v1/teams", json={"name": "Familia", "type": "FAMILY"})
    assert res.status_code == status.HTTP_201_CREATED
    return res.json()["data"]["id"]


def _my_member_id(client, team_id, user_id) -> str:
    res = client.get(f"/api/v1/teams/{team_id}/members")
    return next(m["id"] for m in res.json()["data"] if m["user_id"] == str(user_id))


def _join(client, team_id, user, owner, membership_expires_at=None) -> str:
    body = {
        "invite_method": "LINK",
        "invited_role": "MEMBER",
        "expires_at": _future(days=1),
    }
    if membership_expires_at:
        body["membership_expires_at"] = membership_expires_at
    invite = client.post(f"/api/v1/teams/{team_id}/invites", json=body).json()["data"]
    _act_as(user)
    res = client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED, res.text
    _act_as(owner)
    return res.json()["data"]["member_id"]


def _share(client, team_id, member_id, **body):
    return client.post(f"/api/v1/teams/{team_id}/members/{member_id}/shares", json=body)


# --- Compartir vehículos: solo el dueño de la organización ---


def test_owner_de_la_org_comparte_su_vehiculo(
    authenticated_client, test_user_data, test_unit_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)

    res = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text
    data = res.json()["data"]
    assert data["status"] == "active"
    assert data["unit_id"] == str(test_unit_data.id)
    assert data["is_effective"] is True
    events = [
        c[0][0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_SHARE_CREATED" in events


def test_member_de_la_org_no_puede_compartir_vehiculo(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    member_id = _join(authenticated_client, team_id, org_member, test_user_data)

    _act_as(org_member)
    res = _share(
        authenticated_client,
        team_id,
        member_id,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == VEHICLE_SHARE_REQUIRES_ORG_OWNER

    # «No compartir nada» sí lo puede declarar cualquiera.
    res = _share(authenticated_client, team_id, member_id, source_type="none")
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["data"]["is_effective"] is False


def test_nadie_comparte_en_nombre_de_otro(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    member_id = _join(authenticated_client, team_id, org_member, test_user_data)

    res = _share(
        authenticated_client,
        team_id,
        member_id,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == SHARE_REQUIRES_SELF


def test_unidad_de_otra_marca_responde_404(
    authenticated_client, test_user_data, foreign_unit, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    res = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(foreign_unit.id),
    )
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_compartir_duplicado_responde_409(
    authenticated_client, test_user_data, test_unit_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    body = {"source_type": "vehicle", "unit_id": str(test_unit_data.id)}
    assert _share(authenticated_client, team_id, me, **body).status_code == 201
    res = _share(authenticated_client, team_id, me, **body)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == SHARE_ALREADY_EXISTS


@pytest.mark.parametrize(
    "body",
    [
        {"source_type": "vehicle"},
        {"source_type": "none", "unit_id": str(uuid4())},
        {"source_type": "phone"},
        {"source_type": "none", "expires_at": "2000-01-01T00:00:00Z"},
    ],
)
def test_payload_invalido_responde_422(
    authenticated_client, test_user_data, mock_kafka_producer, body
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    res = _share(authenticated_client, team_id, me, **body)
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# --- Ciclo de vida y moderación ---


def test_moderador_pausa_pero_no_reactiva(
    authenticated_client,
    test_user_data,
    org_member,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    member_id = _join(authenticated_client, team_id, org_member, test_user_data)
    _act_as(org_member)
    share_id = _share(
        authenticated_client, team_id, member_id, source_type="none"
    ).json()["data"]["id"]
    url = f"/api/v1/teams/{team_id}/shares/{share_id}"

    _act_as(test_user_data)  # OWNER del team
    res = authenticated_client.patch(url, json={"status": "paused"})
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["status"] == "paused"

    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == SHARE_MODERATION_ONLY

    res = authenticated_client.patch(url, json={"expires_at": _future(days=3)})
    assert res.status_code == status.HTTP_403_FORBIDDEN

    _act_as(org_member)  # quien comparte sí reactiva
    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["status"] == "active"


def test_miembro_comun_no_modera_shares_ajenos(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    share_id = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    ).json()["data"]["id"]
    _join(authenticated_client, team_id, org_member, test_user_data)

    _act_as(org_member)
    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/shares/{share_id}", json={"status": "revoked"}
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN


def test_revocado_es_terminal_y_libera_la_unidad(
    authenticated_client, test_user_data, test_unit_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    body = {"source_type": "vehicle", "unit_id": str(test_unit_data.id)}
    share_id = _share(authenticated_client, team_id, me, **body).json()["data"]["id"]
    url = f"/api/v1/teams/{team_id}/shares/{share_id}"

    assert (
        authenticated_client.patch(url, json={"status": "revoked"}).status_code == 200
    )
    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == SHARE_REVOKED

    # La misma unidad se puede volver a compartir con un registro nuevo.
    assert _share(authenticated_client, team_id, me, **body).status_code == 201


def test_reactivar_vehiculo_repite_la_verificacion_de_dueno(
    authenticated_client,
    db_session,
    test_user_data,
    test_organization_data,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    share_id = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    ).json()["data"]["id"]
    url = f"/api/v1/teams/{team_id}/shares/{share_id}"
    assert authenticated_client.patch(url, json={"status": "paused"}).status_code == 200

    # Mientras estaba pausado, pierde la propiedad de la organización.
    membership = (
        db_session.query(OrganizationUser)
        .filter(
            OrganizationUser.user_id == test_user_data.id,
            OrganizationUser.organization_id == test_organization_data.id,
        )
        .one()
    )
    membership.role = OrganizationRole.MEMBER.value
    db_session.commit()
    db_session.refresh(test_user_data)

    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == VEHICLE_SHARE_REQUIRES_ORG_OWNER


def test_listado_filtra_por_estado_y_miembro(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    member_id = _join(authenticated_client, team_id, org_member, test_user_data)
    _act_as(org_member)
    sid = _share(authenticated_client, team_id, member_id, source_type="none").json()[
        "data"
    ]["id"]
    authenticated_client.patch(
        f"/api/v1/teams/{team_id}/shares/{sid}", json={"status": "paused"}
    )

    base = f"/api/v1/teams/{team_id}/shares"
    assert len(authenticated_client.get(base).json()["data"]) == 2
    paused = authenticated_client.get(base, params={"status": "paused"}).json()["data"]
    assert [s["id"] for s in paused] == [sid]
    mine = authenticated_client.get(base, params={"member_id": me}).json()["data"]
    assert len(mine) == 1 and mine[0]["user_id"] == str(test_user_data.id)


def test_no_miembro_no_lista_shares(
    authenticated_client, test_user_data, org_member, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _act_as(org_member)
    res = authenticated_client.get(f"/api/v1/teams/{team_id}/shares")
    assert res.status_code == status.HTTP_403_FORBIDDEN


# --- Vigencia de la membresía ---


def test_membresia_hereda_vigencia_de_la_invitacion_y_luego_es_independiente(
    authenticated_client,
    db_session,
    test_user_data,
    org_member,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    vence = utcnow() + timedelta(days=30)
    member_id = _join(
        authenticated_client,
        team_id,
        org_member,
        test_user_data,
        membership_expires_at=vence.isoformat(),
    )

    member = db_session.get(TeamMember, member_id)
    db_session.refresh(member)
    assert member.expires_at.replace(tzinfo=None) == vence
    invite = db_session.query(TeamInvite).filter(TeamInvite.team_id == team_id).one()
    assert invite.expires_at.replace(tzinfo=None) < vence  # relojes distintos

    nuevo = utcnow() + timedelta(days=90)
    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{member_id}",
        json={"expires_at": nuevo.isoformat()},
    )
    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["data"]["expires_at"].startswith(nuevo.date().isoformat())
    db_session.refresh(invite)
    assert invite.membership_expires_at.replace(tzinfo=None) == vence

    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{member_id}",
        json={"clear_expires_at": True},
    )
    assert res.json()["data"]["expires_at"] is None


def test_vigencia_efectiva_es_la_menor(
    authenticated_client, test_user_data, org_member, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    corta = utcnow() + timedelta(days=2)
    member_id = _join(
        authenticated_client,
        team_id,
        org_member,
        test_user_data,
        membership_expires_at=corta.isoformat(),
    )
    _act_as(org_member)
    data = _share(
        authenticated_client,
        team_id,
        member_id,
        source_type="none",
        expires_at=_future(days=10),
    ).json()["data"]
    assert data["membership_expires_at"].startswith(corta.date().isoformat())
    assert data["effective_expires_at"] == data["membership_expires_at"]


def test_invitacion_expone_membership_expires_at(
    authenticated_client, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "expires_at": _future(days=1),
            "membership_expires_at": _future(days=30),
        },
    )
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["data"]["membership_expires_at"] is not None

    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "expires_at": _future(days=1),
            "membership_expires_at": "2000-01-01T00:00:00Z",
        },
    )
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# --- Lógica pura de vigencia efectiva ---


def test_is_effective_respeta_estado_fuente_y_los_tres_relojes():
    from app.models.team import TeamShare
    from app.services.team_share_service import is_effective

    def share(**kw):
        base = {"source_type": "vehicle", "unit_id": uuid4(), "status": "active"}
        return TeamShare(**{**base, **kw})

    pasado = utcnow() - timedelta(minutes=1)
    team = Team(expires_at=None)
    vigente = TeamMember(expires_at=None)
    vencido = TeamMember(expires_at=pasado)

    assert is_effective(team, vigente, share())
    assert not is_effective(team, vencido, share())  # la membresía caducó
    assert not is_effective(Team(expires_at=pasado), vigente, share())  # el team
    assert not is_effective(team, vigente, share(expires_at=pasado))  # el share
    assert not is_effective(team, vigente, share(status="paused"))
    assert not is_effective(team, vigente, share(source_type="none", unit_id=None))


# --- Rutas de error y ciclo de vida adicionales (T2) ---


def test_no_se_comparte_en_team_suspendido(
    authenticated_client, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    assert (
        authenticated_client.post(f"/api/v1/teams/{team_id}/suspend").status_code == 200
    )
    res = _share(authenticated_client, team_id, me, source_type="none")
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_none_duplicado_responde_409_y_revocado_lo_libera(
    authenticated_client, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    sid = _share(authenticated_client, team_id, me, source_type="none").json()["data"][
        "id"
    ]
    res = _share(authenticated_client, team_id, me, source_type="none")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == SHARE_ALREADY_EXISTS

    authenticated_client.patch(
        f"/api/v1/teams/{team_id}/shares/{sid}", json={"status": "revoked"}
    )
    res = _share(authenticated_client, team_id, me, source_type="none")
    assert res.status_code == status.HTTP_201_CREATED


def test_unidad_eliminada_responde_404(
    authenticated_client,
    db_session,
    test_user_data,
    test_unit_data,
    mock_kafka_producer,
):
    test_unit_data.deleted_at = utcnow()
    db_session.commit()
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    res = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_unidad_inexistente_responde_404(
    authenticated_client, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    res = _share(
        authenticated_client, team_id, me, source_type="vehicle", unit_id=str(uuid4())
    )
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_share_de_otro_team_responde_404(
    authenticated_client, test_user_data, mock_kafka_producer
):
    """El share_id no sirve fuera de su team (sin IDOR entre teams)."""
    team_a = _create_team(authenticated_client)
    team_b = _create_team(authenticated_client)
    me_a = _my_member_id(authenticated_client, team_a, test_user_data.id)
    sid = _share(authenticated_client, team_a, me_a, source_type="none").json()["data"][
        "id"
    ]

    res = authenticated_client.patch(
        f"/api/v1/teams/{team_b}/shares/{sid}", json={"status": "revoked"}
    )
    assert res.status_code == status.HTTP_404_NOT_FOUND
    res = authenticated_client.patch(
        f"/api/v1/teams/{team_a}/shares/{uuid4()}", json={"status": "paused"}
    )
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_quien_comparte_fija_y_quita_su_vigencia(
    authenticated_client, test_user_data, test_unit_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    sid = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    ).json()["data"]["id"]
    url = f"/api/v1/teams/{team_id}/shares/{sid}"

    vence = utcnow() + timedelta(days=5)
    res = authenticated_client.patch(url, json={"expires_at": vence.isoformat()})
    assert res.status_code == status.HTTP_200_OK, res.text
    data = res.json()["data"]
    assert data["expires_at"].startswith(vence.date().isoformat())
    assert data["effective_expires_at"] == data["expires_at"]
    assert data["is_effective"] is True

    res = authenticated_client.patch(url, json={"clear_expires_at": True})
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["expires_at"] is None
    assert res.json()["data"]["effective_expires_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"status": "deleted"},
    ],
)
def test_update_payload_invalido_responde_422(
    authenticated_client, test_user_data, mock_kafka_producer, body
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    sid = _share(authenticated_client, team_id, me, source_type="none").json()["data"][
        "id"
    ]
    res = authenticated_client.patch(f"/api/v1/teams/{team_id}/shares/{sid}", json=body)
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_update_expires_y_clear_son_excluyentes(
    authenticated_client, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    sid = _share(authenticated_client, team_id, me, source_type="none").json()["data"][
        "id"
    ]
    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/shares/{sid}",
        json={"expires_at": _future(days=1), "clear_expires_at": True},
    )
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_moderador_revoca_share_ajeno(
    authenticated_client, test_user_data, org_member, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    member_id = _join(authenticated_client, team_id, org_member, test_user_data)
    _act_as(org_member)
    sid = _share(authenticated_client, team_id, member_id, source_type="none").json()[
        "data"
    ]["id"]

    _act_as(test_user_data)
    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/shares/{sid}", json={"status": "revoked"}
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["status"] == "revoked"


def test_membresia_vencida_apaga_el_share(
    authenticated_client,
    db_session,
    test_user_data,
    test_unit_data,
    org_member,
    mock_kafka_producer,
):
    """El reloj del miembro corta el share aunque el share siga activo, y
    quien sigue vigente en el team lo ve apagado."""
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    _join(authenticated_client, team_id, org_member, test_user_data)
    _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    member = db_session.get(TeamMember, me)
    member.expires_at = utcnow() - timedelta(minutes=1)
    db_session.commit()

    _act_as(org_member)
    data = authenticated_client.get(f"/api/v1/teams/{team_id}/shares").json()["data"]
    assert len(data) == 1
    assert data[0]["status"] == "active"
    assert data[0]["is_effective"] is False
    assert data[0]["remaining_seconds"] == 0


# --- Reloj de tres niveles (NEXUS-S3-02) ---


def test_membresia_vencida_cuenta_como_no_miembro(
    authenticated_client, db_session, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    member = db_session.get(TeamMember, me)
    member.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()

    res = authenticated_client.get(f"/api/v1/teams/{team_id}/shares")
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == MEMBERSHIP_EXPIRED


def test_compartir_con_membresia_vencida_da_membership_expired(
    authenticated_client, db_session, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    member = db_session.get(TeamMember, me)
    member.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()

    res = _share(authenticated_client, team_id, me, source_type="none")
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == MEMBERSHIP_EXPIRED


def test_compartir_en_team_con_reloj_vencido_da_team_expired(
    authenticated_client, db_session, test_user_data, mock_kafka_producer
):
    """El reloj manda aunque el job aún no haya pasado el team a `expired`."""
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    team = db_session.get(Team, team_id)
    team.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()
    assert team.status == "ACTIVE"

    res = _share(authenticated_client, team_id, me, source_type="none")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["detail"] == TEAM_EXPIRED


def test_compartir_en_team_expirado_da_team_expired(
    authenticated_client, db_session, test_user_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    team = db_session.get(Team, team_id)
    team.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()
    assert (
        authenticated_client.post(f"/api/v1/teams/{team_id}/expire").status_code
        == status.HTTP_200_OK
    )

    res = _share(authenticated_client, team_id, me, source_type="none")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["detail"] == TEAM_EXPIRED


def test_listado_expone_effective_expires_at_y_remaining_seconds(
    authenticated_client,
    db_session,
    test_user_data,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
        expires_at=_future(days=3),
    )
    url = f"/api/v1/teams/{team_id}/shares"

    # Solo el share tiene reloj: manda el share.
    data = authenticated_client.get(url).json()["data"][0]
    assert data["effective_expires_at"] == data["expires_at"]
    assert 3 * 86400 - 60 <= data["remaining_seconds"] <= 3 * 86400
    assert data["is_effective"] is True

    # El team vence antes: manda el team.
    team = db_session.get(Team, team_id)
    team.expires_at = utcnow() + timedelta(hours=1)
    db_session.commit()
    data = authenticated_client.get(url).json()["data"][0]
    assert data["effective_expires_at"] != data["expires_at"]
    assert 3600 - 60 <= data["remaining_seconds"] <= 3600
    assert data["is_effective"] is True


def test_listado_sin_relojes_remaining_seconds_es_null(
    authenticated_client, test_user_data, test_unit_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    data = authenticated_client.get(f"/api/v1/teams/{team_id}/shares").json()["data"]
    assert data[0]["effective_expires_at"] is None
    assert data[0]["remaining_seconds"] is None
    assert data[0]["is_effective"] is True


def test_remaining_seconds_none_cero_y_entero():
    from app.utils.datetime import remaining_seconds

    now = utcnow()
    assert remaining_seconds(None, now) is None
    assert remaining_seconds(now, now) == 0
    assert remaining_seconds(now - timedelta(hours=1), now) == 0
    assert remaining_seconds(now + timedelta(seconds=90, milliseconds=900), now) == 90


def test_is_effective_respeta_now_inyectado():
    from app.models.team import TeamShare
    from app.services.team_share_service import is_effective

    vence = utcnow() + timedelta(hours=1)
    share = TeamShare(source_type="vehicle", unit_id=uuid4(), status="active")
    team = Team(expires_at=vence)
    member = TeamMember(expires_at=None)
    assert is_effective(team, member, share, now=vence - timedelta(seconds=1))
    assert not is_effective(team, member, share, now=vence)  # el instante exacto


def test_effective_expires_at_toma_la_menor_de_los_tres_o_none():
    from app.models.team import TeamShare
    from app.services.team_share_service import effective_expires_at

    corta = utcnow() + timedelta(days=1)
    media = utcnow() + timedelta(days=5)
    larga = utcnow() + timedelta(days=9)

    def eea(t=None, m=None, s=None):
        return effective_expires_at(
            Team(expires_at=t), TeamMember(expires_at=m), TeamShare(expires_at=s)
        )

    assert eea() is None  # NULL en los tres = sin límite
    assert eea(s=larga) == larga
    assert eea(m=corta) == corta
    assert eea(t=media) == media
    assert eea(s=larga, m=corta) == corta
    # Cada reloj puede ser el que manda.
    assert eea(t=corta, m=media, s=larga) == corta
    assert eea(t=larga, m=corta, s=media) == corta
    assert eea(t=media, m=larga, s=corta) == corta


def test_effective_expires_at_compara_aware_y_naive():
    from datetime import timezone

    from app.models.team import TeamShare
    from app.services.team_share_service import effective_expires_at

    naive = utcnow() + timedelta(hours=1)
    aware = (utcnow() + timedelta(hours=2)).replace(tzinfo=timezone.utc)
    assert (
        effective_expires_at(
            Team(expires_at=aware), TeamMember(), TeamShare(expires_at=naive)
        )
        == naive
    )


def test_is_within_null_es_sin_limite_y_el_instante_exacto_ya_vencio():
    from app.services.team_share_service import is_within

    now = utcnow()
    assert is_within(None, now)
    assert is_within(now + timedelta(seconds=1), now)
    assert not is_within(now, now)  # now >= expires_at → no vigente
    assert not is_within(now - timedelta(seconds=1), now)


# --- Restricciones en base de datos ---


def _raw_share(db_session, team_id, member_id, **kw):
    from app.models.team import TeamShare

    base = {
        "team_id": team_id,
        "member_id": member_id,
        "source_type": "none",
        "unit_id": None,
        "status": "active",
        "created_at": utcnow(),
        "updated_at": utcnow(),
    }
    db_session.add(TeamShare(**{**base, **kw}))
    db_session.flush()


@pytest.mark.parametrize(
    "kw",
    [
        {"source_type": "phone"},
        {"status": "expired"},
        {"source_type": "vehicle", "unit_id": None},
    ],
)
def test_check_constraints_de_team_shares(
    authenticated_client, db_session, test_user_data, mock_kafka_producer, kw
):
    from sqlalchemy.exc import IntegrityError

    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    with pytest.raises(IntegrityError):
        _raw_share(db_session, team_id, me, **kw)
    db_session.rollback()


def test_indice_unico_de_unidad_viva(
    authenticated_client,
    db_session,
    test_user_data,
    test_unit_data,
    mock_kafka_producer,
):
    from sqlalchemy.exc import IntegrityError

    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    vehiculo = {"source_type": "vehicle", "unit_id": test_unit_data.id}
    _raw_share(db_session, team_id, me, status="revoked", **vehiculo)
    _raw_share(db_session, team_id, me, **vehiculo)  # revocado no cuenta
    with pytest.raises(IntegrityError):
        _raw_share(db_session, team_id, me, status="paused", **vehiculo)
    db_session.rollback()


def test_modelo_y_migracion_048_declaran_las_mismas_restricciones():
    """El harness construye desde la metadata; producción, desde la 048.
    Si divergen, los tests dejarían de probar lo que corre en producción."""
    import importlib

    from sqlalchemy import CheckConstraint, Index

    from app.models.team import TeamShare

    mig = importlib.import_module(
        "app.db.migrations.versions.048_team_shares_y_vigencias"
    )
    sql = " ".join(mig.sentencias())
    table = TeamShare.__table__
    nombres = {c.name for c in table.constraints if isinstance(c, CheckConstraint)}
    nombres |= {i.name for i in table.indexes if isinstance(i, Index)}
    assert nombres, "el modelo no declara restricciones"
    for nombre in nombres:
        assert nombre in sql, f"{nombre} está en el modelo pero no en la 048"
    for col in ("team_id", "member_id", "source_type", "unit_id", "expires_at"):
        assert col in table.c and col in sql
    assert "membership_expires_at" in sql and "team.members" in sql


def test_can_share_unit_es_la_regla_unica(
    db_session,
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    foreign_unit,
    mock_kafka_producer,
):
    """NEXUS-S3-05e: la regla pura que comparten el POST y shareable-units."""
    team_id = _create_team(authenticated_client)
    team = db_session.get(Team, team_id)
    owner = db_session.get(User, test_user_data.id)

    assert can_share_unit(db_session, team, owner, test_unit_data) is True
    # Sin unidad, de otra marca o no-owner de su organización: no.
    assert can_share_unit(db_session, team, owner, None) is False
    assert can_share_unit(db_session, team, owner, foreign_unit) is False
    assert can_share_unit(db_session, team, org_member, test_unit_data) is False

    test_unit_data.deleted_at = utcnow()
    db_session.flush()
    assert can_share_unit(db_session, team, owner, test_unit_data) is False


# --- NEXUS-S3-05e: consulta de shareable-units ---


def _unit(db, org_id, name, plate=None, deleted=False) -> Unit:
    unit = Unit(id=uuid4(), organization_id=org_id, name=name)
    if deleted:
        unit.deleted_at = utcnow()
    db.add(unit)
    db.flush()
    if plate is not None:
        db.add(UnitProfile(unit_id=unit.id, unit_type="vehicle"))
        db.flush()
        db.add(VehicleProfile(unit_id=unit.id, plate=plate))
    db.commit()
    return unit


def test_list_shareable_units_filtra_ordena_y_trae_placa(
    db_session,
    authenticated_client,
    test_user_data,
    test_organization_data,
    test_unit_data,
    foreign_unit,
    mock_kafka_producer,
):
    org_id = test_organization_data.id
    zeta = _unit(db_session, org_id, "Zeta", plate="ZZZ-999")
    alfa_1 = _unit(db_session, org_id, "Alfa")
    alfa_2 = _unit(db_session, org_id, "Alfa", plate="AAA-111")
    _unit(db_session, org_id, "Borrada", deleted=True)
    # Otra organización de la misma marca donde el usuario no es owner.
    otra_org = Organization(
        id=uuid4(),
        account_id=test_organization_data.account_id,
        name="Org hermana",
        status="ACTIVE",
    )
    db_session.add(otra_org)
    db_session.commit()
    _unit(db_session, otra_org.id, "Hermana")

    team_id = _create_team(authenticated_client)
    team = db_session.get(Team, team_id)
    owner = db_session.get(User, test_user_data.id)

    def listado():
        db_session.expire_all()
        return [
            (u.id, p)
            for u, p in TeamShareService.list_shareable_units(db_session, team, owner)
        ]

    alfas = sorted([(alfa_1.id, None), (alfa_2.id, "AAA-111")], key=lambda r: r[0])
    esperado = [*alfas, (test_unit_data.id, None), (zeta.id, "ZZZ-999")]
    assert listado() == esperado

    # Un share vivo (active o paused) la saca; revocado la devuelve.
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    res = _share(
        authenticated_client, team_id, me, source_type="vehicle", unit_id=str(zeta.id)
    )
    assert res.status_code == 201
    url = f"/api/v1/teams/{team_id}/shares/{res.json()['data']['id']}"
    assert zeta.id not in [u for u, _ in listado()]
    assert authenticated_client.patch(url, json={"status": "paused"}).status_code == 200
    assert zeta.id not in [u for u, _ in listado()]
    assert (
        authenticated_client.patch(url, json={"status": "revoked"}).status_code == 200
    )
    assert listado() == esperado

    # Un share `none` no excluye ninguna unidad.
    assert (
        _share(authenticated_client, team_id, me, source_type="none").status_code == 201
    )
    assert listado() == esperado

    # Cada fila cumple la regla única; las ajenas nunca aparecen.
    for unit, _ in TeamShareService.list_shareable_units(db_session, team, owner):
        assert can_share_unit(db_session, team, owner, unit)
    assert foreign_unit.id not in [u for u, _ in listado()]


def test_list_shareable_units_vacio_para_quien_no_es_owner(
    db_session,
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    team = db_session.get(Team, team_id)
    assert TeamShareService.list_shareable_units(db_session, team, org_member) == []


def test_list_shareable_units_no_hace_n_mas_1(
    db_session,
    _engine,
    authenticated_client,
    test_user_data,
    test_organization_data,
    mock_kafka_producer,
):
    from sqlalchemy import event

    for i in range(6):
        _unit(db_session, test_organization_data.id, f"U{i}", plate=f"P{i}")
    team_id = _create_team(authenticated_client)
    team = db_session.get(Team, team_id)
    owner = db_session.get(User, test_user_data.id)
    assert owner.organization_memberships  # carga perezosa fuera de la medición

    sentencias = []

    def contar(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            sentencias.append(statement)

    event.listen(_engine, "before_cursor_execute", contar)
    try:
        filas = TeamShareService.list_shareable_units(db_session, team, owner)
    finally:
        event.remove(_engine, "before_cursor_execute", contar)
    assert len(filas) == 6
    assert len(sentencias) == 1, sentencias


# --- GET /teams/{id}/shareable-units (NEXUS-S3-05e) ---


def test_endpoint_shareable_units_lista_y_excluye_lo_compartido(
    authenticated_client, test_user_data, test_unit_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    url = f"/api/v1/teams/{team_id}/shareable-units"
    mock_kafka_producer.publish_team_event.reset_mock()

    res = authenticated_client.get(url)
    assert res.status_code == status.HTTP_200_OK, res.text
    data = res.json()["data"]
    assert [u["unit_id"] for u in data] == [str(test_unit_data.id)]
    assert set(data[0]) == {"unit_id", "name", "plate"}
    mock_kafka_producer.publish_team_event.assert_not_called()

    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    created = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    assert created.status_code == status.HTTP_201_CREATED

    res = authenticated_client.get(url)
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"data": []}


def test_endpoint_shareable_units_no_miembro_da_404(
    authenticated_client, test_user_data, org_member, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _act_as(org_member)
    res = authenticated_client.get(f"/api/v1/teams/{team_id}/shareable-units")
    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert res.json()["detail"] == "Team no encontrado"


# --- T8: contrato HTTP de shareable-units (NEXUS-S3-05e) ---


def _shareable(client, team_id):
    return client.get(f"/api/v1/teams/{team_id}/shareable-units")


def test_endpoint_shareable_units_lista_vacia_es_200(
    authenticated_client, test_user_data, mock_kafka_producer
):
    # Owner sin unidades en su organización: 200 con data vacía, no 404.
    team_id = _create_team(authenticated_client)
    res = _shareable(authenticated_client, team_id)
    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json() == {"data": []}


def test_endpoint_shareable_units_contrato_orden_exclusiones_y_placa(
    db_session,
    authenticated_client,
    test_user_data,
    test_organization_data,
    foreign_unit,
    mock_kafka_producer,
):
    org_id = test_organization_data.id
    beta = _unit(db_session, org_id, "Beta")  # sin vehicle_profile → plate null
    alfa_a = _unit(db_session, org_id, "Alfa", plate="AAA-111")
    alfa_b = _unit(db_session, org_id, "Alfa")
    _unit(db_session, org_id, "Borrada", plate="DEL-000", deleted=True)
    activa = _unit(db_session, org_id, "Con share activo", plate="ACT-1")
    pausada = _unit(db_session, org_id, "Con share pausado")
    revocada = _unit(db_session, org_id, "Con share revocado", plate="REV-1")

    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)

    def compartir(unit):
        res = _share(
            authenticated_client,
            team_id,
            me,
            source_type="vehicle",
            unit_id=str(unit.id),
        )
        assert res.status_code == status.HTTP_201_CREATED, res.text
        return f"/api/v1/teams/{team_id}/shares/{res.json()['data']['id']}"

    compartir(activa)
    url_pausada = compartir(pausada)
    url_revocada = compartir(revocada)
    assert (
        authenticated_client.patch(url_pausada, json={"status": "paused"}).status_code
        == 200
    )
    assert (
        authenticated_client.patch(url_revocada, json={"status": "revoked"}).status_code
        == 200
    )

    res = _shareable(authenticated_client, team_id)
    assert res.status_code == status.HTTP_200_OK, res.text
    body = res.json()
    assert set(body) == {"data"}
    data = body["data"]

    # Ninguna fila expone organization_id (ni ninguna otra clave fuera del contrato).
    assert "organization_id" not in res.text
    assert all(set(u) == {"unit_id", "name", "plate"} for u in data)

    # Orden por name y, a igualdad de name, por unit_id.
    alfas = sorted(
        [(str(alfa_a.id), "Alfa", "AAA-111"), (str(alfa_b.id), "Alfa", None)],
        key=lambda r: r[0],
    )
    esperado = [
        *alfas,
        (str(beta.id), "Beta", None),
        (str(revocada.id), "Con share revocado", "REV-1"),  # revocado reaparece
    ]
    assert [(u["unit_id"], u["name"], u["plate"]) for u in data] == esperado

    # Fuera: borrada, share activo, share pausado y la unidad de otra marca.
    ids = {u["unit_id"] for u in data}
    assert str(activa.id) not in ids
    assert str(pausada.id) not in ids
    assert str(foreign_unit.id) not in ids


def _team_inexistente(client, db_session, owner, team_id, outsider):
    return str(uuid4()), owner


def _no_miembro(client, db_session, owner, team_id, outsider):
    return team_id, outsider


def _membresia_vencida(client, db_session, owner, team_id, outsider):
    me = _my_member_id(client, team_id, owner.id)
    member = db_session.get(TeamMember, me)
    member.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()
    return team_id, owner


@pytest.mark.parametrize(
    "preparar",
    [
        pytest.param(_team_inexistente, id="team-inexistente"),
        pytest.param(_no_miembro, id="no-miembro"),
        pytest.param(_membresia_vencida, id="membresia-vencida"),
    ],
)
def test_endpoint_shareable_units_404(
    db_session,
    authenticated_client,
    test_user_data,
    test_unit_data,
    org_member,
    mock_kafka_producer,
    preparar,
):
    team_id = _create_team(authenticated_client)
    objetivo, quien = preparar(
        authenticated_client, db_session, test_user_data, team_id, org_member
    )
    _act_as(quien)
    res = _shareable(authenticated_client, objetivo)
    assert res.status_code == status.HTTP_404_NOT_FOUND, res.text
    assert res.json()["detail"] == "Team no encontrado"
    assert str(test_unit_data.id) not in res.text


# --- T9: coherencia lista ↔ POST (NEXUS-S3-05e, criterio 4) ---


def _unidad_propia(db_session, org, user, foreign_unit):
    # Org donde el usuario es OWNER: aparece en la lista y el POST da 201.
    return _unit(db_session, org.id, "Propia", plate="OWN-1")


def _unidad_org_hermana_como_member(db_session, org, user, foreign_unit):
    # Misma marca, pero en una org donde el usuario solo es MEMBER.
    hermana = Organization(
        id=uuid4(), account_id=org.account_id, name="Org hermana", status="ACTIVE"
    )
    db_session.add(hermana)
    db_session.commit()
    db_session.add(
        OrganizationUser(
            organization_id=hermana.id,
            user_id=user.id,
            role=OrganizationRole.MEMBER.value,
        )
    )
    db_session.commit()
    db_session.expire_all()
    return _unit(db_session, hermana.id, "Hermana")


def _unidad_otra_marca(db_session, org, user, foreign_unit):
    # Cuenta (marca) distinta a la del team.
    return foreign_unit


@pytest.mark.parametrize(
    "preparar, listada, post_status, post_detail",
    [
        pytest.param(
            _unidad_propia, True, status.HTTP_201_CREATED, None, id="listada-201"
        ),
        pytest.param(
            _unidad_org_hermana_como_member,
            False,
            status.HTTP_403_FORBIDDEN,
            VEHICLE_SHARE_REQUIRES_ORG_OWNER,
            id="misma-marca-no-owner-403",
        ),
        pytest.param(
            _unidad_otra_marca,
            False,
            status.HTTP_404_NOT_FOUND,
            None,
            id="otra-marca-404",
        ),
    ],
)
def test_shareable_units_coincide_con_el_post(
    db_session,
    authenticated_client,
    test_user_data,
    test_organization_data,
    foreign_unit,
    mock_kafka_producer,
    preparar,
    listada,
    post_status,
    post_detail,
):
    """Lo que GET shareable-units ofrece es exactamente lo que el POST acepta."""
    unit = preparar(db_session, test_organization_data, test_user_data, foreign_unit)
    unit_id = str(unit.id)

    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)

    res = _shareable(authenticated_client, team_id)
    assert res.status_code == status.HTTP_200_OK, res.text
    ids = [u["unit_id"] for u in res.json()["data"]]
    assert (unit_id in ids) is listada
    if post_status == status.HTTP_404_NOT_FOUND:
        # Lo de otra marca no se filtra ni por el texto de la respuesta.
        assert unit_id not in res.text

    res = _share(
        authenticated_client, team_id, me, source_type="vehicle", unit_id=unit_id
    )
    assert res.status_code == post_status, res.text
    if post_detail is not None:
        assert res.json()["detail"] == post_detail
    if post_status == status.HTTP_404_NOT_FOUND:
        assert unit_id not in res.text

    # La regla: estar en la lista ⇔ el POST da 201.
    assert (unit_id in ids) is (res.status_code == status.HTTP_201_CREATED)
