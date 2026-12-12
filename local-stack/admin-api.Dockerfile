# Imagen de siscom-admin-api para el stack local de Teams.
#
# Es el Dockerfile del repo con dos diferencias: tiene su propio
# `admin-api.Dockerfile.dockerignore` (el Dockerfile raíz hace `COPY . .` sin
# .dockerignore y se llevaría .env y .venv) y trae local-stack/ dentro, que es
# donde viven migrate.sh y seed.py.
FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8090
