import base64
import hashlib
import hmac
import io
import json
import os
import re
import time
import unicodedata
from urllib.parse import quote, urlparse
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from calendar_sync import (
    GoogleCalendarReconnectRequiredError,
    build_google_authorize_url,
    build_ics_feed,
    build_single_appointment_ics,
    encrypt_secret,
    ensure_sincronia_google_calendar,
    ensure_valid_google_access_token,
    exchange_google_code,
    fetch_google_user_email,
    is_google_reconnect_error,
    list_google_calendars,
    sign_google_oauth_state,
    sync_user_google_calendar,
    verify_google_oauth_state,
)

from email_service import (
    enviar_aviso_nueva_evaluacion_profesional,
    enviar_boleta_por_correo,
    enviar_codigo_acceso_email,
    enviar_invitacion_evaluacion_post_cita,
    enviar_mensaje_paciente_email,
    enviar_notificacion_reserva_publica,
    enviar_recordatorio_inactividad_48h,
)
from web_push import get_or_create_vapid_keys, send_web_push_notification
from google_play_billing import GooglePlayBillingError, verify_and_acknowledge_subscription
from public_booking import (
    BookingError,
    build_google_calendar_patient_url,
    build_patient_booking_ics,
    extract_public_social_links,
    format_local_datetime_es,
)
from rate_limiter import SlidingWindowRateLimiter, exigir_rate_limit, extraer_ip_cliente, headers_rate_limit
from rut_utils import calcular_montos_bhe, calcular_montos_tributarios, es_rut_valido, formatear_rut_api, formatear_rut_visual
from security import (
    AuthenticatedPrincipal,
    autenticar_admin,
    autenticar_bhe,
    crear_jwt_sesion,
    limpiar_y_validar_texto_linea,
    validar_email_opcional,
)
from storekit_verifier import seleccionar_mejor_entitlement
from web_export import (
    build_appointments_csv_bytes,
    build_bhe_sii_pdf_bytes,
    build_patients_csv_bytes,
    build_payments_csv_bytes,
    build_report_pdf_bytes,
    build_xlsx_bytes,
    build_zip_bytes,
    calcular_totales_pago_export,
)
from web_store import AuthCodeError, PromoCodeError, WebAccountRecord, WebStore

PRO_PLANS = {
    "mensual": {
        "id": "mensual",
        "product_id": "com.felipe.consulta360.pro.mensual",
        "titulo": "Sincronía PRO Mensual",
        "precio_clp": 14990,
        "dias": 31,
        "badge": "Flexible",
        "descripcion": "Si contratas PRO, el plan mensual cuesta $14.990/mes. Renovación posterior: $14.990 cada mes.",
    },
    "semestral": {
        "id": "semestral",
        "product_id": "com.felipe.consulta360.pro.semestral",
        "titulo": "Sincronía PRO 6 Meses",
        "precio_clp": 74990,
        "dias": 184,
        "badge": "Ahorra $14.950",
        "descripcion": "Si contratas PRO, el período de 6 meses cuesta $74.990 ($12.498/mes equivalente). Renovación posterior: $74.990 cada 6 meses.",
    },
    "anual": {
        "id": "anual",
        "product_id": "com.felipe.consulta360.pro.anual",
        "titulo": "Sincronía PRO Anual",
        "precio_clp": 149990,
        "dias": 366,
        "badge": "2 meses gratis",
        "descripcion": "Si contratas PRO, el primer año cuesta $149.990 (2 meses gratis). Renovación posterior: $149.990 cada 12 meses.",
    },
}

_LAUNCH_PROMO_OVERRIDES = {
    "mensual": {
        "precio_clp": 9990,
        "badge": "6 meses a $9.990 · -33%",
        "descripcion": "Si contratas PRO, los primeros 6 meses cuestan $9.990/mes. Renovación posterior: $14.990/mes.",
    },
    "semestral": {
        "precio_clp": 54990,
        "badge": "6 meses · Mejor valor",
        "descripcion": "Si contratas PRO, el primer período de 6 meses cuesta $54.990. Renovación posterior: $74.990 cada 6 meses.",
    },
}


def is_launch_promo_active() -> bool:
    """Indica si el precio promocional de lanzamiento está activo en Railway."""
    raw = os.getenv("PROMO_LANZAMIENTO_ACTIVA", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_pro_plans(account: Optional[WebAccountRecord] = None) -> dict[str, dict[str, Any]]:
    """Retorna el catálogo PRO aplicando la ventana promo de 6 meses si corresponde a la cuenta."""
    global_promo_on = is_launch_promo_active()
    account_eligible = True if account is None else bool(account.promo_pricing_status().get("eligible"))
    promo_on = global_promo_on and account_eligible
    resolved: dict[str, dict[str, Any]] = {}
    for plan_id, base in PRO_PLANS.items():
        item = dict(base)
        override = _LAUNCH_PROMO_OVERRIDES.get(plan_id) if promo_on else None
        if override and int(override["precio_clp"]) < int(base["precio_clp"]):
            item["precio_regular_clp"] = base["precio_clp"]
            item.update(override)
        else:
            item["precio_regular_clp"] = None
        resolved[plan_id] = item
    return resolved

_PRESTACION_MAP = [
    ("psicolog", "PSICOTERAPIA"),
    ("psiquiat", "PSIQUIATRÍA"),
    ("kinesiolog", "KINESIOLOGÍA"),
    ("fonoaudiolog", "FONOAUDIOLOGÍA"),
    ("nutricion", "NUTRICIÓN"),
    ("matron", "MATRONERÍA"),
    ("enfermer", "ENFERMERÍA"),
    ("odontolog", "ODONTOLOGÍA"),
    ("dentist", "ODONTOLOGÍA"),
    ("medic", "MEDICINA GENERAL"),
]


_INTERNAL_HOSTS = {"appsincronia.cl", "www.appsincronia.cl", "localhost", "127.0.0.1"}

_UA_SOURCE_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\bsincronia/\d", re.IGNORECASE), "ios_app", "native_app"),
    (re.compile(r"\binstagram\b", re.IGNORECASE), "instagram", "in_app_browser"),
    (re.compile(r"\b(?:fban|fbav|fb_iab|facebook)\b", re.IGNORECASE), "facebook", "in_app_browser"),
    (re.compile(r"\b(?:tiktok|musical_ly|bytedancewebview)\b", re.IGNORECASE), "tiktok", "in_app_browser"),
    (re.compile(r"\bwhatsapp\b", re.IGNORECASE), "whatsapp", "messaging"),
    (re.compile(r"\blinkedinapp\b", re.IGNORECASE), "linkedin", "in_app_browser"),
)

_REFERRER_HOST_SOURCES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("instagram.com", "instagr.am"), "instagram"),
    (("facebook.com", "fb.com", "fb.me", "messenger.com"), "facebook"),
    (("tiktok.com",), "tiktok"),
    (("whatsapp.com", "wa.me"), "whatsapp"),
    (("linkedin.com", "lnkd.in"), "linkedin"),
    (("youtube.com", "youtu.be"), "youtube"),
    (("google.",), "google"),
    (("bing.com",), "bing"),
    (("chatgpt.com", "chat.openai.com"), "chatgpt"),
)


def _infer_source_from_referrer_url(raw_url: str) -> tuple[str, str]:
    clean = str(raw_url or "").strip()
    if not clean:
        return "", ""
    try:
        host = (urlparse(clean).hostname or "").strip().lower()
    except Exception:
        return "", ""
    if not host or host in _INTERNAL_HOSTS:
        return "", ""
    if host.startswith("www."):
        host = host[4:]
    for patterns, source_name in _REFERRER_HOST_SOURCES:
        for pat in patterns:
            if pat.endswith("."):
                if host.startswith(pat) or f".{pat}" in host:
                    return source_name, clean
            elif host == pat or host.endswith(f".{pat}"):
                return source_name, clean
    return host, clean


def _enrich_attribution_from_request(
    attr_data: Optional[dict[str, Any]],
    request: Request,
) -> Optional[dict[str, Any]]:
    data: dict[str, Any] = dict(attr_data or {})
    ua = str(request.headers.get("user-agent") or "").strip()
    http_referer = str(request.headers.get("referer") or "").strip()

    if not str(data.get("referrer") or "").strip() and http_referer:
        ref_source, safe_ref = _infer_source_from_referrer_url(http_referer)
        if safe_ref:
            data["referrer"] = safe_ref[:320]
        elif not str(data.get("utmSource") or "").strip() and ref_source:
            data["utmSource"] = ref_source[:160]

    if not str(data.get("utmSource") or "").strip():
        if str(data.get("fbclid") or "").strip():
            data["utmSource"] = "facebook"
            data.setdefault("utmMedium", "cpc")
        elif str(data.get("ttclid") or "").strip():
            data["utmSource"] = "tiktok"
            data.setdefault("utmMedium", "cpc")
        elif str(data.get("gclid") or "").strip():
            data["utmSource"] = "google"
            data.setdefault("utmMedium", "cpc")
        else:
            for pattern, src, med in _UA_SOURCE_PATTERNS:
                if pattern.search(ua):
                    data["utmSource"] = src
                    if not str(data.get("utmMedium") or "").strip():
                        data["utmMedium"] = med
                    break

    if not str(data.get("utmSource") or "").strip():
        ref_source, _ = _infer_source_from_referrer_url(str(data.get("referrer") or ""))
        if ref_source:
            data["utmSource"] = ref_source[:160]
            if not str(data.get("utmMedium") or "").strip():
                data["utmMedium"] = "referral"

    if data and not str(data.get("capturedAt") or "").strip():
        data["capturedAt"] = datetime.now(timezone.utc).isoformat()

    cleaned = {k: v for k, v in data.items() if v is not None and str(v).strip() != ""}
    return cleaned or None


class AttributionPayload(BaseModel):
    utmSource: Optional[str] = Field(default=None, max_length=160)
    utmMedium: Optional[str] = Field(default=None, max_length=160)
    utmCampaign: Optional[str] = Field(default=None, max_length=160)
    utmContent: Optional[str] = Field(default=None, max_length=160)
    utmTerm: Optional[str] = Field(default=None, max_length=160)
    utmId: Optional[str] = Field(default=None, max_length=160)
    fbclid: Optional[str] = Field(default=None, max_length=240)
    gclid: Optional[str] = Field(default=None, max_length=240)
    ttclid: Optional[str] = Field(default=None, max_length=240)
    ref: Optional[str] = Field(default=None, max_length=160)
    landingPath: Optional[str] = Field(default=None, max_length=200)
    referrer: Optional[str] = Field(default=None, max_length=320)
    capturedAt: Optional[str] = Field(default=None, max_length=64)


class RegisterRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    fullName: str = Field(default="", max_length=160)
    attribution: Optional[AttributionPayload] = None


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class GoogleAuthRequest(BaseModel):
    idToken: str = Field(min_length=20, max_length=8192)
    attribution: Optional[AttributionPayload] = None


class EmailCodeRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    fullName: str = Field(default="", max_length=160)


class EmailCodeVerifyRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    code: str = Field(min_length=4, max_length=12)
    fullName: str = Field(default="", max_length=160)
    attribution: Optional[AttributionPayload] = None


class SetPasswordRequest(BaseModel):
    currentPassword: Optional[str] = Field(default=None, max_length=128)
    newPassword: str = Field(min_length=8, max_length=128)


class AppleSyncRequest(BaseModel):
    storekitTransactions: list[str] = Field(default_factory=list, max_length=20)


class WorkspaceSyncRequest(BaseModel):
    lastSyncAt: Optional[float] = None
    isInitialSync: bool = False
    profileChanged: bool = True
    profile: Optional[dict[str, Any]] = None
    patients: list[dict[str, Any]] = Field(default_factory=list)
    appointments: list[dict[str, Any]] = Field(default_factory=list)
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    payments: list[dict[str, Any]] = Field(default_factory=list)
    deletions: Optional[dict[str, list[dict[str, Any]]]] = None
    storekitTransactions: list[str] = Field(default_factory=list, max_length=20)


class ProfileUpdateRequest(BaseModel):
    profesional: Optional[dict[str, Any]] = None
    glosasBoleta: Optional[dict[str, Any]] = None
    plantillasMensajes: Optional[dict[str, str]] = None


class PatientPayload(BaseModel):
    id: Optional[str] = None
    nombre: str = Field(min_length=1, max_length=200)
    rut: str = Field(default="", max_length=32)
    direccion: str = Field(default="", max_length=250)
    adultoResponsable: str = Field(default="", max_length=200)
    telefono: str = Field(default="", max_length=40)
    correo: str = Field(default="", max_length=254)
    valorSesion: int = Field(default=35000, ge=0, le=50_000_000)
    modalidad: Literal["Presencial", "Online"] = "Presencial"
    fechaRegistro: Optional[str] = None
    fechaPrimeraSesion: Optional[str] = None
    esActivo: bool = True
    esMenorDeEdad: bool = False
    parentescoApoderado: str = Field(default="Madre", max_length=60)
    telefonoApoderado: str = Field(default="", max_length=40)
    boletaAOtro: bool = False
    nombreBoleta: str = Field(default="", max_length=200)
    rutBoleta: str = Field(default="", max_length=32)
    correoBoleta: str = Field(default="", max_length=254)


class PatientBulkCreateRequest(BaseModel):
    patients: list[PatientPayload] = Field(min_length=1, max_length=1000)


class PatientBulkDeleteRequest(BaseModel):
    patientIds: list[str] = Field(min_length=1, max_length=1000)


class PatientXlsxParseRequest(BaseModel):
    fileBase64: str = Field(min_length=8, max_length=8_000_000)


class PatientClearAllRequest(BaseModel):
    confirmText: str = Field(min_length=1, max_length=32)


class AppointmentBulkCreateRequest(BaseModel):
    pacienteID: str = Field(min_length=4, max_length=64)
    nombrePaciente: str = Field(min_length=1, max_length=200)
    dates: list[str] = Field(min_length=1, max_length=52)
    duracion: int = Field(default=60, ge=15, le=480)
    modalidad: Literal["Presencial", "Online"] = "Presencial"
    estado: Literal["Agendada", "Realizada", "Cancelada", "Inasistencia"] = "Agendada"
    cobrarInasistencia: bool = False
    notas: str = Field(default="", max_length=4000)
    linkReunion: str = Field(default="", max_length=500)
    ignoreConflict: bool = False


class AppointmentBulkStatusRequest(BaseModel):
    appointmentIds: list[str] = Field(min_length=1, max_length=500)
    estado: Literal["Agendada", "Realizada", "Cancelada", "Inasistencia"]
    cobrarInasistencia: Optional[bool] = None


class PatientDuplicateDismissRequest(BaseModel):
    patientIds: list[str] = Field(min_length=2, max_length=50)


class PatientMergeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    primaryPatientId: str = Field(
        min_length=4,
        max_length=64,
        validation_alias=AliasChoices("primaryPatientId", "primaryId"),
    )
    secondaryPatientIds: list[str] = Field(
        min_length=1,
        max_length=50,
        validation_alias=AliasChoices("secondaryPatientIds", "secondaryIds"),
    )
    fieldOverrides: Optional[dict[str, Any]] = None


class EmailNotificationRequest(BaseModel):
    to: str = Field(min_length=5, max_length=254)
    subject: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=8000)


class SendBoletaEmailRequest(BaseModel):
    correoDestino: Optional[str] = Field(default=None, max_length=254)


class ExportDocumentRequest(BaseModel):
    kind: Literal[
        "contactos_pagos_xlsx",
        "contactos_pagos_pdf",
        "pacientes_xlsx",
        "citas_xlsx",
        "pagos_xlsx",
        "paquete_completo_zip",
        "analitica_xlsx",
        "analitica_pdf",
    ]
    analytics: Optional[dict[str, Any]] = None


class AppointmentPayload(BaseModel):
    id: Optional[str] = None
    pacienteID: str = Field(min_length=4, max_length=64)
    nombrePaciente: str = Field(min_length=1, max_length=200)
    fecha: str
    duracion: int = Field(default=60, ge=15, le=480)
    modalidad: Literal["Presencial", "Online"] = "Presencial"
    estado: Literal["Agendada", "Realizada", "Cancelada", "Inasistencia"] = "Agendada"
    cobrarInasistencia: bool = False
    notas: str = Field(default="", max_length=4000)
    linkReunion: str = Field(default="", max_length=500)
    ignoreConflict: bool = False


class BlockPayload(BaseModel):
    id: Optional[str] = None
    fechaInicio: str
    duracionMinutos: int = Field(default=60, ge=15, le=1440)
    motivo: str = Field(default="Espacio no disponible", max_length=200)
    nota: str = Field(default="", max_length=1000)


class PaymentPayload(BaseModel):
    id: Optional[str] = None
    pacienteID: str = Field(min_length=4, max_length=64)
    nombrePaciente: str = Field(min_length=1, max_length=200)
    citaID: Optional[str] = None
    fecha: str
    monto: int = Field(gt=0, le=500_000_000)
    medio: str = Field(default="Transferencia bancaria", max_length=100)
    observacion: str = Field(default="", max_length=1000)
    tipoDocumento: Optional[Literal["bhe", "eboleta_exenta", "eboleta_afecta"]] = None
    tipoRetencion: Optional[Literal["emisor", "receptor", "sin_retencion"]] = None
    documentoEnviado: Optional[bool] = None
    documentoEnviadoCanal: Optional[str] = Field(default=None, max_length=80)
    documentoEnviadoFecha: Optional[str] = Field(default=None, max_length=64)


class MarkPaymentDeliveryRequest(BaseModel):
    canal: str = Field(min_length=2, max_length=80)
    fecha: Optional[str] = Field(default=None, max_length=64)


class EmitWebBHERequest(BaseModel):
    claveTributaria: str = Field(min_length=1, max_length=128)
    modoBorrador: bool = False
    enviarCorreo: bool = True
    tipoDocumento: Optional[Literal["bhe", "eboleta_exenta", "eboleta_afecta"]] = None
    tipoRetencion: Optional[Literal["emisor", "receptor", "sin_retencion"]] = None
    rutLogin: Optional[str] = Field(default=None, max_length=32)


class BookingSettingsUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    slug: Optional[str] = Field(default=None, max_length=64)
    headline: Optional[str] = Field(default=None, max_length=160)
    bio: Optional[str] = Field(default=None, max_length=800)
    timezone: Optional[str] = Field(default=None, max_length=64)
    modalities: Optional[list[str]] = None
    services: Optional[list[dict[str, Any]]] = None
    weeklySchedule: Optional[dict[str, Any]] = None
    bufferMinutes: Optional[int] = Field(default=None, ge=0, le=60)
    slotStepMinutes: Optional[int] = Field(default=None, ge=15, le=120)
    minNoticeHours: Optional[int] = Field(default=None, ge=0, le=168)
    maxAdvanceDays: Optional[int] = Field(default=None, ge=1, le=120)
    cancelNoticeHours: Optional[int] = Field(default=None, ge=-1, le=168)
    requireRut: Optional[bool] = None
    showPrices: Optional[bool] = None
    showTransferDetails: Optional[bool] = None
    showSocialLinks: Optional[bool] = None
    notifyEmail: Optional[bool] = None
    reviewsEnabled: Optional[bool] = None
    reviewsShowPublic: Optional[bool] = None
    reviewsAutoEmail: Optional[bool] = None
    reviewsEmailDelayHours: Optional[int] = Field(default=None, ge=1, le=72)


class PublicBookAppointmentRequest(BaseModel):
    startIso: str = Field(min_length=10, max_length=64)
    serviceId: Optional[str] = Field(default=None, max_length=48)
    modality: Optional[Literal["Online", "Presencial"]] = None
    patientName: str = Field(min_length=2, max_length=120)
    patientRut: str = Field(default="", max_length=32)
    patientEmail: str = Field(min_length=5, max_length=254)
    patientPhone: str = Field(min_length=6, max_length=32)
    notes: str = Field(default="", max_length=500)
    isMinor: bool = False
    guardianName: str = Field(default="", max_length=120)
    guardianPhone: str = Field(default="", max_length=32)
    website: str = Field(default="", max_length=200)


class PublicRescheduleRequest(BaseModel):
    token: str = Field(min_length=12, max_length=128)
    newStartIso: str = Field(min_length=10, max_length=64)
    modality: Optional[Literal["Online", "Presencial"]] = None


class PublicCancelRequest(BaseModel):
    token: str = Field(min_length=12, max_length=128)


class PublicReviewSubmitRequest(BaseModel):
    token: str = Field(default="", max_length=128)
    rtoken: str = Field(default="", max_length=128)
    rating: int = Field(ge=1, le=5)
    comment: str = Field(default="", max_length=1000)
    privateFeedback: str = Field(default="", max_length=1000)
    displayMode: Literal["initials", "first_name", "anonymous"] = "initials"
    website: str = Field(default="", max_length=200)


class BookingReviewModerateRequest(BaseModel):
    status: Optional[Literal["pending", "approved", "rejected"]] = None
    replyText: Optional[str] = Field(default=None, max_length=1000)


async def process_due_review_invites(
    web_store: WebStore,
    *,
    base_url: Optional[str] = None,
    now_ts: Optional[float] = None,
    limit: int = 25,
) -> int:
    """Despacha correos automáticos post-sesión invitando a pacientes a evaluar su atención."""
    claimed = web_store.claim_due_review_invites(now_ts=now_ts, limit=limit)
    if not claimed:
        return 0
    pub_base = (base_url or os.getenv("APP_PUBLIC_URL", "https://appsincronia.cl")).strip().rstrip("/")
    sent_count = 0
    for item in claimed:
        prof = item["profile"]["profesional"]
        tz_name = str(item.get("timezone") or "America/Santiago")
        fecha_txt, hora_txt = format_local_datetime_es(item["appointmentFecha"], tz_name)
        slug_q = quote(item["slug"], safe="")
        token_q = quote(item["rawToken"], safe="")
        review_url = f"{pub_base}/agendar/{slug_q}?rtoken={token_q}"
        prof_email = str(prof.get("correo") or item.get("accountEmail") or "").strip()
        ok = False
        try:
            ok, _ = await enviar_invitacion_evaluacion_post_cita(
                destinatario_paciente=item["patientEmail"],
                correo_profesional=prof_email,
                nombre_profesional=str(prof.get("nombre") or "Profesional Sincronía"),
                especialidad=str(item.get("headline") or prof.get("profesion") or ""),
                nombre_paciente=item["patientName"],
                servicio=item["serviceName"],
                fecha_texto=fecha_txt,
                hora_texto=hora_txt,
                review_url=review_url,
            )
        except Exception as exc:
            print(f"Fallo enviando invitación post-sesión ({item['bookingId']}): {exc}", flush=True)
            ok = False
        if ok:
            sent_count += 1
        elif int(item.get("attempts") or 0) < 3:
            web_store.release_review_invite_claim(item["bookingId"])
    return sent_count


_DEFAULT_REEL_PATH = (Path(__file__).resolve().parent / "web" / "assets" / "reel-gestion-diaria.mp4").resolve()
_DEFAULT_REEL_TITLE = "Así de simple es tu día a día en Sincronía"
_DEFAULT_REEL_CAPTION = (
    "Mira en 15 segundos cómo confirmas asistencias en Inicio, cobras en un toque desde Finanzas y sigues tus Estadísticas."
)
_MAX_LANDING_REEL_BYTES = 45 * 1024 * 1024


def resolve_landing_reel_custom_path() -> Path:
    explicit = os.getenv("LANDING_REEL_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return Path("/data/landing_reel_custom.mp4")
    return (Path(__file__).resolve().parent / "data" / "landing_reel_custom.mp4").resolve()


def get_landing_reel_metadata(web_store: WebStore) -> dict[str, Any]:
    custom_path = resolve_landing_reel_custom_path()
    has_custom = custom_path.is_file() and custom_path.stat().st_size > 0
    meta: dict[str, Any] = {}
    raw_cfg = web_store.get_config("landing_reel_meta")
    if raw_cfg:
        try:
            parsed = json.loads(raw_cfg)
            if isinstance(parsed, dict):
                meta = parsed
        except (TypeError, ValueError):
            pass
    default_exists = _DEFAULT_REEL_PATH.is_file() and _DEFAULT_REEL_PATH.stat().st_size > 0
    if has_custom:
        updated_at = float(meta.get("updatedAt") or custom_path.stat().st_mtime)
        size_bytes = int(custom_path.stat().st_size)
    elif default_exists:
        updated_at = float(_DEFAULT_REEL_PATH.stat().st_mtime)
        size_bytes = int(_DEFAULT_REEL_PATH.stat().st_size)
    else:
        updated_at = 0.0
        size_bytes = 0
    title = str(meta.get("title") or "").strip() if has_custom else ""
    caption = str(meta.get("caption") or "").strip() if has_custom else ""
    version_tag = int(updated_at) if updated_at else 1
    return {
        "available": has_custom or default_exists,
        "hasCustomReel": has_custom,
        "title": title or _DEFAULT_REEL_TITLE,
        "caption": caption or _DEFAULT_REEL_CAPTION,
        "updatedAt": updated_at,
        "sizeBytes": size_bytes,
        "videoUrl": f"/media/reel-dia-a-dia.mp4?v={version_tag}",
        "posterUrl": "/assets/reel-gestion-poster.jpg" if not has_custom else "",
    }


def _inactivity_stage_copy(stage: str) -> dict[str, Any]:
    if stage == "add_patients":
        return {
            "asunto": "Sincronía: inicia tu gestión agregando tu primer paciente",
            "titulo": "Da el primer paso en tu consulta",
            "mensaje": (
                "Pasaron más de 48 horas desde tu último ingreso y tu consulta aún espera para despegar. "
                "Agregar tu primer paciente o importar tu listado te toma menos de dos minutos."
            ),
            "pasos": [
                "Agrega tu primer paciente o importa tu planilla Excel/CSV sin digitar uno a uno.",
                "Configura tu horario y activa tu Sitio Personal de Reservas.",
                "Aprovecha tus 30 días gratis de Sincronía PRO para emitir boletas SII.",
            ],
            "ctaTexto": "Agregar primer paciente",
            "ctaPath": "/app/?tab=pacientes",
            "pushTitle": "Sincronía: agrega tu primer paciente",
            "pushBody": "Inicia tu gestión hoy agregando pacientes o importando tu planilla Excel/CSV.",
        }
    if stage == "first_appointment":
        return {
            "asunto": "Sincronía: agenda tu próxima cita o activa reservas online",
            "titulo": "Tus pacientes están listos: organiza tu agenda",
            "mensaje": (
                "Ya cargaste pacientes en Sincronía, pero llevas 48 horas sin registrar actividad. "
                "Agenda tu primera cita o comparte tu link de reservas para que agenden contigo 24/7."
            ),
            "pasos": [
                "Crea tu próxima cita en Agenda (Presencial u Online).",
                "Comparte tu Sitio Personal de Reservas para recibir reservas sin topes.",
                "Envía recordatorios por WhatsApp o correo en un clic.",
            ],
            "ctaTexto": "Ir a mi Agenda",
            "ctaPath": "/app/?tab=agenda",
            "pushTitle": "Sincronía: organiza tu agenda",
            "pushBody": "Agenda una cita o activa tu Sitio Personal de Reservas en Sincronía.",
        }
    if stage == "emit_boletas":
        return {
            "asunto": "Sincronía: registra cobros y emite boletas SII en segundos",
            "titulo": "Mantén tus cobros y boletas al día",
            "mensaje": (
                "Llevas más de 48 horas sin entrar a Sincronía. Recuerda registrar los pagos de tus sesiones "
                "y emitir tus boletas SII directamente sin perder tiempo en trámites."
            ),
            "pasos": [
                "Marca tus atenciones realizadas y registra pagos pendientes.",
                "Emite tu Boleta de Honorarios o Boleta SII y envíala en PDF al paciente.",
                "Revisa tus ingresos y montos por cobrar en Resumen.",
            ],
            "ctaTexto": "Ir a Cobros y SII",
            "ctaPath": "/app/?tab=cobros",
            "pushTitle": "Sincronía: cobros y boletas SII",
            "pushBody": "Registra pagos recientes y emite tus boletas SII en un par de clics.",
        }
    return {
        "asunto": "Sincronía: tu consulta te espera — revisa agenda y boletas",
        "titulo": "¿Revisamos la gestión de tu semana?",
        "mensaje": (
            "Pasaron 48 horas desde tu última actividad en Sincronía. Pasa un momento para revisar tus próximas "
            "citas, confirmaciones y boletas del mes."
        ),
        "pasos": [
            "Revisa tus sesiones programadas para hoy y mañana.",
            "Confirma pagos pendientes o boletas por emitir.",
            "Actualiza tus horarios disponibles si abriste nuevos cupos.",
        ],
        "ctaTexto": "Abrir Sincronía",
        "ctaPath": "/app/",
        "pushTitle": "Tu consulta te espera en Sincronía",
        "pushBody": "Llevas 48 h sin pasar: revisa tu agenda, pacientes y boletas SII.",
    }


async def process_due_inactivity_reminders(
    web_store: WebStore,
    *,
    base_url: Optional[str] = None,
    now_ts: Optional[float] = None,
    inactivity_hours: Optional[float] = None,
    limit: int = 40,
) -> dict[str, int]:
    """Despacha recordatorios por Correo y Web Push a cuentas con >= 48h de inactividad."""
    hours_val = inactivity_hours if inactivity_hours is not None else float(
        _env_int("INACTIVITY_REMINDER_HOURS", 48, minimum=1)
    )
    min_repeat = float(_env_int("INACTIVITY_REPEAT_HOURS", 120, minimum=24))
    claims = web_store.claim_due_inactivity_reminders(
        now_ts=now_ts,
        inactivity_hours=hours_val,
        min_repeat_hours=min_repeat,
        limit=limit,
    )
    summary = {"claimed": len(claims), "emails_sent": 0, "pushes_sent": 0, "released": 0}
    if not claims:
        return summary

    pub_base = (base_url or os.getenv("APP_PUBLIC_URL", "https://appsincronia.cl")).strip().rstrip("/")
    vapid_keys = None
    if any(c["pushSubscriptions"] for c in claims):
        vapid_keys = get_or_create_vapid_keys(web_store)

    for item in claims:
        copy = _inactivity_stage_copy(item["stage"])
        cta_url = f"{pub_base}{copy['ctaPath']}"
        unsub_url = f"{pub_base}/api/v1/web/notifications/unsubscribe?token={quote(item['unsubscribeToken'], safe='')}"
        delivered = False

        if item["emailEnabled"]:
            try:
                ok_mail, _ = await enviar_recordatorio_inactividad_48h(
                    destinatario=item["email"],
                    nombre_profesional=item["fullName"],
                    asunto=copy["asunto"],
                    titulo=copy["titulo"],
                    mensaje_principal=copy["mensaje"],
                    pasos_sugeridos=copy["pasos"],
                    cta_texto=copy["ctaTexto"],
                    cta_url=cta_url,
                    unsubscribe_url=unsub_url,
                )
            except Exception as exc:
                print(f"Fallo enviando recordatorio 48h email ({item['userId']}): {exc}", flush=True)
                ok_mail = False
            if ok_mail:
                summary["emails_sent"] += 1
                delivered = True

        if item["pushSubscriptions"] and vapid_keys is not None:
            for sub in item["pushSubscriptions"]:
                try:
                    status, _code, _detail = await send_web_push_notification(
                        subscription=sub,
                        payload={
                            "title": copy["pushTitle"],
                            "body": copy["pushBody"],
                            "url": copy["ctaPath"],
                            "tag": f"sincronia-inactivity-{item['stage']}",
                        },
                        vapid_private_pem=vapid_keys["privatePem"],
                        vapid_public_key_b64u=vapid_keys["publicKeyB64u"],
                    )
                except Exception as exc:
                    print(f"Fallo enviando Web Push 48h ({item['userId']}): {exc}", flush=True)
                    status = "error"
                if status == "sent":
                    summary["pushes_sent"] += 1
                    delivered = True
                elif status == "gone":
                    web_store.deactivate_push_subscription(endpoint=sub["endpoint"], user_id=item["userId"])

        if not delivered:
            web_store.release_inactivity_claim(item["reminderId"])
            summary["released"] += 1

    return summary


class AnnulWebBHERequest(BaseModel):
    claveTributaria: str = Field(default="", max_length=128)
    motivo: Literal["error_digitacion", "no_pago", "no_prestacion"] = "error_digitacion"
    soloRegistroLocal: bool = False
    rutLogin: Optional[str] = Field(default=None, max_length=32)


class MercadoPagoCheckoutRequest(BaseModel):
    planId: Literal["mensual", "semestral", "anual"]


class MercadoPagoConfirmRequest(BaseModel):
    paymentId: str = Field(min_length=1, max_length=64)


class GooglePlayVerifyRequest(BaseModel):
    productId: str = Field(min_length=3, max_length=128)
    purchaseToken: str = Field(min_length=10, max_length=2048)


class PromoRedeemRequest(BaseModel):
    code: str = Field(min_length=3, max_length=40)


class AdminPromoUpsertRequest(BaseModel):
    code: str = Field(min_length=3, max_length=32)
    days: int = Field(default=30, ge=1, le=366)
    maxUses: Optional[int] = Field(default=None, ge=1, le=100000)
    expiresInDays: Optional[int] = Field(default=None, ge=1, le=3650)
    active: bool = True
    note: str = Field(default="", max_length=200)


class CalendarSettingsUpdateRequest(BaseModel):
    feedEnabled: Optional[bool] = None
    privacyMode: Optional[Literal["detailed", "initials", "private"]] = None
    includeBlocks: Optional[bool] = None
    googleCalendarId: Optional[str] = Field(default=None, max_length=256)
    googleCalendarName: Optional[str] = Field(default=None, max_length=256)
    googleTwoWay: Optional[bool] = None
    googleBusyCalendarIds: Optional[list[str]] = Field(default=None, max_length=50)


class GoogleCalendarOAuthStartRequest(BaseModel):
    platform: Literal["web", "ios", "android"] = "web"


def _strip_accents_lower(text: str) -> str:
    norm = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn").lower()


def _sugerir_prestacion(profesion: str) -> str:
    limpia = profesion.strip()
    if not limpia:
        return "ATENCIÓN CLÍNICA"
    lower = _strip_accents_lower(limpia)
    if "terap" in lower and "ocupacional" in lower:
        return "TERAPIA OCUPACIONAL"
    for clave, prestacion in _PRESTACION_MAP:
        if clave in lower:
            return prestacion
    return limpia.upper()


def _construir_glosa(profile_bundle: dict[str, Any], modalidad: str, fecha_iso: str) -> str:
    prof = profile_bundle["profesional"]
    glosas = profile_bundle["glosasBoleta"]
    online = _strip_accents_lower(modalidad).find("online") >= 0 or "tele" in _strip_accents_lower(modalidad)
    mod_upper = "ONLINE" if online else "PRESENCIAL"
    plantilla = glosas["plantillaOnline"] if online else glosas["plantillaPresencial"]

    custom_prest = str(glosas.get("prestacionPersonalizada") or "").strip()
    prestacion = custom_prest.upper() if custom_prest else _sugerir_prestacion(prof.get("profesion", ""))
    rut_base = (prof.get("rutSII") or prof.get("rutBanco") or "").replace(".", "").strip()
    nombre_prof = str(prof.get("nombre") or "").strip().upper()

    try:
        norm_iso = fecha_iso[:-1] + "+00:00" if fecha_iso.endswith("Z") else fecha_iso
        fecha_fmt = datetime.fromisoformat(norm_iso).strftime("%d/%m/%Y")
    except ValueError:
        fecha_fmt = datetime.now(timezone.utc).strftime("%d/%m/%Y")

    res = str(plantilla)
    if not rut_base:
        res = res.replace("RUT {rut}", "")
    res = (
        res.replace("{prestacion}", prestacion)
        .replace("{modalidad}", mod_upper)
        .replace("{fecha}", fecha_fmt)
        .replace("{profesional}", nombre_prof)
        .replace("{rut}", rut_base)
    )
    norm_res = _strip_accents_lower(res)
    if glosas.get("incluirModalidadAutomatica", True) and not any(
        w in norm_res for w in ("presencial", "online", "tele", "virtual")
    ):
        res = f"{res} ({mod_upper})"
    return " ".join(res.split())[:300] or "ATENCION PROFESIONAL"


def _resolver_receptor_fiscal(patient: dict[str, Any]) -> dict[str, Any]:
    es_menor = bool(patient.get("esMenorDeEdad"))
    boleta_a_otro = bool(patient.get("boletaAOtro"))
    if es_menor or boleta_a_otro:
        nombre = (
            str(patient.get("nombreBoleta") or "").strip()
            or (str(patient.get("adultoResponsable") or "").strip() if es_menor else "")
            or str(patient.get("nombre") or "").strip()
        )
        rut = str(patient.get("rutBoleta") or "").strip() or str(patient.get("rut") or "").strip()
        correo = str(patient.get("correoBoleta") or "").strip() or str(patient.get("correo") or "").strip()
        return {
            "nombre": nombre,
            "rut": rut,
            "correo": correo,
            "direccion": str(patient.get("direccion") or "").strip() or "Santiago",
            "esApoderado": True,
        }
    return {
        "nombre": str(patient.get("nombre") or "").strip(),
        "rut": str(patient.get("rut") or "").strip(),
        "correo": str(patient.get("correo") or "").strip(),
        "direccion": str(patient.get("direccion") or "").strip() or "Santiago",
        "esApoderado": False,
    }


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return max(minimum, int(raw)) if raw else default
    except ValueError:
        return default


def build_web_router(
    *,
    get_store: Callable[[], Any],
    get_web_store: Callable[[], WebStore],
    process_emission: Callable[..., Any],
    run_annulment: Callable[..., Any],
    admit_browser: Callable[[], Any],
    check_sii_lockout: Callable[[str], None],
    record_sii_result: Callable[[str, str], None],
    enforce_bhe_rate_limit: Callable[[AuthenticatedPrincipal, str, str], Any],
    enforce_api_rate_limit: Callable[[AuthenticatedPrincipal, str], Any],
    emit_request_model: Any,
    rate_limiter: SlidingWindowRateLimiter,
    jwt_ttl_seconds: int = 43200,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/web", tags=["Web & Android"])

    def _jwt_secret() -> str:
        secret = os.getenv("JWT_SECRET_KEY", "").strip()
        if not secret:
            raise HTTPException(status_code=503, detail="JWT_SECRET_KEY no configurada en el servidor.")
        return secret

    def _ensure_review_pro(account: WebAccountRecord, web_store: WebStore) -> WebAccountRecord:
        raw_emails = os.getenv("REVIEW_PRO_EMAILS", "").strip()
        if not raw_emails:
            return account
        allowed = {item.strip().lower() for item in raw_emails.split(",") if item.strip()}
        if account.email.strip().lower() in allowed and (account.plan != "pro" or account.plan_source == "trial"):
            updated = web_store.set_account_plan(
                user_id=account.user_id,
                plan="pro",
                plan_product_id="com.felipe.consulta360.pro.anual",
                plan_source="review_demo",
                plan_expires_at=None,
            )
            if updated is not None:
                return updated
        return account

    def _serialize_quota_payload(quota: Any) -> dict[str, Any]:
        return {
            "plan": quota.plan,
            "periodo": quota.periodo,
            "limit": quota.limit,
            "used": quota.used,
            "remaining": quota.remaining,
            "can_emit": quota.can_emit,
            "annul_limit": quota.annul_limit,
            "annul_used": quota.annul_used,
            "annul_remaining": quota.annul_remaining,
            "can_annul": quota.can_annul,
        }

    def _serialize_session_payload(account: WebAccountRecord, store: Any, web_store: WebStore) -> dict[str, Any]:
        account = web_store.get_account_by_id(account.user_id) or account
        account = _ensure_review_pro(account, web_store)
        profile_bundle = web_store.get_profile(account.user_id)
        rut_sii = profile_bundle["profesional"].get("rutSII", "")
        rut_fmt = formatear_rut_api(rut_sii) if rut_sii and es_rut_valido(rut_sii) else ""
        effective_web_ttl = _env_int("WEB_JWT_TTL_SECONDS", max(jwt_ttl_seconds, 30 * 86400))
        token, expires_at = crear_jwt_sesion(
            user_id=account.user_id,
            device_id=account.device_scope_id,
            rut_emisor=rut_fmt,
            plan=account.plan,
            plan_expires_at=account.plan_expires_at,
            secret=_jwt_secret(),
            ttl_seconds=effective_web_ttl,
        )
        free_limit = _env_int("FREE_MONTHLY_BHE_LIMIT", 0, minimum=0)
        free_annul_limit = _env_int("FREE_MONTHLY_ANNUL_LIMIT", free_limit, minimum=0)
        quota = store.get_quota_status(
            device_id=account.device_scope_id,
            rut_emisor=rut_fmt,
            plan=account.plan,
            plan_expires_at=account.plan_expires_at,
            free_limit=free_limit,
            free_annul_limit=free_annul_limit,
        )
        promo_status = account.promo_pricing_status()
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_at": expires_at,
            "account": {
                "userId": account.user_id,
                "email": account.email,
                "fullName": account.full_name,
                "hasPassword": account.has_password,
                "plan": quota.plan,
                "planProductId": account.plan_product_id,
                "planSource": account.plan_source,
                "planExpiresAt": account.plan_expires_at,
                "trialDaysRemaining": account.trial_days_remaining(),
                "trialBlockedReason": account.trial_blocked_reason,
                "promoPricingEligible": promo_status["eligible"] and is_launch_promo_active(),
                "promoMonthsRemaining": promo_status["monthsRemaining"] if is_launch_promo_active() else 0,
                "promoUntil": promo_status["promoUntil"],
                "attribution": account.attribution_summary(),
            },
            "quota": _serialize_quota_payload(quota),
            "profile": profile_bundle,
        }

    def _require_web_user(
        request: Request,
        response: Response,
        authorization: Optional[str],
    ) -> tuple[AuthenticatedPrincipal, WebAccountRecord]:
        store = get_store()
        web_store = get_web_store()
        principal = autenticar_bhe(
            store,
            x_api_key=None,
            authorization=authorization,
            x_admin_key=None,
            web_store=web_store,
        )
        if principal.auth_mode != "web_jwt":
            raise HTTPException(status_code=401, detail="Se requiere iniciar sesión con una cuenta web Sincronía.")
        account = web_store.get_account_by_id(principal.user_id)
        if account is None:
            raise HTTPException(status_code=401, detail="Cuenta no encontrada o sesión expirada.")
        web_store.touch_user_seen(account.user_id)
        rate_res = enforce_api_rate_limit(principal, extraer_ip_cliente(request))
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v
        return principal, account

    def _apply_apple_transactions(
        account: WebAccountRecord,
        transactions: list[str],
        web_store: WebStore,
    ) -> tuple[WebAccountRecord, bool]:
        if not transactions:
            return account, False
        expected_bundle = os.getenv("APPLE_BUNDLE_ID", "com.felipe.consulta360").strip() or "com.felipe.consulta360"
        entitlement = seleccionar_mejor_entitlement(
            transactions,
            expected_bundle_id=expected_bundle,
        )
        if entitlement is None:
            return account, False
        prev_source = account.plan_source
        updated, synced = web_store.sync_apple_entitlement(account.user_id, entitlement)
        if synced and updated is not None and prev_source != "apple_storekit":
            web_store.record_paid_promo_cycle(user_id=updated.user_id, plan_id=updated.plan_product_id)
            updated = web_store.get_account_by_id(updated.user_id) or updated
        return (updated or account), synced

    # --- Auth Endpoints ---
    @router.post("/auth/register")
    async def web_register(req: RegisterRequest, request: Request, response: Response):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_auth:{client_ip}",
            limit=_env_int("RATE_LIMIT_AUTH_PER_5MIN", 20),
            window_seconds=300,
            mensaje="Demasiados intentos de registro desde esta red.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        email_clean = validar_email_opcional(req.email, "email")
        if not email_clean:
            raise HTTPException(status_code=422, detail="Ingresa un correo electrónico válido.")
        full_name = limpiar_y_validar_texto_linea(req.fullName, "fullName")

        web_store = get_web_store()
        attr_raw = req.attribution.model_dump(exclude_none=True) if req.attribution else None
        attr_data = _enrich_attribution_from_request(attr_raw, request)
        account = web_store.register_email_account(
            email_clean,
            req.password,
            full_name=full_name,
            attribution=attr_data,
        )
        if account is None:
            if web_store.email_without_password_exists(email_clean):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Ya existe una cuenta registrada con ese correo (creada con Google o sin contraseña). "
                        "En vez de crear cuenta nueva, entra usando 'Código' / 'Código correo' o 'Continuar con Google' "
                        "para sincronizar tus datos."
                    ),
                )
            raise HTTPException(
                status_code=409,
                detail=(
                    "Ya existe una cuenta registrada con ese correo. "
                    "Entra usando 'Entrar' / 'Iniciar Sesión' (o 'Código') con ese mismo correo para sincronizar tus datos."
                ),
            )
        return _serialize_session_payload(account, get_store(), web_store)

    @router.post("/auth/login")
    async def web_login(req: LoginRequest, request: Request, response: Response):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_auth:{client_ip}",
            limit=_env_int("RATE_LIMIT_AUTH_PER_5MIN", 20),
            window_seconds=300,
            mensaje="Demasiados intentos de inicio de sesión desde esta red.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        email_clean = validar_email_opcional(req.email, "email")
        if not email_clean:
            raise HTTPException(status_code=422, detail="Ingresa un correo electrónico válido.")

        web_store = get_web_store()
        account = web_store.authenticate_email(email_clean, req.password)
        if account is None:
            if web_store.email_without_password_exists(email_clean):
                raise HTTPException(
                    status_code=401,
                    detail="Esta cuenta se creó con Google o sin contraseña. Entra usando 'Código al correo' o 'Continuar con Google'.",
                )
            raise HTTPException(status_code=401, detail="Correo o contraseña incorrectos.")
        return _serialize_session_payload(account, get_store(), web_store)

    @router.post("/auth/google")
    async def web_google_auth(req: GoogleAuthRequest, request: Request, response: Response):
        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        if not client_id:
            raise HTTPException(
                status_code=503,
                detail="Inicio de sesión con Google aún no configurado (falta GOOGLE_OAUTH_CLIENT_ID en Railway).",
            )
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_auth:{client_ip}",
            limit=_env_int("RATE_LIMIT_AUTH_PER_5MIN", 20),
            window_seconds=300,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": req.idToken})
        if resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Token de Google inválido o expirado.")
        info = resp.json()
        if info.get("aud") != client_id or str(info.get("email_verified")).lower() != "true":
            raise HTTPException(status_code=401, detail="El token de Google no corresponde a Sincronía o no está verificado.")
        email = validar_email_opcional(str(info.get("email") or ""), "email")
        sub = str(info.get("sub") or "").strip()
        if not email or not sub:
            raise HTTPException(status_code=401, detail="No se pudo obtener el correo verificado desde Google.")
        attr_raw = req.attribution.model_dump(exclude_none=True) if req.attribution else None
        attr_data = _enrich_attribution_from_request(attr_raw, request)
        account = get_web_store().upsert_google_account(
            email=email,
            google_sub=sub,
            full_name=str(info.get("name") or "").strip(),
            attribution=attr_data,
        )
        return _serialize_session_payload(account, get_store(), get_web_store())

    @router.post("/auth/email-code/request")
    async def request_web_email_code(req: EmailCodeRequest, request: Request, response: Response):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_otp_req:{client_ip}",
            limit=_env_int("RATE_LIMIT_OTP_REQ_PER_5MIN", 8),
            window_seconds=300,
            mensaje="Demasiadas solicitudes de código desde esta red. Intenta en unos minutos.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        email_clean = validar_email_opcional(req.email, "email")
        if not email_clean:
            raise HTTPException(status_code=422, detail="Ingresa un correo electrónico válido.")
        full_name = limpiar_y_validar_texto_linea(req.fullName, "fullName")

        web_store = get_web_store()
        try:
            code = web_store.create_email_code(email_clean, full_name=full_name)
        except AuthCodeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        ok, detail = await enviar_codigo_acceso_email(destinatario=email_clean, codigo=code, expiracion_minutos=15)
        if not ok:
            raise HTTPException(
                status_code=503,
                detail=f"No pudimos enviar el código al correo en este momento ({detail}).",
            )
        return {
            "ok": True,
            "email": email_clean,
            "expiresInMinutes": 15,
            "mensaje": f"Enviamos un código de 6 dígitos a {email_clean}.",
        }

    @router.post("/auth/email-code/verify")
    async def verify_web_email_code(req: EmailCodeVerifyRequest, request: Request, response: Response):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_auth:{client_ip}",
            limit=_env_int("RATE_LIMIT_AUTH_PER_5MIN", 20),
            window_seconds=300,
            mensaje="Demasiados intentos de verificación desde esta red.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        email_clean = validar_email_opcional(req.email, "email")
        if not email_clean:
            raise HTTPException(status_code=422, detail="Ingresa un correo electrónico válido.")
        full_name = limpiar_y_validar_texto_linea(req.fullName, "fullName")

        web_store = get_web_store()
        attr_raw = req.attribution.model_dump(exclude_none=True) if req.attribution else None
        attr_data = _enrich_attribution_from_request(attr_raw, request)
        try:
            account = web_store.verify_email_code(
                email_clean,
                req.code,
                full_name=full_name,
                attribution=attr_data,
            )
        except AuthCodeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return _serialize_session_payload(account, get_store(), web_store)

    @router.post("/auth/password")
    async def set_web_password(
        req: SetPasswordRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        try:
            updated = web_store.set_account_password(
                user_id=account.user_id,
                new_password=req.newPassword,
                current_password=req.currentPassword,
            )
        except AuthCodeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return {"ok": True, "hasPassword": updated.has_password}

    @router.get("/auth/me")
    async def web_me(request: Request, response: Response, authorization: Optional[str] = Header(default=None)):
        _, account = _require_web_user(request, response, authorization)
        return _serialize_session_payload(account, get_store(), get_web_store())

    @router.delete("/account")
    async def web_delete_account(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        deleted = get_web_store().delete_account(account.user_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="La cuenta ya fue eliminada o no existe.")
        return {"ok": True, "deletedUserId": account.user_id}

    # --- Perfil ---
    @router.get("/profile")
    async def get_web_profile(request: Request, response: Response, authorization: Optional[str] = Header(default=None)):
        _, account = _require_web_user(request, response, authorization)
        return get_web_store().get_profile(account.user_id)

    @router.put("/profile")
    async def put_web_profile(
        req: ProfileUpdateRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        if req.profesional:
            if req.profesional.get("correo"):
                validar_email_opcional(str(req.profesional["correo"]), "correo")
            foto_raw = str(req.profesional.get("fotoDataBase64") or "")
            if len(foto_raw) > 650_000:
                raise HTTPException(status_code=422, detail="La foto de perfil excede el tamaño máximo permitido (450 KB).")
            for rut_field in ("rutSII", "rutBanco", "rutRepresentanteSII"):
                val = str(req.profesional.get(rut_field) or "").strip()
                if val and not es_rut_valido(val):
                    raise HTTPException(status_code=422, detail=f"El {rut_field} ingresado no es válido.")
        return get_web_store().update_profile(
            account.user_id,
            profesional=req.profesional,
            glosas_boleta=req.glosasBoleta,
            plantillas_mensajes=req.plantillasMensajes,
        )

    # --- Pacientes ---
    def _validate_patient_payload(req: PatientPayload) -> None:
        if req.rut.strip() and not es_rut_valido(req.rut):
            raise HTTPException(status_code=422, detail=f"El RUT del paciente ({req.nombre}) no es válido.")
        if req.rutBoleta.strip() and not es_rut_valido(req.rutBoleta):
            raise HTTPException(status_code=422, detail=f"El RUT del receptor/apoderado ({req.nombre}) no es válido.")
        validar_email_opcional(req.correo, "correo")
        validar_email_opcional(req.correoBoleta, "correoBoleta")

    def _extract_rows_from_xlsx_bytes(data: bytes) -> list[list[str]]:
        if len(data) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="El archivo Excel excede el tamaño máximo permitido (5 MB).")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise HTTPException(status_code=422, detail="El archivo no es un Excel .xlsx válido.") from exc

        with zf:
            infos = zf.infolist()
            if len(infos) > 512 or sum(i.file_size for i in infos) > 30 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="El archivo Excel excede el límite permitido de contenido.")
            names = set(zf.namelist())
            sheet_candidates = sorted(
                (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
                key=lambda s: (0 if s == "xl/worksheets/sheet1.xml" else 1, s),
            )
            if not sheet_candidates:
                raise HTTPException(status_code=422, detail="No se encontró ninguna hoja de cálculo dentro del .xlsx.")

            def _read_xml_limited(entry_name: str) -> ET.Element:
                info = zf.getinfo(entry_name)
                if info.file_size > 15 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="El contenido XML del archivo Excel es demasiado grande.")
                raw_xml = zf.read(entry_name)
                return ET.fromstring(raw_xml)

            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                sst_root = _read_xml_limited("xl/sharedStrings.xml")
                for si in sst_root.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        chunks = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                        shared_strings.append("".join(chunks))

            sheet_root = _read_xml_limited(sheet_candidates[0])
            rows_out: list[list[str]] = []
            for row_el in sheet_root.iter():
                if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                    continue
                if len(rows_out) >= 1500:
                    break
                cells_map: dict[int, str] = {}
                max_col = -1
                seq_col = 0
                for c_el in row_el:
                    if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                        continue
                    ref = str(c_el.attrib.get("r") or "").strip()
                    col_match = re.match(r"([A-Za-z]+)", ref)
                    if col_match:
                        col_idx = 0
                        for ch in col_match.group(1).upper():
                            col_idx = col_idx * 26 + (ord(ch) - ord("A") + 1)
                        col_idx -= 1
                    else:
                        col_idx = seq_col
                    seq_col = col_idx + 1
                    cell_type = c_el.attrib.get("t", "")
                    val_text = ""
                    if cell_type == "inlineStr":
                        val_text = "".join(
                            t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t"
                        )
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                        raw_v = (v_el.text or "").strip() if v_el is not None else ""
                        if cell_type == "s" and raw_v.isdigit():
                            idx_ss = int(raw_v)
                            val_text = shared_strings[idx_ss] if 0 <= idx_ss < len(shared_strings) else ""
                        elif cell_type == "b":
                            val_text = "Si" if raw_v == "1" else "No"
                        else:
                            val_text = raw_v
                    cells_map[col_idx] = val_text.strip()
                    if col_idx > max_col:
                        max_col = col_idx
                if max_col >= 0:
                    row_list = [cells_map.get(i, "") for i in range(max_col + 1)]
                    if any(cell for cell in row_list):
                        rows_out.append(row_list)
            return rows_out

    @router.get("/patients")
    async def list_web_patients(request: Request, response: Response, authorization: Optional[str] = Header(default=None)):
        _, account = _require_web_user(request, response, authorization)
        return {"items": get_web_store().list_patients(account.user_id)}

    @router.post("/patients")
    async def create_web_patient(
        req: PatientPayload,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        _validate_patient_payload(req)
        web_store = get_web_store()
        if req.rut.strip():
            dup = web_store.find_duplicate_patient_by_rut(
                account.user_id,
                req.rut,
                exclude_id=req.id,
            )
            if dup is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"Ya existe un paciente registrado con este RUT: {dup['nombre']}.",
                )
        return web_store.upsert_patient(account.user_id, req.model_dump())

    @router.post("/patients/parse-xlsx")
    async def parse_web_patients_xlsx(
        req: PatientXlsxParseRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _require_web_user(request, response, authorization)
        try:
            raw_bytes = base64.b64decode(req.fileBase64.strip(), validate=True)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="El archivo Excel enviado no es válido.") from exc
        return {"rows": _extract_rows_from_xlsx_bytes(raw_bytes)}

    @router.post("/patients/bulk")
    async def bulk_create_web_patients(
        req: PatientBulkCreateRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        for p in req.patients:
            _validate_patient_payload(p)
        result = get_web_store().bulk_create_patients(
            account.user_id,
            [p.model_dump() for p in req.patients],
        )
        return {"ok": True, **result}

    @router.post("/patients/bulk-delete")
    async def bulk_delete_web_patients(
        req: PatientBulkDeleteRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        deleted_count = get_web_store().bulk_delete_patients(account.user_id, req.patientIds)
        return {"ok": True, "deletedCount": deleted_count}

    @router.post("/patients/clear-all")
    async def clear_all_web_patients(
        req: PatientClearAllRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        if req.confirmText.strip().upper() != "ELIMINAR":
            raise HTTPException(status_code=422, detail="Escribe exactamente ELIMINAR para confirmar.")
        deleted_count = get_web_store().clear_all_patients(account.user_id)
        return {"ok": True, "deletedCount": deleted_count}

    @router.get("/patients/duplicates")
    async def list_web_patient_duplicates(
        request: Request,
        response: Response,
        includeDismissed: bool = False,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        groups = get_web_store().list_duplicate_patient_groups(account.user_id, include_dismissed=includeDismissed)
        return {"groups": groups}

    @router.post("/patients/duplicates/dismiss")
    async def dismiss_web_patient_duplicates(
        req: PatientDuplicateDismissRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        try:
            sig = get_web_store().dismiss_duplicate_patient_group(account.user_id, req.patientIds)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "signature": sig}

    @router.post("/patients/merge")
    async def merge_web_patients(
        req: PatientMergeRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        try:
            result = get_web_store().merge_patients(
                account.user_id,
                req.primaryPatientId,
                req.secondaryPatientIds,
                field_overrides=req.fieldOverrides,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, **result}

    @router.put("/patients/{patient_id}")
    async def update_web_patient(
        patient_id: str,
        req: PatientPayload,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        _validate_patient_payload(req)
        web_store = get_web_store()
        if req.rut.strip():
            dup = web_store.find_duplicate_patient_by_rut(
                account.user_id,
                req.rut,
                exclude_id=patient_id,
            )
            if dup is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"Ya existe otro paciente registrado con este RUT: {dup['nombre']}.",
                )
        return web_store.upsert_patient(account.user_id, req.model_dump(), patient_id=patient_id)

    @router.delete("/patients/{patient_id}")
    async def delete_web_patient(
        patient_id: str,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        deleted = get_web_store().delete_patient(account.user_id, patient_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Paciente no encontrado.")
        return {"ok": True}

    def _public_base_url() -> str:
        return os.getenv("APP_PUBLIC_URL", "https://appsincronia.cl").strip().rstrip("/")

    def _web_app_base_url() -> str:
        pub = _public_base_url()
        return (os.getenv("WEB_APP_URL", "").strip() or f"{pub}/app").rstrip("/")

    def _schedule_google_calendar_sync(background_tasks: BackgroundTasks, web_store: WebStore, user_id: str) -> None:
        settings = web_store.get_calendar_settings(user_id)
        if settings.get("googleConnected") and not is_google_reconnect_error(settings.get("googleLastError")):
            background_tasks.add_task(
                sync_user_google_calendar,
                web_store,
                user_id,
                skip_if_reconnect_required=True,
            )

    # --- Agenda: Citas y Bloqueos ---
    @router.get("/appointments")
    async def list_web_appointments(request: Request, response: Response, authorization: Optional[str] = Header(default=None)):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        return {
            "items": web_store.list_appointments(account.user_id),
            "blocks": web_store.list_blocks(account.user_id),
            "externalEvents": web_store.list_external_calendar_events(account.user_id),
        }

    @router.post("/appointments")
    async def create_web_appointment(
        req: AppointmentPayload,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        if not req.ignoreConflict and req.estado != "Cancelada":
            conflict = web_store.find_time_conflict(account.user_id, req.fecha, req.duracion)
            if conflict:
                raise HTTPException(status_code=409, detail=conflict)
        created = web_store.upsert_appointment(account.user_id, req.model_dump())
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return created

    @router.post("/appointments/bulk")
    async def bulk_create_web_appointments(
        req: AppointmentBulkCreateRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        if not req.ignoreConflict and req.estado != "Cancelada":
            for dt_iso in req.dates:
                conflict = web_store.find_time_conflict(account.user_id, dt_iso, req.duracion)
                if conflict:
                    fecha_lbl = dt_iso[:10]
                    raise HTTPException(status_code=409, detail=f"{fecha_lbl}: {conflict}")
        created = web_store.bulk_create_appointments(
            account.user_id,
            req.model_dump(exclude={"dates", "ignoreConflict"}),
            req.dates,
        )
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return {"ok": True, "created": created, "createdCount": len(created)}

    @router.post("/appointments/bulk-status")
    async def bulk_update_web_appointments_status(
        req: AppointmentBulkStatusRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        try:
            updated = web_store.bulk_update_appointments_status(
                account.user_id,
                req.appointmentIds,
                req.estado,
                cobrar_inasistencia=req.cobrarInasistencia,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return {"ok": True, "updated": updated, "updatedCount": len(updated)}

    @router.post("/notifications/email")
    async def send_web_notification_email(
        req: EmailNotificationRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        email_dest = validar_email_opcional(req.to, "to")
        if not email_dest:
            raise HTTPException(status_code=422, detail="El paciente no tiene un correo válido configurado.")
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_email:{account.user_id}:{client_ip}",
            limit=_env_int("RATE_LIMIT_WEB_EMAIL_PER_5MIN", 30),
            window_seconds=300,
            mensaje="Límite temporal de envío de correos alcanzado. Intenta nuevamente en unos minutos.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        prof = get_web_store().get_profile(account.user_id)["profesional"]
        ok, detail = await enviar_mensaje_paciente_email(
            destinatario=email_dest,
            asunto=req.subject,
            mensaje=req.message,
            nombre_profesional=prof.get("nombre") or account.full_name or "Sincronía Salud",
            reply_to=prof.get("correo") or account.email,
        )
        if not ok:
            raise HTTPException(status_code=503, detail=detail)
        return {"ok": True, "email": email_dest, "mensaje": detail}

    @router.put("/appointments/{appointment_id}")
    async def update_web_appointment(
        appointment_id: str,
        req: AppointmentPayload,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        if not req.ignoreConflict and req.estado != "Cancelada":
            conflict = web_store.find_time_conflict(
                account.user_id, req.fecha, req.duracion, exclude_appointment_id=appointment_id
            )
            if conflict:
                raise HTTPException(status_code=409, detail=conflict)
        updated = web_store.upsert_appointment(account.user_id, req.model_dump(), appointment_id=appointment_id)
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return updated

    @router.delete("/appointments/{appointment_id}")
    async def delete_web_appointment(
        appointment_id: str,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        if not web_store.delete_appointment(account.user_id, appointment_id):
            raise HTTPException(status_code=404, detail="Cita no encontrada.")
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return {"ok": True}

    @router.post("/blocks")
    async def create_web_block(
        req: BlockPayload,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        created = web_store.upsert_block(account.user_id, req.model_dump())
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return created

    @router.delete("/blocks/{block_id}")
    async def delete_web_block(
        block_id: str,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        if not web_store.delete_block(account.user_id, block_id):
            raise HTTPException(status_code=404, detail="Bloqueo no encontrado.")
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return {"ok": True}

    # --- Pagos y Emisión / Anulación SII ---
    @router.get("/payments")
    async def list_web_payments(request: Request, response: Response, authorization: Optional[str] = Header(default=None)):
        _, account = _require_web_user(request, response, authorization)
        return {"items": get_web_store().list_payments(account.user_id)}

    @router.post("/payments")
    async def create_web_payment(
        req: PaymentPayload,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        return get_web_store().upsert_payment(account.user_id, req.model_dump())

    @router.put("/payments/{payment_id}")
    async def update_web_payment(
        payment_id: str,
        req: PaymentPayload,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        existing = web_store.get_payment(account.user_id, payment_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Pago no encontrado.")
        if existing["boletaEmitida"] and (existing.get("folioBoleta") or 0) > 0:
            raise HTTPException(
                status_code=409,
                detail="Anula primero la boleta SII antes de modificar el monto o datos de este cobro.",
            )
        return web_store.upsert_payment(account.user_id, req.model_dump(), payment_id=payment_id)

    @router.delete("/payments/{payment_id}")
    async def delete_web_payment(
        payment_id: str,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        if not get_web_store().delete_payment(account.user_id, payment_id):
            raise HTTPException(status_code=404, detail="Pago no encontrado.")
        return {"ok": True}

    @router.post("/payments/{payment_id}/delivery")
    async def mark_web_payment_delivery(
        payment_id: str,
        req: MarkPaymentDeliveryRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        updated = get_web_store().mark_payment_document_sent(
            account.user_id,
            payment_id,
            canal=req.canal,
            sent_at=req.fecha,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Pago no encontrado.")
        return {"ok": True, "payment": updated}

    def _resolver_regimen_emision(
        prof: dict[str, Any],
        payment: Optional[dict[str, Any]] = None,
        override_doc: Optional[str] = None,
        override_ret: Optional[str] = None,
    ) -> tuple[str, str]:
        if override_doc:
            doc = override_doc.strip().lower()
        elif payment and payment.get("boletaEmitida") and payment.get("tipoDocumento"):
            doc = str(payment["tipoDocumento"]).strip().lower()
        else:
            reg_prof = str(prof.get("regimenBoletaSII") or "").strip().lower()
            contrib = str(prof.get("tipoContribuyenteSII") or "persona_natural").strip().lower()
            if reg_prof in {"eboleta_exenta", "eboleta_afecta"}:
                doc = reg_prof
            elif contrib == "empresa_primera_cat":
                doc = "eboleta_exenta"
            else:
                doc = "bhe"

        if doc not in {"bhe", "eboleta_exenta", "eboleta_afecta"}:
            doc = "bhe"

        if doc in {"eboleta_exenta", "eboleta_afecta"}:
            return doc, "sin_retencion"

        if override_ret and override_ret in {"emisor", "receptor", "sin_retencion"}:
            return "bhe", override_ret
        if payment and payment.get("boletaEmitida") and payment.get("tipoRetencion") in {"emisor", "receptor", "sin_retencion"}:
            return "bhe", str(payment["tipoRetencion"])
        reg_prof = str(prof.get("regimenBoletaSII") or "emisor").strip().lower()
        if reg_prof in {"emisor", "receptor", "sin_retencion"}:
            return "bhe", reg_prof
        return "bhe", "emisor"

    def _resolve_bhe_pdf_context(
        web_store: WebStore,
        account: WebAccountRecord,
        payment: dict[str, Any],
        *,
        allow_fallback: bool = True,
        borrador: bool = False,
    ) -> tuple[bytes, dict[str, Any], dict[str, Any], dict[str, Any], str]:
        profile_bundle = web_store.get_profile(account.user_id)
        prof = profile_bundle["profesional"]
        patient = web_store.get_patient(account.user_id, payment["pacienteID"]) or {
            "nombre": payment.get("nombrePaciente") or "Paciente",
            "rut": "",
            "direccion": "Santiago",
            "correo": "",
            "modalidad": "Presencial",
        }
        receptor = _resolver_receptor_fiscal(patient)
        cita = web_store.get_appointment(account.user_id, payment["citaID"]) if payment.get("citaID") else None
        modalidad = (cita or {}).get("modalidad") or patient.get("modalidad") or "Presencial"
        glosa = _construir_glosa(profile_bundle, modalidad, payment.get("fecha") or "")

        if not borrador and payment.get("pdfBase64"):
            pdf_bytes = base64.b64decode(payment["pdfBase64"])
            return pdf_bytes, prof, patient, receptor, glosa

        if not allow_fallback:
            raise HTTPException(status_code=404, detail="No hay PDF oficial SII guardado para este cobro.")

        tipo_doc, tipo_ret = _resolver_regimen_emision(prof, payment if payment.get("boletaEmitida") else None)
        if payment.get("boletaEmitida"):
            bruto, ret, liq, tipo_doc = calcular_totales_pago_export(payment)
            montos = (
                calcular_montos_tributarios(max(1, bruto), tipo_documento=tipo_doc, tipo_retencion=tipo_ret)
                if bruto > 0
                else {"monto_neto": 0, "monto_iva": 0}
            )
        else:
            raw_monto = max(1, int(payment.get("montoBruto") or payment.get("monto") or 0))
            montos = calcular_montos_tributarios(raw_monto, tipo_documento=tipo_doc, tipo_retencion=tipo_ret)
            bruto = int(montos["monto_bruto"])
            ret = int(montos["retencion_sii"])
            liq = int(montos["monto_liquido"])

        try:
            raw_fecha = str(payment.get("fecha") or "").replace("Z", "+00:00")
            fecha_em = datetime.fromisoformat(raw_fecha) if raw_fecha else datetime.now(timezone.utc)
        except ValueError:
            fecha_em = datetime.now(timezone.utc)

        emisor_nombre_doc = prof.get("razonSocialSII") or prof.get("nombre") or account.full_name or "Profesional"
        pdf_bytes = build_bhe_sii_pdf_bytes(
            folio=payment.get("folioBoleta"),
            fecha_emision=fecha_em,
            emisor_nombre=emisor_nombre_doc,
            emisor_rut=prof.get("rutSII") or prof.get("rutBanco") or "",
            emisor_giro=prof.get("profesion") or "SERVICIOS PROFESIONALES",
            emisor_direccion=prof.get("direccionConsulta") or "Santiago, Chile",
            receptor_nombre=receptor.get("nombre") or patient.get("nombre") or "Paciente",
            receptor_rut=receptor.get("rut") or "",
            receptor_direccion=receptor.get("direccion") or "Santiago",
            glosa=glosa,
            monto_bruto=bruto,
            retencion_sii=ret,
            monto_liquido=liq,
            es_borrador=borrador,
            tipo_documento=tipo_doc,
            tipo_retencion=tipo_ret,
            monto_neto=int(montos["monto_neto"]),
            monto_iva=int(montos["monto_iva"]),
        )
        return pdf_bytes, prof, patient, receptor, glosa

    @router.get("/payments/{payment_id}/pdf")
    async def download_payment_pdf(
        payment_id: str,
        request: Request,
        response: Response,
        fallback: bool = True,
        borrador: bool = False,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        payment = web_store.get_payment(account.user_id, payment_id, include_pdf=True)
        if payment is None:
            raise HTTPException(status_code=404, detail="Pago no encontrado.")
        if not payment.get("pdfBase64") and not borrador and not (fallback and payment.get("boletaEmitida")):
            raise HTTPException(status_code=404, detail="No hay PDF oficial SII guardado para este cobro.")
        pdf_bytes, _, _, _, _ = _resolve_bhe_pdf_context(
            web_store,
            account,
            payment,
            allow_fallback=fallback or borrador,
            borrador=borrador,
        )
        folio = "Borrador" if borrador else (payment.get("folioBoleta") or "SII")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="Boleta_SII_{folio}.pdf"'},
        )

    @router.post("/payments/{payment_id}/enviar-correo-boleta")
    async def send_payment_boleta_email(
        payment_id: str,
        req: SendBoletaEmailRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        payment = web_store.get_payment(account.user_id, payment_id, include_pdf=True)
        if payment is None:
            raise HTTPException(status_code=404, detail="Pago no encontrado.")
        if not payment.get("boletaEmitida"):
            raise HTTPException(status_code=409, detail="Emite primero la Boleta SII antes de enviarla por correo.")

        pdf_bytes, prof, patient, receptor, glosa = _resolve_bhe_pdf_context(
            web_store, account, payment, allow_fallback=True, borrador=False
        )
        destino_raw = (req.correoDestino or "").strip() or str(receptor.get("correo") or "").strip()
        destino = validar_email_opcional(destino_raw, "correoDestino")
        if not destino:
            raise HTTPException(status_code=422, detail="El paciente no tiene correo electrónico registrado.")

        tipo_doc, tipo_ret = _resolver_regimen_emision(prof, payment)
        bruto, ret, liq, tipo_doc = calcular_totales_pago_export(payment)
        montos = (
            calcular_montos_tributarios(max(1, bruto), tipo_documento=tipo_doc, tipo_retencion=tipo_ret)
            if bruto > 0
            else {"monto_neto": 0, "monto_iva": 0, "tasa_retencion": 0.0}
        )
        ok, msg = await enviar_boleta_por_correo(
            destinatario=destino,
            cc_profesional=prof.get("correo") or account.email,
            folio=int(payment.get("folioBoleta") or 0),
            nombre_paciente=patient.get("nombre") or payment.get("nombrePaciente") or "Paciente",
            nombre_receptor=receptor.get("nombre") or payment.get("nombrePaciente") or "Paciente",
            rut_receptor=receptor.get("rut") or "",
            monto_bruto=bruto,
            retencion_sii=ret,
            monto_liquido=liq,
            tasa_retencion=float(montos["tasa_retencion"]),
            glosa=glosa,
            nombre_profesional=prof.get("razonSocialSII") or prof.get("nombre") or account.full_name or "Profesional Sincronía",
            profesion_profesional=prof.get("profesion") or "",
            pdf_bytes=pdf_bytes,
            tipo_documento=tipo_doc,
            tipo_retencion=tipo_ret,
            monto_neto=int(montos["monto_neto"]),
            monto_iva=int(montos["monto_iva"]),
        )
        if not ok:
            raise HTTPException(status_code=503, detail=msg)
        updated_payment = web_store.mark_payment_document_sent(
            account.user_id,
            payment["id"],
            canal="Correo electrónico",
        )
        return {
            "ok": True,
            "email": destino,
            "mensaje": msg,
            "payment": updated_payment or payment,
        }

    @router.post("/payments/{payment_id}/emitir-bhe")
    async def web_emitir_bhe(
        payment_id: str,
        req: EmitWebBHERequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
        x_idempotency_key: Optional[str] = Header(default=None),
    ):
        principal, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        store = get_store()

        payment = web_store.get_payment(account.user_id, payment_id)
        if payment is None:
            raise HTTPException(status_code=404, detail="Cobro no encontrado.")
        if payment["boletaEmitida"]:
            raise HTTPException(status_code=409, detail="Este cobro ya tiene una boleta emitida.")

        cita = web_store.get_appointment(account.user_id, payment["citaID"]) if payment.get("citaID") else None
        cita_cobrable = cita is not None and (
            cita["estado"] == "Realizada"
            or (cita["estado"] == "Inasistencia" and bool(cita.get("cobrarInasistencia")))
        )
        if not cita_cobrable:
            raise HTTPException(
                status_code=409,
                detail="La sesión asociada debe estar marcada como Realizada (o Inasistencia con cobro acordado) antes de emitir su Boleta SII.",
            )

        patient = web_store.get_patient(account.user_id, payment["pacienteID"])
        if patient is None:
            raise HTTPException(status_code=404, detail="No se encontró la ficha del paciente.")

        profile_bundle = web_store.get_profile(account.user_id)
        prof = profile_bundle["profesional"]
        rut_emisor = str(prof.get("rutSII") or "").strip()
        if not es_rut_valido(rut_emisor):
            raise HTTPException(status_code=422, detail="Configura un RUT Emisor SII válido en Mi Consulta antes de emitir.")

        tipo_doc, tipo_ret = _resolver_regimen_emision(
            prof,
            payment,
            override_doc=req.tipoDocumento,
            override_ret=req.tipoRetencion,
        )

        rut_login_raw = (req.rutLogin or "").strip() or str(prof.get("rutRepresentanteSII") or "").strip()
        rut_login_fmt = ""
        if rut_login_raw:
            if not es_rut_valido(rut_login_raw):
                raise HTTPException(status_code=422, detail="El RUT del representante legal SII no es válido.")
            rut_login_fmt = formatear_rut_api(rut_login_raw)

        receptor = _resolver_receptor_fiscal(patient)
        rut_rec_raw = str(receptor.get("rut") or "").strip()
        if tipo_doc == "bhe":
            if not es_rut_valido(rut_rec_raw):
                raise HTTPException(status_code=422, detail="El RUT del paciente o apoderado receptor no es válido.")
            rut_rec_fmt = formatear_rut_api(rut_rec_raw)
        else:
            if rut_rec_raw:
                if not es_rut_valido(rut_rec_raw):
                    raise HTTPException(status_code=422, detail="El RUT del paciente o apoderado receptor no es válido.")
                rut_rec_fmt = formatear_rut_api(rut_rec_raw)
            else:
                rut_rec_fmt = ""

        rut_emisor_fmt = formatear_rut_api(rut_emisor)
        rate_res = enforce_bhe_rate_limit(principal, extraer_ip_cliente(request), rut_emisor_fmt)
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        glosa = _construir_glosa(profile_bundle, cita.get("modalidad", patient.get("modalidad", "Presencial")), cita["fecha"])
        idem_ver = web_store.get_payment_idem_version(account.user_id, payment["id"])
        idem_key = (x_idempotency_key or "").strip()[:128] or f"webpay-{payment['id']}-{idem_ver}"
        razon_social = str(prof.get("razonSocialSII") or "").strip()
        emit_req = emit_request_model(
            rut_emisor=rut_emisor_fmt,
            rut_login=rut_login_fmt,
            razon_social_emisor=razon_social,
            clave_tributaria=req.claveTributaria,
            rut_receptor=rut_rec_fmt,
            nombre_receptor=receptor["nombre"],
            direccion_receptor=receptor["direccion"],
            correo_receptor=receptor["correo"],
            monto=payment["monto"],
            tipo_monto="bruto",
            tipo_documento=tipo_doc,
            tipo_retencion=tipo_ret,
            glosa=glosa,
            nombre_paciente=patient["nombre"],
            nombre_profesional=razon_social or prof.get("nombre") or "Profesional de la Salud",
            profesion_profesional=prof.get("profesion") or "Profesional de la Salud",
            correo_profesional=prof.get("correo") or account.email,
            modo_borrador=req.modoBorrador,
            enviar_correo=req.enviarCorreo,
            idempotency_key=idem_key,
        )
        res = await process_emission(emit_req, idem_key, principal)
        if not res.ok:
            detail_parts = [res.mensaje]
            ultimo_paso = res.pasos_ejecutados[-1].strip() if res.pasos_ejecutados else ""
            if ultimo_paso and ultimo_paso not in res.mensaje:
                detail_parts.append(f"(Paso: {ultimo_paso})")
            if res.alertas_sii:
                alerta_txt = "; ".join(str(a).strip() for a in res.alertas_sii if str(a).strip())
                if alerta_txt and alerta_txt not in res.mensaje:
                    detail_parts.append(f"(SII: {alerta_txt})")
            raise HTTPException(status_code=400, detail=" ".join(detail_parts))
        if res.ok and res.estado == "emitida" and not req.modoBorrador:
            enviado_ok = bool(res.correo_enviado)
            payment = web_store.upsert_payment(
                account.user_id,
                {
                    **payment,
                    "boletaEmitida": True,
                    "folioBoleta": res.folio,
                    "montoBruto": res.monto_bruto,
                    "retencionSII": res.retencion_sii,
                    "tipoDocumento": tipo_doc,
                    "tipoRetencion": tipo_ret,
                    "urlPdfBoleta": "" if "redcumbre" in (res.url_final or "").lower() else (res.url_final or ""),
                    "pdfBase64": res.pdf_base64 or "",
                    "documentoEnviado": enviado_ok or bool(payment.get("documentoEnviado")),
                    "documentoEnviadoCanal": (
                        "Correo electrónico"
                        if enviado_ok
                        else str(payment.get("documentoEnviadoCanal") or "")
                    ),
                    "documentoEnviadoFecha": (
                        datetime.now(timezone.utc).isoformat()
                        if enviado_ok
                        else payment.get("documentoEnviadoFecha")
                    ),
                },
                payment_id=payment["id"],
            )

        free_limit = _env_int("FREE_MONTHLY_BHE_LIMIT", 0, minimum=0)
        free_annul_limit = _env_int("FREE_MONTHLY_ANNUL_LIMIT", free_limit, minimum=0)
        quota = store.get_quota_status(
            device_id=account.device_scope_id,
            rut_emisor=rut_emisor_fmt,
            plan=account.plan,
            plan_expires_at=account.plan_expires_at,
            free_limit=free_limit,
            free_annul_limit=free_annul_limit,
        )
        return {
            "ok": res.ok,
            "result": res.model_dump(),
            "payment": payment,
            "quota": _serialize_quota_payload(quota),
        }

    @router.post("/payments/{payment_id}/anular-bhe")
    async def web_anular_bhe(
        payment_id: str,
        req: AnnulWebBHERequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        principal, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        store = get_store()

        payment = web_store.get_payment(account.user_id, payment_id)
        if payment is None:
            raise HTTPException(status_code=404, detail="Cobro no encontrado.")
        if not payment["boletaEmitida"]:
            raise HTTPException(status_code=409, detail="Este cobro no tiene una boleta emitida.")

        if req.soloRegistroLocal:
            updated = web_store.upsert_payment(
                account.user_id,
                {
                    **payment,
                    "boletaEmitida": False,
                    "folioBoleta": None,
                    "montoBruto": 0,
                    "retencionSII": 0,
                    "tipoDocumento": "bhe",
                    "tipoRetencion": "",
                    "urlPdfBoleta": "",
                    "pdfBase64": "",
                },
                payment_id=payment["id"],
            )
            return {"ok": True, "soloRegistroLocal": True, "mensaje": "Estado local restablecido.", "payment": updated}

        folio = payment.get("folioBoleta") or 0
        if folio <= 0:
            raise HTTPException(status_code=422, detail="Este cobro no tiene un folio SII válido para anular.")
        if not req.claveTributaria.strip():
            raise HTTPException(status_code=422, detail="Ingresa tu Clave Tributaria SII para anular en el portal.")

        prof = web_store.get_profile(account.user_id)["profesional"]
        rut_emisor = str(prof.get("rutSII") or "").strip()
        if not es_rut_valido(rut_emisor):
            raise HTTPException(status_code=422, detail="Configura tu RUT Emisor SII válido en Mi Consulta.")
        rut_emisor_fmt = formatear_rut_api(rut_emisor)
        rut_login_raw = (req.rutLogin or "").strip() or str(prof.get("rutRepresentanteSII") or "").strip()
        rut_login_fmt = ""
        if rut_login_raw:
            if not es_rut_valido(rut_login_raw):
                raise HTTPException(status_code=422, detail="El RUT del representante legal SII no es válido.")
            rut_login_fmt = formatear_rut_api(rut_login_raw)
        rut_auth_lock = rut_login_fmt or rut_emisor_fmt
        tipo_doc = str(payment.get("tipoDocumento") or "bhe").strip().lower()
        razon_social = str(prof.get("razonSocialSII") or "").strip()

        rate_res = enforce_bhe_rate_limit(principal, extraer_ip_cliente(request), rut_emisor_fmt)
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v
        check_sii_lockout(rut_auth_lock)

        free_limit = _env_int("FREE_MONTHLY_BHE_LIMIT", 0, minimum=0)
        free_annul_limit = _env_int("FREE_MONTHLY_ANNUL_LIMIT", free_limit, minimum=0)
        base_max_ruts = _env_int("MAX_RUTS_PER_DEVICE_MONTH", 2)
        max_ruts = max(base_max_ruts, 5) if principal.plan == "pro" else base_max_ruts
        reserva_periodo: Optional[str] = None
        if not principal.is_admin:
            ok_slot, q_slot, reason_slot = store.reserve_annulment_slot(
                device_id=principal.device_id,
                rut_emisor=rut_emisor_fmt,
                plan=principal.plan,
                plan_expires_at=principal.plan_expires_at,
                free_annul_limit=free_annul_limit,
                max_ruts_per_device=max_ruts,
                free_limit=free_limit,
            )
            if not ok_slot:
                if reason_slot == "device_rut_limit":
                    raise HTTPException(
                        status_code=403,
                        detail="Este dispositivo superó el máximo de RUT emisores distintos permitidos en el mes.",
                    )
                raise HTTPException(
                    status_code=402,
                    detail=(
                        "La anulación directa de boletas en el SII es exclusiva de Sincronía PRO. "
                        "Activa Sincronía PRO para anular o corregir boletas sin topes."
                        if (q_slot.annul_limit or 0) <= 0
                        else f"Has alcanzado tu cupo mensual gratuito de {q_slot.annul_limit} anulaciones SII "
                        f"({q_slot.annul_used}/{q_slot.annul_limit} usadas en {q_slot.periodo}). "
                        "Activa Sincronía PRO para emitir y anular boletas sin topes."
                    ),
                )
            reserva_periodo = q_slot.periodo

        anulacion_aceptada_sii = False
        try:
            async with admit_browser():
                resultado = await run_annulment(
                    rut_emisor=rut_emisor_fmt,
                    clave_tributaria=req.claveTributaria,
                    folio=folio,
                    motivo=req.motivo,
                    tipo_documento=tipo_doc,
                    rut_login=rut_login_fmt,
                    razon_social_emisor=razon_social,
                    modo_borrador=False,
                    incluir_screenshot=False,
                )
            record_sii_result(rut_auth_lock, resultado.estado)
            anulacion_aceptada_sii = bool(resultado.ok or resultado.estado == "ya_anulada")
            if reserva_periodo is not None and not anulacion_aceptada_sii:
                store.release_annulment_slot(principal.device_id, rut_emisor_fmt, reserva_periodo)
            if not anulacion_aceptada_sii:
                raise HTTPException(status_code=400, detail=resultado.mensaje)
        except Exception:
            if reserva_periodo is not None and not anulacion_aceptada_sii:
                store.release_annulment_slot(principal.device_id, rut_emisor_fmt, reserva_periodo)
            raise

        if resultado.ok and resultado.estado == "anulada":
            store.revert_usage_on_annulment(rut_emisor=rut_emisor_fmt, folio=folio)

        updated = web_store.upsert_payment(
            account.user_id,
            {
                **payment,
                "boletaEmitida": False,
                "folioBoleta": None,
                "montoBruto": 0,
                "retencionSII": 0,
                "tipoDocumento": "bhe",
                "tipoRetencion": "",
                "urlPdfBoleta": "",
                "pdfBase64": "",
            },
            payment_id=payment["id"],
        )
        quota_after = store.get_quota_status(
            device_id=account.device_scope_id,
            rut_emisor=rut_emisor_fmt,
            plan=account.plan,
            plan_expires_at=account.plan_expires_at,
            free_limit=free_limit,
            free_annul_limit=free_annul_limit,
        )
        return {
            "ok": True,
            "soloRegistroLocal": False,
            "estado": resultado.estado,
            "mensaje": resultado.mensaje,
            "payment": updated,
            "quota": _serialize_quota_payload(quota_after),
        }

    # --- Portabilidad JSON (1:1 con iOS) ---
    @router.get("/backup/export")
    async def export_web_backup(request: Request, response: Response, authorization: Optional[str] = Header(default=None)):
        _, account = _require_web_user(request, response, authorization)
        return get_web_store().export_ios_backup(account.user_id)

    @router.post("/backup/import")
    async def import_web_backup(
        payload: dict[str, Any],
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        if "pacientes" not in payload and "citas" not in payload and "pagos" not in payload:
            raise HTTPException(status_code=422, detail="El archivo JSON no corresponde a un respaldo de Sincronía.")
        return get_web_store().import_ios_backup(account.user_id, payload)

    @router.post("/export/document")
    async def export_web_document(
        req: ExportDocumentRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        store = get_store()

        if req.kind in ("analitica_xlsx", "analitica_pdf"):
            session_info = _serialize_session_payload(account, store, web_store)
            if session_info["account"]["plan"] != "pro":
                raise HTTPException(
                    status_code=402,
                    detail="Exportar Reportes Analíticos en Excel o PDF es exclusivo de Sincronía PRO.",
                )

        patients = web_store.list_patients(account.user_id)
        appointments = web_store.list_appointments(account.user_id)
        payments = web_store.list_payments(account.user_id)
        prof = web_store.get_profile(account.user_id)["profesional"]
        pat_map = {str(p.get("id")): p for p in patients}
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        def _patients_sheet() -> tuple[str, list[str], list[list[Any]]]:
            headers = ["Nombre", "RUT", "Teléfono", "Correo", "Modalidad", "Valor Sesión", "Estado", "Apoderado"]
            rows = [
                [
                    p.get("nombre", ""),
                    p.get("rut", ""),
                    p.get("telefono", ""),
                    p.get("correo", ""),
                    p.get("modalidad", "Presencial"),
                    int(p.get("valorSesion", 35000) or 0),
                    "Activo" if p.get("esActivo", True) else "Inactivo",
                    p.get("adultoResponsable", ""),
                ]
                for p in sorted(patients, key=lambda x: str(x.get("nombre") or "").lower())
            ]
            return ("Contactos", headers, rows)

        def _payments_sheet(pay_list: list[dict[str, Any]]) -> tuple[str, list[str], list[list[Any]]]:
            headers = ["Fecha", "Paciente", "RUT", "Medio", "Documento", "Bruto", "Retención SII", "Líquido", "Boleta SII", "Folio"]
            rows = []
            for pay in sorted(pay_list, key=lambda x: str(x.get("fecha") or ""), reverse=True):
                pac = pat_map.get(str(pay.get("pacienteID"))) or {}
                bruto, ret, liq, tipo_doc = calcular_totales_pago_export(pay)
                doc_label = "e-Boleta Exenta" if tipo_doc == "eboleta_exenta" else ("e-Boleta Afecta" if tipo_doc == "eboleta_afecta" else "BHE")
                rows.append(
                    [
                        str(pay.get("fecha") or "")[:10],
                        pay.get("nombrePaciente", ""),
                        pac.get("rut", ""),
                        pay.get("medio", ""),
                        doc_label,
                        bruto,
                        ret,
                        liq,
                        "Emitida" if pay.get("boletaEmitida") else "Pendiente",
                        pay.get("folioBoleta") or "",
                    ]
                )
            return ("Pagos y Boletas", headers, rows)

        def _appointments_sheet() -> tuple[str, list[str], list[list[Any]]]:
            pay_by_cita = {str(pay.get("citaID")): pay for pay in payments if pay.get("citaID")}
            headers = ["Fecha", "Hora", "Paciente", "Duración", "Modalidad", "Estado", "Pagado", "Folio SII", "Notas"]
            rows = []
            for c in sorted(appointments, key=lambda x: str(x.get("fecha") or ""), reverse=True):
                raw_f = str(c.get("fecha") or "")
                pay = pay_by_cita.get(str(c.get("id")))
                rows.append(
                    [
                        raw_f[:10],
                        raw_f[11:16],
                        c.get("nombrePaciente", ""),
                        int(c.get("duracion", 60) or 60),
                        c.get("modalidad", "Presencial"),
                        c.get("estado", "Agendada"),
                        "Sí" if pay else "Pendiente",
                        pay.get("folioBoleta") or "" if pay else "",
                        c.get("notas", ""),
                    ]
                )
            return ("Agenda y Citas", headers, rows)

        if req.kind == "contactos_pagos_xlsx":
            content = build_xlsx_bytes([_patients_sheet(), _payments_sheet(payments)])
            filename = f"Sincronia_Contactos_y_Pagos_{stamp}.xlsx"
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif req.kind == "pacientes_xlsx":
            content = build_xlsx_bytes([_patients_sheet()])
            filename = f"Sincronia_Pacientes_{stamp}.xlsx"
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif req.kind == "citas_xlsx":
            content = build_xlsx_bytes([_appointments_sheet()])
            filename = f"Sincronia_Citas_{stamp}.xlsx"
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif req.kind == "pagos_xlsx":
            content = build_xlsx_bytes([_payments_sheet(payments)])
            filename = f"Sincronia_Pagos_{stamp}.xlsx"
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif req.kind == "contactos_pagos_pdf":
            total_bruto = sum(int(p.get("montoBruto") or p.get("monto") or 0) for p in payments)
            total_ret = sum(calcular_totales_pago_export(p)[1] for p in payments)
            _, p_headers, p_rows = _patients_sheet()
            _, pay_headers, pay_rows = _payments_sheet(payments)
            content = build_report_pdf_bytes(
                title="Registro de Contactos y Pagos",
                subtitle=f"Profesional: {prof.get('nombre') or account.email} · Exportado {stamp}",
                kpis=[
                    ("Pacientes", str(len(patients))),
                    ("Pagos Registrados", str(len(payments))),
                    ("Total Bruto", f"${total_bruto:,}".replace(",", ".")),
                    ("Retención SII", f"${total_ret:,}".replace(",", ".")),
                ],
                sections=[
                    ("Directorio de Contactos", p_headers[:5], [r[:5] for r in p_rows]),
                    ("Historial de Pagos y Boletas SII", [pay_headers[i] for i in (0, 1, 3, 4, 7, 8)], [[r[i] for i in (0, 1, 3, 4, 7, 8)] for r in pay_rows]),
                ],
            )
            filename = f"Sincronia_Contactos_y_Pagos_{stamp}.pdf"
            media = "application/pdf"
        elif req.kind == "paquete_completo_zip":
            backup_doc = json.dumps(web_store.export_ios_backup(account.user_id), indent=2, ensure_ascii=False).encode("utf-8")
            xlsx_data = build_xlsx_bytes([_patients_sheet(), _appointments_sheet(), _payments_sheet(payments)])
            content = build_zip_bytes(
                [
                    (f"Sincronia_Respaldo_{stamp}.json", backup_doc),
                    (f"Sincronia_Pacientes_{stamp}.csv", build_patients_csv_bytes(patients)),
                    (f"Sincronia_Citas_{stamp}.csv", build_appointments_csv_bytes(appointments, payments)),
                    (f"Sincronia_Cobros_Boletas_{stamp}.csv", build_payments_csv_bytes(payments, patients)),
                    (f"Sincronia_Libro_Completo_{stamp}.xlsx", xlsx_data),
                ]
            )
            filename = f"Sincronia_Paquete_Completo_{stamp}.zip"
            media = "application/zip"
        else:
            # analitica_xlsx o analitica_pdf
            a = req.analytics or {}
            titulo_periodo = str(a.get("tituloPeriodo") or "Reporte Analítico Sincronía")
            total_bruto = int(a.get("totalBruto") or 0)
            total_ret = int(a.get("totalRetencion") or 0)
            total_liq = int(a.get("totalLiquido") or 0)
            boletas_cnt = int(a.get("boletasEmitidas") or 0)
            sesiones_realizadas = int(a.get("sesionesRealizadas") or 0)
            sesiones_canceladas = int(a.get("sesionesCanceladas") or 0)
            horas_realizadas = float(a.get("horasRealizadas") or 0.0)
            horas_disponibles = float(a.get("horasDisponibles") or 0.0)
            ocupacion_pct = float(a.get("ocupacionPct") or 0.0)
            tasa_cancelacion_pct = float(a.get("tasaCancelacionPct") or 0.0)
            promedio_por_sesion = int(a.get("promedioPorSesion") or 0)
            evol_rows = [[str(r.get("etiqueta", "")), int(r.get("monto", 0) or 0), int(r.get("cantidad", 0) or 0)] for r in (a.get("evolucion") or [])]
            deuda_rows = [
                [
                    str(r.get("nombre", "")),
                    int(r.get("realizadasCount", 0) or 0),
                    int(r.get("realizadasMonto", 0) or 0),
                    int(r.get("agendadasCount", 0) or 0),
                    int(r.get("agendadasMonto", 0) or 0),
                ]
                for r in (a.get("deudas") or [])
            ]
            mod_rows = [
                ["Presencial", int(a.get("presenciales") or 0)],
                ["Online", int(a.get("online") or 0)],
            ]
            pay_rows_raw = a.get("pagos") or []
            filtered_pay_rows = [
                [
                    str(p.get("fecha", ""))[:10],
                    str(p.get("nombrePaciente", "")),
                    str(p.get("medio", "")),
                    int(p.get("montoBruto") or p.get("monto") or 0),
                    int(p.get("retencionSII") or 0),
                    "Emitida" if p.get("boletaEmitida") else "Pendiente",
                    p.get("folioBoleta") or "",
                ]
                for p in pay_rows_raw
            ]

            if req.kind == "analitica_xlsx":
                sheets: list[tuple[str, list[str], list[list[Any]]]] = []
                if a.get("includeSummary", True):
                    resumen_rows: list[list[Any]] = [
                        ["Período", titulo_periodo],
                        ["Ingresos Brutos (CLP)", total_bruto],
                        ["Retención SII (CLP)", total_ret],
                        ["Ingreso Líquido (CLP)", total_liq],
                        ["Boletas Emitidas", boletas_cnt],
                        ["Sesiones Realizadas", sesiones_realizadas],
                        ["Promedio por Sesión (CLP)", promedio_por_sesion],
                        ["Tasa de Ocupación (%)", f"{ocupacion_pct:.1f}%"],
                        ["Horas Realizadas / Disponibles", f"{horas_realizadas:.1f} h / {horas_disponibles:.1f} h"],
                        ["Sesiones Canceladas / Inasistencias", sesiones_canceladas],
                        ["Tasa de Cancelación (%)", f"{tasa_cancelacion_pct:.1f}%"],
                    ]
                    sheets.append(
                        (
                            "Resumen KPIs",
                            ["Indicador", "Valor"],
                            resumen_rows,
                        )
                    )
                if a.get("includeEvolution", True):
                    sheets.append(("Evolución Temporal", ["Período", "Ingresos (CLP)", "Pagos"], evol_rows))
                if a.get("includeDebts", True):
                    sheets.append(
                        (
                            "Deudas Pendientes",
                            ["Paciente", "Realizadas", "Deuda Realizada", "Agendadas", "Deuda Agendada"],
                            deuda_rows,
                        )
                    )
                if a.get("includeModalities", True):
                    sheets.append(("Modalidades", ["Modalidad", "Sesiones"], mod_rows))
                if a.get("includePayments", True):
                    sheets.append(
                        ("Detalle Cobros", ["Fecha", "Paciente", "Medio", "Bruto", "Retención", "Boleta", "Folio"], filtered_pay_rows)
                    )
                content = build_xlsx_bytes(sheets)
                filename = f"Sincronia_Analitica_{stamp}.xlsx"
                media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            else:
                pdf_sections: list[tuple[str, list[str], list[list[str]]]] = []
                if a.get("includeSummary", True):
                    pdf_sections.append(
                        (
                            "Indicadores de Gestión Clínica",
                            ["Indicador", "Resultado", "Detalle"],
                            [
                                ["Tasa de ocupación", f"{ocupacion_pct:.1f}%", f"{horas_realizadas:.1f} h de {horas_disponibles:.1f} h disp."],
                                ["Promedio por sesión", f"${promedio_por_sesion:,}".replace(",", "."), f"Sobre {sesiones_realizadas} realizadas"],
                                ["Sesiones realizadas", str(sesiones_realizadas), f"{horas_realizadas:.1f} h efectivas"],
                                ["Cancelación / inasistencia", f"{tasa_cancelacion_pct:.1f}%", f"{sesiones_canceladas} cancelada(s)"],
                            ],
                        )
                    )
                if a.get("includeEvolution", True):
                    pdf_sections.append(
                        (
                            "Evolución de Ingresos",
                            ["Período", "Total CLP", "Pagos"],
                            [[r[0], f"${r[1]:,}".replace(",", "."), str(r[2])] for r in evol_rows],
                        )
                    )
                if a.get("includeDebts", True):
                    pdf_sections.append(
                        (
                            "Control de Deudas (Realizadas vs Agendadas)",
                            ["Paciente", "Realiz.", "Monto Realiz.", "Agend.", "Monto Agend."],
                            [
                                [r[0], str(r[1]), f"${r[2]:,}".replace(",", "."), str(r[3]), f"${r[4]:,}".replace(",", ".")]
                                for r in deuda_rows
                            ],
                        )
                    )
                if a.get("includeModalities", True):
                    pdf_sections.append(
                        (
                            "Distribución por Modalidad",
                            ["Modalidad", "Sesiones"],
                            [[r[0], str(r[1])] for r in mod_rows],
                        )
                    )
                if a.get("includePayments", True):
                    pdf_sections.append(
                        (
                            "Detalle de Cobros del Período",
                            ["Fecha", "Paciente", "Medio", "Bruto", "Boleta"],
                            [
                                [r[0], r[1], r[2], f"${int(r[3]):,}".replace(",", "."), f"{r[5]} {r[6]}".strip()]
                                for r in filtered_pay_rows[:80]
                            ],
                        )
                    )
                pdf_kpis = (
                    [
                        ("Ingresos Brutos", f"${total_bruto:,}".replace(",", ".")),
                        ("Ingreso Líquido", f"${total_liq:,}".replace(",", ".")),
                        ("Retención SII", f"${total_ret:,}".replace(",", ".")),
                        ("Boletas Emitidas", str(boletas_cnt)),
                    ]
                    if a.get("includeSummary", True)
                    else []
                )
                content = build_report_pdf_bytes(
                    title=f"Reporte Analítico · {titulo_periodo}",
                    subtitle=f"Profesional: {prof.get('nombre') or account.email}",
                    kpis=pdf_kpis,
                    sections=pdf_sections,
                )
                filename = f"Sincronia_Analitica_{stamp}.pdf"
                media = "application/pdf"

        return Response(
            content=content,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.post("/sync")
    async def sync_web_workspace(
        req: WorkspaceSyncRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        account, apple_synced = _apply_apple_transactions(account, req.storekitTransactions, web_store)
        sync_result = web_store.sync_workspace(
            account.user_id,
            {
                "lastSyncAt": req.lastSyncAt,
                "isInitialSync": req.isInitialSync,
                "profileChanged": req.profileChanged,
                "profile": req.profile,
                "patients": req.patients,
                "appointments": req.appointments,
                "blocks": req.blocks,
                "payments": req.payments,
                "deletions": req.deletions or {},
            },
        )
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        session_payload = _serialize_session_payload(account, get_store(), web_store)
        return {
            **sync_result,
            "ok": True,
            "appleProSynced": apple_synced,
            "externalCalendarEvents": web_store.list_external_calendar_events(account.user_id),
            "access_token": session_payload["access_token"],
            "expires_at": session_payload["expires_at"],
            "account": session_payload["account"],
            "quota": session_payload["quota"],
        }

    @router.post("/billing/apple/sync")
    async def sync_apple_subscription(
        req: AppleSyncRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        updated, synced = _apply_apple_transactions(account, req.storekitTransactions, web_store)
        return {
            "ok": True,
            "activated": synced or updated.is_pro_active(),
            "appleProSynced": synced,
            **_serialize_session_payload(updated, get_store(), web_store),
        }

    # --- Billing: Mercado Pago (Web/Windows) & Google Play (Android) ---
    @router.get("/billing/plans")
    async def list_billing_plans(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        opt_account: Optional[WebAccountRecord] = None
        if authorization or request.cookies:
            try:
                _, opt_account = _require_web_user(request, response, authorization)
            except HTTPException:
                opt_account = None
        google_client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        promo_status = opt_account.promo_pricing_status() if opt_account else None
        return {
            "plans": list(get_pro_plans(account=opt_account).values()),
            "launchPromoActive": is_launch_promo_active() and (True if promo_status is None else bool(promo_status["eligible"])),
            "promoStatus": promo_status,
            "mercadopagoConfigured": bool(os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()),
            "googleOAuthConfigured": bool(google_client_id),
            "googleClientId": google_client_id,
            "googlePlayConfigured": bool(os.getenv("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()),
        }

    async def _activate_mercadopago_payment(
        payment_id: str,
        access_token: str,
        expected_user_id: Optional[str] = None,
    ) -> tuple[bool, str, Optional[str]]:
        """Verifica server-to-server un pago de Mercado Pago y activa el plan PRO correspondiente."""
        async with httpx.AsyncClient(timeout=15.0) as client:
            pay_resp = await client.get(
                f"https://api.mercadopago.com/v1/payments/{payment_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if pay_resp.status_code != 200:
            return False, "payment_lookup_failed", None
        payment_info = pay_resp.json()
        status_val = str(payment_info.get("status") or "").lower()
        if status_val != "approved":
            return False, f"status:{status_val or 'unknown'}", None

        ext_ref = str(payment_info.get("external_reference") or "")
        if "|" not in ext_ref:
            return False, "invalid_external_reference", None
        user_id, plan_id = ext_ref.split("|", 1)
        if expected_user_id and user_id != expected_user_id:
            return False, "not_owner", user_id
        web_store = get_web_store()
        target_acc = web_store.get_account_by_id(user_id)
        if target_acc and str(target_acc.mp_preapproval_id or "") == str(payment_id):
            return True, "already_processed", user_id
        plan = get_pro_plans(account=target_acc).get(plan_id) or PRO_PLANS.get(plan_id)
        if not plan:
            return False, "invalid_plan", user_id

        now = time.time()
        base_ts = (
            float(target_acc.plan_expires_at)
            if (target_acc and target_acc.is_pro_active(now) and target_acc.plan_expires_at)
            else now
        )
        expires_at = base_ts + plan["dias"] * 86400
        web_store.set_account_plan(
            user_id=user_id,
            plan="pro",
            plan_product_id=plan["product_id"],
            plan_source="mercadopago",
            plan_expires_at=expires_at,
            mp_preapproval_id=str(payment_id),
        )
        web_store.record_paid_promo_cycle(user_id=user_id, plan_id=plan["id"], now_ts=now)
        return True, "approved", user_id

    @router.post("/billing/mercadopago/checkout")
    async def mercadopago_checkout(
        req: MercadoPagoCheckoutRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        access_token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
        if not access_token:
            raise HTTPException(
                status_code=503,
                detail="Mercado Pago aún no está configurado en Railway (falta MERCADOPAGO_ACCESS_TOKEN).",
            )
        plan = get_pro_plans(account=account)[req.planId]
        public_url = os.getenv("APP_PUBLIC_URL", "https://appsincronia.cl").rstrip("/")
        web_app_url = (os.getenv("WEB_APP_URL", "").strip() or f"{public_url}/app").rstrip("/")
        body = {
            "items": [
                {
                    "id": plan["product_id"],
                    "title": plan["titulo"],
                    "description": plan["descripcion"],
                    "quantity": 1,
                    "currency_id": "CLP",
                    "unit_price": plan["precio_clp"],
                }
            ],
            "payer": {"email": account.email},
            "external_reference": f"{account.user_id}|{plan['id']}",
            "notification_url": f"{public_url}/api/v1/web/billing/mercadopago/webhook",
            "back_urls": {
                "success": f"{web_app_url}/?billing=success",
                "pending": f"{web_app_url}/?billing=pending",
                "failure": f"{web_app_url}/?billing=failure",
            },
            "auto_return": "approved",
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            mp_resp = await client.post(
                "https://api.mercadopago.com/checkout/preferences",
                headers={"Authorization": f"Bearer {access_token}"},
                json=body,
            )
        if mp_resp.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail="No se pudo generar el enlace de pago en Mercado Pago.")
        data = mp_resp.json()
        es_sandbox = access_token.startswith("TEST-")
        checkout_url = (
            (data.get("sandbox_init_point") or data.get("init_point"))
            if es_sandbox
            else (data.get("init_point") or data.get("sandbox_init_point"))
        )
        return {"checkoutUrl": checkout_url, "preferenceId": data.get("id")}

    @router.api_route("/billing/mercadopago/webhook", methods=["GET", "HEAD", "POST"])
    async def mercadopago_webhook(
        request: Request,
        x_signature: Optional[str] = Header(default=None),
        x_request_id: Optional[str] = Header(default=None),
    ):
        if request.method in ("GET", "HEAD"):
            return {"received": True, "ok": True}

        access_token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
        webhook_secret = os.getenv("MERCADOPAGO_WEBHOOK_SECRET", "").strip()
        raw_body = await request.body()
        payload: dict[str, Any] = {}
        if raw_body:
            try:
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict):
                    payload = parsed
            except (ValueError, UnicodeDecodeError):
                payload = {}

        query_id = request.query_params.get("data.id") or request.query_params.get("id") or ""
        data_id = str((payload.get("data") or {}).get("id") or query_id or "").strip()

        if webhook_secret:
            # Validación HMAC estándar de Mercado Pago (ts=...,v1=...)
            if not x_signature or not data_id:
                raise HTTPException(status_code=401, detail="Firma de webhook Mercado Pago ausente.")
            kv = dict(part.strip().split("=", 1) for part in x_signature.split(",") if "=" in part)
            ts = kv.get("ts", "").strip()
            v1 = kv.get("v1", "").strip().lower()
            id_for_manifest = (query_id or data_id).lower()
            manifest = f"id:{id_for_manifest};request-id:{x_request_id or ''};ts:{ts};"
            expected = hmac.new(webhook_secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
            if not ts or not hmac.compare_digest(expected, v1):
                raise HTTPException(status_code=401, detail="Firma webhook Mercado Pago inválida.")

        event_type = str(payload.get("type") or request.query_params.get("topic") or "").strip().lower()
        if event_type and event_type != "payment":
            return {"received": True, "processed": False, "ignoredType": event_type}

        if not access_token or not data_id:
            return {"received": True, "processed": False}

        ok, detail, user_id = await _activate_mercadopago_payment(data_id, access_token)
        if not ok:
            status_text = detail.split(":", 1)[1] if detail.startswith("status:") else None
            resp: dict[str, Any] = {"received": True, "processed": False}
            if status_text:
                resp["status"] = status_text
            return resp
        return {"received": True, "processed": True, "userId": user_id, "plan": "pro"}

    @router.post("/billing/mercadopago/confirm")
    async def mercadopago_confirm(
        req: MercadoPagoConfirmRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        access_token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
        if not access_token:
            raise HTTPException(
                status_code=503,
                detail="Mercado Pago aún no está configurado en Railway.",
            )
        payment_id = req.paymentId.strip()
        if not payment_id.isalnum() and not all(c.isalnum() or c in "-_" for c in payment_id):
            raise HTTPException(status_code=422, detail="Identificador de pago inválido.")

        ok, detail, _ = await _activate_mercadopago_payment(
            payment_id,
            access_token,
            expected_user_id=account.user_id,
        )
        if detail == "not_owner":
            raise HTTPException(status_code=403, detail="Este pago pertenece a otra cuenta.")
        if not ok:
            raise HTTPException(status_code=409, detail="El pago aún no figura aprobado en Mercado Pago.")

        refreshed = get_web_store().get_account_by_id(account.user_id) or account
        return {"ok": True, "activated": True, **_serialize_session_payload(refreshed, get_store(), get_web_store())}

    @router.post("/billing/google-play/verify")
    async def verify_google_play_purchase(
        req: GooglePlayVerifyRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        service_account_raw = os.getenv("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()
        if not service_account_raw:
            raise HTTPException(
                status_code=503,
                detail="Verificación Google Play Billing pendiente (falta GOOGLE_PLAY_SERVICE_ACCOUNT_JSON al publicar en Play Store).",
            )

        plan_match = next((p for p in get_pro_plans().values() if p["product_id"] == req.productId.strip()), None)
        if not plan_match:
            raise HTTPException(status_code=422, detail="El productId enviado no corresponde a un plan PRO válido.")

        package_name = os.getenv("ANDROID_PACKAGE_NAME", "cl.sincronia.app").strip() or "cl.sincronia.app"
        try:
            verified = await verify_and_acknowledge_subscription(
                product_id=plan_match["product_id"],
                purchase_token=req.purchaseToken.strip(),
                package_name=package_name,
                service_account_raw=service_account_raw,
                default_days=int(plan_match["dias"]),
            )
        except GooglePlayBillingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        is_new_token = str(account.play_purchase_token or "") != str(verified.purchase_token or "")
        updated = get_web_store().set_account_plan(
            user_id=account.user_id,
            plan="pro",
            plan_product_id=verified.product_id,
            plan_source="google_play",
            plan_expires_at=verified.expiry_epoch,
            play_purchase_token=verified.purchase_token,
        )
        if is_new_token:
            get_web_store().record_paid_promo_cycle(user_id=account.user_id, plan_id=plan_match["id"])
        refreshed = get_web_store().get_account_by_id(account.user_id) or updated or account
        return {"ok": True, "activated": True, "acknowledged": verified.acknowledged, **_serialize_session_payload(refreshed, get_store(), get_web_store())}

    @router.post("/billing/promo/redeem")
    async def redeem_web_promo_code(
        req: PromoRedeemRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"web_promo:{account.user_id}:{client_ip}",
            limit=_env_int("RATE_LIMIT_PROMO_PER_5MIN", 10),
            window_seconds=300,
            mensaje="Demasiados intentos de canje. Espera unos minutos antes de reintentar.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        web_store = get_web_store()
        seed_raw = os.getenv("PROMO_CODES_SEED", "").strip()
        if seed_raw:
            web_store.sync_seed_promo_codes(seed_raw)

        try:
            updated, promo_meta = web_store.redeem_promo_code(user_id=account.user_id, code=req.code)
        except PromoCodeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        return {
            "ok": True,
            "activated": True,
            "promo": promo_meta,
            **_serialize_session_payload(updated, get_store(), web_store),
        }

    @router.get("/admin/promos")
    async def list_admin_promos(
        x_admin_key: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
        authorization: Optional[str] = Header(default=None),
    ):
        autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
        web_store = get_web_store()
        seed_raw = os.getenv("PROMO_CODES_SEED", "").strip()
        if seed_raw:
            web_store.sync_seed_promo_codes(seed_raw)
        return {"items": web_store.list_promo_codes()}

    @router.post("/admin/promos")
    async def upsert_admin_promo(
        req: AdminPromoUpsertRequest,
        x_admin_key: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
        authorization: Optional[str] = Header(default=None),
    ):
        autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
        expires_at = (time.time() + req.expiresInDays * 86400) if req.expiresInDays else None
        try:
            item = get_web_store().upsert_promo_code(
                code=req.code,
                days=req.days,
                max_uses=req.maxUses,
                expires_at=expires_at,
                active=req.active,
                note=req.note,
                seed_only=False,
            )
        except PromoCodeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return {"ok": True, "item": item}

    @router.delete("/admin/promos/{code}")
    async def deactivate_admin_promo(
        code: str,
        x_admin_key: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
        authorization: Optional[str] = Header(default=None),
    ):
        autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
        try:
            changed = get_web_store().set_promo_code_active(code, active=False)
        except PromoCodeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        if not changed:
            raise HTTPException(status_code=404, detail="Código promocional no encontrado.")
        return {"ok": True, "deactivated": code.strip().upper()}

    # --- Sincronización de Calendarios (Apple webcal/.ics y Google Calendar OAuth) ---
    def _calendar_public_base_url(request: Optional[Request] = None) -> str:
        if request is not None:
            for header_name in ("x-forwarded-host", "host"):
                raw_host = request.headers.get(header_name, "")
                candidate = raw_host.split(",")[0].strip().split(":")[0].lower()
                if candidate in {"appsincronia.cl", "www.appsincronia.cl"}:
                    return "https://appsincronia.cl"
        return _public_base_url()

    def _google_calendar_redirect_uri(request: Optional[Request] = None) -> str:
        explicit = os.getenv("GOOGLE_CALENDAR_REDIRECT_URI", "").strip()
        if explicit:
            return explicit
        return f"{_calendar_public_base_url(request)}/api/v1/web/calendar/google/callback"

    def _serialize_calendar_status(
        web_store: WebStore,
        user_id: str,
        request: Optional[Request] = None,
    ) -> dict[str, Any]:
        settings = web_store.get_calendar_settings(user_id)
        public_url = _calendar_public_base_url(request)
        feed_https = f"{public_url}/api/v1/web/calendar/feed/{settings['feedToken']}.ics"
        feed_webcal = re.sub(r"^https?://", "webcal://", feed_https)
        ext_events = web_store.list_external_calendar_events(user_id)
        google_configured = bool(
            os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
            and os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        )
        return {
            "feedEnabled": settings["feedEnabled"],
            "feedUrlHttps": feed_https,
            "feedUrlWebcal": feed_webcal,
            "privacyMode": settings["privacyMode"],
            "includeBlocks": settings["includeBlocks"],
            "googleCalendarConfigured": google_configured,
            "googleConnected": settings["googleConnected"],
            "googleEmail": settings["googleEmail"],
            "googleCalendarId": settings["googleCalendarId"],
            "googleCalendarName": settings["googleCalendarName"],
            "googleTwoWay": settings["googleTwoWay"],
            "googleBusyCalendarIds": settings["googleBusyCalendarIds"],
            "googleLastSyncedAt": settings["googleLastSyncedAt"],
            "googleRedirectUri": _google_calendar_redirect_uri(request),
            "googleLastError": settings["googleLastError"],
            "googleReconnectRequired": bool(
                settings["googleConnected"] and is_google_reconnect_error(settings["googleLastError"])
            ),
            "externalEvents": ext_events,
            "externalBusyCount": len(ext_events),
        }

    @router.get("/calendar/status")
    async def get_calendar_sync_status(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        return _serialize_calendar_status(get_web_store(), account.user_id, request=request)

    @router.put("/calendar/settings")
    async def update_calendar_sync_settings(
        req: CalendarSettingsUpdateRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        current_settings = web_store.get_calendar_settings(account.user_id)
        current_target_id = (current_settings.get("googleCalendarId") or "").strip()
        allowed_cal_id = None
        allowed_cal_name = None
        if req.googleCalendarId is not None and (
            not current_settings.get("googleConnected") or req.googleCalendarId.strip() == current_target_id
        ):
            allowed_cal_id = req.googleCalendarId
            allowed_cal_name = req.googleCalendarName
        web_store.update_calendar_settings(
            account.user_id,
            feed_enabled=req.feedEnabled,
            privacy_mode=req.privacyMode,
            include_blocks=req.includeBlocks,
            google_calendar_id=allowed_cal_id,
            google_calendar_name=allowed_cal_name,
            google_two_way=req.googleTwoWay,
            google_busy_calendar_ids=req.googleBusyCalendarIds,
        )
        _schedule_google_calendar_sync(background_tasks, web_store, account.user_id)
        return _serialize_calendar_status(web_store, account.user_id, request=request)

    @router.post("/calendar/feed/regenerate")
    async def regenerate_calendar_feed_url(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        web_store.rotate_calendar_feed_token(account.user_id)
        return _serialize_calendar_status(web_store, account.user_id, request=request)

    @router.api_route("/calendar/feed/{feed_token}.ics", methods=["GET", "HEAD"], include_in_schema=False)
    async def get_private_ics_calendar_feed(feed_token: str, request: Request):
        web_store = get_web_store()
        settings = web_store.get_calendar_settings_by_feed_token(feed_token)
        if not settings or not settings.get("feedEnabled"):
            raise HTTPException(status_code=404, detail="Calendario no disponible o enlace revocado.")

        user_id = settings["userId"]
        prof = web_store.get_profile(user_id)["profesional"]
        appts = web_store.list_appointments(user_id)
        blocks = web_store.list_blocks(user_id) if settings.get("includeBlocks", True) else []
        prof_name = str(prof.get("nombre") or "").strip()
        cal_name = f"Sincronía · {prof_name}" if prof_name else "Sincronía Agenda"

        ics_body = (
            ""
            if request.method == "HEAD"
            else build_ics_feed(
                prof=prof,
                appointments=appts,
                blocks=blocks,
                privacy_mode=settings["privacyMode"],
                include_blocks=settings["includeBlocks"],
                calendar_name=cal_name,
            )
        )
        return Response(
            content=ics_body,
            media_type="text/calendar; charset=utf-8",
            headers={
                "Content-Disposition": 'inline; filename="sincronia-agenda.ics"',
                "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
            },
        )

    @router.get("/calendar/appointments/{appointment_id}.ics")
    async def download_single_appointment_ics(
        appointment_id: str,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        appt = web_store.get_appointment(account.user_id, appointment_id)
        if appt is None:
            raise HTTPException(status_code=404, detail="Cita no encontrada.")
        settings = web_store.get_calendar_settings(account.user_id)
        prof = web_store.get_profile(account.user_id)["profesional"]
        ics_body = build_single_appointment_ics(
            prof=prof,
            appointment=appt,
            privacy_mode=settings["privacyMode"],
        )
        return Response(
            content=ics_body,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="cita-{appointment_id[:8].lower()}.ics"'},
        )

    @router.get("/calendar/external-events")
    async def list_external_calendar_events_route(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        events = get_web_store().list_external_calendar_events(account.user_id)
        return {"items": events}

    @router.post("/calendar/google/oauth-start")
    async def start_google_calendar_oauth(
        req: GoogleCalendarOAuthStartRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise HTTPException(
                status_code=503,
                detail="Falta configurar GOOGLE_OAUTH_CLIENT_SECRET en Railway para conectar Google Calendar directo.",
            )
        state = sign_google_oauth_state(account.user_id, platform=req.platform)
        redirect_uri = _google_calendar_redirect_uri(request)
        auth_url = build_google_authorize_url(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            login_hint=account.email,
        )
        return {"ok": True, "authUrl": auth_url, "redirectUri": redirect_uri}

    @router.get("/calendar/google/callback", include_in_schema=False)
    async def google_calendar_oauth_callback(
        request: Request,
        code: Optional[str] = None,
        state: Optional[str] = None,
        error: Optional[str] = None,
    ):
        web_app_url = _web_app_base_url()

        def _finish_redirect(status_flag: str, detail_msg: str = "", platform: str = "web") -> Response:
            if platform == "ios":
                target = f"sincronia://calendar-callback?status={quote(status_flag, safe='')}"
                if detail_msg:
                    target += f"&msg={quote(detail_msg[:120], safe='')}"
                return RedirectResponse(url=target, status_code=302)
            if platform == "android":
                ok_txt = "Google Calendar conectado correctamente" if status_flag == "google_connected" else "No se completó la conexión con Google Calendar"
                return Response(
                    content=(
                        "<!doctype html><html lang='es'><meta charset='utf-8'>"
                        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                        "<title>Sincronía · Calendario</title>"
                        "<body style='font-family:system-ui,sans-serif;padding:32px;text-align:center;background:#faf8ff;color:#1f1635'>"
                        f"<h2>{ok_txt}</h2>"
                        "<p>Ya puedes cerrar esta ventana y volver a la app <strong>Sincronía</strong>.</p>"
                        "</body></html>"
                    ),
                    media_type="text/html; charset=utf-8",
                )
            return RedirectResponse(url=f"{web_app_url}/?calendar={status_flag}", status_code=302)

        platform = "web"
        try:
            state_payload = verify_google_oauth_state(state or "")
            platform = str(state_payload.get("plt") or "web")
            user_id = str(state_payload["uid"])
        except Exception:
            return _finish_redirect("google_error", "invalid_state", platform=platform)

        if error:
            return _finish_redirect("google_denied", error, platform=platform)
        if not code:
            return _finish_redirect("google_error", "missing_code", platform=platform)

        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            return _finish_redirect("google_error", "oauth_not_configured", platform=platform)

        web_store = get_web_store()
        try:
            tokens = await exchange_google_code(
                code=code,
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=_google_calendar_redirect_uri(request),
            )
            access_token = str(tokens["access_token"])
            refresh_token = str(tokens.get("refresh_token") or "").strip()
            expires_at = time.time() + float(tokens.get("expires_in") or 3600)
            google_email = await fetch_google_user_email(access_token)
            cal_id, cal_name = await ensure_sincronia_google_calendar(access_token)
            web_store.save_google_calendar_connection(
                user_id,
                google_email=google_email,
                google_calendar_id=cal_id,
                google_calendar_name=cal_name,
                access_token_enc=encrypt_secret(access_token),
                refresh_token_enc=encrypt_secret(refresh_token),
                token_expires_at=expires_at,
            )
            await sync_user_google_calendar(web_store, user_id, force_full=True)
            return _finish_redirect("google_connected", platform=platform)
        except Exception as exc:
            web_store.record_google_sync_result(user_id, ok=False, error=str(exc))
            return _finish_redirect("google_error", "exchange_failed", platform=platform)

    @router.get("/calendar/google/calendars")
    async def list_user_google_calendars_route(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        try:
            access_token, settings = await ensure_valid_google_access_token(web_store, account.user_id)
            target_id = (settings.get("googleCalendarId") or "").strip()
            calendars = await list_google_calendars(access_token)
            # Solo el calendario secundario creado por Sincronía es editable bajo calendar.app.created.
            scoped = [
                {
                    **cal,
                    "canWrite": bool(target_id and cal["id"] == target_id),
                    "accessRole": cal["accessRole"] if (target_id and cal["id"] == target_id) else "reader",
                }
                for cal in calendars
            ]
            return {"items": scoped}
        except GoogleCalendarReconnectRequiredError as exc:
            web_store.record_google_sync_result(account.user_id, ok=False, error=str(exc))
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/calendar/google/sync")
    async def sync_user_google_calendar_route(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        result = await sync_user_google_calendar(web_store, account.user_id, force_full=False)
        status_payload = _serialize_calendar_status(web_store, account.user_id, request=request)
        return {"ok": result.get("ok", False), "syncResult": result, "status": status_payload}

    @router.delete("/calendar/google")
    async def disconnect_google_calendar_route(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        web_store.clear_google_calendar_connection(account.user_id)
        return _serialize_calendar_status(web_store, account.user_id, request=request)

    # --- Agenda Pública (Nivel 1: auto-agendamiento para pacientes sin intermediación de pagos) ---
    def _booking_public_url(slug: str, request: Optional[Request] = None) -> str:
        clean = (slug or "").strip()
        if not clean:
            return ""
        return f"{_calendar_public_base_url(request)}/agendar/{clean}"

    def _serialize_clinician_booking_settings(
        settings: dict[str, Any],
        request: Optional[Request] = None,
    ) -> dict[str, Any]:
        slug = str(settings.get("slug") or "").strip()
        return {
            **settings,
            "publicUrl": _booking_public_url(slug, request=request),
            "suggestedPublicUrl": _booking_public_url(str(settings.get("suggestedSlug") or ""), request=request),
        }

    def _format_transfer_details(prof: dict[str, Any]) -> str:
        banco = str(prof.get("nombreBanco") or "").strip()
        cuenta = str(prof.get("numeroCuenta") or "").strip()
        if not (banco and cuenta):
            return ""
        lines = [
            f"Titular: {str(prof.get('titularCuenta') or prof.get('nombre') or '').strip()}",
            f"RUT: {str(prof.get('rutBanco') or '').strip()}",
            f"Banco: {banco}",
            f"Tipo de cuenta: {str(prof.get('tipoCuenta') or 'Cuenta Corriente').strip()}",
            f"N° de cuenta: {cuenta}",
        ]
        correo = str(prof.get("correo") or "").strip()
        if correo:
            lines.append(f"Correo comprobante: {correo}")
        return "\n".join(line for line in lines if not line.endswith(": "))

    def _serialize_public_confirmation(
        *,
        result: dict[str, Any],
        slug: str,
        raw_token: str,
        request: Optional[Request] = None,
        can_modify: Optional[bool] = None,
        modify_disabled_reason: str = "",
    ) -> dict[str, Any]:
        settings = result["settings"]
        prof = result["profile"]["profesional"]
        appt = result["appointment"]
        booking = result["booking"]
        base_url = _calendar_public_base_url(request)
        tz_name = str(settings.get("timezone") or "America/Santiago")
        fecha_txt, hora_txt = format_local_datetime_es(appt["fecha"], tz_name)
        mod = appt["modalidad"]
        ubic = (
            str(appt.get("linkReunion") or prof.get("linkReunionVirtual") or "").strip()
            if mod == "Online"
            else str(prof.get("direccionConsulta") or "").strip()
        )
        token_q = quote(raw_token, safe="")
        slug_q = quote(slug, safe="")
        manage_url = f"{base_url}/agendar/{slug_q}?token={token_q}"
        ics_url = f"{base_url}/api/v1/web/public/booking/{slug_q}/ics?token={token_q}"
        google_url = build_google_calendar_patient_url(appt, prof, booking.get("serviceName") or "")
        transfer_txt = (
            _format_transfer_details(prof)
            if settings.get("showTransferDetails") and booking["status"] != "cancelled"
            else ""
        )
        return {
            "ok": True,
            "slug": slug,
            "timezone": tz_name,
            "booking": booking,
            "appointment": {
                "id": appt["id"],
                "fecha": appt["fecha"],
                "fechaTexto": fecha_txt,
                "horaTexto": hora_txt,
                "duracion": appt["duracion"],
                "modalidad": mod,
                "estado": appt["estado"],
                "ubicacionOEnlace": ubic if booking["status"] != "cancelled" else "",
            },
            "professional": {
                "nombre": str(prof.get("nombre") or "Profesional Sincronía"),
                "profesion": str(prof.get("profesion") or ""),
                "headline": str(settings.get("headline") or prof.get("profesion") or ""),
                "fotoDataBase64": str(prof.get("fotoDataBase64") or ""),
                "direccionConsulta": str(prof.get("direccionConsulta") or "") if mod == "Presencial" else "",
                "telefono": str(prof.get("telefono") or ""),
                "socialLinks": extract_public_social_links(prof) if bool(settings.get("showSocialLinks", True)) else [],
            },
            "showSocialLinks": bool(settings.get("showSocialLinks", True)),
            "reviewState": result.get("reviewState"),
            "cancelNoticeHours": int(settings.get("cancelNoticeHours") if settings.get("cancelNoticeHours") is not None else 24),
            "canModify": can_modify if can_modify is not None else (booking["status"] != "cancelled"),
            "modifyDisabledReason": modify_disabled_reason,
            "manageToken": raw_token,
            "manageUrl": manage_url,
            "icsDownloadUrl": ics_url,
            "googleCalendarUrl": google_url,
            "transferDetails": transfer_txt,
        }

    def _dispatch_booking_side_effects(
        *,
        background_tasks: BackgroundTasks,
        web_store: WebStore,
        evento: str,
        result: dict[str, Any],
        confirmation: dict[str, Any],
    ) -> None:
        owner_user_id = result["ownerUserId"]
        prof = result["profile"]["profesional"]
        settings = result["settings"]
        booking = result["booking"]
        appt_info = confirmation["appointment"]
        prof_email = str(prof.get("correo") or result.get("accountEmail") or "").strip()

        background_tasks.add_task(sync_user_google_calendar, web_store, owner_user_id)
        background_tasks.add_task(
            enviar_notificacion_reserva_publica,
            evento=evento,
            destinatario_paciente=booking.get("patientEmail") or "",
            correo_profesional=prof_email,
            nombre_profesional=str(prof.get("nombre") or "Profesional Sincronía"),
            especialidad=str(prof.get("profesion") or ""),
            nombre_paciente=booking.get("patientName") or "Paciente",
            rut_paciente=booking.get("patientRut") or "",
            telefono_paciente=booking.get("patientPhone") or "",
            servicio=booking.get("serviceName") or "Sesión Profesional",
            precio=int(booking.get("precio") or 0) if settings.get("showPrices", True) else 0,
            fecha_texto=appt_info["fechaTexto"],
            hora_texto=appt_info["horaTexto"],
            duracion_min=int(appt_info["duracion"]),
            modalidad=appt_info["modalidad"],
            ubicacion_o_link=appt_info["ubicacionOEnlace"],
            manage_url=confirmation["manageUrl"],
            google_calendar_url=confirmation["googleCalendarUrl"],
            ics_url=confirmation["icsDownloadUrl"],
            datos_transferencia=confirmation["transferDetails"],
            notas=booking.get("notes") or "",
            notificar_profesional=bool(settings.get("notifyEmail", True)),
        )

    @router.get("/booking/settings")
    async def get_web_booking_settings(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        settings = web_store.get_booking_settings(account.user_id)
        bookings = web_store.list_public_bookings(account.user_id, limit=30)
        reviews_data = web_store.list_clinician_reviews(account.user_id, limit=100)
        return {
            **_serialize_clinician_booking_settings(settings, request=request),
            "bookings": bookings,
            "reviews": reviews_data["items"],
            "reviewsStats": reviews_data["stats"],
        }

    @router.get("/booking/slug-check")
    async def check_web_booking_slug(
        slug: str,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        available, normalized, msg = web_store.is_booking_slug_available(account.user_id, slug)
        return {
            "available": available,
            "slug": normalized,
            "message": msg,
            "publicUrl": _booking_public_url(normalized, request=request) if normalized else "",
        }

    @router.put("/booking/settings")
    async def update_web_booking_settings(
        req: BookingSettingsUpdateRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        web_store = get_web_store()
        payload = req.model_dump(exclude_none=True)
        try:
            updated = web_store.update_booking_settings(account.user_id, payload)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        bookings = web_store.list_public_bookings(account.user_id, limit=30)
        reviews_data = web_store.list_clinician_reviews(account.user_id, limit=100)
        return {
            **_serialize_clinician_booking_settings(updated, request=request),
            "bookings": bookings,
            "reviews": reviews_data["items"],
            "reviewsStats": reviews_data["stats"],
        }

    @router.get("/booking/reviews")
    async def list_web_booking_reviews(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        return get_web_store().list_clinician_reviews(account.user_id, limit=150)

    @router.put("/booking/reviews/{review_id}")
    async def moderate_web_booking_review(
        review_id: str,
        req: BookingReviewModerateRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        try:
            return get_web_store().moderate_public_review(
                account.user_id,
                review_id,
                status=req.status,
                reply_text=req.replyText,
            )
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @router.delete("/booking/reviews/{review_id}")
    async def delete_web_booking_review(
        review_id: str,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        try:
            return get_web_store().delete_public_review(account.user_id, review_id)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @router.post("/booking/appointments/{appointment_id}/review-invite")
    async def create_web_appointment_review_invite(
        appointment_id: str,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        try:
            inv = get_web_store().create_appointment_review_invite(
                account.user_id,
                appointment_id,
                source="clinician_whatsapp",
            )
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        base_url = _calendar_public_base_url(request)
        slug_q = quote(inv["slug"], safe="")
        token_q = quote(inv["rawToken"], safe="")
        review_url = f"{base_url}/agendar/{slug_q}?rtoken={token_q}"
        appt = inv["appointment"]
        return {
            "ok": True,
            "slug": inv["slug"],
            "appointmentId": appt["id"],
            "patientName": appt["nombrePaciente"],
            "alreadyReviewed": inv["alreadyReviewed"],
            "reviewUrl": review_url,
        }

    @router.get("/booking/bookings")
    async def list_web_public_bookings(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        return {"items": get_web_store().list_public_bookings(account.user_id, limit=100)}

    @router.get("/public/booking/{slug}")
    async def get_public_booking_profile_route(slug: str, request: Request, response: Response):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_read:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_READ_PER_MIN", 90),
            window_seconds=60,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        web_store = get_web_store()
        try:
            data = web_store.get_public_booking_page_data(slug)
            avail = web_store.get_public_availability(slug, days=7)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        data.pop("_ownerUserId", None)
        data.pop("_accountEmail", None)
        return {
            **data,
            "publicUrl": _booking_public_url(data["slug"], request=request),
            "initialAvailability": avail,
        }

    @router.get("/public/booking/{slug}/availability")
    async def get_public_booking_availability_route(
        slug: str,
        request: Request,
        response: Response,
        serviceId: Optional[str] = None,
        modality: Optional[str] = None,
        startDate: Optional[str] = None,
        days: int = 7,
        excludeAppointmentId: Optional[str] = None,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_read:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_READ_PER_MIN", 90),
            window_seconds=60,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        try:
            return get_web_store().get_public_availability(
                slug,
                service_id=serviceId,
                modality=modality,
                start_date_str=startDate,
                days=days,
                exclude_appointment_id=excludeAppointmentId,
            )
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @router.post("/public/booking/{slug}/book")
    async def create_public_booking_route(
        slug: str,
        req: PublicBookAppointmentRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_write:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_BOOK_PER_10MIN", 12),
            window_seconds=600,
            mensaje="Demasiadas reservas seguidas desde esta red. Intenta nuevamente en unos minutos.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        if (req.website or "").strip():
            raise HTTPException(status_code=422, detail="Solicitud rechazada.")

        nombre_clean = limpiar_y_validar_texto_linea(req.patientName, "patientName")
        if len(nombre_clean) < 2:
            raise HTTPException(status_code=422, detail="Ingresa tu nombre completo.")

        email_clean = validar_email_opcional(req.patientEmail, "patientEmail")
        if not email_clean:
            raise HTTPException(status_code=422, detail="Ingresa un correo electrónico válido.")

        phone_clean = limpiar_y_validar_texto_linea(req.patientPhone, "patientPhone")
        if len(re.sub(r"[^0-9+]", "", phone_clean)) < 6:
            raise HTTPException(status_code=422, detail="Ingresa un teléfono o WhatsApp válido.")

        web_store = get_web_store()
        try:
            page_info = web_store.get_public_booking_page_data(slug)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        rut_raw = limpiar_y_validar_texto_linea(req.patientRut, "patientRut")
        if page_info.get("requireRut") and not rut_raw:
            raise HTTPException(status_code=422, detail="El RUT chileno es obligatorio para reservar con este profesional.")
        rut_fmt = ""
        if rut_raw:
            if not es_rut_valido(rut_raw):
                raise HTTPException(status_code=422, detail="El RUT ingresado no es válido (revisa dígito verificador).")
            rut_fmt = formatear_rut_visual(rut_raw)

        guardian_name = limpiar_y_validar_texto_linea(req.guardianName, "guardianName")
        guardian_phone = limpiar_y_validar_texto_linea(req.guardianPhone, "guardianPhone")
        if req.isMinor and len(guardian_name) < 2:
            raise HTTPException(status_code=422, detail="Ingresa el nombre del adulto responsable para pacientes menores de edad.")

        notes_clean = (req.notes or "").replace("\x00", "").strip()[:500]
        try:
            result = web_store.create_public_booking(
                slug,
                start_iso=req.startIso,
                service_id=req.serviceId,
                modality=req.modality,
                patient_name=nombre_clean,
                patient_rut=rut_fmt,
                patient_email=email_clean,
                patient_phone=phone_clean,
                notes=notes_clean,
                is_minor=req.isMinor,
                guardian_name=guardian_name,
                guardian_phone=guardian_phone,
            )
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        confirmation = _serialize_public_confirmation(
            result=result,
            slug=page_info["slug"],
            raw_token=result["manageToken"],
            request=request,
        )
        _dispatch_booking_side_effects(
            background_tasks=background_tasks,
            web_store=web_store,
            evento="confirmed",
            result=result,
            confirmation=confirmation,
        )
        return confirmation

    @router.get("/public/booking/{slug}/manage")
    async def get_public_booking_manage_route(
        slug: str,
        token: str,
        request: Request,
        response: Response,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_read:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_READ_PER_MIN", 90),
            window_seconds=60,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        try:
            res = get_web_store().get_public_booking_by_token(slug, token)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        return _serialize_public_confirmation(
            result=res,
            slug=res["settings"]["slug"],
            raw_token=token,
            request=request,
            can_modify=res["canModify"],
            modify_disabled_reason=res["modifyDisabledReason"],
        )

    @router.post("/public/booking/{slug}/manage/reschedule")
    async def reschedule_public_booking_route(
        slug: str,
        req: PublicRescheduleRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_write:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_BOOK_PER_10MIN", 12),
            window_seconds=600,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        web_store = get_web_store()
        try:
            result = web_store.reschedule_public_booking(
                slug,
                req.token,
                new_start_iso=req.newStartIso,
                modality=req.modality,
            )
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        confirmation = _serialize_public_confirmation(
            result=result,
            slug=result["settings"]["slug"],
            raw_token=req.token,
            request=request,
        )
        _dispatch_booking_side_effects(
            background_tasks=background_tasks,
            web_store=web_store,
            evento="rescheduled",
            result=result,
            confirmation=confirmation,
        )
        return confirmation

    @router.post("/public/booking/{slug}/manage/cancel")
    async def cancel_public_booking_route(
        slug: str,
        req: PublicCancelRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_write:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_BOOK_PER_10MIN", 12),
            window_seconds=600,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        web_store = get_web_store()
        try:
            result = web_store.cancel_public_booking(slug, req.token)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        confirmation = _serialize_public_confirmation(
            result=result,
            slug=result["settings"]["slug"],
            raw_token=req.token,
            request=request,
            can_modify=False,
            modify_disabled_reason="Esta reserva fue cancelada.",
        )
        _dispatch_booking_side_effects(
            background_tasks=background_tasks,
            web_store=web_store,
            evento="cancelled",
            result=result,
            confirmation=confirmation,
        )
        return confirmation

    @router.get("/public/booking/{slug}/ics")
    async def download_public_booking_ics_route(slug: str, token: str):
        try:
            res = get_web_store().get_public_booking_by_token(slug, token)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        if res["booking"]["status"] == "cancelled" or res["appointment"]["estado"] == "Cancelada":
            raise HTTPException(status_code=409, detail="Esta reserva fue cancelada.")

        ics_body = build_patient_booking_ics(
            res["appointment"],
            res["profile"]["profesional"],
            service_name=res["booking"].get("serviceName") or "",
        )
        short_id = str(res["appointment"]["id"])[:8].lower()
        return Response(
            content=ics_body.encode("utf-8"),
            media_type="text/calendar; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="cita-sincronia-{short_id}.ics"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/public/booking/{slug}/review-context")
    async def get_public_review_context_route(
        slug: str,
        request: Request,
        response: Response,
        token: Optional[str] = None,
        rtoken: Optional[str] = None,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_read:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_READ_PER_MIN", 90),
            window_seconds=60,
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        try:
            ctx = get_web_store().get_public_review_context(slug, manage_token=token, review_token=rtoken)
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        settings = ctx["settings"]
        prof = ctx["profile"]["profesional"]
        appt = ctx["appointment"]
        tz_name = str(settings.get("timezone") or "America/Santiago")
        fecha_txt, hora_txt = format_local_datetime_es(appt["fecha"], tz_name)
        mod = appt["modalidad"]
        return {
            "ok": True,
            "slug": settings["slug"],
            "timezone": tz_name,
            "appointment": {
                "id": appt["id"],
                "fecha": appt["fecha"],
                "fechaTexto": fecha_txt,
                "horaTexto": hora_txt,
                "duracion": appt["duracion"],
                "modalidad": mod,
                "estado": appt["estado"],
                "serviceName": (ctx["booking"] or {}).get("serviceName") or "Sesión Clínica",
            },
            "professional": {
                "nombre": str(prof.get("nombre") or "Profesional Sincronía"),
                "profesion": str(prof.get("profesion") or ""),
                "headline": str(settings.get("headline") or prof.get("profesion") or ""),
                "fotoDataBase64": str(prof.get("fotoDataBase64") or ""),
                "direccionConsulta": str(prof.get("direccionConsulta") or "") if mod == "Presencial" else "",
                "socialLinks": extract_public_social_links(prof) if bool(settings.get("showSocialLinks", True)) else [],
            },
            "showSocialLinks": bool(settings.get("showSocialLinks", True)),
            "reviewState": ctx["reviewState"],
        }

    @router.post("/public/booking/{slug}/reviews")
    async def submit_public_review_route(
        slug: str,
        req: PublicReviewSubmitRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        response: Response,
    ):
        client_ip = extraer_ip_cliente(request)
        rate_res = exigir_rate_limit(
            rate_limiter,
            bucket=f"public_booking_write:{client_ip}",
            limit=_env_int("RATE_LIMIT_PUBLIC_BOOK_PER_10MIN", 12),
            window_seconds=600,
            mensaje="Demasiadas solicitudes seguidas desde esta red. Intenta nuevamente en unos minutos.",
        )
        for k, v in headers_rate_limit(rate_res).items():
            response.headers[k] = v

        if (req.website or "").strip():
            raise HTTPException(status_code=422, detail="Solicitud rechazada.")

        try:
            res = get_web_store().submit_public_review(
                slug,
                manage_token=req.token,
                review_token=req.rtoken,
                rating=req.rating,
                comment=req.comment,
                private_feedback=req.privateFeedback,
                display_mode=req.displayMode,
            )
        except BookingError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        settings = res["settings"]
        prof = res["profile"]["profesional"]
        review = res["review"]
        prof_email = str(prof.get("correo") or res.get("accountEmail") or "").strip()
        if bool(settings.get("notifyEmail", True)) and prof_email:
            background_tasks.add_task(
                enviar_aviso_nueva_evaluacion_profesional,
                correo_profesional=prof_email,
                nombre_profesional=str(prof.get("nombre") or "Profesional Sincronía"),
                nombre_paciente=review["patientName"],
                display_name=review["displayName"],
                rating=review["rating"],
                comment=review["comment"],
                private_feedback=review["privateFeedback"],
                servicio=review["serviceName"],
                app_url=_web_app_base_url(),
            )

        return {
            "ok": True,
            "reviewState": res["reviewState"],
        }

    # --- Notificaciones 48h (Web Push + Preferencias Email) ---
    class NotificationPreferencesUpdateRequest(BaseModel):
        emailInactivityEnabled: Optional[bool] = None
        pushInactivityEnabled: Optional[bool] = None

    class WebPushKeysPayload(BaseModel):
        p256dh: str = Field(min_length=40, max_length=256)
        auth: str = Field(min_length=12, max_length=128)

    class WebPushSubscribeRequest(BaseModel):
        endpoint: str = Field(min_length=12, max_length=2048)
        keys: WebPushKeysPayload

    class WebPushUnsubscribeRequest(BaseModel):
        endpoint: str = Field(min_length=12, max_length=2048)

    @router.get("/notifications/vapid-public-key")
    async def get_vapid_public_key():
        keys = get_or_create_vapid_keys(get_web_store())
        return {"publicKey": keys["publicKeyB64u"]}

    @router.get("/notifications/preferences")
    async def get_notification_preferences(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        return get_web_store().get_notification_preferences(account.user_id)

    @router.put("/notifications/preferences")
    async def update_notification_preferences(
        req: NotificationPreferencesUpdateRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        return get_web_store().update_notification_preferences(
            account.user_id,
            email_inactivity_enabled=req.emailInactivityEnabled,
            push_inactivity_enabled=req.pushInactivityEnabled,
        )

    @router.post("/notifications/push/subscribe")
    async def subscribe_web_push(
        req: WebPushSubscribeRequest,
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        endpoint = req.endpoint.strip()
        if not endpoint.startswith("https://"):
            raise HTTPException(status_code=422, detail="El endpoint Web Push debe usar HTTPS.")
        web_store = get_web_store()
        web_store.upsert_push_subscription(
            user_id=account.user_id,
            endpoint=endpoint,
            p256dh=req.keys.p256dh.strip(),
            auth=req.keys.auth.strip(),
            user_agent=request.headers.get("user-agent", ""),
        )
        return {
            "ok": True,
            **web_store.update_notification_preferences(account.user_id, push_inactivity_enabled=True),
        }

    @router.delete("/notifications/push/subscribe")
    async def unsubscribe_web_push(
        request: Request,
        response: Response,
        endpoint: Optional[str] = Query(default=None),
        req: Optional[WebPushUnsubscribeRequest] = None,
        authorization: Optional[str] = Header(default=None),
    ):
        _, account = _require_web_user(request, response, authorization)
        target_ep = (req.endpoint if req else endpoint or "").strip()
        if not target_ep:
            raise HTTPException(status_code=422, detail="Indica el endpoint a desactivar.")
        web_store = get_web_store()
        web_store.deactivate_push_subscription(endpoint=target_ep, user_id=account.user_id)
        return {"ok": True, **web_store.get_notification_preferences(account.user_id)}

    @router.get("/notifications/unsubscribe", include_in_schema=False)
    async def unsubscribe_inactivity_emails(token: str = Query(default="")):
        ok = get_web_store().unsubscribe_inactivity_by_token(token)
        if not ok:
            return HTMLResponse(
                content=(
                    "<!DOCTYPE html><html lang='es'><body style='font-family:sans-serif;padding:40px;text-align:center;'>"
                    "<h2>Enlace inválido o vencido</h2>"
                    "<p>Puedes ajustar tus recordatorios en <strong>Sincronía Web → Mi Consulta → Notificaciones</strong>.</p>"
                    "<p><a href='/app/?mode=login'>Ir a Sincronía Web</a></p></body></html>"
                ),
                status_code=404,
            )
        return HTMLResponse(
            content=(
                "<!DOCTYPE html><html lang='es'><body style='font-family:sans-serif;padding:40px;text-align:center;background:#F8F7FC;color:#0F172A;'>"
                "<div style='max-width:460px;margin:0 auto;background:#fff;padding:28px;border-radius:16px;border:1px solid #E2E8F0;'>"
                "<h2 style='color:#6B21A8;margin-top:0;'>Recordatorios por correo desactivados</h2>"
                "<p>Ya no recibirás correos de recordatorio cuando pases 48 horas sin ingresar.</p>"
                "<p><a href='/app/?mode=login' style='color:#8525DE;font-weight:700;'>Volver a Sincronía Web</a></p>"
                "</div></body></html>"
            ),
            status_code=200,
        )

    return router
