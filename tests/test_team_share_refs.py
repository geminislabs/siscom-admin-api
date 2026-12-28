"""`resolve_share_refs` y los endpoints de shares — NEXUS-S3-BLK-01 · T2 y T4 (DEC-5EEBDF).

El servicio no decide quién ve qué: solo cruza los shares vigentes con el
alcance del data token del mismo usuario (`accessible_refs` de
`subject_for_user`). Estos tests fijan esa regla, el coste (una evaluación y
una consulta) y que es de solo lectura.
"""

from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import status as _http
from sqlalchemy import event

from app.models.device import Device
from app.models.organization import Organization
from app.models.organization_user import OrganizationRole, OrganizationUser
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.unit_profile import UnitProfile
from app.models.user import User
from app.models.vehicle_profile import VehicleProfile
from app.services import team_share_refs
from app.services.access_control import accessible_refs, subject_for_user
from app.services.team_share_refs import ShareRefs, resolve_share_refs
from app.utils.datetime import utcnow
from tests import test_shared_units_scope as _scope
from tests import test_team_shares as _shares
from tests.test_shared_units_scope import NOW, _otra_marca
from tests.test_team_shares import (
    _act_as,
    _create_team,
    _join,
    _my_member_id,
    _share,
)

# Misma escena que el alcance compartido (NEXUS-S3-04): viewer y sharer de dos
# organizaciones de la misma marca en un team, con un share vigente.
escena = _scope.escena
# Kafka de teams simulado para los endpoints (T4).
mock_kafka_producer = _shares.mock_kafka_producer


def _filas(e):
    return [(e["team"], e["share"], e["m_sharer"])]


def _resolver(db, e, user=None, now=NOW):
    return resolve_share_refs(db, user or e["viewer"], _filas(e), now)


@pytest.fixture
def espia(monkeypatch):
    """Cuenta las llamadas a `accessible_refs` sin cambiar su resultado."""
    llamadas = []

    def _wrap(*args, **kwargs):
        llamadas.append((args, kwargs))
        return accessible_refs(*args, **kwargs)

    monkeypatch.setattr(team_share_refs, "accessible_refs", _wrap)
    return llamadas


def _con_placa(db, unit, plate):
    db.add(UnitProfile(unit_id=unit.id, unit_type="vehicle"))
    db.flush()
    db.add(VehicleProfile(unit_id=unit.id, plate=plate))
    db.commit()


# --- Share vigente ----------------------------------------------------------


def test_share_vigente_llena_los_cuatro_campos(db_session, escena):
    _con_placa(db_session, escena["ajena"], "ABC-123-D")

    out = _resolver(db_session, escena)

    assert out == {
        escena["share"].id: ShareRefs(
            unit_ref=escena["ajena"].unit_ref,
            device_ref=escena["dev_ajeno"].device_ref,
            unit_name=escena["ajena"].name,
            plate="ABC-123-D",
        )
    }


def test_propiedad_lo_devuelto_esta_en_el_alcance_del_data_token(db_session, escena):
    """Invariante: lo que devuelve ⊆ lo que concede el data token del mismo
    usuario en el mismo instante."""
    out = _resolver(db_session, escena)
    refs = accessible_refs(db_session, subject_for_user(escena["viewer"]), now=NOW)

    assert out
    for share_refs in out.values():
        assert share_refs.unit_ref in refs.units
        assert share_refs.device_ref is None or share_refs.device_ref in refs.devices
    assert refs.units[out[escena["share"].id].unit_ref].internal_id == str(
        escena["ajena"].id
    )


def test_sin_placa_plate_va_none(db_session, escena):
    out = _resolver(db_session, escena)[escena["share"].id]
    assert out.plate is None
    assert out.unit_ref == escena["ajena"].unit_ref


def test_now_naive_equivale_a_aware(db_session, escena):
    assert _resolver(db_session, escena, now=NOW.replace(tzinfo=None)) == (
        _resolver(db_session, escena)
    )


# --- Campos en null ---------------------------------------------------------


@pytest.mark.parametrize(
    "cambio",
    [
        lambda e: setattr(e["share"], "status", "paused"),
        lambda e: setattr(e["share"], "status", "revoked"),
        lambda e: setattr(e["share"], "expires_at", NOW - timedelta(seconds=1)),
        lambda e: setattr(e["m_viewer"], "expires_at", NOW - timedelta(days=1)),
        lambda e: (
            setattr(e["m_viewer"], "ended_at", NOW - timedelta(days=1)),
            setattr(e["m_viewer"], "ended_reason", "left"),
        ),
        lambda e: setattr(e["team"], "expires_at", NOW - timedelta(days=1)),
        lambda e: setattr(e["team"], "status", "SUSPENDED"),
        lambda e: setattr(e["ajena"], "deleted_at", NOW),
    ],
    ids=[
        "pausado",
        "revocado",
        "share-vencido",
        "membresia-viewer-vencida",
        "membresia-viewer-terminada",
        "team-vencido",
        "team-suspendido",
        "unidad-borrada",
    ],
)
def test_sin_derecho_no_hay_referencias(db_session, escena, cambio):
    cambio(escena)
    db_session.commit()

    assert _resolver(db_session, escena) == {}


def test_sharer_deja_de_ser_owner_el_viewer_pierde_los_campos(db_session, escena):
    """`is_effective` sigue siendo True (el share no cambia), pero la unidad
    sale del alcance de B: la regla la pone solo `accessible_refs`."""
    db_session.query(OrganizationUser).filter_by(
        organization_id=escena["ajena"].organization_id,
        user_id=escena["sharer"].id,
    ).update({"role": OrganizationRole.MEMBER.value})
    db_session.commit()

    assert _resolver(db_session, escena) == {}


def test_quien_comparte_ve_su_share_hasta_dejar_de_ser_owner(db_session, escena):
    """El sharer consulta su propio share: lo ve por derecho propio mientras es
    owner; al dejar de serlo `is_effective` puede seguir True, pero la unidad
    sale de su alcance y los campos van en null."""
    sharer = escena["sharer"]
    antes = _resolver(db_session, escena, user=sharer)[escena["share"].id]
    assert antes.unit_ref == escena["ajena"].unit_ref
    assert antes.device_ref == escena["dev_ajeno"].device_ref

    db_session.query(OrganizationUser).filter_by(
        organization_id=escena["ajena"].organization_id, user_id=sharer.id
    ).update({"role": OrganizationRole.MEMBER.value})
    db_session.commit()
    db_session.expire_all()

    assert _resolver(db_session, escena, user=sharer) == {}


def test_usuario_fuera_del_alcance_no_recibe_nada(db_session, escena):
    """Un usuario de otra marca, sin alcance sobre la unidad, no recibe nada
    aunque se le pase un share vigente."""
    org = _otra_marca(db_session)
    escena["viewer"].default_organization_id = org.id
    db_session.commit()

    assert _resolver(db_session, escena) == {}


def test_source_no_vehicle_no_calcula_alcance(db_session, escena, espia):
    escena["share"].source_type = "location"
    assert _resolver(db_session, escena) == {}
    assert espia == []


def test_sin_shares_vigentes_no_calcula_alcance(db_session, escena, espia):
    escena["share"].status = "paused"
    db_session.commit()

    assert _resolver(db_session, escena) == {}
    assert espia == []


# --- device_ref -------------------------------------------------------------


def test_unidad_sin_gps_device_ref_none_y_resto_lleno(db_session, escena):
    asignacion = (
        db_session.query(UnitDevice).filter_by(unit_id=escena["ajena"].id).one()
    )
    asignacion.unassigned_at = (NOW - timedelta(hours=1)).replace(tzinfo=None)
    db_session.commit()

    out = _resolver(db_session, escena)[escena["share"].id]
    assert out.device_ref is None
    assert out.unit_ref == escena["ajena"].unit_ref
    assert out.unit_name == escena["ajena"].name


def test_gps_reasignado_a_otra_unidad_device_ref_cambia(db_session, escena):
    """Siguiente petición tras mover el GPS: el viejo ya no sale; si la unidad
    recibe otro, sale el nuevo."""
    antes = _resolver(db_session, escena)[escena["share"].id]
    assert antes.device_ref == escena["dev_ajeno"].device_ref

    otra = Unit(id=uuid4(), organization_id=escena["ajena"].organization_id, name="X")
    db_session.add(otra)
    db_session.flush()
    asignacion = (
        db_session.query(UnitDevice).filter_by(unit_id=escena["ajena"].id).one()
    )
    asignacion.unassigned_at = (NOW - timedelta(hours=1)).replace(tzinfo=None)
    db_session.add(
        UnitDevice(
            unit_id=otra.id,
            device_id=escena["dev_ajeno"].device_id,
            assigned_at=NOW - timedelta(hours=1),
        )
    )
    db_session.commit()

    assert _resolver(db_session, escena)[escena["share"].id].device_ref is None

    nuevo = Device(device_id="4" * 15, status="asignado")
    db_session.add(nuevo)
    db_session.flush()
    db_session.add(
        UnitDevice(
            unit_id=escena["ajena"].id,
            device_id=nuevo.device_id,
            assigned_at=NOW - timedelta(minutes=30),
        )
    )
    db_session.commit()
    db_session.refresh(nuevo)

    despues = _resolver(db_session, escena)[escena["share"].id]
    assert despues.device_ref == nuevo.device_ref


def test_varios_gps_activos_gana_el_mas_reciente(db_session, escena):
    nuevo = Device(device_id="5" * 15, status="asignado")
    db_session.add(nuevo)
    db_session.flush()
    db_session.add(
        UnitDevice(
            unit_id=escena["ajena"].id,
            device_id=nuevo.device_id,
            assigned_at=NOW - timedelta(days=1),
        )
    )
    db_session.commit()
    db_session.refresh(nuevo)

    out = _resolver(db_session, escena)[escena["share"].id]
    assert out.device_ref == nuevo.device_ref


def test_device_ref_fuera_del_alcance_va_none(db_session, escena, monkeypatch):
    """Si el alcance concede la unidad pero no su GPS, `device_ref` va None
    aunque los otros tres se llenen."""

    def _sin_devices(*args, **kwargs):
        refs = accessible_refs(*args, **kwargs)
        return type(refs)(units=refs.units, devices={})

    monkeypatch.setattr(team_share_refs, "accessible_refs", _sin_devices)

    out = _resolver(db_session, escena)[escena["share"].id]
    assert out.device_ref is None
    assert out.unit_ref == escena["ajena"].unit_ref


def test_internal_id_distinto_no_llena(db_session, escena, monkeypatch):
    """La unidad cuenta solo si `grant.internal_id == str(share.unit_id)`."""
    from dataclasses import replace

    def _otro_id(*args, **kwargs):
        refs = accessible_refs(*args, **kwargs)
        units = {r: replace(g, internal_id=str(uuid4())) for r, g in refs.units.items()}
        return type(refs)(units=units, devices=refs.devices)

    monkeypatch.setattr(team_share_refs, "accessible_refs", _otro_id)
    assert _resolver(db_session, escena) == {}


# --- Coste y solo lectura ---------------------------------------------------


def test_una_sola_evaluacion_del_alcance_para_varios_shares(db_session, escena, espia):
    from app.models.team import TeamShare

    otra = Unit(id=uuid4(), organization_id=escena["ajena"].organization_id, name="B")
    db_session.add(otra)
    db_session.flush()
    segundo = TeamShare(
        id=uuid4(),
        team_id=escena["team"].id,
        member_id=escena["m_sharer"].id,
        source_type="vehicle",
        unit_id=otra.id,
        status="active",
        created_at=(NOW - timedelta(days=5)).replace(tzinfo=None),
        updated_at=(NOW - timedelta(days=5)).replace(tzinfo=None),
    )
    db_session.add(segundo)
    db_session.commit()

    filas = _filas(escena) + [(escena["team"], segundo, escena["m_sharer"])]
    out = resolve_share_refs(db_session, escena["viewer"], filas, NOW)

    assert len(espia) == 1
    assert espia[0][1]["now"] == NOW
    assert set(out) == {escena["share"].id, segundo.id}
    assert out[segundo.id].device_ref is None


def test_solo_lectura_sin_commit(db_session, escena):
    commits = []

    def _on_commit(session):
        commits.append(session)

    event.listen(db_session, "after_commit", _on_commit)
    try:
        assert _resolver(db_session, escena)
    finally:
        event.remove(db_session, "after_commit", _on_commit)
    assert commits == []
    assert not db_session.new and not db_session.dirty and not db_session.deleted


def test_sin_imei_ni_ids_internos(db_session, escena):
    out = _resolver(db_session, escena)[escena["share"].id]
    texto = repr(out)
    assert escena["dev_ajeno"].device_id not in texto
    assert str(escena["ajena"].organization_id) not in texto


# --- Endpoints: GET /shares, POST y PATCH (T4) -------------------------------
#
# A (`test_user_data`, owner de su organización) comparte por la API su
# vehículo con GPS y placa en `vehicle_profile`; B es `member` sin unidades de
# una organización hermana de la misma marca, así que solo ve la unidad por el
# share. Todo pasa por los endpoints reales; el alcance se compara con
# `accessible_refs(db, subject_for_user(...))` en el mismo instante que usó el
# endpoint.

PLACA_A = "VP-A-001"
CAMPOS = ("unit_ref", "device_ref", "unit_name", "plate")


@pytest.fixture
def alcances(monkeypatch):
    """Registra `(sujeto, now, resultado)` de cada `accessible_refs` que hace el
    endpoint, sin cambiar lo que devuelve."""
    vistos = []

    def _wrap(db, subject, now=None):
        refs = accessible_refs(db, subject, now=now)
        vistos.append((subject, now, refs))
        return refs

    monkeypatch.setattr(team_share_refs, "accessible_refs", _wrap)
    return vistos


@pytest.fixture
def api(
    db_session,
    authenticated_client,
    test_account_data,
    test_user_data,
    test_unit_data,
    mock_kafka_producer,
):
    """A comparte su vehículo (con GPS y placa) en un team donde B ya es
    miembro. Devuelve el cliente, los usuarios, la unidad, su GPS y la
    respuesta del POST."""
    db = db_session
    _con_placa(db, test_unit_data, PLACA_A)
    imei = str(uuid4().int % 10**15).zfill(15)
    gps = Device(device_id=imei, status="asignado")
    db.add(gps)
    db.flush()
    db.add(
        UnitDevice(
            unit_id=test_unit_data.id,
            device_id=gps.device_id,
            assigned_at=utcnow() - timedelta(days=30),
        )
    )
    org_b = Organization(
        id=uuid4(), account_id=test_account_data.id, name="Org B", status="ACTIVE"
    )
    db.add(org_b)
    db.flush()
    viewer = User(
        id=uuid4(),
        default_organization_id=org_b.id,
        cognito_sub=f"viewer-{uuid4()}",
        email=f"viewer-{uuid4().hex[:8]}@test.com",
        full_name="Viewer B",
    )
    db.add(viewer)
    db.flush()
    db.add(
        OrganizationUser(
            organization_id=org_b.id,
            user_id=viewer.id,
            role=OrganizationRole.MEMBER.value,
        )
    )
    db.commit()
    for obj in (gps, test_unit_data, viewer):
        db.refresh(obj)

    client = authenticated_client
    team_id = _create_team(client)
    _join(client, team_id, viewer, test_user_data)
    me = _my_member_id(client, team_id, test_user_data.id)
    post = _share(
        client, team_id, me, source_type="vehicle", unit_id=str(test_unit_data.id)
    )
    assert post.status_code == _http.HTTP_201_CREATED, post.text
    return {
        "client": client,
        "owner": test_user_data,
        "viewer": viewer,
        "team_id": team_id,
        "member_id": me,
        "unit": test_unit_data,
        "gps": gps,
        "post": post,
        "share_id": post.json()["data"]["id"],
    }


def _listar(api, user):
    _act_as(user)
    try:
        res = api["client"].get(f"/api/v1/teams/{api['team_id']}/shares")
    finally:
        _act_as(api["owner"])
    assert res.status_code == _http.HTTP_200_OK, res.text
    return res


def _del_share(res, share_id):
    return next(s for s in res.json()["data"] if s["id"] == share_id)


def _esperados(api):
    return {
        "unit_ref": str(api["unit"].unit_ref),
        "device_ref": str(api["gps"].device_ref),
        "unit_name": api["unit"].name,
        "plate": PLACA_A,
    }


def _sin_fugas(api, res):
    assert api["gps"].device_id not in res.text
    assert "organization_id" not in res.text
    assert "account_id" not in res.text


def test_api_b_lista_el_share_con_los_cuatro_campos(api):
    res = _listar(api, api["viewer"])
    data = _del_share(res, api["share_id"])

    assert data["is_effective"] is True
    assert {k: data[k] for k in CAMPOS} == _esperados(api)
    _sin_fugas(api, res)


def test_api_plate_sale_de_vehicle_profile(api, db_session):
    """Si cambia la placa del perfil, cambia la del share en la siguiente
    petición: no hay otra fuente."""
    db_session.query(VehicleProfile).filter_by(unit_id=api["unit"].id).update(
        {"plate": "OTRA-999"}
    )
    db_session.commit()

    data = _del_share(_listar(api, api["viewer"]), api["share_id"])
    assert data["plate"] == "OTRA-999"


def _assert_dentro_del_alcance(db, user, res, alcances):
    """Propiedad: todo `unit_ref`/`device_ref` devuelto está en el alcance del
    data token de `user` en el mismo instante, y apunta a la unidad del share."""
    assert len(alcances) == 1, "una sola evaluación del alcance por petición"
    subject, now, refs_endpoint = alcances[0]
    assert subject == subject_for_user(user)
    # Recalculado aparte, con la misma función que emite el data token.
    refs = accessible_refs(db, subject_for_user(user), now=now)
    assert refs == refs_endpoint

    datos = res.json()["data"]
    filas = datos if isinstance(datos, list) else [datos]
    con_campos = [s for s in filas if s["unit_ref"] is not None]
    assert con_campos
    for s in filas:
        if s["unit_ref"] is None:
            assert all(s[k] is None for k in CAMPOS)
            continue
        unit_ref = UUID(s["unit_ref"])
        assert unit_ref in refs.units
        assert refs.units[unit_ref].internal_id == s["unit_id"]
        if s["device_ref"] is not None:
            assert UUID(s["device_ref"]) in refs.devices


def test_api_propiedad_lo_de_b_esta_en_su_data_token(api, db_session, alcances):
    alcances.clear()  # solo cuenta la petición bajo prueba
    res = _listar(api, api["viewer"])
    _assert_dentro_del_alcance(db_session, api["viewer"], res, alcances)
    _, _, refs = alcances[0]
    unit_ref = UUID(_del_share(res, api["share_id"])["unit_ref"])
    assert refs.units[unit_ref].access == "shared"


def test_api_a_ve_su_propia_unidad_como_full(api, db_session, alcances):
    alcances.clear()  # solo cuenta la petición bajo prueba
    res = _listar(api, api["owner"])
    data = _del_share(res, api["share_id"])

    assert {k: data[k] for k in CAMPOS} == _esperados(api)
    _assert_dentro_del_alcance(db_session, api["owner"], res, alcances)
    _, _, refs = alcances[0]
    assert refs.units[UUID(data["unit_ref"])].access == "full"
    _sin_fugas(api, res)


def test_api_post_devuelve_los_campos(api):
    data = api["post"].json()["data"]
    assert data["is_effective"] is True
    assert {k: data[k] for k in CAMPOS} == _esperados(api)
    _sin_fugas(api, api["post"])


def test_api_post_cumple_la_propiedad(
    db_session, authenticated_client, test_user_data, mock_kafka_producer, alcances
):
    unidad = Unit(id=uuid4(), organization_id=test_user_data.organization_id, name="P")
    db_session.add(unidad)
    db_session.commit()
    db_session.refresh(unidad)
    team_id = _create_team(authenticated_client)
    me = _my_member_id(authenticated_client, team_id, test_user_data.id)

    res = _share(
        authenticated_client,
        team_id,
        me,
        source_type="vehicle",
        unit_id=str(unidad.id),
    )
    assert res.status_code == _http.HTTP_201_CREATED, res.text
    _assert_dentro_del_alcance(db_session, test_user_data, res, alcances)
    data = res.json()["data"]
    assert data["unit_ref"] == str(unidad.unit_ref)
    assert data["device_ref"] is None


def test_api_patch_devuelve_los_campos(api, db_session, alcances):
    alcances.clear()  # solo cuenta la petición bajo prueba
    url = f"/api/v1/teams/{api['team_id']}/shares/{api['share_id']}"
    vence = (utcnow() + timedelta(days=3)).isoformat()

    res = api["client"].patch(url, json={"expires_at": vence})
    assert res.status_code == _http.HTTP_200_OK, res.text
    data = res.json()["data"]

    assert data["is_effective"] is True
    assert {k: data[k] for k in CAMPOS} == _esperados(api)
    _assert_dentro_del_alcance(db_session, api["owner"], res, alcances)
    _sin_fugas(api, res)


def test_api_patch_que_pausa_no_calcula_y_va_en_null(api, alcances):
    alcances.clear()  # solo cuenta la petición bajo prueba
    url = f"/api/v1/teams/{api['team_id']}/shares/{api['share_id']}"

    res = api["client"].patch(url, json={"status": "paused"})
    assert res.status_code == _http.HTTP_200_OK, res.text
    data = res.json()["data"]

    assert data["is_effective"] is False
    assert all(data[k] is None for k in CAMPOS)
    assert alcances == []


def test_api_unidad_sin_gps_device_ref_null_y_resto_lleno(api, db_session, alcances):
    sin_gps = Unit(
        id=uuid4(), organization_id=api["owner"].organization_id, name="Sin GPS"
    )
    db_session.add(sin_gps)
    db_session.flush()
    _con_placa(db_session, sin_gps, "SIN-GPS-1")
    db_session.refresh(sin_gps)
    post = _share(
        api["client"],
        api["team_id"],
        api["member_id"],
        source_type="vehicle",
        unit_id=str(sin_gps.id),
    )
    assert post.status_code == _http.HTTP_201_CREATED, post.text
    alcances.clear()

    res = _listar(api, api["viewer"])
    data = _del_share(res, post.json()["data"]["id"])

    assert data["device_ref"] is None
    assert data["unit_ref"] == str(sin_gps.unit_ref)
    assert data["unit_name"] == "Sin GPS"
    assert data["plate"] == "SIN-GPS-1"
    # El otro share sigue con su GPS, y todo en una sola evaluación.
    assert _del_share(res, api["share_id"])["device_ref"] == str(api["gps"].device_ref)
    _assert_dentro_del_alcance(db_session, api["viewer"], res, alcances)


# --- Coste y solo lectura del GET (T7) --------------------------------------
#
# El GET de shares con varios vehículos: el número de sentencias SQL no crece
# con los shares (sin N+1), `accessible_refs` se evalúa una vez por petición y
# la petición no confirma nada ni toca Kafka, ScopeStore o Valkey: cualquier
# intento revienta el test.


def _prohibido(nombre):
    def _falla(*args, **kwargs):
        raise AssertionError(f"el GET de shares no debe invocar {nombre}")

    return _falla


_METODOS_DEL_STORE = (
    "write_scope",
    "revoke_scope",
    "revoke_all_for_subject",
    "live_scope_refs",
    "rewrite_shared_windows",
)


@contextmanager
def _solo_lectura(db, kafka):
    """Durante el bloque, Kafka, ScopeStore y Valkey fallan si se invocan y se
    anotan los commits y las sentencias SQL. Fuera de él, todo vuelve a los
    productores mudos del conftest (los POST de la escena sí publican)."""
    from app.api import deps
    from app.services import scope_store, session_revocation
    from app.services.messaging import control_plane
    from tests.conftest import _GrabadorDeRevocaciones, _SilentKafkaProducer

    anotado = {"commits": [], "sql": []}

    def _commit(session):
        anotado["commits"].append(session)

    def _sql(conn, cursor, statement, parameters, context, executemany):
        anotado["sql"].append(statement)

    conexion = db.connection()
    with pytest.MonkeyPatch.context() as mp:
        kafka.reset_mock()
        kafka.publish_team_event.side_effect = _prohibido("Kafka")
        control_plane.usar_productor(_prohibido("el plano de control (Kafka)"))
        session_revocation.usar_store(_prohibido("el store de revocación"))
        mp.setattr(scope_store, "build_client", _prohibido("Valkey"))
        mp.setattr(deps, "get_scope_store", _prohibido("get_scope_store"))
        mp.setattr(deps, "_scope_store", None)
        for metodo in _METODOS_DEL_STORE:
            mp.setattr(
                scope_store.ScopeStore, metodo, _prohibido(f"ScopeStore.{metodo}")
            )
        event.listen(db, "after_commit", _commit)
        event.listen(conexion, "before_cursor_execute", _sql)
        try:
            yield anotado
        finally:
            event.remove(conexion, "before_cursor_execute", _sql)
            event.remove(db, "after_commit", _commit)
            kafka.publish_team_event.side_effect = None
            control_plane.usar_productor(_SilentKafkaProducer)
            session_revocation.usar_store(_GrabadorDeRevocaciones)
    assert kafka.mock_calls == [], "el GET no publica en Kafka"


def _compartir_otro_vehiculo(db, api, n):
    """A comparte por la API otra unidad suya con placa y GPS propios."""
    unidad = Unit(
        id=uuid4(), organization_id=api["owner"].organization_id, name=f"V{n}"
    )
    db.add(unidad)
    db.flush()
    _con_placa(db, unidad, f"VP-A-{n:03d}")
    gps = Device(device_id=str(uuid4().int % 10**15).zfill(15), status="asignado")
    db.add(gps)
    db.flush()
    db.add(
        UnitDevice(
            unit_id=unidad.id,
            device_id=gps.device_id,
            assigned_at=utcnow() - timedelta(days=1),
        )
    )
    db.commit()
    db.refresh(gps)
    res = _share(
        api["client"],
        api["team_id"],
        api["member_id"],
        source_type="vehicle",
        unit_id=str(unidad.id),
    )
    assert res.status_code == _http.HTTP_201_CREATED, res.text
    return res.json()["data"]["id"], gps


def _get_de_solo_lectura(db, api, user, kafka, alcances):
    alcances.clear()  # solo cuenta la petición bajo prueba
    with _solo_lectura(db, kafka) as anotado:
        res = _listar(api, user)
    assert len(alcances) == 1, "una sola evaluación del alcance por petición"
    assert anotado["commits"] == [], "el GET no confirma nada"
    assert not db.new and not db.dirty and not db.deleted
    return res, anotado["sql"]


@pytest.mark.parametrize("como", ["viewer", "owner"])
def test_api_get_sin_n_mas_1_una_evaluacion_y_solo_lectura(
    api, db_session, alcances, mock_kafka_producer, como
):
    """Con 1 y con 5 shares de vehículo vigentes el GET hace las mismas
    sentencias SQL, evalúa el alcance una vez y no confirma, ni publica en
    Kafka, ni toca ScopeStore o Valkey. Todos los shares traen sus campos."""
    user = api[como]
    kafka = mock_kafka_producer

    res_uno, sql_uno = _get_de_solo_lectura(db_session, api, user, kafka, alcances)
    assert _del_share(res_uno, api["share_id"])["device_ref"] == str(
        api["gps"].device_ref
    )

    nuevos = [_compartir_otro_vehiculo(db_session, api, n) for n in range(2, 6)]

    res_cinco, sql_cinco = _get_de_solo_lectura(db_session, api, user, kafka, alcances)
    assert len(res_cinco.json()["data"]) == 5
    assert len(sql_cinco) == len(sql_uno), (
        "el número de sentencias crece con los shares (N+1)",
        sql_uno,
        sql_cinco,
    )
    for share_id, gps in nuevos:
        data = _del_share(res_cinco, share_id)
        assert data["device_ref"] == str(gps.device_ref)
        assert data["unit_ref"] is not None and data["plate"] is not None
        assert gps.device_id not in res_cinco.text
    _assert_dentro_del_alcance(db_session, user, res_cinco, alcances)
    _sin_fugas(api, res_cinco)
