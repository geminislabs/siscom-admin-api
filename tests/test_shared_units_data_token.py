"""Unidades compartidas en el data token, de la emisión a Valkey — NEXUS-S3-04.

`test_shared_units_scope.py` prueba `accessible_refs`; aquí se prueba lo que de
verdad lee siscom-api: los hashes `dt:scope:<ref>:{dev,unit}` que deja
`issue_for_subject`. El golden file `tests/fixtures/dt_scope_shared.json` fija
byte a byte el formato de `DATA_TOKEN_SHARED_UNITS.md` (contrato v1.4).

Para regenerarlo tras un cambio **intencionado** del contrato:

    UPDATE_GOLDEN=1 pytest tests/test_shared_units_data_token.py
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.models.device import Device
from app.models.organization import Organization
from app.models.organization_user import OrganizationRole, OrganizationUser
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.services.access_control import ScopeSubject
from app.services.data_token_issuance import issue_for_subject
from app.services.scope_store import ScopeStore, scope_keys
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from tests.test_data_token_issuance import INDEX_SECRET
from tests.test_scope_store import FakeValkey

GOLDEN = Path(__file__).parent / "fixtures" / "dt_scope_shared.json"
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def issuer(monkeypatch):
    private_key, _ = generate_ed25519_keypair_b64()
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64", private_key
    )
    return DataTokenIssuer()


@pytest.fixture
def fake_valkey():
    return FakeValkey()


@pytest.fixture
def store(monkeypatch, fake_valkey):
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    return ScopeStore(fake_valkey)


def _uuid(n: int) -> UUID:
    return UUID(f"00000000-0000-4000-8000-{n:012x}")


# Identificadores fijos: el golden file solo es reproducible si lo que viaja
# (referencias opacas, ids internos, IMEIs, instantes) no depende del azar.
PROPIA = {"id": _uuid(0xA1), "ref": _uuid(0xB1), "dref": _uuid(0xC1), "imei": "1" * 15}
AJENA = {"id": _uuid(0xA2), "ref": _uuid(0xB2), "dref": _uuid(0xC2), "imei": "2" * 15}
PROPIA_COMPARTIDA = {
    "id": _uuid(0xA3),
    "ref": _uuid(0xB3),
    "dref": _uuid(0xC3),
    "imei": "3" * 15,
}


def _unidad(db, org_id, datos):
    unit = Unit(id=datos["id"], unit_ref=datos["ref"], organization_id=org_id, name="U")
    device = Device(
        device_id=datos["imei"], device_ref=datos["dref"], status="asignado"
    )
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
    return unit


@pytest.fixture
def escena(db_session, test_account_data, test_organization_data, test_user_data):
    """
    Viewer (`test_user_data`, owner de su organización) con dos unidades
    propias; un sharer de otra organización de la misma cuenta le comparte por
    un team una unidad ajena (con vencimiento) y una de las del viewer.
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
    # Quien comparte es `owner` ACTIVE de la organización de la unidad: es lo
    # que exige `can_share_unit` y lo que vuelve a exigir `shared_unit_windows`
    # (NEXUS-S3-05b3).
    # Comparte una unidad de cada organización, así que es owner de las dos.
    for org_id in (org_ajena.id, test_organization_data.id):
        db.add(
            OrganizationUser(
                organization_id=org_id,
                user_id=sharer.id,
                role=OrganizationRole.OWNER.value,
            )
        )
    db.flush()

    _unidad(db, test_organization_data.id, PROPIA)
    _unidad(db, org_ajena.id, AJENA)
    _unidad(db, test_organization_data.id, PROPIA_COMPARTIDA)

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

    def _share(unit_id, expires_at=None):
        return TeamShare(
            id=uuid4(),
            team_id=team.id,
            member_id=m_sharer.id,
            source_type="vehicle",
            unit_id=unit_id,
            status="active",
            expires_at=expires_at,
            created_at=NOW - timedelta(days=10),
            updated_at=NOW - timedelta(days=10),
        )

    share_ajena = _share(AJENA["id"], expires_at=NOW + timedelta(days=5))
    share_propia = _share(PROPIA_COMPARTIDA["id"])
    db.add_all([share_ajena, share_propia])
    db.commit()

    return {
        "org_id": test_organization_data.id,
        "viewer": test_user_data,
        "team": team,
        "m_viewer": m_viewer,
        "share_ajena": share_ajena,
    }


def _emitir(db, escena, scope_store, token_issuer, now=NOW):
    subject = ScopeSubject(
        organization_id=escena["org_id"], viewer_id=escena["viewer"].id
    )
    issued = issue_for_subject(
        db,
        subject=subject,
        subject_id=escena["viewer"].id,
        issuer=token_issuer,
        store=scope_store,
        now=now,
    )
    return issued


def _hashes(valkey):
    """Los dos hashes del único alcance escrito, tal cual los guarda Valkey."""
    (dev_key,) = [k for k in valkey.hashes if k.endswith(":dev")]
    scope_ref = UUID(dev_key.split(":")[2])
    dev_key, unit_key = scope_keys(scope_ref)
    return {
        "dev": dict(valkey.hashes.get(dev_key, {})),
        "unit": dict(valkey.hashes.get(unit_key, {})),
    }


def _decodificado(hashes):
    return {
        kind: {ref: json.loads(raw) for ref, raw in campos.items()}
        for kind, campos in hashes.items()
    }


def test_golden_dt_scope_shared(db_session, escena, store, issuer, fake_valkey):
    """DoD 3: el alcance materializado coincide byte a byte con el golden."""
    _emitir(db_session, escena, store, issuer)
    producido = (
        json.dumps(_hashes(fake_valkey), indent=2, sort_keys=True) + "\n"
    ).encode()

    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_bytes(producido)

    assert producido == GOLDEN.read_bytes()


def test_golden_respeta_el_contrato(escena):
    """
    El golden no es solo "lo que salió": se comprueba contra el contrato, para
    que regenerarlo a ciegas no pueda colar un formato incorrecto.
    """
    golden = _decodificado(json.loads(GOLDEN.read_text()))
    abierta = [{"from": None, "to": None}]
    desde_share = (NOW - timedelta(days=10)).isoformat()
    vence = (NOW + timedelta(days=5)).isoformat()
    asignado = (NOW - timedelta(days=365)).isoformat()

    # Compartida vigente: `access: shared` y la vigencia del permiso.
    assert golden["unit"][str(AJENA["ref"])] == {
        "id": str(AJENA["id"]),
        "windows": [{"from": desde_share, "to": vence}],
        "access": "shared",
    }
    assert golden["dev"][str(AJENA["dref"])] == {
        "id": AJENA["imei"],
        "windows": [{"from": desde_share, "to": vence}],
        "access": "shared",
    }

    # Propia, y propia que además le comparten: `full` (campo ausente) y su
    # ventana de siempre; lo compartido no la degrada ni la recorta.
    for datos in (PROPIA, PROPIA_COMPARTIDA):
        assert golden["unit"][str(datos["ref"])] == {
            "id": str(datos["id"]),
            "windows": abierta,
        }
        assert golden["dev"][str(datos["dref"])] == {
            "id": datos["imei"],
            "windows": [{"from": asignado, "to": None}],
        }

    assert len(golden["unit"]) == 3
    assert len(golden["dev"]) == 3


def test_share_vencido_al_emitir_no_entra_en_valkey(
    db_session, escena, store, issuer, fake_valkey
):
    """La vigencia se evalúa en el instante de emisión del token."""
    _emitir(db_session, escena, store, issuer, now=NOW + timedelta(days=5))
    hashes = _decodificado(_hashes(fake_valkey))

    assert str(AJENA["ref"]) not in hashes["unit"]
    assert str(AJENA["dref"]) not in hashes["dev"]
    # Lo propio, y lo propio compartido, siguen como `full`.
    for datos in (PROPIA, PROPIA_COMPARTIDA):
        assert "access" not in hashes["unit"][str(datos["ref"])]
        assert "access" not in hashes["dev"][str(datos["dref"])]


def test_share_vigente_un_instante_antes_de_vencer(
    db_session, escena, store, issuer, fake_valkey
):
    _emitir(
        db_session,
        escena,
        store,
        issuer,
        now=NOW + timedelta(days=5) - timedelta(seconds=1),
    )
    hashes = _decodificado(_hashes(fake_valkey))
    assert hashes["unit"][str(AJENA["ref"])]["access"] == "shared"


@pytest.mark.parametrize(
    "cambio",
    [
        lambda e: setattr(e["share_ajena"], "status", "paused"),
        lambda e: setattr(e["share_ajena"], "status", "revoked"),
        lambda e: setattr(e["m_viewer"], "expires_at", NOW),
        lambda e: setattr(e["team"], "status", "SUSPENDED"),
    ],
    ids=["pausado", "revocado", "membresia-viewer-vencida", "team-suspendido"],
)
def test_share_no_vigente_no_llega_a_valkey(
    db_session, escena, store, issuer, fake_valkey, cambio
):
    cambio(escena)
    db_session.commit()

    _emitir(db_session, escena, store, issuer)
    hashes = _decodificado(_hashes(fake_valkey))
    assert str(AJENA["ref"]) not in hashes["unit"]
    assert str(AJENA["dref"]) not in hashes["dev"]
    assert all("access" not in g for g in hashes["unit"].values())
    assert all("access" not in g for g in hashes["dev"].values())
