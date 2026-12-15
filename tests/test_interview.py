import unittest

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly.interview import InterviewSessionManager


class InterviewSessionTests(unittest.TestCase):
    def setUp(self):
        self.manager = InterviewSessionManager()
        self.requirements = [
            {"requirement": "Python", "status": "covered", "weight": 1},
            {"requirement": "SQL и PostgreSQL", "status": "partial", "weight": 1},
            {"requirement": "Docker", "status": "missing", "weight": 1.5},
        ]

    @tests.interview_available
    def test_session_has_four_unique_questions(self):
        session = self.manager.start_session(self.requirements)
        seen = [session["question"]]
        session_id = session["session_id"]

        for index in range(3):
            response = self.manager.submit_answer(
                session_id,
                "Я разработал учебный проект, использовал инструмент и проверил результат: время обработки сократилось на 20 процентов.",
            )
            if not response["finished"]:
                seen.append(response["next_question"])

        self.assertEqual(len(seen), 4)
        self.assertEqual(len(set(seen)), 4)

    @tests.interview_available
    def test_result_is_returned_after_fourth_answer(self):
        session = self.manager.start_session(self.requirements)
        session_id = session["session_id"]
        answer = "Я разработал ETL-проект на Python, подготовил SQL-запросы и проверил качество данных. Скорость обработки выросла на 20 процентов."

        for _ in range(3):
            response = self.manager.submit_answer(session_id, answer)
            self.assertFalse(response["finished"])

        final = self.manager.submit_answer(session_id, answer)
        self.assertTrue(final["finished"])
        self.assertEqual(final["result"]["summary"]["total_questions"], 4)
        self.assertIn("score", final["result"])

    @tests.interview_available
    def test_skipped_question_counts_and_session_cannot_loop(self):
        session = self.manager.start_session(self.requirements)
        session_id = session["session_id"]
        response = self.manager.submit_answer(session_id, skip=True)
        self.assertFalse(response["finished"])

        for _ in range(2):
            response = self.manager.submit_answer(session_id, "Я выполнял задачу, разработал решение и получил результат 10 процентов.")
            self.assertFalse(response["finished"])

        final = self.manager.submit_answer(session_id, "Я тестировал решение, исправил ошибку и сократил время на 15 процентов.")
        self.assertTrue(final["finished"])
        self.assertEqual(final["result"]["summary"]["skipped"], 1)
        with self.assertRaises(ValueError):
            self.manager.submit_answer(session_id, "Попытка отправить пятый ответ после завершения сессии.")

    def test_empty_requirements_are_rejected(self):
        with self.assertRaises(ValueError):
            self.manager.start_session([])


if __name__ == "__main__":
    unittest.main()
