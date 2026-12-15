"""Тренажёр интервью."""
import logging

from ... import api_client
from ..request import HttpError

logger = logging.getLogger(__name__)


def get_session(handler, session_id):
    try:
        info = handler.context.interview_sessions.get_session_info(session_id, user_id=handler.user_id)
    except ValueError as exc:
        raise HttpError(404, str(exc)) from exc
    handler.send_json(info)


def start(handler):
    data = handler.read_json_object()
    requirements = data.get("requirements", [])
    if not isinstance(requirements, list) or not requirements:
        raise HttpError(422, "Нет требований для тренировки. Сначала выполните анализ вакансии.")
    handler.check_rate_limit("interview")
    try:
        result = handler.context.interview_sessions.start_session(requirements, user_id=handler.user_id)
    except api_client.APIClientError as exc:
        logger.warning("Не удалось создать ИИ-сессию интервью: %s", exc)
        raise HttpError(503, api_client.PUBLIC_UNAVAILABLE_MESSAGE) from exc
    handler.send_json(result)


def answer(handler):
    data = handler.read_json_object()
    session_id = str(data.get("session_id", ""))
    text = str(data.get("answer", ""))
    skip = bool(data.get("skip", False))
    handler.check_rate_limit("interview")
    try:
        result = handler.context.interview_sessions.submit_answer(
            session_id, text, skip=skip, user_id=handler.user_id
        )
    except api_client.APIClientError as exc:
        logger.warning("Не удалось обработать ответ в ИИ-интервью: %s", exc)
        raise HttpError(503, api_client.PUBLIC_UNAVAILABLE_MESSAGE) from exc
    handler.send_json(result)
