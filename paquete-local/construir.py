"""Construye la extensión local (.mcpb) de Claude Desktop: CENDOJ + resto de herramientas, en el ordenador de cada abogado.

No modifica jurisprudencia-local/server.py: copia los módulos a dist/ y aplica en la COPIA unos pocos cambios (cada uno se
comprueba; si el original cambia y un parche ya no encaja, el script falla en vez de empaquetar algo roto):
  1. Usa el Google Chrome / Edge ya instalado (channel) en lugar de descargar un Chromium de ~150 MB.
  2. El perfil del navegador y el archivo viven en la carpeta del usuario, no dentro de la extensión (que se borra al actualizar).
Uso:  python construir.py        -> dist/jurisprudencia-tito/  y  dist/jurisprudencia-tito.mcpb
"""
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

AQUI = Path(__file__).resolve().parent
ORIGEN = AQUI.parent
DIST = AQUI / "dist"
DEST = DIST / "jurisprudencia-tito"
MODULOS = ["server.py", "cendoj.py", "boe.py", "borme.py", "dgt.py", "regcon.py", "catastro.py", "tribunales.py"]
VERSION = "0.2.10"


def parchear(texto: str, viejo: str, nuevo: str, esperadas: int, nombre: str) -> str:
    n = texto.count(viejo)
    if n != esperadas:
        sys.exit(f"PARCHE ROTO en {nombre}: esperaba {esperadas} coincidencias de {viejo!r} y hay {n}. Revisa el original.")
    return texto.replace(viejo, nuevo)


def main() -> None:
    if DEST.exists():
        shutil.rmtree(DEST)
    (DEST / "src").mkdir(parents=True)
    for m in MODULOS:
        shutil.copy2(ORIGEN / m, DEST / "src" / m)

    # ---- parches en la copia
    s = (DEST / "src/server.py").read_text("utf-8")
    s = parchear(s, 'PROFILE = AQUI / ".perfil-navegador"',
                 'for _v in ("JURIS_ARCHIVO", "JURIS_NAVEGADOR"):  # sin configurar: que valgan los valores por defecto\n'
                 '    if os.environ.get(_v, "").startswith("${"):\n        del os.environ[_v]\n'
                 'ARCHIVO_BASE = Path(os.environ.get("JURIS_ARCHIVO") or (Path.home() / "Documents" / "Jurisprudencia"))\n'
                 'PROFILE = ARCHIVO_BASE / ".perfil-navegador"', 1, "server.py")
    s = parchear(s, 'ARCHIVO = Path(os.environ.get("JURIS_ARCHIVO", AQUI / "sentencias"))', "ARCHIVO = ARCHIVO_BASE", 1, "server.py")
    # 3. Fuera TC y TJUE (el buscador del TC usa navegador propio; el TJUE tarda 20-90 s y EUR-Lex bloquea la lectura)
    s = parchear(s, 'if __name__ == "__main__":\n    mcp.run()',
                 'for _n in ("buscar_tc", "leer_tc", "buscar_tjue", "leer_tjue"):\n    mcp._tool_manager._tools.pop(_n, None)\n\n\n'
                 'if __name__ == "__main__":\n    mcp.run()', 1, "server.py")
    (DEST / "src/server.py").write_text(s, "utf-8")

    c = (DEST / "src/cendoj.py").read_text("utf-8")
    c = parchear(c, 'os.environ.get("JURIS_NAVEGADOR") or None', '("chrome" if os.environ.get("JURIS_NAVEGADOR", "$").startswith("$") else os.environ["JURIS_NAVEGADOR"] or None)', 1, "cendoj.py")
    (DEST / "src/cendoj.py").write_text(c, "utf-8")

    t = (DEST / "src/tribunales.py").read_text("utf-8")
    t = parchear(t, "p.chromium.launch(headless=True)",
                 'p.chromium.launch(headless=True, channel=(__import__("os").environ.get("JURIS_NAVEGADOR", "chrome") or None))', 1, "tribunales.py")
    (DEST / "src/tribunales.py").write_text(t, "utf-8")

    # ---- metadatos
    (DEST / "pyproject.toml").write_text(
        '[project]\nname = "jurisprudencia-tito"\nversion = "%s"\nrequires-python = ">=3.10"\n'
        'dependencies = ["mcp>=1.2,<2", "playwright>=1.45", "pypdf>=4", "pypdfium2>=4.20", "httpx>=0.27"]\n' % VERSION, "utf-8")
    manifest = {
        "manifest_version": "0.4",
        "name": "jurisprudencia-tito",
        "display_name": "Jurisprudencia: CENDOJ y fuentes oficiales",
        "version": VERSION,
        "description": "Busca y lee sentencias del CENDOJ (la comprobación de seguridad la completas tú en una ventana), BOE, BORME, DGT, convenios y Catastro.",
        "long_description": "Se ejecuta en tu ordenador con tu navegador: las consultas al CENDOJ las haces tú, una a una, para uso particular. "
                           "Necesita Google Chrome (o Microsoft Edge) instalado.",
        "author": {"name": "Tito", "url": "https://tito.es"},
        "homepage": "https://tito.es",
        "server": {
            "type": "uv",
            "entry_point": "src/server.py",
            "mcp_config": {
                "command": "uv",
                "args": ["run", "--directory", "${__dirname}", "src/server.py"],
                "env": {"JURIS_ARCHIVO": "${user_config.carpeta}", "JURIS_NAVEGADOR": "${user_config.navegador}"},
            },
        },
        "user_config": {
            "carpeta": {"type": "directory", "title": "Carpeta del archivo de sentencias", "description":
                        "Aquí se guardan las sentencias que leas. No la compartas con otras personas.", "default": "${HOME}/Documents/Jurisprudencia",
                        "required": False},
            "navegador": {"type": "string", "title": "Navegador (chrome o msedge)", "description":
                          "Debe estar instalado en este ordenador.", "default": "chrome", "required": False},
        },
        "compatibility": {"platforms": ["darwin", "win32"], "runtimes": {"python": ">=3.10"}},
        "license": "Propietaria",
    }
    (DEST / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
    (DEST / ".mcpbignore").write_text(".venv\n__pycache__\nsentencias\n.perfil-navegador\n", "utf-8")

    # ---- .mcpb = zip
    destino = DIST / "jurisprudencia-tito.mcpb"
    if destino.exists():
        destino.unlink()
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(DEST.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                z.write(f, f.relative_to(DEST).as_posix())
    print(f"OK {destino} ({destino.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
