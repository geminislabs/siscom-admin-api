# NEXUS-S3-01 · T8 — el secreto del stack local no entra en git

Evidencia del criterio 3 de la historia ENT (`git check-ignore local-stack/.env`
confirma que el archivo está ignorado, y ningún commit lo contiene).

- Rama: `story/nexus-s3-01-02-04-ent-entregar-el-backend`
- Revisado: el commit de S3-01 de esta rama (su SHA está en `docs/qa/nexus-s3-01-02-04-ent-informe.md`), sobre la base `4e94ce2`
- Fecha: 2026-12-11

## 1. `local-stack/.env` está ignorado por una regla de `.gitignore`

```text
$ git check-ignore -v local-stack/.env
.gitignore:38:.env	local-stack/.env
(exit 0)
```

La regla es la genérica `.env` de la línea 38 (sección *Environment variables*).
El archivo existe en el worktree (`-rw-------`, lo crea `stack.sh` con
`chmod 600`), pero git no lo ve.

## 2. Ningún commit contiene `local-stack/.env`

```text
$ git log --all --format=%H -- local-stack/.env | wc -l
       0
$ git log --format=%H -- local-stack/.env | wc -l
       0
$ git diff --name-only 4e94ce2..HEAD | grep -c 'local-stack/.env'
0
$ git ls-files -- local-stack/.env | wc -l
       0
```

`grep -c` imprime `0` y sale con código 1 (no encontró coincidencias): es el
resultado esperado.

## 3. Ningún valor real de `.env` aparece en lo versionado

Por cada una de las 8 claves de `local-stack/.env` se buscó el valor (sin
imprimirlo) en el árbol de `HEAD` (`git grep -F`) y en todo el historial
(`git log --all -S`):

```text
valores revisados=8 fugas=0
```

## 4. `clients.json` y `compose.yaml` solo llevan valores falsos fijos

`local-stack/cognito/db/clients.json`:

| Campo          | Valor                                                  |
| -------------- | ------------------------------------------------------ |
| `ClientId`     | `teamslocalclient000000000001`                         |
| `ClientSecret` | `teamslocalsecret00000000000000000000000000000000001`  |
| `UserPoolId`   | `us-east-1_TeamsLocal`                                 |

Las credenciales de `local-stack/compose.yaml`:

```text
local-stack/compose.yaml:21:  DB_PASSWORD: siscom
local-stack/compose.yaml:30:  COGNITO_CLIENT_SECRET: teamslocalsecret00000000000000000000000000000000001
local-stack/compose.yaml:33:  AWS_SECRET_ACCESS_KEY: local
local-stack/compose.yaml:44:  PASETO_SECRET_KEY: ${PASETO_SECRET_KEY:-}
local-stack/compose.yaml:45:  SHARE_LOCATION_KEY_B64: ${SHARE_LOCATION_KEY_B64:-}
local-stack/compose.yaml:46:  DATA_TOKEN_PRIVATE_KEY_B64: ${DATA_TOKEN_PRIVATE_KEY_B64:-}
local-stack/compose.yaml:49:  VALKEY_URL: redis://dt_issuer:${VALKEY_ISSUER_PASSWORD:-}@valkey:6379/0
local-stack/compose.yaml:61:      POSTGRES_PASSWORD: siscom
local-stack/compose.yaml:107:      ISSUER_PW: ${VALKEY_ISSUER_PASSWORD:-unset}
local-stack/compose.yaml:108:      RESOLVER_PW: ${VALKEY_RESOLVER_PASSWORD:-unset}
local-stack/compose.yaml:197:      DB_PASSWORD: siscom
local-stack/compose.yaml:199:      JWT_SECRET_KEY: ${SISCOM_JWT_SECRET_KEY:-}
local-stack/compose.yaml:200:      SHARE_LOCATION_KEY_B64: ${SHARE_LOCATION_KEY_B64:-}
local-stack/compose.yaml:205:      DATA_TOKEN_PUBLIC_KEY_B64: ${DATA_TOKEN_PUBLIC_KEY_B64:-}
local-stack/compose.yaml:208:      VALKEY_URL: redis://dt_resolver:${VALKEY_RESOLVER_PASSWORD:-}@valkey:6379/0
```

Los únicos literales son `siscom` (Postgres del stack), `local` (boto3 firma
aunque cognito-local no compruebe credenciales) y el secreto de juguete de
cognito-local. Todo lo demás llega por `${...}` desde el `.env` que genera
`stack.sh` (`DATA_TOKEN_INDEX_SECRET_B64` también, línea 48).

## 5. Ni la VPN ni AWS real

```text
$ git grep -nE '10\.8\.0\.1|amazonaws\.com|cognito-idp\.' HEAD -- local-stack/ | wc -l
       0
```

## 6. Queda fijado en tests

`tests/test_local_stack.py` (bloque *secreto del stack*):

- `test_env_del_stack_esta_ignorado_por_gitignore`
- `test_env_del_stack_nunca_se_versiono`
- `test_clients_json_solo_lleva_valores_falsos_fijos`
- `test_compose_solo_lleva_credenciales_falsas_fijas_o_de_env`
- `test_stack_no_apunta_a_la_vpn_ni_a_aws_real`

Los dos primeros se saltan si no hay git (por ejemplo, dentro de la imagen
Docker).
