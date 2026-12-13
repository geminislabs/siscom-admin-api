"""Pérdida del derecho a compartir en `before_flush` — NEXUS-S3-05b3 T2.

`_anotar_shares` detecta, después de su bucle sobre `session.dirty`, los
`TeamShare` de vehículo cuyo sharer pasa de tener derecho
(`_derecho_a_compartir`) a no tenerlo por:

a. la unidad se borra (`deleted_at` NULL → fecha) o cambia de organización;
b. su membresía en la organización deja de ser owner, deja de estar ACTIVE o
   cambia de organización/usuario;
c. su membresía se borra.

En el mismo flush los marca `revoked` (por el ORM, nunca `DELETE`), los anota
en `session.info` y encola una fila de `revocation_outbox` por viewer con
`reason='unit_right_lost'`. Nada se escribe en Valkey antes del commit.
"""

from uuid import uuid4

import pytest
from sqlalchemy import event, select

from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.revocation_outbox import RevocationOutbox
from app.models.team import TeamShare
from app.services import session_revocation
from app.services.session_revocation import (
    _OUTBOX_IDS,
    _OUTBOX_POR_SHARE,
    _SHARES_REVOCAR,
    _USUARIOS,
)
from app.utils.datetime import utcnow
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena
MOTIVO = "unit_right_lost"


class StoreEspia:
    def __init__(self):
        self.llamadas = []

    def __getattr__(self, nombre):
        def _registrar(*args, **kwargs):
            self.llamadas.append(nombre)
            return []

        return _registrar


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def espia():
    store = StoreEspia()
    session_revocation.usar_store(lambda: store)
    yield store
    session_revocation.usar_store(None)


@pytest.fixture
def derecho(db_session, escena, test_account_data):
    """La escena de viewers —que ya trae al sharer owner ACTIVE de la
    organización de la unidad— y otra organización de la misma cuenta, sin el
    sharer."""
    db = db_session
    unidad = escena["unidad"]
    membresia = escena["membresia_sharer"]
    otra_org = Organization(
        id=uuid4(), account_id=test_account_data.id, name="Otra", status="ACTIVE"
    )
    db.add(otra_org)
    db.commit()
    for obj in (membresia, unidad, escena["share"]):
        db.refresh(obj)
    for clave in (_USUARIOS, _SHARES_REVOCAR, _OUTBOX_IDS, _OUTBOX_POR_SHARE):
        db.info.pop(clave, None)
    return {**escena, "membresia": membresia, "otra_org": otra_org}


def _estado_share(db, share_id):
    return db.execute(
        select(TeamShare.__table__.c.status).where(TeamShare.__table__.c.id == share_id)
    ).scalar_one()


def _filas_outbox(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _assert_revocado(db, esc):
    clave = (esc["team"].id, esc["m_sharer"].id, MOTIVO)
    assert clave in db.info.get(_SHARES_REVOCAR, set())
    # La fila sigue: revocada por estado, nunca borrada (inv-aa3bb2c7).
    assert _estado_share(db, esc["share"].id) == "revoked"
    filas = _filas_outbox(db)
    viewers = {f.viewer_user_id for f in filas}
    # Los demás miembros del team (también el vencido), nunca quien comparte
    # ni nadie de otra marca (inv-92f86dc3).
    assert viewers == {esc["viewer"].id, esc["vencido"].id}
    assert esc["ajeno"].id not in viewers
    assert all(f.reason == MOTIVO and f.scope_ref is None for f in filas)
    assert sorted(db.info[_OUTBOX_POR_SHARE][clave], key=str) == sorted(
        (f.id for f in filas), key=str
    )


def _assert_intacto(db, esc):
    assert _estado_share(db, esc["share"].id) == "active"
    assert _filas_outbox(db) == []
    assert not any(
        motivo == MOTIVO for *_, motivo in db.info.get(_SHARES_REVOCAR, set())
    )


# ---------------------------------------------------------------------------
# a. La unidad
# ---------------------------------------------------------------------------


def test_borrar_unidad_revoca_el_share(db_session, derecho, espia):
    derecho["unidad"].deleted_at = utcnow()
    db_session.flush()

    _assert_revocado(db_session, derecho)
    # Nada en Valkey antes del commit (inv-3f617d0b).
    assert espia.llamadas == []


def test_reasignar_unidad_a_org_sin_el_sharer_revoca(db_session, derecho, espia):
    derecho["unidad"].organization_id = derecho["otra_org"].id
    db_session.flush()

    _assert_revocado(db_session, derecho)
    assert espia.llamadas == []


def test_reasignar_a_org_donde_tambien_es_owner_no_revoca(db_session, derecho):
    db_session.add(
        OrganizationUser(
            organization_id=derecho["otra_org"].id,
            user_id=derecho["sharer"].id,
            role=OrganizationRole.OWNER.value,
        )
    )
    db_session.flush()
    derecho["unidad"].organization_id = derecho["otra_org"].id
    db_session.flush()

    _assert_intacto(db_session, derecho)


def test_reasignar_y_hacerse_owner_en_el_mismo_flush_no_revoca(db_session, derecho):
    # El estado «después» mira también las membresías nuevas de la sesión.
    db_session.add(
        OrganizationUser(
            organization_id=derecho["otra_org"].id,
            user_id=derecho["sharer"].id,
            role=OrganizationRole.OWNER.value,
        )
    )
    derecho["unidad"].organization_id = derecho["otra_org"].id
    db_session.flush()

    _assert_intacto(db_session, derecho)


def test_restaurar_unidad_borrada_no_revoca(db_session, derecho):
    derecho["unidad"].deleted_at = utcnow()
    db_session.commit()
    db_session.info.pop(_SHARES_REVOCAR, None)
    db_session.execute(RevocationOutbox.__table__.delete())

    db_session.refresh(derecho["unidad"])
    derecho["unidad"].deleted_at = None
    db_session.flush()

    assert _filas_outbox(db_session) == []
    # `revoked` es terminal: restaurar la unidad no lo revive.
    assert _estado_share(db_session, derecho["share"].id) == "revoked"


# ---------------------------------------------------------------------------
# b. La membresía cambia
# ---------------------------------------------------------------------------


def test_owner_pasa_a_member_revoca(db_session, derecho, espia):
    derecho["membresia"].role = OrganizationRole.MEMBER.value
    db_session.flush()

    _assert_revocado(db_session, derecho)
    assert espia.llamadas == []


def test_membresia_inactiva_revoca(db_session, derecho):
    derecho["membresia"].status = MembershipStatus.INACTIVE.value
    db_session.flush()

    _assert_revocado(db_session, derecho)


def test_membresia_cambia_de_organizacion_revoca(db_session, derecho):
    derecho["membresia"].organization_id = derecho["otra_org"].id
    db_session.flush()

    _assert_revocado(db_session, derecho)


def test_cambio_de_rol_que_sigue_siendo_owner_no_revoca(db_session, derecho):
    # Tocar el status sin dejar ACTIVE no quita el derecho.
    derecho["membresia"].status = MembershipStatus.ACTIVE.value
    derecho["membresia"].role = OrganizationRole.OWNER
    db_session.flush()

    _assert_intacto(db_session, derecho)


def test_rol_anterior_desconocido_cuenta_como_que_estrecha(db_session, derecho):
    # Atributo expirado al asignarlo: el valor anterior no se conoce y se
    # trata como «tenía derecho»; el nuevo (member) no lo da.
    db_session.expire(derecho["membresia"], ["role"])
    derecho["membresia"].role = OrganizationRole.MEMBER.value
    db_session.flush()

    _assert_revocado(db_session, derecho)


# ---------------------------------------------------------------------------
# c. La membresía se borra
# ---------------------------------------------------------------------------


def test_borrar_membresia_revoca(db_session, derecho, espia):
    db_session.delete(derecho["membresia"])
    db_session.flush()

    _assert_revocado(db_session, derecho)
    assert espia.llamadas == []


# ---------------------------------------------------------------------------
# Lo que no debe pasar
# ---------------------------------------------------------------------------


def test_share_ya_revocado_no_se_toca(db_session, derecho):
    derecho["share"].status = "revoked"
    db_session.commit()
    db_session.execute(RevocationOutbox.__table__.delete())
    db_session.info.pop(_SHARES_REVOCAR, None)

    derecho["unidad"].deleted_at = utcnow()
    db_session.flush()

    assert _filas_outbox(db_session) == []
    assert _SHARES_REVOCAR not in db_session.info or not any(
        m == MOTIVO for *_, m in db_session.info[_SHARES_REVOCAR]
    )


def test_pausar_y_borrar_unidad_en_el_mismo_flush_no_duplica(db_session, derecho):
    derecho["share"].status = "paused"
    derecho["unidad"].deleted_at = utcnow()
    db_session.flush()

    revocar = db_session.info[_SHARES_REVOCAR]
    par = (derecho["team"].id, derecho["m_sharer"].id)
    assert (*par, "paused") in revocar
    assert (*par, MOTIVO) not in revocar
    filas = _filas_outbox(db_session)
    assert {f.reason for f in filas} == {"paused"}
    assert len(filas) == 2
    # Aun así el share queda revocado: no revive si el sharer recupera el
    # derecho.
    assert _estado_share(db_session, derecho["share"].id) == "revoked"


def test_sin_cambios_relevantes_no_consulta_shares(db_session, derecho):
    sentencias = []
    conn = db_session.connection()

    def _capturar(_conn, _cursor, statement, *_args):
        sentencias.append(statement)

    event.listen(conn, "before_cursor_execute", _capturar)
    try:
        derecho["unidad"].name = "Otro nombre"
        derecho["membresia"].created_at = utcnow()
        db_session.flush()
    finally:
        event.remove(conn, "before_cursor_execute", _capturar)

    assert sentencias, "el flush debió escribir algo"
    assert not any("team_shares" in s for s in sentencias)
    assert not any(s.lstrip().upper().startswith("SELECT") for s in sentencias)
    _assert_intacto(db_session, derecho)


def test_rollback_descarta_revocacion(db_session, derecho, espia):
    share_id = derecho["share"].id
    derecho["unidad"].deleted_at = utcnow()
    db_session.flush()
    assert _estado_share(db_session, share_id) == "revoked"

    db_session.rollback()

    assert _estado_share(db_session, share_id) == "active"
    assert _filas_outbox(db_session) == []
    assert _SHARES_REVOCAR not in db_session.info
    assert espia.llamadas == []
