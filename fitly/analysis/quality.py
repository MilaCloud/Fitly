"""Нормализация ответа ИИ и отдельная оценка по локальным правилам."""
from collections import Counter
import re

from .. import api_client, config
from .text import norm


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


_MARKERS = {
    "water": re.compile(
        r"\b(?:ответственн(?:ый|ая)|коммуникабельн\w*|стрессоустойчив\w*|целеустремл[её]н\w*|"
        r"быстро обучаюсь|нацелен\w* на результат|активная жизненная позиция)\b", re.I),
    "complexity": re.compile(
        r"\b(?:осуществля\w* деятельность|реализаци\w* мероприятий|в рамках осуществления|"
        r"в целях обеспечения|производил\w* работы по|посредством осуществления)\b", re.I),
    "ai_patterns": re.compile(
        r"\b(?:обладаю (?:обширным|богатым) опытом|внести свой вклад|динамично развивающ\w*|"
        r"уникальн\w* сочетани\w*|команд\w* профессионалов|в современном мире)\b", re.I),
}


def _rule_evidence(resume):
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|[;\n]+", resume) if s.strip()]
    counts = Counter(norm(s) for s in sentences if len(s.split()) >= 3)
    openings = Counter(norm(s).split()[0] for s in sentences if len(s.split()) >= 4)
    evidence = {key: [] for key in CHECKS}
    for sentence in sentences:
        text = norm(sentence)
        if counts[text] > 1 or openings[text.split()[0]] >= 3:
            evidence["repetition"].append(sentence[:220])
        for key, pattern in _MARKERS.items():
            evidence[key].extend(match.group() for match in pattern.finditer(sentence))
        if len(sentence.split()) > 30:
            evidence["complexity"].append(sentence[:220])
    return evidence


def analyze_quality_with_rules(resume, fallback_reason=None):
    if not config.ALLOW_LOCAL_FALLBACK:
        raise api_client.APIClientError("Проверка качества резюме доступна только через ИИ.")
    checks = []
    for key, matches in _rule_evidence(resume).items():
        quotes = list(dict.fromkeys(matches))
        count = len(matches) if key == "repetition" else len(quotes)
        threshold = 2 if key == "repetition" else 3
        level = "high" if count >= threshold else "medium" if count else "low"
        comment = CHECKS[key]["description"] if count else "Явных признаков по этому критерию не найдено."
        checks.append(_check(key, level, comment, quotes))
    score = _score_for_checks(checks)
    summary = "Локальная проверка: критериев с замечаниями — %d из 4." % sum(bool(c["evidence"]) for c in checks)
    notice = "Стилистические признаки не являются доказательством использования ИИ."
    if fallback_reason:
        notice = f"{fallback_reason} Выполнена резервная проверка по правилам. {notice}"
    return _assemble_quality(checks, summary, score, "rules", notice)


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
