"""Revivir un team vencido o suspendido lo depura antes — NEXUS-S3-05b2 T4.

`TeamService.activate_team` depura (`purge_team`) siempre que el team no esté
ACTIVE (SUSPENDED o EXPIRED) o esté vencido por reloj; `update_team` depura si
el team está vencido (`_team_vencido`) y el payload trae `expires_at`. En ambos
casos la depuración va antes de aplicar la fecha o el status, en el mismo
commit: el team revive solo con sus OWNER. Un team vigente que se extiende no
depura nada, y PATCH nunca levanta una suspensión.
"""

from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import MembershipEndReason, Team, TeamMember, TeamShare
from app.schemas.team import ShareStatus, TeamRole, TeamStatus, TeamUpdate
from app.services import session_revocation
from app.services.team_service import TeamService, _team_vencido
from app.utils.datetime import as_naive_utc, utcnow
from tests import test_session_revocation_viewers as _viewers
from tests import test_team_purge as _purge
from tests.test_session_revocation_members import (  # noqa: F401
    StoreEspia,
    _limpiar_info,
    mock_kafka_producer,
    sin_esperas,
)

escena = _viewers.escena
team_poblado = _purge.team_poblado
NOW = _viewers.NOW


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture(autouse=True)
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


def _poner(db, team, *, status=None, expires_at="igual"):
    if status is not None:
        team.status = status.value
    if expires_at != "igual":
        team.expires_at = expires_at
    db.commit()
    _limpiar_info(db)


def _futuro(dias=30):
    return utcnow() + timedelta(days=dias)


def _conteos(db):
    return (
        db.scalar(select(func.count()).select_from(TeamMember)),
        db.scalar(select(func.count()).select_from(TeamShare)),
    )


def _miembros(db, team_id):
    return {
        m.user_id: m
        for m in db.execute(select(TeamMember).where(TeamMember.team_id == team_id))
        .scalars()
        .all()
    }


def _assert_depurado(db, escena, team_poblado):
    db.expire_all()
    miembros = _miembros(db, escena["team"].id)
    owner = miembros[escena["sharer"].id]
    assert owner.role == TeamRole.OWNER.value and owner.ended_at is None
    for uid in (escena["viewer"].id, escena["vencido"].id):
        assert miembros[uid].ended_reason == MembershipEndReason.TEAM_PURGED.value
    vigentes = [m for m in miembros.values() if m.ended_at is None]
    assert all(m.role == TeamRole.OWNER.value for m in vigentes)

    shares = (
        db.execute(select(TeamShare).where(TeamShare.team_id == escena["team"].id))
        .scalars()
        .all()
    )
    assert shares and all(s.status == ShareStatus.REVOKED.value for s in shares)
    assert team_poblado["invite_activa"].is_active is False

    # Otra marca intacta (inv-92f86dc3).
    assert team_poblado["share_ajeno"].status == ShareStatus.ACTIVE.value
    assert team_poblado["invite_ajena"].is_active is True
    assert db.get(TeamMember, escena["m_ajeno"].id).ended_at is None


def _assert_intacto(db, escena):
    db.expire_all()
    assert db.get(TeamShare, escena["share"].id).status == ShareStatus.ACTIVE.value
    assert (
        db.scalar(
            select(func.count())
            .select_from(TeamMember)
            .where(
                TeamMember.team_id == escena["team"].id,
                TeamMember.ended_at.is_not(None),
            )
        )
        == 0
    )
    assert db.execute(select(RevocationOutbox)).scalars().all() == []


# ── _team_vencido ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status,delta,esperado",
    [
        (TeamStatus.EXPIRED, None, True),
        (TeamStatus.EXPIRED, timedelta(days=1), True),
        (TeamStatus.ACTIVE, -timedelta(seconds=1), True),
        (TeamStatus.SUSPENDED, -timedelta(days=1), True),
        (TeamStatus.ACTIVE, None, False),
        (TeamStatus.ACTIVE, timedelta(days=1), False),
        (TeamStatus.SUSPENDED, timedelta(days=1), False),
    ],
)
def test_team_vencido(status, delta, esperado):
    now = utcnow()
    team = Team(status=status.value, expires_at=None if delta is None else now + delta)
    assert _team_vencido(team, now) is esperado


def test_team_vencido_instante_exacto_cuenta_como_vencido():
    now = utcnow()
    assert _team_vencido(Team(status="ACTIVE", expires_at=now), now) is True


# ── activate_team ──────────────────────────────────────────────────────────


def test_activate_suspendido_revive_solo_con_owner(
    db_session, escena, team_poblado, espia
):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.SUSPENDED)
    conteos = _conteos(db)

    TeamService.activate_team(db, team, actor_id=escena["sharer"].id)

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_depurado(db, escena, team_poblado)
    assert _conteos(db) == conteos
    revocados = {v for v, _p, _ in espia.revocadas}
    assert {escena["viewer"].id, escena["vencido"].id} <= revocados
    assert escena["ajeno"].id not in revocados
    # El after_commit vació lo que insertó la transacción.
    assert db.execute(select(RevocationOutbox)).scalars().all() == []


def test_activate_expirado_depura_antes_de_aplicar_la_fecha(
    db_session, escena, team_poblado
):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.EXPIRED, expires_at=NOW - timedelta(days=1))
    nueva = _futuro()

    TeamService.activate_team(db, team, nueva, actor_id=escena["sharer"].id)

    db.expire_all()
    revivido = db.get(Team, team.id)
    assert revivido.status == TeamStatus.ACTIVE.value
    assert as_naive_utc(revivido.expires_at) == as_naive_utc(nueva)
    _assert_depurado(db, escena, team_poblado)


def test_activate_suspendido_vencido_por_reloj_depura(db_session, escena, team_poblado):
    """Venció por reloj estando suspendido: también revive solo con OWNER."""
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.SUSPENDED, expires_at=NOW - timedelta(days=1))

    TeamService.activate_team(db, team, _futuro(), actor_id=escena["sharer"].id)

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_depurado(db, escena, team_poblado)


def test_activate_vencido_sin_fecha_nueva_no_depura(db_session, escena, team_poblado):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.EXPIRED, expires_at=NOW - timedelta(days=1))

    with pytest.raises(HTTPException) as exc:
        TeamService.activate_team(db, team, actor_id=escena["sharer"].id)
    assert exc.value.status_code == 400
    db.rollback()
    _assert_intacto(db, escena)


def test_activate_team_activo_y_vigente_no_depura(db_session, escena, team_poblado):
    db = db_session
    team = escena["team"]
    _poner(db, team, expires_at=_futuro(5))

    TeamService.activate_team(db, team, _futuro(60), actor_id=escena["sharer"].id)

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_intacto(db, escena)


def test_activate_es_idempotente_sobre_un_team_ya_depurado(
    db_session, escena, team_poblado
):
    db = db_session
    team = escena["team"]
    TeamService.suspend_team(db, team, actor_id=escena["sharer"].id)
    _limpiar_info(db)
    conteos = _conteos(db)
    outbox = db.scalar(select(func.count()).select_from(RevocationOutbox))

    TeamService.activate_team(db, team, actor_id=escena["sharer"].id)

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_depurado(db, escena, team_poblado)
    assert _conteos(db) == conteos
    assert db.scalar(select(func.count()).select_from(RevocationOutbox)) == outbox


# ── update_team (PATCH) ────────────────────────────────────────────────────


def test_patch_expirado_con_fecha_futura_depura_y_revive(
    db_session, escena, team_poblado
):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.EXPIRED, expires_at=NOW - timedelta(days=1))
    conteos = _conteos(db)

    TeamService.update_team(
        db, team, TeamUpdate(expires_at=_futuro()), actor_id=escena["sharer"].id
    )

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_depurado(db, escena, team_poblado)
    assert _conteos(db) == conteos


def test_patch_activo_vencido_por_reloj_depura(db_session, escena, team_poblado):
    db = db_session
    team = escena["team"]
    _poner(db, team, expires_at=NOW - timedelta(days=1))

    TeamService.update_team(
        db, team, TeamUpdate(expires_at=_futuro()), actor_id=escena["sharer"].id
    )

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_depurado(db, escena, team_poblado)


def test_patch_no_levanta_una_suspension(db_session, escena, team_poblado):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.SUSPENDED, expires_at=NOW - timedelta(days=1))
    nueva = _futuro()

    TeamService.update_team(
        db, team, TeamUpdate(expires_at=nueva), actor_id=escena["sharer"].id
    )

    db.expire_all()
    t = db.get(Team, team.id)
    assert t.status == TeamStatus.SUSPENDED.value
    assert as_naive_utc(t.expires_at) == as_naive_utc(nueva)
    _assert_depurado(db, escena, team_poblado)


def test_patch_expirado_con_fecha_pasada_depura_pero_no_revive(
    db_session, escena, team_poblado
):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.EXPIRED, expires_at=NOW - timedelta(days=2))

    TeamService.update_team(
        db,
        team,
        TeamUpdate(expires_at=NOW - timedelta(days=1)),
        actor_id=escena["sharer"].id,
    )

    assert db.get(Team, team.id).status == TeamStatus.EXPIRED.value
    _assert_depurado(db, escena, team_poblado)


def test_patch_extender_team_vigente_no_depura(db_session, escena, team_poblado):
    db = db_session
    team = escena["team"]
    _poner(db, team, expires_at=_futuro(5))

    TeamService.update_team(
        db, team, TeamUpdate(expires_at=_futuro(60)), actor_id=escena["sharer"].id
    )

    assert db.get(Team, team.id).status == TeamStatus.ACTIVE.value
    _assert_intacto(db, escena)


def test_patch_vencido_sin_expires_at_no_depura(db_session, escena, team_poblado):
    db = db_session
    team = escena["team"]
    _poner(db, team, status=TeamStatus.EXPIRED, expires_at=NOW - timedelta(days=1))

    TeamService.update_team(
        db, team, TeamUpdate(name="Otro nombre"), actor_id=escena["sharer"].id
    )

    db.expire_all()
    t = db.get(Team, team.id)
    assert t.status == TeamStatus.EXPIRED.value and t.name == "Otro nombre"
    _assert_intacto(db, escena)


# ── Endpoints ──────────────────────────────────────────────────────────────


def test_endpoint_activate_y_patch_reviven_un_team(
    authenticated_client, mock_kafka_producer  # noqa: F811
):
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "Ciclo", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    assert (
        authenticated_client.post(f"/api/v1/teams/{team_id}/suspend").status_code == 200
    )
    res = authenticated_client.post(f"/api/v1/teams/{team_id}/activate")
    assert res.status_code == 200 and res.json()["data"]["status"] == "ACTIVE"

    res = authenticated_client.patch(
        f"/api/v1/teams/{team_id}", json={"expires_at": _futuro().isoformat()}
    )
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "ACTIVE"
