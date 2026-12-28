"""Contrato de TeamShareOut (NEXUS-S3-BLK-01, DEC-5EEBDF): los cuatro campos
nuevos son opcionales, null por defecto, y el esquema no expone IMEI,
organization_id ni account_id."""

from datetime import datetime
from uuid import uuid4

from app.schemas.team import TeamShareOut

NUEVOS = ("unit_ref", "device_ref", "unit_name", "plate")
PROHIBIDOS = ("device_id", "organization_id", "account_id")


def _base() -> dict:
    ahora = datetime(2026, 12, 1, 12, 0, 0)
    return {
        "id": uuid4(),
        "team_id": uuid4(),
        "member_id": uuid4(),
        "user_id": uuid4(),
        "source_type": "vehicle",
        "unit_id": uuid4(),
        "status": "active",
        "is_effective": True,
        "created_at": ahora,
        "updated_at": ahora,
    }


def test_campos_nuevos_null_por_defecto():
    out = TeamShareOut(**_base())
    dump = out.model_dump(mode="json")
    for campo in NUEVOS:
        assert campo in dump
        assert dump[campo] is None


def test_campos_nuevos_se_serializan():
    unit_ref, device_ref = uuid4(), uuid4()
    out = TeamShareOut(
        **_base(),
        unit_ref=unit_ref,
        device_ref=device_ref,
        unit_name="Camión 01",
        plate="ABC-123-D",
    )
    dump = out.model_dump(mode="json")
    assert dump["unit_ref"] == str(unit_ref)
    assert dump["device_ref"] == str(device_ref)
    assert dump["unit_name"] == "Camión 01"
    assert dump["plate"] == "ABC-123-D"


def test_esquema_no_expone_imei_ni_ids_de_organizacion_o_cuenta():
    propiedades = TeamShareOut.model_json_schema()["properties"]
    for campo in PROHIBIDOS:
        assert campo not in propiedades
    ejemplo = TeamShareOut.model_config["json_schema_extra"]["example"]
    for campo in PROHIBIDOS:
        assert campo not in ejemplo
    # El ejemplo es válido contra el propio esquema.
    TeamShareOut.model_validate(ejemplo)
