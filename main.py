import asyncio
import base64
import hmac
import json
import logging
import mimetypes
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from email_service import (
    enviar_alerta_apple_notificacion,
    enviar_alerta_nuevo_dispositivo,
    enviar_boleta_por_correo,
    enviar_consulta_soporte,
    enviar_correo_prueba,
)
from rate_limiter import (
    SIIAuthLockoutTracker,
    SlidingWindowRateLimiter,
    exigir_rate_limit,
    extraer_ip_cliente,
    headers_rate_limit,
)
from rut_utils import calcular_montos_bhe, calcular_montos_tributarios, es_rut_valido, formatear_rut_api
from security import (
    AuthenticatedPrincipal,
    autenticar_admin,
    autenticar_bhe,
    crear_jwt_sesion,
    limpiar_y_validar_texto_linea,
    validar_email_opcional,
    verificar_handshake_app,
)
from sii_automator import (
    ejecutar_anulacion_eboleta_sii,
    ejecutar_anulacion_sii,
    ejecutar_emision_eboleta_sii,
    ejecutar_emision_sii,
)
from storekit_verifier import (
    StoreKitVerificationError,
    seleccionar_mejor_entitlement,
    verificar_notificacion_apple_v2,
)
from tenant_store import QuotaStatus, TenantStore, periodo_actual_chile

logger = logging.getLogger("sincronia.backend")
if not logger.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(_log_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

load_dotenv()

ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").strip().lower() == "true"

app = FastAPI(
    title="Sincronía APP - Microservicio Emisión BHE SII",
    version="1.2.0",
    description=(
        "Microservicio seguro en la nube para emisión automática de Boletas de Honorarios "
        "Electrónicas (BHE) en el SII y envío del PDF oficial."
    ),
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)

IDEMPOTENCY_TTL_SECONDS = 900
JOB_TTL_SECONDS = 1800
SESSION_JWT_TTL_SECONDS = 43200  # 12 horas


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return max(minimum, int(raw)) if raw else default
    except ValueError:
        return default


# --- Estado global (single-worker asyncio) ---
_STORE: Optional[TenantStore] = None
_RATE_LIMITER = SlidingWindowRateLimiter()
_SII_LOCKOUT = SIIAuthLockoutTracker()
_INFLIGHT_IDEMPOTENCY: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future]] = {}
_BACKGROUND_TASKS: set[asyncio.Task] = set()
_QUEUE_LOCK: Optional[tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = None
_ACTIVE_AND_QUEUED_BROWSERS = 0

# Mantiene referencias vaciables para pruebas/diagnóstico
_IDEMPOTENCY_CACHE: dict = {}
_JOBS: dict = {}


def get_store() -> TenantStore:
    global _STORE
    if _STORE is None:
        _STORE = TenantStore()
    return _STORE


def reset_runtime_state(db_path: Optional[str] = None) -> None:
    """Reinicia almacén, rate limiters y bloqueos SII (uso en tests)."""
    global _STORE, _ACTIVE_AND_QUEUED_BROWSERS
    _RATE_LIMITER.reset()
    _SII_LOCKOUT.reset()
    _INFLIGHT_IDEMPOTENCY.clear()
    _IDEMPOTENCY_CACHE.clear()
    _JOBS.clear()
    _ACTIVE_AND_QUEUED_BROWSERS = 0
    if db_path is not None:
        if _STORE is not None:
            _STORE.close()
        _STORE = TenantStore(db_path=db_path)
    elif _STORE is not None:
        _STORE.reset_for_tests()


@app.middleware("http")
async def _security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("Pragma", "no-cache")
    return response


# --- Esquemas Pydantic ---
class CorreosPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    paciente: str = Field(
        default="",
        validation_alias=AliasChoices("paciente", "receptor", "to", "para"),
    )
    profesional: str = Field(
        default="",
        validation_alias=AliasChoices("profesional", "cc", "copia"),
    )


class AuthSessionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    device_id: str = Field(
        min_length=8,
        max_length=128,
        validation_alias=AliasChoices("device_id", "deviceId"),
    )
    rut_emisor: str = Field(
        default="",
        max_length=32,
        validation_alias=AliasChoices("rut_emisor", "rutEmisor"),
    )
    bundle_id: str = Field(
        default="com.felipe.consulta360",
        max_length=128,
        validation_alias=AliasChoices("bundle_id", "bundleId"),
    )
    app_version: str = Field(
        default="",
        max_length=64,
        validation_alias=AliasChoices("app_version", "appVersion"),
    )
    storekit_transactions: list[str] = Field(
        default_factory=list,
        max_length=16,
        validation_alias=AliasChoices("storekit_transactions", "storekitTransactions"),
    )


class QuotaStatusResponse(BaseModel):
    plan: str
    periodo: str
    limit: Optional[int] = None
    used: int
    remaining: Optional[int] = None
    can_emit: bool
    annul_limit: Optional[int] = None
    annul_used: int = 0
    annul_remaining: Optional[int] = None
    can_annul: bool = True


class AuthSessionResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: float
    user_id: str
    rut_emisor: str
    plan: str
    plan_product_id: str = ""
    plan_expires_at: Optional[float] = None
    quota: QuotaStatusResponse


class AccountStatusResponse(BaseModel):
    user_id: str
    rut_emisor: str
    plan: str
    plan_expires_at: Optional[float] = None
    quota: QuotaStatusResponse


class BHEEmitirRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rut_emisor: str = Field(validation_alias=AliasChoices("rut_emisor", "rutEmisor"))
    rut_login: str = Field(
        default="",
        max_length=32,
        validation_alias=AliasChoices("rut_login", "rutLogin", "rut_representante", "rutRepresentante", "rutRepresentanteSII"),
    )
    razon_social_emisor: str = Field(
        default="",
        max_length=200,
        validation_alias=AliasChoices("razon_social_emisor", "razonSocialEmisor", "razonSocialSII", "razonSocial"),
    )
    clave_tributaria: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("clave_tributaria", "claveTributaria", "clave"),
    )
    rut_receptor: str = Field(default="", validation_alias=AliasChoices("rut_receptor", "rutReceptor"))
    nombre_receptor: str = Field(
        default="",
        max_length=200,
        validation_alias=AliasChoices("nombre_receptor", "nombreReceptor"),
    )
    direccion_receptor: str = Field(
        default="",
        max_length=250,
        validation_alias=AliasChoices("direccion_receptor", "direccionReceptor"),
    )
    region_receptor: str = Field(
        default="",
        max_length=100,
        validation_alias=AliasChoices("region_receptor", "regionReceptor"),
    )
    comuna_receptor: str = Field(
        default="",
        max_length=100,
        validation_alias=AliasChoices("comuna_receptor", "comunaReceptor"),
    )
    correo_receptor: str = Field(
        default="",
        max_length=254,
        validation_alias=AliasChoices("correo_receptor", "correoReceptor", "correoPaciente", "emailReceptor"),
    )
    monto: int = Field(gt=0, le=500_000_000)
    tipo_monto: Literal["bruto", "liquido"] = Field(
        default="bruto",
        validation_alias=AliasChoices("tipo_monto", "tipoMonto"),
    )
    tipo_documento: Literal["bhe", "eboleta_exenta", "eboleta_afecta"] = Field(
        default="bhe",
        validation_alias=AliasChoices("tipo_documento", "tipoDocumento"),
    )
    tipo_retencion: Literal["emisor", "receptor", "sin_retencion"] = Field(
        default="emisor",
        validation_alias=AliasChoices("tipo_retencion", "tipoRetencion"),
    )
    glosa: str = Field(min_length=2, max_length=300)
    nombre_paciente: str = Field(
        default="",
        max_length=200,
        validation_alias=AliasChoices("nombre_paciente", "nombrePaciente"),
    )
    nombre_profesional: str = Field(
        default="",
        max_length=200,
        validation_alias=AliasChoices("nombre_profesional", "nombreProfesional"),
    )
    profesion_profesional: str = Field(
        default="",
        max_length=120,
        validation_alias=AliasChoices("profesion_profesional", "profesionProfesional"),
    )
    correo_profesional: str = Field(
        default="",
        max_length=254,
        validation_alias=AliasChoices("correo_profesional", "correoProfesional", "emailProfesional"),
    )
    correos: Optional[CorreosPayload] = None
    modo_borrador: bool = Field(
        default=True,
        validation_alias=AliasChoices("modo_borrador", "modoBorrador"),
    )
    enviar_correo: bool = Field(
        default=True,
        validation_alias=AliasChoices("enviar_correo", "enviarCorreo"),
    )
    incluir_screenshot: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("incluir_screenshot", "incluirScreenshot"),
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("idempotency_key", "idempotencyKey"),
    )


class BHEEmitirResponse(BaseModel):
    ok: bool
    estado: str
    mensaje: str
    folio: Optional[int] = None
    tipo_documento: str = "bhe"
    tipo_retencion: str = "emisor"
    monto_bruto: int = 0
    retencion_sii: int = 0
    monto_liquido: int = 0
    tasa_retencion: float = 0.1525
    monto_neto: int = 0
    monto_iva: int = 0
    tasa_iva: float = 0.0
    pdf_base64: Optional[str] = None
    pdf_es_oficial_sii: bool = False
    codigo_verificacion: str = ""
    correo_enviado: bool = False
    detalle_correo: str = ""
    url_final: str = ""
    resumen_sii: str = ""
    botones_detectados: list[str] = Field(default_factory=list)
    campos_formulario: list[dict] = Field(default_factory=list)
    alertas_sii: list[str] = Field(default_factory=list)
    pasos_ejecutados: list[str] = Field(default_factory=list)
    screenshot_base64: Optional[str] = None
    desde_cache_idempotencia: bool = False


class AsyncJobResponse(BaseModel):
    job_id: str
    estado: str
    resultado: Optional[BHEEmitirResponse] = None


class EmailTestRequest(BaseModel):
    destinatario: str = Field(max_length=254)
    asunto: str = Field(default="Prueba de conexión Resend - Sincronía BHE", max_length=200)


class BHEAnularRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rut_emisor: str = Field(validation_alias=AliasChoices("rut_emisor", "rutEmisor"))
    rut_login: str = Field(
        default="",
        max_length=32,
        validation_alias=AliasChoices("rut_login", "rutLogin", "rut_representante", "rutRepresentante", "rutRepresentanteSII"),
    )
    razon_social_emisor: str = Field(
        default="",
        max_length=200,
        validation_alias=AliasChoices("razon_social_emisor", "razonSocialEmisor", "razonSocialSII", "razonSocial"),
    )
    tipo_documento: Literal["bhe", "eboleta_exenta", "eboleta_afecta"] = Field(
        default="bhe",
        validation_alias=AliasChoices("tipo_documento", "tipoDocumento"),
    )
    clave_tributaria: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("clave_tributaria", "claveTributaria", "clave"),
    )
    folio: int = Field(gt=0)
    motivo: Literal["error_digitacion", "no_pago", "no_prestacion"] = Field(default="error_digitacion")
    modo_borrador: bool = Field(
        default=False,
        validation_alias=AliasChoices("modo_borrador", "modoBorrador"),
    )
    incluir_screenshot: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("incluir_screenshot", "incluirScreenshot"),
    )


class BHEAnularResponse(BaseModel):
    ok: bool
    estado: str
    mensaje: str
    folio: Optional[int] = None
    motivo: str = "error_digitacion"
    requiere_confirmacion_receptor: bool = False
    url_final: str = ""
    resumen_sii: str = ""
    botones_detectados: list[str] = Field(default_factory=list)
    campos_formulario: list[dict] = Field(default_factory=list)
    alertas_sii: list[str] = Field(default_factory=list)
    pasos_ejecutados: list[str] = Field(default_factory=list)
    screenshot_base64: Optional[str] = None


class SoporteContactoRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    nombre: str = Field(min_length=2, max_length=120)
    correo: str = Field(min_length=5, max_length=254)
    motivo: str = Field(default="Soporte Técnico", min_length=2, max_length=80)
    mensaje: str = Field(min_length=10, max_length=3000)
    website: str = Field(default="", max_length=120)


class AppleNotificationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    signed_payload: str = Field(
        min_length=16,
        max_length=100_000,
        validation_alias=AliasChoices("signedPayload", "signed_payload"),
    )


def _lanzar_tarea_segundo_plano(coro, etiqueta: str = "bg_task") -> None:
    async def _safe_runner() -> None:
        try:
            res = await coro
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], bool):
                ok, detail = res
                if ok:
                    logger.info("[ALERTA_EMAIL] %s -> OK: %s", etiqueta, detail)
                else:
                    logger.warning("[ALERTA_EMAIL] %s -> FALLO: %s", etiqueta, detail)
        except Exception as exc:  # pragma: no cover - defensa ante fallo de red en alertas
            logger.warning("[BG_TASK] %s -> Excepción: %s", etiqueta, exc)

    task = asyncio.create_task(_safe_runner())
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


# --- Helpers de negocio y seguridad ---
def _tasa_retencion_actual() -> float:
    raw = os.getenv("SII_TASA_RETENCION", "0.1525").strip()
    try:
        return float(raw)
    except ValueError:
        return 0.1525


def _resolver_correos(req: BHEEmitirRequest) -> tuple[str, str]:
    correo_rec = req.correo_receptor.strip() or (req.correos.paciente.strip() if req.correos else "")
    correo_prof = req.correo_profesional.strip() or (req.correos.profesional.strip() if req.correos else "")
    correo_rec = validar_email_opcional(correo_rec, "correo_receptor")
    correo_prof = validar_email_opcional(correo_prof, "correo_profesional")
    return correo_rec, correo_prof


def _validar_ruts_request(req: BHEEmitirRequest) -> tuple[str, str, str]:
    if not es_rut_valido(req.rut_emisor):
        raise HTTPException(status_code=422, detail="El RUT del contribuyente emisor no es válido (Módulo 11).")
    rut_login_fmt = ""
    if req.rut_login.strip():
        if not es_rut_valido(req.rut_login):
            raise HTTPException(status_code=422, detail="El RUT del representante legal SII no es válido (Módulo 11).")
        rut_login_fmt = formatear_rut_api(req.rut_login)

    if req.tipo_documento == "bhe":
        if not es_rut_valido(req.rut_receptor):
            raise HTTPException(status_code=422, detail="El RUT del receptor no es válido (Módulo 11).")
        rut_receptor_fmt = formatear_rut_api(req.rut_receptor)
    else:
        if req.rut_receptor.strip():
            if not es_rut_valido(req.rut_receptor):
                raise HTTPException(status_code=422, detail="El RUT del receptor no es válido (Módulo 11).")
            rut_receptor_fmt = formatear_rut_api(req.rut_receptor)
        else:
            rut_receptor_fmt = ""

    return formatear_rut_api(req.rut_emisor), rut_receptor_fmt, rut_login_fmt


def _validar_rut_emisor_str(rut_raw: str) -> str:
    if not es_rut_valido(rut_raw):
        raise HTTPException(status_code=422, detail="El RUT del profesional emisor no es válido (Módulo 11).")
    return formatear_rut_api(rut_raw)


def _sanitizar_campos_emision(req: BHEEmitirRequest) -> None:
    limpiar_y_validar_texto_linea(req.glosa, "glosa")
    limpiar_y_validar_texto_linea(req.razon_social_emisor, "razon_social_emisor")
    limpiar_y_validar_texto_linea(req.nombre_receptor, "nombre_receptor")
    limpiar_y_validar_texto_linea(req.nombre_paciente, "nombre_paciente")
    limpiar_y_validar_texto_linea(req.nombre_profesional, "nombre_profesional")
    limpiar_y_validar_texto_linea(req.profesion_profesional, "profesion_profesional")


def _quota_to_schema(q: QuotaStatus) -> QuotaStatusResponse:
    return QuotaStatusResponse(
        plan=q.plan,
        periodo=q.periodo,
        limit=q.limit,
        used=q.used,
        remaining=q.remaining,
        can_emit=q.can_emit,
        annul_limit=q.annul_limit,
        annul_used=q.annul_used,
        annul_remaining=q.annul_remaining,
        can_annul=q.can_annul,
    )


def _verificar_bloqueo_sii(rut_emisor_fmt: str) -> None:
    blocked_seconds = _SII_LOCKOUT.check_blocked(rut_emisor_fmt)
    if blocked_seconds is not None:
        mins = max(1, (blocked_seconds + 59) // 60)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Se detectaron varios intentos fallidos de Clave Tributaria para este RUT. "
                f"Por seguridad espera {mins} minuto(s) antes de reintentar para evitar el bloqueo en sii.cl."
            ),
            headers={"Retry-After": str(blocked_seconds)},
        )


def _registrar_resultado_auth_sii(rut_emisor_fmt: str, estado: str) -> None:
    if estado == "error_autenticacion":
        _SII_LOCKOUT.record_failure(
            rut_emisor_fmt,
            max_failures=_env_int("SII_MAX_AUTH_FAILURES", 3),
            lockout_seconds=_env_int("SII_AUTH_LOCKOUT_SECONDS", 300, minimum=30),
        )
    elif estado not in {"error_navegador", "servidor_ocupado"}:
        _SII_LOCKOUT.record_success(rut_emisor_fmt)


def _exigir_rate_limit_usuario_y_bhe(
    principal: AuthenticatedPrincipal,
    client_ip: str,
    rut_emisor_fmt: str,
):
    ip_or_user = principal.rate_key if not principal.is_admin else f"adm:{client_ip}"
    res_min = exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"bhe_min:{ip_or_user}",
        limit=_env_int("RATE_LIMIT_BHE_PER_MIN", 8),
        window_seconds=60,
        mensaje="Has realizado demasiadas operaciones BHE en menos de un minuto.",
    )
    exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"bhe_hr:{ip_or_user}",
        limit=_env_int("RATE_LIMIT_BHE_PER_HOUR", 50),
        window_seconds=3600,
        mensaje="Se alcanzó el límite horario de solicitudes BHE por cuenta.",
    )
    exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"bhe_rut:{rut_emisor_fmt}",
        limit=_env_int("RATE_LIMIT_RUT_PER_MIN", 8),
        window_seconds=60,
        mensaje="Demasiadas solicitudes seguidas hacia el SII para el mismo RUT.",
    )
    return res_min


def _exigir_rate_limit_api(principal: AuthenticatedPrincipal, client_ip: str):
    key = principal.rate_key if not principal.is_admin else f"adm:{client_ip}"
    return exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"api:{key}",
        limit=_env_int("RATE_LIMIT_API_PER_MIN", 60),
        window_seconds=60,
    )


@asynccontextmanager
async def _admitir_navegador():
    """Limita la cola de espera de Playwright para proteger RAM del contenedor."""
    global _ACTIVE_AND_QUEUED_BROWSERS
    max_queue = _env_int("MAX_BROWSER_QUEUE", 6)
    max_conc = _env_int("MAX_CONCURRENT_BROWSERS", 1)
    max_inflight = max_conc + max_queue

    if _ACTIVE_AND_QUEUED_BROWSERS >= max_inflight:
        raise HTTPException(
            status_code=503,
            detail="El servicio de emisión SII está con alta demanda en este momento. Reintenta en unos segundos.",
            headers={"Retry-After": "10"},
        )

    _ACTIVE_AND_QUEUED_BROWSERS += 1
    try:
        yield
    finally:
        _ACTIVE_AND_QUEUED_BROWSERS = max(0, _ACTIVE_AND_QUEUED_BROWSERS - 1)


def _free_monthly_limits() -> tuple[int, int]:
    free_limit = _env_int("FREE_MONTHLY_BHE_LIMIT", 3)
    free_annul_limit = _env_int("FREE_MONTHLY_ANNUL_LIMIT", free_limit)
    return free_limit, free_annul_limit


def _reservar_operacion_mensual(
    store: TenantStore,
    principal: AuthenticatedPrincipal,
    rut_emisor_fmt: str,
    modo_borrador: bool,
    es_anulacion: bool,
) -> Optional[tuple[str, str]]:
    """Valida RUTs por dispositivo y reserva 1 cupo mensual gratuito (emisión o anulación)."""
    if principal.is_admin:
        return None

    free_limit, free_annul_limit = _free_monthly_limits()
    base_max_ruts = _env_int("MAX_RUTS_PER_DEVICE_MONTH", 2)
    max_ruts = max(base_max_ruts, 5) if principal.plan == "pro" else base_max_ruts

    if modo_borrador:
        allowed_rut = store.check_or_register_device_rut(
            device_id=principal.device_id,
            rut_emisor=rut_emisor_fmt,
            max_ruts_per_device=max_ruts,
        )
        if not allowed_rut:
            raise HTTPException(
                status_code=403,
                detail="Este dispositivo superó el máximo de RUT emisores distintos permitidos en el mes.",
            )
        return None

    if es_anulacion:
        ok, quota, reason = store.reserve_annulment_slot(
            device_id=principal.device_id,
            rut_emisor=rut_emisor_fmt,
            plan=principal.plan,
            plan_expires_at=principal.plan_expires_at,
            free_annul_limit=free_annul_limit,
            max_ruts_per_device=max_ruts,
            free_limit=free_limit,
        )
    else:
        ok, quota, reason = store.reserve_emission_slot(
            device_id=principal.device_id,
            rut_emisor=rut_emisor_fmt,
            plan=principal.plan,
            plan_expires_at=principal.plan_expires_at,
            free_limit=free_limit,
            max_ruts_per_device=max_ruts,
            free_annul_limit=free_annul_limit,
        )

    if not ok:
        if reason == "device_rut_limit":
            raise HTTPException(
                status_code=403,
                detail="Este dispositivo superó el máximo de RUT emisores distintos permitidos en el mes.",
            )
        if es_anulacion:
            raise HTTPException(
                status_code=402,
                detail=(
                    f"Has alcanzado tu cupo mensual gratuito de {quota.annul_limit} anulaciones SII "
                    f"({quota.annul_used}/{quota.annul_limit} usadas en {quota.periodo}). "
                    "Activa Sincronía PRO para emitir y anular boletas sin topes."
                ),
            )
        raise HTTPException(
            status_code=402,
            detail=(
                f"Has alcanzado tu cupo mensual gratuito de {quota.limit} boletas SII "
                f"({quota.used}/{quota.limit} usadas en {quota.periodo}). "
                "Activa Sincronía PRO para emitir boletas ilimitadas."
            ),
        )
    return quota.periodo, rut_emisor_fmt


def _verificar_y_reservar_cupo(
    store: TenantStore,
    principal: AuthenticatedPrincipal,
    rut_emisor_fmt: str,
    modo_borrador: bool,
) -> Optional[tuple[str, str]]:
    """Valida RUTs por dispositivo y reserva 1 cupo mensual si es emisión real gratuita."""
    return _reservar_operacion_mensual(
        store=store,
        principal=principal,
        rut_emisor_fmt=rut_emisor_fmt,
        modo_borrador=modo_borrador,
        es_anulacion=False,
    )


def _verificar_y_reservar_anulacion(
    store: TenantStore,
    principal: AuthenticatedPrincipal,
    rut_emisor_fmt: str,
    modo_borrador: bool,
) -> Optional[tuple[str, str]]:
    """Valida RUTs por dispositivo y reserva 1 cupo mensual si es anulación real gratuita."""
    return _reservar_operacion_mensual(
        store=store,
        principal=principal,
        rut_emisor_fmt=rut_emisor_fmt,
        modo_borrador=modo_borrador,
        es_anulacion=True,
    )


async def _procesar_emision(
    req: BHEEmitirRequest,
    idempotency_key: Optional[str],
    principal: AuthenticatedPrincipal,
) -> BHEEmitirResponse:
    store = get_store()
    _sanitizar_campos_emision(req)
    rut_emisor_fmt, rut_receptor_fmt, rut_login_fmt = _validar_ruts_request(req)
    correo_rec, correo_prof = _resolver_correos(req)
    rut_auth_lock = rut_login_fmt or rut_emisor_fmt
    _verificar_bloqueo_sii(rut_auth_lock)

    tenant_scope = principal.tenant_scope(rut_emisor_fmt)
    if idempotency_key:
        cached_json = store.get_idempotency(tenant_scope, idempotency_key)
        if cached_json:
            cached = BHEEmitirResponse.model_validate_json(cached_json)
            return cached.model_copy(update={"desde_cache_idempotencia": True})

    inflight_key = f"{tenant_scope}:{idempotency_key}" if idempotency_key else None
    loop = asyncio.get_running_loop()
    if inflight_key and inflight_key in _INFLIGHT_IDEMPOTENCY:
        inflight_loop, inflight_fut = _INFLIGHT_IDEMPOTENCY[inflight_key]
        if inflight_loop is loop and not inflight_fut.done():
            res = await asyncio.shield(inflight_fut)
            return res.model_copy(update={"desde_cache_idempotencia": True})

    tasa = _tasa_retencion_actual()
    montos = calcular_montos_tributarios(
        monto=req.monto,
        tipo_documento=req.tipo_documento,
        tipo_retencion=req.tipo_retencion,
        tipo_monto=req.tipo_monto,
        tasa_retencion=tasa,
    )
    monto_bruto = int(montos["monto_bruto"])
    retencion_sii = int(montos["retencion_sii"])
    monto_liquido = int(montos["monto_liquido"])
    tasa_efectiva = float(montos["tasa_retencion"])
    monto_neto = int(montos["monto_neto"])
    monto_iva = int(montos["monto_iva"])
    tasa_iva = float(montos["tasa_iva"])
    tipo_doc = str(montos["tipo_documento"])
    tipo_ret = str(montos["tipo_retencion"])

    incluir_shot = req.incluir_screenshot if req.incluir_screenshot is not None else req.modo_borrador

    inflight_future: Optional[asyncio.Future] = None
    if inflight_key:
        inflight_future = loop.create_future()
        _INFLIGHT_IDEMPOTENCY[inflight_key] = (loop, inflight_future)

    reserva = _verificar_y_reservar_cupo(store, principal, rut_emisor_fmt, req.modo_borrador)
    emision_confirmada = False

    try:
        async with _admitir_navegador():
            if tipo_doc in ("eboleta_exenta", "eboleta_afecta"):
                resultado = await ejecutar_emision_eboleta_sii(
                    rut_emisor=rut_emisor_fmt,
                    clave_tributaria=req.clave_tributaria,
                    monto_total=monto_bruto,
                    glosa=req.glosa,
                    tipo_eboleta="eboleta_exenta" if tipo_doc == "eboleta_exenta" else "eboleta_afecta",
                    rut_receptor=rut_receptor_fmt,
                    nombre_receptor=req.nombre_receptor or req.nombre_paciente,
                    rut_login=rut_login_fmt,
                    razon_social_emisor=req.razon_social_emisor or req.nombre_profesional,
                    modo_borrador=req.modo_borrador,
                    incluir_screenshot=incluir_shot,
                )
            else:
                resultado = await ejecutar_emision_sii(
                    rut_emisor=rut_emisor_fmt,
                    clave_tributaria=req.clave_tributaria,
                    rut_receptor=rut_receptor_fmt,
                    nombre_receptor=req.nombre_receptor,
                    direccion_receptor=req.direccion_receptor,
                    region_receptor=req.region_receptor,
                    comuna_receptor=req.comuna_receptor,
                    monto_bruto=monto_bruto,
                    glosa=req.glosa,
                    tipo_retencion=tipo_ret,  # type: ignore[arg-type]
                    rut_login=rut_login_fmt,
                    razon_social_emisor=req.razon_social_emisor or req.nombre_profesional,
                    modo_borrador=req.modo_borrador,
                    incluir_screenshot=incluir_shot,
                )

        _registrar_resultado_auth_sii(rut_auth_lock, resultado.estado)
        emision_confirmada = bool(resultado.ok and resultado.estado == "emitida")

        if reserva is not None and emision_confirmada:
            store.record_emitted_folio(
                device_id=principal.device_id,
                rut_emisor=rut_emisor_fmt,
                folio=resultado.folio,
                periodo=reserva[0],
            )
        elif reserva is not None and not emision_confirmada:
            store.release_emission_slot(principal.device_id, reserva[1], reserva[0])

        pdf_b64 = base64.b64encode(resultado.pdf_bytes).decode("ascii") if resultado.pdf_bytes else None
        correo_enviado = False
        detalle_correo = ""

        if emision_confirmada and req.enviar_correo and resultado.pdf_bytes:
            if correo_rec:
                correo_enviado, detalle_correo = await enviar_boleta_por_correo(
                    destinatario=correo_rec,
                    cc_profesional=correo_prof,
                    folio=resultado.folio or 0,
                    nombre_paciente=req.nombre_paciente or req.nombre_receptor,
                    nombre_receptor=req.nombre_receptor or req.nombre_paciente,
                    rut_receptor=rut_receptor_fmt,
                    monto_bruto=monto_bruto,
                    retencion_sii=retencion_sii,
                    monto_liquido=monto_liquido,
                    tasa_retencion=tasa_efectiva,
                    glosa=req.glosa,
                    nombre_profesional=req.razon_social_emisor or req.nombre_profesional,
                    profesion_profesional=req.profesion_profesional,
                    pdf_bytes=resultado.pdf_bytes,
                    tipo_documento=tipo_doc,
                    tipo_retencion=tipo_ret,
                    monto_neto=monto_neto,
                    monto_iva=monto_iva,
                )
            else:
                detalle_correo = "Correo del receptor no proporcionado; envío omitido."

        response = BHEEmitirResponse(
            ok=resultado.ok,
            estado=resultado.estado,
            mensaje=resultado.mensaje,
            folio=resultado.folio,
            tipo_documento=tipo_doc,
            tipo_retencion=tipo_ret,
            monto_bruto=monto_bruto,
            retencion_sii=retencion_sii,
            monto_liquido=monto_liquido,
            tasa_retencion=tasa_efectiva,
            monto_neto=monto_neto,
            monto_iva=monto_iva,
            tasa_iva=tasa_iva,
            pdf_base64=pdf_b64,
            pdf_es_oficial_sii=resultado.pdf_es_oficial_sii,
            codigo_verificacion=resultado.codigo_verificacion,
            correo_enviado=correo_enviado,
            detalle_correo=detalle_correo,
            url_final=resultado.url_final,
            resumen_sii=resultado.resumen_sii,
            botones_detectados=resultado.botones_detectados,
            campos_formulario=resultado.campos_formulario,
            alertas_sii=resultado.alertas_sii,
            pasos_ejecutados=resultado.pasos_ejecutados,
            screenshot_base64=resultado.screenshot_base64,
        )

        if idempotency_key and emision_confirmada:
            store.save_idempotency(
                tenant_scope=tenant_scope,
                key=idempotency_key,
                response_json=response.model_dump_json(),
                ttl_seconds=IDEMPOTENCY_TTL_SECONDS,
            )

        if inflight_future and not inflight_future.done():
            inflight_future.set_result(response)
        return response
    except Exception as exc:
        if reserva is not None and not emision_confirmada:
            store.release_emission_slot(principal.device_id, reserva[1], reserva[0])
        if inflight_future and not inflight_future.done():
            inflight_future.set_exception(exc)
        raise
    finally:
        if inflight_key:
            entry = _INFLIGHT_IDEMPOTENCY.get(inflight_key)
            if entry and entry[1] is inflight_future:
                _INFLIGHT_IDEMPOTENCY.pop(inflight_key, None)


_WEB_DIR = (Path(__file__).resolve().parent / "web").resolve()


def _serve_web_file(rel_path: str, media_type: Optional[str] = None, cache_seconds: int = 300) -> FileResponse:
    """Sirve archivos estáticos públicos desde ./web protegiendo contra path traversal."""
    target = (_WEB_DIR / rel_path).resolve()
    if not target.is_relative_to(_WEB_DIR) or not target.is_file():
        raise HTTPException(status_code=404, detail="Recurso no encontrado.")
    resolved_media = media_type or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    resp = FileResponse(path=target, media_type=resolved_media)
    if cache_seconds > 0:
        resp.headers["Cache-Control"] = f"public, max-age={cache_seconds}"
    return resp


# --- Endpoints públicos (Web, Privacidad, Términos y Salud) ---
@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def web_home():
    return _serve_web_file("index.html", "text/html; charset=utf-8", cache_seconds=300)


@app.api_route("/soporte", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/soporte/", methods=["GET", "HEAD"], include_in_schema=False)
async def web_soporte():
    return _serve_web_file("index.html", "text/html; charset=utf-8", cache_seconds=300)


@app.api_route("/privacidad", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/privacidad/", methods=["GET", "HEAD"], include_in_schema=False)
async def web_privacidad():
    return _serve_web_file("privacidad/index.html", "text/html; charset=utf-8", cache_seconds=300)


@app.api_route("/terminos", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/terminos/", methods=["GET", "HEAD"], include_in_schema=False)
async def web_terminos():
    return _serve_web_file("terminos/index.html", "text/html; charset=utf-8", cache_seconds=300)


@app.api_route("/styles.css", methods=["GET", "HEAD"], include_in_schema=False)
async def web_styles():
    return _serve_web_file("styles.css", "text/css; charset=utf-8", cache_seconds=3600)


@app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
async def web_robots():
    return _serve_web_file("robots.txt", "text/plain; charset=utf-8", cache_seconds=3600)


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
async def web_sitemap():
    return _serve_web_file("sitemap.xml", "application/xml; charset=utf-8", cache_seconds=3600)


@app.api_route("/assets/{asset_name}", methods=["GET", "HEAD"], include_in_schema=False)
async def web_asset(asset_name: str):
    if "/" in asset_name or "\\" in asset_name or asset_name in ("", ".", ".."):
        raise HTTPException(status_code=404, detail="Asset no encontrado.")
    return _serve_web_file(f"assets/{asset_name}", cache_seconds=86400)


def _apple_notifications_email_enabled() -> bool:
    """Retorna True solo si se activaron explícitamente alertas por correo para eventos Apple V2."""
    return os.getenv("APPLE_NOTIFICATIONS_EMAIL_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "si",
        "sí",
    }


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {
        "status": "ok",
        "service": "sincronia-bhe-backend",
        "jwt_configured": bool(os.getenv("JWT_SECRET_KEY", "").strip()),
        "handshake_configured": bool(os.getenv("APP_HANDSHAKE_SECRET", "").strip()),
        "admin_key_configured": bool(
            os.getenv("ADMIN_API_KEY", "").strip() or os.getenv("API_SECRET_KEY", "").strip()
        ),
        "api_key_configured": bool(os.getenv("API_SECRET_KEY", "").strip()),
        "gmail_configured": bool(os.getenv("GMAIL_APPS_SCRIPT_URL", "").strip()),
        "resend_configured": bool(os.getenv("RESEND_API_KEY", "").strip()),
        "soporte_configured": bool(os.getenv("SOPORTE_EMAIL", "").strip() or os.getenv("RESEND_REPLY_TO", "").strip()),
        "apple_notifications_endpoint": "/api/v1/apple/notifications",
        "apple_notifications_email_enabled": _apple_notifications_email_enabled(),
        "tasa_retencion_vigente": _tasa_retencion_actual(),
    }


@app.api_route("/admin/monitor", methods=["GET", "HEAD"], include_in_schema=False)
async def admin_monitor_page():
    resp = _serve_web_file("monitor.html", "text/html; charset=utf-8", cache_seconds=0)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@app.get("/api/v1/admin/metrics")
async def obtener_metricas_en_vivo(
    request: Request,
    response: Response,
    limit: int = Query(default=25, ge=1, le=100),
    x_admin_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    """Retorna métricas en tiempo real de dispositivos, suscripciones Apple y emisiones BHE."""
    autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
    client_ip = extraer_ip_cliente(request)
    rate_res = exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"admin_metrics:{client_ip}",
        limit=_env_int("RATE_LIMIT_ADMIN_PER_MIN", 60),
        window_seconds=60,
    )
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    metrics = get_store().get_live_metrics(recent_limit=limit)
    metrics["service"] = "sincronia-bhe-backend"
    metrics["apple_notifications_email_enabled"] = _apple_notifications_email_enabled()
    metrics["monitor_email_configured"] = bool(
        os.getenv("MONITOR_ALERT_EMAIL", "").strip()
        or os.getenv("SOPORTE_EMAIL", "").strip()
        or os.getenv("RESEND_REPLY_TO", "").strip()
    )
    return metrics


@app.post("/api/v1/apple/notifications")
async def recibir_notificacion_apple(
    req: AppleNotificationRequest,
    request: Request,
    response: Response,
):
    """Webhook oficial App Store Server Notifications V2 con verificación criptográfica JWS."""
    client_ip = extraer_ip_cliente(request)
    rate_res = exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"apple_v2:{client_ip}",
        limit=_env_int("RATE_LIMIT_APPLE_WEBHOOK_PER_MIN", 120),
        window_seconds=60,
    )
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    expected_bundle = os.getenv("APPLE_BUNDLE_ID", "com.felipe.consulta360").strip()
    try:
        notif = verificar_notificacion_apple_v2(
            req.signed_payload,
            expected_bundle_id=expected_bundle,
        )
    except StoreKitVerificationError as exc:
        logger.warning("[APPLE_V2] Payload rechazado desde %s: %s", client_ip, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    is_new_event, sub_status = get_store().record_apple_notification(notif)
    logger.info(
        "[APPLE_V2] uuid=%s type=%s subtype=%s env=%s product=%s offer_type=%s offer_id=%s status=%s duplicate=%s",
        notif.notification_uuid,
        notif.notification_type,
        notif.subtype,
        notif.environment,
        notif.product_id,
        notif.offer_type if notif.offer_type is not None else "-",
        notif.offer_identifier or "-",
        sub_status,
        not is_new_event,
    )

    if is_new_event and _apple_notifications_email_enabled():
        _lanzar_tarea_segundo_plano(
            enviar_alerta_apple_notificacion(
                notification_type=notif.notification_type,
                subtype=notif.subtype,
                environment=notif.environment,
                product_id=notif.product_id,
                status=sub_status,
                original_transaction_id=notif.original_transaction_id,
                notification_uuid=notif.notification_uuid,
                expires_at=notif.expires_at,
                auto_renew_status=notif.auto_renew_status,
                price_milliunits=notif.price_milliunits,
                currency=notif.currency,
                offer_type=notif.offer_type,
                offer_identifier=notif.offer_identifier,
            ),
            etiqueta=f"apple_v2:{notif.notification_type}:{notif.notification_uuid}",
        )

    return {
        "ok": True,
        "notification_uuid": notif.notification_uuid,
        "notification_type": notif.notification_type,
        "subtype": notif.subtype,
        "environment": notif.environment,
        "offer_type": notif.offer_type,
        "offer_identifier": notif.offer_identifier,
        "status": sub_status,
        "duplicate": not is_new_event,
    }


@app.post("/api/soporte", include_in_schema=False)
async def enviar_soporte_web(
    req: SoporteContactoRequest,
    request: Request,
    response: Response,
):
    """Recibe consultas desde el formulario web /soporte sin exponer correos en HTML."""
    if req.website.strip():
        return {"ok": True, "mensaje": "Tu consulta fue recibida por el equipo de Sincronía."}

    nombre = limpiar_y_validar_texto_linea(req.nombre, "nombre")
    if len(nombre) < 2:
        raise HTTPException(status_code=422, detail="Ingresa tu nombre completo (mínimo 2 caracteres).")

    correo = validar_email_opcional(req.correo, "correo")
    if not correo:
        raise HTTPException(status_code=422, detail="Ingresa un correo electrónico válido para responderte.")

    motivo = limpiar_y_validar_texto_linea(req.motivo, "motivo") or "Soporte Técnico"
    mensaje_limpio = req.mensaje.replace("\x00", "").strip()
    if len(mensaje_limpio) < 10:
        raise HTTPException(status_code=422, detail="Describe brevemente tu consulta (mínimo 10 caracteres).")

    client_ip = extraer_ip_cliente(request)
    rate_res = exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"soporte:{client_ip}",
        limit=_env_int("RATE_LIMIT_SOPORTE_PER_10MIN", 5),
        window_seconds=600,
        mensaje="Has enviado varias consultas seguidas. Por favor espera unos minutos antes de volver a escribir.",
    )
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    ok, _ = await enviar_consulta_soporte(
        nombre=nombre,
        correo_usuario=correo,
        motivo=motivo,
        mensaje=mensaje_limpio,
    )
    if not ok:
        raise HTTPException(
            status_code=503,
            detail="No pudimos enviar tu consulta en este momento. Inténtalo nuevamente en unos minutos.",
        )

    return {
        "ok": True,
        "mensaje": "¡Mensaje enviado! Te responderemos a la brevedad al correo que indicaste.",
    }


@app.post("/api/v1/auth/session", response_model=AuthSessionResponse)
async def crear_o_renovar_sesion(
    req: AuthSessionRequest,
    request: Request,
    response: Response,
    x_sincronia_timestamp: Optional[str] = Header(default=None),
    x_sincronia_nonce: Optional[str] = Header(default=None),
    x_sincronia_signature: Optional[str] = Header(default=None),
):
    """Emite o renueva un JWT por profesional validando handshake anti-replay y recibos StoreKit 2."""
    store = get_store()
    client_ip = extraer_ip_cliente(request)
    rate_res = exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"auth:{client_ip}",
        limit=_env_int("RATE_LIMIT_AUTH_PER_5MIN", 20),
        window_seconds=300,
        mensaje="Demasiados intentos de autenticación desde esta red.",
    )
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    expected_bundle = os.getenv("APPLE_BUNDLE_ID", "com.felipe.consulta360").strip()
    if req.bundle_id.strip() != expected_bundle:
        raise HTTPException(status_code=403, detail="Bundle ID no autorizado.")

    verificar_handshake_app(
        store=store,
        device_id=req.device_id,
        x_sincronia_timestamp=x_sincronia_timestamp,
        x_sincronia_nonce=x_sincronia_nonce,
        x_sincronia_signature=x_sincronia_signature,
    )

    jwt_secret = os.getenv("JWT_SECRET_KEY", "").strip()
    if not jwt_secret:
        raise HTTPException(status_code=503, detail="JWT_SECRET_KEY no configurada en el servidor.")

    rut_fmt = ""
    if req.rut_emisor.strip():
        rut_fmt = _validar_rut_emisor_str(req.rut_emisor)
        max_ruts = max(_env_int("MAX_RUTS_PER_DEVICE_MONTH", 2), 5)
        if not store.check_or_register_device_rut(req.device_id, rut_fmt, max_ruts_per_device=max_ruts):
            raise HTTPException(
                status_code=403,
                detail="Este dispositivo alcanzó el máximo de RUT emisores distintos permitidos en el mes.",
            )

    entitlement = seleccionar_mejor_entitlement(
        req.storekit_transactions,
        expected_bundle_id=expected_bundle,
    )
    user = store.upsert_user_session(
        device_id=req.device_id,
        rut_emisor=rut_fmt,
        entitlement=entitlement,
        storekit_checked=True,
    )
    logger.info(
        "[SESSION] new_device=%s user=%s plan=%s env=%s rut=%s app=%s",
        user.is_new_device,
        user.user_id,
        user.plan,
        user.apple_environment or "-",
        "yes" if bool(user.rut_emisor) else "no",
        req.app_version or "-",
    )
    if user.is_new_device and os.getenv("NEW_DEVICE_EMAIL_ALERTS", "false").strip().lower() == "true":
        _lanzar_tarea_segundo_plano(
            enviar_alerta_nuevo_dispositivo(
                user_id=user.user_id,
                plan=user.plan,
                app_version=req.app_version,
                rut_configurado=bool(user.rut_emisor),
                client_ip=client_ip,
            ),
            etiqueta=f"new_device:{user.user_id}",
        )

    free_limit, free_annul_limit = _free_monthly_limits()
    quota = store.get_quota_status(
        device_id=user.device_id,
        rut_emisor=user.rut_emisor,
        plan=user.plan,
        plan_expires_at=user.plan_expires_at,
        free_limit=free_limit,
        free_annul_limit=free_annul_limit,
    )
    token, expires_at = crear_jwt_sesion(
        user_id=user.user_id,
        device_id=user.device_id,
        rut_emisor=user.rut_emisor,
        plan=user.plan,
        plan_expires_at=user.plan_expires_at,
        secret=jwt_secret,
        ttl_seconds=SESSION_JWT_TTL_SECONDS,
    )
    return AuthSessionResponse(
        access_token=token,
        expires_at=expires_at,
        user_id=user.user_id,
        rut_emisor=user.rut_emisor,
        plan=user.plan,
        plan_product_id=user.plan_product_id,
        plan_expires_at=user.plan_expires_at,
        quota=_quota_to_schema(quota),
    )


@app.get("/api/v1/account/status", response_model=AccountStatusResponse)
async def estado_cuenta(
    request: Request,
    response: Response,
    rut_emisor: str = "",
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_admin_key: Optional[str] = Header(default=None),
):
    store = get_store()
    principal = autenticar_bhe(store, x_api_key=x_api_key, authorization=authorization, x_admin_key=x_admin_key)
    client_ip = extraer_ip_cliente(request)
    rate_res = _exigir_rate_limit_api(principal, client_ip)
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    rut_check = _validar_rut_emisor_str(rut_emisor) if rut_emisor.strip() else principal.rut_emisor
    free_limit, free_annul_limit = _free_monthly_limits()
    quota = store.get_quota_status(
        device_id=principal.device_id,
        rut_emisor=rut_check,
        plan="pro" if principal.is_admin else principal.plan,
        plan_expires_at=principal.plan_expires_at,
        free_limit=free_limit,
        free_annul_limit=free_annul_limit,
    )
    return AccountStatusResponse(
        user_id=principal.user_id,
        rut_emisor=rut_check,
        plan=quota.plan,
        plan_expires_at=principal.plan_expires_at,
        quota=_quota_to_schema(quota),
    )


@app.post("/api/v1/bhe/emitir", response_model=BHEEmitirResponse)
async def emitir_bhe(
    req: BHEEmitirRequest,
    request: Request,
    response: Response,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_admin_key: Optional[str] = Header(default=None),
    x_idempotency_key: Optional[str] = Header(default=None),
):
    store = get_store()
    principal = autenticar_bhe(store, x_api_key=x_api_key, authorization=authorization, x_admin_key=x_admin_key)
    rut_emisor_fmt = _validar_rut_emisor_str(req.rut_emisor)
    rate_res = _exigir_rate_limit_usuario_y_bhe(principal, extraer_ip_cliente(request), rut_emisor_fmt)
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    idem = (x_idempotency_key or req.idempotency_key or "").strip()[:128] or None
    return await _procesar_emision(req, idem, principal)


@app.post("/api/v1/bhe/emitir-async", response_model=AsyncJobResponse, status_code=202)
async def emitir_bhe_async(
    req: BHEEmitirRequest,
    request: Request,
    response: Response,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_admin_key: Optional[str] = Header(default=None),
    x_idempotency_key: Optional[str] = Header(default=None),
):
    store = get_store()
    principal = autenticar_bhe(store, x_api_key=x_api_key, authorization=authorization, x_admin_key=x_admin_key)
    _sanitizar_campos_emision(req)
    rut_emisor_fmt, _, rut_login_fmt = _validar_ruts_request(req)
    _resolver_correos(req)
    rate_res = _exigir_rate_limit_usuario_y_bhe(principal, extraer_ip_cliente(request), rut_emisor_fmt)
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    _verificar_bloqueo_sii(rut_login_fmt or rut_emisor_fmt)

    max_pending = _env_int("MAX_PENDING_JOBS_PER_USER", 3)
    if not principal.is_admin and store.count_pending_jobs(principal.user_id) >= max_pending:
        raise HTTPException(
            status_code=429,
            detail="Ya tienes emisiones en curso. Espera a que terminen antes de encolar otra.",
            headers={"Retry-After": "10"},
        )

    job_id = str(uuid.uuid4())
    idem = (x_idempotency_key or req.idempotency_key or "").strip()[:128] or None
    store.create_job(
        job_id=job_id,
        owner_sub=principal.user_id,
        rut_emisor=rut_emisor_fmt,
        estado="procesando",
        ttl_seconds=JOB_TTL_SECONDS,
    )
    job = AsyncJobResponse(job_id=job_id, estado="procesando")

    async def runner() -> None:
        try:
            res = await _procesar_emision(req, idem, principal)
            store.update_job(
                job_id=job_id,
                estado="completado" if res.ok else "fallido",
                resultado_json=res.model_dump_json(),
                ttl_seconds=JOB_TTL_SECONDS,
            )
        except HTTPException as http_exc:
            err_res = BHEEmitirResponse(
                ok=False,
                estado="rechazada_politica",
                mensaje=str(http_exc.detail),
            )
            store.update_job(
                job_id=job_id,
                estado="fallido",
                resultado_json=err_res.model_dump_json(),
                ttl_seconds=JOB_TTL_SECONDS,
            )
        except Exception as exc:
            err_res = BHEEmitirResponse(
                ok=False,
                estado="error_servidor",
                mensaje=f"{type(exc).__name__}: {exc}",
            )
            store.update_job(
                job_id=job_id,
                estado="fallido",
                resultado_json=err_res.model_dump_json(),
                ttl_seconds=JOB_TTL_SECONDS,
            )

    task = asyncio.create_task(runner())
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return job


@app.get("/api/v1/bhe/jobs/{job_id}", response_model=AsyncJobResponse)
async def estado_job_bhe(
    job_id: str,
    request: Request,
    response: Response,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_admin_key: Optional[str] = Header(default=None),
):
    store = get_store()
    principal = autenticar_bhe(store, x_api_key=x_api_key, authorization=authorization, x_admin_key=x_admin_key)
    rate_res = _exigir_rate_limit_api(principal, extraer_ip_cliente(request))
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    entry = store.get_job(job_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Trabajo no encontrado o expirado.")
    if not principal.is_admin and entry["owner_sub"] != principal.user_id:
        raise HTTPException(status_code=403, detail="No tienes permiso para consultar este trabajo.")

    resultado = BHEEmitirResponse.model_validate(entry["resultado"]) if entry["resultado"] else None
    return AsyncJobResponse(job_id=entry["job_id"], estado=entry["estado"], resultado=resultado)


@app.post("/api/v1/email/test")
async def probar_resend(
    req: EmailTestRequest,
    request: Request,
    response: Response,
    x_admin_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
    client_ip = extraer_ip_cliente(request)
    rate_res = exigir_rate_limit(
        _RATE_LIMITER,
        bucket=f"email_admin:{client_ip}",
        limit=_env_int("RATE_LIMIT_EMAIL_TEST_PER_5MIN", 10),
        window_seconds=300,
    )
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    dest = validar_email_opcional(req.destinatario, "destinatario")
    if not dest:
        raise HTTPException(status_code=422, detail="El campo 'destinatario' es obligatorio.")
    asunto = limpiar_y_validar_texto_linea(req.asunto, "asunto") or "Prueba de conexión - Sincronía BHE"
    ok, detalle = await enviar_correo_prueba(destinatario=dest, asunto=asunto)
    return {"ok": ok, "detalle": detalle}


@app.post("/api/v1/bhe/anular", response_model=BHEAnularResponse)
async def anular_bhe(
    req: BHEAnularRequest,
    request: Request,
    response: Response,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_admin_key: Optional[str] = Header(default=None),
):
    store = get_store()
    principal = autenticar_bhe(store, x_api_key=x_api_key, authorization=authorization, x_admin_key=x_admin_key)
    rut_emisor_fmt = _validar_rut_emisor_str(req.rut_emisor)
    rut_login_fmt = ""
    if req.rut_login.strip():
        if not es_rut_valido(req.rut_login):
            raise HTTPException(status_code=422, detail="El RUT del representante legal SII no es válido (Módulo 11).")
        rut_login_fmt = formatear_rut_api(req.rut_login)
    rut_auth_lock = rut_login_fmt or rut_emisor_fmt

    rate_res = _exigir_rate_limit_usuario_y_bhe(principal, extraer_ip_cliente(request), rut_emisor_fmt)
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    _verificar_bloqueo_sii(rut_auth_lock)
    reserva = _verificar_y_reservar_anulacion(store, principal, rut_emisor_fmt, req.modo_borrador)

    incluir_shot = req.incluir_screenshot if req.incluir_screenshot is not None else req.modo_borrador
    anulacion_aceptada_sii = False
    doc_kind = (req.tipo_documento or "bhe").strip().lower()
    try:
        async with _admitir_navegador():
            if doc_kind in ("eboleta_exenta", "eboleta_afecta"):
                resultado = await ejecutar_anulacion_eboleta_sii(
                    rut_emisor=rut_emisor_fmt,
                    clave_tributaria=req.clave_tributaria,
                    folio=req.folio,
                    motivo=req.motivo,
                    rut_login=rut_login_fmt,
                    razon_social_emisor=req.razon_social_emisor,
                    modo_borrador=req.modo_borrador,
                    incluir_screenshot=incluir_shot,
                )
            else:
                resultado = await ejecutar_anulacion_sii(
                    rut_emisor=rut_emisor_fmt,
                    clave_tributaria=req.clave_tributaria,
                    folio=req.folio,
                    motivo=req.motivo,
                    rut_login=rut_login_fmt,
                    razon_social_emisor=req.razon_social_emisor,
                    modo_borrador=req.modo_borrador,
                    incluir_screenshot=incluir_shot,
                )

        _registrar_resultado_auth_sii(rut_auth_lock, resultado.estado)
        anulacion_aceptada_sii = bool(resultado.ok)
        if reserva is not None and not anulacion_aceptada_sii:
            store.release_annulment_slot(principal.device_id, reserva[1], reserva[0])

        if resultado.ok and resultado.estado == "anulada" and not req.modo_borrador:
            store.revert_usage_on_annulment(rut_emisor=rut_emisor_fmt, folio=req.folio)
    except Exception:
        if reserva is not None and not anulacion_aceptada_sii:
            store.release_annulment_slot(principal.device_id, reserva[1], reserva[0])
        raise

    return BHEAnularResponse(
        ok=resultado.ok,
        estado=resultado.estado,
        mensaje=resultado.mensaje,
        folio=resultado.folio,
        motivo=resultado.motivo,
        requiere_confirmacion_receptor=resultado.requiere_confirmacion_receptor,
        url_final=resultado.url_final,
        resumen_sii=resultado.resumen_sii,
        botones_detectados=resultado.botones_detectados,
        campos_formulario=resultado.campos_formulario,
        alertas_sii=resultado.alertas_sii,
        pasos_ejecutados=resultado.pasos_ejecutados,
        screenshot_base64=resultado.screenshot_base64,
    )
