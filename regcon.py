"""REGCON (Registro de Convenios Colectivos, Ministerio de Trabajo): consulta pública, solo LISTADO.

Fuente: https://expinterweb.mites.gob.es/regcon/pub/consultaPublicaEstatal (sin captcha). Se envía el mismo formulario
que la web y se pagina con GET ?pagina=N dentro de la misma sesión. NO se abre el detalle de los trámites (incluye datos
personales de quien los registró) ni se descargan documentos. La búsqueda en textos de la web devuelve vacío fuera del
navegador y no se fuerza. Nada se escribe por stdout.
"""
import html
import re
from datetime import datetime

import httpx

BASE = "https://expinterweb.mites.gob.es/regcon/pub/consultaPublicaEstatal"
UA = {"User-Agent": "jurisprudencia-local/1.0 (uso personal)"}
POR_PAGINA = 15
NATURALEZA = {"convenio": "1", "adhesion": "2", "laudo": "3", "mediacion": "4", "fin_huelga": "5", "extension": "6",
              "acuerdo_marco": "8", "sectorial": "9", "interprofesional": "13", "plan_igualdad": "15", "inaplicacion": "18"}
VIGENCIA = {"no_denunciado": "1", "denunciado": "2", "derogado": "4", "anulado": "6", "plan_vigente": "8", "plan_finalizado": "7"}


class RegconError(Exception):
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
    raise RegconError(f"Fecha no válida: «{s}». Usa AAAA-MM-DD.")


def _t(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _parse(h: str) -> dict:
    m = re.search(r"Resultados\s*(\d+)\s*-\s*(\d+)\s*de\s*(\d+)", _t(h))
    if "No se ha encontrado ningún acuerdo" in h:
        return {"total": 0, "items": []}
    items = []
    cuerpo = h[h.find("<tbody"):] if "<tbody" in h else h
    for tr in re.findall(r"<tr>(.*?)</tr>", cuerpo, flags=re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)
        if len(tds) >= 7:
            c = [_t(x) for x in tds[:7]]
            if re.fullmatch(r"\d{10,16}", c[0]):
                items.append({"codigo": c[0], "denominacion": c[1], "tramite": c[2], "autoridad": c[3],
                              "inscripcion": c[4], "vigencia_desde": c[5], "vigencia_hasta": c[6]})
    return {"total": int(m.group(3)) if m else len(items), "items": items}


async def buscar(denominacion: str = "", codigo: str = "", todas_palabras: bool = True, naturaleza: str = "",
                 vigencia: str = "", desde: str = "", hasta: str = "", pagina: int = 1) -> dict:
    if not any([denominacion.strip(), codigo.strip(), naturaleza, vigencia, desde, hasta]):
        raise RegconError("Indica al menos un criterio (denominación, código, tipo, vigencia o fechas).")
    for v, d, nom in ((naturaleza, NATURALEZA, "naturaleza"), (vigencia, VIGENCIA, "vigencia")):
        if v and v not in d:
            raise RegconError(f"{nom} no válida. Opciones: {', '.join(d)}.")
    f = [("_esNuevaBusqueda", "1"), ("denominacion", denominacion.strip()),
         ("tipoBusquedaDenominacion", "AND" if todas_palabras else "OR"), ("codigoConvenio", codigo.strip()),
         ("fhIncripcionPublicacionDesde", _fecha(desde)), ("fhIncripcionPublicacionHasta", _fecha(hasta))]
    if naturaleza:
        f.append(("idNaturalezaConsPublica", NATURALEZA[naturaleza]))
    if vigencia:
        f.append(("idEstadoVigencia", VIGENCIA[vigencia]))
    try:
        async with httpx.AsyncClient(timeout=90, follow_redirects=True, headers=UA) as c:
            await c.get(BASE)  # sesión
            r = await c.post(BASE, data=dict(f))
            if pagina > 1 and r.status_code == 200:
                r = await c.get(BASE, params={"pagina": str(pagina)})
    except httpx.HTTPError as e:
        raise RegconError(f"No se pudo contactar con REGCON ({type(e).__name__}).") from e
    if r.status_code != 200:
        raise RegconError(f"REGCON respondió {r.status_code}.")
    res = _parse(r.text)
    res["pagina"] = max(1, pagina)
    res["paginas"] = (res["total"] + POR_PAGINA - 1) // POR_PAGINA
    return res
