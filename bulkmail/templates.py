"""Email template = one HTML file with a small front-matter block.

    subject: Hello {{ first_name | default('there') }}
    preheader: optional hidden preview text
    ---
    <html>...{{ first_name }}...</html>

``subject:`` is required. The ``---`` separator is optional if the front-matter
is only ``key: value`` lines followed by a blank line. Placeholders use Jinja2
with ``StrictUndefined`` so a missing Excel column fails at render time, not
silently as an empty string. The plain-text alternative is derived from the
HTML unless the file has a ``text:`` block.
"""
from __future__ import annotations

import hashlib
import html as html_mod
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import Environment, StrictUndefined, TemplateError

FRONT_KEYS = {"subject", "preheader"}


class TemplateFormatError(ValueError):
    pass


@dataclass
class ParsedTemplate:
    path: Path
    subject_src: str
    html_src: str
    preheader_src: str = ""
    sha: str = ""


@dataclass
class Rendered:
    subject: str
    html: str
    text: str


def _split_front_matter(raw: str):
    lines = raw.splitlines()
    meta: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip() == "---":
            i += 1
            break
        if line.strip() == "":
            if meta:                       # blank line ends the block
                i += 1
                break
            i += 1
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", line)
        if not m or m.group(1).lower() not in FRONT_KEYS:
            break                          # body starts here
        meta[m.group(1).lower()] = m.group(2).strip()
        i += 1
    body = "\n".join(lines[i:]).lstrip("\n")
    return meta, body


def parse_template(path: str | Path) -> ParsedTemplate:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(p)
    raw = p.read_text(encoding="utf-8")
    meta, body = _split_front_matter(raw)
    if "subject" not in meta or not meta["subject"]:
        raise TemplateFormatError(
            f"{p.name}: first lines must contain 'subject: ...' front-matter"
        )
    if not body.strip():
        raise TemplateFormatError(f"{p.name}: template body is empty")
    return ParsedTemplate(
        path=p,
        subject_src=meta["subject"],
        html_src=body,
        preheader_src=meta.get("preheader", ""),
        sha=hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16],
    )


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
              "table", "ul", "ol", "blockquote", "hr", "section", "article"}
    _SKIP = {"style", "script", "head", "title"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0
        self._href = None

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        if tag in self._BLOCK:
            self.parts.append("\n")
        if tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        if tag in self._BLOCK:
            self.parts.append("\n")
        if tag == "a" and self._href:
            self.parts.append(f" ({self._href})")
            self._href = None

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    ext = _TextExtractor()
    ext.feed(html)
    text = html_mod.unescape("".join(ext.parts))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


class TemplateRenderer:
    def __init__(self, parsed: ParsedTemplate):
        self.parsed = parsed
        self.env = Environment(undefined=StrictUndefined, autoescape=False,
                               trim_blocks=True, lstrip_blocks=True)
        self._subject = self.env.from_string(parsed.subject_src)
        self._html = self.env.from_string(parsed.html_src)
        self._pre = self.env.from_string(parsed.preheader_src) if parsed.preheader_src else None

    def render(self, params: dict) -> Rendered:
        """Raises jinja2.TemplateError (UndefinedError etc.) on bad params."""
        subject = " ".join(self._subject.render(**params).split())
        html = self._html.render(**params)
        if self._pre is not None:
            pre = self._pre.render(**params)
            hidden = (f'<div style="display:none;max-height:0;overflow:hidden;'
                      f'font-size:1px;line-height:1px;color:transparent;">'
                      f'{html_mod.escape(pre)}</div>')
            html = re.sub(r"(<body[^>]*>)", r"\1" + hidden.replace("\\", "\\\\"), html, count=1) \
                if re.search(r"<body[^>]*>", html, re.I) else hidden + html
        return Rendered(subject=subject, html=html, text=html_to_text(html))


__all__ = ["parse_template", "TemplateRenderer", "TemplateError", "TemplateFormatError",
           "html_to_text", "ParsedTemplate", "Rendered"]
