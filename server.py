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
MAIL_RECIPIENTS = [a.strip() for a in MAIL_TO.split(",") if a.strip()]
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

# --- Google Drive (postulaciones) vía rclone montado en el contenedor ---
GDRIVE_BASE = "gdrive:Postulaciones Hotel Príncipe"
GDRIVE_CARPETAS = {"recepcion": "Recepcionista", "limpieza": "Limpieza"}
RCLONE_CONFIG = cfg("RCLONE_CONFIG", "/config/rclone/rclone.conf")

# Preguntas abiertas del formulario (texto exacto) — dan contexto en ficha PDF y email
PREGUNTAS_ABIERTAS = {
    "situacional_recepcion": "Imagine que un huésped llega cansado del viaje y su habitación aún no está lista. ¿Qué acciones tomaría para que se sienta bienvenido y atendido mientras espera?",
    "situacional_limpieza": "Imagine que mientras limpia una habitación encuentra dinero, joyas o documentos olvidados por un huésped. ¿Qué hace paso a paso y por qué?",
    "revision_habitacion": "Para usted, ¿qué debe revisarse antes de dar una habitación por lista para recibir a un huésped?",
    "detalle_exp_atencion": "Detalle dónde y por cuánto tiempo ha trabajado en atención al cliente u hotelería.",
    "detalle_exp_limpieza": "Detalle dónde y por cuánto tiempo ha trabajado en limpieza.",
    "detalle_idiomas": "¿Cuál o cuáles idiomas domina?",
}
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


def _render_email_html(lineas, drive_links=None):
    """HTML con estilos inline, logo embebido (CID) y layout de tablas (Gmail/Outlook).
    Líneas 'Clave: valor' → filas de tabla; '— SECCIÓN —' → header dorado;
    línea de 6 dígitos → caja OTP. drive_links: [(etiqueta, url), ...] → botones."""
    import html as _h
    rows = []
    first = True
    for ln in lineas:
        esc = _h.escape(ln)
        s = ln.strip()
        if not s:
            rows.append('<tr><td colspan="2" style="height:8px;line-height:8px;font-size:8px;">&nbsp;</td></tr>')
            continue
        if first:
            first = False
            continue  # la primera línea va en el header con el logo
        if s.startswith("—") and s.endswith("—") and len(s) < 60:
            rows.append(
                '<tr><td colspan="2" style="padding:20px 0 8px 0;border-top:1px solid #E4ECEE;">'
                f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:12px;font-weight:bold;'
                f'letter-spacing:2px;color:#1F8A99;text-transform:uppercase;">{_h.escape(s.strip("— "))}</div>'
                '</td></tr>')
            continue
        if re.fullmatch(r"\d{6}", s):
            rows.append(
                '<tr><td colspan="2" style="padding:10px 0 16px 0;text-align:center;">'
                '<div style="display:inline-block;background:#EEF6F7;border:2px solid #1F8A99;border-radius:8px;'
                'padding:12px 28px;font-family:\'Courier New\',monospace;font-size:30px;font-weight:bold;'
                f'letter-spacing:8px;color:#262626;">{s}</div></td></tr>')
        elif ": " in ln:
            k, v = ln.split(": ", 1)
            rows.append(
                '<tr>'
                f'<td width="42%" style="padding:7px 14px 7px 0;font-family:Arial,Helvetica,sans-serif;'
                f'font-size:14px;color:#6B8A91;vertical-align:top;word-break:break-word;">{_h.escape(k)}</td>'
                f'<td width="58%" style="padding:7px 0;font-family:Arial,Helvetica,sans-serif;font-size:14px;'
                f'color:#12333B;font-weight:bold;vertical-align:top;word-break:break-word;">{_h.escape(v)}</td>'
                '</tr>')
        else:
            rows.append(
                f'<tr><td colspan="2" style="padding:6px 0;font-family:Arial,Helvetica,sans-serif;'
                f'font-size:14px;color:#3D5A62;line-height:1.6;word-break:break-word;">{esc}</td></tr>')
    inner = "".join(rows)
    botones = ""
    for etiqueta, url in (drive_links or []):
        botones += (
            '<tr><td colspan="2" style="padding:8px 0;text-align:center;">'
            f'<a href="{_h.escape(url, quote=True)}" style="display:inline-block;background-color:#1F8A99;'
            'color:#ffffff;font-family:Arial,Helvetica,sans-serif;font-size:14px;font-weight:bold;'
            'text-decoration:none;padding:13px 30px;border-radius:24px;">'
            f'{_h.escape(etiqueta)} &#8594;</a></td></tr>')
        botones += (
            f'<tr><td colspan="2" style="padding:0 0 6px 0;text-align:center;font-family:Arial,Helvetica,sans-serif;'
            f'font-size:11px;color:#9a9a9a;word-break:break-all;">{_h.escape(url)}</td></tr>')
    titulo = _h.escape(lineas[0]) if lineas else ""
    return f'''<div style="background-color:#EEF2F3;padding:28px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;margin:0 auto;border-radius:14px;background:#ffffff;overflow:hidden;box-shadow:0 2px 8px rgba(18,51,59,0.08);">
<tr><td style="background-color:#1F8A99;height:6px;line-height:6px;font-size:6px;">&nbsp;</td></tr>
<tr><td style="background-color:#FFFFFF;padding:30px 24px 22px 24px;text-align:center;border-bottom:1px solid #E4ECEE;">
<img src="cid:logo-hotel" alt="Hotel Pr&iacute;ncipe" width="300" style="display:inline-block;max-width:300px;width:80%;height:auto;" />
<div style="font-family:Arial,Helvetica,sans-serif;font-size:12px;color:#6B8A91;margin-top:14px;letter-spacing:0.5px;">Barrio El Centro, La Ceiba, Atl&aacute;ntida &mdash; Honduras &bull; +504 2443-0516</div>
</td></tr>
<tr><td style="background-color:#F7FAFB;padding:20px 26px 14px 26px;border-bottom:1px solid #E4ECEE;">
<div style="font-family:Georgia,'Times New Roman',serif;font-size:20px;color:#12333B;font-weight:bold;">{titulo}</div>
</td></tr>
<tr><td style="padding:14px 26px 26px 26px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{inner}</table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding-top:16px;">{botones}</table>
</td></tr>
<tr><td style="background-color:#12333B;padding:14px 24px;text-align:center;">
<div style="font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#8FB6BE;">Hotel Pr&iacute;ncipe &bull; La Ceiba, Honduras &mdash; correo generado autom&aacute;ticamente por el sistema. No responda a este mensaje.</div>
</td></tr>
</table>
</div>'''


LOGO_EMAIL = BASE_DIR / "assets" / "images" / "logo-email.png"


def _smtp_send(asunto, lineas, adjuntos=None, drive_links=None):
    """Correo multipart: plain + HTML branded (logo CID) + adjuntos PDF.
    adjuntos: [(nombre_archivo, Path), ...]"""
    if not SMTP_USER or not SMTP_PASS:
        print(f"[MAIL] no configurado — '{asunto}' queda solo en SQLite", flush=True)
        return False
    import smtplib, ssl
    from email.mime.application import MIMEApplication
    from email.mime.image import MIMEImage
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.utils import formataddr
    msg = MIMEMultipart("related")
    msg["From"] = formataddr((MAIL_FROM_NAME, SMTP_USER))
    msg["To"] = ", ".join(MAIL_RECIPIENTS)
    msg["Subject"] = asunto
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText("\n".join(lineas), "plain", "utf-8"))
    try:
        alt.attach(MIMEText(_render_email_html(lineas, drive_links), "html", "utf-8"))
    except Exception as exc:
        print(f"[MAIL] fallo render HTML, se envía solo plain: {exc}", flush=True)
    msg.attach(alt)
    try:
        if LOGO_EMAIL.is_file():
            logo = MIMEImage(LOGO_EMAIL.read_bytes(), _subtype="png")
            logo.add_header("Content-ID", "<logo-hotel>")
            logo.add_header("Content-Disposition", "inline", filename="logo-hotel.png")
            msg.attach(logo)
    except Exception as exc:
        print(f"[MAIL] logo no embebido: {exc}", flush=True)
    for nombre, ruta in (adjuntos or []):
        try:
            pdf = MIMEApplication(Path(ruta).read_bytes(), _subtype="pdf")
            pdf.add_header("Content-Disposition", "attachment",
                           filename=("utf-8", "", nombre))
            msg.attach(pdf)
        except Exception as exc:
            print(f"[MAIL] adjunto {nombre} falló: {exc}", flush=True)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as srv:
            srv.ehlo()
            srv.starttls(context=ssl.create_default_context())
            srv.ehlo()
            srv.login(SMTP_USER, SMTP_PASS)
            srv.sendmail(SMTP_USER, MAIL_RECIPIENTS, msg.as_string())
        print(f"[MAIL] enviado: {asunto} ({len(adjuntos or [])} adjuntos)", flush=True)
        return True
    except Exception as exc:
        print(f"[MAIL] error '{asunto}': {exc}", flush=True)
        return False


def notificar_email(asunto, lineas):
    """Envía un correo al admin. No bloquea el flujo principal."""
    _smtp_send(asunto, lineas)


# ---------------------------------------------------------------------------
# Resumen de solicitud en PDF (stdlib puro — generador PDF mínimo)
# ---------------------------------------------------------------------------

def _generar_pdf_plano(lineas):
    """Generador PDF stdlib puro, sin branding — solo como fallback si falta reportlab."""
    import textwrap
    out = []          # líneas ya envueltas
    for ln in lineas:
        if ln.startswith("—") and ln.endswith("—"):
            out.append("")
            out.append(ln)
            out.append("")
        elif ln:
            out.extend(textwrap.wrap(ln, 92) or [""])
        else:
            out.append("")
    pages = []
    page, y = [], 750
    for ln in out:
        page.append(ln)
        y -= 15
        if y < 60:
            pages.append(page)
            page, y = [], 750
    if page:
        pages.append(page)

    def _esc(s):
        # WinAnsi/cp1252 soporta acentos, ¿, ¡, — nativamente
        return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")

    streams = []
    for pg in pages:
        ops = ["BT", "/F1 16 Tf", "1 0 0 1 50 790 Tm", "0.608 0.482 0.227 rg",
               f"({_esc('HOTEL PRINCIPE - SOLICITUD DE EMPLEO')}) Tj", "ET",
               "0.608 0.482 0.227 RG", "1 w", "50 782 m 545 782 l S",
               "BT", "/F1 10.5 Tf", "0 0 0 rg", "1 0 0 1 50 760 Tm", "15 TL"]
        for ln in pg:
            if ln.startswith("—") and ln.endswith("—"):
                ops.append("/F2 11 Tf")
                ops.append(f"({_esc(ln.strip('— '))}) Tj")
                ops.append("/F1 10.5 Tf")
            elif ln:
                ops.append(f"({_esc(ln)}) Tj")
            ops.append("T*")
        ops.append("ET")
        streams.append("\n".join(ops).encode("cp1252", errors="replace"))

    objs = []
    def add(content):
        objs.append(content)
        return len(objs)

    n_pages = len(streams)
    font1 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    font2 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    page_ids, stream_ids = [], []
    for st in streams:
        stream_ids.append(add(b"<< /Length %d >>\nstream\n" % len(st) + st + b"\nendstream"))
    # objetos de página (el id de /Pages se reserva primero para referenciarlo)
    pages_obj_id = add(None)
    for i in range(n_pages):
        page_ids.append(add(
            ("<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] "
             "/Resources << /Font << /F1 %d 0 R /F2 %d 0 R >> >> /Contents %d 0 R >>"
             % (pages_obj_id, font1, font2, stream_ids[i])).encode()))
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[pages_obj_id - 1] = (
        "<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, n_pages)).encode()
    cat_id = add(f"<< /Type /Catalog /Pages {pages_obj_id} 0 R >>".encode())

    pdf = b"%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref_pos = len(pdf)
    pdf += b"xref\n0 %d\n" % (len(objs) + 1)
    pdf += b"0000000000 65535 f \n"
    for off in offsets:
        pdf += b"%010d 00000 n \n" % off
    pdf += (b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF" %
            (len(objs) + 1, cat_id, xref_pos))
    return pdf


def _generar_resumen_pdf(datos, sid, fecha=None):
    """Ficha de solicitud con branding del hotel (reportlab): logo, paleta teal/oro,
    preguntas abiertas con su texto completo. Devuelve bytes del PDF."""
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib import colors
        from reportlab.platypus import (BaseDocTemplate, Frame, PageTemplate,
                                        Paragraph, Spacer, Table, TableStyle,
                                        Image as RLImage)
    except ImportError:
        print(f"[PDF] reportlab no disponible — ficha plana para #{sid}", flush=True)
        return _generar_pdf_plano(_lineas_solicitud(datos, sid, include_cv_note=False, fecha=fecha))
    import io
    from xml.sax.saxutils import escape as _x

    TEAL = colors.HexColor("#1F8A99")
    DARK = colors.HexColor("#12333B")
    GRAY = colors.HexColor("#6B8A91")
    LIGHT = colors.HexColor("#F7FAFB")
    GOLD = colors.HexColor("#9B7B3A")
    BORDER = colors.HexColor("#E4ECEE")
    PW, PH = A4
    etiqueta = "Personal de limpieza" if datos.get("puesto") == "limpieza" else "Recepcionista"
    if fecha is None:
        fecha = datos.get("created_at") or datetime.now(HN_TZ).strftime("%Y-%m-%d %H:%M")
    fecha = str(fecha).replace("T", " ")[:16]

    def _deco(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(TEAL); canvas.rect(0, PH - 6, PW, 6, stroke=0, fill=1)
        canvas.setFillColor(GOLD); canvas.rect(0, PH - 8.5, PW, 2.5, stroke=0, fill=1)
        canvas.setStrokeColor(GOLD); canvas.setLineWidth(0.7)
        canvas.line(42, 50, PW - 42, 50)
        canvas.setFont("Helvetica", 7.5); canvas.setFillColor(DARK)
        canvas.drawCentredString(PW / 2, 40, "Hotel Pr\u00edncipe \u2014 Barrio El Centro, La Ceiba, Atl\u00e1ntida, Honduras")
        canvas.drawCentredString(PW / 2, 30, "+504 2443-0516  \u2022  hotelprincipelcb.com  \u2022  Solicitud #%s  \u2022  P\u00e1gina %d" % (sid, doc.page))
        canvas.restoreState()

    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, leftMargin=42, rightMargin=42,
                          topMargin=26, bottomMargin=60,
                          title=f"Solicitud de empleo #{sid} \u2014 Hotel Pr\u00edncipe",
                          author="Hotel Pr\u00edncipe")
    doc.addPageTemplates([PageTemplate(
        id="hp", frames=[Frame(42, 60, PW - 84, PH - 26 - 60, id="fr")], onPage=_deco)])

    story = []
    logo = BASE_DIR / "assets" / "images" / "logo-pdf.jpg"
    if not logo.is_file():
        logo = BASE_DIR / "assets" / "images" / "logo-email.png"
    if logo.is_file():
        img = RLImage(str(logo), width=190, height=190 * 236 / 640)
        img.hAlign = "CENTER"
        story += [Spacer(1, 10), img, Spacer(1, 12)]

    story += [
        Paragraph("SOLICITUD DE EMPLEO", ParagraphStyle(
            "tit", fontName="Helvetica-Bold", fontSize=17, textColor=DARK,
            alignment=TA_CENTER, spaceAfter=3)),
        Paragraph(f"Puesto: <b>{_x(etiqueta)}</b>&nbsp;&nbsp;\u2022&nbsp;&nbsp;Folio N.\u00ba {sid}&nbsp;&nbsp;\u2022&nbsp;&nbsp;Recibida: {_x(fecha)}",
                  ParagraphStyle("sub", fontName="Helvetica", fontSize=9.5, textColor=GRAY, alignment=TA_CENTER)),
        Spacer(1, 8),
    ]
    gold = Table([[""]], colWidths=[PW - 84], rowHeights=[2])
    gold.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), GOLD),
                              ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                              ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    story += [gold, Spacer(1, 4)]

    sec_style = ParagraphStyle("sec", fontName="Helvetica-Bold", fontSize=10, textColor=TEAL,
                               spaceBefore=12, spaceAfter=5)
    key_style = ParagraphStyle("k", fontName="Helvetica", fontSize=9.5, textColor=GRAY, leading=13)
    val_style = ParagraphStyle("v", fontName="Helvetica-Bold", fontSize=9.5, textColor=DARK, leading=13)
    q_style = ParagraphStyle("q", fontName="Helvetica-Oblique", fontSize=9, textColor=GRAY, leading=12.5)
    a_style = ParagraphStyle("a", fontName="Helvetica", fontSize=9.5, textColor=DARK, leading=14)

    def seccion(titulo, pares):
        pares = [(k, v) for k, v in pares if v not in (None, "")]
        if not pares:
            return
        story.append(Paragraph(_x(titulo.upper()), sec_style))
        rows = [[Paragraph(_x(k), key_style), Paragraph(_x(str(v)), val_style)] for k, v in pares]
        t = Table(rows, colWidths=[(PW - 84) * 0.40, (PW - 84) * 0.60])
        t.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("LINEBELOW", (0, 0), (-1, -2), 0.5, BORDER),
        ]))
        story.append(t)

    def abierta(pregunta, respuesta):
        if not respuesta:
            return
        box = Table([[Paragraph(f"<b>Pregunta:</b> <i>{_x(pregunta)}</i>", q_style)],
                     [Paragraph(f"<b>Respuesta:</b> {_x(str(respuesta))}", a_style)]],
                    colWidths=[PW - 84])
        box.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), LIGHT),
            ("BOX", (0, 0), (-1, -1), 0.7, BORDER),
            ("LINEBEFORE", (0, 0), (0, -1), 2.5, TEAL),
            ("TOPPADDING", (0, 0), (-1, 0), 7), ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
            ("TOPPADDING", (0, 1), (-1, 1), 2), ("BOTTOMPADDING", (0, 1), (-1, 1), 7),
            ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ]))
        story.append(Spacer(1, 7))
        story.append(box)

    h = _hum
    seccion("Datos personales", [
        ("Nombre completo", datos.get("nombre")),
        ("Sexo", h(datos.get("sexo"))),
        ("Edad", f"{datos.get('edad')} a\u00f1os"),
        ("Tel\u00e9fono", datos.get("telefono")),
        ("Correo electr\u00f3nico", datos.get("email")),
        ("Lugar de residencia", datos.get("residencia")),
    ])
    seccion("Formaci\u00f3n acad\u00e9mica", [
        ("Nivel acad\u00e9mico", h(datos.get("nivel_academico"))),
        ("\u00c1rea de estudio", datos.get("area_estudio")),
    ])
    if datos.get("puesto") == "limpieza":
        seccion("Experiencia en limpieza", [
            ("\u00bfTiene experiencia en limpieza?", h(datos.get("exp_limpieza"))),
        ])
        abierta(PREGUNTAS_ABIERTAS["detalle_exp_limpieza"], datos.get("detalle_exp_limpieza"))
        seccion("Habilidades y disponibilidad", [
            ("Productos de limpieza y desinfecci\u00f3n", h(datos.get("productos_limpieza"))),
            ("\u00bfAcepta turnos rotativos?", h(datos.get("disponibilidad_rotativa"))),
            ("\u00bfPuede realizar esfuerzo f\u00edsico?", h(datos.get("esfuerzo_fisico"))),
        ])
        if datos.get("revision_habitacion"):
            story.append(Paragraph("REVISI\u00d3N DE HABITACI\u00d3N", sec_style))
        abierta(PREGUNTAS_ABIERTAS["revision_habitacion"], datos.get("revision_habitacion"))
    else:
        seccion("Perfil profesional", [
            ("Manejo de ofim\u00e1tica (Excel/Word)", h(datos.get("manejo_ofimatica"))),
            ("\u00bfExperiencia en atenci\u00f3n al cliente?", h(datos.get("exp_atencion"))),
        ])
        abierta(PREGUNTAS_ABIERTAS["detalle_exp_atencion"], datos.get("detalle_exp_atencion"))
        seccion("Disponibilidad e idiomas", [
            ("\u00bfExperiencia en cuadre de caja?", h(datos.get("exp_cuadre_caja"))),
            ("\u00bfAcepta turnos rotativos?", h(datos.get("disponibilidad_rotativa"))),
            ("\u00bfDomina otros idiomas?", h(datos.get("idiomas"))),
        ])
        abierta(PREGUNTAS_ABIERTAS["detalle_idiomas"], datos.get("detalle_idiomas"))
    story.append(Paragraph("PRUEBA SITUACIONAL", sec_style))
    preg_sit = (PREGUNTAS_ABIERTAS["situacional_limpieza"] if datos.get("puesto") == "limpieza"
                else PREGUNTAS_ABIERTAS["situacional_recepcion"])
    abierta(preg_sit, datos.get("pregunta_situacional"))
    story.append(Spacer(1, 16))
    story.append(Paragraph(
        "El curr\u00edculum del candidato contin\u00faa en las p\u00e1ginas siguientes de este documento.",
        ParagraphStyle("nota", fontName="Helvetica-Oblique", fontSize=9, textColor=GRAY, alignment=TA_CENTER)))
    doc.build(story)
    return buf.getvalue()


def _unir_con_cv(ficha_bytes, cv_path):
    """Une la ficha (bytes) + el CV del candidato en un solo PDF."""
    from pypdf import PdfReader, PdfWriter
    import io
    writer = PdfWriter()
    for reader in (PdfReader(io.BytesIO(ficha_bytes)), PdfReader(str(cv_path))):
        for pg in reader.pages:
            writer.add_page(pg)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _slug(nombre, max_len=60):
    s = re.sub(r"[^\w\s-]", "", nombre or "candidato", flags=re.UNICODE).strip()
    s = re.sub(r"[\s_]+", "_", s)
    import unicodedata
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return s[:max_len] or "candidato"


def publicar_solicitud_gdrive(datos, sid):
    """Sube CV + PDF resumen a GDrive vía rclone. Devuelve ([(nombre, url, path)], carpeta)."""
    import os
    import subprocess
    carpeta = GDRIVE_CARPETAS.get(datos.get("puesto", ""), "Recepcionista")
    remoto = f"{GDRIVE_BASE}/{carpeta}"
    cv_local = SUBMISSIONS_DIR / f"CV_{sid}.pdf"
    slug = _slug(datos.get("nombre", ""))
    env = {**os.environ, "RCLONE_CONFIG": RCLONE_CONFIG}

    # 1) PDF unificado: ficha con branding + CV del candidato en un solo archivo
    resumen_local = SUBMISSIONS_DIR / f"Solicitud_{sid}_{slug}.pdf"
    try:
        ficha = _generar_resumen_pdf(datos, sid)
        if cv_local.is_file():
            try:
                resumen_local.write_bytes(_unir_con_cv(ficha, cv_local))
            except Exception as exc:
                print(f"[GDRIVE] fallo uniendo ficha+CV #{sid} ({exc}) — solo ficha", flush=True)
                resumen_local.write_bytes(ficha)
        else:
            resumen_local.write_bytes(ficha)
        resumen_local.chmod(0o600)
    except Exception as exc:
        print(f"[GDRIVE] error generando PDF resumen #{sid}: {exc}", flush=True)
        return None, carpeta

    # 2) subir el PDF unificado y obtener link compartible
    subidos = []
    for local, nombre_remoto in (
        (resumen_local, f"Solicitud_{sid}_{slug}.pdf"),
    ):
        if not local.is_file():
            print(f"[GDRIVE] falta archivo local {local} — se omite", flush=True)
            continue
        try:
            r = subprocess.run(
                ["rclone", "copyto", str(local), f"{remoto}/{nombre_remoto}",
                 "--drive-chunk-size", "8M", "--retries", "2"],
                capture_output=True, text=True, timeout=180, env=env)
            if r.returncode != 0:
                print(f"[GDRIVE] fallo subiendo {nombre_remoto}: {r.stderr[:300]}", flush=True)
                continue
            lr = subprocess.run(["rclone", "link", f"{remoto}/{nombre_remoto}"],
                                capture_output=True, text=True, timeout=60, env=env)
            url = lr.stdout.strip() if lr.returncode == 0 else ""
            subidos.append((nombre_remoto, url, local))
            print(f"[GDRIVE] subido {carpeta}/{nombre_remoto}", flush=True)
        except Exception as exc:
            print(f"[GDRIVE] excepción con {nombre_remoto}: {exc}", flush=True)
    return subidos, carpeta


def _lineas_solicitud(datos, sid, include_cv_note=True, fecha=None):
    """Construye las líneas completas de una solicitud (para email y PDF).
    Las preguntas abiertas incluyen el texto de la pregunta para dar contexto."""
    etiqueta = "Personal de limpieza" if datos.get("puesto") == "limpieza" else "Recepcionista"
    if fecha is None:
        fecha = datetime.now(HN_TZ).strftime("%d/%m/%Y %H:%M")
    lineas = [
        "NUEVA SOLICITUD DE EMPLEO — Hotel Príncipe",
        f"ID de solicitud: {sid}",
        f"Puesto solicitado: {etiqueta}",
        f"Fecha de recepción: {fecha}",
        "— DATOS PERSONALES —",
        f"Nombre completo: {datos['nombre']}",
        f"Sexo: {_hum(datos.get('sexo'))}",
        f"Edad: {datos['edad']} años",
        f"Teléfono: {datos['telefono']}",
        f"Correo electrónico: {datos['email']}",
        f"Lugar de residencia: {datos['residencia']}",
        "— FORMACIÓN ACADÉMICA —",
        f"Nivel académico: {_hum(datos.get('nivel_academico'))}",
    ]
    if datos.get("area_estudio"):
        lineas.append(f"Área de estudio: {datos['area_estudio']}")
    if datos.get("puesto") == "limpieza":
        lineas += [
            "— EXPERIENCIA EN LIMPIEZA —",
            f"¿Tiene experiencia en limpieza?: {_hum(datos.get('exp_limpieza'))}",
        ]
        if datos.get("detalle_exp_limpieza"):
            lineas.append(f"Pregunta: {PREGUNTAS_ABIERTAS['detalle_exp_limpieza']}")
            lineas.append(f"Respuesta: {datos['detalle_exp_limpieza']}")
        lineas += [
            f"Conocimiento de productos de limpieza: {_hum(datos.get('productos_limpieza'))}",
            f"¿Acepta turnos rotativos?: {_hum(datos.get('disponibilidad_rotativa'))}",
            f"¿Puede realizar esfuerzo físico?: {_hum(datos.get('esfuerzo_fisico'))}",
        ]
        if datos.get("revision_habitacion"):
            lineas += ["— REVISIÓN DE HABITACIÓN —",
                       f"Pregunta: {PREGUNTAS_ABIERTAS['revision_habitacion']}",
                       f"Respuesta: {datos['revision_habitacion']}"]
    else:
        lineas += [
            "— PERFIL PROFESIONAL —",
            f"Manejo de ofimática: {_hum(datos.get('manejo_ofimatica'))}",
            f"¿Experiencia en atención al cliente?: {_hum(datos.get('exp_atencion'))}",
        ]
        if datos.get("detalle_exp_atencion"):
            lineas.append(f"Pregunta: {PREGUNTAS_ABIERTAS['detalle_exp_atencion']}")
            lineas.append(f"Respuesta: {datos['detalle_exp_atencion']}")
        lineas += [
            f"¿Experiencia en cuadre de caja?: {_hum(datos.get('exp_cuadre_caja'))}",
            f"¿Acepta turnos rotativos?: {_hum(datos.get('disponibilidad_rotativa'))}",
            f"¿Domina otros idiomas?: {_hum(datos.get('idiomas'))}",
        ]
        if datos.get("detalle_idiomas"):
            lineas.append(f"Pregunta: {PREGUNTAS_ABIERTAS['detalle_idiomas']}")
            lineas.append(f"Respuesta: {datos['detalle_idiomas']}")
    _preg_sit = (PREGUNTAS_ABIERTAS["situacional_limpieza"] if datos.get("puesto") == "limpieza"
                 else PREGUNTAS_ABIERTAS["situacional_recepcion"])
    lineas += ["— PRUEBA SITUACIONAL —",
               f"Pregunta: {_preg_sit}",
               f"Respuesta: {datos['pregunta_situacional']}"]
    if include_cv_note:
        lineas.append("El PDF adjunto contiene la ficha del candidato con su currículum unificado al final, y queda guardado en Google Drive.")
    return lineas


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


def _hum(v):
    """Humaniza valores de enums del formulario."""
    v = str(v or "").strip()
    mapa = {
        "si": "Sí", "no": "No", "basico": "Básico", "intermedio": "Intermedio",
        "avanzado": "Avanzado", "masculino": "Masculino", "femenino": "Femenino",
        "bachillerato": "Bachillerato", "pasante": "Pasante universitario",
        "licenciatura": "Licenciatura", "primaria": "Primaria", "secundaria": "Secundaria",
        "recepcion": "Recepcionista", "limpieza": "Personal de limpieza",
    }
    return mapa.get(v.lower(), v) if v else "—"


def notificar_solicitud(datos, sid):
    """Flujo completo: GDrive (CV + PDF resumen) → email branded con adjuntos y links."""
    etiqueta = "Personal de limpieza" if datos.get("puesto") == "limpieza" else "Recepcionista"
    lineas = _lineas_solicitud(datos, sid)

    adjuntos, drive_links = [], []
    try:
        subidos, carpeta = publicar_solicitud_gdrive(datos, sid)
        for nombre, url, local in (subidos or []):
            adjuntos.append((nombre, local))
            if url:
                drive_links.append((f"Ver solicitud completa en Google Drive ({carpeta})", url))
        if not drive_links:
            lineas.append("⚠️ No se pudo subir a Google Drive; los PDF adjuntos son la copia local.")
    except Exception as exc:
        print(f"[GDRIVE] excepción publicando #{sid}: {exc}", flush=True)
        lineas.append(f"⚠️ Falló la subida a Google Drive: {exc}. Los PDF adjuntos son la copia local.")

    _smtp_send(f"Nueva solicitud de empleo #{sid} ({etiqueta}) — Hotel Príncipe",
               lineas, adjuntos=adjuntos, drive_links=drive_links)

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
