"""Vaciado del outbox al arrancar — NEXUS-S3-05f T7.

El `lifespan` llama a `vaciar_al_arrancar()` sin filtro y en best effort: lo
pendiente se aplica, y si la base o Valkey fallan solo se loguea. Aquí se
llama directamente con el bind del harness; nunca se levanta el lifespan
contra el engine global.
"""

import asyncio
import logging
from uuid import uuid4

import pytest
from sqlalchemy import select

import app.main as main
from app.models.revocation_outbox import RevocationOutbox
from app.services import revocation_outbox, session_revocation
from app.services.revocation_outbox import Resultado, vaciar_al_arrancar
from app.services.scope_store import ScopeStore, revoked_key, revoked_marker_ttl
from tests.test_scope_store import INDEX_SECRET, FakeValkey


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


def _fila(db, viewer, reason="revoked"):
    fila = RevocationOutbox(id=uuid4(), viewer_user_id=viewer, reason=reason)
    db.add(fila)
    db.flush()
    return fila.id


def _ids_en_base(db):
    t = RevocationOutbox.__table__
    return set(db.execute(select(t.c.id)).scalars())


def test_aplica_las_pendientes_de_todos_los_viewers(db_session, store, fake):
    a, b = uuid4(), uuid4()
    refs = {}
    for viewer in (a, b):
        ref = uuid4()
        store.write_scope(
            ref, subject_id=viewer, devices={}, units={}, token_ttl_seconds=600
        )
        refs[viewer] = ref
    ids = {_fila(db_session, a, "paused"), _fila(db_session, b, "revoked")}

    res = vaciar_al_arrancar(bind=db_session.get_bind(), store=store)

    assert set(res.aplicadas) == ids and res.pendientes == []
    assert fake.strings[revoked_key(refs[a])] == "paused"
    assert fake.strings[revoked_key(refs[b])] == "revoked"
    assert fake.ttls[revoked_key(refs[a])] == revoked_marker_ttl()
    assert _ids_en_base(db_session) == set()


def test_valkey_caido_no_propaga_y_deja_las_filas(db_session):
    def _falla():
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379")

    session_revocation.usar_store(_falla)
    fila_id = _fila(db_session, uuid4())

    res = vaciar_al_arrancar(bind=db_session.get_bind())

    assert res == Resultado(aplicadas=[], pendientes=[fila_id])
    assert _ids_en_base(db_session) == {fila_id}


def test_base_caida_solo_loguea_sin_el_mensaje(monkeypatch, caplog):
    def _base_caida(**_k):
        raise OSError("postgres://usuario:secreto@10.0.0.5:5432 caído")

    monkeypatch.setattr(revocation_outbox, "vaciar_pendientes", _base_caida)

    with caplog.at_level(logging.WARNING, logger=revocation_outbox.__name__):
        assert vaciar_al_arrancar() is None

    registro = next(
        r for r in caplog.records if r.msg == "revocation_outbox.startup_flush_failed"
    )
    assert registro.extra_data == {"error": "OSError"}
    assert "secreto" not in caplog.text


def test_el_lifespan_lo_llama_tras_los_gateways(monkeypatch):
    orden = []
    monkeypatch.setattr(main, "print_startup_banner", lambda: None)
    monkeypatch.setattr(
        "app.services.gateways.initialize_gateways",
        lambda: orden.append("gateways"),
    )
    monkeypatch.setattr(main, "vaciar_al_arrancar", lambda **_k: orden.append("outbox"))
    for nombre in (
        "close_rules_kafka_producer",
        "close_geofences_kafka_producer",
        "close_mobility_kafka_producer",
    ):
        monkeypatch.setattr(main, nombre, lambda: None)
    monkeypatch.setattr(main.control_plane, "cerrar", lambda: None)

    async def _arrancar():
        async with main.lifespan(main.app):
            pass

    asyncio.run(_arrancar())

    assert orden == ["gateways", "outbox"]
