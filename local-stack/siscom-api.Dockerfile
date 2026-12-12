# Imagen de siscom-api para el stack local de Teams.
#
# Usa el código y requirements.txt del repo hermano (contexto nombrado
# `siscom`, ver compose.yaml) y añade `greenlet`: siscom-api pide `SQLAlchemy`
# sin fijar y desde la 2.1 greenlet ya no viene por defecto, así que su imagen
# muere al importar `sqlalchemy.ext.asyncio`. Cuando siscom-api pida
# `SQLAlchemy[asyncio]` esta capa sobra.
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=siscom requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt greenlet

COPY --from=siscom app ./app

RUN groupadd -r appuser && useradd -r -g appuser appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--http", "h11"]
