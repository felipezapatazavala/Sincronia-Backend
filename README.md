# Sincronía Backend — Microservicio Propio de Emisión BHE (SII + Resend)

Microservicio ligero en **FastAPI + Playwright (Chromium) + Resend** diseñado para correr en contenedores económicos (~$5 USD/mes en Railway o $7 USD/mes en Render) y emitir Boletas de Honorarios Electrónicas (BHE) directamente en el SII sin pagar comisión por boleta ($0/boleta) ni abrir apps externas desde iOS.

## Flujo completo

1. La app iOS envía `POST /api/v1/bhe/emitir` con `rutEmisor`, `clave`, `rutReceptor`, `monto`, `glosa` y `correos` (`paciente` y `profesional`).
2. El servidor valida ambos RUT con **Módulo 11** antes de abrir el navegador y calcula montos brutos/líquidos con retención vigente **2026 (15,25%)**.
3. Protegido por un semáforo de concurrencia (`MAX_CONCURRENT_BROWSERS=1` para cuidar la RAM de 512 MB), abre Chromium headless, inicia sesión en el SII, rellena el formulario BHE, confirma la emisión (o se detiene en vista previa si `modoBorrador: true`) y captura el PDF oficial de **Ver boleta**.
4. Si `enviarCorreo: true` y la boleta fue emitida, despacha automáticamente el correo vía **Resend** (3.000 correos gratis/mes) al paciente con copia al profesional y el PDF oficial adjunto.
5. Si el SII muestra un CAPTCHA/verificación humana, responde de forma explícita `estado: "requiere_captcha"` sin intentar evadirlo.

## Ejecución local en Mac

```bash
cd /Users/felipe/.gemini/antigravity/scratch/SincroniaBackend
cp .env.example .env
# Edita .env con tu API_SECRET_KEY y RESEND_API_KEY
source .venv/bin/activate
uvicorn main:app --reload --port 8000
```

Abre Swagger UI para probar en segundos sin compilar TestFlight:
`http://127.0.0.1:8000/docs`

- Usa `"modoBorrador": true` para probar login, navegación y llenado hasta el borrador del SII **sin emitir una boleta tributaria real**.
- Para probar correos sin tocar el SII usa `POST /api/v1/email/test`.
- Para probar la suite automatizada local (sin red, con servidor SII simulado en Chromium):
  ```bash
  .venv/bin/python -m unittest discover -s tests -v
  ```

## Despliegue en Railway (~$5 USD/mes)

1. Sube `SincroniaBackend` a un repositorio privado de GitHub (o usa `railway up` desde esta carpeta).
2. Railway detectará automáticamente `Dockerfile` y `railway.toml` (con healthcheck en `/health`).
3. Configura las variables de entorno en Railway:
   - `API_SECRET_KEY`: clave secreta larga compartida con tu app iOS.
   - `RESEND_API_KEY`: tu API key de Resend.
   - `RESEND_FROM_EMAIL`: por ejemplo `Sincronía Salud <boletas@tudominio.cl>` (recuerda verificar tu dominio en [resend.com/domains](https://resend.com/domains) para poder enviar a cualquier paciente; con `onboarding@resend.dev` Resend solo entrega a tu propio correo de cuenta).
   - `SII_TASA_RETENCION`: `0.1525` (año 2026).

## Despliegue alternativo en Render

El archivo `render.yaml` deja listo el servicio Docker Web con healthcheck en `/health` y variables de entorno.

## Notas operacionales importantes

- **Resiliencia ante cambios del SII:** Dado que el SII no dispone de una API REST pública oficial para BHE, si el portal web del SII cambia un selector HTML o texto de botón, solo actualizas `sii_automator.py` y redeployas en minutos sin esperar revisión en App Store.
- **Seguridad:** La `clave` tributaria nunca se registra en logs ni en capturas de pantalla. En iOS, almacénala siempre en **Keychain** (`SincroniaBHEService.swift` incluye `KeychainSII`).
- **Idempotencia:** Envía siempre `idempotencyKey` (o header `X-Idempotency-Key`) por cita/pago para evitar emitir dos boletas si se corta la señal móvil del teléfono.
