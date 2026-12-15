"""
Quizly — plataforma tipo Kahoot (FastAPI + WebSockets).

Funcionalidades:
- Tipos de pregunta: test (choice), verdadero/falso, respuesta múltiple, ordenar,
  numérico (slider), rellenar frase. Soporte de imagen por pregunta.
- Modo por equipos, power-up x2, aleatorizar preguntas/opciones.
- Sonidos/confeti (cliente). Foto de perfil real (subida) + avatares emoji.
- Generación de quizzes con IA (Claude), import/export JSON, duplicar, carpetas.
- Historial de partidas + informe + export CSV.
- Multi-profesor, cambio de contraseña, rate-limiting. PWA + modo proyector.

Estado del juego en memoria (salas efímeras). Persistencia en SQLite.
"""
import asyncio
import csv
import io
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import string
import time
import urllib.request
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Dict, List, Optional
from urllib.parse import urlparse

from fastapi import (Cookie, FastAPI, File, Form, Request, UploadFile,
                     WebSocket, WebSocketDisconnect)
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError
from itsdangerous import BadSignature, URLSafeSerializer

import pymysql
import pymysql.cursors
from pymysql.err import IntegrityError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_CONFIG = {
    "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSQL_PORT", "3306")),
    "user": os.environ.get("MYSQL_USER", "quizly"),
    "password": os.environ.get("MYSQL_PASSWORD", ""),
    "database": os.environ.get("MYSQL_DB", "quizly"),
    "charset": "utf8mb4",
}
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
# Las fotos de perfil son temporales: viven aparte para poder borrarlas sin
# riesgo de tocar otros ficheros de /static/uploads.
AVATAR_DIR = os.path.join(UPLOAD_DIR, "avatars")
os.makedirs(AVATAR_DIR, exist_ok=True)
AVATAR_MAX_AGE = 3 * 3600  # red de seguridad: ninguna foto sobrevive más de 3 h
SECRET_KEY = os.environ.get("QUIZLY_SECRET", "")
if not SECRET_KEY:
    # Fallback seguro: si no hay clave configurada, generamos una aleatoria.
    # No usar jamás un valor hardcodeado (permite falsificar sesiones).
    SECRET_KEY = secrets.token_hex(32)
    logging.getLogger("quizly").warning(
        "QUIZLY_SECRET no configurado: se generó una clave aleatoria. "
        "Las sesiones se invalidarán en cada reinicio; configura QUIZLY_SECRET.")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("QUIZLY_AI_MODEL", "claude-sonnet-4-6")

serializer = URLSafeSerializer(SECRET_KEY, salt="quizly-session")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

AVATARS = ["🦊", "🐼", "🐧", "🦁", "🐸", "🐙", "🦄", "🐳", "🦉", "🐝",
           "🦖", "🐯", "🦅", "🐢", "🦋", "🐬", "🦓", "🐨", "🦔", "🐺"]

# Filtro básico de nombres ofensivos (se censuran).
BADWORDS = ["puta", "puto", "mierda", "gilipollas", "cabron", "cabrón", "polla",
            "coño", "joder", "zorra", "maricon", "maricón", "nazi", "hitler",
            "fuck", "shit", "bitch", "nigger", "porn"]


# ---------------------------------------------------------------------------
# Base de datos
# ---------------------------------------------------------------------------
def _q(sql):
    # Traduce los placeholders estilo sqlite ('?') al estilo de PyMySQL ('%s').
    return sql.replace("?", "%s")


class _Cursor:
    """Envuelve un cursor de PyMySQL para imitar la API de sqlite3:
    placeholders '?', encadenar execute().fetchone()/fetchall() e iterar filas."""

    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        self._cur.execute(_q(sql), params or None)
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def rowcount(self):
        return self._cur.rowcount

    def __iter__(self):
        return iter(self._cur.fetchall())


class _Conn:
    """Conexión MariaDB compatible con el código antiguo basado en sqlite3.
    Cada llamada a db() abre una conexión nueva (el código la cierra con close())."""

    def __init__(self):
        self._conn = pymysql.connect(
            cursorclass=pymysql.cursors.DictCursor, autocommit=False, **DB_CONFIG)

    def cursor(self):
        return _Cursor(self._conn.cursor())

    def execute(self, sql, params=()):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def db():
    return _Conn()


def hash_pw(pw: str) -> str:
    return sha256((SECRET_KEY + pw).encode()).hexdigest()


def _add_col(c, table, col, decl):
    exists = c.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema=DATABASE() AND table_name=? AND column_name=?",
        (table, col)).fetchone()
    if not exists:
        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def init_db():
    conn = db()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(190) UNIQUE NOT NULL,
        password VARCHAR(255) NOT NULL,
        role VARCHAR(32) NOT NULL DEFAULT 'admin'
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    c.execute("""CREATE TABLE IF NOT EXISTS quizzes (
        id INT AUTO_INCREMENT PRIMARY KEY,
        title VARCHAR(255) NOT NULL,
        theme VARCHAR(255) NOT NULL,
        kind VARCHAR(64) NOT NULL,
        questions LONGTEXT NOT NULL,
        owner VARCHAR(190),
        folder VARCHAR(255) DEFAULT 'General'
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    c.execute("""CREATE TABLE IF NOT EXISTS results (
        id INT AUTO_INCREMENT PRIMARY KEY,
        code VARCHAR(64), quiz_title VARCHAR(255), theme VARCHAR(255), mode VARCHAR(64),
        started_at VARCHAR(32), ended_at VARCHAR(32), data LONGTEXT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    c.execute("""CREATE TABLE IF NOT EXISTS api_tokens (
        token VARCHAR(190) PRIMARY KEY, owner VARCHAR(190), label VARCHAR(255),
        created_at VARCHAR(32), last_used VARCHAR(32)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    # Migraciones suaves
    _add_col(c, "quizzes", "owner", "VARCHAR(190)")
    _add_col(c, "quizzes", "folder", "VARCHAR(255) DEFAULT 'General'")
    _add_col(c, "results", "owner", "VARCHAR(190)")
    _add_col(c, "users", "session_epoch", "INT NOT NULL DEFAULT 0")
    _add_col(c, "api_tokens", "id", "INT AUTO_INCREMENT UNIQUE")
    # Backfill idempotente: las quizzes y resultados creados antes de que
    # estas tablas tuvieran columna owner quedaron con NULL. Asignamos
    # 'admin' para que owns_quiz()/owns_result() fail-closed (vía la
    # migración de semántica que cierra el BOLA sobre filas legacy) no
    # haga desaparecer las filas heredadas del banco del admin.
    c.execute("UPDATE quizzes SET owner='admin' WHERE owner IS NULL OR owner=''")
    c.execute("UPDATE results SET owner='admin' WHERE owner IS NULL OR owner=''")
    # Solo crea el admin por defecto si NO existe ningún administrador
    # (así, tras renombrar/cambiar el admin, un reinicio no recrea 'admin').
    # QUIZLY_NO_DEFAULT_ADMIN=1 desactiva este alta automática (despliegues donde
    # las cuentas se gestionan a mano y no debe reaparecer admin/admin).
    if (os.environ.get("QUIZLY_NO_DEFAULT_ADMIN") != "1"
            and not c.execute("SELECT id FROM users WHERE role='admin'").fetchone()):
        c.execute("INSERT INTO users (username, password, role) VALUES (?,?,?)",
                  ("admin", hash_pw("admin"), "admin"))
    if c.execute("SELECT COUNT(*) AS n FROM quizzes").fetchone()["n"] == 0:
        for q in SEED_QUIZZES:
            c.execute("INSERT INTO quizzes (title, theme, kind, questions, owner, folder) VALUES (?,?,?,?,?,?)",
                      (q["title"], q["theme"], q["kind"], json.dumps(q["questions"], ensure_ascii=False),
                       "admin", q.get("folder", "General")))
    conn.commit()
    conn.close()


SEED_QUIZZES = [
    {"title": "Ciberseguridad básica", "theme": "Ciberseguridad", "kind": "test", "folder": "Ciberseguridad", "questions": [
        {"type": "choice", "text": "¿Qué significa SQL en SQLi?", "options": ["Structured Query Language", "Simple Question Logic", "Secure Query Layer", "System Query Link"], "answer": 0, "time": 20},
        {"type": "truefalse", "text": "HTTPS usa el puerto 443 por defecto.", "options": ["Verdadero", "Falso"], "answer": 0, "time": 15},
        {"type": "choice", "text": "Un ataque que satura un servicio se llama...", "options": ["Phishing", "DoS", "XSS", "MITM"], "answer": 1, "time": 20},
        {"type": "multi", "text": "¿Cuáles son herramientas de pentesting? (varias)", "options": ["Nmap", "Excel", "Burp Suite", "Metasploit"], "answers": [0, 2, 3], "time": 25},
        {"type": "fill", "text": "El hash recomendable para contraseñas es ____.", "answer": "bcrypt", "accepted": ["bcrypt", "argon2", "scrypt"], "time": 20},
    ]},
    {"title": "Ataques web (OWASP)", "theme": "Ciberseguridad", "kind": "mixto", "folder": "Ciberseguridad", "questions": [
        {"type": "fill", "text": "Inyectar código en una web es cross-site ____.", "answer": "scripting", "time": 20},
        {"type": "choice", "text": "¿Qué cabecera mitiga clickjacking?", "options": ["X-Frame-Options", "Accept", "Cookie", "Referer"], "answer": 0, "time": 20},
        {"type": "order", "text": "Ordena las fases de un pentest", "items": ["Reconocimiento", "Escaneo", "Explotación", "Post-explotación"], "time": 30},
        {"type": "numeric", "text": "¿Cuántas capas tiene el modelo OSI?", "answer": 7, "tol": 0, "min": 1, "max": 12, "time": 20},
    ]},
    {"title": "Cultura general", "theme": "Cultura general", "kind": "test", "folder": "General", "questions": [
        {"type": "choice", "text": "¿Cuál es el río más largo del mundo?", "options": ["Nilo", "Amazonas", "Misisipi", "Yangtsé"], "answer": 1, "time": 15},
        {"type": "numeric", "text": "¿En qué año llegó el hombre a la Luna?", "answer": 1969, "tol": 2, "min": 1950, "max": 2000, "time": 20},
        {"type": "choice", "text": "¿Quién pintó La Gioconda?", "options": ["Van Gogh", "Picasso", "Da Vinci", "Goya"], "answer": 2, "time": 15},
        {"type": "truefalse", "text": "El Sol es una estrella.", "options": ["Verdadero", "Falso"], "answer": 0, "time": 12},
    ]},
    {"title": "Programación", "theme": "Programación", "kind": "mixto", "folder": "General", "questions": [
        {"type": "choice", "text": "¿Qué lenguaje usa indentación obligatoria?", "options": ["Java", "Python", "C", "PHP"], "answer": 1, "time": 15},
        {"type": "fill", "text": "El bucle que repite mientras se cumple una condición es el bucle ____.", "answer": "while", "time": 20},
        {"type": "order", "text": "Ordena de menor a mayor tamaño", "items": ["bit", "byte", "kilobyte", "megabyte"], "time": 25},
    ]},
]


# ---------------------------------------------------------------------------
# Rate limiting sencillo en memoria
# ---------------------------------------------------------------------------
_RATE: Dict[str, List[float]] = {}


def rate_ok(key: str, limit: int, window: float) -> bool:
    now = time.time()
    arr = [t for t in _RATE.get(key, []) if now - t < window]
    if len(arr) >= limit:
        _RATE[key] = arr
        return False
    arr.append(now)
    _RATE[key] = arr
    return True


_TRUSTED_PROXY_PEERS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _peer_ip(peer: str | None) -> str:
    return (peer or "").strip()


def client_ip(request: Request) -> str:
    """IP real del visitante para rate limiting.

    La app escucha detrás de nginx local. Nginx fija X-Real-IP a $remote_addr
    (y, con el módulo real_ip configurado para los rangos de Cloudflare,
    $remote_addr ya es la IP real del cliente cuando el tráfico llega por
    Cloudflare). Por eso SOLO confiamos en cabeceras de forwarding cuando la
    conexión directa viene de un proxy local de confianza.

    Nunca se confía en CF-Connecting-IP/X-Forwarded-For enviados por un cliente
    que conecta directamente al origin: serían falsificables y permitirían
    evadir el rate limit rotando la cabecera.
    """
    peer = _peer_ip(request.client.host if request.client else None)
    if peer in _TRUSTED_PROXY_PEERS:
        x_real = (request.headers.get("x-real-ip", "") or "").strip()
        if x_real:
            return x_real
        # Sin X-Real-IP (p. ej. acceso local directo al upstream), usar el par.
        return peer or "?"
    # Acceso directo (sin proxy de confianza): la IP del socket es la única fiable.
    return peer or "?"


def client_ip_from_ws(ws: WebSocket) -> str:
    """Equivalente a client_ip() para WebSockets. Misma política anti-spoofing: solo confía en X-Real-IP si el peer directo es un proxy local."""
    peer = _peer_ip(ws.client.host if ws.client else None)
    if peer in _TRUSTED_PROXY_PEERS:
        x_real = (ws.headers.get("x-real-ip", "") or "").strip()
        if x_real:
            return x_real
        return peer or "?"
    return peer or "?"


def _host_ok(host: str) -> bool:
    """Solo hosts/dominios válidos (hostname[:port]); rechaza @, /, caracteres
    raros o payloads de Host header injection."""
    if not host or len(host) > 255 or "@" in host or "/" in host or "\\" in host:
        return False
    return bool(_HOST_RE.match(host))


def clean_name(name: str) -> str:
    name = (name or "Jugador").strip()[:20] or "Jugador"
    low = name.lower()
    for w in BADWORDS:
        if w in low:
            return "Jugador"
    return name


_AVATAR_UPLOAD_RE = re.compile(r"^/static/uploads/avatars/[0-9a-f]{20}\.(png|jpg|webp|gif)$")

# Mapa URL -> IP que subió el fichero en /upload/avatar. Sirve para que
# cleanup_uploaded_avatars solo borre ficheros cuya IP de subida coincide
# con alguna de las IPs que jugaron en la sala actual. Sin esta liga, un
# atacante puede declarar como avatar la ruta de una imagen de pregunta
# de otro profesor y, al terminar una sala propia, hacer que el cleanup
# la borre del disco (el simple check de room.uploaded_files — "esta sala
# lo registró" — no basta porque el atacante controla lo que registra).
_UPLOAD_OWNER: Dict[str, str] = {}


def clean_avatar(avatar) -> str:
    """Solo se acepta un emoji de AVATARS o una ruta propia generada por
    /upload/avatar (mismo formato que secrets.token_hex(10) + extensión).
    Cualquier otro valor (URLs externas, data:, etc.) se descarta."""
    if isinstance(avatar, str):
        if avatar in AVATARS:
            return avatar
        if _AVATAR_UPLOAD_RE.match(avatar):
            return avatar
    return random.choice(AVATARS)


# data:image/(png|jpeg|gif|webp);base64,<...>. Sin SVG (vector con JS embebido
# serviría como XSS en <img src>) y sin más schemes (http:, https:, javascript:,
# vbscript:, file:) para no abrir un canal de tracking / exfil al renderizar la
# pregunta en el navegador de cada alumno.
_IMG_DATA_RE = re.compile(r"^data:image/(png|jpe?g|gif|webp);base64,[A-Za-z0-9+/=]+$")


def clean_image(url) -> str:
    """Imagen de pregunta: solo se acepta una ruta propia del estilo de los
    avatares subidos o un data-URI de imagen raster base64. Cualquier otra
    cosa (URLs externas http(s)://, javascript:, data: svg, etc.) se descarta
    a cadena vacía para que el cliente no asigne img.src a un recurso de
    terceros que filtre IP / ejecute JS en el navegador de los alumnos.

    Si en el futuro se quieren permitir imágenes remotas, deberían ir por un
    endpoint /upload/quiz-image que las descargue, las re-encode con Pillow
    (igual que el avatar) y las sirva desde /static/uploads/<hash>.<ext>, y
    entonces este helper solo aceptaría ese formato."""
    if not isinstance(url, str):
        return ""
    if _AVATAR_UPLOAD_RE.match(url):
        return url
    if _IMG_DATA_RE.match(url):
        return url
    return ""


# ---------------------------------------------------------------------------
# Estado en memoria de las salas / juego
# ---------------------------------------------------------------------------
class Player:
    def __init__(self, pid: str, name: str, avatar: str, team: str = ""):
        self.pid = pid
        # Secreto de reconexión: solo se envía una vez, directo al propio jugador
        # en el "joined" -- nunca en lobby_payload()/scoreboard()/broadcasts, a
        # diferencia del pid (que sí es público entre jugadores de la sala).
        self.token = secrets.token_hex(16)
        self.name = name
        self.avatar = avatar
        self.team = team
        self.score = 0
        self.streak = 0
        self.last_points = 0
        self.answered = False
        self.last_frac = None     # fracción de acierto de la última pregunta (None = sin responder)
        self.last_answer = None   # última respuesta enviada (para descontarla al editar)
        self._snap = None         # estado previo a puntuar (para poder editar la respuesta)
        self.correct_at = None    # instante del primer acierto (el bonus no penaliza ediciones)
        self.boost = False        # power-up x2 armado para la pregunta actual
        self.boost_used = False
        self.ws: Optional[WebSocket] = None


TEAMS = [("Rojo", "🔴"), ("Azul", "🔵"), ("Verde", "🟢"), ("Amarillo", "🟡")]


class Room:
    def __init__(self, code: str):
        self.code = code
        self.owner: Optional[str] = None
        self.players: Dict[str, Player] = {}
        # Paths /static/uploads/* subidos por jugadores de ESTA sala. Solo
        # estos se borran en cleanup_uploaded_avatars al terminar la partida
        # — sin este tracking, cualquier jugador puede hacer que end_game()
        # borre imágenes de pregunta de otros profesores o avatares de
        # otros jugadores simplemente declarando esos paths como avatar.
        self.uploaded_files: set = set()
        # IPs de los jugadores que se han unido a esta sala. Combinado con
        # _UPLOAD_OWNER, permite que cleanup_uploaded_avatars solo borre
        # ficheros cuya IP de subida esté entre las IPs que jugaron aquí
        # (defensa contra IDOR cross-player).
        self.player_ips: set = set()
        self.host_ws: Optional[WebSocket] = None
        self.state = "lobby"
        self.quiz: Optional[dict] = None
        self.q_index = -1
        self.q_started_at = 0.0
        self.lock = asyncio.Lock()
        self.timer_task: Optional[asyncio.Task] = None
        self.host_last: Dict[str, dict] = {}   # último host_question / host_reveal / host_end (resync del host)
        # opciones
        self.teams_on = False
        self.n_teams = 2
        self.shuffle_q = False
        self.shuffle_opts = False
        self.powerups = True
        # estadísticas
        self.stats: List[dict] = []
        self.started_at = ""

    async def send_host(self, payload: dict):
        t = payload.get("type")
        if t == "host_question":
            self.host_last = {"question": payload}
        elif t == "host_reveal":
            self.host_last["reveal"] = payload
        elif t == "host_end":
            self.host_last["end"] = payload
        if self.host_ws:
            try:
                await self.host_ws.send_json(payload)
            except Exception:
                pass

    async def broadcast_players(self, payload: dict):
        for p in list(self.players.values()):
            await _safe_send(p, payload)

    def team_assign(self) -> str:
        if not self.teams_on:
            return ""
        counts = {TEAMS[i][0]: 0 for i in range(self.n_teams)}
        for p in self.players.values():
            if p.team in counts:
                counts[p.team] += 1
        return min(counts, key=counts.get)

    def scoreboard(self, top: Optional[int] = None) -> List[dict]:
        ordered = sorted(self.players.values(), key=lambda p: p.score, reverse=True)
        if top:
            ordered = ordered[:top]
        return [{"name": p.name, "avatar": p.avatar, "score": p.score,
                 "last": p.last_points, "streak": p.streak, "team": p.team} for p in ordered]

    def team_board(self) -> List[dict]:
        if not self.teams_on:
            return []
        agg: Dict[str, dict] = {}
        for p in self.players.values():
            t = p.team or "—"
            emoji = next((e for n, e in TEAMS if n == t), "⚪")
            d = agg.setdefault(t, {"team": t, "emoji": emoji, "score": 0, "members": 0})
            d["score"] += p.score
            d["members"] += 1
        return sorted(agg.values(), key=lambda x: x["score"], reverse=True)

    def lobby_payload(self) -> dict:
        return {"type": "lobby",
                "players": [{"name": p.name, "avatar": p.avatar, "team": p.team, "pid": p.pid}
                            for p in self.players.values()],
                "count": len(self.players),
                "teams_on": self.teams_on, "n_teams": self.n_teams,
                "teams": [{"name": TEAMS[i][0], "emoji": TEAMS[i][1]} for i in range(self.n_teams)]}

    @property
    def current_question(self) -> Optional[dict]:
        if self.quiz and 0 <= self.q_index < len(self.quiz["questions"]):
            return self.quiz["questions"][self.q_index]
        return None


ROOMS: Dict[str, Room] = {}


MAX_SALAS_POR_USER = 5
MAX_QUESTIONS = 500
MAX_PLAYERS = 50
# Tope de píxeles declarados para un avatar (CWE-400/409: pixel bomb).
# 25 megapixels (~5000x5000) deja margen de sobra para cualquier avatar
# razonable y queda muy por debajo del Image.MAX_IMAGE_PIXELS por defecto
# (~89 M) que Pillow dispara cuando ya ha reservado memoria para los píxeles.
MAX_AVATAR_PIXELS = 25_000_000
# Tope de longitud del valor de una respuesta de jugador (CWE-400/770/1173:
# defensa contra CPU-DoS vía normalize() sobre value sin acotar). 200 chars
# cubre cualquier fill legítimo con margen; el ws_max_size de Uvicorn por
# defecto (16 MiB) permitía hasta ahora saturar el event loop con dos bucles
# Python puros por carácter.
MAX_ANSWER_LEN = 200
# Tope de tamaño del cuerpo JSON en endpoints de escritura de quiz
# (CWE-400/770: defensa contra DoS por payload enorme + almacenamiento
# de quizzes sobredimensionados que degradan /admin y /host/{code}).
MAX_BODY = 2 * 1024 * 1024
# Tope de tamaño del JSON serializado de un quiz entero. Defensa contra
# quizzes legítimos por bytes (bajo MAX_BODY) pero con campos absurdamente
# largos que se quedan persistidos en BD y se re-parsean en cada visita
# admin/host (json.loads(q["questions"]) en cada GET).
MAX_QUIZ_BYTES = 512 * 1024
# Topes de longitud por campo (defensa contra DoS de almacenamiento
# persistente: 500 preguntas x campos largos = cuestionarios almacenados
# de decenas de MB que penalizan cada visita de /admin y /host/{code}).
MAX_TITLE = 200
MAX_THEME = 100
MAX_FOLDER = 100
MAX_KIND = 50
MAX_Q_TEXT = 500
MAX_Q_OPTION = 100
MAX_Q_OPTIONS = 8
MAX_Q_ITEMS = 10
MAX_Q_CODE = 1500
MAX_Q_EXPLAIN = 300
MAX_Q_PAIRS = 8
MAX_Q_CATS = 4
MAX_Q_ANSWER = 200


def num_salas_activas(owner: str) -> int:
    return sum(1 for r in ROOMS.values() if r.owner == owner and r.state != "ended")


def new_code() -> str:
    # secrets.choice: código de sala no predecible (random.choices con Mersenne
    # Twister es adivinable/bruteable).
    while True:
        code = "".join(secrets.choice(string.digits) for _ in range(6))
        if code not in ROOMS:
            return code


def load_quiz_into_room(room: "Room", quiz_id: int, user: str, role: str):
    """Carga un quiz de la BD en la sala, aplicando barajado si está activo.
    Devuelve (title, n) o None si no existe o si el quiz no pertenece a quien
    lo carga (mismo criterio que owns_quiz(): admin carga cualquiera)."""
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    conn.close()
    if not q or not owns_quiz(user, role, q["owner"]):
        return None
    questions = json.loads(q["questions"])
    if room.shuffle_q:
        random.shuffle(questions)
    if room.shuffle_opts:
        for qq in questions:
            if qq["type"] in ("choice", "multi"):
                idx = list(range(len(qq["options"])))
                random.shuffle(idx)
                qq["options"] = [qq["options"][i] for i in idx]
                if qq["type"] == "choice":
                    qq["answer"] = idx.index(qq["answer"])
                else:
                    qq["answers"] = [idx.index(a) for a in qq.get("answers", [])]
    room.quiz = {"title": q["title"], "theme": q["theme"], "kind": q["kind"], "questions": questions}
    room.q_index = -1
    room.stats = []
    return q["title"], len(questions)


# ---------------------------------------------------------------------------
# Lógica del juego
# ---------------------------------------------------------------------------
SPEED_BONUS = 500
BASE_POINTS = 500


# Tabla de traducción precompilada para flatten de acentos (C-level, ~10x más
# rápido que el bucle Python original). str.translate aplica el mapeo en una
# sola pasada sin construir una lista intermedia.
_NORM_ACCENT = str.maketrans({
    "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ü": "u", "ñ": "n",
    "à": "a", "è": "e", "ì": "i", "ò": "o", "ù": "u",
})
# Regex precompilado para quedarse solo con [a-z0-9] (lo que queda tras
# .lower() y .translate()).
_NORM_ALNUM_RE = re.compile(r"[^a-z0-9]")


def normalize(s: str) -> str:
    """Sanea y normaliza una respuesta de fill: minúsculas, sin tildes, solo
    alfanuméricos. Implementación con str.translate (C-level, ~10x más rápido
    que un bucle Python por carácter) y regex precompilado. NO usar sobre
    entradas sin acotar: la defensa contra payloads enormes está en
    submit_answer() (cap MAX_ANSWER_LEN antes de llegar aquí)."""
    if s is None:
        return ""
    s = str(s).strip().lower()
    # Aplana tildes/ñ a ASCII en un solo paso C-level.
    s = s.translate(_NORM_ACCENT)
    # Filtra no-alfanuméricos.
    return _NORM_ALNUM_RE.sub("", s)


def grade(q: dict, answer) -> float:
    """Devuelve fracción de acierto en [0,1]."""
    t = q.get("type", "choice")
    try:
        if t in ("choice", "truefalse"):
            return 1.0 if int(answer) == int(q["answer"]) else 0.0
        if t == "fill":
            accepted = q.get("accepted") or [q.get("answer", "")]
            na = normalize(answer)
            return 1.0 if na and any(na == normalize(a) for a in accepted) else 0.0
        if t == "multi":
            correct = set(q.get("answers", []))
            sel = set(int(x) for x in (answer or []))
            if not correct:
                return 0.0
            frac = (len(sel & correct) - len(sel - correct)) / len(correct)
            return max(0.0, min(1.0, frac))
        if t == "numeric":
            val = float(answer)
            target = float(q["answer"])
            tol = float(q.get("tol", 0) or 0)
            d = abs(val - target)
            if tol <= 0:
                return 1.0 if d == 0 else 0.0
            if d > tol:
                return 0.0
            return 1.0 - (d / tol) * 0.5
        if t in ("match", "cloze"):
            expected = [p[1] for p in q["pairs"]] if t == "match" else list(q.get("blanks", []))
            arr = answer if isinstance(answer, list) else []
            if not expected:
                return 0.0
            good = sum(1 for i, v in enumerate(arr[:len(expected)])
                       if isinstance(v, str) and v.strip() == str(expected[i]).strip())
            return good / len(expected)
        if t == "classify":
            truth = {}
            for it in q.get("citems", []):
                truth.setdefault(it["t"], int(it["c"]))
            if not truth:
                return 0.0
            seen, good = set(), 0
            for pair in (answer if isinstance(answer, list) else [])[:MAX_Q_ITEMS * 2]:
                if (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                        and pair[0] in truth and pair[0] not in seen):
                    seen.add(pair[0])
                    if int(pair[1]) == truth[pair[0]]:
                        good += 1
            return good / len(truth)
        if t == "order":
            correct = q.get("items", [])
            arr = answer or []
            if not correct:
                return 0.0
            good = sum(1 for i, v in enumerate(arr) if i < len(correct) and str(v) == str(correct[i]))
            return good / len(correct)
    except (ValueError, TypeError):
        return 0.0
    return 0.0


def correct_repr(q: dict):
    t = q.get("type")
    if t == "multi":
        return q.get("answers", [])
    if t == "order":
        return q.get("items", [])
    if t == "match":
        return q.get("pairs", [])
    if t == "cloze":
        return q.get("blanks", [])
    if t == "classify":
        return {"categories": q.get("categories", []), "citems": q.get("citems", [])}
    if t in ("choice", "truefalse"):
        return q.get("answer")
    return q.get("answer")


def _as_number(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# Margen de tiempo extra que se suma al configurado en cada pregunta. El
# temporizador de los alumnos iba demasiado justo, sobre todo en preguntas de
# escribir u ordenar. Se puede ajustar con QUIZLY_ANSWER_EXTRA (0 lo desactiva)
# sin tocar los quizzes ya guardados.
ANSWER_TIME_EXTRA = int(os.environ.get("QUIZLY_ANSWER_EXTRA", "10"))


def question_time_limit(q: dict) -> int:
    """Tiempo efectivo de la pregunta: el guardado + margen, acotado."""
    try:
        base = int(q.get("time", 20))
    except (TypeError, ValueError):
        base = 20
    return max(5, min(base + ANSWER_TIME_EXTRA, 300))


def player_question_payload(room: Room, q: dict) -> dict:
    total = len(room.quiz["questions"])
    p = {"type": "question", "index": room.q_index + 1, "total": total,
         "qtype": q["type"], "text": q["text"], "time": question_time_limit(q),
         # Defensa en profundidad: aunque _parse_quiz() ya sanea el campo al
         # guardar, quizzes legacy en la BD o un POST a la API v1 que evite el
         # parser podrían llevar URLs externas. clean_image() las descarta.
         "image": clean_image(q.get("image", "")), "powerups": room.powerups,
         "code": q.get("code", "")}
    if q["type"] in ("choice", "multi"):
        p["options"] = q["options"]
    elif q["type"] == "truefalse":
        p["options"] = q.get("options", ["Verdadero", "Falso"])
    elif q["type"] == "numeric":
        p["min"] = _as_number(q.get("min"), 0)
        p["max"] = _as_number(q.get("max"), 100)
    elif q["type"] == "order":
        items = list(q["items"])
        random.shuffle(items)
        p["items"] = items
    elif q["type"] == "match":
        right = [pr[1] for pr in q["pairs"]]
        random.shuffle(right)
        p["left"] = [pr[0] for pr in q["pairs"]]
        p["right"] = right
    elif q["type"] == "cloze":
        bank = list(q.get("blanks", [])) + list(q.get("distractors", []))
        random.shuffle(bank)
        p["bank"] = bank
        p["n_blanks"] = len(q.get("blanks", []))
    elif q["type"] == "classify":
        items = [it["t"] for it in q.get("citems", [])]
        random.shuffle(items)
        p["items"] = items
        p["categories"] = q.get("categories", [])
    return p


async def start_question(room: Room):
    room.q_index += 1
    q = room.current_question
    if q is None:
        await end_game(room)
        return
    room.state = "question"
    room.q_started_at = time.time()
    tlimit = question_time_limit(q)
    for p in room.players.values():
        p.answered = False
        p.last_points = 0
        p.last_frac = None
        p.last_answer = None
        p.correct_at = None
        p._snap = None
    if len(room.stats) <= room.q_index:
        room.stats.append({"text": q["text"], "type": q["type"], "answered": 0, "correct": 0,
                           "dist": {}})

    pq = player_question_payload(room, q)
    await room.broadcast_players(pq)
    hq = dict(pq)
    hq["type"] = "host_question"
    # OJO: la respuesta correcta (answer/answer_text/correct_order) NO se manda
    # aquí. Este mensaje llega al host mientras la pregunta está EN CURSO, y
    # host.html (con el proyector muchas veces delante de toda la clase) no
    # debe poder mostrarla hasta el reveal real. Antes se incluía igualmente
    # y renderQuestion() la pintaba en pantalla al instante para order/numeric/
    # fill -- el profesor veía la respuesta correcta mientras los alumnos
    # seguían respondiendo. El reveal (host_reveal, más abajo en
    # reveal_question()) es el único sitio que debe llevar esta información.
    if q["type"] in ("choice", "multi", "truefalse"):
        hq["options"] = q.get("options", ["Verdadero", "Falso"])
    hq["players_total"] = len(room.players)
    await room.send_host(hq)

    if room.timer_task and not room.timer_task.done():
        room.timer_task.cancel()
    room.timer_task = asyncio.create_task(question_timer(room, room.q_index, tlimit))


async def question_timer(room: Room, q_index: int, tlimit: int):
    try:
        await asyncio.sleep(tlimit)
        async with room.lock:
            if room.state == "question" and room.q_index == q_index:
                await reveal_question(room)
    except asyncio.CancelledError:
        pass


def _player_status(p: Player) -> str:
    """ok = acierto total, partial = parcial, bad = fallo, none = sin responder."""
    if p.last_frac is None:
        return "none"
    if p.last_frac >= 0.999:
        return "ok"
    return "partial" if p.last_frac > 0 else "bad"


def results_payload(room: Room) -> List[dict]:
    """Quién ha acertado/fallado en la pregunta que se acaba de revelar."""
    order = {"ok": 0, "partial": 1, "bad": 2, "none": 3}
    rows = [{"name": p.name, "avatar": p.avatar, "team": p.team, "status": _player_status(p),
             "points": p.last_points} for p in room.players.values()]
    rows.sort(key=lambda r: (order[r["status"]], -r["points"], r["name"]))
    return rows


async def reveal_question(room: Room):
    q = room.current_question
    if q is None:
        return
    room.state = "reveal"
    full = room.scoreboard()
    rank_by = {x["name"]: i + 1 for i, x in enumerate(full)}
    n = len(full)
    has_next = room.q_index + 1 < len(room.quiz["questions"])
    correct = correct_repr(q)
    explain = q.get("explain", "")
    for p in room.players.values():
        await _safe_send(p, {"type": "reveal", "correct": correct, "qtype": q["type"],
                             "status": _player_status(p), "explain": explain,
                             "you_got": p.last_points, "score": p.score, "streak": p.streak,
                             "rank": rank_by.get(p.name, n), "players": n,
                             "has_next": has_next, "q_index": room.q_index + 1,
                             "q_total": len(room.quiz["questions"])})
    st = room.stats[room.q_index] if room.q_index < len(room.stats) else {}
    await room.send_host({"type": "host_reveal", "correct": correct, "qtype": q["type"],
                          "answer_text": q.get("answer", "") if q["type"] in ("fill", "numeric") else "",
                          "correct_order": q.get("items", []) if q["type"] == "order" else [],
                          "options": q.get("options", []),
                          "explain": explain,
                          "results": results_payload(room),
                          "scoreboard": room.scoreboard(top=5),
                          "team_board": room.team_board(),
                          "dist": st.get("dist", {}),
                          "answered": sum(1 for p in room.players.values() if p.answered),
                          "total": len(room.players), "has_next": has_next})


async def _safe_send(p: Player, payload: dict):
    if p.ws:
        try:
            await p.ws.send_json(payload)
        except Exception:
            p.ws = None


# Tipos en los que el alumno puede corregir su respuesta mientras dura la
# pregunta. Ahora todos: el servidor revierte la puntuación y el desglose de
# la respuesta anterior antes de aplicar la nueva.
EDITABLE_TYPES = ("fill", "numeric", "choice", "truefalse", "multi", "order",
                  "match", "cloze", "classify")


async def submit_answer(room: Room, player: Player, answer):
    if room.state != "question":
        return
    q = room.current_question
    if q is None:
        return
    editable = q["type"] in EDITABLE_TYPES
    if player.answered and not editable:
        return
    # Defensa contra CPU-DoS en normalize() (sink O(N) sobre la cadena del
    # jugador). Un fill legítimo rara vez supera 50 chars; 200 es generoso.
    # Si llega algo más grande, se acorta antes de tocar grade() — el coste
    # CPU pasa a O(1) sobre el cap.
    if isinstance(answer, str) and len(answer) > MAX_ANSWER_LEN:
        answer = answer[:MAX_ANSWER_LEN]
    st = room.stats[room.q_index]
    edited = player.answered
    prev_answer = player.last_answer
    if edited and player._snap is not None:
        # Deshace el efecto de la respuesta anterior antes de puntuar la nueva.
        snap = player._snap
        if player.last_frac is not None and player.last_frac >= 0.999:
            st["correct"] = max(0, st["correct"] - 1)
        player.score, player.streak, player.boost = snap["score"], snap["streak"], snap["boost"]
    else:
        player._snap = {"score": player.score, "streak": player.streak, "boost": player.boost}
        st["answered"] += 1
    player.answered = True
    frac = grade(q, answer)
    player.last_frac = frac
    if q["type"] in ("choice", "truefalse") and answer is not None:
        # Descuenta del desglose la opción marcada en el envío anterior.
        if edited and prev_answer is not None:
            prev_key = str(prev_answer)
            prev_val = st["dist"].get(prev_key, 0) - 1
            if prev_val > 0:
                st["dist"][prev_key] = prev_val
            else:
                st["dist"].pop(prev_key, None)
        key = str(answer)
        st["dist"][key] = st["dist"].get(key, 0) + 1
    elif q["type"] == "multi" and isinstance(answer, list):
        # A diferencia de choice/truefalse (un índice por respuesta), aquí
        # `answer` es una lista de índices seleccionados: se cuenta cada
        # opción marcada por separado, con la misma clave "índice como
        # string" que ya espera el desglose por opción del panel del
        # profesor (host.html renderReveal -> dist[i]). Antes de este fix
        # `dist` nunca se rellenaba para "multi" y el profesor siempre veía
        # 0 respuestas por opción pese a que sí se habían contado.
        if edited and isinstance(prev_answer, (list, tuple)):
            for a in prev_answer:
                try:
                    prev_key = str(int(a))
                except (TypeError, ValueError):
                    continue
                prev_val = st["dist"].get(prev_key, 0) - 1
                if prev_val > 0:
                    st["dist"][prev_key] = prev_val
                else:
                    st["dist"].pop(prev_key, None)
        for a in answer:
            try:
                key = str(int(a))
            except (TypeError, ValueError):
                continue
            st["dist"][key] = st["dist"].get(key, 0) + 1
    player.last_answer = list(answer) if isinstance(answer, list) else answer
    if frac >= 0.999:
        st["correct"] += 1

    if frac > 0:
        now = time.time()
        if frac >= 0.999:
            # El bonus de velocidad se fija en el primer acierto: si el alumno
            # corrige después una respuesta que ya era correcta (una tilde, una
            # mayúscula...), no pierde puntos por tardar en editarla.
            if player.correct_at is None:
                player.correct_at = now
            elapsed = player.correct_at - room.q_started_at
        else:
            # Si se cambia a una respuesta incorrecta, se pierde el ancla: un
            # acierto posterior se puntúa con el tiempo real de ese acierto.
            player.correct_at = None
            elapsed = now - room.q_started_at
        tlimit = max(1, question_time_limit(q))
        speed = max(0.0, 1.0 - (elapsed / tlimit))
        points = int((BASE_POINTS + SPEED_BONUS * speed) * frac)
        if frac >= 0.999:
            player.streak += 1
            points += min(player.streak - 1, 5) * 50
        else:
            player.streak = 0
        if player.boost:
            points *= 2
        player.score += points
        player.last_points = points
    else:
        player.streak = 0
        player.last_points = 0
    boosted = player.boost
    player.boost = False

    await _safe_send(player, {"type": "answer_ack", "received": True, "boosted": boosted,
                              "edited": edited, "editable": editable})
    answered = sum(1 for p in room.players.values() if p.answered)
    await room.send_host({"type": "progress", "answered": answered, "total": len(room.players)})
    # No se revela al instante cuando todos han respondido: se mantiene el
    # tiempo completo para que cualquiera pueda corregir su respuesta. El
    # profesor puede cerrar antes con el botón "Revelar ya" del host.


def csv_safe(value) -> str:
    """Neutraliza inyección de fórmulas CSV (CWE-1236): si la celda empieza
    por un carácter que Excel/LibreOffice/Sheets interpretan como inicio de
    fórmula (=+-@ o tabulador/retorno), se antepone una comilla simple para
    que se abra como texto literal en vez de ejecutarse como fórmula."""
    s = str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def save_result(room: Room):
    try:
        # La foto subida no se conserva en el histórico: se elimina del disco
        # en cuanto termina la partida (ver cleanup_uploaded_avatars), así que
        # tampoco tiene sentido dejar un enlace muerto guardado para siempre.
        players = [{"name": p.name, "score": p.score, "team": p.team,
                    "avatar": "" if _AVATAR_UPLOAD_RE.match(p.avatar or "") else p.avatar}
                   for p in sorted(room.players.values(), key=lambda x: x.score, reverse=True)]
        data = {"players": players, "questions": room.stats, "teams": room.team_board(),
                "teams_on": room.teams_on}
        conn = db()
        conn.execute("INSERT INTO results (code, quiz_title, theme, mode, started_at, ended_at, data, owner) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (room.code, room.quiz.get("title", "?") if room.quiz else "?",
                      room.quiz.get("theme", "") if room.quiz else "", "live",
                      room.started_at, time.strftime("%Y-%m-%d %H:%M"), json.dumps(data, ensure_ascii=False),
                      room.owner))
        conn.commit()
        conn.close()
    except Exception:
        pass


def cleanup_uploaded_avatars(room: Room):
    """Borra del disco las fotos de perfil subidas (/upload/avatar) por los
    jugadores de la sala al terminar la partida: ya no se usan en ningún
    quiz/sala activa, y save_result() no dejó ninguna referencia a ellas en
    el histórico, así que no hay razón para conservarlas en /static/uploads
    de forma indefinida.

    Defensa contra IDOR cross-player (CWE-639/284/73): un atacante puede
    declarar como avatar la ruta /static/uploads/<hex>.<ext> de una imagen
    de pregunta de otro profesor (la aprende en una sola partida vía
    player_question_payload → q.image) y, al terminar una sala en la que
    figure como jugador, conseguir que end_game() borre ese fichero del
    disco de forma permanente.

    Solo se borra un path si se cumplen LAS DOS condiciones:
      1. Aparece en _UPLOAD_OWNER (es decir, fue subido vía /upload/avatar
         alguna vez — descarta paths inventados / no existentes).
      2. La IP que lo subió está en room.player_ips (algún jugador de
         ESTA sala subió ese fichero). Esto cierra el bypass del fix
         anterior (eabeb71), que solo iteraba sobre room.uploaded_files
         y dejaba al atacante inyectar paths arbitrarios en su propia sala
         para que el cleanup los borrase.
    """
    for avatar_path in room.uploaded_files:
        owner_ip = _UPLOAD_OWNER.get(avatar_path)
        if not owner_ip or owner_ip not in room.player_ips:
            continue
        fname = avatar_path.rsplit("/", 1)[-1]
        path = os.path.join(AVATAR_DIR, fname)
        try:
            os.remove(path)
        except OSError:
            pass


def _sweep_avatars(max_age: int = AVATAR_MAX_AGE):
    """Borra fotos de perfil con más de max_age segundos que no use ningún
    jugador de una sala activa (fotos subidas y nunca usadas, salas cerradas
    sin terminar, reinicios del servicio...)."""
    in_use = set()
    for r in ROOMS.values():
        if r.state != "ended":
            in_use.update(p.avatar for p in r.players.values())
    now = time.time()
    try:
        names = os.listdir(AVATAR_DIR)
    except OSError:
        return
    for fname in names:
        if fname.startswith("."):
            continue
        if "/static/uploads/avatars/" + fname in in_use:
            continue
        path = os.path.join(AVATAR_DIR, fname)
        try:
            if now - os.path.getmtime(path) >= max_age:
                os.remove(path)
        except OSError:
            pass


async def _avatar_sweeper():
    while True:
        await asyncio.sleep(600)
        try:
            await asyncio.to_thread(_sweep_avatars)
        except Exception:
            pass


async def end_game(room: Room):
    room.state = "ended"
    podium = room.scoreboard(top=3)
    full = room.scoreboard()
    save_result(room)
    cleanup_uploaded_avatars(room)
    await room.send_host({"type": "host_end", "podium": podium, "scoreboard": full,
                          "team_board": room.team_board(), "teams_on": room.teams_on})
    for p in room.players.values():
        rank = next((i for i, x in enumerate(full) if x["name"] == p.name), 0) + 1
        await _safe_send(p, {"type": "end", "rank": rank, "score": p.score,
                             "total": len(full), "podium": podium,
                             "team_board": room.team_board(), "teams_on": room.teams_on})


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def make_session(username: str) -> str:
    u = get_user(username)
    epoch = u["session_epoch"] if u else 0
    return serializer.dumps({"u": username, "v": epoch})


def read_session(token: Optional[str]) -> Optional[str]:
    """Además de comprobar la firma, valida que el token siga en la misma
    "época" de sesión del usuario -- logout y cambio de contraseña
    incrementan session_epoch, lo que invalida de inmediato en el servidor
    cualquier cookie firmada anterior, en vez de confiar solo en que el
    cliente la borre."""
    if not token:
        return None
    try:
        data = serializer.loads(token)
    except BadSignature:
        return None
    username = data.get("u")
    if not username:
        return None
    u = get_user(username)
    if not u or u["session_epoch"] != data.get("v", 0):
        return None
    return username


def bump_session_epoch(username: str):
    conn = db()
    conn.execute("UPDATE users SET session_epoch = session_epoch + 1 WHERE username=?", (username,))
    conn.commit()
    conn.close()


def get_user(username: str):
    conn = db()
    u = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    conn.close()
    return u


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Las salas viven en memoria: tras un reinicio no queda ninguna partida,
    # así que cualquier foto de perfil que haya en disco es huérfana.
    _sweep_avatars(max_age=0)
    sweeper = asyncio.create_task(_avatar_sweeper())
    try:
        yield
    finally:
        sweeper.cancel()


app = FastAPI(title="Quizly", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


# CSP estricta: el contenido que el usuario (un profesor autenticado) puede
# inyectar son imágenes de pregunta y avatares. Por defecto solo permitimos
# recursos del propio origen + data: para avatares raster. Si en el futuro
# se quieren imágenes remotas, se meterán vía /upload/quiz-image y se
# servirán desde /static, sin necesidad de relajar img-src.
_CSP = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "   # unsafe-inline por los style="" inline que usan los templates
    # unsafe-inline por los onclick="" y los <script> inline que usan las plantillas
    # (admin/host/play/join/results/account...). Sin esto, script-src 'self' bloquea
    # TODO el JS de la app en cualquier navegador moderno -- decisión consciente
    # de restaurar funcionalidad ya; el resto de mitigaciones (saneado de imágenes/
    # avatares, CSP en el resto de directivas, etc.) siguen intactas.
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "                  # los WebSockets son same-origin (wss://location.host)
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    # Solo emitimos CSP en respuestas HTML; en /static/* y JSON no aporta y
    # puede romper assets servidos por Starlette con su propio Content-Type.
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        response.headers.setdefault("Content-Security-Policy", _CSP)
    return response


# CVE-2025-62727 (Starlette >=0.39.0,<0.49.1): el parser de Range en
# FileResponse es O(n²) con la longitud de la cabecera. Un GET no autenticado
# a /static/* con "Range: bytes=0000…a-" de N dígitos bloquea el event loop
# N²/4 segundos (≈16s con N=80000). uvicorn arranca con --workers 1 en el
# Dockerfile, así que una sola petición tira el servicio entero.
# Workaround defensivo en profundidad: rechazamos cualquier Range con más de
# _RANGE_MAX_DIGITS dígitos antes de que llegue a Starlette. Los rangos
# legítimos sobre assets de esta app (logo 120px, avatares, etc.) no superan
# los 7 dígitos; 32 deja margen de sobra para valores atípicos sin permitir
# el ataque.
_RANGE_MAX_DIGITS = 32


@app.middleware("http")
async def _reject_oversized_range(request: Request, call_next):
    http_range = request.headers.get("range", "")
    if http_range and sum(c.isdigit() for c in http_range) > _RANGE_MAX_DIGITS:
        return PlainTextResponse("Range header demasiado largo.", 400)
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
async def landing(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    return templates.TemplateResponse("index.html", {"request": request, "user": user})


@app.get("/manifest.webmanifest")
async def manifest():
    return JSONResponse({
        "name": "Quizly", "short_name": "Quizly", "start_url": "/", "display": "standalone",
        "background_color": "#020617", "theme_color": "#020617",
        "icons": [{"src": "/static/logo_120.png", "sizes": "120x120", "type": "image/png"},
                  {"src": "/static/logo_120.png", "sizes": "512x512", "type": "image/png"}]
    })


@app.get("/sw.js")
async def service_worker():
    # IMPORTANTE: el SW NO debe cachear HTML/dinámico (home, login, admin...),
    # porque serviría sesión y tema obsoletos. Solo assets estáticos versionados.
    js = """
const C='quizly-v3';
self.addEventListener('install',e=>{self.skipWaiting();});
self.addEventListener('activate',e=>{e.waitUntil(
  caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k)))).then(()=>self.clients.claim())
);});
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method==='GET' && u.pathname.startsWith('/static/') && u.pathname.indexOf('/uploads/')<0){
    e.respondWith(caches.open(C).then(c=>c.match(e.request).then(r=>r||fetch(e.request).then(res=>{
      c.put(e.request,res.clone()); return res;}))));
  }
});
"""
    return Response(js, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: Optional[str] = None):
    return templates.TemplateResponse("login.html", {"request": request, "error": error})


@app.post("/login")
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    if not rate_ok("login:" + client_ip(request), 10, 60):
        return RedirectResponse("/login?error=1", status_code=303)
    row = get_user(username)
    if not row or row["password"] != hash_pw(password):
        return RedirectResponse("/login?error=1", status_code=303)
    resp = RedirectResponse("/admin", status_code=303)
    # Recordar sesión 30 días. Secure: la cookie solo viaja por HTTPS.
    resp.set_cookie("quizly_session", make_session(username), httponly=True,
                    secure=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return resp


@app.get("/logout")
async def logout(quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if user:
        bump_session_epoch(user)
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie("quizly_session")
    return resp


def visible_quizzes(user: str, role: str):
    conn = db()
    if role == "admin":
        rows = conn.execute("SELECT * FROM quizzes ORDER BY folder, id").fetchall()
    else:
        rows = conn.execute("SELECT * FROM quizzes WHERE owner=? ORDER BY folder, id",
                            (user,)).fetchall()
    conn.close()
    return rows


def owns_quiz(user: str, role: str, owner: Optional[str]) -> bool:
    """Autorización a nivel de objeto: fail-closed como owns_room() y
    owns_result(). Una quiz sin owner (legacy) no es un 'banco compartido':
    tras el backfill en init_db esas filas quedan con owner='admin' y
    solo son visibles/editables para el administrador. Cualquier teacher
    que intente update/delete/export/load de una quiz ajena (incl. una
    legacy antes de aplicar el backfill) recibe 403."""
    return role == "admin" or owner == user


def owns_room(user: str, role: str, room: "Room") -> bool:
    """A diferencia de owns_quiz(), una sala sin owner NO se considera de nadie:
    las salas siempre se crean con owner asignado, así que None es fail-closed."""
    return role == "admin" or room.owner == user


def owns_result(user: str, role: str, owner: Optional[str]) -> bool:
    """Mismo criterio que owns_room() (fail-closed): un resultado sin owner
    NO se considera de nadie. Los resultados contienen datos de alumnos y el
    histórico siempre se genera desde una sala con owner asignado, así que
    None solo aparece en filas legacy y debe quedar visible únicamente para
    admin (que ve todo). Un resultado sin dueño no es un "banco compartido"."""
    return role == "admin" or owner == user


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return RedirectResponse("/login", status_code=303)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    rows = visible_quizzes(user, role)
    quiz_list = [{"id": q["id"], "title": q["title"], "theme": q["theme"], "kind": q["kind"],
                  "folder": q["folder"] or "General", "n": len(json.loads(q["questions"]))} for q in rows]
    folders = sorted(set(q["folder"] for q in quiz_list))
    return templates.TemplateResponse("admin.html", {"request": request, "user": user, "role": role,
                                                     "quizzes": quiz_list, "folders": folders,
                                                     "ai_on": bool(ANTHROPIC_KEY),
                                                     "answer_extra": ANSWER_TIME_EXTRA})


# ---- CRUD quizzes ----------------------------------------------------------
async def _read_json_body(request: Request, max_bytes: int = MAX_BODY) -> Optional[dict]:
    """Lee el cuerpo JSON con tope duro de bytes (defensa contra DoS por
    payload enorme, CWE-400/770). Devuelve el dict parseado o None si
    excede el tope o el cuerpo no es JSON válido. Centraliza el patrón de
    streaming acotado que import_quiz introdujo."""
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            return None
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks))
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _clip(v, n=MAX_Q_OPTION) -> str:
    return (v if isinstance(v, str) else str(v))[:n]


def _sanitize_rich_question(q: dict):
    """Acota los campos de los tipos match / cloze / classify."""
    t = q.get("type")
    if t == "match":
        pairs = q.get("pairs")
        q["pairs"] = [[_clip(a), _clip(b)] for a, b in
                      (pr for pr in (pairs if isinstance(pairs, list) else [])[:MAX_Q_PAIRS]
                       if isinstance(pr, (list, tuple)) and len(pr) == 2)]
    elif t == "cloze":
        for fld, cap in (("blanks", MAX_Q_PAIRS), ("distractors", 6)):
            v = q.get(fld)
            q[fld] = [_clip(x) for x in (v if isinstance(v, list) else [])[:cap]]
    elif t == "classify":
        cats = q.get("categories")
        q["categories"] = [_clip(c) for c in (cats if isinstance(cats, list) else [])[:MAX_Q_CATS]]
        out = []
        for it in (q.get("citems") if isinstance(q.get("citems"), list) else [])[:MAX_Q_ITEMS]:
            if isinstance(it, dict):
                try:
                    out.append({"t": _clip(it.get("t", "")), "c": int(it.get("c", 0))})
                except (TypeError, ValueError):
                    pass
        q["citems"] = out


def _question_ok(q: dict) -> bool:
    """Descarta preguntas de los tipos nuevos con estructura inválida
    (evita que una pregunta mal formada rompa la sala en directo)."""
    t = q.get("type")
    if t == "match":
        return 2 <= len(q.get("pairs", [])) <= MAX_Q_PAIRS and all(a and b for a, b in q["pairs"])
    if t == "cloze":
        n = len(q.get("blanks", []))
        return 1 <= n and all(q["blanks"]) and isinstance(q.get("text"), str) and q["text"].count("____") == n
    if t == "classify":
        cats, items = q.get("categories", []), q.get("citems", [])
        return (2 <= len(cats) and len(items) >= 2 and all(it["t"] for it in items)
                and all(0 <= it["c"] < len(cats) for it in items)
                and len({it["t"] for it in items}) == len(items))
    return True


def _parse_quiz(data):
    if not isinstance(data, dict):
        return ("", "General", "mixto", "General", [])
    # Topes por campo (defensa contra quizzes sobredimensionados que se
    # quedan persistidos en BD y degradan /admin y /host/{code}).
    title = (data.get("title") or "")[:MAX_TITLE].strip()
    theme = ((data.get("theme") or "General")[:MAX_THEME]).strip() or "General"
    kind = ((data.get("kind") or "mixto")[:MAX_KIND]).strip() or "mixto"
    folder = ((data.get("folder") or "General")[:MAX_FOLDER]).strip() or "General"
    questions = data.get("questions", [])
    if not isinstance(questions, list):
        questions = []
    # Límite de preguntas: evita payloads gigantes que congelan /admin en
    # render (parsea todos los quizzes) y los WS de sala.
    if len(questions) > MAX_QUESTIONS:
        questions = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        # Topes por campo de pregunta.
        if isinstance(q.get("text"), str):
            q["text"] = q["text"][:MAX_Q_TEXT]
        elif "text" in q:
            q["text"] = ""
        if isinstance(q.get("answer"), str):
            q["answer"] = q["answer"][:MAX_Q_ANSWER]
        opts = q.get("options")
        if isinstance(opts, list):
            q["options"] = [
                ((o if isinstance(o, str) else str(o))[:MAX_Q_OPTION])
                for o in opts[:MAX_Q_OPTIONS]
            ]
        items = q.get("items")
        if isinstance(items, list):
            q["items"] = [
                ((it if isinstance(it, str) else str(it))[:MAX_Q_OPTION])
                for it in items[:MAX_Q_ITEMS]
            ]
        accepted = q.get("accepted")
        if isinstance(accepted, list):
            q["accepted"] = [
                ((a if isinstance(a, str) else str(a))[:MAX_Q_ANSWER])
                for a in accepted[:MAX_Q_OPTIONS]
            ]
        # Saneamiento del campo "image" de cada pregunta: evita que un profesor
        # almacene una URL externa o un data: malicioso que se sirva luego a
        # todos los alumnos en el img.src de la pregunta (tracking / XSS).
        q["image"] = clean_image(q.get("image", ""))
        # Campos de contenido enriquecido (bloque de código y explicación).
        for fld, cap in (("code", MAX_Q_CODE), ("explain", MAX_Q_EXPLAIN)):
            if isinstance(q.get(fld), str):
                q[fld] = q[fld][:cap]
            else:
                q.pop(fld, None)
        _sanitize_rich_question(q)
    questions = [q for q in questions if isinstance(q, dict) and _question_ok(q)]
    # Defensa final: tamaño total del quiz serializado. Aunque cada campo
    # esté acotado, N preguntas x campos al tope aún podrían sumar varios MB
    # que se re-parsean en cada visita de /admin.
    if len(json.dumps(questions, ensure_ascii=False).encode("utf-8")) > MAX_QUIZ_BYTES:
        return ("", "General", "mixto", "General", [])
    return (title, theme, kind, folder, questions)


@app.post("/admin/quiz/new")
async def create_quiz(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    data = await _read_json_body(request)
    if data is None:
        return JSONResponse({"ok": False, "error": "Cuerpo inválido o demasiado grande."}, status_code=413)
    title, theme, kind, folder, questions = _parse_quiz(data)
    if not title or not questions:
        return JSONResponse({"ok": False, "error": "Faltan datos"}, status_code=400)
    conn = db()
    cur = conn.execute("INSERT INTO quizzes (title, theme, kind, questions, owner, folder) VALUES (?,?,?,?,?,?)",
                       (title, theme, kind, json.dumps(questions, ensure_ascii=False), user, folder))
    conn.commit()
    qid = cur.lastrowid
    conn.close()
    return JSONResponse({"ok": True, "id": qid})


@app.post("/admin/quiz/{quiz_id}/update")
async def update_quiz(quiz_id: int, request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    data = await _read_json_body(request)
    if data is None:
        return JSONResponse({"ok": False, "error": "Cuerpo inválido o demasiado grande."}, status_code=413)
    title, theme, kind, folder, questions = _parse_quiz(data)
    if not title or not questions:
        return JSONResponse({"ok": False, "error": "Faltan datos"}, status_code=400)
    conn = db()
    q = conn.execute("SELECT owner FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    if not q:
        conn.close()
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_quiz(user, role, q["owner"]):
        conn.close()
        return JSONResponse({"ok": False}, status_code=403)
    cur = conn.execute("UPDATE quizzes SET title=?, theme=?, kind=?, questions=?, folder=? WHERE id=?",
                       (title, theme, kind, json.dumps(questions, ensure_ascii=False), folder, quiz_id))
    conn.commit()
    found = cur.rowcount
    conn.close()
    return JSONResponse({"ok": bool(found)}, status_code=200 if found else 404)


@app.post("/admin/quiz/{quiz_id}/delete")
async def delete_quiz(quiz_id: int, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    if not q:
        conn.close()
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_quiz(user, role, q["owner"]):
        conn.close()
        return JSONResponse({"ok": False}, status_code=403)
    conn.execute("DELETE FROM quizzes WHERE id=?", (quiz_id,))
    conn.commit()
    conn.close()
    return JSONResponse({"ok": True})


@app.post("/admin/quiz/{quiz_id}/duplicate")
async def duplicate_quiz(quiz_id: int, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    if not q:
        conn.close()
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_quiz(user, role, q["owner"]):
        conn.close()
        return JSONResponse({"ok": False}, status_code=403)
    conn.execute("INSERT INTO quizzes (title, theme, kind, questions, owner, folder) VALUES (?,?,?,?,?,?)",
                 (q["title"] + " (copia)", q["theme"], q["kind"], q["questions"], user, q["folder"]))
    conn.commit()
    conn.close()
    return JSONResponse({"ok": True})


@app.get("/admin/quiz/{quiz_id}/export")
async def export_quiz(quiz_id: int, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    conn.close()
    if not q:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_quiz(user, role, q["owner"]):
        return JSONResponse({"ok": False}, status_code=403)
    payload = {"title": q["title"], "theme": q["theme"], "kind": q["kind"],
               "folder": q["folder"], "questions": json.loads(q["questions"])}
    fn = re.sub(r"[^a-zA-Z0-9_-]+", "_", q["title"])[:40]
    return Response(json.dumps(payload, ensure_ascii=False, indent=2),
                    media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{fn}.json"'})


@app.post("/admin/quiz/import")
async def import_quiz(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    # Lee el body acotado por streaming (evita DoS por payload enorme).
    data = await _read_json_body(request)
    if data is None:
        return JSONResponse({"ok": False, "error": "El archivo es demasiado grande o no es JSON válido."}, status_code=413)
    payload = data.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            payload = {}
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Sin preguntas"}, status_code=400)
    title = payload.get("title", "Importado").strip() or "Importado"
    questions = payload.get("questions", [])
    if not isinstance(questions, list) or not questions:
        return JSONResponse({"ok": False, "error": "Sin preguntas"}, status_code=400)
    if len(questions) > MAX_QUESTIONS:
        return JSONResponse({"ok": False, "error": f"Máximo {MAX_QUESTIONS} preguntas."}, status_code=400)
    # Reusa el saneador común: topes por campo y por tamaño total serializado.
    _, theme, kind, folder, questions = _parse_quiz(payload)
    if not questions:
        return JSONResponse({"ok": False, "error": f"Quiz demasiado grande (máx {MAX_QUIZ_BYTES // 1024} KB)."}, status_code=413)
    conn = db()
    conn.execute("INSERT INTO quizzes (title, theme, kind, questions, owner, folder) VALUES (?,?,?,?,?,?)",
                 (title, theme, kind,
                  json.dumps(questions, ensure_ascii=False), user, folder))
    conn.commit()
    conn.close()
    return JSONResponse({"ok": True})


# ---- IA: generar quiz con Claude ------------------------------------------
def _claude_generate(topic: str, n: int, qtype: str) -> dict:
    if not ANTHROPIC_KEY:
        return {"ok": False, "error": "IA no configurada: falta ANTHROPIC_API_KEY en el servidor."}
    schema = {
        "choice": '{"type":"choice","text":"...","options":["a","b","c","d"],"answer":<indice 0-3>,"time":20}',
        "truefalse": '{"type":"truefalse","text":"...","options":["Verdadero","Falso"],"answer":<0 o 1>,"time":15}',
        "multi": '{"type":"multi","text":"...","options":["a","b","c","d"],"answers":[<indices correctos>],"time":25}',
        "fill": '{"type":"fill","text":"frase con ____","answer":"palabra","time":20}',
        "numeric": '{"type":"numeric","text":"...","answer":<numero>,"tol":1,"min":0,"max":100,"time":20}',
        "order": '{"type":"order","text":"...","items":["primero","segundo","tercero"],"time":25}',
        "match": '{"type":"match","text":"...","pairs":[["izquierda1","derecha1"],["izquierda2","derecha2"]],"time":30}',
        "cloze": '{"type":"cloze","text":"texto con ____ huecos ____","blanks":["palabra1","palabra2"],"distractors":["falsa1"],"time":30}',
        "classify": '{"type":"classify","text":"...","categories":["A","B"],"citems":[{"t":"elemento","c":<indice categoria>}],"time":35}',
    }
    if qtype == "mixto":
        ej = "Mezcla los tipos. Cada objeto sigue uno de estos formatos:\n" + "\n".join(schema.values())
    else:
        ej = "Cada objeto con este formato exacto:\n" + schema.get(qtype, schema["choice"])
    prompt = (f"Eres un generador de cuestionarios educativos. Crea {n} preguntas en español sobre: "
              f"\"{topic}\".\n{ej}\nDevuelve EXCLUSIVAMENTE un array JSON válido, sin texto extra, "
              f"sin markdown. Las preguntas deben ser correctas y variadas.")
    body = {"model": AI_MODEL, "max_tokens": 3000,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages",
                                 data=json.dumps(body).encode(),
                                 headers={"x-api-key": ANTHROPIC_KEY,
                                          "anthropic-version": "2023-06-01",
                                          "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = json.load(r)
        text = resp["content"][0]["text"]
        m = re.search(r"\[.*\]", text, re.S)
        questions = json.loads(m.group(0) if m else text)
        # saneado mínimo
        clean = []
        for q in questions:
            if isinstance(q, dict) and q.get("text"):
                q.setdefault("time", 20)
                clean.append(q)
        if not clean:
            return {"ok": False, "error": "La IA no devolvió preguntas válidas."}
        return {"ok": True, "questions": clean}
    except Exception:  # noqa
        # Nunca filtrar detalles de la excepción al cliente (puede exponer
        # claves/stack traces del entorno).
        return {"ok": False, "error": "No se pudo generar el quiz."}


@app.post("/admin/quiz/ai")
async def ai_quiz(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    if not rate_ok("ai:" + user, 8, 60):
        return JSONResponse({"ok": False, "error": "Demasiadas peticiones, espera un momento."}, status_code=429)
    data = await request.json()
    topic = (data.get("topic") or "").strip()[:300]
    n = max(1, min(15, int(data.get("n", 5))))
    qtype = data.get("qtype", "mixto")
    if not topic:
        return JSONResponse({"ok": False, "error": "Indica un tema."}, status_code=400)
    result = await asyncio.to_thread(_claude_generate, topic, n, qtype)
    return JSONResponse(result)


# ---- Subida de foto de perfil ---------------------------------------------
def _sniff_image(raw: bytes) -> Optional[str]:
    """Detecta el formato real por magic bytes (no por content-type, falsificable).
    Devuelve la extensión corta o None. Solo se admiten imágenes raster que el
    cliente renderiza de forma segura (nada de SVG/HTML embebido)."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


def _sanitize_image(raw: bytes, ext: str) -> Optional[bytes]:
    """Re-encodifica una imagen para eliminar TODOS los metadatos (EXIF, GPS,
    fecha de captura, cámara, software, comentarios, hashes embebidos, etc).
    Aplica la orientación EXIF a los píxeles y guarda de nuevo sin pasar ningún
    campo de metadatos: Pillow solo conserva lo que se le pasa explícitamente.

    Decodificar+recodificar además descarta cualquier chunk no estándar que se
    hubiera colado (políglotas, datos anexados) salvo la imagen en sí.

    Devuelve bytes re-encodificados o None si el contenido no es decodificable
    o si la imagen declara dimensiones absurdas (defensa contra pixel bomb /
    CWE-400/409).
    """
    try:
        img = Image.open(io.BytesIO(raw))
        try:
            w, h = img.size
        except Image.DecompressionBombError:
            return None
        if w * h > MAX_AVATAR_PIXELS:
            return None
        old_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = MAX_AVATAR_PIXELS
        try:
            img = ImageOps.exif_transpose(img)  # normaliza rotación sin dejar EXIF
            buf = io.BytesIO()
            save_opts = {"format": "JPEG" if ext == "jpg" else ext.upper()}
            if ext in ("jpg", "webp"):
                save_opts["quality"] = 88
            if ext == "gif":
                save_opts["save_all"] = True
            img.save(buf, **save_opts)
            out = buf.getvalue()
        finally:
            Image.MAX_IMAGE_PIXELS = old_limit
        img.close()
        if not out or len(out) == 0:
            return None
        return out
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None


@app.post("/upload/avatar")
async def upload_avatar(request: Request, file: UploadFile = File(...)):
    # Endpoint público por diseño (jugadores anónimos en /join). El rate limit
    # por IP real mitiga abuso de almacenamiento/hosting; no exigir auth rompería
    # el flujo de entrada a sala.
    if not rate_ok("up:" + client_ip(request), 10, 60):
        return JSONResponse({"ok": False, "error": "Demasiadas subidas."}, status_code=429)
    ct = file.content_type or ""
    if not ct.startswith("image/"):
        return JSONResponse({"ok": False, "error": "Debe ser una imagen."}, status_code=400)
    # Lee con tope (3 MB + holgura): nunca leer un cuerpo arbitrario entero.
    MT = 3 * 1024 * 1024
    raw = await file.read(MT + 1)
    if len(raw) > MT:
        return JSONResponse({"ok": False, "error": "Máximo 3 MB."}, status_code=400)
    ext = _sniff_image(raw)
    if not ext:
        # Nunca guardar ficheros no-imagen (políglotas HTML/JS/SVG, etc.).
        return JSONResponse({"ok": False, "error": "El contenido no es una imagen válida."}, status_code=400)
    # Re-encode: elimina EXIF/GPS/metadatos y evita guardar el archivo crudo.
    cleaned = await asyncio.to_thread(_sanitize_image, raw, ext)
    if not cleaned:
        return JSONResponse({"ok": False, "error": "El contenido no es una imagen válida."}, status_code=400)
    name = secrets.token_hex(10) + "." + ext
    url = "/static/uploads/avatars/" + name
    with open(os.path.join(AVATAR_DIR, name), "wb") as f:
        f.write(cleaned)
    # Liga URL -> IP de subida. cleanup_uploaded_avatars usa esto para
    # distinguir ficheros subidos legítimamente de paths arbitrarios
    # declarados como avatar por un atacante.
    _UPLOAD_OWNER[url] = client_ip(request)
    return JSONResponse({"ok": True, "url": url})


# ---- Cuenta / profesores ---------------------------------------------------
def _safe_username(un: str) -> bool:
    """Valida el conjunto de caracteres del nombre de usuario (alta de
    profesores): letras/números (incl. acentos) y separadores comunes, sin
    espacios ni caracteres de control. El renderizado JS (onclick) está
    protegido con |tojson, pero restringir el charset aquí evita almacenar
    payloads de XSS en users."""
    if not 1 <= len(un) <= 64:
        return False
    return all(c.isalnum() or c in "._@+-" for c in un)


@app.get("/admin/account", response_class=HTMLResponse)
async def account_page(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return RedirectResponse("/login", status_code=303)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    teachers = []
    if role == "admin":
        teachers = [dict(r) for r in conn.execute("SELECT username, role FROM users ORDER BY username").fetchall()]
    # El token completo NUNCA vuelve a enviarse al navegador tras su creación:
    # solo un id opaco (para poder revocarlo) y una vista previa truncada.
    tokens = [dict(r) for r in conn.execute(
        "SELECT id, label, created_at, last_used, LEFT(token, 10) AS preview "
        "FROM api_tokens WHERE owner=? ORDER BY created_at DESC",
        (user,)).fetchall()]
    conn.close()
    return templates.TemplateResponse("account.html", {"request": request, "user": user,
                                                       "role": role, "teachers": teachers, "tokens": tokens})


@app.post("/admin/account/password")
async def change_password(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    data = await request.json()
    cur, new = data.get("current", ""), data.get("new", "")
    u = get_user(user)
    if not u or u["password"] != hash_pw(cur):
        return JSONResponse({"ok": False, "error": "Contraseña actual incorrecta."}, status_code=400)
    if len(new) < 4:
        return JSONResponse({"ok": False, "error": "Mínimo 4 caracteres."}, status_code=400)
    conn = db()
    conn.execute("UPDATE users SET password=? WHERE username=?", (hash_pw(new), user))
    conn.commit()
    conn.close()
    bump_session_epoch(user)
    return JSONResponse({"ok": True})


@app.post("/admin/account/teacher")
async def add_teacher(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    u = get_user(user) if user else None
    if not u or u["role"] != "admin":
        return JSONResponse({"ok": False}, status_code=403)
    data = await request.json()
    un = (data.get("username") or "").strip()
    pw = data.get("password") or ""
    if not un or len(pw) < 4:
        return JSONResponse({"ok": False, "error": "Usuario y contraseña (mín 4) requeridos."}, status_code=400)
    if not _safe_username(un):
        return JSONResponse({"ok": False, "error": "El nombre de usuario solo puede contener letras, números y . _ @ + -"}, status_code=400)
    conn = db()
    try:
        conn.execute("INSERT INTO users (username, password, role) VALUES (?,?,?)",
                     (un, hash_pw(pw), "teacher"))
        conn.commit()
    except IntegrityError:
        conn.close()
        return JSONResponse({"ok": False, "error": "Ese usuario ya existe."}, status_code=400)
    conn.close()
    return JSONResponse({"ok": True})


@app.post("/admin/account/teacher/delete")
async def del_teacher(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    u = get_user(user) if user else None
    if not u or u["role"] != "admin":
        return JSONResponse({"ok": False}, status_code=403)
    un = (await request.json()).get("username", "")
    if un == "admin":
        return JSONResponse({"ok": False, "error": "No se puede borrar admin."}, status_code=400)
    conn = db()
    conn.execute("DELETE FROM users WHERE username=? AND role!='admin'", (un,))
    conn.commit()
    conn.close()
    return JSONResponse({"ok": True})


# ---- Resultados / historial ------------------------------------------------
@app.get("/admin/results", response_class=HTMLResponse)
async def results_page(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return RedirectResponse("/login", status_code=303)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    if role == "admin":
        rows = conn.execute(
            "SELECT id, quiz_title, theme, mode, ended_at, data FROM results ORDER BY id DESC LIMIT 100").fetchall()
    else:
        rows = conn.execute(
            "SELECT id, quiz_title, theme, mode, ended_at, data FROM results "
            "WHERE owner=? ORDER BY id DESC LIMIT 100", (user,)).fetchall()
    conn.close()
    items = []
    for r in rows:
        d = json.loads(r["data"])
        items.append({"id": r["id"], "title": r["quiz_title"], "theme": r["theme"],
                      "mode": r["mode"], "ended_at": r["ended_at"],
                      "players": len(d.get("players", [])),
                      "winner": (d["players"][0]["name"] if d.get("players") else "—")})
    return templates.TemplateResponse("results.html", {"request": request, "items": items})


@app.get("/admin/results/{rid}", response_class=HTMLResponse)
async def result_detail(rid: int, request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return RedirectResponse("/login", status_code=303)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    r = conn.execute("SELECT * FROM results WHERE id=?", (rid,)).fetchone()
    conn.close()
    if not r:
        return RedirectResponse("/admin/results", status_code=303)
    if not owns_result(user, role, r["owner"]):
        return RedirectResponse("/admin/results", status_code=303)
    d = json.loads(r["data"])
    return templates.TemplateResponse("result_detail.html", {"request": request, "r": dict(r), "d": d})


@app.get("/admin/results/{rid}/csv")
async def result_csv(rid: int, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    r = conn.execute("SELECT * FROM results WHERE id=?", (rid,)).fetchone()
    conn.close()
    if not r:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_result(user, role, r["owner"]):
        return JSONResponse({"ok": False}, status_code=403)
    d = json.loads(r["data"])
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Puesto", "Jugador", "Equipo", "Puntos"])
    for i, p in enumerate(d.get("players", [])):
        w.writerow([i + 1, csv_safe(p["name"]), csv_safe(p.get("team", "")), p["score"]])
    w.writerow([])
    w.writerow(["Pregunta", "Tipo", "Respondieron", "Aciertos"])
    for q in d.get("questions", []):
        w.writerow([csv_safe(q.get("text", "")), q.get("type", ""), q.get("answered", 0), q.get("correct", 0)])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="resultado_{rid}.csv"'})


# ---- Host / Sala -----------------------------------------------------------
@app.post("/admin/room/create")
async def create_room(quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    if role != "admin" and num_salas_activas(user) >= MAX_SALAS_POR_USER:
        return JSONResponse({"ok": False, "error": "Demasiadas salas activas."}, status_code=429)
    code = new_code()
    room = Room(code)
    room.owner = user
    ROOMS[code] = room
    return JSONResponse({"ok": True, "code": code})


@app.get("/host/{code}", response_class=HTMLResponse)
async def host_page(request: Request, code: str, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if code not in ROOMS:
        return RedirectResponse("/admin", status_code=303)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    if not owns_room(user, role, ROOMS[code]):
        return RedirectResponse("/admin", status_code=303)
    rows = visible_quizzes(user, role)
    quiz_list = [{"id": q["id"], "title": q["title"], "theme": q["theme"], "kind": q["kind"],
                  "folder": q["folder"] or "General", "n": len(json.loads(q["questions"]))} for q in rows]
    return templates.TemplateResponse("host.html", {"request": request, "code": code, "quizzes": quiz_list})


@app.get("/join", response_class=HTMLResponse)
@app.get("/join/{code}", response_class=HTMLResponse)
async def join_page(request: Request, code: str = ""):
    if not rate_ok("join:" + client_ip(request), 150, 60):
        return PlainTextResponse("Demasiadas peticiones. Inténtalo de nuevo en un minuto.",
                                 status_code=429)
    return templates.TemplateResponse("join.html", {"request": request, "code": code,
                                                    "avatars": AVATARS})


@app.get("/play/{code}", response_class=HTMLResponse)
async def play_page(request: Request, code: str):
    return templates.TemplateResponse("play.html", {"request": request, "code": code})


@app.get("/api/room/{code}/exists")
async def room_exists(code: str, request: Request):
    if not rate_ok("roomex:" + client_ip(request), 150, 60):
        return JSONResponse({"exists": False, "joinable": False, "error": "Demasiadas peticiones."},
                            status_code=429)
    room = ROOMS.get(code)
    return {"exists": room is not None, "joinable": room is not None and room.state == "lobby"}


@app.get("/api/quiz/{quiz_id}")
async def get_quiz(quiz_id: int, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    u = get_user(user)
    role = u["role"] if u else "teacher"
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    conn.close()
    if not q:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_quiz(user, role, q["owner"]):
        return JSONResponse({"ok": False}, status_code=403)
    return {"ok": True, "title": q["title"], "theme": q["theme"], "kind": q["kind"],
            "folder": q["folder"] or "General", "questions": json.loads(q["questions"])}


# ---------------------------------------------------------------------------
# API REST v1 con token Bearer (para gestionar desde Claude Code)
# ---------------------------------------------------------------------------
QUESTION_SCHEMA = {
    "choice": {"type": "choice", "text": "enunciado", "options": ["a", "b", "c", "d"],
               "answer": "indice 0-3 de la correcta", "time": 20, "image": "(opcional URL)"},
    "truefalse": {"type": "truefalse", "text": "afirmacion", "options": ["Verdadero", "Falso"],
                  "answer": "0=Verdadero, 1=Falso", "time": 15},
    "multi": {"type": "multi", "text": "enunciado", "options": ["a", "b", "c", "d"],
              "answers": "lista de indices correctos, p.ej [0,2]", "time": 25},
    "fill": {"type": "fill", "text": "frase con ____", "answer": "palabra",
             "accepted": "(opcional) lista de respuestas validas", "time": 20},
    "numeric": {"type": "numeric", "text": "enunciado", "answer": "numero",
                "tol": "tolerancia +/-", "min": 0, "max": 100, "time": 20},
    "order": {"type": "order", "text": "enunciado", "items": ["primero", "segundo", "tercero"],
              "time": 25, "note": "items en el ORDEN CORRECTO; se muestran barajados"},
    "match": {"type": "match", "text": "enunciado", "pairs": [["izq1", "der1"], ["izq2", "der2"]],
              "time": 30, "note": "2-8 pares; las columnas derechas se muestran barajadas"},
    "cloze": {"type": "cloze", "text": "texto con ____ huecos", "blanks": ["palabra"],
              "distractors": ["(opcional) palabras falsas"], "time": 30,
              "note": "el nº de '____' del texto debe coincidir con len(blanks); los alumnos arrastran palabras a los huecos"},
    "classify": {"type": "classify", "text": "enunciado", "categories": ["A", "B"],
                 "citems": [{"t": "elemento", "c": "indice de su categoria"}], "time": 35,
                 "note": "los alumnos arrastran cada elemento a su categoria (2-4 categorias)"},
}
# Campos opcionales aplicables a cualquier tipo: "code" (bloque de codigo mostrado
# bajo el enunciado, max 1500 car.) y "explain" (explicacion tras revelar, max 300).


def token_owner(request: Request) -> Optional[dict]:
    """Devuelve {'owner','role'} si el header Authorization: Bearer <token> es válido."""
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("bearer "):
        return None
    tok = h[7:].strip()
    conn = db()
    r = conn.execute("SELECT owner FROM api_tokens WHERE token=?", (tok,)).fetchone()
    if r:
        conn.execute("UPDATE api_tokens SET last_used=? WHERE token=?",
                     (time.strftime("%Y-%m-%d %H:%M"), tok))
        conn.commit()
    conn.close()
    if not r:
        return None
    u = get_user(r["owner"])
    return {"owner": r["owner"], "role": u["role"] if u else "teacher"}


def _api_quiz_row(q):
    return {"id": q["id"], "title": q["title"], "theme": q["theme"], "kind": q["kind"],
            "folder": q["folder"] or "General", "n": len(json.loads(q["questions"]))}


@app.get("/api/v1/whoami")
async def api_whoami(request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido o ausente."}, status_code=401)
    return {"ok": True, "user": a["owner"], "role": a["role"], "app": "Quizly"}


@app.get("/api/v1/schema")
async def api_schema(request: Request):
    if not token_owner(request):
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    return {"ok": True, "question_types": QUESTION_SCHEMA,
            "quiz_format": {"title": "str", "theme": "str", "folder": "str",
                            "kind": "test|mixto|...", "questions": "[ ...preguntas... ]"},
            "endpoints": {
                "quizzes": ["GET /api/v1/quizzes", "GET /api/v1/quizzes/{id}",
                            "POST /api/v1/quizzes", "PUT /api/v1/quizzes/{id}",
                            "DELETE /api/v1/quizzes/{id}", "POST /api/v1/quizzes/{id}/duplicate"],
                "rooms_live": ["POST /api/v1/rooms", "GET /api/v1/rooms/{code}",
                               "POST /api/v1/rooms/{code}/config", "POST /api/v1/rooms/{code}/load {quiz_id}",
                               "POST /api/v1/rooms/{code}/start", "POST /api/v1/rooms/{code}/next",
                               "POST /api/v1/rooms/{code}/reveal", "POST /api/v1/rooms/{code}/end",
                               "POST /api/v1/rooms/{code}/kick {pid}"],
                "analytics": ["GET /api/v1/results", "GET /api/v1/results/{id}"],
                "admin_only": ["GET /api/v1/teachers", "POST /api/v1/teachers",
                               "DELETE /api/v1/teachers/{username}"],
                "account": ["POST /api/v1/password", "GET /api/v1/whoami"]}}


@app.get("/api/v1/quizzes")
async def api_list(request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    rows = visible_quizzes(a["owner"], a["role"])
    return {"ok": True, "quizzes": [_api_quiz_row(q) for q in rows]}


@app.get("/api/v1/quizzes/{quiz_id}")
async def api_get(quiz_id: int, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    conn.close()
    if not q:
        return JSONResponse({"ok": False, "error": "No existe."}, status_code=404)
    if not owns_quiz(a["owner"], a["role"], q["owner"]):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    return {"ok": True, "quiz": {"id": q["id"], "title": q["title"], "theme": q["theme"],
            "kind": q["kind"], "folder": q["folder"] or "General",
            "questions": json.loads(q["questions"])}}


@app.post("/api/v1/quizzes")
async def api_create(request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    data = await _read_json_body(request)
    if data is None:
        return JSONResponse({"ok": False, "error": "Cuerpo inválido o demasiado grande."}, status_code=413)
    title, theme, kind, folder, questions = _parse_quiz(data)
    if not title or not questions:
        return JSONResponse({"ok": False, "error": "Faltan 'title' o 'questions'."}, status_code=400)
    conn = db()
    cur = conn.execute("INSERT INTO quizzes (title, theme, kind, questions, owner, folder) VALUES (?,?,?,?,?,?)",
                       (title, theme, kind, json.dumps(questions, ensure_ascii=False), a["owner"], folder))
    conn.commit()
    qid = cur.lastrowid
    conn.close()
    return {"ok": True, "id": qid}


@app.put("/api/v1/quizzes/{quiz_id}")
async def api_update(quiz_id: int, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    data = await _read_json_body(request)
    if data is None:
        return JSONResponse({"ok": False, "error": "Cuerpo inválido o demasiado grande."}, status_code=413)
    title, theme, kind, folder, questions = _parse_quiz(data)
    if not title or not questions:
        return JSONResponse({"ok": False, "error": "Faltan 'title' o 'questions'."}, status_code=400)
    conn = db()
    q = conn.execute("SELECT owner FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    if not q:
        conn.close()
        return JSONResponse({"ok": False, "error": "No existe."}, status_code=404)
    if not owns_quiz(a["owner"], a["role"], q["owner"]):
        conn.close()
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    cur = conn.execute("UPDATE quizzes SET title=?, theme=?, kind=?, questions=?, folder=? WHERE id=?",
                       (title, theme, kind, json.dumps(questions, ensure_ascii=False), folder, quiz_id))
    conn.commit()
    found = cur.rowcount
    conn.close()
    return JSONResponse({"ok": bool(found)}, status_code=200 if found else 404)


@app.delete("/api/v1/quizzes/{quiz_id}")
async def api_delete(quiz_id: int, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    conn = db()
    q = conn.execute("SELECT owner FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    if not q:
        conn.close()
        return JSONResponse({"ok": False, "error": "No existe."}, status_code=404)
    if not owns_quiz(a["owner"], a["role"], q["owner"]):
        conn.close()
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    cur = conn.execute("DELETE FROM quizzes WHERE id=?", (quiz_id,))
    conn.commit()
    found = cur.rowcount
    conn.close()
    return {"ok": bool(found)}


@app.post("/api/v1/quizzes/{quiz_id}/duplicate")
async def api_duplicate(quiz_id: int, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    conn = db()
    q = conn.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
    if not q:
        conn.close()
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_quiz(a["owner"], a["role"], q["owner"]):
        conn.close()
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    cur = conn.execute("INSERT INTO quizzes (title, theme, kind, questions, owner, folder) VALUES (?,?,?,?,?,?)",
                       (q["title"] + " (copia)", q["theme"], q["kind"], q["questions"], a["owner"], q["folder"]))
    conn.commit()
    nid = cur.lastrowid
    conn.close()
    return {"ok": True, "id": nid}


# ---- API: salas en directo -------------------------------------------------
def _room_state(room: "Room") -> dict:
    q = room.current_question
    return {"ok": True, "code": room.code, "state": room.state,
            "count": len(room.players), "q_index": room.q_index + 1 if room.q_index >= 0 else 0,
            "q_total": len(room.quiz["questions"]) if room.quiz else 0,
            "quiz_title": room.quiz["title"] if room.quiz else None,
            "has_next": bool(room.quiz) and room.q_index + 1 < len(room.quiz["questions"]),
            "teams_on": room.teams_on,
            "players": [{"pid": p.pid, "name": p.name, "score": p.score, "team": p.team,
                         "answered": p.answered} for p in room.players.values()],
            "scoreboard": room.scoreboard(), "team_board": room.team_board(),
            "current_question": ({"text": q["text"], "type": q["type"]} if q else None)}


@app.post("/api/v1/rooms")
async def api_room_create(request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    if a["role"] != "admin" and num_salas_activas(a["owner"]) >= MAX_SALAS_POR_USER:
        return JSONResponse({"ok": False, "error": "Demasiadas salas activas."}, status_code=429)
    code = new_code()
    room = Room(code)
    room.owner = a["owner"]
    ROOMS[code] = room
    # Host header injection: nunca reflejar el header Host tal cual en URLs de
    # respuesta (un atacante podría apuntar join_url/host_url a su dominio).
    host = request.headers.get("host", "")
    if not _host_ok(host):
        host = "quizly.dockerlabs.es"
    base = f"https://{host}"
    return {"ok": True, "code": code, "join_url": f"{base}/join/{code}", "host_url": f"{base}/host/{code}"}


@app.get("/api/v1/rooms/{code}")
async def api_room_state(code: str, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    room = ROOMS.get(code)
    if not room:
        return JSONResponse({"ok": False, "error": "Sala no encontrada."}, status_code=404)
    if not owns_room(a["owner"], a["role"], room):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    return _room_state(room)


@app.post("/api/v1/rooms/{code}/config")
async def api_room_config(code: str, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    room = ROOMS.get(code)
    if not room:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_room(a["owner"], a["role"], room):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    data = await request.json()
    async with room.lock:
        if room.state == "lobby":
            room.teams_on = bool(data.get("teams_on", room.teams_on))
            room.n_teams = max(2, min(4, int(data.get("n_teams", room.n_teams))))
            room.shuffle_q = bool(data.get("shuffle_q", room.shuffle_q))
            room.shuffle_opts = bool(data.get("shuffle_opts", room.shuffle_opts))
            room.powerups = bool(data.get("powerups", room.powerups))
            if room.teams_on:
                for p in room.players.values():
                    if p.team not in [TEAMS[i][0] for i in range(room.n_teams)]:
                        p.team = room.team_assign()
            else:
                for p in room.players.values():
                    p.team = ""
            await room.send_host(room.lobby_payload())
            await room.broadcast_players(room.lobby_payload())
    return _room_state(room)


@app.post("/api/v1/rooms/{code}/load")
async def api_room_load(code: str, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    room = ROOMS.get(code)
    if not room:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_room(a["owner"], a["role"], room):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    quiz_id = int((await request.json()).get("quiz_id"))
    async with room.lock:
        res = load_quiz_into_room(room, quiz_id, a["owner"], a["role"])
    if not res:
        return JSONResponse({"ok": False, "error": "Quiz no encontrado."}, status_code=404)
    await room.send_host({"type": "quiz_loaded", "title": res[0], "n": res[1]})
    return {"ok": True, "title": res[0], "n": res[1]}


async def _room_action(code: str, request: Request, action: str):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    room = ROOMS.get(code)
    if not room:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_room(a["owner"], a["role"], room):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    async with room.lock:
        if action == "start" and room.quiz and room.state in ("lobby", "reveal"):
            room.started_at = time.strftime("%Y-%m-%d %H:%M")
            await room.broadcast_players({"type": "game_start"})
            await start_question(room)
        elif action == "next" and room.state == "reveal":
            await start_question(room)
        elif action == "reveal" and room.state == "question":
            if room.timer_task and not room.timer_task.done():
                room.timer_task.cancel()
            await reveal_question(room)
        elif action == "end":
            await end_game(room)
    return _room_state(room)


@app.post("/api/v1/rooms/{code}/start")
async def api_room_start(code: str, request: Request):
    return await _room_action(code, request, "start")


@app.post("/api/v1/rooms/{code}/next")
async def api_room_next(code: str, request: Request):
    return await _room_action(code, request, "next")


@app.post("/api/v1/rooms/{code}/reveal")
async def api_room_reveal(code: str, request: Request):
    return await _room_action(code, request, "reveal")


@app.post("/api/v1/rooms/{code}/end")
async def api_room_end(code: str, request: Request):
    return await _room_action(code, request, "end")


@app.post("/api/v1/rooms/{code}/kick")
async def api_room_kick(code: str, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    room = ROOMS.get(code)
    if not room:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_room(a["owner"], a["role"], room):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    pid = (await request.json()).get("pid")
    async with room.lock:
        pl = room.players.pop(pid, None)
        if pl and pl.ws:
            try:
                await pl.ws.close()
            except Exception:
                pass
        await room.send_host(room.lobby_payload())
        await room.broadcast_players(room.lobby_payload())
    return _room_state(room)


# ---- API: resultados / analítica ------------------------------------------
@app.get("/api/v1/results")
async def api_results(request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    conn = db()
    if a["role"] == "admin":
        rows = conn.execute(
            "SELECT id, quiz_title, theme, mode, ended_at, data FROM results ORDER BY id DESC LIMIT 200").fetchall()
    else:
        rows = conn.execute(
            "SELECT id, quiz_title, theme, mode, ended_at, data FROM results "
            "WHERE owner=? ORDER BY id DESC LIMIT 200", (a["owner"],)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        out.append({"id": r["id"], "title": r["quiz_title"], "theme": r["theme"], "mode": r["mode"],
                    "ended_at": r["ended_at"], "players": len(d.get("players", [])),
                    "winner": d["players"][0]["name"] if d.get("players") else None})
    return {"ok": True, "results": out}


@app.get("/api/v1/results/{rid}")
async def api_result_detail(rid: int, request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    conn = db()
    r = conn.execute("SELECT * FROM results WHERE id=?", (rid,)).fetchone()
    conn.close()
    if not r:
        return JSONResponse({"ok": False}, status_code=404)
    if not owns_result(a["owner"], a["role"], r["owner"]):
        return JSONResponse({"ok": False, "error": "No autorizado."}, status_code=403)
    return {"ok": True, "result": {"id": r["id"], "title": r["quiz_title"], "theme": r["theme"],
            "mode": r["mode"], "ended_at": r["ended_at"], "data": json.loads(r["data"])}}


# ---- API: profesores (solo token de admin) --------------------------------
@app.get("/api/v1/teachers")
async def api_teachers(request: Request):
    a = token_owner(request)
    if not a or a["role"] != "admin":
        return JSONResponse({"ok": False, "error": "Requiere token de admin."}, status_code=403)
    conn = db()
    rows = [dict(x) for x in conn.execute("SELECT username, role FROM users ORDER BY username").fetchall()]
    conn.close()
    return {"ok": True, "teachers": rows}


@app.post("/api/v1/teachers")
async def api_teacher_add(request: Request):
    a = token_owner(request)
    if not a or a["role"] != "admin":
        return JSONResponse({"ok": False, "error": "Requiere token de admin."}, status_code=403)
    data = await request.json()
    un = (data.get("username") or "").strip()
    pw = data.get("password") or ""
    if not un or len(pw) < 4:
        return JSONResponse({"ok": False, "error": "username y password (mín 4)."}, status_code=400)
    if not _safe_username(un):
        return JSONResponse({"ok": False, "error": "El nombre de usuario solo puede contener letras, números y . _ @ + -"}, status_code=400)
    conn = db()
    try:
        conn.execute("INSERT INTO users (username, password, role) VALUES (?,?,?)", (un, hash_pw(pw), "teacher"))
        conn.commit()
    except IntegrityError:
        conn.close()
        return JSONResponse({"ok": False, "error": "Ya existe."}, status_code=400)
    conn.close()
    return {"ok": True}


@app.delete("/api/v1/teachers/{username}")
async def api_teacher_del(username: str, request: Request):
    a = token_owner(request)
    if not a or a["role"] != "admin":
        return JSONResponse({"ok": False, "error": "Requiere token de admin."}, status_code=403)
    if username == "admin":
        return JSONResponse({"ok": False, "error": "No se puede borrar admin."}, status_code=400)
    conn = db()
    conn.execute("DELETE FROM users WHERE username=? AND role!='admin'", (username,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/v1/password")
async def api_password(request: Request):
    a = token_owner(request)
    if not a:
        return JSONResponse({"ok": False, "error": "Token inválido."}, status_code=401)
    data = await request.json()
    cur, new = data.get("current", ""), data.get("new", "")
    u = get_user(a["owner"])
    if not u or u["password"] != hash_pw(cur):
        return JSONResponse({"ok": False, "error": "Contraseña actual incorrecta."}, status_code=400)
    if len(new) < 4:
        return JSONResponse({"ok": False, "error": "Mínimo 4 caracteres."}, status_code=400)
    conn = db()
    conn.execute("UPDATE users SET password=? WHERE username=?", (hash_pw(new), a["owner"]))
    conn.commit()
    conn.close()
    bump_session_epoch(a["owner"])
    return {"ok": True}


# ---- Gestión de tokens (sesión web) ---------------------------------------
@app.post("/admin/account/token")
async def create_token(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    label = ((await request.json()).get("label") or "Claude Code").strip()[:40]
    # Límite de tokens activos por usuario (evita acumular credenciales eternas).
    conn = db()
    n = conn.execute("SELECT COUNT(*) FROM api_tokens WHERE owner=?", (user,)).fetchone()[0]
    if n >= 10:
        conn.close()
        return JSONResponse({"ok": False, "error": "Tienes demasiados tokens; borra algunos."}, status_code=429)
    tok = "qz_" + secrets.token_urlsafe(24)
    conn.execute("INSERT INTO api_tokens (token, owner, label, created_at) VALUES (?,?,?,?)",
                 (tok, user, label, time.strftime("%Y-%m-%d %H:%M")))
    conn.commit()
    conn.close()
    return {"ok": True, "token": tok}


@app.post("/admin/account/token/delete")
async def del_token(request: Request, quizly_session: Optional[str] = Cookie(default=None)):
    user = read_session(quizly_session)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    tid = (await request.json()).get("id")
    conn = db()
    conn.execute("DELETE FROM api_tokens WHERE id=? AND owner=?", (tid, user))
    conn.commit()
    conn.close()
    return {"ok": True}


# ---------------------------------------------------------------------------
# WebSockets
# ---------------------------------------------------------------------------
def _ws_origin_ok(ws: WebSocket) -> bool:
    """Verificación CSWSH: si el cliente manda Origin (navegador), debe ser el
    mismo host de la app. Herramientas/cliente WS sin navegador no mandan
    Origin y se permiten (no llevan cookies/CSRF que robar)."""
    origin = ws.headers.get("origin")
    if not origin:
        return True
    try:
        o = urlparse(origin)
    except ValueError:
        return False
    if o.scheme not in ("http", "https") or not o.hostname:
        return False
    host = (ws.headers.get("host") or "").lower().split(":", 1)[0]
    return o.hostname.lower() == host or o.hostname.lower() in (
        "localhost", "127.0.0.1")


@app.websocket("/ws/host/{code}")
async def ws_host(ws: WebSocket, code: str):
    await ws.accept()
    if not _ws_origin_ok(ws):
        await ws.send_json({"type": "error", "msg": "Origen no permitido"})
        await ws.close()
        return
    user = read_session(ws.cookies.get("quizly_session"))
    if not user:
        await ws.send_json({"type": "error", "msg": "No autorizado"})
        await ws.close()
        return
    room = ROOMS.get(code)
    if not room:
        await ws.send_json({"type": "error", "msg": "Sala no encontrada"})
        await ws.close()
        return
    u = get_user(user)
    role = u["role"] if u else "teacher"
    if not owns_room(user, role, room):
        await ws.send_json({"type": "error", "msg": "No autorizado"})
        await ws.close()
        return
    room.host_ws = ws
    await ws.send_json({"type": "connected", "code": code})
    await ws.send_json(room.lobby_payload())
    # Resincroniza al profesor si recarga la página o reconecta a media partida:
    # sin esto vuelve a un lobby vacío mientras la partida sigue en marcha.
    try:
        if room.quiz:
            await ws.send_json({"type": "quiz_loaded", "title": room.quiz["title"],
                                "n": len(room.quiz["questions"])})
        last = room.host_last
        if room.state == "question" and last.get("question"):
            hq = dict(last["question"])
            q = room.current_question
            hq["time"] = max(1, question_time_limit(q) - int(time.time() - room.q_started_at)) if q else hq.get("time", 1)
            hq["players_total"] = len(room.players)
            await ws.send_json(hq)
            await ws.send_json({"type": "progress",
                                "answered": sum(1 for p in room.players.values() if p.answered),
                                "total": len(room.players)})
        elif room.state == "reveal" and last.get("question") and last.get("reveal"):
            await ws.send_json(last["question"])
            await ws.send_json(last["reveal"])
        elif room.state == "ended" and last.get("end"):
            await ws.send_json(last["end"])
    except Exception:
        pass
    try:
        while True:
            msg = await ws.receive_json()
            action = msg.get("action")
            if action == "ping":
                await ws.send_json({"type": "pong"})
                continue
            async with room.lock:
                if action == "config":
                    if room.state == "lobby":
                        room.teams_on = bool(msg.get("teams_on", room.teams_on))
                        room.n_teams = max(2, min(4, int(msg.get("n_teams", room.n_teams))))
                        room.shuffle_q = bool(msg.get("shuffle_q", room.shuffle_q))
                        room.shuffle_opts = bool(msg.get("shuffle_opts", room.shuffle_opts))
                        room.powerups = bool(msg.get("powerups", room.powerups))
                        # reasignar equipos si hace falta
                        if room.teams_on:
                            for p in room.players.values():
                                if p.team not in [TEAMS[i][0] for i in range(room.n_teams)]:
                                    p.team = room.team_assign()
                        else:
                            for p in room.players.values():
                                p.team = ""
                        await ws.send_json(room.lobby_payload())
                        await room.broadcast_players(room.lobby_payload())
                elif action == "load_quiz":
                    res = load_quiz_into_room(room, int(msg.get("quiz_id")), user, role)
                    if res:
                        await ws.send_json({"type": "quiz_loaded", "title": res[0], "n": res[1]})
                elif action == "start":
                    if room.quiz and room.state in ("lobby", "reveal"):
                        room.started_at = time.strftime("%Y-%m-%d %H:%M")
                        await room.broadcast_players({"type": "game_start"})
                        await start_question(room)
                elif action == "next":
                    if room.state == "reveal":
                        await start_question(room)
                elif action == "reveal_now":
                    if room.state == "question":
                        if room.timer_task and not room.timer_task.done():
                            room.timer_task.cancel()
                        await reveal_question(room)
                elif action == "end":
                    await end_game(room)
                elif action == "kick":
                    pl = room.players.pop(msg.get("pid"), None)
                    if pl and pl.ws:
                        try:
                            await pl.ws.close()
                        except Exception:
                            pass
                    await ws.send_json(room.lobby_payload())
                    await room.broadcast_players(room.lobby_payload())
    except WebSocketDisconnect:
        # Solo se limpia si sigue siendo ESTE socket: si el host ya reconectó,
        # el cierre tardío del socket viejo no debe borrar el nuevo.
        if room.host_ws is ws:
            room.host_ws = None
    except Exception:
        if room.host_ws is ws:
            room.host_ws = None


@app.websocket("/ws/play/{code}")
async def ws_play(ws: WebSocket, code: str):
    await ws.accept()
    if not _ws_origin_ok(ws):
        await ws.send_json({"type": "error", "msg": "Origen no permitido"})
        await ws.close()
        return
    if not rate_ok("wsp:" + client_ip_from_ws(ws), 150, 60):
        await ws.send_json({"type": "error", "msg": "Demasiadas peticiones."})
        await ws.close()
        return
    room = ROOMS.get(code)
    if not room:
        # Mensaje único: no filtra si la sala existe pero ya empezó frente a inexistente.
        await ws.send_json({"type": "error", "msg": "No se puede unir a esta sala."})
        await ws.close()
        return
    # OJO: room.state != "lobby" NO se rechaza aquí arriba. Si se hiciera, un
    # jugador que reconecta (wifi cortado a media partida, pid+token válidos)
    # jamás llegaría a la comprobación de pid/token de más abajo -- el cierre
    # sería incondicional para CUALQUIER conexión mientras la sala no esté en
    # lobby, dejando muerto el código de reconexión que sigue en esta función.
    # El corte por "la partida ya ha empezado" solo tiene sentido para una
    # incorporación nueva (sin pid/token válido), y ya se aplica más abajo,
    # una vez sabemos si el que conecta es un jugador que ya estaba en la sala.
    try:
        first = await ws.receive_json()
    except Exception:
        await ws.close()
        return
    if first.get("action") != "join":
        await ws.close()
        return

    # Registra la IP del jugador al unirse (la del upgrade de WebSocket,
    # misma política anti-spoofing que rate_ok y auth). Se usa para que
    # cleanup_uploaded_avatars solo borre ficheros subidos por alguien de
    # esta misma sala.
    room.player_ips.add(client_ip_from_ws(ws))

    req_pid = first.get("pid")
    req_token = first.get("token")
    name = clean_name(first.get("name"))
    avatar = clean_avatar(first.get("avatar"))
    want_team = first.get("team", "")

    player = room.players.get(req_pid) if req_pid else None
    if player is not None and player.token != req_token:
        # El pid es público (viaja en lobby_payload a toda la sala), pero el
        # token de reconexión no. Sin el token correcto no se concede la
        # identidad ajena: se trata como una incorporación nueva.
        player = None

    if player is None:
        if room.state != "lobby":
            await ws.send_json({"type": "error", "msg": "La partida ya ha empezado"})
            await ws.close()
            return
        if len(room.players) >= MAX_PLAYERS:
            await ws.send_json({"type": "error", "msg": "La sala está completa."})
            await ws.close()
            return
        existing = {p.name for p in room.players.values()}
        base, i = name, 2
        while name in existing:
            name = f"{base}{i}"
            i += 1
        team = ""
        if room.teams_on:
            valid_teams = [TEAMS[k][0] for k in range(room.n_teams)]
            team = want_team if want_team in valid_teams else room.team_assign()
        pid = secrets.token_hex(8)
        player = Player(pid, name, avatar, team)
        room.players[pid] = player
        # Tracking: si este jugador subió su propio avatar, lo registramos
        # como fichero subido POR ESTA SALA — es lo único que cleanup_…
        # debe poder borrar al terminar.
        if _AVATAR_UPLOAD_RE.match(avatar):
            room.uploaded_files.add(avatar)
    player.ws = ws
    # `pid` solo se asignaba en la rama de jugador nuevo (arriba). Un jugador
    # que RECONECTA (mismo pid+token, tras un corte de wifi) entraba aquí sin
    # que `pid` quedara nunca ligado -> en cuanto reconectado enviaba
    # {"action":"answer"} el acceso a `pid` más abajo lanzaba
    # UnboundLocalError, el except Exception genérico lo silenciaba y la
    # respuesta del alumno se perdía sin aviso. Se liga aquí, para ambas ramas,
    # a partir de player.pid (fuente de verdad única).
    pid = player.pid

    await ws.send_json({"type": "joined", "pid": player.pid, "token": player.token, "name": player.name,
                        "avatar": player.avatar, "team": player.team, "state": room.state})
    async with room.lock:
        await room.send_host(room.lobby_payload())
        await room.broadcast_players(room.lobby_payload())
        # Resync para quien reconecta a media pregunta (wifi cortado y
        # recuperado durante una partida real): sin esto, el jugador se queda
        # mirando la última pantalla que tenía hasta el próximo reveal, sin
        # poder responder la pregunta ya en curso aunque su conexión vuelva a
        # tiempo. "time" se ajusta al tiempo restante, no al total, para que
        # la barra de tiempo del cliente no reinicie desde el máximo.
        if room.state == "question" and room.current_question is not None:
            q = room.current_question
            pq = player_question_payload(room, q)
            elapsed = time.time() - room.q_started_at
            pq["time"] = max(1, question_time_limit(q) - int(elapsed))
            await _safe_send(player, pq)

    try:
        while True:
            msg = await ws.receive_json()
            action = msg.get("action")
            if action == "answer":
                if not rate_ok("ans:" + pid, 30, 30):
                    continue
                async with room.lock:
                    await submit_answer(room, player, msg.get("value"))
            elif action == "boost":
                if room.powerups and not player.boost_used and room.state == "question" and not player.answered:
                    player.boost = True
                    player.boost_used = True
                    await _safe_send(player, {"type": "boost_armed"})
            elif action == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        # Igual que en el host: un cierre tardío del socket viejo no debe
        # desconectar la conexión nueva del jugador que ya reconectó.
        if player.ws is ws:
            player.ws = None
        if room.state == "lobby" and player.ws is None:
            async with room.lock:
                room.players.pop(pid, None)
                await room.send_host(room.lobby_payload())
                await room.broadcast_players(room.lobby_payload())
    except Exception:
        if player.ws is ws:
            player.ws = None
