"""Stack local de Teams (NEXUS-S3-01): siembra determinista y aislamiento.

No levanta contenedores: comprueba los contratos de `local-stack/` que, si se
rompen, solo se notarían al correr `stack.sh up` (ids no deterministas, una
siembra que no es idempotente, un puerto publicado en 0.0.0.0, siscom-api sin
DATA_TOKEN_ENFORCED...). La evidencia de extremo a extremo es `stack.sh
evidence`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from botocore.exceptions import ClientError

STACK = Path(__file__).resolve().parent.parent / "local-stack"


def _cargar_seed():
    # `local-stack` no es un paquete importable (guion en el nombre).
    spec = importlib.util.spec_from_file_location("teams_local_seed", STACK / "seed.py")
    modulo = importlib.util.module_from_spec(spec)
    # @dataclass resuelve anotaciones vía sys.modules[cls.__module__].
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    return modulo


seed = _cargar_seed()


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((STACK / "compose.yaml").read_text())


# ── ids deterministas ────────────────────────────────────────────────────────


def test_sid_es_determinista_y_distingue_tipo_y_clave():
    assert seed.sid("user", "A") == seed.sid("user", "A")
    assert seed.sid("user", "A") != seed.sid("user", "B")
    assert seed.sid("user", "A") != seed.sid("org", "A")
    assert seed.sid("user", "A").version == 5


def test_sid_no_cambia_entre_versiones():
    # Fijado: los ids viajan a cognito-local y a la base. Si cambian, una
    # segunda siembra duplica en vez de actualizar.
    assert seed.sid("user", "A") == uuid.uuid5(seed.NS, "teams-local:user:A")
    assert seed.NS == UUID("6f1c2a3e-5b7d-4e8f-9a0b-1c2d3e4f5a6b")


def test_la_siembra_no_depende_del_reloj():
    assert seed.T0.tzinfo is not None and seed.FIX.tzinfo is not None
    assert seed.T0 < seed.FIX


# ── escenario A, B, C, D ─────────────────────────────────────────────────────


def _seat(key):
    return next(s for s in seed.SEATS if s.key == key)


def test_hay_exactamente_cuatro_usuarios_a_b_c_d():
    assert [s.key for s in seed.SEATS] == ["A", "B", "C", "D"]
    assert len({s.email for s in seed.SEATS}) == 4


def test_a_y_b_misma_cuenta_distinta_organizacion():
    a, b = _seat("A"), _seat("B")
    assert a.org != b.org
    assert seed.ORGS[a.org][0] == seed.ORGS[b.org][0] == "teams"
    assert a.role == b.role == "owner"


def test_c_es_miembro_de_la_org_a_sin_unidades():
    c = _seat("C")
    assert (c.org, c.role, c.imei) == ("A", "member", None)


def test_d_es_de_otra_cuenta():
    d = _seat("D")
    assert seed.ORGS[d.org][0] == "ajena"
    assert seed.ORGS[d.org][0] != seed.ORGS[_seat("A").org][0]


def test_cada_unidad_tiene_imei_unico_y_posicion():
    con_equipo = [s for s in seed.SEATS if s.imei]
    assert [s.key for s in con_equipo] == ["A", "B", "D"]
    assert len({s.imei for s in con_equipo}) == 3
    for s in con_equipo:
        assert re.fullmatch(r"\d{15}", s.imei)
        assert -90 <= s.lat <= 90 and -180 <= s.lon <= 180


# ── Cognito ──────────────────────────────────────────────────────────────────


class _CognitoFalso:
    def __init__(self, error_al_crear: str | None = None):
        self.error_al_crear = error_al_crear
        self.creados: list[dict] = []
        self.passwords: list[dict] = []

    def admin_create_user(self, **kw):
        if self.error_al_crear:
            raise ClientError(
                {"Error": {"Code": self.error_al_crear, "Message": "x"}},
                "AdminCreateUser",
            )
        self.creados.append(kw)

    def admin_set_user_password(self, **kw):
        self.passwords.append(kw)


def test_seed_cognito_fija_sub_y_password_permanente():
    cliente = _CognitoFalso()
    sub = seed.seed_cognito(cliente, _seat("A"))

    assert sub == str(seed.sid("sub", "A"))
    (creado,) = cliente.creados
    attrs = {a["Name"]: a["Value"] for a in creado["UserAttributes"]}
    assert attrs["sub"] == sub
    assert attrs["email"] == "a@teams.example.com"
    assert attrs["email_verified"] == "true"
    assert creado["MessageAction"] == "SUPPRESS"
    (pw,) = cliente.passwords
    assert pw["Permanent"] is True and pw["Password"] == seed.PASSWORD


def test_seed_cognito_es_idempotente_si_el_usuario_existe():
    cliente = _CognitoFalso(error_al_crear="UsernameExistsException")
    sub = seed.seed_cognito(cliente, _seat("B"))
    assert sub == str(seed.sid("sub", "B"))
    # Aunque ya existiera, la contraseña se vuelve a fijar.
    assert len(cliente.passwords) == 1


def test_seed_cognito_propaga_otros_errores():
    cliente = _CognitoFalso(error_al_crear="InvalidParameterException")
    with pytest.raises(ClientError):
        seed.seed_cognito(cliente, _seat("A"))
    assert cliente.passwords == []


# ── base de datos ────────────────────────────────────────────────────────────


class _ConexionFalsa:
    def __init__(self):
        self.sentencias: list[tuple[str, dict]] = []

    def execute(self, sql, params):
        self.sentencias.append((str(sql), params))


def _sembrar():
    conn = _ConexionFalsa()
    subs = {s.key: str(seed.sid("sub", s.key)) for s in seed.SEATS}
    seed.seed_db(conn, subs)
    return conn.sentencias, subs


def _tabla(sql: str) -> str:
    return re.search(r"INSERT INTO\s+(\w+)", sql).group(1)


def test_seed_db_solo_hace_upserts():
    sentencias, _ = _sembrar()
    assert sentencias
    for sql, _ in sentencias:
        assert sql.lstrip().startswith("INSERT INTO"), sql
        assert "ON CONFLICT" in sql, f"{_tabla(sql)} no es idempotente"


def test_seed_db_cubre_cada_tabla_las_veces_esperadas():
    sentencias, _ = _sembrar()
    cuenta: dict[str, int] = {}
    for sql, _ in sentencias:
        cuenta[_tabla(sql)] = cuenta.get(_tabla(sql), 0) + 1
    assert cuenta == {
        "accounts": 2,
        "organizations": 3,
        "users": 4,
        "organization_users": 4,
        "units": 3,
        "devices": 3,
        "unit_devices": 3,
        "communications_current_state": 3,
    }


def test_seed_db_es_determinista():
    primera, _ = _sembrar()
    segunda, _ = _sembrar()
    assert primera == segunda


def test_seed_db_usa_el_sub_como_external_id():
    # admin-api autentica con USERNAME = external_id; en cognito-local con
    # UsernameAttributes=email ese username es el sub.
    sentencias, subs = _sembrar()
    usuarios = [p for sql, p in sentencias if _tabla(sql) == "users"]
    assert {p["email"]: p["sub"] for p in usuarios} == {
        s.email: subs[s.key] for s in seed.SEATS
    }


def test_seed_db_ultima_posicion_de_a():
    sentencias, _ = _sembrar()
    (pos_a,) = [
        p
        for sql, p in sentencias
        if _tabla(sql) == "communications_current_state"
        and p["imei"] == "860000000000001"
    ]
    assert (pos_a["lat"], pos_a["lon"]) == (19.4326, -99.1332)
    assert pos_a["epoch"] == int(seed.FIX.timestamp())
    assert pos_a["fix"].tzinfo is None  # columna timestamp sin zona


# ── compose: aislamiento y criterios de la historia ──────────────────────────


def test_compose_tiene_proyecto_y_red_propios(compose):
    assert compose["name"] == "siscom-teams-local"
    assert compose["networks"]["teams"]["name"] == "siscom-teams-local"


def test_compose_contenedores_con_prefijo_propio(compose):
    for nombre, servicio in compose["services"].items():
        assert servicio["container_name"].startswith("teams-local-"), nombre


@pytest.mark.parametrize(
    "servicio,puerto",
    [
        ("postgres", "55440"),
        ("valkey", "56379"),
        ("cognito", "59229"),
        ("admin-api", "8090"),
        ("siscom-api", "8000"),
    ],
)
def test_compose_puertos_de_la_historia_solo_en_loopback(compose, servicio, puerto):
    (publicado,) = compose["services"][servicio]["ports"]
    assert publicado.startswith("127.0.0.1:")
    assert f":-{puerto}}}:" in publicado


def test_compose_siscom_api_exige_data_token(compose):
    env = compose["services"]["siscom-api"]["environment"]
    assert env["DATA_TOKEN_ENFORCED"] == "true"
    assert env["VALKEY_URL"].startswith("redis://dt_resolver:")


def test_compose_siscom_api_revalida_el_scope_cada_5_segundos(compose):
    env = compose["services"]["siscom-api"]["environment"]
    assert env["SCOPE_REVALIDATE_SECS"] == "5"


def test_compose_admin_api_emite_con_el_mismo_kid(compose):
    admin = compose["services"]["admin-api"]["environment"]
    siscom = compose["services"]["siscom-api"]["environment"]
    assert admin["DATA_TOKEN_KEY_ID"] == siscom["DATA_TOKEN_KEY_ID"]
    assert admin["VALKEY_URL"].startswith("redis://dt_issuer:")
    assert admin["COGNITO_ENDPOINT"] == "http://cognito:9229"


def test_compose_initdb_y_migracion_antes_de_las_apis(compose):
    pg = compose["services"]["postgres"]["volumes"]
    assert "./initdb:/docker-entrypoint-initdb.d:ro" in pg
    assert "../tests/schema:/schema:ro" in pg
    for api in ("admin-api", "siscom-api", "seed"):
        dep = compose["services"][api]["depends_on"]["migrate"]
        assert dep["condition"] == "service_completed_successfully"


def test_compose_no_lleva_secretos_en_claro(compose):
    env = compose["services"]["admin-api"]["environment"]
    for clave in (
        "PASETO_SECRET_KEY",
        "SHARE_LOCATION_KEY_B64",
        "DATA_TOKEN_PRIVATE_KEY_B64",
        "DATA_TOKEN_INDEX_SECRET_B64",
    ):
        assert env[clave].startswith("${"), clave


def test_cognito_pool_y_client_coinciden_con_compose(compose):
    env = compose["services"]["admin-api"]["environment"]
    pool = STACK / "cognito" / "db" / f"{env['COGNITO_USER_POOL_ID']}.json"
    assert pool.exists()
    clientes = json.loads((STACK / "cognito" / "db" / "clients.json").read_text())
    assert env["COGNITO_CLIENT_ID"] in json.dumps(clientes)


def test_migrate_estampa_la_revision_del_snapshot():
    script = (STACK / "migrate.sh").read_text()
    revision = re.search(r"SNAPSHOT_REVISION:-(\w+)", script).group(1)
    versiones = Path(__file__).resolve().parent.parent / "app/db/migrations/versions"
    assert any(revision in p.read_text() for p in versiones.glob("*.py"))
    assert "alembic upgrade head" in script


# ── secreto del stack: .env ignorado y solo valores falsos fijos en git ──────

RAIZ = STACK.parent
# Únicos literales de credencial permitidos en lo versionado: valores de juguete
# que solo valen dentro del stack local. Lo real lo genera stack.sh en .env.
_FALSOS_FIJOS = {
    "siscom",  # Postgres del stack
    "local",  # boto3 firma aunque cognito-local no mire las credenciales
    "teamslocalsecret00000000000000000000000000000000001",  # client de cognito-local
}
_CLAVE_SENSIBLE = re.compile(r"(SECRET|PASSWORD|_PW$|_KEY$|_KEY_B64$)")


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(RAIZ), *args], capture_output=True, text=True, check=False
    )


@pytest.fixture(scope="module")
def repo_git():
    if shutil.which("git") is None or _git("rev-parse", "--git-dir").returncode:
        pytest.skip("sin git (p. ej. dentro de la imagen Docker)")


def test_env_del_stack_esta_ignorado_por_gitignore(repo_git):
    salida = _git("check-ignore", "-v", "local-stack/.env")
    assert salida.returncode == 0, salida.stderr
    fuente = salida.stdout.split(":", 1)[0]
    assert fuente.endswith(".gitignore"), salida.stdout


def test_env_del_stack_nunca_se_versiono(repo_git):
    assert _git("ls-files", "--", "local-stack/.env").stdout == ""
    historial = _git("log", "--all", "--format=%H", "--", "local-stack/.env")
    assert historial.returncode == 0, historial.stderr
    assert historial.stdout == ""


def test_clients_json_solo_lleva_valores_falsos_fijos(compose):
    clientes = json.loads((STACK / "cognito" / "db" / "clients.json").read_text())
    ((client_id, cliente),) = clientes["Clients"].items()
    assert re.fullmatch(r"teamslocalclient0+1", client_id)
    assert cliente["ClientId"] == client_id
    assert re.fullmatch(r"teamslocalsecret0+1", cliente["ClientSecret"])
    assert cliente["ClientSecret"] in _FALSOS_FIJOS
    assert cliente["UserPoolId"] == "us-east-1_TeamsLocal"
    env = compose["services"]["admin-api"]["environment"]
    assert env["COGNITO_CLIENT_SECRET"] == cliente["ClientSecret"]


def test_compose_solo_lleva_credenciales_falsas_fijas_o_de_env(compose):
    for nombre, servicio in compose["services"].items():
        for clave, valor in (servicio.get("environment") or {}).items():
            valor = str(valor)
            if "://" in valor and "@" in valor:  # URL con usuario:clave@host
                assert "${" in valor.split("@", 1)[0], (nombre, clave)
            elif _CLAVE_SENSIBLE.search(clave):
                assert valor.startswith("${") or valor in _FALSOS_FIJOS, (
                    nombre,
                    clave,
                )


def test_stack_no_apunta_a_la_vpn_ni_a_aws_real():
    prohibidos = ("10.8.0.1", "amazonaws.com", "cognito-idp.")
    for ruta in STACK.rglob("*"):
        if not ruta.is_file() or "__pycache__" in ruta.parts or ruta.name == ".env":
            continue
        texto = ruta.read_text(errors="ignore")
        for host in prohibidos:
            assert host not in texto, (ruta.relative_to(RAIZ), host)


# ── stack.sh e2e-pause (NEXUS-S3-05c-a) ──────────────────────────────────────
# Solo la ayuda y el uso: no levantan contenedores ni tocan docker.


def _stack_sh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(STACK / "stack.sh"), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_e2e_pause_help_explica_los_cuatro_casos(flag):
    r = _stack_sh("e2e-pause", flag)
    assert r.returncode == 0, r.stderr
    ayuda = r.stdout
    for caso in (
        "Corte por pausa",
        "extension",
        "valkey-caido",
        "reasignar-gps",
        "todos",
    ):
        assert caso in ayuda, caso
    assert "401" in ayuda and "1008" in ayuda and "≤10 s" in ayuda
    assert "docker stop teams-local-valkey" in ayuda
    assert "docker start teams-local-valkey" in ayuda
    assert ":revoked" in ayuda and "outbox" in ayuda
    assert "stack.sh up" in ayuda and "local-stack/.env" in ayuda
    assert "perl alarm" in ayuda
    for codigo in ("0 ", "1 ", "142"):
        assert f"  {codigo}" in ayuda, codigo


def test_e2e_pause_caso_desconocido_sale_con_2():
    r = _stack_sh("e2e-pause", "nope")
    assert r.returncode == 2
    assert "caso desconocido" in r.stderr


def test_uso_del_stack_lista_e2e_pause():
    r = _stack_sh()
    assert r.returncode == 2
    assert (
        "stack.sh e2e-pause [--help] [extension|valkey-caido|reasignar-gps|todos]"
        in r.stdout
    )
    assert "stack.sh ps" in r.stdout


# ── Techo de tiempo con perl alarm (NEXUS-S3-05c-a T2) ───────────────────────


def _stack_sh_env(*args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(STACK / "stack.sh"), *args],
        capture_output=True,
        text=True,
        timeout=30,
        # La evidencia va a un directorio temporal, nunca a local-stack/.
        env={
            **os.environ,
            "TEAMS_E2E_EVIDENCIA_DIR": tempfile.mkdtemp(prefix="e2e-evidence-"),
            **env,
        },
    )


def test_e2e_pause_se_reejecuta_bajo_perl_alarm_sin_timeout():
    texto = (STACK / "stack.sh").read_text()
    assert "perl -e 'alarm shift; exec @ARGV" in texto
    assert '"$E2E_TECHO_S" "$SELF" _e2e-pause-run' in texto
    assert "${TEAMS_E2E_TIMEOUT:-180}" in texto
    assert "_e2e-pause-run) shift; cmd_e2e_pause_run" in texto
    for linea in texto.splitlines():
        codigo = linea.split("#", 1)[0]
        assert not re.search(r"\b(g?timeout)\s", codigo), linea


@pytest.mark.skipif(shutil.which("perl") is None, reason="sin perl en el host")
def test_e2e_pause_techo_agotado_sale_con_142():
    r = _stack_sh_env("e2e-pause", TEAMS_E2E_TIMEOUT="1", TEAMS_E2E_PRUEBA_TECHO="20")
    assert r.returncode == 142, (r.returncode, r.stderr)
    assert "techo agotado" in r.stderr


@pytest.mark.skipif(shutil.which("perl") is None, reason="sin perl en el host")
def test_e2e_pause_propaga_el_codigo_de_la_rama_interna():
    # La rama interna sale con 1 (sin .env, o pasos aún sin implementar): el
    # envoltorio lo propaga tal cual y no lo confunde con el techo.
    # Puerto 9 (discard) cerrado en loopback: si hay .env y un stack levantado,
    # la prueba no llega a él ni crea teams de verdad.
    r = _stack_sh_env(
        "e2e-pause",
        "extension",
        TEAMS_E2E_TIMEOUT="20",
        TEAMS_ADMIN_API_PORT="9",
        TEAMS_SISCOM_API_PORT="9",
    )
    assert r.returncode == 1, r.stderr
    assert (
        "falta local-stack/.env" in r.stderr or "no conectó con 127.0.0.1:9" in r.stderr
    ), r.stderr
    assert "techo agotado" not in r.stderr


@pytest.mark.parametrize("valor", ["0", "abc", "-5"])
def test_e2e_pause_rechaza_techo_invalido(valor):
    r = _stack_sh_env("e2e-pause", TEAMS_E2E_TIMEOUT=valor)
    assert r.returncode == 2
    assert "TEAMS_E2E_TIMEOUT" in r.stderr


def test_e2e_pause_help_documenta_el_techo():
    ayuda = _stack_sh("e2e-pause", "--help").stdout
    assert "TEAMS_E2E_TIMEOUT" in ayuda and "180" in ayuda
    assert "techo agotado" in ayuda


# ── e2e_setup: preparación idempotente (NEXUS-S3-05c-a T3) ───────────────────
# curl y docker falsos en el PATH: registran cada llamada y responden como la
# API. No hay red ni contenedores; `stack.sh` se carga con `source`.

_FAKE_CURL = r"""#!/usr/bin/env python3
import json, os, re, sys
a = sys.argv[1:]
metodo, cuerpo, fmt, auth = "GET", None, None, None
url = next(x for x in a if x.startswith("http"))
i = 0
while i < len(a) - 1:
    if a[i] == "-X": metodo = a[i + 1]; i += 1
    elif a[i] == "-d": cuerpo = a[i + 1]; i += 1
    elif a[i] == "-w": fmt = a[i + 1]; i += 1
    elif a[i] == "-H":
        if a[i + 1].startswith("Authorization:"): auth = a[i + 1].split()[-1]
        i += 1
    i += 1
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"bin": "curl", "m": metodo, "url": url, "auth": auth,
                        "body": cuerpo}) + "\n")
ruta = re.sub(r"^http://127\.0\.0\.1:\d+/api/v1", "", url)
TEAM, UA, UB = "11111111-1111-1111-1111-111111111111", "aaaaaaaa-0000-0000-0000-00000000000a", "bbbbbbbb-0000-0000-0000-00000000000b"
UNIT = "cccccccc-0000-0000-0000-00000000000c"
if ruta == "/auth/login":
    email = json.loads(cuerpo)["email"]
    uid = UA if email.startswith("a@") else UB
    print(json.dumps({"access_token": "tok-" + email[0], "user": {"id": uid, "email": email}}))
    sys.exit(0)
code, data = 404, {"detail": "no"}
if metodo == "POST" and ruta == "/teams":
    code, data = 201, {"id": TEAM, "name": json.loads(cuerpo)["name"]}
elif metodo == "POST" and ruta == f"/teams/{TEAM}/invites":
    code, data = 201, {"token": "tkn_ABC-123"}
elif metodo == "POST" and ruta == "/invites/tkn_ABC-123/accept":
    code, data = 201, {"team_id": TEAM, "member_id": "dddddddd-0000-0000-0000-00000000000b", "role": "MEMBER"}
elif ruta == f"/teams/{TEAM}/members":
    code, data = 200, [{"id": "dddddddd-0000-0000-0000-00000000000a", "user_id": UA},
                       {"id": "dddddddd-0000-0000-0000-00000000000b", "user_id": UB}]
elif ruta == f"/teams/{TEAM}/shares":
    code, data = 200, json.loads(os.environ.get("FAKE_SHARES", "[]"))
elif ruta == f"/teams/{TEAM}/shareable-units":
    code, data = 200, json.loads(os.environ.get("FAKE_UNITS", json.dumps([{"unit_id": UNIT, "name": "Unidad A", "plate": None}])))
sys.stdout.write(json.dumps({"data": data}))
if fmt: sys.stdout.write(fmt.replace("%{http_code}", str(code)))
"""

_FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"bin": "docker", "args": sys.argv[1:]}) + "\n")
print(os.environ.get("FAKE_REF", "eeeeeeee-0000-0000-0000-00000000000e"))
"""


def _e2e_setup(tmp_path, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for nombre, codigo in (("curl", _FAKE_CURL), ("docker", _FAKE_DOCKER)):
        p = bin_dir / nombre
        p.write_text(codigo)
        p.chmod(0o755)
    log = tmp_path / "llamadas.jsonl"
    guion = (
        f'source "{STACK / "stack.sh"}"; '
        "e2e_setup || exit 1; "
        'echo "TEAM=$E2E_TEAM_ID NOMBRE=$E2E_TEAM_NAME UNIT=$E2E_UNIT_ID '
        'REF=$E2E_DEVICE_REF AM=$E2E_A_MEMBER BM=$E2E_B_MEMBER"'
    )
    r = subprocess.run(
        ["bash", "-c", guion],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "TEAMS_ADMIN_API_PORT": "18090",
            **env,
        },
    )
    llamadas = (
        [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    )
    return r, llamadas


_requiere_perl = pytest.mark.skipif(shutil.which("perl") is None, reason="sin perl")


@_requiere_perl
def test_e2e_setup_prepara_team_invitacion_y_unidad_desde_la_api(tmp_path):
    r, llamadas = _e2e_setup(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "TEAM=11111111-1111-1111-1111-111111111111" in r.stdout
    assert "UNIT=cccccccc-0000-0000-0000-00000000000c" in r.stdout
    assert "REF=eeeeeeee-0000-0000-0000-00000000000e" in r.stdout
    assert "AM=dddddddd-0000-0000-0000-00000000000a" in r.stdout
    assert "BM=dddddddd-0000-0000-0000-00000000000b" in r.stdout
    http = [
        (c["m"], c["url"].split("/api/v1", 1)[1], c["auth"])
        for c in llamadas
        if c["bin"] == "curl"
    ]
    team = "/teams/11111111-1111-1111-1111-111111111111"
    assert http == [
        ("POST", "/auth/login", None),
        ("POST", "/auth/login", None),
        ("POST", "/teams", "tok-a"),
        ("POST", f"{team}/invites", "tok-a"),
        ("POST", "/invites/tkn_ABC-123/accept", "tok-b"),
        ("GET", f"{team}/members", "tok-a"),
        ("GET", f"{team}/shares", "tok-b"),
        ("GET", f"{team}/shareable-units", "tok-a"),
    ]
    # Cada paso lleva marca de tiempo UTC con milisegundos.
    assert re.search(
        r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\] preparación", r.stdout, re.M
    )


@_requiere_perl
def test_e2e_setup_solo_habla_con_127_0_0_1_y_teams_local_postgres(tmp_path):
    r, llamadas = _e2e_setup(tmp_path)
    assert r.returncode == 0, r.stderr
    for c in llamadas:
        if c["bin"] == "curl":
            assert c["url"].startswith("http://127.0.0.1:18090/api/v1/"), c["url"]
        else:
            assert c["args"][:2] == ["exec", "teams-local-postgres"], c["args"]
            assert "cccccccc-0000-0000-0000-00000000000c" in c["args"][-1]
    assert sum(c["bin"] == "docker" for c in llamadas) == 1


@_requiere_perl
def test_e2e_setup_se_repite_con_otro_nombre_de_team(tmp_path):
    nombres = []
    for _ in range(2):
        r, llamadas = _e2e_setup(tmp_path)
        assert r.returncode == 0, r.stderr
        crear = [
            c for c in llamadas if c["bin"] == "curl" and c["url"].endswith("/teams")
        ]
        nombres.append(json.loads(crear[-1]["body"])["name"])
    assert nombres[0] != nombres[1]
    for n in nombres:
        assert re.fullmatch(r"e2e-pause \d{8}T\d{9}-\d+", n), n


@_requiere_perl
def test_e2e_setup_falla_si_b_ya_ve_shares(tmp_path):
    r, _ = _e2e_setup(tmp_path, FAKE_SHARES='[{"id": "x"}]')
    assert r.returncode == 1
    assert "B ya ve shares" in r.stderr


@_requiere_perl
def test_e2e_setup_falla_sin_unidades_compartibles(tmp_path):
    r, llamadas = _e2e_setup(tmp_path, FAKE_UNITS="[]")
    assert r.returncode == 1
    assert "no tiene unidades compartibles" in r.stderr
    assert not any(c["bin"] == "docker" for c in llamadas)


@_requiere_perl
def test_e2e_setup_falla_si_la_unidad_no_tiene_equipo(tmp_path):
    r, _ = _e2e_setup(tmp_path, FAKE_REF="")
    assert r.returncode == 1
    assert "no tiene equipo asignado" in r.stderr


def test_stack_sh_cargado_con_source_no_despacha():
    r = subprocess.run(
        ["bash", "-c", f'source "{STACK / "stack.sh"}"; type -t e2e_setup'],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "function"


# ── step, deltas, evidencia con tee y tokens recortados (NEXUS-S3-05c-a T4) ──


def _bash_source(guion: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'source "{STACK / "stack.sh"}"; {guion}'],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, **env},
    )


_TS_MS = r"\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\]"


def test_step_imprime_iso_utc_con_ms_y_numero_de_paso():
    r = _bash_source('step 1 "A comparte"; step 4 "A pausa"')
    assert r.returncode == 0, r.stderr
    lineas = r.stdout.splitlines()
    assert re.fullmatch(_TS_MS + r" paso 1: A comparte", lineas[0]), lineas
    assert re.fullmatch(_TS_MS + r" paso 4: A pausa", lineas[1]), lineas


def test_step_usa_python3_no_date():
    texto = (STACK / "stack.sh").read_text()
    assert "datetime.now(timezone.utc)" in texto
    for linea in texto.splitlines():
        codigo = linea.split("#", 1)[0]
        assert not re.search(r"\bdate\s+[+-]", codigo), linea


def test_step_guarda_el_epoch_y_calcula_deltas():
    r = _bash_source(
        "step 1 uno; sleep 0.25; step 2 dos; "
        'echo "D=$(e2e_delta_ms 1 2) E1=${E2E_PASO_MS[1]} AHORA=$(e2e_delta_ms 1)"'
    )
    assert r.returncode == 0, r.stderr
    m = re.search(r"D=(\d+) E1=(\d{13}) AHORA=(\d+)", r.stdout)
    assert m, r.stdout
    delta, ahora = int(m.group(1)), int(m.group(3))
    assert 200 <= delta < 5000
    assert ahora >= delta


def test_e2e_delta_ms_falla_si_el_paso_no_se_registro():
    r = _bash_source("step 1 uno; e2e_delta_ms 1 7")
    assert r.returncode == 1
    assert "el paso 7 no se registró" in r.stderr


def test_step_rechaza_numero_no_entero():
    r = _bash_source("step x texto")
    assert r.returncode == 1
    assert "debe ser entero" in r.stderr


def test_e2e_corto_deja_como_mucho_12_caracteres():
    r = _bash_source('e2e_corto "abcdefghijklmnopqrstuvwxyz"; echo; e2e_corto corto')
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["abcdefghijkl…", "corto"]


_requiere_perl_t4 = pytest.mark.skipif(shutil.which("perl") is None, reason="sin perl")


@_requiere_perl_t4
def test_e2e_censura_recorta_access_token_y_data_token():
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhYmMifQ.firmaFirmaFirma_-123"
    dt = "v4.public.eyJkYXRhIjoieCJ9QUFBQUJCQkJDQ0NDRERERA"
    ref = "eeeeeeee-0000-0000-0000-00000000000e"
    r = subprocess.run(
        ["bash", "-c", f'source "{STACK / "stack.sh"}"; e2e_censura'],
        input=f"Bearer {jwt} token={dt} ref={ref}\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    assert jwt not in r.stdout and dt not in r.stdout
    assert f"Bearer {jwt[:12]}… token={dt[:12]}… ref={ref}" in r.stdout


@_requiere_perl_t4
def test_e2e_pause_escribe_la_evidencia_con_tee(tmp_path):
    r = _stack_sh_env(
        "e2e-pause",
        TEAMS_E2E_TIMEOUT="1",
        TEAMS_E2E_PRUEBA_TECHO="20",
        TEAMS_E2E_EVIDENCIA_DIR=str(tmp_path),
    )
    assert r.returncode == 142, r.stderr
    logs = list(tmp_path.glob("e2e-pause-*.log"))
    assert len(logs) == 1, logs
    assert re.fullmatch(r"e2e-pause-\d{8}T\d{9}Z\.log", logs[0].name)
    texto = logs[0].read_text()
    # Lo que se ve en la terminal (stdout y stderr) queda también en el log.
    assert f"evidencia: {logs[0]}" in r.stdout and f"evidencia: {logs[0]}" in texto
    assert "techo agotado" in r.stderr and "techo agotado" in texto


def test_e2e_pause_ayuda_y_errores_de_uso_no_crean_evidencia(tmp_path):
    for args in (("--help",), ("nope",)):
        _stack_sh_env("e2e-pause", *args, TEAMS_E2E_EVIDENCIA_DIR=str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_evidencia_e2e_esta_ignorada_por_gitignore(repo_git):
    r = _git("check-ignore", "-q", "local-stack/e2e-evidence/e2e-pause-x.log")
    assert r.returncode == 0


# ── Caso 1: corte por pausa, e2e_case_pause (NEXUS-S3-05c-a T6) ──────────────
# curl y docker falsos: la API de admin, siscom-api y ws_watch.py. La pausa
# (PATCH) deja una marca en FAKE_PAUSA; tras FAKE_401_TRAS_S siscom-api da 401
# y tras FAKE_WS_TRAS_S el vigía imprime el cierre FAKE_WS_CODE.

_TEAM = "11111111-1111-1111-1111-111111111111"
_AM = "dddddddd-0000-0000-0000-00000000000a"
_SHARE = "55555555-5555-5555-5555-555555555555"
_REF = "eeeeeeee-0000-0000-0000-00000000000e"
_DT = "v4.public.eyJkYXRhVG9rZW5EZUIifQAAAABBBBCCCC"

_FAKE_CURL_CORTE = r"""#!/usr/bin/env python3
import json, os, re, sys, time
a = sys.argv[1:]
metodo, cuerpo, fmt, auth = "GET", None, None, None
url = next(x for x in a if x.startswith("http"))
i = 0
while i < len(a) - 1:
    if a[i] == "-X": metodo = a[i + 1]; i += 1
    elif a[i] == "-d": cuerpo = a[i + 1]; i += 1
    elif a[i] == "-w": fmt = a[i + 1]; i += 1
    elif a[i] == "-H":
        if a[i + 1].startswith("Authorization:"): auth = a[i + 1].split()[-1]
        i += 1
    i += 1
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"bin": "curl", "m": metodo, "url": url, "auth": auth,
                        "body": cuerpo}) + "\n")
TEAM, AM, SHARE, REF = %r, %r, %r, %r
DT = %r
pausa = os.environ["FAKE_PAUSA"]
ruta = re.sub(r"^http://127\.0\.0\.1:\d+/api/v1", "", url)
def responde(code, payload):
    sys.stdout.write(json.dumps(payload))
    if fmt: sys.stdout.write(fmt.replace("%%{http_code}", str(code)))
    sys.exit(0)
if url.startswith("http://127.0.0.1:18000/") and ruta == f"/devices/{REF}/communications/latest":
    if auth != DT: responde(401, {"detail": "token"})
    if os.path.exists(pausa):
        t = float(open(pausa).read())
        if time.time() - t >= float(os.environ.get("FAKE_401_TRAS_S", "0.5")):
            responde(int(os.environ.get("FAKE_CODIGO_CORTE", "401")), {"detail": "revoked"})
    responde(200, [{"device_id": REF}])
if metodo == "POST" and ruta == f"/teams/{TEAM}/members/{AM}/shares":
    responde(201, {"data": {"id": SHARE, "status": "active"}})
if metodo == "POST" and ruta == "/auth/data-token":
    responde(200, {"token": DT, "expires_in": 300, "token_type": "Bearer"})
if metodo == "PATCH" and ruta == f"/teams/{TEAM}/shares/{SHARE}":
    with open(pausa, "w") as f: f.write(str(time.time()))
    responde(200, {"data": {"id": SHARE, "status": json.loads(cuerpo)["status"]}})
responde(404, {"detail": "no"})
""" % (_TEAM, _AM, _SHARE, _REF, _DT)

_FAKE_DOCKER_CORTE = r"""#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
reg = {"bin": "docker", "args": a}
if "teams-local-admin-api" in a:
    reg["env_token"] = os.environ.get("E2E_DATA_TOKEN")
    reg["stdin"] = sys.stdin.read()[:200]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(reg) + "\n")
def ev(e, **k):
    print(json.dumps({"event": e, **k, "t_epoch": round(time.time(), 3)}), flush=True)
if "teams-local-admin-api" not in a:
    print(%r)
    sys.exit(0)
if os.environ.get("FAKE_WS_MODO") == "rejected":
    ev("rejected", status=403); sys.exit(1)
ev("open", subprotocol="siscom.data-token.v1")
pausa = os.environ["FAKE_PAUSA"]
fin = time.time() + 30
while not os.path.exists(pausa) and time.time() < fin:
    time.sleep(0.05)
time.sleep(float(os.environ.get("FAKE_WS_TRAS_S", "0.3")))
code = int(os.environ.get("FAKE_WS_CODE", "1008"))
ev("close", code=code, reason="Data token revoked")
sys.exit(0 if code == 1008 else 1)
""" % (_REF,)


def _e2e_corte(tmp_path, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for nombre, codigo in (
        ("curl", _FAKE_CURL_CORTE),
        ("docker", _FAKE_DOCKER_CORTE),
    ):
        p = bin_dir / nombre
        p.write_text(codigo)
        p.chmod(0o755)
    log = tmp_path / "llamadas.jsonl"
    # Globales que deja e2e_setup (probado aparte).
    guion = (
        f'source "{STACK / "stack.sh"}"; '
        f"E2E_TEAM_ID={_TEAM} E2E_A_MEMBER={_AM} E2E_DEVICE_REF={_REF} "
        "E2E_UNIT_ID=cccccccc-0000-0000-0000-00000000000c "
        "E2E_A_TOKEN=tok-a E2E_B_TOKEN=tok-b; "
        "e2e_case_pause"
    )
    r = subprocess.run(
        ["bash", "-c", guion],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_PAUSA": str(tmp_path / "pausa"),
            "TEAMS_ADMIN_API_PORT": "18090",
            "TEAMS_SISCOM_API_PORT": "18000",
            **env,
        },
    )
    llamadas = (
        [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    )
    return r, llamadas


def test_e2e_case_pause_pasa_con_401_y_1008_dentro_de_10_s(tmp_path):
    r, llamadas = _e2e_corte(tmp_path)
    assert r.returncode == 0, r.stderr
    for n in range(1, 6):
        assert re.search(_TS_MS + rf" paso {n}: ", r.stdout), (n, r.stdout)
    assert re.search(_TS_MS + r" paso 5: B recibe HTTP 401", r.stdout)
    assert re.search(_TS_MS + r" paso 5: el WS de B se cerró con código 1008", r.stdout)
    assert re.search(
        _TS_MS + r" ✅ delta\(pausa → 401\) = \d+ ms ≤ 10000 ms", r.stdout
    ), r.stdout
    assert re.search(
        _TS_MS + r" ✅ delta\(pausa → cierre 1008\) = \d+ ms ≤ 10000 ms", r.stdout
    ), r.stdout
    assert re.search(
        _TS_MS + r" ✅ delta\(pausa → cierre 1008\) = \d+ ms ≤ 7000 ms", r.stdout
    ), r.stdout
    # Orden de los pasos en la salida.
    pos = [r.stdout.index(f"paso {n}:") for n in range(1, 6)]
    assert pos == sorted(pos)


def test_e2e_case_pause_llama_a_la_api_como_dice_la_historia(tmp_path):
    r, llamadas = _e2e_corte(tmp_path)
    assert r.returncode == 0, r.stderr
    curl = [c for c in llamadas if c["bin"] == "curl"]
    admin = [
        (c["m"], c["url"].split("/api/v1", 1)[1], c["auth"])
        for c in curl
        if c["url"].startswith("http://127.0.0.1:18090/")
    ]
    team = f"/teams/{_TEAM}"
    assert admin == [
        ("POST", f"{team}/members/{_AM}/shares", "tok-a"),
        ("POST", "/auth/data-token", "tok-b"),
        ("PATCH", f"{team}/shares/{_SHARE}", "tok-a"),
    ]
    alta = json.loads(curl[0]["body"])
    assert alta["source_type"] == "vehicle"
    assert alta["unit_id"] == "cccccccc-0000-0000-0000-00000000000c"
    from datetime import datetime, timezone

    falta = datetime.fromisoformat(alta["expires_at"]) - datetime.now(timezone.utc)
    assert 3500 < falta.total_seconds() <= 3600
    pausa = next(c for c in curl if c["m"] == "PATCH")
    assert json.loads(pausa["body"]) == {"status": "paused"}
    # communications/latest siempre con el mismo data token de B: 200 antes de
    # la pausa y polling hasta el 401 después.
    siscom = [c for c in curl if c["url"].startswith("http://127.0.0.1:18000/")]
    assert len(siscom) >= 2
    for c in siscom:
        assert c["url"] == (
            f"http://127.0.0.1:18000/api/v1/devices/{_REF}/communications/latest"
        )
        assert c["auth"] == _DT
    pos = [
        i for i, c in enumerate(curl) if c["url"].startswith("http://127.0.0.1:18000/")
    ]
    i_pausa = next(i for i, c in enumerate(curl) if c["m"] == "PATCH")
    assert pos[0] < i_pausa < pos[-1]


def test_e2e_case_pause_abre_el_ws_con_ws_watch_sin_token_en_argv(tmp_path):
    r, llamadas = _e2e_corte(tmp_path)
    assert r.returncode == 0, r.stderr
    docker = [c for c in llamadas if c["bin"] == "docker"]
    assert len(docker) == 1
    assert docker[0]["args"] == [
        "exec",
        "-i",
        "-e",
        "E2E_DATA_TOKEN",
        "teams-local-admin-api",
        "python",
        "-",
        f"ws://siscom-api:8000/api/v1/stream?device_ids={_REF}",
        "--deadline",
        "60",
    ]
    assert docker[0]["env_token"] == _DT
    assert _DT not in " ".join(docker[0]["args"])
    # El script que recibe por stdin es ws_watch.py.
    assert docker[0]["stdin"].startswith('"""Vigía WebSocket')


def test_e2e_case_pause_falla_si_el_ws_cierra_con_otro_codigo(tmp_path):
    r, _ = _e2e_corte(tmp_path, FAKE_WS_CODE="1011")
    assert r.returncode == 1
    assert "se cerró con 1011, no con 1008" in r.stderr


def test_e2e_case_pause_falla_si_no_llega_el_401(tmp_path):
    r, _ = _e2e_corte(tmp_path, FAKE_401_TRAS_S="99", TEAMS_E2E_CORTE_VENTANA_S="2")
    assert r.returncode == 1
    assert "B no recibió 401 en 2 s tras la pausa" in r.stderr


def test_e2e_case_pause_falla_con_un_codigo_inesperado(tmp_path):
    r, _ = _e2e_corte(tmp_path, FAKE_CODIGO_CORTE="500")
    assert r.returncode == 1
    assert "se esperaba 200 o 401 y llegó 500" in r.stderr


def test_e2e_case_pause_falla_si_el_ws_no_abre(tmp_path):
    r, llamadas = _e2e_corte(tmp_path, FAKE_WS_MODO="rejected")
    assert r.returncode == 1
    assert "el WS de B no se abrió" in r.stderr
    # Sin WS abierto no se pausa.
    assert not any(c.get("m") == "PATCH" for c in llamadas)


@pytest.mark.parametrize(
    "hasta,rc,texto",
    [
        (10000, 0, "✅ delta(pausa → 401) = 10000 ms ≤ 10000 ms"),
        (10001, 1, "delta(pausa → 401) = 10001 ms > 10000 ms"),
    ],
)
def test_e2e_asegura_corte_limite_de_10_s(hasta, rc, texto):
    r = _bash_source(f"e2e_asegura_corte 401 1000 {1000 + hasta}")
    assert r.returncode == rc, r.stderr
    assert texto in (r.stdout + r.stderr)


@pytest.mark.parametrize(
    "hasta,rc,texto",
    [
        (7000, 0, "✅ delta(pausa → cierre 1008) = 7000 ms ≤ 7000 ms"),
        (7001, 1, "delta(pausa → cierre 1008) = 7001 ms > 7000 ms"),
    ],
)
def test_e2e_asegura_corte_limite_de_7_s_para_el_ws(hasta, rc, texto):
    r = _bash_source(
        f'e2e_asegura_corte "cierre 1008" 1000 {1000 + hasta} "$E2E_WS_LIMITE_MS"'
    )
    assert r.returncode == rc, r.stderr
    assert texto in (r.stdout + r.stderr)


def test_e2e_pause_sin_argumento_corre_el_caso_corte():
    texto = (STACK / "stack.sh").read_text()
    assert re.search(r"corte\)\s*e2e_corre_caso corte e2e_case_pause\b", texto)
    assert "E2E_CORTE_LIMITE_MS=10000" in texto
    assert "E2E_WS_LIMITE_MS=7000" in texto


# ── Caso 2: extensión sin corte, e2e_case_extension (NEXUS-S3-05c-a T7) ──────
# curl falso: el primer POST /auth/data-token da _DT (antes de extender) y los
# siguientes _DT2. Con FAKE_EXT_CORTE_TRAS_S, siscom-api da 401 a _DT esos
# segundos después de extender (regresión simulada). docker falso: imita
# ws_watch --close-after (client_close 1000) o, con FAKE_WS_CIERRA_S, un
# cierre 1008 del servidor tras extender.

_DT2 = "v4.public.eyJkZXNwdWVzIjoiZXh0In0DDDDEEEEFFFF"

_FAKE_CURL_EXT = r"""#!/usr/bin/env python3
import json, os, re, sys, time
a = sys.argv[1:]
metodo, cuerpo, fmt, auth = "GET", None, None, None
url = next(x for x in a if x.startswith("http"))
i = 0
while i < len(a) - 1:
    if a[i] == "-X": metodo = a[i + 1]; i += 1
    elif a[i] == "-d": cuerpo = a[i + 1]; i += 1
    elif a[i] == "-w": fmt = a[i + 1]; i += 1
    elif a[i] == "-H":
        if a[i + 1].startswith("Authorization:"): auth = a[i + 1].split()[-1]
        i += 1
    i += 1
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"bin": "curl", "m": metodo, "url": url, "auth": auth,
                        "body": cuerpo, "t": time.time()}) + "\n")
TEAM, AM, SHARE, REF = %r, %r, %r, %r
DT, DT2 = %r, %r
ext = os.environ["FAKE_EXT"]
ruta = re.sub(r"^http://127\.0\.0\.1:\d+/api/v1", "", url)
def responde(code, payload):
    sys.stdout.write(json.dumps(payload))
    if fmt: sys.stdout.write(fmt.replace("%%{http_code}", str(code)))
    sys.exit(0)
if url.startswith("http://127.0.0.1:18000/") and ruta == f"/devices/{REF}/communications/latest":
    if auth not in (DT, DT2): responde(401, {"detail": "token"})
    corte = os.environ.get("FAKE_EXT_CORTE_TRAS_S")
    if corte and auth == DT and os.path.exists(ext):
        if time.time() - float(open(ext).read()) >= float(corte):
            responde(401, {"detail": "revoked"})
    responde(200, [{"device_id": REF}])
if metodo == "POST" and ruta == f"/teams/{TEAM}/members/{AM}/shares":
    exp = json.loads(cuerpo)["expires_at"]
    responde(201, {"data": {"id": SHARE, "status": "active", "expires_at": exp}})
if metodo == "POST" and ruta == "/auth/data-token":
    n = os.environ["FAKE_EXT"] + ".n"
    previo = os.path.exists(n)
    open(n, "a").close()
    responde(200, {"token": DT2 if previo else DT, "expires_in": 300})
if metodo == "PATCH" and ruta == f"/teams/{TEAM}/shares/{SHARE}":
    c = json.loads(cuerpo)
    if "status" not in c:
        with open(ext, "w") as f: f.write(str(time.time()))
    estado = os.environ.get("FAKE_EXT_ESTADO", "active") if "status" not in c else c["status"]
    responde(200, {"data": {"id": SHARE, "status": estado, "expires_at": c.get("expires_at")}})
responde(404, {"detail": "no"})
""" % (_TEAM, _AM, _SHARE, _REF, _DT, _DT2)

_FAKE_DOCKER_EXT = r"""#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
reg = {"bin": "docker", "args": a}
if "teams-local-admin-api" in a:
    reg["env_token"] = os.environ.get("E2E_DATA_TOKEN")
    reg["stdin"] = sys.stdin.read()[:200]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(reg) + "\n")
def ev(e, **k):
    print(json.dumps({"event": e, **k, "t_epoch": round(time.time(), 3)}), flush=True)
if os.environ.get("FAKE_WS_MODO") == "rejected":
    ev("rejected", status=403); sys.exit(1)
ev("open", subprotocol="siscom.data-token.v1")
t0 = time.time()
# El falso cierra antes que el real: FAKE_CLOSE_AFTER cuenta desde la extensión
# (el PATCH escribe FAKE_EXT), igual que la ventana del guion, para que la carga
# de la máquina entre abrir y extender no se coma el margen. Tope: --close-after
# real desde la apertura.
close_after = float(a[a.index("--close-after") + 1])
tras_ext = os.environ.get("FAKE_CLOSE_AFTER")
cierra = os.environ.get("FAKE_WS_CIERRA_S")
ext = os.environ["FAKE_EXT"]
def desde_ext():
    try: return time.time() - float(open(ext).read())
    except (OSError, ValueError): return None
while time.time() - t0 < close_after:
    d = desde_ext()
    if cierra and d is not None and d >= float(cierra):
        ev("close", code=1008, reason="Data token revoked"); sys.exit(1)
    if tras_ext and d is not None and d >= float(tras_ext):
        break
    time.sleep(0.05)
ev("client_close", code=1000, echo=1000)
sys.exit(0)
"""


def _e2e_ext(tmp_path, *, share_previo: bool = False, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for nombre, codigo in (("curl", _FAKE_CURL_EXT), ("docker", _FAKE_DOCKER_EXT)):
        p = bin_dir / nombre
        p.write_text(codigo)
        p.chmod(0o755)
    log = tmp_path / "llamadas.jsonl"
    previo = f"E2E_SHARE_ID={_SHARE} " if share_previo else "E2E_SHARE_ID= "
    guion = (
        f'source "{STACK / "stack.sh"}"; '
        f"E2E_TEAM_ID={_TEAM} E2E_A_MEMBER={_AM} E2E_DEVICE_REF={_REF} "
        "E2E_UNIT_ID=cccccccc-0000-0000-0000-00000000000c "
        f"E2E_A_TOKEN=tok-a E2E_B_TOKEN=tok-b {previo}; "
        "e2e_case_extension"
    )
    r = subprocess.run(
        ["bash", "-c", guion],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_EXT": str(tmp_path / "ext"),
            "TEAMS_ADMIN_API_PORT": "18090",
            "TEAMS_SISCOM_API_PORT": "18000",
            "TEAMS_E2E_EXT_OBSERVA_S": "2",
            "TEAMS_E2E_EXT_SONDEO_S": "0.3",
            "FAKE_CLOSE_AFTER": "3.5",
            **env,
        },
    )
    llamadas = (
        [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    )
    return r, llamadas


def test_e2e_case_extension_pasa_sin_401_ni_cierre_y_cierra_limpio(tmp_path):
    r, _ = _e2e_ext(tmp_path)
    assert r.returncode == 0, r.stderr
    for n in range(1, 7):
        assert re.search(_TS_MS + rf" paso {n}: ", r.stdout), (n, r.stdout)
    pos = [r.stdout.index(f"paso {n}:") for n in range(1, 7)]
    assert pos == sorted(pos)
    assert re.search(
        _TS_MS + r" paso 5: B siguió con HTTP 200 en \d+ sondeos .* durante \d+ ms "
        r"\(inicio del último sondeo\) ≥ 2000 ms; el WS sigue abierto, sin close",
        r.stdout,
    ), r.stdout
    assert re.search(
        _TS_MS + r" paso 6: B cerró el WS de forma limpia \(código 1000", r.stdout
    )
    assert _DT not in r.stdout and _DT2 not in r.stdout


def test_e2e_case_extension_llama_a_la_api_como_dice_la_historia(tmp_path):
    from datetime import datetime, timedelta, timezone

    r, llamadas = _e2e_ext(tmp_path)
    assert r.returncode == 0, r.stderr
    curl = [c for c in llamadas if c["bin"] == "curl"]
    admin = [
        (c["m"], c["url"].split("/api/v1", 1)[1], c["auth"])
        for c in curl
        if c["url"].startswith("http://127.0.0.1:18090/")
    ]
    team = f"/teams/{_TEAM}"
    assert admin == [
        ("POST", f"{team}/members/{_AM}/shares", "tok-a"),
        ("POST", "/auth/data-token", "tok-b"),
        ("PATCH", f"{team}/shares/{_SHARE}", "tok-a"),
        ("POST", "/auth/data-token", "tok-b"),
    ]
    alta = json.loads(curl[0]["body"])
    corto = datetime.fromisoformat(alta["expires_at"])
    falta = corto - datetime.now(timezone.utc)
    # Vigencia corta: dos minutos, no la hora del caso de corte.
    assert 60 < falta.total_seconds() <= 120
    patch = next(c for c in curl if c["m"] == "PATCH")
    extension = json.loads(patch["body"])
    # Extender es un PATCH solo de expires_at: +1 h sobre la vigencia corta.
    assert set(extension) == {"expires_at"}
    assert datetime.fromisoformat(extension["expires_at"]) - corto == timedelta(hours=1)


def test_e2e_case_extension_sondea_con_el_token_de_antes_durante_la_ventana(
    tmp_path,
):
    r, llamadas = _e2e_ext(tmp_path)
    assert r.returncode == 0, r.stderr
    curl = [c for c in llamadas if c["bin"] == "curl"]
    t_ext = next(c["t"] for c in curl if c["m"] == "PATCH")
    tras = [
        c
        for c in curl
        if c["url"].startswith("http://127.0.0.1:18000/") and c["t"] > t_ext
    ]
    antes = [c for c in tras if c["auth"] == _DT]
    despues = [c for c in tras if c["auth"] == _DT2]
    assert len(antes) >= 3 and len(despues) >= 3
    # El último sondeo con el token de ANTES llega tras la ventana (2 s aquí).
    assert antes[-1]["t"] - t_ext >= 2


def test_e2e_case_extension_abre_el_ws_con_close_after_sin_token_en_argv(tmp_path):
    r, llamadas = _e2e_ext(tmp_path)
    assert r.returncode == 0, r.stderr
    docker = [c for c in llamadas if c["bin"] == "docker"]
    assert len(docker) == 1
    assert docker[0]["args"] == [
        "exec",
        "-i",
        "-e",
        "E2E_DATA_TOKEN",
        "teams-local-admin-api",
        "python",
        "-",
        f"ws://siscom-api:8000/api/v1/stream?device_ids={_REF}",
        "--deadline",
        "27",
        "--close-after",
        "12",
    ]
    assert docker[0]["env_token"] == _DT
    assert docker[0]["stdin"].startswith('"""Vigía WebSocket')


def test_e2e_case_extension_reanuda_el_share_del_caso_de_corte(tmp_path):
    r, llamadas = _e2e_ext(tmp_path, share_previo=True)
    assert r.returncode == 0, r.stderr
    curl = [c for c in llamadas if c["bin"] == "curl"]
    assert not any(c["m"] == "POST" and c["url"].endswith("/shares") for c in curl)
    patches = [json.loads(c["body"]) for c in curl if c["m"] == "PATCH"]
    assert patches[0]["status"] == "active" and "expires_at" in patches[0]
    assert set(patches[1]) == {"expires_at"}
    assert re.search(_TS_MS + r" paso 1: A reanuda el share", r.stdout)


def test_e2e_case_extension_falla_si_el_token_de_antes_recibe_401(tmp_path):
    r, _ = _e2e_ext(tmp_path, FAKE_EXT_CORTE_TRAS_S="0.5")
    assert r.returncode == 1
    assert re.search(r"recibió HTTP 401, se esperaba 200", r.stderr), r.stderr


def test_e2e_case_extension_falla_si_el_ws_se_cierra(tmp_path):
    r, _ = _e2e_ext(tmp_path, FAKE_WS_CIERRA_S="0.5")
    assert r.returncode == 1
    assert "el WS de B se cerró con 1008" in r.stderr


def test_e2e_case_extension_falla_si_el_ws_no_sigue_abierto(tmp_path):
    # El vigía se va antes de acabar la ventana de observación.
    r, _ = _e2e_ext(tmp_path, FAKE_CLOSE_AFTER="0.5")
    assert r.returncode == 1
    assert "terminó antes de acabar la observación" in r.stderr


def test_e2e_case_extension_falla_si_extender_no_deja_el_share_activo(tmp_path):
    r, _ = _e2e_ext(tmp_path, FAKE_EXT_ESTADO="paused")
    assert r.returncode == 1
    assert "tras extender, el share no sigue activo" in r.stderr


def test_e2e_case_extension_falla_si_el_ws_no_abre(tmp_path):
    r, llamadas = _e2e_ext(tmp_path, FAKE_WS_MODO="rejected")
    assert r.returncode == 1
    assert "el WS de B no se abrió" in r.stderr
    assert not any(c.get("m") == "PATCH" for c in llamadas)


@pytest.mark.parametrize("valor", ["11", "abc"])
def test_e2e_pause_extension_no_acorta_la_ventana_en_el_stack(valor):
    r = _stack_sh_env(
        "e2e-pause", "extension", TEAMS_E2E_EXT_OBSERVA_S=valor, TEAMS_E2E_TIMEOUT="20"
    )
    assert r.returncode == 2, r.stderr
    assert "TEAMS_E2E_EXT_OBSERVA_S" in r.stderr


def test_e2e_pause_extension_observa_al_menos_2x_scope_revalidate(compose):
    texto = (STACK / "stack.sh").read_text()
    assert re.search(
        r"extension\)\s*e2e_corre_caso extension e2e_case_extension\b", texto
    )
    revalida = int(
        compose["services"]["siscom-api"]["environment"]["SCOPE_REVALIDATE_SECS"]
    )
    minimo = int(re.search(r"^E2E_EXT_MIN_S=(\d+)$", texto, re.M).group(1))
    assert minimo >= 2 * revalida
    assert minimo == 12


# ── e2e_case_valkey_down: caso 3, Valkey caído (NEXUS-S3-05c-a T8) ──────────
# docker falso con estado (Valkey corriendo o parado, sus claves, el outbox y
# los vecinos) y curl falso que emite data tokens con formato PASETO v4.public
# real: el guion lee su scope_ref.

_REF_ANTES = "0a0a0a0a-0000-4000-8000-00000000000a"
_REF_NUEVO = "0b0b0b0b-0000-4000-8000-00000000000b"
_UB = "bbbbbbbb-0000-0000-0000-00000000000b"
_VK_PW = "f00dfeedcafe0123456789abcdef0000"


def _dt_v4(scope_ref: str) -> str:
    import base64

    cuerpo = json.dumps({"scope_ref": scope_ref, "jti": "x"}).encode() + b"\0" * 64
    return "v4.public." + base64.urlsafe_b64encode(cuerpo).decode().rstrip("=")


_DT_ANTES, _DT_NUEVO = _dt_v4(_REF_ANTES), _dt_v4(_REF_NUEVO)

_FAKE_ESTADO = r"""
import json, os
P = os.environ["FAKE_STATE"]
def carga():
    if not os.path.exists(P):
        return {"valkey": "running", "salud": 0, "claves": [], "outbox": 0, "emitidos": 0}
    return json.load(open(P))
def guarda(s):
    json.dump(s, open(P, "w"))
"""

_FAKE_CURL_VK = (
    r"""#!/usr/bin/env python3
import json, os, re, sys, time
"""
    + _FAKE_ESTADO
    + r"""
a = sys.argv[1:]
metodo, cuerpo, fmt, auth = "GET", None, None, None
url = next(x for x in a if x.startswith("http"))
i = 0
while i < len(a) - 1:
    if a[i] == "-X": metodo = a[i + 1]; i += 1
    elif a[i] == "-d": cuerpo = a[i + 1]; i += 1
    elif a[i] == "-w": fmt = a[i + 1]; i += 1
    elif a[i] == "-H":
        if a[i + 1].startswith("Authorization:"): auth = a[i + 1].split()[-1]
        i += 1
    i += 1
s = carga()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"bin": "curl", "m": metodo, "url": url, "auth": auth,
                        "body": cuerpo, "valkey": s["valkey"]}) + "\n")
TEAM, AM, SHARE, REF = %r, %r, %r, %r
DT_ANTES, DT_NUEVO, REF_ANTES = %r, %r, %r
ruta = re.sub(r"^http://127\.0\.0\.1:\d+/api/v1", "", url)
def responde(code, payload):
    sys.stdout.write(json.dumps(payload))
    if fmt: sys.stdout.write(fmt.replace("%%{http_code}", str(code)))
    sys.exit(0)
if url.startswith("http://127.0.0.1:18000/") and ruta == f"/devices/{REF}/communications/latest":
    # El token viejo vale hasta que Valkey se para: al volver, sin claves, da 401.
    if auth == DT_ANTES and not s.get("parado_alguna_vez"):
        responde(200, [{"device_id": REF}])
    if auth == DT_NUEVO:
        responde(int(os.environ.get("FAKE_NUEVO_CODE", "403")), {"detail": "scope"})
    responde(401, {"detail": "token"})
if metodo == "POST" and ruta == f"/teams/{TEAM}/members/{AM}/shares":
    responde(201, {"data": {"id": SHARE, "status": "active"}})
if metodo == "PATCH" and ruta == f"/teams/{TEAM}/shares/{SHARE}":
    c = json.loads(cuerpo)
    if c.get("status") == "paused":
        if os.environ.get("FAKE_PAUSA_DUERME"):
            time.sleep(float(os.environ["FAKE_PAUSA_DUERME"]))
        code = int(os.environ.get("FAKE_PAUSA_CODE", "200"))
        if code < 300 and not os.environ.get("FAKE_SIN_OUTBOX"):
            s["outbox"] += 1; guarda(s)
        responde(code, {"data": {"id": SHARE, "status": "paused"}})
    responde(200, {"data": {"id": SHARE, "status": c.get("status", "active")}})
if metodo == "POST" and ruta == "/auth/data-token":
    if s["outbox"]:
        if s["valkey"] != "running":
            responde(503, {"detail": "pendiente"})
        if not os.environ.get("FAKE_SIN_VACIADO"):
            s["outbox"] = 0
            if not os.environ.get("FAKE_SIN_MARCA"):
                s["claves"].append(f"dt:scope:{REF_ANTES}:revoked")
    s["emitidos"] += 1; guarda(s)
    responde(200, {"token": DT_ANTES if s["emitidos"] == 1 else DT_NUEVO, "expires_in": 300})
responde(404, {"detail": "no"})
""" % (_TEAM, _AM, _SHARE, _REF, _DT_ANTES, _DT_NUEVO, _REF_ANTES)
)

_FAKE_DOCKER_VK = (
    r"""#!/usr/bin/env python3
import json, os, sys
"""
    + _FAKE_ESTADO
    + r"""
a = sys.argv[1:]
s = carga()
reg = {"bin": "docker", "args": a}
if "teams-local-valkey" in a and a[0] == "exec":
    reg["env_auth"] = os.environ.get("REDISCLI_AUTH")
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(reg) + "\n")
REF = %r
IDS = {"f1": "/otro-proyecto", "s1": "/teams-local-admin-api",
       "s2": "/teams-local-postgres", "s3": "/teams-local-valkey"}
if a[:2] == ["ps", "-aq"]:
    ids = [k for k in IDS if "--filter" not in a or k.startswith("s")]
    print("\n".join(ids)); sys.exit(0)
if a[0] == "inspect" and a[2].startswith("{{.Id}}"):
    for k in a[3:]:
        inicio = "T0"
        if k == "s1" and os.environ.get("FAKE_VECINO_CAMBIA") and s["valkey"] != "running":
            inicio = "T1"
        if k == "s1" and os.environ.get("FAKE_VECINO_CAMBIA") and s.get("parado_alguna_vez"):
            inicio = "T1"
        estado = s["valkey"] if k == "s3" else "running"
        print(f"{k} {IDS[k]} {estado} {inicio}")
    sys.exit(0)
if a[0] == "inspect" and a[-1] == "teams-local-valkey":
    if s["valkey"] != "running":
        print("exited "); sys.exit(0)
    s["salud"] += 1; guarda(s)
    print("running " + ("healthy" if s["salud"] > 1 else "starting")); sys.exit(0)
if a[0] == "stop":
    s["valkey"] = "exited"; s["parado_alguna_vez"] = True; guarda(s); sys.exit(0)
if a[0] == "start":
    # Sin persistencia: Valkey vuelve sin ninguna clave.
    s["valkey"] = "running"; s["salud"] = 0; s["claves"] = []; guarda(s); sys.exit(0)
if a[0] == "exec" and "teams-local-postgres" in a:
    sql = a[-1]
    if "string_agg" in sql: print("paused")
    else: print(s["outbox"])
    sys.exit(0)
if a[0] == "exec" and "teams-local-valkey" in a:
    if s["valkey"] != "running":
        print("Could not connect", file=sys.stderr); sys.exit(1)
    i = a.index("valkey-cli")
    cmd = a[i + 4:]
    if cmd[0] == "EXISTS":
        print(1 if cmd[1] in s["claves"] else 0)
    elif cmd[0] == "HGET":
        print('{"id": "x"}' if os.environ.get("FAKE_SCOPE_INCLUYE") and cmd[2] == REF else "")
    sys.exit(0)
print("docker falso: no esperaba " + " ".join(a), file=sys.stderr)
sys.exit(1)
""" % (_REF,)
)


def _e2e_vk(tmp_path, *, funcion="e2e_case_valkey_down", envfile=True, pre="", **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for nombre, codigo in (("curl", _FAKE_CURL_VK), ("docker", _FAKE_DOCKER_VK)):
        p = bin_dir / nombre
        p.write_text(codigo)
        p.chmod(0o755)
    log = tmp_path / "llamadas.jsonl"
    env_file = tmp_path / "env"
    if envfile:
        env_file.write_text(f"PASETO_SECRET_KEY=x\nVALKEY_RESOLVER_PASSWORD={_VK_PW}\n")
    guion = (
        f'source "{STACK / "stack.sh"}"; ENV_FILE="{env_file}"; '
        f"E2E_TEAM_ID={_TEAM} E2E_A_MEMBER={_AM} E2E_DEVICE_REF={_REF} "
        f"E2E_UNIT_ID=cccccccc-0000-0000-0000-00000000000c E2E_B_USER={_UB} "
        "E2E_A_TOKEN=tok-a E2E_B_TOKEN=tok-b E2E_SHARE_ID=; "
        # Como en cmd_e2e_pause_run: el caso se llama dentro de un `||`.
        f"{funcion} || exit $?"
    )
    r = subprocess.run(
        [*pre.split(), "bash", "-c", guion],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_STATE": str(tmp_path / "estado.json"),
            "TEAMS_ADMIN_API_PORT": "18090",
            "TEAMS_SISCOM_API_PORT": "18000",
            **env,
        },
    )
    llamadas = (
        [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    )
    return r, llamadas


def _ciclo_valkey(llamadas):
    return [
        c["args"]
        for c in llamadas
        if c["bin"] == "docker" and c["args"][0] in ("stop", "start", "restart")
    ]


def test_e2e_case_valkey_down_pasa_y_registra_los_seis_pasos(tmp_path):
    r, _ = _e2e_vk(tmp_path)
    assert r.returncode == 0, r.stderr
    for n in range(1, 7):
        assert re.search(_TS_MS + rf" paso {n}: ", r.stdout), (n, r.stdout)
    pos = [r.stdout.index(f"paso {n}:") for n in range(1, 7)]
    assert pos == sorted(pos)
    assert "paso 2: docker stop teams-local-valkey" in r.stdout
    assert "paso 5: docker start teams-local-valkey" in r.stdout
    assert (
        f"✅ valkey-cli --user dt_resolver EXISTS dt:scope:{_REF_ANTES}:revoked = 1"
        in r.stdout
    )
    assert "✅ revocation_outbox sin filas pendientes de B" in r.stdout
    assert f"✅ HGET dt:scope:{_REF_NUEVO}:dev {_REF} vacío" in r.stdout
    assert "✅ siscom-api responde 403" in r.stdout
    assert "ningún otro contenedor cambió" in r.stdout
    assert re.search(
        r"paso 4: revocation_outbox: 1 fila\(s\) pendiente\(s\) de B", r.stdout
    )


def test_e2e_case_valkey_down_solo_para_y_arranca_teams_local_valkey(tmp_path):
    r, llamadas = _e2e_vk(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _ciclo_valkey(llamadas) == [
        ["stop", "teams-local-valkey"],
        ["start", "teams-local-valkey"],
    ]
    # La pausa ocurre con Valkey parado y la emisión siguiente, ya arrancado.
    curl = [c for c in llamadas if c["bin"] == "curl"]
    pausa = next(c for c in curl if c["m"] == "PATCH")
    assert json.loads(pausa["body"]) == {"status": "paused"}
    assert pausa["valkey"] == "exited"
    emisiones = [c for c in curl if c["url"].endswith("/auth/data-token")]
    assert [c["valkey"] for c in emisiones] == ["running", "running"]
    assert [c["auth"] for c in emisiones] == ["tok-b", "tok-b"]


def test_e2e_case_valkey_down_valkey_cli_con_dt_resolver_y_clave_por_entorno(tmp_path):
    r, llamadas = _e2e_vk(tmp_path)
    assert r.returncode == 0, r.stderr
    cli = [c for c in llamadas if c["bin"] == "docker" and "valkey-cli" in c["args"]]
    assert cli
    for c in cli:
        assert c["args"][:7] == [
            "exec",
            "-e",
            "REDISCLI_AUTH",
            "-e",
            "VALKEYCLI_AUTH",
            "teams-local-valkey",
            "valkey-cli",
        ]
        assert c["args"][7:10] == ["--user", "dt_resolver", "--no-auth-warning"]
        assert c["env_auth"] == _VK_PW
        assert _VK_PW not in " ".join(c["args"])
    assert ["EXISTS", f"dt:scope:{_REF_ANTES}:revoked"] in [c["args"][10:] for c in cli]
    assert _VK_PW not in r.stdout + r.stderr
    assert _DT_ANTES not in r.stdout and _DT_NUEVO not in r.stdout


def test_e2e_case_valkey_down_lee_el_outbox_con_psql_en_teams_local_postgres(tmp_path):
    r, llamadas = _e2e_vk(tmp_path)
    assert r.returncode == 0, r.stderr
    psql = [
        c["args"]
        for c in llamadas
        if c["bin"] == "docker" and "teams-local-postgres" in c["args"]
    ]
    assert psql
    for args in psql:
        assert args[:6] == [
            "exec",
            "teams-local-postgres",
            "psql",
            "-U",
            "siscom",
            "-d",
        ]
        assert "revocation_outbox" in args[-1] and f"'{_UB}'" in args[-1]


def test_e2e_case_valkey_down_falla_si_no_se_escribe_la_marca_revoked(tmp_path):
    # El 401 del token viejo llega igual (Valkey reinició vacío): no basta.
    r, llamadas = _e2e_vk(tmp_path, FAKE_SIN_MARCA="1")
    assert r.returncode == 1
    assert f"EXISTS dt:scope:{_REF_ANTES}:revoked = 0, se esperaba 1" in r.stderr
    assert _ciclo_valkey(llamadas)[-1] == ["start", "teams-local-valkey"]


def test_e2e_case_valkey_down_falla_si_el_outbox_no_queda_pendiente(tmp_path):
    r, llamadas = _e2e_vk(tmp_path, FAKE_SIN_OUTBOX="1")
    assert r.returncode == 1
    assert "no tiene filas pendientes de B tras la pausa" in r.stderr
    # El paso falló con Valkey parado: el caso lo vuelve a arrancar.
    assert _ciclo_valkey(llamadas) == [
        ["stop", "teams-local-valkey"],
        ["start", "teams-local-valkey"],
    ]


def test_e2e_case_valkey_down_falla_si_la_pausa_no_da_2xx(tmp_path):
    r, llamadas = _e2e_vk(tmp_path, FAKE_PAUSA_CODE="503")
    assert r.returncode == 1
    assert "se esperaba 2xx y llegó 503" in r.stderr
    assert _ciclo_valkey(llamadas)[-1] == ["start", "teams-local-valkey"]


def test_e2e_case_valkey_down_falla_si_el_scope_nuevo_incluye_la_unidad(tmp_path):
    r, _ = _e2e_vk(tmp_path, FAKE_SCOPE_INCLUYE="1", FAKE_NUEVO_CODE="200")
    assert r.returncode == 1
    assert f"el scope nuevo de B incluye {_REF}" in r.stderr
    assert "se esperaba 401 o 403 y llegó 200" in r.stderr


def test_e2e_case_valkey_down_falla_si_cambia_otro_contenedor(tmp_path):
    r, _ = _e2e_vk(tmp_path, FAKE_VECINO_CAMBIA="1")
    assert r.returncode == 1
    assert "cambiaron contenedores distintos de teams-local-valkey" in r.stderr
    assert "/teams-local-admin-api running T1" in r.stderr


def test_e2e_case_valkey_down_sin_clave_en_env_no_para_valkey(tmp_path):
    r, llamadas = _e2e_vk(tmp_path, envfile=False)
    assert r.returncode == 1
    assert "falta VALKEY_RESOLVER_PASSWORD" in r.stderr
    assert _ciclo_valkey(llamadas) == []


def test_e2e_case_valkey_down_trap_exit_arranca_valkey_si_el_guion_aborta(tmp_path):
    # Sin el envoltorio: el paso falla con Valkey parado y el bash termina.
    r, llamadas = _e2e_vk(
        tmp_path, funcion="e2e_valkey_caido_pasos", FAKE_PAUSA_CODE="500"
    )
    assert r.returncode == 1
    assert "docker start teams-local-valkey" in r.stderr
    assert _ciclo_valkey(llamadas) == [
        ["stop", "teams-local-valkey"],
        ["start", "teams-local-valkey"],
    ]


@_requiere_perl
def test_e2e_case_valkey_down_techo_agotado_arranca_valkey_y_sale_con_142(tmp_path):
    r, llamadas = _e2e_vk(
        tmp_path,
        pre="perl -e alarm(shift);exec(@ARGV) 2",
        FAKE_PAUSA_DUERME="8",
    )
    # Muerto por SIGALRM (cmd_e2e_pause lo ve como 128 + 14 = 142).
    assert r.returncode == -signal.SIGALRM, (r.returncode, r.stderr)
    assert "docker start teams-local-valkey" in r.stderr
    assert _ciclo_valkey(llamadas) == [
        ["stop", "teams-local-valkey"],
        ["start", "teams-local-valkey"],
    ]


def test_e2e_pause_valkey_caido_solo_nombra_teams_local_valkey():
    texto = (STACK / "stack.sh").read_text()
    assert re.search(r"^E2E_VALKEY=teams-local-valkey$", texto, re.M)
    # Fuera de la ayuda (heredoc AYUDA), que nombra los comandos en prosa.
    codigo_sh = re.sub(r"<<AYUDA\n.*?\nAYUDA\n", "", texto, flags=re.S)
    for linea in codigo_sh.splitlines():
        codigo = linea.split("#", 1)[0]
        if re.match(r"\s*docker (stop|start|restart|kill|rm)\b", codigo):
            assert '"$E2E_VALKEY"' in codigo, linea
    assert "trap e2e_valkey_rescate EXIT" in texto
    assert re.search(
        r"valkey-caido\)\s*e2e_corre_caso valkey-caido e2e_case_valkey_down\b", texto
    )


def test_e2e_pause_help_explica_por_que_el_401_solo_no_basta():
    r = _stack_sh("e2e-pause", "--help")
    assert r.returncode == 0
    assert "Por qué el 401 solo no basta" in r.stdout
    assert "sin persistencia" in r.stdout
    assert "dt_resolver" in r.stdout and "revocation_outbox" in r.stdout
    assert "401 o 403" in r.stdout


# ── Caso 4: quitar el GPS, e2e_case_reasignar_gps (NEXUS-S3-BLK-02 T9) ───────
# Los fakes del caso 1 más /unit-devices. FAKE_GPS existe mientras la unidad de
# A está sin GPS; el DELETE deja la marca de corte (FAKE_PAUSA) que miran
# siscom-api y el vigía.

_UNIT = "cccccccc-0000-0000-0000-00000000000c"
_ASIG = "99999999-9999-9999-9999-999999999999"
_IMEI = "860000000000001"

_FAKE_CURL_GPS = _FAKE_CURL_CORTE.replace(
    'if url.startswith("http://127.0.0.1:18000/")',
    r"""gps, UNIT, ASIG, IMEI = os.environ["FAKE_GPS"], %r, %r, %r
if auth == "v4.public.nuevo": responde(int(os.environ["FAKE_NUEVO_CODE"]), [])
if metodo == "POST" and ruta == "/auth/data-token" and os.path.exists(gps):
    responde(200, {"token": "v4.public.nuevo"})
if metodo == "PATCH":
    responde(200, {"data": {"id": SHARE, "status": json.loads(cuerpo)["status"]}})
if metodo == "GET" and ruta == "/unit-devices":
    otra = {"id": SHARE, "unit_id": TEAM, "device_ref": TEAM, "device_id": "otro-equipo"}
    suya = {"id": ASIG, "unit_id": UNIT, "device_ref": REF, "device_id": IMEI}
    responde(200, [otra] if os.path.exists(gps) or os.environ.get("FAKE_SIN_ASIG") else [otra, suya])
if metodo == "DELETE" and ruta == f"/unit-devices/{ASIG}":
    code = int(os.environ.get("FAKE_DELETE_CODE", "200"))
    if code == 200:
        for m in (gps, pausa):
            with open(m, "w") as f: f.write(str(time.time()))
        time.sleep(float(os.environ.get("FAKE_DELETE_DUERME", "0")))
    responde(code, {"message": "x"})
if metodo == "POST" and ruta == "/unit-devices":
    code = int(os.environ.get("FAKE_POST_CODE", "201"))
    if code == 201: os.remove(gps)
    responde(code, {"id": ASIG})
if url.startswith("http://127.0.0.1:18000/")""" % (_UNIT, _ASIG, _IMEI),
    1,
)


def _e2e_gps(tmp_path, *, share_previo: bool = False, pre: str = "", **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for nombre, codigo in (("curl", _FAKE_CURL_GPS), ("docker", _FAKE_DOCKER_CORTE)):
        p = bin_dir / nombre
        p.write_text(codigo)
        p.chmod(0o755)
    log = tmp_path / "llamadas.jsonl"
    share = f"E2E_SHARE_ID={_SHARE} " if share_previo else ""
    # Como en cmd_e2e_pause_run: el caso se llama dentro de un `||`.
    guion = (
        f'source "{STACK / "stack.sh"}"; {share}'
        f"E2E_TEAM_ID={_TEAM} E2E_A_MEMBER={_AM} E2E_DEVICE_REF={_REF} "
        f"E2E_UNIT_ID={_UNIT} E2E_A_TOKEN=tok-a E2E_B_TOKEN=tok-b; "
        "e2e_case_reasignar_gps || exit 1"
    )
    r = subprocess.run(
        [*pre.split(), "bash", "-c", guion],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_PAUSA": str(tmp_path / "corte"),
            "FAKE_GPS": str(tmp_path / "sin-gps"),
            "FAKE_NUEVO_CODE": "403",
            "TEAMS_ADMIN_API_PORT": "18090",
            "TEAMS_SISCOM_API_PORT": "18000",
            **env,
        },
    )
    llamadas = [json.loads(x) for x in log.read_text().splitlines()]
    admin = [
        (c["m"], c["url"].split("/api/v1", 1)[1], c["auth"], c["body"])
        for c in llamadas
        if c["bin"] == "curl" and c["url"].startswith("http://127.0.0.1:18090/")
    ]
    return r, admin, (tmp_path / "sin-gps").exists()


def test_e2e_case_reasignar_gps_pasa_y_registra_los_pasos(tmp_path):
    r, admin, sin_gps = _e2e_gps(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    pos = [re.search(_TS_MS + rf" paso {n}: ", r.stdout).start() for n in range(1, 8)]
    assert pos == sorted(pos)
    for hito in ("401", "cierre 1008"):
        assert re.search(
            _TS_MS + rf" ✅ delta\(desasignación → {hito}\) = \d+ ms ≤ 10000 ms",
            r.stdout,
        ), r.stdout
    assert not sin_gps

    share = f"/teams/{_TEAM}/shares/{_SHARE}"
    assert [c[:3] for c in admin] == [
        ("POST", f"/teams/{_TEAM}/members/{_AM}/shares", "tok-a"),
        ("POST", "/auth/data-token", "tok-b"),
        ("GET", "/unit-devices", "tok-a"),
        ("DELETE", f"/unit-devices/{_ASIG}", "tok-a"),
        ("POST", "/auth/data-token", "tok-b"),
        # Limpieza: el share se pausa antes de devolver el GPS.
        ("PATCH", share, "tok-a"),
        ("GET", "/unit-devices", "tok-a"),
        ("POST", "/unit-devices", "tok-a"),
    ]
    assert json.loads(admin[5][3]) == {"status": "paused"}
    assert json.loads(admin[7][3]) == {"unit_id": _UNIT, "device_id": _IMEI}


def test_e2e_case_reasignar_gps_reanuda_el_share_de_los_casos_anteriores(tmp_path):
    r, admin, sin_gps = _e2e_gps(tmp_path, share_previo=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert admin[0][:2] == ("PATCH", f"/teams/{_TEAM}/shares/{_SHARE}")
    assert json.loads(admin[0][3])["status"] == "active"
    assert not sin_gps


@pytest.mark.parametrize(
    "env,texto",
    [
        (
            {"FAKE_401_TRAS_S": "99", "TEAMS_E2E_CORTE_VENTANA_S": "2"},
            "B no recibió 401 en 2 s tras la desasignación",
        ),
        (
            {"FAKE_WS_TRAS_S": "20", "TEAMS_E2E_CORTE_VENTANA_S": "2"},
            "el WS de B no se cerró en 2 s tras la desasignación",
        ),
        ({"FAKE_WS_CODE": "1011"}, "se cerró con 1011, no con 1008"),
        ({"FAKE_NUEVO_CODE": "200"}, "se esperaba 401 o 403 y llegó 200"),
        ({"FAKE_DELETE_CODE": "500"}, "A desasigna el GPS: se esperaba HTTP 200"),
    ],
    ids=["sin-401", "sin-cierre", "cierre-1011", "token-nuevo-lee", "delete-500"],
)
def test_e2e_case_reasignar_gps_falla_y_devuelve_el_gps(tmp_path, env, texto):
    r, _, sin_gps = _e2e_gps(tmp_path, **env)
    assert r.returncode == 1, r.stdout + r.stderr
    assert texto in r.stderr
    assert not sin_gps


def test_e2e_case_reasignar_gps_falla_si_el_corte_tarda_mas_de_10_s(tmp_path):
    # El fallo que midió QA (23,9 s): el corte llega, pero fuera del límite.
    r, _, sin_gps = _e2e_gps(tmp_path, FAKE_401_TRAS_S="10.5")
    assert r.returncode == 1
    assert re.search(r"delta\(desasignación → 401\) = \d+ ms > 10000 ms", r.stderr)
    assert "✅ delta(desasignación → cierre 1008)" in r.stdout
    assert not sin_gps


@pytest.mark.parametrize("env", [{"FAKE_SIN_ASIG": "1"}, {"FAKE_WS_MODO": "rejected"}])
def test_e2e_case_reasignar_gps_no_quita_el_gps_sin_asignacion_o_sin_ws(tmp_path, env):
    r, admin, _ = _e2e_gps(tmp_path, **env)
    assert r.returncode == 1
    assert not any(c[0] == "DELETE" for c in admin)


def test_e2e_case_reasignar_gps_avisa_si_no_puede_devolver_el_gps(tmp_path):
    r, _, sin_gps = _e2e_gps(tmp_path, FAKE_POST_CODE="500")
    assert r.returncode == 1
    assert sin_gps
    assert "stack.sh seed" in r.stderr


@_requiere_perl
def test_e2e_case_reasignar_gps_techo_agotado_devuelve_el_gps(tmp_path):
    r, _, sin_gps = _e2e_gps(
        tmp_path, pre="perl -e alarm(shift);exec(@ARGV) 4", FAKE_DELETE_DUERME="6"
    )
    assert r.returncode == -signal.SIGALRM, (r.returncode, r.stderr)
    assert "se vuelve a asignar" in r.stderr
    assert not sin_gps
