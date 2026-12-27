"""Fija el uso del que depende el riesgo aceptado de Pillow (CVE-2026-137940).

La excepción en scripts/pip-audit-scan.sh y osv-scanner.toml solo vale mientras
la aplicación no use `PIL.ImageMath` ni abra imágenes con Pillow. Si este test
falla, la excepción dejó de estar justificada: actualizar Pillow o revisar el
riesgo en docs/security/threat-model.md.
"""

from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"


def _fuentes():
    return sorted(APP.rglob("*.py"))


def test_la_aplicacion_no_usa_imagemath():
    usos = [str(p) for p in _fuentes() if "ImageMath" in p.read_text(encoding="utf-8")]
    assert usos == []


def test_la_aplicacion_no_importa_pillow():
    usos = [
        str(p)
        for p in _fuentes()
        if any(
            linea.strip().startswith(("import PIL", "from PIL"))
            for linea in p.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert usos == []
