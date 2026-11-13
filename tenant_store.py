import hashlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from storekit_verifier import VerifiedEntitlement

try:
    CHILE_TZ = ZoneInfo("America/Santiago")
except ZoneInfoNotFoundError:
    CHILE_TZ = timezone.utc


def periodo_actual_chile(now_ts: Optional[float] = None) -> str:
    """Retorna YYYY-MM según hora oficial de Chile (para cierre mensual justo de cupos)."""
    ts = now_ts if now_ts is not None else time.time()
    return datetime.fromtimestamp(ts, tz=CHILE_TZ).strftime("%Y-%m")


def resolver_database_path() -> str:
    explicit = os.getenv("DATABASE_PATH", "").strip()
    if explicit:
        return explicit
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/sincronia.db"
    local_dir = Path(__file__).resolve().parent / "data"
    return str(local_dir / "sincronia.db")


@dataclass(frozen=True)
class UserRecord:
    user_id: str
    device_id: str
    rut_emisor: str
    plan: str
    plan_product_id: str
    plan_expires_at: Optional[float]
    apple_original_tx_id: str
    apple_environment: str


@dataclass(frozen=True)
class QuotaStatus:
    plan: str
    periodo: str
    limit: Optional[int]
    used: int
    remaining: Optional[int]
    can_emit: bool


class TenantStore:
    """Almacenamiento SQLite multiusuario para sesiones, suscripciones Apple, cupos e idempotencia."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or resolver_database_path()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._crear_esquema()

    def _crear_esquema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                device_id TEXT UNIQUE NOT NULL,
                rut_emisor TEXT NOT NULL DEFAULT '',
                plan TEXT NOT NULL DEFAULT 'free',
                plan_product_id TEXT NOT NULL DEFAULT '',
                plan_expires_at REAL,
                apple_original_tx_id TEXT NOT NULL DEFAULT '',
                apple_environment TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS monthly_usage (
                scope_key TEXT NOT NULL,
                periodo TEXT NOT NULL,
                emitidas INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (scope_key, periodo)
            );

            CREATE TABLE IF NOT EXISTS device_ruts (
                device_id TEXT NOT NULL,
                rut_emisor TEXT NOT NULL,
                periodo TEXT NOT NULL,
                first_seen REAL NOT NULL,
                PRIMARY KEY (device_id, rut_emisor, periodo)
            );

            CREATE TABLE IF NOT EXISTS emitted_folios (
                rut_emisor TEXT NOT NULL,
                folio INTEGER NOT NULL,
                periodo TEXT NOT NULL,
                device_id TEXT NOT NULL,
                anulada INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                PRIMARY KEY (rut_emisor, folio)
            );

            CREATE TABLE IF NOT EXISTS auth_nonces (
                nonce TEXT PRIMARY KEY,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS idempotency_records (
                tenant_key TEXT PRIMARY KEY,
                response_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS async_jobs (
                job_id TEXT PRIMARY KEY,
                owner_sub TEXT NOT NULL,
                rut_emisor TEXT NOT NULL,
                estado TEXT NOT NULL,
                resultado_json TEXT,
                expires_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def user_id_para_dispositivo(device_id: str) -> str:
        digest = hashlib.sha256(device_id.strip().lower().encode("utf-8")).hexdigest()[:24]
        return f"usr_{digest}"

    @staticmethod
    def _effective_plan(raw_plan: str, expires_at: Optional[float], now: float) -> str:
        if raw_plan == "pro" and (expires_at is None or expires_at > now):
            return "pro"
        return "free"

    def _row_to_user(self, row: sqlite3.Row, now: float) -> UserRecord:
        exp = row["plan_expires_at"]
        return UserRecord(
            user_id=row["user_id"],
            device_id=row["device_id"],
            rut_emisor=row["rut_emisor"] or "",
            plan=self._effective_plan(row["plan"], exp, now),
            plan_product_id=row["plan_product_id"] or "",
            plan_expires_at=exp,
            apple_original_tx_id=row["apple_original_tx_id"] or "",
            apple_environment=row["apple_environment"] or "",
        )

    def consume_nonce(self, nonce: str, ttl_seconds: int = 360, now_ts: Optional[float] = None) -> bool:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute("DELETE FROM auth_nonces WHERE expires_at <= ?", (now,))
            try:
                self._conn.execute(
                    "INSERT INTO auth_nonces (nonce, expires_at) VALUES (?, ?)",
                    (nonce, now + ttl_seconds),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def upsert_user_session(
        self,
        device_id: str,
        rut_emisor: str,
        entitlement: Optional[VerifiedEntitlement],
        storekit_checked: bool = True,
        now_ts: Optional[float] = None,
    ) -> UserRecord:
        now = now_ts if now_ts is not None else time.time()
        dev = device_id.strip().lower()
        rut = rut_emisor.strip()
        user_id = self.user_id_para_dispositivo(dev)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM users WHERE device_id = ?",
                    (dev,),
                ).fetchone()

                if existing is None:
                    plan = "pro" if entitlement else "free"
                    product_id = entitlement.product_id if entitlement else ""
                    expires_at = entitlement.expires_at if entitlement else None
                    orig_tx = entitlement.original_transaction_id if entitlement else ""
                    env = entitlement.environment if entitlement else ""
                    self._conn.execute(
                        """
                        INSERT INTO users (
                            user_id, device_id, rut_emisor, plan, plan_product_id,
                            plan_expires_at, apple_original_tx_id, apple_environment,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (user_id, dev, rut, plan, product_id, expires_at, orig_tx, env, now, now),
                    )
                else:
                    next_rut = rut or existing["rut_emisor"] or ""
                    if entitlement is not None:
                        plan = "pro"
                        product_id = entitlement.product_id
                        expires_at = entitlement.expires_at
                        orig_tx = entitlement.original_transaction_id
                        env = entitlement.environment
                    elif storekit_checked:
                        plan = "free"
                        product_id = ""
                        expires_at = None
                        orig_tx = existing["apple_original_tx_id"] or ""
                        env = existing["apple_environment"] or ""
                    else:
                        plan = self._effective_plan(existing["plan"], existing["plan_expires_at"], now)
                        product_id = existing["plan_product_id"] or "" if plan == "pro" else ""
                        expires_at = existing["plan_expires_at"] if plan == "pro" else None
                        orig_tx = existing["apple_original_tx_id"] or ""
                        env = existing["apple_environment"] or ""

                    self._conn.execute(
                        """
                        UPDATE users
                        SET rut_emisor = ?, plan = ?, plan_product_id = ?, plan_expires_at = ?,
                            apple_original_tx_id = ?, apple_environment = ?, updated_at = ?
                        WHERE device_id = ?
                        """,
                        (next_rut, plan, product_id, expires_at, orig_tx, env, now, dev),
                    )

                row = self._conn.execute("SELECT * FROM users WHERE device_id = ?", (dev,)).fetchone()
                self._conn.execute("COMMIT")
                assert row is not None
                return self._row_to_user(row, now)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_user_by_id(self, user_id: str, now_ts: Optional[float] = None) -> Optional[UserRecord]:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user(row, now) if row else None

    def _get_scope_usage(self, scope_key: str, periodo: str) -> int:
        row = self._conn.execute(
            "SELECT emitidas FROM monthly_usage WHERE scope_key = ? AND periodo = ?",
            (scope_key, periodo),
        ).fetchone()
        return int(row["emitidas"]) if row else 0

    def _increment_scope_usage(self, scope_key: str, periodo: str, delta: int) -> None:
        self._conn.execute(
            """
            INSERT INTO monthly_usage (scope_key, periodo, emitidas) VALUES (?, ?, MAX(0, ?))
            ON CONFLICT(scope_key, periodo)
            DO UPDATE SET emitidas = MAX(0, monthly_usage.emitidas + excluded.emitidas)
            """,
            (scope_key, periodo, delta),
        )

    def _decrement_scope_usage(self, scope_key: str, periodo: str) -> None:
        self._conn.execute(
            """
            UPDATE monthly_usage
            SET emitidas = MAX(0, emitidas - 1)
            WHERE scope_key = ? AND periodo = ?
            """,
            (scope_key, periodo),
        )

    def get_quota_status(
        self,
        device_id: str,
        rut_emisor: str,
        plan: str,
        plan_expires_at: Optional[float] = None,
        free_limit: int = 3,
        now_ts: Optional[float] = None,
    ) -> QuotaStatus:
        now = now_ts if now_ts is not None else time.time()
        periodo = periodo_actual_chile(now)
        live_plan = self._effective_plan(plan, plan_expires_at, now)
        dev_key = f"dev:{device_id.strip().lower()}" if device_id else ""
        rut_key = f"rut:{rut_emisor.strip()}" if rut_emisor.strip() else ""

        with self._lock:
            dev_used = self._get_scope_usage(dev_key, periodo) if dev_key else 0
            rut_used = self._get_scope_usage(rut_key, periodo) if rut_key else 0
            used = max(dev_used, rut_used)

        if live_plan == "pro":
            return QuotaStatus(plan="pro", periodo=periodo, limit=None, used=used, remaining=None, can_emit=True)

        remaining = max(0, free_limit - used)
        return QuotaStatus(
            plan="free",
            periodo=periodo,
            limit=free_limit,
            used=used,
            remaining=remaining,
            can_emit=used < free_limit,
        )

    def check_or_register_device_rut(
        self,
        device_id: str,
        rut_emisor: str,
        max_ruts_per_device: int,
        now_ts: Optional[float] = None,
    ) -> bool:
        now = now_ts if now_ts is not None else time.time()
        periodo = periodo_actual_chile(now)
        dev = device_id.strip().lower()
        rut = rut_emisor.strip()
        if not dev or not rut:
            return True

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                already = self._conn.execute(
                    "SELECT 1 FROM device_ruts WHERE device_id = ? AND rut_emisor = ? AND periodo = ?",
                    (dev, rut, periodo),
                ).fetchone()
                if already:
                    self._conn.execute("COMMIT")
                    return True

                count_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM device_ruts WHERE device_id = ? AND periodo = ?",
                    (dev, periodo),
                ).fetchone()
                cnt = int(count_row["cnt"]) if count_row else 0
                if cnt >= max_ruts_per_device:
                    self._conn.execute("COMMIT")
                    return False

                self._conn.execute(
                    "INSERT INTO device_ruts (device_id, rut_emisor, periodo, first_seen) VALUES (?, ?, ?, ?)",
                    (dev, rut, periodo, now),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def reserve_emission_slot(
        self,
        device_id: str,
        rut_emisor: str,
        plan: str,
        plan_expires_at: Optional[float],
        free_limit: int,
        max_ruts_per_device: int,
        now_ts: Optional[float] = None,
    ) -> tuple[bool, QuotaStatus, str]:
        now = now_ts if now_ts is not None else time.time()
        periodo = periodo_actual_chile(now)
        live_plan = self._effective_plan(plan, plan_expires_at, now)
        dev = device_id.strip().lower()
        rut = rut_emisor.strip()
        dev_key = f"dev:{dev}" if dev else ""
        rut_key = f"rut:{rut}" if rut else ""

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if dev and rut:
                    already = self._conn.execute(
                        "SELECT 1 FROM device_ruts WHERE device_id = ? AND rut_emisor = ? AND periodo = ?",
                        (dev, rut, periodo),
                    ).fetchone()
                    if not already:
                        cnt_row = self._conn.execute(
                            "SELECT COUNT(*) AS cnt FROM device_ruts WHERE device_id = ? AND periodo = ?",
                            (dev, periodo),
                        ).fetchone()
                        cnt = int(cnt_row["cnt"]) if cnt_row else 0
                        if cnt >= max_ruts_per_device:
                            self._conn.execute("COMMIT")
                            status = self.get_quota_status(dev, rut, live_plan, plan_expires_at, free_limit, now)
                            return False, status, "device_rut_limit"
                        self._conn.execute(
                            "INSERT INTO device_ruts (device_id, rut_emisor, periodo, first_seen) VALUES (?, ?, ?, ?)",
                            (dev, rut, periodo, now),
                        )

                dev_used = self._get_scope_usage(dev_key, periodo) if dev_key else 0
                rut_used = self._get_scope_usage(rut_key, periodo) if rut_key else 0
                used = max(dev_used, rut_used)

                if live_plan != "pro" and used >= free_limit:
                    self._conn.execute("COMMIT")
                    status = QuotaStatus(
                        plan="free",
                        periodo=periodo,
                        limit=free_limit,
                        used=used,
                        remaining=0,
                        can_emit=False,
                    )
                    return False, status, "quota_exceeded"

                if dev_key:
                    self._increment_scope_usage(dev_key, periodo, 1)
                if rut_key:
                    self._increment_scope_usage(rut_key, periodo, 1)

                new_used = used + 1
                self._conn.execute("COMMIT")
                if live_plan == "pro":
                    return True, QuotaStatus("pro", periodo, None, new_used, None, True), "ok"
                rem = max(0, free_limit - new_used)
                return True, QuotaStatus("free", periodo, free_limit, new_used, rem, new_used < free_limit), "ok"
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def release_emission_slot(self, device_id: str, rut_emisor: str, periodo: str) -> None:
        dev = device_id.strip().lower()
        rut = rut_emisor.strip()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if dev:
                    self._decrement_scope_usage(f"dev:{dev}", periodo)
                if rut:
                    self._decrement_scope_usage(f"rut:{rut}", periodo)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_emitted_folio(
        self,
        device_id: str,
        rut_emisor: str,
        folio: Optional[int],
        periodo: str,
        now_ts: Optional[float] = None,
    ) -> None:
        if not folio or folio <= 0 or not rut_emisor.strip():
            return
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO emitted_folios
                    (rut_emisor, folio, periodo, device_id, anulada, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (rut_emisor.strip(), int(folio), periodo, device_id.strip().lower(), now),
            )

    def revert_usage_on_annulment(
        self,
        rut_emisor: str,
        folio: int,
        now_ts: Optional[float] = None,
    ) -> bool:
        rut = rut_emisor.strip()
        if not rut or folio <= 0:
            return False
        current_period = periodo_actual_chile(now_ts)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT periodo, device_id, anulada FROM emitted_folios WHERE rut_emisor = ? AND folio = ?",
                    (rut, int(folio)),
                ).fetchone()
                if not row or int(row["anulada"]) == 1:
                    self._conn.execute("COMMIT")
                    return False

                self._conn.execute(
                    "UPDATE emitted_folios SET anulada = 1 WHERE rut_emisor = ? AND folio = ?",
                    (rut, int(folio)),
                )
                if row["periodo"] == current_period:
                    self._decrement_scope_usage(f"rut:{rut}", current_period)
                    if row["device_id"]:
                        self._decrement_scope_usage(f"dev:{row['device_id']}", current_period)
                self._conn.execute("COMMIT")
                return row["periodo"] == current_period
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # --- Idempotencia aislada por tenant ---
    def get_idempotency(self, tenant_scope: str, key: str, now_ts: Optional[float] = None) -> Optional[str]:
        now = now_ts if now_ts is not None else time.time()
        composite = f"{tenant_scope}:{key}"
        with self._lock:
            self._conn.execute("DELETE FROM idempotency_records WHERE expires_at <= ?", (now,))
            row = self._conn.execute(
                "SELECT response_json FROM idempotency_records WHERE tenant_key = ? AND expires_at > ?",
                (composite, now),
            ).fetchone()
            return row["response_json"] if row else None

    def save_idempotency(
        self,
        tenant_scope: str,
        key: str,
        response_json: str,
        ttl_seconds: int = 900,
        max_entries: int = 1000,
        now_ts: Optional[float] = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        composite = f"{tenant_scope}:{key}"
        with self._lock:
            self._conn.execute("DELETE FROM idempotency_records WHERE expires_at <= ?", (now,))
            self._conn.execute(
                "INSERT OR REPLACE INTO idempotency_records (tenant_key, response_json, expires_at) VALUES (?, ?, ?)",
                (composite, response_json, now + ttl_seconds),
            )
            self._conn.execute(
                """
                DELETE FROM idempotency_records
                WHERE tenant_key IN (
                    SELECT tenant_key FROM idempotency_records ORDER BY expires_at ASC
                    LIMIT MAX(0, (SELECT COUNT(*) FROM idempotency_records) - ?)
                )
                """,
                (max_entries,),
            )

    # --- Trabajos asíncronos aislados por propietario ---
    def create_job(
        self,
        job_id: str,
        owner_sub: str,
        rut_emisor: str,
        estado: str,
        ttl_seconds: int = 1800,
        now_ts: Optional[float] = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute("DELETE FROM async_jobs WHERE expires_at <= ?", (now,))
            self._conn.execute(
                """
                INSERT INTO async_jobs (job_id, owner_sub, rut_emisor, estado, resultado_json, expires_at, updated_at)
                VALUES (?, ?, ?, ?, NULL, ?, ?)
                """,
                (job_id, owner_sub, rut_emisor, estado, now + ttl_seconds, now),
            )

    def update_job(
        self,
        job_id: str,
        estado: str,
        resultado_json: Optional[str],
        ttl_seconds: int = 1800,
        now_ts: Optional[float] = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE async_jobs
                SET estado = ?, resultado_json = ?, expires_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (estado, resultado_json, now + ttl_seconds, now, job_id),
            )

    def get_job(self, job_id: str, now_ts: Optional[float] = None) -> Optional[dict]:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute("DELETE FROM async_jobs WHERE expires_at <= ?", (now,))
            row = self._conn.execute(
                "SELECT job_id, owner_sub, rut_emisor, estado, resultado_json FROM async_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "job_id": row["job_id"],
                "owner_sub": row["owner_sub"],
                "rut_emisor": row["rut_emisor"],
                "estado": row["estado"],
                "resultado": json.loads(row["resultado_json"]) if row["resultado_json"] else None,
            }

    def count_pending_jobs(self, owner_sub: str, now_ts: Optional[float] = None) -> int:
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._conn.execute("DELETE FROM async_jobs WHERE expires_at <= ?", (now,))
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM async_jobs WHERE owner_sub = ? AND estado = 'procesando'",
                (owner_sub,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def reset_for_tests(self) -> None:
        with self._lock:
            for table in (
                "users",
                "monthly_usage",
                "device_ruts",
                "emitted_folios",
                "auth_nonces",
                "idempotency_records",
                "async_jobs",
            ):
                self._conn.execute(f"DELETE FROM {table}")
