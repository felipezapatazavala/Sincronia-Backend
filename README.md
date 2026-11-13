# Sincronía Backend — Microservicio BHE SII + Web Legal ($0 dominio)

Microservicio seguro en **FastAPI + Playwright (Chromium) + SQLite WAL + Google Apps Script** diseñado para operar en **Railway** sin comprar dominio propio ni pagar comisión por boleta ($0/boleta).

## Qué incluye ahora

1. **Emisión y Anulación BHE en el SII (`POST /api/v1/bhe/emitir`, `/emitir-async`, `/anular`):**
   - Valida ambos RUT con **Módulo 11** y calcula montos con la retención vigente **2026 (15,25%)**.
   - Controla concurrencia con semáforo (`MAX_CONCURRENT_BROWSERS=1`) y devuelve el PDF oficial de **Ver boleta**.
   - Si el SII muestra un CAPTCHA/verificación humana, responde `estado: "requiere_captcha"` sin intentar evadirlo.
2. **Autenticación multiusuario JWT + Cuota Gratuita + StoreKit 2 (`POST /api/v1/auth/session`):**
   - Handshake anti-replay HMAC-SHA256 con la app iOS, JWT `HS256`, verificación criptográfica local de recibos **Apple StoreKit 2** (`Apple Root CA - G3`), cuota gratuita de 3 BHE/mes por dispositivo/RUT y rate limiting.
3. **Web pública, Privacidad y Términos (`/` , `/privacidad`, `/terminos`, `/soporte`):**
   - Servidos directamente desde `./web/` por FastAPI bajo HTTPS en `https://sincronia-bhe-backend-production.up.railway.app`, sin pagar hosting aparte ni dominio propio.
4. **Envío automático de PDF por correo SIN dominio (`gmail_apps_script.js`):**
   - Funciona con una cuenta `@gmail.com` gratuita (~100 correos/día gratis) enviando el PDF adjunto al paciente con `replyTo` hacia el correo del profesional. Si se alcanza la cuota diaria o no se configura webhook, la app iOS conserva el PDF para enviarlo en 1 toque desde el teléfono.

---

## Despliegue y variables obligatorias en Railway

1. Verifica que Railway monte opcionalmente un **Volume en `/data`** (si no hay Volume, usa `./data/sincronia.db` dentro del contenedor mientras dure el deploy).
2. Configura las variables en Railway (referencia completa en `.env.example`):
   - `JWT_SECRET_KEY`: secreto largo exclusivo del servidor (`openssl rand -hex 32`).
   - `APP_HANDSHAKE_SECRET`: secreto compartido con `SincroniaBHEService.swift`.
   - `ADMIN_API_KEY`: clave secreta para endpoints administrativos (`/api/v1/email/test`).
   - `GMAIL_APPS_SCRIPT_URL` y `GMAIL_APPS_SCRIPT_SECRET`: URL y token tras instalar `gmail_apps_script.js` en [script.google.com](https://script.google.com).
   - `SOPORTE_EMAIL`: correo privado donde llegarán las consultas enviadas desde el formulario web `/soporte` (nunca se expone en el sitio).
   - *(Solo si en el futuro compras dominio propio)*: `RESEND_API_KEY`, `RESEND_FROM_EMAIL` y `RESEND_REPLY_TO`.
   - `SII_TASA_RETENCION=0.1525`

---

## Pruebas locales en Mac

```bash
cd /Users/felipe/.gemini/antigravity/scratch/SincroniaBackend
PYTHONPATH=.:tests .venv/bin/python -m unittest discover -s tests -v
```
