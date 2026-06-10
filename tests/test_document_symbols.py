from lsprotocol.types import SymbolKind

from tests.test_parser import create_parser


def test_document_symbols_extends():
    parser = create_parser("{% extends 'base.html' %}")
    symbols = parser.document_symbols()
    assert len(symbols) == 1
    assert symbols[0].name == "extends: base.html"
    assert symbols[0].kind == SymbolKind.File


def test_document_symbols_include():
    parser = create_parser("{% include 'sidebar.html' %}")
    symbols = parser.document_symbols()
    assert len(symbols) == 1
    assert symbols[0].name == "include: sidebar.html"
    assert symbols[0].kind == SymbolKind.File


def test_document_symbols_block():
    parser = create_parser("{% block content %}\n<p>hello</p>\n{% endblock %}")
    symbols = parser.document_symbols()
    assert len(symbols) == 1
    assert symbols[0].name == "content"
    assert symbols[0].kind == SymbolKind.Module


def test_document_symbols_multiple():
    parser = create_parser(
        "{% extends 'base.html' %}\n"
        "{% block header %}\n"
        "<h1>Title</h1>\n"
        "{% endblock %}\n"
        "{% block content %}\n"
        "<p>Body</p>\n"
        "{% endblock %}\n"
        "{% include 'footer.html' %}\n"
    )
    symbols = parser.document_symbols()
    names = [s.name for s in symbols]
    assert "extends: base.html" in names
    assert "header" in names
    assert "content" in names
    assert "include: footer.html" in names
    assert len(symbols) == 4


def test_document_symbols_empty():
    parser = create_parser("{{ blog }}")
    symbols = parser.document_symbols()
    assert symbols == []
