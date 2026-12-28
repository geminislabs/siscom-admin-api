"""Contrato OpenAPI de `GET /teams/{id}/shareable-units` — NEXUS-S3-05e (T11).

Las apps trabajan contra un stub generado del OpenAPI. Estos tests fijan lo que
el diff de OpenAPI de la historia añade (un path y dos schemas) para que un
cambio posterior no rompa el contrato en silencio:

- el path es solo `GET` y exige `BearerAuth`;
- la respuesta 200 es `DataResponse[list[ShareableUnitOut]]`;
- `ShareableUnitOut` tiene exactamente `unit_id`, `name` y `plate` (opcional)
  y no expone `organization_id` ni ningún otro id de organización o cuenta.
"""

from app.main import app

PATH = "/api/v1/teams/{team_id}/shareable-units"


def _schema():
    return app.openapi()


def test_path_es_solo_get_y_autenticado():
    operaciones = _schema()["paths"][PATH]

    assert set(operaciones) == {"get"}
    get = operaciones["get"]
    assert get["security"] == [{"BearerAuth": []}]
    assert "teams" in get["tags"]
    parametros = {(p["in"], p["name"]) for p in get["parameters"]}
    assert ("path", "team_id") in parametros


def test_respuesta_200_es_lista_de_shareable_unit_out():
    esquema = _schema()
    respuesta = esquema["paths"][PATH]["get"]["responses"]["200"]
    ref = respuesta["content"]["application/json"]["schema"]["$ref"]
    envoltorio = esquema["components"]["schemas"][ref.rsplit("/", 1)[-1]]

    assert envoltorio["required"] == ["data"]
    data = envoltorio["properties"]["data"]
    assert data["type"] == "array"
    assert data["items"]["$ref"] == "#/components/schemas/ShareableUnitOut"


def test_shareable_unit_out_tiene_exactamente_unit_id_name_plate():
    item = _schema()["components"]["schemas"]["ShareableUnitOut"]

    assert set(item["properties"]) == {"unit_id", "name", "plate"}
    assert set(item["required"]) == {"unit_id", "name"}
    assert item["properties"]["unit_id"]["format"] == "uuid"
    tipos_plate = {t.get("type") for t in item["properties"]["plate"]["anyOf"]}
    assert tipos_plate == {"string", "null"}


def test_shareable_unit_out_no_expone_ids_de_organizacion_ni_cuenta():
    item = _schema()["components"]["schemas"]["ShareableUnitOut"]

    for campo in item["properties"]:
        assert "organization" not in campo
        assert "account" not in campo
    assert "organization_id" not in item.get("example", {})
