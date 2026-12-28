#!/usr/bin/env bash
#
# Levanta el stack local de Teams desde `sprint-4` para la revisión del PO
# (NEXUS-S3-05c-b).
#
#   scripts/review.sh up      comprueba sprint-4, extrae siscom-api, stack.sh up + health
#   scripts/review.sh down    stack.sh down (conserva volúmenes)
#   scripts/review.sh status  SHA de los dos repos y contenedores del stack
#
# - admin-api: el HEAD de este worktree debe contener `sprint-4`
#   (git merge-base --is-ancestor sprint-4 HEAD).
# - siscom-api: se extrae `sprint-4` con `git archive | tar -x` a una carpeta
#   temporal. Sin checkout, sin worktree y sin tocar la carpeta principal del
#   repo (git archive solo lee objetos).
# - Solo stack local: toda URL que el guion use o reciba por entorno debe ser
#   de 127.0.0.1 o localhost; DOCKER_HOST y el contexto de Docker también.
#
# Variables:
#   SISCOM_API_REPO   repo de siscom-api      (por defecto ~/code/siscom-api)
#   REVIEW_REF        rama a revisar          (por defecto sprint-4)
#   REVIEW_SCRATCH    raíz de la extracción   (por defecto $TMPDIR o /tmp)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STACK_SH="$REPO/local-stack/stack.sh"
REF="${REVIEW_REF:-sprint-4}"
SISCOM_REPO="${SISCOM_API_REPO:-$HOME/code/siscom-api}"
SCRATCH_ROOT="${REVIEW_SCRATCH:-${TMPDIR:-/tmp}}"
ADMIN_PORT="${TEAMS_ADMIN_API_PORT:-8090}"
SISCOM_PORT="${TEAMS_SISCOM_API_PORT:-8000}"

die() {
  echo "❌ $*" >&2
  exit 1
}

# ── Solo local ───────────────────────────────────────────────────────────────

# Host de una URL "esquema://[usuario@]host[:puerto][/ruta]".
url_host() {
  local resto=${1#*://}
  resto=${resto%%/*}
  resto=${resto##*@}
  case "$resto" in
    \[*\]*) resto=${resto#\[}; resto=${resto%%\]*} ;;
    *) resto=${resto%%:*} ;;
  esac
  printf '%s' "$resto" | tr '[:upper:]' '[:lower:]'
}

# Acepta solo http(s) a 127.0.0.1 o localhost; cualquier otra cosa sale con 1.
require_local_url() {
  local nombre=$1 url=$2 host
  case "$url" in
    http://* | https://*) ;;
    *) die "$nombre: URL no permitida ($url): solo http(s)://127.0.0.1 o localhost" ;;
  esac
  host=$(url_host "$url")
  case "$host" in
    127.0.0.1 | localhost) ;;
    *) die "$nombre: host no permitido ($host): solo 127.0.0.1 o localhost" ;;
  esac
}

require_port() {
  case "$2" in
    '' | *[!0-9]*) die "$1 no es un puerto numérico: $2" ;;
  esac
}

# Toda variable TEAMS_* o REVIEW_* que lleve una URL debe ser local, y las URL
# que el guion construye también.
check_urls() {
  local var valor
  require_port TEAMS_ADMIN_API_PORT "$ADMIN_PORT"
  require_port TEAMS_SISCOM_API_PORT "$SISCOM_PORT"
  while IFS= read -r var; do
    valor=${!var-}
    case "$valor" in
      *://*) require_local_url "$var" "$valor" ;;
    esac
  done < <(compgen -e | grep -E '^(TEAMS|REVIEW)_' || true)
  ADMIN_URL="http://127.0.0.1:${ADMIN_PORT}"
  SISCOM_URL="http://127.0.0.1:${SISCOM_PORT}"
  require_local_url admin-api "$ADMIN_URL"
  require_local_url siscom-api "$SISCOM_URL"
}

# Docker debe ser el daemon de esta máquina: socket unix/npipe o tcp a loopback.
require_local_docker_endpoint() {
  local nombre=$1 ep=$2
  case "$ep" in
    '' | unix://* | npipe://*) ;;
    tcp://* | http://* | https://*)
      case "$(url_host "$ep")" in
        127.0.0.1 | localhost) ;;
        *) die "$nombre apunta a un Docker remoto ($ep): solo local" ;;
      esac
      ;;
    *) die "$nombre no permitido ($ep): solo Docker local" ;;
  esac
}

check_docker() {
  command -v docker >/dev/null || die "docker no está en el PATH"
  require_local_docker_endpoint DOCKER_HOST "${DOCKER_HOST-}"
  local ep
  ep=$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)
  require_local_docker_endpoint "contexto de Docker" "$ep"
}

# ── Repos ────────────────────────────────────────────────────────────────────

admin_sha() { git -C "$REPO" rev-parse HEAD; }

siscom_sha() {
  [ -d "$SISCOM_REPO" ] || die "no existe el repo de siscom-api: $SISCOM_REPO"
  git -C "$SISCOM_REPO" rev-parse --verify --quiet "${REF}^{commit}" ||
    die "siscom-api no tiene la rama $REF ($SISCOM_REPO)"
}

check_admin_contains_ref() {
  git -C "$REPO" rev-parse --verify --quiet "${REF}^{commit}" >/dev/null ||
    die "admin-api no tiene la rama $REF"
  git -C "$REPO" merge-base --is-ancestor "$REF" HEAD ||
    die "el HEAD de admin-api ($(admin_sha)) no contiene $REF"
}

# Extrae siscom-api@SHA en SCRATCH_ROOT/siscom-review/siscom-api-<sha>. Si ya
# existe una extracción completa del mismo SHA, la reutiliza.
extract_siscom() {
  local sha=$1 base dir tmp
  base="$SCRATCH_ROOT/siscom-review"
  mkdir -p "$base"
  base=$(cd "$base" && pwd -P)
  dir="$base/siscom-api-$sha"
  if [ -f "$dir/.review-sha" ] && [ "$(cat "$dir/.review-sha")" = "$sha" ]; then
    SISCOM_DIR=$dir
    return 0
  fi
  tmp=$(mktemp -d "$base/.extract.XXXXXX")
  git -C "$SISCOM_REPO" archive "$sha" | tar -x -C "$tmp"
  printf '%s\n' "$sha" >"$tmp/.review-sha"
  rm -rf "$dir"
  mv "$tmp" "$dir"
  SISCOM_DIR=$dir
}

print_shas() {
  echo "📌 admin-api  HEAD      $(admin_sha)  ($REPO)"
  echo "📌 admin-api  $REF  $(git -C "$REPO" rev-parse "${REF}^{commit}")"
  echo "📌 siscom-api $REF  $(siscom_sha)  ($SISCOM_REPO)"
}

# ── Subcomandos ──────────────────────────────────────────────────────────────

cmd_up() {
  check_admin_contains_ref
  local sha
  sha=$(siscom_sha)
  print_shas
  check_docker
  extract_siscom "$sha"
  export SISCOM_API_DIR="$SISCOM_DIR"
  echo "📦 SISCOM_API_DIR=$SISCOM_API_DIR"
  echo "🌐 admin-api  $ADMIN_URL"
  echo "🌐 siscom-api $SISCOM_URL"
  "$STACK_SH" up
  "$STACK_SH" health
}

cmd_down() {
  check_docker
  "$STACK_SH" down
}

cmd_status() {
  print_shas
  if git -C "$REPO" merge-base --is-ancestor "$REF" HEAD 2>/dev/null; then
    echo "✅ HEAD de admin-api contiene $REF"
  else
    echo "⚠️  HEAD de admin-api NO contiene $REF"
  fi
  check_docker
  "$STACK_SH" ps
}

usage() {
  echo "Uso: scripts/review.sh up|down|status"
}

main() {
  case "${1:-}" in
    -h | --help) usage; return 0 ;;
    up | down | status) ;;
    *) usage >&2; return 2 ;;
  esac
  check_urls
  case "$1" in
    up) cmd_up ;;
    down) cmd_down ;;
    status) cmd_status ;;
  esac
}

main "$@"
