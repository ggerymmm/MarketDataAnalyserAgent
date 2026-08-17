"""Report renderers: terminal, JSON, HTML.

All three consume the same `RunReport`, so the figure shown on screen, written to
`run.json`, and rendered in HTML cannot disagree.
"""

from .json_report import to_jsonable, write_json
from .terminal import render_terminal

__all__ = ["to_jsonable", "write_json", "render_terminal", "write_html"]


def write_html(*args, **kwargs):
    # Imported lazily so a terminal-only run does not pay for the HTML template.
    from .html_report import write_html as _write_html

    return _write_html(*args, **kwargs)
