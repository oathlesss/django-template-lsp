from lsprotocol.types import CompletionItemKind, InsertTextFormat

from tests.test_parser import create_parser


def test_snippet_completions_after_tag_open():
    """After {% (space), snippet completions should appear."""
    parser = create_parser("{% ")
    completions = parser.completions(0, 3)
    labels = [c.label for c in completions]
    assert "for  (snippet)" in labels
    assert "if  (snippet)" in labels
    assert "block  (snippet)" in labels
    assert "url  (snippet)" in labels


def test_snippet_has_insert_text_format():
    """Snippet completions should have InsertTextFormat.Snippet."""
    parser = create_parser("{% ")
    completions = parser.completions(0, 3)
    snippets = [c for c in completions if "(snippet)" in c.label]
    assert len(snippets) > 0
    for s in snippets:
        assert s.insert_text_format == InsertTextFormat.Snippet
        assert s.insert_text is not None
        assert s.kind == CompletionItemKind.Snippet


def test_snippet_for_block():
    """The for snippet should expand to a full for/endfor block."""
    parser = create_parser("{% ")
    completions = parser.completions(0, 3)
    for_snippet = next(c for c in completions if c.label == "for  (snippet)")
    assert "${1:item}" in for_snippet.insert_text
    assert "endfor" in for_snippet.insert_text


def test_snippet_block_named():
    """The block snippet should use the same name in block and endblock."""
    parser = create_parser("{% ")
    completions = parser.completions(0, 3)
    block_snippet = next(c for c in completions if c.label == "block  (snippet)")
    assert "${1:name}" in block_snippet.insert_text
    # endblock should reference the same placeholder ${1:name}
    assert "endblock ${1:name}" in block_snippet.insert_text


def test_comment_snippet():
    """After {# (space), comment snippets should appear."""
    parser = create_parser("{# ")
    completions = parser.completions(0, 3)
    labels = [c.label for c in completions]
    assert "type  (snippet)" in labels
    type_snippet = next(c for c in completions if c.label == "type  (snippet)")
    assert "type ${1:var}" in type_snippet.insert_text
    assert type_snippet.insert_text_format == InsertTextFormat.Snippet


def test_snippet_sort_order():
    """Snippets should sort before regular completions."""
    parser = create_parser("{% ")
    completions = parser.completions(0, 3)
    # All snippets should appear first
    snippet_indices = [
        i for i, c in enumerate(completions) if "(snippet)" in c.label
    ]
    non_snippet_indices = [
        i for i, c in enumerate(completions) if "(snippet)" not in c.label
    ]
    if snippet_indices and non_snippet_indices:
        assert max(snippet_indices) < min(
            non_snippet_indices
        ), "Snippets should sort before regular completions"
