"""BORME (Boletín Oficial del Registro Mercantil): sumarios y actos inscritos, desde los datos abiertos del BOE.

Fuentes: API https://www.boe.es/datosabiertos/api/borme/sumario/AAAAMMDD y XML de cada ítem
(https://www.boe.es/diario_borme/xml.php?id=...). No hay buscador por empresa en la API: se recorren los sumarios
diarios y se guardan en disco (lo publicado no cambia), de modo que cada día se descarga una sola vez.
El BORME NO es una ficha viva del Registro Mercantil: solo recoge lo publicado desde 2009.
Nada se escribe por stdout.
"""
import asyncio
import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

API = "https://www.boe.es/datosabiertos/api/borme/sumario"
XML = "https://www.boe.es/diario_borme/xml.php?id="
UA = {"User-Agent": "jurisprudencia-local/1.0 (uso personal)"}
_sem = asyncio.Semaphore(4)  # cortesía con el BOE
SECCIONES = {"A": "actos inscritos (por provincia)", "B": "otros actos publicados", "C": "anuncios y avisos legales"}


class BormeError(Exception):
    pass


def norm(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    return re.sub(r"\s+", " ", "".join(c for c in s if unicodedata.category(c) != "Mn").lower()).strip()


_FORMA = re.compile(r"\b(s\.?\s?l\.?\s?u?\.?|s\.?\s?a\.?\s?u?\.?|s\.?\s?l\.?\s?l\.?|s\.?\s?coop\.?|sociedad (limitada|anonima)( unipersonal)?|s\.?\s?l\.?\s?n\.?\s?e\.?|s\.?\s?c\.?)\s*$")


def clave_nombre(s: str) -> str:
    """Nombre sin tildes, signos ni forma social final, para comparar."""
    t = re.sub(r"[^a-z0-9ñ ]+", " ", norm(s).replace(".", ""))
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"\s+(sl|sa|slu|sau|sll|slne|sc|scoop|sociedad limitada|sociedad anonima)$", "", t).strip()


def fecha_iso(s: str) -> str:
    s = (s or "").strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


def _cache(carpeta: Path, nombre: str) -> Path:
    return carpeta / nombre


async def _get(url: str, accept: str) -> httpx.Response:
    async with _sem:
        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers=UA) as c:
                return await c.get(url, headers={"Accept": accept})
        except httpx.HTTPError as e:
            raise BormeError(f"No se pudo contactar con el BOE ({type(e).__name__}).") from e


def _items(o):
    if isinstance(o, dict):
        if "identificador" in o and "titulo" in o:
            yield o
        else:
            for v in o.values():
                yield from _items(v)
    elif isinstance(o, list):
        for x in o:
            yield from _items(x)


async def sumario(iso: str, carpeta: Path) -> list[dict] | None:
    """Ítems del BORME de un día: {id, seccion, titulo, pdf, xml}. None si ese día no hubo BORME."""
    f = _cache(carpeta, f"sumario_{iso}.json")
    if f.exists():
        d = json.loads(f.read_text("utf-8"))
        return d if d != "NO" else None
    r = await _get(f"{API}/{iso.replace('-', '')}", "application/json")
    if r.status_code == 404:
        if iso < date.today().isoformat():  # un día pasado sin BORME (fin de semana/festivo) no cambiará
            carpeta.mkdir(parents=True, exist_ok=True)
            f.write_text('"NO"', "utf-8")
        return None
    if r.status_code != 200:
        raise BormeError(f"El BOE respondió {r.status_code} para el sumario del BORME de {iso}.")
    sm = (r.json().get("data") or {}).get("sumario") or {}
    out = []
    for dia in (sm.get("diario") if isinstance(sm.get("diario"), list) else [sm.get("diario") or {}]):
        for sec in (dia.get("seccion") if isinstance(dia.get("seccion"), list) else [dia.get("seccion") or {}]):
            for it in _items(sec):
                pdf = it.get("url_pdf")
                out.append({"id": it["identificador"], "seccion": sec.get("codigo", ""), "titulo": it["titulo"],
                            "pdf": pdf.get("texto", "") if isinstance(pdf, dict) else (pdf or "")})
    if iso < date.today().isoformat():  # el del día en curso puede completarse: no se guarda
        carpeta.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(out, ensure_ascii=False), "utf-8")
    return out


def _parse(xml: str) -> dict:
    """{'meta': {...}, 'entradas': [{'num','nombre','actos'}]} para secciones A/B; en C una sola entrada con el texto."""
    import xml.etree.ElementTree as ET
    raiz = ET.fromstring(xml)
    g = lambda r: (raiz.findtext(r) or "").strip()
    meta = {"id": g("metadatos/identificador"), "titulo": g("metadatos/titulo"), "fecha": g("metadatos/fecha_publicacion"),
            "seccion": (raiz.find("metadatos/seccion").get("codigo") if raiz.find("metadatos/seccion") is not None else ""),
            "pdf": g("metadatos/url_pdf")}
    ent, act = [], None
    for p in raiz.iterfind("texto/p"):
        t = re.sub(r"\s+", " ", "".join(p.itertext())).strip()
        if not t:
            continue
        if p.get("class") == "articulo":
            m = re.match(r"(\d+)\s*-\s*(.+)$", t)
            act = {"num": m[1] if m else "", "nombre": (m[2] if m else t).rstrip("."), "actos": []}
            ent.append(act)
        else:
            if act is None:
                act = {"num": "", "nombre": meta["titulo"], "actos": []}
                ent.append(act)
            act["actos"].append(t)
    return {"meta": meta, "entradas": ent}


async def item(ident: str, carpeta: Path) -> dict:
    if not re.fullmatch(r"BORME-[ABC]-\d{4}-[\w-]+", ident, flags=re.I):
        raise BormeError("Identificador no válido. Formato: BORME-A-2026-233-28 o BORME-C-2026-6554.")
    ident = ident.upper()
    f = _cache(carpeta, f"{ident}.xml")
    if f.exists():
        return _parse(f.read_text("utf-8"))
    r = await _get(XML + ident, "application/xml")
    if r.status_code != 200 or "<error>" in r.text[:200] or "<documento" not in r.text[:300]:
        raise BormeError(f"El BOE no devuelve el documento {ident} (¿existe? ¿es de un día aún no publicado?).")
    carpeta.mkdir(parents=True, exist_ok=True)
    f.write_text(r.text, "utf-8")
    return _parse(r.text)


def dias(desde: str, hasta: str):
    d, h = date.fromisoformat(desde), date.fromisoformat(hasta)
    while h >= d:  # de más reciente a más antiguo
        if h.weekday() < 6:  # el BORME se publica de lunes a sábado
            yield h.isoformat()
        h -= timedelta(days=1)


async def buscar_empresa(nombre: str, desde: str, hasta: str, provincia: str, carpeta: Path, tope_descargas: int = 250) -> dict:
    """Recorre los días de 'hasta' hacia 'desde'. Devuelve {'hallazgos': [...], 'revisados': n_dias, 'ultimo': iso|None,
    'descargas': n, 'incompleto': bool, 'sin_provincia': bool}. Sección C se busca por título (barato); A y B abren
    el XML de cada provincia del día (o solo la indicada)."""
    k = clave_nombre(nombre)
    if len(k) < 3:
        raise BormeError("Indica un nombre de empresa de al menos 3 letras.")
    pn = norm(provincia)
    hall, revisados, descargas, ultimo, incompleto = [], 0, 0, None, False
    for dia in dias(desde, hasta):
        sm = await sumario(dia, carpeta)
        if sm is None:
            continue
        pendientes = []
        for it in sm:
            if it["seccion"] == "C":
                if k in clave_nombre(it["titulo"]):
                    hall.append({"fecha": dia, "id": it["id"], "seccion": "C", "empresa": it["titulo"], "actos": ["Anuncio o aviso legal: léelo con leer_borme"], "pdf": it["pdf"]})
            elif it["seccion"] in ("A", "B") and (not pn or pn in norm(it["titulo"])):
                pendientes.append(it)
        nuevas = sum(1 for it in pendientes if not _cache(carpeta, f"{it['id']}.xml").exists())
        if descargas + nuevas > tope_descargas and revisados:
            incompleto = True
            break
        res = await asyncio.gather(*(item(it["id"], carpeta) for it in pendientes), return_exceptions=True)
        descargas += nuevas
        for it, r in zip(pendientes, res):
            if isinstance(r, Exception):
                continue
            for e in r["entradas"]:
                if k in clave_nombre(e["nombre"]):
                    hall.append({"fecha": dia, "id": it["id"], "seccion": it["seccion"], "provincia": it["titulo"], "num": e["num"],
                                 "empresa": e["nombre"], "actos": e["actos"], "pdf": it["pdf"]})
        revisados += 1
        ultimo = dia
    return {"hallazgos": hall, "revisados": revisados, "ultimo": ultimo, "descargas": descargas, "incompleto": incompleto,
            "sin_provincia": not pn}
