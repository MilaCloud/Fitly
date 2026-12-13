import unittest

import tests  # noqa: F401  изолирует тесты от локального .env (см. tests/__init__.py)
from fitly import analysis, config
from fitly.tracker import tracker_fields_from_vacancy
from fitly.web import RequestHandler


class RequirementAnalysisTests(unittest.TestCase):
    def test_conjunction_only_splits_two_named_skills(self):
        self.assertEqual(analysis.split_requirement_line("Python и Django"), ["Python", "Django"])
        self.assertEqual(
            analysis.split_requirement_line("умение работать в команде и самостоятельно"),
            ["умение работать в команде и самостоятельно"],
        )

    def test_postgresql_does_not_inherit_generic_sql_alias(self):
        patterns = analysis.requirement_patterns("Опыт работы с PostgreSQL")
        self.assertIn(r"\bpostgres(?:ql)?\b", patterns)
        self.assertNotIn(r"\bsql\b", patterns)
        row = analysis.analyze_requirement(
            "Писал запросы SQL и работал с MySQL.",
            {"text": "PostgreSQL", "weight": 1.0},
        )
        self.assertEqual(row["status"], "missing")

    def test_one_weak_token_match_does_not_force_partial(self):
        row = analysis.analyze_requirement(
            "Designed a platform.",
            {"text": "Cloud platform design for high availability architecture", "weight": 1.0},
        )
        self.assertLess(row["coverage"], 0.35)
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["evidence"], "")

    def test_evidence_prefers_specific_project_sentence_with_metrics(self):
        resume = (
            "Python. Разработал сервис на Python, который обрабатывает 5k RPS. Python."
        )
        row = analysis.analyze_requirement(resume, {"text": "Python", "weight": 1.0})
        self.assertIn("5k RPS", row["evidence"])
        self.assertEqual(row["status"], "covered")

    def test_matrix_hides_categories_without_vacancy_requirements(self):
        from pathlib import Path
        source = (Path(config.STATIC_DIR) / "js" / "analysis.js").read_text(encoding="utf-8")
        self.assertIn("if (!hasRequirements) return;", source)

    def test_private_config_extensions_are_not_served(self):
        self.assertTrue(RequestHandler._is_private_resource("/config.json"))
        self.assertTrue(RequestHandler._is_private_resource("/settings.yaml"))
        self.assertTrue(RequestHandler._is_private_resource("/.env"))
        self.assertFalse(RequestHandler._is_private_resource("/favicon.ico"))

    def test_tracker_fields_are_extracted_from_vacancy_text(self):
        title, company = tracker_fields_from_vacancy(
            "Вакансия: Product Analyst\nРаботодатель: Acme GmbH\nТребования: SQL, Python."
        )
        self.assertEqual(title, "Product Analyst")
        self.assertEqual(company, "Acme GmbH")

    def test_requirements_are_extracted_from_current_vacancy(self):
        vacancy = (
            "QA инженер. Требования:\n"
            "- Selenium\n"
            "- SQL\n"
            "- Опыт тестирования на Python\n"
            "Обязанности: участие в релизах."
        )
        extracted = analysis.extract_requirements(vacancy)
        self.assertEqual(
            [item["text"] for item in extracted],
            ["Selenium", "SQL", "Опыт тестирования на Python"],
        )

    @tests.local_fallback
    def test_duties_are_not_treated_as_requirements(self):
        vacancy = (
            "Python Developer. Обязанности:\n"
            "- Разрабатывать сервисы на Python\n"
            "- Проводить code review\n"
        )
        self.assertEqual(analysis.extract_requirements(vacancy), [])
        self.assertIn("error", analysis.analyze("Резюме кандидата " * 10, vacancy))

    @tests.local_fallback
    def test_each_requirement_gets_its_own_evidence(self):
        resume = (
            "Разработал сервис на Python. Использовал SQL для отчётов в PostgreSQL. "
            "Настроил Docker для запуска приложения."
        )
        vacancy = "Backend Developer. Требования: Python, SQL, Docker, Kubernetes."
        result = analysis.analyze(resume, vacancy)
        self.assertEqual(
            [row["requirement"] for row in result["requirements"]],
            ["Python", "SQL", "Docker", "Kubernetes"],
        )
        self.assertEqual(
            [row["status"] for row in result["requirements"]],
            ["covered", "covered", "covered", "missing"],
        )
        self.assertTrue(all(row["evidence"] for row in result["requirements"][:3]))
        self.assertEqual(result["requirements"][3]["evidence"], "")

    @tests.local_fallback
    def test_score_changes_when_resume_matches_more_requirements(self):
        vacancy = "Требования: Python, SQL, Docker."
        weak_resume = "Работал с таблицами и готовил отчёты для менеджера. " * 2
        strong_resume = (
            "Разработал скрипт на Python. Писал SQL-запросы. "
            "Настроил Docker для запуска проекта. "
        )
        weak_score = analysis.analyze(weak_resume, vacancy)["score"]
        strong_score = analysis.analyze(strong_resume, vacancy)["score"]
        self.assertGreater(strong_score, weak_score)

    @tests.local_fallback
    def test_no_requirements_returns_error_not_a_score(self):
        vacancy = "Описание компании и условий работы. Вакансия без списка требований."
        result = analysis.analyze("Опыт работы " * 20, vacancy)
        self.assertIn("error", result)
        self.assertNotIn("score", result)


if __name__ == "__main__":
    unittest.main()
