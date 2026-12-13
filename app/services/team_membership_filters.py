"""Predicados únicos de membresía de team (NEXUS-S3-05b1).

Las membresías no se borran: se terminan poniendo `ended_at` y `ended_reason`.
Desde la migración 049 una fila de `team.members` puede ser historial, así que
toda lectura tiene que decir qué membresías cuenta. Hay exactamente dos
respuestas, y viven aquí para que nadie las reescriba a mano:

- `active_member_filter()`: membresía **vigente**, no terminada y no vencida.
  Lo usa todo lo que da acceso (ver ubicaciones, compartir, data token,
  `shareable-units`, roles del actor, conteo del último OWNER, `GET /members`).
- `not_ended_filter()`: membresía **no terminada**, vencida o no. Lo usan el
  PATCH de membresía y aceptar una invitación, que necesitan ver la fila
  vencida para terminarla o rechazarla.

Frontera: el instante exacto de vencimiento ya no es vigente
(`expires_at > now`), igual que `app.utils.datetime.is_within`.

Para SQL crudo (`text(...)`) se exponen los fragmentos equivalentes
`ACTIVE_MEMBER_SQL(alias)` y `NOT_ENDED_SQL(alias)`. El de vigencia usa el
parámetro ligado `:now`, que se pasa con `member_now_param()`.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import ColumnElement, and_, or_

from app.models.team import TeamMember
from app.utils.datetime import as_naive_utc, utcnow

_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _cols(model: Any) -> Any:
    """Soporta `TeamMember`, `aliased(TeamMember)` y `TeamMember.__table__`."""
    return getattr(model, "c", model)


def _ahora(now: Optional[datetime]) -> datetime:
    """`now` en UTC naive; `utcnow()` si no se da."""
    return as_naive_utc(now) if now is not None else utcnow()


def not_ended_filter(model: Any = TeamMember) -> ColumnElement[bool]:
    """Membresía no terminada: `ended_at IS NULL`."""
    return _cols(model).ended_at.is_(None)


def active_member_filter(
    model: Any = TeamMember, now: Optional[datetime] = None
) -> ColumnElement[bool]:
    """Membresía vigente: no terminada y (`expires_at` NULL o `> now`).

    `now` se interpreta en UTC (naive o aware). `members.expires_at` es
    `TIMESTAMPTZ`, así que se liga como instante UTC con zona: la comparación
    no depende del `TimeZone` de la sesión de PostgreSQL.
    """
    cols = _cols(model)
    instante = _ahora(now).replace(tzinfo=timezone.utc)
    return and_(
        not_ended_filter(model),
        or_(cols.expires_at.is_(None), cols.expires_at > instante),
    )


def _alias(alias: str) -> str:
    if not _ALIAS_RE.match(alias):
        raise ValueError(f"Alias SQL no válido: {alias!r}")
    return alias


def NOT_ENDED_SQL(alias: str = "tm") -> str:  # noqa: N802 - constante SQL
    """Fragmento SQL de `not_ended_filter()` para la tabla con alias `alias`."""
    a = _alias(alias)
    return f"({a}.ended_at IS NULL)"


def ACTIVE_MEMBER_SQL(alias: str = "tm") -> str:  # noqa: N802 - constante SQL
    """Fragmento SQL de `active_member_filter()`; requiere el parámetro `:now`.

    `:now` es UTC naive (`member_now_param()`); se convierte a instante con
    `AT TIME ZONE 'UTC'` para no depender del `TimeZone` de la sesión.
    """
    a = _alias(alias)
    return (
        f"({a}.ended_at IS NULL AND ({a}.expires_at IS NULL"
        f" OR {a}.expires_at > (CAST(:now AS timestamp) AT TIME ZONE 'UTC')))"
    )


def member_now_param(now: Optional[datetime] = None) -> dict[str, datetime]:
    """Parámetros ligados para `ACTIVE_MEMBER_SQL`: `{"now": <UTC naive>}`."""
    return {"now": _ahora(now)}
