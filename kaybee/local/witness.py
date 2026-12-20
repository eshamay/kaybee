"""External current checkpoint for disposable owner profiles.

The caller holds the current Pin outside the profile, witness and every
restore set. This file adapter cannot enforce independent custody itself.
"""

from dataclasses import dataclass
from pathlib import Path

from . import gate
from .format import require
from .policy import canonical
from ..validation import digest


@dataclass(frozen=True)
class Pin:
    directory: tuple
    serial: int
    sha256: str


class Witness:
    def __init__(self, directory, pin):
        self.directory = Path(directory)
        self.pin = pin
        self._check_directory()

    @classmethod
    def new(cls, directory):
        """Create an unused owner directory. The first publication binds one profile."""
        directory = Path(directory)
        gate._physical(directory.parent)
        directory.mkdir(mode=0o700)
        gate._sync(directory.parent)
        return cls(directory, Pin(tuple(gate._private(directory.lstat(), True)), 0, ""))

    def _check_directory(self):
        gate._physical(self.directory)
        require(type(self.pin) is Pin and type(self.pin.serial) is int and self.pin.serial >= 0)
        require(tuple(gate._private(self.directory.lstat(), True)) == self.pin.directory)
        names = {p.name for p in self.directory.iterdir()}
        require(names == ({"current"} if self.pin.serial else set()))

    def initialize(self, root, state):
        self._check_directory()
        require(self.pin.serial == 0 and not self.pin.sha256)
        require(root != self.directory and root not in self.directory.parents
                and self.directory not in root.parents)
        self._write(state)

    def read(self, root, expected=None):
        self._check_directory()
        require(self.pin.serial > 0)
        record, tag = gate._load(self.directory / "current", expected)
        require(tag[1] == self.pin.sha256 and record["serial"] == self.pin.serial)
        require(record["state"]["root"] == str(root))
        return record["state"], tag

    def advance(self, root, expected, state):
        previous, _ = self.read(root, expected)
        require(state["generation"] >= previous["generation"]
                and state["floor"] >= previous["floor"]
                and state["policy"]["epoch"] >= previous["policy"]["epoch"])
        return self._write(state)

    def _write(self, state):
        pin = self.pin
        record = dict(serial=pin.serial + 1, state=state)
        # A failed publication or sync invalidates this handle. Never infer
        # the right serial from a surviving file after an uncertain outcome.
        self.pin = None
        tag = gate._save(self.directory, "current", record)
        require(tag[1] == digest(canonical(record)))
        gate._load(self.directory / "current", tag)
        self.pin = Pin(pin.directory, record["serial"], tag[1])
        return tag
