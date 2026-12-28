"""Outbox transaccional de revocaciones, de punta a punta — NEXUS-S3-05f T9.

Recorre el ciclo completo contra PostgreSQL real con el store de Valkey falso
que se inyecta con `session_revocation.usar_store`:

(a) pausar o revocar un share inserta la fila en la misma transacción; un
    rollback no deja ninguna.
(b) Valkey caído en el `after_commit`: tras los reintentos la fila queda con
    `attempts` y `last_error`, se escribe el log y se suma la métrica.
(c) la siguiente emisión de data token de ese viewer escribe `:revoked` con
    `revoked_marker_ttl()` y borra la fila.
(d) con Valkey caído, la emisión de ese viewer da 503 y la de otro viewer sin
    pendientes da 200.
(e) dos workers en paralelo sobre `vaciar_pendientes` escriben una sola vez
    cada fila (SKIP LOCKED). Corre fuera de `db_session`, con filas
    confirmadas que se borran al terminar (solo de `revocation_outbox`).
(f) el vaciado al arrancar consume lo pendiente.
(g) el camino feliz no deja filas.

Y dos guardas estáticas sobre `app/`:
- inv-3f617d0b: ninguna escritura de revocación en Valkey fuera del
  `after_commit` y de `vaciar_pendientes`.
- inv-aa3bb2c7: ningún DELETE sobre `team.team_members` ni `team.team_shares`.

Los tests unitarios de cada pieza viven en `test_revocation_outbox_*.py`.
"""

import ast
import logging
import re
import threading
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import status
from sqlalchemy import delete, insert, select

from app.api.deps import (
    get_current_user_full,
    get_data_token_issuer,
    get_scope_store,
)
from app.main import app
from app.models.revocation_outbox import RevocationOutbox
from app.services import session_revocation
from app.services.revocation_outbox import (
    Resultado,
    contar_pendientes,
    vaciar_al_arrancar,
    vaciar_pendientes,
)
from app.services.scope_store import (
    ScopeStore,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from tests import test_session_revocation_viewers as _viewers
from tests.test_scope_store import INDEX_SECRET, FakeValkey

escena = _viewers.escena

_TABLA = RevocationOutbox.__table__
_APP = Path(__file__).resolve().parents[1] / "app"


# ---------------------------------------------------------------------------
# Fixtures y ayudas
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture(autouse=True)
def _sin_esperas(monkeypatch):
    """Los reintentos del `after_commit` no duermen de verdad; se anotan."""
    esperas = []
    monkeypatch.setattr(session_revocation, "_dormir", esperas.append)
    return esperas


@pytest.fixture
def fake():
    return FakeValkey()


@pytest.fixture
def store(monkeypatch, fake):
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    return ScopeStore(fake)


class _ValkeySinRevocar(ScopeStore):
    """Valkey que deja emitir pero falla al escribir revocaciones. El mensaje
    lleva credenciales a propósito: no deben llegar a `last_error` ni al log."""

    def revoke_all_for_subject(self, *_a, **_k):
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")

    def revoke_scope(self, *_a, **_k):
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")


@pytest.fixture
def valkey_caido(store, fake):
    """`after_commit` con Valkey caído para revocaciones (mismo Valkey falso)."""
    caido = _ValkeySinRevocar(fake)
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: caido)
    yield caido
    session_revocation.usar_store(previo)


@pytest.fixture
def valkey_vivo(store):
    previo = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(previo)


@pytest.fixture
def issuer(monkeypatch):
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64",
        generate_ed25519_keypair_b64()[0],
    )
    return DataTokenIssuer()


@pytest.fixture
def metricas(monkeypatch):
    llamadas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", llamadas.append
    )
    return llamadas


@pytest.fixture
def share(db_session, escena):
    s = escena["share"]
    db_session.refresh(s)
    return s


def _filas(db):
    return {
        r.viewer_user_id: r
        for r in db.execute(
            select(
                _TABLA.c.id,
                _TABLA.c.viewer_user_id,
                _TABLA.c.reason,
                _TABLA.c.scope_ref,
                _TABLA.c.attempts,
                _TABLA.c.last_error,
            )
        ).all()
    }


def _alcance_vivo(scope_store, viewer):
    ref = uuid4()
    scope_store.write_scope(
        ref, subject_id=viewer, devices={}, units={}, token_ttl_seconds=600
    )
    # write_scope no crea hashes vacíos: se ponen a mano para ver que se borran.
    for key in scope_keys(ref):
        scope_store.client.hashes[key] = {"x": "y"}
    return ref


def _emitir(client, user, emisor, scope_store):
    app.dependency_overrides[get_data_token_issuer] = lambda: emisor
    app.dependency_overrides[get_scope_store] = lambda: scope_store
    app.dependency_overrides[get_current_user_full] = lambda: user
    return client.post("/api/v1/auth/data-token")


def _dejar_pendiente(db, share, estado="revoked"):
    """Estrecha el share con Valkey caído: el commit confirma y las filas se
    quedan en el outbox (lo que hace (b))."""
    share.status = estado
    db.commit()


# ---------------------------------------------------------------------------
# (a) la fila nace en la transacción del cambio
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_a_pausar_o_revocar_inserta_la_fila_en_la_misma_transaccion(
    db_session, escena, share, fake, valkey_vivo, estado
):
    share.status = estado
    db_session.flush()

    # Antes del commit: la fila ya está, en la misma transacción que el
    # cambio, y Valkey no se ha tocado (inv-3f617d0b).
    filas = _filas(db_session)
    assert set(filas) == {escena["viewer"].id, escena["vencido"].id}
    assert {(f.reason, f.scope_ref, f.attempts) for f in filas.values()} == {
        (estado, None, 0)
    }
    # Nunca quien comparte ni otra marca (inv-92f86dc3).
    assert escena["sharer"].id not in filas
    assert escena["ajeno"].id not in filas
    assert fake.strings == {}
    assert set(db_session.info.get(session_revocation._OUTBOX_IDS, [])) == {
        f.id for f in filas.values()
    }


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_a_rollback_no_deja_ninguna_fila(db_session, share, fake, valkey_vivo, estado):
    share.status = estado
    db_session.flush()
    assert len(_filas(db_session)) == 2

    db_session.rollback()

    assert _filas(db_session) == {}
    assert session_revocation._OUTBOX_IDS not in db_session.info
    assert fake.strings == {}
    db_session.refresh(share)
    assert share.status == "active"


# ---------------------------------------------------------------------------
# (b) Valkey cae tras el commit
# ---------------------------------------------------------------------------


def test_b_fallo_en_after_commit_deja_la_fila_con_log_y_metrica(
    db_session, escena, share, valkey_caido, metricas, caplog, _sin_esperas
):
    with caplog.at_level(logging.ERROR, logger=session_revocation.__name__):
        _dejar_pendiente(db_session, share, "revoked")  # no lanza

    # El cambio quedó confirmado.
    db_session.refresh(share)
    assert share.status == "revoked"

    # Un intento y uno más tras cada espera corta.
    intentos = 1 + len(session_revocation.REINTENTOS_ESPERAS)
    assert _sin_esperas == list(session_revocation.REINTENTOS_ESPERAS)
    assert session_revocation.REINTENTOS_ESPERAS == (0.05, 0.1, 0.2)

    filas = _filas(db_session)
    viewers = {escena["viewer"].id, escena["vencido"].id}
    assert set(filas) == viewers
    for fila in filas.values():
        assert fila.attempts == intentos
        # Solo el tipo: el mensaje traía host y credenciales.
        assert fila.last_error == "ConnectionError"

    registros = [r for r in caplog.records if r.msg == "revocation_marker_failed"]
    assert {r.extra_data["viewer_user_id"] for r in registros} == {
        str(v) for v in viewers
    }
    assert {(r.extra_data["reason"], r.extra_data["attempts"]) for r in registros} == {
        ("revoked", intentos)
    }
    assert "secreto" not in caplog.text

    # Una métrica por fila, con su motivo y una sola vez (no por intento).
    assert metricas == ["revoked", "revoked"]


# ---------------------------------------------------------------------------
# (c) la siguiente emisión la aplica
# ---------------------------------------------------------------------------


def test_c_la_siguiente_emision_escribe_revoked_y_borra_la_fila(
    authenticated_client, db_session, escena, share, store, fake, issuer, valkey_caido
):
    viewer = escena["viewer"]
    ref = _alcance_vivo(store, viewer.id)
    _dejar_pendiente(db_session, share, "paused")
    assert revoked_key(ref) not in fake.strings

    # Valkey vuelve: la emisión usa el store real.
    res = _emitir(authenticated_client, viewer, issuer, store)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert fake.strings[revoked_key(ref)] == "paused"
    assert fake.ttls[revoked_key(ref)] == revoked_marker_ttl()
    for key in scope_keys(ref):
        assert key not in fake.hashes
    # Solo se vació lo del viewer que pidió: la del otro sigue, intacta.
    filas = _filas(db_session)
    assert set(filas) == {escena["vencido"].id}
    assert filas[escena["vencido"].id].attempts == 1 + len(
        session_revocation.REINTENTOS_ESPERAS
    )


# ---------------------------------------------------------------------------
# (d) Valkey sigue caído: falla cerrada solo para quien tiene pendientes
# ---------------------------------------------------------------------------


def test_d_con_valkey_caido_el_viewer_con_pendientes_da_503_y_otro_da_200(
    authenticated_client,
    db_session,
    escena,
    share,
    issuer,
    valkey_caido,
    caplog,
):
    _dejar_pendiente(db_session, share, "revoked")
    antes = _filas(db_session)[escena["viewer"].id].attempts

    with caplog.at_level(logging.ERROR):
        res = _emitir(authenticated_client, escena["viewer"], issuer, valkey_caido)

    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, res.text
    assert "auth.data_token.revocation_pending" in caplog.messages
    assert "token" not in res.json()
    assert _filas(db_session)[escena["viewer"].id].attempts == antes + 1

    # Quien comparte no tiene pendientes: emite aunque haya ajenas.
    sharer = escena["sharer"]
    assert sharer.id not in _filas(db_session)
    res = _emitir(authenticated_client, sharer, issuer, valkey_caido)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["token"]
    # Y no tocó las filas de los demás.
    assert set(_filas(db_session)) == {escena["viewer"].id, escena["vencido"].id}


# ---------------------------------------------------------------------------
# (e) dos workers en paralelo: una escritura por fila
# ---------------------------------------------------------------------------


class _StoreContador:
    """Cuenta escrituras por viewer, seguro entre hilos. Opcionalmente se
    detiene en la primera escritura hasta que lo suelten."""

    def __init__(self, *, retener=False, pausa=0.0):
        self._lock = threading.Lock()
        self.escrituras = Counter()
        self.por_hilo = Counter()
        self.tomado = threading.Event()
        self.soltar = threading.Event()
        self._retener = retener
        self._pausa = pausa

    def revoke_all_for_subject(self, subject_id, purpose=None, *, mark_revoked=None):
        with self._lock:
            self.escrituras[subject_id] += 1
            self.por_hilo[threading.current_thread().name] += 1
            primera = not self.tomado.is_set()
            self.tomado.set()
        if self._retener and primera:
            assert self.soltar.wait(timeout=10), "nadie soltó al worker 1"
        if self._pausa:
            time.sleep(self._pausa)
        return []

    def revoke_scope(self, scope_ref, *, mark_revoked=None):  # pragma: no cover
        raise AssertionError("las filas de 05f llevan scope_ref NULL")


@pytest.fixture
def filas_confirmadas(_engine):
    """Filas de `revocation_outbox` confirmadas de verdad, fuera del harness.
    Al terminar se borran explícitamente; solo de esta tabla."""
    creadas = []

    def _crear(n):
        filas = [
            {"id": uuid4(), "viewer_user_id": uuid4(), "reason": "revoked"}
            for _ in range(n)
        ]
        with _engine.begin() as conn:
            conn.execute(insert(_TABLA), filas)
        creadas.extend(f["id"] for f in filas)
        return filas

    yield _crear
    if creadas:
        with _engine.begin() as conn:
            conn.execute(delete(_TABLA).where(_TABLA.c.id.in_(creadas)))


def _quedan(engine, ids):
    with engine.connect() as conn:
        return set(
            conn.execute(select(_TABLA.c.id).where(_TABLA.c.id.in_(ids))).scalars()
        )


def test_e_el_segundo_worker_salta_la_fila_bloqueada(_engine, filas_confirmadas):
    filas = filas_confirmadas(3)
    ids = [f["id"] for f in filas]
    store = _StoreContador(retener=True)
    resultados = {}

    def _worker1():
        resultados["w1"] = vaciar_pendientes(ids=ids, bind=_engine, store=store)

    hilo = threading.Thread(target=_worker1, name="w1")
    hilo.start()
    try:
        # El worker 1 ya tiene las filas con FOR UPDATE y está escribiendo.
        assert store.tomado.wait(timeout=10)

        # El worker 2 las salta (SKIP LOCKED) sin esperar ni escribir.
        inicio = time.monotonic()
        resultados["w2"] = vaciar_pendientes(ids=ids, bind=_engine, store=store)
        assert time.monotonic() - inicio < 5
        assert resultados["w2"] == Resultado()

        # El recuento de la emisión no usa SKIP LOCKED: la bloqueada cuenta.
        assert (
            contar_pendientes(viewer_user_id=filas[0]["viewer_user_id"], bind=_engine)
            == 1
        )
    finally:
        store.soltar.set()
        hilo.join(timeout=10)

    assert not hilo.is_alive()
    assert sorted(resultados["w1"].aplicadas) == sorted(ids)
    assert store.escrituras == Counter({f["viewer_user_id"]: 1 for f in filas})
    assert store.por_hilo == Counter({"w1": 3})
    assert _quedan(_engine, ids) == set()


def test_e_dos_workers_a_la_vez_escriben_una_vez_cada_fila(_engine, filas_confirmadas):
    filas = filas_confirmadas(30)
    ids = [f["id"] for f in filas]
    store = _StoreContador(pausa=0.002)
    salida = threading.Barrier(2)
    resultados, errores = {}, []

    def _worker(nombre):
        try:
            salida.wait(timeout=10)
            resultados[nombre] = vaciar_pendientes(ids=ids, bind=_engine, store=store)
        except Exception as exc:  # pragma: no cover - se reporta abajo
            errores.append(exc)

    hilos = [threading.Thread(target=_worker, args=(n,), name=n) for n in ("w1", "w2")]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=30)

    assert errores == []
    assert all(not h.is_alive() for h in hilos)
    a, b = set(resultados["w1"].aplicadas), set(resultados["w2"].aplicadas)
    assert a.isdisjoint(b)
    assert a | b == set(ids)
    assert resultados["w1"].pendientes == resultados["w2"].pendientes == []
    assert store.escrituras == Counter({f["viewer_user_id"]: 1 for f in filas})
    assert _quedan(_engine, ids) == set()


# ---------------------------------------------------------------------------
# (f) el vaciado al arrancar
# ---------------------------------------------------------------------------


def test_f_el_vaciado_al_arrancar_consume_las_pendientes(
    db_session, escena, share, store, fake, valkey_caido
):
    refs = {
        escena["viewer"].id: _alcance_vivo(store, escena["viewer"].id),
        escena["vencido"].id: _alcance_vivo(store, escena["vencido"].id),
    }
    _dejar_pendiente(db_session, share, "paused")
    assert set(_filas(db_session)) == set(refs)

    # Lo que hace el lifespan, con el bind del test y Valkey ya de vuelta.
    res = vaciar_al_arrancar(bind=db_session.get_bind(), store=store)

    assert len(res.aplicadas) == 2 and res.pendientes == []
    for ref in refs.values():
        assert fake.strings[revoked_key(ref)] == "paused"
        assert fake.ttls[revoked_key(ref)] == revoked_marker_ttl()
    assert _filas(db_session) == {}


# ---------------------------------------------------------------------------
# (g) camino feliz
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_g_camino_feliz_no_deja_filas(
    db_session, escena, share, store, fake, valkey_vivo, metricas, _sin_esperas, estado
):
    ref = _alcance_vivo(store, escena["viewer"].id)
    del_sharer = _alcance_vivo(store, escena["sharer"].id)

    share.status = estado
    db_session.commit()

    assert _filas(db_session) == {}
    assert fake.strings[revoked_key(ref)] == estado
    assert fake.ttls[revoked_key(ref)] == revoked_marker_ttl()
    assert revoked_key(del_sharer) not in fake.strings
    assert _sin_esperas == [] and metricas == []
    assert session_revocation._OUTBOX_IDS not in db_session.info


def test_g_acortar_no_deja_filas(db_session, escena, share, store, fake, valkey_vivo):
    from datetime import timedelta

    ref = _alcance_vivo(store, escena["viewer"].id)

    share.expires_at = share.expires_at - timedelta(days=2)
    db_session.commit()

    assert _filas(db_session) == {}
    assert fake.strings[revoked_key(ref)] == "shortened"


# ---------------------------------------------------------------------------
# inv-3f617d0b: revocar en Valkey solo tras el commit
# ---------------------------------------------------------------------------

# Métodos del store que escriben revocaciones, y envoltorios que los llaman.
_ESCRITURAS = {
    "revoke_all_for_subject",
    "revoke_scope",
    "revoke_sessions_for_user",
    "revoke_shares_for_unit",
    "revoke_shares_for_unit_best_effort",
    "best_effort_revoke",
    "_aplicar_fila",
}

# Inventario exacto de quién escribe revocaciones en Valkey dentro de `app/`.
# Una entrada nueva rompe este test: hay que justificarla contra la invariante.
_ESCRITORES_PERMITIDOS = {
    # Camino 2: el vaciado del outbox, única escritura de shares de Teams.
    ("services/revocation_outbox.py", "_aplicar_fila"),
    ("services/revocation_outbox.py", "vaciar_pendientes"),
    # Camino 1: el `after_commit` (usuarios, unidades, organizaciones).
    ("services/session_revocation.py", "_revocar_lo_anotado"),
    # Envoltorios del store, sin decisión propia.
    ("services/data_token_issuance.py", "revoke_shares_for_unit"),
    ("services/data_token_issuance.py", "best_effort_revoke"),
    ("services/data_token_issuance.py", "revoke_sessions_for_user"),
    ("services/data_token_issuance.py", "revoke_shares_for_unit_best_effort"),
    # Anteriores a 05f y fuera de su alcance: cierre de sesión del propio
    # usuario (logout, cambio de contraseña) y enlaces compartidos
    # (ScopePurpose.SHARE) desde endpoints. No dependen de un cambio en la
    # base que se pueda deshacer. Deuda registrada en el informe de 05f.
    ("api/v1/endpoints/auth.py", "_revocar_todas_las_sesiones"),
    ("api/v1/endpoints/auth.py", "logout_user"),
    ("api/v1/endpoints/units.py", "*"),
    ("api/v1/endpoints/devices.py", "*"),
    ("api/v1/endpoints/unit_devices.py", "*"),
}


def _visitar(nodo, funcion, rel, nombres, encontradas):
    if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
        funcion = nodo.name
    if isinstance(nodo, ast.Call):
        f = nodo.func
        nombre = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        if nombre in nombres:
            encontradas.add((rel, funcion, nombre, nodo))
    for hijo in ast.iter_child_nodes(nodo):
        _visitar(hijo, funcion, rel, nombres, encontradas)


def _llamadas(nombres):
    """`(ruta relativa a app/, función más interna, nombre, nodo)` de cada
    llamada a `nombres` en `app/` (fuera de migraciones)."""
    encontradas = set()
    for ruta in _APP.rglob("*.py"):
        if "migrations" in ruta.parts:
            continue
        arbol = ast.parse(ruta.read_text(encoding="utf-8"))
        rel = ruta.relative_to(_APP).as_posix()
        _visitar(arbol, "<módulo>", rel, nombres, encontradas)
    return encontradas


def test_inv_3f617d0b_ninguna_escritura_de_revocacion_fuera_de_los_dos_caminos():
    escritores = {(rel, fn) for rel, fn, _n, _c in _llamadas(_ESCRITURAS)}
    comodines = {rel for rel, fn in _ESCRITORES_PERMITIDOS if fn == "*"}
    sobrantes = {
        (rel, fn)
        for rel, fn in escritores
        if (rel, fn) not in _ESCRITORES_PERMITIDOS and rel not in comodines
    }
    assert sobrantes == set(), f"escritura de revocación no permitida: {sobrantes}"


def test_inv_3f617d0b_la_marca_de_share_solo_la_escribe_aplicar_fila():
    """`:revoked` con motivo de share (`mark_revoked=`) solo sale del vaciado."""
    con_marca = {
        (rel, fn)
        for rel, fn, _n, llamada in _llamadas(
            {"revoke_all_for_subject", "revoke_scope"}
        )
        if any(k.arg == "mark_revoked" for k in llamada.keywords)
    }
    assert con_marca == {("services/revocation_outbox.py", "_aplicar_fila")}


def test_inv_3f617d0b_los_listeners_previos_al_commit_no_escriben_en_valkey():
    """Ni `before_flush` ni `after_flush` ni el rollback tocan el store; y el
    envoltorio del `after_commit` de shares solo pasa por `vaciar_pendientes`."""
    fuente = (_APP / "services" / "session_revocation.py").read_text(encoding="utf-8")
    funciones = {
        n.name: n for n in ast.walk(ast.parse(fuente)) if isinstance(n, ast.FunctionDef)
    }
    prohibidas = _ESCRITURAS | {"_obtener_store", "rewrite_shared_windows"}
    for nombre in (
        "_anotar_shares",
        "_encolar_en_outbox",
        "_encolar_membresias_en_outbox",
        "_anotar",
        "_descartar",
    ):
        llamadas = {
            (
                n.func.attr
                if isinstance(n.func, ast.Attribute)
                else getattr(n.func, "id", None)
            )
            for n in ast.walk(funciones[nombre])
            if isinstance(n, ast.Call)
        }
        assert not (llamadas & prohibidas), (nombre, llamadas & prohibidas)
        assert "vaciar_pendientes" not in llamadas, nombre

    llamadas = {
        (
            n.func.attr
            if isinstance(n.func, ast.Attribute)
            else getattr(n.func, "id", None)
        )
        for n in ast.walk(funciones["revoke_shares_for"])
        if isinstance(n, ast.Call)
    }
    assert "vaciar_pendientes" in llamadas
    assert not (llamadas & (_ESCRITURAS | {"_obtener_store"}))

    # Y los listeners siguen enganchados donde toca.
    registro = ast.unparse(funciones["registrar"])
    for momento, funcion in (
        ("before_flush", "_anotar_shares"),
        ("after_flush", "_anotar"),
        ("after_commit", "_revocar_lo_anotado"),
    ):
        assert f"('{momento}', {funcion})" in registro


# ---------------------------------------------------------------------------
# inv-aa3bb2c7: las membresías y los shares no se borran
# ---------------------------------------------------------------------------

# NEXUS-S3-05b1 eliminó el último `db.delete(member)` heredado (`remove_member`):
# no se admite ningún borrado físico sobre `team.members` ni `team.team_shares`.
_DELETES_HEREDADOS: set[tuple[str, str]] = set()

_SQL_DELETE = re.compile(
    r"DELETE\s+FROM\s+(?:team\s*\.\s*)?team_(?:members|shares)\b", re.IGNORECASE
)


_VARIABLE_DE_TEAM = re.compile(
    r"(?:^|\.)(?:team_?)?(?:member|share|miembro|compartido)s?$", re.IGNORECASE
)


def _borrados_de_team():
    hallados = set()
    archivos = [p for p in _APP.rglob("*.py") if "migrations" not in p.parts]
    archivos.append(Path(__file__).resolve())
    for ruta in archivos:
        texto = ruta.read_text(encoding="utf-8")
        rel = (
            ruta.relative_to(_APP).as_posix()
            if _APP in ruta.parents
            else f"tests/{ruta.name}"
        )
        # SQL textual. (Este propio archivo lleva la regex como patrón, no como
        # SQL: se excluyen sus líneas `re.compile`.)
        for linea in texto.splitlines():
            if _SQL_DELETE.search(linea) and "re.compile" not in linea:
                hallados.add((rel, "<sql>"))

        arbol = ast.parse(texto)
        for funcion in ast.walk(arbol):
            if not isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for nodo in ast.walk(funcion):
                if not isinstance(nodo, ast.Call):
                    continue
                f = nodo.func
                fuente = ast.unparse(nodo)
                # delete(TeamMember) / delete(TeamShare) de SQLAlchemy.
                if getattr(f, "id", None) == "delete" and re.search(
                    r"\bTeam(Member|Share)\b", fuente
                ):
                    hallados.add((rel, funcion.name))
                # db.query(TeamMember)...delete()
                if (
                    isinstance(f, ast.Attribute)
                    and f.attr == "delete"
                    and not nodo.args
                    and re.search(r"query\(\s*Team(Member|Share)\b", fuente)
                ):
                    hallados.add((rel, funcion.name))
                # session.delete(<miembro o share>). Solo variables: un
                # `@router.delete("/…/members/…")` lleva una ruta, no una fila,
                # y `membership` es un OrganizationUser, no un miembro de team.
                if (
                    isinstance(f, ast.Attribute)
                    and f.attr == "delete"
                    and len(nodo.args) == 1
                    and isinstance(nodo.args[0], (ast.Name, ast.Attribute))
                    and _VARIABLE_DE_TEAM.search(ast.unparse(nodo.args[0]))
                ):
                    hallados.add((rel, funcion.name))
    return hallados


def test_inv_aa3bb2c7_ningun_delete_sobre_team_members_ni_team_shares():
    assert _borrados_de_team() == _DELETES_HEREDADOS
