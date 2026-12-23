"""The docs have to keep up with the code: every link works, and everything they name exists."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Cloud Build runs the tests inside the Docker image, which has no docs.
pytestmark = pytest.mark.skipif(not (ROOT / "docs").is_dir(), reason="no docs in this copy")

PAGES = [
    path
    for path in (ROOT / "README.md", *ROOT.glob("docs/**/*.md"), *ROOT.glob("evaluation/**/*.md"))
    if path.is_file()
]
CODE_FILES = [
    path
    for folder in ("app", "evaluation", "ingest", "frontend/src")
    for path in (ROOT / folder).rglob("*")
    if path.suffix in (".py", ".js", ".jsx", ".ts")
]

_CODE_BLOCK = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
_FUNCTION = re.compile(r"`(\w+)\(\)`")
_REPO_PATH = re.compile(r"\b(?:app|docs|evaluation|ingest|scripts|tests)/[\w./-]*\.[a-z]+\b")
_MODULE = re.compile(r"python -m ((?:app|evaluation|ingest)[\w.]*)")

every_page = pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))


def _links(page: Path) -> list[tuple[str, Path, str]]:
    """The text, file and #anchor of every link that stays inside this repository."""
    text = _CODE_BLOCK.sub("", page.read_text(encoding="utf-8"))
    links = []
    for label, target in _LINK.findall(text):
        if not re.match(r"[a-z]+:", target):
            path, _, anchor = target.partition("#")
            links.append((label, (page.parent / path).resolve() if path else page, anchor))
    return links


def _anchors(page: Path) -> set[str]:
    """The anchors GitHub makes from a page's headings."""
    text = _CODE_BLOCK.sub("", page.read_text(encoding="utf-8"))
    headings = re.findall(r"^#+ (.+)$", text, re.MULTILINE)
    return {
        re.sub(r"[^\w\- ]", "", _LINK.sub(r"\1", heading).lower()).replace(" ", "-")
        for heading in headings
    }


def _defines(path: Path, name: str) -> bool:
    keyword = r"\s*(?:export )?(?:async )?(?:def|class|function|const)"
    pattern = rf"^(?:{keyword} {name}\b|{name}\s*[:=])"
    return re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE) is not None


@every_page
def test_links_work(page):
    broken = [
        f"{path.name}#{anchor}" if anchor else str(path)
        for _, path, anchor in _links(page)
        if not path.exists() or (anchor and anchor not in _anchors(path))
    ]
    assert not broken


@every_page
def test_a_name_that_links_to_a_file_is_defined_in_it(page):
    wrong = []
    for label, path, _ in _links(page):
        name = re.fullmatch(r"`(\w+)(?:\(\))?`", label)
        if name and path.suffix in (".py", ".js", ".jsx", ".ts") and not _defines(path, name[1]):
            wrong.append(f"{name[1]} isn't in {path.name}")
    assert not wrong


@every_page
def test_functions_files_and_commands_exist(page):
    text = page.read_text(encoding="utf-8")
    missing = [
        name
        for name in sorted(set(_FUNCTION.findall(text)))
        if not any(_defines(path, name) for path in CODE_FILES)
    ]
    missing += [
        path
        for path in sorted(set(_REPO_PATH.findall(text)))
        if not (ROOT / path).exists() and not (page.parent / path).exists()
    ]
    missing += [
        module
        for module in sorted(set(_MODULE.findall(text)))
        if not (ROOT / f"{module.replace('.', '/')}.py").exists()
    ]
    assert not missing
