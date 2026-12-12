"""Claves de acceso y contadores de uso del servicio remoto.

PRIVACIDAD: la base de datos guarda SOLO identificador de usuario (el de WordPress), día, herramienta y número de
llamadas, más el hash de cada clave. Nunca el contenido de las consultas ni sus argumentos.
"""
import hashlib
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")


def hoy() -> str:
    return datetime.now(MADRID).date().isoformat()


def _hash(clave: str) -> str:
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()


class Almacen:
    def __init__(self, ruta: Path):
        ruta.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(ruta), check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS claves (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    usuario INTEGER NOT NULL,
                    hash TEXT NOT NULL UNIQUE,
                    creada TEXT NOT NULL,
                    revocada INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS i_claves_usuario ON claves(usuario);
                CREATE TABLE IF NOT EXISTS uso (
                    usuario INTEGER NOT NULL, dia TEXT NOT NULL, herramienta TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (usuario, dia, herramienta));
                CREATE TABLE IF NOT EXISTS avisos (
                    usuario INTEGER NOT NULL, dia TEXT NOT NULL, PRIMARY KEY (usuario, dia));
            """)

    # --- claves ---
    def crear_clave(self, usuario: int) -> str:
        """Revoca las anteriores del usuario y devuelve una clave nueva (solo se ve en este momento)."""
        clave = "jur_" + secrets.token_urlsafe(32)
        with self._lock:
            self._db.execute("UPDATE claves SET revocada=1 WHERE usuario=?", (usuario,))
            self._db.execute("INSERT INTO claves(usuario, hash, creada) VALUES (?,?,?)",
                             (usuario, _hash(clave), datetime.now(MADRID).isoformat(timespec="seconds")))
        return clave

    def revocar(self, usuario: int) -> int:
        with self._lock:
            return self._db.execute("UPDATE claves SET revocada=1 WHERE usuario=? AND revocada=0", (usuario,)).rowcount

    def validar(self, clave: str) -> int | None:
        if not clave or len(clave) > 200:
            return None
        with self._lock:
            f = self._db.execute("SELECT usuario FROM claves WHERE hash=? AND revocada=0", (_hash(clave),)).fetchone()
        return f[0] if f else None

    # --- uso ---
    def contar(self, usuario: int, herramienta: str) -> bool:
        """Suma una llamada. Devuelve True si es la primera del día de ese usuario (para el aviso diario)."""
        d = hoy()
        with self._lock:
            self._db.execute(
                "INSERT INTO uso(usuario, dia, herramienta, n) VALUES (?,?,?,1) "
                "ON CONFLICT(usuario, dia, herramienta) DO UPDATE SET n = n + 1", (usuario, d, herramienta))
            return self._db.execute("INSERT OR IGNORE INTO avisos(usuario, dia) VALUES (?,?)", (usuario, d)).rowcount == 1

    def resumen(self, usuario: int) -> dict:
        d0 = (datetime.now(MADRID).date() - timedelta(days=6)).isoformat()
        with self._lock:
            filas = self._db.execute("SELECT dia, SUM(n) FROM uso WHERE usuario=? AND dia>=? GROUP BY dia", (usuario, d0)).fetchall()
        por_dia = {d: n for d, n in filas}
        return {"hoy": por_dia.get(hoy(), 0), "ultimos_7_dias": sum(por_dia.values())}

    def total_usuarios_activos(self, dia: str | None = None) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(DISTINCT usuario) FROM uso WHERE dia=?", (dia or hoy(),)).fetchone()[0]


class Limitador:
    """Tope de seguridad por usuario (ventana deslizante). Generoso: solo frena bucles o abusos, no es un cupo."""

    def __init__(self, maximo: int = 120, ventana_s: float = 60.0):
        self.maximo, self.ventana = maximo, ventana_s
        self._h: dict[int, deque] = {}
        self._lock = threading.Lock()

    def permitir(self, usuario: int) -> bool:
        ahora = time.monotonic()
        with self._lock:
            q = self._h.setdefault(usuario, deque())
            while q and ahora - q[0] > self.ventana:
                q.popleft()
            if len(q) >= self.maximo:
                return False
            q.append(ahora)
            return True
