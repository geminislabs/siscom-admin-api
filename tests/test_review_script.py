"""`scripts/review.sh` (NEXUS-S3-05c-b T2): contratos sin Docker ni red.

Sintaxis (bash -n y shellcheck si está), ayuda con salida 0, que no nombra
producción ni la VPN y que no mueve ramas ni publica (sin git checkout,
switch, stash ni push).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REVIEW_SH = Path(__file__).resolve().parent.parent / "scripts" / "review.sh"


def _run(*args: str, env: dict[str, str] | None = None):
    return subprocess.run(
        ["bash", str(REVIEW_SH), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def _lineas_de_codigo() -> list[str]:
    """Líneas del guion sin comentarios de línea completa."""
    return [
        linea
        for linea in REVIEW_SH.read_text(encoding="utf-8").splitlines()
        if not linea.lstrip().startswith("#")
    ]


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


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_sale_con_0_y_lista_subcomandos(flag):
    r = _run(flag)
    assert r.returncode == 0, r.stderr
    for sub in ("up", "down", "status"):
        assert sub in r.stdout, sub


def test_subcomando_desconocido_sale_con_2():
    r = _run("deploy")
    assert r.returncode == 2
    assert "Uso:" in r.stderr


def test_no_nombra_produccion_ni_la_vpn():
    texto = REVIEW_SH.read_text(encoding="utf-8")
    assert "10.8.0.1" not in texto
    for host in ("admin.geminislabs.com", "api.geminislabs.com"):
        assert host not in texto.lower(), host
    assert not re.search(r"geminislabs\.com", texto, re.IGNORECASE)


@pytest.mark.parametrize("sub", ["checkout", "switch", "stash", "push"])
def test_no_usa_git_que_mueva_ramas_o_publique(sub):
    patron = re.compile(rf"\bgit\b.*\b{sub}\b")
    culpables = [linea for linea in _lineas_de_codigo() if patron.search(linea)]
    assert not culpables, culpables


def test_tampoco_en_comentarios_hay_un_comando_git_prohibido():
    texto = REVIEW_SH.read_text(encoding="utf-8")
    assert not re.search(r"\bgit\s+(checkout|switch|stash|push)\b", texto)


def test_rechaza_url_no_local_por_entorno_antes_de_tocar_git_o_docker():
    env = {**os.environ, "TEAMS_ADMIN_API_URL": "https://admin.example.invalid"}
    r = _run("status", env=env)
    assert r.returncode == 1
    assert "host no permitido" in r.stderr
    assert "📌" not in r.stdout
