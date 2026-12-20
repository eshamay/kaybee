"""Static web evidence. The host must disable redirects and authorize each connection."""

from html.parser import HTMLParser
import json
import re
from urllib.parse import urljoin, urlsplit

from .connectors import Capture, Failure, MAX_CURSOR, MAX_REFS, MAX_SEGMENTS, Page
from .transport import media_type, response


def _https(url):
    if (not url.isascii() or not url.isprintable() or len(url) > 512
            or any(c in url for c in (" ", "\\", "#"))):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and bool(parts.hostname)
                and parts.username is None and parts.port != 0)
    except ValueError:
        return False


class _Sections(HTMLParser):
    """Keep static text in document order. A heading starts a new citation region."""

    headings = {"h1", "h2", "h3", "h4", "h5", "h6"}
    blocks = {"p", "div", "li", "pre", "br", "blockquote", "tr", "td", "th", "section"}
    excluded = {"script", "style", "template", "iframe", "noscript"}

    def __init__(self):
        super().__init__()
        self.skip = []
        self.position = (1, 0)
        self.heading = ""
        self.text = []
        self.segments = []
        self.gaps = set()
        self.links = set()
        self.has_base = False

    def flush(self):
        body = "".join(self.text).strip()
        if body:
            line, column = self.position
            locator = f"line {line} column {column}"
            if self.heading:
                locator += f" {self.heading}"
            self.segments.append((locator, body))
            if len(self.segments) > MAX_SEGMENTS:
                raise Failure("incomplete")
        self.text.clear()
        self.heading = ""

    def handle_starttag(self, tag, attrs):
        if tag in self.excluded:
            if not self.skip:
                self.text.append(" ")
            self.skip.append(tag)
            if tag != "style":
                self.gaps.add("dynamic-or-embedded")
        elif self.skip:
            return
        elif tag in self.headings:
            self.flush()
            self.position = self.getpos()
        elif tag in self.blocks:
            self.text.append("\n")
        elif tag in ("img", "audio", "video", "canvas", "embed", "object", "svg"):
            self.gaps.add("non-text")
            self.text.append(" ")
        elif tag == "base":
            self.has_base = True
        elif tag == "a" and (href := dict(attrs).get("href")):
            self.links.add(href)
            if len(self.links) > MAX_REFS:
                raise Failure("incomplete")

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
        elif tag in self.headings:
            self.heading = " ".join("".join(self.text).split())[:200]
            self.text.append("\n")
        elif tag in self.blocks or tag == "title":
            self.text.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.text.append(data)

    def targets(self, url, allowed):
        if self.has_base and self.links:
            self.gaps.add("base-links-skipped")
            return set()
        targets = set()
        for href in self.links:
            try:
                target = urljoin(url, href).partition("#")[0]
            except ValueError:
                self.gaps.add("invalid-link")
                continue
            if target == url:
                continue
            if target in allowed and _https(target):
                targets.add(target)
            else:
                self.gaps.add("links-skipped")
        return targets


def _extract(url, reply, allowed, pdf):
    kind = media_type(reply.media)
    if kind == "application/pdf" and pdf is not None:
        item = pdf(url, reply.body, url, reply.version)
        if type(item) is not Capture or item.ref != url or item.raw != reply.body:
            raise Failure("invalid")
        return item, set()
    if kind not in ("text/plain", "text/markdown", "text/html"):
        raise Failure("unsupported")
    options = reply.media.partition(";")[2]
    if options and not re.fullmatch(r'\s*charset\s*=\s*(?:"utf-8"|utf-8)\s*', options, re.I):
        raise Failure("unsupported")
    try:
        text = reply.body.decode("utf-8")
    except UnicodeError:
        raise Failure("invalid") from None
    links, gaps = set(), ()
    if kind == "text/html":
        parser = _Sections()
        parser.feed(text)
        parser.close()
        parser.flush()
        links = parser.targets(url, allowed)
        segments = tuple(parser.segments)
        gaps = tuple(sorted(parser.gaps))
        extractor = "static-html/1"
    else:
        segments = (("line 1", text),)
        extractor = "utf-8/1"
    if not segments or not text.strip():
        raise Failure("incomplete")
    return Capture(url, "web:" + url, url, reply.media, reply.body, extractor, segments,
                   reply.version, gaps), links


class Web:
    """Read one URL directly or traverse granted links from a configured start URL."""

    api = 1

    def __init__(self, get, *, start=None, pdf=None):
        self.get = get
        self.start = start
        self.listing = start is not None
        self.pdf = pdf

    def read(self, ref, cursor, allowed):
        # Each page costs one host request. Cursor indices refer only to the fixed grant.
        urls = sorted(allowed)
        if cursor is None:
            seen = set()
            url = self.start if ref is None else ref
            pending = set()
        else:
            try:
                visited, todo = json.loads(cursor)
                if (ref is not None or type(visited) is not list or type(todo) is not list
                        or not todo or any(type(i) is not int or not 0 <= i < len(urls)
                                           for i in visited + todo)):
                    raise Failure("invalid_cursor")
                seen = {urls[i] for i in visited}
                pending = {urls[i] for i in todo}
                if seen & pending or self.start not in seen:
                    raise Failure("invalid_cursor")
                url = min(pending)
                pending.remove(url)
            except (ValueError, TypeError):
                raise Failure("invalid_cursor") from None
        if url not in allowed or not _https(url):
            raise Failure("denied")
        item, links = _extract(url, response(self.get, url, {}),
                               allowed if ref is None else (), self.pdf)
        seen.add(url)
        pending.update(links - seen)
        next_cursor = None
        if pending:
            groups = [[i for i, u in enumerate(urls) if u in group] for group in (seen, pending)]
            # Both arrays are nonempty. Account for the brackets and comma separators
            # before serializing a cursor the collector cannot accept.
            size = len("[[], []]") + sum(len(str(i)) for group in groups for i in group)
            size += len(", ") * (len(seen) + len(pending) - 2)
            if size > MAX_CURSOR:
                raise Failure("invalid_cursor", detail="cursor_capacity")
            next_cursor = json.dumps(groups)
        return Page((item,), next_cursor)
