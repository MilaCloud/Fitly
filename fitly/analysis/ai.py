"""Анализ резюме через языковую модель с проверкой цитат."""
import re

from .. import api_client, config
from .levels import (
    LEVEL_LABELS, LEVEL_ORDER, assess, evidence_kind, is_skill_list as _is_skill_list,
    required_level, stated_level,
)
from .requirements import clean_candidate
from .result import build_analysis_result
from .quality import analyze_quality_with_rules, normalize_ai_quality
from .text import norm
from .vocabulary import DESIRABLE_MARKERS, MANDATORY_MARKERS


def _normalised_quote(value):
    return re.sub(r"\s+", " ", str(value or "").lower().replace("ё", "е")).strip()


def _quote_is_present(source, quote):
    quote_norm = _normalised_quote(quote)
    return bool(quote_norm) and quote_norm in _normalised_quote(source)


def _find_source_quote(source, quote):
    """Найти точную цитату с допуском к разному количеству пробелов."""
    words = str(quote or "").strip().split()
    if not words:
        return None
    pattern = r"\s+".join(re.escape(word) for word in words)
    return re.search(pattern, str(source or ""), re.I)


def _validated_importance(vacancy, source_quote, model_importance):
    """Проверяет важность по маркерам в контексте самой вакансии."""
    fallback = str(model_importance or "normal").lower()
    if fallback not in {"required", "normal", "preferred"}:
        fallback = "normal"
    quote_match = _find_source_quote(vacancy, source_quote)
    if not quote_match:
        return fallback

    start, end = quote_match.span()
    line_start = vacancy.rfind("\n", 0, start) + 1
    line_end = vacancy.find("\n", end)
    if line_end < 0:
        line_end = len(vacancy)
    same_line = vacancy[line_start:line_end]

    # Контекст действует до следующего раздела (например, «Обязанности» или «Условия»).
    prefix = vacancy[:start]
    context_start = max(0, start - 1200)
    context = prefix[context_start:]
    reset_pattern = re.compile(
        r"(?im)^\s*(?:обязанности|задачи|условия|мы предлагаем|о компании|о нас|"
        r"responsibilities|what we offer|about us)\b[^\n]*"
    )
    resets = list(reset_pattern.finditer(context))
    if resets:
        context = context[resets[-1].end():]

    desirable_before = list(DESIRABLE_MARKERS.finditer(context))
    mandatory_before = list(MANDATORY_MARKERS.finditer(context))
    desirable_same_line = bool(DESIRABLE_MARKERS.search(same_line))
    mandatory_same_line = bool(MANDATORY_MARKERS.search(same_line))

    if desirable_same_line or desirable_before:
        return "preferred"
    if mandatory_same_line or mandatory_before:
        return "required"
    return fallback


AI_INSTRUCTIONS = """Ты — строгий эксперт по анализу резюме. Сопоставь резюме и вакансию только по их текстам. Ничего не додумывай.
Верни только JSON-объект с ключами requirements (массив объектов) и quality (обязательная отдельная проверка качества резюме).
Каждый объект: text (короткое понятное название требования), source_quote (дословная непрерывная цитата из вакансии, подтверждающая, что это именно требование к кандидату), importance (required, preferred или normal), required_level (уровень, который вакансия прямо требует: basic, confident, advanced, либо пустая строка, если уровень не указан), status (covered, partial или missing), evidence_quote (дословная непрерывная цитата из резюме либо пустая строка), evidence_type (practice — в цитате описано, что кандидат делал с навыком; mention — навык только назван, например в списке навыков; none — подтверждения нет), candidate_level (уровень, который резюме указывает прямо: basic, confident, advanced, либо пустая строка), reason (одно-два предложения на русском: на чём основан вывод и чего не хватает).
Извлекай только требования к кандидату: навыки, опыт, знания, образование, языки, инструменты и компетенции. Не превращай обязанности работодателя, описание компании, условия или преимущества вакансии в требования. Не добавляй знаний и технологий, которых нет в вакансии. Не объединяй несвязанные требования. Разбивай составные требования на отдельные проверяемые пункты: например, «6+ лет общего опыта, из них 2+ года в роли lead» — это два отдельных требования («6+ лет общего опыта» и «2+ года опыта в роли lead»), каждое со своей дословной source_quote из вакансии. Не теряй уточнения, ограничения, числа, уровни и специализации. Сохраняй важные условия, например уровень опыта или владение конкретной технологией.
Правила статуса:
- Совпадение ключевого слова — ещё не подтверждение. Оценивай контекст: что именно кандидат делал, где и с каким результатом.
- covered — цитата прямо и полностью подтверждает требование, включая требуемый уровень, срок или специализацию.
- partial — навык только упомянут (mention), подтверждена лишь часть составного требования, опыт близкий, но не тот же, или вакансия требует уровень (например, «уверенный»), а резюме его прямо не указывает.
- missing — подтверждения нет. Тогда evidence_quote — пустая строка, evidence_type — none.
- Не приписывай кандидату уровень владения, если он прямо не указан в резюме. Описание одной задачи («Писал аналитические запросы в PostgreSQL») подтверждает практическое применение, но не «уверенный» уровень.
- Если вакансия не требует уровня, не считай отсутствие уровня в резюме недостатком и не пиши об этом в reason.
- Не выдумывай опыт, квалификацию, сроки и уровень. Близкая технология не заменяет требуемую (MySQL не подтверждает PostgreSQL).
Для evidence_quote используй только точный непрерывный фрагмент резюме — не пересказывай своими словами. Не выдумывай цитаты. source_quote также должен быть дословным фрагментом вакансии.
importance=required для явно обязательных условий, preferred для желательных/будет плюсом, normal для остальных. Если требования извлечь нельзя, верни пустой массив.

Дополнительно ОБЯЗАТЕЛЬНО проверь качество резюме независимо от требований вакансии.
Верни ключ quality со структурой:
{
  "score": целое число от 0 до 100,
  "summary": "краткий общий вывод на русском",
  "checks": [
    {"key":"water","level":"low|medium|high","comment":"...","evidence_quotes":["дословные фрагменты резюме"],"recommendation":"..."},
    {"key":"repetition","level":"low|medium|high","comment":"...","evidence_quotes":["дословные фрагменты резюме"],"recommendation":"..."},
    {"key":"complexity","level":"low|medium|high","comment":"...","evidence_quotes":["дословные фрагменты резюме"],"recommendation":"..."},
    {"key":"ai_patterns","level":"low|medium|high","comment":"...","evidence_quotes":["дословные фрагменты резюме"],"recommendation":"..."}
  ]
}
Порядок оценки качества:
- water: оцени, много ли общих слов, воды, клише и самооценок без примеров, действий и результатов.
- repetition: найди одинаковые или однотипные предложения, повторяющиеся глаголы, одинаковое начало пунктов и дубли мыслей.
- complexity: найди канцелярит, искусственно усложнённые/«заумные» обороты, перегруженные предложения и слова, которые не добавляют смысла. Не считай необходимые профессиональные термины недостатком.
- ai_patterns: оцени возможные признаки шаблонного текста, похожего на сгенерированный ИИ: универсальные фразы, однообразную структуру, гладкие, но пустые формулировки, отсутствие индивидуальных деталей. Не утверждай, что текст точно написан ИИ: по одному стилю это достоверно определить нельзя.
Для каждого из четырёх ключей обязательно верни ровно один объект в checks. level означает выраженность проблемы: low — проблема почти не заметна, medium — заметна местами, high — выражена сильно. Не завышай оценку ради строгости: учитывай профессию и контекст резюме. evidence_quotes — только короткие дословные непрерывные фрагменты резюме; не выдумывай цитаты. Если конкретных примеров нет, верни пустой массив. Не используй текст вакансии как основание для проверки качества резюме."""


def _verified_status(requirement, source_quote, evidence, model_status, model_kind):
    """Проверяет вывод модели правилами: статус можно понизить, но не завысить.

    Возвращает (status, reason_override); reason_override не пуст, если статус понижен.
    - навык только упомянут (по словам модели или это строка-перечень навыков) — partial;
    - вакансия требует уверенный/продвинутый уровень, а цитата его прямо не указывает — partial.
    """
    if model_status != "covered":
        return model_status, ""
    level_text = "%s %s" % (requirement, source_quote)
    level = required_level(level_text)
    if model_kind == "mention" or evidence_kind(evidence) == "mention" and _is_skill_list(evidence):
        _status, reason, _kind = assess(level_text, evidence, "partial")
        if evidence_kind(evidence) != "mention":
            reason = "Навык только упомянут в резюме, практическое применение не описано."
        return "partial", reason
    if level in ("confident", "advanced"):
        have = stated_level(evidence)
        if not have or LEVEL_ORDER[have] < LEVEL_ORDER[level]:
            return "partial", (
                "Опыт подтверждён цитатой, но вакансия требует уровень «%s», а в резюме он прямо не указан."
                % LEVEL_LABELS[level]
            )
    return "covered", ""


def analyze_with_ai(resume, vacancy):
    instructions = AI_INSTRUCTIONS
    response = api_client.complete_json(
        instructions,
        {"resume": resume, "vacancy": vacancy},
        max_output_tokens=6500,
    )
    raw_rows = response.get("requirements")
    if not isinstance(raw_rows, list):
        raise api_client.APIClientError("Модель не вернула список требований. Повторите анализ.")

    quality = normalize_ai_quality(response.get("quality"), resume)
    if quality is None:
        if not config.ALLOW_LOCAL_FALLBACK:
            raise api_client.APIClientError("Модель не вернула полную оценку качества резюме.")
        quality = analyze_quality_with_rules(resume, "Модель не вернула все критерии качества.")

    weights = {"required": 1.5, "normal": 1.0, "preferred": 0.75}
    rows = []
    seen = set()
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        text = clean_candidate(str(item.get("text") or item.get("source_quote") or ""))
        source_quote = str(item.get("source_quote") or "").strip()
        key = norm(text)
        # Оставляем только требования, для которых модель указала реальную цитату вакансии.
        if not key or key in seen or not source_quote or not _quote_is_present(vacancy, source_quote):
            continue
        if len(text) > 220:
            continue
        seen.add(key)

        evidence = str(item.get("evidence_quote") or "").strip()
        evidence_valid = bool(evidence and _quote_is_present(resume, evidence))
        status = str(item.get("status") or "partial").lower()
        if status not in ("covered", "partial", "missing"):
            status = "partial"
        reason = str(item.get("reason") or "").strip()
        if not evidence_valid or status == "missing":
            if status != "missing" or not reason:
                reason = "В резюме нет точного фрагмента, который подтверждает это требование."
            evidence = ""
            status = "missing"
        else:
            status, override = _verified_status(
                text, source_quote, evidence, status,
                str(item.get("evidence_type") or "").lower(),
            )
            if override:
                reason = override
        if not reason:
            reason = ("Подтверждено цитатой из резюме." if status == "covered"
                      else "Подтверждение неполное.")
        importance = _validated_importance(vacancy, source_quote, item.get("importance"))
        rows.append({
            "requirement": text,
            "status": status,
            "evidence": evidence,
            "weight": weights[importance],
            "coverage": 1.0 if status == "covered" else (0.5 if status == "partial" else 0.0),
            "reason": reason[:600],
            "source_quote": source_quote[:600],
        })

    if not rows:
        return {
            "error": "ИИ не смог извлечь подтверждённые текстом требования из вакансии. Проверьте текст вакансии и повторите анализ.",
            "quality": quality,
        }
    return build_analysis_result(rows, "ai", api_client.model_name(), quality=quality)
