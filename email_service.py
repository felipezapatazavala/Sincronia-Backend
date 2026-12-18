import base64
import html
import os
from typing import Optional

import httpx

from rut_utils import formatear_rut_visual


def formatear_clp(valor: int) -> str:
    """Formatea un entero en pesos chilenos con separador de miles con punto."""
    return f"${valor:,}".replace(",", ".")


def _sanitizar_linea(texto: Optional[str]) -> str:
    """Elimina saltos de línea para prevenir inyección de cabeceras en correos."""
    if not texto:
        return ""
    return texto.replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()


def _construir_cuerpo_texto(
    receptor_mostrar: str,
    nombre_paciente: str,
    rut_receptor_fmt: str,
    prof_mostrar: str,
    especialidad: str,
    folio: int,
    monto_bruto: int,
    retencion_sii: int,
    monto_liquido: int,
    tasa_pct: str,
    glosa: str,
    app_store_url: str,
    tipo_documento: str = "bhe",
    tipo_retencion: str = "emisor",
    monto_neto: int = 0,
    monto_iva: int = 0,
) -> str:
    folio_txt = f"N° {folio}" if folio > 0 else "(en verificación SII)"
    esp_linea = f"{especialidad}\n" if especialidad else ""
    pie_app = f"Descarga Sincronía en App Store: {app_store_url}\n" if app_store_url else ""
    doc_kind = (tipo_documento or "bhe").strip().lower()
    receptor_linea = (
        f"{receptor_mostrar} (RUT: {rut_receptor_fmt})" if (rut_receptor_fmt or "").strip() else receptor_mostrar
    )

    if doc_kind == "eboleta_exenta":
        titulo_doc = "Boleta Electrónica Exenta Oficial"
        montos_txt = (
            f"• Monto Exento: {formatear_clp(monto_bruto)}\n"
            f"• IVA (Exento): $0\n"
            f"• Total Pagado: {formatear_clp(monto_bruto)}\n"
        )
    elif doc_kind == "eboleta_afecta":
        titulo_doc = "Boleta de Ventas y Servicios Electrónica Oficial"
        neto_v = monto_neto or round(monto_bruto / 1.19)
        iva_v = monto_iva if monto_iva > 0 else max(0, monto_bruto - neto_v)
        montos_txt = (
            f"• Monto Neto: {formatear_clp(neto_v)}\n"
            f"• IVA (19%): {formatear_clp(iva_v)}\n"
            f"• Total Pagado: {formatear_clp(monto_bruto)}\n"
        )
    else:
        titulo_doc = "Boleta de Honorarios Electrónica Oficial"
        if tipo_retencion == "sin_retencion" or retencion_sii == 0:
            montos_txt = (
                f"• Total Honorarios (Bruto): {formatear_clp(monto_bruto)}\n"
                f"• Retención SII (0% · Sin retención): $0\n"
                f"• Total Líquido: {formatear_clp(monto_liquido)}\n"
            )
        else:
            montos_txt = (
                f"• Total Honorarios (Bruto): {formatear_clp(monto_bruto)}\n"
                f"• Retención SII ({tasa_pct}): {formatear_clp(retencion_sii)}\n"
                f"• Total Líquido: {formatear_clp(monto_liquido)}\n"
            )

    return (
        f"Estimado(a) {receptor_mostrar},\n\n"
        f"Junto con saludar, te compartimos adjunta tu {titulo_doc} {folio_txt} "
        f"emitida ante el Servicio de Impuestos Internos (SII), correspondiente a la atención de {nombre_paciente}.\n\n"
        f"--- DETALLE DEL DOCUMENTO ---\n"
        f"• Folio SII: {folio_txt}\n"
        f"• Emisor: {prof_mostrar}\n"
        f"• Paciente: {nombre_paciente}\n"
        f"• Receptor: {receptor_linea}\n"
        f"• Prestación: {glosa}\n"
        f"{montos_txt}"
        f"-----------------------------\n\n"
        f"Este documento adjunto en formato PDF es oficial y válido para reembolso en Isapre, Fonasa o Seguro Complementario de Salud.\n\n"
        f"Atentamente,\n\n"
        f"{prof_mostrar}\n"
        f"{esp_linea}\n"
        f"—\n"
        f"Sincronía Salud • Gestión Clínica & Emisión SII\n"
        f"{pie_app}"
    )


def _construir_cuerpo_html(
    receptor_mostrar: str,
    nombre_paciente: str,
    rut_receptor_fmt: str,
    prof_mostrar: str,
    especialidad: str,
    folio: int,
    monto_bruto: int,
    retencion_sii: int,
    monto_liquido: int,
    tasa_pct: str,
    glosa: str,
    app_store_url: str,
    tipo_documento: str = "bhe",
    tipo_retencion: str = "emisor",
    monto_neto: int = 0,
    monto_iva: int = 0,
) -> str:
    esc = html.escape
    folio_txt = f"N° {folio}" if folio > 0 else "Emitida ante SII"
    esp_html = f"<div style='color:#475569;font-size:13px;'>{esc(especialidad)}</div>" if especialidad else ""
    app_link = (
        f"<p style='margin:8px 0 0;font-size:12px;'>"
        f"<a href='{esc(app_store_url)}' style='color:#0D7A75;text-decoration:none;'>Descargar Sincronía en App Store</a></p>"
        if app_store_url
        else ""
    )
    doc_kind = (tipo_documento or "bhe").strip().lower()
    receptor_html = (
        f"{esc(receptor_mostrar)} ({esc(rut_receptor_fmt)})" if (rut_receptor_fmt or "").strip() else esc(receptor_mostrar)
    )

    if doc_kind == "eboleta_exenta":
        header_label = "Boleta No Afecta o Exenta Electrónica SII"
        doc_desc = "Boleta Electrónica Exenta Oficial"
        montos_rows = (
            f"<tr><td style='padding:5px 0;color:#475569;border-top:1px solid #E2E8F0;'>Monto Exento</td><td align='right' style='padding:5px 0;border-top:1px solid #E2E8F0;'>{esc(formatear_clp(monto_bruto))}</td></tr>"
            f"<tr><td style='padding:5px 0;color:#475569;'>IVA (Exento)</td><td align='right' style='padding:5px 0;'>$0</td></tr>"
            f"<tr><td style='padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;'>Total Pagado</td><td align='right' style='padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;'>{esc(formatear_clp(monto_bruto))}</td></tr>"
        )
    elif doc_kind == "eboleta_afecta":
        header_label = "Boleta de Ventas y Servicios Electrónica SII"
        doc_desc = "Boleta de Ventas y Servicios Electrónica Oficial"
        neto_v = monto_neto or round(monto_bruto / 1.19)
        iva_v = monto_iva if monto_iva > 0 else max(0, monto_bruto - neto_v)
        montos_rows = (
            f"<tr><td style='padding:5px 0;color:#475569;border-top:1px solid #E2E8F0;'>Monto Neto</td><td align='right' style='padding:5px 0;border-top:1px solid #E2E8F0;'>{esc(formatear_clp(neto_v))}</td></tr>"
            f"<tr><td style='padding:5px 0;color:#475569;'>IVA (19%)</td><td align='right' style='padding:5px 0;'>{esc(formatear_clp(iva_v))}</td></tr>"
            f"<tr><td style='padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;'>Total Pagado</td><td align='right' style='padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;'>{esc(formatear_clp(monto_bruto))}</td></tr>"
        )
    else:
        header_label = "Boleta de Honorarios Electrónica SII"
        doc_desc = "Boleta de Honorarios Electrónica Oficial"
        ret_label = "Retención SII (0% · Sin retención)" if (tipo_retencion == "sin_retencion" or retencion_sii == 0) else f"Retención SII ({esc(tasa_pct)})"
        montos_rows = (
            f"<tr><td style='padding:5px 0;color:#475569;border-top:1px solid #E2E8F0;'>Total Honorarios (Bruto)</td><td align='right' style='padding:5px 0;border-top:1px solid #E2E8F0;'>{esc(formatear_clp(monto_bruto))}</td></tr>"
            f"<tr><td style='padding:5px 0;color:#475569;'>{ret_label}</td><td align='right' style='padding:5px 0;'>{esc(formatear_clp(retencion_sii))}</td></tr>"
            f"<tr><td style='padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;'>Total Líquido</td><td align='right' style='padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;'>{esc(formatear_clp(monto_liquido))}</td></tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="es">
<body style="margin:0;padding:0;background-color:#F4F7F7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0F172A;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E2E8F0;">
          <tr>
            <td style="background:linear-gradient(135deg,#0D7A75,#249E8F);padding:22px 28px;color:#FFFFFF;">
              <div style="font-size:12px;letter-spacing:0.8px;text-transform:uppercase;opacity:0.9;">{esc(header_label)}</div>
              <div style="font-size:22px;font-weight:700;margin-top:4px;">Documento Oficial {esc(folio_txt)}</div>
            </td>
          </tr>
          <tr>
            <td style="padding:26px 28px;font-size:15px;line-height:1.6;color:#1E293B;">
              <p style="margin:0 0 14px;">Estimado(a) <strong>{esc(receptor_mostrar)}</strong>,</p>
              <p style="margin:0 0 20px;">
                Junto con saludar, te compartimos adjunta tu <strong>{esc(doc_desc)} ({esc(folio_txt)})</strong>
                emitida ante el Servicio de Impuestos Internos (SII), correspondiente a la atención de <strong>{esc(nombre_paciente)}</strong>.
              </p>
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;font-size:14px;">
                <tr><td style="padding:5px 0;color:#475569;">Emisor</td><td align="right" style="padding:5px 0;font-weight:600;">{esc(prof_mostrar)}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Paciente</td><td align="right" style="padding:5px 0;font-weight:600;">{esc(nombre_paciente)}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Receptor</td><td align="right" style="padding:5px 0;font-weight:600;">{receptor_html}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Prestación</td><td align="right" style="padding:5px 0;">{esc(glosa)}</td></tr>
                {montos_rows}
              </table>
              <p style="margin:18px 0 0;font-size:13px;color:#475569;">
                El archivo PDF adjunto es oficial y válido para reembolsos en Isapre, Fonasa o Seguro Complementario de Salud.
              </p>
              <div style="margin-top:22px;padding-top:16px;border-top:1px solid #E2E8F0;">
                <div style="font-weight:700;color:#0F172A;">{esc(prof_mostrar)}</div>
                {esp_html}
              </div>
            </td>
          </tr>
          <tr>
            <td style="background:#F8FAFC;padding:14px 28px;border-top:1px solid #E2E8F0;font-size:12px;color:#64748B;">
              Enviado automáticamente mediante <strong>Sincronía Salud</strong>
              {app_link}
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


async def _post_gmail_apps_script(
    payload: dict,
    webhook_url: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía el correo por HTTPS vía Google Apps Script usando la propia cuenta Gmail (sin dominio ni puertos SMTP)."""
    if client is not None:
        resp = await client.post(webhook_url, json=payload, follow_redirects=True)
    else:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as managed_client:
            resp = await managed_client.post(webhook_url, json=payload)

    if not (200 <= resp.status_code < 300):
        return False, f"Error Gmail Apps Script ({resp.status_code}): {resp.text[:300]}"

    try:
        data = resp.json()
    except ValueError:
        text_lower = resp.text.lower()
        if "<!doctype html" in text_lower or "accounts.google.com" in text_lower:
            return False, "Gmail Apps Script devolvió una página de login; verifica que el despliegue esté en 'Cualquier persona'."
        return True, "Correo enviado desde Gmail."

    if isinstance(data, dict) and data.get("ok") is False:
        return False, f"Error Gmail Apps Script: {data.get('error', 'Rechazado')}"
    return True, "Correo enviado exitosamente desde tu cuenta Gmail con PDF adjunto."


async def _post_resend(
    payload: dict,
    api_key: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    endpoint = os.getenv("RESEND_API_URL", "https://api.resend.com/emails").strip()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    if client is not None:
        resp = await client.post(endpoint, headers=headers, json=payload)
    else:
        async with httpx.AsyncClient(timeout=20.0) as managed_client:
            resp = await managed_client.post(endpoint, headers=headers, json=payload)

    if 200 <= resp.status_code < 300:
        return True, "Correo enviado exitosamente."

    detail = resp.text
    if resp.status_code == 403 and "testing emails" in detail.lower():
        detail += " (Sin dominio en Resend solo envía a tu propio correo; configura GMAIL_APPS_SCRIPT_URL o verifica tu dominio)."
    return False, f"Error Resend ({resp.status_code}): {detail}"


async def enviar_boleta_por_correo(
    destinatario: str,
    cc_profesional: Optional[str],
    folio: int,
    nombre_paciente: str,
    nombre_receptor: str,
    rut_receptor: str,
    monto_bruto: int,
    retencion_sii: int,
    monto_liquido: int,
    tasa_retencion: float,
    glosa: str,
    nombre_profesional: str,
    profesion_profesional: str,
    pdf_bytes: bytes,
    client: Optional[httpx.AsyncClient] = None,
    tipo_documento: str = "bhe",
    tipo_retencion: str = "emisor",
    monto_neto: int = 0,
    monto_iva: int = 0,
) -> tuple[bool, str]:
    """Envía la boleta oficial en PDF al paciente/apoderado vía Gmail Apps Script (si está configurado) o Resend."""
    gmail_webhook = os.getenv("GMAIL_APPS_SCRIPT_URL", "").strip()
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not gmail_webhook and not api_key:
        return False, "No hay servicio de correo configurado (GMAIL_APPS_SCRIPT_URL ni RESEND_API_KEY)."

    destinatario_limpio = _sanitizar_linea(destinatario)
    if not destinatario_limpio:
        return False, "Correo del receptor vacío; correo omitido."

    remitente = _sanitizar_linea(os.getenv("RESEND_FROM_EMAIL", "Sincronía APP <onboarding@resend.dev>"))
    app_store_url = _sanitizar_linea(os.getenv("APP_STORE_URL", ""))
    receptor_mostrar = _sanitizar_linea(nombre_receptor) or _sanitizar_linea(nombre_paciente) or "Paciente"
    paciente_mostrar = _sanitizar_linea(nombre_paciente) or receptor_mostrar
    prof_mostrar = _sanitizar_linea(nombre_profesional) or "Tu Profesional de Salud"
    especialidad = _sanitizar_linea(profesion_profesional)
    rut_fmt = formatear_rut_visual(rut_receptor) if (rut_receptor or "").strip() else ""
    tasa_pct = f"{tasa_retencion * 100:.2f}%".replace(".", ",")
    folio_asunto = f"N° {folio}" if folio > 0 else "Oficial SII"
    doc_kind = (tipo_documento or "bhe").strip().lower()
    if doc_kind == "eboleta_exenta":
        asunto = _sanitizar_linea(f"Boleta Electrónica Exenta {folio_asunto} - {prof_mostrar}")
    elif doc_kind == "eboleta_afecta":
        asunto = _sanitizar_linea(f"Boleta Electrónica {folio_asunto} - {prof_mostrar}")
    else:
        asunto = _sanitizar_linea(f"Boleta de Honorarios Electrónica {folio_asunto} - {prof_mostrar}")
    cuerpo_texto = _construir_cuerpo_texto(
        receptor_mostrar=receptor_mostrar,
        nombre_paciente=paciente_mostrar,
        rut_receptor_fmt=rut_fmt,
        prof_mostrar=prof_mostrar,
        especialidad=especialidad,
        folio=folio,
        monto_bruto=monto_bruto,
        retencion_sii=retencion_sii,
        monto_liquido=monto_liquido,
        tasa_pct=tasa_pct,
        glosa=glosa,
        app_store_url=app_store_url,
        tipo_documento=doc_kind,
        tipo_retencion=tipo_retencion,
        monto_neto=monto_neto,
        monto_iva=monto_iva,
    )
    cuerpo_html = _construir_cuerpo_html(
        receptor_mostrar=receptor_mostrar,
        nombre_paciente=paciente_mostrar,
        rut_receptor_fmt=rut_fmt,
        prof_mostrar=prof_mostrar,
        especialidad=especialidad,
        folio=folio,
        monto_bruto=monto_bruto,
        retencion_sii=retencion_sii,
        monto_liquido=monto_liquido,
        tasa_pct=tasa_pct,
        glosa=glosa,
        app_store_url=app_store_url,
        tipo_documento=doc_kind,
        tipo_retencion=tipo_retencion,
        monto_neto=monto_neto,
        monto_iva=monto_iva,
    )

    nombre_archivo = f"Boleta_Oficial_SII_{folio}.pdf" if folio > 0 else "Boleta_Oficial_SII.pdf"
    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
    cc_limpio = _sanitizar_linea(cc_profesional)
    incluir_cc = bool(cc_limpio and cc_limpio.lower() != destinatario_limpio.lower())

    if gmail_webhook:
        gmail_payload = {
            "secret": os.getenv("GMAIL_APPS_SCRIPT_SECRET", "").strip(),
            "to": destinatario_limpio,
            "cc": cc_limpio if incluir_cc else "",
            "replyTo": cc_limpio if incluir_cc else "",
            "senderName": prof_mostrar,
            "subject": asunto,
            "text": cuerpo_texto,
            "html": cuerpo_html,
            "filename": nombre_archivo,
            "pdfBase64": pdf_b64,
        }
        return await _post_gmail_apps_script(gmail_payload, webhook_url=gmail_webhook, client=client)

    payload: dict = {
        "from": remitente,
        "to": [destinatario_limpio],
        "subject": asunto,
        "text": cuerpo_texto,
        "html": cuerpo_html,
        "attachments": [
            {
                "filename": nombre_archivo,
                "content": pdf_b64,
            }
        ],
    }

    if incluir_cc:
        payload["cc"] = [cc_limpio]
        payload["reply_to"] = cc_limpio
    else:
        reply_to_fallback = _sanitizar_linea(os.getenv("RESEND_REPLY_TO", ""))
        if reply_to_fallback:
            payload["reply_to"] = reply_to_fallback

    ok, msg = await _post_resend(payload, api_key=api_key, client=client)
    if ok:
        return True, "Correo enviado exitosamente con PDF oficial adjunto."
    return False, msg


async def enviar_correo_prueba(
    destinatario: str,
    asunto: str = "Prueba de conexión - Sincronía BHE",
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía un correo simple sin adjuntos para verificar la configuración de Gmail Apps Script o Resend."""
    dest_limpio = _sanitizar_linea(destinatario)
    asunto_limpio = _sanitizar_linea(asunto) or "Prueba de conexión - Sincronía BHE"
    return await _despachar_correo_simple(
        destinatario=dest_limpio,
        asunto=asunto_limpio,
        cuerpo_texto="Conexión exitosa entre el microservicio Sincronía BHE y tu servicio de correo.",
        cuerpo_html="<p>Conexión exitosa entre el microservicio <strong>Sincronía BHE</strong> y tu servicio de correo.</p>",
        sender_name="Sincronía Salud",
        client=client,
    )


async def _despachar_correo_simple(
    destinatario: str,
    asunto: str,
    cuerpo_texto: str,
    cuerpo_html: str,
    sender_name: str,
    reply_to: str = "",
    metadata_extra: Optional[dict] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Despacha un correo sin adjuntos vía Gmail Apps Script o Resend."""
    gmail_webhook = os.getenv("GMAIL_APPS_SCRIPT_URL", "").strip()
    if gmail_webhook:
        gmail_payload: dict = {
            "secret": os.getenv("GMAIL_APPS_SCRIPT_SECRET", "").strip(),
            "to": destinatario,
            "cc": "",
            "replyTo": reply_to,
            "senderName": sender_name,
            "subject": asunto,
            "text": cuerpo_texto,
            "html": cuerpo_html,
            "filename": "",
            "pdfBase64": "",
        }
        if metadata_extra:
            gmail_payload.update(metadata_extra)
        return await _post_gmail_apps_script(gmail_payload, webhook_url=gmail_webhook, client=client)

    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        return False, "No hay servicio de correo configurado (GMAIL_APPS_SCRIPT_URL ni RESEND_API_KEY)."

    remitente = _sanitizar_linea(os.getenv("RESEND_FROM_EMAIL", "Sincronía APP <onboarding@resend.dev>"))
    payload: dict = {
        "from": remitente,
        "to": [destinatario],
        "subject": asunto,
        "text": cuerpo_texto,
        "html": cuerpo_html,
    }
    if reply_to:
        payload["reply_to"] = reply_to
    return await _post_resend(payload, api_key=api_key, client=client)


async def enviar_consulta_soporte(
    nombre: str,
    correo_usuario: str,
    motivo: str,
    mensaje: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía una consulta del formulario web de soporte sin exponer correos en el frontend."""
    raw_soporte = _sanitizar_linea(os.getenv("SOPORTE_EMAIL", ""))
    if raw_soporte.lower() == "soporte@appsincronia.cl":
        raw_soporte = ""
    raw_reply = _sanitizar_linea(os.getenv("RESEND_REPLY_TO", ""))
    if raw_reply.lower() == "soporte@appsincronia.cl":
        raw_reply = ""
    dest_soporte = raw_soporte or raw_reply or "sincroniaboletas@gmail.com"

    nombre_limpio = _sanitizar_linea(nombre) or "Usuario Sincronía"
    correo_limpio = _sanitizar_linea(correo_usuario)
    motivo_limpio = _sanitizar_linea(motivo) or "Soporte Técnico"
    mensaje_limpio = mensaje.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()

    esc = html.escape
    mensaje_html = esc(mensaje_limpio).replace("\n", "<br>")
    asunto = _sanitizar_linea(f"[Sincronía Soporte] {motivo_limpio} — {nombre_limpio}")
    cuerpo_texto = (
        f"Nueva consulta recibida desde el formulario de Soporte de Sincronía\n\n"
        f"• Nombre: {nombre_limpio}\n"
        f"• Correo para responder: {correo_limpio}\n"
        f"• Motivo: {motivo_limpio}\n\n"
        f"--- MENSAJE ---\n"
        f"{mensaje_limpio}\n"
    )
    cuerpo_html = (
        "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:20px;'>"
        "<div style='max-width:600px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;overflow:hidden;'>"
        "<div style='background:linear-gradient(135deg,#8525DE,#D94690);padding:18px 24px;color:#FFFFFF;'>"
        "<div style='font-size:12px;text-transform:uppercase;letter-spacing:0.8px;opacity:0.9;'>Sincronía • Formulario Web</div>"
        f"<div style='font-size:19px;font-weight:700;margin-top:4px;'>{esc(motivo_limpio)}</div>"
        "</div>"
        "<div style='padding:22px 24px;font-size:14px;line-height:1.6;'>"
        f"<p style='margin:0 0 8px;'><strong>Nombre:</strong> {esc(nombre_limpio)}</p>"
        f"<p style='margin:0 0 8px;'><strong>Responder a:</strong> {esc(correo_limpio)}</p>"
        f"<p style='margin:0 0 16px;'><strong>Motivo:</strong> {esc(motivo_limpio)}</p>"
        "<div style='background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;color:#1E293B;'>"
        f"{mensaje_html}"
        "</div></div></div></body></html>"
    )

    ok, detail = await _despachar_correo_simple(
        destinatario=dest_soporte,
        asunto=asunto,
        cuerpo_texto=cuerpo_texto,
        cuerpo_html=cuerpo_html,
        sender_name="Sincronía Soporte",
        reply_to=correo_limpio,
        metadata_extra={
            "tipo": "soporte",
            "nombre": nombre_limpio,
            "motivo": motivo_limpio,
            "mensaje": mensaje_limpio,
        },
        client=client,
    )
    if ok:
        return True, "Consulta enviada a Soporte."
    return False, detail


async def enviar_codigo_acceso_email(
    destinatario: str,
    codigo: str,
    expiracion_minutos: int = 15,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía un código OTP de 6 dígitos para iniciar sesión o vincular cuenta entre iOS y Web."""
    dest_limpio = _sanitizar_linea(destinatario)
    codigo_limpio = _sanitizar_linea(codigo)
    if not dest_limpio or not codigo_limpio:
        return False, "Destinatario o código de acceso inválido."

    esc = html.escape
    asunto = f"Tu código de acceso a Sincronía: {codigo_limpio}"
    cuerpo_texto = (
        f"Hola,\n\n"
        f"Usa este código de 6 dígitos para iniciar sesión en Sincronía (iPhone, Web o Android):\n\n"
        f"  {codigo_limpio}\n\n"
        f"Este código vence en {expiracion_minutos} minutos. Si no solicitaste este acceso, ignora este correo.\n\n"
        f"Equipo Sincronía"
    )
    cuerpo_html = (
        "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:24px;'>"
        "<div style='max-width:520px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;overflow:hidden;'>"
        "<div style='background:linear-gradient(135deg,#8525DE,#D94690);padding:20px 24px;color:#FFFFFF;'>"
        "<div style='font-size:12px;text-transform:uppercase;letter-spacing:0.8px;opacity:0.9;'>Sincronía • Acceso Multiplataforma</div>"
        "<div style='font-size:20px;font-weight:700;margin-top:4px;'>Tu código de verificación</div>"
        "</div>"
        "<div style='padding:24px;font-size:14px;line-height:1.6;'>"
        "<p style='margin:0 0 14px;'>Ingresa este código en Sincronía (iPhone, Web o Android) para iniciar sesión y sincronizar tu consulta:</p>"
        f"<div style='text-align:center;margin:18px 0;padding:16px;background:#F5F3FF;border:1px solid #DDD6FE;border-radius:12px;font-size:30px;font-weight:800;letter-spacing:6px;color:#6D28D9;'>{esc(codigo_limpio)}</div>"
        f"<p style='margin:0 0 8px;color:#475569;font-size:13px;'>Válido por <strong>{expiracion_minutos} minutos</strong> y de un solo uso.</p>"
        "<p style='margin:0;color:#64748B;font-size:12px;'>Nunca compartas este código. Si no lo pediste, puedes ignorar este mensaje con tranquilidad.</p>"
        "</div></div></body></html>"
    )

    ok, detail = await _despachar_correo_simple(
        destinatario=dest_limpio,
        asunto=asunto,
        cuerpo_texto=cuerpo_texto,
        cuerpo_html=cuerpo_html,
        sender_name="Sincronía",
        metadata_extra={
            "tipo": "auth_otp",
            "codigo": codigo_limpio,
        },
        client=client,
    )
    if ok:
        return True, "Código de acceso enviado al correo."
    return False, detail


async def enviar_mensaje_paciente_email(
    *,
    destinatario: str,
    asunto: str,
    mensaje: str,
    nombre_profesional: str,
    reply_to: str = "",
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía recordatorios, confirmaciones de cita o detalles de cobro por correo desde la Web App."""
    dest_limpio = _sanitizar_linea(destinatario)
    asunto_limpio = _sanitizar_linea(asunto) or "Notificación de Sesión - Sincronía"
    prof_mostrar = _sanitizar_linea(nombre_profesional) or "Tu Profesional Sincronía"
    reply_limpio = _sanitizar_linea(reply_to)
    cuerpo_limpio = mensaje.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()
    if not dest_limpio or not cuerpo_limpio:
        return False, "Destinatario o contenido del mensaje vacío."

    esc = html.escape
    cuerpo_html_body = esc(cuerpo_limpio).replace("\n", "<br>")
    cuerpo_html = (
        "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:24px;'>"
        "<div style='max-width:560px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;overflow:hidden;'>"
        "<div style='background:linear-gradient(135deg,#8525DE,#D94690);padding:18px 24px;color:#FFFFFF;'>"
        f"<div style='font-size:12px;text-transform:uppercase;letter-spacing:0.8px;opacity:0.9;'>{esc(prof_mostrar)}</div>"
        f"<div style='font-size:18px;font-weight:700;margin-top:4px;'>{esc(asunto_limpio)}</div>"
        "</div>"
        "<div style='padding:22px 24px;font-size:14px;line-height:1.65;color:#1E293B;'>"
        f"{cuerpo_html_body}"
        "</div>"
        "<div style='padding:12px 24px;background:#F8FAFC;border-top:1px solid #E2E8F0;font-size:12px;color:#64748B;'>"
        "Enviado mediante <strong>Sincronía Salud</strong>"
        "</div></div></body></html>"
    )
    return await _despachar_correo_simple(
        destinatario=dest_limpio,
        asunto=asunto_limpio,
        cuerpo_texto=cuerpo_limpio,
        cuerpo_html=cuerpo_html,
        sender_name=prof_mostrar,
        reply_to=reply_limpio,
        client=client,
    )


async def enviar_notificacion_reserva_publica(
    *,
    evento: str,
    destinatario_paciente: str,
    correo_profesional: str,
    nombre_profesional: str,
    especialidad: str,
    nombre_paciente: str,
    rut_paciente: str,
    telefono_paciente: str,
    servicio: str,
    precio: int,
    fecha_texto: str,
    hora_texto: str,
    duracion_min: int,
    modalidad: str,
    ubicacion_o_link: str,
    manage_url: str = "",
    google_calendar_url: str = "",
    ics_url: str = "",
    datos_transferencia: str = "",
    notas: str = "",
    notificar_profesional: bool = True,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía confirmación/reagendamiento/cancelación al paciente y aviso opcional al profesional."""
    esc = html.escape
    prof_mostrar = _sanitizar_linea(nombre_profesional) or "Profesional Sincronía"
    pac_mostrar = _sanitizar_linea(nombre_paciente) or "Paciente"
    srv_mostrar = _sanitizar_linea(servicio) or "Sesión Profesional"
    reply_prof = _sanitizar_linea(correo_profesional)
    dest_pac = _sanitizar_linea(destinatario_paciente)

    if evento == "cancelled":
        titulo_pac = "Reserva cancelada"
        subtitulo_pac = "Tu hora clínica ha sido liberada"
        asunto_pac = f"Reserva cancelada ({fecha_texto} {hora_texto}) - {prof_mostrar}"
        asunto_prof = f"Reserva online cancelada: {pac_mostrar} ({fecha_texto} {hora_texto})"
    elif evento == "rescheduled":
        titulo_pac = "Reserva reagendada"
        subtitulo_pac = "Se actualizó el horario de tu sesión"
        asunto_pac = f"Cita reagendada: {fecha_texto} {hora_texto} - {prof_mostrar}"
        asunto_prof = f"Reserva online reagendada: {pac_mostrar} ({fecha_texto} {hora_texto})"
    else:
        titulo_pac = "Reserva confirmada"
        subtitulo_pac = "Tu sesión quedó agendada correctamente"
        asunto_pac = f"Cita confirmada: {fecha_texto} {hora_texto} - {prof_mostrar}"
        asunto_prof = f"Nueva reserva online: {pac_mostrar} ({fecha_texto} {hora_texto})"

    ok_pac = False
    detalle_pac = ""
    if dest_pac:
        botones_html = ""
        if evento != "cancelled":
            links_cal = []
            if google_calendar_url:
                links_cal.append(
                    f"<a href='{esc(google_calendar_url)}' style='display:inline-block;background:#8525DE;color:#FFFFFF;text-decoration:none;font-weight:700;padding:10px 16px;border-radius:10px;margin:4px 8px 4px 0;font-size:13px;'>Agregar a Google Calendar</a>"
                )
            if ics_url:
                links_cal.append(
                    f"<a href='{esc(ics_url)}' style='display:inline-block;background:#F3E8FF;color:#6B21A8;text-decoration:none;font-weight:700;padding:10px 16px;border-radius:10px;margin:4px 8px 4px 0;font-size:13px;'>Apple Calendar / .ics</a>"
                )
            if manage_url:
                links_cal.append(
                    f"<a href='{esc(manage_url)}' style='display:inline-block;background:#F8FAFC;color:#0F172A;border:1px solid #CBD5E1;text-decoration:none;font-weight:600;padding:9px 14px;border-radius:10px;margin:4px 0;font-size:13px;'>Reagendar o cancelar</a>"
                )
            if links_cal:
                botones_html = f"<div style='margin-top:18px;'>{''.join(links_cal)}</div>"

        transfer_html = ""
        if datos_transferencia and evento != "cancelled":
            transfer_html = (
                "<div style='margin-top:16px;padding:12px 14px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;font-size:13px;'>"
                "<strong>Datos para transferencia bancaria (opcional según acuerdo con tu profesional):</strong><br>"
                f"{esc(datos_transferencia).replace(chr(10), '<br>')}"
                "</div>"
            )

        ubic_label = "Enlace de sesión Online" if modalidad == "Online" else "Dirección"
        ubic_row = (
            f"<tr><td style='padding:6px 0;color:#64748B;'>{ubic_label}</td><td style='padding:6px 0;font-weight:600;'>{esc(ubicacion_o_link)}</td></tr>"
            if ubicacion_o_link and evento != "cancelled"
            else ""
        )
        precio_row = (
            f"<tr><td style='padding:6px 0;color:#64748B;'>Arancel referencial</td><td style='padding:6px 0;font-weight:600;'>${precio:,} CLP</td></tr>".replace(",", ".")
            if precio > 0 and evento != "cancelled"
            else ""
        )
        esp_txt = f" · {esc(especialidad)}" if especialidad else ""

        cuerpo_html_pac = (
            "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:24px;'>"
            "<div style='max-width:580px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;overflow:hidden;'>"
            "<div style='background:linear-gradient(135deg,#8525DE,#D94690);padding:20px 24px;color:#FFFFFF;'>"
            f"<div style='font-size:12px;text-transform:uppercase;letter-spacing:0.8px;opacity:0.9;'>{esc(prof_mostrar)}{esp_txt}</div>"
            f"<div style='font-size:20px;font-weight:800;margin-top:4px;'>{esc(titulo_pac)}</div>"
            f"<div style='font-size:13px;opacity:0.92;margin-top:2px;'>{esc(subtitulo_pac)}</div>"
            "</div>"
            "<div style='padding:22px 24px;font-size:14px;line-height:1.6;color:#1E293B;'>"
            f"<p style='margin-top:0;'>Hola <strong>{esc(pac_mostrar)}</strong>,</p>"
            "<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
            f"<tr><td style='padding:6px 0;color:#64748B;width:150px;'>Prestación</td><td style='padding:6px 0;font-weight:600;'>{esc(srv_mostrar)}</td></tr>"
            f"<tr><td style='padding:6px 0;color:#64748B;'>Fecha y hora</td><td style='padding:6px 0;font-weight:700;color:#6B21A8;'>{esc(fecha_texto)} · {esc(hora_texto)} hrs ({duracion_min} min)</td></tr>"
            f"<tr><td style='padding:6px 0;color:#64748B;'>Modalidad</td><td style='padding:6px 0;font-weight:600;'>{esc(modalidad)}</td></tr>"
            f"{ubic_row}{precio_row}"
            "</table>"
            f"{transfer_html}{botones_html}"
            "</div>"
            "<div style='padding:12px 24px;background:#F8FAFC;border-top:1px solid #E2E8F0;font-size:12px;color:#64748B;'>"
            "Agenda gestionada con <strong>Sincronía Salud</strong>"
            "</div></div></body></html>"
        )
        texto_lines = [
            f"Hola {pac_mostrar},",
            f"{titulo_pac}: {srv_mostrar} con {prof_mostrar}.",
            f"Fecha y hora: {fecha_texto} a las {hora_texto} hrs ({duracion_min} min) - Modalidad: {modalidad}.",
        ]
        if ubicacion_o_link and evento != "cancelled":
            texto_lines.append(f"{ubic_label}: {ubicacion_o_link}")
        if datos_transferencia and evento != "cancelled":
            texto_lines.append(f"\nDatos transferencia:\n{datos_transferencia}")
        if manage_url and evento != "cancelled":
            texto_lines.append(f"\nGestionar, reagendar o cancelar: {manage_url}")
        ok_pac, detalle_pac = await _despachar_correo_simple(
            destinatario=dest_pac,
            asunto=_sanitizar_linea(asunto_pac),
            cuerpo_texto="\n".join(texto_lines),
            cuerpo_html=cuerpo_html_pac,
            sender_name=prof_mostrar,
            reply_to=reply_prof,
            client=client,
        )

    if notificar_profesional and reply_prof and reply_prof.lower() != dest_pac.lower():
        notas_row = f"<br><strong>Notas del paciente:</strong> {esc(notas)}" if notas else ""
        cuerpo_prof_html = (
            "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:24px;'>"
            "<div style='max-width:560px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;padding:22px 24px;font-size:14px;line-height:1.6;'>"
            f"<h2 style='margin-top:0;color:#6B21A8;'>{esc(asunto_prof)}</h2>"
            f"<p><strong>Paciente:</strong> {esc(pac_mostrar)}"
            f"{f' (RUT {esc(rut_paciente)})' if rut_paciente else ''}<br>"
            f"<strong>Correo:</strong> {esc(dest_pac) or 'No indicado'} · <strong>Teléfono:</strong> {esc(telefono_paciente) or 'No indicado'}<br>"
            f"<strong>Servicio:</strong> {esc(srv_mostrar)} ({modalidad}, {duracion_min} min)<br>"
            f"<strong>Fecha y hora:</strong> {esc(fecha_texto)} · {esc(hora_texto)} hrs{notas_row}</p>"
            "<p style='color:#64748B;font-size:12px;margin-bottom:0;'>La cita ya fue agregada a tu agenda de Sincronía (Web, iPhone y Google Calendar si está conectado).</p>"
            "</div></body></html>"
        )
        cuerpo_prof_txt = (
            f"{asunto_prof}\n"
            f"Paciente: {pac_mostrar} {f'(RUT {rut_paciente})' if rut_paciente else ''}\n"
            f"Contacto: {dest_pac} | {telefono_paciente}\n"
            f"Servicio: {srv_mostrar} ({modalidad}, {duracion_min} min)\n"
            f"Horario: {fecha_texto} {hora_texto} hrs\n"
            f"{f'Notas: {notas}' if notas else ''}"
        )
        try:
            await _despachar_correo_simple(
                destinatario=reply_prof,
                asunto=_sanitizar_linea(asunto_prof),
                cuerpo_texto=cuerpo_prof_txt,
                cuerpo_html=cuerpo_prof_html,
                sender_name="Sincronía Agenda Pública",
                reply_to=dest_pac,
                client=client,
            )
        except Exception as exc:
            print(f"Fallo no bloqueante enviando aviso de reserva pública al profesional: {exc}", flush=True)

    return ok_pac, detalle_pac


async def enviar_invitacion_evaluacion_post_cita(
    *,
    destinatario_paciente: str,
    correo_profesional: str,
    nombre_profesional: str,
    especialidad: str,
    nombre_paciente: str,
    servicio: str,
    fecha_texto: str,
    hora_texto: str,
    review_url: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía invitación automática al paciente después de finalizada su sesión para evaluar al profesional."""
    esc = html.escape
    dest_pac = _sanitizar_linea(destinatario_paciente)
    if not dest_pac or not review_url:
        return False, "Falta correo del paciente o URL de evaluación."

    prof_mostrar = _sanitizar_linea(nombre_profesional) or "Profesional Sincronía"
    pac_mostrar = _sanitizar_linea(nombre_paciente) or "Paciente"
    srv_mostrar = _sanitizar_linea(servicio) or "Sesión Profesional"
    reply_prof = _sanitizar_linea(correo_profesional)
    esp_txt = f" · {esc(especialidad)}" if especialidad else ""

    asunto = _sanitizar_linea(f"¿Cómo fue tu sesión con {prof_mostrar}?")
    cuerpo_html = (
        "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:24px;'>"
        "<div style='max-width:580px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;overflow:hidden;'>"
        "<div style='background:linear-gradient(135deg,#8525DE,#D94690);padding:20px 24px;color:#FFFFFF;'>"
        f"<div style='font-size:12px;text-transform:uppercase;letter-spacing:0.8px;opacity:0.9;'>{esc(prof_mostrar)}{esp_txt}</div>"
        "<div style='font-size:20px;font-weight:800;margin-top:4px;'>¿Cómo fue tu atención?</div>"
        "<div style='font-size:13px;opacity:0.92;margin-top:2px;'>Tu opinión nos ayuda a seguir mejorando</div>"
        "</div>"
        "<div style='padding:22px 24px;font-size:14px;line-height:1.6;color:#1E293B;'>"
        f"<p style='margin-top:0;'>Hola <strong>{esc(pac_mostrar)}</strong>,</p>"
        f"<p>Esperamos que tu sesión de <strong>{esc(srv_mostrar)}</strong> ({esc(fecha_texto)} a las {esc(hora_texto)} hrs) haya sido una buena experiencia.</p>"
        "<p>Si tienes 30 segundos, puedes calificar tu atención de 1 a 5 estrellas y dejar un comentario (puedes elegir mostrarte de forma anónima o con iniciales; el profesional aprobará la publicación).</p>"
        f"<div style='margin:20px 0;'><a href='{esc(review_url)}' style='display:inline-block;background:linear-gradient(135deg,#8525DE,#D94690);color:#FFFFFF;text-decoration:none;font-weight:800;padding:12px 20px;border-radius:12px;font-size:14px;'>★ Evaluar mi sesión (1 a 5 estrellas)</a></div>"
        "<p style='font-size:12px;color:#64748B;margin-bottom:0;'>Enlace directo y privado asociado únicamente a tu sesión.</p>"
        "</div>"
        "<div style='padding:12px 24px;background:#F8FAFC;border-top:1px solid #E2E8F0;font-size:12px;color:#64748B;'>"
        "Agenda gestionada con <strong>Sincronía Salud</strong>"
        "</div></div></body></html>"
    )
    cuerpo_txt = (
        f"Hola {pac_mostrar},\n\n"
        f"Esperamos que tu sesión de {srv_mostrar} con {prof_mostrar} ({fecha_texto} {hora_texto} hrs) haya sido una buena experiencia.\n\n"
        f"Puedes calificar tu atención de 1 a 5 estrellas y dejar un comentario aquí:\n{review_url}\n\n"
        "Tu privacidad está protegida: puedes elegir aparecer con iniciales o como Paciente verificado.\n"
    )
    return await _despachar_correo_simple(
        destinatario=dest_pac,
        asunto=asunto,
        cuerpo_texto=cuerpo_txt,
        cuerpo_html=cuerpo_html,
        sender_name=prof_mostrar,
        reply_to=reply_prof,
        client=client,
    )


async def enviar_aviso_nueva_evaluacion_profesional(
    *,
    correo_profesional: str,
    nombre_profesional: str,
    nombre_paciente: str,
    display_name: str,
    rating: int,
    comment: str,
    private_feedback: str,
    servicio: str,
    app_url: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Avisa al profesional que recibió una evaluación nueva pendiente de aprobación."""
    dest_prof = _sanitizar_linea(correo_profesional)
    if not dest_prof:
        return False, "Profesional sin correo."
    esc = html.escape
    stars_txt = "★" * max(1, min(5, int(rating))) + "☆" * max(0, 5 - max(1, min(5, int(rating))))
    pac_mostrar = _sanitizar_linea(nombre_paciente) or "Paciente"
    alias_mostrar = _sanitizar_linea(display_name) or "Paciente verificado"
    srv_mostrar = _sanitizar_linea(servicio) or "Sesión Profesional"

    asunto = _sanitizar_linea(f"Nueva evaluación pendiente de aprobación ({rating}★) - {pac_mostrar}")
    comment_block = (
        f"<p><strong>Comentario para publicar:</strong><br>«{esc(comment)}»</p>"
        if comment
        else "<p style='color:#64748B;'><em>El paciente no escribió comentario público.</em></p>"
    )
    priv_block = (
        f"<div style='margin:12px 0;padding:12px 14px;background:#FAF5FF;border:1px solid #E9D5FF;border-radius:10px;'>"
        f"<strong>Sugerencia privada solo para ti:</strong><br>{esc(private_feedback)}</div>"
        if private_feedback
        else ""
    )
    cuerpo_html = (
        "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8FAFC;padding:24px;'>"
        "<div style='max-width:560px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:16px;padding:22px 24px;font-size:14px;line-height:1.6;'>"
        f"<h2 style='margin-top:0;color:#6B21A8;'>Nueva evaluación recibida · {stars_txt} ({rating}/5)</h2>"
        f"<p><strong>Paciente:</strong> {esc(pac_mostrar)} (se mostraría como <strong>{esc(alias_mostrar)}</strong>)<br>"
        f"<strong>Prestación:</strong> {esc(srv_mostrar)}<br>"
        f"<strong>Estado actual:</strong> Pendiente de tu aprobación</p>"
        f"{comment_block}{priv_block}"
        f"<p><a href='{esc(app_url)}' style='display:inline-block;background:#8525DE;color:#FFFFFF;text-decoration:none;font-weight:700;padding:10px 16px;border-radius:10px;'>Revisar y aprobar en Mi Consulta</a></p>"
        "<p style='color:#64748B;font-size:12px;margin-bottom:0;'>Esta evaluación no aparecerá en tu página pública hasta que la apruebes en Sincronía.</p>"
        "</div></body></html>"
    )
    cuerpo_txt = (
        f"Nueva evaluación pendiente de aprobación ({rating}/5)\n"
        f"Paciente: {pac_mostrar} (alias público: {alias_mostrar})\n"
        f"Servicio: {srv_mostrar}\n"
        f"Comentario público: {comment or '(sin comentario)'}\n"
        f"{f'Feedback privado: {private_feedback}' if private_feedback else ''}\n\n"
        f"Revísala y apruébala aquí: {app_url}\n"
    )
    return await _despachar_correo_simple(
        destinatario=dest_prof,
        asunto=asunto,
        cuerpo_texto=cuerpo_txt,
        cuerpo_html=cuerpo_html,
        sender_name="Sincronía Agenda Pública",
        reply_to="",
        client=client,
    )


async def enviar_recordatorio_inactividad_48h(
    *,
    destinatario: str,
    nombre_profesional: str,
    asunto: str,
    titulo: str,
    mensaje_principal: str,
    pasos_sugeridos: list[str],
    cta_texto: str,
    cta_url: str,
    unsubscribe_url: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía recordatorio de reactivación tras 48h sin uso en Sincronía (Email)."""
    dest = _sanitizar_linea(destinatario)
    if not dest:
        return False, "Cuenta sin correo."
    esc = html.escape
    prof_mostrar = _sanitizar_linea(nombre_profesional) or "Hola"
    saludo = f"Hola, {prof_mostrar}" if prof_mostrar.lower() != "hola" else "Hola"
    pasos_limpios = [_sanitizar_linea(p) for p in pasos_sugeridos if _sanitizar_linea(p)][:4]
    pasos_html = "".join(
        f"<li style='margin-bottom:6px;'>{esc(p)}</li>" for p in pasos_limpios
    )
    lista_html = (
        f"<ul style='margin:14px 0 18px;padding-left:20px;color:#334155;'>{pasos_html}</ul>"
        if pasos_html
        else ""
    )
    cuerpo_html = (
        "<!DOCTYPE html><html lang='es'><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#0F172A;background:#F8F7FC;padding:24px;'>"
        "<div style='max-width:560px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:18px;overflow:hidden;'>"
        "<div style='background:linear-gradient(135deg,#8525DE 0%,#B040D0 55%,#F06060 100%);padding:20px 24px;color:#FFFFFF;'>"
        "<div style='font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;opacity:0.9;'>Sincronía · Gestión Clínica</div>"
        f"<h2 style='margin:6px 0 0;font-size:20px;line-height:1.3;'>{esc(titulo)}</h2>"
        "</div>"
        "<div style='padding:22px 24px;font-size:14px;line-height:1.6;'>"
        f"<p style='margin-top:0;'>{esc(saludo)},</p>"
        f"<p>{esc(mensaje_principal)}</p>"
        f"{lista_html}"
        f"<p style='margin:20px 0;'><a href='{esc(cta_url)}' style='display:inline-block;background:#8525DE;color:#FFFFFF;text-decoration:none;font-weight:700;padding:12px 20px;border-radius:12px;'>{esc(cta_texto)}</a></p>"
        "<p style='color:#64748B;font-size:12px;margin:18px 0 0;border-top:1px solid #E2E8F0;padding-top:14px;'>"
        "Recibes este recordatorio porque pasaron más de 48 horas sin actividad en tu consulta Sincronía. "
        f"<a href='{esc(unsubscribe_url)}' style='color:#6B21A8;'>Desactivar estos recordatorios</a> · "
        "También puedes administrarlos en Mi Consulta → Notificaciones."
        "</p>"
        "</div></div></body></html>"
    )
    pasos_txt = "\n".join(f"- {p}" for p in pasos_limpios)
    cuerpo_txt = (
        f"{saludo},\n\n"
        f"{titulo}\n\n"
        f"{mensaje_principal}\n\n"
        + (f"{pasos_txt}\n\n" if pasos_txt else "")
        + f"{cta_texto}: {cta_url}\n\n"
        + f"Desactivar recordatorios por inactividad: {unsubscribe_url}\n"
    )
    return await _despachar_correo_simple(
        destinatario=dest,
        asunto=_sanitizar_linea(asunto),
        cuerpo_texto=cuerpo_txt,
        cuerpo_html=cuerpo_html,
        sender_name="Sincronía",
        reply_to="",
        client=client,
    )
