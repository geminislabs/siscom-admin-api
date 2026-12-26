"""Referencias de la unidad compartida en `TeamShareOut` (NEXUS-S3-BLK-01).

Decisión DEC-5EEBDF. Este servicio NO decide quién ve qué: solo dice cuál de
las referencias que el usuario **ya** recibe en su data token corresponde a
cada share.

REGLA ÚNICA
===========
Los cuatro campos (`unit_ref`, `device_ref`, `unit_name`, `plate`) se llenan
para un share solo si:

- es `vehicle` e `is_effective` (la misma función que pinta `is_effective` en
  la respuesta), y
- su unidad está en `accessible_refs(db, subject_for_user(user), now=...)`
  — exactamente el sujeto y la función con que se emite el data token
  (`auth.py`, `data_token_issuance.py`) — con `internal_id == str(unit_id)`.
  `device_ref` además debe estar en `refs.devices`; si no, va `None`.

Aquí no se vuelve a evaluar vigencia, membresía, marca, owner ni `deleted_at`:
esas condiciones viven solo en el alcance. Si cambia la regla del token, este
servicio cambia con ella. Invariante: lo que devuelve ⊆ lo que concede el data
token del mismo usuario en el mismo instante.

COSTE
=====
Una evaluación del alcance por petición (no por share) y una consulta para
nombre, placa, `unit_ref` y GPS actual de las unidades candidatas. Solo
lectura: sin commit, Kafka ni Valkey.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Tuple
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.unit_profile import UnitProfile
from app.models.user import User
from app.models.vehicle_profile import VehicleProfile
from app.schemas.team import ShareSourceType
from app.services.access_control import accessible_refs, subject_for_user
from app.services.team_share_service import is_effective


@dataclass(frozen=True)
class ShareRefs:
    """Lo que `TeamShareOut` añade a un share. `device_ref` puede ser `None`
    aunque los otros tres estén llenos (unidad sin GPS, o GPS fuera del
    alcance)."""

    unit_ref: UUID
    device_ref: Optional[UUID]
    unit_name: Optional[str]
    plate: Optional[str]


ShareRow = Tuple[Team, TeamShare, TeamMember]


def _naive_utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now
    return now.astimezone(timezone.utc).replace(tzinfo=None)


def _aware_utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _unit_rows(db: Session, unit_ids: list[UUID]):
    """Una sola consulta: unidad, placa y GPS asignado hoy (el más reciente)."""
    # El GPS de hoy: entre las asignaciones abiertas, la de `assigned_at` más
    # reciente (desempate estable por `device_id`).
    orden = (
        func.row_number()
        .over(
            partition_by=UnitDevice.unit_id,
            order_by=(UnitDevice.assigned_at.desc(), UnitDevice.device_id),
        )
        .label("orden")
    )
    abiertas = (
        db.query(
            UnitDevice.unit_id.label("unit_id"),
            Device.device_ref.label("device_ref"),
            orden,
        )
        .join(Device, Device.device_id == UnitDevice.device_id)
        .filter(
            UnitDevice.unit_id.in_(unit_ids),
            UnitDevice.unassigned_at.is_(None),
        )
        .subquery()
    )
    gps_actual = (
        db.query(abiertas.c.unit_id, abiertas.c.device_ref)
        .filter(abiertas.c.orden == 1)
        .subquery()
    )
    return (
        db.query(
            Unit.id,
            Unit.unit_ref,
            Unit.name,
            VehicleProfile.plate,
            gps_actual.c.device_ref,
        )
        .outerjoin(UnitProfile, UnitProfile.unit_id == Unit.id)
        .outerjoin(VehicleProfile, VehicleProfile.unit_id == UnitProfile.unit_id)
        .outerjoin(gps_actual, gps_actual.c.unit_id == Unit.id)
        .filter(Unit.id.in_(unit_ids))
        .all()
    )


def resolve_share_refs(
    db: Session,
    user: User,
    shares: Iterable[ShareRow],
    now: datetime,
) -> Dict[UUID, ShareRefs]:
    """Referencias por `share.id` para los shares que el `user` puede ubicar.

    `shares` son tripletas `(team, share, member)`, las mismas que usa
    `is_effective`. `now` es el instante único de la petición (aware o naive
    UTC): con él se evalúa `is_effective` (naive) y el alcance (aware), igual
    que al emitir el data token.

    Un share que no aparece en el resultado lleva los cuatro campos en `None`.
    """
    now_naive = _naive_utc(now)
    candidatos: Dict[UUID, UUID] = {
        share.id: share.unit_id
        for team, share, member in shares
        if share.source_type == ShareSourceType.VEHICLE.value
        and share.unit_id is not None
        and is_effective(team, member, share, now_naive)
    }
    if not candidatos:
        return {}

    refs = accessible_refs(db, subject_for_user(user), now=_aware_utc(now))
    if not refs.units:
        return {}

    por_unidad: Dict[UUID, ShareRefs] = {}
    for unit_id, unit_ref, name, plate, device_ref in _unit_rows(
        db, sorted(set(candidatos.values()), key=str)
    ):
        grant = refs.units.get(unit_ref)
        if grant is None or grant.internal_id != str(unit_id):
            continue
        por_unidad[unit_id] = ShareRefs(
            unit_ref=unit_ref,
            device_ref=device_ref if device_ref in refs.devices else None,
            unit_name=name,
            plate=plate,
        )

    return {
        share_id: por_unidad[unit_id]
        for share_id, unit_id in candidatos.items()
        if unit_id in por_unidad
    }
