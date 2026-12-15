import json
import os
import sqlite3
from io import BytesIO
import tempfile
import threading
import unittest
from http.cookiejar import CookieJar
from urllib.request import HTTPCookieProcessor, Request, build_opener, install_opener, urlopen
from urllib.error import HTTPError
from pypdf import PdfWriter

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import database
from fitly.context import AppContext
from fitly.interview import InterviewSessionManager
from fitly.tracker import backfill_analysis_job_links
from fitly.web import create_server


class TrackerApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.database_file = os.path.join(cls.temp_dir.name, "fitly.sqlite3")
        cls.context = AppContext.create(cls.database_file)
        cls.server = create_server(cls.context, "127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = "http://127.0.0.1:%s" % cls.server.server_address[1]
        # Все запросы идут от имени зарегистрированного пользователя: cookie сессии
        # сохраняется в CookieJar и автоматически подставляется в urlopen.
        install_opener(build_opener(HTTPCookieProcessor(CookieJar())))
        request = Request(
            cls.base_url + "/api/auth/register",
            data=json.dumps({"email": "tracker@test.local", "password": "tracker-pass-1"}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=5) as response:
            cls.user_id = json.loads(response.read().decode("utf-8"))["user"]["id"]

    @classmethod
    def tearDownClass(cls):
        install_opener(None)
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.temp_dir.cleanup()

    def setUp(self):
        connection = sqlite3.connect(self.database_file)
        try:
            connection.execute("DELETE FROM tracker_jobs")
            connection.commit()
        finally:
            connection.close()

    def call_api(self, path, method="GET", payload=None):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(
            self.base_url + path,
            data=body,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def create_pdf(self):
        buffer = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(buffer)
        return buffer.getvalue()

    def analyze_multipart(self, fields, files):
        boundary = "----FitlyAnalysisTestBoundary7MA4YWxkTrZu0gW"
        parts = []
        for field_name, value in fields.items():
            parts.append((
                "--" + boundary + "\r\n"
                + 'Content-Disposition: form-data; name="%s"\r\n' % field_name
                + "Content-Type: text/plain; charset=utf-8\r\n\r\n"
                + str(value) + "\r\n"
            ).encode("utf-8"))
        for field_name, file_name, content in files:
            parts.append((
                "--" + boundary + "\r\n"
                + 'Content-Disposition: form-data; name="%s"; filename="%s"\r\n' % (field_name, file_name)
                + "Content-Type: application/pdf\r\n\r\n"
            ).encode("utf-8") + content + b"\r\n")
        body = b"".join(parts) + ("--" + boundary + "--\r\n").encode("ascii")
        request = Request(
            self.base_url + "/api/analyze",
            data=body,
            method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def upload_documents(self, job_id, files):
        boundary = "----FitlyTestBoundary7MA4YWxkTrZu0gW"
        parts = []
        for field_name, file_name, content in files:
            parts.append((
                "--" + boundary + "\r\n"
                + 'Content-Disposition: form-data; name="%s"; filename="%s"\r\n' % (field_name, file_name)
                + "Content-Type: application/pdf\r\n\r\n"
            ).encode("utf-8") + content + b"\r\n")
        body = b"".join(parts) + ("--" + boundary + "--\r\n").encode("ascii")
        request = Request(
            self.base_url + "/api/tracker/jobs/" + job_id + "/documents",
            data=body,
            method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_backfill_links_by_title_and_company_without_cross_linking_same_titles(self):
        title = "Backfill Platform Analyst Unique"
        company_a = database.add_job(title, "Company Alpha", "planned", self.database_file)
        company_b = database.add_job(title, "Company Beta", "planned", self.database_file)
        analysis_a = database.save_analysis(
            "Resume A", f"Вакансия: {title}\nКомпания: Company Alpha", {"requirements": []}, self.database_file
        )
        analysis_ambiguous = database.save_analysis(
            "Resume B", f"Вакансия: {title}", {"requirements": []}, self.database_file
        )

        backfill_analysis_job_links(self.database_file)

        linked_a = database.get_job_analysis(company_a["id"], self.database_file)
        linked_b = database.get_job_analysis(company_b["id"], self.database_file)
        self.assertEqual(linked_a["analysis_id"], analysis_a["id"])
        self.assertIsNone(linked_b["analysis_id"])
        unlinked_ids = {row["id"] for row in database.list_unlinked_analyses(self.database_file)}
        self.assertIn(analysis_ambiguous["id"], unlinked_ids)

    def test_backfill_links_duplicate_titles_by_unique_creation_time(self):
        title = "Backfill Junior Data Engineer Timestamp Match"
        job_a = database.add_job(
            title, "Компания не указана", "planned", self.database_file, user_id=self.user_id
        )
        job_b = database.add_job(
            title, "Компания не указана", "planned", self.database_file, user_id=self.user_id
        )
        unrelated_job = database.add_job(
            title, "Компания не указана", "planned", self.database_file, user_id=self.user_id
        )
        vacancy_a = title + "\nТребования: Python, SQL, Docker"
        vacancy_b = title + "\nТребования: Airflow, PostgreSQL"
        analysis_a = database.save_analysis(
            "Resume A", vacancy_a, {"requirements": []}, self.database_file, user_id=self.user_id
        )
        analysis_b = database.save_analysis(
            "Resume B", vacancy_b, {"requirements": []}, self.database_file, user_id=self.user_id
        )

        # Имитируем старый формат: анализ и карточка записаны отдельно,
        # но сохранены практически в один момент времени.
        timestamps = {
            job_a["id"]: "2026-12-01T10:00:00+00:00",
            job_b["id"]: "2026-12-01T10:10:00+00:00",
            unrelated_job["id"]: "2026-12-01T10:05:00+00:00",
        }
        connection = sqlite3.connect(self.database_file)
        try:
            for job_id, created_at in timestamps.items():
                connection.execute(
                    "UPDATE tracker_jobs SET created_at = ? WHERE id = ?", (created_at, job_id)
                )
            connection.execute(
                "UPDATE analyses SET created_at = ? WHERE id = ?",
                (timestamps[job_a["id"]], analysis_a["id"]),
            )
            connection.execute(
                "UPDATE analyses SET created_at = ? WHERE id = ?",
                (timestamps[job_b["id"]], analysis_b["id"]),
            )
            connection.commit()
        finally:
            connection.close()

        backfill_analysis_job_links(self.database_file)

        linked_a = database.get_job_analysis(job_a["id"], self.database_file)
        linked_b = database.get_job_analysis(job_b["id"], self.database_file)
        self.assertEqual(linked_a["analysis_id"], analysis_a["id"])
        self.assertEqual(linked_a["vacancy_text"], vacancy_a)
        self.assertEqual(linked_b["analysis_id"], analysis_b["id"])
        self.assertEqual(linked_b["vacancy_text"], vacancy_b)

        listed_jobs = {job["id"]: job for job in database.list_jobs(self.database_file, self.user_id)}
        self.assertEqual(listed_jobs[job_a["id"]]["vacancy_text"], vacancy_a)
        self.assertEqual(listed_jobs[job_a["id"]]["resume_text"], "Resume A")
        self.assertEqual(listed_jobs[job_b["id"]]["vacancy_text"], vacancy_b)
        self.assertFalse(listed_jobs[unrelated_job["id"]]["has_analysis"])
        unlinked_ids = {row["id"] for row in database.list_unlinked_analyses(self.database_file)}
        self.assertNotIn(analysis_a["id"], unlinked_ids)
        self.assertNotIn(analysis_b["id"], unlinked_ids)

    def test_empty_board_has_no_demo_vacancies(self):
        status, payload = self.call_api("/api/tracker/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(payload["jobs"], [])

    def test_create_vacancy_is_persisted_in_sqlite(self):
        status, payload = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Python Developer", "company": "Example", "status": "planned"
        })
        self.assertEqual(status, 201)
        job_id = payload["job"]["id"]
        self.assertEqual(payload["job"]["title"], "Python Developer")
        status, listed = self.call_api("/api/tracker/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(len(listed["jobs"]), 1)
        self.assertEqual(listed["jobs"][0]["id"], job_id)
        connection = sqlite3.connect(self.database_file)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tracker_jobs").fetchone()[0], 1)
        finally:
            connection.close()

    def test_create_vacancy_accepts_legacy_windows_1251_json(self):
        payload = {"title": "Аналитик данных", "company": "ООО Пример", "status": "planned"}
        body = json.dumps(payload, ensure_ascii=False).encode("cp1251")
        request = Request(
            self.base_url + "/api/tracker/jobs", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=3) as response:
            result = json.loads(response.read().decode("utf-8"))
        self.assertEqual(result["job"]["title"], "Аналитик данных")
        self.assertEqual(result["job"]["company"], "ООО Пример")

    def test_vacancy_title_and_company_can_be_edited(self):
        _, created = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Junior Developer", "company": "Old Company", "status": "planned"
        })
        job_id = created["job"]["id"]
        status, updated = self.call_api("/api/tracker/jobs/" + job_id, "PATCH", {
            "title": "Python Developer", "company": "New Company", "status": "sent"
        })
        self.assertEqual(status, 200)
        self.assertEqual(updated["job"]["title"], "Python Developer")
        self.assertEqual(updated["job"]["company"], "New Company")
        self.assertEqual(updated["job"]["status"], "sent")

    def test_vacancy_can_move_between_categories(self):
        _, created = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Data Analyst", "company": "Example", "status": "planned"
        })
        job_id = created["job"]["id"]
        status, moved = self.call_api("/api/tracker/jobs/" + job_id, "PATCH", {"status": "interview"})
        self.assertEqual(status, 200)
        self.assertEqual(moved["job"]["status"], "interview")
        _, listed = self.call_api("/api/tracker/jobs")
        self.assertEqual(listed["jobs"][0]["status"], "interview")

    def test_pdf_documents_can_be_uploaded_and_opened_from_job(self):
        _, created = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Data Analyst", "company": "Example", "status": "planned"
        })
        job_id = created["job"]["id"]
        pdf_data = self.create_pdf()
        status, uploaded = self.upload_documents(job_id, [
            ("resume_pdf", "resume.pdf", pdf_data),
            ("vacancy_pdf", "vacancy.pdf", pdf_data),
        ])
        self.assertEqual(status, 201)
        self.assertEqual(len(uploaded["documents"]), 2)
        _, listed = self.call_api("/api/tracker/jobs")
        self.assertTrue(listed["jobs"][0]["has_resume_pdf"])
        self.assertTrue(listed["jobs"][0]["has_vacancy_pdf"])

        request = Request(self.base_url + "/api/tracker/jobs/" + job_id + "/documents/resume")
        with urlopen(request, timeout=3) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "application/pdf")
            self.assertEqual(response.read(), pdf_data)

    def test_pdf_upload_rejects_non_pdf_files(self):
        _, created = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Developer", "company": "Example", "status": "planned"
        })
        status, payload = self.upload_documents(created["job"]["id"], [
            ("resume_pdf", "resume.pdf", b"not a pdf")
        ])
        self.assertEqual(status, 400)
        self.assertIn("PDF", payload["error"])

    def test_successful_analysis_is_saved_and_automatically_added_to_tracker(self):
        from unittest.mock import patch
        fake_result = {
            "score": 81,
            "summary": {"total": 2, "covered": 2},
            "requirements": [
                {"requirement": "SQL", "text": "SQL", "status": "covered", "weight": 1},
                {"requirement": "Python", "text": "Python", "status": "partial", "weight": 1},
            ],
        }
        vacancy = (
            "Data Analyst\n"
            "Компания: Example Ltd.\n"
            "Требования: SQL, Python и аналитическое мышление.\n"
            "Обязанности: подготовка отчётов и анализ данных для команды."
        )
        with patch("fitly.web.api.analysis.run_analysis", return_value=fake_result):
            status, payload = self.call_api("/api/analyze", "POST", {
                "resume": "A resume text long enough for this endpoint validation. " * 3,
                "vacancy": vacancy,
            })
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("history_id"))
        self.assertEqual(payload["tracker_job"]["title"], "Data Analyst")
        self.assertEqual(payload["tracker_job"]["company"], "Example Ltd.")
        self.assertEqual(payload["tracker_job"]["status"], "planned")
        _, history = self.call_api("/api/history")
        self.assertEqual(history["analyses"][0]["id"], payload["history_id"])
        self.assertEqual(history["analyses"][0]["score"], 81)
        _, tracker = self.call_api("/api/tracker/jobs")
        self.assertEqual(len(tracker["jobs"]), 1)
        self.assertEqual(tracker["jobs"][0]["id"], payload["tracker_job"]["id"])
        self.assertTrue(tracker["jobs"][0]["has_analysis"])
        status, job_analysis = self.call_api(
            "/api/tracker/jobs/" + payload["tracker_job"]["id"] + "/requirements"
        )
        self.assertEqual(status, 200)
        self.assertEqual([item["text"] for item in job_analysis["requirements"]], ["SQL", "Python"])

    def test_analysis_page_accepts_pdf_files_and_saves_them_to_tracker_job(self):
        from unittest.mock import patch
        fake_result = {
            "score": 76,
            "summary": {"total": 2, "covered": 1},
            "requirements": [
                {"requirement": "SQL", "text": "SQL", "status": "covered", "weight": 1},
                {"requirement": "Python", "text": "Python", "status": "partial", "weight": 1},
            ],
        }
        resume_text = "Резюме кандидата: опыт работы с Python, SQL, аналитикой и подготовкой отчётов. " * 3
        vacancy_text = (
            "Data Analyst\nКомпания: PDF Example Ltd.\n"
            "Требования: SQL, Python и аналитическое мышление.\n"
            "Обязанности: подготовка отчётов и анализ данных для команды."
        )
        pdf_data = self.create_pdf()
        with patch("fitly.documents.extract_pdf_text", side_effect=[resume_text, vacancy_text]), \
             patch("fitly.web.api.analysis.run_analysis", return_value=fake_result):
            status, payload = self.analyze_multipart(
                {"resume": "", "vacancy": ""},
                [
                    ("resume_pdf", "candidate-resume.pdf", pdf_data),
                    ("vacancy_pdf", "data-analyst.pdf", pdf_data),
                ],
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["tracker_job"]["title"], "Data Analyst")
        self.assertTrue(payload["tracker_job"]["has_resume_pdf"])
        self.assertTrue(payload["tracker_job"]["has_vacancy_pdf"])
        _, listed = self.call_api("/api/tracker/jobs")
        self.assertEqual(len(listed["jobs"]), 1)
        self.assertTrue(listed["jobs"][0]["has_resume_pdf"])
        self.assertTrue(listed["jobs"][0]["has_vacancy_pdf"])
        job_id = payload["tracker_job"]["id"]
        for document_type in ("resume", "vacancy"):
            request = Request(self.base_url + "/api/tracker/jobs/" + job_id + "/documents/" + document_type)
            with urlopen(request, timeout=3) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "application/pdf")
                self.assertEqual(response.read(), pdf_data)

    def test_analysis_pdf_without_extractable_text_returns_helpful_error(self):
        from unittest.mock import patch
        with patch("fitly.documents.extract_pdf_text", return_value=""):
            status, payload = self.analyze_multipart(
                {"resume": "", "vacancy": ""},
                [("resume_pdf", "scanned-resume.pdf", self.create_pdf())],
            )
        self.assertEqual(status, 400)
        self.assertIn("скан", payload["error"].lower())

    @tests.interview_available
    def test_interview_session_can_be_restored_from_sql(self):
        requirements = [
            {"requirement": "Python", "status": "covered", "weight": 1},
            {"requirement": "SQL", "status": "partial", "weight": 1},
        ]
        status, started = self.call_api("/api/interview/start", "POST", {"requirements": requirements})
        self.assertEqual(status, 200)
        session_id = started["session_id"]
        status, _ = self.call_api("/api/interview/answer", "POST", {
            "session_id": session_id,
            "answer": "Я разработал небольшой сервис на Python, добавил проверки и измерил результат работы.",
        })
        self.assertEqual(status, 200)
        self.context.interview_sessions = InterviewSessionManager(storage=database.SQLiteStorage(self.database_file))
        status, restored = self.call_api("/api/interview/session/" + session_id)
        self.assertEqual(status, 200)
        self.assertEqual(restored["question_number"], 2)

    def test_invalid_status_is_rejected(self):
        status, payload = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Developer", "company": "Example", "status": "unknown"
        })
        self.assertEqual(status, 400)
        self.assertIn("категория", payload["error"].lower())

    def test_database_and_python_sources_are_not_served_as_static_files(self):
        for path, method in (("/instance/fitly.sqlite3", "GET"), ("/database.py", "GET"), ("/instance/fitly.sqlite3", "HEAD")):
            request = Request(self.base_url + path, method=method)
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=3)
            self.assertEqual(error.exception.code, 404)

    def test_job_can_be_deleted_with_its_documents(self):
        status, created = self.call_api("/api/tracker/jobs", "POST", {
            "title": "Удаляемая", "company": "Example", "status": "planned"
        })
        self.assertEqual(status, 201)
        job_id = created["job"]["id"]
        connection = sqlite3.connect(self.database_file)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                """INSERT INTO tracker_job_documents
                   (id, job_id, document_type, file_name, mime_type, file_size, file_data, extracted_text, uploaded_at)
                   VALUES ('d1', ?, 'resume', 'cv.pdf', 'application/pdf', 3, X'010203', '', '2026-01-01')""",
                (job_id,),
            )
            connection.commit()
        finally:
            connection.close()

        status, payload = self.call_api("/api/tracker/jobs/" + job_id, "DELETE")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"deleted": True, "id": job_id})

        _status, listed = self.call_api("/api/tracker/jobs")
        self.assertNotIn(job_id, [job["id"] for job in listed["jobs"]])
        connection = sqlite3.connect(self.database_file)
        try:
            left = connection.execute(
                "SELECT COUNT(*) FROM tracker_job_documents WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(left, 0)

        status, payload = self.call_api("/api/tracker/jobs/" + job_id, "DELETE")
        self.assertEqual(status, 404)
        self.assertIn("не найдена", payload["error"].lower())

    def test_missing_job_returns_404(self):
        status, payload = self.call_api("/api/tracker/jobs/" + ("a" * 32), "PATCH", {"status": "sent"})
        self.assertEqual(status, 404)
        self.assertIn("не найдена", payload["error"].lower())


if __name__ == "__main__":
    unittest.main()
