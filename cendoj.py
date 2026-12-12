"""Acceso rápido al CENDOJ: un único navegador que se queda abierto y las mismas peticiones que hace su propia web.

- Las búsquedas son el POST a search.action que lanza la página, hecho DESDE la página ya cargada (no se recarga nada).
- Máximo 3 peticiones a la vez. Nada de rastreos: solo lo que se pide.
- La comprobación de seguridad nunca se resuelve sola: se avisa y la completa la persona (ver server._obtener).
"""
import asyncio
import io
import json
import os
import re
import threading
import time

from playwright.async_api import async_playwright
from pypdf import PdfReader

try:  # unas 15 veces más rápido que pypdf; si no está, se usa pypdf
    import pypdfium2
except ImportError:
    pypdfium2 = None
_pdfium_turno = threading.Lock()                     # PDFium no admite dos hilos a la vez

BASE = "https://www.poderjudicial.es"
CANAL = os.environ.get("JURIS_NAVEGADOR") or None   # None = Chromium de Playwright
ESPERAS_MS = (40000, 45000)                          # primer intento y reintento
CADUCA_S = 12 * 3600                                 # una búsqueda repetida se sirve de memoria
REPOSO_S = 600                                       # el navegador se cierra tras 10 min sin uso

_pw = _browser = _context = _page = None
_abriendo = asyncio.Lock()
_turnos = asyncio.Semaphore(3)
_cache: dict[str, tuple[float, dict]] = {}
_ultimo_uso = 0.0
_en_curso = 0
_vigia: asyncio.Task | None = None

_JS_BUSCAR = """async ([datos, ms])=>{
  const c = new AbortController(); const t = setTimeout(()=>c.abort(), ms);
  try {
    const r = await fetch('/search/search.action', {method:'POST', signal:c.signal,
      headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8','X-Requested-With':'XMLHttpRequest'},
      body:new URLSearchParams(datos).toString()});
    const h = await r.text();
    const doc = new DOMParser().parseFromString(h, 'text/html');
    const items = Array.from(doc.querySelectorAll('.searchresult.doc')).map(e=>{
      const a = e.querySelector('.title a[id^=ref-]');
      const meta = Array.from(e.querySelectorAll('.metadatos li')).map(l=>l.textContent.replace(/\\s+/g,' ').trim());
      const sm = e.querySelector('.summary'); let sum = '';
      if (sm) { sm.querySelectorAll('font').forEach(f=>f.replaceWith('«'+f.textContent+'»')); sum = sm.textContent; }
      return {titulo: a ? a.textContent.replace(/\\s+/g,' ').trim() : '', url: a ? new URL(a.getAttribute('href'), location.href).href : '',
              meta, resumen: sum.replace(/\\s+/g,' ').trim()};
    });
    const txt = doc.body.textContent.replace(/\\s+/g,' ');
    return {status:r.status, items, total:(txt.match(/([\\d.]+) resultados/)||[])[1]||'', texto: items.length ? '' : txt.slice(0,600)};
  } catch (e) { return {status:0, items:[], total:'', texto:'sin respuesta a tiempo'}; }
  finally { clearTimeout(t); }
}"""


async def cerrar() -> None:
    global _pw, _browser, _context, _page
    for obj, metodo in ((_browser, "close"), (_pw, "stop")):
        if obj:
            try:
                await getattr(obj, metodo)()
            except Exception:
                pass
    _pw = _browser = _context = _page = None


async def _renovar() -> None:
    """Cierra para reabrir en limpio, pero nunca por debajo de otra petición en marcha."""
    async with _abriendo:
        if not _en_curso:
            await cerrar()


async def _vigilar() -> None:
    while _browser:
        await asyncio.sleep(60)
        if not _en_curso and time.monotonic() - _ultimo_uso > REPOSO_S:
            async with _abriendo:
                await cerrar()


class Bloqueado(Exception):
    """El CENDOJ contesta 403: rechaza esta conexión (suele ser temporal)."""


_bloqueado_hasta = 0.0   # mientras dure, no se toca la red: insistir alarga el bloqueo
PAUSA_BLOQUEO_S = 180


def _bloqueo() -> dict:
    return {"estado": "bloqueado", "total": "", "items": [], "detalle": "403"}


async def _pagina():
    """La página del buscador, ya cargada. Se abre la primera vez (≈2 s) y se reutiliza."""
    global _pw, _browser, _context, _page, _vigia, _ultimo_uso
    async with _abriendo:
        _ultimo_uso = time.monotonic()
        if _page and not _page.is_closed() and _browser and _browser.is_connected():
            return _page
        await cerrar()
        _pw = await async_playwright().start()
        _browser = await _pw.chromium.launch(headless=True, channel=CANAL)
        _context = await _browser.new_context(viewport={"width": 1400, "height": 1000})
        page = await _context.new_page()
        resp = await page.goto(f"{BASE}/search/indexAN.jsp", wait_until="domcontentloaded", timeout=45000)
        if resp is not None and resp.status == 403:
            await cerrar()
            raise Bloqueado()
        await page.wait_for_function("()=>window.jQuery && jQuery.isReady", timeout=30000)
        _page = page
        _vigia = asyncio.create_task(_vigilar())
        return page


class _EnUso:
    async def __aenter__(self):
        global _en_curso
        await _turnos.acquire()
        _en_curso += 1

    async def __aexit__(self, *_):
        global _en_curso, _ultimo_uso
        _en_curso -= 1
        _ultimo_uso = time.monotonic()
        _turnos.release()


async def buscar(datos: dict) -> dict:
    """{'estado': 'ok'|'vacio'|'captcha'|'fallo', 'total': str, 'items': [...], 'detalle': str}"""
    clave = json.dumps(datos, sort_keys=True, ensure_ascii=False)
    hit = _cache.get(clave)
    if hit and time.time() - hit[0] < CADUCA_S:
        return hit[1]
    global _bloqueado_hasta
    if time.time() < _bloqueado_hasta:
        return _bloqueo()
    detalle = ""
    for ms in ESPERAS_MS:
        try:
            async with _EnUso():
                if time.time() < _bloqueado_hasta:
                    return _bloqueo()
                page = await _pagina()
                r = await page.evaluate(_JS_BUSCAR, [datos, ms])
        except Bloqueado:
            _bloqueado_hasta = time.time() + PAUSA_BLOQUEO_S
            return _bloqueo()
        except Exception as e:
            detalle = f"{type(e).__name__}: {str(e)[:120]}"
            await _renovar()
            continue
        t = r["texto"].lower()
        if r["items"]:
            out = {"estado": "ok", "total": r["total"] or "?", "items": r["items"], "detalle": ""}
        elif "no se ha encontrado" in t:
            out = {"estado": "vacio", "total": "0", "items": [], "detalle": ""}
        elif re.search(r"captcha|código de seguridad|comprobación de seguridad|no soy un robot", t):
            return {"estado": "captcha", "total": "", "items": [], "detalle": ""}
        elif "no es válida" in t:
            return {"estado": "fallo", "total": "", "items": [], "detalle": "el CENDOJ dice que la búsqueda no es válida"}
        else:  # error pasajero, 403 o sin respuesta: se recarga la página y se reintenta una vez
            detalle = f"respuesta {r['status']}: {r['texto'].strip()[:90]}"
            if r["status"] == 403:
                await _renovar()
            continue
        _cache[clave] = (time.time(), out)
        return out
    if "respuesta 403" in detalle:
        _bloqueado_hasta = time.time() + PAUSA_BLOQUEO_S
        return _bloqueo()
    return {"estado": "fallo", "total": "", "items": [], "detalle": detalle}


def _texto_pdf(body: bytes) -> str:
    if pypdfium2:
        try:
            with _pdfium_turno:
                d = pypdfium2.PdfDocument(body)
                try:
                    t = "\n".join(pag.get_textpage().get_text_bounded() for pag in d)
                finally:
                    d.close()
            return t.replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            pass
    return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(body)).pages)


async def documento(url: str) -> str | None:
    """Texto del PDF de una resolución pedido directamente (≈1 s).
    None = el CENDOJ contesta una página en lugar del PDF (posible comprobación: la ve la persona).
    ConnectionError = no contestó; no se abre ninguna ventana."""
    detalle = ""
    for _ in range(2):
        try:
            async with _EnUso():
                await _pagina()
                r = await _context.request.get(url, timeout=30000)
                if r.status >= 400 and r.status != 403:
                    raise ConnectionError(f"respuesta {r.status}")
                m = re.search(r'<object[^>]*\sdata="([^"]+)"', await r.text())
                if not m:
                    return None
                src = m[1].replace("&amp;", "&")
                src = src if src.startswith("http") else BASE + src
                r = await _context.request.get(src, headers={"Referer": url}, timeout=60000)
                if r.status >= 500:
                    raise ConnectionError(f"respuesta {r.status}")
                body = await r.body()
            return await asyncio.to_thread(_texto_pdf, body) if body[:4] == b"%PDF" else None
        except Exception as e:
            detalle = f"{type(e).__name__}: {str(e)[:120]}"
            await _renovar()
    raise ConnectionError(detalle)
