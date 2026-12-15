"""Тесты защиты и надёжности: лимиты, заголовки, ошибки, документы, удаление аккаунта."""
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from io import BytesIO
from unittest.mock import patch

from pypdf import PdfWriter

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import config, database, documents
from fitly.analysis.rules import analyze_requirement
from fitly.auth import RateLimiter
from fitly.context import AppContext
from fitly.interview import InterviewSessionManager
from fitly.letter import build_template_letter, select_facts
from fitly.tracker import DEFAULT_COMPANY, split_title_company, tracker_fields_from_vacancy
from fitly.web import create_server
from fitly.web.handler import RequestHandler

RESUME = ("Python разработчик с опытом 5 лет. Разработал REST API на Django и PostgreSQL "
          "для сервиса доставки, сократил время ответа на 40%. Docker, Git, pytest.")
VACANCY = ("Вакансия: Python-разработчик, ООО Ромашка.\nТребования:\n- опыт Python от 3 лет\n"
           "- Django\n- PostgreSQL\n- Kubernetes")


def make_pdf():
    buffer = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(buffer)
    return buffer.getvalue()


def make_docx(paragraphs):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join("<w:p><w:r><w:t>%s</w:t></w:r></w:p>" % text for text in paragraphs)
    xml = '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="%s"><w:body>%s</w:body></w:document>' % (ns, body)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", xml)
    return buffer.getvalue()


class ServerTestCase(unittest.TestCase):
    """Поднимает сервер на временной базе; каждый тест получает свежего пользователя."""

    max_concurrent = None

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.database_file = os.path.join(cls.temp_dir.name, "fitly.sqlite3")
        cls.context = AppContext.create(cls.database_file)
        cls.server = create_server(cls.context, "127.0.0.1", 0, max_concurrent=cls.max_concurrent)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.temp_dir.cleanup()

    def request(self, method, path, payload=None, headers=None, body=None, cookie=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = dict(headers or {})
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        if cookie:
            headers["Cookie"] = cookie
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = raw
        return response, data

    def register(self, email=None, password="secret-pass-1"):
        email = email or "u%s@test.local" % time.monotonic_ns()
        response, data = self.request("POST", "/api/auth/register", {"email": email, "password": password, "name": "Тест"})
        self.assertEqual(response.status, 201, data)
        cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        return cookie, data["user"]


class StaticAndHeadersTests(ServerTestCase):
    def test_directory_listing_is_disabled(self):
        for path in ("/assets/", "/css/", "/js/"):
            response, data = self.request("GET", path)
            self.assertEqual(response.status, 404, path)
            self.assertNotIn(b"Directory listing", data if isinstance(data, bytes) else b"")

    def test_security_headers_and_hidden_version(self):
        response, _ = self.request("GET", "/index.html")
        self.assertEqual(response.status, 200)
        csp = response.getheader("Content-Security-Policy")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("https://fonts.googleapis.com", csp)
        self.assertIn("https://fonts.gstatic.com", csp)
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(response.getheader("Referrer-Policy"), "same-origin")
        self.assertNotIn("Python", response.getheader("Server"))
        self.assertIsNone(response.getheader("Strict-Transport-Security"))

    def test_hsts_only_with_secure_cookie(self):
        with patch.object(config, "COOKIE_SECURE", True):
            response, _ = self.request("GET", "/api/status")
        self.assertIn("max-age=", response.getheader("Strict-Transport-Security"))

    def test_static_html_has_no_inline_scripts(self):
        # CSP запрещает inline-скрипты: обработчики должны жить в js/.
        for name in os.listdir(config.STATIC_DIR):
            if name.endswith(".html"):
                with open(os.path.join(config.STATIC_DIR, name), encoding="utf-8") as file:
                    html = file.read()
                self.assertNotIn("onclick=", html, name)
                self.assertNotIn("<script>", html, name)

    def test_healthz(self):
        response, data = self.request("GET", "/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(data, {"status": "ok"})


class RequestErrorTests(ServerTestCase):
    def test_bad_content_length_is_400_without_internal_text(self):
        cookie, _ = self.register()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(
            b"POST /api/tracker/jobs HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Cookie: " + cookie.encode() + b"\r\nContent-Length: abc\r\n\r\n{}"
        )
        raw = b""
        while b"\r\n\r\n" not in raw or not raw.rstrip().endswith(b"}"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
        sock.close()
        self.assertIn(b" 400 ", raw.split(b"\r\n", 1)[0])
        self.assertNotIn(b"invalid literal", raw)

    def test_technical_value_error_is_hidden(self):
        cookie, _ = self.register()
        with patch("fitly.database.add_job", side_effect=ValueError("could not convert string to float")):
            response, data = self.request("POST", "/api/tracker/jobs", {"title": "A", "company": "B"}, cookie=cookie)
        self.assertEqual(response.status, 400)
        self.assertNotIn("convert", data["error"])

    def test_company_too_long_is_400(self):
        cookie, _ = self.register()
        response, data = self.request("POST", "/api/tracker/jobs",
                                      {"title": "Dev", "company": "A" * 161}, cookie=cookie)
        self.assertEqual(response.status, 400, data)
        response, data = self.request("POST", "/api/tracker/jobs",
                                      {"title": "Dev", "company": "A" * 160}, cookie=cookie)
        self.assertEqual(response.status, 201)
        job_id = data["job"]["id"]
        response, _ = self.request("PATCH", "/api/tracker/jobs/" + job_id, {"title": "B" * 200}, cookie=cookie)
        self.assertEqual(response.status, 400)

    def test_sec_fetch_site_cross_site_is_rejected(self):
        cookie, _ = self.register()
        response, _ = self.request("POST", "/api/tracker/jobs", {"title": "A", "company": "B"},
                                   headers={"Sec-Fetch-Site": "cross-site"}, cookie=cookie)
        self.assertEqual(response.status, 403)
        response, _ = self.request("POST", "/api/tracker/jobs", {"title": "A", "company": "B"},
                                   headers={"Sec-Fetch-Site": "same-origin"}, cookie=cookie)
        self.assertEqual(response.status, 201)


class RateLimitTests(ServerTestCase):
    def test_rate_limiter_counts_window(self):
        limiter = RateLimiter({"x": (2, 60)})
        self.assertEqual(limiter.hit("x", "k"), 0)
        self.assertEqual(limiter.hit("x", "k"), 0)
        self.assertGreater(limiter.hit("x", "k"), 0)
        self.assertEqual(limiter.hit("x", "other"), 0)
        self.assertEqual(limiter.hit("unknown", "k"), 0)

    @tests.local_fallback
    @tests.interview_available
    def test_endpoints_return_429_with_retry_after(self):
        cookie, _ = self.register()
        original = self.context.rate_limiter
        self.context.rate_limiter = RateLimiter({"analyze": (1, 60), "letter": (1, 60),
                                                 "interview": (1, 60), "register": (1, 60)})
        try:
            response, data = self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": VACANCY}, cookie=cookie)
            self.assertEqual(response.status, 200, data)
            job_id = data["tracker_job"]["id"]
            response, data = self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": VACANCY}, cookie=cookie)
            self.assertEqual(response.status, 429)
            self.assertGreater(int(response.getheader("Retry-After")), 0)

            self.assertEqual(self.request("POST", "/api/letter", {"job_id": job_id}, cookie=cookie)[0].status, 200)
            self.assertEqual(self.request("POST", "/api/letter", {"job_id": job_id}, cookie=cookie)[0].status, 429)

            reqs = {"requirements": ["Python", "SQL"]}
            self.assertEqual(self.request("POST", "/api/interview/start", reqs, cookie=cookie)[0].status, 200)
            self.assertEqual(self.request("POST", "/api/interview/start", reqs, cookie=cookie)[0].status, 429)

            payload = {"email": "rl1@test.local", "password": "secret-pass-1"}
            self.assertEqual(self.request("POST", "/api/auth/register", payload)[0].status, 201)
            payload["email"] = "rl2@test.local"
            response, _ = self.request("POST", "/api/auth/register", payload)
            self.assertEqual(response.status, 429)
            self.assertIsNotNone(response.getheader("Retry-After"))
        finally:
            self.context.rate_limiter = original

    def test_login_429_has_retry_after_header(self):
        self.register("lock@test.local")
        for _ in range(5):
            self.request("POST", "/api/auth/login", {"email": "lock@test.local", "password": "wrong-pass-1"})
        response, data = self.request("POST", "/api/auth/login", {"email": "lock@test.local", "password": "wrong-pass-1"})
        self.assertEqual(response.status, 429)
        self.assertEqual(int(response.getheader("Retry-After")), data["retry_after"])
        self.context.auth.throttle.reset("ip:127.0.0.1")

    def test_failed_login_is_logged(self):
        with self.assertLogs("fitly.auth.service", level="WARNING") as logs:
            self.request("POST", "/api/auth/login", {"email": "ghost@test.local", "password": "nope-pass-1"})
        self.assertTrue(any("Неудачный вход" in line for line in logs.output))
        self.context.auth.throttle.reset("ip:127.0.0.1")


class ProxyAndThrottleTests(ServerTestCase):
    def test_trusted_proxy_uses_last_forwarded_address(self):
        self.register("proxy@test.local")
        with patch.object(config, "TRUST_PROXY", True):
            for _ in range(5):
                self.request("POST", "/api/auth/login", {"email": "proxy@test.local", "password": "bad-pass-1"},
                             headers={"X-Forwarded-For": "spoof, 10.0.0.7"})
        self.assertGreater(self.context.auth.throttle.retry_after("ip:10.0.0.7"), 0)
        self.assertEqual(self.context.auth.throttle.retry_after("ip:127.0.0.1"), 0)

    def test_untrusted_proxy_header_is_ignored(self):
        self.request("POST", "/api/auth/login", {"email": "x@test.local", "password": "bad-pass-1"},
                     headers={"X-Forwarded-For": "10.9.9.9"})
        self.assertNotIn("ip:10.9.9.9", self.context.auth.throttle._failures)
        self.context.auth.throttle.reset("ip:127.0.0.1", "email:x@test.local")

    def test_successful_login_resets_ip_counter(self):
        self.register("ok@test.local")
        for _ in range(3):
            self.request("POST", "/api/auth/login", {"email": "ok@test.local", "password": "bad-pass-1"})
        response, _ = self.request("POST", "/api/auth/login", {"email": "ok@test.local", "password": "secret-pass-1"})
        self.assertEqual(response.status, 200)
        self.assertNotIn("ip:127.0.0.1", self.context.auth.throttle._failures)


class ConcurrencyTests(ServerTestCase):
    max_concurrent = 1

    def test_socket_timeout_is_set(self):
        self.assertEqual(RequestHandler.timeout, config.SOCKET_TIMEOUT)
        self.assertGreater(RequestHandler.timeout, 0)

    def test_extra_connections_get_503(self):
        # Первое соединение молчит и занимает единственный слот.
        idle = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        time.sleep(0.2)
        try:
            response, _ = self.request("GET", "/api/status")
            self.assertEqual(response.status, 503)
        finally:
            idle.close()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                if self.request("GET", "/api/status")[0].status == 200:
                    break
            except OSError:
                pass
            time.sleep(0.1)
        else:
            self.fail("Слот не освободился после закрытия соединения")

    def test_reject_threads_are_bounded(self):
        # Пул для ответов 503 исчерпан: соединение закрывается сразу, новый поток не создаётся.
        server_side, client_side = socket.socketpair()
        acquired = 0
        while self.server._reject_slots.acquire(blocking=False):
            acquired += 1
        try:
            # При исчерпанном пуле сервер должен закрыть сокет синхронно,
            # не пытаясь создать дополнительный поток. active_count() здесь
            # не подходит: параллельные потоки сервера могут завершиться
            # между двумя измерениями и дать нестабильный результат.
            with patch.object(threading.Thread, "start") as start_thread:
                self.server._reject(server_side)
                start_thread.assert_not_called()
            client_side.settimeout(2)
            self.assertEqual(client_side.recv(1024), b"")
        finally:
            for _ in range(acquired):
                self.server._reject_slots.release()
            client_side.close()

    def test_rejected_client_reads_503_after_sending_request(self):
        # Запрос клиента дочитывается до закрытия: иначе ОС шлёт RST и клиент не видит 503.
        server_side, client_side = socket.socketpair()
        client_side.sendall(b"GET /api/status HTTP/1.1\r\nHost: x\r\n\r\n")
        self.server._reject(server_side)
        client_side.settimeout(5)
        data = b""
        while True:
            chunk = client_side.recv(4096)
            if not chunk:
                break
            data += chunk
        client_side.close()
        self.assertTrue(data.startswith(b"HTTP/1.1 503"), data)


class InterviewCapTests(unittest.TestCase):
    @tests.interview_available
    def test_per_user_cap_does_not_evict_others(self):
        manager = InterviewSessionManager(max_sessions_per_user=2)
        other = manager.start_session(["Python"], user_id="other")["session_id"]
        ids = [manager.start_session(["Python", "SQL"], user_id="spammer")["session_id"] for _ in range(10)]
        own = [sid for sid, s in manager._sessions.items() if s["user_id"] == "spammer"]
        self.assertEqual(len(own), 2)
        self.assertEqual(set(own), set(ids[-2:]))
        self.assertIn(other, manager._sessions)

    @tests.interview_available
    def test_forget_user(self):
        manager = InterviewSessionManager()
        manager.start_session(["Python"], user_id="a")
        keep = manager.start_session(["Python"], user_id="b")["session_id"]
        manager.forget_user("a")
        self.assertEqual(list(manager._sessions), [keep])


@tests.local_fallback
class AnalysisTransactionTests(ServerTestCase):
    def test_failed_pdf_save_rolls_back_analysis(self):
        cookie, user = self.register()
        boundary = "----fitlytest"
        pdf = make_pdf()
        parts = []
        for name, value in (("resume", RESUME), ("vacancy", VACANCY)):
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode())
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"resume_pdf\"; filename=\"cv.pdf\"\r\n"
                      "Content-Type: application/pdf\r\n\r\n" % boundary).encode() + pdf + b"\r\n")
        body = b"".join(parts) + ("--%s--\r\n" % boundary).encode()
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
        with patch("fitly.database._insert_document", side_effect=sqlite3.OperationalError("disk full")):
            response, _ = self.request("POST", "/api/analyze", body=body, headers=headers, cookie=cookie)
        self.assertEqual(response.status, 500)
        self.assertEqual(database.count_owned("analyses", user["id"], self.database_file), 0)
        self.assertEqual(database.count_owned("tracker_jobs", user["id"], self.database_file), 0)

        response, data = self.request("POST", "/api/analyze", body=body, headers=headers, cookie=cookie)
        self.assertEqual(response.status, 200, data)
        self.assertTrue(data["tracker_job"]["has_resume_pdf"])

    def test_docx_resume_is_accepted_for_analysis_only(self):
        cookie, user = self.register()
        boundary = "----fitlydocx"
        docx = make_docx(RESUME.split(". "))
        body = (("--%s\r\nContent-Disposition: form-data; name=\"vacancy\"\r\n\r\n%s\r\n" % (boundary, VACANCY)).encode()
                + ("--%s\r\nContent-Disposition: form-data; name=\"resume_pdf\"; filename=\"cv.docx\"\r\n\r\n" % boundary).encode()
                + docx + ("\r\n--%s--\r\n" % boundary).encode())
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
        response, data = self.request("POST", "/api/analyze", body=body, headers=headers, cookie=cookie)
        self.assertEqual(response.status, 200, data)
        self.assertFalse(data["tracker_job"]["has_resume_pdf"])
        # В трекер DOCX не прикрепляется.
        job_id = data["tracker_job"]["id"]
        response, data = self.request("POST", "/api/tracker/jobs/%s/documents" % job_id, body=body,
                                      headers=headers, cookie=cookie)
        self.assertEqual(response.status, 400)


class QuotaTests(ServerTestCase):
    def test_per_user_job_and_analysis_limits(self):
        cookie, _ = self.register()
        with patch.object(config, "MAX_JOBS_PER_USER", 1):
            self.assertEqual(self.request("POST", "/api/tracker/jobs", {"title": "A", "company": "B"}, cookie=cookie)[0].status, 201)
            response, data = self.request("POST", "/api/tracker/jobs", {"title": "A", "company": "B"}, cookie=cookie)
            self.assertEqual(response.status, 409)
            response, _ = self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": VACANCY}, cookie=cookie)
            self.assertEqual(response.status, 409)
        with patch.object(config, "MAX_ANALYSES_PER_USER", 0):
            response, _ = self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": VACANCY}, cookie=cookie)
            self.assertEqual(response.status, 409)


@tests.local_fallback
class DeleteAccountTests(ServerTestCase):
    def test_delete_requires_password_and_removes_everything(self):
        cookie, user = self.register()
        other_cookie, other = self.register()
        response, data = self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": VACANCY}, cookie=cookie)
        self.assertEqual(response.status, 200)
        self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": VACANCY}, cookie=other_cookie)
        self.request("POST", "/api/interview/start", {"requirements": ["Python"]}, cookie=cookie)

        response, _ = self.request("POST", "/api/auth/delete", {"password": "wrong-pass-1"}, cookie=cookie)
        self.assertEqual(response.status, 400)
        response, data = self.request("POST", "/api/auth/delete", {"password": "secret-pass-1"}, cookie=cookie)
        self.assertEqual(response.status, 200, data)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))

        self.assertEqual(self.request("GET", "/api/auth/me", cookie=cookie)[0].status, 401)
        connection = sqlite3.connect(self.database_file)
        try:
            for table in ("users", "analyses", "tracker_jobs", "interview_sessions", "auth_sessions"):
                column = "id" if table == "users" else "user_id"
                count = connection.execute("SELECT COUNT(*) FROM %s WHERE %s = ?" % (table, column), (user["id"],)).fetchone()[0]
                self.assertEqual(count, 0, table)
        finally:
            connection.close()
        self.assertFalse(any(s.get("user_id") == user["id"] for s in self.context.interview_sessions._sessions.values()))
        # Данные другого пользователя не тронуты.
        self.assertEqual(database.count_owned("analyses", other["id"], self.database_file), 1)


class DocumentSafetyTests(unittest.TestCase):
    def test_page_limit_checked(self):
        writer = PdfWriter()
        for _ in range(config.MAX_PDF_PAGES + 1):
            writer.add_blank_page(width=10, height=10)
        buffer = BytesIO()
        writer.write(buffer)
        with self.assertRaises(ValueError):
            documents.extract_pdf_text(buffer.getvalue())

    def test_parse_timeout(self):
        def slow(_data):
            time.sleep(2)
            return "late"
        with patch.object(documents, "_extract_pdf_text", slow), patch.object(documents, "PDF_PARSE_TIMEOUT", 0.2):
            with self.assertRaises(documents.DocumentError) as caught:
                documents.extract_pdf_text(make_pdf())
        self.assertEqual(caught.exception.status, 413)

    def test_docx_text_and_bombs(self):
        self.assertEqual(documents.extract_docx_text(make_docx(["Привет", "Мир"])), "Привет\nМир")
        with self.assertRaises(ValueError):
            documents.extract_docx_text(b"PK not a zip")
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')
        with self.assertRaises(ValueError):
            documents.extract_docx_text(buffer.getvalue())
        with patch.object(documents, "MAX_DOCX_XML_SIZE", 10):
            with self.assertRaises(ValueError):
                documents.extract_docx_text(make_docx(["Длинный текст абзаца"]))


class LetterAndAnalysisTextTests(unittest.TestCase):
    def test_title_company_split(self):
        self.assertEqual(split_title_company("Python-разработчик, ООО Ромашка."), ("Python-разработчик", "ООО Ромашка"))
        self.assertEqual(split_title_company("Аналитик в компании Яндекс"), ("Аналитик", "Яндекс"))
        self.assertEqual(split_title_company("Frontend, React"), ("Frontend, React", ""))
        self.assertEqual(tracker_fields_from_vacancy(VACANCY), ("Python-разработчик", "ООО Ромашка"))

    def test_letter_omits_placeholder_company(self):
        facts = select_facts([])
        letter = build_template_letter("Аналитик", DEFAULT_COMPANY, facts)
        self.assertNotIn(DEFAULT_COMPANY, letter)
        self.assertIn("на вакансию «Аналитик».", letter)
        letter = build_template_letter("Аналитик", "ООО Ромашка", facts, tone="motivated")
        self.assertIn("«Аналитик» в компании «ООО Ромашка».", letter)

    def test_partial_status_has_reason(self):
        row = analyze_requirement("Навыки: Django, PostgreSQL, Docker.", {"text": "Django", "weight": 1.0})
        self.assertEqual(row["status"], "partial")
        self.assertIn("без описания", row["reason"])
        row = analyze_requirement("Навыки: Docker.", {"text": "Kubernetes", "weight": 1.0})
        self.assertEqual(row["status"], "missing")
        self.assertTrue(row["reason"])


class DotenvWarningTests(unittest.TestCase):
    def test_non_utf8_env_warns(self):
        from fitly import env
        with tempfile.TemporaryDirectory() as temp_dir:
            with open(os.path.join(temp_dir, ".env"), "wb") as file:
                file.write("FITLY_TEST_WARN=значение\n".encode("cp1251"))
            with patch.object(env, "ROOT", temp_dir), patch("sys.stderr") as stderr, \
                    patch.dict(os.environ, {}, clear=False):
                env.load_dotenv()
                self.assertEqual(os.environ.get("FITLY_TEST_WARN"), "значение")
            written = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("не в UTF-8", written)


if __name__ == "__main__":
    unittest.main()
