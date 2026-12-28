"""Captura en `before_flush` de los shares de Teams — NEXUS-S3-05a T4.

El listener solo anota en `session.info`; aquí se mira lo anotado justo
después del flush, antes del commit (que lo consumirá el `after_commit`).
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.services import session_revocation
from app.services.session_revocation import (
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
    _descartar,
)
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena

# El share de la escena vence en NOW + 5 días.
NOW = _viewers.NOW


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def share(db_session, escena):
    s = escena["share"]
    db_session.refresh(s)  # cargar los valores anteriores tras el commit
    db_session.info.pop(_SHARES_REVOCAR, None)
    db_session.info.pop(_SHARES_REESCRIBIR, None)
    return s


def _anotado(db):
    return (
        set(db.info.get(_SHARES_REVOCAR, set())),
        set(db.info.get(_SHARES_REESCRIBIR, set())),
    )


def _par(s):
    return (s.team_id, s.member_id)


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_pausar_o_revocar_revoca_con_su_motivo(db_session, share, estado):
    share.status = estado
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), estado)}, set())


def test_acortar_revoca(db_session, share):
    share.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), "shortened")}, set())


def test_de_null_a_fecha_revoca(db_session, share):
    share.expires_at = None
    db_session.flush()
    db_session.info.pop(_SHARES_REESCRIBIR, None)

    share.expires_at = NOW + timedelta(days=30)
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), "shortened")}, set())


def test_alargar_reescribe_y_no_revoca(db_session, share):
    share.expires_at = NOW + timedelta(days=30)
    db_session.flush()

    assert _anotado(db_session) == (set(), {_par(share)})


def test_quitar_la_fecha_reescribe_y_no_revoca(db_session, share):
    share.expires_at = None  # clear_expires_at=true
    db_session.flush()

    assert _anotado(db_session) == (set(), {_par(share)})


def test_fecha_iso_con_zona_no_rompe_el_flush(db_session, share):
    # Lo que llega de un PATCH con `...+02:00`: aware contra el valor cargado.
    share.expires_at = datetime.fromisoformat("2026-11-17T14:00:00+02:00")
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), "shortened")}, set())


def test_misma_fecha_en_otra_zona_no_anota(db_session, share):
    antes = share.expires_at
    share.expires_at = antes.astimezone(timezone(timedelta(hours=-6)))
    db_session.flush()

    assert _anotado(db_session) == (set(), set())


def test_reactivar_no_revoca(db_session, share):
    share.status = "paused"
    db_session.flush()
    db_session.info.pop(_SHARES_REVOCAR, None)

    share.status = "active"
    db_session.flush()

    assert _anotado(db_session) == (set(), set())


def test_cambios_en_un_share_pausado_no_anotan(db_session, share):
    share.status = "paused"
    db_session.flush()
    db_session.info.pop(_SHARES_REVOCAR, None)

    share.expires_at = NOW + timedelta(days=1)
    db_session.flush()
    share.status = "revoked"  # de paused a revoked: ya no recibía nada
    db_session.flush()

    assert _anotado(db_session) == (set(), set())


def test_crear_un_share_no_anota(db_session, escena):
    from uuid import uuid4

    from app.models.team import TeamShare

    db_session.info.pop(_SHARES_REVOCAR, None)
    db_session.add(
        TeamShare(
            id=uuid4(),
            team_id=escena["team"].id,
            member_id=escena["m_sharer"].id,
            source_type="none",
            status="active",
        )
    )
    db_session.flush()

    assert _anotado(db_session) == (set(), set())


def test_revocar_gana_a_reescribir(db_session, share):
    share.expires_at = NOW + timedelta(days=30)
    db_session.flush()
    share.status = "paused"
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), "paused")}, set())


def test_alargar_y_pausar_en_el_mismo_flush_revoca(db_session, share):
    share.expires_at = NOW + timedelta(days=30)
    share.status = "paused"
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), "paused")}, set())


def test_valor_anterior_desconocido_revoca(db_session, share):
    db_session.expire(share, ["expires_at"])
    share.expires_at = NOW + timedelta(days=30)
    db_session.flush()

    assert _anotado(db_session) == ({(*_par(share), "shortened")}, set())


def test_nada_se_escribe_en_valkey_en_el_flush(db_session, share):
    llamadas = []

    class Espia:
        def __getattr__(self, nombre):
            llamadas.append(nombre)
            return lambda *a, **k: None

    session_revocation.usar_store(lambda: Espia())
    try:
        share.status = "paused"
        db_session.flush()
    finally:
        session_revocation.usar_store(None)

    assert llamadas == []


def test_el_rollback_descarta_lo_anotado(db_session, share):
    db_session.info[_SHARES_REVOCAR] = {(*_par(share), "paused")}
    db_session.info[_SHARES_REESCRIBIR] = {_par(share)}

    class SinTransaccion:
        info = db_session.info

        def in_transaction(self):
            return False

    _descartar(SinTransaccion())

    assert _SHARES_REVOCAR not in db_session.info
    assert _SHARES_REESCRIBIR not in db_session.info


def test_registrar_es_idempotente():
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    session_revocation.registrar()
    session_revocation.registrar()

    assert event.contains(Session, "before_flush", session_revocation._anotar_shares)
