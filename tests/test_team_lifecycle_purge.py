"""Suspender, vencer y borrar depuran el team — NEXUS-S3-05b2 T3.

`TeamService.suspend_team`, `expire_team` y `delete_team` llaman a
`purge_team` en la misma transacción, antes del único `commit` que cambia el
status. Cada camino:

- deja solo a los OWNER, revoca todos los shares y desactiva invitaciones;
- inserta filas en `revocation_outbox` dentro de la transacción (si Valkey
  cae, quedan pendientes; si responde, el after_commit las vacía);
- nunca llama a `ScopeStore` antes del commit ni borra filas
  (inv-3f617d0b, inv-aa3bb2c7);
- no toca la otra marca (inv-92f86dc3).

El endpoint DELETE publica `TEAM_DELETED` después del commit.
"""

import ast
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import event, func, select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import MembershipEndReason, Team, TeamMember, TeamShare
from app.schemas.team import ShareStatus, TeamRole, TeamStatus
from app.services import session_revocation
from app.services.scope_store import ScopePurpose
from app.services.team_service import TeamService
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


@pytest.fixture
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


class _Caido:
    def __init__(self):
        self.llamadas = 0

    def revoke_all_for_subject(self, *_a, **_k):
        self.llamadas += 1
        raise ConnectionError("valkey caído")


@pytest.fixture
def valkey_caido(sin_esperas):  # noqa: F811
    store = _Caido()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


def _vencer_reloj(db, team):
    team.expires_at = NOW - timedelta(days=1)
    db.commit()
    _limpiar_info(db)


def _suspender(db, team, actor):
    return TeamService.suspend_team(db, team, actor_id=actor)


def _expirar(db, team, actor):
    return TeamService.expire_team(db, team, actor_id=actor)


def _borrar(db, team, actor):
    TeamService.delete_team(db, team, actor_id=actor)
    return team


CAMINOS = {
    "suspend": (_suspender, TeamStatus.SUSPENDED),
    "expire": (_expirar, TeamStatus.EXPIRED),
    "delete": (_borrar, TeamStatus.DELETED),
}


def _conteos(db):
    return (
        db.scalar(select(func.count()).select_from(TeamMember)),
        db.scalar(select(func.count()).select_from(TeamShare)),
    )


def _filas_outbox(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _contar_commits(db):
    commits = []

    @event.listens_for(db, "after_commit")
    def _contar(session):
        commits.append(1)

    return commits, _contar


@pytest.mark.parametrize("camino", list(CAMINOS))
def test_camino_depura_y_deja_outbox_pendiente_si_valkey_cae(
    db_session, escena, team_poblado, valkey_caido, camino
):
    db = db_session
    team = escena["team"]
    if camino == "expire":
        _vencer_reloj(db, team)
    conteos_antes = _conteos(db)
    operar, status_final = CAMINOS[camino]

    commits, oyente = _contar_commits(db)
    try:
        operar(db, team, escena["sharer"].id)
    finally:
        event.remove(db, "after_commit", oyente)

    # Un único commit cambia el status y depura a la vez.
    assert len(commits) == 1
    db.expire_all()
    assert db.get(Team, team.id).status == status_final.value

    miembros = {
        m.user_id: m
        for m in db.execute(select(TeamMember).where(TeamMember.team_id == team.id))
        .scalars()
        .all()
    }
    owner = miembros[escena["sharer"].id]
    assert owner.role == TeamRole.OWNER.value and owner.ended_at is None
    for uid in (escena["viewer"].id, escena["vencido"].id):
        assert miembros[uid].ended_reason == MembershipEndReason.TEAM_PURGED.value
        assert miembros[uid].ended_at is not None

    shares = (
        db.execute(select(TeamShare).where(TeamShare.team_id == team.id))
        .scalars()
        .all()
    )
    assert shares and all(s.status == ShareStatus.REVOKED.value for s in shares)
    assert db.get(TeamShare, escena["share"].id).status == ShareStatus.REVOKED.value
    db.refresh(team_poblado["invite_activa"])
    assert team_poblado["invite_activa"].is_active is False

    # Otra marca intacta (inv-92f86dc3).
    db.refresh(team_poblado["share_ajeno"])
    db.refresh(team_poblado["invite_ajena"])
    assert team_poblado["share_ajeno"].status == ShareStatus.ACTIVE.value
    assert team_poblado["invite_ajena"].is_active is True
    assert db.get(TeamMember, escena["m_ajeno"].id).ended_at is None

    # Nada se borra (inv-aa3bb2c7).
    assert _conteos(db) == conteos_antes

    # Valkey caído: las filas de la transacción quedan pendientes en el outbox.
    filas = {(f.viewer_user_id, f.reason) for f in _filas_outbox(db)}
    assert (escena["viewer"].id, "membership_ended") in filas
    assert (escena["vencido"].id, "membership_ended") in filas
    assert escena["ajeno"].id not in {v for v, _ in filas}
    # Solo el after_commit intentó escribir en Valkey.
    assert valkey_caido.llamadas > 0


@pytest.mark.parametrize("camino", list(CAMINOS))
def test_camino_revoca_solo_tras_el_commit_y_vacia_outbox(
    db_session, escena, team_poblado, espia, monkeypatch, camino
):
    db = db_session
    team = escena["team"]
    if camino == "expire":
        _vencer_reloj(db, team)
    espia.revocadas.clear()
    operar, _ = CAMINOS[camino]

    # Antes del commit, el outbox tiene filas y Valkey no se ha tocado.
    vistos = {}
    commit_real = db.commit

    def _commit_espiado():
        vistos["outbox"] = len(_filas_outbox(db))
        vistos["revocadas"] = list(espia.revocadas)
        commit_real()

    monkeypatch.setattr(db, "commit", _commit_espiado)
    operar(db, team, escena["sharer"].id)
    monkeypatch.undo()

    assert vistos["outbox"] > 0
    assert vistos["revocadas"] == []

    revocados = {v for v, p, _ in espia.revocadas if p == ScopePurpose.SESSION}
    assert {escena["viewer"].id, escena["vencido"].id} <= revocados
    assert escena["ajeno"].id not in revocados
    assert _filas_outbox(db) == []


def test_validaciones_previas_no_depuran(db_session, escena, team_poblado, espia):
    """Si el cambio de status se rechaza, no se depura nada."""
    db = db_session
    team = escena["team"]
    # expire sobre un team vigente → 409, sin tocar membresías ni shares.
    with pytest.raises(HTTPException):
        TeamService.expire_team(db, team, actor_id=escena["sharer"].id)
    team.status = TeamStatus.SUSPENDED.value
    db.commit()
    _limpiar_info(db)
    # suspend sobre un team no activo → 400.
    with pytest.raises(HTTPException):
        TeamService.suspend_team(db, team, actor_id=escena["sharer"].id)
    db.rollback()
    db.expire_all()
    assert db.get(TeamShare, escena["share"].id).status == ShareStatus.ACTIVE.value
    assert (
        db.scalar(
            select(func.count())
            .select_from(TeamMember)
            .where(TeamMember.team_id == team.id, TeamMember.ended_at.is_not(None))
        )
        == 0
    )
    assert _filas_outbox(db) == []


def test_endpoint_delete_publica_team_deleted_tras_el_commit(
    authenticated_client, db_session, mock_kafka_producer  # noqa: F811
):
    res = authenticated_client.post(
        "/api/v1/teams", json={"name": "A Borrar", "type": "FAMILY"}
    )
    team_id = res.json()["data"]["id"]

    status_al_publicar = []

    def _publicar(*_a, **_k):
        # Lee el status confirmado desde una conexión que ve el commit.
        status_al_publicar.append(
            db_session.execute(select(Team.status).where(Team.id == team_id)).scalar()
        )
        return True

    mock_kafka_producer.publish_team_event.side_effect = _publicar
    response = authenticated_client.delete(f"/api/v1/teams/{team_id}")
    assert response.status_code == 204
    assert status_al_publicar == [TeamStatus.DELETED.value]


def test_endpoints_de_ciclo_de_vida_no_tocan_scope_store():
    """Ni `TeamService` ni el endpoint de teams importan Valkey/`ScopeStore`."""
    raiz = Path(__file__).resolve().parents[1] / "app"
    prohibidos = ("scope_store", "valkey", "redis")
    for ruta in (
        raiz / "services" / "team_service.py",
        raiz / "api" / "v1" / "endpoints" / "teams.py",
    ):
        arbol = ast.parse(ruta.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.ImportFrom):
                modulos = [nodo.module or ""]
            elif isinstance(nodo, ast.Import):
                modulos = [a.name for a in nodo.names]
            else:
                continue
            for modulo in modulos:
                assert not any(p in modulo.lower() for p in prohibidos), (
                    ruta.name,
                    modulo,
                )
