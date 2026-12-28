"""`TeamService.purge_team` — NEXUS-S3-05b2 T2.

Depurar un team deja solo a sus OWNER:
- termina con `end_membership(..., TEAM_PURGED)` toda membresía no terminada
  que no es OWNER (también las vencidas por reloj);
- revoca todos los shares vivos del team (`active` y `paused`), también los de
  los OWNER;
- desactiva las invitaciones activas;
- un solo `flush`, sin `commit`, sin DELETE y sin tocar Valkey antes del commit
  (inv-aa3bb2c7, inv-3f617d0b);
- es idempotente y nunca toca un team de otra marca (inv-92f86dc3).
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from app.api.deps import get_current_user_full
from app.main import app as fastapi_app
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import (
    MembershipEndReason,
    Team,
    TeamInvite,
    TeamMember,
    TeamShare,
)
from app.schemas.team import ShareStatus, TeamRole, TeamStatus
from app.services import session_revocation
from app.services.scope_store import ScopePurpose
from app.services.team_service import TeamService
from tests import test_session_revocation_viewers as _viewers
from tests.test_session_revocation_members import (  # noqa: F401
    StoreEspia,
    _limpiar_info,
    mock_kafka_producer,
    sin_esperas,
)

escena = _viewers.escena
NOW = _viewers.NOW


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


def _invite(db, team_id, user_id, *, activa=True) -> TeamInvite:
    invite = TeamInvite(
        id=uuid4(),
        team_id=team_id,
        created_by_user_id=user_id,
        invite_method="link",
        invited_role=TeamRole.MEMBER.value,
        token_hash=uuid4().hex,
        expires_at=NOW + timedelta(days=1),
        is_active=activa,
    )
    db.add(invite)
    return invite


@pytest.fixture
def team_poblado(db_session, escena):
    """Añade a la escena un share pausado del MEMBER, un share revocado,
    invitaciones (una activa, una inactiva) y una invitación y un share
    activos en el team de la otra marca."""
    db = db_session
    team_id = escena["team"].id
    m_viewer = (
        db.query(TeamMember)
        .filter(
            TeamMember.team_id == team_id,
            TeamMember.user_id == escena["viewer"].id,
        )
        .one()
    )
    share_pausado = TeamShare(
        id=uuid4(),
        team_id=team_id,
        member_id=m_viewer.id,
        source_type="none",
        status=ShareStatus.PAUSED.value,
    )
    share_revocado = TeamShare(
        id=uuid4(),
        team_id=team_id,
        member_id=m_viewer.id,
        source_type="none",
        status=ShareStatus.REVOKED.value,
        updated_at=NOW - timedelta(days=3),
    )
    share_ajeno = TeamShare(
        id=uuid4(),
        team_id=escena["team_ajeno"].id,
        member_id=escena["m_ajeno"].id,
        source_type="none",
        status=ShareStatus.ACTIVE.value,
    )
    db.add_all([share_pausado, share_revocado, share_ajeno])
    invite_activa = _invite(db, team_id, escena["sharer"].id)
    invite_inactiva = _invite(db, team_id, escena["sharer"].id, activa=False)
    invite_ajena = _invite(db, escena["team_ajeno"].id, escena["ajeno"].id)
    db.commit()
    _limpiar_info(db)
    return {
        "share_pausado": share_pausado,
        "share_revocado": share_revocado,
        "share_ajeno": share_ajeno,
        "invite_activa": invite_activa,
        "invite_inactiva": invite_inactiva,
        "invite_ajena": invite_ajena,
    }


def _miembros(db, team_id):
    # Historial completo (incluye terminadas): este test vigila que no se borren.
    return (
        db.execute(select(TeamMember).where(TeamMember.team_id == team_id))
        .scalars()
        .all()
    )


def _conteos(db):
    return (
        db.scalar(select(func.count()).select_from(TeamMember)),
        db.scalar(select(func.count()).select_from(TeamShare)),
        db.scalar(select(func.count()).select_from(TeamInvite)),
    )


def _filas_outbox(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _contar_flushes(db):
    flushes = []

    @event.listens_for(db, "after_flush")
    def _contar(session, ctx):
        flushes.append(1)

    return flushes, _contar


def test_purge_deja_solo_owners_revoca_shares_e_invites_en_un_flush_sin_commit(
    db_session, escena, team_poblado, espia
):
    db = db_session
    team = escena["team"]
    conteos_antes = _conteos(db)
    revocado_updated_at = team_poblado["share_revocado"].updated_at

    flushes, oyente = _contar_flushes(db)
    try:
        TeamService.purge_team(db, team, actor_id=escena["sharer"].id)
    finally:
        event.remove(db, "after_flush", oyente)

    assert len(flushes) == 1
    # Sin commit: nada llega a Valkey todavía (inv-3f617d0b).
    assert espia.revocadas == []

    miembros = {m.user_id: m for m in _miembros(db, team.id)}
    owner = miembros[escena["sharer"].id]
    assert owner.role == TeamRole.OWNER.value
    assert owner.ended_at is None and owner.ended_reason is None
    for uid in (escena["viewer"].id, escena["vencido"].id):
        assert miembros[uid].ended_at is not None
        assert miembros[uid].ended_reason == MembershipEndReason.TEAM_PURGED.value

    shares = (
        db.execute(select(TeamShare).where(TeamShare.team_id == team.id))
        .scalars()
        .all()
    )
    assert shares and all(s.status == ShareStatus.REVOKED.value for s in shares)
    # El share del OWNER también se revoca.
    assert db.get(TeamShare, escena["share"].id).status == ShareStatus.REVOKED.value
    # Un share ya revocado no se toca.
    assert team_poblado["share_revocado"].updated_at == revocado_updated_at

    assert team_poblado["invite_activa"].is_active is False
    assert team_poblado["invite_inactiva"].is_active is False

    # Otra marca intacta (inv-92f86dc3).
    assert team_poblado["share_ajeno"].status == ShareStatus.ACTIVE.value
    assert team_poblado["invite_ajena"].is_active is True
    assert db.get(TeamMember, escena["m_ajeno"].id).ended_at is None

    # Nada se borra (inv-aa3bb2c7).
    assert _conteos(db) == conteos_antes

    # Outbox dentro de la transacción, nunca de la otra marca.
    filas = {(f.viewer_user_id, f.reason) for f in _filas_outbox(db)}
    assert (escena["viewer"].id, "membership_ended") in filas
    assert (escena["vencido"].id, "membership_ended") in filas
    assert escena["ajeno"].id not in {v for v, _ in filas}
    assert escena["sharer"].id not in {v for v, r in filas if r == "membership_ended"}

    # No hizo commit: el rollback deshace todo.
    db.rollback()
    db.expire_all()
    assert db.get(TeamMember, miembros[escena["viewer"].id].id).ended_at is None
    assert db.get(TeamShare, escena["share"].id).status == ShareStatus.ACTIVE.value
    assert db.get(TeamInvite, team_poblado["invite_activa"].id).is_active is True
    assert _filas_outbox(db) == []
    assert espia.revocadas == []


def test_purge_y_commit_revoca_tras_el_commit_y_vacia_el_outbox(
    db_session, escena, team_poblado, espia
):
    db = db_session
    TeamService.purge_team(db, escena["team"])
    db.commit()

    revocados = {v for v, p, _ in espia.revocadas if p == ScopePurpose.SESSION}
    assert escena["viewer"].id in revocados
    assert escena["vencido"].id in revocados
    assert escena["ajeno"].id not in revocados
    assert _filas_outbox(db) == []


def test_purge_es_idempotente(db_session, escena, team_poblado, espia):
    db = db_session
    TeamService.purge_team(db, escena["team"])
    db.commit()
    db.expire_all()
    estado = {
        m.id: (m.ended_at, m.ended_reason) for m in _miembros(db, escena["team"].id)
    }
    conteos = _conteos(db)
    espia.revocadas.clear()

    TeamService.purge_team(db, escena["team"])
    assert _filas_outbox(db) == []
    db.commit()
    db.expire_all()

    assert {
        m.id: (m.ended_at, m.ended_reason) for m in _miembros(db, escena["team"].id)
    } == estado
    assert _conteos(db) == conteos
    assert espia.revocadas == []


# ── Endpoints, uno por camino — NEXUS-S3-05b2 T8 ──────────────────────────
#
# Cada camino entra por HTTP como el OWNER (`sharer`) de la escena, con un
# ADMIN añadido. Valkey cae a propósito: así las filas que la transacción
# insertó en `revocation_outbox` siguen ahí tras el commit y se pueden ver
# (con Valkey vivo el after_commit las vacía; eso lo cubre el test de arriba).


class _ValkeyCaido:
    def revoke_all_for_subject(self, *_a, **_k):
        raise ConnectionError("valkey caído")

    def rewrite_shared_windows(self, *_a, **_k):
        raise ConnectionError("valkey caído")


@pytest.fixture
def valkey_caido(sin_esperas):  # noqa: F811
    session_revocation.usar_store(lambda: _ValkeyCaido())
    yield
    session_revocation.usar_store(None)


def _como(user):
    fastapi_app.dependency_overrides[get_current_user_full] = lambda: user


def _utc_ahora():
    return datetime.now(timezone.utc)


def _poner(db, team, **campos):
    for campo, valor in campos.items():
        setattr(team, campo, valor)
    db.commit()
    _limpiar_info(db)


def _foto(db, team_id):
    """Estado comparable del team: membresías, shares, invitaciones."""
    db.expire_all()
    return (
        sorted((str(m.id), m.ended_at, m.ended_reason) for m in _miembros(db, team_id)),
        sorted(
            (str(s.id), s.status)
            for s in db.execute(select(TeamShare).where(TeamShare.team_id == team_id))
            .scalars()
            .all()
        ),
        sorted(
            (str(i.id), i.is_active)
            for i in db.execute(select(TeamInvite).where(TeamInvite.team_id == team_id))
            .scalars()
            .all()
        ),
    )


def _assert_depurado(db, escena, team_poblado, conteos_antes, admin):
    db.expire_all()
    team_id = escena["team"].id
    miembros = {m.user_id: m for m in _miembros(db, team_id)}

    # Solo el OWNER sigue; las demás membresías se terminan, no se borran.
    owner = miembros[escena["sharer"].id]
    assert owner.role == TeamRole.OWNER.value and owner.ended_at is None
    for uid in (escena["viewer"].id, escena["vencido"].id, admin.id):
        assert miembros[uid].ended_at is not None
        assert miembros[uid].ended_reason == MembershipEndReason.TEAM_PURGED.value
    assert _conteos(db) == conteos_antes

    # Ningún share vivo, tampoco el del OWNER.
    vivos = db.scalar(
        select(func.count())
        .select_from(TeamShare)
        .where(
            TeamShare.team_id == team_id,
            TeamShare.status != ShareStatus.REVOKED.value,
        )
    )
    assert vivos == 0

    # Ninguna invitación activa.
    activas = db.scalar(
        select(func.count())
        .select_from(TeamInvite)
        .where(TeamInvite.team_id == team_id, TeamInvite.is_active.is_(True))
    )
    assert activas == 0

    # Filas del outbox presentes tras el commit (Valkey caído), sin la otra marca.
    filas = {(f.viewer_user_id, f.reason) for f in _filas_outbox(db)}
    for uid in (escena["viewer"].id, escena["vencido"].id, admin.id):
        assert (uid, "membership_ended") in filas
    assert escena["ajeno"].id not in {v for v, _ in filas}

    # Otra marca intacta (inv-92f86dc3).
    assert db.get(TeamShare, team_poblado["share_ajeno"].id).status == (
        ShareStatus.ACTIVE.value
    )
    assert db.get(TeamInvite, team_poblado["invite_ajena"].id).is_active is True
    assert db.get(TeamMember, escena["m_ajeno"].id).ended_at is None


@pytest.fixture
def escena_http(
    authenticated_client, db_session, escena, team_poblado, valkey_caido
):  # noqa: F811
    """Escena con un ADMIN de la misma marca; las peticiones van como OWNER."""
    db = db_session
    admin = _viewers._user(db, escena["sharer"].default_organization_id, "admin")
    _viewers._member(db, escena["team"].id, admin.id, role=TeamRole.ADMIN.value)
    # La escena guarda `type="family"`; la respuesta de PATCH lo valida contra
    # `TeamType`, que usa mayúsculas.
    escena["team"].type = "FAMILY"
    db.commit()
    _limpiar_info(db)
    _como(escena["sharer"])
    return {"client": authenticated_client, "admin": admin}


def _url(escena, sufijo=""):
    return f"/api/v1/teams/{escena['team'].id}{sufijo}"


def test_endpoint_suspend_owner_depura(
    db_session, escena, team_poblado, escena_http, mock_kafka_producer  # noqa: F811
):
    conteos = _conteos(db_session)
    res = escena_http["client"].post(_url(escena, "/suspend"))
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == TeamStatus.SUSPENDED.value
    _assert_depurado(db_session, escena, team_poblado, conteos, escena_http["admin"])


def test_endpoint_suspend_admin_recibe_403_y_nada_cambia(
    db_session, escena, team_poblado, escena_http, mock_kafka_producer  # noqa: F811
):
    antes = _foto(db_session, escena["team"].id)
    conteos = _conteos(db_session)
    _como(escena_http["admin"])

    res = escena_http["client"].post(_url(escena, "/suspend"))

    assert res.status_code == 403
    assert res.json()["detail"] == "Solo el OWNER puede suspender el team"
    assert db_session.get(Team, escena["team"].id).status == TeamStatus.ACTIVE.value
    assert _foto(db_session, escena["team"].id) == antes
    assert _conteos(db_session) == conteos
    assert _filas_outbox(db_session) == []
    mock_kafka_producer.publish_team_event.assert_not_called()


def test_endpoint_expire_depura(
    db_session, escena, team_poblado, escena_http, mock_kafka_producer  # noqa: F811
):
    _poner(db_session, escena["team"], expires_at=_utc_ahora() - timedelta(days=1))
    conteos = _conteos(db_session)
    res = escena_http["client"].post(_url(escena, "/expire"))
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == TeamStatus.EXPIRED.value
    _assert_depurado(db_session, escena, team_poblado, conteos, escena_http["admin"])


def test_endpoint_delete_depura(
    db_session, escena, team_poblado, escena_http, mock_kafka_producer  # noqa: F811
):
    conteos = _conteos(db_session)
    res = escena_http["client"].delete(_url(escena))
    assert res.status_code == 204, res.text
    assert db_session.get(Team, escena["team"].id).status == TeamStatus.DELETED.value
    _assert_depurado(db_session, escena, team_poblado, conteos, escena_http["admin"])


@pytest.mark.parametrize("status_previo", [TeamStatus.EXPIRED, TeamStatus.SUSPENDED])
def test_endpoint_activate_team_vencido_depura_y_revive_solo_con_owner(
    db_session,
    escena,
    team_poblado,
    escena_http,
    mock_kafka_producer,  # noqa: F811
    status_previo,
):
    _poner(
        db_session,
        escena["team"],
        status=status_previo.value,
        expires_at=_utc_ahora() - timedelta(days=1),
    )
    conteos = _conteos(db_session)
    nueva = _utc_ahora() + timedelta(days=30)

    res = escena_http["client"].post(
        _url(escena, "/activate"), json={"expires_at": nueva.isoformat()}
    )

    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == TeamStatus.ACTIVE.value
    _assert_depurado(db_session, escena, team_poblado, conteos, escena_http["admin"])


def test_endpoint_patch_team_vencido_depura_y_revive(
    db_session, escena, team_poblado, escena_http, mock_kafka_producer  # noqa: F811
):
    _poner(
        db_session,
        escena["team"],
        status=TeamStatus.EXPIRED.value,
        expires_at=_utc_ahora() - timedelta(days=1),
    )
    conteos = _conteos(db_session)
    nueva = _utc_ahora() + timedelta(days=30)

    res = escena_http["client"].patch(
        _url(escena), json={"expires_at": nueva.isoformat()}
    )

    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == TeamStatus.ACTIVE.value
    _assert_depurado(db_session, escena, team_poblado, conteos, escena_http["admin"])


def test_endpoint_patch_extender_team_vigente_no_depura(
    db_session, escena, team_poblado, escena_http, mock_kafka_producer  # noqa: F811
):
    # Poner la primera fecha ya es acortar (NULL → fecha, T6) y deja sus filas;
    # lo que se mide es que alargarla después no añade ninguna.
    _poner(db_session, escena["team"], expires_at=_utc_ahora() + timedelta(days=10))
    antes = _foto(db_session, escena["team"].id)
    conteos = _conteos(db_session)
    outbox_antes = {f.id for f in _filas_outbox(db_session)}

    res = escena_http["client"].patch(
        _url(escena),
        json={"expires_at": (_utc_ahora() + timedelta(days=60)).isoformat()},
    )

    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == TeamStatus.ACTIVE.value
    # Alargar no termina membresías, no revoca shares ni invitaciones ni encola.
    assert _foto(db_session, escena["team"].id) == antes
    assert _conteos(db_session) == conteos
    assert {f.id for f in _filas_outbox(db_session)} == outbox_antes
