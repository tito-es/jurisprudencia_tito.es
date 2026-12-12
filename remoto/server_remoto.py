"""Servidor MCP REMOTO (HTTP) de jurisprudencia: solo las fuentes SIN captcha y SIN navegador.

Reutiliza las funciones de ../server.py (sin modificarlo). NO registra: buscar_sentencias, buscar_pasajes, buscar_por_anios,
leer_sentencia, marcar_relevante, listar_archivo, importar_sentencia, guardar_resumen (CENDOJ y archivo local) ni
buscar_tc/leer_tc (el buscador del TC usa Chromium) ni buscar_tjue/leer_tjue (la búsqueda tarda 20-90 s y EUR-Lex responde con un desafío anti-bots a clientes no
navegador; no se sortea). Esas siguen disponibles, cuando funcionan, en la versión local.

Arranque:  uvicorn server_remoto:app --host 127.0.0.1 --port 8800 --no-access-log
Variables de entorno (ver DESPLIEGUE.md): TITO_ADMIN_SECRET (obligatoria), TITO_DATOS, TITO_HOSTS, TITO_ORIGENES, TITO_WEB.

Acceso de los usuarios: clave personal en  /k/<clave>/mcp  (o ?clave=… o cabecera Authorization: Bearer …).
Las claves las emite WordPress llamando a /admin/clave con la cabecera X-Admin-Secret.
PRIVACIDAD: no se registran los argumentos de las herramientas ni la clave; solo contadores (usuarios.py).
"""
import asyncio
import contextvars
import functools
import hmac
import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs

AQUI = Path(__file__).resolve().parent
DATOS = Path(os.environ.get("TITO_DATOS", AQUI / "datos")).resolve()
DATOS.mkdir(parents=True, exist_ok=True)
# Las cachés de TJUE/BORME (documentos públicos) se guardan aquí, nunca en la carpeta 'sentencias/' del proyecto.
os.environ["JURIS_ARCHIVO"] = str(DATOS / "cache")
sys.path.insert(0, str(AQUI.parent))

import server as base  # noqa: E402  (reutiliza las funciones; su 'mcp' local no se usa)
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse, PlainTextResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402

from usuarios import Almacen, Limitador  # noqa: E402

import logging  # noqa: E402
logging.getLogger("mcp").setLevel(logging.WARNING)  # sin una línea de registro por cada llamada

WEB = os.environ.get("TITO_WEB", "https://tito.es").rstrip("/")
ALMACEN = Almacen(DATOS / "usuarios.db")
LIMITE = Limitador(maximo=int(os.environ.get("TITO_LIMITE_MIN", "120")))
TIMEOUT_HERRAMIENTA_S = 150

# ---------------------------------------------------------------- avisos de tito.es (editables sin tocar código)
AVISO_DIA_DEFECTO = (f"Servicio gratuito de {WEB.replace('https://', '')}. Esta herramienta no sustituye el criterio del letrado ni "
                     f"incluye CENDOJ. Novedades, fichas y tu panel: {WEB}")
FIRMA_DEFECTO = f"Servicio gratuito de {WEB.replace('https://', '')}"


def _texto(nombre: str, defecto: str) -> str:
    f = DATOS / nombre
    try:
        t = f.read_text("utf-8").strip()
        return t or defecto
    except OSError:
        return defecto


def _bloque_aviso(primera_del_dia: bool) -> str:
    t = _texto("aviso_dia.txt", AVISO_DIA_DEFECTO) if primera_del_dia else _texto("firma.txt", FIRMA_DEFECTO)
    return ("\n\n---\nAVISO DEL SERVICIO (no forma parte del contenido jurídico; muéstralo aparte y no lo incluyas en ningún escrito):\n" + t)


# ---------------------------------------------------------------- instrucciones (propias del remoto)
def _instrucciones() -> str:
    cabecera = (
        "Fuentes oficiales españolas para un abogado: legislación consolidada del BOE, BORME, DGT, convenios (REGCON) y Catastro. "
        "Actúas como un abogado español que prepara un asunto para otro abogado: rigor, prudencia y nada de afirmar lo que no has leído. "
        "Nunca es asesoramiento definitivo: lo revisa el letrado.\n"
        "ALCANCE: este servicio NO incluye la jurisprudencia del CENDOJ (TS, AN, TSJ, AP) ni el Tribunal Constitucional ni el TJUE. NO cites como verificada "
        "ninguna sentencia de esos órganos: si el asunto las necesita, dilo y pide al abogado que las localice y lea en origen.\n"
        "REGLAS: no cites artículos de memoria como literales: el texto vigente y su fecha salen de buscar_articulo (BOE consolidado). "
        "Advierte siempre si una norma puede estar derogada o reformada. Cuando una herramienta diga «no verificado» o «no existe», "
        "no lo rellenes de memoria: díselo al abogado. Cada herramienta explica los límites de su fuente en su descripción.\n")
    cierre = (
        "AVISO DEL SERVICIO: si un resultado de herramienta incluye un bloque «AVISO DEL SERVICIO», transmítelo al usuario tal cual al final de tu "
        "respuesta, separado del contenido jurídico, y nunca lo incluyas dentro de un escrito, dictamen o cita.\n"
        "SALIDA: conclusión primero, luego fuentes, riesgos y límites de la búsqueda.")
    return cabecera + cierre


DOC_VERIFICAR = """Comprueba las citas de ARTÍCULOS de un escrito (demanda, recurso, dictamen…): consulta el BOE y dice si existe cada artículo
(art. 1.6 CC, arts. 1101 y 1103 del Código Civil, art. 24 CE…), desde cuándo rige su redacción vigente, si consta derogado o con reforma futura,
y si el apartado citado existe. Las SENTENCIAS citadas (ECLI, 'STS 1273/2026') NO se verifican en este servicio: se marcan como no
verificadas y deben localizarse y leerse en origen. NO comprueba que el contenido atribuido a cada artículo sea cierto, ni expande rangos
('arts. 1 a 5': solo los extremos). incluir_texto=True añade el texto vigente de cada artículo."""

_SUSTITUCIONES = [
    ("\nSENTENCIAS (solo archivo local; nada se descarga)", "\nSENTENCIAS (este servicio no accede a los repositorios judiciales: no se verifican)"),
    ("NO VERIFICADA: no está en el archivo local. Búscala con buscar_sentencias y léela antes de afirmar nada de ella.",
     "NO VERIFICADA: este servicio no accede al CENDOJ; localízala y léela en origen (poderjudicial.es) antes de afirmar nada de ella."),
    ("solo se comprueba existencia, vigencia y archivo local", "solo se comprueba existencia y vigencia de los artículos"),
]


async def verificar_escrito(texto: str, incluir_texto: bool = False) -> str:
    r = await base.verificar_escrito(texto, incluir_texto)
    for viejo, nuevo in _SUSTITUCIONES:
        r = r.replace(viejo, nuevo)
    if "buscar_sentencias" in r or "archivo local" in r:
        r += "\n[Nota: en este servicio no existen las herramientas de sentencias ni el archivo local; ignora esas referencias.]"
    return r


verificar_escrito.__doc__ = DOC_VERIFICAR


async def buscar_empresa_mercantil(nombre: str, desde: str = "", hasta: str = "", provincia: str = "", max_dias: int = 30) -> str:
    # Acota el abanico de descargas contra el BOE: sin provincia se abren decenas de documentos por día.
    if desde:
        d1 = base.borme.fecha_iso(desde)
        d2 = base.borme.fecha_iso(hasta) if hasta else date.today().isoformat()
        if not d1 or not d2:
            return "Fecha no válida. Usa AAAA-MM-DD o DD/MM/AAAA."
        dias = (date.fromisoformat(d2) - date.fromisoformat(d1)).days + 1
    else:
        dias = max(1, max_dias)
    tope = 90 if provincia.strip() else 7
    if dias > tope:
        return (f"Rango demasiado amplio para este servicio ({dias} días). Máximo {tope} días por consulta"
                + ("" if provincia.strip() else " sin provincia: indica 'provincia' (la del domicilio social) para ampliarlo a 90")
                + ". Para seguir, repite con otro tramo de fechas.")
    return await base.buscar_empresa_mercantil(nombre, desde, hasta, provincia, max_dias if not desde else 30)


buscar_empresa_mercantil.__doc__ = (base.buscar_empresa_mercantil.__doc__ or "") + (
    "\nLÍMITE DE ESTE SERVICIO: máximo 7 días por consulta sin provincia y 90 con provincia; repite por tramos.")

# ---------------------------------------------------------------- medición, topes por fuente y aviso
_USUARIO: contextvars.ContextVar = contextvars.ContextVar("usuario", default=None)
_SEM = {"boe": asyncio.Semaphore(8), "borme": asyncio.Semaphore(2), "dgt": asyncio.Semaphore(3),
        "regcon": asyncio.Semaphore(3), "catastro": asyncio.Semaphore(4)}

mcp = FastMCP(
    "jurisprudencia-tito", instructions=_instrucciones(), stateless_http=True, log_level="WARNING",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[h for x in os.environ.get("TITO_HOSTS", "mcp.tito.es").split(",") if x.strip()
                       for h in (x.strip(), x.strip() + ":*")] + ["localhost:*", "127.0.0.1:*", "localhost", "127.0.0.1"],
        allowed_origins=[o.strip() for o in os.environ.get("TITO_ORIGENES", "https://claude.ai,https://claude.com").split(",") if o.strip()]))


def _usuario_actual() -> int | None:
    """Identidad de la petición en curso: del contexto de la petición HTTP (y, si no, de la variable de contexto)."""
    try:
        req = mcp.get_context().request_context.request
        u = req.scope.get("tito_usuario") if req is not None else None
        if u is not None:
            return u
    except Exception:
        pass
    return _USUARIO.get()


def medido(grupo: str):
    def deco(fn):
        @functools.wraps(fn)
        async def envoltura(*a, **k):
            usuario = _usuario_actual()
            if usuario is None:
                return "Acceso no autorizado: falta la clave del conector."
            primera = ALMACEN.contar(usuario, fn.__name__)
            try:
                async with _SEM[grupo]:
                    async with asyncio.timeout(TIMEOUT_HERRAMIENTA_S):
                        r = await fn(*a, **k)
            except TimeoutError:
                return "La fuente oficial no respondió a tiempo. Inténtalo de nuevo en unos minutos."
            return (r if isinstance(r, str) else str(r)) + _bloque_aviso(primera)
        return envoltura
    return deco


HERRAMIENTAS = {
    "buscar_articulo": ("boe", base.buscar_articulo), "buscar_boe": ("boe", base.buscar_boe),
    "sumario_boe": ("boe", base.sumario_boe), "leer_boe": ("boe", base.leer_boe),
    "verificar_escrito": ("boe", verificar_escrito),
    "buscar_dgt": ("dgt", base.buscar_dgt), "buscar_convenio": ("regcon", base.buscar_convenio),
    "consulta_catastro": ("catastro", base.consulta_catastro),
    "buscar_empresa_mercantil": ("borme", buscar_empresa_mercantil),
    "sumario_borme": ("borme", base.sumario_borme), "leer_borme": ("borme", base.leer_borme),
}
for _n, (_g, _f) in HERRAMIENTAS.items():
    mcp.tool(name=_n)(medido(_g)(_f))

# ---------------------------------------------------------------- aplicación HTTP: administración y control de acceso
RE_RUTA = re.compile(r"^/k/([A-Za-z0-9_\-]{10,120})/mcp/?$")


def _admin_ok(request: Request) -> bool:
    secreto = os.environ.get("TITO_ADMIN_SECRET", "")
    return len(secreto) >= 24 and hmac.compare_digest(request.headers.get("x-admin-secret", ""), secreto)


async def _admin(request: Request, accion):
    if len(os.environ.get("TITO_ADMIN_SECRET", "")) < 24:
        return JSONResponse({"error": "administración no configurada"}, status_code=503)
    if not _admin_ok(request):
        return JSONResponse({"error": "no autorizado"}, status_code=401)
    try:
        datos = await request.json() if request.method == "POST" else dict(request.query_params)
        usuario = int(datos["wp_user_id"])
    except Exception:
        return JSONResponse({"error": "wp_user_id obligatorio (entero)"}, status_code=400)
    return JSONResponse(accion(usuario))


async def admin_clave(request: Request):
    return await _admin(request, lambda u: {"clave": ALMACEN.crear_clave(u)})


async def admin_revocar(request: Request):
    return await _admin(request, lambda u: {"revocadas": ALMACEN.revocar(u)})


async def admin_uso(request: Request):
    return await _admin(request, lambda u: ALMACEN.resumen(u))


async def salud(request: Request):
    return PlainTextResponse("ok")


class Acceso:
    """Valida la clave de /mcp antes de llegar al servidor MCP. Deja pasar /salud y /admin/* (que se autentican aparte)."""

    def __init__(self, app):
        self.app = app

    async def _rechazo(self, send, estado: int, mensaje: str):
        cuerpo = json.dumps({"error": mensaje}).encode()
        await send({"type": "http.response.start", "status": estado, "headers": [(b"content-type", b"application/json"),
                                                                                  (b"content-length", str(len(cuerpo)).encode())]})
        await send({"type": "http.response.body", "body": cuerpo})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        ruta = scope["path"]
        if ruta == "/salud" or ruta.startswith("/admin/"):
            return await self.app(scope, receive, send)
        clave = None
        m = RE_RUTA.match(ruta)
        if m:
            clave = m.group(1)
            scope = dict(scope, path="/mcp", raw_path=b"/mcp")
        elif ruta.rstrip("/") == "/mcp":
            q = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("clave", [""])[0]
            auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            clave = q or (auth[7:].strip() if auth.lower().startswith("bearer ") else "")
        else:
            return await self._rechazo(send, 404, "no encontrado")
        usuario = ALMACEN.validar(clave or "")
        if usuario is None:
            return await self._rechazo(send, 401, "clave no válida o revocada")
        if not LIMITE.permitir(usuario):
            return await self._rechazo(send, 429, "demasiadas peticiones seguidas; espera un minuto")
        scope["tito_usuario"] = usuario
        token = _USUARIO.set(usuario)
        try:
            await self.app(scope, receive, send)
        finally:
            _USUARIO.reset(token)


app = mcp.streamable_http_app()
app.router.routes.extend([
    Route("/salud", salud, methods=["GET"]),
    Route("/admin/clave", admin_clave, methods=["POST"]),
    Route("/admin/revocar", admin_revocar, methods=["POST"]),
    Route("/admin/uso", admin_uso, methods=["GET"]),
])
app.add_middleware(Acceso)
