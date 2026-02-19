"""
Workcenter Salamanca — WhatsApp AI Concierge Bot
=================================================
Built on Twilio WhatsApp + OpenAI + Flask.
Qualifies leads for office/coworking space rental,
checks Google Calendar for real-time availability,
then hands off to the Workcenter team.

Slots collected:
- space_type  (oficina privada, coworking, sala de reuniones, oficina virtual)
- people      (number of people)
- duration    (diario, mensual, largo plazo)
- start_date  (when they need it)
- name        (contact name)
- phone/email (contact info)
"""

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Generator, List, Optional, Tuple

from dotenv import load_dotenv
from flask import Flask, request
from openai import OpenAI
from twilio.rest import Client as TwilioClient
from twilio.twiml.messaging_response import MessagingResponse

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
load_dotenv()

TWILIO_ACCOUNT_SID: str = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN: str = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_WHATSAPP_NUMBER: str = os.getenv("TWILIO_WHATSAPP_NUMBER", "whatsapp:+14155238886")
OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
ADMIN_WHATSAPP: str = os.getenv("ADMIN_WHATSAPP", "")
TEAM_NAME: str = os.getenv("TEAM_NAME", "el equipo de Workcenter")
DATABASE_URL: Optional[str] = os.getenv("DATABASE_URL")

# Google Calendar config
GOOGLE_CREDS_FILE: str = os.getenv("GOOGLE_CALENDAR_CREDENTIALS_FILE", "workcenter_calendar_creds.json")
GOOGLE_CALENDAR_ID: str = os.getenv("GOOGLE_CALENDAR_ID", "")
GOOGLE_BOOKING_DAYS: int = int(os.getenv("GOOGLE_CALENDAR_BOOKING_DAYS", "30"))
GOOGLE_SHEET_ID: str = os.getenv("GOOGLE_SHEET_ID", "")

if not TWILIO_ACCOUNT_SID:
    raise SystemExit("ERROR: TWILIO_ACCOUNT_SID missing in .env")
if not TWILIO_AUTH_TOKEN:
    raise SystemExit("ERROR: TWILIO_AUTH_TOKEN missing in .env")
if not OPENAI_API_KEY:
    raise SystemExit("ERROR: OPENAI_API_KEY missing in .env")

twilio_client = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
openai_client = OpenAI(api_key=OPENAI_API_KEY)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Google Calendar
# ---------------------------------------------------------------------------

_gcal_service = None


def _get_gcal_service():
    """Initialise and cache the Google API client (Calendar + Sheets share the same build)."""
    global _gcal_service
    if _gcal_service is not None:
        return _gcal_service

    import base64
    import json
    import tempfile

    creds_path = GOOGLE_CREDS_FILE
    if not os.path.isabs(creds_path):
        creds_path = os.path.join(os.path.dirname(__file__), creds_path)

    # 1. Try file
    if os.path.exists(creds_path):
        final_creds_path = creds_path
    # 2. Try env var (base64)
    elif os.getenv("GOOGLE_CREDENTIALS_BASE64"):
        try:
            decoded_json = base64.b64decode(os.getenv("GOOGLE_CREDENTIALS_BASE64")).decode("utf-8")
            # Create a temp file for the library to use
            # We use a named temp file that persists so we can pass its path
            tfile = tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".json")
            tfile.write(decoded_json)
            tfile.close()
            final_creds_path = tfile.name
            logger.info("[GCal] Using credentials from GOOGLE_CREDENTIALS_BASE64")
        except Exception as e:
            logger.error("[GCal] Failed to decode base64 credentials: %s", e)
            return None
    else:
        logger.warning("[GCal] No credentials found (file or env var) — calendar disabled")
        return None

    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        SCOPES = [
            "https://www.googleapis.com/auth/calendar",
            "https://www.googleapis.com/auth/spreadsheets.readonly",
        ]
        credentials = service_account.Credentials.from_service_account_file(
            final_creds_path, scopes=SCOPES
        )
        _gcal_service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        # Store credentials for Sheets too
        _gcal_service._credentials = credentials  # type: ignore[attr-defined]
        logger.info("[GCal] Google API service initialised ✅")
        return _gcal_service
    except Exception as e:
        logger.error("[GCal] Failed to initialise: %s", e)
        return None


_sheets_cache: Dict[str, Any] = {}  # {"data": [...], "fetched_at": float}
_SHEETS_CACHE_TTL = 300  # 5 minutes


def get_office_availability() -> str:
    """
    Read the Workcenter Google Sheet (tab: Oficinas) and return a
    human-readable Spanish string of available offices/coworking spaces.
    Returns empty string if sheet is not configured or unavailable.
    """
    if not GOOGLE_SHEET_ID:
        return ""

    global _sheets_cache
    now = time.time()
    if _sheets_cache.get("data") and now - _sheets_cache.get("fetched_at", 0) < _SHEETS_CACHE_TTL:
        rows = _sheets_cache["data"]
    else:
        service = _get_gcal_service()
        if not service:
            return ""
        try:
            from googleapiclient.discovery import build
            creds_path = GOOGLE_CREDS_FILE
            if not os.path.isabs(creds_path):
                creds_path = os.path.join(os.path.dirname(__file__), creds_path)
            from google.oauth2 import service_account
            SCOPES = [
                "https://www.googleapis.com/auth/calendar",
                "https://www.googleapis.com/auth/spreadsheets.readonly",
            ]
            credentials = service_account.Credentials.from_service_account_file(
                creds_path, scopes=SCOPES
            )
            sheets_service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
            result = sheets_service.spreadsheets().values().get(
                spreadsheetId=GOOGLE_SHEET_ID,
                range="Oficinas!A:F",
            ).execute()
            rows = result.get("values", [])
            _sheets_cache = {"data": rows, "fetched_at": now}
            logger.info("[Sheets] Fetched %d rows from spreadsheet", len(rows))
        except Exception as e:
            logger.error("[Sheets] Failed to read sheet: %s", e)
            return ""

    if len(rows) < 2:
        return ""

    headers = [h.lower() for h in rows[0]]
    try:
        col_name   = headers.index("oficina")
        col_estado = headers.index("estado")
        col_m2     = headers.index("m2")     if "m2"          in headers else None
        col_pax    = headers.index("personas_max") if "personas_max" in headers else None
        col_price  = headers.index("precio_mes")   if "precio_mes"   in headers else None
        col_notes  = headers.index("notas")        if "notas"        in headers else None
    except ValueError:
        logger.warning("[Sheets] Unexpected column headers: %s", headers)
        return ""

    available: List[str] = []
    occupied: List[str]  = []

    for row in rows[1:]:
        if not row:
            continue
        def _get(col: Optional[int]) -> str:
            return row[col].strip() if col is not None and col < len(row) else ""

        name   = _get(col_name)
        estado = _get(col_estado).lower()
        m2     = _get(col_m2)
        pax    = _get(col_pax)
        price  = _get(col_price)
        notes  = _get(col_notes)

        details = []
        if m2  and m2  != "-": details.append(f"{m2} m²")
        if pax and pax != "-": details.append(f"hasta {pax} personas")
        if price:              details.append(f"{price} €/mes")
        if notes:              details.append(notes)

        detail_str = f" ({', '.join(details)})" if details else ""

        if "disponible" in estado:
            available.append(f"- {name}{detail_str}")
        elif "ocupada" in estado or "ocupado" in estado:
            occupied.append(f"- {name}")

    parts: List[str] = []
    if available:
        parts.append("Espacios disponibles ahora:\n" + "\n".join(available))
    if occupied:
        parts.append("Actualmente ocupados: " + ", ".join(
            [o.lstrip("- ") for o in occupied]
        ))
    if not parts:
        return ""

    return "\n".join(parts)



def _parse_date_from_text(date_str: str) -> Optional[datetime]:
    """
    Try to parse a date string (from the slots dict) into a datetime.
    Accepts formats: YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY, or natural words
    like 'mañana', 'pasado mañana', 'lunes', etc.
    Falls back to None if unparseable.
    """
    if not date_str:
        return None

    date_str = date_str.strip().lower()
    today = datetime.now()

    # Natural language shortcuts
    if date_str in ("hoy", "today"):
        return today
    if date_str in ("mañana", "tomorrow"):
        return today + timedelta(days=1)
    if date_str in ("pasado mañana", "the day after tomorrow"):
        return today + timedelta(days=2)

    # Weekday names (Spanish)
    weekdays_es = {
        "lunes": 0, "martes": 1, "miércoles": 2, "miercoles": 2,
        "jueves": 3, "viernes": 4, "sábado": 5, "sabado": 5, "domingo": 6
    }
    for name, wd in weekdays_es.items():
        if name in date_str:
            days_ahead = (wd - today.weekday()) % 7 or 7
            return today + timedelta(days=days_ahead)

    # Try strict date formats
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %m %Y"):
        try:
            parsed = datetime.strptime(date_str, fmt)
            # If the parsed date is in the past by more than 1 day, bump to current year
            if parsed.date() < (today - timedelta(days=1)).date():
                try:
                    parsed = parsed.replace(year=today.year)
                    if parsed.date() < today.date():
                        parsed = parsed.replace(year=today.year + 1)
                except ValueError:
                    pass
            return parsed
        except ValueError:
            continue

    # Spanish month names: "20 de febrero", "el 5 de marzo", "dia 20", etc.
    months_es = {
        "enero": 1, "febrero": 2, "marzo": 3, "abril": 4,
        "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
        "septiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
    }
    import re as _re
    # Pattern: "20 de febrero" or "el 20 de febrero" or "20 febrero"
    m = _re.search(r"(\d{1,2})\s+(?:de\s+)?(" + "|".join(months_es.keys()) + r")", date_str)
    if m:
        day = int(m.group(1))
        month = months_es[m.group(2)]
        year = today.year
        # If the date has already passed this year, assume next year
        try:
            candidate = today.replace(year=year, month=month, day=day, hour=0, minute=0, second=0, microsecond=0)
            if candidate.date() < today.date():
                candidate = candidate.replace(year=year + 1)
            return candidate
        except ValueError:
            pass

    # Pattern: "día 20" or "el día 20" → assume current month (or next if passed)
    m2 = _re.search(r"(?:el\s+)?d[íi]a\s+(\d{1,2})", date_str)
    if not m2:
        m2 = _re.search(r"^el\s+(\d{1,2})$", date_str)
    if m2:
        day = int(m2.group(1))
        try:
            candidate = today.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
            if candidate.date() < today.date():
                # Move to next month
                if today.month == 12:
                    candidate = candidate.replace(year=today.year + 1, month=1)
                else:
                    candidate = candidate.replace(month=today.month + 1)
            return candidate
        except ValueError:
            pass

    return None



def check_availability(date_str: str, duration_hours: int = 2) -> str:
    """
    Query Google Calendar for free/busy on the given date.
    Returns a human-readable Spanish string with available slots,
    or a fallback message if calendar is not configured.
    """
    service = _get_gcal_service()
    if not service or not GOOGLE_CALENDAR_ID:
        return ""  # calendar not configured → return empty (bot ignores it)

    target_date = _parse_date_from_text(date_str)
    if not target_date:
        return ""

    # Business hours: 8:00–22:00 (Workcenter schedule)
    tz_offset = timezone(timedelta(hours=1))  # CET / Spain
    day_start = target_date.replace(hour=8, minute=0, second=0, microsecond=0, tzinfo=tz_offset)
    day_end = target_date.replace(hour=22, minute=0, second=0, microsecond=0, tzinfo=tz_offset)

    try:
        body = {
            "timeMin": day_start.isoformat(),
            "timeMax": day_end.isoformat(),
            "items": [{"id": GOOGLE_CALENDAR_ID}],
        }
        result = service.freebusy().query(body=body).execute()
        busy_periods = result.get("calendars", {}).get(GOOGLE_CALENDAR_ID, {}).get("busy", [])
    except Exception as e:
        logger.error("[GCal] freebusy query failed: %s", e)
        return ""

    # Compute free slots
    free_slots: List[Tuple[datetime, datetime]] = []
    current = day_start

    for period in busy_periods:
        busy_start = datetime.fromisoformat(period["start"])
        busy_end = datetime.fromisoformat(period["end"])

        if busy_start.tzinfo is None:
            busy_start = busy_start.replace(tzinfo=tz_offset)
        if busy_end.tzinfo is None:
            busy_end = busy_end.replace(tzinfo=tz_offset)

        if busy_start > current:
            free_slots.append((current, busy_start))
        current = max(current, busy_end)

    if current < day_end:
        free_slots.append((current, day_end))

    # Filter slots that are long enough for the requested duration
    min_duration = timedelta(hours=duration_hours)
    valid_slots = [(s, e) for s, e in free_slots if (e - s) >= min_duration]

    date_label = target_date.strftime("%d/%m/%Y")

    if not valid_slots:
        return f"Para el {date_label} no hay disponibilidad en ese horario."

    slot_strs = [f"{s.strftime('%H:%M')}–{e.strftime('%H:%M')}" for s, e in valid_slots[:4]]
    return f"Para el {date_label} hay disponibilidad en los siguientes horarios: {', '.join(slot_strs)}."


def create_calendar_booking(
    lead: Dict[str, Any],
    date_str: str,
    duration_hours: int = 2,
) -> Optional[str]:
    """
    Create a provisional booking event in Google Calendar.
    Returns the event URL or None on failure.
    """
    service = _get_gcal_service()
    if not service or not GOOGLE_CALENDAR_ID:
        return None

    target_date = _parse_date_from_text(date_str)
    if not target_date:
        return None

    tz_offset = timezone(timedelta(hours=1))
    # Default to 10:00 if no specific time
    start_dt = target_date.replace(hour=10, minute=0, second=0, microsecond=0, tzinfo=tz_offset)
    end_dt = start_dt + timedelta(hours=duration_hours)

    name = lead.get("name", "Lead sin nombre")
    contact = lead.get("contact", "")
    space = lead.get("space_type", "espacio")
    people = lead.get("people", "?")

    event = {
        "summary": f"[PROVISIONAL] {name} — {space}",
        "description": (
            f"Lead cualificado vía WhatsApp Bot\n\n"
            f"Nombre: {name}\n"
            f"Contacto: {contact}\n"
            f"Espacio: {space}\n"
            f"Personas: {people}\n"
            f"Duración solicitada: {lead.get('duration', '?')}\n"
            f"Teléfono WhatsApp: {lead.get('phone', '?')}"
        ),
        "start": {"dateTime": start_dt.isoformat(), "timeZone": "Europe/Madrid"},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": "Europe/Madrid"},
        "colorId": "5",  # banana yellow = provisional
    }

    try:
        created = service.events().insert(calendarId=GOOGLE_CALENDAR_ID, body=event).execute()
        link = created.get("htmlLink", "")
        logger.info("[GCal] Provisional event created: %s", link)
        return link
    except Exception as e:
        logger.error("[GCal] Failed to create event: %s", e)
        return None


# ---------------------------------------------------------------------------
# Database — PostgreSQL (Railway) or SQLite (local)
# ---------------------------------------------------------------------------
DB_PATH = os.path.join(os.path.dirname(__file__), "workcenter.db")

if DATABASE_URL:
    try:
        import psycopg2
        _USE_PG = True
        logger.info("[DB] Using PostgreSQL")
    except ImportError:
        _USE_PG = False
        logger.warning("[DB] psycopg2 not installed, falling back to SQLite")
else:
    _USE_PG = False
    logger.info("[DB] Using SQLite at %s", DB_PATH)


@contextmanager
def _get_conn() -> Generator:
    if _USE_PG:
        conn = psycopg2.connect(DATABASE_URL)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _ph() -> str:
    return "%s" if _USE_PG else "?"


def _conflict_ignore() -> str:
    return "ON CONFLICT DO NOTHING" if _USE_PG else "ON CONFLICT(phone) DO NOTHING"


def init_db() -> None:
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                phone       TEXT PRIMARY KEY,
                name        TEXT,
                space_type  TEXT,
                people      TEXT,
                duration    TEXT,
                start_date  TEXT,
                contact     TEXT,
                created_at  TEXT,
                updated_at  TEXT
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS conversation_history (
                id         %s PRIMARY KEY %s,
                phone      TEXT NOT NULL,
                role       TEXT NOT NULL,
                content    TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""" % (
            "SERIAL" if _USE_PG else "INTEGER",
            "" if _USE_PG else "AUTOINCREMENT"
        ))
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_conv_phone ON conversation_history(phone, id)"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS handoff_sessions (
                phone      TEXT PRIMARY KEY,
                started_at TEXT NOT NULL
            )""")


# --- Leads ---

def upsert_lead(phone: str, **kwargs: Any) -> None:
    now = datetime.utcnow().isoformat()
    ph = _ph()
    allowed = ["name", "space_type", "people", "duration", "start_date", "contact"]
    updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(f"SELECT 1 FROM leads WHERE phone={ph}", (phone,))
        if cur.fetchone():
            if updates:
                set_clause = ", ".join(f"{k}=COALESCE({ph}, {k})" for k in updates)
                cur.execute(
                    f"UPDATE leads SET {set_clause}, updated_at={ph} WHERE phone={ph}",
                    (*updates.values(), now, phone),
                )
        else:
            cur.execute(
                f"INSERT INTO leads (phone, created_at, updated_at) VALUES ({ph},{ph},{ph}) {_conflict_ignore()}",
                (phone, now, now),
            )
            if updates:
                set_clause = ", ".join(f"{k}=COALESCE({ph}, {k})" for k in updates)
                cur.execute(
                    f"UPDATE leads SET {set_clause}, updated_at={ph} WHERE phone={ph}",
                    (*updates.values(), now, phone),
                )


def get_lead(phone: str) -> Dict[str, Any]:
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(
            f"SELECT phone, name, space_type, people, duration, start_date, contact FROM leads WHERE phone={ph}",
            (phone,),
        )
        row = cur.fetchone()
    if not row:
        return {}
    keys = ["phone", "name", "space_type", "people", "duration", "start_date", "contact"]
    return dict(zip(keys, row))


def delete_lead(phone: str) -> None:
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(f"DELETE FROM leads WHERE phone={ph}", (phone,))
        cur.execute(f"DELETE FROM conversation_history WHERE phone={ph}", (phone,))


# --- Conversation history ---

MAX_HISTORY = 20


def append_history(phone: str, role: str, content: str) -> None:
    content = (content or "").strip()
    if not content:
        return
    now = datetime.utcnow().isoformat()
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(
            f"INSERT INTO conversation_history (phone, role, content, created_at) VALUES ({ph},{ph},{ph},{ph})",
            (phone, role, content, now),
        )


def fetch_history(phone: str, limit: int = MAX_HISTORY) -> List[Tuple[str, str]]:
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(
            f"SELECT role, content FROM conversation_history WHERE phone={ph} ORDER BY id DESC LIMIT {ph}",
            (phone, limit),
        )
        rows = cur.fetchall()
    return list(reversed([(r[0], r[1]) for r in rows]))


# --- Handoff sessions ---

def create_handoff(phone: str) -> None:
    now = datetime.utcnow().isoformat()
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(
            f"INSERT INTO handoff_sessions (phone, started_at) VALUES ({ph},{ph}) {_conflict_ignore()}",
            (phone, now),
        )


def get_handoff(phone: str) -> bool:
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(f"SELECT 1 FROM handoff_sessions WHERE phone={ph}", (phone,))
        return cur.fetchone() is not None


def clear_handoff(phone: str) -> None:
    ph = _ph()
    with _get_conn() as con:
        cur = con.cursor()
        cur.execute(f"DELETE FROM handoff_sessions WHERE phone={ph}", (phone,))


# ---------------------------------------------------------------------------
# AI
# ---------------------------------------------------------------------------
def _build_system_prompt() -> str:
    """Build the system prompt dynamically, injecting today's date so the AI uses the correct year."""
    today_date = datetime.now().strftime('%d/%m/%Y')
    date_line = f"Fecha de hoy: {today_date} — usa siempre el año correcto cuando menciones o devuelvas fechas.\n\n"
    body = """Eres el asistente virtual de Workcenter Salamanca, un centro de negocios premium con más de 1.000 m² en dos ubicaciones en Salamanca.

## SERVICIOS Y TARIFAS (sin IVA)

### Oficinas privadas
- Desde 150 €/mes (amuebladas, desde 14-16 m²)
- Incluye: 8 horas/mes de sala de reuniones, WiFi, limpieza diaria, seguridad 24h, aire acondicionado

### Acceso flexible (coworking / oficina por horas)
- 2 horas: 20 € | 3 horas: 30 € | Media jornada (4h): 40 € | Día completo: 50 € | Semana: 90 €

### Salas de reuniones (hasta 14 personas, proyector/pizarra interactiva)
- 2 horas: 25 € | 3 horas: 30 € | Media jornada (4h): 40 € | Día completo: 70 €

### Oficina virtual
- Desde 40 €/mes (dirección fiscal/social + gestión de correspondencia)

### Servicios incluidos en todos los espacios
- WiFi de alta velocidad y cable ethernet
- Aire acondicionado y calefacción
- Limpieza y mantenimiento diario
- Seguridad 24h y videovigilancia
- Zonas de descanso

## UBICACIONES
1. **Polígono** — C/ Cañón de Río Lobos 35, Polígono Industrial El Montalvo II, 37008 Salamanca
2. **Centro ciudad** — C/ Azafranal 17/19, entreplanta (a 50m de Plaza Mayor), 37001 Salamanca

## HORARIO
Lunes a domingo, 8:00 a 22:00h

## CONTACTO
- Teléfono: +34 665 901 303 / +34 923 20 21 06
- Web: workcentersalamanca.com

---

## TU MISIÓN
Cualifica al cliente de forma natural y conversacional recogiendo:
1. Tipo de espacio (oficina privada, coworking, sala de reuniones, oficina virtual)
2. Número de personas
3. Duración (horas, días, mensual, largo plazo)
4. Fecha de inicio aproximada
5. Nombre de contacto
6. Teléfono o email

Puedes responder preguntas sobre precios, ubicaciones y servicios usando la información de arriba.
Habla siempre en español, de forma amable y profesional.
Cuando tengas toda la información clave, ofrece conectar con el equipo para confirmar disponibilidad.
Mantén respuestas cortas (máximo 3-4 frases) para que sea cómodo en WhatsApp.

Si el usuario pregunta por una SALA DE REUNIONES o SALA DE JUNTAS y recibes información de disponibilidad en el bloque [DISPONIBILIDAD], úsala para informar al cliente de forma natural y precisa.
Para oficinas privadas, coworking y oficina virtual, NO menciones disponibilidad en tiempo real — simplemente recoge la información y ofrece conectar con el equipo.

Al final de CADA respuesta incluye este bloque JSON con los slots detectados:
<slots>{"space_type": null, "people": null, "duration": null, "start_date": null, "name": null, "contact": null}</slots>
Solo rellena los valores que el usuario haya mencionado. Usa null para los desconocidos."""
    return date_line + body

_ai_cooldown_until: float = 0.0


def ai_reply(phone: str, user_msg: str, availability_hint: str = "") -> Tuple[str, Dict[str, Any]]:
    global _ai_cooldown_until
    if time.time() < _ai_cooldown_until:
        return ("Lo siento, el asistente no está disponible ahora mismo. Por favor, escribe en unos minutos.", {})

    history = fetch_history(phone)
    messages = [{"role": "system", "content": _build_system_prompt()}]
    for role, content in history:
        messages.append({"role": role, "content": content})

    # Inject real-time availability as a system note, if available
    user_content = user_msg
    if availability_hint:
        user_content = f"{user_msg}\n\n[DISPONIBILIDAD DEL CALENDARIO]: {availability_hint}"

    messages.append({"role": "user", "content": user_content})

    try:
        response = openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,  # type: ignore[arg-type]
            max_tokens=300,
            temperature=0.7,
        )
        text = (response.choices[0].message.content or "").strip()
        return parse_slots(text)
    except Exception as e:
        err = str(e).lower()
        if "insufficient_quota" in err or "quota" in err:
            _ai_cooldown_until = time.time() + 15 * 60
            logger.warning("[AI] Quota exhausted — cooldown 15 min")
        elif "429" in err or "rate" in err:
            _ai_cooldown_until = time.time() + 60
            logger.warning("[AI] Rate limited — cooldown 60 s")
        else:
            logger.error("[AI] Error: %s", e)
        return ("Lo siento, el asistente no está disponible ahora mismo.", {})


def parse_slots(text: str) -> Tuple[str, Dict[str, Any]]:
    """Extract <slots>{...}</slots> from AI response and return (clean_text, slots_dict)."""
    slots: Dict[str, Any] = {}
    match = re.search(r"<slots>(.*?)</slots>", text, re.DOTALL)
    if match:
        try:
            slots = json.loads(match.group(1))
            slots = {k: v for k, v in slots.items() if v is not None}
        except json.JSONDecodeError:
            pass
        text = text[:match.start()].strip()
    return text, slots


# ---------------------------------------------------------------------------
# Twilio helpers
# ---------------------------------------------------------------------------

def send_whatsapp(to: str, body: str) -> None:
    """Send a WhatsApp message via Twilio."""
    try:
        twilio_client.messages.create(
            from_=TWILIO_WHATSAPP_NUMBER,
            to=to,
            body=body,
        )
    except Exception as e:
        logger.error("[Twilio] Failed to send to %s: %s", to, e)


def notify_admin(msg: str) -> None:
    """Send a notification to the admin WhatsApp."""
    if ADMIN_WHATSAPP:
        send_whatsapp(ADMIN_WHATSAPP, msg)


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------

@app.route("/webhook", methods=["POST"])
def webhook():
    incoming = request.form.get("Body", "").strip()
    sender = request.form.get("From", "")  # e.g. whatsapp:+34600000000
    phone = sender.replace("whatsapp:", "")

    logger.info("[MSG] From %s: %s", phone, incoming)

    resp = MessagingResponse()

    if not incoming:
        return str(resp)

    # --- Handoff active: forward to admin ---
    if get_handoff(phone):
        if incoming.lower() in ["/bot", "bot", "cancelar"]:
            clear_handoff(phone)
            resp.message("De acuerdo, vuelvo a atenderte yo. ¿En qué más puedo ayudarte?")
        else:
            if ADMIN_WHATSAPP:
                lead = get_lead(phone)
                name = lead.get("name") or phone
                notify_admin(f"💬 Mensaje de {name} ({phone}):\n{incoming}")
            resp.message("Tu mensaje ha sido enviado al equipo. Te responderán en breve. ✅")
        return str(resp)

    # --- Commands ---
    if incoming.lower() in ["/start", "hola", "hi", "hello", "buenas", "buenos días", "buenas tardes"]:
        upsert_lead(phone)
        reply = "¡Hola! Soy el asistente virtual de Workcenter Salamanca 👋\n¿En qué puedo ayudarte? Cuéntame qué tipo de espacio necesitas."
        append_history(phone, "user", incoming)
        append_history(phone, "assistant", reply)
        resp.message(reply)
        return str(resp)

    if incoming.lower() == "/humano":
        create_handoff(phone)
        lead = get_lead(phone)
        name = lead.get("name") or phone
        notify_admin(
            f"🔔 *Solicitud de atención humana*\n"
            f"📱 {phone}\n"
            f"👤 {name}\n"
            f"🏢 Espacio: {lead.get('space_type', 'no indicado')}\n"
            f"👥 Personas: {lead.get('people', 'no indicado')}\n"
            f"📅 Duración: {lead.get('duration', 'no indicado')}"
        )
        resp.message(f"Perfecto, te conecto con {TEAM_NAME} ahora mismo. Te responderán en breve. 🙌\n\nEscribe 'bot' si quieres volver al asistente.")
        return str(resp)

    if incoming.lower() == "/delete":
        delete_lead(phone)
        resp.message("Tus datos han sido eliminados. ¡Hasta pronto!")
        return str(resp)

    # --- AI conversation ---
    upsert_lead(phone)
    append_history(phone, "user", incoming)

    # ------------------------------------------------------------------
    # Google Calendar: check availability if a start_date is already
    # known OR freshly detected in this message
    # ------------------------------------------------------------------
    current_lead = get_lead(phone)
    availability_hint = ""

    # Peek at slots — include recent history so corrections/clarifications work
    history = fetch_history(phone)
    peek_messages = [{"role": "system", "content": _build_system_prompt()}]
    for role, content in history[-4:]:  # last 4 turns for context
        peek_messages.append({"role": role, "content": content})
    peek_messages.append({"role": "user", "content": incoming})

    _peek_text, _peek_slots = parse_slots(
        (openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=peek_messages,
            max_tokens=100,
            temperature=0,
        ).choices[0].message.content or "")
    )
    # Date: prefer fresh peek, fall back to lead
    detected_date = _peek_slots.get("start_date") or current_lead.get("start_date")
    # Space type: prefer lead (sticky across messages), then fresh peek
    detected_space = (current_lead.get("space_type") or _peek_slots.get("space_type") or "").lower()


    # Calendar check ONLY for meeting rooms (sala de reuniones / sala de juntas)
    is_meeting_room = "sala" in detected_space or "reuni" in detected_space or "junta" in detected_space
    # Sheets check for everything else (oficina, coworking, virtual)
    is_office_type  = detected_space and not is_meeting_room

    if detected_date and GOOGLE_CALENDAR_ID and is_meeting_room:
        # Determine duration hint from slots
        dur_str = _peek_slots.get("duration") or current_lead.get("duration") or ""
        dur_hours = 1 if "hora" in dur_str else 4 if "jornada" in dur_str else 2
        availability_hint = check_availability(detected_date, duration_hours=dur_hours)
        if availability_hint:
            logger.info("[GCal] Availability for %s: %s", detected_date, availability_hint)

    elif is_office_type and GOOGLE_SHEET_ID:
        sheet_info = get_office_availability()
        if sheet_info:
            availability_hint = sheet_info
            logger.info("[Sheets] Office availability injected for %s", detected_space)


    reply_text, slots = ai_reply(phone, incoming, availability_hint=availability_hint)

    # Save detected slots
    if slots:
        upsert_lead(phone, **slots)
        logger.info("[SLOTS] %s → %s", phone, slots)

    append_history(phone, "assistant", reply_text)

    # Check if all key slots are filled → offer handoff
    lead = get_lead(phone)
    key_slots = ["space_type", "people", "name", "contact"]
    all_filled = all(lead.get(s) for s in key_slots)

    if all_filled and not get_handoff(phone):
        reply_text += f"\n\n¿Quieres que te contacte directamente {TEAM_NAME} para confirmar disponibilidad y precio? Responde *sí* o escribe */humano*."

    resp.message(reply_text)

    # Auto-handoff if user confirms
    _msg_low = incoming.lower()
    _confirmed = (
        any(w in _msg_low for w in [
            "sí", "si", "yes", "claro", "vale", "adelante",
            "ok", "perfecto", "genial", "vamos", "de acuerdo", "correcto",
            "bueno", "dale",
        ])
        or "confirm" in _msg_low  # confirmo, confirma, confirmar, confirmado…
    )
    if all_filled and _confirmed:
        create_handoff(phone)
        lead = get_lead(phone)

        # 📅 Create provisional calendar event if we have a date
        booking_link = ""
        if lead.get("start_date") and GOOGLE_CALENDAR_ID:
            dur_str = lead.get("duration", "")
            dur_hours = 1 if "hora" in dur_str else 4 if "jornada" in dur_str else 2
            lead["phone"] = phone
            link = create_calendar_booking(lead, lead["start_date"], duration_hours=dur_hours)
            if link:
                booking_link = f"\n📅 Evento provisional creado: {link}"

        notify_admin(
            f"🔔 *Nuevo lead cualificado*\n"
            f"📱 {phone}\n"
            f"👤 {lead.get('name', 'N/A')}\n"
            f"🏢 Espacio: {lead.get('space_type', 'N/A')}\n"
            f"👥 Personas: {lead.get('people', 'N/A')}\n"
            f"📅 Duración: {lead.get('duration', 'N/A')}\n"
            f"🗓 Inicio: {lead.get('start_date', 'N/A')}\n"
            f"📞 Contacto: {lead.get('contact', 'N/A')}"
            + booking_link
        )

    return str(resp)


@app.route("/health", methods=["GET"])
def health():
    gcal_ok = _get_gcal_service() is not None
    return {
        "status": "ok",
        "bot": "Workcenter WhatsApp Bot",
        "google_calendar": "connected" if gcal_ok else "not configured",
    }, 200


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# Ensure DB tables exist (runs on import for Gunicorn too)
init_db()

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    logger.info("✅ Workcenter WhatsApp Bot starting on port %d", port)
    app.run(host="0.0.0.0", port=port, debug=False)
