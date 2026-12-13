"""Vaciado del outbox antes de emitir data tokens — NEXUS-S3-05f T8.

`POST /auth/data-token` y el login vacían primero las revocaciones pendientes
del viewer que pide el token. Si le queda alguna (Valkey no responde), el
endpoint responde 503 y el login sigue sin data token. Las pendientes de otros
viewers no bloquean la emisión.
"""

from uuid import uuid4

import pytest
from fastapi import status
from sqlalchemy import select

from app.api.deps import get_data_token_issuer, get_scope_store
from app.api.v1.endpoints.auth import _try_issue_data_token
from app.main import app
from app.models.revocation_outbox import RevocationOutbox
from app.services.revocation_outbox import contar_pendientes
from app.services.scope_store import ScopeStore, revoked_key, revoked_marker_ttl
from app.utils.data_token import DataTokenIssuer, generate_ed25519_keypair_b64
from tests.test_data_token_issuance import INDEX_SECRET
from tests.test_scope_store import FakeValkey


@pytest.fixture
def issuer(monkeypatch):
    monkeypatch.setattr(
        "app.utils.data_token.settings.DATA_TOKEN_PRIVATE_KEY_B64",
        generate_ed25519_keypair_b64()[0],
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


class _StoreSinRevocar(ScopeStore):
    """Valkey que acepta emitir pero falla al escribir revocaciones: basta para
    distinguir al viewer con pendientes del que no las tiene."""

    def revoke_all_for_subject(self, *_a, **_k):
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")

    def revoke_scope(self, *_a, **_k):
        raise ConnectionError("valkey://usuario:secreto@10.0.0.5:6379 caído")


def _pendiente(db, viewer, reason="revoked"):
    """La fila que deja un after_commit que no pudo escribir en Valkey."""
    fila = RevocationOutbox(id=uuid4(), viewer_user_id=viewer, reason=reason)
    db.add(fila)
    db.commit()
    return fila.id


def _filas(db):
    t = RevocationOutbox.__table__
    return {r.id: r for r in db.execute(select(t.c.id, t.c.attempts)).all()}


def _alcance_vivo(scope_store, viewer):
    ref = uuid4()
    scope_store.write_scope(
        ref, subject_id=viewer, devices={}, units={}, token_ttl_seconds=600
    )
    return ref


def _usar(emisor, scope_store):
    app.dependency_overrides[get_data_token_issuer] = lambda: emisor
    app.dependency_overrides[get_scope_store] = lambda: scope_store


def test_la_emision_aplica_la_pendiente_y_borra_la_fila(
    authenticated_client, db_session, test_user_data, issuer, store, fake_valkey
):
    viewer = test_user_data.id
    ref = _alcance_vivo(store, viewer)
    _pendiente(db_session, viewer, "paused")
    _usar(issuer, store)

    response = authenticated_client.post("/api/v1/auth/data-token")

    assert response.status_code == status.HTTP_200_OK
    assert fake_valkey.strings[revoked_key(ref)] == "paused"
    assert fake_valkey.ttls[revoked_key(ref)] == revoked_marker_ttl()
    assert _filas(db_session) == {}


def test_con_valkey_caido_el_viewer_con_pendientes_recibe_503(
    authenticated_client, db_session, test_user_data, issuer, caplog
):
    store_caido = _StoreSinRevocar(None)
    fila_id = _pendiente(db_session, test_user_data.id)
    _usar(issuer, store_caido)

    with caplog.at_level("ERROR"):
        response = authenticated_client.post("/api/v1/auth/data-token")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "auth.data_token.revocation_pending" in caplog.messages
    filas = _filas(db_session)
    assert list(filas) == [fila_id]
    assert filas[fila_id].attempts == 1


def test_las_pendientes_de_otro_viewer_no_bloquean_la_emision(
    authenticated_client, db_session, issuer, store, fake_valkey
):
    # `store` fija el secreto del índice; se emite sobre el mismo Valkey falso.
    ajena = _pendiente(db_session, uuid4())
    _usar(issuer, _StoreSinRevocar(fake_valkey))

    response = authenticated_client.post("/api/v1/auth/data-token")

    assert response.status_code == status.HTTP_200_OK
    # Ni se tocó la fila ajena: el vaciado se limita al viewer que pide.
    filas = _filas(db_session)
    assert list(filas) == [ajena]
    assert filas[ajena].attempts == 0


def test_contar_pendientes_se_limita_al_viewer(db_session):
    viewer, otro = uuid4(), uuid4()
    _pendiente(db_session, viewer)
    _pendiente(db_session, viewer, "shortened")
    _pendiente(db_session, otro)

    bind = db_session.get_bind()
    assert contar_pendientes(viewer_user_id=viewer, bind=bind) == 2
    assert contar_pendientes(viewer_user_id=otro, bind=bind) == 1
    assert contar_pendientes(viewer_user_id=uuid4(), bind=bind) == 0


def test_login_con_pendientes_y_valkey_caido_entra_sin_data_token(
    db_session, test_user_data, issuer
):
    _pendiente(db_session, test_user_data.id)

    assert (
        _try_issue_data_token(
            db_session, test_user_data, issuer, _StoreSinRevocar(None)
        )
        is None
    )


def test_login_aplica_la_pendiente_y_emite(
    db_session, test_user_data, issuer, store, fake_valkey
):
    ref = _alcance_vivo(store, test_user_data.id)
    _pendiente(db_session, test_user_data.id, "revoked")

    emitido = _try_issue_data_token(db_session, test_user_data, issuer, store)

    assert emitido is not None
    assert fake_valkey.strings[revoked_key(ref)] == "revoked"
    assert _filas(db_session) == {}
