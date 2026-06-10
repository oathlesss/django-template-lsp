<p align="center">
  <img src="https://github.com/user-attachments/assets/b362a5d6-c124-4751-b7d8-ce715c14ab97" width="128" height="128"/>
</p>
<h1 align="center">Django Template LSP server</h1>

The Django Template LSP server enhances your Django development
experience with powerful features for navigating and editing template files.
This LSP supports:

### Completions

- **Custom Tags and Filters**: Autocomplete for your custom template tags and filters.
- **Template**: Suggestions for `extends` and `include` statements.
- **Load Tag**: Autocomplete for `{% load %}` tags.
- **Static Files**: Path suggestions for `{% static %}` tags.
- **URLs**: Autocomplete for `{% url %}` tags.
- **Snippets**: Code snippets for common Django template patterns (`for`, `if`, `block`, `url`, `static`, etc.).

### Go to Definitions

- **Template**: Jump directly to the templates used in `extends` and `include`.
- **URL Tag**: Navigate to the views referenced in `{% url %}` tags.
- **Tags and Filters**: Quickly access the definitions of custom tags and filters.
- **Context Variables**: Partial support for jumping to context definitions.

### Hover Documentation

- **URLs**: Inline documentation for `{% url %}` tags.
- **Tags and Filters**: Detailed descriptions for template tags and filters.

### Diagnostics

Real-time warnings as you type:

- Unresolved template variables
- Unknown URL names
- Template not found in `extends`/`include`
- Mismatched `{% block %}` / `{% endblock %}` names
- Custom tags used without `{% load %}`

### Document Symbols

Outline/sidebar view showing `extends`, `include`, and `block` entries for quick navigation.

### References

Find all usages of a URL name or template name across your entire project.

### Folding Ranges

Collapse/expand Django template blocks directly in your editor:
`{% block %}`, `{% for %}`, `{% if %}`, `{% with %}`, `{% comment %}`, and more.

### Semantic Tokens

Rich syntax highlighting that distinguishes:
- Template tags as **keywords**
- Filters as **functions**
- Library names in `{% load %}` as **namespaces**
- Block names as **properties**
- Django comments `{# #}` highlighted separately

### Inlay Hints

Inline annotations that show resolved paths and types after `%}` or `}}`:
- URL name → source file location (e.g. `→ src/app/urls.py:15`)
- `extends`/`include` → resolved template path
- `{% static %}` → resolved static file path
- `{# type var: Type #}` → type annotation displayed next to variable usage

### Code Actions

Quick fixes accessible via `Ctrl+.` (or your editor's equivalent):
- **Missing `{% load %}`**: Auto-inserts the required load statement
- **Block name mismatch**: Corrects `{% endblock sidebar %}` to match `{% block content %}`
- **Template not found**: Offers to create the missing template file


## Support (tested)

- Python: 3.10, 3.11, 3.12, 3.13, 3.14
- Django: 4.2, 5.0, 5.1, 5.2, 6.0


## Installation

To install the package globally and isolate it from other Python environments, use `pipx`:

```bash
pipx install django-template-lsp
```

Once installed, the Django template LSP server is accessible via the following commands:

- `djlsp`
- `django-template-lsp`

## Options

- `env_directories` (list[string]) default (list of relative or absolute paths): ["env", ".env", "venv", ".venv"]
- `docker_compose_file` (string) default: "docker-compose.yml"
- `docker_compose_service` (string) default: "django"
- `django_settings_module` (string) default (auto detected when empty): ""
- `cache` (boolean/string) default (either true/false or a filepath to the cachefile): false

## Data Collection Method

The Django Template LSP Server collects project data by executing a script in the following order:

1. **Virtual Environment**:
    - Checks for a virtual environment in the root directory within one of these folders: `env`, `.env`, `venv`, or `.venv`.
    - If found, runs the `django-collector.py` script using the virtual environment's Python interpreter.

2. **Docker Compose**:
    - If a Docker Compose file (`docker-compose.yml` by default) is present and includes the specified service (`django` by default), the script is executed within that Docker service.

3. **Global Python**:
    - If neither a virtual environment nor Docker Compose is detected, the script runs using the global `python3` installation on the system.

**Note**: The data collection process will fail if there are Python syntax errors or missing imports in your project.

## Type hints

Due to the highly dynamic nature of Python and Django, it can be challenging to
identify the available context data within templates.  To address this, basic
type hint support is provided directly in the template files:

```html
{# type blog: blogs.models.Blog #}
```

## Editors

### Helix

In your global or project `languages.toml` add the following

```toml
[[language]]
name = "htmldjango"
file-types = ["html"]
```

Project settings `.helix/languages.toml`:

```toml
[language-server.djlsp.config]
django_settings_module="<your.settings.module>"
```

### Neovim

In your lspconfig add the following

```lua
require'lspconfig'.djlsp.setup{
    cmd = { "<path-to-djlsp>" },
    init_options = {
        django_settings_module = "<your.settings.module>",
        docker_compose_file = "docker-compose.yml",
        docker_compose_service = "django"
    }
}
```

### VSCode

To use the Django template LSP with VSCode read the following [readme](vscode/README.md)

## Development

Install development dependencies:

```bash
make develop
```

For local development, using [Helix](https://helix-editor.com) is the easiest approach.
The configuration for using the source Django template language server, with logging enabled, is already set up.

To start the Helix editor with the environment activated and the correct workspace loaded, run:

```bash
make helix
```

### neovim

Locally install the package

``` sh
make develop
```

Point neovim's `djlsp` to the locally installed copy

``` lua
require("lspconfig").djlsp.setup({
        cmd = { "/path/to/django-template-lsp/.venv/bin/djlsp" },
        root_dir = require("lspconfig.util").root_pattern("manage.py", ".git"),
})
```

If you want to access the log while developing, add the `--enable-log` flag to the cmd.
The logfile will be written to a file in your current working directory named `djlsp.log`.

``` lua
require("lspconfig").djlsp.setup({
        cmd = { "/path/to/django-template-lsp/.venv/bin/djlsp", "--enable-log" },
})
```
