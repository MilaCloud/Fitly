"""Трекер вакансий: карточки, связь с анализами, разбор заголовка вакансии."""
import re
from datetime import datetime, timezone

from . import database

DEFAULT_COMPANY = "Компания не указана"


def get_job(job_id, database_file, user_id=None):
    """Возвращает карточку вакансии по id или None. С user_id ищет только среди карточек владельца."""
    return next((job for job in database.list_jobs(database_file, user_id) if job["id"] == job_id), None)


LEGAL_FORMS = r"(?:ООО|ОАО|ЗАО|ПАО|АО|НКО|ИП|ГК|LLC|Ltd\.?|Inc\.?|GmbH|Corp\.?)"
_COMPANY_SPLIT_PATTERNS = (
    # «Python-разработчик в компании Ромашка», «Аналитик в ООО Ромашка»
    re.compile(r"^(?P<title>.+?)\s+в\s+(?:компани[июя]\s+)?(?P<company>(?:%s\s+)?[«\"]?[A-ZА-ЯЁ].*)$" % LEGAL_FORMS),
    # «Python-разработчик, ООО Ромашка», «Аналитик — Example Ltd.»
    re.compile(r"^(?P<title>.+?)\s*(?:,|\s[—–-]\s|\s@\s)\s*(?P<company>.*\b%s(?:\s.*)?|%s.*)$" % (LEGAL_FORMS, LEGAL_FORMS)),
)


def split_title_company(text):
    """Отделяет компанию от должности в строке вида «Python-разработчик, ООО Ромашка».

    Срабатывает только при явной организационно-правовой форме или «в компании …»,
    иначе возвращает (text, "").
    """
    text = str(text or "").strip()
    for pattern in _COMPANY_SPLIT_PATTERNS:
        match = pattern.match(text)
        if match:
            title = match.group("title").strip(" \t,—–-")
            company = match.group("company").strip(" \t,.—–-")
            if title and company:
                return title, company
    return text, ""


def tracker_fields_from_vacancy(vacancy):
    """Best-effort extraction of a vacancy title and employer for the tracker."""
    lines = [re.sub(r"\s+", " ", line).strip() for line in str(vacancy or "").splitlines()]
    lines = [line for line in lines if line]

    title = ""
    company = ""
    title_pattern = re.compile(
        r"^(?:должность|название вакансии|вакансия|позиция|job title|position|role)\s*[:—–-]\s*(.+)$",
        re.IGNORECASE,
    )
    company_pattern = re.compile(
        r"^(?:компания|работодатель|организация|company|employer|organization)\s*[:—–-]\s*(.+)$",
        re.IGNORECASE,
    )

    for line in lines:
        match = title_pattern.match(line)
        if match and not title:
            title = match.group(1).strip(" \t-—–:|")
        match = company_pattern.match(line)
        if match and not company:
            company = match.group(1).strip(" \t-—–:|")

    # Common compact format: "Data Analyst | Example Ltd.".
    if lines and (not title or not company):
        first_line = lines[0]
        if "|" in first_line:
            parts = [part.strip() for part in first_line.split("|", 1)]
            if not title and parts[0]:
                title = parts[0]
            if not company and len(parts) > 1 and parts[1]:
                company = parts[1]

    # Otherwise use the first short, non-section line as the vacancy title.
    if not title:
        section_pattern = re.compile(
            r"^(?:требования|обязанности|задачи|условия|о компании|описание|requirements|responsibilities|about us)\b",
            re.IGNORECASE,
        )
        for line in lines:
            candidate = re.sub(r"^[•●▪◦*–—-]+\s*", "", line).strip()
            if candidate and len(candidate) <= 160 and not section_pattern.match(candidate):
                title = candidate
                break

    if title and not company:
        title, company = split_title_company(title)

    title = (title or "Вакансия после анализа")[:160]
    company = (company or DEFAULT_COMPANY)[:160]
    return title, company


def _created_at_distance_seconds(first, second):
    """Разница между датами создания в секундах; None для непонятного формата."""
    try:
        first_date = datetime.fromisoformat(str(first).replace("Z", "+00:00"))
        second_date = datetime.fromisoformat(str(second).replace("Z", "+00:00"))
        if first_date.tzinfo is None:
            first_date = first_date.replace(tzinfo=timezone.utc)
        if second_date.tzinfo is None:
            second_date = second_date.replace(tzinfo=timezone.utc)
        return abs((first_date - second_date).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def backfill_analysis_job_links(database_file):
    """Связывает однозначно совпадающие старые анализы и карточки вакансий."""
    jobs = [job for job in database.list_jobs(database_file) if not job.get("has_analysis")]
    unlinked = database.list_unlinked_analyses(database_file)

    def normalise(value):
        return re.sub(r"\s+", " ", str(value or "").lower().replace("ё", "е")).strip()

    by_title = {}
    by_title_company = {}
    prepared_analyses = []
    for analysis in unlinked:
        title, company = tracker_fields_from_vacancy(analysis.get("vacancy_text", ""))
        prepared_analyses.append({
            "analysis": analysis,
            "owner": analysis.get("user_id"),
            "title": normalise(title),
            "company": normalise(company),
        })

    for job in jobs:
        # Ключи включают владельца: анализ одного пользователя никогда не
        # привязывается к карточке другого.
        owner = job.get("user_id")
        title_key = normalise(job["title"])
        company_key = normalise(job["company"])
        by_title.setdefault((owner, title_key), []).append(job)
        by_title_company.setdefault((owner, title_key, company_key), []).append(job)

    assigned_job_ids = set()
    linked_analysis_ids = set()

    # В ранних версиях анализ и карточка записывались двумя отдельными
    # операциями. У них одинаковое название, но компания могла быть неизвестна,
    # поэтому несколько одноимённых карточек делали обычное сопоставление
    # неоднозначным. При этом записи, созданные одной операцией, разделяют
    # практически одинаковую дату создания. Используем узкое окно и только
    # взаимно-однозначные пары, чтобы не привязать анализ к чужой карточке.
    timestamp_window_seconds = 2
    analysis_candidates = {}
    job_candidates = {}
    for item in prepared_analyses:
        candidates = []
        for job in jobs:
            if item["owner"] != job.get("user_id") or item["title"] != normalise(job["title"]):
                continue
            if item["company"] != normalise(DEFAULT_COMPANY) and item["company"] != normalise(job["company"]):
                continue
            distance = _created_at_distance_seconds(item["analysis"].get("created_at"), job.get("created_at"))
            if distance is not None and distance <= timestamp_window_seconds:
                candidates.append(job)
        analysis_candidates[item["analysis"]["id"]] = candidates
        for job in candidates:
            job_candidates.setdefault(job["id"], []).append(item["analysis"]["id"])

    for item in prepared_analyses:
        analysis = item["analysis"]
        candidates = analysis_candidates.get(analysis["id"], [])
        if len(candidates) != 1:
            continue
        job = candidates[0]
        if len(job_candidates.get(job["id"], [])) != 1:
            continue
        if database.link_analysis_to_job(analysis["id"], job["id"], database_file):
            assigned_job_ids.add(job["id"])
            linked_analysis_ids.add(analysis["id"])

    # Если временная привязка невозможна, сохраняем прежний осторожный алгоритм:
    # уникальное название + компания; неоднозначные карточки остаются несвязанными.
    for analysis in unlinked:
        if analysis["id"] in linked_analysis_ids:
            continue
        title, company = tracker_fields_from_vacancy(analysis.get("vacancy_text", ""))
        owner = analysis.get("user_id")
        title_key = normalise(title)
        if company != DEFAULT_COMPANY:
            matches = by_title_company.get((owner, title_key, normalise(company)), [])
        else:
            matches = by_title.get((owner, title_key), [])
        # Индексы исходных кандидатов не меняются: одна удачная связь не должна
        # делать следующий неоднозначный анализ ошибочно «однозначным».
        if len(matches) == 1 and matches[0]["id"] not in assigned_job_ids:
            job = matches[0]
            if database.link_analysis_to_job(analysis["id"], job["id"], database_file):
                assigned_job_ids.add(job["id"])
    # Старые карточки без текстов получают их из связанных анализов (один раз).
    database.backfill_job_texts(database_file)
