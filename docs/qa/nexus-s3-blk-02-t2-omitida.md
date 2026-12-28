# NEXUS-S3-BLK-02 · T2 (re-medición en el stack) — no se ejecutó

T2 solo aplica si el test de T1 pasa **sin cambios** en el código (criterio 2).
No pasa: el defecto se reproduce, así que se sigue por el criterio 3 (T3 a T7).
No se levantó el stack, no se midió nada y no se tocó la carpeta principal
(`~/code/siscom-admin-api` está en `respaldo/admin-api-s3-2026-11-17`, no en
`sprint-4`, y los agentes no le cambian la rama).

## Evidencia

- sprint-4: `7ed726353a98177e18e2fa98a8555c4ca5486a0b`
- Commit del test (T1): `9f10acaadb1ab2573c067de79f42c94bfb8e8700`
- Comando:
  `.venv/bin/python -m pytest tests/test_session_revocation_reasignar_gps.py -q -p no:cacheprovider -rxX --no-cov`
- Resultado (2026-12-26): `1 passed, 3 xfailed`
  - XFAIL `test_desasignar_gps_por_endpoint_revoca_al_viewer_del_share`
  - XFAIL `test_reasignar_gps_a_otra_unidad_revoca_al_viewer_del_share`
  - XFAIL `test_mover_unit_device_por_orm_revoca_al_viewer_del_share`
  - PASS el control (soft-delete de la unidad, 05b3)

En los tres casos, `revocation_outbox` queda vacío para B, el viewer del
TeamShare. Por eso B no recibe `dt:scope:<ref>:revoked` por el outbox y solo
pierde el acceso cuando vence la revalidación periódica (los 23,9 s que midió QA).
Que `unit_devices.py` llame a `revoke_shares_for_unit_best_effort` no basta. El
defecto no viene de un stack viejo.
