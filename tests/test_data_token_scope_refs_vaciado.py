"""Vaciado del outbox con `dt:owner` vacío — NEXUS-S3-05c-b T5.

Contra PostgreSQL real (harness de `conftest.py`): las filas viven en
`revocation_outbox` y `data_token_scope_refs` (migración 051); Valkey es el
`FakeValkey` de `test_scope_store`, sin nada en `dt:owner`, como tras un
reinicio sin persistencia.

- Una fila con `scope_ref` NULL se vacía y deja `dt:scope:<ref>:revoked` con
  TTL ≥ `revoked_marker_ttl()` en cada ref vivo que Postgres recuerda.
- La fila y los refs de otro viewer, de la misma marca o de otra, no se tocan.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.organization import Organization
from app.models.revocation_outbox import DataTokenScopeRef, RevocationOutbox
from app.models.user import User
from app.services import session_revocation
from app.services.revocation_outbox import registrar_scope_ref, vaciar_pendientes
from app.services.scope_store import (
    ScopeStore,
    owner_key,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from tests.test_scope_store import INDEX_SECRET, FakeValkey

_refs = DataTokenScopeRef.__table__
_outbox = RevocationOutbox.__table__


@pytest.fixture
def fake():
    return FakeValkey()


@pytest.fixture
def store(monkeypatch, fake):
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    return ScopeStore(fake)


@pytest.fixture(autouse=True)
def _sin_store_global():
    yield
    session_revocation.usar_store(None)


@pytest.fixture
def viewer_otra_marca(db_session):
    """Un viewer de otra marca: cuenta, organización y usuario propios."""
    cid = uuid4()
    cuenta = Account(id=cid, name="Otra Marca", status="ACTIVE", account_path=[cid])
    db_session.add(cuenta)
    db_session.flush()
    org = Organization(
        id=uuid4(), name="Org de otra marca", status="ACTIVE", account_id=cid
    )
    db_session.add(org)
    db_session.flush()
    user = User(
        id=uuid4(),
        default_organization_id=org.id,
        cognito_sub=f"sub-{uuid4().hex[:8]}",
        email=f"otra-{uuid4().hex[:6]}@example.com",
        full_name="Viewer de otra marca",
        is_master=False,
        brand_account_id=cid,
    )
    db_session.add(user)
    db_session.commit()
    return user


def _apuntar(db, viewer, minutos=10):
    """Un ref de sesión apuntado en Postgres, como lo deja la emisión."""
    ref = uuid4()
    registrar_scope_ref(
        viewer_user_id=viewer,
        scope_ref=ref,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=minutos),
        bind=db.get_bind(),
    )
    return ref


def _pendiente(db, viewer, reason="paused"):
    fila = RevocationOutbox(
        id=uuid4(), viewer_user_id=viewer, reason=reason, scope_ref=None
    )
    db.add(fila)
    db.flush()
    return fila.id


def _alcance_vivo(store, viewer, ref):
    """Alcance materializado en Valkey (con su entrada en `dt:owner`)."""
    store.write_scope(
        ref, subject_id=viewer, devices={}, units={}, token_ttl_seconds=600
    )
    for key in scope_keys(ref):
        store.client.hashes[key] = {"x": "y"}


def _refs_en_base(db):
    return set(db.execute(select(_refs.c.scope_ref)).scalars())


def _outbox_en_base(db):
    return set(db.execute(select(_outbox.c.id)).scalars())


# --- dt:owner vacío -------------------------------------------------------


def test_owner_vacio_la_fila_null_se_vacia_y_marca_revoked_con_ttl(
    db_session, store, fake, test_user_data
):
    viewer = test_user_data.id
    refs = {_apuntar(db_session, viewer), _apuntar(db_session, viewer)}
    fila_id = _pendiente(db_session, viewer, "paused")
    # Nada en Valkey: ni dt:owner ni hashes.
    assert owner_key(viewer) not in fake.sets
    assert fake.strings == {} and fake.hashes == {}

    res = vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=store
    )

    assert res.aplicadas == [fila_id] and res.pendientes == []
    for ref in refs:
        assert fake.strings[revoked_key(ref)] == "paused"
        assert fake.ttls[revoked_key(ref)] >= revoked_marker_ttl()
    assert fila_id not in _outbox_en_base(db_session)
    assert not refs & _refs_en_base(db_session)


def test_owner_vacio_un_ref_caducado_no_se_marca(
    db_session, store, fake, test_user_data
):
    viewer = test_user_data.id
    vivo = _apuntar(db_session, viewer)
    caducado = _apuntar(db_session, viewer, minutos=-1)
    _pendiente(db_session, viewer, "revoked")

    vaciar_pendientes(viewer_user_id=viewer, bind=db_session.get_bind(), store=store)

    assert fake.strings[revoked_key(vivo)] == "revoked"
    assert revoked_key(caducado) not in fake.strings


def test_segundo_vaciado_no_reescribe_nada(db_session, store, fake, test_user_data):
    viewer = test_user_data.id
    ref = _apuntar(db_session, viewer)
    _pendiente(db_session, viewer, "paused")
    vaciar_pendientes(viewer_user_id=viewer, bind=db_session.get_bind(), store=store)
    fake.strings.clear()

    res = vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=store
    )

    assert res.aplicadas == [] and res.pendientes == []
    assert revoked_key(ref) not in fake.strings


# --- Otro viewer, misma marca ---------------------------------------------


def test_filtrado_por_viewer_no_toca_la_fila_ni_los_refs_de_otro(
    db_session, store, fake, test_user_data
):
    viewer, otro = test_user_data.id, uuid4()
    mio = _apuntar(db_session, viewer)
    ajeno = _apuntar(db_session, otro)
    _pendiente(db_session, viewer, "paused")
    fila_ajena = _pendiente(db_session, otro, "revoked")

    res = vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=store
    )

    assert fila_ajena not in res.aplicadas
    assert fake.strings[revoked_key(mio)] == "paused"
    assert revoked_key(ajeno) not in fake.strings
    assert fila_ajena in _outbox_en_base(db_session)
    assert ajeno in _refs_en_base(db_session)


def test_sin_filtro_la_fila_de_un_viewer_no_marca_los_refs_de_otro(
    db_session, store, fake, test_user_data
):
    """Aunque el vaciado recoja todo, cada fila solo resuelve los refs de su
    propio viewer: otro sin fila pendiente sigue con su alcance vivo."""
    viewer, otro = test_user_data.id, uuid4()
    mio = _apuntar(db_session, viewer)
    ajeno = _apuntar(db_session, otro)
    _alcance_vivo(store, otro, ajeno)
    _pendiente(db_session, viewer, "paused")

    vaciar_pendientes(bind=db_session.get_bind(), store=store)

    assert fake.strings[revoked_key(mio)] == "paused"
    assert revoked_key(ajeno) not in fake.strings
    for key in scope_keys(ajeno):
        assert fake.hashes[key] == {"x": "y"}
    assert ajeno in _refs_en_base(db_session)


# --- Otra marca (inv-92f86dc3) --------------------------------------------


def test_vaciar_un_viewer_no_toca_nada_de_otra_marca(
    db_session, store, fake, test_user_data, viewer_otra_marca
):
    viewer, ajeno_viewer = test_user_data.id, viewer_otra_marca.id
    assert viewer_otra_marca.brand_account_id != test_user_data.brand_account_id

    mio = _apuntar(db_session, viewer)
    ajeno = _apuntar(db_session, ajeno_viewer)
    _alcance_vivo(store, ajeno_viewer, ajeno)
    indice_ajeno = set(fake.sets[owner_key(ajeno_viewer)])
    assert indice_ajeno
    _pendiente(db_session, viewer, "paused")
    fila_ajena = _pendiente(db_session, ajeno_viewer, "revoked")

    res = vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=store
    )

    assert fila_ajena not in res.aplicadas + res.pendientes
    assert fake.strings[revoked_key(mio)] == "paused"
    # La otra marca: su fila sigue pendiente, su ref sigue apuntado y su
    # alcance sigue vivo en Valkey, sin marca.
    assert fila_ajena in _outbox_en_base(db_session)
    assert ajeno in _refs_en_base(db_session)
    assert revoked_key(ajeno) not in fake.strings
    for key in scope_keys(ajeno):
        assert fake.hashes[key] == {"x": "y"}
    assert fake.sets[owner_key(ajeno_viewer)] == indice_ajeno
