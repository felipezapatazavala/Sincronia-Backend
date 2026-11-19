import base64
import binascii
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

DEFAULT_BUNDLE_ID = "com.felipe.consulta360"
PRO_PRODUCT_IDS = frozenset({
    "com.felipe.consulta360.pro.anual",
    "com.felipe.consulta360.pro.semestral",
    "com.felipe.consulta360.pro.mensual",
})
APPLE_ROOT_G3_SHA256 = bytes.fromhex(
    "63343ABFB89A6A03EBB57E9B3F5FA7BE7C4F5C756F3017B3A8C488C3653E9179"
)
DEFAULT_ROOT_CERT_PATH = Path(__file__).resolve().parent / "certs" / "apple_root_g3.pem"


class StoreKitVerificationError(ValueError):
    """Error al verificar criptográficamente una transacción JWS de StoreKit 2."""


@dataclass(frozen=True)
class VerifiedEntitlement:
    product_id: str
    bundle_id: str
    environment: str
    original_transaction_id: str
    transaction_id: str
    expires_at: Optional[float]


@dataclass(frozen=True)
class VerifiedAppleNotification:
    notification_uuid: str
    notification_type: str
    subtype: str
    environment: str
    bundle_id: str
    signed_at: Optional[float]
    product_id: str
    original_transaction_id: str
    transaction_id: str
    purchase_at: Optional[float]
    expires_at: Optional[float]
    revocation_date: Optional[float]
    auto_renew_status: Optional[int]
    auto_renew_product_id: str
    expiration_intent: Optional[int]
    price_milliunits: Optional[int]
    currency: str
    offer_type: Optional[int] = None
    offer_identifier: str = ""
    transaction_reason: str = ""


_APPLE_OFFER_TYPE_LABELS = {
    1: "Oferta introductoria",
    2: "Oferta promocional",
    3: "Código de oferta / promo",
    4: "Oferta win-back",
    5: "Oferta de retención",
}


def describir_origen_oferta_apple(
    offer_type: Optional[int],
    offer_identifier: str = "",
    price_milliunits: Optional[int] = None,
    notification_type: str = "",
) -> str:
    """Describe en español legible si una suscripción Apple proviene de pago directo o de un código/oferta."""
    if notification_type == "TEST":
        return "Prueba Apple"
    if offer_type is not None:
        base = _APPLE_OFFER_TYPE_LABELS.get(int(offer_type), f"Oferta tipo {offer_type}")
        ident = (offer_identifier or "").strip()
        return f"{base} ({ident})" if ident else base
    if price_milliunits == 0:
        return "Sin cobro ($0)"
    if price_milliunits is not None and price_milliunits > 0:
        return "Pago directo"
    return "Estándar (sin oferta)"


def _b64url_decode(segment: str) -> bytes:
    if not segment:
        raise StoreKitVerificationError("Segmento JWS vacío.")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise StoreKitVerificationError("Segmento base64url JWS malformado.") from exc


def _load_trusted_roots(root_cert_pem: Optional[bytes] = None) -> list[x509.Certificate]:
    if root_cert_pem is None:
        if not DEFAULT_ROOT_CERT_PATH.exists():
            raise StoreKitVerificationError("Certificado raíz Apple Root CA - G3 no encontrado.")
        root_cert_pem = DEFAULT_ROOT_CERT_PATH.read_bytes()

    roots: list[x509.Certificate] = []
    marker = b"-----END CERTIFICATE-----"
    for chunk in root_cert_pem.split(marker):
        chunk = chunk.strip()
        if b"-----BEGIN CERTIFICATE-----" in chunk:
            roots.append(x509.load_pem_x509_certificate(chunk + b"\n" + marker + b"\n"))
    if not roots:
        raise StoreKitVerificationError("No se pudieron cargar certificados raíz confiables.")
    return roots


def _parse_x5c_chain(x5c_entries: list[str]) -> list[x509.Certificate]:
    if not isinstance(x5c_entries, list) or len(x5c_entries) < 2:
        raise StoreKitVerificationError("La cadena x5c de Apple JWS es inválida o insuficiente.")

    certs: list[x509.Certificate] = []
    for entry in x5c_entries:
        if not isinstance(entry, str) or not entry.strip():
            raise StoreKitVerificationError("Certificado vacío dentro de x5c.")
        clean = "".join(entry.split())
        padded = clean + "=" * (-len(clean) % 4)
        try:
            der = base64.b64decode(padded, validate=True)
            certs.append(x509.load_der_x509_certificate(der))
        except Exception as exc:
            raise StoreKitVerificationError("Certificado X.509 en x5c inválido.") from exc
    return certs


def _verify_cert_chain(
    certs: list[x509.Certificate],
    trusted_roots: list[x509.Certificate],
    effective_dt: datetime,
    now_dt: datetime,
) -> None:
    for idx, cert in enumerate(certs):
        if not (cert.not_valid_before_utc <= effective_dt <= cert.not_valid_after_utc):
            raise StoreKitVerificationError("Certificado de firma fuera de su ventana de vigencia.")
        if idx > 0:
            try:
                bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
                if not bc.ca:
                    raise StoreKitVerificationError("Certificado intermedio x5c no tiene flag CA.")
            except x509.ExtensionNotFound as exc:
                raise StoreKitVerificationError("Certificado intermedio x5c sin BasicConstraints.") from exc

    for idx in range(len(certs) - 1):
        try:
            certs[idx].verify_directly_issued_by(certs[idx + 1])
        except Exception as exc:
            raise StoreKitVerificationError("La cadena de certificados x5c de Apple no es válida.") from exc

    top_cert = certs[-1]
    top_fp = top_cert.fingerprint(hashes.SHA256())
    for root in trusted_roots:
        if not (root.not_valid_before_utc <= now_dt <= root.not_valid_after_utc):
            continue
        if top_fp == root.fingerprint(hashes.SHA256()):
            return
        try:
            top_cert.verify_directly_issued_by(root)
            return
        except Exception:
            continue

    raise StoreKitVerificationError("La cadena x5c no está respaldada por Apple Root CA - G3.")


def _verify_es256_signature(
    leaf_cert: x509.Certificate,
    signing_input: bytes,
    signature_bytes: bytes,
) -> None:
    pub_key = leaf_cert.public_key()
    if not isinstance(pub_key, ec.EllipticCurvePublicKey) or not isinstance(pub_key.curve, ec.SECP256R1):
        raise StoreKitVerificationError("La llave pública Apple JWS no corresponde a ECDSA P-256.")

    if len(signature_bytes) != 64:
        raise StoreKitVerificationError("Longitud inválida de firma ES256.")

    r = int.from_bytes(signature_bytes[:32], "big")
    s = int.from_bytes(signature_bytes[32:], "big")
    der_sig = encode_dss_signature(r, s)
    try:
        pub_key.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise StoreKitVerificationError("Firma criptográfica ES256 inválida.") from exc


def _ms_to_epoch(raw_ms: object) -> Optional[float]:
    if isinstance(raw_ms, (int, float)) and raw_ms > 0:
        return float(raw_ms) / 1000.0
    return None


def _decodificar_jws_sin_verificar(jws_token: str) -> tuple[dict, dict, str, str, str]:
    token = (jws_token or "").strip()
    parts = token.split(".")
    if len(parts) != 3:
        raise StoreKitVerificationError("Formato JWS inválido (se esperan 3 segmentos).")

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreKitVerificationError("Header o payload JSON JWS ilegible.") from exc

    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise StoreKitVerificationError("Estructura JWS inesperada.")
    return header, payload, header_b64, payload_b64, sig_b64


def _verificar_firma_jws_apple(
    header: dict,
    payload: dict,
    header_b64: str,
    payload_b64: str,
    sig_b64: str,
    trusted_root_pem: Optional[bytes] = None,
    now_ts: Optional[float] = None,
) -> float:
    now = now_ts if now_ts is not None else time.time()
    now_dt = datetime.fromtimestamp(now, tz=timezone.utc)

    if header.get("alg") != "ES256":
        raise StoreKitVerificationError("Algoritmo JWS requerido: ES256.")

    certs = _parse_x5c_chain(header.get("x5c") or [])
    roots = _load_trusted_roots(trusted_root_pem)

    signed_ts = _ms_to_epoch(payload.get("signedDate"))
    effective_dt = now_dt
    if signed_ts is not None:
        if signed_ts > now + 300:
            raise StoreKitVerificationError("Fecha signedDate del JWS está en el futuro.")
        effective_dt = datetime.fromtimestamp(signed_ts, tz=timezone.utc)

    _verify_cert_chain(certs, roots, effective_dt=effective_dt, now_dt=now_dt)
    signature_bytes = _b64url_decode(sig_b64)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    _verify_es256_signature(certs[0], signing_input, signature_bytes)
    return now


def _verificar_y_decodificar_jws_apple(
    jws_token: str,
    trusted_root_pem: Optional[bytes] = None,
    now_ts: Optional[float] = None,
) -> dict:
    header, payload, header_b64, payload_b64, sig_b64 = _decodificar_jws_sin_verificar(jws_token)
    _verificar_firma_jws_apple(
        header=header,
        payload=payload,
        header_b64=header_b64,
        payload_b64=payload_b64,
        sig_b64=sig_b64,
        trusted_root_pem=trusted_root_pem,
        now_ts=now_ts,
    )
    return payload


def verificar_transaccion_storekit(
    jws_token: str,
    expected_bundle_id: Optional[str] = None,
    valid_product_ids: Iterable[str] = PRO_PRODUCT_IDS,
    trusted_root_pem: Optional[bytes] = None,
    allow_xcode_test: Optional[bool] = None,
    now_ts: Optional[float] = None,
) -> VerifiedEntitlement:
    """Verifica criptográficamente un Transaction.jwsRepresentation de StoreKit 2."""
    header, payload, header_b64, payload_b64, sig_b64 = _decodificar_jws_sin_verificar(jws_token)

    now = now_ts if now_ts is not None else time.time()
    if allow_xcode_test is None:
        allow_xcode_test = os.getenv("ALLOW_XCODE_STOREKIT_TEST", "").strip().lower() == "true"

    environment = str(payload.get("environment") or "").strip()
    is_xcode_env = environment == "Xcode"

    if is_xcode_env:
        if not allow_xcode_test:
            raise StoreKitVerificationError("Transacciones locales de Xcode deshabilitadas en producción.")
    else:
        if environment not in {"Production", "Sandbox"}:
            raise StoreKitVerificationError("Ambiente StoreKit no reconocido en JWS.")
        _verificar_firma_jws_apple(
            header=header,
            payload=payload,
            header_b64=header_b64,
            payload_b64=payload_b64,
            sig_b64=sig_b64,
            trusted_root_pem=trusted_root_pem,
            now_ts=now,
        )

    expected_bundle = (expected_bundle_id or os.getenv("APPLE_BUNDLE_ID", DEFAULT_BUNDLE_ID)).strip()
    bundle_id = str(payload.get("bundleId") or "").strip()
    if bundle_id != expected_bundle:
        raise StoreKitVerificationError("Bundle ID del recibo StoreKit no coincide con Sincronía.")

    product_id = str(payload.get("productId") or "").strip()
    allowed_products = set(valid_product_ids)
    if product_id not in allowed_products:
        raise StoreKitVerificationError("El producto del recibo no corresponde a Sincronía PRO.")

    if payload.get("revocationDate") is not None:
        raise StoreKitVerificationError("La suscripción fue revocada por Apple.")

    expires_ms = payload.get("expiresDate")
    if not isinstance(expires_ms, (int, float)):
        raise StoreKitVerificationError("El recibo no incluye expiresDate de suscripción.")
    expires_at = float(expires_ms) / 1000.0
    if expires_at <= now:
        raise StoreKitVerificationError("La suscripción StoreKit se encuentra expirada.")

    return VerifiedEntitlement(
        product_id=product_id,
        bundle_id=bundle_id,
        environment=environment,
        original_transaction_id=str(payload.get("originalTransactionId") or ""),
        transaction_id=str(payload.get("transactionId") or ""),
        expires_at=expires_at,
    )


def verificar_notificacion_apple_v2(
    signed_payload: str,
    expected_bundle_id: Optional[str] = None,
    trusted_root_pem: Optional[bytes] = None,
    now_ts: Optional[float] = None,
) -> VerifiedAppleNotification:
    """Verifica criptográficamente un webhook signedPayload de App Store Server Notifications V2."""
    now = now_ts if now_ts is not None else time.time()
    outer = _verificar_y_decodificar_jws_apple(
        signed_payload,
        trusted_root_pem=trusted_root_pem,
        now_ts=now,
    )

    notification_uuid = str(outer.get("notificationUUID") or "").strip()
    notification_type = str(outer.get("notificationType") or "").strip()
    subtype = str(outer.get("subtype") or "").strip()
    if not notification_uuid:
        raise StoreKitVerificationError("Notificación Apple sin notificationUUID.")
    if not notification_type:
        raise StoreKitVerificationError("Notificación Apple sin notificationType.")

    data = outer.get("data")
    if not isinstance(data, dict):
        raise StoreKitVerificationError("Notificación Apple sin objeto data válido.")

    expected_bundle = (expected_bundle_id or os.getenv("APPLE_BUNDLE_ID", DEFAULT_BUNDLE_ID)).strip()
    bundle_id = str(data.get("bundleId") or "").strip()
    if bundle_id != expected_bundle:
        raise StoreKitVerificationError("Bundle ID de notificación Apple no coincide con Sincronía.")

    environment = str(data.get("environment") or "").strip()
    if environment not in {"Production", "Sandbox"}:
        raise StoreKitVerificationError("Ambiente StoreKit no reconocido en notificación Apple.")

    tx_payload: dict = {}
    signed_tx = data.get("signedTransactionInfo")
    if isinstance(signed_tx, str) and signed_tx.strip():
        tx_payload = _verificar_y_decodificar_jws_apple(
            signed_tx,
            trusted_root_pem=trusted_root_pem,
            now_ts=now,
        )
        tx_bundle = str(tx_payload.get("bundleId") or "").strip()
        if tx_bundle != expected_bundle:
            raise StoreKitVerificationError("Bundle ID en signedTransactionInfo no coincide con Sincronía.")

    renewal_payload: dict = {}
    signed_renewal = data.get("signedRenewalInfo")
    if isinstance(signed_renewal, str) and signed_renewal.strip():
        renewal_payload = _verificar_y_decodificar_jws_apple(
            signed_renewal,
            trusted_root_pem=trusted_root_pem,
            now_ts=now,
        )

    raw_auto_renew = renewal_payload.get("autoRenewStatus")
    auto_renew_status = int(raw_auto_renew) if isinstance(raw_auto_renew, (int, float)) else None
    raw_exp_intent = renewal_payload.get("expirationIntent")
    expiration_intent = int(raw_exp_intent) if isinstance(raw_exp_intent, (int, float)) else None
    raw_price = tx_payload.get("price")
    price_milliunits = int(raw_price) if isinstance(raw_price, (int, float)) else None
    raw_offer_type = tx_payload.get("offerType")
    offer_type = int(raw_offer_type) if isinstance(raw_offer_type, (int, float)) else None

    return VerifiedAppleNotification(
        notification_uuid=notification_uuid,
        notification_type=notification_type,
        subtype=subtype,
        environment=str(tx_payload.get("environment") or environment).strip(),
        bundle_id=bundle_id,
        signed_at=_ms_to_epoch(outer.get("signedDate")),
        product_id=str(tx_payload.get("productId") or "").strip(),
        original_transaction_id=str(
            tx_payload.get("originalTransactionId") or renewal_payload.get("originalTransactionId") or ""
        ).strip(),
        transaction_id=str(tx_payload.get("transactionId") or "").strip(),
        purchase_at=_ms_to_epoch(tx_payload.get("purchaseDate")),
        expires_at=_ms_to_epoch(tx_payload.get("expiresDate")),
        revocation_date=_ms_to_epoch(tx_payload.get("revocationDate")),
        auto_renew_status=auto_renew_status,
        auto_renew_product_id=str(renewal_payload.get("autoRenewProductId") or "").strip(),
        expiration_intent=expiration_intent,
        price_milliunits=price_milliunits,
        currency=str(tx_payload.get("currency") or "").strip(),
        offer_type=offer_type,
        offer_identifier=str(tx_payload.get("offerIdentifier") or "").strip(),
        transaction_reason=str(tx_payload.get("transactionReason") or "").strip(),
    )


def seleccionar_mejor_entitlement(
    jws_tokens: Iterable[str],
    expected_bundle_id: Optional[str] = None,
    trusted_root_pem: Optional[bytes] = None,
    allow_xcode_test: Optional[bool] = None,
    now_ts: Optional[float] = None,
) -> Optional[VerifiedEntitlement]:
    """Evalúa todos los recibos JWS enviados y devuelve el plan PRO vigente de mayor duración."""
    mejor: Optional[VerifiedEntitlement] = None
    for token in jws_tokens:
        if not isinstance(token, str) or not token.strip():
            continue
        try:
            ent = verificar_transaccion_storekit(
                jws_token=token,
                expected_bundle_id=expected_bundle_id,
                trusted_root_pem=trusted_root_pem,
                allow_xcode_test=allow_xcode_test,
                now_ts=now_ts,
            )
        except StoreKitVerificationError:
            continue

        if mejor is None or (ent.expires_at or 0.0) > (mejor.expires_at or 0.0):
            mejor = ent
    return mejor
