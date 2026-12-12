from datetime import datetime, timedelta, timezone
from typing import Optional


def utcnow() -> datetime:
    """
    Devuelve el instante UTC actual como datetime *naive* (sin tzinfo).

    Equivalente a ``datetime.utcnow()`` pero sin el ``DeprecationWarning``
    introducido en Python 3.12. Se mantiene naive a propósito para preservar
    el comportamiento histórico de comparaciones, serialización y persistencia
    en columnas ``TIMESTAMP WITHOUT TIME ZONE`` del esquema actual.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_naive_utc(moment: Optional[datetime]) -> Optional[datetime]:
    """
    Normaliza a UTC *naive*, el mismo dominio que devuelve ``utcnow()``.

    Existe porque el esquema mezcla los dos tipos: hay columnas
    ``TIMESTAMP WITHOUT TIME ZONE`` —``subscriptions.expires_at``— y columnas
    ``TIMESTAMP WITH TIME ZONE`` —``subscriptions.grace_until``—. Compararlas
    entre sí, o contra ``utcnow()``, lanza
    ``TypeError: can't compare offset-naive and offset-aware datetimes``.

    Con SQLite el fallo era invisible: todo volvía naive. Contra PostgreSQL
    aparece en cuanto una suscripción entra en gracia, que es justo el camino
    que el código de cobranza recorre.

    Normalizar hacia naive, y no hacia aware, es lo coherente con ``utcnow()``,
    que es naive a propósito y documentado.
    """
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def is_within(expires_at: Optional[datetime], now: Optional[datetime] = None) -> bool:
    """
    ¿Sigue vigente un reloj? ``None`` es «sin límite»; ``now >= expires_at``
    ya no es vigente (el instante exacto de vencimiento cuenta como vencido).
    Acepta valores naive y aware: compara en UTC naive.
    """
    if expires_at is None:
        return True
    return as_naive_utc(now if now is not None else utcnow()) < as_naive_utc(expires_at)


def remaining_seconds(
    expires_at: Optional[datetime], now: Optional[datetime] = None
) -> Optional[int]:
    """
    Segundos enteros que le quedan a un reloj, nunca negativos. ``None`` si no
    tiene límite; ``0`` si ya venció.
    """
    if expires_at is None:
        return None
    delta = as_naive_utc(expires_at) - as_naive_utc(
        now if now is not None else utcnow()
    )
    return max(0, int(delta.total_seconds()))


def add_days(base_date: Optional[datetime] = None, days: int = 0) -> datetime:
    """
    Agrega días a una fecha base.
    Si no se proporciona fecha base, usa la fecha actual.
    """
    if base_date is None:
        base_date = utcnow()
    return base_date + timedelta(days=days)


def add_months(base_date: Optional[datetime] = None, months: int = 1) -> datetime:
    """
    Agrega meses a una fecha base (aproximado: 30 días por mes).
    Si no se proporciona fecha base, usa la fecha actual.
    """
    if base_date is None:
        base_date = utcnow()
    return base_date + timedelta(days=30 * months)


def add_years(base_date: Optional[datetime] = None, years: int = 1) -> datetime:
    """
    Agrega años a una fecha base (365 días por año).
    Si no se proporciona fecha base, usa la fecha actual.
    """
    if base_date is None:
        base_date = utcnow()
    return base_date + timedelta(days=365 * years)


def calculate_expiration(
    subscription_type: str, base_date: Optional[datetime] = None
) -> datetime:
    """
    Calcula la fecha de expiración según el tipo de suscripción.
    MONTHLY: 30 días
    YEARLY: 365 días
    """
    if base_date is None:
        base_date = utcnow()

    if subscription_type == "MONTHLY":
        return add_days(base_date, 30)
    elif subscription_type == "YEARLY":
        return add_days(base_date, 365)
    else:
        raise ValueError(f"Tipo de suscripción no válido: {subscription_type}")
