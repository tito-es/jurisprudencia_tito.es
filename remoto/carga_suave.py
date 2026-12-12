"""Prueba SUAVE contra las fuentes REALES (BOE, BORME, DGT, REGCON, Catastro, EUR-Lex).

Pocas llamadas (≈45), espaciadas: como mucho 1 llamada a la vez por fuente y una pausa entre llamadas de la misma fuente,
para no cargar servicios públicos. Mide si responden, cuánto tardan y si devuelven contenido útil o un error.
Uso: python carga_suave.py [pausa_s]   (pausa entre llamadas de una misma fuente, por defecto 2 s)
"""
import asyncio
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

AQUI = Path(__file__).resolve().parent
SECRETO = "secreto-suave-" + "x" * 24
CAB = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
PAUSA = float(sys.argv[1]) if len(sys.argv) > 1 else 2.0

# fuente -> lista de (herramienta, argumentos). Variados, para no repetir la misma consulta.
PLAN = {
    "boe": [
        ("buscar_articulo", {"ley": "CC", "articulo": "1.6"}), ("buscar_articulo", {"ley": "LEC", "articulo": "394"}),
        ("buscar_articulo", {"ley": "CE", "articulo": "24"}), ("buscar_articulo", {"ley": "LAU", "articulo": "9"}),
        ("buscar_articulo", {"ley": "ET", "articulo": "56"}), ("buscar_boe", {"consulta": "arrendamientos urbanos"}),
        ("buscar_boe", {"consulta": "protección de datos"}), ("leer_boe", {"identificador": "BOE-A-1994-26003"}),
        ("sumario_boe", {"fecha": "2026-12-02", "seccion": "3"}), ("verificar_escrito", {"texto": "art. 1101 CC y art. 394 LEC"}),
    ],
    "dgt": [("buscar_dgt", {"texto": "iva"}), ("buscar_dgt", {"texto": "plusvalía municipal"}), ("buscar_dgt", {"texto": "donación"})],
    "regcon": [("buscar_convenio", {"denominacion": "hostelería"}), ("buscar_convenio", {"denominacion": "construcción"})],
    "catastro": [("consulta_catastro", {"referencia": "9872023VH5797S0001WX"}), ("consulta_catastro", {"referencia": "0000000AA0000A0001AA"})],
    "borme": [
        ("sumario_borme", {"fecha": "2026-12-02"}), ("buscar_empresa_mercantil", {"nombre": "inmobiliaria", "provincia": "Alicante", "max_dias": 2}),
        ("leer_borme", {"identificador": "BORME-C-2026-6511"}),
    ],
}


def puerto_libre() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


async def llamar(cli, url, nombre, args, i):
    cuerpo = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": nombre, "arguments": args}}
    t0 = time.perf_counter()
    try:
        r = await cli.post(url, json=cuerpo, headers=CAB)
    except Exception as e:
        return nombre, time.perf_counter() - t0, "EXC", type(e).__name__
    dt = time.perf_counter() - t0
    if r.status_code != 200:
        return nombre, dt, str(r.status_code), r.text[:80]
    txt = r.text
    es_error = '"isError":true' in txt.replace(" ", "")
    return nombre, dt, "ERROR" if es_error else "OK", txt


async def fuente(cli, url, nombre_fuente, items, salida, contador):
    for nombre, args in items:
        contador[0] += 1
        salida.append((nombre_fuente, args, *(await llamar(cli, url, nombre, args, contador[0]))))
        await asyncio.sleep(PAUSA)


async def principal():
    datos = tempfile.mkdtemp(prefix="tito-suave-")
    puerto = puerto_libre()
    base = f"http://127.0.0.1:{puerto}"
    env = {**os.environ, "TITO_DATOS": datos, "TITO_ADMIN_SECRET": SECRETO, "TITO_HOSTS": "mcp.tito.es"}
    log = open(os.path.join(datos, "servidor.log"), "w")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "server_remoto:app", "--host", "127.0.0.1", "--port", str(puerto),
                             "--no-access-log", "--log-level", "warning"], cwd=AQUI, env=env, stdout=log, stderr=subprocess.STDOUT, text=True)
    try:
        async with httpx.AsyncClient(timeout=200) as cli:
            for _ in range(60):
                try:
                    if (await cli.get(f"{base}/salud")).status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.5)
            clave = (await cli.post(f"{base}/admin/clave", json={"wp_user_id": 1}, headers={"X-Admin-Secret": SECRETO})).json()["clave"]
            url = f"{base}/k/{clave}/mcp"
            total = sum(len(v) for v in PLAN.values())
            print(f"Servidor REAL local · {total} llamadas · fuentes en paralelo entre sí, 1 a la vez dentro de cada una, pausa {PAUSA:.0f} s\n")
            salida: list = []
            contador = [0]
            t0 = time.perf_counter()
            await asyncio.gather(*(fuente(cli, url, f, items, salida, contador) for f, items in PLAN.items()))
            dur = time.perf_counter() - t0
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()

    print(f"Duración total {dur:.0f} s\n")
    print(f"{'fuente':9} {'herramienta':26} {'s':>6}  estado  resultado")
    for f, args, nombre, dt, est, txt in salida:
        resumen = ""
        if est in ("OK", "ERROR"):
            import re
            m = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.){0,90})', txt)
            resumen = (m.group(1) if m else txt[:90]).replace("\\n", " ")
        else:
            resumen = txt
        print(f"{f:9} {nombre:26} {dt:6.1f}  {est:6}  {resumen[:90]}")
    print("\nPOR FUENTE")
    for f in PLAN:
        r = [x for x in salida if x[0] == f]
        ok = sum(1 for x in r if x[4] == "OK")
        lat = [x[3] for x in r]
        print(f"  {f:9} {ok}/{len(r)} sin error de protocolo · latencia media {statistics.mean(lat):.1f} s · máx {max(lat):.1f} s")
    try:
        sal = open(os.path.join(datos, "servidor.log")).read()
    except OSError:
        sal = ""
    print(f"\nRegistro del servidor: {len(sal)} bytes" + (("\n" + sal[-1500:]) if "Traceback" in sal else " (sin errores)"))


if __name__ == "__main__":
    asyncio.run(principal())
