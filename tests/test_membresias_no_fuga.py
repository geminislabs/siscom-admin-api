"""Pruebas paramétricas de no-fuga al terminar o vencer una membresía (NEXUS-S3-05b1 T10).

Cubre el riesgo A.4: un ex-miembro (por cualquiera de los 5 motivos de
`MembershipEndReason`) o un miembro con membresía vencida sin terminar
(`expires_at <= now`, `ended_at IS NULL`) no puede seguir viendo ni
descubriendo recursos del team ni la ubicación de las unidades compartidas por
otros miembros.

Para los 6 casos, con A compartiendo su unidad `unit_a` al team y B pasando a
ser ex-miembro / vencido:
1. `GET /api/v1/teams/{id}/members` no lista a B (y B tampoco puede consultarlo);
   la fila de B se conserva en `team.members` (historial ARCO, nunca `DELETE`).
2. `POST /api/v1/teams/{id}/members/{member_id}/shares` de B responde 403/404 y
   no crea ningún share.
3. El data token de B (`POST /api/v1/auth/data-token`) no incluye la unidad ni
   el dispositivo compartidos de A (`unit_a.unit_ref` / `device_a.device_ref`),
   mientras que en los 6 casos el alcance previo de B queda revocado en el
   stub de Valkey después del commit (nunca antes, inv-3f617d0b): con
   `:revoked = 'membership_ended'` si se termina directamente, o
   `'membership_shortened'` si antes se acortó su `expires_at` (NEXUS-S3-05b2).
4. `GET /api/v1/teams/{id}/shareable-units` de B no responde 200 con unidades
   (responde 404 sin filtrar nombres ni IDs).
"""

import json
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
from app.main import app as fastapi_app
from app.models.device import Device
from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import MembershipEndReason, Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.schemas.team import ShareSourceType, ShareStatus, TeamRole
from app.services import session_revocation
from app.services.scope_store import (
    ScopeStore,
    revoked_key,
    revoked_marker_ttl,
    scope_keys,
)
from app.services.team_service import MEMBERSHIP_EXPIRED_REINVITE, TeamService
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from app.utils.datetime import utcnow
from tests.test_scope_store import INDEX_SECRET, FakeValkey


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def mock_kafka_producer():
    mock_producer = MagicMock()
    mock_producer.publish_team_event.return_value = True
    fastapi_app.dependency_overrides[get_team_rules_kafka_producer] = (
        lambda: mock_producer
    )
    yield mock_producer
    fastapi_app.dependency_overrides.pop(get_team_rules_kafka_producer, None)


@pytest.fixture
def data_token_env(monkeypatch):
    """Emisor PASETO + stub de Valkey conectados tanto al endpoint
    `POST /api/v1/auth/data-token` como al listener `session_revocation`."""
    private_b64, public_pem = generate_ed25519_keypair_b64()
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64", private_b64
    )
    monkeypatch.setattr(
        "app.services.scope_store.settings.DATA_TOKEN_INDEX_SECRET_B64", INDEX_SECRET
    )

    issuer = DataTokenIssuer()
    valkey = FakeValkey()
    store = ScopeStore(valkey)

    prev_factory = session_revocation._fabrica_de_store
    session_revocation.usar_store(lambda: store)
    fastapi_app.dependency_overrides[get_data_token_issuer] = lambda: issuer
    fastapi_app.dependency_overrides[get_scope_store] = lambda: store

    try:
        yield {
            "issuer": issuer,
            "public_pem": public_pem,
            "valkey": valkey,
            "store": store,
        }
    finally:
        session_revocation.usar_store(prev_factory)
        fastapi_app.dependency_overrides.pop(get_data_token_issuer, None)
        fastapi_app.dependency_overrides.pop(get_scope_store, None)


def _act_as(user: User) -> None:
    fastapi_app.dependency_overrides[get_current_user_full] = lambda: user


def _decode_scope_ref(public_pem: str, token: str) -> UUID:
    verifier = Key.new(version=4, purpose="public", key=public_pem.encode("ascii"))
    payload = json.loads(pyseto.decode(keys=verifier, token=token).payload)
    return UUID(payload["scope_ref"])


def _emitir_data_token(client, user: User, env: dict) -> tuple[UUID, dict, dict]:
    """Solicita `POST /api/v1/auth/data-token` como `user` y devuelve
    `(scope_ref, units_hash, devs_hash)` decodificados desde el stub de Valkey."""
    _act_as(user)
    res = client.post("/api/v1/auth/data-token")
    assert res.status_code == status.HTTP_200_OK, res.text

    scope_ref = _decode_scope_ref(env["public_pem"], res.json()["token"])
    dev_key, unit_key = scope_keys(scope_ref)
    valkey: FakeValkey = env["valkey"]
    units = {k: json.loads(v) for k, v in valkey.hashes.get(unit_key, {}).items()}
    devs = {k: json.loads(v) for k, v in valkey.hashes.get(dev_key, {}).items()}
    return scope_ref, units, devs


def _filas_outbox(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


@pytest.fixture
def escena_a_y_b(db_session, test_account_data, test_organization_data, test_user_data):
    """Escena base dentro de la misma marca (cuenta):

    - Usuario A (`test_user_data`): OWNER de `org_a` con `unit_a` + `device_a`,
      OWNER del team y comparte `unit_a` activamente hacia el team.
    - Usuario B: OWNER de `org_b` (misma cuenta, distinta organización) con
      `unit_b` + `device_b`, inicialmente MEMBER vigente del team.

    Separar `org_a` y `org_b` en la misma cuenta asegura que:
    - La única vía por la que B ve `unit_a` es el share del team.
    - B sí tiene una unidad compartible (`unit_b`) mientras es miembro vigente,
      por lo que el rechazo de `shareable-units` al perder la membresía es real.
    """
    now = utcnow()
    user_a = test_user_data
    org_a = test_organization_data

    org_b = Organization(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Organización B",
        status="ACTIVE",
    )
    db_session.add(org_b)
    db_session.flush()

    user_b = User(
        id=uuid4(),
        default_organization_id=org_b.id,
        cognito_sub=f"no-fuga-b-{uuid4()}",
        email=f"no-fuga-b-{uuid4().hex[:8]}@test.com",
        full_name="Usuario B",
        status="ACTIVE",
        is_master=True,
    )
    db_session.add(user_b)
    db_session.flush()
    db_session.add(
        OrganizationUser(
            organization_id=org_b.id,
            user_id=user_b.id,
            role=OrganizationRole.OWNER.value,
            status=MembershipStatus.ACTIVE.value,
        )
    )

    unit_a = Unit(
        id=uuid4(),
        unit_ref=uuid4(),
        organization_id=org_a.id,
        name="Camioneta A",
        plate="AAA-001",
    )
    device_a = Device(
        device_id="7" * 15,
        device_ref=uuid4(),
        status="asignado",
    )
    unit_b = Unit(
        id=uuid4(),
        unit_ref=uuid4(),
        organization_id=org_b.id,
        name="Camioneta B",
        plate="BBB-002",
    )
    device_b = Device(
        device_id="8" * 15,
        device_ref=uuid4(),
        status="asignado",
    )
    db_session.add_all([unit_a, device_a, unit_b, device_b])
    db_session.flush()
    db_session.add_all(
        [
            UnitDevice(
                unit_id=unit_a.id,
                device_id=device_a.device_id,
                assigned_at=now - timedelta(days=30),
            ),
            UnitDevice(
                unit_id=unit_b.id,
                device_id=device_b.device_id,
                assigned_at=now - timedelta(days=30),
            ),
        ]
    )

    team = Team(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Team No-Fuga",
        type="FAMILY",
        status="ACTIVE",
        timezone="UTC",
        created_by_user_id=user_a.id,
        created_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=10),
    )
    db_session.add(team)
    db_session.flush()

    member_a = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=user_a.id,
        role=TeamRole.OWNER.value,
        joined_at=now - timedelta(days=10),
    )
    member_b = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=user_b.id,
        role=TeamRole.MEMBER.value,
        joined_at=now - timedelta(days=5),
    )
    db_session.add_all([member_a, member_b])
    db_session.flush()

    share_a = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=member_a.id,
        source_type=ShareSourceType.VEHICLE.value,
        unit_id=unit_a.id,
        status=ShareStatus.ACTIVE.value,
        created_by_user_id=user_a.id,
        created_at=now - timedelta(days=2),
        updated_at=now - timedelta(days=2),
    )
    db_session.add(share_a)
    db_session.commit()

    for obj in (
        user_a,
        user_b,
        unit_a,
        device_a,
        unit_b,
        device_b,
        team,
        member_a,
        member_b,
        share_a,
    ):
        db_session.refresh(obj)

    return {
        "user_a": user_a,
        "user_b": user_b,
        "unit_a": unit_a,
        "device_a": device_a,
        "unit_b": unit_b,
        "device_b": device_b,
        "team": team,
        "member_a": member_a,
        "member_b": member_b,
        "share_a": share_a,
    }


def _aplicar_transicion(
    caso: str,
    *,
    client,
    db,
    escena: dict,
    env: dict,
    scope_ref_previo: UUID,
) -> None:
    """Lleva la membresía de B al estado pedido por el caso bajo prueba."""
    team = escena["team"]
    user_a = escena["user_a"]
    user_b = escena["user_b"]
    member_b = escena["member_b"]
    dev_key_previo, _ = scope_keys(scope_ref_previo)
    valkey: FakeValkey = env["valkey"]

    if caso == MembershipEndReason.REMOVED.value:
        _act_as(user_a)
        res = client.delete(f"/api/v1/teams/{team.id}/members/{member_b.id}")
        assert res.status_code == status.HTTP_204_NO_CONTENT, res.text
    elif caso == MembershipEndReason.LEFT.value:
        _act_as(user_b)
        res = client.delete(f"/api/v1/teams/{team.id}/members/{member_b.id}")
        assert res.status_code == status.HTTP_204_NO_CONTENT, res.text
    elif caso == MembershipEndReason.MEMBERSHIP_EXPIRED.value:
        member_b.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()
        _act_as(user_a)
        res = client.patch(
            f"/api/v1/teams/{team.id}/members/{member_b.id}",
            json={"role": TeamRole.ADMIN.value},
        )
        assert res.status_code == status.HTTP_409_CONFLICT, res.text
        assert res.json()["detail"] == MEMBERSHIP_EXPIRED_REINVITE
    elif caso in (
        MembershipEndReason.TEAM_PURGED.value,
        MembershipEndReason.USER_REMOVED.value,
    ):
        TeamService.end_membership(db, member_b, MembershipEndReason(caso))
        # Antes del commit, Valkey sigue intacto (inv-3f617d0b).
        assert dev_key_previo in valkey.hashes
        assert revoked_key(scope_ref_previo) not in valkey.strings
        db.commit()
    elif caso == "vencida_sin_terminar":
        member_b.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()
    else:
        raise AssertionError(f"Caso desconocido: {caso}")


CASOS_NO_FUGA = [
    pytest.param(
        MembershipEndReason.REMOVED.value,
        MembershipEndReason.REMOVED.value,
        True,
        id="ended-removed",
    ),
    pytest.param(
        MembershipEndReason.LEFT.value,
        MembershipEndReason.LEFT.value,
        True,
        id="ended-left",
    ),
    pytest.param(
        MembershipEndReason.MEMBERSHIP_EXPIRED.value,
        MembershipEndReason.MEMBERSHIP_EXPIRED.value,
        True,
        id="ended-membership_expired",
    ),
    pytest.param(
        MembershipEndReason.TEAM_PURGED.value,
        MembershipEndReason.TEAM_PURGED.value,
        True,
        id="ended-team_purged",
    ),
    pytest.param(
        MembershipEndReason.USER_REMOVED.value,
        MembershipEndReason.USER_REMOVED.value,
        True,
        id="ended-user_removed",
    ),
    # Poner `expires_at` en el pasado acorta la membresía: revoca al momento
    # con `membership_shortened` (NEXUS-S3-05b2, T7).
    pytest.param(
        "vencida_sin_terminar",
        None,
        True,
        id="vencida-sin-terminar",
    ),
]


def test_tabla_no_fuga_cubre_todos_los_ended_reason_y_vencida():
    """Fija que la matriz paramétrica cubra los 5 `MembershipEndReason` más
    la membresía vencida sin terminar (6 casos en total)."""
    razones_cubiertas = {p.values[1] for p in CASOS_NO_FUGA if p.values[1] is not None}
    assert razones_cubiertas == {r.value for r in MembershipEndReason}
    assert len(CASOS_NO_FUGA) == len(MembershipEndReason) + 1


@pytest.mark.parametrize(
    "caso, expected_ended_reason, espera_revocacion_valkey",
    CASOS_NO_FUGA,
)
def test_ex_miembro_no_recibe_fugas_en_ningun_camino(
    authenticated_client,
    db_session,
    escena_a_y_b,
    data_token_env,
    mock_kafka_producer,
    caso,
    expected_ended_reason,
    espera_revocacion_valkey,
):
    team = escena_a_y_b["team"]
    user_a = escena_a_y_b["user_a"]
    user_b = escena_a_y_b["user_b"]
    unit_a = escena_a_y_b["unit_a"]
    device_a = escena_a_y_b["device_a"]
    unit_b = escena_a_y_b["unit_b"]
    device_b = escena_a_y_b["device_b"]
    member_b = escena_a_y_b["member_b"]
    valkey: FakeValkey = data_token_env["valkey"]

    # --- Línea base: mientras B es miembro vigente, sí tiene acceso ---
    scope_ref_previo, units_antes, devs_antes = _emitir_data_token(
        authenticated_client, user_b, data_token_env
    )
    assert str(unit_a.unit_ref) in units_antes
    assert units_antes[str(unit_a.unit_ref)]["access"] == "shared"
    assert str(device_a.device_ref) in devs_antes
    assert str(unit_b.unit_ref) in units_antes

    _act_as(user_a)
    res_members_antes = authenticated_client.get(f"/api/v1/teams/{team.id}/members")
    assert res_members_antes.status_code == status.HTTP_200_OK
    assert {m["user_id"] for m in res_members_antes.json()["data"]} == {
        str(user_a.id),
        str(user_b.id),
    }

    _act_as(user_b)
    res_shareable_antes = authenticated_client.get(
        f"/api/v1/teams/{team.id}/shareable-units"
    )
    assert res_shareable_antes.status_code == status.HTTP_200_OK
    assert [u["unit_id"] for u in res_shareable_antes.json()["data"]] == [
        str(unit_b.id)
    ]

    # --- Transición: B pasa a ex-miembro o a membresía vencida ---
    _aplicar_transicion(
        caso,
        client=authenticated_client,
        db=db_session,
        escena=escena_a_y_b,
        env=data_token_env,
        scope_ref_previo=scope_ref_previo,
    )

    # Historial ARCO: la fila de B sigue existiendo en `team.members`.
    db_session.expire_all()
    fila_b = db_session.get(TeamMember, member_b.id)
    assert fila_b is not None
    if expected_ended_reason is not None:
        assert fila_b.ended_at is not None
        assert fila_b.ended_reason == expected_ended_reason
    else:
        assert fila_b.ended_at is None
        assert fila_b.ended_reason is None
        assert fila_b.expires_at is not None

    # --- Revocación en el stub de Valkey después del commit ---
    dev_key_previo, unit_key_previo = scope_keys(scope_ref_previo)
    if espera_revocacion_valkey:
        assert dev_key_previo not in valkey.hashes
        assert unit_key_previo not in valkey.hashes
        # Los casos que vencen la membresía primero la acortan (`expires_at`
        # al pasado): B queda revocado en ese momento (NEXUS-S3-05b2, T7).
        marca = (
            "membership_shortened"
            if caso
            in (MembershipEndReason.MEMBERSHIP_EXPIRED.value, "vencida_sin_terminar")
            else "membership_ended"
        )
        assert valkey.strings[revoked_key(scope_ref_previo)] == marca
        assert valkey.ttls[revoked_key(scope_ref_previo)] == revoked_marker_ttl()
        assert _filas_outbox(db_session) == []

    # --- 1. GET /teams/{id}/members no lista a B (y B no puede listar) ---
    _act_as(user_a)
    res_members = authenticated_client.get(f"/api/v1/teams/{team.id}/members")
    assert res_members.status_code == status.HTTP_200_OK, res_members.text
    listed_user_ids = {m["user_id"] for m in res_members.json()["data"]}
    assert str(user_b.id) not in listed_user_ids
    assert listed_user_ids == {str(user_a.id)}

    _act_as(user_b)
    res_members_b = authenticated_client.get(f"/api/v1/teams/{team.id}/members")
    assert res_members_b.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    )

    # --- 2. POST shares de B da 403/404 y no crea shares ---
    _act_as(user_b)
    res_share = authenticated_client.post(
        f"/api/v1/teams/{team.id}/members/{member_b.id}/shares",
        json={"source_type": "vehicle", "unit_id": str(unit_b.id)},
    )
    assert res_share.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    ), res_share.text
    assert db_session.query(TeamShare).filter_by(team_id=team.id).count() == 1

    # --- 3. El data token de B no contiene la unidad ni el dispositivo de A ---
    scope_ref_nuevo, units_despues, devs_despues = _emitir_data_token(
        authenticated_client, user_b, data_token_env
    )
    assert scope_ref_nuevo != scope_ref_previo
    assert str(unit_a.unit_ref) not in units_despues
    assert str(device_a.device_ref) not in devs_despues
    assert all("access" not in g for g in units_despues.values())
    assert all("access" not in g for g in devs_despues.values())
    # Su propia unidad sigue visible: el token es válido y solo excluye lo de A.
    assert str(unit_b.unit_ref) in units_despues
    assert str(device_b.device_ref) in devs_despues

    # --- 4. GET /teams/{id}/shareable-units de B no responde 200 con unidades ---
    _act_as(user_b)
    res_shareable = authenticated_client.get(f"/api/v1/teams/{team.id}/shareable-units")
    assert res_shareable.status_code == status.HTTP_404_NOT_FOUND, res_shareable.text
    assert str(unit_a.id) not in res_shareable.text
    assert str(unit_b.id) not in res_shareable.text
    assert "Camioneta" not in res_shareable.text


def test_membresia_con_vencimiento_acota_ventana_del_token_en_valkey(
    authenticated_client,
    db_session,
    escena_a_y_b,
    data_token_env,
):
    """Para una membresía con `expires_at` (caso 6 antes del vencimiento),
    incluso el data token emitido antes de vencer lleva la ventana de `unit_a`
    acotada a `expires_at`, de modo que siscom-api corta al llegar la hora sin
    necesidad de esperar a una terminación explícita."""
    member_b = escena_a_y_b["member_b"]
    user_b = escena_a_y_b["user_b"]
    unit_a = escena_a_y_b["unit_a"]
    device_a = escena_a_y_b["device_a"]

    vence = utcnow() + timedelta(minutes=30)
    member_b.expires_at = vence
    db_session.commit()

    _scope_ref, units, devs = _emitir_data_token(
        authenticated_client, user_b, data_token_env
    )
    assert units[str(unit_a.unit_ref)]["access"] == "shared"
    assert units[str(unit_a.unit_ref)]["windows"][0]["to"] is not None
    assert devs[str(device_a.device_ref)]["windows"][0]["to"] is not None
