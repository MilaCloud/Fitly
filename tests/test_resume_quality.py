import unittest
from unittest.mock import patch

import tests  # noqa: F401
from fitly import analysis, api_client
from fitly.analysis.quality import analyze_quality_with_rules, normalize_ai_quality


class ResumeQualityRulesTests(unittest.TestCase):
    @tests.local_fallback
    def test_quality_is_always_present_without_ai_configuration(self):
        resume = (
            "Python-разработчик. Разработал сервис на Python для обработки данных. "
            "Использовал SQL для отчётов. Настроил Docker для локального запуска. "
        )
        vacancy = "Backend-разработчик. Требования: Python, SQL и Docker."
        with patch("fitly.api_client.is_configured", return_value=False):
            result = analysis.analyze(resume, vacancy)

        self.assertIn("quality", result)
        self.assertEqual(result["quality"]["analysis_mode"], "rules")
        self.assertEqual(
            {item["key"] for item in result["quality"]["checks"]},
            {"water", "repetition", "complexity", "ai_patterns"},
        )
        self.assertIn("score", result["quality"])

    @tests.local_fallback
    def test_rules_detect_water_repetition_complexity_and_template_phrases(self):
        resume = (
            "Ответственный и коммуникабельный специалист. Быстро обучаюсь и нацелен на результат. "
            "Осуществлял деятельность по улучшению процессов. "
            "Осуществлял деятельность по улучшению процессов. "
            "Обладаю обширным опытом и готов внести свой вклад в развитие компании."
        )
        quality = analyze_quality_with_rules(resume)
        checks = {item["key"]: item for item in quality["checks"]}

        self.assertEqual(checks["water"]["level"], "high")
        self.assertEqual(checks["repetition"]["level"], "high")
        self.assertEqual(checks["complexity"]["level"], "medium")
        self.assertEqual(checks["ai_patterns"]["level"], "medium")
        self.assertTrue(checks["water"]["evidence"])
        self.assertIn("не являются доказательством", quality["notice"])

    def test_ai_quality_requires_all_four_criteria_and_validates_quotes(self):
        raw = {
            "score": 72,
            "summary": "Есть общие формулировки и повторы.",
            "checks": [
                {"key": key, "level": "medium", "comment": "Есть отдельные замечания.",
                 "evidence_quotes": ["Разработал сервис на Python", "Этой фразы нет в резюме."],
                 "recommendation": "Добавьте контекст и результат."}
                for key in ("water", "repetition", "complexity", "ai_patterns")
            ],
        }
        resume = "Разработал сервис на Python для обработки данных."
        quality = normalize_ai_quality(raw, resume)

        self.assertEqual(quality["analysis_mode"], "ai")
        self.assertEqual(len(quality["checks"]), 4)
        for item in quality["checks"]:
            self.assertEqual(item["evidence"], ["Разработал сервис на Python"])
        self.assertIsNone(normalize_ai_quality({"score": 90, "summary": "Нет проверок", "checks": []}, resume))

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.model_name", return_value="test-model")
    @patch("fitly.api_client.complete_json")
    def test_ai_analysis_returns_ai_quality_with_the_match_result(self, complete_json, _model, _configured):
        resume = "Разработал сервис на Python для обработки данных. Использовал PostgreSQL в проекте."
        vacancy = "Backend-разработчик. Требования: практический опыт Python."
        complete_json.return_value = {
            "requirements": [{
                "text": "Практический опыт Python",
                "source_quote": "практический опыт Python",
                "importance": "required",
                "status": "covered",
                "evidence_quote": "Разработал сервис на Python",
                "evidence_type": "practice",
                "reason": "Есть конкретный пример разработки.",
            }],
            "quality": {
                "score": 91,
                "summary": "Текст конкретный, без выраженных проблем.",
                "checks": [
                    {"key": key, "level": "low", "comment": "Существенных проблем не найдено.",
                     "evidence_quotes": [], "recommendation": "Сохраняйте конкретику."}
                    for key in ("water", "repetition", "complexity", "ai_patterns")
                ],
            },
        }

        result = analysis.analyze(resume, vacancy)

        self.assertEqual(result["quality"]["analysis_mode"], "ai")
        self.assertEqual(result["quality"]["score"], 91)
        self.assertEqual(len(result["quality"]["checks"]), 4)
        self.assertEqual(complete_json.call_count, 1)

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.complete_json", side_effect=api_client.APIClientError("API временно недоступен"))
    @tests.local_fallback
    def test_api_failure_uses_rules_so_quality_check_is_not_skipped(self, _complete, _configured):
        resume = "Разработал сервис на Python для обработки данных и поддерживал его в production."
        vacancy = "Backend-разработчик. Требования: Python и опыт разработки."
        result = analysis.analyze(resume, vacancy)

        self.assertEqual(result["analysis_mode"], "rules")
        self.assertEqual(result["quality"]["analysis_mode"], "rules")
        self.assertIn("ИИ-анализ временно недоступен", result["notice"])
        self.assertIn("API временно недоступен", result["quality"]["notice"])

    @patch("fitly.api_client.is_configured", return_value=True)
    @patch("fitly.api_client.model_name", return_value="test-model")
    @patch("fitly.api_client.complete_json", return_value={
        "requirements": [{
            "text": "Python", "source_quote": "Python", "importance": "required",
            "status": "covered", "evidence_quote": "Разработал сервис на Python",
            "evidence_type": "practice", "reason": "Есть опыт.",
        }],
    })
    @tests.local_fallback
    def test_missing_ai_quality_block_uses_required_rules_fallback(self, _complete, _model, _configured):
        resume = "Разработал сервис на Python для обработки данных и поддерживал его в production."
        result = analysis.analyze(resume, "Backend-разработчик. Требования: Python и опыт разработки.")

        self.assertEqual(result["quality"]["analysis_mode"], "rules")
        self.assertIn("резервная проверка", result["quality"]["notice"])
        self.assertEqual(len(result["quality"]["checks"]), 4)


    @tests.local_fallback
    def test_quality_is_returned_even_when_vacancy_has_no_extractable_requirements(self):
        resume = "Разработал сервис на Python для обработки данных и поддерживал его в production. " * 2
        vacancy = "Описание компании и условий работы. В этой вакансии нет сформулированных требований. " * 2
        with patch("fitly.api_client.is_configured", return_value=False):
            result = analysis.analyze(resume, vacancy)

        self.assertIn("error", result)
        self.assertIn("quality", result)
        self.assertEqual(len(result["quality"]["checks"]), 4)

    @tests.local_fallback
    def test_quality_score_does_not_change_vacancy_match_score(self):
        from fitly.analysis.result import build_analysis_result

        rows = [{
            "requirement": "Python",
            "status": "covered",
            "evidence": "Разработал сервис на Python",
            "weight": 1.0,
            "coverage": 1.0,
            "reason": "Подтверждено цитатой.",
        }]
        low_quality = analyze_quality_with_rules(
            "Ответственный коммуникабельный специалист. Быстро обучаюсь. " * 3
        )
        result = build_analysis_result(rows, "rules", quality=low_quality)

        self.assertEqual(result["score"], 100)
        self.assertLess(result["quality"]["score"], 100)

    def test_frontend_contains_an_independent_quality_panel(self):
        from pathlib import Path
        from fitly import config

        html = (Path(config.STATIC_DIR) / "analysis.html").read_text(encoding="utf-8")
        script = (Path(config.STATIC_DIR) / "js" / "analysis.js").read_text(encoding="utf-8")
        self.assertIn('id="qualityResult"', html)
        self.assertIn('id="qualityScore"', html)
        self.assertIn('id="qualityChecks"', html)
        self.assertIn("renderQuality(data.quality)", script)
        self.assertIn("id=\"qualityResult\"", html)



if __name__ == "__main__":
    unittest.main()
