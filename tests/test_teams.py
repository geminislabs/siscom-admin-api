"""Tests para Teams, Members y Visibility Rules."""

from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import status

from app.api.deps import get_team_rules_kafka_producer
from app.main import app
from app.models.team import TeamVisibilityRule
from app.utils.datetime import utcnow


@pytest.fixture
def mock_kafka_producer():
    """Fixture que mockea el producer de Kafka."""
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True

    def override():
        return mock_producer

    app.dependency_overrides[get_team_rules_kafka_producer] = override
    yield mock_producer
    app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def test_create_team(authenticated_client, test_organization_data, mock_kafka_producer):
    """Test crear un team crea el team y un miembro OWNER."""
    payload = {
        "name": "Mi Familia",
        "type": "FAMILY",
        "timezone": "America/Mexico_City",
    }
    response = authenticated_client.post("/api/v1/teams", json=payload)
    assert response.status_code == status.HTTP_201_CREATED

    data = response.json()["data"]
    assert data["name"] == "Mi Familia"
    assert data["type"] == "FAMILY"
    assert data["status"] == "ACTIVE"
    assert data["timezone"] == "America/Mexico_City"
    assert data["id"] is not None

    mock_kafka_producer.publish_team_event.assert_called()
    call_args = mock_kafka_producer.publish_team_event.call_args
    assert call_args[0][0]["event_type"] == "TEAM_CREATED"


def test_create_team_with_expires_at(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test crear un team con fecha de expiración."""
    future = (utcnow() + timedelta(days=30)).isoformat()
    payload = {
        "name": "Viaje Cancún",
        "type": "TRAVEL",
        "expires_at": future,
    }
    response = authenticated_client.post("/api/v1/teams", json=payload)
    assert response.status_code == status.HTTP_201_CREATED

    data = response.json()["data"]
    assert data["type"] == "TRAVEL"
    assert data["expires_at"] is not None


def test_create_team_validates_name(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test que name no puede estar vacío."""
    payload = {"name": "", "type": "FAMILY"}
    response = authenticated_client.post("/api/v1/teams", json=payload)
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_create_team_generates_default_visibility_rules(
    authenticated_client, test_organization_data, db_session, mock_kafka_producer
):
    """Test que crear un team FAMILY genera reglas de visibilidad default."""
    payload = {"name": "Familia Test", "type": "FAMILY"}
    response = authenticated_client.post("/api/v1/teams", json=payload)
    assert response.status_code == status.HTTP_201_CREATED

    team_id = response.json()["data"]["id"]

    rules = (
        db_session.query(TeamVisibilityRule)
        .filter(TeamVisibilityRule.team_id == team_id)
        .all()
    )
    assert len(rules) >= 2


def test_list_teams_empty(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test listar teams cuando no hay ninguno."""
    response = authenticated_client.get("/api/v1/teams")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()
    assert data["data"] == []
    assert data["meta"]["total"] == 0


def test_list_teams_returns_user_teams(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test listar teams retorna los teams del usuario."""
    authenticated_client.post(
        "/api/v1/teams", json={"name": "Team 1", "type": "FAMILY"}
    )
    authenticated_client.post(
        "/api/v1/teams", json={"name": "Team 2", "type": "WORKFORCE"}
    )

    response = authenticated_client.get("/api/v1/teams")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()
    assert data["meta"]["total"] == 2
    assert len(data["data"]) == 2

    names = {t["name"] for t in data["data"]}
    assert "Team 1" in names
    assert "Team 2" in names


def test_list_teams_filter_by_status(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test filtrar teams por status."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Active Team", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")

    response = authenticated_client.get("/api/v1/teams?status=SUSPENDED")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()
    assert data["meta"]["total"] == 1
    assert data["data"][0]["status"] == "SUSPENDED"


def test_list_teams_filter_by_type(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test filtrar teams por tipo."""
    authenticated_client.post(
        "/api/v1/teams", json={"name": "Familia", "type": "FAMILY"}
    )
    authenticated_client.post(
        "/api/v1/teams", json={"name": "Trabajo", "type": "WORKFORCE"}
    )

    response = authenticated_client.get("/api/v1/teams?type=WORKFORCE")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()
    assert data["meta"]["total"] == 1
    assert data["data"][0]["type"] == "WORKFORCE"


def test_get_team(authenticated_client, test_organization_data, mock_kafka_producer):
    """Test obtener detalle de un team."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Mi Team", "type": "FRIENDS"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.get(f"/api/v1/teams/{team_id}")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert data["id"] == team_id
    assert data["name"] == "Mi Team"


def test_get_team_not_found(authenticated_client, mock_kafka_producer):
    """Test obtener team que no existe retorna 404."""
    fake_id = str(uuid4())
    response = authenticated_client.get(f"/api/v1/teams/{fake_id}")
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_update_team(authenticated_client, test_organization_data, mock_kafka_producer):
    """Test actualizar un team."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Original", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.patch(
        f"/api/v1/teams/{team_id}",
        json={"name": "Actualizado", "timezone": "America/Bogota"},
    )
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert data["name"] == "Actualizado"
    assert data["timezone"] == "America/Bogota"

    mock_kafka_producer.publish_team_event.assert_called()


def test_suspend_team(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test suspender un team."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "A Suspender", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert data["status"] == "SUSPENDED"


def test_suspend_team_already_suspended(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test suspender un team ya suspendido falla."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")
    response = authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_activate_team(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test reactivar un team suspendido."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    authenticated_client.post(f"/api/v1/teams/{team_id}/suspend")
    response = authenticated_client.post(f"/api/v1/teams/{team_id}/activate")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert data["status"] == "ACTIVE"


def test_delete_team(authenticated_client, test_organization_data, mock_kafka_producer):
    """Test eliminar un team (soft delete)."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "A Eliminar", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.delete(f"/api/v1/teams/{team_id}")
    assert response.status_code == status.HTTP_204_NO_CONTENT

    response = authenticated_client.get("/api/v1/teams")
    data = response.json()
    assert data["meta"]["total"] == 0

    response = authenticated_client.get("/api/v1/teams?include_deleted=true")
    data = response.json()
    assert data["meta"]["total"] == 1
    assert data["data"][0]["status"] == "DELETED"


def test_list_members(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test listar miembros de un team."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert len(data) == 1
    assert data[0]["role"] == "OWNER"


def _join_via_invite(client, team_id: str, user, owner) -> str:
    """Une a `user` al team por el único camino que existe: una invitación
    creada por `owner` y aceptada por `user`. Devuelve el member_id."""
    from app.api.deps import get_current_user_full

    future = (utcnow() + timedelta(days=7)).isoformat()
    invite = client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": "MEMBER",
            "expires_at": future,
            "max_uses": 1,
        },
    ).json()["data"]

    app.dependency_overrides[get_current_user_full] = lambda: user
    try:
        res = client.post(f"/api/v1/invites/{invite['token']}/accept")
        assert res.status_code == status.HTTP_201_CREATED
    finally:
        app.dependency_overrides[get_current_user_full] = lambda: owner
    return res.json()["data"]["member_id"]


def test_alta_directa_de_miembro_ya_no_existe(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    """POST /teams/{id}/members se eliminó: solo se entra por invitación."""
    from app.models.team import TeamMember
    from app.models.user import User

    new_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="direct-add-sub",
        email="directadd@test.com",
        full_name="Direct Add",
    )
    db_session.add(new_user)
    db_session.commit()

    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.post(
        f"/api/v1/teams/{team_id}/members",
        json={"user_id": str(new_user.id), "role": "MEMBER"},
    )
    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    assert (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == new_user.id)
        .first()
        is None
    )


def test_alta_directa_no_esta_en_openapi(client):
    paths = client.get("/openapi.json").json()["paths"]
    members = paths.get("/api/v1/teams/{team_id}/members", {})
    assert "post" not in members
    assert "get" in members


def test_update_member_role(
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    """Test actualizar rol de un miembro."""
    from app.models.user import User

    new_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="role-user-sub",
        email="role@test.com",
        full_name="Role User",
    )
    db_session.add(new_user)
    db_session.commit()

    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    member_id = _join_via_invite(
        authenticated_client, team_id, new_user, test_user_data
    )

    response = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{member_id}",
        json={"role": "ADMIN"},
    )
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert data["role"] == "ADMIN"


def test_cannot_demote_last_owner(
    authenticated_client, test_organization_data, db_session, mock_kafka_producer
):
    """Test que no se puede degradar al último OWNER."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    members_res = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    owner_member_id = members_res.json()["data"][0]["id"]

    response = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{owner_member_id}",
        json={"role": "ADMIN"},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "último OWNER" in response.json()["detail"]


@pytest.mark.parametrize(
    "caso",
    ["role", "extend_expires_at", "clear_expires_at", "metadata"],
)
def test_patch_expired_member_terminates_and_returns_409(
    caso,
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
    revocaciones,
):
    """PATCH sobre una membresía vencida la termina con `membership_expired`,
    revoca sus shares, hace commit y responde 409 `MEMBERSHIP_EXPIRED_REINVITE`.
    Un segundo PATCH sobre esa misma membresía responde 404."""
    from uuid import UUID

    from app.models.team import MembershipEndReason, TeamMember, TeamShare
    from app.models.user import User
    from app.schemas.team import ShareStatus
    from app.services.team_service import MEMBERSHIP_EXPIRED_REINVITE
    from app.utils.datetime import as_naive_utc

    target_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub=f"expired-patch-{caso}-sub",
        email=f"expired-patch-{caso}@test.com",
        full_name="Expired Patch User",
    )
    db_session.add(target_user)
    db_session.commit()

    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test Expired Patch", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]
    member_id = _join_via_invite(
        authenticated_client, team_id, target_user, test_user_data
    )

    # Share activo del miembro y vencimiento en el pasado (sin terminar).
    now = utcnow()
    share = TeamShare(
        team_id=UUID(team_id),
        member_id=UUID(member_id),
        source_type="none",
        status=ShareStatus.ACTIVE.value,
        created_at=now,
        updated_at=now,
    )
    db_session.add(share)
    member = db_session.get(TeamMember, UUID(member_id))
    assert member is not None
    expired_at = now - timedelta(minutes=5)
    member.expires_at = expired_at
    db_session.commit()

    payloads = {
        "role": {"role": "ADMIN"},
        "extend_expires_at": {"expires_at": (now + timedelta(days=30)).isoformat()},
        "clear_expires_at": {"clear_expires_at": True},
        "metadata": {"metadata": {"intento": "revivir"}},
    }

    mock_kafka_producer.reset_mock()
    revocaciones.clear()

    response = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{member_id}",
        json=payloads[caso],
    )
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["detail"] == MEMBERSHIP_EXPIRED_REINVITE
    mock_kafka_producer.publish_team_event.assert_not_called()
    assert target_user.id in revocaciones

    # El cambio se confirmó en base antes del 409, no mutó rol/vigencia/metadata
    # y revocó los shares vivos del miembro.
    db_session.expire_all()
    ended_member = db_session.get(TeamMember, UUID(member_id))
    assert ended_member is not None
    assert ended_member.ended_at is not None
    assert ended_member.ended_at.tzinfo is None
    assert ended_member.ended_reason == MembershipEndReason.MEMBERSHIP_EXPIRED.value
    assert ended_member.role == "MEMBER"
    assert ended_member.member_metadata == {}
    assert ended_member.expires_at is not None
    assert as_naive_utc(ended_member.expires_at) == expired_at

    revoked_share = db_session.get(TeamShare, share.id)
    assert revoked_share is not None
    assert revoked_share.status == ShareStatus.REVOKED.value

    # Ya terminada, un segundo PATCH responde 404 (not_ended_filter).
    second_response = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{member_id}",
        json={"role": "ADMIN"},
    )
    assert second_response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize(
    "reason",
    [
        "removed",
        "left",
        "membership_expired",
        "team_purged",
        "user_removed",
    ],
)
def test_patch_ended_member_returns_404(
    reason,
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    """PATCH sobre una membresía ya terminada responde 404 sin tocar la fila."""
    from uuid import UUID

    from app.models.team import TeamMember
    from app.models.user import User

    target_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub=f"ended-patch-{reason}-sub",
        email=f"ended-patch-{reason}@test.com",
        full_name="Ended Patch User",
    )
    db_session.add(target_user)
    db_session.commit()

    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test Ended Patch", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]
    member_id = _join_via_invite(
        authenticated_client, team_id, target_user, test_user_data
    )

    ended_at = utcnow() - timedelta(minutes=3)
    member = db_session.get(TeamMember, UUID(member_id))
    assert member is not None
    member.ended_at = ended_at
    member.ended_reason = reason
    db_session.commit()

    mock_kafka_producer.reset_mock()

    response = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{member_id}",
        json={"role": "ADMIN"},
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    mock_kafka_producer.publish_team_event.assert_not_called()

    db_session.expire_all()
    unchanged = db_session.get(TeamMember, UUID(member_id))
    assert unchanged is not None
    assert unchanged.role == "MEMBER"
    assert unchanged.ended_at == ended_at
    assert unchanged.ended_reason == reason


def test_patch_expired_member_allows_reinvite_preserving_history(
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    """Tras el 409 MEMBERSHIP_EXPIRED_REINVITE en PATCH, se puede reinvitar al
    usuario con una fila nueva conservando la anterior como historial ARCO."""
    from uuid import UUID

    from app.models.team import MembershipEndReason, TeamMember
    from app.models.user import User
    from app.services.team_service import MEMBERSHIP_EXPIRED_REINVITE

    target_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="expired-reinvite-after-patch-sub",
        email="expired-reinvite-after-patch@test.com",
        full_name="Reinvite After Patch",
    )
    db_session.add(target_user)
    db_session.commit()

    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test Reinvite", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]
    old_member_id = _join_via_invite(
        authenticated_client, team_id, target_user, test_user_data
    )

    old_member = db_session.get(TeamMember, UUID(old_member_id))
    assert old_member is not None
    old_member.expires_at = utcnow() - timedelta(minutes=2)
    db_session.commit()

    patch_res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/members/{old_member_id}",
        json={"clear_expires_at": True},
    )
    assert patch_res.status_code == status.HTTP_409_CONFLICT
    assert patch_res.json()["detail"] == MEMBERSHIP_EXPIRED_REINVITE

    new_member_id = _join_via_invite(
        authenticated_client, team_id, target_user, test_user_data
    )
    assert new_member_id != old_member_id

    db_session.expire_all()
    old_row = db_session.get(TeamMember, UUID(old_member_id))
    new_row = db_session.get(TeamMember, UUID(new_member_id))
    assert old_row is not None
    assert old_row.ended_at is not None
    assert old_row.ended_reason == MembershipEndReason.MEMBERSHIP_EXPIRED.value
    assert new_row is not None
    assert new_row.ended_at is None

    members_res = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    assert members_res.status_code == status.HTTP_200_OK
    active_ids = {m["id"] for m in members_res.json()["data"]}
    assert new_member_id in active_ids
    assert old_member_id not in active_ids


def test_remove_member(
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    """Test remover un miembro de un team."""
    from app.models.user import User

    new_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="remove-user-sub",
        email="remove@test.com",
        full_name="Remove User",
    )
    db_session.add(new_user)
    db_session.commit()

    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    member_id = _join_via_invite(
        authenticated_client, team_id, new_user, test_user_data
    )

    response = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/members/{member_id}"
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT

    members_res = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    assert len(members_res.json()["data"]) == 1

    # La membresía se termina, no se borra (NEXUS-S3-05b1, inv-aa3bb2c7).
    from uuid import UUID

    from app.models.team import MembershipEndReason, TeamMember

    db_session.expire_all()
    ended_member = db_session.get(TeamMember, UUID(member_id))
    assert ended_member is not None
    assert ended_member.ended_at is not None
    assert ended_member.ended_at.tzinfo is None
    assert ended_member.ended_reason == MembershipEndReason.REMOVED.value


def test_cannot_remove_last_owner(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test que no se puede remover al último OWNER."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    members_res = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    owner_member_id = members_res.json()["data"][0]["id"]

    response = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/members/{owner_member_id}"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "último OWNER" in response.json()["detail"]


def test_get_my_permissions(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test obtener permisos del usuario en un team."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.get(f"/api/v1/teams/{team_id}/me")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert data["role"] == "OWNER"
    assert data["permissions"]["can_manage_team"] is True
    assert data["permissions"]["can_delete_team"] is True


def test_list_visibility_rules(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test listar reglas de visibilidad de un team."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    response = authenticated_client.get(f"/api/v1/teams/{team_id}/visibility-rules")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    assert len(data) >= 2


def test_create_visibility_rule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test crear una regla de visibilidad."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    payload = {
        "subject_role": "GUEST",
        "viewer_role": "ADMIN",
        "access_mode": "ON_DEMAND",
    }
    response = authenticated_client.post(
        f"/api/v1/teams/{team_id}/visibility-rules", json=payload
    )
    assert response.status_code == status.HTTP_201_CREATED

    data = response.json()["data"]
    assert data["subject_role"] == "GUEST"
    assert data["viewer_role"] == "ADMIN"
    assert data["access_mode"] == "ON_DEMAND"


def test_create_visibility_rule_scheduled_requires_schedule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test que SCHEDULED requiere schedule."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "WORKFORCE"}
    )
    team_id = res.json()["data"]["id"]

    payload = {
        "subject_role": "EMPLOYEE",
        "viewer_role": "ADMIN",
        "access_mode": "SCHEDULED",
    }
    response = authenticated_client.post(
        f"/api/v1/teams/{team_id}/visibility-rules", json=payload
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_create_visibility_rule_with_schedule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test crear regla SCHEDULED con schedule."""
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Test", "type": "WORKFORCE"}
    )
    team_id = res.json()["data"]["id"]

    payload = {
        "subject_role": "EMPLOYEE",
        "viewer_role": "ADMIN",
        "access_mode": "SCHEDULED",
        "schedule": {
            "timezone": "America/Mexico_City",
            "windows": [
                {
                    "days": ["MON", "TUE", "WED", "THU", "FRI"],
                    "start": "08:00",
                    "end": "18:00",
                }
            ],
        },
    }
    response = authenticated_client.post(
        f"/api/v1/teams/{team_id}/visibility-rules", json=payload
    )
    assert response.status_code == status.HTTP_201_CREATED

    data = response.json()["data"]
    assert data["access_mode"] == "SCHEDULED"
    assert data["schedule"]["timezone"] == "America/Mexico_City"


def test_team_pagination(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    """Test paginación de teams."""
    for i in range(5):
        authenticated_client.post(
            "/api/v1/teams", json={"name": f"Team {i}", "type": "FAMILY"}
        )

    response = authenticated_client.get("/api/v1/teams?page=1&page_size=2")
    assert response.status_code == status.HTTP_200_OK

    data = response.json()
    assert len(data["data"]) == 2
    assert data["meta"]["total"] == 5
    assert data["meta"]["page"] == 1
    assert data["meta"]["page_size"] == 2

    response = authenticated_client.get("/api/v1/teams?page=2&page_size=2")
    data = response.json()
    assert len(data["data"]) == 2
    assert data["meta"]["page"] == 2
