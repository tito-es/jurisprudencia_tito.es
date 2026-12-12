"""Prueba de carga del servicio remoto con fuentes simuladas (ver carga_servidor.py).

Uso:  python carga.py [--rapido]
Escalones: (peticiones, usuarios simultáneos). Mide éxito, códigos HTTP, latencia, peticiones/s, memoria del servidor y que
los contadores de la base de datos cuadren exactamente con las llamadas atendidas.
"""
import asyncio
import json
import os
import random
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx

AQUI = Path(__file__).resolve().parent
SECRETO = "secreto-de-carga-" + "x" * 24
CAB_MCP = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
# Reparto realista de herramientas y argumentos mínimos
MEZCLA = [
    ("buscar_articulo", {"ley": "CC", "articulo": "1.6"}, 30), ("buscar_boe", {"consulta": "arrendamientos"}, 10),
    ("leer_boe", {"identificador": "BOE-A-1994-26003"}, 10), ("verificar_escrito", {"texto": "art. 1101 CC y STS 1/2026"}, 15),
    ("sumario_boe", {"fecha": "2026-12-02"}, 5), ("buscar_dgt", {"texto": "iva"}, 6), ("buscar_convenio", {"denominacion": "hostelería"}, 5),
    ("consulta_catastro", {"referencia": "9872023VH5797S0001WX"}, 5),
    ("sumario_borme", {"fecha": "2026-12-02"}, 4), ("leer_borme", {"identificador": "BORME-C-2026-6511"}, 3),
    ("buscar_empresa_mercantil", {"nombre": "x", "provincia": "Madrid", "max_dias": 3}, 3),
]


def puerto_libre() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def rss_mb(pid: int) -> float:
    try:
        return int(subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip() or 0) / 1024
    except Exception:
        return 0.0


def elegir():
    return random.choices(MEZCLA, weights=[m[2] for m in MEZCLA])[0]


async def una(cli: httpx.AsyncClient, url: str, nombre: str, args: dict, i: int):
    cuerpo = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": nombre, "arguments": args}}
    t0 = time.perf_counter()
    try:
        r = await cli.post(url, json=cuerpo, headers=CAB_MCP)
        dt = time.perf_counter() - t0
        if r.status_code != 200:
            return r.status_code, dt, False
        # respuesta SSE o JSON: válida si trae el texto simulado y no un error del protocolo
        bien = ("Texto simulado" in r.text) and ('"isError":true' not in r.text.replace(" ", ""))
        return 200, dt, bien
    except Exception as e:
        return type(e).__name__, time.perf_counter() - t0, False


async def escalon(base: str, claves: list[str], total: int, simultaneas: int, pid: int):
    cola = asyncio.Queue()
    for i in range(total):
        cola.put_nowait(i)
    res: list = []
    pico = [0.0]
    parar = asyncio.Event()

    async def vigilante():
        while not parar.is_set():
            pico[0] = max(pico[0], rss_mb(pid))
            await asyncio.sleep(0.5)

    async def trabajador(k: int):
        clave = claves[k % len(claves)]
        url = f"{base}/k/{clave}/mcp"
        async with httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=4)) as cli:
            while True:
                try:
                    i = cola.get_nowait()
                except asyncio.QueueEmpty:
                    return
                n, a, _ = elegir()
                res.append(await una(cli, url, n, a, i))

    t0 = time.perf_counter()
    v = asyncio.create_task(vigilante())
    await asyncio.gather(*(trabajador(k) for k in range(simultaneas)))
    dur = time.perf_counter() - t0
    parar.set(); await v
    cods = Counter(r[0] for r in res)
    lat = sorted(r[1] for r in res if r[0] == 200)
    ok = sum(1 for r in res if r[0] == 200 and r[2])
    p = lambda q: lat[min(len(lat) - 1, int(len(lat) * q))] * 1000 if lat else 0
    print(f"  {total:>6} peticiones · {simultaneas:>4} simultáneas · {dur:6.1f} s · {total / dur:7.1f} pet/s · correctas {ok}/{total} "
          f"· códigos {dict(cods)}\n         latencia ms: p50 {p(.5):.0f} · p95 {p(.95):.0f} · p99 {p(.99):.0f} · máx {max(lat) * 1000 if lat else 0:.0f}"
          f" · memoria servidor pico {pico[0]:.0f} MB")
    return ok, cods, res


async def principal(rapido: bool):
    datos = tempfile.mkdtemp(prefix="tito-carga-")
    puerto = puerto_libre()
    base = f"http://127.0.0.1:{puerto}"
    env = {**os.environ, "TITO_DATOS": datos, "TITO_ADMIN_SECRET": SECRETO, "TITO_HOSTS": "mcp.tito.es", "TITO_LIMITE_MIN": "100000"}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "carga_servidor:app", "--host", "127.0.0.1", "--port", str(puerto),
                             "--no-access-log", "--log-level", "warning"], cwd=AQUI, env=env, stdout=open(os.path.join(datos, 'servidor.log'), 'w'), stderr=subprocess.STDOUT, text=True)
    fallos = []
    try:
        async with httpx.AsyncClient(base_url=base, timeout=30) as h:
            for _ in range(60):
                try:
                    if (await h.get("/salud")).status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.5)
            cab = {"X-Admin-Secret": SECRETO}
            nu = 300
            claves = [(await h.post("/admin/clave", json={"wp_user_id": 1000 + u}, headers=cab)).json()["clave"] for u in range(nu)]
            print(f"Servidor local en {base} · {nu} usuarios con clave · fuentes simuladas (50-400 ms) · reposo {rss_mb(proc.pid):.0f} MB\n")
            escalones = [(500, 20), (2000, 100)] if rapido else [(1000, 20), (5000, 100), (10000, 300), (20000, 300)]
            atendidas = 0
            for total, sim in escalones:
                ok, cods, _ = await escalon(base, claves, total, sim, proc.pid)
                atendidas += cods.get(200, 0)
                if ok != total:
                    fallos.append(f"escalón {total}/{sim}: {total - ok} peticiones sin respuesta correcta {dict(cods)}")
            # coherencia de contadores: suma por usuario == llamadas atendidas
            suma = 0
            for u in range(nu):
                suma += (await h.get("/admin/uso", params={"wp_user_id": 1000 + u}, headers=cab)).json()["hoy"]
            print(f"\n  Contadores: suma en base de datos {suma} · llamadas atendidas {atendidas}")
            if suma != atendidas:
                fallos.append(f"contadores descuadrados: {suma} != {atendidas}")

            print("\nABUSO: un solo usuario lanza 400 peticiones seguidas con el tope normal (120/min)")
            proc2_env = None
            # el servidor de carga tiene el tope desactivado: se prueba con un servidor aparte con el tope por defecto
            p2 = puerto_libre()
            env2 = {**env, "TITO_LIMITE_MIN": "120", "TITO_DATOS": tempfile.mkdtemp(prefix="tito-carga2-")}
            pr2 = subprocess.Popen([sys.executable, "-m", "uvicorn", "carga_servidor:app", "--host", "127.0.0.1", "--port", str(p2),
                                    "--no-access-log", "--log-level", "warning"], cwd=AQUI, env=env2, stdout=open(os.path.join(env2["TITO_DATOS"], 'servidor.log'), 'w'), stderr=subprocess.STDOUT, text=True)
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{p2}", timeout=30) as h2:
                    for _ in range(60):
                        try:
                            if (await h2.get("/salud")).status_code == 200:
                                break
                        except httpx.HTTPError:
                            await asyncio.sleep(0.5)
                    k = (await h2.post("/admin/clave", json={"wp_user_id": 7}, headers=cab)).json()["clave"]
                    k2 = (await h2.post("/admin/clave", json={"wp_user_id": 8}, headers=cab)).json()["clave"]
                    _, cods, _ = await escalon(f"http://127.0.0.1:{p2}", [k], 400, 20, pr2.pid)
                    ok_otro = await una(httpx.AsyncClient(timeout=30), f"http://127.0.0.1:{p2}/k/{k2}/mcp", "buscar_articulo", {"ley": "CC", "articulo": "1"}, 1)
                    print(f"  → el usuario abusivo recibió {cods.get(429, 0)} respuestas 429; otro usuario en ese momento: HTTP {ok_otro[0]}, correcto={ok_otro[2]}")
                    if cods.get(429, 0) < 200 or not ok_otro[2]:
                        fallos.append("el tope por usuario no actúa como se espera")
            finally:
                pr2.terminate()
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        try:
            sal = open(os.path.join(datos, "servidor.log")).read()
        except OSError:
            sal = ""
        print(f"\n  Registro del servidor: {len(sal)} bytes" + (("\n--- salida del servidor ---\n" + sal[-2000:]) if "Traceback" in sal else " (sin errores)"))
    print("\nRESULTADO:", "SE SOSTIENE" if not fallos else "PROBLEMAS:\n - " + "\n - ".join(fallos))
    return 1 if fallos else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(principal("--rapido" in sys.argv)))
