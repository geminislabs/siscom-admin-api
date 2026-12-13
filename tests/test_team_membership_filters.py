"""Tests unitarios de los predicados únicos de membresía (NEXUS-S3-05b1, T4).

Comprueba contra PostgreSQL real que `not_ended_filter`, `active_member_filter`,
`NOT_ENDED_SQL` y `ACTIVE_MEMBER_SQL` coinciden exactamente en todos los casos:
sin vencimiento, futura, frontera exacta `now == expires_at` (no vigente),
vencida, y los 5 motivos de terminación.
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import aliased

from app.models.team import MembershipEndReason, Team, TeamMember
from app.models.user import User
from app.services.team_membership_filters import (
    ACTIVE_MEMBER_SQL,
    NOT_ENDED_SQL,
    active_member_filter,
    member_now_param,
    not_ended_filter,
)
from app.utils.datetime import utcnow


def _nuevo_usuario(db_session, org_id: UUID) -> User:
    uid = uuid4()
    user = User(
        id=uid,
        default_organization_id=org_id,
        cognito_sub=f"sub-{uid.hex[:12]}",
        email=f"u-{uid.hex[:12]}@example.com",
        full_name="Miembro Test",
        is_master=False,
    )
    db_session.add(user)
    db_session.flush()
    return user


@pytest.fixture
def escenario_miembros(db_session, test_account_data, test_organization_data):
    """Un team con un abanico completo de membresías en el instante `ahora`.

    Devuelve `(team_id, ahora_naive, ids_por_caso)`:
    - `sin_caducidad`: no terminada, `expires_at IS NULL`
    - `futura`: no terminada, `expires_at = ahora + 1s`
    - `frontera`: no terminada, `expires_at == ahora` (ya NO vigente)
    - `vencida`: no terminada, `expires_at = ahora - 1s`
    - `terminada_<reason>` (5 filas): terminadas con `ended_at = ahora - 10s`
      y `expires_at` nulo o futuro (para asegurar que `ended_at` manda siempre).
    """
    ahora = datetime(2026, 6, 15, 18, 0, 0)
    ahora_utc = ahora.replace(tzinfo=timezone.utc)

    team = Team(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Team Filtros",
        type="FAMILY",
    )
    db_session.add(team)
    db_session.flush()

    def _agregar(
        *,
        expires_at: datetime | None = None,
        ended_at: datetime | None = None,
        ended_reason: str | None = None,
    ) -> UUID:
        u = _nuevo_usuario(db_session, test_organization_data.id)
        m = TeamMember(
            id=uuid4(),
            team_id=team.id,
            user_id=u.id,
            role="MEMBER",
            expires_at=expires_at,
            ended_at=ended_at,
            ended_reason=ended_reason,
        )
        db_session.add(m)
        db_session.flush()
        return m.id

    ids: dict[str, UUID] = {
        "sin_caducidad": _agregar(expires_at=None),
        "futura": _agregar(expires_at=ahora_utc + timedelta(seconds=1)),
        "frontera": _agregar(expires_at=ahora_utc),
        "vencida": _agregar(expires_at=ahora_utc - timedelta(seconds=1)),
    }
    for i, reason in enumerate(MembershipEndReason):
        ids[f"terminada_{reason.value}"] = _agregar(
            expires_at=None if i % 2 == 0 else ahora_utc + timedelta(days=5),
            ended_at=ahora - timedelta(seconds=10),
            ended_reason=reason.value,
        )

    db_session.commit()
    return team.id, ahora, ids


def test_not_ended_filter_excluye_solo_terminadas(db_session, escenario_miembros):
    team_id, _ahora, ids = escenario_miembros

    encontrados = {
        m.id
        for m in db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, not_ended_filter())
        .all()
    }

    assert encontrados == {
        ids["sin_caducidad"],
        ids["futura"],
        ids["frontera"],
        ids["vencida"],
    }


def test_active_member_filter_frontera_y_terminadas(db_session, escenario_miembros):
    """`now == expires_at` cuenta como NO vigente (`expires_at > now`)."""
    team_id, ahora, ids = escenario_miembros

    encontrados = {
        m.id
        for m in db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, active_member_filter(now=ahora))
        .all()
    }

    assert encontrados == {ids["sin_caducidad"], ids["futura"]}
    assert ids["frontera"] not in encontrados
    assert ids["vencida"] not in encontrados


def test_active_member_filter_acepta_now_aware_y_otro_huso(
    db_session, escenario_miembros
):
    team_id, ahora, ids = escenario_miembros
    huso_mx = timezone(timedelta(hours=-6))
    ahora_mx = ahora.replace(tzinfo=timezone.utc).astimezone(huso_mx)

    encontrados = {
        m.id
        for m in db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, active_member_filter(now=ahora_mx))
        .all()
    }

    assert encontrados == {ids["sin_caducidad"], ids["futura"]}


def test_active_member_filter_usa_utcnow_cuando_now_es_none(
    db_session, test_account_data, test_organization_data
):
    team = Team(
        id=uuid4(),
        account_id=test_account_data.id,
        name="Team Reloj Real",
        type="FAMILY",
    )
    db_session.add(team)
    db_session.flush()

    ahora = utcnow()
    m_viva = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=_nuevo_usuario(db_session, test_organization_data.id).id,
        role="MEMBER",
        expires_at=ahora + timedelta(minutes=5),
    )
    m_vencida = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=_nuevo_usuario(db_session, test_organization_data.id).id,
        role="MEMBER",
        expires_at=ahora - timedelta(minutes=5),
    )
    m_terminada = TeamMember(
        id=uuid4(),
        team_id=team.id,
        user_id=_nuevo_usuario(db_session, test_organization_data.id).id,
        role="MEMBER",
        expires_at=ahora + timedelta(minutes=5),
        ended_at=ahora - timedelta(seconds=1),
        ended_reason=MembershipEndReason.REMOVED.value,
    )
    db_session.add_all([m_viva, m_vencida, m_terminada])
    db_session.commit()

    encontrados = {
        m.id
        for m in db_session.query(TeamMember)
        .filter(TeamMember.team_id == team.id, active_member_filter())
        .all()
    }
    assert encontrados == {m_viva.id}


def test_predicados_soportan_aliased_y_core_table(db_session, escenario_miembros):
    team_id, ahora, ids = escenario_miembros

    alias = aliased(TeamMember)
    por_alias = {
        m.id
        for m in db_session.query(alias)
        .filter(alias.team_id == team_id, active_member_filter(model=alias, now=ahora))
        .all()
    }
    assert por_alias == {ids["sin_caducidad"], ids["futura"]}

    tabla = TeamMember.__table__
    por_tabla_activos = set(
        db_session.execute(
            select(tabla.c.id).where(
                tabla.c.team_id == team_id,
                active_member_filter(model=tabla, now=ahora),
            )
        ).scalars()
    )
    assert por_tabla_activos == {ids["sin_caducidad"], ids["futura"]}

    por_tabla_no_terminados = set(
        db_session.execute(
            select(tabla.c.id).where(
                tabla.c.team_id == team_id,
                not_ended_filter(model=tabla),
            )
        ).scalars()
    )
    assert por_tabla_no_terminados == {
        ids["sin_caducidad"],
        ids["futura"],
        ids["frontera"],
        ids["vencida"],
    }


def test_fragmentos_sql_equivalen_a_los_predicados(db_session, escenario_miembros):
    team_id, ahora, ids = escenario_miembros

    sql_not_ended = text(
        f"SELECT m.id FROM team.members m"
        f" WHERE m.team_id = :team_id AND {NOT_ENDED_SQL('m')}"
    )
    no_terminados = set(
        db_session.execute(sql_not_ended, {"team_id": team_id}).scalars()
    )
    assert no_terminados == {
        ids["sin_caducidad"],
        ids["futura"],
        ids["frontera"],
        ids["vencida"],
    }

    sql_active = text(
        f"SELECT tm.id FROM team.members tm"
        f" WHERE tm.team_id = :team_id AND {ACTIVE_MEMBER_SQL()}"
    )
    activos = set(
        db_session.execute(
            sql_active, {"team_id": team_id, **member_now_param(ahora)}
        ).scalars()
    )
    assert activos == {ids["sin_caducidad"], ids["futura"]}
    assert ids["frontera"] not in activos

    # También con `:now` pasado directamente como UTC naive (sin helper).
    activos_directo = set(
        db_session.execute(sql_active, {"team_id": team_id, "now": ahora}).scalars()
    )
    assert activos_directo == {ids["sin_caducidad"], ids["futura"]}


def test_no_depende_del_timezone_de_la_sesion_postgres(db_session, escenario_miembros):
    """Incluso en una sesión Postgres con TimeZone distinto de UTC, el límite
    exacto `now == expires_at` sigue siendo idéntico en ORM y en SQL crudo."""
    team_id, ahora, ids = escenario_miembros

    db_session.execute(text("SET LOCAL TIME ZONE 'America/Mexico_City'"))

    orm_ids = {
        m.id
        for m in db_session.query(TeamMember)
        .filter(TeamMember.team_id == team_id, active_member_filter(now=ahora))
        .all()
    }
    sql_ids = set(
        db_session.execute(
            text(
                f"SELECT tm.id FROM team.members tm"
                f" WHERE tm.team_id = :team_id AND {ACTIVE_MEMBER_SQL('tm')}"
            ),
            {"team_id": team_id, **member_now_param(ahora)},
        ).scalars()
    )

    esperados = {ids["sin_caducidad"], ids["futura"]}
    assert orm_ids == esperados
    assert sql_ids == esperados


def test_member_now_param_normaliza_a_utc_naive():
    p_default = member_now_param()
    assert set(p_default) == {"now"}
    assert p_default["now"].tzinfo is None

    huso_mx = timezone(timedelta(hours=-6))
    dt_mx = datetime(2026, 6, 15, 12, 0, 0, tzinfo=huso_mx)
    assert member_now_param(dt_mx) == {"now": datetime(2026, 6, 15, 18, 0, 0)}


@pytest.mark.parametrize(
    "alias_invalido",
    ["", " ", "1tm", "tm.x", "tm; DROP TABLE users", "a-b"],
)
def test_alias_sql_invalido_lanza_value_error(alias_invalido):
    with pytest.raises(ValueError):
        NOT_ENDED_SQL(alias_invalido)
    with pytest.raises(ValueError):
        ACTIVE_MEMBER_SQL(alias_invalido)
