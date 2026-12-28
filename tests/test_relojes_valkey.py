"""Relojes del team y de la membresía contra un Valkey en memoria — NEXUS-S3-05b2 T9.

Con `FakeValkey` enganchado al `after_commit` vía `session_revocation.usar_store`
(patrón de `tests/test_team_shares.py`, fixture `valkey`):

- acortar `teams.expires_at` o `team_members.expires_at` escribe
  `dt:scope:<ref>:revoked` y borra los hashes del alcance **después** del commit,
  y no deja filas pendientes en `revocation_outbox`;
- alargar cualquiera de los dos no revoca;
- un rollback no deja filas en el outbox ni escrituras en Valkey
  (inv-3f617d0b).
"""

from datetime import timedelta

import pytest
from fastapi import status
from sqlalchemy import func, select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import Team, TeamMember, TeamShare
from app.services import session_revocation
from app.services.scope_store import revoked_key, revoked_marker_ttl, scope_keys
from app.utils.datetime import utcnow
from tests.test_team_shares import (  # noqa: F401
    _future,
    _sesion_viva,
    _vehiculo_compartido,
    mock_kafka_producer,
    org_member,
    valkey,
)


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


def _team_url(share_url: str) -> str:
    return share_url.split("/shares/")[0]


def _member_id(db, team_id, user_id):
    return (
        db.execute(
            select(TeamMember.id).where(
                TeamMember.team_id == team_id,
                TeamMember.user_id == user_id,
                TeamMember.ended_at.is_(None),
            )
        )
        .scalars()
        .one()
    )


def _pendientes(db) -> int:
    return db.scalar(select(func.count()).select_from(RevocationOutbox))


def _conteos(db):
    return (
        db.scalar(select(func.count()).select_from(TeamMember)),
        db.scalar(select(func.count()).select_from(TeamShare)),
    )


def _revocada(fake, ref, motivo: bytes):
    assert fake.get(revoked_key(ref)) == motivo
    assert fake.ttl(revoked_key(ref)) == revoked_marker_ttl()
    assert all(k not in fake.hashes for k in scope_keys(ref))


def _intacta(fake, ref):
    assert fake.get(revoked_key(ref)) is None
    assert all(k in fake.hashes for k in scope_keys(ref))


@pytest.fixture
def escena_viva(
    authenticated_client,
    test_user_data,
    org_member,  # noqa: F811
    test_unit_data,
    mock_kafka_producer,  # noqa: F811
    valkey,  # noqa: F811
    db_session,
):
    """Team del usuario de test (OWNER) que comparte su vehículo con
    `org_member` (viewer); cada uno con un alcance vivo en Valkey."""
    store, fake = valkey
    share_url = _vehiculo_compartido(
        authenticated_client, test_user_data, org_member, test_unit_data
    )
    team_url = _team_url(share_url)
    team_id = team_url.rsplit("/", 1)[1]
    assert _pendientes(db_session) == 0
    return {
        "store": store,
        "fake": fake,
        "viewer_id": org_member.id,
        "dueno_id": test_user_data.id,
        "team_url": team_url,
        "team_id": team_id,
        "viewer_member_id": _member_id(db_session, team_id, org_member.id),
        "del_viewer": _sesion_viva(store, org_member.id),
        "del_dueno": _sesion_viva(store, test_user_data.id),
    }


def _sesiones_nuevas(e):
    e["del_viewer"] = _sesion_viva(e["store"], e["viewer_id"])
    e["del_dueno"] = _sesion_viva(e["store"], e["dueno_id"])
    assert e["fake"].get(revoked_key(e["del_viewer"])) is None


# --- Acortar revoca después del commit ---


@pytest.mark.parametrize("inicial", [None, {"days": 30}], ids=["null", "fecha"])
def test_acortar_el_team_revoca_al_viewer_tras_el_commit(
    authenticated_client, db_session, escena_viva, inicial
):
    e = escena_viva
    if inicial is not None:
        res = authenticated_client.patch(
            e["team_url"], json={"expires_at": _future(**inicial)}
        )
        assert res.status_code == status.HTTP_200_OK, res.text
        # NULL → fecha ya acorta: se parte de sesiones nuevas.
        _sesiones_nuevas(e)
    conteos = _conteos(db_session)

    res = authenticated_client.patch(
        e["team_url"], json={"expires_at": _future(days=2)}
    )
    assert res.status_code == status.HTTP_200_OK, res.text

    _revocada(e["fake"], e["del_viewer"], b"team_shortened")
    # Quien comparte conserva lo suyo.
    _intacta(e["fake"], e["del_dueno"])
    # El after_commit vació las filas que insertó el before_flush.
    assert _pendientes(db_session) == 0
    assert _conteos(db_session) == conteos


@pytest.mark.parametrize("inicial", [None, {"days": 30}], ids=["null", "fecha"])
def test_acortar_la_membresia_revoca_al_miembro_tras_el_commit(
    authenticated_client, db_session, escena_viva, inicial
):
    e = escena_viva
    url = f"{e['team_url']}/members/{e['viewer_member_id']}"
    if inicial is not None:
        res = authenticated_client.patch(url, json={"expires_at": _future(**inicial)})
        assert res.status_code == status.HTTP_200_OK, res.text
        # NULL → fecha ya acorta: se parte de sesiones nuevas.
        _sesiones_nuevas(e)
    conteos = _conteos(db_session)

    res = authenticated_client.patch(url, json={"expires_at": _future(days=2)})
    assert res.status_code == status.HTTP_200_OK, res.text

    _revocada(e["fake"], e["del_viewer"], b"membership_shortened")
    _intacta(e["fake"], e["del_dueno"])
    assert _pendientes(db_session) == 0
    assert _conteos(db_session) == conteos
    # Se acorta, no se termina.
    assert db_session.get(TeamMember, e["viewer_member_id"]).ended_at is None


# --- Alargar no revoca ---


def test_alargar_el_team_no_revoca(authenticated_client, db_session, escena_viva):
    e = escena_viva
    url = e["team_url"]
    assert (
        authenticated_client.patch(url, json={"expires_at": _future(days=2)})
    ).status_code == 200
    # Acortar ya revocó la sesión de antes: se parte de una sesión nueva.
    _sesiones_nuevas(e)
    del_viewer = e["del_viewer"]
    executed = len(e["fake"].executed)

    res = authenticated_client.patch(url, json={"expires_at": _future(days=60)})
    assert res.status_code == status.HTTP_200_OK, res.text

    _intacta(e["fake"], del_viewer)
    _intacta(e["fake"], e["del_dueno"])
    assert _pendientes(db_session) == 0
    # Alargar solo reescribe ventanas en sitio: ni :revoked ni pipelines nuevos.
    assert len(e["fake"].executed) == executed


def test_alargar_la_membresia_no_revoca(authenticated_client, db_session, escena_viva):
    e = escena_viva
    url = f"{e['team_url']}/members/{e['viewer_member_id']}"
    assert (
        authenticated_client.patch(url, json={"expires_at": _future(days=2)})
    ).status_code == 200
    _sesiones_nuevas(e)
    del_viewer = e["del_viewer"]

    for body in ({"expires_at": _future(days=60)}, {"clear_expires_at": True}):
        res = authenticated_client.patch(url, json=body)
        assert res.status_code == status.HTTP_200_OK, res.text
        _intacta(e["fake"], del_viewer)
        _intacta(e["fake"], e["del_dueno"])
        assert _pendientes(db_session) == 0


# --- Rollback: ni filas en el outbox ni escrituras en Valkey ---


def _foto_valkey(fake):
    return (
        {k: dict(v) for k, v in fake.hashes.items()},
        len(fake.executed),
    )


def test_rollback_al_acortar_el_team_no_deja_rastro(db_session, escena_viva):
    e = escena_viva
    fake = e["fake"]
    antes = _foto_valkey(fake)
    team = db_session.get(Team, e["team_id"])

    team.expires_at = utcnow() + timedelta(days=1)
    db_session.flush()
    assert _pendientes(db_session) > 0  # dentro de la transacción

    db_session.rollback()

    assert _pendientes(db_session) == 0
    assert _foto_valkey(fake) == antes
    assert fake.get(revoked_key(e["del_viewer"])) is None
    _intacta(fake, e["del_viewer"])


def test_rollback_al_acortar_la_membresia_no_deja_rastro(db_session, escena_viva):
    e = escena_viva
    fake = e["fake"]
    antes = _foto_valkey(fake)
    miembro = db_session.get(TeamMember, e["viewer_member_id"])

    miembro.expires_at = utcnow() + timedelta(days=1)
    db_session.flush()
    assert _pendientes(db_session) > 0

    db_session.rollback()

    assert _pendientes(db_session) == 0
    assert _foto_valkey(fake) == antes
    _intacta(fake, e["del_viewer"])
    assert db_session.get(TeamMember, e["viewer_member_id"]).expires_at is None
