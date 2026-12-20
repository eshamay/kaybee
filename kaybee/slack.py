"""Read selected messages in one host-authorized Slack channel or thread."""

from dataclasses import dataclass
import json
import re

from .connectors import MAX_BYTES, MAX_CURSOR, MAX_PAGES, MAX_REFS, Capture, Failure, Page, check_safe
from .transport import fetch

_TS = re.compile(r"[0-9]{1,18}\.[0-9]{6}")
_SPACE = re.compile(r"[ \t\r\n]*")


def _timestamp(value):
    if type(value) is not str or not _TS.fullmatch(value):
        raise Failure("invalid")
    return value


def _order(ts):
    return int(_timestamp(ts).replace(".", ""))


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise Failure("invalid")
    return fields


def _message_slices(text, count):
    """Walk validated top-level fields. Keep each object's original UTF-8 spelling."""
    decoder = json.JSONDecoder()

    def skip(start):
        return _SPACE.match(text, start).end()

    pos = skip(0)
    while True:
        key, end = decoder.raw_decode(text, skip(pos + 1))  # after { or ,
        pos = skip(skip(end) + 1)  # after :
        if key == "messages":
            break
        _, end = decoder.raw_decode(text, pos)
        pos = skip(end)
    for _ in range(count):
        start = skip(pos + 1)  # after [ or ,
        value, end = decoder.raw_decode(text, start)
        if type(value) is not dict:
            raise Failure("invalid")
        yield value, text[start:end].encode()
        pos = skip(end)


def _error(code):
    if code in ("token_expired", "token_revoked", "invalid_auth", "account_inactive"):
        return Failure("expired")
    if code in ("not_in_channel", "missing_scope", "not_authed", "access_denied",
                "no_permission", "restricted_action"):
        return Failure("denied")
    if code in ("channel_not_found", "thread_not_found", "message_not_found"):
        return Failure("incomplete")
    if code in ("ratelimited", "rate_limited"):
        return Failure("rate_limited")
    if code == "invalid_cursor":
        return Failure("invalid_cursor")
    return Failure("retry", detail="provider")


@dataclass(frozen=True)
class Slack:
    """Bind get(url, params) to one workspace principal and listing scope.

    Omit thread for history. For replies supply the parent's timestamp and
    include its reference in the grant. All timestamps stay exact strings.
    """

    get: object
    workspace: str
    channel: str
    thread: str | None = None
    api = 1
    listing = True

    def __post_init__(self):
        for value in (self.workspace, self.channel):
            if type(value) is not str or not re.fullmatch(r"[A-Z0-9]{1,32}", value):
                raise Failure("invalid")
        if self.thread is not None:
            _timestamp(self.thread)

    def ref(self, ts):
        return f"slack:{self.workspace}:{self.channel}:{_timestamp(ts)}"

    def discover(self, *, oldest=None, latest=None, max_pages=MAX_PAGES):
        """List candidate refs and gaps under an explicit host listing grant.

        Choose the configured thread or an inclusive channel window. Pages can
        span edits. No message content is returned, saved or used to grant reads.
        """
        if type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES:
            raise Failure("invalid")
        if self.thread:
            if oldest is not None or latest is not None:
                raise Failure("invalid")
        else:
            lower, upper = _order(oldest), _order(latest)
            if lower > upper:
                raise Failure("invalid")
        refs = {}
        gaps, seen = set(), set()
        cursor = None
        total = 0
        for _ in range(max_pages):
            text, messages, cursor, warnings = self._request(oldest, latest, cursor)
            total += len(text.encode())
            if total > MAX_BYTES:
                raise Failure("incomplete")
            gaps.update(warnings)
            for message in messages:
                name = self.ref(message.get("ts"))
                if not self.thread and not lower <= _order(message["ts"]) <= upper:
                    raise Failure("denied")
                if not self._visible(message):
                    gaps.add("unsupported events excluded")
                    continue
                if not self.thread and message.get("reply_count"):
                    gaps.add("thread not expanded")
                if not isinstance(message.get("text"), str) or not message["text"].strip():
                    gaps.add("no message text " + name)
                refs[name] = None
                if len(refs) > MAX_REFS:
                    raise Failure("incomplete")
            if cursor is None:
                if self.thread and self.ref(self.thread) not in refs:
                    gaps.add("thread parent unavailable")
                return tuple(refs), tuple(sorted(gaps))
            if cursor in seen:
                raise Failure("invalid_cursor")
            seen.add(cursor)
            gaps.add("pages may span changes")
        raise Failure("incomplete")

    def read(self, ref, cursor, allowed):
        if ref is not None and ref not in allowed:
            raise Failure("denied")
        if self.thread and self.ref(self.thread) not in allowed:
            raise Failure("denied")
        selected = allowed if ref is None else {ref}
        if not selected:
            return Page()
        stamps = []
        for name in selected:
            ts = name.rpartition(":")[2]
            if self.ref(ts) != name:
                raise Failure("denied")
            stamps.append(ts)
        stamps.sort(key=_order)
        text, messages, cursor, gaps = self._request(stamps[0], stamps[-1], cursor)
        return self._page(text, messages, selected, cursor, gaps)

    @property
    def _method(self):
        return "conversations.replies" if self.thread else "conversations.history"

    def _request(self, oldest, latest, cursor):
        params = dict(channel=self.channel, limit=15)
        if oldest is not None:
            params.update(oldest=oldest, latest=latest, inclusive="true")
        if self.thread:
            params["ts"] = self.thread
        if cursor is not None:
            params["cursor"] = cursor
        body = fetch(self.get, "https://slack.com/api/" + self._method, params)
        try:
            text = body.decode()
            data = json.loads(text, object_pairs_hook=_unique)
        except (ValueError, TypeError, RecursionError):
            raise Failure("invalid") from None
        if type(data) is not dict or type(data.get("ok")) is not bool:
            raise Failure("invalid")
        if not data["ok"]:
            raise _error(data.get("error"))
        if (data.get("team_id", self.workspace) != self.workspace
                or data.get("channel", self.channel) != self.channel):
            raise Failure("denied")
        messages = data.get("messages")
        meta = data.get("response_metadata", {})
        if (type(messages) is not list or type(meta) is not dict
                or any(type(message) is not dict for message in messages)):
            raise Failure("invalid")
        cursor = meta.get("next_cursor", "")
        if type(cursor) is str and len(cursor) > MAX_CURSOR:
            raise Failure("invalid_cursor", detail="cursor_capacity")
        if type(cursor) is not str:
            raise Failure("invalid_cursor")
        if data.get("has_more") and not cursor:
            raise Failure("incomplete")
        gaps = []
        if data.get("is_limited"):
            gaps.append("limited history")
        if data.get("warning") or meta.get("warnings"):
            gaps.append("provider warning")
        return text, messages, cursor or None, gaps

    def _visible(self, message):
        if message.get("channel", self.channel) != self.channel:
            raise Failure("denied")
        parent = _timestamp(message.get("thread_ts", message["ts"]))
        if self.thread and parent != self.thread:
            raise Failure("denied")
        return not message.get("hidden") and message.get("type") == "message"

    def _page(self, text, messages, selected, cursor, gaps):
        items = []
        for message, raw in _message_slices(text, len(messages)):
            name = self.ref(message.get("ts"))
            if name not in selected:
                continue
            if not self._visible(message):
                gaps.append("unsupported event " + name)
                continue
            body = message.get("text")
            if type(body) is not str or not body.strip():
                gaps.append("no message text " + name)
                continue
            # Check the decoded spelling as well as the received bytes.
            check_safe(json.dumps(message, ensure_ascii=False))
            version = message["ts"]
            if "edited" in message:
                if type(message["edited"]) is not dict:
                    raise Failure("invalid")
                version = _timestamp(message["edited"].get("ts"))
            omitted = [f"{field} excluded" for field in ("blocks", "files", "attachments")
                       if message.get(field)]
            if not self.thread and message.get("reply_count"):
                omitted.append("thread not expanded")
            locator = name + " text"
            if "thread_ts" in message:
                locator += " thread " + message["thread_ts"]
            items.append(Capture(name, name, self._method + " " + name, "application/json", raw,
                                 "slack-text/1", ((locator, body),), version, tuple(omitted)))
        return Page(tuple(items), cursor, tuple(gaps))
