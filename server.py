#!/usr/bin/env python3
"""
Hotel Príncipe — servidor web + sistema de reservas.
Stdlib puro (cero dependencias). Pensado para desarrollo local y
posterior despliegue en Docker (Hetzner) detrás de Nginx Proxy Manager.

Rutas:
  GET  /                        Landing page
  GET  /reservar                Formulario de reserva
  GET  /preguntas               Preguntas frecuentes
  GET  /admin-reservas          Panel de gestión (requiere ADMIN_KEY)
  GET  /api/csrf                Token CSRF de un solo uso (TTL 10 min)
  POST /api/reservas            Crear solicitud de reserva
  GET  /api/admin/reservas      Listar reservas (?key=...&estado=...)
  POST /api/admin/reservas/estado  Cambiar estado {key, codigo, estado}
  GET  /health                  Estado del servicio
"""

import hmac
import json
import mimetypes
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/webp", ".webp")
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

# Honduras (America/Tegucigalpa) es UTC-6 todo el año, sin horario de verano.
# El contenedor corre en UTC; "hoy" debe calcularse en hora local de Honduras.
HN_TZ = timezone(timedelta(hours=-6))

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Configuración: variables de entorno > archivo .env > defaults
# ---------------------------------------------------------------------------

def _load_env_file():
    env_path = BASE_DIR / ".env"
    values = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values

_ENV_FILE = _load_env_file()

def cfg(key, default=""):
    import os
    return os.environ.get(key) or _ENV_FILE.get(key) or default

HOST = cfg("HOST", "127.0.0.1")
PORT = int(cfg("PORT", "8090"))
ADMIN_KEY = cfg("ADMIN_KEY", "")
TG_TOKEN = cfg("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = cfg("TELEGRAM_CHAT_ID", "")
SMTP_HOST = cfg("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(cfg("SMTP_PORT", "587"))
SMTP_USER = cfg("SMTP_USERNAME", "")
SMTP_PASS = cfg("SMTP_APP_PASSWORD", "")
MAIL_TO = cfg("MAIL_TO", "admin@hotelprincipelcb.com")
MAIL_FROM_NAME = cfg("MAIL_FROM_NAME", "Hotel Príncipe")
DATA_DIR = BASE_DIR / cfg("DATA_DIR", "data")
DB_PATH = DATA_DIR / "reservas.sqlite3"

# --- 2FA de administración: código de un solo uso enviado por correo ---
ADMIN_OTP_TTL = 600            # el código vence a los 10 minutos
ADMIN_OTP_MAX_TRIES = 5        # intentos fallidos antes de invalidarlo
ADMIN_SESSION_TTL = 8 * 3600   # la sesión verificada dura 8 horas
OTP_SEND_COOLDOWN = 60         # segundos mínimos entre envíos
OTP_SEND_MAX = 3               # máx. de envíos por IP en la ventana
OTP_SEND_WINDOW = 900          # ventana de rate limit (15 minutos)
_otp_lock = threading.Lock()
_otp_state = {"hash": "", "expires": 0.0, "tries": 0}
_otp_sends = {}                # ip -> [timestamps de envíos]

MIN_FORM_SECONDS = 3          # time trap: menos que esto = bot
MAX_FORM_SECONDS = 2 * 3600   # formulario abierto más de 2 h = token viejo
CSRF_TTL = 600                # 10 minutos
MAX_BODY = 64 * 1024          # 64 KB
MAX_BODY_TRABAJO = 6 * 1024 * 1024   # multipart con CV (empleo)
MAX_CV_SIZE = 5 * 1024 * 1024
SUBMISSIONS_DIR = DATA_DIR / "submissions"
SOLICITUD_LIMITS = {
    "nombre": 120, "telefono": 9,
    "email": 100, "residencia": 150, "pregunta_situacional": 1500,
}
SOLICITUD_ENUMS = {
    "sexo": {"masculino", "femenino"},
    "disponibilidad_rotativa": {"si", "no"},
}
PUESTOS = ("recepcion", "limpieza")
NIVEL_ACADEMICO = {
    "recepcion": {"bachillerato", "pasante", "licenciatura"},
    "limpieza": {"primaria", "secundaria", "bachillerato", "pasante", "licenciatura"},
}
SOLICITUD_PUESTO_LIMITS = {
    "recepcion": {"area_estudio": 100, "detalle_exp_atencion": 500, "detalle_idiomas": 150},
    "limpieza": {"detalle_exp_limpieza": 500, "revision_habitacion": 1000},
}
SOLICITUD_PUESTO_ENUMS = {
    "recepcion": {
        "manejo_ofimatica": {"basico", "intermedio", "avanzado"},
        "exp_atencion": {"si", "no"}, "exp_cuadre_caja": {"si", "no"},
        "idiomas": {"si", "no"},
    },
    "limpieza": {
        "exp_limpieza": {"si", "no"},
        "productos_limpieza": {"si", "basico", "no"},
        "esfuerzo_fisico": {"si", "no"},
    },
}
# (campo disparador, campo condicional, mensaje si falta) — opcionales salvo que el disparador sea «si»
SOLICITUD_CONDICIONALES = {
    "recepcion": (
        ("exp_atencion", "detalle_exp_atencion", "Detalle su experiencia en atención al cliente."),
        ("idiomas", "detalle_idiomas", "Indique qué idiomas domina."),
    ),
    "limpieza": (
        ("exp_limpieza", "detalle_exp_limpieza", "Detalle su experiencia en limpieza."),
    ),
}
MAX_NOCHES = 30
RATE_LIMIT = 5                # reservas por IP por hora
RATE_WINDOW = 3600

ESTADOS = ("pendiente", "confirmada", "cancelada")

# ---------------------------------------------------------------------------
# Base de datos (thread-local para ThreadingHTTPServer)
# ---------------------------------------------------------------------------

_db_local = threading.local()

def get_db():
    conn = getattr(_db_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _db_local.conn = conn
    return conn

def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = get_db()
    db.execute("""
        CREATE TABLE IF NOT EXISTS reservas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT UNIQUE NOT NULL,
            nombre TEXT NOT NULL,
            telefono TEXT NOT NULL,
            email TEXT,
            fecha_llegada TEXT NOT NULL,
            fecha_salida TEXT NOT NULL,
            noches INTEGER NOT NULL,
            habitaciones INTEGER NOT NULL,
            huespedes INTEGER NOT NULL,
            mensaje TEXT,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            ip TEXT,
            created_at TEXT DEFAULT (datetime('now','localtime')),
            updated_at TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_reservas_estado ON reservas(estado)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS solicitudes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL,
            sexo TEXT NOT NULL,
            edad INTEGER NOT NULL,
            nivel_academico TEXT NOT NULL,
            area_estudio TEXT NOT NULL,
            manejo_ofimatica TEXT NOT NULL,
            exp_atencion TEXT NOT NULL,
            detalle_exp_atencion TEXT,
            exp_cuadre_caja TEXT NOT NULL,
            disponibilidad_rotativa TEXT NOT NULL,
            idiomas TEXT NOT NULL,
            detalle_idiomas TEXT,
            pregunta_situacional TEXT NOT NULL,
            telefono TEXT NOT NULL,
            email TEXT NOT NULL,
            residencia TEXT NOT NULL,
            cv_path TEXT,
            ip TEXT,
            puesto TEXT NOT NULL DEFAULT 'recepcion',
            exp_limpieza TEXT,
            detalle_exp_limpieza TEXT,
            productos_limpieza TEXT,
            esfuerzo_fisico TEXT,
            revision_habitacion TEXT,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        )
    """)
    # Migración de BD existentes: columnas nuevas sin tocar datos previos
    cols = {r[1] for r in db.execute("PRAGMA table_info(solicitudes)")}
    for col, ddl in (
        ("puesto", "TEXT NOT NULL DEFAULT 'recepcion'"),
        ("exp_limpieza", "TEXT"),
        ("detalle_exp_limpieza", "TEXT"),
        ("productos_limpieza", "TEXT"),
        ("esfuerzo_fisico", "TEXT"),
        ("revision_habitacion", "TEXT"),
    ):
        if col not in cols:
            db.execute(f"ALTER TABLE solicitudes ADD COLUMN {col} {ddl}")
    SUBMISSIONS_DIR.mkdir(parents=True, exist_ok=True)
    SUBMISSIONS_DIR.chmod(0o700)
    db.commit()

# ---------------------------------------------------------------------------
# Anti-spam: CSRF de un solo uso + rate limit por IP
# ---------------------------------------------------------------------------

_csrf_lock = threading.Lock()
_csrf_tokens = {}   # token -> expiry epoch

def issue_csrf():
    now = time.time()
    with _csrf_lock:
        for t in [t for t, exp in _csrf_tokens.items() if exp < now]:
            _csrf_tokens.pop(t, None)
        token = secrets.token_hex(32)
        _csrf_tokens[token] = now + CSRF_TTL
    return token

def consume_csrf(token):
    if not token:
        return False
    with _csrf_lock:
        expiry = _csrf_tokens.pop(token, None)
    return bool(expiry and time.time() <= expiry)

_rate_lock = threading.Lock()
_rate_hits = {}     # ip -> [timestamps]

def rate_limited(ip):
    now = time.time()
    with _rate_lock:
        if len(_rate_hits) > 4096:
            for dead in [k for k, v in _rate_hits.items() if not v or now - v[-1] >= RATE_WINDOW]:
                _rate_hits.pop(dead, None)
        hits = [t for t in _rate_hits.get(ip, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_LIMIT:
            _rate_hits[ip] = hits
            return True
        hits.append(now)
        _rate_hits[ip] = hits
    return False

# ---------------------------------------------------------------------------
# Validación de la reserva
# ---------------------------------------------------------------------------

NOMBRE_RE = re.compile(r"^[A-Za-zÁÉÍÓÚÜÑáéíóúüñ'\-\. ]{3,100}$")
TEL_RE = re.compile(r"^\d{4}-\d{4}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

def _clean_text(value, limit):
    if value is None:
        return ""
    value = str(value)
    value = "".join(ch for ch in value if ch >= " " or ch in "\n")
    value = re.sub(r"[ \t]+", " ", value).strip()
    return value[:limit]

def validar_reserva(f):
    """Devuelve (datos_limpios, error). error es None si todo es válido."""
    nombre = _clean_text(f.get("nombre"), 100)
    nombre = re.sub(r"\s{2,}", " ", nombre)
    if not NOMBRE_RE.match(nombre):
        return None, "Ingrese su nombre completo (solo letras, entre 3 y 100 caracteres)."

    telefono = _clean_text(f.get("telefono"), 20)
    if not TEL_RE.match(telefono):
        return None, "Ingrese un teléfono válido de Honduras con formato 0000-0000."

    email = _clean_text(f.get("email"), 100)
    if email and not EMAIL_RE.match(email):
        return None, "El correo electrónico no tiene un formato válido."

    llegada_s = _clean_text(f.get("fecha_llegada"), 10)
    salida_s = _clean_text(f.get("fecha_salida"), 10)
    if not DATE_RE.match(llegada_s) or not DATE_RE.match(salida_s):
        return None, "Seleccione fechas de llegada y salida válidas."
    try:
        llegada = date.fromisoformat(llegada_s)
        salida = date.fromisoformat(salida_s)
    except ValueError:
        return None, "Seleccione fechas de llegada y salida válidas."
    hoy = datetime.now(HN_TZ).date()
    if llegada < hoy:
        return None, "La fecha de llegada no puede ser anterior a hoy."
    if salida <= llegada:
        return None, "La fecha de salida debe ser posterior a la fecha de llegada."
    noches = (salida - llegada).days
    if noches > MAX_NOCHES:
        return None, f"La estadía máxima es de {MAX_NOCHES} noches. Para estadías más largas, contáctenos directamente."

    try:
        habitaciones = int(f.get("habitaciones"))
        huespedes = int(f.get("huespedes"))
    except (TypeError, ValueError):
        return None, "Indique el número de habitaciones y de huéspedes."
    if not 1 <= habitaciones <= 4:
        return None, "El número de habitaciones debe estar entre 1 y 4."
    if not 1 <= huespedes <= 12:
        return None, "El número de huéspedes debe estar entre 1 y 12."

    mensaje = _clean_text(f.get("mensaje"), 500)

    return {
        "nombre": nombre,
        "telefono": "+504 " + telefono,
        "email": email,
        "fecha_llegada": llegada_s,
        "fecha_salida": salida_s,
        "noches": noches,
        "habitaciones": habitaciones,
        "huespedes": huespedes,
        "mensaje": mensaje,
    }, None

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sin 0/O/1/I

def generar_codigo(db):
    for _ in range(10):
        codigo = "HP-" + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        if not db.execute("SELECT 1 FROM reservas WHERE codigo=?", (codigo,)).fetchone():
            return codigo
    raise RuntimeError("No se pudo generar un código único")

# ---------------------------------------------------------------------------
# Notificación Telegram (opcional; hilo en background, nunca bloquea la respuesta)
# ---------------------------------------------------------------------------

def notificar_telegram(datos, codigo):
    if not TG_TOKEN or not TG_CHAT:
        print(f"[TG] no configurado — reserva {codigo} guardada solo en SQLite", flush=True)
        return
    lineas = [
        "NUEVA RESERVA — Hotel Príncipe",
        f"Código: {codigo}",
        f"Nombre: {datos['nombre']}",
        f"Teléfono: {datos['telefono']}",
    ]
    if datos["email"]:
        lineas.append(f"Correo: {datos['email']}")
    lineas += [
        f"Llegada: {datos['fecha_llegada']}  |  Salida: {datos['fecha_salida']}  ({datos['noches']} noches)",
        f"Habitaciones: {datos['habitaciones']}  |  Huéspedes: {datos['huespedes']}",
    ]
    if datos["mensaje"]:
        lineas.append(f"Mensaje: {datos['mensaje']}")
    texto = "\n".join(lineas)
    try:
        payload = json.dumps({"chat_id": TG_CHAT, "text": texto}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        print(f"[TG] notificación enviada para {codigo}", flush=True)
    except Exception as exc:
        print(f"[TG] error enviando {codigo}: {exc}", flush=True)


def _smtp_send(asunto, lineas):
    """Envía un correo plano vía SMTP (Gmail STARTTLS). Devuelve True si salió."""
    if not SMTP_USER or not SMTP_PASS:
        print(f"[MAIL] no configurado — '{asunto}' queda solo en SQLite", flush=True)
        return False
    import smtplib, ssl
    from email.mime.text import MIMEText
    from email.utils import formataddr
    msg = MIMEText("\n".join(lineas), "plain", "utf-8")
    msg["From"] = formataddr((MAIL_FROM_NAME, SMTP_USER))
    msg["To"] = MAIL_TO
    msg["Subject"] = asunto
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as srv:
            srv.ehlo()
            srv.starttls(context=ssl.create_default_context())
            srv.ehlo()
            srv.login(SMTP_USER, SMTP_PASS)
            srv.sendmail(SMTP_USER, [MAIL_TO], msg.as_string())
        print(f"[MAIL] enviado: {asunto}", flush=True)
        return True
    except Exception as exc:
        print(f"[MAIL] error '{asunto}': {exc}", flush=True)
        return False


def notificar_email(asunto, lineas):
    """Envía un correo plano al admin. No bloquea el flujo principal."""
    _smtp_send(asunto, lineas)


def _admin_secret():
    """Secreto derivado de ADMIN_KEY para firmar sesiones y hashear el OTP."""
    return hmac.new(b"hp-admin-2fa-v1", ADMIN_KEY.encode("utf-8"), "sha256").digest()


def _make_session():
    exp = int(time.time()) + ADMIN_SESSION_TTL
    sig = hmac.new(_admin_secret(), str(exp).encode(), "sha256").hexdigest()
    return f"{exp}.{sig}", ADMIN_SESSION_TTL


def _valid_session(token):
    try:
        exp_s, sig = str(token).split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < time.time():
        return False
    good = hmac.new(_admin_secret(), exp_s.encode(), "sha256").hexdigest()
    return hmac.compare_digest(sig, good)


def notificar_reserva(datos, codigo):
    lineas = [
        "NUEVA RESERVA — Hotel Príncipe",
        f"Código: {codigo}",
        f"Nombre: {datos['nombre']}",
        f"Teléfono: {datos['telefono']}",
    ]
    if datos["email"]:
        lineas.append(f"Correo: {datos['email']}")
    lineas += [
        f"Llegada: {datos['fecha_llegada']}  |  Salida: {datos['fecha_salida']}  ({datos['noches']} noches)",
        f"Habitaciones: {datos['habitaciones']}  |  Huéspedes: {datos['huespedes']}",
    ]
    if datos["mensaje"]:
        lineas.append(f"Mensaje: {datos['mensaje']}")
    notificar_email(f"Nueva reserva {codigo} — Hotel Príncipe", lineas)


def notificar_solicitud(datos, sid):
    etiqueta = "Personal de limpieza" if datos.get("puesto") == "limpieza" else "Recepcionista"
    lineas = [
        "NUEVA SOLICITUD DE EMPLEO — Hotel Príncipe",
        f"ID: {sid}",
        f"Puesto: {etiqueta}",
        f"Nombre: {datos['nombre']}",
        f"Sexo: {datos['sexo']}  |  Edad: {datos['edad']}",
        f"Nivel: {datos['nivel_academico']}",
        f"Teléfono: {datos['telefono']}",
        f"Correo: {datos['email']}",
        f"Residencia: {datos['residencia']}",
    ]
    if datos.get("puesto") == "limpieza":
        lineas += [
            f"Exp. limpieza: {datos.get('exp_limpieza', '')}"
            + (f" — {datos['detalle_exp_limpieza']}" if datos.get("detalle_exp_limpieza") else ""),
            f"Productos: {datos.get('productos_limpieza', '')}  |  Rotativa: {datos['disponibilidad_rotativa']}  |  Esfuerzo físico: {datos.get('esfuerzo_fisico', '')}",
            f"Pregunta situacional: {datos['pregunta_situacional']}",
            f"Revisión de habitación: {datos.get('revision_habitacion', '')}",
        ]
    else:
        lineas += [
            f"Área: {datos.get('area_estudio', '')}  |  Ofimática: {datos.get('manejo_ofimatica', '')}",
            f"Exp. atención: {datos.get('exp_atencion', '')}  |  Cuadre caja: {datos.get('exp_cuadre_caja', '')}  |  Rotativa: {datos['disponibilidad_rotativa']}  |  Idiomas: {datos.get('idiomas', '')}",
            f"Pregunta situacional: {datos['pregunta_situacional']}",
        ]
    lineas.append("El CV queda privado en el servidor; descárguelo desde el panel de administración con su llave.")
    notificar_email(f"Nueva solicitud de empleo #{sid} ({etiqueta}) — Hotel Príncipe", lineas)


# ---------------------------------------------------------------------------
# Handler HTTP
# ---------------------------------------------------------------------------

PAGES = {
    "/": "index.html",
    "/reservar": "reservar.html",
    "/preguntas": "preguntas.html",
    "/trabajo": "trabajo.html",
    "/admin-reservas": "admin.html",
}
STATIC_PREFIXES = ("css/", "js/", "assets/")
SEO_FILES = {
    "/robots.txt": ("robots.txt", "text/plain; charset=utf-8"),
    "/sitemap.xml": ("sitemap.xml", "application/xml; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
}
BLOCKED_PARTS = {"data", "submissions", "__pycache__", ".git"}

def parse_multipart(body, content_type):
    """Multipart acotado: boundary 16-200 chars, <=40 partes/campos, 1 archivo.
    El filename del usuario se ignora: el servidor genera el nombre del CV."""
    boundary = None
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part[9:].strip().strip('"')
            break
    if not boundary or not 16 <= len(boundary) <= 200:
        raise ValueError("boundary inválido")
    parts = body.split(b"--" + boundary.encode("utf-8"))
    if len(parts) > 42:
        raise ValueError("demasiadas partes")
    fields, files = {}, []
    for raw in parts[1:]:
        if raw.startswith(b"--"):
            break
        if b"\r\n\r\n" in raw:
            head, payload = raw.split(b"\r\n\r\n", 1)
        elif b"\n\n" in raw:
            head, payload = raw.split(b"\n\n", 1)
        else:
            continue
        # terminador MIME exacto (rstrip corrompería los bytes finales del PDF)
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        elif payload.endswith(b"\n"):
            payload = payload[:-1]
        head_text = head.decode("utf-8", errors="replace")
        disp = re.search(r"Content-Disposition:\s*form-data;\s*(.*)",
                         head_text, re.IGNORECASE)
        if not disp:
            continue
        params = {}
        for pair in disp.group(1).split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                params[k.strip().lower()] = v.strip().strip('"')
        name = params.get("name", "")
        if not name or len(name) > 64:
            continue
        if "filename" in params:
            if len(files) >= 1:
                raise ValueError("solo se admite un archivo")
            files.append({"name": name, "data": payload})
        else:
            if len(fields) >= 40:
                raise ValueError("demasiados campos")
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, files


def validar_solicitud(f):
    puesto = _clean_text(f.get("puesto"), 20).lower() or "recepcion"
    if puesto not in PUESTOS:
        return None, "Puesto inválido."
    datos = {"puesto": puesto}
    limites = dict(SOLICITUD_LIMITS)
    limites.update(SOLICITUD_PUESTO_LIMITS[puesto])
    enums = dict(SOLICITUD_ENUMS)
    enums.update(SOLICITUD_PUESTO_ENUMS[puesto])
    enums["nivel_academico"] = NIVEL_ACADEMICO[puesto]
    opcionales = {campo for _, campo, _ in SOLICITUD_CONDICIONALES[puesto]}
    for campo, limite in limites.items():
        valor = _clean_text(f.get(campo), limite)
        if campo in opcionales:
            datos[campo] = valor
            continue
        if not valor:
            return None, f"El campo «{campo}» es obligatorio."
        datos[campo] = valor
    for campo, opciones in enums.items():
        valor = _clean_text(f.get(campo), 30).lower()
        if valor not in opciones:
            return None, f"Valor inválido en «{campo}»."
        datos[campo] = valor
    for trigger, campo, mensaje in SOLICITUD_CONDICIONALES[puesto]:
        if datos[trigger] == "si" and not datos[campo]:
            return None, mensaje
    try:
        edad = int(str(f.get("edad", "")).strip())
    except (TypeError, ValueError):
        return None, "La edad debe ser un número."
    if not 18 <= edad <= 99:
        return None, "La edad debe estar entre 18 y 99 años."
    datos["edad"] = edad
    tel = re.sub(r"\D", "", str(f.get("telefono", "")))
    if len(tel) != 8:
        return None, "El teléfono debe tener 8 dígitos (XXXX-XXXX)."
    datos["telefono"] = "+504 " + tel[:4] + "-" + tel[4:]
    if not EMAIL_RE.match(datos["email"]):
        return None, "El correo electrónico no es válido."
    return datos, None


class Handler(BaseHTTPRequestHandler):
    server_version = "HotelPrincipe/1.0"
    protocol_version = "HTTP/1.1"

    def version_string(self):
        return "HotelPrincipe"

    # -- headers de seguridad en TODAS las respuestas -----------------------
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' https://static.cloudflareinsights.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "frame-src https://www.google.com; "
            "connect-src 'self' https://cloudflareinsights.com; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        )
        super().end_headers()

    def log_message(self, fmt, *args):
        line = re.sub(r"([?&])key=[^&\s\"']*", r"\1key=[REDACTED]", fmt % args)
        print(f"[{self.log_date_time_string()}] {self.client_address[0]} {line}", flush=True)

    # -- helpers de respuesta -----------------------------------------------
    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if not (extra and "Cache-Control" in extra):
            self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json_ok(self, data, status=200):
        self._send(status, json.dumps(data, ensure_ascii=False))

    def json_error(self, status, message):
        self.json_ok({"ok": False, "error": message}, status=status)

    def silent_reject(self):
        """Anti-spam: 200 genérico para que el bot no aprenda qué lo detuvo."""
        self.json_ok({"ok": True, "message": "Solicitud recibida. El hotel le contactará para confirmar."})

    # -- GET -----------------------------------------------------------------
    def do_HEAD(self):
        path = urlparse(self.path).path
        if path in PAGES or path == "/health":
            self._send(200, b"", "text/html; charset=utf-8")
        else:
            self._send(404, b"", "text/plain; charset=utf-8")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/health":
            try:
                n = get_db().execute("SELECT COUNT(*) FROM reservas").fetchone()[0]
            except Exception:
                n = -1
            return self.json_ok({"ok": True, "servicio": "hotel-principe", "reservas": n})

        if path == "/api/csrf":
            return self.json_ok({"ok": True, "token": issue_csrf()})

        if path == "/api/admin/solicitudes":
            return self.admin_solicitudes(query)
        if path == "/api/admin/solicitudes/cv":
            return self.admin_cv(query)
        if path == "/api/admin/reservas":
            return self.admin_list(query)

        if path in SEO_FILES:
            fname, ctype = SEO_FILES[path]
            return self.serve_file(BASE_DIR / fname, ctype)

        if path in PAGES:
            return self.serve_file(BASE_DIR / PAGES[path], "text/html; charset=utf-8")

        rel = path.lstrip("/")
        if rel.startswith(STATIC_PREFIXES):
            target = (BASE_DIR / rel).resolve()
            if (
                target.is_relative_to(BASE_DIR)
                and target.parts[len(BASE_DIR.parts)] not in BLOCKED_PARTS
                and not any(p.startswith(".") for p in target.relative_to(BASE_DIR).parts)
                and target.is_file()
            ):
                ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                return self.serve_file(target, ctype)

        self._send(404, "Página no encontrada.", "text/plain; charset=utf-8")

    def serve_file(self, target, ctype):
        try:
            body = target.read_bytes()
        except OSError:
            return self._send(404, "Página no encontrada.", "text/plain; charset=utf-8")
        extra = {}
        if ctype.startswith("text/html"):
            extra["Cache-Control"] = "no-cache"
        else:
            extra["Cache-Control"] = "public, max-age=2592000, immutable"
        self._send(200, body, ctype, extra)

    # -- POST ----------------------------------------------------------------
    def do_POST(self):
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0

        if path == "/api/trabajo":
            ctype = self.headers.get("Content-Type", "")
            if not ctype.lower().startswith("multipart/form-data"):
                return self.json_error(400, "Solicitud inválida.")
            if length <= 0 or length > MAX_BODY_TRABAJO:
                return self.json_error(400, "Solicitud inválida o archivo demasiado grande.")
            raw = self.rfile.read(length)
            try:
                fields, files = parse_multipart(raw, ctype)
            except ValueError:
                return self.json_error(400, "Solicitud inválida.")
            return self.crear_solicitud(fields, files)

        if length <= 0 or length > MAX_BODY:
            return self.json_error(400, "Solicitud inválida.")
        raw = self.rfile.read(length)
        try:
            fields = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self.json_error(400, "Solicitud inválida.")
        if not isinstance(fields, dict):
            return self.json_error(400, "Solicitud inválida.")
        if path == "/api/reservas":
            return self.crear_reserva(fields)
        if path == "/api/admin/reservas/estado":
            return self.admin_estado(fields)
        if path == "/api/admin/send-code":
            return self.admin_send_code(fields)
        if path == "/api/admin/verify-code":
            return self.admin_verify_code(fields)
        self.json_error(404, "Ruta no encontrada.")

    # -- lógica de reservas ---------------------------------------------------
    def crear_reserva(self, f):
        ip = self.client_address[0]

        # Capa 1: honeypot
        if _clean_text(f.get("website"), 200):
            return self.silent_reject()

        # Capa 2: time trap
        load_ts = f.get("_load_time")
        try:
            elapsed = time.time() - float(load_ts)
        except (TypeError, ValueError):
            return self.silent_reject()
        if elapsed < MIN_FORM_SECONDS or elapsed > MAX_FORM_SECONDS:
            return self.silent_reject()

        # Capa 3: CSRF de un solo uso
        if not consume_csrf(f.get("csrf_token")):
            return self.silent_reject()

        # Rate limit explícito (este sí devuelve 429)
        if rate_limited(ip):
            return self.json_error(429, "Ha enviado varias solicitudes en poco tiempo. Espere unos minutos o contáctenos por teléfono.")

        datos, error = validar_reserva(f)
        if error:
            return self.json_error(422, error)

        db = get_db()
        codigo = generar_codigo(db)
        db.execute(
            """INSERT INTO reservas
               (codigo, nombre, telefono, email, fecha_llegada, fecha_salida,
                noches, habitaciones, huespedes, mensaje, ip)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (codigo, datos["nombre"], datos["telefono"], datos["email"],
             datos["fecha_llegada"], datos["fecha_salida"], datos["noches"],
             datos["habitaciones"], datos["huespedes"], datos["mensaje"], ip),
        )
        db.commit()
        print(f"[RESERVA] {codigo} {datos['fecha_llegada']}→{datos['fecha_salida']}", flush=True)

        threading.Thread(target=notificar_reserva, args=(datos, codigo), daemon=True).start()

        self.json_ok({
            "ok": True,
            "codigo": codigo,
            "nombre": datos["nombre"],
            "fecha_llegada": datos["fecha_llegada"],
            "fecha_salida": datos["fecha_salida"],
            "noches": datos["noches"],
            "habitaciones": datos["habitaciones"],
            "huespedes": datos["huespedes"],
            "message": "Solicitud de reserva recibida. El hotel le contactará para confirmar disponibilidad.",
        })

    # -- lógica de empleo -----------------------------------------------------
    def crear_solicitud(self, fields, files):
        ip = self.client_address[0]
        if _clean_text(fields.get("website"), 200):
            return self.silent_reject()
        try:
            elapsed = time.time() - float(fields.get("_load_time"))
        except (TypeError, ValueError):
            return self.silent_reject()
        if elapsed < MIN_FORM_SECONDS or elapsed > MAX_FORM_SECONDS:
            return self.silent_reject()
        if not consume_csrf(fields.get("csrf_token")):
            return self.silent_reject()
        if rate_limited(ip):
            return self.json_error(429, "Ha enviado varias solicitudes en poco tiempo. Espere unos minutos o contáctenos por teléfono.")
        datos, error = validar_solicitud(fields)
        if error:
            return self.json_error(422, error)
        cvs = [x for x in files if x["name"] == "cv"]
        if len(cvs) != 1:
            return self.json_error(422, "Adjunte su currículum en PDF.")
        cv = cvs[0]["data"]
        if not 0 < len(cv) <= MAX_CV_SIZE:
            return self.json_error(422, "El PDF debe pesar como máximo 5 MB.")
        if not cv.startswith(b"%PDF-"):
            return self.json_error(422, "El archivo debe ser un PDF real (no solo extensión .pdf).")
        db = get_db()
        cur = db.execute(
            """INSERT INTO solicitudes
               (nombre, sexo, edad, nivel_academico, area_estudio, manejo_ofimatica,
                exp_atencion, detalle_exp_atencion, exp_cuadre_caja,
                disponibilidad_rotativa, idiomas, detalle_idiomas,
                pregunta_situacional, telefono, email, residencia, cv_path, ip,
                puesto, exp_limpieza, detalle_exp_limpieza, productos_limpieza,
                esfuerzo_fisico, revision_habitacion)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (datos["nombre"], datos["sexo"], datos["edad"], datos["nivel_academico"],
             datos.get("area_estudio", ""), datos.get("manejo_ofimatica", ""),
             datos.get("exp_atencion", ""), datos.get("detalle_exp_atencion", ""),
             datos.get("exp_cuadre_caja", ""),
             datos["disponibilidad_rotativa"], datos.get("idiomas", ""),
             datos.get("detalle_idiomas", ""),
             datos["pregunta_situacional"], datos["telefono"], datos["email"],
             datos["residencia"], "", ip,
             datos["puesto"], datos.get("exp_limpieza", ""),
             datos.get("detalle_exp_limpieza", ""), datos.get("productos_limpieza", ""),
             datos.get("esfuerzo_fisico", ""), datos.get("revision_habitacion", "")),
        )
        sid = cur.lastrowid
        cv_file = SUBMISSIONS_DIR / f"CV_{sid}.pdf"
        try:
            cv_file.write_bytes(cv)
            cv_file.chmod(0o600)
        except OSError:
            db.execute("DELETE FROM solicitudes WHERE id=?", (sid,))
            db.commit()
            return self.json_error(500, "No se pudo guardar el archivo. Intente de nuevo.")
        db.execute("UPDATE solicitudes SET cv_path=? WHERE id=?", (f"CV_{sid}.pdf", sid))
        db.commit()
        print(f"[SOLICITUD] {sid} {datos['puesto']} {datos['nivel_academico']}", flush=True)
        threading.Thread(target=notificar_solicitud, args=(datos, sid), daemon=True).start()
        self.json_ok({"ok": True, "id": sid,
                      "message": "Solicitud recibida. El hotel le contactará si su perfil es seleccionado."})

    # -- administración -------------------------------------------------------
    def _check_admin_key(self, key):
        if not ADMIN_KEY:
            self.json_error(503, "La administración no está configurada en este servidor.")
            return False
        key = str(key or "")
        if key and hmac.compare_digest(key, ADMIN_KEY):
            return True
        if _valid_session(key):
            return True
        self.json_error(401, "Acceso no autorizado. Inicie sesión de nuevo.")
        return False

    def admin_solicitudes(self, query):
        key = self.headers.get("X-Admin-Key") or (query.get("key") or [""])[0]
        if not self._check_admin_key(key):
            return
        rows = get_db().execute(
            "SELECT id, nombre, sexo, edad, nivel_academico, area_estudio,"
            " manejo_ofimatica, exp_atencion, detalle_exp_atencion, exp_cuadre_caja,"
            " disponibilidad_rotativa, idiomas, detalle_idiomas, pregunta_situacional,"
            " telefono, email, residencia, cv_path, created_at,"
            " puesto, exp_limpieza, detalle_exp_limpieza, productos_limpieza,"
            " esfuerzo_fisico, revision_habitacion"
            " FROM solicitudes ORDER BY id DESC LIMIT 200"
        ).fetchall()
        self.json_ok({"ok": True, "total": len(rows),
                      "solicitudes": [dict(r) for r in rows]})

    def admin_cv(self, query):
        key = self.headers.get("X-Admin-Key") or (query.get("key") or [""])[0]
        if not self._check_admin_key(key):
            return
        try:
            sid = int((query.get("id") or [""])[0])
        except ValueError:
            return self.json_error(400, "id inválido.")
        row = get_db().execute(
            "SELECT cv_path FROM solicitudes WHERE id=?", (sid,)).fetchone()
        cv_file = SUBMISSIONS_DIR / f"CV_{sid}.pdf"
        if not row or not row["cv_path"] or not cv_file.is_file():
            return self.json_error(404, "CV no encontrado.")
        data = cv_file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'attachment; filename="CV_{sid}.pdf"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def admin_list(self, query):
        key = self.headers.get("X-Admin-Key") or (query.get("key") or [""])[0]
        if not self._check_admin_key(key):
            return
        estado = (query.get("estado") or [""])[0]
        db = get_db()
        if estado in ESTADOS:
            rows = db.execute(
                "SELECT * FROM reservas WHERE estado=? ORDER BY id DESC LIMIT 200", (estado,)
            ).fetchall()
        else:
            rows = db.execute("SELECT * FROM reservas ORDER BY id DESC LIMIT 200").fetchall()
        conteo = {e: db.execute("SELECT COUNT(*) FROM reservas WHERE estado=?", (e,)).fetchone()[0] for e in ESTADOS}
        self.json_ok({"ok": True, "reservas": [dict(r) for r in rows], "conteo": conteo})

    def admin_estado(self, f):
        if not self._check_admin_key(f.get("key")):
            return
        codigo = _clean_text(f.get("codigo"), 20)
        estado = _clean_text(f.get("estado"), 20)
        if estado not in ESTADOS:
            return self.json_error(422, "Estado inválido.")
        db = get_db()
        cur = db.execute(
            "UPDATE reservas SET estado=?, updated_at=datetime('now','localtime') WHERE codigo=?",
            (estado, codigo),
        )
        db.commit()
        if cur.rowcount == 0:
            return self.json_error(404, "No existe una reserva con ese código.")
        self.json_ok({"ok": True, "codigo": codigo, "estado": estado})

    # -- 2FA por correo -------------------------------------------------------
    def admin_send_code(self, f):
        ip = self.client_address[0]
        now = time.time()
        with _otp_lock:
            hist = [t for t in _otp_sends.get(ip, []) if now - t < OTP_SEND_WINDOW]
            if hist and now - hist[-1] < OTP_SEND_COOLDOWN:
                wait = int(OTP_SEND_COOLDOWN - (now - hist[-1])) + 1
                return self.json_error(429, f"Espere {wait} s antes de pedir otro código.")
            if len(hist) >= OTP_SEND_MAX:
                return self.json_error(429, "Demasiados códigos solicitados. Intente más tarde o use la llave de recuperación.")
            if not SMTP_USER or not SMTP_PASS:
                return self.json_error(503, "El correo no está configurado en este servidor. Use la llave de recuperación.")
            code = f"{secrets.randbelow(1000000):06d}"
            _otp_state["hash"] = hmac.new(_admin_secret(), code.encode(), "sha256").hexdigest()
            _otp_state["expires"] = now + ADMIN_OTP_TTL
            _otp_state["tries"] = 0
            hist.append(now)
            _otp_sends[ip] = hist
        ok = _smtp_send("Código de acceso — Hotel Príncipe", [
            "Su código de acceso al panel de administración es:",
            "",
            f"    {code}",
            "",
            f"Vence en {ADMIN_OTP_TTL // 60} minutos y es de un solo uso.",
            "Si usted no solicitó este código, ignore este mensaje.",
        ])
        if not ok:
            return self.json_error(502, "No se pudo enviar el correo. Intente de nuevo o use la llave de recuperación.")
        self.json_ok({"ok": True,
                      "message": f"Código enviado a {MAIL_TO}. Vence en {ADMIN_OTP_TTL // 60} minutos.",
                      "expires_in": ADMIN_OTP_TTL})

    def admin_verify_code(self, f):
        code = _clean_text(f.get("code"), 6)
        if not code or not code.isdigit() or len(code) != 6:
            return self.json_error(422, "Ingrese el código de 6 dígitos.")
        now = time.time()
        with _otp_lock:
            if not _otp_state["hash"] or now > _otp_state["expires"]:
                _otp_state["hash"] = ""
                return self.json_error(401, "El código expiró. Solicite uno nuevo.")
            if _otp_state["tries"] >= ADMIN_OTP_MAX_TRIES:
                _otp_state["hash"] = ""
                return self.json_error(429, "Demasiados intentos. Solicite un código nuevo.")
            _otp_state["tries"] += 1
            guess = hmac.new(_admin_secret(), code.encode(), "sha256").hexdigest()
            if not hmac.compare_digest(guess, _otp_state["hash"]):
                left = ADMIN_OTP_MAX_TRIES - _otp_state["tries"]
                return self.json_error(401, f"Código incorrecto. Le quedan {left} intento(s).")
            _otp_state["hash"] = ""   # un solo uso
        token, ttl = _make_session()
        self.json_ok({"ok": True, "token": token, "expires_in": ttl})

# ---------------------------------------------------------------------------

def main():
    init_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"Hotel Príncipe escuchando en http://{HOST}:{PORT}", flush=True)
    print(f"  Telegram: {'configurado' if TG_TOKEN and TG_CHAT else 'NO configurado (solo SQLite)'}", flush=True)
    print(f"  Admin:    {'habilitado' if ADMIN_KEY else 'deshabilitado (falta ADMIN_KEY)'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Apagando…", flush=True)
        server.shutdown()

if __name__ == "__main__":
    main()
