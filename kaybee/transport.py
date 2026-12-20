"""The host owns network policy, credentials and read-only requests."""

from dataclasses import dataclass

from .connectors import Failure, check_safe


def media_type(value):
    """Compare types independently of parameters and preserve the original label."""
    return value.partition(";")[0].strip().lower()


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
    except TimeoutError:
        raise Failure("retry") from None
    except Exception:
        raise Failure("retry", detail="provider") from None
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
    if media_type(reply.media) != "application/json":
        raise Failure("invalid")
    return reply.body
