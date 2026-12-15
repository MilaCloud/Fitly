"""Тесты авторизации: пароли, сессии, защита маршрутов и изоляция данных."""
import json
import os
import tempfile
import threading
import unittest
from datetime import timedelta
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import database
from fitly.auth import AuthError, AuthService
from fitly.auth.passwords import hash_password, verify_password
from fitly.auth.throttle import LoginThrottle
from fitly.context import AppContext
from fitly.web import create_server

REQUIREMENTS = [{"requirement": "Python", "category": "hard"}, {"requirement": "SQL", "category": "hard"}]


class PasswordTests(unittest.TestCase):
    def test_hash_roundtrip(self):
        stored = hash_password("correct horse 1")
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertTrue(verify_password("correct horse 1", stored))
        self.assertFalse(verify_password("correct horse 2", stored))

    def test_same_password_gets_different_salt(self):
        self.assertNotEqual(hash_password("same-pass-1"), hash_password("same-pass-1"))

    def test_malformed_hash_is_rejected(self):
        self.assertFalse(verify_password("x", "not-a-hash"))
        self.assertFalse(verify_password("x", "bcrypt$1$2$3$a$b"))


class ThrottleTests(unittest.TestCase):
    def test_blocks_after_limit_and_resets(self):
        throttle = LoginThrottle(max_failures=2, window_seconds=60)
        self.assertEqual(throttle.retry_after("k"), 0)
        throttle.record_failure("k")
        throttle.record_failure("k")
        self.assertGreater(throttle.retry_after("k"), 0)
        throttle.reset("k")
        self.assertEqual(throttle.retry_after("k"), 0)


class AuthServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_file = os.path.join(self.temp_dir.name, "auth.sqlite3")
        database.initialize(self.database_file)
        self.auth = AuthService(self.database_file)

    def tearDown(self):
        self.temp_dir.cleanup()

    def assertAuthError(self, status, func, *args, **kwargs):
        with self.assertRaises(AuthError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def test_register_and_login(self):
        user, token, _ = self.auth.register(" Anna@Example.COM ", "secret-pass-1", "Анна")
        self.assertEqual(user["email"], "anna@example.com")
        self.assertNotIn("password_hash", user)
        self.assertEqual(self.auth.user_for_token(token)["id"], user["id"])
        logged_in, second_token = self.auth.login("ANNA@example.com", "secret-pass-1")
        self.assertEqual(logged_in["id"], user["id"])
        self.assertNotEqual(token, second_token)

    def test_registration_validation(self):
        self.assertAuthError(400, self.auth.register, "not-an-email", "secret-pass-1")
        self.assertAuthError(400, self.auth.register, "a@b.co", "short1")
        self.assertAuthError(400, self.auth.register, "a@b.co", "12345678901")
        self.assertAuthError(400, self.auth.register, "a@b.co", "onlyletters")

    def test_duplicate_email_is_rejected_case_insensitive(self):
        self.auth.register("dup@example.com", "secret-pass-1")
        self.assertAuthError(409, self.auth.register, "DUP@example.com", "secret-pass-2")

    def test_wrong_password_and_unknown_email_give_same_error(self):
        self.auth.register("user@example.com", "secret-pass-1")
        wrong = self.assertAuthError(401, self.auth.login, "user@example.com", "wrong-pass-1")
        unknown = self.assertAuthError(401, self.auth.login, "nobody@example.com", "wrong-pass-1")
        self.assertEqual(wrong.message, unknown.message)

    def test_login_is_throttled_after_repeated_failures(self):
        self.auth.register("brute@example.com", "secret-pass-1")
        for _ in range(5):
            self.assertAuthError(401, self.auth.login, "brute@example.com", "bad-pass-1", ip="1.2.3.4")
        error = self.assertAuthError(429, self.auth.login, "brute@example.com", "secret-pass-1", ip="1.2.3.4")
        self.assertGreater(error.retry_after, 0)

    def test_logout_invalidates_token(self):
        _, token, _ = self.auth.register("out@example.com", "secret-pass-1")
        self.auth.logout(token)
        self.assertIsNone(self.auth.user_for_token(token))

    def test_expired_session_is_rejected(self):
        auth = AuthService(self.database_file, session_ttl=timedelta(seconds=-1))
        _, token, _ = auth.register("old@example.com", "secret-pass-1")
        self.assertIsNone(auth.user_for_token(token))

    def test_token_is_not_stored_in_plain_text(self):
        _, token, _ = self.auth.register("hash@example.com", "secret-pass-1")
        with database.transaction(self.database_file) as connection:
            stored = [row[0] for row in connection.execute("SELECT token_hash FROM auth_sessions")]
        self.assertNotIn(token, stored)

    def test_change_password_revokes_other_sessions(self):
        user, first_token, _ = self.auth.register("pw@example.com", "secret-pass-1")
        _, second_token = self.auth.login("pw@example.com", "secret-pass-1")
        self.assertAuthError(400, self.auth.change_password, user["id"], "wrong-pass-1", "new-secret-2", first_token)
        self.auth.change_password(user["id"], "secret-pass-1", "new-secret-2", first_token)
        self.assertIsNotNone(self.auth.user_for_token(first_token))
        self.assertIsNone(self.auth.user_for_token(second_token))
        self.assertAuthError(401, self.auth.login, "pw@example.com", "secret-pass-1")
        self.auth.login("pw@example.com", "new-secret-2")

    def test_first_user_claims_data_created_before_auth(self):
        legacy_job = database.add_job("Legacy Analyst", "Old Co", "planned", self.database_file)
        first, _, claimed = self.auth.register("first@example.com", "secret-pass-1")
        second, _, second_claimed = self.auth.register("second@example.com", "secret-pass-1")
        self.assertTrue(claimed)
        self.assertFalse(second_claimed)
        self.assertEqual(database.get_job_owner(legacy_job["id"], self.database_file), (True, first["id"]))
        self.assertEqual(database.list_jobs(self.database_file, second["id"]), [])

    def test_registration_can_be_disabled(self):
        auth = AuthService(self.database_file, allow_registration=False)
        self.assertAuthError(403, auth.register, "closed@example.com", "secret-pass-1")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    """HTTP-клиент со своими cookie: один объект = один браузер."""

    def __init__(self, base_url):
        self.base_url = base_url
        self.cookies = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.cookies), _NoRedirect)

    def request(self, path, method="GET", payload=None, headers=None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        all_headers = {"Content-Type": "application/json"}
        all_headers.update(headers or {})
        request = Request(self.base_url + path, data=body, method=method, headers=all_headers)
        try:
            with self.opener.open(request, timeout=5) as response:
                return response.status, response.headers, response.read()
        except HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    def json(self, path, method="GET", payload=None, headers=None):
        status, _headers, body = self.request(path, method, payload, headers)
        return status, json.loads(body.decode("utf-8")) if body else None


class AuthApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.context = AppContext.create(os.path.join(cls.temp_dir.name, "api.sqlite3"))
        cls.server = create_server(cls.context, "127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = "http://127.0.0.1:%s" % cls.server.server_address[1]
        cls.alice = cls.make_user("alice@example.com")
        cls.bob = cls.make_user("bob@example.com")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.temp_dir.cleanup()

    @classmethod
    def make_user(cls, email):
        client = Client(cls.base_url)
        status, payload = client.json("/api/auth/register", "POST", {"email": email, "password": "secret-pass-1"})
        assert status == 201, payload
        return client

    def test_api_requires_login(self):
        anonymous = Client(self.base_url)
        for method, path in (("GET", "/api/tracker/jobs"), ("GET", "/api/history"),
                             ("GET", "/api/auth/me"), ("POST", "/api/tracker/jobs")):
            status, payload = anonymous.json(path, method, {} if method == "POST" else None)
            self.assertEqual(status, 401, path)
            self.assertIn("error", payload)

    def test_status_endpoint_stays_public(self):
        status, _payload = Client(self.base_url).json("/api/status")
        self.assertEqual(status, 200)

    def test_protected_pages_redirect_to_login(self):
        anonymous = Client(self.base_url)
        status, headers, _ = anonymous.request("/tracker.html")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/login.html?next=/tracker.html")
        self.assertEqual(anonymous.request("/index.html")[0], 200)
        self.assertEqual(anonymous.request("/login.html")[0], 200)
        self.assertEqual(self.alice.request("/tracker.html")[0], 200)

    def test_session_cookie_flags(self):
        client = Client(self.base_url)
        status, headers, _ = client.request(
            "/api/auth/register", "POST", {"email": "cookie@example.com", "password": "secret-pass-1"}
        )
        self.assertEqual(status, 201)
        cookie = headers["Set-Cookie"]
        self.assertIn("fitly_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

    def test_me_login_and_logout(self):
        client = Client(self.base_url)
        status, payload = client.json("/api/auth/login", "POST", {"email": "alice@example.com", "password": "nope-pass-1"})
        self.assertEqual(status, 401)
        status, payload = client.json("/api/auth/login", "POST", {"email": "alice@example.com", "password": "secret-pass-1"})
        self.assertEqual(status, 200)
        status, payload = client.json("/api/auth/me")
        self.assertEqual((status, payload["user"]["email"]), (200, "alice@example.com"))
        self.assertEqual(client.json("/api/auth/logout", "POST", {})[0], 200)
        self.assertEqual(client.json("/api/auth/me")[0], 401)

    def test_rejected_request_body_is_drained(self):
        """401 до чтения тела не должен обрывать соединение (WinError 10053 на Windows)."""
        import socket
        body = b"{" + b" " * 2_000_000 + b"}"
        host, port = self.server.server_address[:2]
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(
                b"POST /api/tracker/jobs HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body)
            )
            sock.sendall(body)
            response = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                response += chunk
        self.assertTrue(response.startswith(b"HTTP/1.0 401"), response[:80])

    def test_cross_site_post_is_rejected(self):
        status, _ = self.alice.json("/api/tracker/jobs", "POST", {"title": "X", "company": "Y"},
                                    headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.alice.json("/api/tracker/jobs", "POST", {"title": "Same origin", "company": "Y"},
                                    headers={"Origin": self.base_url})
        self.assertEqual(status, 201)

    def test_users_see_only_their_own_jobs(self):
        status, payload = self.alice.json("/api/tracker/jobs", "POST", {"title": "Alice Analyst", "company": "A Co"})
        self.assertEqual(status, 201)
        job_id = payload["job"]["id"]

        bob_jobs = self.bob.json("/api/tracker/jobs")[1]["jobs"]
        self.assertNotIn(job_id, [job["id"] for job in bob_jobs])
        alice_jobs = self.alice.json("/api/tracker/jobs")[1]["jobs"]
        self.assertIn(job_id, [job["id"] for job in alice_jobs])

        # Чужая карточка для Bob неотличима от несуществующей.
        self.assertEqual(self.bob.json("/api/tracker/jobs/" + job_id, "PATCH", {"status": "sent"})[0], 404)
        self.assertEqual(self.bob.json("/api/tracker/jobs/%s/requirements" % job_id)[0], 404)
        self.assertEqual(self.bob.request("/api/tracker/jobs/%s/documents/resume" % job_id)[0], 404)
        self.assertEqual(self.alice.json("/api/tracker/jobs/" + job_id, "PATCH", {"status": "sent"})[0], 200)

        # Удалить можно только свою карточку.
        self.assertEqual(self.bob.json("/api/tracker/jobs/" + job_id, "DELETE")[0], 404)
        alice_jobs = self.alice.json("/api/tracker/jobs")[1]["jobs"]
        self.assertIn(job_id, [job["id"] for job in alice_jobs])
        self.assertEqual(self.alice.json("/api/tracker/jobs/" + job_id, "DELETE")[0], 200)
        alice_jobs = self.alice.json("/api/tracker/jobs")[1]["jobs"]
        self.assertNotIn(job_id, [job["id"] for job in alice_jobs])

    @tests.local_fallback
    def test_analysis_and_history_are_private(self):
        resume = "Python разработчик. Опыт работы с SQL, PostgreSQL, Docker и Git. Делал REST API на Flask и писал тесты."
        vacancy = "Вакансия: Backend-разработчик\nКомпания: Private Co\nТребования: Python, SQL, Docker, Git, опыт REST API."
        status, result = self.alice.json("/api/analyze", "POST", {"resume": resume, "vacancy": vacancy})
        self.assertEqual(status, 200, result)
        history_id = result["history_id"]
        job_id = result["tracker_job"]["id"]

        alice_history = [item["id"] for item in self.alice.json("/api/history")[1]["analyses"]]
        bob_history = [item["id"] for item in self.bob.json("/api/history")[1]["analyses"]]
        self.assertIn(history_id, alice_history)
        self.assertNotIn(history_id, bob_history)
        self.assertEqual(self.alice.json("/api/tracker/jobs/%s/requirements" % job_id)[0], 200)
        self.assertEqual(self.bob.json("/api/tracker/jobs/%s/requirements" % job_id)[0], 404)

    @tests.interview_available
    def test_interview_session_belongs_to_its_owner(self):
        status, started = self.alice.json("/api/interview/start", "POST", {"requirements": REQUIREMENTS})
        self.assertEqual(status, 200, started)
        session_id = started["session_id"]
        self.assertEqual(self.alice.json("/api/interview/session/" + session_id)[0], 200)
        self.assertEqual(self.bob.json("/api/interview/session/" + session_id)[0], 404)
        status, _ = self.bob.json("/api/interview/answer", "POST", {"session_id": session_id, "skip": True})
        self.assertEqual(status, 400)


    def test_dashboard_is_empty_for_new_user(self):
        newcomer = self.make_user("newcomer@example.com")
        status, payload = newcomer.json("/api/dashboard")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["stats"]["analyses"], 0)
        self.assertEqual(payload["stats"]["active_jobs"], 0)
        self.assertIsNone(payload["stats"]["average_score"])
        self.assertEqual(payload["activity"], [])
        self.assertEqual(payload["next_actions"][0]["kind"], "first_analysis")
        self.assertEqual(Client(self.base_url).json("/api/dashboard")[0], 401)

    @tests.local_fallback
    def test_dashboard_counts_only_own_data(self):
        owner = self.make_user("dash-owner@example.com")
        stranger = self.make_user("dash-stranger@example.com")
        resume = "Python разработчик. Опыт работы с SQL, PostgreSQL, Docker и Git. Делал REST API на Flask и писал тесты."
        vacancy = "Вакансия: Backend-разработчик\nКомпания: Dash Co\nТребования: Python, SQL, Docker, Kubernetes, опыт REST API."
        status, analysis = owner.json("/api/analyze", "POST", {"resume": resume, "vacancy": vacancy})
        self.assertEqual(status, 200, analysis)
        status, done = owner.json("/api/tracker/jobs", "POST", {"title": "Done", "company": "Old Co", "status": "result"})
        self.assertEqual(status, 201, done)
        status, upcoming = owner.json("/api/tracker/jobs", "POST", {"title": "Data Engineer", "company": "Next Co", "status": "interview"})
        self.assertEqual(status, 201, upcoming)

        status, payload = owner.json("/api/dashboard")
        self.assertEqual(status, 200, payload)
        stats = payload["stats"]
        self.assertEqual(stats["analyses"], 1)
        # Анализ создал карточку «Планирую», плюс «Интервью»; «Результат» не активна.
        self.assertEqual(stats["active_jobs"], 2)
        self.assertEqual(stats["average_score"], analysis["score"])
        self.assertEqual(stats["jobs_by_status"]["result"], 1)
        kinds = [action["kind"] for action in payload["next_actions"]]
        self.assertEqual(kinds[0], "prepare_interview")
        self.assertIn("send_planned", kinds)
        self.assertIn("analysis", [item["type"] for item in payload["activity"]])
        self.assertLessEqual(len(payload["next_actions"]), 3)

        status, other = stranger.json("/api/dashboard")
        self.assertEqual(status, 200)
        self.assertEqual((other["stats"]["analyses"], other["stats"]["active_jobs"]), (0, 0))
        self.assertEqual(other["activity"], [])


if __name__ == "__main__":
    unittest.main()
