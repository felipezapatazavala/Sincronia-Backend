import asyncio
import base64
import hmac
import json
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from email_service import enviar_boleta_por_correo, enviar_consulta_soporte, enviar_correo_prueba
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
from storekit_verifier import seleccionar_mejor_entitlement
from tenant_store import QuotaStatus, TenantStore, mascarar_rut, periodo_actual_chile
from web_routes import (
    _DEFAULT_REEL_PATH,
    _MAX_LANDING_REEL_BYTES,
    build_web_router,
    get_landing_reel_metadata,
    is_launch_promo_active,
    process_due_inactivity_reminders,
    process_due_review_invites,
    resolve_landing_reel_custom_path,
)
from web_store import WebStore

load_dotenv()

ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").strip().lower() == "true"


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    scheduler_task: Optional[asyncio.Task] = None
    inactivity_task: Optional[asyncio.Task] = None
    is_test_env = "unittest" in sys.modules or "pytest" in sys.modules
    enabled = os.getenv("ENABLE_REVIEW_SCHEDULER", "true").strip().lower() == "true" and not is_test_env
    if enabled:
        poll_raw = os.getenv("REVIEW_EMAIL_POLL_SECONDS", "300").strip()
        try:
            poll_sec = max(30, int(poll_raw) if poll_raw else 300)
        except ValueError:
            poll_sec = 300

        async def _review_invite_loop() -> None:
            await asyncio.sleep(20)
            while True:
                try:
                    ws = get_web_store()
                    if ws.target != ":memory:":
                        await process_due_review_invites(ws)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"Fallo no bloqueante en planificador de evaluaciones post-sesión: {exc}", flush=True)
                await asyncio.sleep(poll_sec)

        scheduler_task = asyncio.create_task(_review_invite_loop())

    inactivity_enabled = (
        os.getenv("ENABLE_INACTIVITY_SCHEDULER", "true").strip().lower() == "true" and not is_test_env
    )
    if inactivity_enabled:
        inact_poll_raw = os.getenv("INACTIVITY_POLL_SECONDS", "900").strip()
        try:
            inact_poll_sec = max(60, int(inact_poll_raw) if inact_poll_raw else 900)
        except ValueError:
            inact_poll_sec = 900

        async def _inactivity_reminder_loop() -> None:
            await asyncio.sleep(45)
            while True:
                try:
                    ws = get_web_store()
                    if ws.target != ":memory:":
                        await process_due_inactivity_reminders(ws)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"Fallo no bloqueante en planificador de recordatorios 48h: {exc}", flush=True)
                await asyncio.sleep(inact_poll_sec)

        inactivity_task = asyncio.create_task(_inactivity_reminder_loop())

    try:
        yield
    finally:
        for t in (scheduler_task, inactivity_task):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass


app = FastAPI(
    title="Sincronía APP - Microservicio Emisión BHE SII",
    version="1.2.0",
    description=(
        "Microservicio seguro en la nube para emisión automática de Boletas de Honorarios "
        "Electrónicas (BHE) en el SII y envío del PDF oficial."
    ),
    lifespan=_app_lifespan,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)

_DEFAULT_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost",
    "https://localhost",
    "capacitor://localhost",
    "https://appsincronia.cl",
    "https://www.appsincronia.cl",
    "https://sincronia-web-backend-production.up.railway.app",
    "https://sincronia-bhe-backend-production.up.railway.app",
]
_env_cors = [o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
_allowed_cors = (
    list(dict.fromkeys([*_env_cors, "https://appsincronia.cl", "https://www.appsincronia.cl"]))
    if _env_cors
    else _DEFAULT_CORS_ORIGINS
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_cors,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key", "X-API-Key", "X-Admin-Key"],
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


_BOT_UA_RE = re.compile(
    r"(?:bot|crawler|spider|slurp|mediapartners|facebookexternalhit|meta-externalagent|"
    r"whatsapp|telegrambot|slackbot|twitterbot|linkedinbot|discordbot|"
    r"python-requests|python-httpx|httpx|aiohttp|curl/|wget/|go-http-client|"
    r"headlesschrome|playwright|puppeteer|lighthouse|gtmetrix|pingdom|uptimerobot|"
    r"iphone os 13_2_3)",
    re.IGNORECASE,
)


class _RuntimeTrafficStats:
    """Contadores en memoria de tráfico HTTP y actividad API reciente (sin IPs ni payloads)."""

    def __init__(self, max_events: int = 40) -> None:
        self._lock = threading.Lock()
        self._max_events = max_events
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.started_at = time.time()
            self.total_requests = 0
            self.human_requests = 0
            self.bot_requests = 0
            self.errors_4xx = 0
            self.errors_5xx = 0
            self.categories: Counter[str] = Counter()
            self.human_categories: Counter[str] = Counter()
            self.bot_categories: Counter[str] = Counter()
            self.recent_events: deque[dict] = deque(maxlen=self._max_events)

    @staticmethod
    def _is_bot_ua(user_agent: str) -> bool:
        ua = (user_agent or "").strip()
        return bool(ua and _BOT_UA_RE.search(ua))

    @staticmethod
    def _classify_path(path: str) -> str:
        if path.startswith("/api/v1/web/sync"):
            return "web_sync"
        if path.startswith("/api/v1/web/auth"):
            return "web_auth"
        if path.startswith("/api/v1/web/bhe"):
            return "web_bhe"
        if path.startswith("/api/v1/web/billing"):
            return "web_billing"
        if path.startswith("/api/v1/web/"):
            return "web_crud"
        if path.startswith(("/api/v1/auth/", "/api/v1/bhe", "/api/v1/apple/")):
            return "bhe_ios"
        if path == "/app" or path.startswith("/app/"):
            return "app_web"
        if path in ("/", "/soporte", "/privacidad", "/terminos", "/eliminar-cuenta") or path.startswith("/agendar/"):
            return "landing"
        return "otros"

    def record(
        self,
        method: str,
        path: str,
        status_code: int,
        duration_ms: float,
        user_agent: str = "",
    ) -> None:
        category = self._classify_path(path)
        is_bot = self._is_bot_ua(user_agent)
        is_tracked_api = path.startswith(("/api/v1/web/", "/api/v1/auth/", "/api/v1/bhe", "/api/v1/apple/"))
        with self._lock:
            self.total_requests += 1
            self.categories[category] += 1
            if is_bot:
                self.bot_requests += 1
                self.bot_categories[category] += 1
            else:
                self.human_requests += 1
                self.human_categories[category] += 1
            if 400 <= status_code < 500:
                self.errors_4xx += 1
            elif status_code >= 500:
                self.errors_5xx += 1
            if is_tracked_api and status_code != 404:
                self.recent_events.appendleft(
                    {
                        "ts": time.time(),
                        "method": method,
                        "path": path,
                        "status_code": int(status_code),
                        "duration_ms": round(duration_ms, 1),
                    }
                )

    def snapshot(self) -> dict:
        now = time.time()
        with self._lock:
            return {
                "started_at": self.started_at,
                "uptime_seconds": max(0, int(now - self.started_at)),
                "total_requests": self.total_requests,
                "human_requests": self.human_requests,
                "bot_requests": self.bot_requests,
                "landing_human": self.human_categories["landing"],
                "landing_bot": self.bot_categories["landing"],
                "app_web_human": self.human_categories["app_web"],
                "app_web_bot": self.bot_categories["app_web"],
                "errors_4xx": self.errors_4xx,
                "errors_5xx": self.errors_5xx,
                "por_categoria": {
                    "web_sync": self.categories["web_sync"],
                    "web_auth": self.categories["web_auth"],
                    "web_crud": self.categories["web_crud"],
                    "web_bhe": self.categories["web_bhe"],
                    "web_billing": self.categories["web_billing"],
                    "bhe_ios": self.categories["bhe_ios"],
                    "app_web": self.categories["app_web"],
                    "landing": self.categories["landing"],
                },
                "eventos_api_recientes": list(self.recent_events),
            }


# --- Estado global (single-worker asyncio) ---
_STORE: Optional[TenantStore] = None
_WEB_STORE: Optional[WebStore] = None
_RATE_LIMITER = SlidingWindowRateLimiter()
_SII_LOCKOUT = SIIAuthLockoutTracker()
_TRAFFIC_STATS = _RuntimeTrafficStats()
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


def get_web_store() -> WebStore:
    global _WEB_STORE
    if _WEB_STORE is None:
        _WEB_STORE = WebStore()
    return _WEB_STORE


def reset_runtime_state(db_path: Optional[str] = None, web_db_target: Optional[str] = None) -> None:
    """Reinicia almacén, rate limiters y bloqueos SII (uso en tests)."""
    global _STORE, _WEB_STORE, _ACTIVE_AND_QUEUED_BROWSERS
    _RATE_LIMITER.reset()
    _SII_LOCKOUT.reset()
    _TRAFFIC_STATS.reset()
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

    resolved_web = web_db_target if web_db_target is not None else (":memory:" if db_path == ":memory:" else None)
    if resolved_web is not None:
        if _WEB_STORE is not None:
            _WEB_STORE.close()
        _WEB_STORE = WebStore(target=resolved_web)
    elif _WEB_STORE is not None:
        _WEB_STORE.reset_for_tests()


@app.middleware("http")
async def _security_headers_middleware(request: Request, call_next):
    t0 = time.perf_counter()
    raw_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0]
    host = raw_host.split(":")[0].strip().lower()
    user_agent = request.headers.get("user-agent", "")
    if request.method in ("GET", "HEAD") and host == "www.appsincronia.cl" and request.url.path != "/health":
        target = f"https://appsincronia.cl{request.url.path}"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        _TRAFFIC_STATS.record(request.method, request.url.path, 301, (time.perf_counter() - t0) * 1000.0, user_agent)
        return RedirectResponse(url=target, status_code=301)
    response = await call_next(request)
    _TRAFFIC_STATS.record(request.method, request.url.path, response.status_code, (time.perf_counter() - t0) * 1000.0, user_agent)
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
    http_status: Optional[int] = None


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
        raise HTTPException(status_code=422, detail="El RUT del contribuyente emisor no es válido.")
    rut_login_fmt = ""
    if req.rut_login.strip():
        if not es_rut_valido(req.rut_login):
            raise HTTPException(status_code=422, detail="El RUT del representante legal SII no es válido.")
        rut_login_fmt = formatear_rut_api(req.rut_login)

    if req.tipo_documento == "bhe":
        if not es_rut_valido(req.rut_receptor):
            raise HTTPException(status_code=422, detail="El RUT del receptor no es válido.")
        rut_receptor_fmt = formatear_rut_api(req.rut_receptor)
    else:
        if req.rut_receptor.strip():
            if not es_rut_valido(req.rut_receptor):
                raise HTTPException(status_code=422, detail="El RUT del receptor no es válido.")
            rut_receptor_fmt = formatear_rut_api(req.rut_receptor)
        else:
            rut_receptor_fmt = ""

    return formatear_rut_api(req.rut_emisor), rut_receptor_fmt, rut_login_fmt


def _validar_rut_emisor_str(rut_raw: str) -> str:
    if not es_rut_valido(rut_raw):
        raise HTTPException(status_code=422, detail="El RUT del profesional emisor no es válido.")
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
    free_limit = _env_int("FREE_MONTHLY_BHE_LIMIT", 0, minimum=0)
    free_annul_limit = _env_int("FREE_MONTHLY_ANNUL_LIMIT", free_limit, minimum=0)
    return free_limit, free_annul_limit


def _log_bhe_api(stage: str, rut_emisor: str = "", extra: str = "") -> None:
    """Traza etapas BHE sin exponer RUTs completos, claves ni datos personales."""
    masked = mascarar_rut(rut_emisor) if rut_emisor else "-"
    suffix = f" {extra}" if extra else ""
    print(f"[BHE_API] stage={stage} rut={masked}{suffix}", flush=True)


def _detalle_cupo_402(quota: QuotaStatus, es_anulacion: bool) -> str:
    if es_anulacion:
        if (quota.annul_limit or 0) <= 0:
            return (
                "La anulación directa de boletas en el SII es exclusiva de Sincronía PRO. "
                "Activa Sincronía PRO para anular boletas sin topes."
            )
        return (
            f"Has alcanzado tu cupo mensual gratuito de {quota.annul_limit} anulaciones SII "
            f"({quota.annul_used}/{quota.annul_limit} usadas en {quota.periodo}). "
            "Activa Sincronía PRO para emitir y anular boletas sin topes."
        )
    if (quota.limit or 0) <= 0:
        return (
            "La emisión directa de boletas ante el SII es exclusiva de Sincronía PRO "
            "(incluida en tu prueba inicial de 30 días sin costo). Activa Sincronía PRO para emitir sin topes."
        )
    return (
        f"Has alcanzado tu cupo mensual gratuito de {quota.limit} boletas SII "
        f"({quota.used}/{quota.limit} usadas en {quota.periodo}). "
        "Activa Sincronía PRO para emitir boletas ilimitadas."
    )


def _verificar_elegibilidad_sin_reservar(
    store: TenantStore,
    principal: AuthenticatedPrincipal,
    rut_emisor_fmt: str,
    modo_borrador: bool,
) -> None:
    """Valida plan y cuota sin consumir slot todavía (para pre-chequeo en emitir-async)."""
    if principal.is_admin or modo_borrador:
        return
    free_limit, free_annul_limit = _free_monthly_limits()
    quota = store.get_quota_status(
        device_id=principal.device_id,
        rut_emisor=rut_emisor_fmt,
        plan=principal.plan,
        plan_expires_at=principal.plan_expires_at,
        free_limit=free_limit,
        free_annul_limit=free_annul_limit,
    )
    if not quota.can_emit:
        raise HTTPException(status_code=402, detail=_detalle_cupo_402(quota, es_anulacion=False))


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
        raise HTTPException(status_code=402, detail=_detalle_cupo_402(quota, es_anulacion=es_anulacion))
    return quota.periodo, rut_emisor_fmt


def _verificar_y_reservar_cupo(
    store: TenantStore,
    principal: AuthenticatedPrincipal,
    rut_emisor_fmt: str,
    modo_borrador: bool,
) -> Optional[tuple[str, str]]:
    return _reservar_operacion_mensual(store, principal, rut_emisor_fmt, modo_borrador, es_anulacion=False)


def _verificar_y_reservar_anulacion(
    store: TenantStore,
    principal: AuthenticatedPrincipal,
    rut_emisor_fmt: str,
    modo_borrador: bool,
) -> Optional[tuple[str, str]]:
    return _reservar_operacion_mensual(store, principal, rut_emisor_fmt, modo_borrador, es_anulacion=True)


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
    _log_bhe_api("emision_inicio", rut_emisor_fmt, extra=f"plan={principal.plan} borrador={req.modo_borrador}")

    tenant_scope = principal.tenant_scope(rut_emisor_fmt)
    if idempotency_key:
        cached_json = store.get_idempotency(tenant_scope, idempotency_key)
        if cached_json:
            cached = BHEEmitirResponse.model_validate_json(cached_json)
            _log_bhe_api("idempotency_hit", rut_emisor_fmt, extra=f"folio={cached.folio or 0}")
            return cached.model_copy(update={"desde_cache_idempotencia": True})

    inflight_key = f"{tenant_scope}:{idempotency_key}" if idempotency_key else None
    loop = asyncio.get_running_loop()
    if inflight_key and inflight_key in _INFLIGHT_IDEMPOTENCY:
        inflight_loop, inflight_fut = _INFLIGHT_IDEMPOTENCY[inflight_key]
        if inflight_loop is loop and not inflight_fut.done():
            _log_bhe_api("inflight_join", rut_emisor_fmt)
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
        inflight_future.add_done_callback(lambda fut: None if fut.cancelled() else fut.exception())
        _INFLIGHT_IDEMPOTENCY[inflight_key] = (loop, inflight_future)

    reserva = None
    emision_confirmada = False

    try:
        reserva = _verificar_y_reservar_cupo(store, principal, rut_emisor_fmt, req.modo_borrador)
        _log_bhe_api("cupo_ok", rut_emisor_fmt, extra=f"doc={tipo_doc}")
        async with _admitir_navegador():
            _log_bhe_api("admit_browser", rut_emisor_fmt)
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

        _log_bhe_api(
            "sii_terminado",
            rut_emisor_fmt,
            extra=f"ok={resultado.ok} estado={resultado.estado} folio={resultado.folio or 0}",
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
    except asyncio.CancelledError:
        _log_bhe_api("emision_cancelada", rut_emisor_fmt)
        if reserva is not None and not emision_confirmada:
            store.release_emission_slot(principal.device_id, reserva[1], reserva[0])
        if inflight_future and not inflight_future.done():
            inflight_future.set_exception(
                HTTPException(status_code=503, detail="La solicitud en curso fue cancelada; reintenta nuevamente.")
            )
        raise
    except Exception as exc:
        _log_bhe_api("emision_error", rut_emisor_fmt, extra=f"type={type(exc).__name__}")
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
_APP_WEB_DIR = (Path(__file__).resolve().parent / "app_web").resolve()


def _serve_directory_file(
    base_dir: Path,
    rel_path: str,
    media_type: Optional[str] = None,
    cache_control: Optional[str] = None,
) -> FileResponse:
    """Sirve archivos estáticos públicos protegiendo contra path traversal."""
    target = (base_dir / rel_path).resolve()
    if not target.is_relative_to(base_dir) or not target.is_file():
        raise HTTPException(status_code=404, detail="Recurso no encontrado.")
    if target.suffix == ".webmanifest":
        resolved_media = "application/manifest+json; charset=utf-8"
    else:
        resolved_media = media_type or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    resp = FileResponse(path=target, media_type=resolved_media)
    if cache_control:
        resp.headers["Cache-Control"] = cache_control
    return resp


def _serve_web_file(rel_path: str, media_type: Optional[str] = None, cache_seconds: int = 300) -> FileResponse:
    """Sirve archivos estáticos de la landing pública ./web."""
    cache_ctrl = f"public, max-age={cache_seconds}" if cache_seconds > 0 else None
    return _serve_directory_file(_WEB_DIR, rel_path, media_type=media_type, cache_control=cache_ctrl)


@app.api_route("/app", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/app/", methods=["GET", "HEAD"], include_in_schema=False)
async def pwa_app_index():
    return _serve_directory_file(
        _APP_WEB_DIR,
        "index.html",
        media_type="text/html; charset=utf-8",
        cache_control="no-store, no-cache, must-revalidate, max-age=0",
    )


@app.api_route("/app/{subpath:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def pwa_app_static(subpath: str):
    cleaned = subpath.lstrip("/")
    if not cleaned:
        return await pwa_app_index()
    target = (_APP_WEB_DIR / cleaned).resolve()
    if not target.is_relative_to(_APP_WEB_DIR):
        raise HTTPException(status_code=404, detail="Recurso no encontrado.")
    if target.is_file():
        is_immutable_asset = cleaned.startswith("assets/")
        cache_ctrl = "public, max-age=86400" if is_immutable_asset else "no-store, no-cache, must-revalidate, max-age=0"
        return _serve_directory_file(_APP_WEB_DIR, cleaned, cache_control=cache_ctrl)
    # Solo hace fallback SPA para rutas de navegación sin extensión
    if "." in Path(cleaned).name:
        raise HTTPException(status_code=404, detail="Recurso no encontrado.")
    return await pwa_app_index()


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


@app.api_route("/agendar/{slug}", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/agendar/{slug}/", methods=["GET", "HEAD"], include_in_schema=False)
async def web_public_booking_page(slug: str):
    _ = slug
    return _serve_web_file("agendar.html", "text/html; charset=utf-8", cache_seconds=0)


_ELIMINAR_CUENTA_HTML = """<!doctype html>
<html lang="es-CL">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Eliminar cuenta y datos — Sincronía Consulta</title>
  <link rel="stylesheet" href="/styles.css" />
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #112A36; background: #F5F8FA; margin: 0; padding: 32px 16px; line-height: 1.6; }
    .card { max-width: 720px; margin: 0 auto; background: #FFFFFF; border: 1px solid #DDE6EC; border-radius: 16px; padding: 28px; box-shadow: 0 6px 24px rgba(17, 42, 54, 0.06); }
    h1 { font-size: 1.5rem; margin-top: 0; color: #0F4C5C; }
    h2 { font-size: 1.1rem; margin-top: 24px; color: #0F4C5C; }
    ol, ul { padding-left: 20px; }
    code { background: #EEF4F7; padding: 2px 6px; border-radius: 6px; font-size: 0.92em; }
    .note { background: #F0F7FA; border-left: 4px solid #0F4C5C; padding: 12px 16px; border-radius: 8px; margin-top: 20px; }
    a { color: #0F4C5C; font-weight: 600; }
  </style>
</head>
<body>
  <main class="card">
    <h1>Eliminación de cuenta y datos — Sincronía Consulta</h1>
    <p><strong>Sincronía Consulta</strong> (desarrollada por Felipe Eduardo Zapata Zavala) te permite eliminar tu cuenta y todos tus datos almacenados en la nube en cualquier momento, de forma inmediata y permanente.</p>

    <h2>Opción 1: Eliminación directa desde la app (inmediata)</h2>
    <ol>
      <li>Abre <strong>Sincronía</strong> en iPhone/iPad o en <strong>Sincronía Web</strong> (navegador o PWA instalable en Android, Windows y Mac) e inicia sesión con tu cuenta.</li>
      <li>Ingresa a la pestaña <strong>Mi Consulta</strong>.</li>
      <li>Desplázate hasta la sección <strong>Eliminar cuenta y datos</strong>, presiona <strong>Eliminar mi cuenta y datos</strong> y confirma la acción.</li>
    </ol>

    <h2>Opción 2: Solicitud sin acceso a la app</h2>
    <p>Si ya desinstalaste la app o no puedes iniciar sesión, escribe desde el correo electrónico asociado a tu cuenta a <a href="mailto:sincroniaboletas@gmail.com?subject=Solicitud%20de%20eliminaci%C3%B3n%20de%20cuenta%20Sincron%C3%ADa">sincroniaboletas@gmail.com</a> indicando el asunto <code>Solicitud de eliminación de cuenta Sincronía</code>. Procesaremos la eliminación definitiva en un plazo máximo de 7 días hábiles.</p>

    <h2>¿Qué datos se eliminan y cuáles se conservan?</h2>
    <ul>
      <li><strong>Se eliminan de forma inmediata e irreversible:</strong> credenciales de acceso (correo y vínculos de inicio con Google), perfil profesional (RUT emisor, glosas, plantillas y datos bancarios), ficha clínica de pacientes, citas agendadas, bloqueos de agenda y registros de pagos/cuota asociados en nuestros servidores.</li>
      <li><strong>Suscripciones activas:</strong> eliminar tu cuenta borra los datos de Sincronía, pero debes cancelar renovaciones futuras directamente en la plataforma donde contrataste (<strong>App Store</strong> en iOS, <strong>Mercado Pago</strong> en Sincronía Web, o <strong>Google Play Store → Pagos y suscripciones</strong> cuando aplique).</li>
      <li><strong>Credenciales SII:</strong> Sincronía nunca almacena tu clave tributaria del SII en bases de datos permanentes; solo se utiliza en memoria transitoria al emitir boletas cuando tú lo solicitas.</li>
    </ul>

    <div class="note">
      ¿Tienes dudas sobre privacidad? Revisa nuestra <a href="/privacidad">Política de Privacidad</a> o los <a href="/terminos">Términos y Condiciones</a>.
    </div>
  </main>
</body>
</html>
"""


@app.api_route("/eliminar-cuenta", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/eliminar-cuenta/", methods=["GET", "HEAD"], include_in_schema=False)
async def web_eliminar_cuenta():
    return HTMLResponse(
        content=_ELIMINAR_CUENTA_HTML,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "public, max-age=300"},
    )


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


@app.api_route("/media/reel-dia-a-dia.mp4", methods=["GET", "HEAD"], include_in_schema=False)
async def web_landing_reel_media():
    custom_path = resolve_landing_reel_custom_path()
    target = custom_path if (custom_path.is_file() and custom_path.stat().st_size > 0) else _DEFAULT_REEL_PATH
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Reel no disponible.")
    ext = target.suffix.lower()
    media_type = "video/webm" if ext == ".webm" else ("video/quicktime" if ext == ".mov" else "video/mp4")
    return FileResponse(
        path=target,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=300", "Accept-Ranges": "bytes"},
    )


@app.get("/api/v1/public/landing-reel", include_in_schema=False)
async def public_landing_reel_info():
    return get_landing_reel_metadata(get_web_store())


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
        "tasa_retencion_vigente": _tasa_retencion_actual(),
    }


@app.api_route("/admin/monitor", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/admin/monitor/", methods=["GET", "HEAD"], include_in_schema=False)
async def admin_monitor_page():
    resp = _serve_web_file("monitor.html", "text/html; charset=utf-8", cache_seconds=0)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@app.get("/api/v1/admin/metrics")
async def obtener_metricas_en_vivo(
    request: Request,
    response: Response,
    limit: int = Query(default=30, ge=1, le=100),
    x_admin_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    """Retorna métricas en tiempo real de Cuenta Sincronía (Postgres), BHE, tráfico y configuración."""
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

    now = time.time()
    web_store = get_web_store()
    seed_raw = os.getenv("PROMO_CODES_SEED", "").strip()
    if seed_raw:
        web_store.sync_seed_promo_codes(seed_raw)

    web_metrics = web_store.get_admin_metrics(now_ts=now, recent_limit=limit)
    tenant_metrics = get_store().get_live_metrics(now_ts=now, recent_limit=limit)
    return {
        "generated_at": now,
        "timezone": "America/Santiago",
        "periodo_actual": periodo_actual_chile(now),
        "service": "sincronia-web-backend",
        "database_engine": "postgresql" if web_store.is_postgres else "sqlite",
        "configuracion": {
            "google_oauth_configured": bool(os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()),
            "mercadopago_configured": bool(os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()),
            "google_play_configured": bool(os.getenv("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()),
            "gmail_configured": bool(os.getenv("GMAIL_APPS_SCRIPT_URL", "").strip()),
            "resend_configured": bool(os.getenv("RESEND_API_KEY", "").strip()),
            "soporte_configured": bool(
                os.getenv("SOPORTE_EMAIL", "").strip() or os.getenv("RESEND_REPLY_TO", "").strip()
            ),
            "handshake_configured": bool(os.getenv("APP_HANDSHAKE_SECRET", "").strip()),
            "review_demo_configured": bool(os.getenv("REVIEW_PRO_EMAILS", "").strip()),
            "promo_lanzamiento_activa": is_launch_promo_active(),
            "free_bhe_limit": _env_int("FREE_MONTHLY_BHE_LIMIT", 0, minimum=0),
            "tasa_retencion_vigente": _tasa_retencion_actual(),
        },
        "trafico_en_memoria": _TRAFFIC_STATS.snapshot(),
        "inactividad_48h": web_store.get_inactivity_stats(now_ts=now),
        "landing_reel": get_landing_reel_metadata(web_store),
        **web_metrics,
        **tenant_metrics,
    }


def _is_supported_video_header(head: bytes, content_type: str = "") -> bool:
    if len(head) < 12:
        return False
    # MP4 / M4V / MOV ISO Base Media File (`....ftyp`)
    if head[4:8] == b"ftyp":
        return True
    # WebM / Matroska EBML header
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return True
    return False


@app.post("/api/v1/admin/landing-reel", include_in_schema=False)
async def admin_upload_landing_reel(
    request: Request,
    title: str = Query(default="", max_length=120),
    caption: str = Query(default="", max_length=280),
    x_admin_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
    target = resolve_landing_reel_custom_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    total_bytes = 0
    header_buf = bytearray()

    try:
        with open(tmp_path, "wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > _MAX_LANDING_REEL_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="El reel supera el límite de 45 MB. Comprímelo a H.264 MP4 para web.",
                    )
                if len(header_buf) < 64:
                    header_buf.extend(chunk[: 64 - len(header_buf)])
                fh.write(chunk)
        if total_bytes < 1024 or not _is_supported_video_header(bytes(header_buf), request.headers.get("content-type", "")):
            raise HTTPException(
                status_code=422,
                detail="Archivo inválido. Sube un video MP4, MOV o WebM válido.",
            )
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    web_store = get_web_store()
    clean_title = limpiar_y_validar_texto_linea(title, "title")
    clean_caption = limpiar_y_validar_texto_linea(caption, "caption")
    web_store.set_config(
        "landing_reel_meta",
        json.dumps(
            {
                "title": clean_title,
                "caption": clean_caption,
                "updatedAt": time.time(),
                "sizeBytes": total_bytes,
            }
        ),
    )
    return {"ok": True, "reel": get_landing_reel_metadata(web_store)}


@app.delete("/api/v1/admin/landing-reel", include_in_schema=False)
async def admin_reset_landing_reel(
    x_admin_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
    target = resolve_landing_reel_custom_path()
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass
    web_store = get_web_store()
    web_store.delete_config("landing_reel_meta")
    return {"ok": True, "reel": get_landing_reel_metadata(web_store)}


@app.post("/api/v1/admin/notifications/run-inactivity", include_in_schema=False)
async def admin_run_inactivity_notifications(
    x_admin_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    autenticar_admin(x_admin_key=x_admin_key, x_api_key=x_api_key, authorization=authorization)
    ws = get_web_store()
    summary = await process_due_inactivity_reminders(ws)
    return {"ok": True, "summary": summary, "stats": ws.get_inactivity_stats()}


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
    principal = autenticar_bhe(
        store,
        x_api_key=x_api_key,
        authorization=authorization,
        x_admin_key=x_admin_key,
        web_store=get_web_store(),
    )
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
    principal = autenticar_bhe(
        store,
        x_api_key=x_api_key,
        authorization=authorization,
        x_admin_key=x_admin_key,
        web_store=get_web_store(),
    )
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
    principal = autenticar_bhe(
        store,
        x_api_key=x_api_key,
        authorization=authorization,
        x_admin_key=x_admin_key,
        web_store=get_web_store(),
    )
    _sanitizar_campos_emision(req)
    rut_emisor_fmt, _, rut_login_fmt = _validar_ruts_request(req)
    _resolver_correos(req)
    rate_res = _exigir_rate_limit_usuario_y_bhe(principal, extraer_ip_cliente(request), rut_emisor_fmt)
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    _verificar_bloqueo_sii(rut_login_fmt or rut_emisor_fmt)
    _verificar_elegibilidad_sin_reservar(store, principal, rut_emisor_fmt, req.modo_borrador)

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
                http_status=http_exc.status_code,
            )
            store.update_job(
                job_id=job_id,
                estado="fallido",
                resultado_json=err_res.model_dump_json(),
                ttl_seconds=JOB_TTL_SECONDS,
            )
        except asyncio.CancelledError:
            err_res = BHEEmitirResponse(
                ok=False,
                estado="cancelada",
                mensaje="La emisión fue interrumpida por un reinicio temporal del servidor. Puedes reintentar.",
                http_status=503,
            )
            store.update_job(
                job_id=job_id,
                estado="fallido",
                resultado_json=err_res.model_dump_json(),
                ttl_seconds=JOB_TTL_SECONDS,
            )
            raise
        except Exception as exc:
            err_res = BHEEmitirResponse(
                ok=False,
                estado="error_servidor",
                mensaje=f"{type(exc).__name__}: {exc}",
                http_status=500,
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
    principal = autenticar_bhe(
        store,
        x_api_key=x_api_key,
        authorization=authorization,
        x_admin_key=x_admin_key,
        web_store=get_web_store(),
    )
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


async def _ejecutar_anulacion_unificada(
    *,
    rut_emisor: str,
    clave_tributaria: str,
    folio: int,
    motivo: Literal["error_digitacion", "no_pago", "no_prestacion"] = "error_digitacion",
    tipo_documento: str = "bhe",
    rut_login: str = "",
    razon_social_emisor: str = "",
    modo_borrador: bool = False,
    incluir_screenshot: bool = False,
    **kwargs,
):
    doc_kind = (tipo_documento or "bhe").strip().lower()
    if doc_kind in ("eboleta_exenta", "eboleta_afecta"):
        return await ejecutar_anulacion_eboleta_sii(
            rut_emisor=rut_emisor,
            clave_tributaria=clave_tributaria,
            folio=folio,
            motivo=motivo,
            rut_login=rut_login,
            razon_social_emisor=razon_social_emisor,
            modo_borrador=modo_borrador,
            incluir_screenshot=incluir_screenshot,
            **kwargs,
        )
    return await ejecutar_anulacion_sii(
        rut_emisor=rut_emisor,
        clave_tributaria=clave_tributaria,
        folio=folio,
        motivo=motivo,
        rut_login=rut_login,
        razon_social_emisor=razon_social_emisor,
        modo_borrador=modo_borrador,
        incluir_screenshot=incluir_screenshot,
        **kwargs,
    )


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
    principal = autenticar_bhe(
        store,
        x_api_key=x_api_key,
        authorization=authorization,
        x_admin_key=x_admin_key,
        web_store=get_web_store(),
    )
    rut_emisor_fmt = _validar_rut_emisor_str(req.rut_emisor)
    rut_login_fmt = ""
    if req.rut_login.strip():
        if not es_rut_valido(req.rut_login):
            raise HTTPException(status_code=422, detail="El RUT del representante legal SII no es válido.")
        rut_login_fmt = formatear_rut_api(req.rut_login)
    rut_auth_lock = rut_login_fmt or rut_emisor_fmt

    rate_res = _exigir_rate_limit_usuario_y_bhe(principal, extraer_ip_cliente(request), rut_emisor_fmt)
    for k, v in headers_rate_limit(rate_res).items():
        response.headers[k] = v

    _verificar_bloqueo_sii(rut_auth_lock)
    reserva = _verificar_y_reservar_anulacion(store, principal, rut_emisor_fmt, req.modo_borrador)
    _log_bhe_api("anulacion_inicio", rut_emisor_fmt, extra=f"doc={req.tipo_documento}")

    incluir_shot = req.incluir_screenshot if req.incluir_screenshot is not None else req.modo_borrador
    anulacion_aceptada_sii = False
    try:
        async with _admitir_navegador():
            _log_bhe_api("anulacion_admit_browser", rut_emisor_fmt)
            resultado = await _ejecutar_anulacion_unificada(
                rut_emisor=rut_emisor_fmt,
                clave_tributaria=req.clave_tributaria,
                folio=req.folio,
                motivo=req.motivo,
                tipo_documento=req.tipo_documento,
                rut_login=rut_login_fmt,
                razon_social_emisor=req.razon_social_emisor,
                modo_borrador=req.modo_borrador,
                incluir_screenshot=incluir_shot,
            )

        _log_bhe_api("anulacion_terminada", rut_emisor_fmt, extra=f"ok={resultado.ok} estado={resultado.estado}")
        _registrar_resultado_auth_sii(rut_auth_lock, resultado.estado)
        anulacion_aceptada_sii = bool(resultado.ok)
        if reserva is not None and not anulacion_aceptada_sii:
            store.release_annulment_slot(principal.device_id, reserva[1], reserva[0])

        if resultado.ok and resultado.estado == "anulada" and not req.modo_borrador:
            store.revert_usage_on_annulment(rut_emisor=rut_emisor_fmt, folio=req.folio)
    except asyncio.CancelledError:
        _log_bhe_api("anulacion_cancelada", rut_emisor_fmt)
        if reserva is not None and not anulacion_aceptada_sii:
            store.release_annulment_slot(principal.device_id, reserva[1], reserva[0])
        raise
    except Exception as exc:
        _log_bhe_api("anulacion_error", rut_emisor_fmt, extra=f"type={type(exc).__name__}")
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


app.include_router(
    build_web_router(
        get_store=get_store,
        get_web_store=get_web_store,
        process_emission=_procesar_emision,
        run_annulment=_ejecutar_anulacion_unificada,
        admit_browser=_admitir_navegador,
        check_sii_lockout=_verificar_bloqueo_sii,
        record_sii_result=_registrar_resultado_auth_sii,
        enforce_bhe_rate_limit=_exigir_rate_limit_usuario_y_bhe,
        enforce_api_rate_limit=_exigir_rate_limit_api,
        emit_request_model=BHEEmitirRequest,
        rate_limiter=_RATE_LIMITER,
        jwt_ttl_seconds=SESSION_JWT_TTL_SECONDS,
    )
)
