"""Анализ без ИИ: поиск подтверждений требований в резюме по правилам."""
import re

from .levels import LEVEL_WORDS, assess
from .requirements import requirement_patterns
from .text import norm, stem
from .vocabulary import ACTION_WORDS, STOP_WORDS, WORD_RE


def _evidence_quality(fragment, requirement):
    """Оценивает полезность цитаты: конкретное действие, контекст проекта и результат."""
    value = norm(fragment)
    score = 0
    has_action = bool(ACTION_WORDS.search(fragment))
    has_numbers = bool(re.search(r"\d+(?:[.,]\d+)?\s*(?:%|процент\w*|rps|ms|мс|лет|года|years?)?", value, re.I))
    has_project_context = bool(re.search(
        r"проект\w*|сервис\w*|систем\w*|приложен\w*|команд\w*|production|продакшен|клиент\w*|"
        r"результат\w*|производительн\w*|нагрузк\w*|api|баз\w* данных", value, re.I
    ))
    if has_action:
        score += 3
    if has_numbers:
        score += 2
    if has_project_context:
        score += 2
    if any(re.search(pattern, fragment, re.I) for pattern in requirement_patterns(requirement)):
        score += 2
    # Предпочитаем законченные предложения разумной длины очень длинным фрагментам.
    word_count = len(value.split())
    if 8 <= word_count <= 45:
        score += 1
    if word_count > 70:
        score -= 2
    return (score, has_action, has_numbers, -abs(word_count - 24))


def analyze_requirement(resume, requirement):
    text = requirement["text"]
    # Слова уровня («уверенный», «базовое») — условие к навыку, а не сам навык:
    # их ищем отдельно в levels.assess, а не как ключевые слова в резюме.
    skill_text = LEVEL_WORDS.sub("", text).strip() or text
    patterns = requirement_patterns(skill_text, implied=True)
    hits = []

    if patterns:
        for pattern in patterns:
            for match in re.finditer(pattern, resume, re.I):
                hits.append((match.start(), match.end()))

    # Если синоним из словаря не найден, пробуем сопоставить значимые слова
    # самой формулировки. Это позволяет увидеть частичное подтверждение
    # незнакомого сочетания или близкой словоформы.
    if not hits:
        req_tokens = []
        for match in WORD_RE.finditer(norm(skill_text)):
            token = match.group(0)
            if token not in STOP_WORDS and len(token) > 2:
                normalized = stem(token)
                if normalized and normalized not in req_tokens:
                    req_tokens.append(normalized)

        resume_tokens = {}
        for match in WORD_RE.finditer(resume.lower().replace("ё", "е")):
            normalized = stem(match.group(0))
            resume_tokens.setdefault(normalized, []).append((match.start(), match.end()))

        matched_tokens = [token for token in req_tokens if token in resume_tokens]
        for token in matched_tokens:
            hits.extend(resume_tokens[token])
        coverage = len(matched_tokens) / len(req_tokens) if req_tokens else 0
    else:
        coverage = 1.0

    if not hits:
        return {"requirement": text, "status": "missing", "evidence": "", "weight": requirement["weight"],
                "coverage": 0, "reason": "Упоминание требования в резюме не найдено."}

    # Показываем лучшее предложение с совпадением. Если навык сначала
    # перечислен в списке, но дальше описан в проекте, выбираем описание проекта.
    evidence_options = []
    # Повторения навыка в одной фразе дают одну цитату, а не копию на каждое слово.
    previous_end = -1
    for start_hit, end_hit in sorted(hits):
        if start_hit < previous_end:
            continue
        left_candidates = [resume.rfind(mark, 0, start_hit) for mark in (".", "!", "?", ";", "\n")]
        start = max(left_candidates) + 1
        right_candidates = [position for mark in (".", "!", "?", ";", "\n")
                             if (position := resume.find(mark, end_hit)) != -1]
        end = min(right_candidates) if right_candidates else len(resume)
        if end <= start:
            start = max(0, start_hit - 100)
            end = min(len(resume), end_hit + 130)
        previous_end = end
        fragment = re.sub(r"\s+", " ", resume[start:end]).strip()
        evidence_options.append((_evidence_quality(fragment, text), fragment))
    _quality, evidence = max(evidence_options, key=lambda item: item[0])
    has_context = bool(ACTION_WORDS.search(evidence))

    if coverage >= 0.75:
        # Навык найден: статус и объяснение зависят от контекста и требуемого уровня.
        status, reason, _kind = assess(text, evidence, "covered" if has_context else "partial")
    elif coverage >= 0.35:
        status = "partial"
        reason = ("Найдена только часть формулировки требования (%d%%). "
                  "Опишите этот опыт ближе к тексту вакансии." % round(coverage * 100))
    else:
        status = "missing"
        evidence = ""
        reason = "Найдены лишь отдельные слова требования, подтверждения нет."

    return {
        "requirement": text,
        "status": status,
        "evidence": evidence,
        "weight": requirement["weight"],
        "coverage": round(coverage, 2),
        "reason": reason,
    }
