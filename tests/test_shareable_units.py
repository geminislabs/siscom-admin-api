"""Tabla de verdad de `can_share_unit` — NEXUS-S3-05e (T7).

`can_share_unit(db, team, user, unit)` es la única regla de «quién puede
compartir» un vehículo con un team. Estos tests la ejercitan como función de
servicio, sin HTTP: cada fila arma su propio usuario y su propia unidad y fija
el resultado esperado.

Todos los usuarios de la tabla son `is_master=True`, y la tabla se repite con
`is_master=False`: el resultado no cambia en ninguna fila. Así queda probado
que `is_master` no concede nada; solo concede ser OWNER con membresía ACTIVE
en la organización de la unidad, dentro de la misma marca que el team.
"""

from uuid import uuid4

import pytest

from app.models.account import Account
from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.user import User
from app.models.user_unit import UserUnit
from app.services.team_share_service import _derecho_a_compartir, can_share_unit
from app.utils.datetime import utcnow


def _user(db, org_id, *, is_master, role=None, status=MembershipStatus.ACTIVE):
    """Usuario con (opcionalmente) una membresía en `org_id`."""
    user = User(
        id=uuid4(),
        default_organization_id=org_id,
        cognito_sub=f"cs-{uuid4()}",
        email=f"cs-{uuid4().hex[:8]}@test.com",
        full_name="Can Share",
        is_master=is_master,
    )
    db.add(user)
    db.flush()
    if role is not None:
        db.add(
            OrganizationUser(
                organization_id=org_id,
                user_id=user.id,
                role=role.value,
                status=status.value,
            )
        )
    db.commit()
    db.refresh(user)
    return user


def _unit(db, org_id, *, deleted=False) -> Unit:
    unit = Unit(id=uuid4(), organization_id=org_id, name=f"U-{uuid4().hex[:6]}")
    if deleted:
        unit.deleted_at = utcnow()
    db.add(unit)
    db.commit()
    return unit


def _foreign_org(db) -> Organization:
    """Organización de otra cuenta (otra marca)."""
    account = Account(id=uuid4(), name="Otra Marca", status="ACTIVE")
    db.add(account)
    db.commit()
    org = Organization(
        id=uuid4(), account_id=account.id, name="Org ajena", status="ACTIVE"
    )
    db.add(org)
    db.commit()
    return org


# --- Filas de la tabla. Cada una devuelve (user, unit). ---


def _sin_unidad(db, org, is_master):
    user = _user(db, org.id, is_master=is_master, role=OrganizationRole.OWNER)
    return user, None


def _unidad_borrada(db, org, is_master):
    user = _user(db, org.id, is_master=is_master, role=OrganizationRole.OWNER)
    return user, _unit(db, org.id, deleted=True)


def _unidad_de_otra_cuenta(db, org, is_master):
    # El usuario es OWNER ACTIVE de la organización ajena: lo único que falla
    # es la marca. Prueba que la comprobación de cuenta decide por sí sola.
    foreign = _foreign_org(db)
    user = _user(db, foreign.id, is_master=is_master, role=OrganizationRole.OWNER)
    return user, _unit(db, foreign.id)


def _member_con_la_unidad_concedida(db, org, is_master):
    # MEMBER de la org con la unidad en `user_units` (rol admin, el máximo):
    # tener la unidad concedida no da derecho a reexponerla en un team.
    user = _user(db, org.id, is_master=is_master, role=OrganizationRole.MEMBER)
    unit = _unit(db, org.id)
    db.add(UserUnit(user_id=user.id, unit_id=unit.id, role="admin"))
    db.commit()
    db.refresh(user)
    return user, unit


def _owner_con_membresia_inactiva(db, org, is_master):
    user = _user(
        db,
        org.id,
        is_master=is_master,
        role=OrganizationRole.OWNER,
        status=MembershipStatus.INACTIVE,
    )
    return user, _unit(db, org.id)


def _owner_activo(db, org, is_master):
    user = _user(db, org.id, is_master=is_master, role=OrganizationRole.OWNER)
    return user, _unit(db, org.id)


TABLA_DE_VERDAD = [
    pytest.param(_sin_unidad, False, id="unidad-none"),
    pytest.param(_unidad_borrada, False, id="unidad-con-deleted_at"),
    pytest.param(_unidad_de_otra_cuenta, False, id="unidad-de-otra-cuenta"),
    pytest.param(
        _member_con_la_unidad_concedida, False, id="member-con-unidad-en-user_units"
    ),
    pytest.param(_owner_con_membresia_inactiva, False, id="owner-no-active"),
    pytest.param(_owner_activo, True, id="owner-activo"),
]


@pytest.fixture
def team(db_session, test_organization_data):
    team = Team(
        account_id=test_organization_data.account_id,
        name="Familia",
        type="FAMILY",
        status="ACTIVE",
    )
    db_session.add(team)
    db_session.commit()
    return team


@pytest.mark.parametrize("is_master", [True, False], ids=["master", "no-master"])
@pytest.mark.parametrize("armar, esperado", TABLA_DE_VERDAD)
def test_can_share_unit_tabla_de_verdad(
    db_session, test_organization_data, team, armar, esperado, is_master
):
    user, unit = armar(db_session, test_organization_data, is_master)
    assert user.is_master is is_master

    assert can_share_unit(db_session, team, user, unit) is esperado


def test_owner_activo_es_la_unica_fila_true():
    """La tabla tiene exactamente una fila que concede: OWNER activo."""
    verdaderas = [p.values[0] for p in TABLA_DE_VERDAD if p.values[1] is True]
    assert verdaderas == [_owner_activo]


def test_is_master_no_rescata_a_un_member(db_session, test_organization_data, team):
    """Mismo usuario, misma unidad: subir `is_master` no cambia la respuesta,
    y subirle el rol a OWNER sí."""
    user, unit = _member_con_la_unidad_concedida(
        db_session, test_organization_data, is_master=False
    )
    assert can_share_unit(db_session, team, user, unit) is False

    user.is_master = True
    db_session.commit()
    assert can_share_unit(db_session, team, user, unit) is False

    membership = (
        db_session.query(OrganizationUser)
        .filter_by(organization_id=test_organization_data.id, user_id=user.id)
        .one()
    )
    membership.role = OrganizationRole.OWNER.value
    db_session.commit()
    db_session.refresh(user)
    assert can_share_unit(db_session, team, user, unit) is True


# --- Núcleo puro `_derecho_a_compartir` (NEXUS-S3-05b3, T1) ------------------
#
# Sin base ni ORM: la misma regla evaluada con valores sueltos, para poder
# aplicarla a los valores de antes (`history.deleted`) y a los de después.

_CUENTA = uuid4()
_OTRA_CUENTA = uuid4()
_OWNER = OrganizationRole.OWNER.value
_ACTIVA = MembershipStatus.ACTIVE.value

TABLA_PURA = [
    pytest.param(None, _CUENTA, _CUENTA, _OWNER, _ACTIVA, True, id="owner-activo"),
    pytest.param(utcnow(), _CUENTA, _CUENTA, _OWNER, _ACTIVA, False, id="borrada"),
    pytest.param(None, _OTRA_CUENTA, _CUENTA, _OWNER, _ACTIVA, False, id="otra-marca"),
    pytest.param(None, None, _CUENTA, _OWNER, _ACTIVA, False, id="cuenta-nula"),
    pytest.param(
        None,
        _CUENTA,
        _CUENTA,
        OrganizationRole.MEMBER.value,
        _ACTIVA,
        False,
        id="member",
    ),
    pytest.param(
        None,
        _CUENTA,
        _CUENTA,
        OrganizationRole.ADMIN.value,
        _ACTIVA,
        False,
        id="admin",
    ),
    pytest.param(
        None,
        _CUENTA,
        _CUENTA,
        _OWNER,
        MembershipStatus.INACTIVE.value,
        False,
        id="owner-inactivo",
    ),
    pytest.param(None, _CUENTA, _CUENTA, None, None, False, id="sin-membresia"),
    pytest.param(
        None,
        _CUENTA,
        _CUENTA,
        OrganizationRole.OWNER,
        MembershipStatus.ACTIVE,
        True,
        id="enums-equivalen-a-valores",
    ),
]


@pytest.mark.parametrize(
    "deleted_at, unit_account, team_account, role, status, esperado", TABLA_PURA
)
def test_derecho_a_compartir_tabla_pura(
    deleted_at, unit_account, team_account, role, status, esperado
):
    assert (
        _derecho_a_compartir(deleted_at, unit_account, team_account, role, status)
        is esperado
    )


def test_can_share_unit_delega_en_el_nucleo_puro(
    db_session, test_organization_data, team
):
    """`can_share_unit` y `_derecho_a_compartir` coinciden en cada fila de la
    tabla de verdad con base: la envoltura solo resuelve los valores actuales."""
    for fabrica, esperado in (p.values[:2] for p in TABLA_DE_VERDAD):
        user, unit = fabrica(db_session, test_organization_data, False)
        if unit is None:
            # Sin unidad no hay valores que pasar al núcleo; la envoltura
            # responde False sin consultarlo.
            assert can_share_unit(db_session, team, user, unit) is esperado
            continue
        membership = (
            db_session.query(OrganizationUser)
            .filter_by(organization_id=unit.organization_id, user_id=user.id)
            .one_or_none()
        )
        puro = _derecho_a_compartir(
            unit.deleted_at,
            db_session.get(Organization, unit.organization_id).account_id,
            team.account_id,
            membership.role if membership else None,
            membership.status if membership else None,
        )
        assert puro is esperado
        assert can_share_unit(db_session, team, user, unit) is puro


# --- NEXUS-S3-05b3 · T5: criterio 2 en `GET /teams/{id}/shareable-units` ----


@pytest.fixture
def escena_shareable(db_session, test_organization_data, test_user_data, team):
    """Owner ACTIVE (`test_user_data`) miembro del team con dos unidades vivas
    en su organización: `objetivo` (sobre la que actúa cada test) y `control`
    (que sigue compartible si el usuario conserva el rol owner)."""
    member = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=test_user_data.id,
        role="OWNER",
    )
    db_session.add(member)
    db_session.commit()
    objetivo = _unit(db_session, test_organization_data.id)
    control = _unit(db_session, test_organization_data.id)
    return {
        "team": team,
        "member": member,
        "org": test_organization_data,
        "user": test_user_data,
        "objetivo": objetivo,
        "control": control,
    }


def _shareable_ids(client, team_id) -> set[str]:
    res = client.get(f"/api/v1/teams/{team_id}/shareable-units")
    assert res.status_code == 200, res.text
    return {u["unit_id"] for u in res.json()["data"]}


def test_t5_unidad_con_deleted_at_no_aparece_en_shareable_units(
    db_session, authenticated_client, escena_shareable
):
    team = escena_shareable["team"]
    objetivo = escena_shareable["objetivo"]
    control = escena_shareable["control"]

    antes = _shareable_ids(authenticated_client, team.id)
    assert {str(objetivo.id), str(control.id)} <= antes

    objetivo.deleted_at = utcnow()
    db_session.commit()

    despues = _shareable_ids(authenticated_client, team.id)
    assert str(objetivo.id) not in despues
    assert str(control.id) in despues


@pytest.mark.parametrize(
    "rol_en_destino",
    [None, OrganizationRole.MEMBER],
    ids=["sin-membresia", "solo-member"],
)
def test_t5_unidad_reasignada_no_aparece_en_shareable_units(
    db_session, authenticated_client, escena_shareable, rol_en_destino
):
    team = escena_shareable["team"]
    org = escena_shareable["org"]
    user = escena_shareable["user"]
    objetivo = escena_shareable["objetivo"]
    control = escena_shareable["control"]

    antes = _shareable_ids(authenticated_client, team.id)
    assert {str(objetivo.id), str(control.id)} <= antes

    destino = Organization(
        id=uuid4(),
        account_id=org.account_id,
        name="Org destino sin owner",
        status="ACTIVE",
    )
    db_session.add(destino)
    db_session.flush()
    if rol_en_destino is not None:
        db_session.add(
            OrganizationUser(
                organization_id=destino.id,
                user_id=user.id,
                role=rol_en_destino.value,
            )
        )
    objetivo.organization_id = destino.id
    db_session.commit()

    despues = _shareable_ids(authenticated_client, team.id)
    assert str(objetivo.id) not in despues
    assert str(control.id) in despues


def test_t5_owner_degradado_a_member_no_ve_unidades_en_shareable_units(
    db_session, authenticated_client, escena_shareable
):
    team = escena_shareable["team"]
    org = escena_shareable["org"]
    user = escena_shareable["user"]
    objetivo = escena_shareable["objetivo"]
    control = escena_shareable["control"]

    antes = _shareable_ids(authenticated_client, team.id)
    assert {str(objetivo.id), str(control.id)} <= antes

    membresia = (
        db_session.query(OrganizationUser)
        .filter_by(organization_id=org.id, user_id=user.id)
        .one()
    )
    membresia.role = OrganizationRole.MEMBER.value
    db_session.commit()

    res = authenticated_client.get(f"/api/v1/teams/{team.id}/shareable-units")
    assert res.status_code == 200, res.text
    assert res.json() == {"data": []}


def _borrar_unidad(db, esc):
    esc["objetivo"].deleted_at = utcnow()


def _reasignar_unidad(db, esc):
    destino = Organization(
        id=uuid4(),
        account_id=esc["org"].account_id,
        name="Destino tras share",
        status="ACTIVE",
    )
    db.add(destino)
    db.flush()
    esc["objetivo"].organization_id = destino.id


def _degradar_a_member(db, esc):
    membresia = (
        db.query(OrganizationUser)
        .filter_by(organization_id=esc["org"].id, user_id=esc["user"].id)
        .one()
    )
    membresia.role = OrganizationRole.MEMBER.value


@pytest.mark.parametrize(
    "perdida_de_derecho",
    [
        pytest.param(_borrar_unidad, id="deleted_at"),
        pytest.param(_reasignar_unidad, id="reasignada"),
        pytest.param(_degradar_a_member, id="degradado-a-member"),
    ],
)
def test_t5_share_revocado_al_perder_derecho_no_reaparece_en_shareable_units(
    db_session, authenticated_client, escena_shareable, perdida_de_derecho
):
    """Al perder el derecho, `before_flush` marca el share `revoked`. Un share
    revocado suele devolver la unidad a `shareable-units`, pero aquí la unidad
    ya no cumple `can_share_unit` y no debe reaparecer."""
    team = escena_shareable["team"]
    member = escena_shareable["member"]
    objetivo = escena_shareable["objetivo"]

    share = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=member.id,
        source_type="vehicle",
        unit_id=objetivo.id,
        status="active",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add(share)
    db_session.commit()
    assert str(objetivo.id) not in _shareable_ids(authenticated_client, team.id)

    perdida_de_derecho(db_session, escena_shareable)
    db_session.commit()
    db_session.refresh(share)
    assert share.status == "revoked"

    assert str(objetivo.id) not in _shareable_ids(authenticated_client, team.id)
