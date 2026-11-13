/**
 * Google Apps Script para enviar Boletas de Honorarios Electrónicas (con PDF adjunto)
 * directamente desde tu cuenta Gmail gratuita, SIN comprar dominio y SIN puertos SMTP.
 *
 * Pasos de instalación (2 minutos):
 * 1. Entra a https://script.google.com con tu cuenta Gmail y crea un "Nuevo proyecto".
 * 2. Pega todo este código en el editor (reemplazando cualquier contenido previo).
 * 3. Opcional pero recomendado: cambia "CAMBIA_ESTE_SECRETO" por una clave propia
 *    y pon esa misma clave en Railway -> Variables -> GMAIL_APPS_SCRIPT_SECRET.
 * 4. Haz clic en "Implementar" -> "Nueva implementación":
 *    - Tipo: "Aplicación web"
 *    - Ejecutar como: "Yo (tu correo Gmail)"
 *    - Quién tiene acceso: "Cualquier persona"
 * 5. Autoriza los permisos de Gmail que te pedirá Google y copia la URL ".../exec".
 * 6. Pega esa URL en Railway -> Variables -> GMAIL_APPS_SCRIPT_URL.
 */

const SECRET_TOKEN = "CAMBIA_ESTE_SECRETO";
// Opcional: si deseas guardar además cada consulta del formulario de soporte en una hoja de Google Sheets,
// pega aquí el ID de la hoja (ej. lo que va entre /d/ y /edit en la URL de Google Sheets).
const SOPORTE_SHEET_ID = "";

function doPost(e) {
  try {
    const raw = (e && e.postData && e.postData.contents) ? e.postData.contents : "{}";
    const data = JSON.parse(raw);

    if (SECRET_TOKEN && SECRET_TOKEN !== "CAMBIA_ESTE_SECRETO" && data.secret !== SECRET_TOKEN) {
      return jsonResponse({ ok: false, error: "Token secreto inválido." });
    }

    let recipient = data.to || "";
    if (recipient === "__PROPIO__") {
      recipient = Session.getEffectiveUser().getEmail();
    }

    if (data.tipo === "soporte" && SOPORTE_SHEET_ID) {
      try {
        const sheet = SpreadsheetApp.openById(SOPORTE_SHEET_ID).getSheets()[0];
        sheet.appendRow([
          new Date(),
          data.nombre || "",
          data.replyTo || "",
          data.motivo || "",
          data.mensaje || ""
        ]);
      } catch (_sheetErr) {
        // Si falla el registro opcional en Sheets, igual enviamos el correo de soporte.
      }
    }

    if (!recipient) {
      return jsonResponse({ ok: false, error: "Falta correo destinatario." });
    }

    const options = {};
    if (data.html) options.htmlBody = data.html;
    if (data.cc) options.cc = data.cc;
    if (data.replyTo) options.replyTo = data.replyTo;
    if (data.senderName) options.name = data.senderName;

    if (data.pdfBase64 && data.filename) {
      const bytes = Utilities.base64Decode(data.pdfBase64);
      const blob = Utilities.newBlob(bytes, MimeType.PDF, data.filename);
      options.attachments = [blob];
    }

    GmailApp.sendEmail(
      recipient,
      data.subject || "Boleta de Honorarios Electrónica SII",
      data.text || "",
      options
    );

    return jsonResponse({ ok: true });
  } catch (err) {
    return jsonResponse({ ok: false, error: String(err) });
  }
}

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
