import asyncio
import base64
import hmac
import os
import time
import uuid
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from email_service import enviar_boleta_por_correo, enviar_correo_prueba
from rut_utils import calcular_montos_bhe, es_rut_valido, formatear_rut_api
from sii_automator import ejecutar_anulacion_sii, ejecutar_emision_sii

load_dotenv()

app = FastAPI(
    title="Sincronía APP - Microservicio Emisión BHE SII",
    version="1.1.0",
    description=(
        "Microservicio ligero en la nube para emisión automática de Boletas de Honorarios "
        "Electrónicas (BHE) en el SII y envío del PDF oficial vía Resend."
    ),
)

IDEMPOTENCY_TTL_SECONDS = 900
JOB_TTL_SECONDS = 1800
MAX_CACHE_ENTRIES = 500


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


class BHEEmitirRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rut_emisor: str = Field(validation_alias=AliasChoices("rut_emisor", "rutEmisor"))
    clave_tributaria: str = Field(
        min_length=1,
        validation_alias=AliasChoices("clave_tributaria", "claveTributaria", "clave"),
    )
    rut_receptor: str = Field(validation_alias=AliasChoices("rut_receptor", "rutReceptor"))
    nombre_receptor: str = Field(
        default="",
        validation_alias=AliasChoices("nombre_receptor", "nombreReceptor"),
    )
    direccion_receptor: str = Field(
        default="",
        validation_alias=AliasChoices("direccion_receptor", "direccionReceptor"),
    )
    region_receptor: str = Field(
        default="",
        validation_alias=AliasChoices("region_receptor", "regionReceptor"),
    )
    comuna_receptor: str = Field(
        default="",
        validation_alias=AliasChoices("comuna_receptor", "comunaReceptor"),
    )
    correo_receptor: str = Field(
        default="",
        validation_alias=AliasChoices("correo_receptor", "correoReceptor", "correoPaciente", "emailReceptor"),
    )
    monto: int = Field(gt=0)
    tipo_monto: Literal["bruto", "liquido"] = Field(
        default="bruto",
        validation_alias=AliasChoices("tipo_monto", "tipoMonto"),
    )
    tipo_retencion: Literal["emisor", "receptor"] = Field(
        default="emisor",
        validation_alias=AliasChoices("tipo_retencion", "tipoRetencion"),
    )
    glosa: str = Field(min_length=2, max_length=300)
    nombre_paciente: str = Field(
        default="",
        validation_alias=AliasChoices("nombre_paciente", "nombrePaciente"),
    )
    nombre_profesional: str = Field(
        default="",
        validation_alias=AliasChoices("nombre_profesional", "nombreProfesional"),
    )
    profesion_profesional: str = Field(
        default="",
        validation_alias=AliasChoices("profesion_profesional", "profesionProfesional"),
    )
    correo_profesional: str = Field(
        default="",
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
        validation_alias=AliasChoices("idempotency_key", "idempotencyKey"),
    )


class BHEEmitirResponse(BaseModel):
    ok: bool
    estado: str
    mensaje: str
    folio: Optional[int] = None
    monto_bruto: int = 0
    retencion_sii: int = 0
    monto_liquido: int = 0
    tasa_retencion: float = 0.1525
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
    destinatario: str
    asunto: str = "Prueba de conexión Resend - Sincronía BHE"


class BHEAnularRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rut_emisor: str = Field(validation_alias=AliasChoices("rut_emisor", "rutEmisor"))
    clave_tributaria: str = Field(
        min_length=1,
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


_IDEMPOTENCY_CACHE: dict[str, tuple[float, BHEEmitirResponse]] = {}
_INFLIGHT_IDEMPOTENCY: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future]] = {}
_JOBS: dict[str, tuple[float, AsyncJobResponse]] = {}
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _limpiar_caches() -> None:
    now = time.monotonic()
    for key in [k for k, (ts, _) in _IDEMPOTENCY_CACHE.items() if now - ts > IDEMPOTENCY_TTL_SECONDS]:
        _IDEMPOTENCY_CACHE.pop(key, None)
    for key in [k for k, (ts, _) in _JOBS.items() if now - ts > JOB_TTL_SECONDS]:
        _JOBS.pop(key, None)
    while len(_IDEMPOTENCY_CACHE) > MAX_CACHE_ENTRIES:
        oldest = next(iter(_IDEMPOTENCY_CACHE))
        _IDEMPOTENCY_CACHE.pop(oldest, None)
    while len(_JOBS) > MAX_CACHE_ENTRIES:
        oldest = next(iter(_JOBS))
        _JOBS.pop(oldest, None)


def _verificar_api_key(x_api_key: Optional[str], authorization: Optional[str]) -> None:
    expected = os.getenv("API_SECRET_KEY", "").strip()
    allow_insecure = os.getenv("ALLOW_INSECURE_NO_AUTH", "").strip().lower() == "true"

    if not expected:
        if allow_insecure:
            return
        raise HTTPException(
            status_code=503,
            detail="API_SECRET_KEY no configurada en el servidor. Configúrala antes de exponer el servicio.",
        )

    provided = (x_api_key or "").strip()
    if not provided and authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            provided = parts[1].strip()

    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="API Key inválida o ausente.")


def _tasa_retencion_actual() -> float:
    raw = os.getenv("SII_TASA_RETENCION", "0.1525").strip()
    try:
        return float(raw)
    except ValueError:
        return 0.1525


def _resolver_correos(req: BHEEmitirRequest) -> tuple[str, str]:
    correo_rec = req.correo_receptor.strip() or (req.correos.paciente.strip() if req.correos else "")
    correo_prof = req.correo_profesional.strip() or (req.correos.profesional.strip() if req.correos else "")
    return correo_rec, correo_prof


def _validar_ruts_request(req: BHEEmitirRequest) -> tuple[str, str]:
    if not es_rut_valido(req.rut_emisor):
        raise HTTPException(status_code=422, detail="El RUT del profesional emisor no es válido (Módulo 11).")
    if not es_rut_valido(req.rut_receptor):
        raise HTTPException(status_code=422, detail="El RUT del receptor no es válido (Módulo 11).")
    return formatear_rut_api(req.rut_emisor), formatear_rut_api(req.rut_receptor)


async def _procesar_emision(req: BHEEmitirRequest, idempotency_key: Optional[str]) -> BHEEmitirResponse:
    _limpiar_caches()
    if idempotency_key and idempotency_key in _IDEMPOTENCY_CACHE:
        _, cached = _IDEMPOTENCY_CACHE[idempotency_key]
        return cached.model_copy(update={"desde_cache_idempotencia": True})

    loop = asyncio.get_running_loop()
    if idempotency_key and idempotency_key in _INFLIGHT_IDEMPOTENCY:
        inflight_loop, inflight_fut = _INFLIGHT_IDEMPOTENCY[idempotency_key]
        if inflight_loop is loop and not inflight_fut.done():
            res = await asyncio.shield(inflight_fut)
            return res.model_copy(update={"desde_cache_idempotencia": True})

    rut_emisor_fmt, rut_receptor_fmt = _validar_ruts_request(req)
    tasa = _tasa_retencion_actual()
    monto_bruto, retencion_sii, monto_liquido = calcular_montos_bhe(
        monto=req.monto,
        tipo_monto=req.tipo_monto,
        tasa_retencion=tasa,
    )
    incluir_shot = req.incluir_screenshot if req.incluir_screenshot is not None else req.modo_borrador

    inflight_future: Optional[asyncio.Future] = None
    if idempotency_key:
        inflight_future = loop.create_future()
        _INFLIGHT_IDEMPOTENCY[idempotency_key] = (loop, inflight_future)

    try:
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
            tipo_retencion=req.tipo_retencion,
            modo_borrador=req.modo_borrador,
            incluir_screenshot=incluir_shot,
        )

        pdf_b64 = base64.b64encode(resultado.pdf_bytes).decode("ascii") if resultado.pdf_bytes else None
        correo_enviado = False
        detalle_correo = ""
        correo_rec, correo_prof = _resolver_correos(req)

        if resultado.ok and resultado.estado == "emitida" and req.enviar_correo and resultado.pdf_bytes:
            if correo_rec:
                correo_enviado, detalle_correo = await enviar_boleta_por_correo(
                    destinatario=correo_rec,
                    cc_profesional=correo_prof,
                    folio=resultado.folio or 0,
                    nombre_paciente=req.nombre_paciente or req.nombre_receptor,
                    nombre_receptor=req.nombre_receptor,
                    rut_receptor=rut_receptor_fmt,
                    monto_bruto=monto_bruto,
                    retencion_sii=retencion_sii,
                    monto_liquido=monto_liquido,
                    tasa_retencion=tasa,
                    glosa=req.glosa,
                    nombre_profesional=req.nombre_profesional,
                    profesion_profesional=req.profesion_profesional,
                    pdf_bytes=resultado.pdf_bytes,
                )
            else:
                detalle_correo = "Correo del receptor no proporcionado; envío omitido."

        response = BHEEmitirResponse(
            ok=resultado.ok,
            estado=resultado.estado,
            mensaje=resultado.mensaje,
            folio=resultado.folio,
            monto_bruto=monto_bruto,
            retencion_sii=retencion_sii,
            monto_liquido=monto_liquido,
            tasa_retencion=tasa,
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

        if idempotency_key and response.ok and response.estado == "emitida":
            _IDEMPOTENCY_CACHE[idempotency_key] = (time.monotonic(), response)

        if inflight_future and not inflight_future.done():
            inflight_future.set_result(response)
        return response
    except Exception as exc:
        if inflight_future and not inflight_future.done():
            inflight_future.set_exception(exc)
        raise
    finally:
        if idempotency_key:
            entry = _INFLIGHT_IDEMPOTENCY.get(idempotency_key)
            if entry and entry[1] is inflight_future:
                _INFLIGHT_IDEMPOTENCY.pop(idempotency_key, None)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "sincronia-bhe-backend",
        "api_key_configured": bool(os.getenv("API_SECRET_KEY", "").strip()),
        "gmail_configured": bool(os.getenv("GMAIL_APPS_SCRIPT_URL", "").strip()),
        "resend_configured": bool(os.getenv("RESEND_API_KEY", "").strip()),
        "tasa_retencion_vigente": _tasa_retencion_actual(),
    }


@app.post("/api/v1/bhe/emitir", response_model=BHEEmitirResponse)
async def emitir_bhe(
    req: BHEEmitirRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_idempotency_key: Optional[str] = Header(default=None),
):
    _verificar_api_key(x_api_key, authorization)
    idem = (x_idempotency_key or req.idempotency_key or "").strip() or None
    return await _procesar_emision(req, idem)


@app.post("/api/v1/bhe/emitir-async", response_model=AsyncJobResponse, status_code=202)
async def emitir_bhe_async(
    req: BHEEmitirRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_idempotency_key: Optional[str] = Header(default=None),
):
    _verificar_api_key(x_api_key, authorization)
    _validar_ruts_request(req)
    _limpiar_caches()

    job_id = str(uuid.uuid4())
    idem = (x_idempotency_key or req.idempotency_key or "").strip() or None
    job = AsyncJobResponse(job_id=job_id, estado="procesando")
    _JOBS[job_id] = (time.monotonic(), job)

    async def runner() -> None:
        try:
            res = await _procesar_emision(req, idem)
            _JOBS[job_id] = (
                time.monotonic(),
                AsyncJobResponse(job_id=job_id, estado="completado" if res.ok else "fallido", resultado=res),
            )
        except Exception as exc:
            _JOBS[job_id] = (
                time.monotonic(),
                AsyncJobResponse(
                    job_id=job_id,
                    estado="fallido",
                    resultado=BHEEmitirResponse(
                        ok=False,
                        estado="error_servidor",
                        mensaje=f"{type(exc).__name__}: {exc}",
                    ),
                ),
            )

    task = asyncio.create_task(runner())
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return job


@app.get("/api/v1/bhe/jobs/{job_id}", response_model=AsyncJobResponse)
async def estado_job_bhe(
    job_id: str,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verificar_api_key(x_api_key, authorization)
    _limpiar_caches()
    entry = _JOBS.get(job_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Trabajo no encontrado o expirado.")
    return entry[1]


@app.post("/api/v1/email/test")
async def probar_resend(
    req: EmailTestRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verificar_api_key(x_api_key, authorization)
    ok, detalle = await enviar_correo_prueba(destinatario=req.destinatario, asunto=req.asunto)
    return {"ok": ok, "detalle": detalle}


@app.post("/api/v1/bhe/anular", response_model=BHEAnularResponse)
async def anular_bhe(
    req: BHEAnularRequest,
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _verificar_api_key(x_api_key, authorization)
    if not es_rut_valido(req.rut_emisor):
        raise HTTPException(status_code=422, detail="El RUT del profesional emisor no es válido (Módulo 11).")

    rut_emisor_fmt = formatear_rut_api(req.rut_emisor)
    incluir_shot = req.incluir_screenshot if req.incluir_screenshot is not None else req.modo_borrador
    resultado = await ejecutar_anulacion_sii(
        rut_emisor=rut_emisor_fmt,
        clave_tributaria=req.clave_tributaria,
        folio=req.folio,
        motivo=req.motivo,
        modo_borrador=req.modo_borrador,
        incluir_screenshot=incluir_shot,
    )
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
