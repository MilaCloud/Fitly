#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite-хранилище для вакансий, анализа резюме и тренировочных интервью."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import config

DEFAULT_DATABASE_FILE = config.DEFAULT_DATABASE_FILE
TRACKER_STATUSES = {"planned", "sent", "interview", "result"}


def _database_file(database_file: Optional[str] = None) -> str:
    return os.path.abspath(database_file or DEFAULT_DATABASE_FILE)


def _connect(database_file: Optional[str] = None) -> sqlite3.Connection:
    path = _database_file(database_file)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


@contextmanager
def _database(database_file: Optional[str] = None):
    connection = _connect(database_file)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# Публичное имя для других модулей (например, fitly.auth).
transaction = _database


def _owner_clause(user_id: Optional[str], column: str = "user_id") -> Tuple[str, tuple]:
    """Условие «запись принадлежит пользователю».

    user_id=None означает служебный доступ без фильтра (миграции, backfill, тесты).
    Веб-слой всегда передаёт id текущего пользователя.
    """
    if user_id is None:
        return "1 = 1", ()
    return "%s = ?" % column, (user_id,)


def _ensure_column(connection: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(%s)" % table).fetchall()}
    if column not in columns:
        connection.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, ddl))


def ping(database_file: Optional[str] = None) -> None:
    """Проверяет, что база открывается и отвечает на запрос."""
    with _database(database_file) as connection:
        connection.execute("SELECT 1").fetchone()


def count_owned(table: str, user_id: Optional[str], database_file: Optional[str] = None) -> int:
    """Сколько записей таблицы принадлежит пользователю (для лимитов на аккаунт)."""
    if table not in {"tracker_jobs", "analyses"} or user_id is None:
        return 0
    with _database(database_file) as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM %s WHERE user_id = ?" % table, (user_id,)
        ).fetchone()[0]


def _validate_job_fields(title: str, company: str) -> Tuple[str, str]:
    title = str(title or "").strip()
    company = str(company or "").strip()
    if not title or not company:
        raise ValueError("Укажите должность и компанию.")
    if len(title) > config.MAX_JOB_FIELD_LENGTH or len(company) > config.MAX_JOB_FIELD_LENGTH:
        raise ValueError("Должность и компания — не длиннее %d символов." % config.MAX_JOB_FIELD_LENGTH)
    return title, company


def initialize(database_file: Optional[str] = None) -> None:
    """Создаёт каталог, таблицы и индексы. Можно вызывать повторно."""
    with _database(database_file) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tracker_jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('planned', 'sent', 'interview', 'result')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                user_id TEXT,
                vacancy_text TEXT NOT NULL DEFAULT '',
                resume_text TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_tracker_jobs_status_created
                ON tracker_jobs(status, created_at DESC);

            CREATE TABLE IF NOT EXISTS analyses (
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                resume_text TEXT NOT NULL,
                vacancy_text TEXT NOT NULL,
                result_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_analyses_created
                ON analyses(created_at DESC);

            CREATE TABLE IF NOT EXISTS interview_sessions (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_interview_sessions_created
                ON interview_sessions(created_at DESC);
            """
        )
        # Миграция для привязки анализа резюме к карточке конкретной вакансии.
        analysis_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(analyses)").fetchall()
        }
        if "tracker_job_id" not in analysis_columns:
            connection.execute("ALTER TABLE analyses ADD COLUMN tracker_job_id TEXT")
        # В старых базах карточки вакансий создавались без поля исходного текста.
        _ensure_column(connection, "tracker_jobs", "vacancy_text", "TEXT NOT NULL DEFAULT ''")
        # Текст резюме раньше жил только в таблице анализов, у карточки его не было.
        _ensure_column(connection, "tracker_jobs", "resume_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "tracker_jobs", "vacancy_text_cleared", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "tracker_jobs", "resume_text_cleared", "INTEGER NOT NULL DEFAULT 0")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_analyses_tracker_job ON analyses(tracker_job_id, created_at DESC)"
        )
        # PDF-вложения сохраняются непосредственно в SQLite: резервная копия
        # одной базы включает карточки и прикреплённые документы.
        connection.execute(
            """CREATE TABLE IF NOT EXISTS tracker_job_documents (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES tracker_jobs(id) ON DELETE CASCADE,
                document_type TEXT NOT NULL CHECK (document_type IN ('resume', 'vacancy')),
                file_name TEXT NOT NULL,
                mime_type TEXT NOT NULL DEFAULT 'application/pdf',
                file_size INTEGER NOT NULL,
                file_data BLOB NOT NULL,
                extracted_text TEXT NOT NULL DEFAULT '',
                uploaded_at TEXT NOT NULL,
                UNIQUE(job_id, document_type)
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracker_job_documents_job ON tracker_job_documents(job_id)"
        )
        # Владелец записей. У данных, созданных до авторизации, user_id = NULL:
        # их забирает первый зарегистрированный пользователь (см. fitly/auth/storage.py).
        for table in ("tracker_jobs", "analyses", "interview_sessions"):
            _ensure_column(connection, table, "user_id", "TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_%s_user ON %s(user_id)" % (table, table)
            )


def import_legacy_tracker(json_file: str, database_file: Optional[str] = None) -> int:
    """Однократно переносит существующий JSON-трекер в SQL, не удаляя оригинал."""
    if not os.path.isfile(json_file):
        return 0

    try:
        with open(json_file, "rb") as source:
            raw_data = source.read()
        try:
            legacy_text = raw_data.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Старые версии могли сохранить JSON в системной кодировке Windows.
            # Сначала пробуем кириллическую Windows-1251, затем западную Windows-1252.
            try:
                legacy_text = raw_data.decode("cp1251")
            except UnicodeDecodeError:
                legacy_text = raw_data.decode("cp1252", errors="replace")
        jobs = json.loads(legacy_text)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Не удалось импортировать старые вакансии из JSON. Проверьте файл data/tracker_jobs.json.") from exc

    if not isinstance(jobs, list):
        raise RuntimeError("Файл старых вакансий должен содержать список записей.")

    imported = 0
    with _database(database_file) as connection:
        marker = connection.execute(
            "SELECT value FROM app_meta WHERE key = 'tracker_json_imported'"
        ).fetchone()
        if marker:
            return 0

        for job in jobs:
            if not isinstance(job, dict):
                continue
            status = str(job.get("status", "planned"))
            if status not in TRACKER_STATUSES:
                status = "planned"
            job_id = str(job.get("id") or uuid.uuid4().hex)
            title = str(job.get("title", "")).strip()[:160]
            company = str(job.get("company", "")).strip()[:160]
            if not title or not company:
                continue
            now = datetime.now(timezone.utc).isoformat()
            created_at = str(job.get("created_at") or now)
            updated_at = str(job.get("updated_at") or created_at)
            cursor = connection.execute(
                """INSERT OR IGNORE INTO tracker_jobs
                   (id, title, company, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (job_id, title, company, status, created_at, updated_at),
            )
            imported += cursor.rowcount

        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES('tracker_json_imported', ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
    return imported


_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TEXT_FIELD_LABELS = {"vacancy_text": "Описание вакансии", "resume_text": "Текст резюме"}


def clean_job_text(value: Any, field: str = "vacancy_text") -> str:
    """Приводит текст вакансии или резюме к виду для хранения без потери содержимого.

    Сохраняются кириллица, абзацы, отступы и маркеры списков. Меняются только переводы строк
    (CRLF/CR -> LF) и управляющие символы, которые SQLite и JSON не должны получать.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("%s должно быть строкой." % TEXT_FIELD_LABELS.get(field, "Поле"))
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\ufeff", "")
    return _CONTROL_CHARS.sub("", text).strip()


def _checked_job_text(value: Any, field: str) -> str:
    text = clean_job_text(value, field)
    if len(text) > config.MAX_JOB_TEXT_LENGTH:
        raise ValueError("%s не должно быть длиннее %d символов." % (
            TEXT_FIELD_LABELS.get(field, "Текст"), config.MAX_JOB_TEXT_LENGTH))
    return text


def _merge_job_text(current: Optional[str], value: Any, field: str, clear: bool) -> str:
    """Новое значение текстового поля при редактировании карточки.

    None (поле не передано) и пустая строка не стирают сохранённый текст: пустое значение
    приходит от устаревшей формы или от пустого источника. Очистить поле можно только явно (clear=True).
    """
    current = current or ""
    if value is None:
        return current
    text = value if value == current else _checked_job_text(value, field)
    if not text:
        return "" if clear else current
    return text


_JOB_SELECT = """SELECT j.id, j.title, j.company, j.status, j.created_at, j.updated_at, j.user_id,
                      COALESCE(NULLIF(j.vacancy_text, ''),
                          CASE WHEN j.vacancy_text_cleared = 0 THEN COALESCE((SELECT a.vacancy_text FROM analyses a
                           WHERE a.tracker_job_id = j.id AND a.vacancy_text <> ''
                           ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1),
                           (SELECT d.extracted_text FROM tracker_job_documents d
                           WHERE d.job_id = j.id AND d.document_type = 'vacancy'
                           AND d.extracted_text <> '' LIMIT 1)) END, '') AS vacancy_text,
                      COALESCE(NULLIF(j.resume_text, ''),
                          CASE WHEN j.resume_text_cleared = 0 THEN COALESCE((SELECT a.resume_text FROM analyses a
                           WHERE a.tracker_job_id = j.id AND a.resume_text <> ''
                           ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1),
                           (SELECT d.extracted_text FROM tracker_job_documents d
                           WHERE d.job_id = j.id AND d.document_type = 'resume'
                           AND d.extracted_text <> '' LIMIT 1)) END, '') AS resume_text,
                      EXISTS(SELECT 1 FROM analyses a WHERE a.tracker_job_id = j.id) AS has_analysis,
                      EXISTS(SELECT 1 FROM tracker_job_documents d WHERE d.job_id = j.id AND d.document_type = 'resume') AS has_resume_pdf,
                      EXISTS(SELECT 1 FROM tracker_job_documents d WHERE d.job_id = j.id AND d.document_type = 'vacancy') AS has_vacancy_pdf
               FROM tracker_jobs j"""


def _job_from_row(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    job = dict(row)
    job["has_analysis"] = bool(job.get("has_analysis"))
    for key in ("has_resume_pdf", "has_vacancy_pdf"):
        job[key] = bool(job.get(key))
    job["vacancy_text"] = job.get("vacancy_text") or ""
    job["resume_text"] = job.get("resume_text") or ""
    return job


def backfill_job_texts(database_file: Optional[str] = None) -> int:
    """Однократно переносит тексты из последнего связанного анализа в пустые поля карточки.

    Карточки, созданные до появления resume_text (и до vacancy_text), показывали пустые поля,
    хотя исходные тексты лежат в analyses. Пустые поля заполняются, непустые не трогаются.
    Отметка в app_meta не даёт повторно «оживлять» текст, который пользователь стёр сам.
    """
    key = "tracker_job_texts_backfilled"
    changed = 0
    with _database(database_file) as connection:
        if connection.execute("SELECT 1 FROM app_meta WHERE key = ?", (key,)).fetchone():
            return 0
        for column in ("resume_text", "vacancy_text"):
            cursor = connection.execute(
                """UPDATE tracker_jobs SET %(c)s = (
                       SELECT a.%(c)s FROM analyses a WHERE a.tracker_job_id = tracker_jobs.id
                       ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1)
                   WHERE %(c)s = '' AND EXISTS (
                       SELECT 1 FROM analyses a WHERE a.tracker_job_id = tracker_jobs.id
                       AND a.%(c)s <> '')""" % {"c": column}
            )
            changed += max(cursor.rowcount, 0)
        connection.execute(
            "INSERT INTO app_meta(key, value) VALUES(?, ?)", (key, datetime.now(timezone.utc).isoformat())
        )
    return changed


def list_jobs(database_file: Optional[str] = None, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = _owner_clause(user_id, "j.user_id")
    with _database(database_file) as connection:
        rows = connection.execute(
            _JOB_SELECT + " WHERE %s ORDER BY j.created_at DESC, j.rowid DESC" % where, params,
        ).fetchall()
    return [_job_from_row(row) for row in rows]


def add_job(title: str, company: str, status: str, database_file: Optional[str] = None,
            user_id: Optional[str] = None, vacancy_text: str = "", resume_text: str = "") -> Dict[str, Any]:
    title, company = _validate_job_fields(title, company)
    if status not in TRACKER_STATUSES:
        raise ValueError("Выбрана неизвестная категория вакансии.")
    vacancy_text = _checked_job_text(vacancy_text, "vacancy_text")
    resume_text = _checked_job_text(resume_text, "resume_text")

    now = datetime.now(timezone.utc).isoformat()
    job = {
        "id": uuid.uuid4().hex,
        "title": title[:160],
        "company": company[:160],
        "status": status,
        "created_at": now,
        "updated_at": now,
        "user_id": user_id,
        "vacancy_text": vacancy_text,
        "resume_text": resume_text,
    }
    with _database(database_file) as connection:
        connection.execute(
            """INSERT INTO tracker_jobs
               (id, title, company, status, created_at, updated_at, user_id, vacancy_text, resume_text)
               VALUES (:id, :title, :company, :status, :created_at, :updated_at, :user_id,
                       :vacancy_text, :resume_text)""",
            job,
        )
    return job


def get_job_owner(job_id: str, database_file: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Возвращает (есть ли карточка, id её владельца)."""
    with _database(database_file) as connection:
        row = connection.execute("SELECT user_id FROM tracker_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return False, None
    return True, row["user_id"]


def delete_job(job_id: str, database_file: Optional[str] = None) -> bool:
    """Удаляет карточку вакансии. PDF-документы удаляются каскадом (ON DELETE CASCADE).

    Анализы остаются в истории пользователя. Их tracker_job_id не обнуляется:
    иначе backfill_analysis_job_links при следующем запуске может привязать
    их к другой карточке с тем же названием.
    """
    with _database(database_file) as connection:
        cursor = connection.execute("DELETE FROM tracker_jobs WHERE id = ?", (job_id,))
    return cursor.rowcount > 0


def move_job(job_id: str, status: str, database_file: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if status not in TRACKER_STATUSES:
        raise ValueError("Выбрана неизвестная категория вакансии.")
    updated_at = datetime.now(timezone.utc).isoformat()
    with _database(database_file) as connection:
        cursor = connection.execute(
            "UPDATE tracker_jobs SET status = ?, updated_at = ? WHERE id = ?",
            (status, updated_at, job_id),
        )
        if cursor.rowcount == 0:
            return None
        # Полная карточка (с текстами): фронтенд подменяет ею запись в списке.
        row = connection.execute(_JOB_SELECT + " WHERE j.id = ?", (job_id,)).fetchone()
    return _job_from_row(row)


def update_job(job_id: str, title: str, company: str, status: Optional[str] = None,
               database_file: Optional[str] = None, vacancy_text: Optional[str] = None,
               resume_text: Optional[str] = None, clear_texts: Tuple[str, ...] = ()) -> Optional[Dict[str, Any]]:
    """Редактирует должность, компанию, этап и тексты карточки.

    vacancy_text и resume_text: None или пустая строка оставляют сохранённый текст как есть,
    непустое значение заменяет его. Чтобы стереть поле, укажите его имя в clear_texts.
    """
    title, company = _validate_job_fields(title, company)
    if status is not None and status not in TRACKER_STATUSES:
        raise ValueError("Выбрана неизвестная категория вакансии.")
    unknown = set(clear_texts) - set(TEXT_FIELD_LABELS)
    if unknown:
        raise ValueError("Неизвестное поле для очистки.")

    updated_at = datetime.now(timezone.utc).isoformat()
    with _database(database_file) as connection:
        current = connection.execute(
            "SELECT vacancy_text, resume_text FROM tracker_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if current is None:
            return None
        new_vacancy = _merge_job_text(current["vacancy_text"], vacancy_text, "vacancy_text",
                                      "vacancy_text" in clear_texts)
        new_resume = _merge_job_text(current["resume_text"], resume_text, "resume_text",
                                     "resume_text" in clear_texts)
        connection.execute(
            """UPDATE tracker_jobs SET title = ?, company = ?, status = COALESCE(?, status),
               vacancy_text = ?, resume_text = ?,
               vacancy_text_cleared = CASE WHEN ? THEN 1 WHEN ? THEN 0 ELSE vacancy_text_cleared END,
               resume_text_cleared = CASE WHEN ? THEN 1 WHEN ? THEN 0 ELSE resume_text_cleared END,
               updated_at = ? WHERE id = ?""",
            (title[:160], company[:160], status, new_vacancy, new_resume,
             "vacancy_text" in clear_texts, bool(vacancy_text and str(vacancy_text).strip()),
             "resume_text" in clear_texts, bool(resume_text and str(resume_text).strip()),
             updated_at, job_id),
        )
        row = connection.execute(_JOB_SELECT + " WHERE j.id = ?", (job_id,)).fetchone()
    return _job_from_row(row)


def _prepare_document(document_type: str, file_name: str, file_data: bytes) -> str:
    if document_type not in {"resume", "vacancy"}:
        raise ValueError("Неизвестный тип документа.")
    if not isinstance(file_data, (bytes, bytearray)) or not file_data:
        raise ValueError("PDF-файл пуст.")
    if not bytes(file_data).startswith(b"%PDF-"):
        raise ValueError("Файл не похож на PDF-документ.")
    safe_name = os.path.basename(str(file_name or "document.pdf")).strip()[:240] or "document.pdf"
    if not safe_name.lower().endswith(".pdf"):
        raise ValueError("Разрешены только файлы PDF.")
    return safe_name


def _insert_document(connection: sqlite3.Connection, job_id: str, document_type: str,
                     safe_name: str, file_data: bytes, extracted_text: str) -> Dict[str, Any]:
    connection.execute(
        """INSERT INTO tracker_job_documents
           (id, job_id, document_type, file_name, mime_type, file_size, file_data, extracted_text, uploaded_at)
           VALUES (?, ?, ?, ?, 'application/pdf', ?, ?, ?, ?)
           ON CONFLICT(job_id, document_type) DO UPDATE SET
             id = excluded.id, file_name = excluded.file_name,
             mime_type = excluded.mime_type, file_size = excluded.file_size,
             file_data = excluded.file_data, extracted_text = excluded.extracted_text,
             uploaded_at = excluded.uploaded_at""",
        (uuid.uuid4().hex, job_id, document_type, safe_name, len(file_data), sqlite3.Binary(file_data),
         str(extracted_text or "")[:2_000_000], datetime.now(timezone.utc).isoformat()),
    )
    row = connection.execute(
        """SELECT id, job_id, document_type, file_name, mime_type, file_size, uploaded_at,
                  length(extracted_text) AS extracted_characters
           FROM tracker_job_documents WHERE job_id = ? AND document_type = ?""",
        (job_id, document_type),
    ).fetchone()
    return dict(row) if row else None


def save_job_document(job_id: str, document_type: str, file_name: str, file_data: bytes,
                      extracted_text: str = "", database_file: Optional[str] = None) -> Dict[str, Any]:
    """Создаёт или заменяет PDF-вложение карточки вакансии."""
    safe_name = _prepare_document(document_type, file_name, file_data)
    with _database(database_file) as connection:
        exists = connection.execute("SELECT 1 FROM tracker_jobs WHERE id = ?", (job_id,)).fetchone()
        if not exists:
            return None
        return _insert_document(connection, job_id, document_type, safe_name, file_data, extracted_text)


def get_job_document(job_id: str, document_type: str,
                     database_file: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Возвращает байты вложенного документа только по явному API-запросу."""
    if document_type not in {"resume", "vacancy"}:
        return None
    with _database(database_file) as connection:
        row = connection.execute(
            """SELECT id, job_id, document_type, file_name, mime_type, file_size,
                      file_data, extracted_text, uploaded_at
               FROM tracker_job_documents WHERE job_id = ? AND document_type = ?""",
            (job_id, document_type),
        ).fetchone()
    return dict(row) if row else None


def list_job_documents(job_id: str, database_file: Optional[str] = None) -> List[Dict[str, Any]]:
    """Возвращает метаданные PDF, не включая содержимое файлов."""
    with _database(database_file) as connection:
        rows = connection.execute(
            """SELECT id, job_id, document_type, file_name, mime_type, file_size,
                      uploaded_at, length(extracted_text) AS extracted_characters
               FROM tracker_job_documents WHERE job_id = ? ORDER BY document_type""",
            (job_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_unlinked_analyses(database_file: Optional[str] = None) -> List[Dict[str, str]]:
    """Возвращает старые анализы, которые ещё не связаны с карточкой вакансии."""
    with _database(database_file) as connection:
        rows = connection.execute(
            """SELECT id, vacancy_text, created_at, user_id FROM analyses
               WHERE tracker_job_id IS NULL OR tracker_job_id = ''
               ORDER BY created_at DESC"""
        ).fetchall()
    return [dict(row) for row in rows]


def link_analysis_to_job(analysis_id: str, job_id: str,
                         database_file: Optional[str] = None) -> bool:
    """Связывает результат анализа с карточкой вакансии, созданной для него."""
    with _database(database_file) as connection:
        cursor = connection.execute(
            "UPDATE analyses SET tracker_job_id = ? WHERE id = ?",
            (job_id, analysis_id),
        )
    return cursor.rowcount > 0


def get_job_analysis(job_id: str, database_file: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Возвращает требования из последнего анализа выбранной вакансии."""
    with _database(database_file) as connection:
        row = connection.execute(
            """SELECT j.id AS job_id, j.title, j.company, a.id AS analysis_id,
                      a.created_at AS analyzed_at,
                      COALESCE(NULLIF(a.resume_text, ''), j.resume_text) AS resume_text,
                      COALESCE(NULLIF(a.vacancy_text, ''), j.vacancy_text) AS vacancy_text,
                      a.result_json
               FROM tracker_jobs j
               LEFT JOIN analyses a ON a.id = (
                   SELECT a2.id FROM analyses a2
                   WHERE a2.tracker_job_id = j.id
                   ORDER BY a2.created_at DESC LIMIT 1
               )
               WHERE j.id = ?""",
            (job_id,),
        ).fetchone()
    if not row:
        return None
    if not row["analysis_id"]:
        return {
            "job": {"id": row["job_id"], "title": row["title"], "company": row["company"]},
            "analysis_id": None,
            "analyzed_at": None,
            "resume_text": row["resume_text"] or "",
            "vacancy_text": row["vacancy_text"] or "",
            "vacancy": row["vacancy_text"] or "",
            "requirements": [],
        }
    try:
        result = json.loads(row["result_json"])
    except (TypeError, json.JSONDecodeError):
        result = {}
    requirements = result.get("requirements", []) if isinstance(result, dict) else []
    if not isinstance(requirements, list):
        requirements = []
    return {
        "job": {"id": row["job_id"], "title": row["title"], "company": row["company"]},
        "analysis_id": row["analysis_id"],
        "analyzed_at": row["analyzed_at"],
        "resume_text": row["resume_text"] or "",
        "vacancy_text": row["vacancy_text"] or "",
        "vacancy": row["vacancy_text"] or "",
        "requirements": requirements,
    }


def save_analysis(resume: str, vacancy: str, result: Dict[str, Any],
                  database_file: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, str]:
    analysis_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()
    result_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    with _database(database_file) as connection:
        connection.execute(
            """INSERT INTO analyses
               (id, created_at, resume_text, vacancy_text, result_json, user_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (analysis_id, created_at, str(resume), str(vacancy), result_json, user_id),
        )
    return {"id": analysis_id, "created_at": created_at}


def save_analysis_with_job(resume: str, vacancy: str, result: Dict[str, Any],
                           title: str, company: str, status: str = "planned",
                           database_file: Optional[str] = None,
                           user_id: Optional[str] = None,
                           documents: Optional[Dict[str, Dict[str, Any]]] = None,
                           ) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """Атомарно сохраняет анализ, карточку вакансии и её PDF.

    documents: {"resume"|"vacancy": {"file_name", "file_data", "extracted_text"}}.
    Если PDF не сохранится, не сохранятся и анализ с карточкой.
    """
    title = str(title or "").strip()[:config.MAX_JOB_FIELD_LENGTH]
    company = str(company or "").strip()[:config.MAX_JOB_FIELD_LENGTH]
    if not title or not company:
        raise ValueError("Укажите должность и компанию.")
    prepared = {
        kind: (_prepare_document(kind, item["file_name"], item["file_data"]), item)
        for kind, item in (documents or {}).items()
    }
    if status not in TRACKER_STATUSES:
        raise ValueError("Выбрана неизвестная категория вакансии.")

    analysis_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()
    result_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    job = {
        "id": job_id,
        "title": title[:160],
        "company": company[:160],
        "status": status,
        "created_at": created_at,
        "updated_at": created_at,
        "user_id": user_id,
        "vacancy_text": str(vacancy),
        "resume_text": str(resume),
    }

    with _database(database_file) as connection:
        connection.execute(
            """INSERT INTO tracker_jobs
               (id, title, company, status, created_at, updated_at, user_id, vacancy_text, resume_text)
               VALUES (:id, :title, :company, :status, :created_at, :updated_at, :user_id,
                       :vacancy_text, :resume_text)""",
            job,
        )
        connection.execute(
            """INSERT INTO analyses
               (id, created_at, resume_text, vacancy_text, result_json, tracker_job_id, user_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (analysis_id, created_at, str(resume), str(vacancy), result_json, job_id, user_id),
        )
        for kind, (safe_name, item) in prepared.items():
            _insert_document(connection, job_id, kind, safe_name, item["file_data"],
                             item.get("extracted_text", ""))

    return {"id": analysis_id, "created_at": created_at}, job


def save_interview_session(session_id: str, session: Dict[str, Any],
                           database_file: Optional[str] = None) -> None:
    created_at = float(session.get("created_at", 0))
    updated_at = datetime.now(timezone.utc).timestamp()
    payload = json.dumps(session, ensure_ascii=False, separators=(",", ":"))
    with _database(database_file) as connection:
        connection.execute(
            """INSERT INTO interview_sessions
               (id, created_at, updated_at, finished, payload_json, user_id)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 updated_at = excluded.updated_at,
                 finished = excluded.finished,
                 payload_json = excluded.payload_json""",
            (session_id, created_at, updated_at, int(bool(session.get("finished"))), payload,
             session.get("user_id")),
        )


def load_interview_sessions(cutoff_timestamp: float,
                            database_file: Optional[str] = None) -> List[Tuple[str, Dict[str, Any]]]:
    with _database(database_file) as connection:
        rows = connection.execute(
            """SELECT id, payload_json, user_id FROM interview_sessions
               WHERE created_at >= ? ORDER BY created_at DESC""",
            (float(cutoff_timestamp),),
        ).fetchall()
    sessions: List[Tuple[str, Dict[str, Any]]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            # Владелец берётся из колонки: у старых сессий он появляется после первой регистрации.
            payload["user_id"] = row["user_id"]
            sessions.append((str(row["id"]), payload))
    return sessions


def list_history(limit: int = 25, database_file: Optional[str] = None,
                 user_id: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    limit = max(1, min(int(limit), 100))
    where, params = _owner_clause(user_id)
    with _database(database_file) as connection:
        analysis_rows = connection.execute(
            """SELECT id, created_at, result_json FROM analyses
               WHERE %s ORDER BY created_at DESC LIMIT ?""" % where,
            params + (limit,),
        ).fetchall()
        interview_rows = connection.execute(
            """SELECT id, created_at, finished, payload_json FROM interview_sessions
               WHERE %s ORDER BY created_at DESC LIMIT ?""" % where,
            params + (limit,),
        ).fetchall()

    analyses: List[Dict[str, Any]] = []
    for row in analysis_rows:
        try:
            result = json.loads(row["result_json"])
        except (TypeError, json.JSONDecodeError):
            result = {}
        analyses.append({
            "id": row["id"],
            "created_at": row["created_at"],
            "score": result.get("score"),
            "summary": result.get("summary", {}),
        })

    interviews: List[Dict[str, Any]] = []
    for row in interview_rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            payload = {}
        interviews.append({
            "id": row["id"],
            "created_at": datetime.fromtimestamp(float(row["created_at"]), timezone.utc).isoformat(),
            "finished": bool(row["finished"]),
            "result": payload.get("result"),
            "answered_questions": len(payload.get("answers", [])) if isinstance(payload.get("answers"), list) else 0,
        })
    return {"analyses": analyses, "interviews": interviews}


ACTIVE_TRACKER_STATUSES = ("planned", "sent", "interview")


def _parse_json(value: Any) -> Dict[str, Any]:
    try:
        data = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _timestamp_to_iso(value: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def dashboard_summary(database_file: Optional[str] = None, user_id: Optional[str] = None,
                      activity_limit: int = 6) -> Dict[str, Any]:
    """Показатели личного кабинета, посчитанные только по данным пользователя."""
    activity_limit = max(1, min(int(activity_limit), 20))
    analyses_where, analyses_params = _owner_clause(user_id, "a.user_id")
    owner_where, owner_params = _owner_clause(user_id)
    jobs_where, jobs_params = _owner_clause(user_id, "j.user_id")

    with _database(database_file) as connection:
        analysis_rows = connection.execute(
            """SELECT a.id, a.created_at, a.result_json, j.title AS job_title, j.company AS job_company
               FROM analyses a LEFT JOIN tracker_jobs j ON j.id = a.tracker_job_id
               WHERE %s ORDER BY a.created_at DESC, a.rowid DESC""" % analyses_where,
            analyses_params,
        ).fetchall()
        status_rows = connection.execute(
            "SELECT status, COUNT(*) AS total FROM tracker_jobs WHERE %s GROUP BY status" % owner_where,
            owner_params,
        ).fetchall()
        job_rows = connection.execute(
            """SELECT j.id, j.title, j.company, j.status, j.created_at, j.updated_at
               FROM tracker_jobs j WHERE %s ORDER BY j.updated_at DESC, j.rowid DESC""" % jobs_where,
            jobs_params,
        ).fetchall()
        interview_rows = connection.execute(
            """SELECT id, created_at, updated_at, finished, payload_json FROM interview_sessions
               WHERE %s ORDER BY updated_at DESC LIMIT ?""" % owner_where,
            owner_params + (activity_limit,),
        ).fetchall()
        finished_interviews = connection.execute(
            "SELECT COUNT(*) FROM interview_sessions WHERE finished = 1 AND %s" % owner_where,
            owner_params,
        ).fetchone()[0]

    scores: List[float] = []
    activity: List[Dict[str, Any]] = []
    latest_recommendation = None
    for index, row in enumerate(analysis_rows):
        result = _parse_json(row["result_json"])
        score = result.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            scores.append(float(score))
        else:
            score = None
        if index == 0:
            recommendations = result.get("recommendations")
            if isinstance(recommendations, list) and recommendations and isinstance(recommendations[0], dict):
                latest_recommendation = recommendations[0]
        if index < activity_limit:
            activity.append({
                "type": "analysis",
                "at": row["created_at"],
                "score": score,
                "title": row["job_title"],
                "company": row["job_company"],
            })

    jobs_by_status = {status: 0 for status in TRACKER_STATUSES}
    for row in status_rows:
        jobs_by_status[row["status"]] = int(row["total"])

    for row in job_rows[:activity_limit]:
        moved = row["updated_at"] != row["created_at"]
        activity.append({
            "type": "job_updated" if moved else "job_created",
            "at": row["updated_at"] if moved else row["created_at"],
            "title": row["title"],
            "company": row["company"],
            "status": row["status"],
        })

    for row in interview_rows:
        payload = _parse_json(row["payload_json"])
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        answers = payload.get("answers") if isinstance(payload.get("answers"), list) else []
        finished = bool(row["finished"])
        activity.append({
            "type": "interview_finished" if finished else "interview_started",
            "at": _timestamp_to_iso(row["updated_at"] if finished else row["created_at"]),
            "score": result.get("score") if finished else None,
            "rating": result.get("rating") if finished else None,
            "answered_questions": len(answers),
        })

    activity = [item for item in activity if item.get("at")]
    activity.sort(key=lambda item: item["at"], reverse=True)
    activity = activity[:activity_limit]

    # Следующие действия строятся только из фактов аккаунта, без выдуманных дат и задач.
    actions: List[Dict[str, Any]] = []
    interview_jobs = [row for row in job_rows if row["status"] == "interview"]
    if not analysis_rows:
        actions.append({"kind": "first_analysis"})
    if interview_jobs:
        actions.append({
            "kind": "prepare_interview",
            "title": interview_jobs[0]["title"],
            "company": interview_jobs[0]["company"],
            "count": len(interview_jobs),
        })
    if jobs_by_status["planned"]:
        actions.append({"kind": "send_planned", "count": jobs_by_status["planned"]})
    if latest_recommendation:
        actions.append({
            "kind": "improve_resume",
            "title": str(latest_recommendation.get("title", ""))[:200],
            "text": str(latest_recommendation.get("text", ""))[:400],
        })
    if analysis_rows and not finished_interviews and not interview_jobs:
        actions.append({"kind": "first_interview"})
    if not job_rows:
        actions.append({"kind": "add_job"})

    return {
        "stats": {
            "analyses": len(analysis_rows),
            "active_jobs": sum(jobs_by_status[status] for status in ACTIVE_TRACKER_STATUSES),
            "average_score": round(sum(scores) / len(scores)) if scores else None,
            "finished_interviews": int(finished_interviews),
            "jobs_by_status": jobs_by_status,
        },
        "activity": activity,
        "next_actions": actions[:3],
    }


class SQLiteStorage:
    """Адаптер SQLite для InterviewSessionManager."""

    def __init__(self, database_file: Optional[str] = None):
        self.database_file = _database_file(database_file)

    def save_interview_session(self, session_id: str, session: Dict[str, Any]) -> None:
        save_interview_session(session_id, session, self.database_file)

    def load_interview_sessions(self, cutoff_timestamp: float) -> List[Tuple[str, Dict[str, Any]]]:
        return load_interview_sessions(cutoff_timestamp, self.database_file)
