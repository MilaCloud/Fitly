import json
import os
import sqlite3
import tempfile
import unittest

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import database
from fitly.interview import InterviewSessionManager


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_file = os.path.join(self.temp_dir.name, "fitly.sqlite3")
        database.initialize(self.database_file)
        self.storage = database.SQLiteStorage(self.database_file)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_legacy_tracker_is_imported_only_once(self):
        legacy_file = os.path.join(self.temp_dir.name, "tracker_jobs.json")
        jobs = [{
            "id": "a" * 32,
            "title": "Data Analyst",
            "company": "Example",
            "status": "sent",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-02T00:00:00+00:00",
        }]
        with open(legacy_file, "w", encoding="utf-8") as file:
            json.dump(jobs, file)
        self.assertEqual(database.import_legacy_tracker(legacy_file, self.database_file), 1)
        self.assertEqual(database.import_legacy_tracker(legacy_file, self.database_file), 0)
        self.assertEqual(database.list_jobs(self.database_file)[0]["title"], "Data Analyst")

    def test_legacy_tracker_with_windows_1251_encoding_is_imported(self):
        legacy_file = os.path.join(self.temp_dir.name, "tracker_jobs_ansi.json")
        legacy_json = json.dumps([{
            "id": "b" * 32,
            "title": "Аналитик данных",
            "company": "ООО Пример",
            "status": "planned",
        }], ensure_ascii=False)
        with open(legacy_file, "wb") as file:
            file.write(legacy_json.encode("cp1251"))
        self.assertEqual(database.import_legacy_tracker(legacy_file, self.database_file), 1)
        imported = database.list_jobs(self.database_file)
        self.assertEqual(imported[0]["title"], "Аналитик данных")
        self.assertEqual(imported[0]["company"], "ООО Пример")

    def test_analysis_is_saved_and_history_does_not_expose_resume_text(self):
        result = {"score": 74, "summary": {"total": 4, "covered": 2}}
        saved = database.save_analysis("Private resume text", "Vacancy text", result, self.database_file)
        history = database.list_history(database_file=self.database_file)
        self.assertEqual(history["analyses"][0]["id"], saved["id"])
        self.assertEqual(history["analyses"][0]["score"], 74)
        self.assertNotIn("Private resume text", json.dumps(history))
        connection = sqlite3.connect(self.database_file)
        try:
            self.assertEqual(connection.execute("SELECT resume_text FROM analyses").fetchone()[0], "Private resume text")
        finally:
            connection.close()

    def test_analysis_and_tracker_job_are_saved_atomically(self):
        result = {"score": 80, "requirements": [{"requirement": "Python", "status": "covered", "weight": 1.0}]}
        saved, job = database.save_analysis_with_job(
            "Resume text", "Data Engineer\nCompany: Example Ltd.", result,
            "Data Engineer", "Example Ltd.", "planned", self.database_file,
        )
        linked = database.get_job_analysis(job["id"], self.database_file)
        self.assertEqual(linked["analysis_id"], saved["id"])
        self.assertEqual(linked["requirements"], result["requirements"])
        self.assertTrue(database.list_jobs(self.database_file)[0]["has_analysis"])

    def test_analysis_is_linked_to_specific_tracker_vacancy(self):
        job = database.add_job("Data Engineer", "Example Ltd.", "planned", self.database_file)
        requirements = [{"text": "Python", "status": "covered", "weight": 1}]
        saved = database.save_analysis("Resume", "Data Engineer\nCompany: Example Ltd.", {
            "requirements": requirements
        }, self.database_file)
        self.assertTrue(database.link_analysis_to_job(saved["id"], job["id"], self.database_file))
        linked = database.get_job_analysis(job["id"], self.database_file)
        self.assertEqual(linked["requirements"], requirements)
        self.assertTrue(database.list_jobs(self.database_file)[0]["has_analysis"])

    def test_tracker_vacancy_can_be_edited(self):
        job = database.add_job("Analyst", "Old Co", "planned", self.database_file)
        updated = database.update_job(job["id"], "Data Analyst", "New Co", "sent", self.database_file)
        self.assertEqual(updated["title"], "Data Analyst")
        self.assertEqual(updated["company"], "New Co")
        self.assertEqual(updated["status"], "sent")

    def test_tracker_pdf_documents_are_saved_and_replaced_in_sqlite(self):
        job = database.add_job("Data Analyst", "Example Ltd.", "planned", self.database_file)
        first_pdf = b"%PDF-1.4\nfirst resume bytes"
        saved = database.save_job_document(
            job["id"], "resume", "resume.pdf", first_pdf, "Candidate profile", self.database_file
        )
        self.assertEqual(saved["document_type"], "resume")
        self.assertEqual(saved["file_name"], "resume.pdf")
        loaded = database.get_job_document(job["id"], "resume", self.database_file)
        self.assertEqual(loaded["file_data"], first_pdf)
        self.assertEqual(loaded["extracted_text"], "Candidate profile")
        self.assertTrue(database.list_jobs(self.database_file)[0]["has_resume_pdf"])
        self.assertFalse(database.list_jobs(self.database_file)[0]["has_vacancy_pdf"])

        second_pdf = b"%PDF-1.4\nreplacement bytes"
        database.save_job_document(
            job["id"], "resume", "new-resume.pdf", second_pdf, "Updated profile", self.database_file
        )
        self.assertEqual(
            database.get_job_document(job["id"], "resume", self.database_file)["file_data"], second_pdf
        )
        self.assertEqual(len(database.list_job_documents(job["id"], self.database_file)), 1)

    def test_tracker_pdf_document_rejects_non_pdf(self):
        job = database.add_job("Analyst", "Example", "planned", self.database_file)
        with self.assertRaises(ValueError):
            database.save_job_document(job["id"], "resume", "resume.pdf", b"not a pdf", "", self.database_file)

    @tests.interview_available
    def test_interview_session_survives_manager_recreation(self):
        requirements = [
            {"requirement": "Python", "status": "covered", "weight": 1},
            {"requirement": "SQL", "status": "partial", "weight": 1},
        ]
        first_manager = InterviewSessionManager(storage=self.storage)
        started = first_manager.start_session(requirements)
        first_manager.submit_answer(
            started["session_id"],
            "Я разработал небольшой сервис на Python, добавил проверки и измерил результат работы.",
        )

        restored_manager = InterviewSessionManager(storage=self.storage)
        restored = restored_manager.get_session_info(started["session_id"])
        self.assertFalse(restored["finished"])
        self.assertEqual(restored["question_number"], 2)
        self.assertTrue(restored["question"])


if __name__ == "__main__":
    unittest.main()
