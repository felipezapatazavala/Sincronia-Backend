import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote, urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken

from security import _b64url_decode, _b64url_encode
from web_store import WebStore, normalize_iso, parse_iso_timestamp

logger = logging.getLogger("sincronia.calendar")

GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
# Least-privilege B1: gestiona únicamente el calendario dedicado creado por Sincronía
# y mantiene acceso estricto de solo lectura sobre la lista y eventos personales para detectar topes.
GOOGLE_CALENDAR_SCOPES = (
    "openid email "
    "https://www.googleapis.com/auth/calendar.app.created "
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly "
    "https://www.googleapis.com/auth/calendar.events.readonly"
)


class GoogleCalendarApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


class GoogleCalendarReconnectRequiredError(GoogleCalendarApiError):
    """Error OAuth cuando Google revocó o expiró el refresh token."""


_RECONNECT_ERROR_MARKERS = (
    "reconecta",
    "invalid_grant",
    "http 400",
    "http 401",
    "expir",
    "revocad",
)


def is_google_reconnect_error(error_msg: Optional[str]) -> bool:
    """Indica si el último error de Google Calendar requiere reautorizar OAuth."""
    low = (error_msg or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in _RECONNECT_ERROR_MARKERS)

PRIVACY_MODES = ("detailed", "initials", "private")

_SYNC_LOCKS: dict[str, asyncio.Lock] = {}


def _get_user_sync_lock(user_id: str) -> asyncio.Lock:
    lock = _SYNC_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[user_id] = lock
    return lock


def _state_signing_secret() -> str:
    return (
        os.getenv("JWT_SECRET_KEY", "").strip()
        or os.getenv("WEB_JWT_SECRET", "").strip()
        or os.getenv("APP_HANDSHAKE_SECRET", "").strip()
        or "sincronia-calendar-oauth-state-dev-secret"
    )


def _get_fernet() -> Fernet:
    raw_explicit = os.getenv("CALENDAR_TOKEN_ENCRYPTION_KEY", "").strip()
    if raw_explicit:
        try:
            return Fernet(raw_explicit.encode("utf-8"))
        except Exception:
            digest = hashlib.sha256(f"explicit:{raw_explicit}".encode("utf-8")).digest()
            return Fernet(base64.urlsafe_b64encode(digest))
    seed = f"sincronia-calendar-oauth-v1:{_state_signing_secret()}".encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plain: str) -> str:
    clean = (plain or "").strip()
    if not clean:
        return ""
    return _get_fernet().encrypt(clean.encode("utf-8")).decode("ascii")


def decrypt_secret(cipher: str) -> str:
    clean = (cipher or "").strip()
    if not clean:
        return ""
    try:
        return _get_fernet().decrypt(clean.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def sign_google_oauth_state(user_id: str, platform: str = "web", ttl_seconds: int = 900) -> str:
    plt = platform if platform in {"web", "ios", "android"} else "web"
    payload = {
        "uid": user_id,
        "plt": plt,
        "exp": int(time.time()) + ttl_seconds,
        "n": secrets.token_hex(8),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = _b64url_encode(raw)
    sig = hmac.new(_state_signing_secret().encode("utf-8"), b64.encode("ascii"), hashlib.sha256).digest()
    return f"{b64}.{_b64url_encode(sig)}"


def verify_google_oauth_state(state: str, now_ts: Optional[float] = None) -> dict[str, Any]:
    parts = (state or "").strip().split(".")
    if len(parts) != 2:
        raise ValueError("State OAuth inválido.")
    b64, sig_b64 = parts
    expected_sig = hmac.new(_state_signing_secret().encode("utf-8"), b64.encode("ascii"), hashlib.sha256).digest()
    provided_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise ValueError("Firma de state OAuth inválida.")
    payload = json.loads(_b64url_decode(b64).decode("utf-8"))
    now = now_ts if now_ts is not None else time.time()
    if float(payload.get("exp") or 0) <= now or not payload.get("uid"):
        raise ValueError("La solicitud de conexión con Google expiró. Intenta nuevamente.")
    return payload


def _to_initials(full_name: str) -> str:
    tokens = [t.strip() for t in (full_name or "").split() if t.strip()]
    if not tokens:
        return "Paciente"
    return " ".join(f"{t[0].upper()}." for t in tokens[:4])


def format_calendar_event_details(
    entity_type: str,
    item: dict[str, Any],
    privacy_mode: str,
    prof: dict[str, Any],
) -> dict[str, str]:
    mode = privacy_mode if privacy_mode in PRIVACY_MODES else "detailed"
    prof_name = str(prof.get("nombre") or "").strip()

    if entity_type == "block":
        motivo = str(item.get("motivo") or "Espacio no disponible").strip()
        nota = str(item.get("nota") or "").strip()
        if mode == "private":
            summary = "Espacio no disponible — Sincronía"
            description = "Bloqueo horario registrado en Sincronía."
        else:
            summary = f"Bloqueado — {motivo}"
            description = nota or "Espacio no disponible (Sincronía)."
        return {
            "summary": summary[:180],
            "description": description[:1500],
            "location": "",
        }

    nombre_pac = str(item.get("nombrePaciente") or "Paciente").strip()
    modalidad = str(item.get("modalidad") or "Presencial").strip()
    is_online = modalidad.lower() == "online"
    link = str(item.get("linkReunion") or prof.get("linkReunionVirtual") or "").strip()
    direccion = str(prof.get("direccionConsulta") or "").strip()
    notas = str(item.get("notas") or "").strip()

    if mode == "detailed":
        summary = f"Sesión — {nombre_pac} ({modalidad})"
        desc_lines = [f"Modalidad: {modalidad}"]
        if is_online and link:
            desc_lines.append(f"Enlace videollamada: {link}")
        elif not is_online and direccion:
            desc_lines.append(f"Dirección: {direccion}")
        if notas:
            desc_lines.append(f"Notas: {notas}")
        if prof_name:
            desc_lines.append(f"Profesional: {prof_name}")
        desc_lines.append("Sincronizado desde Sincronía Agenda Clínica")
        location = link if (is_online and link) else (direccion if not is_online else "")
    elif mode == "initials":
        iniciales = _to_initials(nombre_pac)
        summary = f"Sesión — {iniciales} ({modalidad})"
        desc_lines = [f"Modalidad: {modalidad}"]
        if is_online and link:
            desc_lines.append(f"Enlace videollamada: {link}")
        elif not is_online and direccion:
            desc_lines.append(f"Dirección: {direccion}")
        desc_lines.append("Sincronizado desde Sincronía (modo discreto)")
        location = link if (is_online and link) else (direccion if not is_online else "")
    else:
        summary = "Sesión clínica — Sincronía"
        desc_lines = ["Horario ocupado registrado en Sincronía."]
        location = ""

    return {
        "summary": summary[:180],
        "description": "\n".join(desc_lines)[:1500],
        "location": location[:300],
    }


def _ics_escape(value: str) -> str:
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _ics_fold_line(line: str) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    chunks: list[str] = []
    pos = 0
    limit = 75
    while pos < len(raw):
        end = min(pos + limit, len(raw))
        while end > pos and (raw[end - 1] & 0xC0) == 0x80 and end < len(raw):
            end -= 1
        while end < len(raw) and (raw[end] & 0xC0) == 0x80:
            end -= 1
        if end <= pos:
            end = min(pos + limit, len(raw))
        chunk = raw[pos:end].decode("utf-8", errors="ignore")
        chunks.append(chunk if not chunks else f" {chunk}")
        pos = end
        limit = 74
    return "\r\n".join(chunks)


def _format_ics_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _appointment_to_ics_vevent(
    cita: dict[str, Any],
    prof: dict[str, Any],
    privacy_mode: str,
    dtstamp: str,
) -> list[str]:
    start_ts = parse_iso_timestamp(cita.get("fecha"))
    dur_min = max(15, int(cita.get("duracion") or 60))
    end_ts = start_ts + dur_min * 60
    details = format_calendar_event_details("appointment", cita, privacy_mode, prof)
    uid = f"cita-{str(cita['id']).upper()}@appsincronia.cl"
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{dtstamp}",
        f"DTSTART:{_format_ics_utc(start_ts)}",
        f"DTEND:{_format_ics_utc(end_ts)}",
        f"SUMMARY:{_ics_escape(details['summary'])}",
        f"DESCRIPTION:{_ics_escape(details['description'])}",
        "STATUS:CONFIRMED",
        "TRANSP:OPAQUE",
    ]
    if details["location"]:
        lines.append(f"LOCATION:{_ics_escape(details['location'])}")
    lines.append("END:VEVENT")
    return lines


def _block_to_ics_vevent(
    block: dict[str, Any],
    prof: dict[str, Any],
    privacy_mode: str,
    dtstamp: str,
) -> list[str]:
    start_ts = parse_iso_timestamp(block.get("fechaInicio"))
    dur_min = max(15, int(block.get("duracionMinutos") or 60))
    end_ts = start_ts + dur_min * 60
    details = format_calendar_event_details("block", block, privacy_mode, prof)
    uid = f"bloqueo-{str(block['id']).upper()}@appsincronia.cl"
    return [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{dtstamp}",
        f"DTSTART:{_format_ics_utc(start_ts)}",
        f"DTEND:{_format_ics_utc(end_ts)}",
        f"SUMMARY:{_ics_escape(details['summary'])}",
        f"DESCRIPTION:{_ics_escape(details['description'])}",
        "STATUS:CONFIRMED",
        "TRANSP:OPAQUE",
        "END:VEVENT",
    ]


def build_ics_feed(
    *,
    prof: dict[str, Any],
    appointments: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    privacy_mode: str = "detailed",
    include_blocks: bool = True,
    calendar_name: str = "Sincronía Agenda",
) -> str:
    dtstamp = _format_ics_utc(time.time())
    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Sincronia Salud//Agenda Clinica 2.0//ES",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(calendar_name)}",
        "X-WR-TIMEZONE:America/Santiago",
        "REFRESH-INTERVAL;VALUE=DURATION:PT15M",
        "X-PUBLISHED-TTL:PT15M",
    ]

    for cita in appointments:
        if str(cita.get("estado") or "Agendada") == "Cancelada":
            continue
        lines.extend(_appointment_to_ics_vevent(cita, prof, privacy_mode, dtstamp))

    if include_blocks:
        for blk in blocks:
            lines.extend(_block_to_ics_vevent(blk, prof, privacy_mode, dtstamp))

    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold_line(ln) for ln in lines) + "\r\n"


def build_single_appointment_ics(
    *,
    prof: dict[str, Any],
    appointment: dict[str, Any],
    privacy_mode: str = "detailed",
) -> str:
    dtstamp = _format_ics_utc(time.time())
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Sincronia Salud//Agenda Clinica 2.0//ES",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-TIMEZONE:America/Santiago",
        *_appointment_to_ics_vevent(appointment, prof, privacy_mode, dtstamp),
        "END:VCALENDAR",
    ]
    return "\r\n".join(_ics_fold_line(ln) for ln in lines) + "\r\n"


def build_google_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    login_hint: str = "",
) -> str:
    params: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_CALENDAR_SCOPES,
        "access_type": "offline",
        "prompt": "consent select_account",
        "include_granted_scopes": "false",
        "state": state,
    }
    if login_hint.strip():
        params["login_hint"] = login_hint.strip()
    return f"{GOOGLE_OAUTH_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(
    *,
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            GOOGLE_OAUTH_TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if resp.status_code != 200:
        raise RuntimeError(f"Google OAuth rechazó el intercambio de código (HTTP {resp.status_code}).")
    data = resp.json()
    if not data.get("access_token"):
        raise RuntimeError("Google OAuth no devolvió access_token.")
    return data


async def refresh_google_access_token(
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            GOOGLE_OAUTH_TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
            },
        )
    if resp.status_code != 200:
        err_code = ""
        try:
            err_code = str((resp.json() or {}).get("error") or "").strip().lower()
        except Exception:
            err_code = ""
        if resp.status_code in (400, 401) or err_code == "invalid_grant":
            raise GoogleCalendarReconnectRequiredError(
                f"La sesión con Google Calendar expiró o fue revocada (HTTP {resp.status_code}). Reconecta tu cuenta desde Mi Consulta (tus eventos vinculados se conservarán).",
                status_code=resp.status_code,
            )
        raise GoogleCalendarApiError(
            f"No se pudo renovar el acceso a Google Calendar (HTTP {resp.status_code}). Reconecta tu cuenta.",
            status_code=resp.status_code,
        )
    data = resp.json()
    if not data.get("access_token"):
        raise RuntimeError("Google OAuth no devolvió un nuevo access_token.")
    return data


async def ensure_valid_google_access_token(web_store: WebStore, user_id: str) -> tuple[str, dict[str, Any]]:
    settings = web_store.get_calendar_settings(user_id)
    if not settings["googleConnected"]:
        raise RuntimeError("Google Calendar no está conectado.")

    now = time.time()
    access_token = decrypt_secret(settings["googleAccessTokenEnc"])
    expires_at = settings.get("googleTokenExpiresAt") or 0.0
    if access_token and expires_at > now + 90:
        return access_token, settings

    refresh_token = decrypt_secret(settings["googleRefreshTokenEnc"])
    client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    if not refresh_token or not client_id or not client_secret:
        if access_token and expires_at > now + 10:
            return access_token, settings
        if not refresh_token:
            raise GoogleCalendarReconnectRequiredError(
                "La sesión con Google Calendar expiró (sin token de renovación). Reconecta tu cuenta desde Mi Consulta."
            )
        raise RuntimeError("Faltan credenciales OAuth de Google Calendar en el servidor.")

    token_data = await refresh_google_access_token(
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
    )
    new_access = str(token_data["access_token"])
    new_exp = now + float(token_data.get("expires_in") or 3600)
    new_refresh = str(token_data.get("refresh_token") or "").strip()
    web_store.update_google_calendar_tokens(
        user_id,
        access_token_enc=encrypt_secret(new_access),
        token_expires_at=new_exp,
        refresh_token_enc=encrypt_secret(new_refresh) if new_refresh else None,
    )
    return new_access, web_store.get_calendar_settings(user_id)


async def fetch_google_user_email(access_token: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            return str(resp.json().get("email") or "").strip()
    except Exception:
        pass
    return ""


async def list_google_calendars(access_token: str) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{GOOGLE_CALENDAR_API_BASE}/users/me/calendarList",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if resp.status_code != 200:
        raise RuntimeError(f"No se pudo obtener la lista de calendarios de Google (HTTP {resp.status_code}).")
    items = resp.json().get("items") or []
    calendars: list[dict[str, Any]] = []
    for item in items:
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        calendars.append(
            {
                "id": cid,
                "summary": str(item.get("summary") or cid),
                "description": str(item.get("description") or ""),
                "primary": bool(item.get("primary")),
                "accessRole": str(item.get("accessRole") or "reader"),
                "selected": bool(item.get("selected", True)),
                "backgroundColor": str(item.get("backgroundColor") or ""),
            }
        )
    return calendars


async def ensure_sincronia_google_calendar(access_token: str, *, force_create: bool = False) -> tuple[str, str]:
    """Busca o crea un calendario secundario dedicado 'Sincronía' propiedad de la app."""
    if not force_create:
        try:
            cals = await list_google_calendars(access_token)
            sincronia_candidates = [
                c
                for c in cals
                if c["summary"].strip().lower() in {"sincronía", "sincronia"}
                and c["accessRole"] in {"owner", "writer"}
            ]
            # Preferir calendario creado explícitamente por Sincronía si existe descripción coincidente
            for c in sincronia_candidates:
                if "agenda clínica sincronizada" in str(c.get("description") or "").lower():
                    return c["id"], c["summary"]
            if sincronia_candidates:
                c = sincronia_candidates[0]
                return c["id"], c["summary"]
        except Exception as exc:
            logger.warning("No se pudo inspeccionar calendarList antes de crear Sincronía (%s).", exc)

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{GOOGLE_CALENDAR_API_BASE}/calendars",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={
                "summary": "Sincronía",
                "description": "Agenda clínica sincronizada automáticamente desde Sincronía",
                "timeZone": "America/Santiago",
            },
        )
    if resp.status_code in (200, 201):
        created = resp.json()
        cid = str(created.get("id") or "").strip()
        if cid:
            return cid, str(created.get("summary") or "Sincronía")
    raise GoogleCalendarApiError(
        f"No se pudo crear el calendario dedicado 'Sincronía' en Google Calendar (HTTP {resp.status_code}).",
        status_code=resp.status_code,
    )


def _compute_entity_sync_hash(
    entity_type: str,
    item: dict[str, Any],
    privacy_mode: str,
    prof: dict[str, Any],
    calendar_id: str,
) -> str:
    details = format_calendar_event_details(entity_type, item, privacy_mode, prof)
    if entity_type == "block":
        payload = {
            "cal": calendar_id,
            "start": normalize_iso(item.get("fechaInicio")),
            "dur": max(15, int(item.get("duracionMinutos") or 60)),
            **details,
        }
    else:
        payload = {
            "cal": calendar_id,
            "start": normalize_iso(item.get("fecha")),
            "dur": max(15, int(item.get("duracion") or 60)),
            **details,
        }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _build_google_event_body(
    entity_type: str,
    entity_id: str,
    item: dict[str, Any],
    privacy_mode: str,
    prof: dict[str, Any],
) -> dict[str, Any]:
    details = format_calendar_event_details(entity_type, item, privacy_mode, prof)
    if entity_type == "block":
        start_ts = parse_iso_timestamp(item.get("fechaInicio"))
        dur_min = max(15, int(item.get("duracionMinutos") or 60))
    else:
        start_ts = parse_iso_timestamp(item.get("fecha"))
        dur_min = max(15, int(item.get("duracion") or 60))
    start_iso = datetime.fromtimestamp(start_ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    end_iso = datetime.fromtimestamp(start_ts + dur_min * 60, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    body: dict[str, Any] = {
        "summary": details["summary"],
        "description": details["description"],
        "start": {"dateTime": start_iso, "timeZone": "America/Santiago"},
        "end": {"dateTime": end_iso, "timeZone": "America/Santiago"},
        "extendedProperties": {
            "private": {
                "sincroniaEntityType": entity_type,
                "sincroniaEntityId": entity_id.upper(),
            }
        },
    }
    if details["location"]:
        body["location"] = details["location"]
    else:
        body["location"] = ""
    return body


async def _delete_google_event(client: httpx.AsyncClient, access_token: str, calendar_id: str, external_event_id: str) -> None:
    resp = await client.delete(
        f"{GOOGLE_CALENDAR_API_BASE}/calendars/{quote(calendar_id, safe='')}/events/{quote(external_event_id, safe='')}",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if resp.status_code not in (200, 204, 404, 410):
        raise GoogleCalendarApiError(
            f"Error al eliminar evento en Google Calendar (HTTP {resp.status_code}).",
            status_code=resp.status_code,
        )


async def _upsert_google_event(
    client: httpx.AsyncClient,
    access_token: str,
    calendar_id: str,
    existing_event_id: Optional[str],
    body: dict[str, Any],
) -> str:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    cal_q = quote(calendar_id, safe="")
    if existing_event_id:
        resp = await client.patch(
            f"{GOOGLE_CALENDAR_API_BASE}/calendars/{cal_q}/events/{quote(existing_event_id, safe='')}",
            headers=headers,
            json=body,
        )
        if resp.status_code in (200, 201):
            return str(resp.json().get("id") or existing_event_id)
        if resp.status_code not in (404, 410):
            raise GoogleCalendarApiError(
                f"Error al actualizar evento en Google Calendar (HTTP {resp.status_code}).",
                status_code=resp.status_code,
            )

    resp = await client.post(
        f"{GOOGLE_CALENDAR_API_BASE}/calendars/{cal_q}/events",
        headers=headers,
        json=body,
    )
    if resp.status_code not in (200, 201):
        raise GoogleCalendarApiError(
            f"Error al crear evento en Google Calendar (HTTP {resp.status_code}).",
            status_code=resp.status_code,
        )
    eid = str(resp.json().get("id") or "").strip()
    if not eid:
        raise RuntimeError("Google Calendar no devolvió ID del evento creado.")
    return eid


def _parse_google_event_times(raw_ev: dict[str, Any]) -> Optional[tuple[str, str, bool]]:
    start_obj = raw_ev.get("start") or {}
    end_obj = raw_ev.get("end") or {}
    if start_obj.get("dateTime") and end_obj.get("dateTime"):
        return normalize_iso(start_obj["dateTime"]), normalize_iso(end_obj["dateTime"]), False
    if start_obj.get("date"):
        start_d = str(start_obj["date"]).strip()
        end_d = str(end_obj.get("date") or start_d).strip()
        return f"{start_d}T00:00:00", f"{end_d}T00:00:00", True
    return None


async def sync_user_google_calendar(
    web_store: WebStore,
    user_id: str,
    *,
    force_full: bool = False,
    skip_if_reconnect_required: bool = False,
) -> dict[str, Any]:
    """Sincroniza citas/bloqueos hacia Google Calendar e importa eventos ocupados externos (si 2-vías está activo)."""
    lock = _get_user_sync_lock(user_id)
    async with lock:
        settings = web_store.get_calendar_settings(user_id)
        if not settings["googleConnected"]:
            return {"ok": False, "skipped": True, "reason": "Google Calendar no conectado"}
        if (
            skip_if_reconnect_required
            and not force_full
            and is_google_reconnect_error(settings.get("googleLastError"))
        ):
            return {
                "ok": False,
                "skipped": True,
                "reconnectRequired": True,
                "reason": settings.get("googleLastError") or "Google Calendar requiere reconexión.",
            }

        pushed = 0
        deleted = 0
        pulled = 0
        try:
            access_token, settings = await ensure_valid_google_access_token(web_store, user_id)
            target_cal_id = (settings["googleCalendarId"] or "").strip()
            if not target_cal_id or target_cal_id == "primary":
                target_cal_id, new_cal_name = await ensure_sincronia_google_calendar(access_token, force_create=True)
                settings = web_store.update_calendar_settings(
                    user_id,
                    google_calendar_id=target_cal_id,
                    google_calendar_name=new_cal_name,
                )
            privacy_mode = settings["privacyMode"]
            include_blocks = settings["includeBlocks"]
            prof = web_store.get_profile(user_id)["profesional"]

            appointments = web_store.list_appointments(user_id)
            blocks = web_store.list_blocks(user_id)
            links = web_store.list_calendar_event_links(user_id, provider="google")
            link_map = {(lnk["entityType"], lnk["entityId"].upper()): lnk for lnk in links}

            desired: dict[tuple[str, str], dict[str, Any]] = {}
            for c in appointments:
                if str(c.get("estado") or "Agendada") == "Cancelada":
                    continue
                desired[("appointment", str(c["id"]).upper())] = c
            if include_blocks:
                for b in blocks:
                    desired[("block", str(b["id"]).upper())] = b

            migrated_app_cal = False
            async with httpx.AsyncClient(timeout=20.0) as client:
                # 1. Eliminar en Google citas canceladas/borradas o cambios de calendario destino
                for key, lnk in list(link_map.items()):
                    if key not in desired or lnk["calendarId"] != target_cal_id:
                        try:
                            await _delete_google_event(client, access_token, lnk["calendarId"], lnk["externalEventId"])
                        except GoogleCalendarApiError as exc:
                            # Si el vínculo antiguo apuntaba a un calendario personal sin permiso de escritura
                            # tras migrar a calendar.app.created, limpiamos el vínculo local igualmente.
                            if exc.status_code not in (403, 404, 410):
                                raise
                        web_store.delete_calendar_event_link(user_id, "google", key[0], key[1])
                        link_map.pop(key, None)
                        deleted += 1

                # 2. Crear / actualizar citas y bloqueos activos en Google
                known_external_ids: set[str] = set()
                for key, item in desired.items():
                    entity_type, entity_id = key
                    sync_hash = _compute_entity_sync_hash(entity_type, item, privacy_mode, prof, target_cal_id)
                    existing = link_map.get(key)
                    if existing and not force_full and existing["syncHash"] == sync_hash:
                        known_external_ids.add(existing["externalEventId"])
                        continue
                    body = _build_google_event_body(entity_type, entity_id, item, privacy_mode, prof)
                    try:
                        ext_id = await _upsert_google_event(
                            client,
                            access_token,
                            target_cal_id,
                            existing["externalEventId"] if existing else None,
                            body,
                        )
                    except GoogleCalendarApiError as exc:
                        if exc.status_code in (403, 404) and not migrated_app_cal:
                            migrated_app_cal = True
                            old_cal_id = target_cal_id
                            target_cal_id, new_cal_name = await ensure_sincronia_google_calendar(
                                access_token,
                                force_create=True,
                            )
                            web_store.update_calendar_settings(
                                user_id,
                                google_calendar_id=target_cal_id,
                                google_calendar_name=new_cal_name,
                            )
                            for lkey, lval in list(link_map.items()):
                                if lval["calendarId"] == old_cal_id:
                                    web_store.delete_calendar_event_link(user_id, "google", lkey[0], lkey[1])
                                    link_map.pop(lkey, None)
                            sync_hash = _compute_entity_sync_hash(entity_type, item, privacy_mode, prof, target_cal_id)
                            ext_id = await _upsert_google_event(
                                client,
                                access_token,
                                target_cal_id,
                                None,
                                body,
                            )
                        else:
                            raise
                    web_store.upsert_calendar_event_link(
                        user_id,
                        "google",
                        entity_type,
                        entity_id,
                        target_cal_id,
                        ext_id,
                        sync_hash,
                    )
                    known_external_ids.add(ext_id)
                    pushed += 1

                # 3. Lectura bidireccional: eventos externos -> web_external_calendar_events
                if settings["googleTwoWay"]:
                    now_dt = datetime.now(timezone.utc)
                    time_min = (now_dt - timedelta(days=7)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    time_max = (now_dt + timedelta(days=90)).replace(microsecond=0).isoformat().replace("+00:00", "Z")

                    try:
                        all_cals = await list_google_calendars(access_token)
                    except Exception:
                        all_cals = [{"id": "primary", "summary": "Principal (Google)", "primary": True, "selected": True}]

                    explicit_busy_ids = set(settings.get("googleBusyCalendarIds") or [])
                    read_cals: list[dict[str, Any]] = []
                    for c in all_cals:
                        cid = c["id"]
                        if explicit_busy_ids:
                            if cid in explicit_busy_ids and (cid != target_cal_id or cid == "primary"):
                                read_cals.append(c)
                        else:
                            if cid == target_cal_id and target_cal_id != "primary":
                                continue
                            if "#contacts@" in cid or "#holiday@" in cid:
                                continue
                            if c["summary"].strip().lower() in {"sincronía", "sincronia"} and cid != "primary":
                                continue
                            if c.get("selected", True) or c.get("primary"):
                                read_cals.append(c)

                    collected: list[dict[str, Any]] = []
                    seen_keys: set[str] = set()
                    for cal in read_cals:
                        cid = cal["id"]
                        ev_resp = await client.get(
                            f"{GOOGLE_CALENDAR_API_BASE}/calendars/{quote(cid, safe='')}/events",
                            headers={"Authorization": f"Bearer {access_token}"},
                            params={
                                "singleEvents": "true",
                                "orderBy": "startTime",
                                "timeMin": time_min,
                                "timeMax": time_max,
                                "maxResults": "250",
                            },
                        )
                        if ev_resp.status_code != 200:
                            continue
                        for raw_ev in ev_resp.json().get("items") or []:
                            if str(raw_ev.get("status") or "").lower() == "cancelled":
                                continue
                            if str(raw_ev.get("transparency") or "").lower() == "transparent":
                                continue
                            ext_id = str(raw_ev.get("id") or "").strip()
                            if not ext_id or ext_id in known_external_ids:
                                continue
                            priv_props = ((raw_ev.get("extendedProperties") or {}).get("private") or {})
                            if priv_props.get("sincroniaEntityId"):
                                continue
                            times = _parse_google_event_times(raw_ev)
                            if not times:
                                continue
                            start_iso, end_iso, all_day = times
                            uniq_id = f"{cid}:{ext_id}"
                            if uniq_id in seen_keys:
                                continue
                            seen_keys.add(uniq_id)
                            collected.append(
                                {
                                    "externalId": uniq_id,
                                    "calendarId": cid,
                                    "calendarName": cal.get("summary") or "Google Calendar",
                                    "title": str(raw_ev.get("summary") or "Ocupado"),
                                    "start": start_iso,
                                    "end": end_iso,
                                    "allDay": all_day,
                                }
                            )
                    web_store.replace_external_calendar_events(user_id, "google", collected)
                    pulled = len(collected)

            web_store.record_google_sync_result(user_id, ok=True)
            return {"ok": True, "pushed": pushed, "deleted": deleted, "pulled": pulled}
        except Exception as exc:
            logger.warning("Fallo al sincronizar Google Calendar (%s): %s", user_id, exc)
            web_store.record_google_sync_result(user_id, ok=False, error=str(exc))
            return {
                "ok": False,
                "error": str(exc),
                "reconnectRequired": isinstance(exc, GoogleCalendarReconnectRequiredError)
                or is_google_reconnect_error(str(exc)),
                "pushed": pushed,
                "deleted": deleted,
                "pulled": pulled,
            }
