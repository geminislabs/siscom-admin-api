#!/usr/bin/env bash

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

python -m pip install --upgrade pip >/dev/null
pip install -r requirements.txt >/dev/null

# Sin excepciones desde el 06/10/2026: las dos que había (PYSEC-2026-1325 de
# `ecdsa` y CVE-2026-85394 de `python-jose`) venían de `python-jose`, que se
# cambió por PyJWT. Si vuelve a hacer falta una, registrarla aquí y en
# `osv-scanner.toml` con su razonamiento, y en `docs/security/threat-model.md`.
# Excepción abierta el 27/12/2026 (ver «Riesgos aceptados» en el threat model):
# CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9 de Pillow 13.0.0, sin versión corregida.
# Es un crash en los operadores de división/módulo de `PIL.ImageMath`; aquí
# Pillow solo llega como dependencia de fpdf2 (recibos en PDF, sin imágenes) y
# nada usa ImageMath. tests/test_riesgo_pillow_imagemath.py fija ese uso.
# Quitarla en cuanto salga una versión de Pillow con el arreglo.
exec pip-audit -r requirements.txt --desc on --ignore-vuln CVE-2026-137940
