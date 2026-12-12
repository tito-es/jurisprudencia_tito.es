"""Cliente de los datos abiertos del BOE (legislación consolidada y sumarios). Sin estado salvo cachés en memoria.

Fuente: https://www.boe.es/datosabiertos/api/ (API pública, sin clave). Nada de lo que devuelve se inventa:
cada texto lleva su identificador BOE, fecha de vigencia y enlace. Este módulo no escribe nada en stdout
(el servidor MCP usa stdout para el protocolo).
"""
import asyncio
import json
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime

import httpx

logging.getLogger("httpx").setLevel(logging.WARNING)  # sin trazas de cada petición
API = "https://www.boe.es/datosabiertos/api"
LEG = f"{API}/legislacion-consolidada"
UA = {"User-Agent": "jurisprudencia-local/1.0 (uso personal)"}
_sem = asyncio.Semaphore(4)  # cortesía con el BOE: pocas peticiones a la vez
_cache_indice: dict[str, tuple[float, list]] = {}
_cache_norma: dict[str, dict] = {}
_cache_alias: dict[str, dict] = {}


class BoeError(Exception):
    pass


# ---------- utilidades ----------
def norm(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s.lower()).strip()


def lst(x) -> list:
    return x if isinstance(x, list) else ([] if x in (None, "") else [x])


def fecha_iso(s: str) -> str:
    """'20261204' / '2026-12-04' / '04/12/2026' -> '2026-12-04'. '' si no se entiende."""
    s = (s or "").strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


def f8(iso: str) -> str:
    return iso.replace("-", "")


def bonita(f8s: str) -> str:
    return f"{f8s[:4]}-{f8s[4:6]}-{f8s[6:8]}" if re.fullmatch(r"\d{8}", f8s or "") else (f8s or "?")


async def _get(url: str, accept: str = "application/json", params: dict | None = None) -> httpx.Response:
    async with _sem:
        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers=UA) as c:
                return await c.get(url, headers={"Accept": accept}, params=params)
        except httpx.HTTPError as e:
            raise BoeError(f"No se pudo contactar con el BOE ({type(e).__name__}). Inténtalo de nuevo.") from e


async def _json(url: str, params: dict | None = None):
    r = await _get(url, "application/json", params)
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise BoeError(f"El BOE respondió {r.status_code} en {url}")
    try:
        return r.json()
    except ValueError as e:
        raise BoeError("Respuesta del BOE no válida (no es JSON).") from e


def _consulta(q: str, limite: int, orden: str = "") -> dict:
    cuerpo: dict = {"query": {"query_string": {"query": q}}}
    if orden == "fecha":
        cuerpo["sort"] = [{"fecha_publicacion": "desc"}]
    return {"limit": limite, "query": json.dumps(cuerpo)}


async def buscar_normas(q: str, limite: int = 10, orden: str = "") -> list[dict]:
    d = await _json(LEG, _consulta(q, limite, orden))
    return (d or {}).get("data", []) or []


# ---------- alias de normas (se resuelven SIEMPRE contra la API; aquí solo la consulta y el comienzo del título) ----------
def _num(tipo: str, n: str, kw: str) -> tuple[str, str]:
    return f'numero_oficial:"{n}" AND titulo:({kw})', f"{tipo} {n}"


ALIAS: dict[str, tuple[str, str]] = {
    "CC": ("titulo:(codigo AND civil)", "Real Decreto de 24 de julio de 1889"),
    "CCOM": ("titulo:(codigo AND comercio)", "Real Decreto de 22 de agosto de 1885"),
    "LECRIM": ("titulo:(enjuiciamiento AND criminal)", "Real Decreto de 14 de septiembre de 1882"),
    "LH": ("titulo:(hipotecaria)", "Decreto de 8 de febrero de 1946"),
    "CE": ("titulo:(constitucion AND espanola)", "Constitución Española"),
    "CP": _num("Ley Orgánica", "10/1995", "codigo AND penal"),
    "LEC": _num("Ley", "1/2000", "enjuiciamiento AND civil"),
    "LOPJ": _num("Ley Orgánica", "6/1985", "poder AND judicial"),
    "LOTC": _num("Ley Orgánica", "2/1979", "tribunal AND constitucional"),
    "LJCA": _num("Ley", "29/1998", "contencioso"),
    "LRJS": _num("Ley", "36/2011", "jurisdiccion AND social"),
    "LAU": _num("Ley", "29/1994", "arrendamientos AND urbanos"),
    "LPH": _num("Ley", "49/1960", "propiedad AND horizontal"),
    "LPAC": _num("Ley", "39/2015", "procedimiento AND administrativo"),
    "LRJSP": _num("Ley", "40/2015", "regimen AND juridico AND sector AND publico"),
    "LGT": _num("Ley", "58/2003", "general AND tributaria"),
    "LIRPF": _num("Ley", "35/2006", "renta AND personas AND fisicas"),
    "LIS": _num("Ley", "27/2014", "impuesto AND sociedades"),
    "LIVA": _num("Ley", "37/1992", "valor AND anadido"),
    "LSSI": _num("Ley", "34/2002", "sociedad AND informacion"),
    "LOPDGDD": _num("Ley Orgánica", "3/2018", "proteccion AND datos"),
    "ET": _num("Real Decreto Legislativo", "2/2015", "estatuto AND trabajadores"),
    "LSC": _num("Real Decreto Legislativo", "1/2010", "sociedades AND capital"),
    "TRLC": _num("Real Decreto Legislativo", "1/2020", "concursal"),
    "LGSS": _num("Real Decreto Legislativo", "8/2015", "seguridad AND social"),
    "LGDCU": _num("Real Decreto Legislativo", "1/2007", "consumidores AND usuarios"),
    "LISOS": _num("Real Decreto Legislativo", "5/2000", "infracciones AND sanciones AND social"),
}
ALIAS["TRLGSS"] = ALIAS["LGSS"]
ALIAS["TRLGDCU"] = ALIAS["LGDCU"]
ALIAS["LCONCURSAL"] = ALIAS["TRLC"]
NOMBRES: dict[str, str] = {
    "codigo civil": "CC", "codigo de comercio": "CCOM", "codigo penal": "CP", "constitucion espanola": "CE",
    "constitucion": "CE", "ley de enjuiciamiento civil": "LEC", "ley de enjuiciamiento criminal": "LECRIM",
    "ley organica del poder judicial": "LOPJ", "ley hipotecaria": "LH", "estatuto de los trabajadores": "ET",
    "ley de arrendamientos urbanos": "LAU", "ley de propiedad horizontal": "LPH",
    "ley general tributaria": "LGT", "ley de sociedades de capital": "LSC", "ley concursal": "TRLC",
    "ley general de la seguridad social": "LGSS", "ley de la jurisdiccion social": "LRJS",
    "ley reguladora de la jurisdiccion social": "LRJS",
}


def clave_alias(ley: str) -> str:
    """Devuelve la clave de ALIAS si 'ley' es una sigla o nombre conocido; '' si no."""
    k = re.sub(r"[.\s]", "", ley).upper()
    if k in ALIAS:
        return k
    n = norm(re.sub(r"^(?:el|la|los|las|del|de la)\s+", "", norm(ley)))
    return NOMBRES.get(n, "")


async def resolver_norma(ley: str) -> dict:
    """Devuelve la ficha de metadatos de la norma (API del BOE) o lanza BoeError con candidatas si es ambigua."""
    ley = (ley or "").strip()
    if not ley:
        raise BoeError("Indica la norma (sigla como CC o LEC, nombre, 'Ley 29/1994' o identificador BOE-A-…).")
    if re.fullmatch(r"BOE-A-\d{4}-\d+", ley, flags=re.I):
        return await _metadatos(ley.upper())
    ka = clave_alias(ley)
    if ka:
        if ka not in _cache_alias:
            q, prefijo = ALIAS[ka]
            hits = [h for h in await buscar_normas(q, 50) if norm(h["titulo"]).startswith(norm(prefijo))]
            if not hits:
                raise BoeError(f"No he podido resolver «{ley}» en el BOE (no aparece una norma que empiece por «{prefijo}»).")
            hits.sort(key=lambda h: (h.get("ambito") or {}).get("codigo") != "1")  # estatal primero
            _cache_alias[ka] = hits[0]
        return await _metadatos(_cache_alias[ka]["identificador"])
    m = re.search(r"(\d{1,4}/\d{4})", ley)
    palabras = [w for w in re.findall(r"[a-zñáéíóú]{4,}", norm(ley)) if w not in {"real", "decreto", "legislativo", "organica", "texto", "refundido"}]
    if m:
        q = f'numero_oficial:"{m[1]}"' + (f" AND titulo:({' AND '.join(palabras[:3])})" if palabras else "")
    elif palabras:
        q = "titulo:(" + " AND ".join(palabras[:5]) + ")"
    else:
        raise BoeError(f"No reconozco «{ley}» como norma. Usa una sigla (CC, LEC, ET…), 'Ley 29/1994' o BOE-A-…")
    hits = await buscar_normas(q, 50)
    if m:  # con número oficial: si se escribió el tipo (Ley, LO, RDL, RDLeg…), el tipo tiene que coincidir
        tipo = re.sub(r"[.\s]", "", norm(re.sub(r"\d.*", "", ley)))
        tipos = {"lo": "ley organica", "ley organica".replace(" ", ""): "ley organica", "rdl": "real decreto-ley",
                 "realdecretoley": "real decreto-ley", "rdleg": "real decreto legislativo", "rdlg": "real decreto legislativo",
                 "rdlegislativo": "real decreto legislativo", "realdecretolegislativo": "real decreto legislativo",
                 "rd": "real decreto", "realdecreto": "real decreto", "l": "ley", "ley": "ley"}
        t = tipos.get(tipo)
        if t:
            f = [h for h in hits if norm(h["titulo"]).startswith(f"{t} {m[1]}")]
            if not f:
                otras = "\n".join(f"  - {h['identificador']} · {h['titulo'][:120]}" for h in hits[:6])
                raise BoeError(f"No existe «{ley}» (tipo «{t}», número {m[1]}) en la legislación consolidada. "
                               f"Con ese número figura:\n{otras or '  (nada)'}")
            hits = f
    if not hits:
        raise BoeError(f"No hay legislación consolidada en el BOE que case con «{ley}».")
    est = [h for h in hits if (h.get("ambito") or {}).get("codigo") == "1"]
    cand = est or hits
    if len(cand) > 1:
        exactas = [h for h in cand if norm(h["titulo"]).rstrip(".") == norm(ley).rstrip(".")]
        if len(exactas) == 1:
            return await _metadatos(exactas[0]["identificador"])
        lista = "\n".join(f"  - {h['identificador']} · {h['titulo'][:140]}" for h in cand[:8])
        raise BoeError(f"«{ley}» es ambigua. Repite la llamada con el identificador BOE-A-… de la que quieras:\n{lista}")
    return await _metadatos(cand[0]["identificador"])


async def _metadatos(ident: str) -> dict:
    if ident in _cache_norma:
        return _cache_norma[ident]
    d = await _json(f"{LEG}/id/{ident}/metadatos")
    datos = (d or {}).get("data") or []
    if not datos:
        raise BoeError(f"{ident}: no existe en la legislación consolidada del BOE.")
    _cache_norma[ident] = datos[0]
    return datos[0]


async def indice(ident: str) -> list[dict]:
    hit = _cache_indice.get(ident)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    d = await _json(f"{LEG}/id/{ident}/texto/indice")
    bl = ((d or {}).get("data") or [{}])[0].get("bloque") or []
    if not bl:
        raise BoeError(f"{ident}: el BOE no devuelve índice de bloques (¿norma sin texto consolidado?).")
    _cache_indice[ident] = (time.time(), bl)
    return bl


# ---------- localizar el bloque de un artículo o disposición ----------
SUFIJOS = "bis|ter|quater|cuater|quinquies|sexies|septies|octies|nonies|decies|undecies|duodecies"
ORDINALES = ["primera", "segunda", "tercera", "cuarta", "quinta", "sexta", "septima", "octava", "novena", "decima",
             "undecima", "duodecima", "decimotercera", "decimocuarta", "decimoquinta", "decimosexta",
             "decimoseptima", "decimoctava", "decimonovena", "vigesima"]
TIPO_DISP = {"DA": "adicional", "DT": "transitoria", "DF": "final", "DD": "derogatoria"}


def analizar_articulo(s: str) -> dict:
    """'1.6' -> art 1 apartado 6; '92 bis'; '1.101' -> 1101; 'DT 2ª'; 'disposición adicional primera'; 'único'."""
    t = norm(s)
    t = re.sub(r"^(?:articulos?|arts?\.?)\s*", "", t).strip()
    m = re.match(r"(?:d\.?\s*([adft])\.?|disposicion(?:es)?\s+(adicional|transitoria|final|derogatoria))\s*(.*)$", t)
    if m:
        tipo = TIPO_DISP.get("D" + m[1].upper()) if m[1] else m[2]
        r = m[3].strip(" .")
        r = re.sub(r"[ªº°.]", "", r)
        if re.fullmatch(r"\d+", r) and 1 <= int(r) <= len(ORDINALES):
            r = ORDINALES[int(r) - 1]
        elif r in ("unica", "unico", ""):
            r = "unica"
        return {"tipo": "disp", "clave": f"disposicion {tipo} {r}".strip(), "apartado": ""}
    if t in ("unico", "articulo unico"):
        return {"tipo": "art", "num": "unico", "suf": "", "apartado": ""}
    m = re.match(rf"(\d{{1,3}}(?:\.\d{{3}})+|\d+)(?:\.?[ºª°])?(?:[\s.\-]*({SUFIJOS}))?(?:[\s.,]*(?:ap(?:artado)?\.?\s*)?(\d+)?)?", t)
    if not m:
        raise BoeError(f"No entiendo el artículo «{s}». Ejemplos: 1.6, 92 bis, DT 2ª, disposición adicional primera.")
    num = m[1].replace(".", "") if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", m[1]) else m[1]
    ap = m[3] or ""
    return {"tipo": "art", "num": num, "suf": (m[2] or "").replace("cuater", "quater"), "apartado": ap}


def _titulo_art(titulo: str) -> tuple[str, str] | None:
    t = norm(titulo)
    if re.match(r"art(iculos?|s?\.)?\s*unico", t):
        return ("unico", "")
    m = re.match(rf"arts?(?:iculos?)?\.?\s*(\d+)(?:\.?[ºª°])?(?:[\s.\-]*({SUFIJOS}))?\b(?!\s*(?:a|al|y|-|–)\s*\d)", t)
    return (m[1], (m[2] or "").replace("cuater", "quater")) if m else None


def _rango_art(titulo: str) -> tuple[int, int] | None:
    """'Arts 127 a 130' / 'Artículos 48 - 50' / 'Artículos 638 y 639' -> (lo, hi)."""
    m = re.match(rf"arts?(?:iculos?)?\.?\s*(\d+)(?:\s*(?:{SUFIJOS}))?\s*(?:a|al|y|-|–)\s*(\d+)", norm(titulo))
    return (int(m[1]), int(m[2])) if m else None


def localizar(bloques: list[dict], art: dict) -> dict | None:
    if art["tipo"] == "disp":
        for b in bloques:
            tt = norm(b["titulo"]).rstrip(".")
            if tt == art["clave"] or tt.startswith(art["clave"] + " ") or tt.startswith(art["clave"] + "."):
                return b
        return None
    for b in bloques:
        if _titulo_art(b["titulo"]) == (art["num"], art["suf"]):
            return b
    if art["num"].isdigit():  # bloque que agrupa varios artículos (típico de los derogados)
        n = int(art["num"])
        for b in bloques:
            r = _rango_art(b["titulo"])
            if r and r[0] <= n <= r[1]:
                return {**b, "agrupado": True}
    return None


def parecidos(bloques: list[dict], art: dict, n: int = 6) -> list[str]:
    if art["tipo"] != "art" or not art["num"].isdigit():
        return [b["titulo"] for b in bloques if "isposici" in b["titulo"]][:n]
    objetivo = int(art["num"])
    arts = [(abs(int(x[0]) - objetivo), b["titulo"]) for b in bloques if (x := _titulo_art(b["titulo"])) and x[0].isdigit()]
    return [t for _, t in sorted(arts)[:n]]


# ---------- leer un bloque y elegir su redacción vigente ----------
def _texto_hijo(e) -> str:
    return re.sub(r"\s+", " ", "".join(e.itertext())).strip()


def _version(v) -> dict:
    cuerpo, notas = [], []
    for h in v:
        if h.tag == "p":
            (notas if h.get("class") == "nota_pie" else cuerpo).append(_texto_hijo(h))
        elif h.tag == "blockquote":
            notas += [_texto_hijo(p) for p in h.iter("p")]
        elif h.tag == "table":
            cuerpo += [" | ".join(_texto_hijo(c) for c in tr) for tr in h.iter("tr")]
        else:
            t = _texto_hijo(h)
            if t:
                cuerpo.append(t)
    return {"norma": v.get("id_norma", ""), "publicada": v.get("fecha_publicacion", ""), "vigencia": v.get("fecha_vigencia", ""),
            "cuerpo": [c for c in cuerpo if c], "notas": [n for n in notas if n]}


async def leer_bloque(ident: str, bloque_id: str) -> tuple[list[dict], str]:
    """(versiones ordenadas, fecha_caducidad AAAAMMDD del bloque o '')."""
    r = await _get(f"{LEG}/id/{ident}/texto/bloque/{bloque_id}", "application/xml")
    if r.status_code != 200:
        raise BoeError(f"El BOE respondió {r.status_code} al pedir el bloque {bloque_id} de {ident}.")
    try:
        raiz = ET.fromstring(r.content)
    except ET.ParseError as e:
        raise BoeError("Respuesta del BOE no válida (XML ilegible).") from e
    vs = [_version(v) for v in raiz.iter("version")]
    if not vs:
        raise BoeError(f"El bloque {bloque_id} de {ident} no trae versiones de texto.")
    bl = raiz.find(".//bloque")
    return sorted(vs, key=lambda x: x["vigencia"]), ((bl.get("fecha_caducidad") or "") if bl is not None else "")


def elegir_version(vs: list[dict], hasta: str) -> tuple[dict | None, list[dict]]:
    """(versión vigente a la fecha 'hasta' en AAAAMMDD, versiones posteriores aún no vigentes)."""
    vig = [v for v in vs if v["vigencia"] <= hasta]
    return (vig[-1] if vig else None), [v for v in vs if v["vigencia"] > hasta]


def _derogado(v: dict) -> bool:
    return any(re.match(r"\(?\s*(derogad[oa]s?|sin contenido|suprimid[oa]s?)\b", norm(c)) for c in v["cuerpo"][:3]) or \
        (len(v["cuerpo"]) <= 2 and any("derogad" in norm(c) for c in v["cuerpo"]))


async def articulo(ley: str, articulo_s: str, fecha: str = "") -> dict:
    """Resultado estructurado: estado 'ok' | 'no_existe' | 'no_vigente_a_fecha'; lanza BoeError si falla la norma/BOE."""
    objetivo = fecha_iso(fecha) if fecha else date.today().isoformat()
    if not objetivo:
        raise BoeError("Fecha no válida. Usa AAAA-MM-DD o DD/MM/AAAA.")
    art = analizar_articulo(articulo_s)
    meta = await resolver_norma(ley)
    ident = meta["identificador"]
    bloques = await indice(ident)
    b = localizar(bloques, art)
    res = {"meta": meta, "art": art, "objetivo": objetivo, "bloque": b}
    if not b:
        return {**res, "estado": "no_existe", "parecidos": parecidos(bloques, art),
                "total": sum(1 for x in bloques if _titulo_art(x["titulo"]))}
    vs, cad = await leer_bloque(ident, b["id"])
    res["caducado_el"] = ""
    if cad and cad <= f8(objetivo):
        # el bloque propio del artículo dejó de estar en vigor (p. ej. derogado): lo recoge un bloque agrupado
        res["caducado_el"] = cad
        n = int(art["num"]) if art.get("tipo") == "art" and art["num"].isdigit() else None
        grupo = next((x for x in bloques if n is not None and (r := _rango_art(x["titulo"])) and r[0] <= n <= r[1]), None)
        if not grupo:
            return {**res, "estado": "caducado", "version": None, "versiones": vs, "futuras": []}
        res["bloque"] = b = {**grupo, "agrupado": True}
        vs, _ = await leer_bloque(ident, grupo["id"])
    vig, futuras = elegir_version(vs, f8(objetivo))
    res.update(versiones=vs, futuras=futuras)
    if not vig:
        return {**res, "estado": "no_vigente_a_fecha", "version": None}
    return {**res, "estado": "ok", "version": vig, "derogado": _derogado(vig)}


def url_bloque(ident: str, bloque_id: str) -> str:
    return f"https://www.boe.es/buscar/act.php?id={ident}#{bloque_id}"


def avisos_norma(meta: dict) -> list[str]:
    av = []
    if meta.get("estatus_derogacion") == "S":
        av.append(f"LA NORMA CONSTA COMO DEROGADA (fecha de derogación: {bonita(meta.get('fecha_derogacion', ''))})")
    if meta.get("vigencia_agotada") == "S":
        av.append("Vigencia agotada (norma que ya ha cumplido su efecto)")
    if meta.get("estatus_anulacion") == "S":
        av.append("Anulada judicialmente en todo o en parte")
    ec = (meta.get("estado_consolidacion") or {})
    if str(ec.get("codigo", "3")) != "3":
        av.append(f"Consolidación «{ec.get('texto', '?')}»: puede faltar alguna reforma reciente en el texto")
    return av


def formatear_articulo(r: dict, max_chars: int = 12000, con_historial: bool = True) -> str:
    m = r["meta"]
    ident = m["identificador"]
    cab = f"[{m['titulo'].rstrip('.')} · {ident} · actualizada en el BOE: {bonita(m.get('fecha_actualizacion', '')[:8])}]"
    av = avisos_norma(m)
    avt = ("\n⚠ " + "\n⚠ ".join(av)) if av else ""
    if r["estado"] == "no_existe":
        pc = "; ".join(r["parecidos"])
        return (f"{cab}{avt}\nNO EXISTE el artículo/disposición «{r['art'].get('num') or r['art'].get('clave')}» en el texto consolidado "
                f"(la norma tiene {r['total']} artículos). Más cercanos: {pc}.")
    b = r["bloque"]
    v = r.get("version")
    enlace = url_bloque(ident, b["id"])
    if r["estado"] == "caducado":
        return (f"{cab}{avt}\n{b['titulo']}: su bloque caducó el {bonita(r['caducado_el'])} y no he localizado un bloque agrupado que lo recoja. "
                f"No lo des por vigente; comprueba en {enlace}.")
    if not v:
        primera = bonita(r["versiones"][0]["vigencia"])
        return f"{cab}{avt}\n{b['titulo']}: a {r['objetivo']} AÚN NO EXISTÍA; su primera redacción entra en vigor el {primera}.\n{enlace}"
    texto = "\n".join(v["cuerpo"])
    ap = r["art"].get("apartado", "")
    extracto = ""
    if ap:
        for p in v["cuerpo"]:
            if re.match(rf"\s*{ap}[.)]\s", p):
                extracto = f"\nApartado {ap} (extracto literal): {p}"
                break
        else:
            extracto = f"\nApartado {ap}: no he encontrado un párrafo numerado «{ap}.» en este artículo; léelo entero."
    if len(texto) > max_chars:
        texto = texto[:max_chars] + f"\n[… recortado: {len(texto)} caracteres. Repite con max_chars={len(texto) + 100} o abre {enlace}]"
    estado = "⚠ El artículo figura DEROGADO / sin contenido en la redacción vigente.\n" if r.get("derogado") else ""
    if b.get("agrupado"):
        estado += (f"(El bloque propio del artículo caducó el {bonita(r['caducado_el'])}; el BOE lo recoge ahora dentro del bloque agrupado "
                   f"«{b['titulo']}»: lee el texto para ver qué dice de este artículo.)\n") if r.get("caducado_el") else \
                  f"(El BOE lo recoge dentro del bloque agrupado «{b['titulo']}»; lee el texto para ver qué dice de este artículo.)\n"
    dada = f"{v['norma']} (publicada {bonita(v['publicada'])})" if v["norma"] else "?"
    out = [f"{cab}{avt}", f"{b['titulo']} — redacción vigente a {r['objetivo']}: en vigor desde {bonita(v['vigencia'])}, "
           f"dada por {dada}.", estado + "Texto (literal del BOE):", texto + extracto]
    if v["notas"]:
        out.append("Notas del BOE: " + " / ".join(v["notas"][:4]))
    if r.get("futuras"):
        out.append(("⚠ HAY REDACCIÓN POSTERIOR a la fecha consultada (puede estar ya vigente hoy): " if str(r["objetivo"])[:10] != __import__("datetime").date.today().isoformat() else "⚠ HAY REDACCIÓN FUTURA aún no vigente: ") + "; ".join(
            f"desde {bonita(x['vigencia'])} (norma {x['norma']})" for x in r["futuras"]))
    if con_historial:
        out.append("Versiones consolidadas: " + " → ".join(f"{bonita(x['vigencia'])} ({x['norma']})" for x in r["versiones"]))
    out.append(f"Fuente: {enlace}")
    return "\n".join(out)


# ---------- sumarios y lectura de disposiciones ----------
async def sumario(fecha: str) -> dict | None:
    iso = fecha_iso(fecha)
    if not iso:
        raise BoeError("Fecha no válida. Usa AAAA-MM-DD o DD/MM/AAAA.")
    d = await _json(f"{API}/boe/sumario/{f8(iso)}")
    return (d or {}).get("data", {}).get("sumario") if d else None


def items_sumario(s: dict) -> list[dict]:
    """Aplana el sumario en dicts: seccion, departamento, epigrafe, identificador, titulo, url_html, url_pdf.
    Recorre cualquier anidamiento (en la sección V el BOE cuelga los ítems de departamento/texto)."""
    out = []

    def rec(o, sec, dep, ep):
        if isinstance(o, list):
            for x in o:
                rec(x, sec, dep, ep)
        elif isinstance(o, dict):
            if "identificador" in o and "titulo" in o:
                pdf = o.get("url_pdf")
                out.append({"seccion": sec, "departamento": dep, "epigrafe": ep, "identificador": o["identificador"],
                            "titulo": o["titulo"], "url_html": o.get("url_html", ""),
                            "url_pdf": pdf.get("texto", "") if isinstance(pdf, dict) else (pdf or "")})
                return
            if "item" in o and "nombre" in o and "departamento" not in o and "epigrafe" not in o and dep:
                ep = o["nombre"]
            elif "epigrafe" in o and "nombre" in o and dep:
                pass
            for k, v in o.items():
                if k == "departamento":
                    for d in lst(v):
                        rec(d, sec, d.get("nombre", ""), "")
                elif k == "epigrafe":
                    for e in lst(v):
                        rec(e, sec, dep, e.get("nombre", ""))
                elif isinstance(v, (list, dict)):
                    rec(v, sec, dep, ep)

    for dia in lst(s.get("diario")):
        for sec in lst(dia.get("seccion")):
            rec({k: v for k, v in sec.items() if k in ("departamento", "item", "epigrafe", "texto")},
                f"{sec.get('codigo', '')} {sec.get('nombre', '')}".strip(), "", "")
    return out


async def disposicion(ident: str) -> dict:
    """Metadatos y texto de una disposición publicada (xml.php del BOE). ident: BOE-A-…, BOE-B-…, BOE-S-…, BOE-T-…"""
    if not re.fullmatch(r"BOE-[ABST]-\d{4}-\d+", ident, flags=re.I):
        raise BoeError("Identificador no válido. Formato: BOE-A-2026-25476.")
    r = await _get(f"https://www.boe.es/diario_boe/xml.php?id={ident.upper()}", "application/xml")
    if r.status_code != 200:
        raise BoeError(f"El BOE respondió {r.status_code} para {ident}. ¿Existe ese identificador?")
    try:
        raiz = ET.fromstring(r.content)
    except ET.ParseError as e:
        raise BoeError("Respuesta del BOE no válida (XML ilegible).") from e
    g = lambda ruta: (raiz.findtext(ruta) or "").strip()
    if not g("metadatos/titulo"):
        raise BoeError(f"{ident}: el BOE no tiene ninguna disposición con ese identificador (o no tiene ficha XML).")
    texto = raiz.find("texto")
    parrafos = [_texto_hijo(p) for p in texto.iter() if p.tag in ("p", "table") and _texto_hijo(p)] if texto is not None else []
    return {"id": ident.upper(), "titulo": g("metadatos/titulo"), "rango": g("metadatos/rango"), "departamento": g("metadatos/departamento"),
            "publicacion": g("metadatos/fecha_publicacion"), "disposicion": g("metadatos/fecha_disposicion"),
            "numero_oficial": g("metadatos/numero_oficial"), "derogacion": g("metadatos/estatus_derogacion"),
            "url_pdf": g("metadatos/url_pdf"), "url": f"https://www.boe.es/diario_boe/txt.php?id={ident.upper()}",
            "texto": "\n\n".join(parrafos)}


# ---------- extracción de citas para verificar_escrito ----------
_LEY_NUM = r"(?:Ley\s+Org[áa]nica|L\.?\s?O\.?|Real\s+Decreto\s+Legislativo|RDLeg|R\.?\s?D\.?\s?Leg\.?|Real\s+Decreto-ley|RDL|R\.?\s?D\.?-?L\.?|Real\s+Decreto|RD|Ley|L)\s*(?:n[.º°]*\s*)?\d{1,4}/\d{4}"
_SIGLAS = "|".join(sorted((re.escape(k) for k in list(ALIAS) if k not in ("LCONCURSAL",)), key=len, reverse=True))
_NOMBRES_RE = "|".join(sorted((re.escape(k) for k in NOMBRES), key=len, reverse=True))
_PREF = r"(?:(?:del?|de\s+la|de\s+los|de\s+las|en|el|la)\s+)?"
_REF_SIGLA = re.compile(rf"{_PREF}(?P<ley>{_LEY_NUM}|(?-i:\b(?:{_SIGLAS})\b))", re.I)
_CALIF = r"(?!\s+(?:militar|foral|especial|de\s+\d{4}|de\s+(?:cataluna|catalunya|aragon|navarra|galicia|baleares|las\s+islas|la\s+comunidad|valencia|euskadi|andalucia)))"
_REF_NOMBRE = re.compile(rf"^{_PREF}(?P<ley>{_NOMBRES_RE})\b{_CALIF}")


def ley_en(cola: str) -> str:
    """Norma citada al comienzo de 'cola' ('' si no hay)."""
    cola = cola.lstrip(" ,;")
    m = _REF_SIGLA.match(cola)
    if m:
        return m["ley"]
    m = _REF_NOMBRE.match(norm(cola))
    return m["ley"] if m else ""


_ART = re.compile(r"\b(?:arts?\.?|art[ií]culos?)\s*(?P<nums>(?:\d[\w.º°ª\-]*(?:\s*(?:bis|ter|quater))?)(?:\s*(?:,|y|e|o|;)\s*(?:apartados?\s+\d+\s+(?:de|del)\s+)?(?:\d[\w.º°ª\-]*(?:\s*(?:bis|ter|quater))?))*)", re.I)
_DISP = re.compile(r"\b(?P<d>disposici[oó]n\s+(?:adicional|transitoria|final|derogatoria)\s+(?:\d+[ªº]?|[a-zñáéíóú]+)|(?-i:D\.?[ADFT])\.?\s?\d+[ªº]?)", re.I)


def extraer_citas_articulos(texto: str, tope: int = 60) -> list[dict]:
    """Cada cita: {'literal', 'ley_texto' ('' si no se identifica), 'articulo'}. No expande rangos ('arts. 1 a 5')."""
    out, vistos = [], set()
    for m in _ART.finditer(texto):
        fin, extra = m.end(), []
        rr = re.match(r"\s*(?:a|al)\s+(?:art(?:s?\.|[ií]culos?)\s*)?(\d[\w.º°ª\-]*)", texto[fin: fin + 40])
        if rr:  # rango «arts. 1 a 5»: no se expande, se comprueban los extremos
            extra, fin = [rr[1]], fin + rr.end()
        cola = texto[fin: fin + 90]
        ley = ley_en(cola) if cola.strip() else ""
        nums = re.split(r"\s*(?:,|;|\by\b|\be\b|\bo\b)\s*", re.sub(r"\bapartados?\s+\d+\s+(?:de|del)\s+", "", m["nums"], flags=re.I))
        nums += extra
        for n in nums:
            n = n.strip(" .")
            if not n or not re.match(r"\d", n):
                continue
            clave = (norm(ley), norm(n))
            if clave in vistos:
                continue
            vistos.add(clave)
            out.append({"literal": f"art. {n}" + (f" {clave_alias(ley) or ley}" if ley else ""), "ley_texto": ley.strip(), "articulo": n,
                        "rango": bool(extra)})
            if len(out) >= tope:
                return out
    for m in _DISP.finditer(texto):  # disposiciones: «DT 2ª LAU», «disposición adicional primera de la LEC»
        ley = ley_en(texto[m.end(): m.end() + 90])
        clave = (norm(ley), norm(m["d"]))
        if clave in vistos or len(out) >= tope:
            continue
        vistos.add(clave)
        out.append({"literal": f"{m['d']}" + (f" {clave_alias(ley) or ley}" if ley else ""), "ley_texto": ley.strip(), "articulo": m["d"], "rango": False})
    return out


_CASO = re.compile(r"\b(?P<ecli>ECLI:ES:[A-Z]+:\d{4}:\d+[A-Z]?)|\b(?P<sig>(?:STS|ATS|STC|ATC|SAN|AAN|STSJ|SAP|AAP|SJM|SJPI|SJCA|SJS)[A-Z]{0,3})(?P<prov>\s+[A-Z]{1,3}\b)?\s*(?:n[.º°]*\s*)?(?P<num>\d{1,5}/\d{4})", re.I)


def extraer_citas_sentencias(texto: str, tope: int = 60) -> list[dict]:
    out, vistos = [], set()
    for m in _CASO.finditer(texto):
        ref = m["ecli"] or f"{m['sig'].upper()}{(m['prov'] or '').upper()} {m['num']}"
        if ref.upper() in vistos:
            continue
        vistos.add(ref.upper())
        out.append({"ref": ref, "tipo": "ecli" if m["ecli"] else "resolucion"})
        if len(out) >= tope:
            break
    return out
