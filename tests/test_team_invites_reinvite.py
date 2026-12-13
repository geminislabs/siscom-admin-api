"""Tests de aceptación, reinvitación y baja de membresías (NEXUS-S3-05b1, T11).

Cubre:
- Reinvitación sobre una membresía vencida: la fila vieja queda terminada con
  `membership_expired`, se crea una nueva activa (2 filas en BD, 1 activa) y
  los shares previos pasan a `revoked` sin borrarse.
- Doble aceptación: 409 `ALREADY_MEMBER` idempotente sin consumir usos.
- Marca distinta (B19): 403 `TENANT_MISMATCH` sin mutar membresías ni consumir
  la invitación.
- `IntegrityError` simulado (carrera concurrente): rollback limpio y 409 con
  código estable `MEMBERSHIP_CONFLICT`.
- Quitar a un miembro (`DELETE /teams/{team_id}/members/{member_id}`): conserva
  la fila de membresía con `ended_at` y `ended_reason` (`removed` o `left`) y
  sus shares en `revoked`, consultables sin filtro como historial ARCO.
"""

from datetime import timedelta
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.main import app
from app.models.account import Account
from app.models.organization import Organization
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import (
    MembershipEndReason,
    TeamInvite,
    TeamMember,
    TeamShare,
)
from app.models.unit import Unit
from app.models.user import User
from app.schemas.team import ShareStatus
from app.services.team_invite_service import ALREADY_MEMBER, MEMBERSHIP_CONFLICT
from app.services.team_membership_filters import (
    active_member_filter,
    not_ended_filter,
)
from app.services.team_service import TENANT_MISMATCH, TeamService
from app.utils.datetime import as_naive_utc, utcnow


@pytest.fixture
def mock_kafka_producer():
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True
    app.dependency_overrides[get_team_rules_kafka_producer] = lambda: mock_producer
    yield mock_producer
    app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def _act_as(user: User) -> None:
    app.dependency_overrides[get_current_user_full] = lambda: user


def _create_team(client, name: str = "Team Reinvitacion") -> str:
    res = client.post("/api/v1/teams", json={"name": name, "type": "FAMILY"})
    assert res.status_code == status.HTTP_201_CREATED, res.text
    return res.json()["data"]["id"]


def _create_invite(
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


def _make_same_brand_user(db_session, org_id: UUID, tag: str) -> User:
    user = User(
        id=uuid4(),
        default_organization_id=org_id,
        cognito_sub=f"t11-{tag}-{uuid4()}",
        email=f"t11-{tag}-{uuid4().hex[:8]}@test.com",
        full_name=f"User {tag}",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _make_other_brand_user(db_session, tag: str) -> User:
    other_account = Account(id=uuid4(), name=f"Marca Ajena {tag}", status="ACTIVE")
    db_session.add(other_account)
    db_session.flush()
    other_org = Organization(
        id=uuid4(),
        account_id=other_account.id,
        name=f"Org Ajena {tag}",
        status="ACTIVE",
    )
    db_session.add(other_org)
    db_session.flush()
    outsider = User(
        id=uuid4(),
        default_organization_id=other_org.id,
        cognito_sub=f"t11-outsider-{tag}-{uuid4()}",
        email=f"t11-outsider-{tag}-{uuid4().hex[:8]}@otra-marca.com",
        full_name=f"Outsider {tag}",
    )
    db_session.add(outsider)
    db_session.commit()
    db_session.refresh(outsider)
    return outsider


def _add_unit(db_session, org_id: UUID, name: str) -> Unit:
    unit = Unit(id=uuid4(), organization_id=org_id, name=name)
    db_session.add(unit)
    db_session.commit()
    db_session.refresh(unit)
    return unit


# --- 1. Membresía vencida -> reinvitación (2 filas, 1 activa) ---


def test_reinvitacion_tras_membresia_vencida_deja_dos_filas_y_una_activa(
    authenticated_client,
    test_organization_data,
    test_user_data,
    db_session,
    mock_kafka_producer,
    revocaciones,
    monkeypatch,
):
    """Al aceptar una invitación con membresía previa vencida sin terminar:
    - la fila vieja queda con `ended_reason='membership_expired'` y sus shares
      pasan a `revoked` sin borrarse;
    - se crea una fila nueva activa en la misma transacción (1 solo commit);
    - en BD quedan 2 filas para `(team_id, user_id)` y solo 1 activa;
    - `GET /members` muestra únicamente la membresía activa.
    """
    team_id = _create_team(authenticated_client)
    new_expiry = (utcnow() + timedelta(days=10)).replace(microsecond=0)
    invite = _create_invite(
        authenticated_client,
        team_id,
        role="ADMIN",
        max_uses=1,
        membership_expires_at=new_expiry.isoformat(),
    )

    member_user = _make_same_brand_user(
        db_session, test_organization_data.id, "reinvite_expired"
    )
    old_member = TeamMember(
        team_id=UUID(team_id),
        user_id=member_user.id,
        role="MEMBER",
        joined_at=utcnow() - timedelta(days=15),
        expires_at=utcnow() - timedelta(minutes=10),
        member_metadata={},
    )
    db_session.add(old_member)
    db_session.flush()

    unit = _add_unit(db_session, test_organization_data.id, "Vehículo Histórico")
    share_vehicle = TeamShare(
        team_id=UUID(team_id),
        member_id=old_member.id,
        source_type="vehicle",
        unit_id=unit.id,
        status=ShareStatus.ACTIVE.value,
    )
    share_paused = TeamShare(
        team_id=UUID(team_id),
        member_id=old_member.id,
        source_type="none",
        unit_id=None,
        status=ShareStatus.PAUSED.value,
    )
    db_session.add_all([share_vehicle, share_paused])
    db_session.commit()

    revocaciones.clear()
    commits = 0
    real_commit = db_session.commit

    def _counting_commit():
        nonlocal commits
        commits += 1
        return real_commit()

    monkeypatch.setattr(db_session, "commit", _counting_commit)

    _act_as(member_user)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_201_CREATED, res.text
    assert commits == 1

    new_member_id = UUID(res.json()["data"]["member_id"])
    assert new_member_id != old_member.id

    db_session.expire_all()

    # Historial completo sin filtro: 2 filas para el mismo (team_id, user_id).
    all_rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
        )
        .all()
    )
    assert len(all_rows) == 2

    # Solo 1 fila activa y 1 no terminada.
    active_rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
            active_member_filter(),
        )
        .all()
    )
    not_ended_rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
            not_ended_filter(),
        )
        .all()
    )
    assert len(active_rows) == 1
    assert active_rows[0].id == new_member_id
    assert len(not_ended_rows) == 1
    assert not_ended_rows[0].id == new_member_id

    old_row = db_session.get(TeamMember, old_member.id)
    new_row = db_session.get(TeamMember, new_member_id)
    assert old_row is not None
    assert old_row.ended_at is not None
    assert old_row.ended_at.tzinfo is None
    assert old_row.ended_reason == MembershipEndReason.MEMBERSHIP_EXPIRED.value
    assert new_row is not None
    assert new_row.ended_at is None
    assert new_row.ended_reason is None
    assert new_row.role == "ADMIN"
    assert as_naive_utc(new_row.expires_at) == new_expiry

    # Shares previos se conservan en historial con status='revoked'.
    old_shares = (
        db_session.query(TeamShare).filter(TeamShare.member_id == old_member.id).all()
    )
    assert len(old_shares) == 2
    assert {s.id for s in old_shares} == {share_vehicle.id, share_paused.id}
    assert all(s.status == ShareStatus.REVOKED.value for s in old_shares)
    vehicle_row = next(s for s in old_shares if s.id == share_vehicle.id)
    assert vehicle_row.unit_id == unit.id

    # Revocación aplicada en after_commit (vaciando la fila del outbox).
    assert member_user.id in revocaciones
    outbox_rows = (
        db_session.query(RevocationOutbox)
        .filter(
            RevocationOutbox.viewer_user_id == member_user.id,
            RevocationOutbox.reason == "membership_ended",
        )
        .all()
    )
    assert outbox_rows == []

    # GET /members lista solo vigentes (owner + la nueva membresía).
    _act_as(test_user_data)
    members_res = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    assert members_res.status_code == status.HTTP_200_OK
    listed_ids = {m["id"] for m in members_res.json()["data"]}
    assert str(new_member_id) in listed_ids
    assert str(old_member.id) not in listed_ids

    db_invite = db_session.get(TeamInvite, UUID(invite["id"]))
    assert db_invite is not None
    assert db_invite.used_count == 1
    assert db_invite.is_active is False


# --- 2. Doble aceptación -> 409 idempotente ---


def test_doble_aceptacion_invitacion_multiuso_es_409_idempotente(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    """Aceptar dos veces la misma invitación multiuso:
    - 1ª vez: 201 Created, `used_count=1`;
    - 2ª y 3ª vez: 409 `ALREADY_MEMBER` idempotente, `used_count` sigue en 1
      y no se duplican filas ni eventos `TEAM_MEMBER_JOINED`.
    """
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id, max_uses=5)
    member_user = _make_same_brand_user(
        db_session, test_organization_data.id, "double_accept"
    )

    mock_kafka_producer.reset_mock()
    _act_as(member_user)

    first = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert first.status_code == status.HTTP_201_CREATED, first.text
    created_member_id = UUID(first.json()["data"]["member_id"])

    for _ in range(2):
        again = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
        assert again.status_code == status.HTTP_409_CONFLICT
        assert again.json()["detail"] == ALREADY_MEMBER

    db_session.expire_all()
    db_invite = db_session.get(TeamInvite, UUID(invite["id"]))
    assert db_invite is not None
    assert db_invite.used_count == 1
    assert db_invite.is_active is True

    rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
        )
        .all()
    )
    assert len(rows) == 1
    assert rows[0].id == created_member_id
    assert rows[0].ended_at is None

    joined_events = [
        c.args[0]
        for c in mock_kafka_producer.publish_team_event.call_args_list
        if c.args[0]["event_type"] == "TEAM_MEMBER_JOINED"
    ]
    assert len(joined_events) == 1


def test_doble_aceptacion_tras_reinvitar_vencida_es_409_idempotente(
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    """Tras reinvitar sobre una membresía vencida con una invitación multiuso,
    una segunda aceptación devuelve 409 `ALREADY_MEMBER` sin crear una tercera
    fila ni consumir otro uso."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id, max_uses=5)
    member_user = _make_same_brand_user(
        db_session, test_organization_data.id, "double_reinvite"
    )

    old_member = TeamMember(
        team_id=UUID(team_id),
        user_id=member_user.id,
        role="MEMBER",
        joined_at=utcnow() - timedelta(days=7),
        expires_at=utcnow() - timedelta(minutes=5),
        member_metadata={},
    )
    db_session.add(old_member)
    db_session.commit()

    _act_as(member_user)
    first = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert first.status_code == status.HTTP_201_CREATED, first.text

    second = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert second.status_code == status.HTTP_409_CONFLICT
    assert second.json()["detail"] == ALREADY_MEMBER

    db_session.expire_all()
    all_rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
        )
        .all()
    )
    active_rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
            active_member_filter(),
        )
        .all()
    )
    assert len(all_rows) == 2
    assert len(active_rows) == 1

    db_invite = db_session.get(TeamInvite, UUID(invite["id"]))
    assert db_invite is not None
    assert db_invite.used_count == 1
    assert db_invite.is_active is True


def test_aceptar_otra_invitacion_siendo_miembro_vigente_es_409_sin_consumir(
    authenticated_client,
    test_organization_data,
    test_user_data,
    db_session,
    mock_kafka_producer,
):
    """Un miembro vigente que intenta aceptar una segunda invitación recibe
    409 `ALREADY_MEMBER` y deja esa segunda invitación intacta para otro usuario."""
    team_id = _create_team(authenticated_client)
    invite_1 = _create_invite(authenticated_client, team_id, max_uses=1)
    invite_2 = _create_invite(authenticated_client, team_id, max_uses=1)

    user_a = _make_same_brand_user(db_session, test_organization_data.id, "miembro_a")
    user_b = _make_same_brand_user(db_session, test_organization_data.id, "miembro_b")

    _act_as(user_a)
    res1 = authenticated_client.post(f"/api/v1/invites/{invite_1['token']}/accept")
    assert res1.status_code == status.HTTP_201_CREATED

    res_dup = authenticated_client.post(f"/api/v1/invites/{invite_2['token']}/accept")
    assert res_dup.status_code == status.HTTP_409_CONFLICT
    assert res_dup.json()["detail"] == ALREADY_MEMBER

    db_session.expire_all()
    db_invite_2 = db_session.get(TeamInvite, UUID(invite_2["id"]))
    assert db_invite_2 is not None
    assert db_invite_2.used_count == 0
    assert db_invite_2.is_active is True

    # Otro usuario de la misma marca sí puede usar la invitación intacta.
    _act_as(user_b)
    res_b = authenticated_client.post(f"/api/v1/invites/{invite_2['token']}/accept")
    assert res_b.status_code == status.HTTP_201_CREATED


# --- 3. Marca distinta -> rechazo (B19) ---


@pytest.mark.parametrize("estado_previo", ["sin_membresia", "vencida", "terminada"])
def test_aceptar_invitacion_marca_distinta_rechaza_403_sin_consumir(
    estado_previo,
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
):
    """Un usuario de otra marca (otra cuenta comercial) recibe 403
    `TENANT_MISMATCH` en cualquier estado previo, sin consumir la invitación ni
    mutar filas de membresía. La invitación sigue sirviendo dentro de la marca."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id, max_uses=1)

    outsider = _make_other_brand_user(db_session, estado_previo)
    insider = _make_same_brand_user(
        db_session, test_organization_data.id, f"insider_{estado_previo}"
    )

    legacy = None
    if estado_previo in {"vencida", "terminada"}:
        legacy = TeamMember(
            team_id=UUID(team_id),
            user_id=outsider.id,
            role="MEMBER",
            joined_at=utcnow() - timedelta(days=5),
            expires_at=(
                utcnow() - timedelta(minutes=5) if estado_previo == "vencida" else None
            ),
            ended_at=(
                utcnow() - timedelta(minutes=5)
                if estado_previo == "terminada"
                else None
            ),
            ended_reason=(
                MembershipEndReason.REMOVED.value
                if estado_previo == "terminada"
                else None
            ),
            member_metadata={},
        )
        db_session.add(legacy)
        db_session.commit()

    mock_kafka_producer.reset_mock()
    _act_as(outsider)
    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == TENANT_MISMATCH

    db_session.expire_all()
    outsider_rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == outsider.id,
        )
        .all()
    )
    if legacy is None:
        assert outsider_rows == []
    else:
        assert len(outsider_rows) == 1
        assert outsider_rows[0].id == legacy.id
        if estado_previo == "vencida":
            assert outsider_rows[0].ended_at is None
            assert outsider_rows[0].ended_reason is None

    db_invite = db_session.get(TeamInvite, UUID(invite["id"]))
    assert db_invite is not None
    assert db_invite.used_count == 0
    assert db_invite.is_active is True

    emitted = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_MEMBER_JOINED" not in emitted

    # La invitación rechazada sigue funcionando para un usuario de la misma marca.
    _act_as(insider)
    ok_res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert ok_res.status_code == status.HTTP_201_CREATED


# --- 4. IntegrityError simulado (carrera) -> 409 con código estable ---


@pytest.mark.parametrize(
    "escenario",
    ["flush_alta", "flush_reinvitacion", "indice_parcial_real"],
)
def test_integrity_error_en_carrera_devuelve_409_con_codigo_estable(
    escenario,
    authenticated_client,
    test_organization_data,
    db_session,
    mock_kafka_producer,
    revocaciones,
    monkeypatch,
):
    """Un `IntegrityError` durante `accept_invite` (simulado en `flush` al dar
    de alta o al reinvitar, o disparado por el índice parcial real
    `uq_team_members_active`) hace rollback completo y responde 409 con código
    estable `MEMBERSHIP_CONFLICT`, sin 500 ni efectos secundarios."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id, max_uses=1)
    member_user = _make_same_brand_user(
        db_session, test_organization_data.id, f"race_{escenario}"
    )

    existing_member = None
    existing_share = None

    if escenario == "flush_reinvitacion":
        existing_member = TeamMember(
            team_id=UUID(team_id),
            user_id=member_user.id,
            role="MEMBER",
            joined_at=utcnow() - timedelta(days=5),
            expires_at=utcnow() - timedelta(minutes=10),
            member_metadata={},
        )
        db_session.add(existing_member)
        db_session.flush()
        existing_share = TeamShare(
            team_id=UUID(team_id),
            member_id=existing_member.id,
            source_type="none",
            unit_id=None,
            status=ShareStatus.ACTIVE.value,
        )
        db_session.add(existing_share)
        db_session.commit()

        real_flush = db_session.flush
        flush_calls = 0

        def _flush_falla_en_insert(*args, **kwargs):
            nonlocal flush_calls
            flush_calls += 1
            # 1er flush: end_membership; 2do flush: insert del nuevo TeamMember.
            if flush_calls == 2:
                raise IntegrityError(
                    "INSERT INTO team.members",
                    {},
                    Exception("duplicate key uq_team_members_active"),
                )
            return real_flush(*args, **kwargs)

        monkeypatch.setattr(db_session, "flush", _flush_falla_en_insert)

    elif escenario == "flush_alta":

        def _flush_falla(*args, **kwargs):
            raise IntegrityError(
                "INSERT INTO team.members",
                {},
                Exception("duplicate key uq_team_members_active"),
            )

        monkeypatch.setattr(db_session, "flush", _flush_falla)

    else:  # indice_parcial_real
        existing_member = TeamMember(
            team_id=UUID(team_id),
            user_id=member_user.id,
            role="MEMBER",
            joined_at=utcnow(),
            member_metadata={},
        )
        db_session.add(existing_member)
        db_session.commit()

        # Simula que otra transacción insertó la fila activa entre lectura e INSERT.
        monkeypatch.setattr(
            TeamService,
            "get_not_ended_membership",
            staticmethod(lambda _db, _t, _u: None),
        )

    mock_kafka_producer.reset_mock()
    revocaciones.clear()
    _act_as(member_user)

    res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == MEMBERSHIP_CONFLICT

    db_session.expire_all()
    db_invite = db_session.get(TeamInvite, UUID(invite["id"]))
    assert db_invite is not None
    assert db_invite.used_count == 0
    assert db_invite.is_active is True

    emitted = [
        c.args[0]["event_type"]
        for c in mock_kafka_producer.publish_team_event.call_args_list
    ]
    assert "TEAM_MEMBER_JOINED" not in emitted

    rows = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
        )
        .all()
    )
    if existing_member is None:
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0].id == existing_member.id
        assert rows[0].ended_at is None
        assert rows[0].ended_reason is None

    if existing_share is not None:
        share_row = db_session.get(TeamShare, existing_share.id)
        assert share_row is not None
        assert share_row.status == ShareStatus.ACTIVE.value

    outbox_rows = (
        db_session.query(RevocationOutbox)
        .filter(RevocationOutbox.viewer_user_id == member_user.id)
        .all()
    )
    assert outbox_rows == []
    assert member_user.id not in revocaciones


# --- 5. Quitar a un miembro conserva fila y shares en revoked (historial ARCO) ---


@pytest.mark.parametrize(
    "modo,expected_reason",
    [
        ("owner_expulsa", MembershipEndReason.REMOVED.value),
        ("miembro_sale", MembershipEndReason.LEFT.value),
    ],
)
def test_quitar_miembro_conserva_fila_y_shares_revoked_en_historial_sin_filtro(
    modo,
    expected_reason,
    authenticated_client,
    test_organization_data,
    test_user_data,
    db_session,
    mock_kafka_producer,
    revocaciones,
):
    """Quitar a un miembro (expulsado por OWNER -> `removed`, o saliendo él
    mismo -> `left`) responde 204, conserva la fila en `team.members` con
    `ended_at`/`ended_reason` y pasa todos sus shares a `revoked` sin borrarlos.
    El historial sigue consultable sin filtro y el usuario puede ser reinvitado
    creando una segunda fila activa."""
    team_id = _create_team(authenticated_client)
    invite = _create_invite(authenticated_client, team_id, role="MEMBER", max_uses=1)

    member_user = _make_same_brand_user(
        db_session, test_organization_data.id, f"remove_{modo}"
    )

    _act_as(member_user)
    join_res = authenticated_client.post(f"/api/v1/invites/{invite['token']}/accept")
    assert join_res.status_code == status.HTTP_201_CREATED, join_res.text
    member_id = UUID(join_res.json()["data"]["member_id"])

    # Dos shares vivos (uno de vehículo con FK real a units y otro pausado).
    unit = _add_unit(db_session, test_organization_data.id, f"Unidad {modo}")
    share_active = TeamShare(
        team_id=UUID(team_id),
        member_id=member_id,
        source_type="vehicle",
        unit_id=unit.id,
        status=ShareStatus.ACTIVE.value,
    )
    share_paused = TeamShare(
        team_id=UUID(team_id),
        member_id=member_id,
        source_type="none",
        unit_id=None,
        status=ShareStatus.PAUSED.value,
    )
    db_session.add_all([share_active, share_paused])
    db_session.commit()

    revocaciones.clear()

    if modo == "owner_expulsa":
        _act_as(test_user_data)
    else:
        _act_as(member_user)

    del_res = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/members/{member_id}"
    )
    assert del_res.status_code == status.HTTP_204_NO_CONTENT

    db_session.expire_all()

    # No aparece en GET /members ni en filtros de vigencia/no-terminadas.
    _act_as(test_user_data)
    members_res = authenticated_client.get(f"/api/v1/teams/{team_id}/members")
    assert members_res.status_code == status.HTTP_200_OK
    assert [m["user_id"] for m in members_res.json()["data"]] == [
        str(test_user_data.id)
    ]

    assert (
        db_session.query(TeamMember)
        .filter(TeamMember.id == member_id, active_member_filter())
        .first()
        is None
    )
    assert (
        db_session.query(TeamMember)
        .filter(TeamMember.id == member_id, not_ended_filter())
        .first()
        is None
    )

    # Historial ARCO consultable sin filtro: fila de membresía conservada.
    history_member = (
        db_session.query(TeamMember).filter(TeamMember.id == member_id).first()
    )
    assert history_member is not None
    assert history_member.team_id == UUID(team_id)
    assert history_member.user_id == member_user.id
    assert history_member.role == "MEMBER"
    assert history_member.ended_at is not None
    assert history_member.ended_at.tzinfo is None
    assert history_member.ended_reason == expected_reason

    # Historial ARCO consultable sin filtro: ambos shares siguen en BD en `revoked`.
    history_shares = (
        db_session.query(TeamShare).filter(TeamShare.member_id == member_id).all()
    )
    assert len(history_shares) == 2
    assert {s.id for s in history_shares} == {share_active.id, share_paused.id}
    assert all(s.status == ShareStatus.REVOKED.value for s in history_shares)
    vehicle_share = next(s for s in history_shares if s.id == share_active.id)
    assert vehicle_share.unit_id == unit.id

    # Revocación aplicada en after_commit (vaciando la fila del outbox).
    assert member_user.id in revocaciones
    outbox_rows = (
        db_session.query(RevocationOutbox)
        .filter(
            RevocationOutbox.viewer_user_id == member_user.id,
            RevocationOutbox.reason == "membership_ended",
        )
        .all()
    )
    assert outbox_rows == []

    # Puede ser reinvitado: nace una fila nueva activa y la vieja sigue en el historial.
    reinvite = _create_invite(authenticated_client, team_id, role="MEMBER", max_uses=1)
    _act_as(member_user)
    rejoin_res = authenticated_client.post(
        f"/api/v1/invites/{reinvite['token']}/accept"
    )
    assert rejoin_res.status_code == status.HTTP_201_CREATED, rejoin_res.text
    new_member_id = UUID(rejoin_res.json()["data"]["member_id"])
    assert new_member_id != member_id

    db_session.expire_all()
    all_history = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
        )
        .all()
    )
    active_now = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == UUID(team_id),
            TeamMember.user_id == member_user.id,
            active_member_filter(),
        )
        .all()
    )
    assert len(all_history) == 2
    assert len(active_now) == 1
    assert active_now[0].id == new_member_id
