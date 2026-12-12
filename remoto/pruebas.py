"""Pruebas de extremo a extremo del servidor remoto (arranca uvicorn en local con datos temporales).

Uso:  python pruebas.py            (parte sin red)      |      python pruebas.py --red   (además, una llamada real por fuente)
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

AQUI = Path(__file__).resolve().parent
SECRETO = "secreto-de-pruebas-" + "x" * 20
ESPERADAS = {"buscar_articulo", "buscar_boe", "sumario_boe", "leer_boe", "verificar_escrito", "buscar_dgt",
             "buscar_convenio", "consulta_catastro", "buscar_empresa_mercantil", "sumario_borme", "leer_borme"}
PROHIBIDAS = {"buscar_sentencias", "buscar_pasajes", "buscar_por_anios", "leer_sentencia", "marcar_relevante", "listar_archivo",
              "importar_sentencia", "guardar_resumen", "buscar_tc", "leer_tc", "leer_tjue", "buscar_tjue"}
TEXTO_SENTENCIA = "Como dice la STS 1273/2026 (ECLI:ES:TS:2026:1273), el contrato es válido."
fallos: list[str] = []


def ok(cond: bool, msg: str):
    print(("  OK  " if cond else "  FALLO  ") + msg)
    if not cond:
        fallos.append(msg)


def puerto_libre() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def llamar(url: str, tool: str, args: dict, headers: dict | None = None) -> str:
    async with streamablehttp_client(url, headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(tool, args)
            return "\n".join(c.text for c in res.content if getattr(c, "text", None))


async def herramientas(url: str, headers: dict | None = None) -> set[str]:
    async with streamablehttp_client(url, headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return {t.name for t in (await s.list_tools()).tools}


async def principal(con_red: bool):
    datos = tempfile.mkdtemp(prefix="tito-datos-")
    puerto = puerto_libre()
    base = f"http://127.0.0.1:{puerto}"
    env = {**os.environ, "TITO_DATOS": datos, "TITO_ADMIN_SECRET": SECRETO, "TITO_HOSTS": "mcp.tito.es"}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "server_remoto:app", "--host", "127.0.0.1", "--port", str(puerto),
                             "--no-access-log", "--log-level", "warning"], cwd=AQUI, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        async with httpx.AsyncClient(base_url=base, timeout=30) as h:
            for _ in range(60):
                try:
                    if (await h.get("/salud")).status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.5)
            else:
                print(proc.stdout.read() if proc.poll() is not None else "no arrancó")
                ok(False, "el servidor arranca")
                return
            print("ACCESO Y ADMINISTRACIÓN")
            ok((await h.post("/admin/clave", json={"wp_user_id": 1})).status_code == 401, "admin sin secreto -> 401")
            cab = {"X-Admin-Secret": SECRETO}
            ka = (await h.post("/admin/clave", json={"wp_user_id": 1}, headers=cab)).json()["clave"]
            kb = (await h.post("/admin/clave", json={"wp_user_id": 2}, headers=cab)).json()["clave"]
            ok(ka.startswith("jur_") and ka != kb, "se emiten claves distintas")
            ok((await h.post("/mcp", json={})).status_code == 401, "/mcp sin clave -> 401")
            ok((await h.post("/k/jur_inventada_1234567890/mcp", json={})).status_code == 401, "clave inventada -> 401")
            ok((await h.get("/otra")).status_code == 404, "ruta desconocida -> 404")

            print("HERRAMIENTAS Y FORMAS DE ENVIAR LA CLAVE")
            url_a = f"{base}/k/{ka}/mcp"
            nombres = await herramientas(url_a)
            ok(nombres == ESPERADAS, f"expone exactamente las {len(ESPERADAS)} herramientas esperadas ({sorted(nombres ^ ESPERADAS) or 'sin diferencias'})")
            ok(not (nombres & PROHIBIDAS), "no expone ninguna herramienta de CENDOJ/archivo/TC")
            ok(await herramientas(f"{base}/mcp?clave={ka}") == ESPERADAS, "clave por ?clave=")
            ok(await herramientas(f"{base}/mcp", {"Authorization": f"Bearer {ka}"}) == ESPERADAS, "clave por Authorization: Bearer")
            ok(await herramientas(url_a, {"Host": "mcp.tito.es"}) == ESPERADAS, "Host: mcp.tito.es aceptado")
            try:
                await herramientas(url_a, {"Host": "evil.example.com"})
                ok(False, "Host desconocido rechazado")
            except Exception:
                ok(True, "Host desconocido rechazado")

            print("AVISO, VERIFICAR_ESCRITO Y CONTADORES")
            r1 = await llamar(url_a, "verificar_escrito", {"texto": TEXTO_SENTENCIA})
            r2 = await llamar(url_a, "verificar_escrito", {"texto": TEXTO_SENTENCIA})
            ok("AVISO DEL SERVICIO" in r1 and "ni incluye CENDOJ" in r1, "primera consulta del día lleva el aviso largo")
            ok("AVISO DEL SERVICIO" in r2 and "ni incluye CENDOJ" not in r2, "las siguientes llevan solo la firma")
            ok("buscar_sentencias" not in r1 and "archivo local" not in r1 and "no accede al CENDOJ" in r1,
               "verificar_escrito no menciona herramientas ni archivo local inexistentes (texto de la fuente sin cambios)")
            n_a, n_b = 6, 4
            await asyncio.gather(*([llamar(url_a, "verificar_escrito", {"texto": TEXTO_SENTENCIA}) for _ in range(n_a)] +
                                   [llamar(f"{base}/k/{kb}/mcp", "verificar_escrito", {"texto": TEXTO_SENTENCIA}) for _ in range(n_b)]))
            ua = (await h.get("/admin/uso", params={"wp_user_id": 1}, headers=cab)).json()
            ub = (await h.get("/admin/uso", params={"wp_user_id": 2}, headers=cab)).json()
            ok(ua["hoy"] == 2 + n_a and ub["hoy"] == n_b, f"contadores por usuario en paralelo (A={ua['hoy']} esperado {2 + n_a}; B={ub['hoy']} esperado {n_b})")

            print("PRIVACIDAD")
            volcado = subprocess.run(["sqlite3", str(Path(datos) / "usuarios.db"), ".dump"], capture_output=True, text=True).stdout
            ok("ECLI" not in volcado and "STS 1273" not in volcado and "ciudadano" not in volcado and ka not in volcado, "la base de datos no contiene argumentos ni claves en claro")

            print("REVOCACIÓN")
            await h.post("/admin/revocar", json={"wp_user_id": 1}, headers=cab)
            ok((await h.post(f"/k/{ka}/mcp", json={})).status_code == 401, "clave revocada -> 401")
            ka2 = (await h.post("/admin/clave", json={"wp_user_id": 1}, headers=cab)).json()["clave"]
            ok(ka2 != ka and await herramientas(f"{base}/k/{ka2}/mcp") == ESPERADAS, "al regenerar, la nueva funciona")

            if con_red:
                print("UNA LLAMADA REAL POR FUENTE (requiere red)")
                u = f"{base}/k/{ka2}/mcp"
                casos = [
                    ("buscar_articulo", {"ley": "CC", "articulo": "1.6"}, "jurisprudencia"),
                    ("buscar_boe", {"consulta": "Ley 29/1994", "limite": 3}, "29/1994"),
                    ("sumario_boe", {"fecha": "2026-12-02", "seccion": "3", "max_items": 5}, "BOE"),
                    ("leer_boe", {"identificador": "BOE-A-1994-26003", "max_chars": 1500}, "BOE-A-1994-26003"),
                    ("verificar_escrito", {"texto": "Según el art. 1101 del Código Civil."}, "1101"),
                    ("buscar_dgt", {"texto": "arrendamiento", "desde": "2026-01-01"}, "DGT"),
                    ("buscar_convenio", {"denominacion": "hostelería", "desde": "2026-06-01"}, "REGCON"),
                    ("consulta_catastro", {"referencia": "9872023VH5797S0001WX"}, "Catastro"),
                    ("sumario_borme", {"fecha": "2026-12-02", "seccion": "C", "max_items": 5}, "BORME"),
                    ("buscar_empresa_mercantil", {"nombre": "Inditex", "provincia": "A Coruña", "max_dias": 3}, "BORME"),
                ]
                for tool, args, espera in casos:
                    try:
                        t = await asyncio.wait_for(llamar(u, tool, args), 180)
                        print(f"     [{tool}] {t[:110].replace(chr(10), ' ')}")
                        ok(espera.lower() in t.lower() and "AVISO DEL SERVICIO" in t, f"{tool} responde con datos y aviso")
                    except Exception as e:
                        ok(False, f"{tool} falló: {type(e).__name__}: {str(e)[:120]}")
                t = await llamar(u, "buscar_empresa_mercantil", {"nombre": "x", "max_dias": 30})
                ok("demasiado amplio" in t, "BORME sin provincia y más de 7 días se rechaza")
                cache = Path(datos) / "cache"
                ok(cache.exists(), f"las cachés de documentos públicos caen en el directorio de datos ({cache})")
                ok((cache / "borme").exists(), "la caché de BORME cae en el directorio de datos, no en sentencias/")
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        sal = proc.stdout.read() if proc.stdout else ""
        if "Traceback" in sal:
            print("--- salida del servidor ---\n" + sal[-2500:])


if __name__ == "__main__":
    asyncio.run(principal("--red" in sys.argv))
    print("\nRESULTADO:", "TODO OK" if not fallos else f"{len(fallos)} fallo(s):\n - " + "\n - ".join(fallos))
    sys.exit(1 if fallos else 0)
