"""Анализ резюме: JSON с текстами или multipart-форма с PDF."""
from ... import api_client, config, database, tracker
from ...analysis import analyze as run_analysis
from ...documents import normalize_input_text, parse_multipart, resolve_input_text
from ..request import HttpError


def analyze(handler):
    if handler.headers.get("Content-Type", "").lower().startswith("multipart/form-data"):
        _analyze_upload(handler)
        return
    data = handler.read_json_object()
    complete_analysis(
        handler,
        normalize_input_text(data.get("resume", "")),
        normalize_input_text(data.get("vacancy", "")),
    )


def complete_analysis(handler, resume, vacancy, uploaded_documents=None):
    """Запускает анализ, сохраняет результат и прикрепляет загруженные PDF к карточке."""
    uploaded_documents = uploaded_documents or {}
    database_file = handler.context.database_file
    if len(str(resume or "").strip()) < config.MIN_TEXT_LENGTH:
        raise HttpError(400, "Резюме должно содержать не менее 80 символов. Проверьте текст или загрузите PDF с текстовым слоем.")
    if len(str(vacancy or "").strip()) < config.MIN_TEXT_LENGTH:
        raise HttpError(400, "Описание вакансии должно содержать не менее 80 символов. Проверьте текст или загрузите PDF с текстовым слоем.")

    _check_user_quota(handler)
    handler.check_rate_limit("analyze")
    try:
        result = run_analysis(resume, vacancy)
    except api_client.APIClientError as exc:
        raise HttpError(503, api_client.PUBLIC_UNAVAILABLE_MESSAGE) from exc

    if result.get("error"):
        # Без матрицы нет балла и связанной карточки, но качество можно показать.
        handler.send_json(result, 422)
        return

    # Анализ и карточка создаются одной транзакцией: нельзя получить сохранённый
    # анализ без вакансии в трекере или карточку без связанного анализа.
    job_title, job_company = tracker.tracker_fields_from_vacancy(vacancy)
    # Если анализ запускался из PDF, исходные документы сохраняются в карточке трекера
    # в той же транзакции. DOCX используется только для текста и не прикрепляется.
    pdf_documents = {
        kind: item for kind, item in uploaded_documents.items()
        if bytes(item.get("file_data") or b"").startswith(b"%PDF-")
    }
    saved, job = database.save_analysis_with_job(
        resume, vacancy, result, job_title, job_company, "planned", database_file,
        user_id=handler.user_id, documents=pdf_documents,
    )
    result["history_id"] = saved["id"]
    result["saved_at"] = saved["created_at"]
    result["tracker_job"] = tracker.get_job(job["id"], database_file, handler.user_id) or job
    result["tracker_job"]["has_analysis"] = True
    handler.send_json(result)


def _check_user_quota(handler):
    """Один аккаунт не может бесконечно наполнять базу."""
    database_file = handler.context.database_file
    if database.count_owned("analyses", handler.user_id, database_file) >= config.MAX_ANALYSES_PER_USER:
        raise HttpError(409, "Достигнут предел анализов на аккаунт (%d). Удалите старые карточки или аккаунт."
                        % config.MAX_ANALYSES_PER_USER)
    if database.count_owned("tracker_jobs", handler.user_id, database_file) >= config.MAX_JOBS_PER_USER:
        raise HttpError(409, "Достигнут предел карточек в трекере (%d). Удалите ненужные вакансии."
                        % config.MAX_JOBS_PER_USER)


def _analyze_upload(handler):
    """Принимает текст и/или два файла, выбирает один источник для каждого поля и запускает анализ."""
    try:
        raw_body = handler.read_body(
            config.MAX_MULTIPART_SIZE,
            "Размер формы превышает допустимый лимит (до 10 МБ на PDF).",
            size_status=413,
        )
        fields, documents = parse_multipart(
            handler.headers.get("Content-Type", ""), raw_body, text_fields=("resume", "vacancy")
        )

        texts = {}
        for kind, label in (("resume", "резюме"), ("vacancy", "вакансии")):
            # Один источник на поле: заполненный текст (≥ 80 символов) важнее файла,
            # иначе берётся текст файла. Поле и файл никогда не склеиваются.
            # Интерфейс резюме при выбранном файле отправляет поле пустым.
            text, source = resolve_input_text(fields.get(kind, ""), documents.get(kind))
            if source == "file" and not text.strip():
                raise HttpError(400, (
                    "Не удалось извлечь текст из файла %s. Возможно, это скан без текстового слоя. "
                    "Вставьте текст вручную или загрузите PDF с распознаваемым текстом." % label
                ))
            texts[kind] = text

        complete_analysis(handler, texts["resume"], texts["vacancy"], documents)
    except HttpError:
        raise
    except ValueError as exc:
        raise HttpError(400, str(exc) or "Некорректная форма загрузки.") from exc
    except Exception as exc:
        raise HttpError(500, "Не удалось прочитать PDF или выполнить анализ. Проверьте файлы и повторите попытку.") from exc
