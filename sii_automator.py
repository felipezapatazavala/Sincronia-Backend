import asyncio
import base64
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional
from weakref import WeakKeyDictionary

from playwright.async_api import Download, Page, async_playwright

from rut_utils import limpiar_rut

DEFAULT_SII_LOGIN_URL = (
    "https://zeusr.sii.cl/AUT2000/InicioAutenticacion/IngresoRutClave.html"
    "?https://misiir.sii.cl/cgi_misii/siihome.cgi"
)
DEFAULT_SII_BHE_URL = "https://www.sii.cl/servicios_online/1039-1180.html"
DEFAULT_SII_EBOLETA_URL = "https://eboleta.sii.cl/"
DEFAULT_SII_EBOLETA_LANDING_URL = "https://www.sii.cl/servicios_online/3716-3717.html"
DEFAULT_SII_PORTAL_URL = "https://www.sii.cl"

_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _get_browser_semaphore() -> asyncio.Semaphore:
    """Limita la concurrencia de navegadores Chromium para proteger la RAM del contenedor."""
    loop = asyncio.get_running_loop()
    sem = _SEMAPHORES.get(loop)
    if sem is None:
        max_conc = max(1, int(os.getenv("MAX_CONCURRENT_BROWSERS", "1")))
        sem = asyncio.Semaphore(max_conc)
        _SEMAPHORES[loop] = sem
    return sem


@dataclass
class ResultadoEmisionSII:
    ok: bool
    estado: str
    mensaje: str
    folio: Optional[int] = None
    pdf_bytes: Optional[bytes] = None
    pdf_es_oficial_sii: bool = False
    url_final: str = ""
    codigo_verificacion: str = ""
    resumen_sii: str = ""
    botones_detectados: list[str] = field(default_factory=list)
    campos_formulario: list[dict] = field(default_factory=list)
    alertas_sii: list[str] = field(default_factory=list)
    pasos_ejecutados: list[str] = field(default_factory=list)
    screenshot_base64: Optional[str] = None


@dataclass
class ResultadoAnulacionSII:
    ok: bool
    estado: str
    mensaje: str
    folio: Optional[int] = None
    motivo: str = "error_digitacion"
    requiere_confirmacion_receptor: bool = False
    url_final: str = ""
    resumen_sii: str = ""
    botones_detectados: list[str] = field(default_factory=list)
    campos_formulario: list[dict] = field(default_factory=list)
    alertas_sii: list[str] = field(default_factory=list)
    pasos_ejecutados: list[str] = field(default_factory=list)
    screenshot_base64: Optional[str] = None


async def _detectar_captcha_o_bloqueo(page: Page) -> Optional[str]:
    """Detecta si el SII presentó un CAPTCHA o verificación anti-bot (sin intentar evadirlo)."""
    captcha_selectors = (
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha']",
        "iframe[src*='turnstile']",
        ".g-recaptcha",
        ".h-captcha",
        ".cf-turnstile",
        "img[src*='captcha' i]",
        "input[name*='captcha' i]",
    )
    for frame in [page.main_frame, *page.frames]:
        try:
            for sel in captcha_selectors:
                if await frame.locator(sel).count() > 0:
                    return "El portal del SII solicitó verificación CAPTCHA/anti-bot."
            body_txt = (await frame.inner_text("body")).lower()
            if any(
                kw in body_txt
                for kw in (
                    "no soy un robot",
                    "verificación de actividad sospechosa",
                    "ingrese el código de seguridad",
                    "validación captcha",
                )
            ):
                return "El portal del SII solicitó verificación humana (CAPTCHA)."
        except Exception:
            continue
    return None


_JS_TIENE_FORMULARIO_BHE = """() => {
    const isVisible = (el) => {
        if (!el || el.disabled || el.readOnly) return false;
        const tag = el.tagName.toLowerCase();
        if (tag === 'input') {
            const t = (el.type || 'text').toLowerCase();
            if (!['text', 'number', 'search', 'email', 'tel', ''].includes(t)) return false;
        }
        return el.offsetParent !== null || el.getBoundingClientRect().width > 0;
    };
    const bySel = Array.from(document.querySelectorAll(
        'input[name*="rut_dest" i], input[name*="rut_rec" i], input[name*="rut" i]:not([name*="emisor" i])'
    )).some(isVisible);
    if (bySel) return true;
    const rows = Array.from(document.querySelectorAll('tr, .row, .form-group, div'));
    return rows.some(row => {
        const txt = (row.innerText || '').toLowerCase();
        if (!txt || txt.length > 260) return false;
        if (!txt.includes('rut destinatario') && !txt.includes('r.u.t. destinatario')) return false;
        return Array.from(row.querySelectorAll('input')).some(isVisible);
    });
}"""

_JS_TIENE_RADIOS_RETENCION = """() => {
    const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
    if (radios.length === 0) return false;
    return radios.some(rd => {
        const txt = (rd.closest('label')?.innerText || rd.parentElement?.innerText || '').toLowerCase();
        const name = (rd.name || '').toLowerCase();
        return txt.includes('emisor') || txt.includes('receptor') || txt.includes('retiene')
            || name.includes('ret') || ['1', '2'].includes(rd.value || '');
    });
}"""

_JS_TIENE_FORMULARIO_ANULACION = """() => {
    const isVisible = (el) => {
        if (!el || el.disabled || el.readOnly) return false;
        const tag = el.tagName.toLowerCase();
        if (tag === 'input') {
            const t = (el.type || 'text').toLowerCase();
            if (!['text', 'number', 'search', ''].includes(t)) return false;
        }
        return el.offsetParent !== null || el.getBoundingClientRect().width > 0;
    };
    const byAttr = Array.from(document.querySelectorAll('input')).some(el => {
        if (!isVisible(el)) return false;
        const key = ((el.name || '') + ' ' + (el.id || '')).toLowerCase();
        return key.includes('folio') || key.includes('num_bol') || key.includes('n_bol') || key.includes('nro_bol') || key.includes('boleta');
    });
    if (byAttr) return true;
    const rows = Array.from(document.querySelectorAll('tr, .row, .form-group, div'));
    return rows.some(row => {
        const txt = (row.innerText || '').toLowerCase();
        if (!txt || txt.length > 260) return false;
        if (
            !txt.includes('folio')
            && !txt.includes('número de boleta')
            && !txt.includes('numero de boleta')
            && !txt.includes('n° de boleta')
            && !txt.includes('n° boleta')
        ) {
            return false;
        }
        return Array.from(row.querySelectorAll('input')).some(isVisible);
    });
}"""


async def _sincronizar_pagina_activa(page: Page) -> Page:
    """Si un clic en SII abrió una pestaña emergente, adopta la última pestaña abierta."""
    try:
        pages = page.context.pages
        if pages and pages[-1] is not page and not pages[-1].is_closed():
            new_page = pages[-1]
            try:
                await new_page.wait_for_load_state("domcontentloaded", timeout=8000)
            except Exception:
                pass
            return new_page
    except Exception:
        pass
    return page


async def _esperar_en_frames(
    page: Page,
    js_predicado: str,
    timeout_s: float = 10.0,
    intervalo_s: float = 0.35,
) -> tuple[bool, Page]:
    """Espera activamente hasta que `js_predicado` devuelva true en cualquier frame o pestaña."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        page = await _sincronizar_pagina_activa(page)
        for frame in [page.main_frame, *page.frames]:
            try:
                if await frame.evaluate(js_predicado):
                    return True, page
            except Exception:
                continue
        if asyncio.get_running_loop().time() >= deadline:
            return False, page
        await asyncio.sleep(intervalo_s)


async def _buscar_y_clicar_en_frames(
    page: Page,
    textos: list[str],
    excluir: Optional[list[str]] = None,
    href_substrs: Optional[list[str]] = None,
) -> bool:
    """Busca un enlace o botón visible en cualquier frame de la página y hace clic."""
    excluir = [e.lower() for e in (excluir or [])]
    textos_lower = [t.lower() for t in textos]
    hrefs_lower = [h.lower() for h in (href_substrs or [])]

    for frame in [page.main_frame, *page.frames]:
        try:
            clicked = await frame.evaluate(
                """([textos, excluir, hrefs]) => {
                    const els = Array.from(document.querySelectorAll('a, button, input[type="submit"], input[type="button"], span[role="button"]'));
                    const matchHref = (el) => {
                        if (!hrefs || hrefs.length === 0) return false;
                        const href = (el.getAttribute('href') || '').toLowerCase();
                        return hrefs.some(h => href.includes(h));
                    };
                    for (const el of els) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width === 0 && rect.height === 0) continue;
                        const txt = (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '').toLowerCase().trim();
                        if (txt.length > 95) continue;
                        if (excluir.some(e => txt.includes(e))) continue;
                        const isMatch = matchHref(el) || (txt && textos.some(t => txt.includes(t)));
                        if (!isMatch) continue;
                        if (txt.includes('emisor de boleta') && el.getAttribute('aria-expanded') === 'true') {
                            continue;
                        }
                        if (el.tagName.toLowerCase() === 'a') {
                            el.removeAttribute('target');
                        }
                        el.click();
                        return true;
                    }
                    return false;
                }""",
                [textos_lower, excluir, hrefs_lower],
            )
            if clicked:
                return True
        except Exception:
            continue
    return False


async def _autenticar_en_sii(
    page: Page,
    rut_emisor: str,
    clave: str,
    pasos: list[str],
    login_url: str,
    timeout_ms: int,
) -> tuple[bool, str]:
    cuerpo, dv = limpiar_rut(rut_emisor)
    if not cuerpo or not dv:
        raise ValueError("RUT del profesional inválido.")

    pasos.append("Navegando al portal oficial de autenticación del SII")
    await page.goto(login_url, wait_until="domcontentloaded", timeout=timeout_ms)

    captcha_msg = await _detectar_captcha_o_bloqueo(page)
    if captcha_msg:
        return False, "requiere_captcha"

    rut_sel = (
        '#rutcntr:not([type="hidden"]), '
        'input[name="rutcntr"]:not([type="hidden"]), '
        'input[name="rut"]:not([type="hidden"]), '
        '#rut:not([type="hidden"])'
    )
    await page.locator(rut_sel).first.wait_for(state="visible", timeout=min(15000, timeout_ms))

    rutcntr_loc = page.locator('#rutcntr:not([type="hidden"]), input[name="rutcntr"]:not([type="hidden"])')
    if await rutcntr_loc.count() > 0:
        await rutcntr_loc.first.fill(f"{int(cuerpo)}-{dv}")
        await rutcntr_loc.first.press("Tab")
    else:
        await page.locator('input[name="rut"]:not([type="hidden"]), #rut:not([type="hidden"])').first.fill(
            str(int(cuerpo))
        )
        dv_loc = page.locator('input[name="dv"]:not([type="hidden"]), #dv:not([type="hidden"])')
        if await dv_loc.count() > 0:
            await dv_loc.first.fill(dv)

    clave_loc = page.locator(
        '#clave:not([type="hidden"]), input[name="clave"]:not([type="hidden"]), input[type="password"]'
    ).first
    await clave_loc.fill(clave)
    pasos.append("Credenciales enviadas al formulario de acceso SII")

    btn = page.locator('#bt_ingresar, button[type="submit"], input[type="submit"]').first
    try:
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout_ms):
            await btn.click()
    except Exception:
        # Algunos portales realizan redirección vía JS después del clic.
        await page.wait_for_timeout(1200)

    await page.wait_for_timeout(800)

    captcha_post = await _detectar_captcha_o_bloqueo(page)
    if captcha_post:
        return False, "requiere_captcha"

    body_txt = (await page.inner_text("body")).lower()
    if any(
        err in body_txt
        for err in (
            "clave incorrecta",
            "rut o clave no",
            "error de autenticaci",
            "clave tributaria no",
            "usuario no autenticado",
            "clave bloqueada",
        )
    ):
        return False, "error_autenticacion"

    pasos.append(f"Sesión SII iniciada (URL actual: {page.url})")
    return True, "ok"


async def _seleccionar_empresa_representada(
    page: Page,
    rut_empresa: str,
    razon_social: str,
    pasos: list[str],
) -> Page:
    """Si SII presenta selector de empresa / representado para operar con RUT empresa, elige el target."""
    cuerpo, dv = limpiar_rut(rut_empresa)
    if not cuerpo or not dv:
        return page

    cuerpo_clean = str(int(cuerpo))
    variantes = [f"{cuerpo_clean}-{dv.lower()}", f"{cuerpo_clean}{dv.lower()}", cuerpo_clean]
    razon_norm = (razon_social or "").strip().lower()

    for _ in range(2):
        page = await _sincronizar_pagina_activa(page)
        for frame in [page.main_frame, *page.frames]:
            try:
                seleccionada = await frame.evaluate(
                    """([variantes, razon]) => {
                        const norm = (s) => (s || '').toLowerCase().replace(/\\./g, '').trim();
                        const bodyTxt = norm(document.body?.innerText || '');
                        const matchTexto = (raw) => {
                            const t = norm(raw);
                            if (!t) return false;
                            if (variantes.some(v => t.includes(v))) return true;
                            if (razon && razon.length >= 4 && t.includes(norm(razon))) return true;
                            return false;
                        };

                        // 1) Dropdown (<select>) de contribuyente / empresa
                        for (const sel of document.querySelectorAll('select')) {
                            for (const opt of sel.options) {
                                if (!opt.value && opt.index === 0) continue;
                                if (matchTexto(opt.text) || matchTexto(opt.value)) {
                                    sel.value = opt.value;
                                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                                    return 'select';
                                }
                            }
                        }

                        // 2) Selector explícito (radios, botones o filas) cuando SII pregunta empresa
                        const pareceSelectorEmpresa = (
                            bodyTxt.includes('seleccion')
                            || bodyTxt.includes('empresa')
                            || bodyTxt.includes('represent')
                            || bodyTxt.includes('contribuyente')
                        );
                        if (!pareceSelectorEmpresa) return '';

                        for (const rd of document.querySelectorAll('input[type="radio"]')) {
                            const lbl = rd.closest('label')?.innerText || rd.closest('tr, li, div')?.innerText || rd.value || '';
                            if (matchTexto(lbl) || matchTexto(rd.value)) {
                                rd.checked = true;
                                rd.click();
                                rd.dispatchEvent(new Event('change', { bubbles: true }));
                                return 'radio';
                            }
                        }

                        for (const el of document.querySelectorAll('a, button, [role="button"], li, tr')) {
                            const rect = el.getBoundingClientRect();
                            if (rect.width === 0 && rect.height === 0) continue;
                            const txt = el.innerText || el.value || '';
                            if (txt.length > 160) continue;
                            if (matchTexto(txt)) {
                                el.click();
                                return 'click';
                            }
                        }
                        return '';
                    }""",
                    [variantes, razon_norm],
                )
                if seleccionada:
                    pasos.append(f"Empresa representada seleccionada en SII ({cuerpo_clean}-{dv})")
                    if seleccionada in ("select", "radio"):
                        await _buscar_y_clicar_en_frames(
                            page,
                            ["continuar", "aceptar", "seleccionar", "ingresar", "confirmar"],
                        )
                    await page.wait_for_timeout(900)
                    return await _sincronizar_pagina_activa(page)
            except Exception:
                continue
        await page.wait_for_timeout(350)
    return page


async def _abrir_portada_bhe_si_necesario(
    page: Page,
    pasos: list[str],
    bhe_url: str,
    portal_url: str,
    timeout_ms: int,
) -> Page:
    """Abre el portal de Boletas de Honorarios (con respaldo desde portada SII si el acceso directo falla)."""
    await page.goto(bhe_url, wait_until="domcontentloaded", timeout=timeout_ms)
    await page.wait_for_timeout(800)

    body_txt = (await page.inner_text("body")).lower()
    url_actual = page.url.lower()
    necesita_portada = (
        "no se encontró" in body_txt
        or "página no encontrada" in body_txt
        or "the requested url was rejected" in body_txt
        or (
            "por contribuyente" not in body_txt
            and "emitir boleta" not in body_txt
            and "anular boleta" not in body_txt
            and "anulaci" not in body_txt
            and "pe_ing_bhe" not in body_txt
            and "1039-1180" not in url_actual
            and "bhe" not in url_actual
        )
    )
    if necesita_portada:
        pasos.append("Acceso directo no disponible; navegando desde portada oficial SII")
        await page.goto(portal_url, wait_until="domcontentloaded", timeout=timeout_ms)
        encontro_serv, page = await _esperar_en_frames(
            page,
            "() => (document.body?.innerText || '').toLowerCase().includes('servicios online') || (document.body?.innerText || '').toLowerCase().includes('boletas de honorarios')",
            timeout_s=8.0,
        )
        if encontro_serv:
            if await _buscar_y_clicar_en_frames(page, ["servicios online"]):
                await page.wait_for_timeout(700)
            await _esperar_en_frames(
                page,
                "() => (document.body?.innerText || '').toLowerCase().includes('boletas de honorarios') || (document.body?.innerText || '').toLowerCase().includes('boleta de honorarios')",
                timeout_s=8.0,
            )
            await _buscar_y_clicar_en_frames(page, ["boletas de honorarios", "boleta de honorarios"])
            await page.wait_for_load_state("domcontentloaded")
            await page.wait_for_timeout(800)
    return page


async def _navegar_a_emision_bhe(
    page: Page,
    pasos: list[str],
    bhe_url: str,
    portal_url: str,
    timeout_ms: int,
    rut_emisor: str = "",
    razon_social_emisor: str = "",
) -> Page:
    """Navega desde la sesión autenticada hasta el formulario de Emisión por Contribuyente."""
    page = await _abrir_portada_bhe_si_necesario(page, pasos, bhe_url, portal_url, timeout_ms)
    if rut_emisor:
        page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)

    deadline = asyncio.get_running_loop().time() + min(18.0, timeout_ms / 1000.0)
    while asyncio.get_running_loop().time() < deadline:
        page = await _sincronizar_pagina_activa(page)

        hay_form, page = await _esperar_en_frames(page, _JS_TIENE_FORMULARIO_BHE, timeout_s=0.4)
        if hay_form:
            return page
        hay_radios, page = await _esperar_en_frames(page, _JS_TIENE_RADIOS_RETENCION, timeout_s=0.4)
        if hay_radios:
            return page

        if rut_emisor:
            page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)

        if await _buscar_y_clicar_en_frames(page, ["por contribuyente"], href_substrs=["pe_ing_bhe"]):
            pasos.append("Clic en 'Por contribuyente'")
            ok_dest, page = await _esperar_en_frames(
                page,
                f"() => ({_JS_TIENE_RADIOS_RETENCION})() || ({_JS_TIENE_FORMULARIO_BHE})()",
                timeout_s=min(14.0, timeout_ms / 1000.0),
            )
            if ok_dest:
                return page
            continue

        if await _buscar_y_clicar_en_frames(page, ["emitir boleta de honorarios", "emitir boleta"], excluir=["emisor"]):
            pasos.append("Clic en 'Emitir boleta de honorarios'")
            await _esperar_en_frames(
                page,
                "() => (document.body?.innerText || '').toLowerCase().includes('por contribuyente') || Boolean(document.querySelector(\"a[href*='pe_ing_bhe' i]\"))",
                timeout_s=4.5,
            )
            continue

        if await _buscar_y_clicar_en_frames(page, ["emisor de boleta"]):
            pasos.append("Expandiendo menú 'Emisor de boleta'")
            await page.wait_for_timeout(600)
            continue

        await page.wait_for_timeout(450)

    return page


async def _navegar_a_anulacion_bhe(
    page: Page,
    pasos: list[str],
    bhe_url: str,
    portal_url: str,
    timeout_ms: int,
    rut_emisor: str = "",
    razon_social_emisor: str = "",
) -> Page:
    """Navega desde la sesión autenticada hasta el formulario de Anulación de Boletas Emitidas."""
    page = await _abrir_portada_bhe_si_necesario(page, pasos, bhe_url, portal_url, timeout_ms)
    if rut_emisor:
        page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)

    deadline = asyncio.get_running_loop().time() + min(18.0, timeout_ms / 1000.0)
    while asyncio.get_running_loop().time() < deadline:
        page = await _sincronizar_pagina_activa(page)

        hay_form, page = await _esperar_en_frames(page, _JS_TIENE_FORMULARIO_ANULACION, timeout_s=0.4)
        if hay_form:
            return page

        if await _buscar_y_clicar_en_frames(
            page,
            ["anular boletas emitidas", "anular boleta emitida", "anular boleta", "anular por contribuyente"],
            excluir=["anulación y observación", "anulacion y observacion", "observaci", "manual", "ayuda", "emisor"],
            href_substrs=["anula"],
        ):
            pasos.append("Clic en 'Anular boletas emitidas'")
            ok_dest, page = await _esperar_en_frames(
                page,
                _JS_TIENE_FORMULARIO_ANULACION,
                timeout_s=min(14.0, timeout_ms / 1000.0),
            )
            if ok_dest:
                return page
            continue

        if await _buscar_y_clicar_en_frames(
            page,
            ["anulación y observación", "anulacion y observacion", "anulación de boletas", "anulacion de boletas"],
        ):
            pasos.append("Expandiendo menú 'Anulación y observación de boletas'")
            await _esperar_en_frames(
                page,
                "() => (document.body?.innerText || '').toLowerCase().includes('anular boleta') || Boolean(document.querySelector(\"a[href*='anula' i]\"))",
                timeout_s=4.5,
            )
            continue

        if await _buscar_y_clicar_en_frames(page, ["emisor de boleta"]):
            pasos.append("Expandiendo menú 'Emisor de boleta'")
            await page.wait_for_timeout(600)
            continue

        await page.wait_for_timeout(450)

    return page


async def _seleccionar_retencion(
    page: Page,
    tipo_retencion: Literal["emisor", "receptor", "sin_retencion"],
    pasos: list[str],
    timeout_ms: int = 15000,
) -> tuple[Page, bool]:
    """Selecciona quién retiene el PPM (o Sociedad sin retención) en el paso inicial BHE.

    Retorna `(page, ok)`. Si SII presenta selección de emisor/receptor pero no existe
    opción compatible con `sin_retencion`, retorna `ok=False` para evitar aplicar 15,25% erróneamente.
    """
    ya_en_form, page = await _esperar_en_frames(page, _JS_TIENE_FORMULARIO_BHE, timeout_s=0.5)
    if ya_en_form:
        return page, True

    hay_radios, page = await _esperar_en_frames(
        page,
        f"() => ({_JS_TIENE_RADIOS_RETENCION})() || ({_JS_TIENE_FORMULARIO_BHE})()",
        timeout_s=8.0,
    )
    if not hay_radios:
        return page, True

    ya_en_form, page = await _esperar_en_frames(page, _JS_TIENE_FORMULARIO_BHE, timeout_s=0.3)
    if ya_en_form:
        return page, True

    if tipo_retencion == "sin_retencion":
        target_keywords = ["sin retenci", "no retiene", "no aplica retenci", "sociedad de profesionales"]
        preferred_value = "__none__"
    elif tipo_retencion == "emisor":
        target_keywords = ["emisor", "contribuyente emisor"]
        preferred_value = "2"
    else:
        target_keywords = ["receptor", "tercero"]
        preferred_value = "1"

    for frame in [page.main_frame, *page.frames]:
        try:
            marcado = await frame.evaluate(
                """([keywords, prefVal]) => {
                    const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
                    if (radios.length === 0) return false;
                    for (const rd of radios) {
                        const labelTxt = (rd.closest('label')?.innerText || rd.parentElement?.innerText || '').toLowerCase();
                        if (keywords.some(k => labelTxt.includes(k)) || rd.value === prefVal) {
                            rd.checked = true;
                            rd.click();
                            rd.dispatchEvent(new Event('change', { bubbles: true }));
                            return true;
                        }
                    }
                    return false;
                }""",
                [target_keywords, preferred_value],
            )
            if marcado:
                desc_map = {
                    "emisor": "contribuyente emisor retiene PPM",
                    "receptor": "receptor retiene PPM",
                    "sin_retencion": "Sociedad sin retención (0%)",
                }
                pasos.append(f"Régimen seleccionado: {desc_map.get(tipo_retencion, tipo_retencion)}")
                await _buscar_y_clicar_en_frames(page, ["continuar", "aceptar", "siguiente"])
                _, page = await _esperar_en_frames(
                    page,
                    _JS_TIENE_FORMULARIO_BHE,
                    timeout_s=min(15.0, timeout_ms / 1000.0),
                )
                return page, True
        except Exception:
            continue

    if tipo_retencion == "sin_retencion":
        pasos.append("SII solicitó régimen de retención y no ofreció opción 'Sin retención' para este RUT")
        return page, False
    return page, True


async def _rellenar_formulario_bhe(
    page: Page,
    rut_receptor: str,
    nombre_receptor: str,
    direccion_receptor: str,
    region_receptor: str,
    comuna_receptor: str,
    monto_bruto: int,
    glosa: str,
    pasos: list[str],
) -> bool:
    """Completa el formulario BHE del SII (incluyendo Región/Comuna y Prestación 1)."""
    cuerpo_rec, dv_rec = limpiar_rut(rut_receptor)
    cuerpo_str = str(int(cuerpo_rec))
    dir_final = direccion_receptor.strip() or "Santiago"
    reg_target = region_receptor.strip() or "METROPOLITANA"
    com_target = comuna_receptor.strip() or "SANTIAGO"

    for frame in [page.main_frame, *page.frames]:
        try:
            ok = await frame.evaluate(
                """([cuerpo, dv, nombre, direccion, monto, glosa]) => {
                    const setVal = (el, val) => {
                        if (!el || val === undefined || val === null || val === '') return false;
                        el.focus();
                        el.value = String(val);
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        el.dispatchEvent(new Event('blur', { bubbles: true }));
                        return true;
                    };

                    const isTextLike = (el) => {
                        if (!el) return false;
                        const tag = el.tagName.toLowerCase();
                        if (tag === 'textarea') return true;
                        if (tag !== 'input') return false;
                        const t = (el.type || 'text').toLowerCase();
                        return ['text', 'number', 'search', 'email', 'tel', ''].includes(t);
                    };

                    const isVisible = (el) =>
                        isTextLike(el) && !el.disabled && !el.readOnly &&
                        (el.offsetParent !== null || el.getBoundingClientRect().width > 0);

                    const pickVisible = (selector) => {
                        const els = Array.from(document.querySelectorAll(selector)).filter(isVisible);
                        return els[0] || null;
                    };

                    const pickByRowLabel = (keywords) => {
                        const rows = Array.from(document.querySelectorAll('tr, .row, .form-group, div'));
                        for (const row of rows) {
                            const txt = (row.innerText || '').toLowerCase();
                            if (!txt || txt.length > 260) continue;
                            if (!keywords.some(k => txt.includes(k))) continue;
                            const inputs = Array.from(row.querySelectorAll('input, textarea')).filter(isVisible);
                            if (inputs.length === 1) return inputs[0];
                            if (inputs.length > 1) {
                                // En filas con Prestación 1 + Valor 1, el primer input suele ser la glosa.
                                return inputs[0];
                            }
                        }
                        return null;
                    };

                    const rutIn = pickVisible(
                        'input[name*="rut_dest" i], input[name*="rut_rec" i], input[name*="rut" i]:not([name*="emisor" i])'
                    ) || pickByRowLabel(['rut destinatario', 'r.u.t. destinatario']);
                    if (!rutIn) return false;

                    const dvIn = pickVisible(
                        'input[name*="dv_dest" i], input[name*="dv_rec" i], input[name*="dv" i]:not([name*="emisor" i])'
                    );
                    if (dvIn) {
                        setVal(rutIn, cuerpo);
                        setVal(dvIn, dv);
                    } else {
                        setVal(rutIn, `${cuerpo}-${dv}`);
                    }

                    const nombreIn = pickVisible(
                        'input[name*="nombre" i]:not([name*="emisor" i]), input[name*="razon" i]'
                    ) || pickByRowLabel(['nombres destinatario', 'nombre destinatario', 'señor(es)']);
                    if (nombreIn && !nombreIn.value.trim() && nombre) {
                        setVal(nombreIn, nombre);
                    }

                    const dirIn = pickVisible(
                        'input[name*="domic_dest" i], input[name*="direc_dest" i], input[name*="domic" i]:not([name*="emisor" i]), input[name*="direc" i]:not([name*="emisor" i])'
                    ) || pickByRowLabel(['domicilio destinatario']);
                    if (dirIn && !dirIn.value.trim() && direccion) {
                        setVal(dirIn, direccion);
                    }

                    const glosaIn = pickVisible(
                        'textarea, input[name*="prest" i], input[name*="glosa" i], input[name*="detalle" i], input[name*="desc" i]:not([name*="act" i])'
                    ) || pickByRowLabel(['prestación 1', 'prestacion 1']);
                    if (glosaIn) {
                        setVal(glosaIn, glosa);
                    }

                    const montoIn = pickVisible(
                        'input[name*="valor" i], input[name*="monto" i], input[name*="honorario" i]'
                    );
                    if (montoIn) {
                        setVal(montoIn, String(monto));
                    }
                    return true;
                }""",
                [cuerpo_str, dv_rec, nombre_receptor.strip(), dir_final, monto_bruto, glosa.strip()],
            )
            if not ok:
                continue

            # Seleccionar Región (si existe dropdown) y luego esperar para que SII cargue Comuna
            reg_selected = await frame.evaluate(
                """(target) => {
                    const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase();
                    const t = norm(target);
                    const selects = Array.from(document.querySelectorAll('select'));
                    const sel = selects.find(s => {
                        const n = (s.name + ' ' + s.id).toLowerCase();
                        const firstOpt = norm(s.options[0]?.text || '');
                        return n.includes('reg') || firstOpt.includes('region');
                    });
                    if (!sel || sel.options.length <= 1) return false;
                    const opt = Array.from(sel.options).find(o => o.value && norm(o.text).includes(t))
                        || Array.from(sel.options).find(o => o.value && !norm(o.text).includes('seleccione'));
                    if (!opt) return false;
                    sel.value = opt.value;
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                    return true;
                }""",
                reg_target,
            )
            if reg_selected:
                await page.wait_for_timeout(500)

            await frame.evaluate(
                """(target) => {
                    const norm = s => (s || '').normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase();
                    const t = norm(target);
                    const selects = Array.from(document.querySelectorAll('select'));
                    const sel = selects.find(s => {
                        const n = (s.name + ' ' + s.id).toLowerCase();
                        const firstOpt = norm(s.options[0]?.text || '');
                        return (n.includes('comuna') || firstOpt.includes('comuna'))
                            && !n.includes('emisor');
                    });
                    if (!sel || sel.options.length <= 1) return false;
                    const opt = Array.from(sel.options).find(o => o.value && norm(o.text).includes(t))
                        || Array.from(sel.options).find(o => o.value && !norm(o.text).includes('seleccione'));
                    if (!opt) return false;
                    sel.value = opt.value;
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                    return true;
                }""",
                com_target,
            )

            pasos.append("Datos del receptor, domicilio, prestación y monto bruto completados en formulario SII")
            return True
        except Exception:
            continue
    return False


async def _inspeccionar_vista_sii(page: Page) -> tuple[str, list[str], list[dict]]:
    """Extrae texto visible, botones y metadatos de campos (sin claves) para diagnóstico."""
    textos: list[str] = []
    botones: list[str] = []
    campos: list[dict] = []
    for frame in [page.main_frame, *page.frames]:
        try:
            info = await frame.evaluate(
                """() => {
                    const bodyTxt = (document.body?.innerText || '').trim();
                    const btns = Array.from(document.querySelectorAll('a, button, input[type="submit"], input[type="button"]'))
                        .filter(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 0 || r.height > 0;
                        })
                        .map(el => (el.innerText || el.value || '').trim())
                        .filter(t => t && t.length <= 60);
                    const fields = Array.from(document.querySelectorAll('input, textarea, select'))
                        .filter(el => el.type !== 'hidden' && el.type !== 'password')
                        .map(el => ({
                            tag: el.tagName.toLowerCase(),
                            type: el.type || '',
                            name: el.name || '',
                            id: el.id || '',
                            filled: Boolean((el.value || '').trim()),
                            options: el.tagName.toLowerCase() === 'select' ? el.options.length : undefined,
                        }));
                    return { bodyTxt, btns, fields };
                }"""
            )
            if info.get("bodyTxt"):
                textos.append(info["bodyTxt"])
            for b in info.get("btns", []):
                if b not in botones:
                    botones.append(b)
            campos.extend(info.get("fields", []))
        except Exception:
            continue
    resumen = "\n---\n".join(textos)
    if len(resumen) > 2500:
        resumen = resumen[:2500] + "\n...[truncado]"
    return resumen, botones[:25], campos[:40]


def _guardar_preview_local_si_corresponde(png_bytes: bytes) -> None:
    """Guarda vista previa solo en entorno local para inspección visual del usuario."""
    if os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RENDER"):
        return
    if os.getenv("SII_SAVE_PREVIEW_LOCAL", "true").strip().lower() != "true":
        return
    try:
        Path("/tmp/sincronia_borrador_sii.png").write_bytes(png_bytes)
    except Exception:
        pass


async def _extraer_folio_y_verificacion(page: Page) -> tuple[Optional[int], str]:
    folio: Optional[int] = None
    codigo_verificacion = ""
    for frame in [page.main_frame, *page.frames]:
        try:
            txt = await frame.inner_text("body")
            if folio is None:
                m = re.search(
                    r"(?:boleta(?:\s+de\s+honorarios)?(?:\s+electr[oó]nica)?\s*n[°º\s]*|folio\s*n[°º\s:]*)(\d{1,8})",
                    txt,
                    re.IGNORECASE,
                )
                if m:
                    folio = int(m.group(1))
            if not codigo_verificacion:
                m_cod = re.search(
                    r"c[oó]digo\s+(?:de\s+)?(?:barra|verificaci[oó]n)[\s:]*([A-Z0-9\-]{6,40})",
                    txt,
                    re.IGNORECASE,
                )
                if m_cod:
                    codigo_verificacion = m_cod.group(1)
        except Exception:
            continue
    return folio, codigo_verificacion


async def _fetch_pdf_via_page(page: Page, url: str) -> Optional[bytes]:
    """Obtiene los bytes PDF usando las cookies de sesión del navegador si la URL entrega %PDF-."""
    if not url or url == "about:blank":
        return None
    try:
        data_list = await page.evaluate(
            """async (targetUrl) => {
                const resp = await fetch(targetUrl, { credentials: 'include' });
                if (!resp.ok) return null;
                const ct = (resp.headers.get('content-type') || '').toLowerCase();
                const buf = await resp.arrayBuffer();
                const bytes = new Uint8Array(buf);
                const isPdfMagic = bytes.length >= 4 && bytes[0] === 0x25 && bytes[1] === 0x50 && bytes[2] === 0x44 && bytes[3] === 0x46;
                if (!ct.includes('pdf') && !isPdfMagic) return null;
                return Array.from(bytes);
            }""",
            url,
        )
        if data_list:
            raw = bytes(data_list)
            if raw.startswith(b"%PDF"):
                return raw
    except Exception:
        pass
    return None


async def _capturar_pdf_oficial(page: Page, pasos: list[str]) -> tuple[bytes, bool]:
    """Intenta descargar el PDF oficial desde 'Ver boleta'; si el SII entrega vista HTML, la imprime a PDF."""
    context = page.context
    downloads: list[Download] = []
    popups: list[Page] = []
    pdf_responses: list[bytes] = []
    pending_tasks: list[asyncio.Task] = []

    def on_download(d: Download) -> None:
        downloads.append(d)

    def on_page(p: Page) -> None:
        popups.append(p)

    async def read_pdf_response(resp) -> None:
        try:
            ct = (resp.headers.get("content-type") or "").lower()
            if "application/pdf" in ct:
                body = await resp.body()
                if body.startswith(b"%PDF"):
                    pdf_responses.append(body)
        except Exception:
            pass

    def on_response(resp) -> None:
        pending_tasks.append(asyncio.create_task(read_pdf_response(resp)))

    page.on("download", on_download)
    context.on("page", on_page)
    context.on("response", on_response)

    try:
        clicked_ver = await _buscar_y_clicar_en_frames(
            page,
            ["ver boleta", "descargar pdf", "formato pdf", "ver en pdf", "descargar", "ver comprobante"],
            excluir=["emitir", "anular"],
        )
        if clicked_ver:
            pasos.append("Abriendo vista oficial 'Ver boleta'")
            await page.wait_for_timeout(1000)
            if popups:
                try:
                    await popups[0].wait_for_load_state("domcontentloaded", timeout=10000)
                    await popups[0].wait_for_timeout(400)
                except Exception:
                    pass
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)

            if downloads:
                try:
                    dl_path = await downloads[0].path()
                    if dl_path and Path(dl_path).exists():
                        raw = Path(dl_path).read_bytes()
                        if raw.startswith(b"%PDF"):
                            pasos.append(f"PDF oficial descargado desde SII ({len(raw)} bytes)")
                            return raw, True
                except Exception:
                    pass
                raw_dl = await _fetch_pdf_via_page(page, downloads[0].url)
                if raw_dl:
                    pasos.append(f"PDF oficial descargado vía sesión SII ({len(raw_dl)} bytes)")
                    return raw_dl, True

            if pdf_responses:
                raw = pdf_responses[0]
                pasos.append(f"PDF oficial capturado desde respuesta SII ({len(raw)} bytes)")
                return raw, True

            if popups:
                raw_popup = await _fetch_pdf_via_page(page, popups[0].url)
                if raw_popup:
                    pasos.append(f"PDF oficial obtenido desde ventana 'Ver boleta' ({len(raw_popup)} bytes)")
                    return raw_popup, True

            for frame in [page.main_frame, *page.frames]:
                try:
                    hrefs = await frame.evaluate(
                        """() => {
                            const anchors = Array.from(document.querySelectorAll('a[href]'));
                            return anchors
                                .filter(a => {
                                    const txt = (a.innerText || '').toLowerCase();
                                    const href = (a.getAttribute('href') || '').toLowerCase();
                                    return a.hasAttribute('download')
                                        || href.includes('pdf')
                                        || txt.includes('ver boleta')
                                        || txt.includes('descargar')
                                        || txt.includes('ver comprobante');
                                })
                                .map(a => a.href)
                                .filter(Boolean);
                        }"""
                    )
                    for candidate_url in hrefs:
                        raw_href = await _fetch_pdf_via_page(page, candidate_url)
                        if raw_href:
                            pasos.append(f"PDF oficial obtenido vía enlace directo ({len(raw_href)} bytes)")
                            return raw_href, True
                except Exception:
                    continue

            target_page = popups[0] if popups else page
            pdf_bytes = await target_page.pdf(format="Letter", print_background=True)
            pasos.append(f"PDF generado desde vista oficial 'Ver boleta' ({len(pdf_bytes)} bytes)")
            return pdf_bytes, True

        pdf_bytes = await page.pdf(format="Letter", print_background=True)
        pasos.append(f"PDF generado desde comprobante SII ({len(pdf_bytes)} bytes)")
        return pdf_bytes, False
    finally:
        try:
            page.remove_listener("download", on_download)
            context.remove_listener("page", on_page)
            context.remove_listener("response", on_response)
        except Exception:
            pass


def _log_sii_stage(stage: str, t_start: float, extra: str = "") -> None:
    """Registra etapas de automatización SII sin exponer RUTs, claves ni datos personales."""
    elapsed_ms = int((time.monotonic() - t_start) * 1000)
    suffix = f" {extra}" if extra else ""
    print(f"[BHE_SII] stage={stage} elapsed_ms={elapsed_ms}{suffix}", flush=True)


async def _cerrar_recurso_seguro(coro, timeout_sec: float = 5.0) -> None:
    """Cierra context/browser/playwright con timeout acotado para no colgar ni filtrar procesos."""
    try:
        await asyncio.wait_for(coro, timeout=timeout_sec)
    except BaseException as exc:
        if isinstance(exc, asyncio.CancelledError):
            return


async def _ejecutar_con_sesion_sii(
    rut_emisor: str,
    clave_tributaria: str,
    pasos: list[str],
    sii_login_url: Optional[str],
    incluir_screenshot: bool,
    resultado_error_fn,
    operacion_fn,
    rut_login: str = "",
    razon_social_emisor: str = "",
):
    """Abre navegador Chromium autenticado en el SII bajo el semáforo global y ejecuta `operacion_fn`."""
    login_url = (sii_login_url or os.getenv("SII_LOGIN_URL") or DEFAULT_SII_LOGIN_URL).strip()
    timeout_ms = max(10, int(os.getenv("SII_TIMEOUT_SECONDS", "45"))) * 1000
    driver_timeout = max(0.05, float(os.getenv("SII_DRIVER_TIMEOUT_SECONDS", "25")))
    launch_timeout = max(0.05, float(os.getenv("SII_BROWSER_LAUNCH_TIMEOUT_SECONDS", "30")))
    queue_timeout = max(0.05, float(os.getenv("SII_QUEUE_WAIT_TIMEOUT_SECONDS", "90")))
    total_budget = max(0.1, float(os.getenv("SII_SESSION_BUDGET_SECONDS", str((timeout_ms / 1000.0) * 2.5 + 35.0))))
    rut_auth = (rut_login or "").strip() or rut_emisor

    t_start = time.monotonic()
    _log_sii_stage("semaphore_wait", t_start)
    semaphore = _get_browser_semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=queue_timeout)
    except asyncio.TimeoutError:
        _log_sii_stage("semaphore_timeout", t_start)
        return resultado_error_fn(
            "servidor_ocupado",
            "El servicio SII está procesando otras emisiones en este momento. Reintenta en unos segundos.",
            "",
            [],
            None,
        )

    _log_sii_stage("semaphore_acquired", t_start)
    browser = None
    context = None
    page = None
    playwright_cm = None
    playwright_entered = False

    try:
        _log_sii_stage("playwright_enter", t_start)
        playwright_cm = async_playwright()
        try:
            p = await asyncio.wait_for(playwright_cm.__aenter__(), timeout=driver_timeout)
            playwright_entered = True
        except asyncio.TimeoutError:
            _log_sii_stage("playwright_enter_timeout", t_start)
            return resultado_error_fn(
                "error_navegador",
                "El motor de navegación SII demoró demasiado al iniciar. Reintenta nuevamente.",
                "",
                [],
                None,
            )

        _log_sii_stage("chromium_launch", t_start)
        try:
            browser = await asyncio.wait_for(
                p.chromium.launch(
                    headless=True,
                    timeout=int(launch_timeout * 1000),
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-extensions",
                        "--no-first-run",
                    ],
                ),
                timeout=launch_timeout + 5.0,
            )
        except asyncio.TimeoutError:
            _log_sii_stage("chromium_launch_timeout", t_start)
            return resultado_error_fn(
                "error_navegador",
                "El navegador seguro SII superó el tiempo límite al iniciar. Reintenta nuevamente.",
                "",
                [],
                None,
            )

        _log_sii_stage("chromium_launched", t_start)
        context = await browser.new_context(
            locale="es-CL",
            timezone_id="America/Santiago",
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            accept_downloads=True,
        )
        page = await context.new_page()
        alertas_sii: list[str] = []

        async def on_dialog(dialog) -> None:
            alertas_sii.append(dialog.message)
            try:
                await dialog.accept()
            except Exception:
                pass

        page.on("dialog", on_dialog)

        try:
            async def _correr_sesion():
                nonlocal page
                _log_sii_stage("sii_auth_start", t_start)
                autenticado, auth_estado = await _autenticar_en_sii(
                    page=page,
                    rut_emisor=rut_auth,
                    clave=clave_tributaria,
                    pasos=pasos,
                    login_url=login_url,
                    timeout_ms=timeout_ms,
                )
                _log_sii_stage("sii_auth_done", t_start, extra=f"ok={autenticado} estado={auth_estado}")
                if autenticado:
                    page = await _seleccionar_empresa_representada(
                        page=page,
                        rut_empresa=rut_emisor,
                        razon_social=razon_social_emisor,
                        pasos=pasos,
                    )
                if not autenticado:
                    if auth_estado == "requiere_captcha":
                        return resultado_error_fn(
                            "requiere_captcha",
                            "El SII solicitó verificación humana (CAPTCHA). Intenta nuevamente más tarde.",
                            page.url,
                            alertas_sii,
                            None,
                        )
                    return resultado_error_fn(
                        "error_autenticacion",
                        "RUT o Clave Tributaria rechazados por el SII.",
                        page.url,
                        alertas_sii,
                        None,
                    )

                res = await operacion_fn(page, alertas_sii, timeout_ms)
                _log_sii_stage("sii_operacion_done", t_start, extra=f"ok={getattr(res, 'ok', False)} estado={getattr(res, 'estado', '')}")
                return res

            return await asyncio.wait_for(_correr_sesion(), timeout=total_budget)
        except asyncio.TimeoutError:
            _log_sii_stage("sii_session_timeout", t_start)
            url_err = ""
            captura_err = None
            try:
                if page:
                    url_err = page.url
                    if incluir_screenshot and "IngresoRutClave" not in url_err and "autent" not in url_err.lower():
                        captura_err = base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
            except Exception:
                pass
            return resultado_error_fn(
                "error_automatizacion",
                "El portal del SII tardó demasiado en responder (tiempo límite excedido). Reintenta en unos segundos.",
                url_err,
                alertas_sii,
                captura_err,
            )
        except asyncio.CancelledError:
            _log_sii_stage("cancelled", t_start)
            raise
        except Exception as inner_err:
            _log_sii_stage("inner_error", t_start, extra=f"type={type(inner_err).__name__}")
            captura_err = None
            url_err = ""
            try:
                if page:
                    url_err = page.url
                    # Nunca capturar pantalla si estamos en la pantalla de login con posible clave visible.
                    if incluir_screenshot and "IngresoRutClave" not in url_err and "autent" not in url_err.lower():
                        captura_err = base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
            except Exception:
                pass
            return resultado_error_fn(
                "error_automatizacion",
                f"{type(inner_err).__name__}: {inner_err}",
                url_err,
                alertas_sii,
                captura_err,
            )
    except asyncio.CancelledError:
        _log_sii_stage("outer_cancelled", t_start)
        raise
    except Exception as outer_err:
        _log_sii_stage("outer_error", t_start, extra=f"type={type(outer_err).__name__}")
        return resultado_error_fn(
            "error_navegador",
            f"{type(outer_err).__name__}: {outer_err}",
            "",
            [],
            None,
        )
    finally:
        if context is not None:
            await _cerrar_recurso_seguro(context.close())
        if browser is not None:
            await _cerrar_recurso_seguro(browser.close())
        if playwright_entered and playwright_cm is not None:
            await _cerrar_recurso_seguro(playwright_cm.__aexit__(None, None, None))
        semaphore.release()
        _log_sii_stage("cleanup_done", t_start)


async def _rellenar_folio_y_motivo_anulacion(
    page: Page,
    folio: int,
    motivo: Literal["error_digitacion", "no_pago", "no_prestacion"],
    pasos: list[str],
) -> tuple[bool, bool]:
    """Completa folio y motivo (si los campos están en pantalla). Devuelve (folio_ingresado, motivo_marcado)."""
    motivo_cfg = {
        "error_digitacion": {"incluir": ["digitaci", "error en los datos", "error"], "excluir": [], "pref": "3"},
        "no_pago": {"incluir": ["pago", "no se efectuó el pago", "no se efectuo el pago"], "excluir": ["prestaci"], "pref": "1"},
        "no_prestacion": {"incluir": ["prestaci", "servicio"], "excluir": ["pago"], "pref": "2"},
    }[motivo]

    folio_ok = False
    motivo_ok = False

    for frame in [page.main_frame, *page.frames]:
        try:
            res = await frame.evaluate(
                """([folioStr, incluir, excluir, prefVal]) => {
                    const isVisible = (el) => {
                        if (!el || el.disabled || el.readOnly) return false;
                        return el.offsetParent !== null || el.getBoundingClientRect().width > 0;
                    };
                    const setVal = (el, val) => {
                        el.focus();
                        el.value = val;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        el.dispatchEvent(new Event('blur', { bubbles: true }));
                    };

                    let folioFound = false;
                    let folioIn = Array.from(document.querySelectorAll(
                        'input[name*="folio" i], input[id*="folio" i], input[name*="num_bol" i], input[name*="n_bol" i], input[name*="nro_bol" i], input[name*="boleta" i]'
                    )).find(el => isVisible(el) && ['text', 'number', 'search', ''].includes((el.type || 'text').toLowerCase()));

                    if (!folioIn) {
                        const rows = Array.from(document.querySelectorAll('tr, .row, .form-group, div'));
                        for (const row of rows) {
                            const txt = (row.innerText || '').toLowerCase();
                            if (!txt || txt.length > 260) continue;
                            if (txt.includes('folio') || txt.includes('número de boleta') || txt.includes('numero de boleta') || txt.includes('n° boleta') || txt.includes('n° de boleta')) {
                                folioIn = Array.from(row.querySelectorAll('input')).find(el => isVisible(el) && ['text', 'number', 'search', ''].includes((el.type || 'text').toLowerCase()));
                                if (folioIn) break;
                            }
                        }
                    }

                    if (folioIn) {
                        setVal(folioIn, folioStr);
                        folioFound = true;
                    }

                    let motivoFound = false;
                    const radios = Array.from(document.querySelectorAll('input[type="radio"]')).filter(el => !el.disabled);
                    if (radios.length > 0) {
                        for (const rd of radios) {
                            const rowTxt = (rd.closest('label')?.innerText || rd.closest('tr')?.innerText || rd.parentElement?.innerText || '').toLowerCase();
                            if (excluir.some(ex => rowTxt.includes(ex))) continue;
                            if (incluir.some(k => rowTxt.includes(k))) {
                                rd.checked = true;
                                rd.click();
                                rd.dispatchEvent(new Event('change', { bubbles: true }));
                                motivoFound = true;
                                break;
                            }
                        }
                        if (!motivoFound) {
                            const byVal = radios.find(rd => rd.value === prefVal);
                            if (byVal) {
                                byVal.checked = true;
                                byVal.click();
                                byVal.dispatchEvent(new Event('change', { bubbles: true }));
                                motivoFound = true;
                            }
                        }
                    }

                    if (!motivoFound) {
                        const selects = Array.from(document.querySelectorAll('select')).filter(isVisible);
                        for (const sel of selects) {
                            const opt = Array.from(sel.options).find(o => {
                                const t = (o.text || '').toLowerCase();
                                return !excluir.some(ex => t.includes(ex)) && incluir.some(k => t.includes(k));
                            });
                            if (opt) {
                                sel.value = opt.value;
                                sel.dispatchEvent(new Event('change', { bubbles: true }));
                                motivoFound = true;
                                break;
                            }
                        }
                    }

                    return { folioFound, motivoFound };
                }""",
                [str(folio), motivo_cfg["incluir"], motivo_cfg["excluir"], motivo_cfg["pref"]],
            )
            if res.get("folioFound"):
                folio_ok = True
            if res.get("motivoFound"):
                motivo_ok = True
        except Exception:
            continue

    if folio_ok:
        pasos.append(f"Folio N° {folio} ingresado en el formulario de anulación SII")
    if motivo_ok:
        pasos.append(f"Motivo de anulación seleccionado ({motivo})")
    return folio_ok, motivo_ok


def _evaluar_texto_resultado_anulacion(
    resumen_sii: str,
    alertas_sii: list[str],
    folio: int,
    motivo: str,
    url_final: str,
    botones_sii: list[str],
    campos_sii: list[dict],
    pasos: list[str],
    captura: Optional[str],
) -> ResultadoAnulacionSII:
    """Clasifica la respuesta final del SII tras intentar anular una boleta."""
    texto_eval = (resumen_sii + "\n" + "\n".join(alertas_sii)).lower()

    if any(
        kw in texto_eval
        for kw in (
            "solicitud de anulación",
            "solicitud de anulacion",
            "vigentes con solicitud",
            "pendiente de confirmación",
            "confirmación del receptor",
            "aceptación del receptor",
        )
    ):
        return ResultadoAnulacionSII(
            ok=True,
            estado="solicitud_anulacion_pendiente",
            mensaje=f"Solicitud de anulación ingresada para la Boleta N° {folio}. Queda pendiente de confirmación del receptor en el SII (VCA).",
            folio=folio,
            motivo=motivo,
            requiere_confirmacion_receptor=True,
            url_final=url_final,
            resumen_sii=resumen_sii,
            botones_detectados=botones_sii,
            campos_formulario=campos_sii,
            alertas_sii=alertas_sii,
            pasos_ejecutados=pasos,
            screenshot_base64=captura,
        )

    if any(
        kw in texto_eval
        for kw in (
            "ha sido anulada",
            "boleta anulada",
            "anulación exitosa",
            "anulacion exitosa",
            "anulada exitosamente",
            "anulada con éxito",
            "anulada con exito",
            "fue anulada",
            "confirmada la anulación",
        )
    ):
        return ResultadoAnulacionSII(
            ok=True,
            estado="anulada",
            mensaje=f"Boleta N° {folio} anulada exitosamente ante el SII.",
            folio=folio,
            motivo=motivo,
            requiere_confirmacion_receptor=False,
            url_final=url_final,
            resumen_sii=resumen_sii,
            botones_detectados=botones_sii,
            campos_formulario=campos_sii,
            alertas_sii=alertas_sii,
            pasos_ejecutados=pasos,
            screenshot_base64=captura,
        )

    if any(kw in texto_eval for kw in ("ya se encuentra anulada", "ya está anulada", "ya esta anulada")):
        return ResultadoAnulacionSII(
            ok=False,
            estado="ya_anulada",
            mensaje=f"La Boleta N° {folio} ya se encontraba anulada en el SII.",
            folio=folio,
            motivo=motivo,
            url_final=url_final,
            resumen_sii=resumen_sii,
            botones_detectados=botones_sii,
            campos_formulario=campos_sii,
            alertas_sii=alertas_sii,
            pasos_ejecutados=pasos,
            screenshot_base64=captura,
        )

    motivo_alerta = "; ".join(alertas_sii) if alertas_sii else (resumen_sii[:300] or "El SII no confirmó la anulación de la boleta.")
    return ResultadoAnulacionSII(
        ok=False,
        estado="rechazo_sii",
        mensaje=f"No se pudo confirmar la anulación en el SII: {motivo_alerta}",
        folio=folio,
        motivo=motivo,
        url_final=url_final,
        resumen_sii=resumen_sii,
        botones_detectados=botones_sii,
        campos_formulario=campos_sii,
        alertas_sii=alertas_sii,
        pasos_ejecutados=pasos,
        screenshot_base64=captura,
    )


async def ejecutar_emision_sii(
    rut_emisor: str,
    clave_tributaria: str,
    rut_receptor: str,
    monto_bruto: int,
    glosa: str,
    nombre_receptor: str = "",
    direccion_receptor: str = "",
    region_receptor: str = "",
    comuna_receptor: str = "",
    tipo_retencion: Literal["emisor", "receptor", "sin_retencion"] = "emisor",
    rut_login: str = "",
    razon_social_emisor: str = "",
    modo_borrador: bool = True,
    incluir_screenshot: bool = False,
    sii_login_url: Optional[str] = None,
    sii_bhe_url: Optional[str] = None,
    sii_portal_url: Optional[str] = None,
) -> ResultadoEmisionSII:
    """Ejecuta el flujo completo de emisión de BHE ante el SII usando Chromium headless."""
    pasos: list[str] = []
    bhe_url = (sii_bhe_url or os.getenv("SII_BHE_URL") or DEFAULT_SII_BHE_URL).strip()
    portal_url = (sii_portal_url or os.getenv("SII_PORTAL_URL") or DEFAULT_SII_PORTAL_URL).strip()

    def make_err(estado: str, msg: str, url: str, alertas: list[str], shot: Optional[str]) -> ResultadoEmisionSII:
        return ResultadoEmisionSII(
            ok=False,
            estado=estado,
            mensaje=msg,
            url_final=url,
            alertas_sii=alertas,
            pasos_ejecutados=pasos,
            screenshot_base64=shot,
        )

    async def _flujo_emision(page: Page, alertas_sii: list[str], timeout_ms: int) -> ResultadoEmisionSII:
        page = await _navegar_a_emision_bhe(
            page=page,
            pasos=pasos,
            bhe_url=bhe_url,
            portal_url=portal_url,
            timeout_ms=timeout_ms,
            rut_emisor=rut_emisor,
            razon_social_emisor=razon_social_emisor,
        )

        captcha_nav = await _detectar_captcha_o_bloqueo(page)
        if captcha_nav:
            return make_err("requiere_captcha", captcha_nav, page.url, alertas_sii, None)

        page, ret_ok = await _seleccionar_retencion(
            page,
            tipo_retencion=tipo_retencion,
            pasos=pasos,
            timeout_ms=timeout_ms,
        )
        if not ret_ok:
            resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoEmisionSII(
                ok=False,
                estado="regimen_retencion_no_compatible",
                mensaje=(
                    "El SII solicitó elegir entre retención de Emisor o Receptor y no habilitó "
                    "'Sin retención' para este RUT. Cambia la modalidad en Mi Consulta o verifica "
                    "tu condición de Sociedad de Profesionales en sii.cl."
                ),
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        rellenado = await _rellenar_formulario_bhe(
            page=page,
            rut_receptor=rut_receptor,
            nombre_receptor=nombre_receptor,
            direccion_receptor=direccion_receptor,
            region_receptor=region_receptor,
            comuna_receptor=comuna_receptor,
            monto_bruto=monto_bruto,
            glosa=glosa,
            pasos=pasos,
        )
        if not rellenado:
            resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            ultimo_paso = pasos[-1] if pasos else "sin pasos"
            return ResultadoEmisionSII(
                ok=False,
                estado="formulario_no_encontrado",
                mensaje=f"No se encontró el formulario de emisión BHE en el portal SII (Último paso: {ultimo_paso} | URL: {page.url}).",
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        alertas_antes = len(alertas_sii)
        await _buscar_y_clicar_en_frames(
            page,
            ["confirmar emisión", "confirmar emision", "confirmar", "continuar", "borrador", "siguiente"],
        )
        await page.wait_for_load_state("domcontentloaded")
        await page.wait_for_timeout(1200)

        resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
        nuevas_alertas = alertas_sii[alertas_antes:]
        sigue_en_formulario = any(
            "confirmar emisi" in b.lower() for b in botones_sii
        ) and any("prestaci" in resumen_sii.lower() for _ in [1])

        if nuevas_alertas or sigue_en_formulario:
            png_bytes = await page.screenshot(full_page=True)
            _guardar_preview_local_si_corresponde(png_bytes)
            captura = base64.b64encode(png_bytes).decode("ascii") if incluir_screenshot else None
            motivo = "; ".join(nuevas_alertas) if nuevas_alertas else "El SII mantuvo el formulario sin avanzar al borrador."
            return ResultadoEmisionSII(
                ok=False,
                estado="error_validacion_formulario",
                mensaje=f"Validación SII en formulario: {motivo}",
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        pasos.append("Borrador generado en el SII")

        if modo_borrador:
            png_bytes = await page.screenshot(full_page=True)
            _guardar_preview_local_si_corresponde(png_bytes)
            captura = base64.b64encode(png_bytes).decode("ascii") if incluir_screenshot else None
            return ResultadoEmisionSII(
                ok=True,
                estado="borrador_listo",
                mensaje="Prueba exitosa hasta borrador (sin emitir boleta real).",
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        emitido = await _buscar_y_clicar_en_frames(
            page,
            ["emitir boleta", "emitir"],
            excluir=["emisor"],
        )
        if not emitido:
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoEmisionSII(
                ok=False,
                estado="boton_emitir_no_encontrado",
                mensaje="No se encontró el botón definitivo de emisión en el borrador SII.",
                url_final=page.url,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        await page.wait_for_load_state("domcontentloaded")
        await page.wait_for_timeout(1200)
        pasos.append("Boleta confirmada y emitida ante el SII")

        folio, codigo_verificacion = await _extraer_folio_y_verificacion(page)
        captura = (
            base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
            if incluir_screenshot
            else None
        )
        pdf_bytes, pdf_oficial = await _capturar_pdf_oficial(page, pasos)

        return ResultadoEmisionSII(
            ok=True,
            estado="emitida",
            mensaje=f"Boleta N° {folio or 'S/N'} emitida exitosamente.",
            folio=folio,
            pdf_bytes=pdf_bytes,
            pdf_es_oficial_sii=pdf_oficial,
            url_final=page.url,
            codigo_verificacion=codigo_verificacion,
            pasos_ejecutados=pasos,
            screenshot_base64=captura,
        )

    return await _ejecutar_con_sesion_sii(
        rut_emisor=rut_emisor,
        clave_tributaria=clave_tributaria,
        pasos=pasos,
        sii_login_url=sii_login_url,
        incluir_screenshot=incluir_screenshot,
        resultado_error_fn=make_err,
        operacion_fn=_flujo_emision,
        rut_login=rut_login,
        razon_social_emisor=razon_social_emisor,
    )


async def ejecutar_anulacion_sii(
    rut_emisor: str,
    clave_tributaria: str,
    folio: int,
    motivo: Literal["error_digitacion", "no_pago", "no_prestacion"] = "error_digitacion",
    rut_login: str = "",
    razon_social_emisor: str = "",
    modo_borrador: bool = False,
    incluir_screenshot: bool = False,
    sii_login_url: Optional[str] = None,
    sii_bhe_url: Optional[str] = None,
    sii_portal_url: Optional[str] = None,
) -> ResultadoAnulacionSII:
    """Anula una Boleta de Honorarios Electrónica emitida en el portal oficial del SII."""
    pasos: list[str] = []
    bhe_url = (sii_bhe_url or os.getenv("SII_BHE_URL") or DEFAULT_SII_BHE_URL).strip()
    portal_url = (sii_portal_url or os.getenv("SII_PORTAL_URL") or DEFAULT_SII_PORTAL_URL).strip()

    def make_err(estado: str, msg: str, url: str, alertas: list[str], shot: Optional[str]) -> ResultadoAnulacionSII:
        return ResultadoAnulacionSII(
            ok=False,
            estado=estado,
            mensaje=msg,
            folio=folio,
            motivo=motivo,
            url_final=url,
            alertas_sii=alertas,
            pasos_ejecutados=pasos,
            screenshot_base64=shot,
        )

    async def _flujo_anulacion(page: Page, alertas_sii: list[str], timeout_ms: int) -> ResultadoAnulacionSII:
        page = await _navegar_a_anulacion_bhe(
            page=page,
            pasos=pasos,
            bhe_url=bhe_url,
            portal_url=portal_url,
            timeout_ms=timeout_ms,
            rut_emisor=rut_emisor,
            razon_social_emisor=razon_social_emisor,
        )

        captcha_nav = await _detectar_captcha_o_bloqueo(page)
        if captcha_nav:
            return make_err("requiere_captcha", captcha_nav, page.url, alertas_sii, None)

        folio_ok, _ = await _rellenar_folio_y_motivo_anulacion(page, folio, motivo, pasos)
        if not folio_ok:
            resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            ultimo_paso = pasos[-1] if pasos else "sin pasos"
            return ResultadoAnulacionSII(
                ok=False,
                estado="formulario_no_encontrado",
                mensaje=f"No se encontró el formulario de anulación de boletas en el SII (Último paso: {ultimo_paso} | URL: {page.url}).",
                folio=folio,
                motivo=motivo,
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        resumen_pre, botones_pre, campos_pre = await _inspeccionar_vista_sii(page)
        if modo_borrador and len(botones_pre) > 0:
            # Si SII requiere paso previo de búsqueda antes de confirmar, avanzamos solo si el botón es de búsqueda.
            tiene_busqueda = any(
                any(k in b.lower() for k in ("buscar", "consultar", "continuar"))
                for b in botones_pre
            )
            if not tiene_busqueda:
                captura = (
                    base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                    if incluir_screenshot
                    else None
                )
                return ResultadoAnulacionSII(
                    ok=True,
                    estado="borrador_listo",
                    mensaje=f"Borrador de anulación listo para Folio N° {folio} (sin anular).",
                    folio=folio,
                    motivo=motivo,
                    url_final=page.url,
                    resumen_sii=resumen_pre,
                    botones_detectados=botones_pre,
                    campos_formulario=campos_pre,
                    alertas_sii=alertas_sii,
                    pasos_ejecutados=pasos,
                    screenshot_base64=captura,
                )

        alertas_antes = len(alertas_sii)
        clicked_step1 = await _buscar_y_clicar_en_frames(
            page,
            ["buscar", "consultar", "continuar", "confirmar anulaci", "anular boleta", "aceptar", "anular"],
            excluir=["volver", "cancelar", "cerrar", "emisor", "observaci"],
        )
        if clicked_step1:
            await page.wait_for_load_state("domcontentloaded")
            await page.wait_for_timeout(1200)
            pasos.append("Formulario de anulación enviado en el SII")

        resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
        nuevas_alertas = alertas_sii[alertas_antes:]

        # Si el SII mostró pantalla intermedia (p. ej. tras Buscar Folio, ahora pide Motivo y/o Confirmar anulación)
        necesita_confirmacion = any(
            any(k in b.lower() for k in ("confirmar anulaci", "anular boleta", "confirmar", "anular"))
            and not any(ex in b.lower() for ex in ("volver", "cancelar", "cerrar"))
            for b in botones_sii
        ) and not any(
            kw in resumen_sii.lower()
            for kw in ("ha sido anulada", "boleta anulada", "anulación exitosa", "solicitud de anulación")
        )

        if nuevas_alertas and not necesita_confirmacion:
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoAnulacionSII(
                ok=False,
                estado="rechazo_sii",
                mensaje=f"El SII rechazó la anulación: {'; '.join(nuevas_alertas)}",
                folio=folio,
                motivo=motivo,
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        if necesita_confirmacion:
            await _rellenar_folio_y_motivo_anulacion(page, folio, motivo, pasos)
            if modo_borrador:
                captura = (
                    base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                    if incluir_screenshot
                    else None
                )
                return ResultadoAnulacionSII(
                    ok=True,
                    estado="borrador_listo",
                    mensaje=f"Borrador de anulación listo para Folio N° {folio} (sin anular).",
                    folio=folio,
                    motivo=motivo,
                    url_final=page.url,
                    resumen_sii=resumen_sii,
                    botones_detectados=botones_sii,
                    campos_formulario=campos_sii,
                    alertas_sii=alertas_sii,
                    pasos_ejecutados=pasos,
                    screenshot_base64=captura,
                )

            confirmado = await _buscar_y_clicar_en_frames(
                page,
                ["confirmar anulaci", "anular boleta", "confirmar", "anular"],
                excluir=["volver", "cancelar", "cerrar", "emisor", "observaci"],
            )
            if confirmado:
                await page.wait_for_load_state("domcontentloaded")
                await page.wait_for_timeout(1200)
                pasos.append("Confirmación de anulación enviada al SII")
                resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)

        captura = (
            base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
            if incluir_screenshot
            else None
        )
        return _evaluar_texto_resultado_anulacion(
            resumen_sii=resumen_sii,
            alertas_sii=alertas_sii,
            folio=folio,
            motivo=motivo,
            url_final=page.url,
            botones_sii=botones_sii,
            campos_sii=campos_sii,
            pasos=pasos,
            captura=captura,
        )

    return await _ejecutar_con_sesion_sii(
        rut_emisor=rut_emisor,
        clave_tributaria=clave_tributaria,
        pasos=pasos,
        sii_login_url=sii_login_url,
        incluir_screenshot=incluir_screenshot,
        resultado_error_fn=make_err,
        operacion_fn=_flujo_anulacion,
        rut_login=rut_login,
        razon_social_emisor=razon_social_emisor,
    )


# --- Portal e-Boleta Primera Categoría (Boleta de Ventas y Servicios Afecta DTE 39 / Exenta DTE 41) ---

_JS_TIENE_FORMULARIO_EBOLETA = """() => {
    const body = (document.body?.innerText || '').toLowerCase();
    const hasAmtInput = Array.from(document.querySelectorAll('input')).some(el => {
        if (el.disabled || el.readOnly) return false;
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) return false;
        const key = ((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
        return key.includes('monto') || key.includes('total') || key.includes('valor') || el.type === 'number';
    });
    const hasKeypad = ['1','2','3','4','5','6','7','8','9','0'].every(d =>
        Array.from(document.querySelectorAll('button')).some(b => (b.innerText || '').trim() === d)
    );
    const hasDocToggle = body.includes('exenta') || body.includes('afecta') || body.includes('boleta');
    return (hasAmtInput || hasKeypad) && hasDocToggle;
}"""

_JS_TIENE_FORMULARIO_NOTA_CREDITO = """() => {
    const body = (document.body?.innerText || '').toLowerCase();
    const hasFolioIn = Array.from(document.querySelectorAll('input')).some(el => {
        if (el.disabled || el.readOnly) return false;
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) return false;
        const key = ((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '')).toLowerCase();
        return key.includes('folio') || key.includes('boleta') || key.includes('num') || key.includes('refer');
    });
    return hasFolioIn && (body.includes('nota de cr') || body.includes('anular') || body.includes('referencia'));
}"""


async def _abrir_portal_eboleta(
    page: Page,
    pasos: list[str],
    eboleta_url: str,
    portal_url: str,
    timeout_ms: int,
    rut_emisor: str = "",
    razon_social_emisor: str = "",
    destino_nota_credito: bool = False,
) -> Page:
    """Abre `eboleta.sii.cl` (o navega desde SII Servicios Online si es necesario) y selecciona empresa."""
    await page.goto(eboleta_url, wait_until="domcontentloaded", timeout=timeout_ms)
    await page.wait_for_timeout(900)
    page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)

    body_txt = (await page.inner_text("body")).lower()
    if any(k in body_txt for k in ("no se encontró", "página no encontrada", "url was rejected")) or (
        "boleta" not in body_txt and "emitir" not in body_txt and "e-boleta" not in body_txt
    ):
        pasos.append("Navegando a e-Boleta desde portal oficial SII")
        await page.goto(portal_url, wait_until="domcontentloaded", timeout=timeout_ms)
        if await _buscar_y_clicar_en_frames(page, ["servicios online"]):
            await page.wait_for_timeout(700)
        if await _buscar_y_clicar_en_frames(page, ["boleta de ventas y servicios", "boletas de ventas"]):
            await page.wait_for_timeout(700)
        target_link = (
            ["nota de crédito", "nota de credito", "emisión de nota de crédito"]
            if destino_nota_credito
            else ["e-boleta", "sistema de emisión de boletas", "emitir boleta electrónica", "emitir"]
        )
        await _buscar_y_clicar_en_frames(page, target_link)
        await page.wait_for_load_state("domcontentloaded")
        await page.wait_for_timeout(900)
        page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)

    if destino_nota_credito:
        await _buscar_y_clicar_en_frames(
            page,
            ["emisión de nota de crédito", "emitir nota de crédito", "nota de crédito", "nota de credito", "anular"],
        )
        await page.wait_for_timeout(800)
        page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)
    else:
        hay_form, page = await _esperar_en_frames(page, _JS_TIENE_FORMULARIO_EBOLETA, timeout_s=1.0)
        if not hay_form:
            if await _buscar_y_clicar_en_frames(page, ["emitir boleta", "emitir"], excluir=["nota de cr"]):
                pasos.append("Ingresando al emisor e-Boleta")
                await page.wait_for_timeout(800)
                page = await _seleccionar_empresa_representada(page, rut_emisor, razon_social_emisor, pasos)
    return page


async def _rellenar_formulario_eboleta(
    page: Page,
    monto_total: int,
    tipo_eboleta: Literal["eboleta_exenta", "eboleta_afecta"],
    rut_receptor: str,
    nombre_receptor: str,
    glosa: str,
    pasos: list[str],
) -> bool:
    """Completa monto, tipo Exenta/Afecta y detalles opcionales en e-Boleta SII."""
    es_exenta = tipo_eboleta == "eboleta_exenta"
    cuerpo_rec, dv_rec = limpiar_rut(rut_receptor) if (rut_receptor or "").strip() else ("", "")
    rut_fmt = f"{int(cuerpo_rec)}-{dv_rec}" if cuerpo_rec and dv_rec else ""

    for frame in [page.main_frame, *page.frames]:
        try:
            # 1) Tipo de documento (Exenta vs Afecta)
            await frame.evaluate(
                """(esExenta) => {
                    const norm = s => (s || '').toLowerCase();
                    const prefer = esExenta ? ['exenta', 'no afecta'] : ['afecta'];
                    const avoid = esExenta ? ['afecta y no'] : ['no afecta', 'exenta'];

                    for (const rd of document.querySelectorAll('input[type="radio"], input[type="checkbox"]')) {
                        const lbl = norm(rd.closest('label')?.innerText || rd.parentElement?.innerText || rd.value || '');
                        if (!lbl) continue;
                        if (prefer.some(k => lbl.includes(k)) && (esExenta || !lbl.includes('no afecta'))) {
                            rd.checked = true;
                            rd.click();
                            rd.dispatchEvent(new Event('change', { bubbles: true }));
                            return true;
                        }
                    }

                    for (const sel of document.querySelectorAll('select')) {
                        for (const opt of sel.options) {
                            const t = norm(opt.text);
                            if (prefer.some(k => t.includes(k)) && (esExenta || !t.includes('no afecta'))) {
                                sel.value = opt.value;
                                sel.dispatchEvent(new Event('change', { bubbles: true }));
                                return true;
                            }
                        }
                    }

                    for (const btn of document.querySelectorAll('button, a, [role="tab"], [role="button"], label')) {
                        const rect = btn.getBoundingClientRect();
                        if (rect.width === 0 && rect.height === 0) continue;
                        const t = norm(btn.innerText || btn.value || '');
                        if (t.length > 60) continue;
                        if (prefer.some(k => t.includes(k)) && !avoid.some(a => t.includes(a) && !esExenta)) {
                            btn.click();
                            return true;
                        }
                    }
                    return false;
                }""",
                es_exenta,
            )

            # 2) Ingresar monto total (input directo o teclado calculadora)
            monto_ok = await frame.evaluate(
                """(montoStr) => {
                    const setVal = (el, val) => {
                        el.focus();
                        el.value = String(val);
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        el.dispatchEvent(new Event('blur', { bubbles: true }));
                        return true;
                    };
                    const inputs = Array.from(document.querySelectorAll('input')).filter(el => {
                        if (el.disabled || el.readOnly) return false;
                        const rect = el.getBoundingClientRect();
                        if (rect.width === 0 && rect.height === 0) return false;
                        const t = (el.type || 'text').toLowerCase();
                        return ['text', 'number', 'tel', 'search', ''].includes(t);
                    });
                    const montoIn = inputs.find(el => {
                        const key = ((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                        return key.includes('monto') || key.includes('total') || key.includes('valor') || el.type === 'number';
                    }) || inputs[0];
                    if (montoIn) {
                        return setVal(montoIn, montoStr);
                    }
                    // Calculadora numérica estilo app e-Boleta
                    const btns = Array.from(document.querySelectorAll('button'));
                    const hasKeypad = ['0','1','2','3','4','5','6','7','8','9'].every(d => btns.some(b => (b.innerText || '').trim() === d));
                    if (hasKeypad) {
                        for (const ch of montoStr) {
                            const b = btns.find(x => (x.innerText || '').trim() === ch);
                            if (b) b.click();
                        }
                        return true;
                    }
                    return false;
                }""",
                str(int(monto_total)),
            )
            if not monto_ok:
                continue

            # 3) Expandir detalles opcionales si existen y llenar receptor/glosa
            await _buscar_y_clicar_en_frames(
                page,
                ["agregar detalle", "detalles", "datos del receptor", "detalle opcional"],
                excluir=["emitir"],
            )
            await page.wait_for_timeout(300)

            await frame.evaluate(
                """([rutRec, nombreRec, glosaTxt]) => {
                    const setVal = (el, val) => {
                        if (!el || !val) return;
                        el.focus();
                        el.value = String(val);
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        el.dispatchEvent(new Event('blur', { bubbles: true }));
                    };
                    const isVisible = el => el && !el.disabled && !el.readOnly && (el.offsetParent !== null || el.getBoundingClientRect().width > 0);
                    const pick = sel => Array.from(document.querySelectorAll(sel)).filter(isVisible)[0] || null;
                    if (rutRec) {
                        setVal(pick('input[name*="rut" i]:not([name*="emisor" i]), input[placeholder*="rut" i]'), rutRec);
                    }
                    if (nombreRec) {
                        setVal(pick('input[name*="nombre" i], input[name*="razon" i], input[placeholder*="nombre" i]'), nombreRec);
                    }
                    if (glosaTxt) {
                        setVal(pick('textarea, input[name*="glosa" i], input[name*="detalle" i], input[name*="desc" i], input[placeholder*="detalle" i]'), glosaTxt);
                    }
                }""",
                [rut_fmt, (nombre_receptor or "").strip(), (glosa or "").strip()],
            )

            pasos.append(
                f"Formulario e-Boleta completado ({'Exenta IVA' if es_exenta else 'Afecta 19% IVA'}, monto ${monto_total})"
            )
            return True
        except Exception:
            continue
    return False


async def ejecutar_emision_eboleta_sii(
    rut_emisor: str,
    clave_tributaria: str,
    monto_total: int,
    glosa: str = "",
    tipo_eboleta: Literal["eboleta_exenta", "eboleta_afecta"] = "eboleta_exenta",
    rut_receptor: str = "",
    nombre_receptor: str = "",
    rut_login: str = "",
    razon_social_emisor: str = "",
    modo_borrador: bool = True,
    incluir_screenshot: bool = False,
    sii_login_url: Optional[str] = None,
    sii_eboleta_url: Optional[str] = None,
    sii_portal_url: Optional[str] = None,
) -> ResultadoEmisionSII:
    """Emite Boleta de Ventas y Servicios Electrónica (e-Boleta Exenta DTE 41 / Afecta DTE 39) en eboleta.sii.cl."""
    pasos: list[str] = []
    eboleta_url = (sii_eboleta_url or os.getenv("SII_EBOLETA_URL") or DEFAULT_SII_EBOLETA_URL).strip()
    portal_url = (sii_portal_url or os.getenv("SII_PORTAL_URL") or DEFAULT_SII_PORTAL_URL).strip()

    def make_err(estado: str, msg: str, url: str, alertas: list[str], shot: Optional[str]) -> ResultadoEmisionSII:
        return ResultadoEmisionSII(
            ok=False,
            estado=estado,
            mensaje=msg,
            url_final=url,
            alertas_sii=alertas,
            pasos_ejecutados=pasos,
            screenshot_base64=shot,
        )

    async def _flujo_eboleta(page: Page, alertas_sii: list[str], timeout_ms: int) -> ResultadoEmisionSII:
        page = await _abrir_portal_eboleta(
            page=page,
            pasos=pasos,
            eboleta_url=eboleta_url,
            portal_url=portal_url,
            timeout_ms=timeout_ms,
            rut_emisor=rut_emisor,
            razon_social_emisor=razon_social_emisor,
            destino_nota_credito=False,
        )

        captcha_nav = await _detectar_captcha_o_bloqueo(page)
        if captcha_nav:
            return make_err("requiere_captcha", captcha_nav, page.url, alertas_sii, None)

        rellenado = await _rellenar_formulario_eboleta(
            page=page,
            monto_total=monto_total,
            tipo_eboleta=tipo_eboleta,
            rut_receptor=rut_receptor,
            nombre_receptor=nombre_receptor,
            glosa=glosa,
            pasos=pasos,
        )
        if not rellenado:
            resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoEmisionSII(
                ok=False,
                estado="formulario_no_encontrado",
                mensaje=f"No se encontró el formulario de emisión en eboleta.sii.cl (URL: {page.url}).",
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        # Si existe botón de vista previa / validar distinto de emisión definitiva, avanzamos incluso en borrador.
        preview_clicked = await _buscar_y_clicar_en_frames(
            page,
            ["vista previa", "validar y visualizar", "validar", "continuar"],
            excluir=["emitir"],
        )
        if preview_clicked:
            await page.wait_for_timeout(700)
            pasos.append("Vista previa e-Boleta validada")

        resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
        if modo_borrador:
            png_bytes = await page.screenshot(full_page=True)
            _guardar_preview_local_si_corresponde(png_bytes)
            captura = base64.b64encode(png_bytes).decode("ascii") if incluir_screenshot else None
            return ResultadoEmisionSII(
                ok=True,
                estado="borrador_listo",
                mensaje="Prueba e-Boleta exitosa hasta borrador previo (sin emitir documento real).",
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        alertas_antes = len(alertas_sii)
        emitido = await _buscar_y_clicar_en_frames(
            page,
            ["emitir boleta", "confirmar emisión", "confirmar", "emitir"],
            excluir=["cancelar", "volver", "nota de cr"],
        )
        if not emitido:
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoEmisionSII(
                ok=False,
                estado="boton_emitir_no_encontrado",
                mensaje="No se encontró el botón definitivo de emisión en eboleta.sii.cl.",
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        await page.wait_for_load_state("domcontentloaded")
        await page.wait_for_timeout(1000)

        # Si tras el primer clic aparece modal de confirmación ("Confirmar emisión" / "Aceptar"), confirmarlo.
        _, botones_post, _ = await _inspeccionar_vista_sii(page)
        if any(any(k in b.lower() for k in ("confirmar", "aceptar emisión", "sí, emitir")) for b in botones_post):
            if await _buscar_y_clicar_en_frames(page, ["confirmar", "aceptar emisión", "sí, emitir"], excluir=["cancelar"]):
                await page.wait_for_load_state("domcontentloaded")
                await page.wait_for_timeout(1000)

        nuevas_alertas = alertas_sii[alertas_antes:]
        if nuevas_alertas:
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoEmisionSII(
                ok=False,
                estado="error_validacion_formulario",
                mensaje=f"Validación e-Boleta SII: {'; '.join(nuevas_alertas)}",
                url_final=page.url,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        pasos.append("e-Boleta confirmada y emitida ante el SII")
        folio, codigo_verificacion = await _extraer_folio_y_verificacion(page)
        captura = (
            base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
            if incluir_screenshot
            else None
        )
        pdf_bytes, pdf_oficial = await _capturar_pdf_oficial(page, pasos)
        doc_etiqueta = "Boleta Exenta" if tipo_eboleta == "eboleta_exenta" else "Boleta Electrónica"

        return ResultadoEmisionSII(
            ok=True,
            estado="emitida",
            mensaje=f"{doc_etiqueta} N° {folio or 'S/N'} emitida exitosamente.",
            folio=folio,
            pdf_bytes=pdf_bytes,
            pdf_es_oficial_sii=pdf_oficial,
            url_final=page.url,
            codigo_verificacion=codigo_verificacion,
            pasos_ejecutados=pasos,
            screenshot_base64=captura,
        )

    return await _ejecutar_con_sesion_sii(
        rut_emisor=rut_emisor,
        clave_tributaria=clave_tributaria,
        pasos=pasos,
        sii_login_url=sii_login_url,
        incluir_screenshot=incluir_screenshot,
        resultado_error_fn=make_err,
        operacion_fn=_flujo_eboleta,
        rut_login=rut_login,
        razon_social_emisor=razon_social_emisor,
    )


async def ejecutar_anulacion_eboleta_sii(
    rut_emisor: str,
    clave_tributaria: str,
    folio: int,
    motivo: Literal["error_digitacion", "no_pago", "no_prestacion"] = "error_digitacion",
    rut_login: str = "",
    razon_social_emisor: str = "",
    modo_borrador: bool = False,
    incluir_screenshot: bool = False,
    sii_login_url: Optional[str] = None,
    sii_eboleta_url: Optional[str] = None,
    sii_portal_url: Optional[str] = None,
) -> ResultadoAnulacionSII:
    """Emite Nota de Crédito Electrónica para anular una e-Boleta (Primera Categoría) en SII."""
    pasos: list[str] = []
    eboleta_url = (sii_eboleta_url or os.getenv("SII_EBOLETA_URL") or DEFAULT_SII_EBOLETA_URL).strip()
    portal_url = (sii_portal_url or os.getenv("SII_PORTAL_URL") or DEFAULT_SII_PORTAL_URL).strip()

    def make_err(estado: str, msg: str, url: str, alertas: list[str], shot: Optional[str]) -> ResultadoAnulacionSII:
        return ResultadoAnulacionSII(
            ok=False,
            estado=estado,
            mensaje=msg,
            folio=folio,
            motivo=motivo,
            url_final=url,
            alertas_sii=alertas,
            pasos_ejecutados=pasos,
            screenshot_base64=shot,
        )

    motivo_desc = {
        "error_digitacion": f"Anula Boleta Electrónica N° {folio} por error de digitación",
        "no_pago": f"Anula Boleta Electrónica N° {folio} por devolución / no pago",
        "no_prestacion": f"Anula Boleta Electrónica N° {folio} por servicio no prestado",
    }.get(motivo, f"Anula Boleta Electrónica N° {folio}")

    async def _flujo_nota_credito(page: Page, alertas_sii: list[str], timeout_ms: int) -> ResultadoAnulacionSII:
        page = await _abrir_portal_eboleta(
            page=page,
            pasos=pasos,
            eboleta_url=eboleta_url,
            portal_url=portal_url,
            timeout_ms=timeout_ms,
            rut_emisor=rut_emisor,
            razon_social_emisor=razon_social_emisor,
            destino_nota_credito=True,
        )

        captcha_nav = await _detectar_captcha_o_bloqueo(page)
        if captcha_nav:
            return make_err(
                "requiere_captcha",
                "La Nota de Crédito Electrónica en SII solicita CAPTCHA visual. Emítela directamente en sii.cl y luego usa 'Solo restablecer registro local'.",
                page.url,
                alertas_sii,
                None,
            )

        hay_form, page = await _esperar_en_frames(page, _JS_TIENE_FORMULARIO_NOTA_CREDITO, timeout_s=6.0)
        if not hay_form:
            resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoAnulacionSII(
                ok=False,
                estado="formulario_no_encontrado",
                mensaje=(
                    f"No se encontró el formulario de Nota de Crédito Electrónica en SII para el Folio N° {folio}. "
                    "Puedes emitir la Nota de Crédito directamente en sii.cl y usar 'Solo restablecer registro local'."
                ),
                folio=folio,
                motivo=motivo,
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        cuerpo_em, dv_em = limpiar_rut(rut_emisor)
        rut_em_str = f"{int(cuerpo_em)}-{dv_em}" if cuerpo_em and dv_em else ""

        for frame in [page.main_frame, *page.frames]:
            try:
                await frame.evaluate(
                    """([folioStr, razonTxt, rutFallback]) => {
                        const setVal = (el, val) => {
                            if (!el || !val) return false;
                            el.focus();
                            el.value = String(val);
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                            el.dispatchEvent(new Event('blur', { bubbles: true }));
                            return true;
                        };
                        const isVis = el => el && !el.disabled && !el.readOnly && (el.offsetParent !== null || el.getBoundingClientRect().width > 0);
                        const pick = sel => Array.from(document.querySelectorAll(sel)).filter(isVis)[0] || null;
                        setVal(pick('input[name*="folio" i], input[name*="boleta" i], input[name*="num" i]'), folioStr);
                        setVal(pick('input[name*="razon" i], input[name*="glosa" i], textarea'), razonTxt);
                        const rutIn = pick('input[name*="rut_rec" i], input[name*="receptor" i]');
                        if (rutIn && !rutIn.value.trim() && rutFallback) setVal(rutIn, rutFallback);
                        const sel = Array.from(document.querySelectorAll('select')).find(s => Array.from(s.options).some(o => (o.text || '').toLowerCase().includes('anula')));
                        if (sel) {
                            const opt = Array.from(sel.options).find(o => (o.text || '').toLowerCase().includes('anula'));
                            if (opt) { sel.value = opt.value; sel.dispatchEvent(new Event('change', { bubbles: true })); }
                        }
                    }""",
                    [str(folio), motivo_desc, rut_em_str],
                )
            except Exception:
                continue

        pasos.append(f"Datos de Nota de Crédito completados para e-Boleta N° {folio}")

        if await _buscar_y_clicar_en_frames(page, ["validar y visualizar", "buscar", "validar", "continuar"], excluir=["volver", "cancelar"]):
            await page.wait_for_timeout(800)

        captcha_post = await _detectar_captcha_o_bloqueo(page)
        if captcha_post:
            return make_err(
                "requiere_captcha",
                "El SII solicitó ingresar CAPTCHA visual para confirmar la Nota de Crédito Electrónica. Complétala en sii.cl y usa 'Solo restablecer registro local'.",
                page.url,
                alertas_sii,
                None,
            )

        resumen_pre, botones_pre, campos_pre = await _inspeccionar_vista_sii(page)
        if modo_borrador:
            captura = (
                base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
                if incluir_screenshot
                else None
            )
            return ResultadoAnulacionSII(
                ok=True,
                estado="borrador_listo",
                mensaje=f"Borrador de Nota de Crédito listo para e-Boleta N° {folio} (sin emitir).",
                folio=folio,
                motivo=motivo,
                url_final=page.url,
                resumen_sii=resumen_pre,
                botones_detectados=botones_pre,
                campos_formulario=campos_pre,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        clicked = await _buscar_y_clicar_en_frames(
            page,
            ["emitir nota de cr", "emitir", "confirmar"],
            excluir=["volver", "cancelar"],
        )
        if clicked:
            await page.wait_for_load_state("domcontentloaded")
            await page.wait_for_timeout(1000)
            pasos.append("Nota de Crédito Electrónica emitida ante el SII")

        resumen_sii, botones_sii, campos_sii = await _inspeccionar_vista_sii(page)
        captura = (
            base64.b64encode(await page.screenshot(full_page=True)).decode("ascii")
            if incluir_screenshot
            else None
        )
        txt = resumen_sii.lower()
        if any(kw in txt for kw in ("emitida", "anulada", "nota de crédito", "folio", "exitos")):
            return ResultadoAnulacionSII(
                ok=True,
                estado="anulada",
                mensaje=f"Nota de Crédito Electrónica emitida para anular e-Boleta N° {folio}.",
                folio=folio,
                motivo=motivo,
                url_final=page.url,
                resumen_sii=resumen_sii,
                botones_detectados=botones_sii,
                campos_formulario=campos_sii,
                alertas_sii=alertas_sii,
                pasos_ejecutados=pasos,
                screenshot_base64=captura,
            )

        return ResultadoAnulacionSII(
            ok=False,
            estado="resultado_indeterminado",
            mensaje="No se pudo confirmar la emisión de la Nota de Crédito Electrónica en sii.cl.",
            folio=folio,
            motivo=motivo,
            url_final=page.url,
            resumen_sii=resumen_sii,
            botones_detectados=botones_sii,
            campos_formulario=campos_sii,
            alertas_sii=alertas_sii,
            pasos_ejecutados=pasos,
            screenshot_base64=captura,
        )

    return await _ejecutar_con_sesion_sii(
        rut_emisor=rut_emisor,
        clave_tributaria=clave_tributaria,
        pasos=pasos,
        sii_login_url=sii_login_url,
        incluir_screenshot=incluir_screenshot,
        resultado_error_fn=make_err,
        operacion_fn=_flujo_nota_credito,
        rut_login=rut_login,
        razon_social_emisor=razon_social_emisor,
    )
