"""Таблица маршрутов API. Новый эндпоинт = одна строка здесь + функция в api/.

По умолчанию каждый маршрут требует входа. Публичные перечислены в PUBLIC:
забыть защитить новый эндпоинт нельзя, можно только явно открыть.
"""
import re

from .api import analysis, auth, hh, interview, letter, system, tracker

HEX_ID = r"([a-fA-F0-9]{32})"

ROUTES = {
    "GET": [
        (r"/api/status", system.get_status),
        (r"/healthz", system.healthz),
        (r"/api/auth/me", auth.me),
        (r"/api/history", system.get_history),
        (r"/api/dashboard", system.get_dashboard),
        (r"/api/tracker/jobs", tracker.list_jobs),
        (r"/api/tracker/jobs/%s/requirements" % HEX_ID, tracker.get_job_requirements),
        (r"/api/tracker/jobs/%s/documents/(resume|vacancy)" % HEX_ID, tracker.download_document),
        (r"/api/interview/session/%s" % HEX_ID, interview.get_session),
    ],
    "POST": [
        (r"/api/auth/register", auth.register),
        (r"/api/auth/login", auth.login),
        (r"/api/auth/logout", auth.logout),
        (r"/api/auth/password", auth.change_password),
        (r"/api/auth/delete", auth.delete_account),
        (r"/api/hh/vacancy", hh.import_vacancy),
        (r"/api/analyze", analysis.analyze),
        (r"/api/tracker/jobs", tracker.create_job),
        (r"/api/tracker/jobs/%s/documents" % HEX_ID, tracker.upload_documents),
        (r"/api/interview/start", interview.start),
        (r"/api/interview/answer", interview.answer),
        (r"/api/letter", letter.create),
    ],
    "PATCH": [
        (r"/api/tracker/jobs/%s" % HEX_ID, tracker.update_job),
    ],
    "DELETE": [
        (r"/api/tracker/jobs/%s" % HEX_ID, tracker.delete_job),
    ],
}

# Эндпоинты, доступные без входа.
PUBLIC = {system.get_status, system.healthz, auth.register, auth.login, auth.logout}

# HTML-страницы продукта: без входа сервер перенаправляет на /login.html.
# Главная (index.html) и описание проекта (project.html) остаются открытыми.
PROTECTED_PAGES = {
    "/analysis.html", "/letter.html", "/interview.html", "/tracker.html", "/dashboard.html",
}

_COMPILED = {
    method: [(re.compile(pattern), endpoint) for pattern, endpoint in routes]
    for method, routes in ROUTES.items()
}


def resolve(method, path):
    """Возвращает (функция, аргументы из URL) или None."""
    for pattern, endpoint in _COMPILED.get(method, []):
        match = pattern.fullmatch(path)
        if match:
            return endpoint, match.groups()
    return None


def is_public(endpoint):
    return endpoint in PUBLIC
