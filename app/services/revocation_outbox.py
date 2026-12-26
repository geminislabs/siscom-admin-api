"""Vaciado del outbox transaccional de revocaciones (NEXUS-S3-05f).

`before_flush` (`session_revocation._encolar_en_outbox`) inserta, dentro de la
transacción del cambio, una fila de `revocation_outbox` por viewer que pierde
alcance. Este módulo es el **segundo y último** camino permitido para escribir
esas revocaciones en Valkey (inv-3f617d0b): `vaciar_pendientes`, que lee las
filas con `SELECT … FOR UPDATE SKIP LOCKED` en su propia conexión y
transacción, escribe en Valkey, borra las aplicadas y anota el fallo en las
demás.

La escritura en sí vive en `_aplicar_fila`, y solo `vaciar_pendientes` la llama.
Nunca se usa la sesión ORM del request: el vaciado corre después del commit
(after_commit), al arrancar y al inicio de `POST /auth/data-token`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Literal, Optional
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update

from app.models.revocation_outbox import DataTokenScopeRef, RevocationOutbox

logger = logging.getLogger(__name__)

# Motivos válidos de una fila. La base no tiene CHECK (migración 050): las
# historias que añadan motivos (05b1, 05b2, 05b3) los añaden aquí, sin migrar.
# `unit_right_lost` (05b3): quien comparte pierde el derecho sobre la unidad.
# `unit_device_changed` (BLK-02): el GPS de una unidad compartida se desasigna
# o se mueve a otra unidad; el viewer del share pierde el dispositivo.
Motivo = Literal[
    "paused",
    "revoked",
    "shortened",
    "membership_ended",
    "unit_right_lost",
    "unit_device_changed",
]
MOTIVOS: tuple[str, ...] = (
    "paused",
    "revoked",
    "shortened",
    "membership_ended",
    "unit_right_lost",
    "unit_device_changed",
)

# `last_error` guarda solo el tipo de la excepción, nunca su mensaje: el de un
# cliente de Valkey o de red puede llevar host, puerto o credenciales.
LAST_ERROR_MAX = 200

_tabla = RevocationOutbox.__table__
_refs = DataTokenScopeRef.__table__


@dataclass(frozen=True)
class Resultado:
    """Lo que hizo un vaciado: ids aplicados (y borrados) y los que siguen
    pendientes porque falló su escritura en Valkey. Las filas que otro worker
    tenía bloqueadas no aparecen en ninguna de las dos: no las tocó este."""

    aplicadas: list[UUID] = field(default_factory=list)
    pendientes: list[UUID] = field(default_factory=list)


def _error_seguro(exc: BaseException) -> str:
    return type(exc).__name__[:LAST_ERROR_MAX]


def _aplicar_fila(store: Any, fila: Any, refs_en_base: Iterable[UUID] = ()) -> None:
    """Escribe en Valkey la revocación de una fila del outbox.

    Única escritura de revocaciones de shares en Valkey (inv-3f617d0b); solo
    la llama `vaciar_pendientes`.

    - `scope_ref` NULL: todos los alcances SESSION del viewer, con
      `revoke_all_for_subject(viewer, SESSION, mark_revoked=reason)`: borra sus
      hashes y deja `:revoked` con `revoked_marker_ttl()` en la misma pipeline.
      Además, cada ref de `refs_en_base` (los que la emisión dejó en
      `data_token_scope_refs`, migración 051) que no estuviera en `dt:owner`
      recibe la misma marca con `revoke_scope`: si Valkey se reinició, el
      índice está vacío y solo Postgres recuerda qué tokens había.
    - `scope_ref` concreto: solo ese ref, con la misma marca.

    Idempotente: aplicar dos veces la misma fila deja Valkey igual. Propaga
    cualquier error para que el llamador deje la fila pendiente.
    """
    from app.services.scope_store import ScopePurpose

    if fila.scope_ref is None:
        del_indice = store.revoke_all_for_subject(
            fila.viewer_user_id, ScopePurpose.SESSION, mark_revoked=fila.reason
        )
        ya = set(del_indice or ())
        for ref in refs_en_base:
            if ref not in ya:
                store.revoke_scope(ref, mark_revoked=fila.reason)
    else:
        store.revoke_scope(fila.scope_ref, mark_revoked=fila.reason)


def _refs_vivos_en_base(conn: Any, viewers: set[UUID]) -> dict[UUID, list[UUID]]:
    """`viewer → [scope_ref]` de sus data tokens aún no caducados según
    `data_token_scope_refs`. Solo lectura de Postgres."""
    if not viewers:
        return {}
    filas = conn.execute(
        select(_refs.c.viewer_user_id, _refs.c.scope_ref)
        .where(_refs.c.viewer_user_id.in_(viewers))
        .where(_refs.c.expires_at > func.now())
        .order_by(_refs.c.created_at, _refs.c.scope_ref)
    ).all()
    por_viewer: dict[UUID, list[UUID]] = {}
    for f in filas:
        por_viewer.setdefault(f.viewer_user_id, []).append(f.scope_ref)
    return por_viewer


def registrar_scope_ref(
    *,
    viewer_user_id: UUID,
    scope_ref: UUID,
    expires_at: datetime,
    bind: Any = None,
) -> None:
    """Apunta en Postgres un data token de sesión recién emitido (051).

    Solo escribe en la base, nunca en Valkey: la marca `:revoked` la sigue
    escribiendo únicamente `vaciar_pendientes` (inv-3f617d0b). Va en su propia
    conexión y transacción, confirmada **antes** de materializar el alcance:
    un ref apuntado sin alcance es basura inocua; un alcance sin ref apuntado
    es un token que un reinicio de Valkey dejaría sin marca. De paso purga las
    filas caducadas del mismo viewer. Los errores de la base se propagan.
    """
    if bind is None:
        from app.db.session import engine as bind

    conn, trans, cerrar = _transaccion(bind)
    try:
        conn.execute(
            delete(_refs)
            .where(_refs.c.viewer_user_id == viewer_user_id)
            .where(_refs.c.expires_at <= func.now())
        )
        conn.execute(
            insert(_refs).values(
                scope_ref=scope_ref,
                viewer_user_id=viewer_user_id,
                expires_at=expires_at,
            )
        )
        trans.commit()
    except Exception:
        if trans.is_active:
            trans.rollback()
        raise
    finally:
        if cerrar:
            conn.close()


def _transaccion(bind: Any) -> tuple[Any, Any, bool]:
    """`(conexión, transacción, cerrar_conexión)` propias sobre `bind`.

    Un Engine abre conexión y `begin()`. Una Connection (el harness de tests,
    con la transacción externa abierta) usa `begin_nested()`: así se ven las
    filas de esa transacción y nunca se toca la sesión ORM.
    """
    if hasattr(bind, "connect"):
        conn = bind.connect()
        return conn, conn.begin(), True
    return bind, bind.begin_nested(), False


def vaciar_pendientes(
    *,
    viewer_user_id: Optional[UUID] = None,
    ids: Optional[Iterable[UUID]] = None,
    bind: Any = None,
    store: Any = None,
    medir_fallos: bool = True,
) -> Resultado:
    """La **única** función que vacía `revocation_outbox` (inv-3f617d0b).

    Toma con `FOR UPDATE SKIP LOCKED` las filas pendientes —de un viewer, de
    unos ids, o todas si no se filtra— en su propia conexión y transacción
    sobre `bind` (Engine o Connection; None = engine de la aplicación). Por
    cada fila escribe en Valkey (`_aplicar_fila`); borra las aplicadas y, en
    las que fallan, incrementa `attempts` y guarda en `last_error` solo el tipo
    del error. Lo bloqueado por otro worker se salta: dos vaciados en paralelo
    no escriben dos veces la misma fila.

    Las filas con `scope_ref` NULL se resuelven con `dt:owner` **y** con los
    refs no caducados del viewer en `data_token_scope_refs` (051), leídos en
    esta misma transacción: así la marca `:revoked` se escribe aunque Valkey
    se haya reiniciado y perdido el índice. Los refs ya marcados se borran de
    esa tabla junto con la fila aplicada.

    Si escribir en Valkey sale bien pero el commit de la base falla, la fila
    queda y se reaplica luego: la escritura es idempotente.

    Errores de la base se propagan (el llamador decide: el login devuelve sin
    token, el endpoint 503, el arranque loguea). Errores de Valkey no: quedan
    como pendientes en el resultado.

    Cada fila que queda pendiente emite la métrica `revocation_marker_failed`
    con su `reason` (nunca el viewer). El `after_commit` pasa
    `medir_fallos=False` en cada intento y la emite él una sola vez, tras
    agotar los reintentos, para no contar cuatro veces la misma fila.
    """
    if ids is not None:
        ids = list(ids)
        if not ids:
            return Resultado()
    if bind is None:
        from app.db.session import engine as bind

    consulta = (
        select(
            _tabla.c.id,
            _tabla.c.scope_ref,
            _tabla.c.viewer_user_id,
            _tabla.c.reason,
        )
        .order_by(_tabla.c.created_at, _tabla.c.id)
        .with_for_update(skip_locked=True)
    )
    if viewer_user_id is not None:
        consulta = consulta.where(_tabla.c.viewer_user_id == viewer_user_id)
    if ids is not None:
        consulta = consulta.where(_tabla.c.id.in_(ids))

    conn, trans, cerrar = _transaccion(bind)
    try:
        filas = conn.execute(consulta).all()
        aplicadas: list[UUID] = []
        fallidas: dict[UUID, str] = {}
        motivos = {fila.id: fila.reason for fila in filas}
        refs_en_base = _refs_vivos_en_base(
            conn, {f.viewer_user_id for f in filas if f.scope_ref is None}
        )
        refs_marcados: set[UUID] = set()
        if filas:
            try:
                if store is None:
                    from app.services.session_revocation import _obtener_store

                    store = _obtener_store()
            except Exception as exc:
                error = _error_seguro(exc)
                fallidas = {fila.id: error for fila in filas}
            else:
                for fila in filas:
                    de_base = (
                        refs_en_base.get(fila.viewer_user_id, [])
                        if fila.scope_ref is None
                        else []
                    )
                    try:
                        _aplicar_fila(store, fila, de_base)
                    except Exception as exc:
                        fallidas[fila.id] = _error_seguro(exc)
                    else:
                        aplicadas.append(fila.id)
                        refs_marcados.update(de_base)

        if aplicadas:
            conn.execute(delete(_tabla).where(_tabla.c.id.in_(aplicadas)))
        if refs_marcados:
            # Ya llevan `:revoked`: no hace falta volver a marcarlos.
            conn.execute(delete(_refs).where(_refs.c.scope_ref.in_(refs_marcados)))
        for fila_id, error in fallidas.items():
            conn.execute(
                update(_tabla)
                .where(_tabla.c.id == fila_id)
                .values(attempts=_tabla.c.attempts + 1, last_error=error)
            )
        trans.commit()
    except Exception:
        if trans.is_active:
            trans.rollback()
        raise
    finally:
        if cerrar:
            conn.close()

    if fallidas:
        logger.warning(
            "revocation_outbox.flush_pending",
            extra={
                "extra_data": {
                    "applied": len(aplicadas),
                    "pending": len(fallidas),
                }
            },
        )
        if medir_fallos:
            from app.observability.metrics import record_revocation_marker_failed

            for fila_id in fallidas:
                record_revocation_marker_failed(motivos[fila_id])
    return Resultado(aplicadas=aplicadas, pendientes=list(fallidas))


def vaciar_al_arrancar(*, bind: Any = None, store: Any = None) -> Optional[Resultado]:
    """Vaciado sin filtro al arrancar el servicio, en best effort.

    Recoge las filas que quedaron pendientes de un proceso anterior (Valkey
    caído tras el commit, worker muerto antes del after_commit). Nunca hace
    caer el arranque: cualquier error —de la base o de Valkey al obtener el
    store— solo se loguea como `revocation_outbox.startup_flush_failed`, sin
    el mensaje (puede llevar host o credenciales). Lo que no se aplique aquí
    lo recoge la siguiente emisión de data token de cada viewer.
    """
    try:
        resultado = vaciar_pendientes(bind=bind, store=store)
    except Exception as exc:
        logger.warning(
            "revocation_outbox.startup_flush_failed",
            extra={"extra_data": {"error": _error_seguro(exc)}},
        )
        return None
    logger.info(
        "revocation_outbox.startup_flush",
        extra={
            "extra_data": {
                "applied": len(resultado.aplicadas),
                "pending": len(resultado.pendientes),
            }
        },
    )
    return resultado


def contar_pendientes(*, viewer_user_id: UUID, bind: Any = None) -> int:
    """Filas del outbox que le quedan a un viewer, en una conexión propia.

    SELECT normal, **sin** SKIP LOCKED: una fila que otro worker tiene
    bloqueada sigue sin aplicarse hasta que ese worker confirme, así que cuenta
    como pendiente.
    """
    if bind is None:
        from app.db.session import engine as bind

    conn, trans, cerrar = _transaccion(bind)
    try:
        total = conn.execute(
            select(func.count())
            .select_from(_tabla)
            .where(_tabla.c.viewer_user_id == viewer_user_id)
        ).scalar_one()
        trans.commit()
    except Exception:
        if trans.is_active:
            trans.rollback()
        raise
    finally:
        if cerrar:
            conn.close()
    return int(total)


def pendientes_antes_de_emitir(
    viewer_user_id: UUID, *, bind: Any = None, store: Any = None
) -> int:
    """Vacía las revocaciones pendientes de un viewer y dice cuántas le quedan.

    Lo llaman `POST /auth/data-token` y el login antes de emitir. Solo toca las
    filas de ese viewer: las pendientes de otros no le impiden emitir. Si
    devuelve más de 0 (Valkey no responde, u otro worker aún tiene la fila), el
    llamador no emite: un token nuevo no puede nacer mientras su revocación
    anterior no ha llegado a Valkey. Los errores de la base se propagan.
    """
    vaciar_pendientes(viewer_user_id=viewer_user_id, bind=bind, store=store)
    return contar_pendientes(viewer_user_id=viewer_user_id, bind=bind)
