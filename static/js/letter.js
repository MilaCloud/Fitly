(function () {
"use strict";
var jobSelect = document.getElementById("letterJob");
var jobHint = document.getElementById("letterJobHint");
var roleInput = document.getElementById("letterRole");
var companyInput = document.getElementById("letterCompany");
var toneSelect = document.getElementById("letterTone");
var gapSelect = document.getElementById("letterGap");
var letterBtn = document.getElementById("letterBtn");
var modeHint = document.getElementById("letterMode");
var errorBox = document.getElementById("letterError");
var warningsBox = document.getElementById("letterWarnings");
var out = document.getElementById("letterOut");
var meta = document.getElementById("letterMeta");
var copyBtn = document.getElementById("copyBtn");
var downloadBtn = document.getElementById("downloadLetterBtn");
var lastLetterTitle = "";
var selectedJobKey = "fitly_interview_job_id";
var jobsById = {};
var busy = false;

function showError(message) {
    errorBox.textContent = message || "";
    errorBox.classList.toggle("is-shown", Boolean(message));
}

function showWarnings(list) {
    warningsBox.replaceChildren();
    (list || []).forEach(function (text) {
        var item = document.createElement("li");
        item.textContent = text;
        warningsBox.appendChild(item);
    });
    warningsBox.hidden = !warningsBox.children.length;
}

function formatDate(value) {
    var date = new Date(value);
    if (isNaN(date.getTime())) return "";
    return date.toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
}

function updateButton() {
    var job = jobsById[jobSelect.value];
    letterBtn.disabled = busy || !job || !job.has_analysis;
}

function selectJob(jobId) {
    var job = jobsById[jobId];
    showError("");
    if (!job) {
        roleInput.value = "";
        companyInput.value = "";
        jobHint.textContent = "Нужна вакансия, для которой уже выполнен анализ резюме.";
    } else {
        roleInput.value = job.title || "";
        companyInput.value = job.company || "";
        jobHint.textContent = job.has_analysis
            ? "Письмо соберётся по последнему анализу этой вакансии."
            : "Для этой вакансии ещё нет анализа. Выполните его на странице «Анализ резюме».";
    }
    updateButton();
}

async function loadJobs() {
    var placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Выберите вакансию";
    jobSelect.replaceChildren(placeholder);
    try {
        var response = await fetch("/api/tracker/jobs", { method: "GET", cache: "no-store" });
        var payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "Не удалось загрузить вакансии из трекера.");
        var jobs = Array.isArray(payload.jobs) ? payload.jobs : [];
        jobs.forEach(function (job) {
            jobsById[job.id] = job;
            var option = document.createElement("option");
            option.value = job.id;
            option.textContent = job.title + " — " + job.company + (job.has_analysis ? "" : " (сначала нужен анализ)");
            jobSelect.appendChild(option);
        });
        if (!jobs.length) {
            jobHint.textContent = "В трекере пока нет вакансий. Выполните анализ резюме: вакансия появится в трекере автоматически.";
            return;
        }
        var storedJobId = "";
        try { storedJobId = sessionStorage.getItem(selectedJobKey) || ""; } catch (_error) { /* ignore */ }
        var preferred = jobs.find(function (job) { return job.id === storedJobId && job.has_analysis; })
            || jobs.find(function (job) { return job.has_analysis; });
        if (preferred) {
            jobSelect.value = preferred.id;
            selectJob(preferred.id);
        } else {
            jobHint.textContent = "Для вакансий из трекера ещё нет анализа. Откройте «Анализ резюме» и выполните анализ вакансии.";
        }
    } catch (error) {
        jobHint.textContent = "Не удалось получить список вакансий.";
        showError(error.message || "Не удалось загрузить вакансии.");
    }
}

async function generate() {
    var jobId = jobSelect.value;
    if (!jobsById[jobId]) {
        showError("Выберите вакансию с сохранённым анализом.");
        return;
    }
    showError("");
    busy = true;
    updateButton();
    letterBtn.textContent = "Собираем письмо…";
    try {
        var response = await fetch("/api/letter", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                job_id: jobId,
                title: roleInput.value.trim(),
                company: companyInput.value.trim(),
                tone: toneSelect.value,
                mention_gap: gapSelect.value !== "no"
            })
        });
        var data = {};
        try { data = await response.json(); } catch (_error) { /* empty response */ }
        if (!response.ok || data.error) throw new Error(data.error || "Не удалось сформировать письмо.");
        out.value = data.letter;
        window.Otclick.replay(out, "is-ready");
        var parts = ["Черновик сформирован", data.char_count + " символов"];
        var analyzed = formatDate(data.analyzed_at);
        if (analyzed) parts.push("анализ от " + analyzed);
        meta.textContent = parts.join(" · ");
        modeHint.textContent = data.notice || "";
        showWarnings(data.warnings);
        copyBtn.disabled = false;
        downloadBtn.disabled = false;
        lastLetterTitle = (data.job && data.job.title) || "";
    } catch (error) {
        showError(error.message || "Не удалось сформировать письмо.");
    } finally {
        busy = false;
        letterBtn.textContent = "Сформировать письмо";
        updateButton();
    }
}

jobSelect.addEventListener("change", function () { selectJob(jobSelect.value); });
letterBtn.addEventListener("click", generate);
copyBtn.addEventListener("click", function () {
    var done = function () {
        copyBtn.textContent = "Скопировано";
        setTimeout(function () { copyBtn.textContent = "Скопировать текст"; }, 1800);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(out.value).then(done, function () {});
    } else {
        var r = document.createRange(); out.focus(); out.select();
        var s = window.getSelection(); s.removeAllRanges(); s.addRange(r); done();
    }
});
downloadBtn.addEventListener("click", function () {
    window.Otclick.download("Письмо_" + window.Otclick.safeFileName(lastLetterTitle) + ".txt", out.value);
});
loadJobs();
})();
