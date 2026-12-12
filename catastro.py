"""Catastro: servicios públicos oficiales de la Sede Electrónica (OVCCallejero, JSON), solo datos NO protegidos.

Por referencia catastral o por dirección: localización, uso, superficie construida, año, coeficiente de participación,
construcciones y superficie de suelo. NO incluye titular, valor catastral ni ningún dato protegido (eso exige identificación
en la Sede). Nada se escribe por stdout.
"""
import re

import httpx

BASE = "https://ovc.catastro.meh.es/OVCServWeb/OVCWcfCallejero/COVCCallejero.svc/json/"
UA = {"User-Agent": "jurisprudencia-local/1.0 (uso personal)"}


class CatastroError(Exception):
    pass


async def _get(op: str, params: dict) -> dict:
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers=UA) as c:
            r = await c.get(BASE + op, params=params)
    except httpx.HTTPError as e:
        raise CatastroError(f"No se pudo contactar con el Catastro ({type(e).__name__}).") from e
    if r.status_code != 200:
        raise CatastroError(f"El Catastro respondió {r.status_code}.")
    try:
        d = r.json()
    except ValueError as e:
        raise CatastroError("Respuesta no válida del Catastro.") from e
    res = next(iter(d.values()))
    errs = res.get("lerr") or []
    if errs:
        raise CatastroError("; ".join(e.get("des", "") for e in errs).strip() or "Error del Catastro.")
    return res


def _rc(x: dict) -> str:
    return "".join(x.get(k, "") for k in ("pc1", "pc2", "car", "cc1", "cc2"))


def _dir(dt: dict) -> str:
    lourb = ((dt.get("locs") or {}).get("lous") or {}).get("lourb") or {}
    d = lourb.get("dir") or {}
    li = lourb.get("loint") or {}
    partes = [f"{d.get('tv', '')} {d.get('nv', '')} {d.get('pnp', '')}".strip()]
    for k, n in (("bq", "Bl"), ("es", "Esc"), ("pt", "Pl"), ("pu", "Pta")):
        if li.get(k):
            partes.append(f"{n} {li[k]}")
    return " ".join(partes) + f" · {lourb.get('dp', '')} {dt.get('nm', '')} ({dt.get('np', '')})"


def _inmueble(rc: str, dt: dict, debi: dict, extra: dict | None = None) -> dict:
    o = {"rc": rc, "direccion": _dir(dt), "uso": debi.get("luso", ""), "superficie_m2": debi.get("sfc", ""),
         "participacion": debi.get("cpt", ""), "anio": debi.get("ant", "")}
    o.update(extra or {})
    return o


def _desde_bico(res: dict) -> list[dict]:
    bi = (res.get("bico") or {}).get("bi") or {}
    rc = _rc((bi.get("idbi") or {}).get("rc") or {})
    extra = {"clase": (bi.get("idbi") or {}).get("cn", ""),
             "parcela": ((res.get("bico") or {}).get("finca") or {}).get("ltp", ""),
             "suelo_m2": ((((res.get("bico") or {}).get("finca") or {}).get("dff")) or {}).get("ss", ""),
             "plano": (((res.get("bico") or {}).get("finca") or {}).get("infgraf") or {}).get("igraf", ""),
             "construcciones": [{"uso": c.get("lcd", ""), "m2": ((c.get("dfcons") or {}).get("stl", "")),
                                 "tipo": ((c.get("dvcons") or {}).get("dtip", ""))} for c in (res.get("bico") or {}).get("lcons") or []]}
    return [_inmueble(rc, bi.get("dt") or {}, bi.get("debi") or {}, extra)]


def _desde_lista(res: dict) -> list[dict]:
    out = []
    for x in (res.get("lrcdnp") or {}).get("rcdnp") or []:
        out.append(_inmueble(_rc(x.get("rc") or {}), x.get("dt") or {}, x.get("debi") or {}))
    return out


async def por_referencia(rc: str) -> list[dict]:
    rc = re.sub(r"\s+", "", rc or "").upper()
    if not re.fullmatch(r"[0-9A-Z]{14}|[0-9A-Z]{18}|[0-9A-Z]{20}", rc):
        raise CatastroError("Referencia catastral no válida: 14 (parcela), 18 o 20 caracteres alfanuméricos.")
    res = await _get("Consulta_DNPRC", {"Provincia": "", "Municipio": "", "RefCat": rc})
    return _desde_bico(res) if res.get("bico") else _desde_lista(res)


async def por_direccion(provincia: str, municipio: str, calle: str, numero: str = "", sigla: str = "CL",
                        bloque: str = "", escalera: str = "", planta: str = "", puerta: str = "") -> list[dict]:
    if not (provincia.strip() and municipio.strip() and calle.strip()):
        raise CatastroError("Indica provincia, municipio y calle (sin el tipo de vía: ese va en 'sigla', p. ej. CL, AV, PZ).")
    p = {"Provincia": provincia.strip().upper(), "Municipio": municipio.strip().upper(), "Sigla": sigla.strip().upper() or "CL",
         "Calle": calle.strip().upper(), "Numero": numero.strip(), "Bloque": bloque.strip(), "Escalera": escalera.strip(),
         "Planta": planta.strip(), "Puerta": puerta.strip()}
    res = await _get("Consulta_DNPLOC", p)
    return _desde_bico(res) if res.get("bico") else _desde_lista(res)
