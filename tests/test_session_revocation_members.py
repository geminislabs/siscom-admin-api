"""Revocación de sesiones y outbox al terminar membresías de Teams — NEXUS-S3-05b1 T6.

Cubre:
- `before_flush` (`_anotar_shares`) captura `TeamMember.ended_at` pasando de
  `None` (o desconocido) a una fecha: anota `user_id` en `usuarios` e inserta
  en `revocation_outbox` una fila con `scope_ref=NULL` y
  `reason='membership_ended'` dentro de la misma transacción.
- Ninguna escritura en Valkey ocurre antes del commit (inv-3f617d0b); el
  rollback descarta las filas y `session.info`.
- `after_commit` reclama las filas del outbox con `vaciar_pendientes` (escribe
  `:revoked = 'membership_ended'` con `revoked_marker_ttl()` y borra la fila;
  si Valkey falla, reintenta, deja la fila pendiente, loguea
  `revocation_marker_failed` y emite la métrica).
- `TeamService.end_membership(db, member, reason, actor_id=None)`: pone
  `ended_at` (UTC naive) y `ended_reason`, revoca los shares vivos del miembro
  (`active` y `paused` → `revoked`), hace `flush` y no `commit`, es idempotente
  y nunca toca Valkey directamente.
- `TeamService.remove_member`: `left` si `member.user_id == actor_id`, `removed`
  en cualquier otro caso; la fila se conserva (nunca `db.delete`) y el endpoint
  `DELETE /api/v1/teams/{team_id}/members/{member_id}` responde 204.
"""

import ast
import logging
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import status
from sqlalchemy import select

from app.api.deps import get_current_user_full, get_team_rules_kafka_producer
from app.main import app as fastapi_app
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import MembershipEndReason, TeamMember, TeamShare
from app.schemas.team import ShareStatus, TeamRole
from app.services import session_revocation
from app.services.scope_store import (
    ScopePurpose,
    ScopeStore,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.services.session_revocation import (
    _OUTBOX_IDS,
    _OUTBOX_MEMBRESIAS,
    _USUARIOS,
    REINTENTOS_ESPERAS,
)
from app.services.team_service import TeamService
from app.utils.datetime import utcnow
from tests import test_session_revocation_viewers as _viewers
from tests.test_scope_store import INDEX_SECRET, FakeValkey

escena = _viewers.escena
NOW = _viewers.NOW


class StoreEspia:
    def __init__(self):
        self.revocadas = []

    def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
        self.revocadas.append((subject_id, purpose, mark_revoked))
        return []


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


@pytest.fixture
def sin_esperas(monkeypatch):
    esperas = []
    monkeypatch.setattr(session_revocation, "_dormir", esperas.append)
    return esperas


@pytest.fixture
def mock_kafka_producer():
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True
    fastapi_app.dependency_overrides[get_team_rules_kafka_producer] = (
        lambda: mock_producer
    )
    yield mock_producer
    fastapi_app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def _filas_outbox(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _limpiar_info(db):
    for clave in (_USUARIOS, _OUTBOX_IDS, _OUTBOX_MEMBRESIAS):
        db.info.pop(clave, None)


def _viewer_member(db, escena) -> TeamMember:
    m = (
        db.query(TeamMember)
        .filter(
            TeamMember.team_id == escena["team"].id,
            TeamMember.user_id == escena["viewer"].id,
        )
        .one()
    )
    db.refresh(m)
    _limpiar_info(db)
    return m


# ---------------------------------------------------------------------------
# 1. before_flush: captura de TeamMember.ended_at y outbox en la transacción
# ---------------------------------------------------------------------------


def test_before_flush_anota_usuario_y_encola_membership_ended(
    db_session, escena, espia
):
    miembro = _viewer_member(db_session, escena)

    miembro.ended_at = utcnow()
    miembro.ended_reason = MembershipEndReason.REMOVED.value
    db_session.flush()

    assert escena["viewer"].id in db_session.info.get(_USUARIOS, set())
    filas = _filas_outbox(db_session)
    assert len(filas) == 1
    assert filas[0].viewer_user_id == escena["viewer"].id
    assert filas[0].scope_ref is None
    assert filas[0].reason == "membership_ended"
    assert filas[0].attempts == 0
    assert filas[0].last_error is None
    assert filas[0].id in db_session.info.get(_OUTBOX_IDS, [])
    # Nada se escribe en Valkey antes del commit (inv-3f617d0b).
    assert espia.revocadas == []


def test_rollback_descarta_outbox_y_no_toca_valkey(db_session, escena, espia):
    miembro = _viewer_member(db_session, escena)

    miembro.ended_at = utcnow()
    miembro.ended_reason = MembershipEndReason.LEFT.value
    db_session.flush()
    assert len(_filas_outbox(db_session)) == 1

    db_session.rollback()

    assert _filas_outbox(db_session) == []
    assert _USUARIOS not in db_session.info
    assert _OUTBOX_IDS not in db_session.info
    assert _OUTBOX_MEMBRESIAS not in db_session.info
    assert espia.revocadas == []


def test_cambios_sin_terminar_membresia_no_encolan(db_session, escena, espia):
    miembro = _viewer_member(db_session, escena)
    # Con fecha previa, para que el cambio sea alargar: de NULL a una fecha
    # cuenta como acortar y revoca (NEXUS-S3-05b2, T7).
    miembro.expires_at = NOW + timedelta(days=5)
    db_session.commit()
    db_session.refresh(miembro)
    db_session.execute(RevocationOutbox.__table__.delete())
    _limpiar_info(db_session)
    espia.revocadas.clear()

    miembro.role = TeamRole.ADMIN.value
    miembro.expires_at = NOW + timedelta(days=10)
    db_session.flush()

    assert _filas_outbox(db_session) == []
    assert _USUARIOS not in db_session.info or not db_session.info[_USUARIOS]
    assert espia.revocadas == []


def test_segundo_flush_y_modificar_ya_terminada_no_duplican(db_session, escena, espia):
    miembro = _viewer_member(db_session, escena)

    miembro.ended_at = utcnow()
    miembro.ended_reason = MembershipEndReason.REMOVED.value
    db_session.flush()
    db_session.flush()
    assert len(_filas_outbox(db_session)) == 1

    db_session.commit()
    espia.revocadas.clear()

    # Tocar una membresía ya terminada no vuelve a encolar ni revocar.
    db_session.refresh(miembro)
    miembro.member_metadata = {"nota": "auditoria"}
    db_session.flush()
    assert _filas_outbox(db_session) == []
    db_session.commit()
    assert espia.revocadas == []


def test_atributo_ended_at_expirado_revoca_por_seguridad(db_session, escena, espia):
    miembro = _viewer_member(db_session, escena)
    db_session.expire(miembro, ["ended_at"])

    miembro.ended_at = utcnow()
    miembro.ended_reason = MembershipEndReason.USER_REMOVED.value
    db_session.flush()

    filas = _filas_outbox(db_session)
    assert [(f.viewer_user_id, f.reason) for f in filas] == [
        (escena["viewer"].id, "membership_ended")
    ]


# ---------------------------------------------------------------------------
# 2. after_commit: vaciado en Valkey, marca :revoked y fallo de Valkey
# ---------------------------------------------------------------------------


def test_after_commit_escribe_marca_membership_ended_y_borra_outbox(
    db_session, escena, monkeypatch
):
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    valkey = FakeValkey()
    store = ScopeStore(valkey)
    ref = uuid4()
    store.write_scope(
        ref,
        subject_id=escena["viewer"].id,
        devices={},
        units={},
        token_ttl_seconds=600,
    )
    dev_key, unit_key = scope_keys(ref)
    valkey.hashes[dev_key] = {"d": "{}"}
    valkey.hashes[unit_key] = {"u": "{}"}

    miembro = _viewer_member(db_session, escena)
    session_revocation.usar_store(lambda: store)
    try:
        miembro.ended_at = utcnow()
        miembro.ended_reason = MembershipEndReason.REMOVED.value
        db_session.flush()
        # Antes del commit, el alcance sigue intacto y sin marca :revoked.
        assert dev_key in valkey.hashes
        assert revoked_key(ref) not in valkey.strings

        db_session.commit()
    finally:
        session_revocation.usar_store(None)

    assert dev_key not in valkey.hashes
    assert unit_key not in valkey.hashes
    assert valkey.strings[revoked_key(ref)] == "membership_ended"
    assert valkey.ttls[revoked_key(ref)] == revoked_marker_ttl()
    assert _filas_outbox(db_session) == []
    assert _OUTBOX_MEMBRESIAS not in db_session.info


def test_valkey_caido_en_after_commit_deja_fila_loguea_y_mide(
    db_session, escena, sin_esperas, monkeypatch, caplog
):
    class Caido:
        def revoke_all_for_subject(self, *_a, **_k):
            raise ConnectionError("valkey://secreto@10.0.0.5:6379 caído")

    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )
    miembro = _viewer_member(db_session, escena)
    session_revocation.usar_store(lambda: Caido())
    try:
        with caplog.at_level(logging.ERROR, logger=session_revocation.__name__):
            miembro.ended_at = utcnow()
            miembro.ended_reason = MembershipEndReason.REMOVED.value
            db_session.commit()  # nunca propaga
    finally:
        session_revocation.usar_store(None)

    db_session.refresh(miembro)
    assert miembro.ended_at is not None

    intentos = 1 + len(REINTENTOS_ESPERAS)
    assert sin_esperas == list(REINTENTOS_ESPERAS)
    filas = _filas_outbox(db_session)
    assert len(filas) == 1
    assert filas[0].viewer_user_id == escena["viewer"].id
    assert filas[0].reason == "membership_ended"
    assert filas[0].attempts == intentos
    assert filas[0].last_error == "ConnectionError"

    assert metricas == ["membership_ended"]
    registros = [r for r in caplog.records if r.msg == "revocation_marker_failed"]
    assert len(registros) == 1
    assert registros[0].extra_data == {
        "viewer_user_id": str(escena["viewer"].id),
        "reason": "membership_ended",
        "attempts": intentos,
    }
    assert "secreto" not in caplog.text


# ---------------------------------------------------------------------------
# 3. TeamService.end_membership y TeamService.remove_member
# ---------------------------------------------------------------------------


def test_end_membership_termina_revoca_shares_vivos_flushea_y_no_commitea(
    db_session, escena, espia
):
    m_sharer = db_session.get(TeamMember, escena["m_sharer"].id)
    share_activo = db_session.get(TeamShare, escena["share"].id)
    # Añadimos un share pausado del mismo miembro y un share de otro miembro.
    share_pausado = TeamShare(
        id=uuid4(),
        team_id=escena["team"].id,
        member_id=m_sharer.id,
        source_type="none",
        status=ShareStatus.PAUSED.value,
    )
    m_viewer = _viewer_member(db_session, escena)
    share_otro = TeamShare(
        id=uuid4(),
        team_id=escena["team"].id,
        member_id=m_viewer.id,
        source_type="none",
        status=ShareStatus.ACTIVE.value,
    )
    db_session.add_all([share_pausado, share_otro])
    db_session.commit()
    espia.revocadas.clear()

    TeamService.end_membership(db_session, m_sharer, MembershipEndReason.REMOVED)

    # Flush hecho, pero sin commit: Valkey sigue intacto y el outbox tiene
    # las filas del miembro terminado y de los viewers de su share activo.
    assert espia.revocadas == []
    assert m_sharer.ended_at is not None
    assert m_sharer.ended_at.tzinfo is None
    assert m_sharer.ended_reason == MembershipEndReason.REMOVED.value
    assert share_activo.status == ShareStatus.REVOKED.value
    assert share_pausado.status == ShareStatus.REVOKED.value
    assert share_otro.status == ShareStatus.ACTIVE.value

    filas_antes = {(f.viewer_user_id, f.reason) for f in _filas_outbox(db_session)}
    assert filas_antes == {
        (escena["sharer"].id, "membership_ended"),
        (escena["viewer"].id, "revoked"),
        (escena["vencido"].id, "revoked"),
    }
    assert escena["ajeno"].id not in {v for v, _ in filas_antes}

    # Al hacer rollback (no hizo commit), todo vuelve atrás y Valkey no se toca.
    db_session.rollback()
    db_session.refresh(m_sharer)
    db_session.refresh(share_activo)
    db_session.refresh(share_pausado)
    assert m_sharer.ended_at is None
    assert m_sharer.ended_reason is None
    assert share_activo.status == ShareStatus.ACTIVE.value
    assert share_pausado.status == ShareStatus.PAUSED.value
    assert _filas_outbox(db_session) == []
    assert espia.revocadas == []


def test_end_membership_y_commit_revoca_miembro_y_viewers_de_sus_shares(
    db_session, escena, espia
):
    m_sharer = db_session.get(TeamMember, escena["m_sharer"].id)
    share_activo = db_session.get(TeamShare, escena["share"].id)

    TeamService.end_membership(db_session, m_sharer, "removed")
    db_session.commit()

    assert set(espia.revocadas) == {
        (escena["sharer"].id, ScopePurpose.SESSION, "membership_ended"),
        (escena["viewer"].id, ScopePurpose.SESSION, "revoked"),
        (escena["vencido"].id, ScopePurpose.SESSION, "revoked"),
    }
    assert escena["ajeno"].id not in {v for v, _, _ in espia.revocadas}
    assert _filas_outbox(db_session) == []

    # La fila del miembro y la del share siguen en la base (no borradas).
    db_session.expire_all()
    assert db_session.get(TeamMember, m_sharer.id).ended_reason == "removed"
    assert db_session.get(TeamShare, share_activo.id).status == "revoked"


def test_end_membership_es_idempotente_y_valida_motivo(db_session, escena, espia):
    miembro = _viewer_member(db_session, escena)

    with pytest.raises(ValueError):
        TeamService.end_membership(db_session, miembro, "motivo_invalido")

    TeamService.end_membership(db_session, miembro, MembershipEndReason.LEFT)
    primer_ended_at = miembro.ended_at
    db_session.commit()
    espia.revocadas.clear()

    # Segunda llamada sobre membresía ya terminada: no cambia nada ni revoca.
    TeamService.end_membership(db_session, miembro, MembershipEndReason.REMOVED)
    db_session.commit()

    assert miembro.ended_at == primer_ended_at
    assert miembro.ended_reason == MembershipEndReason.LEFT.value
    assert espia.revocadas == []
    assert _filas_outbox(db_session) == []


def test_remove_member_self_usa_left_y_otro_usa_removed_con_204(
    authenticated_client, db_session, escena, espia, mock_kafka_producer
):
    team_id = escena["team"].id
    m_viewer = _viewer_member(db_session, escena)
    m_vencido = (
        db_session.query(TeamMember)
        .filter(
            TeamMember.team_id == team_id,
            TeamMember.user_id == escena["vencido"].id,
        )
        .one()
    )

    # 1. El miembro se sale solo → 204 y ended_reason='left'.
    fastapi_app.dependency_overrides[get_current_user_full] = lambda: escena["viewer"]
    res_self = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/members/{m_viewer.id}"
    )
    assert res_self.status_code == status.HTTP_204_NO_CONTENT
    db_session.refresh(m_viewer)
    assert m_viewer.ended_at is not None
    assert m_viewer.ended_at.tzinfo is None
    assert m_viewer.ended_reason == MembershipEndReason.LEFT.value
    assert (escena["viewer"].id, ScopePurpose.SESSION, "membership_ended") in (
        espia.revocadas
    )

    # Repetir DELETE sobre una membresía ya terminada → 404.
    res_again = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/members/{m_viewer.id}"
    )
    assert res_again.status_code == status.HTTP_404_NOT_FOUND

    # 2. El OWNER quita a otro miembro → 204 y ended_reason='removed'.
    espia.revocadas.clear()
    fastapi_app.dependency_overrides[get_current_user_full] = lambda: escena["sharer"]
    res_other = authenticated_client.delete(
        f"/api/v1/teams/{team_id}/members/{m_vencido.id}"
    )
    assert res_other.status_code == status.HTTP_204_NO_CONTENT
    db_session.refresh(m_vencido)
    assert m_vencido.ended_at is not None
    assert m_vencido.ended_reason == MembershipEndReason.REMOVED.value
    assert (escena["vencido"].id, ScopePurpose.SESSION, "membership_ended") in (
        espia.revocadas
    )


def test_team_service_no_importa_valkey_ni_revocacion():
    """`TeamService` solo muta el ORM; nunca toca Valkey ni `session_revocation`."""
    ruta = Path(__file__).resolve().parents[1] / "app" / "services" / "team_service.py"
    prohibidos = (
        "scope_store",
        "session_revocation",
        "revocation_outbox",
        "data_token_issuance",
        "valkey",
        "redis",
    )
    arbol = ast.parse(ruta.read_text(encoding="utf-8"))
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.ImportFrom):
            modulos = [nodo.module or ""]
        elif isinstance(nodo, ast.Import):
            modulos = [a.name for a in nodo.names]
        else:
            continue
        for modulo in modulos:
            assert not any(p in modulo.lower() for p in prohibidos), modulo
