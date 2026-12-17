"""The host owns network policy, credentials and read-only requests."""

from dataclasses import dataclass

from .connectors import Failure, check_safe


@dataclass(frozen=True, slots=True)
class Response:
    body: bytes
    media: str
    version: str = ""


def response(get, url, params):
    """Accept only complete, authorized bodies. The host must refuse redirects."""
    check_safe(url)
    try:
        reply = get(url, params)
    except Failure:
        raise
    except Exception:
        raise Failure("retry") from None
    if type(reply) is bytes:
        reply = Response(reply, "application/json")
    if (type(reply) is not Response or type(reply.body) is not bytes
            or not reply.body or type(reply.media) is not str or type(reply.version) is not str):
        raise Failure("invalid")
    for value in (reply.body, reply.media, reply.version):
        check_safe(value)
    return reply


def fetch(get, url, params):
    """Return exact JSON response bytes. Authentication headers never enter a capture."""
    reply = response(get, url, params)
    if reply.media.partition(";")[0].strip().lower() != "application/json":
        raise Failure("invalid")
    return reply.body
