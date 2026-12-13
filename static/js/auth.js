/* Авторизация на страницах продукта:
   1) показывает в шапке имя пользователя и одну кнопку «Выйти» или «Войти»;
   2) ответ API 401 ведёт на страницу входа, кроме импорта с несохранённым текстом. */
(function () {
"use strict";
var LOGIN_URL = "/login.html";

function goToLogin() {
  writeCachedUser(null);
  var next = window.location.pathname;
  window.location.assign(LOGIN_URL + "?next=" + encodeURIComponent(next));
}

var originalFetch = window.fetch.bind(window);
window.fetch = function (input, init) {
  return originalFetch(input, init).then(function (response) {
    var url = typeof input === "string" ? input : (input && input.url) || "";
    var isAuthCall = url.indexOf("/api/auth/") !== -1;
    if (response.status === 401 && url.indexOf("/api/") !== -1 && !isAuthCall && url !== "/api/hh/vacancy") goToLogin();
    return response;
  });
};

function makeLink(text, href, className) {
  var link = document.createElement("a");
  link.className = className;
  link.href = href;
  link.textContent = text;
  return link;
}

/* Последний известный пользователь хранится в localStorage, чтобы на следующей странице
   нарисовать шапку сразу, до ответа /api/auth/me. Иначе имя и «Выйти» появлялись бы
   через 30–150 мс после загрузки и сдвигали меню влево: шапка дёргалась на каждом переходе.
   Сервер остаётся главным: ответ /api/auth/me исправляет шапку и кэш, если они разошлись. */
var USER_CACHE_KEY = "fitly_header_user";

function readCachedUser() {
  try {
    var raw = window.localStorage.getItem(USER_CACHE_KEY);
    if (!raw) return null;            /* кэша нет: считаем гостем, кнопка «Войти» */
    var data = JSON.parse(raw);
    return data && data.email ? { name: String(data.name || ""), email: String(data.email) } : null;
  } catch (_error) {
    return null;
  }
}

function writeCachedUser(user) {
  try {
    if (user && user.email) {
      window.localStorage.setItem(USER_CACHE_KEY, JSON.stringify({ name: user.name || "", email: user.email }));
    } else {
      window.localStorage.removeItem(USER_CACHE_KEY);
    }
  } catch (_error) { /* приватный режим: шапка просто дорисуется после ответа сервера */ }
}

function userKey(user) {
  return user ? (user.name || "") + "\n" + user.email : "";
}

function logout() {
  writeCachedUser(null);
  originalFetch("/api/auth/logout", { method: "POST", credentials: "same-origin" })
    .finally(function () { window.location.assign("/index.html"); });
}

/* Кнопка «Начать анализ» остаётся; слева от неё появляется имя и «Выйти» или «Войти».
   Кнопка одна на все ширины экрана: на мобильных css/auth.css оставляет
   в .nav-cta только её, пряча «Начать анализ» и имя.
   Блок один: при повторном вызове он перерисовывается на месте, а не добавляется заново. */
var renderedKey = null;

function renderUser(user, animate) {
  var slot = document.querySelector(".nav-cta");
  if (!slot) return;
  var key = userKey(user);
  if (key === renderedKey) return;   /* ничего не изменилось: шапку не трогаем */
  renderedKey = key;
  var box = slot.querySelector(".nav-user");
  if (!box) {
    box = document.createElement("div");
    box.className = "nav-user";
    slot.insertBefore(box, slot.firstChild);
  }
  box.textContent = "";

  if (user) {
    var name = makeLink(user.name || user.email, "/dashboard.html", "nav-user-name");
    name.title = "Открыть личный кабинет · " + user.email;
    var button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-primary btn-sm";
    button.textContent = "Выйти";
    button.title = "Выйти из аккаунта " + user.email;
    button.addEventListener("click", logout);
    box.appendChild(name);
    box.appendChild(button);
  } else {
    box.appendChild(makeLink("Войти", LOGIN_URL, "btn btn-ghost btn-sm"));
  }
  if (animate && window.Otclick && window.Otclick.replay) window.Otclick.replay(box, "is-entering");
}

/* Скрипт подключён в конце body: шапка уже разобрана, и блок рисуется до первой отрисовки страницы. */
renderUser(readCachedUser(), false);

originalFetch("/api/auth/me", { credentials: "same-origin", cache: "no-store" })
  .then(function (response) {
    if (response.ok) return response.json();
    if (response.status === 401) return { user: null };
    throw new Error("auth/me " + response.status);  /* сбой сервера: оставляем шапку из кэша */
  })
  .then(function (data) {
    var user = data && data.user ? data.user : null;
    window.Otclick = window.Otclick || {};
    window.Otclick.user = user;
    writeCachedUser(user);
    renderUser(user, true);
  })
  .catch(function () {});

})();
