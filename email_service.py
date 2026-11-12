import base64
import html
import os
from typing import Optional

import httpx

from rut_utils import formatear_rut_visual


def formatear_clp(valor: int) -> str:
    """Formatea un entero en pesos chilenos con separador de miles con punto."""
    return f"${valor:,}".replace(",", ".")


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
) -> str:
    folio_txt = f"N° {folio}" if folio > 0 else "(en verificación SII)"
    esp_linea = f"{especialidad}\n" if especialidad else ""
    pie_app = f"Descarga Sincronía en App Store: {app_store_url}\n" if app_store_url else ""

    return (
        f"Estimado(a) {receptor_mostrar},\n\n"
        f"Junto con saludar, te compartimos adjunta tu Boleta de Honorarios Electrónica Oficial {folio_txt} "
        f"emitida ante el Servicio de Impuestos Internos (SII), correspondiente a la atención de {nombre_paciente}.\n\n"
        f"--- DETALLE DEL DOCUMENTO ---\n"
        f"• Folio SII: {folio_txt}\n"
        f"• Profesional: {prof_mostrar}\n"
        f"• Paciente: {nombre_paciente}\n"
        f"• Receptor: {receptor_mostrar} (RUT: {rut_receptor_fmt})\n"
        f"• Prestación: {glosa}\n"
        f"• Total Honorarios (Bruto): {formatear_clp(monto_bruto)}\n"
        f"• Retención SII ({tasa_pct}): {formatear_clp(retencion_sii)}\n"
        f"• Total Líquido: {formatear_clp(monto_liquido)}\n"
        f"-----------------------------\n\n"
        f"Este documento adjunto en formato PDF es oficial y válido para reembolso en Isapre, Fonasa o Seguro Complementario de Salud.\n\n"
        f"Atentamente,\n\n"
        f"{prof_mostrar}\n"
        f"{esp_linea}\n"
        f"—\n"
        f"Sincronía Salud • Gestión Clínica & Emisión BHE\n"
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

    return f"""<!DOCTYPE html>
<html lang="es">
<body style="margin:0;padding:0;background-color:#F4F7F7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0F172A;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E2E8F0;">
          <tr>
            <td style="background:linear-gradient(135deg,#0D7A75,#249E8F);padding:22px 28px;color:#FFFFFF;">
              <div style="font-size:12px;letter-spacing:0.8px;text-transform:uppercase;opacity:0.9;">Boleta de Honorarios Electrónica SII</div>
              <div style="font-size:22px;font-weight:700;margin-top:4px;">Documento Oficial {esc(folio_txt)}</div>
            </td>
          </tr>
          <tr>
            <td style="padding:26px 28px;font-size:15px;line-height:1.6;color:#1E293B;">
              <p style="margin:0 0 14px;">Estimado(a) <strong>{esc(receptor_mostrar)}</strong>,</p>
              <p style="margin:0 0 20px;">
                Junto con saludar, te compartimos adjunta tu <strong>Boleta de Honorarios Electrónica Oficial ({esc(folio_txt)})</strong>
                emitida ante el Servicio de Impuestos Internos (SII), correspondiente a la atención de <strong>{esc(nombre_paciente)}</strong>.
              </p>
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;font-size:14px;">
                <tr><td style="padding:5px 0;color:#475569;">Profesional</td><td align="right" style="padding:5px 0;font-weight:600;">{esc(prof_mostrar)}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Paciente</td><td align="right" style="padding:5px 0;font-weight:600;">{esc(nombre_paciente)}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Receptor</td><td align="right" style="padding:5px 0;font-weight:600;">{esc(receptor_mostrar)} ({esc(rut_receptor_fmt)})</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Prestación</td><td align="right" style="padding:5px 0;">{esc(glosa)}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;border-top:1px solid #E2E8F0;">Total Honorarios (Bruto)</td><td align="right" style="padding:5px 0;border-top:1px solid #E2E8F0;">{esc(formatear_clp(monto_bruto))}</td></tr>
                <tr><td style="padding:5px 0;color:#475569;">Retención SII ({esc(tasa_pct)})</td><td align="right" style="padding:5px 0;">{esc(formatear_clp(retencion_sii))}</td></tr>
                <tr><td style="padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;">Total Líquido</td><td align="right" style="padding:8px 0 2px;font-weight:700;color:#0D7A75;border-top:1px solid #CBD5E1;">{esc(formatear_clp(monto_liquido))}</td></tr>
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
        detail += " (Verifica tu dominio en resend.com/domains para enviar a correos externos)."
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
) -> tuple[bool, str]:
    """Envía la boleta oficial en PDF al paciente/apoderado con copia al profesional vía Resend."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        return False, "RESEND_API_KEY no configurada; correo omitido."

    destinatario_limpio = destinatario.strip()
    if not destinatario_limpio:
        return False, "Correo del receptor vacío; correo omitido."

    remitente = os.getenv("RESEND_FROM_EMAIL", "Sincronía APP <onboarding@resend.dev>").strip()
    app_store_url = os.getenv("APP_STORE_URL", "").strip()
    receptor_mostrar = nombre_receptor.strip() or nombre_paciente.strip() or "Paciente"
    paciente_mostrar = nombre_paciente.strip() or receptor_mostrar
    prof_mostrar = nombre_profesional.strip() or "Tu Profesional de Salud"
    especialidad = profesion_profesional.strip()
    rut_fmt = formatear_rut_visual(rut_receptor)
    tasa_pct = f"{tasa_retencion * 100:.2f}%".replace(".", ",")
    folio_asunto = f"N° {folio}" if folio > 0 else "Oficial SII"

    asunto = f"Boleta de Honorarios Electrónica {folio_asunto} - {prof_mostrar}"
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
    )

    nombre_archivo = f"Boleta_Oficial_SII_{folio}.pdf" if folio > 0 else "Boleta_Oficial_SII.pdf"
    payload: dict = {
        "from": remitente,
        "to": [destinatario_limpio],
        "subject": asunto,
        "text": cuerpo_texto,
        "html": cuerpo_html,
        "attachments": [
            {
                "filename": nombre_archivo,
                "content": base64.b64encode(pdf_bytes).decode("ascii"),
            }
        ],
    }

    cc_limpio = (cc_profesional or "").strip()
    if cc_limpio and cc_limpio.lower() != destinatario_limpio.lower():
        payload["cc"] = [cc_limpio]
        payload["reply_to"] = cc_limpio

    ok, msg = await _post_resend(payload, api_key=api_key, client=client)
    if ok:
        return True, "Correo enviado exitosamente con PDF oficial adjunto."
    return False, msg


async def enviar_correo_prueba(
    destinatario: str,
    asunto: str = "Prueba de conexión Resend - Sincronía BHE",
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[bool, str]:
    """Envía un correo simple sin adjuntos para verificar la configuración de Resend."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        return False, "RESEND_API_KEY no configurada."

    remitente = os.getenv("RESEND_FROM_EMAIL", "Sincronía APP <onboarding@resend.dev>").strip()
    payload = {
        "from": remitente,
        "to": [destinatario.strip()],
        "subject": asunto,
        "text": "Conexión exitosa entre el microservicio Sincronía BHE y Resend.",
    }
    return await _post_resend(payload, api_key=api_key, client=client)
