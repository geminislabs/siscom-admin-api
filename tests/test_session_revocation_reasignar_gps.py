"""Reasignar el GPS de una unidad compartida corta al viewer del share —
NEXUS-S3-BLK-02 T1 (defecto de NEXUS-S3-05b3).

QA midió 23,9 s entre reasignar el GPS de una unidad compartida en un team y
el corte del receptor, cuando el objetivo es ≤10 s. Estos tests reproducen el
caso contra PostgreSQL real y Valkey falso (`ScopeStore(FakeValkey)`):

- A es owner de la organización de la unidad, que tiene un GPS asignado
  (`UnitDevice` abierto);
- un team de la misma cuenta con A y B como miembros activos, y un `TeamShare`
  de vehículo `active` de A sobre esa unidad;
- B tiene un data token emitido que ve la unidad compartida.

Cuando A le quita el GPS a la unidad, por cualquiera de estos tres caminos:

1. `DELETE /api/v1/unit-devices/{id}` con el usuario de A y su store;
2. el mismo DELETE seguido de `POST /api/v1/unit-devices` que lleva el GPS a
   otra unidad de A;
3. `UnitDevice.unit_id` cambiado por el ORM a otra unidad,

se comprueba:

- dentro de la transacción (tras el flush y antes de que el `after_commit` la
  vacíe) hay en `revocation_outbox` una fila con `viewer_user_id = B` y un
  `reason` explícito de los que acepta el vaciado (`MOTIVOS`);
- después del commit, y tras `vaciar_pendientes` sobre el store falso, el
  alcance de B lleva la marca `dt:scope:<ref>:revoked` con ese `reason`.

La escritura en Valkey solo puede ocurrir después del commit, por el
`after_commit` o por `vaciar_pendientes` (inv-3f617d0b): aquí no se escribe en
Valkey desde el test salvo por `vaciar_pendientes`.

Casos negativos (T8): la unidad no compartida, el share `paused` o `revoked` y
los miembros de otro team no reciben filas. El aislamiento entre marcas está en
`tests/test_team_tenant_isolation.py`. Con Valkey caído en el `after_commit` la
fila queda pendiente y `POST /auth/data-token` de B la vacía antes de emitir;
mientras no pueda, responde 503 solo a B.
"""

import logging
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import status
from sqlalchemy import event, select

from app.api.deps import get_scope_store
from app.main import app as fastapi_app
from app.models.device import Device
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.services import session_revocation
from app.services.data_token_issuance import (
    issue_share_token,
    revoke_shares_for_unit_best_effort,
)
from app.services.revocation_outbox import MOTIVOS, vaciar_pendientes
from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys
from app.utils.datetime import utcnow
from tests import test_session_revocation_unit_rights as _derecho

# Fixtures reutilizadas de NEXUS-S3-05b3: misma escena A comparte, B ve.
escena = _derecho.escena
store = _derecho.store
fake_valkey = _derecho.fake_valkey
issuer = _derecho.issuer
keypair = _derecho.keypair
mock_kafka_producer = _derecho.mock_kafka_producer
_registrado = _derecho._registrado
sin_esperas = _derecho.sin_esperas

_emitir_para_b = _derecho._emitir_para_b
_assert_b_ve_la_unidad = _derecho._assert_b_ve_la_unidad
_limpiar_info = _derecho._limpiar_info
_filas_outbox_core = _derecho._filas_outbox_core
_pedir_data_token = _derecho._pedir_data_token
_scope_ref_de_token = _derecho._scope_ref_de_token
_StoreSinRevocar = _derecho._StoreSinRevocar


@contextmanager
def _outbox_en_la_transaccion(db):
    """Anota las filas de `revocation_outbox` que ve la transacción del
    cambio justo después de cada flush (antes de que el `after_commit` las
    reclame y las borre). Lee por `session.connection()`, la misma conexión
    de la transacción de negocio."""
    t = RevocationOutbox.__table__
    vistas: dict = {}

    def _leer(session, _flush_context):
        for fila in session.connection().execute(
            select(t.c.id, t.c.viewer_user_id, t.c.reason, t.c.scope_ref)
        ):
            vistas[fila.id] = fila

    event.listen(db, "after_flush_postexec", _leer)
    try:
        yield vistas
    finally:
        event.remove(db, "after_flush_postexec", _leer)


def _asignacion_abierta(db, unidad_id):
    return (
        db.query(UnitDevice)
        .filter(UnitDevice.unit_id == unidad_id, UnitDevice.unassigned_at.is_(None))
        .one()
    )


def _otra_unidad_de_a(db, esc):
    otra = Unit(id=uuid4(), organization_id=esc["org_a"].id, name="Camión A2")
    db.add(otra)
    db.commit()
    _limpiar_info(db)
    return otra


def _assert_fila_de_b(vistas, esc):
    filas_b = [f for f in vistas.values() if f.viewer_user_id == esc["b"].id]
    assert filas_b, (
        "Ninguna fila de revocation_outbox para el viewer B en la transacción "
        f"del cambio; filas vistas: {list(vistas.values())}"
    )
    motivos = {f.reason for f in filas_b}
    assert all(m in MOTIVOS for m in motivos), motivos
    # A, quien comparte, nunca se encola como viewer de su propio share.
    assert esc["a"].id not in {f.viewer_user_id for f in vistas.values()}
    return motivos


def _assert_b_recibe_revoked(db, esc, fake_valkey, scope_store, scope_ref, motivos):
    # Lo que el `after_commit` no haya aplicado lo recoge este vaciado; si ya
    # lo aplicó, no queda nada pendiente y la marca ya está en Valkey.
    resultado = vaciar_pendientes(
        viewer_user_id=esc["b"].id, bind=db.get_bind(), store=scope_store
    )
    assert resultado.pendientes == []
    pendientes = db.execute(
        select(RevocationOutbox).where(RevocationOutbox.viewer_user_id == esc["b"].id)
    ).all()
    assert pendientes == []

    clave = revoked_key(scope_ref)
    assert clave in fake_valkey.strings, f"B no recibió {clave} tras vaciar_pendientes"
    assert fake_valkey.strings[clave] in motivos


@pytest.fixture
def b_con_token(db_session, escena, store, issuer, fake_valkey):
    emitido = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido.scope_ref, escena)
    assert revoked_key(emitido.scope_ref) not in fake_valkey.strings
    _limpiar_info(db_session)
    return emitido


@pytest.fixture
def cliente_de_a(authenticated_client, mock_kafka_producer, store):
    """`authenticated_client` ya es A (`test_user_data` en su organización);
    el endpoint recibe el mismo store que ve el test."""
    fastapi_app.dependency_overrides[get_scope_store] = lambda: store
    yield authenticated_client
    fastapi_app.dependency_overrides.pop(get_scope_store, None)


# ---------------------------------------------------------------------------
# 0. Control: el arnés ve las filas del camino que ya funciona (05b3)
# ---------------------------------------------------------------------------


def test_control_soft_delete_de_la_unidad_se_ve_en_el_outbox(
    db_session, escena, store, fake_valkey, b_con_token
):
    """Si este pasa y los de abajo no, la lista vacía es el defecto y no un
    fallo de `_outbox_en_la_transaccion`."""
    with _outbox_en_la_transaccion(db_session) as vistas:
        escena["unidad"].deleted_at = utcnow()
        db_session.commit()

    motivos = _assert_fila_de_b(vistas, escena)
    assert motivos == {"unit_right_lost"}
    _assert_b_recibe_revoked(
        db_session, escena, fake_valkey, store, b_con_token.scope_ref, motivos
    )


# ---------------------------------------------------------------------------
# 1. DELETE /api/v1/unit-devices/{id}
# ---------------------------------------------------------------------------


def test_desasignar_gps_por_endpoint_revoca_al_viewer_del_share(
    cliente_de_a, db_session, escena, store, fake_valkey, b_con_token
):
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    with _outbox_en_la_transaccion(db_session) as vistas:
        res = cliente_de_a.delete(f"/api/v1/unit-devices/{asignacion.id}")

    assert res.status_code == status.HTTP_200_OK, res.text
    motivos = _assert_fila_de_b(vistas, escena)
    assert motivos == {"unit_device_changed"}
    _assert_b_recibe_revoked(
        db_session, escena, fake_valkey, store, b_con_token.scope_ref, motivos
    )


# ---------------------------------------------------------------------------
# 2. Reasignar el GPS a otra unidad: DELETE + POST
# ---------------------------------------------------------------------------


def test_reasignar_gps_a_otra_unidad_revoca_al_viewer_del_share(
    cliente_de_a, db_session, escena, store, fake_valkey, b_con_token
):
    # El POST exige que el GPS sea de la organización de A.
    escena["device"].organization_id = escena["org_a"].id
    db_session.commit()
    otra = _otra_unidad_de_a(db_session, escena)
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    with _outbox_en_la_transaccion(db_session) as vistas:
        res = cliente_de_a.delete(f"/api/v1/unit-devices/{asignacion.id}")
        assert res.status_code == status.HTTP_200_OK, res.text
        res = cliente_de_a.post(
            "/api/v1/unit-devices",
            json={"unit_id": str(otra.id), "device_id": escena["device"].device_id},
        )
        assert res.status_code == status.HTTP_201_CREATED, res.text

    motivos = _assert_fila_de_b(vistas, escena)
    assert motivos == {"unit_device_changed"}
    _assert_b_recibe_revoked(
        db_session, escena, fake_valkey, store, b_con_token.scope_ref, motivos
    )


# ---------------------------------------------------------------------------
# 3. Cambiar UnitDevice.unit_id por el ORM
# ---------------------------------------------------------------------------


def test_mover_unit_device_por_orm_revoca_al_viewer_del_share(
    db_session, escena, store, fake_valkey, b_con_token
):
    otra = _otra_unidad_de_a(db_session, escena)
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    with _outbox_en_la_transaccion(db_session) as vistas:
        asignacion.unit_id = otra.id
        db_session.commit()

    motivos = _assert_fila_de_b(vistas, escena)
    assert motivos == {"unit_device_changed"}
    _assert_b_recibe_revoked(
        db_session, escena, fake_valkey, store, b_con_token.scope_ref, motivos
    )


# ---------------------------------------------------------------------------
# 4. Enlaces públicos (ScopePurpose.SHARE): aparte de los shares de Teams
# ---------------------------------------------------------------------------


def _enlace_vivo(valkey, enlace):
    """Un enlace público se apaga borrando sus hashes, sin marca `:revoked`."""
    return all(k in valkey.hashes for k in scope_keys(enlace.scope_ref))


def _emitir_enlace_publico(esc, scope_store, token_issuer):
    return issue_share_token(
        unit_ref=esc["unidad"].unit_ref,
        unit_id=esc["unidad"].id,
        device_ref=esc["device"].device_ref,
        device_id=esc["device"].device_id,
        issuer=token_issuer,
        store=scope_store,
    )


def test_revoke_shares_for_unit_solo_apaga_el_enlace_publico(
    escena, store, issuer, fake_valkey, b_con_token
):
    """Lo que llama `delete_unit_device` no alcanza al viewer de Teams: a ese
    solo lo corta el outbox."""
    enlace = _emitir_enlace_publico(escena, store, issuer)
    assert _enlace_vivo(fake_valkey, enlace)

    assert revoke_shares_for_unit_best_effort(store, escena["unidad"].id) == 1

    assert not _enlace_vivo(fake_valkey, enlace)
    assert revoked_key(b_con_token.scope_ref) not in fake_valkey.strings
    _assert_b_ve_la_unidad(fake_valkey, b_con_token.scope_ref, escena)


def test_desasignar_gps_por_endpoint_apaga_el_enlace_publico(
    cliente_de_a, db_session, escena, store, issuer, fake_valkey, b_con_token
):
    enlace = _emitir_enlace_publico(escena, store, issuer)
    assert _enlace_vivo(fake_valkey, enlace)
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    res = cliente_de_a.delete(f"/api/v1/unit-devices/{asignacion.id}")

    assert res.status_code == status.HTTP_200_OK, res.text
    assert not _enlace_vivo(fake_valkey, enlace)


# ---------------------------------------------------------------------------
# 5. POST /api/v1/unit-devices: asignar amplía, no estrecha → no revoca
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("con_historial", [False, True], ids=["nueva", "reactivada"])
def test_asignar_gps_por_endpoint_no_revoca(
    cliente_de_a,
    db_session,
    escena,
    store,
    issuer,
    fake_valkey,
    b_con_token,
    con_historial,
):
    """`create_unit_device` no necesita revocar: añade un GPS a la unidad y no
    le quita ninguno. Vale también cuando reabre una asignación histórica
    (`unassigned_at` pasa de fecha a NULL)."""
    nuevo = Device(
        device_id="7" * 15, status="entregado", organization_id=escena["org_a"].id
    )
    db_session.add(nuevo)
    db_session.flush()
    if con_historial:
        db_session.add(
            UnitDevice(
                unit_id=escena["unidad"].id,
                device_id=nuevo.device_id,
                unassigned_at=utcnow(),
            )
        )
    db_session.commit()
    _limpiar_info(db_session)
    enlace = _emitir_enlace_publico(escena, store, issuer)
    assert _enlace_vivo(fake_valkey, enlace)

    with _outbox_en_la_transaccion(db_session) as vistas:
        res = cliente_de_a.post(
            "/api/v1/unit-devices",
            json={"unit_id": str(escena["unidad"].id), "device_id": nuevo.device_id},
        )

    assert res.status_code == status.HTTP_201_CREATED, res.text
    assert vistas == {}
    assert not [k for k in fake_valkey.strings if k.endswith(":revoked")]
    assert revoked_key(b_con_token.scope_ref) not in fake_valkey.strings
    assert _enlace_vivo(fake_valkey, enlace)
    _assert_b_ve_la_unidad(fake_valkey, b_con_token.scope_ref, escena)


# ---------------------------------------------------------------------------
# 6. Casos negativos (T8): sin share activo sobre la unidad no hay filas
# ---------------------------------------------------------------------------


def _reasignar_por_endpoint(cliente, asignacion, destino):
    """DELETE + POST: el GPS pasa de su unidad a `destino`."""
    device_id = asignacion.device_id
    res = cliente.delete(f"/api/v1/unit-devices/{asignacion.id}")
    assert res.status_code == status.HTTP_200_OK, res.text
    res = cliente.post(
        "/api/v1/unit-devices",
        json={"unit_id": str(destino.id), "device_id": device_id},
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text


def test_reasignar_gps_de_unidad_no_compartida_no_inserta_filas(
    cliente_de_a, db_session, escena, store, fake_valkey, b_con_token
):
    """A comparte `unidad`, pero el GPS que se mueve es el de otra suya."""
    no_compartida = _otra_unidad_de_a(db_session, escena)
    destino = _otra_unidad_de_a(db_session, escena)
    gps = Device(
        device_id="6" * 15, status="asignado", organization_id=escena["org_a"].id
    )
    db_session.add(gps)
    db_session.flush()
    db_session.add(UnitDevice(unit_id=no_compartida.id, device_id=gps.device_id))
    db_session.commit()
    _limpiar_info(db_session)
    asignacion = _asignacion_abierta(db_session, no_compartida.id)

    with _outbox_en_la_transaccion(db_session) as vistas:
        _reasignar_por_endpoint(cliente_de_a, asignacion, destino)

    assert vistas == {}
    assert _filas_outbox_core(db_session) == []
    assert revoked_key(b_con_token.scope_ref) not in fake_valkey.strings
    _assert_b_ve_la_unidad(fake_valkey, b_con_token.scope_ref, escena)


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_reasignar_gps_con_share_no_activo_no_inserta_filas(
    cliente_de_a, db_session, escena, store, fake_valkey, estado
):
    """Al pausar o revocar ya se cortó a B: mover después el GPS no lo repite
    ni cambia el estado del share."""
    escena["device"].organization_id = escena["org_a"].id
    escena["share"].status = estado
    db_session.commit()
    destino = _otra_unidad_de_a(db_session, escena)
    assert _filas_outbox_core(db_session) == []
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    with _outbox_en_la_transaccion(db_session) as vistas:
        _reasignar_por_endpoint(cliente_de_a, asignacion, destino)

    assert vistas == {}
    assert _filas_outbox_core(db_session) == []
    db_session.expire_all()
    assert db_session.get(TeamShare, escena["share"].id).status == estado


def test_reasignar_gps_no_encola_a_miembros_de_otro_team(
    cliente_de_a, db_session, escena, store, fake_valkey, b_con_token
):
    """A también está en otro team de la misma cuenta donde no comparte la
    unidad: C, miembro de ese team, no recibe fila."""
    ahora = utcnow()
    c = User(
        id=uuid4(),
        default_organization_id=escena["org_b"].id,
        cognito_sub=f"miembro-c-{uuid4()}",
        email=f"miembro-c-{uuid4().hex[:8]}@test.com",
        full_name="Miembro C",
    )
    otro_team = Team(
        id=uuid4(),
        account_id=escena["team"].account_id,
        name="Equipo A-C",
        type="family",
        status="ACTIVE",
    )
    db_session.add_all([c, otro_team])
    db_session.flush()
    for usuario, rol in ((escena["a"], "OWNER"), (c, "MEMBER")):
        db_session.add(
            TeamMember(
                id=uuid4(),
                team_id=otro_team.id,
                user_id=usuario.id,
                role=rol,
                joined_at=ahora - timedelta(days=30),
            )
        )
    escena["device"].organization_id = escena["org_a"].id
    db_session.commit()
    destino = _otra_unidad_de_a(db_session, escena)
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    with _outbox_en_la_transaccion(db_session) as vistas:
        _reasignar_por_endpoint(cliente_de_a, asignacion, destino)

    assert [(f.viewer_user_id, f.reason) for f in vistas.values()] == [
        (escena["b"].id, "unit_device_changed")
    ]


# ---------------------------------------------------------------------------
# 7. Valkey caído en el after_commit (T8): fila pendiente y emisión cerrada
# ---------------------------------------------------------------------------


def test_valkey_caido_deja_la_fila_y_data_token_falla_cerrado_solo_para_b(
    cliente_de_a,
    db_session,
    escena,
    store,
    issuer,
    keypair,
    fake_valkey,
    b_con_token,
    sin_esperas,
    caplog,
):
    marca = revoked_key(b_con_token.scope_ref)
    store_caido = _StoreSinRevocar(fake_valkey)
    # `store` restaura la fábrica al terminar el test.
    session_revocation.usar_store(lambda: store_caido)
    fastapi_app.dependency_overrides[get_scope_store] = lambda: store_caido
    asignacion = _asignacion_abierta(db_session, escena["unidad"].id)

    # 1. El cambio se confirma aunque Valkey no responda; la fila queda.
    res = cliente_de_a.delete(f"/api/v1/unit-devices/{asignacion.id}")

    assert res.status_code == status.HTTP_200_OK, res.text
    db_session.expire_all()
    assert db_session.get(UnitDevice, asignacion.id).unassigned_at is not None
    (fila,) = _filas_outbox_core(db_session)
    assert (fila.viewer_user_id, fila.reason, fila.scope_ref) == (
        escena["b"].id,
        "unit_device_changed",
        None,
    )
    assert fila.attempts == 1 + len(session_revocation.REINTENTOS_ESPERAS)
    assert fila.last_error == "ScopeStoreUnavailable"
    assert marca not in fake_valkey.strings

    # 2. Con Valkey aún caído: 503 para B, que suma un intento...
    with caplog.at_level(logging.ERROR):
        res = _pedir_data_token(cliente_de_a, escena["b"], issuer, store_caido)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, res.text
    assert "auth.data_token.revocation_pending" in caplog.messages
    assert "token" not in res.json()
    (tras_503,) = _filas_outbox_core(db_session)
    assert (tras_503.id, tras_503.attempts) == (fila.id, fila.attempts + 1)

    # ...y A, sin pendientes, emite con el mismo store sin tocar la fila de B.
    res = _pedir_data_token(cliente_de_a, escena["a"], issuer, store_caido)
    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["token"]
    (tras_a,) = _filas_outbox_core(db_session)
    assert (tras_a.id, tras_a.attempts) == (tras_503.id, tras_503.attempts)
    assert marca not in fake_valkey.strings

    # 3. Vuelve Valkey: la petición de B vacía la fila ANTES de emitir.
    marca_al_emitir = []
    escribir_alcance = store.write_scope

    def _write_scope(*args, **kwargs):
        marca_al_emitir.append(fake_valkey.strings.get(marca))
        return escribir_alcance(*args, **kwargs)

    store.write_scope = _write_scope
    res = _pedir_data_token(cliente_de_a, escena["b"], issuer, store)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert marca_al_emitir == ["unit_device_changed"]
    assert _filas_outbox_core(db_session) == []
    assert fake_valkey.strings[marca] == "unit_device_changed"
    assert fake_valkey.ttls[marca] == revoked_marker_ttl()
    for clave in scope_keys(b_con_token.scope_ref):
        assert clave not in fake_valkey.hashes

    # El token nuevo sigue viendo la unidad (el share sigue activo), sin el GPS.
    nuevo = _scope_ref_de_token(keypair[1], res.json()["token"])
    assert nuevo != b_con_token.scope_ref
    dev_key, unit_key = scope_keys(nuevo)
    assert str(escena["unidad"].unit_ref) in fake_valkey.hashes[unit_key]
    assert str(escena["device"].device_ref) not in fake_valkey.hashes[dev_key]
