"""Регрессионные тесты исправлений: ввод резюме, уровни навыков, матрица ИИ, письмо."""
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import analysis, api_client, config, letter
from fitly.analysis import levels
from fitly.context import AppContext
from fitly.documents import normalize_input_text, resolve_input_text
from fitly.web import create_server
from tests.test_auth import Client

RESUME = (
    "Junior Data Engineer. Разработал на Python учебный ETL-пайплайн для обработки CSV-файлов "
    "объёмом до 2 ГБ. Писал аналитические запросы в PostgreSQL. Использовал Docker для локального "
    "запуска базы данных. Участвовал в командном учебном проекте из четырёх человек, работал с Git."
)
VACANCY = (
    "Junior Data Engineer\nТребования:\n- Python\n- Уверенный SQL и PostgreSQL\n- Docker\n"
    "- Базовое знание Apache Airflow\n- Опыт командной разработки и работы с Git\n"
    "Задачи: создание и поддержка ETL-процессов, контроль качества данных, участие в код-ревью."
)


def rows_by_name(result):
    return {row["requirement"]: row for row in result["requirements"]}


class SkillLevelTests(unittest.TestCase):
    @tests.local_fallback
    def test_postgresql_usage_is_confirmed_without_level_complaint(self):
        result = analysis.analyze(RESUME, VACANCY)
        row = rows_by_name(result)["PostgreSQL"]
        self.assertEqual(row["status"], "covered")
        self.assertIn("аналитические запросы в PostgreSQL", row["evidence"])
        self.assertNotIn("уверен", row["reason"].lower())

    @tests.local_fallback
    def test_confident_sql_is_partial_not_assumed_from_one_task(self):
        row = rows_by_name(analysis.analyze(RESUME, VACANCY))["Уверенный SQL"]
        # Раньше «Уверенный SQL» искался как слово «уверенный» и давал missing без цитаты.
        self.assertEqual(row["status"], "partial")
        self.assertIn("PostgreSQL", row["evidence"])
        self.assertIn("«уверенный»", row["reason"])
        self.assertIn("прямо не указан", row["reason"])

    def test_explicit_level_in_resume_confirms_required_level(self):
        row = analysis.analyze_requirement(
            "Уверенно владею SQL: 4 года писал аналитические запросы в PostgreSQL.",
            {"text": "Уверенный SQL", "weight": 1.0},
        )
        self.assertEqual(row["status"], "covered")

    def test_skill_list_mention_is_not_practice(self):
        row = analysis.analyze_requirement(
            "Навыки: Python, PostgreSQL, Docker, Git.", {"text": "PostgreSQL", "weight": 1.0},
        )
        self.assertEqual(row["status"], "partial")
        self.assertIn("без описания", row["reason"])

    def test_generic_sql_still_does_not_confirm_postgresql(self):
        row = analysis.analyze_requirement(
            "Писал запросы SQL и работал с MySQL.", {"text": "PostgreSQL", "weight": 1.0},
        )
        self.assertEqual(row["status"], "missing")

    def test_level_helpers(self):
        self.assertEqual(levels.required_level("Уверенный SQL"), "confident")
        self.assertEqual(levels.required_level("Базовое знание Airflow"), "basic")
        self.assertIsNone(levels.required_level("PostgreSQL"))
        self.assertIsNone(levels.stated_level("Писал аналитические запросы в PostgreSQL"))
        self.assertEqual(levels.stated_level("Опыт с Python 3+ лет"), "confident")
        self.assertEqual(levels.evidence_kind("Писал аналитические запросы в PostgreSQL"), "practice")
        self.assertEqual(levels.evidence_kind("Стек: PostgreSQL, Docker"), "mention")

    @tests.local_fallback
    def test_every_row_has_reason(self):
        for row in analysis.analyze(RESUME, VACANCY)["requirements"]:
            self.assertTrue(row["reason"], row)


@patch("fitly.api_client.is_configured", return_value=True)
@patch("fitly.api_client.model_name", return_value="test-model")
@tests.local_fallback
class AIMatrixTests(unittest.TestCase):
    def run_ai(self, rows, resume=RESUME, vacancy=VACANCY):
        with patch("fitly.api_client.complete_json", return_value={"requirements": rows}) as call:
            result = analysis.analyze(resume, vacancy)
        return result, call

    def test_model_cannot_assume_confident_level(self, *_):
        result, _ = self.run_ai([{
            "text": "Уверенный SQL", "source_quote": "Уверенный SQL и PostgreSQL",
            "importance": "required", "status": "covered", "evidence_type": "practice",
            "candidate_level": "confident",
            "evidence_quote": "Писал аналитические запросы в PostgreSQL", "reason": "Уверенный уровень.",
        }])
        row = result["requirements"][0]
        self.assertEqual(row["status"], "partial")
        self.assertIn("прямо не указан", row["reason"])

    def test_postgresql_practice_stays_covered(self, *_):
        result, _ = self.run_ai([{
            "text": "PostgreSQL", "source_quote": "PostgreSQL", "importance": "required",
            "status": "covered", "evidence_type": "practice",
            "evidence_quote": "Писал аналитические запросы в PostgreSQL", "reason": "Описана задача.",
        }])
        self.assertEqual(result["requirements"][0]["status"], "covered")
        self.assertEqual(result["requirements"][0]["reason"], "Описана задача.")

    def test_mention_is_downgraded_to_partial(self, *_):
        resume = "Навыки: Python, PostgreSQL, Docker. " + RESUME
        result, _ = self.run_ai([{
            "text": "Docker", "source_quote": "Docker", "importance": "normal", "status": "covered",
            "evidence_type": "mention", "evidence_quote": "Навыки: Python, PostgreSQL, Docker",
            "reason": "Есть в навыках.",
        }], resume=resume)
        self.assertEqual(result["requirements"][0]["status"], "partial")

    def test_invented_quote_becomes_missing_with_reason(self, *_):
        result, _ = self.run_ai([{
            "text": "Apache Airflow", "source_quote": "Базовое знание Apache Airflow",
            "status": "covered", "evidence_quote": "Настраивал DAG в Airflow", "reason": "Опыт есть.",
        }])
        row = result["requirements"][0]
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["evidence"], "")
        self.assertIn("нет точного фрагмента", row["reason"])

    def test_unknown_status_and_empty_reason_are_handled(self, *_):
        result, _ = self.run_ai([{
            "text": "Python", "source_quote": "Python", "status": "maybe",
            "evidence_quote": "Разработал на Python учебный ETL-пайплайн",
        }])
        row = result["requirements"][0]
        self.assertEqual(row["status"], "partial")
        self.assertTrue(row["reason"])

    def test_prompt_separates_mention_from_level(self, *_):
        _, call = self.run_ai([])
        instructions = call.call_args.args[0]
        for marker in ("evidence_type", "required_level", "Не приписывай кандидату уровень",
                       "Писал аналитические запросы в PostgreSQL", "не считай отсутствие уровня"):
            self.assertIn(marker, instructions)


class InputTextTests(unittest.TestCase):
    def test_normalization_is_shared_and_removes_whole_duplicate(self):
        text = "Опыт с Python.\r\nПисал запросы в PostgreSQL."
        self.assertEqual(normalize_input_text(text), "Опыт с Python.\nПисал запросы в PostgreSQL.")
        self.assertEqual(normalize_input_text(text + "\n" + text), "Опыт с Python.\nПисал запросы в PostgreSQL.")
        self.assertEqual(normalize_input_text("a\u00a0b\u00ad\x00c"), "a bc")

    def test_resolve_never_concatenates_sources(self):
        doc = {"extracted_text": "Текст из PDF " * 10}
        text, source = resolve_input_text("", doc)
        self.assertEqual(source, "file")
        self.assertEqual(text, normalize_input_text(doc["extracted_text"]))
        typed = "Текст, вставленный вручную. " * 5
        text, source = resolve_input_text(typed, doc)
        self.assertEqual(source, "text")
        self.assertNotIn("PDF", text)

    def test_ui_has_single_resume_field_and_sends_one_source(self):
        html = (Path(config.STATIC_DIR) / "analysis.html").read_text(encoding="utf-8")
        script = (Path(config.STATIC_DIR) / "js" / "analysis.js").read_text(encoding="utf-8")
        field = html[html.index('id="resumeField"'):html.index('for="vacancyText"')]
        self.assertIn('id="resumeText"', field)
        self.assertIn('id="resumePdf"', field)
        self.assertEqual(html.count('id="resumePdf"'), 1)
        self.assertIn('formData.append("resume", resumeFile ? "" : resume.value)', script)
        self.assertIn("resumeTypedText", script)


@tests.local_fallback
class UnifiedEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.context = AppContext.create(os.path.join(cls.temp_dir.name, "fixes.sqlite3"))
        cls.server = create_server(cls.context, "127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = "http://127.0.0.1:%s" % cls.server.server_address[1]
        cls.client = Client(cls.base_url)
        status, _ = cls.client.json("/api/auth/register", "POST", {
            "email": "fixes@example.com", "password": "fixes-pass-123", "name": "Тест",
        })
        assert status == 201

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.temp_dir.cleanup()

    @staticmethod
    def make_pdf():
        from pypdf import PdfWriter
        buffer = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(buffer)
        return buffer.getvalue()

    def multipart(self, fields, files):
        boundary = "----FitlyFixesBoundary"
        body = b""
        for name, value in fields.items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n"
                     "Content-Type: text/plain; charset=utf-8\r\n\r\n%s\r\n" % (boundary, name, value)).encode()
        for name, filename, data in files:
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                     "Content-Type: application/pdf\r\n\r\n" % (boundary, name, filename)).encode() + data + b"\r\n"
        body += ("--%s--\r\n" % boundary).encode()
        request = Request(self.base_url + "/api/analyze", data=body, method="POST",
                          headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        try:
            with self.client.opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except HTTPError as error:
            return error.code, json.loads(error.read().decode())

    def saved_resume(self, history_id):
        conn = sqlite3.connect(self.context.database_file)
        try:
            return conn.execute("SELECT resume_text FROM analyses WHERE id = ?", (history_id,)).fetchone()[0]
        finally:
            conn.close()

    def test_pdf_and_text_reach_same_analysis_and_storage(self):
        captured = []
        real = analysis.analyze

        def spy(resume, vacancy):
            captured.append(resume)
            return real(resume, vacancy)

        pdf_text = RESUME.replace(". ", ".\r\n")  # PDF даёт другие переводы строк
        with patch("fitly.web.api.analysis.run_analysis", side_effect=spy):
            status, from_text = self.client.json("/api/analyze", "POST", {"resume": RESUME, "vacancy": VACANCY})
            self.assertEqual(status, 200, from_text)
            with patch("fitly.documents.extract_pdf_text", return_value=pdf_text):
                status, from_pdf = self.multipart({"resume": "", "vacancy": VACANCY},
                                                  [("resume_pdf", "cv.pdf", self.make_pdf())])
            self.assertEqual(status, 200, from_pdf)
        self.assertEqual(len(captured), 2)
        self.assertNotIn("\r", captured[1])
        self.assertEqual(" ".join(captured[0].split()), " ".join(captured[1].split()))
        self.assertEqual(
            [(r["requirement"], r["status"]) for r in from_text["requirements"]],
            [(r["requirement"], r["status"]) for r in from_pdf["requirements"]],
        )
        stored = self.saved_resume(from_pdf["history_id"])
        self.assertEqual(stored, captured[1])
        self.assertEqual(stored.count("PostgreSQL"), 1)

    def test_text_and_file_are_not_concatenated(self):
        captured = []
        with patch("fitly.documents.extract_pdf_text", return_value="ТЕКСТ_ИЗ_PDF " * 10), \
                patch("fitly.web.api.analysis.run_analysis",
                      side_effect=lambda r, v: captured.append(r) or analysis.analyze(r, v)):
            status, _ = self.multipart({"resume": RESUME, "vacancy": VACANCY},
                                       [("resume_pdf", "cv.pdf", self.make_pdf())])
        self.assertEqual(status, 200)
        self.assertNotIn("ТЕКСТ_ИЗ_PDF", captured[0])

    def test_duplicated_paste_is_stored_once(self):
        status, result = self.client.json("/api/analyze", "POST",
                                          {"resume": RESUME + "\n" + RESUME, "vacancy": VACANCY})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.saved_resume(result["history_id"]).count("Писал аналитические запросы"), 1)


class ShortLetterTests(unittest.TestCase):
    ROWS = [
        {"requirement": "Python", "status": "covered", "weight": 1.5,
         "evidence": "Разработал на Python учебный ETL-пайплайн"},
        {"requirement": "PostgreSQL", "status": "covered", "weight": 1.0,
         "evidence": "Писал аналитические запросы в PostgreSQL"},
        {"requirement": "Apache Airflow", "status": "missing", "weight": 1.0, "evidence": ""},
    ]

    def job(self):
        return {"job": {"id": "a" * 32, "title": "Junior Data Engineer", "company": "ДатаФлоу"},
                "analysis_id": "b" * 32, "requirements": self.ROWS}

    @tests.local_fallback
    def test_template_letter_is_short_and_has_no_filler(self):
        text = letter.generate_letter(self.job(), name="Иван")["letter"]
        self.assertLessEqual(len(text), 700)
        self.assertNotIn("Спасибо за внимание", text)
        self.assertNotIn("давайте обсудим, как быстро закрыть", text)
        self.assertIn("Apache Airflow", text)

    def test_prompt_has_strict_limits(self):
        for marker in ("СТРУКТУРА", "ЗАПРЕЩЕНО", "Не пересказывай резюме", "Не добавляй опыт"):
            self.assertIn(marker, letter.AI_INSTRUCTIONS)

    def test_prompt_and_validation_use_same_length_range(self):
        expected = "%d–%d символов" % (letter.MIN_AI_LETTER_LENGTH, letter.MAX_AI_LETTER_LENGTH)
        self.assertIn(expected, letter.AI_INSTRUCTIONS)
        # Других диапазонов «N–M символов» в промпте быть не должно.
        self.assertEqual(re.findall(r"\d+–\d+ символов", letter.AI_INSTRUCTIONS), [expected])

    def test_validation_accepts_bounds_and_rejects_outside(self):
        def body(size):
            return "Здравствуйте!\n\n" + "ф" * (size - len("Здравствуйте!\n\n"))

        for size in (letter.MIN_AI_LETTER_LENGTH, letter.MAX_AI_LETTER_LENGTH):
            self.assertEqual(len(letter._validate_ai_letter(body(size))), size)
        for size in (letter.MIN_AI_LETTER_LENGTH - 1, letter.MAX_AI_LETTER_LENGTH + 1):
            with self.assertRaises(api_client.APIClientError):
                letter._validate_ai_letter(body(size))

    def run_ai(self, text):
        with patch.object(api_client, "is_configured", return_value=True), \
                patch.object(api_client, "complete_json", return_value={"letter": text}):
            with self.assertLogs("fitly.letter", level="DEBUG") as logs:
                letter.logger.debug("старт")  # assertLogs требует хотя бы одну запись
                result = letter.generate_letter(self.job(), name="Иван")
        self.fallback_logged = any("шаблон" in line for line in logs.output)
        return result

    @tests.local_fallback
    def test_long_ai_letter_falls_back_to_template(self):
        result = self.run_ai("Здравствуйте! " + "Очень длинный текст письма. " * 80)
        self.assertEqual(result["mode"], "template")
        self.assertTrue(self.fallback_logged)

    @tests.local_fallback
    def test_ai_letter_with_cliche_falls_back_to_template(self):
        result = self.run_ai("Здравствуйте! Меня зовут Иван, я стрессоустойчив. " + "Факт из резюме. " * 20)
        self.assertEqual(result["mode"], "template")

    def test_good_ai_letter_is_accepted(self):
        good = ("Здравствуйте!\n\nОткликаюсь на вакансию «Junior Data Engineer» в компании «ДатаФлоу».\n\n"
                "Разработал на Python учебный ETL-пайплайн и писал аналитические запросы в PostgreSQL. "
                "Эти задачи напрямую связаны с требованиями вакансии.\n\n"
                "Практического опыта с Apache Airflow пока нет.\n\nГотов обсудить детали.\n\nС уважением,\nИван")
        result = self.run_ai(good)
        self.assertEqual(result["mode"], "ai")
        self.assertEqual(result["letter"], good)


if __name__ == "__main__":
    unittest.main()
