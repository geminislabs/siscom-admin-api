"""Pruebas de cableado de `active_member_filter()` y `not_ended_filter()` (NEXUS-S3-05b1 T5).

Comprueba que todos los caminos de acceso excluyen membresías terminadas
(`ended_at IS NOT NULL`) y vencidas (`expires_at <= now`), mientras que PATCH
de membresía y aceptar invitaciones usan `not_ended_filter()`.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, status

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.api.v1.endpoints.internal.teams import _build_team_snapshot
from app.main import app
from app.models.device import Device
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.team import MembershipEndReason, Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.schemas.emergency_event import EmergencyEventCreate, EmergencyType
from app.schemas.team import (
    ShareSourceType,
    ShareStatus,
    TeamMemberUpdate,
    TeamRole,
    TeamShareCreate,
    TeamShareUpdate,
)
from app.services.access_control import (
    ScopeSubject,
    accessible_refs,
    shared_unit_windows,
)
from app.services.emergency_event_service import EmergencyEventService
from app.services.session_revocation import (
    ventanas_compartidas_de,
    viewers_del_share,
)
from app.services.team_service import MEMBERSHIP_EXPIRED, TeamService
from app.services.team_share_service import TeamShareService
from app.utils.datetime import utcnow


@pytest.fixture
def mock_kafka_producer():
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True
    app.dependency_overrides[get_team_rules_kafka_producer] = lambda: mock_producer
    yield mock_producer
    app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def _act_as(user: User) -> None:
    app.dependency_overrides[get_current_user_full] = lambda: user


def _make_user(
    db,
    org_id,
    nombre: str,
    *,
    org_role: OrganizationRole = OrganizationRole.MEMBER,
) -> User:
    user = User(
        id=uuid4(),
        default_organization_id=org_id,
        cognito_sub=f"t5-{nombre}-{uuid4()}",
        email=f"t5-{nombre}-{uuid4().hex[:8]}@test.com",
        full_name=nombre,
        status="ACTIVE",
        is_master=org_role == OrganizationRole.OWNER,
    )
    db.add(user)
    db.flush()
    db.add(
        OrganizationUser(
            organization_id=org_id,
            user_id=user.id,
            role=org_role.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )
    db.commit()
    db.refresh(user)
    return user


def _make_team(db, account_id, creator_id) -> Team:
    now = utcnow()
    team = Team(
        id=uuid4(),
        account_id=account_id,
        name="Team T5",
        type="FAMILY",
        status="ACTIVE",
        timezone="UTC",
        created_by_user_id=creator_id,
        created_at=now,
        updated_at=now,
    )
    db.add(team)
    db.flush()
    return team


def _make_member(
    db,
    team_id,
    user_id,
    *,
    role: TeamRole = TeamRole.MEMBER,
    expires_at=None,
    ended_at=None,
    ended_reason: str | None = None,
) -> TeamMember:
    m = TeamMember(
        id=uuid4(),
        team_id=team_id,
        user_id=user_id,
        role=role.value,
        joined_at=utcnow() - timedelta(days=5),
        expires_at=expires_at,
        ended_at=ended_at,
        ended_reason=ended_reason,
    )
    db.add(m)
    db.flush()
    return m


def _make_share(db, team_id, member_id, unit_id, actor_id) -> TeamShare:
    now = utcnow()
    share = TeamShare(
        id=uuid4(),
        team_id=team_id,
        member_id=member_id,
        source_type=ShareSourceType.VEHICLE.value,
        unit_id=unit_id,
        status=ShareStatus.ACTIVE.value,
        created_by_user_id=actor_id,
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
    )
    db.add(share)
    db.flush()
    return share


# --- access_control y data token ---


def test_shared_unit_windows_y_accessible_refs_excluyen_viewer_y_sharer_terminados(
    db_session, test_account_data, test_organization_data, test_user_data
):
    org = test_organization_data
    now = datetime.now(timezone.utc)
    sharer_user = _make_user(
        db_session, org.id, "sharer", org_role=OrganizationRole.OWNER
    )
    viewer_active = _make_user(db_session, org.id, "viewer_active")
    viewer_ended = _make_user(db_session, org.id, "viewer_ended")
    viewer_expired = _make_user(db_session, org.id, "viewer_expired")
    sharer_ended_user = _make_user(
        db_session, org.id, "sharer_ended", org_role=OrganizationRole.OWNER
    )

    u_live = Unit(id=uuid4(), organization_id=org.id, name="Unidad Viva")
    u_ended = Unit(id=uuid4(), organization_id=org.id, name="Unidad ExSharer")
    d_live = Device(device_id="5" * 15, status="asignado")
    d_ended = Device(device_id="6" * 15, status="asignado")
    db_session.add_all([u_live, u_ended, d_live, d_ended])
    db_session.flush()
    db_session.add_all(
        [
            UnitDevice(
                unit_id=u_live.id,
                device_id=d_live.device_id,
                assigned_at=now - timedelta(days=10),
            ),
            UnitDevice(
                unit_id=u_ended.id,
                device_id=d_ended.device_id,
                assigned_at=now - timedelta(days=10),
            ),
        ]
    )

    team = _make_team(db_session, test_account_data.id, sharer_user.id)
    m_sharer = _make_member(db_session, team.id, sharer_user.id, role=TeamRole.OWNER)
    _make_member(db_session, team.id, viewer_active.id)
    _make_member(
        db_session,
        team.id,
        viewer_ended.id,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.REMOVED.value,
    )
    _make_member(
        db_session,
        team.id,
        viewer_expired.id,
        expires_at=now - timedelta(minutes=1),
    )
    m_sharer_ended = _make_member(
        db_session,
        team.id,
        sharer_ended_user.id,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.LEFT.value,
    )
    _make_share(db_session, team.id, m_sharer.id, u_live.id, sharer_user.id)
    # Aunque el share quedara `active` en BD, el sharer terminado no debe fugarse.
    _make_share(
        db_session, team.id, m_sharer_ended.id, u_ended.id, sharer_ended_user.id
    )
    db_session.commit()
    db_session.refresh(u_live)
    db_session.refresh(u_ended)

    # Viewer activo ve u_live, pero nunca u_ended (sharer terminado).
    win_active = shared_unit_windows(
        db_session, viewer_active.id, test_account_data.id, now
    )
    assert set(win_active) == {u_live.id}
    refs_active = accessible_refs(
        db_session,
        ScopeSubject(
            organization_id=org.id,
            user_id=viewer_active.id,
            viewer_id=viewer_active.id,
        ),
        now=now,
    )
    assert u_live.unit_ref in refs_active.units
    assert u_ended.unit_ref not in refs_active.units

    # Viewer terminado o vencido no recibe nada compartido.
    assert (
        shared_unit_windows(db_session, viewer_ended.id, test_account_data.id, now)
        == {}
    )
    assert (
        shared_unit_windows(db_session, viewer_expired.id, test_account_data.id, now)
        == {}
    )
    refs_ended = accessible_refs(
        db_session,
        ScopeSubject(
            organization_id=org.id,
            user_id=viewer_ended.id,
            viewer_id=viewer_ended.id,
        ),
        now=now,
    )
    assert refs_ended.units == {}
    assert refs_ended.devices == {}


# --- session_revocation ---


def test_viewers_del_share_y_ventanas_compartidas_excluyen_terminados(
    db_session, test_account_data, test_organization_data
):
    org = test_organization_data
    now = datetime.now(timezone.utc)
    sharer = _make_user(db_session, org.id, "sr_sharer")
    vigente = _make_user(db_session, org.id, "sr_vigente")
    vencido = _make_user(db_session, org.id, "sr_vencido")
    terminado = _make_user(db_session, org.id, "sr_terminado")

    unidad = Unit(id=uuid4(), organization_id=org.id, name="U Rev")
    db_session.add(unidad)
    db_session.flush()

    team = _make_team(db_session, test_account_data.id, sharer.id)
    m_sharer = _make_member(db_session, team.id, sharer.id, role=TeamRole.OWNER)
    _make_member(db_session, team.id, vigente.id)
    _make_member(db_session, team.id, vencido.id, expires_at=now - timedelta(minutes=5))
    _make_member(
        db_session,
        team.id,
        terminado.id,
        ended_at=utcnow() - timedelta(minutes=5),
        ended_reason=MembershipEndReason.REMOVED.value,
    )
    _make_share(db_session, team.id, m_sharer.id, unidad.id, sharer.id)
    db_session.commit()

    conn = db_session.connection()
    # Revocación (solo_vigentes=False): usa not_ended_filter -> incluye vencido, excluye terminado.
    assert viewers_del_share(conn, team.id, m_sharer.id, now=now) == {
        vigente.id,
        vencido.id,
    }
    # Reescritura (solo_vigentes=True): usa active_member_filter -> solo vigente.
    assert viewers_del_share(
        conn, team.id, m_sharer.id, solo_vigentes=True, now=now
    ) == {vigente.id}
    ventanas = ventanas_compartidas_de(conn, {(team.id, m_sharer.id)}, now=now)
    assert set(ventanas) == {vigente.id}


# --- team_service: GET /members, GET /teams, último OWNER, PATCH, invites ---


def test_get_members_y_list_teams_solo_muestran_vigentes(
    authenticated_client,
    db_session,
    test_organization_data,
    test_user_data,
    mock_kafka_producer,
):
    org = test_organization_data
    activo = _make_user(db_session, org.id, "m_activo")
    terminado = _make_user(db_session, org.id, "m_terminado")
    vencido = _make_user(db_session, org.id, "m_vencido")

    team = _make_team(db_session, org.account_id, test_user_data.id)
    _make_member(db_session, team.id, test_user_data.id, role=TeamRole.OWNER)
    _make_member(db_session, team.id, activo.id)
    _make_member(
        db_session,
        team.id,
        terminado.id,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.LEFT.value,
    )
    _make_member(
        db_session,
        team.id,
        vencido.id,
        expires_at=utcnow() - timedelta(minutes=1),
    )
    db_session.commit()

    # GET /members solo devuelve los 2 vigentes.
    _act_as(test_user_data)
    res = authenticated_client.get(f"/api/v1/teams/{team.id}/members")
    assert res.status_code == status.HTTP_200_OK
    ids = {m["user_id"] for m in res.json()["data"]}
    assert ids == {str(test_user_data.id), str(activo.id)}

    # GET /teams cuenta solo los 2 vigentes.
    res_teams = authenticated_client.get("/api/v1/teams")
    assert res_teams.status_code == status.HTTP_200_OK
    row = next(t for t in res_teams.json()["data"] if t["id"] == str(team.id))
    assert row["member_count"] == 2

    # Terminado no ve el team ni puede listar miembros (403).
    _act_as(terminado)
    assert authenticated_client.get("/api/v1/teams").json()["data"] == []
    res_term = authenticated_client.get(f"/api/v1/teams/{team.id}/members")
    assert res_term.status_code == status.HTTP_403_FORBIDDEN

    # Vencido tampoco ve el team y recibe 403 MEMBERSHIP_EXPIRED en /members.
    _act_as(vencido)
    assert authenticated_client.get("/api/v1/teams").json()["data"] == []
    res_exp = authenticated_client.get(f"/api/v1/teams/{team.id}/members")
    assert res_exp.status_code == status.HTTP_403_FORBIDDEN
    assert res_exp.json()["detail"] == MEMBERSHIP_EXPIRED


def test_ultimo_owner_ignora_owners_terminados_y_vencidos(
    db_session, test_organization_data, test_user_data
):
    org = test_organization_data
    owner_terminado = _make_user(db_session, org.id, "owner_term")
    owner_vencido = _make_user(db_session, org.id, "owner_venc")

    team = _make_team(db_session, org.account_id, test_user_data.id)
    owner_activo = _make_member(
        db_session, team.id, test_user_data.id, role=TeamRole.OWNER
    )
    _make_member(
        db_session,
        team.id,
        owner_terminado.id,
        role=TeamRole.OWNER,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.REMOVED.value,
    )
    _make_member(
        db_session,
        team.id,
        owner_vencido.id,
        role=TeamRole.OWNER,
        expires_at=utcnow() - timedelta(minutes=1),
    )
    db_session.commit()

    # No se puede degradar ni remover al único OWNER vigente.
    with pytest.raises(HTTPException) as exc_upd:
        TeamService.update_member(
            db_session,
            owner_activo,
            TeamMemberUpdate(role=TeamRole.ADMIN),
            TeamRole.OWNER,
        )
    assert exc_upd.value.status_code == status.HTTP_400_BAD_REQUEST

    with pytest.raises(HTTPException) as exc_rem:
        TeamService.remove_member(
            db_session, owner_activo, test_user_data.id, TeamRole.OWNER
        )
    assert exc_rem.value.status_code == status.HTTP_400_BAD_REQUEST


def test_patch_y_accept_invite_usan_not_ended_filter(
    authenticated_client,
    db_session,
    test_organization_data,
    test_user_data,
    mock_kafka_producer,
):
    org = test_organization_data
    ex_miembro = _make_user(db_session, org.id, "ex_miembro")
    vencido = _make_user(db_session, org.id, "vencido_inv")

    team = _make_team(db_session, org.account_id, test_user_data.id)
    _make_member(db_session, team.id, test_user_data.id, role=TeamRole.OWNER)
    m_terminado = _make_member(
        db_session,
        team.id,
        ex_miembro.id,
        ended_at=utcnow() - timedelta(minutes=2),
        ended_reason=MembershipEndReason.LEFT.value,
    )
    m_vencido = _make_member(
        db_session,
        team.id,
        vencido.id,
        expires_at=utcnow() - timedelta(minutes=2),
    )
    db_session.commit()

    # PATCH sobre membresía terminada -> 404 (not_ended_filter).
    _act_as(test_user_data)
    res_patch = authenticated_client.patch(
        f"/api/v1/teams/{team.id}/members/{m_terminado.id}",
        json={"role": "ADMIN"},
    )
    assert res_patch.status_code == status.HTTP_404_NOT_FOUND

    # Crear invitación multi-uso.
    res_inv = authenticated_client.post(
        f"/api/v1/teams/{team.id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": "MEMBER",
            "expires_at": (utcnow() + timedelta(days=1)).isoformat() + "Z",
            "max_uses": 5,
        },
    )
    assert res_inv.status_code == status.HTTP_201_CREATED
    token = res_inv.json()["data"]["token"]

    # Ex-miembro (terminado) SÍ puede volver a aceptar invitación (not_ended_filter no lo bloquea).
    _act_as(ex_miembro)
    res_rejoin = authenticated_client.post(f"/api/v1/invites/{token}/accept")
    assert res_rejoin.status_code == status.HTTP_201_CREATED

    # Membresía vencida pero no terminada es encontrada por not_ended_filter,
    # se termina con `membership_expired` y se crea una fila nueva (T7).
    _act_as(vencido)
    res_venc = authenticated_client.post(f"/api/v1/invites/{token}/accept")
    assert res_venc.status_code == status.HTTP_201_CREATED
    assert res_venc.json()["data"]["member_id"] != str(m_vencido.id)
    db_session.refresh(m_vencido)
    assert m_vencido.ended_at is not None
    assert m_vencido.ended_reason == MembershipEndReason.MEMBERSHIP_EXPIRED.value


# --- team_share_service: _live_shares, create/update_share, shareable-units ---


def test_team_share_service_exige_membresia_activa(
    db_session, test_organization_data, test_user_data
):
    org = test_organization_data
    ex_owner = _make_user(
        db_session, org.id, "ex_owner", org_role=OrganizationRole.OWNER
    )
    unidad = Unit(id=uuid4(), organization_id=org.id, name="Camion ExOwner")
    db_session.add(unidad)
    db_session.flush()

    team = _make_team(db_session, org.account_id, test_user_data.id)
    m_active = _make_member(db_session, team.id, test_user_data.id, role=TeamRole.OWNER)
    m_ended = _make_member(
        db_session,
        team.id,
        ex_owner.id,
        role=TeamRole.OWNER,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.REMOVED.value,
    )
    share_ended = _make_share(db_session, team.id, m_ended.id, unidad.id, ex_owner.id)
    db_session.commit()

    # _live_shares y list_shares excluyen shares de miembros terminados.
    assert TeamShareService._live_shares(db_session, team.id, m_ended.id).all() == []
    assert TeamShareService.list_shares(db_session, team.id) == []

    # list_shareable_units devuelve vacío para miembro terminado, y SÍ ofrece la
    # unidad al otro owner activo porque el share anterior es de un miembro terminado.
    assert TeamShareService.list_shareable_units(db_session, team, ex_owner) == []
    shareables_activo = [
        u.id
        for u, _ in TeamShareService.list_shareable_units(
            db_session, team, test_user_data
        )
    ]
    assert unidad.id in shareables_activo

    # create_share y update_share rechazan al actor terminado aunque se llame al servicio directo.
    with pytest.raises(HTTPException) as exc_create:
        TeamShareService.create_share(
            db_session,
            team,
            m_ended,
            TeamShareCreate(source_type=ShareSourceType.NONE),
            ex_owner,
        )
    assert exc_create.value.status_code == status.HTTP_403_FORBIDDEN

    share_active = _make_share(
        db_session, team.id, m_active.id, unidad.id, test_user_data.id
    )
    db_session.commit()
    with pytest.raises(HTTPException) as exc_update:
        TeamShareService.update_share(
            db_session,
            team,
            share_active,
            TeamShareUpdate(status=ShareStatus.PAUSED),
            ex_owner,
            m_ended,
        )
    assert exc_update.value.status_code == status.HTTP_403_FORBIDDEN
    assert share_ended.id != share_active.id


# --- internal/teams.py y emergency_event_service.py ---


def test_internal_team_snapshot_solo_incluye_miembros_vigentes(
    db_session, test_organization_data, test_user_data
):
    org = test_organization_data
    terminado = _make_user(db_session, org.id, "snap_term")
    vencido = _make_user(db_session, org.id, "snap_venc")

    team = _make_team(db_session, org.account_id, test_user_data.id)
    _make_member(db_session, team.id, test_user_data.id, role=TeamRole.OWNER)
    _make_member(
        db_session,
        team.id,
        terminado.id,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.USER_REMOVED.value,
    )
    _make_member(
        db_session,
        team.id,
        vencido.id,
        expires_at=utcnow() - timedelta(minutes=1),
    )
    db_session.commit()

    snapshot = _build_team_snapshot(db_session, team)
    assert [m["user_id"] for m in snapshot["members"]] == [str(test_user_data.id)]


def test_emergency_event_service_rechaza_membresia_terminada_y_vencida(
    db_session, test_organization_data, test_user_data
):
    org = test_organization_data
    terminado = _make_user(db_session, org.id, "em_term")
    vencido = _make_user(db_session, org.id, "em_venc")

    team = _make_team(db_session, org.account_id, test_user_data.id)
    _make_member(db_session, team.id, test_user_data.id, role=TeamRole.OWNER)
    _make_member(
        db_session,
        team.id,
        terminado.id,
        ended_at=utcnow() - timedelta(minutes=1),
        ended_reason=MembershipEndReason.REMOVED.value,
    )
    _make_member(
        db_session,
        team.id,
        vencido.id,
        expires_at=utcnow() - timedelta(minutes=1),
    )
    db_session.commit()

    payload = EmergencyEventCreate(emergency_type=EmergencyType.SOS)
    for usuario in (terminado, vencido):
        with pytest.raises(HTTPException) as exc:
            EmergencyEventService.create_event(db_session, team, payload, usuario)
        assert exc.value.status_code == status.HTTP_403_FORBIDDEN
