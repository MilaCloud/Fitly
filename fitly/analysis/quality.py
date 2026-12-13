"""Нормализация результатов ИИ-проверки качества резюме.

Пользовательские проверки выполняются только языковой моделью. Локальная
эвристическая оценка не используется как запасной режим.
"""
import re


CHECKS = {
    "water": {
        "title": "Вода и общие фразы",
        "description": "Клише, самооценки и утверждения без конкретных действий или результата.",
        "recommendation": "Замените общие качества конкретными задачами, личными действиями и результатами.",
    },
    "repetition": {
        "title": "Однотипные формулировки",
        "description": "Повторы слов, одинаковое начало пунктов и дублирующие друг друга предложения.",
        "recommendation": "Объедините повторы и разнообразьте описание опыта: задача, действие, результат.",
    },
    "complexity": {
        "title": "Заумные и перегруженные фразы",
        "description": "Канцелярит, чрезмерно сложные обороты и длинные предложения без ясного смысла.",
        "recommendation": "Упростите фразы, оставив точные профессиональные термины там, где они действительно нужны.",
    },
    "ai_patterns": {
        "title": "Возможные шаблонные следы ИИ",
        "description": "Слишком универсальные, гладкие или шаблонные обороты без индивидуальных деталей.",
        "recommendation": "Проверьте такие формулировки вручную и замените их фактами из собственного опыта.",
    },
}

_LEVELS = {"low": "Низкий", "medium": "Умеренный", "high": "Высокий"}
_LEVEL_ALIASES = {
    "low": "low", "низкий": "low", "нет": "low", "минимальный": "low", "не выявлено": "low",
    "medium": "medium", "средний": "medium", "умеренный": "medium", "moderate": "medium",
    "high": "high", "высокий": "high", "значительный": "high", "сильный": "high",
}

def _check(key, level, comment, evidence=None, recommendation=None):
    definition = CHECKS[key]
    return {
        "key": key,
        "title": definition["title"],
        "level": level,
        "level_label": _LEVELS[level],
        "comment": str(comment or "")[:900],
        "evidence": list(evidence or [])[:4],
        "recommendation": str(recommendation or definition["recommendation"])[:500],
    }


def _score_for_checks(checks):
    # Категории имеют одинаковый вес; высокий риск снижает оценку сильнее среднего.
    penalty = {"low": 0, "medium": 12, "high": 25}
    return max(0, min(100, 100 - sum(penalty.get(item["level"], 0) for item in checks)))


def _status_for_score(score):
    if score >= 85:
        return "good", "Хорошее качество"
    if score >= 65:
        return "attention", "Есть что улучшить"
    return "poor", "Требуется доработка"


def _assemble_quality(checks, summary, score, mode, notice):
    score = max(0, min(100, int(score)))
    status, status_label = _status_for_score(score)
    return {
        "title": "Качество резюме",
        "score": score,
        "status": status,
        "status_label": status_label,
        "summary": str(summary or "")[:1200],
        "checks": checks,
        "analysis_mode": mode,
        "notice": notice,
    }


def analyze_quality_with_rules(resume, fallback_reason=None):
    """Отклоняет локальную оценку: проверка качества доступна только через ИИ."""
    from .. import api_client
    raise api_client.APIClientError("Проверка качества резюме доступна только через ИИ.")


def normalize_ai_quality(raw_quality, resume):
    """Проверить структуру и все приведённые моделью цитаты из резюме."""
    if not isinstance(raw_quality, dict):
        return None
    raw_checks = raw_quality.get("checks")
    if not isinstance(raw_checks, list):
        return None
    indexed = {}
    for item in raw_checks:
        if isinstance(item, dict):
            key = str(item.get("key") or "").strip()
            if key in CHECKS:
                indexed[key] = item
    if set(indexed) != set(CHECKS):
        return None

    checks = []
    for key in CHECKS:
        item = indexed[key]
        raw_level = str(item.get("level") or "").strip().lower()
        level = _LEVEL_ALIASES.get(raw_level)
        if not level:
            return None
        raw_evidence = item.get("evidence_quotes", item.get("evidence", []))
        if isinstance(raw_evidence, str):
            raw_evidence = [raw_evidence]
        if not isinstance(raw_evidence, list):
            raw_evidence = []
        # Модель не может показать читателю цитату, которой нет в исходном резюме.
        evidence = []
        for quote in raw_evidence:
            quote = str(quote or "").strip()
            if quote and len(quote) <= 500 and _quote_is_present(resume, quote) and quote not in evidence:
                evidence.append(quote)
            if len(evidence) >= 4:
                break
        comment = str(item.get("comment") or item.get("details") or "").strip()
        recommendation = str(item.get("recommendation") or "").strip()
        if not comment:
            return None
        checks.append(_check(key, level, comment, evidence, recommendation or None))

    raw_score = raw_quality.get("score")
    try:
        score = int(round(float(raw_score)))
    except (TypeError, ValueError):
        score = _score_for_checks(checks)
    summary = str(raw_quality.get("summary") or "").strip()
    if not summary:
        return None
    return _assemble_quality(
        checks,
        summary,
        score,
        "ai",
        "Проверка качества выполнена языковой моделью. Стилистические признаки не доказывают, что текст написан нейросетью.",
    )


def _quote_is_present(source, quote):
    """Точное совпадение цитаты с допуском к разному количеству пробелов."""
    quote_normalised = re.sub(r"\s+", " ", str(quote or "").lower().replace("ё", "е")).strip()
    source_normalised = re.sub(r"\s+", " ", str(source or "").lower().replace("ё", "е")).strip()
    return bool(quote_normalised) and quote_normalised in source_normalised
