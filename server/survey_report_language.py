"""Language selection and links for standalone evidence reports."""

from contextlib import contextmanager
from contextvars import ContextVar
from html import escape
from pathlib import Path

from house_survey_store import atomic_bytes


language = ContextVar("survey_report_language", default="en")


def tr(chinese, english, *values):
    template = english if language.get() == "en" else chinese
    return template.format(*values) if values else template


@contextmanager
def in_language(value):
    token = language.set(value)
    try:
        yield
    finally:
        language.reset(token)


def write_report(path, html, script):
    english_name = escape(path.name, quote=True)
    chinese_name = escape(path.stem + ".zh.html", quote=True)
    navigation = (
        '<nav aria-label="Language / 语言" data-report-language style="padding:12px 0">'
        f'<a lang="en" hreflang="en" href="{english_name}?lang=en"'
        + tr('', ' aria-current="page"') + '>English</a> · '
        f'<a lang="zh-Hans" hreflang="zh-Hans" href="{chinese_name}?lang=zh-Hans"'
        + tr(' aria-current="page"', '') + '>中文</a></nav>'
    )
    html = html.replace("<main>", "<main>" + navigation, 1)
    html = html.replace("</head>", f'<script defer src="{script}"></script></head>', 1)
    target = path if language.get() == "en" else path.with_suffix(".zh.html")
    atomic_bytes(target, html.encode("utf-8"))


def write_language_script(directory):
    source = Path(__file__).with_name("survey-report-language.js")
    atomic_bytes(directory / source.name, source.read_bytes())
