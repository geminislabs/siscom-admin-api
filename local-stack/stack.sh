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
#
# Solo toca el proyecto compose `siscom-teams-local`. `up` compara `docker ps`
# antes y después para demostrar que ningún contenedor ajeno cambió.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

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

case "${1:-}" in
  up) cmd_up ;;
  seed) dc run --rm seed ;;
  health) cmd_health ;;
  evidence) cmd_evidence ;;
  down) dc down ;;
  reset) dc down -v ;;
  ps) dc ps ;;
  *) sed -n '3,14p' "$0"; exit 2 ;;
esac
