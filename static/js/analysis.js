(function () {
"use strict";

var O = window.Otclick;
var resume = document.getElementById("resumeText");
var vacancy = document.getElementById("vacancyText");
var resumePdf = document.getElementById("resumePdf");
var vacancyPdf = document.getElementById("vacancyPdf");
var resumePdfName = document.getElementById("resumePdfName");
var vacancyPdfName = document.getElementById("vacancyPdfName");
var resumePdfClear = document.getElementById("resumePdfClear");
var vacancyPdfClear = document.getElementById("vacancyPdfClear");
/* Единое поле резюме: источник — либо текст, либо файл. Набранный текст при выборе
   файла не теряется: он сохраняется и возвращается в поле, если файл убрать. */
var resumeTypedText = "";
var resumePlaceholder = resume.getAttribute("placeholder") || "";
var result = document.getElementById("analysisResult");
var recs = document.getElementById("analysisRecs");
var qualityPanel = document.getElementById("qualityResult");
var qualityChecks = document.getElementById("qualityChecks");
var statusBox = document.getElementById("analysisStatus");
var statusText = document.getElementById("analysisStatusText");
var errorBox = document.getElementById("analysisError");
var analyzeBtn = document.getElementById("analyzeBtn");
var rowsBox = document.getElementById("requirementRows");
var recList = document.getElementById("recommendationList");
var requestVersion = 0;
var interviewContextKey = "fitly_interview_requirements";

function clearInterviewContext() {
    try {
        sessionStorage.removeItem(interviewContextKey);
        sessionStorage.removeItem("fitly_interview_session_id");
        sessionStorage.removeItem("fitly_interview_job_id");
    } catch (error) {}
}

[resume, vacancy].forEach(function (field) {
    field.addEventListener("input", clearInterviewContext);
});

function updateFileName(input, label) {
    var file = input.files && input.files[0];
    label.textContent = file ? file.name + " · " + (file.size / 1024 / 1024).toFixed(2) + " МБ" : "Файл не выбран";
}

function syncResumeSource() {
    var file = resumePdf.files && resumePdf.files[0];
    if (file) {
        if (!resume.readOnly) resumeTypedText = resume.value;
        resume.value = "";
        resume.readOnly = true;
        resume.required = false;
        resume.setAttribute("placeholder", "Текст резюме будет извлечён из файла «" + file.name + "». Чтобы вставить текст вручную, уберите файл.");
    } else {
        if (resume.readOnly) resume.value = resumeTypedText;
        resumeTypedText = "";
        resume.readOnly = false;
        resume.required = true;
        resume.setAttribute("placeholder", resumePlaceholder);
    }
    if (resumePdfClear) resumePdfClear.hidden = !file;
    resume.dispatchEvent(new Event("input"));
}

[[resumePdf, resumePdfName], [vacancyPdf, vacancyPdfName]].forEach(function (pair) {
    pair[0].addEventListener("change", function () {
        updateFileName(pair[0], pair[1]);
        if (pair[0] === resumePdf) syncResumeSource();
        if (pair[0] === vacancyPdf && vacancyPdfClear) vacancyPdfClear.hidden = !(pair[0].files && pair[0].files[0]);
        clearInterviewContext();
    });
});

if (resumePdfClear) resumePdfClear.addEventListener("click", function () {
    resumePdf.value = "";
    updateFileName(resumePdf, resumePdfName);
    syncResumeSource();
    resume.focus();
});

if (vacancyPdfClear) vacancyPdfClear.addEventListener("click", function () {
    vacancyPdf.value = "";
    updateFileName(vacancyPdf, vacancyPdfName);
    vacancyPdfClear.hidden = true;
    clearInterviewContext();
    cancelImport();
    vacancy.focus();
});

function clearSelectedFiles() {
    hhUrl.value = "";
    resumePdf.value = "";
    vacancyPdf.value = "";
    updateFileName(resumePdf, resumePdfName);
    updateFileName(vacancyPdf, vacancyPdfName);
    if (vacancyPdfClear) vacancyPdfClear.hidden = true;
    resumeTypedText = "";
    resume.readOnly = false;
    resume.required = true;
    resume.setAttribute("placeholder", resumePlaceholder);
    if (resumePdfClear) resumePdfClear.hidden = true;
}

O.count(resume, "resumeCount");
O.count(vacancy, "vacancyCount");

var hhUrl = document.getElementById("hhUrl");
var hhLoad = document.getElementById("hhLoad");
var hhStatus = document.getElementById("hhStatus");
var hhRequest = null;

function importStatus(message, failed) {
    hhStatus.classList.toggle("is-error", Boolean(failed));
    hhStatus.textContent = message;
}

function cancelImport() {
    // Запрос к HH уже отправлен. Дочитаем ответ, но не применим его к изменённой форме.
    if (hhRequest) {
        hhRequest = null;
        analyzeBtn.disabled = false;
    }
    hhLoad.disabled = analyzeBtn.disabled;
    importStatus("");
}

// Поздний ответ не должен затирать правки, новый файл, сброс или пример.
[hhUrl, vacancy].forEach(function (field) { field.addEventListener("input", cancelImport); });
vacancyPdf.addEventListener("change", cancelImport);
hhUrl.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        hhLoad.click();
    }
});

hhLoad.addEventListener("click", async function () {
    var url = hhUrl.value.trim();
    if (!url) {
        importStatus("Вставьте ссылку на вакансию с hh.ru.", true);
        hhUrl.focus();
        return;
    }
    var request = new AbortController();
    hhRequest = request;
    hhLoad.disabled = true;
    analyzeBtn.disabled = true;
    importStatus("Загружаем вакансию…");
    var timer = setTimeout(function () { request.abort(); }, 15000);
    try {
        var response = await fetch("/api/hh/vacancy", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url: url }), signal: request.signal
        });
        var data = await response.json();
        if (hhRequest !== request) return;
        if (response.status === 401) {
            importStatus("Сессия истекла. Войдите в аккаунт в другой вкладке и повторите загрузку.", true);
            return;
        }
        if (!response.ok || !data || data.error || typeof data.text !== "string" || !data.text.trim()) {
            importStatus((data && data.error) || "Не удалось получить текст вакансии.", true);
            return;
        }
        if (vacancyPdf.files.length && !window.confirm("Заменить выбранный файл вакансии текстом с HH.ru?")) {
            importStatus("Импорт отменён. Файл сохранён.");
            return;
        }
        vacancyPdf.value = "";
        updateFileName(vacancyPdf, vacancyPdfName);
        if (vacancyPdfClear) vacancyPdfClear.hidden = true;
        clearError();
        clearOutput();
        O.setError(vacancy, "vacancyError", false);
        vacancy.value = data.text;
        vacancy.dispatchEvent(new Event("input"));
        importStatus("Вакансия загружена. Проверьте текст перед анализом.");
        vacancy.focus();
    } catch (error) {
        if (hhRequest !== request) return;
        importStatus(error.name === "AbortError" ? "Время ожидания истекло. Повторите позже."
            : "Не удалось загрузить вакансию. Проверьте соединение или вставьте текст вручную.", true);
    } finally {
        clearTimeout(timer);
        if (hhRequest === request) {
            hhRequest = null;
            hhLoad.disabled = false;
            analyzeBtn.disabled = false;
        }
    }
});

function make(tag, className, text) {
    var element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = text;
    return element;
}

function clearOutput() {
    result.hidden = true;
    recs.hidden = true;
    qualityPanel.hidden = true;
    result.classList.remove("reveal");
    recs.classList.remove("reveal");
    qualityPanel.classList.remove("reveal");
    qualityChecks.textContent = "";
    document.getElementById("qualityScore").textContent = "—";
    document.getElementById("qualityStatus").textContent = "";
    document.getElementById("qualityStatus").className = "quality-status";
    document.getElementById("qualitySummary").textContent = "";
    document.getElementById("qualityNotice").textContent = "";
    rowsBox.textContent = "";
    recList.textContent = "";
    document.getElementById("analysisCounts").textContent = "";
    document.getElementById("analysisScore").textContent = "—";
    document.getElementById("analysisSummaryLine").textContent = "";
    document.getElementById("analysisScoreMethod").textContent = "";
    document.getElementById("analysisNotice").textContent = "";
}

function showError(message) {
    errorBox.textContent = message;
    errorBox.classList.add("is-shown");
}

function clearError() {
    errorBox.textContent = "";
    errorBox.classList.remove("is-shown");
}

function statusLabel(value) {
    if (value === "covered") return { text: "Подтверждено", className: "ok" };
    if (value === "partial") return { text: "Частично подтверждено", className: "part" };
    return { text: "Не подтверждено", className: "no" };
}

function categoryForRequirement(requirement) {
    var text = String(requirement || "").toLowerCase().replace(/ё/g, "е");
    if (/образован|университет|вуз|бакалавр|магистр|диплом|degree|bachelor|master|ph\.?d|education|college|university/.test(text)) {
        return "education";
    }
    if (/команд|teamwork|team work|collaborat|communicat|коммуникац|взаимодейств|soft skills?|межфункциональ|stakeholder|переговор|презентац/.test(text)) {
        return "teamwork";
    }
    if (/\b(git|docker|kubernetes|linux|jira|confluence|figma|postman|excel|tableau|airflow|jenkins|terraform|aws|azure|gcp)\b|power\s*bi|инструмент|средств\w* разработ|систем\w* контроля верси|платформ\w*/.test(text)) {
        return "tools";
    }
    return "technical";
}

function renderMatrix(requirements) {
    var target = document.getElementById("analysisCounts");
    var items = [
        { key: "technical", label: "Технические навыки", weight: 0, points: 0 },
        { key: "tools", label: "Инструменты", weight: 0, points: 0 },
        { key: "teamwork", label: "Командная работа", weight: 0, points: 0 },
        { key: "education", label: "Образование", weight: 0, points: 0 }
    ];
    var byKey = {};
    items.forEach(function (item) { byKey[item.key] = item; });

    (Array.isArray(requirements) ? requirements : []).forEach(function (requirement) {
        var category = byKey[categoryForRequirement(requirement.requirement)];
        if (!category) return;
        var weight = Number(requirement.weight);
        if (!Number.isFinite(weight) || weight <= 0) weight = 1;
        var coverage = requirement.status === "covered" ? 1 : (requirement.status === "partial" ? 0.5 : 0);
        category.weight += weight;
        category.points += coverage * weight;
    });

    items.forEach(function (item) {
        var hasRequirements = item.weight > 0;
        // Не показываем категории, которых нет в текущей вакансии.
        if (!hasRequirements) return;
        var score = Math.round(item.points / item.weight * 100);
        var meter = make("div", "meter");
        meter.appendChild(make("span", "meter-label", item.label));

        var track = make("div", "meter-track");
        track.setAttribute("role", "progressbar");
        track.setAttribute("aria-label", item.label);
        track.setAttribute("aria-valuemin", "0");
        track.setAttribute("aria-valuemax", "100");
        track.setAttribute("aria-valuenow", String(score));

        var fill = make("div", "meter-fill");
        fill.style.setProperty("--w", score + "%");
        track.appendChild(fill);
        meter.appendChild(track);

        var value = make("b", "meter-value", String(score));
        meter.appendChild(value);
        target.appendChild(meter);
    });
}

function renderRequirements(requirements) {
    requirements.forEach(function (item) {
        var tr = make("tr");
        var requirementCell = make("td");
        requirementCell.appendChild(make("strong", "", item.requirement));
        tr.appendChild(requirementCell);

        var stateCell = make("td");
        var label = statusLabel(item.status);
        stateCell.appendChild(make("span", "badge " + label.className, label.text));
        tr.appendChild(stateCell);

        var evidenceCell = make("td", "td-note");
        if (item.evidence) {
            evidenceCell.textContent = "Найдено в резюме: «" + item.evidence + "»";
        } else {
            evidenceCell.textContent = "Явное подтверждение в тексте резюме не найдено.";
        }
        /* Основание вывода показываем для каждого статуса, включая «подтверждено». */
        if (item.reason) {
            evidenceCell.appendChild(make("span", "td-reason", "Основание: " + item.reason));
        }
        tr.appendChild(evidenceCell);
        rowsBox.appendChild(tr);
    });
}

function renderRecommendations(items) {
    if (!items.length) {
        recList.appendChild(make("p", "hint", "Все извлечённые требования имеют текстовое подтверждение. Дополнительные рекомендации не сформированы."));
        return;
    }
    items.forEach(function (item, index) {
        var rec = make("div", "rec");
        rec.appendChild(make("span", "rec-no", String(index + 1).padStart(2, "0")));
        var content = make("div");
        content.appendChild(make("h4", "", item.title));
        content.appendChild(make("p", "", item.text));
        rec.appendChild(content);
        recList.appendChild(rec);
    });
}

function renderQuality(quality) {
    if (!quality || !Array.isArray(quality.checks) || quality.checks.length !== 4) {
        throw new Error("Не удалось выполнить обязательную проверку качества резюме. Повторите анализ.");
    }

    document.getElementById("qualityScore").textContent = String(quality.score);
    var status = document.getElementById("qualityStatus");
    status.textContent = quality.status_label || "Результат проверки";
    status.className = "quality-status" + (
        quality.status === "good" ? " is-good" :
        (quality.status === "poor" ? " is-poor" : " is-attention")
    );
    document.getElementById("qualitySummary").textContent = quality.summary || "Проверка качества выполнена.";
    document.getElementById("qualityNotice").textContent = quality.notice || "";
    qualityChecks.textContent = "";

    var levelLabels = { low: "Низкий риск", medium: "Умеренный риск", high: "Высокий риск" };
    quality.checks.forEach(function (item) {
        var card = make("section", "quality-check");
        var head = make("div", "quality-check-head");
        head.appendChild(make("h3", "", item.title || "Проверка качества"));
        var level = item.level || "low";
        head.appendChild(make("span", "quality-level is-" + level, item.level_label || levelLabels[level] || "Не оценено"));
        card.appendChild(head);
        card.appendChild(make("p", "", item.comment || "Нет подробного комментария."));

        var evidence = Array.isArray(item.evidence) ? item.evidence : [];
        if (evidence.length) {
            var evidenceBox = make("div", "quality-evidence");
            evidenceBox.appendChild(make("strong", "", "Примеры из резюме"));
            evidence.forEach(function (quote) {
                evidenceBox.appendChild(make("blockquote", "", "«" + quote + "»"));
            });
            card.appendChild(evidenceBox);
        }
        if (item.recommendation) {
            var recommendation = make("p", "quality-recommendation");
            recommendation.appendChild(make("strong", "", "Как улучшить: "));
            recommendation.appendChild(document.createTextNode(item.recommendation));
            card.appendChild(recommendation);
        }
        qualityChecks.appendChild(card);
    });
    qualityPanel.hidden = false;
    O.replay(qualityPanel, "reveal");
}

function renderResult(data) {
    document.getElementById("analysisScore").textContent = String(data.score);
    document.getElementById("analysisSummaryLine").textContent =
        "Из вакансии извлечено требований: " + data.summary.total + ". Оценка рассчитана по найденным подтверждениям в резюме.";
    document.getElementById("analysisScoreMethod").textContent = data.score_method || "Баллы рассчитываются на основании статуса каждого требования.";
    var saveNotice = data.history_id ? "Результат сохранён в базе данных." : "";
    var trackerNotice = data.tracker_job
        ? "Вакансия «" + data.tracker_job.title + "» автоматически добавлена в трекер в категорию «Планирую»."
        : "";
    document.getElementById("analysisNotice").textContent = [data.notice || "", saveNotice, trackerNotice].filter(Boolean).join(" ");
    renderMatrix(data.requirements);
    renderQuality(data.quality);
    renderRequirements(data.requirements);
    renderRecommendations(data.recommendations || []);

    result.hidden = false;
    recs.hidden = false;
    O.replay(result, "reveal");
    O.replay(recs, "reveal");
    result.scrollIntoView({ block: "start", behavior: "smooth" });
}

document.getElementById("exampleBtn").addEventListener("click", function () {
    requestVersion += 1;
    statusBox.classList.remove("is-shown");
    analyzeBtn.disabled = false;
    clearSelectedFiles();
    resume.value = "Junior Data Engineer. Разработал на Python учебный ETL-пайплайн для обработки CSV-файлов объёмом до 2 ГБ. Писал аналитические запросы в PostgreSQL. Использовал Docker для локального запуска базы данных. Участвовал в командном учебном проекте из четырёх человек, работал с Git.";
    vacancy.value = "Junior Data Engineer\nТребования:\n- Python\n- Уверенный SQL и PostgreSQL\n- Docker\n- Базовое знание Apache Airflow\n- Опыт командной разработки и работы с Git\nЗадачи: создание и поддержка ETL-процессов, контроль качества данных, участие в код-ревью.";
    resume.dispatchEvent(new Event("input"));
    vacancy.dispatchEvent(new Event("input"));
    O.setError(resume, "resumeError", false);
    O.setError(vacancy, "vacancyError", false);
    clearError();
    clearOutput();
});

document.getElementById("resetBtn").addEventListener("click", function () {
    requestVersion += 1;
    resume.value = "";
    vacancy.value = "";
    clearSelectedFiles();
    resume.dispatchEvent(new Event("input"));
    vacancy.dispatchEvent(new Event("input"));
    O.setError(resume, "resumeError", false);
    O.setError(vacancy, "vacancyError", false);
    clearError();
    clearOutput();
    statusBox.classList.remove("is-shown");
    analyzeBtn.disabled = false;
    hhLoad.disabled = false;
    resume.focus();
});

analyzeBtn.addEventListener("click", async function () {
    // Скрываем предыдущий отчёт до новой проверки, чтобы он не выдавался за свежий результат.
    clearOutput();
    clearError();
    var resumeFile = resumePdf.files && resumePdf.files[0];
    var vacancyFile = vacancyPdf.files && vacancyPdf.files[0];
    var badResume = resume.value.trim().length < 80 && !resumeFile;
    var badVacancy = vacancy.value.trim().length < 80 && !vacancyFile;
    O.setError(resume, "resumeError", badResume);
    O.setError(vacancy, "vacancyError", badVacancy);
    if (badResume) { O.replay(resume, "is-invalid"); resume.focus(); return; }
    if (badVacancy) { O.replay(vacancy, "is-invalid"); vacancy.focus(); return; }

    var thisRequest = ++requestVersion;
    statusText.textContent = (resumeFile || vacancyFile)
        ? "Читаем документы, сопоставляем требования и проверяем качество формулировок резюме…"
        : "Сопоставляем требования и проверяем качество формулировок резюме…";
    statusBox.classList.add("is-shown");
    analyzeBtn.disabled = true;
    hhLoad.disabled = true;

    try {
        var requestOptions = { method: "POST" };
        if (resumeFile || vacancyFile) {
            var formData = new FormData();
            // Если резюме прикреплено файлом, текстовое поле не отправляем: один источник — без дублей.
            formData.append("resume", resumeFile ? "" : resume.value);
            formData.append("vacancy", vacancy.value);
            if (resumeFile) formData.append("resume_pdf", resumeFile, resumeFile.name);
            if (vacancyFile) formData.append("vacancy_pdf", vacancyFile, vacancyFile.name);
            requestOptions.body = formData;
        } else {
            requestOptions.headers = { "Content-Type": "application/json" };
            requestOptions.body = JSON.stringify({ resume: resume.value, vacancy: vacancy.value });
        }
        var response = await fetch("/api/analyze", requestOptions);
        var data = await response.json();
        if (thisRequest !== requestVersion) return;
        if (!response.ok || data.error) {
            if (data.quality) {
                renderQuality(data.quality);
                qualityPanel.scrollIntoView({ block: "start", behavior: "smooth" });
            }
            throw new Error(data.error || "Сервер не смог выполнить анализ.");
        }
        if (!Array.isArray(data.requirements) || data.requirements.length === 0) {
            if (data.quality) renderQuality(data.quality);
            throw new Error("Сервер не вернул список требований. Результат не сформирован.");
        }
        if (!data.quality || !Array.isArray(data.quality.checks) || data.quality.checks.length !== 4) {
            throw new Error("Сервер не вернул обязательную проверку качества резюме. Повторите анализ.");
        }
        try {
            sessionStorage.setItem(interviewContextKey, JSON.stringify(data.requirements));
            if (data.tracker_job && data.tracker_job.id) {
                sessionStorage.setItem("fitly_interview_job_id", data.tracker_job.id);
            }
        } catch (storageError) {
            // Если хранилище недоступно, тренажёр попросит выполнить анализ ещё раз.
        }
        renderResult(data);
    } catch (error) {
        if (thisRequest !== requestVersion) return;
        var message = error && error.message ? error.message : "Не удалось выполнить анализ.";
        if (error instanceof TypeError) {
            message = "Не удалось связаться с сервером анализа. Обновите страницу и попробуйте ещё раз.";
        }
        showError(message);
    } finally {
        if (thisRequest === requestVersion) {
            statusBox.classList.remove("is-shown");
            analyzeBtn.disabled = false;
            hhLoad.disabled = false;
        }
    }
});
var printReportBtn = document.getElementById("printReportBtn");
if (printReportBtn) printReportBtn.addEventListener("click", function () { window.print(); });
})();
