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
import re
import shutil
import subprocess
import sys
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
