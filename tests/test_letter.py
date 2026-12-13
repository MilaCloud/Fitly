"""Сопроводительное письмо: собирается из анализа и данных аккаунта, без демо-текста."""
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import api_client, letter
from fitly.context import AppContext
from fitly.web import create_server
from tests.test_auth import Client

RESUME = (
    "Анна Смирнова, аналитик данных. Разработала сервис на Python для загрузки заказов, "
    "он обрабатывает 20 тысяч строк в день. Написала SQL-запросы для отчётов в PostgreSQL "
    "и ускорила их на 40%."
)
VACANCY = (
    "Вакансия: Junior Data Engineer\nКомпания: ДатаФлоу\n"
    "Требования: Python, SQL, Kubernetes.\nОбязанности: поддержка пайплайнов данных."
)


def job_analysis(requirements, title="Junior Data Engineer", company="ДатаФлоу"):
    return {
        "job": {"id": "a" * 32, "title": title, "company": company},
        "analysis_id": "b" * 32,
        "analyzed_at": "2026-12-07T10:00:00+00:00",
        "requirements": requirements,
    }


ROWS = [
    {"requirement": "Python", "status": "covered", "weight": 1.5,
     "evidence": "Разработала сервис на Python для загрузки заказов"},
    {"requirement": "SQL", "status": "partial", "weight": 1.0, "evidence": "Написала SQL-запросы для отчётов"},
    {"requirement": "Docker", "status": "missing", "weight": 0.75, "evidence": ""},
    {"requirement": "Kubernetes", "status": "missing", "weight": 1.5, "evidence": ""},
]


class LetterBuilderTests(unittest.TestCase):
    @tests.local_fallback
    def test_letter_uses_only_analysis_facts_and_account_name(self):
        result = letter.generate_letter(job_analysis(ROWS), name="Анна")
        text = result["letter"]
        self.assertEqual(result["mode"], "template")
        self.assertIn("«Junior Data Engineer» в компании «ДатаФлоу»", text)
        self.assertIn("Разработала сервис на Python для загрузки заказов.", text)
        self.assertIn("Написала SQL-запросы для отчётов.", text)
        # Главный пробел — незакрытое требование с наибольшим весом.
        self.assertIn("«Kubernetes»", text)
        self.assertNotIn("Docker", text)
        self.assertTrue(text.endswith("С уважением,\nАнна"))
        for demo in ("Алексей", "Airflow", "ETL"):
            self.assertNotIn(demo, text)
        self.assertEqual(result["stats"], {"covered": 1, "partial": 1, "missing": 2})
        self.assertEqual(result["char_count"], len(text))
        self.assertEqual(result["warnings"], [])

    @tests.local_fallback
    def test_gap_can_be_omitted_and_title_overridden(self):
        result = letter.generate_letter(
            job_analysis(ROWS), name="Анна", mention_gap=False,
            title="Data Engineer", company="Другая компания", tone="motivated",
        )
        self.assertNotIn("Kubernetes", result["letter"])
        self.assertIn("«Data Engineer» в компании «Другая компания»", result["letter"])
        self.assertIn("хочу развиваться", result["letter"])

    @tests.local_fallback
    def test_no_confirmed_facts_and_no_name_give_warnings(self):
        rows = [{"requirement": "Go", "status": "missing", "weight": 1.0, "evidence": ""}]
        result = letter.generate_letter(job_analysis(rows), name="")
        self.assertEqual(len(result["warnings"]), 2)
        self.assertTrue(result["letter"].endswith("С уважением."))
        self.assertNotIn("подтверждённый опыт", result["letter"])

    def test_long_evidence_is_trimmed_and_duplicates_skipped(self):
        long_text = "Разработал " + "сервис данных " * 60
        rows = [
            {"requirement": "A", "status": "covered", "weight": 1.0, "evidence": long_text},
            {"requirement": "B", "status": "covered", "weight": 1.0, "evidence": long_text},
        ]
        facts = letter.select_facts(rows)
        self.assertEqual(len(facts["confirmed"]), 1)
        self.assertLessEqual(len(facts["confirmed"][0]["evidence"]), letter.MAX_EVIDENCE_LENGTH + 1)

    def test_ai_letter_is_used_when_configured(self):
        ai_text = "Здравствуйте! " + "Текст письма от модели. " * 20
        with patch.object(api_client, "is_configured", return_value=True), \
                patch.object(api_client, "complete_json", return_value={"letter": ai_text}) as call:
            result = letter.generate_letter(job_analysis(ROWS), name="Анна")
        self.assertEqual(result["mode"], "ai")
        self.assertEqual(result["letter"], ai_text.strip())
        payload = call.call_args[0][1]
        self.assertEqual(payload["name"], "Анна")
        self.assertEqual(payload["gap"], "Kubernetes")

    @tests.local_fallback
    def test_ai_failure_falls_back_to_template(self):
        with patch.object(api_client, "is_configured", return_value=True), \
                patch.object(api_client, "complete_json", side_effect=api_client.APIClientError("нет сети")):
            with self.assertLogs("fitly.letter", level="WARNING"):
                result = letter.generate_letter(job_analysis(ROWS), name="Анна")
        self.assertEqual(result["mode"], "template")
        self.assertIn("ИИ сейчас недоступен", result["notice"])
        self.assertIn("Разработала сервис", result["letter"])


class LetterApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.database_file = os.path.join(cls.temp_dir.name, "letter.sqlite3")
        cls.context = AppContext.create(cls.database_file)
        cls.server = create_server(cls.context, "127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = "http://127.0.0.1:%s" % cls.server.server_address[1]
        cls.anna = Client(cls.base_url)
        status, _ = cls.anna.json("/api/auth/register", "POST", {
            "email": "anna@example.com", "password": "anna-pass-123", "name": "Анна Смирнова",
        })
        assert status == 201
        cls.bob = Client(cls.base_url)
        status, _ = cls.bob.json("/api/auth/register", "POST", {
            "email": "bob@example.com", "password": "bob-pass-1234",
        })
        assert status == 201

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.temp_dir.cleanup()

    def analysed_job_id(self):
        status, result = self.anna.json("/api/analyze", "POST", {"resume": RESUME, "vacancy": VACANCY})
        self.assertEqual(status, 200, result)
        return result["tracker_job"]["id"]

    @tests.local_fallback
    def test_letter_is_built_from_saved_analysis(self):
        job_id = self.analysed_job_id()
        status, result = self.anna.json("/api/letter", "POST", {"job_id": job_id})
        self.assertEqual(status, 200, result)
        text = result["letter"]
        self.assertIn("Python", text)
        self.assertIn("Kubernetes", text)
        self.assertTrue(text.endswith("Анна Смирнова"))
        self.assertNotIn("Алексей", text)
        self.assertEqual(result["job"]["id"], job_id)
        self.assertEqual(result["mode"], "template")

    @tests.local_fallback
    def test_other_users_job_is_not_found(self):
        job_id = self.analysed_job_id()
        status, result = self.bob.json("/api/letter", "POST", {"job_id": job_id})
        self.assertEqual(status, 404, result)

    def test_job_without_analysis_and_bad_input(self):
        status, created = self.anna.json("/api/tracker/jobs", "POST", {"title": "QA", "company": "Тест", "status": "planned"})
        self.assertEqual(status, 201, created)
        status, result = self.anna.json("/api/letter", "POST", {"job_id": created["job"]["id"]})
        self.assertEqual(status, 422, result)
        status, result = self.anna.json("/api/letter", "POST", {"job_id": "../etc"})
        self.assertEqual(status, 400, result)

    def test_letter_requires_login(self):
        status, _ = Client(self.base_url).json("/api/letter", "POST", {"job_id": "a" * 32})
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
