"""`scripts/review.sh` (NEXUS-S3-05c-b T1): contratos sin Docker ni red.

Cada prueba copia el guion a un repo git temporal con un `local-stack/stack.sh`
falso que anota sus argumentos y `SISCOM_API_DIR`, y pone en el PATH un
`docker` falso que solo responde a `docker context inspect`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REVIEW_SH = Path(__file__).resolve().parent.parent / "scripts" / "review.sh"

STACK_FALSO = """#!/usr/bin/env bash
echo "STACK:$1 SISCOM_API_DIR=${SISCOM_API_DIR:-}" >>"$(dirname "$0")/llamadas.log"
"""

DOCKER_FALSO = """#!/usr/bin/env bash
if [ "$1 $2" = "context inspect" ]; then
  echo "${FAKE_DOCKER_ENDPOINT:-unix:///var/run/docker.sock}"
  exit 0
fi
echo "docker inesperado: $*" >&2
exit 99
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        env={**_env_git(), "HOME": str(cwd)},
    ).stdout.strip()


def _env_git() -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def _commit(repo: Path, archivo: str, contenido: str) -> None:
    (repo / archivo).write_text(contenido)
    _git(repo, "add", archivo)
    _git(repo, "commit", "-q", "-m", archivo)


@pytest.fixture
def entorno(tmp_path: Path) -> dict:
    admin = tmp_path / "admin"
    (admin / "scripts").mkdir(parents=True)
    (admin / "local-stack").mkdir()
    _git(admin, "init", "-q", "-b", "story")
    shutil.copy(REVIEW_SH, admin / "scripts" / "review.sh")
    stack = admin / "local-stack" / "stack.sh"
    stack.write_text(STACK_FALSO)
    stack.chmod(0o755)
    _commit(admin, "a.txt", "a")
    _git(admin, "branch", "sprint-4")
    _commit(admin, "b.txt", "b")

    siscom = tmp_path / "siscom"
    siscom.mkdir()
    _git(siscom, "init", "-q", "-b", "master")
    _commit(siscom, "app.py", "sprint")
    _git(siscom, "branch", "sprint-4")
    _commit(siscom, "app.py", "master")
    (siscom / "sin-commit.txt").write_text("local")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(DOCKER_FALSO)
    docker.chmod(0o755)

    scratch = tmp_path / "scratch"
    env = {
        **_env_git(),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SISCOM_API_REPO": str(siscom),
        "REVIEW_SCRATCH": str(scratch),
    }
    return {
        "admin": admin,
        "siscom": siscom,
        "scratch": scratch,
        "log": admin / "local-stack" / "llamadas.log",
        "env": env,
    }


def _run(entorno: dict, *args: str, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(entorno["admin"] / "scripts" / "review.sh"), *args],
        capture_output=True,
        text=True,
        timeout=60,
        env={**entorno["env"], **extra},
    )


def test_review_sh_tiene_sintaxis_bash_valida():
    r = subprocess.run(
        ["bash", "-n", str(REVIEW_SH)], capture_output=True, text=True, timeout=30
    )
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="sin shellcheck")
def test_review_sh_pasa_shellcheck():
    r = subprocess.run(
        ["shellcheck", str(REVIEW_SH)], capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_review_sh_es_ejecutable():
    assert os.access(REVIEW_SH, os.X_OK)


def test_help_sale_con_0_y_subcomando_desconocido_con_2(entorno):
    r = _run(entorno, "--help")
    assert r.returncode == 0
    assert "up|down|status" in r.stdout
    assert _run(entorno, "deploy").returncode == 2
    assert _run(entorno).returncode == 2


def test_up_extrae_sprint_4_sin_tocar_el_repo_de_siscom(entorno):
    siscom = entorno["siscom"]
    head_antes = _git(siscom, "rev-parse", "HEAD")
    rama_antes = _git(siscom, "rev-parse", "--abbrev-ref", "HEAD")
    estado_antes = _git(siscom, "status", "--porcelain")
    sha = _git(siscom, "rev-parse", "sprint-4")

    r = _run(entorno, "up")
    assert r.returncode == 0, r.stdout + r.stderr

    destino = (entorno["scratch"] / "siscom-review" / f"siscom-api-{sha}").resolve()
    assert (destino / "app.py").read_text() == "sprint"
    assert not (destino / ".git").exists()
    assert not (destino / "sin-commit.txt").exists()
    # Los SHA de los dos repos.
    assert _git(entorno["admin"], "rev-parse", "HEAD") in r.stdout
    assert sha in r.stdout
    # stack.sh up y luego health, con SISCOM_API_DIR absoluto a la extracción.
    llamadas = entorno["log"].read_text().splitlines()
    assert llamadas == [
        f"STACK:up SISCOM_API_DIR={destino}",
        f"STACK:health SISCOM_API_DIR={destino}",
    ]
    # El repo principal de siscom-api sigue igual: misma rama, HEAD y estado.
    assert _git(siscom, "rev-parse", "HEAD") == head_antes
    assert _git(siscom, "rev-parse", "--abbrev-ref", "HEAD") == rama_antes
    assert _git(siscom, "status", "--porcelain") == estado_antes
    assert _git(siscom, "worktree", "list").count("\n") == 0


def test_up_reutiliza_la_extraccion_del_mismo_sha(entorno):
    assert _run(entorno, "up").returncode == 0
    r = _run(entorno, "up")
    assert r.returncode == 0, r.stderr
    restos = list((entorno["scratch"] / "siscom-review").glob(".extract.*"))
    assert restos == []


def test_up_rechaza_head_que_no_contiene_sprint_4(entorno):
    # Una rama lateral (hija de HEAD~1 que no es ancestro de HEAD), creada sin
    # checkout; REVIEW_REF la usa en lugar de sprint-4.
    admin = entorno["admin"]
    lateral = _git(admin, "commit-tree", "HEAD~1^{tree}", "-p", "HEAD~1", "-m", "x")
    _git(admin, "branch", "lateral", lateral)
    r = _run(entorno, "up", REVIEW_REF="lateral")
    assert r.returncode == 1
    assert "no contiene lateral" in r.stderr
    assert not entorno["log"].exists()


def test_up_rechaza_siscom_sin_sprint_4(entorno):
    _git(entorno["siscom"], "branch", "-D", "sprint-4")
    r = _run(entorno, "up")
    assert r.returncode == 1
    assert "no tiene la rama sprint-4" in r.stderr
    assert not entorno["log"].exists()


@pytest.mark.parametrize(
    "url",
    [
        "http://10.8.0.1:8090",
        "https://api.example.com",
        "http://127.0.0.1.example.com:8000",
        "http://localhost@10.8.0.1/",
        "redis://10.8.0.1:6379",
        "ftp://127.0.0.1/x",
    ],
)
def test_rechaza_urls_que_no_son_locales(entorno, url):
    r = _run(entorno, "up", TEAMS_ADMIN_API_URL=url)
    assert r.returncode == 1
    assert "TEAMS_ADMIN_API_URL" in r.stderr
    assert not entorno["log"].exists()


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8090", "http://localhost:8000/health", "http://LOCALHOST"]
)
def test_acepta_urls_locales(entorno, url):
    r = _run(entorno, "up", REVIEW_SISCOM_URL=url)
    assert r.returncode == 0, r.stderr


def test_rechaza_puerto_no_numerico(entorno):
    r = _run(entorno, "status", TEAMS_ADMIN_API_PORT="8090@10.8.0.1")
    assert r.returncode == 1
    assert "puerto" in r.stderr


@pytest.mark.parametrize(
    "variable,valor",
    [
        ("DOCKER_HOST", "tcp://10.8.0.1:2375"),
        ("DOCKER_HOST", "ssh://deploy@prod.example.com"),
        ("FAKE_DOCKER_ENDPOINT", "tcp://prod.example.com:2376"),
    ],
)
def test_rechaza_docker_remoto(entorno, variable, valor):
    r = _run(entorno, "up", **{variable: valor})
    assert r.returncode == 1
    assert "Docker" in r.stderr
    assert not entorno["log"].exists()


def test_status_imprime_los_sha_y_no_levanta_nada(entorno):
    r = _run(entorno, "status")
    assert r.returncode == 0, r.stderr
    assert _git(entorno["admin"], "rev-parse", "HEAD") in r.stdout
    assert _git(entorno["siscom"], "rev-parse", "sprint-4") in r.stdout
    assert "contiene sprint-4" in r.stdout
    assert entorno["log"].read_text().splitlines() == ["STACK:ps SISCOM_API_DIR="]


def test_down_llama_a_stack_down(entorno):
    r = _run(entorno, "down")
    assert r.returncode == 0, r.stderr
    assert entorno["log"].read_text().splitlines() == ["STACK:down SISCOM_API_DIR="]
