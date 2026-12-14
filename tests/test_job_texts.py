"""Тексты вакансии и резюме в трекере: сохранение, повторная загрузка, редактирование, миграция.

Проверяется вся цепочка: анализ -> карточка в БД ->
перезапуск приложения -> список трекера -> редактирование без потери текста.
"""
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401  изолирует тесты от локального .env
from fitly import config, database
from fitly.context import AppContext
from fitly.tracker import backfill_analysis_job_links
from fitly.web import create_server

ROOT = Path(__file__).resolve().parent.parent

VACANCY_TEXT = (
    "Должность: Инженер данных\nКомпания: Ромашка\n\nОбязанности\n\nПисать код на Python.\n"
    "• SQL и PostgreSQL\n• Docker\n\n    Отступ сохраняется\n\nУсловия:\n1. Удалённо\n2. ДМС «всё включено» — 100%"
)
RESUME_TEXT = (
    "Иванов Иван\nPython-разработчик, 3 года опыта.\n\nОпыт работы\n• ООО «Ромашка» — ETL-пайплайны, SQL\n"
    "• Docker, Git, PostgreSQL\n\nОбразование: НГУ, 2020. Ё, ё, й, ъ — кириллица целиком."
)
ANALYSIS_RESULT = {"score": 70, "requirements": [{"requirement": "Python", "status": "covered"}], "summary": {}}


def new_db(test, name="texts.sqlite3"):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = os.path.join(tmp.name, name)
    database.initialize(path)
    return path


class JobTextStorageTests(unittest.TestCase):
    def setUp(self):
        self.db = new_db(self)

    def add(self, **extra):
        return database.add_job("Инженер данных", "Ромашка", "planned", self.db, user_id="u1",
                                vacancy_text=VACANCY_TEXT, resume_text=RESUME_TEXT, **extra)

    def stored(self, job_id):
        return next(job for job in database.list_jobs(self.db) if job["id"] == job_id)

    def test_both_texts_are_stored_and_listed_unchanged(self):
        job = self.add()
        loaded = self.stored(job["id"])
        self.assertEqual(loaded["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(loaded["resume_text"], RESUME_TEXT)
        with closing(sqlite3.connect(self.db)) as connection:
            row = connection.execute("SELECT vacancy_text, resume_text FROM tracker_jobs WHERE id = ?",
                                     (job["id"],)).fetchone()
        self.assertEqual(row, (VACANCY_TEXT, RESUME_TEXT))

    def test_empty_job_fields_fall_back_to_linked_analysis_texts(self):
        job = database.add_job("Инженер данных", "Ромашка", "planned", self.db, user_id="u1")
        analysis = database.save_analysis(RESUME_TEXT, VACANCY_TEXT, ANALYSIS_RESULT, self.db, user_id="u1")
        self.assertTrue(database.link_analysis_to_job(analysis["id"], job["id"], self.db))
        loaded = self.stored(job["id"])
        self.assertEqual(loaded["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(loaded["resume_text"], RESUME_TEXT)

    def test_missing_source_text_is_empty_and_does_not_break_saving(self):
        job = database.add_job("Аналитик", "Компания", "sent", self.db, user_id="u1")
        loaded = self.stored(job["id"])
        self.assertEqual((loaded["vacancy_text"], loaded["resume_text"]), ("", ""))
        updated = database.update_job(job["id"], "Аналитик данных", "Компания", "interview", self.db,
                                      vacancy_text=None, resume_text=None)
        self.assertEqual((updated["title"], updated["status"]), ("Аналитик данных", "interview"))
        self.assertEqual((updated["vacancy_text"], updated["resume_text"]), ("", ""))

    def test_editing_other_fields_keeps_texts(self):
        job = self.add()
        updated = database.update_job(job["id"], "Новая должность", "Новая компания", "result", self.db)
        self.assertEqual((updated["title"], updated["company"], updated["status"]),
                         ("Новая должность", "Новая компания", "result"))
        self.assertEqual(updated["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(updated["resume_text"], RESUME_TEXT)

    def test_empty_value_never_overwrites_saved_text(self):
        job = self.add()
        for empty in ("", "   \n\t ", None):
            with self.subTest(empty=empty):
                updated = database.update_job(job["id"], "Инженер данных", "Ромашка", None, self.db,
                                              vacancy_text=empty, resume_text=empty)
                self.assertEqual(updated["vacancy_text"], VACANCY_TEXT)
                self.assertEqual(updated["resume_text"], RESUME_TEXT)

    def test_text_can_be_replaced_and_explicitly_cleared(self):
        job = self.add()
        updated = database.update_job(job["id"], "Инженер данных", "Ромашка", None, self.db,
                                      vacancy_text="Новое описание.\nВторая строка.")
        self.assertEqual(updated["vacancy_text"], "Новое описание.\nВторая строка.")
        self.assertEqual(updated["resume_text"], RESUME_TEXT)
        cleared = database.update_job(job["id"], "Инженер данных", "Ромашка", None, self.db,
                                      resume_text="", clear_texts=("resume_text",))
        self.assertEqual(cleared["resume_text"], "")
        self.assertEqual(cleared["vacancy_text"], "Новое описание.\nВторая строка.")
        with self.assertRaises(ValueError):
            database.update_job(job["id"], "Инженер данных", "Ромашка", None, self.db, clear_texts=("title",))

    def test_formatting_and_cyrillic_survive_roundtrip(self):
        text = "Абзац один.\r\n\r\nАбзац два\rс переносом\n\n\n\n  • пункт с отступом\n\tТабуляция\u00a0и «ёлочки» 🙂"
        job = database.add_job("Т", "К", "planned", self.db, vacancy_text=text, resume_text=text)
        expected = "Абзац один.\n\nАбзац два\nс переносом\n\n\n\n  • пункт с отступом\n\tТабуляция\u00a0и «ёлочки» 🙂"
        self.assertEqual(self.stored(job["id"])["vacancy_text"], expected)
        self.assertEqual(self.stored(job["id"])["resume_text"], expected)

    def test_long_text_and_limits(self):
        long_text = ("Требование: Python и SQL. " * 6000)[:config.MAX_JOB_TEXT_LENGTH]
        job = database.add_job("Т", "К", "planned", self.db, vacancy_text=long_text, resume_text=long_text)
        self.assertEqual(self.stored(job["id"])["vacancy_text"], long_text.strip())
        with self.assertRaises(ValueError):
            database.add_job("Т", "К", "planned", self.db, vacancy_text="я" * (config.MAX_JOB_TEXT_LENGTH + 1))
        with self.assertRaises(ValueError):
            database.update_job(job["id"], "Т", "К", None, self.db, resume_text="я" * (config.MAX_JOB_TEXT_LENGTH + 1))
        with self.assertRaises(ValueError):
            database.update_job(job["id"], "Т", "К", None, self.db, vacancy_text=["не", "строка"])
        self.assertEqual(self.stored(job["id"])["vacancy_text"], long_text.strip())

    def test_move_job_returns_full_card_with_texts(self):
        job = self.add()
        moved = database.move_job(job["id"], "interview", self.db)
        self.assertEqual(moved["status"], "interview")
        self.assertEqual(moved["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(moved["resume_text"], RESUME_TEXT)
        self.assertEqual(moved["user_id"], "u1")

    def test_analysis_saves_resume_and_vacancy_into_card(self):
        _saved, job = database.save_analysis_with_job(
            RESUME_TEXT, VACANCY_TEXT, ANALYSIS_RESULT, "Инженер данных", "Ромашка", database_file=self.db)
        loaded = self.stored(job["id"])
        self.assertEqual(loaded["resume_text"], RESUME_TEXT)
        self.assertEqual(loaded["vacancy_text"], VACANCY_TEXT)
        analysis = database.get_job_analysis(job["id"], self.db)
        self.assertEqual(analysis["resume_text"], RESUME_TEXT)
        self.assertEqual(analysis["vacancy_text"], VACANCY_TEXT)

    def test_card_without_analysis_returns_its_own_resume(self):
        job = self.add()
        payload = database.get_job_analysis(job["id"], self.db)
        self.assertEqual(payload["resume_text"], RESUME_TEXT)
        self.assertEqual(payload["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(payload["requirements"], [])


class MigrationTests(unittest.TestCase):
    def make_old_db(self):
        """База версии, где у карточки были только vacancy_text-less поля и текст резюме жил в analyses."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "old.sqlite3")
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript(
                """
                CREATE TABLE tracker_jobs (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, company TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE analyses (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, resume_text TEXT NOT NULL,
                    vacancy_text TEXT NOT NULL, result_json TEXT NOT NULL, tracker_job_id TEXT
                );
                CREATE TABLE interview_sessions (
                    id TEXT PRIMARY KEY, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    finished INTEGER NOT NULL DEFAULT 0, payload_json TEXT NOT NULL
                );
                INSERT INTO tracker_jobs VALUES ('j1', 'Инженер данных', 'Ромашка', 'planned', '2026-01-01', '2026-01-01');
                INSERT INTO tracker_jobs VALUES ('j2', 'Без анализа', 'Контора', 'sent', '2026-01-02', '2026-01-02');
                INSERT INTO analyses VALUES ('a1', '2026-01-01', 'старое резюме', 'старая вакансия', '{}', 'j1');
                INSERT INTO analyses VALUES ('a2', '2026-01-05', 'Новое резюме\nс абзацами', 'Новая вакансия', '{}', 'j1');
                """
            )
        return path

    def test_columns_added_and_existing_rows_kept(self):
        path = self.make_old_db()
        database.initialize(path)
        database.initialize(path)  # повторный запуск безопасен
        with closing(sqlite3.connect(path)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(tracker_jobs)")}
            count = connection.execute("SELECT COUNT(*) FROM tracker_jobs").fetchone()[0]
        self.assertTrue({"vacancy_text", "resume_text", "user_id"} <= columns)
        self.assertEqual(count, 2)

    def test_backfill_fills_only_empty_fields_once(self):
        path = self.make_old_db()
        database.initialize(path)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("UPDATE tracker_jobs SET vacancy_text = 'Текст, введённый вручную' WHERE id = 'j1'")
        self.assertGreater(database.backfill_job_texts(path), 0)
        jobs = {job["id"]: job for job in database.list_jobs(path)}
        self.assertEqual(jobs["j1"]["resume_text"], "Новое резюме\nс абзацами")  # из последнего анализа
        self.assertEqual(jobs["j1"]["vacancy_text"], "Текст, введённый вручную")  # непустое не тронуто
        self.assertEqual((jobs["j2"]["resume_text"], jobs["j2"]["vacancy_text"]), ("", ""))
        # Повторный запуск (перезапуск сервера) не возвращает текст, который пользователь стёр.
        database.update_job("j1", "Инженер данных", "Ромашка", None, path, resume_text="",
                            clear_texts=("resume_text",))
        self.assertEqual(database.backfill_job_texts(path), 0)
        backfill_analysis_job_links(path)
        self.assertEqual({j["id"]: j for j in database.list_jobs(path)}["j1"]["resume_text"], "")


class TrackerTextsApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "api.sqlite3")
        cls.start()

    @classmethod
    def start(cls, register=True):
        cls.context = AppContext.create(cls.db)
        if register:
            _user, token, _ = cls.context.auth.register("texts@example.com", "example-pass-1")
            cls.token = token
            cls.user = _user
        cls.server = create_server(cls.context, "127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def stop(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    @classmethod
    def tearDownClass(cls):
        cls.stop()
        cls.tmp.cleanup()

    def call(self, method, path, payload=None, token=None, raw=None):
        client = HTTPConnection(*self.server.server_address, timeout=10)
        self.addCleanup(client.close)
        body = raw if raw is not None else (None if payload is None else json.dumps(payload, ensure_ascii=False))
        client.request(method, path, body.encode("utf-8") if isinstance(body, str) else body, {
            "Cookie": config.SESSION_COOKIE + "=" + (token or self.token), "Content-Type": "application/json"})
        response = client.getresponse()
        data = json.loads(response.read() or b"{}")
        return response.status, data

    def jobs(self):
        status, data = self.call("GET", "/api/tracker/jobs")
        self.assertEqual(status, 200)
        return {job["id"]: job for job in data["jobs"]}

    def create(self, **extra):
        payload = {"title": "Инженер данных", "company": "Ромашка", "status": "planned",
                   "vacancy_text": VACANCY_TEXT, "resume_text": RESUME_TEXT, **extra}
        status, data = self.call("POST", "/api/tracker/jobs", payload)
        self.assertEqual(status, 201, data)
        return data["job"]

    def test_create_returns_and_list_reloads_both_texts(self):
        job = self.create()
        self.assertEqual(job["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(job["resume_text"], RESUME_TEXT)
        listed = self.jobs()[job["id"]]
        self.assertEqual(listed["vacancy_text"], VACANCY_TEXT)
        self.assertEqual(listed["resume_text"], RESUME_TEXT)

    def test_create_without_texts_still_works(self):
        status, data = self.call("POST", "/api/tracker/jobs", {"title": "Т", "company": "К", "status": "planned"})
        self.assertEqual(status, 201)
        self.assertEqual((data["job"]["vacancy_text"], data["job"]["resume_text"]), ("", ""))

    def test_patch_variants_never_lose_text(self):
        job = self.create()
        url = "/api/tracker/jobs/" + job["id"]
        # перенос карточки между колонками
        status, data = self.call("PATCH", url, {"status": "sent"})
        self.assertEqual(status, 200)
        self.assertEqual((data["job"]["vacancy_text"], data["job"]["resume_text"]), (VACANCY_TEXT, RESUME_TEXT))
        # правка заголовка без текстов (клиент без полей текста)
        status, data = self.call("PATCH", url, {"title": "Старший инженер", "company": "Ромашка"})
        self.assertEqual(status, 200)
        self.assertEqual((data["job"]["vacancy_text"], data["job"]["resume_text"]), (VACANCY_TEXT, RESUME_TEXT))
        # устаревшая форма отправляет пустые строки
        status, data = self.call("PATCH", url, {"title": "Старший инженер", "company": "Ромашка", "status": "sent",
                                                "vacancy_text": "", "resume_text": ""})
        self.assertEqual(status, 200)
        self.assertEqual((data["job"]["vacancy_text"], data["job"]["resume_text"]), (VACANCY_TEXT, RESUME_TEXT))
        # только текст
        status, data = self.call("PATCH", url, {"resume_text": "Новое резюме."})
        self.assertEqual(status, 200)
        self.assertEqual((data["job"]["vacancy_text"], data["job"]["resume_text"]), (VACANCY_TEXT, "Новое резюме."))
        self.assertEqual(data["job"]["title"], "Старший инженер")
        self.assertEqual(self.jobs()[job["id"]]["resume_text"], "Новое резюме.")

    def test_explicit_clear(self):
        job = self.create()
        url = "/api/tracker/jobs/" + job["id"]
        status, data = self.call("PATCH", url, {"vacancy_text": "", "clear_vacancy_text": True})
        self.assertEqual(status, 200)
        self.assertEqual((data["job"]["vacancy_text"], data["job"]["resume_text"]), ("", RESUME_TEXT))
        # clear_* не строка "true" и не работает как «любое значение»
        status, data = self.call("PATCH", url, {"resume_text": "", "clear_resume_text": "true"})
        self.assertEqual(data["job"]["resume_text"], RESUME_TEXT)

    def test_large_cyrillic_texts_in_one_patch(self):
        job = self.create()
        big_vacancy = ("Опыт работы с Python и SQL. " * 8000)[:config.MAX_JOB_TEXT_LENGTH - 1]
        big_resume = ("Разрабатывал сервисы на Python. " * 8000)[:config.MAX_JOB_TEXT_LENGTH - 1]
        self.assertGreater(len((big_vacancy + big_resume).encode("utf-8")), 100_000)
        status, data = self.call("PATCH", "/api/tracker/jobs/" + job["id"],
                                 {"vacancy_text": big_vacancy, "resume_text": big_resume})
        self.assertEqual(status, 200, data)
        saved = self.jobs()[job["id"]]
        self.assertEqual(saved["vacancy_text"], big_vacancy.strip())
        self.assertEqual(saved["resume_text"], big_resume.strip())

    def test_validation_errors_are_clean_and_do_not_change_card(self):
        job = self.create()
        url = "/api/tracker/jobs/" + job["id"]
        status, data = self.call("PATCH", url, {"vacancy_text": "я" * (config.MAX_JOB_TEXT_LENGTH + 1)})
        self.assertEqual(status, 400)
        self.assertIn("Описание вакансии", data["error"])
        status, data = self.call("PATCH", url, {"resume_text": 12345})
        self.assertEqual(status, 400)
        self.assertEqual(self.jobs()[job["id"]]["resume_text"], RESUME_TEXT)

    def test_other_users_cannot_read_or_change_texts(self):
        job = self.create()
        _user, other_token, _ = self.context.auth.register("other-%s@example.com" % os.urandom(3).hex(), "example-pass-1")
        status, data = self.call("PATCH", "/api/tracker/jobs/" + job["id"], {"resume_text": "чужое"}, token=other_token)
        self.assertEqual(status, 404)
        status, data = self.call("GET", "/api/tracker/jobs", token=other_token)
        self.assertNotIn(job["id"], [item["id"] for item in data["jobs"]])
        self.assertEqual(self.jobs()[job["id"]]["resume_text"], RESUME_TEXT)

    def test_texts_survive_server_restart_and_new_login(self):
        job = self.create(vacancy_text="Описание перед перезапуском.\n\nАбзац 2.")
        self.stop()
        type(self).start(register=False)  # новый процесс: новая AppContext на той же БД
        _user, token = self.context.auth.login("texts@example.com", "example-pass-1")[:2]
        status, data = self.call("GET", "/api/tracker/jobs", token=token)
        self.assertEqual(status, 200)
        saved = {item["id"]: item for item in data["jobs"]}[job["id"]]
        self.assertEqual(saved["vacancy_text"], "Описание перед перезапуском.\n\nАбзац 2.")
        self.assertEqual(saved["resume_text"], RESUME_TEXT)


class AnalysisToTrackerChainTests(unittest.TestCase):
    """Анализ -> карточка -> перезапуск -> редактирование: тексты не теряются."""

    def test_full_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "chain.sqlite3")
            context = AppContext.create(db)
            _user, token, _ = context.auth.register("chain@example.com", "example-pass-1")
            server = create_server(context, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            def call(method, path, payload=None):
                client = HTTPConnection(*server.server_address, timeout=10)
                try:
                    client.request(method, path, None if payload is None else json.dumps(payload, ensure_ascii=False).encode(),
                                   {"Cookie": config.SESSION_COOKIE + "=" + token, "Content-Type": "application/json"})
                    response = client.getresponse()
                    return response.status, json.loads(response.read() or b"{}")
                finally:
                    client.close()

            with patch("fitly.web.api.analysis.run_analysis", return_value=dict(ANALYSIS_RESULT)):
                status, analysis = call("POST", "/api/analyze", {"resume": RESUME_TEXT, "vacancy": VACANCY_TEXT})
            self.assertEqual(status, 200, analysis)
            card = analysis["tracker_job"]
            self.assertEqual(card["vacancy_text"], VACANCY_TEXT)
            self.assertEqual(card["resume_text"], RESUME_TEXT)
            self.assertEqual((card["title"], card["company"]), ("Инженер данных", "Ромашка"))

            # «Перезапуск»: другой контекст на той же БД + повторный backfill, как в app.py.
            context2 = AppContext.create(db)
            backfill_analysis_job_links(db)
            jobs = database.list_jobs(context2.database_file, context2.auth.login("chain@example.com", "example-pass-1")[0]["id"])
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["vacancy_text"], VACANCY_TEXT)
            self.assertEqual(jobs[0]["resume_text"], RESUME_TEXT)

            status, edited = call("PATCH", "/api/tracker/jobs/" + card["id"], {
                "title": "Инженер данных (удалённо)", "company": "Ромашка", "status": "sent",
                "vacancy_text": VACANCY_TEXT, "resume_text": RESUME_TEXT})
            self.assertEqual(status, 200)
            self.assertEqual(edited["job"]["vacancy_text"], VACANCY_TEXT)
            status, moved = call("PATCH", "/api/tracker/jobs/" + card["id"], {"status": "interview"})
            self.assertEqual(moved["job"]["resume_text"], RESUME_TEXT)
            self.assertEqual(moved["job"]["vacancy_text"], VACANCY_TEXT)


class TrackerFrontendTextTests(unittest.TestCase):
    """Статические проверки формы: сохранённый текст подставляется и не теряется при сохранении."""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / "static/js/tracker.js").read_text(encoding="utf-8")
        cls.html = (ROOT / "static/tracker.html").read_text(encoding="utf-8")

    def test_form_has_text_fields_with_enough_room(self):
        for field in ("vacancyText", "resumeText"):
            self.assertIn('id="%s"' % field, self.html)
        for field in ("vacancyText", "resumeText"):
            limit = int(re.search(r'<textarea id="%s"[^>]*maxlength="(\d+)"' % field, self.html).group(1))
            self.assertGreaterEqual(limit, config.MAX_JOB_TEXT_LENGTH)

    def test_dialog_loads_saved_texts_into_form(self):
        self.assertRegex(self.js, r"vacancyTextEl\.value\s*=\s*loadedTexts\.vacancy_text")
        self.assertRegex(self.js, r"resumeTextEl\.value\s*=\s*loadedTexts\.resume_text")
        self.assertIn("job.vacancy_text", self.js)
        self.assertIn("job.resume_text", self.js)

    def test_save_sends_both_texts_and_explicit_clear_flags(self):
        self.assertIn('["vacancy_text", vacancyTextEl]', self.js)
        self.assertIn('["resume_text", resumeTextEl]', self.js)
        self.assertIn('"clear_" + field', self.js)
        self.assertNotIn("vacancy_text: vacancyTextEl.value", self.js)


if __name__ == "__main__":
    unittest.main()
