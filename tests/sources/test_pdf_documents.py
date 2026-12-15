"""The one place PyMuPDF documents are opened: a turn per document in low-memory mode,
and MuPDF's memory released whenever no document is open."""
import ast
import threading
from pathlib import Path

import pymupdf
import pytest

from paperloom.sources import pdf_documents
from paperloom.sources.pdf_documents import open_document


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "paper.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "Hello")
        document.save(path)
    return path


@pytest.fixture
def releases(monkeypatch):
    calls = []
    monkeypatch.setattr(pdf_documents, "release_memory", lambda: calls.append(1))
    return calls


def _two_readers(pdf):
    """The order in which two threads hold documents when the second asks while the first is open."""
    events, first_open, second_open = [], threading.Event(), threading.Event()

    def first():
        with open_document(pdf):
            events.append("first in")
            first_open.set()
            second_open.wait(.5)
            events.append("first out")

    def second():
        first_open.wait(5)
        with open_document(pdf):
            events.append("second in")
            second_open.set()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    return events


def test_low_memory_mode_opens_one_document_at_a_time(pdf, releases, monkeypatch):
    monkeypatch.setenv("PAPERLOOM_LOW_MEMORY", "1")
    assert _two_readers(pdf) == ["first in", "first out", "second in"]
    assert len(releases) == 2


def test_documents_overlap_normally_and_memory_is_released_once_all_close(pdf, releases, monkeypatch):
    monkeypatch.delenv("PAPERLOOM_LOW_MEMORY", raising=False)
    assert _two_readers(pdf) == ["first in", "second in", "first out"]
    assert len(releases) == 1


@pytest.mark.parametrize("low_memory", [True, False])
def test_nested_documents_release_after_the_outer_one(pdf, releases, monkeypatch, low_memory):
    if low_memory:
        monkeypatch.setenv("PAPERLOOM_LOW_MEMORY", "1")
    else:
        monkeypatch.delenv("PAPERLOOM_LOW_MEMORY", raising=False)
    with open_document(pdf) as outer:
        with open_document(pdf) as inner:
            assert inner.page_count == outer.page_count == 1
        assert releases == []
    assert len(releases) == 1 and outer.is_closed


def test_a_document_that_fails_to_open_gives_up_its_turn(tmp_path, pdf, releases, monkeypatch):
    monkeypatch.setenv("PAPERLOOM_LOW_MEMORY", "1")
    with pytest.raises(RuntimeError):
        with open_document(tmp_path / "missing.pdf"):
            pass
    def reopen():
        with open_document(pdf):
            pass

    other = threading.Thread(target=reopen)
    other.start()
    other.join(5)
    assert not other.is_alive() and len(releases) == 2


def test_release_memory_runs():
    pdf_documents.release_memory()


def test_every_document_is_opened_through_the_gate():
    root = Path(pdf_documents.__file__).parents[1]
    direct = []
    for path in root.rglob("*.py"):
        if path.name == "pdf_documents.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"open", "Document"}
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in {"fitz", "pymupdf"}):
                direct.append(f"{path.relative_to(root)}:{node.lineno}")
    assert direct == []
