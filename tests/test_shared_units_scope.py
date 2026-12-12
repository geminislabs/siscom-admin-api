"""Unidades compartidas por teams en el alcance del data token — NEXUS-S3-04.

`accessible_refs` añade lo que otros miembros comparten con el viewer, con
`access: shared` y la vigencia del permiso como ventana; lo propio conserva
siempre `access: full`.
"""

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.models.account import Account
from app.models.device import Device
from app.models.organization import Organization
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.services.access_control import (
    ACCESS_FULL,
    ACCESS_SHARED,
    Grant,
    ScopeSubject,
    TimeWindow,
    accessible_refs,
)

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def _unit_with_device(db, org_id, imei):
    unit = Unit(id=uuid4(), organization_id=org_id, name=f"Unidad {imei[:3]}")
    device = Device(device_id=imei, status="asignado")
    db.add_all([unit, device])
    db.flush()
    db.add(
        UnitDevice(
            unit_id=unit.id,
            device_id=device.device_id,
            assigned_at=NOW - timedelta(days=365),
        )
    )
    db.flush()
    return unit, device


@pytest.fixture
def escena(db_session, test_account_data, test_organization_data, test_user_data):
    """
    El viewer (`test_user_data`, owner de su organización) y un sharer de otra
    organización de la misma cuenta, ambos en un team. El sharer comparte su
    unidad con el team.
    """
    db = db_session
    org_ajena = Organization(
        id=uuid4(), account_id=test_account_data.id, name="Ajena", status="ACTIVE"
    )
    db.add(org_ajena)
    db.flush()
    sharer = User(
        id=uuid4(),
        default_organization_id=org_ajena.id,
        cognito_sub=f"sharer-{uuid4()}",
        email=f"sharer-{uuid4().hex[:8]}@test.com",
        full_name="Sharer",
    )
    db.add(sharer)
    db.flush()

    propia, dev_propio = _unit_with_device(db, test_organization_data.id, "1" * 15)
    ajena, dev_ajeno = _unit_with_device(db, org_ajena.id, "2" * 15)

    team = Team(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Familia",
        type="family",
        status="ACTIVE",
    )
    db.add(team)
    db.flush()
    m_viewer = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=test_user_data.id,
        role="MEMBER",
        joined_at=NOW - timedelta(days=30),
    )
    m_sharer = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=sharer.id,
        role="OWNER",
        joined_at=NOW - timedelta(days=60),
    )
    db.add_all([m_viewer, m_sharer])
    db.flush()
    share = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=m_sharer.id,
        source_type="vehicle",
        unit_id=ajena.id,
        status="active",
        created_at=NOW - timedelta(days=10),
        updated_at=NOW - timedelta(days=10),
    )
    db.add(share)
    db.commit()
    for obj in (propia, ajena, dev_propio, dev_ajeno):
        db.refresh(obj)

    return {
        "org_id": test_organization_data.id,
        "viewer": test_user_data,
        "sharer": sharer,
        "team": team,
        "m_viewer": m_viewer,
        "m_sharer": m_sharer,
        "share": share,
        "propia": propia,
        "ajena": ajena,
        "dev_propio": dev_propio,
        "dev_ajeno": dev_ajeno,
    }


def _refs(db, escena, **subject_kw):
    kw = {"organization_id": escena["org_id"], "viewer_id": escena["viewer"].id}
    kw.update(subject_kw)
    return accessible_refs(db, ScopeSubject(**kw), now=NOW)


def test_unidad_compartida_vigente_entra_con_access_shared(db_session, escena):
    refs = _refs(db_session, escena)

    unidad = refs.units[escena["ajena"].unit_ref]
    assert unidad.access == ACCESS_SHARED
    assert unidad.internal_id == str(escena["ajena"].id)
    # Desde la creación del share (posterior a la entrada del viewer al
    # team) y abierta: ningún reloj caduca.
    assert unidad.windows == (TimeWindow(start=NOW - timedelta(days=10)),)

    equipo = refs.devices[escena["dev_ajeno"].device_ref]
    assert equipo.access == ACCESS_SHARED
    assert equipo.internal_id == escena["dev_ajeno"].device_id
    assert equipo.windows == (TimeWindow(start=NOW - timedelta(days=10)),)

    # Lo propio sigue entrando como siempre.
    assert refs.units[escena["propia"].unit_ref].access == ACCESS_FULL
    assert refs.devices[escena["dev_propio"].device_ref].access == ACCESS_FULL


def test_ventana_empieza_al_unirse_el_viewer_si_llego_despues(db_session, escena):
    escena["m_viewer"].joined_at = NOW - timedelta(days=3)
    db_session.commit()

    unidad = _refs(db_session, escena).units[escena["ajena"].unit_ref]
    assert unidad.windows == (TimeWindow(start=NOW - timedelta(days=3)),)


def test_ventana_termina_en_la_vigencia_efectiva(db_session, escena):
    escena["share"].expires_at = NOW + timedelta(days=5)
    escena["m_sharer"].expires_at = NOW + timedelta(days=2)
    escena["m_viewer"].expires_at = NOW + timedelta(days=4)
    db_session.commit()

    unidad = _refs(db_session, escena).units[escena["ajena"].unit_ref]
    assert unidad.windows == (
        TimeWindow(start=NOW - timedelta(days=10), end=NOW + timedelta(days=2)),
    )


@pytest.mark.parametrize(
    "cambio",
    [
        lambda e: setattr(e["share"], "status", "paused"),
        lambda e: setattr(e["share"], "status", "revoked"),
        lambda e: setattr(e["share"], "expires_at", NOW - timedelta(seconds=1)),
        lambda e: setattr(e["m_sharer"], "expires_at", NOW),
        lambda e: setattr(e["m_viewer"], "expires_at", NOW - timedelta(days=1)),
        lambda e: setattr(e["team"], "expires_at", NOW - timedelta(days=1)),
        lambda e: setattr(e["team"], "status", "SUSPENDED"),
        lambda e: setattr(e["ajena"], "deleted_at", NOW),
    ],
    ids=[
        "pausado",
        "revocado",
        "share-vencido",
        "membresia-sharer-vencida",
        "membresia-viewer-vencida",
        "team-vencido",
        "team-suspendido",
        "unidad-borrada",
    ],
)
def test_share_no_vigente_no_entra(db_session, escena, cambio):
    cambio(escena)
    db_session.commit()

    refs = _refs(db_session, escena)
    assert escena["ajena"].unit_ref not in refs.units
    assert escena["dev_ajeno"].device_ref not in refs.devices


def test_sin_viewer_no_hay_compartidos(db_session, escena):
    """Una sesión de soporte construye el sujeto sin viewer: no hereda teams."""
    refs = accessible_refs(
        db_session, ScopeSubject(organization_id=escena["org_id"]), now=NOW
    )
    assert escena["ajena"].unit_ref not in refs.units
    assert escena["dev_ajeno"].device_ref not in refs.devices


def test_viewer_fuera_del_team_no_ve_lo_compartido(db_session, escena):
    db_session.delete(escena["m_viewer"])
    db_session.commit()

    refs = _refs(db_session, escena)
    assert escena["ajena"].unit_ref not in refs.units


def test_lo_que_comparte_el_propio_viewer_no_cuenta(db_session, escena):
    """El sharer, mirando, no se ve su propia unidad como `shared`."""
    refs = accessible_refs(
        db_session,
        ScopeSubject(organization_id=uuid4(), viewer_id=escena["sharer"].id),
        now=NOW,
    )
    assert refs.units == {}
    assert refs.devices == {}


def test_unidad_propia_compartida_conserva_full(db_session, escena):
    """DoD 2: si ya es del viewer, nunca se degrada a `shared`."""
    escena["share"].unit_id = escena["propia"].id
    db_session.commit()

    refs = _refs(db_session, escena)
    unidad = refs.units[escena["propia"].unit_ref]
    assert unidad.access == ACCESS_FULL
    assert unidad.windows == (TimeWindow(),)
    equipo = refs.devices[escena["dev_propio"].device_ref]
    assert equipo.access == ACCESS_FULL
    assert equipo.windows == (TimeWindow(start=NOW - timedelta(days=365)),)


def test_sujeto_de_usuario_con_concesion_conserva_full(
    db_session, escena, test_user_data
):
    from app.models.user_unit import UserUnit

    escena["share"].unit_id = escena["propia"].id
    db_session.add(UserUnit(user_id=test_user_data.id, unit_id=escena["propia"].id))
    db_session.commit()

    refs = _refs(db_session, escena, user_id=test_user_data.id)
    assert refs.units[escena["propia"].unit_ref].access == ACCESS_FULL


def test_wire_omite_access_full_y_escribe_shared():
    ventana = (TimeWindow(start=NOW),)
    propio = Grant(internal_id="x", windows=ventana)
    compartido = Grant(internal_id="x", windows=ventana, access=ACCESS_SHARED)

    assert "access" not in propio.to_wire()
    assert compartido.to_wire()["access"] == "shared"
    assert json.dumps(compartido.to_wire(), separators=(",", ":")) == (
        '{"id":"x","windows":[{"from":"2026-11-16T12:00:00+00:00","to":null}],'
        '"access":"shared"}'
    )


def test_subject_for_user_lleva_viewer(escena):
    from unittest.mock import MagicMock

    from app.services.access_control import subject_for_user

    user = MagicMock(id=uuid4(), organization_id=uuid4())
    user.is_active_organization_owner = True
    assert subject_for_user(user).viewer_id == user.id
    user.is_active_organization_owner = False
    assert subject_for_user(user).viewer_id == user.id


def test_compartido_no_ensancha_la_ventana_de_una_concesion_propia(
    db_session, escena, test_user_data
):
    """
    DoD 2: con concesión propia reciente y un share más antiguo de la misma
    unidad, la unidad sigue `full` con la ventana de la concesión; el share no
    le adelanta el inicio.
    """
    from app.models.user_unit import UserUnit

    escena["share"].unit_id = escena["propia"].id
    concedida = NOW - timedelta(days=2)
    db_session.add(
        UserUnit(
            user_id=test_user_data.id,
            unit_id=escena["propia"].id,
            granted_at=concedida,
        )
    )
    db_session.commit()

    refs = _refs(db_session, escena, user_id=test_user_data.id)
    unidad = refs.units[escena["propia"].unit_ref]
    assert unidad.access == ACCESS_FULL
    assert unidad.windows == (TimeWindow(start=concedida),)
    equipo = refs.devices[escena["dev_propio"].device_ref]
    assert equipo.access == ACCESS_FULL
    assert equipo.windows == (TimeWindow(start=concedida),)


def test_equipo_que_paso_de_unidad_propia_a_compartida_conserva_full(
    db_session, escena
):
    """
    Un dispositivo que estuvo en una unidad propia y hoy está en una unidad
    compartida tiene una sola concesión por referencia: gana la propia, sin
    degradarse a `shared` ni sumar la ventana compartida. Degradarla quitaría
    eventos del histórico propio; sumarla daría eventos de la unidad ajena.
    """
    salida = NOW - timedelta(days=100)
    propia_ud = (
        db_session.query(UnitDevice)
        .filter_by(
            unit_id=escena["propia"].id, device_id=escena["dev_propio"].device_id
        )
        .one()
    )
    propia_ud.unassigned_at = salida
    db_session.add(
        UnitDevice(
            unit_id=escena["ajena"].id,
            device_id=escena["dev_propio"].device_id,
            assigned_at=salida,
        )
    )
    db_session.commit()

    refs = _refs(db_session, escena)
    equipo = refs.devices[escena["dev_propio"].device_ref]
    assert equipo.access == ACCESS_FULL
    assert equipo.windows == (TimeWindow(start=NOW - timedelta(days=365), end=salida),)
    # La unidad ajena sigue entrando como compartida.
    assert refs.units[escena["ajena"].unit_ref].access == ACCESS_SHARED


def test_ninguna_referencia_propia_cambia_al_anadir_compartidos(db_session, escena):
    """El alcance propio es idéntico con y sin viewer: lo compartido solo suma."""
    escena["share"].unit_id = escena["propia"].id
    db_session.commit()

    sin_viewer = _refs(db_session, escena, viewer_id=None)
    con_viewer = _refs(db_session, escena)
    for ref, grant in sin_viewer.units.items():
        assert con_viewer.units[ref] == grant
    for ref, grant in sin_viewer.devices.items():
        assert con_viewer.devices[ref] == grant


# --- Aislamiento de marca (inv-92f86dc3) ---


def _otra_marca(db):
    cuenta = Account(id=uuid4(), name="Otra Marca", status="ACTIVE")
    db.add(cuenta)
    db.flush()
    org = Organization(
        id=uuid4(), account_id=cuenta.id, name="Org de otra marca", status="ACTIVE"
    )
    db.add(org)
    db.flush()
    return org


def test_unidad_de_otra_marca_no_entra_por_un_share(db_session, escena):
    """
    Un share (dato legado o mal formado) que apunta a una unidad de otra marca
    no la mete en el alcance del viewer, aunque el team, la membresía y el
    share estén vigentes.
    """
    org = _otra_marca(db_session)
    externa, dev_externo = _unit_with_device(db_session, org.id, "3" * 15)
    escena["share"].unit_id = externa.id
    db_session.commit()

    refs = _refs(db_session, escena)
    assert externa.unit_ref not in refs.units
    assert dev_externo.device_ref not in refs.devices
    assert all(g.access == ACCESS_FULL for g in refs.units.values())


def test_viewer_de_otra_marca_no_recibe_lo_del_team(db_session, escena):
    """
    Un miembro legado de otra marca, mirando desde su organización, no recibe
    las unidades que se comparten en un team de la marca A.
    """
    org = _otra_marca(db_session)
    extranjero = User(
        id=uuid4(),
        default_organization_id=org.id,
        cognito_sub=f"extranjero-{uuid4()}",
        email=f"extranjero-{uuid4().hex[:8]}@otra-marca.com",
        full_name="Extranjero",
    )
    db_session.add(extranjero)
    db_session.flush()
    db_session.add(
        TeamMember(
            id=uuid4(),
            team_id=escena["team"].id,
            user_id=extranjero.id,
            role="MEMBER",
            joined_at=NOW - timedelta(days=30),
        )
    )
    db_session.commit()

    refs = accessible_refs(
        db_session,
        ScopeSubject(organization_id=org.id, viewer_id=extranjero.id),
        now=NOW,
    )
    assert escena["ajena"].unit_ref not in refs.units
    assert escena["dev_ajeno"].device_ref not in refs.devices


def test_viewer_de_la_marca_actuando_en_otra_marca_no_ve_lo_compartido(
    db_session, escena
):
    """La marca la fija la organización de la sesión, no la persona."""
    org = _otra_marca(db_session)
    db_session.commit()

    refs = _refs(db_session, escena, organization_id=org.id)
    assert escena["ajena"].unit_ref not in refs.units
    assert escena["dev_ajeno"].device_ref not in refs.devices


def test_shared_unit_windows_sin_cuenta_no_devuelve_nada(db_session, escena):
    from app.services.access_control import shared_unit_windows

    assert shared_unit_windows(db_session, escena["viewer"].id, None, NOW) == {}
    assert escena["ajena"].id in shared_unit_windows(
        db_session, escena["viewer"].id, escena["team"].account_id, NOW
    )
