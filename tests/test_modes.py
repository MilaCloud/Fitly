"""Границы строгого режима, локального резерва и ручного запуска после импорта."""
import unittest
from unittest.mock import patch

import tests  # noqa: F401
from fitly import analysis, api_client, config, database, letter
from fitly.interview import InterviewSessionManager, _is_concrete_question
from tests.test_hardening import RESUME, VACANCY, ServerTestCase
from tests.test_hh import URL, VACANCY as HH_VACANCY, response_for


class ModeApiTests(ServerTestCase):
    def assert_no_records(self, user):
        for table in ("analyses", "tracker_jobs", "interview_sessions"):
            self.assertEqual(database.count_owned(table, user["id"], self.database_file), 0)

    def test_http_cannot_opt_in_to_local_processing(self):
        self.assertFalse(config.ALLOW_LOCAL_FALLBACK)
        cookie, user = self.register()
        with patch("fitly.api_client.complete_json") as remote:
            for path, body in (("/api/analyze", {"resume": RESUME, "vacancy": VACANCY}),
                               ("/api/interview/start", {"requirements": ["SQL"]})):
                response, payload = self.request("POST", path, {**body, "allow_local_fallback": True}, cookie=cookie)
                self.assertEqual(response.status, 503)
                self.assertEqual(payload, {"error": api_client.PUBLIC_UNAVAILABLE_MESSAGE})
            remote.assert_not_called()
        self.assert_no_records(user)

    @tests.local_fallback
    def test_no_score_no_storage_without_requirements(self):
        cookie, user = self.register()
        body = {"resume": RESUME, "vacancy": "В компании открывается новое направление. Здесь рассказывают только об условиях работы в офисе."}
        response, data = self.request("POST", "/api/analyze", body, cookie=cookie)
        self.assertEqual(response.status, 422)
        self.assertIn("error", data)
        self.assertNotIn("score", data)
        self.assertEqual(len(data["quality"]["checks"]), 4)
        self.assert_no_records(user)

    @tests.local_fallback
    def test_import_then_edit_then_manual_analysis(self):
        cookie, user = self.register()
        with patch.object(config, "HH_ACCESS_TOKEN", "test"), patch.object(config, "HH_USER_AGENT", "test"), \
                patch("fitly.web.api.hh.HTTPSConnection") as hh, patch("fitly.api_client.complete_json") as ai:
            hh.return_value.getresponse.return_value = response_for(HH_VACANCY)
            response, imported = self.request("POST", "/api/hh/vacancy", {"url": URL}, cookie=cookie)
            self.assertEqual(response.status, 200)
            self.assert_no_records(user)
            edited = imported["text"] + "\nТребования: Kubernetes"
            response, result = self.request("POST", "/api/analyze", {"resume": RESUME, "vacancy": edited}, cookie=cookie)
            self.assertEqual(response.status, 200)
            self.assertEqual(result["analysis_mode"], "rules")
            self.assertIn("Kubernetes", [row["requirement"] for row in result["requirements"]])
            saved = database.get_job_analysis(result["tracker_job"]["id"], self.database_file)
            self.assertEqual(saved["vacancy_text"], edited)
            ai.assert_not_called()


class ModeTests(unittest.TestCase):
    def test_strict_rejects_incomplete_quality_and_invalid_letter(self):
        with patch("fitly.api_client.is_configured", return_value=True), \
                patch("fitly.api_client.complete_json", return_value={"requirements": [{"text": "Python", "source_quote": "Python"}],
                                                                     "letter": "слишком коротко"}):
            with self.assertRaises(api_client.APIClientError):
                analysis.analyze(RESUME, VACANCY)
            with self.assertRaises(api_client.APIClientError):
                letter.generate_letter({"job": {"title": "Python"}, "requirements": []})

    @tests.local_fallback
    def test_service_error_is_not_exposed_or_logged(self):
        with patch("fitly.api_client.is_configured", return_value=True), \
                patch("fitly.api_client.complete_json", side_effect=api_client.APIClientError("private-marker")), \
                self.assertLogs("fitly", level="WARNING") as logs:
            result = analysis.analyze(RESUME, VACANCY)
            draft = letter.generate_letter(result)
            interview = InterviewSessionManager().start_session(["Python"])
        self.assertNotIn("private-marker", str((result, draft, interview, logs.output)))
        self.assertEqual(result["analysis_mode"], "rules")
        self.assertEqual(draft["mode"], "template")
        self.assertEqual(interview["question_source"], "rules")

    @tests.local_fallback
    def test_interview_never_changes_provider_mid_session(self):
        questions = [
            "Что такое дескриптор в Python?", "Чем отличаются список и кортеж в Python и что лучше выбрать?",
            "Что произойдёт при делении на ноль в Python?", "Как написать генератор квадратов на Python?",
        ]
        kinds = ("theory", "comparison", "scenario", "task")
        response = {"questions": [{"question": q, "kind": kind, "requirement_index": 0} for q, kind in zip(questions, kinds)]}
        manager = InterviewSessionManager()
        with patch("fitly.api_client.is_configured", return_value=True), \
                patch("fitly.api_client.complete_json", return_value=response) as call:
            started = manager.start_session(["Python"])
            self.assertEqual(started["question_source"], "ai")
            sid = started["session_id"]
            self.assertEqual(manager._sessions[sid]["questions"][1]["text"], "Чем отличаются список и кортеж в Python?")
            call.side_effect = api_client.APIClientError("offline")
            for skip in (True, False):
                with self.assertRaises(api_client.APIClientError):
                    manager.submit_answer(sid, "тест", skip=skip)
                self.assertEqual(manager.get_session_info(sid)["answers_submitted"], 0)

    @tests.local_fallback
    def test_local_results_never_claim_ai_verification(self):
        manager = InterviewSessionManager()
        started = manager.start_session(["SQL", "Airflow"])
        sid = started["session_id"]
        self.assertFalse(started["ai_enabled"])
        for item in manager._sessions[sid]["questions"]:
            self.assertTrue(_is_concrete_question(item["text"]), item)
        with patch("fitly.api_client.is_configured", return_value=True), patch("fitly.api_client.complete_json") as remote:
            for i in range(4):
                response = manager.submit_answer(sid, "SQL WHERE", skip=(i == 0))
            remote.assert_not_called()
        result = response["result"]
        self.assertEqual(result["evaluation_mode"], "rules")
        self.assertEqual(result["summary"]["skipped"], 1)
        self.assertNotIn("ИИ", result["score_method"])
        self.assertIn("точность не проверялась", result["notice"])

    @tests.local_fallback
    def test_local_bounds_do_not_silently_truncate(self):
        for resume, vacancy in (("a" * 50001, VACANCY), (RESUME, "Требования: " + ", ".join(f"Skill{i}" for i in range(61)))):
            result = analysis.analyze(resume, vacancy)
            self.assertIn("error", result)
            self.assertNotIn("score", result)
