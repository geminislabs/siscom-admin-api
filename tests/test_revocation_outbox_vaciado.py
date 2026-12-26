"""`vaciar_pendientes` y `_aplicar_fila` — NEXUS-S3-05f T4.

El vaciado lee `revocation_outbox` con FOR UPDATE SKIP LOCKED en su propia
conexión (aquí, un SAVEPOINT sobre la conexión del harness), escribe
`:revoked` en Valkey, borra lo aplicado y anota el fallo en lo demás.
"""

import ast
import pathlib
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.revocation_outbox import RevocationOutbox
from app.services import revocation_outbox, session_revocation
from app.services.revocation_outbox import Resultado, vaciar_pendientes
from app.services.scope_store import (
    ScopePurpose,
    ScopeStore,
    owner_key,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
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


def _alcance_vivo(store, viewer):
    ref = uuid4()
    store.write_scope(
        ref, subject_id=viewer, devices={}, units={}, token_ttl_seconds=600
    )
    # write_scope no crea hashes vacíos: se ponen a mano para ver que se borran.
    for key in scope_keys(ref):
        store.client.hashes[key] = {"x": "y"}
    return ref


def _fila(db, viewer, reason="revoked", scope_ref=None):
    fila = RevocationOutbox(
        id=uuid4(), viewer_user_id=viewer, reason=reason, scope_ref=scope_ref
    )
    db.add(fila)
    db.flush()
    return fila.id


def _en_base(db):
    t = RevocationOutbox.__table__
    return {
        r.id: r
        for r in db.execute(
            select(t.c.id, t.c.viewer_user_id, t.c.attempts, t.c.last_error)
        ).all()
    }


class _StoreCaido:
    def revoke_all_for_subject(self, *_a, **_k):
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")

    def revoke_scope(self, *_a, **_k):
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")


def test_aplica_revoked_con_ttl_borra_hashes_y_la_fila(db_session, store, fake):
    viewer = uuid4()
    ref = _alcance_vivo(store, viewer)
    fila_id = _fila(db_session, viewer, "paused")

    res = vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=store
    )

    assert res == Resultado(aplicadas=[fila_id], pendientes=[])
    assert fake.strings[revoked_key(ref)] == "paused"
    assert fake.ttls[revoked_key(ref)] == revoked_marker_ttl()
    for key in scope_keys(ref):
        assert key not in fake.hashes
    assert owner_key(viewer, ScopePurpose.SESSION) not in fake.sets
    assert _en_base(db_session) == {}


def test_scope_ref_concreto_revoca_solo_ese_ref(db_session, store, fake):
    viewer = uuid4()
    ref, otro = _alcance_vivo(store, viewer), _alcance_vivo(store, viewer)
    _fila(db_session, viewer, "shortened", scope_ref=ref)

    res = vaciar_pendientes(ids=None, bind=db_session.get_bind(), store=store)

    assert len(res.aplicadas) == 1
    assert fake.strings[revoked_key(ref)] == "shortened"
    assert fake.ttls[revoked_key(ref)] == revoked_marker_ttl()
    assert revoked_key(otro) not in fake.strings
    for key in scope_keys(otro):
        assert key in fake.hashes


def test_valkey_caido_deja_la_fila_con_attempts_y_error_sin_pii(db_session):
    viewer = uuid4()
    fila_id = _fila(db_session, viewer)

    for intento in (1, 2):
        res = vaciar_pendientes(
            viewer_user_id=viewer, bind=db_session.get_bind(), store=_StoreCaido()
        )
        assert res == Resultado(aplicadas=[], pendientes=[fila_id])
        fila = _en_base(db_session)[fila_id]
        assert fila.attempts == intento
        assert fila.last_error == "ConnectionError"


def test_store_que_no_se_puede_obtener_deja_pendientes(db_session):
    def _falla():
        raise RuntimeError("sin pool")

    session_revocation.usar_store(_falla)
    fila_id = _fila(db_session, uuid4())

    res = vaciar_pendientes(bind=db_session.get_bind())

    assert res.pendientes == [fila_id]
    assert _en_base(db_session)[fila_id].last_error == "RuntimeError"


def test_sin_store_explicito_usa_el_de_session_revocation(db_session, store):
    session_revocation.usar_store(lambda: store)
    fila_id = _fila(db_session, uuid4())

    assert vaciar_pendientes(bind=db_session.get_bind()).aplicadas == [fila_id]


def test_filtra_por_viewer_y_no_toca_las_de_otro(db_session, store):
    viewer, otro = uuid4(), uuid4()
    _fila(db_session, viewer)
    ajena = _fila(db_session, otro)

    res = vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=store
    )

    assert len(res.aplicadas) == 1
    quedan = _en_base(db_session)
    assert set(quedan) == {ajena}
    assert quedan[ajena].attempts == 0


def test_filtra_por_ids(db_session, store):
    a, b = _fila(db_session, uuid4()), _fila(db_session, uuid4())

    res = vaciar_pendientes(ids=[a], bind=db_session.get_bind(), store=store)

    assert res.aplicadas == [a]
    assert set(_en_base(db_session)) == {b}


def test_ids_vacio_no_hace_nada(db_session):
    _fila(db_session, uuid4())

    res = vaciar_pendientes(ids=[], bind=db_session.get_bind(), store=_StoreCaido())

    assert res == Resultado()
    assert len(_en_base(db_session)) == 1


def test_motivos_definidos_en_el_servicio():
    assert set(revocation_outbox.MOTIVOS) == {
        "paused",
        "revoked",
        "shortened",
        "membership_ended",
        "unit_right_lost",
        "unit_device_changed",
    }


def test_motivo_de_gps_reasignado_es_un_motivo_valido():
    """NEXUS-S3-BLK-02: reasignar el GPS de una unidad compartida tiene motivo
    propio, aceptado por el `Literal` y por `MOTIVOS` (la base no tiene CHECK)."""
    from typing import get_args

    assert "unit_device_changed" in revocation_outbox.MOTIVOS
    assert set(get_args(revocation_outbox.Motivo)) == set(revocation_outbox.MOTIVOS)


def test_motivo_de_derecho_perdido_es_un_motivo_valido():
    """El motivo que encola `_anotar_shares` para NEXUS-S3-05b3 está en MOTIVOS."""
    from app.services import session_revocation

    assert session_revocation._MOTIVO_DERECHO_PERDIDO == "unit_right_lost"
    assert session_revocation._MOTIVO_DERECHO_PERDIDO in revocation_outbox.MOTIVOS


def test_aplicar_fila_solo_la_llama_vaciar_pendientes():
    """Única escritura del outbox en Valkey (inv-3f617d0b)."""
    raiz = pathlib.Path(__file__).resolve().parents[1] / "app"
    llamadas = []
    for ruta in raiz.rglob("*.py"):
        arbol = ast.parse(ruta.read_text(encoding="utf-8"))
        for fn in ast.walk(arbol):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for nodo in ast.walk(fn):
                if isinstance(nodo, ast.Call) and (
                    getattr(nodo.func, "id", None) == "_aplicar_fila"
                    or getattr(nodo.func, "attr", None) == "_aplicar_fila"
                ):
                    llamadas.append((ruta.name, fn.name))
    assert llamadas == [("revocation_outbox.py", "vaciar_pendientes")]


def test_cada_fila_pendiente_emite_la_metrica_con_su_motivo(db_session, monkeypatch):
    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )
    viewer = uuid4()
    _fila(db_session, viewer, "paused")
    _fila(db_session, viewer, "shortened")

    vaciar_pendientes(
        viewer_user_id=viewer, bind=db_session.get_bind(), store=_StoreCaido()
    )

    assert sorted(metricas) == ["paused", "shortened"]


def test_sin_fallos_o_con_medir_fallos_false_no_emite(db_session, store, monkeypatch):
    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )
    _fila(db_session, uuid4())
    vaciar_pendientes(bind=db_session.get_bind(), store=store)
    _fila(db_session, uuid4())
    vaciar_pendientes(
        bind=db_session.get_bind(), store=_StoreCaido(), medir_fallos=False
    )

    assert metricas == []
