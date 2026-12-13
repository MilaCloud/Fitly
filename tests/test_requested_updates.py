"""Регрессионные проверки изменений по восьми требованиям проекта."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401 — изолируем тесты от локального .env
from fitly import analysis, api_client, database
from fitly.interview import InterviewSessionManager, _is_concrete_question
from fitly.letter import generate_letter

ROOT = Path(__file__).resolve().parents[1]


class AIRequiredTests(unittest.TestCase):
    def test_analysis_letter_and_interview_require_ai(self):
        with patch("fitly.api_client.is_configured", return_value=False):
            with self.assertRaises(api_client.APIClientError):
                analysis.analyze("Резюме кандидата " * 10, "Описание вакансии " * 10)
            with self.assertRaises(api_client.APIClientError):
                generate_letter({"job": {}, "requirements": []})
            with self.assertRaises(api_client.APIClientError):
                InterviewSessionManager().start_session(["Python"])

    def test_skipping_question_does_not_create_offline_mode(self):
        questions = [
            {"text": "Что такое Python?", "requirement": "Python", "kind": kind}
            for kind in ("theory", "comparison", "scenario", "task")
        ]
        manager = InterviewSessionManager()
        with patch("fitly.api_client.is_configured", return_value=True), patch(
            "fitly.interview._make_questions_with_ai", return_value=(questions, True, "")
        ):
            session = manager.start_session(["Python"])
        with patch("fitly.api_client.is_configured", return_value=False):
            with self.assertRaises(api_client.APIClientError):
                manager.submit_answer(session["session_id"], "", skip=True)

    def test_skipping_question_fails_when_ai_service_is_unavailable(self):
        questions = [
            {"text": "Что такое Python?", "requirement": "Python", "kind": kind}
            for kind in ("theory", "comparison", "scenario", "task")
        ]
        manager = InterviewSessionManager()
        with patch("fitly.api_client.is_configured", return_value=True), patch(
            "fitly.interview._make_questions_with_ai", return_value=(questions, True, "")
        ):
            session = manager.start_session(["Python"])
        with patch(
            "fitly.interview._evaluate_answer_with_ai",
            side_effect=api_client.APIClientError("service unavailable"),
        ):
            with self.assertRaises(api_client.APIClientError):
                manager.submit_answer(session["session_id"], "", skip=True)
        self.assertEqual(manager.get_session_info(session["session_id"])["answers_submitted"], 0)


class InterviewQuestionTests(unittest.TestCase):
    def test_simple_async_event_loop_question_is_accepted(self):
        question = (
            "Функция async в Python вызывает обычную блокирующую операцию ввода-вывода. "
            "Что произойдёт с event loop?"
        )
        self.assertTrue(_is_concrete_question(question))

    def test_multi_part_async_question_is_rejected(self):
        question = (
            "Функция async в Python вызывает обычную блокирующую операцию ввода-вывода. "
            "Что произойдёт с event loop и как переписать этот участок, чтобы не блокировать остальные задачи?"
        )
        self.assertFalse(_is_concrete_question(question))

    def test_one_character_answer_is_saved_and_returned_in_final_result(self):
        questions = [
            {"text": f"Что такое понятие {number}?", "requirement": "Python", "kind": kind}
            for number, kind in enumerate(("theory", "comparison", "scenario", "task"), 1)
        ]
        evaluation = {
            "score": 80,
            "level": "Хороший ответ",
            "feedback": "Ответ принят ИИ.",
            "strengths": [],
            "improvements": [],
            "metrics": {"relevance": 80, "accuracy": 80, "reasoning": 80, "application": 80},
            "skipped": False,
            "evaluation_mode": "ai",
        }
        manager = InterviewSessionManager()
        with patch("fitly.api_client.is_configured", return_value=True), patch(
            "fitly.interview._make_questions_with_ai", return_value=(questions, True, "")
        ), patch("fitly.interview._evaluate_answer_with_ai", return_value=(evaluation, "")):
            session = manager.start_session(["Python"])
            answers = ["x", "коротко", "ответ", "готово"]
            result = None
            for answer in answers:
                response = manager.submit_answer(session["session_id"], answer)
                if response["finished"]:
                    result = response["result"]
        self.assertIsNotNone(result)
        self.assertEqual(result["answers"][0]["answer"], "x")
        self.assertEqual(result["summary"]["answered"], 4)


class AnalysisTextPersistenceTests(unittest.TestCase):
    def test_resume_and_vacancy_text_are_saved_and_loaded_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_file = os.path.join(temp_dir, "fitly.sqlite3")
            database.initialize(db_file)
            resume = "Исходный текст резюме с сохранёнными формулировками.\nPython, SQL и проектный опыт."
            vacancy = "Исходный текст вакансии: Python, SQL, PostgreSQL и опыт разработки."
            result = {"score": 75, "requirements": [{"requirement": "Python", "status": "covered"}]}
            _saved, job = database.save_analysis_with_job(
                resume, vacancy, result, "Data Engineer", "Example", database_file=db_file
            )
            loaded = database.get_job_analysis(job["id"], db_file)
            self.assertEqual(loaded["resume_text"], resume)
            self.assertEqual(loaded["vacancy_text"], vacancy)
            self.assertEqual(loaded["vacancy"], vacancy)
            self.assertEqual(database.list_jobs(db_file)[0]["vacancy_text"], vacancy)

    def test_existing_tracker_table_gets_vacancy_text_column(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_file = os.path.join(temp_dir, "old.sqlite3")
            with closing(sqlite3.connect(db_file)) as connection, connection:
                connection.executescript(
                    """
                    CREATE TABLE tracker_jobs (
                        id TEXT PRIMARY KEY, title TEXT NOT NULL, company TEXT NOT NULL,
                        status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    );
                    CREATE TABLE analyses (
                        id TEXT PRIMARY KEY, created_at TEXT NOT NULL, resume_text TEXT NOT NULL,
                        vacancy_text TEXT NOT NULL, result_json TEXT NOT NULL
                    );
                    CREATE TABLE interview_sessions (
                        id TEXT PRIMARY KEY, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                        finished INTEGER NOT NULL DEFAULT 0, payload_json TEXT NOT NULL
                    );
                    """
                )
            database.initialize(db_file)
            with closing(sqlite3.connect(db_file)) as connection, connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(tracker_jobs)")}
            self.assertIn("vacancy_text", columns)


class FrontendRequestedChangesTests(unittest.TestCase):
    def read(self, relative_path: str) -> str:
        return (ROOT / relative_path).read_text(encoding="utf-8")

    def test_inert_page_sidebars_are_removed(self):
        for page, removed_label in (
            ("static/interview.html", "План сессии"),
            ("static/letter.html", "Структура письма"),
            ("static/analysis.html", "Этапы"),
        ):
            content = self.read(page)
            self.assertNotIn(removed_label, content)
        self.assertNotIn("<aside", self.read("static/letter.html"))
        self.assertNotIn("<aside", self.read("static/analysis.html"))

    def test_timer_is_automatic_twelve_minutes_and_auto_advances(self):
        html = self.read("static/interview.html")
        script = self.read("static/js/interview.js")
        self.assertIn('id="timer">12:00</p>', html)
        self.assertNotIn("timerBtn", html)
        self.assertIn("timerId = setInterval", script)
        self.assertIn("resetTimer();", script)
        self.assertIn("submitAnswer(false, true);", script)
        self.assertIn("showQuestion(pendingQuestion, pendingQuestionNumber);", script)

    def test_result_displays_the_users_answer_and_nickname_opens_dashboard(self):
        script = self.read("static/js/interview.js")
        auth = self.read("static/js/auth.js")
        self.assertIn('"Ваш ответ: " + (item.answer || "(пустой ответ)")', script)
        self.assertIn('makeLink(user.name || user.email, "/dashboard.html", "nav-user-name")', auth)


if __name__ == "__main__":
    unittest.main()


class OfflineQualityDisabledTests(unittest.TestCase):
    def test_local_quality_scoring_is_disabled(self):
        from fitly.analysis.quality import analyze_quality_with_rules
        with self.assertRaises(api_client.APIClientError):
            analyze_quality_with_rules("Текст резюме")
