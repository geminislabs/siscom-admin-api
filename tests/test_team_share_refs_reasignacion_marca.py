"""Reasignación de GPS y aislamiento de marca por los endpoints reales —
NEXUS-S3-BLK-01 · T6 (DEC-5EEBDF).

Misma escena que T4 (`tests/test_team_share_refs.py::api`): A comparte por la
API su vehículo con GPS y placa; B, de una organización hermana de la misma
marca, lo ve por el share.

(a) Se cierra la asignación del GPS (`unassigned_at`) y el GPS pasa a otra
    unidad: en la siguiente petición `device_ref` va null (los otros tres
    siguen llenos); si la unidad compartida recibe otro GPS, sale el nuevo.
(b) Con dos asignaciones abiertas gana la de `assigned_at` más reciente.
(c) Un usuario de otra marca choca con la guardia vigente (403/404) y nunca
    recibe una referencia; ni siquiera se calcula su alcance.
(d) Ninguna respuesta contiene el IMEI ni las cadenas `organization_id` y
    `account_id`.

Nada de esto se decide en el endpoint: `device_ref` sale de la consulta única
de `resolve_share_refs` y solo se entrega si está en `accessible_refs`.
"""

from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import status as _http

from app.models.device import Device
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.services.access_control import accessible_refs, subject_for_user
from app.services.team_service import TENANT_MISMATCH
from app.utils.datetime import utcnow
from tests import test_team_share_refs as _refs
from tests.test_team_shares import _act_as, _create_team, _my_member_id, _share
from tests.test_team_tenant_isolation import _insert_legacy_member, outsider

# Fixtures de T4 (la escena por API, el Kafka simulado y el espía del alcance)
# y el usuario de otra marca de NEXUS-S2-01.
api = _refs.api
alcances = _refs.alcances
mock_kafka_producer = _refs.mock_kafka_producer
outsider = outsider  # noqa: PLW0127 — fixture reexportada
CAMPOS = _refs.CAMPOS
_del_share = _refs._del_share
_esperados = _refs._esperados

NO_MIEMBRO = "No eres miembro de este team"


def _imei() -> str:
    return str(uuid4().int % 10**15).zfill(15)


def _sin_fugas(res, *imeis: str) -> None:
    """(d) Ni el IMEI real de ningún GPS de la escena ni ids internos."""
    for imei in imeis:
        assert imei not in res.text
    assert "organization_id" not in res.text
    assert "account_id" not in res.text


def _get(api, user):
    _act_as(user)
    try:
        return api["client"].get(f"/api/v1/teams/{api['team_id']}/shares")
    finally:
        _act_as(api["owner"])


def _listar(api, user):
    res = _get(api, user)
    assert res.status_code == _http.HTTP_200_OK, res.text
    return res


def _gps(db, unit_id, assigned_at) -> Device:
    device = Device(device_id=_imei(), status="asignado")
    db.add(device)
    db.flush()
    db.add(
        UnitDevice(unit_id=unit_id, device_id=device.device_id, assigned_at=assigned_at)
    )
    db.commit()
    db.refresh(device)
    return device


def _asignacion_abierta(db, api) -> UnitDevice:
    return (
        db.query(UnitDevice)
        .filter(
            UnitDevice.unit_id == api["unit"].id,
            UnitDevice.device_id == api["gps"].device_id,
            UnitDevice.unassigned_at.is_(None),
        )
        .one()
    )


def _assert_en_alcance(db, user, data) -> None:
    """Lo devuelto ⊆ alcance del data token del mismo usuario."""
    refs = accessible_refs(db, subject_for_user(user))
    assert UUID(data["unit_ref"]) in refs.units
    if data["device_ref"] is not None:
        assert UUID(data["device_ref"]) in refs.devices


# --- (a) GPS reasignado a otra unidad ----------------------------------------


def test_gps_reasignado_device_ref_null_y_luego_el_nuevo(api, db_session):
    db = db_session
    viejo = api["gps"]
    antes = _listar(api, api["viewer"])
    assert _del_share(antes, api["share_id"])["device_ref"] == str(viejo.device_ref)
    _sin_fugas(antes, viejo.device_id)

    # Se cierra la asignación y el GPS pasa a otra unidad de A.
    otra = Unit(id=uuid4(), organization_id=api["unit"].organization_id, name="Otra")
    db.add(otra)
    db.flush()
    _asignacion_abierta(db, api).unassigned_at = utcnow() - timedelta(minutes=5)
    db.add(
        UnitDevice(
            unit_id=otra.id,
            device_id=viejo.device_id,
            assigned_at=utcnow() - timedelta(minutes=5),
        )
    )
    db.commit()

    for user in (api["viewer"], api["owner"]):
        res = _listar(api, user)
        data = _del_share(res, api["share_id"])
        assert data["is_effective"] is True
        assert data["device_ref"] is None
        assert data["unit_ref"] == str(api["unit"].unit_ref)
        assert data["unit_name"] == api["unit"].name
        assert data["plate"] == _refs.PLACA_A
        _sin_fugas(res, viejo.device_id)
    # B no recibe el GPS en ningún share: la otra unidad no está compartida.
    assert str(viejo.device_ref) not in _listar(api, api["viewer"]).text

    # La unidad compartida recibe un GPS nuevo: sale el nuevo.
    nuevo = _gps(db, api["unit"].id, utcnow() - timedelta(minutes=1))
    res = _listar(api, api["viewer"])
    data = _del_share(res, api["share_id"])
    assert data["device_ref"] == str(nuevo.device_ref)
    assert str(viejo.device_ref) not in res.text
    _assert_en_alcance(db, api["viewer"], data)
    _sin_fugas(res, viejo.device_id, nuevo.device_id)


def test_gps_desasignado_sin_reemplazo_device_ref_null(api, db_session):
    _asignacion_abierta(db_session, api).unassigned_at = utcnow()
    db_session.commit()

    res = _listar(api, api["viewer"])
    data = _del_share(res, api["share_id"])
    assert data["device_ref"] is None
    assert {k: data[k] for k in CAMPOS if k != "device_ref"} == {
        k: v for k, v in _esperados(api).items() if k != "device_ref"
    }
    _sin_fugas(res, api["gps"].device_id)


# --- (b) Dos asignaciones abiertas -------------------------------------------


def test_dos_gps_actuales_gana_el_de_assigned_at_mas_reciente(api, db_session):
    # El GPS de la escena se asignó hace 30 días.
    reciente = _gps(db_session, api["unit"].id, utcnow() - timedelta(days=1))
    antiguo = _gps(db_session, api["unit"].id, utcnow() - timedelta(days=60))

    for user in (api["viewer"], api["owner"]):
        res = _listar(api, user)
        data = _del_share(res, api["share_id"])
        assert data["device_ref"] == str(reciente.device_ref)
        assert str(antiguo.device_ref) not in res.text
        assert str(api["gps"].device_ref) not in res.text
        _assert_en_alcance(db_session, user, data)
        _sin_fugas(res, api["gps"].device_id, reciente.device_id, antiguo.device_id)


def test_el_mas_reciente_se_cierra_vuelve_el_anterior(api, db_session):
    reciente = _gps(db_session, api["unit"].id, utcnow() - timedelta(days=1))
    assert _del_share(_listar(api, api["viewer"]), api["share_id"])[
        "device_ref"
    ] == str(reciente.device_ref)

    db_session.query(UnitDevice).filter_by(device_id=reciente.device_id).update(
        {"unassigned_at": utcnow()}
    )
    db_session.commit()

    res = _listar(api, api["viewer"])
    assert _del_share(res, api["share_id"])["device_ref"] == str(api["gps"].device_ref)
    _sin_fugas(res, api["gps"].device_id, reciente.device_id)


# --- (c) Viewer de otra marca -------------------------------------------------


def _hacer_owner_de_su_org(db, user) -> None:
    db.add(
        OrganizationUser(
            organization_id=user.default_organization_id,
            user_id=user.id,
            role=OrganizationRole.OWNER.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )
    db.commit()
    db.refresh(user)


def _assert_sin_refs_de_a(api, res) -> None:
    assert str(api["unit"].unit_ref) not in res.text
    assert str(api["gps"].device_ref) not in res.text
    assert api["unit"].name not in res.text
    assert _refs.PLACA_A not in res.text
    _sin_fugas(res, api["gps"].device_id)


def test_otra_marca_sin_membresia_la_guardia_responde_403(
    api, db_session, outsider, alcances
):
    _hacer_owner_de_su_org(db_session, outsider)
    alcances.clear()

    res = _get(api, outsider)
    assert res.status_code == _http.HTTP_403_FORBIDDEN, res.text
    assert res.json()["detail"] == NO_MIEMBRO
    _assert_sin_refs_de_a(api, res)
    assert alcances == []


def test_otra_marca_miembro_legado_no_lista_ni_modifica(
    api, db_session, outsider, alcances
):
    """Membresía cruzada heredada (patrón de `test_team_tenant_isolation`): la
    guardia de marca responde 403 en GET, POST y PATCH antes de calcular
    alcance alguno."""
    _hacer_owner_de_su_org(db_session, outsider)
    legacy = _insert_legacy_member(db_session, api["team_id"], outsider, "OWNER")
    alcances.clear()

    respuestas = [_get(api, outsider)]
    _act_as(outsider)
    try:
        respuestas.append(
            api["client"].patch(
                f"/api/v1/teams/{api['team_id']}/shares/{api['share_id']}",
                json={"expires_at": (utcnow() + timedelta(days=2)).isoformat()},
            )
        )
        respuestas.append(
            api["client"].post(
                f"/api/v1/teams/{api['team_id']}/members/{legacy.id}/shares",
                json={"source_type": "vehicle", "unit_id": str(api["unit"].id)},
            )
        )
    finally:
        _act_as(api["owner"])

    for res in respuestas:
        assert res.status_code == _http.HTTP_403_FORBIDDEN, res.text
        assert res.json()["detail"] == TENANT_MISMATCH
        _assert_sin_refs_de_a(api, res)
    assert alcances == []

    # B, de la marca correcta, sigue viendo lo suyo.
    data = _del_share(_listar(api, api["viewer"]), api["share_id"])
    assert {k: data[k] for k in CAMPOS} == _esperados(api)


def test_otra_marca_en_su_propio_team_nunca_recibe_refs_de_a(api, db_session, outsider):
    """El usuario de otra marca comparte su vehículo en su propio team: ve sus
    referencias y ninguna de la marca de A."""
    _hacer_owner_de_su_org(db_session, outsider)
    suya = Unit(
        id=uuid4(), organization_id=outsider.default_organization_id, name="De X"
    )
    db_session.add(suya)
    db_session.commit()
    db_session.refresh(suya)
    gps_x = _gps(db_session, suya.id, utcnow() - timedelta(days=2))

    _act_as(outsider)
    try:
        team_x = _create_team(api["client"])
        me = _my_member_id(api["client"], team_x, outsider.id)
        post = _share(
            api["client"], team_x, me, source_type="vehicle", unit_id=str(suya.id)
        )
        assert post.status_code == _http.HTTP_201_CREATED, post.text
        res = api["client"].get(f"/api/v1/teams/{team_x}/shares")
    finally:
        _act_as(api["owner"])

    assert res.status_code == _http.HTTP_200_OK, res.text
    (data,) = res.json()["data"]
    assert data["unit_ref"] == str(suya.unit_ref)
    assert data["device_ref"] == str(gps_x.device_ref)
    for r in (post, res):
        _assert_sin_refs_de_a(api, r)
        _sin_fugas(r, gps_x.device_id)

    # Y B (marca de A) no ve nada de X.
    res_b = _listar(api, api["viewer"])
    assert str(suya.unit_ref) not in res_b.text
    assert str(gps_x.device_ref) not in res_b.text
    _sin_fugas(res_b, gps_x.device_id, api["gps"].device_id)
