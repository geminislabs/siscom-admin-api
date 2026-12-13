"""`revoke_shares_for`: la única función que revoca shares de Teams — NEXUS-S3-05a T3.

Se invoca solo desde el `after_commit`; aquí se llama directamente, pasando
la conexión de la sesión de test como `bind` (ve lo escrito en la transacción
externa).
"""

from uuid import uuid4

import pytest

from app.services import session_revocation
from app.services.scope_store import (
    ScopePurpose,
    ScopeStore,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.services.session_revocation import revoke_shares_for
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
            raise RuntimeError("Valkey no responde")
        return []


@pytest.fixture
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


def test_revoca_a_los_viewers_del_miembro_con_el_motivo(db_session, escena, espia):
    revocados = revoke_shares_for(
        escena["team"].id,
        escena["m_sharer"].id,
        reason="paused",
        bind=db_session.connection(),
    )

    # Quien comparte no; el vencido sí (revocar de más es inofensivo).
    esperados = {escena["viewer"].id, escena["vencido"].id}
    assert revocados == esperados
    assert sorted(espia.llamadas, key=str) == sorted(
        [(v, ScopePurpose.SESSION, "paused") for v in esperados], key=str
    )


def test_sin_member_id_revoca_a_todo_el_team(db_session, escena, espia):
    revocados = revoke_shares_for(
        escena["team"].id, reason="revoked", bind=db_session.connection()
    )

    assert revocados == {
        escena["sharer"].id,
        escena["viewer"].id,
        escena["vencido"].id,
    }
    assert escena["ajeno"].id not in {v for v, _, _ in espia.llamadas}


def test_nunca_revoca_a_otra_marca(db_session, escena, espia):
    """inv-92f86dc3: un member_id de otra cuenta no hace mirar su team."""
    revoke_shares_for(
        escena["team"].id,
        escena["m_ajeno"].id,
        reason="shortened",
        bind=db_session.connection(),
    )

    assert escena["ajeno"].id not in {v for v, _, _ in espia.llamadas}


def test_un_fallo_de_valkey_no_se_propaga_y_sigue_con_los_demas(db_session, escena):
    store = StoreEspia(falla_para={escena["viewer"].id})
    session_revocation.usar_store(lambda: store)
    try:
        revocados = revoke_shares_for(
            escena["team"].id,
            escena["m_sharer"].id,
            reason="revoked",
            bind=db_session.connection(),
        )
    finally:
        session_revocation.usar_store(None)

    assert revocados == {escena["vencido"].id}
    assert len(store.llamadas) == 2


def test_sin_store_no_se_propaga(db_session, escena):
    def roto():
        raise RuntimeError("Valkey no configurado")

    session_revocation.usar_store(roto)
    try:
        assert (
            revoke_shares_for(
                escena["team"].id, reason="revoked", bind=db_session.connection()
            )
            == set()
        )
    finally:
        session_revocation.usar_store(None)


def test_un_fallo_de_lectura_no_se_propaga(espia):
    class BindRoto:
        def execute(self, *_a, **_k):
            raise RuntimeError("Postgres no responde")

    assert revoke_shares_for(uuid4(), reason="revoked", bind=BindRoto()) == set()
    assert espia.llamadas == []


def test_la_marca_revoked_usa_revoked_marker_ttl(db_session, escena, monkeypatch):
    """Criterio 2: con el store real, el scope del viewer pierde sus hashes y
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
    try:
        revoke_shares_for(
            escena["team"].id,
            escena["m_sharer"].id,
            reason="shortened",
            bind=db_session.connection(),
        )
    finally:
        session_revocation.usar_store(None)

    assert unit_key not in valkey.hashes
    assert dev_key not in valkey.hashes
    assert valkey.strings[revoked_key(ref)] == "shortened"
    assert valkey.ttls[revoked_key(ref)] == revoked_marker_ttl()
