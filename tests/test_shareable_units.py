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
from app.models.team import Team
from app.models.unit import Unit
from app.models.user import User
from app.models.user_unit import UserUnit
from app.services.team_share_service import can_share_unit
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
