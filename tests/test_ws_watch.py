"""Vigía WS del guion e2e-pause (NEXUS-S3-05c, `local-stack/e2e/ws_watch.py`).

Se ejecuta el script como en el guion (`python - URL … < ws_watch.py`, token por
entorno) contra un servidor `websockets` en 127.0.0.1 que imita el handshake de
siscom-api: exige `siscom.data-token.v1, <token>` en el subprotocolo, hace eco
solo del marcador y cierra como se le pida.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

SCRIPT = Path(__file__).resolve().parent.parent / "local-stack" / "e2e" / "ws_watch.py"
MARCADOR = "siscom.data-token.v1"
TOKEN = "v4.public.e2e-token-de-prueba_SECRETO"


async def _correr(url: str, *args: str, token: str | None = TOKEN):
    env = {k: v for k, v in os.environ.items() if k != "E2E_DATA_TOKEN"}
    if token is not None:
        env["E2E_DATA_TOKEN"] = token
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-",
        url,
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await asyncio.wait_for(proc.communicate(SCRIPT.read_bytes()), timeout=20)
    eventos = [json.loads(linea) for linea in out.decode().splitlines() if linea]
    return proc.returncode, eventos, out.decode() + err.decode()


def _escenario(cierre: int | None, *, rechaza: bool = False, args=("--deadline", "5")):
    """Levanta el servidor falso, ejecuta el vigía y devuelve su resultado."""
    vistos: dict = {}

    def elegir(conexion, ofrecidos):
        vistos["ofrecidos"] = list(ofrecidos)
        return MARCADOR if MARCADOR in ofrecidos else None

    def antes(conexion, peticion):
        if rechaza:
            return Response(403, "Forbidden", Headers())
        return None

    async def manejar(ws):
        await ws.send(json.dumps({"event": "keepalive"}))
        if cierre is None:
            # Nunca cierra: espera a que el vigía se vaya al agotar su deadline.
            await ws.wait_closed()
        else:
            await asyncio.sleep(0.05)
            await ws.close(code=cierre, reason="Data token revoked")

    async def principal():
        async with serve(
            manejar,
            "127.0.0.1",
            0,
            select_subprotocol=elegir,
            process_request=antes,
        ) as servidor:
            puerto = servidor.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{puerto}/api/v1/stream?device_ids=ref-1"
            return await _correr(url, *args)

    rc, eventos, salida = asyncio.run(principal())
    return rc, eventos, salida, vistos


def test_cierre_1008_sale_con_0_y_token_va_en_el_subprotocolo():
    rc, eventos, salida, vistos = _escenario(1008)

    assert rc == 0, salida
    assert vistos["ofrecidos"] == [MARCADOR, TOKEN]
    assert [e["event"] for e in eventos] == ["open", "message", "close"]
    assert eventos[0]["subprotocol"] == MARCADOR
    assert json.loads(eventos[1]["data"]) == {"event": "keepalive"}
    assert eventos[2]["code"] == 1008
    assert eventos[2]["reason"] == "Data token revoked"
    assert all(isinstance(e["t_epoch"], float | int) for e in eventos)
    assert eventos[0]["t_epoch"] <= eventos[2]["t_epoch"]
    assert TOKEN not in salida


def test_otro_cierre_sale_con_1():
    rc, eventos, salida, _ = _escenario(1000)

    assert rc == 1, salida
    assert eventos[-1]["event"] == "close"
    assert eventos[-1]["code"] == 1000


def test_handshake_rechazado_sale_con_1():
    rc, eventos, salida, _ = _escenario(1008, rechaza=True)

    assert rc == 1, salida
    assert eventos == [
        {"event": "rejected", "status": 403, "t_epoch": eventos[0]["t_epoch"]}
    ]


def test_sin_cierre_antes_del_deadline_sale_con_3():
    rc, eventos, salida, _ = _escenario(None, args=("--deadline", "1"))

    assert rc == 3, salida
    assert [e["event"] for e in eventos] == ["open", "message", "timeout"]
    assert eventos[-1]["deadline_s"] == 1.0


def test_sin_servidor_sale_con_1():
    rc, eventos, salida = asyncio.run(
        _correr("ws://127.0.0.1:9/api/v1/stream?device_ids=x", "--deadline", "3")
    )

    assert rc == 1, salida
    assert eventos[0]["event"] == "error"


def test_sin_token_en_el_entorno_sale_con_2():
    rc, eventos, salida = asyncio.run(
        _correr("ws://127.0.0.1:9/x", "--deadline", "3", token=None)
    )

    assert rc == 2
    assert eventos == []
    assert "E2E_DATA_TOKEN" in salida


@pytest.mark.parametrize(
    "url",
    [
        "wss://siscom-api:8000/api/v1/stream",
        "ws://10.8.0.1:8000/api/v1/stream",
        "ws://api.geminislabs.com/api/v1/stream",
    ],
)
def test_solo_acepta_ws_contra_el_stack_local(url):
    rc, eventos, salida = asyncio.run(_correr(url, "--deadline", "3"))

    assert rc == 2
    assert eventos == []
    assert "ws://" in salida or "host no permitido" in salida


def test_deadline_es_obligatorio_y_positivo():
    url = "ws://siscom-api:8000/api/v1/stream?device_ids=x"
    assert asyncio.run(_correr(url))[0] == 2
    assert asyncio.run(_correr(url, "--deadline", "0"))[0] == 2


# ── --close-after: caso de extensión, el WS no debe cortarse (NEXUS-S3-05c-a T7) ─


def test_close_after_sin_corte_cierra_limpio_con_1000_y_sale_con_0():
    rc, eventos, salida, _ = _escenario(
        None, args=("--deadline", "5", "--close-after", "0.5")
    )

    assert rc == 0, salida
    assert [e["event"] for e in eventos] == ["open", "message", "client_close"]
    assert eventos[-1]["code"] == 1000
    # El servidor respondió el cierre con el mismo código: cierre limpio.
    assert eventos[-1]["echo"] == 1000
    assert eventos[-1]["t_epoch"] - eventos[0]["t_epoch"] >= 0.5


def test_close_after_con_corte_del_servidor_sale_con_1():
    rc, eventos, salida, _ = _escenario(
        1008, args=("--deadline", "5", "--close-after", "3")
    )

    assert rc == 1, salida
    assert eventos[-1]["event"] == "close"
    assert eventos[-1]["code"] == 1008
    assert not any(e["event"] == "client_close" for e in eventos)


@pytest.mark.parametrize("close_after", ["0", "-1", "5", "9"])
def test_close_after_debe_ser_positivo_y_menor_que_el_deadline(close_after):
    url = "ws://siscom-api:8000/api/v1/stream?device_ids=x"
    rc, eventos, salida = asyncio.run(
        _correr(url, "--deadline", "5", "--close-after", close_after)
    )

    assert rc == 2
    assert eventos == []
    assert "--close-after" in salida
