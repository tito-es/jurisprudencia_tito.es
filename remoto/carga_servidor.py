"""SOLO PARA PRUEBAS DE CARGA: arranca el servidor remoto con las fuentes oficiales SUSTITUIDAS por simulaciones.

No se hacen miles de consultas reales al BOE, BORME, DGT, REGCON, Catastro o EUR-Lex: sería una carga abusiva sobre servicios públicos
y arriesgaría el bloqueo de la IP. Aquí se mide el servicio propio (acceso, medición, topes, protocolo MCP); la capacidad de las fuentes
reales se comprueba aparte con pocas llamadas (pruebas.py --red).

Uso: uvicorn carga_servidor:app   (con TITO_DATOS y TITO_ADMIN_SECRET definidos, como el servidor normal)
Latencia simulada de cada fuente: SIM_MIN_S / SIM_MAX_S (segundos).
"""
import asyncio
import functools
import os
import random

import server_remoto as s

LATENCIA = (float(os.environ.get("SIM_MIN_S", "0.05")), float(os.environ.get("SIM_MAX_S", "0.40")))
TEXTO = "Texto simulado de una fuente oficial. " * 80  # ~3 KB, como una respuesta real mediana


def _simulada(nombre: str, original):
    @functools.wraps(original)  # conserva nombre, firma y documentación que ve el cliente MCP
    async def f(*a, **k):
        await asyncio.sleep(random.uniform(*LATENCIA))
        return f"[{nombre}] {TEXTO}"
    return f


# Mismos nombres, firmas, medición, semáforos por fuente y aviso: solo cambia lo que hay detrás.
for nombre, (grupo, fn) in s.HERRAMIENTAS.items():
    s.mcp._tool_manager._tools.pop(nombre, None)
    s.mcp.tool(name=nombre)(s.medido(grupo)(_simulada(nombre, fn)))

app = s.app
