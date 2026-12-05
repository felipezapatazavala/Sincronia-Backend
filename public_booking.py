"""Lógica de dominio para Agenda Pública (Nivel 1: reservas online sin intermediación de pagos)."""

from __future__ import annotations

import hashlib
import re
import secrets
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "America/Santiago"

ALLOWED_TIMEZONES = (
    "America/Santiago",
    "America/Argentina/Buenos_Aires",
    "America/Bogota",
    "America/Lima",
    "America/Mexico_City",
    "America/Montevideo",
    "Europe/Madrid",
    "UTC",
)

RESERVED_SLUGS = frozenset(
    {
        "api",
        "app",
        "admin",
        "agendar",
        "agenda",
        "auth",
        "login",
        "logout",
        "register",
        "soporte",
        "support",
        "privacidad",
        "privacy",
        "terminos",
        "terms",
        "eliminar-cuenta",
        "health",
        "static",
        "assets",
        "web",
        "calendar",
        "billing",
        "sync",
        "www",
        "sincronia",
        "robots",
        "sitemap",
        "favicon",
        "monitor",
    }
)

DEFAULT_WEEKLY_SCHEDULE: dict[str, list[dict[str, str]]] = {
    "1": [{"start": "09:00", "end": "13:00"}, {"start": "15:00", "end": "19:00"}],
    "2": [{"start": "09:00", "end": "13:00"}, {"start": "15:00", "end": "19:00"}],
    "3": [{"start": "09:00", "end": "13:00"}, {"start": "15:00", "end": "19:00"}],
    "4": [{"start": "09:00", "end": "13:00"}, {"start": "15:00", "end": "19:00"}],
    "5": [{"start": "09:00", "end": "13:00"}, {"start": "15:00", "end": "18:00"}],
    "6": [],
    "7": [],
}

WEEKDAY_NAMES_ES = {
    1: "Lunes",
    2: "Martes",
    3: "Miércoles",
    4: "Jueves",
    5: "Viernes",
    6: "Sábado",
    7: "Domingo",
}

MONTH_NAMES_ES = {
    1: "enero",
    2: "febrero",
    3: "marzo",
    4: "abril",
    5: "mayo",
    6: "junio",
    7: "julio",
    8: "agosto",
    9: "septiembre",
    10: "octubre",
    11: "noviembre",
    12: "diciembre",
}


class BookingError(ValueError):
    """Error controlado en configuración o reserva de agenda pública."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def hash_manage_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").strip().encode("utf-8")).hexdigest()


def generate_manage_token() -> str:
    return secrets.token_urlsafe(24)


def _strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_booking_slug(raw: str) -> str:
    cleaned = _strip_accents(raw).lower().strip()
    cleaned = re.sub(r"[^a-z0-9-]+", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if len(cleaned) < 3 or len(cleaned) > 48:
        raise BookingError(422, "El enlace personalizado debe tener entre 3 y 48 caracteres (letras minúsculas, números o guiones).")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{1,46}[a-z0-9])", cleaned):
        raise BookingError(422, "El enlace debe comenzar y terminar con letra o número.")
    if cleaned in RESERVED_SLUGS:
        raise BookingError(422, f"El nombre '/{cleaned}' está reservado por el sistema. Elige otro enlace.")
    return cleaned


def suggest_booking_slug(nombre: str, email: str, user_id: str) -> str:
    candidates = [nombre, (email or "").split("@", 1)[0], f"consulta-{user_id[-6:]}"]
    for raw in candidates:
        if not (raw or "").strip():
            continue
        try:
            return normalize_booking_slug(raw)
        except BookingError:
            continue
    return f"consulta-{user_id[-6:].lower()}"


def _parse_hhmm(raw: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{2}):(\d{2})", (raw or "").strip())
    if not match:
        raise BookingError(422, f"Hora inválida '{raw}'. Usa formato HH:MM (ej. 09:00).")
    hh = int(match.group(1))
    mm = int(match.group(2))
    if hh == 24 and mm == 0:
        return 24, 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise BookingError(422, f"Hora fuera de rango: '{raw}'.")
    return hh, mm


def default_services_from_profile(prof: dict[str, Any]) -> list[dict[str, Any]]:
    profesion = str(prof.get("profesion") or "").strip()
    nombre_srv = f"Sesión de {profesion}" if profesion else "Sesión / Consulta Profesional"
    return [
        {
            "id": "srv_consulta",
            "nombre": nombre_srv[:80],
            "duracion": 50,
            "precio": 35000,
            "modalidades": ["Online", "Presencial"],
            "descripcion": "",
        }
    ]


def build_default_booking_settings(
    user_id: str,
    profile: dict[str, Any],
    email: str = "",
) -> dict[str, Any]:
    prof = profile.get("profesional") if isinstance(profile, dict) else {}
    if not isinstance(prof, dict):
        prof = {}
    profesion = str(prof.get("profesion") or "").strip()
    return {
        "enabled": False,
        "slug": "",
        "suggestedSlug": suggest_booking_slug(str(prof.get("nombre") or ""), email, user_id),
        "headline": profesion[:160],
        "bio": "",
        "timezone": DEFAULT_TIMEZONE,
        "modalities": ["Online", "Presencial"],
        "services": default_services_from_profile(prof),
        "weeklySchedule": {k: [dict(w) for w in v] for k, v in DEFAULT_WEEKLY_SCHEDULE.items()},
        "bufferMinutes": 10,
        "slotStepMinutes": 30,
        "minNoticeHours": 2,
        "maxAdvanceDays": 30,
        "cancelNoticeHours": 24,
        "requireRut": True,
        "showPrices": True,
        "showTransferDetails": False,
        "showSocialLinks": True,
        "notifyEmail": True,
        "reviewsEnabled": True,
        "reviewsShowPublic": True,
        "reviewsAutoEmail": True,
        "reviewsEmailDelayHours": 2,
        "updatedAt": None,
    }


def sanitize_booking_settings_payload(
    payload: dict[str, Any],
    profile: dict[str, Any],
    *,
    current: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    base = dict(current) if current else {}
    enabled = bool(payload.get("enabled", base.get("enabled", False)))

    raw_slug = payload.get("slug", base.get("slug", ""))
    slug_str = str(raw_slug or "").strip()
    if slug_str:
        slug = normalize_booking_slug(slug_str)
    elif enabled:
        raise BookingError(422, "Define un enlace personalizado (slug) antes de activar tu Agenda Pública.")
    else:
        slug = ""

    tz_name = str(payload.get("timezone", base.get("timezone", DEFAULT_TIMEZONE)) or DEFAULT_TIMEZONE).strip()
    if tz_name not in ALLOWED_TIMEZONES:
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise BookingError(422, f"Zona horaria no reconocida: {tz_name}.") from exc

    raw_modalities = payload.get("modalities", base.get("modalities", ["Online", "Presencial"]))
    modalities = [m for m in (raw_modalities if isinstance(raw_modalities, list) else []) if m in ("Online", "Presencial")]
    modalities = list(dict.fromkeys(modalities))
    if not modalities:
        modalities = ["Online", "Presencial"]

    prof = profile.get("profesional") if isinstance(profile, dict) else {}
    if not isinstance(prof, dict):
        prof = {}

    raw_services = payload.get("services", base.get("services"))
    services: list[dict[str, Any]] = []
    if isinstance(raw_services, list):
        for idx, item in enumerate(raw_services[:12]):
            if not isinstance(item, dict):
                continue
            nombre = str(item.get("nombre") or "").strip()
            if not nombre:
                continue
            sid = re.sub(r"[^a-zA-Z0-9_-]", "", str(item.get("id") or ""))[:40] or f"srv_{idx + 1}"
            try:
                duracion = int(item.get("duracion", 50))
            except (TypeError, ValueError):
                duracion = 50
            duracion = max(15, min(240, duracion))
            try:
                precio = int(item.get("precio", 0))
            except (TypeError, ValueError):
                precio = 0
            precio = max(0, min(10_000_000, precio))
            srv_mods = [m for m in (item.get("modalidades") or modalities) if m in modalities]
            if not srv_mods:
                srv_mods = list(modalities)
            services.append(
                {
                    "id": sid,
                    "nombre": nombre[:80],
                    "duracion": duracion,
                    "precio": precio,
                    "modalidades": list(dict.fromkeys(srv_mods)),
                    "descripcion": str(item.get("descripcion") or "").strip()[:240],
                }
            )
    if not services:
        services = default_services_from_profile(prof)
        for srv in services:
            srv["modalidades"] = list(modalities)

    raw_schedule = payload.get("weeklySchedule", base.get("weeklySchedule", DEFAULT_WEEKLY_SCHEDULE))
    schedule: dict[str, list[dict[str, str]]] = {}
    for day_key in ("1", "2", "3", "4", "5", "6", "7"):
        day_windows = raw_schedule.get(day_key, []) if isinstance(raw_schedule, dict) else []
        cleaned_windows: list[dict[str, str]] = []
        if isinstance(day_windows, list):
            for win in day_windows[:4]:
                if not isinstance(win, dict):
                    continue
                sh, sm = _parse_hhmm(str(win.get("start") or ""))
                eh, em = _parse_hhmm(str(win.get("end") or ""))
                if eh == 0 and em == 0 and sh > 0:
                    eh, em = 24, 0
                if (sh * 60 + sm) >= (eh * 60 + em):
                    raise BookingError(
                        422,
                        f"En el día {WEEKDAY_NAMES_ES[int(day_key)]}, la hora de inicio ({sh:02d}:{sm:02d}) debe ser menor que la de término ({eh:02d}:{em:02d}).",
                    )
                cleaned_windows.append({"start": f"{sh:02d}:{sm:02d}", "end": f"{eh:02d}:{em:02d}"})
        cleaned_windows.sort(key=lambda w: w["start"])
        schedule[day_key] = cleaned_windows

    if enabled and not any(schedule.values()):
        raise BookingError(422, "Configura al menos un bloque horario semanal antes de activar la Agenda Pública.")

    def _clamp_int(key: str, default: int, lo: int, hi: int) -> int:
        raw_val = payload.get(key, base.get(key, default))
        try:
            val = int(raw_val)
        except (TypeError, ValueError):
            val = default
        return max(lo, min(hi, val))

    return {
        "enabled": enabled,
        "slug": slug,
        "headline": str(payload.get("headline", base.get("headline", "")) or "").strip()[:160],
        "bio": str(payload.get("bio", base.get("bio", "")) or "").strip()[:800],
        "timezone": tz_name,
        "modalities": modalities,
        "services": services,
        "weeklySchedule": schedule,
        "bufferMinutes": _clamp_int("bufferMinutes", 10, 0, 60),
        "slotStepMinutes": _clamp_int("slotStepMinutes", 30, 15, 120),
        "minNoticeHours": _clamp_int("minNoticeHours", 2, 0, 168),
        "maxAdvanceDays": _clamp_int("maxAdvanceDays", 30, 1, 120),
        "cancelNoticeHours": _clamp_int("cancelNoticeHours", 24, -1, 168),
        "requireRut": bool(payload.get("requireRut", base.get("requireRut", True))),
        "showPrices": bool(payload.get("showPrices", base.get("showPrices", True))),
        "showTransferDetails": bool(payload.get("showTransferDetails", base.get("showTransferDetails", False))),
        "showSocialLinks": bool(payload.get("showSocialLinks", base.get("showSocialLinks", True))),
        "notifyEmail": bool(payload.get("notifyEmail", base.get("notifyEmail", True))),
        "reviewsEnabled": bool(payload.get("reviewsEnabled", base.get("reviewsEnabled", True))),
        "reviewsShowPublic": bool(payload.get("reviewsShowPublic", base.get("reviewsShowPublic", True))),
        "reviewsAutoEmail": bool(payload.get("reviewsAutoEmail", base.get("reviewsAutoEmail", True))),
        "reviewsEmailDelayHours": _clamp_int("reviewsEmailDelayHours", 2, 1, 72),
    }


def _parse_ts(value: Any, default_tz: Any = timezone.utc) -> Optional[float]:
    raw = str(value or "").strip()
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.timestamp()
    except ValueError:
        return None


def _build_busy_intervals(
    appointments: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    external_events: list[dict[str, Any]],
    *,
    buffer_minutes: int,
    exclude_appointment_id: Optional[str] = None,
    default_tz: Any = timezone.utc,
) -> list[tuple[float, float]]:
    buf_sec = max(0, int(buffer_minutes)) * 60.0
    excl = (exclude_appointment_id or "").strip().upper()
    busy: list[tuple[float, float]] = []

    for a in appointments:
        aid = str(a.get("id") or "").strip().upper()
        if excl and aid == excl:
            continue
        if str(a.get("estado") or "Agendada") == "Cancelada":
            continue
        s = _parse_ts(a.get("fecha"), default_tz=default_tz)
        if s is None:
            continue
        dur = max(15, int(a.get("duracion") or 50)) * 60.0
        busy.append((s - buf_sec, s + dur + buf_sec))

    for b in blocks:
        s = _parse_ts(b.get("fechaInicio"), default_tz=default_tz)
        if s is None:
            continue
        dur = max(15, int(b.get("duracionMinutos") or 60)) * 60.0
        busy.append((s, s + dur))

    for ev in external_events:
        if ev.get("allDay"):
            continue
        s = _parse_ts(ev.get("start"), default_tz=default_tz)
        e = _parse_ts(ev.get("end"), default_tz=default_tz)
        if s is None or e is None or e <= s:
            continue
        busy.append((s, e))

    return busy


def _format_day_label_es(d: date) -> str:
    wd = WEEKDAY_NAMES_ES.get(d.isoweekday(), "")
    mo = MONTH_NAMES_ES.get(d.month, "")
    return f"{wd} {d.day} de {mo}"


def format_local_datetime_es(iso_value: str, tz_name: str = DEFAULT_TIMEZONE) -> tuple[str, str]:
    """Retorna (fecha_larga, hora_hh_mm) en la zona horaria del profesional."""
    ts = _parse_ts(iso_value) or time.time()
    try:
        tz = ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    local_dt = datetime.fromtimestamp(ts, tz=tz)
    return _format_day_label_es(local_dt.date()), local_dt.strftime("%H:%M")


def resolve_service_for_booking(
    settings: dict[str, Any],
    service_id: Optional[str] = None,
    modality: Optional[str] = None,
) -> tuple[dict[str, Any], str]:
    services = settings.get("services") or []
    if not services:
        raise BookingError(409, "Este profesional aún no tiene servicios configurados.")
    chosen = None
    sid_clean = (service_id or "").strip()
    if sid_clean:
        for srv in services:
            if srv.get("id") == sid_clean:
                chosen = srv
                break
        if chosen is None:
            raise BookingError(404, "El servicio seleccionado ya no está disponible.")
    else:
        chosen = services[0]

    allowed_mods = [m for m in (chosen.get("modalidades") or settings.get("modalities") or []) if m in ("Online", "Presencial")]
    if not allowed_mods:
        allowed_mods = ["Online", "Presencial"]
    mod_clean = (modality or "").strip()
    if mod_clean:
        if mod_clean not in allowed_mods:
            raise BookingError(422, f"La modalidad '{mod_clean}' no está habilitada para este servicio.")
        final_mod = mod_clean
    else:
        final_mod = allowed_mods[0]
    return chosen, final_mod


def compute_available_slots(
    settings: dict[str, Any],
    appointments: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    external_events: list[dict[str, Any]],
    *,
    service_id: Optional[str] = None,
    modality: Optional[str] = None,
    start_date_str: Optional[str] = None,
    days: int = 7,
    now_ts: Optional[float] = None,
    exclude_appointment_id: Optional[str] = None,
) -> dict[str, Any]:
    now = now_ts if now_ts is not None else time.time()
    try:
        tz = ZoneInfo(settings.get("timezone") or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo(DEFAULT_TIMEZONE)

    service, final_modality = resolve_service_for_booking(settings, service_id, modality)
    dur_minutes = max(15, int(service.get("duracion") or 50))
    step_minutes = max(15, int(settings.get("slotStepMinutes") or 30))
    buffer_minutes = max(0, int(settings.get("bufferMinutes") or 0))
    min_notice_hours = max(0, int(settings.get("minNoticeHours") or 0))
    max_advance_days = max(1, int(settings.get("maxAdvanceDays") or 30))

    local_now = datetime.fromtimestamp(now, tz=tz)
    local_today = local_now.date()
    max_day = local_today + timedelta(days=max_advance_days)

    if start_date_str and start_date_str.strip():
        try:
            start_day = date.fromisoformat(start_date_str.strip()[:10])
        except ValueError as exc:
            raise BookingError(422, "Fecha inicial inválida. Usa formato YYYY-MM-DD.") from exc
    else:
        start_day = local_today

    if start_day < local_today:
        start_day = local_today

    days_clamped = max(1, min(14, int(days)))
    min_cutoff_ts = now + min_notice_hours * 3600.0
    weekly = settings.get("weeklySchedule") or {}

    busy_intervals = _build_busy_intervals(
        appointments,
        blocks,
        external_events,
        buffer_minutes=buffer_minutes,
        exclude_appointment_id=exclude_appointment_id,
        default_tz=tz,
    )

    day_buckets: list[dict[str, Any]] = []
    for offset in range(days_clamped):
        cur_day = start_day + timedelta(days=offset)
        if cur_day > max_day:
            break
        windows = weekly.get(str(cur_day.isoweekday()), []) or []
        seen_starts: set[float] = set()
        slots: list[dict[str, Any]] = []

        for win in windows:
            try:
                sh, sm = _parse_hhmm(str(win.get("start") or ""))
                eh, em = _parse_hhmm(str(win.get("end") or ""))
            except BookingError:
                continue
            win_start = datetime(cur_day.year, cur_day.month, cur_day.day, sh, sm, tzinfo=tz)
            if eh == 24:
                win_end = datetime(cur_day.year, cur_day.month, cur_day.day, 0, 0, tzinfo=tz) + timedelta(days=1)
            else:
                win_end = datetime(cur_day.year, cur_day.month, cur_day.day, eh, em, tzinfo=tz)
            cursor = win_start
            while cursor + timedelta(minutes=dur_minutes) <= win_end:
                slot_end_dt = cursor + timedelta(minutes=dur_minutes)
                s_ts = cursor.timestamp()
                e_ts = slot_end_dt.timestamp()
                if s_ts >= min_cutoff_ts and s_ts not in seen_starts:
                    has_conflict = any(s_ts < b_end and b_start < e_ts for b_start, b_end in busy_intervals)
                    if not has_conflict:
                        seen_starts.add(s_ts)
                        utc_iso = cursor.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                        slots.append(
                            {
                                "startIso": utc_iso,
                                "timeLabel": cursor.strftime("%H:%M"),
                                "endTimeLabel": slot_end_dt.strftime("%H:%M"),
                            }
                        )
                cursor += timedelta(minutes=step_minutes)

        slots.sort(key=lambda item: item["startIso"])
        day_buckets.append(
            {
                "date": cur_day.isoformat(),
                "label": _format_day_label_es(cur_day),
                "weekday": WEEKDAY_NAMES_ES.get(cur_day.isoweekday(), ""),
                "slots": slots,
            }
        )

    return {
        "timezone": str(tz.key),
        "service": service,
        "modality": final_modality,
        "startDate": start_day.isoformat(),
        "maxDate": max_day.isoformat(),
        "days": day_buckets,
    }


def validate_slot_still_available(
    settings: dict[str, Any],
    appointments: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    external_events: list[dict[str, Any]],
    *,
    start_iso: str,
    service_id: Optional[str] = None,
    modality: Optional[str] = None,
    now_ts: Optional[float] = None,
    exclude_appointment_id: Optional[str] = None,
) -> tuple[str, dict[str, Any], str]:
    """Verifica atómicamente que el horario solicitado siga libre dentro de la grilla del profesional."""
    try:
        tz = ZoneInfo(settings.get("timezone") or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo(DEFAULT_TIMEZONE)

    ts = _parse_ts(start_iso, default_tz=tz)
    if ts is None:
        raise BookingError(422, "El horario seleccionado no es válido.")

    target_date_str = datetime.fromtimestamp(ts, tz=tz).date().isoformat()
    avail = compute_available_slots(
        settings,
        appointments,
        blocks,
        external_events,
        service_id=service_id,
        modality=modality,
        start_date_str=target_date_str,
        days=1,
        now_ts=now_ts,
        exclude_appointment_id=exclude_appointment_id,
    )
    canonical_iso = datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    day_entries = avail.get("days") or []
    matched = any(
        slot.get("startIso") == canonical_iso
        for day_obj in day_entries
        for slot in (day_obj.get("slots") or [])
    )
    if not matched:
        raise BookingError(409, "Ese horario ya fue ocupado o quedó fuera de disponibilidad. Por favor elige otro cupo.")

    # Verificación directa independiente contra todas las citas manuales, bloqueos y eventos externos
    service = avail["service"]
    dur_sec = max(15, int(service.get("duracion") or 50)) * 60.0
    buffer_minutes = max(0, int(settings.get("bufferMinutes") or 0))
    busy_intervals = _build_busy_intervals(
        appointments,
        blocks,
        external_events,
        buffer_minutes=buffer_minutes,
        exclude_appointment_id=exclude_appointment_id,
        default_tz=tz,
    )
    e_ts = ts + dur_sec
    if any(ts < b_end and b_start < e_ts for b_start, b_end in busy_intervals):
        raise BookingError(409, "Ese horario coincide con una cita o bloqueo ya registrado en la agenda del profesional.")

    return canonical_iso, service, avail["modality"]


def build_google_calendar_patient_url(
    appointment: dict[str, Any],
    prof: dict[str, Any],
    service_name: str = "",
) -> str:
    from urllib.parse import urlencode

    ts = _parse_ts(appointment.get("fecha")) or time.time()
    dur = max(15, int(appointment.get("duracion") or 50))
    start_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    end_dt = start_dt + timedelta(minutes=dur)
    prof_name = str(prof.get("nombre") or "Profesional").strip()
    mod = str(appointment.get("modalidad") or "Presencial")
    title = f"Sesión con {prof_name}" + (f" · {service_name}" if service_name else "")
    location = (
        str(appointment.get("linkReunion") or prof.get("linkReunionVirtual") or "").strip()
        if mod == "Online"
        else str(prof.get("direccionConsulta") or "").strip()
    )
    details = f"Modalidad: {mod}"
    if location:
        details += f"\nUbicación / Enlace: {location}"
    params = {
        "action": "TEMPLATE",
        "text": title,
        "dates": f"{start_dt.strftime('%Y%m%dT%H%M%SZ')}/{end_dt.strftime('%Y%m%dT%H%M%SZ')}",
        "details": details,
    }
    if location:
        params["location"] = location
    return f"https://calendar.google.com/calendar/render?{urlencode(params)}"


def build_patient_booking_ics(
    appointment: dict[str, Any],
    prof: dict[str, Any],
    service_name: str = "",
) -> str:
    """Genera un archivo .ics detallado orientado al paciente que reservó."""
    from calendar_sync import build_single_appointment_ics

    prof_name = str(prof.get("nombre") or "Profesional").strip()
    appt_copy = dict(appointment)
    appt_copy["nombrePaciente"] = prof_name
    label = f"Cita con {prof_name}" + (f" ({service_name})" if service_name else "")
    appt_copy["notas"] = label if not appt_copy.get("notas") else f"{label}\n{appt_copy['notas']}"
    return build_single_appointment_ics(prof=prof, appointment=appt_copy, privacy_mode="detailed")


REVIEW_DISPLAY_MODES = ("initials", "first_name", "anonymous")
REVIEW_STATUSES = ("pending", "approved", "rejected")

_SOCIAL_NETWORK_SPECS: tuple[tuple[str, str, str, bool, tuple[str, ...]], ...] = (
    ("instagram", "Instagram", "https://www.instagram.com/{handle}/", True, ("instagram.com", "www.instagram.com")),
    ("tiktok", "TikTok", "https://www.tiktok.com/@{handle}", True, ("tiktok.com", "www.tiktok.com")),
    ("facebook", "Facebook", "https://www.facebook.com/{handle}", False, ("facebook.com", "www.facebook.com", "fb.com")),
    ("redX", "X", "https://x.com/{handle}", True, ("x.com", "www.x.com", "twitter.com", "www.twitter.com")),
)


def _normalize_social_entry(
    network: str,
    label: str,
    url_template: str,
    prefix_at: bool,
    domains: tuple[str, ...],
    raw_value: Any,
) -> Optional[dict[str, str]]:
    from urllib.parse import urlparse

    raw = str(raw_value or "").replace("\x00", "").strip()
    if not raw or len(raw) > 250:
        return None

    low = raw.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return None

    handle_part = ""
    safe_url = ""
    if low.startswith(("https://", "http://")):
        parsed = urlparse(raw)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            safe_url = raw
            path_segs = [seg for seg in parsed.path.split("/") if seg]
            handle_part = path_segs[0].lstrip("@") if path_segs else parsed.netloc
    else:
        stripped = re.sub(r"^https?://", "", raw, flags=re.IGNORECASE).strip()
        for dom in domains:
            if stripped.lower().startswith(dom + "/"):
                stripped = stripped[len(dom) + 1 :]
                break
        cleaned = stripped.split("?", 1)[0].split("#", 1)[0].strip().strip("/").lstrip("@")
        if not cleaned or any(ch.isspace() for ch in cleaned):
            cleaned = cleaned.replace(" ", "")
        if not cleaned:
            return None
        handle_part = cleaned
        safe_url = url_template.format(handle=cleaned)

    if not safe_url:
        return None
    display_handle = f"@{handle_part}" if (prefix_at and handle_part) else (handle_part or label)
    return {
        "network": network,
        "label": label,
        "handle": display_handle[:80],
        "url": safe_url[:300],
    }


def extract_public_social_links(prof: dict[str, Any]) -> list[dict[str, str]]:
    """Extrae y normaliza las redes sociales configuradas en el perfil del profesional."""
    if not isinstance(prof, dict):
        return []
    items: list[dict[str, str]] = []
    for network, label, url_tpl, prefix_at, domains in _SOCIAL_NETWORK_SPECS:
        entry = _normalize_social_entry(network, label, url_tpl, prefix_at, domains, prof.get(network))
        if entry:
            items.append(entry)
    return items


def format_reviewer_display_name(patient_name: str, mode: str) -> str:
    """Formatea el nombre visible público respetando privacidad clínica del paciente."""
    clean_mode = mode if mode in REVIEW_DISPLAY_MODES else "initials"
    if clean_mode == "anonymous":
        return "Paciente verificado"
    parts = [p.strip() for p in str(patient_name or "").split() if p.strip()]
    if not parts:
        return "Paciente verificado"
    if clean_mode == "first_name":
        return parts[0][:40]
    inits = [p[0].upper() for p in parts[:2] if p[0].isalnum()]
    if not inits:
        return "Paciente verificado"
    return ". ".join(inits) + "."


def format_review_month_year_es(ts: float, tz_name: str = DEFAULT_TIMEZONE) -> str:
    """Devuelve mes y año en español para evitar exponer fecha/hora exacta de sesión."""
    try:
        tz = ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    dt = datetime.fromtimestamp(float(ts), tz=tz)
    month_txt = MONTH_NAMES_ES.get(dt.month, str(dt.month))
    return f"{month_txt.capitalize()} {dt.year}"


def validate_review_submission(
    *,
    rating: Any,
    comment: Any,
    private_feedback: Any,
    display_mode: Any,
) -> dict[str, Any]:
    """Valida calificación (1 a 5 estrellas) y textos de una evaluación de paciente."""
    try:
        rating_int = int(rating)
    except (TypeError, ValueError) as exc:
        raise BookingError(422, "Selecciona una calificación entre 1 y 5 estrellas.") from exc
    if rating_int < 1 or rating_int > 5:
        raise BookingError(422, "La calificación debe estar entre 1 y 5 estrellas.")

    clean_comment = str(comment or "").replace("\x00", "").strip()[:1000]
    clean_private = str(private_feedback or "").replace("\x00", "").strip()[:1000]
    mode = str(display_mode or "initials").strip()
    if mode not in REVIEW_DISPLAY_MODES:
        mode = "initials"

    return {
        "rating": rating_int,
        "comment": clean_comment,
        "privateFeedback": clean_private,
        "displayMode": mode,
    }
