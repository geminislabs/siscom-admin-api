"""`revoke_shares_for`: envoltorio del `after_commit` sobre el outbox —
NEXUS-S3-05a T3, reescrito en NEXUS-S3-05f T5.

Ya no escribe en Valkey: reclama las filas de `revocation_outbox` con
`vaciar_pendientes(ids=…)` (la única escritura es `_aplicar_fila`), con
reintentos cortos. Se invoca solo desde el `after_commit`; aquí se llama
directamente, pasando la conexión de la sesión de test como `bind` (ve lo
escrito en la transacción externa).
"""

import logging
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.revocation_outbox import RevocationOutbox
from app.services import session_revocation
from app.services.scope_store import (
    ScopePurpose,
    ScopeStore,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.services.session_revocation import (
    REINTENTOS_ESPERAS,
    _encolar_en_outbox,
    revoke_shares_for,
)
from tests import test_session_revocation_viewers as _viewers
from tests.test_scope_store import INDEX_SECRET, FakeValkey

# La misma escena de T2: team con quien comparte, un viewer vigente, uno
# vencido, y un team de otra marca.
escena = _viewers.escena


class StoreEspia:
    def __init__(self, falla_para=None):
        self.llamadas = []
        self.falla_para = falla_para or set()

    def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
        self.llamadas.append((subject_id, purpose, mark_revoked))
        if subject_id in self.falla_para:
            raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")
        return []


@pytest.fixture
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


@pytest.fixture(autouse=True)
def esperas(monkeypatch):
    """Las esperas del backoff, sin dormir de verdad."""
    hechas = []
    monkeypatch.setattr(session_revocation, "_dormir", hechas.append)
    yield hechas
    session_revocation.usar_store(None)


def _encolar(db, team_id, member_id, reason):
    """Lo que hace `before_flush`: una fila por viewer del share."""
    db.info.pop(session_revocation._OUTBOX_IDS, None)
    _encolar_en_outbox(db, [(team_id, member_id, reason)])
    db.flush()
    return list(db.info.pop(session_revocation._OUTBOX_IDS, []))


def _filas(db):
    t = RevocationOutbox.__table__
    return {
        r.id: r
        for r in db.execute(
            select(t.c.id, t.c.viewer_user_id, t.c.reason, t.c.attempts)
        ).all()
    }


def test_reclama_sus_filas_revoca_y_las_borra(db_session, escena, espia, esperas):
    ids = _encolar(db_session, escena["team"].id, escena["m_sharer"].id, "paused")

    revocados = revoke_shares_for(
        escena["team"].id,
        escena["m_sharer"].id,
        reason="paused",
        bind=db_session.connection(),
        ids=ids,
    )

    # Quien comparte no; el vencido sí (revocar de más es inofensivo).
    esperados = {escena["viewer"].id, escena["vencido"].id}
    assert revocados == esperados
    assert sorted(espia.llamadas, key=str) == sorted(
        [(v, ScopePurpose.SESSION, "paused") for v in esperados], key=str
    )
    assert _filas(db_session) == {}
    assert esperas == []


def test_solo_toca_los_ids_que_recibe(db_session, escena, espia):
    ajena = RevocationOutbox(id=uuid4(), viewer_user_id=uuid4(), reason="revoked")
    db_session.add(ajena)
    db_session.flush()
    ids = _encolar(db_session, escena["team"].id, escena["m_sharer"].id, "revoked")

    revoke_shares_for(
        escena["team"].id,
        escena["m_sharer"].id,
        reason="revoked",
        bind=db_session.connection(),
        ids=ids,
    )

    assert set(_filas(db_session)) == {ajena.id}
    assert ajena.viewer_user_id not in {v for v, _, _ in espia.llamadas}


def test_ids_vacio_no_toca_valkey(db_session, escena, espia):
    assert (
        revoke_shares_for(
            escena["team"].id, reason="revoked", bind=db_session.connection(), ids=[]
        )
        == set()
    )
    assert espia.llamadas == []


def test_sin_ids_reclama_las_filas_de_los_viewers_del_share(db_session, escena, espia):
    _encolar(db_session, escena["team"].id, None, "revoked")

    revocados = revoke_shares_for(
        escena["team"].id, reason="revoked", bind=db_session.connection()
    )

    assert revocados == {
        escena["sharer"].id,
        escena["viewer"].id,
        escena["vencido"].id,
    }
    assert escena["ajeno"].id not in {v for v, _, _ in espia.llamadas}
    assert _filas(db_session) == {}


def test_sin_filas_no_escribe_nada(db_session, escena, espia):
    """Sin outbox no hay escritura: `revoke_shares_for` ya no llama al store."""
    assert (
        revoke_shares_for(
            escena["team"].id,
            escena["m_sharer"].id,
            reason="paused",
            bind=db_session.connection(),
        )
        == set()
    )
    assert espia.llamadas == []


def test_nunca_revoca_a_otra_marca(db_session, escena, espia):
    """inv-92f86dc3: un member_id de otra cuenta no hace mirar su team."""
    _encolar(db_session, escena["team"].id, escena["m_ajeno"].id, "shortened")

    revoke_shares_for(
        escena["team"].id,
        escena["m_ajeno"].id,
        reason="shortened",
        bind=db_session.connection(),
    )

    assert escena["ajeno"].id not in {v for v, _, _ in espia.llamadas}


def test_valkey_caido_reintenta_con_backoff_deja_la_fila_loguea_y_mide(
    db_session, escena, esperas, monkeypatch, caplog
):
    store = StoreEspia(falla_para={escena["viewer"].id})
    session_revocation.usar_store(lambda: store)
    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )
    ids = _encolar(db_session, escena["team"].id, escena["m_sharer"].id, "revoked")

    with caplog.at_level(logging.ERROR, logger=session_revocation.__name__):
        revocados = revoke_shares_for(
            escena["team"].id,
            escena["m_sharer"].id,
            reason="revoked",
            bind=db_session.connection(),
            ids=ids,
        )

    # El vencido llegó; el viewer no, tras un intento y tres reintentos.
    assert revocados == {escena["vencido"].id}
    assert esperas == list(REINTENTOS_ESPERAS) == [0.05, 0.1, 0.2]
    intentos = 1 + len(REINTENTOS_ESPERAS)
    assert [v for v, _, _ in store.llamadas].count(escena["viewer"].id) == intentos

    filas = _filas(db_session)
    assert [f.viewer_user_id for f in filas.values()] == [escena["viewer"].id]
    assert [f.attempts for f in filas.values()] == [intentos]

    assert metricas == ["revoked"]
    registros = [r for r in caplog.records if r.msg == "revocation_marker_failed"]
    assert len(registros) == 1
    assert registros[0].extra_data == {
        "viewer_user_id": str(escena["viewer"].id),
        "reason": "revoked",
        "attempts": intentos,
    }
    # Sin el mensaje de la excepción (host, credenciales).
    assert "secreto" not in caplog.text and "10.0.0.5" not in caplog.text


def test_se_recupera_en_un_reintento(db_session, escena, esperas, monkeypatch):
    class Intermitente(StoreEspia):
        def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
            self.llamadas.append((subject_id, purpose, mark_revoked))
            if len(self.llamadas) == 1:
                raise ConnectionError("una vez")
            return []

    store = Intermitente()
    session_revocation.usar_store(lambda: store)
    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )
    ids = _encolar(db_session, escena["team"].id, None, "paused")

    revocados = revoke_shares_for(
        escena["team"].id, reason="paused", bind=db_session.connection(), ids=ids
    )

    assert len(revocados) == len(ids)
    assert esperas == [REINTENTOS_ESPERAS[0]]
    assert _filas(db_session) == {}
    assert metricas == []


def test_sin_store_no_se_propaga_y_deja_las_filas(db_session, escena):
    def roto():
        raise RuntimeError("Valkey no configurado")

    session_revocation.usar_store(roto)
    ids = _encolar(db_session, escena["team"].id, None, "revoked")

    assert (
        revoke_shares_for(
            escena["team"].id, reason="revoked", bind=db_session.connection(), ids=ids
        )
        == set()
    )
    assert set(_filas(db_session)) == set(ids)


def test_un_fallo_de_la_base_no_se_propaga(espia):
    class BindRoto:
        def execute(self, *_a, **_k):
            raise RuntimeError("Postgres no responde")

        def begin_nested(self):
            raise RuntimeError("Postgres no responde")

    assert revoke_shares_for(uuid4(), reason="revoked", bind=BindRoto()) == set()
    assert (
        revoke_shares_for(uuid4(), reason="revoked", bind=BindRoto(), ids=[uuid4()])
        == set()
    )
    assert espia.llamadas == []


def test_la_marca_revoked_usa_revoked_marker_ttl(db_session, escena, monkeypatch):
    """Criterio 3: con el store real, el scope del viewer pierde sus hashes y
    deja `:revoked` → motivo con TTL exactamente `revoked_marker_ttl()`."""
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
    # Hashes vivos del scope, que la revocación tiene que borrar.
    dev_key, unit_key = scope_keys(ref)
    valkey.hashes[dev_key] = {"d": "{}"}
    valkey.hashes[unit_key] = {"u": "{}"}

    session_revocation.usar_store(lambda: store)
    ids = _encolar(db_session, escena["team"].id, escena["m_sharer"].id, "shortened")
    revoke_shares_for(
        escena["team"].id,
        escena["m_sharer"].id,
        reason="shortened",
        bind=db_session.connection(),
        ids=ids,
    )

    assert unit_key not in valkey.hashes
    assert dev_key not in valkey.hashes
    assert valkey.strings[revoked_key(ref)] == "shortened"
    assert valkey.ttls[revoked_key(ref)] == revoked_marker_ttl()
