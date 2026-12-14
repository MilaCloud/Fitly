"""Пути и лимиты приложения. Все настройки окружения читаются только здесь."""
import os

from . import env as _env  # noqa: F401  сначала .env, потом настройки

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(PROJECT_ROOT, "static")

DEFAULT_DATABASE_FILE = os.environ.get(
    "FITLY_DB_PATH", os.path.join(PROJECT_ROOT, "instance", "fitly.sqlite3")
)
LEGACY_TRACKER_FILE = os.path.join(PROJECT_ROOT, "data", "tracker_jobs.json")

HOST = os.environ.get("FITLY_HOST", "127.0.0.1")
PORT = int(os.environ.get("FITLY_PORT", "8000"))

# Логирование: DEBUG, INFO, WARNING, ERROR. Запросы к серверу пишутся на уровне INFO.
LOG_LEVEL = os.environ.get("FITLY_LOG_LEVEL", "INFO").strip().upper() or "INFO"

# Доступ к HH включается только после согласования сценария (docs/hh-import.md).
HH_ACCESS_TOKEN = os.environ.get("FITLY_HH_ACCESS_TOKEN", "").strip()
HH_USER_AGENT = os.environ.get("FITLY_HH_USER_AGENT", "").strip()

# Лимиты входных данных.
MAX_PDF_SIZE = 10 * 1024 * 1024
MAX_MULTIPART_SIZE = 2 * MAX_PDF_SIZE + 128 * 1024
MAX_PDF_PAGES = 80
MAX_JSON_BODY = 1_000_000
MAX_PATCH_BODY = 1_000_000  # два текста по 200 000 символов кириллицы (2 байта на символ) + служебные поля
MAX_JOB_TEXT_LENGTH = 200_000  # символов в описании вакансии или резюме карточки
MIN_TEXT_LENGTH = 80        # минимальная длина резюме и вакансии


def _env_flag(name, default):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# Только администратор может разрешить локальный резерв, не клиент запроса.
ALLOW_LOCAL_FALLBACK = _env_flag("FITLY_ALLOW_LOCAL_FALLBACK", False)

# Авторизация.
SESSION_COOKIE = "fitly_session"
SESSION_TTL_DAYS = int(os.environ.get("FITLY_SESSION_TTL_DAYS", "30"))
# Включите на сервере с HTTPS: cookie не будет уходить по незащищённому HTTP.
COOKIE_SECURE = _env_flag("FITLY_COOKIE_SECURE", False)
# Закройте регистрацию, если сервис только для своих.
ALLOW_REGISTRATION = _env_flag("FITLY_ALLOW_REGISTRATION", True)
MAX_AUTH_BODY = 10_000


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Сервер: таймаут сокета и предел одновременных запросов (защита от slowloris).
SOCKET_TIMEOUT = _env_int("FITLY_SOCKET_TIMEOUT", 30)
MAX_CONCURRENT_REQUESTS = _env_int("FITLY_MAX_CONCURRENT", 32)
# Сервер стоит за своим прокси (nginx/Caddy): тогда IP клиента берётся из X-Forwarded-For.
# Включайте, только если порт сервера закрыт снаружи, иначе заголовок можно подделать.
TRUST_PROXY = _env_flag("FITLY_TRUST_PROXY", False)

# Ограничения частоты запросов: (запросов, окно в секундах) на пользователя или IP.
RATE_LIMITS = {
    "register": (5, 60 * 60),       # регистраций с одного IP в час
    "hh_import": (30, 60 * 60),     # импортов на пользователя в час
    "analyze": (30, 60 * 60),       # анализов на пользователя в час
    "interview": (60, 60 * 60),     # стартов и ответов тренажёра в час
    "letter": (30, 60 * 60),        # писем в час
}
# Тесты сами создают ограничители, поэтому глобальные лимиты им мешают.
if _env_flag("FITLY_DISABLE_RATE_LIMITS", False):
    RATE_LIMITS = {}
# Сколько данных может накопить один пользователь.
MAX_JOBS_PER_USER = _env_int("FITLY_MAX_JOBS_PER_USER", 500)
MAX_ANALYSES_PER_USER = _env_int("FITLY_MAX_ANALYSES_PER_USER", 1000)
MAX_INTERVIEW_SESSIONS_PER_USER = 5   # незавершённых и свежих тренировок в памяти
MAX_JOB_FIELD_LENGTH = 160
# Разбор документа: не дольше стольких секунд и не больше стольких символов текста.
PDF_PARSE_TIMEOUT = _env_int("FITLY_PDF_PARSE_TIMEOUT", 20)
MAX_DOCX_XML_SIZE = 20 * 1024 * 1024
