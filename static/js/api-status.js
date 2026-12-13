(function () {
"use strict";

var target = document.getElementById("apiStatus");
if (!target) return;

fetch("/api/status", { cache: "no-store" })
    .then(function (response) {
        if (!response.ok) throw new Error("Статус сервера недоступен.");
        return response.json();
    })
    .then(function (data) {
        target.textContent = data.api_configured
            ? "ИИ-сервис настроен."
            : "Сейчас у нас временные неполадки. Попробуйте ещё раз позже.";
    })
    .catch(function () {
        target.textContent = "Сейчас у нас временные неполадки. Попробуйте ещё раз позже.";
    });
})();
