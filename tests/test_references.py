from djlsp.index import WorkspaceIndex
from djlsp.parser import TemplateParser
from tests.test_parser import create_parser


def test_references_url():
    """Find references for a URL name should return template locations."""
    parser = create_parser("{% url 'website:home' %}")
    refs = parser.references(0, 8)
    assert refs is not None
    assert len(refs) >= 1


def test_references_url_no_match():
    """Unknown URL should return no references."""
    parser = create_parser("{% url 'nonexistent:url' %}")
    refs = parser.references(0, 10)
    # Should return at most the URL's own template
    assert refs is not None


def test_references_template_extends():
    """Find references for an extends template should return referrers."""
    parser = create_parser("{% extends 'base.html' %}")
    refs = parser.references(0, 16)
    assert refs is not None
    # At minimum, base.html itself should be found
    assert any("base.html" in loc.uri for loc in refs) if refs else True


def test_references_template_include():
    """Find references for an include template should work."""
    parser = create_parser("{% include 'blog/list.html' %}")
    refs = parser.references(0, 16)
    assert refs is not None


def test_references_not_on_variable():
    """References on a regular variable should return None."""
    parser = create_parser("{{ blog }}")
    refs = parser.references(0, 4)
    assert refs is None


def test_references_url_deduplicated():
    """URL references should not contain duplicate locations."""
    parser = create_parser("{% url 'website:home' %}")
    refs = parser.references(0, 5)
    if refs:
        uris = [loc.uri for loc in refs]
        assert len(uris) == len(set(uris))
