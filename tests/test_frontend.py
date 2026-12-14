"""Статические проверки страниц: стабильная шапка и согласованные подсказки.

Браузер здесь не запускается: проверяется разметка и стили, от которых зависит,
что шапка не сдвигается при переходах между страницами.
"""
import re
import unittest
from pathlib import Path

from fitly import letter

STATIC = Path(__file__).resolve().parent.parent / "static"
PAGES = sorted(STATIC.glob("*.html"))


def read(path):
    return path.read_text(encoding="utf-8")


def header_nav(html):
    match = re.search(r'<nav class="nav" id="nav"[^>]*>(.*?)</nav>', html, re.S)
    return match.group(1) if match else ""


class HeaderStabilityTests(unittest.TestCase):
    def test_every_page_has_same_header_links(self):
        expected = None
        for page in PAGES:
            links = re.findall(r'<a href="([^"]+)"', header_nav(read(page)))
            self.assertTrue(links, page.name)
            if expected is None:
                expected = links
            self.assertEqual(links, expected, page.name)

    def test_header_links_reserve_bold_width(self):
        # Жирный активный пункт не должен менять ширину пункта: у каждой ссылки есть data-label с её текстом.
        for page in PAGES:
            for label, text in re.findall(r'<a href="[^"]+"(?: aria-current="page")? data-label="([^"]+)">([^<]+)</a>',
                                          header_nav(read(page))):
                self.assertEqual(label, text, page.name)
            self.assertEqual(header_nav(read(page)).count("data-label="), 5, page.name)

    def test_every_page_has_right_header_block(self):
        # Без .nav-cta меню на странице прижималось бы к правому краю и сдвигалось относительно других страниц.
        for page in PAGES:
            self.assertIn('<div class="nav-cta">', read(page), page.name)

    def test_first_render_waits_for_header_user(self):
        for page in PAGES:
            html = read(page)
            if "js/auth.js" not in html:
                continue
            self.assertIn('<link rel="expect" href="#scripts-ready" blocking="render">', html, page.name)
            self.assertLess(html.index('src="js/auth.js"'), html.index('id="scripts-ready"'), page.name)

    def test_transitions_and_scrollbar_rules_present(self):
        css = read(STATIC / "css" / "animations.css")
        self.assertIn("@view-transition{navigation:auto}", css)
        self.assertIn("view-transition-name:site-header", css)
        self.assertRegex(css, r"prefers-reduced-motion:reduce\)\{@view-transition\{navigation:none\}")
        self.assertIn("scrollbar-gutter:stable", read(STATIC / "css" / "base.css"))


class LetterHintTests(unittest.TestCase):
    def test_letter_page_hint_matches_ai_limits(self):
        expected = "%d–%d символов" % (letter.MIN_AI_LETTER_LENGTH, letter.MAX_AI_LETTER_LENGTH)
        self.assertIn(expected, read(STATIC / "letter.html"))


class TrackerTextDisplayTests(unittest.TestCase):
    def test_tracker_cards_keep_text_only_in_edit_dialog(self):
        script = read(STATIC / "js" / "tracker.js")
        css = read(STATIC / "css" / "tracker.css")
        html = read(STATIC / "tracker.html")

        # Полный текст остаётся в форме редактирования, но не выводится на карточках.
        self.assertIn('vacancyTextEl.value = loadedTexts.vacancy_text || "";', script)
        self.assertIn('resumeTextEl.value = loadedTexts.resume_text || "";', script)
        self.assertIn('id="vacancyText"', html)
        self.assertIn('id="resumeText"', html)
        self.assertNotIn("createTextDisclosure", script)
        card_code = script.split("function createJobCard(job)", 1)[1].split("function render()", 1)[0]
        self.assertNotIn("job.vacancy_text", card_code)
        self.assertNotIn("job.resume_text", card_code)
        self.assertNotIn("job-text-disclosure", css)


if __name__ == "__main__":
    unittest.main()
