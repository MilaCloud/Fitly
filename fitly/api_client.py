#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Серверный клиент rout.my Responses API с повтором временных ошибок."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Корень проекта (папка над пакетом fitly): там лежат .env и instance/.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class APIClientError(RuntimeError):
    """Ошибка конфигурации или вызова языковой модели."""


PUBLIC_UNAVAILABLE_MESSAGE = "Сейчас у нас временные неполадки. Попробуйте ещё раз позже."


# .env теперь читается в fitly/env.py до любых настроек (импорт ниже).
from .env import load_dotenv as _load_dotenv  # noqa: E402,F401


def is_configured() -> bool:
    return bool(os.environ.get("ROUTMY_API_KEY", "").strip())


def require_configured() -> None:
    """Запрещает выполнять AI-функции в локальном режиме без нейросети."""
    if not is_configured():
        raise APIClientError("AI service is not configured")


def model_name() -> str:
    return os.environ.get("ROUTMY_MODEL", "qwen/qwen3.7-max").strip() or "qwen/qwen3.7-max"


def _extract_output_text(response: Dict[str, Any]) -> str:
    direct = response.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    chunks = []
    for item in response.get("output", []) or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = content.get("text")
                if isinstance(text, str) and text:
                    chunks.append(text)
    return "\n".join(chunks).strip()


def _error_details(exc: HTTPError) -> str:
    try:
        data = json.loads(exc.read().decode("utf-8"))
        error = data.get("error", {})
        if isinstance(error, dict):
            return str(error.get("message", ""))[:350]
        return str(error)[:350]
    except Exception:
        return ""


def _retry_delay(exc: HTTPError, attempt: int) -> float:
    """Уважает Retry-After; иначе использует короткую экспоненциальную паузу."""
    header = exc.headers.get("Retry-After") if exc.headers else None
    if header:
        try:
            return max(0.5, min(float(header), 12.0))
        except (TypeError, ValueError):
            pass
    return (1.5, 4.0)[min(attempt, 1)]


def _post_for_model(endpoint: str, headers: Dict[str, str], body: Dict[str, Any], timeout: int,
                    model: str) -> Tuple[Dict[str, Any], str]:
    request_body = dict(body)
    request_body["model"] = model
    encoded = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
    last_error: Optional[HTTPError] = None

    # 503/502/504 — временные ошибки маршрута/провайдера. Делаем до 3 попыток.
    for attempt in range(3):
        request = Request(endpoint, data=encoded, headers=headers, method="POST")
        try:
            with urlopen(request, timeout=timeout) as result:
                raw = result.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise APIClientError("API вернул некорректный JSON-ответ.") from exc
            if not isinstance(parsed, dict):
                raise APIClientError("API вернул ответ в неожиданном формате.")
            return parsed, model
        except HTTPError as exc:
            details = _error_details(exc)
            if exc.code in (401, 403):
                raise APIClientError("API отклонил ключ или у ключа нет доступа. Проверьте ROUTMY_API_KEY.") from exc
            if exc.code == 429:
                raise APIClientError("Превышен лимит запросов или средств API. Проверьте лимиты аккаунта rout.my.") from exc
            if exc.code not in (502, 503, 504):
                raise APIClientError("Ошибка языковой модели (HTTP %s). %s" % (exc.code, details)) from exc
            last_error = exc
            if attempt < 2:
                time.sleep(_retry_delay(exc, attempt))
        except (URLError, TimeoutError, OSError) as exc:
            raise APIClientError("Не удалось связаться с rout.my. Проверьте интернет и ROUTMY_BASE_URL.") from exc

    assert last_error is not None
    raise last_error


def complete_json(instructions: str, payload: Dict[str, Any], *, max_output_tokens: int = 3000,
                  timeout: int | None = None) -> Dict[str, Any]:
    """Вызывает Responses API; повторяет 5xx и опционально использует заданную резервную модель."""
    api_key = os.environ.get("ROUTMY_API_KEY", "").strip()
    if not api_key:
        raise APIClientError("Не задан ROUTMY_API_KEY. Добавьте API-ключ rout.my в файл .env.")

    base_url = os.environ.get("ROUTMY_BASE_URL", "https://api.rout.my/v1").strip().rstrip("/")
    if not base_url:
        base_url = "https://api.rout.my/v1"
    endpoint = base_url if base_url.endswith("/responses") else base_url + "/responses"

    try:
        timeout_seconds = int(timeout or os.environ.get("ROUTMY_TIMEOUT", "75"))
    except (TypeError, ValueError):
        timeout_seconds = 75
    timeout_seconds = max(10, min(timeout_seconds, 180))

    body = {
        "model": model_name(),
        "instructions": instructions,
        "input": json.dumps(payload, ensure_ascii=False),
        "text": {"format": {"type": "json_object"}},
        "max_output_tokens": max(256, min(int(max_output_tokens), 12000)),
        "store": False,
    }
    headers = {
        "Authorization": "Bearer " + api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    primary_model = model_name()
    fallback_model = os.environ.get("ROUTMY_FALLBACK_MODEL", "").strip()
    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)

    last_error: Optional[HTTPError] = None
    for index, selected_model in enumerate(models_to_try):
        try:
            response, used_model = _post_for_model(endpoint, headers, body, timeout_seconds, selected_model)
            output_text = _extract_output_text(response)
            if not output_text:
                status = response.get("status", "неизвестен")
                raise APIClientError("Модель не вернула текстовый результат (статус: %s)." % status)
            try:
                parsed = json.loads(output_text)
            except json.JSONDecodeError as exc:
                raise APIClientError("Модель вернула результат, который не удалось разобрать как JSON.") from exc
            if not isinstance(parsed, dict):
                raise APIClientError("Модель вернула JSON не в виде объекта.")
            return parsed
        except HTTPError as exc:
            last_error = exc
            if exc.code not in (502, 503, 504) or index == len(models_to_try) - 1:
                break

    status = last_error.code if last_error else "неизвестен"
    details = _error_details(last_error) if last_error else ""
    if status == 503:
        message = ("rout.my временно не может найти работающего провайдера для модели '%s'. "
                   "Запрос автоматически повторён 3 раза. Проверьте статус rout.my или выберите другую модель."
                   % primary_model)
        if fallback_model and fallback_model != primary_model:
            message += " Резервная модель '%s' также недоступна." % fallback_model
        if details:
            message += " Ответ провайдера: " + details
        raise APIClientError(message) from last_error
    if status in (502, 504):
        message = "Временная ошибка rout.my (HTTP %s) после повторных попыток. Попробуйте позже." % status
        if details:
            message += " " + details
        raise APIClientError(message) from last_error
    raise APIClientError("Не удалось выполнить запрос к rout.my.") from last_error
