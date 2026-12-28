# Threat Model — siscom-admin-api

Modelo de seguridad de alto nivel para la API administrativa (FastAPI). Complementa [SECURITY.md](../../SECURITY.md).

## System boundary

| In scope (este repo)                        | Out of scope (otros sistemas)              |
| ------------------------------------------- | ------------------------------------------ |
| Endpoints REST `/api/v1` (FastAPI)          | AWS Cognito (user pool, infraestructura)   |
| Auth JWT (Cognito) y PASETO interno (GAC)   | PostgreSQL gestionado / red de la VPC      |
| Lógica de negocio en `app/services/`        | Broker Kafka y consumidores downstream     |
| Migraciones Alembic                         | Stripe (procesamiento de pagos)            |
| Imagen Docker y deploy por tags             | Firmware de dispositivos                   |

## Assets

1. **Tokens de sesión** — JWT de Cognito validados en cada request
2. **Tokens PASETO internos** — autenticación servicio-a-servicio con GAC
3. **Datos de cuentas/organizaciones/usuarios** — PII y relaciones comerciales
4. **Secretos** — credenciales DB, Cognito, Stripe, SES, KORE, Kafka (vía env, nunca en repo)
5. **Eventos Kafka** — cambios administrativos publicados a otros servicios

## Trust zones

```text
[Cliente web / móvil]  --HTTPS+JWT-->  [siscom-admin-api]  --TCP-->  [PostgreSQL]
[GAC u otros servicios] --HTTPS+PASETO--^         |
                                                  └--SASL-->  [Kafka]
```

**Regla:** los secretos viven en variables de entorno (ver `.env.example`); nunca en el código ni en git.

## Key flows

### Autenticación y autorización

- JWT de Cognito validado en `app/core/security.py` y `app/api/deps.py`
- RBAC por roles de cuenta/organización en dependencias de FastAPI
- API interna (PASETO) en `app/api/v1/endpoints/internal/` para GAC
- **Riesgo:** token robado/replay → mitigar con expiración corta, HTTPS, validación de firma
- **Riesgo:** escalamiento de privilegios → cada endpoint valida rol/propiedad del recurso

#### Identidad por marca (migración `028`, Fase 3)

`users.email` dejó de ser único global: lo es por marca
(`UNIQUE (brand_account_id, email)`, con un índice parcial para la marca por
defecto). Ver [Identidad y marca](../architecture/identidad-y-marca.md).

- **Riesgo:** que una búsqueda de credencial por correo **sin marca** devuelva la
  fila de otra marca → toda consulta de login/recuperación filtra por
  `brand_account_id`; la base impone la unicidad, pero no elige por ti cuál de
  dos filas es la correcta
- **Riesgo:** tratar el `Host` como autorización → el `Host` resuelve marca
  (apariencia y contra qué credencial se busca) y **nunca** concede acceso a
  datos; el aislamiento sigue siendo `account_path` / `organization_id`
- **Riesgo:** que Cognito se vuelva fuente de verdad → sus atributos custom son
  mutables desde las APIs de administración; el claim de cuenta o de marca se
  revalida siempre contra Postgres
- **Riesgo:** enumeración de correos en la recuperación de contraseña → el mismo
  correo puede existir en dos marcas y **son personas distintas**; la respuesta
  genérica de `forgot-password` sigue siendo obligatoria, y el código de reseteo
  se emite para la credencial de *esa* marca, no para el correo
- **Riesgo:** un secreto en `accounts.idp_config` → esa columna lleva
  configuración y referencias a Secrets Manager, nunca credenciales: acabaría en
  respaldos, dumps de soporte y logs de consulta lenta

### Pagos (Stripe)

- `app/services/gateways/` y `stripe_billing.py` manejan webhooks y cobros
- **Riesgo:** webhook falsificado → validar firma de Stripe; nunca confiar en payload sin verificar
- **Riesgo:** fuga de claves → claves Stripe solo por env

### Mensajería (Kafka)

- `app/services/messaging/kafka_producer.py` publica eventos administrativos
- **Riesgo:** mensajes no autorizados → SASL/credenciales por env; el productor no expone endpoints públicos

## STRIDE summary (backend-focused)

| Threat                 | Ejemplo                          | Mitigación                                          |
| ---------------------- | -------------------------------- | --------------------------------------------------- |
| Spoofing               | Token o webhook falso            | Validación JWT/PASETO, firma de Stripe              |
| Tampering              | Modificar payloads de request    | Validación Pydantic, autorización por recurso       |
| Repudiation            | Negar una acción                 | Logs estructurados (`app/core/logging_config.py`)   |
| Information disclosure | Secretos en git / en respuestas  | Gitleaks, `.env` gitignored, no exponer `token_hash`|
| Denial of service      | Flood de requests                | Rate limiting / WAF a nivel infraestructura         |
| Elevation of privilege | Acceder a recursos de otra cuenta| RBAC + validación de pertenencia en cada endpoint   |

## Sensitive modules (revisión extra)

- `app/core/security.py`, `app/api/deps.py` — auth y RBAC
- `app/api/v1/endpoints/auth.py` — login, altas en Cognito e identidad por marca
- `app/api/v1/endpoints/internal/` — API PASETO para GAC
- `app/utils/paseto_token.py` — emisión/validación de tokens internos
- `app/services/gateways/` y `app/api/v1/endpoints/stripe_billing.py` — pagos
- `app/services/messaging/kafka_producer.py` — eventos Kafka
- `app/services/team_service.py` — membresía de teams; controla quién comparte ubicación con quién vía `TeamVisibilityRule`. El alta directa (`POST /teams/{id}/members`, `add_member`) se eliminó en NEXUS-S2-01: solo se entra redimiendo un `TeamInvite` con la sesión propia. `TeamService.require_same_account` ata invitaciones y permisos de gestión a la cuenta (marca) del team y responde `403 TENANT_MISMATCH` ante cualquier cruce. Las membresías cruzadas creadas antes del 30/09 pueden seguir existiendo: no reciben permisos y solo pueden removerse.
- `app/services/team_share_service.py` — qué fuente (vehículo) expone cada miembro a un team (`team.team_shares`). Solo el propio miembro comparte, y un `vehicle` exige ser `owner` (maestro) de la organización dueña de la unidad: tenerla asignada no basta (`403 VEHICLE_SHARE_REQUIRES_ORG_OWNER`). Una unidad de otra cuenta responde `404`, igual que una inexistente, para no filtrar su existencia. OWNER/ADMIN del team solo pueden pausar o revocar. La vigencia efectiva es la menor entre la del share y la de la membresía (`members.expires_at`). Igual que `visibility_rules`, hoy es declarativo: ningún data token lo consulta todavía.

## Reporting

Sigue [SECURITY.md](../../SECURITY.md) para divulgación de vulnerabilidades. No abras issues públicos para bugs de seguridad.

## Riesgos aceptados

Vulnerabilidades conocidas que **no se van a corregir**, con el porqué. Existe
esta sección porque la decisión estaba repartida entre la configuración de dos
escáneres y no en ningún sitio legible: quien viera la alerta por tercera vez
volvía a investigarla desde cero.

**Pillow 13.0.0 — `CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`** (abierto el 27/12/2026).
Sin versión corregida al abrirlo. Los operadores de división y módulo enteros de
`PIL.ImageMath` no protegen `INT32_MIN / -1`, y una TIFF manipulada puede tumbar
el proceso. **Por qué no aplica:** el código de la aplicación no importa Pillow;
llega solo como dependencia de `fpdf2`, que `app/services/receipt_pdf.py` usa
para recibos sin imágenes, y ni la aplicación ni `fpdf2` usan `ImageMath`.
`tests/test_riesgo_pillow_imagemath.py` falla si algo en `app/` empieza a usar
`ImageMath` o a abrir imágenes con Pillow. Se quita la excepción, en
`scripts/pip-audit-scan.sh` y en `osv-scanner.toml`, en cuanto Pillow publique
el arreglo.

**Al revisar esta lista**: una excepción deja de ser válida en cuanto cambia el
uso del que depende su «por qué no aplica». Cada entrada tiene que decir cuál es
ese uso y, cuando se pueda, un test que lo fije.

**Cerrados**: `setuptools` (`PYSEC-2026-3447`) y `protobuf` (`PYSEC-2026-1805`)
quedaron aquí hasta que `opentelemetry-instrumentation` saltara de 0.48b0 a una
línea que no importe `pkg_resources` — eso pasó al mismo tiempo que
`opentelemetry-proto` pasó a exigir `protobuf` 5+. El salto a 0.66b0 cerró los
dos a la vez: `setuptools` sube a 84 y `protobuf` resuelve a 7.36.2. Las
entradas en `scripts/pip-audit-scan.sh` y `osv-scanner.toml` se quitaron con
el mismo cambio.

**Cerrados el 06/10/2026**: `ecdsa` (Minerva; `GHSA-wj6h-64fc-37mp`,
`CVE-2024-23342`, `PYSEC-2026-1325`) y `python-jose` (confusión de algoritmo
con llave pública en DER; `GHSA-3qf3-8w2g-rqmx`, `CVE-2026-85394`). Los dos
venían de `python-jose`, que se cambió por `PyJWT` + `cryptography`: con él
salieron también `ecdsa`, `rsa` y `pyasn1`. Ninguno era explotable aquí —la
verificación era RS256 con `algorithms=["RS256"]` y la llave como JWK—, pero
eran dos excepciones permanentes por una sola llamada a la librería. Las
entradas en `scripts/pip-audit-scan.sh` y `osv-scanner.toml` se quitaron con
el mismo cambio. `tests/test_confusion_de_algoritmo.py` se queda como guarda
genérica contra la confusión de algoritmo, y `tests/test_pyjwt_paridad.py` fija
lo que el cambio de librería no podía mover (`iat` en el futuro, token
malformado, JWK sin `alg`). La alerta de Dependabot de `ecdsa` (#18) se cierra
sola al no estar el paquete.
