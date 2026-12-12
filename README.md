# jurisprudencia-local (BETA, versión en pruebas)

Servidor MCP local para buscar y leer resoluciones del CENDOJ, con archivo propio.
Orden de consulta: **1) archivo local, 2) CENDOJ**. La comprobación de seguridad
(captcha), si el CENDOJ la pide, la completa la persona en una ventana; el
servidor no la resuelve.

## Método (lo decide la IA; el abogado resuelve las dudas)
1. `buscar_sentencias`: archivo local + CENDOJ. Cada resultado trae **fragmentos** alrededor de
   las palabras buscadas y la etiqueta YA ARCHIVADA si ya la tenemos.
2. `buscar_pasajes(referencias, terminos)`: los mejores pasajes (§ numerados) de varias
   sentencias a la vez, para compararlos. Descarga y archiva solo las que falten.
3. `leer_sentencia(..., parrafos="12-15")` para ampliar contexto; sin más, lectura por tramos.
4. `marcar_relevante(referencia, hilo, relevante, motivo)`: registra la decisión y el porqué.
Si hay dudas reales (criterios contradictorios, hechos no equiparables, varias igual de válidas),
la IA debe preguntar al abogado antes de decidir (va en las instrucciones del servidor).

## Legislación y BOE (módulo `boe.py`, datos abiertos del BOE; sin captcha)
- `buscar_articulo(ley, articulo, fecha)`: texto vigente y literal de un artículo o disposición de la
  legislación consolidada, con fecha desde la que rige, norma que dio la redacción, historial de versiones y
  avisos (derogación, reforma futura, consolidación incompleta). `ley` = sigla (CC, LEC, ET, CE…), nombre,
  'Ley 29/1994' o BOE-A-…; se resuelve siempre contra la API del BOE (no hay identificadores fijados a mano).
- `buscar_boe`: normas consolidadas por título/número y fecha. `sumario_boe`: qué se publicó un día.
  `leer_boe`: una disposición publicada, por tramos o por términos.
- `verificar_escrito(texto)`: comprueba que los artículos citados existen y están vigentes, y qué sentencias
  citadas están leídas en origen en el archivo local (no descarga nada). No comprueba que el contenido
  atribuido sea exacto: eso lo hace el abogado leyendo el texto.
- La búsqueda de una resolución por ECLI/ROJ ya está en `buscar_sentencias` (parámetros `ecli`, `roj`, `numero`+`fecha`).
- Dependencias: `httpx` (viene con `mcp`). Tras actualizar, reconecta el conector para ver las herramientas nuevas.

## TC y TJUE (módulo `tribunales.py`; sin captcha)
- `buscar_tc` / `leer_tc`: Tribunal Constitucional (buscador oficial HJ). Lee por 'STC 31/2010', 'ATC 107/2022' o ECLI:ES:TC:….
- `buscar_tjue` / `leer_tjue`: TJUE y Tribunal General (registro CELLAR + texto en EUR-Lex). La búsqueda es solo por título y
  resumen oficiales, no por texto íntegro; el texto se lee por CELEX, 'C-131/12' o ECLI:EU:….
- Las resoluciones leídas se copian a `sentencias/otras/`. Mismas reglas de uso que el resto: solo lo leído a petición.

## BORME (módulo `borme.py`; datos abiertos del BOE, sin captcha)
- `buscar_empresa_mercantil(nombre, provincia, desde, hasta)`: actos publicados de una sociedad (constitución, ceses y
  nombramientos, disolución, anuncios…). No hay buscador por empresa en la API: se recorren los sumarios diarios y se guardan en
  `sentencias/borme/` (cada día se baja una vez). Con `provincia` es rápido; sin ella abre ~30-50 documentos por día.
- `sumario_borme(fecha, seccion, contiene)` y `leer_borme(identificador, contiene)`.
- Límites: solo lo publicado desde 2009 en el rango revisado; no es la ficha viva del Registro Mercantil (para eso, nota simple
  del Registro, que es de pago). No sale nada ≠ no existe.

## Archivo (`sentencias/`, o la ruta de `JURIS_ARCHIVO`)
- `md/`: una sentencia por .md (base de datos; nunca se borra). **No se guardan PDF**:
  cada ficha y el índice llevan el enlace al CENDOJ para descargarlo si se quiere.
- `INDICE.md`: índice legible que se regenera solo: relevantes, por hilo y por fecha.
- `indice.json`: índice para la herramienta (fuente de verdad de hilos y relevancia).

## Uso y límites
- Solo se archiva lo que se lee a petición. No hay rastreos ni descargas masivas.
- El aviso legal del CENDOJ permite la consulta para uso particular y prohíbe
  usos comerciales, la descarga masiva y la reutilización para bases de datos
  sin su procedimiento. **No compartas ni copies la carpeta `sentencias/` a otras
  personas ni la uses comercialmente** sin autorización del CENDOJ.

## Conectar a Claude Code
    claude mcp add jurisprudencia -- "<ruta>/.venv/bin/python" "<ruta>/server.py"

## DGT (consultas tributarias, solo listado)
`buscar_dgt` (módulo `dgt.py`): consulta el buscador público PETETE sin captcha. Devuelve nº de consulta, hechos, cuestión planteada y
enlace; 20 por página, más recientes primero; filtros combinables (texto, normativa, cuestión, hechos, nº, fechas; vinculantes o generales).
NO lee la contestación: `/consultas/do/document` responde 401 (autenticación HTTP) también en un navegador normal y no se sortea.
Probado el 2026-12-05 con respuestas reales (filtros, fechas, orden y paginación); la herramienta quedó probada de extremo a extremo tras una caída puntual (502) del servidor. Backup previo: `server.py.bak-dgt`.

## Convenios colectivos (REGCON, solo listado)
`buscar_convenio` (módulo `regcon.py`): consulta pública del Registro de Convenios Colectivos, sin captcha. Lista trámites (código, denominación,
tipo, autoridad laboral, fechas, vigencia) con filtros y paginación (15 por página). NO abre el detalle (incluye datos personales de quien registró
el trámite) ni descarga textos; la búsqueda en textos de la web devuelve vacío fuera del navegador y no se fuerza. Backup previo: `server.py.bak-regcon`.

## Catastro (datos no protegidos)
`consulta_catastro` (módulo `catastro.py`): servicio público oficial OVCCallejero (JSON, sin captcha) por referencia catastral (14/18/20 caracteres) o por
dirección. Devuelve dirección, uso, superficie, año, coeficiente y, por referencia completa, parcela, suelo y construcciones. No da titular, valor
catastral ni cargas (datos protegidos) y no acredita titularidad. Backup previo: `server.py.bak-catastro`.
