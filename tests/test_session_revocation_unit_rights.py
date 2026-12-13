"""Revocación de sesiones de Teams cuando A pierde el derecho sobre el vehículo —
NEXUS-S3-05b3 T6 y T8.

Escenario de extremo a extremo contra PostgreSQL real (`PGTZ=UTC`) y Valkey
falso (`ScopeStore(FakeValkey)`): A comparte un vehículo en un team y B lo ve
en su data token. Si A pierde el derecho sobre la unidad:

1. soft-delete de la unidad (`units.deleted_at`);
2. `units.organization_id` pasa a otra organización de la misma cuenta donde A
   no es owner;
3. el `role` de A en `organization_users` pasa de `owner` a `member`;
4. la membresía de A en `organization_users` pasa a `INACTIVE` o se borra.

En cada caso (T6):
- tras `flush()` y antes del `commit()`, `session.info` y `revocation_outbox`
  tienen la revocación pendiente (`reason='unit_right_lost'`, `scope_ref=None`)
  para B y Valkey no recibió escrituras (inv-3f617d0b);
- tras `commit()`, Valkey borra los hashes del alcance de B, deja `:revoked`
  con motivo `'unit_right_lost'` y TTL `revoked_marker_ttl()`, la fila de
  `team_shares` sigue existiendo con `status='revoked'` (inv-aa3bb2c7),
  `PATCH` para reanudarla falla con 409 (`revoked` es terminal) y al reemitir
  el token de B ya no trae la unidad.

Casos negativos (T6):
- `rollback()` descarta el outbox, deja el share `active`, no toca Valkey y B
  conserva la unidad;
- reasignar la unidad a otra organización donde A también es owner o tocar
  columnas irrelevantes no revoca;
- si A recupera después el rol de owner, el share no revive y B sigue sin ver
  la unidad.

Valkey caído en `after_commit` (T8):
- con el store lanzando una excepción en el `after_commit`, el commit confirma
  el share como `revoked` y la fila `unit_right_lost` queda pendiente en
  `revocation_outbox` (con reintentos, log y métrica, sin fugar credenciales);
- mientras Valkey sigue caído, `POST /auth/data-token` falla cerrado (503) y el
  login omite el data token para B, sin bloquear a otros usuarios sin
  pendientes;
- al recuperarse Valkey, el siguiente `POST /auth/data-token` (o login) de B
  vacía la fila pendiente antes de emitir, marca `:revoked = 'unit_right_lost'`
  en el alcance previo y emite un token nuevo sin la unidad de A.
"""

import json
import logging
from datetime import timedelta
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pyseto
import pytest
from fastapi import status
from pyseto import Key
from sqlalchemy import select

from app.api.deps import (
    get_current_user_full,
    get_data_token_issuer,
    get_scope_store,
    get_team_rules_kafka_producer,
)
from app.api.v1.endpoints.auth import _try_issue_data_token
from app.main import app as fastapi_app
from app.models.device import Device
from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.services import session_revocation
from app.services.access_control import ACCESS_SHARED, ScopeSubject
from app.services.data_token_issuance import issue_for_subject
from app.services.scope_store import (
    ScopeStore,
    ScopeStoreUnavailable,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.services.session_revocation import (
    _ORGANIZACIONES,
    _OUTBOX_IDS,
    _OUTBOX_POR_SHARE,
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
    _UNIDADES,
    _USUARIOS,
)
from app.services.team_share_service import SHARE_REVOKED
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from app.utils.datetime import utcnow
from tests.test_scope_store import INDEX_SECRET, FakeValkey

MOTIVO = "unit_right_lost"


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def keypair():
    return generate_ed25519_keypair_b64()


@pytest.fixture
def issuer(monkeypatch, keypair):
    private_key, _ = keypair
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64", private_key
    )
    return DataTokenIssuer()


@pytest.fixture
def sin_esperas(monkeypatch):
    """Los reintentos del `after_commit` no duermen de verdad; se anotan."""
    esperas = []
    monkeypatch.setattr(session_revocation, "_dormir", esperas.append)
    return esperas


class _StoreSinRevocar(ScopeStore):
    """Valkey que acepta emitir pero falla al escribir revocaciones: el mensaje
    lleva credenciales a propósito para verificar que no llegan a `last_error`
    ni al log de `session_revocation`."""

    def revoke_all_for_subject(self, *_a, **_k):
        raise ScopeStoreUnavailable("valkey://usuario:secreto@10.0.0.5:6379 caído")

    def revoke_scope(self, *_a, **_k):
        raise ScopeStoreUnavailable("valkey://usuario:secreto@10.0.0.5:6379 caído")


def _pedir_data_token(client, user, emisor, scope_store):
    fastapi_app.dependency_overrides[get_data_token_issuer] = lambda: emisor
    fastapi_app.dependency_overrides[get_scope_store] = lambda: scope_store
    fastapi_app.dependency_overrides[get_current_user_full] = lambda: user
    return client.post("/api/v1/auth/data-token")


def _scope_ref_de_token(public_pem: str, token: str) -> UUID:
    verifier = Key.new(version=4, purpose="public", key=public_pem.encode("ascii"))
    payload = json.loads(pyseto.decode(keys=verifier, token=token).payload)
    return UUID(payload["scope_ref"])


@pytest.fixture
def fake_valkey():
    return FakeValkey()


@pytest.fixture
def store(monkeypatch, fake_valkey):
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )
    scope_store = ScopeStore(fake_valkey)
    anterior = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: scope_store)
    yield scope_store
    session_revocation.usar_store(anterior)


@pytest.fixture
def mock_kafka_producer(authenticated_client):
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True
    fastapi_app.dependency_overrides[get_team_rules_kafka_producer] = (
        lambda: mock_producer
    )
    yield mock_producer
    fastapi_app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


def _limpiar_info(db) -> None:
    for clave in (
        _USUARIOS,
        _UNIDADES,
        _ORGANIZACIONES,
        _SHARES_REVOCAR,
        _SHARES_REESCRIBIR,
        _OUTBOX_IDS,
        _OUTBOX_POR_SHARE,
    ):
        db.info.pop(clave, None)


def _filas_outbox(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _filas_outbox_core(db):
    """Lectura directa de la tabla sin pasar por el identity map del ORM."""
    t = RevocationOutbox.__table__
    return db.execute(
        select(
            t.c.id,
            t.c.viewer_user_id,
            t.c.reason,
            t.c.scope_ref,
            t.c.attempts,
            t.c.last_error,
        )
    ).all()


@pytest.fixture
def escena(db_session, test_account_data, test_organization_data, test_user_data):
    """Escenario A comparte, B ve (misma cuenta comercial, organizaciones
    distintas para que B solo vea la unidad de A a través del share)."""
    db = db_session
    ahora = utcnow()
    org_a = test_organization_data
    usuario_a = test_user_data

    membresia_a = (
        db.query(OrganizationUser)
        .filter(
            OrganizationUser.organization_id == org_a.id,
            OrganizationUser.user_id == usuario_a.id,
        )
        .one()
    )

    org_b = Organization(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Org Viewer B",
        status="ACTIVE",
    )
    org_otra = Organization(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Org Sin Owner A",
        status="ACTIVE",
    )
    db.add_all([org_b, org_otra])
    db.flush()

    usuario_b = User(
        id=uuid4(),
        default_organization_id=org_b.id,
        cognito_sub=f"viewer-b-{uuid4()}",
        email=f"viewer-b-{uuid4().hex[:8]}@test.com",
        full_name="Viewer B",
    )
    db.add(usuario_b)
    db.flush()
    db.add(
        OrganizationUser(
            organization_id=org_b.id,
            user_id=usuario_b.id,
            role=OrganizationRole.OWNER.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )

    # Unidad de A (la compartida) y su dispositivo activo.
    unidad = Unit(id=uuid4(), organization_id=org_a.id, name="Camión A")
    device = Device(device_id="8" * 15, status="asignado")
    # Unidad propia de B en org_b: permanece al reemitir tras perder el share.
    unidad_b = Unit(id=uuid4(), organization_id=org_b.id, name="Camión B")
    device_b = Device(device_id="9" * 15, status="asignado")
    db.add_all([unidad, device, unidad_b, device_b])
    db.flush()
    db.add_all(
        [
            UnitDevice(
                unit_id=unidad.id,
                device_id=device.device_id,
                assigned_at=ahora - timedelta(days=30),
            ),
            UnitDevice(
                unit_id=unidad_b.id,
                device_id=device_b.device_id,
                assigned_at=ahora - timedelta(days=30),
            ),
        ]
    )

    team = Team(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Equipo A-B",
        type="family",
        status="ACTIVE",
    )
    db.add(team)
    db.flush()
    m_a = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=usuario_a.id,
        role="OWNER",
        joined_at=ahora - timedelta(days=30),
    )
    m_b = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=usuario_b.id,
        role="MEMBER",
        joined_at=ahora - timedelta(days=30),
    )
    db.add_all([m_a, m_b])
    db.flush()

    share = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=m_a.id,
        source_type="vehicle",
        unit_id=unidad.id,
        status="active",
        expires_at=ahora + timedelta(days=5),
        created_at=ahora - timedelta(days=1),
        updated_at=ahora - timedelta(days=1),
    )
    db.add(share)
    db.commit()

    for obj in (unidad, device, unidad_b, device_b, membresia_a, share, m_a, m_b):
        db.refresh(obj)
    _limpiar_info(db)

    return {
        "a": usuario_a,
        "b": usuario_b,
        "org_a": org_a,
        "org_b": org_b,
        "org_otra": org_otra,
        "membresia_a": membresia_a,
        "unidad": unidad,
        "device": device,
        "unidad_b": unidad_b,
        "device_b": device_b,
        "team": team,
        "m_a": m_a,
        "m_b": m_b,
        "share": share,
    }


def _emitir_para_b(db, esc, scope_store, token_issuer):
    subject = ScopeSubject(organization_id=esc["org_b"].id, viewer_id=esc["b"].id)
    return issue_for_subject(
        db,
        subject=subject,
        subject_id=esc["b"].id,
        issuer=token_issuer,
        store=scope_store,
    )


def _assert_b_ve_la_unidad(valkey, scope_ref, esc) -> None:
    dev_key, unit_key = scope_keys(scope_ref)
    assert dev_key in valkey.hashes
    assert unit_key in valkey.hashes
    assert str(esc["unidad"].unit_ref) in valkey.hashes[unit_key]
    assert (
        json.loads(valkey.hashes[unit_key][str(esc["unidad"].unit_ref)])["access"]
        == ACCESS_SHARED
    )
    assert str(esc["device"].device_ref) in valkey.hashes[dev_key]
    assert str(esc["unidad_b"].unit_ref) in valkey.hashes[unit_key]


def _assert_b_no_ve_la_unidad(valkey, scope_ref, esc) -> None:
    dev_key, unit_key = scope_keys(scope_ref)
    assert str(esc["unidad"].unit_ref) not in valkey.hashes.get(unit_key, {})
    assert str(esc["device"].device_ref) not in valkey.hashes.get(dev_key, {})
    # B conserva su propia unidad.
    assert str(esc["unidad_b"].unit_ref) in valkey.hashes.get(unit_key, {})
    assert str(esc["device_b"].device_ref) in valkey.hashes.get(dev_key, {})


_PERDIDAS_DE_DERECHO = [
    pytest.param(
        lambda _db, e: setattr(e["unidad"], "deleted_at", utcnow()),
        id="soft-delete-unidad",
    ),
    pytest.param(
        lambda _db, e: setattr(e["unidad"], "organization_id", e["org_otra"].id),
        id="reasignar-org-sin-owner",
    ),
    pytest.param(
        lambda _db, e: setattr(e["membresia_a"], "role", OrganizationRole.MEMBER.value),
        id="rol-owner-a-member",
    ),
    pytest.param(
        lambda _db, e: setattr(
            e["membresia_a"], "status", MembershipStatus.INACTIVE.value
        ),
        id="membresia-inactiva",
    ),
    pytest.param(
        lambda db, e: db.delete(e["membresia_a"]),
        id="delete-membresia",
    ),
]


# ---------------------------------------------------------------------------
# Casos positivos: perder el derecho corta a B y deja el share en `revoked`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutar", _PERDIDAS_DE_DERECHO)
def test_perdida_de_derecho_revoca_share_encola_outbox_y_corta_a_b(
    authenticated_client,
    mock_kafka_producer,
    db_session,
    escena,
    store,
    issuer,
    fake_valkey,
    mutar,
):
    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)
    dev_key, unit_key = scope_keys(emitido_antes.scope_ref)
    escrituras_antes = len(fake_valkey.executed)

    # 1. Flush (antes del commit): session.info y outbox poblados; Valkey intacto.
    mutar(db_session, escena)
    db_session.flush()

    clave = (escena["team"].id, escena["m_a"].id, MOTIVO)
    assert clave in db_session.info.get(_SHARES_REVOCAR, set())

    filas = _filas_outbox(db_session)
    assert {f.viewer_user_id for f in filas} == {escena["b"].id}
    assert escena["a"].id not in {f.viewer_user_id for f in filas}
    assert all(f.reason == MOTIVO and f.scope_ref is None for f in filas)
    assert set(db_session.info.get(_OUTBOX_IDS, [])) == {f.id for f in filas}
    assert set(db_session.info.get(_OUTBOX_POR_SHARE, {}).get(clave, [])) == {
        f.id for f in filas
    }

    # Ninguna escritura en Valkey antes del commit (inv-3f617d0b).
    assert len(fake_valkey.executed) == escrituras_antes
    assert dev_key in fake_valkey.hashes
    assert unit_key in fake_valkey.hashes
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings

    # 2. Commit: Valkey revoca a B, el outbox se vacía y el share queda `revoked`.
    db_session.commit()

    assert dev_key not in fake_valkey.hashes
    assert unit_key not in fake_valkey.hashes
    assert fake_valkey.strings[revoked_key(emitido_antes.scope_ref)] == MOTIVO
    assert (
        fake_valkey.ttls[revoked_key(emitido_antes.scope_ref)] == revoked_marker_ttl()
    )
    assert _filas_outbox(db_session) == []
    assert _SHARES_REVOCAR not in db_session.info
    assert _OUTBOX_IDS not in db_session.info
    assert _OUTBOX_POR_SHARE not in db_session.info

    # La fila de `team_shares` sigue existiendo con `status='revoked'` (inv-aa3bb2c7).
    db_session.expire_all()
    share_db = db_session.get(TeamShare, escena["share"].id)
    assert share_db is not None
    assert share_db.status == "revoked"

    # `revoked` es terminal: intentar reanudarlo por PATCH falla con 409.
    res = authenticated_client.patch(
        f"/api/v1/teams/{escena['team'].id}/shares/{escena['share'].id}",
        json={"status": "active"},
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == SHARE_REVOKED

    # Al reemitir el token de B, ya no trae la unidad compartida.
    emitido_despues = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_no_ve_la_unidad(fake_valkey, emitido_despues.scope_ref, escena)


# ---------------------------------------------------------------------------
# Casos negativos
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutar", _PERDIDAS_DE_DERECHO)
def test_rollback_descarta_outbox_estado_y_no_toca_valkey(
    db_session, escena, store, issuer, fake_valkey, mutar
):
    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)
    dev_key, unit_key = scope_keys(emitido_antes.scope_ref)
    escrituras_antes = len(fake_valkey.executed)
    share_id = escena["share"].id

    mutar(db_session, escena)
    db_session.flush()
    assert len(_filas_outbox(db_session)) == 1
    assert len(fake_valkey.executed) == escrituras_antes

    db_session.rollback()

    assert _filas_outbox(db_session) == []
    assert _SHARES_REVOCAR not in db_session.info
    assert _OUTBOX_IDS not in db_session.info
    assert _OUTBOX_POR_SHARE not in db_session.info
    assert len(fake_valkey.executed) == escrituras_antes
    assert dev_key in fake_valkey.hashes
    assert unit_key in fake_valkey.hashes
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings
    assert db_session.get(TeamShare, share_id).status == "active"

    # Al reemitir tras el rollback, B sigue viendo la unidad.
    emitido_despues = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_despues.scope_ref, escena)


def test_reasignar_a_org_donde_a_tambien_es_owner_no_revoca(
    db_session, escena, store, issuer, fake_valkey
):
    db_session.add(
        OrganizationUser(
            organization_id=escena["org_otra"].id,
            user_id=escena["a"].id,
            role=OrganizationRole.OWNER.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )
    db_session.commit()
    db_session.refresh(escena["unidad"])
    db_session.refresh(escena["share"])
    _limpiar_info(db_session)

    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)
    dev_key, unit_key = scope_keys(emitido_antes.scope_ref)
    escrituras_antes = len(fake_valkey.executed)

    escena["unidad"].organization_id = escena["org_otra"].id
    db_session.flush()

    assert _filas_outbox(db_session) == []
    assert not any(
        motivo == MOTIVO for *_, motivo in db_session.info.get(_SHARES_REVOCAR, set())
    )
    assert len(fake_valkey.executed) == escrituras_antes

    db_session.commit()

    assert len(fake_valkey.executed) == escrituras_antes
    assert dev_key in fake_valkey.hashes
    assert unit_key in fake_valkey.hashes
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings
    assert db_session.get(TeamShare, escena["share"].id).status == "active"

    emitido_despues = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_despues.scope_ref, escena)


def test_tocar_otra_columna_no_revoca(db_session, escena, store, issuer, fake_valkey):
    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)
    dev_key, unit_key = scope_keys(emitido_antes.scope_ref)
    escrituras_antes = len(fake_valkey.executed)

    escena["unidad"].name = "Camión A renombrado"
    escena["membresia_a"].created_at = utcnow()
    db_session.flush()

    assert _filas_outbox(db_session) == []
    assert not any(
        motivo == MOTIVO for *_, motivo in db_session.info.get(_SHARES_REVOCAR, set())
    )
    assert len(fake_valkey.executed) == escrituras_antes

    db_session.commit()

    assert len(fake_valkey.executed) == escrituras_antes
    assert dev_key in fake_valkey.hashes
    assert unit_key in fake_valkey.hashes
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings
    assert db_session.get(TeamShare, escena["share"].id).status == "active"

    emitido_despues = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_despues.scope_ref, escena)


def test_recuperar_rol_de_owner_no_revive_el_share_y_b_sigue_sin_ver_la_unidad(
    authenticated_client,
    mock_kafka_producer,
    db_session,
    escena,
    store,
    issuer,
    fake_valkey,
):
    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)

    # A pierde el rol de owner → el share pasa a `revoked` y B queda cortado.
    escena["membresia_a"].role = OrganizationRole.MEMBER.value
    db_session.commit()

    assert fake_valkey.strings[revoked_key(emitido_antes.scope_ref)] == MOTIVO
    db_session.expire_all()
    assert db_session.get(TeamShare, escena["share"].id).status == "revoked"

    # A recupera el rol de owner después: el share no revive y B sigue sin ver.
    membresia = db_session.get(OrganizationUser, escena["membresia_a"].id)
    membresia.role = OrganizationRole.OWNER.value
    db_session.commit()

    db_session.expire_all()
    share_db = db_session.get(TeamShare, escena["share"].id)
    assert share_db is not None
    assert share_db.status == "revoked"

    res = authenticated_client.patch(
        f"/api/v1/teams/{escena['team'].id}/shares/{escena['share'].id}",
        json={"status": "active"},
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["detail"] == SHARE_REVOKED

    emitido_despues = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_no_ve_la_unidad(fake_valkey, emitido_despues.scope_ref, escena)


# ---------------------------------------------------------------------------
# Valkey caído en after_commit: outbox pendiente y emisión cerrada (T8)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutar", _PERDIDAS_DE_DERECHO)
def test_valkey_caido_en_after_commit_deja_unit_right_lost_y_data_token_falla_cerrado_y_vacia(
    authenticated_client,
    db_session,
    escena,
    store,
    issuer,
    keypair,
    fake_valkey,
    sin_esperas,
    monkeypatch,
    caplog,
    mutar,
):
    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)
    dev_key, unit_key = scope_keys(emitido_antes.scope_ref)

    store_caido = _StoreSinRevocar(fake_valkey)
    session_revocation.usar_store(lambda: store_caido)

    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )

    # 1. Commit con Valkey caído: confirma el share `revoked` y deja la fila
    #    `unit_right_lost` pendiente en `revocation_outbox`.
    with caplog.at_level(logging.ERROR, logger=session_revocation.__name__):
        mutar(db_session, escena)
        db_session.commit()

    db_session.expire_all()
    share_db = db_session.get(TeamShare, escena["share"].id)
    assert share_db is not None
    assert share_db.status == "revoked"

    intentos = 1 + len(session_revocation.REINTENTOS_ESPERAS)
    assert sin_esperas == list(session_revocation.REINTENTOS_ESPERAS)

    filas = _filas_outbox_core(db_session)
    assert len(filas) == 1
    fila = filas[0]
    assert fila.viewer_user_id == escena["b"].id
    assert fila.reason == MOTIVO
    assert fila.scope_ref is None
    assert fila.attempts == intentos
    assert fila.last_error == "ScopeStoreUnavailable"

    assert metricas == [MOTIVO]
    registros = [r for r in caplog.records if r.msg == "revocation_marker_failed"]
    assert len(registros) == 1
    assert registros[0].extra_data == {
        "viewer_user_id": str(escena["b"].id),
        "reason": MOTIVO,
        "attempts": intentos,
    }
    assert "secreto" not in caplog.text

    # Valkey todavía no recibió la revocación del alcance previo de B.
    assert dev_key in fake_valkey.hashes
    assert unit_key in fake_valkey.hashes
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings

    # 2. Mientras Valkey sigue caído, `POST /auth/data-token` falla cerrado (503)
    #    para B y deja la fila pendiente con un intento más.
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        res_503 = _pedir_data_token(
            authenticated_client, escena["b"], issuer, store_caido
        )

    assert res_503.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, res_503.text
    assert "auth.data_token.revocation_pending" in caplog.messages
    assert "token" not in res_503.json()
    filas_tras_503 = _filas_outbox_core(db_session)
    assert len(filas_tras_503) == 1
    assert filas_tras_503[0].id == fila.id
    assert filas_tras_503[0].reason == MOTIVO
    assert filas_tras_503[0].attempts == intentos + 1
    assert filas_tras_503[0].last_error == "ScopeStoreUnavailable"
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings

    # 3. Cuando Valkey vuelve, el siguiente `POST /auth/data-token` de B vacía
    #    la fila pendiente antes de emitir, revoca el alcance previo y emite un
    #    token nuevo sin la unidad de A.
    res_200 = _pedir_data_token(authenticated_client, escena["b"], issuer, store)

    assert res_200.status_code == status.HTTP_200_OK, res_200.text
    assert _filas_outbox_core(db_session) == []
    assert dev_key not in fake_valkey.hashes
    assert unit_key not in fake_valkey.hashes
    assert fake_valkey.strings[revoked_key(emitido_antes.scope_ref)] == MOTIVO
    assert (
        fake_valkey.ttls[revoked_key(emitido_antes.scope_ref)] == revoked_marker_ttl()
    )

    nuevo_scope_ref = _scope_ref_de_token(keypair[1], res_200.json()["token"])
    assert nuevo_scope_ref != emitido_antes.scope_ref
    _assert_b_no_ve_la_unidad(fake_valkey, nuevo_scope_ref, escena)


def test_valkey_caido_unit_right_lost_pendiente_de_b_no_bloquea_a_otro_usuario(
    authenticated_client,
    db_session,
    escena,
    store,
    issuer,
    fake_valkey,
    sin_esperas,
):
    store_caido = _StoreSinRevocar(fake_valkey)
    session_revocation.usar_store(lambda: store_caido)

    escena["unidad"].deleted_at = utcnow()
    db_session.commit()

    filas_antes = _filas_outbox_core(db_session)
    assert len(filas_antes) == 1
    assert filas_antes[0].viewer_user_id == escena["b"].id
    assert filas_antes[0].reason == MOTIVO
    intentos_antes = filas_antes[0].attempts

    # A no tiene pendientes en el outbox: puede emitir sin tocar la fila de B.
    res = _pedir_data_token(authenticated_client, escena["a"], issuer, store_caido)

    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["token"]
    filas_despues = _filas_outbox_core(db_session)
    assert len(filas_despues) == 1
    assert filas_despues[0].id == filas_antes[0].id
    assert filas_despues[0].attempts == intentos_antes


def test_valkey_caido_unit_right_lost_en_login_omite_data_token_y_al_volver_vacia_y_emite(
    db_session,
    escena,
    store,
    issuer,
    keypair,
    fake_valkey,
    sin_esperas,
):
    emitido_antes = _emitir_para_b(db_session, escena, store, issuer)
    _assert_b_ve_la_unidad(fake_valkey, emitido_antes.scope_ref, escena)
    dev_key, unit_key = scope_keys(emitido_antes.scope_ref)

    store_caido = _StoreSinRevocar(fake_valkey)
    session_revocation.usar_store(lambda: store_caido)

    escena["membresia_a"].role = OrganizationRole.MEMBER.value
    db_session.commit()

    filas = _filas_outbox_core(db_session)
    assert len(filas) == 1
    assert filas[0].viewer_user_id == escena["b"].id
    assert filas[0].reason == MOTIVO
    intentos_antes = filas[0].attempts

    # Con Valkey caído, el login entra sin data token y conserva la fila.
    assert _try_issue_data_token(db_session, escena["b"], issuer, store_caido) is None
    filas_tras_login = _filas_outbox_core(db_session)
    assert len(filas_tras_login) == 1
    assert filas_tras_login[0].attempts == intentos_antes + 1
    assert revoked_key(emitido_antes.scope_ref) not in fake_valkey.strings

    # Al volver Valkey, el login vacía la fila antes de emitir y no entrega la unidad.
    emitido = _try_issue_data_token(db_session, escena["b"], issuer, store)

    assert emitido is not None
    assert _filas_outbox_core(db_session) == []
    assert dev_key not in fake_valkey.hashes
    assert unit_key not in fake_valkey.hashes
    assert fake_valkey.strings[revoked_key(emitido_antes.scope_ref)] == MOTIVO
    assert (
        fake_valkey.ttls[revoked_key(emitido_antes.scope_ref)] == revoked_marker_ttl()
    )
    nuevo_scope_ref = _scope_ref_de_token(keypair[1], emitido.token)
    _assert_b_no_ve_la_unidad(fake_valkey, nuevo_scope_ref, escena)
