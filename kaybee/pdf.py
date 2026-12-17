"""Local or delivered PDF bytes with physical page locators. No OCR."""

from pathlib import Path
import re
import subprocess
from tempfile import TemporaryFile
from threading import Timer
from time import monotonic

from .connectors import Capture, Failure, MAX_BYTES, Page, check_safe
from .evidence import read_file


def _run(tool, options, source, deadline, limit):
    if not tool.is_absolute() or not tool.is_file():
        raise Failure("unsupported")
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise Failure("incomplete")
    source.seek(0)
    with TemporaryFile() as errors, subprocess.Popen([str(tool), *options], stdin=source, stdout=subprocess.PIPE,
                          stderr=errors, env={"LC_ALL": "C"}) as proc:
        timer = Timer(timeout, proc.kill)
        timer.start()
        try:
            output = proc.stdout.read(limit + 1)
            if len(output) > limit:
                proc.kill()
                raise Failure("incomplete")
            code = proc.wait()
            if code != 0:
                raise Failure("denied" if code == 3 else "incomplete")
            if errors.tell():
                raise Failure("incomplete")
            return output
        finally:
            timer.cancel()


class Poppler:
    """Explicit opt-in. Supply a trusted absolute directory containing both programs."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def __call__(self, data):
        deadline = monotonic() + 30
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
        check_safe(raw)
        if not raw.startswith(b"%PDF-"):
            raise Failure("invalid")
        pages = self.extract(raw)
        if not isinstance(pages, (list, tuple)) or not 1 <= len(pages) <= 4096:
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
            raise Failure("incomplete")
        return Capture(ref, f"pdf:{namespace}:{ref}", origin, "application/pdf", raw,
                       self.extractor, tuple(segments), version, tuple(gaps))

    def read(self, ref, cursor, allowed):
        if ref not in allowed or ref not in self.files:
            raise Failure("denied")
        path = Path(self.files[ref])
        if path.lstat().st_size > MAX_BYTES:
            raise Failure("incomplete")
        raw = read_file(path)
        return Page((self.capture(ref, raw, f"Local PDF {ref}", namespace="local"),))
