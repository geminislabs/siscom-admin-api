"""Shares sin derecho por los endpoints reales — NEXUS-S3-BLK-01 · T5 (DEC-5EEBDF).

Misma escena que T4 (`tests/test_team_share_refs.py::api`): A (owner de su
organización) comparte por la API su vehículo con GPS y placa; B es `member`
sin unidades de una organización hermana de la misma marca y solo ve la unidad
por el share.

En cada caso se quita una condición del derecho y se pide `GET /shares` como B
(y, donde aplica, como A). Resultado esperado: el share afectado sigue
listándose con su estado y vigencia, pero con `unit_ref`, `device_ref`,
`unit_name` y `plate` en null; o bien la guardia vigente del endpoint
(`require_membership`) responde su 403 de siempre. Ningún caso filtra el IMEI,
`organization_id` ni `account_id`.

El endpoint no evalúa ninguna de estas condiciones: todas salen de
`accessible_refs` (el alcance del data token) o de `is_effective`.
"""

from datetime import timedelta

import pytest
from fastapi import status as _http
from sqlalchemy import text

from app.models.organization_user import OrganizationRole, OrganizationUser
from app.models.team import MembershipEndReason, Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.services.team_service import MEMBERSHIP_EXPIRED
from app.utils.datetime import utcnow
from tests import test_team_share_refs as _refs
from tests.test_team_shares import _act_as

# Fixtures de T4 (la escena por API y el Kafka simulado).
api = _refs.api
mock_kafka_producer = _refs.mock_kafka_producer
CAMPOS = _refs.CAMPOS
_del_share = _refs._del_share
_esperados = _refs._esperados
_sin_fugas = _refs._sin_fugas

NO_MIEMBRO = "No eres miembro de este team"


def _get(api, user):
    """`GET /shares` como `user`, sin exigir 200 (para fijar la guardia)."""
    _act_as(user)
    try:
        return api["client"].get(f"/api/v1/teams/{api['team_id']}/shares")
    finally:
        _act_as(api["owner"])


def _listar(api, user):
    res = _get(api, user)
    assert res.status_code == _http.HTTP_200_OK, res.text
    return res


def _assert_en_null(api, res, *, is_effective=False):
    """El share sigue en la lista, con su estado, y los cuatro campos en null."""
    data = _del_share(res, api["share_id"])
    assert data["is_effective"] is is_effective
    assert {k: data[k] for k in CAMPOS} == dict.fromkeys(CAMPOS)
    assert str(api["unit"].unit_ref) not in res.text
    assert str(api["gps"].device_ref) not in res.text
    _sin_fugas(api, res)
    return data


def _share_row(db, api) -> TeamShare:
    db.expire_all()
    return db.get(TeamShare, api["share_id"])


def _membresia(db, api, user) -> TeamMember:
    return (
        db.query(TeamMember)
        .filter(
            TeamMember.team_id == api["team_id"],
            TeamMember.user_id == user.id,
            TeamMember.ended_at.is_(None),
        )
        .one()
    )


def _org_user_de_a(db, api) -> OrganizationUser:
    return (
        db.query(OrganizationUser)
        .filter(
            OrganizationUser.user_id == api["owner"].id,
            OrganizationUser.organization_id == api["unit"].organization_id,
        )
        .one()
    )


@pytest.fixture
def b_ve_los_campos(api):
    """Punto de partida de cada caso: B ve hoy los cuatro campos."""
    data = _del_share(_listar(api, api["viewer"]), api["share_id"])
    assert {k: data[k] for k in CAMPOS} == _esperados(api)
    return api


# --- Estado y vigencia del share --------------------------------------------


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_share_pausado_o_revocado_va_en_null(b_ve_los_campos, estado):
    api = b_ve_los_campos
    url = f"/api/v1/teams/{api['team_id']}/shares/{api['share_id']}"
    res = api["client"].patch(url, json={"status": estado})
    assert res.status_code == _http.HTTP_200_OK, res.text

    for user in (api["viewer"], api["owner"]):
        data = _assert_en_null(api, _listar(api, user))
        assert data["status"] == estado


def test_share_vencido_va_en_null(b_ve_los_campos, db_session):
    api = b_ve_los_campos
    share = _share_row(db_session, api)
    share.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()

    for user in (api["viewer"], api["owner"]):
        data = _assert_en_null(api, _listar(api, user))
        assert data["status"] == "active"
        assert data["remaining_seconds"] == 0


# --- Membresías ---------------------------------------------------------------


def test_membresia_del_viewer_terminada_la_guardia_responde_403(
    b_ve_los_campos, db_session
):
    api = b_ve_los_campos
    m_b = _membresia(db_session, api, api["viewer"])
    m_b.ended_at = utcnow() - timedelta(seconds=1)
    m_b.ended_reason = MembershipEndReason.LEFT.value
    db_session.commit()

    res = _get(api, api["viewer"])
    assert res.status_code == _http.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == NO_MIEMBRO
    _sin_fugas(api, res)
    assert str(api["unit"].unit_ref) not in res.text


def test_membresia_del_viewer_vencida_la_guardia_responde_403(
    b_ve_los_campos, db_session
):
    api = b_ve_los_campos
    _membresia(db_session, api, api["viewer"]).expires_at = utcnow() - timedelta(
        seconds=1
    )
    db_session.commit()

    res = _get(api, api["viewer"])
    assert res.status_code == _http.HTTP_403_FORBIDDEN
    assert res.json()["detail"] == MEMBERSHIP_EXPIRED
    _sin_fugas(api, res)
    assert str(api["unit"].unit_ref) not in res.text


def test_membresia_de_quien_comparte_vencida(b_ve_los_campos, db_session):
    """El reloj de A apaga el share. `GET /shares` ya no lista shares de
    miembros vencidos (`active_member_filter()`), así que B no lo recibe; A
    choca con la guardia de siempre."""
    api = b_ve_los_campos
    _membresia(db_session, api, api["owner"]).expires_at = utcnow() - timedelta(
        seconds=1
    )
    db_session.commit()

    res = _listar(api, api["viewer"])
    assert all(s["id"] != api["share_id"] for s in res.json()["data"])
    assert str(api["unit"].unit_ref) not in res.text
    assert str(api["gps"].device_ref) not in res.text
    _sin_fugas(api, res)

    res_a = _get(api, api["owner"])
    assert res_a.status_code == _http.HTTP_403_FORBIDDEN
    assert res_a.json()["detail"] == MEMBERSHIP_EXPIRED


# --- Team ---------------------------------------------------------------------


def test_team_suspendido_200_con_campos_null(b_ve_los_campos, db_session):
    """`is_effective` solo mira relojes, así que sigue True; quien corta es el
    alcance (`shared_unit_windows` exige team `ACTIVE`): B recibe null. A sigue
    viendo su propia unidad por derecho propio (`access: full`), exactamente
    como su data token: el endpoint no añade ni quita nada a esa regla."""
    api = b_ve_los_campos
    db_session.get(Team, api["team_id"]).status = "SUSPENDED"
    db_session.commit()

    data = _assert_en_null(api, _listar(api, api["viewer"]), is_effective=True)
    assert data["status"] == "active"

    res_a = _listar(api, api["owner"])
    propio = _del_share(res_a, api["share_id"])
    assert {k: propio[k] for k in CAMPOS} == _esperados(api)
    _sin_fugas(api, res_a)


def test_team_vencido_200_con_campos_null(b_ve_los_campos, db_session):
    api = b_ve_los_campos
    db_session.get(Team, api["team_id"]).expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()

    for user in (api["viewer"], api["owner"]):
        _assert_en_null(api, _listar(api, user))


# --- Unidad -------------------------------------------------------------------


def test_unidad_con_deleted_at_va_en_null(b_ve_los_campos, db_session):
    api = b_ve_los_campos
    db_session.get(Unit, api["unit"].id).deleted_at = utcnow()
    db_session.commit()

    for user in (api["viewer"], api["owner"]):
        _assert_en_null(api, _listar(api, user))


# --- Quien comparte deja de ser owner -----------------------------------------


def test_sharer_deja_de_ser_owner_por_el_orm(b_ve_los_campos, db_session):
    """Por el ORM el `before_flush` (NEXUS-S3-05b3) revoca el share: B lo sigue
    viendo listado como `revoked`, con los campos en null."""
    api = b_ve_los_campos
    _org_user_de_a(db_session, api).role = OrganizationRole.MEMBER.value
    db_session.commit()

    assert _share_row(db_session, api).status == "revoked"
    for user in (api["viewer"], api["owner"]):
        data = _assert_en_null(api, _listar(api, user))
        assert data["status"] == "revoked"


def test_sharer_deja_de_ser_owner_por_update_directo(b_ve_los_campos, db_session):
    """Un UPDATE directo a `organization_users` no pasa por el ORM: el share
    sigue `active` e `is_effective` sigue True, pero `shared_unit_windows` (la
    defensa en profundidad del alcance) ya no concede la unidad a B, y A deja
    de verla por derecho propio. El endpoint no tiene otra regla: null."""
    api = b_ve_los_campos
    db_session.execute(
        text(
            "UPDATE organization_users SET role = :rol "
            "WHERE user_id = :u AND organization_id = :o"
        ),
        {
            "rol": OrganizationRole.MEMBER.value,
            "u": api["owner"].id,
            "o": api["unit"].organization_id,
        },
    )
    db_session.commit()

    assert _share_row(db_session, api).status == "active"
    assert _org_user_de_a(db_session, api).role == OrganizationRole.MEMBER.value
    for user in (api["viewer"], api["owner"]):
        data = _assert_en_null(api, _listar(api, user), is_effective=True)
        assert data["status"] == "active"
