"""Tribunal Constitucional (HJ) y Tribunal de Justicia de la UE (EUR-Lex/CELLAR). Sin captcha en ninguno.

- TC: buscador público https://hj.tribunalconstitucional.es (formulario con JavaScript -> Playwright para listar;
  la resolución completa se baja con una petición normal a /es/Resolucion/Show/<id>).
- TJUE: la búsqueda va por el SPARQL público de la Oficina de Publicaciones (solo TÍTULO/resumen, no texto íntegro);
  el texto íntegro sale de EUR-Lex por número CELEX.
Nada se escribe por stdout. Se guarda una copia local de cada resolución leída (carpeta 'otras/' del archivo).
"""
import html as _html
import json
import re
import unicodedata
from pathlib import Path

import httpx

TC_BASE = "https://hj.tribunalconstitucional.es"
SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"
EURLEX = "https://eur-lex.europa.eu/legal-content/ES/TXT/HTML/"
UA = {"User-Agent": "Mozilla/5.0 (jurisprudencia-local, uso personal)"}


class FuenteError(Exception):
    pass


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    return re.sub(r"\s+", " ", "".join(c for c in s if unicodedata.category(c) != "Mn").lower()).strip()


def _limpia(h: str) -> str:
    h = re.sub(r"<(script|style)\b.*?</\1>", "", h, flags=re.S | re.I)
    h = re.sub(r"</(p|div|h\d|li|tr|table|blockquote)>|<br\s*/?>", "\n", h, flags=re.I)
    t = _html.unescape(re.sub(r"<[^>]+>", "", h)).replace("\xa0", " ")
    t = "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines())
    return re.sub(r"\n{3,}", "\n\n", t).strip()


# ---------- caché local ----------
def _cache_get(carpeta: Path, clave: str) -> str | None:
    f = carpeta / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', clave)}.md"
    return f.read_text("utf-8") if f.exists() else None


def _cache_put(carpeta: Path, clave: str, texto: str) -> None:
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', clave)}.md").write_text(texto, "utf-8")


# ---------- Tribunal Constitucional ----------
_JS_TC = """(n)=>[...document.querySelectorAll('#resolution-list li')].slice(0,n).map(li=>{
  const a=li.querySelector('a.resolucion-item'); if(!a) return null;
  const info=[...li.querySelectorAll('.resolucion-extra_info-container tr')].map(tr=>tr.innerText.replace(/\\s+/g,' ').trim()).filter(Boolean);
  return {titulo:a.innerText.trim(), href:a.getAttribute('href'), info:info.slice(0,6)};}).filter(Boolean)"""


async def tc_buscar(texto: str = "", tipo: str = "", numero: str = "", anyo: str = "", desde: str = "", hasta: str = "",
                    donde: str = "3", n: int = 10) -> tuple[int | None, list[dict]]:
    """(total, resultados). tipo: SENTENCIA|AUTO|DECLARACION|'' (todos). donde: 0 todo el texto, 3 fundamentos, 4 fallo…"""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True)
        try:
            pg = await b.new_page()
            await pg.goto(f"{TC_BASE}/es/Busqueda/Index", wait_until="networkidle", timeout=60000)
            if tipo:
                for t in ("SENTENCIA", "AUTO", "DECLARACION"):
                    await pg.set_checked(f"input[name=TIPO_RESOLUCION][value={t}]", t == tipo.upper())
            if numero:
                await pg.fill("#numero-resolucion", str(numero))
            if anyo:
                await pg.fill("#annio-resolucion", str(anyo))
            if desde:
                await pg.fill("#date-from", desde)
            if hasta:
                await pg.fill("#date-to", hasta)
            if texto:
                await pg.select_option("#TIPO_BUSQUEDA_LIBRE", donde)
                await pg.fill("#BUSQUEDA_LIBRE", texto)
            await pg.locator(".buttonSearchPpal").locator("visible=true").first.click()
            await pg.wait_for_load_state("networkidle")
            await pg.wait_for_timeout(1200)
            cuerpo = await pg.inner_text("body")
            if "No se ha encontrado" in cuerpo or await pg.query_selector("#resolution-list") is None:
                return 0, []
            m = re.search(r"Se han? encontrado ([\d.]+) resultado", cuerpo)
            items = await pg.evaluate(_JS_TC, max(1, min(n, 30)))
            return (int(m[1].replace(".", "")) if m else None), items
        finally:
            await b.close()


def tc_tipo_num(ref: str) -> tuple[str, str, str] | None:
    """'STC 31/2010', 'ATC 107/2022', 'sentencia 31/2010', 'ECLI:ES:TC:2010:31' -> (tipo, numero, año)."""
    r = ref.strip()
    m = re.match(r"ECLI:ES:TC[A-Z]*:(\d{4}):(\d+)(A?)$", r, flags=re.I)
    if m:
        return ("AUTO" if m[3] else "SENTENCIA"), m[2], m[1]
    m = re.match(r"(?i)\s*(STC|ATC|DTC|sentencia|auto|declaraci[oó]n)(?:\s+del?\s+tc|\s+tc)?\s*(?:n[.º°]*\s*)?(\d{1,4})\s*/\s*(\d{4})\s*$", r)
    if m:
        k = m[1].lower()
        return ("SENTENCIA" if k in ("stc", "sentencia") else "AUTO" if k in ("atc", "auto") else "DECLARACION"), m[2], m[3]
    return None


async def tc_leer(ref: str, carpeta: Path) -> dict:
    """ref: id numérico de HJ, URL de Resolucion/Show/<id>, 'STC 31/2010' o ECLI. Devuelve {id,titulo,ecli,texto,url}."""
    ident = ""
    m = re.search(r"/Resolucion/Show/(\d+)", ref) or re.fullmatch(r"(\d{1,6})", ref.strip())
    if m:
        ident = m[1]
    else:
        tnum = tc_tipo_num(ref)
        if not tnum:
            raise FuenteError("Referencia no válida. Usa 'STC 31/2010', 'ATC 107/2022', un ECLI:ES:TC:… o la URL de HJ.")
        tipo, num, anyo = tnum
        _, items = await tc_buscar(tipo=tipo, numero=num, anyo=anyo, n=10)
        etq = {"SENTENCIA": "SENTENCIA", "AUTO": "AUTO", "DECLARACION": "DECLARACI"}[tipo]
        hit = [i for i in items if re.search(rf"{etq}\w* {int(num)}/{anyo}\b", i["titulo"], flags=re.I)]
        if not hit:
            raise FuenteError(f"El TC no devuelve {tipo.lower()} {num}/{anyo} en HJ (¿número o año incorrectos?).")
        ident = re.search(r"/Show/(\d+)", hit[0]["href"])[1]
    cache = _cache_get(carpeta, f"TC_{ident}")
    if cache:
        cab, _, texto = cache.partition("\n---\n")
        d = json.loads(cab)
        return {**d, "texto": texto, "local": True}
    url = f"{TC_BASE}/es/Resolucion/Show/{ident}"
    try:
        async with httpx.AsyncClient(timeout=90, follow_redirects=True, headers=UA) as c:
            r = await c.get(url)
    except httpx.HTTPError as e:
        raise FuenteError(f"No se pudo contactar con el TC ({type(e).__name__}).") from e
    if r.status_code != 200:
        raise FuenteError(f"El TC respondió {r.status_code} para {url}.")
    h = r.text
    i = h.find('id="complete_resolucion"')
    if i < 0:
        raise FuenteError("No localizo el texto de la resolución en la página del TC (¿cambió el formato?).")
    fines = [k for k in (h.find(m, i + 30) for m in ('id="extractos"', 'id="indices"', 'id="descriptores"')) if k > 0]
    texto = _limpia(h[i: min(fines)] if fines else h[i:])
    texto = re.sub(r'^id="complete_resolucion"[^\n]*\n', "", texto).strip()
    ecli = (re.search(r"ECLI:ES:TC[A-Z]*:\d{4}:\d+A?", h) or [""])[0]
    primera = texto.split("\n", 1)[0][:300]
    mt = re.search(r"<title>[^<]*Resoluci[^<:]*:\s*([^<]+)</title>", h)
    d = {"id": ident, "titulo": _html.unescape(mt[1]).strip() if mt else primera[:160], "ecli": ecli, "url": url}
    _cache_put(carpeta, f"TC_{ident}", json.dumps(d, ensure_ascii=False) + "\n---\n" + texto)
    return {**d, "texto": texto, "local": False}


# ---------- TJUE ----------
async def _sparql(q: str) -> list[dict]:
    try:
        async with httpx.AsyncClient(timeout=90, headers={**UA, "Accept": "application/sparql-results+json"}) as c:
            r = await c.get(SPARQL, params={"query": q})
    except httpx.HTTPError as e:
        raise FuenteError(f"No se pudo contactar con la Oficina de Publicaciones de la UE ({type(e).__name__}).") from e
    if r.status_code != 200:
        raise FuenteError(f"El SPARQL de la UE respondió {r.status_code}.")
    return [{k: v["value"] for k, v in b.items()} for b in r.json()["results"]["bindings"]]


TIPOS_CELEX = {"sentencia": "CJ|TJ|FJ", "auto": "CO|TO|FO", "conclusiones": "CC", "todos": "CJ|TJ|FJ|CO|TO|FO|CC|CA"}


async def tjue_buscar(texto: str, tipo: str = "sentencia", desde: str = "", hasta: str = "", n: int = 10) -> list[dict]:
    """Busca por palabras del TÍTULO/resumen oficial (todas deben aparecer). desde/hasta: AAAA-MM-DD."""
    palabras = [w for w in re.findall(r"[\wáéíóúñü\-/.]+", _norm(texto)) if len(w) >= 3][:6]
    tild = {"a": "[aá]", "e": "[eé]", "i": "[ií]", "o": "[oó]", "u": "[uúü]", "n": "[nñ]"}
    patron = lambda w: "".join(tild.get(ch, re.escape(ch).replace("\\", "\\\\")) for ch in w)
    if not palabras:
        raise FuenteError("Indica palabras del título (p. ej. 'Google Spain', 'cláusulas abusivas hipoteca').")
    k = TIPOS_CELEX.get(tipo.lower(), TIPOS_CELEX["sentencia"])
    filtros = " ".join(f'FILTER(REGEX(LCASE(STR(?t)),"{patron(w).replace(chr(34), "")}"))' for w in palabras)
    fechas = (f'FILTER(?d >= "{desde}"^^xsd:date) ' if desde else "") + (f'FILTER(?d <= "{hasta}"^^xsd:date)' if hasta else "")
    q = f"""PREFIX cdm:<http://publications.europa.eu/ontology/cdm#> PREFIX xsd:<http://www.w3.org/2001/XMLSchema#>
SELECT ?c ?d ?t (SAMPLE(?ecli) AS ?e) WHERE {{
 ?w cdm:resource_legal_id_celex ?c . ?w cdm:work_date_document ?d .
 ?x cdm:expression_belongs_to_work ?w . ?x cdm:expression_title ?t .
 ?x cdm:expression_uses_language <http://publications.europa.eu/resource/authority/language/SPA> .
 OPTIONAL {{ ?w cdm:case-law_ecli ?ecli }}
 FILTER(REGEX(STR(?c),"^6[0-9]{{4}}({k})[0-9]{{4}}$")) {filtros} {fechas}
}} GROUP BY ?c ?d ?t ORDER BY DESC(?d) LIMIT {max(1, min(n, 30))}"""
    return await _sparql(q)


def celex_de(ref: str) -> str:
    """CELEX, 'C-131/12' (TJ), 'T-123/19' (TG) -> CELEX de la sentencia (62012CJ0131). Lanza FuenteError si no se entiende."""
    r = ref.strip().upper().replace("‑", "-")
    if re.fullmatch(r"[1-9]\d{4}[A-Z]{1,2}\d{4}(?:\(\d+\))?", r):
        return r
    m = re.fullmatch(r"(?:ASUNTO\s+)?([CT])\s*[-–]\s*(\d{1,4})\s*/\s*(\d{2,4})", r)
    if m:
        a = m[3] if len(m[3]) == 4 else (("19" if int(m[3]) > 60 else "20") + m[3])
        return f"6{a}{'CJ' if m[1] == 'C' else 'TJ'}{int(m[2]):04d}"
    raise FuenteError("Referencia no válida. Usa un CELEX (62012CJ0131), un número de asunto (C-131/12, T-123/19) o un ECLI:EU:C:….")


async def ecli_a_celex(ecli: str) -> str:
    rows = await _sparql(f"""PREFIX cdm:<http://publications.europa.eu/ontology/cdm#>
SELECT ?c WHERE {{ ?w cdm:case-law_ecli "{ecli.strip()}"^^<http://www.w3.org/2001/XMLSchema#string> . ?w cdm:resource_legal_id_celex ?c }} LIMIT 1""")
    if not rows:
        raise FuenteError(f"No encuentro {ecli} en el registro de la UE.")
    return rows[0]["c"]


async def tjue_leer(ref: str, carpeta: Path) -> dict:
    r = ref.strip()
    celex = await ecli_a_celex(r) if r.upper().startswith("ECLI:EU") else celex_de(r)
    cache = _cache_get(carpeta, f"UE_{celex}")
    if cache:
        return {"celex": celex, "texto": cache, "url": f"{EURLEX}?uri=CELEX:{celex}", "local": True}
    url = f"{EURLEX}?uri=CELEX:{celex}"
    try:
        async with httpx.AsyncClient(timeout=90, follow_redirects=True, headers=UA) as c:
            resp = await c.get(url)
    except httpx.HTTPError as e:
        raise FuenteError(f"No se pudo contactar con EUR-Lex ({type(e).__name__}).") from e
    if resp.status_code != 200 or len(resp.text) < 3000:
        raise FuenteError(f"EUR-Lex no devuelve texto en español para {celex} (¿CELEX incorrecto? Para autos/conclusiones el CELEX cambia: …CO…/…CC…).")
    t = _limpia(resp.text)
    if not re.search(r"(?i)sentencia|auto|conclusiones|asunto", t[:4000]):
        raise FuenteError(f"La página de {celex} no parece una resolución (puede no existir en español).")
    _cache_put(carpeta, f"UE_{celex}", t)
    return {"celex": celex, "texto": t, "url": url, "local": False}
