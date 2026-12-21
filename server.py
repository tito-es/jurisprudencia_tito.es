"""Servidor MCP local de jurisprudencia (CENDOJ) con archivo propio y captcha a cargo de la persona.

Orden de consulta: 1) archivo local (sentencias/md), 2) CENDOJ.
Solo se archiva lo que se LEE a petición (nada de rastreos ni descargas masivas).
Si el CENDOJ pide la comprobación de seguridad, la completa la persona en una ventana.

Carpeta (se crea sola), por defecto ./sentencias (variable JURIS_ARCHIVO para cambiarla):
  md/            una sentencia por fichero .md -> base de datos; NUNCA se borra. No se guardan PDF.
  INDICE.md      índice legible, se regenera solo (por hilo, relevantes y orden cronológico)
  indice.json    índice para la herramienta (fuente de verdad de hilos y relevancia)
"""
import asyncio
import io
import unicodedata
import json
import os
import re
import shutil
from datetime import date, timedelta
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright
from pypdf import PdfReader

import boe
import cendoj
import tribunales
import borme
import dgt
import regcon
import catastro

BASE = "https://www.poderjudicial.es"
SEARCH_URL = f"{BASE}/search/indexAN.jsp"
AQUI = Path(__file__).parent
PROFILE = AQUI / ".perfil-navegador"
ARCHIVO = Path(os.environ.get("JURIS_ARCHIVO", AQUI / "sentencias"))
MD = ARCHIVO / "md"
INDICE = ARCHIVO / "indice.json"
INDICE_MD = ARCHIVO / "INDICE.md"
ESPERA_HUMANO_S = 300
CANAL = cendoj.CANAL

INSTRUCCIONES = """Jurisprudencia y legislación españolas. Trabaja como el jefe de un buen equipo de abogados: para el
cliente, con rigor y sin afirmar nada que no hayas leído. Lo revisa el letrado.
RITMO: por defecto UNA tanda de búsqueda y UNA de lectura, y respondes (2-3 minutos). EXCEPCIÓN: si un lado queda sin
ninguna resolución con hechos parecidos, haz UNA segunda tanda de ese lado antes de responder: otras palabras
(contraseñas/claves/accesos), otras figuras que pueda usar la acusación, y tipo="auto" (los archivos son los que más
favorecen al investigado). Después ofrece ampliar; no redactes documentos si no se piden.
ANTES DE BUSCAR: a quién se defiende, qué resultado le conviene, vía y fase, plazo que corre (si vence pronto,
dilo lo primero) y hechos decisivos. Descompón la acción o el delito en sus REQUISITOS: se gana donde falla uno.
NUNCA des tu valoración de un caso de memoria: o haces las preguntas de abajo, o buscas y lees antes de opinar.
«Sin redactar» o «consulta rápida» no significa sin buscar. No digas qué «suele» resolver la jurisprudencia sin leerlo.
SI PEGAN UN ESCRITO o el caso sin decir qué buscar, NO busques todavía. Responde corto y espera: «Esto entiendo»
(a quién defiendes, qué se pide o imputa, fase y plazo; si el plazo aprieta, lo primero), como máximo TRES preguntas
cuya respuesta cambie el resultado (nunca lo que ya consta), qué propones buscar (incluido el riesgo) y «contesta o
di adelante». Si dice adelante, busca sin repreguntar y declara los supuestos. Si la consulta ya es concreta, busca.
BUSCAR RÁPIDO: 1) buscar_en_archivo (instantáneo). 2) UNA sola llamada a buscar_varias con 4-5 consultas de 3-5
palabras, la mitad lado="favor" y la mitad "contra" (absolución/sobreseimiento/desestimación, cada requisito,
base="TS" para la doctrina, tipo="auto" para archivos, jurisdiccion). 3) buscar_pasajes con las mejores (hasta 5).
El CENDOJ exige ritmo humano y hay tope diario: nunca repitas ni amplíes búsquedas sin necesidad.
COMILLAS: la figura jurídica o el delito van SIEMPRE como frase exacta dentro del texto ('"daños informáticos"
absolución', '"desahucio por precario" hijo'). Sin comillas salen miles de resoluciones ajenas.
REGLAS FIJAS:
1) Cita solo lo leído. Lo que conoces porque otra lo cita es NO verificado: léelo en origen o dilo.
2) Mira la FICHA: el resultado es el FALLO del tribunal, no el de la instancia ni el del voto particular. Mira
   si cabía recurso; la firmeza no consta en el texto: no la afirmes.
3) La etiqueta de cada pasaje dice de dónde sale: antecedentes y alegaciones NO son doctrina. Distingue ratio de
   obiter y TS reiterado (art. 1.6 CC) de audiencia aislada.
4) Compara hechos uno a uno: qué coincide y qué no. Un auto de archivo, una absolución tras juicio y una condena
   no sirven para lo mismo.
5) Dos caras: presenta primero los argumentos del cliente; después cada riesgo CON su respuesta. No ocultes lo
   adverso. Si una cara quedó sin buscar o falló, dilo.
6) Artículos: texto y fecha de buscar_articulo (fecha= para hechos antiguos); nunca de memoria. Antes de
   entregar un escrito, verificar_escrito.
7) Vigencia: advierte de doctrina superada o norma posterior que no hayas comprobado.
8) Cita: tribunal, fecha, nº de RESOLUCIÓN (no el del ROJ), ECLI y §. Entrecomilla solo texto literal.
9) «Sin resultados» no prueba que no exista. No rellenes huecos de memoria.
SALIDA: plazo y conclusión primero; argumentos a favor; riesgos y respuesta; qué falta por comprobar. Lenguaje
llano. Al cerrar: marcar_relevante con motivo y guardar_resumen ANTES de escribir; tu último mensaje es siempre
el análisis completo, nunca un aviso de que has guardado algo."""

mcp = FastMCP("jurisprudencia-local", instructions=INSTRUCCIONES)
_lock = asyncio.Lock()


# ---------- archivo local ----------
def _slug(s: str) -> str:
    s = re.sub(r"[^\w\-.]+", "_", s.strip(), flags=re.UNICODE).strip("_")
    return s[:80] or "general"


def _cargar() -> dict:
    MD.mkdir(parents=True, exist_ok=True)
    return json.loads(INDICE.read_text("utf-8")) if INDICE.exists() else {}


def _md_texto(reg: dict, texto: str) -> str:
    return "---\n" + "".join(f"{k}: {json.dumps(reg[k], ensure_ascii=False)}\n"
                            for k in ("ecli", "roj", "numero", "organo", "fecha", "ponente", "tipo", "url",
                                      "hilos", "relevante_en", "motivos", "leida")) + "---\n\n" + texto


def _guardar(ind: dict) -> None:
    """Guarda indice.json, deja el frontmatter de cada .md al día y regenera INDICE.md."""
    tmp = INDICE.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(ind, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, INDICE)
    for reg in ind.values():
        reg.setdefault("motivos", {})
        f = MD / reg["md"]
        if f.exists():
            actual = f.read_text("utf-8")
            nuevo = _md_texto(reg, actual.split("\n---\n", 1)[1].removeprefix("\n") if actual.startswith("---") else actual)
            if nuevo != actual:
                f.write_text(nuevo, "utf-8")
    fila = lambda k, v: (f"| {_et(v)} | {k} | {v.get('roj','')} | {v['organo']} | {v['fecha']} | {v['ponente']} | "
                         f"{', '.join(v['hilos'])} | {'sí: ' + ', '.join(v['relevante_en']) if v['relevante_en'] else ''} "
                         f"| {'; '.join(f'{h}: {m}' for h, m in v.get('motivos', {}).items() if m)} | [md](md/{v['md']}) · [CENDOJ]({v['url']}) |")
    cab = "| Cita | ECLI | ROJ | Órgano | Fecha | Ponente | Hilos | Relevante | Motivo | Enlaces |\n|---|---|---|---|---|---|---|---|---|---|\n"
    orden = lambda v: "".join(reversed(v["fecha"].split("/")))
    todas = sorted(ind.items(), key=lambda kv: orden(kv[1]), reverse=True)
    out = [f"# Índice de sentencias archivadas\n\nTotal: {len(ind)}. Generado automáticamente.\n"]
    rel = [(k, v) for k, v in todas if v["relevante_en"]]
    out.append(f"## Relevantes ({len(rel)})\n\n" + cab + "\n".join(fila(k, v) for k, v in rel) + "\n")
    hilos = sorted({h for v in ind.values() for h in v["hilos"]})
    for h in hilos:
        its = [(k, v) for k, v in todas if h in v["hilos"]]
        out.append(f"## Hilo: {h} ({len(its)})\n\n" + cab + "\n".join(fila(k, v) for k, v in its) + "\n")
    out.append(f"## Todas, por fecha\n\n" + cab + "\n".join(fila(k, v) for k, v in todas) + "\n")
    INDICE_MD.write_text("\n".join(out), "utf-8")


def _et(v: dict) -> str:
    """Etiqueta de cita: tribunal + nº de RESOLUCIÓN (no el del ROJ), p. ej. 'STS 1273/2026'."""
    sigla = re.sub(r"\s*\d+/\d{4}\s*$", "", v.get("roj", "")).strip() or "Resolución"
    return f"{sigla} {v['numero']}" if v.get("numero") else v.get("roj", "?")


def _buscar_ref(ind: dict, ref: str):
    """Localiza una entrada por URL, ROJ o ECLI (sin distinguir espacios/mayúsculas)."""
    norm = lambda x: re.sub(r"\s+", "", x).upper()
    r = norm(ref)
    for k, v in ind.items():
        if r in (norm(k), norm(v.get("url", "")), norm(v.get("ecli", "")), norm(v.get("roj", "")), norm(_et(v))):
            return k, v
    return None, None


def _meta(texto: str) -> dict:
    g = lambda pat: (re.search(pat, texto) or [None, ""])[1].strip()
    return {
        "roj": re.sub(r"\s+", " ", g(r"Roj:\s*([^\n-]+?)\s*-")) or "SIN_ROJ",
        "ecli": g(r"(ECLI:[A-Z]{2}:[A-Z]+:\d{4}:[\w.]+)"),
        "numero": g(r"Nº de Resolución:\s*([\d/]+)"),
        "organo": g(r"Órgano:\s*([^\n]+)"),
        "fecha": g(r"Fecha:\s*([\d/]+)"),
        "ponente": g(r"Ponente:\s*([^\n]+)"),
        "tipo": g(r"Tipo de Resolución:\s*([^\n]+)"),
    }


def _archivar(url: str, texto: str, hilo: str) -> tuple[str, dict]:
    ind = _cargar()
    m = _meta(texto)
    clave = m["ecli"] or m["roj"]
    reg = ind.get(clave, {})
    reg = {**m, "url": url, "hilos": sorted(set(reg.get("hilos", [])) | {_slug(hilo)}),
           "relevante_en": reg.get("relevante_en", []), "motivos": reg.get("motivos", {}),
           "leida": reg.get("leida") or date.today().isoformat(), "md": f"{_slug(clave)}.md"}
    (MD / reg["md"]).write_text(_md_texto(reg, texto), "utf-8")
    ind[clave] = reg
    _guardar(ind)
    return clave, reg


# Encabezado de un voto particular (en mayúsculas o «Voto particular que formula…»); una simple mención no cuenta.
_VOTO = re.compile(r"(?:^|(?<=[.:;]\s)|(?<=\n))[ \t]*(?:V ?O ?T ?O ?S?\s+P ?A ?R ?T ?I ?C ?U ?L ?A ?R(?: ?E ?S)?\b"
                   r"|Voto [Pp]articular que (?:formula|presenta|emite))")


def _voto_desde(ps: list[str]) -> int:
    """Número (§) del primer párrafo del voto particular; 0 si no lo hay. Va siempre al final."""
    return next((i for i, p_ in enumerate(ps, 1) if _VOTO.search(p_)), 0)


# Encabezados (solo en mayúsculas, al empezar línea o frase)
_INI = r"(?:^|(?<=[.:;]\s)|(?<=\n))[ \t]*(?:[IVX]+[.\-]+\s*)?"
_FALLO = re.compile(r"^[ \t]*(?:F ?A ?L ?L ?O|F ?A ?L ?L ?A ?M ?O ?S|PARTE DISPOSITIVA|LA SALA (?:ACUERDA|RESUELVE)|"
                    r"(?:LA SALA )?ACUERDA|ACORDAMOS|DISPONGO|(?:LA SALA )?DISPONE)[ \t]*[:.]?(?=[ \t]*(?:$|\n)|[ \t]*[A-ZQ])", re.M)
_APARTADOS = (("antecedentes", re.compile(_INI + r"(?:ANTECEDENTES(?: DE HECHO)?)\b")),
              ("hechos probados", re.compile(_INI + r"(?:HECHOS PROBADOS)\b")),
              ("fundamentos", re.compile(_INI + r"(?:FUNDAMENTOS (?:DE DERECHO|JUR[IÍ]DICOS)|RAZONAMIENTOS JUR[IÍ]DICOS)\b")))
_ETIQUETA = {"parte": "ALEGACIONES DE UNA PARTE (probable): NO es lo que resuelve el tribunal", "antecedentes": "antecedentes: puede ser alegación de parte", "hechos probados": "hechos probados",
             "fundamentos": "fundamentos", "fallo": "fallo",
             "voto": "VOTO PARTICULAR, no es el criterio del tribunal"}


def _fallo_del_tribunal(texto: str) -> tuple[str, str]:
    """(fallo, recurso) del propio tribunal: el ÚLTIMO encabezado dispositivo anterior al voto particular."""
    v = _VOTO.search(texto)
    mayoria = texto[:v.start()] if v else texto
    hs = list(_FALLO.finditer(mayoria))
    if not hs:
        return "", ""
    cola = re.sub(r"\n(?:\d{1,3}|JURISPRUDENCIA)(?=\n)", "", mayoria[hs[-1].start():])
    cola = re.sub(r"\s+", " ", cola).strip()
    fallo = re.split(r"(?i)\bAsí,? (?:por|lo)\b|La difusión del texto|(?=Notifíquese)|(?=Contra (?:la|esta|el presente) )", cola)[0]
    r = re.search(r"(?i)((?:contra (?:la|esta|el presente|este)[^.]{0,60}?(?:no )?(?:cabe|procede|puede)|es firme|"
                  r"(?:haciéndoles|haciendo) saber que)[^.]{0,260}\.)", cola)
    return (fallo[:900] + "…" if len(fallo) > 900 else fallo).strip(), (r[1].strip() if r else "")


def _ficha(texto: str, tipo: str = "") -> str:
    fallo, recurso = _fallo_del_tribunal(texto)
    if not fallo:
        return "FICHA: no localizo el fallo automáticamente; léelo antes de citar el resultado.\n"
    return (f"FICHA{' (' + tipo + ')' if tipo else ''}\n  Fallo del tribunal: {fallo}\n"
            f"  Recurso: {recurso or 'no consta en el texto'} Firmeza posterior: NO comprobada.\n")


# Dentro de los fundamentos, dónde habla el recurrente (no es lo que resuelve el tribunal).
_ABRE_PARTE = re.compile(r"(?i:\binterponen?\b[^.]{0,80}\brecurso\b|\bse alza\b)|\b(?:Argumenta|Aduce|Alega|Sostiene)\b[^.]{0,120}:")
_CIERRA_PARTE = re.compile(r"^\W{0,3}(?i:segundo|tercero|cuarto|quinto|sexto|séptimo|octavo)\b\s*[.:\-]|"
                           r"(?i:\b(?:esta sala|este tribunal|la sala)\b[^.]{0,40}\b(?:considera|entiende|estima|comparte|aprecia|concluye)\b)")


def _apartados(ps: list[str], voto: int) -> dict[int, str]:
    """{§: apartado}. Solo avanza (antecedentes → hechos → fundamentos → fallo), así una cita no lo hace retroceder."""
    out, actual, fase = {}, "", -1
    ultimo_fallo = max((i for i, p_ in enumerate(ps, 1) if (not voto or i < voto) and
                        re.search(r'(?<!["«“])\b(?:FALLO|FALLAMOS|F A L L O|F A L L A M O S|PARTE DISPOSITIVA|LA SALA (?:ACUERDA|DISPONE)|DISPONGO|DISPONE)\b', p_)), default=0)
    parte = False
    for i, p_ in enumerate(ps, 1):
        for f, (nombre, pat) in enumerate(_APARTADOS):
            if f > fase and pat.search(p_):
                actual, fase = nombre, f
        if i == ultimo_fallo:
            actual, fase = "fallo", 9
        if parte and _CIERRA_PARTE.search(p_):
            parte = False
        abre = actual == "fundamentos" and bool(_ABRE_PARTE.search(p_))
        out[i] = "voto" if voto and i >= voto else "parte" if actual == "fundamentos" and (parte or abre) else actual
        parte = parte or abre
    return out


def _recorte(p_: str, terminos: str, ancho: int = 900) -> str:
    """La parte del párrafo donde aparecen los términos; el párrafo entero se lee con leer_sentencia(parrafos=)."""
    if len(p_) <= ancho:
        return p_
    plano = p_.lower()
    i = min((x for x in (plano.find(w) for w in terminos.lower().split() if len(w) > 3) if x >= 0), default=0)
    ini = max(0, i - ancho // 3)
    return ("…" if ini else "") + p_[ini:ini + ancho] + "… [recortado]"


def _numerado(n: int, p_: str, apartados: dict[int, str]) -> str:
    a = apartados.get(n, "")
    return f"[§{n}{' · ' + _ETIQUETA[a] if a else ''}] {p_}"


def _aviso_voto(voto: int) -> str:
    if not voto:
        return ""
    return (f"AVISO: tiene VOTO PARTICULAR desde §{voto}. Lo de ahí en adelante (incluido su fallo) es la opinión "
            "discrepante; el resultado del asunto es el fallo ANTERIOR.\n")


def _trozo(texto: str, inicio: int, max_chars: int) -> str:
    texto = re.sub(r"\n{3,}", "\n\n", texto).strip()
    t = texto[inicio:inicio + max_chars]
    if inicio + len(t) < len(texto):
        t += f"\n\n[Caracteres {inicio}-{inicio + len(t)} de {len(texto)}. Para seguir: inicio={inicio + len(t)}]"
    return t


def _leer_texto(cab: str, texto: str, inicio: int, max_chars: int, terminos: str, parrafos: str, ficha: str = "") -> str:
    ps = _parrafos(texto)
    voto = _voto_desde(ps)
    ap = _apartados(ps, voto)
    cab += ficha + _aviso_voto(voto)
    if parrafos:
        m = re.match(r"(\d+)(?:-(\d+))?$", parrafos.strip())
        if not m:
            return "parrafos debe ser '12' o '12-15'."
        i, j = int(m[1]), int(m[2] or m[1])
        return cab + f"(total {len(ps)} párrafos)\n" + "\n\n".join(_numerado(n, ps[n-1], ap) for n in range(max(1, i), min(j, len(ps)) + 1))
    if terminos:
        ms = _mejores(texto, terminos, 5)
        return cab + (("\n\n".join(_numerado(n, p_, ap) for n, p_ in ms)) if ms else "Sin pasajes con esos términos.")
    inicio = max(0, inicio)
    trozo = _trozo(texto, inicio, max(1000, max_chars))
    m = _VOTO.search(re.sub(r"\n{3,}", "\n\n", texto).strip())
    if m and inicio + max(1000, max_chars) > m.start():
        trozo = ("[ESTE TRAMO ES ENTERO DEL VOTO PARTICULAR]\n" if inicio > m.start() else "") + _VOTO.sub(
            lambda x: "\n=== AQUÍ EMPIEZA EL VOTO PARTICULAR (no es el criterio del tribunal) ===\n" + x[0], trozo, count=1)
    return cab + trozo


def _leer_md(reg: dict) -> str:
    t = (MD / reg["md"]).read_text("utf-8")
    return t.split("\n---\n", 1)[1] if t.startswith("---") else t


# ---------- CENDOJ ----------
async def _hay_comprobacion(page) -> bool:
    try:
        return bool(await page.evaluate(
            """()=>{
              const vis=e=>{const r=e.getBoundingClientRect();return r.width>20&&r.height>10&&getComputedStyle(e).visibility!=='hidden';};
              const txt=(document.body.innerText||'').toLowerCase();
              const img=Array.from(document.images).some(i=>vis(i)&&/captcha/i.test(i.src+i.id+i.className));
              return img || /código de seguridad|comprobación de seguridad|no soy un robot|introduzca los caracteres/.test(txt);
            }"""))
    except Exception:
        return False


async def _pdf(page, url):
    """(bytes, texto) del PDF de la resolución, o None si la respuesta no es un PDF."""
    src = await page.evaluate("(document.querySelector('object')||{}).data||''")
    if not src:
        return None
    r = await page.request.get(src, headers={"Referer": url})
    body = await r.body()
    if body[:4] != b"%PDF":
        return None
    return body, await asyncio.to_thread(cendoj._texto_pdf, body)


async def _abrir(page, url):
    await page.goto(url, wait_until="networkidle", timeout=60000)
    await page.wait_for_timeout(1500)


def _fragmentos(res: str, n: int = 3, ancho: int = 140) -> str:
    """Ventanas de texto alrededor de las palabras que coinciden con la búsqueda («así»)."""
    pos, out, fin = [m.start() for m in re.finditer("«", res)], [], -1
    for p_ in pos:
        if p_ <= fin:
            continue
        a, b = max(0, p_ - ancho), min(len(res), p_ + ancho)
        out.append("…" + res[a:b].strip() + "…")
        fin = b
        if len(out) >= n:
            break
    return " ".join(out) if out else "(sin fragmentos) " + res[:250]


def _parrafos(texto: str, maximo: int = 2200) -> list[str]:
    """Párrafos reales de la resolución (numerados desde 1). El PDF no marca los párrafos, así que
    se detectan: una línea más corta que el ancho habitual que acaba en puntuación cierra párrafo, y
    abren párrafo las numeraciones («1.», «SEGUNDO.-», «»…»). Se quitan cabeceras de página. Los
    párrafos de menos de 80 caracteres (títulos) se unen al siguiente; los muy largos se cortan por frases."""
    lines = [l.strip() for l in texto.split("\n")]
    lines = [l for l in lines if l and not re.fullmatch(r"\d{1,3}|JURISPRUDENCIA", l)]
    if not lines:
        return []
    largos = sorted(len(l) for l in lines)
    ancho = largos[int(len(largos) * 0.9)]
    nuevo = re.compile(r"^(\d{1,2}\.\s?\D|»|[IVX]+\.-|[A-ZÁÉÍÓÚÑ]{4,}\.-|(Primero|Segundo|Tercero|Cuarto|Quinto|Sexto|Séptimo|Octavo|Noveno|Décimo)\.-|FUNDAMENTOS?|ANTECEDENTES|FALLO)")
    ps, cur = [], []
    for l in lines:
        if cur and nuevo.match(l):
            ps.append(" ".join(cur)); cur = []
        cur.append(l)
        if len(l) < 0.8 * ancho and re.search(r"[.:;»)\"”]$", l):
            ps.append(" ".join(cur)); cur = []
    if cur:
        ps.append(" ".join(cur))
    uni, pend = [], ""
    for p_ in ps:
        p_ = (pend + " " + p_).strip()
        if len(p_) < 80:
            pend = p_
            continue
        pend = ""
        uni.append(p_)
    if pend:
        uni.append(pend)
    out = []
    for p_ in uni:
        while len(p_) > maximo:  # párrafo gigante: cortar en final de frase
            cut = max(p_.rfind(". ", 0, maximo - 400), p_.rfind("; ", 0, maximo - 400))
            cut = cut + 1 if cut > 400 else maximo
            out.append(p_[:cut].strip()); p_ = p_[cut:].strip()
        out.append(p_)
    return out


def _mejores(texto: str, terminos: str, n: int) -> list[tuple[int, str]]:
    ws = [w.lower() for w in re.findall(r"\w{3,}", terminos)]
    ps = _parrafos(texto)
    punt = []
    for i, p_ in enumerate(ps, 1):
        pl = p_.lower()
        distintos = sum(1 for w in ws if w in pl)
        if distintos:
            punt.append((distintos, sum(pl.count(w) for w in ws), i, p_))
    punt.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return [(i, p_) for _, _, i, p_ in punt[:n]]


def _plano(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", t.lower()) if not unicodedata.combining(c))


_VACIAS = {"de", "del", "la", "las", "el", "los", "en", "por", "con", "que", "para", "una", "uno", "sin", "sus"}
_cache_md: dict[str, tuple] = {}


def _raices(q: str) -> list[str]:
    ws = [w for w in re.findall(r"\w{2,}", _plano(q)) if w not in _VACIAS]
    ws = [w[:-2] if len(w) > 6 and w.endswith("es") else w[:-1] if len(w) > 4 and w.endswith("s") else w for w in ws]
    return [re.compile(rf"\b{w}(?:s|es)?\b") for w in dict.fromkeys(ws)]


def _indexado(reg: dict):
    """(párrafos, párrafos sin tildes, apartados) con memoria: solo se recalcula si el fichero cambia."""
    f = MD / reg["md"]
    m = f.stat().st_mtime_ns
    c = _cache_md.get(reg["md"])
    if not c or c[0] != m:
        ps = _parrafos(_leer_md(reg))
        c = _cache_md[reg["md"]] = (m, ps, [_plano(p_) for p_ in ps], _apartados(ps, _voto_desde(ps)))
    return c[1], c[2], c[3]


def _en_archivo(ind: dict, q: str, n: int, hilo: str = "") -> list[tuple]:
    ws = _raices(q)
    minimo = len(ws) if len(ws) <= 2 else round(len(ws) * 0.7)
    out = []
    for k, v in ind.items():
        if (hilo and _slug(hilo) not in v["hilos"]) or not (MD / v["md"]).exists():
            continue
        ps, planos, ap = _indexado(v)
        todo = " ".join(planos)
        total = sum(1 for w in ws if w.search(todo))
        if not ws or total < minimo:
            continue
        # mejor párrafo del tribunal: más términos; fundamentos y fallo antes que antecedentes
        mejor = max(range(len(ps)), key=lambda i: (sum(1 for w in ws if w.search(planos[i])),
                                                    ap.get(i + 1) in ("fundamentos", "fallo"), -i))
        junto = sum(1 for w in ws if w.search(planos[mejor]))
        out.append(((total, junto, bool(v["relevante_en"])), k, v, mejor + 1, ps[mejor], ap))
    out.sort(key=lambda x: x[0], reverse=True)
    return out[:n]


@mcp.tool()
def buscar_en_archivo(texto: str, hilo: str = "", max_resultados: int = 8) -> str:
    """INSTANTÁNEO: busca en las resoluciones ya leídas (sin tildes ni plurales) y devuelve el mejor pasaje de cada
    una, con su motivo anotado. Úsalo siempre antes de ir al CENDOJ. 'hilo' limita a un asunto."""
    res = _en_archivo(_cargar(), texto, max(1, min(max_resultados, 20)), hilo)
    if not res:
        return "Nada en el archivo local con esos términos."
    out = []
    for _, k, v, n, p_, ap in res:
        motivos = "; ".join(f"{h}: {m}" for h, m in v.get("motivos", {}).items() if m)
        out.append(f"- {_et(v)} | {k} | {v['organo']} | {v['fecha']}" + (f"\n  Anotado: {motivos}" if motivos else "") +
                   f"\n  {_numerado(n, p_[:600], ap)}")
    return "\n".join(out)


_JURIS = ("CIVIL", "PENAL", "CONTENCIOSO", "SOCIAL", "MILITAR", "ESPECIAL")


def _datos(texto: str = "", base: str = "AN", jurisdiccion: str = "", tipo: str = "", anyo="", orden: str = "relevancia",
           roj: str = "", ecli: str = "", numero: str = "", fecha: str = "", n: int = 20) -> dict:
    """Los mismos campos que envía el formulario del CENDOJ."""
    d = {"action": "query", "sort": "IN_FECHARESOLUCION:decreasing" if str(orden).startswith("fecha") else "Relevance",
         "recordsPerPage": "20", "databasematch": "TS" if str(base).upper() == "TS" else "AN",
         "start": "1", "TEXT": texto}
    j = str(jurisdiccion).upper()
    if j:
        d["JURISDICCION"] = next((x for x in _JURIS if x.startswith(j[:4])), j)
    if tipo:
        d["TIPORESOLUCION"] = "AUTO" if str(tipo).lower().startswith("auto") else "SENTENCIA"
    desde = hasta = fecha
    if anyo:
        d["ANYO"], desde, hasta = str(anyo), f"01/01/{anyo}", f"31/12/{anyo}"
    for campo, valor in (("ROJ", roj), ("ECLI", ecli), ("NUMERORESOLUCION", numero),
                         ("FECHARESOLUCIONDESDE", desde), ("FECHARESOLUCIONHASTA", hasta)):
        if valor:
            d[campo] = valor
    return d


def _ordenar(items: list, datos: dict) -> list:
    """La relevancia del CENDOJ premia las macrocausas (contienen todas las palabras en miles de páginas). Pasan al
    final las que ni tienen dos términos juntos en un fragmento ni los nombran en su resumen. Orden estable."""
    ws = _raices(datos.get("TEXT", ""))
    if datos.get("sort") != "Relevance" or len(ws) < 2:
        return items

    def centrada(it: dict) -> bool:
        resumen = it["resumen"]
        if any(len({w.lower()[:5] for w in re.findall("«(.*?)»", fr)}) >= 2 for fr in resumen.split("…")):
            return True
        # lo anterior a «Resumen Automático» (con o sin la etiqueta RESUMEN:) es el resumen oficial del asunto
        oficial = _plano(resumen.split("Resumen Automático")[0][:600])
        return any(w.search(oficial) for w in ws)

    return sorted(items, key=lambda it: not centrada(it))


def _aviso_orden(antes: list, despues: list, n: int) -> str:
    fuera = [it for it in antes[:n] if it not in despues[:n]]
    if not fuera:
        return ""
    return ("\n   [Pasadas al final por parecer ajenas al tema (suelen ser macrocausas): " +
            "; ".join(it["titulo"] for it in fuera) + ". Míralas con orden=\"fecha\" o con roj= si te interesan.]")


def _formato_items(items: list, ind: dict, desde: int = 1, vistos: set | None = None) -> list[str]:
    out = []
    for i, it in enumerate(items, desde):
        ecli = next((m for m in it["meta"] if m.startswith("ECLI:")), "")
        roj = (re.search(r"ROJ:\s*(.+)$", it["titulo"]) or [None, ""])[1]
        if vistos is not None:
            if (ecli or it["url"]) in vistos:
                out.append(f"\n{i}. {ecli or it['titulo']} (ya listada arriba)")
                continue
            vistos.add(ecli or it["url"])
        k, reg = _buscar_ref(ind, ecli or roj or it["url"])
        estado = ""
        if reg:
            motivos = "; ".join(m for m in reg.get("motivos", {}).values() if m)
            estado = f"\n   ** YA LEÍDA: leer_sentencia('{k}') es instantáneo{'. Anotado: ' + motivos if motivos else ''} **"
        meta = " | ".join(m for m in it["meta"] if not m.startswith(("Municipio:", "Ponente:", "Nº Recurso:")))
        out.append(f"\n{i}. {it['titulo']}\n   {meta}{estado}\n   Fragmentos: {_fragmentos(it['resumen'], 1, 220)}"
                   f"\n   URL: {it['url']}")
    return out


TOPE_S = 100          # por debajo de los ~140 s a los que el cliente da la llamada por perdida
_pendientes: set = set()


async def _con_tope(coros, tarde):
    """Ejecuta todo a la vez y devuelve lo que haya a los TOPE_S segundos. Lo que falta sigue en segundo
    plano (queda en caché o archivado) y en su lugar se devuelve 'tarde'."""
    tareas = [asyncio.ensure_future(c) for c in coros]
    if tareas:
        await asyncio.wait(tareas, timeout=TOPE_S)
    for t in tareas:
        if not t.done():
            _pendientes.add(t)
            t.add_done_callback(lambda x: (_pendientes.discard(x), x.cancelled() or x.exception()))
    return [t.result() if t.done() else tarde for t in tareas]


LENTA = {"estado": "lento", "total": 0, "items": [], "detalle": ""}
LECTURA_LENTA = ("EN COLA: el freno del CENDOJ (ritmo humano) aún no ha llegado a esta, o hay una ventana de comprobación "
                 "abierta. Sigue en marcha y se archiva sola: pide la MISMA referencia en un minuto; no pidas otras nuevas.", None, None)


DESACTIVADO = ("DESACTIVADO: las consultas al CENDOJ están apagadas a propósito, a la espera de su autorización. No es que no haya "
               "resultados. No lo repitas ni consultes el CENDOJ por otra vía (navegador, scripts): trabaja con el archivo "
               "local y las demás fuentes, y dilo en la respuesta.")


LIMITE = ("TOPE DIARIO: hoy ya se ha llegado al máximo de {} del CENDOJ que admite este conector (condición del CENDOJ: "
          "ritmo humano y límites de descarga). No es que no haya resultados. No insistas ni uses otra vía: trabaja con el "
          "archivo local y las demás fuentes, y dilo en la respuesta. Se reinicia mañana.")


def _uso_cendoj() -> str:
    u = cendoj.uso_hoy()
    return (f"[CENDOJ hoy: quedan {u['busquedas']['quedan']} búsquedas y {u['documentos']['quedan']} lecturas. "
            "Va a ritmo humano: unos 12 s entre petición y petición.]")


def _no_ok(r: dict) -> str:
    if r["estado"] == "desactivado":
        return DESACTIVADO
    if r["estado"] == "limite":
        return LIMITE.format("búsquedas")
    if r["estado"] == "lento":
        return ("EN COLA: el freno del CENDOJ (ritmo humano) aún no ha llegado a esta. No significa que no haya resultados. "
                "Sigue en marcha: repite la MISMA consulta en un minuto (saldrá de memoria); no añadas búsquedas nuevas.")
    if r["estado"] == "captcha":
        return "El CENDOJ pide comprobación de seguridad al buscar; no se resuelve automáticamente."
    if r["estado"] == "bloqueado":
        return ("BLOQUEADO: el CENDOJ rechaza ahora las peticiones desde esta conexión a internet (error 403). No es que no "
                "haya resultados ni sirve repetirla: espera un rato (de minutos a unas horas) o prueba desde otra red. No sigas "
                "insistiendo: alarga el bloqueo. Mientras tanto trabaja solo con lo ya guardado en el archivo local y dilo.")
    if r["estado"] == "vacio":
        return "Sin resultados (el CENDOJ exige todas las palabras: prueba con menos)."
    return f"NO RESPONDIÓ tras dos intentos ({r['detalle']}). No significa que no haya resultados: repítela."


@mcp.tool()
async def buscar_varias(consultas: list[dict], max_por_consulta: int = 4) -> str:
    """LA FORMA DE INVESTIGAR: hasta 5 búsquedas del CENDOJ en una llamada. Van una tras otra a ritmo humano
    (unos 12 s cada una), así que pide solo las necesarias.
    Cada consulta: {"texto": "3-5 palabras", "lado": "favor"|"contra"|"otra", y opcionales "jurisdiccion"
    (penal|civil|social|contencioso), "base": "TS", "tipo": "auto"|"sentencia", "anyo": "2024", "orden": "fecha"}.
    Ordena por relevancia. Pon tantas a favor del cliente como en contra.
    Pon la figura jurídica entre comillas dentro de 'texto' (ej.: '"apropiación indebida" administrador')."""
    consultas = [c for c in consultas if str(c.get("texto", "")).strip()][:5]
    if not consultas:
        return "Indica al menos una consulta con 'texto'."
    n = max(1, min(max_por_consulta, 10))
    claves = ("texto", "base", "jurisdiccion", "tipo", "anyo", "orden")
    res = await _con_tope([cendoj.buscar(_datos(**{k: v for k, v in c.items() if k in claves}, n=n)) for c in consultas], LENTA)
    ind, vistos, out, hecho = _cargar(), set(), [], {}
    res = [{**r, "originales": r["items"], "items": _ordenar(r["items"], _datos(str(c["texto"]), orden=c.get("orden", "relevancia")))} for c, r in zip(consultas, res)]
    lados = [str(c.get("lado", "otra")).lower() for c in consultas]
    for lado in sorted(set(lados), key=lambda x: {"favor": 0, "contra": 1}.get(x, 2)):
        out.append(f"\n######## {'A FAVOR del cliente' if lado == 'favor' else 'EN CONTRA' if lado == 'contra' else 'OTRAS'}")
        for c, r, l in zip(consultas, res, lados):
            if l != lado:
                continue
            filtros = " ".join(f"{k}={c[k]}" for k in claves[1:] if c.get(k))
            out.append(f"\n=== «{c['texto']}» {filtros} → " + (f"{r['total']} resultados" if r["estado"] == "ok" else _no_ok(r)))
            if r["estado"] in ("ok", "vacio"):
                hecho[lado] = hecho.get(lado, 0) + 1
                out += _formato_items(r["items"][:n], ind, 1, vistos)
                out.append(_aviso_orden(r["originales"], r["items"], n))
    faltan = [x for x in ("favor", "contra") if not hecho.get(x)]
    if faltan and any(r["estado"] == "lento" for r in res):
        out.append(f"\nAVISO: falta la cara {', '.join(faltan)} porque sus búsquedas siguen EN COLA: repite esta misma llamada en un minuto.")
    elif faltan:
        out.append(f"\nAVISO: CARA INCOMPLETA, sin ninguna búsqueda completada de: {', '.join(faltan)}. Hazla antes de concluir.")
    out.append("\nOJO: un fragmento NO dice quién habla (puede ser el recurrente) ni qué se resolvió. No atribuyas "
               "doctrina ni fallo a ninguna de estas sin leerla con buscar_pasajes.")
    out.append(_uso_cendoj())
    return "\n".join(out)


@mcp.tool()
async def buscar_sentencias(texto: str = "", max_resultados: int = 10, solo_local: bool = False,
                            roj: str = "", ecli: str = "", numero: str = "", fecha: str = "",
                            base: str = "AN", anyo: str = "", jurisdiccion: str = "", tipo: str = "",
                            orden: str = "relevancia") -> str:
    """Una búsqueda (archivo local y CENDOJ). Para investigar un asunto usa mejor buscar_varias.
    CONSULTAS CORTAS: 3 a 6 palabras; el CENDOJ las exige todas. orden="relevancia" (por defecto) o "fecha".
    jurisdiccion=penal|civil|social|contencioso; tipo=auto|sentencia; anyo="2024"; base="TS" = solo Tribunal Supremo.
    roj / ecli / numero + fecha (DD/MM/AAAA) localizan una resolución concreta."""
    max_resultados = max(1, min(max_resultados, 20))
    ind = _cargar()
    loc = [f"- {_et(v)} | {k} | {v['organo']} | {v['fecha']}" for _, k, v, *_ in _en_archivo(ind, texto, 6)] if texto else []
    partes = ["ARCHIVO LOCAL (ya leídas):\n" + ("\n".join(loc) if loc else "- sin coincidencias")]
    if solo_local:
        return partes[0]
    r = (await _con_tope([cendoj.buscar(_datos(texto, base, jurisdiccion, tipo, anyo, orden, roj, ecli, numero, fecha, max_resultados))], LENTA))[0]
    if r["estado"] != "ok":
        return partes[0] + "\n\nCENDOJ: " + _no_ok(r)
    items = _ordenar(r["items"], _datos(texto, orden=orden))[:max_resultados]
    partes.append(f"\nCENDOJ{' (' + str(anyo) + ')' if anyo else ''}: {r['total']} resultados (se muestran {len(items)}):")
    return "\n".join(partes + _formato_items(items, ind) + [_aviso_orden(r["items"], _ordenar(r["items"], _datos(texto, orden=orden)), max_resultados)])


@mcp.tool()
async def buscar_por_anios(texto: str, desde: int = 0, hasta: int = 0, max_por_anyo: int = 4,
                           minimo: int = 6, base: str = "AN", jurisdiccion: str = "") -> str:
    """Recorre años hacia atrás (de tres en tres) para ver la evolución o llegar a la doctrina antigua. Para al
    reunir 'minimo' resultados o al llegar a 'hasta'. Para seguir: desde = último año revisado - 1."""
    desde = desde or date.today().year
    hasta = hasta or max(1979, desde - 14)
    n = max(1, min(max_por_anyo, 10))
    ind, out, total, y = _cargar(), [], 0, desde
    fin = asyncio.get_running_loop().time() + 30   # no empezar otra tanda pasado este punto (freno: ~14 s por año)
    while y >= hasta and total < minimo and asyncio.get_running_loop().time() < fin:
        tanda = list(range(y, max(hasta, y - 2) - 1, -1))
        res = await _con_tope([cendoj.buscar(_datos(texto, base, jurisdiccion, anyo=a, n=n)) for a in tanda], LENTA)
        for a, r in zip(tanda, res):
            if r["estado"] == "ok":
                out.append(f"\n=== {a} ({r['total']} resultados) ===")
                out += _formato_items(_ordenar(r["items"], _datos(texto))[:n], ind, total + 1)
                total += len(r["items"][:n])
                out.append(_aviso_orden(r["items"], _ordenar(r["items"], _datos(texto)), n))
            else:
                out.append(f"\n=== {a}: {_no_ok(r)}")
        y = tanda[-1] - 1
    if y >= 1979:
        out.append(f"\n[Revisado hasta {y + 1}. Para seguir hacia atrás: desde={y}]")
    return "\n".join(out)


async def _obtener(referencia: str, hilo: str):
    """(error, clave, registro). Usa el archivo local; si no está, descarga y archiva."""
    ind = _cargar()
    k, reg = _buscar_ref(ind, referencia)
    if reg:
        if _slug(hilo) not in reg["hilos"]:  # registrar también este hilo
            reg["hilos"] = sorted(set(reg["hilos"]) | {_slug(hilo)})
            _guardar(ind)
        return None, k, reg
    url = referencia
    if not url.startswith(f"{BASE}/search/"):
        return "No está en el archivo local y no es una URL del CENDOJ. Búscala antes con buscar_sentencias.", None, None
    if cendoj.desactivado():
        return DESACTIVADO, None, None
    try:
        texto = await cendoj.documento(url)
    except cendoj.Limite:
        return LIMITE.format("lecturas"), None, None
    except cendoj.Bloqueado:
        return _no_ok({"estado": "bloqueado"}), None, None
    except cendoj.Desactivado:
        return DESACTIVADO, None, None
    except ConnectionError as e:
        return f"El CENDOJ no respondió ({e}). No es una comprobación de seguridad: repite en un momento.", None, None
    if texto is not None:
        clave, reg = _archivar(url, texto, hilo)
        return None, clave, reg
    async with _lock, async_playwright() as p:
        res = None
        if res is None:  # hace falta una persona
            ctx = await p.chromium.launch_persistent_context(
                str(PROFILE), headless=False, channel=CANAL, viewport={"width": 1100, "height": 800})
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await _abrir(page, url)
                await page.bring_to_front()
                loop = asyncio.get_event_loop()
                limite = loop.time() + ESPERA_HUMANO_S
                while res is None:
                    if loop.time() > limite:
                        return "Tiempo agotado esperando la comprobación de seguridad. Vuelve a llamar y complétala en la ventana.", None, None
                    if not await _hay_comprobacion(page):
                        res = await _pdf(page, url)
                    if res is None:
                        await page.wait_for_timeout(2000)
            finally:
                await ctx.close()
    _, texto = res
    clave, reg = _archivar(url, texto, hilo)
    return None, clave, reg


@mcp.tool()
async def leer_sentencia(referencia: str, hilo: str = "general", inicio: int = 0, max_chars: int = 20000,
                         terminos: str = "", parrafos: str = "") -> str:
    """Lee una resolución ('referencia' = URL del CENDOJ, ROJ o ECLI; 'hilo' = consulta/asunto).
    Local primero; si no está, se descarga y se archiva (solo .md). Modos: sin más, texto por tramos
    (inicio/max_chars); 'terminos' = solo los 5 mejores pasajes; 'parrafos' = '12-15' o '12' para ampliar
    contexto de los pasajes numerados. Si el CENDOJ pide comprobación de seguridad, la completa la persona."""
    err, k, reg = (await _con_tope([_obtener(referencia, hilo)], LECTURA_LENTA))[0]
    if err:
        return err
    texto = _leer_md(reg)
    cab = f"[{_et(reg)} | {k} | {reg['organo']} | {reg['fecha']} | ponente {reg['ponente']}]\n"
    return _leer_texto(cab, texto, inicio, max_chars, terminos, parrafos, _ficha(texto, reg.get("tipo", "")))


@mcp.tool()
async def buscar_pasajes(referencias: list[str], terminos: str, hilo: str = "general", max_por_sentencia: int = 3) -> str:
    """Devuelve los mejores pasajes de VARIAS sentencias (URL, ROJ o ECLI; máx. 5) para que se
    comparen entre sí. Descarga y archiva las que falten, una tras otra a ritmo humano (unos 12 s cada una).
    Cada pasaje lleva su número §."""
    out = []
    referencias = referencias[:5]
    leidas = await _con_tope([_obtener(ref, hilo) for ref in referencias], LECTURA_LENTA)
    for ref, (err, k, reg) in zip(referencias, leidas):
        if err:
            out.append(f"## {ref}\n{err}")
            continue
        texto = _leer_md(reg)
        ms = _mejores(texto, terminos, max(1, min(max_por_sentencia, 5)))
        ps = _parrafos(texto)
        voto = _voto_desde(ps)
        ap = _apartados(ps, voto)
        out.append(f"## {_et(reg)} | {k} | {reg['organo']} | {reg['fecha']} | ponente {reg['ponente']}\n" + _ficha(texto, reg.get("tipo", "")) +
                   _aviso_voto(voto) + ("\n\n".join(_numerado(n, _recorte(p_, terminos), ap) for n, p_ in ms) if ms else "Sin pasajes con esos términos."))
    out.append(_uso_cendoj())
    return "\n\n".join(out)


@mcp.tool()
def marcar_relevante(referencia: str, hilo: str, relevante: bool = True, motivo: str = "") -> str:
    """Marca (o desmarca) una sentencia archivada como relevante para un hilo. Solo
    cambia la marca (y el motivo) en el índice; el .md nunca se borra."""
    ind = _cargar()
    k, reg = _buscar_ref(ind, referencia)
    if not reg:
        return "No está en el archivo local. Léela primero con leer_sentencia."
    h = _slug(hilo)
    reg["relevante_en"] = (sorted(set(reg["relevante_en"]) | {h}) if relevante
                           else [x for x in reg["relevante_en"] if x != h])
    reg.setdefault("motivos", {})[h] = motivo
    _guardar(ind)
    return f"{_et(reg)} ({k}): {'marcada como relevante' if relevante else 'desmarcada'} en el hilo '{h}'. Tu respuesta completa al abogado va en tu último mensaje."


@mcp.tool()
def listar_archivo(hilo: str = "", solo_relevantes: bool = False) -> str:
    """Resumen rápido del archivo local (también en sentencias/INDICE.md)."""
    ind = _cargar()
    h = _slug(hilo) if hilo else ""
    filas = [f"- {_et(v)} | {k} | {v['organo']} | {v['fecha']} | hilos: {', '.join(v['hilos'])}"
             f"{' | RELEVANTE en: ' + ', '.join(v['relevante_en']) if v['relevante_en'] else ''}"
             for k, v in ind.items()
             if (not h or h in v["hilos"]) and (not solo_relevantes or v["relevante_en"])]
    return f"{len(filas)} sentencias ({INDICE_MD}):\n" + "\n".join(filas)


ENTRADA = ARCHIVO / "entrada"
RESUMENES = ARCHIVO / "resumenes"


@mcp.tool()
def importar_sentencia(archivo: str = "", hilo: str = "general") -> str:
    """Importa al archivo un PDF que el abogado haya descargado de otra fuente (otra base de datos o el
    CENDOJ completo). Pon el PDF en sentencias/entrada/ y pasa su nombre ('' = importa todos los de esa
    carpeta). Se guarda como .md igual que las demás; el PDF original no se toca."""
    ENTRADA.mkdir(parents=True, exist_ok=True)
    pdfs = [ENTRADA / archivo] if archivo else sorted(ENTRADA.glob("*.pdf"))
    if not pdfs:
        return f"No hay PDF en {ENTRADA}. Deja ahí el PDF y vuelve a llamar."
    out = []
    for f in pdfs:
        if not f.exists():
            out.append(f"{f.name}: no existe en {ENTRADA}.")
            continue
        texto = "\n".join((p.extract_text() or "") for p in PdfReader(str(f)).pages).strip()
        if len(texto) < 500:
            out.append(f"{f.name}: sin texto extraíble (¿PDF escaneado?). No se importa.")
            continue
        m = _meta(texto)
        clave = m["ecli"] or (m["roj"] if m["roj"] != "SIN_ROJ" else f"IMPORTADA {f.stem}")
        ind = _cargar()
        prev = ind.get(clave, {})
        reg = {**m, "url": prev.get("url", f"archivo-local:{f.name}"),
               "hilos": sorted(set(prev.get("hilos", [])) | {_slug(hilo)}),
               "relevante_en": prev.get("relevante_en", []), "motivos": prev.get("motivos", {}),
               "leida": prev.get("leida") or date.today().isoformat(), "md": f"{_slug(clave)}.md"}
        (MD / reg["md"]).write_text(_md_texto(reg, texto), "utf-8")
        ind[clave] = reg
        _guardar(ind)
        aviso = "" if m["roj"] != "SIN_ROJ" else " (sin ROJ en el texto: revisa órgano/fecha en la ficha)"
        out.append(f"{f.name}: importada como '{clave}' en el hilo '{_slug(hilo)}'{aviso}.")
    return "\n".join(out)


@mcp.tool()
def guardar_resumen(hilo: str, contenido_md: str) -> str:
    """Guarda el resumen de un asunto en sentencias/resumenes/<hilo>.md (Markdown). Debe indicar qué
    citas están verificadas en origen y cuáles no, y qué búsquedas de jurisprudencia contraria se hicieron."""
    RESUMENES.mkdir(parents=True, exist_ok=True)
    f = RESUMENES / f"{_slug(hilo)}.md"
    f.write_text(contenido_md, "utf-8")
    return f"Resumen guardado en {f}. Tu respuesta completa al abogado va en tu último mensaje."


# ---------- legislación y BOE (datos abiertos; módulo boe.py) ----------
@mcp.tool()
async def buscar_articulo(ley: str, articulo: str, fecha: str = "", max_chars: int = 12000) -> str:
    """Texto VIGENTE y literal de un artículo o disposición de legislación consolidada del BOE.
    ley: sigla (CC, LEC, LECrim, CP, ET, CE, LOPJ, LAU, LPH, LH, LSC, TRLC, LGT, LPAC…), nombre ('Código Civil'),
    número ('Ley 29/1994', 'Real Decreto Legislativo 2/2015') o identificador BOE-A-….
    articulo: '1.6' (art. 1, apartado 6), '92 bis', '1.101' (=1101), 'DT 2ª', 'disposición adicional primera'.
    fecha (opcional, AAAA-MM-DD): redacción vigente a esa fecha (útil para hechos antiguos). Devuelve la fecha
    desde la que rige esa redacción, la norma que la dio, el historial de versiones y avisos (derogación,
    reforma futura, consolidación incompleta). Si no existe, lo dice."""
    try:
        return boe.formatear_articulo(await boe.articulo(ley, articulo, fecha), max(1000, max_chars))
    except boe.BoeError as e:
        return f"No verificado: {e}"


@mcp.tool()
async def buscar_boe(consulta: str, desde: str = "", hasta: str = "", limite: int = 10, orden: str = "relevancia") -> str:
    """Busca NORMAS CONSOLIDADAS del BOE (leyes, reales decretos, órdenes… estatales y autonómicas) por palabras del
    título, con filtro de fecha de publicación (AAAA-MM-DD o DD/MM/AAAA). Una frase entre comillas se busca
    entera; '29/1994' busca por número oficial. orden='relevancia' o 'fecha' (más recientes primero).
    No cubre resoluciones ni anuncios no consolidados: para eso, sumario_boe/leer_boe."""
    toks = re.findall(r'"[^"]+"|\S+', consulta)
    partes = []
    for t in toks:
        if re.fullmatch(r"\d{1,4}/\d{4}", t):
            partes.append(f'numero_oficial:"{t}"')
        elif len(t.strip('"')) >= 3 or t.startswith('"'):
            partes.append(f"titulo:({t})" if t.startswith('"') else f"titulo:({boe.norm(t)})")
    if not partes:
        return "Indica algo que buscar (palabras del título o un número como 29/1994)."
    d1, d2 = boe.fecha_iso(desde), boe.fecha_iso(hasta)
    if (desde and not d1) or (hasta and not d2):
        return "Fecha no válida. Usa AAAA-MM-DD o DD/MM/AAAA."
    if d1 or d2:
        partes.append(f"fecha_publicacion:[{boe.f8(d1) if d1 else '00000101'} TO {boe.f8(d2) if d2 else '99991231'}]")
    try:
        hits = await boe.buscar_normas(" AND ".join(partes), max(1, min(limite, 30)), "fecha" if orden == "fecha" else "")
    except boe.BoeError as e:
        return f"No verificado: {e}"
    if not hits:
        return "Sin resultados en la legislación consolidada del BOE (no significa que la norma no exista: puede no estar consolidada)."
    out = [f"{len(hits)} normas (legislación consolidada del BOE):"]
    fichas = await asyncio.gather(*(boe._metadatos(h["identificador"]) for h in hits), return_exceptions=True)
    for h, ficha in zip(hits, fichas):
        h = {**h, **(ficha if isinstance(ficha, dict) else {})}  # la ficha de búsqueda no trae el estado de derogación
        marcas = []
        if h.get("estatus_derogacion") == "S":
            marcas.append(f"DEROGADA ({boe.bonita(h.get('fecha_derogacion', ''))})")
        if h.get("estatus_anulacion") == "S":
            marcas.append("ANULADA judicialmente")
        if h.get("vigencia_agotada") == "S":
            marcas.append("vigencia agotada")
        out.append(f"- {h['identificador']} · {(h.get('rango') or {}).get('texto', '')} · {(h.get('ambito') or {}).get('texto', '')} · "
                   f"publicada {boe.bonita(h.get('fecha_publicacion', ''))}" + (f" · {', '.join(marcas)}" if marcas else "") +
                   f"\n  {h['titulo']}\n  {h.get('url_html_consolidada', '')}")
    return "\n".join(out)


@mcp.tool()
async def sumario_boe(fecha: str, seccion: str = "", contiene: str = "", max_items: int = 60) -> str:
    """Qué se publicó en el BOE un día (AAAA-MM-DD o DD/MM/AAAA). seccion: código (1, 2A, 2B, 3, 4, 5A, 5B, 5C, T) o
    parte de su nombre ('disposiciones generales'); contiene: palabra que deba aparecer en el título,
    departamento o epígrafe. Cada ítem trae su identificador BOE-A-… para leer_boe."""
    try:
        sm = await boe.sumario(fecha)
    except boe.BoeError as e:
        return f"No verificado: {e}"
    if not sm:
        return f"No hay sumario del BOE para {fecha} (el BOE no se publica los domingos ni festivos nacionales, o aún no está publicado)."
    its = boe.items_sumario(sm)
    if seccion:
        sn = boe.norm(seccion)
        its = [i for i in its if i["seccion"].split(" ", 1)[0].lower() == sn or sn in boe.norm(i["seccion"])]
    if contiene:
        cn = boe.norm(contiene)
        its = [i for i in its if cn in boe.norm(" ".join((i["titulo"], i["departamento"], i["epigrafe"])))]
    if not its:
        return "Sin ítems con esos filtros en ese día."
    out, ult = [f"BOE {boe.fecha_iso(fecha)}: {len(its)} ítems" + (f" (se muestran {max_items})" if len(its) > max_items else "") + "."], None
    for i in its[:max(1, max_items)]:
        enc = (i["seccion"], i["departamento"])
        if enc != ult:
            out.append(f"\n## {i['seccion']} · {i['departamento']}")
            ult = enc
        out.append(f"- {i['identificador']} · {i['titulo'][:300]}" + (f"  [{i['epigrafe']}]" if i["epigrafe"] else ""))
    return "\n".join(out)


@mcp.tool()
async def leer_boe(identificador: str, inicio: int = 0, max_chars: int = 20000, terminos: str = "") -> str:
    """Lee una disposición publicada en el BOE por su identificador (BOE-A-2026-25476; también BOE-B/S/T-…).
    Devuelve ficha (rango, fechas, enlace) y el texto por tramos (inicio/max_chars), o con 'terminos' los 5 mejores
    pasajes numerados. Es el texto tal como se publicó: para el texto VIGENTE de una norma usa buscar_articulo."""
    try:
        d = await boe.disposicion(identificador.strip())
    except boe.BoeError as e:
        return f"No verificado: {e}"
    cab = (f"[{d['id']} · {d['rango']} {d['numero_oficial']} · {d['departamento']} · publicada {boe.bonita(d['publicacion'])}"
           f"{' · DEROGADA' if d['derogacion'] == 'S' else ''}]\n{d['titulo']}\nEnlace: {d['url']}\n")
    if not d["texto"]:
        return cab + "El BOE no trae texto en XML para este ítem; abre el enlace (puede ser solo PDF)."
    if terminos:
        ms = _mejores(d["texto"], terminos, 5)
        return cab + (("\n\n".join(f"[§{n}] {p_}" for n, p_ in ms)) if ms else "Sin pasajes con esos términos.")
    return cab + "\n" + _trozo(d["texto"], max(0, inicio), max(1000, max_chars))


@mcp.tool()
async def verificar_escrito(texto: str, incluir_texto: bool = False) -> str:
    """Comprueba las citas de un escrito (demanda, recurso, dictamen…). ARTÍCULOS (art. 1.6 CC, arts. 1101 y 1103 del
    Código Civil, art. 24 CE…): consulta el BOE y dice si existe, desde cuándo rige su redacción vigente, si consta
    derogado o con reforma futura, y si el apartado citado existe. SENTENCIAS (ECLI, 'STS 1273/2026'): solo se miran en
    el archivo local; las que no están se marcan NO VERIFICADAS (no se descargan en bloque: léelas con buscar_sentencias
    y leer_sentencia). NO comprueba que el contenido atribuido a cada artículo o sentencia sea cierto, ni expande
    rangos ('arts. 1 a 5': solo los extremos). incluir_texto=True añade el texto vigente de cada artículo."""
    arts = boe.extraer_citas_articulos(texto)
    casos = boe.extraer_citas_sentencias(texto)
    if not arts and not casos:
        return "No he encontrado citas de artículos ni de sentencias en el texto (formatos: 'art. 1.6 CC', 'STS 123/2026', 'ECLI:ES:TS:…')."

    async def una(c):
        if not c["ley_texto"]:
            return c, None, "?: la cita no indica la norma junto al artículo (revísala a mano)."
        try:
            return c, await boe.articulo(c["ley_texto"], c["articulo"]), ""
        except boe.BoeError as e:
            return c, None, f"✖ no verificada: {str(e).splitlines()[0]}"
    for ley in dict.fromkeys(c["ley_texto"] for c in arts if c["ley_texto"]):  # una vez por norma, sin repetir descargas
        try:
            await boe.indice((await boe.resolver_norma(ley))["identificador"])
        except boe.BoeError:
            pass
    res = await asyncio.gather(*(una(c) for c in arts))
    out = [f"VERIFICACIÓN (BOE a {date.today().isoformat()}). Artículos citados: {len(arts)}; sentencias citadas: {len(casos)}."]
    if arts:
        out.append("\nARTÍCULOS")
    for c, r, msg in res:
        rg = " (rango: se comprueba solo este extremo)" if c.get("rango") else ""
        if r is None:
            out.append(f"- {c['literal']}{rg} → {msg}")
            continue
        m, ident = r["meta"], r["meta"]["identificador"]
        corto = boe.clave_alias(c["ley_texto"]) or c["ley_texto"]
        nombre = f"{corto} · {m['titulo'][:90].rstrip('.')} ({ident})"
        if r["estado"] == "no_existe":
            out.append(f"- ✖ {c['literal']}{rg} → NO EXISTE en {nombre}.")
            continue
        if r["estado"] == "caducado":
            out.append(f"- ✖ {c['literal']}{rg} → el bloque del artículo CADUCÓ el {boe.bonita(r['caducado_el'])} en {nombre}: no lo des por vigente.")
            continue
        if r["estado"] == "no_vigente_a_fecha":
            out.append(f"- ? {c['literal']}{rg} → sin redacción vigente a hoy en {nombre}.")
            continue
        v = r["version"]
        notas = []
        if r.get("derogado"):
            notas.append("✖ CONSTA DEROGADO/sin contenido")
        notas += [f"⚠ {a}" for a in boe.avisos_norma(m)]
        if r["futuras"]:
            notas.append("⚠ hay redacción futura: " + ", ".join(boe.bonita(x["vigencia"]) for x in r["futuras"]))
        ap = r["art"].get("apartado")
        if ap and not any(re.match(rf"\s*{ap}[.)]\s", p_) for p_ in v["cuerpo"]):
            notas.append(f"? no localizo un párrafo numerado «{ap}.»: comprueba el apartado")
        marca = "✔" if not any(n.startswith(("✖", "⚠")) for n in notas) else "⚠"
        out.append(f"- {marca} {c['literal']}{rg} → existe en {nombre}; redacción vigente desde {boe.bonita(v['vigencia'])} "
                   f"(dada por {v['norma']})" + ("; " + "; ".join(notas) if notas else "") + f". {boe.url_bloque(ident, r['bloque']['id'])}")
        if incluir_texto:
            out.append("    " + "\n    ".join(v["cuerpo"])[:3000])
    if casos:
        ind = _cargar()
        out.append("\nSENTENCIAS (solo archivo local; nada se descarga)")
        for c in casos:
            k, reg = _buscar_ref(ind, c["ref"])
            if reg:
                out.append(f"- ✔ {c['ref']} → leída en origen: {_et(reg)} · {k} · {reg['organo']} · {reg['fecha']}")
            else:
                out.append(f"- ✖ {c['ref']} → NO VERIFICADA: no está en el archivo local. Búscala con buscar_sentencias y léela antes de afirmar nada de ella.")
    out.append("\nLÍMITES: solo se comprueba existencia, vigencia y archivo local; no que el contenido citado sea exacto ni que la "
               "reforma atribuida sea la correcta. Solo se detectan citas con «art./arts./artículo» seguido de la norma (no «el 217 LEC» "
               "suelto, ni «art. 24 CE y 217 LEC»: el segundo número se pierde). Las citas sin norma indicada o ambiguas van marcadas «?»/«no verificada».")
    return "\n".join(out)


# ---------- Tribunal Constitucional y TJUE (módulo tribunales.py; sin captcha) ----------
OTRAS = ARCHIVO / "otras"


@mcp.tool()
async def buscar_tc(texto: str = "", tipo: str = "", numero: str = "", anyo: str = "", desde: str = "", hasta: str = "",
                    donde: str = "3", max_resultados: int = 10) -> str:
    """Busca en el Tribunal Constitucional (HJ, buscador oficial; sin captcha). Por número y año (numero='31', anyo='2010',
    tipo='SENTENCIA'|'AUTO'|'DECLARACION'), por fechas (DD/MM/AAAA) o por texto. donde: 3=fundamentos (por defecto),
    0=todo el texto, 4=fallo, 5=votos particulares, 8=extractos. Devuelve título, proceso y el id para leer_tc. El TC
    puede devolver resultados aproximados si no hay coincidencia exacta: comprueba el título de cada uno."""
    if not any((texto, numero, anyo, desde, hasta)):
        return "Indica texto, número/año o fechas."
    try:
        tot, its = await tribunales.tc_buscar(texto, tipo, numero, anyo, desde, hasta, donde, max_resultados)
    except Exception as e:  # el formulario del TC es JavaScript: cualquier fallo se cuenta sin inventar
        return f"No verificado: la consulta al TC falló ({type(e).__name__}: {str(e)[:150]})."
    if not its:
        return "El TC no devuelve resultados para esa búsqueda."
    out = [f"TC: {tot if tot is not None else '?'} resultados (se muestran {len(its)}):"]
    for i, it in enumerate(its, 1):
        ident = re.search(r"/Show/(\d+)", it["href"])
        out.append(f"\n{i}. {it['titulo']}\n   id HJ: {ident[1] if ident else '?'} · " + " | ".join(x[:220] for x in it["info"][:3]) +
                   f"\n   URL: {tribunales.TC_BASE}{it['href']}")
    return "\n".join(out)


@mcp.tool()
async def leer_tc(referencia: str, inicio: int = 0, max_chars: int = 20000, terminos: str = "", parrafos: str = "") -> str:
    """Lee una resolución del Tribunal Constitucional. referencia: 'STC 31/2010', 'ATC 107/2022', 'ECLI:ES:TC:2010:31',
    el id de HJ o su URL. Se guarda copia local (sentencias/otras/). Modos como leer_sentencia: por tramos, 'terminos'
    (5 mejores pasajes) o 'parrafos' ('12-15'). Cita siempre tipo, número/año, fecha y ECLI."""
    try:
        d = await tribunales.tc_leer(referencia.strip(), OTRAS)
    except tribunales.FuenteError as e:
        return f"No verificado: {e}"
    except Exception as e:
        return f"No verificado: la lectura del TC falló ({type(e).__name__}: {str(e)[:150]})."
    cab = f"[TC · {d['titulo']} · {d['ecli']} · {d['url']} · {'copia local' if d['local'] else 'leída del TC'}]\n"
    return _leer_texto(cab, d["texto"], inicio, max_chars, terminos, parrafos)


@mcp.tool()
async def buscar_tjue(texto: str, tipo: str = "sentencia", desde: str = "", hasta: str = "", max_resultados: int = 10) -> str:
    """Busca resoluciones del Tribunal de Justicia de la UE y del Tribunal General en el registro oficial de la UE (CELLAR).
    OJO: busca solo en el TÍTULO y resumen oficiales (todas las palabras deben aparecer), no en el texto íntegro: usa
    términos de la materia ('cláusulas abusivas hipoteca', 'Google Spain'). tipo: sentencia | auto | conclusiones | todos.
    desde/hasta: AAAA-MM-DD. Devuelve CELEX y ECLI para leer_tjue; para localizar pasajes, léela con 'terminos'."""
    try:
        rows = await tribunales.tjue_buscar(texto, tipo, desde, hasta, max_resultados)
    except tribunales.FuenteError as e:
        return f"No verificado: {e}"
    if not rows:
        return "Sin resultados en el título/resumen (prueba con menos palabras o sinónimos; no equivale a que no exista)."
    out = [f"TJUE/TG (búsqueda en título y resumen; {len(rows)} resultados, más recientes primero):"]
    for i, r in enumerate(rows, 1):
        out.append(f"\n{i}. {r['c']} · {r['d']} · {r.get('e', 'sin ECLI')}\n   {r['t'].replace('#', ' · ')[:420]}\n   {tribunales.EURLEX}?uri=CELEX:{r['c']}")
    return "\n".join(out)


@mcp.tool()
async def leer_tjue(referencia: str, inicio: int = 0, max_chars: int = 20000, terminos: str = "", parrafos: str = "") -> str:
    """Lee en español una resolución del TJUE/TG desde EUR-Lex. referencia: CELEX (62012CJ0131), número de asunto
    ('C-131/12' = sentencia del TJ, 'T-123/19' = del TG) o ECLI:EU:C:2014:317. Autos y conclusiones: usa su CELEX
    (…CO…, …CC…). Copia local en sentencias/otras/. Modos: tramos, 'terminos' (5 mejores pasajes) o 'parrafos'."""
    try:
        d = await tribunales.tjue_leer(referencia, OTRAS)
    except tribunales.FuenteError as e:
        return f"No verificado: {e}"
    cab = f"[UE · CELEX {d['celex']} · {d['url']} · {'copia local' if d['local'] else 'leída en EUR-Lex'}]\n"
    return _leer_texto(cab, d["texto"], inicio, max_chars, terminos, parrafos)


# ---------- DGT (módulo dgt.py; PETETE, solo listado) ----------
@mcp.tool()
async def buscar_dgt(texto: str = "", normativa: str = "", cuestion: str = "", hechos: str = "", num: str = "",
                     desde: str = "", hasta: str = "", tipo: str = "vinculantes", pagina: int = 1) -> str:
    """Busca consultas tributarias de la Dirección General de Tributos (PETETE, 1997-hoy). Devuelve SOLO el listado: nº de
    consulta, hechos y cuestión planteada (más recientes primero) y el enlace a la web. NO devuelve la contestación: la web
    la sirve con autenticación y no se sortea; el abogado debe leerla en el enlace. tipo='vinculantes' (V…, vinculan a la
    Administración en el caso consultado) o 'generales'. Criterios combinables con Y: texto libre, normativa ('Ley 29/1994'),
    cuestion, hechos, num ('V2645-25'), desde/hasta (AAAA-MM-DD). 20 por página (pagina=2…). Acota con fechas: las
    búsquedas amplias pueden agotar el tiempo del servidor. Es doctrina administrativa, no jurisprudencia."""
    try:
        r = await dgt.buscar(texto, normativa, cuestion, hechos, num, desde, hasta, tipo, pagina)
    except dgt.DgtError as e:
        return f"No verificado: {e}"
    if not r["items"]:
        return f"DGT ({tipo}): sin resultados con esos criterios. No prueba que no exista doctrina: prueba otras palabras o amplía fechas."
    out = [f"DGT · consultas {tipo}: {r['total']} resultados (página {r['pagina']} de {r['paginas']}, más recientes primero). "
           "Solo listado: la contestación debe leerse en PETETE."]
    for i in r["items"]:
        out.append(f"\n- {i['num']}\n  Hechos: {i['hechos'][:500]}\n  Cuestión: {i['cuestion'][:400]}\n  Leer: {i['url']}")
    return "\n".join(out)


# ---------- Convenios colectivos (módulo regcon.py; REGCON, solo listado) ----------
@mcp.tool()
async def buscar_convenio(denominacion: str = "", codigo: str = "", todas_palabras: bool = True, naturaleza: str = "",
                          vigencia: str = "", desde: str = "", hasta: str = "", pagina: int = 1) -> str:
    """Busca trámites del Registro de Convenios Colectivos (REGCON, Ministerio de Trabajo; consulta pública, convenios desde
    01/10/2010). Devuelve SOLO el listado: código del convenio, denominación, tipo de trámite, autoridad laboral, fecha de
    inscripción/publicación y vigencia. NO devuelve el texto ni las tablas salariales (léelos en el BOE, el boletín provincial o
    REGCON). Escribe la denominación CON tildes ('hostelería'). Varios trámites comparten el mismo código (revisiones, actas,
    denuncias). naturaleza: convenio, adhesion, laudo, mediacion, fin_huelga, extension, acuerdo_marco, sectorial,
    interprofesional, plan_igualdad, inaplicacion. vigencia: no_denunciado, denunciado, derogado, anulado, plan_vigente,
    plan_finalizado. desde/hasta (AAAA-MM-DD) filtran por fecha de inscripción. 15 por página (pagina=2…). 'Derogado' o
    'denunciado' en el registro no equivale a ultraactividad ni a pérdida de vigencia: eso se analiza con el art. 86 ET y el propio texto."""
    try:
        r = await regcon.buscar(denominacion, codigo, todas_palabras, naturaleza, vigencia, desde, hasta, pagina)
    except regcon.RegconError as e:
        return f"No verificado: {e}"
    if not r["items"]:
        return ("REGCON: sin resultados con esos criterios. Prueba con tildes, otras palabras (todas_palabras=false) o sin filtros; "
                "no prueba que no exista el convenio (los anteriores a 01/10/2010 están en otro registro de la web).")
    out = [f"REGCON: {r['total']} trámites (página {r['pagina']} de {r['paginas']}). Solo listado: el texto debe leerse en BOE/boletín/REGCON."]
    for i in r["items"]:
        out.append(f"\n- {i['codigo']} · {i['denominacion']}\n  {i['tramite']} · {i['autoridad']} · inscrito/publicado {i['inscripcion']} · vigencia {i['vigencia_desde']} a {i['vigencia_hasta']}")
    out.append("\nEnlace: https://expinterweb.mites.gob.es/regcon/pub/consultaPublicaEstatal (consulta por código).")
    return "\n".join(out)


# ---------- Catastro (módulo catastro.py; datos no protegidos) ----------
@mcp.tool()
async def consulta_catastro(referencia: str = "", provincia: str = "", municipio: str = "", calle: str = "", numero: str = "",
                            sigla: str = "CL", bloque: str = "", escalera: str = "", planta: str = "", puerta: str = "") -> str:
    """Datos catastrales NO protegidos de un inmueble, del servicio público oficial de la Sede Electrónica del Catastro.
    Indica 'referencia' (14 caracteres = parcela; 20 = inmueble concreto) o bien provincia + municipio + calle (sin el tipo de
    vía) + número, con 'sigla' del tipo de vía (CL calle, AV avenida, PZ plaza, CM camino…) y, si procede, bloque/escalera/
    planta/puerta. Devuelve dirección, uso, superficie construida, año de construcción, coeficiente de participación y, por
    referencia de 20 caracteres, parcela, suelo y construcciones. NO devuelve titular, valor catastral ni cargas. El Catastro
    es un registro fiscal-descriptivo: NO prueba la titularidad ni los linderos jurídicos (Registro de la Propiedad) y su
    superficie puede diferir de la registral o de la real. Si hay varios inmuebles se listan (parcela o dirección sin planta/puerta)."""
    try:
        if referencia.strip():
            r = await catastro.por_referencia(referencia)
        else:
            r = await catastro.por_direccion(provincia, municipio, calle, numero, sigla, bloque, escalera, planta, puerta)
    except catastro.CatastroError as e:
        return f"No verificado: {e}"
    if not r:
        return "Catastro: sin inmuebles para esos datos."
    out = [f"Catastro (datos no protegidos): {len(r)} inmueble(s)." + (" Concreta planta/puerta o usa la referencia de 20 caracteres para el detalle." if len(r) > 1 else "")]
    for i in r[:40]:
        out.append(f"\n- {i['rc']} · {i['direccion']}\n  Uso: {i['uso']} · superficie construida: {i['superficie_m2']} m² · participación: {i['participacion']} % · año: {i['anio']}")
        if i.get("parcela"):
            cons = i.get("construcciones") or []
            tot = sum(int(re.sub(r"\D", "", c["m2"]) or 0) for c in cons)
            out.append(f"  Clase: {i.get('clase','')} · parcela: {i['parcela']} · suelo: {i.get('suelo_m2','')} m² · plano: {i.get('plano','')}")
            if cons:
                out.append(f"  Construcciones ({len(cons)}; suma {tot} m²): " + "; ".join(f"{c['uso']} {c['m2']} m²" for c in cons[:8]) + (" …" if len(cons) > 8 else ""))
    if len(r) > 40:
        out.append(f"\n[Se muestran 40 de {len(r)}]")
    out.append("\nFuente: Sede Electrónica del Catastro. No acredita titularidad ni superficie registral.")
    return "\n".join(out)


# ---------- BORME (módulo borme.py; datos abiertos del BOE) ----------
BORME_DIR = ARCHIVO / "borme"


@mcp.tool()
async def buscar_empresa_mercantil(nombre: str, desde: str = "", hasta: str = "", provincia: str = "", max_dias: int = 30) -> str:
    """Busca una sociedad en el BORME (actos inscritos, otros actos y anuncios) recorriendo los días publicados, de 'hasta'
    (por defecto hoy) hacia atrás hasta 'desde' (AAAA-MM-DD; por defecto max_dias antes). Indica 'provincia' (p. ej.
    'Madrid', 'Álava'): sin ella hay que abrir ~30-50 documentos por día y el alcance será menor. NO es una ficha viva del
    Registro Mercantil: solo muestra lo PUBLICADO en el rango revisado (ceses, nombramientos, constitución, disolución,
    datos registrales…); que no salga nada no prueba que no exista ni que no haya actos. Si el resultado queda
    'incompleto', sigue con hasta=<último día revisado - 1>. Datos de personas: uso conforme a la finalidad de la publicidad registral."""
    hasta_iso = borme.fecha_iso(hasta) if hasta else date.today().isoformat()
    desde_iso = borme.fecha_iso(desde) if desde else (date.fromisoformat(hasta_iso) - timedelta(days=max(1, min(max_dias, 366)))).isoformat()
    if not hasta_iso or not desde_iso:
        return "Fecha no válida. Usa AAAA-MM-DD o DD/MM/AAAA."
    try:
        r = await borme.buscar_empresa(nombre, desde_iso, hasta_iso, provincia, BORME_DIR)
    except borme.BormeError as e:
        return f"No verificado: {e}"
    out = [f"BORME · «{nombre}»{' · ' + provincia if provincia else ''} · {desde_iso} a {hasta_iso}: {len(r['hallazgos'])} hallazgos "
           f"(días revisados: {r['revisados']}; documentos descargados ahora: {r['descargas']})."]
    for h in r["hallazgos"]:
        out.append(f"\n- {h['fecha']} · sección {h['seccion']} · {h['empresa']}" + (f" (nº {h['num']}, {h['provincia']})" if h.get("num") else "") +
                   f"\n  {' '.join(h['actos'])[:900]}\n  Documento: {h['id']} · {h['pdf']}")
    if r["incompleto"] and r["ultimo"]:
        out.append(f"\n[INCOMPLETO: se paró por el tope de descargas. Revisado hasta {r['ultimo']}. Para seguir: hasta={(date.fromisoformat(r['ultimo']) - timedelta(days=1)).isoformat()}]")
    if r["sin_provincia"] and r["hallazgos"] == []:
        out.append("\nSin hallazgos en lo revisado. Prueba con 'provincia' (la del domicilio social) y un rango mayor; el nombre debe coincidir con el publicado (sin la forma social).")
    return "\n".join(out)


@mcp.tool()
async def sumario_borme(fecha: str, seccion: str = "", contiene: str = "", max_items: int = 80) -> str:
    """Ítems del BORME de un día (AAAA-MM-DD). seccion: A (actos inscritos, uno por provincia), B (otros actos publicados)
    o C (anuncios y avisos legales: convocatorias de juntas, fusiones, disoluciones, concursos… con el nombre de la sociedad
    en el título). contiene: texto que debe aparecer en el título (provincia o sociedad). Cada ítem trae su identificador
    para leer_borme."""
    iso = borme.fecha_iso(fecha)
    if not iso:
        return "Fecha no válida. Usa AAAA-MM-DD o DD/MM/AAAA."
    try:
        sm = await borme.sumario(iso, BORME_DIR)
    except borme.BormeError as e:
        return f"No verificado: {e}"
    if not sm:
        return f"No hay BORME publicado el {iso} (domingo, festivo o día aún no publicado)."
    its = [i for i in sm if (not seccion or i["seccion"].upper() == seccion.upper()) and (not contiene or borme.norm(contiene) in borme.norm(i["titulo"]))]
    if not its:
        return "Sin ítems con esos filtros."
    out = [f"BORME {iso}: {len(its)} ítems" + (f" (se muestran {max_items})" if len(its) > max_items else "") + "."]
    for i in its[:max(1, max_items)]:
        out.append(f"- {i['id']} · {i['seccion']} · {i['titulo'][:160]}")
    return "\n".join(out)


@mcp.tool()
async def leer_borme(identificador: str, contiene: str = "", inicio: int = 0, max_chars: int = 20000) -> str:
    """Lee un ítem del BORME (BORME-A-2026-233-28, BORME-C-2026-6554). En los de actos inscritos (A/B), 'contiene' deja solo
    las sociedades cuyo nombre o actos lo mencionen (p. ej. el nombre de la empresa o de un administrador). Texto tal como
    se publicó; cita siempre identificador y fecha."""
    try:
        d = await borme.item(identificador.strip(), BORME_DIR)
    except borme.BormeError as e:
        return f"No verificado: {e}"
    except Exception as e:
        return f"No verificado: respuesta del BOE ilegible ({type(e).__name__})."
    m = d["meta"]
    ents = d["entradas"]
    if contiene:
        c = borme.norm(contiene)
        ents = [e for e in ents if c in borme.norm(e["nombre"] + " " + " ".join(e["actos"]))]
        if not ents:
            return f"[{m['id']} · {m['titulo']} · {m['fecha']}] Ninguna entrada menciona «{contiene}». ({len(d['entradas'])} entradas en el documento.)"
    cuerpo = "\n\n".join((f"{e['num']} - " if e["num"] else "") + f"{e['nombre']}\n" + "\n".join(e["actos"]) for e in ents)
    return f"[{m['id']} · sección {m['seccion']} · {m['titulo']} · publicado {m['fecha']} · {m['pdf']}]\n" + _trozo(cuerpo, max(0, inicio), max(1000, max_chars))


if __name__ == "__main__":
    mcp.run()
