"""Browser form text fields carry the server's length limit as `maxlength`.

Without it, the browser lets a human type past the limit the form route declares
(`Form(..., max_length=n)`), and the human gets the JSON 422 meant for agents instead of the
form page. Each POST form of templates/ is matched to its route in the OpenAPI schema;
every text input or textarea whose form field has a string limit must carry `maxlength` equal
to it.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

from app.main import app

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
TEXT_TYPES = {"", "text", "email", "url", "search", "tel", "password"}
FORM_MEDIA = ("application/x-www-form-urlencoded", "multipart/form-data")


class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[tuple[str, list[dict[str, str]]]] = []
        self._current: list[dict[str, str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._current = [] if a.get("method", "get").lower() == "post" else None
            if self._current is not None:
                self.forms.append((a.get("action", ""), self._current))
        elif tag in ("input", "textarea") and self._current is not None:
            if tag == "textarea" or a.get("type", "").lower() in TEXT_TYPES:
                self._current.append(a)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None


def _form_limits(spec: dict, action: str) -> dict[str, int] | None:
    """{field: maxLength} of the form body of the POST route `action` names."""
    schemas = spec["components"]["schemas"]
    for path, ops in spec["paths"].items():
        pattern = "^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path)) + "$"
        if "post" not in ops or not re.match(pattern, action):
            continue
        content = ops["post"].get("requestBody", {}).get("content", {})
        for media in FORM_MEDIA:
            if media in content:
                ref = content[media]["schema"]["$ref"].rsplit("/", 1)[-1]
                limits = {}
                for name, prop in schemas[ref]["properties"].items():
                    for branch in [prop, *prop.get("anyOf", [])]:
                        if branch.get("type") == "string" and "maxLength" in branch:
                            limits[name] = branch["maxLength"]
                return limits
    return None


def _forms(text: str) -> list[tuple[str, list[dict[str, str]]]]:
    text = re.sub(r"\{#.*?#\}|\{%.*?%\}", "", text, flags=re.S)
    parser = _Forms()
    parser.feed(re.sub(r"\{\{.*?\}\}", "X", text, flags=re.S))
    return parser.forms


def test_form_text_fields_carry_the_server_limit_as_maxlength():
    spec = app.openapi()
    wrong, checked = [], 0
    for template in sorted(TEMPLATES.glob("*.html")):
        for action, fields in _forms(template.read_text()):
            limits = _form_limits(spec, action) if action.startswith("/") else None
            for field in fields:
                limit = (limits or {}).get(field.get("name", ""))
                if limit is None:
                    continue
                checked += 1
                if field.get("maxlength") != str(limit):
                    wrong.append(
                        f"{template.name} {action} {field['name']}: "
                        f"maxlength {field.get('maxlength')!r}, server {limit}"
                    )
    assert checked >= 20, "the check found too few bounded form fields: the parser no longer reads the templates"
    assert wrong == []
