"""Точка входа анализа. Анализ выполняется только языковой моделью."""
from .. import api_client
from .ai import analyze_with_ai


def analyze(resume, vacancy):
    api_client.require_configured()
    result = analyze_with_ai(str(resume or "").strip(), str(vacancy or "").strip())
    if result.get("error"):
        raise api_client.APIClientError("AI analysis returned no usable result")
    return result
