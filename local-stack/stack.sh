#!/usr/bin/env bash
#
# Stack local de Teams (NEXUS-S3-01).
#
#   ./local-stack/stack.sh up        secretos + build + initdb/alembic + siembra + health
#   ./local-stack/stack.sh seed      vuelve a sembrar A, B, C y D (idempotente)
#   ./local-stack/stack.sh health    GET /health de :8090 y :8000
#   ./local-stack/stack.sh evidence  login de A y B y última posición de la unidad de A
#   ./local-stack/stack.sh down      apaga el stack (conserva volúmenes)
#   ./local-stack/stack.sh reset     apaga y borra volúmenes de ESTE stack
#   ./local-stack/stack.sh ps        contenedores de este stack
#   ./local-stack/stack.sh e2e-pause [--help] [extension|valkey-caido|reasignar-gps|todos]
#                                    guion E2E: pausar un share, o quitarle el
#                                    GPS a su unidad, corta a B en ≤10 s
#
# Solo toca el proyecto compose `siscom-teams-local`. `up` compara `docker ps`
# antes y después para demostrar que ningún contenedor ajeno cambió.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
# Ruta absoluta de este guion: e2e-pause se vuelve a ejecutar a sí mismo y el
# cd de arriba invalida un "$0" relativo.
SELF="$PWD/${BASH_SOURCE[0]##*/}"

ENV_FILE=.env
ADMIN_PORT="${TEAMS_ADMIN_API_PORT:-8090}"
SISCOM_PORT="${TEAMS_SISCOM_API_PORT:-8000}"
PASSWORD="${TEAMS_SEED_PASSWORD:-TeamsLocal1!}"
IMAGE=siscom-teams-local/admin-api:local

dc() {
  if [ -f "$ENV_FILE" ]; then
    docker compose --env-file "$ENV_FILE" -f compose.yaml "$@"
  else
    docker compose -f compose.yaml "$@"
  fi
}

# Contenedores que NO son de este stack, con id, estado e instante de arranque:
# si alguno se crea, se para o se reinicia, `up` lo detecta.
foreign_ps() {
  local ids
  ids=$(docker ps -aq)
  [ -n "$ids" ] || return 0
  # shellcheck disable=SC2086
  docker inspect --format '{{.Id}} {{.Name}} {{.State.Status}} {{.State.StartedAt}}' $ids \
    | grep -v ' /teams-local-' | sort
}

gen_env() {
  [ -s "$ENV_FILE" ] && return 0
  echo "🔐 generando $ENV_FILE (secretos locales, ignorado por git)"
  dc build migrate >/dev/null
  docker run --rm --entrypoint python "$IMAGE" -c '
import base64, secrets
from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
# Mismo formato que app.utils.data_token.generate_ed25519_keypair_b64 (que no
# se importa aqui porque arrastra la configuracion completa de la app).
k = Ed25519PrivateKey.generate()
priv = k.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption())
pub = k.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo)
b = lambda n: base64.b64encode(secrets.token_bytes(n)).decode()
print("PASETO_SECRET_KEY=" + b(32))
print("SHARE_LOCATION_KEY_B64=" + b(32))
print("DATA_TOKEN_PRIVATE_KEY_B64=" + base64.b64encode(priv).decode())
print("DATA_TOKEN_PUBLIC_KEY_B64=" + base64.b64encode(pub).decode())
print("DATA_TOKEN_INDEX_SECRET_B64=" + b(32))
print("VALKEY_ISSUER_PASSWORD=" + secrets.token_hex(16))
print("VALKEY_RESOLVER_PASSWORD=" + secrets.token_hex(16))
print("SISCOM_JWT_SECRET_KEY=" + secrets.token_hex(32))
' >"$ENV_FILE.tmp"
  mv "$ENV_FILE.tmp" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
}

wait_healthy() {
  local url=$1 name=$2
  for _ in $(seq 1 90); do
    if [ "$(curl -s -o /dev/null -w '%{http_code}' "$url")" = "200" ]; then
      echo "✅ $name 200 — $url"
      return 0
    fi
    sleep 2
  done
  echo "❌ $name no respondió 200 — $url" >&2
  return 1
}

cmd_health() {
  wait_healthy "http://127.0.0.1:${ADMIN_PORT}/health" admin-api
  wait_healthy "http://127.0.0.1:${SISCOM_PORT}/health" siscom-api
}

cmd_up() {
  local before after
  before=$(foreign_ps)
  gen_env
  dc build
  dc up -d postgres valkey cognito
  dc up --exit-code-from migrate migrate
  dc run --rm seed
  dc up -d admin-api siscom-api
  cmd_health
  after=$(foreign_ps)
  if [ "$before" = "$after" ]; then
    echo "✅ docker ps: ningún contenedor ajeno cambió ($(printf '%s\n' "$before" | grep -c . || true) intactos)"
  else
    echo "❌ docker ps: cambiaron contenedores ajenos" >&2
    diff <(echo "$before") <(echo "$after") >&2 || true
    return 1
  fi
}

json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

login() {
  curl -sS -X POST "http://127.0.0.1:${ADMIN_PORT}/api/v1/auth/login" \
    -H 'Content-Type: application/json' \
    -d "{\"email\":\"$1\",\"password\":\"$PASSWORD\"}"
}

cmd_evidence() {
  local a b dt ref
  echo "── login A (a@teams.example.com)"
  a=$(login a@teams.example.com)
  echo "$a" | json '"user=%s email=%s access_token=%s… data_token=%s"%(d["user"]["id"], d["user"]["email"], d["access_token"][:24], "sí" if d.get("data_token") else "NO")'
  echo "── login B (b@teams.example.com)"
  b=$(login b@teams.example.com)
  echo "$b" | json '"user=%s email=%s access_token=%s… data_token=%s"%(d["user"]["id"], d["user"]["email"], d["access_token"][:24], "sí" if d.get("data_token") else "NO")'

  dt=$(echo "$a" | json 'd["data_token"]["token"]')
  # device_ref fijo de la unidad de A (seed.py: sid("device_ref", "A")).
  ref=$(docker exec teams-local-postgres psql -U siscom -d siscom_teams -tAc \
    "SELECT device_ref FROM devices WHERE device_id='860000000000001'")

  echo "── siscom-api sin data token (DATA_TOKEN_ENFORCED=true → 401)"
  curl -s -o /dev/null -w 'HTTP %{http_code}\n' \
    "http://127.0.0.1:${SISCOM_PORT}/api/v1/devices/${ref}/communications/latest"
  echo "── última posición de la unidad de A (device_ref=${ref})"
  curl -sS -w '\nHTTP %{http_code}\n' -H "Authorization: Bearer ${dt}" \
    "http://127.0.0.1:${SISCOM_PORT}/api/v1/devices/${ref}/communications/latest"
}

# ── e2e-pause (NEXUS-S3-05c) ─────────────────────────────────────────────────
# Techo de tiempo de toda la ejecución, en segundos. `e2e-pause` se vuelve a
# ejecutar como `_e2e-pause-run` bajo `perl -e 'alarm shift; exec @ARGV'`: la
# alarma sobrevive al exec, y si se agota SIGALRM mata al proceso y la salida es
# 128+14 = 142. Ni `timeout` ni `gtimeout`: macOS no los trae.
E2E_TECHO_S="${TEAMS_E2E_TIMEOUT:-180}"
E2E_SALIDA_TECHO=142

e2e_pause_help() {
  cat <<AYUDA
Uso: ./local-stack/stack.sh e2e-pause [--help|-h] [extension|valkey-caido|reasignar-gps|todos]

Guion E2E del corte de un share (NEXUS-S3-05c). Demuestra contra el stack
local, sin un Valkey falso, que cuando A pausa el share de su unidad el viewer
B queda cortado en ≤10 s, incluso si Valkey estuvo caído durante la pausa.
Cada paso se imprime con su marca de tiempo (UTC, milisegundos).

Casos:
  (sin argumento)  Corte por pausa:
                     1. A comparte su unidad con B.
                     2. B obtiene 200 en /communications/latest.
                     3. B abre el WebSocket con un script Python (websockets).
                     4. A pausa el share.
                     5. En ≤10 s B recibe 401 en /communications/latest y el
                        WebSocket se cierra con código 1008.
                     6. Además, el cierre 1008 llega en ≤7 s (7000 ms) tras
                        la pausa (criterio 3 de 05d; aserción aparte).
  extension        Extensión sin corte:
                     1. A comparte (o reanuda) con un expires_at corto.
                     2. B obtiene 200 en /communications/latest.
                     3. B abre el WebSocket.
                     4. A extiende expires_at una hora (PATCH).
                     5. Durante ≥ 12 s (2×SCOPE_REVALIDATE_SECS con holgura)
                        cada sondeo de B da 200, también con el data token
                        emitido antes de extender, y el WebSocket sigue
                        abierto (no hay 401 ni cierre 1008).
                     6. B cierra el WebSocket de forma limpia (1000).
  valkey-caido     Valkey caído con vaciado del outbox:
                     1. A comparte (o reanuda) y B obtiene 200 con un data
                        token cuyo scope_ref queda anotado.
                     2. docker stop teams-local-valkey (una trap EXIT hace
                        docker start teams-local-valkey si el guion aborta).
                     3. A pausa: el PATCH responde 2xx, porque el commit no
                        depende de Valkey.
                     4. psql en teams-local-postgres: la fila de B en
                        revocation_outbox queda pendiente.
                     5. docker start teams-local-valkey y espera a healthy.
                     6. La siguiente emisión de B (POST /auth/data-token) vacía
                        el outbox. Se comprueba que no quedan filas de B en
                        revocation_outbox, que valkey-cli --user dt_resolver
                        EXISTS dt:scope:<scope_ref>:revoked da 1 (contraseña
                        de local-stack/.env) y que el scope del token nuevo no
                        incluye el device_ref (hash en Valkey y siscom-api
                        responde 401 o 403).
                   Por qué el 401 solo no basta: Valkey corre sin persistencia
                   (--save "" --appendonly no) y al reiniciarse pierde todas
                   las claves, así que el token viejo de B da 401 aunque la
                   revocación nunca se haya escrito. La prueba es la marca
                   :revoked y el outbox vacío.
                   Solo se para y arranca teams-local-valkey; ningún otro
                   contenedor se toca: el estado de los demás teams-local-* y
                   de los contenedores ajenos se compara antes y después, y si
                   algo cambió el caso falla.
  reasignar-gps    Corte al quitarle el GPS a la unidad (NEXUS-S3-BLK-02):
                     1. A comparte (o reanuda) su unidad con B.
                     2. B obtiene 200 en /communications/latest.
                     3. B abre el WebSocket.
                     4. A desasigna el GPS: DELETE /unit-devices/{id}. El
                        share NO se pausa: sigue activo.
                     5. En ≤10 s B recibe 401 en /communications/latest y el
                        WebSocket se cierra con código 1008.
                     6. B pide otro data token y siscom-api le responde 401 o
                        403 para ese GPS: renovar no devuelve el acceso.
                     7. Limpieza: A pausa el share y vuelve a asignar el GPS a
                        su unidad (POST /unit-devices). Si el guion aborta
                        antes, una trap EXIT lo reasigna; si tampoco pudiera,
                        ./local-stack/stack.sh seed lo restaura.
  todos            Corre los cuatro casos en ese orden; se detiene en el primero
                   que falle.

Prerrequisitos:
  - ./local-stack/stack.sh up hecho (admin-api :${ADMIN_PORT} y siscom-api
    :${SISCOM_PORT} responden 200 en /health).
  - local-stack/.env presente (lo genera \`stack.sh up\`).
  - En el host: curl, python3 con el paquete websockets, y perl.

Techo de tiempo: ${E2E_TECHO_S} s por ejecución (variable TEAMS_E2E_TIMEOUT,
180 por defecto), impuesto con perl alarm. Si se agota, el guion imprime
"techo agotado" y sale con 142.

Códigos de salida:
  0    pasa: todas las aserciones del caso se cumplen.
  1    falla una aserción (el mensaje dice cuál y en qué paso).
  2    uso incorrecto (caso desconocido o TEAMS_E2E_TIMEOUT no es un entero > 0).
  142  se agotó el techo de tiempo (perl alarm → SIGALRM).
AYUDA
}

cmd_e2e_pause() {
  local caso=corte
  case "${1:-}" in
    -h | --help) e2e_pause_help; return 0 ;;
    "") ;;
    extension | valkey-caido | reasignar-gps | todos) caso=$1 ;;
    *)
      echo "❌ caso desconocido: $1" >&2
      e2e_pause_help >&2
      return 2
      ;;
  esac
  case "$E2E_TECHO_S" in
    "" | *[!0-9]* | 0)
      # alarm 0 desactivaría el techo: se rechaza en vez de correr sin límite.
      echo "❌ TEAMS_E2E_TIMEOUT debe ser un entero > 0 (segundos): '$E2E_TECHO_S'" >&2
      return 2
      ;;
  esac
  command -v perl >/dev/null || { echo "❌ falta perl en el host" >&2; return 1; }

  e2e_abre_evidencia || return 1

  local rc=0
  perl -e 'alarm shift; exec @ARGV or die "exec: $!\n"' \
    "$E2E_TECHO_S" "$SELF" _e2e-pause-run "$caso" || rc=$?
  if [ "$rc" -eq "$E2E_SALIDA_TECHO" ]; then
    echo "❌ e2e-pause $caso: techo agotado (${E2E_TECHO_S} s, perl alarm → SIGALRM)" >&2
  fi
  return "$rc"
}

# ── Pasos con marca de tiempo y llamadas HTTP (solo 127.0.0.1) ──────────────
# Reloj del guion: "ISO-8601 UTC con ms" y "epoch en ms", de una sola lectura.
# python3 porque el `date` de macOS no da milisegundos (no tiene %N).
e2e_reloj() {
  python3 -c 'from datetime import datetime, timezone
n = datetime.now(timezone.utc)
print(n.isoformat(timespec="milliseconds").replace("+00:00", "Z"), int(n.timestamp() * 1000))'
}
e2e_ts() { local ts _ms; read -r ts _ms < <(e2e_reloj); printf '%s' "$ts"; }
e2e_paso() { printf '[%s] %s\n' "$(e2e_ts)" "$*"; }
e2e_falla() { printf '[%s] ❌ %s\n' "$(e2e_ts)" "$*" >&2; return 1; }

# step N TEXTO: imprime "[ISO-8601 UTC con ms] paso N: TEXTO" y guarda el epoch
# (ms) del paso en E2E_PASO_MS[N] para calcular deltas con e2e_delta_ms.
# Arreglo indexado (no asociativo): el bash 3.2 de macOS no tiene `declare -A`.
E2E_PASO_MS=()
step() {
  local n=${1:?step N TEXTO} ts ms
  shift
  [[ "$n" =~ ^[0-9]+$ ]] || { e2e_falla "step: el número de paso debe ser entero: '$n'"; return 1; }
  read -r ts ms < <(e2e_reloj) || { e2e_falla "step: python3 no dio la hora"; return 1; }
  E2E_PASO_MS[n]=$ms
  printf '[%s] paso %s: %s\n' "$ts" "$n" "$*"
}

# e2e_delta_ms DESDE [HASTA]: milisegundos entre el paso DESDE y el paso HASTA
# (o ahora, si se omite). Falla si algún paso no se registró con `step`.
e2e_delta_ms() {
  local desde=${E2E_PASO_MS[${1:?e2e_delta_ms DESDE [HASTA]}]:-} hasta _ts
  [ -n "$desde" ] || { e2e_falla "e2e_delta_ms: el paso $1 no se registró"; return 1; }
  if [ -n "${2:-}" ]; then
    hasta=${E2E_PASO_MS[$2]:-}
    [ -n "$hasta" ] || { e2e_falla "e2e_delta_ms: el paso $2 no se registró"; return 1; }
  else
    read -r _ts hasta < <(e2e_reloj)
  fi
  printf '%s' $((hasta - desde))
}

# e2e_corto TOKEN: como mucho 12 caracteres de un token, para la evidencia.
e2e_corto() {
  if [ "${#1}" -gt 12 ]; then printf '%s…' "${1:0:12}"; else printf '%s' "$1"; fi
}

# Filtro de toda la salida de e2e-pause (stdout y stderr, antes del log): un
# JWT (access token de Cognito) o un PASETO (data token) que se cuele en un
# cuerpo de respuesta o en un mensaje de error queda en 12 caracteres + "…".
e2e_censura() {
  perl -pe 'BEGIN { $| = 1 }
    s{(eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|v[1-4]\.(?:public|local)\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?)}{substr($1, 0, 12) . "\xe2\x80\xa6"}ge'
}

# Evidencia: local-stack/e2e-evidence/e2e-pause-<ts>.log (ignorada por git).
# TEAMS_E2E_EVIDENCIA_DIR la redirige (las pruebas usan un directorio temporal).
E2E_EVIDENCIA_DIR="${TEAMS_E2E_EVIDENCIA_DIR:-$PWD/e2e-evidence}"

# e2e_abre_evidencia: desde aquí, stdout y stderr del guion pasan por
# e2e_censura y `tee`: se ven en la terminal (cada uno en su flujo) y quedan
# en el log. Deja la ruta en E2E_LOG.
e2e_abre_evidencia() {
  local sello
  sello=$(python3 -c 'from datetime import datetime, timezone
n = datetime.now(timezone.utc)
print(n.strftime("%Y%m%dT%H%M%S") + f"{n.microsecond // 1000:03d}Z")') ||
    { echo "❌ python3 no dio la hora para nombrar la evidencia" >&2; return 1; }
  mkdir -p "$E2E_EVIDENCIA_DIR" ||
    { echo "❌ no se pudo crear $E2E_EVIDENCIA_DIR" >&2; return 1; }
  E2E_LOG="$E2E_EVIDENCIA_DIR/e2e-pause-${sello}.log"
  : >"$E2E_LOG" || { echo "❌ no se pudo escribir $E2E_LOG" >&2; return 1; }
  exec > >(e2e_censura | tee -a "$E2E_LOG") 2> >(e2e_censura | tee -a "$E2E_LOG" >&2)
  echo "evidencia: $E2E_LOG"
}

# UUID canónico: lo que sale de la API se valida antes de ir a una URL o a SQL.
e2e_es_uuid() {
  [[ "$1" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]
}

# e2e_admin METODO RUTA TOKEN [CUERPO] → E2E_CODE y E2E_BODY.
# La base es siempre http://127.0.0.1:${ADMIN_PORT}/api/v1: ningún otro host.
# E2E_ADMIN_MAX_S acota la llamada (0 = sin límite propio: manda perl alarm).
E2E_ADMIN_MAX_S=0
e2e_admin() {
  local metodo=$1 ruta=$2 token=$3 cuerpo=${4:-} salida
  local -a args=(-sS --max-time "$E2E_ADMIN_MAX_S" -X "$metodo" -H "Authorization: Bearer ${token}" -w $'\n%{http_code}')
  if [ -n "$cuerpo" ]; then
    args+=(-H 'Content-Type: application/json' -d "$cuerpo")
  fi
  salida=$(curl "${args[@]}" "http://127.0.0.1:${ADMIN_PORT}/api/v1${ruta}") ||
    { e2e_falla "curl $metodo $ruta no conectó con 127.0.0.1:${ADMIN_PORT}"; return 1; }
  E2E_CODE=${salida##*$'\n'}
  E2E_BODY=${salida%$'\n'*}
}

# e2e_espera CODIGO DESCRIPCION: falla si la última llamada no dio CODIGO.
e2e_espera() {
  [ "$E2E_CODE" = "$1" ] && return 0
  e2e_falla "$2: se esperaba HTTP $1 y llegó $E2E_CODE: ${E2E_BODY:0:300}"
}

# e2e_campo EXPRESION: evalúa EXPRESION de Python sobre E2E_BODY (como `json`).
e2e_campo() { printf '%s' "$E2E_BODY" | json "$1" 2>/dev/null; }

# ── Preparación idempotente (NEXUS-S3-05c-a T3) ─────────────────────────────
# A crea un team nuevo (sufijo con marca de tiempo: se repite sin `reset`),
# invita a B y B acepta. Pertenecer no es compartir: B no ve shares todavía.
# La unidad sale de shareable-units de A y su device_ref de teams-local-postgres.
# Deja en globales: E2E_A_TOKEN, E2E_B_TOKEN, E2E_A_USER, E2E_B_USER,
# E2E_TEAM_ID, E2E_TEAM_NAME, E2E_A_MEMBER, E2E_B_MEMBER, E2E_UNIT_ID,
# E2E_DEVICE_REF.
e2e_setup() {
  local sesion sello caduca token

  e2e_paso "preparación: login de A (a@teams.example.com)"
  sesion=$(login a@teams.example.com) || { e2e_falla "login de A no conectó con 127.0.0.1:${ADMIN_PORT}"; return 1; }
  if ! E2E_A_TOKEN=$(printf '%s' "$sesion" | json 'd["access_token"]' 2>/dev/null) ||
    ! E2E_A_USER=$(printf '%s' "$sesion" | json 'd["user"]["id"]' 2>/dev/null); then
    e2e_falla "login de A sin access_token: ${sesion:0:300}"
    return 1
  fi

  e2e_paso "preparación: login de B (b@teams.example.com)"
  sesion=$(login b@teams.example.com) || { e2e_falla "login de B no conectó con 127.0.0.1:${ADMIN_PORT}"; return 1; }
  if ! E2E_B_TOKEN=$(printf '%s' "$sesion" | json 'd["access_token"]' 2>/dev/null) ||
    ! E2E_B_USER=$(printf '%s' "$sesion" | json 'd["user"]["id"]' 2>/dev/null); then
    e2e_falla "login de B sin access_token: ${sesion:0:300}"
    return 1
  fi

  sello=$(perl -MTime::HiRes=time -MPOSIX=strftime -e \
    '$t=time; printf "%s%03d", strftime("%Y%m%dT%H%M%S", gmtime $t), ($t-int $t)*1000')
  E2E_TEAM_NAME="e2e-pause ${sello}-$$"
  e2e_admin POST /teams "$E2E_A_TOKEN" \
    "{\"name\":\"${E2E_TEAM_NAME}\",\"type\":\"FRIENDS\"}" || return 1
  e2e_espera 201 "A crea el team" || return 1
  E2E_TEAM_ID=$(e2e_campo 'd["data"]["id"]')
  e2e_es_uuid "$E2E_TEAM_ID" || { e2e_falla "POST /teams sin id: ${E2E_BODY:0:300}"; return 1; }
  e2e_paso "preparación: A creó el team '${E2E_TEAM_NAME}' (${E2E_TEAM_ID})"

  caduca=$(python3 -c 'import datetime as t; print((t.datetime.now(t.timezone.utc)+t.timedelta(hours=1)).isoformat())')
  e2e_admin POST "/teams/${E2E_TEAM_ID}/invites" "$E2E_A_TOKEN" \
    "{\"invite_method\":\"LINK\",\"invited_role\":\"MEMBER\",\"expires_at\":\"${caduca}\",\"max_uses\":1}" ||
    return 1
  e2e_espera 201 "A invita a B" || return 1
  token=$(e2e_campo 'd["data"]["token"]')
  [[ "$token" =~ ^[A-Za-z0-9_-]+$ ]] || { e2e_falla "invitación sin token usable"; return 1; }
  e2e_paso "preparación: A creó la invitación"

  # Ruta exacta de team_invites.py: router montado en /invites.
  e2e_admin POST "/invites/${token}/accept" "$E2E_B_TOKEN" || return 1
  e2e_espera 201 "B acepta la invitación" || return 1
  E2E_B_MEMBER=$(e2e_campo 'd["data"]["member_id"]')
  e2e_es_uuid "$E2E_B_MEMBER" || { e2e_falla "accept sin member_id"; return 1; }
  e2e_paso "preparación: B aceptó (member ${E2E_B_MEMBER})"

  e2e_admin GET "/teams/${E2E_TEAM_ID}/members" "$E2E_A_TOKEN" || return 1
  e2e_espera 200 "A lista los miembros" || return 1
  E2E_A_MEMBER=$(E2E_UID="$E2E_A_USER" e2e_campo \
    'next(m["id"] for m in d["data"] if m["user_id"] == __import__("os").environ["E2E_UID"])')
  e2e_es_uuid "$E2E_A_MEMBER" || { e2e_falla "A no aparece como miembro del team"; return 1; }

  # Pertenecer no es compartir: recién unido, B no ve ningún share.
  e2e_admin GET "/teams/${E2E_TEAM_ID}/shares" "$E2E_B_TOKEN" || return 1
  e2e_espera 200 "B lista los shares" || return 1
  [ "$(e2e_campo 'len(d["data"])')" = 0 ] ||
    { e2e_falla "B ya ve shares sin que A comparta: ${E2E_BODY:0:300}"; return 1; }
  e2e_paso "preparación: GET /teams/{id}/shares vacío para B (pertenecer no es compartir)"

  # La unidad sale de la API, nunca de un id fijo.
  e2e_admin GET "/teams/${E2E_TEAM_ID}/shareable-units" "$E2E_A_TOKEN" || return 1
  e2e_espera 200 "A lista sus unidades compartibles" || return 1
  E2E_UNIT_ID=$(e2e_campo 'd["data"][0]["unit_id"]') ||
    { e2e_falla "A no tiene unidades compartibles en el team"; return 1; }
  e2e_es_uuid "$E2E_UNIT_ID" || { e2e_falla "unit_id inválido: ${E2E_UNIT_ID}"; return 1; }

  # Como `evidence`: device_ref de la asignación vigente en teams-local-postgres.
  E2E_DEVICE_REF=$(docker exec teams-local-postgres psql -U siscom -d siscom_teams -tAc \
    "SELECT d.device_ref FROM unit_devices ud JOIN devices d ON d.device_id = ud.device_id
      WHERE ud.unit_id = '${E2E_UNIT_ID}' AND ud.unassigned_at IS NULL LIMIT 1") ||
    { e2e_falla "no se pudo leer device_ref en teams-local-postgres"; return 1; }
  E2E_DEVICE_REF=${E2E_DEVICE_REF//[[:space:]]/}
  e2e_es_uuid "$E2E_DEVICE_REF" ||
    { e2e_falla "la unidad ${E2E_UNIT_ID} no tiene equipo asignado"; return 1; }
  e2e_paso "preparación: unidad de A ${E2E_UNIT_ID} → device_ref ${E2E_DEVICE_REF}"
}

# ── Caso 1: corte por pausa (NEXUS-S3-05c-a T6) ─────────────────────────────
# Límite del DoD: pausa → 401 y pausa → cierre 1008, cada uno en ≤10 s.
E2E_CORTE_LIMITE_MS=10000
# Criterio 3 de 05d: el WS se cierra con 1008 en ≤7 s tras la revocación. Es una
# aserción aparte; la de 10 s para el 401 y el cierre se mantiene.
E2E_WS_LIMITE_MS=7000
# Cuánto se observa tras la pausa antes de rendirse. Es mayor que el límite
# para que, si el corte llega tarde, la evidencia muestre en cuánto llegó.
E2E_CORTE_VENTANA_S="${TEAMS_E2E_CORTE_VENTANA_S:-15}"
# Espera máxima al evento `open` del WebSocket.
E2E_WS_OPEN_S="${TEAMS_E2E_WS_OPEN_S:-15}"
# --deadline de ws_watch.py: apertura + pausa + ventana, con holgura.
E2E_WS_DEADLINE_S="${TEAMS_E2E_WS_DEADLINE_S:-60}"
# Dentro de la red de compose (ws_watch corre en teams-local-admin-api).
E2E_WS_BASE="ws://siscom-api:8000/api/v1/stream"

e2e_marca_ms() { local _ts ms; read -r _ts ms < <(e2e_reloj); printf '%s' "$ms"; }

# e2e_siscom_latest TOKEN → E2E_CODE y E2E_BODY de
# GET /api/v1/devices/{E2E_DEVICE_REF}/communications/latest en siscom-api.
# La base es siempre http://127.0.0.1:${SISCOM_PORT}: ningún otro host.
e2e_siscom_latest() {
  local salida
  salida=$(curl -sS --max-time 5 -H "Authorization: Bearer ${1}" -w $'\n%{http_code}' \
    "http://127.0.0.1:${SISCOM_PORT}/api/v1/devices/${E2E_DEVICE_REF}/communications/latest") ||
    { e2e_falla "curl communications/latest no conectó con 127.0.0.1:${SISCOM_PORT}"; return 1; }
  E2E_CODE=${salida##*$'\n'}
  E2E_BODY=${salida%$'\n'*}
}

# e2e_data_token TOKEN_COGNITO → E2E_DT con el data token (POST /auth/data-token).
e2e_data_token() {
  e2e_admin POST /auth/data-token "$1" || return 1
  e2e_espera 200 "POST /auth/data-token" || return 1
  E2E_DT=$(e2e_campo 'd["token"]')
  [ -n "$E2E_DT" ] || { e2e_falla "POST /auth/data-token sin token"; return 1; }
}

# e2e_asegura_corte ETIQUETA DESDE_MS HASTA_MS [LIMITE_MS] [ACCION]: imprime el
# delta desde ACCION (pausa por defecto) y falla si supera LIMITE_MS
# (E2E_CORTE_LIMITE_MS por defecto).
e2e_asegura_corte() {
  local delta=$(($3 - $2)) limite=${4:-$E2E_CORTE_LIMITE_MS} accion=${5:-pausa}
  if [ "$delta" -le "$limite" ]; then
    e2e_paso "✅ delta(${accion} → $1) = ${delta} ms ≤ ${limite} ms"
  else
    e2e_falla "delta(${accion} → $1) = ${delta} ms > ${limite} ms"
  fi
}

# e2e_ws_campo ARCHIVO EVENTO EXPRESION: EXPRESION de Python sobre la primera
# línea JSON de ws_watch con ese evento (vacío si no hay).
e2e_ws_campo() {
  E2E_EV="$2" python3 -c '
import json, os, sys
for linea in open(sys.argv[1], encoding="utf-8"):
    try:
        d = json.loads(linea)
    except ValueError:
        continue
    if d.get("event") == os.environ["E2E_EV"]:
        print(eval(sys.argv[2]))
        break' "$1" "$3" 2>/dev/null
}

# e2e_ws_corta PID: termina el vigía si sigue vivo (el --deadline lo acota igual).
e2e_ws_corta() { kill "$1" 2>/dev/null || true; wait "$1" 2>/dev/null || true; }

# Vigía del WS de B en curso: PID y log (los deja e2e_abre_ws_de_b).
E2E_WS_PID=
E2E_WS_LOG=

# e2e_suelta_ws: termina el vigía y borra su log.
e2e_suelta_ws() { e2e_ws_corta "$E2E_WS_PID"; rm -f "$E2E_WS_LOG"; }

# e2e_abre_ws_de_b: B abre el WS con ws_watch.py (websockets) dentro de
# teams-local-admin-api y con E2E_DT, que viaja por el entorno, nunca por argv.
# Registra el paso 3 cuando el WS está abierto.
e2e_abre_ws_de_b() {
  local fin
  E2E_WS_LOG=$(mktemp "${TMPDIR:-/tmp}/e2e-ws.XXXXXX") || { e2e_falla "mktemp falló"; return 1; }
  E2E_DATA_TOKEN="$E2E_DT" docker exec -i -e E2E_DATA_TOKEN teams-local-admin-api \
    python - "${E2E_WS_BASE}?device_ids=${E2E_DEVICE_REF}" --deadline "$E2E_WS_DEADLINE_S" \
    <"$PWD/e2e/ws_watch.py" >"$E2E_WS_LOG" &
  E2E_WS_PID=$!
  fin=$(($(e2e_marca_ms) + E2E_WS_OPEN_S * 1000))
  until [ -n "$(e2e_ws_campo "$E2E_WS_LOG" open '"sí"')" ]; do
    if ! kill -0 "$E2E_WS_PID" 2>/dev/null || [ "$(e2e_marca_ms)" -ge "$fin" ]; then
      e2e_falla "el WS de B no se abrió en ${E2E_WS_OPEN_S} s: $(head -c 300 "$E2E_WS_LOG")"
      e2e_suelta_ws
      return 1
    fi
    sleep 0.2
  done
  step 3 "B abrió el WS (subprotocolo $(e2e_ws_campo "$E2E_WS_LOG" open 'd.get("subprotocol")'))"
}

# e2e_mide_corte ACCION DESDE_MS: sondea communications/latest con el MISMO
# token de B hasta el 401 y, a la vez y con la misma ventana, vigila el cierre
# del WS (paso 5). Exige 401 y cierre 1008 en ≤10 s desde DESDE_MS. Deja el
# instante del cierre 1008 en E2E_T1008 (vacío si no llegó) y suelta el vigía.
e2e_mide_corte() {
  local accion=$1 desde=$2 t401="" fin codigo rc=0
  E2E_T1008=
  fin=$((desde + E2E_CORTE_VENTANA_S * 1000))
  while :; do
    if [ -z "$t401" ]; then
      e2e_siscom_latest "$E2E_DT" || { e2e_suelta_ws; return 1; }
      case "$E2E_CODE" in
        401)
          step 5 "B recibe HTTP 401 en communications/latest"
          t401=${E2E_PASO_MS[5]}
          ;;
        200) ;;
        *)
          e2e_suelta_ws
          e2e_falla "communications/latest tras la ${accion}: se esperaba 200 o 401 y llegó $E2E_CODE: ${E2E_BODY:0:300}"
          return 1
          ;;
      esac
    fi
    if [ -z "$E2E_T1008" ]; then
      codigo=$(e2e_ws_campo "$E2E_WS_LOG" close 'd.get("code")')
      if [ -n "$codigo" ]; then
        step 5 "el WS de B se cerró con código ${codigo} ($(e2e_ws_campo "$E2E_WS_LOG" close 'd.get("reason")'); t_epoch servidor-cliente $(e2e_ws_campo "$E2E_WS_LOG" close 'd["t_epoch"]'))"
        if [ "$codigo" != 1008 ]; then
          e2e_suelta_ws
          e2e_falla "el WS se cerró con ${codigo}, no con 1008"
          return 1
        fi
        E2E_T1008=${E2E_PASO_MS[5]}
      elif ! kill -0 "$E2E_WS_PID" 2>/dev/null; then
        # ws_watch salió sin cierre: rejected, error o timeout.
        e2e_falla "ws_watch terminó sin cierre: $(tail -c 300 "$E2E_WS_LOG")"
        e2e_suelta_ws
        return 1
      fi
    fi
    [ -n "$t401" ] && [ -n "$E2E_T1008" ] && break
    if [ "$(e2e_marca_ms)" -ge "$fin" ]; then
      e2e_suelta_ws
      [ -n "$t401" ] || e2e_falla "B no recibió 401 en ${E2E_CORTE_VENTANA_S} s tras la ${accion}"
      [ -n "$E2E_T1008" ] || e2e_falla "el WS de B no se cerró en ${E2E_CORTE_VENTANA_S} s tras la ${accion}"
      return 1
    fi
    sleep 0.25
  done

  wait "$E2E_WS_PID" || { e2e_falla "ws_watch salió con $? pese al cierre 1008"; rc=1; }
  rm -f "$E2E_WS_LOG"

  # Las dos se evalúan e imprimen siempre.
  e2e_asegura_corte "401" "$desde" "$t401" "" "$accion" || rc=1
  e2e_asegura_corte "cierre 1008" "$desde" "$E2E_T1008" "" "$accion" || rc=1
  return "$rc"
}

# e2e_case_pause: requiere e2e_setup. A comparte, B lee (200) y abre el WS, A
# pausa y en ≤10 s B recibe 401 en communications/latest y el cierre 1008.
e2e_case_pause() {
  local caduca t_pausa rc=0

  # 1. A comparte su unidad con el team, vigente una hora.
  caduca=$(python3 -c 'import datetime as t; print((t.datetime.now(t.timezone.utc)+t.timedelta(hours=1)).isoformat())')
  step 1 "A comparte la unidad ${E2E_UNIT_ID} (expires_at ${caduca})"
  e2e_admin POST "/teams/${E2E_TEAM_ID}/members/${E2E_A_MEMBER}/shares" "$E2E_A_TOKEN" \
    "{\"source_type\":\"vehicle\",\"unit_id\":\"${E2E_UNIT_ID}\",\"expires_at\":\"${caduca}\"}" ||
    return 1
  e2e_espera 201 "A comparte la unidad" || return 1
  E2E_SHARE_ID=$(e2e_campo 'd["data"]["id"]')
  e2e_es_uuid "$E2E_SHARE_ID" || { e2e_falla "POST shares sin id: ${E2E_BODY:0:300}"; return 1; }
  e2e_paso "share ${E2E_SHARE_ID} creado (status $(e2e_campo 'd["data"]["status"]'))"

  # 2. B pide su data token y lee la última posición: 200.
  e2e_data_token "$E2E_B_TOKEN" || return 1
  e2e_paso "B obtuvo data token $(e2e_corto "$E2E_DT")"
  e2e_siscom_latest "$E2E_DT" || return 1
  e2e_espera 200 "B lee communications/latest antes de la pausa" || return 1
  step 2 "B obtiene HTTP 200 en /devices/${E2E_DEVICE_REF}/communications/latest"

  # 3. B abre el WS.
  e2e_abre_ws_de_b || return 1

  # 4. A pausa. La marca se toma ANTES de mandar el PATCH: el delta medido es
  #    una cota superior del real.
  step 4 "A pausa el share ${E2E_SHARE_ID}"
  t_pausa=${E2E_PASO_MS[4]}
  e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
    '{"status":"paused"}' || { e2e_suelta_ws; return 1; }
  e2e_espera 200 "A pausa el share" || { e2e_suelta_ws; return 1; }
  e2e_paso "PATCH respondió 200 (status $(e2e_campo 'd["data"]["status"]'))"

  # 5. 401 y cierre 1008 en ≤10 s y, aparte, el criterio 3 de 05d: el cierre
  #    1008 en ≤7 s. Las tres aserciones se evalúan e imprimen siempre.
  e2e_mide_corte pausa "$t_pausa" || rc=1
  if [ -n "$E2E_T1008" ]; then
    e2e_asegura_corte "cierre 1008" "$t_pausa" "$E2E_T1008" "$E2E_WS_LIMITE_MS" || rc=1
  fi
  return "$rc"
}

# ── Caso 2: extensión sin corte (NEXUS-S3-05c-a T7) ─────────────────────────
# Vigencia "corta" con la que A comparte (o reanuda) antes de extender.
E2E_EXT_CORTO_S="${TEAMS_E2E_EXT_CORTO_S:-120}"
# Ventana de observación tras extender: ≥ 2×SCOPE_REVALIDATE_SECS. compose.yaml
# fija SCOPE_REVALIDATE_SECS=5 (→ 10 s); 12 s deja holgura para dos
# revalidaciones completas del scope en siscom-api.
E2E_EXT_MIN_S=12
E2E_EXT_OBSERVA_S="${TEAMS_E2E_EXT_OBSERVA_S:-$E2E_EXT_MIN_S}"
# Espacio entre sondeos de communications/latest.
E2E_EXT_SONDEO_S="${TEAMS_E2E_EXT_SONDEO_S:-1}"

# e2e_iso_en SEGUNDOS: ISO-8601 UTC de ahora + SEGUNDOS.
e2e_iso_en() {
  python3 -c 'import datetime as t, sys
print((t.datetime.now(t.timezone.utc) + t.timedelta(seconds=int(sys.argv[1]))).isoformat())' "$1"
}

# e2e_ext_suelta PID LOG: termina el vigía y borra su log (caminos de falla).
e2e_ext_suelta() { e2e_ws_corta "$1"; rm -f "$2"; }

# e2e_case_extension: requiere e2e_setup. A comparte (o reanuda, si E2E_SHARE_ID
# ya existe por el caso de corte) con un expires_at corto, B lee (200) y abre el
# WS, A extiende expires_at +1 h y, durante ≥ E2E_EXT_OBSERVA_S, cada sondeo de
# B da 200 tanto con el data token emitido ANTES de extender como con uno
# emitido después, y el WS sigue abierto. Al final el vigía cierra con 1000.
e2e_case_extension() {
  local corto largo ws_log ws_pid t_ext fin ahora sondeos=0 dt_antes dt_despues
  local close_after deadline cierre eco dt rc_ws=0

  corto=$(e2e_iso_en "$E2E_EXT_CORTO_S")
  largo=$(python3 -c 'import datetime as t, sys
print((t.datetime.fromisoformat(sys.argv[1]) + t.timedelta(hours=1)).isoformat())' "$corto")

  # 1. A comparte con vigencia corta, o reanuda el share pausado por el caso 1.
  if [ -n "${E2E_SHARE_ID:-}" ]; then
    step 1 "A reanuda el share ${E2E_SHARE_ID} con expires_at corto ${corto}"
    e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
      "{\"status\":\"active\",\"expires_at\":\"${corto}\"}" || return 1
    e2e_espera 200 "A reanuda el share" || return 1
  else
    step 1 "A comparte la unidad ${E2E_UNIT_ID} con expires_at corto ${corto}"
    e2e_admin POST "/teams/${E2E_TEAM_ID}/members/${E2E_A_MEMBER}/shares" "$E2E_A_TOKEN" \
      "{\"source_type\":\"vehicle\",\"unit_id\":\"${E2E_UNIT_ID}\",\"expires_at\":\"${corto}\"}" ||
      return 1
    e2e_espera 201 "A comparte la unidad" || return 1
    E2E_SHARE_ID=$(e2e_campo 'd["data"]["id"]')
    e2e_es_uuid "$E2E_SHARE_ID" || { e2e_falla "POST shares sin id: ${E2E_BODY:0:300}"; return 1; }
  fi
  [ "$(e2e_campo 'd["data"]["status"]')" = active ] ||
    { e2e_falla "el share no quedó activo: ${E2E_BODY:0:300}"; return 1; }
  e2e_paso "share ${E2E_SHARE_ID} activo (expires_at $(e2e_campo 'd["data"].get("expires_at")'))"

  # 2. B pide su data token (el de ANTES de extender) y lee: 200.
  e2e_data_token "$E2E_B_TOKEN" || return 1
  dt_antes=$E2E_DT
  e2e_paso "B obtuvo data token $(e2e_corto "$dt_antes") (antes de extender)"
  e2e_siscom_latest "$dt_antes" || return 1
  e2e_espera 200 "B lee communications/latest antes de extender" || return 1
  step 2 "B obtiene HTTP 200 en /devices/${E2E_DEVICE_REF}/communications/latest"

  # 3. B abre el WS. El vigía lo mantiene abierto `close_after` s y luego lo
  #    cierra él con 1000; si el servidor corta antes, el caso falla.
  close_after=$((E2E_EXT_OBSERVA_S + 10))
  deadline=$((close_after + 15))
  ws_log=$(mktemp "${TMPDIR:-/tmp}/e2e-ws.XXXXXX") || { e2e_falla "mktemp falló"; return 1; }
  E2E_DATA_TOKEN="$dt_antes" docker exec -i -e E2E_DATA_TOKEN teams-local-admin-api \
    python - "${E2E_WS_BASE}?device_ids=${E2E_DEVICE_REF}" \
    --deadline "$deadline" --close-after "$close_after" \
    <"$PWD/e2e/ws_watch.py" >"$ws_log" &
  ws_pid=$!
  fin=$(($(e2e_marca_ms) + E2E_WS_OPEN_S * 1000))
  until [ -n "$(e2e_ws_campo "$ws_log" open '"sí"')" ]; do
    if ! kill -0 "$ws_pid" 2>/dev/null || [ "$(e2e_marca_ms)" -ge "$fin" ]; then
      e2e_falla "el WS de B no se abrió en ${E2E_WS_OPEN_S} s: $(head -c 300 "$ws_log")"
      e2e_ext_suelta "$ws_pid" "$ws_log"
      return 1
    fi
    sleep 0.2
  done
  step 3 "B abrió el WS (subprotocolo $(e2e_ws_campo "$ws_log" open 'd.get("subprotocol")'))"

  # 4. A extiende: PATCH solo de expires_at, una hora más que la vigencia corta.
  step 4 "A extiende el share ${E2E_SHARE_ID}: expires_at ${corto} → ${largo} (+1 h)"
  t_ext=${E2E_PASO_MS[4]}
  e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
    "{\"expires_at\":\"${largo}\"}" || { e2e_ext_suelta "$ws_pid" "$ws_log"; return 1; }
  e2e_espera 200 "A extiende el share" || { e2e_ext_suelta "$ws_pid" "$ws_log"; return 1; }
  [ "$(e2e_campo 'd["data"]["status"]')" = active ] ||
    { e2e_falla "tras extender, el share no sigue activo: ${E2E_BODY:0:300}"; e2e_ext_suelta "$ws_pid" "$ws_log"; return 1; }
  e2e_paso "PATCH respondió 200 (status active, expires_at $(e2e_campo 'd["data"].get("expires_at")'))"

  # Un token emitido DESPUÉS de extender, para sondear con los dos.
  e2e_data_token "$E2E_B_TOKEN" || { e2e_ext_suelta "$ws_pid" "$ws_log"; return 1; }
  dt_despues=$E2E_DT
  e2e_paso "B obtuvo data token $(e2e_corto "$dt_despues") (después de extender)"

  # 5. Durante ≥ E2E_EXT_OBSERVA_S desde la extensión: cada sondeo da 200 con
  #    ambos tokens y el WS sigue abierto (sin evento close). La marca se toma
  #    al EMPEZAR cada sondeo: el último empieza ya cumplida la ventana.
  fin=$((t_ext + E2E_EXT_OBSERVA_S * 1000))
  while :; do
    ahora=$(e2e_marca_ms)
    for dt in "$dt_antes" "$dt_despues"; do
      e2e_siscom_latest "$dt" || { e2e_ext_suelta "$ws_pid" "$ws_log"; return 1; }
      if [ "$E2E_CODE" != 200 ]; then
        e2e_falla "sondeo $((sondeos + 1)) a $(e2e_delta_ms 4) ms de extender: token $(e2e_corto "$dt") recibió HTTP $E2E_CODE, se esperaba 200: ${E2E_BODY:0:300}"
        e2e_ext_suelta "$ws_pid" "$ws_log"
        return 1
      fi
    done
    sondeos=$((sondeos + 1))
    cierre=$(e2e_ws_campo "$ws_log" close 'd.get("code")')
    if [ -n "$cierre" ]; then
      e2e_falla "el WS de B se cerró con ${cierre} a $(e2e_delta_ms 4) ms de extender; debía seguir abierto"
      e2e_ext_suelta "$ws_pid" "$ws_log"
      return 1
    fi
    if ! kill -0 "$ws_pid" 2>/dev/null || [ -n "$(e2e_ws_campo "$ws_log" client_close '"sí"')" ]; then
      e2e_falla "el vigía del WS terminó antes de acabar la observación: $(tail -c 300 "$ws_log")"
      e2e_ext_suelta "$ws_pid" "$ws_log"
      return 1
    fi
    [ "$ahora" -ge "$fin" ] && break
    sleep "$E2E_EXT_SONDEO_S"
  done
  step 5 "B siguió con HTTP 200 en ${sondeos} sondeos (token de antes y de después de extender) durante $((ahora - t_ext)) ms (inicio del último sondeo) ≥ $((E2E_EXT_OBSERVA_S * 1000)) ms; el WS sigue abierto, sin close"

  # 6. Cierre limpio: el vigía cierra con 1000 al cumplir close_after.
  wait "$ws_pid" || rc_ws=$?
  cierre=$(e2e_ws_campo "$ws_log" close 'd.get("code")')
  eco=$(e2e_ws_campo "$ws_log" client_close 'd.get("echo")')
  if [ "$rc_ws" -ne 0 ] || [ -n "$cierre" ] || [ -z "$eco" ]; then
    e2e_falla "el WS no se cerró de forma limpia (ws_watch salió con ${rc_ws}): $(tail -c 300 "$ws_log")"
    rm -f "$ws_log"
    return 1
  fi
  rm -f "$ws_log"
  step 6 "B cerró el WS de forma limpia (código 1000, eco del servidor ${eco})"
  e2e_paso "✅ extensión: sin 401 ni cierre 1008 durante $((ahora - t_ext)) ms"
}

# ── Caso 3: Valkey caído (NEXUS-S3-05c-a T8) ────────────────────────────────
# El ÚNICO contenedor que este caso para y arranca. Ningún otro nombre llega a
# `docker stop` ni a `docker start`.
E2E_VALKEY=teams-local-valkey
# Espera máxima a que el healthcheck de Valkey vuelva a `healthy`.
E2E_VALKEY_SANO_S="${TEAMS_E2E_VALKEY_SANO_S:-60}"
# "1" mientras teams-local-valkey está parado por este guion: lo mira la trap.
E2E_VALKEY_PARADO=

# Por qué el 401 solo no basta: Valkey corre sin persistencia (compose.yaml:
# --save "" --appendonly no). Al reiniciarse pierde TODAS las claves, y un token
# viejo de B da 401 aunque la revocación nunca se haya escrito. Lo que prueba
# el vaciado del outbox es que la marca dt:scope:<scope_ref>:revoked existe
# tras la emisión y que revocation_outbox ya no tiene filas de B.

# Estado de los contenedores teams-local-* salvo Valkey: id, nombre, estado e
# instante de arranque, como foreign_ps.
e2e_stack_ps_sin_valkey() {
  local ids
  ids=$(docker ps -aq --filter name=teams-local-)
  [ -n "$ids" ] || return 0
  # shellcheck disable=SC2086
  docker inspect --format '{{.Id}} {{.Name}} {{.State.Status}} {{.State.StartedAt}}' $ids \
    | grep ' /teams-local-' | grep -v " /${E2E_VALKEY} " | sort
}

# Foto de todo lo que este caso NO puede tocar: ajenos y el resto del stack.
e2e_vecinos_ps() {
  printf '── ajenos\n%s\n── teams-local-* salvo %s\n%s\n' \
    "$(foreign_ps)" "$E2E_VALKEY" "$(e2e_stack_ps_sin_valkey)"
}

# Trap EXIT: si el guion aborta (falla, techo de perl alarm, Ctrl-C) con
# Valkey parado, lo vuelve a arrancar. Solo ese contenedor.
e2e_valkey_rescate() {
  [ -n "$E2E_VALKEY_PARADO" ] || return 0
  E2E_VALKEY_PARADO=
  echo "⚠️  el guion terminó con ${E2E_VALKEY} parado: docker start ${E2E_VALKEY}" >&2
  docker start "$E2E_VALKEY" >/dev/null 2>&1 ||
    echo "❌ no se pudo arrancar ${E2E_VALKEY}: hazlo a mano" >&2
}

# "<State.Status> <Health.Status>" de teams-local-valkey.
e2e_valkey_estado() {
  docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' \
    "$E2E_VALKEY" 2>/dev/null
}

# docker start teams-local-valkey y espera a `running healthy`.
e2e_valkey_arranca() {
  local fin estado
  docker start "$E2E_VALKEY" >/dev/null || { e2e_falla "docker start ${E2E_VALKEY} falló"; return 1; }
  E2E_VALKEY_PARADO=
  trap - EXIT
  fin=$(($(e2e_marca_ms) + E2E_VALKEY_SANO_S * 1000))
  while :; do
    estado=$(e2e_valkey_estado)
    [ "$estado" = "running healthy" ] && return 0
    if [ "$(e2e_marca_ms)" -ge "$fin" ]; then
      e2e_falla "${E2E_VALKEY} no quedó healthy en ${E2E_VALKEY_SANO_S} s (estado: ${estado})"
      return 1
    fi
    sleep 0.5
  done
}

# e2e_psql SQL: una consulta en teams-local-postgres, salida sin adornos.
e2e_psql() {
  docker exec teams-local-postgres psql -U siscom -d siscom_teams -tAc "$1"
}

# Filas de B que siguen en revocation_outbox (pendientes de escribir en Valkey).
e2e_outbox_de_b() {
  local n
  n=$(e2e_psql "SELECT count(*) FROM revocation_outbox WHERE viewer_user_id = '${E2E_B_USER}'") ||
    { e2e_falla "psql en teams-local-postgres no leyó revocation_outbox"; return 1; }
  n=${n//[[:space:]]/}
  [[ "$n" =~ ^[0-9]+$ ]] || { e2e_falla "revocation_outbox: conteo inesperado '${n}'"; return 1; }
  printf '%s' "$n"
}

# e2e_valkey_cli ARGS…: valkey-cli como dt_resolver (el usuario de solo
# lectura de siscom-api) dentro de teams-local-valkey. La contraseña sale de
# local-stack/.env y viaja por el entorno, nunca por argv.
e2e_valkey_cli() {
  REDISCLI_AUTH="$E2E_VALKEY_PW" VALKEYCLI_AUTH="$E2E_VALKEY_PW" \
    docker exec -e REDISCLI_AUTH -e VALKEYCLI_AUTH "$E2E_VALKEY" \
    valkey-cli --user dt_resolver --no-auth-warning "$@"
}

# e2e_valkey_existe CLAVE → "0" o "1" (falla si valkey-cli no da un entero).
e2e_valkey_existe() {
  local n
  n=$(e2e_valkey_cli EXISTS "$1") || { e2e_falla "valkey-cli EXISTS $1 falló: ${n:0:200}"; return 1; }
  n=${n//[[:space:]]/}
  [[ "$n" =~ ^[01]$ ]] || { e2e_falla "valkey-cli EXISTS $1 respondió '${n:0:200}'"; return 1; }
  printf '%s' "$n"
}

# e2e_dt_scope_ref TOKEN → scope_ref del data token (PASETO v4.public: el
# cuerpo es base64url(mensaje || firma de 64 bytes)). Solo lee el claim, no
# verifica la firma: eso lo hace siscom-api. El token va por el entorno.
e2e_dt_scope_ref() {
  E2E_TOK="$1" python3 -c '
import base64, json, os
p = os.environ["E2E_TOK"].split(".")
assert p[0] == "v4" and p[1] == "public"
b = base64.urlsafe_b64decode(p[2] + "=" * (-len(p[2]) % 4))
print(json.loads(b[:-64])["scope_ref"])' 2>/dev/null
}

# e2e_case_valkey_down: requiere e2e_setup. Foto de los vecinos antes y
# después; entre medias, los seis pasos. Si un vecino cambió, falla.
e2e_case_valkey_down() {
  local antes despues rc=0

  E2E_VALKEY_PW=$(sed -n 's/^VALKEY_RESOLVER_PASSWORD=//p' "$ENV_FILE" 2>/dev/null | tail -n 1) || true
  [ -n "$E2E_VALKEY_PW" ] ||
    { e2e_falla "falta VALKEY_RESOLVER_PASSWORD en local-stack/${ENV_FILE}"; return 1; }

  antes=$(e2e_vecinos_ps) || { e2e_falla "no se pudo leer docker ps antes del caso"; return 1; }
  e2e_paso "foto de contenedores antes (ajenos y teams-local-* salvo ${E2E_VALKEY}): $(printf '%s\n' "$antes" | grep -c ' /' || true) contenedores"

  e2e_valkey_caido_pasos || rc=1

  # Si un paso falló con Valkey parado, se arranca aquí (la trap queda para
  # abortos) para que la foto de después vea el stack como estaba.
  if [ -n "$E2E_VALKEY_PARADO" ]; then
    e2e_valkey_arranca || rc=1
  fi

  despues=$(e2e_vecinos_ps) || { e2e_falla "no se pudo leer docker ps después del caso"; return 1; }
  if [ "$antes" = "$despues" ]; then
    e2e_paso "✅ docker ps: solo se tocó ${E2E_VALKEY}; ningún otro contenedor cambió"
  else
    e2e_falla "docker ps: cambiaron contenedores distintos de ${E2E_VALKEY}"
    diff <(echo "$antes") <(echo "$despues") >&2 || true
    rc=1
  fi
  return "$rc"
}

e2e_valkey_caido_pasos() {
  local caduca dt_antes ref_antes ref_nuevo n estado campo rc=0

  # 1. A comparte (o reanuda el share de los casos anteriores) y B lee: 200.
  caduca=$(e2e_iso_en 3600)
  if [ -n "${E2E_SHARE_ID:-}" ]; then
    step 1 "A reanuda el share ${E2E_SHARE_ID} (expires_at ${caduca})"
    e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
      "{\"status\":\"active\",\"expires_at\":\"${caduca}\"}" || return 1
    e2e_espera 200 "A reanuda el share" || return 1
  else
    step 1 "A comparte la unidad ${E2E_UNIT_ID} (expires_at ${caduca})"
    e2e_admin POST "/teams/${E2E_TEAM_ID}/members/${E2E_A_MEMBER}/shares" "$E2E_A_TOKEN" \
      "{\"source_type\":\"vehicle\",\"unit_id\":\"${E2E_UNIT_ID}\",\"expires_at\":\"${caduca}\"}" ||
      return 1
    e2e_espera 201 "A comparte la unidad" || return 1
    E2E_SHARE_ID=$(e2e_campo 'd["data"]["id"]')
    e2e_es_uuid "$E2E_SHARE_ID" || { e2e_falla "POST shares sin id: ${E2E_BODY:0:300}"; return 1; }
  fi
  [ "$(e2e_campo 'd["data"]["status"]')" = active ] ||
    { e2e_falla "el share no quedó activo: ${E2E_BODY:0:300}"; return 1; }
  e2e_data_token "$E2E_B_TOKEN" || return 1
  dt_antes=$E2E_DT
  ref_antes=$(e2e_dt_scope_ref "$dt_antes")
  e2e_es_uuid "$ref_antes" ||
    { e2e_falla "no se pudo leer scope_ref del data token de B"; return 1; }
  e2e_siscom_latest "$dt_antes" || return 1
  e2e_espera 200 "B lee communications/latest antes de parar Valkey" || return 1
  e2e_paso "B obtiene HTTP 200 en /devices/${E2E_DEVICE_REF}/communications/latest (data token $(e2e_corto "$dt_antes"), scope_ref ${ref_antes})"
  n=$(e2e_outbox_de_b) || return 1
  [ "$n" = 0 ] || { e2e_falla "revocation_outbox ya tenía ${n} filas de B antes de parar Valkey"; return 1; }

  # 2. Se para SOLO teams-local-valkey. La trap va antes del stop: si el guion
  #    aborta a partir de aquí, Valkey vuelve a arrancar.
  step 2 "docker stop ${E2E_VALKEY}"
  E2E_VALKEY_PARADO=1
  trap e2e_valkey_rescate EXIT
  docker stop "$E2E_VALKEY" >/dev/null || { e2e_falla "docker stop ${E2E_VALKEY} falló"; return 1; }
  estado=$(e2e_valkey_estado)
  [ "${estado%% *}" != running ] ||
    { e2e_falla "${E2E_VALKEY} sigue corriendo tras docker stop (${estado})"; return 1; }
  e2e_paso "${E2E_VALKEY} parado (estado: ${estado})"

  # 3. A pausa con Valkey caído: el commit no depende de Valkey → 2xx.
  step 3 "A pausa el share ${E2E_SHARE_ID} con ${E2E_VALKEY} parado"
  e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
    '{"status":"paused"}' || return 1
  [[ "$E2E_CODE" =~ ^2[0-9][0-9]$ ]] ||
    { e2e_falla "A pausa con Valkey caído: se esperaba 2xx y llegó $E2E_CODE: ${E2E_BODY:0:300}"; return 1; }
  e2e_paso "PATCH respondió ${E2E_CODE} (status $(e2e_campo 'd["data"]["status"]')): el commit no dependió de Valkey"

  # 4. La revocación de B quedó en el outbox, pendiente de escribir en Valkey.
  n=$(e2e_outbox_de_b) || return 1
  [ "$n" -ge 1 ] ||
    { e2e_falla "revocation_outbox no tiene filas pendientes de B tras la pausa"; return 1; }
  step 4 "revocation_outbox: ${n} fila(s) pendiente(s) de B (motivo $(e2e_psql "SELECT string_agg(DISTINCT reason, ',') FROM revocation_outbox WHERE viewer_user_id = '${E2E_B_USER}'" | tr -d '[:space:]'))"

  # 5. Arranca Valkey y espera al healthcheck. Vuelve vacío: sin persistencia.
  step 5 "docker start ${E2E_VALKEY}"
  e2e_valkey_arranca || return 1
  e2e_paso "${E2E_VALKEY} healthy"
  n=$(e2e_valkey_existe "dt:scope:${ref_antes}:revoked") || return 1
  [ "$n" = 0 ] ||
    { e2e_falla "dt:scope:${ref_antes}:revoked ya existe antes de la emisión: no se puede atribuir al vaciado del outbox"; return 1; }
  e2e_paso "Valkey volvió sin claves (sin persistencia): EXISTS dt:scope:${ref_antes}:revoked = 0 antes de emitir"

  # 6. La siguiente emisión de B vacía el outbox antes de emitir.
  step 6 "B pide POST /auth/data-token"
  e2e_data_token "$E2E_B_TOKEN" || return 1
  ref_nuevo=$(e2e_dt_scope_ref "$E2E_DT")
  e2e_es_uuid "$ref_nuevo" ||
    { e2e_falla "no se pudo leer scope_ref del data token nuevo de B"; return 1; }
  e2e_paso "B obtuvo data token $(e2e_corto "$E2E_DT") (scope_ref ${ref_nuevo})"

  # Aserciones: todas se evalúan e imprimen siempre.
  if n=$(e2e_outbox_de_b) && [ "$n" = 0 ]; then
    e2e_paso "✅ revocation_outbox sin filas pendientes de B tras la emisión"
  else
    e2e_falla "revocation_outbox sigue con ${n:-?} fila(s) de B tras la emisión"
    rc=1
  fi
  if n=$(e2e_valkey_existe "dt:scope:${ref_antes}:revoked") && [ "$n" = 1 ]; then
    e2e_paso "✅ valkey-cli --user dt_resolver EXISTS dt:scope:${ref_antes}:revoked = 1"
  else
    e2e_falla "EXISTS dt:scope:${ref_antes}:revoked = ${n:-?}, se esperaba 1: el vaciado del outbox no escribió la marca"
    rc=1
  fi
  if campo=$(e2e_valkey_cli HGET "dt:scope:${ref_nuevo}:dev" "$E2E_DEVICE_REF") &&
    [ -z "${campo//[[:space:]]/}" ]; then
    e2e_paso "✅ HGET dt:scope:${ref_nuevo}:dev ${E2E_DEVICE_REF} vacío: el scope nuevo de B no incluye la unidad"
  else
    e2e_falla "el scope nuevo de B incluye ${E2E_DEVICE_REF} (o valkey-cli falló): ${campo:0:200}"
    rc=1
  fi
  E2E_CODE=
  if e2e_siscom_latest "$E2E_DT" && [[ "$E2E_CODE" =~ ^40[13]$ ]]; then
    e2e_paso "✅ siscom-api responde ${E2E_CODE} a B con el token nuevo para ${E2E_DEVICE_REF}"
  else
    e2e_falla "siscom-api con el token nuevo de B: se esperaba 401 o 403 y llegó ${E2E_CODE:-?}: ${E2E_BODY:0:300}"
    rc=1
  fi
  return "$rc"
}

# ── Caso 4: quitarle el GPS a la unidad (NEXUS-S3-BLK-02 T9) ────────────────
# GPS (device_id) que este guion desasignó y aún no ha devuelto a E2E_UNIT_ID.
# Vacío si no hay nada que restaurar: lo mira la trap.
E2E_GPS_QUITADO=

# e2e_gps_vigente: lee por la API la asignación activa de E2E_DEVICE_REF en
# E2E_UNIT_ID. Deja E2E_ASIGNACION_ID y E2E_GPS_ID, vacíos si no hay ninguna.
# Falla solo si la API no respondió 200.
e2e_gps_vigente() {
  local fila
  E2E_ASIGNACION_ID=
  E2E_GPS_ID=
  e2e_admin GET /unit-devices "$E2E_A_TOKEN" || return 1
  e2e_espera 200 "A lista sus asignaciones de GPS" || return 1
  fila=$(E2E_U="$E2E_UNIT_ID" E2E_R="$E2E_DEVICE_REF" e2e_campo \
    'next((x["id"] + " " + x["device_id"] for x in d if (x["unit_id"], x["device_ref"]) == tuple(map(__import__("os").environ.get, ("E2E_U", "E2E_R")))), "")') ||
    { e2e_falla "GET /unit-devices: respuesta ilegible: ${E2E_BODY:0:300}"; return 1; }
  read -r E2E_ASIGNACION_ID E2E_GPS_ID <<<"$fila" || true
}

# e2e_gps_devuelve: A vuelve a asignar el GPS a su unidad. No hace nada si la
# asignación sigue vigente (p. ej. el DELETE no llegó a aplicarse).
e2e_gps_devuelve() {
  local gps=$E2E_GPS_QUITADO
  e2e_gps_vigente || return 1
  if [ -z "$E2E_ASIGNACION_ID" ]; then
    e2e_admin POST /unit-devices "$E2E_A_TOKEN" \
      "{\"unit_id\":\"${E2E_UNIT_ID}\",\"device_id\":\"${gps}\"}" || return 1
    e2e_espera 201 "A vuelve a asignar el GPS a su unidad" || return 1
  fi
  E2E_GPS_QUITADO=
}

# Trap EXIT: si el guion aborta (falla, techo de perl alarm, Ctrl-C) con la
# unidad de A sin GPS, se lo devuelve. Cada llamada va acotada: aquí la alarma
# ya saltó y no hay otro techo.
e2e_gps_rescate() {
  [ -n "$E2E_GPS_QUITADO" ] || return 0
  echo "⚠️  el guion terminó con la unidad de A sin GPS: se vuelve a asignar" >&2
  E2E_ADMIN_MAX_S=10
  e2e_gps_devuelve ||
    echo "❌ no se pudo devolver el GPS: corre ./local-stack/stack.sh seed" >&2
}

# e2e_case_reasignar_gps: requiere e2e_setup. Corre los pasos y, pase lo que
# pase, deja el share pausado y el GPS otra vez en la unidad de A.
e2e_case_reasignar_gps() {
  local rc=0
  e2e_reasignar_gps_pasos || rc=1
  [ -n "$E2E_GPS_QUITADO" ] || return "$rc"

  # 7. Primero la pausa: con el share activo, devolver el GPS reabriría a B.
  step 7 "limpieza: A pausa el share ${E2E_SHARE_ID} y vuelve a asignar el GPS a la unidad ${E2E_UNIT_ID}"
  { e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
    '{"status":"paused"}' && e2e_espera 200 "A pausa el share al limpiar"; } || rc=1
  if e2e_gps_devuelve; then
    trap - EXIT
    e2e_paso "GPS de vuelta en la unidad ${E2E_UNIT_ID}"
  else
    rc=1 # la trap EXIT lo reintenta
  fi
  return "$rc"
}

e2e_reasignar_gps_pasos() {
  local caduca t_quita rc=0

  # 1. A comparte (o reanuda el share de los casos anteriores).
  caduca=$(e2e_iso_en 3600)
  if [ -n "${E2E_SHARE_ID:-}" ]; then
    step 1 "A reanuda el share ${E2E_SHARE_ID} (expires_at ${caduca})"
    e2e_admin PATCH "/teams/${E2E_TEAM_ID}/shares/${E2E_SHARE_ID}" "$E2E_A_TOKEN" \
      "{\"status\":\"active\",\"expires_at\":\"${caduca}\"}" || return 1
    e2e_espera 200 "A reanuda el share" || return 1
  else
    step 1 "A comparte la unidad ${E2E_UNIT_ID} (expires_at ${caduca})"
    e2e_admin POST "/teams/${E2E_TEAM_ID}/members/${E2E_A_MEMBER}/shares" "$E2E_A_TOKEN" \
      "{\"source_type\":\"vehicle\",\"unit_id\":\"${E2E_UNIT_ID}\",\"expires_at\":\"${caduca}\"}" ||
      return 1
    e2e_espera 201 "A comparte la unidad" || return 1
    E2E_SHARE_ID=$(e2e_campo 'd["data"]["id"]')
    e2e_es_uuid "$E2E_SHARE_ID" || { e2e_falla "POST shares sin id: ${E2E_BODY:0:300}"; return 1; }
  fi
  [ "$(e2e_campo 'd["data"]["status"]')" = active ] ||
    { e2e_falla "el share no quedó activo: ${E2E_BODY:0:300}"; return 1; }

  # 2. B pide su data token y lee la última posición: 200.
  e2e_data_token "$E2E_B_TOKEN" || return 1
  e2e_paso "B obtuvo data token $(e2e_corto "$E2E_DT")"
  e2e_siscom_latest "$E2E_DT" || return 1
  e2e_espera 200 "B lee communications/latest antes de quitar el GPS" || return 1
  step 2 "B obtiene HTTP 200 en /devices/${E2E_DEVICE_REF}/communications/latest"

  # La asignación sale de la API, nunca de un id fijo. Antes de abrir el WS:
  # si falla no hay vigía que soltar.
  e2e_gps_vigente || return 1
  if ! e2e_es_uuid "$E2E_ASIGNACION_ID" || ! [[ "$E2E_GPS_ID" =~ ^[A-Za-z0-9_-]+$ ]]; then
    e2e_falla "la unidad ${E2E_UNIT_ID} no tiene una asignación de GPS vigente en GET /unit-devices"
    return 1
  fi

  # 3. B abre el WS.
  e2e_abre_ws_de_b || return 1

  # 4. A desasigna el GPS; el share sigue activo. La trap va antes del DELETE,
  #    y la marca también: el delta es una cota superior del real.
  E2E_GPS_QUITADO=$E2E_GPS_ID
  trap e2e_gps_rescate EXIT
  step 4 "A desasigna el GPS de la unidad compartida (DELETE /unit-devices/${E2E_ASIGNACION_ID})"
  t_quita=${E2E_PASO_MS[4]}
  e2e_admin DELETE "/unit-devices/${E2E_ASIGNACION_ID}" "$E2E_A_TOKEN" ||
    { e2e_suelta_ws; return 1; }
  e2e_espera 200 "A desasigna el GPS" || { e2e_suelta_ws; return 1; }
  e2e_paso "DELETE respondió 200 (el share ${E2E_SHARE_ID} no se pausó)"

  # 5. 401 y cierre 1008 en ≤10 s.
  e2e_mide_corte desasignación "$t_quita" || rc=1

  # 6. Renovar el token no devuelve el acceso, aunque el share siga activo.
  e2e_data_token "$E2E_B_TOKEN" || return 1
  e2e_siscom_latest "$E2E_DT" || return 1
  if [[ "$E2E_CODE" =~ ^40[13]$ ]]; then
    step 6 "✅ B renovó su data token y siscom-api responde ${E2E_CODE} para ${E2E_DEVICE_REF}"
  else
    e2e_falla "siscom-api con el token nuevo de B: se esperaba 401 o 403 y llegó ${E2E_CODE}: ${E2E_BODY:0:300}"
    rc=1
  fi
  return "$rc"
}

# Rama interna: corre bajo el techo de cmd_e2e_pause. No invocar a mano.
cmd_e2e_pause_run() {
  local caso=${1:?caso}
  # Costura de prueba del techo: ocupa el proceso más allá de la alarma. Con
  # exec, el sleep hereda el pid y la alarma lo mata sin dejar huérfanos.
  if [ -n "${TEAMS_E2E_PRUEBA_TECHO:-}" ]; then
    exec sleep "$TEAMS_E2E_PRUEBA_TECHO"
  fi
  case "$E2E_EXT_OBSERVA_S" in
    "" | *[!0-9]*)
      echo "❌ TEAMS_E2E_EXT_OBSERVA_S debe ser un entero: '$E2E_EXT_OBSERVA_S'" >&2
      return 2
      ;;
  esac
  if [ "$E2E_EXT_OBSERVA_S" -lt "$E2E_EXT_MIN_S" ]; then
    # El DoD pide observar ≥ 2×SCOPE_REVALIDATE_SECS: no se acorta en el stack.
    echo "❌ TEAMS_E2E_EXT_OBSERVA_S=${E2E_EXT_OBSERVA_S} < ${E2E_EXT_MIN_S} s (2×SCOPE_REVALIDATE_SECS con holgura)" >&2
    return 2
  fi
  if [ ! -s "$ENV_FILE" ]; then
    echo "❌ falta local-stack/$ENV_FILE: corre antes ./local-stack/stack.sh up" >&2
    return 1
  fi
  e2e_setup || return 1
  e2e_pause_casos "$caso"
}

# e2e_corre_caso NOMBRE FUNCION: corre un caso e imprime su veredicto.
e2e_corre_caso() {
  "$2" || { e2e_falla "e2e-pause $1: FALLA"; return 1; }
  e2e_paso "✅ e2e-pause $1: pasa"
}

# e2e_pause_casos CASO: despacha el caso (requiere e2e_setup). `todos` corre
# corte, extension, valkey-caido y reasignar-gps en ese orden sobre el mismo team y share
# (cada caso reanuda el share que dejó pausado el anterior) y se detiene en el
# primero que falle.
e2e_pause_casos() {
  case "${1:?caso}" in
    corte) e2e_corre_caso corte e2e_case_pause ;;
    extension) e2e_corre_caso extension e2e_case_extension ;;
    valkey-caido) e2e_corre_caso valkey-caido e2e_case_valkey_down ;;
    reasignar-gps) e2e_corre_caso reasignar-gps e2e_case_reasignar_gps ;;
    todos)
      e2e_corre_caso corte e2e_case_pause &&
        e2e_corre_caso extension e2e_case_extension &&
        e2e_corre_caso valkey-caido e2e_case_valkey_down &&
        e2e_corre_caso reasignar-gps e2e_case_reasignar_gps || return 1
      e2e_paso "✅ e2e-pause todos: pasan los cuatro casos"
      ;;
    *)
      echo "❌ e2e-pause: caso desconocido '$1'" >&2
      return 2
      ;;
  esac
}

# Cargado con `source` (pruebas) solo define funciones; no despacha.
[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0

case "${1:-}" in
  up) cmd_up ;;
  seed) dc run --rm seed ;;
  health) cmd_health ;;
  evidence) cmd_evidence ;;
  down) dc down ;;
  reset) dc down -v ;;
  ps) dc ps ;;
  e2e-pause) shift; cmd_e2e_pause "$@" ;;
  _e2e-pause-run) shift; cmd_e2e_pause_run "$@" ;;
  *) sed -n '3,17p' "${BASH_SOURCE[0]##*/}"; exit 2 ;;
esac
