"""Сопроводительное письмо по сохранённому анализу вакансии.

Письмо опирается только на факты анализа: подтверждённые требования и цитаты
из резюме. Шаблон доступен только при разрешённом локальном резерве.
"""
import logging
import re

from . import api_client, config
from .tracker import DEFAULT_COMPANY


logger = logging.getLogger(__name__)
TONES = ("business", "motivated")
MAX_EVIDENCE_ITEMS = 3
MAX_EVIDENCE_LENGTH = 220
MAX_REQUIREMENT_LENGTH = 120
# Единый диапазон длины письма модели: он же подставляется в промпт и проверяется
# в _validate_ai_letter. 300 — нижняя граница для письма с одним-двумя фактами
# без воды (такое письмо занимает около 300–350 символов), 1000 — верхняя, чтобы
# три факта с пробелом помещались, а письмо оставалось коротким.
MIN_AI_LETTER_LENGTH = 300
MAX_AI_LETTER_LENGTH = 1000
MAX_AI_PARAGRAPHS = 5  # приветствие + до 3 абзацев + подпись

# Строгий промпт: объём, структура и допустимые факты заданы явно, а результат
# дополнительно проверяется в _validate_ai_letter. При нарушении возвращается ошибка.
AI_INSTRUCTIONS = (
    "Ты пишешь короткое сопроводительное письмо на русском языке от имени кандидата.\n"
    "ФАКТЫ. Используй только поля confirmed и partial — это цитаты из резюме, привязанные к требованиям вакансии. "
    "Не добавляй опыт, проекты, цифры, компании, сроки, уровни владения и навыки, которых нет в цитатах. "
    "Не пересказывай резюме целиком: выбери 2–3 факта, которые закрывают самые важные требования (они идут первыми). "
    "Факты из partial подавай как есть, не усиливай их.\n"
    "СТРУКТУРА — строго по порядку, абзацы разделяй пустой строкой:\n"
    "1) «Здравствуйте!»\n"
    "2) Одно предложение: на какую вакансию отклик (vacancy_title и company, если company не пуст).\n"
    "3) 2–3 предложения: требование вакансии — чем из опыта оно подтверждено.\n"
    "4) Только если mention_gap = true: одно предложение, что практического опыта с требованием gap пока нет. Без обещаний и оправданий.\n"
    "5) Одно предложение с предложением обсудить детали.\n"
    "6) «С уважением,» и name на новой строке; если name пуст — «С уважением.».\n"
    "ТОН. business — деловой и сдержанный; motivated — деловой, плюс не более одной короткой фразы об интересе к задачам роли.\n"
    "ЗАПРЕЩЕНО: общие фразы и штампы («меня зовут», «хочу предложить свою кандидатуру», «ответственный», "
    "«стрессоустойчивый», «быстро обучаюсь», «команда профессионалов», «динамично развивающаяся компания»), "
    "повторы одного факта, объяснения и комментарии к письму, markdown, списки, эмодзи, плейсхолдеры в скобках. "
    "Формулировки нейтральны по роду.\n"
    "ОБЪЁМ: %d–%d символов вместе с подписью. Если фактов мало, письмо короче: "
    "не добавляй общих фраз и повторов, чтобы набрать объём.\n"
    "Верни только JSON-объект вида {\"letter\": \"текст письма\"}."
) % (MIN_AI_LETTER_LENGTH, MAX_AI_LETTER_LENGTH)
BANNED_PHRASES = (
    "меня зовут", "предложить свою кандидатуру", "стрессоустойчив", "быстро обучаюсь",
    "команда профессионалов", "динамично развивающ", "[", "]", "**", "##",
)


def _clean(value, limit):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:—- ")
    return cut + "…"


def _sentence(value):
    text = _clean(value, MAX_EVIDENCE_LENGTH).lstrip("-—•* ").rstrip(";,:")
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?…" else text + "."


def _weight(row):
    try:
        return float(row.get("weight", 1.0))
    except (TypeError, ValueError):
        return 1.0


def select_facts(requirements):
    """Выбирает до трёх сильных подтверждений и главный пробел из строк анализа."""
    rows = [row for row in requirements or [] if isinstance(row, dict) and row.get("requirement")]

    def pick(status):
        chosen, seen = [], set()
        for row in sorted((r for r in rows if r.get("status") == status), key=_weight, reverse=True):
            evidence = _sentence(row.get("evidence"))
            key = evidence.lower()
            if not evidence or key in seen:
                continue
            seen.add(key)
            chosen.append({
                "requirement": _clean(row["requirement"], MAX_REQUIREMENT_LENGTH),
                "evidence": evidence,
            })
        return chosen

    confirmed = pick("covered")[:MAX_EVIDENCE_ITEMS]
    partial = pick("partial")[:max(0, MAX_EVIDENCE_ITEMS - len(confirmed))]
    missing = sorted((r for r in rows if r.get("status") == "missing"), key=_weight, reverse=True)
    gap = _clean(missing[0]["requirement"], MAX_REQUIREMENT_LENGTH) if missing else ""
    stats = {
        status: sum(1 for row in rows if row.get("status") == status)
        for status in ("covered", "partial", "missing")
    }
    return {"confirmed": confirmed, "partial": partial, "gap": gap, "stats": stats}


def build_template_letter(title, company, facts, name="", tone="business", mention_gap=True):
    target = f"на вакансию «{title}»" if title else "на вашу вакансию"
    if company and company != DEFAULT_COMPANY:
        target += f" в компании «{company}»"
    parts = ["Здравствуйте!", f"Откликаюсь {target}."]
    evidence = dict.fromkeys(item["evidence"] for item in facts["confirmed"] + facts["partial"])
    if evidence:
        parts.append(" ".join(evidence))
    if mention_gap and facts["gap"]:
        parts.append(f"В моём резюме пока нет подтверждения по требованию «{facts['gap']}».")
    closing = "Предлагаю обсудить задачи на собеседовании."
    if tone == "motivated":
        closing = "Мне интересна эта роль, хочу развиваться в этом направлении. " + closing
    parts.append(closing)
    signature = _clean(name, 160)
    parts.append("С уважением,\n" + signature if signature else "С уважением.")
    return "\n\n".join(parts)


def _ai_letter(title, company, facts, name, tone, mention_gap):
    payload = {
        "vacancy_title": title,
        "company": "" if company == DEFAULT_COMPANY else company,
        "name": name,
        "tone": tone,
        "mention_gap": bool(mention_gap and facts["gap"]),
        "confirmed": facts["confirmed"],
        "partial": facts["partial"],
        "gap": facts["gap"] if mention_gap else "",
    }
    data = api_client.complete_json(AI_INSTRUCTIONS, payload, max_output_tokens=900)
    return _validate_ai_letter(str(data.get("letter") or "").strip())


def _validate_ai_letter(letter):
    """Отклоняет ответ модели, нарушивший ограничения промпта."""
    letter = re.sub(r"\n{3,}", "\n\n", letter.replace("\r", "")).strip()
    if not MIN_AI_LETTER_LENGTH <= len(letter) <= MAX_AI_LETTER_LENGTH:
        raise api_client.APIClientError("Модель вернула письмо неподходящей длины.")
    lowered = letter.lower()
    if any(phrase in lowered for phrase in BANNED_PHRASES):
        raise api_client.APIClientError("Модель вернула письмо со штампами или разметкой.")
    if len([part for part in letter.split("\n\n") if part.strip()]) > MAX_AI_PARAGRAPHS + 1:
        raise api_client.APIClientError("Модель вернула слишком длинное письмо.")
    return letter


def generate_letter(job_analysis, name="", tone="business", mention_gap=True, title=None, company=None):
    """Генерирует письмо по фактам последнего анализа вакансии."""
    if tone not in TONES:
        tone = "business"
    job = job_analysis.get("job") or {}
    title = _clean(title if title is not None and str(title).strip() else job.get("title"), 160)
    company = _clean(company if company is not None and str(company).strip() else job.get("company"), 160)
    facts = select_facts(job_analysis.get("requirements"))

    warnings = []
    if not facts["confirmed"] and not facts["partial"]:
        warnings.append(
            "В анализе нет подтверждённых требований, поэтому в письме не будет фактов об опыте. "
            "Обновите резюме и повторите анализ."
        )
    if not str(name or "").strip():
        warnings.append("В профиле не указано имя: подпишите письмо вручную.")

    try:
        api_client.require_configured()
        letter = _ai_letter(title, company, facts, name, tone, mention_gap)
        mode = "ai"
        notice = "Письмо сформировано ИИ по подтверждённым фактам анализа. Проверьте текст перед отправкой."
    except api_client.APIClientError:
        if not config.ALLOW_LOCAL_FALLBACK:
            raise
        logger.warning("Письмо ИИ недоступно или отклонено проверкой, использован шаблон.")
        letter = build_template_letter(title, company, facts, name, tone, mention_gap)
        mode = "template"
        notice = "ИИ сейчас недоступен или письмо не прошло проверку. Использован шаблон. Проверьте текст перед отправкой."
    return {
        "letter": letter,
        "char_count": len(letter),
        "mode": mode,
        "notice": notice,
        "warnings": warnings,
        "job": {"id": job.get("id"), "title": title, "company": company},
        "analysis_id": job_analysis.get("analysis_id"),
        "analyzed_at": job_analysis.get("analyzed_at"),
        "stats": facts["stats"],
    }
