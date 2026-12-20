"""Owner-side verifier for a synthetic deployment. Never import the checked client.

The review pins and this verifier must come from outside the deployment. The
runtime tree represents reviewed artifacts, not evidence of what an OS loaded.
The owner serializes all transitions and requests under the same external lock.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat


@dataclass(frozen=True)
class Review:
    root: Path
    version: str
    package_sha256: str
    runtime_sha256: str
    policy_sha256: str


_CLIENT = {
    "adapter.py", "channel.py", "plugin.json",
    *(f"skills/kaybee-{skill}/SKILL.md" for skill in ("create", "add-source", "ask", "draft")),
}
_PROGRAMS = {"runtime/python", "runtime/codex"}
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _require(condition):
    if not condition:
        raise ValueError("Deployment refused")


def _version(version):
    _require(type(version) is str)
    parts = version.split(".")
    _require(len(parts) == 3 and all(re.fullmatch("0|[1-9][0-9]{0,5}", p) for p in parts))
    return tuple(map(int, parts))


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_ctime_ns)


def _ancestors(root):
    _require(isinstance(root, Path) and root.anchor == "/" and ".." not in root.parts)
    chain = []
    for path in reversed(root.parents):
        info = path.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, os.getuid()))
        if info.st_mode & 0o022:
            _require(path in (Path("/private/tmp"), Path("/tmp"))
                     and info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
        if path != path.parent:
            _require(path.name in os.listdir(path.parent))
        chain.append((info.st_dev, info.st_ino))
    _require(root.name in os.listdir(root.parent) and root.resolve(strict=True) == root)
    return tuple(chain)


def _inventory(review):
    root = review.root
    cache = f"cache/{review.version}"
    files = {
        "policy.json", "selector.json", "stage/.agents/plugins/marketplace.json",
        *_PROGRAMS, "runtime/lib/sqlite", "runtime/lib/stdlib",
        *(f"{prefix}/{name}" for prefix in ("stage/plugins/kaybee", cache) for name in _CLIENT),
    }
    children = {}
    for filename in files:
        path = Path(filename)
        for parent in path.parents:
            children.setdefault(str(parent), set()).add(path.name)
            path = parent

    entries, stamps, documents = {}, {}, {}
    ancestors = _ancestors(root)

    def walk(parent, leaf, name):
        directory = name in children
        flags = _DIRECTORY if directory else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        before = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        _require(stat.S_ISDIR(before.st_mode) if directory else
                 stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
        mode = 0o700 if directory else 0o600
        if name.split("/")[0] in ("cache", "runtime"):
            mode = 0o500 if directory or name in _PROGRAMS else 0o400
        _require(before.st_uid == os.getuid() and stat.S_IMODE(before.st_mode) == mode)
        fd = os.open(leaf, flags, dir_fd=parent)
        try:
            stamps[name] = stamp = _stamp(before)
            _require(_stamp(os.fstat(fd)) == stamp)
            if directory:
                _require(set(os.listdir(fd)) == children[name])
                entries[name] = [mode, 0, None]
                for child in sorted(children[name]):
                    walk(fd, child, str(Path(name) / child))
            else:
                _require(0 < before.st_size <= 1024 * 1024)
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    data = stream.read(before.st_size + 1)
                _require(len(data) == before.st_size)
                entries[name] = [mode, len(data), sha256(data).hexdigest()]
                if name in ("selector.json", "stage/plugins/kaybee/plugin.json"):
                    documents[name] = data
            _require(_stamp(os.fstat(fd)) == stamp)
        finally:
            os.close(fd)

    walk(None, root, ".")
    _require(_ancestors(root) == ancestors)
    for name, stamp in stamps.items():
        _require(_stamp((root / name).lstat()) == stamp)
    return entries, documents, (ancestors, stamps)


def _digest(entries, prefix):
    subset = {str(Path(name).relative_to(prefix)): value for name, value in entries.items()
              if Path(name).is_relative_to(prefix)}
    return sha256(json.dumps(subset, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _inspect(review):
    _require(type(review) is Review)
    _version(review.version)
    for pin in (review.package_sha256, review.runtime_sha256, review.policy_sha256):
        _require(type(pin) is str and re.fullmatch("[0-9a-f]{64}", pin))
    entries, documents, identity = _inventory(review)
    _require(_digest(entries, "stage") == review.package_sha256
             and _digest(entries, "runtime") == review.runtime_sha256
             and entries["policy.json"][2] == review.policy_sha256)
    _require(documents["selector.json"] == f'{{"cache":"cache/{review.version}"}}\n'.encode())
    manifest = json.loads(documents["stage/plugins/kaybee/plugin.json"])
    _require(type(manifest) is dict and manifest.get("name") == "kaybee"
             and manifest.get("version") == review.version)
    for name in _CLIENT:
        _require(entries[f"cache/{review.version}/{name}"][1:]
                 == entries[f"stage/plugins/kaybee/{name}"][1:])
    return identity


class Deployment:
    """A disabled registration. Check before each use and bind grants to generation."""

    def __init__(self, review: Review):
        self._current = review
        self._identity = None
        self._prior = None
        self._switch_pending = False
        self._enabled = False
        self.generation = 0

    def disconnect(self):
        self._enabled = False
        self.generation += 1

    def unregister(self):
        self.disconnect()
        self._current = self._prior = self._identity = None

    def enable(self, *, approved=False):
        self.disconnect()
        if approved is not True or self._current is None or self._switch_pending:
            return False
        try:
            identity = _inspect(self._current)
            _require(self._identity is None or self._identity == identity)
        except (OSError, ValueError, RuntimeError, TypeError):
            return False
        self._identity = identity
        self._enabled = True
        return True

    def __call__(self):
        if not self._enabled:
            return False
        try:
            _require(self._identity == _inspect(self._current))
        except (OSError, ValueError, RuntimeError, TypeError):
            self.disconnect()
            return False
        return True

    def upgrade(self, candidate, *, backup, compatible, smoke, approve):
        """Owner callbacks verify latest full backup, compatibility, operation and switch."""
        return self._switch(candidate, False, backup, compatible, smoke, approve)

    def fallback(self, *, backup, compatible, smoke, approve):
        """Only the immediately preceding verified selection is eligible."""
        candidate = self._prior[0] if self._prior else None
        return self._switch(candidate, True, backup, compatible, smoke, approve)

    def _switch(self, target, fallback, backup, compatible, smoke, approve):
        active = self._enabled
        self.disconnect()
        generation = self.generation
        current = self._current
        if active and not fallback:
            self._prior = current, self._identity
        self._switch_pending = True
        try:
            _require(current is not None and type(target) is Review and self._identity is not None)
            if not fallback:
                _require(active and _version(target.version) > _version(current.version))
                _require(_inspect(current) == self._identity)
            _require(backup() is True)
            identity = _inspect(target)
            _require(target.root != current.root or (fallback and target == current))
            if fallback:
                _require(identity == self._prior[1])
            _require(compatible(current, target) is True)
            _require(identity == _inspect(target) and generation == self.generation)
            _require(smoke(target) is True)
            _require(identity == _inspect(target) and generation == self.generation)
            _require(approve(current, target) is True)
            if not fallback:
                _require(_inspect(current) == self._identity)
            _require(identity == _inspect(target) and generation == self.generation)
        except Exception:
            # A failed owner check, including an exception, leaves both routes offline.
            self.disconnect()
            return False
        if fallback:
            self._prior = None
        self._switch_pending = False
        self._current, self._identity = target, identity
        self._enabled = True
        return True
