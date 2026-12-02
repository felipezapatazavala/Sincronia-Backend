import os
import unittest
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


if __name__ == "__main__":
    unittest.main()
