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
from email_service import (
    enviar_alerta_apple_notificacion,
    enviar_boleta_por_correo,
    enviar_consulta_soporte,
    formatear_clp,
)
from rut_utils import calcular_montos_bhe, es_rut_valido, formatear_rut_api, formatear_rut_visual
from security import calcular_hmac_handshake
from sii_automator import (
    ResultadoAnulacionSII,
    ResultadoEmisionSII,
    ejecutar_anulacion_sii,
    ejecutar_emision_eboleta_sii,
    ejecutar_emision_sii,
)
from storekit_verifier import StoreKitVerificationError, verificar_notificacion_apple_v2, verificar_transaccion_storekit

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
                const selBox = document.getElementById('tipoDteSoloSelections');
                const lbl = document.getElementById('tipoDteSoloLbl');
                selBox.innerHTML = '';
                if (lbl) lbl.style.display = 'block';
                setTimeout(() => {
                  if (activeTipos.some(t => t.codigo === 41)) {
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

        with patch.dict(os.environ, {"SOPORTE_EMAIL": "", "RESEND_REPLY_TO": ""}):
            ok_missing, _ = await enviar_consulta_soporte(
                nombre="Camila Rojas",
                correo_usuario="camila@consulta.cl",
                motivo="Otro",
                mensaje="Necesito ayuda con mi cuenta.",
            )
        self.assertFalse(ok_missing)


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

    async def test_eboleta_oauth_y_spa_vuetify_mocked(self):
        with patch("sii_automator.async_playwright", _patched_async_playwright):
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


def _sign_apple_test_jws(leaf_key, x5c: list[str], payload: dict) -> str:
    header = {"alg": "ES256", "x5c": x5c}
    h_b64 = _b64url(json.dumps(header).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    der_sig = leaf_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{h_b64}.{p_b64}.{_b64url(raw_sig)}"


def _build_apple_test_pki():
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
    root_pem = root_cert.public_bytes(serialization.Encoding.PEM)
    return root_pem, leaf_key, x5c, now


def _build_apple_style_chain_and_jws(
    bundle_id: str = "com.felipe.consulta360",
    product_id: str = "com.felipe.consulta360.pro.anual",
    environment: str = "Production",
    revocation_date=None,
    expires_offset_sec: int = 86400,
) -> tuple[bytes, str]:
    root_pem, leaf_key, x5c, now = _build_apple_test_pki()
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
    jws = _sign_apple_test_jws(leaf_key, x5c, payload)
    return root_pem, jws


def _build_apple_v2_notification_jws(
    notification_uuid: str = "notif-uuid-0001",
    notification_type: str = "SUBSCRIBED",
    subtype: str = "INITIAL_BUY",
    bundle_id: str = "com.felipe.consulta360",
    product_id: str = "com.felipe.consulta360.pro.anual",
    environment: str = "Production",
    original_transaction_id: str = "2000000123456000",
    transaction_id: str = "2000000123456789",
    expires_offset_sec: int = 86400,
    revocation_date=None,
    auto_renew_status: int | None = 1,
    price_milliunits: int | None = 149990000,
    currency: str = "CLP",
    offer_type: int | None = None,
    offer_identifier: str = "",
    transaction_reason: str = "PURCHASE",
    include_tx: bool = True,
    pki=None,
) -> tuple[bytes, str]:
    if pki is None:
        pki = _build_apple_test_pki()
    root_pem, leaf_key, x5c, now = pki
    now_ms = int(now.timestamp() * 1000)

    data: dict = {
        "bundleId": bundle_id,
        "environment": environment,
    }
    if include_tx:
        tx_payload: dict = {
            "transactionId": transaction_id,
            "originalTransactionId": original_transaction_id,
            "bundleId": bundle_id,
            "productId": product_id,
            "signedDate": now_ms,
            "purchaseDate": now_ms,
            "expiresDate": now_ms + expires_offset_sec * 1000,
            "environment": environment,
        }
        if revocation_date is not None:
            tx_payload["revocationDate"] = revocation_date
        if price_milliunits is not None:
            tx_payload["price"] = price_milliunits
            tx_payload["currency"] = currency
        if offer_type is not None:
            tx_payload["offerType"] = offer_type
        if offer_identifier:
            tx_payload["offerIdentifier"] = offer_identifier
        if transaction_reason:
            tx_payload["transactionReason"] = transaction_reason
        data["signedTransactionInfo"] = _sign_apple_test_jws(leaf_key, x5c, tx_payload)

    if auto_renew_status is not None and include_tx:
        renewal_payload = {
            "originalTransactionId": original_transaction_id,
            "autoRenewProductId": product_id,
            "productId": product_id,
            "autoRenewStatus": auto_renew_status,
            "signedDate": now_ms,
            "environment": environment,
        }
        data["signedRenewalInfo"] = _sign_apple_test_jws(leaf_key, x5c, renewal_payload)

    outer_payload = {
        "notificationType": notification_type,
        "subtype": subtype,
        "notificationUUID": notification_uuid,
        "version": "2.0",
        "signedDate": now_ms,
        "data": data,
    }
    return root_pem, _sign_apple_test_jws(leaf_key, x5c, outer_payload)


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
            self.assertEqual(r_status.json()["quota"]["annul_limit"], 3)
            self.assertEqual(r_status.json()["quota"]["annul_used"], 1)
            self.assertEqual(r_status.json()["quota"]["annul_remaining"], 2)
            self.assertTrue(r_status.json()["quota"]["can_annul"])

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

    def test_cuota_gratuita_anulacion_tres_veces_y_luego_pro(self):
        root_pem, valid_jws = _build_apple_style_chain_and_jws()
        folio_counter = {"n": 300}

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

        anular_calls = {"n": 0}

        async def _anular_dinamico(**kwargs):
            anular_calls["n"] += 1
            folio = kwargs["folio"]
            if folio == 999:
                return ResultadoAnulacionSII(
                    ok=False,
                    estado="ya_anulada",
                    mensaje="Ya estaba anulada",
                    folio=folio,
                    motivo=kwargs["motivo"],
                )
            return ResultadoAnulacionSII(
                ok=True,
                estado="anulada",
                mensaje=f"Anulada {folio}",
                folio=folio,
                motivo=kwargs["motivo"],
            )

        with (
            patch.dict(
                os.environ,
                {
                    **self.env_base,
                    "RATE_LIMIT_BHE_PER_MIN": "30",
                    "RATE_LIMIT_RUT_PER_MIN": "30",
                    "FREE_MONTHLY_BHE_LIMIT": "3",
                    "FREE_MONTHLY_ANNUL_LIMIT": "3",
                },
            ),
            patch("main.ejecutar_emision_sii", AsyncMock(side_effect=_emitir_ok)),
            patch("main.ejecutar_anulacion_sii", AsyncMock(side_effect=_anular_dinamico)),
            patch("storekit_verifier.DEFAULT_ROOT_CERT_PATH", new=None),
            patch("storekit_verifier._load_trusted_roots") as mock_roots,
        ):
            from cryptography import x509 as _x509

            mock_roots.return_value = [_x509.load_pem_x509_certificate(root_pem)]

            tok_free = self._obtener_jwt("device-free-anu-01", "11.111.111-1")["access_token"]

            # Emite 3 boletas gratuitas (folios 301, 302, 303)
            for idx in range(3):
                r_em = self.client.post(
                    "/api/v1/bhe/emitir",
                    headers={"Authorization": f"Bearer {tok_free}"},
                    json={
                        "rutEmisor": "11111111-1",
                        "clave": "abc",
                        "rutReceptor": "12345678-5",
                        "monto": 20000,
                        "glosa": "Sesion clinica",
                        "modoBorrador": False,
                        "enviarCorreo": False,
                        "idempotencyKey": f"anu-emit-{idx}",
                    },
                )
                self.assertEqual(r_em.status_code, 200, r_em.text)

            # Intento fallido ("ya_anulada") NO debe consumir cupo de anulación gratuita
            r_ya = self.client.post(
                "/api/v1/bhe/anular",
                headers={"Authorization": f"Bearer {tok_free}"},
                json={"rutEmisor": "11111111-1", "clave": "abc", "folio": 999, "modoBorrador": False},
            )
            self.assertEqual(r_ya.status_code, 200)
            self.assertEqual(r_ya.json()["estado"], "ya_anulada")

            st_after_fail = self.client.get("/api/v1/account/status", headers={"Authorization": f"Bearer {tok_free}"}).json()
            self.assertEqual(st_after_fail["quota"]["annul_used"], 0)
            self.assertEqual(st_after_fail["quota"]["annul_remaining"], 3)
            self.assertTrue(st_after_fail["quota"]["can_annul"])

            # 3 anulaciones reales exitosas permitidas en plan gratuito
            for folio in (301, 302, 303):
                r_a = self.client.post(
                    "/api/v1/bhe/anular",
                    headers={"Authorization": f"Bearer {tok_free}"},
                    json={"rutEmisor": "11111111-1", "clave": "abc", "folio": folio, "modoBorrador": False},
                )
                self.assertEqual(r_a.status_code, 200, r_a.text)
                self.assertTrue(r_a.json()["ok"])

            st_exhausted = self.client.get("/api/v1/account/status", headers={"Authorization": f"Bearer {tok_free}"}).json()
            self.assertEqual(st_exhausted["quota"]["annul_used"], 3)
            self.assertEqual(st_exhausted["quota"]["annul_remaining"], 0)
            self.assertFalse(st_exhausted["quota"]["can_annul"])

            # 4ta anulación en plan gratuito debe bloquearse con HTTP 402 sin invocar SII
            calls_before_402 = anular_calls["n"]
            r_4th = self.client.post(
                "/api/v1/bhe/anular",
                headers={"Authorization": f"Bearer {tok_free}"},
                json={"rutEmisor": "11111111-1", "clave": "abc", "folio": 304, "modoBorrador": False},
            )
            self.assertEqual(r_4th.status_code, 402)
            self.assertEqual(anular_calls["n"], calls_before_402)

            # Otro dispositivo con el mismo RUT gratuito tampoco puede evadir el tope de anulaciones
            tok_other = self._obtener_jwt("device-free-anu-02", "11.111.111-1")["access_token"]
            r_bypass = self.client.post(
                "/api/v1/bhe/anular",
                headers={"Authorization": f"Bearer {tok_other}"},
                json={"rutEmisor": "11111111-1", "clave": "abc", "folio": 305, "modoBorrador": False},
            )
            self.assertEqual(r_bypass.status_code, 402)

            # Al suscribirse a Sincronía PRO, puede anular sin tope
            r_pro_session = self.client.post(
                "/api/v1/auth/session",
                headers=self._auth_headers_handshake("device-free-anu-01", "nonce-pro-upgrade-anu-1"),
                json={
                    "deviceId": "device-free-anu-01",
                    "rutEmisor": "11.111.111-1",
                    "bundleId": "com.felipe.consulta360",
                    "storekitTransactions": [valid_jws],
                },
            )
            self.assertEqual(r_pro_session.status_code, 200)
            self.assertEqual(r_pro_session.json()["plan"], "pro")
            self.assertIsNone(r_pro_session.json()["quota"]["annul_limit"])
            self.assertTrue(r_pro_session.json()["quota"]["can_annul"])

            tok_pro = r_pro_session.json()["access_token"]
            r_pro_annul = self.client.post(
                "/api/v1/bhe/anular",
                headers={"Authorization": f"Bearer {tok_pro}"},
                json={"rutEmisor": "11111111-1", "clave": "abc", "folio": 306, "modoBorrador": False},
            )
            self.assertEqual(r_pro_annul.status_code, 200, r_pro_annul.text)
            self.assertTrue(r_pro_annul.json()["ok"])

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

        css = self.client.get("/styles.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("text/css", css.headers.get("content-type", ""))
        self.assertIn(".hero-platforms", css.text)

        home_html = self.client.get("/").text
        self.assertIn("https://apps.apple.com/app/id6833744970", home_html)
        self.assertIn("https://sincronia-web-backend-production.up.railway.app/app/", home_html)
        self.assertIn('class="hero-platforms"', home_html)
        self.assertIn("Descarga en App Store", home_html)
        self.assertIn("Usa Sincronía Web", home_html)
        self.assertIn('name="apple-itunes-app" content="app-id=6833744970"', home_html)
        self.assertIn("citas periódicas", home_html)
        self.assertIn("glosas personalizables", home_html)
        self.assertIn("Hasta 3 boletas SII gratis al mes (con anulación SII y PDF)", home_html)
        terminos_html = self.client.get("/terminos").text
        self.assertIn("con anulación directa incluida", terminos_html)

        icon = self.client.get("/assets/sincronia-icon.png")
        self.assertEqual(icon.status_code, 200)
        self.assertIn("image/png", icon.headers.get("content-type", ""))

        bad_asset = self.client.get("/assets/..%2Fmain.py")
        self.assertEqual(bad_asset.status_code, 404)

    def test_formulario_soporte_publico_rate_limit_y_honeypot(self):
        with patch.dict(
            os.environ,
            {
                "SOPORTE_EMAIL": "",
                "RESEND_REPLY_TO": "",
                "RATE_LIMIT_SOPORTE_PER_10MIN": "2",
            },
        ):
            r_health_off = self.client.get("/health")
            self.assertEqual(r_health_off.status_code, 200)
            self.assertFalse(r_health_off.json()["soporte_configured"])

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

    def test_apple_v2_notifications_y_monitoreo_admin_en_vivo(self):
        from cryptography import x509 as _x509

        pki = _build_apple_test_pki()
        root_pem, leaf_key, x5c, now = pki
        now_ms = int(now.timestamp() * 1000)

        # JWS de StoreKit 2 para vincular un usuario PRO en /api/v1/auth/session
        jws_user_pro = _sign_apple_test_jws(
            leaf_key,
            x5c,
            {
                "transactionId": "2000000123456789",
                "originalTransactionId": "2000000123456000",
                "bundleId": "com.felipe.consulta360",
                "productId": "com.felipe.consulta360.pro.anual",
                "signedDate": now_ms,
                "expiresDate": now_ms + 86400 * 1000,
                "environment": "Production",
            },
        )
        _, notif_test = _build_apple_v2_notification_jws(
            notification_uuid="uuid-test-001",
            notification_type="TEST",
            subtype="",
            include_tx=False,
            auto_renew_status=None,
            pki=pki,
        )
        _, notif_subscribed = _build_apple_v2_notification_jws(
            notification_uuid="uuid-sub-001",
            notification_type="SUBSCRIBED",
            subtype="INITIAL_BUY",
            price_milliunits=149990000,
            currency="CLP",
            pki=pki,
        )
        _, notif_offer_code = _build_apple_v2_notification_jws(
            notification_uuid="uuid-offer-001",
            notification_type="SUBSCRIBED",
            subtype="INITIAL_BUY",
            original_transaction_id="2000000999888777",
            transaction_id="2000000999888778",
            product_id="com.felipe.consulta360.pro.mensual",
            price_milliunits=0,
            currency="CLP",
            offer_type=3,
            offer_identifier="COLEGIO2026",
            pki=pki,
        )
        _, notif_refund = _build_apple_v2_notification_jws(
            notification_uuid="uuid-refund-001",
            notification_type="REFUND",
            subtype="",
            revocation_date=now_ms,
            auto_renew_status=0,
            pki=pki,
        )
        _, notif_wrong_bundle = _build_apple_v2_notification_jws(
            notification_uuid="uuid-bad-bundle",
            bundle_id="com.otro.app",
            pki=pki,
        )
        _, forged_notif = _build_apple_v2_notification_jws(
            notification_uuid="uuid-forged",
        )

        # Verificación directa
        parsed = verificar_notificacion_apple_v2(notif_subscribed, trusted_root_pem=root_pem)
        self.assertEqual(parsed.notification_type, "SUBSCRIBED")
        self.assertEqual(parsed.product_id, "com.felipe.consulta360.pro.anual")
        self.assertEqual(parsed.price_milliunits, 149990000)
        self.assertEqual(parsed.currency, "CLP")
        self.assertIsNone(parsed.offer_type)
        parsed_offer = verificar_notificacion_apple_v2(notif_offer_code, trusted_root_pem=root_pem)
        self.assertEqual(parsed_offer.offer_type, 3)
        self.assertEqual(parsed_offer.offer_identifier, "COLEGIO2026")
        self.assertEqual(parsed_offer.price_milliunits, 0)
        with self.assertRaises(StoreKitVerificationError):
            verificar_notificacion_apple_v2(forged_notif, trusted_root_pem=root_pem)

        mock_alerta = AsyncMock(return_value=(True, "Enviado"))
        with (
            patch.dict(
                os.environ,
                {
                    **self.env_base,
                    "SOPORTE_EMAIL": "monitor@sincroniapp.cl",
                    "APPLE_NOTIFICATIONS_EMAIL_ENABLED": "true",
                },
            ),
            patch("storekit_verifier.DEFAULT_ROOT_CERT_PATH", new=None),
            patch("storekit_verifier._load_trusted_roots", return_value=[_x509.load_pem_x509_certificate(root_pem)]),
            patch("main.enviar_alerta_apple_notificacion", mock_alerta),
        ):
            # 1. Crear 1 usuario free y 1 usuario PRO
            free_sess = self._obtener_jwt("device-free-live-01", "")
            tok_free = free_sess["access_token"]
            self._obtener_jwt(
                "device-pro-live-01",
                "11.111.111-1",
                storekit_transactions=[jws_user_pro],
            )

            # 2. Seguridad del panel y API admin
            r_no_auth = self.client.get("/api/v1/admin/metrics")
            self.assertEqual(r_no_auth.status_code, 401)
            r_user_jwt = self.client.get("/api/v1/admin/metrics", headers={"Authorization": f"Bearer {tok_free}"})
            self.assertEqual(r_user_jwt.status_code, 401)

            r_monitor = self.client.get("/admin/monitor")
            self.assertEqual(r_monitor.status_code, 200)
            self.assertIn("Monitor en Vivo", r_monitor.text)
            self.assertIn("Probar correo", r_monitor.text)
            self.assertEqual(r_monitor.headers.get("x-robots-tag"), "noindex, nofollow")
            self.assertNotIn(self.env_base["ADMIN_API_KEY"], r_monitor.text)

            # 3. Webhook Apple rechaza firmas falsas o bundleId ajeno
            r_forged = self.client.post("/api/v1/apple/notifications", json={"signedPayload": forged_notif})
            self.assertEqual(r_forged.status_code, 400)
            r_bad_bundle = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_wrong_bundle})
            self.assertEqual(r_bad_bundle.status_code, 400)

            # 4. Notificación TEST + SUBSCRIBED + duplicado idempotente
            r_test = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_test})
            self.assertEqual(r_test.status_code, 200)
            self.assertEqual(r_test.json()["notification_type"], "TEST")
            self.assertFalse(r_test.json()["duplicate"])

            r_sub = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_subscribed})
            self.assertEqual(r_sub.status_code, 200)
            self.assertEqual(r_sub.json()["status"], "active")
            self.assertFalse(r_sub.json()["duplicate"])

            r_dup = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_subscribed})
            self.assertEqual(r_dup.status_code, 200)
            self.assertTrue(r_dup.json()["duplicate"])

            r_offer = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_offer_code})
            self.assertEqual(r_offer.status_code, 200)
            self.assertEqual(r_offer.json()["offer_type"], 3)
            self.assertEqual(r_offer.json()["offer_identifier"], "COLEGIO2026")
            self.assertEqual(mock_alerta.await_count, 3)

            # 5. Consultar métricas en vivo
            r_metrics = self.client.get(
                "/api/v1/admin/metrics",
                headers={"X-Admin-Key": self.env_base["ADMIN_API_KEY"]},
            )
            self.assertEqual(r_metrics.status_code, 200)
            m = r_metrics.json()
            self.assertEqual(m["dispositivos"]["total"], 2)
            self.assertEqual(m["dispositivos"]["nuevos_hoy"], 2)
            self.assertEqual(m["dispositivos"]["con_rut_sii"], 1)
            self.assertEqual(m["dispositivos"]["plan_pro_vinculados"], 1)
            self.assertEqual(m["suscripciones_apple"]["activas_produccion"], 2)
            self.assertEqual(
                m["suscripciones_apple"]["por_producto_produccion"]["com.felipe.consulta360.pro.anual"],
                1,
            )
            self.assertEqual(
                m["suscripciones_apple"]["por_producto_produccion"]["com.felipe.consulta360.pro.mensual"],
                1,
            )
            self.assertEqual(len(m["notificaciones_apple_recientes"]), 3)
            labels = {n["notification_uuid"]: n["offer_label"] for n in m["notificaciones_apple_recientes"]}
            self.assertEqual(labels["uuid-sub-001"], "Pago directo")
            self.assertEqual(labels["uuid-offer-001"], "Código de oferta / promo (COLEGIO2026)")
            # Privacidad: no exponer device_id ni RUT completo sin mascarar
            serialized = json.dumps(m)
            self.assertNotIn("device-pro-live-01", serialized)
            self.assertNotIn("11111111-1", serialized)

            # 6. REFUND degrada suscripción y actualiza el usuario vinculado a free
            r_ref = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_refund})
            self.assertEqual(r_ref.status_code, 200)
            self.assertEqual(r_ref.json()["status"], "revoked")

            r_metrics_after = self.client.get(
                "/api/v1/admin/metrics",
                headers={"X-Admin-Key": self.env_base["ADMIN_API_KEY"]},
            )
            m2 = r_metrics_after.json()
            self.assertEqual(m2["suscripciones_apple"]["activas_produccion"], 1)
            self.assertEqual(m2["suscripciones_apple"]["revocadas_o_reembolsadas"], 1)
            self.assertEqual(m2["dispositivos"]["plan_pro_vinculados"], 0)
            self.assertEqual(mock_alerta.await_count, 4)

            # 7. Con APPLE_NOTIFICATIONS_EMAIL_ENABLED desactivado (o por defecto), registra evento sin enviar correo
            _, notif_silenciada = _build_apple_v2_notification_jws(
                notification_uuid="uuid-silent-001",
                notification_type="DID_RENEW",
                subtype="",
                original_transaction_id="2000000888",
                product_id="com.felipe.consulta360.pro.mensual",
                price_milliunits=14990000,
                currency="CLP",
                pki=pki,
            )
            with patch.dict(os.environ, {"APPLE_NOTIFICATIONS_EMAIL_ENABLED": "false"}):
                self.assertFalse(self.client.get("/health").json()["apple_notifications_email_enabled"])
                r_sil = self.client.post("/api/v1/apple/notifications", json={"signedPayload": notif_silenciada})
                self.assertEqual(r_sil.status_code, 200)
                self.assertFalse(r_sil.json()["duplicate"])
                self.assertEqual(mock_alerta.await_count, 4)
            os.environ.pop("APPLE_NOTIFICATIONS_EMAIL_ENABLED", None)
            self.assertFalse(self.client.get("/health").json()["apple_notifications_email_enabled"])


class TestAppleAlertEmail(unittest.IsolatedAsyncioTestCase):
    def test_migracion_columnas_apple_sobre_bd_existente(self):
        import sqlite3
        import tempfile
        from tenant_store import TenantStore

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "legacy.db")
            conn = sqlite3.connect(db_file)
            conn.executescript(
                """
                CREATE TABLE monthly_usage (
                    scope_key TEXT NOT NULL,
                    periodo TEXT NOT NULL,
                    emitidas INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (scope_key, periodo)
                );
                CREATE TABLE apple_notifications (
                    notification_uuid TEXT PRIMARY KEY,
                    notification_type TEXT NOT NULL,
                    subtype TEXT NOT NULL DEFAULT '',
                    environment TEXT NOT NULL DEFAULT '',
                    bundle_id TEXT NOT NULL DEFAULT '',
                    product_id TEXT NOT NULL DEFAULT '',
                    original_transaction_id TEXT NOT NULL DEFAULT '',
                    transaction_id TEXT NOT NULL DEFAULT '',
                    expires_at REAL,
                    revocation_date REAL,
                    auto_renew_status INTEGER,
                    price_milliunits INTEGER,
                    currency TEXT NOT NULL DEFAULT '',
                    signed_at REAL,
                    received_at REAL NOT NULL
                );
                CREATE TABLE apple_subscriptions (
                    original_transaction_id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL DEFAULT '',
                    environment TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'unknown',
                    auto_renew_status INTEGER,
                    expires_at REAL,
                    revoked_at REAL,
                    last_notification_type TEXT NOT NULL DEFAULT '',
                    last_subtype TEXT NOT NULL DEFAULT '',
                    last_transaction_id TEXT NOT NULL DEFAULT '',
                    price_milliunits INTEGER,
                    currency TEXT NOT NULL DEFAULT '',
                    first_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            conn.close()

            store = TenantStore(db_path=db_file)
            try:
                metrics = store.get_live_metrics()
                self.assertEqual(metrics["suscripciones_apple"]["total_registradas"], 0)
                cols_usage = {
                    r["name"] for r in store._conn.execute("PRAGMA table_info(monthly_usage)").fetchall()
                }
                self.assertIn("anuladas", cols_usage)
                cols_notif = {
                    r["name"] for r in store._conn.execute("PRAGMA table_info(apple_notifications)").fetchall()
                }
                self.assertIn("offer_type", cols_notif)
                self.assertIn("offer_identifier", cols_notif)
                self.assertIn("transaction_reason", cols_notif)
            finally:
                store.close()

    async def test_enviar_alerta_apple_notificacion_formatea_precio_y_escapa(self):
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})

        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "sec_123",
                "SOPORTE_EMAIL": "felipe@ejemplo.cl",
                "MONITOR_ALERT_EMAIL": "",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                ok, _ = await enviar_alerta_apple_notificacion(
                    notification_type="SUBSCRIBED",
                    subtype="INITIAL_BUY",
                    environment="Production",
                    product_id="com.felipe.consulta360.pro.anual",
                    status="active",
                    original_transaction_id="2000000999",
                    notification_uuid="uuid-1234",
                    expires_at=time.time() + 86400,
                    auto_renew_status=1,
                    price_milliunits=0,
                    currency="CLP",
                    offer_type=3,
                    offer_identifier="COLEGIO2026",
                    client=client,
                )
        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["to"], "felipe@ejemplo.cl")
        self.assertIn("Sincronía PRO Anual", captured[0]["subject"])
        self.assertIn("Código de oferta / promo (COLEGIO2026)", captured[0]["subject"])
        self.assertIn("$0 CLP", captured[0]["text"])
        self.assertIn("COLEGIO2026", captured[0]["html"])
        self.assertIn("Production", captured[0]["html"])

    async def test_gmail_html_falla_y_usa_fallback_resend(self):
        urls_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            urls_called.append(str(request.url))
            if "script.google.com" in str(request.url):
                return httpx.Response(200, text="<html><body>Necesitas acceso</body></html>")
            return httpx.Response(200, json={"id": "resend_fallback_1"})

        with patch.dict(
            os.environ,
            {
                "GMAIL_APPS_SCRIPT_URL": "https://script.google.com/macros/s/demo/exec",
                "GMAIL_APPS_SCRIPT_SECRET": "sec_123",
                "RESEND_API_KEY": "re_test_fallback",
                "RESEND_FROM_EMAIL": "Sincronía <onboarding@resend.dev>",
                "SOPORTE_EMAIL": "felipe@ejemplo.cl",
            },
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                ok, detail = await enviar_alerta_apple_notificacion(
                    notification_type="TEST",
                    subtype="",
                    environment="Production",
                    product_id="",
                    status="test",
                    original_transaction_id="",
                    notification_uuid="uuid-fb-1",
                    client=client,
                )
        self.assertTrue(ok)
        self.assertIn("fallback", detail.lower())
        self.assertEqual(len(urls_called), 2)
        self.assertIn("script.google.com", urls_called[0])
        self.assertIn("resend.com", urls_called[1])


if __name__ == "__main__":
    unittest.main()
