import hashlib
import hmac
import json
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

from tenant_store import resolver_database_path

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

    @property
    def device_scope_id(self) -> str:
        return f"web:{self.user_id}"

    def is_pro_active(self, now_ts: Optional[float] = None) -> bool:
        now = now_ts if now_ts is not None else time.time()
        if self.plan != "pro":
            return False
        if self.plan_expires_at is not None and self.plan_expires_at <= now:
            return False
        return True


class PromoCodeError(ValueError):
    """Error controlado al validar o canjear un código promocional web."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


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
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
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
                valor_sesion INTEGER NOT NULL DEFAULT 35000,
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
                monto INTEGER NOT NULL DEFAULT 35000,
                medio TEXT NOT NULL DEFAULT 'Transferencia bancaria',
                observacion TEXT NOT NULL DEFAULT '',
                boleta_emitida INTEGER NOT NULL DEFAULT 0,
                folio_boleta INTEGER,
                url_pdf_boleta TEXT NOT NULL DEFAULT '',
                retencion_sii INTEGER NOT NULL DEFAULT 0,
                monto_bruto INTEGER NOT NULL DEFAULT 0,
                pdf_base64 TEXT NOT NULL DEFAULT '',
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
        ]
        with self._tx() as conn:
            for stmt in statements:
                self._exec(conn, stmt)

    def reset_for_tests(self) -> None:
        with self._tx() as conn:
            for table in (
                "web_promo_redemptions",
                "web_promo_codes",
                "web_payments",
                "web_agenda_blocks",
                "web_appointments",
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
        )

    # --- Cuentas y Auth ---
    def register_email_account(
        self,
        email: str,
        password: str,
        full_name: str = "",
        now_ts: Optional[float] = None,
    ) -> Optional[WebAccountRecord]:
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        name_clean = full_name.strip()
        user_id = f"web_{uuid.uuid4().hex}"
        pw_hash = hash_password(password)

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
                    mp_preapproval_id, play_purchase_token, created_at, updated_at
                ) VALUES (?, ?, ?, '', ?, 'free', '', 'free', NULL, '', '', ?, ?)
                """,
                (user_id, email_clean, pw_hash, name_clean, now, now),
            )
            self._ensure_profile_row(conn, user_id, nombre=name_clean, correo=email_clean, now=now)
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

    def upsert_google_account(
        self,
        email: str,
        google_sub: str,
        full_name: str = "",
        now_ts: Optional[float] = None,
    ) -> WebAccountRecord:
        now = now_ts if now_ts is not None else time.time()
        email_clean = email.strip().lower()
        name_clean = full_name.strip()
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
                    mp_preapproval_id, play_purchase_token, created_at, updated_at
                ) VALUES (?, ?, '', ?, ?, 'free', '', 'free', NULL, '', '', ?, ?)
                """,
                (user_id, email_clean, google_sub, name_clean, now, now),
            )
            self._ensure_profile_row(conn, user_id, nombre=name_clean, correo=email_clean, now=now)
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
                "web_promo_redemptions",
                "web_payments",
                "web_agenda_blocks",
                "web_appointments",
                "web_patients",
                "web_profiles",
                "web_accounts",
            ):
                self._exec(conn, f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            return True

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
            return {"profesional": cur_prof, "glosasBoleta": cur_glosas, "plantillasMensajes": cur_tpls}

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
        }

    def list_patients(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_patients WHERE user_id = ? ORDER BY LOWER(nombre) ASC",
                (user_id,),
            )
            return [self._row_to_patient(r) for r in rows]

    def upsert_patient(self, user_id: str, data: dict[str, Any], patient_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        pid = patient_id or str(data.get("id") or uuid.uuid4()).upper()
        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, pid))
            created_at = existing["created_at"] if existing else now
            f_reg = normalize_iso(data.get("fechaRegistro") or (existing["fecha_registro"] if existing else None))
            f_prim = normalize_iso(data.get("fechaPrimeraSesion") or (existing["fecha_primera_sesion"] if existing else f_reg))
            modalidad = data.get("modalidad", "Presencial")
            if modalidad not in ("Presencial", "Online"):
                modalidad = "Presencial"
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
                    str(data["nombre"]).strip(),
                    str(data.get("rut", "")).strip(),
                    str(data.get("direccion", "")).strip(),
                    str(data.get("adultoResponsable", "")).strip(),
                    str(data.get("telefono", "")).strip(),
                    str(data.get("correo", "")).strip(),
                    max(0, int(data.get("valorSesion", 35000))),
                    modalidad,
                    f_reg,
                    f_prim,
                    1 if data.get("esActivo", True) else 0,
                    1 if data.get("esMenorDeEdad", False) else 0,
                    str(data.get("parentescoApoderado", "Madre")).strip() or "Madre",
                    str(data.get("telefonoApoderado", "")).strip(),
                    1 if data.get("boletaAOtro", False) else 0,
                    str(data.get("nombreBoleta", "")).strip(),
                    str(data.get("rutBoleta", "")).strip(),
                    str(data.get("correoBoleta", "")).strip(),
                    created_at,
                    now,
                ),
            )
            saved = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, pid))
            assert saved is not None
            return self._row_to_patient(saved)

    def delete_patient(self, user_id: str, patient_id: str) -> bool:
        with self._tx() as conn:
            cur = self._exec(conn, "DELETE FROM web_patients WHERE user_id = ? AND id = ?", (user_id, patient_id))
            return getattr(cur, "rowcount", 0) > 0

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
            "notas": row["notas"],
            "linkReunion": row["link_reunion"],
        }

    def list_appointments(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_appointments WHERE user_id = ? ORDER BY fecha DESC",
                (user_id,),
            )
            return [self._row_to_appointment(r) for r in rows]

    def find_time_conflict(
        self,
        user_id: str,
        start_iso: str,
        duration_minutes: int,
        exclude_appointment_id: Optional[str] = None,
        exclude_block_id: Optional[str] = None,
    ) -> Optional[str]:
        inicio_ts = parse_iso_timestamp(start_iso)
        fin_ts = inicio_ts + max(15, duration_minutes) * 60
        with self._tx() as conn:
            appts = self._fetchall(
                conn,
                "SELECT id, nombre_paciente, fecha, duracion, estado FROM web_appointments WHERE user_id = ?",
                (user_id,),
            )
            for a in appts:
                if a["id"] == exclude_appointment_id or a["estado"] == "Cancelada":
                    continue
                a_start = parse_iso_timestamp(a["fecha"])
                a_end = a_start + max(15, int(a["duracion"])) * 60
                if inicio_ts < a_end and a_start < fin_ts:
                    return f"Se superpone con la sesión de {a['nombre_paciente']}."

            blocks = self._fetchall(
                conn,
                "SELECT id, motivo, fecha_inicio, duracion_minutos FROM web_agenda_blocks WHERE user_id = ?",
                (user_id,),
            )
            for b in blocks:
                if b["id"] == exclude_block_id:
                    continue
                b_start = parse_iso_timestamp(b["fecha_inicio"])
                b_end = b_start + max(15, int(b["duracion_minutos"])) * 60
                if inicio_ts < b_end and b_start < fin_ts:
                    return f"Horario bloqueado ({b['motivo']})."
        return None

    def upsert_appointment(self, user_id: str, data: dict[str, Any], appointment_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        aid = appointment_id or str(data.get("id") or uuid.uuid4()).upper()
        modalidad = data.get("modalidad", "Presencial")
        if modalidad not in ("Presencial", "Online"):
            modalidad = "Presencial"
        estado = data.get("estado", "Agendada")
        if estado not in ("Agendada", "Realizada", "Cancelada"):
            estado = "Agendada"

        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, aid))
            created_at = existing["created_at"] if existing else now
            fecha = normalize_iso(data.get("fecha") or (existing["fecha"] if existing else None))
            self._exec(
                conn,
                """
                INSERT INTO web_appointments (
                    user_id, id, paciente_id, nombre_paciente, fecha, duracion,
                    modalidad, estado, notas, link_reunion, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, id) DO UPDATE SET
                    paciente_id = excluded.paciente_id,
                    nombre_paciente = excluded.nombre_paciente,
                    fecha = excluded.fecha,
                    duracion = excluded.duracion,
                    modalidad = excluded.modalidad,
                    estado = excluded.estado,
                    notas = excluded.notas,
                    link_reunion = excluded.link_reunion,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    aid,
                    str(data["pacienteID"]).upper(),
                    str(data["nombrePaciente"]).strip(),
                    fecha,
                    max(15, int(data.get("duracion", 60))),
                    modalidad,
                    estado,
                    str(data.get("notas", "")),
                    str(data.get("linkReunion", "")).strip(),
                    created_at,
                    now,
                ),
            )
            saved = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, aid))
            assert saved is not None
            return self._row_to_appointment(saved)

    def delete_appointment(self, user_id: str, appointment_id: str) -> bool:
        with self._tx() as conn:
            cur = self._exec(conn, "DELETE FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, appointment_id))
            return getattr(cur, "rowcount", 0) > 0

    def _row_to_block(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "fechaInicio": row["fecha_inicio"],
            "duracionMinutos": int(row["duracion_minutos"]),
            "motivo": row["motivo"],
            "nota": row["nota"],
        }

    def list_blocks(self, user_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = self._fetchall(
                conn,
                "SELECT * FROM web_agenda_blocks WHERE user_id = ? ORDER BY fecha_inicio DESC",
                (user_id,),
            )
            return [self._row_to_block(r) for r in rows]

    def upsert_block(self, user_id: str, data: dict[str, Any], block_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        bid = block_id or str(data.get("id") or uuid.uuid4()).upper()
        motivo = str(data.get("motivo") or "Espacio no disponible").strip() or "Espacio no disponible"
        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT * FROM web_agenda_blocks WHERE user_id = ? AND id = ?", (user_id, bid))
            created_at = existing["created_at"] if existing else now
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
            saved = self._fetchone(conn, "SELECT * FROM web_agenda_blocks WHERE user_id = ? AND id = ?", (user_id, bid))
            assert saved is not None
            return self._row_to_block(saved)

    def delete_block(self, user_id: str, block_id: str) -> bool:
        with self._tx() as conn:
            cur = self._exec(conn, "DELETE FROM web_agenda_blocks WHERE user_id = ? AND id = ?", (user_id, block_id))
            return getattr(cur, "rowcount", 0) > 0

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
            "urlPdfBoleta": row["url_pdf_boleta"],
            "retencionSII": int(row["retencion_sii"]),
            "montoBruto": int(row["monto_bruto"]),
            "tienePdfGuardado": bool(row.get("pdf_base64")),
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

    def upsert_payment(self, user_id: str, data: dict[str, Any], payment_id: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        pay_id = payment_id or str(data.get("id") or uuid.uuid4()).upper()
        with self._tx() as conn:
            existing = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, pay_id))
            created_at = existing["created_at"] if existing else now
            fecha = normalize_iso(data.get("fecha") or (existing["fecha"] if existing else None))
            cita_raw = data.get("citaID")
            cita_id = str(cita_raw).upper() if cita_raw else None
            self._exec(
                conn,
                """
                INSERT INTO web_payments (
                    user_id, id, paciente_id, nombre_paciente, cita_id, fecha, monto, medio,
                    observacion, boleta_emitida, folio_boleta, url_pdf_boleta, retencion_sii,
                    monto_bruto, pdf_base64, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    pdf_base64 = COALESCE(NULLIF(excluded.pdf_base64, ''), web_payments.pdf_base64),
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    pay_id,
                    str(data["pacienteID"]).upper(),
                    str(data["nombrePaciente"]).strip(),
                    cita_id,
                    fecha,
                    max(0, int(data["monto"])),
                    str(data.get("medio", "Transferencia bancaria")).strip(),
                    str(data.get("observacion", "")),
                    1 if data.get("boletaEmitida", False) else 0,
                    int(data["folioBoleta"]) if data.get("folioBoleta") is not None else None,
                    str(data.get("urlPdfBoleta", "")),
                    max(0, int(data.get("retencionSII", 0))),
                    max(0, int(data.get("montoBruto", 0))),
                    str(data.get("pdfBase64", existing["pdf_base64"] if existing else "")),
                    created_at,
                    now,
                ),
            )
            saved = self._fetchone(conn, "SELECT * FROM web_payments WHERE user_id = ? AND id = ?", (user_id, pay_id))
            assert saved is not None
            return self._row_to_payment(saved)

    def delete_payment(self, user_id: str, payment_id: str) -> bool:
        with self._tx() as conn:
            cur = self._exec(conn, "DELETE FROM web_payments WHERE user_id = ? AND id = ?", (user_id, payment_id))
            return getattr(cur, "rowcount", 0) > 0

    def get_patient(self, user_id: str, patient_id: str) -> Optional[dict[str, Any]]:
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_patients WHERE user_id = ? AND id = ?", (user_id, patient_id))
            return self._row_to_patient(row) if row else None

    def get_appointment(self, user_id: str, appointment_id: str) -> Optional[dict[str, Any]]:
        with self._tx() as conn:
            row = self._fetchone(conn, "SELECT * FROM web_appointments WHERE user_id = ? AND id = ?", (user_id, appointment_id))
            return self._row_to_appointment(row) if row else None

    # --- Portabilidad JSON 100% compatible con Sincronía iOS ---
    def export_ios_backup(self, user_id: str) -> dict[str, Any]:
        prof_bundle = self.get_profile(user_id)
        patients = self.list_patients(user_id)
        appts = self.list_appointments(user_id)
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
        existing_pag = {p["id"] for p in self.list_payments(user_id)}

        p_new = c_new = pag_new = 0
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

        for item in payload.get("pagos") or []:
            pay_id = str(item.get("id") or "").upper()
            if pay_id and pay_id not in existing_pag:
                self.upsert_payment(user_id, item, payment_id=pay_id)
                existing_pag.add(pay_id)
                pag_new += 1

        return {
            "pacientesNuevos": p_new,
            "citasNuevas": c_new,
            "pagosNuevos": pag_new,
            "configuracionActualizada": config_actualizada,
            "mensajeResumen": (
                f"Importación completada sin duplicados: {p_new} paciente(s), {c_new} cita(s) y {pag_new} cobro(s) añadidos."
                + (" También se completaron campos vacíos de tu perfil profesional." if config_actualizada else "")
            ),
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
