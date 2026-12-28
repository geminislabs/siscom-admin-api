"""Vigía WebSocket del guion `stack.sh e2e-pause` (NEXUS-S3-05c).

Abre el stream de siscom-api como lo haría el viewer B y espera a que el
servidor lo corte. Imprime una línea JSON por evento en stdout:

    {"event": "open", "subprotocol": "...", "t_epoch": 1765...}
    {"event": "message", "data": "...", "t_epoch": ...}
    {"event": "close", "code": 1008, "reason": "...", "t_epoch": ...}

y además `rejected` (el handshake no se aceptó: siscom-api cierra antes de
`accept()`, que en HTTP es un 403), `error` (no se pudo conectar) o `timeout`
(se agotó `--deadline` sin cierre).

Códigos de salida (modo por defecto, se espera el corte):
    0  llegó el cierre 1008 antes de `--deadline`;
    1  llegó otro cierre, el handshake se rechazó o no se pudo conectar;
    2  argumentos o entorno inválidos;
    3  se agotó `--deadline` sin recibir cierre.

Con `--close-after S` (caso de extensión: el WS NO debe cortarse) el vigía
mantiene el WS abierto S segundos desde `open` y luego lo cierra él mismo de
forma limpia (código 1000), con el evento

    {"event": "client_close", "code": 1000, "echo": 1000, "t_epoch": ...}

donde `echo` es el código con que el servidor respondió al cierre. En ese modo
sale con 0 si cerró él sin que el servidor cortara antes, y con 1 si el
servidor cerró primero (cualquier código, también 1008).

El data token se lee de la variable de entorno `E2E_DATA_TOKEN` (nunca de argv:
argv se ve en `ps` y en la evidencia) y viaja en el subprotocolo, como lo
extrae `extract_websocket_token` de siscom-api `app/api/deps.py`:

    Sec-WebSocket-Protocol: siscom.data-token.v1, <token>

Uso desde el guion, con la imagen de admin-api (trae websockets 17.4), en
segundo plano y recogiendo el PID con `wait`:

    E2E_DATA_TOKEN="$token" docker exec -i -e E2E_DATA_TOKEN teams-local-admin-api \\
      python - 'ws://siscom-api:8000/api/v1/stream?device_ids=<ref>' --deadline 30 \\
      < local-stack/e2e/ws_watch.py > ws.jsonl &
    pid=$!; ...; wait "$pid"

`-e E2E_DATA_TOKEN` sin valor copia la variable del entorno de `docker exec`,
así que el token tampoco aparece en el argv de docker.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from urllib.parse import urlsplit

TOKEN_ENV = "E2E_DATA_TOKEN"
# `settings.DATA_TOKEN_WS_SUBPROTOCOL` de siscom-api.
SUBPROTOCOLO = "siscom.data-token.v1"
# Solo el stack local: nombre del servicio en la red de compose, el del
# contenedor o el loopback del host. Nunca producción ni la VPN.
HOSTS_PERMITIDOS = frozenset(
    {"siscom-api", "teams-local-siscom-api", "127.0.0.1", "localhost"}
)
CIERRE_ESPERADO = 1008
CIERRE_LIMPIO = 1000
MAX_DATOS = 500

SALIDA_1008 = 0
SALIDA_LIMPIA = 0  # con --close-after: cerró el cliente, el servidor no cortó
SALIDA_OTRO = 1
SALIDA_USO = 2
SALIDA_SIN_CIERRE = 3


def emitir(evento: str, **campos) -> None:
    linea = {"event": evento, **campos, "t_epoch": round(time.time(), 3)}
    print(json.dumps(linea, ensure_ascii=False), flush=True)


def parsear(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ws_watch.py",
        description="Abre el stream WS de siscom-api con el data token de "
        f"${TOKEN_ENV} y espera el cierre 1008.",
    )
    parser.add_argument(
        "url", help="ws://siscom-api:8000/api/v1/stream?device_ids=<ref>"
    )
    parser.add_argument(
        "--deadline",
        type=float,
        required=True,
        help="segundos, desde el arranque, para recibir el cierre (salida 3 si no)",
    )
    parser.add_argument(
        "--subprotocol",
        default=SUBPROTOCOLO,
        help=f"marcador del subprotocolo (por defecto {SUBPROTOCOLO})",
    )
    parser.add_argument(
        "--close-after",
        type=float,
        default=None,
        help="segundos, desde open, tras los que el vigía cierra el WS con 1000 "
        "(caso de extensión: el servidor no debe cortar antes)",
    )
    args = parser.parse_args(argv)
    if not args.deadline > 0:
        parser.error("--deadline debe ser mayor que 0")
    if args.close_after is not None and not 0 < args.close_after < args.deadline:
        parser.error("--close-after debe ser mayor que 0 y menor que --deadline")
    partes = urlsplit(args.url)
    if partes.scheme != "ws":
        parser.error("la URL debe ser ws:// (stack local)")
    if partes.hostname not in HOSTS_PERMITIDOS:
        parser.error(
            f"host no permitido: {partes.hostname!r} "
            f"(solo {', '.join(sorted(HOSTS_PERMITIDOS))})"
        )
    return args


def _datos(mensaje: str | bytes) -> str:
    if isinstance(mensaje, bytes):
        mensaje = mensaje.decode("utf-8", errors="replace")
    return mensaje[:MAX_DATOS]


async def vigilar(
    url: str,
    token: str,
    subprotocolo: str,
    deadline: float,
    close_after: float | None = None,
) -> int:
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

    try:
        async with asyncio.timeout(deadline):
            try:
                ws = await connect(
                    url,
                    subprotocols=[subprotocolo, token],
                    open_timeout=None,  # lo acota asyncio.timeout
                    max_size=2**20,
                )
            except InvalidStatus as exc:
                emitir("rejected", status=exc.response.status_code)
                return SALIDA_OTRO
            except (OSError, InvalidHandshake) as exc:
                emitir("error", error=type(exc).__name__, detail=str(exc)[:200])
                return SALIDA_OTRO

            emitir("open", subprotocol=ws.subprotocol)
            try:
                if close_after is None:
                    while True:
                        emitir("message", data=_datos(await ws.recv()))
                try:
                    # Solo el plazo interno: si vence el --deadline exterior,
                    # llega como cancelación y lo convierte el timeout de fuera.
                    async with asyncio.timeout(close_after):
                        while True:
                            emitir("message", data=_datos(await ws.recv()))
                except TimeoutError:
                    pass
                await ws.close(code=CIERRE_LIMPIO, reason="e2e-pause: fin del caso")
                emitir("client_close", code=CIERRE_LIMPIO, echo=ws.close_code)
                return SALIDA_LIMPIA
            except ConnectionClosed as exc:
                cierre = exc.rcvd
                code = cierre.code if cierre is not None else None
                reason = cierre.reason if cierre is not None else ""
                emitir("close", code=code, reason=reason)
                if close_after is not None:
                    return SALIDA_OTRO
                return SALIDA_1008 if code == CIERRE_ESPERADO else SALIDA_OTRO
    except TimeoutError:
        emitir("timeout", deadline_s=deadline)
        return SALIDA_SIN_CIERRE


def main(argv: list[str] | None = None) -> int:
    args = parsear(sys.argv[1:] if argv is None else argv)
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        print(f"ws_watch.py: falta el data token en ${TOKEN_ENV}", file=sys.stderr)
        return SALIDA_USO
    return asyncio.run(
        vigilar(args.url, token, args.subprotocol, args.deadline, args.close_after)
    )


if __name__ == "__main__":
    sys.exit(main())
