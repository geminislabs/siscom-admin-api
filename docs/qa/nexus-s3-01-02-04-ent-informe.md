# NEXUS-S3-01/02/04-ENT · T11 — informe de QA de la entrega

Entrega del backend de admin-api ya validado (PR 1, migración 048) sobre `sprint-4`.

- Rama: `story/nexus-s3-01-02-04-ent-entregar-el-backend`
- Base: `4e94ce2` (`sprint-4`, incluye `f6d537e` S2-01/02 y la migración 048)
- Punta evaluada: `c6bf4bc` (S3-01; el commit de este informe solo agrega este archivo)
- Respaldo de referencia (solo lectura): `respaldo/admin-api-s3-2026-11-17` →
  `95fb08f0f598b69d5bc2667b9c26ce42d1436c68` `wip(teams): s3-01/02/04/05 sin terminar (respaldo)`
- Fecha: 2026-12-12
- Entorno: Postgres local (`DB_HOST=localhost:5432`, base desechable de
  `tests/esquema_desechable.py`). Nada apunta a producción ni a la VPN.

## 1. Commits por historia y su evidencia

Orden pedido: S3-02 → S3-04 → S3-01, **un commit por historia**. La rama local
(nunca publicada en origin) se consolidó: el `fix` de marca (antes `096a04a`) va
dentro del commit de S3-04, que así cumple inv-92f86dc3 por sí solo, y las pruebas
del secreto del stack (antes `b23d526`) van dentro del de S3-01. El árbol final es
idéntico al anterior (`git diff --stat b44d144 c6bf4bc` solo muestra este informe y
una línea de `docs/qa/nexus-s3-01-secreto-del-stack.md` que citaba un SHA viejo).

| Historia | SHA | Asunto |
| -------- | --- | ------ |
| S3-02 | `4c4b6e8c0dd2c3722245eda4c68de773a667eb78` | `feat(teams): reloj de tres niveles team/membresía/share (nexus-s3-02)` |
| S3-04 | `7abcb59265f347c0b1599a81fd13c8054d38824d` | `feat(teams): unidades compartidas en el scope del data token (nexus-s3-04)` |
| S3-01 | `c6bf4bcd0a0b983ca3b8c8ec330e17a812fd8ebf` | `feat(local-stack): stack local con data token exigido y revalidación del scope (nexus-s3-01)` |

Contenido que exige el DoD:

- S3-01 (`c6bf4bc`): `local-stack/` (13 archivos), `tests/test_local_stack.py`,
  `docs/qa/nexus-s3-01-secreto-del-stack.md` y `SCOPE_REVALIDATE_SECS: "5"` en
  `local-stack/compose.yaml` (línea 210 del archivo, servicio `siscom-api`).
- S3-04 (`7abcb59`): `tests/fixtures/dt_scope_shared.json`,
  `tests/test_shared_units_data_token.py`, `tests/test_shared_units_scope.py` y el
  filtro por cuenta de `shared_unit_windows` en `app/services/access_control.py`.
- S3-02 (`4c4b6e8`): modelo/schemas/servicios/endpoint, **sin migración**.
- `git diff --name-only 4e94ce2..HEAD -- app/db/migrations/` → vacío. La única
  migración nueva desde `v1.69.0` es la 048, que viene de la base.

### Evidencia por commit

Cada SHA se exportó con `git archive <sha> | tar -x -C /tmp/ent-qa2/<sha>` (sin
checkout ni worktree) y se corrió desde ahí con el `.venv` de la rama:

```bash
python -m pytest --collect-only -q -p no:cacheprovider
ruff check app/ tests/
python -m pytest tests/test_team*.py -q -p no:cacheprovider --no-cov
```

| SHA | collect-only | ruff | `tests/test_team*` |
| --- | ------------ | ---- | ------------------ |
| `4c4b6e8` | 1498 tests collected (exit 0) | All checks passed! (exit 0) | 114 passed |
| `7abcb59` | 1531 tests collected (exit 0) | All checks passed! (exit 0) | 114 passed |
| `c6bf4bc` | 1566 tests collected (exit 0) | All checks passed! (exit 0) | 114 passed |

Aislamiento de marca dentro del propio commit de S3-04 (`/tmp/ent-qa2/7abcb59`):

```text
$ python -m pytest tests/test_shared_units_scope.py tests/test_shared_units_data_token.py -q -p no:cacheprovider --no-cov
33 passed
$ python -m pytest tests/test_shared_units_scope.py -q -p no:cacheprovider --no-cov -k "marca or cuenta or account or brand"
5 passed, 20 deselected
```

Referencia: la base `4e94ce2` recolecta 1488 tests.

## 2. `local-stack/.env` ignorado y nunca versionado

```text
$ git check-ignore -v local-stack/.env
.gitignore:38:.env	local-stack/.env
(exit 0)

$ ls -la local-stack/.env
-rw-------@ 1 jesus  staff  772 Nov 16 02:39 local-stack/.env

$ git log --all --oneline -- local-stack/.env | wc -l
       0

$ git log --oneline 4e94ce2..HEAD --name-only | grep -c 'local-stack/.env$'
0
```

El detalle (valores de juguete, búsqueda de los valores reales en lo versionado)
está en `docs/qa/nexus-s3-01-secreto-del-stack.md`, y lo cubren las pruebas
`test_env_del_stack_esta_ignorado_por_gitignore` y
`test_env_del_stack_nunca_se_versiono` de `tests/test_local_stack.py`.

## 3. Lo del respaldo que quedó fuera por ser de S3-05 (DEC-FF3B64)

Obtenido con `git diff HEAD respaldo/admin-api-s3-2026-11-17`. Todo lo siguiente
existe en el respaldo y **no** entra en esta entrega:

| Archivo | Hunks / símbolos fuera |
| ------- | ---------------------- |
| `app/services/scope_store.py` | `@@ -49 +49,31` (doc de la marca `:revoked`); `@@ -69 +94,26` (`_REVOKED_TTL_FLOOR` y script Lua de reescritura `access: shared`); `@@ -117 +162` (`ValkeyClient.eval`); `@@ -158 +204,24` (`revoked_key`, `revoked_marker_ttl`); `@@ -236`, `@@ -248` (`revoke_all_for_subject(..., mark_revoked=)`); `@@ -268 +341,65` (`live_scope_refs`, `rewrite_shared_windows`) |
| `app/services/session_revocation.py` | `@@ -35 +35,20` (doc); `@@ -58 +72` (nuevas claves de anotación); `@@ -116`, `@@ -138` (`_anotar` captura cambios de estado y de `expires_at` de `TeamShare`); `@@ -204` (`_descartar`); `@@ -279 +330,49` (`viewers_del_share`, `ventanas_compartidas_de`); `@@ -290`, `@@ -313`, `@@ -332` (`_revocar_lo_anotado` con marca y reescritura) |
| `app/services/data_token_issuance.py` | import de `AccessibleRefs`; `best_effort_revoke(..., mark_revoked=)`; `revoke_sessions_for_user(..., mark_revoked=)`; `rewrite_shared_windows_best_effort` nueva |
| `app/services/access_control.py` | `shared_refs()` nueva y su uso en `accessible_refs` (hunk `@@ -511 +496`) |
| `tests/conftest.py` | `@@ -386 +386,15`: `_GrabadorDeRevocaciones.marcadas` y `mark_revoked` |
| `tests/test_scope_store.py` | `FakePipeline.delete`, `FakeValkey.eval` y 8 pruebas: marca de revocación (4) y reescritura en sitio (4) — `@@ -545 +567,183` |
| `tests/test_team_shares.py` | import de `datetime` y `@@ -982 +982,378`: 8 pruebas de S3-05 (T1 pausar/revocar, T2 extender, T3 extender a los 59 min) más sus fixtures |
| `CHANGELOG.md` | las dos viñetas `NEXUS-S3-05, T1` y `NEXUS-S3-05, T2` |

Ninguno de estos hunks escribe en Valkey fuera de los dos caminos que permite
inv-3f617d0b, porque no entraron: `git diff v1.69.0..HEAD --
app/services/session_revocation.py app/services/scope_store.py` está vacío.

También quedaron fuera, **sin ser de S3-05** (los señalo para que el PO decida si
van en un seguimiento de S3-01; no afectan a código ni a pruebas):

- `docs/README.md`: el enlace "Stack local de Teams" a `local-stack/README.md`.
- `CHANGELOG.md`: la viñeta "Stack local de Teams (NEXUS-S3-01)".

En sentido contrario, la rama trae lo que el respaldo **no** tenía: el aislamiento
de marca de las unidades compartidas (dentro de `7abcb59`, inv-92f86dc3, +4 pruebas), la
sección de `docs/api/teams.md` de S3-04, las pruebas del secreto del stack
(dentro de `c6bf4bc`, +5) y `SCOPE_REVALIDATE_SECS=5` (+1 prueba).

## 4. `python scripts/nota-de-migracion.py v1.69.0 --md`

Salida literal (exit 0); solo aparece la 048:

````markdown
**Migraciones**

- `048_team_shares_y_vigencias`

Cabeza: `047_politica_de_versiones` → `048_team_shares_y_vigencias`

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
   `Can't locate revision identified by '048_team_shares_y_vigencias'`.

   ⚠️ El downgrade **borra** lo que la migración creó. Es seguro poco
   después de liberar; deja de serlo en cuanto entre dato nuevo.
````

## 5. Suite completa en la punta (`c6bf4bc`)

```text
$ .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term
TOTAL                                                        15851   2909    82%
Required test coverage of 65.0% reached. Total coverage: 81.65%
========== 1563 passed, 3 skipped, 191 warnings in 127.22s (0:02:07) ===========
(exit 0)

$ .venv/bin/black --check app/ tests/
367 files would be left unchanged.

$ .venv/bin/ruff check app/ tests/
All checks passed!
```

Los 3 skipped son anteriores y ajenos a la entrega:
`tests/test_orders.py: Orders API requires invoice_id on payments`.

### ⚠️ Desvío del criterio 5: 1563 passed < 1569

Cobertura (81.65 % ≥ 80 %), black y ruff cumplen. El conteo **no llega a 1569**, y
con el alcance pedido no puede llegar sin inflar la suite:

| Fuente | Tests recolectados |
| ------ | ------------------ |
| Respaldo `95fb08f` (S3-01/02/04 **+ S3-05**) | 1572 → 1569 passed + 3 skipped |
| − S3-05 (`test_scope_store.py` 34→26, `test_team_shares.py` 54→46) | −16 |
| + aislamiento de marca (`test_shared_units_scope.py` 21→25) | +4 |
| + secreto del stack y `SCOPE_REVALIDATE_SECS` (`test_local_stack.py` 29→35) | +6 |
| **Punta de la rama** | **1566 → 1563 passed + 3 skipped** |

El umbral de 1569 coincide exactamente con lo que pasa en el respaldo, que
incluye las 16 pruebas de S3-05 que DEC-FF3B64 deja fuera. No agregué pruebas de
relleno para alcanzar el número. Propongo que el PO/architect ajuste el umbral a
**≥1563 passed** para esta entrega, o lo confirme como error de cálculo.

## 6. Observación fuera de alcance (anterior a la rama)

`app/services/team_service.py:518` hace `db.delete(member)` sobre
`team.team_members` al quitar un miembro. Choca con inv-aa3bb2c7 (las membresías
se terminan con `ended_at`/`ended_reason`, no se borran), pero viene de `8efb0119`
(2026-06-25), está en la base y esta entrega no lo toca. El mismo invariante cita
la migración 049, que todavía no existe en `sprint-4`. Corresponde a la historia
que traiga `ended_at` y la 049. No se corrige aquí porque la entrega es "solo ENT
y la 048".
