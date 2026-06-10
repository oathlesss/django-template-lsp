import pytest
from djlsp.index import WorkspaceIndex
from djlsp.parser import TemplateParser, clear_completions_cache
from lsprotocol.types import DiagnosticSeverity

from tests.test_parser import create_parser


def diagnostic_messages(parser: TemplateParser):
    """Run diagnostics and return list of (message, severity) tuples."""
    return [(d.message, d.severity) for d in parser.diagnostics()]


def test_diagnostics_clean_template():
    """A template using only known variables should produce no diagnostics."""
    parser = create_parser("{{ blog }}")
    diags = diagnostic_messages(parser)
    assert len(diags) == 0


def test_diagnostics_unresolved_variable():
    """Unknown variable should produce a warning."""
    parser = create_parser("{{ nonexistent }}")
    diags = diagnostic_messages(parser)
    assert any("nonexistent" in msg and DiagnosticSeverity.Warning == sev
               for msg, sev in diags)


def test_diagnostics_known_variable_no_warning():
    """Variable in template context should not warn."""
    parser = create_parser("{{ blog }}")
    diags = diagnostic_messages(parser)
    assert not any("blog" in msg for msg, _ in diags)


def test_diagnostics_builtins_no_warning():
    """Python builtins True/False/None should not warn."""
    parser = create_parser("{{ True }} {{ False }} {{ None }}")
    diags = diagnostic_messages(parser)
    assert len(diags) == 0


def test_diagnostics_known_variable_with_attr():
    """Known variable with attribute access should not warn."""
    parser = create_parser("{{ blog.0 }}")
    diags = diagnostic_messages(parser)
    assert not any("blog" in msg for msg, _ in diags)


def test_diagnostics_unresolved_url():
    """Unknown URL name should produce a warning."""
    parser = create_parser("{% url 'nonexistent:url' %}")
    diags = diagnostic_messages(parser)
    assert any("nonexistent:url" in msg for msg, _ in diags)


def test_diagnostics_known_url():
    """Known URL name should not warn."""
    parser = create_parser("{% url 'website:home' %}")
    diags = diagnostic_messages(parser)
    assert not any("Unresolved URL" in msg for msg, _ in diags)


def test_diagnostics_template_not_found_extends():
    """Missing extends template should warn."""
    parser = create_parser("{% extends 'nonexistent.html' %}")
    diags = diagnostic_messages(parser)
    assert any("nonexistent.html" in msg and "not found" in msg
               for msg, _ in diags)


def test_diagnostics_template_not_found_include():
    """Missing include template should warn."""
    parser = create_parser("{% include 'nonexistent.html' %}")
    diags = diagnostic_messages(parser)
    assert any("nonexistent.html" in msg and "not found" in msg
               for msg, _ in diags)


def test_diagnostics_known_template_extends():
    """Known extends template should not warn."""
    parser = create_parser("{% extends 'base.html' %}")
    diags = diagnostic_messages(parser)
    assert not any("not found" in msg for msg, _ in diags)


def test_diagnostics_block_mismatch():
    """Mismatched endblock name should warn."""
    parser = create_parser(
        "{% block header %}\ncontent\n{% endblock footer %}"
    )
    diags = diagnostic_messages(parser)
    assert any("Block name mismatch" in msg for msg, _ in diags)


def test_diagnostics_block_match():
    """Matched block/endblock should not warn."""
    parser = create_parser(
        "{% block header %}\ncontent\n{% endblock header %}"
    )
    diags = diagnostic_messages(parser)
    assert not any("Block name mismatch" in msg for msg, _ in diags)


def test_diagnostics_unmatched_endblock():
    """Endblock without opening block should warn."""
    parser = create_parser("{% endblock %}")
    diags = diagnostic_messages(parser)
    assert any("Unexpected" in msg for msg, _ in diags)


def test_diagnostics_tag_without_load():
    """Unloaded custom tag should warn."""
    parser = create_parser("{% get_homepage %}")
    diags = diagnostic_messages(parser)
    assert any("get_homepage" in msg and "load" in msg.lower()
               for msg, _ in diags)


def test_diagnostics_loaded_tag_no_warning():
    """Loaded custom tag should not warn."""
    parser = create_parser("{% load website %}\n{% get_homepage %}")
    diags = diagnostic_messages(parser)
    assert not any("get_homepage" in msg for msg, _ in diags)


def test_diagnostics_builtin_tag_no_warning():
    """Builtin tags should never warn about load."""
    for tag in ["url", "for", "if", "block", "extends", "include", "static"]:
        parser = create_parser("{% " + tag + " %}")
        diags = diagnostic_messages(parser)
        assert not any("load" in msg.lower() and tag in msg
                       for msg, _ in diags), f"builtin {tag} warned incorrectly"


def test_diagnostics_type_hint_silences_warning():
    """Type hint should make a variable known."""
    parser = create_parser(
        "{# type customer: str #}\n{{ customer }}"
    )
    diags = diagnostic_messages(parser)
    assert not any("customer" in msg for msg, _ in diags)


def test_diagnostics_multiple_issues():
    """Template with multiple issues should report all of them."""
    parser = create_parser(
        "{% extends 'missing.html' %}\n"
        "{{ bad_var }}\n"
        "{% url 'bad:url' %}\n"
    )
    diags = diagnostic_messages(parser)
    assert len(diags) >= 3
