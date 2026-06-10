import hashlib
import logging
import os
import re
import time
from functools import cached_property
from re import Match
from textwrap import dedent

import jedi
from jedi.api.classes import Completion
from lsprotocol.types import (
    CodeAction,
    CodeActionKind,
    Command,
    CompletionItem,
    CompletionItemKind,
    Diagnostic,
    DiagnosticSeverity,
    DocumentSymbol,
    FoldingRange,
    FoldingRangeKind,
    Hover,
    InlayHint,
    InlayHintKind,
    InsertTextFormat,
    Location,
    Position,
    Range,
    SemanticTokenModifiers,
    SemanticTokenTypes,
    SymbolKind,
    TextEdit,
    WorkspaceEdit,
)
from pygls.workspace import TextDocument

from djlsp.constants import BUILTIN
from djlsp.index import Variable, WorkspaceIndex

logger = logging.getLogger(__name__)

RE_TAGS_NO_CONTEXT = re.compile(r"{% ?(end.*|comment|csrf_token|debug|spaceless)")

_MOST_RECENT_COMPLETIONS: dict[str, Completion] = {}


def clear_completions_cache():
    _MOST_RECENT_COMPLETIONS.clear()


class TemplateParser:
    def __init__(
        self,
        workspace_index: WorkspaceIndex,
        jedi_project: jedi.Project,
        document: TextDocument,
    ):
        self.workspace_index: WorkspaceIndex = workspace_index
        self.jedi_project: jedi.Project = jedi_project
        self.document: TextDocument = document

    @cached_property
    def loaded_libraries(self):
        re_loaded = re.compile(r".*{% ?load ([\w ]*) ?%}$")
        loaded = {BUILTIN}
        for line in self.document.lines:
            if match := re_loaded.match(line):
                loaded.update(
                    [
                        lib
                        for lib in match.group(1).strip().split(" ")
                        if lib in self.workspace_index.libraries
                    ]
                )
        logger.debug(f"Loaded libraries: {loaded}")
        return loaded

    def get_context(self, *, line, character):
        # add global template context
        context = self.workspace_index.global_template_context.copy()
        if "/templates/" in self.document.path:
            template_name = self.document.path.split("/templates/", 1)[1]
            if template := self.workspace_index.templates.get(template_name):
                context.update(template.context)

        # Update type definations based on template type comments
        # {# type some_variable: full.python.path.to.class #}
        re_type = re.compile(r".*{# type (\w+) ?: ?(.*?) ?#}.*")
        for src_line in self.document.lines:
            if match := re_type.match(src_line):
                variable = match.group(1)
                variable_type = match.group(2)
                context[variable] = Variable(type=variable_type)

        scoped_tags = [
            (
                "for",
                re.compile(r".*{% ?for ([\w ,]*) in ([\w.]+).*$"),
                re.compile(r".*{% ?endfor"),
            ),
            (
                "with",
                re.compile(r".*{% ?with (.+) ?%}.*"),
                re.compile(r".*{% ?endwith"),
            ),
        ]
        stack = []
        for line_idx, src_line in enumerate(self.document.lines):
            # only analyze until the current line
            if line and line_idx > line:
                break

            for tag_name, re_start, re_end in scoped_tags:
                if match := re_start.match(src_line):
                    stack.append((tag_name, match))
                    break
                elif match := re_end.match(src_line):
                    if not stack:
                        logger.debug("Closing tag has no matching opening tag")
                        break
                    found_tag, _ = stack.pop()
                    if found_tag != tag_name:
                        # TODO: show warning to user
                        logger.debug("Closing tag does not match opening")
                    break

        if stack:
            logger.debug(f"Stack not empty for {line=} {len(stack)=}:")
        for tag_name, match in stack:
            logger.debug(f"  {tag_name} {match!r} {match.groups()!r}")

            if tag_name == "for":
                context["forloop"] = Variable(type="_DjangoForLoop")
                loop_variables, variable = (
                    match.group(1).strip(),
                    match.group(2).strip(),
                )
                variable = self._django_variable_to_python(variable, context)
                if "," in loop_variables:
                    for var_idx, loop_var in enumerate(loop_variables.split(",")):
                        context[loop_var.strip()] = Variable(
                            value=f"next(iter({variable}))[{var_idx}]"
                        )
                else:
                    context[loop_variables.strip()] = Variable(
                        value=f"next(iter({variable}))"
                    )

            if tag_name == "with":
                for assignment in match.group(1).split(" "):
                    split_assignment = assignment.split("=")
                    if len(split_assignment) == 2:
                        context[split_assignment[0].strip()] = Variable(
                            value=self._django_variable_to_python(
                                split_assignment[1].strip(), context
                            )
                        )

        # As tag
        # TODO: integrate into scope matcher
        re_as = re.compile(r".*{%.*as ([\w ]+) %}.*$")
        for src_line in self.document.lines:
            if match := re_as.match(src_line):
                for variable in match.group(1).split(" "):
                    if variable_stripped := variable.strip():
                        context[variable_stripped] = Variable()

        return context

    def create_jedi_script(
        self,
        code,
        *,
        context=None,
        line=None,
        character=None,
        transform_code=True,
        execute_last_function=True,
    ) -> jedi.Script:
        """
        Generate jedi Script based on template context and given code.
        """
        if context is None:
            context = self.get_context(line=line, character=character)

        script_lines = []
        if re.search(r"{% ?for ", self.document.source):
            script_lines.append(
                dedent('''
                    class _DjangoForLoop:
                        """Django for loop context"""
                        counter: int
                        counter0: int
                        revcounter: int
                        revcounter0: int
                        first: bool
                        last: bool
                        parentloop: "_DjangoForLoop"
                    ''')
            )

        for variable_name, variable in context.items():
            if variable.type:
                variable_type_aliased = variable.type
                # allow to use more complex types by splitting them into segments
                # and try to import them separatly
                for imp in set(filter(None, re.split(r"\[|\]| |,", variable.type))):
                    variable_import = ".".join(imp.split(".")[:-1])
                    if variable_import == "":
                        continue

                    # create import alias to allow variable to have same name as module
                    import_alias = (
                        "__" + hashlib.md5(variable_import.encode()).hexdigest()
                    )
                    variable_type_aliased = variable_type_aliased.replace(
                        variable_import, import_alias
                    )
                    script_lines.append(f"import {variable_import} as {import_alias}")

                script_lines.append(f"{variable_name}: {variable_type_aliased}")
            else:
                script_lines.append(f"{variable_name} = {variable.value or None}")

        # Add user code
        if transform_code:
            script_lines.append(
                self._django_variable_to_python(
                    code, context, execute_last_function=execute_last_function
                )
            )
            logger.debug(
                "\n".join(["=== Jedi script ===", *script_lines, "=== End script ==="])
            )
        else:
            script_lines.append(code)

        return jedi.Script(code="\n".join(script_lines), project=self.jedi_project)

    def _django_variable_to_python(
        self, variable: str, context, *, execute_last_function=True
    ):
        def join_path(*segments: str):
            return ".".join(filter(None, segments))

        if not variable:
            return ""

        start_time = time.time()
        res = ""
        segments = variable.split(".")
        for idx, seg in enumerate(segments):
            # django uses abc.0 for list index lookup, replace those with abc[0]
            if seg.isdigit() and idx > 0:
                res = f"{res}[{seg}]"
                continue

            # django does some magic (e.g. call function automaticaly,
            # use attribute access for dictionaries, ...)
            # try to infer the correct python syntax
            infer = self.create_jedi_script(
                join_path(res, seg), context=context, transform_code=False
            ).infer()
            if not infer:
                logger.debug(
                    f"Failed to transform variable '{variable}' (got until {res})"
                )
                return variable

            # django calls functions automaticaly
            if infer[0].type == "function" and (
                execute_last_function if idx == (len(segments) - 1) else True
            ):
                res = join_path(res, seg) + "()"
            else:
                res = join_path(res, seg)

        if variable.endswith("."):
            res += "."

        total_time = time.time() - start_time
        logger.debug(
            f"Variable '{variable}' transformed to '{res}' in {total_time:.4f}s"
        )

        return res

    def _jedi_type_to_completion_kind(self, comp_type: str) -> CompletionItemKind:
        """Map Jedi completion types to LSP CompletionItemKind."""
        # https://jedi.readthedocs.io/en/latest/docs/api-classes.html#jedi.api.classes.BaseName.type
        kind_mapping = {
            "class": CompletionItemKind.Class,
            "instance": CompletionItemKind.Variable,
            "keyword": CompletionItemKind.Keyword,
            "module": CompletionItemKind.Module,
            "param": CompletionItemKind.Variable,
            "path": CompletionItemKind.File,
            "property": CompletionItemKind.Property,
            "statement": CompletionItemKind.Variable,
            "function": CompletionItemKind.Function,
        }
        return kind_mapping.get(comp_type, CompletionItemKind.Field)

    ###################################################################################
    # Completions
    ###################################################################################
    def completions(self, line, character):
        line_fragment = self.document.lines[line][:character]
        matchers = [
            (re.compile(r".*{% ?load ([\w ]*)$"), self.get_load_completions),
            (re.compile(r".*{% ?block ([\w]*)$"), self.get_block_completions),
            (re.compile(r".*{% ?endblock ([\w]*)$"), self.get_endblock_completions),
            (re.compile(r""".*{% ?url ('|")([\w\-:]*)$"""), self.get_url_completions),
            (
                re.compile(r".*{% ?static ('|\")([\w\-\.\/]*)$"),
                self.get_static_completions,
            ),
            (
                re.compile(r""".*{% ?(extends|include) ('|")([\w\-:]*)$"""),
                self.get_template_completions,
            ),
            (re.compile(r"^.*{% ?(\w*)$"), self.get_tag_completions),
            (
                re.compile(r"^.*({%|{{).*?\|(\w*)$"),
                self.get_filter_completions,
            ),
            (
                re.compile(r"^.*{# type \w+ ?: ?([\w\d_\.]*)$"),
                self.get_type_comment_complations,
            ),
            (
                re.compile(r".*({{|{% \w+ ).*?([\w\d_\.]*)$"),
                self.get_context_completions,
            ),
            # Comment snippet trigger
            (
                re.compile(r".*{# $"),
                self.get_comment_snippets,
            ),
        ]

        for regex, completion in matchers:
            if match := regex.match(line_fragment):
                # Sort completions because some editors (Helix) will use order
                # as is and wont use sort_text.
                return list(
                    sorted(
                        completion(match, line=line, character=character),
                        key=lambda comp: (
                            comp.sort_text if comp.sort_text else comp.label
                        ),
                    )
                )
        return []

    def get_load_completions(self, match: Match, **kwargs):
        prefix = match.group(1).split(" ")[-1]
        logger.debug(f"Find load matches for: {prefix}")
        return [
            CompletionItem(label=lib, kind=CompletionItemKind.Module)
            for lib in self.workspace_index.libraries.keys()
            if lib != BUILTIN and lib.startswith(prefix)
        ]

    def get_block_completions(self, match: Match, **kwargs):
        prefix = match.group(1).strip()
        logger.debug(f"Find block matches for: {prefix}")
        block_names = []
        re_extends = re.compile(r""".*{% ?extends ['"](.*)['"] ?%}.*""")
        if m := re_extends.search(self.document.source):
            logger.debug(f"Finding available block names for {m.group(1)}")
            block_names = self._recursive_block_names(m.group(1))

        used_block_names = []
        re_block = re.compile(r"{% *block ([\w]*) *%}")
        for line in self.document.lines:
            if matches := re_block.findall(line):
                used_block_names.extend(matches)

        return [
            CompletionItem(label=name, kind=CompletionItemKind.Property)
            for name in block_names
            if name not in used_block_names and name.startswith(prefix)
        ]

    def get_endblock_completions(self, match: Match, line, character):
        prefix = match.group(1).strip()
        logger.debug(f"Find endblock matches for: {prefix}")
        items = {}

        re_block = re.compile(r"{% *block ([\w]*) *%}")
        for text_line in self.document.lines[:line]:
            if matches := re_block.findall(text_line):
                for name in reversed(matches):
                    items.setdefault(
                        name,
                        CompletionItem(
                            label=name,
                            sort_text=f"{999 - len(items)}: {name}",
                            kind=CompletionItemKind.Property,
                        ),
                    )
        return [item for item in items.values() if item.label.startswith(prefix)]

    def _recursive_block_names(self, template_name, looked_up_templates=None):
        looked_up_templates = looked_up_templates if looked_up_templates else []
        looked_up_templates.append(template_name)

        block_names = []
        if template := self.workspace_index.templates.get(template_name):
            block_names.extend(template.blocks)
            if template.extends and template.extends not in looked_up_templates:
                block_names.extend(
                    self._recursive_block_names(template.extends, looked_up_templates)
                )
        return list(set(block_names))

    def get_static_completions(self, match: Match, **kwargs):
        prefix = match.group(2)
        logger.debug(f"Find static matches for: {prefix}")
        return [
            CompletionItem(label=static_file, kind=CompletionItemKind.File)
            for static_file in self.workspace_index.static_files
            if static_file.startswith(prefix)
        ]

    def get_url_completions(self, match: Match, **kwargs):
        prefix = match.group(2)
        logger.debug(f"Find url matches for: {prefix}")
        return [
            CompletionItem(
                label=url.name,
                documentation=url.docs,
                kind=CompletionItemKind.Reference,
            )
            for url in self.workspace_index.urls.values()
            if url.name.startswith(prefix)
        ]

    def get_template_completions(self, match: Match, **kwargs):
        prefix = match.group(3)
        logger.debug(f"Find {match.group(1)} matches for: {prefix}")
        return [
            CompletionItem(label=template, kind=CompletionItemKind.File)
            for template in self.workspace_index.templates
            if template.startswith(prefix)
        ]

    def get_tag_completions(self, match: Match, line, character):
        prefix = match.group(1)
        logger.debug(f"Find tag matches for: {prefix}")

        # Snippet completions when tag start has space but no tag name yet
        if prefix == "" and match.group(0).endswith("{% "):
            return self.get_snippet_completions(match, line=line, character=character)

        # Get all avaible tags in template
        available_tags = {
            tag.name: tag
            for lib_name in self.loaded_libraries
            for tag in self.workspace_index.libraries.get(lib_name).tags.values()
        }

        # Collect all tags above the current cursor position
        collected_tags = []
        tag_re = re.compile(r"{% ?(\w+).*?%}")
        for text_line in self.document.lines[:line]:
            for tag_name in tag_re.findall(text_line):
                if tag := available_tags.get(tag_name):
                    collected_tags.append(tag)

        # Add all tag completions
        tags = {}
        for tag in available_tags.values():
            tags[tag.name] = CompletionItem(
                label=tag.name,
                documentation=tag.docs,
                sort_text=f"999: {tag.name}",
                kind=CompletionItemKind.Keyword,
            )

        # Add all inner/closing tags
        for index, tag in enumerate(reversed(collected_tags)):
            for tag_name in filter(None, [*tag.inner_tags, tag.closing_tag]):
                tags.setdefault(
                    tag_name,
                    CompletionItem(
                        label=tag_name,
                        sort_text=f"{index}: {tag_name}",
                        kind=CompletionItemKind.Keyword,
                    ),
                )

        return [tag for tag in tags.values() if tag.label.startswith(prefix)]

    def get_snippet_completions(self, match, **kwargs):
        """Return snippet completions for common Django template patterns."""
        snippets = [
            ("for", "for ${1:item} in ${2:items} %}\n    $0\n{% endfor"),
            ("if", "if ${1:condition} %}\n    $0\n{% endif"),
            ("ife", "if ${1:condition} %}\n    $0\n{% elif ${2:other} %}\n    \n{% else %}\n    \n{% endif"),
            ("url", "url '${1:name}'$0"),
            ("block", "block ${1:name} %}\n    $0\n{% endblock ${1:name}"),
            ("static", "static '${1:path}'$0"),
            ("with", "with ${1:var}=${2:value} %}\n    $0\n{% endwith"),
            ("extends", "extends '${1:base.html}'$0"),
            ("include", "include '${1:template}'$0"),
            ("load", "load ${1:library}$0"),
            ("comment", "comment %}\n    $0\n{% endcomment"),
        ]
        return [
            CompletionItem(
                label=f"{trigger}  (snippet)",
                insert_text=body,
                insert_text_format=InsertTextFormat.Snippet,
                kind=CompletionItemKind.Snippet,
                sort_text=f"000:{trigger}",
                detail=f"{{% {trigger} %}} ...",
            )
            for trigger, body in snippets
        ]

    def get_comment_snippets(self, match, **kwargs):
        """Return snippet completions for Django comments."""
        return [
            CompletionItem(
                label="type  (snippet)",
                insert_text="type ${1:var}: ${2:module.Class} #}$0",
                insert_text_format=InsertTextFormat.Snippet,
                kind=CompletionItemKind.Snippet,
                sort_text="000:type",
                detail="{# type var: module.Class #}",
            ),
        ]

    def get_filter_completions(self, match: Match, **kwargs):
        prefix = match.group(2)
        logger.debug(f"Find filter matches for: {prefix}")
        filters = []
        for lib_name in self.loaded_libraries:
            if lib := self.workspace_index.libraries.get(lib_name):
                filters.extend(
                    [
                        CompletionItem(
                            label=filt.name,
                            documentation=filt.docs,
                            kind=CompletionItemKind.Function,
                        )
                        for filt in lib.filters.values()
                    ]
                )
        return [
            filter_name
            for filter_name in filters
            if filter_name.label.startswith(prefix)
        ]

    def get_type_comment_complations(self, match: Match, **kwargs):
        prefix = match.group(1)
        logger.debug(f"Find type comment matches for: {prefix}")

        if "." in prefix:
            from_part = ".".join(prefix.split(".")[:-1])
            import_part = prefix.split(".")[-1]
            code = f"from {from_part} import {import_part}"
        else:
            code = f"import {prefix}"

        return [
            CompletionItem(
                label=comp.name, kind=self._jedi_type_to_completion_kind(comp.type)
            )
            for comp in self.create_jedi_script(code, **kwargs).complete()
        ]

    def get_context_completions(self, match: Match, **kwargs):
        prefix = match.group(2)
        logger.debug(f"Find context matches for: {prefix}")

        if RE_TAGS_NO_CONTEXT.match(match.group(1)):
            return []

        def get_sort_text(comp):
            type_sort = {"statement": "1", "property": "2"}.get(comp.type, "9")
            return f"{type_sort}-{comp.name}".lower()

        if "." in prefix:
            # Find . completions with Jedi
            completions = []
            for comp in self.create_jedi_script(prefix, **kwargs).complete():
                if comp.name.startswith("_"):
                    continue

                _MOST_RECENT_COMPLETIONS[comp.name] = comp
                completions.append(
                    CompletionItem(
                        label=comp.name,
                        sort_text=get_sort_text(comp),
                        kind=self._jedi_type_to_completion_kind(comp.type),
                    )
                )
            return completions
        else:
            # Only context completions
            return [
                CompletionItem(
                    label=var_name,
                    sort_text=var_name.lower(),
                    kind=CompletionItemKind.Variable,
                    detail=f"{var_name}: {var.type}",
                    documentation=var.docs,
                )
                for var_name, var in self.get_context(**kwargs).items()
                if var_name.startswith(prefix)
            ]

    @staticmethod
    def resolve_completion(item: CompletionItem):
        if not item.documentation and item.label in _MOST_RECENT_COMPLETIONS:
            completion = _MOST_RECENT_COMPLETIONS[item.label]
            item.detail = f"({completion.type}) {completion.name}"
            item.documentation = completion.docstring()

        return item

    ###########################################################################
    # Document Symbols
    ###########################################################################
    def document_symbols(self):
        symbols = []
        re_extends = re.compile(r"""{%\s*extends\s+['"]([^'"]+)['"]""")
        re_include = re.compile(r"""{%\s*include\s+['"]([^'"]+)['"]""")
        re_block = re.compile(r"{%\s*block\s+(\w+)\s*%}")
        for line_idx, line in enumerate(self.document.lines):
            for ext_match in re_extends.finditer(line):
                name = ext_match.group(1)
                sc, ec = ext_match.span(1)
                symbols.append(DocumentSymbol(
                    name=f"extends: {name}", kind=SymbolKind.File,
                    range=Range(start=Position(line=line_idx, character=0), end=Position(line=line_idx+1, character=0)),
                    selection_range=Range(start=Position(line=line_idx, character=sc), end=Position(line=line_idx, character=ec)),
                ))
            for inc_match in re_include.finditer(line):
                name = inc_match.group(1)
                sc, ec = inc_match.span(1)
                symbols.append(DocumentSymbol(
                    name=f"include: {name}", kind=SymbolKind.File,
                    range=Range(start=Position(line=line_idx, character=0), end=Position(line=line_idx+1, character=0)),
                    selection_range=Range(start=Position(line=line_idx, character=sc), end=Position(line=line_idx, character=ec)),
                ))
            if block_match := re_block.search(line):
                name = block_match.group(1)
                sc, ec = block_match.span(1)
                symbols.append(DocumentSymbol(
                    name=name, kind=SymbolKind.Module,
                    range=Range(start=Position(line=line_idx, character=0), end=Position(line=line_idx+1, character=0)),
                    selection_range=Range(start=Position(line=line_idx, character=sc), end=Position(line=line_idx, character=ec)),
                ))
        return symbols

    ###########################################################################
    # Semantic Tokens
    ###########################################################################

    # Token legend indices (order MUST stay stable)
    TOKEN_TYPES = [
        SemanticTokenTypes.Keyword,       # 0: Django tags
        SemanticTokenTypes.Function,      # 1: Filters
        SemanticTokenTypes.Variable,      # 2: Context variables
        SemanticTokenTypes.String,        # 3: Quoted strings
        SemanticTokenTypes.Namespace,     # 4: Library names in {% load %}
        SemanticTokenTypes.Property,      # 5: Block names
        SemanticTokenTypes.Comment,       # 6: Django comments
    ]
    TOKEN_MODIFIERS = [
        SemanticTokenModifiers.Declaration,     # 0
        SemanticTokenModifiers.Readonly,        # 1
        SemanticTokenModifiers.DefaultLibrary,  # 2
    ]

    def semantic_tokens(self):
        """Return encoded semantic tokens for the entire document."""
        data = []
        prev_line = 0
        prev_char = 0

        # Tag keywords (built-in + library tags) for type 0
        tag_keywords = {
            "autoescape", "block", "comment", "csrf_token", "cycle", "debug",
            "extends", "filter", "firstof", "for", "if", "ifchanged",
            "include", "load", "lorem", "now", "regroup", "resetcycle",
            "spaceless", "templatetag", "url", "verbatim", "widthratio",
            "with", "endautoescape", "endblock", "endcomment", "endfilter",
            "endfor", "endif", "endifchanged", "endspaceless", "endverbatim",
            "endwith", "else", "elif", "empty",
            "blocktrans", "endblocktrans", "blocktranslate", "endblocktranslate",
            "get_available_languages", "get_language_info", "get_current_language",
            "get_current_language_bidi", "trans", "translate",
            "language", "endlanguage",
            "localize", "endlocalize", "timezone", "endtimezone",
            "get_current_timezone",
            "static", "get_static_prefix", "get_media_prefix",
            "cache", "endcache", "get_language_info_list",
        }

        def encode(line_num, char_start, length, type_idx, modifier_flags=0):
            """Encode a token using delta encoding."""
            nonlocal prev_line, prev_char
            delta_line = line_num - prev_line
            delta_char = char_start - (prev_char if delta_line == 0 else 0)
            prev_line = line_num
            prev_char = char_start
            data.extend([delta_line, delta_char, length, type_idx, modifier_flags])

        for line_idx, line in enumerate(self.document.lines):
            pos = 0
            while pos < len(line):
                # Django comment {# ... #}
                if line[pos:].startswith('{#') and pos + 1 < len(line):
                    end = line.index('#}', pos + 2) if '#}' in line[pos+2:] else len(line)
                    encode(line_idx, pos, end - pos + 2, 6)  # type: comment
                    pos = end + 2
                    continue

                # Django tag {% ... %}
                if line[pos:].startswith('{%') and pos + 1 < len(line):
                    end_pos = line.index('%}', pos + 2) if '%}' in line[pos+2:] else len(line)
                    tag_raw = line[pos+2:end_pos]
                    tag_content = tag_raw.strip()

                    # Emit the tag keyword
                    parts = tag_content.split(None, 1)
                    if parts:
                        keyword = parts[0]
                        # Find keyword position in the raw tag (account for leading whitespace)
                        kw_pos = tag_raw.find(keyword)
                        if kw_pos != -1:
                            encode(line_idx, pos + 2 + kw_pos,
                                   len(keyword), 0)  # type: keyword

                            # Emit block name as property
                            if keyword in ("block", "endblock") and len(parts) > 1:
                                name_parts = parts[1].split(None, 1)
                                name = name_parts[0]
                                name_pos = tag_raw.find(name, kw_pos + len(keyword))
                                if name_pos != -1:
                                    encode(line_idx, pos + 2 + name_pos,
                                           len(name), 5)  # type: property

                            # Emit library names as namespace
                            if keyword == "load" and len(parts) > 1:
                                after_kw = kw_pos + len(keyword)
                                for lib in parts[1].split():
                                    lib_pos = tag_raw.find(lib, after_kw)
                                    if lib_pos != -1:
                                        encode(line_idx, pos + 2 + lib_pos, len(lib), 4)

                    pos = end_pos + 2
                    continue

                # Django variable {{ ... }} — highlight the filter names
                if line[pos:].startswith('{{') and pos + 1 < len(line):
                    end_pos = line.index('}}', pos + 2) if '}}' in line[pos+2:] else len(line)
                    var_content = line[pos+2:end_pos]
                    # Emit filter names
                    pipe_pos = var_content.find('|')
                    while pipe_pos != -1:
                        filter_start = pipe_pos + 1
                        filter_end = filter_start
                        while filter_end < len(var_content) and (
                            var_content[filter_end].isalnum() or var_content[filter_end] == '_'):
                            filter_end += 1
                        if filter_end > filter_start:
                            filter_name = var_content[filter_start:filter_end]
                            encode(line_idx, pos + 2 + filter_start, len(filter_name), 1, 0)  # type: function
                        pipe_pos = var_content.find('|', filter_end)
                    pos = end_pos + 2
                    continue

                # String literals (in extends, include, url, static)
                if pos < len(line) and line[pos] in ("'", '"'):
                    quote = line[pos]
                    end_q = line.find(quote, pos + 1)
                    if end_q != -1:
                        # Check if this comes after a relevant tag
                        before = line[:pos].strip()
                        if any(before.endswith(w) for w in ('extends', 'include', 'url', 'static')):
                            encode(line_idx, pos + 1, end_q - pos - 1, 3, 0)  # type: string
                        pos = end_q + 1
                        continue

                pos += 1

        return data

    ###########################################################################
    # Inlay Hints
    ###########################################################################
    def inlay_hints(self):
        """Return inlay hints showing resolved paths and types."""
        hints = []
        re_url = re.compile(r"""{%\s*url\s+['"]([\w\-:]+)['"]""")
        re_extends = re.compile(r"""{%\s*extends\s+['"]([^'"]+)['"]""")
        re_include = re.compile(r"""{%\s*include\s+['"]([^'"]+)['"]""")
        re_static = re.compile(r"""{%\s*static\s+['"]([^'"]+)['"]""")
        re_type = re.compile(r".*{# type (\w+) ?: ?([\w.]+).*#}")

        for line_idx, line in enumerate(self.document.lines):
            # URL names -> show resolved source path
            for m in re_url.finditer(line):
                url_name = m.group(1)
                if url := self.workspace_index.urls.get(url_name):
                    label = "-> " + (url.source if url.source else "/" + url_name + "/")
                    hints.append(InlayHint(
                        position=Position(line=line_idx, character=m.end()),
                        label=label,
                        kind=InlayHintKind.Parameter,
                        padding_left=True,
                    ))

            # extends -> show file path
            for m in re_extends.finditer(line):
                tmpl_name = m.group(1)
                if tmpl := self.workspace_index.templates.get(tmpl_name):
                    if tmpl.path:
                        label = "-> " + tmpl.path.split(":", 1)[-1]
                        hints.append(InlayHint(
                            position=Position(line=line_idx, character=m.end()),
                            label=label,
                            kind=InlayHintKind.Parameter,
                            padding_left=True,
                        ))

            # include -> show file path
            for m in re_include.finditer(line):
                tmpl_name = m.group(1)
                if tmpl := self.workspace_index.templates.get(tmpl_name):
                    if tmpl.path:
                        label = "-> " + tmpl.path.split(":", 1)[-1]
                        hints.append(InlayHint(
                            position=Position(line=line_idx, character=m.end()),
                            label=label,
                            kind=InlayHintKind.Parameter,
                            padding_left=True,
                        ))

            # static -> show resolved path
            for m in re_static.finditer(line):
                static_path = m.group(1)
                if static_path in self.workspace_index.static_files:
                    hints.append(InlayHint(
                        position=Position(line=line_idx, character=m.end()),
                        label="-> static/" + static_path,
                        kind=InlayHintKind.Parameter,
                        padding_left=True,
                    ))

            # type comments -> show as type hint after variable usage
            for m in re_type.finditer(line):
                var_name = m.group(1)
                var_type = m.group(2)
                var_re = re.compile(r'\b' + re.escape(var_name) + r'\b')
                for vm in var_re.finditer(line):
                    hints.append(InlayHint(
                        position=Position(line=line_idx, character=vm.end()),
                        label=": " + var_type,
                        kind=InlayHintKind.Type,
                        padding_left=True,
                    ))

        return hints
    # Code Actions
    ###########################################################################
    def code_actions(self, line, character, _range, diagnostics):
        """Return quick-fix code actions for diagnostics."""
        actions = []
        diag_msgs = {(d.range.start.line, d.range.start.character, d.message) for d in (diagnostics or [])}

        # Tag-to-library mapping for "missing load" fixes
        tag_to_lib = {}
        for lib_name, lib in self.workspace_index.libraries.items():
            for tag_name in lib.tags:
                tag_to_lib.setdefault(tag_name, lib_name)

        for line_idx, src_line in enumerate(self.document.lines):
            # === Missing {% load %} fix ===
            re_tag = re.compile(r"{%\s*(\w+)")
            for tm in re_tag.finditer(src_line):
                tag_name = tm.group(1)
                provider_lib = tag_to_lib.get(tag_name)
                if provider_lib and provider_lib != BUILTIN and provider_lib not in self.loaded_libraries:
                    expected_msg = f"Tag '{tag_name}' requires `{{% load {provider_lib} %}}`."
                    if (line_idx, tm.start(1), expected_msg) in diag_msgs:
                        # Find insertion point: after {% extends %} or at top
                        insert_line = 0
                        for li, l in enumerate(self.document.lines):
                            if re.match(r"\s*{%\s*extends\s", l):
                                insert_line = li + 1
                                break
                        edit = TextEdit(
                            range=Range(
                                start=Position(line=insert_line, character=0),
                                end=Position(line=insert_line, character=0),
                            ),
                            new_text=f"{{% load {provider_lib} %}}\n",
                        )
                        actions.append(CodeAction(
                            title=f"Add `{{% load {provider_lib} %}}`",
                            kind=CodeActionKind.QuickFix,
                            diagnostics=[d for d in (diagnostics or [])
                                         if d.range.start.line == line_idx
                                         and d.message == expected_msg],
                            edit=WorkspaceEdit(changes={
                                self.document.uri: [edit],
                            }),
                        ))

            # === Block name mismatch fix ===
            re_block_close = re.compile(r"{%\s*endblock\s+(\w+)?\s*%}")
            if cm := re_block_close.search(src_line):
                close_name = cm.group(1)
                if close_name:
                    # Find matching open block
                    re_block_open = re.compile(r"{%\s*block\s+(\w+)\s*%}")
                    block_stack = []  # (name, line_idx)
                    for li, l in enumerate(self.document.lines[:line_idx]):
                        if om := re_block_open.search(l):
                            block_stack.append((om.group(1), li))
                        elif re_block_close.search(l):
                            if block_stack:
                                block_stack.pop()
                    if block_stack and close_name != block_stack[-1][0]:
                        open_name, open_line = block_stack[-1]
                        expected_msg = f"Block name mismatch: 'endblock {close_name}' closes 'block {open_name}' (line {open_line+1})."
                        if (line_idx, cm.start(1), expected_msg) in diag_msgs:
                            edit = TextEdit(
                                range=Range(
                                    start=Position(line=line_idx, character=cm.start(1)),
                                    end=Position(line=line_idx, character=cm.end(1)),
                                ),
                                new_text=open_name,
                            )
                            actions.append(CodeAction(
                                title=f"Change endblock to `{open_name}`",
                                kind=CodeActionKind.QuickFix,
                                diagnostics=[d for d in (diagnostics or [])
                                             if d.range.start.line == line_idx
                                             and "Block name mismatch" in d.message],
                                edit=WorkspaceEdit(changes={
                                    self.document.uri: [edit],
                                }),
                            ))

            # === Template not found -> create file ===
            re_extends = re.compile(r"""{%\s*extends\s+['"]([^'"]+)['"]""")
            re_include = re.compile(r"""{%\s*include\s+['"]([^'"]+)['"]""")
            for m in re_extends.finditer(src_line):
                tmpl_name = m.group(1)
                if tmpl_name not in self.workspace_index.templates:
                    expected_msg = f"Template '{tmpl_name}' not found."
                    if (line_idx, m.start(1), expected_msg) in diag_msgs:
                        actions.append(CodeAction(
                            title=f"Create template '{tmpl_name}'",
                            kind=CodeActionKind.QuickFix,
                            diagnostics=[d for d in (diagnostics or [])
                                         if d.range.start.line == line_idx
                                         and d.message == expected_msg],
                            edit=None,
                            command=Command(
                                title=f"Create {tmpl_name}",
                                command="djlsp.createTemplate",
                                arguments=[tmpl_name],
                            ),
                        ))
            for m in re_include.finditer(src_line):
                tmpl_name = m.group(1)
                if tmpl_name not in self.workspace_index.templates:
                    expected_msg = f"Included template '{tmpl_name}' not found."
                    if (line_idx, m.start(1), expected_msg) in diag_msgs:
                        actions.append(CodeAction(
                            title=f"Create template '{tmpl_name}'",
                            kind=CodeActionKind.QuickFix,
                            diagnostics=[d for d in (diagnostics or [])
                                         if d.range.start.line == line_idx
                                         and d.message == expected_msg],
                            edit=None,
                            command=Command(
                                title=f"Create {tmpl_name}",
                                command="djlsp.createTemplate",
                                arguments=[tmpl_name],
                            ),
                        ))

        return actions

    ###########################################################################
    # Diagnostics
    ###########################################################################
    def diagnostics(self):
        items = []
        context = self.get_context(line=None, character=None)
        known_vars = set(context.keys())
        loaded_libs = self.loaded_libraries
        re_var = re.compile(r"{{\s*([\w.]+)")
        re_url = re.compile(r"""{%\s*url\s+['"]([\w\-:]+)['"]""")
        re_extends = re.compile(r"""{%\s*extends\s+['"]([^'"]+)['"]""")
        re_include = re.compile(r"""{%\s*include\s+['"]([^'"]+)['"]""")
        re_block_open = re.compile(r"{%\s*block\s+(\w+)\s*%}")
        re_block_close = re.compile(r"{%\s*endblock\s+(\w+)?\s*%}")
        re_tag_use = re.compile(r"{%\s*(\w+)")
        TAG_NO_CONTEXT = {"endblock","endfor","endif","endwith","endcomment","endautoescape","endfilter","endifchanged","endspaceless","endverbatim","endcache","endlocalize","endtimezone","endblocktrans","endblocktranslate","endlanguage","else","elif","empty","plural","comment","csrf_token","debug","spaceless","load","extends","include","block","url","static","now","cycle","firstof","regroup","widthratio","lorem","templatetag","resetcycle","verbatim"}
        for line_idx, line in enumerate(self.document.lines):
            for var_match in re_var.finditer(line):
                var_name = var_match.group(1)
                root_var = var_name.split(".")[0]
                if root_var not in known_vars and root_var not in {"True","False","None"} and not root_var.startswith("_"):
                    sc = var_match.start(1)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+len(var_name))),message=f"Unresolved variable '{var_name}'.",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
            for url_match in re_url.finditer(line):
                url_name = url_match.group(1)
                if url_name not in self.workspace_index.urls:
                    sc = url_match.start(1)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+len(url_name))),message=f"Unresolved URL '{url_name}'.",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
            for ext_match in re_extends.finditer(line):
                tmpl_name = ext_match.group(1)
                if tmpl_name not in self.workspace_index.templates:
                    sc = ext_match.start(1)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+len(tmpl_name))),message=f"Template '{tmpl_name}' not found.",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
            for inc_match in re_include.finditer(line):
                tmpl_name = inc_match.group(1)
                if tmpl_name not in self.workspace_index.templates:
                    sc = inc_match.start(1)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+len(tmpl_name))),message=f"Included template '{tmpl_name}' not found.",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
        block_stack = []
        for line_idx, line in enumerate(self.document.lines):
            if open_match := re_block_open.search(line):
                block_stack.append((open_match.group(1), line_idx))
            if close_match := re_block_close.search(line):
                close_name = close_match.group(1)
                if not block_stack:
                    sc = close_match.start(1) if close_name else close_match.start(0)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+(len(close_name) if close_name else 9))),message="Unexpected {% endblock %} with no matching {% block %}.",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
                    continue
                open_name, open_line = block_stack.pop()
                if close_name and close_name != open_name:
                    sc = close_match.start(1)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+len(close_name))),message=f"Block name mismatch: 'endblock {close_name}' closes 'block {open_name}' (line {open_line+1}).",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
        tag_to_lib = {}
        for lib_name, lib in self.workspace_index.libraries.items():
            for tag_name in lib.tags:
                tag_to_lib.setdefault(tag_name, lib_name)
        for line_idx, line in enumerate(self.document.lines):
            for tag_match in re_tag_use.finditer(line):
                tag_name = tag_match.group(1)
                if tag_name in TAG_NO_CONTEXT:
                    continue
                provider_lib = tag_to_lib.get(tag_name)
                if provider_lib and provider_lib != BUILTIN and provider_lib not in loaded_libs:
                    sc = tag_match.start(1)
                    items.append(Diagnostic(range=Range(start=Position(line=line_idx,character=sc),end=Position(line=line_idx,character=sc+len(tag_name))),message=f"Tag '{tag_name}' requires `{{% load {provider_lib} %}}`.",severity=DiagnosticSeverity.Warning,source="django-template-lsp"))
        return items

    ###################################################################################
    # Hover
    ###################################################################################
    def hover(self, line, character):
        line_fragment = self.document.lines[line][:character]
        matchers = [
            (re.compile(r""".*{% ?url ('|")([\w\-:]*)$"""), self.get_url_hover),
            (re.compile(r"^.*({%|{{) ?[\w \.\|]*\|(\w*)$"), self.get_filter_hover),
            (re.compile(r"^.*{% ?(\w*)$"), self.get_tag_hover),
            (
                re.compile(r".*({{|{% \w+ ).*?([\w\d_\.]*)$"),
                self.get_context_hover,
            ),
        ]
        for regex, hover in matchers:
            if match := regex.match(line_fragment):
                return hover(line, character, match)
        return None

    def get_url_hover(self, line, character, match: Match):
        full_match = self._get_full_hover_name(
            line, character, match.group(2), regex=r"^([\w\d:\-]+).*"
        )
        logger.debug(f"Find url hover for: {full_match}")
        if url := self.workspace_index.urls.get(full_match):
            return Hover(
                contents=url.docs,
            )

    def get_filter_hover(self, line, character, match: Match):
        filter_name = self._get_full_hover_name(line, character, match.group(2))
        logger.debug(f"Find filter hover for: {filter_name}")
        for lib in self.workspace_index.libraries.values():
            if lib.name in self.loaded_libraries and filter_name in lib.filters:
                return Hover(
                    contents=lib.filters[filter_name].docs,
                )
        return None

    def get_tag_hover(self, line, character, match: Match):
        tag_name = self._get_full_hover_name(line, character, match.group(1))
        logger.debug(f"Find tag hover for: {tag_name}")
        for lib in self.workspace_index.libraries.values():
            if lib.name in self.loaded_libraries and tag_name in lib.tags:
                return Hover(
                    contents=lib.tags[tag_name].docs,
                )
        return None

    def get_context_hover(self, line, character, match: Match):
        context_name = self._get_full_hover_name(line, character, match.group(2))
        logger.debug(f"Find context hover for: {context_name}")

        # first try to resolve variable type locally
        context = self.get_context(line=line, character=character)
        if context_name in context and context[context_name].type:
            return Hover(
                contents=(
                    f"(variable) {context_name}: {context[context_name].type}"
                    f"\n\n{context[context_name].docs}"
                ).strip(),
            )

        # but if not possible, use jedi
        if hlp := self.create_jedi_script(
            context_name, line=line, character=character, execute_last_function=False
        ).help():
            return Hover(
                contents=(
                    f"({hlp[0].type}) {hlp[0].name}: {hlp[0].get_type_hint()}"
                    f"\n\n{hlp[0].docstring()}"
                ).strip(),
            )

        return None

    def _get_full_hover_name(self, line, character, first_part, regex=r"^([\w\d]+).*"):
        if match_after := re.match(regex, self.document.lines[line][character:]):
            return first_part + match_after.group(1)
        return first_part

    ###################################################################################
    # Goto definition
    ###################################################################################
    def goto_definition(self, line, character):
        line_fragment = self.document.lines[line][:character]
        matchers = [
            (
                re.compile(r""".*{% ?(extends|include) ('|")([\w\-\./]*)$"""),
                self.get_template_definition,
            ),
            (re.compile(r""".*{% ?url ('|")([\w\-:]*)$"""), self.get_url_definition),
            (re.compile(r"^.*{% ?(\w*)$"), self.get_tag_definition),
            (re.compile(r"^.*({%|{{).*?\|(\w*)$"), self.get_filter_definition),
            (
                re.compile(r".*({{|{% \w+ ).*?([\w\d_\.]*)$"),
                self.get_context_definition,
            ),
        ]
        for regex, definition in matchers:
            if match := regex.match(line_fragment):
                return definition(line, character, match)
        return None

    def create_location(self, location, path, line):
        root_path = (
            self.workspace_index.src_path
            if location == "src"
            else self.workspace_index.env_path
        )
        return Location(
            uri=f"file://{root_path}/{path}",
            range=Range(
                start=Position(line=int(line), character=0),
                end=Position(line=int(line), character=0),
            ),
        )

    def get_template_definition(self, line, character, match: Match):
        if match_after := re.match(
            r"""^(.*)('|").*""", self.document.lines[line][character:]
        ):
            template_name = match.group(3) + match_after.group(1)
            logger.debug(f"Find template goto definition for: {template_name}")
            if template := self.workspace_index.templates.get(template_name):
                location, path = template.path.split(":")
                return self.create_location(location, path, 0)

    def get_url_definition(self, line, character, match: Match):
        full_match = self._get_full_definition_name(
            line, character, match.group(2), regex=r"^([\w\d:\-]+).*"
        )
        logger.debug(f"Find url goto definition for: {full_match}")
        if url := self.workspace_index.urls.get(full_match):
            if url.source:
                return self.create_location(*url.source.split(":"))

    def get_tag_definition(self, line, character, match: Match):
        full_match = self._get_full_definition_name(line, character, match.group(1))
        logger.debug(f"Find tag goto definition for: {full_match}")
        for lib in self.loaded_libraries:
            if tag := self.workspace_index.libraries[lib].tags.get(full_match):
                if tag.source:
                    return self.create_location(*tag.source.split(":"))

    def get_filter_definition(self, line, character, match: Match):
        full_match = self._get_full_definition_name(line, character, match.group(2))
        logger.debug(f"Find filter goto definition for: {full_match}")
        for lib in self.loaded_libraries:
            if filter_ := self.workspace_index.libraries[lib].filters.get(full_match):
                if filter_.source:
                    return self.create_location(*filter_.source.split(":"))

    def get_context_definition(self, line, character, match: Match):
        first_match = match.group(2)
        full_match = self._get_full_definition_name(line, character, first_match)
        logger.debug(f"Find context goto definition for: {full_match}")
        if gotos := self.create_jedi_script(
            full_match, line=line, character=character
        ).goto(column=len(first_match)):
            goto = gotos[0]
            if goto.module_name == "__main__":
                # Location is in fake script get type location
                if infers := goto.infer():
                    goto = infers[0]
                else:
                    return None
            return Location(
                uri=f"file://{goto.module_path}",
                range=Range(
                    start=Position(line=goto.line, character=goto.column),
                    end=Position(line=goto.line, character=goto.column),
                ),
            )

    def _get_full_definition_name(
        self, line, character, first_part, regex=r"^([\w\d]+).*"
    ):
        if match_after := re.match(regex, self.document.lines[line][character:]):
            return first_part + match_after.group(1)
        return first_part

    ###########################################################################
    # Folding Ranges
    ###########################################################################
    def folding_ranges(self):
        """Return folding ranges for Django template blocks."""
        ranges = []
        # Pairs of (opening pattern, closing tag names), sorted longest-first
        # to avoid mis-matching (e.g. 'endblocktranslate' before 'endblock')
        fold_pairs = [
            (re.compile(r"{%\s*blocktranslate"), ["endblocktranslate"]),
            (re.compile(r"{%\s*blocktrans"), ["endblocktrans"]),
            (re.compile(r"{%\s*block\s"), ["endblock"]),
            (re.compile(r"{%\s*for\s"), ["endfor"]),
            (re.compile(r"{%\s*if\s"), ["endif"]),
            (re.compile(r"{%\s*with\s"), ["endwith"]),
            (re.compile(r"{%\s*comment\s*%}"), ["endcomment"]),
            (re.compile(r"{%\s*autoescape\s"), ["endautoescape"]),
            (re.compile(r"{%\s*filter\s"), ["endfilter"]),
            (re.compile(r"{%\s*spaceless\s*%}"), ["endspaceless"]),
            (re.compile(r"{%\s*ifchanged\s"), ["endifchanged"]),
            (re.compile(r"{%\s*verbatim\s"), ["endverbatim"]),
            (re.compile(r"{%\s*cache\s"), ["endcache"]),
            (re.compile(r"{%\s*localize\s"), ["endlocalize"]),
            (re.compile(r"{%\s*timezone\s"), ["endtimezone"]),
            (re.compile(r"{%\s*language\s"), ["endlanguage"]),
        ]
        # Match closing/control tags
        closing_re = re.compile(r"{%\s*(end\w+|else|elif|empty)\s")
        stack = []
        for line_idx, line in enumerate(self.document.lines):
            # Try closing tags first (nested structures)
            if stack and (close_match := closing_re.search(line)):
                close_word = close_match.group(1)
                _, open_line, close_tags = stack[-1]
                if close_word in close_tags:
                    stack.pop()
                    if line_idx > open_line:
                        ranges.append(FoldingRange(
                            start_line=open_line,
                            end_line=line_idx,
                            kind=FoldingRangeKind.Region,
                        ))
                # else: elif/else/empty — open a new sub-region implicitly
                # by closing the previous and opening the current

            # Then check for opening tags
            for open_re, close_tags in fold_pairs:
                if open_re.search(line):
                    stack.append((line.find("{%"), line_idx, close_tags))
                    break

        return ranges

    ###########################################################################
    # References
    ###########################################################################
    def references(self, line, character):
        """Find all references to the symbol at the cursor position."""
        line_fragment = self.document.lines[line][:character]

        # URL references
        url_re = re.compile(r"""{%\s*url\s+['"]([\w\-:]*)""")
        tmpl_re = re.compile(r"""{%\s*(extends|include)\s+['"]([^'"]*)""")

        if url_match := url_re.search(line_fragment):
            url_name = self._get_full_definition_name(
                line, character, url_match.group(1), regex=r"^([\w\d:\-]+).*"
            )
            logger.debug(f"Find references for URL: {url_name}")
            locations = []
            re_url_ref = re.compile(
                r"""{%\s*url\s+['"]""" + re.escape(url_name) + r"""['"]"""
            )
            for tmpl_name, tmpl in self.workspace_index.templates.items():
                if tmpl.path:
                    location, path = tmpl.path.split(":", 1)
                    locations.append(
                        self.create_location(location, path, 0)
                    )
            if url_name in self.workspace_index.url_references:
                for ref_tmpl in self.workspace_index.url_references[url_name]:
                    if tmpl := self.workspace_index.templates.get(ref_tmpl):
                        if tmpl.path:
                            loc, path = tmpl.path.split(":", 1)
                            locations.append(
                                self.create_location(loc, path, 0)
                            )
            return list({loc.uri: loc for loc in locations}.values())

        # Template references (extends/include)
        if tmpl_match := tmpl_re.search(line_fragment):
            tmpl_name = self._get_full_definition_name(
                line, character, tmpl_match.group(2),
                regex=r"^([^'\"]+).*"
            )
            logger.debug(f"Find references for template: {tmpl_name}")
            locations = []

            # Self location
            if tmpl := self.workspace_index.templates.get(tmpl_name):
                if tmpl.path:
                    loc, path = tmpl.path.split(":", 1)
                    locations.append(self.create_location(loc, path, 0))

            # Referencing templates
            if tmpl_name in self.workspace_index.template_references:
                for ref_tmpl in self.workspace_index.template_references[tmpl_name]:
                    if ref_tmpl_data := self.workspace_index.templates.get(ref_tmpl):
                        if ref_tmpl_data.path:
                            loc, path = ref_tmpl_data.path.split(":", 1)
                            locations.append(self.create_location(loc, path, 0))

            return list({loc.uri: loc for loc in locations}.values())

        return None
