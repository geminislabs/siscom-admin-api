"""Ciclos completos de vida del team — NEXUS-S3-05b2 T10.

A (usuario de test, OWNER del team y dueño de la organización) comparte su
vehículo con B (`org_member`, miembro común del team y `member` de la
organización, sin la unidad concedida). Todo va por HTTP con `FakeValkey`
enganchado al `after_commit` (fixture `valkey` de `tests/test_team_shares.py`):

- suspender → reactivar (`/suspend` y `/activate`);
- vencer → reactivar: `/expire` o `expires_at` pasado, y después `/activate` o
  `PATCH` con un `expires_at` futuro.

Al final de cada ciclo: solo quedan los OWNER activos (`active_member_filter`),
ningún share `active`, el token nuevo de B (`POST /auth/data-token` y
`accessible_refs`) no incluye la unidad de A, la sesión vieja de B quedó
revocada sin filas pendientes en el outbox, el conteo de filas de membresías y
shares nunca baja, y B solo vuelve a entrar con una invitación nueva.
"""

import json
from datetime import timedelta

import pyseto
import pytest
from fastapi import status
from pyseto import Key
from sqlalchemy import func, select

from app.api.deps import get_data_token_issuer, get_scope_store
from app.main import app
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import Team, TeamMember, TeamShare
from app.schemas.team import ShareStatus, TeamRole, TeamStatus
from app.services import session_revocation
from app.services.access_control import accessible_refs, subject_for_user
from app.services.scope_store import revoked_key, scope_keys
from app.services.team_membership_filters import active_member_filter
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from app.utils.datetime import utcnow
from tests.test_team_shares import (  # noqa: F401
    _act_as,
    _create_team,
    _future,
    _my_member_id,
    _sesion_viva,
    _share,
    mock_kafka_producer,
    org_member,
    valkey,
)


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def emisor(monkeypatch, valkey):  # noqa: F811
    """Firma real y el mismo `ScopeStore` en memoria que usa el `after_commit`."""
    privada, publica = generate_ed25519_keypair_b64()
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64", privada
    )
    store, _fake = valkey
    issuer = DataTokenIssuer()
    app.dependency_overrides[get_data_token_issuer] = lambda: issuer
    app.dependency_overrides[get_scope_store] = lambda: store
    yield publica
    app.dependency_overrides.pop(get_data_token_issuer, None)
    app.dependency_overrides.pop(get_scope_store, None)


def _invitar(client, team_id):
    res = client.post(
        f"/api/v1/teams/{team_id}/invites",
        json={
            "invite_method": "LINK",
            "invited_role": "MEMBER",
            "expires_at": _future(days=1),
        },
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text
    return res.json()["data"]["token"]


def _aceptar(client, token, user, owner):
    _act_as(user)
    try:
        return client.post(f"/api/v1/invites/{token}/accept")
    finally:
        _act_as(owner)


def _pendientes(db) -> int:
    return db.scalar(select(func.count()).select_from(RevocationOutbox))


def _conteos(db):
    return (
        db.scalar(select(func.count()).select_from(TeamMember)),
        db.scalar(select(func.count()).select_from(TeamShare)),
    )


def _activos(db, team_id):
    db.expire_all()
    return (
        db.execute(
            select(TeamMember).where(
                TeamMember.team_id == team_id, active_member_filter()
            )
        )
        .scalars()
        .all()
    )


def _shares_activos(db, team_id) -> int:
    return db.scalar(
        select(func.count())
        .select_from(TeamShare)
        .where(
            TeamShare.team_id == team_id,
            TeamShare.status == ShareStatus.ACTIVE.value,
        )
    )


def _unidades_del_token(client, fake, publica, user, owner):
    """Pide `POST /auth/data-token` como `user` y devuelve los refs de unidad
    materializados en Valkey para ese token."""
    _act_as(user)
    try:
        res = client.post("/api/v1/auth/data-token")
    finally:
        _act_as(owner)
    assert res.status_code == status.HTTP_200_OK, res.text
    verifier = Key.new(version=4, purpose="public", key=publica.encode("ascii"))
    payload = json.loads(
        pyseto.decode(keys=verifier, token=res.json()["token"]).payload
    )
    _dev_key, unit_key = scope_keys(payload["scope_ref"])
    return set(fake.hashes.get(unit_key, {}))


@pytest.fixture
def ciclo(
    authenticated_client,
    db_session,
    test_user_data,
    org_member,  # noqa: F811
    test_unit_data,
    mock_kafka_producer,  # noqa: F811
    valkey,  # noqa: F811
    emisor,
):
    """A comparte su unidad en un team; B entra por invitación y la ve."""
    client = authenticated_client
    store, fake = valkey
    _act_as(test_user_data)
    team_id = _create_team(client)
    res = _share(
        client,
        team_id,
        _my_member_id(client, team_id, test_user_data.id),
        source_type="vehicle",
        unit_id=str(test_unit_data.id),
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text
    invitacion = _invitar(client, team_id)
    res = _aceptar(client, invitacion, org_member, test_user_data)
    assert res.status_code == status.HTTP_201_CREATED, res.text

    e = {
        "client": client,
        "db": db_session,
        "fake": fake,
        "publica": emisor,
        "a": test_user_data,
        "b": org_member,
        "team_id": team_id,
        "team_url": f"/api/v1/teams/{team_id}",
        "unit_ref": str(test_unit_data.unit_ref),
        "invitacion": invitacion,
    }
    # Punto de partida: B ve la unidad de A por el share, y tiene una sesión viva.
    assert e["unit_ref"] in _unidades_del_token(
        client, fake, emisor, org_member, test_user_data
    )
    e["sesion_b"] = _sesion_viva(store, org_member.id)
    e["conteos"] = _conteos(db_session)
    assert _pendientes(db_session) == 0
    return e


def _assert_revivido_solo_con_owners(e):
    db, client = e["db"], e["client"]
    team = db.get(Team, e["team_id"])
    assert team.status == TeamStatus.ACTIVE.value

    # Solo quedan los OWNER activos.
    activos = _activos(db, e["team_id"])
    assert [(m.user_id, m.role) for m in activos] == [(e["a"].id, TeamRole.OWNER.value)]
    # Ningún share vivo.
    assert _shares_activos(db, e["team_id"]) == 0
    # Las filas se terminan, no se borran (inv-aa3bb2c7).
    assert _conteos(db) >= e["conteos"]

    # La sesión vieja de B quedó revocada tras el commit y el outbox, vacío.
    assert e["fake"].get(revoked_key(e["sesion_b"])) is not None
    assert all(k not in e["fake"].hashes for k in scope_keys(e["sesion_b"]))
    assert _pendientes(db) == 0

    # El token nuevo de B no incluye la unidad de A.
    refs = accessible_refs(db, subject_for_user(e["b"]))
    assert e["unit_ref"] not in {str(r) for r in refs.units}
    assert e["unit_ref"] not in _unidades_del_token(
        client, e["fake"], e["publica"], e["b"], e["a"]
    )

    # B no vuelve con la invitación vieja: tiene que invitarse de nuevo.
    res = _aceptar(client, e["invitacion"], e["b"], e["a"])
    assert res.status_code >= 400, res.text
    assert [m.user_id for m in _activos(db, e["team_id"])] == [e["a"].id]

    miembros_antes = _conteos(db)[0]
    res = _aceptar(client, _invitar(client, e["team_id"]), e["b"], e["a"])
    assert res.status_code == status.HTTP_201_CREATED, res.text
    activos = {m.user_id: m.role for m in _activos(db, e["team_id"])}
    assert activos == {
        e["a"].id: TeamRole.OWNER.value,
        e["b"].id: TeamRole.MEMBER.value,
    }
    # Membresía nueva: fila nueva, la vieja sigue terminada.
    assert _conteos(db)[0] == miembros_antes + 1
    # Reentrar no resucita el share revocado.
    assert _shares_activos(db, e["team_id"]) == 0
    assert e["unit_ref"] not in _unidades_del_token(
        client, e["fake"], e["publica"], e["b"], e["a"]
    )


def _vencer_por_reloj(e):
    team = e["db"].get(Team, e["team_id"])
    team.expires_at = utcnow() - timedelta(days=1)
    e["db"].commit()


def _vencer_por_expire(e):
    _vencer_por_reloj(e)
    res = e["client"].post(f"{e['team_url']}/expire")
    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["data"]["status"] == TeamStatus.EXPIRED.value


def _reactivar_con_activate(e):
    return e["client"].post(
        f"{e['team_url']}/activate", json={"expires_at": _future(days=30)}
    )


def _reactivar_con_patch(e):
    return e["client"].patch(e["team_url"], json={"expires_at": _future(days=30)})


def test_ciclo_suspender_reactivar(ciclo):
    e = ciclo
    res = e["client"].post(f"{e['team_url']}/suspend")
    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["data"]["status"] == TeamStatus.SUSPENDED.value
    # Ya suspendido, B pierde la unidad antes de reactivar.
    assert e["unit_ref"] not in _unidades_del_token(
        e["client"], e["fake"], e["publica"], e["b"], e["a"]
    )

    res = e["client"].post(f"{e['team_url']}/activate", json={})
    assert res.status_code == status.HTTP_200_OK, res.text

    _assert_revivido_solo_con_owners(e)


@pytest.mark.parametrize(
    "vencer", [_vencer_por_expire, _vencer_por_reloj], ids=["expire", "reloj"]
)
@pytest.mark.parametrize(
    "reactivar",
    [_reactivar_con_activate, _reactivar_con_patch],
    ids=["activate", "patch"],
)
def test_ciclo_vencer_reactivar(ciclo, vencer, reactivar):
    e = ciclo
    vencer(e)
    # Vencido, B ya no ve la unidad.
    assert e["unit_ref"] not in _unidades_del_token(
        e["client"], e["fake"], e["publica"], e["b"], e["a"]
    )

    res = reactivar(e)
    assert res.status_code == status.HTTP_200_OK, res.text
    assert res.json()["data"]["status"] == TeamStatus.ACTIVE.value

    _assert_revivido_solo_con_owners(e)
