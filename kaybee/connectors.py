"""Version 1. Collect a bounded, explicitly authorized selection before storage."""

from dataclasses import dataclass
import re
from typing import Protocol
from urllib.parse import unquote_to_bytes

from .candidates import has_text

API = 1
MAX_BYTES = 32 * 1024 * 1024
MAX_REFS = 4096
MAX_PAGES = 100
MAX_SEGMENTS = 100_000
MAX_CURSOR = 8192
_CODES = frozenset(("denied", "expired", "rate_limited", "invalid_cursor",
                    "unsupported", "incomplete", "invalid", "retry", "conflict"))
_DETAILS = {"retry": ("provider",),
            "invalid": ("credential_blocked", "no_searchable_text", "capture_bytes"),
            "invalid_cursor": ("cursor_capacity",),
            "incomplete": ("extractor_diagnostic", "selection_bytes", "capture_bytes",
                           "no_searchable_text")}


class Failure(Exception):
    """Expose only a fixed outcome and optional backoff in seconds."""

    def __init__(self, code, retry_after=None, *, detail=None):
        self.code = code if type(code) is str and code in _CODES else "invalid"
        self.detail = detail if type(detail) is str and detail in _DETAILS.get(self.code, ()) else None
        self.limit = {"cursor_capacity": MAX_CURSOR, "capture_bytes": MAX_BYTES,
                      "selection_bytes": MAX_BYTES}.get(self.detail)
        self.retry_after = (retry_after if type(retry_after) is int
                            and 0 <= retry_after < 2**31 else None)
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class Capture:
    ref: str
    identity: str
    origin: str
    media: str
    raw: bytes
    extractor: str
    segments: tuple[tuple[str, str], ...]  # (native location, extracted text)
    version: str = ""
    omissions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[Capture, ...] = ()
    cursor: str | None = None
    omissions: tuple[str, ...] = ()


class Provider(Protocol):
    api: int
    listing: bool

    def read(self, ref: str | None, cursor: str | None, allowed: frozenset[str]) -> Page:
        """Read one page. Check each nested target against the host grant."""
        ...


# The host must supply credential-free captures. Reject recognizable leaks
# without altering evidence or reproducing the suspect field in errors.
_CREDENTIAL = re.compile(
    rb"""(?ix)
    \b(?:authorization|cookie|set-cookie|password|secret|client[_-]?secret|
        (?:access|refresh|id|auth)?[_-]?token|api[_-]?key|resource[_-]?key|
        content[_-]?uri|(?:x-amz-|x-goog-)?signature)["']?\s*[:=]
    |\bbearer\s+\S|\bxox[baprs]-|\bya29\.|\bAIza[\w-]{30}
    |https?://[^\s/?\#]+@|-----BEGIN\s+(?:\w+\s+)?PRIVATE\s+KEY-----
    """
)


def _bytes(value):
    if type(value) is bytes:
        return value
    if type(value) is str and "\x00" not in value:
        try:
            return value.encode()
        except UnicodeError:
            pass
    raise Failure("invalid")


def check_safe(value: str | bytes) -> None:
    if type(value) not in (str, bytes) or len(value) > MAX_BYTES:
        raise Failure("invalid")
    data = _bytes(value)
    if len(data) > MAX_BYTES:
        raise Failure("invalid")
    if _CREDENTIAL.search(data):
        raise Failure("invalid", detail="credential_blocked")
    # Check encoded parameters in references without URL-decoding large binaries.
    if len(data) <= 65536 and b"%" in data and _CREDENTIAL.search(unquote_to_bytes(data)):
        raise Failure("invalid", detail="credential_blocked")


def _field(value, limit=4096, *, multiline=False):
    if type(value) is not str:
        raise Failure("invalid")
    if len(value) > limit:
        raise Failure("invalid", detail="capture_bytes" if multiline else None)
    if not value.strip():
        raise Failure("invalid", detail="no_searchable_text" if multiline else None)
    data = _bytes(value)
    if len(data) > limit:
        raise Failure("invalid", detail="capture_bytes" if multiline else None)
    if not multiline and not value.isprintable():
        raise Failure("invalid")
    check_safe(data)
    return len(data)


def _omissions(values):
    if type(values) is not tuple or len(values) > MAX_REFS:
        raise Failure("invalid")
    size = 0
    for code in values:
        size += _field(code, 256)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ./#:_-]*", code):
            raise Failure("invalid")
    return size


def capture_size(item):
    """Check fields, credentials and byte limits even for a historical replay."""
    if type(item) is not Capture or type(item.raw) is not bytes or not item.raw:
        raise Failure("invalid")
    if len(item.raw) > MAX_BYTES:
        raise Failure("invalid", detail="capture_bytes")
    check_safe(item.raw)
    size = len(item.raw) + _field(item.origin, 512) + _omissions(item.omissions)
    for value in (item.ref, item.identity, item.media, item.extractor):
        size += _field(value)
    if type(item.version) is not str or item.version:
        size += _field(item.version)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]*:\S.*", item.identity):
        raise Failure("invalid")
    if type(item.segments) is tuple and not item.segments:
        raise Failure("invalid", detail="no_searchable_text")
    if type(item.segments) is not tuple or len(item.segments) > MAX_SEGMENTS:
        raise Failure("invalid")
    for segment in item.segments:
        if type(segment) is not tuple or len(segment) != 2:
            raise Failure("invalid")
        size += _field(segment[0]) + _field(segment[1], MAX_BYTES, multiline=True)
        if size > MAX_BYTES:
            raise Failure("invalid", detail="capture_bytes")
    return size


def validate(capture: Capture) -> None:
    """Check types, UTF-8, size and recognizable credentials without modifying the capture."""
    capture_size(capture)
    _require_text(capture)


def _require_text(capture):
    if not any(has_text(text) for _, text in capture.segments):
        raise Failure("invalid", detail="no_searchable_text")


def collect(provider: Provider, ref: str | None, allowed, *, max_pages=MAX_PAGES, allow_legacy_text=False
            ) -> tuple[tuple[Capture, ...], tuple[str, ...]]:
    """Return captures and coverage gaps. A retry must repeat the entire selection."""
    if (type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES
            or type(allowed) not in (set, frozenset, list, tuple) or len(allowed) > MAX_REFS):
        raise Failure("invalid")
    for name in allowed:
        _field(name)
    allowed = frozenset(allowed)
    if ref is not None:
        _field(ref)
        if ref not in allowed:
            raise Failure("denied")
    expected = allowed if ref is None else frozenset((ref,))
    try:
        api, listing = provider.api, provider.listing
    except Exception:
        raise Failure("unsupported") from None
    if (type(api) is not int or api != API or type(listing) is not bool
            or (ref is None and not listing)):
        raise Failure("unsupported")

    captures = {}
    identities = set()
    omissions = set()
    cursor = None
    seen = set()
    total = segments = 0
    for _ in range(max_pages):
        try:
            page = provider.read(ref, cursor, allowed)
        except Failure as error:
            raise Failure(error.code, error.retry_after, detail=error.detail) from None
        except TimeoutError:
            raise Failure("retry") from None
        except Exception:
            raise Failure("retry", detail="provider") from None
        if type(page) is not Page or type(page.items) is not tuple or len(page.items) > MAX_REFS:
            raise Failure("invalid")
        total += _omissions(page.omissions)
        if total > MAX_BYTES:
            raise Failure("incomplete", detail="selection_bytes")
        omissions.update(page.omissions)
        for item in page.items:
            total += capture_size(item)
            if not allow_legacy_text:
                _require_text(item)
            segments += len(item.segments)
            if total > MAX_BYTES:
                raise Failure("incomplete", detail="selection_bytes")
            if segments > MAX_SEGMENTS:
                raise Failure("incomplete")
            if item.ref not in expected:
                raise Failure("denied")
            if item.ref in captures:
                if captures[item.ref] != item:
                    raise Failure("conflict")
                continue
            if item.identity in identities:
                raise Failure("conflict")
            identities.add(item.identity)
            captures[item.ref] = item
            omissions.update(item.omissions)
        cursor = page.cursor
        if cursor is None:
            omissions.update("missing:" + name for name in expected - captures.keys())
            return tuple(captures[k] for k in sorted(captures)), tuple(sorted(omissions))
        if type(cursor) is str and len(cursor) > MAX_CURSOR:
            raise Failure("invalid_cursor", detail="cursor_capacity")
        if type(cursor) is not str or not cursor or cursor in seen:
            raise Failure("invalid_cursor")
        seen.add(cursor)
    raise Failure("incomplete")
