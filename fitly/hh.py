"""Ссылка на вакансию и преобразование полей JSON API HH в простой текст."""
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit


_VACANCY_PATH = re.compile(r"/vacancy/([0-9]+)/?")
_BAD_URL_CHAR = re.compile(r'[\s\x00-\x1f\x7f-\x9f\\<>"`{}|^]|%(?![0-9a-fA-F]{2})')


def vacancy_id(url: object) -> str:
    """Не допускаем учётные данные, порты и поддомены. В сеть уходит только ID."""
    if not isinstance(url, str) or len(url) > 4096 or _BAD_URL_CHAR.search(url):
        raise ValueError("Вставьте корректную ссылку на вакансию с hh.ru.")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError("Некорректная ссылка на вакансию.") from exc
    if parts.scheme != "https" or parts.netloc.lower() not in {"hh.ru", "www.hh.ru"}:
        raise ValueError("Нужна ссылка с https://hh.ru или https://www.hh.ru.")
    match = _VACANCY_PATH.fullmatch(parts.path)
    if not match:
        raise ValueError("Нужна ссылка на вакансию с числовым ID, например https://hh.ru/vacancy/123456789.")
    return match[1]


class _Description(HTMLParser):
    """Обрабатывает только значение из API; не выполняет разметку и не открывает ссылки."""

    _skip = {"script", "style", "head", "template", "noscript", "iframe", "object", "svg", "canvas", "form", "button", "textarea"}
    _paragraph = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "section", "article", "pre"}
    _line = {"div", "hr", "tr", "dl", "dt", "dd", "header", "footer"}

    def __init__(self):
        super().__init__()
        self.fragments: list[str] = []
        self.hidden: list[str] = []
        self.lists: list[int | None] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._skip:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag in {"ul", "ol"}:
            start = dict(attrs).get("start") or ""
            counter = int(start) if re.fullmatch(r"[0-9]{1,9}", start) else 1
            self.lists.append(counter if tag == "ol" else None)
            self.fragments.append("\n")
        elif tag == "li":
            counter = self.lists[-1] if self.lists else None
            marker = "•" if counter is None else f"{counter}."
            if counter is not None:
                self.lists[-1] = counter + 1
            self.fragments.append("\n" + marker + " ")
        elif tag in self._paragraph:
            self.fragments.append("\n" if self.lists else "\n\n")
        elif tag in self._line or tag == "br":
            self.fragments.append("\n")
        elif tag in {"td", "th"}:
            self.fragments.append(" ")

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden[-1] == tag:
                self.hidden.pop()
            return
        if tag in {"ul", "ol"} and self.lists:
            self.lists.pop()
        if tag in self._paragraph and not self.lists:
            self.fragments.append("\n\n")
        elif tag in self._line or tag in {"ul", "ol", "li"}:
            self.fragments.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.fragments.append(data)

    def text(self) -> str:
        text = "".join(self.fragments).replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u200b\ufeff]", "", text)
        text = re.sub(r"[^\S\n]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        # В описании HH встречаются пункты вида <li><p>текст</p></li>.
        text = re.sub(r"(?m)^(•|[0-9]+\.)\n+", r"\1 ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return re.sub(r"\n\n(?=(?:•|[0-9]+\.) )", "\n", text)


def plain_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    # Повторный проход для экранированных тегов; обычные сравнения вроде «x < 5» остаются текстом.
    for _ in range(2):
        parser = _Description()
        parser.feed(value)
        parser.close()
        if parser.hidden:
            raise ValueError("В описании не закрыт служебный блок.")
        value = parser.text()
        value.encode("utf-8")  # Не допускаем одиночные суррогаты из JSON до отправки ответа.
        if not re.search(r"<(?:/?[a-zA-Z][^<>]*>|[!?])", value):
            return value
    raise ValueError("Не удалось очистить описание от разметки.")


def _name(item: object) -> str:
    return " ".join(plain_text(item.get("name")).split()) if isinstance(item, dict) else ""


def vacancy_fields(data: dict) -> dict:
    title = _name(data)
    company = _name(data.get("employer"))
    description = plain_text(data.get("description"))
    if not title or not description:
        raise ValueError("Нет должности или описания.")
    raw_skills = data.get("key_skills") or []
    if not isinstance(raw_skills, list):
        raise ValueError("Некорректные навыки.")
    skills = [name for item in raw_skills if (name := _name(item))]
    # Подписи совместимы с tracker_fields_from_vacancy.
    header = "Должность: " + title
    if company:
        header += "\nКомпания: " + company
    blocks = [header, description]
    if skills:
        blocks.append("Ключевые навыки: " + ", ".join(skills))
    return {"id": data["id"], "title": title, "company": company or None,
            "description": description, "skills": skills, "text": "\n\n".join(blocks)}
