"""Анализ с обязательным ИИ по умолчанию и явным локальным резервом."""
import logging

from .. import api_client, config
from .ai import analyze_with_ai
from .quality import analyze_quality_with_rules
from .requirements import extract_requirements
from .result import build_analysis_result
from .rules import analyze_requirement

logger = logging.getLogger(__name__)


def _local_analysis(resume, vacancy, reason):
    # Локальное сопоставление сканирует резюме для каждого требования.
    # Не запускаем неограниченную обработку и не выдаём усечённый балл.
    if max(len(resume), len(vacancy)) > 50_000:
        return {"error": "Для локального анализа сократите каждый текст до 50 000 символов."}
    quality = analyze_quality_with_rules(resume, reason)
    requirements = extract_requirements(vacancy)
    if not requirements:
        return {"error": "Не найдены требования к кандидату. Проверьте текст вакансии.", "quality": quality}
    if len(requirements) > 60:
        return {"error": "Для локального анализа оставьте не более 60 требований.", "quality": quality}
    rows = [analyze_requirement(resume, item) for item in requirements]
    result = build_analysis_result(rows, "rules", quality=quality)
    prefix = "ИИ-анализ временно недоступен. " if api_client.is_configured() else ""
    result["notice"] = prefix + "Использованы локальные правила. " + result["notice"]
    return result


def analyze(resume, vacancy):
    resume = str(resume or "").strip()
    vacancy = str(vacancy or "").strip()
    try:
        api_client.require_configured()
        result = analyze_with_ai(resume, vacancy)
    except api_client.APIClientError:
        if not config.ALLOW_LOCAL_FALLBACK:
            raise
        logger.warning("ИИ-анализ недоступен, используются локальные правила.")
        reason = "API временно недоступен." if api_client.is_configured() else "ИИ не настроен."
        return _local_analysis(resume, vacancy, reason)
    if result.get("error") and not config.ALLOW_LOCAL_FALLBACK:
        raise api_client.APIClientError("AI analysis returned no usable result")
    return result
