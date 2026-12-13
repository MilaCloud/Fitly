import unittest
from unittest.mock import patch

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import analysis
from fitly.interview import InterviewSessionManager


@tests.local_fallback
class VacancyAnalysisAITests(unittest.TestCase):
    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.model_name", return_value="test-model")
    @patch("fitly.api_client.complete_json")
    def test_ai_analysis_checks_source_quotes_and_resume_evidence(self, complete_json, _model, _configured):
        vacancy = (
            "Python-разработчик для продуктовой команды. Требования к кандидату:\n"
            "- Практический опыт Python\n"
            "- Опыт работы с PostgreSQL\n"
            "Будет плюсом опыт Docker."
        )
        resume = "Разработал сервис на Python и поддерживал его. Использовал PostgreSQL для хранения данных."
        complete_json.return_value = {
            "requirements": [
                {
                    "text": "Практический опыт Python",
                    "source_quote": "Практический опыт Python",
                    "importance": "required",
                    "status": "covered",
                    "evidence_quote": "Разработал сервис на Python",
                    "reason": "Есть практический пример разработки.",
                },
                {
                    "text": "Опыт работы с PostgreSQL",
                    "source_quote": "Опыт работы с PostgreSQL",
                    "importance": "required",
                    "status": "covered",
                    "evidence_quote": "Использовал PostgreSQL для хранения данных",
                    "reason": "Упомянуто практическое применение.",
                },
                {
                    "text": "Docker",
                    "source_quote": "опыт Docker",
                    "importance": "normal",
                    "status": "covered",
                    "evidence_quote": "Использовал Docker в production",
                    "reason": "Цитата отсутствует в резюме и должна быть отклонена.",
                },
            ]
        }

        result = analysis.analyze(resume, vacancy)
        self.assertEqual(result["analysis_mode"], "ai")
        self.assertEqual(len(result["requirements"]), 3)
        self.assertEqual(result["requirements"][0]["status"], "covered")
        self.assertEqual(result["requirements"][2]["status"], "missing")
        self.assertEqual(result["requirements"][2]["evidence"], "")
        self.assertEqual(result["requirements"][2]["weight"], 0.75)
        self.assertLess(result["score"], 100)

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.model_name", return_value="test-model")
    @patch("fitly.api_client.complete_json", return_value={"requirements": [{
        "text": "6+ лет общего опыта",
        "source_quote": "6+ лет общего опыта, из них 2+ года в роли lead",
        "importance": "required",
        "status": "missing",
        "evidence_quote": "",
        "reason": "Нет подтверждения.",
    }]})
    def test_prompt_explicitly_splits_nested_experience_requirements(self, complete_json, _model, _configured):
        vacancy = "Требования: 6+ лет общего опыта, из них 2+ года в роли lead."
        analysis.analyze_with_ai("Опыт разработчика " * 20, vacancy)
        instructions = complete_json.call_args.args[0]
        self.assertIn("Разбивай составные требования на отдельные проверяемые пункты", instructions)
        self.assertIn("2+ года опыта в роли lead", instructions)

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.complete_json", return_value={"requirements": []})
    def test_ai_empty_requirements_returns_error(self, _complete, _configured):
        result = analysis.analyze("Опыт кандидата " * 20, "Описание компании и условий вакансии " * 5)
        self.assertIn("error", result)
        self.assertNotIn("score", result)


class InterviewAITests(unittest.TestCase):
    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.complete_json")
    def test_ai_generates_questions_and_evaluates_answers(self, complete_json, _configured):
        complete_json.side_effect = [
            {
                "questions": [
                    {"requirement_index": 0, "question": "Что произойдёт, если изменить список, переданный как аргумент функции по умолчанию в Python?", "kind": "theory"},
                    {"requirement_index": 1, "question": "Чем отличаются INNER JOIN и LEFT JOIN в SQL и что попадёт в результат, если совпадения справа нет?", "kind": "comparison"},
                    {"requirement_index": 2, "question": "Контейнер Docker запускается и сразу завершается. Какие команды покажут его exit code и логи, и что проверишь дальше?", "kind": "scenario"},
                    {"requirement_index": 0, "question": "Как генератор Python с yield отличается от списка и в каком случае он позволяет сократить расход памяти?", "kind": "task"},
                ]
            },
            {
                "score": 88,
                "level": "Сильный ответ",
                "feedback": "Хороший конкретный пример с личными действиями и результатом.",
                "strengths": ["Есть контекст", "Описан личный вклад"],
                "improvements": ["Добавьте архитектурные детали"],
                "metrics": {"relevance": 90, "accuracy": 85, "reasoning": 90, "application": 85},
            },
        ]

        manager = InterviewSessionManager()
        session = manager.start_session(["Python", "SQL", "Docker"])
        self.assertEqual(session["question_source"], "ai")
        self.assertTrue(session["ai_enabled"])
        response = manager.submit_answer(
            session["session_id"],
            "Я разработал на Python сервис обработки данных, настроил этапы и проверил результат. В итоге время обработки снизилось на 25 процентов.",
        )
        self.assertFalse(response["finished"])
        self.assertEqual(response["answer_feedback"]["evaluation_mode"], "ai")
        self.assertEqual(response["answer_feedback"]["score"], 88)
        self.assertEqual(complete_json.call_count, 2)
        prompt = complete_json.call_args_list[0].args[0]
        self.assertIn("НЕ задавай вопросы про личный опыт и soft skills", prompt)
        self.assertIn("WHERE vs HAVING", prompt)

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.complete_json", return_value={"questions": [
        {"requirement_index": 0, "question": "Расскажите о вашем личном опыте работы с PostgreSQL и о том, какие задачи вы решали.", "kind": "experience"},
        {"requirement_index": 0, "question": "Как вы подходите к написанию сложных SQL-запросов?", "kind": "approach"},
        {"requirement_index": 0, "question": "Опишите ваш типичный процесс проверки запроса.", "kind": "problem_solving"},
        {"requirement_index": 0, "question": "Какой результат вы получили при оптимизации PostgreSQL?", "kind": "results"},
    ]})
    @tests.local_fallback
    def test_generic_ai_questions_are_rejected_for_specific_fallback(self, _complete, _configured):
        manager = InterviewSessionManager()
        session = manager.start_session(["SQL и PostgreSQL"])
        self.assertEqual(session["question_source"], "rules")
        self.assertIn("WHERE", session["question"])
        self.assertIn("HAVING", session["question"])

    @patch("fitly.api_client.is_configured", return_value=False)
    @tests.local_fallback
    def test_rule_questions_are_specific_for_sql_and_airflow(self, _configured):
        manager = InterviewSessionManager()
        session = manager.start_session(["SQL и PostgreSQL", "Apache Airflow"])
        questions = [session["question"]]
        session_id = session["session_id"]
        for _ in range(3):
            response = manager.submit_answer(session_id, "В SQL WHERE фильтрует строки до группировки, HAVING после GROUP BY. Например, WHERE status = 'ok'.")
            if not response["finished"]:
                questions.append(response["next_question"])
        joined = " ".join(questions)
        self.assertIn("WHERE", joined)
        self.assertIn("HAVING", joined)
        self.assertIn("LEFT JOIN", joined)
        self.assertIn("catchup", joined)
        self.assertNotIn("личном опыте", joined.lower())

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.complete_json", side_effect=Exception("unexpected"))
    @tests.local_fallback
    def test_question_generation_uses_local_fallback_on_api_error(self, _complete, _configured):
        manager = InterviewSessionManager()
        session = manager.start_session(["Python"])
        self.assertEqual(session["question_source"], "rules")
        self.assertIn("резервные", session["notice"])


class RoutMyConfigurationTests(unittest.TestCase):
    def test_routmy_defaults_are_selected(self):
        from fitly import api_client
        with patch.dict("os.environ", {
            "ROUTMY_API_KEY": "test-rout-key",
        }, clear=True):
            self.assertTrue(api_client.is_configured())
            self.assertEqual(api_client.model_name(), "qwen/qwen3.7-max")

    @patch("fitly.api_client.urlopen")
    def test_request_targets_routmy_responses_endpoint(self, urlopen):
        from fitly import api_client

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                return ('{"output":[{"type":"message","content":[{"type":"output_text","text":"{\\"ok\\":true}"}]}]}').encode("utf-8")

        urlopen.return_value = FakeResponse()
        with patch.dict("os.environ", {
            "ROUTMY_API_KEY": "test-rout-key",
            "ROUTMY_BASE_URL": "https://api.rout.my/v1",
            "ROUTMY_MODEL": "qwen/qwen3.7-max",
            "ROUTMY_TIMEOUT": "25",
        }, clear=True):
            result = api_client.complete_json("Return JSON.", {"hello": "world"})

        self.assertEqual(result, {"ok": True})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.rout.my/v1/responses")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-rout-key")
        import json
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["model"], "qwen/qwen3.7-max")
        self.assertEqual(body["text"]["format"]["type"], "json_object")


if __name__ == "__main__":
    unittest.main()
