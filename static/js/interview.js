(function () {
"use strict";

var O = window.Otclick;
var contextKey = "fitly_interview_requirements";
var selectedJobKey = "fitly_interview_job_id";
var sessionId = null;
var pendingQuestion = "";
var requestInProgress = false;
var completed = false;
var selectedRequirements = null;
var selectedJob = null;
var selectionRequest = 0;
var answer = document.getElementById("answerText");
var qText = document.getElementById("qText");
var qNo = document.getElementById("qNo");
var feedback = document.getElementById("feedback");
var answerBtn = document.getElementById("answerBtn");
var skipBtn = document.getElementById("skipBtn");
var nextBtn = document.getElementById("nextBtn");
var questionPanel = document.getElementById("questionPanel");
var resultPanel = document.getElementById("interviewResult");
var timerPanel = document.getElementById("timerPanel");
var errorBox = document.getElementById("interviewError");
var setupPanel = document.getElementById("interviewSetup");
var jobSelect = document.getElementById("interviewJobSelect");
var jobHint = document.getElementById("interviewJobHint");
var setupError = document.getElementById("setupError");
var startButton = document.getElementById("startInterviewBtn");
var seenQuestions = new Set();
var totalQuestions = 4;
var pendingQuestionNumber = 0;

O.count(answer, "answerCount");

function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
    errorBox.classList.add("is-shown");
}

function clearError() {
    errorBox.textContent = "";
    errorBox.hidden = true;
    errorBox.classList.remove("is-shown");
}

function setControls(enabled) {
    answer.disabled = !enabled;
    answerBtn.disabled = !enabled;
    skipBtn.disabled = !enabled;
}

function showSetupError(message) {
    setupError.textContent = message || "";
    setupError.hidden = !message;
    setupError.classList.toggle("is-shown", Boolean(message));
}

function showQuestion(text, questionNumber) {
    if (!text || seenQuestions.has(text)) {
        showError("Сервер вернул повторный или пустой вопрос. Тренировка остановлена, чтобы не повторять вопросы.");
        setControls(false);
        return;
    }
    seenQuestions.add(text);
    clearError();
    pendingQuestion = "";
    qText.textContent = text;
    qNo.textContent = "Вопрос " + questionNumber + " из " + totalQuestions;
    answer.value = "";
    answer.dispatchEvent(new Event("input"));
    answer.classList.remove("is-invalid");
    answer.removeAttribute("aria-invalid");
    feedback.classList.remove("is-shown");
    answerBtn.hidden = false;
    skipBtn.hidden = false;
    nextBtn.hidden = true;
    answerBtn.textContent = "Отправить ответ";
    setControls(true);
    answer.focus();
    resetTimer();
}

function readStoredRequirementsFor(jobId) {
    try {
        if (sessionStorage.getItem(selectedJobKey) !== jobId) return null;
        var requirements = JSON.parse(sessionStorage.getItem(contextKey) || "null");
        return Array.isArray(requirements) && requirements.length ? requirements : null;
    } catch (_error) {
        return null;
    }
}

async function selectJob(jobId) {
    var requestNumber = ++selectionRequest;
    selectedRequirements = null;
    selectedJob = null;
    startButton.disabled = true;
    showSetupError("");
    if (!jobId) {
        jobHint.textContent = "Выберите вакансию, для которой уже выполнен анализ резюме.";
        return;
    }

    var option = jobSelect.options[jobSelect.selectedIndex];
    var label = option ? option.textContent : "выбранной вакансии";
    jobHint.textContent = "Загружаем требования из анализа: " + label + "…";

    try {
        var response = await fetch("/api/tracker/jobs/" + encodeURIComponent(jobId) + "/requirements", {
            method: "GET",
            cache: "no-store"
        });
        var data = {};
        try { data = await response.json(); } catch (_error) { /* response may be empty */ }
        if (!response.ok || data.error) throw new Error(data.error || "Не удалось загрузить анализ вакансии.");
        if (requestNumber !== selectionRequest) return;
        if (!Array.isArray(data.requirements) || !data.requirements.length) {
            throw new Error("У этой вакансии пока нет сохранённых требований. Выполните анализ её текста на странице «Анализ резюме».");
        }
        selectedRequirements = data.requirements;
        selectedJob = data.job || { id: jobId };
        try { sessionStorage.setItem(selectedJobKey, jobId); } catch (_error) { /* server data remains authoritative */ }
        jobHint.textContent = "Для «" + (selectedJob.title || label) + "» загружено требований: " + selectedRequirements.length + ". Вопросы будут составлены именно по этому анализу.";
        startButton.disabled = false;
    } catch (error) {
        if (requestNumber !== selectionRequest) return;
        // Поддерживаем последнюю выполненную в этой вкладке версию анализа, если она связана с этой вакансией.
        var fallback = readStoredRequirementsFor(jobId);
        if (fallback) {
            selectedRequirements = fallback;
            selectedJob = { id: jobId, title: label };
            jobHint.textContent = "Используются требования из анализа этой вакансии, сохранённые в текущей вкладке.";
            startButton.disabled = false;
            return;
        }
        jobHint.textContent = "Для этой вакансии нет сохранённого анализа.";
        showSetupError(error.message || "Не удалось загрузить требования вакансии.");
    }
}

async function loadVacancies() {
    jobSelect.replaceChildren();
    var placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Выберите вакансию";
    jobSelect.appendChild(placeholder);
    try {
        var response = await fetch("/api/tracker/jobs", { method: "GET", cache: "no-store" });
        var payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "Не удалось загрузить вакансии из трекера.");
        var jobs = Array.isArray(payload.jobs) ? payload.jobs : [];
        jobs.forEach(function (job) {
            var option = document.createElement("option");
            option.value = job.id;
            option.textContent = job.title + " — " + job.company + (job.has_analysis ? "" : " (сначала нужен анализ)");
            jobSelect.appendChild(option);
        });
        if (!jobs.length) {
            jobHint.textContent = "В трекере пока нет вакансий. Добавьте вакансию и выполните анализ её текста.";
            return;
        }
        var storedJobId = "";
        try { storedJobId = sessionStorage.getItem(selectedJobKey) || ""; } catch (_error) { /* ignore */ }
        var preferred = jobs.find(function (job) { return job.id === storedJobId && job.has_analysis; })
            || jobs.find(function (job) { return job.has_analysis; });
        if (preferred) {
            jobSelect.value = preferred.id;
            await selectJob(preferred.id);
        } else {
            jobHint.textContent = "Для вакансий из трекера ещё нет анализа. Откройте «Анализ резюме», вставьте текст желаемой вакансии и выполните анализ.";
        }
    } catch (error) {
        jobHint.textContent = "Не удалось получить список вакансий.";
        showSetupError(error.message || "Не удалось загрузить вакансии.");
    }
}

async function startInterview() {
    clearError();
    showSetupError("");
    if (!Array.isArray(selectedRequirements) || selectedRequirements.length === 0 || !selectedJob) {
        showSetupError("Выберите вакансию с сохранённым анализом.");
        return;
    }

    startButton.disabled = true;
    startButton.textContent = "Готовим вопросы…";
    try {
        var response = await fetch("/api/interview/start", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ requirements: selectedRequirements, job_id: selectedJob.id })
        });
        var data = await response.json();
        if (!response.ok || data.error) throw new Error(data.error || "Не удалось начать тренировку.");
        document.getElementById("questionSource").textContent = data.notice || "";
        sessionId = data.session_id;
        totalQuestions = Number(data.total_questions || 4);
        setupPanel.hidden = true;
        questionPanel.hidden = false;
        timerPanel.hidden = false;
        showQuestion(data.question, data.question_number || 1);
    } catch (error) {
        showSetupError(error.message || "Не удалось связаться с сервером. Обновите страницу и попробуйте ещё раз.");
    } finally {
        startButton.disabled = false;
        startButton.textContent = "Начать интервью";
    }
}

function renderAnswerFeedback(item) {
    feedback.classList.add("is-shown");
    var score = Number(item.score || 0);
    var sourceLabel = item.evaluation_mode === "ai" ? " · ИИ" : " · Локально";
    document.getElementById("feedbackTitle").textContent =
        (item.level || "Ответ проверен") + " · " + score + "/100" + sourceLabel;
    document.getElementById("feedbackText").textContent = item.feedback || "Ответ сохранён.";
}

async function submitAnswer(skip, autoAdvance) {
    if (!sessionId || requestInProgress || completed) return;
    clearError();
    stopTimer();

    requestInProgress = true;
    answerBtn.disabled = true;
    skipBtn.disabled = true;
    try {
        var response = await fetch("/api/interview/answer", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                session_id: sessionId,
                answer: answer.value,
                skip: Boolean(skip)
            })
        });
        var data = await response.json();
        if (!response.ok || data.error) throw new Error(data.error || "Не удалось сохранить ответ.");
        renderAnswerFeedback(data.answer_feedback || {});
        setControls(false);
        answerBtn.hidden = true;
        skipBtn.hidden = true;

        if (data.finished) {
            completed = true;
            stopTimer();
            renderFinalResult(data.result);
        } else {
            pendingQuestion = data.next_question || "";
            pendingQuestionNumber = Number(data.question_number || 2);
            if (autoAdvance) {
                showQuestion(pendingQuestion, pendingQuestionNumber);
            } else {
                nextBtn.hidden = false;
                nextBtn.focus();
                qNo.textContent = "Ответ принят · следующий вопрос " + pendingQuestionNumber + " из " + totalQuestions;
            }
        }
    } catch (error) {
        showError(error.message || "Сейчас у нас временные неполадки. Попробуйте ещё раз позже.");
        setControls(true);
    } finally {
        requestInProgress = false;
    }
}

function addBreakdown(result) {
    var container = document.getElementById("answerBreakdown");
    container.textContent = "";
    (result.answers || []).forEach(function (item) {
        var row = document.createElement("div");
        row.className = "rec answer-review";
        var number = document.createElement("span");
        number.className = "rec-no";
        number.textContent = String(item.question_number).padStart(2, "0");
        var content = document.createElement("div");
        var title = document.createElement("h4");
        title.textContent = item.requirement + " · " + item.score + "/100";
        var question = document.createElement("p");
        question.textContent = item.question;
        var answerText = document.createElement("p");
        answerText.className = "answer-review-text";
        answerText.textContent = item.skipped ? "Ваш ответ: вопрос пропущен." : "Ваш ответ: " + (item.answer || "(пустой ответ)");
        var description = document.createElement("p");
        description.textContent = item.feedback;
        content.appendChild(title);
        content.appendChild(question);
        content.appendChild(answerText);
        content.appendChild(description);
        row.appendChild(number);
        row.appendChild(content);
        container.appendChild(row);
    });
}

var lastResult = null;

/* Текстовый отчёт тренировки для скачивания. */
function reportText(result) {
    var lines = ["Отчёт тренировки собеседования (Fitly)", ""];
    lines.push("Итог: " + result.score + "/100" + (result.rating ? " — " + result.rating : ""));
    if (result.recommendation) lines.push(result.recommendation);
    lines.push("");
    (result.answers || []).forEach(function (item) {
        lines.push("Вопрос " + item.question_number + ": " + item.question);
        lines.push("Требование: " + item.requirement);
        lines.push("Ответ: " + (item.skipped ? "(пропущен)" : item.answer));
        lines.push("Оценка: " + item.score + "/100" + (item.feedback ? ". " + item.feedback : ""));
        lines.push("");
    });
    if ((result.focus_areas || []).length) {
        lines.push("Что улучшить:");
        result.focus_areas.forEach(function (text) { lines.push("— " + text); });
        lines.push("");
    }
    if (result.notice) lines.push(result.notice);
    return lines.join("\n");
}

function renderFinalResult(result) {
    lastResult = result || null;
    if (!result) {
        showError("Четвёртый ответ принят, но сервер не вернул итоговый результат.");
        return;
    }
    questionPanel.hidden = true;
    timerPanel.hidden = true;
    resultPanel.hidden = false;
    document.getElementById("finalScore").textContent = result.score + "/100";
    document.getElementById("finalRating").textContent = result.rating || "Результат тренировки";
    document.getElementById("finalRecommendation").textContent = result.recommendation || "";

    var counts = document.getElementById("finalCounts");
    counts.textContent = "";
    var summary = result.summary || {};
    [
        ["Ответов", summary.answered || 0],
        ["Пропущено", summary.skipped || 0],
        ["Всего вопросов", summary.total_questions || totalQuestions]
    ].forEach(function (entry) {
        var item = document.createElement("div");
        item.className = "meter";
        var label = document.createElement("span");
        label.textContent = entry[0];
        var value = document.createElement("b");
        value.textContent = String(entry[1]);
        item.appendChild(label);
        item.appendChild(value);
        counts.appendChild(item);
    });

    addBreakdown(result);
    var focus = document.getElementById("focusAreas");
    focus.textContent = "";
    (result.focus_areas || []).forEach(function (text) {
        var li = document.createElement("li");
        li.textContent = text;
        focus.appendChild(li);
    });
    if (!focus.children.length) {
        var good = document.createElement("li");
        good.textContent = "Продолжайте готовить реальные примеры и измеримые результаты.";
        focus.appendChild(good);
    }
    document.getElementById("scoreMethod").textContent = result.score_method || "";
    document.getElementById("scoreNotice").textContent = result.notice || "";
    resultPanel.scrollIntoView({ block: "start", behavior: "smooth" });
}

answerBtn.addEventListener("click", function () { submitAnswer(false, false); });
skipBtn.addEventListener("click", function () { submitAnswer(true, false); });
nextBtn.addEventListener("click", function () {
    showQuestion(pendingQuestion, pendingQuestionNumber || 2);
});
startButton.addEventListener("click", startInterview);
jobSelect.addEventListener("change", function () { selectJob(jobSelect.value); });
document.getElementById("downloadReportBtn").addEventListener("click", function () {
    if (lastResult) window.Otclick.download("Отчёт_тренировки.txt", reportText(lastResult));
});
document.getElementById("restartBtn").addEventListener("click", function () {
    window.location.reload();
});

/* На каждый вопрос автоматически даётся 12 минут. По окончании сохраняется
   текущий текст и без дополнительного клика открывается следующий вопрос. */
var timerId = null;
var left = 12 * 60;
var timerEl = document.getElementById("timer");
function pad(n) { return String(n).padStart(2, "0"); }
function paintTimer() {
    timerEl.textContent = pad(Math.floor(left / 60)) + ":" + pad(left % 60);
}
function stopTimer() {
    if (timerId !== null) clearInterval(timerId);
    timerId = null;
    timerEl.classList.remove("is-running");
}
function resetTimer() {
    stopTimer();
    left = 12 * 60;
    paintTimer();
    timerEl.classList.remove("is-over");
    timerEl.classList.add("is-running");
    timerId = setInterval(function () {
        left = Math.max(0, left - 1);
        paintTimer();
        if (left <= 0) {
            stopTimer();
            timerEl.classList.add("is-over");
            submitAnswer(false, true);
        }
    }, 1000);
}

setControls(false);
loadVacancies();
})();
