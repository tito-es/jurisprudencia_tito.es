# Despliegue del servicio remoto (mcp.tito.es)

Servidor: Debian 12, usuario `mcp` sin root. Todo se ejecuta como `mcp` salvo los pasos marcados **[root/Alejandro]**.

## 1. Requisitos [root/Alejandro]
```bash
apt install python3 python3-venv python3-pip git sqlite3 caddy   # Debian 12: Python 3.11
ufw allow 80,443/tcp                                              # o el cortafuegos de OVH
```
DNS: registro A `mcp.tito.es` -> `<IP-DEL-SERVIDOR>`.

## 2. Código (como `mcp`)
```bash
# desde el Mac (el proyecto no es un repositorio git):
#   rsync -av --exclude .venv --exclude sentencias --exclude .perfil-navegador --exclude __pycache__ --exclude 'remoto/datos' \
#     "<ruta>/jurisprudencia-local/" <usuario>@<IP-DEL-SERVIDOR>:jurisprudencia-local/
cd ~/jurisprudencia-local && python3 -m venv .venv
.venv/bin/pip install -r remoto/requirements-remoto.txt      # NO ejecutar "playwright install"
cp remoto/deploy/tito-mcp.env.ejemplo ~/tito-mcp.env && chmod 600 ~/tito-mcp.env && nano ~/tito-mcp.env
mkdir -p ~/datos
```
## 3. Servicio y HTTPS [root/Alejandro]
```bash
cp /home/mcp/jurisprudencia-local/remoto/deploy/tito-mcp.service /etc/systemd/system/
cp /home/mcp/jurisprudencia-local/remoto/deploy/Caddyfile /etc/caddy/Caddyfile
systemctl daemon-reload && systemctl enable --now tito-mcp && systemctl reload caddy
```
## 4. Comprobación
```bash
curl https://mcp.tito.es/salud                     # -> ok
curl -i https://mcp.tito.es/mcp                    # -> 401 (sin clave)
```
Para probar todo el flujo desde un equipo con el venv: `python remoto/pruebas.py --red`.

## 5. WordPress
1. Copiar `remoto/wp-plugin/tito-juris/` a `wp-content/plugins/` y activarlo.
2. En `wp-config.php`: `define('TITO_JURIS_URL','https://mcp.tito.es'); define('TITO_JURIS_SECRET','<mismo valor que TITO_ADMIN_SECRET>');`
3. Crear la página «Mi conector» con el shortcode `[tito_juris_cuenta]` y activar el registro de usuarios (Ajustes > Generales > «Cualquiera puede registrarse»).
4. Revisar: aviso legal, política de privacidad (solo se guardan contadores de uso, nunca el contenido de las consultas) y cookies.

## Operación
- Avisos de tito.es: editar `~/datos/aviso_dia.txt` (primera consulta del día) y `~/datos/firma.txt` (resto). Sin reiniciar.
- Copia de seguridad: `~/datos/usuarios.db` (claves en hash y contadores). Con `sqlite3 usuarios.db ".backup copia.db"`.
- La clave viaja en la URL: no activar registros de acceso en el proxy. El servicio arranca con `--no-access-log`.
- Actualizar: repetir el rsync, `.venv/bin/pip install -r remoto/requirements-remoto.txt` y reiniciar el servicio (`systemctl restart tito-mcp`, [root/Alejandro]).

## No incluido en esta versión
CENDOJ, archivo local, Tribunal Constitucional (usa Chromium) y `leer_tjue` (EUR-Lex responde con un desafío anti-bots). Siguen en la versión local.
