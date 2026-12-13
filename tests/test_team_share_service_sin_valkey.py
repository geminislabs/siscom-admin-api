"""`create_share` y `update_share` solo mutan el ORM y hacen `db.commit()` —
NEXUS-S3-05a T6.

Ni el servicio ni los endpoints de shares de `teams.py` hablan con Valkey ni
llaman a `revoke_*`: la revocación la hace el `after_commit` de
`session_revocation.py` con lo que anotó `before_flush` (inv-3f617d0b).

NEXUS-S3-05f: dentro de la transacción solo se inserta la fila en
`revocation_outbox`; el `after_commit` la reclama con `vaciar_pendientes`,
escribe `:revoked` y la borra.
Revocar un share es ponerle `status=revoked`; nunca `db.delete` sobre
`TeamShare` ni `TeamMember` (inv-aa3bb2c7).
"""

import ast
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import Team, TeamMember, TeamShare
from app.schemas.team import ShareStatus, TeamShareUpdate
from app.services import session_revocation
from app.services.team_share_service import TeamShareService
from app.utils.datetime import utcnow
from tests import test_session_revocation_after_commit_shares as _after_commit
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena
espia = _after_commit.espia

RAIZ = Path(__file__).resolve().parents[1] / "app"
SERVICIO = RAIZ / "services" / "team_share_service.py"
ENDPOINTS = RAIZ / "api" / "v1" / "endpoints" / "teams.py"
ENDPOINTS_DE_SHARES = {"create_share", "update_share", "list_shares"}

# Módulos que escriben o leen scopes en Valkey, o revocan sesiones.
MODULOS_PROHIBIDOS = (
    "scope_store",
    "session_revocation",
    "data_token_issuance",
    "valkey",
    "redis",
)


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


def _filas_outbox(db) -> int:
    return db.execute(
        select(func.count()).select_from(RevocationOutbox.__table__)
    ).scalar_one()


def _arbol(ruta: Path) -> ast.Module:
    return ast.parse(ruta.read_text(encoding="utf-8"))


def _nombre(llamada: ast.Call):
    f = llamada.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)


def _funciones(arbol: ast.AST, nombres=None):
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if nombres is None or nodo.name in nombres:
                yield nodo


def test_el_servicio_de_shares_no_importa_nada_de_valkey():
    for ruta in (SERVICIO, ENDPOINTS):
        for nodo in ast.walk(_arbol(ruta)):
            if isinstance(nodo, ast.ImportFrom):
                modulos = [nodo.module or ""]
            elif isinstance(nodo, ast.Import):
                modulos = [a.name for a in nodo.names]
            else:
                continue
            for modulo in modulos:
                assert not any(p in modulo.lower() for p in MODULOS_PROHIBIDOS), (
                    ruta.name,
                    modulo,
                )


def test_crear_y_editar_shares_no_llaman_a_revoke_ni_a_delete():
    """Ninguna función del servicio ni de los endpoints de shares llama a
    `revoke_*`, `mark_revoked`, `rewrite_shared_windows` ni `delete`."""
    prohibidas = {"mark_revoked", "rewrite_shared_windows", "delete"}
    objetivos = [
        (SERVICIO, None),
        (ENDPOINTS, ENDPOINTS_DE_SHARES),
    ]
    encontradas = []
    for ruta, nombres in objetivos:
        for funcion in _funciones(_arbol(ruta), nombres):
            for nodo in ast.walk(funcion):
                if not isinstance(nodo, ast.Call):
                    continue
                nombre = _nombre(nodo) or ""
                if nombre in prohibidas or nombre.startswith("revoke_"):
                    encontradas.append((ruta.name, funcion.name, nombre))
    assert encontradas == []


def test_update_share_hace_commit():
    """`update_share` y `create_share` terminan en `db.commit()`: es lo que
    dispara el `after_commit` que revoca."""
    for funcion in _funciones(_arbol(SERVICIO), {"create_share", "update_share"}):
        llamadas = {_nombre(n) for n in ast.walk(funcion) if isinstance(n, ast.Call)}
        assert "commit" in llamadas, funcion.name


@pytest.fixture
def contexto(db_session, escena, espia):
    """Team, share y miembro de quien comparte. La escena tiene fechas fijas;
    el share se lleva a 10 días desde hoy para que «acortar» y «alargar»
    signifiquen lo mismo pase el tiempo que pase."""
    share = escena["share"]
    db_session.refresh(share)
    share.expires_at = utcnow() + timedelta(days=10)
    db_session.commit()
    espia.revocadas.clear()
    espia.reescritas.clear()
    team = db_session.get(Team, share.team_id)
    actor_member = db_session.get(TeamMember, share.member_id)
    return team, share, actor_member


@pytest.fixture
def commit_vigilado(db_session, contexto, espia, monkeypatch):
    """Envuelve `db.commit` para comprobar que Valkey sigue intacto justo antes
    de confirmar: nada se revoca dentro de la transacción de negocio."""
    original = db_session.commit
    llamadas = []

    def commit():
        assert espia.revocadas == [] and espia.reescritas == []
        # Lo único que la transacción de negocio deja para Valkey es la fila
        # del outbox (NEXUS-S3-05f); se ve aquí, antes de confirmar.
        db_session.flush()
        llamadas.append(_filas_outbox(db_session))
        original()

    monkeypatch.setattr(db_session, "commit", commit)
    return llamadas


@pytest.mark.parametrize(
    "payload, motivo",
    [
        (TeamShareUpdate(status=ShareStatus.PAUSED), "paused"),
        (TeamShareUpdate(status=ShareStatus.REVOKED), "revoked"),
        (
            TeamShareUpdate(expires_at=utcnow() + timedelta(days=1)),
            "shortened",
        ),
    ],
    ids=["pausar", "revocar", "acortar"],
)
def test_update_share_revoca_solo_tras_el_commit(
    db_session, escena, contexto, espia, commit_vigilado, payload, motivo
):
    team, share, actor_member = contexto

    TeamShareService.update_share(
        db_session, team, share, payload, escena["sharer"], actor_member
    )

    assert len(commit_vigilado) == 1
    assert (
        commit_vigilado[0] == len(espia.revocadas) > 0
    ), "una fila del outbox por viewer revocado, insertada antes del commit"
    assert {m for _, _, m in espia.revocadas} == {motivo}
    assert espia.reescritas == []
    # El after_commit escribió en Valkey y borró sus filas.
    assert _filas_outbox(db_session) == 0


def test_alargar_con_update_share_reescribe_tras_el_commit(
    db_session, escena, contexto, espia, commit_vigilado
):
    team, share, actor_member = contexto

    TeamShareService.update_share(
        db_session,
        team,
        share,
        TeamShareUpdate(expires_at=utcnow() + timedelta(days=60)),
        escena["sharer"],
        actor_member,
    )

    # Alargar reescribe ventanas en el after_commit: no pasa por el outbox.
    assert commit_vigilado == [0]
    assert espia.revocadas == []
    assert espia.reescritas
    assert _filas_outbox(db_session) == 0


def test_revocar_deja_la_fila_con_status_revoked(db_session, escena, contexto):
    team, share, actor_member = contexto
    share_id = share.id

    TeamShareService.update_share(
        db_session,
        team,
        share,
        TeamShareUpdate(status=ShareStatus.REVOKED),
        escena["sharer"],
        actor_member,
    )

    db_session.expire_all()
    fila = db_session.get(TeamShare, share_id)
    assert fila is not None
    assert fila.status == ShareStatus.REVOKED.value
    assert db_session.get(TeamMember, fila.member_id) is not None
