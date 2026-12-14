"""Трекер вакансий: карточки, требования и PDF-документы."""
import logging
import re
from urllib.parse import quote

from ... import config, database
from ... import tracker as tracker_service
from ...documents import DocumentError, parse_multipart
from ..request import HttpError

logger = logging.getLogger(__name__)

JOB_NOT_FOUND = "Вакансия не найдена."


def _require_own_job(handler, job_id):
    """404, если карточки нет или она чужая: не раскрываем, что чужая существует."""
    exists, owner = database.get_job_owner(job_id, handler.context.database_file)
    if not exists or owner != handler.user_id:
        raise HttpError(404, JOB_NOT_FOUND)


def list_jobs(handler):
    try:
        jobs = database.list_jobs(handler.context.database_file, handler.user_id)
    except RuntimeError as exc:
        raise HttpError(500, str(exc)) from exc
    handler.send_json({"jobs": jobs})


def create_job(handler):
    data = handler.read_json_object()
    if database.count_owned("tracker_jobs", handler.user_id, handler.context.database_file) >= config.MAX_JOBS_PER_USER:
        raise HttpError(409, "Достигнут предел карточек в трекере (%d). Удалите ненужные вакансии."
                        % config.MAX_JOBS_PER_USER)
    job = database.add_job(
        data.get("title", ""),
        data.get("company", ""),
        data.get("status", "planned"),
        handler.context.database_file,
        user_id=handler.user_id,
        vacancy_text=data.get("vacancy_text", ""),
        resume_text=data.get("resume_text", ""),
    )
    handler.send_json({"job": job}, 201)


def update_job(handler, job_id):
    database_file = handler.context.database_file
    _require_own_job(handler, job_id)
    try:
        data = handler.read_json_object(config.MAX_PATCH_BODY, "Некорректный размер запроса.")
    except (ValueError, UnicodeDecodeError) as exc:
        raise HttpError(400, "Некорректный JSON в запросе.") from exc

    try:
        editable = {"title", "company", "vacancy_text", "resume_text", "clear_vacancy_text", "clear_resume_text"}
        if editable & data.keys():
            current = tracker_service.get_job(job_id, database_file, handler.user_id)
            if current is None:
                raise HttpError(404, JOB_NOT_FOUND)
            # Поле, которого нет в запросе, не меняется. Пустой текст не стирает сохранённый:
            # очистка возможна только явным clear_vacancy_text / clear_resume_text = true.
            clear = tuple(field for field in ("vacancy_text", "resume_text") if data.get("clear_" + field) is True)
            job = database.update_job(
                job_id,
                data.get("title", current["title"]),
                data.get("company", current["company"]),
                data.get("status", current["status"]),
                database_file,
                vacancy_text=data.get("vacancy_text"),
                resume_text=data.get("resume_text"),
                clear_texts=clear,
            )
        else:
            job = database.move_job(job_id, data.get("status"), database_file)
    except RuntimeError as exc:
        raise HttpError(500, str(exc)) from exc
    except (HttpError, ValueError):
        raise
    except Exception as exc:
        raise HttpError(500, "Не удалось сохранить данные в базе. Повторите попытку.") from exc
    if job is None:
        raise HttpError(404, JOB_NOT_FOUND)
    handler.send_json({"job": job})


def delete_job(handler, job_id):
    """Удаляет свою карточку вместе с прикреплёнными PDF. Чужая карточка даёт 404."""
    _require_own_job(handler, job_id)
    try:
        deleted = database.delete_job(job_id, handler.context.database_file)
    except Exception as exc:
        logger.exception("Не удалось удалить карточку %s", job_id)
        raise HttpError(500, "Не удалось удалить вакансию. Повторите попытку.") from exc
    if not deleted:
        raise HttpError(404, JOB_NOT_FOUND)
    logger.info("Пользователь %s удалил карточку %s", handler.user_id, job_id)
    handler.send_json({"deleted": True, "id": job_id})


def get_job_requirements(handler, job_id):
    _require_own_job(handler, job_id)
    try:
        payload = database.get_job_analysis(job_id, handler.context.database_file)
    except Exception as exc:
        raise HttpError(500, "Не удалось загрузить требования вакансии.") from exc
    if payload is None:
        raise HttpError(404, JOB_NOT_FOUND)
    if not payload.get("requirements"):
        raise HttpError(
            404,
            "Для этой вакансии пока нет анализа. Откройте «Анализ резюме», выполните анализ её текста и попробуйте снова.",
            job=payload.get("job"),
        )
    handler.send_json(payload)


def download_document(handler, job_id, document_type):
    _require_own_job(handler, job_id)
    document = database.get_job_document(job_id, document_type, handler.context.database_file)
    if not document:
        raise HttpError(404, "PDF-документ не найден.")
    body = document["file_data"]
    safe_ascii = re.sub(r"[^A-Za-z0-9._-]", "_", document["file_name"]) or "document.pdf"
    handler.send_response(200)
    handler.send_header("Content-Type", "application/pdf")
    handler.send_header(
        "Content-Disposition",
        "inline; filename=\"%s\"; filename*=UTF-8''%s" % (safe_ascii, quote(document["file_name"]))
    )
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


def upload_documents(handler, job_id):
    """Принимает multipart/form-data с resume_pdf и/или vacancy_pdf."""
    database_file = handler.context.database_file
    _require_own_job(handler, job_id)
    try:
        raw_body = handler.read_body(
            config.MAX_MULTIPART_SIZE,
            "Размер загрузки превышает допустимый лимит (до 10 МБ на PDF).",
            size_status=413,
        )
        content_type = handler.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data"):
            raise HttpError(415, "Ожидается загрузка PDF-файлов через форму.")
        _fields, documents = parse_multipart(content_type, raw_body, allow_docx=False)
        if not documents:
            raise HttpError(400, "Выберите PDF резюме или PDF вакансии.")

        saved_documents = []
        for document_type, item in documents.items():
            saved = database.save_job_document(
                job_id, document_type, item["file_name"], item["file_data"],
                item["extracted_text"], database_file,
            )
            if saved is None:
                raise HttpError(404, JOB_NOT_FOUND)
            saved_documents.append(saved)
    except HttpError:
        raise
    except DocumentError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(400, str(exc)) from exc
    except Exception as exc:
        raise HttpError(500, "Не удалось сохранить PDF. Проверьте файл и повторите загрузку.") from exc

    handler.send_json({
        "job": tracker_service.get_job(job_id, database_file, handler.user_id),
        "documents": saved_documents,
        "notice": "PDF сохранён в базе данных. Извлечённый текст доступен для документов с текстовым слоем.",
    }, 201)
