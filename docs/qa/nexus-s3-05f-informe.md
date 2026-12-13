# NEXUS-S3-05f · T11 — informe de validación y entrega

Outbox transaccional de revocaciones (migración 050) sobre `sprint-4`.

- Rama: `story/nexus-s3-05f-outbox-transaccional-de`
- Punta evaluada: `93b7a10` (el commit de este informe solo agrega este archivo)
- Fecha: 2026-12-13
- Entorno: Postgres local del harness (`localhost:55432`, `tests/bootstrap_env.py`)
  y una base desechable propia (`siscom_test_mig05f`, borrada al terminar).
  Nada apunta a producción ni a la VPN.

## 1. `make validate`

```text
$ .venv/bin/ruff check app/ tests/
All checks passed!

$ .venv/bin/black --check app/ tests/
382 files would be left unchanged.

$ PGTZ=UTC OTEL_SDK_DISABLED=true .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term
TOTAL                                                        16287   2942    82%
Required test coverage of 65.0% reached. Total coverage: 81.94%
========== 1760 passed, 3 skipped, 191 warnings in 125.05s (0:02:05) ===========
(exit 0)

$ .venv/bin/python -m pytest tests/ -q -p no:cacheprovider     # comando del orquestador
========== 1760 passed, 3 skipped, 191 warnings in 124.78s (0:02:04) ===========
(exit 0)

$ docker build -t siscom-admin-api:story-05f .
(exit 0; tag propio para no pisar `:latest` local, borrado después)
```

1760 passed ≥ 1569 y cobertura 81.94 % ≥ 80 %. Los 3 skipped son anteriores y
ajenos (`tests/test_orders.py`).

## 2. Ciclo de alembic sobre esquema productivo

Base desechable con el snapshot de `tests/schema/` (`tests/esquema_desechable.py`),
`stamp 025_device_and_unit_refs` y luego:

```text
upgrade head   -> rc=0  version=050_revocation_outbox  tabla=revocation_outbox
                        índices=[ix_revocation_outbox_viewer_user_id, revocation_outbox_pkey]
downgrade -1   -> rc=0  version=048_team_shares_y_vigencias  tabla=None  índices=[]
upgrade head   -> rc=0  version=050_revocation_outbox  tabla=revocation_outbox
                        índices=[ix_revocation_outbox_viewer_user_id, revocation_outbox_pkey]
```

El downgrade va de 050 a 048 porque la 049 todavía no existe en `sprint-4`
(decisión del Architect: la 050 cuelga de la 048 y la migración de 05b1 se
numera **051** con `down_revision = "050_revocation_outbox"`).

## 3. `python scripts/nota-de-migracion.py v1.69.0 --md`

La 049 no existe en `sprint-4` (`git ls-tree sprint-4 app/db/migrations/versions`
termina en la 048), así que la nota lista la 048 y la 050. La 051 de 05b1 entra
en la nota de 05b1 y en la del PR sprint-4 → develop.

````markdown
**Migraciones**

- `048_team_shares_y_vigencias`
- `050_revocation_outbox`

Cabeza: `047_politica_de_versiones` → `050_revocation_outbox`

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
   `Can't locate revision identified by '050_revocation_outbox'`.

   ⚠️ El downgrade **borra** lo que la migración creó. Es seguro poco
   después de liberar; deja de serlo en cuanto entre dato nuevo.
````

## 4. Criterios del DoD y su prueba

| DoD | Prueba |
| --- | ------ |
| 1. Migración 050 con índice y downgrade | `tests/test_revocation_outbox_esquema.py`, `tests/test_migrations_chain.py`, §2 |
| 2. Fila en `before_flush`, misma transacción | `test_a_pausar_o_revocar_inserta_la_fila_en_la_misma_transaccion`, `test_a_rollback_no_deja_ninguna_fila` |
| 3. after_commit con 3 reintentos; si falla deja la fila, log y métrica | `test_b_fallo_en_after_commit_deja_la_fila_con_log_y_metrica`, `test_g_camino_feliz_no_deja_filas` |
| 4. Vaciado al arrancar y antes de `POST /auth/data-token`, SKIP LOCKED, filtrado por viewer | `test_f_el_vaciado_al_arrancar_consume_las_pendientes`, `test_c_la_siguiente_emision_escribe_revoked_y_borra_la_fila`, `tests/test_revocation_outbox_emision.py` |
| 5. Valkey caído: el viewer con pendientes da 503 y otro viewer da 200 | `test_d_con_valkey_caido_el_viewer_con_pendientes_da_503_y_otro_da_200` |
| 5. Dos workers no escriben dos veces | `test_e_el_segundo_worker_salta_la_fila_bloqueada`, `test_e_dos_workers_a_la_vez_escriben_una_vez_cada_fila` |
| inv-3f617d0b | `test_inv_3f617d0b_*` (3 guardas AST) |
| inv-aa3bb2c7 | `test_inv_aa3bb2c7_ningun_delete_sobre_team_members_ni_team_shares` |

## 5. Deuda registrada

Las revocaciones por usuario, unidad u organización de `_revocar_lo_anotado`
siguen escribiendo directamente en after_commit (camino 1 de inv-3f617d0b). El
outbox de 05f cubre solo los shares de Teams (paused/revoked/shortened).
Llevarlas al outbox queda para otra historia.
