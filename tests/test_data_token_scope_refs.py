"""`data_token_scope_refs` (migración 051) — NEXUS-S3-05c-b T4.

La emisión apunta en Postgres cada `scope_ref` de sesión; el vaciado del
outbox lo usa para escribir `dt:scope:<ref>:revoked` en las filas con
`scope_ref` NULL aunque Valkey se haya reiniciado y perdido `dt:owner`
(caso `valkey-caido` de `stack.sh e2e-pause`).
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.revocation_outbox import DataTokenScopeRef, RevocationOutbox
from app.services import session_revocation
from app.services.access_control import ScopeSubject
from app.services.data_token_issuance import issue_for_subject
from app.services.revocation_outbox import registrar_scope_ref, vaciar_pendientes
from app.services.scope_store import (
    ScopeStore,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from tests.test_scope_store import INDEX_SECRET, FakeValkey

_refs = DataTokenScopeRef.__table__


@pytest.fixture
def fake():
    return FakeValkey()


@pytest.fixture
def store(monkeypatch, fake):
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    return ScopeStore(fake)


@pytest.fixture
def issuer(monkeypatch):
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64",
        generate_ed25519_keypair_b64()[0],
    )
    return DataTokenIssuer()


@pytest.fixture(autouse=True)
def _sin_store_global():
    yield
    session_revocation.usar_store(None)


def _emitir(db, user, issuer, store):
    return issue_for_subject(
        db,
        subject=ScopeSubject(organization_id=user.organization_id, user_id=user.id),
        subject_id=user.id,
        issuer=issuer,
        store=store,
    )


def _reiniciar_valkey(fake):
    """Valkey sin persistencia: un reinicio pierde todas las claves."""
    for d in (fake.sets, fake.hashes, fake.strings, fake.ttls):
        d.clear()


def _pendiente(db, viewer, reason="paused", scope_ref=None):
    fila = RevocationOutbox(
        id=uuid4(), viewer_user_id=viewer, reason=reason, scope_ref=scope_ref
    )
    db.add(fila)
    db.flush()
    return fila.id


def _refs_en_base(db):
    return {
        r.scope_ref: r
        for r in db.execute(
            select(_refs.c.scope_ref, _refs.c.viewer_user_id, _refs.c.expires_at)
        ).all()
    }


class _StoreCaido:
    def revoke_all_for_subject(self, *_a, **_k):
        raise ConnectionError("valkey caído")

    def revoke_scope(self, *_a, **_k):
        raise ConnectionError("valkey caído")


# --- Emisión ---------------------------------------------------------------


def test_emitir_apunta_el_scope_ref_con_su_dueno_y_caducidad(
    db_session, test_user_data, issuer, store
):
    emitido = _emitir(db_session, test_user_data, issuer, store)

    filas = _refs_en_base(db_session)
    assert set(filas) == {emitido.scope_ref}
    fila = filas[emitido.scope_ref]
    assert fila.viewer_user_id == test_user_data.id
    # Vive lo que el alcance en Valkey: token + margen.
    assert fila.expires_at == emitido.expires_at + timedelta(
        seconds=settings.VALKEY_SCOPE_TTL_MARGIN_SECONDS
    )


def test_registrar_purga_los_caducados_del_mismo_viewer(db_session):
    viewer, otro = uuid4(), uuid4()
    pasado = datetime.now(timezone.utc) - timedelta(minutes=1)
    futuro = datetime.now(timezone.utc) + timedelta(minutes=10)
    bind = db_session.get_bind()
    viejo, ajeno = uuid4(), uuid4()
    registrar_scope_ref(
        viewer_user_id=viewer, scope_ref=viejo, expires_at=pasado, bind=bind
    )
    registrar_scope_ref(
        viewer_user_id=otro, scope_ref=ajeno, expires_at=pasado, bind=bind
    )

    nuevo = uuid4()
    registrar_scope_ref(
        viewer_user_id=viewer, scope_ref=nuevo, expires_at=futuro, bind=bind
    )

    assert set(_refs_en_base(db_session)) == {nuevo, ajeno}


# --- Vaciado con Valkey reiniciado ---------------------------------------


def test_valkey_reiniciado_el_vaciado_escribe_revoked_desde_postgres(
    db_session, test_user_data, issuer, store, fake
):
    """El hueco que cierra la 051: sin `dt:owner`, la marca sale igual."""
    emitido = _emitir(db_session, test_user_data, issuer, store)
    fila_id = _pendiente(db_session, test_user_data.id, "paused")
    _reiniciar_valkey(fake)

    res = vaciar_pendientes(
        viewer_user_id=test_user_data.id, bind=db_session.get_bind(), store=store
    )

    assert res.aplicadas == [fila_id] and res.pendientes == []
    assert fake.strings[revoked_key(emitido.scope_ref)] == "paused"
    assert fake.ttls[revoked_key(emitido.scope_ref)] == revoked_marker_ttl()
    for key in scope_keys(emitido.scope_ref):
        assert key not in fake.hashes
    # Ya marcado: sale de la tabla junto con la fila del outbox.
    assert _refs_en_base(db_session) == {}


def test_con_indice_vivo_marca_cada_ref_una_vez(
    db_session, test_user_data, issuer, store, fake
):
    primero = _emitir(db_session, test_user_data, issuer, store)
    segundo = _emitir(db_session, test_user_data, issuer, store)
    _pendiente(db_session, test_user_data.id, "revoked")

    llamadas = []
    original = store.revoke_scope

    def _contar(ref, **kw):
        llamadas.append(ref)
        return original(ref, **kw)

    store.revoke_scope = _contar
    vaciar_pendientes(bind=db_session.get_bind(), store=store)

    for ref in (primero.scope_ref, segundo.scope_ref):
        assert fake.strings[revoked_key(ref)] == "revoked"
    # `dt:owner` ya los cubría: no hace falta un `revoke_scope` aparte.
    assert llamadas == []


def test_no_marca_refs_caducados_ni_de_otro_viewer(db_session, store, fake):
    viewer, otro = uuid4(), uuid4()
    bind = db_session.get_bind()
    caducado, ajeno = uuid4(), uuid4()
    registrar_scope_ref(
        viewer_user_id=viewer,
        scope_ref=caducado,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        bind=bind,
    )
    registrar_scope_ref(
        viewer_user_id=otro,
        scope_ref=ajeno,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        bind=bind,
    )
    _pendiente(db_session, viewer, "paused")

    vaciar_pendientes(bind=bind, store=store)

    assert revoked_key(caducado) not in fake.strings
    assert revoked_key(ajeno) not in fake.strings
    assert ajeno in _refs_en_base(db_session)


def test_fila_con_scope_ref_concreto_no_usa_la_tabla(db_session, store, fake):
    viewer = uuid4()
    bind = db_session.get_bind()
    apuntado, concreto = uuid4(), uuid4()
    registrar_scope_ref(
        viewer_user_id=viewer,
        scope_ref=apuntado,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        bind=bind,
    )
    _pendiente(db_session, viewer, "shortened", scope_ref=concreto)

    vaciar_pendientes(bind=bind, store=store)

    assert fake.strings[revoked_key(concreto)] == "shortened"
    assert revoked_key(apuntado) not in fake.strings
    assert apuntado in _refs_en_base(db_session)


def test_valkey_caido_deja_fila_y_refs_para_el_siguiente_vaciado(
    db_session, test_user_data, issuer, store, fake
):
    emitido = _emitir(db_session, test_user_data, issuer, store)
    fila_id = _pendiente(db_session, test_user_data.id, "paused")

    res = vaciar_pendientes(bind=db_session.get_bind(), store=_StoreCaido())
    assert res.pendientes == [fila_id]
    assert emitido.scope_ref in _refs_en_base(db_session)

    # Valkey vuelve, pero reiniciado: la siguiente emisión vacía y marca.
    _reiniciar_valkey(fake)
    res = vaciar_pendientes(
        viewer_user_id=test_user_data.id, bind=db_session.get_bind(), store=store
    )
    assert res.aplicadas == [fila_id]
    assert fake.strings[revoked_key(emitido.scope_ref)] == "paused"


def test_emitir_falla_cerrado_si_no_puede_apuntar_el_ref(
    db_session, test_user_data, issuer, store, fake, monkeypatch
):
    """Sin ref apuntado no se materializa alcance ni se firma token."""
    from sqlalchemy.exc import OperationalError

    def _base_caida(**_k):
        raise OperationalError("INSERT", {}, Exception("caída"))

    monkeypatch.setattr(
        "app.services.revocation_outbox.registrar_scope_ref", _base_caida
    )
    with pytest.raises(OperationalError):
        _emitir(db_session, test_user_data, issuer, store)
    assert fake.hashes == {} and fake.sets == {}
