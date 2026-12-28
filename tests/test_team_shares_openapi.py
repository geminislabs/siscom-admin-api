"""Contrato OpenAPI de `TeamShareOut` — NEXUS-S3-BLK-01 (T8, DEC-5EEBDF).

Las apps (07c2 iOS / 08c2 Android) trabajan contra un stub generado del
OpenAPI. Estos tests fijan lo que el diff de OpenAPI de la historia añade:

- `TeamShareOut` publica `unit_ref`, `device_ref`, `unit_name` y `plate`,
  todos nullable y fuera de `required` (un cliente viejo los ignora);
- `unit_ref` y `device_ref` son UUID;
- no publica `device_id` (IMEI), `organization_id` ni `account_id`, ni en las
  propiedades ni en el ejemplo;
- GET lista, POST y PATCH de shares responden con `TeamShareOut`.
"""

import pytest

from app.main import app

NUEVOS = ("unit_ref", "device_ref", "unit_name", "plate")
PROHIBIDOS = ("device_id", "organization_id", "account_id")
UUIDS = ("unit_ref", "device_ref")
TEXTOS = ("unit_name", "plate")

REF = "#/components/schemas/TeamShareOut"
RUTAS = (
    ("/api/v1/teams/{team_id}/shares", "get", True),
    ("/api/v1/teams/{team_id}/members/{member_id}/shares", "post", False),
    ("/api/v1/teams/{team_id}/shares/{share_id}", "patch", False),
)


def _schema():
    return app.openapi()


def _team_share_out():
    return _schema()["components"]["schemas"]["TeamShareOut"]


def _variantes(propiedad: dict) -> list[dict]:
    return propiedad.get("anyOf", [propiedad])


@pytest.mark.parametrize("campo", NUEVOS)
def test_campos_nuevos_publicados_y_nullable(campo):
    item = _team_share_out()

    assert campo in item["properties"]
    assert campo not in item.get("required", [])
    propiedad = item["properties"][campo]
    tipos = {v.get("type") for v in _variantes(propiedad)}
    assert "null" in tipos
    assert propiedad.get("default", None) is None


@pytest.mark.parametrize("campo", UUIDS)
def test_refs_son_uuid(campo):
    propiedad = _team_share_out()["properties"][campo]
    no_nulas = [v for v in _variantes(propiedad) if v.get("type") != "null"]

    assert len(no_nulas) == 1
    assert no_nulas[0]["type"] == "string"
    assert no_nulas[0]["format"] == "uuid"


@pytest.mark.parametrize("campo", TEXTOS)
def test_nombre_y_placa_son_texto(campo):
    propiedad = _team_share_out()["properties"][campo]
    tipos = {v.get("type") for v in _variantes(propiedad)}

    assert tipos == {"string", "null"}


def test_no_publica_imei_ni_ids_de_organizacion_ni_cuenta():
    item = _team_share_out()

    for campo in PROHIBIDOS:
        assert campo not in item["properties"]
        assert campo not in item.get("required", [])
        assert campo not in item.get("example", {})
    for campo in item["properties"]:
        assert "organization" not in campo
        assert "account" not in campo
        assert "imei" not in campo.lower()


@pytest.mark.parametrize(("path", "metodo", "lista"), RUTAS)
def test_endpoints_de_shares_responden_team_share_out(path, metodo, lista):
    esquema = _schema()
    operacion = esquema["paths"][path][metodo]
    respuestas = operacion["responses"]
    codigo = "201" if "201" in respuestas else "200"
    ref = respuestas[codigo]["content"]["application/json"]["schema"]["$ref"]
    envoltorio = esquema["components"]["schemas"][ref.rsplit("/", 1)[-1]]

    data = envoltorio["properties"]["data"]
    if lista:
        assert data["type"] == "array"
        assert data["items"]["$ref"] == REF
    else:
        assert data["$ref"] == REF
