"""Detección y encolado en `before_flush` de las unidades compartidas que
pierden un GPS — NEXUS-S3-BLK-02 T4 y T5.

`_anotar_shares`, después de `_revocar_shares_sin_derecho`, recoge de
`session.dirty` y `session.deleted` los `UnitDevice` que dejan una unidad
(`unassigned_at` NULL → fecha, `unit_id` cambia, o se borra abierto) y lee por
`session.connection()` los `TeamShare` de vehículo `active` sobre esas
unidades. Por cada uno inserta en `revocation_outbox`, en la misma
transacción, una fila por viewer con `scope_ref` NULL y
`reason='unit_device_changed'`, sin cambiar el `status` del share. Sin cambios en `UnitDevice`, no
hace ninguna consulta.
"""

from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.services import session_revocation
from app.services.session_revocation import (
    _MOTIVO_GPS_CAMBIADO,
    _OUTBOX_IDS,
    _OUTBOX_POR_SHARE,
    _SHARES_REVOCAR,
    _USUARIOS,
)
from app.utils.datetime import utcnow
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def gps(db_session, escena):
    """La escena de viewers con la asignación abierta de la unidad compartida
    y otra unidad de la misma organización, sin shares."""
    db = db_session
    otra = Unit(
        id=uuid4(), organization_id=escena["unidad"].organization_id, name="Otra"
    )
    db.add(otra)
    db.commit()
    asignacion = (
        db.query(UnitDevice)
        .filter(
            UnitDevice.unit_id == escena["unidad"].id,
            UnitDevice.unassigned_at.is_(None),
        )
        .one()
    )
    for obj in (escena["share"], escena["unidad"], otra):
        db.refresh(obj)
    for clave in (
        _USUARIOS,
        _SHARES_REVOCAR,
        _OUTBOX_IDS,
        _OUTBOX_POR_SHARE,
    ):
        db.info.pop(clave, None)
    return {**escena, "asignacion": asignacion, "otra": otra}


@contextmanager
def _sentencias(db):
    capturadas: list[str] = []
    conn = db.connection()

    def _capturar(_conn, _cursor, statement, *_args):
        capturadas.append(statement)

    event.listen(conn, "before_cursor_execute", _capturar)
    try:
        yield capturadas
    finally:
        event.remove(conn, "before_cursor_execute", _capturar)


def _lecturas_de_shares(sentencias):
    return [
        s
        for s in sentencias
        if s.lstrip().upper().startswith("SELECT") and "team_shares" in s
    ]


def _estado_share(db, share_id):
    t = TeamShare.__table__
    return db.execute(select(t.c.status).where(t.c.id == share_id)).scalar_one()


def _detectados(db):
    return {
        (team_id, member_id)
        for team_id, member_id, reason in db.info.get(_SHARES_REVOCAR, set())
        if reason == _MOTIVO_GPS_CAMBIADO
    }


def _filas_outbox(db):
    t = RevocationOutbox.__table__
    return db.execute(
        select(t.c.id, t.c.viewer_user_id, t.c.scope_ref, t.c.reason)
    ).all()


def _assert_detectado(db, esc):
    assert _detectados(db) == {(esc["team"].id, esc["m_sharer"].id)}
    # El share sigue `active`: ni se revoca ni se borra (inv-aa3bb2c7).
    assert _estado_share(db, esc["share"].id) == "active"
    # Una fila por viewer del team, ninguna para quien comparte ni para nadie
    # de otro team (inv-92f86dc3).
    filas = _filas_outbox(db)
    assert len(filas) == 2
    assert {f.viewer_user_id for f in filas} == {esc["viewer"].id, esc["vencido"].id}
    assert {(f.scope_ref, f.reason) for f in filas} == {(None, "unit_device_changed")}
    # Los ids quedan anotados para que el `after_commit` los reclame.
    clave = (esc["team"].id, esc["m_sharer"].id, _MOTIVO_GPS_CAMBIADO)
    assert set(db.info[_OUTBOX_POR_SHARE][clave]) == {f.id for f in filas}


# ---------------------------------------------------------------------------
# Qué se detecta
# ---------------------------------------------------------------------------


def test_desasignar_gps_detecta_el_share_activo(db_session, gps):
    with _sentencias(db_session) as sentencias:
        gps["asignacion"].unassigned_at = utcnow()
        db_session.flush()

    _assert_detectado(db_session, gps)
    # Una sola lectura de team_shares por el flush.
    assert len(_lecturas_de_shares(sentencias)) == 1


def test_mover_gps_a_otra_unidad_detecta_la_unidad_de_antes(db_session, gps):
    gps["asignacion"].unit_id = gps["otra"].id
    db_session.flush()

    _assert_detectado(db_session, gps)


def test_borrar_asignacion_abierta_detecta(db_session, gps):
    db_session.delete(gps["asignacion"])
    db_session.flush()

    _assert_detectado(db_session, gps)


def test_unassigned_at_desconocido_cuenta_como_abierto(db_session, gps):
    # Expirado: el valor anterior no se conoce y se trata como abierto.
    db_session.expire(gps["asignacion"], ["unassigned_at"])
    gps["asignacion"].unassigned_at = utcnow()
    db_session.flush()

    _assert_detectado(db_session, gps)


# ---------------------------------------------------------------------------
# Qué no se detecta
# ---------------------------------------------------------------------------


def test_sin_cambios_en_unit_device_no_consulta(db_session, gps):
    with _sentencias(db_session) as sentencias:
        gps["unidad"].name = "Otro nombre"
        db_session.flush()

    assert sentencias, "el flush debió escribir algo"
    assert _lecturas_de_shares(sentencias) == []
    assert _detectados(db_session) == set()


def test_cambio_irrelevante_en_unit_device_no_consulta(db_session, gps):
    with _sentencias(db_session) as sentencias:
        gps["asignacion"].assigned_at = utcnow()
        db_session.flush()

    assert _lecturas_de_shares(sentencias) == []
    assert _detectados(db_session) == set()


def test_asignar_gps_no_detecta_ni_consulta(db_session, gps):
    from app.models.device import Device

    device = Device(device_id="6" * 15, status="asignado")
    db_session.add(device)
    db_session.flush()
    with _sentencias(db_session) as sentencias:
        db_session.add(UnitDevice(unit_id=gps["unidad"].id, device_id=device.device_id))
        db_session.flush()

    assert _lecturas_de_shares(sentencias) == []
    assert _detectados(db_session) == set()


def test_cerrar_asignacion_ya_cerrada_no_detecta(db_session, gps):
    gps["asignacion"].unassigned_at = utcnow()
    db_session.commit()
    db_session.refresh(gps["asignacion"])

    gps["asignacion"].unassigned_at = utcnow()
    db_session.flush()

    assert _detectados(db_session) == set()


def test_borrar_asignacion_cerrada_no_detecta(db_session, gps):
    gps["asignacion"].unassigned_at = utcnow()
    db_session.commit()
    db_session.refresh(gps["asignacion"])

    with _sentencias(db_session) as sentencias:
        db_session.delete(gps["asignacion"])
        db_session.flush()

    assert _lecturas_de_shares(sentencias) == []
    assert _detectados(db_session) == set()


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_share_no_activo_no_se_detecta(db_session, gps, estado):
    gps["share"].status = estado
    db_session.commit()
    db_session.info.pop(_SHARES_REVOCAR, None)

    gps["asignacion"].unassigned_at = utcnow()
    db_session.flush()

    assert _detectados(db_session) == set()


def test_gps_de_otra_unidad_no_detecta_el_share(db_session, gps):
    from app.models.device import Device

    device = Device(device_id="5" * 15, status="asignado")
    db_session.add(device)
    db_session.flush()
    otra_asignacion = UnitDevice(unit_id=gps["otra"].id, device_id=device.device_id)
    db_session.add(otra_asignacion)
    db_session.commit()

    otra_asignacion.unassigned_at = utcnow()
    db_session.flush()

    assert _detectados(db_session) == set()


def test_share_que_ya_se_revoca_en_el_flush_no_se_anota_otra_vez(db_session, gps):
    gps["unidad"].deleted_at = utcnow()
    gps["asignacion"].unassigned_at = utcnow()
    db_session.flush()

    clave = (gps["team"].id, gps["m_sharer"].id, "unit_right_lost")
    assert clave in db_session.info[_SHARES_REVOCAR]
    assert _detectados(db_session) == set()


# ---------------------------------------------------------------------------
# Ciclo de vida de la anotación
# ---------------------------------------------------------------------------


def test_rollback_descarta_la_deteccion(db_session, gps):
    gps["asignacion"].unassigned_at = utcnow()
    db_session.flush()
    assert _detectados(db_session)

    db_session.rollback()

    assert _SHARES_REVOCAR not in db_session.info
    assert _OUTBOX_POR_SHARE not in db_session.info
    assert _filas_outbox(db_session) == []
    assert _estado_share(db_session, gps["share"].id) == "active"


def test_commit_no_arrastra_la_deteccion(db_session, gps):
    gps["asignacion"].unassigned_at = utcnow()
    db_session.commit()

    assert _SHARES_REVOCAR not in db_session.info
    assert _OUTBOX_POR_SHARE not in db_session.info
    assert _estado_share(db_session, gps["share"].id) == "active"
