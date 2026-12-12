"""DGT (Dirección General de Tributos): buscador público de consultas tributarias (PETETE).

Solo LISTADO: número, hechos y cuestión planteada. El texto completo (/consultas/do/document) responde 401
(requiere autenticación HTTP) y NO se intenta sortear. Se usa el mismo GET que la propia web.
Nada se escribe por stdout.
"""
import html
import re
from datetime import datetime

import httpx

BASE = "https://petete.tributos.hacienda.gob.es/consultas/"
UA = {"User-Agent": "jurisprudencia-local/1.0 (uso personal)"}
POR_PAGINA = 20


class DgtError(Exception):
    pass


def _fecha(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%d/%m/%Y")
        except ValueError:
            pass
    raise DgtError(f"Fecha no válida: «{s}». Usa AAAA-MM-DD.")


def _txt(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def enlace(num: str) -> str:
    return f"{BASE}?num_consulta={num}"


def _parse(h: str) -> dict:
    tot = re.search(r'updateNumResults\("\d+",\s*"(\d+)"\)', h)
    items = []
    for td in re.finditer(r'<td id="doc_(\d+)".*?</td>', h, flags=re.S):
        b = td.group(0)
        g = lambda cls: _txt((re.search(rf'class="{cls}">(.*?)</span>', b, flags=re.S) or [None, ""])[1])
        num = g("NUM-CONSULTA")
        items.append({"num": num, "hechos": g("DESCRIPCION-HECHOS"), "cuestion": g("CUESTION-PLANTEADA"), "url": enlace(num)})
    return {"total": int(tot.group(1)) if tot else 0, "items": items}


async def buscar(texto: str = "", normativa: str = "", cuestion: str = "", hechos: str = "", num: str = "",
                 desde: str = "", hasta: str = "", tipo: str = "vinculantes", pagina: int = 1, recientes: bool = True) -> dict:
    """tipo: 'vinculantes' (V....) o 'generales'. Devuelve {'total','items','pagina','paginas'}."""
    if tipo not in ("vinculantes", "generales"):
        raise DgtError("tipo debe ser 'vinculantes' o 'generales'.")
    if not any([texto.strip(), normativa.strip(), cuestion.strip(), hechos.strip(), num.strip(), desde, hasta]):
        raise DgtError("Indica al menos un criterio de búsqueda.")
    d, h = _fecha(desde), _fecha(hasta)
    if d and not h:
        h = datetime.now().strftime("%d/%m/%Y")
    if h and not d:
        d = "01/01/1997"
    p = [("type2" if tipo == "vinculantes" else "type1", "on")]
    campos = [("NUM-CONSULTA", num), ("FECHA-SALIDA", f"{d}..{h}" if d else ""), ("NORMATIVA", normativa),
              ("CUESTION-PLANTEADA", cuestion), ("DESCRIPCION-HECHOS", hechos), ("FreeText", texto)]
    for i, (nombre, valor) in enumerate(campos, 1):
        p += [(f"NMCMP_{i}", nombre), (f"VLCMP_{i}", valor.strip()), (f"OPCMP_{i}", ".Y")]
    p += [("cmpOrder", "NUM-CONSULTA"), ("dirOrder", "1" if recientes else "0"),
          ("tab", "2" if tipo == "vinculantes" else "1"), ("page", str(max(1, pagina)))]
    try:
        async with httpx.AsyncClient(timeout=120, follow_redirects=True, headers=UA) as c:
            await c.get(BASE)  # sesión
            r = await c.get(BASE + "do/search", params=p)
    except httpx.HTTPError as e:
        raise DgtError(f"No se pudo contactar con PETETE ({type(e).__name__}).") from e
    if r.status_code == 408:
        raise DgtError("La consulta tarda demasiado: acota con fechas o más criterios.")
    if r.status_code == 400:
        raise DgtError("Sintaxis no válida o solo palabras vacías.")
    if r.status_code != 200:
        raise DgtError(f"PETETE respondió {r.status_code}.")
    res = _parse(r.text)
    res["pagina"] = max(1, pagina)
    res["paginas"] = (res["total"] + POR_PAGINA - 1) // POR_PAGINA
    return res
