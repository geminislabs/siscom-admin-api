"""Tests de /api/v1/commands: autenticación, metadata y sincronización."""

from uuid import uuid4

import pytest
from fastapi import status

from app.api import deps as deps_mod
from app.api.v1.endpoints import commands as commands_endpoint
from app.api.v1.endpoints import user_commands as user_commands_endpoint
from app.models.command import Command
from app.models.device import Device
from app.services import kore as kore_mod
from app.services.kore import url_de_sincronizacion_valida
from app.utils.paseto_token import generate_service_token

URL_VALIDA = "https://supersim.api.korewireless.com/v1/SmsCommands/HC123"


class _RespuestaFalsa:
    status_code = 200
    text = '{"status": "delivered"}'

    def json(self):
        return {"status": "delivered"}


class _ClienteHttpFalso:
    """Sustituye a httpx.AsyncClient y anota cada petición."""

    llamadas: list = []
    opciones: list = []

    def __init__(self, *args, **kwargs):
        _ClienteHttpFalso.opciones.append(kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        _ClienteHttpFalso.llamadas.append(url)
        return _RespuestaFalsa()


@pytest.fixture
def http_falso(monkeypatch):
    _ClienteHttpFalso.llamadas = []
    _ClienteHttpFalso.opciones = []
    monkeypatch.setattr(
        commands_endpoint.httpx, "AsyncClient", _ClienteHttpFalso, raising=True
    )
    monkeypatch.setattr(commands_endpoint.kore_service, "_cached_token", "tok")
    monkeypatch.setattr(commands_endpoint.kore_service, "is_configured", lambda: False)
    return _ClienteHttpFalso


@pytest.fixture
def token_gac():
    token, _ = generate_service_token("gac", "GAC_ADMIN")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def token_cognito(monkeypatch, test_user_data):
    monkeypatch.setattr(
        deps_mod,
        "verify_cognito_token",
        lambda t: {"sub": test_user_data.cognito_sub, "email": test_user_data.email},
    )
    return {"Authorization": "Bearer token-de-usuario"}


def _comando(db_session, device_id, url=URL_VALIDA, metadata=None):
    cmd = Command(
        command="AT+GTQSS",
        media="KORE_SMS_API",
        request_user_email="gac@internal",
        device_id=device_id,
        status="sent",
        command_metadata=metadata or {"kore_response": {"sid": "HC123", "url": url}},
    )
    db_session.add(cmd)
    db_session.commit()
    db_session.refresh(cmd)
    return cmd


# ---------------------------------------------------------------------------
# Autenticación: solo el token de servicio de GAC
# ---------------------------------------------------------------------------


def test_un_usuario_de_la_app_no_puede_crear_comandos(
    client, db_session, test_device_data, token_cognito, http_falso
):
    antes = db_session.query(Command).count()

    response = client.post(
        "/api/v1/commands",
        json={
            "device_id": test_device_data.device_id,
            "command": "AT+GTOUT",
            "media": "KORE_SMS_API",
        },
        headers=token_cognito,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert db_session.query(Command).count() == antes


def test_un_usuario_de_la_app_no_puede_leer_ni_sincronizar_comandos(
    client, db_session, test_device_data, token_cognito, http_falso
):
    cmd = _comando(db_session, test_device_data.device_id)

    rutas = [
        ("get", f"/api/v1/commands/device/{test_device_data.device_id}"),
        ("get", f"/api/v1/commands/{cmd.command_id}"),
        ("post", f"/api/v1/commands/{cmd.command_id}/sync"),
    ]
    for metodo, ruta in rutas:
        response = getattr(client, metodo)(ruta, headers=token_cognito)
        assert response.status_code == status.HTTP_403_FORBIDDEN, ruta

    assert http_falso.llamadas == []


def test_un_token_de_servicio_con_otro_rol_no_entra(
    client, test_device_data, http_falso
):
    token, _ = generate_service_token("gac", "NEXUS_LECTOR")
    response = client.get(
        f"/api/v1/commands/device/{test_device_data.device_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_gac_sigue_usando_las_cuatro_rutas(
    client, db_session, test_device_data, token_gac, http_falso
):
    creado = client.post(
        "/api/v1/commands",
        json={
            "device_id": test_device_data.device_id,
            "command": "AT+GTOUT",
            "media": "KORE_SMS_API",
        },
        headers=token_gac,
    )
    assert creado.status_code == status.HTTP_201_CREATED
    nuevo = (
        db_session.query(Command)
        .filter(Command.command_id == creado.json()["command_id"])
        .one()
    )
    assert nuevo.request_user_email == "gac@internal"
    assert nuevo.request_user_id is None

    listado = client.get(
        f"/api/v1/commands/device/{test_device_data.device_id}", headers=token_gac
    )
    assert listado.status_code == status.HTTP_200_OK
    assert listado.json()["total"] >= 1

    detalle = client.get(f"/api/v1/commands/{nuevo.command_id}", headers=token_gac)
    assert detalle.status_code == status.HTTP_200_OK

    cmd = _comando(db_session, test_device_data.device_id)
    sync = client.post(f"/api/v1/commands/{cmd.command_id}/sync", headers=token_gac)
    assert sync.status_code == status.HTTP_200_OK
    assert sync.json()["status"] == "delivered"
    assert http_falso.llamadas == [URL_VALIDA]
    assert all(o.get("follow_redirects") is False for o in http_falso.opciones)


# ---------------------------------------------------------------------------
# command_metadata: las claves que escribe el servidor no vienen del cliente
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "clave",
    [
        "kore_response",
        "kore_sim_id",
        "kore_error",
        "sync_response",
        "sync_error",
        "source_id",
    ],
)
def test_crear_rechaza_claves_del_servidor_en_metadata(
    client, db_session, test_device_data, token_gac, http_falso, clave
):
    antes = db_session.query(Command).count()

    response = client.post(
        "/api/v1/commands",
        json={
            "device_id": test_device_data.device_id,
            "command": "AT+GTOUT",
            "media": "KORE_SMS_API",
            "command_metadata": {clave: {"sid": "X", "url": URL_VALIDA}},
        },
        headers=token_gac,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert clave in response.json()["detail"]
    assert db_session.query(Command).count() == antes


def test_crear_acepta_metadata_propia_del_cliente(
    client, test_device_data, token_gac, http_falso
):
    response = client.post(
        "/api/v1/commands",
        json={
            "device_id": test_device_data.device_id,
            "command": "AT+GTOUT",
            "media": "KORE_SMS_API",
            "command_metadata": {"nota": "prueba"},
        },
        headers=token_gac,
    )
    assert response.status_code == status.HTTP_201_CREATED


# ---------------------------------------------------------------------------
# URL de sincronización
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        URL_VALIDA,
        "https://SUPERSIM.api.korewireless.com/v1/SmsCommands/HC1",
        "https://supersim.api.korewireless.com:443/v1/SmsCommands/HC1",
    ],
)
def test_url_de_sincronizacion_valida(url):
    assert url_de_sincronizacion_valida(url) is True


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        123,
        "http://supersim.api.korewireless.com/v1/SmsCommands/HC1",
        "https://otro.example.com/v1/SmsCommands/HC1",
        "https://supersim.api.korewireless.com.example.com/v1/x",
        "https://example.com/supersim.api.korewireless.com",
        "https://evilsupersim.api.korewireless.com/v1/x",
        "https://api.korewireless.com/v1/x",
        "https://user:pass@supersim.api.korewireless.com/v1/x",
        "https://supersim.api.korewireless.com@example.com/v1/x",
        "https://supersim.api.korewireless.com\\@example.com/v1/x",
        "https://supersim.api.korewireless.com:8443/v1/x",
        "https://supersim.api.korewireless.com:abc/v1/x",
        "https://127.0.0.1/v1/x",
        "https://10.0.0.1/v1/x",
        "https://localhost/v1/x",
        "https://[::1]/v1/x",
        " https://supersim.api.korewireless.com/v1/x",
        "https://supersim.api.korewireless.com/v1/x\n",
        "ftp://supersim.api.korewireless.com/v1/x",
        "//supersim.api.korewireless.com/v1/x",
    ],
)
def test_url_de_sincronizacion_no_valida(url):
    assert url_de_sincronizacion_valida(url) is False


def test_los_hosts_configurados_tambien_valen(monkeypatch):
    monkeypatch.setattr(
        kore_mod.settings, "KORE_API_SMS", "https://sms.proveedor.test/v1/Sms"
    )
    assert url_de_sincronizacion_valida("https://sms.proveedor.test/v1/Sms/HC1")
    assert not url_de_sincronizacion_valida("https://otro.proveedor.test/v1/Sms/HC1")


@pytest.mark.parametrize(
    "url",
    [
        "https://otro.example.com/v1/SmsCommands/HC1",
        "http://supersim.api.korewireless.com/v1/SmsCommands/HC1",
        "https://10.0.0.1/v1/x",
    ],
)
def test_sync_exige_url_del_proveedor(
    client, db_session, test_device_data, token_gac, http_falso, url
):
    cmd = _comando(db_session, test_device_data.device_id, url=url)
    metadata_antes = dict(cmd.command_metadata)

    response = client.post(f"/api/v1/commands/{cmd.command_id}/sync", headers=token_gac)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert http_falso.llamadas == []
    db_session.refresh(cmd)
    assert cmd.command_metadata == metadata_antes


def test_sync_de_user_commands_exige_url_del_proveedor(
    authenticated_client, db_session, test_organization_data, monkeypatch
):
    llamadas = []

    class _Cliente(_ClienteHttpFalso):
        async def get(self, url, headers=None):
            llamadas.append(url)
            return _RespuestaFalsa()

    monkeypatch.setattr(user_commands_endpoint.httpx, "AsyncClient", _Cliente)
    monkeypatch.setattr(user_commands_endpoint.kore_service, "_cached_token", "tok")

    device = Device(
        device_id="353451234567899",
        brand="Suntech",
        model="ST4315",
        status="asignado",
        organization_id=test_organization_data.id,
    )
    db_session.add(device)
    db_session.flush()
    cmd = _comando(
        db_session,
        device.device_id,
        metadata={
            "source_id": "user_commands",
            "kore_response": {
                "sid": "HC9",
                "url": "https://otro.example.com/v1/SmsCommands/HC9",
            },
        },
    )

    encontrado = user_commands_endpoint._find_user_command_for_org(
        db_session, cmd.command_id, test_organization_data.id
    )
    assert encontrado is not None

    response = authenticated_client.post(f"/api/v1/user-commands/{cmd.command_id}/sync")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert llamadas == []


def test_sync_exige_url_del_proveedor_en_comandos_nuevos(
    client, db_session, test_device_data, token_gac, http_falso
):
    """La misma regla vale para cualquier comando guardado."""
    cmd = _comando(
        db_session,
        test_device_data.device_id,
        metadata={"kore_response": {"sid": str(uuid4()), "url": "https://x.test/a"}},
    )
    response = client.post(f"/api/v1/commands/{cmd.command_id}/sync", headers=token_gac)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert http_falso.llamadas == []
