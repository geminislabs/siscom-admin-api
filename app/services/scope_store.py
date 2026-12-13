"""
Materialización del alcance del data token en Valkey.

MODELO
======
El token solo lleva un `scope_ref` opaco. El conjunto de identificadores que ese
alcance permite vive aquí:

    dt:scope:<scope_ref>:dev   → HASH device_ref → {"id": ..., "windows": [...]}
    dt:scope:<scope_ref>:unit  → HASH unit_ref    → {"id": ..., "windows": [...]}

admin-api escribe; siscom-api solo lee, con `HGET`, que en una sola operación
resuelve **autorización, traducción y vigencia**: el campo ausente (`nil`) es la
denegación, y el valor trae el identificador con el que consultar sus tablas
junto con las ventanas en que ese permiso existió. Así el plano de datos no
necesita llamar aquí en el camino caliente ni migrar sus tablas para dejar de
indexar por IMEI.

La ventana viaja con la referencia porque siscom-api no puede deducirla: hacerlo
exigiría conocer el modelo de unidades y asignaciones, que es justo lo que no
debe aprender. `"to": null` significa ventana abierta, y es lo único que autoriza
los datos en vivo.

Una clave o un campo ausentes son **denegar**: la ausencia ES la revocación, y
por eso revocar es un `DEL` y no hay una segunda lista de tokens revocados que
pueda divergir.

Que el `device_id` figure como valor no rompe el aislamiento: siscom-api ya tiene
todos los IMEIs, sus tablas están indexadas por ellos. El ref existe para que el
IMEI no llegue al navegador ni a los logs. Lo que el plano de datos sigue sin
poder saber es de quién es cada flota.

ÍNDICE INVERSO
==============
`DEL` necesita saber qué borrar. `dt:owner:<propósito>:<h>` guarda los
`scope_ref` vivos de un sujeto, para poder revocarlos todos cuando cambian sus
permisos.

El **propósito** separa credenciales que no deben morir juntas. Los enlaces de
compartir ubicación pertenecen a quien los generó, igual que su sesión; sin esta
separación, renovar el data token de la sesión —que revoca lo anterior del mismo
dueño— apagaría de paso todos los enlaces que esa persona tuviera compartidos.
Cambiar los permisos de alguien debe revocar su sesión, no lo que compartió
deliberadamente.

`<h>` es un HMAC del identificador del sujeto, no el identificador. El índice es
lo único de este espacio que relaciona alcances con personas, y Valkey es
compartido con siscom-api: si la ACL que le restringe a `dt:scope:*` se despliega
mal, con la clave en claro siscom-api aprendería identidades de usuario. Con HMAC
no aprende nada aunque la lea. Es la medida que sobrevive a un error de
configuración, y por eso no es opcional.

MARCA DE REVOCACIÓN (NEXUS-S3-05)
=================================
`dt:scope:<scope_ref>:revoked` distingue «revocado» de «caducado». La ausencia
de los hashes ya deniega, pero el plano de datos no puede saber por qué: con la
marca, siscom-api (`EXISTS`) corta de inmediato lo que ya está abierto —401 en
HTTP, cierre 1008 en WebSocket— en vez de esperar a que el cliente refresque.

Se escribe solo cuando la revocación es una decisión de alguien (pausar,
revocar o acortar la vigencia de un compartir), en la misma pipeline que borra los hashes, y con un TTL
que sobrevive a cualquier token emitido bajo ese ref (`revoked_marker_ttl`).

REESCRITURA AL EXTENDER (NEXUS-S3-05)
=====================================
Extender un compartir ensancha, y ensanchar no revoca: el viewer debe seguir
viendo sin cortes. Pero sus alcances vivos llevan la ventana vieja (`"to"` en la
vigencia anterior), y sin tocarlos el plano de datos le dejaría de servir lo
compartido justo al vencer el plazo original, hasta su siguiente refresco.

`rewrite_shared_windows` recorre `dt:owner:session:<h>` y **sobrescribe en
sitio** el valor de los campos `access: shared` que ya existen, con un script
Lua atómico por hash: nunca crea campos ni claves —un hash ya revocado sigue
ausente—, no toca el TTL, no toca lo propio (`full`) y no escribe `:revoked`.
Es la única excepción a «un ref no se reescribe»: el lector ve el valor viejo o
el nuevo, ambos completos, y el nuevo es un superconjunto temporal del viejo.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from enum import Enum
from typing import Iterable, List, Mapping, Optional, Protocol
from uuid import UUID

from app.core.config import settings

logger = logging.getLogger(__name__)

SCOPE_PREFIX = "dt:scope"
OWNER_PREFIX = "dt:owner"
JTI_PREFIX = "dt:jti"
REVOKED_SUFFIX = "revoked"
# Suelo del TTL de la marca de revocación: diez minutos, la vida máxima de un
# data token de sesión con la configuración por defecto.
REVOKED_MARKER_MIN_TTL_SECONDS = 600


# Sobrescribe solo campos existentes cuyo valor sea `access: shared`. El
# formato de cable es JSON compacto escrito por `_encode`, así que la búsqueda
# literal es exacta. `HGET` de un hash borrado da `false`: no resucita nada.
_REWRITE_SHARED_LUA = """
local n = 0
for i = 1, #ARGV, 2 do
  local cur = redis.call('HGET', KEYS[1], ARGV[i])
  if cur and string.find(cur, '"access":"shared"', 1, true) then
    redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
    n = n + 1
  end
end
return n
"""


class ScopeStoreUnavailable(RuntimeError):
    """Valkey no está configurado o no responde."""


class RevocationIndexNotConfigured(RuntimeError):
    """
    Falta `DATA_TOKEN_INDEX_SECRET_B64`.

    Sin él no se pueden derivar las claves del índice inverso, es decir, no se
    puede revocar. Emitir credenciales que no se pueden revocar es peor que no
    emitirlas, así que esto bloquea la emisión en vez de degradarla.
    """


class SupportsWire(Protocol):
    """Lo que el store necesita de una concesión: saber serializarse."""

    def to_wire(self) -> dict: ...  # noqa: D102


def _encode(grants: Mapping[UUID, "SupportsWire"]) -> dict:
    """
    Serializa las concesiones al formato de cable.

    Separadores compactos porque cada valor es un campo de hash y un dispositivo
    con varias ventanas se repite por cada alcance vivo.
    """
    return {
        str(ref): json.dumps(grant.to_wire(), separators=(",", ":"))
        for ref, grant in grants.items()
    }


class ValkeyClient(Protocol):
    """
    Lo mínimo que usamos de un cliente Valkey/Redis.

    Se declara como Protocol para que el store no dependa del paquete `redis` en
    tiempo de import: los tests inyectan un doble y el despliegue inyecta el
    cliente real.
    """

    def pipeline(self): ...  # noqa: D102
    def delete(self, *keys: str) -> int: ...  # noqa: D102
    def smembers(self, key: str) -> Iterable[bytes]: ...  # noqa: D102
    def srem(self, key: str, *values: str) -> int: ...  # noqa: D102
    def eval(self, script: str, numkeys: int, *keys_and_args: str): ...  # noqa: D102


def _index_secret() -> bytes:
    raw = settings.DATA_TOKEN_INDEX_SECRET_B64
    if not raw:
        raise RevocationIndexNotConfigured(
            "DATA_TOKEN_INDEX_SECRET_B64 no está configurada"
        )
    return base64.b64decode(raw, validate=True)


class ScopePurpose(str, Enum):
    """
    Para qué se emitió una credencial. Determina con qué otras se revoca en bloque.
    """

    SESSION = "session"
    SHARE = "share"
    # Los tokens que GAC pide para su mapa de dispositivos. Espacio propio en el
    # índice: el dueño es un operador de GAC, no un usuario de Nexus, y así
    # ninguna revocación de sesiones de Nexus los toca ni al revés.
    GAC = "gac"


def owner_key(subject_id: UUID, purpose: ScopePurpose = ScopePurpose.SESSION) -> str:
    """Clave del índice inverso para un sujeto y propósito, no invertible."""
    digest = hmac.new(
        _index_secret(),
        f"{purpose.value}:{subject_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{OWNER_PREFIX}:{purpose.value}:{digest}"


def scope_keys(scope_ref: UUID) -> tuple[str, str]:
    return (
        f"{SCOPE_PREFIX}:{scope_ref}:dev",
        f"{SCOPE_PREFIX}:{scope_ref}:unit",
    )


def revoked_key(scope_ref: UUID) -> str:
    """Marca de revocación explícita de un alcance (NEXUS-S3-05)."""
    return f"{SCOPE_PREFIX}:{scope_ref}:{REVOKED_SUFFIX}"


def revoked_marker_ttl() -> int:
    """
    TTL de la marca: al menos lo que vive la clave del alcance más larga que
    pueda emitirse (token máximo + margen), y nunca menos de 600 s. Si la marca
    caducara antes que un token firmado con ese ref, el token volvería a
    contar como «caducado» en vez de «revocado».
    """
    return max(
        REVOKED_MARKER_MIN_TTL_SECONDS,
        settings.DATA_TOKEN_MAX_TTL_SECONDS + settings.VALKEY_SCOPE_TTL_MARGIN_SECONDS,
    )


def jti_key(jti: UUID) -> str:
    """Clave del rastro forense de un token concreto."""
    return f"{JTI_PREFIX}:{jti}"


class ScopeStore:
    """Escritura y revocación de alcances. No lee: quien lee es siscom-api."""

    def __init__(self, client: Optional[ValkeyClient]) -> None:
        self._client = client

    @property
    def client(self) -> ValkeyClient:
        if self._client is None:
            raise ScopeStoreUnavailable("VALKEY_URL no está configurada")
        return self._client

    @property
    def is_configured(self) -> bool:
        return self._client is not None

    def write_scope(
        self,
        scope_ref: UUID,
        *,
        subject_id: UUID,
        devices: Mapping[UUID, "SupportsWire"],
        units: Mapping[UUID, "SupportsWire"],
        token_ttl_seconds: int,
        jti: Optional[UUID] = None,
        purpose: ScopePurpose = ScopePurpose.SESSION,
    ) -> None:
        """
        Materializa un alcance y lo registra en el índice inverso del sujeto.

        El TTL de las claves excede al del token en `VALKEY_SCOPE_TTL_MARGIN_SECONDS`
        para que el alcance no desaparezca por debajo de un token aún válido.

        Todo va en una única pipeline: un alcance a medias escrito sería un
        alcance más estrecho de lo debido —falla cerrado— pero también un token
        que no funciona, y prefiero que no exista a que exista roto.

        Si se pasa `jti`, se deja además un rastro `dt:jti:<jti>` → clave de
        dueño. siscom-api registra el `jti` en sus logs de acceso sin saber de
        quién es; cruzándolo con este rastro se reconstruye a quién pertenecía un
        acceso concreto. Ninguno de los dos lados por separado identifica a
        nadie: el valor guardado es la clave HMAC, no el usuario.

        La auditoría permanente (`AuditService`) se reserva para las sesiones de
        soporte. Un registro por cada refresco de diez minutos de cada usuario
        sería ruido sin valor forense; este rastro caduca con el alcance, que es
        justo la ventana en la que la forense sirve para reaccionar.
        """
        dev_key, unit_key = scope_keys(scope_ref)
        index_key = owner_key(subject_id, purpose)
        ttl = token_ttl_seconds + settings.VALKEY_SCOPE_TTL_MARGIN_SECONDS

        pipe = self.client.pipeline()
        if devices:
            pipe.hset(dev_key, mapping=_encode(devices))
            pipe.expire(dev_key, ttl)
        if units:
            pipe.hset(unit_key, mapping=_encode(units))
            pipe.expire(unit_key, ttl)

        pipe.sadd(index_key, str(scope_ref))
        pipe.expire(index_key, ttl)

        if jti is not None:
            pipe.set(jti_key(jti), index_key, ex=ttl)

        pipe.execute()

    def revoke_scope(
        self, scope_ref: UUID, *, mark_revoked: Optional[str] = None
    ) -> None:
        """Revoca un alcance concreto. La ausencia de la clave es la denegación.

        Con `mark_revoked`, deja además `dt:scope:<ref>:revoked` → motivo con
        TTL `revoked_marker_ttl()` en la misma pipeline que borra los hashes,
        como `revoke_all_for_subject`.
        """
        if mark_revoked:
            pipe = self.client.pipeline()
            pipe.set(revoked_key(scope_ref), mark_revoked, ex=revoked_marker_ttl())
            pipe.delete(*scope_keys(scope_ref))
            pipe.execute()
            return
        self.client.delete(*scope_keys(scope_ref))

    def revoke_all_for_subject(
        self,
        subject_id: UUID,
        purpose: ScopePurpose = ScopePurpose.SESSION,
        *,
        mark_revoked: Optional[str] = None,
    ) -> List[UUID]:
        """
        Revoca todos los alcances vivos de un sujeto y devuelve cuáles eran.

        Es lo que hay que llamar cuando se estrechan los permisos —desasignar
        una unidad, perder una membresía, cerrar sesión—. Para la sesión lo hace
        `app/services/session_revocation.py` desde el ORM; emitir ya no revoca.

        Solo revoca el propósito indicado. Renovar la sesión no apaga los enlaces
        que esa persona haya compartido: son credenciales distintas con vidas
        distintas.

        Con `mark_revoked` (el motivo: `"paused"`, `"revoked"` o `"shortened"`), cada `scope_ref` deja
        además `dt:scope:<ref>:revoked` → motivo con TTL `revoked_marker_ttl()`,
        escrito en la misma pipeline que borra sus hashes: el plano de datos ve
        la marca y la ausencia de los hashes a la vez, nunca una sin la otra.
        """
        index_key = owner_key(subject_id, purpose)
        raw = self.client.smembers(index_key) or []

        refs: List[UUID] = []
        for item in raw:
            value = item.decode("utf-8") if isinstance(item, bytes) else str(item)
            try:
                refs.append(UUID(value))
            except ValueError:
                # Entrada corrupta: se ignora para el resultado, pero se borra
                # igualmente junto con el índice.
                logger.warning("scope_ref no válido en %s: %r", index_key, value)

        # Los rastros `dt:jti` NO se borran aquí: caducan solos, y conservarlos
        # permite investigar el uso de un token *después* de revocarlo, que es
        # precisamente cuando interesa.
        keys: List[str] = []
        for ref in refs:
            keys.extend(scope_keys(ref))

        if mark_revoked:
            ttl = revoked_marker_ttl()
            pipe = self.client.pipeline()
            for ref in refs:
                pipe.set(revoked_key(ref), mark_revoked, ex=ttl)
            pipe.delete(*keys, index_key)
            pipe.execute()
            return refs

        if keys:
            self.client.delete(*keys)
        self.client.delete(index_key)

        return refs

    def live_scope_refs(
        self, subject_id: UUID, purpose: ScopePurpose = ScopePurpose.SESSION
    ) -> List[UUID]:
        """Los `scope_ref` vivos del sujeto según su índice inverso."""
        index_key = owner_key(subject_id, purpose)
        refs: List[UUID] = []
        for item in self.client.smembers(index_key) or []:
            value = item.decode("utf-8") if isinstance(item, bytes) else str(item)
            try:
                refs.append(UUID(value))
            except ValueError:
                logger.warning("scope_ref no válido en %s: %r", index_key, value)
        return refs

    def rewrite_shared_windows(
        self,
        subject_id: UUID,
        *,
        devices: Mapping[UUID, "SupportsWire"],
        units: Mapping[UUID, "SupportsWire"],
        purpose: ScopePurpose = ScopePurpose.SESSION,
    ) -> int:
        """
        Reescribe en sitio las ventanas de lo compartido en los alcances vivos
        del sujeto (extender un share, NEXUS-S3-05). Devuelve cuántos campos
        se sobrescribieron.

        Solo toca campos que ya existen y que hoy son `access: shared`; no
        añade referencias, no renueva TTL y no deja marca `:revoked`.
        """
        if not devices and not units:
            return 0
        dev_args = [a for kv in _encode(devices).items() for a in kv]
        unit_args = [a for kv in _encode(units).items() for a in kv]

        total = 0
        for ref in self.live_scope_refs(subject_id, purpose):
            dev_key, unit_key = scope_keys(ref)
            for key, args in ((dev_key, dev_args), (unit_key, unit_args)):
                if args:
                    total += int(self.client.eval(_REWRITE_SHARED_LUA, 1, key, *args))
        return total


def build_client() -> Optional[ValkeyClient]:
    """
    Cliente real a partir de `VALKEY_URL`, o None si no está configurada.

    El import de `redis` es perezoso a propósito: el paquete solo hace falta en
    los entornos que tengan Valkey, y así los tests no lo necesitan.
    """
    if not settings.VALKEY_URL:
        logger.warning(
            "VALKEY_URL no está configurada: la emisión de data tokens responderá 503."
        )
        return None

    import redis  # noqa: PLC0415

    return redis.Redis.from_url(settings.VALKEY_URL)
