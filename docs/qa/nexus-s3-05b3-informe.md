# NEXUS-S3-05b3 — informe de evidencia para QA

Revocación de shares de Teams cuando A pierde el derecho sobre el vehículo
(`units.deleted_at`, `units.organization_id`, rol/estado en `organization_users`)
sobre `sprint-4`.

- Rama: `story/nexus-s3-05b3-revocacion-cuando-a`
- Base: `a97a0be` (`NEXUS-S3-05b1`, que incluye `NEXUS-S3-05f` y `NEXUS-S3-05e`)
- Punta evaluada en T10: `c748801` (T1–T9)
- Punta evaluada en T11: `d8da83e` (T1–T10; este commit únicamente completa este informe con la evidencia de T11)
- Fecha: 2026-12-13
- Entorno: PostgreSQL local de Homebrew (`localhost:5432`, base `siscom_test`) para la corrida C1 y harness local (`localhost:55432`) para `make validate`; repositorio `/Users/jesus/code/gac-api` (`master` en `7baeeae`) auditado en **solo lectura**. Ningún comando escribe en `gac-api` ni apunta a producción ni a la VPN `10.8.0.1` (`inv-52bcff8f`).

## 1. Auditoría de escrituras a `units` y `organization_users` en `gac-api` (T10 · DoD 4)

Ejecutado con `ripgrep 15.1.0-cursor5` en **solo lectura** sobre
`/Users/jesus/code/gac-api` (`master`, `7baeeae`).

### 1.1 Patrón exacto del Architect (escrituras SQL y ORM)

```text
$ rg -n -i "(update|insert into|delete from)[^;]*(units|organization_users)|organization_id\s*=|OrganizationUser\(" /Users/jesus/code/gac-api
(salida vacía, rc=1)
```

### 1.2 Patrón amplio de T10 (todas las menciones a `organization_id` u `organization_users`)

Para descartar falsos negativos por asignaciones con otro estilo o consultas SQL
en varias líneas, se corrió también el patrón sin filtro de escrituras:

```text
$ rg -n "organization_id|organization_users" /Users/jesus/code/gac-api
/Users/jesus/code/gac-api/app/services/nexus_demo_service.py
37:        `organization_id` y el `user_id` que solo existen a partir de ese

/Users/jesus/code/gac-api/app/core/nexus_demo.py
118:# el organization_id y el user_id que nacen de ese registro. Ver
(rc=0)
```

Las dos únicas coincidencias en todo `/Users/jesus/code/gac-api` son texto
documental, no código ejecutable ni acceso a base de datos:

- `/Users/jesus/code/gac-api/app/services/nexus_demo_service.py:37`: docstring de
  `NexusDemoService.create` explicando que el aprovisionamiento de demos lo
  arranca `invite-gate` tras el registro porque requiere el `organization_id` y
  el `user_id` recién creados.
- `/Users/jesus/code/gac-api/app/core/nexus_demo.py:118`: comentario inline que
  repite la misma nota de diseño (`# No hay start_demo_tenant a proposito...`).

### 1.3 Comprobación complementaria de tablas y modelos en `gac-api`

```text
$ rg -n -i "deleted_at|\bUnit\(|organization_users|\bunits\b" /Users/jesus/code/gac-api/app /Users/jesus/code/gac-api/scripts
(salida vacía, rc=1)

$ rg -n "__tablename__" /Users/jesus/code/gac-api/app
/Users/jesus/code/gac-api/app/models/nexus_demos.py
25:    __tablename__ = "nexus_demos"

/Users/jesus/code/gac-api/app/models/orders.py
20:    __tablename__ = "orders"
53:    __tablename__ = "order_items"

/Users/jesus/code/gac-api/app/models/shipments.py
19:    __tablename__ = "shipments"

/Users/jesus/code/gac-api/app/models/users.py
14:    __tablename__ = "users"
40:    __tablename__ = "roles"
57:    __tablename__ = "user_roles"

/Users/jesus/code/gac-api/app/models/payments.py
19:    __tablename__ = "payments"
(rc=0)
```

`gac-api` trabaja sobre su propio esquema comercial/interno (`nexus_demos`,
`orders`, `order_items`, `shipments`, `users`, `roles`, `user_roles`,
`payments`) y no define ni escribe sobre `public.units` ni
`public.organization_users`.

### 1.4 Conclusión y nota para el PR

- **Resultado:** no existe ninguna escritura (`UPDATE`, `INSERT`, `DELETE`, ni
  asignación/instanciación ORM) sobre `units` (`deleted_at`, `organization_id`)
  ni sobre `organization_users` en `gac-api` fuera de `siscom-admin-api`.
- **Deuda de trigger hacia `revocation_outbox`:** **no procede abrir deuda** en
  esta historia. Todas las mutaciones de `units` y `organization_users` pasan por
  `siscom-admin-api` (cubiertas por el listener `before_flush` + `revocation_outbox`),
  y además `shared_unit_windows` aplica defensa en profundidad mediante un
  `EXISTS` correlacionado contra `organization_users` ante cualquier cambio hecho
  fuera del ORM.

Nota lista para copiar en la descripción del PR:

> **Auditoría `gac-api` (NEXUS-S3-05b3 · T10 / DoD 4):** se ejecutó `rg -n -i "(update|insert into|delete from)[^;]*(units|organization_users)|organization_id\s*=|OrganizationUser\(" /Users/jesus/code/gac-api` (`master` @ `7baeeae`) con **0 coincidencias** (`rc=1`). La búsqueda amplia `rg -n "organization_id|organization_users" /Users/jesus/code/gac-api` solo arrojó 2 comentarios/docstrings en `app/services/nexus_demo_service.py:37` y `app/core/nexus_demo.py:118`. No se detectaron escrituras a `units` ni `organization_users` fuera de `siscom-admin-api`, por lo que **no se abre deuda de trigger hacia `revocation_outbox`**. Ver evidencia completa en `docs/qa/nexus-s3-05b3-informe.md`.

## 2. Nota de migración (`scripts/nota-de-migracion.py`, T11)

**Sin migración nueva.** `git diff --name-only a97a0be..HEAD -- app/db/migrations/` está vacío (`reason` en `revocation_outbox` no tiene restricción `CHECK` y el modelo/esquema no cambia).

Salida literal de `scripts/nota-de-migracion.py` contra la base `a97a0be` (`NEXUS-S3-05b1`) y contra `sprint-4`:

````markdown
$ .venv/bin/python scripts/nota-de-migracion.py a97a0be --md
**Migraciones**

Ninguna. La cabeza sigue en `049_membresias_terminadas`.

**Rollback**: redesplegar el tag anterior. No toca el esquema.
````

Contra `sprint-4` (`.venv/bin/python scripts/nota-de-migracion.py sprint-4 --md`) la salida es idéntica (`Ninguna. La cabeza sigue en 049_membresias_terminadas.`).

Como referencia de liberación acumulada frente al último tag de producción (`v1.69.0`), `.venv/bin/python scripts/nota-de-migracion.py v1.69.0 --md` sigue listando exactamente las 3 migraciones previas ya introducidas antes de esta historia (`048_team_shares_y_vigencias`, `050_revocation_outbox`, `049_membresias_terminadas`), sin migración nueva añadida por `NEXUS-S3-05b3`.

## 3. Suite completa, calidad, cobertura y `make validate` (T11 · DoD 5)

### 3.1 Linter y formato

```text
$ .venv/bin/ruff check app/ tests/
All checks passed!
(exit 0)

$ .venv/bin/black --check app/ tests/
All done! ✨ 🍰 ✨
392 files would be left unchanged.
(exit 0)
```

### 3.2 Suite completa con el comando de C1 (PostgreSQL de Homebrew en `:5432`)

```text
$ PGTZ=UTC OTEL_SDK_DISABLED=true DB_HOST=localhost DB_PORT=5432 DB_USER=jesus DB_PASSWORD="" DB_NAME=siscom_test \
    .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term

app/services/access_control.py                                 176      3    98%
app/services/revocation_outbox.py                              103     10    90%
app/services/session_revocation.py                             529     39    93%
app/services/team_share_service.py                             143      6    96%
------------------------------------------------------------------------------------------
TOTAL                                                        16552   2951    82%
Required test coverage of 65.0% reached. Total coverage: 82.17%
========== 1930 passed, 3 skipped, 191 warnings in 129.83s (0:02:09) ===========
(exit 0)
```

### 3.3 Pipeline local completo (`make validate`)

```text
$ PATH=".venv/bin:$PATH" PGTZ=UTC OTEL_SDK_DISABLED=true make validate
black --check app/ tests/                -> 392 files would be left unchanged. (exit 0)
ruff check app/ tests/                   -> All checks passed! (exit 0)
pytest tests/ -v                         -> 1930 passed, 3 skipped, 191 warnings in 146.04s (Total coverage: 82.17%) (exit 0)
docker build -t siscom-admin-api:latest . -> FINISHED (exit 0)
✅ validate OK
```

### 3.4 Comparativa antes vs. después (referencia: base `a97a0be` · `NEXUS-S3-05b1`)

| Métrica | Antes (`a97a0be` · 05b1) | Después (`NEXUS-S3-05b3`) | Delta / Cumplimiento |
| ------- | ------------------------ | ------------------------- | -------------------- |
| Tests `passed` | `1855` | `1930` | **+75 passed** (sube respecto a 05b1 · DoD 5 ✓) |
| Tests `skipped` | `3` | `3` | Sin cambios (preexistentes en `tests/test_orders.py`) |
| Cobertura total (`app/`) | `82.04 %` | `82.17 %` | **+0.13 pp** (≥ 80 % ✓) |
| Migraciones nuevas | — | `0` | Sin migración nueva; cabeza sigue en `049_membresias_terminadas` ✓ |
| `ruff` / `black` / `make validate` | OK | OK | 0 errores; imagen Docker construida ✓ |

## 4. Criterios de aceptación (DoD) e invariantes

| Criterio / Invariante | Evidencia |
| --------------------- | --------- |
| DoD 1. `before_flush` evalúa `can_share_unit` (`_derecho_a_compartir`) con valores anteriores (`history.deleted`) y nuevos; si pasa de True a False marca `TeamShare.status='revoked'` vía ORM y encola `unit_right_lost` en `revocation_outbox` + anota en `session.info` antes del flush | `app/services/access_control.py`, `app/services/session_revocation.py`, `app/services/revocation_outbox.py`, `tests/test_session_revocation_derecho.py`, `tests/test_session_revocation_unit_rights.py` |
| DoD 2. `shared_unit_windows`, `shared_refs` y `shareable-units` nunca devuelven unidades con `deleted_at` (y `shared_unit_windows` verifica vía `EXISTS` correlacionado que el sharer siga siendo `OWNER` `ACTIVE`) | `app/services/access_control.py`, `app/services/team_share_service.py`, `docs/api/teams.md`, `tests/test_shared_units_scope.py`, `tests/test_shareable_units.py`, `tests/test_shared_units_data_token.py` |
| DoD 3. Tests de unidad borrada (`deleted_at`), reasignada (`organization_id`), cambio de rol y fin de membresía en `organization_users` (B cortado, share terminal `revoked`, no revive al recuperar rol), más test de `DELETE` físico fallando por `RESTRICT` (`fk_team_shares_unit`) en SQL y `db.delete(unit)` | `tests/test_session_revocation_unit_rights.py`, `tests/test_membresias_esquema.py`, `tests/test_team_shares.py` |
| DoD 4. Auditoría `rg` en solo lectura sobre `gac-api` pegada en el informe (0 escrituras; no se abre deuda de trigger) | §1 de este informe |
| DoD 5. Conteo de la suite sube respecto a 05b1 (`1855 → 1930`, +75) y cobertura ≥ 80 % (`82.17 %`) | §3 de este informe |
| `inv-92f86dc3` (aislamiento de marca) | `tests/test_team_tenant_isolation.py` |
| `inv-52bcff8f` (nunca producción ni VPN) | Solo `localhost:5432` y `localhost:55432` (§3) y lectura local de `gac-api` (§1) |
| `inv-aa3bb2c7` (membresías y shares no se borran; `ON DELETE RESTRICT`) | `tests/test_arquitectura_membresias.py`, `tests/test_membresias_esquema.py`, `tests/test_session_revocation_unit_rights.py` |
| `inv-3f617d0b` (Valkey solo tras commit vía outbox/after_commit) | `tests/test_revocation_outbox_vaciado.py`, `tests/test_session_revocation_unit_rights.py` (T8: Valkey caído en `after_commit` deja `unit_right_lost` en outbox y `data-token` falla cerrado/vacía) |
