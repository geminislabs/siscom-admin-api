"""Fuentes compartidas en teams y vigencia de membresías — NEXUS-S2-02."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from sqlalchemy import text

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.main import app
from app.models.account import Account
from app.models.organization import Organization
from app.models.organization_user import OrganizationRole, OrganizationUser
from app.models.team import Team, TeamInvite, TeamMember, TeamShare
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
    effective_expires_at,
    is_effective,
)
from app.utils.datetime import remaining_seconds, utcnow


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

    # Mientras estaba pausado, pierde la propiedad de la organización por una
    # escritura sin ORM (p. ej. otro servicio): el `before_flush` no la ve y el
    # share sigue `paused`, así que la defensa es la verificación al reactivar.
    db_session.execute(
        text(
            "UPDATE public.organization_users SET role = :rol"
            " WHERE user_id = :u AND organization_id = :o"
        ),
        {
            "rol": OrganizationRole.MEMBER.value,
            "u": test_user_data.id,
            "o": test_organization_data.id,
        },
    )
    db_session.commit()
    db_session.expire_all()

    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == VEHICLE_SHARE_REQUIRES_ORG_OWNER


def test_perder_el_owner_por_el_orm_revoca_el_share_pausado(
    authenticated_client,
    db_session,
    test_user_data,
    test_organization_data,
    test_unit_data,
    mock_kafka_producer,
):
    """NEXUS-S3-05b3: perder el derecho por el ORM marca `revoked` el share
    (también uno `paused`), y `revoked` es terminal: no se puede reactivar."""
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

    assert db_session.get(TeamShare, UUID(share_id)).status == "revoked"
    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == SHARE_REVOKED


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
    `GET /shares` (`active_member_filter()`) deja de exponerlo."""
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)
    _join(authenticated_client, team_id, org_member, test_user_data)
    res_share = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    share_id = res_share.json()["data"]["id"]
    member = db_session.get(TeamMember, me)
    member.expires_at = utcnow() - timedelta(minutes=1)
    db_session.commit()

    team = db_session.get(Team, team_id)
    share = db_session.get(TeamShare, share_id)
    assert share.status == "active"
    assert is_effective(team, member, share) is False
    assert remaining_seconds(effective_expires_at(team, member, share)) == 0

    _act_as(org_member)
    data = authenticated_client.get(f"/api/v1/teams/{team_id}/shares").json()["data"]
    assert data == []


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


# --- NEXUS-S3-05a: revocación y reescritura de shares en Valkey (T8) ---


@pytest.fixture
def valkey(monkeypatch):
    """Store real sobre un Valkey en memoria, enganchado al `after_commit`."""
    from app.services import session_revocation
    from app.services.scope_store import ScopeStore
    from tests.test_scope_store import INDEX_SECRET, FakeValkey

    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    fake = FakeValkey()
    store = ScopeStore(fake)
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: store)
    yield store, fake
    session_revocation.usar_store(previo)


class _StoreFalso:
    """Store falso que registra las llamadas de revocación y reescritura."""

    def __init__(self):
        self.revocadas = []
        self.reescritas = []

    def revoke_all_for_subject(self, subject_id, purpose=None, *, mark_revoked=None):
        self.revocadas.append((subject_id, purpose, mark_revoked))
        return []

    def rewrite_shared_windows(self, subject_id, *, devices, units, purpose=None):
        self.reescritas.append((subject_id, dict(devices), dict(units)))
        return len(devices) + len(units)


@pytest.fixture
def store_falso():
    from app.services import session_revocation

    spy = _StoreFalso()
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: spy)
    yield spy
    session_revocation.usar_store(previo)


def _sesion_viva(store, user_id):
    """Un data token de sesión vigente de `user_id`: devuelve su scope_ref."""
    from app.services.access_control import Grant, TimeWindow

    ref = uuid4()
    store.write_scope(
        ref,
        subject_id=user_id,
        devices={uuid4(): Grant(internal_id="1" * 15, windows=(TimeWindow(),))},
        units={uuid4(): Grant(internal_id=str(uuid4()), windows=(TimeWindow(),))},
        token_ttl_seconds=600,
    )
    return ref


def _sesion_compartida(db_session, store, viewer_id, account_id, extra_units=None):
    """Emite en `store` un alcance vivo con lo compartido hoy a `viewer_id`."""
    from app.services.access_control import shared_refs

    refs = shared_refs(db_session, viewer_id, account_id)
    assert refs.units, "el viewer debería recibir la unidad compartida"
    units = dict(refs.units)
    if extra_units:
        units.update(extra_units)
    ref = uuid4()
    store.write_scope(
        ref,
        subject_id=viewer_id,
        devices=refs.devices,
        units=units,
        token_ttl_seconds=600,
    )
    return ref, refs


def _vehiculo_compartido(client, owner, viewer, unit, expires_at=None):
    team_id = _create_team(client)
    me = _my_member_id(client, team_id, owner.id)
    body = {"source_type": "vehicle", "unit_id": str(unit.id)}
    if expires_at is not None:
        body["expires_at"] = expires_at
    res = _share(client, team_id, me, **body)
    assert res.status_code == status.HTTP_201_CREATED, res.text
    share_id = res.json()["data"]["id"]
    _join(client, team_id, viewer, owner)
    return f"/api/v1/teams/{team_id}/shares/{share_id}"


@pytest.mark.parametrize("nuevo", ["paused", "revoked"])
def test_pausar_o_revocar_marca_revoked_y_borra_hashes_del_viewer(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
    nuevo,
):
    from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client, test_user_data, org_member, test_unit_data
    )
    del_viewer = _sesion_viva(store, org_member.id)
    del_dueno = _sesion_viva(store, test_user_data.id)

    res = authenticated_client.patch(url, json={"status": nuevo})
    assert res.status_code == status.HTTP_200_OK, res.text

    assert fake.get(revoked_key(del_viewer)) == nuevo.encode()
    assert fake.ttl(revoked_key(del_viewer)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(del_viewer))
    # Quien comparte no pierde nada: sigue viendo lo suyo por derecho propio.
    assert fake.get(revoked_key(del_dueno)) is None
    assert all(k in fake.hashes for k in scope_keys(del_dueno))


def test_reactivar_no_marca_revoked(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
):
    from app.services.scope_store import revoked_key, scope_keys

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client, test_user_data, org_member, test_unit_data
    )
    assert authenticated_client.patch(url, json={"status": "paused"}).status_code == 200

    ref = _sesion_viva(store, org_member.id)
    res = authenticated_client.patch(url, json={"status": "active"})
    assert res.status_code == status.HTTP_200_OK, res.text

    assert fake.get(revoked_key(ref)) is None
    assert all(k in fake.hashes for k in scope_keys(ref))


def test_alargar_la_vigencia_no_revoca(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
    db_session,
):
    """Criterios 3 y 4: alargar `expires_at` reescribe la ventana en sitio,
    sin `:revoked` y sin tocar el TTL del alcance."""
    import json

    from app.services.scope_store import owner_key, revoked_key, scope_keys
    from app.utils.datetime import as_naive_utc

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(minutes=30),
    )
    ref, refs = _sesion_compartida(
        db_session, store, org_member.id, test_organization_data.account_id
    )
    _, unit_key = scope_keys(ref)
    (unit_ref,) = refs.units
    ttl_antes = fake.ttl(unit_key)
    pipelines_antes = len(fake.executed)

    nuevo = utcnow() + timedelta(hours=4)
    res = authenticated_client.patch(url, json={"expires_at": nuevo.isoformat()})
    assert res.status_code == status.HTTP_200_OK, res.text

    valor = json.loads(fake.hget(unit_key, str(unit_ref)))
    hasta = datetime.fromisoformat(valor["windows"][0]["to"])
    assert abs((as_naive_utc(hasta) - as_naive_utc(nuevo)).total_seconds()) < 1
    assert valor["access"] == "shared"
    assert fake.get(revoked_key(ref)) is None
    assert fake.ttl(unit_key) == ttl_antes
    assert len(fake.executed) == pipelines_antes
    assert owner_key(org_member.id) in fake.sets


def test_acortar_la_vigencia_si_revoca(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
    db_session,
):
    """Criterios 2, 3 y 4: acortar `expires_at` (incluso en ISO con zona)
    revoca al viewer con motivo `shortened` y TTL `revoked_marker_ttl()`."""
    from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(days=5),
    )
    del_viewer, _ = _sesion_compartida(
        db_session, store, org_member.id, test_organization_data.account_id
    )
    del_dueno = _sesion_viva(store, test_user_data.id)

    mas_corto = (
        (utcnow() + timedelta(hours=1))
        .replace(tzinfo=timezone.utc)
        .astimezone(timezone(timedelta(hours=2)))
    )
    res = authenticated_client.patch(url, json={"expires_at": mas_corto.isoformat()})
    assert res.status_code == status.HTTP_200_OK, res.text

    assert fake.get(revoked_key(del_viewer)) == b"shortened"
    assert fake.ttl(revoked_key(del_viewer)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(del_viewer))
    assert fake.get(revoked_key(del_dueno)) is None
    assert all(k in fake.hashes for k in scope_keys(del_dueno))


def test_poner_vigencia_desde_null_revoca(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
):
    """Criterio 3: pasar `expires_at` de NULL a una fecha acota la vigencia
    y revoca el alcance vivo del viewer con motivo `shortened`."""
    from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client, test_user_data, org_member, test_unit_data
    )
    del_viewer = _sesion_viva(store, org_member.id)
    del_dueno = _sesion_viva(store, test_user_data.id)

    res = authenticated_client.patch(url, json={"expires_at": _future(days=3)})
    assert res.status_code == status.HTTP_200_OK, res.text

    assert fake.get(revoked_key(del_viewer)) == b"shortened"
    assert fake.ttl(revoked_key(del_viewer)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(del_viewer))
    assert fake.get(revoked_key(del_dueno)) is None
    assert all(k in fake.hashes for k in scope_keys(del_dueno))


def test_quitar_la_vigencia_abre_la_ventana_del_viewer(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
    db_session,
):
    import json

    from app.services.scope_store import revoked_key, scope_keys

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(minutes=5),
    )
    ref, refs = _sesion_compartida(
        db_session, store, org_member.id, test_organization_data.account_id
    )
    _, unit_key = scope_keys(ref)
    (unit_ref,) = refs.units
    ttl_antes = fake.ttl(unit_key)

    res = authenticated_client.patch(url, json={"clear_expires_at": True})
    assert res.status_code == status.HTTP_200_OK, res.text

    valor = json.loads(fake.hget(unit_key, str(unit_ref)))
    assert valor["windows"][0]["to"] is None
    assert fake.get(revoked_key(ref)) is None
    assert fake.ttl(unit_key) == ttl_antes


def test_clear_expires_at_reescribe_sin_revocar(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    valkey,
    db_session,
):
    """Criterio 3: `clear_expires_at=true` reescribe solo los campos `shared`
    en sitio, sin tocar lo propio, sin renovar TTL y sin escribir `:revoked`."""
    import json

    from app.services.access_control import Grant, TimeWindow
    from app.services.scope_store import owner_key, revoked_key, scope_keys

    store, fake = valkey
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(hours=1),
    )
    propio = uuid4()
    ref, refs = _sesion_compartida(
        db_session,
        store,
        org_member.id,
        test_organization_data.account_id,
        extra_units={propio: Grant(internal_id=str(uuid4()), windows=(TimeWindow(),))},
    )
    _, unit_key = scope_keys(ref)
    (unit_ref,) = refs.units
    ttl_antes = fake.ttl(unit_key)
    propio_antes = fake.hashes[unit_key][str(propio)]
    pipelines_antes = len(fake.executed)

    res = authenticated_client.patch(url, json={"clear_expires_at": True})
    assert res.status_code == status.HTTP_200_OK, res.text

    valor = json.loads(fake.hget(unit_key, str(unit_ref)))
    assert valor["windows"][0]["to"] is None
    assert valor["access"] == "shared"
    assert fake.hashes[unit_key][str(propio)] == propio_antes
    assert fake.get(revoked_key(ref)) is None
    assert fake.ttl(unit_key) == ttl_antes
    assert len(fake.executed) == pipelines_antes
    assert owner_key(org_member.id) in fake.sets


@pytest.mark.parametrize(
    ("inicial", "payload_fn", "esperado"),
    [
        pytest.param(
            {"days": 5},
            lambda: {"expires_at": _future(hours=1)},
            "revoke",
            id="acortar-revoca",
        ),
        pytest.param(
            None,
            lambda: {"expires_at": _future(days=3)},
            "revoke",
            id="null-a-fecha-revoca",
        ),
        pytest.param(
            {"hours": 1},
            lambda: {"expires_at": _future(days=5)},
            "rewrite",
            id="alargar-reescribe",
        ),
        pytest.param(
            {"hours": 1},
            lambda: {"clear_expires_at": True},
            "rewrite",
            id="clear-expires-at-reescribe",
        ),
    ],
)
def test_cambios_de_vigencia_con_store_falso(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    store_falso,
    inicial,
    payload_fn,
    esperado,
):
    """Criterio 3 verificado contra un store falso: acortar o pasar de NULL a
    fecha revoca con `shortened`; alargar o `clear_expires_at` reescribe sin
    revocar."""
    from app.services.scope_store import ScopePurpose

    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(**inicial) if inicial is not None else None,
    )
    store_falso.revocadas.clear()
    store_falso.reescritas.clear()

    res = authenticated_client.patch(url, json=payload_fn())
    assert res.status_code == status.HTTP_200_OK, res.text

    if esperado == "revoke":
        assert store_falso.revocadas == [
            (org_member.id, ScopePurpose.SESSION, "shortened")
        ]
        assert store_falso.reescritas == []
    else:
        assert store_falso.revocadas == []
        assert len(store_falso.reescritas) == 1
        viewer_id, _, units = store_falso.reescritas[0]
        assert viewer_id == org_member.id
        assert test_unit_data.unit_ref in units


# --- NEXUS-S3-05a: no se revoca antes del commit (T9) ---


class _StoreEspia:
    """Envuelve `ScopeStore` real sobre `FakeValkey` y anota cada operación de
    revocación o reescritura en `cronologia` para comprobar en qué momento de
    la transacción se escribe en Valkey (inv-3f617d0b)."""

    def __init__(self, store):
        self._store = store
        self.llamadas = []
        self.cronologia = []

    def revoke_all_for_subject(self, subject_id, purpose=None, *, mark_revoked=None):
        self.llamadas.append(
            ("revoke_all_for_subject", subject_id, purpose, mark_revoked)
        )
        self.cronologia.append(("valkey:revoke", subject_id, mark_revoked))
        return self._store.revoke_all_for_subject(
            subject_id, purpose, mark_revoked=mark_revoked
        )

    def rewrite_shared_windows(self, subject_id, *, devices, units, purpose=None):
        self.llamadas.append(("rewrite_shared_windows", subject_id))
        self.cronologia.append(("valkey:rewrite", subject_id))
        return self._store.rewrite_shared_windows(
            subject_id, devices=devices, units=units, purpose=purpose
        )


@pytest.fixture
def store_espia(valkey):
    from app.services import session_revocation

    store, fake = valkey
    spy = _StoreEspia(store)
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: spy)
    yield spy, store, fake
    session_revocation.usar_store(previo)


@pytest.mark.parametrize(
    ("inicial", "payload_fn", "motivo"),
    [
        pytest.param(None, lambda: {"status": "paused"}, "paused", id="pausar"),
        pytest.param(None, lambda: {"status": "revoked"}, "revoked", id="revocar"),
        pytest.param(
            {"days": 5},
            lambda: {"expires_at": _future(hours=1)},
            "shortened",
            id="acortar",
        ),
        pytest.param(
            None,
            lambda: {"expires_at": _future(days=3)},
            "shortened",
            id="null-a-fecha",
        ),
    ],
)
def test_patch_pausar_o_acortar_no_escribe_en_valkey_hasta_el_commit(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    store_espia,
    db_session,
    inicial,
    payload_fn,
    motivo,
):
    """inv-3f617d0b: durante el PATCH, ni `before_flush`, ni `after_flush`, ni
    `before_commit` escriben en Valkey; la marca `:revoked` solo aparece tras
    el commit."""
    from sqlalchemy import event

    from app.services.scope_store import (
        ScopePurpose,
        revoked_key,
        revoked_marker_ttl,
        scope_keys,
    )
    from app.services.session_revocation import _SHARES_REVOCAR

    spy, store, fake = store_espia
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(**inicial) if inicial is not None else None,
    )
    del_viewer, _ = _sesion_compartida(
        db_session, store, org_member.id, test_organization_data.account_id
    )
    _, unit_key = scope_keys(del_viewer)
    assert unit_key in fake.hashes
    del_dueno = _sesion_viva(store, test_user_data.id)
    spy.llamadas.clear()
    spy.cronologia.clear()
    pipelines_antes = len(fake.executed)

    def _observar(etapa, *, exigir_anotado=False):
        def _listener(session, *_args):
            if exigir_anotado:
                assert session.info.get(_SHARES_REVOCAR)
            assert spy.llamadas == [], f"escribió en Valkey en {etapa}"
            assert len(fake.executed) == pipelines_antes
            assert fake.get(revoked_key(del_viewer)) is None
            assert unit_key in fake.hashes
            spy.cronologia.append(etapa)

        return _listener

    observadores = [
        ("before_commit", _observar("before_commit")),
        ("before_flush", _observar("before_flush")),
        ("after_flush", _observar("after_flush", exigir_anotado=True)),
        (
            "after_flush_postexec",
            _observar("after_flush_postexec", exigir_anotado=True),
        ),
    ]
    for nombre, fn in observadores:
        event.listen(db_session, nombre, fn)
    try:
        res = authenticated_client.patch(url, json=payload_fn())
    finally:
        for nombre, fn in observadores:
            event.remove(db_session, nombre, fn)

    assert res.status_code == status.HTTP_200_OK, res.text
    evento_valkey = ("valkey:revoke", org_member.id, motivo)
    assert spy.cronologia == [
        "before_commit",
        "before_flush",
        "after_flush",
        "after_flush_postexec",
        evento_valkey,
    ]
    assert spy.llamadas == [
        ("revoke_all_for_subject", org_member.id, ScopePurpose.SESSION, motivo)
    ]
    assert fake.get(revoked_key(del_viewer)) == motivo.encode()
    assert fake.ttl(revoked_key(del_viewer)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(del_viewer))
    assert fake.get(revoked_key(del_dueno)) is None


@pytest.mark.parametrize(
    "payload_fn",
    [
        pytest.param(lambda: {"status": "paused"}, id="pausar"),
        pytest.param(lambda: {"expires_at": _future(hours=1)}, id="acortar"),
    ],
)
@pytest.mark.parametrize(
    "momento",
    [
        pytest.param("before_commit", id="en-before-commit"),
        pytest.param("after_flush", id="en-after-flush"),
    ],
)
def test_fallo_antes_del_commit_en_patch_no_deja_marca_revoked(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    store_espia,
    db_session,
    payload_fn,
    momento,
):
    """inv-3f617d0b: si la transacción del PATCH falla antes de confirmar
    (ya sea en `before_commit` o tras el `UPDATE` en `after_flush`), se
    revierte sin tocar Valkey ni dejar `:revoked`."""
    from uuid import UUID

    from sqlalchemy import event

    from app.models.team import TeamShare
    from app.services.scope_store import revoked_key, scope_keys
    from app.services.session_revocation import _SHARES_REESCRIBIR, _SHARES_REVOCAR

    spy, store, fake = store_espia
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(days=5),
    )
    share_id = UUID(url.rsplit("/", 1)[-1])
    del_viewer, _ = _sesion_compartida(
        db_session, store, org_member.id, test_organization_data.account_id
    )
    _, unit_key = scope_keys(del_viewer)
    assert unit_key in fake.hashes
    spy.llamadas.clear()
    pipelines_antes = len(fake.executed)
    disparado = []

    def _romper(session, *_args):
        if momento == "after_flush":
            # `before_flush` ya anotó el share, pero el commit aún no ocurre.
            assert session.info.get(_SHARES_REVOCAR)
        assert spy.llamadas == []
        assert fake.get(revoked_key(del_viewer)) is None
        disparado.append(momento)
        raise RuntimeError("fallo simulado antes del commit")

    event.listen(db_session, momento, _romper)
    try:
        res = authenticated_client.patch(url, json=payload_fn())
    finally:
        event.remove(db_session, momento, _romper)

    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert disparado == [momento]
    assert spy.llamadas == []
    assert len(fake.executed) == pipelines_antes
    assert fake.get(revoked_key(del_viewer)) is None
    assert unit_key in fake.hashes
    # Al revertir la sesión tras el error, tampoco quedan anotaciones colgadas
    # y un commit posterior no revoca nada.
    db_session.rollback()
    assert _SHARES_REVOCAR not in db_session.info
    assert _SHARES_REESCRIBIR not in db_session.info

    db_session.commit()
    assert spy.llamadas == []
    assert fake.get(revoked_key(del_viewer)) is None

    share = db_session.get(TeamShare, share_id)
    assert share is not None
    assert share.status == "active"


@pytest.mark.parametrize("mutacion", ["pausar", "acortar"])
def test_rollback_tras_pausar_o_acortar_no_deja_marca_revoked(
    authenticated_client,
    test_user_data,
    test_organization_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    store_espia,
    db_session,
    mutacion,
):
    """inv-3f617d0b: mutar y hacer `flush()` anota el share pero no toca
    Valkey; un `rollback()` descarta lo anotado sin dejar `:revoked`."""
    from uuid import UUID

    from app.models.team import TeamShare
    from app.services.scope_store import revoked_key, scope_keys
    from app.services.session_revocation import _SHARES_REESCRIBIR, _SHARES_REVOCAR

    spy, store, fake = store_espia
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(days=5),
    )
    share_id = UUID(url.rsplit("/", 1)[-1])
    del_viewer, _ = _sesion_compartida(
        db_session, store, org_member.id, test_organization_data.account_id
    )
    _, unit_key = scope_keys(del_viewer)
    assert unit_key in fake.hashes
    spy.llamadas.clear()
    pipelines_antes = len(fake.executed)

    share = db_session.get(TeamShare, share_id)
    if mutacion == "pausar":
        share.status = "paused"
    else:
        share.expires_at = share.expires_at - timedelta(days=4)
    db_session.flush()

    assert db_session.info.get(_SHARES_REVOCAR)
    assert spy.llamadas == []
    assert len(fake.executed) == pipelines_antes
    assert fake.get(revoked_key(del_viewer)) is None
    assert unit_key in fake.hashes

    db_session.rollback()

    assert spy.llamadas == []
    assert len(fake.executed) == pipelines_antes
    assert fake.get(revoked_key(del_viewer)) is None
    assert unit_key in fake.hashes
    assert _SHARES_REVOCAR not in db_session.info
    assert _SHARES_REESCRIBIR not in db_session.info

    # Un commit posterior sin cambios no dispara ninguna revocación rezagada.
    db_session.commit()
    assert spy.llamadas == []
    assert fake.get(revoked_key(del_viewer)) is None


# --- NEXUS-S3-05a: carrera tras el commit y función única de revocación (T10) ---


def _scope_ref_de_token(public_pem: str, token: str):
    import json
    from uuid import UUID

    import pyseto
    from pyseto import Key

    verifier = Key.new(version=4, purpose="public", key=public_pem.encode("ascii"))
    payload = json.loads(pyseto.decode(keys=verifier, token=token).payload)
    return UUID(payload["scope_ref"])


def _asignar_dispositivo(db_session, unit):
    from app.models.device import Device
    from app.models.unit_device import UnitDevice

    imei = str(uuid4().int % 10**15).zfill(15)
    device = Device(device_id=imei, status="asignado")
    db_session.add(device)
    db_session.flush()
    db_session.add(
        UnitDevice(
            unit_id=unit.id,
            device_id=device.device_id,
            assigned_at=utcnow() - timedelta(days=30),
        )
    )
    db_session.commit()
    db_session.refresh(device)
    return device


@pytest.fixture
def emisor_data_token(monkeypatch, valkey):
    """Configura `DataTokenIssuer` y `ScopeStore` en memoria para
    `POST /api/v1/auth/data-token` y `issue_for_subject`."""
    from app.api.deps import get_data_token_issuer, get_scope_store
    from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64

    store, fake = valkey
    private_b64, public_pem = generate_ed25519_keypair_b64()
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64", private_b64
    )
    issuer = DataTokenIssuer()
    app.dependency_overrides[get_data_token_issuer] = lambda: issuer
    app.dependency_overrides[get_scope_store] = lambda: store
    yield issuer, public_pem, store, fake
    app.dependency_overrides.pop(get_data_token_issuer, None)
    app.dependency_overrides.pop(get_scope_store, None)


def _pedir_data_token(client, viewer, public_pem, restaurar):
    _act_as(viewer)
    try:
        res = client.post("/api/v1/auth/data-token")
    finally:
        _act_as(restaurar)
    assert res.status_code == status.HTTP_200_OK, res.text
    return _scope_ref_de_token(public_pem, res.json()["token"])


class _StoreCarrera:
    """Envuelve el `ScopeStore` real para inyectar una emisión concurrente en
    otra sesión justo después del commit del PATCH y antes de que
    `after_commit` escriba en Valkey."""

    def __init__(self, store, *, al_revocar=None, al_reescribir=None):
        self._store = store
        self._al_revocar = al_revocar
        self._al_reescribir = al_reescribir
        self.disparos_revocar = 0
        self.disparos_reescribir = 0

    def revoke_all_for_subject(self, subject_id, *args, **kwargs):
        self.disparos_revocar += 1
        if self.disparos_revocar == 1 and self._al_revocar is not None:
            self._al_revocar()
        return self._store.revoke_all_for_subject(subject_id, *args, **kwargs)

    def rewrite_shared_windows(self, subject_id, *args, **kwargs):
        self.disparos_reescribir += 1
        if self.disparos_reescribir == 1 and self._al_reescribir is not None:
            self._al_reescribir()
        return self._store.rewrite_shared_windows(subject_id, *args, **kwargs)


@pytest.mark.parametrize("nuevo", ["paused", "revoked"])
def test_carrera_pausar_o_revocar_token_tras_commit_no_incluye_share(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    emisor_data_token,
    db_session,
    nuevo,
):
    """Criterio 5 (carrera): al pausar o revocar un share, un token emitido en
    otra sesión después del commit del PATCH —incluso antes de que
    `after_commit` escriba en Valkey— ya no incluye la unidad ni el dispositivo
    compartidos; el `scope_ref` viejo queda con `:revoked` y el siguiente
    `POST /auth/data-token` llega limpio y sin el share."""
    import json

    from sqlalchemy.orm import Session as SqlSession

    from app.services import session_revocation
    from app.services.access_control import subject_for_user
    from app.services.data_token_issuance import issue_for_subject
    from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys

    issuer, public_pem, store, fake = emisor_data_token
    device = _asignar_dispositivo(db_session, test_unit_data)
    url = _vehiculo_compartido(
        authenticated_client, test_user_data, org_member, test_unit_data
    )
    unit_ref = str(test_unit_data.unit_ref)
    device_ref = str(device.device_ref)
    viewer_id = org_member.id
    viewer_subject = subject_for_user(org_member)

    ref_viejo = _pedir_data_token(
        authenticated_client, org_member, public_pem, restaurar=test_user_data
    )
    dev_viejo, unit_viejo = scope_keys(ref_viejo)
    assert json.loads(fake.hget(unit_viejo, unit_ref))["access"] == "shared"
    assert json.loads(fake.hget(dev_viejo, device_ref))["access"] == "shared"

    captura = {}

    def _emitir_en_otra_sesion_antes_de_revocar():
        # El commit ya ocurrió en Postgres, pero Valkey aún no tiene `:revoked`.
        assert fake.get(revoked_key(ref_viejo)) is None
        otra_sesion = SqlSession(bind=db_session.get_bind())
        try:
            emitido = issue_for_subject(
                otra_sesion,
                subject=viewer_subject,
                subject_id=viewer_id,
                issuer=issuer,
                store=store,
            )
        finally:
            otra_sesion.close()
        d_key, u_key = scope_keys(emitido.scope_ref)
        captura["scope_ref"] = emitido.scope_ref
        captura["units"] = dict(fake.hashes.get(u_key, {}))
        captura["devs"] = dict(fake.hashes.get(d_key, {}))

    carrera = _StoreCarrera(store, al_revocar=_emitir_en_otra_sesion_antes_de_revocar)
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: carrera)
    try:
        res = authenticated_client.patch(url, json={"status": nuevo})
    finally:
        session_revocation.usar_store(previo)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert carrera.disparos_revocar == 1

    # El alcance emitido en plena carrera (entre el commit y Valkey) ya no ve
    # la unidad ni el dispositivo compartidos.
    assert unit_ref not in captura["units"]
    assert device_ref not in captura["devs"]

    # El scope_ref viejo tiene la marca `:revoked` con el TTL exacto y sin hashes.
    assert fake.get(revoked_key(ref_viejo)) == nuevo.encode()
    assert fake.ttl(revoked_key(ref_viejo)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(ref_viejo))

    # Tras el commit + after_commit, `issue_for_subject` en otra sesión y
    # `POST /auth/data-token` devuelven un scope vigente sin el share.
    otra_sesion = SqlSession(bind=db_session.get_bind())
    try:
        ref_servicio = issue_for_subject(
            otra_sesion,
            subject=viewer_subject,
            subject_id=viewer_id,
            issuer=issuer,
            store=store,
        ).scope_ref
    finally:
        otra_sesion.close()
    d_srv, u_srv = scope_keys(ref_servicio)
    assert fake.get(revoked_key(ref_servicio)) is None
    assert unit_ref not in fake.hashes.get(u_srv, {})
    assert device_ref not in fake.hashes.get(d_srv, {})

    ref_http = _pedir_data_token(
        authenticated_client, org_member, public_pem, restaurar=test_user_data
    )
    d_http, u_http = scope_keys(ref_http)
    assert fake.get(revoked_key(ref_http)) is None
    assert unit_ref not in fake.hashes.get(u_http, {})
    assert device_ref not in fake.hashes.get(d_http, {})


def test_carrera_acortar_vigencia_revoca_y_nuevo_token_respeta_nuevo_limite(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    emisor_data_token,
    db_session,
):
    """Criterio 5 (carrera al acortar): acortar `expires_at` marca `:revoked`
    (`shortened`) sobre el `scope_ref` viejo; un token emitido en otra sesión
    tras el commit —antes de que `after_commit` revoque— ya trae la ventana
    acortada y, pasado ese nuevo límite, no incluye la unidad."""
    import json

    from sqlalchemy.orm import Session as SqlSession

    from app.services import session_revocation
    from app.services.access_control import subject_for_user
    from app.services.data_token_issuance import issue_for_subject
    from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys
    from app.utils.datetime import as_naive_utc

    issuer, public_pem, store, fake = emisor_data_token
    device = _asignar_dispositivo(db_session, test_unit_data)
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(days=5),
    )
    unit_ref = str(test_unit_data.unit_ref)
    device_ref = str(device.device_ref)
    viewer_id = org_member.id
    viewer_subject = subject_for_user(org_member)

    ref_viejo = _pedir_data_token(
        authenticated_client, org_member, public_pem, restaurar=test_user_data
    )
    _, unit_viejo = scope_keys(ref_viejo)
    assert unit_ref in fake.hashes[unit_viejo]

    mas_corto = utcnow().replace(microsecond=0) + timedelta(hours=1)
    despues_del_corte = (mas_corto + timedelta(seconds=1)).replace(tzinfo=timezone.utc)
    captura = {}

    def _emitir_en_otra_sesion_antes_de_revocar():
        assert fake.get(revoked_key(ref_viejo)) is None
        otra_sesion = SqlSession(bind=db_session.get_bind())
        try:
            vigente = issue_for_subject(
                otra_sesion,
                subject=viewer_subject,
                subject_id=viewer_id,
                issuer=issuer,
                store=store,
            )
            _, u_vig = scope_keys(vigente.scope_ref)
            captura["vigente_unit"] = fake.hget(u_vig, unit_ref)

            vencido = issue_for_subject(
                otra_sesion,
                subject=viewer_subject,
                subject_id=viewer_id,
                issuer=issuer,
                store=store,
                now=despues_del_corte,
            )
            d_ven, u_ven = scope_keys(vencido.scope_ref)
            captura["vencido_units"] = dict(fake.hashes.get(u_ven, {}))
            captura["vencido_devs"] = dict(fake.hashes.get(d_ven, {}))
        finally:
            otra_sesion.close()

    carrera = _StoreCarrera(store, al_revocar=_emitir_en_otra_sesion_antes_de_revocar)
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: carrera)
    try:
        res = authenticated_client.patch(
            url, json={"expires_at": mas_corto.isoformat()}
        )
    finally:
        session_revocation.usar_store(previo)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert carrera.disparos_revocar == 1

    # En plena carrera, el scope ya lleva el límite acortado y tras él desaparece.
    hasta_carrera = datetime.fromisoformat(
        json.loads(captura["vigente_unit"])["windows"][0]["to"]
    )
    assert abs((as_naive_utc(hasta_carrera) - mas_corto).total_seconds()) < 1
    assert unit_ref not in captura["vencido_units"]
    assert device_ref not in captura["vencido_devs"]

    # El scope_ref viejo tiene `:revoked` = `shortened` con TTL exacto.
    assert fake.get(revoked_key(ref_viejo)) == b"shortened"
    assert fake.ttl(revoked_key(ref_viejo)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(ref_viejo))

    # `POST /auth/data-token` devuelve un scope vivo con la ventana acortada.
    ref_http = _pedir_data_token(
        authenticated_client, org_member, public_pem, restaurar=test_user_data
    )
    d_http, u_http = scope_keys(ref_http)
    assert fake.get(revoked_key(ref_http)) is None
    for clave, campo in ((u_http, unit_ref), (d_http, device_ref)):
        hasta = datetime.fromisoformat(
            json.loads(fake.hget(clave, campo))["windows"][0]["to"]
        )
        assert abs((as_naive_utc(hasta) - mas_corto).total_seconds()) < 1


def test_carrera_alargar_vigencia_reescribe_y_nuevo_token_trae_ventana_nueva(
    authenticated_client,
    test_user_data,
    org_member,
    test_unit_data,
    mock_kafka_producer,
    emisor_data_token,
    db_session,
):
    """Criterio 5 (alargar): al alargar `expires_at`, el token emitido en otra
    sesión tras el commit y el de `POST /auth/data-token` ya traen la ventana
    nueva, mientras que el `scope_ref` viejo se reescribe en sitio sin
    `:revoked` ni cambio de TTL."""
    import json

    from sqlalchemy.orm import Session as SqlSession

    from app.services import session_revocation
    from app.services.access_control import subject_for_user
    from app.services.data_token_issuance import issue_for_subject
    from app.services.scope_store import revoked_key, scope_keys
    from app.utils.datetime import as_naive_utc

    issuer, public_pem, store, fake = emisor_data_token
    device = _asignar_dispositivo(db_session, test_unit_data)
    url = _vehiculo_compartido(
        authenticated_client,
        test_user_data,
        org_member,
        test_unit_data,
        expires_at=_future(minutes=30),
    )
    unit_ref = str(test_unit_data.unit_ref)
    device_ref = str(device.device_ref)
    viewer_id = org_member.id
    viewer_subject = subject_for_user(org_member)

    ref_viejo = _pedir_data_token(
        authenticated_client, org_member, public_pem, restaurar=test_user_data
    )
    dev_viejo, unit_viejo = scope_keys(ref_viejo)
    ttl_antes = fake.ttl(unit_viejo)

    mas_largo = utcnow().replace(microsecond=0) + timedelta(hours=4)
    captura = {}

    def _emitir_en_otra_sesion_antes_de_reescribir():
        otra_sesion = SqlSession(bind=db_session.get_bind())
        try:
            emitido = issue_for_subject(
                otra_sesion,
                subject=viewer_subject,
                subject_id=viewer_id,
                issuer=issuer,
                store=store,
            )
        finally:
            otra_sesion.close()
        d_key, u_key = scope_keys(emitido.scope_ref)
        captura["unit"] = fake.hget(u_key, unit_ref)
        captura["dev"] = fake.hget(d_key, device_ref)

    carrera = _StoreCarrera(
        store, al_reescribir=_emitir_en_otra_sesion_antes_de_reescribir
    )
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: carrera)
    try:
        res = authenticated_client.patch(
            url, json={"expires_at": mas_largo.isoformat()}
        )
    finally:
        session_revocation.usar_store(previo)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert carrera.disparos_reescribir == 1
    assert carrera.disparos_revocar == 0

    for raw in (captura["unit"], captura["dev"]):
        hasta = datetime.fromisoformat(json.loads(raw)["windows"][0]["to"])
        assert abs((as_naive_utc(hasta) - mas_largo).total_seconds()) < 1

    # El scope_ref viejo se reescribió en sitio, sin `:revoked` y con mismo TTL.
    assert fake.get(revoked_key(ref_viejo)) is None
    assert fake.ttl(unit_viejo) == ttl_antes
    for clave, campo in ((unit_viejo, unit_ref), (dev_viejo, device_ref)):
        hasta = datetime.fromisoformat(
            json.loads(fake.hget(clave, campo))["windows"][0]["to"]
        )
        assert abs((as_naive_utc(hasta) - mas_largo).total_seconds()) < 1

    # `POST /auth/data-token` devuelve un scope nuevo con la ventana alargada.
    ref_http = _pedir_data_token(
        authenticated_client, org_member, public_pem, restaurar=test_user_data
    )
    d_http, u_http = scope_keys(ref_http)
    assert fake.get(revoked_key(ref_http)) is None
    for clave, campo in ((u_http, unit_ref), (d_http, device_ref)):
        hasta = datetime.fromisoformat(
            json.loads(fake.hget(clave, campo))["windows"][0]["to"]
        )
        assert abs((as_naive_utc(hasta) - mas_largo).total_seconds()) < 1


def test_revoke_shares_for_solo_se_referencia_en_session_revocation():
    """Criterio 1: `revoke_shares_for` solo existe y se referencia dentro de
    `app/services/session_revocation.py` (análisis de texto y AST sobre todo
    `app/`), y su único camino de ejecución nace del listener `after_commit`."""
    import ast
    import re
    from pathlib import Path

    raiz = Path(__file__).resolve().parent.parent / "app"
    patron = re.compile(r"\brevoke_shares_for\b")
    archivos_con_texto = []
    referencias_ast = []

    for archivo in sorted(raiz.rglob("*.py")):
        rel = archivo.relative_to(raiz).as_posix()
        codigo = archivo.read_text(encoding="utf-8")
        if patron.search(codigo):
            archivos_con_texto.append(rel)

        arbol = ast.parse(codigo)
        for nodo in ast.walk(arbol):
            if (
                isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef))
                and nodo.name == "revoke_shares_for"
            ):
                referencias_ast.append((rel, "def"))
            elif isinstance(nodo, ast.Name) and nodo.id == "revoke_shares_for":
                referencias_ast.append((rel, "name"))
            elif isinstance(nodo, ast.Attribute) and nodo.attr == "revoke_shares_for":
                referencias_ast.append((rel, "attr"))
            elif isinstance(nodo, ast.alias) and (
                nodo.name == "revoke_shares_for" or nodo.asname == "revoke_shares_for"
            ):
                referencias_ast.append((rel, "import"))

    assert archivos_con_texto == ["services/session_revocation.py"]
    assert referencias_ast == [
        ("services/session_revocation.py", "def"),
        ("services/session_revocation.py", "name"),
    ]

    # Dentro de `session_revocation.py`, la única referencia a `revoke_shares_for`
    # está en `_revocar_shares_anotados`, a la que solo llama `_revocar_lo_anotado`,
    # registrada únicamente en `after_commit`.
    arbol = ast.parse(
        (raiz / "services" / "session_revocation.py").read_text(encoding="utf-8")
    )
    funciones = {
        nodo.name: nodo
        for nodo in arbol.body
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    def _funciones_que_referencian(nombre: str) -> list[str]:
        return [
            fn_name
            for fn_name, fn in funciones.items()
            if any(isinstance(n, ast.Name) and n.id == nombre for n in ast.walk(fn))
        ]

    assert _funciones_que_referencian("revoke_shares_for") == [
        "_revocar_shares_anotados"
    ]
    assert _funciones_que_referencian("_revocar_shares_anotados") == [
        "_revocar_lo_anotado"
    ]
    assert _funciones_que_referencian("_revocar_lo_anotado") == ["registrar"]

    eventos_registrados = [
        (nodo.elts[0].value, nodo.elts[1].id)
        for nodo in ast.walk(funciones["registrar"])
        if isinstance(nodo, ast.Tuple)
        and len(nodo.elts) == 2
        and isinstance(nodo.elts[0], ast.Constant)
        and isinstance(nodo.elts[1], ast.Name)
    ]
    assert [ev for ev, fn in eventos_registrados if fn == "_revocar_lo_anotado"] == [
        "after_commit"
    ]

    # NEXUS-S3-05f: la única escritura en Valkey de una revocación de share
    # (`revoke_all_for_subject` con `mark_revoked`) es `_aplicar_fila`, que
    # solo llama `vaciar_pendientes`; `revoke_shares_for` ya no toca el store.
    escrituras = []
    for archivo in sorted(raiz.rglob("*.py")):
        arbol_archivo = ast.parse(archivo.read_text(encoding="utf-8"))
        for fn in ast.walk(arbol_archivo):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for nodo in ast.walk(fn):
                if (
                    isinstance(nodo, ast.Call)
                    and getattr(nodo.func, "attr", None) == "revoke_all_for_subject"
                    and any(k.arg == "mark_revoked" for k in nodo.keywords)
                ):
                    escrituras.append((archivo.relative_to(raiz).as_posix(), fn.name))
    assert escrituras == [("services/revocation_outbox.py", "_aplicar_fila")]
