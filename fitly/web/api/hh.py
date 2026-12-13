"""Импорт одной вакансии без запуска анализа и без записи в базу."""
import gzip
import io
import json
import re
import zlib
from http.client import HTTPException, HTTPSConnection

from ... import config
from ...hh import vacancy_fields, vacancy_id
from ..request import HttpError


_MAX_RESPONSE = 2 * 1024 * 1024
_INVALID = "HH.ru не вернул полные данные вакансии. Вставьте описание вручную."


def _read_response(response, expected_id: str) -> dict:
    if response.status in (401, 403):
        # 401 у приложения означает истечение местной сессии, а не отказ HH.
        raise HttpError(403, "HH.ru не разрешил просмотр вакансии. Вставьте описание вручную.")
    if response.status == 404:
        raise HttpError(404, "Вакансия не найдена или недоступна для просмотра. Проверьте ссылку.")
    if response.status == 429:
        delay = (response.getheader("Retry-After") or "").strip()
        if re.fullmatch(r"[0-9]{1,9}", delay):
            raise HttpError(429, f"Лимит запросов HH.ru исчерпан. Повторите через {int(delay)} с.", retry_after=int(delay))
        raise HttpError(429, "Лимит запросов HH.ru исчерпан. Повторите позже.")
    if response.status != 200:
        raise HttpError(502, "Не удалось получить вакансию от HH.ru. Попробуйте позже.")
    if response.headers.get_content_type() != "application/json":
        raise HttpError(502, _INVALID)
    raw = response.read(_MAX_RESPONSE + 1)
    if len(raw) > _MAX_RESPONSE:
        raise HttpError(502, _INVALID)
    if (response.getheader("Content-Encoding") or "").lower() == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(_MAX_RESPONSE + 1)
        if len(raw) > _MAX_RESPONSE:
            raise HttpError(502, _INVALID)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("id") != expected_id:
        raise HttpError(502, _INVALID)
    if data.get("archived"):
        raise HttpError(410, "Вакансия находится в архиве HH.ru.")
    return vacancy_fields(data)


def _fetch(identifier: str) -> dict:
    token, agent = config.HH_ACCESS_TOKEN, config.HH_USER_AGENT
    if not (token and agent and token.isascii() and agent.isascii() and token.isprintable() and agent.isprintable()):
        raise HttpError(503, "Импорт с HH.ru не настроен. Вставьте текст вручную или загрузите файл.")
    # HTTP-клиент не следует перенаправлениям. Адрес и набор заголовков фиксированы.
    connection = HTTPSConnection("api.hh.ru", timeout=8)
    try:
        connection.request("GET", "/vacancies/" + identifier, headers={
            "HH-User-Agent": agent, "Authorization": "Bearer " + token, "Accept": "application/json",
        })
        with connection.getresponse() as response:
            return _read_response(response, identifier)
    except TimeoutError as exc:
        raise HttpError(504, "HH.ru не ответил вовремя. Попробуйте позже.") from exc
    except (OSError, HTTPException) as exc:
        raise HttpError(502, "Не удалось связаться с HH.ru. Попробуйте позже.") from exc
    except (ValueError, EOFError, zlib.error, RecursionError, AssertionError) as exc:
        raise HttpError(502, _INVALID) from exc
    finally:
        connection.close()


def import_vacancy(handler):
    data = handler.read_json_object(max_bytes=16384, size_error="Проверьте длину ссылки на вакансию.")
    identifier = vacancy_id(data.get("url"))
    handler.check_rate_limit("hh_import")
    handler.send_json(_fetch(identifier))
