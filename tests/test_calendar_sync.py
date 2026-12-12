import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import calendar_sync
import main


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeGoogleState:
    def __init__(self):
        self.calendars = [
            {
                "id": "primary",
                "summary": "Personal",
                "primary": True,
                "selected": True,
                "accessRole": "owner",
            }
        ]
        self.events_by_cal: dict[str, dict[str, dict]] = {
            "primary": {
                "g-ext-1": {
                    "id": "g-ext-1",
                    "status": "confirmed",
                    "summary": "Reunión colegio",
                    "start": {"dateTime": "2026-12-02T15:00:00Z"},
                    "end": {"dateTime": "2026-12-02T16:00:00Z"},
                },
                "g-ext-allday": {
                    "id": "g-ext-allday",
                    "status": "confirmed",
                    "summary": "Feriado",
                    "start": {"date": "2026-12-08"},
                    "end": {"date": "2026-12-09"},
                },
                "g-echo-loop": {
                    "id": "g-echo-loop",
                    "status": "confirmed",
                    "summary": "Echo",
                    "start": {"dateTime": "2026-12-03T14:00:00Z"},
                    "end": {"dateTime": "2026-12-03T15:00:00Z"},
                    "extendedProperties": {"private": {"sincroniaEntityId": "ANY-ID"}},
                },
            }
        }
        self._seq = 1
        self.calls: list[tuple[str, str]] = []


def _make_fake_httpx_client_cls(state: _FakeGoogleState):
    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, data=None, json=None, headers=None):
            state.calls.append(("POST", url))
            if url == calendar_sync.GOOGLE_OAUTH_TOKEN_URL:
                return _FakeResponse(
                    200,
                    {
                        "access_token": "ya29.fake_access_token",
                        "refresh_token": "1//fake_refresh_token",
                        "expires_in": 3600,
                    },
                )
            if url == f"{calendar_sync.GOOGLE_CALENDAR_API_BASE}/calendars":
                cid = "sincronia-cal-123"
                state.calendars.append(
                    {
                        "id": cid,
                        "summary": json.get("summary") or "Sincronía",
                        "primary": False,
                        "selected": True,
                        "accessRole": "owner",
                    }
                )
                state.events_by_cal.setdefault(cid, {})
                return _FakeResponse(201, {"id": cid, "summary": json.get("summary") or "Sincronía"})
            if "/events" in url:
                cal_id = url.split("/calendars/")[1].split("/events")[0]
                cal_id = "sincronia-cal-123" if "sincronia-cal-123" in cal_id else "primary"
                eid = f"g-ev-{state._seq}"
                state._seq += 1
                ev = dict(json or {})
                ev["id"] = eid
                ev["status"] = "confirmed"
                state.events_by_cal.setdefault(cal_id, {})[eid] = ev
                return _FakeResponse(200, ev)
            return _FakeResponse(404, {})

        async def patch(self, url: str, json=None, headers=None):
            state.calls.append(("PATCH", url))
            parts = url.split("/calendars/")[1].split("/events/")
            cal_id = parts[0]
            eid = parts[1]
            cal_bucket = state.events_by_cal.setdefault(cal_id, {})
            ev = dict(json or {})
            ev["id"] = eid
            ev["status"] = "confirmed"
            cal_bucket[eid] = ev
            return _FakeResponse(200, ev)

        async def delete(self, url: str, headers=None):
            state.calls.append(("DELETE", url))
            parts = url.split("/calendars/")[1].split("/events/")
            cal_id = parts[0]
            eid = parts[1]
            state.events_by_cal.get(cal_id, {}).pop(eid, None)
            return _FakeResponse(204, {})

        async def get(self, url: str, headers=None, params=None):
            state.calls.append(("GET", url))
            if url == calendar_sync.GOOGLE_USERINFO_URL:
                return _FakeResponse(200, {"email": "doctora.google@gmail.com"})
            if url.endswith("/users/me/calendarList"):
                return _FakeResponse(200, {"items": state.calendars})
            if "/events" in url:
                cal_id = url.split("/calendars/")[1].split("/events")[0]
                return _FakeResponse(200, {"items": list(state.events_by_cal.get(cal_id, {}).values())})
            return _FakeResponse(404, {})

    return _FakeAsyncClient


class TestCalendarSync(unittest.TestCase):
    def setUp(self):
        main.reset_runtime_state(":memory:")
        self.client = TestClient(main.app)
        self.env = {
            "JWT_SECRET_KEY": "jwt_calendar_test_secret_muy_largo_123456",
            "APP_HANDSHAKE_SECRET": "handshake_test_secret_123456",
            "ADMIN_API_KEY": "admin_test_key_123",
            "GOOGLE_OAUTH_CLIENT_ID": "test-google-client-id.apps.googleusercontent.com",
            "GOOGLE_OAUTH_CLIENT_SECRET": "test-google-client-secret",
            "APP_PUBLIC_URL": "https://appsincronia.cl",
        }

    def _register_and_seed_agenda(self):
        reg = self.client.post(
            "/api/v1/web/auth/register",
            json={"email": "agenda@consulta.cl", "password": "ClaveSegura123!", "fullName": "Dra. Ana Morales"},
        )
        self.assertEqual(reg.status_code, 200, reg.text)
        token = reg.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        self.client.put(
            "/api/v1/web/profile",
            headers=headers,
            json={
                "profesional": {
                    "nombre": "Dra. Ana Morales",
                    "direccionConsulta": "Av. Providencia 1234",
                    "linkReunionVirtual": "https://meet.google.com/ana-sal",
                }
            },
        )
        pac = self.client.post(
            "/api/v1/web/patients",
            headers=headers,
            json={"nombre": "Juan Pérez Soto", "rut": "16.420.315-8", "valorSesion": 40000},
        ).json()

        c1 = self.client.post(
            "/api/v1/web/appointments",
            headers=headers,
            json={
                "pacienteID": pac["id"],
                "nombrePaciente": pac["nombre"],
                "fecha": "2026-12-02T13:00:00Z",
                "duracion": 50,
                "modalidad": "Online",
                "estado": "Agendada",
                "notas": "Motivo confidencial privado",
            },
        ).json()

        c_canc = self.client.post(
            "/api/v1/web/appointments",
            headers=headers,
            json={
                "pacienteID": pac["id"],
                "nombrePaciente": pac["nombre"],
                "fecha": "2026-12-02T17:00:00Z",
                "duracion": 50,
                "modalidad": "Presencial",
                "estado": "Cancelada",
            },
        ).json()

        blk = self.client.post(
            "/api/v1/web/blocks",
            headers=headers,
            json={
                "fechaInicio": "2026-12-02T16:00:00Z",
                "duracionMinutos": 60,
                "motivo": "Almuerzo",
            },
        ).json()
        return headers, pac, c1, c_canc, blk

    def test_ics_feed_privacy_modes_y_rotacion_token(self):
        with patch.dict(os.environ, self.env, clear=False):
            headers, _, c1, c_canc, _ = self._register_and_seed_agenda()
            st = self.client.get("/api/v1/web/calendar/status", headers=headers)
            self.assertEqual(st.status_code, 200, st.text)
            body = st.json()
            self.assertTrue(body["feedEnabled"])
            self.assertTrue(body["feedUrlWebcal"].startswith("webcal://appsincronia.cl/api/v1/web/calendar/feed/"))
            self.assertTrue(body["googleCalendarConfigured"])

            feed_path = "/api/v1/web/calendar/feed/" + body["feedUrlHttps"].split("/calendar/feed/")[1]
            r_ics = self.client.get(feed_path)
            self.assertEqual(r_ics.status_code, 200)
            self.assertIn("text/calendar", r_ics.headers["content-type"])
            text = r_ics.text
            self.assertIn("BEGIN:VCALENDAR", text)
            self.assertIn("Juan Pérez Soto", text)
            self.assertIn("Bloqueado — Almuerzo", text)
            self.assertNotIn(f"cita-{c_canc['id']}", text)  # Cita cancelada omitida
            self.assertNotIn("DTSTART:20261202T170000Z", text)

            # Cambiar privacidad a "initials" y excluir bloqueos
            u1 = self.client.put(
                "/api/v1/web/calendar/settings",
                headers=headers,
                json={"privacyMode": "initials", "includeBlocks": False},
            )
            self.assertEqual(u1.status_code, 200)
            t_init = self.client.get(feed_path).text
            self.assertIn("J. P. S.", t_init)
            self.assertNotIn("Juan Pérez Soto", t_init)
            self.assertNotIn("Motivo confidencial", t_init)
            self.assertNotIn("Almuerzo", t_init)

            # Cambiar privacidad a "private"
            self.client.put("/api/v1/web/calendar/settings", headers=headers, json={"privacyMode": "private"})
            t_priv = self.client.get(feed_path).text
            self.assertIn("Sesión clínica — Sincronía", t_priv)
            self.assertNotIn("J. P. S.", t_priv)

            # Descarga ICS individual
            r_single = self.client.get(f"/api/v1/web/calendar/appointments/{c1['id']}.ics", headers=headers)
            self.assertEqual(r_single.status_code, 200)
            self.assertIn("BEGIN:VEVENT", r_single.text)

            # Regenerar token revoca el anterior
            regen = self.client.post("/api/v1/web/calendar/feed/regenerate", headers=headers).json()
            self.assertNotEqual(regen["feedUrlHttps"], body["feedUrlHttps"])
            self.assertEqual(self.client.get(feed_path).status_code, 404)
            new_path = "/api/v1/web/calendar/feed/" + regen["feedUrlHttps"].split("/calendar/feed/")[1]
            self.assertEqual(self.client.get(new_path).status_code, 200)

            # Desactivar feed retorna 404
            self.client.put("/api/v1/web/calendar/settings", headers=headers, json={"feedEnabled": False})
            self.assertEqual(self.client.get(new_path).status_code, 404)

    def test_google_calendar_oauth_y_sincronizacion_bidireccional(self):
        fake_state = _FakeGoogleState()
        fake_client_cls = _make_fake_httpx_client_cls(fake_state)

        with patch.dict(os.environ, self.env, clear=False), patch("calendar_sync.httpx.AsyncClient", fake_client_cls):
            headers, pac, c1, _, _ = self._register_and_seed_agenda()

            # 1. Start OAuth (verifica permisos granulares B1 de mínimo privilegio)
            from urllib.parse import parse_qs, unquote, urlparse

            r_start = self.client.post(
                "/api/v1/web/calendar/google/oauth-start",
                headers=headers,
                json={"platform": "ios"},
            )
            self.assertEqual(r_start.status_code, 200, r_start.text)
            auth_url = r_start.json()["authUrl"]
            self.assertIn("accounts.google.com/o/oauth2/v2/auth", auth_url)
            parsed_auth = parse_qs(urlparse(auth_url).query)
            requested_scopes = set(parsed_auth["scope"][0].split())
            self.assertEqual(
                requested_scopes,
                {
                    "openid",
                    "email",
                    "https://www.googleapis.com/auth/calendar.app.created",
                    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
                    "https://www.googleapis.com/auth/calendar.events.readonly",
                },
            )
            self.assertNotIn("https://www.googleapis.com/auth/calendar", requested_scopes)
            self.assertEqual(parsed_auth.get("include_granted_scopes"), ["false"])
            state_val = unquote(parsed_auth["state"][0])

            # 2. Callback conecta cuenta, crea calendario "Sincronía" y sincroniza citas + eventos ocupados
            r_cb = self.client.get(
                "/api/v1/web/calendar/google/callback",
                params={"code": "fake-auth-code", "state": state_val},
                follow_redirects=False,
            )
            self.assertEqual(r_cb.status_code, 302)
            self.assertTrue(r_cb.headers["location"].startswith("sincronia://calendar-callback?status=google_connected"))

            st = self.client.get("/api/v1/web/calendar/status", headers=headers).json()
            self.assertTrue(st["googleConnected"])
            self.assertEqual(st["googleEmail"], "doctora.google@gmail.com")
            self.assertEqual(st["googleCalendarId"], "sincronia-cal-123")
            self.assertEqual(st["googleCalendarName"], "Sincronía")
            # Solo el calendario app-created queda editable; calendarios personales se devuelven en solo lectura
            cals_resp = self.client.get("/api/v1/web/calendar/google/calendars", headers=headers)
            self.assertEqual(cals_resp.status_code, 200)
            cals_by_id = {c["id"]: c for c in cals_resp.json()["items"]}
            self.assertFalse(cals_by_id["primary"]["canWrite"])
            self.assertEqual(cals_by_id["primary"]["accessRole"], "reader")
            self.assertTrue(cals_by_id["sincronia-cal-123"]["canWrite"])
            self.assertEqual(cals_by_id["sincronia-cal-123"]["accessRole"], "owner")
            # No permite redirigir escritura hacia "primary"
            r_switch = self.client.put(
                "/api/v1/web/calendar/settings",
                headers=headers,
                json={"googleCalendarId": "primary", "googleCalendarName": "Personal"},
            )
            self.assertEqual(r_switch.status_code, 200)
            self.assertEqual(r_switch.json()["googleCalendarId"], "sincronia-cal-123")
            # Eventos en Google Sincronía: 1 cita activa + 1 bloqueo (cancelada omitida)
            self.assertEqual(len(fake_state.events_by_cal["sincronia-cal-123"]), 2)
            # Eventos externos importados: solo g-ext-1 y g-ext-allday (g-echo-loop filtrado)
            ext_titles = {e["title"] for e in st["externalEvents"]}
            self.assertEqual(ext_titles, {"Reunión colegio", "Feriado"})

            # 3. Editar cita -> PATCH automático en Google
            r_upd = self.client.put(
                f"/api/v1/web/appointments/{c1['id']}",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": "Juan Pérez Updated",
                    "fecha": "2026-12-02T14:00:00Z",
                    "duracion": 60,
                    "modalidad": "Online",
                    "estado": "Agendada",
                },
            )
            self.assertEqual(r_upd.status_code, 200)
            synced_summaries = [ev["summary"] for ev in fake_state.events_by_cal["sincronia-cal-123"].values()]
            self.assertTrue(any("Juan Pérez Updated" in s for s in synced_summaries), synced_summaries)

            # 4. Eliminar cita -> DELETE automático en Google
            r_del = self.client.delete(f"/api/v1/web/appointments/{c1['id']}", headers=headers)
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(len(fake_state.events_by_cal["sincronia-cal-123"]), 1)

            # 5. Endpoint /sync también retorna externalCalendarEvents y dispara sync
            r_sync = self.client.post(
                "/api/v1/web/sync",
                headers=headers,
                json={"isInitialSync": False, "profileChanged": False},
            )
            self.assertEqual(r_sync.status_code, 200)
            self.assertEqual(len(r_sync.json()["externalCalendarEvents"]), 2)

            # 6. Desactivar 2-vías limpia eventos externos
            self.client.put("/api/v1/web/calendar/settings", headers=headers, json={"googleTwoWay": False})
            st_1way = self.client.get("/api/v1/web/calendar/status", headers=headers).json()
            self.assertEqual(st_1way["externalEvents"], [])

            # 7. Desconectar Google limpia tokens y links
            r_disc = self.client.delete("/api/v1/web/calendar/google", headers=headers)
            self.assertEqual(r_disc.status_code, 200)
            self.assertFalse(r_disc.json()["googleConnected"])

            # 8. Eliminar cuenta limpia tabla de calendario
            r_acc_del = self.client.delete("/api/v1/web/account", headers=headers)
            self.assertEqual(r_acc_del.status_code, 200)
    def test_google_redirect_uri_prefiere_env_o_host_canonico(self):
        from urllib.parse import parse_qs, urlparse

        captured_token_posts: list[dict] = []

        class _CaptureTokenAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url: str, data=None, json=None, headers=None):
                if url == calendar_sync.GOOGLE_OAUTH_TOKEN_URL:
                    captured_token_posts.append(dict(data or {}))
                    return _FakeResponse(
                        200,
                        {
                            "access_token": "tok-access",
                            "refresh_token": "tok-refresh",
                            "expires_in": 3600,
                        },
                    )
                if url == f"{calendar_sync.GOOGLE_CALENDAR_API_BASE}/calendars":
                    return _FakeResponse(200, {"id": "cal-sync-id", "summary": "Sincronía"})
                if "/events" in url:
                    return _FakeResponse(200, {"id": "g-ev-1", "etag": "etag-1"})
                raise AssertionError(f"POST inesperado: {url}")

            async def get(self, url: str, headers=None, params=None):
                if url == calendar_sync.GOOGLE_USERINFO_URL:
                    return _FakeResponse(200, {"email": "pro@appsincronia.cl"})
                if url.endswith("/users/me/calendarList"):
                    return _FakeResponse(200, {"items": []})
                if url.endswith("/events"):
                    return _FakeResponse(200, {"items": [], "nextSyncToken": "sync-tok-1"})
                raise AssertionError(f"GET inesperado: {url}")

        expected_callback = "https://appsincronia.cl/api/v1/web/calendar/google/callback"
        env_railway_url = {
            **self.env,
            "APP_PUBLIC_URL": "https://sincronia-web-backend-production.up.railway.app",
            "GOOGLE_CALENDAR_REDIRECT_URI": "",
        }
        with patch.dict(os.environ, env_railway_url, clear=False), patch(
            "calendar_sync.httpx.AsyncClient", _CaptureTokenAsyncClient
        ):
            headers, _, _, _, _ = self._register_and_seed_agenda()

            st_custom = self.client.get(
                "/api/v1/web/calendar/status",
                headers={**headers, "host": "appsincronia.cl"},
            ).json()
            self.assertEqual(st_custom["googleRedirectUri"], expected_callback)
            self.assertTrue(st_custom["feedUrlHttps"].startswith("https://appsincronia.cl/"))

            r_www = self.client.post(
                "/api/v1/web/calendar/google/oauth-start",
                headers={**headers, "x-forwarded-host": "www.appsincronia.cl"},
                json={"platform": "ios"},
            )
            self.assertEqual(r_www.status_code, 200, r_www.text)
            payload_www = r_www.json()
            self.assertEqual(payload_www["redirectUri"], expected_callback)
            parsed_qs = parse_qs(urlparse(payload_www["authUrl"]).query)
            self.assertEqual(parsed_qs["redirect_uri"], [expected_callback])

            r_cb = self.client.get(
                f"/api/v1/web/calendar/google/callback?code=ok-code&state={parsed_qs['state'][0]}",
                headers={"host": "appsincronia.cl"},
                follow_redirects=False,
            )
            self.assertEqual(r_cb.status_code, 302)
            self.assertEqual(len(captured_token_posts), 1)
            self.assertEqual(captured_token_posts[0]["redirect_uri"], expected_callback)

        env_explicit = {
            **env_railway_url,
            "GOOGLE_CALENDAR_REDIRECT_URI": expected_callback,
        }
        with patch.dict(os.environ, env_explicit, clear=False):
            r_exp = self.client.post(
                "/api/v1/web/calendar/google/oauth-start",
                headers=headers,
                json={"platform": "web"},
            )
            self.assertEqual(r_exp.status_code, 200, r_exp.text)
            self.assertEqual(r_exp.json()["redirectUri"], expected_callback)

    def test_migra_calendario_bloqueado_403_a_app_created(self):
        fake_state = _FakeGoogleState()
        fake_state.calendars.append(
            {
                "id": "manual-old-sincronia-id",
                "summary": "Sincronía",
                "description": "Calendario manual previo",
                "primary": False,
                "selected": True,
                "accessRole": "owner",
            }
        )
        fake_state.events_by_cal["manual-old-sincronia-id"] = {}

        class _RejectOldManualCalClient(_make_fake_httpx_client_cls(fake_state)):
            async def post(self, url: str, data=None, json=None, headers=None):
                if "/calendars/manual-old-sincronia-id/events" in url or "/calendars/primary/events" in url:
                    return _FakeResponse(403, {"error": {"message": "Insufficient Permission"}})
                return await super().post(url, data=data, json=json, headers=headers)

        with patch.dict(os.environ, self.env, clear=False), patch(
            "calendar_sync.httpx.AsyncClient", _RejectOldManualCalClient
        ):
            headers, _, _, _, _ = self._register_and_seed_agenda()
            # Simular usuario previo conectado con calendario manual "manual-old-sincronia-id"
            r_start = self.client.post("/api/v1/web/calendar/google/oauth-start", headers=headers, json={"platform": "web"})
            from urllib.parse import parse_qs, unquote, urlparse

            state_val = unquote(parse_qs(urlparse(r_start.json()["authUrl"]).query)["state"][0])
            r_cb = self.client.get(
                "/api/v1/web/calendar/google/callback",
                params={"code": "fake-code", "state": state_val},
                follow_redirects=False,
            )
            self.assertEqual(r_cb.status_code, 302)
            # Debe haber migrado automáticamente al nuevo calendario app-created "sincronia-cal-123"
            st = self.client.get("/api/v1/web/calendar/status", headers=headers).json()
            self.assertEqual(st["googleCalendarId"], "sincronia-cal-123")
            self.assertEqual(len(fake_state.events_by_cal["sincronia-cal-123"]), 2)

    def test_token_expirado_400_evita_reintentos_background_y_se_recupera_al_reconectar(self):
        fake_state = _FakeGoogleState()
        token_refresh_calls = 0

        class _ExpiringGoogleClient(_make_fake_httpx_client_cls(fake_state)):
            async def post(self, url: str, data=None, json=None, headers=None):
                nonlocal token_refresh_calls
                if url == calendar_sync.GOOGLE_OAUTH_TOKEN_URL and (data or {}).get("grant_type") == "refresh_token":
                    token_refresh_calls += 1
                    return _FakeResponse(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
                return await super().post(url, data=data, json=json, headers=headers)

        with patch.dict(os.environ, self.env, clear=False), patch(
            "calendar_sync.httpx.AsyncClient", _ExpiringGoogleClient
        ):
            headers, pac, _, _, _ = self._register_and_seed_agenda()
            r_start = self.client.post("/api/v1/web/calendar/google/oauth-start", headers=headers, json={"platform": "web"})
            from urllib.parse import parse_qs, unquote, urlparse

            state_val = unquote(parse_qs(urlparse(r_start.json()["authUrl"]).query)["state"][0])
            user_id = calendar_sync.verify_google_oauth_state(state_val)["uid"]
            r_cb = self.client.get(
                "/api/v1/web/calendar/google/callback",
                params={"code": "fake-code", "state": state_val},
                follow_redirects=False,
            )
            self.assertEqual(r_cb.status_code, 302)

            web_store = main.get_web_store()
            links_before = web_store.list_calendar_event_links(user_id, provider="google")
            self.assertEqual(len(links_before), 2)

            # Simular access token vencido para forzar refresh_token (HTTP 400 invalid_grant)
            web_store.update_google_calendar_tokens(
                user_id,
                access_token_enc=calendar_sync.encrypt_secret("ya29.expired"),
                token_expires_at=1.0,
            )

            r_sync = self.client.post("/api/v1/web/calendar/google/sync", headers=headers)
            self.assertEqual(r_sync.status_code, 200, r_sync.text)
            sync_payload = r_sync.json()
            self.assertFalse(sync_payload["ok"])
            self.assertTrue(sync_payload["syncResult"]["reconnectRequired"])
            self.assertTrue(sync_payload["status"]["googleReconnectRequired"])
            self.assertEqual(token_refresh_calls, 1)

            # Una segunda operación en agenda NO debe seguir spameando oauth2.googleapis.com en background
            r_appt = self.client.post(
                "/api/v1/web/appointments",
                headers=headers,
                json={
                    "pacienteID": pac["id"],
                    "nombrePaciente": pac["nombre"],
                    "fecha": "2026-12-15T16:00:00Z",
                    "duracion": 50,
                    "modalidad": "Online",
                    "estado": "Agendada",
                },
            )
            self.assertEqual(r_appt.status_code, 200, r_appt.text)
            self.assertEqual(token_refresh_calls, 1)

            # Al reconectar vía OAuth callback se limpian los errores y se conservan/actualizan los vínculos
            r_start2 = self.client.post("/api/v1/web/calendar/google/oauth-start", headers=headers, json={"platform": "web"})
            state_val2 = unquote(parse_qs(urlparse(r_start2.json()["authUrl"]).query)["state"][0])
            r_cb2 = self.client.get(
                "/api/v1/web/calendar/google/callback",
                params={"code": "new-code", "state": state_val2},
                follow_redirects=False,
            )
            self.assertEqual(r_cb2.status_code, 302)
            st2 = self.client.get("/api/v1/web/calendar/status", headers=headers).json()
            self.assertFalse(st2["googleReconnectRequired"])
            self.assertEqual(st2["googleLastError"], "")
            self.assertEqual(len(web_store.list_calendar_event_links(user_id, provider="google")), 3)


if __name__ == "__main__":
    unittest.main()
