#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Логика тренировки собеседования Fitly.

Модуль не зависит от веб-фреймворка: его можно импортировать из app.py,
использовать отдельно и покрывать тестами. В одной сессии задаётся ровно
четыре разных вопроса. После ответа на четвёртый вопрос сессия завершается.

По умолчанию требуется ИИ. Если разрешён резерв, сессия может начаться
с локальными вопросами. Начатая ИИ-сессия не меняет режим при сбое.
Это учебная обратная связь, а не автоматическое решение о найме.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

from . import api_client, config, interview_rules

logger = logging.getLogger(__name__)

QUESTIONS_PER_SESSION = 4
SESSION_TTL_SECONDS = 60 * 60
MAX_SESSIONS = 256
MAX_SESSIONS_PER_USER = 5

# Сессия строится вокруг проверяемых профессиональных знаний и задач,
# а не вокруг поведенческих вопросов о личном опыте.
QUESTION_KINDS = ("theory", "comparison", "scenario", "task")

_GENERIC_SOFT_SKILL_RE = re.compile(
    r"расскажите\s+о\s+(?:вашем|своем|личном)\s+опыт|"
    r"как\s+именно\s+вы\s+были\s+вовлеч|"
    r"за\s+что\s+вы\s+отвечали\s+лично|"
    r"ваш\s+типичн\w*\s+процесс|"
    r"как\s+вы\s+подходите\s+к|"
    r"опишите\s+(?:ваш|свой)\s+подход|"
    r"какой\s+результат\s+вы\s+получили|"
    r"как\s+вы\s+подтвердите\s+свой\s+уровень|"
    r"приведите\s+пример,?\s+когда\s+вы\s+применяли|"
    r"что\s+сделали\s+лично\s+вы",
    re.I,
)
_MULTI_TASK_QUESTION_RE = re.compile(
    r"\b(?:и как|а как|и почему|а почему|и что|а что|а также|приведите пример|"
    r"покажите примеры|приведите примеры|опишите подробно|подробно расскажите|"
    r"по каким признакам|какие проверки|какие шаги|в каком случае.*и в каком)\b",
    re.I,
)

_TECHNICAL_QUESTION_CUE_RE = re.compile(
    r"в\s+ч[её]м\s+разниц|чем\s+(?:.{1,55}?\s+)?отлича|как\s+.{1,55}?\s+отличается от|что\s+такое|что\s+(?:означает|значит|зада[её]т|определяет|контролирует)|как\s+работает|"
    r"что\s+(?:произойд[её]т|будет|верн[её]т|попад[её]т|получится|выведет)|"
    r"какое\s+(?:явление|значение|условие|свойство|поведение)|"
    r"для\s+чего|зачем|когда|сколько|какова\s+роль|какой\s+основной|каким\s+образом|"
    r"почему|при\s+каких\s+услов|в\s+каком\s+случа|"
    r"как\s+(?:написать|составить|настроить|проверить|диагностировать|исправить|оптимизировать|контролировать)|"
    r"\bкак\b|"
    r"какой\s+(?:оператор|индекс|запрос|команд|параметр|механизм|результат|план|значени)|"
    r"какие\s+(?:ограничения|условия|проблемы|данные|команды|параметры)|"
    r"объясните|объясни|сравните|сравни|напишите|составьте|решите|разберите|"
    r"если\s+.{0,80}(?:то|что)|что\s+изменится",
    re.I,
)


def _is_concrete_question(question: str) -> bool:
    """Принимает один короткий технический вопрос с одной проверяемой мыслью."""
    clean = re.sub(r"\s+", " ", str(question or "")).strip()
    return bool(
        10 <= len(clean) <= 180
        and clean.count("?") == 1
        and len(clean.split()) <= 24
        and not _GENERIC_SOFT_SKILL_RE.search(clean)
        and not _MULTI_TASK_QUESTION_RE.search(clean)
        and _TECHNICAL_QUESTION_CUE_RE.search(clean)
    )


def _single_focus(text: str) -> str:
    """Оставляем только самостоятельный первый вопрос, не ослабляя его проверку."""
    if len(text) > 180 or len(text.split()) > 24 or not text.endswith("?"):
        return text
    if text.count("?") != 1 or _GENERIC_SOFT_SKILL_RE.search(text):
        return text
    parts = re.split(r"\s+и (?:что|в каком случае)\b", text, maxsplit=1, flags=re.I)
    if len(parts) == 2:
        return parts[0].rstrip(", ") + "?"
    return text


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
    """Запрашивает четыре коротких профильных вопроса; ошибки не заменяются fallback."""
    instructions = """Ты — технический интервьюер и практикующий эксперт в профессиональной области вакансии, а не HR.
Создай ровно четыре разных вопроса для проверки ПРОФЕССИОНАЛЬНЫХ ЗНАНИЙ и умения решать рабочие задачи на основе требований вакансии.
Верни только JSON-объект с ключом questions — массивом из 4 объектов: requirement_index (целый индекс требования из входного массива), question (один конкретный вопрос на русском языке), kind (одно из theory, comparison, scenario, task).
Каждый вопрос должен быть коротким и простым: одна проверяемая мысль, ровно один знак «?». Ответ на него должно быть реально дать за 1–5 предложений.

Обязательная структура четырёх вопросов:
1) theory — проверка конкретного понятия, правила, механизма или поведения технологии/процесса;
2) comparison — сравнение двух операторов, методов, инструментов, режимов или подходов с проверкой различий и результата;
3) scenario — один практический кейс с заданными исходными условиями; выбери только один фокус: предсказать поведение ИЛИ назвать причину ИЛИ выбрать одно исправление;
4) task — небольшая рабочая задача с одним действием: написать запрос, команду или формулу ЛИБО предсказать результат.

КРИТИЧЕСКИ ВАЖНО:
- Каждый вопрос должен проверять конкретное знание, техническое решение, правило, механизм или профессиональную операцию. Из вопроса должно быть понятно, что именно кандидат должен объяснить, сравнить, вычислить, написать или предсказать.
- НЕ задавай вопросы про личный опыт и soft skills. Запрещены формулировки вроде «Расскажите о вашем опыте», «Как вы подходите к…», «Опишите ваш типичный процесс», «Как именно вы были вовлечены», «За что отвечали лично», «Какой результат вы получили».
- Не подменяй технический вопрос общей формулировкой «Какие задачи решали?», «С чего начнёте?», «Как бы вы подошли к задаче?» или «Какие сложности могут возникнуть?» без конкретной технологии, условия и ожидаемого технического ответа.
- Если требование широкое (например, SQL, PostgreSQL, Apache Airflow, Python или Docker), самостоятельно сузь его до конкретной темы из этой области. Примеры уровня детализации: WHERE vs HAVING; типы JOIN и результат LEFT JOIN без совпадений; поведение DAG с прошлым start_date и catchup; retries, backfill, идемпотентность и XCom; индексы и EXPLAIN ANALYZE.
- Используй реалистичные рабочие задачи и точные термины. Не выдумывай специфичные возможности неизвестных инструментов и не добавляй требования, которых нет в вакансии.
- Вопросы должны отличаться по смыслу, а не только формулировкой. Не проси кандидата рассказывать о себе.
- Не объединяй несколько задач союзом «и»: запрещены вторые части «и как», «а также», «почему и что». Не проси примеры, подробные описания, списки проверок или пошаговые планы.
- Не перегружай вопрос деталями и условиями. Одна короткая формулировка должна проверять одно знание.
Сессия номер {session_number}: меняй конкретные темы между тренировками, сохраняя связь с требованиями вакансии.""".format(session_number=session_number)
    payload = {
        "requirements": [
            {"text": item["text"], "status": item.get("status", ""), "weight": item.get("weight", 1)}
            for item in requirements
        ],
        "session_number": session_number,
    }
    try:
        response = api_client.complete_json(instructions, payload, max_output_tokens=2200)
        raw_questions = response.get("questions")
        if not isinstance(raw_questions, list) or len(raw_questions) != QUESTIONS_PER_SESSION:
            raise api_client.APIClientError("Модель не вернула четыре вопроса.")
        result = []
        seen = set()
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
            question_text = _single_focus(question_text)
            key = _normalise(question_text)
            if key in seen:
                raise api_client.APIClientError("Модель вернула повторяющийся вопрос.")

            if not _is_concrete_question(question_text):
                logger.error(
                    "Отклонён вопрос: %r | generic=%s | multi=%s | technical=%s "
                    "| длина=%s | слов=%s | знаков вопроса=%s",
                    question_text,
                    bool(_GENERIC_SOFT_SKILL_RE.search(question_text)),
                    bool(_MULTI_TASK_QUESTION_RE.search(question_text)),
                    bool(_TECHNICAL_QUESTION_CUE_RE.search(question_text)),
                    len(question_text),
                    len(question_text.split()),
                    question_text.count("?"),
                )
                raise api_client.APIClientError(
                    "Модель вернула общий или поведенческий вопрос вместо технического."
                )
            seen.add(key)
            kind = str(item.get("kind") or "theory").strip().lower()
            if kind not in QUESTION_KINDS:
                raise api_client.APIClientError("Модель вернула неподдерживаемый тип вопроса.")
            result.append({
                "text": question_text[:700],
                "requirement": requirements[requirement_index]["text"],
                "kind": kind,
            })
        if {item["kind"] for item in result} != set(QUESTION_KINDS):
            raise api_client.APIClientError("Не представлены все четыре типа проверки знаний.")
        return result, True, ""
    except api_client.APIClientError:
        raise
    except Exception as exc:
        raise api_client.APIClientError("Не удалось сформировать вопросы собеседования.") from exc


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
                self._sessions[session_id] = payload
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

        try:
            api_client.require_configured()
            questions, ai_questions, api_warning = _make_questions_with_ai(cleaned, session_number)
        except api_client.APIClientError:
            if not config.ALLOW_LOCAL_FALLBACK:
                raise
            logger.warning("Не удалось получить корректные вопросы ИИ, используется локальная тренировка.")
            questions = interview_rules.make_questions(cleaned, QUESTION_KINDS)
            ai_questions = False
            api_warning = "Используются резервные вопросы. Оценивается структура ответа, а не точность фактов."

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
                "ai_questions": ai_questions,
                "ai_evaluations": 0,
                "api_warnings": [api_warning] if api_warning else [],
                "user_id": user_id,
            }
            self._persist_session(session_id, self._sessions[session_id])
            return {
                "session_id": session_id,
                "question": questions[0]["text"],
                "question_number": 1,
                "total_questions": QUESTIONS_PER_SESSION,
                "requirement": questions[0]["requirement"],
                "ai_enabled": ai_questions,
                "question_source": "ai" if ai_questions else "rules",
                "notice": "Вопросы сформированы ИИ." if ai_questions else api_warning,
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
            if session["finished"]:
                raise ValueError("Эта тренировка уже завершена. Начните новую сессию.")

            index = session["current_index"]
            question = session["questions"][index]
            text = "" if skip else str(answer or "").strip()
            if session["ai_questions"]:
                api_client.require_configured()
                evaluation, _warning = _evaluate_answer_with_ai("Вопрос пропущен." if skip else text, question)
                if skip:
                    evaluation = evaluate_answer(text, question["requirement"], skipped=True)
                    evaluation["evaluation_mode"] = "ai"
                session["ai_evaluations"] += 1
            else:
                if not config.ALLOW_LOCAL_FALLBACK:
                    raise api_client.APIClientError("Локальная тренировка отключена.")
                evaluation = (evaluate_answer(text, question["requirement"], skipped=True)
                              if skip else interview_rules.evaluate_structure(text, question))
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
                result["evaluation_mode"] = "ai" if session["ai_questions"] else "rules"
                if not session["ai_questions"]:
                    result["notice"] = "Локальная тренировка: фактическая точность не проверялась."
                    result["score_method"] = (
                        "Среднее за четыре ответа. По 25 баллов за связь с темой, развёрнутость, "
                        "объяснение и пример по текстовым признакам. Пропуск — 0 баллов."
                    )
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
