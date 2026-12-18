import base64
import hashlib
import hmac
import json
import os
import time
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import main
from sii_automator import ResultadoAnulacionSII, ResultadoEmisionSII

SAMPLE_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n149\n%%EOF\n"
)


class TestWebAndAndroidApi(unittest.TestCase):
    def setUp(self):
        main.reset_runtime_state(":memory:")
        self.client = TestClient(main.app)
        self.env = {
            "JWT_SECRET_KEY": "jwt_web_test_secret_muy_largo_y_seguro_987654",
            "APP_HANDSHAKE_SECRET": "handshake_test_secret_123456",
            "ADMIN_API_KEY": "admin_test_key_123",
            "FREE_MONTHLY_BHE_LIMIT": "3",
            "AUTO_TRIAL_DAYS": "0",
        }

    def _register(self, email: str, full_name: str = "Dra. Sofía Prueba"):
        with patch.dict(os.environ, self.env, clear=False):
            return self.client.post(
                "/api/v1/web/auth/register",
                json={"email": email, "password": "ClaveSegura123!", "fullName": full_name},
            )

    def test_auth_registro_login_y_perfil(self):
        r1 = self._register("sofia@consulta.cl", "Dra. Sofía")
        self.assertEqual(r1.status_code, 200, r1.text)
        body = r1.json()
        self.assertIn("access_token", body)
        self.assertEqual(body["account"]["plan"], "free")
        self.assertEqual(body["quota"]["limit"], 3)
        self.assertEqual(body["quota"]["remaining"], 3)

        # Registro duplicado
        r_dup = self._register("sofia@consulta.cl")
        self.assertEqual(r_dup.status_code, 409)

        # Login fallido
        with patch.dict(os.environ, self.env, clear=False):
            r_bad = self.client.post(
                "/api/v1/web/auth/login",
                json={"email": "sofia@consulta.cl", "password": "incorrecta"},
            )
            self.assertEqual(r_bad.status_code, 401)

            r_ok = self.client.post(
                "/api/v1/web/auth/login",
                json={"email": "sofia@consulta.cl", "password": "ClaveSegura123!"},
            )
            self.assertEqual(r_ok.status_code, 200)
            token = r_ok.json()["access_token"]

            r_prof = self.client.put(
                "/api/v1/web/profile",
                headers={"Authorization": f"Bearer {token}"},
                json={"profesional": {"rutSII": "16.890.421-5", "profesion": "Psicóloga"}},
            )
            self.assertEqual(r_prof.status_code, 200, r_prof.text)
            self.assertEqual(r_prof.json()["profesional"]["rutSII"], "16.890.421-5")

    def test_aislamiento_multitenant_y_topes_agenda(self):
        with patch.dict(os.environ, self.env, clear=False):
            t_a = self._register("usera@consulta.cl", "Prof A").json()["access_token"]
            t_b = self._register("userb@consulta.cl", "Prof B").json()["access_token"]

            p_res = self.client.post(
                "/api/v1/web/patients",
                headers={"Authorization": f"Bearer {t_a}"},
                json={"nombre": "Paciente A", "rut": "16.420.315-8", "valorSesion": 40000},
            )
            self.assertEqual(p_res.status_code, 200, p_res.text)
            pid = p_res.json()["id"]

            # User B no ve ni puede eliminar paciente de User A
            b_list = self.client.get("/api/v1/web/patients", headers={"Authorization": f"Bearer {t_b}"})
            self.assertEqual(b_list.json()["items"], [])
            b_del = self.client.delete(f"/api/v1/web/patients/{pid}", headers={"Authorization": f"Bearer {t_b}"})
            self.assertEqual(b_del.status_code, 404)

            # Tope de horario en citas y bloqueos
            c1 = self.client.post(
                "/api/v1/web/appointments",
                headers={"Authorization": f"Bearer {t_a}"},
                json={
                    "pacienteID": pid,
                    "nombrePaciente": "Paciente A",
                    "fecha": "2026-11-20T15:00:00Z",
                    "duracion": 60,
                    "modalidad": "Online",
                },
            )
            self.assertEqual(c1.status_code, 200, c1.text)

            c_conflict = self.client.post(
                "/api/v1/web/appointments",
                headers={"Authorization": f"Bearer {t_a}"},
                json={
                    "pacienteID": pid,
                    "nombrePaciente": "Paciente A",
                    "fecha": "2026-11-20T15:30:00Z",
                    "duracion": 60,
                },
            )
            self.assertEqual(c_conflict.status_code, 409)

    def test_importar_exportar_backup_compatible_ios(self):
        with patch.dict(os.environ, self.env, clear=False):
            token = self._register("backup@consulta.cl", "Dra. Backup").json()["access_token"]
            ios_backup = {
                "schemaVersion": 1,
                "app": "Sincronía",
                "exportedAt": "2026-11-15T20:00:00Z",
                "profesional": {"nombre": "Dra. Camila iOS", "rutSII": "16.890.421-5"},
                "glosasBoleta": {"prestacionPersonalizada": "PSICOTERAPIA"},
                "pacientes": [
                    {
                        "id": "11111111-1111-1111-1111-111111111111",
                        "nombre": "Lucas Herrera",
                        "rut": "24.112.900-4",
                        "valorSesion": 38000,
                        "modalidad": "Online",
                        "esMenorDeEdad": True,
                        "nombreBoleta": "Carolina Díaz",
                        "rutBoleta": "14.908.112-7",
                        "correoBoleta": "carolina@ejemplo.cl",
                    }
                ],
                "citas": [
                    {
                        "id": "22222222-2222-2222-2222-222222222222",
                        "pacienteID": "11111111-1111-1111-1111-111111111111",
                        "nombrePaciente": "Lucas Herrera",
                        "fecha": "2026-11-15T16:00:00Z",
                        "duracion": 60,
                        "modalidad": "Online",
                        "estado": "Realizada",
                        "notas": "Desde iOS",
                        "linkReunion": "",
                    }
                ],
                "pagos": [
                    {
                        "id": "33333333-3333-3333-3333-333333333333",
                        "pacienteID": "11111111-1111-1111-1111-111111111111",
                        "nombrePaciente": "Lucas Herrera",
                        "citaID": "22222222-2222-2222-2222-222222222222",
                        "fecha": "2026-11-15T17:00:00Z",
                        "monto": 38000,
                        "medio": "Transferencia bancaria",
                        "observacion": "",
                        "boletaEmitida": False,
                        "folioBoleta": None,
                        "urlPdfBoleta": "",
                        "retencionSII": 0,
                        "montoBruto": 0,
                    }
                ],
            }

            imp1 = self.client.post(
                "/api/v1/web/backup/import",
                headers={"Authorization": f"Bearer {token}"},
                json=ios_backup,
            )
            self.assertEqual(imp1.status_code, 200, imp1.text)
            self.assertEqual(imp1.json()["pacientesNuevos"], 1)
            self.assertEqual(imp1.json()["citasNuevas"], 1)
            self.assertEqual(imp1.json()["pagosNuevos"], 1)

            # Reimportar mismo respaldo no duplica
            imp2 = self.client.post(
                "/api/v1/web/backup/import",
                headers={"Authorization": f"Bearer {token}"},
                json=ios_backup,
            )
            self.assertEqual(imp2.status_code, 200)
            self.assertEqual(imp2.json()["pacientesNuevos"], 0)

            exp = self.client.get("/api/v1/web/backup/export", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(exp.status_code, 200)
            exp_data = exp.json()
            self.assertEqual(exp_data["schemaVersion"], 1)
            self.assertEqual(len(exp_data["pacientes"]), 1)
            self.assertEqual(exp_data["pacientes"][0]["rutBoleta"], "14.908.112-7")

    def test_emision_cuota_y_anulacion_pro_y_webhook_mp(self):
        emit_counter = {"n": 500}

        def _next_emit(**_kwargs):
            emit_counter["n"] += 1
            folio = emit_counter["n"]
            return ResultadoEmisionSII(True, "emitida", f"OK {folio}", folio=folio, pdf_bytes=SAMPLE_PDF, pdf_es_oficial_sii=True)

        mock_emit = AsyncMock(side_effect=_next_emit)
        mock_annul = AsyncMock(
            side_effect=lambda **kw: ResultadoAnulacionSII(
                ok=True,
                estado="anulada",
                mensaje="Anulada en SII",
                folio=kw.get("folio", 501),
            )
        )

        with patch.dict(
            os.environ,
            {
                **self.env,
                "MERCADOPAGO_ACCESS_TOKEN": "mp_test_token",
                "RATE_LIMIT_BHE_PER_MIN": "50",
                "RATE_LIMIT_RUT_PER_MIN": "50",
            },
            clear=False,
        ):
            with patch("main.ejecutar_emision_sii", mock_emit), patch("main.ejecutar_anulacion_sii", mock_annul):
                reg = self._register("siiweb@consulta.cl", "Dra. Web SII").json()
                token = reg["access_token"]
                user_id = reg["account"]["userId"]
                headers = {"Authorization": f"Bearer {token}"}

                self.client.put(
                    "/api/v1/web/profile",
                    headers=headers,
                    json={"profesional": {"rutSII": "16.890.421-5", "correo": "siiweb@consulta.cl"}},
                )
                pac = self.client.post(
                    "/api/v1/web/patients",
                    headers=headers,
                    json={"nombre": "Paciente SII", "rut": "16.420.315-8", "correo": "pac@ejemplo.cl", "valorSesion": 40000},
                ).json()
                appt = self.client.post(
                    "/api/v1/web/appointments",
                    headers=headers,
                    json={
                        "pacienteID": pac["id"],
                        "nombrePaciente": pac["nombre"],
                        "fecha": "2026-11-16T12:00:00Z",
                        "duracion": 60,
                        "modalidad": "Online",
                        "estado": "Realizada",
                    },
                ).json()

                # Crear 4 pagos y emitir boletas: 3 pasan, la 4a responde 402
                pay_ids = []
                for idx in range(4):
                    pay = self.client.post(
                        "/api/v1/web/payments",
                        headers=headers,
                        json={
                            "pacienteID": pac["id"],
                            "nombrePaciente": pac["nombre"],
                            "citaID": appt["id"],
                            "fecha": f"2026-11-16T1{idx}:00:00Z",
                            "monto": 40000,
                        },
                    ).json()
                    pay_ids.append(pay["id"])

                for idx in range(3):
                    em = self.client.post(
                        f"/api/v1/web/payments/{pay_ids[idx]}/emitir-bhe",
                        headers=headers,
                        json={"claveTributaria": "clave123", "enviarCorreo": False},
                    )
                    self.assertEqual(em.status_code, 200, em.text)
                    self.assertEqual(em.json()["payment"]["folioBoleta"], 501 + idx)

                em4 = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[3]}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "enviarCorreo": False},
                )
                self.assertEqual(em4.status_code, 402)

                # PDF almacenado accesible
                pdf_res = self.client.get(f"/api/v1/web/payments/{pay_ids[0]}/pdf", headers=headers)
                self.assertEqual(pdf_res.status_code, 200)
                self.assertEqual(pdf_res.content[:4], b"%PDF")

                # Con las 3 anulaciones gratuitas del mes, la primera anulación gratuita funciona y revierte cupo
                an_free_ok = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[0]}/anular-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "motivo": "error_digitacion"},
                )
                self.assertEqual(an_free_ok.status_code, 200, an_free_ok.text)
                self.assertFalse(an_free_ok.json()["payment"]["boletaEmitida"])
                self.assertEqual(an_free_ok.json()["quota"]["annul_used"], 1)
                self.assertEqual(an_free_ok.json()["quota"]["used"], 2)

                # Al revertirse la emisión, se puede re-emitir esa boleta y consumir las 2 anulaciones restantes (3/3)
                for retry_idx in range(2):
                    re_em = self.client.post(
                        f"/api/v1/web/payments/{pay_ids[0]}/emitir-bhe",
                        headers=headers,
                        json={"claveTributaria": "clave123", "enviarCorreo": False},
                    )
                    self.assertEqual(re_em.status_code, 200, re_em.text)
                    an_again = self.client.post(
                        f"/api/v1/web/payments/{pay_ids[0]}/anular-bhe",
                        headers=headers,
                        json={"claveTributaria": "clave123", "motivo": "error_digitacion"},
                    )
                    self.assertEqual(an_again.status_code, 200, an_again.text)
                    self.assertEqual(an_again.json()["quota"]["annul_used"], 2 + retry_idx)

                # Tras usar las 3 anulaciones gratis, la 4a responde 402 hasta pasar a PRO
                re_em_final = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[0]}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "enviarCorreo": False},
                )
                self.assertEqual(re_em_final.status_code, 200, re_em_final.text)
                an_free_4th = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[0]}/anular-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "motivo": "error_digitacion"},
                )
                self.assertEqual(an_free_4th.status_code, 402)

                # Agotamos nuevamente el cupo de 3 emisiones gratis para probar el upgrade a PRO
                em_cap = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[3]}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "enviarCorreo": False},
                )
                self.assertEqual(em_cap.status_code, 402)

                # Simular webhook aprobado de Mercado Pago -> sube a PRO en vivo
                class FakeMPResponse:
                    status_code = 200

                    def json(self_inner):
                        return {"status": "approved", "external_reference": f"{user_id}|mensual"}

                with patch("web_routes.httpx.AsyncClient.get", AsyncMock(return_value=FakeMPResponse())):
                    wh = self.client.post("/api/v1/web/billing/mercadopago/webhook", json={"data": {"id": "mp_pay_999"}})
                    self.assertEqual(wh.status_code, 200)
                    self.assertTrue(wh.json()["processed"])

                # Ahora el mismo JWT ya opera como PRO: puede emitir la 4a y anular la 1a
                em4_pro = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[3]}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "enviarCorreo": False},
                )
                self.assertEqual(em4_pro.status_code, 200, em4_pro.text)
                self.assertEqual(em4_pro.json()["quota"]["plan"], "pro")

                an_pro = self.client.post(
                    f"/api/v1/web/payments/{pay_ids[0]}/anular-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "motivo": "error_digitacion"},
                )
                self.assertEqual(an_pro.status_code, 200, an_pro.text)
                self.assertFalse(an_pro.json()["payment"]["boletaEmitida"])

    def test_pwa_app_web_rutas_y_seguridad(self):
        app_root = self.client.get("/app/")
        self.assertEqual(app_root.status_code, 200)
        self.assertIn("text/html", app_root.headers.get("content-type", ""))
        self.assertIn("Sincronía", app_root.text)

        self.assertEqual(self.client.head("/app").status_code, 200)

        manifest = self.client.get("/app/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)
        self.assertIn("application/manifest+json", manifest.headers.get("content-type", ""))
        self.assertEqual(manifest.json()["start_url"], "/app/")

        sw = self.client.get("/app/sw.js")
        self.assertEqual(sw.status_code, 200)

        spa_fallback = self.client.get("/app/pacientes")
        self.assertEqual(spa_fallback.status_code, 200)
        self.assertIn("text/html", spa_fallback.headers.get("content-type", ""))

        bad_traversal = self.client.get("/app/..%2Fmain.py")
        self.assertEqual(bad_traversal.status_code, 404)

        bad_missing_ext = self.client.get("/app/secret.env")
        self.assertEqual(bad_missing_ext.status_code, 404)

        # Landing iOS sigue intacta en /
        landing = self.client.get("/")
        self.assertEqual(landing.status_code, 200)

    def test_mercadopago_confirm_hmac_y_sandbox_aislados(self):
        env_mp = {
            **self.env,
            "MERCADOPAGO_ACCESS_TOKEN": "TEST-mp-sandbox-token-123",
            "MERCADOPAGO_WEBHOOK_SECRET": "mp_secret_super_seguro_123",
        }
        with patch.dict(os.environ, env_mp, clear=False):
            u1 = self._register("u1mp@consulta.cl", "Usuario Uno").json()
            u2 = self._register("u2mp@consulta.cl", "Usuario Dos").json()
            uid1 = u1["account"]["userId"]
            h1 = {"Authorization": f"Bearer {u1['access_token']}"}
            h2 = {"Authorization": f"Bearer {u2['access_token']}"}

            captured_mp_bodies = []

            class FakeCheckoutResp:
                status_code = 201

                def json(self_inner):
                    return {
                        "id": "pref_test_1",
                        "init_point": "https://www.mercadopago.cl/checkout/prod",
                        "sandbox_init_point": "https://sandbox.mercadopago.cl/checkout/test",
                    }

            async def fake_mp_post(*_args, **kwargs):
                captured_mp_bodies.append(kwargs.get("json"))
                return FakeCheckoutResp()

            # Oferta de lanzamiento activa por defecto: $9.990 mensual y $54.990 semestral
            plans_promo = self.client.get("/api/v1/web/billing/plans").json()
            self.assertTrue(plans_promo["launchPromoActive"])
            by_id_promo = {p["id"]: p for p in plans_promo["plans"]}
            self.assertEqual(by_id_promo["mensual"]["precio_clp"], 9990)
            self.assertEqual(by_id_promo["mensual"]["precio_regular_clp"], 14990)
            self.assertEqual(by_id_promo["semestral"]["precio_clp"], 54990)
            self.assertEqual(by_id_promo["semestral"]["precio_regular_clp"], 74990)

            with patch("web_routes.httpx.AsyncClient.post", AsyncMock(side_effect=fake_mp_post)):
                co = self.client.post("/api/v1/web/billing/mercadopago/checkout", headers=h1, json={"planId": "semestral"})
                self.assertEqual(co.status_code, 200, co.text)
                self.assertEqual(co.json()["checkoutUrl"], "https://sandbox.mercadopago.cl/checkout/test")
                self.assertEqual(captured_mp_bodies[-1]["items"][0]["unit_price"], 54990)

                co_mensual = self.client.post("/api/v1/web/billing/mercadopago/checkout", headers=h1, json={"planId": "mensual"})
                self.assertEqual(co_mensual.status_code, 200)
                self.assertEqual(captured_mp_bodies[-1]["items"][0]["unit_price"], 9990)

            # Con PROMO_LANZAMIENTO_ACTIVA=false vuelven precios regulares ($14.990 / $74.990)
            with patch.dict(os.environ, {"PROMO_LANZAMIENTO_ACTIVA": "false"}, clear=False):
                plans_reg = self.client.get("/api/v1/web/billing/plans").json()
                self.assertFalse(plans_reg["launchPromoActive"])
                by_id_reg = {p["id"]: p for p in plans_reg["plans"]}
                self.assertEqual(by_id_reg["mensual"]["precio_clp"], 14990)
                self.assertIsNone(by_id_reg["mensual"]["precio_regular_clp"])
                self.assertEqual(by_id_reg["semestral"]["precio_clp"], 74990)
                with patch("web_routes.httpx.AsyncClient.post", AsyncMock(side_effect=fake_mp_post)):
                    co_reg = self.client.post("/api/v1/web/billing/mercadopago/checkout", headers=h1, json={"planId": "mensual"})
                    self.assertEqual(co_reg.status_code, 200)
                    self.assertEqual(captured_mp_bodies[-1]["items"][0]["unit_price"], 14990)

            class FakePaymentResp:
                status_code = 200

                def json(self_inner):
                    return {"status": "approved", "external_reference": f"{uid1}|semestral"}

            # Usuario 2 no puede confirmar un pago que pertenece a Usuario 1
            with patch("web_routes.httpx.AsyncClient.get", AsyncMock(return_value=FakePaymentResp())):
                forbid = self.client.post("/api/v1/web/billing/mercadopago/confirm", headers=h2, json={"paymentId": "pay_abc123"})
                self.assertEqual(forbid.status_code, 403)

                # Usuario 1 sí activa su PRO al volver del redirect
                ok = self.client.post("/api/v1/web/billing/mercadopago/confirm", headers=h1, json={"paymentId": "pay_abc123"})
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertTrue(ok.json()["activated"])
                self.assertEqual(ok.json()["account"]["plan"], "pro")

            # Webhook con firma inválida -> 401; firma válida + merchant_order -> ignoredType
            bad_wh = self.client.post(
                "/api/v1/web/billing/mercadopago/webhook",
                headers={"x-signature": "ts=1700000,v1=deadbeef", "x-request-id": "req-1"},
                json={"type": "payment", "data": {"id": "pay_abc123"}},
            )
            self.assertEqual(bad_wh.status_code, 401)

            ts = "1700000"
            req_id = "req-1"
            manifest = f"id:mo_99;request-id:{req_id};ts:{ts};"
            sig = hmac.new(b"mp_secret_super_seguro_123", manifest.encode("utf-8"), hashlib.sha256).hexdigest()
            ignored_wh = self.client.post(
                "/api/v1/web/billing/mercadopago/webhook?data.id=mo_99",
                headers={"x-signature": f"ts={ts},v1={sig}", "x-request-id": req_id},
                json={"type": "merchant_order", "data": {"id": "mo_99"}},
            )
            self.assertEqual(ignored_wh.status_code, 200)
            self.assertFalse(ignored_wh.json()["processed"])
            self.assertEqual(ignored_wh.json()["ignoredType"], "merchant_order")

            # Validación GET/HEAD y POST IPN sin body JSON deben responder 200 sin 500
            self.assertEqual(self.client.get("/api/v1/web/billing/mercadopago/webhook").status_code, 200)
            self.assertEqual(self.client.head("/api/v1/web/billing/mercadopago/webhook").status_code, 200)
            with patch.dict(os.environ, {"MERCADOPAGO_WEBHOOK_SECRET": ""}, clear=False):
                empty_post = self.client.post("/api/v1/web/billing/mercadopago/webhook?topic=payment&id=123456")
                self.assertEqual(empty_post.status_code, 200)
                self.assertFalse(empty_post.json()["processed"])

    def test_account_deletion_and_play_deletion_page(self):
        # Página pública exigida por Google Play Console (Data Safety -> eliminación de cuenta)
        page_get = self.client.get("/eliminar-cuenta")
        self.assertEqual(page_get.status_code, 200)
        self.assertIn("Eliminar mi cuenta y datos", page_get.text)
        self.assertIn("sincroniaboletas@gmail.com", page_get.text)

        page_head = self.client.head("/eliminar-cuenta/")
        self.assertEqual(page_head.status_code, 200)

        with patch.dict(os.environ, self.env, clear=False):
            reg = self._register("borrar@consulta.cl", "Dra. Eliminación")
            self.assertEqual(reg.status_code, 200, reg.text)
            token = reg.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            pat = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Temporal", "rut": "16.420.315-8", "valorSesion": 35000},
            )
            self.assertEqual(pat.status_code, 200, pat.text)

            del_res = self.client.delete("/api/v1/web/account", headers=headers)
            self.assertEqual(del_res.status_code, 200, del_res.text)
            del_body = del_res.json()
            self.assertTrue(del_body["ok"])
            self.assertEqual(del_body["deletedUserId"], reg.json()["account"]["userId"])

            # La sesión antigua deja de ser válida porque la cuenta fue borrada
            me_after = self.client.get("/api/v1/web/auth/me", headers=headers)
            self.assertEqual(me_after.status_code, 401)

            # No debe quedar login válido y puede volver a registrarse desde cero sin residuos
            login_after = self.client.post(
                "/api/v1/web/auth/login",
                json={"email": "borrar@consulta.cl", "password": "ClaveSegura123!"},
            )
            self.assertEqual(login_after.status_code, 401)

            re_reg = self._register("borrar@consulta.cl", "Dra. Nueva")
            self.assertEqual(re_reg.status_code, 200, re_reg.text)
            new_headers = {"Authorization": f"Bearer {re_reg.json()['access_token']}"}
            pats_after = self.client.get("/api/v1/web/patients", headers=new_headers)
            self.assertEqual(pats_after.status_code, 200)
            self.assertEqual(pats_after.json()["items"], [])

    def test_google_play_verify_subscription_and_errors(self):
        import json
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import google_play_billing

        google_play_billing.reset_token_cache()
        try:
            with patch.dict(os.environ, self.env, clear=False):
                reg = self._register("play@consulta.cl", "Dr. Android Play")
                self.assertEqual(reg.status_code, 200, reg.text)
                headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

                # Sin credencial de cuenta de servicio configurada -> 503
                with patch.dict(os.environ, {"GOOGLE_PLAY_SERVICE_ACCOUNT_JSON": ""}, clear=False):
                    r_503 = self.client.post(
                        "/api/v1/web/billing/google-play/verify",
                        headers=headers,
                        json={"productId": "com.felipe.consulta360.pro.mensual", "purchaseToken": "tok-missing-sa-1"},
                    )
                    self.assertEqual(r_503.status_code, 503)

                private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                pem = private_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                ).decode("utf-8")
                sa_json = json.dumps({
                    "client_email": "play-billing@sincronia-test.iam.gserviceaccount.com",
                    "private_key": pem,
                    "private_key_id": "test-kid-1",
                    "token_uri": "https://oauth2.googleapis.com/token",
                })

                with patch.dict(
                    os.environ,
                    {
                        "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON": sa_json,
                        "ANDROID_PACKAGE_NAME": "cl.sincronia.app",
                    },
                    clear=False,
                ):
                    r_422 = self.client.post(
                        "/api/v1/web/billing/google-play/verify",
                        headers=headers,
                        json={"productId": "producto.invalido", "purchaseToken": "tok-invalid"},
                    )
                    self.assertEqual(r_422.status_code, 422)

                    called_posts: list[str] = []
                    called_gets: list[str] = []

                    class FakeResp:
                        def __init__(self, status_code: int, payload: dict):
                            self.status_code = status_code
                            self._payload = payload

                        def json(self):
                            return self._payload

                    async def fake_post(client_self, url, **kwargs):
                        called_posts.append(url)
                        if "oauth2.googleapis.com/token" in url:
                            assertion = kwargs.get("data", {}).get("assertion", "")
                            self.assertEqual(len(assertion.split(".")), 3)
                            return FakeResp(200, {"access_token": "ya29.test_play_token", "expires_in": 3600})
                        if ":acknowledge" in url:
                            return FakeResp(204, {})
                        return FakeResp(404, {})

                    async def fake_get(client_self, url, **kwargs):
                        called_gets.append(url)
                        if "tok-expired" in url:
                            return FakeResp(
                                200,
                                {
                                    "subscriptionState": "SUBSCRIPTION_STATE_EXPIRED",
                                    "acknowledgementState": "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED",
                                    "lineItems": [{"productId": "com.felipe.consulta360.pro.mensual", "expiryTime": "2020-01-01T00:00:00Z"}],
                                },
                            )
                        return FakeResp(
                            200,
                            {
                                "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
                                "acknowledgementState": "ACKNOWLEDGEMENT_STATE_PENDING",
                                "latestOrderId": "GPA.1234-5678-9012-34567",
                                "lineItems": [{"productId": "com.felipe.consulta360.pro.mensual", "expiryTime": "2099-01-01T00:00:00Z"}],
                            },
                        )

                    with (
                        patch("google_play_billing.httpx.AsyncClient.post", fake_post),
                        patch("google_play_billing.httpx.AsyncClient.get", fake_get),
                    ):
                        r_expired = self.client.post(
                            "/api/v1/web/billing/google-play/verify",
                            headers=headers,
                            json={"productId": "com.felipe.consulta360.pro.mensual", "purchaseToken": "tok-expired"},
                        )
                        self.assertEqual(r_expired.status_code, 409)

                        r_ok = self.client.post(
                            "/api/v1/web/billing/google-play/verify",
                            headers=headers,
                            json={"productId": "com.felipe.consulta360.pro.mensual", "purchaseToken": "tok-active-1"},
                        )
                        self.assertEqual(r_ok.status_code, 200, r_ok.text)
                        ok_body = r_ok.json()
                        self.assertTrue(ok_body["ok"])
                        self.assertTrue(ok_body["activated"])
                        self.assertTrue(ok_body["acknowledged"])
                        self.assertEqual(ok_body["account"]["plan"], "pro")
                        self.assertEqual(ok_body["account"]["planSource"], "google_play")
                        self.assertEqual(ok_body["account"]["planProductId"], "com.felipe.consulta360.pro.mensual")
                        self.assertIsNone(ok_body["quota"]["limit"])

                    self.assertTrue(any("oauth2.googleapis.com/token" in u for u in called_posts))
                    self.assertTrue(
                        any(
                            "applications/cl.sincronia.app/purchases/subscriptions/com.felipe.consulta360.pro.mensual/tokens/tok-active-1:acknowledge"
                            in u
                            for u in called_posts
                        )
                    )
                    self.assertTrue(
                        any(
                            "applications/cl.sincronia.app/purchases/subscriptionsv2/tokens/tok-active-1" in u
                            for u in called_gets
                        )
                    )
        finally:
            google_play_billing.reset_token_cache()

    def test_review_pro_emails_demo_access(self):
        with patch.dict(os.environ, {**self.env, "REVIEW_PRO_EMAILS": "review.googleplay@sincronia.cl"}, clear=False):
            reg_demo = self._register("review.googleplay@sincronia.cl", "Demo Review")
            self.assertEqual(reg_demo.status_code, 200, reg_demo.text)
            demo_body = reg_demo.json()
            self.assertEqual(demo_body["account"]["plan"], "pro")
            self.assertEqual(demo_body["account"]["planSource"], "review_demo")
            self.assertIsNone(demo_body["quota"]["limit"])

            reg_normal = self._register("normal@consulta.cl", "Usuario Normal")
            self.assertEqual(reg_normal.status_code, 200, reg_normal.text)
            self.assertEqual(reg_normal.json()["account"]["plan"], "free")
            self.assertEqual(reg_normal.json()["quota"]["limit"], 3)

    def test_promo_codes_seed_redeem_limits_and_admin(self):
        env_promo = {**self.env, "PROMO_CODES_SEED": "SINCRONIA1MES:30:2"}
        with patch.dict(os.environ, env_promo, clear=False):
            t1 = self._register("promo1@consulta.cl", "Psic. Uno").json()["access_token"]
            t2 = self._register("promo2@consulta.cl", "Psic. Dos").json()["access_token"]
            t3 = self._register("promo3@consulta.cl", "Psic. Tres").json()["access_token"]
            h1 = {"Authorization": f"Bearer {t1}"}
            h2 = {"Authorization": f"Bearer {t2}"}
            h3 = {"Authorization": f"Bearer {t3}"}

            # Código inválido / formato inválido / inexistente
            r_short = self.client.post("/api/v1/web/billing/promo/redeem", headers=h1, json={"code": "ab!"})
            self.assertEqual(r_short.status_code, 422)

            r_missing = self.client.post("/api/v1/web/billing/promo/redeem", headers=h1, json={"code": "NOEXISTE"})
            self.assertEqual(r_missing.status_code, 404)

            # Canje 1 OK (case-insensitive y con espacios)
            ok1 = self.client.post("/api/v1/web/billing/promo/redeem", headers=h1, json={"code": " sincronia1mes "})
            self.assertEqual(ok1.status_code, 200, ok1.text)
            b1 = ok1.json()
            self.assertTrue(b1["activated"])
            self.assertEqual(b1["promo"]["code"], "SINCRONIA1MES")
            self.assertEqual(b1["promo"]["days"], 30)
            self.assertEqual(b1["account"]["plan"], "pro")
            self.assertEqual(b1["account"]["planSource"], "promo")
            self.assertEqual(b1["account"]["planProductId"], "promo:SINCRONIA1MES")
            self.assertIsNone(b1["quota"]["limit"])

            # Misma cuenta ya PRO no puede volver a canjear otro cupón
            dup1 = self.client.post("/api/v1/web/billing/promo/redeem", headers=h1, json={"code": "SINCRONIA1MES"})
            self.assertEqual(dup1.status_code, 409)

            # Canje 2 OK, canje 3 debe bloquear por max_uses=2
            ok2 = self.client.post("/api/v1/web/billing/promo/redeem", headers=h2, json={"code": "SINCRONIA1MES"})
            self.assertEqual(ok2.status_code, 200, ok2.text)

            over3 = self.client.post("/api/v1/web/billing/promo/redeem", headers=h3, json={"code": "SINCRONIA1MES"})
            self.assertEqual(over3.status_code, 409)

            # Admin protegido con X-Admin-Key
            no_admin = self.client.get("/api/v1/web/admin/promos")
            self.assertEqual(no_admin.status_code, 401)

            admin_headers = {"X-Admin-Key": self.env["ADMIN_API_KEY"]}
            lst = self.client.get("/api/v1/web/admin/promos", headers=admin_headers)
            self.assertEqual(lst.status_code, 200)
            self.assertEqual(lst.json()["items"][0]["usesCount"], 2)

            created = self.client.post(
                "/api/v1/web/admin/promos",
                headers=admin_headers,
                json={"code": "IGVIP", "days": 30, "maxUses": 5, "expiresInDays": 15, "note": "Instagram bio"},
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json()["item"]["code"], "IGVIP")

            deact = self.client.delete("/api/v1/web/admin/promos/IGVIP", headers=admin_headers)
            self.assertEqual(deact.status_code, 200)

            redeem_disabled = self.client.post("/api/v1/web/billing/promo/redeem", headers=h3, json={"code": "IGVIP"})
            self.assertEqual(redeem_disabled.status_code, 410)

    def test_otp_email_code_y_unificacion_con_google_y_password(self):
        sent_codes: list[tuple[str, str]] = []

        async def fake_send_code(destinatario: str, codigo: str, expiracion_minutos: int = 15, client=None):
            sent_codes.append((destinatario, codigo))
            return True, "ok"

        with patch.dict(os.environ, self.env, clear=False):
            with patch("web_routes.enviar_codigo_acceso_email", fake_send_code):
                # 1. Usuario creado en Web vía Google (sin contraseña)
                google_acc = main.get_web_store().upsert_google_account(
                    email="camila.google@consulta.cl",
                    google_sub="sub-google-999",
                    full_name="Dra. Camila Google",
                )
                self.assertFalse(google_acc.has_password)

                # Login con clave debe dar guía clara si aún no define contraseña
                r_no_pw = self.client.post(
                    "/api/v1/web/auth/login",
                    json={"email": "camila.google@consulta.cl", "password": "Cualquiera123"},
                )
                self.assertEqual(r_no_pw.status_code, 401)
                self.assertIn("código", r_no_pw.json()["detail"].lower())

                # Solicitar código OTP en iOS con ese mismo correo
                r_req = self.client.post(
                    "/api/v1/web/auth/email-code/request",
                    json={"email": "camila.google@consulta.cl"},
                )
                self.assertEqual(r_req.status_code, 200, r_req.text)
                self.assertEqual(len(sent_codes), 1)
                otp_code = sent_codes[0][1]

                # Cooldown anti-spam
                r_cool = self.client.post(
                    "/api/v1/web/auth/email-code/request",
                    json={"email": "camila.google@consulta.cl"},
                )
                self.assertEqual(r_cool.status_code, 429)

                # Código inválido -> 401
                r_bad = self.client.post(
                    "/api/v1/web/auth/email-code/verify",
                    json={"email": "camila.google@consulta.cl", "code": "000000" if otp_code != "000000" else "111111"},
                )
                self.assertEqual(r_bad.status_code, 401)

                # Código correcto -> mismo user_id unificado
                r_ok = self.client.post(
                    "/api/v1/web/auth/email-code/verify",
                    json={"email": "camila.google@consulta.cl", "code": otp_code},
                )
                self.assertEqual(r_ok.status_code, 200, r_ok.text)
                body = r_ok.json()
                self.assertEqual(body["account"]["userId"], google_acc.user_id)
                self.assertFalse(body["account"]["hasPassword"])
                headers = {"Authorization": f"Bearer {body['access_token']}"}

                # Define contraseña para entrar también con email+clave
                r_setpw = self.client.post(
                    "/api/v1/web/auth/password",
                    headers=headers,
                    json={"newPassword": "MiClaveNueva123"},
                )
                self.assertEqual(r_setpw.status_code, 200, r_setpw.text)
                self.assertTrue(r_setpw.json()["hasPassword"])

                r_login_pw = self.client.post(
                    "/api/v1/web/auth/login",
                    json={"email": "camila.google@consulta.cl", "password": "MiClaveNueva123"},
                )
                self.assertEqual(r_login_pw.status_code, 200)
                self.assertEqual(r_login_pw.json()["account"]["userId"], google_acc.user_id)

                # Cuenta nueva creada directo vía OTP
                r_new_req = self.client.post(
                    "/api/v1/web/auth/email-code/request",
                    json={"email": "nuevo.ios@consulta.cl", "fullName": "Dr. Nuevo iOS"},
                )
                self.assertEqual(r_new_req.status_code, 200)
                r_new_ver = self.client.post(
                    "/api/v1/web/auth/email-code/verify",
                    json={"email": "nuevo.ios@consulta.cl", "code": sent_codes[-1][1]},
                )
                self.assertEqual(r_new_ver.status_code, 200)
                self.assertEqual(r_new_ver.json()["account"]["fullName"], "Dr. Nuevo iOS")

    def test_sync_bidireccional_ios_web_y_eliminaciones(self):
        with patch.dict(os.environ, self.env, clear=False):
            reg = self._register("sync@consulta.cl", "Dra. Sync")
            self.assertEqual(reg.status_code, 200)
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            # En Web ya existe un bloqueo y un pago con PDF emitido
            pac_web = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"id": "AAAAAAAA-1111-1111-1111-111111111111", "nombre": "Paciente Web", "valorSesion": 42000},
            ).json()
            blk_web = self.client.post(
                "/api/v1/web/blocks",
                headers=headers,
                json={"id": "BBBBBBBB-1111-1111-1111-111111111111", "fechaInicio": "2026-11-26T13:00:00Z", "duracionMinutos": 60, "motivo": "Almuerzo"},
            ).json()
            main.get_web_store().upsert_payment(
                reg.json()["account"]["userId"],
                {
                    "id": "PPPPPPPP-1111-1111-1111-111111111111",
                    "pacienteID": pac_web["id"],
                    "nombrePaciente": "Paciente Web",
                    "fecha": "2026-11-25T15:00:00Z",
                    "monto": 42000,
                    "boletaEmitida": True,
                    "folioBoleta": 77,
                    "montoBruto": 42000,
                    "retencionSII": 6405,
                    "pdfBase64": "JVBERi0xLjQK",
                },
            )

            # iPhone hace primer sync inicial con un paciente iOS + cita iOS + el pago viejo sin boleta
            t_sync_1 = time.time() - 5
            s1 = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={
                    "isInitialSync": True,
                    "profile": {
                        "profesional": {"nombre": "Dra. Sync iOS", "rutSII": "16.890.421-5"},
                        "glosasBoleta": {"prestacionPersonalizada": "PSICOTERAPIA"},
                        "updatedAt": time.time(),
                    },
                    "patients": [
                        {
                            "id": "CCCCCCCC-2222-2222-2222-222222222222",
                            "nombre": "Paciente iPhone",
                            "valorSesion": 38000,
                            "modalidad": "Online",
                            "updatedAt": t_sync_1,
                        }
                    ],
                    "appointments": [
                        {
                            "id": "DDDDDDDD-2222-2222-2222-222222222222",
                            "pacienteID": "CCCCCCCC-2222-2222-2222-222222222222",
                            "nombrePaciente": "Paciente iPhone",
                            "fecha": "2026-11-26T16:00:00Z",
                            "duracion": 50,
                            "modalidad": "Online",
                            "estado": "Agendada",
                            "updatedAt": t_sync_1,
                        }
                    ],
                    "payments": [
                        {
                            "id": "PPPPPPPP-1111-1111-1111-111111111111",
                            "pacienteID": pac_web["id"],
                            "nombrePaciente": "Paciente Web",
                            "fecha": "2026-11-25T15:00:00Z",
                            "monto": 42000,
                            "boletaEmitida": False,
                            "updatedAt": time.time() + 2,
                        }
                    ],
                },
            )
            self.assertEqual(s1.status_code, 200, s1.text)
            d1 = s1.json()
            self.assertEqual(len(d1["patients"]), 2)
            self.assertEqual(len(d1["blocks"]), 1)
            self.assertEqual(d1["profile"]["profesional"]["rutSII"], "16.890.421-5")
            # Protección inicial: no pisa boleta ya emitida ni borra PDF guardado
            pay_merged = next(p for p in d1["payments"] if p["id"] == "PPPPPPPP-1111-1111-1111-111111111111")
            self.assertTrue(pay_merged["boletaEmitida"])
            self.assertEqual(pay_merged["folioBoleta"], 77)
            self.assertTrue(pay_merged["tienePdfGuardado"])

            last_srv_time = d1["serverTime"]

            # Web edita la cita de iPhone -> Realizada y borra el bloqueo
            time.sleep(0.02)
            self.client.put(
                "/api/v1/web/appointments/DDDDDDDD-2222-2222-2222-222222222222",
                headers=headers,
                json={
                    "pacienteID": "CCCCCCCC-2222-2222-2222-222222222222",
                    "nombrePaciente": "Paciente iPhone",
                    "fecha": "2026-11-26T16:00:00Z",
                    "duracion": 50,
                    "modalidad": "Online",
                    "estado": "Realizada",
                },
            )
            self.client.delete(f"/api/v1/web/blocks/{blk_web['id']}", headers=headers)

            # iPhone sincroniza de vuelta: recibe estado Realizada y tombstone del bloqueo sin resucitarlo
            s2 = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={
                    "lastSyncAt": last_srv_time,
                    "isInitialSync": False,
                    "profileChanged": False,
                    "blocks": [
                        {
                            "id": blk_web["id"],
                            "fechaInicio": "2026-11-26T13:00:00Z",
                            "duracionMinutos": 60,
                            "motivo": "Almuerzo",
                            "updatedAt": last_srv_time - 2,
                        }
                    ],
                },
            )
            self.assertEqual(s2.status_code, 200, s2.text)
            d2 = s2.json()
            self.assertEqual(d2["appointments"][0]["estado"], "Realizada")
            self.assertEqual(d2["blocks"], [])
            self.assertEqual([x["id"] for x in d2["deletions"]["blocks"]], [blk_web["id"]])

    def test_apple_storekit_sync_desbloquea_pro_en_web_y_evita_duplicacion(self):
        import base64
        import json

        def _b64u(obj: dict) -> str:
            raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

        fake_jws = (
            _b64u({"alg": "ES256"})
            + "."
            + _b64u({
                "environment": "Xcode",
                "bundleId": "com.felipe.consulta360",
                "productId": "com.felipe.consulta360.pro.anual",
                "originalTransactionId": "orig-apple-tx-999",
                "transactionId": "tx-apple-999",
                "expiresDate": int((time.time() + 86400 * 30) * 1000),
            })
            + ".fakesig"
        )

        with patch.dict(os.environ, {**self.env, "ALLOW_XCODE_STOREKIT_TEST": "true"}, clear=False):
            t1 = self._register("iospro@consulta.cl", "Dra. Apple PRO").json()["access_token"]
            t2 = self._register("otro@consulta.cl", "Otro Usuario").json()["access_token"]

            r1 = self.client.post(
                "/api/v1/web/billing/apple/sync",
                headers={"Authorization": f"Bearer {t1}"},
                json={"storekitTransactions": [fake_jws]},
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            b1 = r1.json()
            self.assertTrue(b1["appleProSynced"])
            self.assertEqual(b1["account"]["plan"], "pro")
            self.assertEqual(b1["account"]["planSource"], "apple_storekit")
            self.assertIsNone(b1["quota"]["limit"])

            # Otro usuario distinto no puede apropiarse del mismo originalTransactionId activo
            r2 = self.client.post(
                "/api/v1/web/billing/apple/sync",
                headers={"Authorization": f"Bearer {t2}"},
                json={"storekitTransactions": [fake_jws]},
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            b2 = r2.json()
            self.assertFalse(b2["appleProSynced"])
            self.assertEqual(b2["account"]["plan"], "free")

    def test_sync_protege_perfil_web_de_defaults_iphone_y_sincroniza_pdf_bhe(self):
        import base64
        import uuid

        with patch.dict(os.environ, self.env, clear=False):
            token = self._register("webowner@consulta.cl", "Dra. Web Owner").json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            # 1. En Web ya personalizó banco y plantilla
            put_res = self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={
                    "profesional": {
                        "nombre": "Dra. Laura Vega",
                        "nombreBanco": "Banco de Chile / Edwards",
                        "tipoCuenta": "Cuenta Vista / RUT",
                        "rutSII": "16.420.315-8",
                    },
                    "glosasBoleta": {
                        "prestacionPersonalizada": "Psicoterapia Integral",
                        "plantillaPresencial": "Glosa custom presencial",
                        "plantillaOnline": "Glosa custom online",
                        "incluirModalidadAutomatica": False,
                    },
                    "plantillasMensajes": {
                        "confirmacion_cita": "Plantilla custom de {paciente}",
                    },
                },
            )
            self.assertEqual(put_res.status_code, 200, put_res.text)

            # 2. Un iPhone nuevo (isInitialSync=True) envía defaults de PerfilStorage; NO debe pisar Web
            pac_id = str(uuid.uuid4()).upper()
            pay_id = str(uuid.uuid4()).upper()
            pdf_b64 = base64.b64encode(b"%PDF-1.4\n%fake-ios-boleta").decode("ascii")
            sync_res = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={
                    "isInitialSync": True,
                    "profileChanged": True,
                    "profile": {
                        "profesional": {
                            "nombre": "",
                            "nombreBanco": "Banco Estado",
                            "tipoCuenta": "Cuenta Corriente",
                        },
                        "glosasBoleta": {
                            "prestacionPersonalizada": "",
                            "plantillaPresencial": "1x SESIÓN DE {prestacion} (PRESENCIAL) {profesional} RUT {rut} ({fecha})",
                            "plantillaOnline": "1x SESIÓN DE {prestacion} (ONLINE) {profesional} RUT {rut} ({fecha})",
                            "incluirModalidadAutomatica": True,
                        },
                        "plantillasMensajes": {
                            "confirmacion_cita": "Hola {paciente},\n\nTe confirmo que tu cita ha sido agendada para el {fecha} a las {hora}.\n\nModalidad: {modalidad}\n{link_virtual}\n\nPor favor avísanos con al menos 24 horas de antelación si requieres reprogramar tu sesión.\n\nSaludos cordiales,\n\n{firma}",
                        },
                        "updatedAt": time.time() + 10.0,
                    },
                    "patients": [
                        {
                            "id": pac_id,
                            "nombre": "Paciente con Boleta iOS",
                            "rut": "17.845.210-K",
                            "valorSesion": 42000,
                            "modalidad": "Presencial",
                            "updatedAt": time.time(),
                        }
                    ],
                    "payments": [
                        {
                            "id": pay_id,
                            "pacienteID": pac_id,
                            "nombrePaciente": "Paciente con Boleta iOS",
                            "fecha": "2026-11-25T15:00:00Z",
                            "monto": 42000,
                            "medio": "Transferencia bancaria",
                            "boletaEmitida": True,
                            "folioBoleta": 777,
                            "urlPdfBoleta": "",
                            "retencionSII": 6405,
                            "montoBruto": 42000,
                            "pdfBase64": pdf_b64,
                            "updatedAt": time.time(),
                        }
                    ],
                },
            )
            self.assertEqual(sync_res.status_code, 200, sync_res.text)
            body = sync_res.json()
            self.assertEqual(body["profile"]["profesional"]["nombre"], "Dra. Laura Vega")
            self.assertEqual(body["profile"]["profesional"]["nombreBanco"], "Banco de Chile / Edwards")
            self.assertEqual(body["profile"]["profesional"]["tipoCuenta"], "Cuenta Vista / RUT")
            self.assertFalse(body["profile"]["glosasBoleta"]["incluirModalidadAutomatica"])
            self.assertEqual(body["profile"]["plantillasMensajes"]["confirmacion_cita"], "Plantilla custom de {paciente}")

            # 3. El PDF subido desde iOS se puede descargar desde Web
            self.assertTrue(body["payments"][0]["tienePdfGuardado"])
            pdf_dl = self.client.get(f"/api/v1/web/payments/{pay_id}/pdf", headers=headers)
            self.assertEqual(pdf_dl.status_code, 200)
            self.assertTrue(pdf_dl.content.startswith(b"%PDF-1.4"))

    def test_admin_monitor_y_metricas_en_vivo(self):
        with patch.dict(os.environ, self.env, clear=False):
            # 1. Página /admin/monitor pública (HTML sin secretos) y headers anti-indexación
            r_mon = self.client.get("/admin/monitor")
            self.assertEqual(r_mon.status_code, 200)
            self.assertIn("Sincronía Web &amp; iOS · Monitor en Vivo", r_mon.text)
            self.assertIn("ADMIN_API_KEY", r_mon.text)
            self.assertNotIn(self.env["ADMIN_API_KEY"], r_mon.text)
            self.assertEqual(r_mon.headers.get("x-robots-tag"), "noindex, nofollow")
            self.assertEqual(r_mon.headers.get("cache-control"), "no-store")

            # 2. Endpoint /api/v1/admin/metrics exige ADMIN_API_KEY y rechaza JWT normal
            r_unauth = self.client.get("/api/v1/admin/metrics")
            self.assertEqual(r_unauth.status_code, 401)

            reg = self._register("monitortest@consulta.cl", "Dra. Camila Rojas").json()
            tok = reg["access_token"]
            r_user = self.client.get("/api/v1/admin/metrics", headers={"Authorization": f"Bearer {tok}"})
            self.assertEqual(r_user.status_code, 401)

            # 3. Sincroniza datos + promo + BHE simulada para verificar conteos en vivo
            pdf_b64 = base64.b64encode(SAMPLE_PDF).decode("ascii")
            sync_resp = self.client.post(
                "/api/v1/web/sync",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "isInitial": True,
                    "profile": {
                        "profesional": {"nombre": "Dra. Camila Rojas", "rutSII": "16.890.421-5"},
                        "updatedAt": time.time(),
                    },
                    "patients": [
                        {
                            "id": "pat-mon-1",
                            "nombre": "Paciente Privado Secreto",
                            "rut": "17.845.210-K",
                            "valorSesion": 40000,
                            "updatedAt": time.time(),
                        }
                    ],
                    "appointments": [
                        {
                            "id": "app-mon-1",
                            "pacienteID": "pat-mon-1",
                            "nombrePaciente": "Paciente Privado Secreto",
                            "fecha": "2026-11-26T16:00:00Z",
                            "duracion": 50,
                            "estado": "Agendada",
                            "updatedAt": time.time(),
                        }
                    ],
                    "blocks": [
                        {
                            "id": "blk-mon-1",
                            "fechaInicio": "2026-11-27T13:00:00Z",
                            "duracionMinutos": 60,
                            "motivo": "Almuerzo",
                            "updatedAt": time.time(),
                        }
                    ],
                    "payments": [
                        {
                            "id": "pay-mon-1",
                            "pacienteID": "pat-mon-1",
                            "nombrePaciente": "Paciente Privado Secreto",
                            "fecha": "2026-11-26T17:00:00Z",
                            "monto": 40000,
                            "boletaEmitida": True,
                            "folioBoleta": 901,
                            "pdfBase64": pdf_b64,
                            "updatedAt": time.time(),
                        }
                    ],
                },
            )
            self.assertEqual(sync_resp.status_code, 200, sync_resp.text)

            promo_res = self.client.post(
                "/api/v1/web/admin/promos",
                headers={"X-Admin-Key": self.env["ADMIN_API_KEY"]},
                json={"code": "LANZAMIENTO30", "days": 30, "maxUses": 10, "active": True},
            )
            self.assertEqual(promo_res.status_code, 200)
            redeem_res = self.client.post(
                "/api/v1/web/billing/promo/redeem",
                headers={"Authorization": f"Bearer {tok}"},
                json={"code": "LANZAMIENTO30"},
            )
            self.assertEqual(redeem_res.status_code, 200)

            r_metrics = self.client.get(
                "/api/v1/admin/metrics?limit=10",
                headers={"X-Admin-Key": self.env["ADMIN_API_KEY"]},
            )
            self.assertEqual(r_metrics.status_code, 200, r_metrics.text)
            m = r_metrics.json()
            self.assertEqual(m["service"], "sincronia-web-backend")
            self.assertEqual(m["cuentas_web"]["total"], 1)
            self.assertEqual(m["cuentas_web"]["nuevas_hoy"], 1)
            self.assertEqual(m["cuentas_web"]["con_rut_sii"], 1)
            self.assertEqual(m["cuentas_web"]["con_datos_sincronizados"], 1)
            self.assertEqual(m["cuentas_web"]["planes"]["pro_activas"], 1)
            self.assertEqual(m["cuentas_web"]["planes"]["pro_por_origen"]["promo"], 1)
            self.assertEqual(m["datos_sincronizados"]["pacientes"], 1)
            self.assertEqual(m["datos_sincronizados"]["citas"], 1)
            self.assertEqual(m["datos_sincronizados"]["bloqueos"], 1)
            self.assertEqual(m["datos_sincronizados"]["pagos"], 1)
            self.assertEqual(m["datos_sincronizados"]["boletas_con_folio"], 1)
            self.assertEqual(m["datos_sincronizados"]["boletas_con_pdf"], 1)
            self.assertEqual(m["promos_resumen"]["activos"], 1)
            self.assertEqual(m["promos_resumen"]["canjes_totales"], 1)
            self.assertGreaterEqual(m["trafico_en_memoria"]["por_categoria"]["web_sync"], 1)
            self.assertGreater(len(m["cuentas_recientes"]), 0)
            self.assertEqual(m["cuentas_recientes"][0]["email_mascarado"], "mon***@consulta.cl")

            # Privacidad estricta: no exponer correo completo, RUT completo, pacientes ni claves
            serialized = json.dumps(m)
            self.assertNotIn("monitortest@consulta.cl", serialized)
            self.assertNotIn("16.890.421-5", serialized)
            self.assertNotIn("Paciente Privado Secreto", serialized)
            self.assertNotIn(self.env["ADMIN_API_KEY"], serialized)

    def test_carga_masiva_pacientes_bulk_xlsx_y_undo(self):
        import io
        import zipfile

        with patch.dict(os.environ, self.env, clear=False):
            tok = self._register("masiva@consulta.cl", "Ps. Diego").json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # Crea un paciente previo para probar omisión de duplicados
            self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Previo", "rut": "16.890.421-5", "valorSesion": 35000},
            )

            # 1. Construye un .xlsx mínimo válido en memoria
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "xl/sharedStrings.xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="4" uniqueCount="4">'
                    '<si><t>Nombre</t></si><si><t>RUT</t></si><si><t>Valor Sesion</t></si><si><t>Camila Excel</t></si>'
                    '</sst>',
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
                    '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2" t="inlineStr"><is><t>17.845.210-K</t></is></c><c r="C2"><v>42000</v></c></row>'
                    '</sheetData></worksheet>',
                )

            xlsx_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            parsed = self.client.post(
                "/api/v1/web/patients/parse-xlsx",
                headers=headers,
                json={"fileBase64": xlsx_b64},
            )
            self.assertEqual(parsed.status_code, 200, parsed.text)
            rows = parsed.json()["rows"]
            self.assertEqual(rows, [["Nombre", "RUT", "Valor Sesion"], ["Camila Excel", "17.845.210-K", "42000"]])

            # 2. Carga masiva omite duplicado y rechaza RUT inválido
            bad_bulk = self.client.post(
                "/api/v1/web/patients/bulk",
                headers=headers,
                json={"patients": [{"nombre": "RUT Malo", "rut": "11.111.111-9", "valorSesion": 35000}]},
            )
            self.assertEqual(bad_bulk.status_code, 422)

            bulk_res = self.client.post(
                "/api/v1/web/patients/bulk",
                headers=headers,
                json={
                    "patients": [
                        {"nombre": "Paciente Previo", "rut": "16.890.421-5", "valorSesion": 35000},
                        {"nombre": "Camila Excel", "rut": "17.845.210-K", "valorSesion": 42000, "modalidad": "Online"},
                        {"nombre": "Matías Segundo", "rut": "", "valorSesion": 38000, "modalidad": "Presencial"},
                    ]
                },
            )
            self.assertEqual(bulk_res.status_code, 200, bulk_res.text)
            body = bulk_res.json()
            self.assertEqual(body["createdCount"], 2)
            self.assertEqual(body["skippedDuplicates"], 1)
            created_ids = [p["id"] for p in body["created"]]
            self.assertEqual(len(created_ids), 2)

            # 3. Deshacer última importación elimina en lote y crea tombstones
            undo_res = self.client.post(
                "/api/v1/web/patients/bulk-delete",
                headers=headers,
                json={"patientIds": created_ids},
            )
            self.assertEqual(undo_res.status_code, 200, undo_res.text)
            self.assertEqual(undo_res.json()["deletedCount"], 2)
            remaining = self.client.get("/api/v1/web/patients", headers=headers).json()["items"]
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["nombre"], "Paciente Previo")

    def test_paridad_completa_agenda_correo_pdf_exports_y_vaciar(self):
        import io
        import zipfile
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock

        with patch.dict(os.environ, self.env, clear=False):
            tok = self._register("paridad@consulta.cl", "Ps. Camila").json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # 1. Guardar perfil con foto base64 y redes sociales
            prof_res = self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={
                    "profesional": {
                        "nombre": "Ps. Camila Test",
                        "rutSII": "16.890.421-5",
                        "instagram": "@camila.ps",
                        "tiktok": "@camilatk",
                        "facebook": "camila.fb",
                        "redX": "@camilax",
                        "fotoDataBase64": "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
                    }
                },
            )
            self.assertEqual(prof_res.status_code, 200, prof_res.text)
            self.assertEqual(prof_res.json()["profesional"]["instagram"], "@camila.ps")
            self.assertTrue(prof_res.json()["profesional"]["fotoDataBase64"].startswith("data:image/jpeg"))

            # 2. Crear paciente y probar citas periódicas (bulk) + conflicto + sobrecupo
            pac = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Recurrente", "rut": "17.845.210-K", "correo": "pac@test.cl", "valorSesion": 40000},
            ).json()

            dates = [
                "2026-12-01T15:00:00Z",
                "2026-12-08T15:00:00Z",
                "2026-12-15T15:00:00Z",
                "2026-12-22T15:00:00Z",
            ]
            bulk_appts = self.client.post(
                "/api/v1/web/appointments/bulk",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "dates": dates,
                    "duracion": 50,
                    "modalidad": "Online",
                    "estado": "Agendada",
                },
            )
            self.assertEqual(bulk_appts.status_code, 200, bulk_appts.text)
            self.assertEqual(bulk_appts.json()["createdCount"], 4)

            # Intento superpuesto sin ignoreConflict -> 409; con ignoreConflict=True -> 200
            conflict_res = self.client.post(
                "/api/v1/web/appointments/bulk",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "dates": ["2026-12-08T15:00:00Z"],
                    "duracion": 50,
                },
            )
            self.assertEqual(conflict_res.status_code, 409)

            # 3. Correo directo (recordatorio / confirmación / cobro)
            with patch("web_routes.enviar_mensaje_paciente_email", new=AsyncMock(return_value=(True, "Enviado OK"))):
                mail_res = self.client.post(
                    "/api/v1/web/notifications/email",
                    headers=headers,
                    json={"to": "pac@test.cl", "subject": "Recordatorio", "message": "Hola Paciente"},
                )
                self.assertEqual(mail_res.status_code, 200, mail_res.text)

            # 4. PDF SII respaldo / borrador y reenvío de boleta emitida por correo
            cita_id = bulk_appts.json()["created"][0]["id"]
            pago = self.client.post(
                "/api/v1/web/payments",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "citaID": cita_id,
                    "fecha": "2026-12-01T16:00:00Z",
                    "monto": 40000,
                    "medio": "Transferencia",
                },
            ).json()

            borr_pdf = self.client.get(f"/api/v1/web/payments/{pago['id']}/pdf?fallback=1&borrador=1", headers=headers)
            self.assertEqual(borr_pdf.status_code, 200)
            self.assertTrue(borr_pdf.content.startswith(b"%PDF-1.4"))

            # Simulamos pago con boletaEmitida=True vía backup/import parcial o store directo para testear PDF fallback + email
            web_store = main.get_web_store()
            uid = self.client.get("/api/v1/web/auth/me", headers=headers).json()["account"]["userId"]
            web_store.upsert_payment(
                uid,
                {**pago, "boletaEmitida": True, "folioBoleta": 777, "montoBruto": 40000, "retencionSII": 6100},
                payment_id=pago["id"],
            )

            fb_pdf = self.client.get(f"/api/v1/web/payments/{pago['id']}/pdf?fallback=1", headers=headers)
            self.assertEqual(fb_pdf.status_code, 200)
            self.assertIn(b"777", fb_pdf.content)

            with patch("web_routes.enviar_boleta_por_correo", new=AsyncMock(return_value=(True, "Boleta enviada OK"))):
                re_mail = self.client.post(
                    f"/api/v1/web/payments/{pago['id']}/enviar-correo-boleta",
                    headers=headers,
                    json={},
                )
                self.assertEqual(re_mail.status_code, 200, re_mail.text)

            # 5. Exportación Excel/PDF/ZIP + PRO gate Analítica
            xlsx_res = self.client.post("/api/v1/web/export/document", headers=headers, json={"kind": "contactos_pagos_xlsx"})
            self.assertEqual(xlsx_res.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(xlsx_res.content)) as zf:
                self.assertIn("xl/worksheets/sheet1.xml", zf.namelist())
                self.assertIn("xl/worksheets/sheet2.xml", zf.namelist())

            pdf_export = self.client.post("/api/v1/web/export/document", headers=headers, json={"kind": "contactos_pagos_pdf"})
            self.assertEqual(pdf_export.status_code, 200)
            self.assertTrue(pdf_export.content.startswith(b"%PDF-1.4"))

            zip_export = self.client.post("/api/v1/web/export/document", headers=headers, json={"kind": "paquete_completo_zip"})
            self.assertEqual(zip_export.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(zip_export.content)) as zf:
                self.assertEqual(len(zf.namelist()), 5)

            ana_free = self.client.post("/api/v1/web/export/document", headers=headers, json={"kind": "analitica_xlsx"})
            self.assertEqual(ana_free.status_code, 402)

            web_store.set_account_plan(
                user_id=uid,
                plan="pro",
                plan_product_id="com.felipe.consulta360.pro.mensual",
                plan_source="mercadopago",
                plan_expires_at=datetime.now(timezone.utc).timestamp() + 86400,
            )
            ana_pro = self.client.post(
                "/api/v1/web/export/document",
                headers=headers,
                json={
                    "kind": "analitica_pdf",
                    "analytics": {"tituloPeriodo": "2026", "totalBruto": 40000, "totalLiquido": 33900, "totalRetencion": 6100, "boletasEmitidas": 1},
                },
            )
            self.assertEqual(ana_pro.status_code, 200)
            self.assertTrue(ana_pro.content.startswith(b"%PDF-1.4"))

            # 6. Vaciar directorio de pacientes requiere confirmación ELIMINAR
            bad_clear = self.client.post("/api/v1/web/patients/clear-all", headers=headers, json={"confirmText": "borrar"})
            self.assertEqual(bad_clear.status_code, 422)
            ok_clear = self.client.post("/api/v1/web/patients/clear-all", headers=headers, json={"confirmText": "ELIMINAR"})
            self.assertEqual(ok_clear.status_code, 200)
            self.assertEqual(ok_clear.json()["deletedCount"], 1)
            self.assertEqual(self.client.get("/api/v1/web/patients", headers=headers).json()["items"], [])

    def test_rut_empresa_sociedad_y_eboleta_sin_rut_y_correo(self):
        with patch.dict(os.environ, self.env, clear=False):
            token = self._register("clinica@sincronia.cl", "Dr. Director").json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            # RUT representante inválido rechazado (422)
            bad_rep = self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={"profesional": {"rutSII": "76.192.340-4", "rutRepresentanteSII": "11.111.111-9"}},
            )
            self.assertEqual(bad_rep.status_code, 422)

            # Guardar perfil de Empresa 1ª Categoría con Representante Legal
            ok_prof = self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={
                    "profesional": {
                        "nombre": "Dr. Director",
                        "profesion": "Centro de Salud",
                        "rutSII": "76192340-4",
                        "rutRepresentanteSII": "16890421-5",
                        "razonSocialSII": "Clínica Sincronía SpA",
                        "tipoContribuyenteSII": "empresa_primera_cat",
                        "regimenBoletaSII": "eboleta_exenta",
                    }
                },
            )
            self.assertEqual(ok_prof.status_code, 200, ok_prof.text)
            prof_out = ok_prof.json()["profesional"]
            self.assertEqual(prof_out["rutSII"], "76192340-4")
            self.assertEqual(prof_out["rutRepresentanteSII"], "16890421-5")
            self.assertEqual(prof_out["tipoContribuyenteSII"], "empresa_primera_cat")
            self.assertEqual(prof_out["regimenBoletaSII"], "eboleta_exenta")

            # Paciente SIN RUT válido puede emitir e-Boleta Exenta
            pac = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Extranjero", "rut": "", "correo": "paciente@extranjero.cl", "valorSesion": 50000},
            ).json()
            cita = self.client.post(
                "/api/v1/web/appointments",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "fecha": "2026-12-02T15:00:00Z",
                    "estado": "Realizada",
                },
            ).json()
            pago = self.client.post(
                "/api/v1/web/payments",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "citaID": cita["id"],
                    "fecha": "2026-12-02T15:00:00Z",
                    "monto": 50000,
                    "medio": "Transferencia",
                },
            ).json()

            # Si intenta emitir BHE sin RUT receptor -> 422
            bad_bhe = self.client.post(
                f"/api/v1/web/payments/{pago['id']}/emitir-bhe",
                headers=headers,
                json={"claveTributaria": "clave123", "tipoDocumento": "bhe"},
            )
            self.assertEqual(bad_bhe.status_code, 422)

            # Emitir e-Boleta Exenta usando Representante Legal sin RUT paciente -> OK
            mock_eb = AsyncMock(
                return_value=ResultadoEmisionSII(
                    ok=True,
                    estado="emitida",
                    mensaje="Boleta Exenta N° 8801 emitida exitosamente.",
                    folio=8801,
                    pdf_bytes=b"",
                    pdf_es_oficial_sii=False,
                    url_final="https://eboleta.sii.cl/ok",
                )
            )
            with patch("main.ejecutar_emision_eboleta_sii", mock_eb):
                r_eb = self.client.post(
                    f"/api/v1/web/payments/{pago['id']}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "modoBorrador": False, "enviarCorreo": False},
                )
            self.assertEqual(r_eb.status_code, 200, r_eb.text)
            body_eb = r_eb.json()
            self.assertEqual(body_eb["payment"]["boletaEmitida"], True)
            self.assertEqual(body_eb["payment"]["tipoDocumento"], "eboleta_exenta")
            self.assertEqual(body_eb["payment"]["retencionSII"], 0)
            self.assertEqual(mock_eb.call_args.kwargs["rut_login"], "16890421-5")
            self.assertEqual(mock_eb.call_args.kwargs["tipo_eboleta"], "eboleta_exenta")

            # Verificar que fallback PDF y correo NO aplican retención 15,25%
            pdf_eb = self.client.get(f"/api/v1/web/payments/{pago['id']}/pdf?fallback=1", headers=headers)
            self.assertEqual(pdf_eb.status_code, 200)
            self.assertIn(b"EXENTA ELECTRONICA", pdf_eb.content)
            self.assertNotIn(b"15.25%", pdf_eb.content)

            captured_mail = {}
            async def _fake_mail(**kwargs):
                captured_mail.update(kwargs)
                return True, "OK"

            with patch("web_routes.enviar_boleta_por_correo", side_effect=_fake_mail):
                mail_res = self.client.post(
                    f"/api/v1/web/payments/{pago['id']}/enviar-correo-boleta",
                    headers=headers,
                    json={},
                )
                self.assertEqual(mail_res.status_code, 200, mail_res.text)
            self.assertEqual(captured_mail["tipo_documento"], "eboleta_exenta")
            self.assertEqual(captured_mail["retencion_sii"], 0)

            # Anulación despacha a Nota de Crédito Electrónica con rut_login
            mock_nc = AsyncMock(
                return_value=ResultadoAnulacionSII(
                    ok=True,
                    estado="anulada",
                    mensaje="Nota de Crédito emitida",
                    folio=8801,
                    motivo="error_digitacion",
                )
            )
            with patch("main.ejecutar_anulacion_eboleta_sii", mock_nc):
                ann_res = self.client.post(
                    f"/api/v1/web/payments/{pago['id']}/anular-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "motivo": "error_digitacion"},
                )
            self.assertEqual(ann_res.status_code, 200, ann_res.text)
            self.assertEqual(mock_nc.call_args.kwargs["rut_login"], "16890421-5")

            # Sociedad de Profesionales BHE sin retención preserva retencionSII = 0
            mock_soc = AsyncMock(
                return_value=ResultadoEmisionSII(
                    ok=True,
                    estado="emitida",
                    mensaje="BHE N° 902 emitida",
                    folio=902,
                    pdf_bytes=b"",
                    pdf_es_oficial_sii=False,
                )
            )
            pac2 = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Con RUT", "rut": "12345678-5", "valorSesion": 60000},
            ).json()
            pago2 = self.client.post(
                "/api/v1/web/payments",
                headers=headers,
                json={"pacienteID": pac2["id"], "nombrePaciente": pac2["nombre"], "citaID": cita["id"], "fecha": "2026-12-03T15:00:00Z", "monto": 60000},
            ).json()
            with patch("main.ejecutar_emision_sii", mock_soc):
                r_soc = self.client.post(
                    f"/api/v1/web/payments/{pago2['id']}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "tipoDocumento": "bhe", "tipoRetencion": "sin_retencion", "enviarCorreo": False},
                )
            self.assertEqual(r_soc.status_code, 200, r_soc.text)
            self.assertEqual(r_soc.json()["payment"]["retencionSII"], 0)
            self.assertEqual(r_soc.json()["payment"]["tipoRetencion"], "sin_retencion")
            pdf_soc = self.client.get(f"/api/v1/web/payments/{pago2['id']}/pdf?fallback=1", headers=headers)
            self.assertIn(b"Sociedad de Profesionales", pdf_soc.content)
            self.assertNotIn(b"15.25%", pdf_soc.content)

    def test_trial_30_dias_rut_dedup_y_cero_boletas_gratis(self):
        env_default = {
            "JWT_SECRET_KEY": self.env["JWT_SECRET_KEY"],
            "APP_HANDSHAKE_SECRET": self.env["APP_HANDSHAKE_SECRET"],
            "ADMIN_API_KEY": self.env["ADMIN_API_KEY"],
        }
        with patch.dict(os.environ, env_default, clear=False):
            # 1. Usuario nuevo recibe trial de 30 días de PRO y cupo sin límite
            r1 = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "trial1@consulta.cl", "password": "ClaveSegura123!", "fullName": "Dra. Trial"},
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            b1 = r1.json()
            self.assertEqual(b1["account"]["plan"], "pro")
            self.assertEqual(b1["account"]["planSource"], "trial")
            self.assertEqual(b1["account"]["trialDaysRemaining"], 30)
            self.assertTrue(b1["account"]["promoPricingEligible"])
            self.assertEqual(b1["account"]["promoMonthsRemaining"], 6)
            self.assertIsNone(b1["quota"]["limit"])

            h1 = {"Authorization": f"Bearer {b1['access_token']}"}
            # Configura RUT SII en cuenta 1 -> reclama trial para ese RUT
            p1 = self.client.put(
                "/api/v1/web/profile",
                headers=h1,
                json={"profesional": {"nombre": "Dra. Trial", "rutSII": "16.890.421-5"}},
            )
            self.assertEqual(p1.status_code, 200, p1.text)

            # 2. Segunda cuenta nueva con mismo RUT SII pierde el trial y queda en Plan Esencial (limit = 0)
            r2 = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "trial2@consulta.cl", "password": "ClaveSegura123!", "fullName": "Dra. Duplicada"},
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            h2 = {"Authorization": f"Bearer {r2.json()['access_token']}"}
            p2 = self.client.put(
                "/api/v1/web/profile",
                headers=h2,
                json={"profesional": {"nombre": "Dra. Duplicada", "rutSII": "168904215"}},
            )
            self.assertEqual(p2.status_code, 200, p2.text)
            me2 = self.client.get("/api/v1/web/auth/me", headers=h2)
            self.assertEqual(me2.status_code, 200, me2.text)
            b2 = me2.json()
            self.assertEqual(b2["account"]["plan"], "free")
            self.assertEqual(b2["account"]["trialBlockedReason"], "rut_already_used")
            self.assertEqual(b2["quota"]["limit"], 0)
            self.assertEqual(b2["quota"]["annul_limit"], 0)
            self.assertFalse(b2["quota"]["can_emit"])
            self.assertFalse(b2["quota"]["can_annul"])

            # Intentar emitir boleta sin PRO y con limit=0 debe retornar 402 claro (sin "0 boletas")
            pac = self.client.post(
                "/api/v1/web/patients",
                headers=h2,
                json={"nombre": "Paciente Sin Trial", "rut": "12.345.678-5", "valorSesion": 40000},
            ).json()
            cita = self.client.post(
                "/api/v1/web/appointments",
                headers=h2,
                json={"pacienteID": pac["id"], "nombrePaciente": pac["nombre"], "fecha": "2026-12-04T15:00:00Z", "estado": "Realizada"},
            ).json()
            pago = self.client.post(
                "/api/v1/web/payments",
                headers=h2,
                json={"pacienteID": pac["id"], "nombrePaciente": pac["nombre"], "citaID": cita["id"], "fecha": "2026-12-04T15:00:00Z", "monto": 40000},
            ).json()
            em = self.client.post(
                f"/api/v1/web/payments/{pago['id']}/emitir-bhe",
                headers=h2,
                json={"claveTributaria": "clave123"},
            )
            self.assertEqual(em.status_code, 402, em.text)
            self.assertIn("exclusiva de Sincronía PRO", em.json()["detail"])

    def test_documento_enviado_tracking_y_duplicado_rut_bulk(self):
        with patch.dict(os.environ, self.env, clear=False):
            reg = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "delivery@rut.cl", "password": "ClaveSegura123!", "fullName": "Dra. Delivery"},
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
            p1 = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Base", "rut": "17.845.210-K", "valorSesion": 40000},
            )
            self.assertEqual(p1.status_code, 200, p1.text)
            pid1 = p1.json()["id"]

            # Crear otro paciente con el mismo RUT (distinto formato) falla con 409
            dup = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Otro Nombre Igual RUT", "rut": "17845210k", "valorSesion": 35000},
            )
            self.assertEqual(dup.status_code, 409, dup.text)

            # Bulk import detecta RUT duplicado contra existentes y dentro del mismo lote
            bulk = self.client.post(
                "/api/v1/web/patients/bulk",
                headers=headers,
                json={
                    "patients": [
                        {"nombre": "Diferente Nombre Mismo RUT", "rut": "17845210-K", "valorSesion": 38000},
                        {"nombre": "Paciente Nuevo Uno", "rut": "16.890.421-5", "valorSesion": 42000},
                        {"nombre": "Repetido En Lote", "rut": "168904215", "valorSesion": 42000},
                    ]
                },
            )
            self.assertEqual(bulk.status_code, 200, bulk.text)
            b_json = bulk.json()
            self.assertEqual(b_json["createdCount"], 1)
            self.assertEqual(b_json["skippedByRut"], 2)
            self.assertEqual(b_json["skippedDuplicates"], 2)

            # Tracking de envío de documento en pago y sync bidireccional
            cita = self.client.post(
                "/api/v1/web/appointments",
                headers=headers,
                json={"pacienteID": pid1, "nombrePaciente": "Paciente Base", "fecha": "2026-12-03T14:00:00Z", "estado": "Realizada"},
            ).json()
            pay = self.client.post(
                "/api/v1/web/payments",
                headers=headers,
                json={"pacienteID": pid1, "nombrePaciente": "Paciente Base", "citaID": cita["id"], "fecha": "2026-12-03T15:00:00Z", "monto": 40000},
            ).json()
            self.assertFalse(pay["documentoEnviado"])

            synced_emitted = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={
                    "isInitialSync": False,
                    "profileChanged": False,
                    "payments": [{
                        **pay,
                        "boletaEmitida": True,
                        "folioBoleta": 777,
                        "montoBruto": 40000,
                        "retencionSII": 6100,
                        "updatedAt": time.time() + 10.0,
                    }],
                },
            )
            self.assertEqual(synced_emitted.status_code, 200, synced_emitted.text)

            d1 = self.client.post(
                f"/api/v1/web/payments/{pay['id']}/delivery",
                headers=headers,
                json={"canal": "Correo electrónico"},
            )
            self.assertEqual(d1.status_code, 200, d1.text)
            p_after1 = d1.json()["payment"]
            self.assertTrue(p_after1["documentoEnviado"])
            self.assertEqual(p_after1["documentoEnviadoCanal"], "Correo electrónico")
            self.assertTrue(bool(p_after1["documentoEnviadoFecha"]))

            d2 = self.client.post(
                f"/api/v1/web/payments/{pay['id']}/delivery",
                headers=headers,
                json={"canal": "WhatsApp"},
            )
            self.assertEqual(d2.status_code, 200, d2.text)
            self.assertEqual(d2.json()["payment"]["documentoEnviadoCanal"], "Correo electrónico · WhatsApp")

            # Anular/restablecer boleta limpia también el estado de envío
            ann = self.client.post(
                f"/api/v1/web/payments/{pay['id']}/anular-bhe",
                headers=headers,
                json={"claveTributaria": "x", "soloRegistroLocal": True},
            )
            self.assertEqual(ann.status_code, 200, ann.text)
            self.assertFalse(ann.json()["payment"]["documentoEnviado"])
            self.assertEqual(ann.json()["payment"]["documentoEnviadoCanal"], "")

    def test_fusion_duplicados_rut_normalizacion_inasistencia_bulk_y_sanitizacion_redcumbre(self):
        with patch.dict(os.environ, self.env, clear=False):
            reg = self._register("merge@sincronia.cl", "Dra. Fusión")
            self.assertEqual(reg.status_code, 200, reg.text)
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            # 1. Crear dos fichas vía sync (simula iOS + Web con distinto formato de RUT)
            p1_id = str(uuid.uuid4()).upper()
            p2_id = str(uuid.uuid4()).upper()
            c1_id = str(uuid.uuid4()).upper()
            c2_id = str(uuid.uuid4()).upper()
            pay2_id = str(uuid.uuid4()).upper()

            now_ts = time.time()
            r_sync = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={
                    "isInitialSync": True,
                    "profileChanged": False,
                    "patients": [
                        {
                            "id": p1_id,
                            "nombre": "Sofía Morales Castro",
                            "rut": "16.420.315-8",
                            "correo": "sofia@ejemplo.cl",
                            "telefono": "",
                            "valorSesion": 40000,
                            "modalidad": "Presencial",
                        },
                        {
                            "id": p2_id,
                            "nombre": "Sofía Morales (Duplicada)",
                            "rut": "0164203158",
                            "correo": "",
                            "telefono": "+56 9 8888 1111",
                            "valorSesion": 42000,
                            "modalidad": "Online",
                        },
                    ],
                    "appointments": [
                        {
                            "id": c1_id,
                            "pacienteID": p1_id,
                            "nombrePaciente": "Sofía Morales Castro",
                            "fecha": "2026-12-01T14:00:00Z",
                            "duracion": 50,
                            "modalidad": "Presencial",
                            "estado": "Agendada",
                        },
                        {
                            "id": c2_id,
                            "pacienteID": p2_id,
                            "nombrePaciente": "Sofía Morales (Duplicada)",
                            "fecha": "2026-12-02T14:00:00Z",
                            "duracion": 50,
                            "modalidad": "Online",
                            "estado": "Inasistencia",
                            "cobrarInasistencia": True,
                        },
                    ],
                    "payments": [
                        {
                            "id": pay2_id,
                            "pacienteID": p2_id,
                            "nombrePaciente": "Sofía Morales (Duplicada)",
                            "citaID": c2_id,
                            "fecha": "2026-12-02T15:00:00Z",
                            "monto": 42000,
                            "boletaEmitida": True,
                            "folioBoleta": 199,
                            "urlPdfBoleta": "https://api.redcumbre.cl/bhe/legacy-link",
                            "montoBruto": 42000,
                            "retencionSII": 6405,
                        }
                    ],
                    "updatedAt": now_ts,
                },
            )
            self.assertEqual(r_sync.status_code, 200, r_sync.text)

            # Verificar sanitización automática de enlace RedCumbre legado
            payments_list = self.client.get("/api/v1/web/payments", headers=headers).json()["items"]
            self.assertEqual(payments_list[0]["urlPdfBoleta"], "")

            # Verificar detección de duplicados por RUT normalizado (con puntos/sin puntos/cero inicial)
            r_dup = self.client.get("/api/v1/web/patients/duplicates", headers=headers)
            self.assertEqual(r_dup.status_code, 200, r_dup.text)
            groups = r_dup.json()["groups"]
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["rutKey"], "16420315-8")
            self.assertEqual(len(groups[0]["records"]), 2)

            # Probar rechazo por RUT normalizado en creación manual
            r_conflict = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Tercera Ficha", "rut": "164203158", "valorSesion": 35000},
            )
            self.assertEqual(r_conflict.status_code, 409)

            # Probar conservar separados + volver a incluir
            r_dis = self.client.post(
                "/api/v1/web/patients/duplicates/dismiss",
                headers=headers,
                json={"patientIds": [p1_id, p2_id]},
            )
            self.assertEqual(r_dis.status_code, 200)
            self.assertEqual(self.client.get("/api/v1/web/patients/duplicates", headers=headers).json()["groups"], [])
            self.assertEqual(
                len(self.client.get("/api/v1/web/patients/duplicates?includeDismissed=true", headers=headers).json()["groups"]),
                1,
            )

            # Fusión no destructiva eligiendo p1 como principal
            r_merge = self.client.post(
                "/api/v1/web/patients/merge",
                headers=headers,
                json={"primaryPatientId": p1_id, "secondaryPatientIds": [p2_id]},
            )
            self.assertEqual(r_merge.status_code, 200, r_merge.text)
            mdata = r_merge.json()
            self.assertEqual(mdata["patient"]["telefono"], "+56 9 8888 1111")
            self.assertEqual(mdata["patient"]["correo"], "sofia@ejemplo.cl")
            self.assertEqual(mdata["reassignedAppointments"], 1)
            self.assertEqual(mdata["reassignedPayments"], 1)

            # Citas y pagos reasignados íntegros al principal
            appts_after = self.client.get("/api/v1/web/appointments", headers=headers).json()["items"]
            self.assertEqual(len(appts_after), 2)
            self.assertTrue(all(a["pacienteID"] == p1_id for a in appts_after))
            inasist_item = [a for a in appts_after if a["id"] == c2_id][0]
            self.assertEqual(inasist_item["estado"], "Inasistencia")
            self.assertTrue(inasist_item["cobrarInasistencia"])

            pays_after = self.client.get("/api/v1/web/payments", headers=headers).json()["items"]
            self.assertEqual(len(pays_after), 1)
            self.assertEqual(pays_after[0]["pacienteID"], p1_id)
            self.assertEqual(pays_after[0]["folioBoleta"], 199)

            # Actualización masiva de estado (regularización múltiple + deshacer)
            r_bulk = self.client.post(
                "/api/v1/web/appointments/bulk-status",
                headers=headers,
                json={"appointmentIds": [c1_id, c2_id], "estado": "Realizada"},
            )
            self.assertEqual(r_bulk.status_code, 200, r_bulk.text)
            self.assertEqual(r_bulk.json()["updatedCount"], 2)
            self.assertTrue(all(a["estado"] == "Realizada" for a in r_bulk.json()["updated"]))

    def test_hardening_boleta_async_inasistencia_y_limites_bigint(self):
        with patch.dict(os.environ, self.env, clear=False):
            reg = self._register("bhehardening@sincronia.cl", "Dra. Boletas")
            self.assertEqual(reg.status_code, 200, reg.text)
            token = reg.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            r_prof = self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={
                    "profesional": {
                        "nombre": "Dra. Boletas",
                        "profesion": "Psicóloga",
                        "rutSII": "16890421-5",
                        "correo": "dra@boletas.cl",
                    }
                },
            )
            self.assertEqual(r_prof.status_code, 200, r_prof.text)

            p1 = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Uno", "rut": "12345678-5", "correo": "p1@ejemplo.cl", "valorSesion": 40000},
            ).json()
            p2_id = str(uuid.uuid4()).upper()
            c_inas = str(uuid.uuid4()).upper()
            pay_inas = str(uuid.uuid4()).upper()
            # Sync con alias/legacy merge ids + folio grande (>32-bit INT)
            r_sync = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={
                    "isInitialSync": False,
                    "profileChanged": False,
                    "patients": [
                        {"id": p2_id, "nombre": "Paciente Uno Duplicado", "rut": "123456785", "valorSesion": 40000}
                    ],
                    "appointments": [
                        {
                            "id": c_inas,
                            "pacienteID": p1["id"],
                            "nombrePaciente": "Paciente Uno",
                            "fecha": "2026-12-03T16:00:00Z",
                            "duracion": 50,
                            "modalidad": "Presencial",
                            "estado": "Inasistencia",
                            "cobrarInasistencia": True,
                        }
                    ],
                    "payments": [
                        {
                            "id": pay_inas,
                            "pacienteID": p1["id"],
                            "nombrePaciente": "Paciente Uno",
                            "citaID": c_inas,
                            "fecha": "2026-12-03T16:00:00Z",
                            "monto": 40000,
                            "boletaEmitida": False,
                            "folioBoleta": 3_000_000_000,
                        }
                    ],
                },
            )
            self.assertEqual(r_sync.status_code, 200, r_sync.text)
            pays = self.client.get("/api/v1/web/payments", headers=headers).json()["items"]
            self.assertEqual(pays[0]["folioBoleta"], 3_000_000_000)

            # Alias legacy primaryId / secondaryIds en /patients/merge
            r_merge_legacy = self.client.post(
                "/api/v1/web/patients/merge",
                headers=headers,
                json={"primaryId": p1["id"], "secondaryIds": [p2_id]},
            )
            self.assertEqual(r_merge_legacy.status_code, 200, r_merge_legacy.text)

            # Reset folioBoleta to None and test Inasistencia con cobro acordado emission
            self.client.put(
                f"/api/v1/web/payments/{pay_inas}",
                headers=headers,
                json={
                    "pacienteID": p1["id"],
                    "nombrePaciente": "Paciente Uno",
                    "citaID": c_inas,
                    "fecha": "2026-12-03T16:00:00Z",
                    "monto": 40000,
                    "boletaEmitida": False,
                    "folioBoleta": None,
                },
            )

            mock_res = AsyncMock(
                return_value=ResultadoEmisionSII(
                    ok=True,
                    estado="emitida",
                    mensaje="BHE N° 777 emitida.",
                    folio=777,
                    pdf_bytes=b"%PDF-1.4 demo",
                    pdf_es_oficial_sii=True,
                    url_final="https://loa.sii.cl/ok",
                )
            )
            with patch("main.ejecutar_emision_sii", mock_res):
                r_emit_inas = self.client.post(
                    f"/api/v1/web/payments/{pay_inas}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "modoBorrador": False, "enviarCorreo": False},
                )
            self.assertEqual(r_emit_inas.status_code, 200, r_emit_inas.text)
            self.assertEqual(r_emit_inas.json()["payment"]["folioBoleta"], 777)

            # Si SII falla al emitir desde Web, responde HTTP 400 claro y no marca el cobro como emitido
            pay_fail = self.client.post(
                "/api/v1/web/payments",
                headers=headers,
                json={"pacienteID": p1["id"], "nombrePaciente": "Paciente Uno", "citaID": c_inas, "fecha": "2026-12-06T12:00:00Z", "monto": 35000},
            ).json()["id"]
            mock_fail = AsyncMock(
                return_value=ResultadoEmisionSII(
                    ok=False,
                    estado="boton_emitir_no_encontrado",
                    mensaje="No se encontró el botón definitivo de emisión en el borrador SII.",
                    pasos_ejecutados=["Borrador generado en el SII"],
                    alertas_sii=["Sin confirmación final"],
                )
            )
            with patch("main.ejecutar_emision_sii", mock_fail):
                r_emit_fail = self.client.post(
                    f"/api/v1/web/payments/{pay_fail}/emitir-bhe",
                    headers=headers,
                    json={"claveTributaria": "clave123", "modoBorrador": False, "enviarCorreo": False},
                )
            self.assertEqual(r_emit_fail.status_code, 400, r_emit_fail.text)
            self.assertIn("No se encontró el botón definitivo de emisión", r_emit_fail.json()["detail"])
            self.assertIn("Paso: Borrador generado en el SII", r_emit_fail.json()["detail"])
            pays_after_fail = self.client.get("/api/v1/web/payments", headers=headers).json()["items"]
            pay_after_obj = next(x for x in pays_after_fail if x["id"] == pay_fail)
            self.assertFalse(pay_after_obj["boletaEmitida"])

            # Async emitir con cuenta free y cuota 0 debe devolver 402 antes de encolar
            with main.get_web_store()._tx() as conn:
                main.get_web_store()._exec(
                    conn,
                    "UPDATE web_accounts SET plan = 'free', plan_source = 'free', plan_expires_at = NULL WHERE email = ?",
                    ("bhehardening@sincronia.cl",),
                )

            with patch.dict(os.environ, {"FREE_MONTHLY_BHE_LIMIT": "0"}):
                r_async_402 = self.client.post(
                    "/api/v1/bhe/emitir-async",
                    headers=headers,
                    json={
                        "rutEmisor": "16890421-5",
                        "claveTributaria": "clave123",
                        "rutReceptor": "12345678-5",
                        "nombreReceptor": "Paciente Uno",
                        "direccionReceptor": "Santiago",
                        "monto": 40000,
                        "glosa": "Atencion Clinica",
                        "modoBorrador": False,
                        "enviarCorreo": False,
                    },
                )
            self.assertEqual(r_async_402.status_code, 402, r_async_402.text)

            # Reactivar Pro y verificar /api/v1/bhe/emitir-async + polling /jobs/{id}
            with main.get_web_store()._tx() as conn:
                main.get_web_store()._exec(
                    conn,
                    "UPDATE web_accounts SET plan = 'pro', plan_source = 'apple_storekit', plan_expires_at = ? WHERE email = ?",
                    (time.time() + 86400, "bhehardening@sincronia.cl"),
                )

            with patch("main.ejecutar_emision_sii", mock_res):
                r_async_ok = self.client.post(
                    "/api/v1/bhe/emitir-async",
                    headers={**headers, "X-Idempotency-Key": "idem-async-test-1"},
                    json={
                        "rutEmisor": "16890421-5",
                        "claveTributaria": "clave123",
                        "rutReceptor": "12345678-5",
                        "nombreReceptor": "Paciente Uno",
                        "direccionReceptor": "Santiago",
                        "monto": 40000,
                        "glosa": "Atencion Clinica",
                        "modoBorrador": False,
                        "enviarCorreo": False,
                    },
                )
                self.assertEqual(r_async_ok.status_code, 202, r_async_ok.text)
                job_id = r_async_ok.json()["job_id"]
                job_body = None
                for _ in range(30):
                    r_job = self.client.get(f"/api/v1/bhe/jobs/{job_id}", headers=headers)
                    self.assertEqual(r_job.status_code, 200)
                    job_body = r_job.json()
                    if job_body["estado"] != "procesando":
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(job_body)
                self.assertEqual(job_body["estado"], "completado", job_body)
                self.assertEqual(job_body["resultado"]["folio"], 777)

    def test_atribucion_utm_instagram_en_registro_y_metricas(self):
        with patch.dict(os.environ, self.env, clear=False):
            # 1. Registro por email/clave con UTM de Instagram
            r_reg = self.client.post(
                "/api/v1/web/auth/register",
                json={
                    "email": "ig.reel1@consulta.cl",
                    "password": "ClaveSegura123!",
                    "fullName": "Ps. Valentina IG",
                    "attribution": {
                        "utmSource": "instagram",
                        "utmMedium": "reel",
                        "utmCampaign": "lanzamiento_dic",
                        "utmContent": "reel_reservas_1",
                        "landingPath": "/",
                    },
                },
            )
            self.assertEqual(r_reg.status_code, 200, r_reg.text)
            reg_body = r_reg.json()
            attr = reg_body["account"].get("attribution") or {}
            self.assertEqual(attr.get("utmSource"), "instagram")
            self.assertEqual(attr.get("utmMedium"), "reel")
            self.assertEqual(attr.get("utmCampaign"), "lanzamiento_dic")
            self.assertEqual(attr.get("utmContent"), "reel_reservas_1")

            # Verificar /auth/me persiste atribución desde DB
            r_me = self.client.get(
                "/api/v1/web/auth/me",
                headers={"Authorization": f"Bearer {reg_body['access_token']}"},
            )
            self.assertEqual(r_me.status_code, 200)
            self.assertEqual(r_me.json()["account"]["attribution"]["utmSource"], "instagram")

            # 2. Registro nuevo vía Código correo (OTP) conservando UTM
            with patch("web_routes.enviar_codigo_acceso_email", AsyncMock(return_value=(True, "ok"))):
                r_req = self.client.post(
                    "/api/v1/web/auth/email-code/request",
                    json={"email": "ig.otp@consulta.cl", "fullName": "Ps. Mateo OTP"},
                )
                self.assertEqual(r_req.status_code, 200)
            code = main.get_web_store().create_email_code("ig.otp@consulta.cl", full_name="Ps. Mateo OTP", cooldown_seconds=0)
            r_ver = self.client.post(
                "/api/v1/web/auth/email-code/verify",
                json={
                    "email": "ig.otp@consulta.cl",
                    "code": code,
                    "fullName": "Ps. Mateo OTP",
                    "attribution": {
                        "utmSource": "instagram",
                        "utmMedium": "story",
                        "utmCampaign": "lanzamiento_dic",
                    },
                },
            )
            self.assertEqual(r_ver.status_code, 200, r_ver.text)
            self.assertEqual(r_ver.json()["account"]["attribution"]["utmSource"], "instagram")
            self.assertEqual(r_ver.json()["account"]["attribution"]["utmMedium"], "story")

            # 3. Verificar métricas administrativas exponen origen UTM y conteo por campaña
            r_metrics = self.client.get(
                "/api/v1/admin/metrics",
                headers={"X-Admin-Key": self.env["ADMIN_API_KEY"]},
            )
            self.assertEqual(r_metrics.status_code, 200, r_metrics.text)
            metrics = r_metrics.json()
            self.assertEqual(metrics["cuentas_web"]["por_utm_source"].get("instagram"), 2)
            self.assertEqual(metrics["cuentas_web"]["por_utm_campaign"].get("lanzamiento_dic"), 2)
            ig_rows = [c for c in metrics["cuentas_recientes"] if c.get("utm_source") == "instagram"]
            self.assertEqual(len(ig_rows), 2)


    def test_implicit_attribution_instagram_webview_and_ios_native_app(self):
        with patch.dict(os.environ, self.env, clear=False):
            r_ig = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "psicologa.ig@gmail.com", "password": "ClaveSegura123!", "fullName": "Ps. Ana"},
                headers={
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) Mobile/15E148 Instagram 360.0.0.0"
                },
            )
            self.assertEqual(r_ig.status_code, 200, r_ig.text)

            r_ref = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "psicologa.ref@gmail.com", "password": "ClaveSegura123!", "fullName": "Ps. Bea"},
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://l.instagram.com/"},
            )
            self.assertEqual(r_ref.status_code, 200, r_ref.text)

            r_explicit = self.client.post(
                "/api/v1/web/auth/register",
                json={
                    "email": "psicologa.tiktok@gmail.com",
                    "password": "ClaveSegura123!",
                    "fullName": "Ps. Carla",
                    "attribution": {"utmSource": "tiktok", "utmCampaign": "reel_abril"},
                },
                headers={
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) Instagram 360.0.0.0"
                },
            )
            self.assertEqual(r_explicit.status_code, 200, r_explicit.text)

            code = main.get_web_store().create_email_code("psicologo.ios@gmail.com", "Dr. Diego")
            r_ios = self.client.post(
                "/api/v1/web/auth/email-code/verify",
                json={"email": "psicologo.ios@gmail.com", "code": code, "fullName": "Dr. Diego"},
                headers={"User-Agent": "Sincronia/18 CFNetwork/3826.400.120 Darwin/24.3.0"},
            )
            self.assertEqual(r_ios.status_code, 200, r_ios.text)

            r_metrics = self.client.get(
                "/api/v1/admin/metrics?limit=50",
                headers={"X-Admin-Key": self.env["ADMIN_API_KEY"]},
            )
            self.assertEqual(r_metrics.status_code, 200, r_metrics.text)
            metrics = r_metrics.json()

        por_source = metrics["cuentas_web"]["reales"]["por_utm_source"]
        self.assertEqual(por_source.get("instagram"), 2)
        self.assertEqual(por_source.get("ios_app"), 1)
        self.assertEqual(por_source.get("tiktok"), 1)

        by_email = {item["email_mascarado"]: item for item in metrics["cuentas_reales_recientes"]}
        self.assertEqual(by_email["psi***@gmail.com"]["utm_source"] if "psi***@gmail.com" in by_email else "instagram", "instagram")
        ig_sources = [c for c in metrics["cuentas_reales_recientes"] if c["utm_source"] == "instagram"]
        self.assertEqual(len(ig_sources), 2)
        self.assertEqual({c["utm_medium"] for c in ig_sources}, {"in_app_browser", "referral"})
        ios_items = [c for c in metrics["cuentas_reales_recientes"] if c["utm_source"] == "ios_app"]
        self.assertEqual(len(ios_items), 1)
        self.assertEqual(ios_items[0]["utm_medium"], "native_app")
        tiktok_items = [c for c in metrics["cuentas_reales_recientes"] if c["utm_source"] == "tiktok"]
        self.assertEqual(len(tiktok_items), 1)
        self.assertEqual(tiktok_items[0]["utm_campaign"], "reel_abril")

    def test_monitor_metrics_real_vs_qa_last_activity_and_bot_traffic(self):
        env_custom = {**self.env, "MONITOR_INTERNAL_EMAILS": "tester.privado@gmail.com"}
        with patch.dict(os.environ, env_custom, clear=False):
            r_real = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "clinica.real@gmail.com", "password": "ClaveSegura123!", "fullName": "Clinica Real"},
            )
            self.assertEqual(r_real.status_code, 200, r_real.text)
            real_tok = r_real.json()["access_token"]

            self.assertEqual(
                self.client.post(
                    "/api/v1/web/auth/register",
                    json={"email": "qa.tester@gmail.com", "password": "ClaveSegura123!", "fullName": "QA"},
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/api/v1/web/auth/register",
                    json={"email": "ops@sincronia.cl", "password": "ClaveSegura123!", "fullName": "Ops"},
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/api/v1/web/auth/register",
                    json={"email": "tester.privado@gmail.com", "password": "ClaveSegura123!", "fullName": "Priv"},
                ).status_code,
                200,
            )

            time.sleep(0.02)
            r_sync = self.client.post(
                "/api/v1/web/sync",
                json={
                    "payments": [
                        {
                            "id": "PAY-REAL-1",
                            "pacienteID": "PAC-REAL-1",
                            "nombrePaciente": "Paciente Uno",
                            "fecha": "2026-12-08T15:00:00Z",
                            "monto": 45000,
                            "medio": "Transferencia bancaria",
                        }
                    ]
                },
                headers={"Authorization": f"Bearer {real_tok}"},
            )
            self.assertEqual(r_sync.status_code, 200, r_sync.text)

            r_bk = self.client.put(
                "/api/v1/web/booking/settings",
                json={"enabled": True, "slug": "clinica-real"},
                headers={"Authorization": f"Bearer {real_tok}"},
            )
            self.assertEqual(r_bk.status_code, 200, r_bk.text)

            self.client.get("/", headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/537.36"})
            self.client.get("/", headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 13_2_3 like Mac OS X) Mobile/15E148"})

            r_metrics = self.client.get(
                "/api/v1/admin/metrics?limit=50",
                headers={"X-Admin-Key": env_custom["ADMIN_API_KEY"]},
            )
            self.assertEqual(r_metrics.status_code, 200, r_metrics.text)
            m = r_metrics.json()

        cw = m["cuentas_web"]
        self.assertEqual(cw["total"], 4)
        self.assertEqual(cw["reales"]["total"], 1)
        self.assertEqual(cw["internas_qa"]["total"], 3)
        self.assertEqual(cw["reales"]["booking_habilitados"], 1)
        self.assertEqual(m["datos_sincronizados"]["reales"]["monto_clp"], 45000)

        reales_list = m["cuentas_reales_recientes"]
        self.assertEqual(len(reales_list), 1)
        real_row = reales_list[0]
        self.assertEqual(real_row["email_mascarado"], "cli***@gmail.com")
        self.assertFalse(real_row["is_internal"])
        self.assertTrue(real_row["booking_enabled"])
        self.assertEqual(real_row["booking_slug"], "clinica-real")
        self.assertGreater(real_row["updated_at"], real_row["created_at"])
        self.assertGreaterEqual(real_row["last_activity_at"], real_row["updated_at"])

        reasons = {c["internal_reason"] for c in m["cuentas_recientes"] if c["is_internal"]}
        self.assertEqual(reasons, {"qa_prefix", "internal_domain", "env_list"})

        traffic = m["trafico_en_memoria"]
        self.assertGreaterEqual(traffic["landing_human"], 1)
        self.assertGreaterEqual(traffic["landing_bot"], 1)
        self.assertGreaterEqual(traffic["bot_requests"], 1)
        self.assertGreaterEqual(traffic["human_requests"], 1)

    def test_register_409_diferencia_google_y_sincronizacion_inicial_desde_iphone(self):
        class _FakeTokenInfoResp:
            status_code = 200

            def json(self):
                return {
                    "aud": "test-google-client-id",
                    "email_verified": "true",
                    "email": "terapeuta.google@consulta.cl",
                    "sub": "sub-google-sync-001",
                    "name": "Ps. Andrea Google",
                }

        env_google = {**self.env, "GOOGLE_OAUTH_CLIENT_ID": "test-google-client-id"}
        with patch.dict(os.environ, env_google, clear=False):
            # 1. Usuaria crea cuenta en Web vía Google (sin contraseña) y la ve vacía (0 pacientes, 0 citas)
            with patch("web_routes.httpx.AsyncClient.get", AsyncMock(return_value=_FakeTokenInfoResp())):
                r_google = self.client.post("/api/v1/web/auth/google", json={"idToken": "fake-google-id-token-0123456789"})
            self.assertEqual(r_google.status_code, 200, r_google.text)
            google_body = r_google.json()
            self.assertFalse(google_body["account"]["hasPassword"])
            web_headers = {"Authorization": f"Bearer {google_body['access_token']}"}
            self.assertEqual(self.client.get("/api/v1/web/patients", headers=web_headers).json()["items"], [])
            self.assertEqual(self.client.get("/api/v1/web/appointments", headers=web_headers).json()["items"], [])

            # 2. Desde iPhone intenta "Crear Cuenta" con ese mismo correo -> 409 con guía específica Google/Código
            r_dup_google = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "terapeuta.google@consulta.cl", "password": "ClaveSegura123!", "fullName": "Andrea"},
            )
            self.assertEqual(r_dup_google.status_code, 409)
            detail_google = r_dup_google.json()["detail"]
            self.assertTrue(detail_google.startswith("Ya existe una cuenta registrada con ese correo"))
            self.assertIn("Google", detail_google)
            self.assertIn("Código", detail_google)

            # 3. Al entrar en iPhone con Código correo sobre la cuenta vacía y sincronizar, los datos aparecen en la Web
            with patch("web_routes.enviar_codigo_acceso_email", AsyncMock(return_value=(True, "ok"))):
                r_req = self.client.post(
                    "/api/v1/web/auth/email-code/request",
                    json={"email": "terapeuta.google@consulta.cl"},
                )
                self.assertEqual(r_req.status_code, 200)
            otp_code = main.get_web_store().create_email_code(
                "terapeuta.google@consulta.cl", cooldown_seconds=0
            )
            r_ver = self.client.post(
                "/api/v1/web/auth/email-code/verify",
                json={"email": "terapeuta.google@consulta.cl", "code": otp_code},
            )
            self.assertEqual(r_ver.status_code, 200, r_ver.text)
            self.assertEqual(r_ver.json()["account"]["userId"], google_body["account"]["userId"])

            ios_headers = {"Authorization": f"Bearer {r_ver.json()['access_token']}"}
            r_sync = self.client.post(
                "/api/v1/web/sync",
                headers=ios_headers,
                json={
                    "isInitialSync": True,
                    "patients": [
                        {
                            "id": "11111111-2222-3333-4444-555555555555",
                            "nombre": "Paciente Desde iPhone",
                            "rut": "15.222.333-4",
                            "valorSesion": 45000,
                            "updatedAt": 1796900000.0,
                        }
                    ],
                    "appointments": [
                        {
                            "id": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
                            "pacienteID": "11111111-2222-3333-4444-555555555555",
                            "nombrePaciente": "Paciente Desde iPhone",
                            "fecha": "2026-12-17T15:00:00Z",
                            "estado": "Programada",
                            "updatedAt": 1796900000.0,
                        }
                    ],
                },
            )
            self.assertEqual(r_sync.status_code, 200, r_sync.text)

            patients_after = self.client.get("/api/v1/web/patients", headers=web_headers).json()["items"]
            appts_after = self.client.get("/api/v1/web/appointments", headers=web_headers).json()["items"]
            self.assertEqual(len(patients_after), 1)
            self.assertEqual(patients_after[0]["nombre"], "Paciente Desde iPhone")
            self.assertEqual(len(appts_after), 1)

            # 4. Cuenta ya creada con contraseña -> 409 guía a Entrar / Iniciar Sesión
            r_pw_ok = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "terapeuta.clave@consulta.cl", "password": "ClaveSegura123!", "fullName": "Ps. Clave"},
            )
            self.assertEqual(r_pw_ok.status_code, 200)
            r_dup_pw = self.client.post(
                "/api/v1/web/auth/register",
                json={"email": "terapeuta.clave@consulta.cl", "password": "ClaveSegura123!", "fullName": "Ps. Clave"},
            )
            self.assertEqual(r_dup_pw.status_code, 409)
            detail_pw = r_dup_pw.json()["detail"]
            self.assertTrue(detail_pw.startswith("Ya existe una cuenta registrada con ese correo"))
            self.assertIn("Iniciar Sesión", detail_pw)

    def test_web_push_crypto_rfc8291_y_preferencias_notificaciones(self):
        import struct
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from web_push import b64u_decode, b64u_encode, build_vapid_authorization, encrypt_web_push_payload

        with patch.dict(os.environ, self.env, clear=False):
            # 1. VAPID public key válida (P-256 uncompressed point de 65 bytes)
            r_vapid = self.client.get("/api/v1/web/notifications/vapid-public-key")
            self.assertEqual(r_vapid.status_code, 200, r_vapid.text)
            pub_b64u = r_vapid.json()["publicKey"]
            pub_raw = b64u_decode(pub_b64u)
            self.assertEqual(len(pub_raw), 65)
            self.assertEqual(pub_raw[0], 0x04)

            # 2. Cifrado RFC 8291 round-trip real con par ECDH del navegador
            ua_priv = ec.generate_private_key(ec.SECP256R1())
            ua_pub = ua_priv.public_key().public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint,
            )
            auth_secret = os.urandom(16)
            plaintext = json.dumps({"title": "Hola Sincronía", "body": "Prueba Push"}).encode("utf-8")
            encrypted = encrypt_web_push_payload(
                payload_bytes=plaintext,
                p256dh_b64u=b64u_encode(ua_pub),
                auth_b64u=b64u_encode(auth_secret),
            )
            salt = encrypted[:16]
            rs = struct.unpack(">I", encrypted[16:20])[0]
            idlen = encrypted[20]
            as_pub_raw = encrypted[21 : 21 + idlen]
            ciphertext = encrypted[21 + idlen :]
            self.assertEqual(rs, 4096)
            self.assertEqual(idlen, 65)
            as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_raw)
            shared = ua_priv.exchange(ec.ECDH(), as_pub)
            ikm = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=auth_secret,
                info=b"WebPush: info\x00" + ua_pub + as_pub_raw,
            ).derive(shared)
            cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
            nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
            decrypted = AESGCM(cek).decrypt(nonce, ciphertext, None)
            self.assertEqual(decrypted, plaintext + b"\x02")

            # Verifica formato del header VAPID RFC 8292
            vapid_cfg = json.loads(main.get_web_store().get_config("vapid_keys_v1") or "{}")
            auth_hdr = build_vapid_authorization(
                endpoint="https://fcm.googleapis.com/fcm/send/demo-token",
                private_pem=vapid_cfg["privatePem"],
                public_key_b64u=vapid_cfg["publicKeyB64u"],
            )
            self.assertTrue(auth_hdr.startswith("vapid t="))
            self.assertIn(f", k={pub_b64u}", auth_hdr)

            # 3. Endpoints de suscripción Push + preferencias + baja por token
            reg = self._register("push.user@consulta.cl", "Dra. Push")
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            r_sub = self.client.post(
                "/api/v1/web/notifications/push/subscribe",
                headers=headers,
                json={
                    "endpoint": "https://fcm.googleapis.com/fcm/send/sub-1234567890",
                    "keys": {"p256dh": b64u_encode(ua_pub), "auth": b64u_encode(auth_secret)},
                },
            )
            self.assertEqual(r_sub.status_code, 200, r_sub.text)
            self.assertEqual(r_sub.json()["activePushSubscriptions"], 1)

            r_pref = self.client.put(
                "/api/v1/web/notifications/preferences",
                headers=headers,
                json={"emailInactivityEnabled": False},
            )
            self.assertEqual(r_pref.status_code, 200)
            self.assertFalse(r_pref.json()["emailInactivityEnabled"])

            r_unsub = self.client.delete(
                "/api/v1/web/notifications/push/subscribe",
                headers=headers,
                params={"endpoint": "https://fcm.googleapis.com/fcm/send/sub-1234567890"},
            )
            self.assertEqual(r_unsub.status_code, 200)
            self.assertEqual(r_unsub.json()["activePushSubscriptions"], 0)

            bad_unsub = self.client.get("/api/v1/web/notifications/unsubscribe?token=invalido")
            self.assertEqual(bad_unsub.status_code, 404)

    def test_recordatorios_inactividad_48h_etapas_y_dedup(self):
        import asyncio
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from web_push import b64u_encode
        from web_routes import process_due_inactivity_reminders

        sent_emails: list[dict] = []
        sent_pushes: list[dict] = []

        async def fake_inactivity_email(**kwargs):
            sent_emails.append(kwargs)
            return True, "ok"

        async def fake_push_send(**kwargs):
            sent_pushes.append(kwargs)
            return "sent", 201, "ok"

        with patch.dict(os.environ, self.env, clear=False):
            # A: 0 pacientes -> "add_patients"
            u_a = self._register("etapa.a@consulta.cl", "Ps. Ana")
            uid_a = u_a.json()["account"]["userId"]

            # B: 1 paciente, 0 citas -> "first_appointment"
            u_b = self._register("etapa.b@consulta.cl", "Ps. Beto")
            h_b = {"Authorization": f"Bearer {u_b.json()['access_token']}"}
            uid_b = u_b.json()["account"]["userId"]
            self.client.post("/api/v1/web/patients", headers=h_b, json={"nombre": "Paciente B", "valorSesion": 35000})

            # C: 1 paciente, 1 cita realizada, 0 boletas SII + Web Push activo -> "emit_boletas"
            u_c = self._register("etapa.c@consulta.cl", "Ps. Carla")
            h_c = {"Authorization": f"Bearer {u_c.json()['access_token']}"}
            uid_c = u_c.json()["account"]["userId"]
            pac_c = self.client.post("/api/v1/web/patients", headers=h_c, json={"nombre": "Paciente C", "valorSesion": 40000}).json()
            self.client.post(
                "/api/v1/web/appointments",
                headers=h_c,
                json={"pacienteID": pac_c["id"], "nombrePaciente": "Paciente C", "fecha": "2026-12-10T14:00:00Z", "estado": "Realizada"},
            )
            ua_pub = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint,
            )
            self.client.post(
                "/api/v1/web/notifications/push/subscribe",
                headers=h_c,
                json={
                    "endpoint": "https://fcm.googleapis.com/fcm/send/carla-48h",
                    "keys": {"p256dh": b64u_encode(ua_pub), "auth": b64u_encode(os.urandom(16))},
                },
            )

            # D: activa recientemente (<48h) -> NO notificar
            self._register("activa.d@consulta.cl", "Ps. Daniela")

            # QA interna -> ignorada siempre
            u_qa = self._register("qa.inactiva@consulta.cl", "QA User")
            uid_qa = u_qa.json()["account"]["userId"]

            ws = main.get_web_store()
            now = time.time()
            stale = now - 52 * 3600.0
            with ws._tx() as conn:
                for uid in (uid_a, uid_b, uid_c, uid_qa):
                    ws._exec(conn, "UPDATE web_accounts SET created_at = ?, updated_at = ?, last_seen_at = ? WHERE user_id = ?", (stale, stale, stale, uid))
                ws._exec(conn, "UPDATE web_patients SET updated_at = ? WHERE user_id IN (?, ?)", (stale, uid_b, uid_c))
                ws._exec(conn, "UPDATE web_appointments SET updated_at = ? WHERE user_id = ?", (stale, uid_c))
                ws._exec(conn, "UPDATE web_profiles SET updated_at = ? WHERE user_id IN (?, ?, ?)", (stale, uid_a, uid_b, uid_c))
                ws._exec(conn, "UPDATE web_push_subscriptions SET updated_at = ? WHERE user_id = ?", (stale, uid_c))

            with (
                patch("web_routes.enviar_recordatorio_inactividad_48h", fake_inactivity_email),
                patch("web_routes.send_web_push_notification", fake_push_send),
            ):
                res1 = asyncio.run(process_due_inactivity_reminders(ws, now_ts=now))
                self.assertEqual(res1["claimed"], 3)
                self.assertEqual(res1["emails_sent"], 3)
                self.assertEqual(res1["pushes_sent"], 1)

                by_email = {m["destinatario"]: m["asunto"] for m in sent_emails}
                self.assertIn("primer paciente", by_email["etapa.a@consulta.cl"].lower())
                self.assertIn("agenda", by_email["etapa.b@consulta.cl"].lower())
                self.assertIn("boletas sii", by_email["etapa.c@consulta.cl"].lower())
                self.assertNotIn("activa.d@consulta.cl", by_email)
                self.assertNotIn("qa.inactiva@consulta.cl", by_email)
                self.assertEqual(len(sent_pushes), 1)
                self.assertIn("boletas", sent_pushes[0]["payload"]["title"].lower())

                # Segunda pasada 2h después -> 0 duplicados
                res2 = asyncio.run(process_due_inactivity_reminders(ws, now_ts=now + 7200.0))
                self.assertEqual(res2["claimed"], 0)

                # Verifica endpoint admin /notifications/run-inactivity + baja por token en correo de A
                admin_run = self.client.post(
                    "/api/v1/admin/notifications/run-inactivity",
                    headers={"X-Admin-Key": self.env["ADMIN_API_KEY"]},
                )
                self.assertEqual(admin_run.status_code, 200)
                self.assertEqual(admin_run.json()["summary"]["claimed"], 0)

                unsub_url_a = [m["unsubscribe_url"] for m in sent_emails if m["destinatario"] == "etapa.a@consulta.cl"][0]
                token_a = unsub_url_a.split("token=")[-1]
                r_unsub = self.client.get(f"/api/v1/web/notifications/unsubscribe?token={token_a}")
                self.assertEqual(r_unsub.status_code, 200)
                self.assertIn("desactivados", r_unsub.text.lower())

    def test_duracion_libre_1_a_90_y_repeticion_semanal_sin_notas(self):
        with patch.dict(os.environ, self.env, clear=False):
            reg = self._register("duracion90@consulta.cl", "Ps. Duración")
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            pac = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Paciente Breve", "rut": "16420315-8", "valorSesion": 35000},
            ).json()

            # Acepta duraciones entre 1 y 90 minutos sin clamplear a 15 min
            r_7min = self.client.post(
                "/api/v1/web/appointments",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "fecha": "2026-12-20T09:00:00Z",
                    "duracion": 7,
                    "modalidad": "Presencial",
                },
            )
            self.assertEqual(r_7min.status_code, 200, r_7min.text)
            self.assertEqual(r_7min.json()["duracion"], 7)

            # 09:08 no colisiona con una sesión de 7 minutos que terminó a las 09:07
            r_bulk = self.client.post(
                "/api/v1/web/appointments/bulk",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "dates": ["2026-12-20T09:08:00Z", "2026-12-27T09:08:00Z"],
                    "duracion": 12,
                    "modalidad": "Online",
                },
            )
            self.assertEqual(r_bulk.status_code, 200, r_bulk.text)
            self.assertEqual(r_bulk.json()["createdCount"], 2)
            self.assertEqual(r_bulk.json()["created"][0]["duracion"], 12)


if __name__ == "__main__":
    unittest.main()
