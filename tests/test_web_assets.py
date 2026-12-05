"""Offline checks on the third-party assets the web page loads."""

import base64
import re
from html.parser import HTMLParser
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "src" / "doclingocr" / "web" / "index.html"
KATEX = r"https://cdnjs\.cloudflare\.com/ajax/libs/KaTeX/(\d+\.\d+\.\d+)/"


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.stylesheets = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("src"):
            self.scripts.append(a)
        elif tag == "link" and "stylesheet" in (a.get("rel") or "").lower().split():
            self.stylesheets.append(a)


def _parse():
    parser = _Tags()
    parser.feed(INDEX.read_text(encoding="utf-8"))
    parser.close()
    return parser


def _only(tags, attr, filename):
    found = [t for t in tags if (t.get(attr) or "").endswith("/" + filename)]
    assert len(found) == 1, f"expected one {filename} tag, found {len(found)}"
    return found[0]


def _is_remote(url):
    return (url or "").strip().lower().startswith(("http:", "https:", "//"))


def test_katex_tags_are_pinned_with_integrity():
    page = _parse()
    css = _only(page.stylesheets, "href", "katex.min.css")
    js = _only(page.scripts, "src", "katex.min.js")
    assets = [t.get("href") or "" for t in page.stylesheets] + [t.get("src") or "" for t in page.scripts]
    assert sum("katex" in url.lower() for url in assets) == 2

    css_url = re.fullmatch(KATEX + r"katex\.min\.css", css["href"])
    js_url = re.fullmatch(KATEX + r"katex\.min\.js", js["src"])
    assert css_url and js_url
    assert css_url.group(1) == js_url.group(1)

    for tag in (css, js):
        assert tag.get("crossorigin") == "anonymous"
        integrity = tag.get("integrity") or ""
        assert integrity.startswith("sha512-")
        assert len(base64.b64decode(integrity.removeprefix("sha512-"), validate=True)) == 64


def test_every_remote_script_and_stylesheet_has_integrity():
    page = _parse()
    remote = [t["src"] for t in page.scripts if _is_remote(t["src"]) and not t.get("integrity")]
    remote += [t["href"] for t in page.stylesheets if _is_remote(t.get("href")) and not t.get("integrity")]
    assert remote == []
