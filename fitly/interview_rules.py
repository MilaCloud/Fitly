"""Локальный тренажёр. Эвристика оценивает структуру, а не достоверность ответа."""
import re

from .analysis.text import has_term, norm
from .analysis.vocabulary import SKILLS

# В каждом наборе: теория, сравнение, ситуация и задача.
_TOPICS = {
    "SQL": (
        "В чём разница между WHERE и HAVING при группировке строк SQL?",
        "Чем отличается COUNT(*) от COUNT(column) при наличии NULL?",
        "Что вернёт LEFT JOIN для строки слева без совпадений справа?",
        "Как написать SQL-запрос для поиска повторяющихся email в таблице users?",
    ),
    "Apache Airflow": (
        "Для чего нужен параметр catchup у DAG в Apache Airflow?",
        "В чём разница между повторной попыткой задачи и новым запуском DAG в Airflow?",
        "Что произойдёт при включении ежедневного DAG с прошлой датой начала и catchup=True?",
        "Как настроить catchup у DAG, чтобы пропустить прошлые интервалы?",
    ),
    "Python": (
        "Как работает генератор Python при вызове next()?",
        "Чем отличается список Python от кортежа с точки зрения изменения элементов?",
        "Что произойдёт с event loop, если в async-функции Python вызвать time.sleep(1)?",
        "Как написать выражение Python для получения уникальных элементов списка целых чисел?",
    ),
    "Docker": (
        "Для чего нужен слой образа Docker?",
        "В чём разница между CMD и ENTRYPOINT в Dockerfile?",
        "Что произойдёт с контейнером Docker после выхода его основного процесса?",
        "Как проверить код завершения остановленного контейнера Docker?",
    ),
}
_GENERIC = (
    "Какой основной принцип лежит в основе темы «{}»?",
    "В чём разница между двумя способами решения задачи по теме «{}»?",
    "Какие данные помогут выявить причину неверного результата в задаче по теме «{}»?",
    "Как проверить результат работы по требованию «{}»?",
)


def make_questions(requirements, kinds):
    questions = []
    for index, kind in enumerate(kinds):
        requirement = requirements[index % len(requirements)]["text"]
        variants = next((items for key, items in _TOPICS.items() if has_term(requirement, SKILLS[key])), _GENERIC)
        topic = re.sub(r"\s+", " ", requirement.replace("?", "")).strip()[:65]
        questions.append({"text": variants[index].format(topic), "requirement": requirement, "kind": kind})
    return questions


def evaluate_structure(answer, question):
    text = norm(answer)
    terms = set(re.findall(r"[a-zа-я0-9+#]{3,}", norm(question["requirement"] + " " + question["text"])))
    terms -= {"как", "что", "при", "для", "или", "его", "если", "чем", "работы", "между", "теме"}
    words = set(re.findall(r"[a-zа-я0-9+#]{3,}", text))
    signals = [
        (bool(terms & words), "Есть связь с темой", "Назовите ключевое понятие из вопроса."),
        (len(words) >= 6, "Есть развёрнутое объяснение", "Уточните суть решения."),
        (bool(re.search(r"потому|поэтому|так как|если|чтобы|следовательно|из-за", text)),
         "Есть пояснение причин или условий", "Объясните причину или условие применения."),
        (bool(re.search(r"например|пример|\d|[=()]|\b(?:select|from|where|def|return)\b", text)),
         "Есть признаки примера", "Добавьте короткий пример или команду."),
    ]
    strengths = [positive for found, positive, _ in signals if found]
    improvements = [tip for found, _, tip in signals if not found]
    return {
        "score": 25 * len(strengths), "level": "Структура ответа",
        "feedback": "Фактическая точность не проверялась. " + (improvements or strengths)[0],
        "strengths": strengths, "improvements": improvements, "skipped": False, "evaluation_mode": "rules",
    }
