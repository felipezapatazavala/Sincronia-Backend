import asyncio
import os
import unittest
from urllib.parse import parse_qs, urlparse
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

import main


class TestPublicBooking(unittest.TestCase):
    def setUp(self):
        main.reset_runtime_state(":memory:")
        self.client = TestClient(main.app)
        self.env = {
            "JWT_SECRET_KEY": "jwt_booking_test_secret_muy_largo_123456",
            "APP_HANDSHAKE_SECRET": "handshake_booking_test_123456",
            "ADMIN_API_KEY": "admin_booking_test_key",
            "APP_PUBLIC_URL": "https://appsincronia.cl",
            "RESEND_API_KEY": "test-resend-key",
        }

    def _register_user(self, email: str, full_name: str) -> dict[str, str]:
        r = self.client.post(
            "/api/v1/web/auth/register",
            json={"email": email, "password": "ClaveSegura123!", "fullName": full_name},
        )
        self.assertEqual(r.status_code, 200, r.text)
        token = r.json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _next_monday_local_iso(tz_name: str = "America/Santiago") -> tuple[str, str]:
        tz = ZoneInfo(tz_name)
        now_local = datetime.now(tz)
        days_ahead = (7 - now_local.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        target_day = (now_local + timedelta(days=days_ahead)).date()
        dt_10 = datetime(target_day.year, target_day.month, target_day.day, 10, 0, tzinfo=tz)
        dt_10_utc = dt_10.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return target_day.isoformat(), dt_10_utc

    def test_slug_unico_reservado_y_disponibilidad_con_topes_calendarios(self):
        with patch.dict(os.environ, self.env, clear=False):
            h1 = self._register_user("dra.sofia@consulta.cl", "Dra. Sofía Pérez")
            h2 = self._register_user("dr.mateo@consulta.cl", "Dr. Mateo Silva")

            st_init = self.client.get("/api/v1/web/booking/settings", headers=h1)
            self.assertEqual(st_init.status_code, 200)
            self.assertFalse(st_init.json()["enabled"])
            self.assertEqual(st_init.json()["suggestedSlug"], "dra-sofia-perez")

            # Slug reservado rechazado
            chk_res = self.client.get("/api/v1/web/booking/slug-check?slug=admin", headers=h1).json()
            self.assertFalse(chk_res["available"])

            # Activar para Dra. Sofía
            target_day, _ = self._next_monday_local_iso()
            tz = ZoneInfo("America/Santiago")
            d_obj = datetime.fromisoformat(target_day)
            # Cita interna 10:00-10:50 + Bloqueo 11:30-12:00 + Evento externo Google 15:00-16:00 + All-day festivo
            c10_iso = datetime(d_obj.year, d_obj.month, d_obj.day, 10, 0, tzinfo=tz).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            b1130_iso = datetime(d_obj.year, d_obj.month, d_obj.day, 11, 30, tzinfo=tz).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            ext_start = datetime(d_obj.year, d_obj.month, d_obj.day, 15, 0, tzinfo=tz).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            ext_end = datetime(d_obj.year, d_obj.month, d_obj.day, 16, 0, tzinfo=tz).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

            pac = self.client.post(
                "/api/v1/web/patients",
                headers=h1,
                json={"nombre": "Paciente Interno", "rut": "17.666.873-3", "correo": "interno@test.cl"},
            ).json()
            self.client.post(
                "/api/v1/web/appointments",
                headers=h1,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "fecha": c10_iso,
                    "duracion": 50,
                    "modalidad": "Online",
                },
            )
            self.client.post(
                "/api/v1/web/blocks",
                headers=h1,
                json={"fechaInicio": b1130_iso, "duracionMinutos": 30, "motivo": "Colación"},
            )
            uid1 = self.client.get("/api/v1/web/auth/me", headers=h1).json()["account"]["userId"]
            main.get_web_store().replace_external_calendar_events(
                uid1,
                "google",
                [
                    {
                        "externalId": "g-allday",
                        "calendarName": "Feriados",
                        "title": "Feriado",
                        "start": target_day,
                        "end": target_day,
                        "allDay": True,
                    },
                    {
                        "externalId": "g-busy-15",
                        "calendarName": "Personal",
                        "title": "Reunión colegio",
                        "start": ext_start,
                        "end": ext_end,
                        "allDay": False,
                    },
                ],
            )

            put_ok = self.client.put(
                "/api/v1/web/booking/settings",
                headers=h1,
                json={
                    "enabled": True,
                    "slug": "dra-sofia-perez",
                    "headline": "Psicóloga Clínica Adultos",
                    "bio": "Atención online y presencial.",
                    "modalities": ["Online", "Presencial"],
                    "services": [
                        {
                            "id": "srv_ind",
                            "nombre": "Psicoterapia Individual",
                            "duracion": 50,
                            "precio": 40000,
                            "modalidades": ["Online", "Presencial"],
                        }
                    ],
                    "weeklySchedule": {
                        "1": [{"start": "09:00", "end": "13:00"}, {"start": "15:00", "end": "18:00"}],
                        "2": [],
                        "3": [],
                        "4": [],
                        "5": [],
                        "6": [],
                        "7": [],
                    },
                    "bufferMinutes": 10,
                    "slotStepMinutes": 30,
                    "minNoticeHours": 1,
                    "maxAdvanceDays": 30,
                    "cancelNoticeHours": 12,
                    "requireRut": True,
                    "showPrices": True,
                    "showTransferDetails": True,
                },
            )
            self.assertEqual(put_ok.status_code, 200, put_ok.text)
            self.assertEqual(put_ok.json()["publicUrl"], "https://appsincronia.cl/agendar/dra-sofia-perez")

            # Otro usuario no puede robar el mismo slug
            dup = self.client.put(
                "/api/v1/web/booking/settings",
                headers=h2,
                json={"enabled": True, "slug": "dra-sofia-perez"},
            )
            self.assertEqual(dup.status_code, 409)

            # Vista HTML pública responde 200
            html_res = self.client.get("/agendar/dra-sofia-perez")
            self.assertEqual(html_res.status_code, 200)
            self.assertIn("text/html", html_res.headers.get("content-type", ""))

            # Disponibilidad pública oculta datos bancarios antes de reservar y excluye topes
            pub_prof = self.client.get("/api/v1/web/public/booking/dra-sofia-perez")
            self.assertEqual(pub_prof.status_code, 200, pub_prof.text)
            self.assertNotIn("numeroCuenta", pub_prof.text)
            self.assertNotIn("Paciente Interno", pub_prof.text)

            avail = self.client.get(
                f"/api/v1/web/public/booking/dra-sofia-perez/availability?startDate={target_day}&days=1"
            )
            self.assertEqual(avail.status_code, 200, avail.text)
            times = [s["timeLabel"] for s in avail.json()["days"][0]["slots"]]
            # 09:00-09:50 libre (10 min buffer antes de 10:00)
            self.assertIn("09:00", times)
            # 09:30 bloqueado (terminaría 10:20 sobre cita 10:00), 10:00 bloqueado, 10:30 bloqueado,
            # 11:00 bloqueado (terminaría 11:50 sobre bloqueo 11:30), 11:30 bloqueado, 12:00 libre
            self.assertNotIn("09:30", times)
            self.assertNotIn("10:00", times)
            self.assertNotIn("10:30", times)
            self.assertNotIn("11:00", times)
            self.assertNotIn("11:30", times)
            self.assertIn("12:00", times)
            # 15:00 y 15:30 bloqueados por Google Calendar 15:00-16:00; 16:00 libre; allDay no bloqueó el día
            self.assertNotIn("15:00", times)
            self.assertNotIn("15:30", times)
            self.assertIn("16:00", times)

    def test_flujo_completo_reserva_doble_reserva_reagendar_cancelar_e_ics(self):
        sent_emails: list[dict] = []

        async def _fake_dispatch(**kwargs):
            sent_emails.append(kwargs)
            return True, "OK"

        with patch.dict(os.environ, self.env, clear=False), patch(
            "email_service._despachar_correo_simple", side_effect=_fake_dispatch
        ):
            headers = self._register_user("dr.lucas@consulta.cl", "Dr. Lucas Morales")
            self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={
                    "profesional": {
                        "nombre": "Dr. Lucas Morales",
                        "profesion": "Psiquiatra",
                        "correo": "dr.lucas@consulta.cl",
                        "linkReunionVirtual": "https://meet.google.com/abc-defg-hij",
                        "nombreBanco": "Banco de Chile",
                        "tipoCuenta": "Cuenta Corriente",
                        "numeroCuenta": "123456789",
                        "titularCuenta": "Lucas Morales",
                        "rutBanco": "17.666.873-3",
                    }
                },
            )
            target_day, _ = self._next_monday_local_iso()
            r_set = self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={
                    "enabled": True,
                    "slug": "dr-lucas-morales",
                    "modalities": ["Online", "Presencial"],
                    "services": [
                        {
                            "id": "srv_primera",
                            "nombre": "Primera Consulta",
                            "duracion": 50,
                            "precio": 55000,
                            "modalidades": ["Online", "Presencial"],
                        }
                    ],
                    "weeklySchedule": {
                        "1": [{"start": "09:00", "end": "13:00"}],
                        "2": [],
                        "3": [],
                        "4": [],
                        "5": [],
                        "6": [],
                        "7": [],
                    },
                    "bufferMinutes": 10,
                    "slotStepMinutes": 60,
                    "minNoticeHours": 1,
                    "maxAdvanceDays": 30,
                    "cancelNoticeHours": 6,
                    "requireRut": True,
                    "showPrices": True,
                    "showTransferDetails": True,
                    "notifyEmail": True,
                },
            )
            self.assertEqual(r_set.status_code, 200, r_set.text)

            avail = self.client.get(
                f"/api/v1/web/public/booking/dr-lucas-morales/availability?startDate={target_day}&days=1"
            ).json()
            slots = avail["days"][0]["slots"]
            self.assertGreaterEqual(len(slots), 3)
            slot_0 = slots[0]["startIso"]
            slot_1 = slots[1]["startIso"]

            # Honeypot bloquea bots
            r_bot = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/book",
                json={
                    "startIso": slot_0,
                    "serviceId": "srv_primera",
                    "modality": "Online",
                    "patientName": "Bot Test",
                    "patientRut": "17.666.873-3",
                    "patientEmail": "bot@test.cl",
                    "patientPhone": "+56912345678",
                    "website": "https://spam.example.com",
                },
            )
            self.assertEqual(r_bot.status_code, 422)

            # RUT inválido rechazado
            r_bad_rut = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/book",
                json={
                    "startIso": slot_0,
                    "serviceId": "srv_primera",
                    "modality": "Online",
                    "patientName": "Camila Rojas",
                    "patientRut": "17.666.873-0",
                    "patientEmail": "camila@paciente.cl",
                    "patientPhone": "+56987654321",
                },
            )
            self.assertEqual(r_bad_rut.status_code, 422)

            # Reserva válida
            r_book = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/book",
                json={
                    "startIso": slot_0,
                    "serviceId": "srv_primera",
                    "modality": "Online",
                    "patientName": "Camila Rojas",
                    "patientRut": "176668733",
                    "patientEmail": "camila@paciente.cl",
                    "patientPhone": "+56987654321",
                    "notes": "Primera sesión por ansiedad",
                },
            )
            self.assertEqual(r_book.status_code, 200, r_book.text)
            conf = r_book.json()
            token = conf["manageToken"]
            self.assertEqual(conf["appointment"]["modalidad"], "Online")
            self.assertIn("meet.google.com/abc-defg-hij", conf["appointment"]["ubicacionOEnlace"])
            self.assertIn("Banco de Chile", conf["transferDetails"])
            self.assertTrue(conf["googleCalendarUrl"].startswith("https://calendar.google.com/calendar/render"))
            self.assertGreaterEqual(len(sent_emails), 2)

            # Doble reserva sobre el mismo cupo falla con 409 Conflict
            r_dup = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/book",
                json={
                    "startIso": slot_0,
                    "serviceId": "srv_primera",
                    "modality": "Online",
                    "patientName": "Otro Paciente",
                    "patientRut": "11.111.111-1",
                    "patientEmail": "otro@paciente.cl",
                    "patientPhone": "+56911112222",
                },
            )
            self.assertEqual(r_dup.status_code, 409)

            # El profesional ve la cita y el paciente creados con UUID válido (compatible iOS)
            citas_prof = self.client.get("/api/v1/web/appointments", headers=headers).json()["items"]
            self.assertEqual(len(citas_prof), 1)
            self.assertIn("[Reserva online]", citas_prof[0]["notas"])
            pacs_prof = self.client.get("/api/v1/web/patients", headers=headers).json()["items"]
            self.assertEqual(len(pacs_prof), 1)
            self.assertEqual(pacs_prof[0]["rut"], "17.666.873-3")

            # Descarga .ics válida
            r_ics = self.client.get(f"/api/v1/web/public/booking/dr-lucas-morales/ics?token={token}")
            self.assertEqual(r_ics.status_code, 200)
            self.assertIn("BEGIN:VCALENDAR", r_ics.text)
            self.assertIn("Dr. Lucas Morales", r_ics.text)

            # Reagendar a slot_1 y liberar slot_0
            r_manage = self.client.get(f"/api/v1/web/public/booking/dr-lucas-morales/manage?token={token}")
            self.assertEqual(r_manage.status_code, 200)
            self.assertTrue(r_manage.json()["canModify"])

            r_resch = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/manage/reschedule",
                json={"token": token, "newStartIso": slot_1, "modality": "Online"},
            )
            self.assertEqual(r_resch.status_code, 200, r_resch.text)
            self.assertEqual(r_resch.json()["booking"]["status"], "rescheduled")
            self.assertEqual(r_resch.json()["appointment"]["fecha"], slot_1)

            # Otro paciente sí puede reservar ahora slot_0 (y reutilizar paciente Camila si reserva por su mismo correo/RUT)
            r_rebook_0 = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/book",
                json={
                    "startIso": slot_0,
                    "serviceId": "srv_primera",
                    "modality": "Presencial",
                    "patientName": "Camila Rojas",
                    "patientRut": "17.666.873-3",
                    "patientEmail": "camila@paciente.cl",
                    "patientPhone": "+56987654321",
                },
            )
            self.assertEqual(r_rebook_0.status_code, 200, r_rebook_0.text)
            pacs_prof_after = self.client.get("/api/v1/web/patients", headers=headers).json()["items"]
            self.assertEqual(len(pacs_prof_after), 1)

            # Cancelar primera reserva libera slot_1 y bloquea .ics
            r_cancel = self.client.post(
                "/api/v1/web/public/booking/dr-lucas-morales/manage/cancel",
                json={"token": token},
            )
            self.assertEqual(r_cancel.status_code, 200, r_cancel.text)
            self.assertEqual(r_cancel.json()["booking"]["status"], "cancelled")
            self.assertEqual(r_cancel.json()["appointment"]["estado"], "Cancelada")

            r_ics_cancelled = self.client.get(f"/api/v1/web/public/booking/dr-lucas-morales/ics?token={token}")
            self.assertEqual(r_ics_cancelled.status_code, 409)

    def test_politica_cancelacion_bloqueo_y_eliminacion_cuenta(self):
        with patch.dict(os.environ, self.env, clear=False), patch(
            "email_service._despachar_correo_simple", return_value=(True, "OK")
        ):
            headers = self._register_user("dra.elena@consulta.cl", "Dra. Elena Gómez")
            target_day, _ = self._next_monday_local_iso()
            self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={
                    "enabled": True,
                    "slug": "dra-elena-gomez",
                    "weeklySchedule": {
                        "1": [{"start": "09:00", "end": "12:00"}],
                        "2": [],
                        "3": [],
                        "4": [],
                        "5": [],
                        "6": [],
                        "7": [],
                    },
                    "minNoticeHours": 1,
                    "cancelNoticeHours": -1,
                    "requireRut": False,
                },
            )
            avail = self.client.get(
                f"/api/v1/web/public/booking/dra-elena-gomez/availability?startDate={target_day}&days=1"
            ).json()
            slot = avail["days"][0]["slots"][0]["startIso"]

            # requireRut=False permite reservar sin RUT y menor de edad con apoderado
            r_book = self.client.post(
                "/api/v1/web/public/booking/dra-elena-gomez/book",
                json={
                    "startIso": slot,
                    "patientName": "Tomás Niño",
                    "patientEmail": "mama@correo.cl",
                    "patientPhone": "+56955554444",
                    "isMinor": True,
                    "guardianName": "Carolina Mamá",
                    "guardianPhone": "+56955554444",
                },
            )
            self.assertEqual(r_book.status_code, 200, r_book.text)
            token = r_book.json()["manageToken"]

            # cancelNoticeHours=-1 impide cancelar/reagendar automáticamente
            r_manage = self.client.get(f"/api/v1/web/public/booking/dra-elena-gomez/manage?token={token}")
            self.assertEqual(r_manage.status_code, 200)
            self.assertFalse(r_manage.json()["canModify"])
            r_cancel = self.client.post(
                "/api/v1/web/public/booking/dra-elena-gomez/manage/cancel",
                json={"token": token},
            )
            self.assertEqual(r_cancel.status_code, 409)

            # Horario 24h (00:00-23:59) cubre todo el día sin bloqueos de almuerzo y /agendar no muestra "Módulo 11"
            r_allday = self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={
                    "enabled": True,
                    "slug": "dra-elena-gomez",
                    "weeklySchedule": {
                        "1": [{"start": "00:00", "end": "23:59"}],
                        "2": [],
                        "3": [],
                        "4": [],
                        "5": [],
                        "6": [],
                        "7": [],
                    },
                },
            )
            self.assertEqual(r_allday.status_code, 200, r_allday.text)
            avail_24 = self.client.get(
                f"/api/v1/web/public/booking/dra-elena-gomez/availability?startDate={target_day}&days=1"
            ).json()
            times_24 = [s["timeLabel"] for s in avail_24["days"][0]["slots"]]
            self.assertIn("00:00", times_24)
            self.assertIn("13:30", times_24)
            self.assertIn("22:30", times_24)
            self.assertNotIn("Módulo 11", self.client.get("/agendar/dra-elena-gomez").text)

            # Eliminar cuenta limpia booking settings y libera slug
            r_del = self.client.delete("/api/v1/web/account", headers=headers)
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(self.client.get("/api/v1/web/public/booking/dra-elena-gomez").status_code, 404)

    def test_redes_sociales_evaluaciones_aprobacion_y_correo_automatico(self):
        import web_routes

        sent_emails: list[dict] = []

        async def _fake_dispatch(**kwargs):
            sent_emails.append(kwargs)
            return True, "OK"

        with patch.dict(os.environ, self.env, clear=False), patch(
            "email_service._despachar_correo_simple", side_effect=_fake_dispatch
        ):
            headers = self._register_user("dr.andres@consulta.cl", "Dr. Andrés Vega")
            self.client.put(
                "/api/v1/web/profile",
                headers=headers,
                json={
                    "profesional": {
                        "nombre": "Dr. Andrés Vega",
                        "profesion": "Psicólogo Clínico",
                        "correo": "dr.andres@consulta.cl",
                        "instagram": "@ps.andresvega",
                        "tiktok": "andres.psico",
                        "facebook": "consulta.andresvega",
                        "redX": "@andresvega_cl",
                    }
                },
            )
            target_day, _ = self._next_monday_local_iso()
            r_set = self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={
                    "enabled": True,
                    "slug": "dr-andres-vega",
                    "weeklySchedule": {
                        "1": [{"start": "09:00", "end": "13:00"}],
                        "2": [],
                        "3": [],
                        "4": [],
                        "5": [],
                        "6": [],
                        "7": [],
                    },
                    "minNoticeHours": 1,
                    "showSocialLinks": True,
                    "reviewsEnabled": True,
                    "reviewsShowPublic": True,
                    "reviewsAutoEmail": True,
                    "reviewsEmailDelayHours": 2,
                },
            )
            self.assertEqual(r_set.status_code, 200, r_set.text)

            # Redes sociales visibles en perfil público
            pub_data = self.client.get("/api/v1/web/public/booking/dr-andres-vega").json()
            self.assertTrue(pub_data["showSocialLinks"])
            social_map = {s["network"]: s for s in pub_data["professional"]["socialLinks"]}
            self.assertEqual(social_map["instagram"]["url"], "https://www.instagram.com/ps.andresvega/")
            self.assertEqual(social_map["tiktok"]["url"], "https://www.tiktok.com/@andres.psico")
            self.assertEqual(social_map["facebook"]["url"], "https://www.facebook.com/consulta.andresvega")
            self.assertEqual(social_map["redX"]["url"], "https://x.com/andresvega_cl")

            # Ocultar redes sociales al apagar toggle
            self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={"showSocialLinks": False},
            )
            pub_hidden_social = self.client.get("/api/v1/web/public/booking/dr-andres-vega").json()
            self.assertFalse(pub_hidden_social["showSocialLinks"])
            self.assertEqual(pub_hidden_social["professional"]["socialLinks"], [])
            self.assertEqual(pub_hidden_social["professional"]["instagram"], "")

            # Reactivar redes para el resto de la prueba
            self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={"showSocialLinks": True},
            )

            # Paciente reserva hora
            avail = self.client.get(
                f"/api/v1/web/public/booking/dr-andres-vega/availability?startDate={target_day}&days=1"
            ).json()
            slot = avail["days"][0]["slots"][0]["startIso"]
            r_book = self.client.post(
                "/api/v1/web/public/booking/dr-andres-vega/book",
                json={
                    "startIso": slot,
                    "patientName": "Camila Rojas Díaz",
                    "patientRut": "17.666.873-3",
                    "patientEmail": "camila.vega@paciente.cl",
                    "patientPhone": "+56988887777",
                },
            )
            self.assertEqual(r_book.status_code, 200, r_book.text)
            book_json = r_book.json()
            manage_token = book_json["manageToken"]
            appt_obj = book_json["appointment"]
            pac_id = book_json["booking"]["patientId"]

            # Antes de terminar la sesión no permite enviar evaluación
            r_early = self.client.post(
                "/api/v1/web/public/booking/dr-andres-vega/reviews",
                json={"token": manage_token, "rating": 5, "comment": "Excelente"},
            )
            self.assertEqual(r_early.status_code, 409)

            # Worker de correo automático NO envía antes de tiempo (slot + 50min + 1h < delay 2h)
            ws = main.get_web_store()
            appt_ts = datetime.fromisoformat(slot.replace("Z", "+00:00")).timestamp()
            sent_emails.clear()
            cnt_before = asyncio.run(web_routes.process_due_review_invites(ws, now_ts=appt_ts + 50 * 60 + 3600))
            self.assertEqual(cnt_before, 0)
            self.assertEqual(len(sent_emails), 0)

            # Pasadas 2 horas desde terminada la cita, envía exactamente 1 correo de invitación con rtoken
            cnt_due = asyncio.run(web_routes.process_due_review_invites(ws, now_ts=appt_ts + 50 * 60 + 2 * 3600 + 60))
            self.assertEqual(cnt_due, 1)
            self.assertEqual(len(sent_emails), 1)
            self.assertEqual(sent_emails[0]["destinatario"], "camila.vega@paciente.cl")
            invite_txt = sent_emails[0]["cuerpo_texto"]
            self.assertIn("?rtoken=", invite_txt)

            # Segundo barrido no vuelve a duplicar el correo
            cnt_dup = asyncio.run(web_routes.process_due_review_invites(ws, now_ts=appt_ts + 50 * 60 + 3 * 3600))
            self.assertEqual(cnt_dup, 0)
            self.assertEqual(len(sent_emails), 1)

            # Al marcarse la sesión como Realizada (o pasar su hora real), habilita la evaluación
            self.client.put(
                f"/api/v1/web/appointments/{appt_obj['id']}",
                headers=headers,
                json={
                    "pacienteID": pac_id,
                    "nombrePaciente": "Camila Rojas Díaz",
                    "fecha": appt_obj["fecha"],
                    "duracion": appt_obj["duracion"],
                    "modalidad": appt_obj["modalidad"],
                    "estado": "Realizada",
                    "ignoreConflict": True,
                },
            )

            # Extrae rtoken del correo recibido por el paciente
            rtoken_line = next(line for line in invite_txt.splitlines() if "?rtoken=" in line)
            rtoken = parse_qs(urlparse(rtoken_line.strip()).query)["rtoken"][0]

            # Contexto público del rtoken
            ctx_res = self.client.get(
                f"/api/v1/web/public/booking/dr-andres-vega/review-context?rtoken={rtoken}"
            )
            self.assertEqual(ctx_res.status_code, 200, ctx_res.text)
            self.assertTrue(ctx_res.json()["reviewState"]["canReview"])

            # Paciente envía evaluación de 5 estrellas -> queda PENDIENTE (no visible públicamente aún)
            sent_emails.clear()
            r_sub = self.client.post(
                "/api/v1/web/public/booking/dr-andres-vega/reviews",
                json={
                    "rtoken": rtoken,
                    "rating": 5,
                    "comment": "Muy cercano y profesional.",
                    "privateFeedback": "Ojalá tener recordatorio por WhatsApp también.",
                    "displayMode": "initials",
                },
            )
            self.assertEqual(r_sub.status_code, 200, r_sub.text)
            rv_state = r_sub.json()["reviewState"]
            self.assertFalse(rv_state["canReview"])
            self.assertTrue(rv_state["alreadyReviewed"])
            self.assertEqual(rv_state["submittedReview"]["status"], "pending")
            self.assertEqual(rv_state["submittedReview"]["displayName"], "C. R.")

            # Aviso al profesional sobre evaluación pendiente
            self.assertTrue(any(e["destinatario"] == "dr.andres@consulta.cl" for e in sent_emails))

            # No permite duplicar reseña para la misma cita ni usando el manageToken original
            r_dup_rv = self.client.post(
                "/api/v1/web/public/booking/dr-andres-vega/reviews",
                json={"token": manage_token, "rating": 4, "comment": "Otro intento"},
            )
            self.assertEqual(r_dup_rv.status_code, 409)

            # Mientras esté pendiente, NO aparece en la página pública
            pub_pending = self.client.get("/api/v1/web/public/booking/dr-andres-vega").json()
            self.assertEqual(pub_pending["reviewsSummary"]["count"], 0)
            self.assertEqual(pub_pending["reviews"], [])

            # Profesional la ve en Mi Consulta (con privateFeedback y nombre real) y la aprueba con respuesta
            clin_list = self.client.get("/api/v1/web/booking/reviews", headers=headers).json()
            self.assertEqual(clin_list["stats"]["pendingCount"], 1)
            rv_id = clin_list["items"][0]["id"]
            self.assertEqual(clin_list["items"][0]["patientName"], "Camila Rojas Díaz")
            self.assertIn("WhatsApp", clin_list["items"][0]["privateFeedback"])

            r_mod = self.client.put(
                f"/api/v1/web/booking/reviews/{rv_id}",
                headers=headers,
                json={"status": "approved", "replyText": "¡Muchas gracias Camila por tu confianza!"},
            )
            self.assertEqual(r_mod.status_code, 200, r_mod.text)
            self.assertEqual(r_mod.json()["stats"]["approvedCount"], 1)
            self.assertEqual(r_mod.json()["stats"]["averageRating"], 5.0)

            # Ahora sí aparece públicamente SIN RUT, SIN correo, SIN nombre completo, SIN privateFeedback
            pub_approved = self.client.get("/api/v1/web/public/booking/dr-andres-vega").json()
            self.assertEqual(pub_approved["reviewsSummary"], {"count": 1, "average": 5.0})
            self.assertEqual(len(pub_approved["reviews"]), 1)
            pub_rv = pub_approved["reviews"][0]
            self.assertEqual(pub_rv["displayName"], "C. R.")
            self.assertEqual(pub_rv["rating"], 5)
            self.assertEqual(pub_rv["comment"], "Muy cercano y profesional.")
            self.assertEqual(pub_rv["replyText"], "¡Muchas gracias Camila por tu confianza!")
            self.assertNotIn("privateFeedback", pub_rv)
            self.assertNotIn("Camila Rojas", str(pub_approved["reviews"]))
            self.assertNotIn("17.666.873-3", str(pub_approved))
            self.assertNotIn("camila.vega@paciente.cl", str(pub_approved))

            # Invitación manual para cita creada internamente y marcada como Realizada
            pac_manual = self.client.post(
                "/api/v1/web/patients",
                headers=headers,
                json={"nombre": "Mateo Soto", "rut": "16.890.421-5"},
            ).json()
            appt_manual = self.client.post(
                "/api/v1/web/appointments",
                headers=headers,
                json={
                    "pacienteID": pac_manual["id"],
                    "nombrePaciente": pac_manual["nombre"],
                    "fecha": "2030-01-10T15:00:00Z",
                    "duracion": 50,
                    "modalidad": "Presencial",
                    "estado": "Realizada",
                },
            ).json()
            r_inv_man = self.client.post(
                f"/api/v1/web/booking/appointments/{appt_manual['id']}/review-invite",
                headers=headers,
            )
            self.assertEqual(r_inv_man.status_code, 200, r_inv_man.text)
            man_rtoken = parse_qs(urlparse(r_inv_man.json()["reviewUrl"]).query)["rtoken"][0]
            r_man_rv = self.client.post(
                "/api/v1/web/public/booking/dr-andres-vega/reviews",
                json={"rtoken": man_rtoken, "rating": 4, "comment": "Muy buena sesión", "displayMode": "anonymous"},
            )
            self.assertEqual(r_man_rv.status_code, 200, r_man_rv.text)
            self.assertEqual(r_man_rv.json()["reviewState"]["submittedReview"]["displayName"], "Paciente verificado")

            # Aprobar segunda reseña -> promedio actualizado (4 + 5) / 2 = 4.5
            man_rv_id = [
                it["id"]
                for it in self.client.get("/api/v1/web/booking/reviews", headers=headers).json()["items"]
                if it["status"] == "pending"
            ][0]
            self.client.put(
                f"/api/v1/web/booking/reviews/{man_rv_id}",
                headers=headers,
                json={"status": "approved"},
            )
            pub_two = self.client.get("/api/v1/web/public/booking/dr-andres-vega").json()
            self.assertEqual(pub_two["reviewsSummary"], {"count": 2, "average": 4.5})

            # Ocultar segunda reseña vuelve a dejar 1 reseña pública (5.0)
            self.client.put(
                f"/api/v1/web/booking/reviews/{man_rv_id}",
                headers=headers,
                json={"status": "rejected"},
            )
            pub_after_hide = self.client.get("/api/v1/web/public/booking/dr-andres-vega").json()
            self.assertEqual(pub_after_hide["reviewsSummary"], {"count": 1, "average": 5.0})

            # Validar que una reserva pública nunca se superpone con una cita manual agendada fuera de la grilla exacta
            r_manual_offgrid = self.client.post(
                "/api/v1/web/appointments",
                headers=headers,
                json={
                    "pacienteID": pac_manual["id"],
                    "nombrePaciente": pac_manual["nombre"],
                    "fecha": "2030-01-14T13:15:00Z",  # 10:15 America/Santiago -> se topa con cupo de 10:00 (50m) y 11:00
                    "duracion": 50,
                    "modalidad": "Presencial",
                    "estado": "Agendada",
                },
            )
            self.assertEqual(r_manual_offgrid.status_code, 200, r_manual_offgrid.text)
            r_try_overlap = self.client.post(
                "/api/v1/web/public/booking/dr-andres-vega/book",
                json={
                    "startIso": "2030-01-14T13:00:00Z",
                    "modality": "Presencial",
                    "patientName": "Paciente Solapado",
                    "patientRut": "16.420.315-8",
                    "patientEmail": "solapado@ejemplo.cl",
                    "patientPhone": "+56 9 4444 3333",
                },
            )
            self.assertEqual(r_try_overlap.status_code, 409)

            # Validar reglas libres (sin intervalos ni límites fijos restringidos)
            r_custom_rules = self.client.put(
                "/api/v1/web/booking/settings",
                headers=headers,
                json={
                    "slotStepMinutes": 7,
                    "bufferMinutes": 45,
                    "minNoticeHours": 5,
                    "maxAdvanceDays": 240,
                    "cancelNoticeHours": 18,
                },
            )
            self.assertEqual(r_custom_rules.status_code, 200, r_custom_rules.text)
            rules_json = r_custom_rules.json()
            self.assertEqual(rules_json["slotStepMinutes"], 7)
            self.assertEqual(rules_json["bufferMinutes"], 45)
            self.assertEqual(rules_json["minNoticeHours"], 5)
            self.assertEqual(rules_json["maxAdvanceDays"], 240)
            self.assertEqual(rules_json["cancelNoticeHours"], 18)

            # Limpiar cuenta borra reseñas e invitaciones sin dejar rastros
            self.assertEqual(self.client.delete("/api/v1/web/account", headers=headers).status_code, 200)


if __name__ == "__main__":
    unittest.main()
