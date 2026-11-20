import base64
import binascii
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

ANDROID_PUBLISHER_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
ANDROID_PUBLISHER_BASE = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"

VALID_PLAY_SUBSCRIPTION_STATES = frozenset({
    "SUBSCRIPTION_STATE_ACTIVE",
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
    "SUBSCRIPTION_STATE_CANCELED",
})

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
logger = logging.getLogger("uvicorn.error")


def _extract_google_error_detail(resp: Any) -> str:
    """Extrae de forma segura el motivo HTTP devuelto por Google API sin exponer credenciales."""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "").strip()
                reasons = [
                    str(item.get("reason") or "").strip()
                    for item in (err.get("errors") or [])
                    if isinstance(item, dict) and item.get("reason")
                ]
                if reasons and msg:
                    return f"{msg} [{','.join(reasons)}]"
                if msg:
                    return msg
            desc = str(payload.get("error_description") or payload.get("error") or "").strip()
            if desc:
                return desc
    except Exception:
        pass
    text = getattr(resp, "text", "")
    return str(text or "")[:240].strip()


class GooglePlayBillingError(RuntimeError):
    """Error controlado al verificar o confirmar una suscripción en Google Play Developer API."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class VerifiedPlaySubscription:
    product_id: str
    purchase_token: str
    subscription_state: str
    expiry_epoch: Optional[float]
    acknowledged: bool
    order_id: str


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def reset_token_cache() -> None:
    """Limpia el caché OAuth2 en memoria (uso en tests)."""
    _TOKEN_CACHE.clear()


def parse_service_account_json(raw_value: str) -> dict[str, Any]:
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise GooglePlayBillingError(
            503,
            "Verificación Google Play Billing pendiente (falta GOOGLE_PLAY_SERVICE_ACCOUNT_JSON).",
        )
    decoded_text = cleaned
    if not cleaned.startswith("{"):
        try:
            decoded_text = base64.b64decode(cleaned, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise GooglePlayBillingError(500, "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON tiene formato inválido.") from exc
    try:
        info = json.loads(decoded_text)
    except ValueError as exc:
        raise GooglePlayBillingError(500, "No se pudo parsear el JSON de cuenta de servicio de Google Play.") from exc
    if not isinstance(info, dict) or not info.get("client_email") or not info.get("private_key"):
        raise GooglePlayBillingError(500, "El JSON de Google Play Service Account carece de client_email o private_key.")
    return info


def _build_service_account_jwt(sa_info: dict[str, Any], now: Optional[float] = None) -> str:
    ts = int(now if now is not None else time.time())
    token_uri = str(sa_info.get("token_uri") or GOOGLE_TOKEN_URI).strip()
    header = {"alg": "RS256", "typ": "JWT"}
    if sa_info.get("private_key_id"):
        header["kid"] = str(sa_info["private_key_id"])
    claims = {
        "iss": str(sa_info["client_email"]),
        "scope": ANDROID_PUBLISHER_SCOPE,
        "aud": token_uri,
        "iat": ts,
        "exp": ts + 3600,
    }
    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}.{_b64url(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
    private_key = serialization.load_pem_private_key(
        str(sa_info["private_key"]).encode("utf-8"),
        password=None,
    )
    signature = private_key.sign(
        signing_input.encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return f"{signing_input}.{_b64url(signature)}"


async def get_android_publisher_token(sa_info: dict[str, Any]) -> str:
    client_email = str(sa_info["client_email"])
    now = time.time()
    cached = _TOKEN_CACHE.get(client_email)
    if cached and cached[1] > now + 60:
        return cached[0]

    assertion = _build_service_account_jwt(sa_info, now=now)
    token_uri = str(sa_info.get("token_uri") or GOOGLE_TOKEN_URI).strip()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            token_uri,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
    if resp.status_code != 200:
        raise GooglePlayBillingError(502, "No se pudo autenticar la cuenta de servicio ante Google OAuth2.")
    data = resp.json()
    access_token = str(data.get("access_token") or "").strip()
    if not access_token:
        raise GooglePlayBillingError(502, "Google OAuth2 no devolvió access_token válido para Play Console.")
    expires_in = int(data.get("expires_in") or 3600)
    _TOKEN_CACHE[client_email] = (access_token, now + max(120, expires_in - 60))
    return access_token


def _parse_rfc3339_epoch(raw_time: str) -> Optional[float]:
    cleaned = (raw_time or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return None


async def verify_and_acknowledge_subscription(
    *,
    product_id: str,
    purchase_token: str,
    package_name: str,
    service_account_raw: str,
    default_days: int = 31,
) -> VerifiedPlaySubscription:
    """Verifica una suscripción en Play Developer API v3 (`subscriptionsv2`) y la confirma (`acknowledge`)."""
    sa_info = parse_service_account_json(service_account_raw)
    access_token = await get_android_publisher_token(sa_info)

    verify_url = f"{ANDROID_PUBLISHER_BASE}/{package_name}/purchases/subscriptionsv2/tokens/{purchase_token}"
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(verify_url, headers=headers)
        if resp.status_code == 404:
            raise GooglePlayBillingError(404, "No se encontró el token de compra en Google Play.")
        if resp.status_code in (401, 403):
            _TOKEN_CACHE.pop(str(sa_info["client_email"]), None)
            detail_msg = _extract_google_error_detail(resp)
            logger.warning(
                "Google Play AndroidPublisher rejected request (status=%s, package=%s, client=%s): %s",
                resp.status_code,
                package_name,
                sa_info.get("client_email", ""),
                detail_msg,
            )
            raise GooglePlayBillingError(502, "Google Play Console rechazó permisos de verificación AndroidPublisher.")
        if resp.status_code != 200:
            detail_msg = _extract_google_error_detail(resp)
            logger.warning(
                "Google Play AndroidPublisher HTTP %s (package=%s): %s",
                resp.status_code,
                package_name,
                detail_msg,
            )
            raise GooglePlayBillingError(502, f"Google Play respondió HTTP {resp.status_code} al validar compra.")

        payload = resp.json()
        sub_state = str(payload.get("subscriptionState") or "").strip()
        if sub_state not in VALID_PLAY_SUBSCRIPTION_STATES:
            raise GooglePlayBillingError(409, f"La suscripción en Google Play no está vigente ({sub_state or 'desconocido'}).")

        line_items = payload.get("lineItems") or []
        matching_item: Optional[dict[str, Any]] = None
        for item in line_items:
            if isinstance(item, dict) and str(item.get("productId") or "") == product_id:
                matching_item = item
                break
        if line_items and matching_item is None:
            raise GooglePlayBillingError(409, "El purchaseToken no corresponde al plan seleccionado.")

        expiry_epoch = _parse_rfc3339_epoch(str((matching_item or {}).get("expiryTime") or ""))
        now = time.time()
        if expiry_epoch is not None and expiry_epoch <= now:
            raise GooglePlayBillingError(409, "La suscripción de Google Play ya expiró.")
        if expiry_epoch is None:
            expiry_epoch = now + max(1, default_days) * 86400

        ack_state = str(payload.get("acknowledgementState") or "").strip()
        acknowledged = ack_state == "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED"
        if ack_state == "ACKNOWLEDGEMENT_STATE_PENDING":
            ack_url = (
                f"{ANDROID_PUBLISHER_BASE}/{package_name}/purchases/subscriptions/"
                f"{product_id}/tokens/{purchase_token}:acknowledge"
            )
            ack_resp = await client.post(ack_url, headers=headers, json={})
            if ack_resp.status_code in (200, 204):
                acknowledged = True
            else:
                raise GooglePlayBillingError(502, "No se pudo confirmar (acknowledge) la suscripción en Google Play.")

    return VerifiedPlaySubscription(
        product_id=product_id,
        purchase_token=purchase_token,
        subscription_state=sub_state,
        expiry_epoch=expiry_epoch,
        acknowledged=acknowledged,
        order_id=str(payload.get("latestOrderId") or ""),
    )
