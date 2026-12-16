import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from public_booking import (
    BookingError,
    REVIEW_DISPLAY_MODES,
    REVIEW_STATUSES,
    build_default_booking_settings,
    compute_available_slots,
    extract_public_social_links,
    format_review_month_year_es,
    format_reviewer_display_name,
    generate_manage_token,
    hash_manage_token,
    normalize_booking_slug,
    sanitize_booking_settings_payload,
    suggest_booking_slug,
    validate_review_submission,
    validate_slot_still_available,
)
from rut_utils import es_rut_valido, formatear_rut_visual, limpiar_rut
from tenant_store import inicio_dia_chile, mascarar_rut, resolver_database_path


def _norm_rut_key(rut: str) -> str:
    """Retorna clave canónica '<cuerpo>-<DV>' para comparar RUTs sin puntos, espacios ni ceros iniciales."""
    cuerpo, dv = limpiar_rut(rut or "")
    if not cuerpo or not dv or not cuerpo.isdigit() or len(cuerpo) < 6:
        return ""
    return f"{int(cuerpo)}-{dv}"


def _sanitize_pdf_url(url: str) -> str:
    """Elimina enlaces legados de integraciones discontinuadas (p. ej. RedCumbre)."""
    clean = str(url or "").strip()
    if not clean:
        return ""
    if "redcumbre" in clean.lower():
        return ""
    return clean


_PG_BIGINT_MAX = 9_000_000_000_000_000


def _safe_nonneg_bigint(raw: Any, default: int = 0) -> int:
    """Convierte a entero no negativo acotado a BIGINT para evitar NumericValueOutOfRange."""
    if raw is None or raw == "":
        return max(0, default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return max(0, default)
    if val < 0:
        return 0
    if val > _PG_BIGINT_MAX:
        return _PG_BIGINT_MAX
    return val


def mascarar_email(email: str) -> str:
    """Enmascara un correo conservando prefijo corto y dominio para diagnóstico administrativo."""
    clean = (email or "").strip().lower()
    if not clean:
        return ""
    if "@" not in clean:
        return "***"
    local, domain = clean.split("@", 1)
    prefix_len = 1 if len(local) <= 2 else 3
    return f"{local[:prefix_len]}***@{domain}"


_INTERNAL_MONITOR_DOMAINS = {
    "sincronia.cl",
    "consulta360.cl",
    "appsincronia.cl",
    "example.com",
    "example.org",
    "example.net",
}
_INTERNAL_MONITOR_LOCAL_PREFIXES = (
    "qa.",
    "qa-",
    "qa_",
    "test.",
    "test-",
    "test_",
    "testing.",
    "testing-",
    "demo.",
    "demo-",
    "review.",
    "review-",
    "sandbox.",
    "staging.",
)
_INTERNAL_MONITOR_LOCAL_EXACT = {
    "qa",
    "test",
    "testing",
    "demo",
    "review",
    "reviewer",
    "apple.review",
    "applereview",
}


def _env_email_set(var_name: str) -> set[str]:
    raw = os.getenv(var_name, "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _classify_internal_account(email: str, plan_source: str = "") -> tuple[bool, str]:
    """Distingue cuentas QA/demo/internas de cuentas clínicas reales sin exponer PII."""
    clean_email = (email or "").strip().lower()
    src = (plan_source or "").strip().lower()
    if src == "review_demo":
        return True, "review_demo"
    if clean_email:
        internal_env = _env_email_set("MONITOR_INTERNAL_EMAILS") | _env_email_set("REVIEW_PRO_EMAILS")
        if clean_email in internal_env:
            return True, "env_list"
        if "@" in clean_email:
            local, domain = clean_email.split("@", 1)
            if domain in _INTERNAL_MONITOR_DOMAINS or domain.endswith((".local", ".test", ".invalid")):
                return True, "internal_domain"
            if local in _INTERNAL_MONITOR_LOCAL_EXACT or local.startswith(_INTERNAL_MONITOR_LOCAL_PREFIXES):
                return True, "qa_prefix"
    return False, ""

DEFAULT_GLOSAS_BOLETA = {
    "prestacionPersonalizada": "",
    "plantillaPresencial": "1x SESIÓN DE {prestacion} (PRESENCIAL) {profesional} RUT {rut} ({fecha})",
    "plantillaOnline": "1x SESIÓN DE {prestacion} (ONLINE) {profesional} RUT {rut} ({fecha})",
    "incluirModalidadAutomatica": True,
}

DEFAULT_PERFIL_PROFESIONAL = {
    "nombre": "",
    "profesion": "",
    "correo": "",
    "telefono": "",
    "direccionConsulta": "",
    "instagram": "",
    "facebook": "",
    "tiktok": "",
    "redX": "",
    "linkReunionVirtual": "",
    "titularCuenta": "",
    "rutBanco": "",
    "nombreBanco": "",
    "tipoCuenta": "Cuenta Corriente",
    "numeroCuenta": "",
    "rutSII": "",
    "tipoContribuyenteSII": "persona_natural",
    "razonSocialSII": "",
    "rutRepresentanteSII": "",
    "regimenBoletaSII": "emisor",
    "fotoDataBase64": "",
}

DEFAULT_PLANTILLAS_MENSAJES = {
    "confirmacion_cita": (
        "Hola {paciente},\n\n"
        "Te confirmo que tu cita ha sido agendada para el {fecha} a las {hora}.\n\n"
        "Modalidad: {modalidad}\n{link_virtual}\n\n"
        "Por favor avísanos con al menos 24 horas de antelación si requieres reprogramar tu sesión.\n\n"
        "Saludos cordiales,\n\n{firma}"
    ),
    "recordatorio_sesion": (
        "Hola {paciente},\n\n"
        "Te recuerdo que tenemos programada nuestra sesión para el {fecha} a las {hora}.\n\n"
        "Modalidad: {modalidad}\n{link_virtual}\n\n"
        "Saludos cordiales,\n\n{firma}"
    ),
    "cobro_whatsapp": (
        "Hola {paciente}, espero que estés muy bien. "
        "Te comparto el detalle para realizar el pago de tu sesión del {fecha} por {monto}:\n\n"
        "{datos_bancarios}\n\n"
        "Quedo atento a tu comprobante. Un abrazo, {profesional}."
    ),
    "cobro_correo": (
        "Estimado(a) {receptor},\n\n"
        "Te compartimos el detalle de cobro correspondiente a la sesión de {paciente} del {fecha} por {monto}:\n\n"
        "{datos_bancarios}\n\n"
        "Muchas gracias,\n{firma}"
    ),
    "comprobante_pago": (
        "Estimado(a) {receptor},\n\n"
        "Confirmamos el registro de tu pago por {monto} correspondiente a la sesión de {paciente} ({fecha}).\n"
        "Medio: {medio_pago}\n\n"
        "Saludos cordiales,\n{firma}"
    ),
    "envio_boleta": (
        "Estimado(a) {receptor},\n\n"
        "Te adjuntamos la Boleta de Honorarios Electrónica N° {folio_boleta} por {monto} ({modalidad}).\n\n"
        "Saludos cordiales,\n{firma}"
    ),
}


def _normalize_rut_key(rut: str) -> str:
    return re.sub(r"[^0-9K]", "", str(rut or "").strip().upper())


def _auto_trial_days() -> int:
    raw = os.getenv("AUTO_TRIAL_DAYS", "30").strip()
    try:
        val = int(raw)
        return max(0, min(90, val))
    except ValueError:
        return 30


@dataclass(frozen=True)
class WebAccountRecord:
    user_id: str
    email: str
    full_name: str
    google_sub: str
    plan: str
    plan_product_id: str
    plan_source: str
    plan_expires_at: Optional[float]
    mp_preapproval_id: str
    play_purchase_token: str
    has_password: bool = False
    apple_original_tx_id: str = ""
    promo_started_at: Optional[float] = None
    promo_until: Optional[float] = None
    promo_cycles_paid: int = 0
    trial_blocked_reason: str = ""
    utm_source: str = ""
    utm_medium: str = ""
    utm_campaign: str = ""
    utm_content: str = ""
    utm_term: str = ""
    attribution_json: str = ""

    @property
    def device_scope_id(self) -> str:
        return f"web:{self.user_id}"

    def attribution_summary(self) -> Optional[dict[str, Any]]:
        data: dict[str, Any] = {}
        if self.attribution_json:
            try:
                parsed = json.loads(self.attribution_json)
                if isinstance(parsed, dict):
                    data.update(parsed)
            except ValueError:
                pass
        for key, val in (
            ("utmSource", self.utm_source),
            ("utmMedium", self.utm_medium),
            ("utmCampaign", self.utm_campaign),
            ("utmContent", self.utm_content),
            ("utmTerm", self.utm_term),
        ):
            if val and not data.get(key):
                data[key] = val
        return data or None

    def is_pro_active(self, now_ts: Optional[float] = None) -> bool:
        now = now_ts if now_ts is not None else time.time()
        if self.plan != "pro":
            return False
        if self.plan_expires_at is not None and self.plan_expires_at <= now:
            return False
        return True

    def trial_days_remaining(self, now_ts: Optional[float] = None) -> Optional[int]:
        now = now_ts if now_ts is not None else time.time()
        if not self.is_pro_active(now) or self.plan_source != "trial" or self.plan_expires_at is None:
            return None
        return max(0, int(math.ceil((self.plan_expires_at - now) / 86400.0)))

    def promo_pricing_status(self, now_ts: Optional[float] = None) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        cycles_used = max(0, int(self.promo_cycles_paid or 0))
        remaining_by_cycles = max(0, 6 - cycles_used)
        if remaining_by_cycles <= 0:
            return {
                "eligible": False,
                "monthsRemaining": 0,
                "cyclesUsed": cycles_used,
                "promoUntil": self.promo_until,
            }
        if self.promo_until is not None:
            if now >= self.promo_until:
                return {
                    "eligible": False,
                    "monthsRemaining": 0,
                    "cyclesUsed": cycles_used,
                    "promoUntil": self.promo_until,
                }
            days_left = max(1, int(math.ceil((self.promo_until - now) / 86400.0)))
            remaining_by_time = max(1, min(6, int(math.ceil(days_left / 30.5))))
            months_rem = min(remaining_by_cycles, remaining_by_time)
            return {
                "eligible": True,
                "monthsRemaining": months_rem,
                "cyclesUsed": cycles_used,
                "promoUntil": self.promo_until,
            }
        return {
            "eligible": True,
            "monthsRemaining": remaining_by_cycles,
            "cyclesUsed": cycles_used,
            "promoUntil": None,
        }


class PromoCodeError(ValueError):
    """Error controlado al validar o canjear un código promocional web."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class AuthCodeError(PromoCodeError):
    """Error controlado al solicitar o verificar un código OTP de acceso por correo."""


def _hash_otp_code(code: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.sha256(salt + code.encode("utf-8")).hexdigest()
    return f"sha256${salt.hex()}${digest}"


def _verify_otp_code(code: str, stored_hash: str) -> bool:
    parts = (stored_hash or "").split("$")
    if len(parts) != 3 or parts[0] != "sha256":
        return False
    try:
        salt = bytes.fromhex(parts[1])
    except ValueError:
        return False
    expected = parts[2]
    computed = hashlib.sha256(salt + code.encode("utf-8")).hexdigest()
    return hmac.compare_digest(computed, expected)


def normalize_promo_code(raw_code: str) -> str:
    cleaned = re.sub(r"\s+", "", (raw_code or "")).upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", cleaned):
        raise PromoCodeError(422, "El código promocional debe tener entre 3 y 32 caracteres alfanuméricos.")
    return cleaned


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 240_000)
    return f"pbkdf2_sha256$240000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(computed, expected)


def _clean_attr_val(raw: Any, max_len: int = 160) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    return " ".join(txt.split())[:max_len]


def _normalize_attribution(raw: Optional[dict[str, Any]]) -> tuple[str, str, str, str, str, str]:
    """Normaliza parámetros UTM/atribución de campaña al crear una cuenta web."""
    if not isinstance(raw, dict):
        return "", "", "", "", "", ""
    utm_source = _clean_attr_val(raw.get("utmSource") or raw.get("utm_source"))
    utm_medium = _clean_attr_val(raw.get("utmMedium") or raw.get("utm_medium"))
    utm_campaign = _clean_attr_val(raw.get("utmCampaign") or raw.get("utm_campaign"))
    utm_content = _clean_attr_val(raw.get("utmContent") or raw.get("utm_content"))
    utm_term = _clean_attr_val(raw.get("utmTerm") or raw.get("utm_term"))

    payload: dict[str, str] = {}
    mapping = (
        ("utmSource", utm_source, 160),
        ("utmMedium", utm_medium, 160),
        ("utmCampaign", utm_campaign, 160),
        ("utmContent", utm_content, 160),
        ("utmTerm", utm_term, 160),
        ("utmId", raw.get("utmId") or raw.get("utm_id"), 160),
        ("fbclid", raw.get("fbclid"), 240),
        ("gclid", raw.get("gclid"), 240),
        ("ttclid", raw.get("ttclid"), 240),
        ("ref", raw.get("ref"), 160),
        ("landingPath", raw.get("landingPath") or raw.get("landing_path"), 200),
        ("referrer", raw.get("referrer"), 320),
        ("capturedAt", raw.get("capturedAt") or raw.get("captured_at"), 64),
    )
    for out_key, val, limit in mapping:
        cleaned = _clean_attr_val(val, limit)
        if cleaned:
            payload[out_key] = cleaned
    attr_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) if payload else ""
    return utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_timestamp(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value or "").strip()
    if not raw:
        return time.time()
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return time.time()


def normalize_iso(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        ts = parse_iso_timestamp(raw)
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return _now_iso()


def resolver_web_database_url() -> str:
    pg_url = os.getenv("DATABASE_URL", "").strip()
    if pg_url.startswith(("postgres://", "postgresql://")):
        return pg_url
    explicit = os.getenv("WEB_DATABASE_PATH", "").strip()
    if explicit:
        return explicit
    base = resolver_database_path()
    if base == ":memory:":
        return ":memory:"
    parent = Path(base).resolve().parent
    return str(parent / "sincronia_web.db")


class WebStore:
    """Almacenamiento multiusuario para Sincronía Web & Android (PostgreSQL en Railway o SQLite local)."""

    def __init__(self, target: Optional[str] = None) -> None:
        self.target = target or resolver_web_database_url()
        self.is_postgres = self.target.startswith(("postgres://", "postgresql://"))
        self._lock = threading.RLock()
        self._sqlite_conn: Optional[sqlite3.Connection] = None
        self._seen_touch_cache: dict[str, float] = {}

        if self.is_postgres:
            try:
                import psycopg  # type: ignore
                from psycopg.rows import dict_row  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "DATABASE_URL apunta a PostgreSQL pero falta 'psycopg[binary]'. Instálalo en requirements.txt."
                ) from exc
            self._psycopg = psycopg
            self._dict_row = dict_row
        else:
            if self.target != ":memory:":
                Path(self.target).parent.mkdir(parents=True, exist_ok=True)
            self._sqlite_conn = sqlite3.connect(self.target, check_same_thread=False, isolation_level=None)
            self._sqlite_conn.row_factory = sqlite3.Row
            with self._lock:
                self._sqlite_conn.execute("PRAGMA journal_mode=WAL;")
                self._sqlite_conn.execute("PRAGMA synchronous=NORMAL;")
                self._sqlite_conn.execute("PRAGMA foreign_keys=ON;")

        self._crear_esquema()

    def close(self) -> None:
        with self._lock:
            if self._sqlite_conn is not None:
                self._sqlite_conn.close()
                self._sqlite_conn = None

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        if self.is_postgres:
            with self._psycopg.connect(self.target, row_factory=self._dict_row) as conn:
                with conn.transaction():
                    yield conn
        else:
            assert self._sqlite_conn is not None
            with self._lock:
                self._sqlite_conn.execute("BEGIN IMMEDIATE")
                try:
                    yield self._sqlite_conn
                    self._sqlite_conn.execute("COMMIT")
                except Exception:
                    self._sqlite_conn.execute("ROLLBACK")
                    raise

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_postgres else query

    def _exec(self, conn: Any, query: str, params: tuple[Any, ...] = ()) -> Any:
        q = self._sql(query)
        return conn.execute(q, params)

    def _fetchone(self, conn: Any, query: str, params: tuple[Any, ...] = ()) -> Optional[dict[str, Any]]:
        row = self._exec(conn, query, params).fetchone()
        return dict(row) if row is not None else None

    def _fetchall(self, conn: Any, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        rows = self._exec(conn, query, params).fetchall()
        return [dict(r) for r in rows]

    def _crear_esquema(self) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS web_accounts (
                user_id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL DEFAULT '',
                google_sub TEXT NOT NULL DEFAULT '',
                full_name TEXT NOT NULL DEFAULT '',
                plan TEXT NOT NULL DEFAULT 'free',
                plan_product_id TEXT NOT NULL DEFAULT '',
                plan_source TEXT NOT NULL DEFAULT 'free',
                plan_expires_at DOUBLE PRECISION,
                mp_preapproval_id TEXT NOT NULL DEFAULT '',
                play_purchase_token TEXT NOT NULL DEFAULT '',
                apple_original_tx_id TEXT NOT NULL DEFAULT '',
                promo_started_at DOUBLE PRECISION,
                promo_until DOUBLE PRECISION,
                promo_cycles_paid INTEGER NOT NULL DEFAULT 0,
                trial_blocked_reason TEXT NOT NULL DEFAULT '',
                utm_source TEXT NOT NULL DEFAULT '',
                utm_medium TEXT NOT NULL DEFAULT '',
                utm_campaign TEXT NOT NULL DEFAULT '',
                utm_content TEXT NOT NULL DEFAULT '',
                utm_term TEXT NOT NULL DEFAULT '',
                attribution_json TEXT NOT NULL DEFAULT '',
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_trial_claims (
                claim_type TEXT NOT NULL,
                claim_key TEXT NOT NULL,
                first_user_id TEXT NOT NULL,
                email TEXT NOT NULL DEFAULT '',
                granted_at DOUBLE PRECISION NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                promo_started_at DOUBLE PRECISION,
                promo_until DOUBLE PRECISION,
                promo_cycles_paid INTEGER NOT NULL DEFAULT 0,
                created_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (claim_type, claim_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_auth_codes (
                email TEXT PRIMARY KEY,
                code_hash TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                expires_at DOUBLE PRECISION NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_sync_tombstones (
                user_id TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                deleted_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, entity_type, entity_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_profiles (
                user_id TEXT PRIMARY KEY,
                rut_sii TEXT NOT NULL DEFAULT '',
                profile_json TEXT NOT NULL,
                glosas_json TEXT NOT NULL,
                plantillas_json TEXT NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_patients (
                user_id TEXT NOT NULL,
                id TEXT NOT NULL,
                nombre TEXT NOT NULL,
                rut TEXT NOT NULL DEFAULT '',
                direccion TEXT NOT NULL DEFAULT '',
                adulto_responsable TEXT NOT NULL DEFAULT '',
                telefono TEXT NOT NULL DEFAULT '',
                correo TEXT NOT NULL DEFAULT '',
                valor_sesion BIGINT NOT NULL DEFAULT 35000,
                modalidad TEXT NOT NULL DEFAULT 'Presencial',
                fecha_registro TEXT NOT NULL,
                fecha_primera_sesion TEXT NOT NULL,
                es_activo INTEGER NOT NULL DEFAULT 1,
                es_menor_de_edad INTEGER NOT NULL DEFAULT 0,
                parentesco_apoderado TEXT NOT NULL DEFAULT 'Madre',
                telefono_apoderado TEXT NOT NULL DEFAULT '',
                boleta_a_otro INTEGER NOT NULL DEFAULT 0,
                nombre_boleta TEXT NOT NULL DEFAULT '',
                rut_boleta TEXT NOT NULL DEFAULT '',
                correo_boleta TEXT NOT NULL DEFAULT '',
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_appointments (
                user_id TEXT NOT NULL,
                id TEXT NOT NULL,
                paciente_id TEXT NOT NULL,
                nombre_paciente TEXT NOT NULL,
                fecha TEXT NOT NULL,
                duracion INTEGER NOT NULL DEFAULT 60,
                modalidad TEXT NOT NULL DEFAULT 'Presencial',
                estado TEXT NOT NULL DEFAULT 'Agendada',
                notas TEXT NOT NULL DEFAULT '',
                link_reunion TEXT NOT NULL DEFAULT '',
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_agenda_blocks (
                user_id TEXT NOT NULL,
                id TEXT NOT NULL,
                fecha_inicio TEXT NOT NULL,
                duracion_minutos INTEGER NOT NULL DEFAULT 60,
                motivo TEXT NOT NULL DEFAULT 'Espacio no disponible',
                nota TEXT NOT NULL DEFAULT '',
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_payments (
                user_id TEXT NOT NULL,
                id TEXT NOT NULL,
                paciente_id TEXT NOT NULL,
                nombre_paciente TEXT NOT NULL,
                cita_id TEXT,
                fecha TEXT NOT NULL,
                monto BIGINT NOT NULL DEFAULT 35000,
                medio TEXT NOT NULL DEFAULT 'Transferencia bancaria',
                observacion TEXT NOT NULL DEFAULT '',
                boleta_emitida INTEGER NOT NULL DEFAULT 0,
                folio_boleta BIGINT,
                url_pdf_boleta TEXT NOT NULL DEFAULT '',
                retencion_sii BIGINT NOT NULL DEFAULT 0,
                monto_bruto BIGINT NOT NULL DEFAULT 0,
                tipo_documento TEXT NOT NULL DEFAULT 'bhe',
                tipo_retencion TEXT NOT NULL DEFAULT '',
                pdf_base64 TEXT NOT NULL DEFAULT '',
                documento_enviado INTEGER NOT NULL DEFAULT 0,
                documento_enviado_canal TEXT NOT NULL DEFAULT '',
                documento_enviado_fecha TEXT NOT NULL DEFAULT '',
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_promo_codes (
                code TEXT PRIMARY KEY,
                days INTEGER NOT NULL DEFAULT 30,
                max_uses INTEGER,
                uses_count INTEGER NOT NULL DEFAULT 0,
                expires_at DOUBLE PRECISION,
                active INTEGER NOT NULL DEFAULT 1,
                note TEXT NOT NULL DEFAULT '',
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_promo_redemptions (
                code TEXT NOT NULL,
                user_id TEXT NOT NULL,
                redeemed_at DOUBLE PRECISION NOT NULL,
                granted_until DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (code, user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_calendar_settings (
                user_id TEXT PRIMARY KEY,
                feed_token TEXT UNIQUE NOT NULL,
                feed_enabled INTEGER NOT NULL DEFAULT 1,
                privacy_mode TEXT NOT NULL DEFAULT 'detailed',
                include_blocks INTEGER NOT NULL DEFAULT 1,
                google_connected INTEGER NOT NULL DEFAULT 0,
                google_email TEXT NOT NULL DEFAULT '',
                google_calendar_id TEXT NOT NULL DEFAULT '',
                google_calendar_name TEXT NOT NULL DEFAULT '',
                google_two_way INTEGER NOT NULL DEFAULT 1,
                google_busy_calendars_json TEXT NOT NULL DEFAULT '[]',
                google_access_token_enc TEXT NOT NULL DEFAULT '',
                google_refresh_token_enc TEXT NOT NULL DEFAULT '',
                google_token_expires_at DOUBLE PRECISION,
                google_last_synced_at DOUBLE PRECISION,
                google_last_error TEXT NOT NULL DEFAULT '',
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_calendar_event_links (
                user_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                calendar_id TEXT NOT NULL,
                external_event_id TEXT NOT NULL,
                sync_hash TEXT NOT NULL DEFAULT '',
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, provider, entity_type, entity_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_external_calendar_events (
                user_id TEXT NOT NULL,
                source TEXT NOT NULL,
                external_id TEXT NOT NULL,
                calendar_id TEXT NOT NULL DEFAULT '',
                calendar_name TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT 'Ocupado',
                start_iso TEXT NOT NULL,
                end_iso TEXT NOT NULL,
                all_day INTEGER NOT NULL DEFAULT 0,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, source, external_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_booking_settings (
                user_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                slug TEXT NOT NULL DEFAULT '',
                headline TEXT NOT NULL DEFAULT '',
                bio TEXT NOT NULL DEFAULT '',
                timezone TEXT NOT NULL DEFAULT 'America/Santiago',
                modalities_json TEXT NOT NULL DEFAULT '["Online","Presencial"]',
                services_json TEXT NOT NULL DEFAULT '[]',
                weekly_schedule_json TEXT NOT NULL DEFAULT '{}',
                buffer_minutes INTEGER NOT NULL DEFAULT 10,
                slot_step_minutes INTEGER NOT NULL DEFAULT 30,
                min_notice_hours INTEGER NOT NULL DEFAULT 2,
                max_advance_days INTEGER NOT NULL DEFAULT 30,
                cancel_notice_hours INTEGER NOT NULL DEFAULT 24,
                require_rut INTEGER NOT NULL DEFAULT 1,
                show_prices INTEGER NOT NULL DEFAULT 1,
                show_transfer_details INTEGER NOT NULL DEFAULT 0,
                show_social_links INTEGER NOT NULL DEFAULT 1,
                notify_email INTEGER NOT NULL DEFAULT 1,
                reviews_enabled INTEGER NOT NULL DEFAULT 1,
                reviews_show_public INTEGER NOT NULL DEFAULT 1,
                reviews_auto_email INTEGER NOT NULL DEFAULT 1,
                reviews_email_delay_hours INTEGER NOT NULL DEFAULT 2,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_web_booking_settings_slug
            ON web_booking_settings (slug)
            WHERE slug <> ''
            """,
            """
            CREATE TABLE IF NOT EXISTS web_public_bookings (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                appointment_id TEXT NOT NULL,
                patient_id TEXT NOT NULL,
                manage_token_hash TEXT NOT NULL UNIQUE,
                service_id TEXT NOT NULL DEFAULT '',
                service_name TEXT NOT NULL DEFAULT '',
                precio BIGINT NOT NULL DEFAULT 0,
                patient_name TEXT NOT NULL,
                patient_rut TEXT NOT NULL DEFAULT '',
                patient_email TEXT NOT NULL DEFAULT '',
                patient_phone TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'confirmed',
                review_invite_sent_at DOUBLE PRECISION,
                review_invite_attempts INTEGER NOT NULL DEFAULT 0,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_web_public_bookings_user
            ON web_public_bookings (user_id, created_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS web_review_invites (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                appointment_id TEXT NOT NULL,
                booking_id TEXT NOT NULL DEFAULT '',
                token_hash TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL DEFAULT 'email_auto',
                created_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_web_review_invites_user_appt
            ON web_review_invites (user_id, appointment_id)
            """,
            """
            CREATE TABLE IF NOT EXISTS web_public_reviews (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                appointment_id TEXT NOT NULL,
                booking_id TEXT NOT NULL DEFAULT '',
                patient_id TEXT NOT NULL DEFAULT '',
                patient_name TEXT NOT NULL DEFAULT '',
                service_name TEXT NOT NULL DEFAULT '',
                display_name_mode TEXT NOT NULL DEFAULT 'initials',
                display_name TEXT NOT NULL DEFAULT 'Paciente verificado',
                rating INTEGER NOT NULL,
                comment TEXT NOT NULL DEFAULT '',
                private_feedback TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                reply_text TEXT NOT NULL DEFAULT '',
                replied_at DOUBLE PRECISION,
                moderated_at DOUBLE PRECISION,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                UNIQUE (user_id, appointment_id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_web_public_reviews_user_status
            ON web_public_reviews (user_id, status, created_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS web_patient_duplicate_dismissals (
                user_id TEXT NOT NULL,
                signature TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (user_id, signature)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_app_config (
                config_key TEXT PRIMARY KEY,
                config_value TEXT NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_notification_preferences (
                user_id TEXT PRIMARY KEY REFERENCES web_accounts(user_id) ON DELETE CASCADE,
                email_inactivity_enabled INTEGER NOT NULL DEFAULT 1,
                push_inactivity_enabled INTEGER NOT NULL DEFAULT 1,
                unsubscribe_token TEXT UNIQUE NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES web_accounts(user_id) ON DELETE CASCADE,
                endpoint TEXT UNIQUE NOT NULL,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                user_agent TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_web_push_subs_user_active
            ON web_push_subscriptions (user_id, active)
            """,
            """
            CREATE TABLE IF NOT EXISTS web_inactivity_reminders (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES web_accounts(user_id) ON DELETE CASCADE,
                channel TEXT NOT NULL,
                stage TEXT NOT NULL,
                anchor_activity_at DOUBLE PRECISION NOT NULL,
                sent_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_web_inactivity_user_sent
            ON web_inactivity_reminders (user_id, sent_at)
            """,
        ]
        with self._tx() as conn:
            for stmt in statements:
                self._exec(conn, stmt)
            if self.is_postgres:
                for pg_alter in (
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS apple_original_tx_id TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS last_seen_at DOUBLE PRECISION",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS promo_started_at DOUBLE PRECISION",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS promo_until DOUBLE PRECISION",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS promo_cycles_paid INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS trial_blocked_reason TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS utm_source TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS utm_medium TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS utm_campaign TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS utm_content TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS utm_term TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_accounts ADD COLUMN IF NOT EXISTS attribution_json TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_appointments ADD COLUMN IF NOT EXISTS cobrar_inasistencia INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE web_payments ADD COLUMN IF NOT EXISTS tipo_documento TEXT NOT NULL DEFAULT 'bhe'",
                    "ALTER TABLE web_payments ADD COLUMN IF NOT EXISTS tipo_retencion TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_payments ADD COLUMN IF NOT EXISTS documento_enviado INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE web_payments ADD COLUMN IF NOT EXISTS documento_enviado_canal TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_payments ADD COLUMN IF NOT EXISTS documento_enviado_fecha TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE web_booking_settings ADD COLUMN IF NOT EXISTS show_social_links INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE web_booking_settings ADD COLUMN IF NOT EXISTS reviews_enabled INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE web_booking_settings ADD COLUMN IF NOT EXISTS reviews_show_public INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE web_booking_settings ADD COLUMN IF NOT EXISTS reviews_auto_email INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE web_booking_settings ADD COLUMN IF NOT EXISTS reviews_email_delay_hours INTEGER NOT NULL DEFAULT 2",
                    "ALTER TABLE web_public_bookings ADD COLUMN IF NOT EXISTS review_invite_sent_at DOUBLE PRECISION",
                    "ALTER TABLE web_public_bookings ADD COLUMN IF NOT EXISTS review_invite_attempts INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE web_payments ALTER COLUMN monto TYPE BIGINT",
                    "ALTER TABLE web_payments ALTER COLUMN folio_boleta TYPE BIGINT",
                    "ALTER TABLE web_payments ALTER COLUMN retencion_sii TYPE BIGINT",
                    "ALTER TABLE web_payments ALTER COLUMN monto_bruto TYPE BIGINT",
                    "ALTER TABLE web_patients ALTER COLUMN valor_sesion TYPE BIGINT",
                    "ALTER TABLE web_public_bookings ALTER COLUMN precio TYPE BIGINT",
                ):
                    self._exec(conn, pg_alter)
            else:
                appt_cols = {c.get("name") for c in self._fetchall(conn, "PRAGMA table_info(web_appointments)")}
                if "cobrar_inasistencia" not in appt_cols:
                    self._exec(
                        conn,
                        "ALTER TABLE web_appointments ADD COLUMN cobrar_inasistencia INTEGER NOT NULL DEFAULT 0",
                    )
                cols = self._fetchall(conn, "PRAGMA table_info(web_accounts)")
                col_names = {c.get("name") for c in cols}
                if "apple_original_tx_id" not in col_names:
                    self._exec(
                        conn,
                        "ALTER TABLE web_accounts ADD COLUMN apple_original_tx_id TEXT NOT NULL DEFAULT ''",
                    )
                for acc_col, acc_ddl in (
                    ("promo_started_at", "DOUBLE PRECISION"),
                    ("promo_until", "DOUBLE PRECISION"),
                    ("promo_cycles_paid", "INTEGER NOT NULL DEFAULT 0"),
                    ("trial_blocked_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("utm_source", "TEXT NOT NULL DEFAULT ''"),
                    ("utm_medium", "TEXT NOT NULL DEFAULT ''"),
                    ("utm_campaign", "TEXT NOT NULL DEFAULT ''"),
                    ("utm_content", "TEXT NOT NULL DEFAULT ''"),
                    ("utm_term", "TEXT NOT NULL DEFAULT ''"),
                    ("attribution_json", "TEXT NOT NULL DEFAULT ''"),
                    ("last_seen_at", "DOUBLE PRECISION"),
                ):
                    if acc_col not in col_names:
                        self._exec(conn, f"ALTER TABLE web_accounts ADD COLUMN {acc_col} {acc_ddl}")
                pay_cols = {c.get("name") for c in self._fetchall(conn, "PRAGMA table_info(web_payments)")}
                if "tipo_documento" not in pay_cols:
                    self._exec(
                        conn,
                        "ALTER TABLE web_payments ADD COLUMN tipo_documento TEXT NOT NULL DEFAULT 'bhe'",
                    )
                if "tipo_retencion" not in pay_cols:
                    self._exec(
                        conn,
                        "ALTER TABLE web_payments ADD COLUMN tipo_retencion TEXT NOT NULL DEFAULT ''",
                    )
                for p_col, p_ddl in (
                    ("documento_enviado", "INTEGER NOT NULL DEFAULT 0"),
                    ("documento_enviado_canal", "TEXT NOT NULL DEFAULT ''"),
                    ("documento_enviado_fecha", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if p_col not in pay_cols:
                        self._exec(conn, f"ALTER TABLE web_payments ADD COLUMN {p_col} {p_ddl}")
                bk_set_cols = {c.get("name") for c in self._fetchall(conn, "PRAGMA table_info(web_booking_settings)")}
                for col_name, col_ddl in (
                    ("show_social_links", "INTEGER NOT NULL DEFAULT 1"),
                    ("reviews_enabled", "INTEGER NOT NULL DEFAULT 1"),
                    ("reviews_show_public", "INTEGER NOT NULL DEFAULT 1"),
                    ("reviews_auto_email", "INTEGER NOT NULL DEFAULT 1"),
                    ("reviews_email_delay_hours", "INTEGER NOT NULL DEFAULT 2"),
                ):
                    if col_name not in bk_set_cols:
                        self._exec(conn, f"ALTER TABLE web_booking_settings ADD COLUMN {col_name} {col_ddl}")
                bk_cols = {c.get("name") for c in self._fetchall(conn, "PRAGMA table_info(web_public_bookings)")}
                for col_name, col_ddl in (
                    ("review_invite_sent_at", "DOUBLE PRECISION"),
                    ("review_invite_attempts", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if col_name not in bk_cols:
                        self._exec(conn, f"ALTER TABLE web_public_bookings ADD COLUMN {col_name} {col_ddl}")

    def reset_for_tests(self) -> None:
        self._seen_touch_cache.clear()
        with self._tx() as conn:
            for table in (
                "web_inactivity_reminders",
                "web_push_subscriptions",
                "web_notification_preferences",
                "web_app_config",
                "web_public_reviews",
                "web_review_invites",
                "web_public_bookings",
                "web_booking_settings",
                "web_external_calendar_events",
                "web_calendar_event_links",
                "web_calendar_settings",
                "web_sync_tombstones",
                "web_trial_claims",
                "web_auth_codes",
                "web_promo_redemptions",
                "web_promo_codes",
                "web_payments",
                "web_agenda_blocks",
                "web_appointments",
                "web_patient_duplicate_dismissals",
                "web_patients",
                "web_profiles",
                "web_accounts",
            ):
                self._exec(conn, f"DELETE FROM {table}")

    def _row_to_account(self, row: dict[str, Any], now_ts: Optional[float] = None) -> WebAccountRecord:
        now = now_ts if now_ts is not None else time.time()
        raw_plan = str(row["plan"] or "free")
        pexp = row["plan_expires_at"]
        live_plan = "pro" if raw_plan == "pro" and (pexp is None or float(pexp) > now) else "free"
        p_start = row.get("promo_started_at")
        p_until = row.get("promo_until")
        return WebAccountRecord(
            user_id=row["user_id"],
            email=row["email"],
            full_name=row["full_name"] or "",
            google_sub=row["google_sub"] or "",
            plan=live_plan,
            plan_product_id=row["plan_product_id"] or "",
            plan_source=row["plan_source"] or "free",
            plan_expires_at=float(pexp) if pexp is not None else None,
            mp_preapproval_id=row["mp_preapproval_id"] or "",
            play_purchase_token=row["play_purchase_token"] or "",
            has_password=bool(str(row.get("password_hash") or "").strip()),
            apple_original_tx_id=str(row.get("apple_original_tx_id") or ""),
            promo_started_at=float(p_start) if p_start is not None else None,
            promo_until=float(p_until) if p_until is not None else None,
            promo_cycles_paid=int(row.get("promo_cycles_paid") or 0),
            trial_blocked_reason=str(row.get("trial_blocked_reason") or ""),
            utm_source=str(row.get("utm_source") or ""),
            utm_medium=str(row.get("utm_medium") or ""),
            utm_campaign=str(row.get("utm_campaign") or ""),
            utm_content=str(row.get("utm_content") or ""),
            utm_term=str(row.get("utm_term") or ""),
            attribution_json=str(row.get("attribution_json") or ""),
        )

    def _grant_initial_trial_if_eligible_tx(
        self,
        conn: Any,
        *,
        user_id: str,
        email: str,
        now: float,
    ) -> None:
        trial_days = _auto_trial_days()
        if trial_days <= 0:
            return
        email_clean = email.strip().lower()
        existing_claim = self._fetchone(
            conn,
            "SELECT first_user_id FROM web_trial_claims WHERE claim_type = 'email' AND claim_key = ?",
            (email_clean,),
        )
        if existing_claim is not None:
            return
        expires_at = now + trial_days * 86400
        self._exec(
            conn,
            """
            UPDATE web_accounts
            SET plan = 'pro', plan_product_id = ?, plan_source = 'trial', plan_expires_at = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (f"trial:{trial_days}d", expires_at, now, user_id),
        )
        self._exec(
            conn,
            """
            INSERT INTO web_trial_claims (
                claim_type, claim_key, first_user_id, email, granted_at, expires_at,
                promo_started_at, promo_until, promo_cycles_paid, created_at
            ) VALUES ('email', ?, ?, ?, ?, ?, NULL, NULL, 0, ?)
            """,
            (email_clean, user_id, email_clean, now, expires_at, now),
        )

    def _reconcile_rut_trial_and_promo_tx(
        self,
        conn: Any,
        *,
        user_id: str,
        rut_sii: str,
        now: float,
    ) -> bool:
        """Vincula el RUT emisor al control único de trial/promo y revoca trials duplicados."""
        rut_norm = _normalize_rut_key(rut_sii)
        if len(rut_norm) < 7:
            return False
        acc = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
        if acc is None:
            return False

        claim = self._fetchone(
            conn,
            "SELECT * FROM web_trial_claims WHERE claim_type = 'rut' AND claim_key = ?",
            (rut_norm,),
        )
        acc_cycles = int(acc.get("promo_cycles_paid") or 0)
        acc_pstart = acc.get("promo_started_at")
        acc_puntil = acc.get("promo_until")

        if claim is None:
            exp_val = float(acc["plan_expires_at"]) if acc.get("plan_expires_at") is not None else (now + _auto_trial_days() * 86400)
            self._exec(
                conn,
                """
                INSERT INTO web_trial_claims (
                    claim_type, claim_key, first_user_id, email, granted_at, expires_at,
                    promo_started_at, promo_until, promo_cycles_paid, created_at
                ) VALUES ('rut', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rut_norm, user_id, acc["email"], now, exp_val, acc_pstart, acc_puntil, acc_cycles, now),
            )
            return False

        # Sincronizar contadores promo entre el RUT y la cuenta
        claim_cycles = int(claim.get("promo_cycles_paid") or 0)
        merged_cycles = max(acc_cycles, claim_cycles)
        candidates_start = [float(x) for x in (acc_pstart, claim.get("promo_started_at")) if x is not None]
        merged_pstart = min(candidates_start) if candidates_start else None
        candidates_until = [float(x) for x in (acc_puntil, claim.get("promo_until")) if x is not None]
        merged_puntil = min(candidates_until) if candidates_until else None

        if merged_cycles != claim_cycles or merged_pstart != claim.get("promo_started_at") or merged_puntil != claim.get("promo_until"):
            self._exec(
                conn,
                """
                UPDATE web_trial_claims
                SET promo_started_at = ?, promo_until = ?, promo_cycles_paid = ?
                WHERE claim_type = 'rut' AND claim_key = ?
                """,
                (merged_pstart, merged_puntil, merged_cycles, rut_norm),
            )

        trial_revoked = False
        is_duplicate_owner = str(claim["first_user_id"]) != str(user_id)
        if is_duplicate_owner and str(acc.get("plan") or "") == "pro" and str(acc.get("plan_source") or "") == "trial":
            self._exec(
                conn,
                """
                UPDATE web_accounts
                SET plan = 'free', plan_product_id = '', plan_source = 'free', plan_expires_at = NULL,
                    trial_blocked_reason = 'rut_already_used',
                    promo_started_at = ?, promo_until = ?, promo_cycles_paid = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (merged_pstart, merged_puntil, merged_cycles, now, user_id),
            )
            trial_revoked = True
        elif (
            merged_cycles != acc_cycles
            or merged_pstart != acc_pstart
            or merged_puntil != acc_puntil
        ):
            self._exec(
                conn,
                """
                UPDATE web_accounts
                SET promo_started_at = ?, promo_until = ?, promo_cycles_paid = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (merged_pstart, merged_puntil, merged_cycles, now, user_id),
            )
        return trial_revoked

    def record_paid_promo_cycle(
        self,
        *,
        user_id: str,
        plan_id: str,
        now_ts: Optional[float] = None,
    ) -> Optional[WebAccountRecord]:
        """Registra ciclos pagados para limitar la oferta introductoria web a 6 meses (184 días / 6 ciclos)."""
        now = now_ts if now_ts is not None else time.time()
        pid = (plan_id or "").strip().lower()
        inc = 6 if ("semestral" in pid or "anual" in pid) else 1
        with self._tx() as conn:
            acc = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            if not acc:
                return None
            cur_cycles = int(acc.get("promo_cycles_paid") or 0)
            new_cycles = min(6, cur_cycles + inc)
            p_start = float(acc["promo_started_at"]) if acc.get("promo_started_at") is not None else now
            p_until = float(acc["promo_until"]) if acc.get("promo_until") is not None else (p_start + 184 * 86400)
            self._exec(
                conn,
                """
                UPDATE web_accounts
                SET promo_started_at = ?, promo_until = ?, promo_cycles_paid = ?,
                    trial_blocked_reason = '', updated_at = ?
                WHERE user_id = ?
                """,
                (p_start, p_until, new_cycles, now, user_id),
            )
            prof = self._fetchone(conn, "SELECT rut_sii FROM web_profiles WHERE user_id = ?", (user_id,))
            if prof and prof.get("rut_sii"):
                self._reconcile_rut_trial_and_promo_tx(conn, user_id=user_id, rut_sii=str(prof["rut_sii"]), now=now)
            refreshed = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            return self._row_to_account(refreshed, now) if refreshed else None

    # --- Cuentas y Auth ---
    def register_email_account(
        self,
        email: str,
        password: str,
        full_name: str = "",
        attribution: Optional[dict[str, Any]] = None,
        now_ts: Optional[float] = None,
    ) -> Optional[WebAccountRecord]:
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        name_clean = full_name.strip()
        user_id = f"web_{uuid.uuid4().hex}"
        pw_hash = hash_password(password)
        utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json = _normalize_attribution(attribution)

        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT user_id FROM web_accounts WHERE email = ?", (email_clean,))
            if existing is not None:
                return None
            self._exec(
                conn,
                """
                INSERT INTO web_accounts (
                    user_id, email, password_hash, google_sub, full_name,
                    plan, plan_product_id, plan_source, plan_expires_at,
                    mp_preapproval_id, play_purchase_token,
                    utm_source, utm_medium, utm_campaign, utm_content, utm_term, attribution_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, '', ?, 'free', '', 'free', NULL, '', '', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, email_clean, pw_hash, name_clean,
                    utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json,
                    now, now,
                ),
            )
            self._ensure_profile_row(conn, user_id, nombre=name_clean, correo=email_clean, now=now)
            self._grant_initial_trial_if_eligible_tx(conn, user_id=user_id, email=email_clean, now=now)
            row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            assert row is not None
            return self._row_to_account(row, now)

    def authenticate_email(self, email: str, password: str, now_ts: Optional[float] = None) -> Optional[WebAccountRecord]:
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE email = ?", (email_clean,))
            if not row or not verify_password(password, row["password_hash"] or ""):
                return None
            return self._row_to_account(row, now)

    def email_without_password_exists(self, email: str) -> bool:
        email_clean = email.strip().lower()
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT password_hash FROM web_accounts WHERE email = ?", (email_clean,))
            return bool(row is not None and not str(row.get("password_hash") or "").strip())

    def upsert_google_account(
        self,
        email: str,
        google_sub: str,
        full_name: str = "",
        attribution: Optional[dict[str, Any]] = None,
        now_ts: Optional[float] = None,
    ) -> WebAccountRecord:
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        name_clean = full_name.strip()
        utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json = _normalize_attribution(attribution)
        with self._tx() as conn:
            row = self._fetchone(
                conn,
                "SELECT * FROM web_accounts WHERE google_sub = ? OR email = ?",
                (google_sub, email_clean),
            )
            if row is not None:
                new_name = row["full_name"] or name_clean
                self._exec(
                    conn,
                    "UPDATE web_accounts SET google_sub = ?, full_name = ?, updated_at = ? WHERE user_id = ?",
                    (google_sub, new_name, now, row["user_id"]),
                )
                self._ensure_profile_row(conn, row["user_id"], nombre=new_name, correo=email_clean, now=now)
                updated = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (row["user_id"],))
                assert updated is not None
                return self._row_to_account(updated, now)

            user_id = f"web_{uuid.uuid4().hex}"
            self._exec(
                conn,
                """
                INSERT INTO web_accounts (
                    user_id, email, password_hash, google_sub, full_name,
                    plan, plan_product_id, plan_source, plan_expires_at,
                    mp_preapproval_id, play_purchase_token,
                    utm_source, utm_medium, utm_campaign, utm_content, utm_term, attribution_json,
                    created_at, updated_at
                ) VALUES (?, ?, '', ?, ?, 'free', '', 'free', NULL, '', '', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, email_clean, google_sub, name_clean,
                    utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json,
                    now, now,
                ),
            )
            self._ensure_profile_row(conn, user_id, nombre=name_clean, correo=email_clean, now=now)
            self._grant_initial_trial_if_eligible_tx(conn, user_id=user_id, email=email_clean, now=now)
            created = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            assert created is not None
            return self._row_to_account(created, now)

    def get_account_by_id(self, user_id: str, now_ts: Optional[float] = None) -> Optional[WebAccountRecord]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            return self._row_to_account(row, now) if row else None

    def set_account_plan(
        self,
        user_id: str,
        plan: str,
        plan_product_id: str,
        plan_source: str,
        plan_expires_at: Optional[float],
        mp_preapproval_id: str = "",
        play_purchase_token: str = "",
        now_ts: Optional[float] = None,
    ) -> Optional[WebAccountRecord]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            if not row:
                return None
            self._exec(
                conn,
                """
                UPDATE web_accounts
                SET plan = ?, plan_product_id = ?, plan_source = ?, plan_expires_at = ?,
                    mp_preapproval_id = COALESCE(NULLIF(?, ''), mp_preapproval_id),
                    play_purchase_token = COALESCE(NULLIF(?, ''), play_purchase_token),
                    updated_at = ?
                WHERE user_id = ?
                """,
                (plan, plan_product_id, plan_source, plan_expires_at, mp_preapproval_id, play_purchase_token, now, user_id),
            )
            updated = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            return self._row_to_account(updated, now) if updated else None

    def delete_account(self, user_id: str) -> bool:
        """Elimina permanentemente la cuenta web y todos sus datos clínicos asociados."""
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT user_id FROM web_accounts WHERE user_id = ?", (user_id,))
            if not row:
                return False
            for table in (
                "web_public_reviews",
                "web_review_invites",
                "web_public_bookings",
                "web_booking_settings",
                "web_external_calendar_events",
                "web_calendar_event_links",
                "web_calendar_settings",
                "web_sync_tombstones",
                "web_promo_redemptions",
                "web_payments",
                "web_agenda_blocks",
                "web_appointments",
                "web_patient_duplicate_dismissals",
                "web_patients",
                "web_profiles",
                "web_accounts",
            ):
                self._exec(conn, f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            return True

    def create_email_code(
        self,
        email: str,
        full_name: str = "",
        ttl_seconds: int = 900,
        cooldown_seconds: int = 45,
        now_ts: Optional[float] = None,
    ) -> str:
        """Genera y almacena un código OTP de 6 dígitos para acceso sin contraseña entre dispositivos."""
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        name_clean = full_name.strip()
        with self._tx() as conn:
            self._exec(conn, "DELETE FROM web_auth_codes WHERE expires_at <= ?", (now,))
            existing = self._fetchone(conn, "SELECT * FROM web_auth_codes WHERE email = ?", (email_clean,))
            if existing is not None:
                elapsed = now - float(existing["created_at"])
                if elapsed < cooldown_seconds:
                    wait = max(1, int(cooldown_seconds - elapsed))
                    raise AuthCodeError(429, f"Ya enviamos un código recién. Espera {wait} s para solicitar otro.")

            code = f"{secrets.randbelow(1_000_000):06d}"
            code_hash = _hash_otp_code(code)
            self._exec(
                conn,
                """
                INSERT INTO web_auth_codes (email, code_hash, full_name, attempts, expires_at, created_at)
                VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    full_name = COALESCE(NULLIF(excluded.full_name, ''), web_auth_codes.full_name),
                    attempts = 0,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at
                """,
                (email_clean, code_hash, name_clean, now + ttl_seconds, now),
            )
            return code

    def verify_email_code(
        self,
        email: str,
        code: str,
        full_name: str = "",
        attribution: Optional[dict[str, Any]] = None,
        now_ts: Optional[float] = None,
    ) -> WebAccountRecord:
        """Verifica código OTP de 6 dígitos y retorna la cuenta existente o crea una nueva unificada."""
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        code_clean = re.sub(r"\s+", "", code or "")
        name_clean = full_name.strip()
        if not re.fullmatch(r"\d{6}", code_clean):
            raise AuthCodeError(422, "El código debe tener exactamente 6 dígitos.")

        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_auth_codes WHERE email = ?", (email_clean,))
            if row is None:
                raise AuthCodeError(401, "No hay un código activo para este correo. Solicita uno nuevo.")
            if float(row["expires_at"]) <= now:
                self._exec(conn, "DELETE FROM web_auth_codes WHERE email = ?", (email_clean,))
                raise AuthCodeError(401, "El código expiró. Solicita uno nuevo.")

            attempts = int(row["attempts"]) + 1
            if attempts > 5:
                self._exec(conn, "DELETE FROM web_auth_codes WHERE email = ?", (email_clean,))
                raise AuthCodeError(429, "Demasiados intentos incorrectos. Solicita un nuevo código.")

            if not _verify_otp_code(code_clean, str(row["code_hash"])):
                if attempts >= 5:
                    self._exec(conn, "DELETE FROM web_auth_codes WHERE email = ?", (email_clean,))
                    raise AuthCodeError(429, "Demasiados intentos incorrectos. Solicita un nuevo código.")
                self._exec(conn, "UPDATE web_auth_codes SET attempts = ? WHERE email = ?", (attempts, email_clean))
                raise AuthCodeError(401, "Código de verificación incorrecto.")

            effective_name = name_clean or str(row.get("full_name") or "").strip()
            self._exec(conn, "DELETE FROM web_auth_codes WHERE email = ?", (email_clean,))

            acc = self._fetchone(conn, "SELECT * FROM web_accounts WHERE email = ?", (email_clean,))
            if acc is not None:
                final_name = acc["full_name"] or effective_name
                if final_name != (acc["full_name"] or ""):
                    self._exec(
                        conn,
                        "UPDATE web_accounts SET full_name = ?, updated_at = ? WHERE user_id = ?",
                        (final_name, now, acc["user_id"]),
                    )
                self._ensure_profile_row(conn, acc["user_id"], nombre=final_name, correo=email_clean, now=now)
                refreshed = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (acc["user_id"],))
                assert refreshed is not None
                return self._row_to_account(refreshed, now)

            user_id = f"web_{uuid.uuid4().hex}"
            utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json = _normalize_attribution(attribution)
            self._exec(
                conn,
                """
                INSERT INTO web_accounts (
                    user_id, email, password_hash, google_sub, full_name,
                    plan, plan_product_id, plan_source, plan_expires_at,
                    mp_preapproval_id, play_purchase_token, apple_original_tx_id,
                    utm_source, utm_medium, utm_campaign, utm_content, utm_term, attribution_json,
                    created_at, updated_at
                ) VALUES (?, ?, '', '', ?, 'free', '', 'free', NULL, '', '', '', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, email_clean, effective_name,
                    utm_source, utm_medium, utm_campaign, utm_content, utm_term, attr_json,
                    now, now,
                ),
            )
            self._ensure_profile_row(conn, user_id, nombre=effective_name, correo=email_clean, now=now)
            self._grant_initial_trial_if_eligible_tx(conn, user_id=user_id, email=email_clean, now=now)
            created = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            assert created is not None
            return self._row_to_account(created, now)

    def set_account_password(
        self,
        user_id: str,
        new_password: str,
        current_password: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> WebAccountRecord:
        """Define o actualiza la contraseña de una cuenta (permite a cuentas Google/OTP activar contraseña)."""
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            if not row:
                raise AuthCodeError(404, "Cuenta no encontrada.")
            stored_hash = str(row.get("password_hash") or "").strip()
            if stored_hash:
                if not current_password or not verify_password(current_password, stored_hash):
                    raise AuthCodeError(401, "La contraseña actual es incorrecta.")
            new_hash = hash_password(new_password)
            self._exec(
                conn,
                "UPDATE web_accounts SET password_hash = ?, updated_at = ? WHERE user_id = ?",
                (new_hash, now, user_id),
            )
            updated = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            assert updated is not None
            return self._row_to_account(updated, now)

    def sync_apple_entitlement(
        self,
        user_id: str,
        entitlement: Any,
        now_ts: Optional[float] = None,
    ) -> tuple[Optional[WebAccountRecord], bool]:
        """Vincula un recibo PRO verificado de App Store (StoreKit 2) a la cuenta web unificada."""
        now = now_ts if now_ts is not None else time.time()
        orig_tx = str(getattr(entitlement, "original_transaction_id", "") or "").strip()
        product_id = str(getattr(entitlement, "product_id", "") or "").strip()
        apple_exp = getattr(entitlement, "expires_at", None)
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            if not row:
                return None, False

            if orig_tx:
                holder = self._fetchone(
                    conn,
                    "SELECT user_id, plan, plan_expires_at FROM web_accounts WHERE apple_original_tx_id = ?",
                    (orig_tx,),
                )
                if holder and holder["user_id"] != user_id:
                    holder_exp = holder.get("plan_expires_at")
                    holder_active = holder["plan"] == "pro" and (holder_exp is None or float(holder_exp) > now)
                    if holder_active:
                        return self._row_to_account(row, now), False

            current = self._row_to_account(row, now)
            # Conserva otro plan PRO pagado vigente si expira después (no bloquea pasar de trial a Apple StoreKit)
            if current.is_pro_active(now) and current.plan_source != "trial":
                cur_exp = current.plan_expires_at
                if cur_exp is None or (apple_exp is not None and cur_exp >= float(apple_exp)):
                    if orig_tx and not current.apple_original_tx_id:
                        self._exec(
                            conn,
                            "UPDATE web_accounts SET apple_original_tx_id = ?, updated_at = ? WHERE user_id = ?",
                            (orig_tx, now, user_id),
                        )
                    updated = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
                    return self._row_to_account(updated, now) if updated else current, False

            self._exec(
                conn,
                """
                UPDATE web_accounts
                SET plan = 'pro', plan_product_id = ?, plan_source = 'apple_storekit',
                    plan_expires_at = ?, apple_original_tx_id = COALESCE(NULLIF(?, ''), apple_original_tx_id),
                    updated_at = ?
                WHERE user_id = ?
                """,
                (product_id, apple_exp, orig_tx, now, user_id),
            )
            updated = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            return (self._row_to_account(updated, now) if updated else current), True

    # --- Perfil, Glosas y Plantillas ---
    def _ensure_profile_row(
        self,
        conn: Any,
        user_id: str,
        nombre: str = "",
        correo: str = "",
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        row = self._fetchone(conn, "SELECT * FROM web_profiles WHERE user_id = ?", (user_id,))
        if row is not None:
            return row
        perfil = dict(DEFAULT_PERFIL_PROFESIONAL)
        if nombre:
            perfil["nombre"] = nombre
        if correo:
            perfil["correo"] = correo
        glosas = dict(DEFAULT_GLOSAS_BOLETA)
        plantillas = dict(DEFAULT_PLANTILLAS_MENSAJES)
        self._exec(
            conn,
            """
            INSERT INTO web_profiles (user_id, rut_sii, profile_json, glosas_json, plantillas_json, updated_at)
            VALUES (?, '', ?, ?, ?, ?)
            """,
            (user_id, json.dumps(perfil), json.dumps(glosas), json.dumps(plantillas), ts),
        )
        created = self._fetchone(conn, "SELECT * FROM web_profiles WHERE user_id = ?", (user_id,))
        assert created is not None
        return created

    def get_profile(self, user_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            row = self._ensure_profile_row(conn, user_id)
            perfil = {**DEFAULT_PERFIL_PROFESIONAL, **json.loads(row["profile_json"])}
            glosas = {**DEFAULT_GLOSAS_BOLETA, **json.loads(row["glosas_json"])}
            plantillas = {**DEFAULT_PLANTILLAS_MENSAJES, **json.loads(row["plantillas_json"])}
            return {"profesional": perfil, "glosasBoleta": glosas, "plantillasMensajes": plantillas}

    def update_profile(
        self,
        user_id: str,
        profesional: Optional[dict[str, Any]] = None,
        glosas_boleta: Optional[dict[str, Any]] = None,
        plantillas_mensajes: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            row = self._ensure_profile_row(conn, user_id, now=now)
            cur_prof = {**DEFAULT_PERFIL_PROFESIONAL, **json.loads(row["profile_json"])}
            cur_glosas = {**DEFAULT_GLOSAS_BOLETA, **json.loads(row["glosas_json"])}
            cur_tpls = {**DEFAULT_PLANTILLAS_MENSAJES, **json.loads(row["plantillas_json"])}

            if profesional is not None:
                for key in DEFAULT_PERFIL_PROFESIONAL:
                    if key in profesional and profesional[key] is not None:
                        cur_prof[key] = str(profesional[key]).strip()
            if glosas_boleta is not None:
                for key in DEFAULT_GLOSAS_BOLETA:
                    if key in glosas_boleta and glosas_boleta[key] is not None:
                        cur_glosas[key] = bool(glosas_boleta[key]) if key == "incluirModalidadAutomatica" else str(glosas_boleta[key])
            if plantillas_mensajes is not None:
                for key, val in plantillas_mensajes.items():
                    if key in DEFAULT_PLANTILLAS_MENSAJES and val is not None:
                        cur_tpls[key] = str(val)

            rut_sii = cur_prof.get("rutSII", "")
            self._exec(
                conn,
                """
                UPDATE web_profiles
                SET rut_sii = ?, profile_json = ?, glosas_json = ?, plantillas_json = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (rut_sii, json.dumps(cur_prof), json.dumps(cur_glosas), json.dumps(cur_tpls), now, user_id),
            )
            if rut_sii:
                self._reconcile_rut_trial_and_promo_tx(conn, user_id=user_id, rut_sii=rut_sii, now=now)
            self._touch_account_activity_tx(conn, user_id, now)
            return {"profesional": cur_prof, "glosasBoleta": cur_glosas, "plantillasMensajes": cur_tpls}

    # --- Helpers compartidos de Tombstones y Sincronización ---
    def _touch_account_activity_tx(self, conn: Any, user_id: str, now: float) -> None:
        """Actualiza web_accounts.updated_at como marca de última actividad clínica en la cuenta."""
        self._exec(
            conn,
            "UPDATE web_accounts SET updated_at = ? WHERE user_id = ? AND COALESCE(updated_at, 0) < ?",
            (now, user_id, now),
        )

    def _clear_tombstone_tx(self, conn: Any, user_id: str, entity_type: str, entity_id: str) -> None:
        self._exec(
            conn,
            "DELETE FROM web_sync_tombstones WHERE user_id = ? AND entity_type = ? AND entity_id = ?",
            (user_id, entity_type, entity_id),
        )

    def _record_tombstone_tx(self, conn: Any, user_id: str, entity_type: str, entity_id: str, deleted_at: float) -> None:
        self._exec(
            conn,
            """
            INSERT INTO web_sync_tombstones (user_id, entity_type, entity_id, deleted_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, entity_type, entity_id) DO UPDATE SET
                deleted_at = CASE
                    WHEN excluded.deleted_at > web_sync_tombstones.deleted_at
                    THEN excluded.deleted_at
                    ELSE web_sync_tombstones.deleted_at
                END
            """,
            (user_id, entity_type, entity_id, deleted_at),
        )
        self._touch_account_activity_tx(conn, user_id, deleted_at)

    def _delete_entity_tx(
        self,
        conn: Any,
        *,
        user_id: str,
        table: str,
        entity_type: str,
        entity_id: str,
        deleted_at: float,
    ) -> bool:
        eid = entity_id.strip().upper()
        cur = self._exec(conn, f"DELETE FROM {table} WHERE user_id = ? AND id = ?", (user_id, eid))
        deleted = getattr(cur, "rowcount", 0) > 0
        self._record_tombstone_tx(conn, user_id, entity_type, eid, deleted_at)
        return deleted

    # --- Pacientes ---
    def _row_to_patient(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "nombre": row["nombre"],
            "rut": row["rut"],
            "direccion": row["direccion"],
            "adultoResponsable": row["adulto_responsable"],
            "telefono": row["telefono"],
            "correo": row["correo"],
            "valorSesion": int(row["valor_sesion"]),
            "modalidad": row["modalidad"],
            "fechaRegistro": row["fecha_registro"],
            "fechaPrimeraSesion": row["fecha_primera_sesion"],
            "esActivo": bool(row["es_activo"]),
            "esMenorDeEdad": bool(row["es_menor_de_edad"]),
            "parentescoApoderado": row["parentesco_apoderado"],
            "telefonoApoderado": row["telefono_apoderado"],
            "boletaAOtro": bool(row["boleta_a_otro"]),
            "nombreBoleta": row["nombre_boleta"],
            "rutBoleta": row["rut_boleta"],
            "correoBoleta": row["correo_boleta"],
            "updatedAt": float(row["updated_at"]),
        }

    def list_patients(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_patients WHERE user_id = ? ORDER BY LOWER(nombre) ASC",
                (user_id,),
            )
            return [self._row_to_patient(r) for r in rows]

    def _upsert_patient_tx(
        self,
        conn: Any,
        user_id: str,
        data: dict[str, Any],
        patient_id: Optional[str],
        now: float,
        existing: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        pid = (patient_id or str(data.get("id") or uuid.uuid4())).upper()
        if existing is None:
            existing = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, pid))
        created_at = float(existing["created_at"]) if existing else now
        f_reg = normalize_iso(data.get("fechaRegistro") or (existing["fecha_registro"] if existing else None))
        f_prim = normalize_iso(data.get("fechaPrimeraSesion") or (existing["fecha_primera_sesion"] if existing else f_reg))
        modalidad = data.get("modalidad", "Presencial")
        if modalidad not in ("Presencial", "Online"):
            modalidad = "Presencial"
        nombre_val = str(data.get("nombre") or (existing["nombre"] if existing else "") or "Paciente").strip() or "Paciente"
        raw_rut = str(data.get("rut", "")).strip()
        rut_norm = formatear_rut_visual(raw_rut) if (raw_rut and es_rut_valido(raw_rut)) else raw_rut
        raw_rut_bol = str(data.get("rutBoleta", "")).strip()
        rut_bol_norm = formatear_rut_visual(raw_rut_bol) if (raw_rut_bol and es_rut_valido(raw_rut_bol)) else raw_rut_bol
        self._exec(
            conn,
            """
            INSERT INTO web_patients (
                user_id, id, nombre, rut, direccion, adulto_responsable, telefono, correo,
                valor_sesion, modalidad, fecha_registro, fecha_primera_sesion, es_activo,
                es_menor_de_edad, parentesco_apoderado, telefono_apoderado,
                boleta_a_otro, nombre_boleta, rut_boleta, correo_boleta, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, id) DO UPDATE SET
                nombre = excluded.nombre,
                rut = excluded.rut,
                direccion = excluded.direccion,
                adulto_responsable = excluded.adulto_responsable,
                telefono = excluded.telefono,
                correo = excluded.correo,
                valor_sesion = excluded.valor_sesion,
                modalidad = excluded.modalidad,
                fecha_registro = excluded.fecha_registro,
                fecha_primera_sesion = excluded.fecha_primera_sesion,
                es_activo = excluded.es_activo,
                es_menor_de_edad = excluded.es_menor_de_edad,
                parentesco_apoderado = excluded.parentesco_apoderado,
                telefono_apoderado = excluded.telefono_apoderado,
                boleta_a_otro = excluded.boleta_a_otro,
                nombre_boleta = excluded.nombre_boleta,
                rut_boleta = excluded.rut_boleta,
                correo_boleta = excluded.correo_boleta,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                pid,
                nombre_val,
                rut_norm,
                str(data.get("direccion", "")).strip(),
                str(data.get("adultoResponsable", "")).strip(),
                str(data.get("telefono", "")).strip(),
                str(data.get("correo", "")).strip(),
                _safe_nonneg_bigint(data.get("valorSesion"), 35000),
                modalidad,
                f_reg,
                f_prim,
                1 if data.get("esActivo", True) else 0,
                1 if data.get("esMenorDeEdad", False) else 0,
                str(data.get("parentescoApoderado", "Madre")).strip() or "Madre",
                str(data.get("telefonoApoderado", "")).strip(),
                1 if data.get("boletaAOtro", False) else 0,
                str(data.get("nombreBoleta", "")).strip(),
                rut_bol_norm,
                str(data.get("correoBoleta", "")).strip(),
                created_at,
                now,
            ),
        )
        self._clear_tombstone_tx(conn, user_id, "patient", pid)
        self._touch_account_activity_tx(conn, user_id, now)
        saved = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, pid))
        assert saved is not None
        return self._row_to_patient(saved)

    def upsert_patient(self, user_id: str, data: dict[str, Any], patient_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            return self._upsert_patient_tx(conn, user_id, data, patient_id, now)

    def delete_patient(self, user_id: str, patient_id: str) -> bool:
        now = time.time()
        with self._tx() as conn:
            return self._delete_entity_tx(
                conn,
                user_id=user_id,
                table="web_patients",
                entity_type="patient",
                entity_id=patient_id,
                deleted_at=now,
            )

    def find_duplicate_patient_by_rut(
        self,
        user_id: str,
        rut: str,
        exclude_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Retorna el paciente existente si ya hay otro con el mismo RUT normalizado."""
        target_key = _norm_rut_key(rut)
        if not target_key:
            return None
        exclude_norm = str(exclude_id or "").strip().upper()
        with self._tx() as conn:
            rows = self._fetchall(conn, "SELECT * FROM web_patients WHERE user_id = ?", (user_id,))
            for r in rows:
                if exclude_norm and str(r.get("id") or "").strip().upper() == exclude_norm:
                    continue
                if _norm_rut_key(str(r.get("rut") or "")) == target_key:
                    return self._row_to_patient(r)
        return None

    def list_duplicate_patient_groups(self, user_id: str, include_dismissed: bool = False) -> list[dict[str, Any]]:
        """Detecta grupos de pacientes que comparten el mismo RUT normalizado."""
        with self._tx() as conn:
            pat_rows = self._fetchall(conn, "SELECT * FROM web_patients WHERE user_id = ? ORDER BY created_at ASC", (user_id,))
            appt_rows = self._fetchall(conn, "SELECT paciente_id, fecha FROM web_appointments WHERE user_id = ?", (user_id,))
            pay_rows = self._fetchall(conn, "SELECT paciente_id, boleta_emitida, monto FROM web_payments WHERE user_id = ?", (user_id,))
            dismiss_rows = self._fetchall(conn, "SELECT signature FROM web_patient_duplicate_dismissals WHERE user_id = ?", (user_id,))

        dismissed_sigs = {str(r["signature"]) for r in dismiss_rows}
        citas_count: dict[str, int] = {}
        last_fecha: dict[str, str] = {}
        for a in appt_rows:
            pid = str(a["paciente_id"]).upper()
            citas_count[pid] = citas_count.get(pid, 0) + 1
            f_val = str(a["fecha"] or "")
            if f_val > last_fecha.get(pid, ""):
                last_fecha[pid] = f_val

        pagos_count: dict[str, int] = {}
        boletas_count: dict[str, int] = {}
        for p in pay_rows:
            pid = str(p["paciente_id"]).upper()
            pagos_count[pid] = pagos_count.get(pid, 0) + 1
            if int(p.get("boleta_emitida") or 0) == 1:
                boletas_count[pid] = boletas_count.get(pid, 0) + 1

        by_rut: dict[str, list[dict[str, Any]]] = {}
        for r in pat_rows:
            rk = _norm_rut_key(str(r.get("rut") or ""))
            if not rk:
                continue
            by_rut.setdefault(rk, []).append(r)

        groups: list[dict[str, Any]] = []
        for rk, rlist in by_rut.items():
            if len(rlist) < 2:
                continue
            ids = sorted(str(r["id"]).upper() for r in rlist)
            sig = "|".join(ids)
            is_dismissed = sig in dismissed_sigs
            if is_dismissed and not include_dismissed:
                continue
            items = []
            for r in rlist:
                pat = self._row_to_patient(r)
                pid = pat["id"].upper()
                items.append(
                    {
                        "patient": pat,
                        "citasCount": citas_count.get(pid, 0),
                        "pagosCount": pagos_count.get(pid, 0),
                        "boletasCount": boletas_count.get(pid, 0),
                        "lastAppointmentAt": last_fecha.get(pid) or None,
                    }
                )
            groups.append(
                {
                    "rutKey": rk,
                    "rutFormatted": formatear_rut_visual(rk) if es_rut_valido(rk) else rk,
                    "signature": sig,
                    "dismissed": is_dismissed,
                    "records": items,
                }
            )
        groups.sort(key=lambda g: g["rutKey"])
        return groups

    def dismiss_duplicate_patient_group(self, user_id: str, patient_ids: list[str]) -> str:
        """Registra que el profesional eligió conservar separados los registros indicados."""
        cleaned = sorted({str(pid or "").strip().upper() for pid in patient_ids if str(pid or "").strip()})
        if len(cleaned) < 2:
            raise ValueError("Se requieren al menos dos pacientes para registrar conservar por separado.")
        sig = "|".join(cleaned)
        now = time.time()
        with self._tx() as conn:
            self._exec(
                conn,
                """
                INSERT INTO web_patient_duplicate_dismissals (user_id, signature, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, signature) DO UPDATE SET created_at = excluded.created_at
                """,
                (user_id, sig, now),
            )
        return sig

    def merge_patients(
        self,
        user_id: str,
        primary_id: str,
        secondary_ids: list[str],
        field_overrides: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Fusiona pacientes duplicados preservando todo el historial clínico, cobros, boletas y reservas."""
        prim_id = str(primary_id or "").strip().upper()
        sec_ids = [
            str(sid or "").strip().upper()
            for sid in secondary_ids
            if str(sid or "").strip() and str(sid or "").strip().upper() != prim_id
        ]
        # Preserva orden único
        seen_s: set[str] = set()
        sec_unique: list[str] = []
        for sid in sec_ids:
            if sid not in seen_s:
                seen_s.add(sid)
                sec_unique.append(sid)

        if not prim_id or not sec_unique:
            raise ValueError("Debes indicar un registro principal y al menos un registro duplicado a fusionar.")

        now = time.time()
        overrides = dict(field_overrides or {})
        with self._tx() as conn:
            prim_row = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, prim_id))
            if prim_row is None:
                raise KeyError("El paciente principal seleccionado no existe.")
            sec_rows: list[dict[str, Any]] = []
            for sid in sec_unique:
                srow = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, sid))
                if srow is None:
                    raise KeyError(f"El paciente secundario {sid} no existe.")
                sec_rows.append(srow)

            merged = self._row_to_patient(prim_row)
            sec_dicts = [self._row_to_patient(sr) for sr in sec_rows]

            str_fields = (
                "nombre",
                "rut",
                "direccion",
                "adultoResponsable",
                "telefono",
                "correo",
                "modalidad",
                "parentescoApoderado",
                "telefonoApoderado",
                "nombreBoleta",
                "rutBoleta",
                "correoBoleta",
            )
            for fld in str_fields:
                cur_v = str(merged.get(fld) or "").strip()
                if not cur_v:
                    for sd in sec_dicts:
                        cand = str(sd.get(fld) or "").strip()
                        if cand:
                            merged[fld] = cand
                            break
                if fld in overrides and overrides[fld] is not None:
                    merged[fld] = str(overrides[fld]).strip()

            merged["esActivo"] = bool(overrides.get("esActivo")) if "esActivo" in overrides else (
                bool(merged.get("esActivo")) or any(bool(sd.get("esActivo")) for sd in sec_dicts)
            )
            if "esMenorDeEdad" in overrides and overrides["esMenorDeEdad"] is not None:
                merged["esMenorDeEdad"] = bool(overrides["esMenorDeEdad"])
            else:
                merged["esMenorDeEdad"] = bool(merged.get("esMenorDeEdad")) or any(bool(sd.get("esMenorDeEdad")) for sd in sec_dicts)
            if "boletaAOtro" in overrides and overrides["boletaAOtro"] is not None:
                merged["boletaAOtro"] = bool(overrides["boletaAOtro"])
            else:
                merged["boletaAOtro"] = bool(merged.get("boletaAOtro")) or any(bool(sd.get("boletaAOtro")) for sd in sec_dicts)
            if "valorSesion" in overrides and overrides["valorSesion"] is not None:
                merged["valorSesion"] = max(0, int(overrides["valorSesion"]))
            elif int(merged.get("valorSesion") or 0) <= 0:
                for sd in sec_dicts:
                    if int(sd.get("valorSesion") or 0) > 0:
                        merged["valorSesion"] = int(sd["valorSesion"])
                        break

            # Preserva fechas de registro / primera sesión más antiguas válidas
            reg_dates = [str(merged.get("fechaRegistro") or "")] + [str(sd.get("fechaRegistro") or "") for sd in sec_dicts]
            prim_dates = [str(merged.get("fechaPrimeraSesion") or "")] + [str(sd.get("fechaPrimeraSesion") or "") for sd in sec_dicts]
            valid_reg = sorted(d for d in reg_dates if d)
            valid_prim = sorted(d for d in prim_dates if d)
            if valid_reg:
                merged["fechaRegistro"] = valid_reg[0]
            if valid_prim:
                merged["fechaPrimeraSesion"] = valid_prim[0]

            saved_primary = self._upsert_patient_tx(conn, user_id, merged, prim_id, now, existing=prim_row)
            merged_name = saved_primary["nombre"]

            reassigned_appts = 0
            reassigned_payments = 0
            reassigned_bookings = 0
            for sid in sec_unique:
                cur_a = self._exec(
                    conn,
                    "UPDATE web_appointments SET paciente_id = ?, nombre_paciente = ?, updated_at = ? WHERE user_id = ? AND paciente_id = ?",
                    (prim_id, merged_name, now, user_id, sid),
                )
                reassigned_appts += int(getattr(cur_a, "rowcount", 0) or 0)

                cur_p = self._exec(
                    conn,
                    "UPDATE web_payments SET paciente_id = ?, nombre_paciente = ?, updated_at = ? WHERE user_id = ? AND paciente_id = ?",
                    (prim_id, merged_name, now, user_id, sid),
                )
                reassigned_payments += int(getattr(cur_p, "rowcount", 0) or 0)

                cur_b = self._exec(
                    conn,
                    "UPDATE web_public_bookings SET patient_id = ?, patient_name = ?, updated_at = ? WHERE user_id = ? AND patient_id = ?",
                    (prim_id, merged_name, now, user_id, sid),
                )
                reassigned_bookings += int(getattr(cur_b, "rowcount", 0) or 0)

                self._exec(
                    conn,
                    "UPDATE web_public_reviews SET patient_id = ?, patient_name = ?, updated_at = ? WHERE user_id = ? AND patient_id = ?",
                    (prim_id, merged_name, now, user_id, sid),
                )
                self._delete_entity_tx(
                    conn,
                    user_id=user_id,
                    table="web_patients",
                    entity_type="patient",
                    entity_id=sid,
                    deleted_at=now,
                )

            # También sincronizar nombre_paciente si cambió en citas/pagos existentes del primario
            self._exec(
                conn,
                "UPDATE web_appointments SET nombre_paciente = ?, updated_at = ? WHERE user_id = ? AND paciente_id = ? AND nombre_paciente <> ?",
                (merged_name, now, user_id, prim_id, merged_name),
            )
            self._exec(
                conn,
                "UPDATE web_payments SET nombre_paciente = ?, updated_at = ? WHERE user_id = ? AND paciente_id = ? AND nombre_paciente <> ?",
                (merged_name, now, user_id, prim_id, merged_name),
            )
            self._exec(conn, "DELETE FROM web_patient_duplicate_dismissals WHERE user_id = ?", (user_id,))

            return {
                "patient": saved_primary,
                "mergedIds": sec_unique,
                "reassignedAppointments": reassigned_appts,
                "reassignedPayments": reassigned_payments,
                "reassignedBookings": reassigned_bookings,
            }

    def bulk_create_patients(self, user_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Inserta hasta 1000 pacientes en una sola transacción omitiendo nombres y RUTs duplicados."""
        now = time.time()
        created: list[dict[str, Any]] = []
        skipped_by_name = 0
        skipped_by_rut = 0
        with self._tx() as conn:
            existing_rows = self._fetchall(
                conn,
                "SELECT nombre, rut FROM web_patients WHERE user_id = ?",
                (user_id,),
            )
            seen_names = {
                str(r.get("nombre") or "").strip().lower()
                for r in existing_rows
                if str(r.get("nombre") or "").strip()
            }
            seen_ruts = {
                _norm_rut_key(str(r.get("rut") or ""))
                for r in existing_rows
                if _norm_rut_key(str(r.get("rut") or ""))
            }
            for item in items[:1000]:
                nombre_val = str(item.get("nombre") or "").strip()
                norm_name = nombre_val.lower()
                norm_rut = _norm_rut_key(str(item.get("rut") or ""))
                if len(nombre_val) < 2:
                    continue
                if norm_rut and norm_rut in seen_ruts:
                    skipped_by_rut += 1
                    continue
                if norm_name in seen_names:
                    skipped_by_name += 1
                    continue
                saved = self._upsert_patient_tx(conn, user_id, item, None, now)
                seen_names.add(norm_name)
                if norm_rut:
                    seen_ruts.add(norm_rut)
                created.append(saved)
        return {
            "created": created,
            "createdCount": len(created),
            "skippedDuplicates": skipped_by_name + skipped_by_rut,
            "skippedByName": skipped_by_name,
            "skippedByRut": skipped_by_rut,
        }

    def bulk_delete_patients(self, user_id: str, patient_ids: list[str]) -> int:
        """Elimina en lote pacientes especificados y registra tombstones para iOS/Web."""
        now = time.time()
        deleted = 0
        with self._tx() as conn:
            for pid in patient_ids[:1000]:
                clean_id = str(pid or "").strip()
                if not clean_id:
                    continue
                if self._delete_entity_tx(
                    conn,
                    user_id=user_id,
                    table="web_patients",
                    entity_type="patient",
                    entity_id=clean_id,
                    deleted_at=now,
                ):
                    deleted += 1
        return deleted

    def clear_all_patients(self, user_id: str) -> int:
        """Elimina todos los pacientes del directorio del usuario y registra tombstones de sincronización."""
        now = time.time()
        with self._tx() as conn:
            rows = self._fetchall(conn, "SELECT id FROM web_patients WHERE user_id = ?", (user_id,))
            deleted = 0
            for row in rows:
                pid = str(row.get("id") or "").strip().upper()
                if pid and self._delete_entity_tx(
                    conn,
                    user_id=user_id,
                    table="web_patients",
                    entity_type="patient",
                    entity_id=pid,
                    deleted_at=now,
                ):
                    deleted += 1
            return deleted

    # --- Agenda: Citas y Bloqueos ---
    def _row_to_appointment(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "pacienteID": row["paciente_id"],
            "nombrePaciente": row["nombre_paciente"],
            "fecha": row["fecha"],
            "duracion": int(row["duracion"]),
            "modalidad": row["modalidad"],
            "estado": row["estado"],
            "cobrarInasistencia": bool(int(row.get("cobrar_inasistencia") or 0)),
            "notas": row["notas"],
            "linkReunion": row["link_reunion"],
            "updatedAt": float(row["updated_at"]),
        }

    def list_appointments(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_appointments WHERE user_id = ? ORDER BY fecha DESC",
                (user_id,),
            )
            return [self._row_to_appointment(r) for r in rows]

    def _find_time_conflict_tx(
        self,
        conn: Any,
        user_id: str,
        start_iso: str,
        duration_minutes: int,
        exclude_appointment_id: Optional[str] = None,
        exclude_block_id: Optional[str] = None,
        buffer_minutes: int = 0,
    ) -> Optional[str]:
        inicio_ts = parse_iso_timestamp(start_iso)
        fin_ts = inicio_ts + max(15, duration_minutes) * 60
        buf_sec = max(0, int(buffer_minutes)) * 60.0
        excl_a = str(exclude_appointment_id or "").strip().upper()
        excl_b = str(exclude_block_id or "").strip().upper()
        appts = self._fetchall(
            conn,
            "SELECT id, nombre_paciente, fecha, duracion, estado FROM web_appointments WHERE user_id = ?",
            (user_id,),
        )
        for a in appts:
            aid = str(a["id"]).strip().upper()
            if (excl_a and aid == excl_a) or a["estado"] == "Cancelada":
                continue
            a_start = parse_iso_timestamp(a["fecha"])
            a_end = a_start + max(15, int(a["duracion"])) * 60
            if inicio_ts < (a_end + buf_sec) and (a_start - buf_sec) < fin_ts:
                return f"Se superpone con la sesión de {a['nombre_paciente']}."

        blocks = self._fetchall(
            conn,
            "SELECT id, motivo, fecha_inicio, duracion_minutos FROM web_agenda_blocks WHERE user_id = ?",
            (user_id,),
        )
        for b in blocks:
            bid = str(b["id"]).strip().upper()
            if excl_b and bid == excl_b:
                continue
            b_start = parse_iso_timestamp(b["fecha_inicio"])
            b_end = b_start + max(15, int(b["duracion_minutos"])) * 60
            if inicio_ts < b_end and b_start < fin_ts:
                return f"Horario bloqueado ({b['motivo']})."
        return None

    def find_time_conflict(
        self,
        user_id: str,
        start_iso: str,
        duration_minutes: int,
        exclude_appointment_id: Optional[str] = None,
        exclude_block_id: Optional[str] = None,
    ) -> Optional[str]:
        with self._tx() as conn:
            return self._find_time_conflict_tx(
                conn,
                user_id,
                start_iso,
                duration_minutes,
                exclude_appointment_id=exclude_appointment_id,
                exclude_block_id=exclude_block_id,
            )

    def _upsert_appointment_tx(
        self,
        conn: Any,
        user_id: str,
        data: dict[str, Any],
        appointment_id: Optional[str],
        now: float,
        existing: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        aid = (appointment_id or str(data.get("id") or uuid.uuid4())).upper()
        modalidad = data.get("modalidad", "Presencial")
        if modalidad not in ("Presencial", "Online"):
            modalidad = "Presencial"
        estado = data.get("estado", "Agendada")
        if estado not in ("Agendada", "Realizada", "Cancelada", "Inasistencia"):
            estado = "Agendada"

        if existing is None:
            existing = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, aid))
        created_at = float(existing["created_at"]) if existing else now
        fecha = normalize_iso(data.get("fecha") or (existing["fecha"] if existing else None))
        cobrar_inasist = (
            1
            if ("cobrarInasistencia" in data and bool(data.get("cobrarInasistencia")))
            or ("cobrarInasistencia" not in data and existing is not None and int(existing.get("cobrar_inasistencia") or 0) == 1)
            else 0
        )
        if estado != "Inasistencia":
            cobrar_inasist = 0
        self._exec(
            conn,
            """
            INSERT INTO web_appointments (
                user_id, id, paciente_id, nombre_paciente, fecha, duracion,
                modalidad, estado, cobrar_inasistencia, notas, link_reunion, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, id) DO UPDATE SET
                paciente_id = excluded.paciente_id,
                nombre_paciente = excluded.nombre_paciente,
                fecha = excluded.fecha,
                duracion = excluded.duracion,
                modalidad = excluded.modalidad,
                estado = excluded.estado,
                cobrar_inasistencia = excluded.cobrar_inasistencia,
                notas = excluded.notas,
                link_reunion = excluded.link_reunion,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                aid,
                str(data.get("pacienteID") or (existing["paciente_id"] if existing else "")).upper(),
                str(data.get("nombrePaciente") or (existing["nombre_paciente"] if existing else "")).strip(),
                fecha,
                max(15, int(data.get("duracion", 60))),
                modalidad,
                estado,
                cobrar_inasist,
                str(data.get("notas", "")),
                str(data.get("linkReunion", "")).strip(),
                created_at,
                now,
            ),
        )
        self._clear_tombstone_tx(conn, user_id, "appointment", aid)
        self._touch_account_activity_tx(conn, user_id, now)
        saved = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, aid))
        assert saved is not None
        return self._row_to_appointment(saved)

    def upsert_appointment(self, user_id: str, data: dict[str, Any], appointment_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            return self._upsert_appointment_tx(conn, user_id, data, appointment_id, now)

    def bulk_create_appointments(
        self,
        user_id: str,
        base_data: dict[str, Any],
        dates: list[str],
    ) -> list[dict[str, Any]]:
        """Inserta múltiples sesiones recurrentes en una sola transacción."""
        now = time.time()
        created: list[dict[str, Any]] = []
        with self._tx() as conn:
            for dt_iso in dates[:52]:
                item = {**base_data, "id": None, "fecha": dt_iso}
                created.append(self._upsert_appointment_tx(conn, user_id, item, None, now))
        return created

    def bulk_update_appointments_status(
        self,
        user_id: str,
        appointment_ids: list[str],
        estado: str,
        cobrar_inasistencia: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        """Actualiza el estado de múltiples citas en una sola transacción (para regularización masiva o deshacer)."""
        if estado not in ("Agendada", "Realizada", "Cancelada", "Inasistencia"):
            raise ValueError("Estado de cita inválido.")
        now = time.time()
        updated: list[dict[str, Any]] = []
        with self._tx() as conn:
            for raw_id in appointment_ids[:500]:
                aid = str(raw_id or "").strip().upper()
                if not aid:
                    continue
                existing = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, aid))
                if existing is None:
                    continue
                row_dict = self._row_to_appointment(existing)
                row_dict["estado"] = estado
                if estado == "Inasistencia":
                    if cobrar_inasistencia is not None:
                        row_dict["cobrarInasistencia"] = bool(cobrar_inasistencia)
                else:
                    row_dict["cobrarInasistencia"] = False
                updated.append(self._upsert_appointment_tx(conn, user_id, row_dict, aid, now, existing=existing))
        return updated

    def delete_appointment(self, user_id: str, appointment_id: str) -> bool:
        now = time.time()
        with self._tx() as conn:
            return self._delete_entity_tx(
                conn,
                user_id=user_id,
                table="web_appointments",
                entity_type="appointment",
                entity_id=appointment_id,
                deleted_at=now,
            )

    def _row_to_block(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "fechaInicio": row["fecha_inicio"],
            "duracionMinutos": int(row["duracion_minutos"]),
            "motivo": row["motivo"],
            "nota": row["nota"],
            "updatedAt": float(row["updated_at"]),
        }

    def list_blocks(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_agenda_blocks WHERE user_id = ? ORDER BY fecha_inicio DESC",
                (user_id,),
            )
            return [self._row_to_block(r) for r in rows]

    def _upsert_block_tx(
        self,
        conn: Any,
        user_id: str,
        data: dict[str, Any],
        block_id: Optional[str],
        now: float,
        existing: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        bid = (block_id or str(data.get("id") or uuid.uuid4())).upper()
        motivo = str(data.get("motivo") or "Espacio no disponible").strip() or "Espacio no disponible"
        if existing is None:
            existing = self._fetchone(conn, "SELECT * FROM web_agenda_blocks WHERE user_id = ? AND id = ?", (user_id, bid))
        created_at = float(existing["created_at"]) if existing else now
        fecha = normalize_iso(data.get("fechaInicio") or (existing["fecha_inicio"] if existing else None))
        self._exec(
            conn,
            """
            INSERT INTO web_agenda_blocks (
                user_id, id, fecha_inicio, duracion_minutos, motivo, nota, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, id) DO UPDATE SET
                fecha_inicio = excluded.fecha_inicio,
                duracion_minutos = excluded.duracion_minutos,
                motivo = excluded.motivo,
                nota = excluded.nota,
                updated_at = excluded.updated_at
            """,
            (user_id, bid, fecha, max(15, int(data.get("duracionMinutos", 60))), motivo, str(data.get("nota", "")), created_at, now),
        )
        self._clear_tombstone_tx(conn, user_id, "block", bid)
        saved = self._fetchone(conn, "SELECT * FROM web_agenda_blocks WHERE user_id = ? AND id = ?", (user_id, bid))
        assert saved is not None
        return self._row_to_block(saved)

    def upsert_block(self, user_id: str, data: dict[str, Any], block_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            block = self._upsert_block_tx(conn, user_id, data, block_id, now)
            self._touch_account_activity_tx(conn, user_id, now)
            return block

    def delete_block(self, user_id: str, block_id: str) -> bool:
        now = time.time()
        with self._tx() as conn:
            return self._delete_entity_tx(
                conn,
                user_id=user_id,
                table="web_agenda_blocks",
                entity_type="block",
                entity_id=block_id,
                deleted_at=now,
            )

    # --- Pagos y Boletas SII ---
    def _row_to_payment(self, row: dict[str, Any], include_pdf: bool = False) -> dict[str, Any]:
        item = {
            "id": row["id"],
            "pacienteID": row["paciente_id"],
            "nombrePaciente": row["nombre_paciente"],
            "citaID": row["cita_id"],
            "fecha": row["fecha"],
            "monto": int(row["monto"]),
            "medio": row["medio"],
            "observacion": row["observacion"],
            "boletaEmitida": bool(row["boleta_emitida"]),
            "folioBoleta": int(row["folio_boleta"]) if row["folio_boleta"] is not None else None,
            "urlPdfBoleta": _sanitize_pdf_url(row["url_pdf_boleta"]),
            "retencionSII": int(row["retencion_sii"]),
            "montoBruto": int(row["monto_bruto"]),
            "tipoDocumento": str(row.get("tipo_documento") or "bhe"),
            "tipoRetencion": str(row.get("tipo_retencion") or ""),
            "tienePdfGuardado": bool(row.get("pdf_base64")),
            "documentoEnviado": bool(row.get("documento_enviado")),
            "documentoEnviadoCanal": str(row.get("documento_enviado_canal") or ""),
            "documentoEnviadoFecha": str(row.get("documento_enviado_fecha") or "") or None,
            "updatedAt": float(row["updated_at"]),
        }
        if include_pdf and row.get("pdf_base64"):
            item["pdfBase64"] = row["pdf_base64"]
        return item

    def list_payments(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_payments WHERE user_id = ? ORDER BY fecha DESC",
                (user_id,),
            )
            return [self._row_to_payment(r) for r in rows]

    def get_payment(self, user_id: str, payment_id: str, include_pdf: bool = False) -> Optional[dict[str, Any]]:
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, payment_id))
            return self._row_to_payment(row, include_pdf=include_pdf) if row else None

    def get_payment_idem_version(self, user_id: str, payment_id: str) -> int:
        with self._tx() as conn:
            row = self._fetchone(
                conn,
                "SELECT updated_at FROM web_payments WHERE user_id = ? AND id = ?",
                (user_id, payment_id),
            )
            return int(float(row["updated_at"]) * 1000) if row else 0

    def _upsert_payment_tx(
        self,
        conn: Any,
        user_id: str,
        data: dict[str, Any],
        payment_id: Optional[str],
        now: float,
        existing: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        pay_id = (payment_id or str(data.get("id") or uuid.uuid4())).upper()
        if existing is None:
            existing = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, pay_id))
        created_at = float(existing["created_at"]) if existing else now
        fecha = normalize_iso(data.get("fecha") or (existing["fecha"] if existing else None))
        cita_raw = data.get("citaID")
        cita_id = str(cita_raw).upper() if cita_raw else None
        folio_val = data.get("folioBoleta")
        tipo_doc_raw = str(data.get("tipoDocumento") or (existing.get("tipo_documento") if existing else "bhe") or "bhe").strip().lower()
        tipo_documento = tipo_doc_raw if tipo_doc_raw in {"bhe", "eboleta_exenta", "eboleta_afecta"} else "bhe"
        tipo_ret_raw = str(data.get("tipoRetencion") if "tipoRetencion" in data else (existing.get("tipo_retencion") if existing else "") or "").strip().lower()
        tipo_retencion = tipo_ret_raw if tipo_ret_raw in {"emisor", "receptor", "sin_retencion"} else ""
        boleta_emitida = bool(data.get("boletaEmitida", False))
        if not boleta_emitida:
            doc_enviado = 0
            doc_canal = ""
            doc_fecha = ""
        else:
            if "documentoEnviado" in data and data.get("documentoEnviado") is not None:
                doc_enviado = 1 if data.get("documentoEnviado") else 0
            else:
                doc_enviado = 1 if (existing and existing.get("documento_enviado")) else 0
            if "documentoEnviadoCanal" in data and data.get("documentoEnviadoCanal") is not None:
                doc_canal = str(data.get("documentoEnviadoCanal") or "").strip()[:80]
            else:
                doc_canal = str(existing.get("documento_enviado_canal") or "") if existing else ""
            raw_df = data.get("documentoEnviadoFecha") if "documentoEnviadoFecha" in data else (existing.get("documento_enviado_fecha") if existing else "")
            if doc_enviado and raw_df:
                doc_fecha = normalize_iso(str(raw_df)) if str(raw_df).strip() else datetime.now(timezone.utc).isoformat()
            elif doc_enviado and existing and existing.get("documento_enviado_fecha"):
                doc_fecha = str(existing.get("documento_enviado_fecha") or "")
            else:
                doc_fecha = datetime.now(timezone.utc).isoformat() if doc_enviado else ""
        self._exec(
            conn,
            """
            INSERT INTO web_payments (
                user_id, id, paciente_id, nombre_paciente, cita_id, fecha, monto, medio,
                observacion, boleta_emitida, folio_boleta, url_pdf_boleta, retencion_sii,
                monto_bruto, tipo_documento, tipo_retencion, pdf_base64,
                documento_enviado, documento_enviado_canal, documento_enviado_fecha,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, id) DO UPDATE SET
                paciente_id = excluded.paciente_id,
                nombre_paciente = excluded.nombre_paciente,
                cita_id = excluded.cita_id,
                fecha = excluded.fecha,
                monto = excluded.monto,
                medio = excluded.medio,
                observacion = excluded.observacion,
                boleta_emitida = excluded.boleta_emitida,
                folio_boleta = excluded.folio_boleta,
                url_pdf_boleta = excluded.url_pdf_boleta,
                retencion_sii = excluded.retencion_sii,
                monto_bruto = excluded.monto_bruto,
                tipo_documento = excluded.tipo_documento,
                tipo_retencion = excluded.tipo_retencion,
                pdf_base64 = COALESCE(NULLIF(excluded.pdf_base64, ''), web_payments.pdf_base64),
                documento_enviado = excluded.documento_enviado,
                documento_enviado_canal = excluded.documento_enviado_canal,
                documento_enviado_fecha = excluded.documento_enviado_fecha,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                pay_id,
                str(data.get("pacienteID") or (existing["paciente_id"] if existing else "")).upper(),
                str(data.get("nombrePaciente") or (existing["nombre_paciente"] if existing else "")).strip(),
                cita_id,
                fecha,
                _safe_nonneg_bigint(data.get("monto", existing["monto"] if existing else 0), 0),
                str(data.get("medio", "Transferencia bancaria")).strip(),
                str(data.get("observacion", "")),
                1 if boleta_emitida else 0,
                _safe_nonneg_bigint(folio_val, 0) if folio_val is not None else None,
                _sanitize_pdf_url(str(data.get("urlPdfBoleta", ""))),
                _safe_nonneg_bigint(data.get("retencionSII", 0), 0),
                _safe_nonneg_bigint(data.get("montoBruto", 0), 0),
                tipo_documento,
                tipo_retencion,
                str(data.get("pdfBase64", existing["pdf_base64"] if existing else "")),
                doc_enviado,
                doc_canal,
                doc_fecha,
                created_at,
                now,
            ),
        )
        self._clear_tombstone_tx(conn, user_id, "payment", pay_id)
        self._touch_account_activity_tx(conn, user_id, now)
        saved = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, pay_id))
        assert saved is not None
        return self._row_to_payment(saved)

    def upsert_payment(self, user_id: str, data: dict[str, Any], payment_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            return self._upsert_payment_tx(conn, user_id, data, payment_id, now)

    def mark_payment_document_sent(
        self,
        user_id: str,
        payment_id: str,
        canal: str,
        sent_at: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Registra que el comprobante/boleta fue enviado al paciente por un canal específico."""
        now = time.time()
        clean_canal = (canal or "").strip()[:80] or "Correo electrónico"
        clean_fecha = normalize_iso(sent_at) if sent_at else datetime.now(timezone.utc).isoformat()
        pay_id = str(payment_id or "").strip().upper()
        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, pay_id))
            if existing is None:
                return None
            prev_canal = str(existing.get("documento_enviado_canal") or "").strip()
            if prev_canal and clean_canal.lower() not in prev_canal.lower():
                merged_canal = f"{prev_canal} · {clean_canal}"[:80]
            else:
                merged_canal = clean_canal
            self._exec(
                conn,
                """
                UPDATE web_payments
                SET documento_enviado = 1,
                    documento_enviado_canal = ?,
                    documento_enviado_fecha = ?,
                    updated_at = ?
                WHERE user_id = ? AND id = ?
                """,
                (merged_canal, clean_fecha, now, user_id, pay_id),
            )
            saved = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, pay_id))
            return self._row_to_payment(saved) if saved else None

    def delete_payment(self, user_id: str, payment_id: str) -> bool:
        now = time.time()
        with self._tx() as conn:
            return self._delete_entity_tx(
                conn,
                user_id=user_id,
                table="web_payments",
                entity_type="payment",
                entity_id=payment_id,
                deleted_at=now,
            )

    def get_patient(self, user_id: str, patient_id: str) -> Optional[dict[str, Any]]:
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, patient_id))
            return self._row_to_patient(row) if row else None

    def get_appointment(self, user_id: str, appointment_id: str) -> Optional[dict[str, Any]]:
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, appointment_id))
            return self._row_to_appointment(row) if row else None

    # --- Portabilidad JSON y Sincronización Bidireccional (iOS <-> Web) ---
    def export_ios_backup(self, user_id: str) -> dict[str, Any]:
        prof_bundle = self.get_profile(user_id)
        patients = self.list_patients(user_id)
        appts = self.list_appointments(user_id)
        blocks = self.list_blocks(user_id)
        payments = []
        for p in self.list_payments(user_id):
            clean = dict(p)
            clean.pop("tienePdfGuardado", None)
            payments.append(clean)
        return {
            "schemaVersion": 1,
            "app": "Sincronía",
            "exportedAt": _now_iso(),
            "notaSeguridad": "Este archivo no incluye la Clave Tributaria SII por seguridad.",
            "profesional": prof_bundle["profesional"],
            "glosasBoleta": prof_bundle["glosasBoleta"],
            "plantillasMensajes": prof_bundle["plantillasMensajes"],
            "pacientes": patients,
            "citas": appts,
            "bloqueos": blocks,
            "pagos": payments,
        }

    def import_ios_backup(self, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        # Completa campos vacíos del perfil y añade registros sin duplicar IDs
        prof_bundle = self.get_profile(user_id)
        cur_prof = prof_bundle["profesional"]
        incoming_prof = payload.get("profesional") or {}
        perfil_updates: dict[str, Any] = {}
        config_actualizada = False
        for k, current_val in cur_prof.items():
            inc_val = str(incoming_prof.get(k) or "").strip()
            if not str(current_val).strip() and inc_val:
                perfil_updates[k] = inc_val
                config_actualizada = True

        incoming_glosas = payload.get("glosasBoleta") or {}
        glosas_updates: dict[str, Any] = {}
        if not prof_bundle["glosasBoleta"].get("prestacionPersonalizada") and incoming_glosas.get("prestacionPersonalizada"):
            glosas_updates["prestacionPersonalizada"] = str(incoming_glosas["prestacionPersonalizada"])
            config_actualizada = True

        if perfil_updates or glosas_updates:
            self.update_profile(user_id, profesional=perfil_updates or None, glosas_boleta=glosas_updates or None)

        existing_p = {p["id"] for p in self.list_patients(user_id)}
        existing_c = {c["id"] for c in self.list_appointments(user_id)}
        existing_b = {b["id"] for b in self.list_blocks(user_id)}
        existing_pag = {p["id"] for p in self.list_payments(user_id)}

        p_new = c_new = b_new = pag_new = 0
        for item in payload.get("pacientes") or []:
            pid = str(item.get("id") or "").upper()
            if pid and pid not in existing_p:
                self.upsert_patient(user_id, item, patient_id=pid)
                existing_p.add(pid)
                p_new += 1

        for item in payload.get("citas") or []:
            cid = str(item.get("id") or "").upper()
            if cid and cid not in existing_c:
                self.upsert_appointment(user_id, item, appointment_id=cid)
                existing_c.add(cid)
                c_new += 1

        for item in payload.get("bloqueos") or []:
            bid = str(item.get("id") or "").upper()
            if bid and bid not in existing_b:
                self.upsert_block(user_id, item, block_id=bid)
                existing_b.add(bid)
                b_new += 1

        for item in payload.get("pagos") or []:
            pay_id = str(item.get("id") or "").upper()
            if pay_id and pay_id not in existing_pag:
                self.upsert_payment(user_id, item, payment_id=pay_id)
                existing_pag.add(pay_id)
                pag_new += 1

        return {
            "pacientesNuevos": p_new,
            "citasNuevas": c_new,
            "bloqueosNuevos": b_new,
            "pagosNuevos": pag_new,
            "configuracionActualizada": config_actualizada,
            "mensajeResumen": (
                f"Importación completada sin duplicados: {p_new} paciente(s), {c_new} cita(s) y {pag_new} cobro(s) añadidos."
                + (" También se completaron campos vacíos de tu perfil profesional." if config_actualizada else "")
            ),
        }

    def _sync_collection_tx(
        self,
        *,
        conn: Any,
        user_id: str,
        entity_type: str,
        table: str,
        incoming_upserts: list[dict[str, Any]],
        incoming_deletions: list[dict[str, Any]],
        tombstones: dict[str, float],
        is_initial: bool,
        now: float,
        upsert_fn: Any,
        protect_existing: Any = None,
    ) -> dict[str, dict[str, Any]]:
        rows = self._fetchall(conn, f"SELECT * FROM {table} WHERE user_id = ?", (user_id,))
        by_id: dict[str, dict[str, Any]] = {str(r["id"]).upper(): r for r in rows}

        # 1. Aplicar eliminaciones reportadas por el cliente si son más recientes que el servidor
        for del_entry in incoming_deletions:
            eid = str(del_entry.get("id") or "").strip().upper()
            if not eid:
                continue
            try:
                del_ts = min(float(del_entry.get("deletedAt") or now), now + 30.0)
            except (TypeError, ValueError):
                del_ts = now
            existing = by_id.get(eid)
            if existing is None or del_ts >= float(existing["updated_at"]) - 1.0:
                self._delete_entity_tx(
                    conn,
                    user_id=user_id,
                    table=table,
                    entity_type=entity_type,
                    entity_id=eid,
                    deleted_at=del_ts,
                )
                by_id.pop(eid, None)
                prev_t = tombstones.get(eid)
                if prev_t is None or del_ts > prev_t:
                    tombstones[eid] = del_ts

        # 2. Aplicar altas/actualizaciones del cliente según timestamp y tombstones
        for item in incoming_upserts:
            eid = str(item.get("id") or "").strip().upper()
            if not eid:
                continue
            try:
                raw_ts = item.get("updatedAt")
                item_ts = min(float(raw_ts), now + 30.0) if raw_ts is not None else now
            except (TypeError, ValueError):
                item_ts = now

            tomb_ts = tombstones.get(eid)
            if tomb_ts is not None and tomb_ts >= item_ts:
                continue

            existing = by_id.get(eid)
            if existing is not None:
                if protect_existing is not None and protect_existing(existing, item, is_initial):
                    continue
                if item_ts <= float(existing["updated_at"]) + 0.001:
                    continue

            upsert_fn(conn, user_id, item, eid, item_ts, existing=existing)
            tombstones.pop(eid, None)

        refreshed = self._fetchall(conn, f"SELECT * FROM {table} WHERE user_id = ?", (user_id,))
        return {str(r["id"]).upper(): r for r in refreshed}

    def sync_workspace(
        self,
        user_id: str,
        payload: dict[str, Any],
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Sincronización bidireccional (iOS <-> Web) con timestamps y tombstones de borrado."""
        now = now_ts if now_ts is not None else time.time()
        last_sync_raw = payload.get("lastSyncAt")
        last_sync_at = float(last_sync_raw) if last_sync_raw else 0.0
        is_initial = bool(payload.get("isInitialSync")) or last_sync_at <= 0.0

        with self._tx() as conn:
            # --- Perfil, glosas y plantillas ---
            prof_row = self._ensure_profile_row(conn, user_id, now=now)
            cur_prof = {**DEFAULT_PERFIL_PROFESIONAL, **json.loads(prof_row["profile_json"])}
            cur_glosas = {**DEFAULT_GLOSAS_BOLETA, **json.loads(prof_row["glosas_json"])}
            cur_tpls = {**DEFAULT_PLANTILLAS_MENSAJES, **json.loads(prof_row["plantillas_json"])}
            srv_prof_ts = float(prof_row["updated_at"])

            incoming_bundle = payload.get("profile") or {}
            inc_prof = incoming_bundle.get("profesional") or {}
            inc_glosas = incoming_bundle.get("glosasBoleta") or {}
            inc_tpls = incoming_bundle.get("plantillasMensajes") or {}
            profile_changed = bool(payload.get("profileChanged", True)) and bool(incoming_bundle)
            try:
                raw_p_ts = incoming_bundle.get("updatedAt")
                client_prof_ts = min(float(raw_p_ts), now + 30.0) if raw_p_ts is not None else now
            except (TypeError, ValueError):
                client_prof_ts = now

            merged_prof_changed = False
            if profile_changed:
                overwrite_prof = (not is_initial and client_prof_ts >= srv_prof_ts - 1.0) or (
                    is_initial and client_prof_ts > srv_prof_ts + 0.001
                )
                ios_initial_defaults = {
                    "nombreBanco": {"", "Banco Estado"},
                    "tipoCuenta": {"", "Cuenta Corriente"},
                    "tipoContribuyenteSII": {"", "persona_natural"},
                    "regimenBoletaSII": {"", "emisor"},
                }
                for key in DEFAULT_PERFIL_PROFESIONAL:
                    if key not in inc_prof or inc_prof[key] is None:
                        continue
                    inc_val = str(inc_prof[key]).strip()
                    cur_val = str(cur_prof.get(key, "")).strip()
                    default_vals = ios_initial_defaults.get(
                        key,
                        {str(DEFAULT_PERFIL_PROFESIONAL.get(key, "")).strip()},
                    )
                    if is_initial and inc_val in default_vals and cur_val:
                        continue
                    if (not cur_val and inc_val) or (overwrite_prof and (not is_initial or inc_val) and inc_val != cur_val):
                        cur_prof[key] = inc_val
                        merged_prof_changed = True

                for key in DEFAULT_GLOSAS_BOLETA:
                    if key not in inc_glosas or inc_glosas[key] is None:
                        continue
                    inc_v = bool(inc_glosas[key]) if key == "incluirModalidadAutomatica" else str(inc_glosas[key])
                    cur_v = cur_glosas.get(key)
                    default_v = DEFAULT_GLOSAS_BOLETA[key]
                    if is_initial and inc_v == default_v:
                        continue
                    if key == "incluirModalidadAutomatica":
                        if overwrite_prof and inc_v != cur_v:
                            cur_glosas[key] = inc_v
                            merged_prof_changed = True
                    else:
                        if (not str(cur_v).strip() and str(inc_v).strip()) or (
                            overwrite_prof and (not is_initial or str(inc_v).strip()) and inc_v != cur_v
                        ):
                            cur_glosas[key] = inc_v
                            merged_prof_changed = True

                for key, default_val in DEFAULT_PLANTILLAS_MENSAJES.items():
                    if key not in inc_tpls or inc_tpls[key] is None:
                        continue
                    inc_txt = str(inc_tpls[key])
                    cur_txt = str(cur_tpls.get(key, ""))
                    if is_initial and inc_txt == default_val:
                        continue
                    if (cur_txt == default_val and inc_txt != default_val and inc_txt.strip()) or (
                        overwrite_prof and inc_txt.strip() and inc_txt != cur_txt
                    ):
                        cur_tpls[key] = inc_txt
                        merged_prof_changed = True

            if merged_prof_changed:
                new_prof_ts = max(srv_prof_ts, min(client_prof_ts, now)) if not is_initial else now
                rut_sii = cur_prof.get("rutSII", "")
                self._exec(
                    conn,
                    """
                    UPDATE web_profiles
                    SET rut_sii = ?, profile_json = ?, glosas_json = ?, plantillas_json = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (rut_sii, json.dumps(cur_prof), json.dumps(cur_glosas), json.dumps(cur_tpls), new_prof_ts, user_id),
                )
                srv_prof_ts = new_prof_ts

            rut_actual = str(cur_prof.get("rutSII") or "").strip()
            if rut_actual:
                self._reconcile_rut_trial_and_promo_tx(conn, user_id=user_id, rut_sii=rut_actual, now=now)

            # --- Tombstones existentes en el servidor ---
            tomb_rows = self._fetchall(conn, "SELECT * FROM web_sync_tombstones WHERE user_id = ?", (user_id,))
            tombs: dict[str, dict[str, float]] = {"patient": {}, "appointment": {}, "block": {}, "payment": {}}
            for tr in tomb_rows:
                et = str(tr["entity_type"])
                if et in tombs:
                    tombs[et][str(tr["entity_id"]).upper()] = float(tr["deleted_at"])

            deletions_in = payload.get("deletions") or {}

            patients_rows = self._sync_collection_tx(
                conn=conn,
                user_id=user_id,
                entity_type="patient",
                table="web_patients",
                incoming_upserts=list(payload.get("patients") or []),
                incoming_deletions=list(deletions_in.get("patients") or []),
                tombstones=tombs["patient"],
                is_initial=is_initial,
                now=now,
                upsert_fn=self._upsert_patient_tx,
            )

            appts_rows = self._sync_collection_tx(
                conn=conn,
                user_id=user_id,
                entity_type="appointment",
                table="web_appointments",
                incoming_upserts=list(payload.get("appointments") or []),
                incoming_deletions=list(deletions_in.get("appointments") or []),
                tombstones=tombs["appointment"],
                is_initial=is_initial,
                now=now,
                upsert_fn=self._upsert_appointment_tx,
            )

            blocks_rows = self._sync_collection_tx(
                conn=conn,
                user_id=user_id,
                entity_type="block",
                table="web_agenda_blocks",
                incoming_upserts=list(payload.get("blocks") or []),
                incoming_deletions=list(deletions_in.get("blocks") or []),
                tombstones=tombs["block"],
                is_initial=is_initial,
                now=now,
                upsert_fn=self._upsert_block_tx,
            )

            def _protect_emitted_payment(existing: dict[str, Any], incoming: dict[str, Any], initial_flag: bool) -> bool:
                return bool(initial_flag and int(existing.get("boleta_emitida") or 0) == 1 and not bool(incoming.get("boletaEmitida")))

            payments_rows = self._sync_collection_tx(
                conn=conn,
                user_id=user_id,
                entity_type="payment",
                table="web_payments",
                incoming_upserts=list(payload.get("payments") or []),
                incoming_deletions=list(deletions_in.get("payments") or []),
                tombstones=tombs["payment"],
                is_initial=is_initial,
                now=now,
                upsert_fn=self._upsert_payment_tx,
                protect_existing=_protect_emitted_payment,
            )

            def _serialize_tombstones(map_ids: dict[str, float]) -> list[dict[str, Any]]:
                out = []
                for eid, dts in map_ids.items():
                    if last_sync_at <= 0.0 or dts >= last_sync_at - 5.0:
                        out.append({"id": eid, "deletedAt": dts})
                return out

            patients_out = sorted([self._row_to_patient(r) for r in patients_rows.values()], key=lambda x: x["nombre"].lower())
            appts_out = sorted([self._row_to_appointment(r) for r in appts_rows.values()], key=lambda x: x["fecha"], reverse=True)
            blocks_out = sorted([self._row_to_block(r) for r in blocks_rows.values()], key=lambda x: x["fechaInicio"], reverse=True)
            payments_out = sorted([self._row_to_payment(r) for r in payments_rows.values()], key=lambda x: x["fecha"], reverse=True)
            self._touch_account_activity_tx(conn, user_id, now)

            return {
                "serverTime": now,
                "profile": {
                    "profesional": cur_prof,
                    "glosasBoleta": cur_glosas,
                    "plantillasMensajes": cur_tpls,
                    "updatedAt": srv_prof_ts,
                },
                "patients": patients_out,
                "appointments": appts_out,
                "blocks": blocks_out,
                "payments": payments_out,
                "deletions": {
                    "patients": _serialize_tombstones(tombs["patient"]),
                    "appointments": _serialize_tombstones(tombs["appointment"]),
                    "blocks": _serialize_tombstones(tombs["block"]),
                    "payments": _serialize_tombstones(tombs["payment"]),
                },
            }

    # --- Códigos promocionales Web ---
    def _serialize_promo(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "code": str(row["code"]),
            "days": int(row["days"]),
            "maxUses": int(row["max_uses"]) if row.get("max_uses") is not None else None,
            "usesCount": int(row["uses_count"]),
            "expiresAt": float(row["expires_at"]) if row.get("expires_at") is not None else None,
            "active": bool(row["active"]),
            "note": str(row.get("note") or ""),
            "createdAt": float(row["created_at"]),
            "updatedAt": float(row["updated_at"]),
        }

    def upsert_promo_code(
        self,
        *,
        code: str,
        days: int = 30,
        max_uses: Optional[int] = None,
        expires_at: Optional[float] = None,
        active: bool = True,
        note: str = "",
        seed_only: bool = False,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        clean_code = normalize_promo_code(code)
        if days < 1 or days > 366:
            raise PromoCodeError(422, "La duración del código debe estar entre 1 y 366 días.")
        if max_uses is not None and max_uses < 1:
            raise PromoCodeError(422, "El límite máximo de canjes debe ser al menos 1.")
        now = now_ts if now_ts is not None else time.time()
        clean_note = (note or "").strip()[:200]

        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT * FROM web_promo_codes WHERE code = ?", (clean_code,))
            if existing is not None:
                if seed_only:
                    return self._serialize_promo(existing)
                self._exec(
                    conn,
                    """
                    UPDATE web_promo_codes
                    SET days = ?, max_uses = ?, expires_at = ?, active = ?, note = ?, updated_at = ?
                    WHERE code = ?
                    """,
                    (days, max_uses, expires_at, 1 if active else 0, clean_note, now, clean_code),
                )
            else:
                self._exec(
                    conn,
                    """
                    INSERT INTO web_promo_codes (
                        code, days, max_uses, uses_count, expires_at, active, note, created_at, updated_at
                    ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (clean_code, days, max_uses, expires_at, 1 if active else 0, clean_note, now, now),
                )
            row = self._fetchone(conn, "SELECT * FROM web_promo_codes WHERE code = ?", (clean_code,))
            assert row is not None
            return self._serialize_promo(row)

    def list_promo_codes(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(conn, "SELECT * FROM web_promo_codes ORDER BY created_at DESC")
            return [self._serialize_promo(r) for r in rows]

    def set_promo_code_active(self, code: str, active: bool, now_ts: Optional[float] = None) -> bool:
        clean_code = normalize_promo_code(code)
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            cur = self._exec(
                conn,
                "UPDATE web_promo_codes SET active = ?, updated_at = ? WHERE code = ?",
                (1 if active else 0, now, clean_code),
            )
            return getattr(cur, "rowcount", 0) > 0

    def sync_seed_promo_codes(self, raw_seed: str, now_ts: Optional[float] = None) -> int:
        """Crea de forma idempotente códigos definidos en PROMO_CODES_SEED (formato CODIGO[:DIAS[:MAX_USOS[:VIGENCIA_DIAS]]])."""
        text = (raw_seed or "").strip()
        if not text:
            return 0
        now = now_ts if now_ts is not None else time.time()
        synced = 0
        for raw_token in re.split(r"[,;\n]+", text):
            entry = raw_token.strip()
            if not entry:
                continue
            parts = [p.strip() for p in entry.split(":")]
            try:
                clean_code = normalize_promo_code(parts[0])
                days = int(parts[1]) if len(parts) >= 2 and parts[1] else 30
                max_uses = int(parts[2]) if len(parts) >= 3 and parts[2] else None
                expires_days = int(parts[3]) if len(parts) >= 4 and parts[3] else None
                expires_at = (now + expires_days * 86400) if expires_days else None
                self.upsert_promo_code(
                    code=clean_code,
                    days=days,
                    max_uses=max_uses,
                    expires_at=expires_at,
                    active=True,
                    note="seed",
                    seed_only=True,
                    now_ts=now,
                )
                synced += 1
            except (ValueError, PromoCodeError):
                continue
        return synced

    def redeem_promo_code(
        self,
        *,
        user_id: str,
        code: str,
        now_ts: Optional[float] = None,
    ) -> tuple[WebAccountRecord, dict[str, Any]]:
        clean_code = normalize_promo_code(code)
        now = now_ts if now_ts is not None else time.time()

        with self._tx() as conn:
            acc_row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            if not acc_row:
                raise PromoCodeError(404, "Cuenta no encontrada.")
            account = self._row_to_account(acc_row, now)
            if account.is_pro_active(now):
                raise PromoCodeError(409, "Tu cuenta ya tiene Sincronía PRO activo.")

            promo = self._fetchone(conn, "SELECT * FROM web_promo_codes WHERE code = ?", (clean_code,))
            if not promo:
                raise PromoCodeError(404, "Código promocional no encontrado. Verifica que esté bien escrito.")
            if int(promo["active"]) != 1:
                raise PromoCodeError(410, "Este código promocional ya no se encuentra activo.")
            if promo.get("expires_at") is not None and float(promo["expires_at"]) <= now:
                raise PromoCodeError(410, "Este código promocional ha expirado.")

            already = self._fetchone(
                conn,
                "SELECT code FROM web_promo_redemptions WHERE code = ? AND user_id = ?",
                (clean_code, user_id),
            )
            if already is not None:
                raise PromoCodeError(409, "Ya canjeaste este código promocional en tu cuenta.")

            cur = self._exec(
                conn,
                """
                UPDATE web_promo_codes
                SET uses_count = uses_count + 1, updated_at = ?
                WHERE code = ? AND active = 1 AND (max_uses IS NULL OR uses_count < max_uses)
                """,
                (now, clean_code),
            )
            if getattr(cur, "rowcount", 0) <= 0:
                raise PromoCodeError(409, "Este código promocional alcanzó su límite máximo de canjes.")

            days = int(promo["days"])
            granted_until = now + days * 86400
            self._exec(
                conn,
                """
                INSERT INTO web_promo_redemptions (code, user_id, redeemed_at, granted_until)
                VALUES (?, ?, ?, ?)
                """,
                (clean_code, user_id, now, granted_until),
            )
            self._exec(
                conn,
                """
                UPDATE web_accounts
                SET plan = 'pro', plan_product_id = ?, plan_source = 'promo', plan_expires_at = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (f"promo:{clean_code}", granted_until, now, user_id),
            )
            updated_row = self._fetchone(conn, "SELECT * FROM web_accounts WHERE user_id = ?", (user_id,))
            assert updated_row is not None
            return self._row_to_account(updated_row, now), {
                "code": clean_code,
                "days": days,
                "expiresAt": granted_until,
            }

    # --- Sincronización de Calendarios (ICS / Google Calendar) ---
    def _row_to_calendar_settings(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            busy_ids = json.loads(row.get("google_busy_calendars_json") or "[]")
            if not isinstance(busy_ids, list):
                busy_ids = []
        except ValueError:
            busy_ids = []
        privacy = str(row.get("privacy_mode") or "detailed").strip().lower()
        if privacy not in {"detailed", "initials", "private"}:
            privacy = "detailed"
        return {
            "userId": str(row["user_id"]),
            "feedToken": str(row["feed_token"]),
            "feedEnabled": bool(row.get("feed_enabled", 1)),
            "privacyMode": privacy,
            "includeBlocks": bool(row.get("include_blocks", 1)),
            "googleConnected": bool(row.get("google_connected", 0)),
            "googleEmail": str(row.get("google_email") or ""),
            "googleCalendarId": str(row.get("google_calendar_id") or ""),
            "googleCalendarName": str(row.get("google_calendar_name") or ""),
            "googleTwoWay": bool(row.get("google_two_way", 1)),
            "googleBusyCalendarIds": [str(x).strip() for x in busy_ids if str(x).strip()],
            "googleAccessTokenEnc": str(row.get("google_access_token_enc") or ""),
            "googleRefreshTokenEnc": str(row.get("google_refresh_token_enc") or ""),
            "googleTokenExpiresAt": (
                float(row["google_token_expires_at"]) if row.get("google_token_expires_at") is not None else None
            ),
            "googleLastSyncedAt": (
                float(row["google_last_synced_at"]) if row.get("google_last_synced_at") is not None else None
            ),
            "googleLastError": str(row.get("google_last_error") or ""),
            "updatedAt": float(row.get("updated_at") or time.time()),
        }

    def _ensure_calendar_settings_tx(self, conn: Any, user_id: str, now: float) -> dict[str, Any]:
        row = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE user_id = ?", (user_id,))
        if row is not None:
            return row
        token = secrets.token_urlsafe(24)
        self._exec(
            conn,
            """
            INSERT INTO web_calendar_settings (
                user_id, feed_token, feed_enabled, privacy_mode, include_blocks,
                google_connected, google_email, google_calendar_id, google_calendar_name,
                google_two_way, google_busy_calendars_json, google_access_token_enc,
                google_refresh_token_enc, google_token_expires_at, google_last_synced_at,
                google_last_error, updated_at
            ) VALUES (?, ?, 1, 'detailed', 1, 0, '', '', '', 1, '[]', '', '', NULL, NULL, '', ?)
            """,
            (user_id, token, now),
        )
        created = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE user_id = ?", (user_id,))
        assert created is not None
        return created

    def get_calendar_settings(self, user_id: str) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            row = self._ensure_calendar_settings_tx(conn, user_id, now)
            return self._row_to_calendar_settings(row)

    def get_calendar_settings_by_feed_token(self, feed_token: str) -> Optional[dict[str, Any]]:
        clean = (feed_token or "").strip()
        if not clean:
            return None
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE feed_token = ?", (clean,))
            return self._row_to_calendar_settings(row) if row else None

    def update_calendar_settings(
        self,
        user_id: str,
        *,
        feed_enabled: Optional[bool] = None,
        privacy_mode: Optional[str] = None,
        include_blocks: Optional[bool] = None,
        google_calendar_id: Optional[str] = None,
        google_calendar_name: Optional[str] = None,
        google_two_way: Optional[bool] = None,
        google_busy_calendar_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            cur = self._row_to_calendar_settings(self._ensure_calendar_settings_tx(conn, user_id, now))
            next_privacy = cur["privacyMode"]
            if privacy_mode is not None:
                cand = privacy_mode.strip().lower()
                if cand in {"detailed", "initials", "private"}:
                    next_privacy = cand
            next_busy = cur["googleBusyCalendarIds"] if google_busy_calendar_ids is None else [
                str(x).strip() for x in google_busy_calendar_ids if str(x).strip()
            ][:50]
            next_two_way = cur["googleTwoWay"] if google_two_way is None else bool(google_two_way)
            next_cal_id = cur["googleCalendarId"] if google_calendar_id is None else google_calendar_id.strip()
            next_cal_name = cur["googleCalendarName"] if google_calendar_name is None else google_calendar_name.strip()
            self._exec(
                conn,
                """
                UPDATE web_calendar_settings
                SET feed_enabled = ?,
                    privacy_mode = ?,
                    include_blocks = ?,
                    google_calendar_id = ?,
                    google_calendar_name = ?,
                    google_two_way = ?,
                    google_busy_calendars_json = ?,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (
                    1 if (cur["feedEnabled"] if feed_enabled is None else bool(feed_enabled)) else 0,
                    next_privacy,
                    1 if (cur["includeBlocks"] if include_blocks is None else bool(include_blocks)) else 0,
                    next_cal_id,
                    next_cal_name,
                    1 if next_two_way else 0,
                    json.dumps(next_busy, ensure_ascii=False),
                    now,
                    user_id,
                ),
            )
            if google_two_way is False:
                self._exec(
                    conn,
                    "DELETE FROM web_external_calendar_events WHERE user_id = ? AND source = 'google'",
                    (user_id,),
                )
            updated = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE user_id = ?", (user_id,))
            assert updated is not None
            return self._row_to_calendar_settings(updated)

    def rotate_calendar_feed_token(self, user_id: str) -> dict[str, Any]:
        now = time.time()
        new_token = secrets.token_urlsafe(24)
        with self._tx() as conn:
            self._ensure_calendar_settings_tx(conn, user_id, now)
            self._exec(
                conn,
                "UPDATE web_calendar_settings SET feed_token = ?, updated_at = ? WHERE user_id = ?",
                (new_token, now, user_id),
            )
            row = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE user_id = ?", (user_id,))
            assert row is not None
            return self._row_to_calendar_settings(row)

    def save_google_calendar_connection(
        self,
        user_id: str,
        *,
        google_email: str,
        google_calendar_id: str,
        google_calendar_name: str,
        access_token_enc: str,
        refresh_token_enc: str,
        token_expires_at: Optional[float],
        busy_calendar_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            cur = self._row_to_calendar_settings(self._ensure_calendar_settings_tx(conn, user_id, now))
            effective_refresh = refresh_token_enc or cur["googleRefreshTokenEnc"]
            effective_busy = busy_calendar_ids if busy_calendar_ids is not None else cur["googleBusyCalendarIds"]
            self._exec(
                conn,
                """
                UPDATE web_calendar_settings
                SET google_connected = 1,
                    google_email = ?,
                    google_calendar_id = ?,
                    google_calendar_name = ?,
                    google_busy_calendars_json = ?,
                    google_access_token_enc = ?,
                    google_refresh_token_enc = ?,
                    google_token_expires_at = ?,
                    google_last_error = '',
                    updated_at = ?
                WHERE user_id = ?
                """,
                (
                    google_email.strip(),
                    google_calendar_id.strip(),
                    google_calendar_name.strip(),
                    json.dumps(effective_busy, ensure_ascii=False),
                    access_token_enc,
                    effective_refresh,
                    token_expires_at,
                    now,
                    user_id,
                ),
            )
            row = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE user_id = ?", (user_id,))
            assert row is not None
            return self._row_to_calendar_settings(row)

    def update_google_calendar_tokens(
        self,
        user_id: str,
        *,
        access_token_enc: str,
        token_expires_at: Optional[float],
        refresh_token_enc: Optional[str] = None,
    ) -> None:
        now = time.time()
        with self._tx() as conn:
            if refresh_token_enc:
                self._exec(
                    conn,
                    """
                    UPDATE web_calendar_settings
                    SET google_access_token_enc = ?, google_refresh_token_enc = ?, google_token_expires_at = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (access_token_enc, refresh_token_enc, token_expires_at, now, user_id),
                )
            else:
                self._exec(
                    conn,
                    """
                    UPDATE web_calendar_settings
                    SET google_access_token_enc = ?, google_token_expires_at = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (access_token_enc, token_expires_at, now, user_id),
                )

    def record_google_sync_result(self, user_id: str, *, ok: bool, error: str = "") -> None:
        now = time.time()
        with self._tx() as conn:
            if ok:
                self._exec(
                    conn,
                    "UPDATE web_calendar_settings SET google_last_synced_at = ?, google_last_error = '', updated_at = ? WHERE user_id = ?",
                    (now, now, user_id),
                )
            else:
                self._exec(
                    conn,
                    "UPDATE web_calendar_settings SET google_last_error = ?, updated_at = ? WHERE user_id = ?",
                    (error.strip()[:400], now, user_id),
                )

    def clear_google_calendar_connection(self, user_id: str) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            self._ensure_calendar_settings_tx(conn, user_id, now)
            self._exec(
                conn,
                """
                UPDATE web_calendar_settings
                SET google_connected = 0,
                    google_email = '',
                    google_calendar_id = '',
                    google_calendar_name = '',
                    google_busy_calendars_json = '[]',
                    google_access_token_enc = '',
                    google_refresh_token_enc = '',
                    google_token_expires_at = NULL,
                    google_last_synced_at = NULL,
                    google_last_error = '',
                    updated_at = ?
                WHERE user_id = ?
                """,
                (now, user_id),
            )
            self._exec(
                conn,
                "DELETE FROM web_calendar_event_links WHERE user_id = ? AND provider = 'google'",
                (user_id,),
            )
            self._exec(
                conn,
                "DELETE FROM web_external_calendar_events WHERE user_id = ? AND source = 'google'",
                (user_id,),
            )
            row = self._fetchone(conn, "SELECT * FROM web_calendar_settings WHERE user_id = ?", (user_id,))
            assert row is not None
            return self._row_to_calendar_settings(row)

    def list_calendar_event_links(self, user_id: str, provider: str = "google") -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_calendar_event_links WHERE user_id = ? AND provider = ?",
                (user_id, provider),
            )
            return [
                {
                    "entityType": str(r["entity_type"]),
                    "entityId": str(r["entity_id"]),
                    "calendarId": str(r["calendar_id"]),
                    "externalEventId": str(r["external_event_id"]),
                    "syncHash": str(r.get("sync_hash") or ""),
                    "updatedAt": float(r["updated_at"]),
                }
                for r in rows
            ]

    def upsert_calendar_event_link(
        self,
        user_id: str,
        provider: str,
        entity_type: str,
        entity_id: str,
        calendar_id: str,
        external_event_id: str,
        sync_hash: str,
    ) -> None:
        now = time.time()
        eid = entity_id.upper()
        with self._tx() as conn:
            self._exec(
                conn,
                """
                INSERT INTO web_calendar_event_links (
                    user_id, provider, entity_type, entity_id, calendar_id, external_event_id, sync_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, provider, entity_type, entity_id) DO UPDATE SET
                    calendar_id = excluded.calendar_id,
                    external_event_id = excluded.external_event_id,
                    sync_hash = excluded.sync_hash,
                    updated_at = excluded.updated_at
                """,
                (user_id, provider, entity_type, eid, calendar_id, external_event_id, sync_hash, now),
            )

    def delete_calendar_event_link(self, user_id: str, provider: str, entity_type: str, entity_id: str) -> None:
        with self._tx() as conn:
            self._exec(
                conn,
                "DELETE FROM web_calendar_event_links WHERE user_id = ? AND provider = ? AND entity_type = ? AND entity_id = ?",
                (user_id, provider, entity_type, entity_id.upper()),
            )

    def replace_external_calendar_events(self, user_id: str, source: str, events: list[dict[str, Any]]) -> None:
        now = time.time()
        with self._tx() as conn:
            self._exec(
                conn,
                "DELETE FROM web_external_calendar_events WHERE user_id = ? AND source = ?",
                (user_id, source),
            )
            for ev in events[:500]:
                ext_id = str(ev.get("externalId") or "").strip()
                if not ext_id:
                    continue
                self._exec(
                    conn,
                    """
                    INSERT INTO web_external_calendar_events (
                        user_id, source, external_id, calendar_id, calendar_name, title,
                        start_iso, end_iso, all_day, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        source,
                        ext_id,
                        str(ev.get("calendarId") or "").strip(),
                        str(ev.get("calendarName") or "").strip(),
                        str(ev.get("title") or "Ocupado").strip()[:200],
                        str(ev.get("start") or ""),
                        str(ev.get("end") or ""),
                        1 if ev.get("allDay") else 0,
                        now,
                    ),
                )

    def _list_external_calendar_events_tx(
        self,
        conn: Any,
        user_id: str,
        source: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        if source:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_external_calendar_events WHERE user_id = ? AND source = ? ORDER BY start_iso ASC",
                (user_id, source),
            )
        else:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_external_calendar_events WHERE user_id = ? ORDER BY start_iso ASC",
                (user_id,),
            )
        return [
            {
                "id": f"{r['source']}:{r['external_id']}",
                "externalId": str(r["external_id"]),
                "source": str(r["source"]),
                "calendarId": str(r.get("calendar_id") or ""),
                "calendarName": str(r.get("calendar_name") or ""),
                "title": str(r.get("title") or "Ocupado"),
                "start": str(r["start_iso"]),
                "end": str(r["end_iso"]),
                "allDay": bool(r.get("all_day", 0)),
            }
            for r in rows
        ]

    def list_external_calendar_events(self, user_id: str, source: Optional[str] = None) -> list[dict[str, Any]]:
        with self._tx() as conn:
            return self._list_external_calendar_events_tx(conn, user_id, source)

    @staticmethod
    def _empty_account_segment() -> dict[str, Any]:
        return {
            "total": 0,
            "nuevas_hoy": 0,
            "nuevas_24h": 0,
            "nuevas_7d": 0,
            "activas_hoy": 0,
            "activas_24h": 0,
            "activas_7d": 0,
            "con_rut_sii": 0,
            "con_datos_sincronizados": 0,
            "booking_habilitados": 0,
            "google_calendar_conectados": 0,
            "google_calendar_con_error": 0,
            "metodos_acceso": {"google": 0, "password": 0, "solo_otp": 0},
            "planes": {
                "pro_activas": 0,
                "pro_pagadas": 0,
                "pro_trial": 0,
                "pro_promo": 0,
                "pro_expiradas": 0,
                "free": 0,
                "pro_por_origen": {
                    "apple_iap": 0,
                    "mercadopago": 0,
                    "google_play": 0,
                    "trial": 0,
                    "promo": 0,
                    "review_demo": 0,
                },
            },
            "por_utm_source": {},
            "por_utm_campaign": {},
        }

    @staticmethod
    def _accumulate_account_segment(
        seg: dict[str, Any],
        *,
        created_at: float,
        last_activity_at: float,
        start_today: float,
        last_24h: float,
        last_7d: float,
        has_google: bool,
        has_password: bool,
        has_rut: bool,
        has_data: bool,
        booking_enabled: bool,
        google_connected: bool,
        google_has_error: bool,
        raw_plan: str,
        is_pro: bool,
        plan_source: str,
        utm_src: str,
        utm_cmp: str,
    ) -> None:
        seg["total"] += 1
        if created_at >= start_today:
            seg["nuevas_hoy"] += 1
        if created_at >= last_24h:
            seg["nuevas_24h"] += 1
        if created_at >= last_7d:
            seg["nuevas_7d"] += 1
        if last_activity_at >= start_today:
            seg["activas_hoy"] += 1
        if last_activity_at >= last_24h:
            seg["activas_24h"] += 1
        if last_activity_at >= last_7d:
            seg["activas_7d"] += 1
        if has_rut:
            seg["con_rut_sii"] += 1
        if has_data:
            seg["con_datos_sincronizados"] += 1
        if booking_enabled:
            seg["booking_habilitados"] += 1
        if google_connected:
            seg["google_calendar_conectados"] += 1
            if google_has_error:
                seg["google_calendar_con_error"] += 1

        met = seg["metodos_acceso"]
        if has_google:
            met["google"] += 1
        if has_password:
            met["password"] += 1
        if not has_google and not has_password:
            met["solo_otp"] += 1

        planes = seg["planes"]
        orig = planes["pro_por_origen"]
        if is_pro:
            planes["pro_activas"] += 1
            orig[plan_source] = orig.get(plan_source, 0) + 1
            if plan_source in ("apple_iap", "mercadopago", "google_play"):
                planes["pro_pagadas"] += 1
            elif plan_source == "trial":
                planes["pro_trial"] += 1
            elif plan_source == "promo":
                planes["pro_promo"] += 1
        else:
            if raw_plan == "pro":
                planes["pro_expiradas"] += 1
            planes["free"] += 1

        utm_map = seg["por_utm_source"]
        utm_map[utm_src] = utm_map.get(utm_src, 0) + 1
        if utm_cmp:
            cmp_map = seg["por_utm_campaign"]
            cmp_map[utm_cmp] = cmp_map.get(utm_cmp, 0) + 1

    def get_admin_metrics(self, now_ts: Optional[float] = None, recent_limit: int = 30) -> dict[str, Any]:
        """Retorna métricas agregadas y enmascaradas de Cuenta Sincronía y datos sincronizados."""
        now = now_ts if now_ts is not None else time.time()
        limit = max(1, min(int(recent_limit), 200))
        start_today = inicio_dia_chile(now)
        last_24h = now - 86400
        last_7d = now - (7 * 86400)

        with self._tx() as conn:
            acc_rows = self._fetchall(
                conn,
                """
                SELECT user_id, email, password_hash, google_sub,
                       plan, plan_product_id, plan_source, plan_expires_at,
                       mp_preapproval_id, play_purchase_token, apple_original_tx_id,
                       utm_source, utm_medium, utm_campaign, utm_content, utm_term,
                       created_at, updated_at
                FROM web_accounts
                ORDER BY updated_at DESC
                """,
            )
            profile_rows = self._fetchall(
                conn,
                "SELECT user_id, rut_sii, updated_at FROM web_profiles",
            )
            patient_rows = self._fetchall(
                conn,
                """
                SELECT user_id,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN es_activo = 1 THEN 1 ELSE 0 END) AS active_cnt,
                       COALESCE(MAX(updated_at), 0) AS max_updated
                FROM web_patients
                GROUP BY user_id
                """,
            )
            appt_rows = self._fetchall(
                conn,
                """
                SELECT user_id,
                       COUNT(*) AS cnt,
                       COALESCE(MAX(updated_at), 0) AS max_updated
                FROM web_appointments
                GROUP BY user_id
                """,
            )
            block_rows = self._fetchall(
                conn,
                """
                SELECT user_id,
                       COUNT(*) AS cnt,
                       COALESCE(MAX(updated_at), 0) AS max_updated
                FROM web_agenda_blocks
                GROUP BY user_id
                """,
            )
            pay_rows = self._fetchall(
                conn,
                """
                SELECT user_id,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN boleta_emitida = 1 OR folio_boleta IS NOT NULL THEN 1 ELSE 0 END) AS bhe_cnt,
                       SUM(CASE WHEN COALESCE(pdf_base64, '') <> '' THEN 1 ELSE 0 END) AS pdf_cnt,
                       COALESCE(SUM(monto), 0) AS monto_total,
                       COALESCE(MAX(updated_at), 0) AS max_updated
                FROM web_payments
                GROUP BY user_id
                """,
            )
            booking_set_rows = self._fetchall(
                conn,
                "SELECT user_id, enabled, slug, updated_at FROM web_booking_settings",
            )
            public_booking_rows = self._fetchall(
                conn,
                """
                SELECT user_id,
                       COUNT(*) AS cnt
                FROM web_public_bookings
                GROUP BY user_id
                """,
            )
            cal_set_rows = self._fetchall(
                conn,
                "SELECT user_id, google_connected, google_last_error, updated_at FROM web_calendar_settings",
            )
            otp_row = self._fetchone(
                conn,
                "SELECT COUNT(*) AS cnt FROM web_auth_codes WHERE expires_at > ?",
                (now,),
            )
            promo_rows = self._fetchall(
                conn,
                "SELECT active, uses_count, expires_at FROM web_promo_codes",
            )

        child_max_updated: dict[str, float] = {}

        def _bump_child_ts(uid: str, raw_ts: Any) -> None:
            ts_val = float(raw_ts or 0)
            if ts_val > child_max_updated.get(uid, 0.0):
                child_max_updated[uid] = ts_val

        rut_por_user: dict[str, str] = {}
        perfil_uids: set[str] = set()
        for r in profile_rows:
            uid = r["user_id"]
            perfil_uids.add(uid)
            rut_por_user[uid] = (r.get("rut_sii") or "").strip()
            _bump_child_ts(uid, r.get("updated_at"))

        pac_por_user: dict[str, int] = {}
        pac_activos_por_user: dict[str, int] = {}
        for r in patient_rows:
            uid = r["user_id"]
            pac_por_user[uid] = int(r["cnt"] or 0)
            pac_activos_por_user[uid] = int(r["active_cnt"] or 0)
            _bump_child_ts(uid, r.get("max_updated"))

        citas_por_user: dict[str, int] = {}
        for r in appt_rows:
            uid = r["user_id"]
            citas_por_user[uid] = int(r["cnt"] or 0)
            _bump_child_ts(uid, r.get("max_updated"))

        bloqueos_por_user: dict[str, int] = {}
        for r in block_rows:
            uid = r["user_id"]
            bloqueos_por_user[uid] = int(r["cnt"] or 0)
            _bump_child_ts(uid, r.get("max_updated"))

        pagos_por_user: dict[str, int] = {}
        bhe_por_user: dict[str, int] = {}
        pdf_por_user: dict[str, int] = {}
        monto_por_user: dict[str, int] = {}
        for r in pay_rows:
            uid = r["user_id"]
            pagos_por_user[uid] = int(r["cnt"] or 0)
            bhe_por_user[uid] = int(r["bhe_cnt"] or 0)
            pdf_por_user[uid] = int(r["pdf_cnt"] or 0)
            monto_por_user[uid] = int(r["monto_total"] or 0)
            _bump_child_ts(uid, r.get("max_updated"))

        booking_por_user: dict[str, tuple[bool, str]] = {}
        for r in booking_set_rows:
            uid = r["user_id"]
            booking_por_user[uid] = (bool(int(r.get("enabled") or 0)), str(r.get("slug") or "").strip())
            _bump_child_ts(uid, r.get("updated_at"))

        reservas_por_user: dict[str, int] = {
            r["user_id"]: int(r["cnt"] or 0)
            for r in public_booking_rows
        }

        cal_por_user: dict[str, tuple[bool, str]] = {}
        for r in cal_set_rows:
            uid = r["user_id"]
            cal_por_user[uid] = (
                bool(int(r.get("google_connected") or 0)),
                str(r.get("google_last_error") or "").strip(),
            )
            _bump_child_ts(uid, r.get("updated_at"))

        seg_global = self._empty_account_segment()
        seg_real = self._empty_account_segment()
        seg_internal = self._empty_account_segment()
        internal_uids: set[str] = set()
        account_entries: list[tuple[float, float, dict[str, Any]]] = []

        for row in acc_rows:
            uid = row["user_id"]
            created_at = float(row.get("created_at") or 0)
            updated_at = float(row.get("updated_at") or 0)
            last_seen_at = float(row.get("last_seen_at") or 0)
            last_activity_at = max(updated_at, last_seen_at, child_max_updated.get(uid, 0.0))

            has_google = bool((row.get("google_sub") or "").strip())
            has_password = bool((row.get("password_hash") or "").strip())
            raw_plan = (row.get("plan") or "free").strip().lower()
            expires_raw = row.get("plan_expires_at")
            expires_at = float(expires_raw) if expires_raw is not None else None
            is_pro = raw_plan == "pro" and (expires_at is None or expires_at > now)
            plan_source = (row.get("plan_source") or "free").strip() or "free"
            eff_plan = "pro" if is_pro else "free"

            is_internal, internal_reason = _classify_internal_account(row.get("email") or "", plan_source)
            if is_internal:
                internal_uids.add(uid)

            rut_val = rut_por_user.get(uid, "")
            has_data = uid in pac_por_user or uid in citas_por_user or uid in pagos_por_user
            booking_enabled, booking_slug = booking_por_user.get(uid, (False, ""))
            google_connected, google_error = cal_por_user.get(uid, (False, ""))

            utm_src_raw = (row.get("utm_source") or "").strip()
            utm_src = utm_src_raw.lower() or "directo"
            utm_cmp = (row.get("utm_campaign") or "").strip()

            common_kwargs = {
                "created_at": created_at,
                "last_activity_at": last_activity_at,
                "start_today": start_today,
                "last_24h": last_24h,
                "last_7d": last_7d,
                "has_google": has_google,
                "has_password": has_password,
                "has_rut": bool(rut_val),
                "has_data": has_data,
                "booking_enabled": booking_enabled,
                "google_connected": google_connected,
                "google_has_error": bool(google_error),
                "raw_plan": raw_plan,
                "is_pro": is_pro,
                "plan_source": plan_source,
                "utm_src": utm_src,
                "utm_cmp": utm_cmp,
            }
            self._accumulate_account_segment(seg_global, **common_kwargs)
            self._accumulate_account_segment(seg_internal if is_internal else seg_real, **common_kwargs)

            metodos = []
            if has_google:
                metodos.append("Google")
            if has_password:
                metodos.append("Clave")
            if not metodos:
                metodos.append("OTP")

            entry = {
                "user_id": uid,
                "email_mascarado": mascarar_email(row.get("email") or ""),
                "is_internal": is_internal,
                "internal_reason": internal_reason,
                "metodos_acceso": metodos,
                "plan": eff_plan,
                "plan_source": plan_source if is_pro else "free",
                "plan_product_id": (row.get("plan_product_id") or "") if is_pro else "",
                "plan_expires_at": expires_at if is_pro else None,
                "rut_configurado": bool(rut_val),
                "rut_mascarado": mascarar_rut(rut_val),
                "utm_source": utm_src_raw,
                "utm_medium": (row.get("utm_medium") or "").strip(),
                "utm_campaign": utm_cmp,
                "utm_content": (row.get("utm_content") or "").strip(),
                "pacientes_count": pac_por_user.get(uid, 0),
                "citas_count": citas_por_user.get(uid, 0),
                "pagos_count": pagos_por_user.get(uid, 0),
                "monto_clp": monto_por_user.get(uid, 0),
                "boletas_count": bhe_por_user.get(uid, 0),
                "pdfs_count": pdf_por_user.get(uid, 0),
                "booking_enabled": booking_enabled,
                "booking_slug": booking_slug if booking_enabled else "",
                "reservas_publicas_count": reservas_por_user.get(uid, 0),
                "google_connected": google_connected,
                "google_error": google_error[:120] if google_error else "",
                "created_at": created_at,
                "updated_at": updated_at,
                "last_activity_at": last_activity_at,
            }
            account_entries.append((last_activity_at, created_at, entry))

        account_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        cuentas_recientes = [item[2] for item in account_entries[:limit]]
        cuentas_reales_recientes = [item[2] for item in account_entries if not item[2]["is_internal"]][:limit]

        def _sum_counts(mapping: dict[str, int], *, real_only: bool = False) -> int:
            if not real_only:
                return sum(mapping.values())
            return sum(val for uid, val in mapping.items() if uid not in internal_uids)

        datos_global = {
            "perfiles": len(profile_rows),
            "pacientes": _sum_counts(pac_por_user),
            "pacientes_activos": _sum_counts(pac_activos_por_user),
            "citas": _sum_counts(citas_por_user),
            "bloqueos": _sum_counts(bloqueos_por_user),
            "pagos": _sum_counts(pagos_por_user),
            "monto_clp": _sum_counts(monto_por_user),
            "boletas_con_folio": _sum_counts(bhe_por_user),
            "boletas_con_pdf": _sum_counts(pdf_por_user),
            "reservas_publicas": _sum_counts(reservas_por_user),
            "booking_habilitados": seg_global["booking_habilitados"],
            "google_calendar_conectados": seg_global["google_calendar_conectados"],
        }
        datos_reales = {
            "perfiles": sum(1 for uid in perfil_uids if uid not in internal_uids),
            "pacientes": _sum_counts(pac_por_user, real_only=True),
            "pacientes_activos": _sum_counts(pac_activos_por_user, real_only=True),
            "citas": _sum_counts(citas_por_user, real_only=True),
            "bloqueos": _sum_counts(bloqueos_por_user, real_only=True),
            "pagos": _sum_counts(pagos_por_user, real_only=True),
            "monto_clp": _sum_counts(monto_por_user, real_only=True),
            "boletas_con_folio": _sum_counts(bhe_por_user, real_only=True),
            "boletas_con_pdf": _sum_counts(pdf_por_user, real_only=True),
            "reservas_publicas": _sum_counts(reservas_por_user, real_only=True),
            "booking_habilitados": seg_real["booking_habilitados"],
            "google_calendar_conectados": seg_real["google_calendar_conectados"],
        }

        promos_activos = sum(
            1
            for p in promo_rows
            if int(p.get("active") or 0) == 1
            and (p.get("expires_at") is None or float(p["expires_at"]) > now)
        )
        canjes_totales = sum(int(p.get("uses_count") or 0) for p in promo_rows)

        return {
            "cuentas_web": {
                **seg_global,
                "reales": seg_real,
                "internas_qa": seg_internal,
            },
            "datos_sincronizados": {
                **datos_global,
                "reales": datos_reales,
            },
            "otp_pendientes": int((otp_row or {}).get("cnt") or 0),
            "promos_resumen": {
                "total": len(promo_rows),
                "activos": promos_activos,
                "canjes_totales": canjes_totales,
            },
            "cuentas_recientes": cuentas_recientes,
            "cuentas_reales_recientes": cuentas_reales_recientes,
        }

    # --- Agenda Pública (Nivel 1: reservas online sin intermediación de pagos) ---
    def _lock_user_for_booking_tx(self, conn: Any, user_id: str) -> None:
        if self.is_postgres:
            self._exec(conn, "SELECT user_id FROM web_accounts WHERE user_id = ? FOR UPDATE", (user_id,))

    def _get_profile_bundle_tx(self, conn: Any, user_id: str) -> dict[str, Any]:
        row = self._ensure_profile_row(conn, user_id)
        perfil = {**DEFAULT_PERFIL_PROFESIONAL, **json.loads(row["profile_json"])}
        glosas = {**DEFAULT_GLOSAS_BOLETA, **json.loads(row["glosas_json"])}
        plantillas = {**DEFAULT_PLANTILLAS_MENSAJES, **json.loads(row["plantillas_json"])}
        return {"profesional": perfil, "glosasBoleta": glosas, "plantillasMensajes": plantillas}

    def _list_appointments_tx(self, conn: Any, user_id: str) -> list[dict[str, Any]]:
        rows = self._fetchall(
            conn,
            "SELECT * FROM web_appointments WHERE user_id = ? ORDER BY fecha DESC",
            (user_id,),
        )
        return [self._row_to_appointment(r) for r in rows]

    def _list_blocks_tx(self, conn: Any, user_id: str) -> list[dict[str, Any]]:
        rows = self._fetchall(
            conn,
            "SELECT * FROM web_agenda_blocks WHERE user_id = ? ORDER BY fecha_inicio ASC",
            (user_id,),
        )
        return [self._row_to_block(r) for r in rows]

    def _serialize_booking_settings_row(
        self,
        row: Optional[dict[str, Any]],
        user_id: str,
        profile: dict[str, Any],
        email: str,
    ) -> dict[str, Any]:
        defaults = build_default_booking_settings(user_id, profile, email)
        if row is None:
            return defaults

        def _load_json(raw_val: Any, fallback: Any) -> Any:
            try:
                parsed = json.loads(str(raw_val or ""))
                return parsed if isinstance(parsed, type(fallback)) else fallback
            except ValueError:
                return fallback

        modalities = [m for m in _load_json(row.get("modalities_json"), []) if m in ("Online", "Presencial")]
        services = _load_json(row.get("services_json"), [])
        schedule = _load_json(row.get("weekly_schedule_json"), {})
        return {
            "enabled": bool(row.get("enabled", 0)),
            "slug": str(row.get("slug") or ""),
            "suggestedSlug": defaults["suggestedSlug"],
            "headline": str(row.get("headline") or "") or defaults["headline"],
            "bio": str(row.get("bio") or ""),
            "timezone": str(row.get("timezone") or defaults["timezone"]),
            "modalities": modalities or defaults["modalities"],
            "services": services or defaults["services"],
            "weeklySchedule": schedule if isinstance(schedule, dict) and schedule else defaults["weeklySchedule"],
            "bufferMinutes": int(row.get("buffer_minutes") if row.get("buffer_minutes") is not None else 10),
            "slotStepMinutes": int(row.get("slot_step_minutes") if row.get("slot_step_minutes") is not None else 30),
            "minNoticeHours": int(row.get("min_notice_hours") if row.get("min_notice_hours") is not None else 2),
            "maxAdvanceDays": int(row.get("max_advance_days") if row.get("max_advance_days") is not None else 30),
            "cancelNoticeHours": int(row.get("cancel_notice_hours") if row.get("cancel_notice_hours") is not None else 24),
            "requireRut": bool(row.get("require_rut", 1)),
            "showPrices": bool(row.get("show_prices", 1)),
            "showTransferDetails": bool(row.get("show_transfer_details", 0)),
            "showSocialLinks": bool(row.get("show_social_links", 1)),
            "notifyEmail": bool(row.get("notify_email", 1)),
            "reviewsEnabled": bool(row.get("reviews_enabled", 1)),
            "reviewsShowPublic": bool(row.get("reviews_show_public", 1)),
            "reviewsAutoEmail": bool(row.get("reviews_auto_email", 1)),
            "reviewsEmailDelayHours": int(row.get("reviews_email_delay_hours") if row.get("reviews_email_delay_hours") is not None else 2),
            "updatedAt": float(row["updated_at"]) if row.get("updated_at") is not None else None,
        }

    def get_booking_settings(self, user_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            acc = self._fetchone(conn, "SELECT email FROM web_accounts WHERE user_id = ?", (user_id,))
            email = str((acc or {}).get("email") or "")
            profile = self._get_profile_bundle_tx(conn, user_id)
            row = self._fetchone(conn, "SELECT * FROM web_booking_settings WHERE user_id = ?", (user_id,))
            return self._serialize_booking_settings_row(row, user_id, profile, email)

    def is_booking_slug_available(self, user_id: str, raw_slug: str) -> tuple[bool, str, str]:
        try:
            slug = normalize_booking_slug(raw_slug)
        except BookingError as exc:
            return False, "", exc.message
        with self._tx() as conn:
            holder = self._fetchone(
                conn,
                "SELECT user_id FROM web_booking_settings WHERE slug = ? AND user_id <> ?",
                (slug, user_id),
            )
            if holder:
                return False, slug, f"El enlace '/{slug}' ya está siendo utilizado por otro profesional."
            return True, slug, "Enlace disponible."

    def update_booking_settings(self, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            acc = self._fetchone(conn, "SELECT email FROM web_accounts WHERE user_id = ?", (user_id,))
            if not acc:
                raise BookingError(404, "Cuenta no encontrada.")
            email = str(acc.get("email") or "")
            profile = self._get_profile_bundle_tx(conn, user_id)
            existing_row = self._fetchone(conn, "SELECT * FROM web_booking_settings WHERE user_id = ?", (user_id,))
            current = self._serialize_booking_settings_row(existing_row, user_id, profile, email)
            cleaned = sanitize_booking_settings_payload(payload, profile, current=current)

            if cleaned["slug"]:
                holder = self._fetchone(
                    conn,
                    "SELECT user_id FROM web_booking_settings WHERE slug = ? AND user_id <> ?",
                    (cleaned["slug"], user_id),
                )
                if holder:
                    raise BookingError(409, f"El enlace '/{cleaned['slug']}' ya está en uso. Prueba con otra variación.")

            self._exec(
                conn,
                """
                INSERT INTO web_booking_settings (
                    user_id, enabled, slug, headline, bio, timezone, modalities_json,
                    services_json, weekly_schedule_json, buffer_minutes, slot_step_minutes,
                    min_notice_hours, max_advance_days, cancel_notice_hours,
                    require_rut, show_prices, show_transfer_details, show_social_links,
                    notify_email, reviews_enabled, reviews_show_public, reviews_auto_email,
                    reviews_email_delay_hours, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    slug = excluded.slug,
                    headline = excluded.headline,
                    bio = excluded.bio,
                    timezone = excluded.timezone,
                    modalities_json = excluded.modalities_json,
                    services_json = excluded.services_json,
                    weekly_schedule_json = excluded.weekly_schedule_json,
                    buffer_minutes = excluded.buffer_minutes,
                    slot_step_minutes = excluded.slot_step_minutes,
                    min_notice_hours = excluded.min_notice_hours,
                    max_advance_days = excluded.max_advance_days,
                    cancel_notice_hours = excluded.cancel_notice_hours,
                    require_rut = excluded.require_rut,
                    show_prices = excluded.show_prices,
                    show_transfer_details = excluded.show_transfer_details,
                    show_social_links = excluded.show_social_links,
                    notify_email = excluded.notify_email,
                    reviews_enabled = excluded.reviews_enabled,
                    reviews_show_public = excluded.reviews_show_public,
                    reviews_auto_email = excluded.reviews_auto_email,
                    reviews_email_delay_hours = excluded.reviews_email_delay_hours,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    1 if cleaned["enabled"] else 0,
                    cleaned["slug"],
                    cleaned["headline"],
                    cleaned["bio"],
                    cleaned["timezone"],
                    json.dumps(cleaned["modalities"]),
                    json.dumps(cleaned["services"]),
                    json.dumps(cleaned["weeklySchedule"]),
                    int(cleaned["bufferMinutes"]),
                    int(cleaned["slotStepMinutes"]),
                    int(cleaned["minNoticeHours"]),
                    int(cleaned["maxAdvanceDays"]),
                    int(cleaned["cancelNoticeHours"]),
                    1 if cleaned["requireRut"] else 0,
                    1 if cleaned["showPrices"] else 0,
                    1 if cleaned["showTransferDetails"] else 0,
                    1 if cleaned["showSocialLinks"] else 0,
                    1 if cleaned["notifyEmail"] else 0,
                    1 if cleaned["reviewsEnabled"] else 0,
                    1 if cleaned["reviewsShowPublic"] else 0,
                    1 if cleaned["reviewsAutoEmail"] else 0,
                    int(cleaned["reviewsEmailDelayHours"]),
                    now,
                ),
            )
            self._touch_account_activity_tx(conn, user_id, now)
            saved = self._fetchone(conn, "SELECT * FROM web_booking_settings WHERE user_id = ?", (user_id,))
            return self._serialize_booking_settings_row(saved, user_id, profile, email)

    def _row_to_public_booking(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "appointmentId": row["appointment_id"],
            "patientId": row["patient_id"],
            "serviceId": row["service_id"],
            "serviceName": row["service_name"],
            "precio": int(row["precio"]),
            "patientName": row["patient_name"],
            "patientRut": row["patient_rut"],
            "patientEmail": row["patient_email"],
            "patientPhone": row["patient_phone"],
            "notes": row["notes"],
            "status": row["status"],
            "createdAt": float(row["created_at"]),
            "updatedAt": float(row["updated_at"]),
        }

    def list_public_bookings(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 200))
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                f"SELECT * FROM web_public_bookings WHERE user_id = ? ORDER BY created_at DESC LIMIT {clamped}",
                (user_id,),
            )
            appts = {a["id"]: a for a in self._list_appointments_tx(conn, user_id)}
            items = []
            for r in rows:
                item = self._row_to_public_booking(r)
                appt = appts.get(item["appointmentId"])
                if appt:
                    item["fecha"] = appt["fecha"]
                    item["duracion"] = appt["duracion"]
                    item["modalidad"] = appt["modalidad"]
                    item["appointmentEstado"] = appt["estado"]
                items.append(item)
            return items

    def _resolve_public_slug_tx(self, conn: Any, slug: str) -> tuple[str, dict[str, Any], dict[str, Any], str]:
        try:
            clean_slug = normalize_booking_slug(slug)
        except BookingError as exc:
            raise BookingError(404, "Esta agenda pública no existe.") from exc

        row = self._fetchone(conn, "SELECT * FROM web_booking_settings WHERE slug = ?", (clean_slug,))
        if not row or not bool(row.get("enabled", 0)):
            raise BookingError(404, "Esta agenda pública no se encuentra activa o no existe.")
        user_id = str(row["user_id"])
        acc = self._fetchone(conn, "SELECT email, full_name FROM web_accounts WHERE user_id = ?", (user_id,))
        if not acc:
            raise BookingError(404, "Profesional no encontrado.")
        email = str(acc.get("email") or "")
        profile = self._get_profile_bundle_tx(conn, user_id)
        if not str(profile["profesional"].get("nombre") or "").strip():
            profile["profesional"]["nombre"] = str(acc.get("full_name") or "").strip() or "Profesional Sincronía"
        settings = self._serialize_booking_settings_row(row, user_id, profile, email)
        return user_id, settings, profile, email

    def get_public_booking_page_data(self, slug: str) -> dict[str, Any]:
        with self._tx() as conn:
            user_id, settings, profile, account_email = self._resolve_public_slug_tx(conn, slug)
            prof = profile["profesional"]
            has_bank = bool(str(prof.get("nombreBanco") or "").strip() and str(prof.get("numeroCuenta") or "").strip())
            show_social = bool(settings.get("showSocialLinks", True))
            social_links = extract_public_social_links(prof) if show_social else []
            reviews_summary, approved_reviews = self._get_public_reviews_tx(conn, user_id, settings)
            return {
                "slug": settings["slug"],
                "timezone": settings["timezone"],
                "professional": {
                    "nombre": prof.get("nombre") or "Profesional Sincronía",
                    "profesion": prof.get("profesion") or "",
                    "headline": settings["headline"] or prof.get("profesion") or "",
                    "bio": settings["bio"],
                    "fotoDataBase64": prof.get("fotoDataBase64") or "",
                    "direccionConsulta": prof.get("direccionConsulta") or "" if "Presencial" in settings["modalities"] else "",
                    "hasOnline": "Online" in settings["modalities"],
                    "hasPresencial": "Presencial" in settings["modalities"],
                    "instagram": (prof.get("instagram") or "") if show_social else "",
                    "socialLinks": social_links,
                    "hasTransferDetails": bool(settings["showTransferDetails"] and has_bank),
                },
                "modalities": settings["modalities"],
                "services": settings["services"],
                "bufferMinutes": settings["bufferMinutes"],
                "minNoticeHours": settings["minNoticeHours"],
                "maxAdvanceDays": settings["maxAdvanceDays"],
                "cancelNoticeHours": settings["cancelNoticeHours"],
                "requireRut": settings["requireRut"],
                "showPrices": settings["showPrices"],
                "showSocialLinks": show_social,
                "reviewsEnabled": bool(settings.get("reviewsEnabled", True)),
                "reviewsShowPublic": bool(settings.get("reviewsShowPublic", True)),
                "reviewsSummary": reviews_summary,
                "reviews": approved_reviews,
                "_ownerUserId": user_id,
                "_accountEmail": account_email,
            }

    def get_public_availability(
        self,
        slug: str,
        *,
        service_id: Optional[str] = None,
        modality: Optional[str] = None,
        start_date_str: Optional[str] = None,
        days: int = 7,
        now_ts: Optional[float] = None,
        exclude_appointment_id: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._tx() as conn:
            user_id, settings, _, _ = self._resolve_public_slug_tx(conn, slug)
            appts = self._list_appointments_tx(conn, user_id)
            blocks = self._list_blocks_tx(conn, user_id)
            ext_events = self._list_external_calendar_events_tx(conn, user_id)
            return compute_available_slots(
                settings,
                appts,
                blocks,
                ext_events,
                service_id=service_id,
                modality=modality,
                start_date_str=start_date_str,
                days=days,
                now_ts=now_ts,
                exclude_appointment_id=exclude_appointment_id,
            )

    def _find_or_create_patient_tx(
        self,
        conn: Any,
        user_id: str,
        *,
        nombre: str,
        rut: str,
        correo: str,
        telefono: str,
        modalidad: str,
        valor_sesion: int,
        is_minor: bool,
        guardian_name: str,
        guardian_phone: str,
        now: float,
    ) -> dict[str, Any]:
        clean_rut_norm = _norm_rut_key(rut or "")
        clean_email_norm = (correo or "").strip().lower()
        rows = self._fetchall(conn, "SELECT * FROM web_patients WHERE user_id = ?", (user_id,))

        matched: Optional[dict[str, Any]] = None
        if clean_rut_norm:
            for row in rows:
                row_rut_norm = _norm_rut_key(str(row.get("rut") or ""))
                if row_rut_norm and row_rut_norm == clean_rut_norm:
                    matched = row
                    break
        if matched is None and clean_email_norm:
            for row in rows:
                if str(row.get("correo") or "").strip().lower() == clean_email_norm:
                    matched = row
                    break

        if matched is not None:
            existing_data = self._row_to_patient(matched)
            merged = dict(existing_data)
            if not str(merged.get("rut") or "").strip() and rut:
                merged["rut"] = rut
            if not str(merged.get("correo") or "").strip() and correo:
                merged["correo"] = correo
            if not str(merged.get("telefono") or "").strip() and telefono:
                merged["telefono"] = telefono
            if is_minor:
                if not str(merged.get("adultoResponsable") or "").strip() and guardian_name:
                    merged["adultoResponsable"] = guardian_name
                if not str(merged.get("telefonoApoderado") or "").strip() and guardian_phone:
                    merged["telefonoApoderado"] = guardian_phone
            merged["esActivo"] = True
            return self._upsert_patient_tx(conn, user_id, merged, existing_data["id"], now, existing=matched)

        new_pid = str(uuid.uuid4()).upper()
        now_iso = datetime.fromtimestamp(now, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return self._upsert_patient_tx(
            conn,
            user_id,
            {
                "id": new_pid,
                "nombre": nombre,
                "rut": rut,
                "direccion": "",
                "adultoResponsable": guardian_name if is_minor else "",
                "telefono": telefono,
                "correo": correo,
                "valorSesion": max(0, int(valor_sesion or 35000)),
                "modalidad": modalidad,
                "fechaRegistro": now_iso,
                "fechaPrimeraSesion": now_iso,
                "esActivo": True,
                "esMenorDeEdad": bool(is_minor),
                "parentescoApoderado": "Apoderado" if is_minor else "Madre",
                "telefonoApoderado": guardian_phone if is_minor else "",
                "boletaAOtro": False,
                "nombreBoleta": "",
                "rutBoleta": "",
                "correoBoleta": "",
            },
            new_pid,
            now,
            existing=None,
        )

    def create_public_booking(
        self,
        slug: str,
        *,
        start_iso: str,
        service_id: Optional[str],
        modality: Optional[str],
        patient_name: str,
        patient_rut: str,
        patient_email: str,
        patient_phone: str,
        notes: str = "",
        is_minor: bool = False,
        guardian_name: str = "",
        guardian_phone: str = "",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            user_id, settings, profile, account_email = self._resolve_public_slug_tx(conn, slug)
            self._lock_user_for_booking_tx(conn, user_id)

            appts = self._list_appointments_tx(conn, user_id)
            blocks = self._list_blocks_tx(conn, user_id)
            ext_events = self._list_external_calendar_events_tx(conn, user_id)

            canonical_iso, service, final_modality = validate_slot_still_available(
                settings,
                appts,
                blocks,
                ext_events,
                start_iso=start_iso,
                service_id=service_id,
                modality=modality,
                now_ts=now,
            )
            dur_booking = int(service.get("duracion") or 50)
            conflict_msg = self._find_time_conflict_tx(
                conn,
                user_id,
                canonical_iso,
                dur_booking,
                buffer_minutes=int(settings.get("bufferMinutes") or 0),
            )
            if conflict_msg:
                raise BookingError(409, f"El horario elegido se superpone con la agenda del profesional: {conflict_msg}")

            patient = self._find_or_create_patient_tx(
                conn,
                user_id,
                nombre=patient_name.strip(),
                rut=patient_rut.strip(),
                correo=patient_email.strip(),
                telefono=patient_phone.strip(),
                modalidad=final_modality,
                valor_sesion=int(service.get("precio") or 35000),
                is_minor=is_minor,
                guardian_name=guardian_name.strip(),
                guardian_phone=guardian_phone.strip(),
                now=now,
            )

            prof = profile["profesional"]
            link_reunion = str(prof.get("linkReunionVirtual") or "").strip() if final_modality == "Online" else ""
            service_name = str(service.get("nombre") or "Sesión").strip()
            note_lines = [f"[Reserva online] {service_name}"]
            if notes.strip():
                note_lines.append(notes.strip())

            aid = str(uuid.uuid4()).upper()
            appt = self._upsert_appointment_tx(
                conn,
                user_id,
                {
                    "id": aid,
                    "pacienteID": patient["id"],
                    "nombrePaciente": patient["nombre"],
                    "fecha": canonical_iso,
                    "duracion": int(service.get("duracion") or 50),
                    "modalidad": final_modality,
                    "estado": "Agendada",
                    "notas": "\n".join(note_lines)[:500],
                    "linkReunion": link_reunion,
                },
                aid,
                now,
                existing=None,
            )

            raw_token = generate_manage_token()
            token_hash = hash_manage_token(raw_token)
            bid = str(uuid.uuid4()).upper()
            self._exec(
                conn,
                """
                INSERT INTO web_public_bookings (
                    id, user_id, appointment_id, patient_id, manage_token_hash,
                    service_id, service_name, precio, patient_name, patient_rut,
                    patient_email, patient_phone, notes, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?)
                """,
                (
                    bid,
                    user_id,
                    appt["id"],
                    patient["id"],
                    token_hash,
                    str(service.get("id") or ""),
                    service_name,
                    int(service.get("precio") or 0),
                    patient["nombre"],
                    patient_rut.strip(),
                    patient_email.strip(),
                    patient_phone.strip(),
                    notes.strip()[:500],
                    now,
                    now,
                ),
            )
            booking_row = self._fetchone(conn, "SELECT * FROM web_public_bookings WHERE id = ?", (bid,))
            assert booking_row is not None
            return {
                "ownerUserId": user_id,
                "accountEmail": account_email,
                "settings": settings,
                "profile": profile,
                "patient": patient,
                "appointment": appt,
                "booking": self._row_to_public_booking(booking_row),
                "manageToken": raw_token,
            }

    def _load_booking_for_manage_tx(
        self,
        conn: Any,
        slug: str,
        raw_token: str,
    ) -> tuple[str, dict[str, Any], dict[str, Any], str, dict[str, Any], dict[str, Any]]:
        user_id, settings, profile, account_email = self._resolve_public_slug_tx(conn, slug)
        token_hash = hash_manage_token(raw_token)
        booking_row = self._fetchone(
            conn,
            "SELECT * FROM web_public_bookings WHERE user_id = ? AND manage_token_hash = ?",
            (user_id, token_hash),
        )
        if not booking_row:
            raise BookingError(404, "Enlace de reserva inválido o expirado.")
        appt_row = self._fetchone(
            conn,
            "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?",
            (user_id, booking_row["appointment_id"]),
        )
        if not appt_row:
            raise BookingError(404, "La cita asociada ya no existe en la agenda.")
        return (
            user_id,
            settings,
            profile,
            account_email,
            self._row_to_public_booking(booking_row),
            self._row_to_appointment(appt_row),
        )

    def _check_manage_allowed(self, settings: dict[str, Any], booking: dict[str, Any], appt: dict[str, Any], now: float) -> tuple[bool, str]:
        if booking["status"] == "cancelled" or appt["estado"] == "Cancelada":
            return False, "Esta reserva ya fue cancelada."
        if appt["estado"] == "Realizada":
            return False, "Esta sesión ya figura como realizada."
        appt_ts = parse_iso_timestamp(appt["fecha"])
        if appt_ts <= now:
            return False, "La hora de esta sesión ya pasó."
        notice_h = int(settings.get("cancelNoticeHours") if settings.get("cancelNoticeHours") is not None else 24)
        if notice_h < 0:
            return False, "El profesional no permite cambios online para esta reserva; contáctalo directamente."
        if notice_h > 0 and (appt_ts - now) < notice_h * 3600.0:
            return False, f"Las modificaciones online deben hacerse con al menos {notice_h} hora(s) de anticipación."
        return True, ""

    def get_public_booking_by_token(self, slug: str, raw_token: str, now_ts: Optional[float] = None) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            user_id, settings, profile, account_email, booking, appt = self._load_booking_for_manage_tx(conn, slug, raw_token)
            can_modify, reason = self._check_manage_allowed(settings, booking, appt, now)
            review_state = self._build_review_state_tx(conn, user_id, settings, booking, appt, now)
            return {
                "ownerUserId": user_id,
                "accountEmail": account_email,
                "settings": settings,
                "profile": profile,
                "booking": booking,
                "appointment": appt,
                "canModify": can_modify,
                "modifyDisabledReason": reason,
                "reviewState": review_state,
            }

    def reschedule_public_booking(
        self,
        slug: str,
        raw_token: str,
        *,
        new_start_iso: str,
        modality: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            user_id, settings, profile, account_email, booking, appt = self._load_booking_for_manage_tx(conn, slug, raw_token)
            self._lock_user_for_booking_tx(conn, user_id)

            can_modify, reason = self._check_manage_allowed(settings, booking, appt, now)
            if not can_modify:
                raise BookingError(409, reason)

            appts = self._list_appointments_tx(conn, user_id)
            blocks = self._list_blocks_tx(conn, user_id)
            ext_events = self._list_external_calendar_events_tx(conn, user_id)

            canonical_iso, service, final_modality = validate_slot_still_available(
                settings,
                appts,
                blocks,
                ext_events,
                start_iso=new_start_iso,
                service_id=booking.get("serviceId") or None,
                modality=modality or appt.get("modalidad"),
                now_ts=now,
                exclude_appointment_id=appt["id"],
            )
            dur_resched = int(service.get("duracion") or appt["duracion"])
            conflict_msg = self._find_time_conflict_tx(
                conn,
                user_id,
                canonical_iso,
                dur_resched,
                exclude_appointment_id=appt["id"],
                buffer_minutes=int(settings.get("bufferMinutes") or 0),
            )
            if conflict_msg:
                raise BookingError(409, f"El nuevo horario se superpone con la agenda del profesional: {conflict_msg}")

            prof = profile["profesional"]
            link_reunion = str(prof.get("linkReunionVirtual") or "").strip() if final_modality == "Online" else ""
            appt_row = self._fetchone(
                conn,
                "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?",
                (user_id, appt["id"]),
            )
            updated_appt = self._upsert_appointment_tx(
                conn,
                user_id,
                {
                    **appt,
                    "fecha": canonical_iso,
                    "duracion": int(service.get("duracion") or appt["duracion"]),
                    "modalidad": final_modality,
                    "linkReunion": link_reunion,
                },
                appt["id"],
                now,
                existing=appt_row,
            )
            self._exec(
                conn,
                "UPDATE web_public_bookings SET status = 'rescheduled', review_invite_sent_at = NULL, review_invite_attempts = 0, updated_at = ? WHERE id = ?",
                (now, booking["id"]),
            )
            updated_row = self._fetchone(conn, "SELECT * FROM web_public_bookings WHERE id = ?", (booking["id"],))
            assert updated_row is not None
            return {
                "ownerUserId": user_id,
                "accountEmail": account_email,
                "settings": settings,
                "profile": profile,
                "booking": self._row_to_public_booking(updated_row),
                "appointment": updated_appt,
            }

    def cancel_public_booking(
        self,
        slug: str,
        raw_token: str,
        *,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            user_id, settings, profile, account_email, booking, appt = self._load_booking_for_manage_tx(conn, slug, raw_token)
            self._lock_user_for_booking_tx(conn, user_id)

            can_modify, reason = self._check_manage_allowed(settings, booking, appt, now)
            if not can_modify:
                raise BookingError(409, reason)

            appt_row = self._fetchone(
                conn,
                "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?",
                (user_id, appt["id"]),
            )
            updated_appt = self._upsert_appointment_tx(
                conn,
                user_id,
                {
                    **appt,
                    "estado": "Cancelada",
                },
                appt["id"],
                now,
                existing=appt_row,
            )
            self._exec(
                conn,
                "UPDATE web_public_bookings SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (now, booking["id"]),
            )
            updated_row = self._fetchone(conn, "SELECT * FROM web_public_bookings WHERE id = ?", (booking["id"],))
            assert updated_row is not None
            return {
                "ownerUserId": user_id,
                "accountEmail": account_email,
                "settings": settings,
                "profile": profile,
                "booking": self._row_to_public_booking(updated_row),
                "appointment": updated_appt,
            }

    # --- Evaluaciones / Reseñas Verificadas de Pacientes y Redes Públicas ---
    def _row_to_review(
        self,
        row: dict[str, Any],
        *,
        public_view: bool = False,
        patient_view: bool = False,
        tz_name: str = "America/Santiago",
    ) -> dict[str, Any]:
        if public_view:
            return {
                "id": row["id"],
                "rating": int(row["rating"]),
                "comment": str(row.get("comment") or ""),
                "displayName": str(row.get("display_name") or "Paciente verificado"),
                "displayMode": str(row.get("display_name_mode") or "initials"),
                "dateLabel": format_review_month_year_es(float(row["created_at"]), tz_name),
                "replyText": str(row.get("reply_text") or ""),
                "repliedAt": float(row["replied_at"]) if row.get("replied_at") is not None else None,
                "createdAt": float(row["created_at"]),
            }
        if patient_view:
            return {
                "id": row["id"],
                "rating": int(row["rating"]),
                "comment": str(row.get("comment") or ""),
                "privateFeedback": str(row.get("private_feedback") or ""),
                "displayName": str(row.get("display_name") or "Paciente verificado"),
                "displayMode": str(row.get("display_name_mode") or "initials"),
                "status": str(row.get("status") or "pending"),
                "replyText": str(row.get("reply_text") or ""),
                "repliedAt": float(row["replied_at"]) if row.get("replied_at") is not None else None,
                "createdAt": float(row["created_at"]),
            }
        return {
            "id": row["id"],
            "appointmentId": str(row.get("appointment_id") or ""),
            "bookingId": str(row.get("booking_id") or ""),
            "patientId": str(row.get("patient_id") or ""),
            "patientName": str(row.get("patient_name") or ""),
            "serviceName": str(row.get("service_name") or ""),
            "displayName": str(row.get("display_name") or "Paciente verificado"),
            "displayMode": str(row.get("display_name_mode") or "initials"),
            "rating": int(row["rating"]),
            "comment": str(row.get("comment") or ""),
            "privateFeedback": str(row.get("private_feedback") or ""),
            "status": str(row.get("status") or "pending"),
            "replyText": str(row.get("reply_text") or ""),
            "repliedAt": float(row["replied_at"]) if row.get("replied_at") is not None else None,
            "moderatedAt": float(row["moderated_at"]) if row.get("moderated_at") is not None else None,
            "createdAt": float(row["created_at"]),
            "updatedAt": float(row["updated_at"]),
        }

    def _compute_review_stats_tx(self, conn: Any, user_id: str) -> dict[str, Any]:
        rows = self._fetchall(
            conn,
            "SELECT rating, status FROM web_public_reviews WHERE user_id = ?",
            (user_id,),
        )
        pending_cnt = 0
        approved_cnt = 0
        rejected_cnt = 0
        approved_sum = 0
        for r in rows:
            st = str(r.get("status") or "pending")
            if st == "approved":
                approved_cnt += 1
                approved_sum += int(r.get("rating") or 0)
            elif st == "rejected":
                rejected_cnt += 1
            else:
                pending_cnt += 1
        avg_rating = round(approved_sum / approved_cnt, 1) if approved_cnt > 0 else 0.0
        return {
            "total": len(rows),
            "pendingCount": pending_cnt,
            "approvedCount": approved_cnt,
            "rejectedCount": rejected_cnt,
            "averageRating": avg_rating,
        }

    def _get_public_reviews_tx(
        self,
        conn: Any,
        user_id: str,
        settings: dict[str, Any],
        limit: int = 30,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if not (bool(settings.get("reviewsEnabled", True)) and bool(settings.get("reviewsShowPublic", True))):
            return {"count": 0, "average": 0.0}, []
        stats = self._compute_review_stats_tx(conn, user_id)
        clamped = max(1, min(int(limit), 100))
        tz_name = str(settings.get("timezone") or "America/Santiago")
        rows = self._fetchall(
            conn,
            f"SELECT * FROM web_public_reviews WHERE user_id = ? AND status = 'approved' ORDER BY created_at DESC LIMIT {clamped}",
            (user_id,),
        )
        items = [self._row_to_review(r, public_view=True, tz_name=tz_name) for r in rows]
        return {"count": stats["approvedCount"], "average": stats["averageRating"]}, items

    def _build_review_state_tx(
        self,
        conn: Any,
        user_id: str,
        settings: dict[str, Any],
        booking: Optional[dict[str, Any]],
        appt: dict[str, Any],
        now: float,
    ) -> dict[str, Any]:
        reviews_enabled = bool(settings.get("reviewsEnabled", True))
        reviews_public = bool(settings.get("reviewsShowPublic", True))
        existing = self._fetchone(
            conn,
            "SELECT * FROM web_public_reviews WHERE user_id = ? AND appointment_id = ?",
            (user_id, appt["id"]),
        )
        if existing:
            st = str(existing.get("status") or "pending")
            msg = (
                "Tu evaluación ya fue aprobada y publicada en la agenda."
                if st == "approved"
                else (
                    "Tu evaluación fue enviada y queda pendiente de aprobación por el profesional."
                    if st == "pending"
                    else "Tu evaluación fue recibida y archivada por el profesional."
                )
            )
            return {
                "reviewsEnabled": reviews_enabled,
                "reviewsShowPublic": reviews_public,
                "canReview": False,
                "alreadyReviewed": True,
                "reason": msg,
                "submittedReview": self._row_to_review(
                    existing,
                    patient_view=True,
                    tz_name=str(settings.get("timezone") or "America/Santiago"),
                ),
            }

        if not reviews_enabled:
            return {
                "reviewsEnabled": False,
                "reviewsShowPublic": reviews_public,
                "canReview": False,
                "alreadyReviewed": False,
                "reason": "El profesional no tiene habilitadas las evaluaciones en este momento.",
                "submittedReview": None,
            }

        if (booking and booking["status"] == "cancelled") or appt["estado"] == "Cancelada":
            return {
                "reviewsEnabled": reviews_enabled,
                "reviewsShowPublic": reviews_public,
                "canReview": False,
                "alreadyReviewed": False,
                "reason": "No es posible evaluar una cita que fue cancelada.",
                "submittedReview": None,
            }

        appt_start = parse_iso_timestamp(appt["fecha"])
        appt_end = appt_start + max(15, int(appt.get("duracion") or 50)) * 60.0
        if appt["estado"] == "Realizada" or now >= appt_end:
            return {
                "reviewsEnabled": reviews_enabled,
                "reviewsShowPublic": reviews_public,
                "canReview": True,
                "alreadyReviewed": False,
                "reason": "",
                "submittedReview": None,
            }

        return {
            "reviewsEnabled": reviews_enabled,
            "reviewsShowPublic": reviews_public,
            "canReview": False,
            "alreadyReviewed": False,
            "reason": "Podrás evaluar tu atención de 1 a 5 estrellas una vez que haya terminado tu sesión.",
            "submittedReview": None,
        }

    def list_clinician_reviews(self, user_id: str, limit: int = 100) -> dict[str, Any]:
        clamped = max(1, min(int(limit), 200))
        with self._tx() as conn:
            stats = self._compute_review_stats_tx(conn, user_id)
            rows = self._fetchall(
                conn,
                f"""
                SELECT * FROM web_public_reviews
                WHERE user_id = ?
                ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, created_at DESC
                LIMIT {clamped}
                """,
                (user_id,),
            )
            return {
                "stats": stats,
                "items": [self._row_to_review(r) for r in rows],
            }

    def _resolve_review_session_tx(
        self,
        conn: Any,
        slug: str,
        *,
        manage_token: Optional[str] = None,
        review_token: Optional[str] = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any], str, Optional[dict[str, Any]], dict[str, Any]]:
        user_id, settings, profile, account_email = self._resolve_public_slug_tx(conn, slug)
        clean_manage = (manage_token or "").strip()
        clean_review = (review_token or "").strip()

        booking_row = None
        appt_id = ""
        if clean_review:
            inv_row = self._fetchone(
                conn,
                "SELECT * FROM web_review_invites WHERE user_id = ? AND token_hash = ?",
                (user_id, hash_manage_token(clean_review)),
            )
            if not inv_row:
                raise BookingError(404, "Enlace de evaluación inválido o expirado.")
            appt_id = str(inv_row["appointment_id"])
            if str(inv_row.get("booking_id") or "").strip():
                booking_row = self._fetchone(
                    conn,
                    "SELECT * FROM web_public_bookings WHERE user_id = ? AND id = ?",
                    (user_id, str(inv_row["booking_id"])),
                )
        elif clean_manage:
            booking_row = self._fetchone(
                conn,
                "SELECT * FROM web_public_bookings WHERE user_id = ? AND manage_token_hash = ?",
                (user_id, hash_manage_token(clean_manage)),
            )
            if not booking_row:
                raise BookingError(404, "Enlace de reserva inválido o expirado.")
            appt_id = str(booking_row["appointment_id"])
        else:
            raise BookingError(422, "Falta el token de verificación de la sesión.")

        appt_row = self._fetchone(
            conn,
            "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?",
            (user_id, appt_id),
        )
        if not appt_row:
            raise BookingError(404, "La sesión asociada ya no existe en la agenda.")
        booking = self._row_to_public_booking(booking_row) if booking_row else None
        appt = self._row_to_appointment(appt_row)
        return user_id, settings, profile, account_email, booking, appt

    def get_public_review_context(
        self,
        slug: str,
        *,
        manage_token: Optional[str] = None,
        review_token: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            user_id, settings, profile, account_email, booking, appt = self._resolve_review_session_tx(
                conn,
                slug,
                manage_token=manage_token,
                review_token=review_token,
            )
            review_state = self._build_review_state_tx(conn, user_id, settings, booking, appt, now)
            return {
                "ownerUserId": user_id,
                "accountEmail": account_email,
                "settings": settings,
                "profile": profile,
                "booking": booking,
                "appointment": appt,
                "reviewState": review_state,
            }

    def submit_public_review(
        self,
        slug: str,
        *,
        manage_token: Optional[str] = None,
        review_token: Optional[str] = None,
        rating: Any,
        comment: Any = "",
        private_feedback: Any = "",
        display_mode: Any = "initials",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        cleaned = validate_review_submission(
            rating=rating,
            comment=comment,
            private_feedback=private_feedback,
            display_mode=display_mode,
        )
        with self._tx() as conn:
            user_id, settings, profile, account_email, booking, appt = self._resolve_review_session_tx(
                conn,
                slug,
                manage_token=manage_token,
                review_token=review_token,
            )
            self._lock_user_for_booking_tx(conn, user_id)
            review_state = self._build_review_state_tx(conn, user_id, settings, booking, appt, now)
            if not review_state["reviewsEnabled"]:
                raise BookingError(403, review_state["reason"])
            if review_state["alreadyReviewed"]:
                raise BookingError(409, review_state["reason"])
            if not review_state["canReview"]:
                raise BookingError(409, review_state["reason"])

            patient_name = (
                str(booking.get("patientName") or "").strip()
                if booking
                else str(appt.get("nombrePaciente") or "").strip()
            ) or "Paciente"
            service_name = (
                str(booking.get("serviceName") or "").strip()
                if booking
                else "Sesión Clínica"
            )
            display_name = format_reviewer_display_name(patient_name, cleaned["displayMode"])
            rid = str(uuid.uuid4()).upper()
            self._exec(
                conn,
                """
                INSERT INTO web_public_reviews (
                    id, user_id, appointment_id, booking_id, patient_id, patient_name,
                    service_name, display_name_mode, display_name, rating, comment,
                    private_feedback, status, reply_text, replied_at, moderated_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', NULL, NULL, ?, ?)
                """,
                (
                    rid,
                    user_id,
                    appt["id"],
                    str(booking["id"]) if booking else "",
                    str(appt.get("pacienteID") or ""),
                    patient_name,
                    service_name,
                    cleaned["displayMode"],
                    display_name,
                    cleaned["rating"],
                    cleaned["comment"],
                    cleaned["privateFeedback"],
                    now,
                    now,
                ),
            )
            saved_row = self._fetchone(conn, "SELECT * FROM web_public_reviews WHERE id = ?", (rid,))
            assert saved_row is not None
            updated_state = self._build_review_state_tx(conn, user_id, settings, booking, appt, now)
            return {
                "ownerUserId": user_id,
                "accountEmail": account_email,
                "settings": settings,
                "profile": profile,
                "appointment": appt,
                "review": self._row_to_review(saved_row),
                "reviewState": updated_state,
            }

    def moderate_public_review(
        self,
        user_id: str,
        review_id: str,
        *,
        status: Optional[str] = None,
        reply_text: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            row = self._fetchone(
                conn,
                "SELECT * FROM web_public_reviews WHERE user_id = ? AND id = ?",
                (user_id, review_id),
            )
            if not row:
                raise BookingError(404, "Evaluación no encontrada.")

            next_status = str(row.get("status") or "pending")
            moderated_at = row.get("moderated_at")
            if status is not None:
                clean_st = str(status).strip().lower()
                if clean_st not in REVIEW_STATUSES:
                    raise BookingError(422, "Estado de moderación inválido.")
                next_status = clean_st
                moderated_at = now

            next_reply = str(row.get("reply_text") or "")
            replied_at = row.get("replied_at")
            if reply_text is not None:
                clean_reply = str(reply_text).replace("\x00", "").strip()[:1000]
                if clean_reply != next_reply:
                    next_reply = clean_reply
                    replied_at = now if clean_reply else None

            self._exec(
                conn,
                """
                UPDATE web_public_reviews
                SET status = ?, reply_text = ?, replied_at = ?, moderated_at = ?, updated_at = ?
                WHERE user_id = ? AND id = ?
                """,
                (next_status, next_reply, replied_at, moderated_at, now, user_id, review_id),
            )
            updated = self._fetchone(
                conn,
                "SELECT * FROM web_public_reviews WHERE user_id = ? AND id = ?",
                (user_id, review_id),
            )
            assert updated is not None
            return {
                "review": self._row_to_review(updated),
                "stats": self._compute_review_stats_tx(conn, user_id),
            }

    def delete_public_review(self, user_id: str, review_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            cur = self._exec(
                conn,
                "DELETE FROM web_public_reviews WHERE user_id = ? AND id = ?",
                (user_id, review_id),
            )
            if cur.rowcount == 0:
                raise BookingError(404, "Evaluación no encontrada.")
            return {
                "deleted": True,
                "stats": self._compute_review_stats_tx(conn, user_id),
            }

    def create_appointment_review_invite(
        self,
        user_id: str,
        appointment_id: str,
        *,
        source: str = "clinician_whatsapp",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            acc = self._fetchone(conn, "SELECT email, full_name FROM web_accounts WHERE user_id = ?", (user_id,))
            email = str((acc or {}).get("email") or "")
            profile = self._get_profile_bundle_tx(conn, user_id)
            set_row = self._fetchone(conn, "SELECT * FROM web_booking_settings WHERE user_id = ?", (user_id,))
            settings = self._serialize_booking_settings_row(set_row, user_id, profile, email)
            if not settings.get("enabled") or not settings.get("slug"):
                raise BookingError(
                    422,
                    "Activa primero tu Agenda Pública y define tu enlace en Mi Consulta para generar links de evaluación.",
                )
            if not settings.get("reviewsEnabled", True):
                raise BookingError(403, "Activa las evaluaciones de pacientes en Agenda Pública para usar esta opción.")

            appt_row = self._fetchone(
                conn,
                "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?",
                (user_id, appointment_id),
            )
            if not appt_row:
                raise BookingError(404, "Cita no encontrada.")
            appt = self._row_to_appointment(appt_row)
            if appt["estado"] == "Cancelada":
                raise BookingError(409, "No se puede solicitar evaluación para una cita cancelada.")

            existing_review = self._fetchone(
                conn,
                "SELECT * FROM web_public_reviews WHERE user_id = ? AND appointment_id = ?",
                (user_id, appt["id"]),
            )
            booking_row = self._fetchone(
                conn,
                "SELECT * FROM web_public_bookings WHERE user_id = ? AND appointment_id = ? ORDER BY created_at DESC LIMIT 1",
                (user_id, appt["id"]),
            )
            raw_token = generate_manage_token()
            inv_id = str(uuid.uuid4()).upper()
            self._exec(
                conn,
                """
                INSERT INTO web_review_invites (id, user_id, appointment_id, booking_id, token_hash, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inv_id,
                    user_id,
                    appt["id"],
                    str(booking_row["id"]) if booking_row else "",
                    hash_manage_token(raw_token),
                    (source or "clinician_whatsapp")[:40],
                    now,
                ),
            )
            return {
                "slug": settings["slug"],
                "rawToken": raw_token,
                "appointment": appt,
                "profile": profile,
                "alreadyReviewed": existing_review is not None,
            }

    def claim_due_review_invites(self, now_ts: Optional[float] = None, limit: int = 25) -> list[dict[str, Any]]:
        now = now_ts if now_ts is not None else time.time()
        clamped = max(1, min(int(limit), 100))
        claimed: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                """
                SELECT
                    b.id AS b_id,
                    b.user_id AS b_user_id,
                    b.appointment_id AS b_appointment_id,
                    b.service_name AS b_service_name,
                    b.patient_name AS b_patient_name,
                    b.patient_email AS b_patient_email,
                    b.review_invite_attempts AS b_attempts,
                    a.fecha AS a_fecha,
                    a.duracion AS a_duracion,
                    a.modalidad AS a_modalidad,
                    a.estado AS a_estado,
                    s.slug AS s_slug,
                    s.timezone AS s_timezone,
                    s.headline AS s_headline,
                    s.reviews_email_delay_hours AS s_delay_hours
                FROM web_public_bookings b
                JOIN web_appointments a ON a.user_id = b.user_id AND a.id = b.appointment_id
                JOIN web_booking_settings s ON s.user_id = b.user_id
                WHERE s.enabled = 1
                  AND s.reviews_enabled = 1
                  AND s.reviews_auto_email = 1
                  AND s.slug <> ''
                  AND b.status <> 'cancelled'
                  AND a.estado <> 'Cancelada'
                  AND b.patient_email <> ''
                  AND b.review_invite_sent_at IS NULL
                  AND b.review_invite_attempts < 3
                ORDER BY a.fecha ASC
                LIMIT 250
                """,
            )
            for row in rows:
                if len(claimed) >= clamped:
                    break
                user_id = str(row["b_user_id"])
                appt_id = str(row["b_appointment_id"])
                already = self._fetchone(
                    conn,
                    "SELECT id FROM web_public_reviews WHERE user_id = ? AND appointment_id = ?",
                    (user_id, appt_id),
                )
                if already:
                    self._exec(
                        conn,
                        "UPDATE web_public_bookings SET review_invite_sent_at = ?, updated_at = ? WHERE id = ? AND review_invite_sent_at IS NULL",
                        (now, now, row["b_id"]),
                    )
                    continue

                appt_start = parse_iso_timestamp(row["a_fecha"])
                dur_min = max(15, int(row.get("a_duracion") or 50))
                appt_end = appt_start + dur_min * 60.0
                delay_h = max(1, min(72, int(row.get("s_delay_hours") if row.get("s_delay_hours") is not None else 2)))
                if (appt_end + delay_h * 3600.0) > now:
                    continue
                if (now - appt_end) > 14 * 86400.0:
                    continue

                upd = self._exec(
                    conn,
                    """
                    UPDATE web_public_bookings
                    SET review_invite_sent_at = ?,
                        review_invite_attempts = review_invite_attempts + 1,
                        updated_at = ?
                    WHERE id = ? AND review_invite_sent_at IS NULL
                    """,
                    (now, now, row["b_id"]),
                )
                if upd.rowcount != 1:
                    continue

                raw_token = generate_manage_token()
                inv_id = str(uuid.uuid4()).upper()
                self._exec(
                    conn,
                    """
                    INSERT INTO web_review_invites (id, user_id, appointment_id, booking_id, token_hash, source, created_at)
                    VALUES (?, ?, ?, ?, ?, 'email_auto', ?)
                    """,
                    (inv_id, user_id, appt_id, str(row["b_id"]), hash_manage_token(raw_token), now),
                )
                acc = self._fetchone(conn, "SELECT email, full_name FROM web_accounts WHERE user_id = ?", (user_id,))
                profile = self._get_profile_bundle_tx(conn, user_id)
                prof = profile["profesional"]
                if not str(prof.get("nombre") or "").strip():
                    prof["nombre"] = str((acc or {}).get("full_name") or "").strip() or "Profesional Sincronía"
                claimed.append(
                    {
                        "bookingId": str(row["b_id"]),
                        "ownerUserId": user_id,
                        "accountEmail": str((acc or {}).get("email") or ""),
                        "slug": str(row["s_slug"]),
                        "timezone": str(row.get("s_timezone") or "America/Santiago"),
                        "headline": str(row.get("s_headline") or ""),
                        "serviceName": str(row.get("b_service_name") or "Sesión Profesional"),
                        "patientName": str(row.get("b_patient_name") or "Paciente"),
                        "patientEmail": str(row.get("b_patient_email") or ""),
                        "appointmentFecha": str(row["a_fecha"]),
                        "appointmentModalidad": str(row.get("a_modalidad") or "Online"),
                        "profile": profile,
                        "rawToken": raw_token,
                        "attempts": int(row.get("b_attempts") or 0) + 1,
                    }
                )
        return claimed

    def release_review_invite_claim(self, booking_id: str) -> None:
        with self._tx() as conn:
            self._exec(
                conn,
                "UPDATE web_public_bookings SET review_invite_sent_at = NULL WHERE id = ?",
                (booking_id,),
            )

    # --- Configuración persistente (VAPID / Reel) ---
    def get_config(self, key: str) -> Optional[str]:
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT config_value FROM web_app_config WHERE config_key = ?", (key,))
            return str(row["config_value"]) if row else None

    def set_config(self, key: str, value: str, now_ts: Optional[float] = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            self._exec(
                conn,
                """
                INSERT INTO web_app_config (config_key, config_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(config_key) DO UPDATE SET
                    config_value = excluded.config_value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def delete_config(self, key: str) -> None:
        with self._tx() as conn:
            self._exec(conn, "DELETE FROM web_app_config WHERE config_key = ?", (key,))

    # --- Actividad pasiva + Preferencias Web Push / Recordatorios 48h ---
    def touch_user_seen(
        self,
        user_id: str,
        now_ts: Optional[float] = None,
        *,
        force: bool = False,
        min_interval_seconds: float = 300.0,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        last_cached = self._seen_touch_cache.get(user_id, 0.0)
        if not force and now_ts is None and (now - last_cached) < min_interval_seconds:
            return
        self._seen_touch_cache[user_id] = now
        with self._tx() as conn:
            self._exec(
                conn,
                "UPDATE web_accounts SET last_seen_at = ? WHERE user_id = ? AND COALESCE(last_seen_at, 0) < ?",
                (now, user_id, now),
            )

    def _ensure_notif_pref_tx(self, conn: Any, user_id: str, now: float) -> dict[str, Any]:
        row = self._fetchone(
            conn,
            "SELECT * FROM web_notification_preferences WHERE user_id = ?",
            (user_id,),
        )
        if row is not None:
            return row
        token = secrets.token_urlsafe(24)
        self._exec(
            conn,
            """
            INSERT INTO web_notification_preferences
            (user_id, email_inactivity_enabled, push_inactivity_enabled, unsubscribe_token, updated_at)
            VALUES (?, 1, 1, ?, ?)
            ON CONFLICT(user_id) DO NOTHING
            """,
            (user_id, token, now),
        )
        created = self._fetchone(
            conn,
            "SELECT * FROM web_notification_preferences WHERE user_id = ?",
            (user_id,),
        )
        assert created is not None
        return created

    def get_notification_preferences(self, user_id: str) -> dict[str, Any]:
        now = time.time()
        with self._tx() as conn:
            pref = self._ensure_notif_pref_tx(conn, user_id, now)
            subs = self._fetchall(
                conn,
                "SELECT id, endpoint, user_agent, updated_at FROM web_push_subscriptions WHERE user_id = ? AND active = 1 ORDER BY updated_at DESC",
                (user_id,),
            )
            return {
                "emailInactivityEnabled": bool(int(pref.get("email_inactivity_enabled") or 0)),
                "pushInactivityEnabled": bool(int(pref.get("push_inactivity_enabled") or 0)),
                "activePushSubscriptions": len(subs),
            }

    def update_notification_preferences(
        self,
        user_id: str,
        *,
        email_inactivity_enabled: Optional[bool] = None,
        push_inactivity_enabled: Optional[bool] = None,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            cur = self._ensure_notif_pref_tx(conn, user_id, now)
            next_email = (
                (1 if email_inactivity_enabled else 0)
                if email_inactivity_enabled is not None
                else int(cur.get("email_inactivity_enabled") or 0)
            )
            next_push = (
                (1 if push_inactivity_enabled else 0)
                if push_inactivity_enabled is not None
                else int(cur.get("push_inactivity_enabled") or 0)
            )
            self._exec(
                conn,
                """
                UPDATE web_notification_preferences
                SET email_inactivity_enabled = ?, push_inactivity_enabled = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (next_email, next_push, now, user_id),
            )
            subs = self._fetchall(
                conn,
                "SELECT id FROM web_push_subscriptions WHERE user_id = ? AND active = 1",
                (user_id,),
            )
            return {
                "emailInactivityEnabled": bool(next_email),
                "pushInactivityEnabled": bool(next_push),
                "activePushSubscriptions": len(subs),
            }

    def unsubscribe_inactivity_by_token(self, token: str, now_ts: Optional[float] = None) -> bool:
        clean = (token or "").strip()
        if not clean:
            return False
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            upd = self._exec(
                conn,
                """
                UPDATE web_notification_preferences
                SET email_inactivity_enabled = 0, updated_at = ?
                WHERE unsubscribe_token = ?
                """,
                (now, clean),
            )
            return upd.rowcount == 1

    def upsert_push_subscription(
        self,
        *,
        user_id: str,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str = "",
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        sub_id = str(uuid.uuid4()).upper()
        with self._tx() as conn:
            self._ensure_notif_pref_tx(conn, user_id, now)
            self._exec(
                conn,
                """
                INSERT INTO web_push_subscriptions
                (id, user_id, endpoint, p256dh, auth, user_agent, active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    user_id = excluded.user_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (sub_id, user_id, endpoint, p256dh, auth, (user_agent or "")[:240], now, now),
            )
            row = self._fetchone(
                conn,
                "SELECT id, endpoint, active, updated_at FROM web_push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            )
            assert row is not None
            return row

    def deactivate_push_subscription(
        self,
        *,
        endpoint: str,
        user_id: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> int:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            if user_id:
                res = self._exec(
                    conn,
                    "UPDATE web_push_subscriptions SET active = 0, updated_at = ? WHERE user_id = ? AND endpoint = ?",
                    (now, user_id, endpoint),
                )
            else:
                res = self._exec(
                    conn,
                    "UPDATE web_push_subscriptions SET active = 0, updated_at = ? WHERE endpoint = ?",
                    (now, endpoint),
                )
            return int(res.rowcount or 0)

    def claim_due_inactivity_reminders(
        self,
        *,
        now_ts: Optional[float] = None,
        inactivity_hours: float = 48.0,
        min_repeat_hours: float = 120.0,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """Detecta cuentas inactivas >= 48h y reclama el próximo recordatorio sin duplicados."""
        now = now_ts if now_ts is not None else time.time()
        cutoff = now - max(1.0, inactivity_hours) * 3600.0
        min_repeat_sec = max(24.0, min_repeat_hours) * 3600.0
        clamped = max(1, min(100, int(limit)))

        with self._tx() as conn:
            acc_rows = self._fetchall(
                conn,
                "SELECT user_id, email, full_name, plan, plan_source, created_at, updated_at, last_seen_at FROM web_accounts",
            )
            if not acc_rows:
                return []

            pac_stats = {
                r["user_id"]: (int(r["cnt"] or 0), float(r["mx"] or 0.0))
                for r in self._fetchall(
                    conn,
                    "SELECT user_id, COUNT(*) AS cnt, MAX(updated_at) AS mx FROM web_patients GROUP BY user_id",
                )
            }
            cita_stats = {
                r["user_id"]: (int(r["cnt"] or 0), float(r["mx"] or 0.0), int(r["realized_cnt"] or 0))
                for r in self._fetchall(
                    conn,
                    """
                    SELECT user_id,
                           COUNT(*) AS cnt,
                           MAX(updated_at) AS mx,
                           SUM(CASE WHEN LOWER(estado) LIKE '%realizada%' THEN 1 ELSE 0 END) AS realized_cnt
                    FROM web_appointments
                    GROUP BY user_id
                    """,
                )
            }
            pago_stats = {
                r["user_id"]: (int(r["cnt"] or 0), float(r["mx"] or 0.0), int(r["boleta_cnt"] or 0))
                for r in self._fetchall(
                    conn,
                    """
                    SELECT user_id,
                           COUNT(*) AS cnt,
                           MAX(updated_at) AS mx,
                           SUM(CASE WHEN COALESCE(boleta_emitida, 0) = 1 THEN 1 ELSE 0 END) AS boleta_cnt
                    FROM web_payments
                    GROUP BY user_id
                    """,
                )
            }
            prof_ts = {
                r["user_id"]: float(r["updated_at"] or 0.0)
                for r in self._fetchall(conn, "SELECT user_id, updated_at FROM web_profiles")
            }
            last_rems = {}
            for r in self._fetchall(
                conn,
                """
                SELECT user_id, MAX(sent_at) AS last_sent, MAX(anchor_activity_at) AS last_anchor
                FROM web_inactivity_reminders
                GROUP BY user_id
                """,
            ):
                last_rems[r["user_id"]] = (float(r["last_sent"] or 0.0), float(r["last_anchor"] or 0.0))

            prefs_map = {
                r["user_id"]: r
                for r in self._fetchall(conn, "SELECT * FROM web_notification_preferences")
            }
            subs_by_user: dict[str, list[dict[str, str]]] = {}
            for s in self._fetchall(
                conn,
                "SELECT id, user_id, endpoint, p256dh, auth FROM web_push_subscriptions WHERE active = 1",
            ):
                subs_by_user.setdefault(s["user_id"], []).append(
                    {
                        "id": str(s["id"]),
                        "endpoint": str(s["endpoint"]),
                        "p256dh": str(s["p256dh"]),
                        "auth": str(s["auth"]),
                    }
                )

            claims: list[dict[str, Any]] = []
            for row in acc_rows:
                if len(claims) >= clamped:
                    break
                uid = str(row["user_id"])
                email = str(row.get("email") or "").strip()
                plan_source = str(row.get("plan_source") or "free").strip()
                is_internal, _ = _classify_internal_account(email, plan_source)
                if is_internal or not email:
                    continue

                p_cnt, p_mx = pac_stats.get(uid, (0, 0.0))
                a_cnt, a_mx, realized_cnt = cita_stats.get(uid, (0, 0.0, 0))
                pay_cnt, pay_mx, boleta_cnt = pago_stats.get(uid, (0, 0.0, 0))
                last_active = max(
                    float(row.get("created_at") or 0.0),
                    float(row.get("updated_at") or 0.0),
                    float(row.get("last_seen_at") or 0.0),
                    prof_ts.get(uid, 0.0),
                    p_mx,
                    a_mx,
                    pay_mx,
                )
                if last_active <= 0.0 or last_active > cutoff:
                    continue

                last_sent, last_anchor = last_rems.get(uid, (0.0, 0.0))
                if last_sent > 0.0:
                    if (now - last_sent) < min_repeat_sec:
                        continue
                    # Si no ha vuelto a tener actividad nueva tras el último recordatorio, esperamos al menos 14 días para un único recordatorio extra
                    if last_active <= last_anchor + 1.0 and (now - last_sent) < 14 * 86400.0:
                        continue

                pref = prefs_map.get(uid) or self._ensure_notif_pref_tx(conn, uid, now)
                email_on = bool(int(pref.get("email_inactivity_enabled") or 0))
                push_on = bool(int(pref.get("push_inactivity_enabled") or 0))
                user_subs = subs_by_user.get(uid, []) if push_on else []
                if not email_on and not user_subs:
                    continue

                if p_cnt == 0:
                    stage = "add_patients"
                elif a_cnt == 0:
                    stage = "first_appointment"
                elif boleta_cnt == 0 or realized_cnt > boleta_cnt or pay_cnt == 0:
                    stage = "emit_boletas"
                else:
                    stage = "daily_routine"

                rem_id = str(uuid.uuid4()).upper()
                channel = "email+push" if (email_on and user_subs) else ("push" if user_subs else "email")
                self._exec(
                    conn,
                    """
                    INSERT INTO web_inactivity_reminders (id, user_id, channel, stage, anchor_activity_at, sent_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (rem_id, uid, channel, stage, last_active, now),
                )
                claims.append(
                    {
                        "reminderId": rem_id,
                        "userId": uid,
                        "email": email,
                        "fullName": str(row.get("full_name") or "").strip(),
                        "stage": stage,
                        "emailEnabled": email_on,
                        "unsubscribeToken": str(pref.get("unsubscribe_token") or ""),
                        "pushSubscriptions": user_subs,
                        "lastActiveAt": last_active,
                        "counts": {
                            "patients": p_cnt,
                            "appointments": a_cnt,
                            "payments": pay_cnt,
                            "boletas": boleta_cnt,
                        },
                    }
                )
            return claims

    def release_inactivity_claim(self, reminder_id: str) -> None:
        with self._tx() as conn:
            self._exec(conn, "DELETE FROM web_inactivity_reminders WHERE id = ?", (reminder_id,))

    def get_inactivity_stats(self, now_ts: Optional[float] = None) -> dict[str, Any]:
        now = now_ts if now_ts is not None else time.time()
        with self._tx() as conn:
            total_sent = int(
                (self._fetchone(conn, "SELECT COUNT(*) AS c FROM web_inactivity_reminders") or {}).get("c") or 0
            )
            sent_48h = int(
                (
                    self._fetchone(
                        conn,
                        "SELECT COUNT(*) AS c FROM web_inactivity_reminders WHERE sent_at >= ?",
                        (now - 48 * 3600.0,),
                    )
                    or {}
                ).get("c")
                or 0
            )
            push_active = int(
                (
                    self._fetchone(conn, "SELECT COUNT(*) AS c FROM web_push_subscriptions WHERE active = 1")
                    or {}
                ).get("c")
                or 0
            )
            return {
                "totalRemindersSent": total_sent,
                "remindersLast48h": sent_48h,
                "activePushSubscriptions": push_active,
            }
