"""Проверки импорта: локальный сервер, временная БД и имитация HTTPS-ответа HH."""
import gzip
import json
import os
import tempfile
import threading
import unittest
from email.message import Message
from http.client import HTTPConnection
from unittest.mock import MagicMock, patch

import tests  # noqa: F401
from fitly import config, database, hh, tracker
from fitly.auth import RateLimiter
from fitly.context import AppContext
from fitly.web import create_server
from fitly.web.api.hh import _MAX_RESPONSE

URL = "https://www.hh.ru/vacancy/123456789/?from=search&query=SQL%20Python#top"
VACANCY = {
    "id": "123456789", "name": "Инженер <i>данных</i>", "employer": {"name": "А &amp; Б"},
    "description": """<h3>Обязанности</h3><p>Писать код.</p><p>Обсуждать задачи с командой.</p>
        <p><strong>Требования:</strong></p><ul><li><p>Python</p></li><li>SQL &amp; Git</li></ul>
        <h3>Условия</h3><ol><li>Удалённо</li><li>ДМС</li></ol><div>Свободный<br>график</div>
        <!--маркер--><script>маркер</script><style>маркер</style><a href="маркер">Подробнее</a>
        <iframe>маркер</iframe><img src="маркер" onerror="маркер">""",
    "key_skills": [{"name": "Python"}, {"name": "C++"}, {"name": ""}],
    "contacts": {"email": "маркер"}, "branded_description": "маркер",
}


def response_for(data, status=200, compressed=False):
    response = MagicMock(status=status)
    response.__enter__.return_value = response
    response.headers = Message()
    response.headers["Content-Type"] = "application/json; charset=UTF-8"
    body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
    if compressed:
        body = gzip.compress(body)
        response.headers["Content-Encoding"] = "gzip"
    response.getheader.side_effect = response.headers.get
    response.read.side_effect = lambda n: body[:n]
    return response


class ContentTests(unittest.TestCase):
    def test_urls(self):
        for url in (URL, "https://hh.ru/vacancy/123456789", "HTTPS://HH.RU/vacancy/123456789?from=hh"):
            self.assertEqual(hh.vacancy_id(url), VACANCY["id"])

    def test_regional_subdomains_are_accepted(self):
        for host in ("novosibirsk", "ufa", "kazan", "spb", "ekaterinburg", "www", "nn", "a.b", "SPB"):
            for tail in ("/vacancy/123456789", "/vacancy/123456789/", "/vacancy/123456789?from=search&hhtmFrom=main#top"):
                with self.subTest(host=host, tail=tail):
                    self.assertEqual(hh.vacancy_id("https://%s.hh.ru%s" % (host, tail)), "123456789")

    def test_only_real_hh_domain_is_a_host(self):
        for host in ("hh.ru", "www.hh.ru", "spb.hh.ru", "Ufa.HH.RU", "a-b.hh.ru", "x1.y2.hh.ru"):
            self.assertTrue(hh.is_hh_host(host), host)
        for host in ("hh.ru.example.com", "not-hh.ru", "fakehh.ru", "hh.ruu", "hh.ru.", ".hh.ru", "..hh.ru",
                     "a..hh.ru", "-a.hh.ru", "a-.hh.ru", "hh.рф", "hh.com", "ru", "", "xhh.ru", "example.com/hh.ru",
                     "spb.hh.ru.evil.test", "spb-hh.ru", None, 5):
            self.assertFalse(hh.is_hh_host(host), host)

    def test_text(self):
        data = hh.vacancy_fields(VACANCY)
        self.assertEqual(data["skills"], ["Python", "C++"])
        self.assertEqual(tracker.tracker_fields_from_vacancy(data["text"]), ("Инженер данных", "А & Б"))
        self.assertNotIn("маркер", str(data))
        self.assertNotIn("<", str(data))
        self.assertIn("Обязанности\n\nПисать код.\n\nОбсуждать задачи с командой.", data["description"])
        self.assertIn("Требования:\n• Python\n• SQL & Git", data["description"])
        self.assertIn("Условия\n1. Удалённо\n2. ДМС", data["description"])
        self.assertIn("Свободный\nграфик", data["description"])
        self.assertTrue(data["text"].endswith("Ключевые навыки: Python, C++"))

    def test_nested_lists_and_comparisons(self):
        self.assertEqual(hh.plain_text("<ol><li>А<ul><li>Б</li></ul></li><li>В</li></ol>"), "1. А\n• Б\n2. В")
        self.assertEqual(hh.plain_text("x&lt;y"), "x<y")
        with self.assertRaises(ValueError):
            hh.plain_text("Начало<script>незакрытый блок")

    def test_optional_fields_and_long_description(self):
        description = "Начало. " + "Обязанность. " * 3500 + "Конец."
        result = hh.vacancy_fields(dict(id="1", name="Инженер", description=description, employer=None))
        self.assertEqual(result["text"], "Должность: Инженер\n\n" + description)
        self.assertIsNone(result["company"])
        self.assertEqual(result["skills"], [])

    def test_entities_and_scripts(self):
        self.assertEqual(hh.plain_text("Оклад&nbsp;&gt; 0 &lt;script&gt;шум&lt;/script&gt;"), "Оклад > 0")
        self.assertEqual(hh.plain_text("<template><b>шум</b></template>Разработка <b>API</b> и <i>БД</i>"), "Разработка API и БД")


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.context = AppContext.create(os.path.join(cls.tmp.name, "hh.db"))
        user, token, _ = cls.context.auth.register("hh@example.com", "example-pass-1")
        cls.uid = user["id"]
        cls.cookie = config.SESSION_COOKIE + "=" + token
        cls.server = create_server(cls.context, port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.tmp.cleanup()

    def setUp(self):
        self.context.rate_limiter = RateLimiter({})
        for key, value in (("HH_ACCESS_TOKEN", "test"), ("HH_USER_AGENT", "Otclick/1.0 (test@example.com)")):
            setting = patch.object(config, key, value)
            setting.start()
            self.addCleanup(setting.stop)
        client = patch("fitly.web.api.hh.HTTPSConnection")
        self.connection = client.start()
        self.addCleanup(client.stop)
        self.remote = self.connection.return_value
        self.remote.getresponse.return_value = response_for(VACANCY)

    def post(self, expected, url=URL, **extra):
        client = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(client.close)
        headers = {"Cookie": self.cookie, "Content-Type": "application/json", **extra}
        client.request("POST", "/api/hh/vacancy", json.dumps({"url": url}), headers)
        response = client.getresponse()
        self.headers = response.headers
        data = json.loads(response.read())
        self.assertEqual(response.status, expected, data)
        if expected != 200:
            self.assertTrue(data["error"])
            self.assertNotIn("маркер", str(data))
        return data

    def test_success_no_analysis(self):
        self.remote.getresponse.return_value = response_for(VACANCY, compressed=True)
        with patch("fitly.web.api.analysis.run_analysis") as analyze:
            self.assertEqual(self.post(200), hh.vacancy_fields(VACANCY))
            analyze.assert_not_called()
        self.connection.assert_called_once_with("api.hh.ru", timeout=8)
        self.remote.request.assert_called_once_with("GET", "/vacancies/123456789", headers={
            "Authorization": "Bearer test", "HH-User-Agent": config.HH_USER_AGENT, "Accept": "application/json"})
        self.remote.close.assert_called_once()
        self.assertEqual(self.headers["Cache-Control"], "no-store")
        for table in ("analyses", "tracker_jobs"):
            self.assertEqual(database.count_owned(table, self.uid, self.context.database_file), 0)

    def test_bad_urls_never_make_a_request(self):
        invalid = [None, [], 1, "", "hh.ru/vacancy/1", "http://hh.ru/vacancy/1", "https://hh.ru@evil.test/vacancy/1",
                   "https://user@hh.ru/vacancy/1", "https://hh.ru.example/vacancy/1",
                   "https://hh.ru.example.com/vacancy/1", "https://not-hh.ru/vacancy/1", "https://fakehh.ru/vacancy/1",
                   "https://spb.hh.ru.example.com/vacancy/1", "https://spb.hh.ru:8443/vacancy/1",
                   "https://user:pw@spb.hh.ru/vacancy/1", "https://spb.hh.ru@evil.test/vacancy/1",
                   "https://evil.test/https://spb.hh.ru/vacancy/1", "http://spb.hh.ru/vacancy/1",
                   "https://.hh.ru/vacancy/1", "https://spb.hh.ru./vacancy/1", "https://spb.hh.ru/resume/1",
                   "https://127.0.0.1/vacancy/1", "https://hh.ru:443/vacancy/1", "https://[hh.ru/vacancy/1",
                   "https://hh.ru\\@evil.test/vacancy/1", "https://hh.ru/search/vacancy?id=1", "https://hh.ru/resume/1",
                   "https://hh.ru/vacancy/?id=1", "https://hh.ru/vacancy/abc", "https://hh.ru/vacancy/123x",
                   "https://hh.ru/vacancy/１２", "https://hh.ru/vacancy/1/../2", "https://hh.ru/vacancy/1%2F2",
                   "https://hh.ru/vacancy/1?bad=%zx", "https://hh.ru/vacancy/1\r\nX:1", "https://hh.ru/vacancy/1/path"]
        for url in invalid:
            with self.subTest(url=url):
                self.post(400, url)
        self.connection.assert_not_called()

    def test_regional_subdomains_import_through_single_api_host(self):
        for url in ("https://hh.ru/vacancy/123456789", "https://novosibirsk.hh.ru/vacancy/123456789",
                    "https://ufa.hh.ru/vacancy/123456789?hhtmFrom=vacancy_search_list",
                    "https://kazan.hh.ru/vacancy/123456789/", "https://spb.hh.ru/vacancy/123456789",
                    "https://ekaterinburg.hh.ru/vacancy/123456789#x"):
            with self.subTest(url=url):
                self.connection.reset_mock()
                self.remote.getresponse.return_value = response_for(VACANCY)
                self.assertEqual(self.post(200, url), hh.vacancy_fields(VACANCY))
                # Поддомен региона наружу не уходит: всегда api.hh.ru и только числовой ID.
                self.connection.assert_called_once_with("api.hh.ru", timeout=8)
                self.remote.request.assert_called_once_with("GET", "/vacancies/123456789", headers={
                    "Authorization": "Bearer test", "HH-User-Agent": config.HH_USER_AGENT,
                    "Accept": "application/json"})

    def test_session_and_origin(self):
        self.post(401, Cookie="")
        self.post(403, Origin="https://example.com")
        self.connection.assert_not_called()

    def test_not_configured(self):
        with patch.object(config, "HH_ACCESS_TOKEN", ""):
            self.post(503)
        with patch.object(config, "HH_USER_AGENT", "bad\nheader"):
            self.post(503)
        self.connection.assert_not_called()

    def test_status_and_redirect(self):
        for status, expected in ((301, 502), (302, 502), (401, 403), (403, 403), (404, 404), (500, 502), (503, 502)):
            with self.subTest(status=status):
                response = response_for({"error": "маркер"}, status)
                response.headers["Location"] = "https://example.com/"
                self.remote.getresponse.return_value = response
                self.remote.request.reset_mock()
                self.post(expected)
                self.remote.request.assert_called_once()
                response.read.assert_not_called()

    def test_rate_limit(self):
        response = response_for({}, 429)
        response.headers["Retry-After"] = "45"
        self.remote.getresponse.return_value = response
        self.assertEqual(self.post(429)["retry_after"], 45)
        self.assertEqual(self.headers["Retry-After"], "45")
        self.remote.request.assert_called_once()

    def test_local_limit(self):
        self.context.rate_limiter = RateLimiter({"hh_import": (1, 60)})
        self.post(200)
        self.post(429)
        self.remote.request.assert_called_once()

    def test_timeout_and_network(self):
        for error, expected in ((TimeoutError(), 504), (OSError("маркер"), 502)):
            self.remote.request.side_effect = error
            self.post(expected)

    def test_unusable_data(self):
        for data in ([], {}, b"<html>", dict(VACANCY, id="2"), dict(VACANCY, description="<script>код</script>"),
                     dict(VACANCY, name=None), dict(VACANCY, description=None), b"x" * (_MAX_RESPONSE + 1)):
            self.remote.getresponse.return_value = response_for(data)
            self.post(502)
        self.remote.getresponse.return_value = response_for(dict(VACANCY, archived=True))
        self.post(410)
