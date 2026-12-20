"""Local or delivered PDF bytes with physical page locators. No OCR."""

import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
from tempfile import TemporaryFile
from time import monotonic

from .connectors import Capture, Failure, MAX_BYTES, Page, check_safe
from .evidence import read_file


TIMEOUT = 30
MAX_DIAGNOSTICS = 4096


def _check_tool(tool):
    """Check the installation selected by the host before each launch."""
    if os.name != "posix" or not tool.is_absolute() or ".." in tool.parts:
        raise Failure("unsupported")
    for path in (*reversed(tool.parents), tool):
        info = path.lstat()
        mode = info.st_mode
        if info.st_uid not in (0, os.geteuid()) or stat.S_ISLNK(mode):
            raise Failure("unsupported")
        if path in (tool, tool.parent) and mode & 0o022:
            raise Failure("unsupported")
        if mode & stat.S_IWOTH and not mode & stat.S_ISVTX:
            raise Failure("unsupported")
    if not stat.S_ISREG(mode) or mode & (stat.S_ISUID | stat.S_ISGID) or not os.access(tool, os.X_OK):
        raise Failure("unsupported")


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise Failure("incomplete")
    return remaining


def _output(proc, deadline, limit, overflow):
    output = bytearray()
    diagnostics = 0
    with selectors.DefaultSelector() as ready:
        for pipe in (proc.stdout, proc.stderr):
            ready.register(pipe, selectors.EVENT_READ)
        while ready.get_map():
            for key, _ in ready.select(_remaining(deadline)):
                stdout = key.fileobj is proc.stdout
                left = limit - len(output) if stdout else MAX_DIAGNOSTICS - diagnostics
                chunk = os.read(key.fd, min(65536, left + 1))
                if not chunk:
                    ready.unregister(key.fileobj)
                elif len(chunk) > left:
                    raise Failure("incomplete", detail=overflow if stdout else "extractor_diagnostic")
                elif stdout:
                    output.extend(chunk)
                else:
                    diagnostics += len(chunk)
    code = proc.wait(timeout=_remaining(deadline))
    if code:
        raise Failure("denied" if code == 3 else "incomplete")
    if diagnostics:
        raise Failure("incomplete", detail="extractor_diagnostic")
    return bytes(output)


def _run(tool, options, source, deadline, limit):
    try:
        _check_tool(tool)
        _remaining(deadline)
        source.seek(0)
        child = subprocess.Popen([str(tool), *options], stdin=source, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env={"LC_ALL": "C"}, start_new_session=True)
    except (OSError, ValueError):
        raise Failure("unsupported") from None
    with child:
        try:
            overflow = "capture_bytes" if tool.name == "pdftotext" else None
            return _output(child, deadline, limit, overflow)
        except (OSError, subprocess.TimeoutExpired):
            raise Failure("incomplete") from None
        finally:
            # A descendant may still hold a pipe after its parent exits.
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Some systems report EPERM for an already exited group.
                    # Popen checks the child's status before signalling it.
                    child.kill()


class Poppler:
    """Explicit opt-in. Supply a trusted absolute directory containing both programs."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def __call__(self, data):
        deadline = monotonic() + TIMEOUT
        if len(data) > MAX_BYTES:
            raise Failure("incomplete", detail="capture_bytes")
        with TemporaryFile() as source:
            source.write(data)
            info = _run(self.directory / "pdfinfo", ["-"], source, deadline, 65536)
            counts = re.findall(rb"^Pages:[ \t]+([0-9]+)[ \t]*$", info, re.M)
            if len(counts) != 1 or not 1 <= int(counts[0]) <= 500:
                raise Failure("incomplete")
            pages = []
            budget = MAX_BYTES - len(data)
            for number in range(1, int(counts[0]) + 1):
                page = str(number)
                args = ["-enc", "UTF-8", "-f", page, "-l", page, "-nopgbrk", "-", "-"]
                text = _run(self.directory / "pdftotext", args, source, deadline, budget)
                budget -= len(text)
                pages.append(text.decode())
            return tuple(pages)


class PDF:
    api = 1
    listing = False

    def __init__(self, files, extract, extractor):
        """Map stable local references to paths. Extract yields one string per page."""
        self.files = dict(files)
        self.extract = extract
        self.extractor = extractor

    def capture(self, ref, raw, origin, version="", *, namespace="remote"):
        if type(raw) is bytes and len(raw) > MAX_BYTES:
            raise Failure("incomplete", detail="capture_bytes")
        check_safe(raw)
        if not raw.startswith(b"%PDF-"):
            raise Failure("invalid")
        pages = self.extract(raw)
        if not isinstance(pages, (list, tuple)) or len(pages) > 4096:
            raise Failure("incomplete")
        segments, gaps = [], []
        for i, text in enumerate(pages, 1):
            if type(text) is not str:
                raise Failure("invalid")
            if text.strip():
                segments.append((f"page {i}", text))
            else:
                gaps.append(f"page {i} no extracted text")
        if not segments:
            raise Failure("incomplete", detail="no_searchable_text")
        return Capture(ref, f"pdf:{namespace}:{ref}", origin, "application/pdf", raw,
                       self.extractor, tuple(segments), version, tuple(gaps))

    def read(self, ref, cursor, allowed):
        if ref not in allowed or ref not in self.files:
            raise Failure("denied")
        path = Path(self.files[ref])
        if path.lstat().st_size > MAX_BYTES:
            raise Failure("incomplete", detail="capture_bytes")
        raw = read_file(path)
        return Page((self.capture(ref, raw, f"Local PDF {ref}", namespace="local"),))
