# NEXUS-S3-05b1 · T12 — informe de evidencia para QA

Las membresías se terminan, no se borran (`049_membresias_terminadas` y predicados
únicos de miembros) sobre `sprint-4`.

- Rama: `story/nexus-s3-05b1-las-membresias-se`
- Base: `49a2b10` (`sprint-4`)
- Punta evaluada: `fcd67b0` (T1–T11; el commit de este informe solo agrega este archivo)
- Fecha: 2026-12-13
- Entorno: únicamente instancias locales de PostgreSQL (`localhost:55432`,
  `localhost:5432` y `127.0.0.1:55440`) y base desechable `siscom_drift` de
  `scripts/verificar-deriva.py`. Nada apunta a producción ni a la VPN `10.8.0.1`
  (`inv-52bcff8f`).

## 1. Nota de migración (`python scripts/nota-de-migracion.py v1.69.0 --md`)

Salida literal contra el último tag de producción (`v1.69.0`):

````markdown
**Migraciones**

- `048_team_shares_y_vigencias`
- `050_revocation_outbox`
- `049_membresias_terminadas`

Cabeza: `047_politica_de_versiones` → `049_membresias_terminadas`

**Rollback**

1. **Casi siempre basta revertir la imagen.** Las migraciones son
   aditivas (expand/contract), así que el código anterior convive con
   el esquema nuevo: ignora lo que no conoce. El despliegue ya revierte
   la imagen solo si el contenedor no levanta.

2. **Solo si hace falta revertir también el esquema** — y antes de
   desplegar el tag viejo, porque el archivo de la migración vive en la
   imagen nueva:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 047_politica_de_versiones
   ```

   Sin este paso, desplegar un tag anterior falla con
   `Can't locate revision identified by '049_membresias_terminadas'`.

   ⚠️ El downgrade **borra** lo que la migración creó. Es seguro poco
   después de liberar; deja de serlo en cuanto entre dato nuevo.
````

Contra `sprint-4` (`python scripts/nota-de-migracion.py sprint-4 --md`), la única
migración nueva de esta historia es `049_membresias_terminadas`
(`Cabeza: 050_revocation_outbox → 049_membresias_terminadas`, `alembic downgrade 050_revocation_outbox`).

### Aclaraciones operativas de la migración `049_membresias_terminadas`

- **Orden de aplicación `048 → 050 → 049` (decisión del Architect, opción A):**
  `049_membresias_terminadas` conserva el número `049` y declara
  `down_revision = "050_revocation_outbox"`. No se edita la `050` ni hace falta
  reiniciar bases ya migradas a la `050`; Alembic aplica la cadena en orden real
  **`048 → 050 → 049`** (documentado también en el encabezado de
  `app/db/migrations/versions/049_membresias_terminadas.py`).
- **El historial ya borrado no se recupera:** la migración `049` **no recupera el
  historial ya borrado por los `DELETE` anteriores** (ni las filas de `team.members`
  eliminadas antes de su despliegue ni los `team.team_shares` eliminados en cascada).
  El historial ARCO comienza a conservarse a partir de la aplicación de esta migración
  y del código de `NEXUS-S3-05b1`.
- **Seguridad del downgrade:** el `downgrade` de `049_membresias_terminadas` nunca
  borra filas. Antes de alterar el esquema aborta con `RuntimeError` si existe
  cualquier fila con `ended_at IS NOT NULL` (para no devolver acceso a ex-miembros)
  o pares `(team_id, user_id)` duplicados, informando el conteo exacto y los pares
  conflictivos.

## 2. Conteo de filas en `team.members` (bases locales)

Consultas ejecutadas exclusivamente contra instancias locales (nunca producción ni
la VPN `10.8.0.1`):

```text
$ PGPASSWORD=postgres psql -h localhost -p 55432 -U postgres -d siscom_test -c "SELECT count(*) FROM team.members;"
 count
-------
     0
(1 row)

$ psql -h localhost -p 5432 -d siscom_test -c "SELECT count(*) FROM team.members;"
 count
-------
     0
(1 row)

$ PGPASSWORD=siscom psql -h 127.0.0.1 -p 55440 -U siscom -d siscom_teams -c "SELECT count(*) FROM team.members;"
 count
-------
     0
(1 row)
```

| Base consultada | Host / Puerto | Naturaleza | `count(*)` en `team.members` |
| --------------- | ------------- | ---------- | ---------------------------- |
| `siscom_test` | `localhost:55432` | Base de tests del harness (`tests/bootstrap_env.py`, desechable/reiniciada por la suite) | `0` |
| `siscom_test` | `localhost:5432` | Base de tests local (PostgreSQL de Homebrew) | `0` |
| `siscom_teams` | `127.0.0.1:55440` | Base del stack local (`local-stack/compose.yaml`) | `0` |

## 3. Verificación con `rg`: sin `DELETE` físico de `public.units`

Ejecutado con `ripgrep 14.1.1` sobre `siscom-admin-api` (`app/`) y sobre
`/Users/jesus/code/gac-api` en **solo lectura**, con el patrón exacto del Architect
y con el patrón amplio de T12.

### 3.1 Patrón del Architect

```text
$ rg -n -i -e 'DELETE\s+FROM\s+(public\.)?units\b' -e '\.delete\(\s*unit' app/
(salida vacía, rc=1)

$ rg -n -i -e 'DELETE\s+FROM\s+(public\.)?units\b' -e '\.delete\(\s*unit' /Users/jesus/code/gac-api/app/
(salida vacía, rc=1)

$ rg -n -i -e 'DELETE\s+FROM\s+(public\.)?units\b' -e '\.delete\(\s*unit' /Users/jesus/code/gac-api
(salida vacía, rc=1)
```

### 3.2 Patrón amplio de T12

```text
$ rg -n -i "delete.*\bunits?\b|db\.delete\(.*unit|session\.delete\(.*unit" app/
app/api/v1/endpoints/alert_rules.py
486:@router.delete("/{rule_id}/units", response_model=AlertRuleUnitsOut)

app/core/i18n.py
536:        "en": "Only master users can delete units",
540:        "en": "Cannot delete unit because it has {count} active assigned device(s)",

app/db/migrations/versions/008_add_deleted_at_to_units.py
1:"""Add deleted_at to units
21:    """Add deleted_at column to units table for soft delete"""
26:    # Add index for efficient filtering of non-deleted units
36:    """Remove deleted_at column from units table"""
37:    op.drop_index("idx_units_deleted_at", table_name="units")

app/api/v1/endpoints/units.py
428:        deleted_at=unit.deleted_at,
534:        "deleted_at": unit.deleted_at.isoformat(),
(rc=0)

$ rg -n -i "delete.*\bunits?\b|db\.delete\(.*unit|session\.delete\(.*unit" /Users/jesus/code/gac-api/app/
(salida vacía, rc=1)
```

Todas las coincidencias del patrón amplio en `siscom-admin-api` son no destructivas:
- `app/api/v1/endpoints/alert_rules.py:486`: endpoint HTTP `DELETE /{rule_id}/units` que desasocia unidades de una regla de alerta (no toca `public.units`).
- `app/core/i18n.py:536,540`: textos de error traducidos del endpoint de baja lógica.
- `app/db/migrations/versions/008_add_deleted_at_to_units.py`: migración que añadió la columna `deleted_at` para baja lógica.
- `app/api/v1/endpoints/units.py:428,534`: serialización de `deleted_at`; `DELETE /units/{unit_id}` (líneas 471–535) marca `unit.deleted_at = utcnow()` (soft delete).

Conclusión: **no existe ningún `DELETE` físico sobre `public.units`** ni en
`siscom-admin-api` ni en `gac-api`, por lo que `fk_team_shares_unit` con
`ON DELETE RESTRICT` no rompe ningún flujo operativo y protege el historial ARCO.

## 4. Validación de esquema, calidad y pruebas

```text
$ .venv/bin/python scripts/verificar-deriva.py
Base desechable: siscom_drift en localhost:55432
...
Running upgrade 048_team_shares_y_vigencias -> 050_revocation_outbox
Running upgrade 050_revocation_outbox -> 049_membresias_terminadas
Tablas del modelo revisadas: 70
Sin tablas ni columnas ausentes: el esquema migrado tiene lo que los modelos nombran.
Restricciones: 0 divergencias de nulabilidad y 0 claves foraneas ausentes y 0 defaults del servidor ausentes (0 en la linea base)
Sin novedad respecto a la linea base.
(exit 0)

$ .venv/bin/ruff check app/ tests/
All checks passed!
(exit 0)

$ .venv/bin/black --check app/ tests/
All done! ✨ 🍰 ✨
390 files would be left unchanged.
(exit 0)

$ .venv/bin/python -m pytest \
    tests/test_active_member_filters_wiring.py \
    tests/test_arquitectura_membresias.py \
    tests/test_membresias_esquema.py \
    tests/test_membresias_no_fuga.py \
    tests/test_migrations_chain.py \
    tests/test_revocation_outbox.py \
    tests/test_revocation_outbox_vaciado.py \
    tests/test_session_revocation_members.py \
    tests/test_team_invites_reinvite.py \
    tests/test_team_invites_visibility.py \
    tests/test_team_membership_filters.py \
    tests/test_team_shares.py \
    tests/test_team_tenant_isolation.py \
    tests/test_teams.py \
    -q -p no:cacheprovider --no-cov
294 passed, 131 warnings in 17.32s
(exit 0)

$ .venv/bin/python -m pytest \
    tests/test_access_control.py \
    tests/test_emergency_events.py \
    tests/test_revocation_outbox_arranque.py \
    tests/test_revocation_outbox_before_flush.py \
    tests/test_revocation_outbox_emision.py \
    tests/test_revocation_outbox_esquema.py \
    tests/test_session_revocation.py \
    tests/test_session_revocation_after_commit_shares.py \
    tests/test_session_revocation_before_flush.py \
    tests/test_session_revocation_shares.py \
    tests/test_session_revocation_viewers.py \
    tests/test_shareable_units.py \
    tests/test_shareable_units_openapi.py \
    tests/test_shared_units_data_token.py \
    tests/test_shared_units_scope.py \
    tests/test_team_share_service_sin_valkey.py \
    tests/test_units.py \
    -q -p no:cacheprovider --no-cov
188 passed, 131 warnings in 10.79s
(exit 0)
```

## 5. Criterios del DoD e invariantes

| Criterio / Invariante | Evidencia |
| --------------------- | --------- |
| DoD 1. Migración 049 (orden, CHECKs, índice parcial, drop `uq_team_member`, FK `RESTRICT`, downgrade seguro, conteo `team.members`, `rg` sin DELETE de `units`, nota sobre historial previo) | `app/db/migrations/versions/049_membresias_terminadas.py`, `app/models/team.py`, `tests/test_membresias_esquema.py`, `tests/test_migrations_chain.py`, §1–§4 |
| DoD 2. `end_membership` pone `ended_at`/`ended_reason`, revoca shares, ningún camino hace `db.delete(member)` | `app/services/team_service.py`, `app/services/session_revocation.py`, `tests/test_session_revocation_members.py`, `tests/test_arquitectura_membresias.py` |
| DoD 3. `active_member_filter()` y `not_ended_filter()` (+ SQL crudo y doc de `GET /members`) | `app/services/team_membership_filters.py`, `docs/api/teams.md`, `tests/test_team_membership_filters.py`, `tests/test_active_member_filters_wiring.py` |
| DoD 4. Test de arquitectura con lista blanca para `TeamMember`, `team.members` y `text(...)` | `tests/test_arquitectura_membresias.py` |
| DoD 5. Test paramétrico de no-fuga con 6 casos (5 `ended_reason` + vencida sin terminar) | `tests/test_membresias_no_fuga.py` |
| DoD 6. Aceptar invitación en una transacción (reinvitación de vencida, 409 idempotente, B19, `IntegrityError` → 409 estable) | `app/services/team_invite_service.py`, `tests/test_team_invites_reinvite.py`, `tests/test_team_invites_visibility.py`, `tests/test_team_tenant_isolation.py` |
| DoD 7. `PATCH /members/{id}` sobre membresía vencida da `409 MEMBERSHIP_EXPIRED_REINVITE` y la termina | `app/services/team_service.py`, `app/api/v1/endpoints/teams.py`, `docs/api/teams.md`, `tests/test_teams.py` |
| `inv-92f86dc3` (aislamiento de marca) | `tests/test_team_tenant_isolation.py`, `tests/test_team_invites_reinvite.py` |
| `inv-52bcff8f` (nunca producción ni VPN) | §2 (`localhost:55432`, `localhost:5432`, `127.0.0.1:55440`) |
| `inv-aa3bb2c7` (membresías y shares no se borran) | `tests/test_arquitectura_membresias.py`, `tests/test_membresias_esquema.py` |
| `inv-3f617d0b` (Valkey solo tras commit vía outbox/after_commit) | `tests/test_session_revocation_members.py`, `tests/test_revocation_outbox*.py` |

## 6. Cierre T13 (OpenAPI diff, suite completa, cobertura y `make validate`)

### 6.1 Diff de OpenAPI contra `sprint-4`

Comparación directa de `app.openapi()` entre `sprint-4` (`49a2b10`) y la punta de la
historia:

- Sin cambios en paths, parámetros, schemas de entrada/salida ni respuestas `2xx`.
- Únicas adiciones de códigos de respuesta:
  - `POST /api/v1/invites/{token}/accept` → `409` (`ALREADY_MEMBER`, `MEMBERSHIP_CONFLICT`, `INVITE_ALREADY_USED`).
  - `PATCH /api/v1/teams/{team_id}/members/{member_id}` → `409` (`MEMBERSHIP_EXPIRED_REINVITE`).
- Aclaraciones textuales en `description` de `GET /api/v1/teams`, `GET /api/v1/teams/{team_id}/members` (indica explícitamente que solo muestra miembros vigentes), `POST /api/v1/teams/{team_id}/members/{member_id}/shares` y `GET /api/v1/teams/{team_id}/shareable-units`.

### 6.2 Calidad, suite completa y `make validate`

```text
$ PATH=".venv/bin:$PATH" make lint
ruff check app/ tests/
All checks passed!

$ .venv/bin/black --check app/ tests/
All done! ✨ 🍰 ✨
390 files would be left unchanged.

$ PGTZ=UTC OTEL_SDK_DISABLED=true .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term
TOTAL                                                        16438   2952    82%
Required test coverage of 65.0% reached. Total coverage: 82.04%
========== 1855 passed, 3 skipped, 191 warnings in 139.21s (0:02:19) ===========
(exit 0)

$ PATH=".venv/bin:$PATH" PGTZ=UTC OTEL_SDK_DISABLED=true make validate
black --check app/ tests/        -> 390 files would be left unchanged.
ruff check app/ tests/           -> All checks passed!
pytest tests/ -v                 -> 1855 passed, 3 skipped (exit 0)
docker build -t siscom-admin-api:latest . -> FINISHED (exit 0)
✅ validate OK
```

Referencia del sprint superada: **1855 passed** (≥ 1760 en `sprint-4` y ≥ 1569 base), cobertura **82.04 %** (≥ 80 %). Los 3 skipped son preexistentes (`tests/test_orders.py`).
