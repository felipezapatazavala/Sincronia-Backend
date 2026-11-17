import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException

from tenant_store import TenantStore

_EMAIL_RE = re.compile(r"^[^@\s<>\"';\\]+@[^@\s<>\"';\\]+\.[^@\s<>\"';\\]{2,}$")


class AuthError(HTTPException):
    """Error HTTP de autenticación/autorización."""


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    user_id: str
    device_id: str
    rut_emisor: str
    plan: str
    plan_expires_at: Optional[float]
    is_admin: bool
    auth_mode: str

    @property
    def rate_key(self) -> str:
        return f"u:{self.user_id}" if self.user_id else "admin"

    def tenant_scope(self, rut_emisor_fmt: str) -> str:
        base = self.user_id if not self.is_admin and self.user_id else "admin"
        return f"{base}:{rut_emisor_fmt}"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise ValueError("Base64url inválido") from exc


def crear_jwt_sesion(
    user_id: str,
    device_id: str,
    rut_emisor: str,
    plan: str,
    plan_expires_at: Optional[float],
    secret: str,
    ttl_seconds: int = 43200,
    now_ts: Optional[float] = None,
) -> tuple[str, float]:
    now = int(now_ts if now_ts is not None else time.time())
    exp = now + ttl_seconds
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user_id,
        "dev": device_id,
        "rut": rut_emisor,
        "plan": plan,
        "pexp": plan_expires_at,
        "iat": now,
        "exp": exp,
        "jti": uuid.uuid4().hex,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}", float(exp)


def verificar_jwt_sesion(token: str, secret: str, now_ts: Optional[float] = None) -> dict:
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise ValueError("JWT malformado")

    header_b64, payload_b64, sig_b64 = parts
    header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise ValueError("Algoritmo JWT no permitido")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    provided_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise ValueError("Firma JWT inválida")

    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    if not isinstance(payload, dict) or not payload.get("sub"):
        raise ValueError("Payload JWT inválido")

    now = now_ts if now_ts is not None else time.time()
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or float(exp) <= now:
        raise ValueError("Token JWT expirado")
    return payload


def calcular_hmac_handshake(secret: str, device_id: str, timestamp: int, nonce: str) -> str:
    msg = f"{device_id.strip().lower()}:{timestamp}:{nonce.strip()}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verificar_handshake_app(
    store: TenantStore,
    device_id: str,
    x_sincronia_timestamp: Optional[str],
    x_sincronia_nonce: Optional[str],
    x_sincronia_signature: Optional[str],
    now_ts: Optional[float] = None,
) -> None:
    secret = os.getenv("APP_HANDSHAKE_SECRET", "").strip()
    allow_insecure = os.getenv("ALLOW_INSECURE_NO_AUTH", "").strip().lower() == "true"
    if not secret:
        if allow_insecure:
            return
        raise HTTPException(
            status_code=503,
            detail="APP_HANDSHAKE_SECRET no configurado en el servidor.",
        )

    ts_raw = (x_sincronia_timestamp or "").strip()
    nonce = (x_sincronia_nonce or "").strip()
    sig = (x_sincronia_signature or "").strip().lower()

    if not ts_raw or not nonce or not sig:
        raise HTTPException(status_code=401, detail="Faltan cabeceras de verificación de la app.")
    if len(nonce) < 12 or len(nonce) > 128:
        raise HTTPException(status_code=401, detail="Nonce de verificación inválido.")

    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Timestamp de verificación inválido.") from exc

    now = now_ts if now_ts is not None else time.time()
    if abs(now - ts_val) > 300:
        raise HTTPException(status_code=401, detail="Solicitud de sesión expirada; revisa el reloj del dispositivo.")

    expected = calcular_hmac_handshake(secret, device_id=device_id, timestamp=ts_val, nonce=nonce)
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=401, detail="Firma de aplicación inválida.")

    if not store.consume_nonce(nonce, ttl_seconds=360, now_ts=now):
        raise HTTPException(status_code=401, detail="Nonce reutilizado; solicitud rechazada.")


def _extraer_bearer(authorization: Optional[str]) -> str:
    if not authorization:
        return ""
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def autenticar_admin(
    x_admin_key: Optional[str],
    x_api_key: Optional[str],
    authorization: Optional[str],
) -> None:
    admin_key = os.getenv("ADMIN_API_KEY", "").strip()
    fallback_api = os.getenv("API_SECRET_KEY", "").strip()
    expected = admin_key or fallback_api
    allow_insecure = os.getenv("ALLOW_INSECURE_NO_AUTH", "").strip().lower() == "true"

    if not expected:
        if allow_insecure:
            return
        raise HTTPException(
            status_code=503,
            detail="ADMIN_API_KEY / API_SECRET_KEY no configurada en el servidor.",
        )

    provided = (x_admin_key or "").strip() or (x_api_key or "").strip() or _extraer_bearer(authorization)
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Credencial administrativa inválida o ausente.")


def autenticar_bhe(
    store: TenantStore,
    x_api_key: Optional[str],
    authorization: Optional[str],
    x_admin_key: Optional[str],
    now_ts: Optional[float] = None,
    web_store: Optional[object] = None,
) -> AuthenticatedPrincipal:
    now = now_ts if now_ts is not None else time.time()
    bearer = _extraer_bearer(authorization)
    jwt_secret = os.getenv("JWT_SECRET_KEY", "").strip()
    admin_key = os.getenv("ADMIN_API_KEY", "").strip()
    api_secret = os.getenv("API_SECRET_KEY", "").strip()
    allow_legacy_raw = os.getenv("ALLOW_LEGACY_API_KEY", "").strip().lower()
    allow_insecure = os.getenv("ALLOW_INSECURE_NO_AUTH", "").strip().lower() == "true"

    # 1. Autenticación multiusuario mediante JWT Bearer
    if bearer and bearer.count(".") == 2:
        if not jwt_secret:
            raise HTTPException(status_code=503, detail="JWT_SECRET_KEY no configurada en el servidor.")
        try:
            claims = verificar_jwt_sesion(bearer, secret=jwt_secret, now_ts=now)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=f"Sesión inválida o expirada: {exc}.") from exc

        sub = str(claims["sub"])
        user = store.get_user_by_id(sub, now_ts=now)
        if user is not None:
            return AuthenticatedPrincipal(
                user_id=user.user_id,
                device_id=user.device_id,
                rut_emisor=user.rut_emisor,
                plan=user.plan,
                plan_expires_at=user.plan_expires_at,
                is_admin=False,
                auth_mode="jwt",
            )

        if web_store is not None and hasattr(web_store, "get_account_by_id"):
            web_user = web_store.get_account_by_id(sub, now_ts=now)
            if web_user is not None:
                return AuthenticatedPrincipal(
                    user_id=web_user.user_id,
                    device_id=web_user.device_scope_id,
                    rut_emisor=str(claims.get("rut") or ""),
                    plan=web_user.plan,
                    plan_expires_at=web_user.plan_expires_at,
                    is_admin=False,
                    auth_mode="web_jwt",
                )

        # Respaldo seguro si la BD fue recreada en redeploy sin volumen persistente
        raw_plan = str(claims.get("plan") or "free")
        pexp = claims.get("pexp")
        live_plan = "pro" if raw_plan == "pro" and (pexp is None or float(pexp) > now) else "free"
        return AuthenticatedPrincipal(
            user_id=sub,
            device_id=str(claims.get("dev") or ""),
            rut_emisor=str(claims.get("rut") or ""),
            plan=live_plan,
            plan_expires_at=float(pexp) if pexp is not None else None,
            is_admin=False,
            auth_mode="jwt",
        )

    # 2. Llave administrativa explícita (soporte / pruebas internas)
    provided_key = (x_admin_key or "").strip() or (x_api_key or "").strip() or bearer
    if admin_key and provided_key and hmac.compare_digest(provided_key, admin_key):
        return AuthenticatedPrincipal(
            user_id="admin",
            device_id="",
            rut_emisor="",
            plan="pro",
            plan_expires_at=None,
            is_admin=True,
            auth_mode="admin_key",
        )

    # 3. Compatibilidad opcional con API_SECRET_KEY estática (solo transición o testing legacy)
    legacy_allowed = (allow_legacy_raw == "true") or (not jwt_secret and allow_legacy_raw != "false")
    if legacy_allowed and api_secret:
        if provided_key and hmac.compare_digest(provided_key, api_secret):
            return AuthenticatedPrincipal(
                user_id="legacy-admin",
                device_id="",
                rut_emisor="",
                plan="pro",
                plan_expires_at=None,
                is_admin=True,
                auth_mode="legacy_api_key",
            )

    if not jwt_secret and not api_secret and not admin_key:
        if allow_insecure:
            return AuthenticatedPrincipal(
                user_id="dev-local",
                device_id="dev-local",
                rut_emisor="",
                plan="pro",
                plan_expires_at=None,
                is_admin=True,
                auth_mode="insecure_dev",
            )
        raise HTTPException(
            status_code=503,
            detail="Autenticación no configurada en el servidor (JWT_SECRET_KEY / API_SECRET_KEY).",
        )

    raise HTTPException(status_code=401, detail="API Key o token de sesión inválido o ausente.")


def limpiar_y_validar_texto_linea(valor: str, campo: str) -> str:
    if "\r" in valor or "\n" in valor or "\x00" in valor:
        raise HTTPException(status_code=422, detail=f"El campo '{campo}' contiene caracteres de salto de línea inválidos.")
    return valor.strip()


def validar_email_opcional(correo: str, campo: str) -> str:
    limpio = limpiar_y_validar_texto_linea(correo, campo)
    if not limpio:
        return ""
    if len(limpio) > 254 or not _EMAIL_RE.match(limpio):
        raise HTTPException(status_code=422, detail=f"El formato de '{campo}' no es un correo válido.")
    return limpio
