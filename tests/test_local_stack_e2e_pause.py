"""`stack.sh e2e-pause` (NEXUS-S3-05c-a T9): contratos sin Docker.

Comprueba la sintaxis del guion, su ayuda, que no apunta a producción ni a la
VPN, y el vigía `local-stack/e2e/ws_watch.py` contra un servidor
`websockets.serve` local que cierra con 1008 (salida 0) o con 1000 (salida 1).
La ejecución contra el stack es NEXUS-S3-05c-b.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

STACK = Path(__file__).resolve().parent.parent / "local-stack"
STACK_SH = STACK / "stack.sh"
WS_WATCH = STACK / "e2e" / "ws_watch.py"
SUBPROTOCOLO = "siscom.data-token.v1"
TOKEN = "v4.public.token-de-prueba"


def _guion() -> list[Path]:
    return [STACK_SH, *sorted((STACK / "e2e").glob("*.py"))]


# ── stack.sh ─────────────────────────────────────────────────────────────────


def test_stack_sh_tiene_sintaxis_bash_valida():
    r = subprocess.run(
        ["bash", "-n", str(STACK_SH)], capture_output=True, text=True, timeout=30
    )
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="sin shellcheck")
def test_stack_sh_pasa_shellcheck():
    r = subprocess.run(
        ["shellcheck", str(STACK_SH)], capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_e2e_pause_help_sale_con_0_y_menciona_casos_y_codigos():
    r = subprocess.run(
        ["bash", str(STACK_SH), "e2e-pause", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    ayuda = r.stdout
    # Los cuatro casos: corte (sin argumento), extensión, Valkey caído y GPS.
    for caso in ("Corte por pausa", "extension", "valkey-caido", "reasignar-gps"):
        assert caso in ayuda, caso
    for codigo in ("401", "1008", "142"):
        assert codigo in ayuda, codigo
    # Criterio 3 de 05d: el cierre 1008 en ≤7 s.
    assert "≤7 s" in ayuda


def _casos(caso: str, falla: str = "") -> subprocess.CompletedProcess:
    """`e2e_pause_casos CASO` con los cuatro casos sustituidos por stubs que
    anotan su nombre; el de `falla` devuelve 1. Sin Docker ni red."""
    stubs = "".join(
        f"{fn}() {{ echo CORRE:{nombre}; {'return 1' if nombre == falla else ':'}; }}; "
        for fn, nombre in (
            ("e2e_case_pause", "corte"),
            ("e2e_case_extension", "extension"),
            ("e2e_case_valkey_down", "valkey-caido"),
            ("e2e_case_reasignar_gps", "reasignar-gps"),
        )
    )
    return subprocess.run(
        ["bash", "-c", f'source "{STACK_SH}"; {stubs} e2e_pause_casos {caso}'],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _corridos(r: subprocess.CompletedProcess) -> list[str]:
    return [
        ln.split(":", 1)[1] for ln in r.stdout.splitlines() if ln.startswith("CORRE:")
    ]


def test_e2e_pause_todos_corre_los_cuatro_casos_en_orden():
    r = _casos("todos")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _corridos(r) == ["corte", "extension", "valkey-caido", "reasignar-gps"]
    assert "pasos aún no implementados" not in r.stdout + r.stderr
    assert "e2e-pause todos: pasan los cuatro casos" in r.stdout


@pytest.mark.parametrize(
    ("falla", "esperados"),
    [
        ("corte", ["corte"]),
        ("extension", ["corte", "extension"]),
        ("valkey-caido", ["corte", "extension", "valkey-caido"]),
        ("reasignar-gps", ["corte", "extension", "valkey-caido", "reasignar-gps"]),
    ],
)
def test_e2e_pause_todos_se_detiene_en_el_primer_caso_que_falla(falla, esperados):
    r = _casos("todos", falla)
    assert r.returncode == 1
    assert _corridos(r) == esperados
    assert f"e2e-pause {falla}: FALLA" in r.stderr
    assert "pasan los cuatro casos" not in r.stdout


@pytest.mark.parametrize(
    "caso", ["corte", "extension", "valkey-caido", "reasignar-gps"]
)
def test_e2e_pause_caso_suelto_corre_solo_ese_caso(caso):
    r = _casos(caso)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _corridos(r) == [caso]


@pytest.mark.parametrize("ruta", _guion(), ids=lambda p: p.name)
def test_el_guion_no_apunta_a_la_vpn_ni_a_produccion(ruta):
    texto = ruta.read_text()
    assert "10.8.0.1" not in texto
    assert not re.search(r"geminislabs\.com", texto, re.IGNORECASE)


# ── ws_watch.py contra un servidor websockets local ──────────────────────────


@contextmanager
def _servidor_ws(codigo: int, razon: str) -> Iterator[tuple[int, list[str]]]:
    """Servidor en 127.0.0.1:<efímero> que acepta el subprotocolo del data
    token, envía un mensaje y cierra con `codigo`. Corre en su propio hilo para
    que el vigía sea un proceso aparte con su código de salida real."""
    servidor_mod = pytest.importorskip("websockets.asyncio.server")
    protocolos: list[str] = []

    async def manejador(ws):
        protocolos.append(ws.request.headers.get("Sec-WebSocket-Protocol", ""))
        await ws.send(json.dumps({"device_id": "x"}))
        await ws.close(code=codigo, reason=razon)

    async def arrancar():
        return await servidor_mod.serve(
            manejador, "127.0.0.1", 0, subprotocols=[SUBPROTOCOLO]
        )

    loop = asyncio.new_event_loop()
    hilo = threading.Thread(target=loop.run_forever, daemon=True)
    hilo.start()
    servidor = asyncio.run_coroutine_threadsafe(arrancar(), loop).result(10)
    try:
        yield servidor.sockets[0].getsockname()[1], protocolos
    finally:
        loop.call_soon_threadsafe(servidor.close)
        asyncio.run_coroutine_threadsafe(servidor.wait_closed(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        hilo.join(10)
        loop.close()


def _vigia(puerto: int, *args: str) -> tuple[subprocess.CompletedProcess, list]:
    r = subprocess.run(
        [
            sys.executable,
            str(WS_WATCH),
            f"ws://127.0.0.1:{puerto}/api/v1/stream?device_ids=ref",
            "--deadline",
            "10",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "E2E_DATA_TOKEN": TOKEN},
    )
    eventos = [json.loads(linea) for linea in r.stdout.splitlines() if linea]
    return r, eventos


def test_ws_watch_sale_con_0_si_el_servidor_cierra_con_1008():
    with _servidor_ws(1008, "scope revoked") as (puerto, protocolos):
        r, eventos = _vigia(puerto)
    assert r.returncode == 0, r.stdout + r.stderr
    assert [e["event"] for e in eventos] == ["open", "message", "close"]
    assert eventos[0]["subprotocol"] == SUBPROTOCOLO
    assert eventos[-1]["code"] == 1008
    assert eventos[-1]["reason"] == "scope revoked"
    # El token viaja en el subprotocolo, no en la URL ni en argv.
    assert protocolos == [f"{SUBPROTOCOLO}, {TOKEN}"]
    assert TOKEN not in " ".join(r.args)


def test_ws_watch_sale_con_1_si_el_servidor_cierra_con_1000():
    with _servidor_ws(1000, "bye") as (puerto, _):
        r, eventos = _vigia(puerto)
    assert r.returncode == 1, r.stdout + r.stderr
    assert eventos[-1]["event"] == "close"
    assert eventos[-1]["code"] == 1000


def test_ws_watch_rechaza_hosts_fuera_del_stack_local():
    r = subprocess.run(
        [sys.executable, str(WS_WATCH), "ws://example.org:8000/x", "--deadline", "5"],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "E2E_DATA_TOKEN": TOKEN},
    )
    assert r.returncode == 2
    assert "host no permitido" in r.stderr
