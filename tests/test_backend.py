import asyncio
import base64
import json
import os
import time
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from playwright.async_api import Route, async_playwright

import main
from email_service import enviar_boleta_por_correo, formatear_clp
from rut_utils import calcular_montos_bhe, es_rut_valido, formatear_rut_api, formatear_rut_visual
from sii_automator import ResultadoAnulacionSII, ResultadoEmisionSII, ejecutar_anulacion_sii, ejecutar_emision_sii

SAMPLE_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n149\n%%EOF\n"
)


async def _mock_sii_route(route: Route) -> None:
    url = route.request.url
    method = route.request.method

    if "/login-captcha" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form><input id="rutcntr"/><input id="clave" type="password"/>
            <div class="g-recaptcha"></div>
            <button id="bt_ingresar">Ingresar</button></form>
            </body></html>""",
        )
        return

    if "/login" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Ingreso SII</h2>
            <form action="https://mock-sii.local/do-login" method="post">
              <input id="rut" name="rut" type="hidden" />
              <input id="dv" name="dv" type="hidden" />
              <input id="rutcntr" name="rutcntr" />
              <input id="clave" name="clave" type="password" />
              <button id="bt_ingresar" type="submit">Ingresar</button>
            </form>
            </body></html>""",
        )
        return

    if "/do-login" in url and method == "POST":
        post_data = route.request.post_data or ""
        if "clave=badpass" in post_data:
            await route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<html><body>Clave incorrecta. Intente nuevamente.</body></html>",
            )
            return
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>Mi SII</h1>
            <a href="https://mock-sii.local/bhe-menu">Boletas de honorarios</a>
            </body></html>""",
        )
        return

    if "/bhe-menu-lento" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>Boletas de Honorarios</h1>
            <a href="#" aria-expanded="true">Emisor de boleta de honorarios</a>
            <a href="https://mock-sii.local/bhe-retencion-lento" target="_blank">Por contribuyente</a>
            </body></html>""",
        )
        return

    if "/bhe-retencion-lento" in url:
        await asyncio.sleep(1.3)
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form action="https://mock-sii.local/bhe-form-lento" method="get">
              <label><input type="radio" name="ret" value="1"> Receptor retiene</label>
              <label><input type="radio" name="ret" value="2"> El contribuyente emisor será quien retenga PPM</label>
              <button type="submit">Continuar</button>
            </form>
            </body></html>""",
        )
        return

    if "/bhe-form-lento" in url:
        await asyncio.sleep(1.3)
        # Reutiliza exactamente el formulario oficial simulado tras demora CGI
        url = url.replace("/bhe-form-lento", "/bhe-form")

    if "/bhe-menu" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>Boletas de Honorarios</h1>
            <a href="https://mock-sii.local/bhe-retencion">Por contribuyente</a>
            <a href="#" onclick="document.getElementById('sub-anula').style.display='block'; return false;">Anulación y observación de boletas emitidas</a>
            <div id="sub-anula" style="display:none">
              <a href="https://mock-sii.local/bhe-anular-form">Anular boletas emitidas</a>
            </div>
            </body></html>""",
        )
        return

    if "/bhe-anular-form" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Anular Boleta de Honorarios Electrónica</h2>
            <form action="https://mock-sii.local/bhe-anular-confirmar" method="get">
              <table>
                <tr><td>Número de Boleta (Folio)</td><td><input name="folio" /></td></tr>
              </table>
              <button type="submit">Buscar</button>
            </form>
            </body></html>""",
        )
        return

    if "/bhe-anular-confirmar" in url:
        es_vca = "folio=8888" in url
        es_ya = "folio=7777" in url
        if es_ya:
            await route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<!doctype html><html><body><p>La Boleta N° 7777 ya se encuentra anulada.</p></body></html>",
            )
            return
        next_action = "https://mock-sii.local/bhe-anular-vca" if es_vca else "https://mock-sii.local/bhe-anular-ok"
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body=f"""<!doctype html><html><body>
            <h2>Confirmar Anulación de Boleta</h2>
            <form action="{next_action}" method="get">
              <label><input type="radio" name="motivo" value="1"> No se efectuó el pago de los servicios</label><br/>
              <label><input type="radio" name="motivo" value="2"> No se efectuó la prestación de los servicios</label><br/>
              <label><input type="radio" name="motivo" value="3"> Error en la digitación</label><br/>
              <button type="submit">Confirmar Anulación</button>
            </form>
            </body></html>""",
        )
        return

    if "/bhe-anular-ok" in url:
        motivo_txt = "Error en la digitación" if "motivo=3" in url else ("No se efectuó el pago" if "motivo=1" in url else "Otra")
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body=f"""<!doctype html><html><body>
            <h2>Anulación Confirmada</h2>
            <p>La Boleta de Honorarios Electrónica ha sido anulada con éxito. Motivo registrado: {motivo_txt}.</p>
            </body></html>""",
        )
        return

    if "/bhe-anular-vca" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Solicitud de Anulación Ingresada</h2>
            <p>Solicitud de anulación registrada. Queda en estado Vigentes con Solicitud de Anulación (VCA) pendiente de confirmación del receptor.</p>
            </body></html>""",
        )
        return

    if "/bhe-retencion" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form action="https://mock-sii.local/bhe-form" method="get">
              <label><input type="radio" name="ret" value="1"> Receptor retiene</label>
              <label><input type="radio" name="ret" value="2"> El contribuyente emisor será quien retenga PPM</label>
              <button type="submit">Continuar</button>
            </form>
            </body></html>""",
        )
        return

    if "/bhe-form" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form id="bheForm" action="https://mock-sii.local/bhe-borrador" method="get" onsubmit="return validar();">
              <div>DESCRIPCION DE ACTIVIDADES:
                <input type="radio" name="desc_act" value="SI" /> SI
                <input type="radio" name="desc_act" value="NO" checked /> NO
              </div>
              <table>
                <tr><td>Rut Destinatario</td><td><input name="rut_dest" />-<input name="dv_dest" /></td></tr>
                <tr><td>Nombres Destinatario</td><td><input name="nombre_dest" /></td></tr>
                <tr><td>Domicilio Destinatario</td><td><input name="txt_domicilio" /></td></tr>
                <tr><td>Región</td><td>
                  <select id="sel_reg" name="region" onchange="cargarComunas()">
                    <option value="">Seleccione Región</option>
                    <option value="13">REGION METROPOLITANA</option>
                  </select>
                </td></tr>
                <tr><td>Comuna</td><td>
                  <select id="sel_com" name="comuna">
                    <option value="">Seleccione Comuna</option>
                  </select>
                </td></tr>
                <tr><td>Prestación 1</td><td><input id="p1" name="txt_p1" /></td><td>Valor 1</td><td><input id="v1" name="valor1" /></td></tr>
              </table>
              <button type="submit">Confirmar Emisión</button>
            </form>
            <script>
              function cargarComunas() {
                const c = document.getElementById('sel_com');
                c.innerHTML = '<option value="">Seleccione Comuna</option><option value="SANTIAGO">SANTIAGO</option>';
              }
              function validar() {
                const dom = document.querySelector('[name="txt_domicilio"]').value.trim();
                const com = document.getElementById('sel_com').value;
                const p1 = document.getElementById('p1').value.trim();
                if (!dom || !com || !p1) {
                  alert('Faltan campos obligatorios');
                  return false;
                }
                return true;
              }
            </script>
            </body></html>""",
        )
        return

    if "/bhe-borrador" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Borrador de Boleta de Honorarios</h2>
            <a href="https://mock-sii.local/bhe-emitida">Emitir boleta de honorarios electrónica</a>
            </body></html>""",
        )
        return

    if "/bhe-emitida" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>Boleta de Honorarios Electrónica N° 4521</h1>
            <p>Código de verificación: SII-VERIFY-9988</p>
            <a href="https://mock-sii.local/bhe-pdf" download="Boleta_4521.pdf">Ver boleta</a>
            </body></html>""",
        )
        return

    if "/bhe-pdf" in url:
        await route.fulfill(
            status=200,
            headers={
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="Boleta_4521.pdf"',
            },
            body=SAMPLE_PDF,
        )
        return

    await route.fulfill(status=404, body="Not found")


@asynccontextmanager
async def _patched_async_playwright():
    async with async_playwright() as p:
        orig_launch = p.chromium.launch

        async def patched_launch(*args, **kwargs):
            browser = await orig_launch(*args, **kwargs)
            orig_new_context = browser.new_context

            async def patched_new_context(*c_args, **c_kwargs):
                ctx = await orig_new_context(*c_args, **c_kwargs)
                await ctx.route("https://mock-sii.local/**", _mock_sii_route)
                return ctx

            browser.new_context = patched_new_context
            return browser

        p.chromium.launch = patched_launch
        yield p


class TestRutUtils(unittest.TestCase):
    def test_validacion_y_formato_rut(self):
        self.assertTrue(es_rut_valido("11.111.111-1"))
        self.assertTrue(es_rut_valido("76.192.340-4"))
        self.assertTrue(es_rut_valido("10.000.013-K"))
        self.assertTrue(es_rut_valido("12345678-5"))
        self.assertFalse(es_rut_valido("11.111.111-2"))
        self.assertFalse(es_rut_valido("1-9"))
        self.assertEqual(formatear_rut_api("11.111.111-1"), "11111111-1")
        self.assertEqual(formatear_rut_visual("111111111"), "11.111.111-1")

    def test_calculo_montos_2026(self):
        bruto, ret, liq = calcular_montos_bhe(40000, tipo_monto="liquido", tasa_retencion=0.1525)
        self.assertEqual(liq, 40000)
        self.assertEqual(bruto, 47198)
        self.assertEqual(ret, 7198)

        bruto2, ret2, liq2 = calcular_montos_bhe(100000, tipo_monto="bruto", tasa_retencion=0.1525)
        self.assertEqual(bruto2, 100000)
        self.assertEqual(ret2, 15250)
        self.assertEqual(liq2, 84750)


class TestEmailService(unittest.IsolatedAsyncioTestCase):
    async def test_envio_correo_preserva_puntuacion_y_escapa_html(self):
        self.assertEqual(formatear_clp(47198), "$47.198")
        captured_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "email_123"})

        transport = httpx.MockTransport(handler)
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_123", "RESEND_FROM_EMAIL": "Sincronia <noreply@test.cl>"}):
            async with httpx.AsyncClient(transport=transport) as client:
                ok, detail = await enviar_boleta_por_correo(
                    destinatario="paciente@example.com",
                    cc_profesional="profesional@example.com",
                    folio=4521,
                    nombre_paciente="Camila Soto",
                    nombre_receptor="Camila Soto",
                    rut_receptor="11111111-1",
                    monto_bruto=47198,
                    retencion_sii=7198,
                    monto_liquido=40000,
                    tasa_retencion=0.1525,
                    glosa="Sesión <script>alert(1)</script>",
                    nombre_profesional="Dra. Ana Pérez",
                    profesion_profesional="Psicóloga Clínica",
                    pdf_bytes=SAMPLE_PDF,
                    client=client,
                )

        self.assertTrue(ok)
        self.assertIn("exitosamente", detail)
        self.assertEqual(len(captured_payloads), 1)
        payload = captured_payloads[0]
        self.assertEqual(payload["to"], ["paciente@example.com"])
        self.assertEqual(payload["cc"], ["profesional@example.com"])
        self.assertIn("Junto con saludar, te compartimos", payload["text"])
        self.assertIn("Atentamente,\n", payload["text"])
        self.assertIn("$47.198", payload["text"])
        self.assertNotIn("<script>", payload["html"])
        self.assertIn("&lt;script&gt;", payload["html"])
        self.assertEqual(base64.b64decode(payload["attachments"][0]["content"]), SAMPLE_PDF)

    async def test_envio_gmail_apps_script_con_pdf_y_error(self):
        captured: list[dict] = []

        def ok_handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})

        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "sec_123",
                "RESEND_API_KEY": "",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
                ok, detail = await enviar_boleta_por_correo(
                    destinatario="apoderado@gmail.com",
                    cc_profesional="terapeuta@gmail.com",
                    folio=888,
                    nombre_paciente="Lucas Silva",
                    nombre_receptor="María Silva",
                    rut_receptor="11111111-1",
                    monto_bruto=47198,
                    retencion_sii=7198,
                    monto_liquido=40000,
                    tasa_retencion=0.1525,
                    glosa="Sesión terapia",
                    nombre_profesional="Felipe Zapata",
                    profesion_profesional="Terapeuta",
                    pdf_bytes=SAMPLE_PDF,
                    client=client,
                )

        self.assertTrue(ok)
        self.assertIn("Gmail", detail)
        self.assertEqual(len(captured), 1)
        sent = captured[0]
        self.assertEqual(sent["secret"], "sec_123")
        self.assertEqual(sent["to"], "apoderado@gmail.com")
        self.assertEqual(sent["cc"], "terapeuta@gmail.com")
        self.assertEqual(sent["filename"], "Boleta_Oficial_SII_888.pdf")
        self.assertEqual(base64.b64decode(sent["pdfBase64"]), SAMPLE_PDF)

        def fail_handler(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": False, "error": "Token secreto inválido."})

        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "wrong",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
                ok_fail, detail_fail = await enviar_boleta_por_correo(
                    destinatario="apoderado@gmail.com",
                    cc_profesional=None,
                    folio=888,
                    nombre_paciente="Lucas Silva",
                    nombre_receptor="María Silva",
                    rut_receptor="11111111-1",
                    monto_bruto=47198,
                    retencion_sii=7198,
                    monto_liquido=40000,
                    tasa_retencion=0.1525,
                    glosa="Sesión terapia",
                    nombre_profesional="Felipe Zapata",
                    profesion_profesional="Terapeuta",
                    pdf_bytes=SAMPLE_PDF,
                    client=client,
                )
        self.assertFalse(ok_fail)
        self.assertIn("Token secreto inválido", detail_fail)

    async def test_cc_no_duplicado_si_coincide_con_destinatario(self):
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "email_456"})

        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test_123"}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                ok, _ = await enviar_boleta_por_correo(
                    destinatario="igual@example.com",
                    cc_profesional="IGUAL@example.com",
                    folio=10,
                    nombre_paciente="Test",
                    nombre_receptor="Test",
                    rut_receptor="11111111-1",
                    monto_bruto=10000,
                    retencion_sii=1525,
                    monto_liquido=8475,
                    tasa_retencion=0.1525,
                    glosa="Consulta",
                    nombre_profesional="Dr. Test",
                    profesion_profesional="",
                    pdf_bytes=SAMPLE_PDF,
                    client=client,
                )
        self.assertTrue(ok)
        self.assertNotIn("cc", captured[0])


class TestSiiAutomatorPlaywright(unittest.IsolatedAsyncioTestCase):
    base_url = "https://mock-sii.local"

    async def test_flujo_borrador_y_emision_con_descarga_pdf_oficial(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            res_borrador = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Juan Pérez",
                direccion_receptor="Av. Providencia 123",
                monto_bruto=47198,
                glosa="Atención psicológica",
                modo_borrador=True,
                incluir_screenshot=True,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_borrador.ok, res_borrador.mensaje)
            self.assertEqual(res_borrador.estado, "borrador_listo")
            self.assertIn("Borrador de Boleta", res_borrador.resumen_sii)
            self.assertIn("Emitir boleta de honorarios electrónica", res_borrador.botones_detectados)
            self.assertIsNotNone(res_borrador.screenshot_base64)

            res_emitida = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Juan Pérez",
                direccion_receptor="Av. Providencia 123",
                monto_bruto=47198,
                glosa="Atención psicológica",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_emitida.ok, res_emitida.mensaje)
            self.assertEqual(res_emitida.estado, "emitida")
            self.assertEqual(res_emitida.folio, 4521)
            self.assertTrue(res_emitida.pdf_es_oficial_sii)
            self.assertEqual(res_emitida.pdf_bytes, SAMPLE_PDF)
            self.assertEqual(res_emitida.codigo_verificacion, "SII-VERIFY-9988")

    async def test_error_clave_y_deteccion_captcha(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            res_auth = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="badpass",
                rut_receptor="12345678-5",
                monto_bruto=20000,
                glosa="Consulta",
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_auth.ok)
            self.assertEqual(res_auth.estado, "error_autenticacion")

            res_captcha = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                monto_bruto=20000,
                glosa="Consulta",
                sii_login_url=f"{self.base_url}/login-captcha",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_captcha.ok)
            self.assertEqual(res_captcha.estado, "requiere_captcha")

    async def test_navegacion_lenta_con_target_blank_y_acordeon_abierto(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            res_lento = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Juan Pérez",
                direccion_receptor="Av. Providencia 123",
                monto_bruto=47198,
                glosa="Atención psicológica",
                modo_borrador=True,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu-lento",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_lento.ok, res_lento.mensaje)
            self.assertEqual(res_lento.estado, "borrador_listo")

    async def test_anulacion_bhe_inmediata_y_vca(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            res_anulada = await ejecutar_anulacion_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                folio=4521,
                motivo="error_digitacion",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_anulada.ok, res_anulada.mensaje)
            self.assertEqual(res_anulada.estado, "anulada")
            self.assertFalse(res_anulada.requiere_confirmacion_receptor)
            self.assertIn("Error en la digitación", res_anulada.resumen_sii)

            res_borrador = await ejecutar_anulacion_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                folio=4521,
                motivo="no_pago",
                modo_borrador=True,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_borrador.ok, res_borrador.mensaje)
            self.assertEqual(res_borrador.estado, "borrador_listo")

            res_vca = await ejecutar_anulacion_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                folio=8888,
                motivo="no_prestacion",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_vca.ok, res_vca.mensaje)
            self.assertEqual(res_vca.estado, "solicitud_anulacion_pendiente")
            self.assertTrue(res_vca.requiere_confirmacion_receptor)

            res_ya = await ejecutar_anulacion_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                folio=7777,
                motivo="error_digitacion",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-menu",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_ya.ok)
            self.assertEqual(res_ya.estado, "ya_anulada")


class TestApiEndpoints(unittest.TestCase):
    def setUp(self):
        main._IDEMPOTENCY_CACHE.clear()
        main._INFLIGHT_IDEMPOTENCY.clear()
        main._JOBS.clear()
        self.client = TestClient(main.app)

    def test_auth_y_validacion_rut(self):
        with patch.dict(os.environ, {"API_SECRET_KEY": "", "ALLOW_INSECURE_NO_AUTH": "false"}):
            resp = self.client.post("/api/v1/email/test", json={"destinatario": "a@b.cl"})
            self.assertEqual(resp.status_code, 503)

        with patch.dict(os.environ, {"API_SECRET_KEY": "supersecret"}):
            resp_no_key = self.client.post(
                "/api/v1/bhe/emitir",
                json={
                    "rutEmisor": "11111111-1",
                    "clave": "123",
                    "rutReceptor": "12345678-5",
                    "monto": 35000,
                    "glosa": "Sesión clínica",
                },
            )
            self.assertEqual(resp_no_key.status_code, 401)

            resp_bad_rut = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"X-API-Key": "supersecret"},
                json={
                    "rutEmisor": "11111111-9",
                    "clave": "123",
                    "rutReceptor": "12345678-5",
                    "monto": 35000,
                    "glosa": "Sesión clínica",
                },
            )
            self.assertEqual(resp_bad_rut.status_code, 422)

    def test_camelcase_idempotencia_y_correo(self):
        mock_sii = AsyncMock(
            return_value=ResultadoEmisionSII(
                ok=True,
                estado="emitida",
                mensaje="Boleta N° 901 emitida exitosamente.",
                folio=901,
                pdf_bytes=SAMPLE_PDF,
                pdf_es_oficial_sii=True,
                url_final="https://loa.sii.cl/ok",
                pasos_ejecutados=["ok"],
            )
        )
        mock_mail = AsyncMock(return_value=(True, "Correo enviado exitosamente con PDF oficial adjunto."))

        payload = {
            "rutEmisor": "11.111.111-1",
            "clave": "clave-secreta",
            "rutReceptor": "12.345.678-5",
            "nombreReceptor": "Paciente Demo",
            "monto": 40000,
            "tipoMonto": "liquido",
            "glosa": "Atención Psicológica",
            "correos": {
                "paciente": "paciente@demo.cl",
                "profesional": "prof@demo.cl",
            },
            "modoBorrador": False,
            "idempotencyKey": "cita-uuid-001",
        }

        with (
            patch.dict(os.environ, {"API_SECRET_KEY": "supersecret"}),
            patch("main.ejecutar_emision_sii", mock_sii),
            patch("main.enviar_boleta_por_correo", mock_mail),
        ):
            r1 = self.client.post("/api/v1/bhe/emitir", headers={"X-API-Key": "supersecret"}, json=payload)
            self.assertEqual(r1.status_code, 200)
            body1 = r1.json()
            self.assertTrue(body1["ok"])
            self.assertEqual(body1["folio"], 901)
            self.assertEqual(body1["monto_bruto"], 47198)
            self.assertTrue(body1["correo_enviado"])
            self.assertFalse(body1["desde_cache_idempotencia"])

            r2 = self.client.post("/api/v1/bhe/emitir", headers={"X-API-Key": "supersecret"}, json=payload)
            self.assertEqual(r2.status_code, 200)
            body2 = r2.json()
            self.assertTrue(body2["desde_cache_idempotencia"])
            self.assertEqual(mock_sii.await_count, 1)
            self.assertEqual(mock_mail.await_count, 1)

    def test_job_asincrono(self):
        mock_sii = AsyncMock(
            return_value=ResultadoEmisionSII(
                ok=True,
                estado="emitida",
                mensaje="Boleta N° 777 emitida exitosamente.",
                folio=777,
                pdf_bytes=SAMPLE_PDF,
                pdf_es_oficial_sii=True,
                url_final="https://loa.sii.cl/ok",
                pasos_ejecutados=["ok"],
            )
        )
        payload = {
            "rutEmisor": "11.111.111-1",
            "clave": "clave-secreta",
            "rutReceptor": "12.345.678-5",
            "monto": 30000,
            "glosa": "Sesión terapia",
            "modoBorrador": False,
            "enviarCorreo": False,
        }
        with (
            patch.dict(os.environ, {"API_SECRET_KEY": "supersecret"}),
            patch("main.ejecutar_emision_sii", mock_sii),
        ):
            r_post = self.client.post(
                "/api/v1/bhe/emitir-async",
                headers={"Authorization": "Bearer supersecret"},
                json=payload,
            )
            self.assertEqual(r_post.status_code, 202)
            job_id = r_post.json()["job_id"]

            final_body = None
            for _ in range(20):
                r_get = self.client.get(
                    f"/api/v1/bhe/jobs/{job_id}",
                    headers={"X-API-Key": "supersecret"},
                )
                self.assertEqual(r_get.status_code, 200)
                final_body = r_get.json()
                if final_body["estado"] != "procesando":
                    break
                time.sleep(0.05)

            self.assertIsNotNone(final_body)
            self.assertEqual(final_body["estado"], "completado")
            self.assertEqual(final_body["resultado"]["folio"], 777)

    def test_endpoint_anular_bhe(self):
        mock_anular = AsyncMock(
            return_value=ResultadoAnulacionSII(
                ok=True,
                estado="anulada",
                mensaje="Boleta N° 4521 anulada exitosamente ante el SII.",
                folio=4521,
                motivo="error_digitacion",
                requiere_confirmacion_receptor=False,
                url_final="https://loa.sii.cl/anulada",
                pasos_ejecutados=["ok"],
            )
        )
        with (
            patch.dict(os.environ, {"API_SECRET_KEY": "supersecret"}),
            patch("main.ejecutar_anulacion_sii", mock_anular),
        ):
            r_no_key = self.client.post(
                "/api/v1/bhe/anular",
                json={"rutEmisor": "11.111.111-1", "clave": "123", "folio": 4521},
            )
            self.assertEqual(r_no_key.status_code, 401)

            r_bad_rut = self.client.post(
                "/api/v1/bhe/anular",
                headers={"X-API-Key": "supersecret"},
                json={"rutEmisor": "11.111.111-9", "clave": "123", "folio": 4521},
            )
            self.assertEqual(r_bad_rut.status_code, 422)

            r_ok = self.client.post(
                "/api/v1/bhe/anular",
                headers={"X-API-Key": "supersecret"},
                json={
                    "rutEmisor": "11.111.111-1",
                    "clave": "secret",
                    "folio": 4521,
                    "motivo": "error_digitacion",
                    "modoBorrador": False,
                },
            )
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["estado"], "anulada")
            self.assertEqual(body["folio"], 4521)
            self.assertFalse(body["requiere_confirmacion_receptor"])


if __name__ == "__main__":
    unittest.main()
