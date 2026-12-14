(function () {
  "use strict";

  var API_URL = "/api/tracker/jobs";
  var STATUS_LABELS = {
    planned: "Планирую",
    sent: "Отклик отправлен",
    interview: "Интервью",
    result: "Результат"
  };
  var jobs = [];
  var dialog = document.getElementById("jobDialog");
  var form = document.getElementById("jobForm");
  var titleEl = document.getElementById("jobTitle");
  var companyEl = document.getElementById("jobCompany");
  var vacancyTextEl = document.getElementById("vacancyText");
  var resumeTextEl = document.getElementById("resumeText");
  var statusEl = document.getElementById("jobStatus");
  var resumePdfEl = document.getElementById("resumePdf");
  var vacancyPdfEl = document.getElementById("vacancyPdf");
  var resumePdfCurrent = document.getElementById("resumePdfCurrent");
  var vacancyPdfCurrent = document.getElementById("vacancyPdfCurrent");
  var errorEl = document.getElementById("jobError");
  var saveButton = document.getElementById("saveJob");
  var deleteButton = document.getElementById("deleteJob");
  var dialogTitle = document.getElementById("jobDialogTitle");
  var editIdEl = document.getElementById("jobId");
  var notice = document.getElementById("trackerNotice");
  var lastFocus = null;
  var draggedJobId = null;
  // Тексты, загруженные в форму из сохранённой карточки. Нужны, чтобы отличить «пользователь
  // сам стёр текст» от «текст не загрузился» и никогда не затирать сохранённое пустым значением.
  var loadedTexts = { vacancy_text: null, resume_text: null };

  function showNotice(message, kind) {
    if (!message) {
      notice.textContent = "";
      notice.hidden = true;
      notice.className = "tracker-notice";
      return;
    }
    notice.textContent = message;
    notice.className = "tracker-notice is-" + (kind || "success");
    notice.hidden = false;
  }

  async function request(url, options) {
    var response = await fetch(url, Object.assign({
      headers: { "Content-Type": "application/json" },
      cache: "no-store"
    }, options || {}));
    var payload = {};
    try { payload = await response.json(); } catch (_error) { /* empty response */ }
    if (!response.ok) {
      throw new Error(payload.error || "Не удалось выполнить запрос. Попробуйте ещё раз.");
    }
    return payload;
  }

  function formatDate(value) {
    if (!value) return "Дата не указана";
    var date = new Date(value);
    if (Number.isNaN(date.getTime())) return "Дата не указана";
    return new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" }).format(date);
  }

  function createJobCard(job) {
    var card = document.createElement("article");
    card.className = "job";
    card.draggable = true;
    card.dataset.jobId = job.id;
    card.setAttribute("aria-label", job.title + ", " + job.company + ". Нажмите, чтобы открыть, отредактировать или удалить вакансию; карточку также можно перетащить в другую категорию.");
    card.tabIndex = 0;
    var dragged = false;

    var handle = document.createElement("div");
    handle.className = "job-handle";
    handle.textContent = "⠿ Перетащить";
    handle.setAttribute("aria-hidden", "true");

    var title = document.createElement("b");
    title.className = "job-title";
    title.textContent = job.title;

    var company = document.createElement("p");
    company.className = "job-company";
    company.textContent = job.company;

    var documents = document.createElement("div");
    documents.className = "job-documents";
    if (job.has_resume_pdf) {
      var resumeLink = document.createElement("a");
      resumeLink.className = "job-document-link";
      resumeLink.href = API_URL + "/" + encodeURIComponent(job.id) + "/documents/resume";
      resumeLink.target = "_blank";
      resumeLink.rel = "noopener";
      resumeLink.textContent = "Резюме PDF";
      documents.appendChild(resumeLink);
    }
    if (job.has_vacancy_pdf) {
      var vacancyLink = document.createElement("a");
      vacancyLink.className = "job-document-link";
      vacancyLink.href = API_URL + "/" + encodeURIComponent(job.id) + "/documents/vacancy";
      vacancyLink.target = "_blank";
      vacancyLink.rel = "noopener";
      vacancyLink.textContent = "Вакансия PDF";
      documents.appendChild(vacancyLink);
    }

    var meta = document.createElement("div");
    meta.className = "job-meta";
    var statusText = document.createElement("span");
    statusText.textContent = STATUS_LABELS[job.status] || "Вакансия";
    var dateText = document.createElement("time");
    dateText.dateTime = job.created_at || "";
    dateText.textContent = formatDate(job.created_at);
    meta.appendChild(statusText);
    meta.appendChild(dateText);

    card.appendChild(handle);
    card.appendChild(title);
    card.appendChild(company);
    if (documents.children.length) card.appendChild(documents);
    card.appendChild(meta);

    card.addEventListener("click", function (event) {
      if (dragged || event.target.closest("a, button, input, select, textarea, label")) return;
      openDialog(job.status, job);
    });
    card.addEventListener("keydown", function (event) {
      if (event.target !== card || (event.key !== "Enter" && event.key !== " ")) return;
      event.preventDefault();
      openDialog(job.status, job);
    });
    card.addEventListener("dragstart", function (event) {
      if (event.target.closest("select, button, input, a")) {
        event.preventDefault();
        return;
      }
      dragged = true;
      draggedJobId = job.id;
      card.classList.add("is-dragging");
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", job.id);
    });
    card.addEventListener("dragend", function () {
      draggedJobId = null;
      card.classList.remove("is-dragging");
      window.setTimeout(function () { dragged = false; }, 0);
      document.querySelectorAll(".col.is-over").forEach(function (column) { column.classList.remove("is-over"); });
    });
    return card;
  }

  function render() {
    Object.keys(STATUS_LABELS).forEach(function (status) {
      var list = document.querySelector('[data-list="' + status + '"]');
      var count = document.querySelector('[data-count="' + status + '"]');
      if (!list || !count) return;
      list.replaceChildren();
      jobs.filter(function (job) { return job.status === status; }).forEach(function (job) {
        list.appendChild(createJobCard(job));
      });
      count.textContent = String(jobs.filter(function (job) { return job.status === status; }).length);
      if (!list.children.length) {
        var empty = document.createElement("p");
        empty.className = "job-empty";
        empty.textContent = "Пока нет вакансий";
        list.appendChild(empty);
      }
    });
  }

  async function loadJobs() {
    try {
      var payload = await request(API_URL, { method: "GET", headers: {} });
      jobs = Array.isArray(payload.jobs) ? payload.jobs : [];
      render();
      showNotice("");
    } catch (error) {
      showNotice(error.message, "error");
      Object.keys(STATUS_LABELS).forEach(function (status) {
        var list = document.querySelector('[data-list="' + status + '"]');
        var count = document.querySelector('[data-count="' + status + '"]');
        if (list) list.replaceChildren();
        if (count) count.textContent = "0";
      });
    }
  }

  function setCurrentDocumentHint(element, isUploaded, label) {
    element.textContent = isUploaded
      ? label + " уже прикреплён. Выберите новый PDF, чтобы заменить его."
      : "Документ пока не прикреплён.";
  }

  function validatePdfInput(input, label) {
    var file = input.files && input.files[0];
    if (!file) return null;
    if (!file.name.toLowerCase().endsWith(".pdf")) return label + ": выберите файл с расширением .pdf.";
    if (file.size > 10 * 1024 * 1024) return label + ": размер файла не должен превышать 10 МБ.";
    return null;
  }

  async function uploadSelectedDocuments(jobId) {
    var resumeFile = resumePdfEl.files && resumePdfEl.files[0];
    var vacancyFile = vacancyPdfEl.files && vacancyPdfEl.files[0];
    if (!resumeFile && !vacancyFile) return null;

    var body = new FormData();
    if (resumeFile) body.append("resume_pdf", resumeFile, resumeFile.name);
    if (vacancyFile) body.append("vacancy_pdf", vacancyFile, vacancyFile.name);

    var response = await fetch(API_URL + "/" + encodeURIComponent(jobId) + "/documents", {
      method: "POST",
      body: body,
      cache: "no-store"
    });
    var payload = {};
    try { payload = await response.json(); } catch (_error) { /* response may be empty */ }
    if (!response.ok) throw new Error(payload.error || "Не удалось загрузить PDF-документы.");
    return payload;
  }

  // Тексты в теле запроса. Поле из карточки, которое не загружалось в форму, не отправляется
  // вовсе; стёртый пользователем текст помечается clear_*, иначе сервер оставит сохранённое.
  function textPayload() {
    var body = {};
    [["vacancy_text", vacancyTextEl], ["resume_text", resumeTextEl]].forEach(function (pair) {
      var field = pair[0];
      var value = pair[1].value;
      if (editIdEl.value && loadedTexts[field] === null) return;
      body[field] = value;
      if (editIdEl.value && !value.trim() && loadedTexts[field] && loadedTexts[field].trim()) {
        body["clear_" + field] = true;
      }
    });
    return body;
  }

  function openDialog(status, job) {
    lastFocus = document.activeElement;
    form.reset();
    editIdEl.value = job ? job.id : "";
    titleEl.value = job ? job.title : "";
    companyEl.value = job ? job.company : "";
    loadedTexts.vacancy_text = job && typeof job.vacancy_text === "string" ? job.vacancy_text : null;
    loadedTexts.resume_text = job && typeof job.resume_text === "string" ? job.resume_text : null;
    vacancyTextEl.value = loadedTexts.vacancy_text || "";
    resumeTextEl.value = loadedTexts.resume_text || "";
    statusEl.value = (job && job.status) || status || "planned";
    setCurrentDocumentHint(resumePdfCurrent, Boolean(job && job.has_resume_pdf), "PDF резюме");
    setCurrentDocumentHint(vacancyPdfCurrent, Boolean(job && job.has_vacancy_pdf), "PDF вакансии");
    dialogTitle.textContent = job ? "Редактировать вакансию" : "Новая вакансия";
    saveButton.textContent = "Сохранить";
    errorEl.textContent = "Укажите должность и компанию, как в описании вакансии.";
    errorEl.classList.remove("is-shown");
    saveButton.disabled = false;
    deleteButton.hidden = !job;
    deleteButton.disabled = false;
    deleteButton.textContent = "Удалить";
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    titleEl.focus();
  }

  function closeDialog() {
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
    if (lastFocus && typeof lastFocus.focus === "function") lastFocus.focus();
  }

  async function saveJob(event) {
    if (event) event.preventDefault();
    var title = titleEl.value.trim();
    var company = companyEl.value.trim();
    var editingId = editIdEl.value;
    var resumePdfError = validatePdfInput(resumePdfEl, "Резюме");
    var vacancyPdfError = validatePdfInput(vacancyPdfEl, "Вакансия");
    var pdfError = resumePdfError || vacancyPdfError;
    if (!title || !company || pdfError) {
      errorEl.textContent = pdfError || "Укажите должность и компанию, как в описании вакансии.";
      errorEl.classList.add("is-shown");
      if (resumePdfError) resumePdfEl.focus();
      else if (vacancyPdfError) vacancyPdfEl.focus();
      else (title ? companyEl : titleEl).focus();
      return;
    }
    errorEl.classList.remove("is-shown");
    saveButton.disabled = true;
    saveButton.textContent = "Сохраняем…";

    var payload;
    try {
      if (editingId) {
        payload = await request(API_URL + "/" + encodeURIComponent(editingId), {
          method: "PATCH",
          body: JSON.stringify(Object.assign({ title: title, company: company, status: statusEl.value }, textPayload()))
        });
      } else {
        payload = await request(API_URL, {
          method: "POST",
          body: JSON.stringify(Object.assign({ title: title, company: company, status: statusEl.value }, textPayload()))
        });
      }
    } catch (error) {
      errorEl.textContent = error.message;
      errorEl.classList.add("is-shown");
      saveButton.disabled = false;
      saveButton.textContent = "Сохранить";
      return;
    }

    var savedJobId = editingId || (payload.job && payload.job.id);
    try {
      await uploadSelectedDocuments(savedJobId);
    } catch (uploadError) {
      closeDialog();
      await loadJobs();
      showNotice("Вакансия сохранена, но PDF не загрузился: " + uploadError.message, "error");
      saveButton.disabled = false;
      saveButton.textContent = "Сохранить";
      return;
    }

    closeDialog();
    await loadJobs();
    var hasSelectedDocuments = Boolean((resumePdfEl.files && resumePdfEl.files.length) || (vacancyPdfEl.files && vacancyPdfEl.files.length));
    showNotice(hasSelectedDocuments ? "Изменения сохранены, PDF-документы прикреплены к карточке." : "Изменения сохранены.", "success");
    saveButton.disabled = false;
    saveButton.textContent = "Сохранить";
  }

  async function deleteJob() {
    var jobId = editIdEl.value;
    var job = jobs.find(function (item) { return item.id === jobId; });
    if (!jobId || !job) return;
    var question = "Удалить вакансию «" + job.title + "»? Прикреплённые PDF удалятся вместе с ней. Результаты анализа останутся в истории.";
    if (!window.confirm(question)) return;

    deleteButton.disabled = true;
    saveButton.disabled = true;
    deleteButton.textContent = "Удаляем…";
    try {
      await request(API_URL + "/" + encodeURIComponent(jobId), { method: "DELETE" });
    } catch (error) {
      errorEl.textContent = error.message;
      errorEl.classList.add("is-shown");
      deleteButton.disabled = false;
      saveButton.disabled = false;
      deleteButton.textContent = "Удалить";
      return;
    }
    jobs = jobs.filter(function (item) { return item.id !== jobId; });
    lastFocus = document.getElementById("addJobBtn");
    closeDialog();
    render();
    showNotice("Вакансия «" + job.title + "» удалена.", "success");
  }

  async function moveJob(jobId, nextStatus) {
    var job = jobs.find(function (item) { return item.id === jobId; });
    if (!job || !STATUS_LABELS[nextStatus] || job.status === nextStatus) return;
    try {
      var payload = await request(API_URL + "/" + encodeURIComponent(jobId), {
        method: "PATCH",
        body: JSON.stringify({ status: nextStatus })
      });
      jobs = jobs.map(function (item) { return item.id === jobId ? payload.job : item; });
      render();
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  document.querySelectorAll("[data-dropzone]").forEach(function (column) {
    column.addEventListener("dragover", function (event) {
      if (!draggedJobId) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      column.classList.add("is-over");
    });
    column.addEventListener("dragleave", function (event) {
      if (!column.contains(event.relatedTarget)) column.classList.remove("is-over");
    });
    column.addEventListener("drop", function (event) {
      event.preventDefault();
      column.classList.remove("is-over");
      var jobId = draggedJobId || event.dataTransfer.getData("text/plain");
      var nextStatus = column.dataset.dropzone;
      if (jobId) moveJob(jobId, nextStatus);
    });
  });

  document.getElementById("addJobBtn").addEventListener("click", function () { openDialog("planned", null); });
  document.querySelectorAll(".col-add").forEach(function (button) {
    button.addEventListener("click", function () { openDialog(button.dataset.status, null); });
  });
  document.getElementById("cancelJob").addEventListener("click", closeDialog);
  deleteButton.addEventListener("click", deleteJob);
  form.addEventListener("submit", saveJob);
  dialog.addEventListener("click", function (event) { if (event.target === dialog) closeDialog(); });
  dialog.addEventListener("cancel", function () {
    if (lastFocus && typeof lastFocus.focus === "function") setTimeout(function () { lastFocus.focus(); }, 0);
  });

  loadJobs();
})();
