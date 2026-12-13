"""Quién recibe un share de team, para revocar o reescribir — NEXUS-S3-05a T2.

`viewers_del_share` y `ventanas_compartidas_de` se leen en el `after_commit`
con una conexión aparte. Aquí se usa la conexión de la sesión de test, que ve
lo escrito dentro de la transacción externa.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.models.account import Account
from app.models.device import Device
from app.models.organization import Organization
from app.models.organization_user import OrganizationRole, OrganizationUser
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.services.access_control import ACCESS_SHARED
from app.services.session_revocation import (
    ventanas_compartidas_de,
    viewers_del_share,
)

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def _user(db, org_id, nombre):
    user = User(
        id=uuid4(),
        default_organization_id=org_id,
        cognito_sub=f"{nombre}-{uuid4()}",
        email=f"{nombre}-{uuid4().hex[:8]}@test.com",
        full_name=nombre,
    )
    db.add(user)
    db.flush()
    return user


def _member(db, team_id, user_id, *, role="MEMBER", expires_at=None):
    m = TeamMember(
        id=uuid4(),
        team_id=team_id,
        user_id=user_id,
        role=role,
        joined_at=NOW - timedelta(days=30),
        expires_at=expires_at,
    )
    db.add(m)
    db.flush()
    return m


@pytest.fixture
def escena(db_session, test_account_data, test_organization_data, test_user_data):
    """
    Team de la cuenta de test con: quien comparte, un viewer vigente (el
    usuario de test), un viewer vencido. Otro team de **otra cuenta** con
    otro miembro: nunca debe aparecer.
    """
    db = db_session
    org = test_organization_data
    sharer = _user(db, org.id, "sharer")
    # Quien comparte es `owner` ACTIVE de la organización de la unidad: es lo
    # que exige `can_share_unit` y lo que vuelve a exigir `shared_unit_windows`
    # (NEXUS-S3-05b3).
    membresia_sharer = OrganizationUser(
        organization_id=org.id,
        user_id=sharer.id,
        role=OrganizationRole.OWNER.value,
    )
    db.add(membresia_sharer)
    vencido = _user(db, org.id, "vencido")

    unidad = Unit(id=uuid4(), organization_id=org.id, name="Compartida")
    device = Device(device_id="7" * 15, status="asignado")
    db.add_all([unidad, device])
    db.flush()
    db.add(
        UnitDevice(
            unit_id=unidad.id,
            device_id=device.device_id,
            assigned_at=NOW - timedelta(days=365),
        )
    )

    team = Team(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Familia",
        type="family",
        status="ACTIVE",
    )
    db.add(team)
    db.flush()
    m_sharer = _member(db, team.id, sharer.id, role="OWNER")
    _member(db, team.id, test_user_data.id)
    _member(db, team.id, vencido.id, expires_at=NOW - timedelta(days=1))
    share = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=m_sharer.id,
        source_type="vehicle",
        unit_id=unidad.id,
        status="active",
        expires_at=NOW + timedelta(days=5),
        created_at=NOW - timedelta(days=10),
        updated_at=NOW - timedelta(days=10),
    )
    db.add(share)

    # Otra marca: su team y su miembro no pueden colarse.
    cuenta_ajena = Account(id=uuid4(), name="Ajena", status="ACTIVE")
    db.add(cuenta_ajena)
    db.flush()
    org_ajena = Organization(
        id=uuid4(), account_id=cuenta_ajena.id, name="Ajena", status="ACTIVE"
    )
    db.add(org_ajena)
    db.flush()
    ajeno = _user(db, org_ajena.id, "ajeno")
    team_ajeno = Team(
        id=uuid4(),
        account_id=cuenta_ajena.id,
        name="Otra marca",
        type="family",
        status="ACTIVE",
    )
    db.add(team_ajeno)
    db.flush()
    m_ajeno = _member(db, team_ajeno.id, ajeno.id, role="OWNER")
    db.commit()
    db.refresh(unidad)

    return {
        "team": team,
        "m_sharer": m_sharer,
        "sharer": sharer,
        "viewer": test_user_data,
        "vencido": vencido,
        "ajeno": ajeno,
        "m_ajeno": m_ajeno,
        "team_ajeno": team_ajeno,
        "unidad": unidad,
        "share": share,
        "membresia_sharer": membresia_sharer,
    }


def test_revocar_da_todos_los_miembros_menos_quien_comparte(db_session, escena):
    viewers = viewers_del_share(
        db_session.connection(), escena["team"].id, escena["m_sharer"].id, now=NOW
    )

    # El vencido entra: puede conservar un token emitido antes de vencer.
    assert viewers == {escena["viewer"].id, escena["vencido"].id}


def test_reescribir_solo_da_membresias_vigentes(db_session, escena):
    viewers = viewers_del_share(
        db_session.connection(),
        escena["team"].id,
        escena["m_sharer"].id,
        solo_vigentes=True,
        now=NOW,
    )

    assert viewers == {escena["viewer"].id}


def test_sin_member_id_son_todos_los_miembros_del_team(db_session, escena):
    viewers = viewers_del_share(db_session.connection(), escena["team"].id, now=NOW)

    assert viewers == {
        escena["sharer"].id,
        escena["viewer"].id,
        escena["vencido"].id,
    }


def test_nunca_sale_de_la_cuenta_del_team(db_session, escena):
    """inv-92f86dc3: un member_id de otro team (de otra marca) no hace mirar
    ese team; solo cuenta el `team_id` pedido."""
    conn = db_session.connection()

    viewers = viewers_del_share(conn, escena["team"].id, escena["m_ajeno"].id, now=NOW)

    assert escena["ajeno"].id not in viewers
    # Al no ser de este team, no excluye a nadie de él.
    assert escena["sharer"].id in viewers


def test_ventanas_compartidas_de_los_viewers_vigentes(db_session, escena):
    ventanas = ventanas_compartidas_de(
        db_session.connection(),
        {(escena["team"].id, escena["m_sharer"].id)},
        now=NOW,
    )

    assert set(ventanas) == {escena["viewer"].id}
    unidad = ventanas[escena["viewer"].id].units[escena["unidad"].unit_ref]
    assert unidad.access == ACCESS_SHARED
    # La ventana termina en la vigencia efectiva del share.
    assert unidad.windows[-1].end == NOW + timedelta(days=5)


def test_ventanas_de_otra_marca_no_entran(db_session, escena):
    """Un team de otra cuenta solo trae lo de esa cuenta: nada de la nuestra."""
    ventanas = ventanas_compartidas_de(
        db_session.connection(),
        {(escena["team_ajeno"].id, None)},
        now=NOW,
    )

    for refs in ventanas.values():
        assert escena["unidad"].unit_ref not in refs.units


def test_sin_shares_no_hay_ventanas(db_session):
    assert ventanas_compartidas_de(db_session.connection(), set(), now=NOW) == {}
