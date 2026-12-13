"""Сопроводительное письмо по анализу выбранной вакансии."""
import re

from ... import api_client, config, database
from ...letter import generate_letter
from ..request import HttpError

HEX_ID_RE = re.compile(r"[a-fA-F0-9]{32}")


def create(handler):
    data = handler.read_json_object(config.MAX_PATCH_BODY, "Некорректный размер запроса.")
    job_id = str(data.get("job_id") or "")
    if not HEX_ID_RE.fullmatch(job_id):
        raise HttpError(400, "Выберите вакансию из трекера.")

    database_file = handler.context.database_file
    exists, owner = database.get_job_owner(job_id, database_file)
    if not exists or owner != handler.user_id:
        raise HttpError(404, "Вакансия не найдена.")
    job_analysis = database.get_job_analysis(job_id, database_file)
    if not job_analysis or not job_analysis.get("analysis_id"):
        raise HttpError(422, "Для этой вакансии ещё нет анализа. Выполните анализ резюме на странице «Анализ резюме».")

    handler.check_rate_limit("letter")
    user = handler.current_user or {}
    try:
        result = generate_letter(
            job_analysis,
            name=user.get("name", ""),
            tone=str(data.get("tone") or "business"),
            mention_gap=data.get("mention_gap", True) is not False,
            title=data.get("title"),
            company=data.get("company"),
        )
    except api_client.APIClientError as exc:
        raise HttpError(503, api_client.PUBLIC_UNAVAILABLE_MESSAGE) from exc
    handler.send_json(result)
