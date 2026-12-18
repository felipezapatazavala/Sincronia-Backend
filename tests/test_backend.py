import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import os
import time
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from playwright.async_api import Route, async_playwright

import main
from email_service import enviar_boleta_por_correo, enviar_consulta_soporte, formatear_clp
from rut_utils import (
    calcular_montos_bhe,
    calcular_montos_tributarios,
    es_rut_valido,
    formatear_rut_api,
    formatear_rut_visual,
)
from security import calcular_hmac_handshake
from sii_automator import (
    ResultadoAnulacionSII,
    ResultadoEmisionSII,
    ejecutar_anulacion_eboleta_sii,
    ejecutar_anulacion_sii,
    ejecutar_emision_eboleta_sii,
    ejecutar_emision_sii,
)
from storekit_verifier import StoreKitVerificationError, verificar_transaccion_storekit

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

    if "/bhe-borrador-cgi-lento" in url:
        await asyncio.sleep(1.9)
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Borrador de Boleta de Honorarios</h2>
            <a href="https://mock-sii.local/bhe-emitida">Emitir boleta de honorarios electrónica</a>
            </body></html>""",
        )
        return

    if "/bhe-form-cgi-lento" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <a href="https://mock-sii.local/bhe-wrong-nav">Continuar</a>
            <form id="bheForm" action="https://mock-sii.local/bhe-borrador-cgi-lento" method="get">
              <table>
                <tr><td>Rut Destinatario</td><td><input name="rut_dest" />-<input name="dv_dest" /></td></tr>
                <tr><td>Nombres Destinatario</td><td><input name="nombre_dest" /></td></tr>
                <tr><td>Domicilio Destinatario</td><td><input name="txt_domicilio" /></td></tr>
                <tr><td>Región</td><td>
                  <select id="sel_reg" name="region" onchange="setTimeout(cargarComunasAsync, 750)">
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
              function cargarComunasAsync() {
                document.getElementById('sel_com').innerHTML =
                  '<option value="">Seleccione Comuna</option><option value="SANTIAGO">SANTIAGO</option>';
              }
            </script>
            </body></html>""",
        )
        return

    if "/bhe-html-error" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Atención Contribuyente</h2>
            <div class="alert-danger">No es posible emitir BHE: el RUT del destinatario no es válido ante SII.</div>
            <a href="https://mock-sii.local/bhe-menu">Volver</a>
            </body></html>""",
        )
        return

    if "/bhe-form-html-error" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form action="https://mock-sii.local/bhe-html-error" method="get">
              <table>
                <tr><td>Rut Destinatario</td><td><input name="rut_dest" />-<input name="dv_dest" /></td></tr>
                <tr><td>Nombres Destinatario</td><td><input name="nombre_dest" /></td></tr>
                <tr><td>Domicilio Destinatario</td><td><input name="txt_domicilio" /></td></tr>
                <tr><td>Prestación 1</td><td><input id="p1" name="txt_p1" /></td><td>Valor 1</td><td><input id="v1" name="valor1" /></td></tr>
              </table>
              <button type="submit">Confirmar Emisión</button>
            </form>
            </body></html>""",
        )
        return

    if "/bhe-borrador-sin-emitir" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Borrador de Boleta de Honorarios</h2>
            <p>Vista generada para revisión.</p>
            <button type="button">Volver al inicio</button>
            </body></html>""",
        )
        return

    if "/bhe-form-sin-emitir" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form action="https://mock-sii.local/bhe-borrador-sin-emitir" method="get">
              <table>
                <tr><td>Rut Destinatario</td><td><input name="rut_dest" />-<input name="dv_dest" /></td></tr>
                <tr><td>Nombres Destinatario</td><td><input name="nombre_dest" /></td></tr>
                <tr><td>Domicilio Destinatario</td><td><input name="txt_domicilio" /></td></tr>
                <tr><td>Prestación 1</td><td><input id="p1" name="txt_p1" /></td><td>Valor 1</td><td><input id="v1" name="valor1" /></td></tr>
              </table>
              <button type="submit">Confirmar Emisión</button>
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

    if "/rep-selector" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Selecciona la Empresa a Representar</h2>
            <form action="https://mock-sii.local/eboleta-home" method="get">
              <select name="rut_empresa">
                <option value="">Seleccione empresa</option>
                <option value="76192340-4">76.192.340-4 - Centro Médico Sincronía SpA</option>
              </select>
              <button type="submit">Continuar</button>
            </form>
            </body></html>""",
        )
        return

    if "/bhe-soc-menu" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>Boletas de Honorarios Sociedades</h1>
            <a href="https://mock-sii.local/bhe-soc-retencion">Por contribuyente</a>
            </body></html>""",
        )
        return

    if "/bhe-soc-retencion" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <form action="https://mock-sii.local/bhe-form" method="get">
              <label><input type="radio" name="ret" value="1"> Receptor retiene</label>
              <label><input type="radio" name="ret" value="2"> El contribuyente emisor será quien retenga PPM</label>
              <label><input type="radio" name="ret" value="3"> Sociedad de Profesionales sin retención</label>
              <button type="submit">Continuar</button>
            </form>
            </body></html>""",
        )
        return

    if "/eboleta-home" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>e-Boleta SII · Primera Categoría</h1>
            <a href="https://mock-sii.local/eboleta-emitir">Emitir Boleta</a>
            <a href="https://mock-sii.local/eboleta-nc">Emisión de Nota de Crédito Electrónica</a>
            </body></html>""",
        )
        return

    if "/eboleta-emitir" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Emitir Boleta Electrónica</h2>
            <form action="https://mock-sii.local/eboleta-emitida" method="get">
              <label><input type="radio" name="tipo_doc" value="afecta" checked /> Boleta Afecta (19% IVA)</label>
              <label><input type="radio" name="tipo_doc" value="exenta" /> Boleta No Afecta o Exenta</label>
              <input name="monto_total" placeholder="Monto total" />
              <div id="detalles_rec">
                <input name="rut_rec" placeholder="RUT receptor opcional" />
                <input name="nombre_rec" placeholder="Nombre receptor opcional" />
                <input name="glosa_det" placeholder="Detalle prestación" />
              </div>
              <button type="submit">Emitir Boleta</button>
            </form>
            </body></html>""",
        )
        return

    if "/eboleta-emitida" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h1>Boleta Electrónica Folio N° 9102</h1>
            <p>Emitida correctamente ante el SII.</p>
            <a href="https://mock-sii.local/bhe-pdf">Descargar PDF</a>
            </body></html>""",
        )
        return

    if "/eboleta-nc-ok" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Nota de Crédito Electrónica Emitida</h2>
            <p>Documento anulado mediante Nota de Crédito Folio N° 510.</p>
            </body></html>""",
        )
        return

    if "/eboleta-nc" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <h2>Emisión de Nota de Crédito Electrónica</h2>
            <form action="https://mock-sii.local/eboleta-nc-ok" method="get">
              <input name="folio_ref" placeholder="Folio boleta" />
              <input name="razon_ref" placeholder="Razón de referencia" />
              <input name="rut_rec" placeholder="RUT receptor" />
              <button type="submit">Emitir Nota de Crédito</button>
            </form>
            </body></html>""",
        )
        return

    if "/api/info-contribuyente/info-emisor-usuario/" in url:
        import json as _json
        is_emp = "/76192340" in url
        await route.fulfill(
            status=200,
            content_type="application/json",
            body=_json.dumps({
                "rut": 76192340 if is_emp else 11111111,
                "dv": "4" if is_emp else "1",
                "razonSocial": "Centro Médico Sincronía SpA" if is_emp else "Profesional Independiente",
                "tiposDte": [{"codigo": 41}] if is_emp else [],
            }),
        )
        return

    if "/eboleta-spa-solo-entry" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <script>
              setTimeout(() => {
                window.location.href = 'https://mock-sii.local/oauthsii-v1/?client_id=e0378&redirect_uri=' +
                  encodeURIComponent('https://mock-sii.local/eboleta-spa-solo-emitir') + '&scope=user_info&state=abc';
              }, 100);
            </script>
            </body></html>""",
        )
        return

    if "/eboleta-spa-no-selector-emitir" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <div class="v-application">
              <div id="keypad">
                <button onclick="void(0)">0</button><button onclick="void(0)">1</button><button onclick="void(0)">2</button>
                <button onclick="void(0)">3</button><button onclick="void(0)">4</button><button onclick="void(0)">5</button>
                <button onclick="void(0)">6</button><button onclick="void(0)">7</button><button onclick="void(0)">8</button>
                <button onclick="void(0)">9</button><button disabled>Emitir</button>
              </div>
            </div>
            </body></html>""",
        )
        return

    if "/eboleta-spa-entry" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <script>
              setTimeout(() => {
                window.location.href = 'https://mock-sii.local/oauthsii-v1/?client_id=e0378&redirect_uri=https://mock-sii.local/eboleta-spa-emitir&scope=user_info&state=abc';
              }, 120);
            </script>
            </body></html>""",
        )
        return

    if "/oauthsii-v1/" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <div class="box_subtitulo"><span>E-Boleta</span></div>
            <div id="actualizacion" class="modal fade" style="display:none">
              <input id="MCurrentPass2" type="password" />
              <input id="MNewPass2" type="password" />
            </div>
            <h1>Autenticación con Clave Tributaria</h1>
            <label>RUT</label>
            <input id="inputRut" name="rut" type="text" placeholder="Ej: 12345678-9" />
            <label>Clave</label>
            <input id="inputPass" type="password" placeholder="Ingresa tu Clave Tributaria" />
            <span id="errSpan" style="display:none;color:red">Clave incorrecta</span>
            <button id="bt_ingresar" type="button" disabled onclick="login()">INGRESAR</button>
            <script>
              setTimeout(() => { document.getElementById('bt_ingresar').disabled = false; }, 180);
              function login() {
                const rut = document.getElementById('inputRut').value.trim();
                const pass = document.getElementById('inputPass').value;
                if (pass !== 'secret123' || !rut.includes('-')) {
                  document.getElementById('errSpan').style.display = 'inline';
                  return;
                }
                const redir = new URLSearchParams(window.location.search).get('redirect_uri') || 'https://mock-sii.local/eboleta-spa-emitir';
                const sep = redir.includes('?') ? '&' : '?';
                window.location.href = redir + sep + 'code=authcode&state=abc';
              }
            </script>
            </body></html>""",
        )
        return

    if "/api/dte/documentos/generar" in url:
        import json as _json
        b64_pdf = base64.b64encode(SAMPLE_PDF).decode("ascii")
        await route.fulfill(
            status=200,
            content_type="application/json",
            body=_json.dumps({
                "dte": 41,
                "folio": 9912,
                "pdf_public_url": "https://mock-sii.local/bhe-pdf",
                "b64encoded_pdf": "data:application/pdf;base64," + b64_pdf,
            }),
        )
        return

    if "/eboleta-spa-solo-emitir" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <div class="v-application">
              <header class="v-app-bar" style="padding:8px">
                <div class="v-toolbar__extension">
                  <!-- Vuetify 2 solo con valor autoseleccionado lista[0] NO renderiza <label>Elija emisor</label> -->
                  <div class="v-input v-text-field v-text-field--solo v-select v-input--is-dirty" id="emisorSoloSelect">
                    <div class="v-input__prepend-inner" style="display:inline-block;padding:4px 8px" onclick="alert('wrong_prepend')">refresh</div>
                    <div class="v-input__slot" style="display:inline-block;min-width:260px">
                      <div class="v-select__slot" style="padding:4px 12px">
                        <div class="v-select__selections"><span class="v-select__selection" id="emisorSoloVal">11.111.111-1 Profesional Independiente</span></div>
                      </div>
                    </div>
                  </div>
                </div>
              </header>
              <div id="loadingEmisores">Cargando Emisores...</div>
              <div id="appContent" style="display:none">
                <div id="keypad" style="margin:12px 0"></div>
              </div>
            </div>
            <div id="menuPortal"></div>
            <div class="v-dialog v-dialog--active" id="modalBoleta" style="display:none">
              <div class="v-card">
                <div>Emitir e-Boleta</div>
                <!-- Vuetify 2 solo+outlined: empieza disabled con label visible hasta que $nextTick puebla tipoDte -->
                <div class="v-input v-text-field v-text-field--solo v-select v-input--is-disabled" id="tipoDteSoloSelect">
                  <div class="v-input__slot"><div class="v-select__slot">
                    <label id="tipoDteSoloLbl">Elija tipo boleta</label>
                    <div class="v-select__selections" id="tipoDteSoloSelections"></div>
                    <input type="text" disabled />
                  </div></div>
                </div>
                <div class="v-input v-input--switch"><div class="v-input--selection-controls__input"><input type="checkbox" id="swDetSolo" onchange="toggleDetSolo()" /></div><label>Detalle</label></div>
                <div id="detSoloBox" style="display:none"><div class="v-text-field"><label>Detalle</label><input id="inDetSolo" /></div></div>
                <button id="modalEmitirBtn" onclick="emitirSoloFinal()">Emitir</button>
                <div id="emitidoSoloBox" style="display:none"><a id="dlPdfSolo" href="https://mock-sii.local/bhe-pdf">Descargar</a></div>
              </div>
            </div>
            <script>
              let monto = '';
              let activeTipos = [];
              function renderKeypad() {
                monto = '';
                document.getElementById('keypad').innerHTML =
                  ['1','2','3','4','5','6','7','8','9','0'].map(d => `<button onclick="addDigit('${d}')">${d}</button>`).join('') +
                  '<button id="calcEmitirBtn" disabled onclick="openModalSolo()">Emitir</button>';
              }
              async function loadEmisor(rutNum) {
                renderKeypad();
                const resp = await fetch('https://mock-sii.local/api/info-contribuyente/info-emisor-usuario/' + rutNum + '/11111111');
                const data = await resp.json();
                activeTipos = data.tiposDte || [];
              }
              setTimeout(async () => {
                document.getElementById('loadingEmisores').style.display = 'none';
                document.getElementById('appContent').style.display = 'block';
                await loadEmisor('11111111');
              }, 100);
              document.querySelector('#emisorSoloSelect .v-select__slot').onclick = () => {
                const portal = document.getElementById('menuPortal');
                const opts = ['11.111.111-1 Profesional Independiente', '76.192.340-4 Centro Médico Sincronía SpA'];
                portal.innerHTML = '<div class="v-menu__content menuable__content__active">' +
                  opts.map(opt => `<div class="v-list-item">${opt}</div>`).join('') + '</div>';
                portal.querySelectorAll('.v-list-item').forEach(el => {
                  el.onclick = async () => {
                    document.getElementById('emisorSoloVal').innerText = el.innerText;
                    portal.innerHTML = '';
                    await loadEmisor(el.innerText.includes('76.192.340-4') ? '76192340' : '11111111');
                  };
                });
              };
              function addDigit(d) {
                monto += d;
                const b = document.getElementById('calcEmitirBtn');
                if (b) b.disabled = false;
              }
              function openModalSolo() {
                document.getElementById('modalBoleta').style.display = 'block';
                const sel = document.getElementById('tipoDteSoloSelect');
                const selBox = document.getElementById('tipoDteSoloSelections');
                const lbl = document.getElementById('tipoDteSoloLbl');
                selBox.innerHTML = '';
                if (lbl) lbl.style.display = 'block';
                setTimeout(() => {
                  if (activeTipos.some(t => t.codigo === 41)) {
                    // Simula Vuetify solo: elimina <label> cuando $nextTick asigna tipoDte[0] aunque disabled=true
                    if (lbl) lbl.remove();
                    selBox.innerHTML = '<span class="v-select__selection">Boleta exenta</span>';
                  }
                }, 90);
              }
              function toggleDetSolo() {
                document.getElementById('detSoloBox').style.display = document.getElementById('swDetSolo').checked ? 'block' : 'none';
              }
              async function emitirSoloFinal() {
                const resp = await fetch('https://mock-sii.local/api/dte/documentos/generar', { method: 'POST' });
                if (resp.ok) document.getElementById('emitidoSoloBox').style.display = 'block';
              }
            </script>
            </body></html>""",
        )
        return

    if "/eboleta-spa-emitir" in url:
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body="""<!doctype html><html><body>
            <div class="v-application">
              <div id="loadingEmisores">Cargando Emisores...</div>
              <div id="appContent" style="display:none">
                <div class="v-input v-select" id="emisorSelect">
                  <div class="v-input__control"><div class="v-input__slot"><div class="v-select__slot">
                    <label class="v-label">Elija emisor</label>
                    <div class="v-select__selections"><span class="v-select__selection" id="emisorSelVal">11.111.111-1 Profesional Independiente</span></div>
                  </div></div></div>
                </div>
                <div id="keypad" style="margin:12px 0">
                  <div id="displayMonto">$ 0</div>
                  <button onclick="addDigit('1')">1</button><button onclick="addDigit('2')">2</button><button onclick="addDigit('3')">3</button>
                  <button onclick="addDigit('4')">4</button><button onclick="addDigit('5')">5</button><button onclick="addDigit('6')">6</button>
                  <button onclick="addDigit('7')">7</button><button onclick="addDigit('8')">8</button><button onclick="addDigit('9')">9</button>
                  <button onclick="addDigit('0')">0</button>
                  <button id="calcEmitirBtn" disabled onclick="openModal()">Emitir</button>
                </div>
              </div>
            </div>
            <div id="menuPortal"></div>
            <div class="v-dialog v-dialog--active" id="modalBoleta" style="display:none">
              <div class="v-card">
                <div>Emitir e-Boleta</div>
                <div class="v-input v-select" id="tipoDteSelect">
                  <div class="v-input__control"><div class="v-input__slot"><div class="v-select__slot">
                    <label class="v-label">Elija tipo boleta</label>
                    <div class="v-select__selections"><span class="v-select__selection" id="tipoDteVal">Boleta afecta</span></div>
                  </div></div></div>
                </div>
                <div class="v-input v-input--switch" id="swReceptorWrap">
                  <div class="v-input--selection-controls__input"><input type="checkbox" id="swReceptor" onchange="toggleReceptor()" /></div>
                  <label>Receptor</label>
                </div>
                <div id="receptorBox" style="display:none">
                  <div class="v-text-field"><label>RUT con DV receptor</label><input id="inRutRec" onblur="resetAndLoadRec()" /></div>
                  <div class="v-text-field"><label>Nombre receptor</label><input id="inNomRec" /></div>
                </div>
                <div class="v-input v-input--switch" id="swDetalleWrap">
                  <div class="v-input--selection-controls__input"><input type="checkbox" id="swDetalle" onchange="toggleDetalle()" /></div>
                  <label>Detalle</label>
                </div>
                <div id="detalleBox" style="display:none">
                  <div class="v-text-field"><label>Detalle</label><input id="inDetalle" /></div>
                </div>
                <button id="modalEmitirBtn" onclick="emitirFinal()">Emitir</button>
                <div id="emitidoBox" style="display:none">
                  <p>Boleta generada!</p>
                  <a id="dlPdfLink" href="https://mock-sii.local/bhe-pdf">Descargar</a>
                </div>
              </div>
            </div>
            <script>
              let monto = '';
              setTimeout(() => {
                document.getElementById('loadingEmisores').style.display = 'none';
                document.getElementById('appContent').style.display = 'block';
              }, 150);

              function showMenu(options, onSelect) {
                const portal = document.getElementById('menuPortal');
                portal.innerHTML = '<div class="v-menu__content menuable__content__active">' +
                  options.map((opt, idx) => `<div class="v-list-item" data-idx="${idx}">${opt}</div>`).join('') + '</div>';
                portal.querySelectorAll('.v-list-item').forEach(el => {
                  el.onclick = () => { onSelect(el.innerText); portal.innerHTML = ''; };
                });
              }

              document.querySelector('#emisorSelect .v-input__slot').onclick = () => {
                showMenu(['11.111.111-1 Profesional Independiente', '76.192.340-4 Centro Médico Sincronía SpA'], (txt) => {
                  document.getElementById('emisorSelVal').innerText = txt;
                });
              };
              document.querySelector('#tipoDteSelect .v-input__slot').onclick = () => {
                showMenu(['Boleta afecta', 'Boleta exenta'], (txt) => {
                  document.getElementById('tipoDteVal').innerText = txt;
                });
              };

              function addDigit(d) {
                monto += d;
                document.getElementById('displayMonto').innerText = '$ ' + monto;
                document.getElementById('calcEmitirBtn').disabled = false;
              }
              function openModal() {
                document.getElementById('modalBoleta').style.display = 'block';
              }
              function toggleReceptor() {
                const on = document.getElementById('swReceptor').checked;
                document.getElementById('receptorBox').style.display = on ? 'block' : 'none';
              }
              function resetAndLoadRec() {
                document.getElementById('inNomRec').disabled = true;
                document.getElementById('inNomRec').value = '';
                setTimeout(() => { document.getElementById('inNomRec').disabled = false; }, 120);
              }
              function toggleDetalle() {
                const on = document.getElementById('swDetalle').checked;
                document.getElementById('detalleBox').style.display = on ? 'block' : 'none';
              }
              async function emitirFinal() {
                window.__lastEmitPayload = {
                  emisor: document.getElementById('emisorSelVal').innerText,
                  tipo: document.getElementById('tipoDteVal').innerText,
                  monto: monto,
                  conReceptor: document.getElementById('swReceptor').checked,
                  rutRec: document.getElementById('inRutRec').value,
                  nomRec: document.getElementById('inNomRec').value,
                  detalle: document.getElementById('inDetalle').value
                };
                const resp = await fetch('https://mock-sii.local/api/dte/documentos/generar', { method: 'POST' });
                if (resp.ok) {
                  document.getElementById('emitidoBox').style.display = 'block';
                }
              }
            </script>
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

        m_sin = calcular_montos_tributarios(50000, tipo_documento="bhe", tipo_retencion="sin_retencion")
        self.assertEqual(m_sin["monto_bruto"], 50000)
        self.assertEqual(m_sin["retencion_sii"], 0)
        self.assertEqual(m_sin["monto_liquido"], 50000)
        self.assertEqual(m_sin["tasa_retencion"], 0.0)

        m_ex = calcular_montos_tributarios(50000, tipo_documento="eboleta_exenta")
        self.assertEqual(m_ex["retencion_sii"], 0)
        self.assertEqual(m_ex["monto_neto"], 50000)
        self.assertEqual(m_ex["monto_iva"], 0)

        m_af = calcular_montos_tributarios(50000, tipo_documento="eboleta_afecta")
        self.assertEqual(m_af["retencion_sii"], 0)
        self.assertEqual(m_af["monto_neto"], 42017)
        self.assertEqual(m_af["monto_iva"], 7983)
        self.assertEqual(int(m_af["monto_neto"]) + int(m_af["monto_iva"]), 50000)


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

        with patch.dict(
            os.environ,
            {
                "RESEND_API_KEY": "re_test_123",
                "RESEND_REPLY_TO": "contacto@sincroniapp.cl",
            },
        ):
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
        self.assertEqual(captured[0]["reply_to"], "contacto@sincroniapp.cl")

    async def test_envio_consulta_soporte_escapa_html_y_usa_reply_to(self):
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})

        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "sec_soporte",
                "SOPORTE_EMAIL": "destino-oculto@gmail.com",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                ok, detail = await enviar_consulta_soporte(
                    nombre="Camila Rojas",
                    correo_usuario="camila@consulta.cl",
                    motivo="Boletas SII",
                    mensaje="Hola <script>alert(1)</script>\nSegunda línea",
                    client=client,
                )

        self.assertTrue(ok)
        self.assertIn("Soporte", detail)
        self.assertEqual(len(captured), 1)
        payload = captured[0]
        self.assertEqual(payload["to"], "destino-oculto@gmail.com")
        self.assertEqual(payload["replyTo"], "camila@consulta.cl")
        self.assertEqual(payload["tipo"], "soporte")
        self.assertNotIn("<script>", payload["html"])
        self.assertIn("&lt;script&gt;", payload["html"])
        self.assertIn("Segunda línea", payload["text"])

        captured.clear()
        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "sec_soporte",
                "SOPORTE_EMAIL": "",
                "RESEND_REPLY_TO": "",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                ok_default, _ = await enviar_consulta_soporte(
                    nombre="Camila Rojas",
                    correo_usuario="camila@consulta.cl",
                    motivo="Otro",
                    mensaje="Necesito ayuda con mi cuenta.",
                    client=client,
                )
        self.assertTrue(ok_default)
        self.assertEqual(captured[0]["to"], "sincroniaboletas@gmail.com")

        # Si SOPORTE_EMAIL apunta al correo inexistente anterior, redirige a sincroniaboletas@gmail.com
        captured.clear()
        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "sec_soporte",
                "SOPORTE_EMAIL": "soporte@appsincronia.cl",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                ok_redir, _ = await enviar_consulta_soporte(
                    nombre="Camila Rojas",
                    correo_usuario="camila@consulta.cl",
                    motivo="Otro",
                    mensaje="Necesito ayuda con mi cuenta.",
                    client=client,
                )
        self.assertTrue(ok_redir)
        self.assertEqual(captured[0]["to"], "sincroniaboletas@gmail.com")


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

    async def test_empresa_rep_legal_sin_retencion_y_eboleta_mocked(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            # 1) BHE Sociedad de Profesionales sin retención + Representante Legal
            res_bhe_soc = await ejecutar_emision_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Ana Morales",
                direccion_receptor="Las Condes 450",
                monto_bruto=60000,
                glosa="1x SESION DE PSICOLOGIA",
                tipo_retencion="sin_retencion",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=True,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-soc-menu",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_bhe_soc.ok, res_bhe_soc.mensaje)
            self.assertTrue(any("sin retención" in p.lower() for p in res_bhe_soc.pasos_ejecutados))

            # 2) e-Boleta Exenta vía Representante Legal seleccionando empresa en /rep-selector y sin RUT paciente
            res_eb_borr = await ejecutar_emision_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                monto_total=50000,
                glosa="Consulta médica exenta",
                tipo_eboleta="eboleta_exenta",
                rut_receptor="",
                nombre_receptor="Paciente Sin RUT",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=True,
                incluir_screenshot=True,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/rep-selector",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_eb_borr.ok, res_eb_borr.mensaje)
            self.assertEqual(res_eb_borr.estado, "borrador_listo")
            self.assertTrue(any("Empresa representada seleccionada" in p for p in res_eb_borr.pasos_ejecutados))
            self.assertIsNotNone(res_eb_borr.screenshot_base64)

            # 3) Emisión real e-Boleta Afecta + descarga PDF oficial + folio 9102
            res_eb_ok = await ejecutar_emision_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                monto_total=50000,
                glosa="Evaluación afecta IVA",
                tipo_eboleta="eboleta_afecta",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-home",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_eb_ok.ok, res_eb_ok.mensaje)
            self.assertEqual(res_eb_ok.estado, "emitida")
            self.assertEqual(res_eb_ok.folio, 9102)
            self.assertTrue(res_eb_ok.pdf_es_oficial_sii)
            self.assertEqual(res_eb_ok.pdf_bytes, SAMPLE_PDF)

            # 4) Nota de Crédito Electrónica para anular e-Boleta 9102
            res_nc = await ejecutar_anulacion_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                folio=9102,
                motivo="error_digitacion",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-home",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_nc.ok, res_nc.mensaje)
            self.assertEqual(res_nc.estado, "anulada")

    async def test_eboleta_oauth_y_spa_vuetify_mocked(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            # 1) SPA real eboleta.sii.cl redirige a oauthsii-v1 + clave incorrecta debe retornar error_autenticacion
            res_bad = await ejecutar_emision_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="clave-mala",
                monto_total=45000,
                glosa="Sesión psicológica",
                tipo_eboleta="eboleta_exenta",
                rut_login="11111111-1",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-entry",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_bad.ok)
            self.assertEqual(res_bad.estado, "error_autenticacion")
            self.assertFalse(any("Formulario e-Boleta completado" in p for p in res_bad.pasos_ejecutados))

            # 2) Emisor faltante en selector Vuetify bloquea emisión antes de digitar monto
            res_no_em = await ejecutar_emision_eboleta_sii(
                rut_emisor="77999888-7",
                clave_tributaria="secret123",
                monto_total=45000,
                glosa="Sesión psicológica",
                tipo_eboleta="eboleta_exenta",
                rut_login="11111111-1",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-entry",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_no_em.ok)
            self.assertEqual(res_no_em.estado, "emisor_no_habilitado")

            # 3) Modo borrador autentica OAuth, cambia emisor a 76192340-4, digita 45000 y selecciona Boleta exenta sin emitir
            res_borr = await ejecutar_emision_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                monto_total=45000,
                glosa="Sesión psicológica Exenta",
                tipo_eboleta="eboleta_exenta",
                rut_receptor="",
                nombre_receptor="Paciente Sin RUT",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=True,
                incluir_screenshot=True,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-entry",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_borr.ok, res_borr.mensaje)
            self.assertEqual(res_borr.estado, "borrador_listo")
            self.assertTrue(any("OAuth SII" in p for p in res_borr.pasos_ejecutados))
            self.assertTrue(any("76192340-4" in p for p in res_borr.pasos_ejecutados))

            # 4) Emisión real con receptor válido -> captura folio 9912 + PDF oficial
            res_ok = await ejecutar_emision_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                monto_total=45000,
                glosa="Sesión psicológica Exenta",
                tipo_eboleta="eboleta_exenta",
                rut_receptor="12345678-5",
                nombre_receptor="Valentina Fuentes Silva",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-entry",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_ok.ok, res_ok.mensaje)
            self.assertEqual(res_ok.estado, "emitida")
            self.assertEqual(res_ok.folio, 9912)
            self.assertTrue(res_ok.pdf_es_oficial_sii)
            self.assertEqual(res_ok.pdf_bytes, SAMPLE_PDF)
            self.assertTrue(any("76192340-4" in p for p in res_ok.pasos_ejecutados))
            self.assertTrue(any("Exenta IVA, monto $45000" in p for p in res_ok.pasos_ejecutados))

            # 5) Vuetify 2 `solo` real sin <label> (ni en EmpresaSelector ni en Tipo Boleta single-option)
            res_solo_empresa = await ejecutar_emision_eboleta_sii(
                rut_emisor="76192340-4",
                clave_tributaria="secret123",
                monto_total=45000,
                glosa="Sesión psicológica empresa",
                tipo_eboleta="eboleta_exenta",
                rut_login="11111111-1",
                razon_social_emisor="Centro Médico Sincronía SpA",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-solo-entry",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_solo_empresa.ok, res_solo_empresa.mensaje)
            self.assertEqual(res_solo_empresa.estado, "emitida")
            self.assertEqual(res_solo_empresa.folio, 9912)
            self.assertTrue(any("76192340-4" in p for p in res_solo_empresa.pasos_ejecutados))

            # 6) Emisor con tiposDte vacío devuelve diagnóstico claro sin "solo tiene habilitado ''"
            res_sin_dte = await ejecutar_emision_eboleta_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                monto_total=45000,
                glosa="Sesión psicológica",
                tipo_eboleta="eboleta_exenta",
                rut_login="11111111-1",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-solo-entry",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_sin_dte.ok)
            self.assertEqual(res_sin_dte.estado, "error_validacion_formulario")
            self.assertIn("ningún tipo de boleta", res_sin_dte.mensaje)
            self.assertNotIn("''", res_sin_dte.mensaje)

            # 7) Representante legal sin selector de empresa no cae silenciosamente al RUT personal
            res_rep_no_sel = await ejecutar_emision_eboleta_sii(
                rut_emisor="77999888-7",
                clave_tributaria="secret123",
                monto_total=45000,
                glosa="Sesión empresa",
                tipo_eboleta="eboleta_exenta",
                rut_login="11111111-1",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_eboleta_url=f"{self.base_url}/eboleta-spa-no-selector-emitir",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_rep_no_sel.ok)
            self.assertEqual(res_rep_no_sel.estado, "emisor_no_habilitado")

    async def test_bhe_cgi_lento_prioridad_boton_y_diagnostico_html_error(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
            # 1) Prioriza "Confirmar Emisión" sobre "Continuar" previo, espera Comuna AJAX y CGI borrador > 1.2s
            res_ok = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Juan Pérez",
                direccion_receptor="Av. Providencia 123",
                monto_bruto=47198,
                glosa="Atención psicológica",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-form-cgi-lento",
                sii_portal_url=self.base_url,
            )
            self.assertTrue(res_ok.ok, res_ok.mensaje)
            self.assertEqual(res_ok.estado, "emitida")
            self.assertEqual(res_ok.folio, 4521)

            # 2) Rechazo HTML del SII sin alert JS reporta error_validacion_formulario con mensaje real SII
            res_html_err = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Juan Pérez",
                direccion_receptor="Av. Providencia 123",
                monto_bruto=47198,
                glosa="Atención psicológica",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-form-html-error",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_html_err.ok)
            self.assertEqual(res_html_err.estado, "error_validacion_formulario")
            self.assertIn("no es válido ante SII", res_html_err.mensaje)
            self.assertIn("Volver", res_html_err.botones_detectados)

            # 3) Si falta el botón definitivo Emitir, devuelve botones detectados y resumen para diagnóstico
            res_sin_emitir = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret123",
                rut_receptor="12345678-5",
                nombre_receptor="Juan Pérez",
                direccion_receptor="Av. Providencia 123",
                monto_bruto=47198,
                glosa="Atención psicológica",
                modo_borrador=False,
                sii_login_url=f"{self.base_url}/login",
                sii_bhe_url=f"{self.base_url}/bhe-form-sin-emitir",
                sii_portal_url=self.base_url,
            )
            self.assertFalse(res_sin_emitir.ok)
            self.assertEqual(res_sin_emitir.estado, "boton_emitir_no_encontrado")
            self.assertIn("Volver al inicio", res_sin_emitir.botones_detectados)
            self.assertIn("Volver al inicio", res_sin_emitir.mensaje)


class TestApiEndpoints(unittest.TestCase):
    def setUp(self):
        main.reset_runtime_state(":memory:")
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


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _build_apple_style_chain_and_jws(
    bundle_id: str = "com.felipe.consulta360",
    product_id: str = "com.felipe.consulta360.pro.anual",
    environment: str = "Production",
    revocation_date=None,
    expires_offset_sec: int = 86400,
) -> tuple[bytes, str]:
    now = datetime.now(timezone.utc)
    root_key = ec.generate_private_key(ec.SECP384R1())
    inter_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())

    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Apple Root G3")])
    inter_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Apple WWDR")])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test App Store Leaf")])

    root_cert = (
        x509.CertificateBuilder()
        .subject_name(root_name)
        .issuer_name(root_name)
        .public_key(root_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=10))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(root_key, hashes.SHA384())
    )
    inter_cert = (
        x509.CertificateBuilder()
        .subject_name(inter_name)
        .issuer_name(root_name)
        .public_key(inter_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(root_key, hashes.SHA384())
    )
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(inter_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=90))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(inter_key, hashes.SHA256())
    )

    x5c = [
        base64.b64encode(leaf_cert.public_bytes(serialization.Encoding.DER)).decode("ascii"),
        base64.b64encode(inter_cert.public_bytes(serialization.Encoding.DER)).decode("ascii"),
    ]
    header = {"alg": "ES256", "x5c": x5c}
    now_ms = int(now.timestamp() * 1000)
    payload = {
        "transactionId": "2000000123456789",
        "originalTransactionId": "2000000123456000",
        "bundleId": bundle_id,
        "productId": product_id,
        "signedDate": now_ms,
        "expiresDate": now_ms + expires_offset_sec * 1000,
        "revocationDate": revocation_date,
        "environment": environment,
    }
    h_b64 = _b64url(json.dumps(header).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    der_sig = leaf_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jws = f"{h_b64}.{p_b64}.{_b64url(raw_sig)}"
    root_pem = root_cert.public_bytes(serialization.Encoding.PEM)
    return root_pem, jws


class TestSecurityMultiUserAndRateLimit(unittest.TestCase):
    def setUp(self):
        main.reset_runtime_state(":memory:")
        self.client = TestClient(main.app)
        self.env_base = {
            "JWT_SECRET_KEY": "jwt_test_secret_muy_largo_y_seguro_123456",
            "APP_HANDSHAKE_SECRET": "handshake_test_secret_654321",
            "ADMIN_API_KEY": "admin_only_secret_999",
            "API_SECRET_KEY": "legacy_secret_old",
            "ALLOW_LEGACY_API_KEY": "false",
            "ALLOW_INSECURE_NO_AUTH": "false",
            "APPLE_BUNDLE_ID": "com.felipe.consulta360",
            "FREE_MONTHLY_BHE_LIMIT": "3",
        }

    def _auth_headers_handshake(self, device_id: str, nonce: str, ts: int | None = None) -> dict[str, str]:
        ts_val = int(time.time()) if ts is None else ts
        sig = calcular_hmac_handshake(self.env_base["APP_HANDSHAKE_SECRET"], device_id, ts_val, nonce)
        return {
            "X-Sincronia-Timestamp": str(ts_val),
            "X-Sincronia-Nonce": nonce,
            "X-Sincronia-Signature": sig,
        }

    def _obtener_jwt(
        self,
        device_id: str,
        rut_emisor: str = "11111111-1",
        nonce: str | None = None,
        storekit_transactions: list[str] | None = None,
    ) -> dict:
        nonce_val = nonce or f"nonce-{device_id}-{time.time_ns()}"
        r = self.client.post(
            "/api/v1/auth/session",
            headers=self._auth_headers_handshake(device_id, nonce_val),
            json={
                "deviceId": device_id,
                "rutEmisor": rut_emisor,
                "bundleId": "com.felipe.consulta360",
                "storekitTransactions": storekit_transactions or [],
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_storekit_jws_verificacion_criptografica(self):
        from storekit_verifier import APPLE_ROOT_G3_SHA256, _load_trusted_roots
        from cryptography.hazmat.primitives import hashes as _hashes

        bundled_roots = _load_trusted_roots()
        self.assertEqual(len(bundled_roots), 1)
        self.assertEqual(bundled_roots[0].fingerprint(_hashes.SHA256()), APPLE_ROOT_G3_SHA256)

        root_pem, valid_jws = _build_apple_style_chain_and_jws()
        ent = verificar_transaccion_storekit(valid_jws, trusted_root_pem=root_pem)
        self.assertEqual(ent.product_id, "com.felipe.consulta360.pro.anual")
        self.assertEqual(ent.environment, "Production")

        root_sem, sem_jws = _build_apple_style_chain_and_jws(product_id="com.felipe.consulta360.pro.semestral")
        ent_sem = verificar_transaccion_storekit(sem_jws, trusted_root_pem=root_sem)
        self.assertEqual(ent_sem.product_id, "com.felipe.consulta360.pro.semestral")

        # Cadena no confiable (otro Root CA) debe ser rechazada
        other_root, forged_jws = _build_apple_style_chain_and_jws()
        self.assertNotEqual(root_pem, other_root)
        with self.assertRaises(StoreKitVerificationError):
            verificar_transaccion_storekit(forged_jws, trusted_root_pem=root_pem)

        # Payload manipulado falla firma ES256
        h, p, s = valid_jws.split(".")
        tampered = f"{h}.{_b64url(b'{\"bundleId\":\"evil\"}')}.{s}"
        with self.assertRaises(StoreKitVerificationError):
            verificar_transaccion_storekit(tampered, trusted_root_pem=root_pem)

        # Expirado o revocado falla
        r_exp, exp_jws = _build_apple_style_chain_and_jws(expires_offset_sec=-120)
        with self.assertRaises(StoreKitVerificationError):
            verificar_transaccion_storekit(exp_jws, trusted_root_pem=r_exp)

        r_rev, rev_jws = _build_apple_style_chain_and_jws(revocation_date=int(time.time() * 1000))
        with self.assertRaises(StoreKitVerificationError):
            verificar_transaccion_storekit(rev_jws, trusted_root_pem=r_rev)

        # Ambiente Xcode bloqueado en producción, permitido solo con flag explícita
        _, xcode_jws = _build_apple_style_chain_and_jws(environment="Xcode")
        with self.assertRaises(StoreKitVerificationError):
            verificar_transaccion_storekit(xcode_jws, trusted_root_pem=root_pem, allow_xcode_test=False)
        ent_xcode = verificar_transaccion_storekit(xcode_jws, trusted_root_pem=root_pem, allow_xcode_test=True)
        self.assertEqual(ent_xcode.environment, "Xcode")

    def test_auth_session_anti_replay_y_actualizacion_pro(self):
        root_pem, valid_jws = _build_apple_style_chain_and_jws()
        with (
            patch.dict(os.environ, self.env_base),
            patch("storekit_verifier.DEFAULT_ROOT_CERT_PATH", new=None),
            patch("storekit_verifier._load_trusted_roots") as mock_roots,
        ):
            from cryptography import x509 as _x509

            mock_roots.return_value = [_x509.load_pem_x509_certificate(root_pem)]

            headers = self._auth_headers_handshake("device-aaa-1111", "nonce-unico-123456")
            payload = {"deviceId": "device-aaa-1111", "rutEmisor": "11.111.111-1", "bundleId": "com.felipe.consulta360"}
            r1 = self.client.post("/api/v1/auth/session", headers=headers, json=payload)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["plan"], "free")
            self.assertEqual(r1.json()["quota"]["limit"], 3)

            # Reutilizar exactamente el mismo handshake+nonce debe rechazarse (anti-replay)
            r_replay = self.client.post("/api/v1/auth/session", headers=headers, json=payload)
            self.assertEqual(r_replay.status_code, 401)

            # Con recibo Apple JWS válido asciende a PRO
            r_pro = self.client.post(
                "/api/v1/auth/session",
                headers=self._auth_headers_handshake("device-aaa-1111", "nonce-unico-223456"),
                json={**payload, "storekitTransactions": [valid_jws]},
            )
            self.assertEqual(r_pro.status_code, 200)
            self.assertEqual(r_pro.json()["plan"], "pro")
            self.assertIsNone(r_pro.json()["quota"]["limit"])

    def test_cuota_gratuita_y_aislamiento_multitenant(self):
        folio_counter = {"n": 100}

        async def _emitir_ok(**kwargs):
            folio_counter["n"] += 1
            return ResultadoEmisionSII(
                ok=True,
                estado="emitida",
                mensaje=f"Emitida N° {folio_counter['n']}",
                folio=folio_counter["n"],
                pdf_bytes=SAMPLE_PDF,
                pdf_es_oficial_sii=True,
            )

        mock_sii = AsyncMock(side_effect=_emitir_ok)
        mock_anular = AsyncMock(
            return_value=ResultadoAnulacionSII(
                ok=True,
                estado="anulada",
                mensaje="Boleta anulada",
                folio=101,
                motivo="error_digitacion",
            )
        )
        with (
            patch.dict(
                os.environ,
                {
                    **self.env_base,
                    "RATE_LIMIT_BHE_PER_MIN": "20",
                    "RATE_LIMIT_RUT_PER_MIN": "20",
                },
            ),
            patch("main.ejecutar_emision_sii", mock_sii),
            patch("main.ejecutar_anulacion_sii", mock_anular),
        ):
            # Legacy API Key deshabilitada por defecto cuando JWT está configurado
            r_legacy = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"X-API-Key": "legacy_secret_old"},
                json={"rutEmisor": "11111111-1", "clave": "abc", "rutReceptor": "12345678-5", "monto": 10000, "glosa": "Sesion"},
            )
            self.assertEqual(r_legacy.status_code, 401)

            tok_a = self._obtener_jwt("device-user-a-0001", "11.111.111-1")["access_token"]
            tok_b = self._obtener_jwt("device-user-b-0002", "76.192.340-4")["access_token"]

            # Usuario A consume 3 boletas reales gratuitas
            for idx in range(3):
                r = self.client.post(
                    "/api/v1/bhe/emitir",
                    headers={"Authorization": f"Bearer {tok_a}"},
                    json={
                        "rutEmisor": "11111111-1",
                        "clave": "abc",
                        "rutReceptor": "12345678-5",
                        "monto": 25000,
                        "glosa": "Psicoterapia",
                        "modoBorrador": False,
                        "enviarCorreo": False,
                        "idempotencyKey": f"shared-idem-{idx}",
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)

            # 4ta boleta real bloqueada con 402 Payment Required
            r4 = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"Authorization": f"Bearer {tok_a}"},
                json={
                    "rutEmisor": "11111111-1",
                    "clave": "abc",
                    "rutReceptor": "12345678-5",
                    "monto": 25000,
                    "glosa": "Psicoterapia",
                    "modoBorrador": False,
                    "enviarCorreo": False,
                },
            )
            self.assertEqual(r4.status_code, 402)
            self.assertEqual(mock_sii.await_count, 3)

            # Otro dispositivo intentando emitir con el MISMO RUT gratuito también queda bloqueado
            tok_reinstall = self._obtener_jwt("device-user-a-reinstall", "11111111-1")["access_token"]
            r_bypass = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"Authorization": f"Bearer {tok_reinstall}"},
                json={
                    "rutEmisor": "11111111-1",
                    "clave": "abc",
                    "rutReceptor": "12345678-5",
                    "monto": 25000,
                    "glosa": "Psicoterapia",
                    "modoBorrador": False,
                    "enviarCorreo": False,
                },
            )
            self.assertEqual(r_bypass.status_code, 402)

            # Aislamiento idempotencyKey entre User A y User B: User B emite con misma key "shared-idem-0" sin recibir folio de A
            r_b = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"Authorization": f"Bearer {tok_b}"},
                json={
                    "rutEmisor": "76.192.340-4",
                    "clave": "xyz",
                    "rutReceptor": "12345678-5",
                    "monto": 35000,
                    "glosa": "Terapia",
                    "modoBorrador": False,
                    "enviarCorreo": False,
                    "idempotencyKey": "shared-idem-0",
                },
            )
            self.assertEqual(r_b.status_code, 200)
            self.assertFalse(r_b.json()["desde_cache_idempotencia"])
            self.assertEqual(r_b.json()["folio"], 104)

            # Anular el folio 101 de A restablece 1 cupo en el mismo mes (sin doble reintegro)
            r_anu = self.client.post(
                "/api/v1/bhe/anular",
                headers={"Authorization": f"Bearer {tok_a}"},
                json={"rutEmisor": "11111111-1", "clave": "abc", "folio": 101, "modoBorrador": False},
            )
            self.assertEqual(r_anu.status_code, 200)
            r_status = self.client.get("/api/v1/account/status", headers={"Authorization": f"Bearer {tok_a}"})
            self.assertEqual(r_status.status_code, 200)
            self.assertEqual(r_status.json()["quota"]["used"], 2)
            self.assertEqual(r_status.json()["quota"]["remaining"], 1)

            # Usuario regular NO puede llamar a /api/v1/email/test
            r_mail_forbidden = self.client.post(
                "/api/v1/email/test",
                headers={"Authorization": f"Bearer {tok_a}"},
                json={"destinatario": "paciente@demo.cl"},
            )
            self.assertEqual(r_mail_forbidden.status_code, 401)

            # ACL en jobs asíncronos: User B no puede leer un job de User A
            r_job_a = self.client.post(
                "/api/v1/bhe/emitir-async",
                headers={"Authorization": f"Bearer {tok_a}"},
                json={
                    "rutEmisor": "11111111-1",
                    "clave": "abc",
                    "rutReceptor": "12345678-5",
                    "monto": 25000,
                    "glosa": "Psicoterapia",
                    "modoBorrador": False,
                    "enviarCorreo": False,
                },
            )
            self.assertEqual(r_job_a.status_code, 202)
            job_id_a = r_job_a.json()["job_id"]
            r_job_b = self.client.get(f"/api/v1/bhe/jobs/{job_id_a}", headers={"Authorization": f"Bearer {tok_b}"})
            self.assertEqual(r_job_b.status_code, 403)

    def test_rate_limiting_lockout_sii_y_crlf(self):
        env_strict = {
            **self.env_base,
            "RATE_LIMIT_AUTH_PER_5MIN": "3",
            "RATE_LIMIT_BHE_PER_MIN": "3",
            "SII_MAX_AUTH_FAILURES": "2",
            "SII_AUTH_LOCKOUT_SECONDS": "120",
        }
        mock_bad_pass = AsyncMock(
            return_value=ResultadoEmisionSII(
                ok=False,
                estado="error_autenticacion",
                mensaje="RUT o Clave Tributaria rechazados por el SII.",
            )
        )
        with patch.dict(os.environ, env_strict), patch("main.ejecutar_emision_sii", mock_bad_pass):
            tok = self._obtener_jwt("device-rate-0001", "11111111-1")["access_token"]

            # Inyección CRLF rechazada antes de llegar al SII
            r_crlf = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "rutEmisor": "11111111-1",
                    "clave": "abc",
                    "rutReceptor": "12345678-5",
                    "correoReceptor": "victim@demo.cl\r\nBcc: spam@evil.com",
                    "monto": 15000,
                    "glosa": "Psicoterapia",
                    "modoBorrador": True,
                },
            )
            self.assertEqual(r_crlf.status_code, 422)

            # 2 intentos fallidos de clave SII -> bloquea temporalmente el RUT sin seguir golpeando sii.cl
            for _ in range(2):
                r_fail = self.client.post(
                    "/api/v1/bhe/emitir",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "rutEmisor": "11111111-1",
                        "clave": "bad",
                        "rutReceptor": "12345678-5",
                        "monto": 15000,
                        "glosa": "Psicoterapia",
                        "modoBorrador": True,
                    },
                )
                self.assertEqual(r_fail.status_code, 200)
                self.assertEqual(r_fail.json()["estado"], "error_autenticacion")

            r_lock = self.client.post(
                "/api/v1/bhe/emitir",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "rutEmisor": "11111111-1",
                    "clave": "bad",
                    "rutReceptor": "12345678-5",
                    "monto": 15000,
                    "glosa": "Psicoterapia",
                    "modoBorrador": True,
                },
            )
            self.assertEqual(r_lock.status_code, 429)
            self.assertIn("Retry-After", r_lock.headers)
            self.assertEqual(mock_bad_pass.await_count, 2)

            # 4to intento en /auth/session dentro de 5 min bloqueado por rate-limit IP (límite = 3)
            self._obtener_jwt("device-rate-0002", "76.192.340-4")
            self._obtener_jwt("device-rate-0003", "10.000.013-K")
            r_rl_auth = self.client.post(
                "/api/v1/auth/session",
                headers=self._auth_headers_handshake("device-rate-0004", "nonce-rate-0004"),
                json={"deviceId": "device-rate-0004", "rutEmisor": "11111111-1", "bundleId": "com.felipe.consulta360"},
            )
            self.assertEqual(r_rl_auth.status_code, 429)
            self.assertIn("Retry-After", r_rl_auth.headers)

    def test_rutas_web_publicas_y_seguridad_assets(self):
        for ruta, texto in [
            ("/", "Sincronía"),
            ("/soporte", "Soporte Técnico"),
            ("/privacidad", "Política de Privacidad"),
            ("/terminos", "Términos del Servicio"),
        ]:
            resp = self.client.get(ruta)
            self.assertEqual(resp.status_code, 200, f"Fallo en {ruta}")
            self.assertIn("text/html", resp.headers.get("content-type", ""))
            self.assertIn(texto, resp.text)
            self.assertNotIn("felipe.zapata.zavala@gmail.com", resp.text.lower())
            self.assertNotIn("mailto:", resp.text.lower())

            head_resp = self.client.head(ruta)
            self.assertEqual(head_resp.status_code, 200, f"Fallo HEAD en {ruta}")

        self.assertEqual(self.client.head("/privacidad/").status_code, 200)
        self.assertEqual(self.client.head("/health").status_code, 200)

        soporte_html = self.client.get("/soporte").text
        self.assertIn('id="soporte-form"', soporte_html)

        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("https://apps.apple.com/app/id6833744970", home.text)
        self.assertIn('href="/app/"', home.text)
        self.assertIn('href="/app/?mode=login"', home.text)
        self.assertIn("Ir a la Web App", home.text)
        self.assertIn("https://developers.google.com/terms/api-services-user-data-policy", home.text)

        privacidad_html = self.client.get("/privacidad").text
        self.assertIn("Google Calendar", privacidad_html)
        self.assertIn("https://developers.google.com/terms/api-services-user-data-policy", privacidad_html)
        self.assertIn("Limited Use", privacidad_html)
        self.assertIn('class="hero-platforms"', home.text)
        self.assertIn("Descarga en App Store", home.text)
        self.assertIn("Usa Sincronía Web", home.text)
        self.assertIn('name="apple-itunes-app" content="app-id=6833744970"', home.text)

        css = self.client.get("/styles.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("text/css", css.headers.get("content-type", ""))
        self.assertIn(".hero-platforms", css.text)

        icon = self.client.get("/assets/sincronia-icon.png")
        self.assertEqual(icon.status_code, 200)
        self.assertIn("image/png", icon.headers.get("content-type", ""))

        bad_asset = self.client.get("/assets/..%2Fmain.py")
        self.assertEqual(bad_asset.status_code, 404)

        self.assertIn('id="landing-reel-video"', home.text)
        self.assertIn('/media/reel-dia-a-dia.mp4', home.text)

        reel_meta = self.client.get("/api/v1/public/landing-reel")
        self.assertEqual(reel_meta.status_code, 200)
        self.assertTrue(reel_meta.json()["available"])
        self.assertFalse(reel_meta.json()["hasCustomReel"])

        reel_head = self.client.head("/media/reel-dia-a-dia.mp4")
        self.assertEqual(reel_head.status_code, 200)
        self.assertIn("video/", reel_head.headers.get("content-type", ""))

    def test_admin_landing_reel_upload_validacion_y_reset(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_reel = os.path.join(tmpdir, "custom_reel.mp4")
            with patch.dict(
                os.environ,
                {"ADMIN_API_KEY": "admin_reel_key_123", "LANDING_REEL_PATH": custom_reel},
                clear=False,
            ):
                bad = self.client.post(
                    "/api/v1/admin/landing-reel",
                    headers={"X-Admin-Key": "admin_reel_key_123"},
                    content=b"NOT_A_VIDEO_" + b"x" * 2048,
                )
                self.assertEqual(bad.status_code, 422)

                fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\xab" * 2048
                ok_up = self.client.post(
                    "/api/v1/admin/landing-reel?title=Reel+Personalizado&caption=Flujo+Diario",
                    headers={"X-Admin-Key": "admin_reel_key_123", "Content-Type": "video/mp4"},
                    content=fake_mp4,
                )
                self.assertEqual(ok_up.status_code, 200, ok_up.text)
                meta = ok_up.json()["reel"]
                self.assertTrue(meta["hasCustomReel"])
                self.assertEqual(meta["title"], "Reel Personalizado")

                streamed = self.client.get("/media/reel-dia-a-dia.mp4")
                self.assertEqual(streamed.status_code, 200)
                self.assertEqual(streamed.content, fake_mp4)

                reset = self.client.delete(
                    "/api/v1/admin/landing-reel",
                    headers={"X-Admin-Key": "admin_reel_key_123"},
                )
                self.assertEqual(reset.status_code, 200)
                self.assertFalse(reset.json()["reel"]["hasCustomReel"])

    def test_formulario_soporte_publico_rate_limit_y_honeypot(self):
        with (
            patch("main.enviar_consulta_soporte", AsyncMock(return_value=(False, "Error transitorio"))),
            patch.dict(
                os.environ,
                {
                    "SOPORTE_EMAIL": "",
                    "RESEND_REPLY_TO": "",
                    "RATE_LIMIT_SOPORTE_PER_10MIN": "2",
                },
            ),
        ):
            r_health_on = self.client.get("/health")
            self.assertEqual(r_health_on.status_code, 200)
            self.assertTrue(r_health_on.json()["soporte_configured"])

            r_503 = self.client.post(
                "/api/soporte",
                json={
                    "nombre": "Camila Rojas",
                    "correo": "camila@consulta.cl",
                    "motivo": "Soporte Técnico",
                    "mensaje": "No puedo emitir mi boleta de esta sesión.",
                    "website": "",
                },
            )
            self.assertEqual(r_503.status_code, 503)
            self.assertNotIn("SOPORTE_EMAIL", r_503.text)

        main._RATE_LIMITER.reset()
        mock_envio = AsyncMock(return_value=(True, "Consulta enviada a Soporte."))
        with (
            patch("main.enviar_consulta_soporte", mock_envio),
            patch.dict(
                os.environ,
                {
                    "SOPORTE_EMAIL": "soporte-privado@example.com",
                    "RATE_LIMIT_SOPORTE_PER_10MIN": "2",
                },
            ),
        ):
            r_health_on = self.client.get("/health")
            self.assertTrue(r_health_on.json()["soporte_configured"])

            # Validaciones de formato (correo inválido y mensaje corto)
            r_bad_mail = self.client.post(
                "/api/soporte",
                json={
                    "nombre": "Camila Rojas",
                    "correo": "correo-invalido",
                    "motivo": "Soporte Técnico",
                    "mensaje": "Mensaje de prueba suficientemente largo.",
                },
            )
            self.assertEqual(r_bad_mail.status_code, 422)

            # Honeypot relleno: responde 200 silencioso pero NO despacha correo
            r_bot = self.client.post(
                "/api/soporte",
                json={
                    "nombre": "Bot Spam",
                    "correo": "bot@spam.invalid",
                    "motivo": "Otro",
                    "mensaje": "Compra enlaces baratos ahora mismo.",
                    "website": "https://spam.invalid",
                },
            )
            self.assertEqual(r_bot.status_code, 200)
            self.assertEqual(mock_envio.await_count, 0)

            # 2 envíos legítimos permitidos
            for idx in range(2):
                r_ok = self.client.post(
                    "/api/soporte",
                    json={
                        "nombre": f"Ps. Andrés {idx}",
                        "correo": "andres@consulta.cl",
                        "motivo": "Boletas SII",
                        "mensaje": "Consulta válida sobre boletas emitidas hoy.",
                    },
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertTrue(r_ok.json()["ok"])

            self.assertEqual(mock_envio.await_count, 2)

            # 3er envío en la ventana bloqueado por rate limit
            r_rl = self.client.post(
                "/api/soporte",
                json={
                    "nombre": "Ps. Andrés 3",
                    "correo": "andres@consulta.cl",
                    "motivo": "Otro",
                    "mensaje": "Tercer mensaje consecutivo dentro de la misma ventana.",
                },
            )
            self.assertEqual(r_rl.status_code, 429)
            self.assertIn("Retry-After", r_rl.headers)


class TestHardeningSiiTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_driver_playwright_devuelve_error_navegador_y_libera_semaforo(self):
        class _HungAsyncPlaywright:
            async def __aenter__(self):
                await asyncio.sleep(5)

            async def __aexit__(self, *args):
                return None

        with patch.dict(os.environ, {"SII_DRIVER_TIMEOUT_SECONDS": "0.1"}), patch(
            "sii_automator.async_playwright", lambda: _HungAsyncPlaywright()
        ):
            res1 = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret",
                rut_receptor="12345678-5",
                nombre_receptor="Paciente Test",
                direccion_receptor="Santiago",
                monto_bruto=35000,
                glosa="Atención psicológica",
                modo_borrador=False,
                sii_login_url="https://mock-sii.local/login",
            )
            self.assertFalse(res1.ok)
            self.assertEqual(res1.estado, "error_navegador")

            # Confirmar que el semáforo se liberó y no queda colgado en una segunda llamada
            res2 = await ejecutar_emision_sii(
                rut_emisor="11111111-1",
                clave_tributaria="secret",
                rut_receptor="12345678-5",
                nombre_receptor="Paciente Test",
                direccion_receptor="Santiago",
                monto_bruto=35000,
                glosa="Atención psicológica",
                modo_borrador=False,
                sii_login_url="https://mock-sii.local/login",
            )
            self.assertFalse(res2.ok)
            self.assertEqual(res2.estado, "error_navegador")


if __name__ == "__main__":
    unittest.main()
