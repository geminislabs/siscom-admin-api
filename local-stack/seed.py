"""Siembra determinista del stack local de Teams (NEXUS-S3-01).

Corre dentro de la imagen de admin-api (`docker compose run --rm seed`), con el
mismo entorno que la API. Es idempotente: cada fila tiene un id fijo derivado
de su nombre, y repetirla deja la base y Cognito igual que la primera vez.

Escenario
---------

    Cuenta «Teams Local»                      Cuenta «Ajena»
    ├── Org A — A (owner), C (member)         └── Org D — D (owner)
    │     └── Unidad A ← equipo 860000000000001     └── Unidad D ← …004
    └── Org B — B (owner)
          └── Unidad B ← equipo 860000000000002

- A y B están en la **misma cuenta** y en organizaciones distintas: es el caso
  que un team resuelve (require_same_account deja invitarlos).
- C es miembro de la Org A **sin concesiones**: no ve ninguna unidad.
- D es de **otra cuenta**: el caso de aislamiento.

Cada unidad con equipo tiene su última posición en
`communications_current_state`, que es lo que lee siscom-api.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID, uuid5

import boto3
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, text

from app.core.config import settings

# Namespace propio: los ids salen siempre iguales y no chocan con nada real.
NS = UUID("6f1c2a3e-5b7d-4e8f-9a0b-1c2d3e4f5a6b")


def sid(kind: str, key: str) -> UUID:
    return uuid5(NS, f"teams-local:{kind}:{key}")


PASSWORD = os.getenv("TEAMS_SEED_PASSWORD", "TeamsLocal1!")
# Instante fijo: la siembra no depende del reloj.
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
FIX = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Seat:
    key: str
    email: str
    full_name: str
    org: str
    role: str
    imei: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None


ACCOUNTS = {"teams": "Teams Local", "ajena": "Ajena"}
ORGS = {"A": ("teams", "Org A"), "B": ("teams", "Org B"), "D": ("ajena", "Org D")}
SEATS = [
    Seat(
        "A",
        "a@teams.example.com",
        "Usuario A",
        "A",
        "owner",
        "860000000000001",
        19.4326,
        -99.1332,
    ),
    Seat(
        "B",
        "b@teams.example.com",
        "Usuario B",
        "B",
        "owner",
        "860000000000002",
        20.6597,
        -103.3496,
    ),
    Seat("C", "c@teams.example.com", "Usuario C", "A", "member"),
    Seat(
        "D",
        "d@teams.example.com",
        "Usuario D",
        "D",
        "owner",
        "860000000000004",
        25.6866,
        -100.3161,
    ),
]


def cognito():
    return boto3.client(
        "cognito-idp",
        endpoint_url=settings.COGNITO_ENDPOINT,
        region_name=settings.COGNITO_REGION,
    )


def seed_cognito(client, seat: Seat) -> str:
    """Crea el usuario con `sub` fijo y contraseña permanente. Devuelve el sub."""
    sub = str(sid("sub", seat.key))
    try:
        client.admin_create_user(
            UserPoolId=settings.COGNITO_USER_POOL_ID,
            Username=seat.email,
            MessageAction="SUPPRESS",
            # cognito-local respeta un `sub` explícito: así el sub es estable
            # aunque se recree el volumen de Cognito.
            UserAttributes=[
                {"Name": "sub", "Value": sub},
                {"Name": "email", "Value": seat.email},
                {"Name": "email_verified", "Value": "true"},
                {"Name": "name", "Value": seat.full_name},
            ],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UsernameExistsException":
            raise
    client.admin_set_user_password(
        UserPoolId=settings.COGNITO_USER_POOL_ID,
        Username=seat.email,
        Password=PASSWORD,
        Permanent=True,
    )
    return sub


def upsert(conn, sql: str, **params) -> None:
    conn.execute(text(sql), params)


def seed_db(conn, subs: dict[str, str]) -> None:
    for key, name in ACCOUNTS.items():
        upsert(
            conn,
            """INSERT INTO accounts (id, account_name, status, created_at, updated_at)
               VALUES (:id, :name, 'ACTIVE', :t0, :t0)
               ON CONFLICT (id) DO UPDATE SET account_name = EXCLUDED.account_name,
                                              status = 'ACTIVE'""",
            id=sid("account", key),
            name=name,
            t0=T0,
        )

    for key, (account, name) in ORGS.items():
        upsert(
            conn,
            """INSERT INTO organizations (id, account_id, name, status)
               VALUES (:id, :account, :name, 'ACTIVE')
               ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, status = 'ACTIVE'""",
            id=sid("org", key),
            account=sid("account", account),
            name=name,
        )

    for seat in SEATS:
        user_id = sid("user", seat.key)
        org_id = sid("org", seat.org)
        # external_id = sub: es el handle con el que admin-api autentica
        # (USERNAME de InitiateAuth). Con UsernameAttributes=email el username
        # de cognito-local es el sub.
        upsert(
            conn,
            """INSERT INTO users (id, cognito_sub, email, full_name, is_master,
                                  email_verified, default_organization_id,
                                  external_id, identity_provider, status,
                                  created_at, updated_at)
               VALUES (:id, :sub, :email, :name, :master, true, :org, :sub,
                       'cognito', 'ACTIVE', :t0, :t0)
               ON CONFLICT (id) DO UPDATE SET
                 cognito_sub = EXCLUDED.cognito_sub,
                 external_id = EXCLUDED.external_id,
                 email = EXCLUDED.email,
                 full_name = EXCLUDED.full_name,
                 email_verified = true,
                 default_organization_id = EXCLUDED.default_organization_id,
                 status = 'ACTIVE'""",
            id=user_id,
            sub=subs[seat.key],
            email=seat.email,
            name=seat.full_name,
            master=seat.role == "owner",
            org=org_id,
            t0=T0,
        )
        upsert(
            conn,
            """INSERT INTO organization_users (id, organization_id, user_id, role,
                                               status, created_at)
               VALUES (:id, :org, :user, :role, 'ACTIVE', :t0)
               ON CONFLICT (organization_id, user_id) DO UPDATE
                 SET role = EXCLUDED.role, status = 'ACTIVE'""",
            id=sid("membership", seat.key),
            org=org_id,
            user=user_id,
            role=seat.role,
            t0=T0,
        )

        if not seat.imei:
            continue

        unit_id = sid("unit", seat.key)
        upsert(
            conn,
            """INSERT INTO units (id, name, organization_id, unit_ref)
               VALUES (:id, :name, :org, :ref)
               ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name,
                                              deleted_at = NULL""",
            id=unit_id,
            name=f"Unidad {seat.key}",
            org=org_id,
            ref=sid("unit_ref", seat.key),
        )
        upsert(
            conn,
            """INSERT INTO devices (device_id, brand, model, status, organization_id,
                                    device_ref, last_assignment_at, created_at,
                                    updated_at)
               VALUES (:imei, 'suntech', 'ST300', 'asignado', :org, :ref, :t0,
                       :t0, :t0)
               ON CONFLICT (device_id) DO UPDATE SET status = 'asignado',
                                                     organization_id = EXCLUDED.organization_id""",
            imei=seat.imei,
            org=org_id,
            ref=sid("device_ref", seat.key),
            t0=T0,
        )
        upsert(
            conn,
            # is_active es columna generada (unassigned_at IS NULL).
            """INSERT INTO unit_devices (id, unit_id, device_id, assigned_at,
                                         unassigned_at)
               VALUES (:id, :unit, :imei, :t0, NULL)
               ON CONFLICT (unit_id, device_id) DO UPDATE
                 SET unassigned_at = NULL""",
            id=sid("unit_device", seat.key),
            unit=unit_id,
            imei=seat.imei,
            t0=T0,
        )
        upsert(
            conn,
            """INSERT INTO communications_current_state
                 (device_id, uuid, msg_class, latitude, longitude, speed, course,
                  satellites, fix_status, gps_datetime, gps_epoch, received_at,
                  received_epoch, created_at)
               VALUES (:imei, :uuid, 'STATUS', :lat, :lon, 0, 0, 9, '1', :fix,
                       :epoch, :fix, :epoch, :fix)
               ON CONFLICT (device_id, msg_class) DO UPDATE SET
                 latitude = EXCLUDED.latitude, longitude = EXCLUDED.longitude,
                 gps_datetime = EXCLUDED.gps_datetime,
                 received_at = EXCLUDED.received_at""",
            imei=seat.imei,
            uuid=str(sid("comm", seat.key)),
            lat=seat.lat,
            lon=seat.lon,
            fix=FIX.replace(tzinfo=None),
            epoch=int(FIX.timestamp()),
        )


def main() -> int:
    client = cognito()
    subs = {seat.key: seed_cognito(client, seat) for seat in SEATS}

    url = (
        f"postgresql+psycopg2://{settings.DB_USER}:{settings.DB_PASSWORD}"
        f"@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}"
    )
    engine = create_engine(url)
    with engine.begin() as conn:
        seed_db(conn, subs)
    engine.dispose()

    for seat in SEATS:
        unidad = f"unidad {seat.key} device_ref={sid('device_ref', seat.key)}"
        print(
            f"seed: {seat.key} {seat.email} ({seat.role} de Org {seat.org})"
            + (f" — {unidad}" if seat.imei else " — sin unidades")
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
