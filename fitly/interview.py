#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Логика тренировки собеседования Fitly.

Модуль не зависит от веб-фреймворка: его можно импортировать из app.py,
использовать отдельно и покрывать тестами. В одной сессии задаётся ровно
четыре разных вопроса. После ответа на четвёртый вопрос сессия завершается.

Вопросы и оценка ответов всегда формируются ИИ. Локального режима
и подстановки заранее подготовленных вопросов в тренажёре нет.
Это учебная обратная связь, а не автоматическое решение о найме.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

from . import api_client

logger = logging.getLogger(__name__)

QUESTIONS_PER_SESSION = 4
QUESTION_GENERATION_ATTEMPTS = 3
SESSION_TTL_SECONDS = 60 * 60
MAX_SESSIONS = 256
MAX_SESSIONS_PER_USER = 5

# Сессия строится вокруг проверяемых профессиональных знаний и задач,
# а не вокруг поведенческих вопросов о личном опыте.
QUESTION_KINDS = ("theory", "comparison", "scenario", "task")

_GENERIC_SOFT_SKILL_RE = re.compile(
    r"расскажите\s+(?:о\s+)?(?:вашем|своем|своём|личном)\s+опыт|"
    r"как\s+именно\s+вы\s+были\s+вовлеч|"
    r"за\s+что\s+вы\s+отвечали\s+лично|"
    r"ваш\s+типичн\w*\s+процесс|"
    r"как\s+вы\s+подходите\s+к|"
    r"как\s+бы\s+вы\s+подошли\s+к\s+(?:этой\s+)?задач|"
    r"опишите\s+(?:ваш|свой)\s+подход|"
    r"какие\s+задачи\s+вы\s+решали|"
    r"с\s+чего\s+вы\s+начнете|с\s+чего\s+начать\s+работу|"
    r"какой\s+результат\s+вы\s+получили|"
    r"как\s+вы\s+подтвердите\s+свой\s+уровень|"
    r"что\s+сделали\s+лично\s+вы|"
    r"какие\s+у\s+вас\s+(?:сильные|слабые)\s+стороны|"
    r"почему\s+вы\s+хотите\s+работать|"
    r"что\s+вас\s+мотивирует",
    re.I,
)

# Составным считается только вопрос с явным вторым самостоятельным действием.
# Сам по себе союз «и» допустим в названиях технологий и при сравнении.
_SECOND_ACTION_RE = re.compile(
    r"\bи\s+(?:как|почему|зачем|что|какие|какой|какое|чем|где|когда|сколько|"
    r"каким\s+образом|объясните|объясни|назовите|напишите|сравните|"
    r"покажите|приведите|выберите|укажите|рассчитайте|вычислите|"
    r"настройте|настроить|создайте|создать|реализуйте|реализовать|"
    r"проверьте|проверить|исправьте|исправить)\b|"
    r"\bа\s+(?:как|почему|зачем|что|какие|какой|какое|чем|где|когда|сколько|"
    r"каким\s+образом|объясните|объясни|назовите|напишите|сравните|"
    r"покажите|приведите|выберите|укажите|рассчитайте|вычислите|"
    r"настройте|настроить|создайте|создать|проверьте|проверить)\b|"
    r"\bа\s+также\s+(?:объясните|объясни|назовите|напишите|сравните|"
    r"покажите|приведите|выберите|укажите|рассчитайте|вычислите|"
    r"настройте|настроить|создайте|создать|проверьте|проверить)\b",
    re.I,
)


def _question_validation_error(question: str) -> Optional[str]:
    """Возвращает конкретную причину отказа или None для корректного вопроса."""
    clean = re.sub(r"\s+", " ", str(question or "")).strip()
    if not clean:
        return "пустой вопрос"
    if len(clean) < 10 or len(clean) > 240:
        return "длина вопроса должна быть от 10 до 240 символов"
    if clean.count("?") != 1:
        return "в вопросе должен быть ровно один знак вопроса"
    if not clean.endswith("?"):
        return "вопрос должен заканчиваться знаком вопроса"
    if len(clean.split()) > 36:
        return "вопрос слишком длинный: больше 36 слов"
    if _GENERIC_SOFT_SKILL_RE.search(clean):
        return "вопрос о личном опыте или soft skills, а не о профессиональных знаниях"
    if _SECOND_ACTION_RE.search(clean):
        return "в вопросе обнаружено второе самостоятельное задание; оставь только одно действие"
    return None


def _is_concrete_question(question: str) -> bool:
    """Проверяет форму вопроса, не отбрасывая технические формулировки из-за словаря."""
    return _question_validation_error(question) is None


def _normalise(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").lower().replace("ё", "е")).strip()

def _clean_requirements(requirements: Iterable[Any]) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    seen = set()
    priority = {"missing": 0, "partial": 1, "covered": 2}

    for item in requirements:
        if isinstance(item, dict):
            text = str(item.get("requirement") or item.get("text") or "").strip()
            status = str(item.get("status") or "").strip().lower()
            weight = item.get("weight", 1.0)
        else:
            text, status, weight = str(item).strip(), "", 1.0
        key = _normalise(text)
        if len(key) < 2 or key in seen:
            continue
        seen.add(key)
        try:
            numeric_weight = float(weight)
        except (TypeError, ValueError):
            numeric_weight = 1.0
        cleaned.append({
            "text": text,
            "status": status,
            "weight": numeric_weight if numeric_weight > 0 else 1.0,
            "priority": priority.get(status, 3),
        })

    cleaned.sort(key=lambda row: (row["priority"], -row["weight"]))
    return cleaned


def _make_questions_with_ai(requirements: List[Dict[str, Any]], session_number: int):
    """Генерирует и проверяет вопросы ИИ; локальные заготовки не используются."""
    instructions = """Ты — технический интервьюер и эксперт в профессиональной области вакансии. Ты НЕ HR.

Твоя задача — самостоятельно придумать ровно четыре разных НОВЫХ вопроса по переданным требованиям вакансии. Сгенерируй ровно четыре разных вопроса. Не используй готовые списки, шаблонные вопросы или вопросы о биографии кандидата. НЕ задавай вопросы про личный опыт и soft skills. Каждый вопрос должен проверять конкретное профессиональное знание или практический навык, а не личный опыт.

Верни только JSON-объект с ключом questions — массив ровно из 4 объектов:
- requirement_index: целый индекс требования из входного массива;
- question: один вопрос на русском языке, заканчивающийся одним знаком вопроса;
- kind: строго одно из значений theory, comparison, scenario, task.

Сформируй ровно по одному вопросу каждого типа:
1. theory — проверить конкретное понятие, правило, механизм или поведение технологии;
2. comparison — сравнить два конкретных инструмента, оператора, метода или режима по одному основному различию;
3. scenario — описать короткую техническую ситуацию и спросить только об одном: ожидаемом поведении, вероятной причине ИЛИ одном способе исправления;
4. task — дать небольшую рабочую задачу с одним действием: выбрать/составить запрос, команду, формулу, вычислить или предсказать результат.

ТРЕБОВАНИЯ К КАЧЕСТВУ:
- Привязывай каждый вопрос к конкретному требованию вакансии. По возможности называй в вопросе саму технологию, инструмент или термин.
- Если требование широкое (например, Python, SQL, PostgreSQL, Docker, Apache Airflow), выбери конкретную тему внутри него. Не спрашивай определение всей широкой области.
- Формулируй естественно. Не пытайся механически вставить в каждый вопрос слова «объясните», «сравните» или «приведите пример».
- Каждый вопрос должен содержать только одно самостоятельное задание. Не соединяй два вопроса конструкциями вроде «что произойдёт и как это исправить?» или «как настроить и как проверить?».
- Союзы внутри названий технологий и обычных сравнительных формулировок допустимы; не добавляй второе действие.
- Вопрос может начинаться с «Что», «Как», «Почему», «В каком случае», «Чем отличается», «Какой запрос» и другими естественными формами.
- Вопрос должен быть конкретным и таким, чтобы кандидат мог ответить за 1–5 предложений.
- Запрещены вопросы о личном опыте, soft skills, мотивации, сильных и слабых сторонах, стиле работы или личном вкладе.
- Не задавай общие формулировки «Какие задачи вы решали?», «С чего начнёте?», «Как бы вы подошли к задаче?» без конкретной технологии и технического результата.
- Не выдумывай требования или возможности инструментов, которых нет во входных данных.
- Все четыре вопроса должны отличаться по смыслу и иметь разные значения kind.

Примеры формы (не копируй дословно, придумай вопросы под входные требования):
- theory: «Что возвращает оператор COALESCE в PostgreSQL, если первый аргумент равен NULL?»
- comparison: «Чем INNER JOIN отличается от LEFT JOIN, если во второй таблице нет совпадения?»
- scenario: «Что произойдёт с запуском DAG Airflow при catchup=True и start_date в прошлом?»
- task: «Какой SQL-запрос выберет из таблицы orders заказы дороже 1000 рублей?»

Если переданы correction_instructions и previous_generation, исправь ошибки предыдущего результата и верни полностью новый корректный массив из четырёх вопросов. Не повторяй вопросы, отмеченные в замечаниях.

Номер тренировки: {session_number}. Меняй конкретные подтемы между тренировками, сохраняя связь с требованиями вакансии.""".format(session_number=session_number)
    base_payload = {
        "requirements": [
            {"text": item["text"], "status": item.get("status", ""), "weight": item.get("weight", 1)}
            for item in requirements
        ],
        "session_number": session_number,
    }

    last_error = None
    correction = ""
    previous_generation = None
    for attempt in range(1, QUESTION_GENERATION_ATTEMPTS + 1):
        payload = dict(base_payload)
        if correction:
            payload["correction_instructions"] = correction
            payload["previous_generation"] = previous_generation

        try:
            response = api_client.complete_json(instructions, payload, max_output_tokens=2600)
        except api_client.APIClientError:
            # Ошибка провайдера, сети или ключа — не ошибка качества генерации.
            # Не отправляем повторные платные запросы и не включаем локальный режим.
            raise
        except Exception as exc:
            raise api_client.APIClientError("Не удалось связаться с ИИ для генерации вопросов.") from exc

        try:
            raw_questions = response.get("questions") if isinstance(response, dict) else None
            if not isinstance(raw_questions, list) or len(raw_questions) != QUESTIONS_PER_SESSION:
                raise api_client.APIClientError("Модель не вернула ровно четыре вопроса.")

            result = []
            seen_questions = set()
            seen_kinds = set()
            for item in raw_questions:
                if not isinstance(item, dict):
                    raise api_client.APIClientError("Некорректный формат вопроса.")
                try:
                    requirement_index = int(item.get("requirement_index"))
                except (TypeError, ValueError):
                    raise api_client.APIClientError("Модель вернула неизвестное требование.")
                if requirement_index < 0 or requirement_index >= len(requirements):
                    raise api_client.APIClientError("Вопрос ссылается на неизвестное требование.")

                question_text = re.sub(r"\s+", " ", str(item.get("question") or "")).strip()
                key = _normalise(question_text)
                if key in seen_questions:
                    raise api_client.APIClientError("Модель повторила один и тот же вопрос.")
                validation_error = _question_validation_error(question_text)
                if validation_error:
                    raise api_client.APIClientError(
                        "Вопрос %r отклонён: %s." % (question_text[:240], validation_error)
                    )

                kind = str(item.get("kind") or "").strip().lower()
                if kind not in QUESTION_KINDS:
                    raise api_client.APIClientError("Модель вернула неподдерживаемый тип вопроса.")
                if kind in seen_kinds:
                    raise api_client.APIClientError("Модель повторила тип вопроса.")

                seen_questions.add(key)
                seen_kinds.add(kind)
                result.append({
                    "text": question_text,
                    "requirement": requirements[requirement_index]["text"],
                    "kind": kind,
                })

            if seen_kinds != set(QUESTION_KINDS):
                raise api_client.APIClientError("Не представлены все четыре типа проверки знаний.")
            logger.info("ИИ сформировал четыре уникальных вопроса (попытка %s).", attempt)
            return result, True, ""
        except api_client.APIClientError as exc:
            last_error = exc
            previous_generation = response
            logger.warning(
                "ИИ сгенерировал некорректные вопросы (попытка %s/%s): %s",
                attempt,
                QUESTION_GENERATION_ATTEMPTS,
                exc,
            )
            correction = (
                "Проверка отклонила предыдущий результат по конкретной причине: %s. "
                "Исправь именно эту проблему. Верни четыре НОВЫХ уникальных вопроса, "
                "по одному kind: theory, comparison, scenario, task. Каждый вопрос должен "
                "проверять конкретную технологию или профессиональный навык из требований, "
                "содержать ровно один знак вопроса и одно самостоятельное задание. "
                "Не повторяй отклонённую формулировку. Не добавляй второе действие через "
                "«и как», «и почему» или «а также»."
            ) % exc

    raise api_client.APIClientError(
        "ИИ не смог сформировать четыре корректных вопроса после %s попыток. "
        "Попробуйте запустить интервью ещё раз." % QUESTION_GENERATION_ATTEMPTS
    ) from last_error


def _evaluate_answer_with_ai(answer: str, question: Dict[str, str]):
    """Оценивает ответ языковой моделью; при API-сбое прерывает операцию."""
    instructions = """Ты — эксперт по техническим и профессиональным собеседованиям. Оцени фактическую корректность ответа на заданный вопрос, а не личный опыт или soft skills кандидата.
Верни только JSON-объект со следующими полями: score (целое 0..100), level (короткая оценка на русском), feedback (2-4 предложения с конкретной обратной связью), strengths (массив до 4 сильных сторон), improvements (массив до 4 конкретных улучшений), metrics (объект relevance, accuracy, reasoning, application — целые 0..100).
Шкала: relevance — отвечает ли текст именно на вопрос; accuracy — корректность терминов, правил, синтаксиса и объяснения; reasoning — насколько ясно объяснены причины, последовательность выполнения и последствия; application — есть ли корректный пример, запрос, команда, расчёт или решение кейса, когда это уместно. Общие фразы и рассказ о личном опыте без ответа на вопрос оценивай низко. Не требуй метрик, достижений или рассказа о личном вкладе. Не выдумывай ошибки и не приписывай ответу отсутствующие детали."""
    payload = {
        "question": question.get("text", ""),
        "requirement": question.get("requirement", ""),
        "answer": answer,
    }
    try:
        response = api_client.complete_json(instructions, payload, max_output_tokens=1400)
        score = max(0, min(100, int(response.get("score", 0))))
        metrics_raw = response.get("metrics") if isinstance(response.get("metrics"), dict) else {}
        metrics = {}
        for key in ("relevance", "accuracy", "reasoning", "application"):
            try:
                metrics[key] = max(0, min(100, int(metrics_raw.get(key, 0))))
            except (TypeError, ValueError):
                metrics[key] = 0
        strengths = response.get("strengths") if isinstance(response.get("strengths"), list) else []
        improvements = response.get("improvements") if isinstance(response.get("improvements"), list) else []
        strengths = [str(item).strip()[:300] for item in strengths if str(item).strip()][:4]
        improvements = [str(item).strip()[:300] for item in improvements if str(item).strip()][:4]
        feedback = str(response.get("feedback") or "Ответ оценён языковой моделью.").strip()[:1200]
        level = str(response.get("level") or ("Сильный ответ" if score >= 80 else "Хороший ответ" if score >= 60 else "Нужно усилить" if score >= 40 else "Недостаточно конкретики")).strip()[:100]
        if not feedback:
            raise api_client.APIClientError("Модель не вернула обратную связь по ответу.")
        return {
            "score": score,
            "level": level,
            "feedback": feedback,
            "strengths": strengths,
            "improvements": improvements,
            "metrics": metrics,
            "skipped": False,
            "evaluation_mode": "ai",
        }, ""
    except api_client.APIClientError:
        raise
    except Exception as exc:
        raise api_client.APIClientError("Не удалось оценить ответ на собеседовании.") from exc


def evaluate_answer(answer: str, requirement: str, skipped: bool = False) -> Dict[str, Any]:
    """Возвращает только отметку о пропуске; содержательные ответы оценивает ИИ."""
    if not skipped:
        raise ValueError("Оценка ответа выполняется только через ИИ.")
    return {
        "score": 0,
        "level": "Пропущен",
        "feedback": "Вопрос пропущен. На итоговый балл этот ответ влияет как 0.",
        "strengths": [],
        "improvements": [
            "Подготовьте точное объяснение принципа или разберите практическую задачу по теме «%s»." % requirement
        ],
        "metrics": {"relevance": 0, "accuracy": 0, "reasoning": 0, "application": 0},
        "skipped": True,
        "evaluation_mode": "skipped",
    }


class InterviewSessionManager:
    """Потокобезопасное хранилище короткоживущих сессий тренировки."""

    def __init__(self, ttl_seconds: int = SESSION_TTL_SECONDS, max_sessions: int = MAX_SESSIONS,
                 storage: Any = None, max_sessions_per_user: int = MAX_SESSIONS_PER_USER):
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self.max_sessions_per_user = max_sessions_per_user
        self.storage = storage
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._session_counter = 0
        if self.storage is not None:
            cutoff = time.time() - self.ttl_seconds
            for session_id, payload in self.storage.load_interview_sessions(cutoff):
                # Старые локальные сессии нельзя продолжать после отключения fallback.
                if payload.get("ai_questions") is True:
                    self._sessions[session_id] = payload
                else:
                    logger.info("Пропущена старая локальная сессия интервью %s.", session_id)
            self._cleanup()

    def claim_orphan_sessions(self, user_id: str) -> None:
        """Отдаёт первому пользователю сессии, созданные до появления авторизации."""
        with self._lock:
            for session in self._sessions.values():
                if session.get("user_id") is None:
                    session["user_id"] = user_id

    def forget_user(self, user_id: str) -> None:
        """Убирает из памяти все тренировки пользователя (при удалении аккаунта)."""
        with self._lock:
            for session_id in [sid for sid, s in self._sessions.items() if s.get("user_id") == user_id]:
                self._sessions.pop(session_id, None)

    def _trim_user_sessions(self, user_id: Optional[str]) -> None:
        """Один пользователь держит не больше max_sessions_per_user тренировок:
        лишние вытесняются только у него, чужие сессии не трогаются."""
        if user_id is None:
            return
        own = sorted(
            (sid for sid, s in self._sessions.items() if s.get("user_id") == user_id),
            key=lambda sid: self._sessions[sid]["created_at"],
        )
        while len(own) >= self.max_sessions_per_user:
            self._sessions.pop(own.pop(0), None)

    def _persist_session(self, session_id: str, session: Dict[str, Any]) -> None:
        if self.storage is not None:
            self.storage.save_interview_session(session_id, session)

    def _cleanup(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        expired = [
            session_id for session_id, session in self._sessions.items()
            if now - session["created_at"] > self.ttl_seconds
        ]
        for session_id in expired:
            self._sessions.pop(session_id, None)
        while len(self._sessions) >= self.max_sessions:
            oldest_id = min(self._sessions, key=lambda sid: self._sessions[sid]["created_at"])
            self._sessions.pop(oldest_id, None)

    def start_session(self, requirements: Iterable[Any], user_id: Optional[str] = None) -> Dict[str, Any]:
        cleaned = _clean_requirements(requirements)
        if not cleaned:
            raise ValueError("Не найдены требования вакансии. Сначала выполните анализ резюме и вакансии.")

        with self._lock:
            self._cleanup()
            self._session_counter += 1
            session_number = self._session_counter - 1

        # Тренажёр работает только через ИИ: нет локального режима и подстановок.
        api_client.require_configured()
        questions, _ai_questions, _api_warning = _make_questions_with_ai(cleaned, session_number)

        with self._lock:
            self._trim_user_sessions(user_id)
            self._cleanup()
            session_id = uuid.uuid4().hex
            self._sessions[session_id] = {
                "created_at": time.time(),
                "requirements": cleaned,
                "questions": questions,
                "answers": [],
                "current_index": 0,
                "finished": False,
                "ai_questions": True,
                "ai_evaluations": 0,
                "api_warnings": [],
                "user_id": user_id,
            }
            self._persist_session(session_id, self._sessions[session_id])
            return {
                "session_id": session_id,
                "question": questions[0]["text"],
                "question_number": 1,
                "total_questions": QUESTIONS_PER_SESSION,
                "requirement": questions[0]["requirement"],
                "ai_enabled": True,
                "question_source": "ai",
                "notice": "Все вопросы сформированы ИИ на основе требований вакансии.",
            }

    def submit_answer(self, session_id: str, answer: str = "", skip: bool = False,
                      user_id: Optional[str] = None) -> Dict[str, Any]:
        if not session_id:
            raise ValueError("Не указан идентификатор сессии. Начните тренировку заново.")

        with self._lock:
            self._cleanup()
            session = self._sessions.get(session_id)
            # Чужая сессия выглядит так же, как несуществующая: id не раскрывается.
            if session is None or (user_id is not None and session.get("user_id") != user_id):
                raise ValueError("Сессия не найдена или истекла. Начните тренировку заново.")
            if session.get("ai_questions") is not True:
                self._sessions.pop(session_id, None)
                raise api_client.APIClientError(
                    "Эта тренировка была создана в старом локальном режиме. Начните новое интервью."
                )
            if session["finished"]:
                raise ValueError("Эта тренировка уже завершена. Начните новую сессию.")

            index = session["current_index"]
            question = session["questions"][index]
            text = "" if skip else str(answer or "").strip()

            # Любая оценка ответа остаётся на стороне ИИ. При его сбое ответ
            # не записывается, индекс вопроса не меняется, локальной оценки нет.
            api_client.require_configured()
            evaluation, _warning = _evaluate_answer_with_ai("Вопрос пропущен." if skip else text, question)
            if skip:
                evaluation = evaluate_answer(text, question["requirement"], skipped=True)
                evaluation["evaluation_mode"] = "ai"
            session["ai_evaluations"] += 1

            session["answers"].append({
                "question_number": index + 1,
                "question": question["text"],
                "requirement": question["requirement"],
                "answer": text,
                **evaluation,
            })
            session["current_index"] += 1

            if session["current_index"] == QUESTIONS_PER_SESSION:
                session["finished"] = True
                result = self._build_result(session["answers"])
                result["evaluation_mode"] = "ai"
                session["result"] = result
                self._persist_session(session_id, session)
                return {
                    "finished": True,
                    "question_number": QUESTIONS_PER_SESSION,
                    "total_questions": QUESTIONS_PER_SESSION,
                    "answer_feedback": evaluation,
                    "result": result,
                }

            self._persist_session(session_id, session)
            next_index = session["current_index"]
            next_question = session["questions"][next_index]
            return {
                "finished": False,
                "question_number": next_index + 1,
                "total_questions": QUESTIONS_PER_SESSION,
                "answer_feedback": evaluation,
                "next_question": next_question["text"],
                "next_requirement": next_question["requirement"],
            }

    def get_session_info(self, session_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Возвращает состояние сессии, чтобы пользователь мог продолжить после обновления страницы."""
        if not session_id:
            raise ValueError("Не указан идентификатор сессии. Начните тренировку заново.")
        with self._lock:
            self._cleanup()
            session = self._sessions.get(session_id)
            # Чужая сессия выглядит так же, как несуществующая: id не раскрывается.
            if session is None or (user_id is not None and session.get("user_id") != user_id):
                raise ValueError("Сессия не найдена или истекла. Начните тренировку заново.")
            if session.get("ai_questions") is not True:
                self._sessions.pop(session_id, None)
                raise ValueError("Старая локальная тренировка больше не поддерживается. Начните новое интервью.")
            if session.get("finished"):
                return {
                    "session_id": session_id,
                    "finished": True,
                    "result": session.get("result"),
                    "question_number": QUESTIONS_PER_SESSION,
                    "total_questions": QUESTIONS_PER_SESSION,
                }
            index = int(session.get("current_index", 0))
            question = session["questions"][index]
            return {
                "session_id": session_id,
                "finished": False,
                "question": question["text"],
                "question_number": index + 1,
                "total_questions": QUESTIONS_PER_SESSION,
                "requirement": question["requirement"],
                "answers_submitted": len(session.get("answers", [])),
            }

    @staticmethod
    def _build_result(answers: List[Dict[str, Any]]) -> Dict[str, Any]:
        total = len(answers)
        score = round(sum(item["score"] for item in answers) / total) if total else 0
        completed = sum(not item["skipped"] for item in answers)
        skipped = total - completed
        if score >= 80:
            rating = "Сильная подготовка"
            recommendation = "Сохраняйте точность объяснений и тренируйтесь разбирать более сложные практические случаи."
        elif score >= 60:
            rating = "Хорошая база"
            recommendation = "Повторите нюансы терминов и условий применения решений; потренируйтесь объяснять компромиссы."
        elif score >= 40:
            rating = "Есть что усилить"
            recommendation = "Потренируйте ответы по схеме: принцип → почему так работает → пример или решение задачи."
        else:
            rating = "Нужна дополнительная подготовка"
            recommendation = "Повторите ключевые понятия по требованиям вакансии и разберите по одной практической задаче на каждую тему."

        all_improvements: List[str] = []
        for item in answers:
            for tip in item["improvements"]:
                if tip not in all_improvements:
                    all_improvements.append(tip)
        strongest = sorted(answers, key=lambda item: item["score"], reverse=True)[:2]

        return {
            "score": score,
            "rating": rating,
            "recommendation": recommendation,
            "summary": {
                "total_questions": total,
                "answered": completed,
                "skipped": skipped,
            },
            "strongest_answers": [
                {"question_number": item["question_number"], "score": item["score"], "requirement": item["requirement"]}
                for item in strongest if not item["skipped"]
            ],
            "focus_areas": all_improvements[:6],
            "answers": [
                {
                    "question_number": item["question_number"],
                    "question": item["question"],
                    "requirement": item["requirement"],
                    "answer": item.get("answer", ""),
                    "score": item["score"],
                    "level": item["level"],
                    "feedback": item["feedback"],
                    "skipped": item["skipped"],
                }
                for item in answers
            ],
            "score_method": (
                "Итог — среднее арифметическое оценок четырёх ответов. ИИ проверяет соответствие вопросу, "
                "точность профессионального объяснения, логику рассуждения и решение задачи. Пропуск оценивается в 0 баллов."
            ),
            "notice": "Оценка сформирована ИИ и служит учебной обратной связью, а не решением о найме.",
        }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    demo_logger = logging.getLogger("fitly.interview.demo")
    demo_requirements = ["Python", "SQL и PostgreSQL", "Docker", "Командная разработка"]
    demo_manager = InterviewSessionManager()
    session = demo_manager.start_session(demo_requirements)
    demo_logger.info("Демонстрационная сессия создана.")
    demo_logger.info("Вопрос 1 из 4: %s", session["question"])
    demo_logger.info("Подключите InterviewSessionManager к вашему серверу для интерактивной тренировки.")
