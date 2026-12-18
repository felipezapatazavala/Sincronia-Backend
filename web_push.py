from __future__ import annotations

import base64
import json
import os
import struct
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(value: str) -> bytes:
    cleaned = (value or "").strip()
    padding = "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode((cleaned + padding).encode("ascii"))


def generate_vapid_keypair() -> dict[str, str]:
    """Genera un par de claves P-256 (ECDSA) para VAPID Web Push."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return {
        "privatePem": private_pem,
        "publicKeyB64u": b64u_encode(pub_raw),
    }


def load_vapid_private_key(private_key_str: str) -> ec.EllipticCurvePrivateKey:
    raw = (private_key_str or "").strip()
    if raw.startswith("-----BEGIN"):
        loaded = serialization.load_pem_private_key(raw.encode("ascii"), password=None)
        if not isinstance(loaded, ec.EllipticCurvePrivateKey):
            raise ValueError("La clave VAPID no es EC P-256.")
        return loaded
    # Fallback base64url scalar raw de 32 bytes
    scalar = b64u_decode(raw)
    if len(scalar) != 32:
        raise ValueError("Clave VAPID privada inválida.")
    return ec.derive_private_key(int.from_bytes(scalar, "big"), ec.SECP256R1())


def get_or_create_vapid_keys(web_store: Any) -> dict[str, str]:
    """Resuelve claves VAPID desde env o las genera y persiste automáticamente en DB."""
    env_pub = (
        os.getenv("WEB_PUSH_VAPID_PUBLIC_KEY", "").strip()
        or os.getenv("VAPID_PUBLIC_KEY", "").strip()
    )
    env_priv = (
        os.getenv("WEB_PUSH_VAPID_PRIVATE_KEY", "").strip()
        or os.getenv("VAPID_PRIVATE_KEY", "").strip()
    )
    if env_pub and env_priv:
        priv_obj = load_vapid_private_key(env_priv)
        priv_pem = priv_obj.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        return {"privatePem": priv_pem, "publicKeyB64u": env_pub}

    cached_raw = web_store.get_config("vapid_keys_v1")
    if cached_raw:
        try:
            parsed = json.loads(cached_raw)
            if isinstance(parsed, dict) and parsed.get("privatePem") and parsed.get("publicKeyB64u"):
                return {
                    "privatePem": str(parsed["privatePem"]),
                    "publicKeyB64u": str(parsed["publicKeyB64u"]),
                }
        except (ValueError, TypeError):
            pass

    fresh = generate_vapid_keypair()
    web_store.set_config("vapid_keys_v1", json.dumps(fresh))
    return fresh


def build_vapid_authorization(
    *,
    endpoint: str,
    private_pem: str,
    public_key_b64u: str,
    subject: Optional[str] = None,
    ttl_seconds: int = 43200,
    now_ts: Optional[float] = None,
) -> str:
    """Construye el header Authorization `vapid t=..., k=...` conforme a RFC 8292."""
    parsed = urlparse(endpoint)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Endpoint Push inválido.")
    audience = f"{parsed.scheme}://{parsed.netloc}"
    sub_val = (
        (subject or "").strip()
        or os.getenv("WEB_PUSH_VAPID_SUBJECT", "").strip()
        or "mailto:sincroniaboletas@gmail.com"
    )
    now = int(now_ts if now_ts is not None else time.time())
    header_b64 = b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    claims_b64 = b64u_encode(
        json.dumps(
            {"aud": audience, "exp": now + max(60, min(ttl_seconds, 86400)), "sub": sub_val},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    private_key = load_vapid_private_key(private_pem)
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt_token = f"{header_b64}.{claims_b64}.{b64u_encode(raw_sig)}"
    return f"vapid t={jwt_token}, k={public_key_b64u}"


def encrypt_web_push_payload(
    *,
    payload_bytes: bytes,
    p256dh_b64u: str,
    auth_b64u: str,
    salt: Optional[bytes] = None,
    as_private_key: Optional[ec.EllipticCurvePrivateKey] = None,
) -> bytes:
    """Cifra un payload Web Push con Content-Encoding `aes128gcm` (RFC 8291)."""
    ua_public_bytes = b64u_decode(p256dh_b64u)
    auth_secret = b64u_decode(auth_b64u)
    if len(ua_public_bytes) != 65 or ua_public_bytes[0] != 0x04:
        raise ValueError("Clave pública p256dh del navegador inválida.")
    if len(auth_secret) < 12:
        raise ValueError("Secreto auth de suscripción Push inválido.")

    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public_bytes)
    eph_private = as_private_key or ec.generate_private_key(ec.SECP256R1())
    as_public_bytes = eph_private.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = eph_private.exchange(ec.ECDH(), ua_public_key)

    ikm_info = b"WebPush: info\x00" + ua_public_bytes + as_public_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=ikm_info,
    ).derive(ecdh_secret)

    salt_bytes = salt if salt is not None else os.urandom(16)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt_bytes,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt_bytes,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    header = salt_bytes + struct.pack(">I", 4096) + bytes([len(as_public_bytes)]) + as_public_bytes
    padded = payload_bytes + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, padded, None)
    return header + ciphertext


async def send_web_push_notification(
    *,
    subscription: dict[str, str],
    payload: dict[str, Any],
    vapid_private_pem: str,
    vapid_public_key_b64u: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[str, int, str]:
    """Envía una notificación Web Push cifrada; retorna (`sent`|`gone`|`error`, status_code, detail)."""
    endpoint = str(subscription.get("endpoint") or "").strip()
    p256dh = str(subscription.get("p256dh") or "").strip()
    auth = str(subscription.get("auth") or "").strip()
    if not endpoint.startswith("https://") or not p256dh or not auth:
        return "error", 400, "Suscripción Web Push incompleta o insegura."

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    encrypted_body = encrypt_web_push_payload(
        payload_bytes=body_bytes,
        p256dh_b64u=p256dh,
        auth_b64u=auth,
    )
    auth_header = build_vapid_authorization(
        endpoint=endpoint,
        private_pem=vapid_private_pem,
        public_key_b64u=vapid_public_key_b64u,
    )
    headers = {
        "Authorization": auth_header,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": "86400",
        "Urgency": "normal",
    }

    async def _post(c: httpx.AsyncClient) -> httpx.Response:
        return await c.post(endpoint, content=encrypted_body, headers=headers)

    if client is not None:
        resp = await _post(client)
    else:
        async with httpx.AsyncClient(timeout=12.0) as owned:
            resp = await _post(owned)

    if resp.status_code in (200, 201, 202):
        return "sent", resp.status_code, "ok"
    if resp.status_code in (404, 410):
        return "gone", resp.status_code, "Suscripción expirada en el navegador."
    return "error", resp.status_code, (resp.text or f"HTTP {resp.status_code}")[:200]
