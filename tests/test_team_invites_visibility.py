"""Tests para Visibility Rules (completo) e Invites."""

from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import status
from pydantic import ValidationError

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.core.config import Settings, settings
from app.main import app
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import (
    MembershipEndReason,
    TeamInvite,
    TeamMember,
    TeamShare,
    TeamVisibilityRule,
)
from app.models.user import User
from app.services import session_revocation
from app.services.team_invite_service import ALREADY_MEMBER, MEMBERSHIP_CONFLICT
from app.services.team_service import TeamService
from app.utils.datetime import as_naive_utc, utcnow


@pytest.fixture
def mock_kafka_producer():
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True

    def override():
        return mock_producer

    app.dependency_overrides[get_team_rules_kafka_producer] = override
    yield mock_producer
    app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def _override_current_user(user):
    def _override():
        return user

    app.dependency_overrides[get_current_user_full] = _override


def _create_team(client) -> str:
    res = client.post("/api/v1/teams", json={"name": "Test Team", "type": "FAMILY"})
    assert res.status_code == status.HTTP_201_CREATED
    return res.json()["data"]["id"]


def _create_visibility_rule(client, team_id: str) -> str:
    res = client.post(
        f"/api/v1/teams/{team_id}/visibility-rules",
        json={
            "subject_role": "GUEST",
            "viewer_role": "ADMIN",
            "access_mode": "ON_DEMAND",
        },
    )
    assert res.status_code == status.HTTP_201_CREATED
    return res.json()["data"]["id"]


def _create_invite(client, team_id: str) -> dict:
    future = (utcnow() + timedelta(days=7)).isoformat()
    res = client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": "MEMBER",
            "expires_at": future,
            "max_uses": 1,
        },
    )
    assert res.status_code == status.HTTP_201_CREATED
    return res.json()["data"]


# --- Visibility Rules ---


def test_update_visibility_rule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    rule_id = _create_visibility_rule(authenticated_client, team_id)

    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/visibility-rules/{rule_id}",
        json={"access_mode": "ALWAYS", "schedule": None},
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["access_mode"] == "ALWAYS"


def test_update_visibility_rule_scheduled_requires_schedule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    rule_id = _create_visibility_rule(authenticated_client, team_id)

    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}/visibility-rules/{rule_id}",
        json={"access_mode": "SCHEDULED"},
    )
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_activate_visibility_rule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    rule_id = _create_visibility_rule(authenticated_client, team_id)

    authenticated_client.patch(
        f"/api/v1/teams/{team_id}/visibility-rules/{rule_id}",
        json={"is_active": False},
    )

    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/visibility-rules/{rule_id}/activate"
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["is_active"] is True


def test_deactivate_visibility_rule(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    rule_id = _create_visibility_rule(authenticated_client, team_id)

    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/visibility-rules/{rule_id}/deactivate"
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["is_active"] is False


def test_delete_visibility_rule(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    rule_id = _create_visibility_rule(authenticated_client, team_id)

    res = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/visibility-rules/{rule_id}"
    )
    assert res.status_code == status.HTTP_204_NO_CONTENT

    count = (
        db_session.query(TeamVisibilityRule)
        .filter(TeamVisibilityRule.id == rule_id)
        .count()
    )
    assert count == 0


# --- Invites ---


def test_create_invite_returns_token(
    authenticated_client, test_organization_data, mock_kafka_producer, monkeypatch
):
    monkeypatch.setattr(settings, "INVITE_BASE_URL", "https://nexus.geminislabs.com")
    team_id = _create_team(authenticated_client)
    data = _create_invite(authenticated_client, team_id)

    assert data["token"]
    assert data["invite_url"] == f"{settings.INVITE_BASE_URL}/invite/{data['token']}"
    assert data["used_count"] == 0
    assert data["is_active"] is True


def test_create_invite_strips_trailing_slash_from_invite_base_url(
    authenticated_client, test_organization_data, mock_kafka_producer, monkeypatch
):
    monkeypatch.setattr(
        settings, "INVITE_BASE_URL", "https://staging.nexus.geminislabs.com/"
    )
    team_id = _create_team(authenticated_client)
    data = _create_invite(authenticated_client, team_id)

    assert "//invite" not in data["invite_url"].split("://", 1)[1]
    assert (
        data["invite_url"]
        == f"https://staging.nexus.geminislabs.com/invite/{data['token']}"
    )


def test_create_invite_ignores_frontend_url(
    authenticated_client, test_organization_data, mock_kafka_producer, monkeypatch
):
    monkeypatch.setattr(settings, "INVITE_BASE_URL", "https://nexus.geminislabs.com")
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://geminislabs.com")
    team_id = _create_team(authenticated_client)
    data = _create_invite(authenticated_client, team_id)

    assert data["invite_url"] == f"https://nexus.geminislabs.com/invite/{data['token']}"


@pytest.mark.parametrize(
    "invalid_url",
    [
        "",
        "   ",
        "nexus.geminislabs.com",
        "ftp://nexus.geminislabs.com",
        "https://",
        "/invite",
    ],
)
def test_settings_rejects_empty_or_invalid_invite_base_url(invalid_url):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, INVITE_BASE_URL=invalid_url)


def test_settings_rejects_missing_invite_base_url(monkeypatch):
    monkeypatch.delenv("INVITE_BASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_list_invites_excludes_token(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    _create_invite(authenticated_client, team_id)

    res = authenticated_client.get(f"/api/v1/teams/{team_id}/invites")
    assert res.status_code == status.HTTP_200_OK

    items = res.json()["data"]
    assert len(items) == 1
    assert "token" not in items[0]
    assert "token_hash" not in items[0]


def test_revoke_invite(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/invites/{invite['id']}/revoke"
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["data"]["is_active"] is False


def test_get_public_invite_info(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    res = authenticated_client.get(f"/api/v1/invites/{invite['token']}")
    assert res.status_code == status.HTTP_200_OK

    data = res.json()["data"]
    assert data["team_id"] == team_id
    assert data["team_name"] == "Test Team"
    assert data["invited_role"] == "MEMBER"


def test_accept_invite_creates_member(
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    from app.models.user import User

    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    new_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="invite-accept-sub",
        email="inviteaccept@test.com",
        full_name="Invite Accept User",
    )
    db_session.add(new_user)
    db_session.commit()

    _override_current_user(new_user)

    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED

    data = res.json()["data"]
    assert data["team_id"] == team_id
    assert data["role"] == "MEMBER"

    member = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == team_id,
            TeamMember.user_id == new_user.id,
        )
        .first()
    )
    assert member is not None


def test_aceptar_invitacion_no_comparte_nada(
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    """Aviso de privacidad (NEXUS-S3-10, punto b): entrar a un team no comparte
    nada. Tras aceptar, GET /teams/{id}/shares sale vacío para el nuevo miembro
    y para el OWNER, y no hay filas en team_shares del team."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    new_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="invite-no-share-sub",
        email="invitenoshare@test.com",
        full_name="Invite No Share User",
    )
    db_session.add(new_user)
    db_session.commit()

    _override_current_user(new_user)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED, res.text

    shares_res = authenticated_client.get(f"/api/v1/teams/{team_id}/shares")
    assert shares_res.status_code == status.HTTP_200_OK, shares_res.text
    assert shares_res.json()["data"] == []

    _override_current_user(test_user_data)
    shares_res = authenticated_client.get(f"/api/v1/teams/{team_id}/shares")
    assert shares_res.status_code == status.HTTP_200_OK, shares_res.text
    assert shares_res.json()["data"] == []

    db_session.expire_all()
    assert db_session.query(TeamShare).filter(TeamShare.team_id == team_id).count() == 0


def test_accept_invite_already_member(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == "ALREADY_MEMBER"


def test_accept_invite_invalid_token(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    res = authenticated_client.post("/api/v1/invites/invalid-token-xyz/accept")
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_accept_invite_expired(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    team_id = _create_team(authenticated_client)
    invite_data = _create_invite(authenticated_client, team_id)

    invite = (
        db_session.query(TeamInvite).filter(TeamInvite.id == invite_data["id"]).first()
    )
    invite.expires_at = utcnow() - timedelta(hours=1)
    db_session.commit()

    res = authenticated_client.post(f"/api/v1/invites/{invite_data['token']}/accept")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == "INVITE_EXPIRED"


def test_accept_invite_after_revoke(
    authenticated_client,
    test_organization_data,
    db_session,
    test_user_data,
    mock_kafka_producer,
):
    from app.models.user import User

    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id)

    authenticated_client.post(f"/api/v1/teams/{team_id}/invites/{invite['id']}/revoke")

    new_user = User(
        id=uuid4(),
        default_organization_id=test_organization_data.id,
        cognito_sub="revoked-invite-sub",
        email="revokedinvite@test.com",
        full_name="Revoked Invite User",
    )
    db_session.add(new_user)
    db_session.commit()

    _override_current_user(new_user)

    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_409_CONFLICT


def test_create_invite_validates_expires_at(
    authenticated_client, test_organization_data, mock_kafka_producer
):
    team_id = _create_team(authenticated_client)
    past = (utcnow() - timedelta(days=1)).isoformat()

    res = authenticated_client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": "MEMBER",
            "expires_at": past,
            "max_uses": 1,
        },
    )
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# --- NEXUS-S3-05b1 T7: accept_invite en una sola transacción ---


def _make_same_org_user(db_session, org_id, tag: str) -> User:
    user = User(
        id=uuid4(),
        default_organization_id=org_id,
        cognito_sub=f"t7-{tag}-{uuid4()}",
        email=f"t7-{tag}-{uuid4().hex[:8]}@test.com",
        full_name=f"User {tag}",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _create_invite_with(
    client,
    team_id: str,
    *,
    role: str = "MEMBER",
    max_uses: int = 1,
    membership_expires_at: str | None = None,
) -> dict:
    body = {
        "invite_method": "LINK",
        "invited_role": role,
        "expires_at": (utcnow() + timedelta(days=7)).isoformat(),
        "max_uses": max_uses,
    }
    if membership_expires_at is not None:
        body["membership_expires_at"] = membership_expires_at
    res = client.post(f"/api/v1/teams/{team_id}/invites", json=body)
    assert res.status_code == status.HTTP_201_CREATED, res.text
    return res.json()["data"]


@pytest.mark.parametrize("with_future_expiry", [False, True])
def test_accept_invite_vigente_idempotente_sin_consumir_invitacion(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
    with_future_expiry,
):
    """Membresía vigente (sin vencimiento o con vencimiento futuro) devuelve
    409 ALREADY_MEMBER de forma idempotente y nunca toca used_count."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite_with(authenticated_client, team_id, max_uses=1)

    member_user = _make_same_org_user(db_session, test_organization_data.id, "vigente")
    existing = TeamMember(
        team_id=team_id,
        user_id=member_user.id,
        role="MEMBER",
        joined_at=utcnow() - timedelta(days=1),
        expires_at=utcnow() + timedelta(hours=2) if with_future_expiry else None,
        member_metadata={},
    )
    db_session.add(existing)
    db_session.commit()

    _override_current_user(member_user)
    for _ in range(2):
        res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
        assert res.status_code == status.HTTP_409_CONFLICT
        assert res.json()["detail"] == ALREADY_MEMBER

    db_invite = db_session.get(TeamInvite, invite["id"])
    db_session.refresh(db_invite)
    assert db_invite.used_count == 0
    assert db_invite.is_active is True

    rows = (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == member_user.id)
        .all()
    )
    assert len(rows) == 1
    assert rows[0].id == existing.id
    assert rows[0].ended_at is None
    assert rows[0].ended_reason is None


def test_accept_invite_membresia_vencida_termina_y_crea_en_una_transaccion(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
    monkeypatch,
):
    """Membresía vencida sin terminar: se llama a end_membership(...,
    'membership_expired'), se revocan sus shares, se crea la fila nueva con
    expires_at desde invite.membership_expires_at y todo ocurre en un solo commit."""
    team_id = _create_team(authenticated_client)
    new_expiry = (utcnow() + timedelta(days=14)).replace(microsecond=0)
    invite = _create_invite_with(
        authenticated_client,
        team_id,
        role="ADMIN",
        max_uses=1,
        membership_expires_at=new_expiry.isoformat(),
    )

    member_user = _make_same_org_user(db_session, test_organization_data.id, "vencido")
    old_member = TeamMember(
        team_id=team_id,
        user_id=member_user.id,
        role="MEMBER",
        joined_at=utcnow() - timedelta(days=10),
        expires_at=utcnow() - timedelta(minutes=5),
        member_metadata={},
    )
    db_session.add(old_member)
    db_session.flush()

    share_active = TeamShare(
        team_id=team_id,
        member_id=old_member.id,
        source_type="none",
        unit_id=None,
        status="active",
    )
    share_paused = TeamShare(
        team_id=team_id,
        member_id=old_member.id,
        source_type="none",
        unit_id=None,
        status="paused",
    )
    db_session.add_all([share_active, share_paused])
    db_session.commit()

    commits = 0
    real_commit = db_session.commit

    def _counting_commit():
        nonlocal commits
        commits += 1
        return real_commit()

    monkeypatch.setattr(db_session, "commit", _counting_commit)

    _override_current_user(member_user)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED, res.text
    assert commits == 1

    data = res.json()["data"]
    assert data["team_id"] == team_id
    assert data["role"] == "ADMIN"
    assert data["member_id"] != str(old_member.id)

    db_session.refresh(old_member)
    assert old_member.ended_at is not None
    assert old_member.ended_at.tzinfo is None
    assert old_member.ended_reason == MembershipEndReason.MEMBERSHIP_EXPIRED.value

    db_session.refresh(share_active)
    db_session.refresh(share_paused)
    assert share_active.status == "revoked"
    assert share_paused.status == "revoked"

    new_member = db_session.get(TeamMember, data["member_id"])
    assert new_member is not None
    assert new_member.ended_at is None
    assert new_member.ended_reason is None
    assert new_member.role == "ADMIN"
    assert as_naive_utc(new_member.expires_at) == new_expiry
    assert as_naive_utc(old_member.ended_at) <= as_naive_utc(new_member.joined_at)

    # Ambas filas conviven: la vieja queda de historial ARCO, nunca se borra.
    all_rows = (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == member_user.id)
        .all()
    )
    assert len(all_rows) == 2

    db_invite = db_session.get(TeamInvite, invite["id"])
    db_session.refresh(db_invite)
    assert db_invite.used_count == 1
    assert db_invite.is_active is False


def test_accept_invite_membresia_vencida_a_invitacion_sin_caducidad(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    """Si la nueva invitación no tiene membership_expires_at, la nueva fila
    nace con expires_at=None (sin heredar el vencimiento viejo)."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite_with(
        authenticated_client, team_id, membership_expires_at=None
    )

    member_user = _make_same_org_user(
        db_session, test_organization_data.id, "vencido_none"
    )
    old_member = TeamMember(
        team_id=team_id,
        user_id=member_user.id,
        role="MEMBER",
        joined_at=utcnow() - timedelta(days=5),
        expires_at=utcnow() - timedelta(seconds=1),
        member_metadata={},
    )
    db_session.add(old_member)
    db_session.commit()

    _override_current_user(member_user)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED, res.text

    new_member = db_session.get(TeamMember, res.json()["data"]["member_id"])
    assert new_member is not None
    assert new_member.id != old_member.id
    assert new_member.expires_at is None
    assert new_member.ended_at is None

    db_session.refresh(old_member)
    assert old_member.ended_reason == MembershipEndReason.MEMBERSHIP_EXPIRED.value


def test_accept_invite_integrity_error_indice_parcial_da_409_sin_500(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
    monkeypatch,
):
    """Colisión real contra el índice único parcial `uq_team_members_active`
    (carrera concurrente): rollback limpio y 409 MEMBERSHIP_CONFLICT, sin 500."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite_with(authenticated_client, team_id, max_uses=1)

    member_user = _make_same_org_user(
        db_session, test_organization_data.id, "conflicto"
    )
    existing = TeamMember(
        team_id=team_id,
        user_id=member_user.id,
        role="MEMBER",
        joined_at=utcnow(),
        member_metadata={},
    )
    db_session.add(existing)
    db_session.commit()

    # Simula que otra transacción insertó la fila activa entre la lectura y el INSERT.
    monkeypatch.setattr(
        TeamService, "get_not_ended_membership", staticmethod(lambda _db, _t, _u: None)
    )

    _override_current_user(member_user)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == MEMBERSHIP_CONFLICT

    db_invite = db_session.get(TeamInvite, invite["id"])
    db_session.refresh(db_invite)
    assert db_invite.used_count == 0
    assert db_invite.is_active is True

    rows = (
        db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, TeamMember.user_id == member_user.id)
        .all()
    )
    assert len(rows) == 1
    assert rows[0].id == existing.id


def test_accept_invite_integrity_error_revierte_end_membership_y_outbox(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
    monkeypatch,
):
    """Si falla el flush/commit después de `end_membership` (IntegrityError),
    el rollback revierte por completo: la membresía vencida sigue sin terminar,
    su share sigue activo, la invitación no se consume y no se escribe en
    revocation_outbox ni en Valkey."""
    from sqlalchemy.exc import IntegrityError

    session_revocation.registrar()
    revocaciones_valkey = []

    class _StoreEspia:
        def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
            revocaciones_valkey.append((subject_id, purpose, mark_revoked))
            return []

    session_revocation.usar_store(lambda: _StoreEspia())
    try:
        team_id = _create_team(authenticated_client)
        invite = _create_invite_with(authenticated_client, team_id, max_uses=1)

        member_user = _make_same_org_user(
            db_session, test_organization_data.id, "rollback_atomic"
        )
        old_member = TeamMember(
            team_id=team_id,
            user_id=member_user.id,
            role="MEMBER",
            joined_at=utcnow() - timedelta(days=5),
            expires_at=utcnow() - timedelta(minutes=10),
            member_metadata={},
        )
        db_session.add(old_member)
        db_session.flush()

        share = TeamShare(
            team_id=team_id,
            member_id=old_member.id,
            source_type="none",
            unit_id=None,
            status="active",
        )
        db_session.add(share)
        db_session.commit()

        def _commit_con_integrity_error():
            raise IntegrityError("INSERT INTO team.members", {}, Exception("unique"))

        monkeypatch.setattr(db_session, "commit", _commit_con_integrity_error)

        _override_current_user(member_user)
        res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
        assert res.status_code == status.HTTP_409_CONFLICT
        assert res.json()["detail"] == MEMBERSHIP_CONFLICT

        db_session.refresh(old_member)
        assert old_member.ended_at is None
        assert old_member.ended_reason is None

        db_session.refresh(share)
        assert share.status == "active"

        db_invite = db_session.get(TeamInvite, invite["id"])
        db_session.refresh(db_invite)
        assert db_invite.used_count == 0
        assert db_invite.is_active is True

        outbox_rows = (
            db_session.query(RevocationOutbox)
            .filter(RevocationOutbox.viewer_user_id == member_user.id)
            .all()
        )
        assert outbox_rows == []
        assert revocaciones_valkey == []
    finally:
        session_revocation.usar_store(None)
