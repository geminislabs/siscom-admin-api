"""La migración 049: membresías terminadas en vez de borradas (NEXUS-S3-05b1).

Se prueba sobre el esquema productivo + `alembic upgrade head` (alembic real,
no `create_all`), porque el harness normal construye desde la metadata y no
ejercita la migración. Cubre: upgrade y downgrade a head, los CHECK, el índice
único parcial, la FK `RESTRICT` de `team_shares.unit_id` y el downgrade que
aborta con historial o duplicados sin borrar filas.
"""

import os
import subprocess
import sys
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests import esquema_desechable as desechable

BASE = "siscom_test_membresias_esquema"
REVISION = "049_membresias_terminadas"
REVISION_ANTERIOR = "050_revocation_outbox"
MOTIVOS = ("removed", "left", "membership_expired", "team_purged", "user_removed")


@pytest.fixture(scope="module")
def engine():
    desechable.preparar(BASE, informar=False)
    eng = create_engine(desechable.url(BASE))
    yield eng
    eng.dispose()


def _alembic_con_salida(*args: str) -> subprocess.CompletedProcess:
    """Como `desechable.alembic`, pero devuelve la salida para leer el error."""
    entorno = {**os.environ, "DB_NAME": BASE}
    entorno.pop("DB_MIGRATION_USER", None)
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        env=entorno,
        cwd=str(desechable.RAIZ),
        capture_output=True,
        text=True,
    )


def _escenario(c) -> dict[str, UUID]:
    cuenta, org, usuario, team, unidad = (uuid4() for _ in range(5))
    c.execute(
        text("INSERT INTO accounts (id, account_name) VALUES (:id, 'Cuenta')"),
        {"id": str(cuenta)},
    )
    c.execute(
        text(
            "INSERT INTO organizations (id, account_id, name) VALUES (:id, :c, 'Org')"
        ),
        {"id": str(org), "c": str(cuenta)},
    )
    correo = f"{usuario.hex[:8]}@example.com"
    c.execute(
        text("""
            INSERT INTO users (id, email, default_organization_id, external_id)
            VALUES (:id, :correo, :org, :correo)
            """),
        {"id": str(usuario), "correo": correo, "org": str(org)},
    )
    c.execute(
        text("""
            INSERT INTO team.teams (id, account_id, name, type)
            VALUES (:id, :c, 'Team', 'FAMILY')
            """),
        {"id": str(team), "c": str(cuenta)},
    )
    c.execute(
        text("""
            INSERT INTO public.units (id, name, unit_ref, organization_id)
            VALUES (:id, 'Unidad', :ref, :org)
            """),
        {"id": str(unidad), "ref": str(uuid4()), "org": str(org)},
    )
    return {"usuario": usuario, "team": team, "unidad": unidad}


def _miembro(c, team: UUID, usuario: UUID, ended_at=None, reason=None) -> UUID:
    mid = uuid4()
    c.execute(
        text("""
            INSERT INTO team.members
                (id, team_id, user_id, role, ended_at, ended_reason)
            VALUES (:id, :t, :u, 'MEMBER', :ea, :er)
            """),
        {
            "id": str(mid),
            "t": str(team),
            "u": str(usuario),
            "ea": ended_at,
            "er": reason,
        },
    )
    return mid


def _hay(c, sql: str) -> bool:
    return bool(c.execute(text(sql)).scalar())


def _fk_unit_regla(c) -> str | None:
    return c.execute(text("""
            SELECT rc.delete_rule
              FROM information_schema.referential_constraints rc
             WHERE rc.constraint_schema = 'team'
               AND rc.constraint_name = 'fk_team_shares_unit'
            """)).scalar()


def test_la_049_cuelga_de_la_050_y_es_la_cabeza(engine):
    with engine.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == (
            REVISION
        )


def test_columnas_checks_indice_y_fk(engine):
    with engine.connect() as c:
        cols = dict(c.execute(text("""
                    SELECT column_name, data_type || ':' || is_nullable
                      FROM information_schema.columns
                     WHERE table_schema = 'team' AND table_name = 'members'
                       AND column_name IN ('ended_at', 'ended_reason')
                    """)).all())
        assert cols == {
            "ended_at": "timestamp without time zone:YES",
            "ended_reason": "text:YES",
        }
        for nombre in (
            "ck_team_members_ended_reason",
            "ck_team_members_ended_coherencia",
        ):
            assert _hay(
                c,
                "SELECT 1 FROM pg_constraint WHERE conname = '" + nombre + "'",
            ), nombre
        assert not _hay(
            c, "SELECT 1 FROM pg_constraint WHERE conname = 'uq_team_member'"
        )
        indice = c.execute(text("""
                SELECT indexdef FROM pg_indexes
                 WHERE schemaname = 'team' AND indexname = 'uq_team_members_active'
                """)).scalar()
        assert indice is not None
        assert "UNIQUE" in indice and "(team_id, user_id)" in indice
        assert "WHERE (ended_at IS NULL)" in indice
        assert _fk_unit_regla(c) == "RESTRICT"


@pytest.mark.parametrize("motivo", MOTIVOS)
def test_acepta_los_cinco_motivos_y_deja_reinvitar(engine, motivo):
    with engine.connect() as c:
        tx = c.begin()
        try:
            d = _escenario(c)
            _miembro(c, d["team"], d["usuario"], "2026-12-01 00:00:00", motivo)
            # Terminada la vieja, la misma persona puede tener una fila vigente.
            _miembro(c, d["team"], d["usuario"])
        finally:
            tx.rollback()


@pytest.mark.parametrize(
    "ended_at, motivo",
    [
        ("2026-12-01 00:00:00", "kicked"),  # motivo fuera de la lista
        ("2026-12-01 00:00:00", None),  # fecha sin motivo
        (None, "removed"),  # motivo sin fecha
    ],
)
def test_rechaza_motivos_invalidos_e_incoherencias(engine, ended_at, motivo):
    with engine.connect() as c:
        tx = c.begin()
        try:
            d = _escenario(c)
            with pytest.raises(IntegrityError, match="ck_team_members_ended"):
                _miembro(c, d["team"], d["usuario"], ended_at, motivo)
        finally:
            tx.rollback()


def test_dos_membresias_vigentes_del_mismo_par_chocan(engine):
    with engine.connect() as c:
        tx = c.begin()
        try:
            d = _escenario(c)
            _miembro(c, d["team"], d["usuario"])
            with pytest.raises(IntegrityError, match="uq_team_members_active"):
                _miembro(c, d["team"], d["usuario"])
        finally:
            tx.rollback()


def test_borrar_una_unidad_con_shares_falla(engine):
    with engine.connect() as c:
        tx = c.begin()
        try:
            d = _escenario(c)
            mid = _miembro(c, d["team"], d["usuario"])
            c.execute(
                text("""
                    INSERT INTO team.team_shares
                        (team_id, member_id, source_type, unit_id)
                    VALUES (:t, :m, 'vehicle', :u)
                    """),
                {"t": str(d["team"]), "m": str(mid), "u": str(d["unidad"])},
            )
            with pytest.raises(IntegrityError, match="fk_team_shares_unit"):
                c.execute(
                    text("DELETE FROM public.units WHERE id = :u"),
                    {"u": str(d["unidad"])},
                )
        finally:
            tx.rollback()


def test_downgrade_aborta_con_historial_y_no_borra_filas(engine):
    with engine.begin() as c:
        d = _escenario(c)
        _miembro(c, d["team"], d["usuario"], "2026-12-01 00:00:00", "left")
        _miembro(c, d["team"], d["usuario"])

    try:
        # alembic corre en un subproceso: el RuntimeError lo deja con código != 0
        # y el mensaje llega por stderr tal cual lo verá quien opere la migración.
        r = _alembic_con_salida("downgrade", REVISION_ANTERIOR)
        assert r.returncode != 0
        salida = r.stdout + r.stderr
        assert "RuntimeError" in salida
        assert "No se puede revertir la 049_membresias_terminadas." in salida
        assert "1 membresía(s) terminada(s)" in salida
        assert "1 par(es) (team_id, user_id) duplicado(s)" in salida
        assert f"({d['team']}, {d['usuario']})" in salida
        assert "La migración no borra historial" in salida
        with engine.connect() as c:
            assert c.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar() == (REVISION)
            filas = c.execute(
                text("SELECT count(*) FROM team.members WHERE team_id = :t"),
                {"t": str(d["team"])},
            ).scalar()
            assert filas == 2
    finally:
        # Limpieza de la base desechable para que el test siguiente pueda
        # revertir; no es un camino de la aplicación.
        with engine.begin() as c:
            c.execute(
                text("DELETE FROM team.members WHERE team_id = :t"),
                {"t": str(d["team"])},
            )


def test_el_mensaje_del_downgrade_lista_conteo_y_pares(engine):
    from importlib import import_module

    migracion = import_module("app.db.migrations.versions.049_membresias_terminadas")
    with engine.connect() as c:
        tx = c.begin()
        try:
            d = _escenario(c)
            _miembro(c, d["team"], d["usuario"], "2026-12-01 00:00:00", "removed")
            _miembro(c, d["team"], d["usuario"])
            with pytest.raises(RuntimeError) as exc:
                migracion.comprobar_que_se_puede_revertir(c)
        finally:
            tx.rollback()
    mensaje = str(exc.value)
    assert "1 membresía(s) terminada(s)" in mensaje
    assert f"({d['team']}, {d['usuario']})" in mensaje
    assert "uq_team_member" in mensaje


def test_downgrade_sin_historial_revierte_y_upgrade_repone(engine):
    assert desechable.alembic(BASE, "downgrade", REVISION_ANTERIOR) == 0
    with engine.connect() as c:
        assert _hay(c, "SELECT 1 FROM pg_constraint WHERE conname = 'uq_team_member'")
        assert not _hay(
            c, "SELECT 1 FROM pg_indexes WHERE indexname = 'uq_team_members_active'"
        )
        assert not _hay(
            c,
            """
                SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'team' AND table_name = 'members'
                   AND column_name IN ('ended_at', 'ended_reason')
                """,
        )
        assert _fk_unit_regla(c) == "CASCADE"

    assert desechable.alembic(BASE, "upgrade", "head") == 0
    with engine.connect() as c:
        assert _fk_unit_regla(c) == "RESTRICT"
        assert not _hay(
            c, "SELECT 1 FROM pg_constraint WHERE conname = 'uq_team_member'"
        )
