"""El `after_commit` consume lo que `before_flush` anotó de los shares de
Teams — NEXUS-S3-05a T5.

Revocar va por `revoke_shares_for`; alargar o quitar la fecha va por
`rewrite_shared_windows`. Nada se escribe en Valkey antes del commit
(inv-3f617d0b), y `revoke_shares_for` no tiene más llamador que el
`after_commit` de `session_revocation.py`.

NEXUS-S3-05f: `revoke_shares_for` ya no escribe en el store. Reclama las filas
que `before_flush` dejó en `revocation_outbox` con `vaciar_pendientes`, cuya
`_aplicar_fila` escribe `:revoked`; si Valkey falla tras los reintentos, la
fila se queda para el arranque o la próxima emisión del viewer.
"""

import ast
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from app.services import session_revocation
from app.services.scope_store import (
    ScopePurpose,
    ScopeStore,
    revoked_key,
    scope_keys,
)
from app.services.session_revocation import (
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
    ventanas_compartidas_de,
)
from app.utils.datetime import utcnow
from tests import test_session_revocation_viewers as _viewers
from tests.test_scope_store import INDEX_SECRET, FakeValkey

escena = _viewers.escena
NOW = _viewers.NOW


class StoreEspia:
    def __init__(self):
        self.revocadas = []
        self.reescritas = []

    def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
        self.revocadas.append((subject_id, purpose, mark_revoked))
        return []

    def rewrite_shared_windows(self, subject_id, *, devices, units, purpose=None):
        self.reescritas.append((subject_id, dict(devices), dict(units)))
        return len(devices) + len(units)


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
def share(db_session, escena):
    s = escena["share"]
    db_session.refresh(s)
    return s


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_pausar_o_revocar_revoca_tras_el_commit(
    db_session, escena, share, espia, estado
):
    share.status = estado
    db_session.flush()
    # Antes del commit, nada en Valkey.
    assert espia.revocadas == [] and espia.reescritas == []

    db_session.commit()

    esperados = {escena["viewer"].id, escena["vencido"].id}
    assert {v for v, _, _ in espia.revocadas} == esperados
    assert {(p, m) for _, p, m in espia.revocadas} == {(ScopePurpose.SESSION, estado)}
    assert espia.reescritas == []
    assert _SHARES_REVOCAR not in db_session.info


def test_acortar_revoca_con_shortened(db_session, escena, share, espia):
    share.expires_at = share.expires_at - timedelta(days=2)
    db_session.commit()

    assert {m for _, _, m in espia.revocadas} == {"shortened"}
    assert escena["sharer"].id not in {v for v, _, _ in espia.revocadas}
    assert espia.reescritas == []


def test_de_null_a_fecha_revoca(db_session, share, espia):
    share.expires_at = None
    db_session.commit()
    espia.reescritas.clear()

    share.expires_at = utcnow() + timedelta(days=30)
    db_session.commit()

    assert {m for _, _, m in espia.revocadas} == {"shortened"}
    assert espia.reescritas == []


def test_alargar_reescribe_y_no_revoca(db_session, escena, share, espia):
    nuevo = utcnow().replace(microsecond=0) + timedelta(days=30)
    share.expires_at = nuevo
    db_session.commit()

    assert espia.revocadas == []
    assert [v for v, _, _ in espia.reescritas] == [escena["viewer"].id]
    _, _, unidades = espia.reescritas[0]
    ventana = unidades[escena["unidad"].unit_ref]
    assert ventana.windows[-1].end.replace(tzinfo=None) == nuevo.replace(tzinfo=None)
    assert _SHARES_REESCRIBIR not in db_session.info


def test_quitar_la_fecha_reescribe_y_no_revoca(db_session, escena, share, espia):
    share.expires_at = None  # clear_expires_at=true
    db_session.commit()

    assert espia.revocadas == []
    assert [v for v, _, _ in espia.reescritas] == [escena["viewer"].id]


def test_alargar_y_pausar_en_la_misma_transaccion_solo_revoca(db_session, share, espia):
    share.expires_at = utcnow() + timedelta(days=30)
    db_session.flush()
    share.status = "paused"
    db_session.commit()

    assert {m for _, _, m in espia.revocadas} == {"paused"}
    assert espia.reescritas == []


def test_el_rollback_no_revoca_nada(db_session, share, espia):
    share.status = "paused"
    db_session.flush()
    db_session.rollback()

    assert espia.revocadas == [] and espia.reescritas == []


def test_un_store_roto_no_rompe_el_commit(db_session, share, monkeypatch):
    monkeypatch.setattr(session_revocation, "_dormir", lambda _s: None)

    def roto():
        raise RuntimeError("Valkey no configurado")

    session_revocation.usar_store(roto)
    try:
        share.status = "revoked"
        db_session.commit()  # no lanza
    finally:
        session_revocation.usar_store(None)

    db_session.refresh(share)
    assert share.status == "revoked"


def _outbox(db):
    from sqlalchemy import select

    from app.models.revocation_outbox import RevocationOutbox

    t = RevocationOutbox.__table__
    return db.execute(select(t.c.viewer_user_id, t.c.reason, t.c.attempts)).all()


def test_el_commit_vacia_sus_filas_del_outbox(db_session, escena, share, espia):
    """NEXUS-S3-05f T5: el `after_commit` reclama las filas que `before_flush`
    insertó, escribe `:revoked` y las borra."""
    share.status = "paused"
    db_session.flush()
    assert len(_outbox(db_session)) == 2

    db_session.commit()

    assert {v for v, _, _ in espia.revocadas} == {
        escena["viewer"].id,
        escena["vencido"].id,
    }
    assert _outbox(db_session) == []


def test_un_fallo_en_el_after_commit_deja_las_filas(
    db_session, escena, share, monkeypatch
):
    """Criterio 5: Valkey caído tras el commit → el cambio queda confirmado,
    las filas siguen en el outbox con sus intentos y nada se propaga."""
    monkeypatch.setattr(session_revocation, "_dormir", lambda _s: None)

    class Caido:
        def revoke_all_for_subject(self, *_a, **_k):
            raise ConnectionError("valkey caído")

    session_revocation.usar_store(lambda: Caido())
    try:
        share.status = "revoked"
        db_session.commit()  # no lanza
    finally:
        session_revocation.usar_store(None)

    db_session.refresh(share)
    assert share.status == "revoked"
    filas = _outbox(db_session)
    assert {v for v, _, _ in filas} == {escena["viewer"].id, escena["vencido"].id}
    assert {(r, a) for _, r, a in filas} == {
        ("revoked", 1 + len(session_revocation.REINTENTOS_ESPERAS))
    }


def test_alargar_reescribe_en_sitio_con_el_store_real(
    db_session, escena, share, monkeypatch
):
    """Con `ScopeStore` real: la ventana del viewer se sobrescribe, el TTL no
    cambia y no aparece `:revoked`."""
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    valkey = FakeValkey()
    store = ScopeStore(valkey)
    viewer = escena["viewer"].id
    viejas = ventanas_compartidas_de(
        db_session.connection(), {(share.team_id, share.member_id)}, now=NOW
    )[viewer]
    ref = uuid4()
    store.write_scope(
        ref,
        subject_id=viewer,
        devices=viejas.devices,
        units=viejas.units,
        token_ttl_seconds=600,
    )
    _, unit_key = scope_keys(ref)
    campo = str(escena["unidad"].unit_ref)
    antes = valkey.hashes[unit_key][campo]
    ttls_antes = dict(valkey.ttls)

    session_revocation.usar_store(lambda: store)
    try:
        share.expires_at = utcnow() + timedelta(days=30)
        db_session.commit()
    finally:
        session_revocation.usar_store(None)

    assert valkey.hashes[unit_key][campo] != antes
    assert '"access":"shared"' in valkey.hashes[unit_key][campo]
    assert valkey.ttls == ttls_antes
    assert revoked_key(ref) not in valkey.strings


def test_revoke_shares_for_solo_se_llama_desde_el_after_commit():
    """Criterio 1: en `app/` el único llamador de `revoke_shares_for` es
    `_revocar_shares_anotados`, que solo corre desde `_revocar_lo_anotado`
    (el `after_commit`)."""
    raiz = Path(__file__).resolve().parent.parent / "app"
    llamadores = []
    for archivo in raiz.rglob("*.py"):
        arbol = ast.parse(archivo.read_text(encoding="utf-8"))
        for funcion in ast.walk(arbol):
            if not isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for nodo in ast.walk(funcion):
                if not isinstance(nodo, ast.Call):
                    continue
                f = nodo.func
                nombre = (
                    f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                )
                if nombre == "revoke_shares_for":
                    llamadores.append(
                        (archivo.relative_to(raiz).as_posix(), funcion.name)
                    )

    assert llamadores == [
        ("services/session_revocation.py", "_revocar_shares_anotados")
    ]

    # Y `_revocar_shares_anotados` solo lo llama el `after_commit`.
    fuente = (raiz / "services" / "session_revocation.py").read_text(encoding="utf-8")
    arbol = ast.parse(fuente)
    quien = [
        funcion.name
        for funcion in ast.walk(arbol)
        if isinstance(funcion, ast.FunctionDef)
        for nodo in ast.walk(funcion)
        if isinstance(nodo, ast.Call)
        and getattr(nodo.func, "id", None) == "_revocar_shares_anotados"
    ]
    assert quien == ["_revocar_lo_anotado"]
