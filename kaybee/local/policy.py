"""Strict wire types, disposable profiles and conservative input screening."""

from base64 import b64decode
import html
import json
import os
import re
import unicodedata
from urllib.parse import unquote

from .format import require

WRITES = frozenset(("create", "add", "observe", "correct"))
READS = frozenset(("receipt", "status", "search", "passage", "check-citations", "check-draft",
                   "preview-draft"))
OPERATIONS = WRITES | READS
PACKAGE = "0.2.0"
MAX_INPUT = 256 * 1024
MAX_OUTPUT = 4 * 1024 * 1024


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode()


def _object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def _invalid(_):
    require(False)


def parse(data):
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_object,
                       parse_float=_invalid, parse_constant=_invalid)
    require(type(value) is dict)
    canonical(value)  # Reject lone surrogates, including in member names.
    return value


def access(purpose, expires, operations, *, audience="synthetic"):
    require(type(expires) is int and type(operations) is frozenset
            and operations and operations <= OPERATIONS)
    require(audience in ("synthetic", "trial"))
    return dict(purpose=purpose, audience=audience, peer=os.getuid(), epoch=1,
                expires=expires, operations=sorted(operations), frozen=False,
                policy="1", package=PACKAGE)


def authorize(policy, purpose, operation, now, floor):
    require(type(now) is int and 0 < floor <= now < policy["expires"])
    require(policy["peer"] == os.getuid() and policy["audience"] in ("synthetic", "trial")
            and policy["purpose"] == purpose and policy["policy"] == "1"
            and policy["package"] == PACKAGE and not policy["frozen"]
            and operation in policy["operations"] and operation in OPERATIONS)


# Conservative refusal includes unresolved credential examples. There is no
# redaction path or exception list. This cannot establish absence of secrets.
_SENSITIVE = re.compile(
    r"(?i)(?:(?<![^\W_])(?:password|passwd|passphrase|secret|api[ _-]?key|private[ _-]?key|"
    r"authorization|bearer|access[ _-]?token|refresh[ _-]?token|client[ _-]?secret|"
    r"credential|session[ _-]?id|cookie|restricted|confidential)(?![^\W_])|"
    r"(?:password|passwd|passphrase|secret|credential|cookie)\s*[\x22']?\s*[:=]|"
    r"(?:token|auth|signature|sig|key|pwd)\s*[\x22']?\s*[:=]|"
    r"(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|akia|asia|aiza)[\w-]{8,}|"
    r"eyJ[\w-]+\.[\w-]+\.|[a-z][\w+.-]*://[^/\s]*@|"
    r"guaranteed (?:erasure|deletion))"
)
_ENCODED = re.compile(r"[a-zA-Z0-9+/_-]{6,}={0,2}")


def _screen(text, depth=0):
    require(len(text) <= MAX_INPUT and depth <= 3)
    for _ in range(4):
        clean = unicodedata.normalize("NFKC", text)
        clean = "".join(c for c in clean if unicodedata.category(c) != "Cf")
        require(not _SENSITIVE.search(clean), "Input withheld")
        decoded = html.unescape(unquote(clean, errors="strict"))
        if decoded == clean:
            break
        text = decoded
    else:
        require(False)
    for match in _ENCODED.finditer(clean):
        token = match[0]
        if re.fullmatch("[a-f0-9]{32}|[a-f0-9]{64}", token):
            continue
        try:
            nested = b64decode(token + "===", altchars=b"-_").decode()
        except (ValueError, UnicodeError):
            # Reject long opaque mixed-class strings, including unknown tokens.
            require(len(token) < 32 or not (re.search("[A-Za-z]", token)
                                            and re.search("[0-9]", token)))
        else:
            _screen(nested, depth + 1)


def screen(value):
    if type(value) is bytes:
        try:
            text = value.decode()
        except UnicodeDecodeError:
            require(False, "Expected UTF-8 text")
        _screen(text)
    elif type(value) is str:
        _screen(value)
    elif type(value) in (tuple, list):
        for item in value:
            screen(item)
    elif type(value) is dict:
        for key, item in value.items():
            screen(key)
            require(key.casefold() not in {"token", "auth", "signature", "sig", "pwd"})
            screen(item)
    else:
        require(value is None or type(value) in (bool, int))
