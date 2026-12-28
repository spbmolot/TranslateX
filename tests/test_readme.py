"""
Проверки страницы проекта: относительные ссылки в README ведут на
существующие файлы, а русская и английская версии не расходятся по структуре.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
READMES = ["README.md", "README.en.md"]

_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
_COMMENT = re.compile(r"<!--.*?-->", re.S)


def _text(name: str) -> str:
    return _COMMENT.sub("", (ROOT / name).read_text(encoding="utf-8"))


def _relative_links(name: str):
    for target in _LINK.findall(_text(name)):
        if not target.startswith(("http://", "https://", "#", "mailto:")):
            yield target.split("#", 1)[0]


@pytest.mark.parametrize("name", READMES)
def test_relative_links_point_to_existing_files(name):
    missing = [t for t in _relative_links(name) if not (ROOT / t).exists()]
    assert missing == []


def test_readmes_link_to_each_other():
    assert "README.en.md" in set(_relative_links("README.md"))
    assert "README.md" in set(_relative_links("README.en.md"))


def test_translations_have_the_same_sections():
    def levels(name):
        return [len(m) for m in re.findall(r"^(#+) ", _text(name), re.M)]

    assert levels("README.md") == levels("README.en.md")
